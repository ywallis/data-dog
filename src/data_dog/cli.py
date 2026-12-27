"""Command line entry point: ``data-dog --help``."""

from __future__ import annotations

import logging

import typer

from .config import settings
from .db import get_engine, init_db

app = typer.Typer(no_args_is_help=True, help="ricardo.ch category price scraper")


@app.callback()
def _setup(verbose: bool = typer.Option(False, "-v", "--verbose")):
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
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
    offer_type: str | None = typer.Option(
        None, help="auction | fixed_price (partial crawl; does not close missing listings)"
    ),
    resume: bool = typer.Option(False, help="continue the latest failed or stale run of each slug"),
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
    horizon: float = typer.Option(
        settings.refresh_horizon, help="also re-fetch auctions ending within this many seconds"
    ),
):
    """Fetch only listings that are new since the last run or end soon (a few requests instead of
    hundreds). Flags expired listings ended; never flags gone. Falls back to a full crawl for a
    category that was never crawled."""
    from .scraper import Crawler

    crawler = Crawler(progress=typer.echo)
    for slug in slugs:
        crawler.refresh_category(slug, horizon=horizon)


@app.command()
def sweep(
    slugs: list[str] = typer.Argument(..., help="category slugs"),
    floor: float | None = typer.Option(
        None, help="only listings priced at or above this many CHF [default: the category's floor, see set-floor]"
    ),
):
    """Re-fetch every listing above the price floor (one request per 60 listings), so a price
    that a seller changed in the middle of a listing's life is stored. Never flags gone."""
    from .scraper import Crawler

    crawler = Crawler(progress=typer.echo)
    for slug in slugs:
        crawler.sweep_category(slug, floor=floor)


@app.command()
def closing(
    slugs: list[str] = typer.Argument(..., help="category slugs"),
    horizon: float = typer.Option(
        settings.closing_horizon, help="re-fetch listings ending within this many seconds"
    ),
    floor: float | None = typer.Option(
        None, help="only listings priced at or above this many CHF [default: the category's floor, see set-floor]"
    ),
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


@app.command()
def watch(
    slugs: list[str],
    every: int = typer.Option(3600, help="seconds between refresh passes"),
    full_every: int = typer.Option(
        86400, help="seconds between full crawls; passes in between are refreshes (0 = always full)"
    ),
    closing_every: int = typer.Option(
        600, help="seconds between closing passes for listings above each category's floor, see set-floor (0 = none)"
    ),
    full_at: str | None = typer.Option(
        None, help="HH:MM Zurich time: run the daily full crawl then instead of every FULL_EVERY seconds"
    ),
):
    """Keep the given categories current forever: a cheap refresh EVERY seconds, a full crawl
    once per FULL_EVERY seconds or daily at FULL_AT (needed to detect listings bought now or
    withdrawn), and in between a closing pass every CLOSING_EVERY seconds for listings above the
    price floor that are about to end (final prices)."""
    from .scraper.watch import WatchConfig, Watcher

    config = WatchConfig(slugs=slugs, every=every, full_every=full_every, closing_every=closing_every, full_at=full_at)
    try:
        config.validate()
    except ValueError as e:
        raise typer.BadParameter(str(e)) from e
    Watcher(config, echo=typer.echo).run()


@app.command()
def reapply_offers():
    """Verify the outcome of closed listings from the offer state an earlier article fetch stored.
    Makes no request. Use it after a rule change, or for listings enriched before they closed."""
    from .db import get_session
    from .scraper.crawler import reapply_stored_offer_states

    with get_session() as session:
        n = reapply_stored_offer_states(session)
    typer.echo(f"{n} outcomes verified from stored offer states")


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
    article_ids: list[str] = typer.Argument(
        ..., help="ricardo article ids or full slugs, e.g. jaeger-lecoultre-memovox-gold-1331632258"
    ),
):
    """Fetch article page(s) and store the description HTML, image gallery, structured attributes
    and offer state onto each listing row; a closed listing gets its verified outcome. Article
    pages sit behind a Turnstile challenge, so every id costs one solve in a real Chrome (tens of
    seconds): a spot enrichment, not a bulk one. A rate
    limit or challenge is retried with exponential backoff (see DATADOG_ENRICH_RETRIES). The
    listing must already exist from a crawl; an id that was never crawled is reported and
    skipped, because a crawl owns the rest of the row."""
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
            if not crawler.set_enrich_state(session, listing_id, "queued", reason="manual"):
                typer.echo(f"{article_id}: no listing row, skipped")
                continue
        crawler.enrich_listing(listing_id, progress=lambda msg, aid=article_id: typer.echo(f"{aid}: {msg}"))
        with get_session() as session:
            row = session.get(Listing, listing_id)
        description = "yes" if row.description_html else "no"
        summary = f"{len(row.images or [])} images, {len(row.attributes or [])} attributes, description {description}"
        if row.article_status:
            summary += f", offer {row.article_status} {row.remaining_quantity}/{row.initial_quantity} left"
        if row.outcome:
            summary += f", outcome {row.outcome} ({row.outcome_source})"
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
    """Start the query API (docs at /docs) and the control plane (/dashboard). A watch loop
    started from the dashboard runs inside this process and resumes when it restarts."""
    import uvicorn

    uvicorn.run("data_dog.api:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    app()
