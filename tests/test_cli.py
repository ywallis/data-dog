from datetime import datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from data_dog import cli, ricardo, scraper
from data_dog.cli import app
from data_dog.config import settings
from data_dog.db import Base, Category, Listing, get_engine, get_session
from data_dog.db.session import reset_engine
from data_dog.scraper import watch as watch_module
from data_dog.scraper.watch import last_full_slot

runner = CliRunner()


class FakeCrawler:
    def __init__(self, client=None, progress=None):
        self.client = client
        self.progress = progress
        self.calls = []
        self.messages = []

    def _say(self, message):
        self.messages.append(message)
        if self.progress:
            self.progress(message)

    def sync_categories_from_sitemap(self):
        self.calls.append(("sync_categories_from_sitemap",))
        self._say("fetching sitemaps")
        return 1700

    def discover_tree(self, slug):
        self.calls.append(("discover_tree", slug))
        self._say(f"{slug}: discovered")
        return 7

    def crawl_category(self, slug, **kwargs):
        self.calls.append(("crawl_category", slug, kwargs))
        self._say(f"crawled {slug}")
        return 1

    def refresh_category(self, slug, **kwargs):
        self.calls.append(("refresh_category", slug, kwargs))
        self._say(f"refreshed {slug}")
        return 1

    def closing_pass(self, slug, **kwargs):
        self.calls.append(("closing_pass", slug, kwargs))
        self._say(f"closing {slug}")
        return 1

    def set_enrich_state(self, session, listing_id, state, error=None, retry_at=None, reason=None):
        self.calls.append(("set_enrich_state", listing_id, state, reason))
        row = session.get(Listing, listing_id)
        if row is None:
            return False
        if reason is not None:
            row.enrich_reason = reason
        row.enrich_state = state
        row.enrich_error = error
        row.enrich_retry_at = retry_at
        return True

    def enrich_listing(self, listing_id, *, lock=None, progress=None):
        self.calls.append(("enrich_listing", listing_id))
        if progress:
            progress(f"enrich {listing_id}: stored")
        with get_session() as session:
            row = session.get(Listing, listing_id)
            if row is not None:
                row.enrich_state = "done"


def patch_crawler(monkeypatch):
    instances = []

    def factory(client=None, progress=None):
        crawler = FakeCrawler(client=client, progress=progress)
        instances.append(crawler)
        return crawler

    monkeypatch.setattr(scraper, "Crawler", factory)
    return instances


class FakeRicardoClient:
    def __init__(self, html=""):
        self.html = html
        self.fetched = []

    def fetch_article_page(self, article_id):
        self.fetched.append(article_id)
        return self.html


def patch_ricardo(monkeypatch, html=""):
    client = FakeRicardoClient(html)
    monkeypatch.setattr(ricardo, "RicardoClient", lambda: client)
    return client


class FakeWatcher:
    def __init__(self, config, echo=None):
        self.config = config
        self.echo = echo
        self.ran = False

    def run(self):
        self.ran = True
        if self.echo:
            self.echo("watch started")


class FakeUrl:
    def __init__(self, url):
        self._url = url

    def get_backend_name(self):
        return "postgresql"


class FakeConnection:
    def __init__(self, context_manager):
        self._cm = context_manager
        self._conn = None

    def __enter__(self):
        self._conn = self._cm.__enter__()
        return self

    def __exit__(self, *exc):
        return self._cm.__exit__(*exc)

    def scalar(self, stmt):
        return self._conn.scalar(stmt)

    def execute(self, stmt, *args, **kwargs):
        if str(stmt).lstrip().upper().startswith("SELECT SETVAL"):
            return None
        return self._conn.execute(stmt, *args, **kwargs)


class PostgresLikeEngine:
    def __init__(self, engine):
        self._engine = engine
        self.url = FakeUrl(engine.url)

    def connect(self):
        return FakeConnection(self._engine.connect())

    def begin(self):
        return FakeConnection(self._engine.begin())


