# YetBota

YetBota is a crowdsourced **location discovery** platform: people publish place-first reports (a place name, map pin, caption/hashtags, and photos, short video, or audio) so others can learn what a spot is actually like before they go.

It is not a generic social network with optional geo. Every post is about a real place. Those reports power a ranked feed (people you follow and places near you, then broader discovery), a **place directory** that merges same-location posts and keeps AI summaries and tip/change/important notes up to date, Stack Overflow-style **Q&A** tied to posts or map pins, and a **reputation** system so useful local contributors rise. An **assistant** answers questions using the community corpus (posts, comments, questions, answers) via RAG.

The goal is practical local knowledge (hotels, cafés, landmarks, “what changed”), not viral short-form for its own sake.

---

## Repository layout

```
yetbota/
├── frontend/                 # Next.js App Router client
├── backend/
│   ├── identity-service/     # Auth, profiles, follows, reputation
│   ├── content-service/      # Posts, feed, places, Q&A, engagement
│   ├── ai-service/           # Embeddings, place attach, RAG chat
│   ├── gateway-service/      # Optional single public entry point for the APIs
│   └── docker-compose.yml    # Postgres, FalkorDB, Weaviate, RabbitMQ, Adminer
└── practices/                # Design / process references
```

| Surface | Default local URL |
| --- | --- |
| Frontend | `http://localhost:3000` |
| Identity API + Swagger | `http://localhost:8081` · `/swagger/index.html` |
| Content API + Swagger | `http://localhost:8082` · `/swagger/index.html` |
| AI API | `http://localhost:8083` |
| API gateway | `http://localhost:8084` |
| Postgres | `localhost:5433` (`yetbota` / `postgres` / `postgres`) |
| FalkorDB | `redis://localhost:6380` · UI `http://localhost:3001` |
| Weaviate | `http://localhost:8085` |
| RabbitMQ UI | `http://localhost:15672` (`yetbota` / `yetbota`) |
| Adminer | `http://localhost:8080` |

---

## Architecture

### Services

```text
                    ┌─────────────────┐
                    │    Frontend     │
                    │    (Next.js)    │
                    └────────┬────────┘
           Bearer JWT        │
     ┌───────────────────────┼───────────────────────┐
     ▼                       ▼                       ▼
┌─────────────┐       ┌─────────────┐         ┌─────────────┐
│  identity   │◄──────│   content   │────────►│     ai      │
│   (Go)      │introspect (Go)      │ events  │  (Python)   │
└──────┬──────┘       └──────┬──────┘ RabbitMQ└──────┬──────┘
       │                     │                       │
       ▼                     ▼                       ▼
   Postgres              Postgres                 Postgres
   FalkorDB  ──────────► FalkorDB  ◄──────────── FalkorDB
   (follows copy)        (read follows,           (similar edges)
                          similar edges)          Weaviate
                                                  (embeddings)
       │                     │
       └──────── Cloudinary ─┘
            (avatars + post media via signed upload)
```

| Service | Owns | Notable deps |
| --- | --- | --- |
| **identity-service** | Signup/signin, JWT access + opaque refresh, profiles/avatars, follow graph writes, reputation score/levels/badges, public leaderboard | Postgres (follows), FalkorDB (follow graph copy), Cloudinary (avatars) |
| **content-service** | Posts & media metadata, reactions/comments/bookmarks/share, search/hashtags/related, home + trending + top feeds, Q&A, place directory reads, interaction event log → reputation sync | Postgres, FalkorDB (read follows / similar), RabbitMQ publish, Cloudinary sign |
| **ai-service** | Content embeddings, post `similar` edges, place attach/classify/summary, RAG `/chat` | Postgres, Weaviate, FalkorDB, RabbitMQ consume, Gemini (default) |

### API gateway

`gateway-service` (Go, stateless) puts the three APIs behind one URL. Paths are unchanged: `/auth/*` and `/users/*` go to identity, `/chat` to ai, and everything else public (including `/users/{id}/posts` and `/me/bookmarks`) to content. The allowlist is in `internal/transport/http/router.go`; a new top-level path must be added there. `/internal/*` and `/auth/introspect` are not exposed.

It also handles CORS, request ids (`X-Request-ID`, shared with service logs), a body size cap, upstream timeouts, and an optional per-IP rate limit. Token checks stay in the services.

