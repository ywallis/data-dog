from __future__ import annotations

import logging
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from ..config import settings
from .models import Base

log = logging.getLogger(__name__)

_engine = None
_SessionLocal: sessionmaker | None = None


def database_url(db_path: Path | str | None = None) -> str:
    """An explicit db_path (tests) wins over DATADOG_DATABASE_URL, which wins over settings.db_path."""
    if db_path is None and settings.database_url:
        return settings.database_url
    return f"sqlite:///{Path(db_path or settings.db_path)}"


def get_engine(db_path: Path | str | None = None):
    global _engine, _SessionLocal
    if _engine is None:
        url = database_url(db_path)
        if url.startswith("sqlite"):
            _engine = create_engine(url, future=True)

            @event.listens_for(_engine, "connect")
            def _pragmas(dbapi_conn, _):
                cur = dbapi_conn.cursor()
                cur.execute("PRAGMA journal_mode=WAL")  # readers (API) don't block the writer (scraper)
                cur.execute("PRAGMA foreign_keys=ON")
                cur.execute("PRAGMA busy_timeout=5000")
                cur.close()
        else:
            # pre_ping replaces connections the server dropped while a long watch loop slept
            _engine = create_engine(url, future=True, pool_pre_ping=True)

        _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    return _engine


def init_db(db_path: Path | str | None = None) -> None:
    engine = get_engine(db_path)
    Base.metadata.create_all(engine)
    _migrate(engine)
    _ensure_title_search_index(engine)


def _ensure_title_search_index(engine) -> None:
    """A trigram index for the title search of ``GET /listings?q=`` on Postgres. Without it every
    search reads the title of each listing that passes the other filters, and that search is
    most of what the API is asked. ``Listing.title.icontains`` compiles to ``title ILIKE`` on
    Postgres, which a trigram index on the column serves. A query of one or two characters has no trigram and
    still scans. Not being allowed to create the extension is not an error: search stays slow."""
    if engine.dialect.name != "postgresql" or not settings.title_search_index:
        return
    from sqlalchemy import text

    try:
        with engine.begin() as conn:
            conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
            conn.execute(text(
                "CREATE INDEX IF NOT EXISTS ix_listings_title_trgm ON listings USING gin (title gin_trgm_ops)"
            ))
    except Exception as e:
        log.warning("no trigram index for title search (%s); searches scan the listings", e)


# statements that run once, right after _migrate adds the column they belong to
_BACKFILL = {
    ("listings", "source_category_id"): [
        # the crawled root of the latest run that observed each listing
        """UPDATE listings SET source_category_id = (
             SELECT r.category_id FROM price_observations o JOIN scrape_runs r ON r.id = o.run_id
             WHERE o.listing_id = listings.id AND r.category_id IS NOT NULL
             ORDER BY o.observed_at DESC LIMIT 1)""",
        "CREATE INDEX IF NOT EXISTS ix_listings_source_category_id ON listings (source_category_id)",
    ],
    # create_all indexes enrich_state on a fresh database; _migrate only adds the column, so the
    # index an existing database is missing is created here (the model declares index=True)
    ("listings", "enrich_state"): [
        "CREATE INDEX IF NOT EXISTS ix_listings_enrich_state ON listings (enrich_state)",
    ],
    # every outcome stored before verification existed came from the last search observation
    ("listings", "outcome_source"): [
        "CREATE INDEX IF NOT EXISTS ix_listings_outcome_source ON listings (outcome_source)",
        "UPDATE listings SET outcome_source = 'inferred' WHERE outcome IS NOT NULL",
    ],
    ("listings", "enrich_reason"): [
        "UPDATE listings SET enrich_reason = 'manual' WHERE enrich_state IS NOT NULL",
    ],
    # the best guess for rows enriched before the column existed; a failed one has no time at all
    ("listings", "enrich_updated_at"): [
        "UPDATE listings SET enrich_updated_at = COALESCE(enriched_at, enrich_retry_at) WHERE enrich_state IS NOT NULL",
    ],
}


def _migrate(engine) -> None:
    """Add columns that appeared after a database was created (create_all never alters tables)."""
    from sqlalchemy import inspect, text

    insp = inspect(engine)
    for table in Base.metadata.sorted_tables:
        if not insp.has_table(table.name):
            continue
        existing = {c["name"] for c in insp.get_columns(table.name)}
        for col in table.columns:
            if col.name in existing:
                continue
            ddl = f"ALTER TABLE {table.name} ADD COLUMN {col.name} {col.type.compile(engine.dialect)}"
            default = engine.dialect.ddl_compiler(engine.dialect, None).get_column_default_string(col)
            if default is not None:
                ddl += f" DEFAULT {default}"
            with engine.begin() as conn:
                conn.execute(text(ddl))
                for stmt in _BACKFILL.get((table.name, col.name), []):
                    conn.execute(text(stmt))


@contextmanager
def get_session():
    get_engine()
    assert _SessionLocal is not None
    session: Session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def reset_engine() -> None:
    """For tests: forget the cached engine so a new db path can be used."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None
