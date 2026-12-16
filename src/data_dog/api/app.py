"""Query API for agents. Read-only except for triggering scrapes, controlling the watch loop and
adding details to listings.

Run with ``data-dog serve``; interactive docs at ``/docs``, the schema at ``/openapi.json`` and a
control plane for people at ``/dashboard`` (the watch loop, running and queued crawls, a trigger
form, and the request log of this API).
"""

from __future__ import annotations

import itertools
import logging
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Literal

from fastapi import BackgroundTasks, Body, FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import BaseModel, Field, StringConstraints
from referencing import Registry
from referencing.exceptions import Unresolvable
from referencing.jsonschema import DRAFT202012
from sqlalchemy import delete, func, or_, select, update
from starlette.concurrency import run_in_threadpool

from ..config import settings
from ..db import (
    ApiRequest,
    Category,
    Listing,
    ListingDetail,
    PriceObservation,
    ScrapeRun,
    WatchConfigRow,
    get_session,
    init_db,
)
from ..scraper import Crawler, utcnow
from ..scraper.crawler import reapply_stored_offer_states
from ..scraper.watch import WatchConfig, Watcher

log = logging.getLogger(__name__)

# ---------------------------------------------------------------- response models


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
    # sold (final_price = last bid seen, or the buy-now price), unsold, withdrawn. Listings
    # observed in a closing pass (priced >= DATADOG_OUTCOME_PRICE_FLOOR) were seen minutes before
    # the end; cheaper ones may miss late bids.
    outcome: Literal["sold", "unsold", "withdrawn"] | None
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
    # offer state from the latest article-page fetch: PUBLISHED, CLOSED or DELETED, and the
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
    data: dict = Field(description="free-form JSON object; checked against the category's detail schema when one applies")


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
    kind: str  # full | refresh | closing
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
    outcome: Literal["sold", "unsold", "withdrawn"] | None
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
    full_every: int = Field(86400, ge=0, description="seconds between full crawls (0 = always full); ignored with full_at")
    closing_every: int = Field(600, ge=0, description="seconds between closing passes (0 = none)")
    full_at: str | None = Field(None, description="HH:MM Zurich time for the daily full crawl")


class WatchSlugOut(BaseModel):
    slug: str
    action: str  # full | refresh | closing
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
    # idle | waiting for lock | full | refresh | closing | sleeping | stopping | stopped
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


# ---------------------------------------------------------------- helpers


def _listing_out(row: Listing) -> ListingOut:
    return ListingOut(
        id=row.id, title=row.title, category_id=row.category_id, url=row.url,
        current_price=row.current_price, bid_price=row.bid_price, buy_now_price=row.buy_now_price,
        bids_count=row.bids_count, has_auction=row.has_auction, has_buy_now=row.has_buy_now,
        condition=row.condition, seller_id=row.seller_id, start_date=row.start_date, end_date=row.end_date,
        first_seen_at=row.first_seen_at, last_seen_at=row.last_seen_at, status=row.status,
        missed_runs=row.missed_runs or 0, outcome=row.outcome, final_price=row.final_price, outcome_at=row.outcome_at,
        outcome_source=row.outcome_source,
    )


def _listing_detail_out(row: Listing) -> ListingDetailOut:
    return ListingDetailOut(
        **_listing_out(row).model_dump(),
        description_html=row.description_html, images=row.images, attributes=row.attributes,
        article_status=row.article_status, initial_quantity=row.initial_quantity,
        remaining_quantity=row.remaining_quantity, enrich_reason=row.enrich_reason,
        enrich_state=row.enrich_state, enriched_at=row.enriched_at, enrich_error=row.enrich_error,
        enrich_retry_at=row.enrich_retry_at,
    )


def _category_out(c: Category) -> CategoryOut:
    return CategoryOut(id=c.id, name=c.name, slug=c.slug, parent_id=c.parent_id, item_count=c.item_count,
                       last_scraped_at=c.last_scraped_at, url=f"https://www.ricardo.ch/de/c/{c.slug}/",
                       outcome_price_floor=settings.outcome_price_floor if c.outcome_price_floor is None else c.outcome_price_floor,
                       own_floor=c.outcome_price_floor is not None)


def _subtree_ids(session, root_id: int) -> set[int]:
    ids = {root_id}
    frontier = [root_id]
    while frontier:
        rows = session.scalars(select(Category.id).where(Category.parent_id.in_(frontier))).all()
        frontier = [r for r in rows if r not in ids]
        ids.update(frontier)
    return ids


def _schema_from(session, category_id: int | None) -> tuple[int | None, dict | None]:
    """The closest category, from ``category_id`` up to its root, that has a detail schema."""
    seen = set()
    while category_id is not None and category_id not in seen:
        seen.add(category_id)
        c = session.get(Category, category_id)
        if c is None:
            break
        if c.detail_schema is not None:
            return c.id, c.detail_schema
        category_id = c.parent_id
    return None, None


def _validator(schema: dict | bool) -> Draft202012Validator:
    """Checks ``format`` too. The empty registry keeps every $ref inside the schema: without it,
    jsonschema fetches an http(s) $ref from this server on every check."""
    return Draft202012Validator(schema, registry=Registry(), format_checker=Draft202012Validator.FORMAT_CHECKER)


