import gzip
import os
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def pytest_collection_modifyitems(config, items):
    if not os.environ.get("DATADOG_TEST_DATABASE_URL"):
        return
    for item in items:
        if Path(str(item.fspath)).name == "test_migrate.py":
            item.add_marker(
                pytest.mark.skip(reason="test_migrate.py builds SQLite DDL on purpose; not run on Postgres")
            )


@pytest.fixture(scope="session")
def category_html() -> str:
    with gzip.open(FIXTURES / "agrar-forst-bauen-79574.page1.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


@pytest.fixture(scope="session")
def article_html() -> str:
    with gzip.open(FIXTURES / "jaeger-lecoultre-memovox-gold.article.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


@pytest.fixture(scope="session")
def sold_early_article_html() -> str:
    """An auction (start price 3500 CHF, end date 2026-12-27) that the seller sold for 3000 CHF
    to its one bidder on 2026-12-26, in the RSC page format (2026-12-27)."""
    with gzip.open(FIXTURES / "rolex-milgauss-sold-early.article.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


@pytest.fixture()
def tmp_db(tmp_path, monkeypatch):
    from sqlalchemy import text

    from data_dog import config
    from data_dog.db import session as dbs

    postgres_url = os.environ.get("DATADOG_TEST_DATABASE_URL")
    if postgres_url:
        monkeypatch.setattr(config.settings, "database_url", postgres_url)
        dbs.reset_engine()
        engine = dbs.get_engine()
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        dbs.init_db()
        yield postgres_url
        dbs.reset_engine()
        return

    path = tmp_path / "test.db"
    monkeypatch.setattr(config.settings, "db_path", path)
    monkeypatch.setattr(config.settings, "database_url", None)  # never touch a real server
    dbs.reset_engine()
    dbs.init_db(path)
    yield path
    dbs.reset_engine()


@pytest.fixture(scope="session")
def sold_article_html() -> str:
    """A fixed-price listing bought before its end date, in the RSC page format (2026-12-16)."""
    with gzip.open(FIXTURES / "longines-conquest-sold.article.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


@pytest.fixture(scope="session")
def deleted_article_html() -> str:
    """An auction the seller withdrew before its end date, in the RSC page format (2026-12-16)."""
    with gzip.open(FIXTURES / "rolex-oyster-deleted.article.html.gz", "rt", encoding="utf-8") as f:
        return f.read()


@pytest.fixture(autouse=True)
def inline_jobs(monkeypatch):
    """The API starts crawls and enrichments in threads; run them inline so a test sees the
    result when the request returns. Returns the real function for a test of the threading."""
    import importlib

    app_module = importlib.import_module("data_dog.api.app")
    real = app_module._spawn
    monkeypatch.setattr(app_module, "_spawn", lambda target, *args: target(*args))
    return real
