package shared

import (
	"context"
	"encoding/json"
	"net/http"
	"sync"
	"time"
)

// Readiness reports dependency health. Only a failing Required check makes the
// service unready (503); Optional ones have fallbacks and report "degraded".
type Readiness struct {
	Required map[string]func(context.Context) error
	Optional map[string]func(context.Context) error
}

func (rd Readiness) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	ctx, cancel := context.WithTimeout(r.Context(), 3*time.Second)
	defer cancel()

	var (
		mu     sync.Mutex
		wg     sync.WaitGroup
		status = "ok"
		code   = http.StatusOK
		deps   = map[string]string{}
	)
	run := func(checks map[string]func(context.Context) error, required bool) {
		for name, check := range checks {
			wg.Add(1)
			go func() {
				defer wg.Done()
				err := check(ctx)
				mu.Lock()
				defer mu.Unlock()
				if err == nil {
					deps[name] = "ok"
					return
				}
				deps[name] = "unavailable" // details stay in logs
				if required {
					status, code = "unavailable", http.StatusServiceUnavailable
				} else if status == "ok" {
					status = "degraded"
				}
			}()
		}
	}
	run(rd.Required, true)
	run(rd.Optional, false)
	wg.Wait()

	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	_ = json.NewEncoder(w).Encode(map[string]any{"status": status, "dependencies": deps})
}
