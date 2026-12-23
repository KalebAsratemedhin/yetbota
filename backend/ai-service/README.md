# YetBota AI Service

Ingests content on RabbitMQ `*.created` / `*.updated` events: load from Postgres →
embed → upsert Weaviate. Posts also maintain the Related-posts graph in FalkorDB.
Exposes **RAG chat** over the same index.

## Stack

| Piece | Choice |
| --- | --- |
| HTTP | FastAPI + Uvicorn (`:8083`) |
| Postgres | Read posts, comments, questions, answers |
| Embeddings | Gemini `gemini-embedding-001` (768-d via `outputDimensionality`); optional local MiniLM via `EMBEDDING_PROVIDER=local` |
| Vector index | Weaviate, one collection (`kind`, `entity_id`, `parent_id`, …) |
| Related graph | FalkorDB `(:Post)-[:SIMILAR {score}]->(:Post)` |
| Chat LLM | Pluggable (`CHAT_LLM_PROVIDER`): default **Gemini 2.5 Flash**; OpenAI kept as alternate |
| Messaging | `yetbota.events` → queue `ai.content.ingest` |

## Events

| Routing key | Payload IDs | Indexed as |
| --- | --- | --- |
| `post.created` | `post_id` | `kind=post`, then `SIMILAR` edges |
| `post.updated` | `post_id` | Same as create (re-embed) |
| `comment.created` | `comment_id`, `post_id` | `kind=comment`, parent=post |
| `question.created` | `question_id`, optional `post_id` | `kind=question` |
| `question.updated` | `question_id`, optional `post_id` | Same as create (re-embed) |
| `answer.created` | `answer_id`, `question_id` | `kind=answer`, text=`Q:`+`A:` |
| `answer.updated` | `answer_id`, `question_id` | Same as create (re-embed) |

### Failures, retries, backfill

- Malformed payloads are logged (`invalid_content_event*`) and dropped.
- While Weaviate is unavailable, events wait in the retry queue without using up
  attempts (`ingest_waiting_for_dependency`).
- Any other failure is retried via `ai.content.ingest.retry` (30 s delay queue),
  up to 8 attempts (`ingest_failed_will_retry`), then parked in
  `ai.content.ingest.dead` (`ingest_dead_lettered`).
- Trace one item by id: content-service logs `event_published`, this service logs
  `event_received` → `ingest_post_ok`.

Re-ingest existing content (idempotent; one embedding call per item), using
`DATABASE_URL` / `RABBITMQ_URL` from the environment:

```bash
python -m app.scripts.backfill --since 2026-11-01 --dry-run   # count only
python -m app.scripts.backfill --since 2026-11-01 --kinds all  # posts,comments,questions,answers
python -m app.scripts.backfill --kinds all --index-only          # refill Weaviate, no place matching
python -m app.scripts.backfill --replay-dead                   # re-queue dead letters
```

## Hosted Weaviate and FalkorDB

- Neither is needed to start; both connect in the background and reconnect on
  their own. `GET /readyz` shows their state.
- If the Weaviate cluster is deleted or recreated, the collection is created again
  empty: run the `--index-only` backfill. `SIMILAR` edges need nothing, they are
  rebuilt from stored vectors.
- After changing the embedding model or dimensions, set a new
  `WEAVIATE_COLLECTION` and run the same backfill.

## Local setup

```bash
cd backend
docker compose up -d postgres falkordb weaviate rabbitmq

cd ai-service
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
alembic upgrade head
uvicorn app.main:app --reload --port 8083
```

Health: `GET http://localhost:8083/healthz`

Set `GEMINI_API_KEY` in `.env` before using chat (default provider). To use OpenAI
instead: `CHAT_LLM_PROVIDER=openai` and `OPENAI_API_KEY`.

## Chat (RAG)

```bash
curl -s http://localhost:8083/chat \
  -H "Authorization: Bearer $ACCESS_TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"message":"Where should I eat injera?"}'
```

Flow: embed message → cosine search in Weaviate (Postgres full-text search if it is down) → LLM (Gemini by
default) with retrieved snippets → `{ reply, model, sources }`. Optional `history`
(up to 20 user/assistant turns) is forwarded to the LLM.

Access (`app/services/chat_quota.py`): bearer tokens are verified with
identity-service (`IDENTITY_BASE_URL`), 20 messages per 10 minutes. Requests without
one must come from the website (`X-Service-Token`), 3 messages per visitor and 30 per
IP per day. Counts are in Postgres `chat_usage` (`alembic upgrade head`; the Docker
image and `make ai` run it on start).

OpenAPI: `api/openapi.yaml` · Swagger: `http://localhost:8083/docs`
