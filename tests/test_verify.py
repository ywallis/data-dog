"""Verification of fixed-price outcomes: a crawl queues an article-page fetch for an expensive
buy-now listing that vanished early, the sweep paces those fetches, and the page's offer state
replaces the inferred outcome."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from data_dog.scraper import Crawler

from .test_crawler_and_api import _crawl

SOLD_CLOSED_AT = datetime(2026, 12, 14, 23, 0, 56, 700000)


def _crawl_again(client):
    Crawler(client=client, progress=lambda m: None).crawl_category("agrar-forst-bauen-79574")


def test_crawl_queues_verification_only_for_expensive_vanished_listings(tmp_db, category_html):
    from data_dog.db import Listing, get_session

    client, _ = _crawl(category_html)
    arts = [a for a in client.page.articles if not a.is_promo]
    future = datetime.now(UTC) + timedelta(days=30)
    dear = arts[0].model_copy(
        update={"has_auction": False, "has_buy_now": True, "buy_now_price": 1500.0, "end_date": future}
    )
    cheap = arts[1].model_copy(
        update={"has_auction": False, "has_buy_now": True, "buy_now_price": 300.0, "end_date": future}
    )
    pulled = arts[2].model_copy(
        update={"has_auction": True, "has_buy_now": False, "bid_price": 2000.0, "end_date": future}
    )
    low = arts[3].model_copy(
        update={"has_auction": True, "has_buy_now": False, "bid_price": 300.0, "end_date": future}
    )
    rest = [a for a in client.page.articles if a.id not in {dear.id, cheap.id, pulled.id, low.id}]
    client.page = client.page.model_copy(update={"articles": [dear, cheap, pulled, low, *rest]})
    _crawl_again(client)
    client.page = client.page.model_copy(update={"articles": rest})
    _crawl_again(client)
    with get_session() as s:
        assert s.get(Listing, dear.id).enrich_state is None  # one miss is not proof
    _crawl_again(client)
    with get_session() as s:
        d, c, p, lo = (s.get(Listing, a.id) for a in (dear, cheap, pulled, low))
        assert (d.status, d.outcome, d.outcome_source) == ("gone", "sold", "inferred")
        assert (d.enrich_state, d.enrich_reason) == ("queued", "verify")
        assert c.status == "gone" and c.enrich_state is None  # below verify_price_floor
        # an auction that vanished early is inferred withdrawn, but the seller may have sold it
        assert p.outcome == "withdrawn" and (p.enrich_state, p.enrich_reason) == ("queued", "verify")
        assert lo.outcome == "withdrawn" and lo.enrich_state is None  # below verify_price_floor
    # it comes back (a crawl had missed it twice): the verification is dropped with the outcome
    client.page = client.page.model_copy(update={"articles": [dear, *rest]})
    _crawl_again(client)
    with get_session() as s:
        d = s.get(Listing, dear.id)
        assert d.status == "active" and d.outcome is None and d.outcome_source is None
        assert d.enrich_state is None and d.enrich_reason is None


def _closed_row(listing_id, *, status="gone", has_auction=False, bids=0, outcome="sold", final_price=1250.0):
    from data_dog.db import Listing, get_session
    from data_dog.scraper.crawler import utcnow

    now = utcnow()
    with get_session() as s:
        s.add(Listing(
            id=listing_id, title="t", category_id=1, first_seen_at=now, last_seen_at=now - timedelta(days=2),
            status=status, has_auction=has_auction, has_buy_now=not has_auction or bids == 0, bids_count=bids,
            buy_now_price=1250.0, outcome=outcome, final_price=final_price, outcome_at=now - timedelta(days=2),
            outcome_source="inferred", enrich_state="queued", enrich_reason="verify",
        ))


def _store(detail):
    from data_dog.db import Listing, get_session

    with get_session() as s:
        Crawler(client=None, progress=lambda m: None).store_article_detail(s, detail)
    with get_session() as s:
        return s.get(Listing, detail.id)


def test_sold_page_verifies_the_sale_and_its_time(tmp_db, sold_article_html):
    from data_dog.ricardo import parse_article_html

    detail = parse_article_html(sold_article_html)
    _closed_row(detail.id)
    row = _store(detail)
    assert (row.outcome, row.final_price, row.outcome_source) == ("sold", 1250.0, "verified")
    assert row.outcome_at == SOLD_CLOSED_AT
    assert (row.article_status, row.initial_quantity, row.remaining_quantity) == ("CLOSED", 1, 0)
    assert row.enrich_state == "done" and row.description_html


def test_deleted_page_turns_an_inferred_sale_into_a_withdrawal(tmp_db, sold_article_html, deleted_article_html):
    from data_dog.ricardo import parse_article_html

    # a buy-now listing that vanished early is inferred "sold"; the seller had deleted it
    detail = parse_article_html(deleted_article_html)
    _closed_row(detail.id)
    row = _store(detail)
    assert (row.outcome, row.final_price, row.outcome_source) == ("withdrawn", None, "verified")
    assert row.outcome_at == datetime(2026, 12, 14, 12, 9)


def test_banished_page_turns_an_inferred_gone_sale_into_a_ban(tmp_db, deleted_article_html):
    from data_dog.ricardo import parse_article_html

    detail = parse_article_html(deleted_article_html).model_copy(update={"status": "BANISHED"})
    _closed_row(detail.id)
    row = _store(detail)
    assert (row.outcome, row.final_price, row.outcome_source) == ("banned", None, "verified")
    assert row.outcome_at == datetime(2026, 12, 14, 12, 9)


def test_banished_page_turns_an_inferred_ended_sale_into_a_ban(tmp_db, deleted_article_html):
    from data_dog.ricardo import parse_article_html

    detail = parse_article_html(deleted_article_html).model_copy(update={"status": "BANISHED"})
    _closed_row(detail.id, status="ended", has_auction=True, bids=3, outcome="sold", final_price=900.0)
    row = _store(detail)
    assert (row.outcome, row.final_price, row.outcome_source) == ("banned", None, "verified")
    assert row.outcome_at == datetime(2026, 12, 14, 12, 9)


def test_closed_without_sale(tmp_db, sold_article_html):
    from data_dog.ricardo import parse_article_html

    unsold = parse_article_html(sold_article_html).model_copy(update={"remaining_quantity": 1})
    _closed_row(unsold.id)  # gone early with nothing sold: the seller ended it
    assert (_store(unsold).outcome, _store(unsold).outcome_source) == ("withdrawn", "verified")


def test_closed_without_sale_at_its_end_is_unsold(tmp_db, sold_article_html):
    from data_dog.ricardo import parse_article_html

    unsold = parse_article_html(sold_article_html).model_copy(update={"remaining_quantity": 1})
    _closed_row(unsold.id, status="ended", outcome="unsold", final_price=None)
    row = _store(unsold)
    assert (row.outcome, row.final_price, row.outcome_source) == ("unsold", None, "verified")


def test_page_verifies_an_ended_auction_and_keeps_its_last_bid(tmp_db, sold_article_html):
    from data_dog.ricardo import parse_article_html

    detail = parse_article_html(sold_article_html)
    _closed_row(detail.id, status="ended", has_auction=True, bids=4, final_price=900.0)
    row = _store(detail)
    assert (row.outcome, row.final_price, row.outcome_source) == ("sold", 900.0, "verified")


def test_page_turns_an_unsold_auction_into_a_sale_without_a_known_price(tmp_db, sold_article_html):
    from data_dog.ricardo import parse_article_html

    # no bid seen, but the page says the unit sold: a late bid the crawler missed
    detail = parse_article_html(sold_article_html)
    _closed_row(detail.id, status="ended", has_auction=True, bids=0, outcome="unsold", final_price=None)
    row = _store(detail)
    assert (row.outcome, row.final_price, row.outcome_source) == ("sold", None, "verified")


def test_page_gives_the_price_of_an_auction_sold_early_below_its_start_price(tmp_db, sold_early_article_html):
    from sqlalchemy import select

    from data_dog.db import Listing, PriceObservation, get_session
    from data_dog.ricardo import parse_article_html

    detail = parse_article_html(sold_early_article_html)
    assert (detail.status, detail.offer_type, detail.sold_quantity) == ("CLOSED", "auction", 1)
    assert (detail.last_bid, detail.bids_count) == (3000.0, 1)  # the page gives Rappen
    # last seen with a start price of 3500 CHF and no bid, then gone a day before its end date
    _closed_row(detail.id, has_auction=True, bids=0, outcome="withdrawn", final_price=None)
    with get_session() as s:
        r = s.get(Listing, detail.id)
        r.has_buy_now, r.buy_now_price, r.bid_price, r.current_price = False, None, 3500.0, 3500.0
    row = _store(detail)
    assert (row.outcome, row.final_price, row.outcome_source) == ("sold", 3000.0, "verified")
    assert row.outcome_at == datetime(2026, 12, 26, 17, 59)
    assert (row.bid_price, row.current_price, row.bids_count) == (3000.0, 3000.0, 1)
    _store(detail)  # a second fetch of the same page adds nothing to the history
    with get_session() as s:
        seen = s.scalars(select(PriceObservation).where(PriceObservation.listing_id == detail.id)).all()
        assert [(o.bid_price, o.bids_count, o.run_id) for o in seen] == [(3000.0, 1, None)]


def test_page_gives_the_last_bid_of_an_ended_auction(tmp_db, sold_early_article_html):
    from data_dog.ricardo import parse_article_html

    # the last observation was a bid of 2800 CHF; a later bid made the price
    detail = parse_article_html(sold_early_article_html)
    _closed_row(detail.id, status="ended", has_auction=True, bids=1, final_price=2800.0)
    row = _store(detail)
    assert (row.outcome, row.final_price, row.outcome_source) == ("sold", 3000.0, "verified")


def test_page_without_a_bid_has_no_last_bid(article_html, sold_article_html):
    from data_dog.ricardo import parse_article_html

    assert parse_article_html(article_html).last_bid is None  # a running auction without bids
    assert parse_article_html(sold_article_html).last_bid is None  # a fixed-price sale


def test_page_sets_no_outcome_on_an_active_listing(tmp_db, sold_article_html):
    from data_dog.db import Listing, get_session
    from data_dog.ricardo import parse_article_html

    detail = parse_article_html(sold_article_html)
    _closed_row(detail.id)
    with get_session() as s:
        r = s.get(Listing, detail.id)
        r.status, r.outcome, r.outcome_source = "active", None, None
    row = _store(detail)
    assert row.outcome is None and row.outcome_source is None
    assert row.article_status == "CLOSED"  # the offer state is stored anyway


def test_stored_offer_states_are_reapplied_without_a_request(tmp_db):
    from data_dog.db import Listing, get_session
    from data_dog.scraper.crawler import reapply_stored_offer_states

    _closed_row("auction-sold", status="ended", has_auction=True, bids=30, final_price=410.0)
    _closed_row("hybrid-unsold", status="ended", has_auction=True, outcome="unsold", final_price=None)
    _closed_row("deleted")
    _closed_row("published")
    _closed_row("never-fetched")
    offers = {"auction-sold": ("CLOSED", 1, 0), "hybrid-unsold": ("CLOSED", 1, 1),
              "deleted": ("DELETED", 1, 1), "published": ("PUBLISHED", 1, 1)}
    with get_session() as s:
        for lid, (st, ini, rem) in offers.items():
            r = s.get(Listing, lid)
            r.article_status, r.initial_quantity, r.remaining_quantity = st, ini, rem
    with get_session() as s:
        assert reapply_stored_offer_states(s) == 3
    with get_session() as s:
        got = {
            lid: (r.outcome, r.final_price, r.outcome_source)
            for lid in [*offers, "never-fetched"]
            if (r := s.get(Listing, lid))
        }
    assert got == {
        "auction-sold": ("sold", 410.0, "verified"),
        "hybrid-unsold": ("unsold", None, "verified"),
        "deleted": ("withdrawn", None, "verified"),
        "published": ("sold", 1250.0, "inferred"),
        "never-fetched": ("sold", 1250.0, "inferred"),
    }
    with get_session() as s:
        assert reapply_stored_offer_states(s) == 0  # nothing left to do


def test_stored_banished_offer_state_is_reapplied_without_a_request(tmp_db):
    from data_dog.db import Listing, get_session
    from data_dog.scraper.crawler import reapply_stored_offer_states

    _closed_row("banned")
    with get_session() as s:
        r = s.get(Listing, "banned")
        r.article_status, r.initial_quantity, r.remaining_quantity = "BANISHED", 1, 1
    with get_session() as s:
        assert reapply_stored_offer_states(s) == 1
    with get_session() as s:
        r = s.get(Listing, "banned")
        assert (r.outcome, r.final_price, r.outcome_source) == ("banned", None, "verified")


def test_api_filters_by_banned_outcome(tmp_db, deleted_article_html):
    from data_dog.api.app import create_app
    from data_dog.ricardo import parse_article_html

    detail = parse_article_html(deleted_article_html).model_copy(update={"status": "BANISHED"})
    _closed_row(detail.id)
    _store(detail)
    api = TestClient(create_app())
    resp = api.get("/listings", params={"status": "closed", "outcome": "banned"})
    assert resp.status_code == 200
    assert [(i["id"], i["outcome"], i["final_price"]) for i in resp.json()["items"]] == [
        (detail.id, "banned", None)
    ]


def test_still_published_page_leaves_the_inferred_outcome(tmp_db, sold_article_html):
    from data_dog.ricardo import parse_article_html

    detail = parse_article_html(sold_article_html).model_copy(update={"status": "PUBLISHED", "remaining_quantity": 1})
    _closed_row(detail.id)
    row = _store(detail)
    assert (row.outcome, row.outcome_source, row.article_status) == ("sold", "inferred", "PUBLISHED")


def _queue(rows):
    from data_dog.db import Listing, get_session
    from data_dog.scraper.crawler import utcnow

    now = utcnow()
    with get_session() as s:
        for lid, kw in rows.items():
            base = {"title": "t", "category_id": 1, "first_seen_at": now, "last_seen_at": now, "status": "gone",
                    "enrich_state": "queued", "enrich_reason": "verify", "outcome_at": now}
            s.add(Listing(id=lid, **{**base, **kw}))
    return now


def test_sweep_runs_manual_first_then_one_verification_newest_first(tmp_db, monkeypatch):
    import importlib

    from data_dog import config

    appmod = importlib.import_module("data_dog.api.app")
    from data_dog.db import Listing, get_session

    monkeypatch.setattr(config.settings, "verify_interval", 1800.0)
    now = _queue({
        "old": {"outcome_at": datetime.now(UTC).replace(tzinfo=None) - timedelta(days=2)},
        "new": {},
        "back": {"status": "active"},
        "by-hand": {"enrich_reason": "manual", "status": "active"},
    })
    scheduled = []
    appmod._resume_enrichments(schedule=scheduled.append)
    assert scheduled == ["by-hand"]  # a verification waits while a request made by hand is queued
    with get_session() as s:
        s.get(Listing, "by-hand").enrich_state = "done"
    scheduled.clear()
    appmod._resume_enrichments(schedule=scheduled.append)
    assert scheduled == ["new"]  # one at a time, the latest closure first, never a listing seen again
    # while it runs in this process, nothing else starts
    monkeypatch.setattr(appmod, "_active_enrich", {"new"})
    scheduled.clear()
    appmod._resume_enrichments(schedule=scheduled.append)
    assert scheduled == []
    # finished a minute ago: the next one waits for verify_interval
    monkeypatch.setattr(appmod, "_active_enrich", set())
    with get_session() as s:
        r = s.get(Listing, "new")
        r.enrich_state, r.enrich_updated_at = "done", now - timedelta(seconds=60)
    appmod._resume_enrichments(schedule=scheduled.append)
    assert scheduled == []
    with get_session() as s:
        s.get(Listing, "new").enrich_updated_at = now - timedelta(seconds=1801)
    appmod._resume_enrichments(schedule=scheduled.append)
    assert scheduled == ["old"]


def test_sweep_gives_up_on_stale_verifications(tmp_db, monkeypatch):
    import importlib

    appmod = importlib.import_module("data_dog.api.app")
    from data_dog.db import Listing, get_session

    _queue({"ancient": {"outcome_at": datetime.now(UTC).replace(tzinfo=None) - timedelta(days=8)}})
    scheduled = []
    appmod._resume_enrichments(schedule=scheduled.append)
    assert scheduled == []
    with get_session() as s:
        r = s.get(Listing, "ancient")
        assert r.enrich_state == "failed" and "not verified within 7 days" in r.enrich_error


def test_api_exposes_verification(tmp_db, sold_article_html, deleted_article_html):
    from data_dog.api.app import create_app
    from data_dog.ricardo import parse_article_html

    for html in (sold_article_html, deleted_article_html):
        detail = parse_article_html(html)
        _closed_row(detail.id)
        _store(detail)
    _closed_row("still-inferred")
    api = TestClient(create_app())
    got = api.get("/listings", params={"status": "closed", "outcome_source": "verified"}).json()
    assert {(i["id"], i["outcome"]) for i in got["items"]} == {("1337096716", "sold"), ("1338208844", "withdrawn")}
    one = api.get("/listings/1337096716").json()
    assert (
        one["outcome_source"],
        one["article_status"],
        one["initial_quantity"],
        one["remaining_quantity"],
    ) == ("verified", "CLOSED", 1, 0)
    assert one["enrich_reason"] == "verify"
    queue = api.get("/enrich", params={"reason": "verify"}).json()
    assert {i["id"]: (i["state"], i["outcome_source"]) for i in queue["items"]} == {
        "1337096716": ("done", "verified"),
        "1338208844": ("done", "verified"),
        "still-inferred": ("queued", "inferred"),
    }
