# CBP AI Pipelines

Kafka-driven worker that keeps CBP's course data in sync with KB courses on the iGOT platform.
It lives in the `pipelines/` folder of **cbp-ai-service** and runs in the **same container as the
API**: `start_combined.sh` starts uvicorn and the pipeline side by side (see
[Running inside the API container](#running-inside-the-api-container)).

One pipeline, **content_pipeline**, reads every course event from one topic:

* **PUBLISHED / UPDATED**: indexes the course (its metadata and three Gemini embeddings) into
  `course_metadata_weightage_v2`.
* **RETIRED**: removes the course from `course_metadata_weightage_v2` and from every plan,
  recommendation, suggestion and approval that references it.

Design document: [content pipeline](docs/content_pipeline_design.md)

## Contents

1. [Pipelines supported](#pipelines-supported)
2. [High-level architecture](#high-level-architecture)
3. [Folder structure](#folder-structure)
4. [Prerequisites](#prerequisites)
5. [Configuration](#configuration)
6. [Run locally (without Docker)](#run-locally-without-docker)
7. [Run with Docker](#run-with-docker)
8. [Kafka topics and test messages](#kafka-topics-and-test-messages)
9. [Checking results](#checking-results)
10. [Dead-letter queue (DLQ) and the replay job](#dead-letter-queue-dlq-and-the-replay-job)
11. [Monitoring and DLQ alerts (Prometheus)](#monitoring-and-dlq-alerts-prometheus)
12. [Event format](#event-format)
13. [Processing guarantees](#processing-guarantees)
14. [Health checks (heartbeat)](#health-checks-heartbeat)
15. [Running inside the API container](#running-inside-the-api-container)
16. [Deploying to Kubernetes](#deploying-to-kubernetes)
17. [Operations runbook](#operations-runbook)
18. [Troubleshooting](#troubleshooting)
19. [Adding a new pipeline](#adding-a-new-pipeline)

---

## Pipelines supported

The framework can run any number of pipelines. Each one is a folder plus one line in
`registry.py`, and runs as its own process with its own Kafka topic, consumer group and DLQ topic.

Currently **1 pipeline** and **1 job** are available:

| Pipeline | Topic setting (default) | Consumer group | DLQ topic | Needs Gemini |
|---|---|---|---|---|
| `content_pipeline` | `KAFKA_CONTENT_TOPIC` (`local.aicbp.content.events`) | `aicbp.content_pipeline` | `aicbp.content_pipeline.dlq` | Yes (PUBLISHED / UPDATED only) |

| `operationType` | What it does |
|---|---|
| `PUBLISHED` / `UPDATED` | Reads the course from the KB content read API → 3 Gemini embeddings → replaces its row in `course_metadata_weightage_v2` |
| `RETIRED` | Deletes the row from `course_metadata_weightage_v2`, then removes the course from `recommended_courses`, `suggested_courses`, `cbp_plans` and `approval_request_items` (all statuses), 500 rows per transaction |
| anything else | DLQ as `InvalidEventError` (see [Event format](#event-format)) |

| Job | Consumer group | What it does |
|---|---|---|
| `replay_dlq` | `aicbp.content_pipeline.dlq-replay` | Sends messages from the DLQ topic back to their source topic, with loop protection |

List them from the code:

```bash
uv run python -m pipelines.runner --list
```

For a full reload of the table, or a bulk clean-up of many retired courses, use the batch scripts
in the repository's `scripts/` folder (CSV embedding load and `remove_retired_courses.py`).

---

## High-level architecture

```mermaid
flowchart LR
    subgraph Platform["iGOT platform"]
        KB["KB / content service"]
        READ["KB content read API"]
    end

    subgraph Kafka["Kafka"]
        T[("content topic")]
        D[("aicbp.content_pipeline.dlq")]
    end

    subgraph Workers["cbp-ai-service container"]
        CP["content_pipeline"]
        RJ["replay_dlq job<br/>(run by hand)"]
    end

    subgraph Data["Postgres (pgvector)"]
        CM[("course_metadata_weightage_v2")]
        REF[("recommended_courses · suggested_courses<br/>cbp_plans · approval_request_items")]
    end

    G["Gemini embeddings API"]

    subgraph Mon["Monitoring"]
        KE["kafka-exporter"] --> PR["Prometheus"] --> AM["Alertmanager"]
    end

    KB -- "PUBLISHED / UPDATED / RETIRED" --> T
    T --> CP
    CP -- "PUBLISHED / UPDATED:<br/>read course metadata" --> READ
    CP -- "3 embeddings" --> G
    CP -- "replace course row<br/>(metadata + embeddings)" --> CM
    CP -- "RETIRED: delete course row" --> CM
    CP -- "RETIRED: remove course,<br/>batches of 500" --> REF
    CP -. "invalid message (no retry)<br/>or failed after retries" .-> D
    D --> RJ
    RJ -. "replay to source topic" .-> T
    Kafka -. "topic offsets, consumer lag" .-> KE
```

### Failures, replay and alerts

```mermaid
flowchart LR
    T[["content topic"]] --> P["content_pipeline"]
    P -- "processed" --> OK(["offset committed"])
    P -- "invalid message: at once<br/>other errors: after 4 attempts" --> DLQ[["aicbp.content_pipeline.dlq"]]
    DLQ --> RJ["replay_dlq job<br/>(run by hand after a fix)"]
    RJ -- "send back" --> T

    DLQ -. "offsets, lag" .-> KE["kafka-exporter"]
    KE --> PR["Prometheus<br/>DLQ / lag alert rules"]
    PR --> AM["Alertmanager"]
```

* No message is dropped: it is either processed or written to the DLQ with the reason in its
  headers.
* `replay_dlq` sends DLQ messages back to their topic once the cause is fixed; invalid messages are
  fixed at the sender instead.
* Alerts come from Kafka metrics through kafka-exporter; the worker exposes no metrics of its own.

### Inside a worker

Each worker runs this loop (`pipelines/common/worker.py`):

1. **Poll** up to `KAFKA_MAX_POLL_RECORDS` messages, and log each one as received.
2. **Validate and parse** each message into a `ContentEvent`. Nothing is silently ignored: a
   message that fails validation goes straight to the DLQ as `InvalidEventError`, without retries.
3. **Dedupe**: several events for the same course in one batch collapse to the latest one, so
   `PUBLISHED` then `RETIRED` only runs the retirement.
4. **Handle** events in parallel (up to `PIPELINE_CONCURRENCY`), routed by `operationType`,
   retrying failures with backoff.
5. **Dead-letter** anything that still fails, and every invalid message (no retry).
6. **Commit** offsets, only after every message was handled or dead-lettered.

For `PUBLISHED` / `UPDATED` the event is a trigger, not data: the course is always re-read from the
KB content read API (`GET /api/content/v4/read/<id>?fields=…`) before writing, so duplicate, missed
or out-of-order events can't leave the table in a wrong state.

---

## Folder structure

The pipelines share the service's `pyproject.toml`, `uv.lock`, `.env`, `Dockerfile` and Jenkins
build. Their code is in `pipelines/`, their tests in `tests/pipelines/`.

```
cbp-ai-service/
├── src/                         API (unchanged; doesn't import pipelines/, and pipelines/ doesn't import it)
├── pipelines/
│   ├── runner.py                Entry point: python -m pipelines.runner <pipeline>
│   ├── registry.py              Pipeline name → class (add new pipelines here)
│   ├── common/                  Shared framework
│   │   ├── settings.py          PipelineSettings (environment variables / .env)
│   │   ├── base_pipeline.py     Contract every pipeline implements: topics(), parse(), handle()
│   │   ├── worker.py            Poll → parse → dedupe → handle with retry → DLQ → commit
│   │   ├── errors.py            SkipEvent / NonRetryableError / InvalidEventError / StaleReadError / FatalPipelineError / EmbeddingError
│   │   ├── types.py             Outcome and HandleResult
│   │   ├── kafka/               Consumer (manual commits), producer (idempotent), DLQ publisher, SSL/SASL
│   │   ├── content_client.py    KB API client: read_content(id, fields) (used) and search_content(body), with retries
│   │   ├── embedding_client.py  Gemini embeddings with a concurrency cap
│   │   ├── course_repository.py COURSE_TABLE and row deletes with per-course advisory locks
│   │   ├── schema.py            Table, extensions and indexes (IF NOT EXISTS)
│   │   ├── context.py           DB pool and clients, created once per process
│   │   ├── health.py            Heartbeat file
│   │   └── log.py               Logging setup
│   ├── content_pipeline/
│   │   ├── pipeline.py          ContentEvent, parse() (validation) and handle() (routes by operationType)
│   │   ├── indexer.py           PUBLISHED / UPDATED: KB content read lookup and KbCourseIndexer (embeddings + metadata row)
│   │   ├── references.py        RETIRED: removes a course from plans, recommendations, suggestions, approvals
│   │   └── utils.py             Status values, course-ID pattern, is_course(), is_older(), embedding text
│   ├── jobs/
│   │   └── replay_dlq.py        DLQ → source topic
│   ├── scripts/
│   │   └── publish_test_event.py  Send a test PUBLISHED / UPDATED / RETIRED event
│   ├── docs/
│   │   └── content_pipeline_design.md
│   └── README.md                This file
├── tests/
│   ├── conftest.py              `settings` fixture
│   └── pipelines/               Unit tests (pytest, no Kafka or Postgres needed)
├── start_combined.sh            Container entrypoint: API + pipelines
├── Dockerfile                   One image for the API and the pipelines
├── .env.example                 Settings template (API and pipelines); copy to .env
└── pyproject.toml / uv.lock     Dependencies (uv), shared with the API
```

---

## Prerequisites

| What | Why | Notes |
|---|---|---|
| **Python 3.12** and **[uv](https://docs.astral.sh/uv/)** | Run the code; install dependencies from `uv.lock` | `brew install uv`, then `uv sync` in the cbp-ai-service root |
| **Apache Kafka** (3.x or 4.x, KRaft) | Event source, DLQ topic | Locally: download from [kafka.apache.org/downloads](https://kafka.apache.org/downloads). Needs **Java 17+** (`brew install openjdk@17`) |
| **PostgreSQL 14+ with pgvector** | `course_metadata_weightage_v2` and the CBP tables | Locally: `brew install postgresql@17 pgvector`. The `vector` and `pg_trgm` extensions are created at startup |
| **GCP / Gemini API key** | Embeddings for `PUBLISHED` / `UPDATED` | A Google Cloud project (or Google AI Studio) key with the **Gemini API** enabled and enough quota for `gemini-embedding-2` |
| **KB API base URL and token** | Each published or updated course is re-read from the KB content read API | Same `KB_BASE_URL` / `KB_AUTH_TOKEN` as the API |
| **Docker** (optional) | Run the API + pipeline container | Docker Desktop on Mac |
| **Prometheus + kafka-exporter** (optional) | DLQ and lag alerts | See [Monitoring](#monitoring-and-dlq-alerts-prometheus) |

---

## Configuration

Settings are read from environment variables, or from `.env` in the directory you run from (the
cbp-ai-service root). The pipelines share the API's `.env`: they read only their own settings and
ignore the rest. **Environment variables take priority over `.env`.** Start from the template (its
"Kafka pipelines" block lists the pipeline settings):

```bash
cp .env.example .env
```

Every setting and its default is in `pipelines/common/settings.py`.

The course table is fixed in code (`COURSE_TABLE = "course_metadata_weightage_v2"` in
`pipelines/common/course_repository.py`), not read from the environment.

### Required

| Variable | Example |
|---|---|
| `DATABASE_URL` | `postgresql://localhost:5432/cbp_local` (the `postgresql+asyncpg://` form also works) |
| `KB_BASE_URL` | `https://<kb-host>` |
| `KB_AUTH_TOKEN` | `Bearer <token>` (sent as the `Authorization` header as-is) |
| `GOOGLE_API_KEY` | Gemini API key |

### Topics

| Variable | Default | Notes |
|---|---|---|
| `KAFKA_CONTENT_TOPIC` | `local.aicbp.content.events` | Naming convention `{ENVIRONMENT}.aicbp.content.events` (e.g. `dev.aicbp.content.events`). Topic `content_pipeline` reads: course `PUBLISHED` / `UPDATED` / `RETIRED` events. Every other message is dead-lettered as `InvalidEventError` |
| `KAFKA_CONSUMER_GROUP_PREFIX` | `aicbp` | Consumer group is `<prefix>.<pipeline>`: `aicbp.content_pipeline` |
| `KAFKA_DLQ_TOPIC_TEMPLATE` | `{prefix}.{pipeline}.dlq` | `aicbp.content_pipeline.dlq` |

### Kafka connection and consumer

| Variable | Default | Notes |
|---|---|---|
| `KAFKA_BOOTSTRAP_SERVERS` | `localhost:9092` | Comma-separated |
| `KAFKA_SECURITY_PROTOCOL` | `PLAINTEXT` | `PLAINTEXT`, `SSL`, `SASL_PLAINTEXT`, `SASL_SSL` |
| `KAFKA_SASL_MECHANISM` | empty (`PLAIN` when SASL is on) | `PLAIN`, `SCRAM-SHA-256`, `SCRAM-SHA-512` |
| `KAFKA_SASL_USERNAME` / `KAFKA_SASL_PASSWORD` | empty | |
| `KAFKA_SSL_CAFILE` | empty | Path to a CA bundle for SSL |
| `KAFKA_AUTO_OFFSET_RESET` | `earliest` | Where a brand-new consumer group starts |
| `KAFKA_MAX_POLL_RECORDS` | `50` | Batch size. Retirement clean-ups run one at a time per pod, so lower it (e.g. `10`–`20`) if retirements arrive in bursts |
| `KAFKA_POLL_TIMEOUT_MS` | `1000` | How long an empty poll waits |
| `KAFKA_MAX_POLL_INTERVAL_MS` | `600000` | Must be longer than the slowest batch |
| `KAFKA_SESSION_TIMEOUT_MS` | `30000` | |

### Processing

| Variable | Default | Notes |
|---|---|---|
| `PIPELINE_CONCURRENCY` | `10` | Events handled in parallel per batch |
| `PIPELINE_MAX_ATTEMPTS` | `4` | Attempts before a message is dead-lettered |
| `PIPELINE_RETRY_BACKOFF_SECONDS` | `5` | Doubles each attempt: 5s, 10s, 20s |
| `PIPELINE_HEARTBEAT_FILE` | `/tmp/pipeline-heartbeat` | See [Health checks](#health-checks-heartbeat) |
| `LOG_LEVEL` | `INFO` | `DEBUG` for more detail |

### Database and embeddings

| Variable | Default | Notes |
|---|---|---|
| `DB_POOL_MIN_SIZE` / `DB_POOL_MAX_SIZE` | `1` / `10` | Per process |
| `KB_HTTP_TIMEOUT_SECONDS` | `60` | |
| `KB_HTTP_RETRIES` | `2` | Per request, inside each pipeline attempt |
| `GOOGLE_EMBEDDING_MODEL` | `gemini-embedding-2` | Must match the model used for existing rows |
| `EMBEDDING_OUTPUT_DIMENSIONALITY` | `1536` | Must match the table's vector columns |
| `EMBEDDING_CONCURRENCY` | `20` | Max parallel Gemini calls per process |

---

## Run locally (without Docker)

> Use a **local** database. The pipeline writes and deletes rows; never point it at a shared one.

### 1. Start Kafka

From the folder where you extracted Kafka (`kafka_2.13-<version>`):

```bash
# One-time: format storage (KRaft mode, no ZooKeeper)
KAFKA_CLUSTER_ID="$(bin/kafka-storage.sh random-uuid)"
bin/kafka-storage.sh format --standalone -t "$KAFKA_CLUSTER_ID" -c config/server.properties

# Start the broker (keep this terminal open) → localhost:9092
bin/kafka-server-start.sh config/server.properties
```

On Kafka 3.x the config file is `config/kraft/server.properties`. Stop with `Ctrl+C`.

### 2. Create the topics

See [Create topics](#create-topics): the content topic **and** its DLQ topic.

### 3. Start Postgres and create the tables

```bash
brew services start postgresql@17
createdb cbp_local
```

The pipeline creates `course_metadata_weightage_v2` and its indexes at startup. `RETIRED` events
also need the app tables (`cbp_plans`, `recommended_courses`, …), which belong to the
API. Run the API once against the local database, then stop it with `Ctrl+C`:

```bash
DATABASE_URL=postgresql+asyncpg://localhost:5432/cbp_local uv run uvicorn src.main:app
```

To test with realistic plans and recommendations, restore a dump of the dev database into
`cbp_local` instead.

### 4. Set the environment

Export in the shell so your `.env` stays untouched (exports win over `.env`):

```bash
export DATABASE_URL=postgresql://localhost:5432/cbp_local
export KAFKA_BOOTSTRAP_SERVERS=localhost:9092
export KAFKA_SECURITY_PROTOCOL=PLAINTEXT              # in case .env has a remote cluster's SASL settings
export KAFKA_CONTENT_TOPIC=local.aicbp.content.events
export KB_BASE_URL=https://<kb-host>
export KB_AUTH_TOKEN="Bearer <token>"
export GOOGLE_API_KEY=<gemini-key>
```

### 5. Run the pipeline

From the cbp-ai-service root, on its own (without the API):

```bash
uv sync
uv run python -m pipelines.runner content_pipeline
```

Expected start-up log:

```
INFO [cbp_pipelines.schema] Schema for course_metadata_weightage_v2 is ready
INFO [cbp_pipelines.runner] Starting content_pipeline (group=aicbp.content_pipeline, dlq=aicbp.content_pipeline.dlq)
INFO [cbp_pipelines.content_pipeline.worker] Consuming local.aicbp.content.events
```

Stop with `Ctrl+C`: the worker finishes the batch it is processing, commits, and exits.

Then [send a test message](#send-test-messages).

### 6. Run the unit tests

The tests use fakes, so they need neither Kafka nor Postgres. From the cbp-ai-service root:

```bash
uv run pytest tests/pipelines
```

---

## Run with Docker

The image runs the same code; only Kafka and Postgres addresses change, because inside a container
`localhost` is the container itself.

### 1. Let containers reach Kafka on your Mac

Kafka tells clients which address to connect to (`advertised.listeners`). Add a second listener for
containers: in `config/server.properties`, **replace** these three existing lines, then restart
Kafka:

```properties
listeners=PLAINTEXT://:9092,DOCKER://:29092,CONTROLLER://:9093
advertised.listeners=PLAINTEXT://localhost:9092,DOCKER://host.docker.internal:29092,CONTROLLER://localhost:9093
listener.security.protocol.map=CONTROLLER:PLAINTEXT,PLAINTEXT:PLAINTEXT,DOCKER:PLAINTEXT
```

Tools on your Mac keep using `localhost:9092`; containers use `host.docker.internal:29092`.

### 2. Build the image

```bash
docker build -t cbp-ai-service:dev .
```

### 3. Create an env file for containers

`pipelines.docker.env` (don't commit it; it holds secrets). Add the API's own settings too if you
run the API in the container:

```bash
DATABASE_URL=postgresql://<your-mac-user>@host.docker.internal:5432/cbp_local
KAFKA_BOOTSTRAP_SERVERS=host.docker.internal:29092
KAFKA_SECURITY_PROTOCOL=PLAINTEXT
KAFKA_CONTENT_TOPIC=local.aicbp.content.events
KB_BASE_URL=https://<kb-host>
KB_AUTH_TOKEN=Bearer <token>
GOOGLE_API_KEY=<gemini-key>
```

No quotes around values in an env file.

### 4. Run the container and jobs

```bash
# API + pipeline, as in production (start_combined.sh)
docker run --rm --name cbp-ai -p 8000:8000 --env-file pipelines.docker.env cbp-ai-service:dev

# Pipeline only (bypasses start_combined.sh)
docker run --rm --name content-pipeline --env-file pipelines.docker.env \
  --entrypoint /app/.venv/bin/python cbp-ai-service:dev -m pipelines.runner content_pipeline

# Jobs
docker run --rm --env-file pipelines.docker.env \
  --entrypoint /app/.venv/bin/python cbp-ai-service:dev -m pipelines.jobs.replay_dlq content_pipeline --dry-run
```

`docker stop cbp-ai` stops both processes; the pipeline finishes its current batch and commits.

---

## Kafka topics and test messages

Run these from the Kafka folder. On a remote cluster, replace `localhost:9092` and add
`--command-config client.properties` with its SSL/SASL settings.

### Create topics

```bash
# Content topic
bin/kafka-topics.sh --bootstrap-server localhost:9092 --create --topic local.aicbp.content.events --partitions 3

# DLQ topic, named aicbp.<pipeline>.dlq
bin/kafka-topics.sh --bootstrap-server localhost:9092 --create --topic aicbp.content_pipeline.dlq

# Check
bin/kafka-topics.sh --bootstrap-server localhost:9092 --list
bin/kafka-topics.sh --bootstrap-server localhost:9092 --describe --topic local.aicbp.content.events
```

Partitions limit parallelism: replicas beyond the topic's partition count sit idle.

Events must be **keyed by `identifier`**: the same key always goes to the same partition, so
`PUBLISHED`, `UPDATED` and `RETIRED` for one course are processed in order.

### Send test messages

`PUBLISHED` / `UPDATED` read the course from KB, so use the identifier of a **real** course in the
environment `KB_BASE_URL` points at.

**Helper script** (from the repo root; builds a valid event and keys it by identifier; the topic
defaults to `KAFKA_CONTENT_TOPIC`):

```bash
uv run python pipelines/scripts/publish_test_event.py --identifier do_12345 --operation-type PUBLISHED
uv run python pipelines/scripts/publish_test_event.py --identifier do_12345 --operation-type UPDATED --version-key 1797577041409
uv run python pipelines/scripts/publish_test_event.py --identifier do_12345 --operation-type RETIRED
```

**Console producer** with a key (`Ctrl+D` to exit):

```bash
bin/kafka-console-producer.sh --bootstrap-server localhost:9092 --topic local.aicbp.content.events \
  --property parse.key=true --property key.separator='|'
```

```
do_12345|{"identifier":"do_12345","operationType":"PUBLISHED","objectType":"Collection","primaryCategory":"Course","courseCategory":"Course","contentType":"Course","status":"Live","versionKey":"1797576911270"}
do_12345|{"identifier":"do_12345","operationType":"UPDATED","objectType":"Collection","primaryCategory":"Course","courseCategory":"Course","contentType":"Course","status":"Live","versionKey":"1797577041409"}
do_12345|{"identifier":"do_12345","operationType":"RETIRED","objectType":"Collection","primaryCategory":"Course","courseCategory":"Course","contentType":"Course","status":"Retired","versionKey":"1797577041409"}
```

**Test the validation** (each of these lands in `aicbp.content_pipeline.dlq` as
`InvalidEventError`, without retries):

```bash
# status doesn't match the operation
uv run python pipelines/scripts/publish_test_event.py --identifier do_12345 --operation-type RETIRED --status Live
# identifier not a do_ id
uv run python pipelines/scripts/publish_test_event.py --identifier abc-1 --operation-type PUBLISHED
# unknown operation
uv run python pipelines/scripts/publish_test_event.py --identifier do_12345 --operation-type DELETED
```

The worker logs `Dead-lettered ... InvalidEventError: <reason>`; [view the DLQ](#view-dlq-messages)
to see the headers.

> For `PUBLISHED` / `UPDATED` tests, use a **real** course ID in that KB environment (an unknown ID
> is dead-lettered with `not found in KB`) and its real `versionKey`, or leave `versionKey` out. A
> made-up value newer than KB's makes the event fail with `StaleReadError` and end up in the DLQ.

### Read a topic

```bash
bin/kafka-console-consumer.sh --bootstrap-server localhost:9092 --topic local.aicbp.content.events \
  --from-beginning --property print.key=true
```

---

## Checking results

### Worker logs

Each message is logged as received, then each event logs one outcome line and each batch one
summary:

```
INFO [cbp_pipelines.content_pipeline.worker] Received local.aicbp.content.events[0]@42 key=do_12345 value={"identifier":"do_12345","operationType":"PUBLISHED",...}
INFO [cbp_pipelines.content_pipeline.worker] do_12345 (PUBLISHED) -> inserted
INFO [cbp_pipelines.content_pipeline.worker] do_67890 (RETIRED) -> deleted (course_metadata_weightage_v2 1 row(s); references: cbp_plans 7/7 (rows/entries))
INFO [cbp_pipelines.content_pipeline.worker] Batch of 3 message(s): dead_lettered=1, deleted=1, inserted=1
```

| Outcome | Meaning |
|---|---|
| `inserted` / `updated` | Row written |
| `unchanged` | Table already up to date: same `versionKey` stored (no Gemini call), or the course is Retired in KB and not in the table |
| `deleted` | Row and/or references removed |
| `skipped` | `RETIRED`: the course was not in the table or referenced anywhere, so nothing to remove |
| `superseded` | A later event for the same course was in the same batch |
| `dead_lettered` | Sent to the DLQ |

### Database

```sql
SELECT identifier, name, version_key, vector_dims(combined_embedding)
FROM course_metadata_weightage_v2
WHERE identifier = 'do_12345';
```

### Consumer lag (how far behind the pipeline is)

```bash
bin/kafka-consumer-groups.sh --bootstrap-server localhost:9092 --describe --group aicbp.content_pipeline
```

The `LAG` column is the number of unprocessed messages per partition.

---

## Dead-letter queue (DLQ) and the replay job

### When a message goes to the DLQ

| Failure | Retried? | Ends in DLQ |
|---|---|---|
| KB still returns an older `versionKey` than the event (`StaleReadError`) | Yes: 5s, 10s, 20s | After 4 attempts |
| KB API 5xx / timeout, Gemini error / quota, DB connection drop, lock timeout | Yes: 5s, 10s, 20s | After 4 attempts |
| Message failing validation (`InvalidEventError`) | No | Immediately |
| `PUBLISHED` / `UPDATED`: course not found in KB (404), not a Course, or not Live / Retired (`NonRetryableError`) | No | Immediately |
| KB API other 4xx (`NonRetryableError`) | No | Immediately |
| KB token rejected 401/403 (`FatalPipelineError`) | — | **Never**: the worker stops without committing and restarts |

The offset is committed after the message is safely in the DLQ, so the pipeline keeps going.

### What a DLQ message contains

The original key and value, unchanged, plus these headers:

| Header | Value |
|---|---|
| `x-pipeline` | Pipeline that failed |
| `x-source-topic` / `x-source-partition` / `x-source-offset` | Where the message came from |
| `x-error-type` / `x-error-message` | Why it failed |
| `x-attempts` | How many attempts were made |
| `x-failed-at` | UTC timestamp |
| `x-replay-count` | How many times `replay_dlq` has already sent it back |

### View DLQ messages

```bash
bin/kafka-console-consumer.sh --bootstrap-server localhost:9092 --topic aicbp.content_pipeline.dlq \
  --from-beginning --property print.headers=true --property print.key=true
```

### Replay with the `replay_dlq` job

Fix the cause first, then replay. Don't replay `InvalidEventError` messages unchanged: they fail
validation again and go straight back to the DLQ (and count towards `--max-replays`). Fix the
producer and re-publish a corrected message instead.

```bash
# Preview: what would be replayed; sends and commits nothing
uv run python -m pipelines.jobs.replay_dlq content_pipeline --dry-run

# Replay everything to each message's source topic
uv run python -m pipelines.jobs.replay_dlq content_pipeline

# Options
uv run python -m pipelines.jobs.replay_dlq content_pipeline --max-messages 100
uv run python -m pipelines.jobs.replay_dlq content_pipeline --target-topic local.aicbp.content.events
```

| Option | Default | Meaning |
|---|---|---|
| `--dry-run` | off | Log what would happen; send and commit nothing |
| `--max-messages` | `10000` | Stop after this many DLQ messages |
| `--max-replays` | `3` | Skip messages already replayed this many times (logged as `parked`) |
| `--target-topic` | each message's `x-source-topic` | Send everything to this topic instead |

How it works:

* It uses its own consumer group, `aicbp.content_pipeline.dlq-replay`, so it remembers what it
  already replayed. Messages stay in the DLQ topic (until Kafka retention removes them); the job
  only moves its own position forward.
* **One pass per run:** only messages that were in the DLQ when the job started are replayed. A
  replayed message that fails again lands after that cut-off and waits for the next run.
* **Replay limit:** each replay increments `x-replay-count`. After `--max-replays` replays, the job
  skips the message as `parked`. With defaults a message is tried at most 16 times in total.
* Keep the pipeline running while you replay so it picks the messages up.
* Run it by hand after fixing a problem; don't schedule it.

---

## Monitoring and DLQ alerts (Prometheus)

The worker doesn't expose metrics itself. Everything needed comes from Kafka through
[kafka-exporter](https://github.com/danielqsj/kafka_exporter), which publishes per-topic offsets and
per-consumer-group lag:

| Metric | Used for |
|---|---|
| `kafka_topic_partition_current_offset{topic}` | Messages written to the DLQ topic |
| `kafka_consumergroup_lag{consumergroup, topic}` | Pipeline backlog; DLQ messages not yet replayed |

### 1. Run kafka-exporter

```bash
# Locally (Docker), against Kafka on your Mac
docker run --rm -p 9308:9308 danielqsj/kafka-exporter --kafka.server=host.docker.internal:29092

curl -s localhost:9308/metrics | grep 'topic="cbp-ai'
```

In Kubernetes, run it as a Deployment next to Kafka and let Prometheus scrape port `9308`.

### 2. Alert rules

Thresholds are starting points; tune them after watching normal traffic for a week.

```yaml
# prometheus/cbp-ai-pipelines.rules.yml
groups:
  - name: cbp-ai-pipelines
    rules:
      # New messages in a DLQ: something is failing repeatedly.
      - alert: CbpAiDlqMessagesWarning
        expr: |
          sum by (topic) (
            increase(kafka_topic_partition_current_offset{topic=~"cbp-ai\\..+\\.dlq"}[15m])
          ) > 5
        labels:
          severity: warning
        annotations:
          summary: "{{ $labels.topic }}: {{ $value | humanize }} messages dead-lettered in 15 min"
          description: "Check x-error-type in the DLQ headers. InvalidEventError: fix the sender and re-publish. Otherwise fix the cause, then run replay_dlq."

      - alert: CbpAiDlqMessagesCritical
        expr: |
          sum by (topic) (
            increase(kafka_topic_partition_current_offset{topic=~"cbp-ai\\..+\\.dlq"}[15m])
          ) > 50
        labels:
          severity: critical
        annotations:
          summary: "{{ $labels.topic }}: {{ $value | humanize }} messages dead-lettered in 15 min"
          description: "Likely an outage (KB API, Gemini quota, database) or a sender changed its event format (InvalidEventError). Pipeline keeps running; failures pile up in the DLQ."

      # DLQ messages waiting to be replayed (only once replay_dlq has run at least once).
      - alert: CbpAiDlqNotReplayed
        expr: |
          sum by (consumergroup, topic) (
            kafka_consumergroup_lag{consumergroup=~"cbp-ai\\..+\\.dlq-replay"}
          ) > 0
        for: 24h
        labels:
          severity: warning
        annotations:
          summary: "{{ $labels.topic }}: {{ $value }} DLQ messages not replayed for 24h"

      # The pipeline falling behind its topic.
      - alert: CbpAiPipelineLagHigh
        expr: |
          sum by (consumergroup) (
            kafka_consumergroup_lag{consumergroup="aicbp.content_pipeline"}
          ) > 500
        for: 15m
        labels:
          severity: warning
        annotations:
          summary: "{{ $labels.consumergroup }} is {{ $value }} messages behind"
          description: "Check the pods are running and not restarting; consider lowering KAFKA_MAX_POLL_RECORDS or adding replicas."
```

Load it in `prometheus.yml`:

```yaml
rule_files:
  - prometheus/cbp-ai-pipelines.rules.yml
```

With the Prometheus Operator, put the same `groups:` under `spec:` of a `PrometheusRule`
(`apiVersion: monitoring.coreos.com/v1`) with the labels your Prometheus selects on. Route
`severity` to the team's channel in Alertmanager.

Check the expressions in the Prometheus UI before enabling the alerts, e.g.:

```promql
sum by (topic) (increase(kafka_topic_partition_current_offset{topic=~"cbp-ai\\..+\\.dlq"}[15m]))
```

---

## Event format

`status` and `versionKey` are at the **root** of the event; `transactionData` is not read.

```json
{
  "identifier": "do_114725744548659200113",
  "operationType": "PUBLISHED",
  "objectType": "Collection",
  "primaryCategory": "Course",
  "courseCategory": "Course",
  "contentType": "Course",
  "status": "Live",
  "versionKey": "1797576911270",
  "transactionData": { "properties": { "...": "..." } }
}
```

| `operationType` | Root `status` must be | Handling |
|---|---|---|
| `PUBLISHED` | `Live` | Index the course |
| `UPDATED` | `Live` | Index the course (re-embedded only if KB's `versionKey` changed) |
| `RETIRED` | `Retired` | Delete the row and remove all references |

`versionKey` is optional; when present, a KB read older than it is retried (`StaleReadError`).

### Validation

Every message is validated, and **none is silently ignored**. A message that fails validation goes
straight to the DLQ (not retried) with `x-error-type: InvalidEventError` and the reason in
`x-error-message`:

| Check | Example of a rejected message | `x-error-message` |
|---|---|---|
| Not empty, valid JSON, a JSON object | no value, `not json`, `"PUBLISHED"` | `empty message (no value)`, `invalid JSON: ...`, `expected a JSON object, got str` |
| `operationType` is `PUBLISHED`, `UPDATED` or `RETIRED` (any case) | `DELETED`, missing | `operationType must be PUBLISHED, UPDATED or RETIRED, got 'DELETED'` |
| `identifier` is a non-empty string | missing, `""`, `123` | `identifier is missing or not a string: None` |
| `identifier` is not a draft image node | `do_1.img` | `identifier is a draft image node: 'do_1.img'` |
| `identifier` looks like `do_<id>` | `abc-1` | `identifier must look like do_<id>, got 'abc-1'` |
| `primaryCategory`, `courseCategory` and `contentType` are all `Course` | `"contentType": "Resource"`, missing | `not a Course: contentType must be 'Course', got 'Resource'` |
| Root `status` matches the operation | `PUBLISHED` with `Draft`, `RETIRED` with `Live`, missing | `status must be 'Live' for PUBLISHED, got 'Draft'` |

Fix the producer, then either drop the DLQ messages or correct and re-publish them. Replaying them
unchanged with `replay_dlq` sends them straight back to the DLQ.

### KB checks (PUBLISHED / UPDATED)

A valid `PUBLISHED` / `UPDATED` event is then checked against KB (content read API). These also go
straight to the DLQ as `NonRetryableError`:

| KB says | `x-error-message` |
|---|---|
| No such content (404) | `not found in KB (content read API returned 404)` |
| Not a Course | `KB content is not a Course: primaryCategory / courseCategory are ...` |
| Status other than Live / Retired | `KB status is 'Draft', expected Live` |

If KB says `Retired`, the row is deleted (`deleted`), or left absent if it was never indexed
(`unchanged`). `RETIRED` events don't call KB.

---

## Processing guarantees

**At-least-once delivery.** Offsets are committed only after every message in a batch was handled
or dead-lettered. After a crash the batch is processed again; every handler is idempotent, so this
is safe.

**Error handling** (`pipelines/common/errors.py`):

| Error | Example | What happens |
|---|---|---|
| `SkipEvent` | Not used by the current pipeline (available to future ones) | Logged, no retry, no DLQ |
| `StaleReadError` | KB still returns an older `versionKey` than the event | Retried with backoff, then DLQ |
| `EmbeddingError` / any other exception | Gemini returned nothing, DB connection dropped | Retried with backoff, then DLQ |
| `InvalidEventError` (a `NonRetryableError`) | Empty message, invalid JSON, message failing validation | DLQ immediately |
| `NonRetryableError` | Course not found in KB, not a Course or not Live; KB API returns 400 | DLQ immediately |
| `FatalPipelineError` | KB API returns 401/403 | Worker exits **without committing**; Kubernetes restarts it |

A failed DLQ write also stops the worker without committing, so a message is never lost.

**Order per course.** Events keyed by `identifier` land on one partition and are read in order.
Within a batch, only the latest event per course runs (`superseded` for the rest).

**KB read cache lag.** If the KB content read API still returns an older `versionKey` than the
event, the pipeline raises `StaleReadError` and retries after 5s, 10s and 20s.

**Publish and retire out of order.** If the pipeline sees a publish or update event but KB says the
course is now `Retired`, it deletes the row instead of indexing it.

**Retirement order and database load.** A `RETIRED` event deletes the course's
`course_metadata_weightage_v2` row first (so it can't be recommended again), then removes it from
`recommended_courses`, `suggested_courses`, `cbp_plans` and `approval_request_items`. Each table is
scanned once with JSONB containment (`@>`) and rewritten 500 rows per short transaction, one
clean-up at a time per pod. Every step is idempotent, so a retry or replay finishes whatever is
left. GIN indexes on the four JSON columns make the scans index lookups; see the
[design doc](docs/content_pipeline_design.md#4-retired-removing-a-course-everywhere).

**No duplicate rows.** The table has no unique constraint on `identifier`, so every write takes
`pg_advisory_xact_lock(hashtext(identifier))`; several workers can run at the same time.

---

## Health checks (heartbeat)

After every Kafka poll, the worker writes the current epoch second to `PIPELINE_HEARTBEAT_FILE`
(default `/tmp/pipeline-heartbeat`). An idle worker still writes it about once a second.

Inside the API container the pod's liveness probe is the API's own; this file is for a pipeline
run on its own (or an extra exec probe, see [Deploying to Kubernetes](#deploying-to-kubernetes)).
A probe that restarts the pod if the file is older than 900 seconds:

```bash
test $(( $(date +%s) - $(cat /tmp/pipeline-heartbeat) )) -lt 900
```

The file isn't updated while a batch is being processed, so the threshold must be longer than the
slowest batch (a batch with many retirements is the slowest case). If you raise
`KAFKA_MAX_POLL_RECORDS`, `PIPELINE_MAX_ATTEMPTS` or `PIPELINE_RETRY_BACKOFF_SECONDS`, raise the
threshold too.

---

## Running inside the API container

There is no separate image or service: the cbp-ai-service `Dockerfile` copies `pipelines/` into the
image, and its entrypoint `start_combined.sh` starts both processes:

```
start_combined.sh
├── uvicorn src.main:app --port 8000        API
└── python -m pipelines.runner <name>       one per name in PIPELINES (default: content_pipeline)
```

| Setting | Default | Meaning |
|---|---|---|
| `RUN_PIPELINES` | `true` | `false` starts the API only |
| `PIPELINES` | `content_pipeline` | Pipelines to start, space-separated |

* **If any process exits**, the script stops the others and exits non-zero, so Kubernetes restarts
  the container. A pipeline crash (e.g. `FatalPipelineError` for a rejected KB token) therefore
  restarts the API too.
* **On SIGTERM** (deploy, scale-down) the script passes the signal on to every process: the API
  shuts down and the pipeline finishes its current batch and commits before exiting.
* Both processes log to the same stdout; pipeline lines are prefixed `cbp_pipelines.`.

The image is built by the service's existing Jenkins job; nothing extra is needed for the pipelines.

---

## Deploying to Kubernetes

The pipeline runs in the **cbp-ai-service Deployment**. Settings needed in its Secret / ConfigMap,
next to the API's: `KAFKA_BOOTSTRAP_SERVERS`, `KAFKA_SECURITY_PROTOCOL` (and SASL settings),
`KAFKA_CONTENT_TOPIC`; `DATABASE_URL`, `KB_BASE_URL`, `KB_AUTH_TOKEN` and `GOOGLE_API_KEY` are shared
with the API.

Changes to the API Deployment:

```yaml
spec:
  template:
    spec:
      terminationGracePeriodSeconds: 300      # let the in-flight pipeline batch finish and commit
      containers:
        - name: cbp-ai-service
          env:
            - {name: RUN_PIPELINES, value: "true"}
```

**Scaling and resources:**

* Every replica is also a Kafka consumer in `aicbp.content_pipeline`. Replicas beyond the topic's
  partition count are idle consumers (harmless). Set `RUN_PIPELINES=false` on a Deployment that
  shouldn't consume.
* Each replica runs at most one retirement clean-up at a time; more replicas mean more concurrent
  clean-up scans on the database. Rows are locked in ID order, so pods don't deadlock.
* The pipeline has its own DB pool (`DB_POOL_MAX_SIZE`, default 10) next to the API's. Keep
  `replicas × (API pool + pipeline pool)` within the database's connection limit, and
  `replicas × EMBEDDING_CONCURRENCY` within the Gemini quota the API also uses.

**Liveness:** keep the API's own probe. A crashed pipeline already restarts the pod (see above).
Don't add the heartbeat-file probe unless you want a stuck pipeline to restart the API as well.

---

## Operations runbook

### First deployment

1. Create the content topic and its DLQ topic (or allow auto-creation).
2. Create the GIN indexes on the four JSON columns (see the
   [design doc](docs/content_pipeline_design.md#4-retired-removing-a-course-everywhere)).
3. Make sure `course_metadata_weightage_v2` is populated (loaded by the repository's
   `scripts/course_embedding_pipeline_v2.py`).
4. Deploy cbp-ai-service with `RUN_PIPELINES=true`. A new consumer group starts from the earliest offset
   (`KAFKA_AUTO_OFFSET_RESET`); to start from now, see "Reset a consumer group".
5. Deploy kafka-exporter and the [alert rules](#monitoring-and-dlq-alerts-prometheus).

### DLQ alert fired

1. Read `x-error-type` and `x-error-message` ([View DLQ messages](#view-dlq-messages)).
2. Fix the cause (token, quota, data, code).
3. `replay_dlq content_pipeline --dry-run`, then replay without `--dry-run`.
4. `parked` messages need a code or data fix, or a manual run of the repository's
   `scripts/course_embedding_pipeline_v2.py` / `scripts/remove_retired_courses.py`.

`StaleReadError` usually means KB's read cache was briefly behind, or the event's `versionKey`
doesn't match KB; replaying later normally works. `InvalidEventError` and `not found in KB` need a
fix at the sender, not a replay.

### Reset a consumer group

Stop the consumers first (a group can only be reset while it has no active members): set
`RUN_PIPELINES=false` and roll out, reset, then set it back to `true`.

```bash
# Skip everything and start from new messages only
bin/kafka-consumer-groups.sh --bootstrap-server <brokers> --group aicbp.content_pipeline \
  --topic <topic> --reset-offsets --to-latest --execute

# Reprocess since a point in time
bin/kafka-consumer-groups.sh --bootstrap-server <brokers> --group aicbp.content_pipeline \
  --topic <topic> --reset-offsets --to-datetime 2026-12-01T00:00:00.000 --execute
```

Replace `--execute` with `--dry-run` to preview.

### Changing the embedding model or dimensions

Existing rows would no longer match new ones. Create a new table, load it with
the repository's `scripts/course_embedding_pipeline_v2.py`, switch the API to it, then change
`COURSE_TABLE` in `pipelines/common/course_repository.py` and redeploy.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `<topic> not found in cluster metadata` | Topic doesn't exist | [Create it](#create-topics), including the DLQ topic |
| `RuntimeError: KAFKA_CONTENT_TOPIC must be set` | Topic setting empty | Set `KAFKA_CONTENT_TOPIC` |
| `GOOGLE_API_KEY must be set` / Gemini 403 | Missing or invalid key, API not enabled | Set a valid key with the Gemini API enabled |
| Worker exits with `KB API rejected credentials (401)` | Bad or expired `KB_AUTH_TOKEN` | Update the token; nothing was committed |
| Events end in the DLQ with `StaleReadError` | Test event's `versionKey` newer than KB's | Use the course's real `versionKey`, or leave it out |
| Events end in the DLQ with `not found in KB` | Course ID doesn't exist in the KB environment `KB_BASE_URL` points at | Use a real course from that environment |
| Many events dead-lettered as `InvalidEventError` | Producer sends the wrong format, or the topic carries non-course or non-Live (Draft) events | Read `x-error-message`; check the payload against [Event format](#event-format) |
| `status must be 'Live' for UPDATED` in the DLQ | Topic carries updates for Draft / Review courses | Confirm with the platform team what the topic should carry |
| `relation "cbp_plans" does not exist` (`RETIRED`) | App tables missing in the local DB | Start the API once against that DB, or restore a dev dump |
| `extension "vector" is not available` | pgvector not installed for this Postgres | `brew install pgvector` (matching Postgres version) |
| Container exits right after start with `[ERROR] A process exited` | The pipeline (or API) crashed, e.g. Kafka unreachable at startup or KB token rejected | Read the lines just above it; set `RUN_PIPELINES=false` to run the API alone meanwhile |
| Container can't reach Kafka / `localhost:9092` refused | `localhost` is the container | Use the `DOCKER` listener: `host.docker.internal:29092` |
| `replay_dlq` says `nothing to replay` | DLQ empty, or everything already replayed by `aicbp.content_pipeline.dlq-replay` | Check with the console consumer |
| Pod restarted by liveness probe while busy | Batch slower than the heartbeat threshold (often many retirements) | Lower `KAFKA_MAX_POLL_RECORDS` or raise the threshold |
| Rebalances and the same messages reprocessed | Batch longer than `KAFKA_MAX_POLL_INTERVAL_MS` | Lower `KAFKA_MAX_POLL_RECORDS` or raise the interval |
| `too many connections` from Postgres | Too many pods × `DB_POOL_MAX_SIZE` | Lower the pool size or replicas |

---

## Adding a new pipeline

1. Create `pipelines/<name>/__init__.py` and `pipelines/<name>/pipeline.py`:

   ```python
   from dataclasses import dataclass
   from typing import Any

   from ..common.base_pipeline import BasePipeline
   from ..common.errors import InvalidEventError
   from ..common.types import HandleResult, Outcome


   @dataclass(frozen=True)
   class MyEvent:
       identifier: str                   # used for dedupe and log labels


   class MyPipeline(BasePipeline[MyEvent]):
       name = "my_pipeline"
       needs_embeddings = False          # True if it uses ctx.embedder

       def topics(self) -> list[str]:
           return [self.settings.require("KAFKA_MY_TOPIC")]

       def parse(self, payload: Any) -> MyEvent:
           # Don't silently ignore: raise InvalidEventError so the message goes to the DLQ
           if not isinstance(payload, dict) or not payload.get("identifier"):
               raise InvalidEventError("identifier is missing")
           return MyEvent(identifier=payload["identifier"])

       async def handle(self, event: MyEvent) -> HandleResult:
           # Raise StaleReadError (retry) / NonRetryableError (DLQ now) to control retries
           ...
           return HandleResult(Outcome.UNCHANGED, "nothing to do")
   ```

2. Add `KAFKA_MY_TOPIC: str = ""` to `pipelines/common/settings.py`.
3. Register the class in `pipelines/registry.py`.
4. Create its topic and its DLQ topic `aicbp.my_pipeline.dlq`.
5. Add it to `PIPELINES` (e.g. `PIPELINES="content_pipeline my_pipeline"`); `start_combined.sh`
   starts one process per name.

Retries, DLQ, commits, dedupe, heartbeat and the DLQ alerts (they match every `aicbp.*.dlq`
topic) come for free; the pipeline only decides what to do with one event.
