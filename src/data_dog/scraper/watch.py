"""The ``watch`` loop: keep a set of categories current forever.

Every ``every`` seconds a cheap refresh, a full crawl once per ``full_every`` seconds or daily at
``full_at`` (Zurich time; needed to detect listings bought now or withdrawn), and in between a
closing pass every ``closing_every`` seconds for listings above each category's price floor.
After a refresh a price sweep of those listings follows when the last one, or the last full
crawl, started more than ``settings.price_sweep_every`` seconds ago; closing passes go on
between its pages.
A rate limit with a long ``Retry-After`` ends the tick: the loop sleeps that long and then runs
the pass for the categories that did not have it yet.

``data-dog watch`` runs it in the foreground. ``data-dog serve`` runs it in a thread controlled
from the dashboard (``PUT /watch``, ``DELETE /watch``), where it shares the scrape lock with the
crawls and enrichments of the API, so nothing in that process hits ricardo in parallel.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select

from ..config import settings
from ..db import Category, ScrapeRun, get_session
from ..ricardo.client import RateLimitedError
from .crawler import Crawler, ProgressFn, utcnow

ZURICH = ZoneInfo("Europe/Zurich")


def last_full_slot(full_at: str, now: datetime) -> datetime:
    """Latest moment at or before ``now`` (naive UTC) whose Zurich wall clock reads ``full_at``
    (HH:MM), as naive UTC. A full crawl is due once none has started since then."""
    hour, minute = (int(x) for x in full_at.split(":"))
    local = now.replace(tzinfo=UTC).astimezone(ZURICH)
    slot = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if slot > local:
        slot -= timedelta(days=1)  # aware arithmetic keeps the wall clock across DST changes
    return slot.astimezone(UTC).replace(tzinfo=None)


@dataclass
class WatchConfig:
    slugs: list[str]
    every: int = 3600
    full_every: int = 86400
    closing_every: int = 600
    full_at: str | None = None

    def validate(self) -> None:
        """Raise ValueError for a config the loop cannot run."""
        if not self.slugs:
            raise ValueError("at least one category slug is needed")
        if self.every <= 0:
            raise ValueError("every must be positive")
        if self.full_at is not None:
            try:
                last_full_slot(self.full_at, utcnow())
            except ValueError:
                raise ValueError(f"full_at: expected HH:MM, got {self.full_at!r}") from None


@dataclass
class SlugResult:
    """What the loop last did for one category."""

    action: str  # full | refresh | sweep | closing
    started_at: datetime
    finished_at: datetime
    run_id: int | None
    error: str | None


class WatchStopped(Exception):
    """Raised from the progress callback to abort a pass when the watcher is stopped."""


@dataclass
class Watcher:
    """One watch loop. ``run`` blocks until ``stop``; ``reconfigure`` takes effect at the next tick.

    ``lock`` is held around each pass of one category (the API passes its scrape lock)."""

    config: WatchConfig
    crawler: Crawler | None = None
    lock: threading.Lock | None = None
    echo: ProgressFn | None = None
    # what the dashboard shows: idle, waiting for the lock, a pass, or sleeping until the next tick
    activity: str = "idle"
    current_slug: str | None = None
    sleeping_until: datetime | None = None
    rate_limited_until: datetime | None = None
    started_at: datetime | None = None
    last: dict[str, SlugResult] = field(default_factory=dict)
    log: deque[tuple[datetime, str]] = field(default_factory=lambda: deque(maxlen=200))
    _stopping: bool = False
    _pass_now: bool = False
    _wake: threading.Event = field(default_factory=threading.Event)
    _last_closing: float = 0.0  # monotonic time of the last closing passes inside a sweep

    def __post_init__(self) -> None:
        self.crawler = self.crawler or Crawler()
        self.crawler.progress = self._progress

    # -- control -----------------------------------------------------------------------------
    def stop(self) -> None:
        """End the loop. A pass in progress aborts at its next progress message (a failed full
        run can be resumed with ``data-dog scrape --resume``)."""
        self._stopping = True
        self._wake.set()

    def reconfigure(self, config: WatchConfig) -> None:
        """Use ``config`` from the next tick on, and end the current sleep now. A category that
        is new to the loop gets its refresh or full crawl right away rather than closing passes
        until the next hourly pass."""
        if set(config.slugs) - set(self.config.slugs):
            self._pass_now = True
        self.config = config
        self._wake.set()

    @property
    def stopping(self) -> bool:
        return self._stopping

    # -- loop --------------------------------------------------------------------------------
    def _progress(self, msg: str) -> None:
        self.log.append((utcnow(), msg))
        if self.echo:
            self.echo(msg)
        if self._stopping:
            raise WatchStopped("watch stopped")

    def full_is_due(self, slug: str) -> bool:
        cfg = self.config
        if cfg.full_at is None and cfg.full_every <= 0:
            return True
        with get_session() as session:
            cat = session.scalars(select(Category).where(Category.slug == slug)).first()
            if cat is None:
                return True
            last = session.scalars(
                select(ScrapeRun.started_at)
                .where(ScrapeRun.category_id == cat.id, ScrapeRun.status == "done", ScrapeRun.kind == "full")
                .order_by(ScrapeRun.started_at.desc())
                .limit(1)  # without it the driver fetches every full run of the category
            ).first()
        if cfg.full_at is not None:
            return last is None or last < last_full_slot(cfg.full_at, utcnow())
        return last is None or last < utcnow() - timedelta(seconds=cfg.full_every)

    def sweep_is_due(self, slug: str) -> bool:
        """Whether no full crawl or sweep of ``slug`` started within ``price_sweep_every``
        seconds. Never for a category without a run: its full crawl comes first."""
        every = settings.price_sweep_every
        if every <= 0:
            return False
        with get_session() as session:
            cat = session.scalars(select(Category).where(Category.slug == slug)).first()
            if cat is None:
                return False
            last = session.scalars(
                select(ScrapeRun.started_at)
                .where(ScrapeRun.category_id == cat.id, ScrapeRun.status == "done",
                       ScrapeRun.kind.in_(("full", "sweep")))
                .order_by(ScrapeRun.started_at.desc())
                .limit(1)
            ).first()
        return last is not None and last < utcnow() - timedelta(seconds=every)

    def _sweep(self, slug: str) -> int:
        """A price sweep takes minutes, and an auction that ends meanwhile gets its final price
        from its last observation. So the closing passes of every category go on between the
        pages of the sweep, at their usual interval."""
        self._last_closing = time.monotonic()
        self.crawler.between_pages = self._closing_between_pages
        try:
            return self.crawler.sweep_category(slug)
        finally:
            self.crawler.between_pages = None

    def _closing_between_pages(self) -> None:
        cfg = self.config
        if cfg.closing_every <= 0 or time.monotonic() - self._last_closing < cfg.closing_every:
            return
        self._last_closing = time.monotonic()
        for slug in cfg.slugs:
            self.crawler.closing_pass(slug, horizon=self._closing_horizon())

    def _pass(self, slug: str, action: str) -> None:
        """One crawl of ``slug``; raises what the crawler raises."""
        hold = self.lock or contextlib.nullcontext()
        self.current_slug, self.activity = slug, "waiting for lock"
        with hold:
            if self._stopping:
                raise WatchStopped("watch stopped")
            self.activity = action
            started, run_id, error = utcnow(), None, None
            try:
                if action == "full":
                    # a full crawl that a rate limit, an error or a stop ended goes on where it
                    # was, instead of spending its hundreds of requests again from the first page
                    run_id = self.crawler.crawl_category(slug, resume=True, resume_max_age=self._resume_max_age())
                elif action == "refresh":
                    run_id = self.crawler.refresh_category(slug)
                elif action == "sweep":
                    run_id = self._sweep(slug)
                else:
                    run_id = self.crawler.closing_pass(slug, horizon=self._closing_horizon())
            except Exception as e:
                error = f"{type(e).__name__}: {e}"
                raise
            finally:
                self.last[slug] = SlugResult(action, started, utcnow(), run_id, error)
                self.current_slug, self.activity = None, "idle"

    def _resume_max_age(self) -> float:
        """How old a failed full crawl may be to go on with it. With ``full_at`` never one from
        before the slot: it would end as done with a start time before the slot, so the crawl of
        the slot would still be due and would run a second time."""
        max_age = settings.watch_resume_max_age
        if self.config.full_at is not None:
            now = utcnow()
            max_age = min(max_age, (now - last_full_slot(self.config.full_at, now)).total_seconds())
        return max_age

    def _tick(self) -> int:
        cfg = self.config
        return cfg.closing_every if 0 < cfg.closing_every < cfg.every else cfg.every

    def _closing_horizon(self) -> float:
        # a closing pass must see everything that ends before the next tick, plus slack for a slow tick
        return max(settings.closing_horizon, self._tick() + 300)

    def run(self) -> None:
        self.started_at = utcnow()
        last_pass = float("-inf")
        had_pass: set[str] = set()  # categories done in a pass that a rate limit interrupted
        try:
            while not self._stopping:
                cfg = self.config
                started = time.monotonic()
                penalty = 0.0
                pass_due = started - last_pass >= cfg.every or self._pass_now
                self._pass_now = False
                for slug in cfg.slugs:
                    if self._stopping:
                        break
                    if pass_due and slug in had_pass:
                        continue  # it had its pass before the rate limit; do not ask again so soon
                    try:
                        # with full_at the slot is checked every tick, so the crawl starts on time
                        if (pass_due or cfg.full_at is not None) and self.full_is_due(slug):
                            self._pass(slug, "full")
                        elif pass_due:
                            self._pass(slug, "refresh")
                            if self.sweep_is_due(slug):
                                self._pass(slug, "sweep")
                        elif cfg.closing_every > 0:
                            self._pass(slug, "closing")
                    except WatchStopped:
                        break
                    except RateLimitedError as e:
                        # ricardo named a wait, and it counts for the address, not the category:
                        # a request for the next category only earns a longer one. End the tick.
                        penalty = e.retry_after
                        self._say(f"{slug}: rate limited, {e}")
                        break
                    except Exception as e:  # keep the loop alive; the run row has the error
                        self._say(f"{slug}: FAILED {e}")
                    if pass_due:
                        had_pass.add(slug)
                if self._stopping:
                    break
                if pass_due and not penalty:
                    last_pass = started
                    had_pass.clear()
                elif pass_due:  # the categories from the rate limit on still wait for their pass
                    self._pass_now = True
                # after a rate limit the named wait, not the tick: the interrupted pass is due then
                sleep = penalty or max(self._tick() - (time.monotonic() - started), 0.0)
                if penalty:
                    self.rate_limited_until = utcnow() + timedelta(seconds=penalty)
                self.sleeping_until = utcnow() + timedelta(seconds=sleep)
                self.activity = "sleeping"
                self._say(f"sleeping {sleep:.0f}s")
                self._wake.wait(sleep)
                self._wake.clear()
                self.sleeping_until = None
        finally:
            self.activity, self.current_slug, self.sleeping_until = "stopped", None, None

    def _say(self, msg: str) -> None:
        self.log.append((utcnow(), msg))
        if self.echo:
            self.echo(msg)
