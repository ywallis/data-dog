# data-dog

Scrapes current prices from ricardo.ch categories, keeps them in Postgres (or SQLite), and exposes a small
HTTP API that other agents can query.

## Quick start

```bash
uv sync
uv run data-dog sync-categories                  # ~1700 categories + ricardo's item counts (2 requests)
uv run data-dog scrape agrar-forst-bauen-79574   # crawl one category incl. sub-categories (~8 min for 28k items)
uv run data-dog serve                            # API on http://127.0.0.1:8000, docs at /docs, control plane at /dashboard (start the watch loop there)
uv run data-dog refresh agrar-forst-bauen-79574  # only new + soon-ending listings (a handful of requests)
uv run data-dog closing agrar-forst-bauen-79574  # listings >= 500 CHF ending within 15 min (one request)
uv run data-dog set-floor agrar-forst-bauen-79574 200   # closing pass floor for this category (leave out the price to reset)
uv run data-dog watch agrar-forst-bauen-79574 --every 3600 --full-every 86400 --full-at 03:00 --closing-every 600   # refresh hourly, full crawl at 03:00, closing pass every 10 min
uv run data-dog article 1330616058                       # one article page (solves the Turnstile once if challenged)
```

Find slugs with `curl 'localhost:8000/categories?q=laptop'` after `sync-categories`, or copy them
from a ricardo.ch URL (`/de/c/<slug>/`).

## API

| Endpoint | Purpose |
|---|---|
| `GET /listings` | filter by `category_id` (subtree by default), `type=auction\|buy_now`, `min_price`, `max_price`, `q`, `condition`, `seller_id`, `ending_before`, `started_after` (new on ricardo since), `first_seen_after` (new to the database since), `seen_after`, `status` (`closed` = ended or gone), `outcome=sold\|unsold\|withdrawn\|banned`, `outcome_source=inferred\|verified`; sort by price / ending soon / newest / most bids / final price / most recently closed (`ended_desc`) / latest arrival in the database (`first_seen_desc`); paginated |
| `GET /listings/{id}` | one listing, plus `description_html`, `images`, `attributes` and the offer state (`article_status`, `initial_quantity`, `remaining_quantity`) once enriched (null before), and the `enrich_reason` / `enrich_state` / `enriched_at` / `enrich_error` / `enrich_retry_at` lifecycle |
| `GET /listings/{id}/history` | price observations over time |
| `GET /categories` | search categories (`q`, `parent_id`, `scraped_only`) |
| `GET /listings/{id}/details` | details agents and users added to the listing, oldest first, filter by `author` |
| `POST /listings/{id}/details` | add details: `{"author": ..., "data": {...}}`; `data` is any JSON object, and it must match the listing's detail schema when one applies (422 with every violation otherwise); entries are never merged, so nobody overwrites another author |
| `DELETE /listings/{id}/details/{detail_id}` | remove one entry |
| `GET /categories/{id}/detail-schema` | the JSON Schema that details in this category must match, its own or the closest ancestor's (`defined_by`); null when none applies |
| `PUT /categories/{id}/detail-schema`, `DELETE ...` | set or remove a category's own detail schema (draft 2020-12); it applies to the subtree unless a closer category has one; stored details are not checked again |
| `GET /categories/{id}/stats` | count / min / max / mean / median of current prices, split auction vs buy-now |
| `POST /scrape/{slug}` | queue a crawl (one runs at a time); `mode=refresh` for the cheap incremental pass, `mode=closing` for the final-price pass, `mode=sweep` for the price sweep above the floor |
| `POST /enrich/{id}` | queue one article-page fetch for a crawled listing (one job at a time, tens of seconds), storing its description, images, attributes and offer state, and the verified outcome of a closed listing; sets `enrich_reason=manual` and `enrich_state=queued`, then `done` or `failed`; a rate limit or challenge retries with exponential backoff (`DATADOG_ENRICH_RETRIES`, default 3), and a row left queued by a restart is re-queued by a background sweep (`DATADOG_ENRICH_POLL`); 404 if the listing is unknown |
| `GET /enrich` | listings an enrichment was requested for, most recently changed first, filter by `state` and `reason` (`manual` or `verify`), with each listing's `outcome` and `outcome_source`; `active` marks one a thread of this API process works on, and `counts` gives the rows per state |
| `GET /watch` | the watch loop of this API process: config, what it does now (`activity`, `current_slug`, `sleeping_until`, `rate_limited_until`), the last pass per category and its recent log |
| `PUT /watch` | start the watch loop (`slugs`, `every`, `full_every`, `closing_every`, `full_at`, the same options as `data-dog watch`), or change the config of the running one; saved, so it starts again when the API restarts |
| `DELETE /watch` | stop the watch loop and keep it stopped after a restart; a pass in progress aborts at its next page |
| `GET /scrape/queue` | crawls queued through `POST /scrape` in this API process and their state |
| `GET /runs`, `GET /runs/{id}` | crawl history and status, filter by `status` and `kind`; `stale` marks a running row whose process most likely died |
| `GET /requests`, `GET /requests/stats` | the API's own request log: latest requests, and counts, errors and latency per time bucket, endpoint and client |
| `GET /health` | row counts and last run time |

