"""The audience's two promises: the trades they were told about are on the app,
and a push says what actually happened.

Both rules exist because the same bug shipped twice. A trade the owner recorded
from his panel reached the Telegram audience but never appeared on the app they
read it on; and the push payload guessed the newest OPEN trade, so the phone
announced a trade as NEW at the moment it closed -- or said "no open trade" at
exactly the wrong second. These tests pin the fix at the seams that broke.
"""
from __future__ import annotations

import json
import pathlib
import re
import shutil
import sys
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

import app
import bot


def _serve():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Health)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


class _BookCase(unittest.TestCase):
    """A throwaway journal and a fixed quote, for every case here.

    Without this a run appends to `data/journal.db` and hands the live desk a
    trade nobody opened -- the failure this suite has already produced once.
    """

    PASSWORD = "test-pass-123"

    def setUp(self) -> None:
        self._old_db = bot.DB_PATH
        self._old_quote = bot.quote
        self._dbdir = tempfile.mkdtemp()
        bot.DB_PATH = pathlib.Path(self._dbdir) / "journal.db"
        bot._init_db()
        bot.quote = lambda *a, **k: {"mid": 4000.0}
        bot._LAST_EVENT.clear()

    def tearDown(self) -> None:
        bot.quote = self._old_quote
        bot.DB_PATH = self._old_db
        bot._LAST_EVENT.clear()
        shutil.rmtree(self._dbdir, ignore_errors=True)

    def record(self, direction="long", entry=4000.0, stop=3992.0, target=4016.0):
        return bot.add_trade(direction, entry, stop, target, 0.01, note="t")


class PublicBookTest(_BookCase):
    """`book_public` is the audience's view of the SAME journal the panel reads."""

    def test_a_recorded_trade_reaches_the_public_book(self):
        tid = self.record()
        out = bot.book_public()
        self.assertEqual([r["id"] for r in out["open"]], [tid])
        row = out["open"][0]
        self.assertEqual(row["direction"], "long")
        self.assertEqual(row["entry"], 4000.0)
        self.assertEqual(row["target"], 4016.0)

    def test_the_public_book_never_carries_the_balance(self):
        """A web page is screenshotted and copied; the account is not on it.

        `money`, `equity` and `start_capital` are the owner's balance, and
        `note` is what he wrote for himself. The Telegram card shows them to the
        people he chose -- the app shows the trade only.
        """
        self.record()
        raw = json.dumps(bot.book_public(), ensure_ascii=False)
        for leaked in ("money", "equity", "start_capital", "note", '"line"'):
            self.assertNotIn(leaked, raw, f"the public book leaked {leaked}")

    def test_the_public_stats_drop_the_dollar_figures(self):
        self.record()
        st = bot.book_public()["stats"]
        self.assertNotIn("money", st)
        self.assertNotIn("profit_money", st)
        self.assertNotIn("loss_money", st)
        self.assertIn("win_rate", st, "the scoreboard the audience follows is gone")

    def test_a_closed_trade_moves_to_the_closed_side(self):
        tid = self.record()
        bot._settle(tid, "target", 4016.0, 2.0)
        out = bot.book_public()
        self.assertEqual(out["open"], [])
        self.assertEqual([r["id"] for r in out["closed"]], [tid])
        self.assertEqual(out["closed"][0]["result"], "target")

    def test_the_public_book_reads_the_one_journal(self):
        """A row the panel shows must be the row the app shows."""
        tid = self.record()
        panel = bot.trade_log()
        public = bot.book_public()
        self.assertEqual([r["id"] for r in panel["open"]],
                         [r["id"] for r in public["open"]])
        for key in ("entry", "stop", "target", "direction", "status"):
            self.assertEqual(panel["open"][0][key], public["open"][0][key])
        self.assertEqual(public["open"][0]["id"], tid)


