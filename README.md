# Distributed Code Execution Platform

A distributed code runner: React frontend, FastAPI API, RabbitMQ job queue, Python workers with Docker sandboxing, Redis pub/sub, and WebSocket realtime updates.

## Architecture

```mermaid
flowchart LR
    U[Browser] -->|HTTPS| N[nginx gateway<br/>HTTP→HTTPS redirect, TLS]
    N --> F[frontend]
    N -->|/api| A[api-service<br/>auth · rate limit · cache · breaker]
    N -->|/ws| W[websocket-service]
    A -->|publish job| MQ[(RabbitMQ<br/>code_jobs)]
    A --> DB[(MongoDB)]
    MQ --> WK[worker-service]
    WK -->|only via proxy| P[docker-socket-proxy]
    P -->|docker.sock| D[Docker Engine]
    D --> S[sandbox container<br/>non-root · no net · caps dropped]
    WK --> DB
    WK -->|status events| R[(Redis pub/sub)]
    R --> W
    MQ -. exhausted retries .-> DLQ[(code_jobs.dlq)]
```

```
Browser ─HTTPS─▶ nginx ─┬─▶ frontend
                        ├─▶ API ──▶ MongoDB
                        │     └─▶ RabbitMQ ──▶ Worker ──▶ docker-socket-proxy ──▶ Docker ──▶ sandbox
                        └─▶ WebSocket ◀── Redis pub/sub ◀── Worker
                                            RabbitMQ ──▶ DLQ (jobs that exhaust retries)
```

The Docker socket is mounted **only** in `docker-socket-proxy`. The worker
reaches the Docker API over TCP with just the container/exec endpoints
enabled; the API, frontend, WebSocket service, and the sandbox containers
that run user code never see the socket.

## Security & reliability

- **Sandbox isolation** — every run is a fresh container: non-root user
  (`runner`/`node`, uid 1000; the worker refuses `root`), network `none`,
  `cap_drop: ALL`, `no-new-privileges`, read-only rootfs, 256 MB RAM,
  0.5 CPU, 64 PIDs, 10 s timeout. Compiled languages build/run on an
  exec-capable tmpfs `/tmp`.
- **HTTPS first** — the deployed gateway (`nginx/nginx.conf`) redirects all
  HTTP to HTTPS for `suryacodeplatform.duckdns.org` (verified live:
  `http://` → `301 https://`, `https://` → 200) and sends HSTS. With
  `REQUIRE_HTTPS=true` the API also rejects authenticated calls that did
  not arrive over HTTPS. Local development uses the plain-HTTP override
  below and never needs certificates.
- **Authentication** — optional API keys (`API_KEYS=key:user,...` or legacy
  `API_KEY=`). Unset = anonymous local dev. Set in production.
- **Rate limiting** — `SUBMISSION_RATE_LIMIT_PER_MINUTE` (default 10) per
  authenticated user, or per client IP when anonymous; excess submissions
  get `429` + `Retry-After`.
- **Retry limit + DLQ** — a job whose processing raises (infra failure, not
  a user-code failure) is republished with `x-retry-count` incremented, up
  to `MAX_JOB_RETRIES` (default 3). After that it is rejected to
  `code_jobs.dlq` via the `code_jobs.dlx` exchange and the submission is
  marked `FAILED`. Malformed messages dead-letter immediately. Publishing
  failures at the API likewise mark the submission `FAILED` and return
  `503` instead of stranding it.
- **Stale-submission cleanup** — the terminal `FAILED` write above is
  best-effort at the moment of failure: if MongoDB itself is down when the
  API (enqueue failure) or worker (dead-letter) tries to write it, that
  submission would otherwise stay `QUEUED`/`RUNNING` forever. A background
  sweep in the API service (`api-service/app/stale_cleanup.py`, every
  `STALE_CLEANUP_INTERVAL_SEC` = 60 s) atomically marks any
  `QUEUED`/`RUNNING` doc whose `updatedAt` is older than
  `STALE_SUBMISSION_AFTER_SEC` (default 900 s) as `FAILED` with an
  explanatory error. A sweep that hits the same Mongo outage is logged and
  retried next interval, so stranded jobs self-heal when Mongo returns;
  the status/age filter means in-flight and already-terminal submissions
  are never touched. Set `STALE_CLEANUP_INTERVAL_SEC=0` to disable.
