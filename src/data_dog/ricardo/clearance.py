"""One-off Cloudflare Turnstile solve in a real Chrome to obtain ``cf_clearance``.

Article pages (``/de/a/<id>/``) sit behind an interactive Turnstile challenge ("Verify you are
human") that TLS impersonation alone does not pass. A real Chrome passes it with one click on
the checkbox, Cloudflare sets ``cf_clearance`` (bound to the client IP and the user agent the
browser used), and the challenge then reloads the original article page, whose HTML this module
captures. Replaying the cookie from curl_cffi worked for a short window on 2026-09-28; on
2026-09-29 ricardo re-challenged every further navigation even for the solving browser with a
fresh clearance, so the rendered page is the reliable payload and the cookie is a bonus.

The solve runs in the system Chrome driven by zendriver over CDP (no webdriver binary). Before
navigating, the tab pins ``Accept-Language`` to de-CH and normalises the user agent to the
headed form of the same Chrome build: headless Chrome used to give itself away as
``HeadlessChrome/...`` and Cloudflare refused the checkbox, so the UA string is cleaned of any
``Headless`` marker as a safety net. That alone makes the checkbox render and accept the click.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

_ACCEPT_LANGUAGE = "de-CH,de;q=0.9,en;q=0.5"
_CHALLENGE_MARKER = "check the box below"
_POLL_INTERVAL = 0.5
_CLICK_INTERVAL = 5.0
# on top of the caller's timeout: Chrome start, the user agent and the navigation (seconds)
_SETUP_ALLOWANCE = 45.0
_STOP_TIMEOUT = 10.0


class ClearanceError(RuntimeError):
    """The challenge could not be solved (no Chrome, no zendriver, or no clearance in time)."""


@dataclass(frozen=True)
class Clearance:
    """The ``cf_clearance`` cookie value, the user agent Cloudflare bound it to, and the HTML
    the solving browser rendered after the solve (the challenge reloads the original page).
    ``page_html`` is None when the page never came back; it is the reliable payload, because
    ricardo currently re-challenges the next navigation even with a fresh clearance. ``cookie``
    is empty when the page rendered without an observable clearance cookie; the caller must
    still accept the rendered page."""

    cookie: str
    user_agent: str
    page_html: str | None = None


def is_challenge_html(html: str | None) -> bool:
    """Whether ``html`` is a Cloudflare / ricardo challenge page rather than an article."""
    if not html:
        return False
    return any(
        marker in html
        for marker in ("Just a moment", "Ricardo Captcha", _CHALLENGE_MARKER)
    )


def solve_clearance(url: str, *, timeout_s: float = 60.0) -> Clearance:
    """Open ``url`` in the system Chrome, click the Turnstile checkbox if challenged, and
    return the resulting clearance. Raises ``ClearanceError`` when neither a ``cf_clearance``
    cookie nor the article page shows up within ``timeout_s`` seconds."""
    try:
        import zendriver as uc
    except ImportError as e:  # heavy dependency, imported only when a solve is really needed
        raise ClearanceError("zendriver is not installed") from e
    log.info("solving the cloudflare challenge on %s in a real chrome", url)
    try:
        return asyncio.run(_solve(uc, url, timeout_s))
    except ClearanceError:
        raise
    except Exception as e:
        raise ClearanceError(f"could not solve the challenge on {url}: {e}") from e


async def _solve(uc, url: str, timeout_s: float) -> Clearance:
    """``timeout_s`` bounds the wait for the result only. Starting Chrome and each CDP call before
    that have no limit of their own, and a Chrome that hangs there would hold the scrape lock
    forever, so the whole solve also has a hard deadline of ``_SETUP_ALLOWANCE`` seconds more."""
    browser = None
    limit = timeout_s + _SETUP_ALLOWANCE
    try:
        async with asyncio.timeout(limit) as deadline:
            browser = await uc.start(headless=True)
            tab = browser.main_tab or await browser.get("about:blank", new_tab=True)
            user_agent = await _headed_user_agent(tab)
            await tab.set_user_agent(user_agent=user_agent, accept_language=_ACCEPT_LANGUAGE)
            await _navigate(tab, url)
            cookie, page_html = await _await_result(browser, tab, timeout_s)
    except TimeoutError as e:
        if not deadline.expired():
            raise
        raise ClearanceError(f"the browser did not answer within {limit:.0f}s") from e
    finally:
        if browser is not None:
            try:
                await asyncio.wait_for(browser.stop(), _STOP_TIMEOUT)
            except Exception as e:  # a cleanup error or a hung stop must not mask the solve result
                log.debug("could not stop the browser cleanly: %r", e)
                _kill(browser)
    log.info(
        "solved the challenge (cookie %s, article page %s, user agent %s)",
        "yes" if cookie else "no",
        "yes" if page_html is not None else "no",
        user_agent,
    )
    return Clearance(cookie=cookie, user_agent=user_agent, page_html=page_html)


def _kill(browser) -> None:
    """Kill a Chrome whose ``stop`` failed, and remove its temporary profile. ``stop`` asks Chrome
    to close before it terminates the process, so a frozen Chrome hangs it there, and by then it
    has dropped its own exit cleanup: without this every such solve leaves a Chrome behind."""
    process = getattr(browser, "_process", None)
    try:
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(5)
    except Exception as e:
        log.warning("could not kill the browser: %r", e)
    config = getattr(browser, "config", None)
    if config is not None and not config.uses_custom_data_dir:
        shutil.rmtree(config.user_data_dir, ignore_errors=True)


async def _navigate(tab, url: str) -> None:
    """Start the navigation on the same tab that carries the user-agent override. Unlike
    ``browser.get`` this does not depend on a target-info event arriving within 10 seconds, and
    it fails fast on a CDP navigation error instead of waiting on an unrelated tab."""
    from zendriver import cdp

    try:
        result = await tab.send(cdp.page.navigate(url))
    except Exception as e:
        raise ClearanceError(f"could not open {url}: {e}") from e
    if isinstance(result, tuple) and len(result) > 2 and result[2]:
        raise ClearanceError(f"could not open {url}: {result[2]}")


async def _headed_user_agent(tab) -> str:
    """Read the live user agent and drop the ``Headless`` marker from it. The result names the
    same Chrome build a headed session would, and it is the exact string Cloudflare binds the
    clearance to, so the caller must replay the cookie with it verbatim."""
    user_agent = await tab.evaluate("navigator.userAgent")
    if not isinstance(user_agent, str) or not user_agent:
        raise ClearanceError("could not read the user agent from the browser")
    return user_agent.replace("Headless", "")


async def _click_checkbox(tab) -> bool:
    """Click the "Verify you are human" checkbox when the challenge page is showing. The
    reliable anchor is the "check the box below" line, which is English in every locale: click
    the checkbox at the measured widget box when that is available, otherwise at the fixed
    offset below that line where the widget renders it. A click that lands while the widget is
    still initialising is dropped, so callers re-click until one takes. Returns whether a click
    was attempted."""
    box = await _widget_box(tab, timeout_s=3)
    if box is not None:
        await _click_at(tab, box.x + 28, box.y + box.height / 2)
        return True
    marker = await _find_marker(tab)
    if marker is None:
        return False  # no challenge page: nothing to click
    box = await _widget_box(tab, timeout_s=2)
    if box is not None:
        await _click_at(tab, box.x + 28, box.y + box.height / 2)
        return True
    pos = await _position(marker)
    if pos is None:
        return False  # the page is mid-reload; the caller re-clicks
    await _click_at(tab, pos.x + 21, pos.y + 77)
    return True


async def _find_marker(tab):
    """Return the element holding the challenge copy, or None when no challenge page is up.
    The copy is served in the challenge HTML itself, so a short wait is enough; zendriver
    raises TimeoutError when the text never appears, which is the normal case on a page that
    was not challenged at all."""
    try:
        return await tab.find(_CHALLENGE_MARKER, timeout=2)
    except Exception as e:  # TimeoutError, or a connection blip mid-reload
        log.debug("challenge marker not found: %s", e)
        return None


async def _click_at(tab, x: float, y: float) -> None:
    await tab.mouse_move(x, y, steps=15)
    await tab.mouse_down(x, y)
    await asyncio.sleep(0.08)
    await tab.mouse_up(x, y)


@dataclass(frozen=True)
class _Box:
    """A rendered box in main-frame viewport pixels."""

    x: float
    y: float
    width: float
    height: float


async def _widget_box(tab, timeout_s: float = 5.0):
    """Widget box in main-frame viewport pixels, or None while the widget has not rendered.
    The widget is an out-of-process frame: the main document holds no <iframe> element for it
    (only the challenge platform's 1x1 beacon), and a body queried inside the frame reports
    frame-local pixels. The box is therefore read from the frame owner node, whose quads are
    main-frame pixels. It starts as a 1x1 placeholder, so poll until it reaches its size."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        box = await _measure_widget(tab)
        if box is not None and box.width >= 200:
            return box
        await asyncio.sleep(0.25)
    return None


async def _measure_widget(tab):
    from zendriver import cdp

    try:
        frames = await tab.get_frames()
        frame = next(
            (f for f in frames if f.target and "challenges.cloudflare.com" in f.target.url),
            None,
        )
        if frame is None:
            return None
        tree = await frame.send(cdp.page.get_frame_tree())
        backend_node_id, _ = await tab.send(cdp.dom.get_frame_owner(frame_id=tree.frame.id_))
        node = await tab.send(cdp.dom.resolve_node(backend_node_id=backend_node_id))
        quads = await tab.send(cdp.dom.get_content_quads(object_id=node.object_id))
    except Exception as e:  # frame detaches while the challenge reloads
        log.debug("could not measure the turnstile widget: %s", e)
        return None
    if not quads:
        return None
    xs, ys = quads[0][0::2], quads[0][1::2]
    return _Box(x=min(xs), y=min(ys), width=max(xs) - min(xs), height=max(ys) - min(ys))


async def _position(element):
    """Element box in viewport pixels, or None while the element has no rendered box yet or
    just detached during the challenge reload."""
    try:
        return await element.get_position()
    except Exception as e:
        log.debug("could not measure element: %s", e)
        return None


async def _read_cookie(browser) -> str | None:
    """Return the value of the ``cf_clearance`` cookie, or None when it is not set yet."""
    try:
        for cookie in await browser.cookies.get_all():
            if cookie.name == "cf_clearance" and cookie.value:
                return cookie.value
    except Exception as e:  # cookies unreadable mid-navigation
        log.debug("could not read cookies: %s", e)
    return None


def _is_challenge_title(title: str) -> bool:
    title = title.lower()
    return "moment" in title or "captcha" in title


async def _article_page(tab) -> str | None:
    """The rendered article HTML, or None while the page is a challenge, still loading, or
    mid-navigation. The title is readable from ``<head>`` long before the streamed body
    finishes, while the article sits deep in that body, so wait for ``readyState`` to pass
    ``loading`` first and also reject challenge HTML that carries a non-challenge title."""
    try:
        title = await tab.evaluate("document.title")
        ready = await tab.evaluate("document.readyState")
    except Exception:  # mid-navigation, title or readyState not readable yet
        return None
    if not isinstance(title, str) or not title or ready not in ("interactive", "complete"):
        return None
    if _is_challenge_title(title):
        return None
    try:
        html = await tab.get_content()
    except Exception:  # content detached during a challenge reload
        return None
    if not isinstance(html, str) or not html or is_challenge_html(html):
        return None
    return html


async def _await_result(browser, tab, timeout_s: float) -> tuple[str, str | None]:
    """Wait until the article page renders, or a clearance cookie appears, while re-clicking
    the Turnstile widget periodically. Returns ``(cookie, page_html)``: ``page_html`` is the
    article once it renders; if only the cookie ever appears, ``page_html`` is None so the
    caller can replay the cookie with curl_cffi. Raises ``ClearanceError`` when neither shows
    up in time."""
    deadline = time.monotonic() + timeout_s
    next_click = 0.0
    cookie = ""
    while time.monotonic() < deadline:
        cookie = await _read_cookie(browser) or cookie
        page = await _article_page(tab)
        if page is not None:
            return cookie, page
        if time.monotonic() >= next_click:
            try:
                await _click_checkbox(tab)
            except Exception as e:  # the frame detaches while the solved page navigates
                log.debug("turnstile click failed: %s", e)
            next_click = time.monotonic() + _CLICK_INTERVAL
        await asyncio.sleep(_POLL_INTERVAL)
    if cookie:
        return cookie, None
    raise ClearanceError(f"no cf_clearance cookie or article page within {timeout_s:.0f}s")


async def _await_clearance(browser, tab, timeout_s: float) -> str:
    """Poll for the ``cf_clearance`` cookie, re-clicking the widget every few seconds: a click
    that lands while the widget is still initialising is dropped, and the widget can take tens
    of seconds to become clickable."""
    deadline = time.monotonic() + timeout_s
    next_click = time.monotonic() + _CLICK_INTERVAL
    while time.monotonic() < deadline:
        cookie = await _read_cookie(browser)
        if cookie:
            return cookie
        if time.monotonic() >= next_click:
            next_click = time.monotonic() + _CLICK_INTERVAL
            try:
                await _click_checkbox(tab)
            except Exception as e:  # the frame detaches while the solved page navigates
                log.debug("turnstile re-click failed: %s", e)
        await asyncio.sleep(_POLL_INTERVAL)
    raise ClearanceError(f"no cf_clearance cookie within {timeout_s:.0f}s")


async def _await_page(tab, timeout_s: float = 45.0) -> str | None:
    """Capture the article the challenge reloads after the solve. The reload can itself be
    challenged (observed 2026-09-29: clearance issued, reloaded page challenged again), so
    re-click the widget while the page stays on the challenge. Returns None when the article
    never shows (the caller can still try replaying the cookie)."""
    deadline = time.monotonic() + timeout_s
    next_click = time.monotonic() + _CLICK_INTERVAL
    while time.monotonic() < deadline:
        page = await _article_page(tab)
        if page is not None:
            return page
        if time.monotonic() >= next_click:
            next_click = time.monotonic() + _CLICK_INTERVAL
            try:
                await _click_checkbox(tab)
            except Exception as e:
                log.debug("turnstile re-click failed: %s", e)
        await asyncio.sleep(_POLL_INTERVAL)
    return None
