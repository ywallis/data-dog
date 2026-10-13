"""Command line entry point: ``data-dog --help``."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import typer

from .config import settings
from .db import get_engine, init_db

ZURICH = ZoneInfo("Europe/Zurich")

app = typer.Typer(no_args_is_help=True, help="ricardo.ch category price scraper")


@app.callback()
def _setup(verbose: bool = typer.Option(False, "-v", "--verbose")):
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    init_db()


@app.command()
def sync_categories():
    """Load all ~1700 category slugs and item counts from ricardo's sitemaps."""
    from .scraper import Crawler

    n = Crawler(progress=typer.echo).sync_categories_from_sitemap()
    typer.echo(f"registered {n} categories in {get_engine().url.render_as_string(hide_password=True)}")


@app.command()
def discover(slug: str):
    """Fetch the sub-category tree below SLUG (one request per non-leaf category)."""
    from .scraper import Crawler

    n = Crawler(progress=typer.echo).discover_tree(slug)
    typer.echo(f"touched {n} categories")


@app.command()
def scrape(
    slugs: list[str] = typer.Argument(..., help="category slugs, e.g. agrar-forst-bauen-79574"),
    offer_type: str | None = typer.Option(None, help="auction | fixed_price (partial crawl; does not close missing listings)"),
    resume: bool = typer.Option(False, help="continue the latest failed run of each slug from where it stopped"),
):
    """Crawl one or more categories (including their sub-categories) and store all prices."""
    from .scraper import Crawler

    crawler = Crawler(progress=typer.echo)
    for slug in slugs:
        params = {"offer_type": offer_type} if offer_type else {}
        crawler.crawl_category(slug, resume=resume, **params)


@app.command()
def refresh(
    slugs: list[str] = typer.Argument(..., help="category slugs"),
    horizon: float = typer.Option(settings.refresh_horizon, help="also re-fetch auctions ending within this many seconds"),
):
    """Fetch only listings that are new since the last run or end soon (a few requests instead of
    hundreds). Flags expired listings ended; never flags gone. Falls back to a full crawl for a
    category that was never crawled."""
    from .scraper import Crawler

    crawler = Crawler(progress=typer.echo)
    for slug in slugs:
        crawler.refresh_category(slug, horizon=horizon)


@app.command()
def closing(
    slugs: list[str] = typer.Argument(..., help="category slugs"),
    horizon: float = typer.Option(settings.closing_horizon, help="re-fetch listings ending within this many seconds"),
    floor: float | None = typer.Option(None, help="only listings priced at or above this many CHF [default: the category's floor, see set-floor]"),
):
    """Observe listings above the price floor minutes before they end (about one request per
    category), so sold / unsold outcomes and final prices come from a fresh observation."""
    from .scraper import Crawler

    crawler = Crawler(progress=typer.echo)
    for slug in slugs:
        crawler.closing_pass(slug, horizon=horizon, floor=floor)


@app.command()
def set_floor(
    slug: str,
    floor: float | None = typer.Argument(None, help="CHF; leave out to fall back to DATADOG_OUTCOME_PRICE_FLOOR"),
):
    """Set the closing pass price floor of one category (used by `closing` and `watch`)."""
    from sqlalchemy import select

    from .db import Category, get_session

    with get_session() as session:
        cat = session.scalars(select(Category).where(Category.slug == slug)).first()
        if cat is None:
            typer.echo(f"unknown category {slug}: run sync-categories or scrape it first", err=True)
            raise typer.Exit(1)
        cat.outcome_price_floor = floor
    shown = f"{floor:g} CHF" if floor is not None else f"default ({settings.outcome_price_floor:g} CHF)"
    typer.echo(f"{slug}: closing floor {shown}")


def last_full_slot(full_at: str, now: datetime) -> datetime:
    """Latest moment at or before ``now`` (naive UTC) whose Zurich wall clock reads ``full_at``
    (HH:MM), as naive UTC. A full crawl is due once none has started since then."""
    hour, minute = (int(x) for x in full_at.split(":"))
    local = now.replace(tzinfo=UTC).astimezone(ZURICH)
    slot = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot > local:
        slot -= timedelta(days=1)  # aware arithmetic keeps the wall clock across DST changes
    return slot.astimezone(UTC).replace(tzinfo=None)


