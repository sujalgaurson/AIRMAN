"""
Eval smoke tests — run without DB, testing weather decision logic directly.
These must pass with 100% accuracy for CI to succeed.
"""
import pytest
from app.weather.service import WeatherMinimaChecker
from app.schemas import WeatherData
from app.eval.harness import LEVEL_1_SCENARIOS


def make_wx_from_params(params: dict, date="2026-02-26") -> WeatherData:
    return WeatherData(
        icao="VOBG",
        date=date,
        ceiling_ft=params.get("ceiling_ft"),
        visibility_km=params.get("visibility_km"),
        wind_knots=params.get("wind_knots"),
        crosswind_component=params.get("crosswind_component"),
        precipitation=params.get("precipitation", "nil"),
        thunderstorm_vicinity=params.get("thunderstorm_vicinity", False),
        lvp_active=params.get("lvp_active", False),
        confidence=params.get("confidence", "HIGH"),
        fetched_at="2026-02-26T07:00:00Z",
    )


@pytest.mark.parametrize("scenario", LEVEL_1_SCENARIOS, ids=[s[0] for s in LEVEL_1_SCENARIOS])
def test_smoke_weather_decisions(scenario):
    """
    Smoke test: all 25 level-1 scenarios must produce correct GO/NO-GO/NEEDS_REVIEW.
    CI quality gate: failure here blocks the build.
    """
    sid, desc, wx_params, stage, sortie_type, expected, expect_sim = scenario

    checker = WeatherMinimaChecker()
    wx = make_wx_from_params(wx_params)

    activity = "SIM" if sortie_type == "SIM_PROCEDURES" else "FLIGHT"
    decision, reasons, citations = checker.check(wx, stage, sortie_type, activity)

    assert decision == expected, (
        f"Scenario {sid} ({desc}): expected {expected}, got {decision}. "
        f"Reasons: {reasons}"
    )

    # Citation coverage gate: every decision must cite at least 1 rule
    assert len(citations) >= 1, (
        f"Scenario {sid} ({desc}): missing citations for decision {decision}"
    )


def test_hard_constraint_zero_violations():
    """
    Verify constraint checker detects double-booking.
    CI blocks if this fails.
    """
    from app.agent.reallocation import ReallocationAgent

    roster = {
        "roster": [
            {
                "date": "2026-02-24",
                "slots": [
                    {
                        "slot_id": "D1-S1",
                        "start": "07:30",
                        "end": "09:30",
                        "student_id": "S001",
                        "instructor_id": "I001",
                        "resource_id": "AC01",
                        "activity": "FLIGHT",
                        "sortie_type": "CIRCUITS",
                        "dispatch_decision": "GO",
                        "reasons": [],
                        "citations": [],
                    },
                    {
                        "slot_id": "D1-S2",
                        "start": "07:30",  # SAME TIME — double booking!
                        "end": "09:30",
                        "student_id": "S001",  # SAME STUDENT
                        "instructor_id": "I002",
                        "resource_id": "AC02",
                        "activity": "FLIGHT",
                        "sortie_type": "CIRCUITS",
                        "dispatch_decision": "GO",
                        "reasons": [],
                        "citations": [],
                    },
                ],
            }
        ]
    }

    agent = ReallocationAgent(None, None, None, None)
    violations = agent._check_hard_constraints(roster)
    assert len(violations) > 0, "Should have detected double-booking violation"


def test_ci_quality_gate():
    """
    Quality gate: runs all 25 scenarios and asserts 0 violations.
    This is what the CI pipeline checks.
    """
    checker = WeatherMinimaChecker()
    failures = []

    for scenario in LEVEL_1_SCENARIOS:
        sid, desc, wx_params, stage, sortie_type, expected, expect_sim = scenario
        wx = make_wx_from_params(wx_params)
        activity = "SIM" if sortie_type == "SIM_PROCEDURES" else "FLIGHT"
        decision, reasons, citations = checker.check(wx, stage, sortie_type, activity)

        if decision != expected:
            failures.append(f"{sid}: expected {expected}, got {decision}")
        if len(citations) == 0:
            failures.append(f"{sid}: missing citations")

    assert not failures, f"Quality gate failures:\n" + "\n".join(failures)
