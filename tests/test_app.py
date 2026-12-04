import base64
import hashlib
import re

import pytest
import requests

import app as app_module
from conftest import deck


# --- color handling -------------------------------------------------------

def test_every_color_combination_has_an_order():
    assert len(app_module.COLOR_ORDERS) == 31


@pytest.mark.parametrize("ordered", ["".join(v) for v in app_module.COLOR_ORDERS.values()])
def test_deck_colors_uses_conventional_order(ordered):
    scrambled = {c: 1 for c in reversed(ordered)}
    assert app_module.deck_colors(scrambled) == list(ordered)


@pytest.mark.parametrize("colors, expected", [
    ({"R": 1, "W": 1, "B": 1}, "RWB"),   # Mardu
    ({"W": 1, "B": 1, "G": 1}, "WBG"),   # Abzan
    ({"G": 1, "U": 1, "R": 1}, "GUR"),   # Temur
    ({"U": 1, "R": 1, "W": 1}, "URW"),   # Jeskai
    ({"B": 1, "G": 1, "U": 1}, "BGU"),   # Sultai
])
def test_deck_colors_wedges(colors, expected):
    assert app_module.deck_colors(colors) == list(expected)


@pytest.mark.parametrize("raw, expected", [
    ({"W": 0, "U": 2}, ["U"]),
    ({"W": "3", "U": "x", "B": None}, ["W"]),
    ({}, []),
    (None, []),
    ([], []),
])
def test_deck_colors_tolerates_odd_input(raw, expected):
    assert app_module.deck_colors(raw) == expected


# --- fetching from Archidekt ----------------------------------------------

def fetch(username):
    return app_module.fetch_all_decks(app_module.ARCHIDEKT_USER_URL.format(username=username))


def test_fetch_follows_pagination_over_https(archidekt):
    archidekt.decks["u"] = [deck(i, colors="G") for i in range(1, 6)]  # 3 pages
    decks = fetch("u")
    assert [d["id"] for d in decks] == [1, 2, 3, 4, 5]
    assert len(archidekt.urls) == 3
    assert all(url.startswith("https://") for url in archidekt.urls)


def test_fetch_keeps_only_commander_decks_with_ids(archidekt):
    archidekt.decks["u"] = [
        deck(1, size=100),
        deck(2, size=60),
        deck(None, size=100),
    ]
    assert [d["id"] for d in fetch("u")] == [1]


def test_fetch_stores_only_needed_fields_with_ordered_colors(archidekt):
    archidekt.decks["u"] = [deck(7, "Mardu", "WBR", featured="https://img")]
    assert fetch("u") == [{"id": 7, "name": "Mardu", "featured": "https://img", "colors": ["R", "W", "B"]}]


def test_fetch_reports_progress(archidekt):
    archidekt.decks["u"] = [deck(i) for i in range(1, 4)]
    seen = []
    app_module.fetch_all_decks(app_module.ARCHIDEKT_USER_URL.format(username="u"),
                               lambda n, total: seen.append((n, total)))
    assert seen == [(2, 3), (3, 3)]


def test_fetch_retries_after_rate_limit(archidekt):
    archidekt.decks["u"] = [deck(1)]
    archidekt.rate_limit_next = 2
    assert [d["id"] for d in fetch("u")] == [1]
    assert len(archidekt.urls) == 3


def test_fetch_gives_up_when_rate_limit_persists(archidekt):
    archidekt.rate_limit_next = 99
    with pytest.raises(requests.HTTPError):
        fetch("u")
    assert len(archidekt.urls) == 1 + len(app_module.UPSTREAM_429_BACKOFF)


def test_fetch_stops_at_page_cap(archidekt, monkeypatch):
    monkeypatch.setattr(app_module, "MAX_PAGES", 2)
    archidekt.decks["u"] = [deck(i) for i in range(1, 10)]
    assert len(fetch("u")) == 4


# --- /pick ----------------------------------------------------------------

def test_pick_returns_a_deck(archidekt, pick):
    archidekt.decks["jarnr"] = [deck(42, "Glarb - jarcon", "UBG", featured="https://img/42")]
    resp = pick(username="jarnr")
    assert resp.status_code == 200
    assert resp.get_json() == {
        "url": "https://archidekt.com/decks/42",
        "title": "Glarb",
        "image": "https://img/42",
        "colors": ["B", "G", "U"],
    }


def test_pick_defaults_to_first_user(archidekt, pick):
    archidekt.decks[app_module.DEFAULT_USER] = [deck(1)]
    assert pick().status_code == 200