@app.command()
def watch(
    slugs: list[str],
    every: int = typer.Option(3600, help="seconds between refresh passes"),
    full_every: int = typer.Option(86400, help="seconds between full crawls; passes in between are refreshes (0 = always full)"),
    closing_every: int = typer.Option(600, help="seconds between closing passes for listings above each category's floor, see set-floor (0 = none)"),
    full_at: str | None = typer.Option(None, help="HH:MM Zurich time: run the daily full crawl then instead of every FULL_EVERY seconds"),
):
    """Keep the given categories current forever: a cheap refresh EVERY seconds, a full crawl
    once per FULL_EVERY seconds or daily at FULL_AT (needed to detect listings bought now or
    withdrawn), and in between a closing pass every CLOSING_EVERY seconds for listings above the
    price floor that are about to end (final prices)."""
    from sqlalchemy import select

    from .db import Category, ScrapeRun, get_session
    from .ricardo import RateLimitedError
    from .scraper import Crawler, utcnow

    if full_at is not None:
        try:
            last_full_slot(full_at, utcnow())
        except ValueError:
            raise typer.BadParameter(f"expected HH:MM, got {full_at!r}", param_hint="--full-at")

    def full_is_due(slug: str) -> bool:
        if full_at is None and full_every <= 0:
            return True
        with get_session() as session:
            cat = session.scalars(select(Category).where(Category.slug == slug)).first()
            if cat is None:
                return True
            last = session.scalars(
                select(ScrapeRun.started_at)
                .where(ScrapeRun.category_id == cat.id, ScrapeRun.status == "done", ScrapeRun.kind == "full")
                .order_by(ScrapeRun.started_at.desc())
            ).first()
        if full_at is not None:
            return last is None or last < last_full_slot(full_at, utcnow())
        return last is None or last < utcnow() - timedelta(seconds=full_every)

    crawler = Crawler(progress=typer.echo)
    tick = closing_every if 0 < closing_every < every else every
    # a closing pass must see everything that ends before the next tick, plus slack for a slow tick
    closing_horizon = max(settings.closing_horizon, tick + 300)
    last_pass = float("-inf")
    while True:
        started = time.monotonic()
        penalty = 0.0
        pass_due = started - last_pass >= every
        for slug in slugs:
            try:
                # with --full-at the slot is checked every tick, so the crawl starts on time
                if (pass_due or full_at is not None) and full_is_due(slug):
                    crawler.crawl_category(slug)
                elif pass_due:
                    crawler.refresh_category(slug)
                elif closing_every > 0:
                    crawler.closing_pass(slug, horizon=closing_horizon)
            except RateLimitedError as e:  # ricardo named a wait: back off the whole loop
                penalty = max(penalty, e.retry_after)
                typer.echo(f"{slug}: rate limited, {e}", err=True)
            except Exception as e:  # keep the loop alive; the run row has the error
                typer.echo(f"{slug}: FAILED {e}", err=True)
        if pass_due:
            last_pass = started
        sleep = max(penalty, tick - (time.monotonic() - started), 0.0)
        typer.echo(f"sleeping {sleep:.0f}s")
        time.sleep(sleep)


@app.command()
def article(article_id: str):
    """Fetch one article page and print its title. Article pages sit behind a Turnstile
    challenge, so a challenged call costs one solve in a real Chrome (tens of seconds); a spot
    check, not a bulk fetch, and a quick way to see whether this IP is in Cloudflare's good
    graces."""
    import re

    from .ricardo import RicardoClient

    html = RicardoClient().fetch_article_page(article_id)
    m = re.search(r"<title>(.*?)</title>", html, re.DOTALL)
    typer.echo(f"{len(html)} bytes, title: {m.group(1).strip() if m else '?'}")