`/dashboard` is a page for people on top of these endpoints: the watch loop with a form to start,
change and stop it, running, stale and queued crawls, a form to start one, enrichments with a form and a retry for failed ones, recent runs, and the API
traffic. Its own calls send `X-Data-Dog-Client:
dashboard` and are left out of the request log, as are the docs pages. Rows older than
`DATADOG_REQUEST_LOG_DAYS` (30) are deleted, and 0 turns the log off. A crawl stores a heartbeat
(`scrape_runs.updated_at`) with every page, so a run that has stored nothing for
`DATADOG_STALE_RUN_AFTER` seconds (20 minutes) shows as stale instead of running forever.
The watch loop started from the dashboard, `POST /scrape` and `POST /enrich` share one lock inside
the API process, so they wait for each other. `data-dog watch` in a terminal is another process
and does not take that lock: a crawl started from the dashboard while it runs hits ricardo from
the same IP in parallel, so the page asks first. Run the watch loop in one of the two places only.
The watch config lives in the `watch_config` table (one row); `data-dog watch` ignores it.

A listing's detail schema comes from its search tree first: `source_category_id` and its
ancestors. When none of them has a schema, it comes from `category_id` and its ancestors. The
search tree matches what is watched, and sellers often file items in unrelated categories. Each
stored entry records the category whose schema checked it in `schema_category_id`. The check
enforces `format` (for example `date` and `date-time`). A `$ref` must point inside the schema, and
the server never fetches a remote one. A rejected schema or rejected data gets a 422 with
`detail.message` and `detail.errors`, a list of `path` and `message`. On Postgres, JSONB does not
keep the key order of objects, so do not read meaning into the order of `properties` or of `data`.
Example, ask for a reference number on every watch:

```
PUT /categories/81990/detail-schema
{"type": "object", "properties": {"reference": {"type": "string"}}, "required": ["reference"]}
```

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
`requests` and naive headless Chromium all get a captcha page. `curl_cffi` impersonating Chrome's
TLS fingerprint passes it with no JavaScript, so the scraper is plain HTTP at ~1 request/second.
Article pages (`/de/a/<id>/`) add an interactive Turnstile checkbox on top, which TLS
impersonation alone does not pass. `RicardoClient.fetch_article_page` solves it in the system
Chrome driven by zendriver (headless, with the user agent normalised to the headed form and
`Accept-Language` pinned to de-CH) and returns the article HTML the browser renders after the
click. Whether the resulting
`cf_clearance` cookie also unlocks *further* article pages for plain curl_cffi depends on the
IP's standing with Cloudflare: on 2026-09-28 from a calm IP one solve unlocked three article
replays with HTTP 200, while on 2026-09-29 after a day of probing every navigation was
re-challenged, even for the solving browser carrying a fresh clearance (the click is accepted,
the cookie issued, and the reload challenged again). So one article costs roughly one browser
solve (tens of seconds) and repeated solves in a short window visibly push the IP into that
loop: this is a spot check for a handful of articles a day, not a bulk fetch.

