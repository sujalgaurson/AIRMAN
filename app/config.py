from pydantic_settings import BaseSettings
from typing import Optional
import os


class Settings(BaseSettings):
    # Database
    DATABASE_URL: str = "postgresql+asyncpg://skynet:skynet@localhost:5432/skynet"
    DATABASE_URL_SYNC: str = "postgresql://skynet:skynet@localhost:5432/skynet"

    # Redis
    REDIS_URL: str = "redis://localhost:6379/0"
    WEATHER_CACHE_TTL: int = 1800  # 30 minutes

    # Groq
    GROQ_API_KEY: str = os.getenv("GROQ_API_KEY")
    GROQ_MODEL: str = "llama-3.1-8b-instant"   # fast, free-tier friendly

    # Weather
    AVIATIONWEATHER_BASE_URL: str = "https://aviationweather.gov/api/data"
    WEATHER_TIMEOUT: float = 10.0
    WEATHER_RETRIES: int = 3

    # Base airfield
    BASE_ICAO: str = "VOBG"

    # Scheduling
    BUCKET_PATH: str = "./data/bucket"
    MAX_SORTIES_PER_STUDENT_PER_DAY: int = 2
    MAX_SIM_SESSIONS_PER_STUDENT_PER_DAY: int = 2
    MIN_REST_HOURS: int = 12
    AIRCRAFT_TURNAROUND_MINUTES: int = 30

    # Rate limiting
    RATE_LIMIT_PER_MINUTE: int = 60

    # ChromaDB
    CHROMA_PERSIST_DIR: str = "./data/chroma_db"

    # CI / eval thresholds
    MAX_CHURN_THRESHOLD: float = 0.30  # 30% churn triggers CI failure
    MIN_COVERAGE_THRESHOLD: float = 0.70  # 70% coverage required

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"


settings = Settings()
