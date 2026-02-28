"""
Unit tests for weather minima checker and scheduling constraints.
"""
import pytest
from app.weather.service import WeatherMinimaChecker
from app.schemas import WeatherData


@pytest.fixture
def checker():
    return WeatherMinimaChecker()


def make_wx(**kwargs) -> WeatherData:
    defaults = {
        "icao": "VOBG",
        "date": "2026-02-26",
        "ceiling_ft": 3000,
        "visibility_km": 10.0,
        "wind_knots": 10.0,
        "crosswind_component": 5.0,
        "precipitation": "nil",
        "thunderstorm_vicinity": False,
        "lvp_active": False,
        "confidence": "HIGH",
        "fetched_at": "2026-02-26T07:00:00Z",
    }
    defaults.update(kwargs)
    return WeatherData(**defaults)


# ── Weather Minima Tests ──────────────────────────────────────────────────────

class TestWeatherMinimaChecker:

    def test_clear_day_stage1_go(self, checker):
        wx = make_wx(ceiling_ft=3000, visibility_km=10, wind_knots=10)
        decision, reasons, citations = checker.check(wx, "STAGE_1", "CIRCUITS", "FLIGHT")
        assert decision == "GO"
        assert len(citations) >= 1

    def test_low_ceiling_stage1_nogo(self, checker):
        wx = make_wx(ceiling_ft=1000)  # Stage 1 needs 1500ft
        decision, reasons, citations = checker.check(wx, "STAGE_1", "CIRCUITS", "FLIGHT")
        assert decision == "NO_GO"
        assert any("CEILING" in r for r in reasons)
        assert len(citations) >= 1

    def test_low_ceiling_stage2_ok(self, checker):
        wx = make_wx(ceiling_ft=1300)  # Stage 2 needs 1200ft
        decision, reasons, citations = checker.check(wx, "STAGE_2", "CIRCUITS", "FLIGHT")
        assert decision == "GO"

    def test_thunderstorm_always_nogo(self, checker):
        wx = make_wx(thunderstorm_vicinity=True)
        for stage in ["STAGE_1", "STAGE_2", "STAGE_3"]:
            decision, reasons, citations = checker.check(wx, stage, "CIRCUITS", "FLIGHT")
            assert decision == "NO_GO"
            assert "WX_THUNDERSTORM_VICINITY" in reasons

    def test_lvp_always_nogo(self, checker):
        wx = make_wx(lvp_active=True, visibility_km=1.0)
        decision, reasons, citations = checker.check(wx, "STAGE_2", "NAV", "FLIGHT")
        assert decision == "NO_GO"
        assert "WX_LVP_ACTIVE" in reasons

    def test_solo_higher_ceiling_required(self, checker):
        wx = make_wx(ceiling_ft=1800, visibility_km=9, wind_knots=12)
        # Stage 2 flight ceiling ok (1200ft), but solo needs 2000ft
        decision, reasons, citations = checker.check(wx, "STAGE_2", "SOLO", "FLIGHT")
        assert decision == "NO_GO"
        assert any("SOLO" in r for r in reasons)

    def test_solo_ok_when_all_minima_met(self, checker):
        wx = make_wx(ceiling_ft=2500, visibility_km=9, wind_knots=12)
        decision, reasons, citations = checker.check(wx, "STAGE_2", "SOLO", "FLIGHT")
        assert decision == "GO"

    def test_sim_always_go(self, checker):
        wx = make_wx(ceiling_ft=0, visibility_km=0, thunderstorm_vicinity=True)
        decision, reasons, citations = checker.check(wx, "STAGE_1", "SIM_PROCEDURES", "SIM")
        assert decision == "GO"
        assert "SIM_NO_WEATHER_MINIMA" in reasons

    def test_fallback_weather_needs_review(self, checker):
        wx = make_wx(confidence="FALLBACK", ceiling_ft=None, visibility_km=None)
        decision, reasons, citations = checker.check(wx, "STAGE_1", "CIRCUITS", "FLIGHT")
        assert decision == "NEEDS_REVIEW"
        assert "WX_DATA_UNAVAILABLE" in reasons

    def test_heavy_rain_nogo(self, checker):
        wx = make_wx(precipitation="heavy")
        decision, reasons, citations = checker.check(wx, "STAGE_2", "NAV", "FLIGHT")
        assert decision == "NO_GO"

    def test_stage3_ceiling_at_minima_go(self, checker):
        wx = make_wx(ceiling_ft=1000, visibility_km=6, wind_knots=20)
        decision, reasons, citations = checker.check(wx, "STAGE_3", "NAV", "FLIGHT")
        assert decision == "GO"

    def test_stage3_ceiling_below_minima_nogo(self, checker):
        wx = make_wx(ceiling_ft=900)
        decision, reasons, citations = checker.check(wx, "STAGE_3", "NAV", "FLIGHT")
        assert decision == "NO_GO"

    def test_stage1_wind_above_limit_nogo(self, checker):
        wx = make_wx(wind_knots=16)  # Stage 1 limit is 15kt
        decision, reasons, citations = checker.check(wx, "STAGE_1", "CIRCUITS", "FLIGHT")
        assert decision == "NO_GO"

    def test_citations_always_present(self, checker):
        """Every decision must include at least one citation."""
        test_cases = [
            (make_wx(), "STAGE_1", "CIRCUITS", "FLIGHT"),
            (make_wx(ceiling_ft=500), "STAGE_2", "NAV", "FLIGHT"),
            (make_wx(thunderstorm_vicinity=True), "STAGE_3", "CHK_PREP", "FLIGHT"),
            (make_wx(confidence="FALLBACK", ceiling_ft=None, visibility_km=None), "STAGE_1", "CIRCUITS", "FLIGHT"),
        ]
        for wx, stage, sortie, activity in test_cases:
            decision, reasons, citations = checker.check(wx, stage, sortie, activity)
            assert len(citations) >= 1, f"No citations for {stage}/{sortie}: {decision}"

    def test_visibility_exactly_at_stage2_minima(self, checker):
        wx = make_wx(ceiling_ft=1500, visibility_km=5.0, wind_knots=15)
        decision, _, _ = checker.check(wx, "STAGE_2", "CIRCUITS", "FLIGHT")
        assert decision == "GO"

    def test_visibility_just_below_stage2_minima(self, checker):
        wx = make_wx(ceiling_ft=1500, visibility_km=4.9, wind_knots=15)
        decision, reasons, _ = checker.check(wx, "STAGE_2", "CIRCUITS", "FLIGHT")
        assert decision == "NO_GO"


