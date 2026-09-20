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
    max_retries: int = 6
    # ricardo rate-limits per session (cookies), not per IP: after ~150 requests at 1 req/s a
    # session gets HTTP 429 while a fresh one is served immediately. Start a new session every N
    # requests, and whenever a 429 shows up.
    session_rotate_every: int = 100
    # after each 429 the request interval grows by this factor, up to the max
    backoff_growth: float = 1.5
    max_request_interval: float = 8.0
    # ricardo's search backend serves at most this many pages (60 items each) per query.
    backend_page_limit: int = 1000
    page_size: int = 60
    # Result order used for crawls. "newest" (start date descending) is stable while a crawl
    # runs: listings arriving meanwhile push others to later pages, which only causes harmless
    # duplicates, whereas in the default order ~2% of listings slipped between pages and were
    # missed. Other known values: close_to_end, most_bids.
    crawl_sort: str = "newest"


settings = Settings()
