#!/usr/bin/env python3
"""MarketDesk on Render -- a free web service that is really the bot.

Why this shape: Render gives a workspace 750 free instance-hours a month and
**suspends every free service** the moment they run out. The rule that makes the
quota last is therefore: exactly ONE free service, and keep it from spinning
down. A free web service spins down after 15 minutes without inbound traffic,
and a spun-down bot answers nothing, so /health exists to be pinged -- including
by this process itself, every 10 minutes.

This file does three things:
  1. serves HTTP on $PORT with /health -- a Render *web service* must bind a
     port, and it is the only free type that can both hold a long-polling
     process and answer a health check;
  2. runs the real bot (bot.py) in background threads -- the poller, the trade
     monitor, the journal backup, and the self-ping;
  3. never exits, so Render has no reason to restart it.

The free plan has no persistent disk, so the journal is not kept on the
filesystem: bot.py uploads it to a pinned Telegram message and restores from
that pin at startup. Telegram is the durable store here.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bot as desk  # noqa: E402
import push as webpush

STARTED = time.time()
SELF_PING_S = 480   # 8 minutes: two beats fit inside Render's 15-minute idle window
FIRST_PING_S = 60   # ping soon after boot, then settle into the 8-minute beat
PING_RETRY_S = 45   # a failed beat is retried quickly, not after a full interval
PING_TRIES = 3
RESTORE_WAIT_S = 60  # never let a slow Telegram delay the bot for longer than this
# The heavy reads are warmed on a timer (MAP_WARM_S) that is SHORTER than their
# cache life, so a visitor always lands on a warm cache and never pays the 6s
# cold read. The intervals are deliberately not tiny: every warm is ~10 upstream
# calls, and at 12s that is 72 000 requests a day to a free feed -- a rate limit
# waiting to happen. 60s against a 90s TTL is the same guarantee at 1/5 the load.
MAP_CACHE_S = 90     # the live map is a heavy read; the warmer keeps it fresh
CHART_CACHE_S = 60   # the candle chart reads one frame; same reasoning
PRICE_CACHE_S = 2    # the price is one light call; let it feel near-instant
MAP_WARM_S = 60      # must stay BELOW MAP_CACHE_S, or a visitor hits a cold cache
MAP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "map.html")
PUBLIC_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "public.html")
PUBLIC_MANIFEST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "public.webmanifest")
COMPARE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "comparison.html")
APP_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "app.html")
GATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "gate.html")
PANEL_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "panel.html")
PANEL_LOGIN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                "panel_login.html")
PANEL_MANIFEST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "panel.webmanifest")
MANIFEST_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "manifest.webmanifest")
SW_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sw.js")
ICON_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")
# An allow-list, not a path join: a crafted name must never escape the folder.
ICONS = {"icon-192.png", "icon-512.png", "icon-maskable-512.png",
         "apple-touch-icon.png", "panel-192.png", "panel-512.png",
         "panel-maskable-512.png", "panel-180.png"}

# THE GATE. The owner wants his friends to read the desk from a phone, and one
# shared password is what he chose. So the page is no longer public: without a
# valid cookie /map answers 302 to /login, and every JSON route answers 401.
#
# The cookie is HMAC-signed rather than a stored session id: the free plan has
# no disk and no database, so a signature the server can re-check is the only
# state that survives a restart. The key is derived from the password itself --
# change the password and every old cookie dies, which is the behaviour he
# expects from a shared secret.
GATE_PASSWORD = os.environ.get("DESK_GATE_PASSWORD", "").strip()
GATE_SECRET = hashlib.sha256(
    ("marketdesk-gate:" + GATE_PASSWORD).encode()).digest()
GATE_COOKIE = "desk_auth"
GATE_DAYS = 30
GATE_MAX_FAILS = 8       # per client, per window -- a shared password is guessable
GATE_FAIL_WINDOW_S = 900
_GATE_FAILS: dict = {}
_GATE_FAILS_LOCK = threading.Lock()

# THE OWNER'S PANEL KEY -- a SEPARATE credential from the gate password, and
# that separation is the whole point: the gate password is shared with friends,
# so a panel behind it would let any friend flip the owner's switches. The panel
# is his alone, so it gets its own secret, its own cookie and its own throttle.
# Unset means the panel is OFF -- a safe default, never "fall back to the gate".
OWNER_KEY = os.environ.get("DESK_OWNER_KEY", "").strip()
OWNER_SECRET = hashlib.sha256(
    ("marketdesk-owner:" + OWNER_KEY).encode()).digest()
OWNER_COOKIE = "desk_owner"
_OWNER_FAILS: dict = {}

# The live map: /map serves the page, /map.json serves the numbers. The numbers
# come from bot.map_payload() -- the SAME functions the Telegram cards call --
# so the page can never disagree with the bot. Cached for MAP_CACHE_S seconds
# because map_payload() reads six frames plus the news feed; without the cache
# a page open on a phone would hammer the free instance every few seconds.
_MAP_CACHE: dict = {"at": 0.0, "body": b""}
_MAP_LOCK = threading.Lock()
_CHART_CACHE: dict = {"at": 0.0, "body": b""}
_CHART_LOCK = threading.Lock()
_PRICE_CACHE: dict = {"at": 0.0, "body": b""}
_PRICE_LOCK = threading.Lock()
_PUBLIC_CACHE: dict = {"at": 0.0, "body": b""}
_PUBLIC_LOCK = threading.Lock()

# Everything the public page may show. A whitelist, not a blacklist: the map
# payload also carries the desk's own plan, its scenarios, its armed setups and
# the owner's watch points, and none of that belongs on a page a stranger reads.
# Listing what may pass means a field added to map_payload() tomorrow stays
# private until someone decides it is safe.
PUBLIC_MAP_KEYS = ("symbol", "live", "state", "dayDiffPercent", "dayHigh",
                   "dayLow", "spread", "trends", "rsis", "atrs", "emas",
                   "res", "sup")
PUBLIC_REPORT_KEYS = ("bias", "structure", "bullets", "levels", "fib",
                      "sessions", "clock", "tz")
PUBLIC_PRICE_KEYS = ("live", "state", "dayDiffPercent", "spread")
# The candle chart, minus the desk's zones. The tape is public; the levels the
# desk would TRADE are not -- a stranger gets the candles, the day band and the
# RSI, and the buy/sell zones stay behind the gate.
PUBLIC_CHART_KEYS = ("tf", "live", "dayHigh", "dayLow", "bars", "rsi")


def price_json() -> bytes:
    """The light, fast price endpoint. Same shape as map_json but one call."""
    now = time.monotonic()
    with _PRICE_LOCK:
        if _PRICE_CACHE["body"] and now - _PRICE_CACHE["at"] < PRICE_CACHE_S:
            return _PRICE_CACHE["body"]
    try:
        body = json.dumps(desk.price_tick(), ensure_ascii=False).encode()
    except Exception as exc:  # noqa: BLE001 - a failed read must not 500 the page
        print(f"price tick failed: {exc}", flush=True)
        return json.dumps({"error": "read failed"}).encode()
    with _PRICE_LOCK:
        _PRICE_CACHE["at"], _PRICE_CACHE["body"] = now, body
    return body


def panel_json() -> bytes:
    """The owner's control panel, as the web page reads it.

    Built from `desk.panel_items()` -- the SAME list and the SAME Arabic labels
    the Telegram card uses -- so the two surfaces can never disagree about
    which switch is on or what it is called. No cache: a switch the owner just
    flipped must be the one he sees on the next read.
    """
    try:
        items = desk.panel_items()
    except Exception as exc:  # noqa: BLE001 - a dead read must not 500 the panel
        print(f"panel items failed: {exc}", flush=True)
        items = []
    try:
        open_n = len(desk.open_trades())
    except Exception:  # noqa: BLE001
        open_n = -1
    return json.dumps({"items": items,
                       "max_trades_day": desk.MAX_TRADES_DAY,
                       "rest_minutes": desk.REST_MINUTES,
                       "open_trades": open_n},
                      ensure_ascii=False).encode()


def trades_json() -> bytes:
    """The book for the panel: open trades, recent closes, equity, stats.

    Built by `desk.trade_log()`, the one function that turns the journal into
    data, so the page cannot quote a figure the chat would contradict. A dead
    read returns an empty book with an error flag rather than a 500: the owner
    must still be able to reach the switches when the quote feed is down.
    """
    try:
        return json.dumps(desk.trade_log(), ensure_ascii=False).encode()
    except Exception as exc:  # noqa: BLE001 - a dead read must not 500 the panel
        print(f"trade log failed: {exc}", flush=True)
        return json.dumps({"error": "read failed", "open": [], "closed": [],
                           "equity": None}, ensure_ascii=False).encode()


def map_json(force: bool = False) -> bytes:
    now = time.monotonic()
    with _MAP_LOCK:
        if (not force and _MAP_CACHE["body"]
                and now - _MAP_CACHE["at"] < MAP_CACHE_S):
            return _MAP_CACHE["body"]
    # Build OUTSIDE the lock: a slow read must not block a second caller, and
    # two readers racing simply produce the same payload.
    try:
        body = json.dumps(desk.map_payload(), ensure_ascii=False).encode()
    except Exception as exc:  # noqa: BLE001 - a failed read must not 500 the page
        print(f"map payload failed: {exc}", flush=True)
        return json.dumps({"error": "read failed"}).encode()
    with _MAP_LOCK:
        _MAP_CACHE["at"], _MAP_CACHE["body"] = time.monotonic(), body
    return body


def public_json(force: bool = False) -> bytes:
    """The SAME read as map_json, cut down to what a stranger may see.

    One source, two views: the numbers are taken from the cached map payload,
    never re-read, so the public page and the owner's page can never quote
    different prices. Only PUBLIC_MAP_KEYS / PUBLIC_REPORT_KEYS survive, which
    is what keeps the owner's plan, scenarios and watch points private.
    """
    now = time.monotonic()
    with _PUBLIC_LOCK:
        if (not force and _PUBLIC_CACHE["body"]
                and now - _PUBLIC_CACHE["at"] < MAP_CACHE_S):
            return _PUBLIC_CACHE["body"]
    try:
        full = json.loads(map_json(force=force).decode())
        if "error" in full:
            return json.dumps({"error": "read failed"}).encode()
        out = {k: full[k] for k in PUBLIC_MAP_KEYS if k in full}
        rep = full.get("report") or {}
        out["report"] = {k: rep[k] for k in PUBLIC_REPORT_KEYS if k in rep}
        body = json.dumps(out, ensure_ascii=False).encode()
    except Exception as exc:  # noqa: BLE001 - a failed read must not 500 the page
        print(f"public payload failed: {exc}", flush=True)
        return json.dumps({"error": "read failed"}).encode()
    with _PUBLIC_LOCK:
        _PUBLIC_CACHE["at"], _PUBLIC_CACHE["body"] = time.monotonic(), body
    return body


def public_price_json() -> bytes:
    """The public tick: four fields, cut from the same cached price.

    A separate route rather than reusing `/price`, so the owner's route keeps
    its gate and a field added to price_tick() tomorrow cannot ride out to a
    stranger by accident.
    """
    try:
        raw = json.loads(price_json().decode())
        if "error" in raw:
            return json.dumps({"error": "read failed"}).encode()
        out = {k: raw[k] for k in PUBLIC_PRICE_KEYS if k in raw}
        return json.dumps(out, ensure_ascii=False).encode()
    except Exception as exc:  # noqa: BLE001
        print(f"public price failed: {exc}", flush=True)
        return json.dumps({"error": "read failed"}).encode()


def public_chart_json(force: bool = False) -> bytes:
    """The candles, cut from the same cached chart the owner's page draws."""
    try:
        raw = json.loads(chart_json(force=force).decode())
        if "error" in raw:
            return json.dumps({"error": "read failed"}).encode()
        out = {k: raw[k] for k in PUBLIC_CHART_KEYS if k in raw}
        return json.dumps(out, ensure_ascii=False).encode()
    except Exception as exc:  # noqa: BLE001
        print(f"public chart failed: {exc}", flush=True)
        return json.dumps({"error": "read failed"}).encode()


