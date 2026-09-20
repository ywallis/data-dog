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
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import UTC, datetime

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ..config import settings
from ..db import Category, Listing, PriceObservation, ScrapeRun, get_session
from ..ricardo import Article, CategoryNode, RicardoClient, SrpPage

log = logging.getLogger(__name__)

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


class Crawler:
    def __init__(self, client: RicardoClient | None = None, progress: ProgressFn | None = None):
        self.client = client or RicardoClient()
        self.progress = progress or (lambda msg: log.info(msg))

    # -- categories --------------------------------------------------------------------------
    def upsert_categories(self, session: Session, nodes: Iterable[CategoryNode], children_known_for: int | None = None) -> None:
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
                    session.add(Category(id=cid, slug=slug, item_count=page.category_counts.get(cid), counts_updated_at=utcnow()))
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
    def _upsert_article(self, session: Session, a: Article, run: ScrapeRun, now: datetime) -> None:
        row = session.get(Listing, a.id)
        changed = False
        if row is None:
            row = Listing(id=a.id, first_seen_at=now)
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

    def _register_leaf_categories(self, session: Session, articles: Iterable[Article], root_id: int | None) -> None:
        """Articles may sit in category ids that appear nowhere else: not in the sitemaps, not in
        ricardo's category counts, not as breadcrumb children (legacy leaves that ricardo still
        assigns listings to). Attach those provisionally to the crawled root so subtree queries
        and close-out include them. Known categories are never re-parented from here: promoted
        listings are shown outside their own category, so an article's category is not proof of
        a tree edge. Promoted articles are skipped for the same reason."""
        if root_id is None:
            return
        for cid in {a.category_id for a in articles if not a.is_promo}:
            if cid != root_id and session.get(Category, cid) is None:
                session.add(Category(id=cid, slug=f"unknown-{cid}", parent_id=root_id))

    def _paginate(self, slug: str, first: SrpPage, run_id: int, start_page: int = 1, label: str = "", **params: str) -> None:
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
                self._register_leaf_categories(session, page.articles, first.category_id)
                for a in page.articles:
                    self._upsert_article(session, a, run, now)
            if n % 10 == 0 or not page.articles:
                self.progress(f"{slug_label}: page {n}/{max_pages} ({len(page.articles)} items)")
            if not page.articles or n >= max_pages:
                return
            n += 1
            page = self.client.fetch_category_page(slug, n, **params)

    # -- slicing -----------------------------------------------------------------------------
    @staticmethod
    def _price_params(lo: float, hi: float) -> dict[str, str]:
        fmt = lambda x: f"{x:.2f}".rstrip("0").rstrip(".")
        return {"range_filters.price.min": fmt(lo), "range_filters.price.max": fmt(hi)}

    def _crawl_slices(self, slug: str, run_id: int, lo: float, hi: float, extra: dict[str, str], depth: int = 0) -> None:
        """Crawl listings of ``slug`` priced in [lo, hi], splitting the range until each query is
        small enough for stable pagination."""
        params = {**extra, **self._price_params(lo, hi)}
        first = self.client.fetch_category_page(slug, 1, **params)
        total = first.total_articles_count
        label = f" [{params['range_filters.price.min']}-{params['range_filters.price.max']} CHF" + (f", {extra['offer_type']}" if "offer_type" in extra else "") + "]"
        if total == 0:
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
                self._crawl_slices(slug, run_id, lo, hi, {**extra, "offer_type": ot}, depth + 1)
            return
        # geometric midpoint: prices span 0.05 .. 10^8 and are log-distributed
        mid = round((max(lo, 0.05) * hi) ** 0.5, 2)
        if mid <= lo or mid >= hi:
            mid = round((lo + hi) / 2, 2)
        self._crawl_slices(slug, run_id, lo, mid, extra, depth + 1)
        self._crawl_slices(slug, run_id, mid, hi, extra, depth + 1)

    def _subtree_ids(self, session: Session, root_id: int) -> set[int]:
        ids = {root_id}
        frontier = [root_id]
        while frontier:
            rows = session.scalars(select(Category.id).where(Category.parent_id.in_(frontier))).all()
            frontier = [r for r in rows if r not in ids]
            ids.update(frontier)
        return ids

    def _close_missing(self, session: Session, run: ScrapeRun, category_ids: set[int]) -> None:
        """Called after a complete crawl. Listings of the subtree that the crawl did not see are
        ``ended`` if their end date has passed; otherwise their miss counter grows and they become
        ``gone`` once it reaches ``gone_after_misses``."""
        now = utcnow()
        base = (Listing.category_id.in_(category_ids), Listing.status == "active", Listing.last_seen_at < run.started_at)
        ended = session.execute(
            update(Listing).where(*base, Listing.end_date.is_not(None), Listing.end_date <= now).values(status="ended")
        ).rowcount
        session.execute(update(Listing).where(*base).values(missed_runs=Listing.missed_runs + 1))
        gone = session.execute(
            update(Listing).where(*base, Listing.missed_runs >= settings.gone_after_misses).values(status="gone")
        ).rowcount
        run.items_closed += (ended or 0) + (gone or 0)

    def find_resumable_run(self, slug: str) -> ScrapeRun | None:
        with get_session() as session:
            return session.scalars(
                select(ScrapeRun).where(ScrapeRun.slug == slug, ScrapeRun.status == "failed").order_by(ScrapeRun.id.desc())
            ).first()

    def crawl_category(self, slug: str, resume: bool = False, **params: str) -> int:
        """Crawl one category (and its subtree). Returns the scrape run id.

        With ``resume=True`` the latest failed run of ``slug`` is continued from the page after the
        last one it stored, keeping its original start time so listings seen earlier in that run
        are not closed as missing."""
        start_page = 1
        run_id: int | None = None
        if resume and (prev := self.find_resumable_run(slug)) is not None:
            run_id, start_page = prev.id, prev.pages_fetched + 1
            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                run.status, run.error, run.finished_at = "running", None, None
            self.progress(f"{slug}: resuming run {run_id} at page {start_page}")
        if run_id is None:
            with get_session() as session:
                run = ScrapeRun(slug=slug, started_at=utcnow())
                session.add(run)
                session.flush()
                run_id = run.id
        params.setdefault("sort", settings.crawl_sort)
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
            if first.total_articles_count <= settings.max_items_per_query or start_page > 1:
                # small enough for stable pagination in one query (resume keeps the original plan)
                self._paginate(slug, first, run_id, start_page=start_page, **params)
            elif first.total_articles_count <= capacity or not first.children:
                if first.total_articles_count > capacity:
                    log.warning("%s exceeds backend capacity and has no children; results truncated", slug)
                self._crawl_slices(slug, run_id, 0.0, settings.price_ceiling, dict(params))
            else:
                # Too big for one query: walk the children instead. Each child gets its own run.
                for child in first.children:
                    if (child.count or 0) == 0:
                        continue
                    self.crawl_category(child.slug, **params)
                with get_session() as session:  # still record this run as done
                    run = session.get(ScrapeRun, run_id)
            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                filtered = any(k not in ("sort",) for k in params)
                if cid is not None and not filtered:  # only a complete, unfiltered crawl can prove absence
                    self._close_missing(session, run, self._subtree_ids(session, cid))
                    cat = session.get(Category, cid)
                    if cat:
                        cat.last_scraped_at = utcnow()
                run.status = "done"
                run.finished_at = utcnow()
                self.progress(
                    f"{slug}: done. pages={run.pages_fetched} seen={run.items_seen} new={run.items_new} "
                    f"changed={run.items_changed} closed={run.items_closed}"
                )
        except Exception as e:
            with get_session() as session:
                run = session.get(ScrapeRun, run_id)
                run.status = "failed"
                run.error = f"{type(e).__name__}: {e}"
                run.finished_at = utcnow()
            raise
        return run_id
