import hmac
import os
import random
import threading
from typing import Callable, List, Dict, Optional

import requests
from flask import Flask, Response, abort, jsonify, render_template, request, send_from_directory
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix
from time import time, sleep, monotonic
from collections import defaultdict, deque

import logging

logger = logging.getLogger(__name__)
# Nothing configures logging under gunicorn, so INFO lines would be dropped.
# Give this app's logger gunicorn's format; other libraries stay at WARNING.
if not logging.getLogger().handlers:
    logging.basicConfig(
        format="[%(asctime)s] [%(process)d] [%(levelname)s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S %z",
    )
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO").upper())


ARCHIDEKT_USER_URL = "https://archidekt.com/api/decks/v3/?ownerUsername={username}"
ARCHIDEKT_DECK_URL = "https://archidekt.com/decks/{id}"
# Archidekt username -> label shown in the picker. Order is the dropdown order
# (and prefetch order); the first entry is the default.
USERS: Dict[str, str] = {
    "Archidekt_Precons": "Archidekt_Precons",
    "jarnr": "jarnr",
    "pertrick": "pertrick",
    "Bowden1337": "Bowden1337",
    "jden007": "jden007",
    "tolariancommunitycollege": "Tolarian Community College",
    "GameKnights": "The Command Zone",
}
DEFAULT_USER = next(iter(USERS))

# Archidekt rate-limits its API (HTTP 429 after a burst of ~8 requests, then
# roughly one request every few seconds). Large accounts span many 60-deck
# pages, so pages are fetched slowly in the background and cached for a while.
UPSTREAM_MIN_INTERVAL = 3.0       # seconds between any two Archidekt requests
UPSTREAM_429_BACKOFF = [10, 20, 30, 45, 60]  # seconds to wait before each retry
MAX_PAGES = 50                    # safety cap: 3000 decks
PICK_WAIT_SECONDS = 10            # how long /pick waits on a cold load before replying "loading"

# Every color combination, written in its conventional order (e.g. Mardu is
# RWB, not WBR). Keyed by the set of colors for lookup.
COLOR_ORDERS: Dict[frozenset, List[str]] = {
    frozenset(seq): list(seq)
    for seq in [
        "W", "U", "B", "R", "G",
        "WU", "UB", "BR", "RG", "GW", "WB", "UR", "BG", "RW", "GU",
        "WUB", "UBR", "BRG", "RGW", "GWU", "WBG", "URW", "BGU", "RWB", "GUR",
        "WUBR", "UBRG", "BRGW", "RGWU", "GWUB",
        "WUBRG",
    ]
}


def deck_colors(raw_colors: object) -> List[str]:
    """Ordered color list from Archidekt's {"W": count, ...} colors field."""
    if not isinstance(raw_colors, dict):
        return []
    present = set()
    for c in "WUBRG":
        try:
            if int(raw_colors.get(c) or 0) > 0:
                present.add(c)
        except (TypeError, ValueError):
            pass
    return COLOR_ORDERS.get(frozenset(present), [])

_upstream_lock = threading.Lock()
_upstream_last_request = 0.0


def _paced_get(url: str, headers: Dict[str, str]) -> requests.Response:
    """GET with a process-wide minimum spacing between Archidekt requests."""
    global _upstream_last_request
    with _upstream_lock:
        wait = UPSTREAM_MIN_INTERVAL - (monotonic() - _upstream_last_request)
        if wait > 0:
            sleep(wait)
        try:
            return requests.get(url, headers=headers, timeout=15)
        finally:
            _upstream_last_request = monotonic()


