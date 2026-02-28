"""
Weather service — fetches METAR/TAF from aviationweather.gov.
Includes TTL caching (Redis + DB fallback), retries, and deterministic fallback.
"""
import json
import re
from datetime import datetime, timezone, timedelta
from typing import Optional

import httpx
import structlog
from tenacity import (
    retry, stop_after_attempt, wait_exponential,
    retry_if_exception_type, before_sleep_log,
)
import logging

from app.config import settings
from app.schemas import WeatherData

logger = structlog.get_logger(__name__)


class WeatherService:
    """
    Tool: get_weather(icao, start_time, end_time)
    Returns: WeatherData with ceiling, visibility, wind, confidence, fetched_at
    """

    def __init__(self, redis_client=None, db=None):
        self.redis = redis_client
        self.db = db
        self.base_url = settings.AVIATIONWEATHER_BASE_URL
        self._cache: dict = {}  # in-memory fallback cache

    async def get_weather(
        self,
        icao: str,
        start_time: str,  # YYYY-MM-DD HH:MM
        end_time: str,
    ) -> WeatherData:
        """Main tool interface. Returns weather or deterministic fallback."""
        date = start_time.split(" ")[0] if " " in start_time else start_time.split("T")[0]
        cache_key = f"weather:{icao}:{date}"

        # 1. Check Redis cache
        cached = await self._get_from_cache(cache_key)
        if cached:
            logger.info("weather.cache_hit", icao=icao, date=date)
            return WeatherData(**cached)

        # 2. Fetch from aviationweather.gov with retries
        try:
            raw_weather = await self._fetch_with_retry(icao, date)
            weather = self._parse_weather(raw_weather, icao, date)
            await self._set_cache(cache_key, weather.model_dump())
            return weather
        except Exception as e:
            logger.warning("weather.fetch_failed", icao=icao, error=str(e))
            return self._fallback_weather(icao, date)

    @retry(
        stop=stop_after_attempt(settings.WEATHER_RETRIES),
        wait=wait_exponential(multiplier=1, min=1, max=8),
        retry=retry_if_exception_type((httpx.HTTPError, httpx.TimeoutException)),
        before_sleep=before_sleep_log(logging.getLogger(__name__), logging.WARNING),
    )
    async def _fetch_with_retry(self, icao: str, date: str) -> dict:
        """Fetch METAR from aviationweather.gov with retries."""
        async with httpx.AsyncClient(timeout=settings.WEATHER_TIMEOUT) as client:
            # Use the METAR endpoint
            url = f"{self.base_url}/metar"
            params = {
                "ids": icao,
                "format": "json",
                "taf": "false",
            }
            response = await client.get(url, params=params)
            response.raise_for_status()
            data = response.json()

            if data:
                return data[0] if isinstance(data, list) else data
            raise ValueError(f"No METAR data returned for {icao}")

    def _parse_weather(self, raw: dict, icao: str, date: str) -> WeatherData:
        """Parse aviationweather.gov METAR JSON into WeatherData."""
        ceiling_ft = None
        visibility_km = None
        wind_knots = raw.get("wspd")
        wind_dir = raw.get("wdir")
        precipitation = "nil"
        thunderstorm = False
        lvp = False

        # Parse ceiling from sky conditions
        sky_conditions = raw.get("sky", [])
        if isinstance(sky_conditions, list):
            for layer in sky_conditions:
                cover = layer.get("cover", "")
                alt = layer.get("base")
                if cover in ("BKN", "OVC") and alt is not None:
                    if ceiling_ft is None or alt < ceiling_ft:
                        ceiling_ft = float(alt)
        elif sky_conditions in ("CLR", "SKC", "CAVOK", "NCD"):
            ceiling_ft = None  # unlimited

        # Parse visibility
        vis = raw.get("visib")
        if vis is not None:
            try:
                vis_val = float(str(vis).replace("+", ""))
                # aviationweather returns statute miles; convert to km
                visibility_km = vis_val * 1.60934
            except (ValueError, TypeError):
                pass

        # Parse weather phenomena
        wxstring = raw.get("wxstring", "") or ""
        raw_metar = raw.get("rawOb", "")

        if any(p in wxstring for p in ["TS", "+TS"]):
            thunderstorm = True
        if "VCTS" in (raw_metar or ""):
            thunderstorm = True

        if "+RA" in wxstring or "+SN" in wxstring:
            precipitation = "heavy"
        elif "RA" in wxstring or "SN" in wxstring or "DZ" in wxstring:
            precipitation = "light"
        elif "-RA" in wxstring or "-SN" in wxstring:
            precipitation = "light"

        # Check for LVP (visibility < 1500m = 1.5km)
        if visibility_km is not None and visibility_km < 1.5:
            lvp = True

        # Estimate crosswind (simplified — use full wind as proxy)
        crosswind = None
        if wind_knots is not None:
            crosswind = float(wind_knots) * 0.5  # rough estimate without runway heading

        return WeatherData(
            icao=icao,
            date=date,
            ceiling_ft=ceiling_ft,
            visibility_km=visibility_km,
            wind_knots=float(wind_knots) if wind_knots else None,
            wind_direction=int(wind_dir) if wind_dir else None,
            crosswind_component=crosswind,
            precipitation=precipitation,
            thunderstorm_vicinity=thunderstorm,
            lvp_active=lvp,
            raw_metar=raw_metar,
            fetched_at=datetime.now(timezone.utc).isoformat(),
            source="aviationweather.gov",
            confidence="HIGH",
        )

    def _fallback_weather(self, icao: str, date: str) -> WeatherData:
        """Deterministic fallback when weather is unavailable — marks NEEDS_REVIEW."""
        logger.warning("weather.using_fallback", icao=icao, date=date)
        return WeatherData(
            icao=icao,
            date=date,
            ceiling_ft=None,
            visibility_km=None,
            wind_knots=None,
            precipitation=None,
            thunderstorm_vicinity=False,
            lvp_active=False,
            raw_metar=None,
            fetched_at=datetime.now(timezone.utc).isoformat(),
            source="fallback",
            confidence="FALLBACK",
        )

    async def _get_from_cache(self, key: str) -> Optional[dict]:
        # Try Redis first
        if self.redis:
            try:
                val = await self.redis.get(key)
                if val:
                    return json.loads(val)
            except Exception:
                pass
        # Try in-memory
        entry = self._cache.get(key)
        if entry:
            if datetime.now(timezone.utc) < entry["expires"]:
                return entry["data"]
            del self._cache[key]
        return None

    async def _set_cache(self, key: str, data: dict):
        ttl = settings.WEATHER_CACHE_TTL
        # Redis
        if self.redis:
            try:
                await self.redis.setex(key, ttl, json.dumps(data))
            except Exception:
                pass
        # In-memory fallback
        self._cache[key] = {
            "data": data,
            "expires": datetime.now(timezone.utc) + timedelta(seconds=ttl),
        }