To send the frontend through it, set one URL (and leave `NEXT_PUBLIC_CONTENT_API_BASE_URL` unset; it overrides the content URL when bypassing the gateway):

```bash
NEXT_PUBLIC_API_BASE_URL=http://localhost:8084
```

The Next.js chat route uses the same URL (`AI_API_BASE_URL` overrides it) and needs `INTERNAL_SERVICE_TOKEN` to vouch for public visitors. The gateway passes the service token and visitor headers on `/chat` only, where ai-service verifies them, and strips them everywhere else.

When deployed, set `IDENTITY_BASE_URL`, `CONTENT_BASE_URL`, `AI_BASE_URL` and `CORS_ALLOWED_ORIGINS`. The rate limit is off by default and skips `/chat`, which ai-service limits itself: set `TRUSTED_PROXY_HOPS` to match the host before turning on `RATE_LIMIT_PER_MINUTE`, otherwise all users share the proxy's IP. The gateway only protects the services if they are not also publicly reachable.

Cross-service auth: content and AI validate access tokens by calling identity **introspect** (not local-only JWT verify).

### Data stores

| Store | Role |
| --- | --- |
| **PostgreSQL** | Shared cluster, service-owned tables: users/auth/reputation (identity); posts, media, engagement, Q&A, places (content); AI-side relational needs |
| **FalkorDB** | Graph reads: `(:User)-[:FOLLOWS]->(:User)`, `(:Post)-[:SIMILAR]->(:Post)`. Rebuildable copy, never the only copy |
| **Weaviate** | One vector per post, comment, question and answer: chat RAG and post similarity. Rebuildable from Postgres |
| **RabbitMQ** | `*.created` / `*.updated` (post, comment, question, answer) → `ai.content.ingest` |
| **Cloudinary** | Binary media: client uploads with signatures from identity (avatars) or content (`/media/sign`) |

### Go service shape

### When FalkorDB or Weaviate is down

Both are hosted on free tiers that pause when idle, so no service needs them to start or to answer requests:

| Down | What users see | Recovery |
| --- | --- | --- |
| FalkorDB | Feed reads follows from Postgres; related posts use full-text search | Missed changes are applied within about a minute; an emptied graph is rebuilt |
| Weaviate | Chat retrieves with Postgres full-text search | New content waits in RabbitMQ and is indexed on return |

`GET /healthz` is liveness only (use it for platform health checks). `GET /readyz` lists each dependency and reports `ok`, `degraded` (a fallback is active) or `unavailable` (503: Postgres is down).

Identity and content follow a go-kit layered layout: transport → endpoint → usecase → repository, with drivers for Postgres (sqlc/pgx), FalkorDB, JWT, Cloudinary, and config. Migrations are goose SQL applied on startup.

### Frontend

Next.js App Router, TypeScript, Tailwind, RTK Query talking **directly** to identity and content base URLs by default (CORS on the services), or to the gateway. Session: access + refresh in Redux/`localStorage`, refresh-on-401. Compose flow: `/media/sign` → Cloudinary FormData upload → `POST /posts`.

---

## Features overview

### Accounts & social

- Signup / signin, refresh, logout, password change, account delete
- Public profiles (guests OK); optional-auth follower & following lists
- Follow / unfollow; user search (auth required)
- Avatar upload/delete; reputation score, level, badges; leaderboard

### Places & posts

- Create/edit place-titled posts with lat/lng, hashtags, and media modes: images · images+audio · video
- Signed Cloudinary uploads with size limits advertised on `/media/sign`
- Public post detail, user posts, hashtag and text search, related posts (search + similar graph)
- Reactions, comments (+ one-level replies), bookmarks, share

### Discovery

- Home feed (home → suggested phases) with optional geolocation
- Trending posts & creators; top posts by absolute engagement
- Place directory: list/search/nearby, place detail, attached posts, tip/change/important entries, top places by engagement

### Community & AI

- Questions (optional post / place pin), answers, votes, author close/edit
- AI ingest on content events; place attach + debounced summaries
- RAG assistant chat over ingested community content

---

## Deep dive: feed ranking

Home discovery is a **two-phase, non-ML** ranker on content-service (`GET /feed`). No personalized model: configurable heuristics only.

**Phase `home`.** Candidate pools are merged and de-duplicated:

1. Posts from people you follow (follow graph; follows nobody → recent global), and  
2. Optional **nearby** posts within a configurable radius when the client sends lat/lng.

