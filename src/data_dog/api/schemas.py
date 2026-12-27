"""Pydantic response and request models for the query API."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints


class CategoryOut(BaseModel):
    id: int
    name: str | None
    slug: str
    parent_id: int | None
    item_count: int | None
    last_scraped_at: datetime | None
    # closing pass floor in CHF; the global default when the category has none of its own
    outcome_price_floor: float
    # false when outcome_price_floor is the global default (DATADOG_OUTCOME_PRICE_FLOOR)
    own_floor: bool
    url: str


class ListingOut(BaseModel):
    id: str
    title: str
    category_id: int
    url: str
    current_price: float | None
    bid_price: float | None
    buy_now_price: float | None
    bids_count: int
    has_auction: bool
    has_buy_now: bool
    condition: str | None
    seller_id: str | None
    start_date: datetime | None
    end_date: datetime | None
    first_seen_at: datetime
    last_seen_at: datetime
    status: str
    # consecutive complete crawls that did not see this listing (0 = seen in the latest one)
    missed_runs: int
    # set once the listing is ended or gone, derived from the last observation before it closed:
    # sold (final_price = last bid seen, or the buy-now price), unsold, withdrawn, banned. Listings
    # observed in a closing pass (priced >= DATADOG_OUTCOME_PRICE_FLOOR) were seen minutes before
    # the end; cheaper ones may miss late bids.
    outcome: Literal["sold", "unsold", "withdrawn", "banned"] | None
    final_price: float | None
    outcome_at: datetime | None
    # inferred: derived from the last search observation (a vanished buy-now listing may have been
    # withdrawn rather than bought); verified: read from the article page, and outcome_at is then
    # the moment the offer closed
    outcome_source: Literal["inferred", "verified"] | None


class ListingDetailOut(ListingOut):
    # article-page enrichment (see POST /enrich/{id}); null until an enrichment has fetched them
    description_html: str | None
    images: list[dict] | None
    attributes: list[dict] | None
    # offer state from the latest article-page fetch: PUBLISHED, CLOSED, DELETED or BANISHED, and the
    # units offered and still for sale (initial - remaining were sold)
    article_status: str | None
    initial_quantity: int | None
    remaining_quantity: int | None
    # lifecycle so a caller can tell queued from done from failed without reading logs
    enrich_state: Literal["queued", "done", "failed"] | None
    # manual (requested by someone) or verify (queued by a crawl to learn whether it sold)
    enrich_reason: Literal["manual", "verify"] | None
    enriched_at: datetime | None
    enrich_error: str | None
    enrich_retry_at: datetime | None


class DetailIn(BaseModel):
    author: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = Field(
        description="who adds the details, e.g. an agent name or a user handle; surrounding whitespace is removed")
    data: dict = Field(
        description="free-form JSON object; checked against the category's detail schema when one applies")


class DetailOut(BaseModel):
    id: int
    listing_id: str
    author: str
    data: dict
    # category whose detail_schema checked data when it was written; null when none applied
    schema_category_id: int | None
    created_at: datetime


class DetailSchemaOut(BaseModel):
    """The detail schema that applies to a category: its own, or the closest ancestor's."""

    category_id: int
    # category that defines the schema; null when neither it nor an ancestor has one
    defined_by: int | None
    # true accepts any object and false none, as in JSON Schema
    detail_schema: dict | bool | None


class ListingsPage(BaseModel):
    total: int
    limit: int
    offset: int
    # which column min_price / max_price / price sorting applied to:
    # bid_price for type=auction, buy_now_price for type=buy_now, current_price otherwise
    price_basis: Literal["bid_price", "buy_now_price", "current_price"]
    items: list[ListingOut]


class ObservationOut(BaseModel):
    observed_at: datetime
    bid_price: float | None
    buy_now_price: float | None
    bids_count: int


class PriceStats(BaseModel):
    count: int
    min: float | None
    max: float | None
    mean: float | None
    median: float | None


class CategoryStats(BaseModel):
    """``auction`` covers every listing with an auction (bid prices), ``buy_now`` every listing
    with a buy-now option (buy-now prices); a hybrid listing is counted in both. ``all`` counts
    each listing once at its ``current_price`` (bid if auction, else fixed price)."""

    category_id: int
    include_subcategories: bool
    status: str
    all: PriceStats
    auction: PriceStats
    buy_now: PriceStats
    hybrid_count: int


