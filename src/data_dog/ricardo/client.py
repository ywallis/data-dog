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
        self._session = requests.Session(
            impersonate=impersonate or settings.impersonate,
            headers={"Accept-Language": f"{self.locale}-CH,{self.locale};q=0.9,en;q=0.5"},
        )
        self._lock = threading.Lock()
        self._last_request = 0.0

    # -- low level -------------------------------------------------------------------------
    def _throttle(self) -> None:
        with self._lock:
            wait = self._last_request + self.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()

    def get(self, url: str) -> str:
        last_exc: Exception | None = None
        for attempt in range(settings.max_retries + 1):
            self._throttle()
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
                if r.status_code in (403, 429, 503) and ("Just a moment" in r.text or "Captcha" in r.text):
                    last_exc = ChallengeError(f"{r.status_code} challenge on {url}")
                else:
                    last_exc = RuntimeError(f"HTTP {r.status_code} on {url}")
                log.warning("%s (attempt %d)", last_exc, attempt + 1)
            time.sleep(min(60, 2 ** attempt) + random.uniform(0, 1))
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
        """Fetch one page of a category listing. Known params: offer_type=auction|fixed_price,
        item_condition=..., seller_type=individual|professionnal."""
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
