from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration. Every field can be overridden with a DATADOG_* env var."""

    model_config = SettingsConfigDict(env_prefix="DATADOG_", env_file=".env", extra="ignore")

    # SQLAlchemy URL, e.g. postgresql+psycopg://user:password@host:5432/db. When unset, the
    # SQLite file at db_path is used.
    database_url: str | None = None
    db_path: Path = Path("data-dog.db")
    # On Postgres, create the pg_trgm extension and a trigram index on the listing titles at
    # startup, so GET /listings?q= does not read every title. false leaves the database as it is.
    title_search_index: bool = True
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
    # ... and shrinks by the same factor again (never below min_request_interval) after this many
    # consecutive clean responses, so one 429 does not slow a long-running watch loop forever
    recover_after: int = 200
    # Retry-After above this many seconds is not waited for inside a request: the run fails
    # (resumable) so the caller can back off as a whole. ricardo answered with 503 + 1800s and
    # 429 + 550s after a burst; six retries of 60s against that only make it worse.
    max_retry_after: float = 120.0
    # A category page that arrives with HTTP 200 but without the search data in it is fetched
    # again this many times, waiting parse_retry_wait seconds longer each time. On the live
    # database this was the usual reason a full crawl failed ("srp-data query not found"), a few
    # times a month at a random page; a layout change fails the same way after the retries.
    parse_retries: int = 2
    parse_retry_wait: float = 5.0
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
    # The watch loop continues a full crawl that failed (a rate limit, a network error, a stop)
    # instead of starting it again, as long as that run started at most this many seconds ago.
    # After that what it stored is too old to count as seen by this crawl. 0 = always start again.
    watch_resume_max_age: float = 6 * 3600
    # Incremental refresh: re-fetch listings that ended, or end, within this many seconds of the
    # refresh. Bids land in the last hours of an auction; older listings do not move.
    refresh_horizon: float = 2 * 3600
    # A refresh never pages deeper than this per pass (ricardo's pagination is stable that far).
    refresh_max_pages: int = 120
    # Closing pass: re-fetch listings of any offer type priced at or above this many CHF that end
    # within closing_horizon seconds, so the outcome (sold / unsold, final price) is derived from
    # an observation at most a few minutes old. Below the floor the last refresh observation is
    # all there is. Article pages are not fetched per listing (they need a browser-backed
    # clearance solve, see ricardo/clearance.py), so this is the only way to get near-final
    # prices at scale; the pass costs about one request per category per run.
    outcome_price_floor: float = 500.0
    # Price sweep: the watch loop re-fetches every listing at or above its category's price floor
    # when no full crawl or sweep of the category started within this many seconds. A refresh
    # sees a listing in its first hours and its last two only, so a price that a seller lowers in
    # between is otherwise stored by the next full crawl, up to a day later. A sweep costs one
    # request per 60 listings above the floor (about 270 for 16'000 watches). 0 = no sweeps.
    price_sweep_every: float = 6 * 3600
    closing_horizon: float = 15 * 60
    # Article pages need a Cloudflare Turnstile solve in a real Chrome (see ricardo/clearance.py);
    # give up when neither a cf_clearance cookie nor the rendered article shows up within this
    # many seconds. A browser that hangs is given up 45 seconds after that at the latest.
    clearance_timeout: float = 60.0
    # An enrich that hits a Cloudflare challenge or rate limit retries instead of failing at once:
    # enrich_retries extra attempts, waiting enrich_backoff seconds after the first, doubling each
    # time up to enrich_backoff_max (a server Retry-After longer than the wait is honoured). The
    # scrape lock is held only around an attempt, so a wait does not block a crawl.
    enrich_retries: int = 3
    enrich_backoff: float = 60.0
    enrich_backoff_max: float = 900.0
    # The server sweeps for enrichment rows a restart left queued (recovering an interrupted
    # retry) this often, in seconds.
    enrich_poll: float = 30.0
    # Verification. A listing with a buy-now option that vanishes before its end date was either
    # bought or withdrawn, and an auction that does was withdrawn or sold early to a bidder; the
    # search results cannot tell which. A full crawl therefore queues an article-page fetch
    # (reason "verify") for each such listing priced at or above verify_price_floor CHF; the page
    # says CLOSED with units sold and the last bid, or DELETED. The API process
    # starts at most one verification per verify_interval seconds, never while a manual
    # enrichment waits, newest closure first. One that has not run verify_max_age seconds after
    # the listing vanished is given up (failed), so the queue cannot grow without end.
    # verify=false stops queueing new verifications.
    verify: bool = True
    verify_price_floor: float = 1000.0
    verify_interval: float = 1800.0
    verify_max_age: float = 7 * 86400
    # The API records every request it serves (api_requests) for the dashboard; rows older than
    # this many days are deleted. 0 turns the request log off.
    request_log_days: int = 30
    # A running scrape run without a stored page for this many seconds is shown as stale: its
    # process most likely died. Retries inside one request can wait up to max_retries x
    # max_retry_after, so this stays well above that.
    stale_run_after: float = 20 * 60


settings = Settings()
