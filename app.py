import hmac
import os
import random
import threading
from typing import Callable, List, Dict, Optional

import requests
from flask import Flask, Response, abort, jsonify, render_template, request, send_from_directory
from werkzeug.exceptions import HTTPException
from time import time, sleep, monotonic
from collections import defaultdict, deque

import logging

logger = logging.getLogger(__name__)


ARCHIDEKT_USER_URL = "https://archidekt.com/api/decks/v3/?ownerUsername={username}"
ARCHIDEKT_DECK_URL = "https://archidekt.com/decks/{id}"
ALLOWED_USERS = ["Archidekt_Precons", "jarnr", "pertrick", "Bowden1337", "jden007", "tolariancommunitycollege", "GameKnights"]

# Archidekt rate-limits its API (HTTP 429 after a burst of ~8 requests, then
# roughly one request every few seconds). Large accounts span many 60-deck
# pages, so pages are fetched slowly in the background and cached for a while.
UPSTREAM_MIN_INTERVAL = 3.0       # seconds between any two Archidekt requests
UPSTREAM_429_BACKOFF = [10, 20, 30, 45, 60]  # seconds to wait before each retry
MAX_PAGES = 50                    # safety cap: 3000 decks
DECK_FIELDS = ("id", "name", "size", "colors", "featured")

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
            {k: d.get(k) for k in DECK_FIELDS}
            for d in page_decks
            if isinstance(d, dict) and d.get("size") == 100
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

        try:
            decks = fetch_all_decks(ARCHIDEKT_USER_URL.format(username=username), progress)
            with self._lock:
                entry.update(decks=decks, ts=time(), error=None)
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

    def prefetch(self, usernames: List[str]) -> None:
        """Warm the cache in the background, one user at a time.

        Loading sequentially (rather than all at once through the shared
        pacer) gets the first users ready soonest.
        """
        def run() -> None:
            for username in usernames:
                self.get(username, wait=15 * 60)
            logger.info("Prefetched decks for %d users", len(usernames))

        threading.Thread(target=run, name="deck-prefetch", daemon=True).start()


def build_deck_url(deck: Dict) -> Optional[str]:
    deck_id = deck.get("id")
    if deck_id is None:
        return None
    return ARCHIDEKT_DECK_URL.format(id=deck_id)


def extract_colors_raw(deck: Dict) -> List[str]:
    """Extract raw color letters; optimized for deck['colors'] dict shape.

    Returns a list of unique uppercase letters among W, U, B, R, G.
    """
    colors_dict = deck.get("colors")
    if isinstance(colors_dict, dict):
        ordered_keys = ["W", "U", "B", "R", "G"]
        result = []
        for key in ordered_keys:
            try:
                count = int(colors_dict.get(key, 0))
            except (TypeError, ValueError):
                count = 0
            if count > 0:
                result.append(key)
        if result:
            return result
    return []


def order_colors(colors: List[str]) -> List[str]:
    """Order colors per requested sequences for 1..5 colors.

    If a specific 2/3/4 ordering is provided, use that; otherwise fallback to W,U,B,R,G order filtered by presence.
    """
    base_order = ["W", "U", "B", "R", "G"]
    color_set = set(colors)
    if not color_set:
        return []

    # Predefined orders
    order2 = [
        "WU", "UB", "BR", "RG", "GW", "WB", "UR", "BG", "RW", "GU",
    ]
    order3 = [
        "WUB", "UBR", "BRG", "RGW", "GWU", "WBG", "URW", "BGU", "RWB", "GUR",
    ]
    order4 = [
        "WUBR", "UBRG", "BRGW", "RGWU", "GWUB",
    ]

    def pick_from_orders(target_set: set, sequences: List[str]) -> Optional[List[str]]:
        for seq in sequences:
            if set(seq) == target_set:
                return list(seq)
        return None

    if len(color_set) == 1:
        return [next(iter(color_set))]
    if len(color_set) == 2:
        picked = pick_from_orders(color_set, order2)
        if picked:
            return picked
    if len(color_set) == 3:
        picked = pick_from_orders(color_set, order3)
        if picked:
            return picked
    if len(color_set) == 4:
        picked = pick_from_orders(color_set, order4)
        if picked:
            return picked
    if len(color_set) == 5:
        return list("WUBRG")

    # Fallback: base WUBRG order filtered by presence
    logger.warning(f"Fallback: {color_set}")
    return [c for c in base_order if c in color_set]


def create_app() -> Flask:
    app = Flask(__name__)

    deck_cache = DeckCache()
    deck_cache.prefetch(ALLOWED_USERS)

    def json_error(message: str, status: int, **extra) -> Response:
        resp = jsonify({"error": message, **extra})
        resp.status_code = status
        return resp

    requests_by_ip: Dict[str, deque] = defaultdict(deque)
    RATE_LIMIT_WINDOW = 60  # seconds
    RATE_LIMIT_MAX = 30     # requests per window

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
        return Response(render_template("index.html"), mimetype="text/html")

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
        # Rate limiting per IP
        ip = request.headers.get('X-Forwarded-For', request.remote_addr) or 'unknown'
        now = time()
        q = requests_by_ip[ip]
        while q and (now - q[0]) > RATE_LIMIT_WINDOW:
            q.popleft()
        if len(q) >= RATE_LIMIT_MAX:
            return json_error("Too many requests. Please wait a minute and try again.", 429)
        q.append(now)

        username = request.args.get("username", "Archidekt_Precons").strip()
        if not username in ALLOWED_USERS:
            return json_error("Unknown user.", 400)

        filter_type = request.args.get("filter_type", "subset").lower()
        if filter_type not in {"exact", "subset"}:
            return json_error("Invalid filter type.", 400)

        colors = set(request.args.get("colors", "WUBRG").upper())
        for c in colors:
            if c not in {"W","U","B","R","G"}:
                return json_error("Invalid colors.", 400)

        state = deck_cache.get(username, wait=10)
        all_decks = state["decks"]
        if all_decks is None:
            if state["loading"]:
                seen, total = state["progress"]
                msg = f"Loading decks from Archidekt for {username}"
                if total:
                    msg += f" ({seen} of {total})"
                return json_error(msg + "…", 202, loading=True)
            return json_error("Couldn't load decks from Archidekt right now. Please try again in a minute.", 502)

        if not all_decks:
            return json_error("No 100-card decks found for this user.", 404)

        # filter by allowed colors: remove decks containing any unselected color
        def deck_colors(deck: Dict) -> List[str]:
            return order_colors(extract_colors_raw(deck))

        if filter_type == "exact":
            filtered = [d for d in all_decks if set(deck_colors(d)) == set(colors)]
        else:
            filtered = [d for d in all_decks if set(deck_colors(d)).issubset(colors)]
        decks_pool = filtered if filtered else all_decks

        chosen = random.choice(decks_pool)
        deck_url = build_deck_url(chosen)
        if not deck_url:
            return json_error("Chosen deck is missing an id. Please try again.", 500)

        deck_title = (chosen.get("name") or "").replace(" - jarcon", "").strip()
        if not deck_title:
            deck_title = "Deck Name Not Found"
        
        image_url = chosen.get("featured", None)
        colors_ordered = deck_colors(chosen)

        return jsonify({
            "url": deck_url,
            "title": deck_title,
            "image": image_url,
            "colors": colors_ordered,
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
