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
def watch(slugs: list[str], every: int = typer.Option(3600, help="seconds between crawls")):
    """Re-crawl the given categories forever, EVERY seconds apart."""
    from .scraper import Crawler

    crawler = Crawler(progress=typer.echo)
    while True:
        started = time.monotonic()
        for slug in slugs:
            try:
                crawler.crawl_category(slug)
            except Exception as e:  # keep the loop alive; the run row has the error
                typer.echo(f"{slug}: FAILED {e}", err=True)
        sleep = max(0.0, every - (time.monotonic() - started))
        typer.echo(f"sleeping {sleep:.0f}s")
        time.sleep(sleep)


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000, reload: bool = False):
    """Start the query API (docs at /docs)."""
    import uvicorn

    uvicorn.run("data_dog.api:app", host=host, port=port, reload=reload)


if __name__ == "__main__":
    app()
