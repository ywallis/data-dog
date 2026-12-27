"""End-to-end without network: a fake client serves the fixture page, then we query the API."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from data_dog.ricardo import parse_srp_html
from data_dog.scraper import Crawler


def _shift_end_dates(page):
    """The fixture page is a snapshot; its listings have long ended. Move every end date so the
    earliest is a day from now, otherwise the expired sweep closes them on the first crawl."""
    ends = [a.end_date for a in page.articles if a.end_date]
    delta = (datetime.now(UTC) + timedelta(days=1)) - min(ends)
    return page.model_copy(
        update={
            "articles": [
                a.model_copy(update={"end_date": a.end_date + delta}) if a.end_date else a
                for a in page.articles
            ]
        }
    )


class FakeClient:
    def __init__(self, html: str):
        self.page = _shift_end_dates(parse_srp_html(html, slug="agrar-forst-bauen-79574"))
        self.calls = 0

    def fetch_category_page(self, slug, page=1, **params):
        self.calls += 1
        self.last_params = params
        arts = self.page.articles
        lo, hi = params.get("range_filters.price.min"), params.get("range_filters.price.max")
        if lo is not None:
            arts = [
                a
                for a in arts
                if a.current_price is not None and float(lo) <= a.current_price <= float(hi or "inf")
            ]
        if params.get("offer_type") == "auction":
            arts = [a for a in arts if a.has_auction]
        elif params.get("offer_type") == "fixed_price":
            arts = [a for a in arts if a.has_buy_now]
        p = self.page.model_copy(
            update={"page": page, "articles": arts if page == 1 else [], "total_articles_count": len(arts)}
        )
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


def test_sweep_stores_a_price_drop_above_the_floor_and_closes_nothing(tmp_db, category_html, monkeypatch):
    from sqlalchemy import select

    from data_dog import config
    from data_dog.db import Listing, PriceObservation, ScrapeRun, get_session

    client, _ = _crawl(category_html)
    priced = sorted((a for a in client.page.articles if a.current_price), key=lambda a: a.current_price)
    dear, floor = priced[-1], priced[len(priced) // 2].current_price
    field = "bid_price" if dear.has_auction and dear.bid_price is not None else "buy_now_price"
    dropped = dear.model_copy(update={field: round(dear.current_price * 0.9, 2)})
    assert dropped.current_price > floor
    client.page = client.page.model_copy(
        update={"articles": [dropped if a.id == dear.id else a for a in client.page.articles]}
    )
    crawler = Crawler(client=client, progress=lambda m: None)
    pages: list[int] = []
    crawler.between_pages = lambda: pages.append(1)
    for limit in (6000, 3):  # one query, then price slices from the floor up
        monkeypatch.setattr(config.settings, "max_items_per_query", limit)
        run_id = crawler.sweep_category("agrar-forst-bauen-79574", floor=floor)
        assert float(client.last_params["range_filters.price.min"]) >= floor
        with get_session() as s:
            run = s.get(ScrapeRun, run_id)
            assert (run.kind, run.status) == ("sweep", "done")
            assert 0 < run.items_seen < 60 and run.items_closed == 0
            assert s.get(Listing, dear.id).current_price == dropped.current_price
            prices = s.scalars(
                select(getattr(PriceObservation, field))
                .where(PriceObservation.listing_id == dear.id).order_by(PriceObservation.id)
            ).all()
            assert prices == [dear.current_price, dropped.current_price]
            # the listings below the floor were not fetched, and none of them counts as missed
            assert s.scalar(select(Listing.id).where(Listing.status != "active").limit(1)) is None
            assert s.scalar(select(Listing.id).where(Listing.missed_runs > 0).limit(1)) is None
    assert pages  # the hook ran between the pages of a query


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
    def crawl():
        Crawler(client=client, progress=lambda m: None).crawl_category("agrar-forst-bauen-79574")

    # crawl 2: the dropped listing shows up one last time with an expired end date
    client.page = client.page.model_copy(update={"articles": [bumped, expired, future, *rest]})
    crawl()
    # crawl 3: dropped and vanished are both missing
    client.page = client.page.model_copy(update={"articles": [bumped, *rest]})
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
    client.page = client.page.model_copy(update={"articles": [bumped, future, *rest]})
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

    seller = client.page.articles[0].seller_id
    by_seller = api.get("/listings", params={"seller_id": seller, "status": "any"}).json()
    assert by_seller["total"] == sum(1 for a in client.page.articles if a.seller_id == seller)
    assert by_seller["total"] < r["total"] and all(i["seller_id"] == seller for i in by_seller["items"])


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


class PagedFakeClient(FakeClient):
    """Serves the fixture in pages of 10, honouring ``sort`` (newest / close_to_end) and
    ``offer_type=auction``, so refresh stop conditions can be exercised."""

    PAGE = 10

    def fetch_category_page(self, slug, page=1, **params):
        self.calls += 1
        self.last_params = params
        arts = list(self.page.articles)
        if params.get("offer_type") == "auction":
            arts = [a for a in arts if a.has_auction]
        if (lo := params.get("range_filters.price.min")) is not None:
            arts = [a for a in arts if a.current_price is not None and a.current_price >= float(lo)]
        far = datetime.max.replace(tzinfo=UTC)
        if params.get("sort") == "newest":
            arts.sort(key=lambda a: a.start_date or datetime.min.replace(tzinfo=UTC), reverse=True)
        elif params.get("sort") == "close_to_end":
            arts.sort(key=lambda a: a.end_date or far)
        arts = [a for a in arts if not a.is_promo]  # keep the order simple: no pinned promos
        chunk = arts[(page - 1) * self.PAGE : page * self.PAGE]
        return self.page.model_copy(
            update={
                "page": page,
                "page_size": self.PAGE,
                "articles": chunk,
                "total_articles_count": len(arts),
            }
        )


def test_refresh_fetches_only_new_and_ending_soon(tmp_db, category_html, monkeypatch):
    from sqlalchemy import func, select

    from data_dog import config
    from data_dog.db import Listing, PriceObservation, ScrapeRun, get_session

    monkeypatch.setattr(config.settings, "max_items_per_query", 10_000)
    client = PagedFakeClient(category_html)
    now = datetime.now(UTC)
    # spread end dates over the next 30 days so only a few auctions end "soon"
    # promos are pinned, keep the order simple
    arts = sorted((a for a in client.page.articles if not a.is_promo), key=lambda a: a.id)
    n = len(arts)
    arts = [
        a.model_copy(
            update={
                "end_date": now + timedelta(hours=1 + i * 12),
                "start_date": now - timedelta(days=10 + i),
            }
        )
        for i, a in enumerate(arts)
    ]
    client.page = client.page.model_copy(update={"articles": arts})
    crawler = Crawler(client=client, progress=lambda m: None)

    # a refresh on a never-crawled category falls back to a full crawl
    run1 = crawler.refresh_category("agrar-forst-bauen-79574")
    with get_session() as s:
        assert s.get(ScrapeRun, run1).kind == "full"
        assert s.scalar(select(func.count()).select_from(Listing)) == n
    full_calls = client.calls

    # now: one brand-new listing, and a bid on the auction that ends first
    soon = next(a for a in arts if a.has_auction)
    bumped = soon.model_copy(update={"bid_price": (soon.bid_price or 0) + 5, "bids_count": soon.bids_count + 1})
    newcomer = arts[-1].model_copy(
        update={"id": "new-1", "start_date": now + timedelta(minutes=5), "end_date": now + timedelta(days=7)}
    )
    # also a change deep in the tail that a refresh must NOT pick up (it ends in 29 days)
    late = arts[-2].model_copy(update={"bid_price": 999.0, "bids_count": 42})
    others = [a for a in arts if a.id not in (soon.id, late.id)]
    client.page = client.page.model_copy(update={"articles": [bumped, newcomer, late, *others]})

    client.calls = 0
    run2 = crawler.refresh_category("agrar-forst-bauen-79574", horizon=2 * 3600)
    with get_session() as s:
        run = s.get(ScrapeRun, run2)
        assert run.kind == "refresh" and run.status == "done"
        assert run.items_new == 1 and run.items_changed == 1 and run.items_closed == 0
        assert s.get(Listing, "new-1") is not None
        assert s.get(Listing, soon.id).bids_count == soon.bids_count + 1
        assert s.get(Listing, late.id).bids_count != 42  # out of the horizon: untouched
        assert s.scalar(select(func.count()).select_from(PriceObservation)) == n + 2
        # a refresh never closes anything as gone
        assert s.scalar(select(func.count()).where(Listing.status != "active").select_from(Listing)) == 0
    assert client.calls < full_calls / 2  # page 1 newest + a page or two of close_to_end
    assert client.calls <= 4


def test_refresh_marks_expired_listings_ended_without_requests(tmp_db, category_html):
    from data_dog.db import Listing, ScrapeRun, get_session

    client, _ = _crawl(category_html)
    victim = next(a for a in client.page.articles if not a.is_promo)  # promos may sit outside the subtree
    expired = victim.model_copy(update={"end_date": datetime.now(UTC) - timedelta(minutes=1)})
    others = [a for a in client.page.articles if a.id != victim.id]
    client.page = client.page.model_copy(update={"articles": [expired, *others]})
    run_id = Crawler(client=client, progress=lambda m: None).refresh_category("agrar-forst-bauen-79574")
    with get_session() as s:
        assert s.get(Listing, victim.id).status == "ended"
        assert s.get(ScrapeRun, run_id).items_closed == 1


def test_api_can_queue_a_refresh(tmp_db, category_html, monkeypatch):
    import importlib

    from data_dog.api import create_app

    app_module = importlib.import_module("data_dog.api.app")

    queued = []
    monkeypatch.setattr(app_module, "_run_crawl", lambda job: queued.append((job.slug, job.mode)))  # no network
    api = TestClient(create_app())
    r = api.post("/scrape/agrar-forst-bauen-79574", params={"mode": "refresh"})
    assert r.status_code == 202 and r.json()["mode"] == "refresh"
    assert queued == [("agrar-forst-bauen-79574", "refresh")]
    assert api.post("/scrape/x", params={"mode": "bogus"}).status_code == 422


def test_outcomes_are_derived_when_listings_close(tmp_db, category_html):
    from data_dog.db import Listing, get_session

    client, _ = _crawl(category_html)
    arts = [a for a in client.page.articles if not a.is_promo]
    past, future = datetime.now(UTC) - timedelta(minutes=1), datetime.now(UTC) + timedelta(days=30)
    # four listings, one per outcome path; the rest of the page stays as it is
    won = arts[0].model_copy(
        update={
            "has_auction": True,
            "has_buy_now": False,
            "bid_price": 120.0,
            "bids_count": 3,
            "end_date": past,
        }
    )
    dead = arts[1].model_copy(
        update={
            "has_auction": True,
            "has_buy_now": False,
            "bid_price": 5.0,
            "bids_count": 0,
            "end_date": past,
        }
    )
    bought = arts[2].model_copy(
        update={"has_auction": False, "has_buy_now": True, "buy_now_price": 750.0, "end_date": future}
    )
    pulled = arts[3].model_copy(
        update={
            "has_auction": True,
            "has_buy_now": False,
            "bid_price": 1.0,
            "bids_count": 0,
            "end_date": future,
        }
    )
    rest = [a for a in client.page.articles if a.id not in {x.id for x in arts[:4]}]
    def crawl():
        Crawler(client=client, progress=lambda m: None).crawl_category("agrar-forst-bauen-79574")

    client.page = client.page.model_copy(update={"articles": [won, dead, bought, pulled, *rest]})
    crawl()
    with get_session() as s:
        assert all(s.get(Listing, a.id).outcome is None for a in (bought, pulled))  # still active
        assert s.get(Listing, won.id).outcome == "sold"  # past its end date: closed by the expired sweep at once
    # they all vanish; two misses in a row make the not-yet-due ones gone
    client.page = client.page.model_copy(update={"articles": rest})
    crawl()
    crawl()
    with get_session() as s:
        w, d, b, p = (s.get(Listing, a.id) for a in (won, dead, bought, pulled))
        assert (w.status, w.outcome, w.final_price) == ("ended", "sold", 120.0)
        assert w.outcome_at == w.end_date
        assert (d.status, d.outcome, d.final_price) == ("ended", "unsold", None)
        assert (b.status, b.outcome, b.final_price) == ("gone", "sold", 750.0)
        assert b.outcome_at == b.last_seen_at
        assert (p.status, p.outcome, p.final_price) == ("gone", "withdrawn", None)
    # a listing seen again loses its outcome
    client.page = client.page.model_copy(update={"articles": [bought, *rest]})
    crawl()
    with get_session() as s:
        b = s.get(Listing, bought.id)
        assert b.status == "active" and b.outcome is None and b.final_price is None and b.outcome_at is None


def test_closing_pass_fetches_only_expensive_listings_ending_soon(tmp_db, category_html, monkeypatch):
    from data_dog import config
    from data_dog.api import create_app
    from data_dog.db import Category, Listing, ScrapeRun, get_session

    monkeypatch.setattr(config.settings, "max_items_per_query", 10_000)
    client = PagedFakeClient(category_html)
    now = datetime.now(UTC)
    arts = sorted((a for a in client.page.articles if not a.is_promo), key=lambda a: a.id)
    # alternate cheap / expensive, end dates spread 20 minutes apart starting in 5 minutes
    arts = [
        a.model_copy(update={
            "has_auction": True, "has_buy_now": False, "bid_price": 50.0 if i % 2 else 900.0, "bids_count": 1,
            "end_date": now + timedelta(minutes=5 + 20 * i), "start_date": now - timedelta(days=10),
        })
        for i, a in enumerate(arts)
    ]
    client.page = client.page.model_copy(update={"articles": arts})
    crawler = Crawler(client=client, progress=lambda m: None)
    crawler.crawl_category("agrar-forst-bauen-79574")
    # a late bid on the expensive auction that ends first, and on a cheap one
    expensive, cheap = arts[0], arts[1]
    client.page = client.page.model_copy(
        update={
            "articles": [
                expensive.model_copy(update={"bid_price": 1250.0, "bids_count": 7}),
                cheap.model_copy(update={"bid_price": 60.0, "bids_count": 2}),
                *arts[2:],
            ]
        }
    )
    client.calls = 0
    run_id = crawler.closing_pass("agrar-forst-bauen-79574", horizon=3600, floor=500)
    with get_session() as s:
        run = s.get(ScrapeRun, run_id)
        assert run.kind == "closing" and run.status == "done" and run.items_changed == 1
        assert s.get(Listing, expensive.id).bid_price == 1250.0
        assert s.get(Listing, cheap.id).bid_price == 50.0  # below the floor: not fetched
        # PagedFakeClient pages by 10: the expensive listings ending within the hour fit on page 1
        assert run.pages_fetched == 1 and run.items_seen <= 10
        assert all(row.status == "active" for row in s.query(Listing).all())
    assert client.calls == 1
    assert client.last_params == {"sort": "close_to_end", "range_filters.price.min": "500"}

    # a category floor applies when no floor is passed, and the API reports it
    with get_session() as s:
        cat = s.query(Category).filter_by(slug="agrar-forst-bauen-79574").one()
        cat.outcome_price_floor = 1000.0
        cat_id = cat.id
    client.calls = 0
    crawler.closing_pass("agrar-forst-bauen-79574", horizon=3600)
    assert client.last_params == {"sort": "close_to_end", "range_filters.price.min": "1000"}
    api = TestClient(create_app())
    body = api.get(f"/categories/{cat_id}").json()
    assert body["outcome_price_floor"] == 1000.0 and body["own_floor"] is True

    # the dashboard sets and clears the floor through the API
    body = api.put(f"/categories/{cat_id}/floor", json=250).json()
    assert body["outcome_price_floor"] == 250.0 and body["own_floor"] is True
    assert crawler.category_floor("agrar-forst-bauen-79574") == 250.0
    assert api.put(f"/categories/{cat_id}/floor", json=-1).status_code == 422
    assert api.put("/categories/999999/floor", json=100).status_code == 404
    body = api.delete(f"/categories/{cat_id}/floor").json()
    assert body["outcome_price_floor"] == config.settings.outcome_price_floor and body["own_floor"] is False


def test_listing_filed_outside_the_tree_is_closed_by_its_search(tmp_db, category_html):
    """Ricardo returns listings filed under categories outside the searched tree (the sitemap
    knows them, without a parent). Close-out and subtree queries go by the search as well."""
    from data_dog.api import create_app
    from data_dog.db import Category, Listing, get_session

    with get_session() as s:
        s.add(Category(id=99999, slug="alle-muenzen-99999"))  # registered from the sitemap, no parent
    client = FakeClient(category_html)
    victim = next(a for a in client.page.articles if not a.is_promo)
    client.page = client.page.model_copy(update={"articles": [victim.model_copy(update={"category_id": 99999})]
                                                  + [a for a in client.page.articles if a.id != victim.id]})
    crawler = Crawler(client=client, progress=lambda m: None)
    crawler.crawl_category("agrar-forst-bauen-79574")
    with get_session() as s:
        row = s.get(Listing, victim.id)
        assert row.category_id == 99999 and row.source_category_id == client.page.category_id
        row.end_date = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
    body = TestClient(create_app()).get(
        "/listings", params={"category_id": client.page.category_id, "limit": 200}
    ).json()
    assert victim.id in {i["id"] for i in body["items"]}
    client.page = client.page.model_copy(update={"articles": [a for a in client.page.articles if a.id != victim.id]})
    crawler.refresh_category("agrar-forst-bauen-79574")
    with get_session() as s:
        assert s.get(Listing, victim.id).status == "ended"


def test_store_article_detail_updates_only_existing_listing(tmp_db, article_html):
    from data_dog.db import Listing, get_session
    from data_dog.ricardo import parse_article_html
    from data_dog.scraper.crawler import utcnow

    detail = parse_article_html(article_html)
    crawler = Crawler(client=object(), progress=lambda m: None)  # no network in this test
    with get_session() as s:
        assert crawler.store_article_detail(s, detail) is False  # never crawled: no row to update
        s.add(Listing(id=detail.id, title="t", category_id=1, first_seen_at=utcnow(), last_seen_at=utcnow()))
    with get_session() as s:
        assert crawler.set_enrich_state(s, detail.id, "queued") is True
    with get_session() as s:
        assert crawler.store_article_detail(s, detail) is True
    with get_session() as s:
        row = s.get(Listing, detail.id)
        assert row.description_html and "Jaeger-LeCoultre" in row.description_html
        assert len(row.images) == 5 and row.images[0]["url"].startswith("https://")
        assert any(a["key"] == "watch_brand" for a in row.attributes)
        assert row.enrich_state == "done" and row.enriched_at is not None and row.enrich_error is None


def test_enrich_endpoint_queues_solve_and_exposes_detail(tmp_db, category_html, article_html, monkeypatch):
    from data_dog.api import create_app
    from data_dog.ricardo import parse_article_html
    from data_dog.ricardo.client import RicardoClient

    client, _ = _crawl(category_html)
    listing_id = client.page.articles[0].id
    detail = parse_article_html(article_html).model_copy(update={"id": listing_id})
    # no network: the solve is what the endpoint queues, so stub the fetch it triggers
    monkeypatch.setattr(RicardoClient, "fetch_article_detail", lambda self, article_id: detail)

    api = TestClient(create_app())
    assert api.post("/enrich/does-not-exist").status_code == 404  # a solve is not spent on an unknown id

    # before enrichment the detail fields and state are present but null
    before = api.get(f"/listings/{listing_id}").json()
    assert before["description_html"] is None and before["enrich_state"] is None

    r = api.post(f"/enrich/{listing_id}")  # TestClient runs the background task inline
    assert r.status_code == 202 and r.json() == {"queued": listing_id, "enrich_state": "queued"}

    got = api.get(f"/listings/{listing_id}").json()
    assert "Jaeger-LeCoultre" in got["description_html"]
    assert len(got["images"]) == 5 and got["images"][0]["url"].startswith("https://")
    assert any(a["key"] == "watch_brand" for a in got["attributes"])
    assert got["enrich_state"] == "done" and got["enriched_at"] and got["enrich_error"] is None
    # the list endpoint stays lean: enrichment is detail-only
    assert "description_html" not in api.get("/listings", params={"limit": 1}).json()["items"][0]


def test_enrich_endpoint_records_failure_state(tmp_db, category_html, monkeypatch):
    from data_dog import config
    from data_dog.api import create_app
    from data_dog.ricardo.client import ChallengeError, RicardoClient

    monkeypatch.setattr(config.settings, "enrich_retries", 0)  # no retry here: assert the failed state fast
    client, _ = _crawl(category_html)
    listing_id = client.page.articles[0].id

    def boom(self, article_id):
        raise ChallengeError("429 challenge on https://www.ricardo.ch/de/a/x/")

    monkeypatch.setattr(RicardoClient, "fetch_article_detail", boom)
    api = TestClient(create_app())
    assert api.post(f"/enrich/{listing_id}").status_code == 202  # accepted, then the job fails

    got = api.get(f"/listings/{listing_id}").json()
    assert got["enrich_state"] == "failed" and "ChallengeError" in got["enrich_error"]
    assert got["description_html"] is None and got["enriched_at"] is None


def _listing_row(detail):
    from data_dog.db import Listing, get_session
    from data_dog.scraper.crawler import utcnow

    with get_session() as s:
        s.add(Listing(id=detail.id, title="t", category_id=1, first_seen_at=utcnow(), last_seen_at=utcnow()))


def test_enrich_listing_retries_a_challenge_then_stores(tmp_db, article_html, monkeypatch):
    from data_dog import config
    from data_dog.db import Listing, get_session
    from data_dog.ricardo import parse_article_html
    from data_dog.ricardo.client import ChallengeError

    detail = parse_article_html(article_html)
    _listing_row(detail)
    monkeypatch.setattr(config.settings, "enrich_retries", 2)
    monkeypatch.setattr(config.settings, "enrich_backoff", 5.0)
    monkeypatch.setattr(config.settings, "enrich_backoff_max", 100.0)
    sleeps = []
    monkeypatch.setattr("data_dog.scraper.crawler.time.sleep", sleeps.append)

    class FlakyClient:
        def __init__(self):
            self.calls = 0

        def fetch_article_detail(self, article_id):
            self.calls += 1
            if self.calls < 3:
                raise ChallengeError("429 challenge")
            return detail

    client = FlakyClient()
    Crawler(client=client, progress=lambda m: None).enrich_listing(detail.id)
    assert client.calls == 3
    assert sleeps == [5.0, 10.0]  # backoff doubles between attempts
    with get_session() as s:
        row = s.get(Listing, detail.id)
        assert row.enrich_state == "done" and row.enriched_at is not None and row.enrich_error is None
        assert len(row.images) == 5


def test_enrich_listing_gives_up_and_marks_failed(tmp_db, article_html, monkeypatch):
    from data_dog import config
    from data_dog.db import Listing, get_session
    from data_dog.ricardo import parse_article_html
    from data_dog.ricardo.client import ChallengeError

    detail = parse_article_html(article_html)
    _listing_row(detail)
    monkeypatch.setattr(config.settings, "enrich_retries", 2)
    monkeypatch.setattr(config.settings, "enrich_backoff", 1.0)
    monkeypatch.setattr(config.settings, "enrich_backoff_max", 100.0)
    sleeps = []
    monkeypatch.setattr("data_dog.scraper.crawler.time.sleep", sleeps.append)

    class DeadClient:
        def fetch_article_detail(self, article_id):
            raise ChallengeError("429 challenge")

    Crawler(client=DeadClient(), progress=lambda m: None).enrich_listing(detail.id)
    assert sleeps == [1.0, 2.0]  # one wait per retry, no more
    with get_session() as s:
        row = s.get(Listing, detail.id)
        assert row.enrich_state == "failed"
        assert "gave up after 3 attempts" in row.enrich_error
        assert row.enriched_at is None


def test_enrich_listing_retries_a_transient_network_error(tmp_db, article_html, monkeypatch):
    from curl_cffi.requests import RequestsError

    from data_dog import config
    from data_dog.db import Listing, get_session
    from data_dog.ricardo import parse_article_html

    detail = parse_article_html(article_html)
    _listing_row(detail)
    monkeypatch.setattr(config.settings, "enrich_retries", 1)
    monkeypatch.setattr(config.settings, "enrich_backoff", 1.0)
    sleeps = []
    monkeypatch.setattr("data_dog.scraper.crawler.time.sleep", sleeps.append)

    class FlakyNetworkClient:
        def __init__(self):
            self.calls = 0

        def fetch_article_detail(self, article_id):
            self.calls += 1
            if self.calls == 1:
                raise RequestsError("connection reset")
            return detail

    client = FlakyNetworkClient()
    Crawler(client=client, progress=lambda m: None).enrich_listing(detail.id)
    assert client.calls == 2 and sleeps == [1.0]
    with get_session() as s:
        row = s.get(Listing, detail.id)
        assert row.enrich_state == "done" and row.enriched_at is not None


def test_enrich_listing_does_not_retry_a_terminal_error(tmp_db, article_html, monkeypatch):
    from data_dog import config
    from data_dog.db import Listing, get_session
    from data_dog.ricardo import parse_article_html
    from data_dog.ricardo.parser import ParseError

    detail = parse_article_html(article_html)
    _listing_row(detail)
    monkeypatch.setattr(config.settings, "enrich_retries", 3)
    sleeps = []
    monkeypatch.setattr("data_dog.scraper.crawler.time.sleep", sleeps.append)

    class BrokenClient:
        def fetch_article_detail(self, article_id):
            raise ParseError("article not found in __NEXT_DATA__")

    Crawler(client=BrokenClient(), progress=lambda m: None).enrich_listing(detail.id)
    assert sleeps == []  # a parse error will not fix itself, so it is not retried
    with get_session() as s:
        row = s.get(Listing, detail.id)
        assert row.enrich_state == "failed" and "ParseError" in row.enrich_error


def test_resume_enrichments_requeues_only_due_queued_rows(tmp_db):
    from datetime import timedelta

    from data_dog.api.app import _resume_enrichments
    from data_dog.db import Listing, get_session
    from data_dog.scraper.crawler import utcnow

    now = utcnow()
    rows = {
        "due-now": {"enrich_state": "queued", "enrich_retry_at": None},
        "due-past": {"enrich_state": "queued", "enrich_retry_at": now - timedelta(seconds=5)},
        "not-due": {"enrich_state": "queued", "enrich_retry_at": now + timedelta(seconds=300)},
        "finished": {"enrich_state": "done", "enrich_retry_at": None},
        "broken": {"enrich_state": "failed", "enrich_retry_at": None},
    }
    with get_session() as s:
        for lid, kw in rows.items():
            s.add(Listing(id=lid, title="t", category_id=1, first_seen_at=now, last_seen_at=now, **kw))

    scheduled = []
    _resume_enrichments(schedule=scheduled.append)
    assert set(scheduled) == {"due-now", "due-past"}  # a future retry and terminal rows are left alone


def test_resume_enrichments_recovers_a_queued_row(tmp_db, article_html, monkeypatch):
    from data_dog.api.app import _resume_enrichments
    from data_dog.db import Listing, get_session
    from data_dog.ricardo import parse_article_html
    from data_dog.ricardo.client import RicardoClient
    from data_dog.scraper import Crawler
    from data_dog.scraper.crawler import utcnow

    detail = parse_article_html(article_html)
    with get_session() as s:
        s.add(Listing(id=detail.id, title="t", category_id=1, first_seen_at=utcnow(), last_seen_at=utcnow(),
                      enrich_state="queued", enrich_retry_at=None))
    monkeypatch.setattr(RicardoClient, "fetch_article_detail", lambda self, article_id: detail)

    _resume_enrichments(schedule=lambda lid: Crawler().enrich_listing(lid))  # the sweep's work, in-process
    with get_session() as s:
        row = s.get(Listing, detail.id)
        assert row.enrich_state == "done" and row.enriched_at is not None and row.description_html


def test_q_search_treats_like_wildcards_literally(tmp_db):
    from data_dog.api import create_app
    from data_dog.db import Category, Listing, get_session
    from data_dog.scraper.crawler import utcnow

    now = utcnow()
    with get_session() as s:
        s.add_all([
            Category(id=1, name="100% original", slug="percent-cat"),
            Category(id=2, name="plain", slug="under_score-cat"),
            Category(id=3, name="plain", slug="ordinary"),
            Listing(id="pct", title="100% cotton", category_id=1, first_seen_at=now, last_seen_at=now),
            Listing(id="und", title="under_score", category_id=1, first_seen_at=now, last_seen_at=now),
            Listing(id="plain", title="ordinary title", category_id=1, first_seen_at=now, last_seen_at=now),
        ])

    api = TestClient(create_app())
    r = api.get("/listings", params={"q": "%", "status": "any"}).json()
    assert [i["title"] for i in r["items"]] == ["100% cotton"]
    r = api.get("/listings", params={"q": "_", "status": "any"}).json()
    assert [i["title"] for i in r["items"]] == ["under_score"]

    r = api.get("/categories", params={"q": "%"}).json()
    assert [c["id"] for c in r] == [1]
    r = api.get("/categories", params={"q": "_"}).json()
    assert [c["id"] for c in r] == [2]


def test_subtree_ids_follows_children_and_handles_a_parent_cycle(tmp_db):
    from data_dog.db import Category, get_session
    from data_dog.db.models import subtree_ids

    with get_session() as s:
        # insert first, then link, because SQLite enforces the parent_id foreign key per row
        s.add_all([Category(id=i, slug=f"cat-{i}") for i in range(1, 7)])
        s.flush()
        # 1 -> 2 -> 4 -> 1 is a cycle, and 1 also has child 3
        s.get(Category, 1).parent_id = 4
        s.get(Category, 2).parent_id = 1
        s.get(Category, 3).parent_id = 1
        s.get(Category, 4).parent_id = 2
        s.get(Category, 5).parent_id = 6
        s.get(Category, 6).parent_id = 5
        s.flush()
        assert subtree_ids(s, 1) == {1, 2, 3, 4}
        assert subtree_ids(s, 5) == {5, 6}
        assert subtree_ids(s, 999) == {999}


def test_page_upsert_reads_listings_once_per_page(tmp_db, category_html):
    """Storing a page looks its listings up in one query, not one per article."""
    from sqlalchemy import event

    from data_dog.db.session import get_engine

    _crawl(category_html)  # the second crawl finds every row stored
    lookups = []

    def count(conn, cursor, statement, parameters, context, executemany):
        head = statement.lstrip().upper()
        if head.startswith("SELECT") and "FROM LISTINGS" in head and "WHERE LISTINGS.ID" in head:
            lookups.append(statement)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", count)
    try:
        client, _ = _crawl(category_html)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert len(client.page.articles) > 10
    assert len(lookups) == client.calls - 1  # one per stored page; page 1 is fetched twice, stored once


def test_article_twice_on_one_page_is_stored_once(tmp_db, category_html):
    from sqlalchemy import func, select

    from data_dog.db import Listing, PriceObservation, ScrapeRun, get_session

    client = FakeClient(category_html)
    client.page = client.page.model_copy(update={"articles": [*client.page.articles, client.page.articles[0]]})
    run_id = Crawler(client=client, progress=lambda m: None).crawl_category("agrar-forst-bauen-79574")
    unique = len({a.id for a in client.page.articles})
    with get_session() as session:
        assert session.scalar(select(func.count()).select_from(Listing)) == unique
        assert session.scalar(select(func.count()).select_from(PriceObservation)) == unique
        assert session.get(ScrapeRun, run_id).items_new == unique


class _InterruptingClient(FakeClient):
    """Serves page 1, then the user presses Ctrl-C."""

    def fetch_category_page(self, slug, page=1, **params):
        if self.calls >= 1:
            raise KeyboardInterrupt
        p = super().fetch_category_page(slug, page, **params)
        return p.model_copy(update={"total_articles_count": 10 * len(p.articles)})


def test_ctrl_c_marks_the_run_failed_and_resume_continues_it(tmp_db, category_html):
    import pytest

    from data_dog.db import ScrapeRun, get_session

    slug = "agrar-forst-bauen-79574"
    crawler = Crawler(client=_InterruptingClient(category_html), progress=lambda m: None)
    with pytest.raises(KeyboardInterrupt):
        crawler.crawl_category(slug)
    with get_session() as session:
        run = session.scalars(select_runs()).one()
        assert run.status == "failed" and run.error == "KeyboardInterrupt"
        assert run.pages_fetched == 1 and run.finished_at is not None
        first_id = run.id
    resumed = Crawler(client=FakeClient(category_html), progress=lambda m: None).crawl_category(slug, resume=True)
    assert resumed == first_id
    with get_session() as session:
        assert session.get(ScrapeRun, first_id).status == "done"


def select_runs():
    from sqlalchemy import select

    from data_dog.db import ScrapeRun

    return select(ScrapeRun)


def test_resume_takes_a_killed_run_only_once_it_is_stale(tmp_db, category_html):
    from data_dog.db import ScrapeRun, get_session
    from data_dog.scraper import utcnow

    slug = "agrar-forst-bauen-79574"
    with get_session() as session:
        run = ScrapeRun(slug=slug, started_at=utcnow() - timedelta(hours=2), updated_at=utcnow())
        session.add(run)
        session.flush()
        run_id = run.id
    crawler = Crawler(client=FakeClient(category_html), progress=lambda m: None)
    assert crawler.find_resumable_run(slug) is None  # a fresh heartbeat: another process has it
    with get_session() as session:
        session.get(ScrapeRun, run_id).updated_at = utcnow() - timedelta(hours=1)
    assert crawler.find_resumable_run(slug).id == run_id
    assert crawler.crawl_category(slug, resume=True) == run_id
    with get_session() as session:
        assert session.get(ScrapeRun, run_id).status == "done"


def test_resume_ignores_a_run_that_a_later_full_crawl_replaced(tmp_db, category_html):
    from data_dog.db import ScrapeRun, get_session
    from data_dog.scraper import utcnow

    slug = "agrar-forst-bauen-79574"
    with get_session() as session:
        old = utcnow() - timedelta(days=30)
        session.add(ScrapeRun(slug=slug, started_at=old, updated_at=old, pages_fetched=3))  # killed
        session.add(ScrapeRun(slug=slug, started_at=old, status="failed", pages_fetched=3))
    _, done_id = _crawl(category_html)
    crawler = Crawler(client=FakeClient(category_html), progress=lambda m: None)
    assert crawler.find_resumable_run(slug) is None
    assert crawler.crawl_category(slug, resume=True) > done_id  # a new run, from page 1


class _FailingAfter(FakeClient):
    """Serves ``good`` pages, then the network is gone."""

    def __init__(self, html, good):
        super().__init__(html)
        self.good = good

    def fetch_category_page(self, slug, page=1, **params):
        if self.calls >= self.good:
            raise RuntimeError("network down")
        return super().fetch_category_page(slug, page, **params)


class _Recording(FakeClient):
    def __init__(self, html):
        super().__init__(html)
        self.requests = []

    def fetch_category_page(self, slug, page=1, **params):
        self.requests.append((page, dict(params)))
        return super().fetch_category_page(slug, page, **params)


def test_resume_of_a_sliced_crawl_continues_at_the_price_it_reached(tmp_db, category_html, monkeypatch):
    import pytest
    from sqlalchemy import func, select

    from data_dog import config
    from data_dog.db import Listing, ScrapeRun, get_session

    slug = "agrar-forst-bauen-79574"
    monkeypatch.setattr(config.settings, "max_items_per_query", 12)  # force slicing of the 60-item fixture
    fresh = _Recording(category_html)
    Crawler(client=fresh, progress=lambda m: None).crawl_category(slug)
    with get_session() as s:
        s.execute(Listing.__table__.delete())

    broken = _FailingAfter(category_html, good=len(fresh.requests) // 2)
    with pytest.raises(RuntimeError):
        Crawler(client=broken, progress=lambda m: None).crawl_category(slug)
    with get_session() as s:
        run = s.scalars(select(ScrapeRun).where(ScrapeRun.status == "failed")).one()
        run_id, reached, stored = run.id, run.sliced_to, s.scalar(select(func.count()).select_from(Listing))
    assert reached is not None and reached > 0 and 0 < stored < 60

    again = _Recording(category_html)
    assert Crawler(client=again, progress=lambda m: None).crawl_category(slug, resume=True) == run_id
    sliced = again.requests[1:]  # after page 1 of the category itself
    # every request goes on from the reached price; none pages the unsliced query from the page count
    assert sliced and all(float(p["range_filters.price.min"]) >= reached for _, p in sliced)
    assert len(again.requests) < len(fresh.requests)
    with get_session() as s:
        run = s.get(ScrapeRun, run_id)
        assert run.status == "done" and run.sliced_to == config.settings.price_ceiling
        assert s.scalar(select(func.count()).select_from(Listing)) == 60  # nothing was left out


def test_resume_max_age_leaves_an_old_failed_run_alone(tmp_db, category_html):
    from data_dog.db import ScrapeRun, get_session
    from data_dog.scraper import utcnow

    slug = "agrar-forst-bauen-79574"
    with get_session() as session:
        run = ScrapeRun(slug=slug, started_at=utcnow() - timedelta(hours=2), status="failed", pages_fetched=1)
        session.add(run)
        session.flush()
        failed_id = run.id
    crawler = Crawler(client=FakeClient(category_html), progress=lambda m: None)
    assert crawler.find_resumable_run(slug, max_age=3 * 3600).id == failed_id
    assert crawler.find_resumable_run(slug, max_age=3600) is None
    assert crawler.find_resumable_run(slug, max_age=0) is None
    assert crawler.crawl_category(slug, resume=True, resume_max_age=3600) > failed_id  # a new run


def test_resume_only_continues_a_run_of_the_same_query(tmp_db, category_html):
    """A failed crawl of one offer type must not be finished as a crawl of everything: the
    listings of the other type would all count as missed."""
    import pytest
    from sqlalchemy import func, select

    from data_dog.db import Listing, ScrapeRun, get_session

    slug = "agrar-forst-bauen-79574"
    _crawl(category_html)
    broken = _FailingAfter(category_html, good=1)  # page 1, then the network is gone
    with pytest.raises(RuntimeError):
        Crawler(client=broken, progress=lambda m: None).crawl_category(slug, offer_type="fixed_price")
    with get_session() as s:
        failed = s.scalars(select(ScrapeRun).where(ScrapeRun.status == "failed")).one()
        failed_id = failed.id
        assert failed.params == "offer_type=fixed_price&sort=newest" and failed.pages_fetched == 1
    crawler = Crawler(client=FakeClient(category_html), progress=lambda m: None)
    assert crawler.find_resumable_run(slug, 3600, "sort=newest") is None
    assert crawler.find_resumable_run(slug, 3600, "offer_type=fixed_price&sort=newest").id == failed_id

    with get_session() as s:  # a run from before the column: by hand yes, automatically no
        s.get(ScrapeRun, failed_id).params = None
    assert crawler.find_resumable_run(slug, None, "sort=newest").id == failed_id
    assert crawler.find_resumable_run(slug, 3600, "sort=newest") is None
    with get_session() as s:
        s.get(ScrapeRun, failed_id).params = "offer_type=fixed_price&sort=newest"

    assert crawler.crawl_category(slug, resume=True, resume_max_age=3600) > failed_id  # the watch loop's call
    with get_session() as s:
        assert s.scalar(select(func.count()).select_from(Listing).where(Listing.missed_runs > 0)) == 0


def test_listings_pages_share_one_total_and_one_order(tmp_db, category_html):
    from data_dog.api import create_app

    _crawl(category_html)
    api = TestClient(create_app())
    params = {"status": "any", "sort": "price_desc", "limit": 25}
    pages = [api.get("/listings", params={**params, "offset": o}).json() for o in (0, 25, 50, 75)]
    assert [p["total"] for p in pages] == [60, 60, 60, 60]  # also past the last row, where no row carries it
    assert [len(p["items"]) for p in pages] == [25, 25, 10, 0]
    ids = [i["id"] for p in pages for i in p["items"]]
    whole = api.get("/listings", params={**params, "limit": 100}).json()
    assert ids == [i["id"] for i in whole["items"]] and len(set(ids)) == 60
    prices = [i["current_price"] for i in whole["items"] if i["current_price"] is not None]
    assert prices == sorted(prices, reverse=True)
    empty = api.get("/listings", params={"status": "any", "limit": 0}).json()
    assert empty["total"] == 60 and empty["items"] == []
    assert api.get("/listings", params={"q": "no such title anywhere"}).json()["total"] == 0


def test_a_page_without_breadcrumbs_still_names_its_category(tmp_db, category_html):
    """ricardo now and then leaves the breadcrumbs out. A refresh must stay a refresh then, not
    take the category for never crawled and start a full crawl; and a run must keep its category."""
    from data_dog.db import ScrapeRun, get_session

    slug = "agrar-forst-bauen-79574"
    client, _ = _crawl(category_html)
    bare = client.page.model_copy(update={"breadcrumbs": [], "children": []})
    assert bare.category_id == 79574
    assert bare.model_copy(update={"slug": "no-id-here"}).category_id is None
    client.page = bare
    crawler = Crawler(client=client, progress=lambda m: None)
    for run_id, kind in ((crawler.refresh_category(slug), "refresh"), (crawler.closing_pass(slug), "closing"),
                         (crawler.crawl_category(slug), "full")):
        with get_session() as s:
            run = s.get(ScrapeRun, run_id)
            assert (run.kind, run.status, run.category_id) == (kind, "done", 79574)


def test_listings_sort_by_closing_time_and_by_arrival(tmp_db, category_html):
    from data_dog.api import create_app
    from data_dog.db import Listing, get_session

    client, _ = _crawl(category_html)
    ids = [a.id for a in client.page.articles[:4]]
    now = datetime.now(UTC).replace(tzinfo=None)
    with get_session() as s:
        for i, listing_id in enumerate(ids[:3]):  # three closed at different times, the rest stay active
            row = s.get(Listing, listing_id)
            row.status, row.outcome, row.outcome_at = "ended", "sold", now - timedelta(hours=3 - i)
        s.get(Listing, ids[3]).first_seen_at = now + timedelta(minutes=5)  # arrived after all others
    api = TestClient(create_app())
    closed = api.get("/listings", params={"status": "closed", "sort": "ended_desc"}).json()
    assert [i["id"] for i in closed["items"]] == [ids[2], ids[1], ids[0]]
    every = api.get("/listings", params={"status": "any", "sort": "ended_desc", "limit": 100}).json()
    assert [i["id"] for i in every["items"][:3]] == [ids[2], ids[1], ids[0]]  # active ones come after
    assert every["total"] == 60 and all(i["outcome_at"] is None for i in every["items"][3:])
    arrived = api.get("/listings", params={"status": "any", "sort": "first_seen_desc", "limit": 5}).json()
    assert arrived["items"][0]["id"] == ids[3]
    seen = [i["first_seen_at"] for i in arrived["items"]]
    assert seen == sorted(seen, reverse=True)
    assert api.get("/listings", params={"sort": "ended"}).status_code == 422  # unknown names still fail