def test_last_full_slot_is_the_latest_zurich_wall_clock_match():
    # 03:00 Zurich is 01:00 UTC in summer (CEST) and 02:00 UTC in winter (CET)
    assert last_full_slot("03:00", datetime(2026, 9, 29, 13, 0)) == datetime(2026, 9, 29, 1, 0)
    assert last_full_slot("03:00", datetime(2026, 9, 29, 0, 59)) == datetime(2026, 9, 28, 1, 0)
    assert last_full_slot("03:00", datetime(2026, 12, 1, 12, 0)) == datetime(2026, 12, 1, 2, 0)
    # the switch to winter time happens at 03:00 on 2026-10-25, so that slot is already CET
    assert last_full_slot("03:00", datetime(2026, 10, 26, 1, 30)) == datetime(2026, 10, 25, 2, 0)


@pytest.mark.parametrize("bad", ["3", "25:00", "ab:cd"])
def test_last_full_slot_rejects_bad_times(bad):
    with pytest.raises(ValueError):
        last_full_slot(bad, datetime(2026, 9, 29))


def test_sync_categories_uses_crawler_and_prints_registered_count(tmp_db, monkeypatch):
    crawlers = patch_crawler(monkeypatch)

    result = runner.invoke(app, ["sync-categories"])

    assert result.exit_code == 0
    assert crawlers[0].calls == [("sync_categories_from_sitemap",)]
    assert "fetching sitemaps" in result.output
    url = get_engine().url.render_as_string(hide_password=True)
    assert f"registered 1700 categories in {url}" in result.output


def test_discover_passes_slug(tmp_db, monkeypatch):
    crawlers = patch_crawler(monkeypatch)

    result = runner.invoke(app, ["discover", "agrar-forst-bauen-79574"])

    assert result.exit_code == 0
    assert crawlers[0].calls == [("discover_tree", "agrar-forst-bauen-79574")]
    assert "agrar-forst-bauen-79574: discovered" in result.output
    assert "touched 7 categories" in result.output


def test_scrape_passes_slugs_offer_type_and_resume(tmp_db, monkeypatch):
    crawlers = patch_crawler(monkeypatch)

    result = runner.invoke(app, ["scrape", "a-1", "b-2", "--offer-type", "auction", "--resume"])

    assert result.exit_code == 0
    assert crawlers[0].calls == [
        ("crawl_category", "a-1", {"resume": True, "offer_type": "auction"}),
        ("crawl_category", "b-2", {"resume": True, "offer_type": "auction"}),
    ]
    assert "crawled a-1" in result.output and "crawled b-2" in result.output

    result = runner.invoke(app, ["scrape", "c-3"])

    assert result.exit_code == 0
    assert crawlers[1].calls == [("crawl_category", "c-3", {"resume": False})]


def test_refresh_passes_slugs_and_horizon(tmp_db, monkeypatch):
    crawlers = patch_crawler(monkeypatch)

    result = runner.invoke(app, ["refresh", "a-1", "b-2", "--horizon", "123.5"])

    assert result.exit_code == 0
    assert crawlers[0].calls == [
        ("refresh_category", "a-1", {"horizon": 123.5}),
        ("refresh_category", "b-2", {"horizon": 123.5}),
    ]
    assert "refreshed a-1" in result.output and "refreshed b-2" in result.output

    result = runner.invoke(app, ["refresh", "c-3"])

    assert result.exit_code == 0
    assert crawlers[1].calls == [("refresh_category", "c-3", {"horizon": settings.refresh_horizon})]


def test_closing_passes_slugs_horizon_and_floor(tmp_db, monkeypatch):
    crawlers = patch_crawler(monkeypatch)

    result = runner.invoke(app, ["closing", "a-1", "b-2", "--horizon", "60", "--floor", "250"])

    assert result.exit_code == 0
    assert crawlers[0].calls == [
        ("closing_pass", "a-1", {"horizon": 60.0, "floor": 250.0}),
        ("closing_pass", "b-2", {"horizon": 60.0, "floor": 250.0}),
    ]
    assert "closing a-1" in result.output and "closing b-2" in result.output

    result = runner.invoke(app, ["closing", "c-3"])

    assert result.exit_code == 0
    assert crawlers[1].calls == [("closing_pass", "c-3", {"horizon": settings.closing_horizon, "floor": None})]


