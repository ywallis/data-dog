"""Control plane: request log, run staleness, the scrape queue and the dashboard page."""

from datetime import timedelta

from fastapi.testclient import TestClient

from data_dog.scraper import Crawler, utcnow

from .test_crawler_and_api import FakeClient

DASHBOARD = {"X-Data-Dog-Client": "dashboard"}


def test_requests_are_logged_per_route_except_the_dashboards_own(tmp_db):
    from data_dog.api import create_app

    api = TestClient(create_app())
    api.get("/health")
    api.get("/listings", params={"q": "traktor"})
    assert api.get("/listings/nope").status_code == 404
    api.get("/health", headers=DASHBOARD)  # the dashboard polling: not recorded
    assert api.get("/dashboard").status_code == 200  # the page itself: not recorded

    rows = api.get("/requests", headers=DASHBOARD).json()
    assert [(r["route"], r["status_code"]) for r in rows] == [
        ("/listings/{listing_id}", 404), ("/listings", 200), ("/health", 200),
    ]
    assert rows[0]["path"] == "/listings/nope" and rows[1]["query"] == "q=traktor"
    assert rows[1]["client"] == "testclient" and rows[1]["duration_ms"] >= 0
    assert [
        r["route"] for r in api.get("/requests", params={"min_status": 400}, headers=DASHBOARD).json()
    ] == ["/listings/{listing_id}"]

    stats = api.get("/requests/stats", params={"hours": 1}, headers=DASHBOARD).json()
    assert stats["total"] == 3 and stats["client_errors"] == 1 and stats["server_errors"] == 0
    assert stats["bucket_seconds"] == 300 and len(stats["buckets"]) in (12, 13)  # 1 h of 5 min columns
    assert sum(b["ok"] + b["client_error"] for b in stats["buckets"]) == 3
    assert {(r["route"], r["count"]) for r in stats["routes"]} == {
        ("/health", 1),
        ("/listings", 1),
        ("/listings/{listing_id}", 1),
    }
    assert stats["clients"][0]["count"] == 3


def test_request_log_drops_old_rows_and_can_be_turned_off(tmp_db, monkeypatch):
    import importlib

    from data_dog import config
    from data_dog.api import create_app
    from data_dog.db import ApiRequest, get_session

    app_module = importlib.import_module("data_dog.api.app")
    with get_session() as s:
        s.add(
            ApiRequest(
                at=utcnow() - timedelta(days=40),
                method="GET",
                route="/health",
                path="/health",
                status_code=200,
                duration_ms=1.0,
            )
        )
    app_module._prune_requests()
    with get_session() as s:
        assert s.query(ApiRequest).count() == 0

    monkeypatch.setattr(config.settings, "request_log_days", 0)
    api = TestClient(create_app())
    api.get("/health")
    assert api.get("/requests").json() == []


def test_running_run_without_recent_pages_is_stale(tmp_db, category_html):
    from data_dog.api import create_app
    from data_dog.db import ScrapeRun, get_session

    # a crawl sets the heartbeat on every page it stores
    run_id = Crawler(client=FakeClient(category_html), progress=lambda m: None).crawl_category(
        "agrar-forst-bauen-79574"
    )
    with get_session() as s:
        assert s.get(ScrapeRun, run_id).updated_at is not None
        s.add(
            ScrapeRun(
                slug="dead", started_at=utcnow() - timedelta(hours=3), updated_at=utcnow() - timedelta(hours=2)
            )
        )
        s.add(ScrapeRun(slug="no-page-yet", started_at=utcnow() - timedelta(hours=1)))
        s.add(ScrapeRun(slug="alive", started_at=utcnow() - timedelta(hours=1), updated_at=utcnow()))

    runs = TestClient(create_app()).get("/runs", params={"status": "running"}).json()
    assert {r["slug"]: r["stale"] for r in runs} == {"dead": True, "no-page-yet": True, "alive": False}


def test_scrape_queue_tracks_jobs_triggered_through_the_api(tmp_db, monkeypatch):
    import importlib

    from data_dog.api import create_app

    app_module = importlib.import_module("data_dog.api.app")
    monkeypatch.setattr(app_module, "_jobs", type(app_module._jobs)(maxlen=100))

    class FakeCrawler:
        def refresh_category(self, slug):
            return 1

        def closing_pass(self, slug):
            raise RuntimeError("ricardo said no")

    monkeypatch.setattr(app_module, "Crawler", FakeCrawler)  # no network
    api = TestClient(create_app())
    first = api.post("/scrape/a-1", params={"mode": "refresh"}).json()
    api.post("/scrape/b-2", params={"mode": "closing"})

    jobs = api.get("/scrape/queue").json()  # the jobs ran inline (conftest.inline_jobs)
    assert [(j["slug"], j["mode"], j["state"]) for j in jobs] == [
        ("b-2", "closing", "failed"),
        ("a-1", "refresh", "done"),
    ]
    assert jobs[0]["error"] == "RuntimeError: ricardo said no"
    assert jobs[1]["id"] == first["job_id"] and jobs[1]["finished_at"] is not None


