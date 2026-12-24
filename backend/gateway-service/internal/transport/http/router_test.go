package httptransport

import (
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/yetbota/gateway-service/drivers/config"
)

const origin = "http://localhost:3000"

// echoUpstream reports what it received, and sets the headers real services set.
func echoUpstream(t *testing.T, name string) string {
	t.Helper()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if _, err := io.Copy(io.Discard, r.Body); err != nil {
			return
		}
		if o := r.Header.Get("Origin"); o != "" {
			w.Header().Set("Access-Control-Allow-Origin", o)
		}
		w.Header().Set("X-Request-ID", r.Header.Get("X-Request-ID"))
		w.Header().Set("X-Upstream", name)
		_ = json.NewEncoder(w).Encode(map[string]any{"uri": r.RequestURI, "headers": r.Header})
	}))
	t.Cleanup(srv.Close)
	return srv.URL
}

func testConfig(t *testing.T) config.Config {
	return config.Config{
		HTTP: config.HTTPConfig{MaxBodyBytes: 16},
		Upstreams: config.UpstreamsConfig{
			Identity: echoUpstream(t, "identity"), Content: echoUpstream(t, "content"), AI: echoUpstream(t, "ai"),
			TimeoutSeconds: 5,
		},
		CORS: config.CORSConfig{AllowedOrigins: []string{origin}},
	}
}

