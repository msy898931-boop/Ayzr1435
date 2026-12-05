"""The gate: one shared password, and nothing leaves without it.

These tests start the REAL handler on a loopback port and speak HTTP to it, so
they prove the thing that actually protects the owner's numbers rather than a
mock of it. No network beyond 127.0.0.1, no Telegram, no market read: every
route that would read the tape is answered before it gets there.
"""
import json
import pathlib
import sys
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import app

PASSWORD = "test-pass-123"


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
        app.GATE_PASSWORD = PASSWORD
        app.GATE_SECRET = app.hashlib.sha256(b"test-secret").digest()
        app._GATE_FAILS.clear()
        self.srv, self.base = _serve()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        app.GATE_PASSWORD = self._old_pw
        app.GATE_SECRET = self._old_secret
        app._GATE_FAILS.clear()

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


if __name__ == "__main__":
    unittest.main()
