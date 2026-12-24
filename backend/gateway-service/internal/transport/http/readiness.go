package httptransport

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/yetbota/gateway-service/internal/transport/http/shared"
)

// readiness reports each service's liveness. It is always 200: with one service
// down the gateway still serves the others, so the status is only "degraded".
func readiness(upstreams map[string]string) http.Handler {
	client := &http.Client{}
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 3*time.Second)
		defer cancel()

		var (
			mu     sync.Mutex
			wg     sync.WaitGroup
			status = "ok"
			deps   = map[string]string{}
		)
		for name, baseURL := range upstreams {
			wg.Add(1)
			go func() {
				defer wg.Done()
				err := checkHealth(ctx, client, baseURL)
				mu.Lock()
				defer mu.Unlock()
				if err == nil {
					deps[name] = "ok"
					return
				}
				shared.LoggerFromContext(ctx).Warn("upstream_unhealthy", "upstream", name, "err", err.Error())
				deps[name] = "unavailable"
				status = "degraded"
			}()
		}
		wg.Wait()

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{"status": status, "dependencies": deps})
	})
}

func checkHealth(ctx context.Context, client *http.Client, baseURL string) error {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, strings.TrimRight(baseURL, "/")+"/healthz", nil)
	if err != nil {
		return err
	}
	res, err := client.Do(req)
	if err != nil {
		return err
	}
	defer res.Body.Close()
	if res.StatusCode != http.StatusOK {
		return fmt.Errorf("status %d", res.StatusCode)
	}
	return nil
}
