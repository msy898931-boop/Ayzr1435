"""The heartbeat card: "ارسل بطاقة اليوم كل ساعتين".

Two things can go wrong with a message that owns a clock, and both are pinned
here: the RULE (does it fire every two hours and only then?) and the CONTENT
(the six fields, the right numbers, nothing when the market is shut). The card
reads `_verdict()`, so these tests stub the verdict rather than the feed -- the
engine's own rules are pinned in test_engine.py.
"""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot


def setUpModule():
    """The card reads the journal through `_verdict()`; keep it in a temp file.

    `data/journal.db` is gitignored, so a clean checkout has no `trades` table
    and anything that reads the book dies with "no such table". Same fix
    test_engine carries, repeated here because this file can be run alone.
    """
    global _DB_DIR
    _DB_DIR = tempfile.mkdtemp()
    bot.DB_PATH = pathlib.Path(_DB_DIR) / "journal.db"
    bot._init_db()


class FakeTg:
    def __init__(self) -> None:
        self.sent: list[tuple] = []

    def send(self, chat, text, kb=None):
        self.sent.append((chat, text))
        return True


def market(live: float = 3568.0) -> dict:
    return {"q": {"marketState": "open", "stale": False, "spread": 0.14},
            "live": live}


class CardPingDueTest(unittest.TestCase):
    """The clock, pinned at its edges -- a card that drifts is a card that nags."""

    def test_not_before_the_window(self):
        with unittest.mock.patch.object(bot, "CARD_PING_MIN", 120):
            self.assertFalse(bot._card_ping_due(0.0))
            self.assertFalse(bot._card_ping_due(119 * 60))

    def test_at_and_after_the_window(self):
        with unittest.mock.patch.object(bot, "CARD_PING_MIN", 120):
            self.assertTrue(bot._card_ping_due(120 * 60))
            self.assertTrue(bot._card_ping_due(121 * 60))

    def test_window_is_configurable(self):
        with unittest.mock.patch.object(bot, "CARD_PING_MIN", 30):
            self.assertTrue(bot._card_ping_due(30 * 60))


class CardPingContentTest(unittest.TestCase):
    """Six fields, the numbers from the verdict, and nothing on a shut market."""

    def _card(self, verdict: dict, live: float = 3568.0) -> str:
        with unittest.mock.patch.object(bot, "read_market",
                                        lambda *a, **k: market(live)), \
                unittest.mock.patch.object(bot, "_verdict",
                                           lambda m=None: verdict):
            return bot.card_ping()

    def test_closed_market_is_silent(self):
        self.assertEqual(self._card({"state": "closed"}), "")

    def test_wait_card_has_the_six_fields_and_the_wall(self):
        text = self._card({"state": "wait", "up": 2, "dn": 1, "wall": 3579.68,
                           "direction": "short", "lean": "هابط", "mark": "🔴",
                           "reason": "no_setup", "detail": "ما في أساس"})
        for label in ("💰 السعر", "🎯 الدخول", "🛑 الوقف", "🏁 الهدف",
                      "✅ الشرط", "⚙️ المشغّل"):
            self.assertIn(label, text)
        self.assertIn("3,579.68", text)
        self.assertIn("بيع", text)

    def test_enter_card_carries_the_plan_numbers(self):
        plan = {"direction": "short", "entry": 3579.5, "stop": 3592.0,
                "target": 3557.5, "rr": 1.9, "risk_usd": 11.5,
                "risk_pts": 11.5, "gain_usd": 22.0, "up": 0, "dn": 3,
                "ladder": [{"level": 3557.5, "gain_usd": 22.0}]}
        text = self._card({"state": "enter", "plan": plan})
        self.assertIn("3,579.50", text)
        self.assertIn("3,592.00", text)
        self.assertIn("3,557.50", text)
        self.assertIn("R:R 1.90", text)
        self.assertIn("3/6", text)          # three frames agree

    def test_hold_card_speaks_about_the_open_trade(self):
        trade = {"id": 7, "direction": "short", "entry": 3580.0,
                 "stop": 3592.0, "target": 3557.5}
        text = self._card({"state": "hold", "trade": trade}, live=3570.0)
        self.assertIn("#7", text)
        self.assertIn("3,580.00", text)
        self.assertIn("3,592.00", text)
        self.assertIn("+0.83R", text)       # (3580-3570)/12


class CardPingLoopTest(unittest.TestCase):
    """The loop: one card at boot, then only when the window has passed."""

    def setUp(self):
        self.state: dict = {}

    def _run(self, seconds: float, window_min: int) -> FakeTg:
        tg = FakeTg()
        stop = threading.Event()
        with unittest.mock.patch.object(bot, "CARD_PING_ON", True), \
                unittest.mock.patch.object(bot, "CARD_PING_MIN", window_min), \
                unittest.mock.patch.object(bot, "CARD_PING_STEP_S", 0.01), \
                unittest.mock.patch.object(bot, "alerts_are_off",
                                           lambda: False), \
                unittest.mock.patch.object(bot, "card_ping",
                                           lambda: "🕐 card"), \
                unittest.mock.patch.object(bot, "_card_ping_stamp",
                                           lambda: float(self.state.get("at", 0))), \
                unittest.mock.patch.object(bot, "_card_ping_mark",
                                           lambda at: self.state.update({"at": at})), \
                unittest.mock.patch.object(bot, "load_allow", lambda: set()), \
                unittest.mock.patch.object(bot, "_alert_chats",
                                           lambda allow: ["111"]), \
                unittest.mock.patch.object(bot, "menu_reply_kb",
                                           lambda c: None):
            t = threading.Thread(target=bot.card_ping_loop, args=(tg, stop))
            t.start()
            time.sleep(seconds)
            stop.set()
            t.join(timeout=5)
        return tg

    def test_boot_card_is_sent_immediately(self):
        self.assertEqual(len(self._run(0.15, 120).sent), 1)

    def test_a_zero_window_beats_every_step(self):
        self.assertGreaterEqual(len(self._run(0.15, 0).sent), 2)

    def test_a_restart_inside_the_window_does_not_repeat_the_card(self):
        self.state["at"] = time.time() - 60                # one minute ago
        self.assertEqual(len(self._run(0.15, 120).sent), 0)

    def test_a_stale_stamp_sends_at_boot(self):
        self.state["at"] = time.time() - 121 * 60
        self.assertEqual(len(self._run(0.15, 120).sent), 1)

    def test_it_goes_to_the_alert_chats_only(self):
        tg = self._run(0.1, 120)
        self.assertEqual(tg.sent[0][0], "111")

    def test_switch_off_means_no_thread_work(self):
        with unittest.mock.patch.object(bot, "CARD_PING_ON", False):
            tg = FakeTg()
            bot.card_ping_loop(tg, threading.Event())
            self.assertEqual(tg.sent, [])


if __name__ == "__main__":
    unittest.main()
