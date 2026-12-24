package httptransport

import (
	"net/http"
	"strings"

	"github.com/yetbota/gateway-service/drivers/config"
	"github.com/yetbota/gateway-service/internal/transport/http/shared"
)

// Public paths per service. This is an allowlist: a new top-level path in a
// service is unreachable through the gateway until it is added here, which keeps
// /internal/* private. The most specific pattern wins, as in http.ServeMux.
var (
	identityRoutes = []string{
		"/auth/",
		"/users/",
	}
	contentRoutes = []string{
		"/users/{id}/posts",
		"/me/bookmarks",
		"/feed",
		"/media/",
		"/posts", "/posts/",
		"/comments/",
		"/hashtags/",
		"/creators/",
		"/places", "/places/",
		"/questions", "/questions/",
		"/answers/",
	}
	aiRoutes = []string{
		"/chat",
	}
	// Service-to-service endpoints that sit under a public prefix.
	blockedRoutes = []string{
		"/auth/introspect",
	}
)

// NewHandler builds the gateway: routing plus the shared middleware.
func NewHandler(cfg config.Config) (http.Handler, error) {
	mux := http.NewServeMux()
	transport := newTransport(cfg.Upstreams.Timeout())

	upstreams := map[string]string{}
	for _, svc := range []struct {
		name, baseURL string
		routes        []string
	}{
		{"identity", cfg.Upstreams.Identity, identityRoutes},
		{"content", cfg.Upstreams.Content, contentRoutes},
		{"ai", cfg.Upstreams.AI, aiRoutes},
	} {
		proxy, err := newProxy(svc.name, svc.baseURL, svc.name == "ai", transport)
		if err != nil {
			return nil, err
		}
		upstreams[svc.name] = svc.baseURL
		for _, pattern := range svc.routes {
			mux.Handle(pattern, proxy)
		}
	}

	for _, pattern := range blockedRoutes {
		mux.HandleFunc(pattern, notFound)
	}
	mux.HandleFunc("/", notFound)

	api := rejectDotSegments(limitBody(cfg.HTTP.MaxBodyBytes, mux))

	// Health checks skip the rate limit so the platform can always probe.
	root := http.NewServeMux()
	root.HandleFunc("GET /healthz", func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte("ok"))
	})
	root.Handle("GET /readyz", readiness(upstreams))
	// Public chat arrives from the website's server, so all visitors share its IP.
	// ai-service enforces its own per-visitor, per-IP and per-user limits.
	for _, pattern := range aiRoutes {
		root.Handle(pattern, api)
	}
	root.Handle("/", shared.RateLimit(cfg.RateLimit.RequestsPerMinute, api))

	return shared.ClientIP(cfg.HTTP.TrustedProxyHops,
		shared.AccessLog(shared.CORS(cfg.CORS.AllowedOrigins, root))), nil
}

func notFound(w http.ResponseWriter, _ *http.Request) {
	shared.WriteError(w, http.StatusNotFound, "NOT_FOUND", "not found")
}

// rejectDotSegments refuses "." and ".." segments, including encoded ones
// ("%2e%2e") that ServeMux does not clean: anything behind us that decodes them
// could resolve the path outside the allowlist.
func rejectDotSegments(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		for _, seg := range strings.Split(r.URL.Path, "/") {
			if seg == "." || seg == ".." {
				shared.WriteError(w, http.StatusBadRequest, "INVALID_PATH", "invalid path")
				return
			}
		}
		next.ServeHTTP(w, r)
	})
}

func limitBody(maxBytes int64, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.ContentLength > maxBytes {
			writeBodyTooLarge(w)
			return
		}
		r.Body = http.MaxBytesReader(w, r.Body, maxBytes)
		next.ServeHTTP(w, r)
	})
}

func writeBodyTooLarge(w http.ResponseWriter) {
	shared.WriteError(w, http.StatusRequestEntityTooLarge, "BODY_TOO_LARGE", "request body is too large")
}