def test_dashboard_page_is_served_and_hidden_from_the_schema(tmp_db):
    from data_dog.api import create_app

    api = TestClient(create_app())
    r = api.get("/dashboard")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert "<title>data-dog control plane</title>" in r.text
    assert "/dashboard" not in api.get("/openapi.json").json()["paths"]


def test_dashboard_page_is_served_identically_on_repeat_requests(tmp_db):
    from data_dog.api import create_app

    api = TestClient(create_app())
    first = api.get("/dashboard")
    second = api.get("/dashboard")
    assert first.status_code == 200 and second.status_code == 200
    assert "text/html" in first.headers["content-type"]
    assert "text/html" in second.headers["content-type"]
    assert first.text == second.text


def test_enrich_list_shows_requested_listings_newest_first_with_counts(tmp_db, monkeypatch):
    import importlib

    from data_dog.api import create_app
    from data_dog.db import Listing, get_session

    app_module = importlib.import_module("data_dog.api.app")
    now = utcnow()
    with get_session() as s:
        rows = [
            ("done", 30, None),
            ("failed", 10, None),
            ("queued", 1, now + timedelta(minutes=5)),
        ]
        for i, (state, age, retry) in enumerate(rows):
            s.add(Listing(id=str(100 + i), title=f"t{i}", category_id=1, first_seen_at=now, last_seen_at=now,
                          enrich_state=state, enrich_updated_at=now - timedelta(minutes=age), enrich_retry_at=retry))
        s.add(Listing(id="200", title="never asked", category_id=1, first_seen_at=now, last_seen_at=now))
    monkeypatch.setattr(app_module, "_active_enrich", {"102"})  # a thread sleeps until retry_at

    api = TestClient(create_app())
    page = api.get("/enrich").json()
    assert page["counts"] == {"queued": 1, "done": 1, "failed": 1}
    assert [(e["id"], e["state"], e["active"]) for e in page["items"]] == [
        ("102", "queued", True),
        ("101", "failed", False),
        ("100", "done", False),
    ]
    assert page["items"][0]["retry_at"] and page["items"][0]["url"].startswith("https://www.ricardo.ch/")

    failed = api.get("/enrich", params={"state": "failed"}).json()
    assert [e["id"] for e in failed["items"]] == ["101"] and failed["counts"]["done"] == 1


def test_enrich_endpoint_stamps_the_change_time(tmp_db, monkeypatch):
    import importlib

    from data_dog.api import create_app
    from data_dog.db import Listing, get_session

    app_module = importlib.import_module("data_dog.api.app")
    monkeypatch.setattr(app_module, "_run_enrich", lambda listing_id: None)  # no solve
    with get_session() as s:
        s.add(Listing(id="1", title="t", category_id=1, first_seen_at=utcnow(), last_seen_at=utcnow()))
    api = TestClient(create_app())
    assert api.post("/enrich/1").status_code == 202
    [item] = api.get("/enrich").json()["items"]
    assert item["state"] == "queued" and item["updated_at"] is not None


def test_a_queued_crawl_does_not_hold_a_request_thread(tmp_db, monkeypatch, inline_jobs):
    """A crawl that waits for the scrape lock runs in its own thread, so the request that queued
    it returns and the request pool stays free. Run inline, this POST would never return."""
    import importlib
    import threading
    import time

    from data_dog.api import create_app

    app_module = importlib.import_module("data_dog.api.app")
    monkeypatch.setattr(app_module, "_spawn", inline_jobs)  # the real one, in a thread
    monkeypatch.setattr(app_module, "_jobs", type(app_module._jobs)(maxlen=100))

    class FakeCrawler:
        def refresh_category(self, slug):
            return 1

    monkeypatch.setattr(app_module, "Crawler", FakeCrawler)  # no network
    api = TestClient(create_app())
    before = set(threading.enumerate())
    with app_module._scrape_lock:  # another job has the lock
        assert api.post("/scrape/a-1", params={"mode": "refresh"}).status_code == 202
        assert api.get("/scrape/queue").json()[0]["state"] == "queued"
    for t in set(threading.enumerate()) - before:
        if t.name == "run_crawl":
            t.join(5)
    deadline = time.monotonic() + 5
    while api.get("/scrape/queue").json()[0]["state"] != "done" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert api.get("/scrape/queue").json()[0]["state"] == "done"
