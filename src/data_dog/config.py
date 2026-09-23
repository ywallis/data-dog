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
    min_request_interval: float = 1.5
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
    # ricardo's pagination is only stable for shallow queries: pages up to ~120 return the same
    # items on refetch, page 300 lost 4-16 of 60 per fetch. Queries above this many items are
    # split into price slices (range_filters.price.min/max) until each one fits.
    max_items_per_query: int = 6000
    # upper bound used for the open-ended top price slice
    price_ceiling: float = 100_000_000.0
    # A listing that is not past its end date is flagged "gone" only after this many consecutive
    # complete crawls without seeing it. Even shallow pagination misses ~0.8% of a big category
    # per pass, and one miss says little; two in a row is rare unless the listing really left.
    gone_after_misses: int = 2


settings = Settings()
