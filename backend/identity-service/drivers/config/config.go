package config

import (
	"fmt"
	"os"
	"strings"

	"gopkg.in/yaml.v3"
)

type Config struct {
	HTTP           HTTPConfig       `yaml:"http"`
	Postgres       PostgresConfig   `yaml:"postgres"`
	FalkorDB       FalkorDBConfig   `yaml:"falkordb"`
	Cloudinary     CloudinaryConfig `yaml:"cloudinary"`
	JWT            JWTConfig        `yaml:"jwt"`
	CORS           CORSConfig       `yaml:"cors"`
	Internal       InternalConfig   `yaml:"internal"`
	MigrateOnStart bool             `yaml:"migrate_on_start"`
}

type InternalConfig struct {
	ServiceToken string `yaml:"service_token"`
}

type HTTPConfig struct {
	Addr string `yaml:"addr"`
}

type PostgresConfig struct {
	URL string `yaml:"url"`
}

// FalkorDBConfig is optional: with no URL the service runs on its fallbacks.
type FalkorDBConfig struct {
	URL   string `yaml:"url"`
	Graph string `yaml:"graph"`
}

type CloudinaryConfig struct {
	CloudName string `yaml:"cloud_name"`
	APIKey    string `yaml:"api_key"`
	APISecret string `yaml:"api_secret"`
	Folder    string `yaml:"folder"`
}

type JWTConfig struct {
	Secret           string `yaml:"secret"`
	AccessTTLMinutes int    `yaml:"access_ttl_minutes"`
	RefreshTTLDays   int    `yaml:"refresh_ttl_days"`
	TTLHours         int    `yaml:"ttl_hours"`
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
	if v := os.Getenv("DATABASE_URL"); v != "" {
		cfg.Postgres.URL = v
	}
	if v := os.Getenv("HTTP_ADDR"); v != "" {
		cfg.HTTP.Addr = v
	}
	if v := os.Getenv("PORT"); v != "" {
		if v[0] == ':' {
			cfg.HTTP.Addr = v
		} else {
			cfg.HTTP.Addr = ":" + v
		}
	}
	if v := os.Getenv("JWT_SECRET"); v != "" {
		cfg.JWT.Secret = v
	}
	if v := os.Getenv("MIGRATE_ON_START"); v != "" {
		cfg.MigrateOnStart = v == "1" || v == "true" || v == "TRUE"
	}
	if v := os.Getenv("CORS_ALLOWED_ORIGINS"); v != "" {
		var origins []string
		for _, part := range strings.Split(v, ",") {
			part = strings.TrimSpace(part)
			if part != "" {
				origins = append(origins, part)
			}
		}
		cfg.CORS.AllowedOrigins = origins
	}
	if v, ok := os.LookupEnv("FALKORDB_URL"); ok {
		cfg.FalkorDB.URL = v // may be empty, to disable
	}
	if v := os.Getenv("FALKORDB_GRAPH"); v != "" {
		cfg.FalkorDB.Graph = v
	}
	if v := os.Getenv("CLOUDINARY_CLOUD_NAME"); v != "" {
		cfg.Cloudinary.CloudName = v
	}
	if v := os.Getenv("CLOUDINARY_API_KEY"); v != "" {
		cfg.Cloudinary.APIKey = v
	}
	if v := os.Getenv("CLOUDINARY_API_SECRET"); v != "" {
		cfg.Cloudinary.APISecret = v
	}
	if v := os.Getenv("CLOUDINARY_FOLDER"); v != "" {
		cfg.Cloudinary.Folder = v
	}
	if v := os.Getenv("INTERNAL_SERVICE_TOKEN"); v != "" {
		cfg.Internal.ServiceToken = v
	}
	if cfg.HTTP.Addr == "" {
		cfg.HTTP.Addr = ":8081"
	}
	if cfg.JWT.AccessTTLMinutes <= 0 {
		if cfg.JWT.TTLHours > 0 {
			cfg.JWT.AccessTTLMinutes = cfg.JWT.TTLHours * 60
		} else {
			cfg.JWT.AccessTTLMinutes = 15
		}
	}
	if cfg.JWT.RefreshTTLDays <= 0 {
		cfg.JWT.RefreshTTLDays = 30
	}
	if cfg.FalkorDB.Graph == "" {
		cfg.FalkorDB.Graph = "yetbota"
	}
	if cfg.Cloudinary.Folder == "" {
		cfg.Cloudinary.Folder = "yetbota/avatars"
	}
	if cfg.JWT.Secret == "" {
		return Config{}, fmt.Errorf("jwt.secret is required")
	}
	if cfg.Postgres.URL == "" {
		return Config{}, fmt.Errorf("postgres.url is required")
	}
	return cfg, nil
}
