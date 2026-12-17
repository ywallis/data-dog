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
