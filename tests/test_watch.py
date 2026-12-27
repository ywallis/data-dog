"""The watch loop, and starting, monitoring and stopping it through the API."""

import importlib
import threading
import time
from datetime import timedelta

from fastapi.testclient import TestClient

from data_dog.ricardo.client import RateLimitedError
from data_dog.scraper.watch import WatchConfig, Watcher


class FakeCrawler:
    """Records passes; never touches the network or the scrape_runs table."""

    def __init__(self, fail: dict[str, Exception] | None = None):
        self.calls: list[tuple[str, str]] = []
        self.fail = fail or {}
        self.progress = print

    def _do(self, action, slug):
        self.calls.append((action, slug))
        self.progress(f"{slug}: {action}")
        if slug in self.fail:
            raise self.fail[slug]
        return len(self.calls)

    def crawl_category(self, slug, resume=False, resume_max_age=None):
        self.resume = (resume, resume_max_age)
        return self._do("full", slug)

    def refresh_category(self, slug):
        return self._do("refresh", slug)

    def closing_pass(self, slug, horizon=None):
        return self._do("closing", slug)

    def sweep_category(self, slug):
        self._do("sweep", slug)
        for _ in range(self.sweep_pages):
            self.between_pages()
        return len(self.calls)

    sweep_pages = 0
    between_pages = None


def run_ticks(watcher: Watcher, ticks: int) -> None:
    """Run the loop in a thread and stop it once it has started sleeping ``ticks`` times."""
    t = threading.Thread(target=watcher.run, daemon=True)
    t.start()
    deadline = time.monotonic() + 5
    while sum(m.startswith("sleeping") for _, m in watcher.log) < ticks and time.monotonic() < deadline:
        time.sleep(0.01)
        if watcher.activity == "sleeping":
            watcher._wake.set()  # skip the sleep: the next tick starts at once
    watcher.stop()
    t.join(5)
    assert not t.is_alive()


def test_first_tick_crawls_unknown_categories_then_closing_passes(tmp_db):
    crawler = FakeCrawler()
    w = Watcher(WatchConfig(slugs=["a-1", "b-2"], every=3600, closing_every=600), crawler=crawler)
    run_ticks(w, 2)
    # never crawled, so a full crawl is due; the next tick is within the hour: closing passes
    assert crawler.calls[:4] == [("full", "a-1"), ("full", "b-2"), ("closing", "a-1"), ("closing", "b-2")]
    assert crawler.resume == (True, 6 * 3600)  # a failed full crawl goes on, if it is recent
    assert w.last["a-1"].action in ("full", "closing") and w.last["a-1"].error is None
    assert w.activity == "stopped"


def _done_run(slug, kind, hours_ago):
    from data_dog.db import Category, ScrapeRun, get_session
    from data_dog.scraper.crawler import utcnow

    cid = int(slug.rsplit("-", 1)[-1])
    with get_session() as s:
        if s.get(Category, cid) is None:
            s.add(Category(id=cid, slug=slug))
        s.add(ScrapeRun(slug=slug, category_id=cid, kind=kind, status="done",
                        started_at=utcnow() - timedelta(hours=hours_ago)))


def test_a_sweep_follows_the_refresh_when_the_last_one_is_old(tmp_db, monkeypatch):
    from data_dog import config

    monkeypatch.setattr(config.settings, "price_sweep_every", 6 * 3600.0)
    _done_run("a-1", "full", 7)  # its last full crawl is older than the sweep interval
    _done_run("b-2", "full", 7)
    _done_run("b-2", "sweep", 1)  # swept an hour ago
    crawler = FakeCrawler()
    crawler.sweep_pages = 3
    w = Watcher(WatchConfig(slugs=["a-1", "b-2"], every=3600, full_every=86400, closing_every=600),
                crawler=crawler)
    w._last_closing = float("-inf")
    monkeypatch.setattr(w, "_sweep", lambda slug: (setattr(crawler, "between_pages", w._closing_between_pages),
                                                   crawler.sweep_category(slug))[1])
    run_ticks(w, 1)
    # closing passes of every category ran once between the pages of the sweep, not once a page
    assert crawler.calls == [
        ("refresh", "a-1"), ("sweep", "a-1"), ("closing", "a-1"), ("closing", "b-2"), ("refresh", "b-2"),
    ]
    assert w.last["a-1"].action == "sweep"


