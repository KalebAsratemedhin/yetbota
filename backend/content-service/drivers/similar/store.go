package similar

import (
	"context"
	"fmt"
	"sort"
	"strconv"

	"github.com/google/uuid"

	"github.com/yetbota/content-service/drivers/falkor"
)

// Edges are written one way by ai-service; matching both directions also finds
// newer posts that point at this one.
const neighborsQuery = `
	MATCH (:Post {id: $id})-[s:SIMILAR]-(p:Post)
	WHERE p.id <> $id
	RETURN p.id, max(s.score)`

type Store struct {
	graph *falkor.Client
}

func New(graph *falkor.Client) *Store {
	return &Store{graph: graph}
}

// Neighbors returns unique similar post IDs for seed, highest score first.
func (s *Store) Neighbors(ctx context.Context, seedID uuid.UUID) (ids []uuid.UUID, scores []float64, err error) {
	rows, err := s.graph.Read(ctx, neighborsQuery, map[string]any{"id": seedID.String()})
	if err != nil {
		return nil, nil, err
	}
	type pair struct {
		id    uuid.UUID
		score float64
	}
	ordered := make([]pair, 0, len(rows))
	for _, row := range rows {
		if len(row) != 2 {
			return nil, nil, fmt.Errorf("similar edge: want 2 columns, got %d", len(row))
		}
		id, err := uuid.Parse(fmt.Sprint(row[0]))
		if err != nil {
			return nil, nil, fmt.Errorf("similar edge id: %w", err)
		}
		// FalkorDB sends floats as strings.
		score, err := strconv.ParseFloat(fmt.Sprint(row[1]), 64)
		if err != nil {
			return nil, nil, fmt.Errorf("similar edge score: %w", err)
		}
		ordered = append(ordered, pair{id: id, score: score})
	}
	sort.Slice(ordered, func(i, j int) bool {
		if ordered[i].score == ordered[j].score {
			return ordered[i].id.String() > ordered[j].id.String()
		}
		return ordered[i].score > ordered[j].score
	})
	ids = make([]uuid.UUID, len(ordered))
	scores = make([]float64, len(ordered))
	for i, p := range ordered {
		ids[i], scores[i] = p.id, p.score
	}
	return ids, scores, nil
}
