"""Retry / rate-limit behaviour of RicardoClient with a fake HTTP session (no network)."""

from data_dog import config
from data_dog.ricardo.clearance import Clearance
from data_dog.ricardo.client import ChallengeError, RicardoClient


class FakeResponse:
    def __init__(self, status, text="<html>ok</html>", headers=None):
        self.status_code, self.text, self.headers = status, text, headers or {}


class FakeCookies(dict):
    def set(self, key, value):
        self[key] = value


class FakeSession:
    def __init__(self, script):
        self.script = list(script)
        self.calls = 0
        self.headers = {}
        self.cookies = FakeCookies()

    def get(self, url, timeout):
        self.calls += 1
        return self.script.pop(0)

    def close(self):
        pass


def test_429_rotates_session_slows_down_and_recovers(monkeypatch):
    monkeypatch.setattr(config.settings, "session_rotate_every", 0)
    sleeps = []
    monkeypatch.setattr("data_dog.ricardo.client.time.sleep", lambda s: sleeps.append(s))
    client = RicardoClient(min_interval=0)
    sessions = [
        FakeSession([FakeResponse(429, headers={"retry-after": "3"})]),
        FakeSession([FakeResponse(200, "fresh")]),
    ]
    monkeypatch.setattr(client, "_new_session", lambda: sessions.pop(0))
    monkeypatch.setattr(client, "_session", sessions.pop(0))

    assert client.get("https://example/x") == "fresh"
    assert sleeps == [3.0]  # honoured Retry-After
    assert client.min_interval == 0  # 0 * growth stays 0; growth is multiplicative
    assert not sessions  # second (fresh) session was used


def test_interval_grows_on_429(monkeypatch):
    monkeypatch.setattr(config.settings, "session_rotate_every", 0)
    monkeypatch.setattr("data_dog.ricardo.client.time.sleep", lambda s: None)
    client = RicardoClient(min_interval=1.0)
    monkeypatch.setattr(client, "_new_session", lambda: FakeSession([FakeResponse(200)]))
    monkeypatch.setattr(client, "_session", FakeSession([FakeResponse(429)]))
    client.get("https://example/x")
    assert client.min_interval == 1.5


def test_gives_up_after_max_retries(monkeypatch):
    import pytest

    monkeypatch.setattr(config.settings, "session_rotate_every", 0)
    monkeypatch.setattr(config.settings, "max_retries", 1)
    monkeypatch.setattr("data_dog.ricardo.client.time.sleep", lambda s: None)
    client = RicardoClient(min_interval=0)
    monkeypatch.setattr(client, "_session", FakeSession([FakeResponse(500), FakeResponse(500)]))
    with pytest.raises(RuntimeError, match="HTTP 500"):
        client.get("https://example/x")


def test_retry_after_on_503_is_honoured(monkeypatch):
    monkeypatch.setattr(config.settings, "session_rotate_every", 0)
    sleeps = []
    monkeypatch.setattr("data_dog.ricardo.client.time.sleep", lambda s: sleeps.append(s))
    client = RicardoClient(min_interval=0)
    monkeypatch.setattr(
        client, "_session", FakeSession([FakeResponse(503, headers={"retry-after": "7"}), FakeResponse(200, "ok")])
    )
    assert client.get("https://example/x") == "ok"
    assert sleeps == [7.0]


def test_long_retry_after_fails_fast(monkeypatch):
    import pytest

    from data_dog.ricardo.client import RateLimitedError

    monkeypatch.setattr(config.settings, "session_rotate_every", 0)
    monkeypatch.setattr(config.settings, "max_retry_after", 120)
    sleeps = []
    monkeypatch.setattr("data_dog.ricardo.client.time.sleep", lambda s: sleeps.append(s))
    client = RicardoClient(min_interval=1.0)
    fresh = FakeSession([FakeResponse(200, "never")])
    monkeypatch.setattr(client, "_new_session", lambda: fresh)
    monkeypatch.setattr(client, "_session", FakeSession([FakeResponse(503, headers={"retry-after": "1800"})]))
    with pytest.raises(RateLimitedError) as e:
        client.get("https://example/x")
    assert e.value.retry_after == 1800
    assert sleeps == [] and fresh.calls == 0  # no retry, no waiting inside the request
    assert client.min_interval == 1.5  # still counts as a slow-down