# ── Ingestion Tests ───────────────────────────────────────────────────────────

class TestIngestionService:

    def test_hash_is_deterministic(self):
        from app.ingestion.service import _hash_record
        record = {"id": "S001", "name": "Test", "stage": "STAGE_1"}
        assert _hash_record(record) == _hash_record(record)

    def test_hash_changes_with_data(self):
        from app.ingestion.service import _hash_record
        r1 = {"id": "S001", "name": "Test"}
        r2 = {"id": "S001", "name": "Updated"}
        assert _hash_record(r1) != _hash_record(r2)

    def test_validate_student_missing_field(self):
        from app.ingestion.service import IngestionService
        svc = IngestionService(None)
        with pytest.raises(ValueError, match="missing field"):
            svc._validate_student({"id": "S001"})  # missing name, stage, etc.

    def test_chunk_rules_doc(self):
        from app.ingestion.service import IngestionService
        svc = IngestionService(None)
        content = """
### chunk1 — Rule One
This is rule one content.

### chunk2 — Rule Two
This is rule two content.
"""
        chunks = svc._chunk_rules_doc(content, "doc_test")
        assert len(chunks) >= 2
        assert all("id" in c and "text" in c for c in chunks)
        assert all(c["id"].startswith("doc_test#") for c in chunks)