**Rate limits.** Two layers. Per session (cookies `__cf_bm` / `_cfuvid`): after roughly 150
requests at 1 request/second a session starts getting HTTP 429 while a brand-new session is served
immediately, so the client starts a new session every 100 requests (`DATADOG_SESSION_ROTATE_EVERY`).
Per IP as well: about 50 requests in 6 minutes, partly at 2 requests/second and without cookies,
earned an HTTP 503 with `Retry-After: 1800`, then 429s, and afterwards even a fresh session got 429
with `Retry-After: 550`. So do not lower `DATADOG_MIN_REQUEST_INTERVAL` (1.5 s, with jitter about
1.9 s on average), do not run parallel sessions from one IP, and do not send cookie-less requests.
On a 429 the client rotates the session, honours `Retry-After`, and grows its request interval by
1.5x (up to `DATADOG_MAX_REQUEST_INTERVAL`); after 200 clean responses it shrinks it one step
again, so one bad minute does not slow a `watch` loop forever. A `Retry-After` above
`DATADOG_MAX_RETRY_AFTER` (120 s) is not waited for inside the request: the run fails with
`RateLimitedError` (resumable). `watch` then skips the categories left in the tick, sleeps that
long, and runs the pass for the categories that did not have it yet.

**Fewer requests beat faster requests.** A full pass of the watches category is 742 requests and
brings back ~50 new and ~130 changed listings; the wall time is entirely the request interval.
`data-dog refresh <slug>` fetches only what can have changed since the previous run: `sort=newest`
pages until a page holds nothing that started after that run began, then `sort=close_to_end`
with `offer_type=auction` until listings end later than `DATADOG_REFRESH_HORIZON` (2 h; bids land
in the last hours of an auction). Expired listings are flagged `ended` from their known end date
without any request. That is typically 5-10 requests per pass instead of 742. What a refresh
cannot see is a listing bought now or withdrawn early (`gone`), so `watch` still runs a full
crawl every `--full-every` seconds (default daily) and refreshes in between. `--full-at 03:00`
starts it at a fixed Zurich time instead: a full crawl blocks closing passes for up to 25
minutes, and between 03:00 and 05:00 about 0.1% of auctions end per hour, against 17% between
20:00 and 21:00. Runs carry
`kind=full|refresh|closing|sweep`; only full runs close missing listings.

**A price sweep catches price changes in the middle of a listing's life.** A refresh sees a
listing in its first hours and in its last two hours only. A seller who lowers a start price or
a buy-now price in between stays unseen until the next full crawl. `data-dog sweep <slug>`
fetches every listing at or above the price floor of the category (see `set-floor`), at one
request per 60 listings. `watch` runs a sweep after a refresh when no full crawl and no sweep
of the category started within `DATADOG_PRICE_SWEEP_EVERY` seconds (default 6 h, 0 = never).
Closing passes continue between the pages of a sweep. A sweep never flags `gone`. A listing
whose price drops below the floor leaves the sweep, and the next full crawl stores that drop.

**Outcomes come from the last observation first.** Article pages
(`/de/a/<id>/`) sit behind an interactive Cloudflare challenge that the category pages do not
have. They are fetchable (see Access), but not for every listing. When a
listing leaves `active` the crawler derives `outcome`,
`final_price` and `outcome_at` from what it last saw: an ended auction with bids is `sold` at the
last bid seen, one without bids `unsold`; a listing with a buy-now option that vanishes before its
end date is `sold` at the buy-now price, an auction without one `withdrawn`. A listing seen again
loses its outcome. Two limits: a buy-now purchase cannot be told from a withdrawal by the seller,
and bids placed after the last observation are invisible, which matters because bids land in the
last minutes. `data-dog closing <slug>` narrows that gap for the listings that matter: it walks
`sort=close_to_end` over every offer type with `range_filters.price.min=DATADOG_OUTCOME_PRICE_FLOOR`
(500 CHF) until listings end later than `DATADOG_CLOSING_HORIZON` (15 min). Above 500 CHF the two
crawled categories close about 900 listings a day, so that is one page per category per pass, and
`watch --closing-every 600` runs it every ten minutes for about 300 requests a day. `data-dog
set-floor <slug> <chf>` gives one category its own floor (`categories.outcome_price_floor`, shown
by `GET /categories/{id}`); `closing --floor` overrides both for one run. Below the floor
the hourly refresh observation is all there is. Of the ended auctions with bids that finished at or
above 500 CHF, about a quarter were observed below 500 earlier, so the floor is applied to the price
at the time of the pass, not at the first sight.

