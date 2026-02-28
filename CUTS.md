# CUTS.md — What Was Cut and Why

## Cut: Alembic migrations
**Reason:** Time constraint. Using `create_all()` on startup instead.
**Risk:** Schema drift if run on existing DB.
**Fix:** Add `alembic init` and migration files post-submission.

## Cut: Full async Redis integration
**Reason:** Redis is wired in but falls back to in-memory dict if Redis is down.
**Impact:** In-memory idempotency store doesn't persist across restarts.
**Fix:** Use `aioredis` with proper error handling and persistence.

## LLM: Groq (free tier) instead of paid providers
**Reason:** Assessment context — Groq's free tier (llama-3.1-8b-instant, ~14,400 RPM)
is sufficient for dispatch explanations without any billing risk.
The RAG/dispatch logic is deterministic; Groq is only used for human-readable explanation
generation via `explain_decision()`. The system is fully functional without a Groq key —
it falls back to template-based explanations automatically.

## Cut: Full integration tests
**Reason:** Integration tests require live DB + realistic data; test stubs used instead.
**Impact:** CI integration step uses smoke tests only.
**Fix:** Add factory-boy fixtures and full DB-backed integration test suite.

## Cut: Duty hours cross-day tracking
**Reason:** Rest rule (12h between duty days) requires cross-day state.
Currently tracked per-day only.
**Impact:** Edge case: late sortie on Day N + early sortie on Day N+1 may violate rest rule.
**Fix:** Add rest-rule validator that checks previous day's last slot end time.

## Cut: Prometheus metrics endpoint
**Reason:** prometheus_client is in requirements but `/metrics` endpoint not wired up.
**Fix:** Add `prometheus_fastapi_instrumentator` and expose `/metrics`.

## Cut: Multi-worker idempotency
**Reason:** Idempotency store is in-memory dict, not shared across workers.
**Fix:** Use Redis as idempotency store with TTL.

## Cut: Aircraft turnaround enforcement in CP-SAT
**Reason:** 30-minute turnaround creates complex time-window constraints in CP-SAT.
**Impact:** Consecutive slots on same aircraft may not have 30-min gap.
**Fix:** Add turnaround constraint as: for consecutive assignments of same aircraft,
enforce `start[t+1] >= end[t] + 30min`.