def fetch_all_decks(start_url: str, on_progress: Optional[Callable[[int, int], None]] = None) -> List[Dict]:
    """Fetch all 100-card decks from Archidekt, following pagination.

    Requests are paced and retried with backoff on HTTP 429. on_progress, if
    given, is called with (decks_seen, total_count) after each page.
    """
    decks: List[Dict] = []
    seen = 0
    url: Optional[str] = start_url
    headers = {
        "User-Agent": "preconceive/1.0 (https://github.com/jarnr/preconceive)",
        "Accept": "application/json",
    }

    pages = 0
    while url:
        if pages >= MAX_PAGES:
            logger.warning("Stopping after %d pages; next URL: %s", pages, url)
            break
        # Archidekt hands back http:// next links that just redirect to https.
        if url.startswith("http://"):
            url = "https://" + url[len("http://"):]

        for attempt in range(len(UPSTREAM_429_BACKOFF) + 1):
            resp = _paced_get(url, headers)
            if resp.status_code != 429 or attempt == len(UPSTREAM_429_BACKOFF):
                break
            delay = UPSTREAM_429_BACKOFF[attempt]
            logger.info("Archidekt rate limited %s; retrying in %ss", url, delay)
            sleep(delay)
        resp.raise_for_status()
        data = resp.json()

        page_decks = data.get("results") or []
        seen += len(page_decks)
        decks.extend(
            {
                "id": d.get("id"),
                "name": d.get("name"),
                "featured": d.get("featured"),
                "colors": deck_colors(d.get("colors")),
            }
            for d in page_decks
            if isinstance(d, dict) and d.get("size") == 100 and d.get("id") is not None
        )
        if on_progress:
            on_progress(seen, int(data.get("count") or seen))

        url = data.get("next")
        pages += 1

    return decks


class DeckCache:
    """Per-user deck lists loaded in background threads.

    Fresh lists are served for CACHE_TTL; after that the old list keeps being
    served while a refresh runs, so only the very first load makes anyone wait.
    """

    CACHE_TTL = 6 * 60 * 60

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: Dict[str, Dict] = {}

    def _entry(self, username: str) -> Dict:
        return self._entries.setdefault(username, {
            "decks": None, "ts": 0.0, "loading": False, "error": None,
            "progress": (0, 0), "done": threading.Event(),
        })

    def _load(self, username: str, entry: Dict) -> None:
        def progress(seen: int, total: int) -> None:
            entry["progress"] = (seen, total)

        kind = "Refreshing" if entry["decks"] is not None else "Loading"
        logger.info("%s decks for %s", kind, username)
        started = monotonic()
        try:
            decks = fetch_all_decks(ARCHIDEKT_USER_URL.format(username=username), progress)
            with self._lock:
                entry.update(decks=decks, ts=time(), error=None)
            logger.info("Loaded %d 100-card decks for %s (%d listed) in %.1fs",
                        len(decks), username, entry["progress"][1], monotonic() - started)
        except requests.RequestException as exc:
            # Expected upstream trouble (rate limits, outages): one line is enough.
            logger.warning("Failed loading decks for %s after %.1fs: %s",
                           username, monotonic() - started, exc)
            with self._lock:
                entry["error"] = exc
        except Exception as exc:
            logger.exception("Failed loading decks for %s", username)
            with self._lock:
                entry["error"] = exc
        finally:
            with self._lock:
                entry["loading"] = False
                entry["done"].set()

    def get(self, username: str, wait: float = 0.0) -> Dict:
        """Return a snapshot: decks (or None), loading flag, progress, error."""
        with self._lock:
            entry = self._entry(username)
            stale = time() - entry["ts"] > self.CACHE_TTL
            if (entry["decks"] is None or stale) and not entry["loading"]:
                entry.update(loading=True, error=None, progress=(0, 0), done=threading.Event())
                threading.Thread(target=self._load, args=(username, entry), daemon=True).start()
            done = entry["done"]
        if entry["decks"] is None and wait > 0:
            done.wait(wait)
        with self._lock:
            return {
                "decks": entry["decks"],
                "loading": entry["loading"],
                "progress": entry["progress"],
                "error": entry["error"],
            }

    def prefetch(self, usernames: List[str]) -> threading.Thread:
        """Warm the cache in the background, one user at a time.

        Loading sequentially (rather than all at once through the shared
        pacer) gets the first users ready soonest.
        """
        def run() -> None:
            logger.info("Prefetching decks for %d users: %s", len(usernames), ", ".join(usernames))
            started = monotonic()
            failed = []
            for username in usernames:
                if self.get(username, wait=15 * 60)["decks"] is None:
                    failed.append(username)
            elapsed = monotonic() - started
            if failed:
                logger.warning("Prefetch finished in %.0fs; %d of %d users failed (%s), "
                               "they will load on first pick", elapsed, len(failed),
                               len(usernames), ", ".join(failed))
            else:
                logger.info("Prefetch finished in %.0fs; all %d users loaded", elapsed, len(usernames))

        thread = threading.Thread(target=run, name="deck-prefetch", daemon=True)
        thread.start()
        return thread


