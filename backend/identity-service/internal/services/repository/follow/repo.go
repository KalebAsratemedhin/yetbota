package follow

import (
	"context"
	"encoding/base64"
	"fmt"
	"strconv"
	"strings"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgtype"
	"github.com/jackc/pgx/v5/pgxpool"

	"github.com/yetbota/identity-service/internal/db"
	"github.com/yetbota/identity-service/internal/domain/apperr"
	domain "github.com/yetbota/identity-service/internal/domain/follow"
)

const (
	defaultPageSize = 20
	maxPageSize     = 50
)

var _ domain.Store = (*Store)(nil)

// Store keeps follows in Postgres. A trigger queues each change for the graph
// copy; onChange only makes that sync happen promptly.
type Store struct {
	q        *db.Queries
	onChange func()
}

func NewStore(pool *pgxpool.Pool, onChange func()) *Store {
	return &Store{q: db.New(pool), onChange: onChange}
}

func (s *Store) Follow(ctx context.Context, followerID, followeeID uuid.UUID) error {
	if err := s.q.InsertFollow(ctx, db.InsertFollowParams{
		FollowerID: pgUUID(followerID), FolloweeID: pgUUID(followeeID),
	}); err != nil {
		return apperr.Wrap(err, apperr.CodeInternal, "follow")
	}
	s.onChange()
	return nil
}

func (s *Store) Unfollow(ctx context.Context, followerID, followeeID uuid.UUID) error {
	if err := s.q.DeleteFollow(ctx, db.DeleteFollowParams{
		FollowerID: pgUUID(followerID), FolloweeID: pgUUID(followeeID),
	}); err != nil {
		return apperr.Wrap(err, apperr.CodeInternal, "unfollow")
	}
	s.onChange()
	return nil
}

func (s *Store) Followers(ctx context.Context, userID uuid.UUID, p domain.ListParams) (domain.EdgePage, error) {
	limit := normalizeLimit(p.Limit)
	at, id, err := cursorParams(p.Cursor)
	if err != nil {
		return domain.EdgePage{}, err
	}
	rows, err := s.q.ListFollowers(ctx, db.ListFollowersParams{
		UserID: pgUUID(userID), CursorCreatedAt: at, CursorID: id, ResultLimit: int32(limit + 1),
	})
	if err != nil {
		return domain.EdgePage{}, apperr.Wrap(err, apperr.CodeInternal, "list followers")
	}
	edges := make([]domain.Cursor, len(rows))
	for i, r := range rows {
		edges[i] = domain.Cursor{CreatedAt: r.CreatedAt.Time, UserID: r.PeerID.Bytes}
	}
	return toPage(edges, limit), nil
}

func (s *Store) Following(ctx context.Context, userID uuid.UUID, p domain.ListParams) (domain.EdgePage, error) {
	limit := normalizeLimit(p.Limit)
	at, id, err := cursorParams(p.Cursor)
	if err != nil {
		return domain.EdgePage{}, err
	}
	rows, err := s.q.ListFollowing(ctx, db.ListFollowingParams{
		UserID: pgUUID(userID), CursorCreatedAt: at, CursorID: id, ResultLimit: int32(limit + 1),
	})
	if err != nil {
		return domain.EdgePage{}, apperr.Wrap(err, apperr.CodeInternal, "list following")
	}
	edges := make([]domain.Cursor, len(rows))
	for i, r := range rows {
		edges[i] = domain.Cursor{CreatedAt: r.CreatedAt.Time, UserID: r.PeerID.Bytes}
	}
	return toPage(edges, limit), nil
}

func (s *Store) CountFollowers(ctx context.Context, userID uuid.UUID) (int64, error) {
	n, err := s.q.CountFollowers(ctx, pgUUID(userID))
	if err != nil {
		return 0, apperr.Wrap(err, apperr.CodeInternal, "count followers")
	}
	return n, nil
}

func (s *Store) CountFollowing(ctx context.Context, userID uuid.UUID) (int64, error) {
	n, err := s.q.CountFollowing(ctx, pgUUID(userID))
	if err != nil {
		return 0, apperr.Wrap(err, apperr.CodeInternal, "count following")
	}
	return n, nil
}

// toPage expects up to limit+1 edges; the extra one signals a next page.
func toPage(edges []domain.Cursor, limit int) domain.EdgePage {
	hasMore := len(edges) > limit
	if hasMore {
		edges = edges[:limit]
	}
	page := domain.EdgePage{UserIDs: make([]uuid.UUID, len(edges))}
	for i, e := range edges {
		page.UserIDs[i] = e.UserID
	}
	if hasMore {
		page.NextCursor = encodeCursor(edges[len(edges)-1])
	}
	return page
}

func pgUUID(id uuid.UUID) pgtype.UUID { return pgtype.UUID{Bytes: id, Valid: true} }

func normalizeLimit(n int) int {
	if n <= 0 {
		return defaultPageSize
	}
	if n > maxPageSize {
		return maxPageSize
	}
	return n
}

func encodeCursor(c domain.Cursor) string {
	raw := fmt.Sprintf("%d|%s", c.CreatedAt.UTC().UnixNano(), c.UserID.String())
	return base64.RawURLEncoding.EncodeToString([]byte(raw))
}

// cursorParams returns NULL params for the first page.
func cursorParams(raw string) (pgtype.Timestamptz, pgtype.UUID, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return pgtype.Timestamptz{}, pgtype.UUID{}, nil
	}
	invalid := apperr.Validation(apperr.Field{
		Field: "cursor", Code: "INVALID", Message: "cursor is invalid",
	})
	b, err := base64.RawURLEncoding.DecodeString(raw)
	if err != nil {
		return pgtype.Timestamptz{}, pgtype.UUID{}, invalid
	}
	nanos, peer, ok := strings.Cut(string(b), "|")
	if !ok {
		return pgtype.Timestamptz{}, pgtype.UUID{}, invalid
	}
	ns, err := strconv.ParseInt(nanos, 10, 64)
	if err != nil {
		return pgtype.Timestamptz{}, pgtype.UUID{}, invalid
	}
	id, err := uuid.Parse(peer)
	if err != nil {
		return pgtype.Timestamptz{}, pgtype.UUID{}, invalid
	}
	return pgtype.Timestamptz{Time: time.Unix(0, ns).UTC(), Valid: true}, pgUUID(id), nil
}
