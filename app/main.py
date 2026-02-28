"""
Skynet Dynamic Roster + Dispatch — FastAPI Application
"""
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import structlog
from fastapi import FastAPI, Depends, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func

from app.config import settings
from app.database import get_db, create_tables
from app.models import (
    Aircraft, IngestionRun, Instructor, RosterVersion,
    Simulator, Student, TimeSlot,
)
from app.schemas import (
    EvalRunRequest, EvalRunResponse, IngestionRequest, IngestionResponse,
    RecomputeRequest, RecomputeResponse, RosterGenerateRequest,
    RosterGenerateResponse, RosterVersionsResponse, RosterVersionSummary,
)
from app.ingestion.service import IngestionService
from app.weather.service import WeatherService, WeatherMinimaChecker
from app.rag.service import RAGService
from app.scheduling.engine import SchedulingEngine
from app.agent.reallocation import ReallocationAgent

logger = structlog.get_logger(__name__)

# ── Rate limiter ─────────────────────────────────────────────────────────────
limiter = Limiter(key_func=get_remote_address)

# ── Shared services (initialized on startup) ─────────────────────────────────
_weather_service: WeatherService = None
_rag_service: RAGService = None
_idempotency_store: dict = {}  # In-memory; use Redis in production


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _weather_service, _rag_service

    # Create tables
    await create_tables()
    logger.info("app.startup", message="Tables created")

    # Init services (Groq + ChromaDB for RAG, aviationweather.gov for weather)
    _weather_service = WeatherService()
    _rag_service = RAGService()

    yield

    logger.info("app.shutdown")


app = FastAPI(
    title="Skynet Dynamic Roster + Dispatch",
    description="AI agent for flight training school roster management with weather-aware dispatch",
    version="1.0.0",
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─────────────────────────────────────────────────────────────────────────────
# Health
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok", "timestamp": datetime.now(timezone.utc).isoformat()}


# ─────────────────────────────────────────────────────────────────────────────
# Ingestion
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/ingest/run", response_model=IngestionResponse, tags=["Ingestion"])
@limiter.limit(f"{settings.RATE_LIMIT_PER_MINUTE}/minute")
async def ingest_run(
    request: Request,
    body: IngestionRequest = None,
    db: AsyncSession = Depends(get_db),
):
    """
    Trigger data ingestion from the bucket.
    Idempotent — same input won't duplicate records.
    """
    body = body or IngestionRequest()
    svc = IngestionService(db, bucket_path=body.bucket_path)
    try:
        result = await svc.run(force_reload=body.force_reload)

        # Re-index RAG after ingestion
        if result["status"] in ("SUCCESS",) and _rag_service:
            _rag_service.db = db
            await _rag_service.index_rules_docs()

        return IngestionResponse(**result)
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))