def test_pick_missing_name_gets_placeholder(archidekt, pick):
    archidekt.decks["jarnr"] = [deck(1, name=None)]
    assert pick(username="jarnr").get_json()["title"] == "Deck Name Not Found"


def test_subset_filter_only_uses_selected_colors(archidekt, pick):
    archidekt.decks["jarnr"] = [deck(1, colors="G"), deck(2, colors="RG"), deck(3, colors="UB"), deck(4)]
    ids = {pick(username="jarnr", colors="RG", filter_type="subset").get_json()["url"][-1] for _ in range(25)}
    assert ids <= {"1", "2", "4"}


def test_exact_filter_matches_color_identity(archidekt, pick):
    archidekt.decks["jarnr"] = [deck(1, colors="G"), deck(2, colors="RG"), deck(3, colors="RGW")]
    for _ in range(10):
        assert pick(username="jarnr", colors="GR", filter_type="exact").get_json()["url"].endswith("/2")


def test_no_color_match_is_an_error_not_a_random_deck(archidekt, pick):
    archidekt.decks["GameKnights"] = [deck(1, colors="RG")]
    resp = pick(username="GameKnights", colors="WU", filter_type="exact")
    assert resp.status_code == 404
    assert resp.get_json() == {"error": "No decks from The Command Zone use exactly WU. Try different colors."}


def test_no_colors_selected_picks_colorless(archidekt, pick):
    archidekt.decks["jarnr"] = [deck(1, colors="R"), deck(2, colors="")]
    assert pick(username="jarnr", colors="", filter_type="subset").get_json()["url"].endswith("/2")
    archidekt.decks["pertrick"] = [deck(1, colors="R")]
    resp = pick(username="pertrick", colors="")
    assert resp.status_code == 404
    assert "Select at least one color" in resp.get_json()["error"]


def test_user_with_no_commander_decks(archidekt, pick):
    archidekt.decks["jarnr"] = [deck(1, size=60)]
    resp = pick(username="jarnr")
    assert resp.status_code == 404
    assert resp.get_json()["error"] == "No 100-card decks found for jarnr."


@pytest.mark.parametrize("params, error", [
    ({"username": "someone_else"}, "Unknown user."),
    ({"username": "jarnr", "filter_type": "fuzzy"}, "Invalid filter type."),
    ({"username": "jarnr", "colors": "WX"}, "Invalid colors."),
])
def test_pick_rejects_bad_input(pick, params, error):
    resp = pick(**params)
    assert resp.status_code == 400
    assert resp.get_json() == {"error": error}


def test_pick_reports_loading_while_decks_load(archidekt, pick, monkeypatch, gate):
    monkeypatch.setattr(app_module, "PICK_WAIT_SECONDS", 0.05)
    archidekt.decks["GameKnights"] = [deck(1)]
    resp = pick(username="GameKnights")
    assert resp.status_code == 202
    body = resp.get_json()
    assert body["loading"] is True
    assert body["error"].startswith("Loading decks from Archidekt for The Command Zone")

    gate.set()
    monkeypatch.setattr(app_module, "PICK_WAIT_SECONDS", 2)
    assert pick(username="GameKnights").status_code == 200


def test_pick_reports_upstream_failure_as_json(archidekt, pick):
    archidekt.fail_users.add("jarnr")
    resp = pick(username="jarnr")
    assert resp.status_code == 502
    assert "Couldn't load decks" in resp.get_json()["error"]


def test_failed_load_is_retried_on_next_pick(archidekt, pick):
    archidekt.fail_users.add("jarnr")
    archidekt.decks["jarnr"] = [deck(1)]
    assert pick(username="jarnr").status_code == 502
    archidekt.fail_users.clear()
    assert pick(username="jarnr").status_code == 200


def test_decks_are_cached_between_picks(archidekt, pick):
    archidekt.decks["jarnr"] = [deck(1)]
    pick(username="jarnr")
    pick(username="jarnr")
    assert len(archidekt.urls) == 1


def test_unexpected_errors_in_pick_are_json(archidekt, pick, monkeypatch):
    archidekt.decks["jarnr"] = [deck(1)]

    def boom(seq):
        raise RuntimeError("boom")

    monkeypatch.setattr(app_module.random, "choice", boom)
    resp = pick(username="jarnr")
    assert resp.status_code == 500
    assert resp.is_json
    assert resp.get_json() == {"error": "Something went wrong. Please try again."}


# --- rate limiting ----------------------------------------------------------

def test_pick_is_rate_limited_per_client(archidekt, pick):
    archidekt.decks["jarnr"] = [deck(1)]
    codes = [pick(ip="1.1.1.1", username="jarnr").status_code for _ in range(31)]
    assert codes == [200] * 30 + [429]
    assert pick(ip="1.1.1.2", username="jarnr").status_code == 200