def _notify_payload() -> dict:
    """What the phone is told, built from the event the desk just recorded.

    The worker fetches this when a push wakes it, so it must say WHAT happened.
    It used to guess -- it read the newest OPEN trade -- and that guess was
    wrong in the one case that matters: a trade that just CLOSED is no longer
    open, so the phone announced the next open trade as if it were news, or said
    "no open trade" at the exact moment the owner's trade ended.

    Falls back to the book when nothing was recorded (a push that arrives after
    a restart, or one sent before this process saw an event).
    """
    ev = desk.last_event()
    if ev.get("title"):
        return {"title": ev["title"], "body": ev.get("body") or "",
                "url": ev.get("url") or "/app?tab=trades",
                "kind": ev.get("kind") or ""}
    try:
        op = desk.open_trades()
    except Exception as exc:  # noqa: BLE001 - a dead read must not 500 the worker
        print(f"notify read failed: {exc}", flush=True)
        return {"title": "AYZR", "body": "في تحديث عالتطبيق.", "n": 0}
    if not op:
        return {"title": "AYZR", "body": "ولا صفقة مفتوحة هلّق.", "n": 0}
    t = op[-1]
    side = "شراء 🟢" if t["direction"] == "long" else "بيع 🔴"
    entry = t["entry"]
    stop = t["stop"]
    target = t["target"]
    parts = [f"{side} · دخل {entry:.2f}"]
    if stop is not None:
        parts.append(f"وقف {float(stop):.2f}")
    if target is not None:
        parts.append(f"هدف {float(target):.2f}")
    return {"title": f"صفقة مفتوحة #{t['id']}", "body": " · ".join(parts),
            "n": len(op), "url": "/app?tab=trades"}