@app.get("/ingest/runs", tags=["Ingestion"])
async def list_ingest_runs(
    limit: int = Query(10, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(IngestionRun).order_by(IngestionRun.run_at.desc()).limit(limit)
    )
    runs = result.scalars().all()
    return {
        "runs": [
            {
                "id": r.id,
                "run_at": r.run_at.isoformat() if r.run_at else None,
                "status": r.status,
                "records_inserted": r.records_inserted,
                "records_updated": r.records_updated,
                "diff_summary": r.diff_summary,
            }
            for r in runs
        ]
    }


# ─────────────────────────────────────────────────────────────────────────────
# Roster Generation
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/roster/generate", response_model=RosterGenerateResponse, tags=["Roster"])
@limiter.limit(f"{settings.RATE_LIMIT_PER_MINUTE}/minute")
async def roster_generate(
    request: Request,
    body: RosterGenerateRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Generate a 7-day draft roster with weather-aware dispatch decisions.
    """
    # Load all entities from DB
    students_r = await db.execute(select(Student))
    instructors_r = await db.execute(select(Instructor))
    aircraft_r = await db.execute(select(Aircraft))
    simulators_r = await db.execute(select(Simulator))
    timeslots_r = await db.execute(select(TimeSlot))

    students = students_r.scalars().all()
    instructors = instructors_r.scalars().all()
    aircraft = aircraft_r.scalars().all()
    simulators = simulators_r.scalars().all()
    time_slots = timeslots_r.scalars().all()

    if not students:
        raise HTTPException(status_code=400, detail="No students in DB. Run /ingest/run first.")

    # Fetch weather for the week
    from datetime import datetime, timedelta
    week_start_dt = datetime.strptime(body.week_start, "%Y-%m-%d")
    weather_map = {}
    for i in range(7):
        date = (week_start_dt + timedelta(days=i)).strftime("%Y-%m-%d")
        weather = await _weather_service.get_weather(
            body.base_icao,
            f"{date} 07:00",
            f"{date} 18:00",
        )
        weather_map[date] = weather

    # Build and run scheduling engine
    engine = SchedulingEngine(
        students=students,
        instructors=instructors,
        aircraft=aircraft,
        simulators=simulators,
        time_slots=time_slots,
        rag_service=_rag_service,
    )

    roster = await engine.generate_roster(body.week_start, body.base_icao, weather_map)

    # Save roster version
    version_num = await _next_version(db, body.week_start)
    rv = RosterVersion(
        version=version_num,
        week_start=body.week_start,
        base_icao=body.base_icao,
        roster_json=roster.model_dump(),
        created_by="api:/roster/generate",
        correlation_id=str(uuid.uuid4()),
    )
    db.add(rv)
    await db.flush()

    # Compute metrics
    total_slots = sum(len(d.slots) for d in roster.roster)
    go_count = sum(
        1 for d in roster.roster for s in d.slots
        if s.dispatch_decision.value == "GO"
    )
    coverage = total_slots / max(1, sum(s.required_sorties_per_week for s in students))

    return RosterGenerateResponse(
        roster=roster,
        version_id=rv.id,
        version=version_num,
        metrics={
            "total_slots": total_slots,
            "go_count": go_count,
            "no_go_count": total_slots - go_count,
            "coverage": round(coverage, 3),
            "unassigned_count": len(roster.unassigned),
        },
    )


# ─────────────────────────────────────────────────────────────────────────────
# Dispatch Recompute (Level 2)
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/dispatch/recompute", response_model=RecomputeResponse, tags=["Dispatch"])
@limiter.limit(f"{settings.RATE_LIMIT_PER_MINUTE}/minute")
async def dispatch_recompute(
    request: Request,
    body: RecomputeRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Recompute roster after a disruption event. Idempotent via request_id.
    """
    # Idempotency check
    if body.request_id in _idempotency_store:
        logger.info("dispatch.idempotent_hit", request_id=body.request_id)
        return _idempotency_store[body.request_id]

    # Get latest roster version for the date's week
    week_start = _week_start_for_date(body.date)
    result = await db.execute(
        select(RosterVersion)
        .where(RosterVersion.week_start == week_start)
        .order_by(RosterVersion.version.desc())
        .limit(1)
    )
    rv = result.scalar_one_or_none()

    if not rv:
        raise HTTPException(
            status_code=404,
            detail=f"No roster found for week starting {week_start}. Generate one first."
        )

    from app.schemas import RosterSchema
    current_roster = RosterSchema(**rv.roster_json)
    correlation_id = str(uuid.uuid4())

    # Build agent
    students_r = await db.execute(select(Student))
    instructors_r = await db.execute(select(Instructor))
    students = {s.id: s for s in students_r.scalars().all()}
    instructors = {i.id: i for i in instructors_r.scalars().all()}

    agent = ReallocationAgent(
        db=db,
        weather_service=_weather_service,
        rag_service=_rag_service,
        scheduling_engine_factory=None,
    )

    updated_roster, diff, metrics = await agent.replan(
        current_roster,
        body.disruption_events,
        correlation_id=correlation_id,
    )

    # Save new roster version
    version_num = await _next_version(db, week_start)
    new_rv = RosterVersion(
        version=version_num,
        week_start=week_start,
        base_icao=rv.base_icao,
        roster_json=updated_roster.model_dump(),
        diff_json=[d.model_dump() for d in diff],
        created_by=f"api:/dispatch/recompute",
        correlation_id=correlation_id,
        affected_slots=[d.slot_id for d in diff],
        change_reasons=list({r for d in diff for r in [d.reason]}),
        change_citations=list({c for d in diff for c in d.citations}),
    )
    db.add(new_rv)
    await db.flush()

    response = RecomputeResponse(
        request_id=body.request_id,
        roster=updated_roster,
        version_id=new_rv.id,
        version=version_num,
        diff=diff,
        correlation_id=correlation_id,
        metrics=metrics,
    )

    # Store for idempotency
    _idempotency_store[body.request_id] = response
    return response


# ─────────────────────────────────────────────────────────────────────────────
# Roster Versions (Audit Trail)
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/roster/versions", response_model=RosterVersionsResponse, tags=["Roster"])
async def roster_versions(
    date_range: str = Query(None, description="YYYY-MM-DD,YYYY-MM-DD"),
    db: AsyncSession = Depends(get_db),
):
    """Get roster version history for audit trail."""
    query = select(RosterVersion).order_by(RosterVersion.created_at.desc())

    if date_range:
        parts = date_range.split(",")
        if len(parts) == 2:
            query = query.where(
                RosterVersion.week_start >= parts[0],
                RosterVersion.week_start <= parts[1],
            )

    result = await db.execute(query.limit(50))
    versions = result.scalars().all()

    return RosterVersionsResponse(
        versions=[
            RosterVersionSummary(
                id=v.id,
                version=v.version,
                week_start=v.week_start,
                created_at=v.created_at.isoformat() if v.created_at else "",
                created_by=v.created_by or "system",
                correlation_id=v.correlation_id,
                affected_slots_count=len(v.affected_slots or []),
                change_reasons=v.change_reasons or [],
            )
            for v in versions
        ],
        total=len(versions),
    )


@app.get("/roster/versions/{version_id}", tags=["Roster"])
async def get_roster_version(version_id: str, db: AsyncSession = Depends(get_db)):
    rv = await db.get(RosterVersion, version_id)
    if not rv:
        raise HTTPException(status_code=404, detail="Version not found")
    return {
        "id": rv.id,
        "version": rv.version,
        "week_start": rv.week_start,
        "roster": rv.roster_json,
        "diff": rv.diff_json,
        "created_at": rv.created_at.isoformat() if rv.created_at else None,
        "correlation_id": rv.correlation_id,
        "affected_slots": rv.affected_slots,
        "change_reasons": rv.change_reasons,
        "change_citations": rv.change_citations,
    }


# ─────────────────────────────────────────────────────────────────────────────
# Evaluation Harness
# ─────────────────────────────────────────────────────────────────────────────

@app.post("/eval/run", response_model=EvalRunResponse, tags=["Evaluation"])
async def eval_run(
    body: EvalRunRequest,
    db: AsyncSession = Depends(get_db),
):
    """Run evaluation harness against scenario snapshots."""
    from app.eval.harness import EvalHarness
    harness = EvalHarness(db, _weather_service, _rag_service)
    result = await harness.run(level=body.level, scenario_filter=body.scenario_filter)
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Utilities
# ─────────────────────────────────────────────────────────────────────────────

async def _next_version(db: AsyncSession, week_start: str) -> int:
    result = await db.execute(
        select(func.max(RosterVersion.version))
        .where(RosterVersion.week_start == week_start)
    )
    max_v = result.scalar()
    return (max_v or 0) + 1


def _week_start_for_date(date_str: str) -> str:
    from datetime import datetime, timedelta
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    monday = dt - timedelta(days=dt.weekday())
    return monday.strftime("%Y-%m-%d")