class RunOut(BaseModel):
    id: int
    slug: str
    category_id: int | None
    status: str
    kind: str  # full | refresh | closing | sweep
    started_at: datetime
    finished_at: datetime | None
    # last stored page; None until the first one
    updated_at: datetime | None
    # running, but no page stored for DATADOG_STALE_RUN_AFTER seconds: the process most likely died
    stale: bool
    pages_fetched: int
    items_seen: int
    items_new: int
    items_changed: int
    items_closed: int
    reported_total: int | None
    error: str | None


class JobOut(BaseModel):
    """A crawl queued through ``POST /scrape`` in this API process. Crawls started elsewhere
    (``data-dog watch``) only show up in ``/runs``."""

    id: int
    slug: str
    mode: str
    state: Literal["queued", "running", "done", "failed"]
    queued_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    error: str | None


class EnrichmentOut(BaseModel):
    """One listing an article-page enrichment was requested for, from ``POST /enrich`` or the
    ``data-dog enrich`` command."""

    id: str
    title: str
    url: str
    state: Literal["queued", "done", "failed"]
    # manual (POST /enrich, data-dog enrich) or verify (queued by a crawl when a listing with a
    # buy-now option vanished early, to learn whether it sold)
    reason: Literal["manual", "verify"] | None
    # the listing's outcome and where it comes from, so a verification's result shows here
    outcome: Literal["sold", "unsold", "withdrawn", "banned"] | None
    outcome_source: Literal["inferred", "verified"] | None
    # last change of state or error
    updated_at: datetime | None
    enriched_at: datetime | None
    # while queued: why the last attempt was retried; when failed: why it gave up
    error: str | None
    # while queued: when the next attempt is due after a rate limit or challenge
    retry_at: datetime | None
    # a thread of this API process works on it now: running, waiting for the scrape lock or
    # sleeping until retry_at. A queued row that is not active waits for the resume sweep, or
    # belongs to another process.
    active: bool


class EnrichmentsPage(BaseModel):
    # rows per state over all listings, whatever the state filter
    counts: dict[str, int]
    items: list[EnrichmentOut]


class WatchIn(BaseModel):
    """Same options as ``data-dog watch``."""

    slugs: list[str] = Field(min_length=1, description="category slugs, e.g. uhren-81990")
    every: int = Field(3600, gt=0, description="seconds between refresh passes")
    full_every: int = Field(
        86400, ge=0, description="seconds between full crawls (0 = always full); ignored with full_at")
    closing_every: int = Field(600, ge=0, description="seconds between closing passes (0 = none)")
    full_at: str | None = Field(None, description="HH:MM Zurich time for the daily full crawl")


class WatchSlugOut(BaseModel):
    slug: str
    action: str  # full | refresh | sweep | closing
    started_at: datetime
    finished_at: datetime
    run_id: int | None
    error: str | None


class WatchLogLine(BaseModel):
    at: datetime
    message: str


class WatchOut(BaseModel):
    """The watch loop this API process runs. ``data-dog watch`` in another process does not show
    here, only its runs in ``/runs``."""

    # last saved config; null until a watch was started once
    config: WatchIn | None
    # resumes when the API restarts
    enabled: bool
    # the loop thread is alive (it may still be finishing a pass after a stop)
    running: bool
    # idle | waiting for lock | full | refresh | sweep | closing | sleeping | stopping | stopped
    activity: str
    current_slug: str | None
    started_at: datetime | None
    sleeping_until: datetime | None
    # the last Retry-After ricardo sent made the loop sleep until then
    rate_limited_until: datetime | None
    slugs: list[WatchSlugOut]
    # newest first
    log: list[WatchLogLine]


class RequestOut(BaseModel):
    at: datetime
    method: str
    route: str
    path: str
    query: str | None
    status_code: int
    duration_ms: float
    client: str | None
    user_agent: str | None


class RequestBucket(BaseModel):
    start: datetime
    ok: int  # status < 400
    client_error: int  # 4xx
    server_error: int  # 5xx


class RouteStats(BaseModel):
    method: str
    route: str
    count: int
    client_errors: int
    server_errors: int
    p50_ms: float
    p95_ms: float
    last_at: datetime


class ClientStats(BaseModel):
    client: str | None
    user_agent: str | None
    count: int
    last_at: datetime


class RequestStats(BaseModel):
    hours: float
    since: datetime
    total: int
    client_errors: int
    server_errors: int
    p50_ms: float | None
    p95_ms: float | None
    bucket_seconds: int
    buckets: list[RequestBucket]
    routes: list[RouteStats]
    clients: list[ClientStats]
