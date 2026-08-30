# Langfuse — self-hosted trace store for self-coder routing

Queryable history of every self-coder routing decision: *given this input, we
classified it X, routed to model tier Y, it cost $Z and latency L, and it
succeeded/failed per the real local-test gate.* Outcomes are scored against
actual verification (the `_run_local_tests()` pass/fail result), not self-reported
model confidence.

**Observability only.** Nothing here changes a routing decision. The wiring lives
in `agents/self_coder.py` (`route_task` / `execute_task` / `autonomous_change`) via
`core/langfuse_tracing.py`.

## Local-first

Self-hosted via Docker Compose — no data leaves the machine (same posture as the
metadata-only PII scanner). `TELEMETRY_ENABLED=false`. Do **not** use Langfuse Cloud.

## Bring it up

```bash
cd infra/langfuse
cp .env.example .env      # then fill in real secrets (see comments in the file)
docker compose up -d
# dashboard: http://localhost:3000  (login with LANGFUSE_INIT_USER_EMAIL/PASSWORD)
```

Container runtime on this Mac is **Colima** (CLI-only, no Docker Desktop):

```bash
colima start --cpu 4 --memory 8 --disk 40   # once; survives reboots if `brew services start colima`
```

## Kill-switch

`core/langfuse_tracing.py` reads `JARVIS_LANGFUSE_TRACING` (in the repo-root `.env`).
When it is not truthy the langfuse client is never imported or initialized and all
tracing calls are no-ops with zero network overhead. Client config comes from
`LANGFUSE_HOST` / `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY`.

## Stack

`docker-compose.yml` is the upstream Langfuse v3 self-host stack (langfuse-web +
worker, Postgres, ClickHouse, Redis, MinIO). Ports bound to localhost except the
dashboard (3000) and MinIO console (9090). Secrets live in the gitignored `.env`.
