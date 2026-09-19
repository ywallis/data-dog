"""Typed views of the data ricardo.ch embeds in a category / search results page."""

from __future__ import annotations

from datetime import datetime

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
        return self.breadcrumbs[-1].category_id if self.breadcrumbs else None
