// Package graphsync keeps the FalkorDB copy of the follow graph in step with
// Postgres. Requests never wait on it: if FalkorDB is down, changes stay queued
// in follow_graph_pending; if it comes back empty, the graph is rebuilt.
package graphsync

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgtype"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/yetbota/identity-service/drivers/falkor"
	"github.com/yetbota/identity-service/internal/db"
)

const (
	interval  = time.Minute
	batchSize = 500

	// The marker is written only after a full load, so readers can tell an
	// empty graph from a user who follows nobody.
	markerQuery = `MATCH (m:Meta {key:'follows'}) RETURN m.key`
	markQuery   = `MERGE (:Meta {key:'follows'})`
	indexQuery  = `CREATE INDEX FOR (u:User) ON (u.id)`
	clearQuery  = `MATCH (:User)-[f:FOLLOWS]->(:User) DELETE f`
	upsertQuery = `UNWIND $rows AS r
		MERGE (a:User {id: r.a}) MERGE (b:User {id: r.b})
		MERGE (a)-[f:FOLLOWS]->(b) SET f.created_at = r.t`
	deleteQuery = `UNWIND $rows AS r
		MATCH (:User {id: r.a})-[f:FOLLOWS]->(:User {id: r.b}) DELETE f`
)

type Syncer struct {
	pool  *pgxpool.Pool
	graph *falkor.Client
	log   *slog.Logger
	nudge chan struct{}
}

func New(pool *pgxpool.Pool, graph *falkor.Client, log *slog.Logger) *Syncer {
	return &Syncer{pool: pool, graph: graph, log: log, nudge: make(chan struct{}, 1)}
}

// Nudge requests a sync soon. It never blocks.
func (s *Syncer) Nudge() {
	select {
	case s.nudge <- struct{}{}:
	default:
	}
}

// Run syncs on every nudge and once per interval until ctx is done.
func (s *Syncer) Run(ctx context.Context) {
	if !s.graph.Configured() {
		s.log.Warn("follow_graph_sync_disabled", "detail", "FALKORDB_URL empty")
		return
	}
	tick := time.NewTicker(interval)
	defer tick.Stop()
	healthy := true
	for {
		err := s.Sync(ctx)
		switch {
		case ctx.Err() != nil:
			return
		case err != nil && (healthy || !errors.Is(err, falkor.ErrUnavailable)):
			s.log.Warn("follow_graph_sync_failed_will_retry", "err", err.Error())
		case err == nil && !healthy:
			s.log.Info("follow_graph_sync_recovered")
		}
		healthy = err == nil
	wait:
		select {
		case <-ctx.Done():
			return
		case <-tick.C:
			// Idle check touches only FalkorDB, so Postgres can stay asleep.
			if healthy {
				if rows, err := s.graph.Read(ctx, markerQuery, nil); err == nil && len(rows) > 0 {
					goto wait
				}
			}
		case <-s.nudge:
		}
	}
}

// Sync rebuilds the graph if it is empty, then applies queued changes.
func (s *Syncer) Sync(ctx context.Context) error {
	for {
		more, err := s.syncBatch(ctx)
		if err != nil || !more {
			return err
		}
	}
}

func (s *Syncer) syncBatch(ctx context.Context) (more bool, err error) {
	tx, err := s.pool.Begin(ctx)
	if err != nil {
		return false, err
	}
	defer func() { _ = tx.Rollback(context.WithoutCancel(ctx)) }()
	q := db.New(tx)

	// Without the lock, two instances could apply an old and a new state of the
	// same pair in the wrong order.
	locked, err := q.TryFollowSyncLock(ctx)
	if err != nil || !locked {
		return false, err
	}

	rows, err := s.graph.Read(ctx, markerQuery, nil)
	if err != nil {
		return false, err
	}
	if len(rows) == 0 {
		if err := s.rebuild(ctx, q); err != nil {
			return false, fmt.Errorf("rebuild: %w", err)
		}
	}

	pending, err := q.ListPendingFollowSync(ctx, batchSize)
	if err != nil {
		return false, err
	}
	if len(pending) == 0 {
		return false, nil
	}
	var upserts, deletes []map[string]any
	for _, p := range pending {
		if p.FollowedAt.Valid {
			upserts = append(upserts, edge(p.FollowerID, p.FolloweeID, p.FollowedAt))
		} else {
			deletes = append(deletes, edge(p.FollowerID, p.FolloweeID, p.FollowedAt))
		}
	}
	if err := s.write(ctx, upsertQuery, upserts); err != nil {
		return false, err
	}
	if err := s.write(ctx, deleteQuery, deletes); err != nil {
		return false, err
	}
	for _, p := range pending {
		if err := q.ClearPendingFollowSync(ctx, db.ClearPendingFollowSyncParams{
			FollowerID: p.FollowerID, FolloweeID: p.FolloweeID, Version: p.Version,
		}); err != nil {
			return false, err
		}
	}
	return len(pending) == batchSize, tx.Commit(ctx)
}

// rebuild loads every follow. Changes made meanwhile are still queued, and are
// applied after it.
func (s *Syncer) rebuild(ctx context.Context, q *db.Queries) error {
	if _, err := s.graph.Write(ctx, indexQuery, nil); err != nil && errors.Is(err, falkor.ErrUnavailable) {
		return err // any other error means the index already exists
	}
	if _, err := s.graph.Write(ctx, clearQuery, nil); err != nil {
		return err
	}
	last := db.Follow{FollowerID: pgtype.UUID{Valid: true}, FolloweeID: pgtype.UUID{Valid: true}}
	total := 0
	for {
		rows, err := q.ListFollowsForRebuild(ctx, db.ListFollowsForRebuildParams{
			AfterFollower: last.FollowerID, AfterFollowee: last.FolloweeID, ResultLimit: batchSize,
		})
		if err != nil {
			return err
		}
		edges := make([]map[string]any, len(rows))
		for i, r := range rows {
			edges[i] = edge(r.FollowerID, r.FolloweeID, r.CreatedAt)
		}
		if err := s.write(ctx, upsertQuery, edges); err != nil {
			return err
		}
		total += len(rows)
		if len(rows) < batchSize {
			break
		}
		last = rows[len(rows)-1]
	}
	if _, err := s.graph.Write(ctx, markQuery, nil); err != nil {
		return err
	}
	s.log.Info("follow_graph_rebuilt", "follows", total)
	return nil
}

func (s *Syncer) write(ctx context.Context, query string, rows []map[string]any) error {
	if len(rows) == 0 {
		return nil
	}
	_, err := s.graph.Write(ctx, query, map[string]any{"rows": rows})
	return err
}

func edge(a, b pgtype.UUID, at pgtype.Timestamptz) map[string]any {
	return map[string]any{
		"a": uuid.UUID(a.Bytes).String(),
		"b": uuid.UUID(b.Bytes).String(),
		"t": at.Time.UnixMilli(),
	}
}
