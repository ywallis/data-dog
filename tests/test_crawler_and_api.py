"""End-to-end without network: a fake client serves the fixture page, then we query the API."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from data_dog.ricardo import parse_srp_html
from data_dog.scraper import Crawler


class FakeClient:
    def __init__(self, html: str):
        self.page = parse_srp_html(html, slug="agrar-forst-bauen-79574")
        self.calls = 0

    def fetch_category_page(self, slug, page=1, **params):
        self.calls += 1
        self.last_params = params
        arts = self.page.articles
        lo, hi = params.get("range_filters.price.min"), params.get("range_filters.price.max")
        if lo is not None:
            arts = [a for a in arts if a.current_price is not None and float(lo) <= a.current_price <= float(hi)]
        if params.get("offer_type") == "auction":
            arts = [a for a in arts if a.has_auction]
        elif params.get("offer_type") == "fixed_price":
            arts = [a for a in arts if a.has_buy_now]
        p = self.page.model_copy(update={"page": page, "articles": arts if page == 1 else [], "total_articles_count": len(arts)})
        return p  # page 2 is always empty -> pagination stops


def _crawl(category_html):
    client = FakeClient(category_html)
    crawler = Crawler(client=client, progress=lambda m: None)
    run_id = crawler.crawl_category("agrar-forst-bauen-79574")
    return client, run_id


def test_crawl_persists_listings_and_observations(tmp_db, category_html):
    from sqlalchemy import func, select

    from data_dog.db import Listing, PriceObservation, ScrapeRun, get_session

    client, run_id = _crawl(category_html)
    assert client.calls == 2
    assert client.last_params == {"sort": "newest"}  # stable order; sort alone still counts as a full crawl
    with get_session() as s:
        run = s.get(ScrapeRun, run_id)
        assert run.status == "done" and run.items_new == 60 and run.pages_fetched == 2
        assert s.scalar(select(func.count()).select_from(Listing)) == 60
        assert s.scalar(select(func.count()).select_from(PriceObservation)) == 60

    # second crawl with identical data: nothing new, nothing changed, no new observations
    crawler = Crawler(client=client, progress=lambda m: None)
    run2 = crawler.crawl_category("agrar-forst-bauen-79574")
    with get_session() as s:
        run = s.get(ScrapeRun, run2)
        assert run.items_new == 0 and run.items_changed == 0
        assert s.scalar(select(func.count()).select_from(PriceObservation)) == 60


def test_large_category_is_split_into_price_slices(tmp_db, category_html, monkeypatch):
    from sqlalchemy import func, select

    from data_dog import config
    from data_dog.db import Listing, ScrapeRun, get_session

    monkeypatch.setattr(config.settings, "max_items_per_query", 12)  # force slicing of the 60-item fixture
    client = FakeClient(category_html)
    run_id = Crawler(client=client, progress=lambda m: None).crawl_category("agrar-forst-bauen-79574")
    with get_session() as s:
        run = s.get(ScrapeRun, run_id)
        assert run.status == "done"
        assert s.scalar(select(func.count()).select_from(Listing)) == 60  # nothing fell between slices
        assert run.items_seen >= 60  # boundary overlaps only add duplicates
    assert client.calls > 10  # probes + slice pages
    seen_ranges = [p for p in [client.last_params] if "range_filters.price.min" in p]
    assert seen_ranges, "slices must use the price range filter"


def test_price_change_adds_observation_and_missing_listing_is_closed(tmp_db, category_html):
    from sqlalchemy import select

    from data_dog.db import Listing, PriceObservation, get_session

    client, _ = _crawl(category_html)
    victim = client.page.articles[0]
    dropped = client.page.articles[1]
    vanished = client.page.articles[2]  # future end date, simply disappears
    bumped = victim.model_copy(update={"bid_price": (victim.bid_price or 0) + 10, "bids_count": victim.bids_count + 1})
    expired = dropped.model_copy(update={"end_date": datetime.now(UTC) - timedelta(days=1)})
    future = vanished.model_copy(update={"end_date": datetime.now(UTC) + timedelta(days=30)})
    rest = client.page.articles[3:]
    crawl = lambda: Crawler(client=client, progress=lambda m: None).crawl_category("agrar-forst-bauen-79574")
    # crawl 2: the dropped listing shows up one last time with an expired end date
    client.page = client.page.model_copy(update={"articles": [bumped, expired, future] + rest})
    crawl()
    # crawl 3: dropped and vanished are both missing
    client.page = client.page.model_copy(update={"articles": [bumped] + rest})
    crawl()
    with get_session() as s:
        obs = s.scalars(select(PriceObservation).where(PriceObservation.listing_id == victim.id)).all()
        assert len(obs) == 2 and obs[-1].bids_count == victim.bids_count + 1
        assert s.get(Listing, dropped.id).status == "ended"  # past end date: closed on the first miss
        v = s.get(Listing, vanished.id)
        assert v.status == "active" and v.missed_runs == 1  # one miss is not proof
        assert s.get(Listing, victim.id).status == "active"
    # crawl 4: vanished missing a second time -> gone
    crawl()
    with get_session() as s:
        v = s.get(Listing, vanished.id)
        assert v.status == "gone" and v.missed_runs == 2
    # crawl 5: it is back -> active again, counter reset
    client.page = client.page.model_copy(update={"articles": [bumped, future] + rest})
    crawl()
    with get_session() as s:
        v = s.get(Listing, vanished.id)
        assert v.status == "active" and v.missed_runs == 0


def test_api_queries(tmp_db, category_html):
    from data_dog.api import create_app

    client, _ = _crawl(category_html)
    api = TestClient(create_app())
    h = api.get("/health").json()
    assert h["ok"] and h["active_listings"] == 60

    # promoted listings may come from outside the crawled subtree and are not attached to it
    known = {79574} | {c.category_id for c in client.page.children}
    in_subtree = sum(1 for a in client.page.articles if not a.is_promo or a.category_id in known)
    r = api.get("/listings", params={"category_id": 79574, "limit": 5, "sort": "price_asc"}).json()
    assert r["total"] == in_subtree and len(r["items"]) == 5
    prices = [i["current_price"] for i in r["items"]]
    assert prices == sorted(prices)
    item = r["items"][0]
    assert item["url"].endswith(f"/a/{item['id']}/")

    hist = api.get(f"/listings/{item['id']}/history").json()
    assert len(hist) == 1

    stats = api.get("/categories/79574/stats").json()
    assert stats["all"]["count"] == in_subtree and stats["all"]["min"] == prices[0]

    auctions = api.get("/listings", params={"type": "auction"}).json()
    assert all(i["has_auction"] for i in auctions["items"])
    assert auctions["price_basis"] == "bid_price" and r["price_basis"] == "current_price"


def test_buy_now_queries_use_buy_now_price(tmp_db, category_html):
    from data_dog.api import create_app

    client, _ = _crawl(category_html)
    api = TestClient(create_app())
    arts = client.page.articles
    hybrids = [a for a in arts if a.has_auction and a.has_buy_now]
    assert hybrids, "fixture should contain auction+buy-now listings"
    cap = max(a.buy_now_price for a in hybrids)  # a limit that every hybrid's buy-now price satisfies

    # every result must satisfy the limit on its *buy-now* price, and nothing that satisfies it may be missing
    r = api.get("/listings", params={"type": "buy_now", "max_price": cap, "sort": "price_asc", "limit": 1000}).json()
    assert r["price_basis"] == "buy_now_price"
    assert all(i["buy_now_price"] <= cap for i in r["items"])
    assert r["total"] == sum(1 for a in arts if a.has_buy_now and a.buy_now_price <= cap)
    bns = [i["buy_now_price"] for i in r["items"]]
    assert bns == sorted(bns)

    # auction queries are priced by bid
    r = api.get("/listings", params={"type": "auction", "sort": "price_desc", "limit": 1000}).json()
    bids = [i["bid_price"] for i in r["items"]]
    assert bids == sorted(bids, reverse=True)

    # stats: hybrids counted in both buckets at their respective prices, once in 'all'
    known = {79574} | {c.category_id for c in client.page.children}
    in_tree = [a for a in arts if not a.is_promo or a.category_id in known]
    st = api.get("/categories/79574/stats").json()
    assert st["hybrid_count"] == sum(1 for a in in_tree if a.has_auction and a.has_buy_now)
    assert st["auction"]["count"] + st["buy_now"]["count"] == st["all"]["count"] + st["hybrid_count"]
    assert st["buy_now"]["min"] == min(a.buy_now_price for a in in_tree if a.has_buy_now)
    assert st["auction"]["max"] == max(a.bid_price for a in in_tree if a.has_auction)

    cats = api.get("/categories", params={"parent_id": 79574}).json()
    assert len(cats) > 10

    assert api.get("/listings/does-not-exist").status_code == 404


def test_new_since_filters(tmp_db, category_html):
    from datetime import timedelta

    from data_dog.api import create_app

    client, _ = _crawl(category_html)
    api = TestClient(create_app())
    starts = sorted(a.start_date for a in client.page.articles if a.start_date)
    cutoff = starts[len(starts) // 2]
    expected = sum(1 for a in client.page.articles if a.start_date and a.start_date >= cutoff)
    r = api.get("/listings", params={"started_after": cutoff.replace(tzinfo=None).isoformat(), "status": "any"}).json()
    assert r["total"] == expected
    assert all(i["start_date"] >= cutoff.replace(tzinfo=None).isoformat() for i in r["items"])

    first_seen = api.get(f"/listings/{client.page.articles[0].id}").json()["first_seen_at"]
    just_before = (datetime.fromisoformat(first_seen) - timedelta(seconds=1)).isoformat()
    just_after = (datetime.fromisoformat(first_seen) + timedelta(hours=1)).isoformat()
    assert api.get("/listings", params={"first_seen_after": just_before, "status": "any"}).json()["total"] == 60
    assert api.get("/listings", params={"first_seen_after": just_after, "status": "any"}).json()["total"] == 0