def _error(path, message: str) -> dict:
    return {"path": "/".join(map(str, path)), "message": message}


# keywords whose values are data, not subschemas, so a "$ref" key in them is not a reference
_DATA_KEYWORDS = {"const", "enum", "default", "examples"}


def _schema_errors(schema: dict | bool) -> list[dict]:
    """What makes a detail schema unusable: a broken structure, or a $ref that does not resolve
    inside the schema. Empty when it is fine."""
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as e:
        return [_error(e.path, e.message)]
    if isinstance(schema, bool):
        return []
    resolver = Registry().resolver_with_root(DRAFT202012.create_resource(schema))
    errors = []

    def walk(node, path):
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str):
                try:
                    resolver.lookup(ref)
                except Unresolvable:
                    errors.append(_error(path, f"$ref {ref!r} does not resolve inside the schema"))
            for k, v in node.items():
                if k not in _DATA_KEYWORDS:
                    walk(v, [*path, k])
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, [*path, i])

    walk(schema, [])
    return errors


def _listing_schema(session, row: Listing) -> tuple[int | None, dict | None]:
    """Search tree first, because it matches what is watched and does not depend on how a seller
    filed the listing; the filed category's tree when the search tree has no schema."""
    found = _schema_from(session, row.source_category_id)
    return found if found[0] is not None else _schema_from(session, row.category_id)


def _detail_out(d: ListingDetail) -> DetailOut:
    return DetailOut(id=d.id, listing_id=d.listing_id, author=d.author, data=d.data,
                     schema_category_id=d.schema_category_id, created_at=d.created_at)


def _run_out(r: ScrapeRun, now: datetime) -> RunOut:
    last_sign = r.updated_at or r.started_at
    stale = r.status == "running" and last_sign < now - timedelta(seconds=settings.stale_run_after)
    return RunOut.model_validate({**{k: getattr(r, k) for k in RunOut.model_fields if k != "stale"}, "stale": stale})


def _percentile(sorted_values: list[float], q: float) -> float:
    """Nearest-rank percentile of an already sorted, non-empty list."""
    return sorted_values[min(len(sorted_values) - 1, int(q * len(sorted_values)))]


def _stats(prices: list[float]) -> PriceStats:
    if not prices:
        return PriceStats(count=0, min=None, max=None, mean=None, median=None)
    s = sorted(prices)
    n = len(s)
    median = s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2
    return PriceStats(count=n, min=s[0], max=s[-1], mean=sum(s) / n, median=median)


_scrape_lock = threading.Lock()  # one ricardo job (crawl or enrich) at a time; be polite
_active_enrich: set[str] = set()  # listings this process is enriching, so a sweep does not double them
_active_lock = threading.Lock()
_jobs: deque[JobOut] = deque(maxlen=100)  # newest last; what POST /scrape queued in this process
_job_ids = itertools.count(1)


def _queue_job(slug: str, mode: str) -> JobOut:
    job = JobOut(id=next(_job_ids), slug=slug, mode=mode, state="queued", queued_at=utcnow(),
                 started_at=None, finished_at=None, error=None)
    _jobs.append(job)
    return job


def _run_crawl(job: JobOut) -> None:
    with _scrape_lock:
        job.state, job.started_at = "running", utcnow()
        try:
            if job.mode == "refresh":
                Crawler().refresh_category(job.slug)
            elif job.mode == "closing":
                Crawler().closing_pass(job.slug)
            else:
                Crawler().crawl_category(job.slug)
            job.state = "done"
        except Exception as e:  # the run row records the error too
            log.exception("crawl of %s failed", job.slug)
            job.state, job.error = "failed", f"{type(e).__name__}: {e}"
        job.finished_at = utcnow()


# ---------------------------------------------------------------- watch loop

_watcher: Watcher | None = None
_watch_thread: threading.Thread | None = None
_watch_control = threading.Lock()  # start / stop / reconfigure one at a time


def _watch_alive() -> bool:
    return _watch_thread is not None and _watch_thread.is_alive()


def _start_watch(config: WatchConfig) -> None:
    """Start the loop, or hand a running one its new config. It shares the scrape lock, so a
    pass never runs alongside a crawl or an enrichment of this process."""
    global _watcher, _watch_thread
    with _watch_control:
        if _watcher is not None and _watch_alive() and not _watcher.stopping:
            _watcher.reconfigure(config)
            return
        # a stopped loop that is still finishing its pass aborts at its next page; the new one
        # waits for the scrape lock meanwhile
        _watcher = Watcher(config, crawler=Crawler(), lock=_scrape_lock, echo=lambda msg: log.info("watch: %s", msg))
        _watch_thread = threading.Thread(target=_watcher.run, name="watch", daemon=True)
        _watch_thread.start()


def _stop_watch() -> None:
    with _watch_control:
        if _watcher is not None:
            _watcher.stop()