- **Circuit breaker** — RabbitMQ publishes are guarded (5 consecutive
  failures open the breaker for 30 s; half-open trial then closes it),
  failing fast with `503` instead of hanging on a dead broker.
- **Response cache** — safe GETs are cached in-process for
  `CACHE_TTL_SEC` (default 5 s): list/health always, a single submission
  only once terminal. Bypass per request with `X-Bypass-Cache: 1` or
  `Cache-Control: no-cache`; disable with `CACHE_ENABLED=false`.

> **Upgrade note (queue topology):** `code_jobs` gains dead-letter
> arguments, so a pre-existing queue declared without them must be deleted
> once (`rabbitmqctl delete_queue code_jobs`, with the stack stopped)
> or RabbitMQ rejects the new declaration. The queue is recreated with
> the DLX/DLQ arguments on startup.

## Prerequisites

**Docker Desktop** is required (the whole stack runs in containers, including code execution).

1. Install [Docker Desktop for Mac](https://docs.docker.com/desktop/setup/install/mac-install/) (Apple Silicon or Intel, matching your Mac).
2. Open **Docker Desktop** from Applications and wait until it shows **Docker is running**.
3. Verify in Terminal:

```bash
docker --version
docker compose version
```

Or run: `make check`

## Quick start

Run these commands **one at a time** (do not paste comment lines starting with `#`):

```bash
cp .env.example .env
make check
make up
```

Wait until all containers are healthy (~1–2 minutes on first run), then open the app:

```bash
open http://localhost
```

Alternative without Make:

```bash
./scripts/build-images.sh   # per-language sandbox images used by the worker
docker compose up -d --build
```

**Local laptops:** the default `nginx/nginx.conf` is the production HTTPS
config and needs Let's Encrypt certificates under `/etc/letsencrypt`.
Without them nginx exits immediately — use the local override instead:

```bash
docker compose -f docker-compose.yml -f docker-compose.local.yml up -d --build
open http://localhost
```

RabbitMQ management UI: http://localhost:15672 (guest/guest)

## API

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/submissions` | Submit code `{ "language": "python", "code": "..." }` |
| GET | `/api/submissions` | List recent submissions |
| GET | `/api/submissions/{id}` | Get submission by ID |
| GET | `/api/health` | Health check |

## WebSocket

Connect to `/ws?submissionId=<id>` after creating a submission. Receives status updates: `QUEUED`, `RUNNING`, `COMPLETED`, `FAILED`, `TIMEOUT`.

## Supported languages

Python, JavaScript, Java, C++

After pulling updates, rebuild execution images:

```bash
make build-images
docker compose up -d --build
```

## Scale workers

```bash
docker compose up -d --scale worker-service=3
```

## Tests

Unit tests (no infra needed; Mongo/RabbitMQ/Docker are faked):

```bash
python3.11 -m venv .venv && .venv/bin/pip install -r api-service/requirements-dev.txt -r worker-service/requirements-dev.txt
.venv/bin/python -m pytest api-service/tests -q      # auth, rate limit, breaker, cache, enqueue-failure, stale cleanup
.venv/bin/python -m pytest worker-service/tests -q   # sandbox hardening, retry/DLQ decisions
```

(Python ≥ 3.11; on systems where `python3` is older, use `python3.11`.)

Run them as separate invocations: both services use the `app` package name.
Coverage: API-key auth (+HTTPS enforcement), per-user/per-IP rate limiting,
circuit-breaker open/half-open/close, submissions never stuck in `QUEUED`
on enqueue failure, the stale-submission sweep (old `QUEUED`/`RUNNING` →
`FAILED`, fresh/terminal docs untouched, threshold override, exact Mongo
filter/update, and the loop surviving a Mongo outage and recovering),
cache HIT/MISS/bypass, non-root + `cap_drop=["ALL"]` +
read-only sandbox kwargs for every language, proxy `wait()` timeout →
`TIMEOUT`, and the retry-limit decision.

End-to-end (needs the running stack): `make test` (health, hello-world,
timeout, exception). All four languages were verified end-to-end against
the socket-proxy on 2026-12-30, including a poison message landing in
`code_jobs.dlq` and a Redis outage driving a job through 3 retries into
the DLQ with the submission marked `FAILED`.

## Load test

`scripts/load_test.py` (stdlib only) measures requests/sec and
p50/p95/p99 at a given concurrency, against any endpoint of a running
stack. `--cache off` sends the bypass headers; alternatively set
`CACHE_ENABLED=false` on the API.

Measured 2026-12-30 on an Apple M4 MacBook via Docker Desktop (full local
stack through the nginx gateway, 2,000 requests, concurrency 20, 0 errors):

| Endpoint | Cache | Requests/sec | p50 | p95 | p99 |
|---|---|---:|---:|---:|---:|
| `GET /api/submissions` | on | 3,307 / 2,454 / 3,743 | 4.8–6.2 ms | 10.9 / 17.2 / 8.7 ms | 13–42 ms |
| `GET /api/submissions` | off (bypass) | 1,606 / 1,141 / 1,163 | 12.0–16.7 ms | 16.4 / 26.6 / 22.9 ms | 25–47 ms |
| `GET /api/health` | on | 4,019 (single run) | 4.7 ms | 8.3 ms | 13.2 ms |
| `GET /api/health` | off (bypass) | 4,436 (single run) | 4.5 ms | 6.1 ms | 7.7 ms |

Reading: caching roughly doubles throughput and cuts p95 for the
submissions list, because bypassed requests pay a MongoDB query plus
serialising up to 50 items. `/health` is too trivial to benefit — its
handler is cheaper than the cache middleware around it, so on/off are
within noise there. These are loopback/Docker-Desktop numbers, useful
for comparing cache on vs off, not as production capacity figures.

Reproduce:

```bash
python3 scripts/load_test.py --endpoint /submissions --requests 2000 --concurrency 20 --cache on
python3 scripts/load_test.py --endpoint /submissions --requests 2000 --concurrency 20 --cache off
```

## Project layout

```
frontend/           React + Vite + Tailwind + Monaco
api-service/        FastAPI REST API
worker-service/     Queue consumer + Docker execution
websocket-service/  Redis → WebSocket bridge
execution-images/   Sandbox Docker images
nginx/              Reverse proxy
```

See [docs/AWS_DEPLOY.md](docs/AWS_DEPLOY.md) for EC2 deployment.

## HTTPS certificate renewal (EC2)

Certbot's systemd timer checks twice a day and renews the certificate when it is within 30 days of expiry. Because the certificate is issued with the standalone authenticator (which needs port 80) while nginx occupies port 80, add renewal hooks once on the server so unattended renewals succeed:

```bash
sudo mkdir -p /etc/letsencrypt/renewal-hooks/pre /etc/letsencrypt/renewal-hooks/post /etc/letsencrypt/renewal-hooks/deploy
sudo tee /etc/letsencrypt/renewal-hooks/pre/stop-nginx.sh >/dev/null <<'EOF'
#!/bin/sh
cd /home/ubuntu/code-platform && docker compose stop nginx
EOF
sudo tee /etc/letsencrypt/renewal-hooks/post/start-nginx.sh >/dev/null <<'EOF'
#!/bin/sh
cd /home/ubuntu/code-platform && docker compose start nginx
EOF
sudo tee /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh >/dev/null <<'EOF'
#!/bin/sh
cd /home/ubuntu/code-platform && docker compose exec nginx nginx -s reload
EOF
sudo chmod +x /etc/letsencrypt/renewal-hooks/pre/stop-nginx.sh /etc/letsencrypt/renewal-hooks/post/start-nginx.sh /etc/letsencrypt/renewal-hooks/deploy/reload-nginx.sh
```

Hooks run at renewal time: `pre` stops nginx (freeing port 80 for the challenge), `post` starts it again, and `deploy` reloads nginx so it picks up the renewed certificate.

Test the renewal flow safely (simulated renewal; nginx pauses for a few seconds):

```bash
sudo certbot renew --dry-run
```

Manual renewal at any time: `sudo certbot renew`

## Contracts

### Submission document (MongoDB)

- `language`, `code`, `status`, `stdout`, `stderr`, `exitCode`, `createdAt`, `updatedAt`

### Queue message (RabbitMQ)

```json
{ "submissionId": "...", "language": "python", "code": "..." }
```

Published persistently with header `x-retry-count: 0`. The worker
republishes infrastructure failures with the header incremented (max
`MAX_JOB_RETRIES`, default 3); exhausted or malformed messages are
dead-lettered to `code_jobs.dlq` via exchange `code_jobs.dlx`.

### Redis event

Channel: `submission:{submissionId}`

```json
{ "submissionId": "...", "status": "RUNNING", "stdout": null, "stderr": null, "exitCode": null, "error": null }
```