**Verification of buy-now outcomes.** The search results cannot tell a buy-now purchase from a
withdrawal. Both make the listing vanish before its end date. The article page can. Its
`article.offer` object gives `initial_quantity` and `remaining_quantity`, and `article.status` is
`PUBLISHED`, `CLOSED` or `DELETED`. Probes on 2026-12-16 showed two cases:

* Bought: listing 1337096716 (fixed price, 1250 CHF, planned end 2026-12-27) showed `CLOSED`,
  0 of 1 units left, and `offer.end_date` moved to the sale time (2026-12-14 23:00:56).
* Withdrawn: listing 1338208844 (auction, no bids, vanished four days early) showed `DELETED`,
  1 of 1 units left, and `offer.end_date` moved to the deletion time.

The page's schema.org data says `SoldOut` in both cases, so the crawler does not use it.

A full crawl that flags a listing `gone` queues a verification when the listing has a buy-now
option or an auction priced at `DATADOG_VERIFY_PRICE_FLOOR` (1000 CHF) or more. An auction that
vanishes early is not always withdrawn: a seller can lower the start price and sell to a bidder
before the end date. A verification is an
enrichment with `enrich_reason=verify`. The background sweep of `data-dog serve` runs them, so
nothing is verified while no API process runs. The sweep obeys these rules:

* It starts a verification only when no manual enrichment waits.
* It runs one verification at a time.
* It waits `DATADOG_VERIFY_INTERVAL` (1800 s) after the previous verification ends.
* It takes the listing that vanished most recently first.
* It gives up a verification that is still queued `DATADOG_VERIFY_MAX_AGE` (7 days) after the
  listing vanished, and marks it `failed`.
* It skips a listing that a crawl sees again, and the crawl drops its verification.

Above 1000 CHF the watched categories lose about 50 buy-now listings and about 7 auctions a day,
and the interval allows 48 verifications a day at most. So some verifications expire on busy days. Raise the floor
when the `failed` count grows. Set `DATADOG_VERIFY=false` to stop queueing verifications.

A fetched article page replaces the inferred outcome of every `ended` or `gone` listing, from a
verification or from an enrichment by hand, and sets `outcome_source=verified`:

* `DELETED` gives `withdrawn` and no final price.
* `BANISHED` gives `banned` and no final price. Ricardo removed the listing for breaching its terms of service.
* `CLOSED` with at least one unit sold gives `sold`. An auction gets the last bid of the page as
  its final price (`offer.last_bid`, in Rappen), also when it closed before its end date. That
  bid is added to the price history when no crawl saw it. A stored offer state has no last bid:
  an ended auction then keeps the last bid seen, or none. Every other sale gets the buy-now price.
* `CLOSED` with no unit sold gives `withdrawn` for a `gone` listing and `unsold` for an `ended` one.
* `PUBLISHED` leaves the outcome as it is. A crawl missed the listing twice.

`outcome_at` then becomes the time the offer closed. The page does not show the price of an
accepted price offer, so a sale through a price offer reports the buy-now price. Every outcome
stored before verification existed has `outcome_source=inferred`.

`data-dog serve` applies these rules at startup to the offer states already stored, with no
request. `data-dog reapply-offers` does the same on demand.

Not worth it: the `RSC: 1` request header returns the bare server-component stream (270 KB
instead of 910 KB, same data, parseable by `find_srp_data` directly) but wall time is the
interval, not the transfer. No `page_size` parameter changes the 60 items per page.

**Resuming.** A failed run keeps everything it stored. `data-dog scrape <slug> --resume` continues
the latest failed run of that slug, keeping its original start time so that listings seen before
the failure are not closed as missing. A run that paged one query goes on at the next page. A run
that was split into price slices goes on at the price it had completed (`scrape_runs.sliced_to`).
The watch loop resumes a failed full crawl by itself when the run started at most
`DATADOG_WATCH_RESUME_MAX_AGE` seconds ago (6 hours); an older one starts again from the first page. Ctrl-C marks the run failed. A run
whose process was killed stays `running`; `--resume` takes it too once it is stale.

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

