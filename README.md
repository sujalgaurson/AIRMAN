# Skynet — Dynamic Roster + Dispatch Agent

AI-powered flight training school roster management with weather-aware dispatch decisions, dynamic reallocation, and full auditability.

## Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                        FastAPI Service                          │
│  /ingest/run  /roster/generate  /dispatch/recompute  /eval/run  │
└────────────────────────────┬────────────────────────────────────┘
                             │
          ┌──────────────────┼──────────────────┐
          │                  │                  │
   ┌──────▼──────┐  ┌────────▼───────┐  ┌──────▼──────────┐
   │  Ingestion  │  │  Scheduling    │  │  Reallocation   │
   │  Service    │  │  Engine        │  │  Agent          │
   │  (idempot.) │  │  (OR-Tools     │  │  (LangGraph     │
   └──────┬──────┘  │   CP-SAT)      │  │   workflow)     │
          │         └────────┬───────┘  └──────┬──────────┘
          │                  │                  │
   ┌──────▼──────────────────▼──────────────────▼──────────┐
   │                    PostgreSQL                          │
   │  students | instructors | aircraft | simulators        │
   │  roster_versions | weather_cache | ingestion_runs      │
   └────────────────────────────────────────────────────────┘
          │                  │
   ┌──────▼──────┐  ┌────────▼───────┐
   │  Weather    │  │  RAG Service   │
   │  Service    │  │  (ChromaDB +   │
   │  (METAR/   │  │   sentence-    │
   │   TTL cache)│  │   transformers)│
   └─────────────┘  └────────────────┘
```

**Tech stack:** Python 3.12, FastAPI, PostgreSQL, Redis, OR-Tools CP-SAT, LangGraph, ChromaDB, Groq (llama-3.1-8b-instant), aviationweather.gov

## Quick Start

```bash
# 1. Get a free Groq API key at https://console.groq.com (no billing required)
cp .env.example .env
# Add GROQ_API_KEY to .env

# 2. One-command startup
docker compose up -d

# 3. Ingest data
curl -X POST http://localhost:8000/ingest/run

# 4. Generate 7-day roster
curl -X POST http://localhost:8000/roster/generate \
  -H "Content-Type: application/json" \
  -d '{"week_start": "2026-02-23", "base_icao": "VOBG"}'

# 5. Simulate disruption
curl -X POST http://localhost:8000/dispatch/recompute \
  -H "Content-Type: application/json" \
  -d '{
    "request_id": "req-001",
    "date": "2026-02-25",
    "disruption_events": [{
      "event_type": "WEATHER_UPDATE",
      "date_range": ["2026-02-25", "2026-02-25"],
      "new_weather": {"ceiling_ft": 800, "visibility_km": 3, "confidence": "HIGH"}
    }]
  }'
```

## API Reference

| Endpoint | Method | Description |
|---|---|---|
| `/health` | GET | Health check |
| `/ingest/run` | POST | Ingest bucket data (idempotent) |
| `/ingest/runs` | GET | List ingestion history |
| `/roster/generate` | POST | Generate 7-day roster |
| `/roster/versions` | GET | Audit trail of roster versions |
| `/roster/versions/{id}` | GET | Get specific version with diff |
| `/dispatch/recompute` | POST | Replan after disruption (idempotent) |
| `/eval/run` | POST | Run evaluation harness |

### Sample: Roster Generation Response

```json
{
  "week_start": "2026-02-23",
  "base_icao": "VOBG",
  "roster": [{
    "date": "2026-02-23",
    "slots": [{
      "slot_id": "D1-S1",
      "start": "07:30",
      "end": "09:30",
      "activity": "FLIGHT",
      "student_id": "S001",
      "instructor_id": "I001",
      "resource_id": "AC01",
      "sortie_type": "CIRCUITS",
      "dispatch_decision": "GO",
      "reasons": ["WX_ALL_PARAMETERS_OK"],
      "citations": ["rules:doc_weather#chunk1", "rules:doc_dispatch#chunk3"]
    }]
  }],
  "unassigned": []
}
```

## Scheduling Engine

**Algorithm:** OR-Tools CP-SAT with greedy fallback.

**Objective function:**
```
Maximize:
  Σ (sortie_weight × assignment_var)

sortie_weights:
  CHK_PREP:       50  (highest — checkride prep)
  SOLO:           30
  NAV:            20
  CIRCUITS:       10
  SIM_PROCEDURES:  5

priority_bonus: (4 - student.priority) × 10  → priority-1 students score +30
flight_bonus:   +5 for real flights over SIM when weather allows
```

**Hard constraints (CP-SAT enforced):**
- No double-booking (student/instructor/aircraft/simulator per time slot)
- Instructor rating + currency match for sortie type
- Maximum 2 sorties per student per day
- Aircraft turnaround 30 min minimum
- Maintenance blocks absolute
- Solo only for solo_eligible students

## Weather Integration

- **Source:** aviationweather.gov METAR API
- **Caching:** Redis with 30-minute TTL + in-memory fallback
- **Retries:** 3 attempts with exponential backoff
- **Fallback:** `confidence=FALLBACK` → all sorties marked `NEEDS_REVIEW`
- **Parsing:** BKN/OVC layers for ceiling; statute miles → km conversion

## Tradeoffs

| Decision | Rationale |
|---|---|
| OR-Tools CP-SAT over pure LLM scheduling | Deterministic, provably optimal within time limit, no hallucination risk |
| LangGraph for reallocation only | Stateful workflow with clear tool boundaries; scheduling itself is deterministic |
| Groq (llama-3.1-8b-instant) for LLM | Free tier, ~300 tokens/s, no billing — ideal for assessment use |
| ChromaDB for RAG | Lightweight, persistent, no external service needed |
| Greedy fallback if CP-SAT fails | Ensures availability even under load |
| PostgreSQL for roster versions | ACID compliance critical for audit trail |

## Running Tests

```bash
# Unit tests
pytest tests/unit/ -v

# Eval smoke tests (CI quality gate)
pytest tests/eval/ -v

# Integration tests (requires Docker Compose)
docker compose up -d db redis
pytest tests/integration/ -v
```
