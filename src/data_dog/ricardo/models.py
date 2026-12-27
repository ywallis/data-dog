"""Typed views of the data ricardo.ch embeds in a category / search results page."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class Article(BaseModel):
    """One listing card as it appears in the search result payload."""

    model_config = ConfigDict(extra="ignore")

    id: str
    title: str
    category_id: int = Field(alias="categoryId")
    seller_id: str | None = Field(default=None, alias="sellerId")
    condition_key: str | None = Field(default=None, alias="conditionKey")
    has_auction: bool = Field(default=False, alias="hasAuction")
    has_buy_now: bool = Field(default=False, alias="hasBuyNow")
    bid_price: float | None = Field(default=None, alias="bidPrice")
    buy_now_price: float | None = Field(default=None, alias="buyNowPrice")
    bids_count: int = Field(default=0, alias="bidsCount")
    is_promo: bool = Field(default=False, alias="isPromo")
    start_date: datetime | None = Field(default=None, alias="startDate")
    end_date: datetime | None = Field(default=None, alias="endDate")
    image: str | None = None

    @property
    def current_price(self) -> float | None:
        """Price an agent should compare on: the running bid for auctions, else the fixed price."""
        if self.has_auction and self.bid_price is not None:
            return self.bid_price
        return self.buy_now_price


class CategoryNode(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    category_id: int = Field(alias="categoryId")
    name: str
    slug: str
    parent_id: int | None = None
    count: int | None = None


class SrpPage(BaseModel):
    """Everything we keep from one search-results page."""

    slug: str
    page: int
    page_size: int
    backend_page_limit: int
    total_articles_count: int
    articles: list[Article]
    # ancestors of the requested category, root first; each with its direct children
    breadcrumbs: list[CategoryNode]
    children: list[CategoryNode]
    # item counts for (nearly) every category on the site, keyed by category id
    category_counts: dict[int, int]

    @property
    def category_id(self) -> int | None:
        """Id of the requested category. Now and then ricardo serves a page without breadcrumbs
        (14 of 92,000 closing passes on the live database); a category slug ends in its id, so
        that is the fallback. Without it such a page made a refresh believe that the category
        was never crawled, and a full crawl finish without closing anything."""
        if self.breadcrumbs:
            return self.breadcrumbs[-1].category_id
        tail = self.slug.rsplit("-", 1)[-1]
        return int(tail) if tail.isascii() and tail.isdigit() else None


class ArticleImage(BaseModel):
    """One gallery image of an article page, at the three sizes ricardo's CDN serves:
    ``url`` (t_1000x750), ``preview_url`` (t_100x75) and ``big_size_url`` (t_1800x1350)."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)

    url: str
    preview_url: str | None = Field(default=None, alias="previewUrl")
    big_size_url: str | None = Field(default=None, alias="bigSizeUrl")
    max_size: int | None = Field(default=None, alias="maxSize")


class ArticleDetail(BaseModel):
    """What an article (item detail) page adds over the search-result card (``parse_article_html``).
    Only the parts worth persisting are kept; the page also carries the seller score,
    view/watchlist counts, shipping and location.

    The offer state tells how a listing closed, which the search results cannot: ``status`` is
    ``PUBLISHED`` while it runs, ``CLOSED`` once it ended or sold out, ``DELETED`` when the seller
    withdrew it, ``BANISHED`` when ricardo removed it for breaching its terms of service.
    ``initial_quantity - remaining_quantity`` units were sold, and ``closed_at`` (the offer's end
    date) moves to the moment the listing closed early. For an auction ``last_bid`` is the highest
    bid in CHF (None without a bid) and ``bids_count`` the number of bids: the price it sold at
    once it is closed. A seller can lower the start price and sell early, so ``last_bid`` can be
    below every price a crawl saw."""

    model_config = ConfigDict(extra="ignore")

    id: str
    description_html: str | None = None
    images: list[ArticleImage] = []
    attributes: list[dict[str, Any]] = []
    status: str | None = None
    offer_type: str | None = None
    initial_quantity: int | None = None
    remaining_quantity: int | None = None
    closed_at: datetime | None = None
    bids_count: int | None = None
    last_bid: float | None = None

    @property
    def sold_quantity(self) -> int | None:
        if self.initial_quantity is None or self.remaining_quantity is None:
            return None
        return max(0, self.initial_quantity - self.remaining_quantity)