**Storage.** Postgres when `DATADOG_DATABASE_URL` is set (in `.env`, for example
`postgresql+psycopg://data_dog:PASSWORD@192.168.10.23:5432/data_dog`). Otherwise SQLite in WAL
mode (`data-dog.db`, override with `DATADOG_DB_PATH`) so the API can read while a crawl writes.
The tests always use a temporary SQLite file. `data-dog copy-sqlite [FILE]` copies a SQLite file
into an empty Postgres database once. On Postgres the first start (of the API or of any command) creates the `pg_trgm` extension and a
trigram index on the listing titles, so `GET /listings?q=` does not read every title
(20 to 35 MB for 165,000 listings). Set `DATADOG_TITLE_SEARCH_INDEX=false` to leave that out.

* `listings`: one row per ricardo id with the latest values, `current_price`, a `status` and a
  `missed_runs` counter. `ended`: missing from a crawl and past its end date. `gone`: not yet due
  but missed by `DATADOG_GONE_AFTER_MISSES` (2) consecutive complete crawls, i.e. bought now or
  withdrawn. `active` with `missed_runs=1` means "not seen in the latest crawl, probably a
  pagination miss". A listing seen again always returns to `active`. `outcome` (`sold`, `unsold`,
  `withdrawn`, `banned`), `final_price` and `outcome_at` are derived when the listing closes, see above.
  `outcome_source` says `inferred` (from the last observation) or `verified` (from the article
  page). `article_status`, `initial_quantity` and `remaining_quantity` hold the offer state of the
  latest article-page fetch, and `enrich_reason` says why the page was fetched.
* `price_observations`: append-only; a row on first sight and whenever bid, buy-now price or
  bid count changes. Re-crawls of unchanged listings add nothing.
* `categories`: tree + ricardo's counts, filled from the sitemaps and lazily from breadcrumbs.
  Ricardo files many listings under categories outside the searched tree (the
  `edelmetall-muenzen-41261` search returns mostly `alle-muenzen-82303` listings), so each listing
  also keeps `source_category_id`, the watched category whose search returned it. Close-out and
  `category_id` subtree queries match either.
* `scrape_runs`: one row per crawl with counters, errors and `kind` (`full`, `refresh`, `closing` or `sweep`).
* `api_requests`: one row per request the API served (route template, status, duration, client).
* `watch_config`: the watch loop started from the dashboard and whether it is enabled.

## Layout

```
src/data_dog/
  config.py          settings (env prefix DATADOG_)
  ricardo/           HTTP client (curl_cffi) + page parser + pydantic models + Turnstile solver
  db/                SQLAlchemy models + session
  scraper/crawler.py category crawl, subtree split, upserts, close-out of missing listings
  scraper/watch.py   the watch loop, shared by `data-dog watch` and the API
  api/app.py         FastAPI
  api/dashboard.html control plane page, served at /dashboard (plain HTML + JS, no build step)
  cli.py             data-dog sync-categories | discover | scrape | refresh | sweep | closing | watch | serve
tests/               parser tests on a real page fixture, crawler + API tests with a fake client
```

## Sizing

Whole site is roughly 4 million listings (sum of root category counts), i.e. ~70'000 pages or
about 20 hours at 1 request/second, so a full-site crawl is a daily job at best. Single categories
are cheap: the watches category (`uhren-81990`, 43'000 items, 718 pages) takes about 12 minutes.
Pick the categories you care about and `watch` them.

## Not done yet / next steps

* Start `data-dog serve` at boot (a systemd unit); the watch loop then resumes on its own.
* Watch whether `cf_clearance` replay becomes viable again from a rested IP (see Access); only
  then would fetching closing auctions' article pages be a way to final prices from the last
  minutes. At one browser solve per article it is not.
* Confirm what a fixed-price listing that expired unsold shows. The expected page is `CLOSED`
  with all units left. No probe has seen one yet.
* Measure how many verifications a day the IP tolerates, and tune `DATADOG_VERIFY_INTERVAL`.
* Refresh tuning: measure how many `close_to_end` pages an hourly pass really needs, and whether
  a category's price-slice plan can be cached between full crawls (saves ~25 probe requests).
* Auth / rate limiting on the API if it is exposed beyond localhost.
* Category tree is only complete for subtrees you have crawled or run `discover` on; `parent_id`
  is unknown for sitemap-only rows.
