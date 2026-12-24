package main

import (
	"context"
	"flag"
	"os"
	"os/signal"
	"syscall"

	httpserver "github.com/yetbota/gateway-service/cmd/http"
	"github.com/yetbota/gateway-service/drivers/config"
	"github.com/yetbota/gateway-service/drivers/envfile"
	"github.com/yetbota/gateway-service/drivers/logger"
	httptransport "github.com/yetbota/gateway-service/internal/transport/http"
)

func main() {
	configPath := flag.String("config", "config.yaml", "path to config file")
	flag.Parse()

	log := logger.New()
	logger.SetDefault(log)

	if err := envfile.LoadDotEnv(); err != nil {
		log.Error("dotenv_load_failed", "err", err.Error())
		os.Exit(1)
	}
	cfg, err := config.Load(*configPath)
	if err != nil {
		log.Error("config_load_failed", "err", err.Error())
		os.Exit(1)
	}
	log.Info("config_loaded",
		"http_addr", cfg.HTTP.Addr,
		"identity_base_url", cfg.Upstreams.Identity,
		"content_base_url", cfg.Upstreams.Content,
		"ai_base_url", cfg.Upstreams.AI,
		"upstream_timeout_sec", cfg.Upstreams.TimeoutSeconds,
		"max_body_bytes", cfg.HTTP.MaxBodyBytes,
		"trusted_proxy_hops", cfg.HTTP.TrustedProxyHops,
		"rate_limit_per_minute", cfg.RateLimit.RequestsPerMinute,
		"cors_origins", len(cfg.CORS.AllowedOrigins),
	)

	handler, err := httptransport.NewHandler(cfg)
	if err != nil {
		log.Error("gateway_setup_failed", "err", err.Error())
		os.Exit(1)
	}

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	log.Info("listening", "addr", cfg.HTTP.Addr)
	if err := httpserver.ListenAndServe(ctx, cfg.HTTP.Addr, handler, cfg.Upstreams.Timeout()); err != nil {
		log.Error("http_server_failed", "err", err.Error())
		os.Exit(1)
	}
	log.Info("shutdown_complete")
}