def test_set_floor_sets_resets_and_rejects_unknown_slug(tmp_db):
    with get_session() as session:
        session.add(Category(id=1, name="Agrar", slug="agrar-1"))

    result = runner.invoke(app, ["set-floor", "agrar-1", "750.5"])
    assert result.exit_code == 0
    assert result.output == "agrar-1: closing floor 750.5 CHF\n"
    with get_session() as session:
        assert session.get(Category, 1).outcome_price_floor == 750.5

    result = runner.invoke(app, ["set-floor", "agrar-1"])
    assert result.exit_code == 0
    assert result.output == f"agrar-1: closing floor default ({settings.outcome_price_floor:g} CHF)\n"
    with get_session() as session:
        assert session.get(Category, 1).outcome_price_floor is None

    result = runner.invoke(app, ["set-floor", "missing-9", "100"])
    assert result.exit_code == 1
    assert "unknown category missing-9: run sync-categories or scrape it first" in result.output


def test_watch_passes_options_and_defaults_to_watcher(tmp_db, monkeypatch):
    watchers = []

    def factory(config, echo=None):
        watcher = FakeWatcher(config, echo=echo)
        watchers.append(watcher)
        return watcher

    monkeypatch.setattr(watch_module, "Watcher", factory)

    result = runner.invoke(
        app,
        [
            "watch",
            "a-1",
            "b-2",
            "--every",
            "60",
            "--full-every",
            "7200",
            "--closing-every",
            "300",
            "--full-at",
            "03:15",
        ],
    )

    assert result.exit_code == 0
    watcher = watchers[0]
    assert watcher.ran
    assert watcher.config.slugs == ["a-1", "b-2"]
    assert watcher.config.every == 60
    assert watcher.config.full_every == 7200
    assert watcher.config.closing_every == 300
    assert watcher.config.full_at == "03:15"
    assert "watch started" in result.output

    result = runner.invoke(app, ["watch", "c-3"])

    assert result.exit_code == 0
    assert watchers[1].config.slugs == ["c-3"]
    assert watchers[1].config.every == 3600
    assert watchers[1].config.full_every == 86400
    assert watchers[1].config.closing_every == 600
    assert watchers[1].config.full_at is None


@pytest.mark.parametrize(
    "args",
    [
        ["watch", "a-1", "--full-at", "25:00"],
        ["watch", "a-1", "--full-at", "3"],
        ["watch", "a-1", "--every", "0"],
    ],
)
def test_watch_rejects_bad_options(tmp_db, monkeypatch, args):
    watchers = []
    monkeypatch.setattr(watch_module, "Watcher", lambda config, echo=None: watchers.append(config))

    result = runner.invoke(app, args)

    assert result.exit_code == 2
    assert "Invalid value" in result.output
    assert watchers == []


def test_reapply_offers_reports_verified_count(tmp_db, monkeypatch):
    seen = []

    def fake_reapply(session):
        seen.append(session)
        return 4

    monkeypatch.setattr("data_dog.scraper.crawler.reapply_stored_offer_states", fake_reapply)

    result = runner.invoke(app, ["reapply-offers"])

    assert result.exit_code == 0
    assert len(seen) == 1 and hasattr(seen[0], "get")
    assert result.output == "4 outcomes verified from stored offer states\n"


def test_article_fetches_page_and_prints_title(tmp_db, monkeypatch):
    html = "<html><title> A golden watch </title></html>"
    client = patch_ricardo(monkeypatch, html)

    result = runner.invoke(app, ["article", "999999"])

    assert result.exit_code == 0
    assert client.fetched == ["999999"]
    assert result.output == f"{len(html)} bytes, title: A golden watch\n"

    client.html = "<html>no title</html>"
    result = runner.invoke(app, ["article", "never-crawled"])

    assert result.exit_code == 0
    assert client.fetched == ["999999", "never-crawled"]
    assert result.output == f"{len(client.html)} bytes, title: ?\n"


