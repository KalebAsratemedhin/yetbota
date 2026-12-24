package config

import (
	"fmt"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"

	"gopkg.in/yaml.v3"
)

type Config struct {
	HTTP      HTTPConfig      `yaml:"http"`
	Upstreams UpstreamsConfig `yaml:"upstreams"`
	RateLimit RateLimitConfig `yaml:"rate_limit"`
	CORS      CORSConfig      `yaml:"cors"`
}

type HTTPConfig struct {
	Addr             string `yaml:"addr"`
	MaxBodyBytes     int64  `yaml:"max_body_bytes"`
	TrustedProxyHops int    `yaml:"trusted_proxy_hops"`
}

type UpstreamsConfig struct {
	Identity       string `yaml:"identity"`
	Content        string `yaml:"content"`
	AI             string `yaml:"ai"`
	TimeoutSeconds int    `yaml:"timeout_seconds"`
}

func (u UpstreamsConfig) Timeout() time.Duration {
	return time.Duration(u.TimeoutSeconds) * time.Second
}

// RateLimitConfig limits requests per client IP; zero disables it.
type RateLimitConfig struct {
	RequestsPerMinute int `yaml:"requests_per_minute"`
}

type CORSConfig struct {
	AllowedOrigins []string `yaml:"allowed_origins"`
}

func Load(path string) (Config, error) {
	data, err := os.ReadFile(path)
	if err != nil {
		return Config{}, fmt.Errorf("read config: %w", err)
	}
	var cfg Config
	if err := yaml.Unmarshal(data, &cfg); err != nil {
		return Config{}, fmt.Errorf("parse config: %w", err)
	}

	if v := os.Getenv("HTTP_ADDR"); v != "" {
		cfg.HTTP.Addr = v
	}
	if v := os.Getenv("PORT"); v != "" {
		cfg.HTTP.Addr = ":" + strings.TrimPrefix(v, ":")
	}
	for name, dst := range map[string]*string{
		"IDENTITY_BASE_URL": &cfg.Upstreams.Identity,
		"CONTENT_BASE_URL":  &cfg.Upstreams.Content,
		"AI_BASE_URL":       &cfg.Upstreams.AI,
	} {
		if v := strings.TrimSpace(os.Getenv(name)); v != "" {
			*dst = v
		}
	}
	for name, dst := range map[string]*int{
		"UPSTREAM_TIMEOUT_SEC":  &cfg.Upstreams.TimeoutSeconds,
		"TRUSTED_PROXY_HOPS":    &cfg.HTTP.TrustedProxyHops,
		"RATE_LIMIT_PER_MINUTE": &cfg.RateLimit.RequestsPerMinute,
	} {
		if v := os.Getenv(name); v != "" {
			n, err := strconv.Atoi(v)
			if err != nil {
				return Config{}, fmt.Errorf("%s must be an integer", name)
			}
			*dst = n
		}
	}
	if v := os.Getenv("MAX_BODY_BYTES"); v != "" {
		n, err := strconv.ParseInt(v, 10, 64)
		if err != nil {
			return Config{}, fmt.Errorf("MAX_BODY_BYTES must be an integer")
		}
		cfg.HTTP.MaxBodyBytes = n
	}
	if v := os.Getenv("CORS_ALLOWED_ORIGINS"); v != "" {
		cfg.CORS.AllowedOrigins = strings.Split(v, ",") // CORS trims entries
	}

	if cfg.HTTP.Addr == "" {
		cfg.HTTP.Addr = ":8084"
	}
	if cfg.HTTP.MaxBodyBytes <= 0 {
		cfg.HTTP.MaxBodyBytes = 4 << 20
	}
	if cfg.Upstreams.TimeoutSeconds <= 0 {
		cfg.Upstreams.TimeoutSeconds = 60
	}
	if cfg.HTTP.TrustedProxyHops < 0 || cfg.RateLimit.RequestsPerMinute < 0 {
		return Config{}, fmt.Errorf("trusted_proxy_hops and requests_per_minute must not be negative")
	}
	for name, raw := range map[string]string{
		"identity": cfg.Upstreams.Identity,
		"content":  cfg.Upstreams.Content,
		"ai":       cfg.Upstreams.AI,
	} {
		u, err := url.Parse(raw)
		if err != nil || (u.Scheme != "http" && u.Scheme != "https") || u.Host == "" {
			return Config{}, fmt.Errorf("upstreams.%s must be an http(s) URL", name)
		}
	}
	return cfg, nil
}