def _save_watch(config: WatchConfig | None, enabled: bool) -> None:
    with get_session() as s:
        row = s.get(WatchConfigRow, 1)
        if row is None:
            if config is None:
                return
            row = WatchConfigRow(id=1)
            s.add(row)
        if config is not None:
            row.slugs, row.every, row.full_every = list(config.slugs), config.every, config.full_every
            row.closing_every, row.full_at = config.closing_every, config.full_at
        row.enabled, row.updated_at = enabled, utcnow()


def _load_watch() -> tuple[WatchConfig | None, bool]:
    with get_session() as s:
        row = s.get(WatchConfigRow, 1)
        if row is None:
            return None, False
        return WatchConfig(slugs=list(row.slugs), every=row.every, full_every=row.full_every,
                           closing_every=row.closing_every, full_at=row.full_at), row.enabled


def _watch_out() -> WatchOut:
    config, enabled = _load_watch()
    w = _watcher
    return WatchOut(
        config=WatchIn(**vars(config)) if config else None,
        enabled=enabled,
        running=_watch_alive(),
        activity=("stopping" if w.stopping and _watch_alive() else w.activity) if w else "stopped",
        current_slug=w.current_slug if w else None,
        started_at=w.started_at if w else None,
        sleeping_until=w.sleeping_until if w else None,
        rate_limited_until=w.rate_limited_until if w else None,
        slugs=[WatchSlugOut(slug=k, **vars(v)) for k, v in w.last.items()] if w else [],
        log=[WatchLogLine(at=at, message=m) for at, m in reversed(w.log)] if w else [],
    )


# ---------------------------------------------------------------- request log

# not recorded: the dashboard page and the docs, and every call the dashboard makes (it polls
# every few seconds and would drown what agents do)
_UNLOGGED_PREFIXES = ("/dashboard", "/docs", "/redoc", "/openapi.json", "/favicon.ico")
DASHBOARD_HEADER = "x-data-dog-client"
_PRUNE_EVERY = 3600.0  # seconds
_last_prune = float("-inf")


def _should_log(request: Request) -> bool:
    return (
        settings.request_log_days > 0
        and not request.url.path.startswith(_UNLOGGED_PREFIXES)
        and request.headers.get(DASHBOARD_HEADER) != "dashboard"
    )


def _prune_requests() -> None:
    global _last_prune
    _last_prune = time.monotonic()
    with get_session() as s:
        s.execute(delete(ApiRequest).where(ApiRequest.at < utcnow() - timedelta(days=settings.request_log_days)))


def _record_request(row: dict) -> None:
    try:
        with get_session() as s:
            s.add(ApiRequest(**row))
        if time.monotonic() - _last_prune > _PRUNE_EVERY:
            _prune_requests()
    except Exception:  # losing a log row must never fail the request it describes
        log.warning("could not record request %s", row.get("path"), exc_info=True)


def _bucket_seconds(hours: float) -> int:
    """Smallest bucket that splits the window into at most 48 columns."""
    for size in (60, 300, 900, 1800, 3600, 3 * 3600, 6 * 3600, 12 * 3600, 86400):
        if hours * 3600 / size <= 48:
            return size
    return 86400


def _run_enrich(listing_id: str) -> None:
    try:
        # the shared path retries a challenge or rate limit with exponential backoff, holding the
        # lock only around each attempt so a wait never blocks a crawl
        Crawler().enrich_listing(listing_id, lock=_scrape_lock)
    finally:
        with _active_lock:
            _active_enrich.discard(listing_id)


def _schedule_enrich(listing_id: str) -> None:
    with _active_lock:
        if listing_id in _active_enrich:
            return
        _active_enrich.add(listing_id)
    threading.Thread(target=_run_enrich, args=(listing_id,), daemon=True).start()


_VERIFY = Listing.enrich_reason == "verify"
_MANUAL = or_(Listing.enrich_reason.is_(None), Listing.enrich_reason != "verify")


def _resume_enrichments(schedule=None) -> list[str]:
    """Start the enrichments that are due. Manual ones: every row left ``queued`` (by a restart,
    or by ``data-dog enrich`` in another process) that is due now or has no retry time. Then at
    most one verification (``_next_verification``). The default ``schedule`` spawns a thread;
    tests pass a synchronous recorder."""
    schedule = schedule or _schedule_enrich
    now = utcnow()
    with get_session() as s:
        due_now = (Listing.enrich_state == "queued",
                   or_(Listing.enrich_retry_at.is_(None), Listing.enrich_retry_at <= now))
        due = list(s.scalars(select(Listing.id).where(*due_now, _MANUAL)))
        verify = _next_verification(s, now, waiting_manual=bool(due))
    for listing_id in due + verify:
        schedule(listing_id)
    return due + verify


