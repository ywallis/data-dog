# data-dog

Scrapes current prices from ricardo.ch categories, keeps them in SQLite, and exposes a small
HTTP API that other agents can query.

## Quick start

```bash
uv sync
uv run data-dog sync-categories                  # ~1700 categories + ricardo's item counts (2 requests)
uv run data-dog scrape agrar-forst-bauen-79574   # crawl one category incl. sub-categories (~8 min for 28k items)
uv run data-dog serve                            # API on http://127.0.0.1:8000, docs at /docs
uv run data-dog watch agrar-forst-bauen-79574 --every 3600   # re-crawl hourly, forever
```

Find slugs with `curl 'localhost:8000/categories?q=laptop'` after `sync-categories`, or copy them
from a ricardo.ch URL (`/de/c/<slug>/`).

## API

| Endpoint | Purpose |
|---|---|
| `GET /listings` | filter by `category_id` (subtree by default), `type=auction\|buy_now`, `min_price`, `max_price`, `q`, `condition`, `ending_before`, `started_after` (new on ricardo since), `first_seen_after` (new to the database since), `seen_after`, `status`; sort by price / ending soon / newest / most bids; paginated |
| `GET /listings/{id}` | one listing |
| `GET /listings/{id}/history` | price observations over time |
| `GET /categories` | search categories (`q`, `parent_id`, `scraped_only`) |
| `GET /categories/{id}/stats` | count / min / max / mean / median of current prices, split auction vs buy-now |
| `POST /scrape/{slug}` | queue a crawl (one runs at a time) |
| `GET /runs`, `GET /runs/{id}` | crawl history and status |
| `GET /health` | row counts and last run time |

`current_price` is the running bid for auctions and the fixed price otherwise. All prices are CHF.

A quarter of listings are hybrids: an auction with a buy-now option. The `type` parameter picks
the price basis for `min_price`, `max_price` and price sorting, and the response says which one
was used in `price_basis`: `type=buy_now` uses `buy_now_price`, `type=auction` uses `bid_price`,
`type=any` uses `current_price`. Hybrids match both `auction` and `buy_now`. The stats endpoint
follows the same rule and reports `hybrid_count`.

Every listing carries `start_date` (ricardo's listing start), `first_seen_at` (first stored by a
crawl) and `last_seen_at`. For "what is new since X" prefer `started_after`: it does not depend on
crawl timing. `first_seen_after` answers "what did the scraper discover since X" and is one crawl
interval coarse. Example, new active watch listings since yesterday evening, newest first:

```
GET /listings?category_id=81990&started_after=2026-09-19T18:00:00&sort=newest
```

## How it works

**Access.** ricardo.ch fronts everything with a Cloudflare managed challenge: plain `curl`,
`requests` and headless Chromium all get a captcha page. `curl_cffi` impersonating Chrome's TLS
fingerprint passes it with no JavaScript, so the scraper is plain HTTP at ~1 request/second.

**Rate limits are per session, not per IP.** After roughly 150 requests at 1 request/second a
session starts getting HTTP 429 while a brand-new session (fresh cookies) is served immediately.
The client therefore starts a new session every 100 requests (`DATADOG_SESSION_ROTATE_EVERY`), and
on a 429 it rotates, honours `Retry-After`, and permanently grows its request interval by 1.5x
(up to `DATADOG_MAX_REQUEST_INTERVAL`). With that in place a 718-page crawl ran with zero 429s.
Keep `DATADOG_MIN_REQUEST_INTERVAL` at 1.0 or above.

**Resuming.** A failed run keeps everything it stored. `data-dog scrape <slug> --resume` continues
the latest failed run of that slug from the next page, keeping its original start time so that
listings seen before the failure are not closed as missing.

**Data source.** Category pages are Next.js app-router pages. The HTML embeds the full search
response inside the React Server Component stream (`self.__next_f.push(...)`) as a dehydrated
react-query entry with key `srp-data`. It contains, per page:

* 60 articles with `id, title, categoryId, bidPrice, buyNowPrice, hasAuction, hasBuyNow,
  bidsCount, startDate, endDate, conditionKey, sellerId, isPromo`;
