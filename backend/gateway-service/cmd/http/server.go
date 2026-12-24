package httpserver

import (
	"context"
	"errors"
	"net/http"
	"time"
)

const readTimeout = 60 * time.Second

// ListenAndServe serves until ctx is done, then drains in-flight requests.
// upstreamTimeout keeps the write deadline longer than the slowest upstream.
func ListenAndServe(ctx context.Context, addr string, handler http.Handler, upstreamTimeout time.Duration) error {
	srv := &http.Server{
		Addr:              addr,
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       readTimeout,
		WriteTimeout:      readTimeout + upstreamTimeout + 30*time.Second,
		IdleTimeout:       120 * time.Second,
	}
	errCh := make(chan error, 1)
	go func() { errCh <- srv.ListenAndServe() }()

	var err error
	select {
	case <-ctx.Done():
		shutdownCtx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = srv.Shutdown(shutdownCtx)
		err = <-errCh
	case err = <-errCh:
	}
	if errors.Is(err, http.ErrServerClosed) {
		return nil
	}
	return err
}