def _next_verification(s, now: datetime, waiting_manual: bool) -> list[str]:
    """The verification to start now, if any: the queued one whose listing vanished most recently
    (a retry interrupted by a restart first). None while a manual enrichment waits or another
    verification runs in this process, nor within ``verify_interval`` of the last one finishing,
    so verifications use the article-page budget evenly and after requests made by hand. Queued
    ones older than ``verify_max_age`` are given up first; a listing seen again is not verified."""
    s.execute(update(Listing).where(
        Listing.enrich_state == "queued", _VERIFY,
        Listing.outcome_at < now - timedelta(seconds=settings.verify_max_age),
    ).values(enrich_state="failed", enrich_retry_at=None, enrich_updated_at=now,
             enrich_error=f"not verified within {settings.verify_max_age / 86400:g} days"))
    with _active_lock:
        active = set(_active_enrich)
    if waiting_manual or s.scalar(select(func.count()).where(Listing.id.in_(active), _VERIFY)):
        return []
    last = s.scalar(select(func.max(Listing.enrich_updated_at)).where(_VERIFY, Listing.enrich_state.in_(("done", "failed"))))
    if last is not None and last > now - timedelta(seconds=settings.verify_interval):
        return []
    nxt = s.scalar(select(Listing.id).where(
        Listing.enrich_state == "queued", _VERIFY, Listing.status == "gone",
        or_(Listing.enrich_retry_at.is_(None), Listing.enrich_retry_at <= now),
    ).order_by(Listing.enrich_retry_at.is_(None), Listing.outcome_at.desc(), Listing.id).limit(1))
    return [nxt] if nxt is not None else []


def _resume_loop(stop: threading.Event) -> None:
    while not stop.wait(settings.enrich_poll):
        try:
            _resume_enrichments()
        except Exception:
            log.exception("enrich resume sweep failed")


# ---------------------------------------------------------------- app


@asynccontextmanager
async def _lifespan(_: FastAPI):
    init_db()
    if settings.request_log_days > 0:
        _prune_requests()
    with get_session() as s:  # offer states fetched before a rule covered them, no request
        reapply_stored_offer_states(s)
    _resume_enrichments()  # recover rows a previous process left queued mid-backoff
    stop = threading.Event()
    threading.Thread(target=_resume_loop, args=(stop,), daemon=True).start()
    config, enabled = _load_watch()
    if config is not None and enabled:  # the dashboard started it before this restart
        _start_watch(config)
    try:
        yield
    finally:
        stop.set()
        _stop_watch()


