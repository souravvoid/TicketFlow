from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Environment-based settings. Prefix: TICKETFLOW_ (see .env.example)."""

    model_config = SettingsConfigDict(env_prefix="TICKETFLOW_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://ticketflow:ticketflow_dev@localhost:5433/ticketflow"
    redis_url: str = "redis://localhost:6380/0"
    hold_ttl_seconds: int = 480
    max_seats_per_user: int = 4
    webhook_secret: str = "change-me-local-dev-secret"
    seed_demo_data: bool = True
    log_level: str = "INFO"
    hold_sweeper_interval_seconds: int = 15
    waiting_room_capacity: int = 100
    currency: str = "INR"
    redis_socket_connect_timeout: int = 2
    redis_socket_timeout: int = 3


@lru_cache
def get_settings() -> Settings:
    return Settings()