class RateLimiter:
    """Sliding-window request limit per client key, safe across threads.

    Keys with no requests left in the window are swept out once per window so
    the table doesn't grow with every IP that has ever visited.
    """

    def __init__(self, max_requests: int, window: float) -> None:
        self.max_requests = max_requests
        self.window = window
        self._lock = threading.Lock()
        self._hits: Dict[str, deque] = defaultdict(deque)
        self._last_sweep = monotonic()

    def allow(self, key: str) -> bool:
        now = monotonic()
        with self._lock:
            if now - self._last_sweep > self.window:
                for k in [k for k, q in self._hits.items() if not q or now - q[-1] > self.window]:
                    del self._hits[k]
                self._last_sweep = now
            q = self._hits[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.max_requests:
                return False
            q.append(now)
            return True


def create_app() -> Flask:
    app = Flask(__name__)
    # Number of reverse proxies in front of the app. Their X-Forwarded-For
    # entries are trusted to find the client IP; anything a client adds is not.
    trusted_proxies = int(os.environ.get("TRUSTED_PROXIES", "1"))
    if trusted_proxies > 0:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=trusted_proxies)

    deck_cache = DeckCache()
    # Set PREFETCH_ON_START=0 to skip warming the cache (tests, local hacking).
    if os.environ.get("PREFETCH_ON_START", "1") != "0":
        deck_cache.prefetch(list(USERS))

    def json_error(message: str, status: int, **extra) -> Response:
        resp = jsonify({"error": message, **extra})
        resp.status_code = status
        return resp

    rate_limiter = RateLimiter(max_requests=30, window=60)

    # Compute inline script hashes from index.html
    def _compute_inline_script_hashes() -> List[str]:
        try:
            here = os.path.dirname(os.path.abspath(__file__))
            template_path = os.path.join(here, "templates", "index.html")
            with open(template_path, "rb") as f:
                content = f.read()
            # naive extraction of inline <script>...</script> blocks
            import re, hashlib, base64
            text = content.decode("utf-8", errors="ignore")
            scripts = re.findall(r"<script>([\s\S]*?)</script>", text, re.IGNORECASE)
            hashes: List[str] = []
            for s in scripts:
                # CSP hash over the exact script bytes
                digest = hashlib.sha256(s.encode("utf-8")).digest()
                b64 = base64.b64encode(digest).decode("ascii")
                hashes.append(f"'sha256-{b64}'")
            return hashes
        except Exception:
            logger.exception("Failed computing inline script hashes")
            return []

    INLINE_SCRIPT_HASHES = _compute_inline_script_hashes()

    ADDON_SECRET = os.environ.get("ADDON_SECRET", "")
    ADDONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "addons")

    @app.get("/")
    def root() -> Response:
        html = render_template("index.html", users=USERS, default_user=DEFAULT_USER)
        return Response(html, mimetype="text/html")

    @app.get("/healthz")
    def healthz() -> Response:
        # Liveness only: answers without touching Archidekt or the rate limiter.
        return jsonify({"status": "ok"})

    @app.get("/<secret>/<path:filename>")
    def addon(secret: str, filename: str) -> Response:
        if not ADDON_SECRET or not hmac.compare_digest(secret, ADDON_SECRET):
            abort(404)
        if not filename.endswith(".xpi"):
            abort(404)
        resp = send_from_directory(ADDONS_DIR, filename, mimetype="application/x-xpinstall", as_attachment=False)
        resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    @app.get("/pick")
    def pick() -> Response:
        if not rate_limiter.allow(request.remote_addr or "unknown"):
            return json_error("Too many requests. Please wait a minute and try again.", 429)

        username = request.args.get("username", DEFAULT_USER).strip()
        if username not in USERS:
            return json_error("Unknown user.", 400)

        filter_type = request.args.get("filter_type", "subset").lower()
        if filter_type not in {"exact", "subset"}:
            return json_error("Invalid filter type.", 400)

        colors = set(request.args.get("colors", "WUBRG").upper())
        for c in colors:
            if c not in {"W","U","B","R","G"}:
                return json_error("Invalid colors.", 400)

        state = deck_cache.get(username, wait=PICK_WAIT_SECONDS)
        all_decks = state["decks"]
        if all_decks is None:
            if state["loading"]:
                seen, total = state["progress"]
                msg = f"Loading decks from Archidekt for {USERS[username]}"
                if total:
                    msg += f" ({seen} of {total})"
                return json_error(msg + "…", 202, loading=True)
            return json_error("Couldn't load decks from Archidekt right now. Please try again in a minute.", 502)

        if not all_decks:
            return json_error(f"No 100-card decks found for {USERS[username]}.", 404)

        # subset: deck uses only selected colors; exact: deck uses exactly them
        if filter_type == "exact":
            pool = [d for d in all_decks if set(d["colors"]) == colors]
        else:
            pool = [d for d in all_decks if set(d["colors"]) <= colors]
        if not pool:
            if not colors:
                msg = f"No colorless decks from {USERS[username]}. Select at least one color."
            else:
                how = "exactly" if filter_type == "exact" else "only"
                picked = "".join(c for c in "WUBRG" if c in colors)
                msg = f"No decks from {USERS[username]} use {how} {picked}. Try different colors."
            return json_error(msg, 404)

        chosen = random.choice(pool)
        title = (chosen["name"] or "").replace(" - jarcon", "").strip() or "Deck Name Not Found"
        return jsonify({
            "url": ARCHIDEKT_DECK_URL.format(id=chosen["id"]),
            "title": title,
            "image": chosen["featured"],
            "colors": chosen["colors"],
        })

    @app.errorhandler(Exception)
    def handle_error(err: Exception):
        # Keep /pick errors as JSON so the page never has to show an HTML error page.
        if request.path != "/pick":
            if isinstance(err, HTTPException):
                return err
            logger.exception("Unhandled error")
            return Response("Internal Server Error", status=500, mimetype="text/plain")
        if isinstance(err, HTTPException):
            return json_error(err.description or err.name, err.code or 500)
        logger.exception("Unhandled error in /pick")
        return json_error("Something went wrong. Please try again.", 500)

    @app.after_request
    def set_security_headers(resp: Response) -> Response:
        # Basic security headers and a restrictive CSP suitable for this app
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "no-referrer")
        # Allow self, images from https and data URIs (for featured images and favicon)
        script_src = ["'self'"] + INLINE_SCRIPT_HASHES
        csp = (
            "default-src 'self'; "
            f"script-src {' '.join(script_src)}; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' https: data:; "
            "connect-src 'self'; "
            "object-src 'none'; "
            "base-uri 'self'; "
            "frame-ancestors 'none'"
        )
        resp.headers.setdefault("Content-Security-Policy", csp)
        return resp

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "5000"))
    app.run(host="0.0.0.0", port=port, debug=False)
