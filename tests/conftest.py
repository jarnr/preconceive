import os
import threading
from itertools import count
from urllib.parse import parse_qs, urlparse

# Must be set before app.py is imported: it builds an app at import time, and
# that app must not start crawling Archidekt.
os.environ["PREFETCH_ON_START"] = "0"

import pytest  # noqa: E402
import requests  # noqa: E402

import app as app_module  # noqa: E402


def deck(id, name="Deck", colors="", size=100, featured=None):
    """An Archidekt-shaped deck. colors is a string like "RWB"."""
    return {
        "id": id,
        "name": name,
        "size": size,
        "featured": featured,
        "colors": {c: 3 for c in colors},
    }


class FakeResponse:
    def __init__(self, status_code, data=None):
        self.status_code = status_code
        self._data = data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)

    def json(self):
        return self._data


class FakeArchidekt:
    """Stands in for requests.get against the Archidekt decks API."""

    page_size = 2

    def __init__(self):
        self.decks = {}            # username -> list of deck dicts
        self.urls = []             # every URL requested
        self.rate_limit_next = 0   # answer this many upcoming requests with 429
        self.fail_users = set()    # usernames that get HTTP 500
        self.gate = None           # threading.Event to hold requests until set

    def get(self, url, headers=None, timeout=None):
        self.urls.append(url)
        if self.gate is not None:
            self.gate.wait(5)
        if self.rate_limit_next > 0:
            self.rate_limit_next -= 1
            return FakeResponse(429)
        query = parse_qs(urlparse(url).query)
        username = query["ownerUsername"][0]
        if username in self.fail_users:
            return FakeResponse(500)
        page = int(query.get("page", ["1"])[0])
        decks = self.decks.get(username, [])
        start = (page - 1) * self.page_size
        more = start + self.page_size < len(decks)
        return FakeResponse(200, {
            "count": len(decks),
            # Archidekt really does hand back http:// next links.
            "next": f"http://archidekt.com/api/decks/v3/?ownerUsername={username}&page={page + 1}" if more else None,
            "results": decks[start:start + self.page_size],
        })


@pytest.fixture
def archidekt(monkeypatch):
    fake = FakeArchidekt()
    monkeypatch.setattr(app_module.requests, "get", fake.get)
    monkeypatch.setattr(app_module, "sleep", lambda s: None)
    monkeypatch.setattr(app_module, "UPSTREAM_MIN_INTERVAL", 0)
    monkeypatch.setattr(app_module, "UPSTREAM_429_BACKOFF", [0, 0, 0])
    monkeypatch.setattr(app_module, "PICK_WAIT_SECONDS", 2)
    yield fake
    if fake.gate is not None:
        fake.gate.set()  # release any background load still waiting


@pytest.fixture
def client(archidekt, monkeypatch):
    """A fresh app (empty cache, fresh rate limiter) behind one trusted proxy."""
    monkeypatch.setenv("TRUSTED_PROXIES", "1")
    flask_app = app_module.create_app()
    flask_app.testing = True
    return flask_app.test_client()


_ips = count(1)


@pytest.fixture
def pick(client):
    """Call /pick; each call comes from a new client IP unless one is given."""
    def _pick(ip=None, headers=None, **params):
        if ip is None:
            n = next(_ips)
            ip = f"10.{n >> 16 & 255}.{n >> 8 & 255}.{n & 255}"
        environ = {"REMOTE_ADDR": ip}
        resp = client.get("/pick", query_string=params, headers=headers or {}, environ_base=environ)
        return resp
    return _pick


@pytest.fixture
def gate(archidekt):
    archidekt.gate = threading.Event()
    return archidekt.gate
