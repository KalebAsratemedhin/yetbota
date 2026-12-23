package post

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/google/uuid"

	domain "github.com/yetbota/content-service/internal/domain/post"
)

type brokenGraph struct{}

func (brokenGraph) FollowingIDs(context.Context, uuid.UUID) ([]uuid.UUID, error) {
	return nil, errors.New("down")
}

func (brokenGraph) Neighbors(context.Context, uuid.UUID) ([]uuid.UUID, []float64, error) {
	return nil, nil, errors.New("down")
}

// recentOnly serves ListRecent; any other repository call would panic.
type recentOnly struct {
	domain.Repository
	posts []domain.Post
}

func (r recentOnly) ListRecent(context.Context, time.Time, int) ([]domain.Post, error) {
	return r.posts, nil
}

func TestGraphOutageDegradesInsteadOfFailing(t *testing.T) {
	s := &Service{
		posts:   recentOnly{posts: []domain.Post{{ID: uuid.New(), CreatedAt: time.Now()}}},
		follows: brokenGraph{}, similar: brokenGraph{},
		feed: FeedConfig{Gravity: 1.5, LookbackDays: 14, CandidateLimit: 10},
	}
	items, _, err := s.buildHomeFeedItems(context.Background(), FeedInput{ViewerID: uuid.New()}, false)
	if err != nil || len(items) != 1 {
		t.Fatalf("feed: items=%d err=%v", len(items), err)
	}
	ids, _, err := s.graphNeighbors(context.Background(), uuid.New())
	if err != nil || len(ids) != 0 {
		t.Fatalf("related: ids=%v err=%v", ids, err)
	}
}
