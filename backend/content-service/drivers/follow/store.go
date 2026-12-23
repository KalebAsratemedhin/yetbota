package follow

import (
	"context"
	"errors"
	"fmt"
	"log/slog"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgtype"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/yetbota/content-service/drivers/falkor"
	"github.com/yetbota/content-service/internal/db"
	"github.com/yetbota/content-service/internal/domain/apperr"
)

// The Meta marker exists only once identity-service has loaded the graph. With
// it, a user who follows nobody still yields one row (peer = null); no rows at
// all means the graph is empty and cannot be trusted.
const followingQuery = `
	MATCH (:Meta {key:'follows'})
	OPTIONAL MATCH (:User {id: $id})-[f:FOLLOWS]->(p:User)
	RETURN p.id ORDER BY f.created_at DESC`

var errNotLoaded = errors.New("follow graph not loaded")

// Store reads the follow graph from FalkorDB, or from Postgres (the source of
// truth) whenever the graph cannot answer.
type Store struct {
	graph *falkor.Client
	q     *db.Queries
}

func New(graph *falkor.Client, pool *pgxpool.Pool) *Store {
	return &Store{graph: graph, q: db.New(pool)}
}

func (s *Store) FollowingIDs(ctx context.Context, userID uuid.UUID) ([]uuid.UUID, error) {
	ids, graphErr := s.fromGraph(ctx, userID)
	if graphErr == nil {
		return ids, nil
	}
	if ctx.Err() != nil {
		return nil, ctx.Err()
	}
	slog.Debug("follow_graph_fallback", "err", graphErr.Error())
	rows, err := s.q.ListFollowingIDs(ctx, pgtype.UUID{Bytes: userID, Valid: true})
	if err != nil {
		return nil, apperr.Wrap(err, apperr.CodeInternal, "list following")
	}
	ids = make([]uuid.UUID, len(rows))
	for i, r := range rows {
		ids[i] = r.Bytes
	}
	return ids, nil
}

func (s *Store) fromGraph(ctx context.Context, userID uuid.UUID) ([]uuid.UUID, error) {
	rows, err := s.graph.Read(ctx, followingQuery, map[string]any{"id": userID.String()})
	if err != nil {
		return nil, err
	}
	if len(rows) == 0 {
		return nil, errNotLoaded
	}
	ids := make([]uuid.UUID, 0, len(rows))
	for _, row := range rows {
		if row[0] == nil {
			continue
		}
		id, err := uuid.Parse(fmt.Sprint(row[0]))
		if err != nil {
			return nil, fmt.Errorf("follow graph peer id: %w", err)
		}
		ids = append(ids, id)
	}
	return ids, nil
}