def test_spoofed_forwarded_for_cannot_dodge_limit(archidekt, pick):
    archidekt.decks["jarnr"] = [deck(1)]
    codes = [
        pick(ip="1.1.1.1", headers={"X-Forwarded-For": f"9.9.9.{i}, 2.2.2.2"}, username="jarnr").status_code
        for i in range(31)
    ]
    assert codes[-1] == 429
    # A different real client behind the same proxy has its own allowance.
    assert pick(ip="1.1.1.1", headers={"X-Forwarded-For": "3.3.3.3"}, username="jarnr").status_code == 200


def test_rate_limiter_window_and_sweep(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(app_module, "monotonic", lambda: clock[0])
    limiter = app_module.RateLimiter(max_requests=2, window=60)
    assert limiter.allow("a") and limiter.allow("a")
    assert not limiter.allow("a")
    for i in range(50):
        limiter.allow(f"ip{i}")
    clock[0] = 61
    assert limiter.allow("a")
    assert set(limiter._hits) == {"a"}


# --- page, health, add-ons ----------------------------------------------------

def test_index_lists_users_from_config(client):
    html = client.get("/").get_data(as_text=True)
    select = re.search(r'<select id="userSelect">(.*?)</select>', html, re.S).group(1)
    options = re.findall(r'<option value="([^"]+)"( selected)?>([^<]+)</option>', select)
    assert [(value, label) for value, _, label in options] == list(app_module.USERS.items())
    assert [value for value, selected, _ in options if selected] == [app_module.DEFAULT_USER]
    assert f'<strong id="user">{app_module.USERS[app_module.DEFAULT_USER]}</strong>' in html


def test_inline_scripts_are_allowed_by_csp(client):
    resp = client.get("/")
    scripts = re.findall(r"<script>([\s\S]*?)</script>", resp.get_data(as_text=True))
    assert scripts
    csp = resp.headers["Content-Security-Policy"]
    for script in scripts:
        digest = base64.b64encode(hashlib.sha256(script.encode()).digest()).decode()
        assert f"'sha256-{digest}'" in csp


def test_healthz_is_not_rate_limited(client):
    for _ in range(40):
        resp = client.get("/healthz", environ_base={"REMOTE_ADDR": "5.5.5.5"})
        assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}


def test_addon_route_requires_secret(archidekt, monkeypatch):
    monkeypatch.setenv("ADDON_SECRET", "s3cret")
    c = app_module.create_app().test_client()
    assert c.get("/wrong/addon.xpi").status_code == 404
    assert c.get("/s3cret/notes.txt").status_code == 404
    assert c.get("/s3cret/missing.xpi").status_code == 404


# --- logging ----------------------------------------------------------------

def test_prefetch_logs_each_load_and_a_summary(archidekt, caplog):
    archidekt.decks["a"] = [deck(1), deck(2, size=60)]
    archidekt.fail_users.add("b")
    with caplog.at_level("INFO", logger=app_module.logger.name):
        app_module.DeckCache().prefetch(["a", "b"]).join(5)
    messages = [r.getMessage() for r in caplog.records]
    assert messages[0] == "Prefetching decks for 2 users: a, b"
    assert "Loading decks for a" in messages
    assert any(m.startswith("Loaded 1 100-card decks for a (2 listed) in ") for m in messages)
    failure = next(r for r in caplog.records if r.getMessage().startswith("Failed loading decks for b"))
    assert failure.levelname == "WARNING" and failure.exc_info is None
    assert messages[-1].startswith("Prefetch finished in ")
    assert messages[-1].endswith("1 of 2 users failed (b), they will load on first pick")


def test_prefetch_summary_when_all_load(archidekt, caplog):
    archidekt.decks["a"] = [deck(1)]
    with caplog.at_level("INFO", logger=app_module.logger.name):
        app_module.DeckCache().prefetch(["a"]).join(5)
    assert caplog.records[-1].getMessage().endswith("all 1 users loaded")


def test_stale_cache_logs_a_refresh(archidekt, caplog):
    archidekt.decks["a"] = [deck(1)]
    cache = app_module.DeckCache()
    cache.get("a", wait=5)
    cache._entries["a"]["ts"] = 0  # make it stale
    with caplog.at_level("INFO", logger=app_module.logger.name):
        cache.get("a")
        cache._entries["a"]["done"].wait(5)
    assert "Refreshing decks for a" in [r.getMessage() for r in caplog.records]