def chart_json(force: bool = False) -> bytes:
    """The candle chart data: 15m bars, RSI line, and the bot's own zones.

    Same caching shape as map_json -- the chart is a heavier read than the
    price, and a page left open must not re-read the frame every few seconds.
    """
    now = time.monotonic()
    with _CHART_LOCK:
        if (not force and _CHART_CACHE["body"]
                and now - _CHART_CACHE["at"] < CHART_CACHE_S):
            return _CHART_CACHE["body"]
    try:
        body = json.dumps(desk.chart_payload(), ensure_ascii=False).encode()
    except Exception as exc:  # noqa: BLE001 - a failed read must not 500 the page
        print(f"chart payload failed: {exc}", flush=True)
        return json.dumps({"error": "read failed"}).encode()
    with _CHART_LOCK:
        _CHART_CACHE["at"], _CHART_CACHE["body"] = time.monotonic(), body
    return body


def _gate_token() -> str:
    """A cookie value the server can verify without storing anything.

    The payload is the expiry, the tag is its HMAC. No session table, so a
    restart on a diskless host cannot log everyone out.
    """
    exp = str(int(time.time()) + GATE_DAYS * 86400)
    tag = hmac.new(GATE_SECRET, exp.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{exp}.{tag}"


def _gate_ok(value: str | None) -> bool:
    """True only for a cookie this server signed and that has not expired."""
    if not value or "." not in value:
        return False
    exp, _, tag = value.partition(".")
    if not exp.isdigit() or int(exp) < time.time():
        return False
    want = hmac.new(GATE_SECRET, exp.encode(), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(tag, want)


def _owner_token() -> str:
    """The panel cookie: same signed-expiry shape, a DIFFERENT key."""
    exp = str(int(time.time()) + GATE_DAYS * 86400)
    tag = hmac.new(OWNER_SECRET, exp.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{exp}.{tag}"


def _owner_ok(value: str | None) -> bool:
    """True only for a panel cookie signed with the OWNER key.

    A gate cookie must NOT satisfy this: the gate password is shared, so
    accepting it here would hand every friend the owner's switches.
    """
    if not OWNER_KEY or not value or "." not in value:
        return False
    exp, _, tag = value.partition(".")
    if not exp.isdigit() or int(exp) < time.time():
        return False
    want = hmac.new(OWNER_SECRET, exp.encode(), hashlib.sha256).hexdigest()[:32]
    return hmac.compare_digest(tag, want)


def _owner_throttled(ip: str) -> bool:
    now = time.time()
    with _GATE_FAILS_LOCK:
        hits = [t for t in _OWNER_FAILS.get(ip, []) if now - t < GATE_FAIL_WINDOW_S]
        _OWNER_FAILS[ip] = hits
        return len(hits) >= GATE_MAX_FAILS


def _owner_fail(ip: str) -> None:
    with _GATE_FAILS_LOCK:
        _OWNER_FAILS.setdefault(ip, []).append(time.time())
        if len(_OWNER_FAILS) > 256:
            now = time.time()
            for k in [k for k, v in _OWNER_FAILS.items()
                      if not v or now - v[-1] > GATE_FAIL_WINDOW_S]:
                _OWNER_FAILS.pop(k, None)



def _gate_throttled(ip: str) -> bool:
    """A shared password is worth brute-forcing; cap failures per client."""
    now = time.time()
    with _GATE_FAILS_LOCK:
        hits = [t for t in _GATE_FAILS.get(ip, []) if now - t < GATE_FAIL_WINDOW_S]
        _GATE_FAILS[ip] = hits
        return len(hits) >= GATE_MAX_FAILS


def _gate_fail(ip: str) -> None:
    now = time.time()
    with _GATE_FAILS_LOCK:
        _GATE_FAILS.setdefault(ip, []).append(now)
        # Keep the dict from growing without bound on a public host.
        if len(_GATE_FAILS) > 512:
            for k in [k for k, v in _GATE_FAILS.items()
                      if not v or now - v[-1] > GATE_FAIL_WINDOW_S]:
                _GATE_FAILS.pop(k, None)


class Health(BaseHTTPRequestHandler):
    def _send(self, code: int, body: dict) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_raw(self, code: int, ctype: str, raw: bytes,
                  extra: dict | None = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(raw)

    def _cookie(self) -> str | None:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            name, _, val = part.strip().partition("=")
            if name == GATE_COOKIE:
                return val
        return None

    def _owner_cookie(self) -> str | None:
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            name, _, val = part.strip().partition("=")
            if name == OWNER_COOKIE:
                return val
        return None

    def _panel_route(self, path: str) -> None:
        """The owner's control panel: its own page, data and manifest.

        Auth is the OWNER key, never the shared gate password. An unset
        `DESK_OWNER_KEY` closes the panel entirely -- an absent secret must
        never mean "open to whoever knows the friends' password".
        """
        if path == "/panel.webmanifest":
            try:
                with open(PANEL_MANIFEST_PATH, "rb") as fh:
                    self._send_raw(200, "application/manifest+json; charset=utf-8",
                                   fh.read())
            except Exception as exc:  # noqa: BLE001
                self._send(404, {"error": f"manifest missing: {exc}"})
            return
        if path == "/panel-login":
            try:
                with open(PANEL_LOGIN_PATH, "rb") as fh:
                    self._send_raw(200, "text/html; charset=utf-8", fh.read())
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": f"panel login missing: {exc}"})
            return
        if not OWNER_KEY:
            self._send(503, {"error": "لوحة التحكم مطفّية — ما في مفتاح مضبوط"})
            return
        if not _owner_ok(self._owner_cookie()):
            accept = self.headers.get("Accept") or ""
            if "text/html" in accept and "application/json" not in accept:
                self._send_raw(302, "text/html; charset=utf-8", b"",
                               {"Location": "/panel-login"})
                return
            self._send(401, {"error": "login required"})
            return
        if path == "/panel.json":
            self._send_raw(200, "application/json; charset=utf-8", panel_json())
            return
        if path == "/panel/trades":
            self._send_raw(200, "application/json; charset=utf-8", trades_json())
            return
        if path == "/panel/ads":
            # The owner's view of his own ads: paused ones included, plus the
            # image filename so the panel can show the photo it stored. This is
            # a different payload from the public `/ads.json` on purpose -- the
            # page needs to see what he switched OFF.
            self._send_raw(200, "application/json; charset=utf-8",
                           json.dumps({"ads": desk.load_ads()},
                                      ensure_ascii=False).encode())
            return
        try:
            with open(PANEL_PATH, "rb") as fh:
                self._send_raw(200, "text/html; charset=utf-8", fh.read())
        except Exception as exc:  # noqa: BLE001
            self._send(500, {"error": f"panel page missing: {exc}"})

    def _post_panel(self) -> None:
        """Flip one switch, or the whole filter set, and return the new panel.

        The change itself goes through `desk.apply_panel_action`, the same
        function the Telegram card calls -- so a tap on the page and a tap in
        the chat are literally the same operation, not two that must agree.
        """
        if not OWNER_KEY:
            self._send(503, {"error": "لوحة التحكم مطفّية — ما في مفتاح مضبوط"})
            return
        if not _owner_ok(self._owner_cookie()):
            self._send(401, {"error": "login required"})
            return
        body = self._json_body()
        if body is None:
            self._send(400, {"error": "طلب غير صالح"})
            return
        key = str(body.get("key") or "")
        if not key:
            self._send(400, {"error": "طلب صالح بس بلا مفتاح"})
            return
        try:
            desk.apply_panel_action(key)
        except Exception as exc:  # noqa: BLE001 - a bad key must not 500 the panel
            print(f"panel action failed ({key}): {exc}", flush=True)
            self._send(400, {"error": "ما زبط التغيير"})
            return
        self._send_raw(200, "application/json; charset=utf-8", panel_json())

    def _post_trade(self) -> None:
        """Record a trade from the panel, and return the whole book back.

        This is the ONE write on the panel that moves money, so it is checked
        harder than a switch flip: the owner cookie (signed, expiring) plus a
        JSON content type. A cross-site form can send a simple POST, but it
        cannot set `Content-Type: application/json` without a preflight this
        server never answers, so a hostile page cannot open a trade the owner
        would later read as a real loss.

        The validation and the insert both live in `desk.open_trade`, the same
        door the chat uses -- the page cannot accept a trade the chat refuses.
        """
        if not self._owner_write_allowed():
            return
        body = self._json_body()
        if body is None:
            self._send(400, {"error": "طلب غير صالح"})
            return
        try:
            ok, msg = desk.open_trade(body)
        except Exception as exc:  # noqa: BLE001 - a bad body must not 500 the panel
            print(f"panel trade failed: {exc}", flush=True)
            self._send(400, {"error": "ما زبطت الصفقة"})
            return
        if not ok:
            self._send(400, {"error": msg, "ok": False})
            return
        self._send_raw(200, "application/json; charset=utf-8",
                       json.dumps({"ok": True, "message": msg,
                                   "book": json.loads(trades_json())},
                                  ensure_ascii=False).encode())

    def _owner_write_allowed(self) -> bool:
        """The three checks every panel WRITE shares. Sends its own refusal.

        Kept in one place so a new write route cannot be born with two of the
        three: the key is configured, the cookie is the owner's, and the body
        is JSON. A route that skips any of them either lets a stranger in, lets
        a friend in, or lets another site write to the book.
        """
        if not OWNER_KEY:
            self._send(503, {"error": "لوحة التحكم مطفّية — ما في مفتاح مضبوط"})
            return False
        if not _owner_ok(self._owner_cookie()):
            self._send(401, {"error": "login required"})
            return False
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" not in ctype:
            self._send(415, {"error": "لازم JSON"})
            return False
        return True

    # ---- the ads ----
    def _post_ad_add(self) -> None:
        """Place an ad, with an optional photo, from the panel.

        A photo upload is the one place the panel accepts BYTES rather than a
        small JSON body, so it is bounded three ways: the owner cookie and the
        JSON content type (same as every write), a hard body cap, and a magic
        byte check in `desk.add_ad` -- a `.jpg` that is really a script is
        refused before it can ever be served back to a browser.
        """
        if not self._owner_write_allowed():
            return
        body = self._json_body(cap=desk.ADS_MAX_IMG * 2 + 65536)
        if body is None:
            self._send(400, {"error": "طلب غير صالح — يمكن الصورة كبيرة."})
            return
        raw = None
        img = body.get("image")
        if isinstance(img, str) and img:
            # A data URL from the file input: "data:image/jpeg;base64,....".
            # The declared type is IGNORED -- `add_ad` sniffs the real bytes.
            _, _, b64 = img.partition(",")
            try:
                raw = base64.b64decode(b64 or "", validate=True)
            except (ValueError, TypeError):
                self._send(400, {"error": "الصورة مش مقروءة."})
                return
            if not raw:
                raw = None
        try:
            ok, msg = desk.add_ad(str(body.get("text") or ""),
                                  str(body.get("url") or ""), raw)
        except Exception as exc:  # noqa: BLE001 - a bad body must not 500
            print(f"panel ad add failed: {exc}", flush=True)
            self._send(400, {"error": "ما زبط الإعلان"})
            return
        self._send(200 if ok else 400,
                   {"ok": ok, "message": msg, "error": msg,
                    "ads": desk.load_ads()})

    def _post_ad_update(self) -> None:
        """Pause, resume or delete an ad."""
        if not self._owner_write_allowed():
            return
        body = self._json_body()
        if body is None:
            self._send(400, {"error": "طلب غير صالح"})
            return
        ad_id = str(body.get("id") or "")
        action = str(body.get("action") or "")
        if action == "delete":
            ok, msg = desk.delete_ad(ad_id)
        elif action in ("on", "off"):
            ok, msg = desk.set_ad_active(ad_id, action == "on")
        else:
            ok, msg = False, "إجراء غير معروف."
        self._send(200 if ok else 400,
                   {"ok": ok, "message": msg, "error": msg,
                    "ads": desk.load_ads()})

    def _post_amend(self) -> None:
        """Move a stop or a target on an open trade.

        Same three checks as recording one, and the same reason: it is a write
        that decides how much money a position can lose. The rules live in
        `desk.amend_trade`, which is the door the chat uses too.
        """
        if not self._owner_write_allowed():
            return
        body = self._json_body()
        if body is None:
            self._send(400, {"error": "طلب غير صالح"})
            return
        try:
            ok, msg = desk.amend_trade(body)
        except Exception as exc:  # noqa: BLE001
            print(f"panel amend failed: {exc}", flush=True)
            self._send(400, {"error": "ما زبط التعديل"})
            return
        if not ok:
            self._send(400, {"error": msg, "ok": False})
            return
        self._send_raw(200, "application/json; charset=utf-8",
                       json.dumps({"ok": True, "message": msg,
                                   "book": json.loads(trades_json())},
                                  ensure_ascii=False).encode())

    def _post_close(self) -> None:
        """Close an open trade at the live price.

        `desk.close_trade` settles it AND announces it to everyone who follows
        the trades, which is what makes a close from the page reach the phones
        the same way the chat button does.
        """
        if not self._owner_write_allowed():
            return
        body = self._json_body()
        if body is None:
            self._send(400, {"error": "طلب غير صالح"})
            return
        try:
            tid = int(str(body.get("id") or "").strip())
        except (TypeError, ValueError):
            self._send(400, {"error": "ما في رقم صفقة مفهوم."})
            return
        price = body.get("price")
        try:
            price = float(str(price)) if price not in (None, "") else None
        except (TypeError, ValueError):
            self._send(400, {"error": "السعر مش مفهوم."})
            return
        # The state is checked BEFORE the close, not inferred from its reply:
        # `close_trade` answers with a readable sentence when it refuses, and a
        # 200 carrying "already closed" would tell the page a tap succeeded
        # when nothing moved.
        row = next((t for t in desk.all_trades() if t["id"] == tid), None)
        if row is None:
            self._send(400, {"error": f"ما في صفقة رقم #{tid}.", "ok": False})
            return
        if row["status"] != "open":
            self._send(400, {"error": f"الصفقة #{tid} مسكّرة أصلاً.",
                             "ok": False})
            return
        try:
            out = desk.close_trade(tid, price)
        except Exception as exc:  # noqa: BLE001
            print(f"panel close failed: {exc}", flush=True)
            self._send(400, {"error": "ما زبط الإغلاق"})
            return
        # `close_trade` answers with a card when it closed and with a sentence
        # when it refused (a dead feed is the case that matters: it will not
        # settle at a guessed price). Re-read the row rather than parse the
        # sentence -- the state is the fact, the wording is presentation.
        after = next((t for t in desk.all_trades() if t["id"] == tid), None)
        if after is None or after["status"] != "closed":
            self._send(400, {"error": out, "ok": False})
            return
        self._send_raw(200, "application/json; charset=utf-8",
                       json.dumps({"ok": True, "message": out,
                                   "book": json.loads(trades_json())},
                                  ensure_ascii=False).encode())

    def _client(self) -> str:
        # Render terminates TLS and forwards the real address here.
        fwd = self.headers.get("X-Forwarded-For") or ""
        return (fwd.split(",")[0].strip() or self.client_address[0])

    def _deny(self) -> None:
        """Send the caller away: a browser to the login page, an API to 401."""
        accept = self.headers.get("Accept") or ""
        wants_page = "text/html" in accept and "application/json" not in accept
        if wants_page:
            self._send_raw(302, "text/html; charset=utf-8", b"",
                           {"Location": "/login"})
            return
        self._send(401, {"error": "login required"})

    def _allowed(self, path: str) -> bool:
        """Everything is private except the login page, the login call, health
        and the app's own assets.

        `/health` stays open on purpose: Render polls it to decide whether the
        deploy is alive, and the owner uses it to prove from outside that a
        deploy landed. It exposes counts and flags, never a level or a price.

        The manifest, the worker and the icons are open too, and that is safe:
        they are identical for a stranger and a member -- a name, three colours
        and four PNGs. `/map` itself is NOT open: it is the page with the money
        on it, and it still needs the cookie.
        """
        if not GATE_PASSWORD:
            return True   # no password set: behave exactly as before
        if path in ("/login", "/health", "/manifest.webmanifest", "/sw.js",
                    "/vapid", "/p.webmanifest"):
            return True
        # The public page and its three data routes. They are open because
        # that is the point -- a stranger with the link reads the market -- and
        # they are SAFE to open because each one is cut down to a whitelist: no
        # plan, no scenarios, no watch points, no zones, no journal. `/price`
        # is NOT here on purpose; the public page ticks from `/p/price`, so the
        # owner's own routes keep answering 401 exactly as before.
        if path in ("/p", "/p.json", "/p/price", "/p/chart.json"):
            return True
        return path.startswith("/icons/")

    def _json_body(self, cap: int = 8192) -> dict | None:
        """Read a small JSON body, or None when it is malformed/oversized."""
        try:
            length = min(int(self.headers.get("Content-Length") or 0), cap)
            raw = self.rfile.read(length) if length else b"{}"
            body = json.loads(raw or b"{}")
        except Exception:  # noqa: BLE001 - a bad body is a 400, not a crash
            return None
        return body if isinstance(body, dict) else None

    def _post_ask(self) -> None:
        body = self._json_body()
        if body is None:
            self._send(400, {"error": "طلب غير صالح"})
            return
        q = str(body.get("q") or "")
        # The advisor is grounded in the SAME cached payload the page shows, so
        # an answer can never quote a price the page is not displaying. A cache
        # miss builds one read; the ask path is not the hot path.
        try:
            payload = json.loads(map_json().decode())
        except Exception:  # noqa: BLE001 - a dead read must not 500 the tab
            payload = {}
        res = desk.advisor_ask(q, payload)
        if res.get("ok"):
            self._send(200, {"answer": res["answer"]})
        else:
            self._send(429 if "مشغول" in str(res.get("error")) else 400,
                       {"error": res.get("error") or "ما قدرت أجاوب"})

    def _post_reserve(self) -> None:
        body = self._json_body()
        if body is None:
            self._send(400, {"error": "طلب غير صالح"})
            return
        res = desk.reserve_seat(
            str(body.get("kind") or ""),
            str(body.get("name") or ""),
            str(body.get("phone") or ""),
            str(body.get("email") or ""))
        if res.get("ok"):
            self._send(200, {"ok": True, "left": res.get("left")})
        else:
            self._send(400, {"error": res.get("error") or "ما انحفظ الحجز"})

    def _post_subscribe(self) -> None:
        body = self._json_body()
        if body is None:
            self._send(400, {"error": "طلب غير صالح"})
            return
        sub = body.get("subscription") if isinstance(body.get("subscription"), dict) else body
        sub = dict(sub or {})
        sub["ua"] = str(self.headers.get("User-Agent") or "")
        n = webpush.add_sub(sub)
        self._send(200, {"ok": True, "devices": n})

    def _post_panel_or_login(self, path: str) -> None:
        """`/panel-login` mints the owner cookie; `/panel.json` flips a switch."""
        if path == "/panel.json":
            self._post_panel()
            return
        if path == "/panel/trade":
            self._post_trade()
            return
        if path == "/panel/trade/amend":
            self._post_amend()
            return
        if path == "/panel/trade/close":
            self._post_close()
            return
        if path == "/panel/ad/add":
            self._post_ad_add()
            return
        if path == "/panel/ad/update":
            self._post_ad_update()
            return
        if not OWNER_KEY:
            self._send(503, {"error": "لوحة التحكم مطفّية — ما في مفتاح مضبوط"})
            return
        ip = self._client()
        if _owner_throttled(ip):
            self._send(429, {"error": "محاولات كتير — استنى شوي"})
            return
        body = self._json_body()
        if body is None:
            self._send(400, {"error": "طلب غير صالح"})
            return
        given = str(body.get("key") or "")
        if not hmac.compare_digest(given, OWNER_KEY):
            _owner_fail(ip)
            self._send(401, {"error": "المفتاح غلط"})
            return
        with _GATE_FAILS_LOCK:
            _OWNER_FAILS.pop(ip, None)
        proto = (self.headers.get("X-Forwarded-Proto") or "http").lower()
        secure = "; Secure" if proto == "https" else ""
        cookie = (f"{OWNER_COOKIE}={_owner_token()}; Path=/; "
                  f"Max-Age={GATE_DAYS * 86400}; HttpOnly; SameSite=Lax{secure}")
        self._send_raw(200, "application/json; charset=utf-8",
                       json.dumps({"ok": True}).encode(),
                       {"Set-Cookie": cookie})

    def do_POST(self) -> None:  # noqa: N802 - http.server API
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path in ("/panel.json", "/panel-login", "/panel/trade",
                    "/panel/trade/amend", "/panel/trade/close",
                    "/panel/ad/add", "/panel/ad/update"):
            self._post_panel_or_login(path)
            return
        if path in ("/ask", "/reserve", "/subscribe"):
            # Both are behind the SAME gate as the pages that call them: a
            # stranger with the URL must not be able to spend the advisor budget
            # or write rows into the waiting list. The gate cookie is the whole
            # authorisation model this desk has, so it is checked here too.
            if not self._allowed(path) and not _gate_ok(self._cookie()):
                self._send(401, {"error": "login required"})
                return
            if path == "/ask":
                self._post_ask()
            elif path == "/subscribe":
                self._post_subscribe()
            else:
                self._post_reserve()
            return
        if path != "/gate":
            self._send(404, {"error": "not found"})
            return
        if not GATE_PASSWORD:
            self._send(500, {"error": "no password configured"})
            return
        ip = self._client()
        if _gate_throttled(ip):
            self._send(429, {"error": "محاولات كتير — استنى شوي"})
            return
        try:
            length = min(int(self.headers.get("Content-Length") or 0), 4096)
            body = json.loads(self.rfile.read(length) or b"{}")
            given = str(body.get("password") or "")
        except Exception:  # noqa: BLE001 - a malformed body is a failed login
            self._send(400, {"error": "طلب غير صالح"})
            return
        if not hmac.compare_digest(given, GATE_PASSWORD):
            _gate_fail(ip)
            self._send(401, {"error": "كلمة السر غلط"})
            return
        with _GATE_FAILS_LOCK:
            _GATE_FAILS.pop(ip, None)
        # `Secure` only over TLS: on Render the proxy says so in
        # X-Forwarded-Proto, and a plain-http test of the same build must not
        # silently drop the cookie a browser would then never send back.
        proto = (self.headers.get("X-Forwarded-Proto") or "http").lower()
        secure = "; Secure" if proto == "https" else ""
        cookie = (f"{GATE_COOKIE}={_gate_token()}; Path=/; "
                  f"Max-Age={GATE_DAYS * 86400}; HttpOnly; SameSite=Lax{secure}")
        self._send_raw(200, "application/json; charset=utf-8",
                       json.dumps({"ok": True}).encode(),
                       {"Set-Cookie": cookie})

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path == "/login":
            try:
                with open(GATE_PATH, "rb") as fh:
                    self._send_raw(200, "text/html; charset=utf-8", fh.read())
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": f"login page missing: {exc}"})
            return
        # THE OWNER'S PANEL, checked BEFORE the gate and never through it: the
        # gate password is shared with friends, so a panel behind it would hand
        # them the switches. These routes answer only to the owner cookie.
        if path in ("/panel", "/panel.json", "/panel.webmanifest",
                    "/panel-login", "/panel/trades", "/panel/ads"):
            self._panel_route(path)
            return
        if path.startswith("/ad-image/"):
            # The photo for one ad, by id. Two different cookies can legitimately
            # ask for it: a reader on the app holds the GATE cookie, while the
            # owner writing ads holds the OWNER cookie and must see his own
            # photo in the panel. Accepting either is not a widening -- both are
            # already past a password -- but accepting only the gate would leave
            # the panel showing broken images, which is how this was found.
            if not (_gate_ok(self._cookie()) or _owner_ok(self._owner_cookie())):
                self._send(401, {"error": "login required"})
                return
            got = desk.ad_image(path[len("/ad-image/"):])
            if not got:
                self._send(404, {"error": "ما في صورة"})
                return
            raw, mime = got
            # `nosniff` is the point: the bytes are served from the app's own
            # origin, so a browser must be told to trust the declared type and
            # never guess. Without it an upload could be run as markup.
            self._send_raw(200, mime, raw,
                           {"X-Content-Type-Options": "nosniff"})
            return
        if not self._allowed(path) and not _gate_ok(self._cookie()):
            self._deny()
            return
        if path == "/p":
            # The public, bilingual, read-only page: price, timeframes, levels,
            # bias, and the written read. No plan, no scenarios, no watch
            # points, no reservation form -- a stranger reads the market and
            # nothing else. It reads /p.json, which is cut from the same cached
            # payload /map.json serves.
            try:
                with open(PUBLIC_PATH, "rb") as fh:
                    self._send_raw(200, "text/html; charset=utf-8", fh.read())
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": f"public page missing: {exc}"})
            return
        if path == "/p.json":
            self._send_raw(200, "application/json; charset=utf-8", public_json())
            return
        if path == "/p/price":
            self._send_raw(200, "application/json; charset=utf-8",
                           public_price_json())
            return
        if path == "/p/chart.json":
            self._send_raw(200, "application/json; charset=utf-8",
                           public_chart_json())
            return
        if path == "/p.webmanifest":
            # The public page needs its OWN manifest: the desk's manifest points
            # at /app, so installing from the public page would drop a stranger
            # on a login wall. Same icons, different start_url.
            try:
                with open(PUBLIC_MANIFEST_PATH, "rb") as fh:
                    self._send_raw(200, "application/manifest+json; charset=utf-8",
                                   fh.read())
            except Exception as exc:  # noqa: BLE001
                self._send(404, {"error": f"manifest missing: {exc}"})
            return
        if path == "/vapid":
            # The public half of the VAPID key. A public key is safe to hand a
            # stranger -- it can only be used to VERIFY, and it must be
            # reachable before login or the browser cannot subscribe. With no
            # password there is no key (it is derived from the password), so
            # say so instead of handing out an empty string the browser would
            # then fail on with a useless "subscribe failed".
            key = webpush.public_key(webpush.derive_key(GATE_PASSWORD))
            if not key:
                self._send(503, {"error": "notifications unavailable"})
                return
            self._send(200, {"key": key})
            return
        if path == "/notify.json":
            # What the worker fetches when a push wakes it. This is the only
            # place the alert TEXT is built, so a notification can never say
            # something the app itself would not show.
            self._send_raw(200, "application/json; charset=utf-8",
                           json.dumps(_notify_payload(),
                                      ensure_ascii=False).encode())
            return
        if path == "/map.json":
            self._send_raw(200, "application/json; charset=utf-8", map_json())
            return
        if path == "/ads.json":
            # Every signed-in reader sees the ads: they are shown on the app the
            # audience uses, not on the owner's panel. The gate cookie is what
            # keeps them off the open web, exactly like the market itself.
            self._send_raw(200, "application/json; charset=utf-8",
                           json.dumps({"ads": desk.ads_public()},
                                      ensure_ascii=False).encode())
            return
        if path == "/book.json":
            # The trades the audience was told about, for the app they read it
            # on. Behind the same gate as the rest of the app, and cut down to
            # the trade itself: the balance stays on the owner's panel.
            self._send_raw(200, "application/json; charset=utf-8",
                           json.dumps(desk.book_public(),
                                      ensure_ascii=False).encode())
            return
        if path == "/app":
            # The tabbed app shell. It reads the SAME /map.json the map page
            # reads, so the home boxes and the map cannot disagree.
            try:
                with open(APP_PATH, "rb") as fh:
                    self._send_raw(200, "text/html; charset=utf-8", fh.read())
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": f"app page missing: {exc}"})
            return
        if path == "/seats":
            self._send(200, desk.seat_counts())
            return
        if path == "/verify":
            # The verify box: the SAME gates plan_check applies, re-run now.
            # The side comes from the query string because the page verifies
            # the setup it is currently showing.
            qs = self.path.partition("?")[2]
            params = {}
            for pair in qs.split("&"):
                k, _, v = pair.partition("=")
                if k:
                    params[k] = urllib.parse.unquote_plus(v)
            side = (params.get("side") or "long").lower()
            if side not in ("long", "short"):
                side = "long"
            entry = params.get("entry")
            try:
                at = float(entry) if entry else None
            except ValueError:
                at = None
            try:
                self._send(200, desk.verify_setup(side, at))
            except Exception as exc:  # noqa: BLE001 - never leak the internals
                print(f"verify failed: {type(exc).__name__}", flush=True)
                self._send(500, {"error": "ما قدرت أتحقق هلّق"})
            return
        if path == "/chart.json":
            self._send_raw(200, "application/json; charset=utf-8", chart_json())
            return
        if path == "/price":
            self._send_raw(200, "application/json; charset=utf-8", price_json())
            return
        if path == "/map":
            try:
                with open(MAP_PATH, "rb") as fh:
                    self._send_raw(200, "text/html; charset=utf-8", fh.read())
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": f"map page missing: {exc}"})
            return
        if path == "/manifest.webmanifest":
            try:
                with open(MANIFEST_PATH, "rb") as fh:
                    self._send_raw(200, "application/manifest+json; charset=utf-8",
                                   fh.read())
            except Exception as exc:  # noqa: BLE001
                self._send(404, {"error": f"manifest missing: {exc}"})
            return
        if path == "/sw.js":
            # The worker must be same-origin and must not be cached by the
            # browser, or a fix to it would never reach an installed app.
            try:
                with open(SW_PATH, "rb") as fh:
                    self._send_raw(200, "text/javascript; charset=utf-8",
                                   fh.read(), {"Service-Worker-Allowed": "/"})
            except Exception as exc:  # noqa: BLE001
                self._send(404, {"error": f"sw missing: {exc}"})
            return
        if path.startswith("/icons/"):
            name = path[len("/icons/"):]
            if name in ICONS:
                try:
                    with open(os.path.join(ICON_DIR, name), "rb") as fh:
                        self._send_raw(200, "image/png", fh.read(),
                                       {"Cache-Control": "public, max-age=86400"})
                except Exception as exc:  # noqa: BLE001
                    self._send(404, {"error": f"icon missing: {exc}"})
                return
            self._send(404, {"error": "no such icon"})
            return
        if path in ("/compare", "/comparison"):
            # The three-way comparison page: bot vs map vs the analyst's read.
            # It reads the SAME /map.json, so it cannot go stale or disagree.
            try:
                with open(COMPARE_PATH, "rb") as fh:
                    self._send_raw(200, "text/html; charset=utf-8", fh.read())
            except Exception as exc:  # noqa: BLE001
                self._send(500, {"error": f"comparison page missing: {exc}"})
            return
        if path == "/":
            # The tabbed app is the front door now. The map is still one tap
            # away (its own tab), and /map still answers on its own, so an old
            # bookmark or the installed icon keeps working.
            self._send_raw(302, "text/html; charset=utf-8", b"",
                           {"Location": "/app"})
            return
        if path == "/health":
            # Liveness is the whole point of this endpoint, so it must answer
            # even while the database is busy: a health check that can block is
            # a health check that can fail the deploy.
            try:
                trades = len(desk.open_trades())
            except Exception:  # noqa: BLE001
                trades = -1
            self._send(200, {"status": "ok",
                             "uptime_s": int(time.time() - STARTED),
                             "open_trades": trades,
                             # Render injects the running commit; the level
                             # count is a second fingerprint (the owner's two
                             # levels made it 11, it was 9 before).
                             "commit": (os.environ.get("RENDER_GIT_COMMIT")
                                        or "unknown")[:7],
                             # The master alert switch, live: `/health` is the
                             # only way to prove from outside that a deploy
                             # actually took the owner's silence.
                             "alerts": "off" if desk.alerts_are_off() else "on",
                             # Same reason: the confirmed-only mode is a
                             # deploy-time promise ("open it"), and a 200 alone
                             # cannot prove it landed.
                             "confirm_only": ("on" if desk.CONFIRM_ONLY
                                              else "off"),
                             "levels": len(desk.WATCH_LEVELS),
                             # The armed plans, live. Without this the owner
                             # has no way to prove from outside that a plan he
                             # set actually reached the running bot -- the same
                             # reason `levels` is here.
                             "plans": len(desk.PLANS),
                             "plan_ids": [p["id"] for p in desk.PLANS],
                             # The owner asked for the recurring plan push to
                             # stop. "off" here is the proof a deploy took it,
                             # the same way `confirm_only` proves its promise.
                             "plan_push": ("on" if desk.AYZR_PLAN_PUSH
                                           else "off"),
                             # The rest of the owner's last brief, checkable
                             # from outside: scenarios are the only door into
                             # the book, there is no rest gap, and a trade is
                             # secured and laddered.
                             "plans_only": ("on" if desk.PLANS_ONLY else "off"),
                             "rest_min": desk.REST_MINUTES,
                             "secure": ("on" if desk.SECURE_ON else "off"),
                             # The charts are drawn on demand and sent as
                             # photos, so a 200 here proves nothing about them:
                             # a renderer that only fails inside the upload
                             # fails in front of the owner. This draws all the
                             # pictures ONCE per process and reports the result,
                             # so "the server can draw" is checkable from
                             # outside. Cached: a rebuild costs ~1s.
                             "charts": _charts_probe()})
        else:
            self._send(404, {"error": "not found"})

    def log_message(self, *args) -> None:  # keep Render's log readable
        pass


_CHARTS_PROBE: dict | None = None


def _charts_probe() -> dict:
    """Did the renderer actually draw on THIS host? Cached for the process.

    Returns the picture count and total bytes, or the exception name -- the
    same "trust only ok" rule `--selftest` applies to the token. Nothing is
    sent; this only proves the stdlib renderer runs where the bot runs.
    """
    global _CHARTS_PROBE
    if _CHARTS_PROBE is not None:
        return _CHARTS_PROBE
    try:
        import chart_img
        imgs = chart_img.build(chart_img.gather())
        _CHARTS_PROBE = {"ok": True, "images": len(imgs),
                         "kb": sum(len(i["png"]) for i in imgs) // 1024}
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not crash
        _CHARTS_PROBE = {"ok": False, "error": type(exc).__name__}
    return _CHARTS_PROBE


def warmer_loop(stop: threading.Event) -> None:
    """Keep the map and chart caches warm, so the first visitor is not the one
    who pays for the read.

    A cold map payload is six frame reads plus the news feed: measured at 5.6s
    from Render, against 0.14s on a cache hit. That is the difference between a
    page that opens and a page that looks broken, and every visitor used to hit
    it whenever the 15s cache had lapsed. Warming is not extra work -- it is the
    same read, done once on a timer instead of once per visitor.
    """
    while not stop.is_set():
        try:
            public_json(force=True)
            public_chart_json(force=True)
        except Exception as exc:  # noqa: BLE001 - a warmer must never die loudly
            print(f"warm failed: {exc}", flush=True)
        if stop.wait(MAP_WARM_S):
            return


def self_ping_loop(stop: threading.Event) -> None:
    """Keep this service warm from the inside.

    Render spins a free web service down after 15 minutes with no *inbound*
    traffic. An outbound request to the service's own public URL is inbound by
    the time it arrives, so pinging ourselves keeps it awake -- with no second
    host, no GitHub cron, and no uptime-monitor account.

    It cannot report an outage (a dead service cannot ping itself); it exists
    only so the bot is always there to answer a tap.

    A missed beat is the one thing that can let the service sleep, so a failed
    ping is retried at once rather than after a whole interval: one lost beat
    must not open a gap wider than Render's idle window.
    """
    url = os.environ.get("RENDER_EXTERNAL_URL", "").rstrip("/")
    while not url and not stop.is_set():
        print("self-ping off: RENDER_EXTERNAL_URL is not set", flush=True)
        if stop.wait(3600):
            return
    target = url + "/health"
    print(f"self-ping on: {target} every {SELF_PING_S}s", flush=True)
    delay = FIRST_PING_S
    while not stop.is_set():
        # Wait first: the server has not bound the port yet at startup, and
        # Render's own health check already covers the first minutes.
        if stop.wait(delay):
            break
        for attempt in range(PING_TRIES):
            try:
                with urllib.request.urlopen(target, timeout=30) as r:
                    r.read()
                break
            except Exception as exc:  # noqa: BLE001 - a failed ping must not stop the loop
                print(f"self-ping failed ({attempt + 1}/{PING_TRIES}): {exc}", flush=True)
                if attempt + 1 < PING_TRIES and stop.wait(PING_RETRY_S):
                    return
        delay = SELF_PING_S


def _restore(tg) -> None:
    n = desk.restore_journal(tg)
    print(f"restored {n} trades from the Telegram backup", flush=True)


def main() -> int:
    desk._init_db()
    tok = desk.token()
    if not tok:
        print("no token: set the TG_TOKEN env var", file=sys.stderr)
        return 2
    stop = threading.Event()
    port = int(os.environ.get("PORT", "10000"))

    # Bind and serve FIRST. Render scans for a listening port and then polls
    # /health with a deadline; anything slow before this point (a network call,
    # a stuck restore) reads as "no port bound" and the deploy is restarted.
    # Everything below this line may take as long as it likes.
    server = ThreadingHTTPServer(("0.0.0.0", port), Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"marketdesk up: health on :{port}/health", flush=True)

    tg = desk.Telegram(tok)
    # Restore in its own thread with a bounded wait, so a slow Telegram can
    # delay the journal but never the bot.
    restore = threading.Thread(target=_restore, args=(tg,), daemon=True)
    restore.start()
    restore.join(timeout=RESTORE_WAIT_S)
    if restore.is_alive():
        print("restore is slow; starting the bot anyway", flush=True)

    auto = "off" if desk.desk_is_silenced() else "on"
    # The desk, the backup and the poller all come from bot.py's one start_desk,
    # so this wrapper cannot run a different bot than a VPS would: the only
    # difference is `supervise=True` (this host gives no shell) and the self-ping.
    desk.start_desk(tg, stop, supervise=True)
    threading.Thread(target=desk._supervise,
                     args=("poller", desk.poll_forever, (tg, stop), stop),
                     daemon=True).start()
    threading.Thread(target=desk._supervise,
                     args=("self-ping", self_ping_loop, (stop,), stop),
                     daemon=True).start()
    threading.Thread(target=desk._supervise,
                     args=("warmer", warmer_loop, (stop,), stop),
                     daemon=True).start()
    print(f"marketdesk: polling @Ayzr1324_bot (auto-trade {auto})", flush=True)
    try:
        stop.wait()
    except KeyboardInterrupt:
        stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
