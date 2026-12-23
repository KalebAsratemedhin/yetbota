-- +goose Up
-- Source of truth for follows. FalkorDB holds a rebuildable copy for graph reads.
CREATE TABLE IF NOT EXISTS follows (
    follower_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    followee_id UUID NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (follower_id, followee_id),
    CHECK (follower_id <> followee_id)
);

CREATE INDEX IF NOT EXISTS follows_following_idx ON follows (follower_id, created_at DESC, followee_id DESC);
CREATE INDEX IF NOT EXISTS follows_followers_idx ON follows (followee_id, created_at DESC, follower_id DESC);

-- Pairs whose graph copy may be out of date. The syncer applies the pair's
-- *current* state, so order and repeats do not matter. No FK: rows must
-- outlive deleted users so their edges get removed from the graph.
CREATE TABLE IF NOT EXISTS follow_graph_pending (
    follower_id UUID NOT NULL,
    followee_id UUID NOT NULL,
    version BIGINT NOT NULL DEFAULT 1,
    PRIMARY KEY (follower_id, followee_id)
);

-- A trigger (not app code) so cascaded account deletes are captured too.
-- +goose StatementBegin
CREATE OR REPLACE FUNCTION enqueue_follow_graph_sync() RETURNS trigger AS $$
DECLARE
    r follows%ROWTYPE;
BEGIN
    IF TG_OP = 'DELETE' THEN r := OLD; ELSE r := NEW; END IF;
    INSERT INTO follow_graph_pending (follower_id, followee_id)
    VALUES (r.follower_id, r.followee_id)
    ON CONFLICT (follower_id, followee_id)
    DO UPDATE SET version = follow_graph_pending.version + 1;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;
-- +goose StatementEnd

DROP TRIGGER IF EXISTS follows_graph_sync ON follows;
CREATE TRIGGER follows_graph_sync
AFTER INSERT OR DELETE ON follows
FOR EACH ROW EXECUTE FUNCTION enqueue_follow_graph_sync();

-- +goose Down
DROP TABLE IF EXISTS follows;
DROP TABLE IF EXISTS follow_graph_pending;
DROP FUNCTION IF EXISTS enqueue_follow_graph_sync();
