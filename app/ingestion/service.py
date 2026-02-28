"""
Ingestion service — loads bucket data into Postgres with idempotency and diff logging.
"""
import hashlib
import json
import os
from datetime import datetime, timezone
from typing import Any

import structlog
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models import (
    Aircraft, IngestionRun, Instructor, RulesDoc,
    Simulator, Student, TimeSlot,
)

logger = structlog.get_logger(__name__)


def _hash_record(record: dict) -> str:
    return hashlib.md5(json.dumps(record, sort_keys=True).encode()).hexdigest()


def _hash_file(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


class IngestionService:
    def __init__(self, db: AsyncSession, bucket_path: str = None):
        self.db = db
        self.bucket_path = bucket_path or settings.BUCKET_PATH

    async def run(self, force_reload: bool = False) -> dict:
        run_id = None
        try:
            # Compute hash of entire bucket
            source_hash = await self._compute_bucket_hash()

            # Check if this exact bucket state was already ingested
            if not force_reload:
                last_run = await self._get_last_successful_run(source_hash)
                if last_run:
                    logger.info("ingestion.skipped", reason="no_changes", hash=source_hash)
                    return {
                        "run_id": last_run.id,
                        "status": "SKIPPED",
                        "records_inserted": 0,
                        "records_updated": 0,
                        "records_unchanged": last_run.records_inserted + last_run.records_updated,
                        "diff_summary": {"note": "No changes since last run"},
                        "message": "No changes detected; skipping ingestion.",
                    }

            # Create run record
            run = IngestionRun(source_hash=source_hash, status="PENDING")
            self.db.add(run)
            await self.db.flush()
            run_id = run.id

            stats = {"inserted": 0, "updated": 0, "unchanged": 0}
            diff: dict[str, list] = {
                "students": [], "instructors": [], "aircraft": [],
                "simulators": [], "time_slots": [], "rules_docs": [],
            }

            # Ingest each entity type
            await self._ingest_students(stats, diff)
            await self._ingest_instructors(stats, diff)
            await self._ingest_aircraft(stats, diff)
            await self._ingest_simulators(stats, diff)
            await self._ingest_time_slots(stats, diff)
            await self._ingest_rules_docs(stats, diff)

            # Mark run as successful
            run.status = "SUCCESS"
            run.records_inserted = stats["inserted"]
            run.records_updated = stats["updated"]
            run.records_unchanged = stats["unchanged"]
            run.diff_summary = {k: v for k, v in diff.items() if v}
            await self.db.flush()

            logger.info(
                "ingestion.complete",
                inserted=stats["inserted"],
                updated=stats["updated"],
                unchanged=stats["unchanged"],
            )

            return {
                "run_id": run.id,
                "status": "SUCCESS",
                "records_inserted": stats["inserted"],
                "records_updated": stats["updated"],
                "records_unchanged": stats["unchanged"],
                "diff_summary": run.diff_summary,
                "message": f"Ingestion complete: {stats['inserted']} inserted, {stats['updated']} updated.",
            }

        except Exception as e:
            logger.error("ingestion.failed", error=str(e))
            if run_id:
                await self.db.execute(
                    update(IngestionRun)
                    .where(IngestionRun.id == run_id)
                    .values(status="FAILED", error_message=str(e))
                )
            raise

    # ──────────────────────────────────────────────────────────────────────────

    async def _ingest_students(self, stats: dict, diff: dict):
        data = self._load_json("students.json")
        for raw in data:
            self._validate_student(raw)
            existing = await self.db.get(Student, raw["id"])
            new_hash = _hash_record(raw)

            if existing is None:
                student = Student(**self._map_student(raw), raw_data=raw)
                self.db.add(student)
                stats["inserted"] += 1
                diff["students"].append({"action": "INSERT", "id": raw["id"]})
            else:
                if _hash_record(existing.raw_data or {}) != new_hash:
                    for k, v in self._map_student(raw).items():
                        setattr(existing, k, v)
                    existing.raw_data = raw
                    stats["updated"] += 1
                    diff["students"].append({"action": "UPDATE", "id": raw["id"]})
                else:
                    stats["unchanged"] += 1

    async def _ingest_instructors(self, stats: dict, diff: dict):
        data = self._load_json("instructors.json")
        for raw in data:
            self._validate_instructor(raw)
            existing = await self.db.get(Instructor, raw["id"])
            new_hash = _hash_record(raw)

            if existing is None:
                inst = Instructor(**self._map_instructor(raw), raw_data=raw)
                self.db.add(inst)
                stats["inserted"] += 1
                diff["instructors"].append({"action": "INSERT", "id": raw["id"]})
            else:
                if _hash_record(existing.raw_data or {}) != new_hash:
                    for k, v in self._map_instructor(raw).items():
                        setattr(existing, k, v)
                    existing.raw_data = raw
                    stats["updated"] += 1
                    diff["instructors"].append({"action": "UPDATE", "id": raw["id"]})
                else:
                    stats["unchanged"] += 1

    async def _ingest_aircraft(self, stats: dict, diff: dict):
        data = self._load_json("aircraft.json")
        for raw in data:
            self._validate_aircraft(raw)
            existing = await self.db.get(Aircraft, raw["id"])
            new_hash = _hash_record(raw)

            if existing is None:
                ac = Aircraft(**self._map_aircraft(raw), raw_data=raw)
                self.db.add(ac)
                stats["inserted"] += 1
                diff["aircraft"].append({"action": "INSERT", "id": raw["id"]})
            else:
                if _hash_record(existing.raw_data or {}) != new_hash:
                    for k, v in self._map_aircraft(raw).items():
                        setattr(existing, k, v)
                    existing.raw_data = raw
                    stats["updated"] += 1
                    diff["aircraft"].append({"action": "UPDATE", "id": raw["id"]})
                else:
                    stats["unchanged"] += 1

    async def _ingest_simulators(self, stats: dict, diff: dict):
        data = self._load_json("simulators.json")
        for raw in data:
            existing = await self.db.get(Simulator, raw["id"])
            new_hash = _hash_record(raw)

            if existing is None:
                sim = Simulator(**self._map_simulator(raw), raw_data=raw)
                self.db.add(sim)
                stats["inserted"] += 1
                diff["simulators"].append({"action": "INSERT", "id": raw["id"]})
            else:
                if _hash_record(existing.raw_data or {}) != new_hash:
                    for k, v in self._map_simulator(raw).items():
                        setattr(existing, k, v)
                    existing.raw_data = raw
                    stats["updated"] += 1
                    diff["simulators"].append({"action": "UPDATE", "id": raw["id"]})
                else:
                    stats["unchanged"] += 1

    async def _ingest_time_slots(self, stats: dict, diff: dict):
        data = self._load_json("time_slots.json")
        for raw in data:
            existing = await self.db.get(TimeSlot, raw["slot_id"])

            if existing is None:
                ts = TimeSlot(
                    slot_id=raw["slot_id"],
                    start=raw["start"],
                    end=raw["end"],
                    duration_hours=raw["duration_hours"],
                    label=raw.get("label"),
                )
                self.db.add(ts)
                stats["inserted"] += 1
                diff["time_slots"].append({"action": "INSERT", "id": raw["slot_id"]})
            else:
                stats["unchanged"] += 1

    async def _ingest_rules_docs(self, stats: dict, diff: dict):
        for filename, doc_id, doc_type in [
            ("weather_minima.md", "doc_weather", "weather_minima"),
            ("dispatch_rules.md", "doc_dispatch", "dispatch_rules"),
        ]:
            filepath = os.path.join(self.bucket_path, filename)
            if not os.path.exists(filepath):
                logger.warning("ingestion.rules_doc.missing", filename=filename)
                continue

            with open(filepath, "r") as f:
                content = f.read()

            chunks = self._chunk_rules_doc(content, doc_id)

            result = await self.db.execute(
                select(RulesDoc).where(RulesDoc.doc_id == doc_id)
            )
            existing = result.scalar_one_or_none()
            new_hash = _hash_file(content)

            if existing is None:
                doc = RulesDoc(
                    doc_id=doc_id,
                    title=filename,
                    content=content,
                    doc_type=doc_type,
                    chunks=chunks,
                )
                self.db.add(doc)
                stats["inserted"] += 1
                diff["rules_docs"].append({"action": "INSERT", "id": doc_id})
            elif _hash_file(existing.content) != new_hash:
                existing.content = content
                existing.chunks = chunks
                stats["updated"] += 1
                diff["rules_docs"].append({"action": "UPDATE", "id": doc_id})
            else:
                stats["unchanged"] += 1

    # ──────────────────────────────────────────────────────────────────────────
    # Helpers
    # ──────────────────────────────────────────────────────────────────────────

    def _load_json(self, filename: str) -> list:
        filepath = os.path.join(self.bucket_path, filename)
        if not os.path.exists(filepath):
            raise FileNotFoundError(f"Bucket file not found: {filepath}")
        with open(filepath, "r") as f:
            return json.load(f)

    async def _compute_bucket_hash(self) -> str:
        combined = ""
        for filename in [
            "students.json", "instructors.json", "aircraft.json",
            "simulators.json", "time_slots.json", "weather_minima.md", "dispatch_rules.md",
        ]:
            filepath = os.path.join(self.bucket_path, filename)
            if os.path.exists(filepath):
                with open(filepath, "r") as f:
                    combined += f.read()
        return hashlib.sha256(combined.encode()).hexdigest()

    async def _get_last_successful_run(self, source_hash: str):
        result = await self.db.execute(
            select(IngestionRun)
            .where(IngestionRun.status == "SUCCESS")
            .where(IngestionRun.source_hash == source_hash)
            .order_by(IngestionRun.run_at.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    def _chunk_rules_doc(self, content: str, doc_id: str) -> list:
        """Split markdown doc into named chunks for RAG."""
        chunks = []
        current_chunk = None
        current_lines = []

        for line in content.split("\n"):
            if line.startswith("### chunk"):
                if current_chunk and current_lines:
                    chunks.append({
                        "id": f"{doc_id}#{current_chunk}",
                        "header": current_chunk,
                        "text": "\n".join(current_lines).strip(),
                    })
                # Extract chunk id
                parts = line.split("—", 1)
                chunk_id = parts[0].replace("###", "").strip().replace(" ", "")
                current_chunk = chunk_id.lower()
                current_lines = [line]
            elif current_chunk:
                current_lines.append(line)

        if current_chunk and current_lines:
            chunks.append({
                "id": f"{doc_id}#{current_chunk}",
                "header": current_chunk,
                "text": "\n".join(current_lines).strip(),
            })

        return chunks

    # ──────────────────────────────────────────────────────────────────────────
    # Validators
    # ──────────────────────────────────────────────────────────────────────────

    def _validate_student(self, raw: dict):
        required = ["id", "name", "stage", "availability", "sortie_types_needed"]
        for field in required:
            if field not in raw:
                raise ValueError(f"Student record missing field: {field}")

    def _validate_instructor(self, raw: dict):
        required = ["id", "name", "ratings", "currency", "availability"]
        for field in required:
            if field not in raw:
                raise ValueError(f"Instructor record missing field: {field}")

    def _validate_aircraft(self, raw: dict):
        required = ["id", "type", "call_sign", "availability_windows"]
        for field in required:
            if field not in raw:
                raise ValueError(f"Aircraft record missing field: {field}")

    # ──────────────────────────────────────────────────────────────────────────
    # Mappers
    # ──────────────────────────────────────────────────────────────────────────

    def _map_student(self, raw: dict) -> dict:
        return {
            "id": raw["id"],
            "name": raw["name"],
            "stage": raw["stage"],
            "priority": raw.get("priority", 3),
            "solo_eligible": raw.get("solo_eligible", False),
            "required_sorties_per_week": raw.get("required_sorties_per_week", 3),
            "availability": raw["availability"],
            "completed_sorties": raw.get("completed_sorties", 0),
            "sortie_types_needed": raw["sortie_types_needed"],
        }

    def _map_instructor(self, raw: dict) -> dict:
        return {
            "id": raw["id"],
            "name": raw["name"],
            "ratings": raw["ratings"],
            "currency": raw["currency"],
            "max_duty_hours_per_day": raw.get("max_duty_hours_per_day", 8.0),
            "sim_instructor": raw.get("sim_instructor", False),
            "availability": raw["availability"],
        }

    def _map_aircraft(self, raw: dict) -> dict:
        return {
            "id": raw["id"],
            "type": raw["type"],
            "call_sign": raw["call_sign"],
            "maintenance_status": raw.get("maintenance_status", "SERVICEABLE"),
            "maintenance_blocks": raw.get("maintenance_blocks", []),
            "sim_mapping": raw.get("sim_mapping"),
            "availability_windows": raw["availability_windows"],
        }

    def _map_simulator(self, raw: dict) -> dict:
        return {
            "id": raw["id"],
            "type": raw["type"],
            "max_sessions_per_day": raw.get("max_sessions_per_day", 4),
            "availability": raw["availability"],
        }
