# PLAN.md — Skynet Implementation Plan

## Phase 1 — Foundation (Hours 0–12)
- [x] Project structure and Docker Compose
- [x] PostgreSQL models (all 8 tables)
- [x] Data ingestion service with idempotency + diff tracking
- [x] Bucket data files (students, instructors, aircraft, simulators, time_slots, rules)
- [x] Pydantic schemas for all API contracts

## Phase 2 — Core Engine (Hours 12–36)
- [x] Weather service (aviationweather.gov METAR) with TTL cache + retries
- [x] WeatherMinimaChecker with stage/solo/special condition rules
- [x] RAG service (ChromaDB + sentence-transformers) over rules docs
- [x] OR-Tools CP-SAT scheduling engine with greedy fallback
- [x] Hard constraint enforcement (no double-booking, duty hours, ratings)
- [x] SIM conversion logic for NO-GO sorties
- [x] FastAPI endpoints: /ingest/run, /roster/generate

## Phase 3 — Agent + Reallocation (Hours 36–56)
- [x] LangGraph reallocation workflow (5 mandatory tools)
- [x] Disruption event handlers (WEATHER_UPDATE, AIRCRAFT_UNSERVICEABLE, etc.)
- [x] Roster versioning with diff_json and correlation IDs
- [x] /dispatch/recompute with idempotency
- [x] /roster/versions audit trail

## Phase 4 — Eval + CI (Hours 56–72)
- [x] 25 Level-1 scenario snapshots
- [x] 30 Level-2 disruption scenarios
- [x] Eval harness with metrics computation
- [x] GitHub Actions CI (lint + unit + eval + integration + build)
- [x] CI quality gate script
- [x] Documentation (README, PLAN, CUTS, POSTMORTEM)

## Key Design Decisions

### Scheduling: CP-SAT over LLM
OR-Tools CP-SAT guarantees:
- Zero hard constraint violations (enforced at model level)
- Optimality within solver time limit
- Deterministic, reproducible output

### Reallocation: LangGraph workflow
5-node workflow (assess → identify → propose → validate → finalize) maps
exactly to the 5 mandatory tools. State is passed between nodes as typed dict.
LangGraph provides observability hooks and retry semantics.

### RAG: ChromaDB with chunk-based citations
Each `### chunk{N}` in rules docs becomes an indexed chunk.
Citation format: `rules:doc_weather#chunk3` is human-readable and traceable.
Keyword fallback ensures citations even without ChromaDB.

### Weather: Deterministic fallback
If aviationweather.gov is unreachable:
- All sorties → `NEEDS_REVIEW` (never silently GO or NO_GO on unknown weather)
- Cache serves stale data with `confidence=STALE` for up to TTL period

## Risk Mitigations
- DB down: Application fails fast with clear error; no silent data loss
- Weather API outage: Fallback marks NEEDS_REVIEW; doesn't block roster generation
- CP-SAT timeout: Greedy fallback produces valid (if suboptimal) roster
- ChromaDB cold start: Keyword search fallback ensures citations always present