def test_interval_recovers_after_clean_responses(monkeypatch):
    monkeypatch.setattr(config.settings, "session_rotate_every", 0)
    monkeypatch.setattr(config.settings, "recover_after", 3)
    monkeypatch.setattr("data_dog.ricardo.client.time.sleep", lambda s: None)
    client = RicardoClient(min_interval=1.0)
    script = [FakeResponse(429), FakeResponse(429)] + [FakeResponse(200)] * 10
    session = FakeSession(script)
    monkeypatch.setattr(client, "_new_session", lambda: session)
    monkeypatch.setattr(client, "_session", session)
    client.get("https://example/1")  # two 429s then 200: 1.0 -> 1.5 -> 2.25
    assert client.min_interval == 2.25
    for _ in range(2):
        client.get("https://example/2")  # 3 clean responses in total -> one step back
    assert client.min_interval == 1.5
    for _ in range(3):
        client.get("https://example/3")  # 3 more -> base, never below
    assert client.min_interval == 1.0
    for _ in range(3):
        client.get("https://example/4")
    assert client.min_interval == 1.0


CHALLENGE = FakeResponse(429, "<title>Ricardo Captcha</title>")


def _client_with_session(monkeypatch, session):
    monkeypatch.setattr(config.settings, "session_rotate_every", 0)
    monkeypatch.setattr("data_dog.ricardo.client.time.sleep", lambda s: None)
    client = RicardoClient(min_interval=0)
    monkeypatch.setattr(client, "_session", session)
    return client


def test_article_page_passes_plain_when_not_challenged(monkeypatch):
    import pytest

    client = _client_with_session(monkeypatch, FakeSession([FakeResponse(200, "article")]))
    monkeypatch.setattr(
        "data_dog.ricardo.client.solve_clearance", lambda url, **kw: pytest.fail("no solve needed")
    )
    assert client.fetch_article_page("42") == "article"
    assert client._clearance is None


def test_article_page_uses_the_page_the_solving_browser_rendered(monkeypatch):
    session = FakeSession([CHALLENGE])
    client = _client_with_session(monkeypatch, session)
    monkeypatch.setattr(client, "_new_session", lambda: session)
    solves = []

    def fake_solve(url, **kw):
        solves.append(url)
        return Clearance(cookie="cf-cookie", user_agent="UA/1.0", page_html="<html>article</html>")

    monkeypatch.setattr("data_dog.ricardo.client.solve_clearance", fake_solve)
    assert client.fetch_article_page("42") == "<html>article</html>"
    assert solves == ["https://www.ricardo.ch/de/a/42/"]
    assert session.calls == 1  # no replay needed: the browser already has the page
    assert client._clearance is not None


def test_article_page_replays_clearance_when_browser_returns_no_page(monkeypatch):
    session = FakeSession([CHALLENGE, FakeResponse(200, "article")])
    client = _client_with_session(monkeypatch, session)
    monkeypatch.setattr(client, "_new_session", lambda: session)
    solves = []

    def fake_solve(url, **kw):
        solves.append(url)
        return Clearance(cookie="cf-cookie", user_agent="UA/1.0")  # no page_html

    monkeypatch.setattr("data_dog.ricardo.client.solve_clearance", fake_solve)
    assert client.fetch_article_page("42") == "article"
    assert solves == ["https://www.ricardo.ch/de/a/42/"]
    assert client._clearance == Clearance(cookie="cf-cookie", user_agent="UA/1.0")


def test_clearance_is_baked_into_new_sessions():
    client = RicardoClient(min_interval=0)
    client._clearance = Clearance(cookie="cf-cookie", user_agent="UA/1.0")
    session = client._new_session()
    assert session.headers["user-agent"] == "UA/1.0"  # bound to the cookie, set together
    assert session.cookies.get("cf_clearance") == "cf-cookie"


