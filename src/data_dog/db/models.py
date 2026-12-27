"""Storage schema.

* ``categories``          the ricardo category tree, with the item counts ricardo reports.
* ``listings``            current state of every listing we have seen (one row per ricardo id).
* ``listing_details``     free-form details agents and users add to a listing, checked against the
                          ``detail_schema`` of its category when one applies.
* ``price_observations``  append-only history; a row is written when a listing is first seen and
                          whenever its bid / buy-now price or bid count changes.
* ``scrape_runs``         one row per crawl of a category, for monitoring and staleness checks.
* ``api_requests``        one row per HTTP request the API served, for the dashboard's traffic view.
* ``watch_config``        the watch loop the API runs (one row), so it resumes after a restart.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    cast,
    literal,
    or_,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


JSONType = JSON().with_variant(JSONB(), "postgresql")


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str | None] = mapped_column(String)
    slug: Mapped[str] = mapped_column(String, unique=True, index=True)
    parent_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id"), index=True)
    # item count as reported by ricardo (includes sub-categories)
    item_count: Mapped[int | None] = mapped_column(Integer)
    counts_updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_scraped_at: Mapped[datetime | None] = mapped_column(DateTime)
    # True once we have fetched this category's page and therefore know its direct children
    children_known: Mapped[bool] = mapped_column(Boolean, default=False)
    # closing pass floor in CHF for this category; NULL means settings.outcome_price_floor
    outcome_price_floor: Mapped[float | None] = mapped_column(Float)
    # JSON Schema that listing details must match in this category and its subtree, unless a
    # closer category has its own; NULL means details here are not checked
    detail_schema: Mapped[dict | bool | None] = mapped_column(JSONType)


def subtree_ids(session, root_id: int) -> set[int]:
    """root_id and every descendant id. UNION (not UNION ALL) stops a parent_id cycle."""
    anchor = select(cast(literal(root_id), Integer).label("id")).cte("subtree", recursive=True)
    subtree = anchor.union(select(Category.id).where(Category.parent_id == anchor.c.id))
    return set(session.scalars(select(subtree.c.id)).all())


class Listing(Base):
    __tablename__ = "listings"

    id: Mapped[str] = mapped_column(String, primary_key=True)  # ricardo article id
    title: Mapped[str] = mapped_column(Text)
    category_id: Mapped[int] = mapped_column(Integer, index=True)
    # root category of the watched search that last returned this listing (promoted placements
    # excepted). Ricardo files many listings under categories outside the searched tree, e.g. the
    # edelmetall-muenzen search returns mostly alle-muenzen listings, so close-out goes by this too.
    source_category_id: Mapped[int | None] = mapped_column(Integer, index=True)
    seller_id: Mapped[str | None] = mapped_column(String)
    condition: Mapped[str | None] = mapped_column(String)
    has_auction: Mapped[bool] = mapped_column(Boolean, default=False)
    has_buy_now: Mapped[bool] = mapped_column(Boolean, default=False)
    bid_price: Mapped[float | None] = mapped_column(Float)
    buy_now_price: Mapped[float | None] = mapped_column(Float)
    bids_count: Mapped[int] = mapped_column(Integer, default=0)
    # bid_price for auctions, else buy_now_price; denormalised so the API can filter/sort on it
    current_price: Mapped[float | None] = mapped_column(Float, index=True)
    start_date: Mapped[datetime | None] = mapped_column(DateTime)
    end_date: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    # active: seen in a recent crawl of its category (missed_runs tells how recent)
    # ended: not seen any more and end_date has passed
    # gone:  missed in `gone_after_misses` consecutive crawls although end_date is in the future
    #        (bought now / withdrawn); flips back to active if it is ever seen again
    status: Mapped[str] = mapped_column(String, default="active", index=True)
    # consecutive complete crawls of its category that did not see this listing; 0 when seen
    missed_runs: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    # Set when the listing leaves ``active``, derived from the last observation, cleared if it is
    # seen again (outcome_source=inferred). A verification replaces it with what the article page
    # says (outcome_source=verified, see ``Crawler.store_article_detail``):
    #   sold       ended auction with at least one bid (final_price = last bid seen), or a listing
    #              with a buy-now option that vanished before its end date (final_price = buy-now)
    #   unsold     reached its end date without a bid / without being bought
    #   withdrawn  auction without buy-now option that vanished before its end date
    #   banned     ricardo removed the listing for breaching its terms of service
    # outcome_at is the end date for ended listings; for gone ones it is the last time the listing
    # was seen, i.e. a lower bound for when it left.
    outcome: Mapped[str | None] = mapped_column(String, index=True)
    final_price: Mapped[float | None] = mapped_column(Float)
    outcome_at: Mapped[datetime | None] = mapped_column(DateTime)
    # inferred: derived from the last search observation; verified: read from the article page
    outcome_source: Mapped[str | None] = mapped_column(String, index=True)
    # offer state from the latest article-page fetch: PUBLISHED, CLOSED, DELETED or BANISHED, and the units
    # offered and still for sale (initial - remaining units were sold)
    article_status: Mapped[str | None] = mapped_column(String)
    initial_quantity: Mapped[int | None] = mapped_column(Integer)
    remaining_quantity: Mapped[int | None] = mapped_column(Integer)
    is_promo: Mapped[bool] = mapped_column(Boolean, default=False)
    image: Mapped[str | None] = mapped_column(Text)
    description_html: Mapped[str | None] = mapped_column(Text)
    images: Mapped[list | None] = mapped_column(JSONType)
    attributes: Mapped[list | None] = mapped_column(JSONType)
    # enrichment lifecycle, so a caller can tell "queued" from "failed" from "done" without logs:
    #   NULL     never requested
    #   queued   a solve is waiting on the lock or running (set when the job is accepted)
    #   done     the article page was fetched and stored (enriched_at is set)
    #   failed   the solve raised, usually a challenge or a rate limit (enrich_error says why)
    enrich_state: Mapped[str | None] = mapped_column(String, index=True)
    # why the article page is fetched: manual (POST /enrich, data-dog enrich) or verify (queued by
    # a crawl when a listing with a buy-now option vanished early, to learn whether it sold)
    enrich_reason: Mapped[str | None] = mapped_column(String)
    enriched_at: Mapped[datetime | None] = mapped_column(DateTime)
    enrich_error: Mapped[str | None] = mapped_column(Text)
    # while queued, the time the next attempt is due; a sweep re-queues a row left queued (a
    # restart mid-backoff) once this passes, so an interrupted retry is not lost
    enrich_retry_at: Mapped[datetime | None] = mapped_column(DateTime)
    # last change of enrich_state or enrich_error, so the dashboard lists enrichments newest first
    enrich_updated_at: Mapped[datetime | None] = mapped_column(DateTime)

    observations: Mapped[list[PriceObservation]] = relationship(back_populates="listing", cascade="all, delete-orphan")
    details: Mapped[list[ListingDetail]] = relationship(back_populates="listing", cascade="all, delete-orphan")

    @classmethod
    def in_categories(cls, category_ids: set[int]):
        """Listings filed under one of ``category_ids`` or returned by a search of one of them."""
        return or_(cls.category_id.in_(category_ids), cls.source_category_id.in_(category_ids))

    @property
    def url(self) -> str:
        return f"https://www.ricardo.ch/de/a/{self.id}/"


Index("ix_listings_category_status", Listing.category_id, Listing.status)


class ListingDetail(Base):
    """One set of details an agent or a user added to a listing. Rows are never merged: a later
    entry by the same author sits next to the earlier one, so nobody overwrites anybody."""

    __tablename__ = "listing_details"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    listing_id: Mapped[str] = mapped_column(ForeignKey("listings.id", ondelete="CASCADE"), index=True)
    # who wrote it, e.g. an agent name or a user handle; free text, not authenticated
    author: Mapped[str] = mapped_column(String)
    data: Mapped[dict] = mapped_column(JSONType)
    # category whose detail_schema checked ``data`` at write time; NULL when no schema applied
    schema_category_id: Mapped[int | None] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime, index=True)

    listing: Mapped[Listing] = relationship(back_populates="details")


class PriceObservation(Base):
    __tablename__ = "price_observations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    listing_id: Mapped[str] = mapped_column(ForeignKey("listings.id", ondelete="CASCADE"), index=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    bid_price: Mapped[float | None] = mapped_column(Float)
    buy_now_price: Mapped[float | None] = mapped_column(Float)
    bids_count: Mapped[int] = mapped_column(Integer, default=0)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("scrape_runs.id"))

    listing: Mapped[Listing] = relationship(back_populates="observations")


class ScrapeRun(Base):
    __tablename__ = "scrape_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    category_id: Mapped[int | None] = mapped_column(Integer, index=True)
    slug: Mapped[str] = mapped_column(String)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)
    # heartbeat: set on every stored page. A running row whose process died keeps status
    # "running" forever; a stale updated_at is how the dashboard tells the two apart.
    updated_at: Mapped[datetime | None] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String, default="running")  # running | done | failed
    # full: every listing of the subtree was fetched (may close missing ones)
    # refresh: only new and soon-ending listings were fetched (never flags gone)
    # closing: only listings above the category's outcome price floor ending within minutes (never flags gone)
    # sweep: every listing above the category's outcome price floor, to catch price changes (never flags gone)
    kind: Mapped[str] = mapped_column(String, default="full", server_default="full")
    pages_fetched: Mapped[int] = mapped_column(Integer, default=0)
    # set when a full crawl is split into price slices: every listing priced up to this many CHF
    # is stored, so a resume continues from this price. NULL for a crawl that pages one query.
    sliced_to: Mapped[float | None] = mapped_column(Float)
    # the query of a full crawl (sort order and filters, url-encoded, sorted by key), so a resume
    # continues a run only with the query that started it. NULL for runs older than the column.
    params: Mapped[str | None] = mapped_column(Text)
    items_seen: Mapped[int] = mapped_column(Integer, default=0)
    items_new: Mapped[int] = mapped_column(Integer, default=0)
    items_changed: Mapped[int] = mapped_column(Integer, default=0)
    items_closed: Mapped[int] = mapped_column(Integer, default=0)
    reported_total: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str | None] = mapped_column(Text)


class ApiRequest(Base):
    """One HTTP request served by the API. The dashboard's own calls are not recorded."""

    __tablename__ = "api_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(DateTime, index=True)
    method: Mapped[str] = mapped_column(String)
    # route template (``/listings/{listing_id}``) so requests group per endpoint; the raw path
    # for requests no route matched (404s)
    route: Mapped[str] = mapped_column(String, index=True)
    path: Mapped[str] = mapped_column(Text)
    query: Mapped[str | None] = mapped_column(Text)
    status_code: Mapped[int] = mapped_column(Integer)
    duration_ms: Mapped[float] = mapped_column(Float)
    client: Mapped[str | None] = mapped_column(String)
    user_agent: Mapped[str | None] = mapped_column(Text)


class WatchConfigRow(Base):
    """The watch loop started from the dashboard. One row (id 1); ``enabled`` is what makes
    ``data-dog serve`` start it again after a restart. ``data-dog watch`` does not use it."""

    __tablename__ = "watch_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slugs: Mapped[list] = mapped_column(JSONType)
    every: Mapped[int] = mapped_column(Integer)
    full_every: Mapped[int] = mapped_column(Integer)
    closing_every: Mapped[int] = mapped_column(Integer)
    full_at: Mapped[str | None] = mapped_column(String)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime)
