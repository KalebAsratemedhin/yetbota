package shared

import (
	"context"
	"net"
	"net/http"
	"strings"
)

// ClientIPFromContext returns the address resolved by ClientIP.
func ClientIPFromContext(ctx context.Context) string {
	ip, _ := ctx.Value(clientIPKey).(string)
	return ip
}

// ClientIP resolves the caller's address. Each trusted proxy appends the address
// it saw to X-Forwarded-For, so with n trusted hops the client is the nth entry
// from the right; anything further left was sent by the client and is ignored.
func ClientIP(trustedHops int, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ip, _, err := net.SplitHostPort(r.RemoteAddr)
		if err != nil {
			ip = r.RemoteAddr
		}
		if trustedHops > 0 {
			chain := strings.Split(strings.Join(r.Header.Values("X-Forwarded-For"), ","), ",")
			if i := len(chain) - trustedHops; i >= 0 {
				if parsed := net.ParseIP(strings.TrimSpace(chain[i])); parsed != nil {
					ip = parsed.String()
				}
			}
		}
		next.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), clientIPKey, ip)))
	})
}
