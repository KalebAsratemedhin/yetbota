-- name: ListFollowingIDs :many
SELECT followee_id FROM follows
WHERE follower_id = $1
ORDER BY created_at DESC, followee_id DESC;
