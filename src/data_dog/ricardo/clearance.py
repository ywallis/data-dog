"""One-off Cloudflare Turnstile solve in a real Chrome to obtain ``cf_clearance``.

Article pages (``/de/a/<id>/``) sit behind an interactive Turnstile challenge ("Verify you are
human") that TLS impersonation alone does not pass. A real Chrome passes it with one click on
the checkbox, Cloudflare sets ``cf_clearance`` (bound to the client IP and the user agent the
browser used), and the challenge then reloads the original article page, whose HTML this module
captures. Replaying the cookie from curl_cffi worked for a short window on 2026-09-28; on
2026-09-29 ricardo re-challenged every further navigation even for the solving browser with a
fresh clearance, so the rendered page is the reliable payload and the cookie is a bonus.

Headless Chrome gives itself away through its user agent (``HeadlessChrome/...``), so the
browser context overrides it with the headed variant of the same Chrome version. That alone
makes the checkbox render and accept the click.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

_UA_TEMPLATE = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/{major}.0.0.0 Safari/537.36"
)


class ClearanceError(RuntimeError):
    """The challenge could not be solved (no Chrome, no playwright, or no clearance in time)."""


@dataclass(frozen=True)
class Clearance:
    """The ``cf_clearance`` cookie value, the user agent Cloudflare bound it to, and the HTML
    the solving browser rendered after the solve (the challenge reloads the original page).
    ``page_html`` is None when the page never came back; it is the reliable payload, because
    ricardo currently re-challenges the next navigation even with a fresh clearance."""

    cookie: str
    user_agent: str
    page_html: str | None = None


def solve_clearance(url: str, *, timeout_s: float = 60.0) -> Clearance:
    """Open ``url`` in the system Chrome, click the Turnstile checkbox if challenged, and
    return the resulting clearance. Raises ``ClearanceError`` when no ``cf_clearance`` cookie
    shows up within ``timeout_s`` seconds."""
    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError as e:  # heavy dependency, imported only when a solve is really needed
        raise ClearanceError("playwright is not installed") from e
    log.info("solving the cloudflare challenge on %s in a real chrome", url)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            try:
                user_agent = _UA_TEMPLATE.format(major=browser.version.split(".")[0])
                context = browser.new_context(user_agent=user_agent, locale="de-CH")
                page = context.new_page()
                page.goto(url, wait_until="domcontentloaded")
                _click_checkbox(page)
                cookie = _await_clearance(context, page, timeout_s)
                page_html = _await_page(page)
            finally:
                browser.close()
    except PlaywrightError as e:
        raise ClearanceError(f"could not solve the challenge on {url}: {e}") from e
    log.info("got cf_clearance (user agent %s)", user_agent)
    return Clearance(cookie=cookie, user_agent=user_agent, page_html=page_html)


_CHALLENGE_MARKER = "check the box below"


def _click_checkbox(page) -> None:
    """Click the "Verify you are human" checkbox when the challenge page is showing. The widget
    frame registers with playwright only sometimes (the page renders it anyway), so the
    reliable anchor is the "check the box below" line, which is English in every locale: click
    the checkbox through the frame when it is reachable, otherwise at the fixed offset below
    that line where the widget renders it."""
    from playwright.sync_api import Error as PlaywrightError

    marker = page.get_by_text(_CHALLENGE_MARKER, exact=False).first
    try:
        marker.wait_for(state="visible", timeout=15000)
    except PlaywrightError:
        return  # no challenge page: nothing to click
    frame = _challenge_frame(page, timeout_s=10)
    if frame is not None:
        box = _widget_box(frame.locator("body"), timeout_s=10)
        if box is not None:
            _click_at(page, box["x"] + 28, box["y"] + box["height"] / 2)
            return
    box = marker.bounding_box()
    if box is None:
        raise ClearanceError("turnstile widget not found on the challenge page")
    _click_at(page, box["x"] + 21, box["y"] + 77)


def _click_at(page, x: float, y: float) -> None:
    page.mouse.move(x, y, steps=15)
    page.mouse.down()
    time.sleep(0.08)
    page.mouse.up()


def _challenge_frame(page, timeout_s: float = 10.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        for frame in page.frames:
            if "challenges.cloudflare.com" in frame.url:
                return frame
        time.sleep(0.25)
    return None


def _widget_box(body, timeout_s: float = 10.0):
    """Wait for the widget body to reach its rendered size; it starts as a 1x1 placeholder."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        box = body.bounding_box()
        if box is not None and box["width"] >= 200:
            return box
        time.sleep(0.25)
    return None


def _await_clearance(context, page, timeout_s: float) -> str:
    # playwright is already imported by the caller; this import is effectively free
    from playwright.sync_api import Error as PlaywrightError

    deadline = time.monotonic() + timeout_s
    reclicked = False
    while time.monotonic() < deadline:
        for cookie in context.cookies():
            if cookie["name"] == "cf_clearance":
                return cookie["value"]
        # one retry: a click that lands while the widget is still initialising is dropped
        if not reclicked and time.monotonic() > deadline - timeout_s + 20:
            reclicked = True
            try:
                _click_checkbox(page)
            except PlaywrightError as e:  # the frame detaches while the solved page navigates
                log.debug("turnstile re-click failed: %s", e)
        time.sleep(0.5)
    raise ClearanceError(f"no cf_clearance cookie within {timeout_s:.0f}s")


def _await_page(page, timeout_s: float = 45.0) -> str | None:
    """Capture the article the challenge reloads after the solve. The reload can itself be
    challenged (observed 2026-09-29: clearance issued, reloaded page challenged again), so
    re-click the widget up to two more times while the page stays on the challenge. Returns
    None when the article never shows (the caller can still try replaying the cookie)."""
    # playwright is already imported by the caller; this import is effectively free
    from playwright.sync_api import Error as PlaywrightError

    deadline = time.monotonic() + timeout_s
    clicks = 0
    next_click = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            title = page.title().lower()
            if title and "moment" not in title and "captcha" not in title:
                return page.content()
        except PlaywrightError:  # mid-navigation, title or content not readable yet
            time.sleep(0.5)
            continue
        if clicks < 2 and time.monotonic() >= next_click:
            clicks += 1
            next_click = time.monotonic() + 12
            try:
                _click_checkbox(page)
            except PlaywrightError as e:
                log.debug("turnstile re-click failed: %s", e)
        time.sleep(0.5)
    return None
