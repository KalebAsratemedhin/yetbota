package httptransport

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httputil"
	"net/url"
	"time"

	"github.com/yetbota/gateway-service/internal/transport/http/shared"
)

// Headers that services trust from each other. They are stripped from outside
// requests, except on the way to ai-service: the website's server uses them to
// vouch for public chat visitors, and ai-service ignores them unless the token
// is valid.
var internalHeaders = []string{"X-Service-Token", "X-Visitor-Id", "X-Client-IP"}

func newTransport(timeout time.Duration) *http.Transport {
	t := http.DefaultTransport.(*http.Transport).Clone()
	t.DialContext = (&net.Dialer{Timeout: 5 * time.Second, KeepAlive: 30 * time.Second}).DialContext
	t.ResponseHeaderTimeout = timeout
	t.MaxIdleConnsPerHost = 50  // default 2 is too few when all traffic goes to three hosts
	t.DisableCompression = true // pass bodies through untouched
	return t
}

func newProxy(name, baseURL string, passInternalHeaders bool, transport http.RoundTripper) (http.Handler, error) {
	target, err := url.Parse(baseURL)
	if err != nil {
		return nil, fmt.Errorf("parse %s url: %w", name, err)
	}
	return &httputil.ReverseProxy{
		Transport: transport,
		Rewrite: func(pr *httputil.ProxyRequest) {
			pr.SetURL(target)
			if !passInternalHeaders {
				for _, h := range internalHeaders {
					pr.Out.Header.Del(h)
				}
			}
			// The gateway answers CORS itself; without Origin, services add no
			// CORS headers that would duplicate ours.
			pr.Out.Header.Del("Origin")
			pr.Out.Header.Set("X-Forwarded-For", shared.ClientIPFromContext(pr.In.Context()))
			pr.Out.Header.Set("X-Request-ID", shared.RequestIDFromContext(pr.In.Context()))
		},
		ModifyResponse: func(res *http.Response) error {
			res.Header.Del("X-Request-ID") // already set by AccessLog
			return nil
		},
		ErrorHandler: func(w http.ResponseWriter, r *http.Request, err error) {
			if r.Context().Err() != nil {
				w.WriteHeader(499) // client went away; the status only reaches our log
				return
			}
			var tooLarge *http.MaxBytesError
			if errors.As(err, &tooLarge) {
				writeBodyTooLarge(w)
				return
			}
			shared.LoggerFromContext(r.Context()).Error("upstream_error", "upstream", name, "err", err.Error())
			var netErr net.Error
			if errors.Is(err, context.DeadlineExceeded) || (errors.As(err, &netErr) && netErr.Timeout()) {
				shared.WriteError(w, http.StatusGatewayTimeout, "UPSTREAM_TIMEOUT", "the service took too long to respond")
				return
			}
			shared.WriteError(w, http.StatusBadGateway, "UNAVAILABLE", "the service is temporarily unavailable")
		},
	}, nil
}