class WeatherMinimaChecker:
    """
    Evaluates GO/NO-GO for a given sortie based on weather and stage.
    Returns decision + reasons + citations.
    """

    STAGE_MINIMA = {
        "STAGE_1": {
            "ceiling_ft": 1500, "visibility_km": 5.0,
            "wind_knots": 15, "crosswind_knots": 10,
            "citation": "rules:doc_weather#chunk1",
        },
        "STAGE_2": {
            "ceiling_ft": 1200, "visibility_km": 5.0,
            "wind_knots": 20, "crosswind_knots": 12,
            "citation": "rules:doc_weather#chunk2",
        },
        "STAGE_3": {
            "ceiling_ft": 1000, "visibility_km": 5.0,
            "wind_knots": 25, "crosswind_knots": 15,
            "citation": "rules:doc_weather#chunk3",
        },
    }

    SOLO_MINIMA = {
        "ceiling_ft": 2000, "visibility_km": 8.0,
        "wind_knots": 15, "crosswind_knots": 8,
        "citation": "rules:doc_weather#chunk4",
    }

    def check(
        self,
        weather: WeatherData,
        student_stage: str,
        sortie_type: str,
        activity: str = "FLIGHT",
    ) -> tuple[str, list[str], list[str]]:
        """
        Returns: (decision, reasons, citations)
        decision: GO | NO_GO | NEEDS_REVIEW
        """
        if activity == "SIM":
            return "GO", ["SIM_NO_WEATHER_MINIMA"], ["rules:doc_weather#chunk6"]

        if weather.confidence == "FALLBACK":
            return "NEEDS_REVIEW", ["WX_DATA_UNAVAILABLE"], ["rules:doc_weather#chunk1"]

        reasons = []
        citations = []
        nogo = False

        # Thunderstorm check — absolute no-go
        if weather.thunderstorm_vicinity:
            reasons.append("WX_THUNDERSTORM_VICINITY")
            citations.append("rules:doc_weather#chunk7")
            nogo = True

        # LVP check
        if weather.lvp_active:
            reasons.append("WX_LVP_ACTIVE")
            citations.append("rules:doc_weather#chunk8")
            nogo = True

        # Precipitation check
        if weather.precipitation in ("moderate", "heavy"):
            reasons.append(f"WX_{'MOD' if weather.precipitation == 'moderate' else 'HEAVY'}_RAIN")
            citations.append("rules:doc_weather#chunk9")
            nogo = True

        # Solo minima
        if sortie_type == "SOLO":
            minima = self.SOLO_MINIMA
            solo_fail = False
            if weather.ceiling_ft is not None and weather.ceiling_ft < minima["ceiling_ft"]:
                reasons.append(f"WX_CEILING_BELOW_SOLO_MINIMA_{minima['ceiling_ft']}FT")
                citations.append(minima["citation"])
                solo_fail = True
            if weather.visibility_km is not None and weather.visibility_km < minima["visibility_km"]:
                reasons.append(f"WX_VIS_BELOW_SOLO_MINIMA_{minima['visibility_km']}KM")
                citations.append(minima["citation"])
                solo_fail = True
            if weather.wind_knots is not None and weather.wind_knots > minima["wind_knots"]:
                reasons.append(f"WX_WIND_ABOVE_SOLO_LIMIT_{minima['wind_knots']}KT")
                citations.append(minima["citation"])
                solo_fail = True
            if solo_fail:
                nogo = True

        # Stage minima
        stage_minima = self.STAGE_MINIMA.get(student_stage, self.STAGE_MINIMA["STAGE_1"])
        stage_fail = False

        if weather.ceiling_ft is not None and weather.ceiling_ft < stage_minima["ceiling_ft"]:
            reasons.append(f"WX_CEILING_BELOW_MINIMA_{stage_minima['ceiling_ft']}FT")
            citations.append(stage_minima["citation"])
            stage_fail = True

        if weather.visibility_km is not None and weather.visibility_km < stage_minima["visibility_km"]:
            reasons.append(f"WX_VIS_BELOW_MINIMA_{stage_minima['visibility_km']}KM")
            citations.append(stage_minima["citation"])
            stage_fail = True

        if weather.wind_knots is not None and weather.wind_knots > stage_minima["wind_knots"]:
            reasons.append(f"WX_WIND_ABOVE_LIMIT_{stage_minima['wind_knots']}KT")
            citations.append(stage_minima["citation"])
            stage_fail = True

        if stage_fail:
            nogo = True

        if not nogo:
            if not reasons:
                reasons.append("WX_ALL_PARAMETERS_OK")
                citations.append(stage_minima["citation"])
            return "GO", reasons, list(set(citations))

        return "NO_GO", reasons, list(set(citations))
