package shared

import (
	"net/http"
	"strconv"
	"sync"
	"time"
)

// RateLimit allows perMinute requests per client IP in each one-minute window.
// Counts live in memory, so every gateway instance limits separately.
// perMinute <= 0 disables it.
func RateLimit(perMinute int, next http.Handler) http.Handler {
	if perMinute <= 0 {
		return next
	}
	var (
		mu     sync.Mutex
		counts = map[string]int{}
		resets = time.Now().Add(time.Minute)
	)
	// take returns how long to wait, or 0 when the request is allowed.
	take := func(ip string) time.Duration {
		mu.Lock()
		defer mu.Unlock()
		now := time.Now()
		if !now.Before(resets) {
			counts = map[string]int{} // also drops idle clients
			resets = now.Add(time.Minute)
		}
		if counts[ip] >= perMinute {
			return resets.Sub(now)
		}
		counts[ip]++
		return 0
	}

	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if wait := take(ClientIPFromContext(r.Context())); wait > 0 {
			w.Header().Set("Retry-After", strconv.Itoa(int(wait/time.Second)+1))
			WriteError(w, http.StatusTooManyRequests, "RATE_LIMITED", "too many requests")
			return
		}
		next.ServeHTTP(w, r)
	})
}