def test_no_sweep_when_sweeps_are_off_or_closing_passes_are_recent(tmp_db, monkeypatch):
    from data_dog import config

    _done_run("a-1", "full", 7)
    crawler = FakeCrawler()
    crawler.sweep_pages = 3
    w = Watcher(WatchConfig(slugs=["a-1"], every=3600, full_every=86400, closing_every=600), crawler=crawler)
    monkeypatch.setattr(config.settings, "price_sweep_every", 0.0)
    assert not w.sweep_is_due("a-1")
    monkeypatch.setattr(config.settings, "price_sweep_every", 6 * 3600.0)
    assert w.sweep_is_due("a-1") and not w.sweep_is_due("never-crawled-9")
    assert w._sweep("a-1") and crawler.between_pages is None
    assert crawler.calls == [("sweep", "a-1")]  # the sweep took less than closing_every: no closing pass


def test_a_failing_category_does_not_stop_the_others(tmp_db):
    crawler = FakeCrawler(fail={"a-1": RuntimeError("boom")})
    w = Watcher(WatchConfig(slugs=["a-1", "b-2"], closing_every=0), crawler=crawler)
    run_ticks(w, 1)
    assert [s for _, s in crawler.calls[:2]] == ["a-1", "b-2"]
    assert w.last["a-1"].error == "RuntimeError: boom" and w.last["b-2"].error is None


def test_a_rate_limit_ends_the_tick_and_the_pass_runs_again_after_the_wait(tmp_db):
    crawler = FakeCrawler(fail={"b-2": RateLimitedError("https://www.ricardo.ch/de/c/b-2/", 429, 900)})
    # no closing passes, so the tick is the hour: the loop must sleep the named 900s, not 3600s
    w = Watcher(WatchConfig(slugs=["a-1", "b-2", "c-3"], every=3600, closing_every=0), crawler=crawler)
    t = threading.Thread(target=w.run, daemon=True)
    t.start()
    wait_for(lambda: any("sleeping 900s" in m for _, m in w.log))
    # c-3 was not asked for: ricardo had just named a wait
    assert [s for _, s in crawler.calls] == ["a-1", "b-2"]
    assert w.rate_limited_until is not None
    crawler.fail.clear()  # the wait is over
    w._wake.set()
    wait_for(lambda: "c-3" in w.last)
    w.stop()
    t.join(5)
    # the pass goes on where the rate limit ended it: a-1 had its crawl and is not asked again
    assert crawler.calls[2:4] == [("full", "b-2"), ("full", "c-3")]
    assert ("full", "a-1") not in crawler.calls[1:4]


def test_stop_aborts_a_pass_at_its_next_progress_message(tmp_db):
    crawler = FakeCrawler()
    w = Watcher(WatchConfig(slugs=["a-1", "b-2"]), crawler=crawler)
    crawler.crawl_category = lambda slug, **kw: (w.stop(), crawler.progress("page 10"))  # stop arrives mid-pass
    w.run()
    assert "a-1" in w.last and "watch stopped" in w.last["a-1"].error
    assert "b-2" not in w.last


def test_adding_a_category_runs_its_pass_right_away(tmp_db):
    crawler = FakeCrawler()
    w = Watcher(WatchConfig(slugs=["a-1"], every=3600, closing_every=600), crawler=crawler)
    t = threading.Thread(target=w.run, daemon=True)
    t.start()
    wait_for(lambda: w.activity == "sleeping")
    w.reconfigure(WatchConfig(slugs=["a-1", "b-2"], every=3600, closing_every=600))
    wait_for(lambda: "b-2" in w.last)
    w.stop()
    t.join(5)
    # without the forced pass the new category would only get closing passes until the next hour
    assert crawler.calls[:3] == [("full", "a-1"), ("full", "a-1"), ("full", "b-2")]


def _api(monkeypatch):
    from data_dog.api import create_app

    app_module = importlib.import_module("data_dog.api.app")
    crawler = FakeCrawler()
    monkeypatch.setattr(app_module, "Crawler", lambda: crawler)
    monkeypatch.setattr(app_module, "_watcher", None)
    monkeypatch.setattr(app_module, "_watch_thread", None)
    return app_module, crawler, create_app()


