from sqlalchemy import (
    Column, String, Integer, Float, Boolean, DateTime, JSON, Text, ForeignKey, Index
)
from sqlalchemy.orm import DeclarativeBase, relationship
from sqlalchemy.sql import func
import uuid


def gen_uuid():
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class Student(Base):
    __tablename__ = "students"

    id = Column(String(50), primary_key=True)
    name = Column(String(200), nullable=False)
    stage = Column(String(20), nullable=False)
    priority = Column(Integer, default=3)
    solo_eligible = Column(Boolean, default=False)
    required_sorties_per_week = Column(Integer, default=3)
    availability = Column(JSON, nullable=False)
    completed_sorties = Column(Integer, default=0)
    sortie_types_needed = Column(JSON, nullable=False)
    raw_data = Column(JSON)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Instructor(Base):
    __tablename__ = "instructors"

    id = Column(String(50), primary_key=True)
    name = Column(String(200), nullable=False)
    ratings = Column(JSON, nullable=False)
    currency = Column(JSON, nullable=False)
    max_duty_hours_per_day = Column(Float, default=8.0)
    sim_instructor = Column(Boolean, default=False)
    availability = Column(JSON, nullable=False)
    raw_data = Column(JSON)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Aircraft(Base):
    __tablename__ = "aircraft"

    id = Column(String(50), primary_key=True)
    type = Column(String(50), nullable=False)
    call_sign = Column(String(20), nullable=False)
    maintenance_status = Column(String(30), default="SERVICEABLE")
    maintenance_blocks = Column(JSON, default=list)
    sim_mapping = Column(String(50))
    availability_windows = Column(JSON, nullable=False)
    raw_data = Column(JSON)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class Simulator(Base):
    __tablename__ = "simulators"

    id = Column(String(50), primary_key=True)
    type = Column(String(50), nullable=False)
    max_sessions_per_day = Column(Integer, default=4)
    availability = Column(JSON, nullable=False)
    raw_data = Column(JSON)
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class TimeSlot(Base):
    __tablename__ = "time_slots"

    slot_id = Column(String(20), primary_key=True)
    start = Column(String(10), nullable=False)
    end = Column(String(10), nullable=False)
    duration_hours = Column(Float, nullable=False)
    label = Column(String(100))
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class RulesDoc(Base):
    __tablename__ = "rules_docs"

    id = Column(String(50), primary_key=True, default=gen_uuid)
    doc_id = Column(String(100), nullable=False, unique=True)
    title = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    doc_type = Column(String(50))  # weather_minima | dispatch_rules
    version = Column(String(20))
    chunks = Column(JSON)  # pre-chunked sections
    updated_at = Column(DateTime(timezone=True), onupdate=func.now())
    created_at = Column(DateTime(timezone=True), server_default=func.now())


class IngestionRun(Base):
    __tablename__ = "ingestion_runs"

    id = Column(String(50), primary_key=True, default=gen_uuid)
    run_at = Column(DateTime(timezone=True), server_default=func.now())
    source_hash = Column(String(64), nullable=False)
    status = Column(String(20), default="PENDING")  # PENDING | SUCCESS | FAILED
    records_inserted = Column(Integer, default=0)
    records_updated = Column(Integer, default=0)
    records_unchanged = Column(Integer, default=0)
    diff_summary = Column(JSON)
    error_message = Column(Text)

    __table_args__ = (Index("ix_ingestion_runs_run_at", "run_at"),)


class RosterVersion(Base):
    __tablename__ = "roster_versions"

    id = Column(String(50), primary_key=True, default=gen_uuid)
    version = Column(Integer, nullable=False)
    week_start = Column(String(10), nullable=False)  # YYYY-MM-DD
    base_icao = Column(String(10), nullable=False)
    roster_json = Column(JSON, nullable=False)
    diff_json = Column(JSON)
    created_by = Column(String(100), default="system")
    correlation_id = Column(String(50))
    affected_slots = Column(JSON)
    change_reasons = Column(JSON)
    change_citations = Column(JSON)
    created_at = Column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        Index("ix_roster_versions_week_start", "week_start"),
        Index("ix_roster_versions_version", "version"),
    )


class WeatherCache(Base):
    __tablename__ = "weather_cache"

    id = Column(String(50), primary_key=True, default=gen_uuid)
    icao = Column(String(10), nullable=False)
    date = Column(String(10), nullable=False)  # YYYY-MM-DD
    weather_data = Column(JSON, nullable=False)
    fetched_at = Column(DateTime(timezone=True), server_default=func.now())
    expires_at = Column(DateTime(timezone=True))

    __table_args__ = (
        Index("ix_weather_cache_icao_date", "icao", "date"),
    )
