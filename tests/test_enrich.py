"""Enrichment lifecycle: retries must not waste solves or lose the final state."""

from datetime import timedelta

from data_dog.scraper import Crawler
from data_dog.scraper.crawler import utcnow


def _add_listing(listing_id: str, **values) -> None:
    from data_dog.db import Listing, get_session

    now = utcnow()
    fields = {
        "id": listing_id,
        "title": "t",
        "category_id": 1,
        "first_seen_at": now,
        "last_seen_at": now,
        "enrich_state": "queued",
        "enrich_reason": "manual",
    }
    fields.update(values)
    with get_session() as session:
        session.add(Listing(**fields))


def test_enrich_listing_does_not_fetch_an_unknown_listing(tmp_db):
    messages = []

    class NeverCalledClient:
        calls = 0

        def fetch_article_detail(self, article_id):
            self.calls += 1
            raise AssertionError("an unknown listing must not spend a solve")

    client = NeverCalledClient()
    Crawler(client=client, progress=messages.append).enrich_listing("missing")
    assert client.calls == 0
    assert any("skipped" in message for message in messages)
    assert all("stored" not in message for message in messages)


def test_enrich_listing_does_not_report_stored_when_the_row_vanishes(tmp_db, article_html):
    from data_dog.db import Listing, get_session
    from data_dog.ricardo import parse_article_html

    detail = parse_article_html(article_html)
    _add_listing(detail.id)
    messages = []

    class VanishingClient:
        def __init__(self):
            self.calls = 0

        def fetch_article_detail(self, article_id):
            self.calls += 1
            with get_session() as session:
                row = session.get(Listing, article_id)
                if row is not None:
                    session.delete(row)
            return detail

    client = VanishingClient()
    Crawler(client=client, progress=messages.append).enrich_listing(detail.id)
    assert client.calls == 1
    assert any("skipped" in message for message in messages)
    assert all("stored" not in message for message in messages)
    with get_session() as session:
        assert session.get(Listing, detail.id) is None


def test_enrich_listing_honours_retry_after_above_backoff_max(tmp_db, monkeypatch):
    from data_dog import config
    from data_dog.db import Listing, get_session
    from data_dog.ricardo.client import RateLimitedError

    _add_listing("limited")
    monkeypatch.setattr(config.settings, "enrich_retries", 1)
    monkeypatch.setattr(config.settings, "enrich_backoff", 5.0)
    monkeypatch.setattr(config.settings, "enrich_backoff_max", 100.0)
    sleeps = []
    monkeypatch.setattr("data_dog.scraper.crawler.time.sleep", sleeps.append)

    class LimitedClient:
        def fetch_article_detail(self, article_id):
            raise RateLimitedError("https://www.ricardo.ch/de/a/limited/", 503, 1800.0)

    Crawler(client=LimitedClient(), progress=lambda message: None).enrich_listing("limited")
    assert sleeps == [1800.0]
    with get_session() as session:
        row = session.get(Listing, "limited")
        assert row.enrich_state == "failed"


def test_enrich_listing_retries_a_failed_terminal_state_write(tmp_db, monkeypatch):
    from data_dog.db import Listing, get_session
    from data_dog.ricardo.parser import ParseError

    _add_listing("parse-fail")
    original = Crawler.set_enrich_state
    failures = {"n": 0}

    def flaky(self, session, listing_id, state, *args, **kwargs):
        if state == "failed" and failures["n"] == 0:
            failures["n"] += 1
            raise RuntimeError("database is locked")
        return original(self, session, listing_id, state, *args, **kwargs)

    monkeypatch.setattr(Crawler, "set_enrich_state", flaky)

    class BrokenClient:
        def fetch_article_detail(self, article_id):
            raise ParseError("article not found in __NEXT_DATA__")

    Crawler(client=BrokenClient(), progress=lambda message: None).enrich_listing("parse-fail")
    assert failures["n"] == 1
    with get_session() as session:
        row = session.get(Listing, "parse-fail")
        assert row.enrich_state == "failed" and "ParseError" in row.enrich_error


def test_enrich_listing_retries_storing_a_paid_fetch_without_fetching_again(tmp_db, article_html, monkeypatch):
    from data_dog.db import Listing, get_session
    from data_dog.ricardo import parse_article_html

    detail = parse_article_html(article_html)
    _add_listing(detail.id)
    original = Crawler.store_article_detail
    failures = {"n": 0}

    def flaky(self, session, detail):
        if failures["n"] == 0:
            failures["n"] += 1
            raise RuntimeError("database is locked")
        return original(self, session, detail)

    monkeypatch.setattr(Crawler, "store_article_detail", flaky)

    class Client:
        calls = 0

        def fetch_article_detail(self, article_id):
            self.calls += 1
            return detail

    client = Client()
    Crawler(client=client, progress=lambda message: None).enrich_listing(detail.id)
    assert failures["n"] == 1 and client.calls == 1
    with get_session() as session:
        row = session.get(Listing, detail.id)
        assert row.enrich_state == "done" and row.description_html


def test_enrich_listing_retries_a_failed_queued_state_write_before_retrying(tmp_db, article_html, monkeypatch):
    from data_dog import config
    from data_dog.db import Listing, get_session
    from data_dog.ricardo import parse_article_html
    from data_dog.ricardo.client import ChallengeError

    detail = parse_article_html(article_html)
    _add_listing(detail.id)
    monkeypatch.setattr(config.settings, "enrich_retries", 1)
    monkeypatch.setattr(config.settings, "enrich_backoff", 1.0)
    monkeypatch.setattr(config.settings, "enrich_backoff_max", 100.0)
    sleeps = []
    monkeypatch.setattr("data_dog.scraper.crawler.time.sleep", sleeps.append)
    original = Crawler.set_enrich_state
    failures = {"n": 0}

    def flaky(self, session, listing_id, state, *args, **kwargs):
        if state == "queued" and failures["n"] == 0:
            failures["n"] += 1
            raise RuntimeError("database is locked")
        return original(self, session, listing_id, state, *args, **kwargs)

    monkeypatch.setattr(Crawler, "set_enrich_state", flaky)

    class FlakyClient:
        def __init__(self):
            self.calls = 0

        def fetch_article_detail(self, article_id):
            self.calls += 1
            if self.calls == 1:
                raise ChallengeError("429 challenge")
            return detail

    client = FlakyClient()
    Crawler(client=client, progress=lambda message: None).enrich_listing(detail.id)
    assert failures["n"] == 1
    assert client.calls == 2 and sleeps == [1.0]
    with get_session() as session:
        row = session.get(Listing, detail.id)
        assert row.enrich_state == "done" and row.enriched_at is not None


def test_set_enrich_state_done_clears_retry_at(tmp_db):
    from data_dog.db import Listing, get_session

    future = utcnow() + timedelta(hours=1)
    _add_listing(
        "done",
        enrich_state="queued",
        enrich_error="attempt 1/2: ChallengeError: 429 challenge",
        enrich_retry_at=future,
    )
    crawler = Crawler(client=object(), progress=lambda message: None)
    with get_session() as session:
        assert crawler.set_enrich_state(session, "done", "done", retry_at=future) is True
    with get_session() as session:
        row = session.get(Listing, "done")
        assert row.enrich_state == "done"
        assert row.enrich_retry_at is None
        assert row.enrich_error is None
        assert row.enriched_at is not None