@app.command()
def enrich(
    article_ids: list[str] = typer.Argument(..., help="ricardo article ids or full slugs, e.g. jaeger-lecoultre-memovox-gold-1331632258"),
):
    """Fetch article page(s) and store the description HTML, image gallery and structured
    attributes onto each listing row. Article pages sit behind a Turnstile challenge, so every id
    costs one solve in a real Chrome (tens of seconds): a spot enrichment, not a bulk one. A rate
    limit or challenge is retried with exponential backoff (see DATADOG_ENRICH_RETRIES). The
    listing must already exist from a crawl; an id that was never crawled is reported and skipped,
    because a crawl owns the rest of the row."""
    import re

    from .db import Listing, get_session
    from .ricardo import RicardoClient
    from .scraper import Crawler

    client = RicardoClient()
    crawler = Crawler(client=client, progress=typer.echo)
    for article_id in article_ids:
        # the row keys on the numeric ricardo id; a full slug ends in "-<id>", so take the trailing digits
        m = re.search(r"(\d+)$", article_id)
        listing_id = m.group(1) if m else article_id
        with get_session() as session:
            if not crawler.set_enrich_state(session, listing_id, "queued"):
                typer.echo(f"{article_id}: no listing row, skipped")
                continue
        crawler.enrich_listing(listing_id, progress=lambda msg, aid=article_id: typer.echo(f"{aid}: {msg}"))
        with get_session() as session:
            row = session.get(Listing, listing_id)
        summary = f"{len(row.images or [])} images, {len(row.attributes or [])} attributes, description {'yes' if row.description_html else 'no'}"
        typer.echo(f"{article_id}: {row.enrich_state} ({summary})")


@app.command()
def copy_sqlite(
    source: str = typer.Argument("data-dog.db", help="SQLite file to copy from"),
    batch: int = typer.Option(5000, help="rows per insert"),
):
    """Copy every table of a SQLite file into the configured database (DATADOG_DATABASE_URL).
    Refuses to run when the target already holds rows, so it cannot double a copy."""
    from sqlalchemy import bindparam, create_engine, func, insert, select, text, update

    from .db import Base

    src = create_engine(f"sqlite:///{source}", future=True)
    dst = get_engine()
    if dst.url.get_backend_name() == "sqlite":
        typer.echo("the target is SQLite: set DATADOG_DATABASE_URL first", err=True)
        raise typer.Exit(1)
    with dst.connect() as conn:
        for table in Base.metadata.sorted_tables:
            if conn.scalar(select(func.count()).select_from(table)):
                typer.echo(f"{table.name} already holds rows in the target, nothing copied", err=True)
                raise typer.Exit(1)
    # sorted_tables puts parents before children, so foreign keys hold at every insert
    with src.connect() as s, dst.begin() as d:
        for table in Base.metadata.sorted_tables:
            # a column pointing into its own table (categories.parent_id) may reference a row
            # that comes later, so it is inserted empty and filled in once every row is there
            self_refs = [c.name for c in table.columns if any(fk.column.table is table for fk in c.foreign_keys)]
            (pk,) = [c.name for c in table.primary_key.columns]
            n = 0
            for chunk in s.execute(select(table)).mappings().partitions(batch):
                d.execute(insert(table), [{**r, **dict.fromkeys(self_refs)} for r in chunk])
                n += len(chunk)
            for col in self_refs:
                rows = s.execute(select(table.c[pk], table.c[col]).where(table.c[col].is_not(None))).all()
                if rows:
                    d.execute(
                        update(table).where(table.c[pk] == bindparam("_pk")).values({col: bindparam("_v")}),
                        [{"_pk": k, "_v": v} for k, v in rows],
                    )
            typer.echo(f"{table.name}: {n} rows")
            # explicit ids bypass the sequence, so move it past the highest copied id
            if table.c[pk].type.python_type is int:
                d.execute(text(
                    f"SELECT setval(pg_get_serial_sequence('{table.name}', '{pk}'), "
                    f"COALESCE((SELECT MAX({pk}) FROM {table.name}), 0) + 1, false)"
                ))


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000, reload: bool = False):
    """Start the query API (docs at /docs)."""
    import uvicorn

    uvicorn.run("data_dog.api:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    app()
