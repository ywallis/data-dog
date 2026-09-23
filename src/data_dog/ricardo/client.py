"""HTTP client for ricardo.ch.

ricardo.ch sits behind a Cloudflare managed challenge that blocks plain ``curl``/``requests`` and
headless Chromium. Impersonating a real browser's TLS fingerprint with ``curl_cffi`` passes it
without any JavaScript execution, which keeps the scraper cheap. Be polite: one request per
second is fine, the limits beyond that are unknown.
"""

from __future__ import annotations

import logging
import random
import threading
import time
from urllib.parse import urlencode

from curl_cffi import requests

from ..config import settings
from .models import SrpPage
from .parser import ParseError, parse_srp_html

log = logging.getLogger(__name__)


class ChallengeError(RuntimeError):
    """We were served the Cloudflare / 'Ricardo Captcha' page instead of content."""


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
        self._impersonate = impersonate or settings.impersonate
        self._session = self._new_session()
        self._requests_in_session = 0
        self._lock = threading.Lock()
        self._last_request = 0.0

    def _new_session(self) -> requests.Session:
        return requests.Session(
            impersonate=self._impersonate,
            headers={"Accept-Language": f"{self.locale}-CH,{self.locale};q=0.9,en;q=0.5"},
        )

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
        new = min(settings.max_request_interval, self.min_interval * settings.backoff_growth)
        if new != self.min_interval:
            log.info("request interval %.1fs -> %.1fs", self.min_interval, new)
            self.min_interval = new

    def get(self, url: str) -> str:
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
                    return r.text
                if r.status_code == 404:
                    raise FileNotFoundError(url)
                challenged = "Just a moment" in r.text or "Ricardo Captcha" in r.text
                if challenged:
                    last_exc = ChallengeError(f"{r.status_code} challenge on {url}")
                else:
                    last_exc = RuntimeError(f"HTTP {r.status_code} on {url}")
                log.warning("%s (attempt %d)", last_exc, attempt + 1)
                if r.status_code == 429 or challenged:
                    # limits are per session: a new one is usually served right away, but also
                    # honour Retry-After and get permanently slower so it happens less often.
                    retry_after = r.headers.get("retry-after")
                    wait = float(retry_after) if retry_after and retry_after.isdigit() else 15.0 * (attempt + 1)
                    self._slow_down()
                    self.rotate_session(f"HTTP {r.status_code}")
            time.sleep(wait)
        assert last_exc is not None
        raise last_exc

    # -- ricardo specific --------------------------------------------------------------------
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
        html = self.get(url)
        try:
            return parse_srp_html(html, slug=slug, page=page)
        except ParseError as e:
            if "Just a moment" in html or "Ricardo Captcha" in html:
                raise ChallengeError(url) from e
            raise

    def fetch_sitemap_category_slugs(self) -> list[str]:
        """All category slugs (with ids) from the public sitemaps; ~1700 entries."""
        import re

        slugs: list[str] = []
        for name in ("sitemap-category.xml", "sitemap-subcategory.xml"):
            xml = self.get(f"{self.base_url}/{self.locale}/{name}")
            slugs += re.findall(rf"<loc>{re.escape(self.base_url)}/{self.locale}/c/([^/<]+)/</loc>", xml)
        return slugs
