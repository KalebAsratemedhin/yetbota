package main

import (
	"context"
	"flag"
	"log/slog"
	"net/url"
	"os"
	"os/signal"
	"syscall"

	httpserver "github.com/yetbota/content-service/cmd/http"
	"github.com/yetbota/content-service/drivers/cloudinary"
	"github.com/yetbota/content-service/drivers/config"
	"github.com/yetbota/content-service/drivers/envfile"
	"github.com/yetbota/content-service/drivers/falkor"
	"github.com/yetbota/content-service/drivers/follow"
	"github.com/yetbota/content-service/drivers/identity"
	"github.com/yetbota/content-service/drivers/logger"
	"github.com/yetbota/content-service/drivers/postgres"
	"github.com/yetbota/content-service/drivers/rabbitmq"
	"github.com/yetbota/content-service/drivers/similar"
	"github.com/yetbota/content-service/internal/services/endpoint"
	placerepo "github.com/yetbota/content-service/internal/services/repository/place"
	postrepo "github.com/yetbota/content-service/internal/services/repository/post"
	qarepo "github.com/yetbota/content-service/internal/services/repository/qa"
	placeuc "github.com/yetbota/content-service/internal/services/usecase/place"
	postuc "github.com/yetbota/content-service/internal/services/usecase/post"
	qauc "github.com/yetbota/content-service/internal/services/usecase/qa"
	httptransport "github.com/yetbota/content-service/internal/transport/http"
	internalapi "github.com/yetbota/content-service/internal/transport/http/internalapi"
	placeshttp "github.com/yetbota/content-service/internal/transport/http/places"
	postshttp "github.com/yetbota/content-service/internal/transport/http/posts"
	qahttp "github.com/yetbota/content-service/internal/transport/http/qa"
	"github.com/yetbota/content-service/internal/transport/http/shared"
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
	signer := cloudinary.NewSigner(cfg.Cloudinary, cfg.Media.MaxUploadBytes)
	log.Info("config_loaded",
		"http_addr", cfg.HTTP.Addr,
		"migrate_on_start", cfg.MigrateOnStart,
		"identity_base_url", cfg.Identity.BaseURL,
		"falkordb_configured", cfg.FalkorDB.URL != "",
		"cloudinary_configured", signer.Configured(),
		"max_images", cfg.Media.MaxImages,
		"max_av_duration_sec", cfg.Media.MaxAVDurationSec,
		"max_upload_bytes", cfg.Media.MaxUploadBytes,
		"feed_nearby_km", cfg.Feed.NearbyRadiusKm,
	)

	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	if cfg.MigrateOnStart {
		if err := postgres.Migrate(cfg.Postgres.URL, "migrations"); err != nil {
			log.Error("migrate_failed", "err", err.Error())
			os.Exit(1)
		}
		log.Info("migrate_ok")
	}

	pool, err := postgres.NewPool(ctx, cfg.Postgres.URL)
	if err != nil {
		log.Error("postgres_failed", "err", err.Error())
		os.Exit(1)
	}
	defer pool.Close()
	log.Info("postgres_connected")

	// Connects on first use, so FalkorDB being down never blocks startup.
	graph, err := falkor.New(cfg.FalkorDB.URL, cfg.FalkorDB.Graph)
	if err != nil {
		log.Error("falkordb_config_invalid", "err", err.Error())
		os.Exit(1)
	}
	defer func() { _ = graph.Close() }()

	idClient := identity.NewClient(cfg.Identity.BaseURL)
	repClient := identity.NewReputationClient(cfg.Identity.BaseURL, cfg.Identity.ServiceToken)

	// pub stays nil only when RABBITMQ_URL is unset; a failed first connect
	// is retried on each publish.
	var pub *rabbitmq.Publisher
	if cfg.RabbitMQ.URL == "" {
		log.Warn("rabbitmq_unconfigured", "detail", "RABBITMQ_URL empty; content events will not be published")
	} else {
		pub, err = rabbitmq.NewPublisher(cfg.RabbitMQ.URL)
		if err != nil {
			log.Warn("rabbitmq_unavailable_will_retry", "url_host", rabbitHost(cfg.RabbitMQ.URL), "err", err.Error())
		} else {
			log.Info("rabbitmq_connected", "url_host", rabbitHost(cfg.RabbitMQ.URL))
		}
		defer func() { _ = pub.Close() }()
	}

	postStore := postrepo.New(pool)
	svc := postuc.NewService(
		postStore,
		signer,
		follow.New(graph, pool),
		similar.New(graph),
		repClient,
		pub,
		postuc.FeedConfig{
			Gravity:                 cfg.Feed.Gravity,
			CommentWeight:           cfg.Feed.CommentWeight,
			ShareWeight:             cfg.Feed.ShareWeight,
			BookmarkWeight:          cfg.Feed.BookmarkWeight,
			FollowBoost:             cfg.Feed.FollowBoost,
			GeoD0Km:                 cfg.Feed.GeoD0Km,
			NearbyRadiusKm:          cfg.Feed.NearbyRadiusKm,
			CandidateLimit:          cfg.Feed.CandidateLimit,
			LookbackDays:            cfg.Feed.LookbackDays,
			SuggestedCandidateLimit: cfg.Feed.SuggestedCandidateLimit,
		},
		postuc.TrendingConfig{
			LookbackDays:      cfg.Trending.LookbackDays,
			CandidateLimit:    cfg.Trending.CandidateLimit,
			CreatorEventLimit: cfg.Trending.CreatorEventLimit,
		},
		postuc.ReputationConfig{
			LikeWeight:     cfg.Reputation.LikeWeight,
			CommentWeight:  cfg.Reputation.CommentWeight,
			ShareWeight:    cfg.Reputation.ShareWeight,
			BookmarkWeight: cfg.Reputation.BookmarkWeight,
			DislikeWeight:  cfg.Reputation.DislikeWeight,
			CreateWeight:   cfg.Reputation.CreateWeight,
			Alpha:          cfg.Reputation.Alpha,
			Gravity:        cfg.Reputation.Gravity,
			TimeBaseHours:  cfg.Reputation.TimeBaseHours,
			Scale:          cfg.Reputation.Scale,
			LookbackDays:   cfg.Reputation.LookbackDays,
			CandidateLimit: cfg.Reputation.CandidateLimit,
		},
		cfg.Media.MaxImages,
		cfg.Media.MaxAVDurationSec,
		cfg.Media.DefaultPageSize,
		cfg.Media.MaxPageSize,
		cfg.Media.MaxUploadBytes,
		cfg.Share.PublicBaseURL,
	)

	eps := postshttp.Endpoints{
		SignMedia:          endpoint.MakeSignMediaEndpoint(svc),
		Create:             endpoint.MakeCreatePostEndpoint(svc),
		Update:             endpoint.MakeUpdatePostEndpoint(svc),
		Get:                endpoint.MakeGetPostEndpoint(svc),
		ListUser:           endpoint.MakeListUserPostsEndpoint(svc),
		SetReaction:        endpoint.MakeSetReactionEndpoint(svc),
		AddComment:         endpoint.MakeAddCommentEndpoint(svc),
		ListComments:       endpoint.MakeListCommentsEndpoint(svc),
		ListReplies:        endpoint.MakeListRepliesEndpoint(svc),
		SetCommentReaction: endpoint.MakeSetCommentReactionEndpoint(svc),
		AddBookmark:        endpoint.MakeAddBookmarkEndpoint(svc),
		RemoveBookmark:     endpoint.MakeRemoveBookmarkEndpoint(svc),
		ListBookmarks:      endpoint.MakeListBookmarksEndpoint(svc),
		Share:              endpoint.MakeShareEndpoint(svc),
		Search:             endpoint.MakeSearchEndpoint(svc),
		ListHashtag:        endpoint.MakeListByHashtagEndpoint(svc),
		Feed:               endpoint.MakeFeedEndpoint(svc),
		Related:            endpoint.MakeRelatedEndpoint(svc),
		TrendingPosts:      endpoint.MakeTrendingPostsEndpoint(svc),
		TopPosts:           endpoint.MakeTopPostsEndpoint(svc),
		TrendingCreators:   endpoint.MakeTrendingCreatorsEndpoint(svc),
	}

	qaSvc := qauc.NewService(qarepo.New(pool), pub, cfg.Media.DefaultPageSize, cfg.Media.MaxPageSize)
	qaEps := qahttp.Endpoints{
		CreateQuestion: endpoint.MakeCreateQuestionEndpoint(qaSvc),
		UpdateQuestion: endpoint.MakeUpdateQuestionEndpoint(qaSvc),
		GetQuestion:    endpoint.MakeGetQuestionEndpoint(qaSvc),
		ListQuestions:  endpoint.MakeListQuestionsEndpoint(qaSvc),
		CloseQuestion:  endpoint.MakeCloseQuestionEndpoint(qaSvc),
		QuestionVote:   endpoint.MakeQuestionVoteEndpoint(qaSvc),
		AddAnswer:      endpoint.MakeAddAnswerEndpoint(qaSvc),
		UpdateAnswer:   endpoint.MakeUpdateAnswerEndpoint(qaSvc),
		ListAnswers:    endpoint.MakeListAnswersEndpoint(qaSvc),
		AnswerVote:     endpoint.MakeAnswerVoteEndpoint(qaSvc),
	}

	placeStore := placerepo.New(pool)
	placeSvc := placeuc.NewService(placeStore, postStore, cfg.Media.DefaultPageSize, cfg.Media.MaxPageSize)
	placesEps := placeshttp.Endpoints{
		List:    endpoint.MakeListPlacesEndpoint(placeSvc),
		Top:     endpoint.MakeListTopPlacesEndpoint(placeSvc),
		Get:     endpoint.MakeGetPlaceEndpoint(placeSvc),
		Posts:   endpoint.MakeListPlacePostsEndpoint(placeSvc),
		Entries: endpoint.MakeListPlaceEntriesEndpoint(placeSvc),
	}
	internalEps := internalapi.Endpoints{
		Nearby:    endpoint.MakeInternalNearbyEndpoint(placeSvc),
		Attach:    endpoint.MakeInternalAttachEndpoint(placeSvc),
		Summary:   endpoint.MakeInternalSummaryEndpoint(placeSvc),
		Entries:   endpoint.MakeInternalEntriesEndpoint(placeSvc),
		GetByPost: endpoint.MakeInternalGetByPostEndpoint(placeSvc),
	}

	router := httptransport.NewRouter(eps, qaEps, placesEps, internalEps, idClient, cfg.Identity.ServiceToken,
		shared.Readiness{
			Required: map[string]func(context.Context) error{"postgres": pool.Ping},
			Optional: map[string]func(context.Context) error{"falkordb": graph.Ping},
		})
	handler := shared.AccessLog(shared.CORS(cfg.CORS.AllowedOrigins, router))

	log.Info("listening", "addr", cfg.HTTP.Addr)
	if err := httpserver.ListenAndServe(ctx, cfg.HTTP.Addr, handler); err != nil {
		log.Error("http_server_failed", "err", err.Error())
		os.Exit(1)
	}
	slog.Info("shutdown_complete")
}

// rabbitHost returns only the host of an AMQP URL, so credentials never reach logs.
func rabbitHost(raw string) string {
	u, err := url.Parse(raw)
	if err != nil {
		return "unparseable"
	}
	return u.Host
}
