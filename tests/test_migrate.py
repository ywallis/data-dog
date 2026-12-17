"""Schema migration of an existing listings table.

A database created before ``listings`` grew ``source_category_id``, ``enrich_state``,
``outcome_source``, ``enrich_reason`` and ``enrich_updated_at`` must gain those columns, the
backfill rows ``_BACKFILL`` describes and the three indexes when ``init_db`` runs. A second
``init_db`` must change nothing and must not fail.
"""

from datetime import datetime

import pytest
from sqlalchemy import Column, MetaData, Table, inspect, text
from sqlalchemy.dialects import sqlite
from sqlalchemy.schema import CreateTable

from data_dog.db import get_engine, get_session, init_db
from data_dog.db.models import Base, Listing, PriceObservation, ScrapeRun
from data_dog.db.session import reset_engine

MIGRATED_COLUMNS = {"source_category_id", "enrich_state", "outcome_source", "enrich_reason", "enrich_updated_at"}

EARLIER = datetime(2026, 11, 1, 12, 0)
LATER = datetime(2026, 12, 1, 12, 0)
NEWEST = datetime(2026, 12, 15, 12, 0)


def _old_listings_ddl(missing) -> str:
    """CREATE TABLE listings without ``missing`` columns, taken from the current model."""
    old = Table(
        "listings",
        MetaData(),
        *[
            Column(
                col.name,
                col.type,
                nullable=col.nullable,
                primary_key=col.primary_key,
                server_default=col.server_default,
            )
            for col in Listing.__table__.columns
            if col.name not in missing
        ],
    )
    return str(CreateTable(old).compile(dialect=sqlite.dialect()))


def _legacy_listing(listing_id: str, **values) -> dict:
    row = {
        "id": listing_id,
        "title": "legacy listing",
        "category_id": 42,
        "has_auction": 0,
        "has_buy_now": 1,
        "bids_count": 0,
        "status": "active",
        "missed_runs": 0,
        "is_promo": 0,
        "first_seen_at": EARLIER,
        "last_seen_at": NEWEST,
    }
    row.update(values)
    return row


def _seed_legacy(engine) -> None:
    """Rows that exercise every backfill of _BACKFILL, limited to the columns the old table has."""
    rows = [
        # observed three times: the latest observation whose run has a category must win
        _legacy_listing("listing-a", outcome="sold", enrich_state="done", enriched_at=EARLIER),
        # a failed enrichment: no enriched_at, so enrich_retry_at is the best time we have
        _legacy_listing("listing-b", enrich_state="failed", enrich_retry_at=LATER),
        # neither closed nor enriched: nothing to backfill
        _legacy_listing("listing-c", enriched_at=LATER, enrich_retry_at=EARLIER),
        # enriched once and retried later: enriched_at must beat enrich_retry_at
        _legacy_listing(
            "listing-d", outcome="withdrawn", enrich_state="done", enriched_at=EARLIER, enrich_retry_at=LATER
        ),
    ]
    existing = {col["name"] for col in inspect(engine).get_columns("listings")}
    with engine.begin() as conn:
        for row in rows:
            values = {name: value for name, value in row.items() if name in existing}
            columns = ", ".join(values)
            placeholders = ", ".join(f":{name}" for name in values)
            params = {
                name: value.isoformat(sep=" ") if isinstance(value, datetime) else value
                for name, value in values.items()
            }
            conn.execute(text(f"INSERT INTO listings ({columns}) VALUES ({placeholders})"), params)

    with get_session() as s:
        s.add_all([
            ScrapeRun(id=1, category_id=100, slug="first", started_at=EARLIER),
            ScrapeRun(id=2, category_id=200, slug="second", started_at=LATER),
            # a run with no category says nothing about where its listings were found
            ScrapeRun(id=3, category_id=None, slug="uncategorised", started_at=NEWEST),
        ])
        s.flush()  # observations reference these runs
        s.add_all([
            PriceObservation(listing_id="listing-a", observed_at=EARLIER, run_id=1),
            PriceObservation(listing_id="listing-a", observed_at=LATER, run_id=2),
            # newer, but its run has no category: the backfill must fall back to run 2
            PriceObservation(listing_id="listing-a", observed_at=NEWEST, run_id=3),
            # a NULL run_id joins no run and must not win either
            PriceObservation(listing_id="listing-a", observed_at=NEWEST, run_id=None),
        ])