def wait_for(cond, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert cond()


def test_watch_is_started_monitored_and_stopped_through_the_api(tmp_db, monkeypatch):
    app_module, _crawler, app = _api(monkeypatch)
    api = TestClient(app)
    assert api.get("/watch").json()["config"] is None

    assert api.put("/watch", json={"slugs": []}).status_code == 422
    assert api.put("/watch", json={"slugs": ["a-1"], "full_at": "25:00"}).status_code == 422

    r = api.put("/watch", json={"slugs": ["a-1"], "every": 3600, "closing_every": 600, "full_at": "03:00"})
    assert r.status_code == 200 and r.json()["enabled"] and r.json()["config"]["full_at"] == "03:00"
    wait_for(lambda: api.get("/watch").json()["activity"] == "sleeping")
    w = api.get("/watch").json()
    assert w["running"] and w["sleeping_until"] is not None
    assert [(s["slug"], s["action"]) for s in w["slugs"]] == [("a-1", "full")]
    assert any(line["message"] == "a-1: full" for line in w["log"])

    # a change goes to the running loop instead of a second one
    thread = app_module._watch_thread
    api.put("/watch", json={"slugs": ["a-1", "b-2"]})
    assert app_module._watch_thread is thread
    wait_for(lambda: any(s["slug"] == "b-2" for s in api.get("/watch").json()["slugs"]))

    w = api.delete("/watch").json()
    assert not w["enabled"]
    thread.join(5)
    w = api.get("/watch").json()
    assert not w["running"] and w["activity"] == "stopped" and w["config"]["slugs"] == ["a-1", "b-2"]


def test_an_enabled_watch_starts_again_with_the_api(tmp_db, monkeypatch):
    app_module, crawler, app = _api(monkeypatch)
    app_module._save_watch(WatchConfig(slugs=["a-1"]), enabled=True)
    with TestClient(app) as api:  # the context manager runs the lifespan
        wait_for(lambda: ("full", "a-1") in crawler.calls)
        assert api.get("/watch").json()["running"]
    app_module._watch_thread.join(5)  # shutdown stopped it
    assert not app_module._watch_thread.is_alive()

    app_module._save_watch(None, enabled=False)
    monkeypatch.setattr(app_module, "_watcher", None)
    monkeypatch.setattr(app_module, "_watch_thread", None)
    with TestClient(app) as api:
        assert not api.get("/watch").json()["running"]


def test_with_full_at_a_run_from_before_the_slot_is_not_resumed(tmp_db):
    """It would end as done with a start time before the slot, and the slot's crawl would run twice."""
    from datetime import UTC

    from data_dog import config
    from data_dog.scraper import utcnow
    from data_dog.scraper.watch import ZURICH

    plain = Watcher(WatchConfig(slugs=["a-1"]), crawler=FakeCrawler())
    assert plain._resume_max_age() == config.settings.watch_resume_max_age
    slot = (utcnow().replace(tzinfo=UTC).astimezone(ZURICH) - timedelta(minutes=10)).strftime("%H:%M")
    age = Watcher(WatchConfig(slugs=["a-1"], full_at=slot), crawler=FakeCrawler())._resume_max_age()
    assert 9 * 60 <= age <= 11 * 60


def test_latest_run_lookups_ask_the_database_for_one_row(tmp_db):
    """``.first()`` reads one row, but without LIMIT the driver has fetched every run by then."""
    from sqlalchemy import event

    from data_dog.db import Category, ScrapeRun, get_session
    from data_dog.db.session import get_engine
    from data_dog.scraper import Crawler, utcnow

    with get_session() as s:
        s.add(Category(id=1, slug="a-1"))
        s.flush()
        s.add_all(ScrapeRun(slug="a-1", category_id=1, started_at=utcnow(), status="done") for _ in range(3))
    statements = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if "FROM scrape_runs" in statement:
            statements.append(statement)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", record)
    try:
        crawler = Crawler(client=object(), progress=lambda m: None)
        with get_session() as s:
            assert crawler.last_completed_run(s, 1) is not None
        assert crawler.find_resumable_run("a-1") is None
        assert not Watcher(WatchConfig(slugs=["a-1"]), crawler=FakeCrawler()).full_is_due("a-1")
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(statements) >= 3 and all("LIMIT" in s or "max(" in s.lower() for s in statements)
