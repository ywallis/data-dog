"""Command line entry point: ``data-dog --help``."""

from __future__ import annotations

import logging
import time

import typer

from .config import settings
from .db import init_db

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
    typer.echo(f"registered {n} categories in {settings.db_path}")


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


@app.command()
def watch(
    slugs: list[str],
    every: int = typer.Option(3600, help="seconds between refresh passes"),
    full_every: int = typer.Option(86400, help="seconds between full crawls; passes in between are refreshes (0 = always full)"),
    closing_every: int = typer.Option(600, help="seconds between closing passes for listings above each category's floor, see set-floor (0 = none)"),
):
    """Keep the given categories current forever: a cheap refresh EVERY seconds, a full crawl
    once per FULL_EVERY seconds (needed to detect listings bought now or withdrawn), and in
    between a closing pass every CLOSING_EVERY seconds for listings above the price floor that
    are about to end (final prices)."""
    from datetime import timedelta

    from sqlalchemy import select

    from .db import Category, ScrapeRun, get_session
    from .ricardo import RateLimitedError
    from .scraper import Crawler, utcnow

    def full_is_due(slug: str) -> bool:
        if full_every <= 0:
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
                if pass_due and full_is_due(slug):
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
def serve(host: str = "127.0.0.1", port: int = 8000, reload: bool = False):
    """Start the query API (docs at /docs)."""
    import uvicorn

    uvicorn.run("data_dog.api:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    app()
