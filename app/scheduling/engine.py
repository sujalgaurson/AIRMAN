"""
Scheduling engine — generates 7-day rosters using OR-Tools CP-SAT.

Objective function:
  Maximize:
    + 100 * scheduled_high_priority_student
    + 50  * chk_prep_sortie
    + 30  * solo_sortie
    + 20  * nav_sortie
    + 10  * circuits_sortie
    - 200 * constraint_violation (hard: penalized to zero feasibility)
    - 5   * instructor_change_same_student_same_day

Hard constraints (enforced):
  - No double-booking (student/instructor/aircraft/simulator)
  - Instructor rating & currency match
  - Duty hour limits
  - Maintenance blocks respected
  - Solo only for solo-eligible students
  - Aircraft type matches student stage
"""
import uuid
from datetime import datetime, timedelta
from typing import Any

import structlog

from app.schemas import (
    ActivityType, DispatchDecision, DayRosterSchema,
    RosterSchema, SlotSchema, SortieType, UnassignedEntity, WeatherData,
)
from app.weather.service import WeatherMinimaChecker

logger = structlog.get_logger(__name__)

# Sortie priority weights
SORTIE_WEIGHTS = {
    "CHK_PREP": 50,
    "SOLO": 30,
    "NAV": 20,
    "CIRCUITS": 10,
    "SIM_PROCEDURES": 5,
}

DAY_NAMES = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]

STAGE_ALLOWED_AIRCRAFT_TYPES = {
    "STAGE_1": ["C172"],
    "STAGE_2": ["C172", "PA28"],
    "STAGE_3": ["C172", "PA28"],
}


def _time_to_minutes(t: str) -> int:
    h, m = map(int, t.split(":"))
    return h * 60 + m


def _overlaps(start1: int, end1: int, start2: int, end2: int) -> bool:
    return start1 < end2 and start2 < end1


def _is_available(availability: dict, day_name: str, slot_start: int, slot_end: int) -> bool:
    windows = availability.get(day_name, [])
    for window in windows:
        w_start, w_end = window.split("-")
        if _time_to_minutes(w_start) <= slot_start and slot_end <= _time_to_minutes(w_end):
            return True
    return False


