-- name: InsertFollow :exec
INSERT INTO follows (follower_id, followee_id)
VALUES ($1, $2)
ON CONFLICT DO NOTHING;

-- name: DeleteFollow :exec
DELETE FROM follows
WHERE follower_id = $1 AND followee_id = $2;

-- name: ListFollowers :many
SELECT follower_id AS peer_id, created_at FROM follows
WHERE followee_id = sqlc.arg(user_id)
  AND (
    sqlc.narg(cursor_created_at)::timestamptz IS NULL
    OR (created_at, follower_id) < (sqlc.narg(cursor_created_at)::timestamptz, sqlc.narg(cursor_id)::uuid)
  )
ORDER BY created_at DESC, follower_id DESC
LIMIT sqlc.arg(result_limit);

-- name: ListFollowing :many
SELECT followee_id AS peer_id, created_at FROM follows
WHERE follower_id = sqlc.arg(user_id)
  AND (
    sqlc.narg(cursor_created_at)::timestamptz IS NULL
    OR (created_at, followee_id) < (sqlc.narg(cursor_created_at)::timestamptz, sqlc.narg(cursor_id)::uuid)
  )
ORDER BY created_at DESC, followee_id DESC
LIMIT sqlc.arg(result_limit);

-- name: CountFollowers :one
SELECT count(*) FROM follows WHERE followee_id = $1;

-- name: CountFollowing :one
SELECT count(*) FROM follows WHERE follower_id = $1;

-- name: TryFollowSyncLock :one
-- One syncer at a time across all instances; released when the transaction ends.
SELECT pg_try_advisory_xact_lock(7301190001);

-- name: ListPendingFollowSync :many
SELECT p.follower_id, p.followee_id, p.version, f.created_at AS followed_at
FROM follow_graph_pending p
LEFT JOIN follows f USING (follower_id, followee_id)
LIMIT sqlc.arg(result_limit);

-- name: ClearPendingFollowSync :exec
-- Keeps rows whose version moved on while the graph was being written.
DELETE FROM follow_graph_pending
WHERE follower_id = $1 AND followee_id = $2 AND version = $3;

-- name: ListFollowsForRebuild :many
SELECT follower_id, followee_id, created_at FROM follows
WHERE (follower_id, followee_id) > (sqlc.arg(after_follower)::uuid, sqlc.arg(after_followee)::uuid)
ORDER BY follower_id, followee_id
LIMIT sqlc.arg(result_limit);