def test_article_page_raises_and_drops_clearance_when_rejected(monkeypatch):
    import pytest

    session = FakeSession([CHALLENGE, CHALLENGE])
    client = _client_with_session(monkeypatch, session)
    monkeypatch.setattr(client, "_new_session", lambda: session)
    monkeypatch.setattr(
        "data_dog.ricardo.client.solve_clearance",
        lambda url, **kw: Clearance(cookie="cf-cookie", user_agent="UA/1.0"),
    )
    with pytest.raises(ChallengeError):
        client.fetch_article_page("42")
    assert client._clearance is None  # a rejected cookie is not carried around


def test_article_page_rejects_a_rendered_challenge_and_replays_clearance(monkeypatch):
    session = FakeSession([CHALLENGE, FakeResponse(200, "article")])
    client = _client_with_session(monkeypatch, session)
    monkeypatch.setattr(client, "_new_session", lambda: session)
    monkeypatch.setattr(
        "data_dog.ricardo.client.solve_clearance",
        lambda url, **kw: Clearance(
            cookie="cf-cookie", user_agent="UA/1.0", page_html="<title>Just a moment...</title>"
        ),
    )
    assert client.fetch_article_page("42") == "article"


def test_article_page_accepts_rendered_page_without_cookie_without_poisoning_session(monkeypatch):
    session = FakeSession([CHALLENGE])
    client = _client_with_session(monkeypatch, session)
    monkeypatch.setattr(client, "_new_session", lambda: session)
    monkeypatch.setattr(
        "data_dog.ricardo.client.solve_clearance",
        lambda url, **kw: Clearance(cookie="", user_agent="UA/1.0", page_html="<html>article</html>"),
    )
    assert client.fetch_article_page("42") == "<html>article</html>"
    fresh = RicardoClient(min_interval=0)
    fresh._clearance = client._clearance
    fresh_session = fresh._new_session()
    assert fresh_session.cookies.get("cf_clearance") is None  # no empty cookie in the session


class FakeTab:
    """Serves one scripted ``(title, readyState)`` per poll and records how it was captured."""

    def __init__(self, polls, content="<html>article</html>"):
        self.polls = list(polls)
        self.content = content
        self.i = 0
        self.content_calls = 0
        self.ready_at_capture = None
        self._ready = None

    async def evaluate(self, expr):
        title, ready = self.polls[min(self.i, len(self.polls) - 1)]
        if expr == "document.title":
            return title
        if expr == "document.readyState":
            self._ready = ready
            self.i += 1
            return ready
        raise AssertionError(expr)

    async def get_content(self):
        self.content_calls += 1
        self.ready_at_capture = self._ready
        return self.content


def test_await_page_waits_for_document_to_finish_parsing(monkeypatch):
    import asyncio

    from data_dog.ricardo import clearance

    async def _no_sleep(_):
        return None

    monkeypatch.setattr(clearance.asyncio, "sleep", _no_sleep)
    # title readable from <head> immediately, but the body is still streaming on the first poll:
    # capturing then returned __NEXT_DATA__ truncated mid-string (live, 2026-10-13)
    tab = FakeTab([("Tudor Black Bay", "loading"), ("Tudor Black Bay", "complete")])
    assert asyncio.run(clearance._await_page(tab)) == "<html>article</html>"
    assert tab.content_calls == 1              # captured exactly once, after readyState passed
    assert tab.ready_at_capture == "complete"  # never captured while the document was still loading
    assert tab.i == 2                          # it did not trust the first (loading) poll


class FakeCookieBrowser:
    def __init__(self, cookies=()):
        self.cookies = self
        self._cookies = list(cookies)

    async def get_all(self):
        class C:
            def __init__(self, name, value):
                self.name, self.value = name, value

        return [C("cf_clearance", c) for c in self._cookies]


def test_await_result_accepts_rendered_article_without_cookie(monkeypatch):
    import asyncio

    from data_dog.ricardo import clearance

    async def _no_click(_):
        return False

    monkeypatch.setattr(clearance, "_click_checkbox", _no_click)
    tab = FakeTab([("Tudor Black Bay", "complete")])
    cookie, html = asyncio.run(clearance._await_result(FakeCookieBrowser(), tab, 5))
    assert cookie == "" and html == "<html>article</html>"