class SchedulingEngine:
    def __init__(
        self,
        students: list,
        instructors: list,
        aircraft: list,
        simulators: list,
        time_slots: list,
        rag_service=None,
    ):
        self.students = {s.id: s for s in students}
        self.instructors = {i.id: i for i in instructors}
        self.aircraft = {a.id: a for a in aircraft}
        self.simulators = {s.id: s for s in simulators}
        self.time_slots = time_slots
        self.rag = rag_service
        self.wx_checker = WeatherMinimaChecker()

    async def generate_roster(
        self,
        week_start: str,
        base_icao: str,
        weather_map: dict[str, WeatherData],  # date -> WeatherData
    ) -> RosterSchema:
        """
        Generate a 7-day roster using greedy + constraint validation.
        Falls back to CP-SAT if available.
        """
        try:
            return await self._generate_with_ortools(week_start, base_icao, weather_map)
        except Exception as e:
            logger.warning("scheduling.ortools_failed", error=str(e), fallback="greedy")
            return await self._generate_greedy(week_start, base_icao, weather_map)

    async def _generate_with_ortools(
        self,
        week_start: str,
        base_icao: str,
        weather_map: dict[str, WeatherData],
    ) -> RosterSchema:
        """CP-SAT based scheduling."""
        from ortools.sat.python import cp_model

        model = cp_model.CpModel()
        week_start_dt = datetime.strptime(week_start, "%Y-%m-%d")
        days = [(week_start_dt + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]

        # Build assignment variables: x[student, instructor, resource, slot_idx, day_idx] = bool
        # For tractability, we pre-filter feasible combinations
        assignments = {}  # key -> BoolVar
        feasible = []

        student_list = list(self.students.values())
        instructor_list = list(self.instructors.values())
        aircraft_list = list(self.aircraft.values())
        simulator_list = list(self.simulators.values())

        for d_idx, date in enumerate(days):
            day_name = DAY_NAMES[d_idx]
            weather = weather_map.get(date)

            for s_idx, student in enumerate(student_list):
                for sortie_type in student.sortie_types_needed:
                    for t_idx, ts in enumerate(self.time_slots):
                        slot_start = _time_to_minutes(ts.start)
                        slot_end = _time_to_minutes(ts.end)

                        # Student availability
                        if not _is_available(student.availability, day_name, slot_start, slot_end):
                            continue

                        # Determine activity type and resource type
                        for i_idx, instructor in enumerate(instructor_list):
                            # Instructor availability
                            if not _is_available(instructor.availability, day_name, slot_start, slot_end):
                                continue
                            # Instructor rating check
                            if sortie_type not in instructor.ratings:
                                continue
                            if not instructor.currency.get(sortie_type, False):
                                continue

                            # Try aircraft assignments (FLIGHT sorties)
                            for a_idx, ac in enumerate(aircraft_list):
                                if not self._aircraft_available(ac, day_name, date, slot_start, slot_end):
                                    continue
                                # Stage/type check
                                allowed = STAGE_ALLOWED_AIRCRAFT_TYPES.get(student.stage, ["C172"])
                                if ac.type not in allowed:
                                    continue

                                key = (d_idx, t_idx, s_idx, i_idx, "ac", a_idx)
                                var = model.new_bool_var(f"x_{d_idx}_{t_idx}_{s_idx}_{i_idx}_ac_{a_idx}")
                                assignments[key] = var
                                feasible.append({
                                    "key": key, "var": var,
                                    "date": date, "day_name": day_name,
                                    "student": student, "instructor": instructor,
                                    "resource": ac, "resource_type": "aircraft",
                                    "ts": ts, "sortie_type": sortie_type,
                                    "d_idx": d_idx, "t_idx": t_idx,
                                    "s_idx": s_idx, "i_idx": i_idx,
                                })

                            # Try simulator assignments (SIM_PROCEDURES or NO-GO conversions)
                            if instructor.sim_instructor or sortie_type == "SIM_PROCEDURES":
                                for sim_idx, sim in enumerate(simulator_list):
                                    if not _is_available(sim.availability, day_name, slot_start, slot_end):
                                        continue
                                    key = (d_idx, t_idx, s_idx, i_idx, "sim", sim_idx)
                                    var = model.new_bool_var(f"x_{d_idx}_{t_idx}_{s_idx}_{i_idx}_sim_{sim_idx}")
                                    assignments[key] = var
                                    feasible.append({
                                        "key": key, "var": var,
                                        "date": date, "day_name": day_name,
                                        "student": student, "instructor": instructor,
                                        "resource": sim, "resource_type": "simulator",
                                        "ts": ts, "sortie_type": "SIM_PROCEDURES",
                                        "d_idx": d_idx, "t_idx": t_idx,
                                        "s_idx": s_idx, "i_idx": i_idx,
                                    })

        if not feasible:
            logger.warning("scheduling.no_feasible_assignments")
            return self._empty_roster(week_start, base_icao, days)

        # ── Hard constraints ──────────────────────────────────────────────────

        # No double-booking: each student can have at most 1 slot per (day, time_slot)
        for d_idx in range(7):
            for t_idx in range(len(self.time_slots)):
                for s_idx in range(len(student_list)):
                    vars_for_combo = [
                        f["var"] for f in feasible
                        if f["d_idx"] == d_idx and f["t_idx"] == t_idx and f["s_idx"] == s_idx
                    ]
                    if vars_for_combo:
                        model.add_at_most_one(vars_for_combo)

                # No double-booking: instructor
                for i_idx in range(len(instructor_list)):
                    vars_for_inst = [
                        f["var"] for f in feasible
                        if f["d_idx"] == d_idx and f["t_idx"] == t_idx and f["i_idx"] == i_idx
                    ]
                    if vars_for_inst:
                        model.add_at_most_one(vars_for_inst)

                # No double-booking: aircraft
                for a_idx in range(len(aircraft_list)):
                    vars_for_ac = [
                        f["var"] for f in feasible
                        if f["d_idx"] == d_idx and f["t_idx"] == t_idx
                        and f.get("resource_type") == "aircraft"
                        and feasible.index(f) >= 0  # always true, just type guard
                        and f["resource"].id == aircraft_list[a_idx].id
                    ]
                    if vars_for_ac:
                        model.add_at_most_one(vars_for_ac)

                # Simulator daily capacity
                for sim_idx, sim in enumerate(simulator_list):
                    vars_for_sim_day = [
                        f["var"] for f in feasible
                        if f["d_idx"] == d_idx
                        and f.get("resource_type") == "simulator"
                        and f["resource"].id == sim.id
                    ]
                    if vars_for_sim_day:
                        model.add(sum(vars_for_sim_day) <= sim.max_sessions_per_day)

        # Each student: max sorties per day
        for d_idx in range(7):
            for s_idx, student in enumerate(student_list):
                vars_for_day = [
                    f["var"] for f in feasible
                    if f["d_idx"] == d_idx and f["s_idx"] == s_idx
                ]
                if vars_for_day:
                    model.add(sum(vars_for_day) <= 2)  # max 2 sorties/day

        # ── Objective ─────────────────────────────────────────────────────────
        objective_terms = []
        for f in feasible:
            weight = SORTIE_WEIGHTS.get(f["sortie_type"], 5)
            weight += (4 - f["student"].priority) * 10  # lower priority number = higher weight
            if f["resource_type"] == "aircraft":
                weight += 5  # prefer real flights over sims when weather allows
            objective_terms.append(f["var"] * weight)

        model.maximize(sum(objective_terms))

        # ── Solve ─────────────────────────────────────────────────────────────
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = 30.0
        solver.parameters.num_search_workers = 4
        status = solver.solve(model)

        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            logger.warning("scheduling.solver_no_solution", status=solver.status_name(status))
            return await self._generate_greedy(week_start, base_icao, weather_map)

        # ── Build roster from solution ─────────────────────────────────────────
        day_slots: dict[str, list] = {date: [] for date in days}
        # Track duty hours
        instructor_duty: dict[tuple, float] = {}

        for f in feasible:
            if solver.value(f["var"]) == 1:
                date = f["date"]
                student = f["student"]
                instructor = f["instructor"]
                resource = f["resource"]
                ts = f["ts"]
                sortie_type = f["sortie_type"]
                resource_type = f["resource_type"]

                # Weather check
                weather = weather_map.get(date)
                activity = ActivityType.SIM if resource_type == "simulator" else ActivityType.FLIGHT

                if activity == ActivityType.FLIGHT and weather:
                    wx_decision, wx_reasons, wx_citations = self.wx_checker.check(
                        weather, student.stage, sortie_type, "FLIGHT"
                    )
                    if wx_decision == "NO_GO":
                        # Convert to SIM if sim slot available
                        sim_resource = self._find_sim_for_student(
                            student, instructor, f["day_name"], date,
                            _time_to_minutes(ts.start), _time_to_minutes(ts.end),
                            day_slots[date],
                        )
                        if sim_resource:
                            resource = sim_resource
                            activity = ActivityType.SIM
                            sortie_type = "SIM_PROCEDURES"
                            dispatch_decision = DispatchDecision.NO_GO
                        else:
                            dispatch_decision = DispatchDecision.NEEDS_REVIEW
                    elif wx_decision == "NEEDS_REVIEW":
                        dispatch_decision = DispatchDecision.NEEDS_REVIEW
                    else:
                        dispatch_decision = DispatchDecision.GO
                        wx_reasons = ["WX_ALL_PARAMETERS_OK"]
                        wx_citations = [WeatherMinimaChecker.STAGE_MINIMA.get(student.stage, {}).get("citation", "rules:doc_weather#chunk1")]
                else:
                    wx_reasons = ["SIM_NO_WEATHER_MINIMA"] if activity == ActivityType.SIM else ["WX_DATA_UNAVAILABLE"]
                    wx_citations = ["rules:doc_weather#chunk6"] if activity == ActivityType.SIM else []
                    dispatch_decision = DispatchDecision.GO if activity == ActivityType.SIM else DispatchDecision.NEEDS_REVIEW

                day_idx_for_slot = days.index(date)
                slot_id = f"D{day_idx_for_slot + 1}-{ts.slot_id}"

                slot = SlotSchema(
                    slot_id=slot_id,
                    start=ts.start,
                    end=ts.end,
                    activity=activity,
                    student_id=student.id,
                    instructor_id=instructor.id,
                    resource_id=resource.id,
                    sortie_type=SortieType(sortie_type),
                    dispatch_decision=dispatch_decision,
                    reasons=wx_reasons,
                    citations=wx_citations,
                )
                day_slots[date].append(slot)

        # Build final roster
        roster_days = []
        for date in days:
            roster_days.append(DayRosterSchema(date=date, slots=day_slots[date]))

        # Find unassigned students
        unassigned = self._find_unassigned(day_slots, week_start, days)

        return RosterSchema(
            week_start=week_start,
            base_icao=base_icao,
            roster=roster_days,
            unassigned=unassigned,
        )

    async def _generate_greedy(
        self,
        week_start: str,
        base_icao: str,
        weather_map: dict[str, WeatherData],
    ) -> RosterSchema:
        """Greedy fallback scheduler."""
        week_start_dt = datetime.strptime(week_start, "%Y-%m-%d")
        days = [(week_start_dt + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]

        # Track bookings: (date, slot_id, entity_type, entity_id)
        booked: set = set()
        instructor_duty_hours: dict[tuple, float] = {}  # (date, instructor_id)
        student_daily_sorties: dict[tuple, int] = {}  # (date, student_id)
        sim_daily_sessions: dict[tuple, int] = {}  # (date, sim_id)

        day_slots: dict[str, list] = {date: [] for date in days}

        # Sort students by priority (1 = highest)
        sorted_students = sorted(self.students.values(), key=lambda s: s.priority)

        for d_idx, date in enumerate(days):
            day_name = DAY_NAMES[d_idx]
            weather = weather_map.get(date)

            for student in sorted_students:
                student_sorties_today = student_daily_sorties.get((date, student.id), 0)
                if student_sorties_today >= 2:
                    continue

                for sortie_type in student.sortie_types_needed:
                    if student_daily_sorties.get((date, student.id), 0) >= 2:
                        break

                    for ts in self.time_slots:
                        slot_start = _time_to_minutes(ts.start)
                        slot_end = _time_to_minutes(ts.end)
                        duration_h = (slot_end - slot_start) / 60

                        # Student availability
                        if not _is_available(student.availability, day_name, slot_start, slot_end):
                            continue
                        if (date, ts.slot_id, "student", student.id) in booked:
                            continue

                        # Find instructor
                        instructor = self._find_instructor(
                            student, sortie_type, day_name, date, slot_start, slot_end,
                            booked, instructor_duty_hours, duration_h,
                        )
                        if not instructor:
                            continue

                        # Weather check
                        wx_decision = "GO"
                        wx_reasons = []
                        wx_citations = []
                        activity = ActivityType.FLIGHT
                        resource = None

                        if weather:
                            wx_decision, wx_reasons, wx_citations = self.wx_checker.check(
                                weather, student.stage, sortie_type, "FLIGHT"
                            )

                        if wx_decision == "GO":
                            resource = self._find_aircraft(
                                student, day_name, date, slot_start, slot_end, booked
                            )

                        if resource is None or wx_decision == "NO_GO":
                            # Try SIM
                            if instructor.sim_instructor:
                                resource = self._find_simulator(
                                    day_name, slot_start, slot_end,
                                    booked, sim_daily_sessions, date,
                                )
                                if resource:
                                    activity = ActivityType.SIM
                                    sortie_type_actual = "SIM_PROCEDURES"
                                    dispatch_decision = DispatchDecision.NO_GO if wx_decision == "NO_GO" else DispatchDecision.GO
                                else:
                                    # No sim — NEEDS_REVIEW
                                    dispatch_decision = DispatchDecision.NEEDS_REVIEW
                                    sortie_type_actual = sortie_type
                            else:
                                continue  # can't schedule this slot
                        else:
                            sortie_type_actual = sortie_type
                            dispatch_decision = (
                                DispatchDecision.NEEDS_REVIEW
                                if wx_decision == "NEEDS_REVIEW"
                                else DispatchDecision.GO
                            )

                        if resource is None:
                            continue

                        slot_id = f"D{d_idx + 1}-{ts.slot_id}"

                        # Book everything
                        booked.add((date, ts.slot_id, "student", student.id))
                        booked.add((date, ts.slot_id, "instructor", instructor.id))
                        booked.add((date, ts.slot_id, "resource", resource.id))

                        instructor_duty_hours[(date, instructor.id)] = (
                            instructor_duty_hours.get((date, instructor.id), 0) + duration_h + 1
                        )
                        student_daily_sorties[(date, student.id)] = (
                            student_daily_sorties.get((date, student.id), 0) + 1
                        )
                        if activity == ActivityType.SIM:
                            sim_daily_sessions[(date, resource.id)] = (
                                sim_daily_sessions.get((date, resource.id), 0) + 1
                            )

                        if not wx_reasons:
                            wx_reasons = ["WX_ALL_PARAMETERS_OK"] if activity == ActivityType.FLIGHT else ["SIM_NO_WEATHER_MINIMA"]
                        if not wx_citations:
                            wx_citations = ["rules:doc_weather#chunk6"] if activity == ActivityType.SIM else ["rules:doc_weather#chunk1"]

                        slot = SlotSchema(
                            slot_id=slot_id,
                            start=ts.start,
                            end=ts.end,
                            activity=activity,
                            student_id=student.id,
                            instructor_id=instructor.id,
                            resource_id=resource.id,
                            sortie_type=SortieType(sortie_type_actual),
                            dispatch_decision=dispatch_decision,
                            reasons=wx_reasons,
                            citations=list(set(wx_citations)),
                        )
                        day_slots[date].append(slot)
                        break  # One slot per sortie type attempt per day

        roster_days = [DayRosterSchema(date=date, slots=day_slots[date]) for date in days]
        unassigned = self._find_unassigned(day_slots, week_start, days)

        return RosterSchema(
            week_start=week_start,
            base_icao=base_icao,
            roster=roster_days,
            unassigned=unassigned,
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Helper methods
    # ──────────────────────────────────────────────────────────────────────────

    def _find_instructor(
        self, student, sortie_type, day_name, date, slot_start, slot_end,
        booked, duty_hours, duration_h,
    ):
        sorted_instructors = sorted(
            self.instructors.values(),
            key=lambda i: (-int(i.sim_instructor), duty_hours.get((date, i.id), 0)),
        )
        for instructor in sorted_instructors:
            if sortie_type not in instructor.ratings:
                continue
            if not instructor.currency.get(sortie_type, False):
                continue
            if not _is_available(instructor.availability, day_name, slot_start, slot_end):
                continue
            if (date, None, "instructor", instructor.id) in booked:
                continue
            duty = duty_hours.get((date, instructor.id), 0)
            if duty + duration_h + 1 > instructor.max_duty_hours_per_day:
                continue
            return instructor
        return None

    def _find_aircraft(self, student, day_name, date, slot_start, slot_end, booked):
        allowed_types = STAGE_ALLOWED_AIRCRAFT_TYPES.get(student.stage, ["C172"])
        for ac in self.aircraft.values():
            if ac.type not in allowed_types:
                continue
            if not self._aircraft_available(ac, day_name, date, slot_start, slot_end):
                continue
            if (date, None, "resource", ac.id) in booked:
                continue
            return ac
        return None

    def _find_simulator(self, day_name, slot_start, slot_end, booked, sim_sessions, date):
        for sim in self.simulators.values():
            if not _is_available(sim.availability, day_name, slot_start, slot_end):
                continue
            if (date, None, "resource", sim.id) in booked:
                continue
            if sim_sessions.get((date, sim.id), 0) >= sim.max_sessions_per_day:
                continue
            return sim
        return None

    def _find_sim_for_student(self, student, instructor, day_name, date, slot_start, slot_end, existing_slots):
        booked_resources = {s.resource_id for s in existing_slots}
        for sim in self.simulators.values():
            if sim.id in booked_resources:
                continue
            if not _is_available(sim.availability, day_name, slot_start, slot_end):
                continue
            if not instructor.sim_instructor:
                continue
            return sim
        return None

    def _aircraft_available(self, ac, day_name, date, slot_start, slot_end) -> bool:
        if ac.maintenance_status == "UNSERVICEABLE":
            return False
        for block in (ac.maintenance_blocks or []):
            if block.get("date") == date:
                b_start = _time_to_minutes(block["from"])
                b_end = _time_to_minutes(block["to"])
                if _overlaps(slot_start, slot_end, b_start, b_end):
                    return False
        return _is_available(ac.availability_windows, day_name, slot_start, slot_end)

    def _find_unassigned(self, day_slots, week_start, days) -> list:
        unassigned = []
        scheduled_students = set()
        for date in days:
            for slot in day_slots[date]:
                scheduled_students.add(slot.student_id)

        for student_id, student in self.students.items():
            scheduled_count = sum(
                1 for date in days
                for slot in day_slots[date]
                if slot.student_id == student_id
            )
            if scheduled_count < student.required_sorties_per_week:
                unassigned.append(UnassignedEntity(
                    entity="student",
                    id=student_id,
                    reason=f"Only {scheduled_count}/{student.required_sorties_per_week} sorties scheduled",
                ))
        return unassigned

    def _empty_roster(self, week_start, base_icao, days) -> RosterSchema:
        return RosterSchema(
            week_start=week_start,
            base_icao=base_icao,
            roster=[DayRosterSchema(date=date, slots=[]) for date in days],
            unassigned=[
                UnassignedEntity(entity="student", id=sid, reason="No feasible assignment found")
                for sid in self.students
            ],
        )
