// Package falkor is a small FalkorDB client. FalkorDB speaks the Redis protocol,
// so go-redis provides pooling and reconnects; this package adds short timeouts
// and a circuit breaker so an unavailable graph costs callers almost nothing.
//
// This file is mirrored in identity-service and content-service (separate modules).
package falkor

import (
	"context"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/redis/go-redis/v9"
)

// ErrUnavailable means the graph is unconfigured, unreachable, or being skipped
// by the circuit breaker. Callers should fall back, not fail.
var ErrUnavailable = errors.New("falkordb unavailable")

const (
	queryTimeout     = 2 * time.Second
	failureThreshold = 3
	breakerCooldown  = 30 * time.Second
)

type Client struct {
	rdb   *redis.Client
	graph string
	br    breaker
}

// New never dials: the first query opens the connection. An empty URL returns a
// client whose queries all report ErrUnavailable.
func New(rawURL, graph string) (*Client, error) {
	c := &Client{graph: graph, br: breaker{threshold: failureThreshold, cooldown: breakerCooldown, now: time.Now}}
	if strings.TrimSpace(rawURL) == "" {
		return c, nil
	}
	opts, err := redis.ParseURL(rawURL)
	if err != nil {
		// The parse error can quote the URL, which contains the password.
		return nil, errors.New("invalid FALKORDB_URL (expected redis://user:password@host:port)")
	}
	opts.DialTimeout = queryTimeout
	opts.ReadTimeout = queryTimeout
	opts.WriteTimeout = queryTimeout
	opts.PoolTimeout = queryTimeout
	opts.ContextTimeoutEnabled = true
	opts.MaxRetries = 1 // covers a pooled connection the server has since closed
	opts.PoolSize = 10
	opts.ConnMaxIdleTime = 5 * time.Minute
	opts.DisableIdentity = true
	c.rdb = redis.NewClient(opts)
	return c, nil
}

func (c *Client) Configured() bool { return c != nil && c.rdb != nil }

func (c *Client) Close() error {
	if !c.Configured() {
		return nil
	}
	return c.rdb.Close()
}

func (c *Client) Ping(ctx context.Context) error {
	_, err := c.do(ctx, "PING")
	return err
}

// Read runs a read-only Cypher query. A graph that does not exist yet has no rows.
func (c *Client) Read(ctx context.Context, cypher string, params map[string]any) ([][]any, error) {
	return c.query(ctx, "GRAPH.RO_QUERY", cypher, params)
}

func (c *Client) Write(ctx context.Context, cypher string, params map[string]any) ([][]any, error) {
	return c.query(ctx, "GRAPH.QUERY", cypher, params)
}

func (c *Client) query(ctx context.Context, cmd, cypher string, params map[string]any) ([][]any, error) {
	full, err := withParams(cypher, params)
	if err != nil {
		return nil, err
	}
	reply, err := c.do(ctx, cmd, c.graphName(), full)
	if err != nil {
		if strings.Contains(err.Error(), "empty key") {
			return nil, nil
		}
		return nil, err
	}
	return parseRows(reply)
}

func (c *Client) graphName() string {
	if c == nil {
		return ""
	}
	return c.graph
}

func (c *Client) do(ctx context.Context, args ...any) (any, error) {
	if !c.Configured() {
		return nil, fmt.Errorf("%w: not configured", ErrUnavailable)
	}
	if !c.br.allow() {
		return nil, fmt.Errorf("%w: circuit open", ErrUnavailable)
	}
	qctx, cancel := context.WithTimeout(ctx, queryTimeout)
	defer cancel()
	reply, err := c.rdb.Do(qctx, args...).Result()
	switch {
	case err == nil || errors.Is(err, redis.Nil):
		c.br.success()
		return reply, nil
	case ctx.Err() != nil:
		// The caller gave up; that says nothing about FalkorDB's health.
		c.br.release()
		return nil, ctx.Err()
	case isQueryError(err):
		c.br.success()
		return nil, fmt.Errorf("falkordb query: %w", err)
	default:
		c.br.failure()
		return nil, fmt.Errorf("%w: %w", ErrUnavailable, err)
	}
}

