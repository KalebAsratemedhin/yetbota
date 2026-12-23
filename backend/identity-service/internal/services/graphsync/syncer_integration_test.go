package graphsync

import (
	"context"
	"fmt"
	"log/slog"
	"os"
	"testing"

	"github.com/google/uuid"

	"github.com/yetbota/identity-service/drivers/falkor"
	"github.com/yetbota/identity-service/drivers/postgres"
	domain "github.com/yetbota/identity-service/internal/domain/follow"
	followrepo "github.com/yetbota/identity-service/internal/services/repository/follow"
	userrepo "github.com/yetbota/identity-service/internal/services/repository/user"
)

// Needs throwaway databases:
// TEST_DATABASE_URL=… TEST_FALKORDB_URL=… go test ./internal/services/graphsync/
func TestSyncAgainstRealDatabases(t *testing.T) {
	dbURL, graphURL := os.Getenv("TEST_DATABASE_URL"), os.Getenv("TEST_FALKORDB_URL")
	if dbURL == "" || graphURL == "" {
		t.Skip("TEST_DATABASE_URL / TEST_FALKORDB_URL not set")
	}
	ctx := context.Background()
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	must(postgres.Migrate(dbURL, "../../../migrations"))
	pool, err := postgres.NewPool(ctx, dbURL)
	must(err)
	defer pool.Close()
	graph, err := falkor.New(graphURL, "test_"+uuid.NewString())
	must(err)
	defer graph.Close()

	users := userrepo.New(pool)
	ids := make([]uuid.UUID, 4)
	for i := range ids {
		u, err := users.Create(ctx, "t"+uuid.NewString(), "x", "T")
		must(err)
		ids[i] = u.ID
	}
	a, b, c, d := ids[0], ids[1], ids[2], ids[3]
	syncer := New(pool, graph, slog.Default())
	store := followrepo.NewStore(pool, syncer.Nudge)

	following := func(id uuid.UUID) string {
		t.Helper()
		rows, err := graph.Read(ctx, `MATCH (:User {id:$id})-[:FOLLOWS]->(p) RETURN p.id ORDER BY p.id`, map[string]any{"id": id.String()})
		must(err)
		got := map[string]bool{}
		for _, r := range rows {
			got[fmt.Sprint(r[0])] = true
		}
		out := ""
		for i, id := range ids {
			if got[id.String()] {
				out += string(rune('a' + i))
			}
		}
		return out
	}
	expect := func(id uuid.UUID, want string) {
		t.Helper()
		if got := following(id); got != want {
			t.Fatalf("graph following = %q, want %q", got, want)
		}
	}

	for _, to := range []uuid.UUID{b, c, d, b} { // repeated follow is a no-op
		must(store.Follow(ctx, a, to))
	}
	expect(a, "") // Postgres accepted them before the graph saw anything
	must(syncer.Sync(ctx))
	expect(a, "bcd")

	page, err := store.Following(ctx, a, domain.ListParams{Limit: 2})
	must(err)
	if len(page.UserIDs) != 2 || page.UserIDs[0] != d || page.NextCursor == "" {
		t.Fatalf("page 1: %+v", page)
	}
	page, err = store.Following(ctx, a, domain.ListParams{Limit: 2, Cursor: page.NextCursor})
	must(err)
	if len(page.UserIDs) != 1 || page.UserIDs[0] != b || page.NextCursor != "" {
		t.Fatalf("page 2: %+v", page)
	}
	if n, err := store.CountFollowers(ctx, b); err != nil || n != 1 {
		t.Fatalf("followers %d %v", n, err)
	}

	must(store.Unfollow(ctx, a, b))
	_, err = pool.Exec(ctx, `DELETE FROM users WHERE id = $1`, c) // cascades to follows
	must(err)
	must(syncer.Sync(ctx))
	expect(a, "d")

	// The free tier loses everything on restart: the graph must refill itself.
	_, err = graph.Write(ctx, `MATCH (n) DELETE n`, nil)
	must(err)
	must(syncer.Sync(ctx))
	expect(a, "d")

	var pending int
	must(pool.QueryRow(ctx, `SELECT count(*) FROM follow_graph_pending`).Scan(&pending))
	if pending != 0 {
		t.Fatalf("pending = %d", pending)
	}
}