def _make_legacy_db(tmp_path, monkeypatch, name: str, missing):
    """A database whose listings table lacks ``missing`` while every other table is current."""
    from data_dog import config

    path = tmp_path / name
    monkeypatch.setattr(config.settings, "db_path", path)
    monkeypatch.setattr(config.settings, "database_url", None)  # never touch a real server
    reset_engine()
    engine = get_engine(path)
    others = [table for table in Base.metadata.sorted_tables if table.name != "listings"]
    Base.metadata.create_all(engine, tables=others)
    with engine.begin() as conn:
        conn.execute(text(_old_listings_ddl(missing)))
    _seed_legacy(engine)
    return path, engine


@pytest.fixture()
def old_db(tmp_path, monkeypatch):
    """A database from before any of the migrated columns existed."""
    path, engine = _make_legacy_db(tmp_path, monkeypatch, "old.db", MIGRATED_COLUMNS)
    yield path, engine
    reset_engine()


@pytest.fixture()
def enrich_db(tmp_path, monkeypatch):
    """A database from after enrich_state existed, missing only the reason and the timestamp."""
    path, engine = _make_legacy_db(tmp_path, monkeypatch, "enrich.db", {"enrich_reason", "enrich_updated_at"})
    yield path, engine
    reset_engine()


def _columns(engine) -> set[str]:
    return {col["name"] for col in inspect(engine).get_columns("listings")}


def _indexes(engine) -> set[str]:
    return {index["name"] for index in inspect(engine).get_indexes("listings")}


def _snapshot(engine) -> tuple:
    with engine.connect() as conn:
        rows = [tuple(row) for row in conn.execute(text("SELECT * FROM listings ORDER BY id"))]
    return sorted(_columns(engine)), sorted(_indexes(engine)), rows


def test_init_db_adds_the_columns_an_old_listings_table_lacks(old_db):
    path, engine = old_db
    assert not MIGRATED_COLUMNS & _columns(engine)
    init_db(path)
    after = _columns(engine)
    assert MIGRATED_COLUMNS <= after
    # the migration adds columns, it does not recreate the table
    assert {"id", "title", "category_id", "outcome", "enriched_at", "enrich_retry_at"} <= after


def test_init_db_backfills_outcome_source_and_source_category(old_db):
    path, _engine = old_db
    init_db(path)
    with get_session() as s:
        a, b, c, d = (s.get(Listing, listing_id) for listing_id in ("listing-a", "listing-b", "listing-c", "listing-d"))

    # outcome_source: inferred wherever an outcome was stored
    assert (a.outcome, a.outcome_source) == ("sold", "inferred")
    assert d.outcome_source == "inferred"
    assert c.outcome is None and c.outcome_source is None
    assert b.outcome_source is None

    # source_category_id: the run category of the latest observation that has one
    assert a.source_category_id == 200
    assert b.source_category_id is None  # no observations
    assert c.source_category_id is None


def test_init_db_backfills_enrich_reason_and_enrich_updated_at(enrich_db):
    path, engine = enrich_db
    assert "enrich_state" in _columns(engine)
    init_db(path)
    with get_session() as s:
        a, b, c, d = (s.get(Listing, listing_id) for listing_id in ("listing-a", "listing-b", "listing-c", "listing-d"))

    # enrich_reason: manual wherever enrich_state was stored
    assert a.enrich_reason == "manual"
    assert b.enrich_reason == "manual"
    assert d.enrich_reason == "manual"
    assert c.enrich_state is None and c.enrich_reason is None

    # enrich_updated_at: the best guess for rows enriched before the column existed
    assert a.enrich_updated_at == EARLIER
    assert b.enrich_updated_at == LATER  # enriched_at was NULL
    assert d.enrich_updated_at == EARLIER  # enriched_at beats enrich_retry_at
    assert c.enrich_updated_at is None  # never enriched


def test_init_db_creates_the_backfill_indexes(old_db):
    path, engine = old_db
    assert _indexes(engine) == set()
    init_db(path)
    assert {
        "ix_listings_source_category_id",
        "ix_listings_enrich_state",
        "ix_listings_outcome_source",
    } <= _indexes(engine)


def test_init_db_twice_changes_nothing_and_does_not_fail(old_db):
    path, engine = old_db
    init_db(path)
    # a value written after the first run proves the backfill does not run again
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE listings SET outcome_source = 'verified', enrich_reason = 'verify', "
                "enrich_updated_at = :t WHERE id = 'listing-a'"
            ),
            {"t": LATER.isoformat(sep=" ")},
        )
    first = _snapshot(engine)
    init_db(path)
    assert _snapshot(engine) == first