Candidates are limited by a lookback window (default ~14 days) and a pool-size cap, then scored with Hacker News-style gravity plus YetBota boosts:

```text
engagement = likes + w_c·comments + w_s·shares (+ bookmark weight where configured)
rank = (engagement + 1)^0.8 / (age_hours + 2)^gravity
     × (1 + follow_boost if author is followed)
     × geo_factor          # closer places rank higher when lat/lng present
```

**Phase `suggested`.** When the home pool is empty on first paint, or keyset pagination exhausts it, the feed continues without an age floor: trending-style HN gravity **without** follow/geo boosts, excluding posts already shown in home. The cursor encodes the phase; the response includes `phase` (`home` | `suggested`) so the UI can label the discovery continuation.

Related surfaces reuse pieces of the same idea:

| Endpoint | Difference |
| --- | --- |
| `GET /posts/trending` | Recent window (default 7d), HN gravity, no follow/geo |
| `GET /posts/top` | Absolute engagement (likes+comments+shares+bookmarks), not age-decayed |
| `GET /creators/trending` | Authors ranked from recent interaction events |

Guests get the same feed path with an empty follow graph (recent + suggested).

---

## Deep dive: reputation

Reputation is **earned from how others engage with your posts**, not from self-actions (except a small weight on post create).

1. **content-service** appends rows to `post_interaction_events` on create / like / unlike / dislike / comment / share / bookmark (and inverse kinds where needed). Self-engagement is skipped except create.  
2. Score is recomputed from a time-decayed weighted sum of those events (lookback ~90 days), then **synced to identity-service**, which owns the denormalized `reputation_score`, display **level** bands, and **badges**.  
3. Public profiles and `GET /users/leaderboard` expose the denormalized score; badges are one-shot score milestones (not activity counters).

Intuition: fresher, higher-signal actions (comment / share / bookmark weighted above a like) move the needle more than old likes. Feed ranking still uses denormalized post counters; reputation is a separate author-level ledger.

Levels are display bands over the synced score (e.g. Contributor / Local Guide / Pathfinder thresholds). Identity never re-derives the event log; content remains the source of interaction truth.

---

## Deep dive: AI post processing

AI work is **event-driven**. content-service publishes `*.created` / `*.updated` on RabbitMQ; ai-service consumes `ai.content.ingest`.

**Ingest pipeline (per event)**

1. Load the entity from Postgres (post, comment, question, or answer).  
2. Embed text (default Gemini embeddings; optional local MiniLM).  
3. Upsert into the Weaviate collection (typed by `kind` / `entity_id` / parent) for **RAG chat**.  
4. For **posts only**, a background sync finds cosine neighbors above a min score and replaces outbound `SIMILAR` edges in FalkorDB; this powers **Related posts**, separate from place identity.

**Place directory (posts)**

After embed ingest, ai-service tries to **attach** the post to an existing Place or create one: hybrid geo + name overlap + embedding cutoff. Ambiguous matches do not merge. A post belongs to at most one Place in v1. Membership is *same-place identity*, not the soft `similar` graph.

On attach (and when membership/entries change), AI refreshes the Place **summary** asynchronously (debounced) and may write directory entries classified as `tip`, `change`, or `important`. content-service owns Place reads (`GET /places…`); attach/summary writes go through internal service APIs.

**Chat**

`POST /chat` embeds the user message, retrieves the nearest content chunks from Weaviate, and asks the chat LLM (default Gemini) for a grounded reply plus sources. Optional short history is supported; public visitors get 3 free messages (30 per IP per day) before they must sign in, and signed-in users get 20 per 10 minutes. ai-service enforces this, so the frontend host needs the same `INTERNAL_SERVICE_TOKEN` as ai-service.

---

## Quick start (local)

```bash
# Infra
cd backend && make db-up

# APIs (identity :8081, content :8082, ai :8083, gateway :8084) - hot reload
make up
# or: make run   # if deps already up

# Frontend
cd ../frontend && npm install && npm run dev
```

Configure Cloudinary and JWT secrets via each service’s `.env` / config (see `.env.example` under each service). Seed demo posts against local or deployed APIs with `backend/scripts/seed-demo.sh`.

HTTP contracts live in `backend/*/api/openapi.yaml` and are served via each service’s Swagger UI.