* `totalArticlesCount`, `config.pageSize` (60), `config.backendPageLimit` (1000 pages);
* the breadcrumb path with each ancestor's direct children;
* item counts for every category on the site (`categoryCounts`, ~1700 entries).

So there is no need to open item pages, and no undocumented JSON API to depend on. Parsing lives in
`src/data_dog/ricardo/parser.py`; if ricardo changes its frontend, that is the file to fix.

**Pagination.** `?page=N` works up to the backend limit of 1000 pages x 60 = 60'000 items per
query, but it is only *stable* for shallow queries: pages up to ~120 return identical items on
refetch, page 300 of a 43'000-item category lost 4-16 of 60 items per fetch, and a full-depth
crawl of watches missed ~8% of listings at random. So the crawler never pages deep. A category
above 6'000 items (`DATADOG_MAX_ITEMS_PER_QUERY`) is split into price slices with
`range_filters.price.min` / `range_filters.price.max`: one probe request per range, halve the
range (geometrically) while it is too big, page through each slice that fits. A single price
point that is still too big (1-franc auctions) is split by `offer_type`. Slices overlap on
boundary prices, which the upsert absorbs; nothing can fall between them. A category page
includes items of all sub-categories; above 60'000 items the crawler recurses into children.

**Order.** `sort=newest` (start date descending), `sort=close_to_end` and `sort=most_bids` work as
URL parameters (promoted listings always come first regardless). Crawls use `newest`: listings that
arrive during a crawl push the rest to later pages, which only produces duplicates that the upsert
absorbs. In the default order about 2% of listings shifted between pages during a 14-minute crawl
and were missed, which then showed up as false `gone` flags. With `newest` only listings that end
during the crawl can be missed. Even so about 0.8% of a big category is missed per pass, so a
listing is flagged `gone` only after two consecutive misses.

**Filters** known to work as URL parameters: `offer_type=auction|fixed_price`,
`item_condition=new_original_package|new_see_description|used|defekt|antik`,
`seller_type=individual|professionnal`, `range_filters.price.min=<chf>&range_filters.price.max=<chf>`
(other spellings of the price filter are ignored or return HTTP 500).

**Storage.** SQLite in WAL mode (`data-dog.db`, override with `DATADOG_DB_PATH`) so the API can
read while a crawl writes.

* `listings`: one row per ricardo id with the latest values, `current_price`, a `status` and a
  `missed_runs` counter. `ended`: missing from a crawl and past its end date. `gone`: not yet due
  but missed by `DATADOG_GONE_AFTER_MISSES` (2) consecutive complete crawls, i.e. bought now or
  withdrawn. `active` with `missed_runs=1` means "not seen in the latest crawl, probably a
  pagination miss". A listing seen again always returns to `active`.
* `price_observations`: append-only; a row on first sight and whenever bid, buy-now price or
  bid count changes. Re-crawls of unchanged listings add nothing.
* `categories`: tree + ricardo's counts, filled from the sitemaps and lazily from breadcrumbs.
* `scrape_runs`: one row per crawl with counters and errors.

## Layout

```
src/data_dog/
  config.py          settings (env prefix DATADOG_)
  ricardo/           HTTP client (curl_cffi) + page parser + pydantic models
  db/                SQLAlchemy models + session
  scraper/crawler.py category crawl, subtree split, upserts, close-out of missing listings
  api/app.py         FastAPI
  cli.py             data-dog sync-categories | discover | scrape | watch | serve
tests/               parser tests on a real page fixture, crawler + API tests with a fake client
```

## Sizing

Whole site is roughly 4 million listings (sum of root category counts), i.e. ~70'000 pages or
about 20 hours at 1 request/second, so a full-site crawl is a daily job at best. Single categories
are cheap: the watches category (`uhren-81990`, 43'000 items, 718 pages) takes about 12 minutes.
Pick the categories you care about and `watch` them.

## Not done yet / next steps

* Scheduler beyond the `watch` loop (systemd timer or cron calling `data-dog scrape`).
* Incremental refresh: without a working sort parameter every refresh is a full pass. Splitting a
  crawl by `offer_type=auction` lets auctions be refreshed more often than fixed-price items.
* Auth / rate limiting on the API if it is exposed beyond localhost.
* Category tree is only complete for subtrees you have crawled or run `discover` on; `parent_id`
  is unknown for sitemap-only rows.