def test_enrich_skips_missing_rows_and_summarizes_enriched_rows(tmp_db, monkeypatch):
    now = datetime(2026, 1, 1)
    with get_session() as session:
        session.add(
            Listing(
                id="123",
                title="gold watch",
                category_id=1,
                first_seen_at=now,
                last_seen_at=now,
                description_html="<p>desc</p>",
                images=[{"url": "x"}],
                attributes=[{"name": "brand"}],
                article_status="PUBLISHED",
                initial_quantity=2,
                remaining_quantity=1,
                outcome="sold",
                outcome_source="verified",
            )
        )
        session.add(Listing(id="456", title="plain", category_id=1, first_seen_at=now, last_seen_at=now))
    crawlers = patch_crawler(monkeypatch)
    client = patch_ricardo(monkeypatch)

    result = runner.invoke(app, ["enrich", "some-slug-123", "456", "999"])

    assert result.exit_code == 0
    crawler = crawlers[0]
    assert crawler.client is client
    assert crawler.calls == [
        ("set_enrich_state", "123", "queued", "manual"),
        ("enrich_listing", "123"),
        ("set_enrich_state", "456", "queued", "manual"),
        ("enrich_listing", "456"),
        ("set_enrich_state", "999", "queued", "manual"),
    ]
    assert "999: no listing row, skipped" in result.output
    assert "some-slug-123: enrich 123: stored" in result.output
    assert (
        "some-slug-123: done (1 images, 1 attributes, description yes, "
        "offer PUBLISHED 1/2 left, outcome sold (verified))"
    ) in result.output
    assert "456: done (0 images, 0 attributes, description no)" in result.output


def test_copy_sqlite_refuses_sqlite_target(tmp_db, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "database_url", None)
    monkeypatch.setattr(settings, "db_path", tmp_path / "target.db")
    reset_engine()

    result = runner.invoke(app, ["copy-sqlite", str(tmp_path / "source.db")])

    assert result.exit_code == 1
    assert "the target is SQLite: set DATADOG_DATABASE_URL first" in result.output


def test_copy_sqlite_copies_all_tables_including_self_references(tmp_db, tmp_path, monkeypatch):
    source_path = tmp_path / "source.db"
    source_engine = create_engine(f"sqlite:///{source_path}", future=True)
    Base.metadata.create_all(source_engine)
    now = datetime(2026, 1, 1)
    with Session(source_engine) as session:
        session.add_all(
            [
                Category(id=1, slug="root-1"),
                Category(id=2, slug="child-2", parent_id=1),
                Listing(id="L1", title="t", category_id=2, first_seen_at=now, last_seen_at=now),
            ]
        )
        session.commit()

    target_path = tmp_path / "target.db"
    target_engine = create_engine(f"sqlite:///{target_path}", future=True)
    Base.metadata.create_all(target_engine)
    monkeypatch.setattr(cli, "get_engine", lambda: PostgresLikeEngine(target_engine))

    result = runner.invoke(app, ["copy-sqlite", str(source_path), "--batch", "1"])

    assert result.exit_code == 0
    assert "categories: 2 rows" in result.output
    assert "listings: 1 rows" in result.output
    with target_engine.connect() as conn:
        cats = conn.execute(select(Category.id, Category.slug, Category.parent_id).order_by(Category.id)).all()
        assert [tuple(row) for row in cats] == [(1, "root-1", None), (2, "child-2", 1)]
        assert conn.execute(select(Listing.id)).scalars().all() == ["L1"]
    source_engine.dispose()
    target_engine.dispose()


def test_copy_sqlite_refuses_nonempty_target(tmp_db, tmp_path, monkeypatch):
    target_path = tmp_path / "target.db"
    target_engine = create_engine(f"sqlite:///{target_path}", future=True)
    Base.metadata.create_all(target_engine)
    with Session(target_engine) as session:
        session.add(Category(id=1, slug="root-1"))
        session.commit()
    monkeypatch.setattr(cli, "get_engine", lambda: PostgresLikeEngine(target_engine))

    result = runner.invoke(app, ["copy-sqlite", str(tmp_path / "missing-source.db")])

    assert result.exit_code == 1
    assert "already holds rows in the target, nothing copied" in result.output
    target_engine.dispose()


def test_serve_passes_host_port_and_reload_to_uvicorn(tmp_db, monkeypatch):
    calls = []
    monkeypatch.setattr("uvicorn.run", lambda app_path, **kwargs: calls.append((app_path, kwargs)))

    result = runner.invoke(app, ["serve", "--host", "0.0.0.0", "--port", "9000", "--reload"])

    assert result.exit_code == 0
    assert calls == [("data_dog.api:app", {"host": "0.0.0.0", "port": 9000, "reload": True})]

    result = runner.invoke(app, ["serve"])

    assert result.exit_code == 0
    assert calls[-1] == ("data_dog.api:app", {"host": "127.0.0.1", "port": 8000, "reload": False})
