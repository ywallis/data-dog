"""Crawl a ricardo category and persist what we see.

Algorithm for one category:

1. Fetch page 1. It tells us the total item count, the page size, the backend page limit and
   the category's direct children (with their counts).
2. ricardo's result pages are only stable for shallow queries (see ``max_items_per_query``), so
   anything bigger is split into price slices with ``range_filters.price.min/max``: probe a
   range with one request, halve it (geometrically, prices are log-distributed) while it is too
   big, and page through each slice that fits. A price point that alone exceeds the cap (e.g.
   thousands of 1-franc auctions) is split once more by offer type. Slices may overlap on
   boundary prices; the upsert absorbs duplicates, and no listing can fall between slices.
   Category pages include items of all sub-categories, so one pass covers the whole subtree.
3. If a category exceeds even the backend limit (60'000 items) it recurses into its child
   categories instead.
4. Upsert every article into ``listings``; append a ``price_observations`` row on first sight
   or when the bid / buy-now price or bid count changed.
5. Close out listings of the subtree that were not seen in this run: ``ended`` if their end date
   has passed, otherwise ``gone`` (sold via buy-now or withdrawn).

A full pass costs one request per 60 listings, and on a stable category almost all of them bring
nothing back (43'000 watches: 742 requests for ~50 new and ~130 changed listings). Between full
passes ``refresh_category`` fetches only what can have changed:

* new listings: ``sort=newest`` pages until a page holds nothing that started after the previous
  run began (promoted listings are pinned to the top and ignored for that decision);
* price changes: bids land in the last hours of an auction, so ``sort=close_to_end`` with
  ``offer_type=auction`` until the page reaches listings ending after ``refresh_horizon``;
* ``ended``: needs no request at all, the end date is known.

Only ``gone`` (bought now or withdrawn early) still needs a full pass, so run one daily.

A refresh does not see a listing between its first hours and its last two, so a seller who
lowers a price in between is seen by the next full crawl only. ``sweep_category`` closes that
gap for the listings that matter: every listing at or above the category's price floor, every
``price_sweep_every`` seconds.

Outcomes. ricardo's article pages sit behind a Cloudflare managed challenge (captcha) that the
category pages do not have, so each one costs a browser solve. A closing outcome is therefore
first derived from the last search-result observation before it closed (``outcome_source``
``inferred``): an ended auction with bids counts as ``sold`` at the
last bid seen, one without bids as ``unsold``; a listing with a buy-now option that vanishes
early counts as ``sold`` at the buy-now price, an auction without one as ``withdrawn``. Late bids
are invisible unless the listing was observed shortly before its end, which is what
``closing_pass`` is for: ``sort=close_to_end`` over every offer type, restricted to
``range_filters.price.min=outcome_price_floor``, until the page reaches listings ending after
``closing_horizon``. Above 500 CHF that is about one page per category, so it can run every few
minutes; below the floor the hourly refresh observation is all there is.

Verification. "Vanished early with a buy-now option" is a purchase or a withdrawal, and only the
article page tells which. An auction that vanished early was withdrawn, or the seller sold it to
a bidder before its end, possibly after lowering the start price; the page gives the bid it sold
at. A full crawl that flags such a listing ``gone`` and finds it priced at
``verify_price_floor`` or more queues an enrichment with reason ``verify``; the API's sweep runs
them one at a time, spaced by ``verify_interval``. ``store_article_detail`` then replaces the
inferred outcome with the page's (``outcome_source`` ``verified``): ``DELETED`` is ``withdrawn``,
``BANISHED`` is ``banned``, ``CLOSED`` with units sold is ``sold`` and with none is
``withdrawn`` (gone) or ``unsold`` (ended), and ``outcome_at`` becomes the moment the offer
closed. A sold auction takes the page's last bid as its final price, and that bid is added to
the price history when no crawl saw it. The same applies to any closed listing enriched by
hand, ended auctions included.
"""

from __future__ import annotations

import contextlib
import logging
import threading
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from curl_cffi.requests import RequestsError
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.orm import Session

from ..config import settings
from ..db import Category, Listing, PriceObservation, ScrapeRun, get_session
from ..db.models import subtree_ids
from ..ricardo import Article, ArticleDetail, CategoryNode, ChallengeError, RicardoClient, SrpPage
from ..ricardo.clearance import ClearanceError
from ..ricardo.client import RateLimitedError

log = logging.getLogger(__name__)

# an article fetch that fails with one of these can succeed later once the IP rests or a
# network blip passes; anything else (a parse error, a layout change) will fail again, so it
# is not retried
_RETRYABLE_ENRICH = (ChallengeError, RateLimitedError, ClearanceError, RequestsError)

ProgressFn = Callable[[str], None]


