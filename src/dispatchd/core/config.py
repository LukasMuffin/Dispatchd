"""Application settings, loaded from environment variables prefixed with DISPATCHD_."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DISPATCHD_")

    database_url: str = "postgresql://dispatchd:dispatchd@localhost:5432/dispatchd"
    database_pool_max_size: int = 10
    event_payload_max_bytes: int = 256 * 1024
    log_level: str = "INFO"

    # Worker (ADR-005). Each in-flight delivery holds one pooled connection and one
    # transaction, so worker_concurrency is also the worker's pool size.
    worker_concurrency: int = 20
    worker_poll_interval_seconds: float = 1.0
    worker_shutdown_grace_seconds: float = 15.0
    # Postgres ends a worker session idle in a transaction this long, so a hung
    # worker's row is rolled back and claimable again. Must exceed the HTTP timeout.
    worker_idle_in_transaction_timeout_seconds: float = 60.0
    delivery_connect_timeout_seconds: float = 5.0
    delivery_timeout_seconds: float = 10.0


@lru_cache
def get_settings() -> Settings:
    return Settings()
