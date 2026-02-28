from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any, Literal
from datetime import datetime
from enum import Enum


# ─── Enums ────────────────────────────────────────────────────────────────────

class DispatchDecision(str, Enum):
    GO = "GO"
    NO_GO = "NO_GO"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class ActivityType(str, Enum):
    FLIGHT = "FLIGHT"
    SIM = "SIM"


class SortieType(str, Enum):
    CIRCUITS = "CIRCUITS"
    NAV = "NAV"
    SOLO = "SOLO"
    CHK_PREP = "CHK_PREP"
    SIM_PROCEDURES = "SIM_PROCEDURES"


class DisruptionEventType(str, Enum):
    WEATHER_UPDATE = "WEATHER_UPDATE"
    AIRCRAFT_UNSERVICEABLE = "AIRCRAFT_UNSERVICEABLE"
    INSTRUCTOR_UNAVAILABLE = "INSTRUCTOR_UNAVAILABLE"
    STUDENT_UNAVAILABLE = "STUDENT_UNAVAILABLE"


# ─── Roster Schemas ───────────────────────────────────────────────────────────

class SlotSchema(BaseModel):
    slot_id: str
    start: str
    end: str
    activity: ActivityType
    student_id: str
    instructor_id: str
    resource_id: str  # aircraft or sim id
    sortie_type: SortieType
    dispatch_decision: DispatchDecision
    reasons: List[str] = []
    citations: List[str] = []


class DayRosterSchema(BaseModel):
    date: str  # YYYY-MM-DD
    slots: List[SlotSchema] = []


class UnassignedEntity(BaseModel):
    entity: Literal["student", "instructor", "aircraft"]
    id: str
    reason: str
    date: Optional[str] = None


class RosterSchema(BaseModel):
    week_start: str  # YYYY-MM-DD
    base_icao: str
    roster: List[DayRosterSchema]
    unassigned: List[UnassignedEntity] = []


# ─── Weather Schemas ──────────────────────────────────────────────────────────

class WeatherData(BaseModel):
    icao: str
    date: str
    ceiling_ft: Optional[float] = None  # feet AGL; None if CAVOK
    visibility_km: Optional[float] = None
    wind_knots: Optional[float] = None
    wind_direction: Optional[int] = None
    crosswind_component: Optional[float] = None
    precipitation: Optional[str] = None  # nil | light | moderate | heavy
    thunderstorm_vicinity: bool = False
    lvp_active: bool = False
    raw_metar: Optional[str] = None
    fetched_at: Optional[str] = None
    source: str = "aviationweather"
    confidence: str = "HIGH"  # HIGH | STALE | FALLBACK


# ─── Ingestion Schemas ────────────────────────────────────────────────────────

class IngestionRequest(BaseModel):
    bucket_path: Optional[str] = None
    force_reload: bool = False


class IngestionResponse(BaseModel):
    run_id: str
    status: str
    records_inserted: int
    records_updated: int
    records_unchanged: int
    diff_summary: Dict[str, Any] = {}
    message: str


# ─── Roster Generation Schemas ────────────────────────────────────────────────

class RosterGenerateRequest(BaseModel):
    week_start: str  # YYYY-MM-DD
    base_icao: str = "VOBG"
    force_regenerate: bool = False


class RosterGenerateResponse(BaseModel):
    roster: RosterSchema
    version_id: str
    version: int
    metrics: Dict[str, Any] = {}


# ─── Dispatch Recompute ───────────────────────────────────────────────────────

class DisruptionEvent(BaseModel):
    event_type: DisruptionEventType
    date_range: Optional[List[str]] = None  # [start, end] YYYY-MM-DD
    aircraft_id: Optional[str] = None
    instructor_id: Optional[str] = None
    student_id: Optional[str] = None
    from_time: Optional[str] = None  # ISO datetime or YYYY-MM-DD HH:MM
    to_time: Optional[str] = None
    new_weather: Optional[WeatherData] = None
    metadata: Dict[str, Any] = {}


class RecomputeRequest(BaseModel):
    request_id: str  # for idempotency
    date: str  # YYYY-MM-DD
    disruption_events: List[DisruptionEvent]


class RosterDiff(BaseModel):
    slot_id: str
    date: str
    change_type: Literal["added", "removed", "modified"]
    before: Optional[SlotSchema] = None
    after: Optional[SlotSchema] = None
    reason: str
    citations: List[str] = []


class RecomputeResponse(BaseModel):
    request_id: str
    roster: RosterSchema
    version_id: str
    version: int
    diff: List[RosterDiff]
    correlation_id: str
    metrics: Dict[str, Any] = {}


# ─── Roster Versions ──────────────────────────────────────────────────────────

class RosterVersionSummary(BaseModel):
    id: str
    version: int
    week_start: str
    created_at: str
    created_by: str
    correlation_id: Optional[str]
    affected_slots_count: int
    change_reasons: List[str] = []


class RosterVersionsResponse(BaseModel):
    versions: List[RosterVersionSummary]
    total: int


# ─── Eval Schemas ─────────────────────────────────────────────────────────────

class EvalRunRequest(BaseModel):
    scenario_filter: Optional[str] = None  # run specific scenario subset
    level: int = 1  # 1 or 2


class EvalMetrics(BaseModel):
    total_scenarios: int
    hard_constraint_violation_rate: float
    roster_coverage: float
    go_nogo_accuracy: float
    sim_conversion_correctness: float
    citation_coverage_rate: float
    churn_rate: Optional[float] = None
    avg_replan_time_ms: Optional[float] = None
    violations_found: List[str] = []
    passed: bool


class EvalRunResponse(BaseModel):
    run_id: str
    level: int
    metrics: EvalMetrics
    scenario_results: List[Dict[str, Any]] = []
    passed: bool
    message: str