def _naive_utc(dt: datetime | None) -> datetime | None:
    """SQLite stores naive datetimes; keep everything as naive UTC."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(UTC).replace(tzinfo=None)
    return dt


def utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _fmt_price(x: float) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".")


def _ended_values() -> dict:
    """Column values for a listing that reached its end date without being seen again."""
    sold = and_(Listing.has_auction.is_(True), Listing.bids_count > 0)
    return {
        "status": "ended",
        "outcome": case((sold, "sold"), else_="unsold"),
        "final_price": case((sold, Listing.bid_price), else_=None),
        "outcome_at": Listing.end_date,
        "outcome_source": "inferred",
    }


def _gone_values() -> dict:
    """Column values for a listing that vanished before its end date."""
    bought = Listing.has_buy_now.is_(True)
    return {
        "status": "gone",
        "outcome": case((bought, "sold"), else_="withdrawn"),
        "final_price": case((bought, Listing.buy_now_price), else_=None),
        "outcome_at": Listing.last_seen_at,
        "outcome_source": "inferred",
    }


def apply_verified_outcome(row: Listing, status: str | None, sold_quantity: int | None,
                           closed_at: datetime | None = None, last_bid: float | None = None) -> bool:
    """Replace a closed listing's inferred outcome with what its article page says (``status``,
    ``sold_quantity`` and ``last_bid`` from the offer). An active listing keeps no outcome.
    ``closed_at`` becomes ``outcome_at`` when given. Returns whether the outcome was set.

    An auction sold at the page's ``last_bid``, also when it closed before its end date: a seller
    can lower the start price and sell to the first bidder, below every price a crawl saw.
    Without ``last_bid`` (a stored offer state has none) an ended auction keeps the last bid
    seen, or no price when the crawler never saw a bid. Any other sale is at the buy-now price."""
    if row.status not in ("ended", "gone"):
        return False
    if status == "DELETED":
        outcome, price = "withdrawn", None
    elif status == "BANISHED":
        outcome, price = "banned", None
    elif status == "CLOSED" and sold_quantity is not None:
        if sold_quantity == 0:
            outcome, price = ("withdrawn" if row.status == "gone" else "unsold"), None
        elif row.has_auction and last_bid:
            outcome, price = "sold", last_bid
        elif row.status == "ended" and row.has_auction:
            outcome, price = "sold", (row.final_price if row.outcome == "sold" else None)
        else:
            outcome, price = "sold", row.buy_now_price
    else:  # still PUBLISHED (a crawl missed it twice), or a closed page without quantities
        return False
    row.outcome = outcome
    row.final_price = price
    row.outcome_at = _naive_utc(closed_at) or row.outcome_at
    row.outcome_source = "verified"
    return True


def reapply_stored_offer_states(session: Session) -> int:
    """Verify the outcome of closed listings whose stored offer state (from an earlier article
    fetch) was never applied: fetched before the listing closed, or before a rule covered it. No
    request is made. Returns the number of outcomes set."""
    rows = session.scalars(select(Listing).where(
        Listing.status.in_(("ended", "gone")),
        Listing.article_status.in_(("CLOSED", "DELETED", "BANISHED")),
        or_(Listing.outcome_source.is_(None), Listing.outcome_source != "verified"),
    )).all()
    done = 0
    for row in rows:
        sold = None
        if row.initial_quantity is not None and row.remaining_quantity is not None:
            sold = max(0, row.initial_quantity - row.remaining_quantity)
        done += apply_verified_outcome(row, row.article_status, sold)
    return done


class Crawler:
    def __init__(self, client: RicardoClient | None = None, progress: ProgressFn | None = None):
        self.client = client or RicardoClient()
        self.progress = progress or (lambda msg: log.info(msg))
        # runs that wait while a child category is crawled; a page stored for the child is their
        # heartbeat too, else a parent looks stale (and resumable) after stale_run_after seconds
        self._waiting_runs: list[int] = []
        # called after each stored page of a paginated query; the watch loop uses it to run
        # closing passes while a long price sweep is under way
        self.between_pages: Callable[[], None] | None = None

    # -- categories --------------------------------------------------------------------------
    def upsert_categories(
        self, session: Session, nodes: Iterable[CategoryNode], children_known_for: int | None = None
    ) -> None:
        now = utcnow()
        for n in nodes:
            cat = session.get(Category, n.category_id)
            if cat is None:
                cat = Category(id=n.category_id, slug=n.slug)
                session.add(cat)
            cat.name = n.name or cat.name
            cat.slug = n.slug or cat.slug
            if n.parent_id is not None:
                cat.parent_id = n.parent_id
            if n.count is not None:
                cat.item_count = n.count
                cat.counts_updated_at = now
            if children_known_for is not None and cat.id == children_known_for:
                cat.children_known = True

    def refresh_counts(self, session: Session, page: SrpPage) -> None:
        """Every page carries counts for ~all categories; refresh the ones we already know."""
        now = utcnow()
        known = {c.id: c for c in session.scalars(select(Category)).all()}
        for cid, count in page.category_counts.items():
            if cid in known:
                known[cid].item_count = count
                known[cid].counts_updated_at = now

    def sync_categories_from_sitemap(self) -> int:
        """Register every category slug from the sitemaps and attach ricardo's item counts."""
        slugs = self.client.fetch_sitemap_category_slugs()
        page = self.client.fetch_category_page(slugs[0])
        with get_session() as session:
            for slug in slugs:
                cid = int(slug.rsplit("-", 1)[-1])
                cat = session.get(Category, cid)
                if cat is None:
                    session.add(
                        Category(
                            id=cid, slug=slug, item_count=page.category_counts.get(cid), counts_updated_at=utcnow()
                        )
                    )
            self.upsert_categories(session, page.breadcrumbs + page.children, children_known_for=page.category_id)
            self.refresh_counts(session, page)
        return len(slugs)

    def discover_tree(self, root_slug: str) -> int:
        """Fetch page 1 of ``root_slug`` and of every descendant that still has unknown children.
        One request per non-leaf category. Returns the number of categories touched."""
        touched = 0
        queue = [root_slug]
        seen: set[str] = set()
        while queue:
            slug = queue.pop(0)
            if slug in seen:
                continue
            seen.add(slug)
            page = self.client.fetch_category_page(slug)
            touched += 1
            with get_session() as session:
                self.upsert_categories(session, page.breadcrumbs + page.children, children_known_for=page.category_id)
                self.refresh_counts(session, page)
            self.progress(f"{slug}: {len(page.children)} children, {page.total_articles_count} items")
            queue.extend(ch.slug for ch in page.children if (ch.count or 0) > 0)
        return touched

    # -- listings ----------------------------------------------------------------------------
    def _store_page(
        self, session: Session, articles: list[Article], run: ScrapeRun, root_id: int | None, now: datetime
    ) -> None:
        """Upsert one result page. The stored rows of the whole page come from one query; a
        lookup per article costs 60 round trips a page, and each one flushes the rows before it."""
        self._register_leaf_categories(session, articles, root_id)
        ids = {a.id for a in articles}
        rows: dict[str, Listing] = {}
        if ids:
            rows = {r.id: r for r in session.scalars(select(Listing).where(Listing.id.in_(ids)))}
        for a in articles:
            self._upsert_article(session, a, run, now, rows)

    def _upsert_article(
        self, session: Session, a: Article, run: ScrapeRun, now: datetime, rows: dict[str, Listing]
    ) -> None:
        """``rows`` holds the stored listings of the page by id. A new listing is added to it, so
        an article that a page returns twice (promoted and in place) is inserted once."""
        row = rows.get(a.id)
        changed = False
        if row is None:
            row = rows[a.id] = Listing(id=a.id, first_seen_at=now)
            session.add(row)
            run.items_new += 1
            changed = True
        else:
            changed = (
                row.bid_price != a.bid_price
                or row.buy_now_price != a.buy_now_price
                or row.bids_count != a.bids_count
            )
            if changed:
                run.items_changed += 1
        row.title = a.title
        row.category_id = a.category_id
        if not a.is_promo and run.category_id is not None:
            row.source_category_id = run.category_id
        row.seller_id = a.seller_id
        row.condition = a.condition_key
        row.has_auction = a.has_auction
        row.has_buy_now = a.has_buy_now
        row.bid_price = a.bid_price
        row.buy_now_price = a.buy_now_price
        row.bids_count = a.bids_count
        row.current_price = a.current_price
        row.start_date = _naive_utc(a.start_date)
        row.end_date = _naive_utc(a.end_date)
        row.last_seen_at = now
        row.status = "active"
        row.missed_runs = 0
        row.outcome = None
        row.final_price = None
        row.outcome_at = None
        row.outcome_source = None
        if row.enrich_state == "queued" and row.enrich_reason == "verify":
            # it is back, so there is nothing to verify; a crawl had missed it twice
            row.enrich_state = row.enrich_reason = row.enrich_retry_at = None
            row.enrich_error = None
            row.enrich_updated_at = now
        row.is_promo = a.is_promo
        row.image = a.image
        if changed:
            session.add(
                PriceObservation(
                    listing_id=a.id,
                    observed_at=now,
                    bid_price=a.bid_price,
                    buy_now_price=a.buy_now_price,
                    bids_count=a.bids_count,
                    run_id=run.id,
                )
            )
        run.items_seen += 1

    def store_article_detail(self, session: Session, detail: ArticleDetail) -> bool:
        """Write the article-page fields (description HTML, gallery, attributes, offer state) onto
        an existing listing row, verify its outcome if it is closed, and mark it ``done``. Returns
        False when the listing was never crawled, so the row is not there to update; a crawl owns
        the rest of the row and this never fabricates one."""
        row = session.get(Listing, detail.id)
        if row is None:
            return False
        row.description_html = detail.description_html
        row.images = [im.model_dump(exclude_none=True) for im in detail.images]
        row.attributes = detail.attributes
        row.article_status = detail.status
        row.initial_quantity = detail.initial_quantity
        row.remaining_quantity = detail.remaining_quantity
        applied = apply_verified_outcome(
            row, detail.status, detail.sold_quantity, detail.closed_at, detail.last_bid
        )
        if applied and row.outcome == "sold" and row.has_auction and detail.last_bid:
            self._record_final_bid(session, row, detail.last_bid, detail.bids_count)
        self.set_enrich_state(session, detail.id, "done")
        return True

    @staticmethod
    def _record_final_bid(session: Session, row: Listing, last_bid: float, bids_count: int | None) -> None:
        """Put the bid a closed auction sold at on its row and in its price history, when no
        crawl saw it. A reader of the history then sees the last price move too."""
        bids = bids_count if bids_count is not None else row.bids_count
        if row.bid_price == last_bid and row.bids_count == bids:
            return
        row.bid_price = row.current_price = last_bid
        row.bids_count = bids
        session.add(PriceObservation(
            listing_id=row.id, observed_at=utcnow(), bid_price=last_bid,
            buy_now_price=row.buy_now_price, bids_count=bids, run_id=None,
        ))

    def set_enrich_state(self, session: Session, listing_id: str, state: str, error: str | None = None,
                         retry_at: datetime | None = None, reason: str | None = None) -> bool:
        """Record the enrichment lifecycle state (queued | done | failed) so a caller can read it
        back without logs. ``done`` stamps ``enriched_at`` and clears ``enrich_retry_at``; a queued
        row carries ``retry_at``, the time its next attempt is due. ``reason`` (manual | verify)
        replaces the stored one when given. Returns False when there is no such listing row."""
        row = session.get(Listing, listing_id)
        if row is None:
            return False
        now = utcnow()
        if reason is not None:
            row.enrich_reason = reason
        row.enrich_state = state
        row.enrich_error = error
        row.enrich_retry_at = retry_at if state == "queued" else None
        row.enrich_updated_at = now
        if state == "done":
            row.enriched_at = now
        return True

    def _record_enrich_state(self, listing_id: str, state: str, *, error: str | None = None,
                             retry_at: datetime | None = None) -> bool:
        """Persist an enrichment state, retrying a transient database error so a state write from an
        error handler cannot escape and abandon the row."""
        for attempt in range(3):
            try:
                with get_session() as session:
                    return self.set_enrich_state(
                        session, listing_id, state, error=error, retry_at=retry_at
                    )
            except Exception:
                if attempt == 2:
                    log.exception("could not record enrich state %s for listing %s", state, listing_id)
        return False

    def _store_detail(self, detail: ArticleDetail) -> tuple[bool, Exception | None]:
        """Store a fetched article page, retrying a transient database error so a paid solve is
        not thrown away."""
        last: Exception | None = None
        for attempt in range(3):
            try:
                with get_session() as session:
                    return self.store_article_detail(session, detail), None
            except Exception as e:
                last = e
                if attempt == 2:
                    log.exception("could not store article detail %s", detail.id)
        assert last is not None
        return False, last

    def enrich_listing(
        self, listing_id: str, *, lock: threading.Lock | None = None, progress: ProgressFn | None = None
    ) -> None:
        """Fetch one article page and store it, retrying a Cloudflare challenge or rate limit with
        exponential backoff rather than failing at once. ``lock`` serialises each attempt against
        other ricardo jobs (the API passes its scrape lock); it is held only around an attempt, so
        the wait between retries does not block a crawl. Success marks the row ``done``; a terminal
        error, or running out of retries, marks it ``failed``; while a retry waits the row stays
        ``queued`` with the reason in ``enrich_error``."""
        tell = progress or self.progress
        attempts = max(1, settings.enrich_retries + 1)
        hold = lock or contextlib.nullcontext()
        delay = settings.enrich_backoff
        for attempt in range(1, attempts + 1):
            last: Exception | None = None
            retry_after: float | None = None
            with hold:
                try:
                    with get_session() as session:
                        missing = session.get(Listing, listing_id) is None
                    detail = None if missing else self.client.fetch_article_detail(listing_id)
                except _RETRYABLE_ENRICH as e:
                    last, retry_after = e, getattr(e, "retry_after", None)
                except Exception as e:  # a parse error or a layout change will not fix itself
                    self._record_enrich_state(listing_id, "failed", error=f"{type(e).__name__}: {e}")
                    tell(f"enrich {listing_id}: failed, {type(e).__name__}: {e}")
                    return
                else:
                    if missing or detail is None:
                        tell(f"enrich {listing_id}: skipped, no listing row")
                        return
                    stored, error = self._store_detail(detail)
                    if error is not None:
                        message = f"{type(error).__name__}: {error}"
                        self._record_enrich_state(listing_id, "failed", error=message)
                        tell(f"enrich {listing_id}: failed, {message}")
                        return
                    if not stored:
                        tell(f"enrich {listing_id}: skipped, listing row is gone")
                        return
                    tell(f"enrich {listing_id}: stored")
                    return
            if attempt == attempts:
                break
            wait = max(min(delay, settings.enrich_backoff_max), retry_after or 0.0)
            self._record_enrich_state(
                listing_id, "queued",
                error=f"attempt {attempt}/{attempts}: {type(last).__name__}: {last}",
                retry_at=utcnow() + timedelta(seconds=wait),
            )
            tell(
                f"enrich {listing_id}: rate limited ({type(last).__name__}: {last}); "
                f"retry {attempt}/{attempts - 1} in {wait:.0f}s"
            )
            time.sleep(wait)
            delay *= 2
        assert last is not None
        self._record_enrich_state(
            listing_id, "failed",
            error=f"gave up after {attempts} attempts: {type(last).__name__}: {last}",
        )
        tell(f"enrich {listing_id}: gave up after {attempts} attempts, {type(last).__name__}: {last}")

    def _register_leaf_categories(self, session: Session, articles: Iterable[Article], root_id: int | None) -> None:
        """Articles may sit in category ids that appear nowhere else: not in the sitemaps, not in
        ricardo's category counts, not as breadcrumb children (legacy leaves that ricardo still
        assigns listings to). Attach those provisionally to the crawled root so subtree queries
        and close-out include them. Known categories are never re-parented from here: promoted
        listings are shown outside their own category, so an article's category is not proof of
        a tree edge. Promoted articles are skipped for the same reason."""
        if root_id is None:
            return
        cids = {a.category_id for a in articles if not a.is_promo and a.category_id is not None} - {root_id}
        if not cids:
            return
        known = set(session.scalars(select(Category.id).where(Category.id.in_(cids))))
        for cid in cids - known:
            session.add(Category(id=cid, slug=f"unknown-{cid}", parent_id=root_id))

    def _paginate(
        self, slug: str, first: SrpPage, run_id: int, start_page: int = 1, label: str = "", **params: str
    ) -> None:
        max_pages = min(first.backend_page_limit, (first.total_articles_count // first.page_size) + 3)
        n = start_page
        page = first if n == 1 else self.client.fetch_category_page(slug, n, **params)
        slug_label = f"{slug}{label}"
        while True:
            now = utcnow()
            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                assert run is not None
                run.pages_fetched += 1
                run.updated_at = now
                if self._waiting_runs:
                    session.execute(
                        update(ScrapeRun).where(ScrapeRun.id.in_(self._waiting_runs)).values(updated_at=now)
                    )
                self._store_page(session, page.articles, run, first.category_id, now)
            if n % 10 == 0 or not page.articles:
                self.progress(f"{slug_label}: page {n}/{max_pages} ({len(page.articles)} items)")
            if not page.articles or n >= max_pages:
                return
            if self.between_pages is not None:
                self.between_pages()
            n += 1
            page = self.client.fetch_category_page(slug, n, **params)

    # -- slicing -----------------------------------------------------------------------------
    @staticmethod
    def _price_params(lo: float, hi: float) -> dict[str, str]:
        return {"range_filters.price.min": _fmt_price(lo), "range_filters.price.max": _fmt_price(hi)}

    def _crawl_slices(
        self, slug: str, run_id: int, lo: float, hi: float, extra: dict[str, str], depth: int = 0,
        part: bool = False,
    ) -> None:
        """Crawl listings of ``slug`` priced in [lo, hi], splitting the range until each query is
        small enough for stable pagination. Ranges are crawled in ascending order, so when one is
        complete the run records ``hi`` as the price a resume continues from. ``part`` marks a
        call that covers one offer type only, which completes nothing by itself."""
        self._crawl_range(slug, run_id, lo, hi, extra, depth)
        if not part:
            with get_session() as session:
                session.execute(update(ScrapeRun).where(ScrapeRun.id == run_id).values(sliced_to=hi))

    def _crawl_range(
        self, slug: str, run_id: int, lo: float, hi: float, extra: dict[str, str], depth: int
    ) -> None:
        params = {**extra, **self._price_params(lo, hi)}
        first = self.client.fetch_category_page(slug, 1, **params)
        total = first.total_articles_count
        offer = f", {extra['offer_type']}" if "offer_type" in extra else ""
        label = f" [{params['range_filters.price.min']}-{params['range_filters.price.max']} CHF{offer}]"
        if total == 0:
            # an empty slice stores no page, but the request shows that the run is alive
            with get_session() as session:
                session.execute(
                    update(ScrapeRun).where(ScrapeRun.id.in_([run_id, *self._waiting_runs])).values(updated_at=utcnow())
                )
            return
        if total <= settings.max_items_per_query or depth > 40:
            if total > settings.max_items_per_query:
                log.warning("%s%s: %d items cannot be split further; deep pages may be lossy", slug, label, total)
            self.progress(f"{slug}{label}: {total} items")
            self._paginate(slug, first, run_id, label=label, **params)
            return
        if hi - lo < 0.01:  # a single price point is still too big: split by offer type instead
            if "offer_type" in extra:
                self.progress(f"{slug}{label}: {total} items at one price point, paginating anyway")
                self._paginate(slug, first, run_id, label=label, **params)
                return
            for ot in ("auction", "fixed_price"):
                self._crawl_slices(slug, run_id, lo, hi, {**extra, "offer_type": ot}, depth + 1, part=True)
            return
        # geometric midpoint: prices span 0.05 .. 10^8 and are log-distributed
        mid = round((max(lo, 0.05) * hi) ** 0.5, 2)
        if mid <= lo or mid >= hi:
            mid = round((lo + hi) / 2, 2)
        self._crawl_slices(slug, run_id, lo, mid, extra, depth + 1)
        self._crawl_slices(slug, run_id, mid, hi, extra, depth + 1)

    @staticmethod
    def close_expired(session: Session, category_ids: set[int] | None = None) -> int:
        """Mark active listings whose end date has passed as ``ended``. Costs no request, so it
        runs on every full crawl and refresh; ``category_ids`` restricts it to a subtree and to
        listings that a search of the subtree returned."""
        stmt = update(Listing).where(
            Listing.status == "active", Listing.end_date.is_not(None), Listing.end_date <= utcnow()
        )
        if category_ids is not None:
            stmt = stmt.where(Listing.in_categories(category_ids))
        return session.execute(stmt.values(**_ended_values())).rowcount or 0

    def _close_missing(self, session: Session, run: ScrapeRun, category_ids: set[int]) -> None:
        """Called after a complete crawl. Listings of the subtree, or returned by an earlier search
        of it, that the crawl did not see are ``ended`` if their end date has passed; otherwise
        their miss counter grows and they become ``gone`` once it reaches ``gone_after_misses``."""
        now = utcnow()
        base = (Listing.in_categories(category_ids), Listing.status == "active", Listing.last_seen_at < run.started_at)
        ended = session.execute(
            update(Listing)
            .where(*base, Listing.end_date.is_not(None), Listing.end_date <= now)
            .values(**_ended_values())
        ).rowcount
        session.execute(update(Listing).where(*base).values(missed_runs=Listing.missed_runs + 1))
        going = (*base, Listing.missed_runs >= settings.gone_after_misses)
        to_verify = self._verification_candidates(session, going)
        gone = session.execute(update(Listing).where(*going).values(**_gone_values())).rowcount
        if to_verify:
            session.execute(update(Listing).where(Listing.id.in_(to_verify)).values(
                enrich_state="queued", enrich_reason="verify", enrich_error=None,
                enrich_retry_at=None, enrich_updated_at=now,
            ))
        run.items_closed += (ended or 0) + (gone or 0)

    @staticmethod
    def _verification_candidates(session: Session, going: tuple) -> list[str]:
        """Listings about to be flagged ``gone`` whose article page is worth a fetch: a buy-now
        option or an auction at ``verify_price_floor`` or more, and no enrichment already queued
        for them. The auction can have sold early, at a bid no crawl saw."""
        if not settings.verify:
            return []
        floor = settings.verify_price_floor
        return list(session.scalars(select(Listing.id).where(
            *going,
            or_(
                and_(Listing.has_buy_now.is_(True), Listing.buy_now_price >= floor),
                and_(Listing.has_auction.is_(True), Listing.bid_price >= floor),
            ),
            or_(Listing.enrich_state.is_(None), Listing.enrich_state != "queued"),
        )))

    def last_completed_run(self, session: Session, category_id: int) -> ScrapeRun | None:
        """Latest ``done`` run (full or refresh) of a category; None if it was never crawled."""
        return session.scalars(
            select(ScrapeRun)
            .where(ScrapeRun.category_id == category_id, ScrapeRun.status == "done")
            .order_by(ScrapeRun.started_at.desc())
            # first() alone only reads one row of the result; the driver has fetched them all by
            # then, and closing passes add about 150 done runs a day to every watched category
            .limit(1)
        ).first()

    @staticmethod
    def _fail_run(run_id: int, e: BaseException) -> None:
        """Mark a run failed. An error here (the database is what broke) must not hide ``e``."""
        try:
            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                run.status = "failed"
                run.error = f"{type(e).__name__}: {e}" if str(e) else type(e).__name__
                run.finished_at = utcnow()
        except Exception:
            log.exception("could not mark run %s failed", run_id)

    def find_resumable_run(
        self, slug: str, max_age: float | None = None, params: str | None = None
    ) -> ScrapeRun | None:
        """Latest full run of ``slug`` that stopped early: ``failed``, or ``running`` without a
        heartbeat for ``stale_run_after`` seconds (its process was killed and could not say so).
        None when a full run completed after it: that crawl replaced it, and the rest of an old
        run would end as ``done`` with pages it never fetched. With ``max_age``, None too when
        the run started more than that many seconds ago: what it stored then is old by now. With
        ``params`` (see ``ScrapeRun.params``) only a run of that same query counts, so a crawl of
        one offer type is never finished as a crawl of everything, which would count every other
        listing as missed. A run older than the column has no query stored: a resume by hand may
        take it, as before, and an automatic one (``max_age``) does not."""
        same_query = []
        if params is not None:
            same = ScrapeRun.params == params
            same_query = [same if max_age is not None else or_(same, ScrapeRun.params.is_(None))]
        stale_before = utcnow() - timedelta(seconds=settings.stale_run_after)
        heartbeat = func.coalesce(ScrapeRun.updated_at, ScrapeRun.started_at)
        full = (ScrapeRun.slug == slug, ScrapeRun.kind == "full")
        with get_session() as session:
            last_done = session.scalar(select(func.max(ScrapeRun.id)).where(*full, ScrapeRun.status == "done"))
            return session.scalars(
                select(ScrapeRun)
                .where(
                    *full,
                    ScrapeRun.id > (last_done or 0),
                    *([ScrapeRun.started_at >= utcnow() - timedelta(seconds=max_age)] if max_age is not None else []),
                    *same_query,
                    or_(
                        ScrapeRun.status == "failed",
                        and_(ScrapeRun.status == "running", heartbeat < stale_before),
                    ),
                )
                .order_by(ScrapeRun.id.desc())
                .limit(1)
            ).first()

    def crawl_category(
        self, slug: str, resume: bool = False, resume_max_age: float | None = None, **params: str
    ) -> int:
        """Crawl one category (and its subtree). Returns the scrape run id.

        With ``resume=True`` the latest failed or stale run of ``slug`` is continued, keeping its
        original start time so listings seen earlier in that run are not closed as missing: a run
        that paged one query goes on at the page after the last one it stored, and a run that was
        split into price slices at the price it had completed (its page count says nothing about
        where it was, because it adds up the pages of many queries). ``resume_max_age`` limits
        that to a run started at most that many seconds ago."""
        params.setdefault("sort", settings.crawl_sort)
        query = urlencode(sorted(params.items()))
        start_page = 1
        sliced_to: float | None = None
        run_id: int | None = None
        if resume and (prev := self.find_resumable_run(slug, resume_max_age, query)) is not None:
            run_id, sliced_to = prev.id, prev.sliced_to
            start_page = prev.pages_fetched + 1 if sliced_to is None else 1
            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                run.status, run.error, run.finished_at = "running", None, None
                run.updated_at = utcnow()  # alive again: not stale, so no second resume takes it
            where = f"page {start_page}" if sliced_to is None else f"{_fmt_price(sliced_to)} CHF"
            self.progress(f"{slug}: resuming run {run_id} at {where}")
        if run_id is None:
            with get_session() as session:
                run = ScrapeRun(slug=slug, started_at=utcnow(), params=query)
                session.add(run)
                session.flush()
                run_id = run.id
        try:
            first = self.client.fetch_category_page(slug, 1, **params)
            cid = first.category_id
            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                run.category_id = cid
                run.reported_total = first.total_articles_count
                self.upsert_categories(session, first.breadcrumbs + first.children, children_known_for=cid)
                self.refresh_counts(session, first)
            capacity = first.page_size * first.backend_page_limit
            self.progress(f"{slug}: {first.total_articles_count} items reported")
            if sliced_to is not None:
                self._crawl_slices(slug, run_id, sliced_to, settings.price_ceiling, dict(params))
            elif first.total_articles_count <= settings.max_items_per_query or start_page > 1:
                # small enough for stable pagination in one query (resume keeps the original plan)
                self._paginate(slug, first, run_id, start_page=start_page, **params)
            elif first.total_articles_count <= capacity or not first.children:
                if first.total_articles_count > capacity:
                    log.warning("%s exceeds backend capacity and has no children; results truncated", slug)
                with get_session() as session:  # from here on a resume goes by price, not by page
                    session.execute(update(ScrapeRun).where(ScrapeRun.id == run_id).values(sliced_to=0.0))
                self._crawl_slices(slug, run_id, 0.0, settings.price_ceiling, dict(params))
            else:
                # Too big for one query: walk the children instead. Each child gets its own run.
                self._waiting_runs.append(run_id)
                try:
                    for child in first.children:
                        if (child.count or 0) == 0:
                            continue
                        self.crawl_category(child.slug, **params)
                finally:
                    self._waiting_runs.pop()
            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                filtered = any(k not in ("sort",) for k in params)
                if cid is not None and not filtered:  # only a complete, unfiltered crawl can prove absence
                    subtree = subtree_ids(session, cid)
                    self.close_expired(session, subtree)
                    self._close_missing(session, run, subtree)
                    cat = session.get(Category, cid)
                    if cat:
                        cat.last_scraped_at = utcnow()
                run.status = "done"
                run.finished_at = utcnow()
                self.progress(
                    f"{slug}: done. pages={run.pages_fetched} seen={run.items_seen} new={run.items_new} "
                    f"changed={run.items_changed} closed={run.items_closed}"
                )
        except BaseException as e:  # Ctrl-C too, or the row says "running" forever
            self._fail_run(run_id, e)
            raise
        return run_id

    # -- incremental refresh -------------------------------------------------------------------
    def _walk(
        self,
        slug: str,
        run_id: int,
        label: str,
        stop: Callable[[SrpPage], bool],
        first: SrpPage | None = None,
        **params: str,
    ) -> None:
        """Page through ``slug`` with ``params`` and upsert, until ``stop(page)`` says the rest of
        the order cannot contain anything we want, the page is empty, or ``refresh_max_pages``."""
        n = 1
        page = first if first is not None else self.client.fetch_category_page(slug, 1, **params)
        while True:
            now = utcnow()
            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                assert run is not None
                run.pages_fetched += 1
                run.updated_at = now
                self._store_page(session, page.articles, run, page.category_id, now)
            self.progress(f"{slug}{label}: page {n} ({len(page.articles)} items)")
            if not page.articles or stop(page) or n >= settings.refresh_max_pages:
                return
            n += 1
            page = self.client.fetch_category_page(slug, n, **params)

    def refresh_category(self, slug: str, since: datetime | None = None, horizon: float | None = None) -> int:
        """Fetch only what can have changed since the previous run of ``slug``: listings that
        started after it (``sort=newest``) and auctions ending within ``horizon`` seconds
        (``sort=close_to_end``). Also flags expired listings ``ended``. Never flags ``gone``:
        that needs a full ``crawl_category``, which is also what runs when the category has no
        completed run yet. Returns the scrape run id."""
        horizon = settings.refresh_horizon if horizon is None else horizon
        first = self.client.fetch_category_page(slug, 1, sort="newest")
        cid = first.category_id
        with get_session() as session:
            prev = self.last_completed_run(session, cid) if cid is not None else None
        if since is None and prev is None:
            self.progress(f"{slug}: never crawled, doing a full crawl instead of a refresh")
            return self.crawl_category(slug)
        since = _naive_utc(since) if since is not None else prev.started_at
        # a listing that started while the previous run was already past page 1 was missed by it,
        # so "new" means started after that run *began*, minus a little clock slack
        cutoff = since - timedelta(minutes=1)
        with get_session() as session:
            run = ScrapeRun(
                slug=slug,
                started_at=utcnow(),
                kind="refresh",
                category_id=cid,
                reported_total=first.total_articles_count,
            )
            session.add(run)
            session.flush()
            run_id = run.id
            self.upsert_categories(session, first.breadcrumbs + first.children, children_known_for=cid)
            self.refresh_counts(session, first)
        try:
            self.progress(
                f"{slug}: refresh, {first.total_articles_count} items reported, "
                f"new since {since:%Y-%m-%d %H:%M}, ending within {horizon / 3600:.1f}h"
            )

            def no_new_left(page: SrpPage) -> bool:
                starts = [_naive_utc(a.start_date) for a in page.articles if not a.is_promo and a.start_date]
                return bool(starts) and max(starts) < cutoff

            self._walk(slug, run_id, " [new]", no_new_left, first=first, sort="newest")

            edge = utcnow() + timedelta(seconds=horizon)

            def beyond_horizon(page: SrpPage) -> bool:
                ends = [_naive_utc(a.end_date) for a in page.articles if not a.is_promo and a.end_date]
                return bool(ends) and max(ends) > edge

            self._walk(slug, run_id, " [ending]", beyond_horizon, sort="close_to_end", offer_type="auction")

            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                if cid is not None:
                    run.items_closed = self.close_expired(session, subtree_ids(session, cid))
                run.status = "done"
                run.finished_at = utcnow()
                self.progress(
                    f"{slug}: refresh done. pages={run.pages_fetched} seen={run.items_seen} new={run.items_new} "
                    f"changed={run.items_changed} ended={run.items_closed}"
                )
        except BaseException as e:  # Ctrl-C too, or the row says "running" forever
            self._fail_run(run_id, e)
            raise
        return run_id

    # -- price sweep -----------------------------------------------------------------------------
    def sweep_category(self, slug: str, floor: float | None = None) -> int:
        """Re-fetch every listing of ``slug`` priced at or above ``floor`` CHF, whatever its end
        date, so a price change in the middle of a listing's life (a seller who lowers the start
        or buy-now price) is stored within hours and not at the next full crawl. Also flags
        expired listings ``ended``. Never flags ``gone``: a listing that is missing here may only
        have dropped below the floor, and that drop is seen by the next full crawl. Without
        ``floor`` the category's own floor applies, else the global one. Returns the scrape run id."""
        if floor is None:
            floor = self.category_floor(slug)
        sort = {"sort": settings.crawl_sort}
        params = {**sort, "range_filters.price.min": _fmt_price(floor)}
        first = self.client.fetch_category_page(slug, 1, **params)
        cid = first.category_id
        with get_session() as session:
            run = ScrapeRun(
                slug=slug,
                started_at=utcnow(),
                kind="sweep",
                category_id=cid,
                reported_total=first.total_articles_count,
                params=urlencode(sorted(params.items())),
            )
            session.add(run)
            session.flush()
            run_id = run.id
        try:
            label = f" [sweep >={params['range_filters.price.min']} CHF]"
            self.progress(f"{slug}{label}: {first.total_articles_count} items reported")
            if first.total_articles_count <= settings.max_items_per_query:
                self._paginate(slug, first, run_id, label=label, **params)
            else:  # too deep for stable pagination: price slices from the floor up
                self._crawl_slices(slug, run_id, floor, settings.price_ceiling, sort)
            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                if cid is not None:
                    run.items_closed = self.close_expired(session, subtree_ids(session, cid))
                run.status = "done"
                run.finished_at = utcnow()
                self.progress(
                    f"{slug}: sweep done. pages={run.pages_fetched} seen={run.items_seen} new={run.items_new} "
                    f"changed={run.items_changed} ended={run.items_closed}"
                )
        except BaseException as e:  # Ctrl-C too, or the row says "running" forever
            self._fail_run(run_id, e)
            raise
        return run_id

    # -- closing pass ----------------------------------------------------------------------------
    @staticmethod
    def category_floor(slug: str) -> float:
        """Closing pass floor of ``slug``: its own ``outcome_price_floor`` if set, else the global one."""
        with get_session() as session:
            own = session.scalars(select(Category.outcome_price_floor).where(Category.slug == slug)).first()
        return settings.outcome_price_floor if own is None else own

    def closing_pass(self, slug: str, horizon: float | None = None, floor: float | None = None) -> int:
        """Re-fetch listings of any offer type priced at or above ``floor`` CHF that end within
        ``horizon`` seconds, so their outcome is derived from an observation minutes old rather
        than from the last hourly refresh. Also flags expired listings ``ended``. Never flags
        ``gone``. Without ``floor`` the category's own floor applies, else the global one.
        Returns the scrape run id."""
        horizon = settings.closing_horizon if horizon is None else horizon
        if floor is None:
            floor = self.category_floor(slug)
        params = {"sort": "close_to_end", "range_filters.price.min": _fmt_price(floor)}
        first = self.client.fetch_category_page(slug, 1, **params)
        cid = first.category_id
        with get_session() as session:
            run = ScrapeRun(
                slug=slug,
                started_at=utcnow(),
                kind="closing",
                category_id=cid,
                reported_total=first.total_articles_count,
            )
            session.add(run)
            session.flush()
            run_id = run.id
        try:
            edge = utcnow() + timedelta(seconds=horizon)

            def beyond_horizon(page: SrpPage) -> bool:
                ends = [_naive_utc(a.end_date) for a in page.articles if not a.is_promo and a.end_date]
                return bool(ends) and max(ends) > edge

            self._walk(
                slug,
                run_id,
                f" [closing >={params['range_filters.price.min']} CHF]",
                beyond_horizon,
                first=first,
                **params,
            )
            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                if cid is not None:
                    run.items_closed = self.close_expired(session, subtree_ids(session, cid))
                run.status = "done"
                run.finished_at = utcnow()
                self.progress(
                    f"{slug}: closing pass done. pages={run.pages_fetched} seen={run.items_seen} "
                    f"changed={run.items_changed} ended={run.items_closed}"
                )
        except BaseException as e:  # Ctrl-C too, or the row says "running" forever
            self._fail_run(run_id, e)
            raise
        return run_id
