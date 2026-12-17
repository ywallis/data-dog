"""HTTP client for ricardo.ch.

ricardo.ch sits behind a Cloudflare managed challenge that blocks plain ``curl``/``requests`` and
naive headless Chromium. Impersonating a real browser's TLS fingerprint with ``curl_cffi`` passes
it without any JavaScript execution, which keeps the scraper cheap. Be polite: one request per
second is fine, the limits beyond that are unknown. Article pages add an interactive Turnstile
challenge on top; ``clearance.py`` solves it in the system Chrome driven by zendriver, for a
``cf_clearance`` cookie and the rendered page.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from urllib.parse import urlencode

from curl_cffi import requests

from ..config import settings
from .clearance import Clearance, is_challenge_html, solve_clearance
from .models import ArticleDetail, SrpPage
from .parser import ParseError, parse_article_html, parse_srp_html

log = logging.getLogger(__name__)


class ChallengeError(RuntimeError):
    """We were served the Cloudflare / 'Ricardo Captcha' page instead of content."""


class RateLimitedError(RuntimeError):
    """ricardo asked us to stay away for longer than ``max_retry_after``. ``retry_after`` is the
    number of seconds it named; callers should back off as a whole (the run stays resumable)."""

    def __init__(self, url: str, status: int, retry_after: float):
        super().__init__(f"HTTP {status} on {url}: Retry-After {retry_after:.0f}s")
        self.retry_after = retry_after


class RicardoClient:
    def __init__(
        self,
        base_url: str | None = None,
        locale: str | None = None,
        min_interval: float | None = None,
        impersonate: str | None = None,
    ):
        self.base_url = (base_url or settings.base_url).rstrip("/")
        self.locale = locale or settings.locale
        self.min_interval = settings.min_request_interval if min_interval is None else min_interval
        self._base_interval = self.min_interval
        self._clean_responses = 0  # consecutive 200s since the last slow-down
        self._impersonate = impersonate or settings.impersonate
        self._clearance: Clearance | None = None
        self._session = self._new_session()
        self._requests_in_session = 0
        self._lock = threading.Lock()
        self._last_request = 0.0

    def _new_session(self) -> requests.Session:
        headers = {"Accept-Language": f"{self.locale}-CH,{self.locale};q=0.9,en;q=0.5"}
        cookies: dict[str, str] = {}
        if self._clearance is not None and self._clearance.cookie:
            # cf_clearance is bound to the user agent the solving browser used, and Cloudflare
            # fingerprints the header order, so both go in at construction time. A solve that
            # returned the rendered article without a cookie must not poison the session.
            headers["User-Agent"] = self._clearance.user_agent
            cookies["cf_clearance"] = self._clearance.cookie
        return requests.Session(impersonate=self._impersonate, headers=headers, cookies=cookies)

    def _solve_clearance(self, url: str) -> Clearance:
        self._clearance = solve_clearance(url, timeout_s=settings.clearance_timeout)
        self.rotate_session("fresh cf_clearance")
        return self._clearance

    def rotate_session(self, reason: str = "") -> None:
        log.info("starting a new session%s", f" ({reason})" if reason else "")
        self._session.close()
        self._session = self._new_session()
        self._requests_in_session = 0

    # -- low level -------------------------------------------------------------------------
    def _throttle(self) -> None:
        with self._lock:
            interval = self.min_interval * random.uniform(1.0, 1.5)
            wait = self._last_request + interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()

    def _slow_down(self) -> None:
        self._clean_responses = 0
        new = min(settings.max_request_interval, self.min_interval * settings.backoff_growth)
        if new != self.min_interval:
            log.info("request interval %.1fs -> %.1fs", self.min_interval, new)
            self.min_interval = new

    def _recover(self) -> None:
        """Undo one slow-down step after ``recover_after`` consecutive clean responses."""
        self._clean_responses += 1
        if self._clean_responses < settings.recover_after or self.min_interval <= self._base_interval:
            return
        self._clean_responses = 0
        new = max(self._base_interval, self.min_interval / settings.backoff_growth)
        log.info("request interval %.1fs -> %.1fs (recovered)", self.min_interval, new)
        self.min_interval = new

    def get(self, url: str, *, fail_fast_on_challenge: bool = False) -> str:
        """GET ``url`` with throttling, session rotation and retries. With
        ``fail_fast_on_challenge`` a captcha page raises ``ChallengeError`` on first sight
        instead of going through the rotate-and-back-off retry dance (the caller re-solves the
        challenge instead)."""
        last_exc: Exception | None = None
        for attempt in range(settings.max_retries + 1):
            if settings.session_rotate_every and self._requests_in_session >= settings.session_rotate_every:
                self.rotate_session("scheduled")
            self._throttle()
            self._requests_in_session += 1
            wait = min(60.0, 2.0**attempt) + random.uniform(0, 1)
            try:
                r = self._session.get(url, timeout=settings.request_timeout)
            except requests.RequestsError as e:  # network-level failure
                last_exc = e
                log.warning("request error on %s (attempt %d): %s", url, attempt + 1, e)
            else:
                if r.status_code == 200:
                    self._recover()
                    return r.text
                if r.status_code == 404:
                    raise FileNotFoundError(url)
                challenged = is_challenge_html(r.text)
                if challenged:
                    last_exc = ChallengeError(f"{r.status_code} challenge on {url}")
                    if fail_fast_on_challenge:
                        raise last_exc
                else:
                    last_exc = RuntimeError(f"HTTP {r.status_code} on {url}")
                log.warning("%s (attempt %d)", last_exc, attempt + 1)
                # Retry-After is set on 429 and on the 503 that follows a burst; honour it on
                # any status. Beyond the cap, waiting inside one request is pointless: fail the
                # run (it is resumable) so the caller backs off as a whole.
                retry_after = r.headers.get("retry-after")
                named = float(retry_after) if retry_after and retry_after.isdigit() else None
                if named is not None and named > settings.max_retry_after:
                    self._slow_down()
                    self.rotate_session(f"HTTP {r.status_code}, Retry-After {named:.0f}s")
                    raise RateLimitedError(url, r.status_code, named)
                if named is not None:
                    wait = named
                if r.status_code == 429 or challenged:
                    # a fresh session is usually served right away, but also get slower so it
                    # happens less often; the interval recovers after clean responses.
                    if named is None:
                        wait = 15.0 * (attempt + 1)
                    self._slow_down()
                    self.rotate_session(f"HTTP {r.status_code}")
            time.sleep(wait)
        assert last_exc is not None
        raise last_exc

    # -- ricardo specific --------------------------------------------------------------------
    def article_url(self, article_id: str) -> str:
        return f"{self.base_url}/{self.locale}/a/{article_id}/"

    def fetch_article_page(self, article_id: str) -> str:
        """Fetch one article (item detail) page. Article pages sit behind an interactive
        Cloudflare Turnstile challenge that TLS impersonation alone does not pass. ricardo
        currently re-challenges the next navigation even with a fresh cf_clearance, so the
        reliable payload is the page the solving browser itself renders after the click; the
        replay with the clearance cookie is kept as a fallback because it did work for a window
        on 2026-09-28 and may again. When the IP is in Cloudflare's doghouse the reloaded page
        is challenged again, nothing renders, and this raises ChallengeError. One article
        therefore costs roughly one browser solve (tens of seconds), which makes this a spot
        check, not a bulk fetch."""
        url = self.article_url(article_id)
        try:
            return self.get(url, fail_fast_on_challenge=True)
        except ChallengeError:
            pass
        log.info("article page challenged, solving the turnstile in a real chrome")
        clearance = self._solve_clearance(url)
        if clearance.page_html and not is_challenge_html(clearance.page_html):
            return clearance.page_html
        try:
            return self.get(url, fail_fast_on_challenge=True)
        except ChallengeError:
            self._clearance = None  # do not carry a cookie ricardo rejects
            raise

    def fetch_article_detail(self, article_id: str) -> ArticleDetail:
        """Fetch one article page (one Turnstile solve) and parse the parts worth persisting:
        description HTML, the image gallery and the structured attributes."""
        return parse_article_html(self.fetch_article_page(article_id))

    def category_url(self, slug: str, page: int = 1, **params: str) -> str:
        q = {k: v for k, v in params.items() if v is not None}
        if page > 1:
            q["page"] = str(page)
        url = f"{self.base_url}/{self.locale}/c/{slug}/"
        return f"{url}?{urlencode(q)}" if q else url

    def fetch_category_page(self, slug: str, page: int = 1, **params: str) -> SrpPage:
        """Fetch one page of a category listing. Known params: sort=newest|close_to_end|most_bids,
        offer_type=auction|fixed_price, item_condition=..., seller_type=individual|professionnal."""
        url = self.category_url(slug, page, **params)
        attempts = max(1, settings.parse_retries + 1)
        for attempt in range(1, attempts + 1):
            html = self.get(url)
            try:
                return parse_srp_html(html, slug=slug, page=page)
            except ParseError as e:
                if is_challenge_html(html):
                    raise ChallengeError(url) from e
                # ricardo now and then answers 200 with a page that has no search data in it; the
                # same URL is fine a moment later, and one such page must not cost a whole crawl
                if attempt == attempts:
                    raise ParseError(f"{e} ({url}, {len(html)} bytes, {attempts} attempts)") from e
                log.warning("%s on %s (%d bytes, attempt %d), fetching it again", e, url, len(html), attempt)
                time.sleep(settings.parse_retry_wait * attempt)
        raise AssertionError("unreachable")

    def fetch_sitemap_category_slugs(self) -> list[str]:
        """All category slugs (with ids) from the public sitemaps; ~1700 entries."""
        import re

        slugs: list[str] = []
        for name in ("sitemap-category.xml", "sitemap-subcategory.xml"):
            xml = self.get(f"{self.base_url}/{self.locale}/{name}")
            slugs += re.findall(rf"<loc>{re.escape(self.base_url)}/{self.locale}/c/([^/<]+)/</loc>", xml)
        return slugs