def create_app() -> FastAPI:
    app = FastAPI(
        title="data-dog",
        version="0.1.0",
        description="Current bid / buy-now prices for ricardo.ch categories. Prices are CHF.",
        lifespan=_lifespan,
    )

    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        if not _should_log(request):
            return await call_next(request)
        started_at, t0 = utcnow(), time.perf_counter()
        status = 500  # an unhandled exception never produces a response here
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = request.scope.get("route")
            await run_in_threadpool(_record_request, {
                "at": started_at,
                "method": request.method,
                "route": getattr(route, "path", None) or request.url.path,
                "path": request.url.path,
                "query": request.url.query or None,
                "status_code": status,
                "duration_ms": (time.perf_counter() - t0) * 1000,
                "client": request.client.host if request.client else None,
                "user_agent": request.headers.get("user-agent"),
            })

    @app.get("/health")
    def health() -> dict:
        with get_session() as s:
            return {
                "ok": True,
                "listings": s.scalar(select(func.count()).select_from(Listing)),
                "active_listings": s.scalar(select(func.count()).select_from(Listing).where(Listing.status == "active")),
                "categories": s.scalar(select(func.count()).select_from(Category)),
                "last_run_finished_at": s.scalar(select(func.max(ScrapeRun.finished_at))),
            }

    @app.get("/categories", response_model=list[CategoryOut])
    def list_categories(
        q: str | None = Query(None, description="substring match on name or slug"),
        parent_id: int | None = Query(None, description="only direct children of this category; 0 = roots"),
        scraped_only: bool = Query(False, description="only categories that have been crawled at least once"),
        limit: int = Query(200, le=2000),
    ):
        with get_session() as s:
            stmt = select(Category)
            if q:
                stmt = stmt.where((Category.name.ilike(f"%{q}%")) | (Category.slug.ilike(f"%{q}%")))
            if parent_id is not None:
                stmt = stmt.where(Category.parent_id.is_(None) if parent_id == 0 else Category.parent_id == parent_id)
            if scraped_only:
                stmt = stmt.where(Category.last_scraped_at.is_not(None))
            stmt = stmt.order_by(Category.item_count.desc().nulls_last()).limit(limit)
            return [_category_out(c) for c in s.scalars(stmt)]

    @app.get("/categories/{category_id}", response_model=CategoryOut)
    def get_category(category_id: int):
        with get_session() as s:
            c = s.get(Category, category_id)
            if c is None:
                raise HTTPException(404, "unknown category")
            return _category_out(c)

    @app.get("/categories/{category_id}/detail-schema", response_model=DetailSchemaOut)
    def get_detail_schema(category_id: int):
        """The JSON Schema that details of listings in this category must match, inherited from
        the closest ancestor that defines one. Agents read it to learn which fields to fill."""
        with get_session() as s:
            if s.get(Category, category_id) is None:
                raise HTTPException(404, "unknown category")
            defined_by, schema = _schema_from(s, category_id)
            return DetailSchemaOut(category_id=category_id, defined_by=defined_by, detail_schema=schema)

    @app.put("/categories/{category_id}/detail-schema", response_model=DetailSchemaOut)
    def put_detail_schema(category_id: int, schema: dict | bool = Body(description="a JSON Schema (draft 2020-12)")):
        """Set the detail schema of this category and of its subtree, except where a closer
        category has its own. Details stored before are not checked again. ``format`` is
        enforced, and a ``$ref`` must point inside the schema."""
        if errors := _schema_errors(schema):
            raise HTTPException(422, {"message": "invalid JSON Schema", "errors": errors})
        with get_session() as s:
            c = s.get(Category, category_id)
            if c is None:
                raise HTTPException(404, "unknown category")
            c.detail_schema = schema
        return DetailSchemaOut(category_id=category_id, defined_by=category_id, detail_schema=schema)

    @app.delete("/categories/{category_id}/detail-schema", response_model=DetailSchemaOut)
    def delete_detail_schema(category_id: int):
        """Remove this category's own detail schema; an ancestor's then applies, if any."""
        with get_session() as s:
            c = s.get(Category, category_id)
            if c is None:
                raise HTTPException(404, "unknown category")
            c.detail_schema = None
            s.flush()
            defined_by, schema = _schema_from(s, category_id)
            return DetailSchemaOut(category_id=category_id, defined_by=defined_by, detail_schema=schema)

    @app.put("/categories/{category_id}/floor", response_model=CategoryOut)
    def put_floor(category_id: int, floor: float = Body(ge=0, description="closing pass price floor in CHF")):
        """Set this category's closing pass price floor. The watch loop uses it from its next
        closing pass on."""
        with get_session() as s:
            c = s.get(Category, category_id)
            if c is None:
                raise HTTPException(404, "unknown category")
            c.outcome_price_floor = floor
            return _category_out(c)

    @app.delete("/categories/{category_id}/floor", response_model=CategoryOut)
    def delete_floor(category_id: int):
        """Remove this category's own floor; the global default then applies."""
        with get_session() as s:
            c = s.get(Category, category_id)
            if c is None:
                raise HTTPException(404, "unknown category")
            c.outcome_price_floor = None
            return _category_out(c)

    @app.get("/categories/{category_id}/stats", response_model=CategoryStats)
    def category_stats(
        category_id: int,
        include_subcategories: bool = True,
        status: Literal["active", "ended", "gone", "any"] = "active",
    ):
        with get_session() as s:
            scope = Listing.in_categories(_subtree_ids(s, category_id)) if include_subcategories else Listing.category_id == category_id
            stmt = select(Listing.has_auction, Listing.has_buy_now, Listing.bid_price, Listing.buy_now_price, Listing.current_price).where(scope)
            if status != "any":
                stmt = stmt.where(Listing.status == status)
            rows = s.execute(stmt).all()
        auction = [bid for is_auction, _, bid, _, _ in rows if is_auction and bid is not None]
        buy_now = [bn for _, has_bn, _, bn, _ in rows if has_bn and bn is not None]
        current = [cur for *_, cur in rows if cur is not None]
        hybrids = sum(1 for is_auction, has_bn, *_ in rows if is_auction and has_bn)
        return CategoryStats(
            category_id=category_id, include_subcategories=include_subcategories, status=status,
            all=_stats(current), auction=_stats(auction), buy_now=_stats(buy_now), hybrid_count=hybrids,
        )

    @app.get("/listings", response_model=ListingsPage)
    def list_listings(
        category_id: int | None = None,
        include_subcategories: bool = True,
        status: Literal["active", "ended", "gone", "closed", "any"] = Query("active", description="closed = ended or gone"),
        outcome: Literal["sold", "unsold", "withdrawn"] | None = Query(None, description="only closed listings with this outcome"),
        outcome_source: Literal["inferred", "verified"] | None = Query(
            None, description="verified = outcome read from the article page; inferred = from the last search observation"),
        type: Literal["auction", "buy_now", "any"] = Query(
            "any",
            description="auction = listings with an auction, priced by bid_price; buy_now = listings that can be "
            "bought outright, priced by buy_now_price; any = every listing, priced by current_price "
            "(bid if auction, else fixed price). Hybrids (auction with buy-now option) match both.",
        ),
        min_price: float | None = Query(None, description="applies to the price basis chosen by `type`"),
        max_price: float | None = Query(None, description="applies to the price basis chosen by `type`"),
        q: str | None = Query(None, description="substring match on title"),
        condition: str | None = None,
        seller_id: str | None = None,
        ending_before: datetime | None = None,
        started_after: datetime | None = Query(None, description="ricardo listing start time after this (new on ricardo since ...)"),
        first_seen_after: datetime | None = Query(None, description="first stored by a crawl after this time (new to this database since ...)"),
        seen_after: datetime | None = Query(None, description="still observed in a crawl after this time"),
        sort: Literal["price_asc", "price_desc", "ending_soon", "newest", "most_bids", "final_price_desc"] = "ending_soon",
        limit: int = Query(100, le=1000),
        offset: int = Query(0, ge=0),
    ):
        with get_session() as s:
            stmt = select(Listing)
            if category_id is not None:
                scope = Listing.in_categories(_subtree_ids(s, category_id)) if include_subcategories else Listing.category_id == category_id
                stmt = stmt.where(scope)
            if status == "closed":
                stmt = stmt.where(Listing.status.in_(("ended", "gone")))
            elif status != "any":
                stmt = stmt.where(Listing.status == status)
            if outcome is not None:
                stmt = stmt.where(Listing.outcome == outcome)
            if outcome_source is not None:
                stmt = stmt.where(Listing.outcome_source == outcome_source)
            if type == "auction":
                stmt = stmt.where(Listing.has_auction.is_(True))
                price_col, price_basis = Listing.bid_price, "bid_price"
            elif type == "buy_now":
                stmt = stmt.where(Listing.has_buy_now.is_(True))
                price_col, price_basis = Listing.buy_now_price, "buy_now_price"
            else:
                price_col, price_basis = Listing.current_price, "current_price"
            if min_price is not None:
                stmt = stmt.where(price_col >= min_price)
            if max_price is not None:
                stmt = stmt.where(price_col <= max_price)
            if q:
                stmt = stmt.where(Listing.title.ilike(f"%{q}%"))
            if condition:
                stmt = stmt.where(Listing.condition == condition)
            if seller_id:
                stmt = stmt.where(Listing.seller_id == seller_id)
            if ending_before:
                stmt = stmt.where(Listing.end_date <= ending_before)
            if started_after:
                stmt = stmt.where(Listing.start_date >= started_after)
            if first_seen_after:
                stmt = stmt.where(Listing.first_seen_at >= first_seen_after)
            if seen_after:
                stmt = stmt.where(Listing.last_seen_at >= seen_after)
            total = s.scalar(select(func.count()).select_from(stmt.subquery()))
            order = {
                "price_asc": price_col.asc().nulls_last(),
                "price_desc": price_col.desc().nulls_last(),
                "ending_soon": Listing.end_date.asc().nulls_last(),
                "newest": Listing.start_date.desc().nulls_last(),
                "most_bids": Listing.bids_count.desc(),
                "final_price_desc": Listing.final_price.desc().nulls_last(),
            }[sort]
            rows = s.scalars(stmt.order_by(order, Listing.id).limit(limit).offset(offset)).all()
            return ListingsPage(total=total or 0, limit=limit, offset=offset, price_basis=price_basis, items=[_listing_out(r) for r in rows])

    @app.get("/listings/{listing_id}", response_model=ListingDetailOut)
    def get_listing(listing_id: str):
        with get_session() as s:
            row = s.get(Listing, listing_id)
            if row is None:
                raise HTTPException(404, "unknown listing")
            return _listing_detail_out(row)

    @app.get("/listings/{listing_id}/history", response_model=list[ObservationOut])
    def listing_history(listing_id: str):
        with get_session() as s:
            if s.get(Listing, listing_id) is None:
                raise HTTPException(404, "unknown listing")
            rows = s.scalars(
                select(PriceObservation).where(PriceObservation.listing_id == listing_id).order_by(PriceObservation.observed_at)
            ).all()
            return [ObservationOut(observed_at=r.observed_at, bid_price=r.bid_price, buy_now_price=r.buy_now_price, bids_count=r.bids_count) for r in rows]

    @app.get("/listings/{listing_id}/details", response_model=list[DetailOut])
    def list_details(listing_id: str, author: str | None = None):
        """Details agents and users added to this listing, oldest first."""
        with get_session() as s:
            if s.get(Listing, listing_id) is None:
                raise HTTPException(404, "unknown listing")
            stmt = select(ListingDetail).where(ListingDetail.listing_id == listing_id)
            if author:
                stmt = stmt.where(ListingDetail.author == author)
            return [_detail_out(d) for d in s.scalars(stmt.order_by(ListingDetail.created_at, ListingDetail.id))]

    @app.post("/listings/{listing_id}/details", response_model=DetailOut, status_code=201)
    def add_detail(listing_id: str, body: DetailIn):
        """Add details to a listing. When the listing's category has a detail schema (see
        ``GET /categories/{id}/detail-schema``), ``data`` must match it, else the request fails
        with 422 and every violation. Without a schema any JSON object is accepted."""
        with get_session() as s:
            row = s.get(Listing, listing_id)
            if row is None:
                raise HTTPException(404, "unknown listing")
            schema_category_id, schema = _listing_schema(s, row)
            if schema is not None:
                try:
                    errors = [_error(e.path, e.message) for e in sorted(
                        _validator(schema).iter_errors(body.data), key=lambda e: [str(p) for p in e.path])]
                except Unresolvable as e:  # a schema stored before PUT checked references
                    errors = [_error([], f"the detail schema has a $ref that does not resolve: {e}")]
                if errors:
                    raise HTTPException(422, {
                        "message": "data does not match the detail schema",
                        "schema_category_id": schema_category_id,
                        "errors": errors,
                    })
            d = ListingDetail(listing_id=listing_id, author=body.author, data=body.data,
                              schema_category_id=schema_category_id, created_at=utcnow())
            s.add(d)
            s.flush()
            return _detail_out(d)

    @app.delete("/listings/{listing_id}/details/{detail_id}", status_code=204)
    def delete_detail(listing_id: str, detail_id: int):
        """Remove one entry, e.g. a wrong one an agent added."""
        with get_session() as s:
            d = s.get(ListingDetail, detail_id)
            if d is None or d.listing_id != listing_id:
                raise HTTPException(404, "unknown detail")
            s.delete(d)

    @app.post("/scrape/{slug}", status_code=202)
    def trigger_scrape(
        slug: str,
        background: BackgroundTasks,
        mode: Literal["full", "refresh", "closing"] = Query(
            "full",
            description="full: every listing (slow, detects gone); refresh: new + ending-soon only (a few requests); "
            "closing: listings above the price floor ending within minutes (about one request)",
        ),
    ):
        """Queue a crawl of a category slug, e.g. ``agrar-forst-bauen-79574``. Crawls run one at a
        time per API process; ``GET /scrape/queue`` shows where this one stands."""
        job = _queue_job(slug, mode)
        background.add_task(_run_crawl, job)
        return {"queued": slug, "mode": mode, "job_id": job.id}

    @app.get("/scrape/queue", response_model=list[JobOut])
    def scrape_queue():
        """Crawls queued through ``POST /scrape`` since this API process started, newest first."""
        return list(reversed(_jobs))

    @app.get("/watch", response_model=WatchOut)
    def get_watch():
        """The watch loop of this API process: config, what it does now, the last pass per
        category and its recent log."""
        return _watch_out()

    @app.put("/watch", response_model=WatchOut)
    def put_watch(body: WatchIn):
        """Start the watch loop with this config, or change the config of the running one (it
        applies at the next tick; a new category gets its first pass right away). The config is
        saved, and the loop starts again when the API restarts. It shares the scrape lock with
        ``POST /scrape`` and ``POST /enrich``, so nothing of this process hits ricardo in
        parallel."""
        config = WatchConfig(**body.model_dump())
        try:
            config.validate()
        except ValueError as e:
            raise HTTPException(422, str(e))
        _save_watch(config, enabled=True)
        _start_watch(config)
        return _watch_out()

    @app.delete("/watch", response_model=WatchOut)
    def delete_watch():
        """Stop the watch loop and keep it stopped after a restart. A pass in progress aborts
        at its next page: its run is marked failed, and a full crawl can be resumed."""
        _save_watch(None, enabled=False)
        _stop_watch()
        return _watch_out()

    @app.post("/enrich/{listing_id}", status_code=202)
    def trigger_enrich(listing_id: str, background: BackgroundTasks):
        """Queue an article-page fetch for one listing (tens of seconds), then store its
        description HTML, image gallery and attributes. Jobs run one at a time, never alongside a
        crawl. The listing must already exist from a crawl; an article page is expensive to
        fetch, so it is not spent on an id that would be skipped. The row goes to
        ``enrich_state=queued`` now, then ``done`` or ``failed`` when the fetch finishes;
        read it back on ``GET /listings/{id}``. A job lost to a restart is re-queued by the
        background sweep, so a rate-limited enrich is not dropped."""
        with _active_lock:
            if listing_id in _active_enrich:  # already in flight; do not reset its state
                return {"queued": listing_id, "enrich_state": "queued"}
            _active_enrich.add(listing_id)
        with get_session() as s:
            row = s.get(Listing, listing_id)
            if row is None:
                with _active_lock:
                    _active_enrich.discard(listing_id)
                raise HTTPException(404, "unknown listing")
            row.enrich_state = "queued"
            row.enrich_reason = "manual"
            row.enrich_error = None
            row.enrich_retry_at = None
            row.enrich_updated_at = utcnow()
        background.add_task(_run_enrich, listing_id)
        return {"queued": listing_id, "enrich_state": "queued"}

    @app.get("/enrich", response_model=EnrichmentsPage)
    def list_enrichments(
        state: Literal["queued", "done", "failed"] | None = None,
        reason: Literal["manual", "verify"] | None = None,
        limit: int = Query(50, le=500),
    ):
        """Listings an enrichment was requested for, most recently changed first, with the count
        per state."""
        with get_session() as s:
            counts = dict(s.execute(
                select(Listing.enrich_state, func.count()).where(Listing.enrich_state.is_not(None)).group_by(Listing.enrich_state)
            ).all())
            stmt = select(Listing).where(Listing.enrich_state.is_not(None))
            if state:
                stmt = stmt.where(Listing.enrich_state == state)
            if reason == "verify":
                stmt = stmt.where(_VERIFY)
            elif reason == "manual":
                stmt = stmt.where(_MANUAL)
            rows = s.scalars(
                stmt.order_by(Listing.enrich_updated_at.desc().nulls_last(), Listing.id.desc()).limit(limit)
            ).all()
            with _active_lock:
                active = set(_active_enrich)
            items = [EnrichmentOut(
                id=r.id, title=r.title, url=r.url, state=r.enrich_state, reason=r.enrich_reason,
                outcome=r.outcome, outcome_source=r.outcome_source, updated_at=r.enrich_updated_at,
                enriched_at=r.enriched_at, error=r.enrich_error, retry_at=r.enrich_retry_at, active=r.id in active,
            ) for r in rows]
        return EnrichmentsPage(counts={k: counts.get(k, 0) for k in ("queued", "done", "failed")}, items=items)

    @app.get("/runs", response_model=list[RunOut])
    def list_runs(
        limit: int = Query(50, le=500),
        status: Literal["running", "done", "failed"] | None = None,
        kind: Literal["full", "refresh", "closing"] | None = None,
    ):
        with get_session() as s:
            stmt = select(ScrapeRun)
            if status:
                stmt = stmt.where(ScrapeRun.status == status)
            if kind:
                stmt = stmt.where(ScrapeRun.kind == kind)
            rows = s.scalars(stmt.order_by(ScrapeRun.id.desc()).limit(limit)).all()
            now = utcnow()
            return [_run_out(r, now) for r in rows]

    @app.get("/runs/{run_id}", response_model=RunOut)
    def get_run(run_id: int):
        with get_session() as s:
            r = s.get(ScrapeRun, run_id)
            if r is None:
                raise HTTPException(404, "unknown run")
            return _run_out(r, utcnow())

    @app.get("/requests", response_model=list[RequestOut])
    def list_requests(
        limit: int = Query(100, le=1000),
        route: str | None = Query(None, description="route template, e.g. /listings/{listing_id}"),
        min_status: int | None = Query(None, description="e.g. 400 for errors only"),
    ):
        """Requests this API served, newest first. Dashboard calls and docs pages are not recorded."""
        with get_session() as s:
            stmt = select(ApiRequest)
            if route:
                stmt = stmt.where(ApiRequest.route == route)
            if min_status:
                stmt = stmt.where(ApiRequest.status_code >= min_status)
            rows = s.scalars(stmt.order_by(ApiRequest.id.desc()).limit(limit)).all()
            return [RequestOut.model_validate(r, from_attributes=True) for r in rows]

    @app.get("/requests/stats", response_model=RequestStats)
    def request_stats(hours: float = Query(24, gt=0, le=24 * 90)):
        """Request counts, errors and latency over the last ``hours``, per time bucket, per
        route and per client."""
        now = utcnow()
        since = now - timedelta(hours=hours)
        with get_session() as s:
            rows = s.execute(
                select(ApiRequest.at, ApiRequest.method, ApiRequest.route, ApiRequest.status_code,
                       ApiRequest.duration_ms, ApiRequest.client, ApiRequest.user_agent)
                .where(ApiRequest.at >= since)
            ).all()
        size = _bucket_seconds(hours)
        epoch = datetime(1970, 1, 1)
        def bucket_of(t: datetime) -> int:  # unix seconds, floored to the bucket size
            return int((t - epoch).total_seconds()) // size * size

        # every bucket of the window, so quiet stretches show as empty columns rather than gaps
        buckets = {k: [0, 0, 0] for k in range(bucket_of(since), bucket_of(now) + size, size)}
        routes: dict[tuple[str, str], list] = {}
        clients: dict[tuple[str | None, str | None], list] = {}
        for at, method, route, code, ms, client, ua in rows:
            cls = 0 if code < 400 else 1 if code < 500 else 2
            buckets.setdefault(bucket_of(at), [0, 0, 0])[cls] += 1
            r = routes.setdefault((method, route), [[], 0, 0, at])
            r[0].append(ms)
            r[1] += cls == 1
            r[2] += cls == 2
            r[3] = max(r[3], at)
            c = clients.setdefault((client, ua), [0, at])
            c[0] += 1
            c[1] = max(c[1], at)
        all_ms = sorted(ms for *_, ms, _, _ in rows)
        route_out = []
        for (method, route), (ms_list, ce, se, last) in routes.items():
            ms_list.sort()
            route_out.append(RouteStats(method=method, route=route, count=len(ms_list), client_errors=ce, server_errors=se,
                                        p50_ms=_percentile(ms_list, 0.5), p95_ms=_percentile(ms_list, 0.95), last_at=last))
        return RequestStats(
            hours=hours, since=since, total=len(rows),
            client_errors=sum(r.client_errors for r in route_out), server_errors=sum(r.server_errors for r in route_out),
            p50_ms=_percentile(all_ms, 0.5) if all_ms else None, p95_ms=_percentile(all_ms, 0.95) if all_ms else None,
            bucket_seconds=size,
            buckets=[RequestBucket(start=epoch + timedelta(seconds=k), ok=v[0], client_error=v[1], server_error=v[2])
                     for k, v in sorted(buckets.items())],
            routes=sorted(route_out, key=lambda r: -r.count),
            clients=[ClientStats(client=k[0], user_agent=k[1], count=v[0], last_at=v[1])
                     for k, v in sorted(clients.items(), key=lambda kv: -kv[1][0])][:50],
        )

    @app.get("/dashboard", response_class=HTMLResponse, include_in_schema=False)
    def dashboard():
        return HTMLResponse((Path(__file__).parent / "dashboard.html").read_text(encoding="utf-8"))

    return app


app = create_app()
