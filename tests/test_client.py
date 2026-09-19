"""Retry / rate-limit behaviour of RicardoClient with a fake HTTP session (no network)."""

from data_dog import config
from data_dog.ricardo.client import RicardoClient


class FakeResponse:
    def __init__(self, status, text="<html>ok</html>", headers=None):
        self.status_code, self.text, self.headers = status, text, headers or {}


class FakeSession:
    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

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
    sessions = [FakeSession([FakeResponse(429, headers={"retry-after": "3"})]), FakeSession([FakeResponse(200, "fresh")])]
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