def test_await_result_rejects_challenge_html_and_returns_cookie_after_timeout(monkeypatch):
    import asyncio

    from data_dog.ricardo import clearance

    async def _noop(*_a, **_kw):
        return None

    monkeypatch.setattr(clearance, "_click_checkbox", _noop)
    monkeypatch.setattr(clearance.asyncio, "sleep", _noop)
    now = [0.0]

    def monotonic():
        now[0] += 1.0
        return now[0]

    monkeypatch.setattr(clearance.time, "monotonic", monotonic)
    tab = FakeTab([("Ricardo", "complete")], content="<html>Just a moment...</html>")
    cookie, html = asyncio.run(clearance._await_result(FakeCookieBrowser(["cookie"]), tab, 2))
    assert cookie == "cookie" and html is None


class FakeSolveTab:
    def __init__(self):
        self.user_agent = None
        self.language = None
        self.navigated = []

    async def evaluate(self, expr):
        if expr == "navigator.userAgent":
            return "Mozilla/5.0 HeadlessChrome/130.0 Safari/537.36"
        if expr == "document.title":
            return "Tudor Black Bay"
        if expr == "document.readyState":
            return "complete"
        raise AssertionError(expr)

    async def set_user_agent(self, user_agent=None, accept_language=None):
        self.user_agent, self.language = user_agent, accept_language

    async def send(self, cmd):
        self.navigated.append(cmd)
        return (None, None, None, None)

    async def get_content(self):
        return "<html>article</html>"


class FakeSolveBrowser:
    def __init__(self):
        self.tab = FakeSolveTab()
        self.main_tab = self.tab
        self.cookies = FakeCookieBrowser()
        self.stopped = False
        self.got = False

    async def get(self, *a, **kw):
        self.got = True
        return self.tab

    async def stop(self):
        self.stopped = True


class FakeUc:
    def __init__(self, browser):
        self.browser = browser
        self.started = []

    async def start(self, **kw):
        self.started.append(kw)
        return self.browser


def test_solve_sets_user_agent_and_navigates_the_same_tab(monkeypatch):
    import asyncio

    from data_dog.ricardo import clearance

    browser = FakeSolveBrowser()
    uc = FakeUc(browser)
    got = asyncio.run(clearance._solve(uc, "https://example/a/1/", 5))
    assert got.user_agent == "Mozilla/5.0 Chrome/130.0 Safari/537.36"
    assert got.page_html == "<html>article</html>"
    assert browser.tab.user_agent == got.user_agent
    assert browser.tab.language == "de-CH,de;q=0.9,en;q=0.5"
    assert len(browser.tab.navigated) == 1  # same tab, not a second browser.get() tab
    assert not browser.got and browser.stopped


class _HungTab:
    async def evaluate(self, _js):
        import asyncio

        await asyncio.sleep(3600)  # a Chrome that is alive but never answers


class _HungBrowser:
    def __init__(self, profile):
        import subprocess
        import sys
        import types

        self.main_tab = _HungTab()
        self.stop_called = False
        self._process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
        self.config = types.SimpleNamespace(uses_custom_data_dir=False, user_data_dir=str(profile))

    async def stop(self):
        import asyncio

        self.stop_called = True
        await asyncio.sleep(3600)  # and does not shut down either


def test_a_hung_browser_fails_the_solve_instead_of_blocking_forever(monkeypatch, tmp_path):
    import asyncio
    import time
    import types

    import pytest

    from data_dog.ricardo import clearance

    monkeypatch.setattr(clearance, "_SETUP_ALLOWANCE", 0.05)
    monkeypatch.setattr(clearance, "_STOP_TIMEOUT", 0.05)
    profile = tmp_path / "profile"
    profile.mkdir()
    browser = _HungBrowser(profile)

    async def start(headless):
        return browser

    t0 = time.monotonic()
    with pytest.raises(clearance.ClearanceError, match="did not answer"):
        asyncio.run(clearance._solve(types.SimpleNamespace(start=start), "https://example.invalid/", 0.05))
    assert time.monotonic() - t0 < 5
    assert browser.stop_called
    assert browser._process.poll() is not None  # killed, not left behind
    assert not profile.exists()