class BookRouteTest(_BookCase):
    """`/book.json` is behind the same gate as the app, and serves the cut book."""

    def setUp(self) -> None:
        super().setUp()
        self._old_pw = app.GATE_PASSWORD
        self._old_secret = app.GATE_SECRET
        app.GATE_PASSWORD = self.PASSWORD
        app.GATE_SECRET = app.hashlib.sha256(b"aud").digest()
        app._GATE_FAILS.clear()
        self.srv, self.base = _serve()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        app.GATE_PASSWORD = self._old_pw
        app.GATE_SECRET = self._old_secret
        app._GATE_FAILS.clear()
        super().tearDown()

    def login(self) -> str:
        req = urllib.request.Request(
            self.base + "/gate",
            data=json.dumps({"password": self.PASSWORD}).encode(),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.headers.get("Set-Cookie").split(";")[0]

    def get(self, path: str, cookie: str | None = None):
        req = urllib.request.Request(self.base + path)
        if cookie:
            req.add_header("Cookie", cookie)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def test_book_json_needs_the_gate(self):
        self.record()
        code, _ = self.get("/book.json")
        self.assertEqual(code, 401)

    def test_a_signed_in_reader_sees_the_trade_the_panel_recorded(self):
        tid = self.record()
        cookie = self.login()
        code, raw = self.get("/book.json", cookie)
        self.assertEqual(code, 200)
        body = json.loads(raw)
        self.assertEqual([r["id"] for r in body["open"]], [tid])

    def test_book_json_is_not_the_panel_payload(self):
        """The two endpoints must not collapse into one: the panel carries the
        balance, and a reader must never receive it."""
        self.record()
        cookie = self.login()
        _, raw = self.get("/book.json", cookie)
        self.assertNotIn(b"equity", raw)
        self.assertNotIn(b"start_capital", raw)


class PanelTradeReachesAudienceTest(_BookCase):
    """A trade recorded from the panel is announced -- to the audience, once."""

    def setUp(self) -> None:
        super().setUp()
        self.sent: list[tuple[str, str]] = []
        self._old_tg = bot._DESK_TG
        self._old_allow = bot.load_allow
        self._old_backup = bot._backup_chat
        self._old_door = bot._push_doorbell
        bot.load_allow = lambda *a, **k: {"111", "222"}
        # `_public_chats` always adds the backup chat, or the owner would lose
        # his own alerts. Pin it to a member of the fake audience, so the count
        # below is about the rule and not about who the real owner is.
        bot._backup_chat = lambda *a, **k: "111"
        bot._push_doorbell = lambda *a, **k: None

        outer = self

        class TG:
            def send(self, chat, text, markup=None):
                outer.sent.append((chat, text))
                return True

        bot._DESK_TG = TG()

    def tearDown(self) -> None:
        bot._DESK_TG = self._old_tg
        bot.load_allow = self._old_allow
        bot._backup_chat = self._old_backup
        bot._push_doorbell = self._old_door
        super().tearDown()

    def test_a_trade_recorded_from_the_panel_is_announced_to_everyone(self):
        ok, _ = bot.open_trade({"direction": "long", "entry": 4000.0,
                                "stop": 3992.0, "target": 4016.0})
        self.assertTrue(ok)
        self.assertEqual(sorted(c for c, _ in self.sent), ["111", "222"])
        self.assertIn("صفقة جديدة", self.sent[0][1])
        self.assertIn("4,000", self.sent[0][1].replace("4000", "4,000"))

    def test_the_announcement_carries_no_dollar_balance(self):
        bot.open_trade({"direction": "long", "entry": 4000.0,
                        "stop": 3992.0, "target": 4016.0})
        text = self.sent[0][1]
        self.assertNotIn("$", text, "the open card leaked a dollar figure")

    def test_the_owner_does_not_read_his_own_recording_twice(self):
        """`record_trade` answers the owner itself, so it skips his chat."""
        self.assertEqual(bot.announce_open(1, "long", 4000.0, 3992.0, 4016.0,
                                          skip=("111",)), 1)
        self.assertEqual([c for c, _ in self.sent], ["222"])

    def test_the_chat_command_announces_and_skips_the_asker(self):
        out = bot.record_trade("سجل شراء 4000 وقف 3992 هدف 4016", skip=("111",))
        self.assertIn("انسجّلت", out)
        self.assertEqual([c for c, _ in self.sent], ["222"])


class EventNotificationTest(_BookCase):
    """`/notify.json` says what HAPPENED, not what is still open."""

    def test_a_new_trade_names_itself(self):
        tid = self.record()
        ev = bot.last_event()
        self.assertEqual(ev["kind"], "open")
        self.assertIn(str(tid), ev["title"])

    def test_a_close_says_it_closed_and_not_that_a_trade_opened(self):
        tid = self.record()
        bot._note_event("close", f"انحسمت الصفقة #{tid}", "✅ الهدف · 2.00R",
                        "/app?tab=book")
        body = app._notify_payload()
        self.assertIn("انحسمت", body["title"])
        self.assertNotIn("صفقة جديدة", body["title"])

    def test_the_amend_names_the_new_level(self):
        tid = self.record()
        bot._note_event("amend", f"انعدّلت الصفقة #{tid}", "الوقف صار 4,005.00")
        body = app._notify_payload()
        self.assertIn("انعدّلت", body["title"])
        self.assertIn("4,005", body["body"])

    def test_an_ad_push_says_it_is_an_ad(self):
        bot._note_event("ad", "📣 إعلان جديد", "خصم 20%")
        body = app._notify_payload()
        self.assertEqual(body["kind"], "ad")
        self.assertIn("خصم", body["body"])

    def test_without_an_event_it_falls_back_to_the_open_book(self):
        """A push that arrives after a restart still has something true to say."""
        tid = self.record()
        bot._LAST_EVENT.clear()
        body = app._notify_payload()
        self.assertIn(str(tid), body["title"])
        self.assertIn("صفقة مفتوحة", body["title"])

    def test_the_payload_always_carries_a_title_and_a_body(self):
        body = app._notify_payload()
        self.assertIn("title", body)
        self.assertIn("body", body)


class DeskCloseRingsTest(_BookCase):
    """A trade the desk closed by itself is a phone event, not just a card."""

    def test_a_self_closed_trade_records_a_close_event(self):
        """`desk_tick` announces the card for a stop/target close; the phone
        used to stay silent for exactly that branch."""
        tid = self.record()
        bot._settle(tid, "stop", 3992.0, -1.0)
        row = next(x for x in bot.all_trades() if x["id"] == tid)
        bot._note_event("close", f"انحسمت الصفقة #{tid}",
                        bot._close_event_body(row))
        body = app._notify_payload()
        self.assertIn("انحسمت", body["title"])
        self.assertIn("الوقف", body["body"])
        self.assertIn("-1.00R", body["body"])

    def test_a_target_close_says_the_target_and_the_multiple(self):
        tid = self.record()
        bot._settle(tid, "target", 4016.0, 2.0)
        row = next(x for x in bot.all_trades() if x["id"] == tid)
        text = bot._close_event_body(row)
        self.assertIn("الهدف", text)
        self.assertIn("+2.00R", text)

    def test_a_manual_close_says_it_was_manual(self):
        tid = self.record()
        bot._settle(tid, "manual", 4005.0, 0.625)
        row = next(x for x in bot.all_trades() if x["id"] == tid)
        self.assertIn("يدوي", bot._close_event_body(row))


class PlanEventTest(_BookCase):
    """The plan push is a shared event, so the phones hear it too."""

    def test_the_plan_body_names_the_side_and_the_price(self):
        text = bot._plan_event_body({"bias": "short", "live": 3987.4,
                                     "up": 2, "dn": 4})
        self.assertIn("بيع", text)
        self.assertIn("3,987.40", text)
        self.assertIn("4", text)

    def test_a_neutral_read_says_so_instead_of_inventing_a_side(self):
        self.assertIn("حيادي", bot._plan_event_body({"bias": None, "live": 4000.0}))

    def test_the_plan_event_reaches_the_payload(self):
        bot._note_event("plan", "📋 خطة AYZR",
                        bot._plan_event_body({"bias": "long", "live": 4010.0}))
        body = app._notify_payload()
        self.assertEqual(body["kind"], "plan")
        self.assertIn("شراء", body["body"])


class AdRingsEveryoneTest(_BookCase):
    """Publishing an ad must reach the phones even with the desk muted."""

    def setUp(self) -> None:
        super().setUp()
        self._old_ads = bot.ADS_PATH
        self._old_dir = bot.ADS_IMG_DIR
        bot.ADS_PATH = pathlib.Path(self._dbdir) / "ads.json"
        bot.ADS_IMG_DIR = pathlib.Path(self._dbdir) / "ads"
        self._old_door = bot._push_doorbell
        self.doors: list[bool] = []
        bot._push_doorbell = lambda force=False: self.doors.append(force)
        self._old_upload = bot._ad_upload
        bot._ad_upload = lambda *a, **k: None

    def tearDown(self) -> None:
        bot.ADS_PATH = self._old_ads
        bot.ADS_IMG_DIR = self._old_dir
        bot._push_doorbell = self._old_door
        bot._ad_upload = self._old_upload
        super().tearDown()

    def test_publishing_an_ad_rings_the_doorbell_forced(self):
        ok, _ = bot.add_ad("عرض خاص الليلة")
        self.assertTrue(ok)
        self.assertEqual(self.doors, [True],
                         "the ad did not ring, or rang without force")

    def test_a_refused_ad_rings_nothing(self):
        ok, _ = bot.add_ad("")
        self.assertFalse(ok)
        self.assertEqual(self.doors, [])

    def test_the_ad_event_says_it_is_an_ad(self):
        bot.add_ad("فرصة على الذهب")
        self.assertEqual(bot.last_event()["kind"], "ad")
        self.assertIn("الذهب", bot.last_event()["body"])


class DeepLinkTest(unittest.TestCase):
    """A notification's link must land on a tab that EXISTS.

    Every push says `url`, and the page reads `?tab=` and looks for a section
    with that id. The events were written with `tab=book` while the section is
    `t-trades`, so every notification opened the app on a tab that was not
    there -- a tap that looks like the app failed. This test reads the page and
    checks the name instead of trusting the two files to agree by memory.
    """

    APP = pathlib.Path(__file__).resolve().parent.parent / "app.html"

    def tabs(self) -> set[str]:
        html = self.APP.read_text(encoding="utf-8")
        return set(re.findall(r'id="t-([a-z]+)"', html))

    def test_every_recorded_event_links_to_a_real_tab(self):
        html = self.APP.read_text(encoding="utf-8")
        links = set(re.findall(r'/app\?tab=([a-z]+)', html))
        bot_src = (pathlib.Path(__file__).resolve().parent.parent
                   / "bot.py").read_text(encoding="utf-8")
        links |= set(re.findall(r'/app\?tab=([a-z]+)', bot_src))
        app_src = (pathlib.Path(__file__).resolve().parent.parent
                   / "app.py").read_text(encoding="utf-8")
        links |= set(re.findall(r'/app\?tab=([a-z]+)', app_src))
        self.assertTrue(links, "no deep link found -- the test is looking wrong")
        known = self.tabs()
        missing = links - known
        self.assertEqual(missing, set(),
                         f"a notification opens a tab that is not there: {missing}")

    def test_the_public_book_tab_exists_for_everyone(self):
        self.assertIn("trades", self.tabs())


class AdStripTest(unittest.TestCase):
    """The owner's ad gets the top of the page without eating the trade.

    The strip is one line above "best trade now"; the full ad box sits under it
    and starts COLLAPSED, so the trade is on the first screen. Opening it is the
    reader's tap. A page that opened the box by itself would push the trade
    below the fold -- the reason the ad was not simply moved to the top.
    """

    APP = pathlib.Path(__file__).resolve().parent.parent / "app.html"

    def html(self) -> str:
        return self.APP.read_text(encoding="utf-8")

    def test_the_strip_sits_above_the_best_trade_box(self):
        h = self.html()
        self.assertIn('id="adStrip"', h)
        self.assertLess(h.index('id="adStrip"'), h.index('id="b-best"'),
                        "the ad strip must be the first thing on the home tab")

    def test_the_full_ad_box_starts_collapsed(self):
        h = self.html()
        box = h.index('id="b-ads"')
        line = h[box:h.index(">", box) + 1]
        self.assertIn("hidden", line, "the full ad box must start collapsed")

    def test_load_ads_never_opens_the_box_by_itself(self):
        h = self.html()
        start = h.index("async function loadAds")
        body = h[start:h.index("function toggleAds")]
        self.assertNotIn("box.hidden = false", body,
                         "only the reader's tap may open the ad box")

    def test_the_strip_hides_when_there_is_no_ad(self):
        h = self.html()
        start = h.index("async function loadAds")
        body = h[start:h.index("function toggleAds")]
        self.assertIn("strip.hidden = true", body,
                      "an empty strip must not leave a gap on the page")

    def test_the_toggle_flips_the_box_and_its_own_label(self):
        h = self.html()
        start = h.index("function toggleAds")
        body = h[start:start + 900]
        self.assertIn("box.hidden = !open", body)
        self.assertIn("aria-expanded", body)
        self.assertIn("اطوِ الإعلان", body)


class DoorbellForceTest(_BookCase):
    """An ad is the owner speaking, so the market's silence switch cannot mute
    it -- and a trade, which is the market talking, still obeys the switch."""

    def setUp(self) -> None:
        super().setUp()
        self.calls: list[bool] = []
        self._old_push = None
        import push
        self.push = push
        self._old_notify = push.notify_async
        push.notify_async = lambda secret: self.calls.append(True)

    def tearDown(self) -> None:
        self.push.notify_async = self._old_notify
        super().tearDown()

    def test_a_trade_does_not_ring_a_muted_desk(self):
        saved = bot.ALERTS_ON
        try:
            bot.ALERTS_ON = False
            bot._push_doorbell()
        finally:
            bot.ALERTS_ON = saved
        self.assertEqual(self.calls, [])

    def test_an_ad_rings_even_a_muted_desk(self):
        saved = bot.ALERTS_ON
        try:
            bot.ALERTS_ON = False
            bot._push_doorbell(force=True)
        finally:
            bot.ALERTS_ON = saved
        self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main()
