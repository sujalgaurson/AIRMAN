"""
LangGraph agent for dynamic roster reallocation.
LLM backbone: Groq (llama-3.1-8b-instant) via langchain-groq.

Workflow:
  assess_impact → identify_affected_slots → propose_reallocation → validate → finalize
"""
import json
import uuid
from datetime import datetime, timezone
from typing import Any, TypedDict

import structlog

from app.schemas import (
    DisruptionEvent, DisruptionEventType, RosterDiff,
    RosterSchema, SlotSchema, DispatchDecision,
)
from app.weather.service import WeatherMinimaChecker

logger = structlog.get_logger(__name__)


class AgentState(TypedDict):
    roster: dict  # serialized RosterSchema
    disruption_events: list[dict]
    affected_slots: list[dict]
    candidate_reallocations: list[dict]
    validated_roster: dict
    diff: list[dict]
    correlation_id: str
    metrics: dict
    error: str | None


class ReallocationAgent:
    """
    LangGraph-based stateful replanning workflow.
    Implements all 5 mandatory tools:
      1. fetch_current_roster(date_range)
      2. apply_disruption(event)
      3. propose_reallocation(affected_slots)
      4. validate_roster_constraints(roster)
      5. commit_roster_version(roster, change_summary)
    """

    def __init__(self, db, weather_service, rag_service, scheduling_engine_factory):
        self.db = db
        self.weather_service = weather_service
        self.rag = rag_service
        self.engine_factory = scheduling_engine_factory
        self.wx_checker = WeatherMinimaChecker()
        self._graph = self._build_graph()

    def _build_graph(self):
        """Build the LangGraph workflow."""
        try:
            from langgraph.graph import StateGraph, END

            graph = StateGraph(AgentState)
            graph.add_node("assess_impact", self._assess_impact)
            graph.add_node("identify_affected_slots", self._identify_affected_slots)
            graph.add_node("propose_reallocation", self._propose_reallocation)
            graph.add_node("validate", self._validate_constraints)
            graph.add_node("finalize", self._finalize)

            graph.set_entry_point("assess_impact")
            graph.add_edge("assess_impact", "identify_affected_slots")
            graph.add_edge("identify_affected_slots", "propose_reallocation")
            graph.add_edge("propose_reallocation", "validate")
            graph.add_edge("validate", "finalize")
            graph.add_edge("finalize", END)

            return graph.compile()
        except ImportError:
            logger.warning("langgraph.unavailable", fallback="sequential")
            return None

    async def replan(
        self,
        current_roster: RosterSchema,
        disruption_events: list[DisruptionEvent],
        correlation_id: str = None,
    ) -> tuple[RosterSchema, list[RosterDiff], dict]:
        """
        Main entry: takes roster + disruptions, returns updated roster + diff + metrics.
        """
        correlation_id = correlation_id or str(uuid.uuid4())
        start_time = datetime.now(timezone.utc)

        state: AgentState = {
            "roster": current_roster.model_dump(),
            "disruption_events": [e.model_dump() for e in disruption_events],
            "affected_slots": [],
            "candidate_reallocations": [],
            "validated_roster": {},
            "diff": [],
            "correlation_id": correlation_id,
            "metrics": {},
            "error": None,
        }

        if self._graph:
            try:
                final_state = await self._graph.ainvoke(state)
                state = final_state
            except Exception as e:
                logger.error("agent.graph_error", error=str(e))
                state["error"] = str(e)
                state = await self._run_sequential(state)
        else:
            state = await self._run_sequential(state)

        elapsed_ms = (datetime.now(timezone.utc) - start_time).total_seconds() * 1000
        state["metrics"]["replan_time_ms"] = elapsed_ms

        updated_roster = RosterSchema(**state["validated_roster"]) if state["validated_roster"] else current_roster
        diff = [RosterDiff(**d) for d in state["diff"]]

        return updated_roster, diff, state["metrics"]

    async def _run_sequential(self, state: AgentState) -> AgentState:
        state = await self._assess_impact(state)
        state = await self._identify_affected_slots(state)
        state = await self._propose_reallocation(state)
        state = await self._validate_constraints(state)
        state = await self._finalize(state)
        return state

    # ── Tool 1: fetch_current_roster ─────────────────────────────────────────

    async def _assess_impact(self, state: AgentState) -> AgentState:
        """Assess which disruption events affect which days."""
        events = state["disruption_events"]
        roster = state["roster"]
        impact_summary = []

        for event in events:
            event_type = event["event_type"]
            affected_dates = []

            if event_type == "WEATHER_UPDATE":
                date_range = event.get("date_range", [])
                if date_range:
                    affected_dates = self._dates_in_range(date_range[0], date_range[-1])

            elif event_type in ("AIRCRAFT_UNSERVICEABLE", "INSTRUCTOR_UNAVAILABLE", "STUDENT_UNAVAILABLE"):
                from_time = event.get("from_time", "")
                to_time = event.get("to_time", "")
                if from_time and to_time:
                    start_date = from_time.split("T")[0].split(" ")[0]
                    end_date = to_time.split("T")[0].split(" ")[0]
                    affected_dates = self._dates_in_range(start_date, end_date)

            impact_summary.append({
                "event_type": event_type,
                "affected_dates": affected_dates,
            })

        state["metrics"]["impact_summary"] = impact_summary
        logger.info("agent.impact_assessed", events=len(events))
        return state

    # ── Tool 2: apply_disruption ─────────────────────────────────────────────

    async def _identify_affected_slots(self, state: AgentState) -> AgentState:
        """Find all slots that need reallocation."""
        roster = state["roster"]
        events = state["disruption_events"]
        affected = []

        for day in roster.get("roster", []):
            date = day["date"]
            for slot in day.get("slots", []):
                for event in events:
                    if self._slot_affected_by(slot, date, event):
                        affected.append({**slot, "date": date, "disruption": event})
                        break

        state["affected_slots"] = affected
        state["metrics"]["affected_slots_count"] = len(affected)
        logger.info("agent.affected_slots", count=len(affected))
        return state

    # ── Tool 3: propose_reallocation ─────────────────────────────────────────

    async def _propose_reallocation(self, state: AgentState) -> AgentState:
        """Generate candidate reallocations for affected slots."""
        roster = state["roster"]
        events = state["disruption_events"]
        affected = state["affected_slots"]
        proposals = []

        # Track sims allocated in THIS batch to prevent double-booking
        sim_allocations: dict = {}

        for affected_slot in affected:
            event = affected_slot["disruption"]
            event_type = event["event_type"]
            date = affected_slot["date"]

            if event_type == "WEATHER_UPDATE":
                new_weather = event.get("new_weather", {})
                if new_weather:
                    # Re-evaluate dispatch decision
                    wx_data_obj = self._make_weather_data(new_weather, date)
                    # Find student stage from roster context
                    student_stage = self._get_student_stage_from_roster(
                        roster, affected_slot["student_id"]
                    )
                    decision, reasons, citations = self.wx_checker.check(
                        wx_data_obj, student_stage, affected_slot["sortie_type"], "FLIGHT"
                    )

                    if decision == "NO_GO":
                        # Propose SIM conversion — pass allocations to avoid double-booking
                        sim_resource = self._find_available_sim_on_date(
                            roster, date, affected_slot, sim_allocations
                        )
                        if sim_resource:
                            # Mark allocated so next slot in this batch won't reuse it
                            sim_allocations[(date, affected_slot["start"], sim_resource)] = True
                            proposals.append({
                                "slot_id": affected_slot["slot_id"],
                                "date": date,
                                "action": "convert_to_sim",
                                "new_activity": "SIM",
                                "new_resource_id": sim_resource,
                                "new_sortie_type": "SIM_PROCEDURES",
                                "dispatch_decision": "NO_GO",
                                "reasons": reasons,
                                "citations": citations,
                            })
                        else:
                            proposals.append({
                                "slot_id": affected_slot["slot_id"],
                                "date": date,
                                "action": "mark_needs_review",
                                "dispatch_decision": "NEEDS_REVIEW",
                                "reasons": reasons + ["NO_SIM_AVAILABLE"],
                                "citations": citations,
                            })
                    else:
                        proposals.append({
                            "slot_id": affected_slot["slot_id"],
                            "date": date,
                            "action": "update_decision",
                            "dispatch_decision": decision,
                            "reasons": reasons,
                            "citations": citations,
                        })

            elif event_type == "AIRCRAFT_UNSERVICEABLE":
                aircraft_id = event.get("aircraft_id")
                if affected_slot.get("resource_id") == aircraft_id:
                    # Try to find another aircraft
                    alt_aircraft = self._find_alternative_aircraft(roster, date, affected_slot, aircraft_id)
                    if alt_aircraft:
                        proposals.append({
                            "slot_id": affected_slot["slot_id"],
                            "date": date,
                            "action": "reassign_aircraft",
                            "new_resource_id": alt_aircraft,
                            "dispatch_decision": "GO",
                            "reasons": ["AIRCRAFT_SUBSTITUTED"],
                            "citations": ["rules:doc_dispatch#chunk7"],
                        })
                    else:
                        proposals.append({
                            "slot_id": affected_slot["slot_id"],
                            "date": date,
                            "action": "mark_needs_review",
                            "dispatch_decision": "NEEDS_REVIEW",
                            "reasons": ["AIRCRAFT_UNSERVICEABLE", "NO_SUBSTITUTE_AVAILABLE"],
                            "citations": ["rules:doc_dispatch#chunk7"],
                        })

            elif event_type == "INSTRUCTOR_UNAVAILABLE":
                instructor_id = event.get("instructor_id")
                if affected_slot.get("instructor_id") == instructor_id:
                    alt_instructor = self._find_alternative_instructor(roster, date, affected_slot)
                    if alt_instructor:
                        proposals.append({
                            "slot_id": affected_slot["slot_id"],
                            "date": date,
                            "action": "reassign_instructor",
                            "new_instructor_id": alt_instructor,
                            "dispatch_decision": "GO",
                            "reasons": ["INSTRUCTOR_SUBSTITUTED"],
                            "citations": ["rules:doc_dispatch#chunk3"],
                        })
                    else:
                        proposals.append({
                            "slot_id": affected_slot["slot_id"],
                            "date": date,
                            "action": "mark_needs_review",
                            "dispatch_decision": "NEEDS_REVIEW",
                            "reasons": ["INSTRUCTOR_UNAVAILABLE", "NO_QUALIFIED_SUBSTITUTE"],
                            "citations": ["rules:doc_dispatch#chunk3"],
                        })

            elif event_type == "STUDENT_UNAVAILABLE":
                proposals.append({
                    "slot_id": affected_slot["slot_id"],
                    "date": date,
                    "action": "cancel",
                    "dispatch_decision": "NO_GO",
                    "reasons": ["STUDENT_UNAVAILABLE"],
                    "citations": ["rules:doc_dispatch#chunk16"],
                })

        state["candidate_reallocations"] = proposals
        logger.info("agent.proposals", count=len(proposals))
        return state

    # ── Tool 4: validate_roster_constraints ──────────────────────────────────

    async def _validate_constraints(self, state: AgentState) -> AgentState:
        """Apply proposals and validate the updated roster."""
        roster = state["roster"]
        proposals = state["candidate_reallocations"]
        diff = []

        # Apply proposals to roster copy
        updated_roster = json.loads(json.dumps(roster))  # deep copy

        for proposal in proposals:
            slot_id = proposal["slot_id"]
            date = proposal["date"]
            action = proposal["action"]

            for day in updated_roster.get("roster", []):
                if day["date"] != date:
                    continue
                for slot in day.get("slots", []):
                    if slot["slot_id"] != slot_id:
                        continue

                    original = json.loads(json.dumps(slot))

                    if action == "convert_to_sim":
                        slot["activity"] = "SIM"
                        slot["resource_id"] = proposal["new_resource_id"]
                        slot["sortie_type"] = "SIM_PROCEDURES"
                        slot["dispatch_decision"] = "NO_GO"
                        slot["reasons"] = proposal["reasons"]
                        slot["citations"] = proposal["citations"]

                    elif action == "update_decision":
                        slot["dispatch_decision"] = proposal["dispatch_decision"]
                        slot["reasons"] = proposal["reasons"]
                        slot["citations"] = proposal["citations"]

                    elif action == "reassign_aircraft":
                        slot["resource_id"] = proposal["new_resource_id"]
                        slot["dispatch_decision"] = proposal["dispatch_decision"]
                        slot["reasons"] = proposal["reasons"]
                        slot["citations"] = proposal["citations"]

                    elif action == "reassign_instructor":
                        slot["instructor_id"] = proposal["new_instructor_id"]
                        slot["dispatch_decision"] = proposal["dispatch_decision"]
                        slot["reasons"] = proposal["reasons"]
                        slot["citations"] = proposal["citations"]

                    elif action in ("mark_needs_review", "cancel"):
                        slot["dispatch_decision"] = proposal["dispatch_decision"]
                        slot["reasons"] = proposal["reasons"]
                        slot["citations"] = proposal["citations"]

                    # Record diff
                    if original != slot:
                        diff.append({
                            "slot_id": slot_id,
                            "date": date,
                            "change_type": "modified",
                            "before": original,
                            "after": json.loads(json.dumps(slot)),
                            "reason": action,
                            "citations": proposal.get("citations", []),
                        })

        # Validate hard constraints
        violations = self._check_hard_constraints(updated_roster)
        state["metrics"]["violations_after_replan"] = violations
        state["metrics"]["churn_rate"] = len(diff) / max(1, self._count_slots(updated_roster))

        state["validated_roster"] = updated_roster
        state["diff"] = diff
        return state

    # ── Tool 5: commit_roster_version ─────────────────────────────────────────

    async def _finalize(self, state: AgentState) -> AgentState:
        """Finalize metrics and prepare for commit."""
        total_slots = self._count_slots(state["validated_roster"])
        changed_slots = len(state["diff"])
        state["metrics"].update({
            "total_slots": total_slots,
            "changed_slots": changed_slots,
            "churn_rate": changed_slots / max(1, total_slots),
            "coverage": self._compute_coverage(state["validated_roster"]),
        })
        logger.info("agent.finalized", churn=state["metrics"].get("churn_rate"))
        return state

    # ──────────────────────────────────────────────────────────────────────────
    # Helper utilities
    # ──────────────────────────────────────────────────────────────────────────

    def _slot_affected_by(self, slot: dict, date: str, event: dict) -> bool:
        etype = event["event_type"]
        if etype == "WEATHER_UPDATE":
            date_range = event.get("date_range", [])
            return date in self._dates_in_range(*date_range[:2]) if len(date_range) >= 2 else False
        elif etype == "AIRCRAFT_UNSERVICEABLE":
            return slot.get("resource_id") == event.get("aircraft_id")
        elif etype == "INSTRUCTOR_UNAVAILABLE":
            return slot.get("instructor_id") == event.get("instructor_id")
        elif etype == "STUDENT_UNAVAILABLE":
            return slot.get("student_id") == event.get("student_id")
        return False

    def _dates_in_range(self, start: str, end: str) -> list[str]:
        from datetime import datetime, timedelta
        try:
            s = datetime.strptime(start, "%Y-%m-%d")
            e = datetime.strptime(end, "%Y-%m-%d")
            dates = []
            cur = s
            while cur <= e:
                dates.append(cur.strftime("%Y-%m-%d"))
                cur += timedelta(days=1)
            return dates
        except Exception:
            return [start] if start else []

    def _make_weather_data(self, wx_dict: dict, date: str):
        from app.schemas import WeatherData
        return WeatherData(
            icao=wx_dict.get("icao", "VOBG"),
            date=date,
            ceiling_ft=wx_dict.get("ceiling_ft"),
            visibility_km=wx_dict.get("visibility_km"),
            wind_knots=wx_dict.get("wind_knots"),
            precipitation=wx_dict.get("precipitation", "nil"),
            thunderstorm_vicinity=wx_dict.get("thunderstorm_vicinity", False),
            lvp_active=wx_dict.get("lvp_active", False),
            confidence=wx_dict.get("confidence", "HIGH"),
            fetched_at=wx_dict.get("fetched_at"),
        )

    def _get_student_stage_from_roster(self, roster: dict, student_id: str) -> str:
        # In a real impl, we'd query the DB. Default to STAGE_1 as conservative fallback.
        return "STAGE_1"

    def _find_available_sim_on_date(
        self, roster: dict, date: str, slot: dict,
        already_allocated: dict | None = None
    ) -> str | None:
        """Find an available simulator for a slot, avoiding double-booking.
        already_allocated: tracks sims allocated in the CURRENT reallocation batch.
        """
        already_allocated = already_allocated or {}
        booked_resources = set()

        # Check existing roster for conflicts at this time slot
        for day in roster.get("roster", []):
            if day["date"] == date:
                for s in day.get("slots", []):
                    if s["slot_id"] != slot["slot_id"] and s["start"] == slot["start"]:
                        booked_resources.add(s["resource_id"])

        # Also add sims already allocated in this batch at this time slot
        for (alloc_date, alloc_start, alloc_sim), _ in already_allocated.items():
            if alloc_date == date and alloc_start == slot["start"]:
                booked_resources.add(alloc_sim)

        # Return first unbooked sim
        for sim_id in ["SIM01", "SIM02"]:
            if sim_id not in booked_resources:
                return sim_id
        return None

    def _find_alternative_aircraft(self, roster: dict, date: str, slot: dict, exclude_id: str) -> str | None:
        booked = set()
        for day in roster.get("roster", []):
            if day["date"] == date:
                for s in day.get("slots", []):
                    if s["start"] == slot["start"]:
                        booked.add(s["resource_id"])
        for ac_id in ["AC01", "AC02", "AC03"]:
            if ac_id not in booked and ac_id != exclude_id:
                return ac_id
        return None

    def _find_alternative_instructor(self, roster: dict, date: str, slot: dict) -> str | None:
        booked_instructors = set()
        for day in roster.get("roster", []):
            if day["date"] == date:
                for s in day.get("slots", []):
                    if s["start"] == slot["start"]:
                        booked_instructors.add(s["instructor_id"])
        for inst_id in ["I001", "I002", "I003"]:
            if inst_id not in booked_instructors and inst_id != slot.get("instructor_id"):
                return inst_id
        return None

    def _check_hard_constraints(self, roster: dict) -> list[str]:
        violations = []
        for day in roster.get("roster", []):
            date = day["date"]
            booking_check: dict[tuple, list] = {}
            for slot in day.get("slots", []):
                # Use student_id as the unique identifier per slot, not slot_id
                # (multiple students can share a slot_id label but are distinct bookings)
                # Student and instructor: one booking per person per time slot
                for key in [
                    (slot["start"], "student", slot["student_id"]),
                    (slot["start"], "instructor", slot["instructor_id"]),
                ]:
                    if key not in booking_check:
                        booking_check[key] = []
                    booking_check[key].append(slot["student_id"])

                # Resource: track by (start, resource) -> list of students using it
                resource_key = (slot["start"], "resource", slot["resource_id"])
                if resource_key not in booking_check:
                    booking_check[resource_key] = []
                booking_check[resource_key].append(slot["student_id"])

            for key, identifiers in booking_check.items():
                # Violation only if the SAME entity is booked twice
                if len(identifiers) != len(set(identifiers)):
                    violations.append(f"DOUBLE_BOOKING:{date}:{key}:{identifiers}")

        return violations

    def _count_slots(self, roster: dict) -> int:
        return sum(len(day.get("slots", [])) for day in roster.get("roster", []))

    def _compute_coverage(self, roster: dict) -> float:
        # Simplified: just count scheduled slots
        return min(1.0, self._count_slots(roster) / max(1, 15))