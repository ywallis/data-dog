"""The trigram index for title search: created on Postgres, left out on SQLite."""

import os

import pytest
from sqlalchemy import inspect, select, text

from data_dog.db import Listing, get_session
from data_dog.db.session import _ensure_title_search_index, get_engine

ON_POSTGRES = bool(os.environ.get("DATADOG_TEST_DATABASE_URL"))


def test_sqlite_gets_no_trigram_index(tmp_db):
    if ON_POSTGRES:
        pytest.skip("SQLite only")
    assert "ix_listings_title_trgm" not in {i["name"] for i in inspect(get_engine()).get_indexes("listings")}


@pytest.mark.skipif(not ON_POSTGRES, reason="needs Postgres (DATADOG_TEST_DATABASE_URL)")
def test_postgres_title_search_can_use_the_trigram_index(tmp_db):
    engine = get_engine()
    _ensure_title_search_index(engine)  # a second call changes nothing
    with get_session() as s:
        assert s.scalar(text("SELECT count(*) FROM pg_indexes WHERE indexname = 'ix_listings_title_trgm'")) == 1
        # the index must be on the expression the API's filter compiles to; with scans switched
        # off the planner shows whether it can use the index for exactly that statement
        s.execute(text("SET LOCAL enable_seqscan = off"))
        stmt = select(Listing.id).where(Listing.title.icontains("Audemars Piguet", autoescape=True))
        assert "listings.title ILIKE '%%' ||" in str(stmt.compile(engine))  # what the index must serve
        plan = "\n".join(r[0] for r in s.execute(
            text("EXPLAIN SELECT id FROM listings WHERE title ILIKE '%' || :q || '%' ESCAPE '/'"),
            {"q": "Audemars Piguet"},
        ))
        assert "ix_listings_title_trgm" in plan


@pytest.mark.skipif(not ON_POSTGRES, reason="needs Postgres (DATADOG_TEST_DATABASE_URL)")
def test_postgres_search_is_planned_for_its_own_text(tmp_db):
    """No server-side prepared statements: a generic plan would send a one-letter search through
    the whole trigram index. Twelve searches on one connection must leave none behind."""
    from fastapi.testclient import TestClient

    from data_dog.api import create_app
    from data_dog.scraper import utcnow

    with get_session() as s:
        s.add_all(
            Listing(id=str(i), title=f"Rolex Oyster {i}", category_id=1, first_seen_at=utcnow(), last_seen_at=utcnow())
            for i in range(50)
        )
    api = TestClient(create_app())
    for q in ["Rolex"] * 10 + ["ro", "x"]:
        assert api.get("/listings", params={"q": q, "status": "any"}).json()["total"] == 50
    assert api.get("/listings", params={"q": "50%_x", "status": "any"}).json()["total"] == 0
    with get_engine().connect() as conn:
        assert conn.connection.driver_connection.prepare_threshold is None
        assert conn.scalar(text("SELECT count(*) FROM pg_prepared_statements")) == 0


@pytest.mark.skipif(not ON_POSTGRES, reason="needs Postgres (DATADOG_TEST_DATABASE_URL)")
def test_postgres_index_is_optional_and_not_built_twice(tmp_db, monkeypatch):
    from sqlalchemy import event

    from data_dog import config

    engine = get_engine()
    count = text("SELECT count(*) FROM pg_indexes WHERE indexname = 'ix_listings_title_trgm'")
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX ix_listings_title_trgm"))
    monkeypatch.setattr(config.settings, "title_search_index", False)
    _ensure_title_search_index(engine)
    with engine.connect() as conn:
        assert conn.scalar(count) == 0
    monkeypatch.setattr(config.settings, "title_search_index", True)
    _ensure_title_search_index(engine)
    with engine.connect() as conn:
        assert conn.scalar(count) == 1
    ddl = []
    event.listen(
        engine, "before_cursor_execute", lambda c, cur, st, p, ctx, m: ddl.append(st) if "CREATE" in st else None
    )
    _ensure_title_search_index(engine)  # the index is there: no statement that locks the table
    assert ddl == []
