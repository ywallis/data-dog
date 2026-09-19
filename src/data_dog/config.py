from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration. Every field can be overridden with a DATADOG_* env var."""

    model_config = SettingsConfigDict(env_prefix="DATADOG_", env_file=".env", extra="ignore")

    db_path: Path = Path("data-dog.db")
    base_url: str = "https://www.ricardo.ch"
    locale: str = "de"
    # TLS fingerprint to impersonate; plain curl/requests get a Cloudflare challenge.
    impersonate: str = "chrome"
    # Minimum seconds between two requests to ricardo.ch (measured: ~1 req/s is tolerated).
    min_request_interval: float = 1.0
    request_timeout: float = 30.0
    max_retries: int = 4
    # ricardo's search backend serves at most this many pages (60 items each) per query.
    backend_page_limit: int = 1000
    page_size: int = 60


settings = Settings()