// isQueryError reports whether a healthy server rejected this particular query,
// as opposed to the server being unusable for every query.
func isQueryError(err error) bool {
	var re redis.Error
	if !errors.As(err, &re) {
		return false
	}
	msg := re.Error()
	for _, p := range []string{"LOADING", "NOAUTH", "WRONGPASS", "NOPERM", "MASTERDOWN", "READONLY", "OOM", "ERR max number of clients", "ERR unknown command"} {
		if strings.HasPrefix(msg, p) {
			return false
		}
	}
	return true
}

// parseRows reads the verbose reply: [header, rows, stats], or [stats] when the
// query returns nothing.
func parseRows(reply any) ([][]any, error) {
	parts, ok := reply.([]any)
	if !ok {
		return nil, fmt.Errorf("falkordb: unexpected reply %T", reply)
	}
	if len(parts) < 3 {
		return nil, nil
	}
	raw, ok := parts[1].([]any)
	if !ok {
		return nil, fmt.Errorf("falkordb: unexpected rows %T", parts[1])
	}
	rows := make([][]any, 0, len(raw))
	for _, r := range raw {
		row, ok := r.([]any)
		if !ok {
			return nil, fmt.Errorf("falkordb: unexpected row %T", r)
		}
		rows = append(rows, row)
	}
	return rows, nil
}

// withParams prepends FalkorDB's parameter header: "CYPHER id='…' <query>".
func withParams(cypher string, params map[string]any) (string, error) {
	if len(params) == 0 {
		return cypher, nil
	}
	keys := make([]string, 0, len(params))
	for k := range params {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	var b strings.Builder
	b.WriteString("CYPHER ")
	for _, k := range keys {
		b.WriteString(k + "=")
		if err := writeLiteral(&b, params[k]); err != nil {
			return "", fmt.Errorf("falkordb param %s: %w", k, err)
		}
		b.WriteByte(' ')
	}
	b.WriteString(cypher)
	return b.String(), nil
}

var quoteEscaper = strings.NewReplacer(`\`, `\\`, `'`, `\'`)

func writeLiteral(b *strings.Builder, v any) error {
	switch t := v.(type) {
	case string:
		b.WriteString("'" + quoteEscaper.Replace(t) + "'")
	case int64:
		b.WriteString(strconv.FormatInt(t, 10))
	case []map[string]any:
		b.WriteByte('[')
		for i, m := range t {
			if i > 0 {
				b.WriteByte(',')
			}
			keys := make([]string, 0, len(m))
			for k := range m {
				keys = append(keys, k)
			}
			sort.Strings(keys)
			b.WriteByte('{')
			for j, k := range keys {
				if j > 0 {
					b.WriteByte(',')
				}
				b.WriteString(k + ":")
				if err := writeLiteral(b, m[k]); err != nil {
					return err
				}
			}
			b.WriteByte('}')
		}
		b.WriteByte(']')
	default:
		return fmt.Errorf("unsupported type %T", v)
	}
	return nil
}

// breaker opens after threshold consecutive failures, then lets one trial query
// through per cooldown until one succeeds.
type breaker struct {
	mu        sync.Mutex
	threshold int
	cooldown  time.Duration
	now       func() time.Time
	failures  int
	retryAt   time.Time
	trial     bool
}

func (b *breaker) allow() bool {
	b.mu.Lock()
	defer b.mu.Unlock()
	if b.failures < b.threshold {
		return true
	}
	if b.trial || b.now().Before(b.retryAt) {
		return false
	}
	b.trial = true
	return true
}

func (b *breaker) success() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.failures, b.trial = 0, false
}

func (b *breaker) failure() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.failures++
	b.trial = false
	b.retryAt = b.now().Add(b.cooldown)
}

func (b *breaker) release() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.trial = false
}