func start(t *testing.T, cfg config.Config) string {
	t.Helper()
	h, err := NewHandler(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewServer(h)
	t.Cleanup(srv.Close)
	return srv.URL
}

func do(t *testing.T, method, url string, body io.Reader, headers map[string]string) *http.Response {
	t.Helper()
	req, err := http.NewRequest(method, url, body)
	if err != nil {
		t.Fatal(err)
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	res, err := http.DefaultTransport.RoundTrip(req) // does not follow redirects
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { res.Body.Close() })
	return res
}

func TestRouting(t *testing.T) {
	gw := start(t, testConfig(t))
	for _, tc := range []struct{ method, path, upstream string }{
		{"POST", "/auth/signin", "identity"},
		{"DELETE", "/auth/me/avatar", "identity"},
		{"GET", "/users/leaderboard", "identity"},
		{"GET", "/users/u1", "identity"},
		{"GET", "/users/u1/followers", "identity"},
		{"GET", "/users/u1/posts?limit=5", "content"},
		{"GET", "/me/bookmarks", "content"},
		{"GET", "/feed?lat=9.0&lng=38.7", "content"},
		{"POST", "/media/sign", "content"},
		{"GET", "/posts", "content"},
		{"GET", "/posts/p1/comments", "content"},
		{"GET", "/comments/c1/replies", "content"},
		{"GET", "/hashtags/a%2Fb/posts", "content"},
		{"GET", "/hashtags/%E1%89%A1%E1%8A%93/posts", "content"},
		{"GET", "/creators/trending", "content"},
		{"GET", "/places", "content"},
		{"GET", "/places/top", "content"},
		{"POST", "/questions", "content"},
		{"GET", "/questions/q1", "content"},
		{"PATCH", "/answers/a1", "content"},
		{"POST", "/chat", "ai"},
	} {
		t.Run(tc.method+" "+tc.path, func(t *testing.T) {
			res := do(t, tc.method, gw+tc.path, nil, nil)
			if got := res.Header.Get("X-Upstream"); got != tc.upstream {
				t.Fatalf("upstream = %q (status %d), want %q", got, res.StatusCode, tc.upstream)
			}
			var echo struct{ URI string }
			if err := json.NewDecoder(res.Body).Decode(&echo); err != nil {
				t.Fatal(err)
			}
			if echo.URI != tc.path {
				t.Errorf("forwarded %q, want %q", echo.URI, tc.path)
			}
		})
	}
}

func TestPrivatePathsAreNotProxied(t *testing.T) {
	gw := start(t, testConfig(t))
	for _, path := range []string{
		"/", "/internal/places/attach", "/internal/reputation/score", "/auth/introspect",
		"/posts/../internal/places/attach",
		"/posts/%2e%2e/internal/places/attach",
		"/posts/..%2Finternal/places/attach",
		"/auth/x/../introspect",
		"/auth/%69ntrospect",
		"/auth//introspect",
	} {
		res := do(t, "POST", gw+path, nil, nil)
		if up := res.Header.Get("X-Upstream"); up != "" {
			t.Errorf("%s reached %s", path, up)
		}
	}
}

func TestForwardedHeaders(t *testing.T) {
	cfg := testConfig(t)
	cfg.HTTP.TrustedProxyHops = 1
	res := do(t, "GET", start(t, cfg)+"/feed", nil, map[string]string{
		"Authorization":   "Bearer abc",
		"Origin":          origin,
		"X-Request-ID":    "req-1",
		"X-Service-Token": "stolen",
		"X-Visitor-Id":    "v",
		"X-Client-IP":     "1.1.1.1",
		"X-Forwarded-For": "6.6.6.6, 203.0.113.9",
	})
	var echo struct{ Headers http.Header }
	if err := json.NewDecoder(res.Body).Decode(&echo); err != nil {
		t.Fatal(err)
	}
	for name, want := range map[string]string{
		"Authorization":   "Bearer abc",
		"X-Request-Id":    "req-1",
		"X-Forwarded-For": "203.0.113.9", // not the forged leftmost entry
		"X-Service-Token": "",
		"X-Visitor-Id":    "",
		"X-Client-Ip":     "",
	} {
		if got := echo.Headers.Get(name); got != want {
			t.Errorf("%s = %q, want %q", name, got, want)
		}
	}
	// Browsers reject a duplicated Allow-Origin.
	if got := res.Header.Values("Access-Control-Allow-Origin"); len(got) != 1 || got[0] != origin {
		t.Errorf("Access-Control-Allow-Origin = %v", got)
	}
	if got := res.Header.Values("X-Request-ID"); len(got) != 1 {
		t.Errorf("X-Request-ID = %v", got)
	}
}

func TestChatKeepsVisitorHeaders(t *testing.T) {
	want := map[string]string{"X-Service-Token": "tok", "X-Visitor-Id": "v1", "X-Client-Ip": "203.0.113.7"}
	res := do(t, "POST", start(t, testConfig(t))+"/chat", nil, want)
	var echo struct{ Headers http.Header }
	if err := json.NewDecoder(res.Body).Decode(&echo); err != nil {
		t.Fatal(err)
	}
	for name, v := range want {
		if got := echo.Headers.Get(name); got != v {
			t.Errorf("%s = %q, want %q", name, got, v)
		}
	}
}

func TestCORSPreflight(t *testing.T) {
	gw := start(t, testConfig(t))
	res := do(t, "OPTIONS", gw+"/posts", nil, map[string]string{"Origin": origin})
	if res.StatusCode != 204 || res.Header.Get("Access-Control-Allow-Origin") != origin {
		t.Errorf("allowed origin: status %d headers %v", res.StatusCode, res.Header)
	}
	res = do(t, "OPTIONS", gw+"/posts", nil, map[string]string{"Origin": "https://evil.example"})
	if got := res.Header.Get("Access-Control-Allow-Origin"); got != "" {
		t.Errorf("foreign origin allowed: %q", got)
	}
}

func TestBodyLimit(t *testing.T) {
	gw := start(t, testConfig(t))
	big := strings.Repeat("x", 1<<20)
	if res := do(t, "POST", gw+"/posts", strings.NewReader(big), nil); res.StatusCode != 413 {
		t.Errorf("known length: status %d", res.StatusCode)
	}
	// Hiding the type makes the client send it chunked, with no Content-Length.
	if res := do(t, "POST", gw+"/posts", io.MultiReader(strings.NewReader(big)), nil); res.StatusCode != 413 {
		t.Errorf("chunked: status %d", res.StatusCode)
	}
	if res := do(t, "POST", gw+"/posts", strings.NewReader("small"), nil); res.StatusCode != 200 {
		t.Errorf("small body: status %d", res.StatusCode)
	}
}

func TestRateLimit(t *testing.T) {
	cfg := testConfig(t)
	cfg.RateLimit.RequestsPerMinute = 2
	cfg.HTTP.TrustedProxyHops = 1
	gw := start(t, cfg)
	from := func(ip string) *http.Response {
		return do(t, "GET", gw+"/feed", nil, map[string]string{"X-Forwarded-For": ip})
	}
	from("203.0.113.1")
	from("203.0.113.1")
	res := from("203.0.113.1")
	if res.StatusCode != 429 || res.Header.Get("Retry-After") == "" {
		t.Errorf("third request: status %d, Retry-After %q", res.StatusCode, res.Header.Get("Retry-After"))
	}
	if res := from("203.0.113.2"); res.StatusCode != 200 {
		t.Errorf("other client: status %d", res.StatusCode)
	}
	if res := do(t, "POST", gw+"/chat", nil, map[string]string{"X-Forwarded-For": "203.0.113.1"}); res.StatusCode != 200 {
		t.Errorf("chat: status %d", res.StatusCode)
	}
	if res := do(t, "GET", gw+"/healthz", nil, map[string]string{"X-Forwarded-For": "203.0.113.1"}); res.StatusCode != 200 {
		t.Errorf("healthz: status %d", res.StatusCode)
	}
}

func TestUpstreamFailures(t *testing.T) {
	cfg := testConfig(t)
	dead := httptest.NewServer(nil)
	dead.Close()
	cfg.Upstreams.AI = dead.URL
	release := make(chan struct{})
	slow := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { <-release }))
	t.Cleanup(slow.Close)
	t.Cleanup(func() { close(release) })
	cfg.Upstreams.Content = slow.URL
	cfg.Upstreams.TimeoutSeconds = 1
	gw := start(t, cfg)

	if res := do(t, "POST", gw+"/chat", nil, nil); res.StatusCode != 502 {
		t.Errorf("dead upstream: status %d", res.StatusCode)
	}
	began := time.Now()
	if res := do(t, "GET", gw+"/feed", nil, nil); res.StatusCode != 504 {
		t.Errorf("slow upstream: status %d after %s", res.StatusCode, time.Since(began))
	}

	res := do(t, "GET", gw+"/readyz", nil, nil)
	var ready struct {
		Status       string
		Dependencies map[string]string
	}
	if err := json.NewDecoder(res.Body).Decode(&ready); err != nil {
		t.Fatal(err)
	}
	if res.StatusCode != 200 || ready.Status != "degraded" ||
		ready.Dependencies["ai"] != "unavailable" || ready.Dependencies["identity"] != "ok" {
		t.Errorf("readyz = %d %+v", res.StatusCode, ready)
	}
}
