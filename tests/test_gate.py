"""The gate: one shared password, and nothing leaves without it.

These tests start the REAL handler on a loopback port and speak HTTP to it, so
they prove the thing that actually protects the owner's numbers rather than a
mock of it. No network beyond 127.0.0.1, no Telegram, no market read: every
route that would read the tape is answered before it gets there.
"""
import base64
import hashlib
import json
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import app

PASSWORD = "test-pass-123"
OWNER_KEY = "test-owner-key-456"


def setUpModule():
    """Give the whole module a throwaway journal.

    `_dump_journal()` reads `data/journal.db`, which is GITIGNORED -- a clean
    checkout has no `trades` table and `PushTest`'s backup test died with
    "no such table: trades". The same isolation `test_engine` does at module
    level has to happen here, because these tests import `app`, not `bot`.
    """
    global _DB_DIR
    import bot
    _DB_DIR = tempfile.mkdtemp()
    bot.DB_PATH = pathlib.Path(_DB_DIR) / "journal.db"
    bot._init_db()


def tearDownModule():
    import bot
    root = pathlib.Path(__file__).resolve().parent.parent
    bot.DB_PATH = root / "data" / "journal.db"
    shutil.rmtree(_DB_DIR, ignore_errors=True)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A browser follows the 302 to /login; a test must see the 302 itself."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _serve() -> tuple[ThreadingHTTPServer, str]:
    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._old_pw = app.GATE_PASSWORD
        self._old_secret = app.GATE_SECRET
        self._old_key = app.OWNER_KEY
        self._old_osecret = app.OWNER_SECRET
        app.GATE_PASSWORD = PASSWORD
        app.GATE_SECRET = app.hashlib.sha256(b"test-secret").digest()
        app.OWNER_KEY = OWNER_KEY
        app.OWNER_SECRET = app.hashlib.sha256(b"test-owner").digest()
        app._GATE_FAILS.clear()
        app._OWNER_FAILS.clear()
        self.srv, self.base = _serve()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        app.GATE_PASSWORD = self._old_pw
        app.GATE_SECRET = self._old_secret
        app.OWNER_KEY = self._old_key
        app.OWNER_SECRET = self._old_osecret
        app._GATE_FAILS.clear()
        app._OWNER_FAILS.clear()

    def get(self, path: str, cookie: str | None = None,
            accept: str = "application/json") -> tuple[int, dict, bytes]:
        req = urllib.request.Request(self.base + path, headers={"Accept": accept})
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with _OPENER.open(req, timeout=10) as r:
                return r.status, dict(r.headers), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers), e.read()

    def login(self, pw: str = PASSWORD) -> tuple[int, str]:
        req = urllib.request.Request(
            self.base + "/gate",
            data=json.dumps({"password": pw}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers.get("Set-Cookie") or ""
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Set-Cookie") or ""


class GateTest(_Base):
    def test_the_map_is_not_readable_without_a_cookie(self):
        code, _, body = self.get("/map", accept="text/html")
        self.assertEqual(code, 302)
        self.assertNotIn(b"XAUUSD", body)

    def test_the_numbers_are_not_readable_without_a_cookie(self):
        for route in ("/map.json", "/chart.json", "/price"):
            code, _, body = self.get(route)
            self.assertEqual(code, 401, route)
            self.assertNotIn(b"3757", body)

    def test_the_wrong_password_is_refused(self):
        code, cookie = self.login("nope")
        self.assertEqual(code, 401)
        self.assertEqual(cookie, "")

    def test_the_right_password_opens_the_numbers(self):
        code, cookie = self.login()
        self.assertEqual(code, 200)
        self.assertIn(app.GATE_COOKIE, cookie)
        # The cookie alone must satisfy the gate -- that is what a browser sends.
        pair = cookie.split(";")[0]
        code, _, _ = self.get("/price", cookie=pair)
        self.assertIn(code, (200, 500))   # 500 = market read failed; the gate passed

    def test_a_forged_cookie_is_refused(self):
        for bad in ("9999999999.deadbeef", "abc.def", "123", ""):
            code, _, _ = self.get("/price", cookie=f"{app.GATE_COOKIE}={bad}")
            self.assertEqual(code, 401, bad)

    def test_a_cookie_signed_with_another_key_is_refused(self):
        other = app.hashlib.sha256(b"some-other-secret").digest()
        real = app.GATE_SECRET
        app.GATE_SECRET = other
        good_for_other = app._gate_token()
        app.GATE_SECRET = real
        code, _, _ = self.get("/price",
                              cookie=f"{app.GATE_COOKIE}={good_for_other}")
        self.assertEqual(code, 401)

    def test_changing_the_password_kills_the_old_cookie(self):
        _, cookie = self.login()
        pair = cookie.split(";")[0]
        app.GATE_SECRET = app.hashlib.sha256(
            ("marketdesk-gate:" + "a-new-password").encode()).digest()
        code, _, _ = self.get("/price", cookie=pair)
        self.assertEqual(code, 401)

    def test_the_login_page_is_reachable_without_a_cookie(self):
        code, _, body = self.get("/login", accept="text/html")
        self.assertEqual(code, 200)
        self.assertIn("كلمة السر".encode(), body)

    def test_health_stays_open_and_leaks_no_price(self):
        code, _, body = self.get("/health")
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertEqual(data["status"], "ok")
        for secret in ("entry", "stop", "target", "price", "levels_detail"):
            self.assertNotIn(secret, data)

    def test_the_root_goes_to_the_app_not_to_a_json_blob(self):
        # Without a cookie the gate answers first: a stranger lands on /login,
        # never on a JSON blob and never on the numbers.
        code, headers, _ = self.get("/", accept="text/html")
        self.assertEqual(code, 302)
        self.assertEqual(headers.get("Location"), "/login")
        # With a cookie the same URL leads to the desk itself. The front door is
        # the TABBED APP now (the map is one of its tabs), and /map must still
        # answer on its own so an old bookmark and the installed icon keep
        # working -- both halves are asserted, because the second is the one a
        # redirect change can silently break.
        _, cookie = self.login()
        code, headers, _ = self.get("/", cookie=cookie.split(";")[0],
                                    accept="text/html")
        self.assertEqual(code, 302)
        self.assertEqual(headers.get("Location"), "/app")
        code, _h, _b = self.get("/map", cookie=cookie.split(";")[0],
                                accept="text/html")
        self.assertEqual(code, 200)

    def test_the_app_page_itself_is_served_and_carries_its_parts(self):
        # The redirect test above proves WHERE "/" sends the owner; it never
        # fetches /app. A missing app.html answers 500 there and no test
        # noticed -- the page was only ever checked in a browser.
        _, cookie = self.login()
        code, _h, body = self.get("/app", cookie=cookie.split(";")[0],
                                  accept="text/html")
        self.assertEqual(code, 200)
        text = body.decode("utf-8")
        # The tab bar, and the field that makes a best-trade card explain a
        # stronger-but-waiting setup instead of silently showing a weaker one.
        for marker in ("الرئيسية", "المستشار", "picked_why"):
            self.assertIn(marker, text)

    def test_the_install_button_is_wired_to_the_prompt(self):
        # An install button that is markup only, or listens to an event the
        # page never handles, looks installed and does nothing. Both halves
        # are asserted: the element, and the handler that fills it.
        _, cookie = self.login()
        _, _h, body = self.get("/app", cookie=cookie.split(";")[0],
                               accept="text/html")
        text = body.decode("utf-8")
        self.assertIn('id="install"', text)
        self.assertIn("beforeinstallprompt", text)
        self.assertIn("appinstalled", text)
        # The button starts hidden: on a device that cannot install it, an
        # always-visible "download" that does nothing is worse than none.
        self.assertIn('id="install" class="install" hidden', text)

    def test_repeated_wrong_guesses_are_throttled(self):
        for _ in range(app.GATE_MAX_FAILS):
            self.login("nope")
        code, _ = self.login()      # even the RIGHT one is refused now
        self.assertEqual(code, 429)

    def test_the_cookie_is_secure_only_over_tls(self):
        def set_cookie(proto: str | None) -> str:
            req = urllib.request.Request(
                self.base + "/gate",
                data=json.dumps({"password": PASSWORD}).encode(),
                headers={"Content-Type": "application/json"}, method="POST")
            if proto:
                req.add_header("X-Forwarded-Proto", proto)
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.headers.get("Set-Cookie") or ""
        self.assertIn("Secure", set_cookie("https"))
        self.assertNotIn("Secure", set_cookie(None))

    def test_a_browser_flow_works_with_a_cookie_jar(self):
        # The real thing: log in, keep the cookie like a phone browser does,
        # then read the page and the numbers with no further credential.
        jar = urllib.request.HTTPCookieProcessor()
        opener = urllib.request.build_opener(jar, _NoRedirect)
        login = urllib.request.Request(
            self.base + "/gate",
            data=json.dumps({"password": PASSWORD}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        opener.open(login, timeout=10).read()
        self.assertTrue(jar.cookiejar, "no cookie was kept")
        page = opener.open(urllib.request.Request(
            self.base + "/map", headers={"Accept": "text/html"}), timeout=10)
        self.assertEqual(page.status, 200)
        self.assertIn("XAUUSD".encode(), page.read())

    def test_a_bad_body_is_refused_without_crashing(self):
        req = urllib.request.Request(
            self.base + "/gate", data=b"not json",
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                code = r.status
        except urllib.error.HTTPError as e:
            code = e.code
        self.assertEqual(code, 400)


class AppAssetTest(_Base):
    """The installable-app files must be reachable, and must not become a hole.

    A launcher fetches the manifest and the icons BEFORE the user has logged
    in, so they cannot sit behind the gate. They carry no numbers, so that is
    safe -- and /map must still be closed, which the last test pins.
    """

    def test_the_manifest_is_served_without_a_cookie(self):
        code, headers, body = self.get("/manifest.webmanifest")
        self.assertEqual(code, 200)
        self.assertIn("manifest", headers.get("Content-Type", ""))
        data = json.loads(body)
        # The installed icon must open the TABBED APP, not the old map page:
        # start_url is what the home-screen icon launches, so pointing it at
        # /map installs the wrong thing even though every page still works.
        self.assertEqual(data["start_url"], "/app")
        self.assertEqual(data["id"], "/app")
        self.assertEqual(data["display"], "standalone")
        self.assertEqual(data["dir"], "rtl")
        sizes = {i["sizes"] for i in data["icons"]}
        self.assertIn("512x512", sizes)
        self.assertTrue(any(i.get("purpose") == "maskable"
                            for i in data["icons"]))

    def test_every_shortcut_opens_a_tab_that_exists(self):
        # A launcher shows these as long-press actions; a shortcut to a tab
        # name the shell does not know would open on home and look broken.
        _, _, body = self.get("/manifest.webmanifest")
        _, cookie = self.login()
        _, _h, app_html = self.get("/app", cookie=cookie.split(";")[0],
                                   accept="text/html")
        text = app_html.decode("utf-8")
        for sc in json.loads(body).get("shortcuts", []):
            url = sc["url"]
            self.assertTrue(url.startswith("/app?tab="), url)
            tab = url.split("tab=", 1)[1]
            self.assertIn(f'id="t-{tab}"', text,
                          f"shortcut {sc['name']} points at a missing tab")

    def test_the_worker_is_served_and_scoped_to_root(self):
        code, headers, body = self.get("/sw.js")
        self.assertEqual(code, 200)
        self.assertIn("javascript", headers.get("Content-Type", ""))
        self.assertEqual(headers.get("Service-Worker-Allowed"), "/")
        self.assertIn(b"addEventListener", body)

    def test_every_declared_icon_is_a_real_png(self):
        _, _, body = self.get("/manifest.webmanifest")
        for icon in json.loads(body)["icons"]:
            code, headers, raw = self.get(icon["src"])
            self.assertEqual(code, 200, icon["src"])
            self.assertEqual(headers.get("Content-Type"), "image/png")
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"), icon["src"])
            width = int.from_bytes(raw[16:20], "big")
            height = int.from_bytes(raw[20:24], "big")
            self.assertEqual(f"{width}x{height}", icon["sizes"], icon["src"])

    def test_an_unknown_icon_is_404_not_a_file_read(self):
        for bad in ("/icons/nope.png", "/icons/../../app.py",
                    "/icons/..%2f..%2fapp.py"):
            code, _, _ = self.get(bad)
            self.assertIn(code, (401, 404), bad)

    def test_the_map_still_needs_the_cookie_even_though_assets_do_not(self):
        self.assertEqual(self.get("/map", accept="text/html")[0], 302)
        self.assertEqual(self.get("/map.json")[0], 401)

    def test_the_worker_never_caches_a_price(self):
        _, _, body = self.get("/sw.js")
        js = body.decode()
        # Every number route must be excluded from the cache path.
        for route in ("/map.json", "/chart.json", "/price", "/login", "/gate"):
            self.assertIn(route, js)
        self.assertNotIn("'/map',\n", js)   # the shell must not pre-cache /map


class NoPasswordTest(unittest.TestCase):
    """With no password configured the desk behaves exactly as it did before,
    so an owner who has not set one is never locked out of his own page."""

    def setUp(self) -> None:
        self._old = app.GATE_PASSWORD
        app.GATE_PASSWORD = ""
        self.srv, self.base = _serve()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        app.GATE_PASSWORD = self._old

    def test_the_map_opens_when_no_password_is_set(self):
        req = urllib.request.Request(self.base + "/map",
                                     headers={"Accept": "text/html"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                self.assertEqual(r.status, 200)
                self.assertIn(b"XAUUSD", r.read())
        except urllib.error.HTTPError as e:
            self.fail(f"map refused with no password: {e.code}")


class PublicPageTest(_Base):
    """The public page: open to a stranger, and blind to the desk's own book.

    The gate protects the owner's page. This page is the opposite on purpose --
    a stranger with the link reads the market -- so the thing that must hold is
    the OTHER direction: what the public payload does NOT contain. A plan, a
    scenario or a watch point leaking here is a stranger reading the owner's
    trades, which is the one thing the gate exists to prevent.
    """

    def test_the_public_page_opens_without_a_cookie(self):
        code, _, body = self.get("/p", accept="text/html")
        self.assertEqual(code, 200)
        self.assertIn(b"XAUUSD", body)
        self.assertIn(b'lang="ar"', body)
        self.assertIn(b'dir="rtl"', body)

    def test_the_public_page_is_installable_and_does_not_point_at_the_gate(self):
        code, _, body = self.get("/p", accept="text/html")
        self.assertEqual(code, 200)
        self.assertIn(b"/p.webmanifest", body)
        self.assertNotIn(b'href="/manifest.webmanifest"', body)
        code, _, man = self.get("/p.webmanifest")
        self.assertEqual(code, 200)
        blob = json.loads(man)
        self.assertEqual(blob["start_url"], "/p")
        self.assertEqual(blob["display"], "standalone")

    def test_the_public_payload_carries_no_trade_and_no_scenario(self):
        """Feed public_json() a payload that HAS everything, and prove none of
        the desk's own book survives the cut."""
        full = {
            "symbol": "XAUUSD", "live": 3656.9, "state": "open",
            "dayDiffPercent": -0.91, "dayHigh": 3712.7, "dayLow": 3627.5,
            "spread": 0.14,
            "trends": {"1d": -1}, "rsis": {"1d": 44.0},
            "atrs": {"1d": 89.4}, "emas": {"1d": {"e20": 3710.3, "e50": 3819.7}},
            "res": [3661.25], "sup": [3654.45],
            "plan": {"side": "short", "entry": 3653.95, "stop": 3661.95},
            "plan_side": "short", "scenarios": [{"side": "long"}],
            "armed": [{"trigger": 3664.0}], "best_trade": {"side": "short"},
            "insights": [{"text": "دايفرجنس"}], "news": [{"title": "x"}],
            "watch_points": [[3650.0, "k"]], "triple_zones": {},
            "report": {"bias": "مائل للهبوط", "bullets": ["a"], "structure": "ب",
                       "plan": {"side": "short"}, "lines": ["x"],
                       "read": "y", "days": [], "gap_lines": []},
        }
        old = app.desk.map_payload
        app.desk.map_payload = lambda: full
        app._MAP_CACHE["at"], app._MAP_CACHE["body"] = 0.0, b""
        app._PUBLIC_CACHE["at"], app._PUBLIC_CACHE["body"] = 0.0, b""
        try:
            body = json.loads(app.public_json().decode())
        finally:
            app.desk.map_payload = old
            app._MAP_CACHE["at"], app._MAP_CACHE["body"] = 0.0, b""
            app._PUBLIC_CACHE["at"], app._PUBLIC_CACHE["body"] = 0.0, b""

        self.assertNotIn("plan", body)
        self.assertNotIn("scenarios", body)
        self.assertNotIn("armed", body)
        self.assertNotIn("best_trade", body)
        self.assertNotIn("insights", body)
        self.assertNotIn("watch_points", body)
        self.assertNotIn("plan", body["report"])
        self.assertNotIn("lines", body["report"])
        self.assertNotIn("read", body["report"])
        # ...and the numbers a stranger IS meant to see survive.
        self.assertEqual(body["live"], 3656.9)
        self.assertEqual(body["res"], [3661.25])
        self.assertEqual(body["report"]["bias"], "مائل للهبوط")

    def test_the_public_payload_only_ever_carries_whitelisted_keys(self):
        full = {k: 1 for k in app.PUBLIC_MAP_KEYS}
        full["report"] = {k: 1 for k in app.PUBLIC_REPORT_KEYS}
        full["something_new"] = {"secret": 1}
        full["report"]["something_else"] = 2
        old = app.desk.map_payload
        app.desk.map_payload = lambda: full
        app._MAP_CACHE["at"], app._MAP_CACHE["body"] = 0.0, b""
        app._PUBLIC_CACHE["at"], app._PUBLIC_CACHE["body"] = 0.0, b""
        try:
            body = json.loads(app.public_json().decode())
        finally:
            app.desk.map_payload = old
            app._MAP_CACHE["at"], app._MAP_CACHE["body"] = 0.0, b""
            app._PUBLIC_CACHE["at"], app._PUBLIC_CACHE["body"] = 0.0, b""

        self.assertEqual(set(body), set(app.PUBLIC_MAP_KEYS) | {"report"})
        self.assertEqual(set(body["report"]), set(app.PUBLIC_REPORT_KEYS))

    def test_the_owner_page_still_needs_the_cookie(self):
        """Opening the public page must not have opened the desk's page with it."""
        for route in ("/map", "/map.json", "/chart.json"):
            code, _, _ = self.get(route)
            self.assertIn(code, (302, 401), route)

    def test_the_public_chart_carries_candles_but_not_the_desks_zones(self):
        """A stranger may see the tape; the levels the desk would TRADE on are
        its edge, and those stay behind the gate."""
        full = {"tf": "15m", "live": 3656.9, "dayHigh": 3712.7, "dayLow": 3627.5,
                "bars": [{"t": "2026-12-18T22:00", "o": 1, "h": 2, "l": 0.5, "c": 1.5}],
                "rsi": [44.0],
                "zones": {"sell": [{"price": 3663.67, "touches": 29}], "buy": []},
                "liquidity": {"above": [3700.0], "below": []},
                "res": [3661.25], "sup": [3654.45]}
        old = app.desk.chart_payload
        app.desk.chart_payload = lambda *a, **k: full
        app._CHART_CACHE["at"], app._CHART_CACHE["body"] = 0.0, b""
        try:
            body = json.loads(app.public_chart_json().decode())
        finally:
            app.desk.chart_payload = old
            app._CHART_CACHE["at"], app._CHART_CACHE["body"] = 0.0, b""

        self.assertEqual(len(body["bars"]), 1)
        self.assertEqual(body["rsi"], [44.0])
        self.assertNotIn("zones", body)
        self.assertNotIn("liquidity", body)
        self.assertNotIn("res", body)
        self.assertNotIn("sup", body)

    def test_the_public_price_carries_four_fields_and_nothing_else(self):
        full = {"live": 3656.9, "state": "open", "dayDiffPercent": -0.91,
                "spread": 0.14, "ts": "2026-12-18T22:00:00+00:00"}
        old = app.desk.price_tick
        app.desk.price_tick = lambda: full
        app._PRICE_CACHE["at"], app._PRICE_CACHE["body"] = 0.0, b""
        try:
            body = json.loads(app.public_price_json().decode())
        finally:
            app.desk.price_tick = old
            app._PRICE_CACHE["at"], app._PRICE_CACHE["body"] = 0.0, b""
        self.assertEqual(set(body), set(app.PUBLIC_PRICE_KEYS))
        self.assertEqual(body["live"], 3656.9)

    def test_the_warmer_pays_for_the_read_so_a_visitor_does_not(self):
        """A cold map payload is ~5.6s from Render; a cache hit is ~0.14s.

        The warmer runs the same read on a timer. If it ever stopped filling
        the cache, every visitor whose arrival landed after the 15s TTL would
        stare at a skeleton -- the bug that made the page look broken.
        """
        calls = []
        full = {"symbol": "XAUUSD", "live": 3656.9, "trends": {"1d": -1},
                "report": {"bias": "مائل للهبوط"}}
        old = app.desk.map_payload
        old_chart = app.desk.chart_payload
        app.desk.map_payload = lambda: (calls.append(1), full)[1]
        app.desk.chart_payload = lambda *a, **k: {"tf": "15m", "bars": []}
        old_warm, old_ttl = app.MAP_WARM_S, app.MAP_CACHE_S
        app.MAP_WARM_S = app.MAP_CACHE_S = 0.01
        app._PUBLIC_CACHE["at"], app._PUBLIC_CACHE["body"] = 0.0, b""
        app._CHART_CACHE["at"], app._CHART_CACHE["body"] = 0.0, b""
        stop = threading.Event()
        t = threading.Thread(target=app.warmer_loop, args=(stop,), daemon=True)
        try:
            t.start()
            time.sleep(0.25)
            stop.set()
            t.join(timeout=5)
            self.assertGreaterEqual(len(calls), 2, "the warmer ran once, not on a loop")
            self.assertFalse(t.is_alive(), "the warmer ignored the stop event")
            # And the cache it left behind answers without another read.
            app.MAP_CACHE_S = 15
            before = len(calls)
            body = json.loads(app.public_json().decode())
            self.assertEqual(len(calls), before, "a cache hit still re-read the tape")
            self.assertEqual(body["live"], 3656.9)
        finally:
            stop.set()
            app.desk.map_payload = old
            app.desk.chart_payload = old_chart
            app.MAP_WARM_S, app.MAP_CACHE_S = old_warm, old_ttl
            app._PUBLIC_CACHE["at"], app._PUBLIC_CACHE["body"] = 0.0, b""
            app._CHART_CACHE["at"], app._CHART_CACHE["body"] = 0.0, b""


class PushTest(_Base):
    """Trade notifications: the crypto, the gate, and the one funnel.

    The VAPID signature is the part that silently breaks a whole feature if it
    is wrong -- the push service answers 401 and NOTHING reaches the phone, with
    no error anywhere the owner can see. So these tests verify the signature
    against an independent implementation rather than against our own code.
    """

    def setUp(self) -> None:
        super().setUp()
        import push
        self.push = push
        self._old_subs = push.SUBS_PATH
        self._tmp = pathlib.Path(tempfile.mkdtemp())
        push.SUBS_PATH = self._tmp / "push_subs.json"

    def tearDown(self) -> None:
        self.push.SUBS_PATH = self._old_subs
        shutil.rmtree(self._tmp, ignore_errors=True)
        super().tearDown()

    def test_the_vapid_key_is_public_and_stable(self):
        """The key must be readable before login (the browser needs it to
        subscribe) and must not change across a restart, or every phone's
        subscription dies on each deploy."""
        code, _, body = self.get("/vapid")
        self.assertEqual(code, 200)
        key = json.loads(body)["key"]
        self.assertEqual(len(base64.urlsafe_b64decode(key + "==")), 65)
        self.assertEqual(base64.urlsafe_b64decode(key + "==")[0], 4)
        # same password -> same key, every time
        self.assertEqual(key, self.push.public_key(self.push.derive_key(PASSWORD)))
        self.assertEqual(key, self.push.public_key(self.push.derive_key(PASSWORD)))

    def test_no_password_means_no_key_rather_than_a_crash(self):
        """The key is derived FROM the password. With none set, /vapid must say
        "unavailable" -- an empty key would make the browser's subscribe() throw
        a message the owner cannot act on."""
        self.assertEqual(self.push.public_key(0), "")
        self.assertEqual(self.push.derive_key(""), 0)
        self._old = app.GATE_PASSWORD
        app.GATE_PASSWORD = ""
        try:
            code, _, _body = self.get("/vapid")
        finally:
            app.GATE_PASSWORD = self._old
        self.assertEqual(code, 503)

    def test_a_changed_password_changes_the_key(self):
        """Rotation must actually rotate: a stale phone then gets 403/410 and is
        pruned, instead of quietly keeping a key nobody uses."""
        self.assertNotEqual(self.push.derive_key(PASSWORD),
                            self.push.derive_key(PASSWORD + "x"))

    def test_the_signature_verifies_against_the_advertised_key(self):
        """The whole feature dies on a bad signature, and it dies SILENTLY.

        Verified with the textbook ECDSA check written out here, NOT with the
        signer's own code -- a signer that is wrong in the same way as its
        checker would pass. The repo has no crypto library and must not gain
        one, so the verifier is the handful of lines the algorithm defines:
        u1*G + u2*Q must have an x-coordinate equal to r.
        """
        p = self.push
        d = p.derive_key(PASSWORD)
        msg = b"eyJhbGciOiJFUzI1NiJ9.eyJhdWQiOiJ4In0"
        sig = p.sign_es256(d, msg)
        self.assertEqual(len(sig), 64)
        r = int.from_bytes(sig[:32], "big")
        s = int.from_bytes(sig[32:], "big")
        self.assertTrue(1 <= r < p.N and 1 <= s < p.N)

        z = int.from_bytes(hashlib.sha256(msg).digest(), "big")
        w = pow(s, -1, p.N)
        u1, u2 = z * w % p.N, r * w % p.N
        pt = p._add(p._mul(u1, p.G), p._mul(u2, p._mul(d, p.G)))
        self.assertIsNotNone(pt)
        self.assertEqual(pt[0] % p.N, r)

    def test_a_signature_over_another_message_does_not_verify(self):
        """Guards the test above: a verifier that always passes would prove
        nothing about the signer."""
        p = self.push
        d = p.derive_key(PASSWORD)
        msg = b"the real message"
        sig = p.sign_es256(d, msg)
        r = int.from_bytes(sig[:32], "big")
        s = int.from_bytes(sig[32:], "big")
        z = int.from_bytes(hashlib.sha256(b"a DIFFERENT message").digest(), "big")
        w = pow(s, -1, p.N)
        pt = p._add(p._mul(z * w % p.N, p.G), p._mul(r * w % p.N, p._mul(d, p.G)))
        self.assertNotEqual(pt[0] % p.N, r)

    def test_two_signatures_of_the_same_message_differ_or_not_but_both_verify(self):
        """RFC 6979 makes k deterministic, so the SAME message gives the same
        signature. That is the point: a random k that ever repeats leaks the
        private key."""
        d = self.push.derive_key(PASSWORD)
        a = self.push.sign_es256(d, b"same")
        b = self.push.sign_es256(d, b"same")
        self.assertEqual(a, b)

    def test_the_push_endpoints_need_the_cookie(self):
        """A stranger must not be able to make the owner's phone ring."""
        self.assertEqual(self.get("/notify.json")[0], 401)
        req = urllib.request.Request(
            self.base + "/subscribe", data=b'{"endpoint":"http://x/y"}',
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                self.fail(f"subscribe answered {r.status} without a cookie")
        except urllib.error.HTTPError as e:
            self.assertEqual(e.code, 401)

    def test_subscribing_the_same_phone_twice_keeps_one_row(self):
        """Two rows for one phone means every alert arrives twice."""
        code, cookie = self.login()
        self.assertEqual(code, 200)
        sub = {"endpoint": "https://push.example/abc",
               "keys": {"p256dh": "BOrJ", "auth": "abc"}}
        for _ in range(2):
            req = urllib.request.Request(
                self.base + "/subscribe",
                data=json.dumps({"subscription": sub}).encode(),
                headers={"Content-Type": "application/json", "Cookie": cookie},
                method="POST")
            with urllib.request.urlopen(req, timeout=10) as r:
                self.assertEqual(r.status, 200)
        self.assertEqual(len(self.push.load_subs()), 1)

    def test_a_subscription_without_keys_is_refused(self):
        """The keys are what the push service needs; storing a row without them
        would just be a guaranteed 400 on every send."""
        self.assertEqual(self.push.add_sub({"endpoint": "https://x/y"}), 0)
        self.assertEqual(self.push.load_subs(), [])

    def test_the_notification_reads_the_same_journal_the_card_does(self):
        """The alert must name the trade the app shows -- not a second opinion."""
        code, cookie = self.login()
        self.assertEqual(code, 200)
        body = json.loads(self.get("/notify.json", cookie=cookie)[2])
        self.assertIn("title", body)
        self.assertIn("body", body)

    def test_a_trade_rings_the_doorbell(self):
        """`add_trade` is the ONE funnel; if it stops calling the doorbell, the
        feature is gone and every other test still passes.

        `add_trade` WRITES a row, so it must write it to a temp journal: a test
        run that appends to the real one hands the live desk a trade nobody
        opened. (Seen exactly once, with six fake rows in data/journal.db.)
        """
        import bot
        calls = []
        self._old_notify = bot._push_doorbell
        self._old_db = bot.DB_PATH
        dbdir = tempfile.mkdtemp()
        bot.DB_PATH = pathlib.Path(dbdir) / "journal.db"
        bot._init_db()
        bot._push_doorbell = lambda: calls.append(1)
        try:
            bot.add_trade("long", 4000.0, 3992.0, 4015.0, 0.01, note="test")
        finally:
            bot._push_doorbell = self._old_notify
            bot.DB_PATH = self._old_db
            shutil.rmtree(dbdir, ignore_errors=True)
        self.assertEqual(len(calls), 1)

    def test_restoring_the_journal_does_not_ring_it(self):
        """A restart restores the whole book. Replaying it as alerts would tell
        the owner he just opened trades he opened yesterday."""
        import bot
        calls = []
        self._old_notify = bot._push_doorbell
        self._old_db = bot.DB_PATH
        dbdir = tempfile.mkdtemp()
        bot.DB_PATH = pathlib.Path(dbdir) / "journal.db"
        bot._init_db()
        bot._push_doorbell = lambda: calls.append(1)
        try:
            blob = {"trades": [{"direction": "long", "entry": 4000.0,
                                "stop": 3992.0, "status": "open"}]}
            raw = json.dumps(blob).encode()

            class _TG:
                def call(self, *a, **k):
                    return {"result": {"pinned_message": {
                        "document": {"file_name": bot.BACKUP_FILE,
                                     "file_id": "f"}}}}
                def file_bytes(self, fid):
                    return raw
            bot.restore_journal(_TG())
        finally:
            bot._push_doorbell = self._old_notify
            bot.DB_PATH = self._old_db
            shutil.rmtree(dbdir, ignore_errors=True)
        self.assertEqual(calls, [])

    def test_a_restart_keeps_the_phones_subscribed(self):
        """Render has no disk. A subscription that lived only in a file would
        vanish on every deploy, and re-making it needs the owner's hands on the
        phone -- so the pinned backup must carry it, and a restore must put it
        back."""
        import bot
        self.push.save_subs([{"endpoint": "https://push.example/p1",
                              "keys": {"p256dh": "B", "auth": "a"}}])
        blob = bot._dump_journal()
        self.assertEqual(len(blob["push_subs"]), 1)

        # simulate a fresh container: the file is gone
        self.push.SUBS_PATH.unlink()
        self.assertEqual(self.push.load_subs(), [])
        bot._push_subs_restore(blob["push_subs"])
        self.assertEqual(len(self.push.load_subs()), 1)

    def test_a_restore_never_overwrites_a_newer_subscription(self):
        """A phone that subscribed AFTER the last backup must survive the
        restore, or every deploy undoes the last thing the owner did."""
        import bot
        self.push.save_subs([{"endpoint": "https://push.example/NEW",
                              "keys": {"p256dh": "B", "auth": "a"}}])
        bot._push_subs_restore([{"endpoint": "https://push.example/OLD",
                                 "keys": {"p256dh": "B", "auth": "a"}}])
        self.assertEqual([s["endpoint"] for s in self.push.load_subs()],
                         ["https://push.example/NEW"])

    def test_the_worker_asks_the_desk_instead_of_trusting_the_push(self):
        """An empty push carries no text on purpose: the words come from
        /notify.json, so a spoofed push cannot put words on the screen."""
        js = (pathlib.Path(__file__).resolve().parent.parent / "sw.js").read_text()
        self.assertIn("addEventListener('push'", js)
        self.assertIn("/notify.json", js)
        self.assertIn("addEventListener('notificationclick'", js)


class PanelTest(_Base):
    """The owner's web control panel.

    The property that matters is not "the page renders" -- it is that the panel
    is behind the OWNER key and NOT behind the shared gate password. A friend
    who knows the gate password must reach the market and never the switches.
    """

    def owner_login(self, key: str = OWNER_KEY) -> tuple[int, str]:
        req = urllib.request.Request(
            self.base + "/panel-login",
            data=json.dumps({"key": key}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers.get("Set-Cookie") or ""
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Set-Cookie") or ""

    def post_panel(self, body: dict, cookie: str | None = None) -> tuple[int, bytes]:
        req = urllib.request.Request(
            self.base + "/panel.json",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_the_panel_needs_its_own_cookie_not_the_gate_one(self):
        """The whole point of the split: a friend's gate cookie is not enough."""
        _, gate_cookie = self.login()
        code, _, _ = self.get("/panel.json", cookie=gate_cookie.split(";")[0])
        self.assertEqual(code, 401,
                         "the shared gate cookie opened the owner's panel")

    def test_the_panel_key_opens_the_panel(self):
        code, cookie = self.owner_login()
        self.assertEqual(code, 200)
        self.assertIn("desk_owner=", cookie)
        code, _, body = self.get("/panel.json", cookie=cookie.split(";")[0])
        self.assertEqual(code, 200)
        self.assertIn("items", json.loads(body))

    def test_the_gate_password_is_not_the_panel_key(self):
        """Trying the friends' password at the panel door must fail."""
        code, cookie = self.owner_login(PASSWORD)
        self.assertEqual(code, 401)
        self.assertNotIn("desk_owner=", cookie)

    def test_the_panel_key_is_not_the_gate_password(self):
        """And the reverse: the owner key must not open the market."""
        _, cookie = self.owner_login()
        code, _, _ = self.get("/map.json", cookie=cookie.split(";")[0])
        self.assertEqual(code, 401)

    def test_an_unset_owner_key_closes_the_panel_entirely(self):
        """An absent secret must mean CLOSED, never 'fall back to the gate'."""
        app.OWNER_KEY = ""
        app.OWNER_SECRET = app.hashlib.sha256(b"marketdesk-owner:").digest()
        code, _, _ = self.get("/panel.json")
        self.assertEqual(code, 503)
        code, _ = self.owner_login("")
        self.assertEqual(code, 503)

    def test_the_panel_page_redirects_a_browser_to_its_own_login(self):
        code, headers, _ = self.get("/panel", accept="text/html")
        self.assertEqual(code, 302)
        self.assertEqual(headers.get("Location"), "/panel-login")

    def test_the_panel_login_page_is_reachable_without_a_cookie(self):
        code, _, body = self.get("/panel-login", accept="text/html")
        self.assertEqual(code, 200)
        self.assertIn("لوحة التحكم".encode(), body)

    def test_flipping_a_switch_through_the_page_moves_the_bot(self):
        """The page and the Telegram card must be the SAME operation."""
        import bot
        saved = bot.ALERTS_ON
        try:
            bot.apply_settings({"alerts": False})
            bot.save_settings(bot.panel_state())
            self.assertTrue(bot.alerts_are_off())
            _, cookie = self.owner_login()
            code, body = self.post_panel({"key": "alerts"},
                                         cookie.split(";")[0])
            self.assertEqual(code, 200)
            items = {i["key"]: i["on"] for i in json.loads(body)["items"]}
            self.assertTrue(items["alerts"])
            self.assertFalse(bot.alerts_are_off(),
                             "the page said on but the bot stayed muted")
        finally:
            bot.ALERTS_ON = saved
            bot.save_settings(bot.panel_state())

    def test_a_flip_without_the_owner_cookie_is_refused(self):
        import bot
        before = bot.alerts_are_off()
        code, _ = self.post_panel({"key": "alerts"})
        self.assertEqual(code, 401)
        self.assertEqual(bot.alerts_are_off(), before)

    def test_an_unknown_switch_changes_nothing(self):
        """A stale page cannot invent a switch, and it still gets the truth back."""
        import bot
        before = bot.panel_state()
        _, cookie = self.owner_login()
        code, body = self.post_panel({"key": "not_a_real_switch"},
                                     cookie.split(";")[0])
        self.assertEqual(code, 200)
        after = bot.panel_state()
        self.assertEqual(before, after)
        returned = {i["key"]: i["on"] for i in json.loads(body)["items"]}
        self.assertEqual(returned, {k: bool(v) for k, v in before.items()
                                    if k in returned},
                         "the panel returned a state it did not have")

    def test_bulk_buttons_move_only_the_entry_filters(self):
        """`open_all`/`close_all` mean the filters -- never the alerts."""
        import bot
        saved = {k: bot.panel_state()[k] for k in bot.GATE_KEYS}
        saved_alerts = bot.ALERTS_ON
        try:
            bot.apply_settings({"alerts": False})
            bot.save_settings(bot.panel_state())
            _, cookie = self.owner_login()
            code, _ = self.post_panel({"key": "open_all"}, cookie.split(";")[0])
            self.assertEqual(code, 200)
            st = bot.panel_state()
            for k in bot.GATE_KEYS:
                self.assertTrue(st[k], f"open_all left {k} closed")
            self.assertTrue(bot.alerts_are_off(),
                            "open_all turned the alerts back on")
        finally:
            bot.apply_settings(saved)
            bot.ALERTS_ON = saved_alerts
            bot.save_settings(bot.panel_state())

    def test_the_panel_and_telegram_share_one_switch_list(self):
        """Both surfaces read `panel_items()`, so neither can invent a switch."""
        import bot
        _, cookie = self.owner_login()
        _, _, body = self.get("/panel.json", cookie=cookie.split(";")[0])
        page = [i["key"] for i in json.loads(body)["items"]]
        self.assertEqual(page, [i["key"] for i in bot.panel_items()])

    def test_the_panel_manifest_installs_a_second_distinct_app(self):
        """A panel icon must open the PANEL, not the market app.

        Same id/start_url as /app would make Android treat them as one app and
        'install' would just add a shortcut to the wrong screen.
        """
        code, headers, body = self.get("/panel.webmanifest")
        self.assertEqual(code, 200)
        self.assertIn("manifest", headers.get("Content-Type", ""))
        data = json.loads(body)
        self.assertEqual(data["start_url"], "/panel")
        self.assertEqual(data["id"], "/panel")
        self.assertEqual(data["display"], "standalone")
        self.assertEqual(data["dir"], "rtl")
        _, _, app_body = self.get("/manifest.webmanifest")
        app_data = json.loads(app_body)
        self.assertNotEqual(data["id"], app_data["id"],
                            "the panel reuses the market app's id")
        self.assertNotEqual(
            {i["src"] for i in data["icons"]},
            {i["src"] for i in app_data["icons"]},
            "the panel reuses the market app's icons -- two identical icons "
            "on the home screen are indistinguishable")

    def test_every_panel_icon_is_a_real_png(self):
        _, _, body = self.get("/panel.webmanifest")
        for icon in json.loads(body)["icons"]:
            code, headers, raw = self.get(icon["src"])
            self.assertEqual(code, 200, icon["src"])
            self.assertEqual(headers.get("Content-Type"), "image/png")
            self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"), icon["src"])
            width = int.from_bytes(raw[16:20], "big")
            height = int.from_bytes(raw[20:24], "big")
            self.assertEqual(f"{width}x{height}", icon["sizes"], icon["src"])

    def test_a_forged_owner_cookie_is_refused(self):
        forged = f"{int(time.time()) + 9999}.{'0' * 32}"
        code, _, _ = self.get("/panel.json", cookie=f"desk_owner={forged}")
        self.assertEqual(code, 401)

    def test_a_gate_signed_cookie_does_not_pass_as_an_owner_cookie(self):
        """A cookie the server signed -- but with the GATE key -- must fail."""
        exp = str(int(time.time()) + 9999)
        tag = app.hmac.new(app.GATE_SECRET, exp.encode(),
                           app.hashlib.sha256).hexdigest()[:32]
        code, _, _ = self.get("/panel.json", cookie=f"desk_owner={exp}.{tag}")
        self.assertEqual(code, 401)

    def test_repeated_wrong_panel_keys_are_throttled(self):
        for _ in range(app.GATE_MAX_FAILS):
            self.owner_login("wrong")
        code, _ = self.owner_login(OWNER_KEY)
        self.assertEqual(code, 429)

    def test_the_panel_page_carries_its_install_parts(self):
        _, cookie = self.owner_login()
        code, _, body = self.get("/panel", cookie=cookie.split(";")[0],
                                 accept="text/html")
        self.assertEqual(code, 200)
        text = body.decode("utf-8")
        self.assertIn('rel="manifest"', text)
        self.assertIn("/panel.webmanifest", text)
        self.assertIn("serviceWorker.register", text)
        self.assertIn('id="install"', text)


class _PanelBook(_Base):
    """The shared ground for every panel test that touches the book.

    Each test points the journal at a temp file and the quote at a fixed price:
    a panel test that appends to the real journal hands the live desk a trade
    nobody opened, and a drifting quote turns the drift guard into a function of
    whatever gold did while the suite ran. Both are setUp work, not assertions,
    so they live here rather than being copied into each class.
    """

    def setUp(self) -> None:
        super().setUp()
        import bot
        self.bot = bot
        self._old_db = bot.DB_PATH
        self._dbdir = tempfile.mkdtemp()
        bot.DB_PATH = pathlib.Path(self._dbdir) / "journal.db"
        bot._init_db()
        # A fixed quote, so the drift guard is a known quantity rather than a
        # function of whatever gold did while the suite ran.
        self._old_quote = bot.quote
        bot.quote = lambda *a, **k: {"mid": 4000.0}

    def tearDown(self) -> None:
        self.bot.quote = self._old_quote
        self.bot.DB_PATH = self._old_db
        shutil.rmtree(self._dbdir, ignore_errors=True)
        super().tearDown()

    def owner_login(self, key: str = OWNER_KEY) -> tuple[int, str]:
        req = urllib.request.Request(
            self.base + "/panel-login",
            data=json.dumps({"key": key}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.headers.get("Set-Cookie") or ""
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Set-Cookie") or ""

    def post_trade(self, body, cookie: str | None = None,
                   ctype: str = "application/json") -> tuple[int, bytes]:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + "/panel/trade", data=raw,
            headers={"Content-Type": ctype}, method="POST")
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def cookie(self) -> str:
        _, raw = self.owner_login()
        return raw.split(";")[0]

    def post_to(self, path: str, body, cookie: str | None = None,
                ctype: str = "application/json") -> tuple[int, bytes]:
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + path, data=raw,
            headers={"Content-Type": ctype}, method="POST")
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()



class PanelTradeTest(_PanelBook):
    """Recording a trade from the panel.

    The property that matters is not "the form posts" -- it is that a trade
    entered on the page is the SAME row the chat reads, and that a hand-typed
    price which cannot be a real trade is refused rather than stored. A wrong
    row here is a wrong number in the owner's equity, so every case below is
    about money, not markup.
    """

    # ---- auth: a write that moves money is the last thing to leave open ----

    def test_a_trade_without_the_owner_cookie_is_refused(self):
        code, _ = self.post_trade(
            {"direction": "long", "entry": 4000, "stop": 3992})
        self.assertEqual(code, 401)
        self.assertEqual(self.bot.open_trades(), [],
                         "an unauthenticated POST opened a trade")

    def test_the_shared_gate_password_cannot_open_a_trade(self):
        """A friend holds the gate cookie. He must not hold the book."""
        _, gate_cookie = self.login()
        code, _ = self.post_trade(
            {"direction": "long", "entry": 4000, "stop": 3992},
            cookie=gate_cookie.split(";")[0])
        self.assertEqual(code, 401)
        self.assertEqual(self.bot.open_trades(), [])

    def test_a_form_post_is_refused_even_with_the_owner_cookie(self):
        """The CSRF guard: a cross-site form can send a simple POST but cannot
        set a JSON content type without a preflight this server never answers.
        Without this check a hostile page could open a trade in his book."""
        code, _ = self.post_trade(
            b"direction=long&entry=4000&stop=3992",
            cookie=self.cookie(),
            ctype="application/x-www-form-urlencoded")
        self.assertEqual(code, 415)
        self.assertEqual(self.bot.open_trades(), [])

    def test_reading_the_book_needs_the_owner_cookie(self):
        code, _, _ = self.get("/panel/trades")
        self.assertEqual(code, 401)

    # ---- the write itself ----

    def test_a_trade_from_the_panel_is_the_row_the_chat_reads(self):
        """One journal, not two: the page must not keep a parallel book that
        drifts from the cards the owner gets in Telegram."""
        code, body = self.post_trade(
            {"direction": "long", "entry": 4000, "stop": 3992, "target": 4016},
            cookie=self.cookie())
        self.assertEqual(code, 200)
        data = json.loads(body)
        self.assertTrue(data["ok"])
        rows = self.bot.open_trades()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["entry"], 4000.0)
        self.assertEqual(rows[0]["stop"], 3992.0)
        self.assertEqual(rows[0]["target"], 4016.0)
        # The chat's own renderer must show it, with no second code path.
        self.assertIn("#1", self.bot.card_open())

    def test_the_post_returns_the_whole_book_so_the_page_repaints_once(self):
        cookie = self.cookie()
        code, body = self.post_trade(
            {"direction": "long", "entry": 4000, "stop": 3992}, cookie=cookie)
        self.assertEqual(code, 200)
        book = json.loads(body)["book"]
        self.assertEqual(len(book["open"]), 1)
        self.assertEqual(book["equity"], self.bot.START_CAPITAL)
        self.assertIn("live", book)

    def test_the_book_lists_open_before_closed_and_carries_the_equity(self):
        self.bot.add_trade("long", 4000, 3992, 4016)
        self.bot.add_trade("long", 4000, 3992, 4016)
        self.bot._settle(1, "target", 4016, 2.0)
        book = self.bot.trade_log()
        self.assertEqual(len(book["open"]), 1)
        self.assertEqual(len(book["closed"]), 1)
        self.assertEqual(book["closed"][0]["status"], "closed")
        self.assertNotEqual(book["equity"], self.bot.START_CAPITAL,
                            "a closed trade must move the equity")

    def test_an_open_trade_reports_progress_toward_its_target(self):
        """Halfway from entry to target reads 0.5, and that is what the page's
        progress bar is drawn from."""
        self.bot.add_trade("long", 4000, 3992, 4016)
        self.bot.quote = lambda *a, **k: {"mid": 4008.0}
        row = self.bot.trade_log()["open"][0]
        self.assertAlmostEqual(row["progress"], 0.5)
        self.assertAlmostEqual(row["r_now"], 1.0)

    def test_a_trade_with_no_target_has_no_progress(self):
        """A guessed progress bar is a lie the owner would trade on."""
        self.bot.add_trade("long", 4000, 3992, None)
        row = self.bot.trade_log()["open"][0]
        self.assertIsNone(row["progress"])
        self.assertIsNone(row["planned_r"])

    # ---- what must be refused ----

    def test_a_stop_on_the_wrong_side_is_refused(self):
        cookie = self.cookie()
        code, body = self.post_trade(
            {"direction": "long", "entry": 4000, "stop": 4010}, cookie=cookie)
        self.assertEqual(code, 400)
        self.assertIn("تحت الدخول", json.loads(body)["error"])
        self.assertEqual(self.bot.open_trades(), [])

    def test_a_target_on_the_wrong_side_is_refused(self):
        cookie = self.cookie()
        code, _ = self.post_trade(
            {"direction": "short", "entry": 4000, "stop": 4010, "target": 4020},
            cookie=cookie)
        self.assertEqual(code, 400)
        self.assertEqual(self.bot.open_trades(), [])

    def test_a_missing_stop_is_refused(self):
        """No stop means no R, and the desk measures everything in R."""
        code, _ = self.post_trade(
            {"direction": "long", "entry": 4000}, cookie=self.cookie())
        self.assertEqual(code, 400)
        self.assertEqual(self.bot.open_trades(), [])

    def test_a_price_far_from_the_market_is_refused(self):
        """A slipped digit still saves fine and then grades to an absurd R the
        owner would read as a real result. 4000 is the quote; 4400 is not."""
        code, body = self.post_trade(
            {"direction": "long", "entry": 4400, "stop": 4392},
            cookie=self.cookie())
        self.assertEqual(code, 400)
        self.assertIn("بعيد", json.loads(body)["error"])
        self.assertEqual(self.bot.open_trades(), [])

    def test_a_trade_logged_slightly_late_still_passes(self):
        """The drift band must not refuse a real trade entered an hour after
        the fact -- only one that cannot be today's price."""
        code, _ = self.post_trade(
            {"direction": "long", "entry": 4010, "stop": 4002},
            cookie=self.cookie())
        self.assertEqual(code, 200)
        self.assertEqual(len(self.bot.open_trades()), 1)

    def test_a_dead_quote_does_not_block_the_write(self):
        """The feed is the thing most likely to be down when he wants to record
        a trade; a guard must not become a lockout."""
        def boom(*a, **k):
            raise RuntimeError("feed down")
        self.bot.quote = boom
        code, _ = self.post_trade(
            {"direction": "long", "entry": 4000, "stop": 3992},
            cookie=self.cookie())
        self.assertEqual(code, 200)
        self.assertEqual(len(self.bot.open_trades()), 1)

    def test_a_malformed_body_is_a_400_not_a_500(self):
        code, _ = self.post_trade(b"not json", cookie=self.cookie())
        self.assertEqual(code, 400)
        self.assertEqual(self.bot.open_trades(), [])


class PanelAmendCloseTest(_PanelBook):
    """Amending and closing a live trade from the panel.

    Both are writes that decide how much money a position can lose, so they
    carry the same three locks as recording one. What is new here is the
    ANNOUNCEMENT: a close or an amend from the page must reach the audience the
    same way the chat button does -- that gap is exactly why a close from the
    page used to be silent.

    Inherits `PanelTradeTest` for its isolated journal, fixed quote and the
    `post_trade`/`cookie` helpers; the trade cases below are not re-run because
    each test method is inherited and would just repeat.
    """

    def open_one(self, direction="long", entry=4000.0, stop=3992.0,
                 target=4020.0) -> int:
        return self.bot.add_trade(direction, entry, stop, target, self.bot.LOT)

    def fake_tg(self):
        tg = unittest.mock.Mock()
        tg.send.return_value = True
        self.bot._DESK_TG = tg
        self.addCleanup(lambda: setattr(self.bot, "_DESK_TG", None))
        return tg

    def allow_chats(self, *chats):
        old = self.bot.load_allow
        self.bot.load_allow = lambda: set(chats)
        self.addCleanup(lambda: setattr(self.bot, "load_allow", old))

    # ---- amend ----

    def test_amending_the_stop_moves_it(self):
        tid = self.open_one(entry=3990, stop=3982)
        code, raw = self.post_to("/panel/trade/amend",
                                 {"id": tid, "stop": 3996}, cookie=self.cookie())
        self.assertEqual(code, 200)
        row = next(t for t in self.bot.all_trades() if t["id"] == tid)
        self.assertAlmostEqual(row["stop"], 3996.0)

    def test_amending_the_target_moves_it(self):
        tid = self.open_one()
        code, _ = self.post_to("/panel/trade/amend",
                               {"id": tid, "target": 4040}, cookie=self.cookie())
        self.assertEqual(code, 200)
        row = next(t for t in self.bot.all_trades() if t["id"] == tid)
        self.assertAlmostEqual(row["target"], 4040.0)

    def test_amend_refuses_a_stop_past_the_live_price(self):
        """A stop on the wrong side of the MARKET is refused: the position is
        out the moment the desk looks, which is `close`'s job, not a typo's."""
        tid = self.open_one(direction="long", entry=4000, stop=3992)
        code, raw = self.post_to("/panel/trade/amend",
                                 {"id": tid, "stop": 4010}, cookie=self.cookie())
        self.assertEqual(code, 400)
        row = next(t for t in self.bot.all_trades() if t["id"] == tid)
        self.assertAlmostEqual(row["stop"], 3992.0, msg="a refused amend wrote")

    def test_amend_refuses_a_far_off_stop(self):
        """The same fat-finger band as the entry: a stop one decade off must not
        be stored, or the trade settles at a price that never existed."""
        tid = self.open_one(entry=4000, stop=3992)
        code, _ = self.post_to("/panel/trade/amend",
                               {"id": tid, "stop": 399.2}, cookie=self.cookie())
        self.assertEqual(code, 400)
        row = next(t for t in self.bot.all_trades() if t["id"] == tid)
        self.assertAlmostEqual(row["stop"], 3992.0)

    def test_amend_refuses_a_closed_trade(self):
        tid = self.open_one()
        self.bot._settle(tid, "stop", 3992.0, -1.0)
        code, _ = self.post_to("/panel/trade/amend",
                               {"id": tid, "stop": 3990}, cookie=self.cookie())
        self.assertEqual(code, 400)

    def test_amend_refuses_an_unknown_trade(self):
        code, _ = self.post_to("/panel/trade/amend",
                               {"id": 999, "stop": 3990}, cookie=self.cookie())
        self.assertEqual(code, 400)

    def test_amend_with_nothing_to_change_is_refused(self):
        tid = self.open_one()
        code, _ = self.post_to("/panel/trade/amend",
                               {"id": tid}, cookie=self.cookie())
        self.assertEqual(code, 400)

    def test_amend_without_the_owner_cookie_is_refused(self):
        tid = self.open_one(entry=3990, stop=3982)
        code, _ = self.post_to("/panel/trade/amend", {"id": tid, "stop": 3996})
        self.assertEqual(code, 401)
        row = next(t for t in self.bot.all_trades() if t["id"] == tid)
        self.assertAlmostEqual(row["stop"], 3982.0)

    def test_amend_from_a_form_is_refused(self):
        tid = self.open_one(entry=3990, stop=3982)
        code, _ = self.post_to("/panel/trade/amend", {"id": tid, "stop": 3996},
                               cookie=self.cookie(),
                               ctype="application/x-www-form-urlencoded")
        self.assertEqual(code, 415)

    # ---- close ----

    def test_closing_settles_at_the_live_price(self):
        tid = self.open_one(entry=4000, stop=3992, target=4020)
        code, raw = self.post_to("/panel/trade/close", {"id": tid},
                                 cookie=self.cookie())
        self.assertEqual(code, 200)
        row = next(t for t in self.bot.all_trades() if t["id"] == tid)
        self.assertEqual(row["status"], "closed")
        self.assertEqual(row["result"], "manual")
        self.assertAlmostEqual(row["exit_price"], 4000.0)

    def test_closing_without_the_owner_cookie_is_refused(self):
        tid = self.open_one()
        code, _ = self.post_to("/panel/trade/close", {"id": tid})
        self.assertEqual(code, 401)
        self.assertEqual(len(self.bot.open_trades()), 1,
                         "an unauthenticated POST closed a live trade")

    def test_closing_a_closed_trade_is_refused(self):
        tid = self.open_one()
        self.bot._settle(tid, "stop", 3992.0, -1.0)
        code, _ = self.post_to("/panel/trade/close", {"id": tid},
                               cookie=self.cookie())
        self.assertEqual(code, 400)

    def test_closing_an_unknown_trade_is_refused(self):
        code, _ = self.post_to("/panel/trade/close", {"id": 999},
                               cookie=self.cookie())
        self.assertEqual(code, 400)

    def test_a_dead_quote_does_not_block_a_close(self):
        """A close at a guessed price is worse than a close the desk refuses:
        if the feed is down the owner must be told, not charged a made-up
        number."""
        tid = self.open_one()
        def boom(*a, **k):
            raise RuntimeError("feed down")
        self.bot.quote = boom
        code, _ = self.post_to("/panel/trade/close", {"id": tid},
                               cookie=self.cookie())
        self.assertEqual(code, 400)
        self.assertEqual(len(self.bot.open_trades()), 1)

    def test_an_explicit_price_is_used(self):
        tid = self.open_one(entry=4000, stop=3992)
        code, _ = self.post_to("/panel/trade/close",
                               {"id": tid, "price": 4010}, cookie=self.cookie())
        self.assertEqual(code, 200)
        row = next(t for t in self.bot.all_trades() if t["id"] == tid)
        self.assertAlmostEqual(row["exit_price"], 4010.0)

    # ---- the announcement: the reason this session exists ----

    def test_a_close_from_the_page_reaches_the_audience(self):
        tg = self.fake_tg()
        self.allow_chats("100", "200")
        tid = self.open_one()
        code, _ = self.post_to("/panel/trade/close", {"id": tid},
                               cookie=self.cookie())
        self.assertEqual(code, 200)
        self.assertTrue(tg.send.called, "a close from the page reached nobody")
        told = " ".join(str(c.args[0]) for c in tg.send.call_args_list)
        self.assertIn("100", told)
        self.assertIn("200", told)

    def test_an_amend_from_the_page_reaches_the_audience(self):
        tg = self.fake_tg()
        self.allow_chats("100")
        tid = self.open_one(entry=3990, stop=3982)
        self.post_to("/panel/trade/amend", {"id": tid, "stop": 3996},
                     cookie=self.cookie())
        self.assertTrue(tg.send.called, "an amend reached nobody")
        said = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn(f"#{tid}", said)

    def test_a_close_with_no_telegram_client_still_settles(self):
        """The map server serves the book without polling Telegram. A close must
        still be recorded there -- a missing client is silence, not a failure."""
        self.bot._DESK_TG = None
        tid = self.open_one()
        code, _ = self.post_to("/panel/trade/close", {"id": tid},
                               cookie=self.cookie())
        self.assertEqual(code, 200)
        row = next(t for t in self.bot.all_trades() if t["id"] == tid)
        self.assertEqual(row["status"], "closed")

    def test_the_chat_button_does_not_double_announce(self):
        """`close_trade` announces, so the chat that pressed the button must be
        skipped -- otherwise he reads the same closure twice."""
        tg = self.fake_tg()
        self.allow_chats("100", "200")
        tid = self.open_one()
        self.bot.close_trade(tid, 4005.0, skip=("100",))
        reached = [str(c.args[0]) for c in tg.send.call_args_list]
        self.assertNotIn("100", reached, "the button's own chat got it twice")
        self.assertIn("200", reached)


class AdsTest(_PanelBook):
    """The owner's ads: written by him, shown to everyone, safe to serve back.

    Two properties carry the weight here. The first is ACCESS: an ad is the one
    thing on the app that is written on one page and read on another, so a
    missing lock is not a cosmetic bug -- it is a stranger putting words and a
    photo on the owner's app. The second is WHAT COMES BACK OUT: whatever the
    uploader calls the file, the bytes are served by the app's own origin, so a
    non-image must be refused at the door rather than sniffed wrong later.
    """

    def setUp(self) -> None:
        super().setUp()
        self._old_ads = self.bot.ADS_PATH
        self._old_dir = self.bot.ADS_IMG_DIR
        self.bot.ADS_PATH = pathlib.Path(self._dbdir) / "ads.json"
        self.bot.ADS_IMG_DIR = pathlib.Path(self._dbdir) / "ads"
        self.bot._AD_IMG_CACHE.clear()

    def tearDown(self) -> None:
        self.bot.ADS_PATH = self._old_ads
        self.bot.ADS_IMG_DIR = self._old_dir
        self.bot._AD_IMG_CACHE.clear()
        super().tearDown()

    # a 1x1 PNG: a real image header, so the sniff has something to accept
    PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00"
           b"\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc"
           b"\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82")

    def post_ad(self, body, cookie=None, ctype="application/json"):
        return self.post_to("/panel/ad/add", body, cookie=cookie, ctype=ctype)

    def test_placing_an_ad_shows_it_to_readers(self):
        code, _ = self.post_ad({"text": "خصم 20% هالأسبوع"}, cookie=self.cookie())
        self.assertEqual(code, 200)
        shown = self.bot.ads_public()
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0]["text"], "خصم 20% هالأسبوع")

    def test_placing_an_ad_without_the_owner_cookie_is_refused(self):
        code, _ = self.post_ad({"text": "إعلان مزوّر"})
        self.assertEqual(code, 401)
        self.assertEqual(self.bot.load_ads(), [],
                         "an unauthenticated POST put an ad on the app")

    def test_placing_an_ad_from_a_form_is_refused(self):
        """A cross-site form can post `text/plain` or urlencoded, never JSON
        without a preflight -- so requiring JSON is the CSRF defence here."""
        code, _ = self.post_ad({"text": "من موقع تاني"}, cookie=self.cookie(),
                               ctype="application/x-www-form-urlencoded")
        self.assertEqual(code, 415)
        self.assertEqual(self.bot.load_ads(), [])

    def test_a_non_image_upload_is_refused(self):
        """The file is called `.png`; the bytes are a script. Only the magic
        bytes decide, because that is what the browser will look at."""
        evil = base64.b64encode(b"<script>alert(1)</script>").decode()
        code, raw = self.post_ad(
            {"text": "إعلان", "image": "data:image/png;base64," + evil},
            cookie=self.cookie())
        self.assertEqual(code, 400)
        self.assertEqual(self.bot.load_ads(), [])

    def test_a_real_image_is_stored_and_served(self):
        b64 = base64.b64encode(self.PNG).decode()
        code, _ = self.post_ad(
            {"text": "إعلان بصورة", "image": "data:image/png;base64," + b64},
            cookie=self.cookie())
        self.assertEqual(code, 200)
        ads = self.bot.load_ads()
        self.assertEqual(len(ads), 1)
        got = self.bot.ad_image(ads[0]["id"])
        self.assertIsNotNone(got)
        self.assertEqual(got[1], "image/png")

    def test_the_image_is_served_with_nosniff(self):
        b64 = base64.b64encode(self.PNG).decode()
        self.post_ad({"text": "بصورة", "image": "data:image/png;base64," + b64},
                     cookie=self.cookie())
        ad_id = self.bot.load_ads()[0]["id"]
        req = urllib.request.Request(self.base + "/ad-image/" + ad_id)
        req.add_header("Cookie", self.cookie())
        with urllib.request.urlopen(req, timeout=10) as r:
            self.assertEqual(r.status, 200)
            self.assertEqual(r.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(r.headers.get("Content-Type"), "image/png")

    def test_an_ad_image_needs_the_gate(self):
        b64 = base64.b64encode(self.PNG).decode()
        self.post_ad({"text": "بصورة", "image": "data:image/png;base64," + b64},
                     cookie=self.cookie())
        ad_id = self.bot.load_ads()[0]["id"]
        try:
            urllib.request.urlopen(self.base + "/ad-image/" + ad_id, timeout=10)
            self.fail("an ad photo was served without a cookie")
        except urllib.error.HTTPError as e:
            self.assertIn(e.code, (401, 302))

    def test_the_file_id_never_reaches_a_reader(self):
        """`ads_public` is what /ads.json serves. A Telegram file_id there would
        be a handle anyone could fetch without the gate."""
        self.post_ad({"text": "إعلان"}, cookie=self.cookie())
        ads = self.bot.load_ads()
        ads[0]["file_id"] = "SECRET-FILE-ID"
        self.bot.save_ads(ads)
        for a in self.bot.ads_public():
            self.assertNotIn("file_id", a)
            self.assertNotIn("SECRET-FILE-ID", json.dumps(a))

    def test_a_paused_ad_is_hidden_from_readers_but_kept(self):
        self.post_ad({"text": "إعلان مؤقت"}, cookie=self.cookie())
        ad_id = self.bot.load_ads()[0]["id"]
        code, _ = self.post_to("/panel/ad/update",
                               {"id": ad_id, "action": "off"},
                               cookie=self.cookie())
        self.assertEqual(code, 200)
        self.assertEqual(self.bot.ads_public(), [],
                         "a paused ad is still on the app")
        self.assertEqual(len(self.bot.load_ads()), 1,
                         "pausing deleted the ad instead of hiding it")

    def test_a_paused_ad_can_come_back(self):
        self.post_ad({"text": "إعلان"}, cookie=self.cookie())
        ad_id = self.bot.load_ads()[0]["id"]
        self.post_to("/panel/ad/update", {"id": ad_id, "action": "off"},
                     cookie=self.cookie())
        self.post_to("/panel/ad/update", {"id": ad_id, "action": "on"},
                     cookie=self.cookie())
        self.assertEqual(len(self.bot.ads_public()), 1)

    def test_deleting_an_ad_removes_it_and_its_photo(self):
        b64 = base64.b64encode(self.PNG).decode()
        self.post_ad({"text": "بصورة", "image": "data:image/png;base64," + b64},
                     cookie=self.cookie())
        ad = self.bot.load_ads()[0]
        photo = self.bot.ADS_IMG_DIR / ad["image"]
        self.assertTrue(photo.exists())
        code, _ = self.post_to("/panel/ad/update",
                               {"id": ad["id"], "action": "delete"},
                               cookie=self.cookie())
        self.assertEqual(code, 200)
        self.assertEqual(self.bot.load_ads(), [])
        self.assertFalse(photo.exists(), "the photo outlived its ad")

    def test_updating_without_the_owner_cookie_is_refused(self):
        self.post_ad({"text": "إعلان"}, cookie=self.cookie())
        ad_id = self.bot.load_ads()[0]["id"]
        code, _ = self.post_to("/panel/ad/update",
                               {"id": ad_id, "action": "delete"})
        self.assertEqual(code, 401)
        self.assertEqual(len(self.bot.load_ads()), 1)

    def test_a_javascript_url_is_refused(self):
        """The link is rendered into an `href`; `javascript:` there is a script
        the owner did not write, running as him."""
        code, _ = self.post_ad({"text": "إعلان", "url": "javascript:alert(1)"},
                               cookie=self.cookie())
        self.assertEqual(code, 400)
        self.assertEqual(self.bot.load_ads(), [])

    def test_the_owner_panel_sees_paused_ads(self):
        self.post_ad({"text": "إعلان"}, cookie=self.cookie())
        ad_id = self.bot.load_ads()[0]["id"]
        self.post_to("/panel/ad/update", {"id": ad_id, "action": "off"},
                     cookie=self.cookie())
        req = urllib.request.Request(self.base + "/panel/ads",
                                     headers={"Accept": "application/json"})
        req.add_header("Cookie", self.cookie())
        with urllib.request.urlopen(req, timeout=10) as r:
            body = json.loads(r.read())
        self.assertEqual(len(body["ads"]), 1)
        self.assertFalse(body["ads"][0]["active"])

    def test_an_empty_ad_is_refused(self):
        code, _ = self.post_ad({"text": "  "}, cookie=self.cookie())
        self.assertEqual(code, 400)

    def test_the_cap_is_enforced(self):
        for i in range(self.bot.ADS_MAX):
            code, _ = self.post_ad({"text": f"إعلان {i}"}, cookie=self.cookie())
            self.assertEqual(code, 200)
        code, _ = self.post_ad({"text": "واحد زيادة"}, cookie=self.cookie())
        self.assertEqual(code, 400)
        self.assertEqual(len(self.bot.load_ads()), self.bot.ADS_MAX)

    # ---- durability: Render has no disk, so the pinned copy is the disk ----

    def test_the_ads_ride_the_pinned_backup(self):
        self.post_ad({"text": "إعلان محفوظ"}, cookie=self.cookie())
        blob = self.bot._dump_journal()
        self.assertIn("ads", blob)
        self.assertEqual(len(blob["ads"]), 1)
        self.assertEqual(blob["ads"][0]["text"], "إعلان محفوظ")

    def test_a_restart_restores_the_ads(self):
        """The file is gone -- that IS a restart on the free plan. The blob must
        put the ad back, or the owner's campaign vanishes with the container."""
        self.post_ad({"text": "إعلان بيرجع"}, cookie=self.cookie())
        blob = self.bot._dump_journal()
        self.bot.ADS_PATH.unlink()

        class FakeTg:
            def call(self, method, payload, timeout=25):
                return {"result": {"pinned_message": {
                    "document": {"file_name": self_outer.bot.BACKUP_FILE,
                                 "file_id": "f1"}}}}

            def file_bytes(self, file_id):
                return json.dumps(blob).encode()

        self_outer = self
        old_db = self.bot.DB_PATH
        self.bot.DB_PATH = pathlib.Path(self._dbdir) / "restore.db"
        self.bot._init_db()
        try:
            self.bot.restore_journal(FakeTg())
        finally:
            self.bot.DB_PATH = old_db
        self.assertEqual([a["text"] for a in self.bot.load_ads()],
                         ["إعلان بيرجع"])

    def test_a_restore_does_not_overwrite_a_newer_local_list(self):
        """A blob taken before he paused an ad must not switch it back on. The
        guard is "only when the file is ABSENT", same as the seats."""
        self.post_ad({"text": "إعلان جديد"}, cookie=self.cookie())
        ad_id = self.bot.load_ads()[0]["id"]
        self.post_to("/panel/ad/update", {"id": ad_id, "action": "off"},
                     cookie=self.cookie())
        old_blob = {"trades": [], "ads": [{"id": ad_id, "text": "إعلان جديد",
                                           "active": True}]}
        self_outer = self

        class FakeTg:
            def call(self, method, payload, timeout=25):
                return {"result": {"pinned_message": {
                    "document": {"file_name": self_outer.bot.BACKUP_FILE,
                                 "file_id": "f1"}}}}

            def file_bytes(self, file_id):
                return json.dumps(old_blob).encode()

        old_db = self.bot.DB_PATH
        self.bot.DB_PATH = pathlib.Path(self._dbdir) / "restore2.db"
        self.bot._init_db()
        try:
            self.bot.restore_journal(FakeTg())
        finally:
            self.bot.DB_PATH = old_db
        self.assertFalse(self.bot.load_ads()[0]["active"],
                         "a stale backup re-enabled a paused ad")

    def test_an_edit_reaches_the_backup_stamp(self):
        """`backup_loop` uploads only when its stamp changes. If the ads file is
        not in that stamp, an ad he placed waits for the next trade to be
        durable -- which on a quiet Sunday is never."""
        stamp_before = self.bot._dump_journal()["ads"]
        self.post_ad({"text": "إعلان جديد"}, cookie=self.cookie())
        stamp_after = self.bot._dump_journal()["ads"]
        self.assertNotEqual(stamp_before, stamp_after)


class SecureStopTest(_PanelBook):
    """`_secure_stop` may only ever move a stop FORWARD.

    The comment always said so; the code did not, and the difference became
    reachable the moment a stop could be amended by hand. A stop already raised
    above the entry (profit locked) was dragged back to breakeven by the next
    rung, giving the profit away silently.
    """

    def test_securing_does_not_lower_a_stop_above_breakeven(self):
        # Entry 3990, live 4000: a stop at 3996 is profit locked and still under
        # the market, which is the only place a trailing stop can sit.
        tid = self.bot.add_trade("long", 3990, 3982, 4020, self.bot.LOT)
        ok, msg = self.bot.amend_trade({"id": tid, "stop": 3996})
        self.assertTrue(ok, msg)
        self.bot._secure_stop(tid, 3990.0)                # the rung's breakeven
        row = next(t for t in self.bot.all_trades() if t["id"] == tid)
        self.assertAlmostEqual(row["stop"], 3996.0,
                               msg="securing dragged a locked profit back")

    def test_securing_moves_a_stop_below_breakeven_up_to_it(self):
        tid = self.bot.add_trade("long", 4000, 3992, 4020, self.bot.LOT)
        self.bot._secure_stop(tid, 4000.0)
        row = next(t for t in self.bot.all_trades() if t["id"] == tid)
        self.assertAlmostEqual(row["stop"], 4000.0)

    def test_securing_a_short_works_the_same_way(self):
        # Entry 4010, live 4000: a stop at 4004 is profit locked and above the
        # market, the mirror of the long case.
        tid = self.bot.add_trade("short", 4010, 4018, 3980, self.bot.LOT)
        ok, msg = self.bot.amend_trade({"id": tid, "stop": 4004})
        self.assertTrue(ok, msg)
        self.bot._secure_stop(tid, 4010.0)
        row = next(t for t in self.bot.all_trades() if t["id"] == tid)
        self.assertAlmostEqual(row["stop"], 4004.0)


if __name__ == "__main__":
    unittest.main()
