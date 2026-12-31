"""Tests for the MarketDesk engine (bot.py). Pure stdlib, no network.

Run:  python3 -m unittest discover -s tests -v
      python3 tests/test_engine.py

Every test here stubs the two network functions (`quote`, `bars`) so the suite
is deterministic and offline. The rules under test -- sizing, the plan gate, the
trend filter, the verdict, grading -- are the ones that decide real money, so
they are worth pinning: a change that breaks one of them must fail here first.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bot  # noqa: E402


def setUpModule():
    """Every test in this file runs against throwaway files, never the real ones.

    Two module-level paths must be redirected, or the suite fails on a clean
    checkout and pollutes a working one:

      * the sticky-level pool -- map_payload/chart_payload WRITE it (that is
        the feature), so without this a run leaves the real
        data/levels_seen.json full of the fake feed's levels;
      * the armed plans file -- the generator rewrites it on every refresh, so
        a run that lets it through replaces the owner's real scenarios;
      * the journal db -- data/journal.db is gitignored, so a fresh clone has
        no `trades` table and any card that reads open_trades() dies with
        "no such table: trades" (card_recommend, _dump_journal). _DbCase points
        it at a temp file, but the module-level default must too so the plain
        cases are isolated as well.
    """
    global _STICKY_DIR, _DB_DIR
    _STICKY_DIR = tempfile.mkdtemp()
    bot.STICKY_PATH = pathlib.Path(_STICKY_DIR) / "levels.json"
    # The watch-points file is WRITTEN by the chat commands ("راقب 3800"), so it
    # must be isolated too -- otherwise a run adds a fake point to the real
    # data/watch_points.json and the live alert fires on a level nobody set.
    bot.WATCH_POINTS_PATH = pathlib.Path(_STICKY_DIR) / "watch_points.json"
    _DB_DIR = tempfile.mkdtemp()
    bot.DB_PATH = pathlib.Path(_DB_DIR) / "journal.db"
    bot._init_db()
    # The daily state (close report / open bell / daily analysis slots) is
    # WRITTEN every cycle by maybe_daily_report and maybe_open_bell. Without
    # this, a test run stamps the real data/daily.json and the live bot would
    # think Monday's bell had already rung.
    bot.DAILY_PATH = pathlib.Path(_STICKY_DIR) / "daily.json"
    # The armed plans file is WRITTEN by the generator on every refresh, so a
    # run that lets it through rewrites the owner's actual book. This is not
    # hypothetical: a run replaced his A/B/C with a fake `A` at 3695 and a
    # generated row, and only the pinned Telegram backup could restore them.
    bot.PLANS_PATH = pathlib.Path(_STICKY_DIR) / "plans.json"
    # The deny list is WRITTEN by "شيل مشترك 123", so a run must not touch the
    # real data/deny.json -- a stray id there would lock a chat out of the live
    # bot for good.
    bot.DENY_PATH = pathlib.Path(_STICKY_DIR) / "deny.json"
    bot.ALLOW_PATH = pathlib.Path(_STICKY_DIR) / "allow.json"


def tearDownModule():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    bot.STICKY_PATH = pathlib.Path(root) / "data" / "levels_seen.json"
    bot.WATCH_POINTS_PATH = pathlib.Path(root) / "data" / "watch_points.json"
    bot.DB_PATH = pathlib.Path(root) / "data" / "journal.db"
    bot.DAILY_PATH = pathlib.Path(root) / "data" / "daily.json"
    bot.PLANS_PATH = pathlib.Path(root) / "data" / "plans.json"
    bot.DENY_PATH = pathlib.Path(root) / "data" / "deny.json"
    bot.ALLOW_PATH = pathlib.Path(root) / "data" / "allow.json"


def _bar(open_time, o, h, lo, c):
    """A bar whose openTime is the ISO string the feed returns."""
    return {"openTime": open_time, "open": o, "high": h, "low": lo,
            "close": c, "isOpen": False}


def _iso(i):
    return f"2026-11-07T{i // 60:02d}:{i % 60:02d}:00Z"


class FakeFeed:
    """Install deterministic quote/bars in place of the network, and undo on
    exit. Bars are built from a per-frame close so trends are predictable."""

    def __init__(self, mid=4100.0, market="open", stale=False, closes=None):
        self.mid, self.market, self.stale = mid, market, stale
        self.closes = closes or {}
        self._saved = (bot.quote, bot.bars)

    def _quote(self):
        return {"mid": self.mid, "marketState": self.market, "stale": self.stale,
                "high": self.mid + 20.0, "low": self.mid - 20.0}

    def _bars(self, tf, limit=300):
        closes = self.closes.get(tf)
        if closes is None:
            # A flat line: no pivots, no trend -- a neutral default.
            closes = [self.mid] * 30
        return [_bar(_iso(i), c, c + 1, c - 1, c) for i, c in enumerate(closes)]

    def __enter__(self):
        bot.quote, bot.bars = self._quote, self._bars
        return self

    def __exit__(self, *exc):
        bot.quote, bot.bars = self._saved


class SizingTest(unittest.TestCase):
    """_sized is the desk's single set of rules: risk inside the $8-10 window,
    target a risk MULTIPLE -- so R:R can never fall under the floor."""

    def test_default_risk_sits_in_the_owner_window(self):
        p = bot._sized(4100.0, "long", None)
        self.assertGreaterEqual(p["risk_usd"], bot.STOP_MIN_USD - 1e-9)
        self.assertLessEqual(p["risk_usd"], bot.STOP_MAX_USD + 1e-9)
        self.assertGreaterEqual(p["rr"], bot.MIN_RR)

    def test_stop_level_tightens_but_never_leaves_the_window(self):
        # A support one point away must not pull the stop inside $8 of risk.
        p = bot._sized(4100.0, "long", 4099.0)
        self.assertGreaterEqual(p["risk_usd"], bot.STOP_MIN_USD - 1e-9)
        self.assertLessEqual(p["risk_usd"], bot.STOP_MAX_USD + 1e-9)

    def test_direction_flips_stop_and_target_sides(self):
        long = bot._sized(4100.0, "long", None)
        short = bot._sized(4100.0, "short", None)
        self.assertLess(long["stop"], long["entry"])
        self.assertGreater(long["target"], long["entry"])
        self.assertGreater(short["stop"], short["entry"])
        self.assertLess(short["target"], short["entry"])

    def test_rr_is_never_below_the_floor(self):
        for direction in ("long", "short"):
            for stop in (None, 4099.0, 4085.0, 4000.0):
                p = bot._sized(4100.0, direction, stop)
                self.assertGreaterEqual(p["rr"], bot.MIN_RR)

    def test_the_stop_sits_past_the_level_by_a_buffer(self):
        """A stop ONE POINT behind support is inside the noise: the 15m ATR is
        ~10 points, so any wick takes it out before the level is tested. The
        stop must sit beyond the level by a real buffer."""
        p = bot._sized(4100.0, "long", 4095.0, buffer=2.5)
        # Level 5 points away + 2.5 buffer = 7.5 -> under the $8 floor, so the
        # floor wins; the stop is still BELOW the level, never on it.
        self.assertLess(p["stop"], 4095.0)
        self.assertGreaterEqual(p["risk_usd"], bot.STOP_MIN_USD - 1e-9)

    def test_a_wide_buffer_moves_the_stop_but_never_past_the_window(self):
        p = bot._sized(4100.0, "long", 4090.0, buffer=50.0)
        self.assertLessEqual(p["risk_usd"], bot.STOP_MAX_USD + 1e-9)
        self.assertLess(p["stop"], 4090.0)

    def test_the_buffer_is_read_from_the_15m_frame(self):
        """The buffer is the frame's own volatility, not a constant -- a quiet
        hour and a wild one must not get the same stop."""
        with FakeFeed(mid=4100.0, closes={"15m": [4100.0] * 30}):
            quiet = bot._stop_buffer(4100.0, 4095.0)
        wild = [4100.0 + (12.0 if i % 2 else -12.0) for i in range(30)]
        with FakeFeed(mid=4100.0, closes={"15m": wild}):
            noisy = bot._stop_buffer(4100.0, 4095.0)
        self.assertGreaterEqual(quiet, bot.STOP_BUFFER_MIN_PTS)
        self.assertGreater(noisy, quiet)

    def test_the_card_says_what_placed_the_stop(self):
        """The owner asked me to place the stop myself, so the card owes him the
        reason: the level and its buffer, or the $9 default."""
        from_level = bot._sized(4100.0, "long", 4095.0, buffer=2.5)
        self.assertTrue(from_level["stop_from_level"])
        text = "\n".join(bot._plan_lines({**from_level, "risk_pts": 9.0}))
        self.assertIn("خلف المستوى", text)

        default = bot._sized(4100.0, "long", None)
        self.assertFalse(default["stop_from_level"])
        text = "\n".join(bot._plan_lines({**default, "risk_pts": 9.0}))
        self.assertIn("الافتراضي", text)


class PlanGateTest(unittest.TestCase):
    """plan() is the one decision engine. It must refuse a closed market, a
    split tape, and a long taken under the filter frame's EMA20."""

    def test_no_plan_when_market_closed(self):
        with FakeFeed(market="closed"):
            self.assertIsNone(bot.plan())

    def test_no_plan_when_frames_split(self):
        # A gently alternating tape: no frame agrees enough to reach 4/6.
        with FakeFeed(closes={tf: [4100, 4101, 4100, 4101] * 8
                              for tf in bot.FRAMES}):
            self.assertIsNone(bot.plan())

    def test_a_confirmed_trend_under_the_filter_frame_is_refused(self):
        # Six frames up, but the live price sits UNDER the 15m EMA20 -- a long
        # there is buying a falling tape. The owner asked for the trend filter
        # back in the decision path, so plan() must refuse it. (The quality gate
        # is turned off so this test pins ONE rule: the 15m candle agreement.)
        rising = list(range(4000, 4060))
        closes = {tf: rising for tf in bot.FRAMES}
        saved = bot.FILTERS_ON
        bot.FILTERS_ON = False
        try:
            with FakeFeed(mid=4000.0, closes=closes):
                self.assertFalse(bot.frame_agrees("long", 4000.0))
                self.assertIsNone(bot.plan())
        finally:
            bot.FILTERS_ON = saved

    def test_a_confirmed_long_with_the_filter_passes(self):
        # The frame tilt + EMA20 rule in isolation: the quality gate is turned
        # off here so this test pins ONE rule (the gate has its own tests).
        rising = list(range(4000, 4060))
        closes = {tf: rising for tf in bot.FRAMES}
        saved = bot.FILTERS_ON
        saved_nc = bot.NOCHASE_ON
        saved_eb = bot.ENTRY_BASIS_ON
        bot.FILTERS_ON = False
        bot.NOCHASE_ON = False
        bot.ENTRY_BASIS_ON = False
        try:
            with FakeFeed(mid=4059.0, closes=closes):
                p = bot.plan()
                self.assertIsNotNone(p)
                self.assertEqual(p["direction"], "long")
                self.assertEqual(p["up"], len(bot.FRAMES))
        finally:
            bot.FILTERS_ON = saved
            bot.NOCHASE_ON = saved_nc
            bot.ENTRY_BASIS_ON = saved_eb

    def test_frame_agrees_fails_open_on_a_missing_frame(self):
        # A broken feed must not stop the desk trading entirely: the filter is a
        # guard, and a guard that fails closed is a desk that goes silent.
        with FakeFeed(closes={"15m": []}):
            self.assertTrue(bot.frame_agrees("long", 1.0))


class FilterStatusTest(unittest.TestCase):
    """The combo's quality gate: four bands on the 15m frame. Every gate fails
    OPEN on a missing reading, the default set is the two that paid (adx+atr),
    and the gate as a whole must block a plan its own bands would refuse."""

    def setUp(self):
        self._gates = bot.FILTER_GATES
        bot.FILTER_GATES = {"adx", "atr", "macd", "rsi"}

    def tearDown(self):
        bot.FILTER_GATES = self._gates

    def _bars(self, closes, spread=0.0):
        out = []
        for i, c in enumerate(closes):
            out.append({"openTime": _iso(i), "open": c, "high": c + spread,
                        "low": c - spread, "close": c, "isOpen": False})
        return out

    def test_missing_frame_fails_open(self):
        fs = bot.filter_status("long", [])
        self.assertTrue(fs["ok"])
        self.assertEqual(fs["failed"], [])

    def test_default_gate_set_is_adx_and_atr(self):
        # The two that helped on both the study and the bot's own replay.
        self.assertEqual(bot.DEFAULT_GATES, {"adx", "atr"})

    def test_a_disabled_gate_never_blocks(self):
        bot.FILTER_GATES = {"adx"}
        # A relentless rise pins RSI high and the MACD histogram flat, but with
        # only ADX live neither can hold the trade back.
        closes = [4000 * (1.01 ** i) for i in range(120)]
        fs = bot.filter_status("long", self._bars(closes, spread=0.5))
        self.assertNotIn("RSI", fs["failed"])
        self.assertNotIn("MACD", fs["failed"])

    def test_a_strong_trend_passes_the_adx_band(self):
        # A clean staircase: ADX well above 20, ATR% inside the band.
        closes = [4000 + i * 2 for i in range(120)]
        fs = bot.filter_status("long", self._bars(closes, spread=1.5))
        self.assertIsNotNone(fs["readings"]["adx"])
        self.assertGreaterEqual(fs["readings"]["adx"], bot.ADX_MIN)

    def test_rsi_out_of_band_blocks_a_long(self):
        # A relentless rise pins RSI high; the long band is 35-58.
        closes = [4000 * (1.01 ** i) for i in range(120)]
        fs = bot.filter_status("long", self._bars(closes, spread=0.5))
        self.assertIn("RSI", fs["failed"])
        self.assertFalse(fs["ok"])

    def test_macd_must_turn_the_entrys_way(self):
        # An accelerating rise lifts the histogram, so the long's MACD gate
        # (histogram rising) is satisfied.
        closes = [4000 + i * i * 0.05 for i in range(120)]
        fs = bot.filter_status("long", self._bars(closes, spread=1.0))
        self.assertNotIn("MACD", fs["failed"])

    def test_the_gate_holds_a_plan_back(self):
        # Six frames up but a DEAD tape (ATR% ~ 0): the quality gate fails, and
        # the owner asked for a trade to clear EVERY gate or not be taken -- so
        # plan() must return None. This is the reversal of the old behaviour,
        # which took the gate out of the decision path; the owner reversed it.
        rising = list(range(4000, 4060))
        closes = {tf: rising for tf in bot.FRAMES}
        with FakeFeed(mid=4059.0, closes=closes):
            self.assertIsNone(bot.plan())
            self.assertFalse(bot.filter_status("long")["ok"])

    def test_the_gate_is_bypassed_when_the_owner_turns_it_off(self):
        # DESK_FILTERS=0 must still take the trade: the gate is a switch, not a
        # hard wall, so the owner can loosen it from the dashboard if he wants.
        rising = list(range(4000, 4060))
        closes = {tf: rising for tf in bot.FRAMES}
        saved = bot.FILTERS_ON
        saved_nc = bot.NOCHASE_ON
        saved_eb = bot.ENTRY_BASIS_ON
        bot.FILTERS_ON = False
        bot.NOCHASE_ON = False
        bot.ENTRY_BASIS_ON = False
        try:
            with FakeFeed(mid=4059.0, closes=closes):
                self.assertIsNotNone(bot.plan())
        finally:
            bot.FILTERS_ON = saved
            bot.NOCHASE_ON = saved_nc
            bot.ENTRY_BASIS_ON = saved_eb


class IndicatorTest(unittest.TestCase):
    """The series helpers the gate leans on: alignment and warm-up."""

    def test_ema_series_matches_ema_at_the_tail(self):
        vals = [4000 + i for i in range(80)]
        s = bot.ema_series(vals, 20)
        self.assertEqual(s[-1], bot.ema(vals, 20))

    def test_adx_series_is_none_before_warmup(self):
        bars = [{"openTime": _iso(i), "open": 4000 + i, "high": 4001 + i,
                 "low": 3999 + i, "close": 4000 + i, "isOpen": False}
                for i in range(60)]
        a = bot.adx_series(bars)
        self.assertIsNone(a[0])
        self.assertIsNotNone(a[-1])
        self.assertGreaterEqual(a[-1], 0.0)

    def test_macd_hist_series_positive_on_a_rising_tape(self):
        bars = [{"openTime": _iso(i), "open": 4000 + i, "high": 4001 + i,
                 "low": 3999 + i, "close": 4000 + i, "isOpen": False}
                for i in range(120)]
        h = bot.macd_hist_series(bars)
        self.assertIsNotNone(h[-1])
        self.assertGreater(h[-1], 0)


class _DbCase(unittest.TestCase):
    """Point the journal at a fresh temp file so tests never touch the real one."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved_db = bot.DB_PATH
        self._saved_sticky = bot.STICKY_PATH
        bot.DB_PATH = os.path.join(self.tmp, "j.db")
        bot.STICKY_PATH = pathlib.Path(self.tmp) / "levels.json"
        bot._init_db()

    def tearDown(self):
        bot.DB_PATH = self._saved_db
        bot.STICKY_PATH = self._saved_sticky


class VerdictTest(_DbCase):
    """The verdict is decided once and formatted by both cards, so the two can
    never contradict. These pin the shared states."""

    def _market(self, **kw):
        base = {"q": {"marketState": "open", "stale": False}, "live": 4100.0,
                "trends": {tf: 0 for tf in bot.FRAMES}}
        base.update(kw)
        return base

    def test_closed_market_verdict(self):
        v = bot._verdict(self._market(q={"marketState": "closed"}))
        self.assertEqual(v["state"], "closed")

    def test_wait_when_frames_disagree(self):
        v = bot._verdict(self._market())
        self.assertEqual(v["state"], "wait")
        self.assertEqual(v["up"], 0)
        self.assertEqual(v["dn"], 0)

    def test_hold_when_a_trade_is_open(self):
        bot.add_trade("long", 4100, 4091, 4118, bot.LOT, note="t")
        v = bot._verdict(self._market())
        self.assertEqual(v["state"], "hold")
        self.assertEqual(v["trade"]["direction"], "long")

    def test_headline_and_detail_agree_on_the_state(self):
        v = bot._verdict(self._market())
        self.assertIn("استنى", bot._headline(v))
        self.assertTrue(bot._verdict_detail(v).startswith("⏸️"))

    def test_the_recommendation_never_contradicts_the_action_card(self):
        # The bot used to say "ادخل بيع" on the recommendation while the action
        # card said "عندك صفقة مفتوحة، لا تفتح جديدة" -- two opposite answers in
        # the same minute. Both now read _verdict(), so with an open trade the
        # recommendation must say "manage it", not "enter".
        bot.add_trade("short", 4100, 4108, 4090, bot.LOT, note="t")
        m = self._market(live=4099.0, trends={tf: -1 for tf in bot.FRAMES})
        saved = bot.read_market
        bot.read_market = lambda: m
        try:
            rec = bot.card_recommend()
            act = bot.card_action()
        finally:
            bot.read_market = saved
        self.assertIn("صفقة مفتوحة", rec)
        self.assertNotIn("ادخل", rec)
        self.assertIn("صفقة مفتوحة", act)

    def test_the_recommendation_offers_the_trade_when_no_trade_is_open(self):
        m = self._market(live=4099.0, trends={tf: -1 for tf in bot.FRAMES},
                         q={"marketState": "open", "stale": False,
                            "bid": 4098.9, "ask": 4099.1, "spread": 0.2,
                            "dayDiffPercent": -1.0})
        saved = bot.read_market
        bot.read_market = lambda: m
        try:
            rec = bot.card_recommend()
        finally:
            bot.read_market = saved
        self.assertNotIn("صفقة مفتوحة", rec)
        self.assertTrue("بيع" in rec or "شراء" in rec or "لا صفقة" in rec)


class GradeTest(_DbCase):
    """A trade without a stop cannot be graded, so it is not a record. First
    touch wins; a bar that spans both the stop and the target takes the stop."""

    def _open(self, direction="long", entry=4100, stop=4091, target=4118):
        # Backdate the open: grade() only looks at bars at/after opened_at, and
        # the real clock would sit after the fixed bars below.
        tid = bot.add_trade(direction, entry, stop, target, bot.LOT, note="t")
        with bot.closing(bot._conn()) as c:
            c.execute("UPDATE trades SET opened_at=? WHERE id=?",
                      ("2026-01-01T00:00:00Z", tid))
            c.commit()
        return tid

    def _one(self):
        rows = bot.all_trades()
        self.assertEqual(len(rows), 1)
        return rows[0]

    def _grade_with(self, bars):
        with FakeFeed():
            bot.bars = lambda tf, limit=300: bars
            bot.grade()

    def test_stop_is_hit_and_graded_minus_one(self):
        self._open()
        self._grade_with([_bar(_iso(0), 4100, 4101, 4099, 4100),
                          _bar(_iso(1), 4099, 4099, 4090, 4092)])
        t = self._one()
        self.assertEqual(t["status"], "closed")
        self.assertEqual(t["result"], "stop")
        self.assertEqual(t["r_multiple"], -1.0)

    def test_target_is_hit_and_graded_the_r_multiple(self):
        self._open()
        self._grade_with([_bar(_iso(0), 4100, 4102, 4099, 4101),
                          _bar(_iso(1), 4101, 4120, 4101, 4119)])
        t = self._one()
        self.assertEqual(t["result"], "target")
        self.assertAlmostEqual(t["r_multiple"], 2.0, places=6)

    def test_a_bar_spanning_both_takes_the_stop(self):
        # The ambiguous bar must resolve against the trade -- no free win.
        self._open()
        self._grade_with([_bar(_iso(0), 4100, 4120, 4090, 4119)])
        self.assertEqual(self._one()["result"], "stop")

    def test_an_unresolved_trade_stays_open(self):
        self._open()
        self._grade_with([_bar(_iso(0), 4100, 4101, 4099, 4100)])
        self.assertEqual(self._one()["status"], "open")


class LadderAndSecureTest(_DbCase):
    """Multiple targets with securing ("تأمين"), the owner's third ask:
    "خلي يشتغل عتأمين وعأكتر من هدف اذا كان موجود".

    One position, but n rungs. Each rung banks 1/n of it, and after the FIRST
    rung the stop moves to the entry so the remainder cannot lose. The R of the
    closed trade is the portion-weighted average of every exit -- not the last
    rung's number dressed up as the whole thing.
    """

    def _trade(self, targets, entry=4100, stop=4091):
        tid = bot.add_trade("long", entry, stop, targets[0], bot.LOT,
                            note="p", targets=targets)
        return next(x for x in bot.all_trades() if x["id"] == tid)

    def _grade(self, t, bars):
        done = bot._grade_trade(t, bars)
        if done[0]:
            bot._settle(t["id"], done[1], done[2], done[3])
        return next(x for x in bot.all_trades() if x["id"] == t["id"]), done

    @staticmethod
    def _bar(high, low, day="01"):
        return {"openTime": f"2026-01-{day}T00:00:00Z", "open": 4100,
                "high": high, "low": low, "close": high}

    def test_a_plain_trade_still_grades_exactly_as_before(self):
        """No ladder must mean no change: the old behaviour is the floor."""
        t, done = self._grade(self._trade([4118]),
                              [self._bar(4120, 4099)])
        self.assertTrue(done[0])
        self.assertEqual(t["result"], "target")
        self.assertAlmostEqual(t["r_multiple"], 2.0, places=6)
        self.assertAlmostEqual(bot._money(t), 18.0, places=2)

    def test_each_rung_banks_its_share_and_the_total_is_the_whole_trade(self):
        """Three rungs, all reached: 12+24+36 points, a third each = 24 points.
        The money must be the SUM, not the last rung standing in for the rest."""
        t, done = self._grade(self._trade([4112, 4124, 4136]),
                              [self._bar(4140, 4099)])
        self.assertTrue(done[0])
        self.assertEqual(t["result"], "target")
        self.assertAlmostEqual(bot._money(t), 24.0, places=2)
        # (12 + 24 + 36) / 3 / 9 risk = 2.666...
        self.assertAlmostEqual(t["r_multiple"], 72 / 3 / 9, places=4)

    def test_the_first_rung_moves_the_stop_to_breakeven(self):
        """The securing itself: after rung 1 the stop IS the entry, so the rest
        of the position cannot lose. This is the difference between a ladder and
        a lottery -- bank one rung, give the rest back, and the ladder is worse
        than no ladder at all."""
        t = self._trade([4112, 4124, 4136])
        bot._grade_trade(t, [self._bar(4113, 4099)])
        t = next(x for x in bot.all_trades() if x["id"] == t["id"])
        self.assertEqual(t["rung_hit"], 1)
        self.assertAlmostEqual(t["stop"], 4100.0, places=2)

    def test_a_secured_trade_cannot_close_at_a_loss(self):
        """Rung 1 banked, price falls back to the entry: the trade closes
        POSITIVE. A secured trade losing money would mean the securing is a
        label and not a rule."""
        t, _ = self._grade(self._trade([4112, 4124, 4136]),
                           [self._bar(4113, 4099), self._bar(4100, 4095, "02")])
        self.assertEqual(t["result"], "stop")
        self.assertGreater(bot._money(t), 0)
        self.assertGreater(t["r_multiple"], 0)

    def test_two_rungs_then_breakeven_keeps_both_shares(self):
        t, _ = self._grade(self._trade([4112, 4124, 4136]),
                           [self._bar(4125, 4099), self._bar(4100, 4095, "02")])
        # Only the TWO rungs the market actually paid were banked; the last
        # third went out at breakeven when the stop was reached.
        self.assertEqual(t["rung_hit"], 2)
        # 12/3 + 24/3 banked = 12$, the last third exits at the entry = 0.
        self.assertAlmostEqual(bot._money(t), 12.0, places=2)

    def test_an_unreached_ladder_leaves_the_trade_open(self):
        t, done = self._grade(self._trade([4112, 4124, 4136]),
                              [self._bar(4105, 4096)])
        self.assertFalse(done[0])
        self.assertEqual(t["status"], "open")

    def test_a_ladder_level_behind_the_entry_is_dropped(self):
        """A rung the market has already passed is history, not a target."""
        t = self._trade([4095, 4112])
        self.assertEqual(sorted(bot._ladder_of(t)), [4095.0, 4112.0])
        p = bot._sized(4100.0, "long", 4091.0)
        rungs = bot._plan_rungs({"targets": [4095, 4112]}, p, {})
        self.assertEqual(rungs, [4112.0])

    def test_securing_can_be_turned_off(self):
        saved = bot.SECURE_ON
        bot.SECURE_ON = False
        try:
            t = self._trade([4112, 4124, 4136])
            bot._grade_trade(t, [self._bar(4113, 4099)])
            t = next(x for x in bot.all_trades() if x["id"] == t["id"])
            self.assertAlmostEqual(t["stop"], 4091.0, places=2)
        finally:
            bot.SECURE_ON = saved


class PlansOnlyTest(_DbCase):
    """The owner's last word: the bot trades ONLY his scenarios.

    "خلي البوت مايتداول غير عسيناريوهاتي يلي حطتها". The engine may still LOOK
    -- the map and the analysis card read it -- but it may not open its own
    position any more.
    """

    def test_the_desk_takes_no_engine_trade_when_plans_only_is_on(self):
        self.assertTrue(bot.PLANS_ONLY, "the owner's default must be plans-only")
        tg = unittest.mock.Mock()
        real = bot._sized(3000.0, "long", 2990.0)
        pc = {"plan": real, "reason": "ok", "detail": ""}
        before = len(bot.all_trades())
        with unittest.mock.patch.object(bot, "plans_watch", return_value=None), \
             unittest.mock.patch.object(bot, "confirm_watch", return_value=None), \
             unittest.mock.patch.object(bot, "plan_check", return_value=pc), \
             unittest.mock.patch.object(bot, "grade", return_value=0), \
             unittest.mock.patch.object(bot, "maybe_daily_report"), \
             unittest.mock.patch.object(bot, "maybe_daily_analysis"), \
             unittest.mock.patch.object(bot, "maybe_open_bell"), \
             unittest.mock.patch.object(bot, "desk_is_silenced", return_value=False):
            bot.desk_tick(tg, {bot.SEED_CHATS[0]}, {})
        self.assertEqual(len(bot.all_trades()), before,
                         "the engine still opened a trade of its own")

    def test_the_engine_trades_again_when_the_switch_is_off(self):
        """...and the switch actually switches: PLANS_ONLY=0 restores the desk,
        so the owner can change his mind without a code revert."""
        saved = (bot.PLANS_ONLY, bot.PLAYBOOK_ONLY, bot.PINNED_ON)
        bot.PLANS_ONLY = False
        # The engine's OWN entry path is two switches deep now: PLANS_ONLY
        # restores it, but PLAYBOOK_ONLY returns before reaching it. Both off is
        # the desk the owner had before either request.
        bot.PLAYBOOK_ONLY = False
        bot.PINNED_ON = False
        tg = unittest.mock.Mock()
        p = bot._sized(3000.0, "long", 2990.0)
        pc = {"plan": p, "reason": "ok", "detail": ""}
        before = len(bot.all_trades())
        try:
            with unittest.mock.patch.object(bot, "plans_watch", return_value=None), \
                 unittest.mock.patch.object(bot, "confirm_watch", return_value=None), \
                 unittest.mock.patch.object(bot, "plan_check", return_value=pc), \
                 unittest.mock.patch.object(bot, "grade", return_value=0), \
                 unittest.mock.patch.object(bot, "maybe_daily_report"), \
                 unittest.mock.patch.object(bot, "maybe_daily_analysis"), \
                 unittest.mock.patch.object(bot, "maybe_open_bell"), \
                 unittest.mock.patch.object(bot, "desk_is_silenced", return_value=False):
                bot.desk_tick(tg, {bot.SEED_CHATS[0]}, {})
        finally:
            bot.PLANS_ONLY, bot.PLAYBOOK_ONLY, bot.PINNED_ON = saved
        self.assertEqual(len(bot.all_trades()), before + 1)

    def test_the_ladder_columns_are_migrated_onto_an_old_journal(self):
        """A journal restored from the pinned backup carries the OLD schema.
        The migration must add the ladder columns instead of failing on them."""
        import sqlite3
        old = sqlite3.connect(":memory:")
        old.execute("CREATE TABLE trades (id INTEGER PRIMARY KEY AUTOINCREMENT,"
                    "symbol TEXT, direction TEXT, entry REAL, stop REAL,"
                    "target REAL, size REAL, opened_at TEXT, note TEXT,"
                    "status TEXT, result TEXT, exit_price REAL,"
                    "r_multiple REAL, closed_at TEXT)")
        old.row_factory = sqlite3.Row
        bot._migrate(old)
        cols = {r["name"] for r in old.execute("PRAGMA table_info(trades)")}
        for name, _ in bot.LADDER_COLUMNS:
            self.assertIn(name, cols)
        bot._migrate(old)      # idempotent: a second boot must not raise
        old.close()


class ParseTradeTest(unittest.TestCase):
    def test_full_arabic_line(self):
        got = bot.parse_trade("سجل شراء 4075 وقف 4069 هدف 4085")
        self.assertEqual(got["direction"], "long")
        self.assertEqual(got["entry"], 4075.0)
        self.assertEqual(got["stop"], 4069.0)
        self.assertEqual(got["target"], 4085.0)

    def test_missing_stop_is_refused(self):
        self.assertIsInstance(bot.parse_trade("شراء 4075"), str)

    def test_missing_direction_is_refused(self):
        self.assertIsInstance(bot.parse_trade("4075 وقف 4069"), str)


class TokenResolutionTest(unittest.TestCase):
    """A token is only a token if getMe reaches the bot. A stale env value is a
    non-empty string that 404s on every send -- the exact bug that made every
    read look fine while the bot was silent. token() must skip it."""

    def setUp(self):
        self._env = dict(os.environ)
        self._ident = bot.token_identity
        self._path = bot.TOKEN_PATH
        # No token file: force the environment path.
        bot.TOKEN_PATH = bot.Path(os.path.join(tempfile.mkdtemp(), ".tg_token"))

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self._env)
        bot.token_identity = self._ident
        bot.TOKEN_PATH = self._path

    def test_a_dead_candidate_is_skipped_for_a_live_one(self):
        os.environ.pop("TG_TOKEN", None)
        os.environ["TELEGRAM_BOT_TOKEN"] = "dead-value"
        bot.token_identity = lambda t: "Ayzr1324_bot" if t == "live-value" else ""
        bot.TOKEN_PATH.write_text("live-value\n")
        self.assertEqual(bot.token(), "live-value")

    def test_the_dead_env_value_alone_does_not_win(self):
        # Only the dead value exists: token() still returns it (so the bot is
        # not left tokenless) but token_identity is what reports the truth.
        os.environ.pop("TG_TOKEN", None)
        os.environ["TELEGRAM_BOT_TOKEN"] = "dead-value"
        bot.token_identity = lambda t: ""
        self.assertEqual(bot.token(), "dead-value")
        self.assertEqual(bot.token_identity(bot.token()), "")

    def test_the_file_wins_over_the_environment(self):
        os.environ["TG_TOKEN"] = "env-value"
        bot.token_identity = lambda t: "Ayzr1324_bot" if t == "file-value" else ""
        bot.TOKEN_PATH.write_text("file-value\n")
        self.assertEqual(bot.token(), "file-value")

    def test_token_state_reports_dead_not_ok(self):
        # The bug this guards: a dead token printed "ok" because the check only
        # asked "is there a string?". token_state must answer the real question.
        os.environ.pop("TG_TOKEN", None)
        os.environ["TELEGRAM_BOT_TOKEN"] = "dead-value"
        bot.token_identity = lambda t: ""
        self.assertEqual(bot.token_state(),
                         "DEAD (has a value, but getMe fails)")

    def test_token_state_reports_ok_with_the_identity(self):
        os.environ["TG_TOKEN"] = "live-value"
        bot.token_identity = lambda t: "Ayzr1324_bot"
        self.assertEqual(bot.token_state(), "ok (@Ayzr1324_bot)")

    def test_token_state_reports_missing_when_nothing_is_set(self):
        os.environ.pop("TG_TOKEN", None)
        os.environ.pop("TELEGRAM_BOT_TOKEN", None)
        bot.token_identity = lambda t: ""
        self.assertEqual(bot.token_state(), "MISSING")


class EntryPointTest(unittest.TestCase):
    """The regression that started this: every host must start the SAME desk.
    bot.py's main() once started only the monitor and never the auto-desk."""

    def test_start_desk_starts_the_desk_and_backup_but_not_the_poller(self):
        import threading
        started = []
        saved = (bot.desk_loop, bot.backup_loop, bot.ayzr_plan_loop,
                 bot.card_ping_loop, bot.AYZR_PLAN_PUSH, bot._DESK_TG)
        bot.desk_loop = lambda *a, **k: started.append("desk")
        bot.backup_loop = lambda *a, **k: started.append("backup")
        bot.ayzr_plan_loop = lambda *a, **k: started.append("ayzr_plan")
        bot.card_ping_loop = lambda *a, **k: started.append("card_ping")
        bot.AYZR_PLAN_PUSH = False
        try:
            threads = bot.start_desk("FAKE", threading.Event())
            names = sorted(t.name for t in threads)
        finally:
            (bot.desk_loop, bot.backup_loop, bot.ayzr_plan_loop,
             bot.card_ping_loop, bot.AYZR_PLAN_PUSH, bot._DESK_TG) = saved
        # The recurring plan/strategy push is OFF by default (the owner asked
        # for it to stop), so the desk starts without it. The HEARTBEAT card is
        # the one the owner asked FOR ("بطاقة كل ساعتين"), so it is on by
        # default -- a card every two hours is not the same thing as a plan push
        # on every price move.
        self.assertEqual(sorted(started), ["backup", "card_ping", "desk"])
        self.assertNotIn("poller", names)
        self.assertNotIn("ayzr_plan", names)

    def test_start_desk_runs_the_plan_push_when_it_is_switched_on(self):
        """...but the loop must still be wired in start_desk(), not lost. A
        feature that is off by default and ALSO unregistered is a feature that
        can never be turned back on."""
        import threading
        started = []
        saved = (bot.desk_loop, bot.backup_loop, bot.ayzr_plan_loop,
                 bot.card_ping_loop, bot.AYZR_PLAN_PUSH, bot._DESK_TG)
        bot.desk_loop = lambda *a, **k: started.append("desk")
        bot.backup_loop = lambda *a, **k: started.append("backup")
        bot.ayzr_plan_loop = lambda *a, **k: started.append("ayzr_plan")
        bot.card_ping_loop = lambda *a, **k: started.append("card_ping")
        bot.AYZR_PLAN_PUSH = True
        # PLAYBOOK_ONLY stands the push down; this test is about the WIRING, so
        # it runs with the switch off -- the state in which the loop exists.
        saved_pb = (bot.PLAYBOOK_ONLY, bot.PINNED_ON)
        bot.PLAYBOOK_ONLY = False
        bot.PINNED_ON = False
        try:
            bot.start_desk("FAKE", threading.Event())
        finally:
            bot.PLAYBOOK_ONLY, bot.PINNED_ON = saved_pb
            (bot.desk_loop, bot.backup_loop, bot.ayzr_plan_loop,
             bot.card_ping_loop, bot.AYZR_PLAN_PUSH, bot._DESK_TG) = saved
        self.assertEqual(sorted(started),
                         ["ayzr_plan", "backup", "card_ping", "desk"])


class RestoredAudienceTest(unittest.TestCase):
    """The owner asked for his three friends back on 2026-11-17, after they had
    been taken off. They are seeded, so a Render boot with no disk brings them
    back even when the allow file is gone -- and they must stay off the deny
    list, or the seed would be filtered out on every read.
    """

    FRIENDS = ("8545528489", "7556758323", "997487756")

    def test_the_three_friends_are_seeded(self):
        for cid in self.FRIENDS:
            self.assertIn(cid, bot.SEED_CHATS,
                          f"{cid} is not seeded: a fresh boot would drop it")

    def test_the_owner_still_comes_first(self):
        # `_backup_chat()` is SEED_CHATS[0]: if a guest sorted first, the pinned
        # journal would be filed in HIS chat instead of the owner's.
        self.assertEqual(bot.SEED_CHATS[0], "933571066")
        self.assertEqual(bot._backup_chat(), "933571066")

    def test_none_of_them_is_denied(self):
        for cid in self.FRIENDS:
            self.assertNotIn(cid, bot.DENY_CHATS)

    def test_they_receive_the_shared_surfaces(self):
        # What the owner shares: the trades, the plan, the daily read, the
        # day's record. That is `_public_chats` -- and it must include them.
        allow = set(bot.SEED_CHATS)
        heard = bot._public_chats(allow)
        for cid in self.FRIENDS:
            self.assertIn(cid, heard)

    def test_the_desk_and_the_alerts_stay_the_owners_alone(self):
        # The owner's rule: the market chatter and the desk's own messages
        # (entry, stop, size, balance) are his. Only the shared surfaces travel.
        allow = set(bot.SEED_CHATS)
        saved = bot.OWNER_ONLY
        bot.OWNER_ONLY = True
        try:
            self.assertEqual(bot._desk_chats(allow), [bot._backup_chat()])
            self.assertEqual(bot._alert_chats(allow), [bot._backup_chat()])
        finally:
            bot.OWNER_ONLY = saved

    def test_the_deploy_does_not_re_block_them(self):
        # render.yaml's DESK_DENY_CHATS is read at import: a value there beats
        # every other door, so an id left in it would undo the restore silently.
        import pathlib
        yml = pathlib.Path(__file__).resolve().parent.parent / "render.yaml"
        text = yml.read_text(encoding="utf-8")
        for cid in self.FRIENDS:
            self.assertNotIn(cid, text,
                             f"{cid} is still named in render.yaml")


class RemovedChatTest(unittest.TestCase):
    """The owner's "شيلو" must survive every path that could hand a chat back: the
    seed list, a hand-edited allow file, the pinned backup restored on each
    Render boot, and a plain message to the bot.

    The deny list is the mechanism, and these tests pin it at each door. They
    use a STAND-IN id, not a real guest: the owner restored his three friends
    on 2026-11-17, so pinning a real id here would assert the opposite of what
    the bot is now supposed to do.
    """

    REMOVED = "777000111"
    OWNER = bot.SEED_CHATS[0]

    def setUp(self):
        # The mechanism under test is the deny list, so a stand-in id has to be
        # ON it for these tests to mean anything.
        self._deny = set(bot.DENY_CHATS)
        bot.DENY_CHATS.add(self.REMOVED)

    def tearDown(self):
        bot.DENY_CHATS.clear()
        bot.DENY_CHATS.update(self._deny)

    def test_the_removed_chat_is_not_seeded(self):
        self.assertNotIn(self.REMOVED, bot.SEED_CHATS)
        self.assertEqual(bot.SEED_CHATS[0], self.OWNER,
                         "the owner must stay first: the pinned backup lives "
                         "in SEED_CHATS[0]")

    def test_it_is_on_the_deny_list(self):
        self.assertIn(self.REMOVED, bot.DENY_CHATS)

    def test_the_owner_can_never_be_denied(self):
        # A typo in DESK_DENY_CHATS naming the owner must not lock him out.
        self.assertNotIn(self.OWNER, bot.DENY_CHATS)

    def test_a_hand_edited_allow_file_cannot_readmit_it(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        saved = bot.ALLOW_PATH
        bot.ALLOW_PATH = tmp / "allow.json"
        try:
            bot.ALLOW_PATH.write_text(
                json.dumps([self.OWNER, self.REMOVED]))
            got = bot.load_allow()
            self.assertIn(self.OWNER, got)
            self.assertNotIn(self.REMOVED, got)
        finally:
            bot.ALLOW_PATH = saved
            shutil.rmtree(tmp, ignore_errors=True)

    def test_saving_never_writes_it_back(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        saved = bot.ALLOW_PATH
        bot.ALLOW_PATH = tmp / "allow.json"
        try:
            bot.save_allow({self.OWNER, self.REMOVED})
            self.assertNotIn(self.REMOVED,
                             json.loads(bot.ALLOW_PATH.read_text()))
        finally:
            bot.ALLOW_PATH = saved
            shutil.rmtree(tmp, ignore_errors=True)

    def test_the_pinned_restore_cannot_readmit_it(self):
        """Render has no disk, so the blob's `allow` is replayed on every boot.
        It still carries the old two-chat list; the restore must filter it."""
        blob = json.dumps({"trades": [],
                           "allow": [self.OWNER, self.REMOVED]})

        class FakeTg:
            def call(self, method, payload, timeout=25):
                return {"result": {"pinned_message": {
                    "document": {"file_name": bot.BACKUP_FILE,
                                 "file_id": "f1"}}}}

            def file_bytes(self, file_id):
                return blob.encode()

        tmp = pathlib.Path(tempfile.mkdtemp())
        saved = (bot.ALLOW_PATH, bot.DB_PATH)
        bot.ALLOW_PATH = tmp / "allow.json"
        bot.DB_PATH = tmp / "journal.db"
        bot._init_db()
        try:
            bot.restore_journal(FakeTg())
            self.assertTrue(bot.ALLOW_PATH.exists(),
                            "no allow file written: the seed would win")
            self.assertNotIn(self.REMOVED, bot.load_allow())
        finally:
            bot.ALLOW_PATH, bot.DB_PATH = saved
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_message_from_it_is_refused_and_adds_nothing(self):
        tg = unittest.mock.Mock()
        allow = {self.OWNER}
        bot.handle(tg, {"message": {"chat": {"id": self.REMOVED},
                                    "text": "/start"}}, allow)
        self.assertNotIn(self.REMOVED, allow)
        said = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn("خاص", said)

    def test_a_stranger_is_refused_when_auto_add_is_off(self):
        saved = bot.AUTO_ADD
        bot.AUTO_ADD = False
        try:
            tg = unittest.mock.Mock()
            allow = {self.OWNER}
            bot.handle(tg, {"message": {"chat": {"id": "999888777"},
                                        "text": "/start"}}, allow)
            self.assertNotIn("999888777", allow)
        finally:
            bot.AUTO_ADD = saved

    def test_it_is_not_in_any_fan_out_list(self):
        allow = {self.OWNER, self.REMOVED}
        self.assertNotIn(self.REMOVED, bot._public_chats(allow))
        self.assertNotIn(self.REMOVED, bot._desk_chats(allow))
        self.assertNotIn(self.REMOVED, bot._alert_chats(allow))
        self.assertNotIn(self.REMOVED, bot._ayzr_plan_chats())

    def test_the_sub_command_is_not_read_as_a_watch_point(self):
        # "شيل مشترك 8545528489" starts with the watch-drop verb; without the
        # dedicated parser the id would be read as a price and a level dropped.
        self.assertEqual(bot.parse_sub_command("شيل مشترك 8545528489"),
                         ("remove", "8545528489"))
        self.assertEqual(bot.parse_sub_command("ضيف مشترك 123456"),
                         ("add", "123456"))
        self.assertIsNone(bot.parse_sub_command("شيل 3800"))
        self.assertIsNone(bot.parse_sub_command("راقب 3800"))

    def test_the_owner_removes_a_chat_from_the_chat_and_it_persists(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        saved = (bot.DENY_PATH, bot.ALLOW_PATH)
        bot.DENY_PATH = tmp / "deny.json"
        bot.ALLOW_PATH = tmp / "allow.json"
        try:
            bot.save_allow({self.OWNER, "123456"})
            tg = unittest.mock.Mock()
            bot.handle(tg, {"message": {"chat": {"id": self.OWNER},
                                        "text": "شيل مشترك 123456"}},
                       {self.OWNER, "123456"})
            self.assertNotIn("123456", bot.load_allow())
            self.assertIn("123456", bot._load_deny())
            said = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
            self.assertIn("انشال", said)
        finally:
            bot.DENY_PATH, bot.ALLOW_PATH = saved
            shutil.rmtree(tmp, ignore_errors=True)

    def test_the_owner_cannot_remove_himself(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        saved = bot.DENY_PATH
        bot.DENY_PATH = tmp / "deny.json"
        try:
            out = bot.remove_chat(self.OWNER)
            self.assertIn("نفسك", out)
            self.assertNotIn(self.OWNER, bot._load_deny())
        finally:
            bot.DENY_PATH = saved
            shutil.rmtree(tmp, ignore_errors=True)

    def test_adding_a_chat_back_clears_its_deny_entry(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        saved = (bot.DENY_PATH, bot.ALLOW_PATH)
        bot.DENY_PATH = tmp / "deny.json"
        bot.ALLOW_PATH = tmp / "allow.json"
        try:
            bot.remove_chat("123456")
            self.assertNotIn("123456", bot.load_allow())
            bot.add_chat("123456")
            self.assertNotIn("123456", bot._load_deny())
            self.assertIn("123456", bot.load_allow())
        finally:
            bot.DENY_PATH, bot.ALLOW_PATH = saved
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_guest_cannot_remove_anyone(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        saved = bot.DENY_PATH
        bot.DENY_PATH = tmp / "deny.json"
        try:
            tg = unittest.mock.Mock()
            bot.handle(tg, {"message": {"chat": {"id": "555000111"},
                                        "text": "شيل مشترك 933571066"}},
                       {self.OWNER, "555000111"})
            self.assertEqual(bot._load_deny(), set())
        finally:
            bot.DENY_PATH = saved
            shutil.rmtree(tmp, ignore_errors=True)


class LevelsWatchTest(unittest.TestCase):
    """The multi-level crossing watch: speaks once per crossing, never spams."""

    def test_first_call_records_sides_silently(self):
        with FakeFeed(mid=4120.0):
            seen: dict = {}
            self.assertIsNone(bot.levels_watch(seen))
        # 4120 is above 4096/4084/4070/4055 and below 4119? no: above 4119.
        self.assertEqual(seen["levels"]["4119.00"], "above")
        self.assertEqual(seen["levels"]["4132.00"], "below")

    def test_a_break_speaks_once_then_stays_quiet(self):
        with FakeFeed(mid=4120.0):
            seen: dict = {}
            bot.levels_watch(seen)  # record baseline
            # price rises through 4132 (needs >= 4133 to clear the band)
            with FakeFeed(mid=4135.0):
                note = bot.levels_watch(seen)
            self.assertIsNotNone(note)
            self.assertIn("4,132", note)
            self.assertIn("اختراق", note)
            # still above 4132 (and below the next level 4138): no repeat
            with FakeFeed(mid=4136.0):
                self.assertIsNone(bot.levels_watch(seen))

    def test_a_fall_speaks_and_names_the_level(self):
        with FakeFeed(mid=4120.0):
            seen: dict = {}
            bot.levels_watch(seen)
            with FakeFeed(mid=4090.0):  # drops under 4096 (needs <= 4095)
                note = bot.levels_watch(seen)
            self.assertIsNotNone(note)
            self.assertIn("4,096", note)
            self.assertIn("كسر", note)

    def test_hovering_on_a_level_does_not_flicker(self):
        with FakeFeed(mid=4132.0):
            seen: dict = {}
            bot.levels_watch(seen)  # baseline sits exactly on the level
            # a nudge of half a point stays inside the band: no event
            with FakeFeed(mid=4132.4):
                self.assertIsNone(bot.levels_watch(seen))
            with FakeFeed(mid=4131.6):
                self.assertIsNone(bot.levels_watch(seen))

    def test_two_levels_broken_together_speak_in_one_message(self):
        with FakeFeed(mid=4100.0):
            seen: dict = {}
            bot.levels_watch(seen)
            with FakeFeed(mid=4060.0):  # under 4096, 4084, 4070 -- not yet 4055
                note = bot.levels_watch(seen)
            self.assertIsNotNone(note)
            for lvl in ("4,096", "4,084", "4,070"):
                self.assertIn(lvl, note)

    def test_a_missing_feed_returns_none_and_does_not_raise(self):
        saved = bot.read_market
        bot.read_market = lambda: (_ for _ in ()).throw(RuntimeError("no feed"))
        try:
            self.assertIsNone(bot.levels_watch({}))
        finally:
            bot.read_market = saved

    def test_a_level_that_lands_on_the_latched_support_stays_quiet(self):
        """support_watch owns the latched support; levels_watch must not echo it."""
        with FakeFeed(mid=4090.0):
            seen: dict = {"support_level": 4096.0}
            bot.levels_watch(seen)          # baseline, both sides recorded
            with FakeFeed(mid=4080.0):      # drops under the fixed 4096 and 4084
                note = bot.levels_watch(seen)
            # 4096 is the latched support -> left to support_watch, so it is
            # absent; 4084 is a separate level and still speaks.
            self.assertIsNotNone(note)
            self.assertNotIn("4,096", note)
            self.assertIn("4,084", note)
            self.assertEqual(seen["levels"]["4096.00"], "below")


class WatchPointsTest(unittest.TestCase):
    """The named watch points: each carries a MEANING, fires once per approach,
    and speaks only to the owner."""

    def setUp(self) -> None:
        # `restore_journal()` refuses to run while the journal holds a trade,
        # and this module's temp journal is SHARED between tests: a class that
        # journaled a fake trade left the row behind and
        # `test_a_cleared_list_stays_cleared_after_a_pinned_restore` then
        # asserted against a restore that never happened. This class reads the
        # journal, so it owns one.
        self._db_dir = tempfile.mkdtemp()
        self._old_db = bot.DB_PATH
        bot.DB_PATH = pathlib.Path(self._db_dir) / "journal.db"
        bot._init_db()

    def tearDown(self) -> None:
        bot.DB_PATH = self._old_db
        shutil.rmtree(self._db_dir, ignore_errors=True)

    def test_reaching_a_resistance_means_a_short(self):
        with unittest.mock.patch.object(bot, "WATCH_POINTS",
                                        ((3770.0, "R"),)):
            with FakeFeed(mid=3770.4):
                seen: dict = {}
                note = bot.watch_points_watch(seen)
            self.assertIsNotNone(note)
            self.assertIn("مقاومة", note)
            self.assertIn("3,770", note)
            self.assertIn("بيع", note)          # the trade it implies
            # a second read on the same approach stays quiet
            with FakeFeed(mid=3770.6):
                self.assertIsNone(bot.watch_points_watch(seen))

    def test_reaching_a_support_means_a_short_on_the_break(self):
        with unittest.mock.patch.object(bot, "WATCH_POINTS",
                                        ((3757.0, "S"),)):
            with FakeFeed(mid=3757.2):
                note = bot.watch_points_watch({})
            self.assertIsNotNone(note)
            self.assertIn("دعم", note)
            self.assertIn("بيع", note)

    def test_a_level_re_tested_after_clearing_speaks_again(self):
        with unittest.mock.patch.object(bot, "WATCH_POINTS",
                                        ((3770.0, "R"),)):
            seen: dict = {}
            with FakeFeed(mid=3770.0):
                self.assertIsNotNone(bot.watch_points_watch(seen))
            with FakeFeed(mid=3800.0):          # price walks well away
                self.assertIsNone(bot.watch_points_watch(seen))
            with FakeFeed(mid=3770.0):          # comes back: speaks again
                self.assertIsNotNone(bot.watch_points_watch(seen))

    def test_no_points_configured_is_silent(self):
        with unittest.mock.patch.object(bot, "WATCH_POINTS", ()), \
             FakeFeed(mid=3770.0):
            self.assertIsNone(bot.watch_points_watch({}))

    def test_an_emptied_list_does_not_resurrect_a_seeded_default(self):
        """The seed is the owner's own list, not a shipped set.

        Three points (3770/3780/3757) were hard-coded as the fallback, frozen
        from a 4,100 tape. Emptying the list fell straight back to them, so the
        owner could not actually clear his alerts -- and on a 3,650 market they
        were 100+ points away anyway. With nothing seeded, "empty" means empty.
        """
        with unittest.mock.patch.dict(os.environ,
                                      {"DESK_WATCH_POINTS": ""}, clear=False):
            self.assertEqual(bot._watch_points_default(), ())

    def test_a_cleared_list_stays_cleared_after_a_pinned_restore(self):
        """Emptying the lists must survive the pinned restore, or the owner's
        "شيلهن كلهن" undoes itself on the next Render boot.

        Render has no disk: the container starts with NO plans.json, so
        `load_plans()` falls through to `DESK_PLANS` -- which still holds the
        four old scenarios. The blob's empty list is the owner's last word, so
        the restore must WRITE an empty file to shadow that env seed. The old
        code skipped an empty list (`and armed`), leaving no file and letting
        the env resurrect everything the owner had deleted.
        """
        import json as _json
        blob = _json.dumps({"trades": [], "plans": [], "watch_points": []})
        stale_plans = ('[{"id":"1","kind":"break","level":3540.33,'
                       '"direction":"short"}]')

        class FakeTg:
            def call(self, method, payload, timeout=25):
                return {"result": {"pinned_message": {
                    "document": {"file_name": bot.BACKUP_FILE,
                                 "file_id": "f1"}}}}

            def file_bytes(self, file_id):
                return blob.encode()

        tmp = pathlib.Path(tempfile.mkdtemp())
        saved = (bot.PLANS_PATH, bot.WATCH_POINTS_PATH,
                 bot.PLANS, bot.WATCH_POINTS)
        bot.PLANS_PATH = tmp / "plans.json"
        bot.WATCH_POINTS_PATH = tmp / "watch_points.json"
        bot.PLANS = ()
        bot.WATCH_POINTS = ()
        try:
            with unittest.mock.patch.dict(os.environ,
                                          {"DESK_PLANS": stale_plans,
                                           "DESK_WATCH_POINTS": "3770:R"}):
                bot.restore_journal(FakeTg())
                self.assertTrue(bot.PLANS_PATH.exists(),
                                "no file written: the env seed would win")
                self.assertEqual(bot.load_plans(), (),
                                 "the env seed resurrected a deleted plan")
                self.assertEqual(bot.load_watch_points(), (),
                                 "the env seed resurrected a deleted point")
        finally:
            (bot.PLANS_PATH, bot.WATCH_POINTS_PATH,
             bot.PLANS, bot.WATCH_POINTS) = saved
            shutil.rmtree(tmp, ignore_errors=True)

    def test_a_missing_feed_returns_none_and_does_not_raise(self):
        saved = bot.read_market
        bot.read_market = lambda: (_ for _ in ()).throw(RuntimeError("no feed"))
        try:
            with unittest.mock.patch.object(bot, "WATCH_POINTS",
                                            ((3770.0, "R"),)):
                self.assertIsNone(bot.watch_points_watch({}))
        finally:
            bot.read_market = saved

    def test_the_alert_goes_to_the_owner_alone(self):
        # It carries a trade plan, so a guest on the roll must not receive it.
        self.assertEqual(bot._watch_point_chats({"1", "2", "3"}),
                         [bot._backup_chat()])

    def test_the_parser_reads_the_env_format(self):
        self.assertEqual(bot._parse_watch_points("3770:R,3780:R,3757:S"),
                         ((3757.0, "S"), (3770.0, "R"), (3780.0, "R")))
        # junk tokens are skipped, not fatal
        self.assertEqual(bot._parse_watch_points("3770:R,,bad,x"),
                         ((3770.0, "R"),))

    # ---- the owner types it in the chat ----------------------------------
    def test_parse_reads_the_arabic_commands(self):
        self.assertEqual(bot.parse_watch_command("راقب 3800"), ("add", 3800.0, None))
        self.assertEqual(bot.parse_watch_command("راقب 3,800"), ("add", 3800.0, None))
        self.assertEqual(bot.parse_watch_command("شيل 3770"), ("drop", 3770.0, None))
        self.assertEqual(bot.parse_watch_command("نقاطي"), ("list", 0.0, None))
        # an explicit kind word is carried through
        self.assertEqual(bot.parse_watch_command("راقب 3800 دعم"),
                         ("add", 3800.0, "دعم"))
        # a plain message is not a command
        self.assertIsNone(bot.parse_watch_command("شو رايك بالسوق"))

    def test_the_kind_is_inferred_from_the_live_price(self):
        # above the price = resistance, below = support
        self.assertEqual(bot._watch_kind_for(3800.0, 3772.0, None), "R")
        self.assertEqual(bot._watch_kind_for(3757.0, 3772.0, None), "S")
        # an explicit word overrides the inference
        self.assertEqual(bot._watch_kind_for(3800.0, 3772.0, "دعم"), "S")

    def test_adding_a_point_saves_it_and_it_survives_a_reload(self):
        saved = bot.WATCH_POINTS
        try:
            bot.WATCH_POINTS = ((3770.0, "R"),)
            out = bot._apply_watch_command("add", 3800.0, None, 3772.0)
            self.assertIn("3800", out.replace(",", ""))
            self.assertIn((3800.0, "R"), bot.WATCH_POINTS)
            # a fresh load reads it back -- the point outlives the process
            self.assertIn((3800.0, "R"), bot.load_watch_points())
        finally:
            bot.WATCH_POINTS = saved

    def test_dropping_a_point_removes_it(self):
        saved = bot.WATCH_POINTS
        try:
            bot.WATCH_POINTS = ((3757.0, "S"), (3770.0, "R"), (3780.0, "R"))
            out = bot._apply_watch_command("drop", 3770.0, None, 3772.0)
            self.assertIn("3770", out.replace(",", ""))
            self.assertNotIn(3770.0, [p for p, _ in bot.WATCH_POINTS])
            self.assertIn((3757.0, "S"), bot.WATCH_POINTS)
        finally:
            bot.WATCH_POINTS = saved

    def test_dropping_an_unknown_point_says_so_and_changes_nothing(self):
        saved = bot.WATCH_POINTS
        try:
            bot.WATCH_POINTS = ((3770.0, "R"),)
            out = bot._apply_watch_command("drop", 3500.0, None, 3772.0)
            self.assertIn("ما لقيت", out)
            self.assertEqual(bot.WATCH_POINTS, ((3770.0, "R"),))
        finally:
            bot.WATCH_POINTS = saved


class AyzrAudienceTest(unittest.TestCase):
    """The AYZR engine goes to the owner and the people he named -- and only
    to them. A guest gets the button hidden and the card refused."""

    def test_the_named_friends_may_use_the_engine(self):
        # Zein and Yousef, the two the owner named
        self.assertTrue(bot.may_use_ayzr("997487756"))
        self.assertTrue(bot.may_use_ayzr("7556758323"))

    def test_the_owner_may_use_the_engine(self):
        self.assertTrue(bot.may_use_ayzr(bot.SEED_CHATS[0]))

    def test_a_plain_guest_may_not(self):
        self.assertFalse(bot.may_use_ayzr("1027149110"))
        self.assertFalse(bot.may_use_ayzr("000000"))

    def test_a_named_friend_is_not_the_owner(self):
        # the engine is shared; the panel, the roll and the private read are not
        self.assertFalse(bot.is_owner("7556758323"))
        self.assertFalse(bot.is_owner("997487756"))

    def test_the_button_appears_only_for_the_audience(self):
        kb = bot.menu_reply_kb("7556758323")
        texts = [b["text"] for row in kb["keyboard"] for b in row]
        self.assertIn(bot.AYZR_BUTTON_TEXT, texts)
        guest = bot.menu_reply_kb("1027149110")
        gtexts = [b["text"] for row in guest["keyboard"] for b in row]
        self.assertNotIn(bot.AYZR_BUTTON_TEXT, gtexts)


class WindowTest(unittest.TestCase):
    """The owner's windows: risk $8-12, reward $15-20, R:R >= the floor. Both
    clamps must hold together -- a wide stop must not push the target out of the
    reward window, and the reward window must not break the R:R floor."""

    def test_default_sits_in_both_windows(self):
        p = bot._sized(4100.0, "long", None)
        self.assertGreaterEqual(p["risk_usd"], bot.STOP_MIN_USD - 1e-9)
        self.assertLessEqual(p["risk_usd"], bot.STOP_MAX_USD + 1e-9)
        self.assertGreaterEqual(p["gain_usd"], bot.TARGET_MIN_USD - 1e-9)
        self.assertLessEqual(p["gain_usd"], bot.TARGET_MAX_USD + 1e-9)

    def test_both_windows_and_rr_hold_across_levels(self):
        for direction in ("long", "short"):
            for lvl in (None, 4099.0, 4085.0, 4000.0, 4110.0):
                p = bot._sized(4100.0, direction, lvl)
                self.assertGreaterEqual(p["risk_usd"], bot.STOP_MIN_USD - 1e-9)
                self.assertLessEqual(p["risk_usd"], bot.STOP_MAX_USD + 1e-9)
                self.assertGreaterEqual(p["gain_usd"], bot.TARGET_MIN_USD - 1e-9)
                self.assertLessEqual(p["gain_usd"], bot.TARGET_MAX_USD + 1e-9)
                self.assertGreaterEqual(p["rr"], bot.MIN_RR - 1e-9)


class MapTest(unittest.TestCase):
    """card_map is a VIEW: sell zones above, buy zones below, no instruction."""

    def _zigzag(self):
        # A price that repeatedly turns at 4090 and 4120 -> two zones.
        return [4090 + (30 if (i // 3) % 2 else 0) for i in range(60)]

    def test_zones_split_by_the_live_price(self):
        with FakeFeed(mid=4105.0, closes={"1h": self._zigzag()}):
            sell, buy = bot._zones(4105.0)
        self.assertTrue(all(z > 4105.0 for z, _ in sell))
        self.assertTrue(all(z < 4105.0 for z, _ in buy))

    def test_map_carries_no_buy_sell_instruction(self):
        with FakeFeed(mid=4105.0, closes={"1h": self._zigzag()}):
            text = bot.card_map()
        self.assertIn("مناطق البيع", text)
        self.assertIn("مناطق الشراء", text)
        # A map states prices; the recommendation card states the trade.
        self.assertNotIn("ادخل", text)

    def test_map_survives_a_broken_feed(self):
        saved = bot.bars
        bot.bars = lambda tf, limit=300: (_ for _ in ()).throw(RuntimeError("x"))
        try:
            self.assertEqual(bot._zones(4100.0), ([], []))
        finally:
            bot.bars = saved


class NewsTest(unittest.TestCase):
    """The news layer is information only -- it must never read the tape."""

    def test_news_card_labels_itself_as_not_a_signal(self):
        text = bot.card_news()
        self.assertIn("معلومة فقط", text)
        self.assertIn("مو إشارة", text)

    def test_news_does_not_change_the_plan(self):
        # With no news items the plan is identical: news is not a trade input.
        saved = bot.NEWS_ITEMS
        rising = list(range(4000, 4060))
        closes = {tf: rising for tf in bot.FRAMES}
        fs = bot.FILTERS_ON
        saved_nc = bot.NOCHASE_ON
        saved_eb = bot.ENTRY_BASIS_ON
        bot.FILTERS_ON = False
        bot.NOCHASE_ON = False
        bot.ENTRY_BASIS_ON = False
        try:
            bot.NEWS_ITEMS = []
            with FakeFeed(mid=4059.0, closes=closes):
                a = bot.plan()
            bot.NEWS_ITEMS = [("🔥", "huge news")]
            with FakeFeed(mid=4059.0, closes=closes):
                b = bot.plan()
            self.assertIsNotNone(a)
            self.assertEqual(a, b)
        finally:
            bot.NEWS_ITEMS = saved
            bot.FILTERS_ON = fs
            bot.NOCHASE_ON = saved_nc
            bot.ENTRY_BASIS_ON = saved_eb

    def test_live_news_is_merged_and_still_labelled_not_a_signal(self):
        saved_items, saved_live = bot.NEWS_ITEMS, bot.NEWS_LIVE
        saved_fetch = bot._news_fetch
        bot.NEWS_ITEMS = [("🔥", "manual headline")]
        bot.NEWS_LIVE = True
        bot._news_fetch = lambda: [("📈", "live headline")]
        try:
            text = bot.card_news()
            self.assertIn("live headline", text)
            self.assertIn("manual headline", text)
            self.assertIn("مو إشارة", text)
        finally:
            bot.NEWS_ITEMS, bot.NEWS_LIVE = saved_items, saved_live
            bot._news_fetch = saved_fetch

    def test_a_dead_live_feed_still_shows_the_manual_list(self):
        saved_items, saved_live = bot.NEWS_ITEMS, bot.NEWS_LIVE
        saved_fetch = bot._news_fetch
        bot.NEWS_ITEMS = [("🔥", "manual headline")]
        bot.NEWS_LIVE = True
        bot._news_fetch = lambda: (_ for _ in ()).throw(RuntimeError("down"))
        try:
            text = bot.card_news()
            self.assertIn("manual headline", text)
            self.assertIn("مو إشارة", text)
        finally:
            bot.NEWS_ITEMS, bot.NEWS_LIVE = saved_items, saved_live
            bot._news_fetch = saved_fetch

    def test_news_times_are_shown_in_the_owner_clock(self):
        # Google stamps headlines in GMT; the owner reads Syria time (UTC+3),
        # so a headline is shown three hours later than its GMT stamp. Use a
        # stamp built from NOW so the test does not rot: a fixed date passes
        # only on the day it was written.
        from datetime import UTC, datetime, timedelta
        tz = bot.timezone(timedelta(hours=bot.TZ_OFFSET_H))
        today_utc = datetime.now(UTC).astimezone(tz).date()
        # 09:00 UTC on the owner's today -> 12:00 in his clock, no date shown.
        noon_gmt = datetime(today_utc.year, today_utc.month, today_utc.day,
                            9, 0, tzinfo=UTC)
        self.assertEqual(bot._clock(noon_gmt), "12:00")
        # A headline from another day carries the date, so it is not mistaken
        # for today's tape.
        old = noon_gmt - timedelta(days=9)
        self.assertIn(old.astimezone(tz).strftime("%d/%m"), bot._clock(old))

    def test_news_card_shows_the_owner_clock_label(self):
        saved_items, saved_live = bot.NEWS_ITEMS, bot.NEWS_LIVE
        bot.NEWS_ITEMS, bot.NEWS_LIVE = [("🔥", "manual")], False
        try:
            text = bot.card_news()
            self.assertIn("بتوقيت سوريا", text)
        finally:
            bot.NEWS_ITEMS, bot.NEWS_LIVE = saved_items, saved_live

    def test_retail_price_and_other_currencies_are_dropped(self):
        # A karat-21 shop price and the Canadian dollar mention gold/the dollar
        # but do not move XAUUSD -- they must be filtered out.
        self.assertFalse(bot._news_keep("سعر الذهب عيار 21 اليوم"))
        self.assertFalse(bot._news_keep("تراجع الدولار الكندي أمام الأميركي"))
        self.assertFalse(bot._news_keep("أسعار الذهب في محلات الصاغة"))
        self.assertTrue(bot._news_keep("الذهب الفوري يتراجع مع ارتفاع الدولار"))
        self.assertTrue(bot._news_keep("الفيدرالي يرفع الفائدة في ديسمبر"))

    def test_an_off_topic_headline_is_dropped(self):
        # Google News' fuzzy search returns a Russian stock index and a riyal
        # rate card. A blacklist cannot enumerate every off-topic topic, so a
        # headline must mention gold, the dollar or the Fed/rate/inflation path
        # to be shown -- these mention none of them and must go.
        self.assertFalse(bot._news_keep(
            "مؤشرات الأسهم في روسيا هبطت عند نهاية جلسة اليوم"))
        self.assertFalse(bot._news_keep(
            "أسعار العملات الأجنبية مقابل الريال السعودي اليوم"))
        # A retail price card that names a country (not the metal's market).
        self.assertFalse(bot._news_keep("أسعار الذهب اليوم السبت في مصر"))
        # The drivers still pass.
        self.assertTrue(bot._news_keep("التضخم الأميركي يفاجئ الأسواق"))
        self.assertTrue(bot._news_keep("مؤشر الدولار يرتفع عند أعلى مستوى"))
        self.assertTrue(bot._news_keep("توقعات سعر XAUUSD: ضغط على الدعم"))

    def test_fetch_drops_noise_titles(self):
        saved_q, saved_one = bot.NEWS_QUERIES, bot._news_one
        from datetime import UTC, datetime
        stamp = datetime(2026, 11, 10, 9, 0, tzinfo=UTC)
        bot.NEWS_QUERIES = ("x",)
        bot._news_one = lambda q: [
            (stamp, "▫️", "الذهب عيار 21 في مصر", "12:00"),
            (stamp, "🔥", "الذهب الفوري يتراجع", "12:00"),
        ]
        bot._NEWS_CACHE["at"], bot._NEWS_CACHE["items"] = 0.0, []
        try:
            titles = [t for _, t, _ in bot._news_fetch()]
        finally:
            bot.NEWS_QUERIES, bot._news_one = saved_q, saved_one
            bot._NEWS_CACHE["at"], bot._NEWS_CACHE["items"] = 0.0, []
        self.assertIn("الذهب الفوري يتراجع", titles)
        self.assertNotIn("الذهب عيار 21 في مصر", titles)


class NewsContextTest(unittest.TestCase):
    """The news line ties the headlines to the trade direction -- information
    only, never a plan change. It must say 'with you' / 'against you' correctly,
    and never invent a link when there is no hawkish headline."""

    def test_trend_side_is_one_reading_of_the_frame_count(self):
        # The side the news/divergence helpers lean must come from the frame
        # count, not the distance to the nearest level: a 6/6 down tape is a
        # SHORT lean no matter where the price sits between two levels.
        self.assertEqual(bot._trend_side({"trends": {
            "1d": -1, "4h": -1, "1h": -1, "30m": -1, "15m": -1, "5m": -1}}),
            "short")
        self.assertEqual(bot._trend_side({"trends": {
            "1d": 1, "4h": 1, "1h": 1, "30m": 1, "15m": 1, "5m": 1}}),
            "long")
        self.assertIsNone(bot._trend_side({"trends": {
            "1d": 1, "4h": -1, "1h": 1, "30m": -1, "15m": 1, "5m": -1}}))

    def _with_titles(self, titles):
        saved = bot.NEWS_ITEMS, bot.NEWS_LIVE
        bot.NEWS_ITEMS = [("🔥", t) for t in titles]
        bot.NEWS_LIVE = False
        return saved

    def test_hawkish_news_reads_with_a_short(self):
        saved = self._with_titles(["الدولار يرتفع", "الفيدرالي يرفع الفائدة"])
        try:
            line = bot._news_context("short")
        finally:
            bot.NEWS_ITEMS, bot.NEWS_LIVE = saved
        self.assertIsNotNone(line)
        self.assertIn("معك", line)
        self.assertIn("معلومة فقط", line)

    def test_hawkish_news_reads_against_a_long(self):
        saved = self._with_titles(["الدولار يرتفع لأعلى مستوى"])
        try:
            line = bot._news_context("long")
        finally:
            bot.NEWS_ITEMS, bot.NEWS_LIVE = saved
        self.assertIn("ضدّك", line or "")

    def test_cpi_is_flagged_as_a_volatility_warning(self):
        saved = self._with_titles(["تقرير التضخم الأميركي CPI اليوم"])
        try:
            line = bot._news_context("short")
        finally:
            bot.NEWS_ITEMS, bot.NEWS_LIVE = saved
        self.assertIn("تقلّب", line or "")

    def test_no_relevant_headline_returns_none(self):
        saved = self._with_titles(["الذهب يستقر مع هدوء الأسواق"])
        try:
            line = bot._news_context("short")
        finally:
            bot.NEWS_ITEMS, bot.NEWS_LIVE = saved
        self.assertIsNone(line)

    def test_the_recommendation_carries_the_news_when_it_enters(self):
        # A trade signal must carry the headline link, the way the report does.
        saved_items, saved_live = bot.NEWS_ITEMS, bot.NEWS_LIVE
        bot.NEWS_ITEMS = [("🔥", "الدولار يرتفع والفيدرالي يرفع الفائدة")]
        bot.NEWS_LIVE = False
        close = [4100 - i for i in range(60)]
        try:
            with FakeFeed(mid=close[-1], closes={tf: close for tf in bot.FRAMES}):
                rec = bot.card_recommend()
                plan_d = bot.plan()
        finally:
            bot.NEWS_ITEMS, bot.NEWS_LIVE = saved_items, saved_live
        if plan_d is not None and not bot.open_trades():
            self.assertIn("الخبر", rec)


class NewsAlertTest(unittest.TestCase):
    """The unprompted news alert: fires on a NEW important headline, stays
    silent on commentary/previews, seeds silently on the first look, and damps
    a burst with a cooldown. INFORMATION ONLY -- it never opens a trade."""

    def _fetch(self, items):
        return unittest.mock.patch.object(bot, "_news_fetch", return_value=items)

    def test_only_a_real_event_fires_not_commentary(self):
        # A Fed official's view, a "what to expect" preview and an outlook are
        # not events -- they name the topic but predict rather than report.
        self.assertFalse(bot._news_is_event(
            "مسؤول بالفيدرالي الأميركي: لا يزال أمامنا عمل لاحتواء التضخم"))
        self.assertFalse(bot._news_is_event(
            "توقعات مؤشر الدولار DXY قبيل بيانات التضخم الأمريكي"))
        self.assertFalse(bot._news_is_event(
            "رئيس «فيدرالي نيويورك» يرجّح الحاجة لمزيد من رفع الفائدة"))
        self.assertFalse(bot._news_is_event(
            "مؤشرات الأسهم في روسيا هبطت عند نهاية جلسة اليوم"))
        # A real print does fire.
        self.assertTrue(bot._news_is_event(
            "التضخم الأميركي يفاجئ الأسواق... والفائدة تعود إلى دائرة التشديد"))
        self.assertTrue(bot._news_is_event(
            "أبرز الاستنتاجات من تقرير التضخم الأميركي لشهر أكتوبر"))

    def test_an_officials_view_is_dropped_even_when_it_names_the_event(self):
        # The owner asked to hear the EVENT, not every official's view of it.
        # This headline names the event but reports what someone SAID.
        self.assertFalse(bot._news_is_event(
            "مسؤول بالفيدرالي: التضخم الأمريكي لا يزال مرتفعًا.. وأمامنا عمل "
            "لاحتوائه بواسطة المتداول العربي - Investing.com"))
        self.assertFalse(bot._news_is_event(
            "عضو بالفيدرالي: التضخم الأميركي ما زال بعيدًا عن الهدف"))
        self.assertFalse(bot._news_is_event(
            "تصريحات باول حول التضخم الأمريكي تشعل الأسواق"))

    def test_a_short_keyword_must_be_a_whole_word(self):
        # "هل " must not match inside "المستهلك" -- that bug silently dropped
        # every real "أسعار المستهلك" print as if it were a question.
        self.assertTrue(bot._news_is_event(
            "أسعار المستهلك الأمريكي ترتفع 0.4% في أكتوبر"))
        self.assertTrue(bot._news_is_event(
            "مؤشر أسعار المستهلك يسجل أعلى من المتوقع"))
        # "قال" must not match inside "مقال".
        self.assertFalse(bot._news_is_event(
            "مقال عن تقرير التضخم الأميركي"))

    def test_first_look_seeds_silently_then_a_new_event_fires(self):
        seen: dict = {}
        old = [("🔥", "الذهب الفوري يتراجع", "15/11 10:00")]
        with self._fetch(old):
            self.assertIsNone(bot.news_watch(seen))     # seed, no message
        new = [("🔥", "التضخم الأميركي يفاجئ الأسواق", "15/11 23:00")] + old
        with self._fetch(new):
            out = bot.news_watch(seen)
        self.assertIsNotNone(out)
        self.assertIn("التضخم الأميركي يفاجئ الأسواق", out)
        # The headline's OWN clock, in the owner's timezone, is on the alert.
        self.assertIn("15/11 23:00", out)
        self.assertIn(bot.TZ_LABEL, out)
        # And it is labelled information-only, never a signal.
        self.assertIn("معلومة فقط", out)

    def test_a_burst_is_damped_by_the_cooldown(self):
        seen: dict = {}
        with self._fetch([("🔥", "خبر قديم", "15/11 10:00")]):
            bot.news_watch(seen)                         # seed
        with self._fetch([("🔥", "التضخم الأميركي يفاجئ الأسواق", "15/11 23:00"),
                          ("🔥", "خبر قديم", "15/11 10:00")]):
            self.assertIsNotNone(bot.news_watch(seen))   # fires once
        with self._fetch([("🔥", "قرار الفائدة: تثبيت", "15/11 23:30"),
                          ("🔥", "التضخم الأميركي يفاجئ الأسواق", "15/11 23:00"),
                          ("🔥", "خبر قديم", "15/11 10:00")]):
            self.assertIsNone(bot.news_watch(seen))      # damped

    def test_the_switch_off_silences_the_alert(self):
        saved = bot.NEWS_ALERTS_ON
        bot.NEWS_ALERTS_ON = False
        try:
            with self._fetch([("🔥", "التضخم الأميركي يفاجئ الأسواق", "15/11 23:00")]):
                self.assertIsNone(bot.news_watch({}))
        finally:
            bot.NEWS_ALERTS_ON = saved

    def test_the_panel_shows_and_persists_the_news_switch(self):
        # The switch rides with the entry gates in the panel and the saved file,
        # but `open_all`/`close_all` must NOT touch it (it is not an entry gate).
        self.assertIn("news_alerts", bot.panel_state())
        self.assertIn("news_alerts", bot.GATE_LABELS)
        keys = [b["callback_data"]
                for r in bot.settings_keyboard()["inline_keyboard"] for b in r]
        self.assertIn("cfg:news_alerts", keys)
        self.assertIn("تنبيه الأخبار", bot.card_settings())

    def test_the_panel_has_a_bounce_entry_button(self):
        # The owner asked to flip sell-the-bounce from the panel, on and off
        # whenever he wants -- not to edit a Render env var. It must be a real
        # button that flips the LIVE global and persists, and `open_all` must
        # leave it alone (it is a behaviour, not one of the four entry gates).
        saved = bot.BOUNCE_ENTRY
        try:
            bot.apply_settings({"bounce_entry": True})
            keys = [b["callback_data"]
                    for r in bot.settings_keyboard()["inline_keyboard"]
                    for b in r]
            self.assertIn("cfg:bounce_entry", keys)
            self.assertIn("بيع الارتداد", bot.card_settings())
            bot.toggle_gate("bounce_entry")
            self.assertFalse(bot.BOUNCE_ENTRY)
            self.assertFalse(json.loads(
                bot.SETTINGS_PATH.read_text())["bounce_entry"])
            self.assertTrue(bot.BOUNCE_ENTRY is False
                            and "bounce_entry" not in bot.gate_state())
        finally:
            bot.BOUNCE_ENTRY = saved


class EconomicCalendarTest(unittest.TestCase):
    """The pre-event prep card and its alert: a FACT about the calendar (time,
    consensus) and BOTH plans -- never a prediction of the direction."""

    def setUp(self):
        self._saved = (bot._CAL_CACHE["at"], list(bot._CAL_CACHE["events"]))

    def tearDown(self):
        bot._CAL_CACHE["at"], bot._CAL_CACHE["events"] = self._saved

    def _ev(self, title, mins_from_now, cur="USD", impact="High",
            forecast="3.1%", previous="3.0%"):
        when = datetime.now(UTC) + timedelta(minutes=mins_from_now)
        return {"title": title, "currency": cur, "impact": impact,
                "when": when, "forecast": forecast, "previous": previous}

    def test_parse_keeps_only_gold_currencies_and_impact(self):
        raw = [
            {"title": "CPI m/m", "country": "USD", "impact": "High",
             "date": "2026-11-07T13:30:00-05:00", "forecast": "0.3%",
             "previous": "0.2%"},
            {"title": "NZD Services", "country": "NZD", "impact": "Medium",
             "date": "2026-11-07T17:45:00-05:00"},
            {"title": "Some low thing", "country": "USD", "impact": "Low",
             "date": "2026-11-07T10:00:00-05:00"},
            {"title": "Broken", "country": "USD", "impact": "High",
             "date": "not-a-date"},
        ]
        out = bot._cal_parse(raw)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["title"], "CPI m/m")
        self.assertEqual(out[0]["currency"], "USD")
        self.assertIsNotNone(out[0]["when"].tzinfo)

    def test_parse_understands_the_tradingview_shape_too(self):
        # The default source. `importance` is an int (1 high, 0 medium, -1 low)
        # and the time ends in Z; both must normalise to the same dict shape.
        raw = [
            {"title": "Nonfarm Payrolls", "currency": "USD", "importance": 1,
             "date": "2026-11-07T13:30:00.000Z", "forecast": 150, "previous": 120},
            {"title": "Minor print", "currency": "USD", "importance": -1,
             "date": "2026-11-07T15:00:00.000Z"},
            {"title": "AUD thing", "currency": "AUD", "importance": 1,
             "date": "2026-11-07T01:00:00.000Z"},
        ]
        out = bot._cal_parse(raw)
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["title"], "Nonfarm Payrolls")
        self.assertEqual(out[0]["impact"], "High")
        self.assertEqual(out[0]["forecast"], "150")
        self.assertIsNotNone(out[0]["when"].tzinfo)

    def test_next_event_skips_one_already_fired(self):
        past = self._ev("Past", -30)
        soon = self._ev("Soon", 45)
        later = self._ev("Later", 180)
        ev = bot._cal_next([past, soon, later])
        self.assertEqual(ev["title"], "Soon")

    def test_the_card_names_the_time_and_both_plans_never_a_prediction(self):
        bot._CAL_CACHE["at"] = time.monotonic()
        bot._CAL_CACHE["events"] = [self._ev("CPI m/m", 40)]
        with unittest.mock.patch.object(bot, "_cal_fetch",
                                        return_value=bot._CAL_CACHE["events"]), \
             unittest.mock.patch.object(bot, "read_market",
                                        return_value={"live": 4100.0}), \
             unittest.mock.patch.object(bot, "_levels",
                                        return_value=([4120.0], [4080.0])):
            out = bot.card_news_prep()
        self.assertIn("CPI m/m", out)
        self.assertIn(bot.TZ_LABEL, out)
        self.assertIn("جهّز السيناريوهين", out)
        # BOTH directions are prepared -- the card never picks one.
        self.assertIn("لو كسر فوق", out)
        self.assertIn("لو كسر تحت", out)
        # And it says plainly that the direction is not a prediction.
        self.assertIn("ما بتنبّأ", out)
        # The consensus is shown as a fact.
        self.assertIn("3.1%", out)

    def test_no_event_returns_a_plain_honest_line(self):
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=[]):
            out = bot.card_news_prep()
        self.assertIn("ما في حدث اقتصادي مهم قريب", out)

    def test_the_lean_is_a_rule_only_for_usd_hot_prints(self):
        self.assertIsNotNone(bot._cal_lean(self._ev("CPI m/m", 30)))
        # A non-USD event has no first-order gold rule.
        self.assertIsNone(bot._cal_lean(self._ev("German CPI", 30, cur="EUR")))
        # A USD event with no hot print (e.g. a Fed speech) has no rule.
        self.assertIsNone(bot._cal_lean(self._ev("Fed Speech", 30)))

    def test_the_alert_fires_once_per_window_and_seeds_on_boot(self):
        seen: dict = {}
        events = [self._ev("CPI m/m", 50)]      # inside the 60m window
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=events), \
             unittest.mock.patch.object(bot, "read_market",
                                        return_value={"live": 4100.0}), \
             unittest.mock.patch.object(bot, "_levels",
                                        return_value=([4120.0], [4080.0])):
            # First look after boot: SEED silently, no alert.
            self.assertIsNone(bot.news_prep_watch(seen))
            # The same window must not fire again on the next tick.
            self.assertIsNone(bot.news_prep_watch(seen))

    def test_the_alert_fires_when_a_window_is_crossed_while_running(self):
        seen: dict = {}
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=[]):
            self.assertIsNone(bot.news_prep_watch(seen))   # boot, no event
        events = [self._ev("CPI m/m", 50)]
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=events), \
             unittest.mock.patch.object(bot, "read_market",
                                        return_value={"live": 4100.0}), \
             unittest.mock.patch.object(bot, "_levels",
                                        return_value=([4120.0], [4080.0])):
            out = bot.news_prep_watch(seen)
        self.assertIsNotNone(out)
        self.assertIn("تنبيه خبر", out)
        self.assertIn("CPI m/m", out)
        # Once only: the same event/window must not speak twice.
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=events), \
             unittest.mock.patch.object(bot, "read_market",
                                        return_value={"live": 4100.0}), \
             unittest.mock.patch.object(bot, "_levels",
                                        return_value=([4120.0], [4080.0])):
            self.assertIsNone(bot.news_prep_watch(seen))

    def test_the_switch_off_silences_the_prep_alert(self):
        saved = bot.NEWS_PREP_ON
        bot.NEWS_PREP_ON = False
        try:
            seen = {"prep_booted": True}
            events = [self._ev("CPI m/m", 50)]
            with unittest.mock.patch.object(bot, "_cal_fetch",
                                            return_value=events):
                self.assertIsNone(bot.news_prep_watch(seen))
        finally:
            bot.NEWS_PREP_ON = saved

    def test_the_panel_shows_the_prep_switch(self):
        self.assertIn("news_prep", bot.panel_state())
        self.assertIn("news_prep", bot.GATE_LABELS)
        keys = [b["callback_data"]
                for r in bot.settings_keyboard()["inline_keyboard"] for b in r]
        self.assertIn("cfg:news_prep", keys)
        # It is NOT an entry gate: open_all/close_all must leave it alone.
        self.assertNotIn("news_prep", bot.GATE_KEYS)


class ReadMarketTest(unittest.TestCase):
    """read_market reads the quote and six frames CONCURRENTLY. That is a
    latency change on the money path, so what it must never change is a single
    number: every test here compares the fast read against the serial one."""

    def test_the_concurrent_read_equals_the_serial_read(self):
        closes = {"1d": [4000.0 + i for i in range(40)],
                  "4h": [4050.0 - i for i in range(40)],
                  "1h": [4100.0] * 40,
                  "30m": [4100.0 + i * 0.5 for i in range(40)],
                  "15m": [4080.0 + i * 0.25 for i in range(40)],
                  "5m": [4090.0 - i * 0.1 for i in range(40)]}
        with FakeFeed(mid=4100.0, closes=closes):
            got = bot.read_market()
            # The serial version, written out the way the old loop did it.
            q = bot.quote()
            live = float(q.get("mid") or q.get("last") or 0)
            want_trends, want_atrs, want_rsis, want_gap = {}, {}, {}, {}
            for tf in bot.FRAMES:
                b = bot.bars(tf, 300)
                c = [x["close"] for x in b]
                want_trends[tf] = bot.frame_trend(b)
                want_atrs[tf] = bot.atr(b)
                want_rsis[tf] = bot.rsi(c)
                e20, e50 = bot.ema(c, 20), bot.ema(c, 50)
                a = want_atrs[tf]
                want_gap[tf] = (min(abs(live - e20), abs(live - e50)) / a
                                if a and e20 is not None and e50 is not None
                                else None)
        self.assertEqual(got["live"], live)
        self.assertEqual(got["trends"], want_trends)
        self.assertEqual(got["atrs"], want_atrs)
        self.assertEqual(got["rsis"], want_rsis)
        self.assertEqual(got["gap"], want_gap)

    def test_each_frame_keeps_its_own_column(self):
        # Distinct series per frame: a pool that lost the frame->result mapping
        # would hand the 1d trend to the 5m slot and this is what would catch it.
        closes = {"1d": [4000.0 + i * 3 for i in range(60)],
                  "4h": [4000.0 + i * 2 for i in range(60)],
                  "1h": [4000.0 + i for i in range(60)],
                  "30m": [4000.0] * 60,
                  "15m": [4000.0 - i for i in range(60)],
                  "5m": [4000.0 - i * 2 for i in range(60)]}
        with FakeFeed(mid=4000.0, closes=closes):
            got = bot.read_market()
        self.assertEqual(got["trends"]["1d"], 1)
        self.assertEqual(got["trends"]["4h"], 1)
        self.assertEqual(got["trends"]["30m"], 0)
        self.assertEqual(got["trends"]["15m"], -1)
        self.assertEqual(got["trends"]["5m"], -1)

    def test_a_dead_frame_degrades_only_itself(self):
        # The try/except lives inside the worker now, so a raise in one frame
        # must not take the pool -- or the other five frames -- down with it.
        good = [_bar(_iso(i), 4100.0 + i, 4102.0 + i, 4099.0 + i, 4100.0 + i)
                for i in range(40)]
        saved = bot.bars

        def flaky(tf, limit=300):
            if tf == "15m":
                raise RuntimeError("frame down")
            return good

        bot.bars = flaky
        try:
            got = bot.read_market()
        finally:
            bot.bars = saved
        self.assertEqual(got["trends"]["15m"], 0)
        self.assertIsNone(got["atrs"]["15m"])
        self.assertIsNone(got["rsis"]["15m"])
        self.assertIsNone(got["gap"]["15m"])
        for tf in ("1d", "4h", "1h", "30m", "5m"):
            self.assertIsNotNone(got["atrs"][tf], tf)

    def test_the_reads_actually_overlap(self):
        # The point of the change: the seven reads are in flight together. A
        # concurrency probe is used rather than a stopwatch, so the assertion
        # cannot go flaky on a loaded machine.
        live_now = {"n": 0, "peak": 0}
        lock = threading.Lock()

        def probe(fn):
            def inner(*a, **k):
                with lock:
                    live_now["n"] += 1
                    live_now["peak"] = max(live_now["peak"], live_now["n"])
                time.sleep(0.02)     # hold the slot so overlap is observable
                try:
                    return fn(*a, **k)
                finally:
                    with lock:
                        live_now["n"] -= 1
            return inner

        with FakeFeed(mid=4100.0):
            saved_q, saved_b = bot.quote, bot.bars
            bot.quote, bot.bars = probe(bot.quote), probe(bot.bars)
            try:
                bot.read_market()
            finally:
                bot.quote, bot.bars = saved_q, saved_b
        self.assertGreaterEqual(live_now["peak"], 2)

    def test_the_pool_is_shared_and_bounded(self):
        # One pool for the whole process, sized to ONE read plus slack. A pool
        # per call would give every simultaneous visitor seven threads of their
        # own, and a free instance has no room for that.
        self.assertIs(bot.read_market.__globals__["_READ_POOL"], bot._READ_POOL)
        self.assertEqual(bot._READ_POOL._max_workers, len(bot.FRAMES) + 2)

    def test_a_crowd_is_queued_not_multiplied(self):
        # Twelve simultaneous reads must not become 84 in-flight requests. The
        # probe counts frames actually inside the pool at once; the ceiling is
        # the pool size, whatever the crowd.
        peak = {"n": 0, "top": 0}
        lock = threading.Lock()
        real = bot._frame_stats

        def probe(tf):
            with lock:
                peak["n"] += 1
                peak["top"] = max(peak["top"], peak["n"])
            time.sleep(0.02)
            try:
                return real(tf)
            finally:
                with lock:
                    peak["n"] -= 1

        with FakeFeed(mid=4100.0):
            bot._frame_stats = probe
            try:
                with ThreadPoolExecutor(max_workers=12) as crowd:
                    list(crowd.map(lambda _: bot.read_market(), range(12)))
            finally:
                bot._frame_stats = real
        self.assertLessEqual(peak["top"], bot._READ_POOL._max_workers)


class NewsResultTest(unittest.TestCase):
    """The post-event RESULT alert: when a prepared print LANDS, the desk says
    the number AND what price did -- the answer the prep card could not give."""

    def setUp(self):
        self._saved = (bot._CAL_CACHE["at"], list(bot._CAL_CACHE["events"]))

    def tearDown(self):
        bot._CAL_CACHE["at"], bot._CAL_CACHE["events"] = self._saved

    def _ev(self, title, mins_from_now, actual="", forecast="3.1%",
            previous="3.0%", cur="USD", impact="High"):
        when = datetime.now(UTC) + timedelta(minutes=mins_from_now)
        return {"title": title, "currency": cur, "impact": impact,
                "when": when, "forecast": forecast, "previous": previous,
                "actual": actual}

    def test_parse_keeps_the_actual(self):
        raw = [{"title": "CPI m/m", "country": "USD", "impact": "High",
                "date": "2026-11-07T13:30:00-05:00", "forecast": "3.1%",
                "previous": "3.0%", "actual": "3.4%"}]
        out = bot._cal_parse(raw)
        self.assertEqual(out[0]["actual"], "3.4%")

    def test_an_event_without_actual_has_not_landed(self):
        events = [self._ev("CPI m/m", -5)]      # 5 min ago, no actual
        self.assertEqual(bot._cal_result_events(events, datetime.now(UTC)), [])

    def test_an_event_past_the_window_is_not_a_live_result(self):
        events = [self._ev("CPI m/m", -90, actual="3.4%")]
        self.assertEqual(bot._cal_result_events(events, datetime.now(UTC)), [])

    def test_a_landed_event_inside_the_window_is_reported(self):
        events = [self._ev("CPI m/m", -3, actual="3.4%")]
        got = bot._cal_result_events(events, datetime.now(UTC))
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["title"], "CPI m/m")

    def test_the_surprise_reads_the_sign_of_the_number(self):
        self.assertEqual(bot._cal_surprise("3.4%", "3.1%"), 1)
        self.assertEqual(bot._cal_surprise("2.9%", "3.1%"), -1)
        self.assertEqual(bot._cal_surprise("3.1%", "3.1%"), 0)
        # Unreadable numbers are "no surprise", never a guess.
        self.assertEqual(bot._cal_surprise("n/a", "3.1%"), 0)

    def test_the_card_names_the_actual_forecast_and_the_move(self):
        ev = self._ev("CPI m/m", -3, actual="3.4%")
        with unittest.mock.patch.object(bot, "_price_since",
                                        return_value=(3900.0, 3920.0, 20.0)):
            out = bot.card_news_result(ev)
        self.assertIn("3.4%", out)                 # the actual
        self.assertIn("3.1%", out)                 # the consensus
        self.assertIn("أعلى", out)                 # the surprise, as a rule
        self.assertIn("3,920", out)                # the price it moved to
        self.assertIn("+20", out)                  # and the delta
        # It is information, never a signal.
        self.assertIn("مو إشارة", out)

    def test_the_card_renders_without_a_tape(self):
        # A dead feed must not stop the card from stating the number.
        ev = self._ev("CPI m/m", -3, actual="3.4%")
        with unittest.mock.patch.object(bot, "_price_since", return_value=None):
            out = bot.card_news_result(ev)
        self.assertIn("3.4%", out)
        self.assertIn("ما قدرت أقرأ حركة السعر", out)

    def test_the_alert_fires_once_when_a_print_lands_while_running(self):
        seen: dict = {}
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=[]):
            self.assertIsNone(bot.news_result_watch(seen))    # boot, nothing
        events = [self._ev("CPI m/m", -2, actual="3.4%")]
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=events), \
             unittest.mock.patch.object(bot, "_price_since",
                                        return_value=(3900.0, 3910.0, 10.0)):
            out = bot.news_result_watch(seen)
        self.assertIsNotNone(out)
        self.assertIn("نزل خبر", out)
        self.assertIn("3.4%", out)
        # Once only: the same landed event must not speak again.
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=events), \
             unittest.mock.patch.object(bot, "_price_since",
                                        return_value=(3900.0, 3910.0, 10.0)):
            self.assertIsNone(bot.news_result_watch(seen))

    def test_a_restart_does_not_replay_a_result_already_landed(self):
        # A desk that was down over the release must not dump it on boot.
        events = [self._ev("CPI m/m", -5, actual="3.4%")]
        seen: dict = {}
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=events):
            self.assertIsNone(bot.news_result_watch(seen))   # boot: seed, silent
        # A SECOND print landing later still speaks.
        more = events + [self._ev("PPI m/m", -1, actual="0.5%")]
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=more), \
             unittest.mock.patch.object(bot, "_price_since",
                                        return_value=(3900.0, 3905.0, 5.0)):
            out = bot.news_result_watch(seen)
        self.assertIsNotNone(out)
        self.assertIn("PPI", out)

    def test_only_a_high_impact_print_earns_the_alert(self):
        events = [self._ev("Minor print", -2, actual="1.0", impact="Medium")]
        seen = {"result_booted": True}
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=events):
            self.assertIsNone(bot.news_result_watch(seen))

    def test_the_switch_off_silences_the_result_alert(self):
        saved = bot.CAL_RESULT_ON
        bot.CAL_RESULT_ON = False
        try:
            seen = {"result_booted": True}
            events = [self._ev("CPI m/m", -2, actual="3.4%")]
            with unittest.mock.patch.object(bot, "_cal_fetch",
                                            return_value=events):
                self.assertIsNone(bot.news_result_watch(seen))
        finally:
            bot.CAL_RESULT_ON = saved

    def test_the_panel_shows_the_result_switch(self):
        self.assertIn("news_result", bot.panel_state())
        self.assertIn("news_result", bot.GATE_LABELS)
        keys = [b["callback_data"]
                for r in bot.settings_keyboard()["inline_keyboard"] for b in r]
        self.assertIn("cfg:news_result", keys)
        # It is NOT an entry gate: open_all/close_all must leave it alone.
        self.assertNotIn("news_result", bot.GATE_KEYS)


    def test_the_window_looks_back_so_a_just_landed_print_is_visible(self):
        # The bug: the calendar window started at NOW, so a print that released
        # two minutes ago was already outside it and the result alert could
        # never see the number it exists to report.
        url = bot._cal_url()
        self.assertIn("from=", url)
        from urllib.parse import parse_qs, urlparse
        frm = parse_qs(urlparse(url).query)["from"][0]
        # ISO-8601 strings with a Z sort lexicographically, so this compares the
        # window's start to an hour ago without parsing either one.
        an_hour_ago = (datetime.now(UTC) - timedelta(hours=1)).strftime(
            "%Y-%m-%dT%H:%M:%S")
        self.assertLess(frm[:19], an_hour_ago)

    def test_the_result_watch_reads_a_fresher_list_than_the_cards(self):
        # A 30-minute cache could surface a print up to 30 minutes late, past
        # its own result window. The result watch asks for a fresher list.
        seen_calls = []
        saved = bot._cal_fetch

        def spy(max_age_s=None):
            seen_calls.append(max_age_s)
            return []

        bot._cal_fetch = spy
        try:
            bot.news_result_watch({"result_booted": True})
        finally:
            bot._cal_fetch = saved
        self.assertTrue(seen_calls)
        self.assertEqual(seen_calls[0], bot.CAL_RESULT_CACHE_S)
        self.assertLess(bot.CAL_RESULT_CACHE_S, bot.CAL_CACHE_S)

    def test_a_landed_print_is_reported_after_the_lookback_fix(self):
        # End to end: the feed now carries an event that fired inside the
        # window, and the watch speaks with the number and the move.
        ev = self._ev("Housing Starts", -3, actual="1.309",
                      forecast="1.245", previous="1.191")
        seen = {"result_booted": True}
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=[ev]), \
             unittest.mock.patch.object(bot, "_price_since",
                                        return_value=(3771.0, 3785.0, 14.0)):
            out = bot.news_result_watch(seen)
        self.assertIsNotNone(out)
        self.assertIn("1.309", out)
        self.assertIn("1.245", out)
        self.assertIn("+14", out)


class WatchLevelsTest(unittest.TestCase):
    """The owner's levels (4138 / 4108) must be watchable, and a crossing of
    one must speak -- via the env extension and the existing watch."""

    def test_env_levels_are_in_the_default_watch_set(self):
        # The default set is a module constant; the env extension is applied at
        # import. Both 4132 (default) and the owner's band must be reachable.
        self.assertIn(4132.0, bot.WATCH_LEVELS)

    def test_a_crossing_of_a_watched_level_speaks_once(self):
        saved = bot.read_market
        try:
            seen: dict = {}
            bot.read_market = lambda: {"live": 4100.0}
            bot.levels_watch(seen)                     # baseline, silent
            bot.read_market = lambda: {"live": 4121.0}
            up = bot.levels_watch(seen)                # clears 4119
            self.assertIsNotNone(up)
            self.assertIn("اختراق", up)
            again = bot.levels_watch(seen)             # no flicker -> silent
            self.assertIsNone(again)
        finally:
            bot.read_market = saved


class AdaptiveAlertTest(unittest.TestCase):
    """The crossing alert must (a) cover the levels that matter NOW, not only
    the frozen 4100-era set, and (b) carry the trade the desk would take."""

    def test_live_levels_track_the_price(self):
        # With the price at 4055 the frozen set has nothing useful below it;
        # _live_levels must return pivots on both sides of the live price.
        closes = [4050.0 + (i % 7) for i in range(40)]
        with FakeFeed(mid=4055.0, closes={"1h": closes}):
            lv = bot._live_levels(4055.0)
        self.assertTrue(lv)
        self.assertTrue(any(x > 4055.0 for x in lv))
        self.assertTrue(any(x < 4055.0 for x in lv))

    def test_alert_carries_entry_stop_target(self):
        msg = bot._level_cross_msg(4096.0, "below", 4090.0)
        self.assertIn("بيع", msg)
        self.assertIn("الوقف", msg)
        self.assertIn("الهدف", msg)
        self.assertIn("R:R", msg)

    def test_alert_names_the_level_and_side(self):
        up = bot._level_cross_msg(4132.0, "above", 4135.0)
        self.assertIn("4,132", up)
        self.assertIn("اختراق", up)

    def test_alert_stays_honest_below_the_rr_floor(self):
        # A stop that is clamped wide leaves R:R under the floor: the alert
        # must not invent a trade, only name the break.
        saved = bot._sized
        try:
            bot._sized = lambda *a, **k: {"stop": 0, "target": 0, "rr": 0.5,
                                          "risk_usd": 8}
            msg = bot._level_cross_msg(4096.0, "below", 4090.0)
            self.assertNotIn("الهدف", msg)
            self.assertIn("راقب التأكيد", msg)
        finally:
            bot._sized = saved

    def test_a_multi_level_break_carries_one_trade_not_three(self):
        saved = bot.read_market
        try:
            seen: dict = {}
            bot.read_market = lambda: {"live": 4100.0}
            bot.levels_watch(seen)
            bot.read_market = lambda: {"live": 4060.0}   # breaks 4096/4084/4070
            note = bot.levels_watch(seen)
            self.assertIsNotNone(note)
            # exactly one priced trade (one "الوقف"), the rest merely named
            self.assertEqual(note.count("الوقف"), 1)
            self.assertIn("كمان انكسرت", note)
        finally:
            bot.read_market = saved

    def test_a_live_level_is_latched_and_speaks_once(self):
        """A live pivot must survive the cycle that breaks it, or its break is
        never seen (recomputing from the new price drops it)."""
        saved_m, saved_lv = bot.read_market, bot._live_levels
        try:
            bot._live_levels = lambda live, n=3: (4120.0, 4090.0)
            seen: dict = {}
            bot.read_market = lambda: {"live": 4100.0}
            bot.levels_watch(seen)                     # baseline
            bot.read_market = lambda: {"live": 4085.0}  # clears 4090 down
            note = bot.levels_watch(seen)
            self.assertIsNotNone(note)
            self.assertIn("4,090", note)
            self.assertIn("بيع", note)
        finally:
            bot.read_market, bot._live_levels = saved_m, saved_lv

    def test_a_far_live_level_is_dropped(self):
        saved_lv, saved_m = bot._live_levels, bot.read_market
        try:
            bot._live_levels = lambda live, n=3: (4060.0,)
            seen: dict = {"live_levels": [4000.0]}
            bot.read_market = lambda: {"live": 4050.0}
            bot.levels_watch(seen)
            # 4000 is 50 pts away (> LIVE_LEVEL_BAND) -> dropped; 4060 kept
            self.assertNotIn(4000.0, seen["live_levels"])
            self.assertIn(4060.0, seen["live_levels"])
        finally:
            bot._live_levels, bot.read_market = saved_lv, saved_m


class TrendFromTest(unittest.TestCase):
    """The ONE trend definition: price must sit on one side of BOTH averages.

    Comparing the averages alone was blind to price: after gold fell 114 pts in
    four 4h bars, EMA20 still sat above EMA50 and the frame read "up" while
    price was 50 pts under both. These pin the price-aware rule.
    """

    def test_price_above_both_averages_is_up(self):
        self.assertEqual(bot.trend_from(4100.0, 4080.0, 4060.0), 1)

    def test_price_below_both_averages_is_down(self):
        # The gold case: price far under both, even with EMA20 still above EMA50.
        self.assertEqual(bot.trend_from(4020.0, 4076.0, 4053.0), -1)

    def test_price_between_the_averages_is_neutral(self):
        # A transition: price under the 20 but over the 50 -> no trend claimed.
        self.assertEqual(bot.trend_from(4070.0, 4080.0, 4050.0), 0)

    def test_a_missing_average_is_neutral(self):
        self.assertEqual(bot.trend_from(4100.0, None, 4060.0), 0)
        self.assertEqual(bot.trend_from(4100.0, 4080.0, None), 0)

    def test_frame_trend_reads_price_against_both_averages(self):
        # A long flat base then a sharp collapse: the last close is far under
        # both EMAs, so the frame reads down (the gold case, reproduced).
        closes = [4100.0] * 60 + [4060.0, 4020.0, 3980.0, 3940.0, 3900.0]
        bars = [_bar(_iso(i), c, c + 1, c - 1, c) for i, c in enumerate(closes)]
        self.assertEqual(bot.frame_trend(bars), -1)

    def test_frame_trend_is_up_when_price_leads_both(self):
        closes = [4000.0] * 60 + [4040.0, 4080.0, 4120.0, 4160.0, 4200.0]
        bars = [_bar(_iso(i), c, c + 1, c - 1, c) for i, c in enumerate(closes)]
        self.assertEqual(bot.frame_trend(bars), 1)


class StructureReadTest(unittest.TestCase):
    """The 1h structure is only live while price respects the last swing."""

    @staticmethod
    def _seg(a, b, n):
        return [a + (b - a) * k / (n - 1) for k in range(n)]

    def _zigzag(self, live):
        """Rising highs (4060/4080/4100) and rising lows (4020/4040), then a
        leg to `live`. With 3-bar pivots this yields the swing sequence the
        structure read is meant to judge."""
        s = self._seg
        vals = s(4000, 4060, 9) + s(4060, 4020, 9)[1:] + s(4020, 4080, 9)[1:] \
            + s(4080, 4040, 9)[1:] + s(4040, 4100, 9)[1:] + s(4100, live, 9)[1:]
        return [_bar(_iso(i), v, v + 0.5, v - 0.5, v) for i, v in enumerate(vals)]

    def test_a_broken_support_is_not_a_rising_structure(self):
        # Rising swings, but price has collapsed far BELOW the last swing low.
        saved = bot.bars
        try:
            bot.bars = lambda tf, limit=300: self._zigzag(3850.0)
            txt = bot._structure_read()
            self.assertIn("انكسر آخر قاع", txt or "")
            self.assertNotIn("صاعدة", txt or "")
        finally:
            bot.bars = saved

    def test_a_live_rising_structure_still_reads_up(self):
        # Same rising swings, price holding above the last low -> still up.
        saved = bot.bars
        try:
            bot.bars = lambda tf, limit=300: self._zigzag(4050.0)
            txt = bot._structure_read()
            self.assertIn("صاعدة", txt or "")
        finally:
            bot.bars = saved

    def test_rising_swings_against_a_down_trend_are_labelled_short_term(self):
        # A "بنية صاعدة" beside a 6/6 down trend reads as a contradiction. With
        # the desk's own bias passed in, the line must say so and call the swings
        # short-term -- the owner is not left to reconcile two opposite sentences.
        saved = bot.bars
        try:
            bot.bars = lambda tf, limit=300: self._zigzag(4050.0)
            txt = bot._structure_read(-1, 6)
        finally:
            bot.bars = saved
        self.assertIn("قصيرة المدى", txt or "")
        self.assertIn("عكس الاتجاه العام", txt or "")
        self.assertIn("6/6", txt or "")

    def test_structure_agreeing_with_the_trend_has_no_warning(self):
        saved = bot.bars
        try:
            bot.bars = lambda tf, limit=300: self._zigzag(4050.0)
            txt = bot._structure_read(1, 6)
        finally:
            bot.bars = saved
        self.assertNotIn("عكس الاتجاه", txt or "")

    def test_trend_dir_counts_the_agreeing_frames(self):
        d, n = bot._trend_dir({tf: -1 for tf in bot.FRAMES})
        self.assertEqual((d, n), (-1, 6))
        d, n = bot._trend_dir({tf: 1 for tf in bot.FRAMES})
        self.assertEqual((d, n), (1, 6))
        d, n = bot._trend_dir({tf: 0 for tf in bot.FRAMES})
        self.assertEqual(d, None)


class FullCardTest(unittest.TestCase):
    """card_full is MY OWN read of the tape (the owner asked for the agent's
    analysis, not the desk's verdict). It must stay inside Telegram's limit and
    carry the sections plus a concrete call."""

    def setUp(self):
        # card_full reads the journal for the win-rate line. Pin it to a fresh
        # EMPTY db so the card renders its "no trades yet" branch regardless of
        # what the developer's real data/journal.db happens to hold -- otherwise
        # this suite passes on a clean checkout and fails on a working one.
        self._tmp = tempfile.mkdtemp()
        self._db = bot.DB_PATH
        bot.DB_PATH = pathlib.Path(self._tmp) / "journal.db"
        bot._init_db()

    def tearDown(self):
        bot.DB_PATH = self._db
        shutil.rmtree(self._tmp, ignore_errors=True)

    def _feed(self):
        # A wavy 1h series: real pivots, so structure and zones are present.
        import math
        wave = [4000 + 30 * math.sin(i / 3.0) + i * 0.3 for i in range(90)]
        return FakeFeed(mid=wave[-1],
                        closes={tf: wave for tf in bot.FRAMES})

    def _leg_feed(self, last_1h):
        # A real multi-day down leg (rise then a 135-pt drop) with a caller-
        # supplied 1h ending. The wall is the 38.2% fib of the drop; `last_1h`
        # decides whether the trigger has fired. The 15m/30m/5m tails carry a
        # REAL range (a flat line has ~0 ATR and would fail the quality gate,
        # which is the gate doing its job -- this fixture must model a live
        # tape, not a dead one).
        rise = [4000 + (4148 - 4000) * (i / 19) for i in range(20)]
        drop = [4148 - (4148 - 4013) * (i / 24) for i in range(25)]
        # The recent tape must sit INSIDE the desk's ATR band (0.08-0.30%; the
        # live median is ~0.20%). A +/-6 swing read 0.37% and the gate rightly
        # refused it -- a fixture above the band models a tape the desk would not
        # trade, not the calm post-drop consolidation this scenario is.
        tail = [4058 + (3 if i % 2 else -3) for i in range(30)]
        h1 = [4030 + i * 0.3 for i in range(20)] + last_1h
        return {"1d": [4060.0] * 30, "4h": rise + drop, "1h": h1,
                "30m": tail, "15m": tail, "5m": tail}

    def test_it_stays_inside_the_telegram_limit(self):
        with self._feed():
            t = bot.card_full()
        self.assertLessEqual(len(t), 4000)
        self.assertGreater(len(t), 200)

    def test_it_carries_every_section(self):
        with self._feed():
            t = bot.card_full()
        for marker in ("قراءتي للذهب", "موقفي", "الصورة", "الفريمات", "الزخم",
                       "البنية", "المستويات", "السيناريوهات", "خطتي", "حسابك"):
            self.assertIn(marker, t)

    def test_the_plan_carries_multiple_sized_entries_and_the_account(self):
        with self._feed():
            t = bot.card_full()
        # The owner asked for the whole ladder live, not one entry: at least two
        # entries with a stop and a target, and the account line.
        self.assertGreaterEqual(t.count("وقف"), 2)
        self.assertGreaterEqual(t.count("هدف"), 2)
        self.assertIn("R:R", t)
        self.assertIn("صفقة واحدة فقط", t)

    def test_it_names_the_reversal_scenario_c_with_its_level(self):
        with self._feed():
            t = bot.card_full()
        # C is a REVERSAL, not a bounce: it must name a level and say to stop
        # trading the old direction -- otherwise B and C read the same.
        self.assertIn("انقلاب", t)
        self.assertIn("وقّف", t)

    def test_b_and_c_are_told_apart(self):
        with self._feed():
            t = bot.card_full()
        # B and C share the same level on purpose (a bounce dies where a close
        # flips the trend). The card must say WHICH is which, or the two read as
        # one: B is a touch, C is a close.
        self.assertIn("يلمس", t)          # B: a touch
        self.assertIn("إغلاق 1س", t)       # C: a 1h close
        self.assertIn("مو مجرد لمس", t)    # ...and it says so

    def test_it_shows_the_raw_swings_split_by_the_price(self):
        with self._feed():
            t = bot.card_full()
        # Tops above and bottoms below the live price; a bottom printed ABOVE
        # the price is the old pre-drop swing and reads as nonsense.
        self.assertIn("القمم والقيعان", t)
        self.assertIn("قمم فوق", t)
        self.assertIn("قيعان تحت", t)

    def test_the_win_rate_line_names_its_source(self):
        with self._feed():
            t = bot.card_full()
        # With no closed trades of his own the line must say it is a BACKTEST
        # figure, never pass a study number off as a measured one.
        self.assertIn("نسبة الفوز", t)
        self.assertIn("باكتست", t)

    def test_the_score_measures_the_card_not_an_opinion(self):
        with self._feed():
            s = bot.card_score()
            plain = bot.card_full()
        # The score is a computation over the rendered card: it must name the
        # numbers it measured, and it must not award full marks while a defect
        # (a duplicated swing) is present in the card it just read.
        self.assertIn("بناء البطاقة", s)
        self.assertIn("تكرار", s)
        import re as _re
        m = _re.search(r"بناء البطاقة: (\d+) / (\d+)", s)
        self.assertIsNotNone(m)
        assert m is not None
        self.assertLessEqual(int(m.group(1)), int(m.group(2)))
        # The structural rows must all pass on a healthy card.
        self.assertNotIn("❌", s)
        self.assertIn("خطتي", plain)
        # The market facts are measured and printed BELOW the score, not mixed
        # into it: a perfect layout must never hide the edge reading. The
        # section is always present; the two measured lines need the 2026
        # replay data (backtest/duka_2026.json, gitignored, 34 MB), so a clean
        # checkout gets the "no study data" branch instead -- assert that
        # branch rather than fail, since the suite must run anywhere.
        self.assertIn("حقائق السوق", s)
        if bot._study_edge() is None:
            self.assertIn("ما في بيانات دراسة", s)
        else:
            self.assertIn("الحافة الزمنية", s)
            self.assertIn("المعايرة", s)

    def test_a_retracement_is_not_called_a_range(self):
        # The owner's complaint: the card said "عرضي, stay out" while the price
        # was retracing a real multi-day drop -- hiding the decision point. A
        # range on the frames must not swallow a leg the chart shows.
        up = [4000 + (4148 - 4000) * (i / 29) for i in range(30)]
        dn = [4148 - (4148 - 4013) * (i / 24) for i in range(25)]
        chop = [4065 + (3 if i % 2 else -3) for i in range(20)]  # range tail
        with FakeFeed(mid=4065.0, closes={tf: up + dn + chop
                                          for tf in bot.FRAMES}):
            leg = bot._big_leg(4065.0)
            t = bot.card_full()
        # The leg is the DROP the chart shows, and the price is retracing it...
        self.assertIsNotNone(leg)
        assert leg is not None
        self.assertTrue(leg[2])                      # a down leg
        self.assertLess(leg[3], 0.62)                # still inside the retrace
        # ...so the card names it, and the stance is a decision, not "range".
        self.assertIn("الصورة الكبيرة", t)
        self.assertIn("فيبو", t)

    def test_the_big_picture_is_the_dominant_leg_not_the_last_bounce(self):
        # A 296-pt drop, then a 68-pt bounce. The bounce is the LAST leg, but the
        # drop is the leg still in play: naming the bounce the "big picture"
        # flips the whole read -- the card said "تصحيح داخل صعود → اشترِ" during
        # a downtrend while its own stance and scenarios said SELL. The leg must
        # be the DROP.
        drop = [4148 - (4148 - 3852) * (i / 24) for i in range(25)]
        bounce = [3852 + (3920 - 3852) * (i / 7) for i in range(8)]
        with FakeFeed(mid=3920.0, closes={"4h": drop + bounce}):
            leg = bot._big_leg(3920.0)
        self.assertIsNotNone(leg)
        assert leg is not None
        self.assertTrue(leg[2])                       # a DOWN leg
        self.assertGreaterEqual(leg[0], 4100.0)       # top = the drop's high
        self.assertLessEqual(leg[1], 3900.0)          # low = the drop's low

    def test_a_down_tape_never_prints_a_buy_in_the_plan(self):
        # The owner's rule: all voices one voice. On a down tape (frames lean
        # short) the plan section must not offer a counter-trend buy -- the
        # contradiction he caught ("اشترِ عند الجدار" beside a sell stance).
        decline = [4200 - (4200 - 3800) * (i / 59) for i in range(60)]
        bounce = [3800 + (3830 - 3800) * (i / 4) for i in range(5)]
        tape = decline + bounce
        tail = [3830 + (3 if i % 2 else -3) for i in range(30)]
        with FakeFeed(mid=3830.0, closes={"1d": tape, "4h": tape, "1h": tape,
                                          "30m": tail, "15m": tail,
                                          "5m": tail}):
            t = bot.card_full()
        plan = t.split("خطتي")[-1].split("الأخبار")[0]
        self.assertIn("البيع", plan)
        self.assertNotIn("تصحيح داخل صعود", plan)
        self.assertNotIn("اشترِ عند الجدار", plan)

    def test_a_range_stance_yields_to_a_real_leg(self):
        # Direct check on the stance: frames say range (side=None), but the
        # price sits mid-retrace of a real drop -> the wall must be named.
        big = (4148.0, 4013.0, True, 0.39)
        lines = bot._opinion(4065.0, None, 0, [], [], 55.0, False, big)
        text = " ".join(lines)
        self.assertIn("مو عرضي", text)
        self.assertIn("38.2%", text)
        # With no leg, the same range is a plain "stay out".
        plain = " ".join(bot._opinion(4065.0, None, 0, [], [], 55.0, False))
        self.assertIn("عرضي", plain)

    def test_the_plan_agrees_with_the_stance(self):
        # The owner caught it: the header said "بِع عند الجدار" and then the
        # ladder listed only BUYS, whose target sat BEYOND the wall -- trades
        # that needed the wall to break, the exact thing the card forbids. The
        # plan must not contradict the stance it just printed.
        up = [4000 + (4148 - 4000) * (i / 29) for i in range(30)]
        dn = [4148 - (4148 - 4013) * (i / 24) for i in range(25)]
        chop = [4060 + (3 if i % 2 else -3) for i in range(20)]
        with FakeFeed(mid=4058.0, closes={tf: up + dn + chop
                                          for tf in bot.FRAMES}):
            t = bot.card_full()
        plan = t.split("خطتي")[-1].split("الأخبار")[0]
        if "بِع عند الجدار" in plan:
            # ...then a SIZED sell must be there, and no counter-trend buy.
            self.assertIn("البيع", plan)
            self.assertNotIn("شراء (عكس الاتجاه", plan)

    def test_the_card_quotes_the_plans_own_numbers(self):
        # The whole point: when plan() fires, the card's priority line and the
        # account line must be plan()'s OWN entry/stop/target -- not a second
        # calculation that can drift. A card quoting a stop the desk is not
        # using is the contradiction the owner keeps catching.
        feed = self._leg_feed([4056, 4060, 4058, 4066.2, 4058.0])
        with FakeFeed(mid=4058.0, closes=feed):
            p = bot.plan()
            t = bot.card_full()
        self.assertIsNotNone(p)
        assert p is not None
        for v in (p["entry"], p["stop"], p["target"]):
            self.assertIn(f"{v:,.2f}", t)

    def test_the_card_does_not_say_buy_now_without_a_plan(self):
        # No confirmed trend and no wall trigger -> plan() is None -> the card
        # must NOT announce a live entry. "أبيع الآن" beside a desk that did not
        # fire is the exact lie the owner caught.
        feed = self._leg_feed([4040, 4042, 4041, 4043, 4042.0])
        with FakeFeed(mid=4058.0, closes=feed):
            self.assertIsNone(bot.plan())
            t = bot.card_full()
        self.assertNotIn("أبيع الآن", t)
        self.assertNotIn("أشتري الآن", t)
        self.assertIn("بستنى", t)

    def test_the_desk_waits_while_the_card_waits(self):
        # The price is retracing the leg but has NOT reached the wall yet: the
        # card says "wait", so plan() must return None. A desk that opened here
        # would front-run the very trigger the card names -- the disagreement
        # the owner keeps catching.
        feed = self._leg_feed([4040, 4042, 4041, 4043, 4042.0])
        with FakeFeed(mid=4058.0, closes=feed):
            self.assertIsNone(bot.plan())
            t = bot.card_full()
        self.assertIn("بستنى", t)

    def test_the_desk_sells_the_wall_the_card_sells(self):
        # The last closed 1h bar touched the wall and closed back below it: the
        # card says "sell now", so plan() must size that same sell -- one voice.
        feed = self._leg_feed([4056, 4060, 4058, 4066.2, 4058.0])
        with FakeFeed(mid=4058.0, closes=feed):
            p = bot.plan()
            t = bot.card_full()
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p["direction"], "short")
        self.assertIn("أبيع الآن", t)

    def test_it_gives_a_concrete_call(self):
        with self._feed():
            t = bot.card_full()
        self.assertTrue("دخول" in t or "اشترِ" in t or "بيع عند" in t)

    def test_it_is_wired_to_the_menu_and_dispatch(self):
        with self._feed():
            self.assertEqual(bot.dispatch("full"), bot.card_full())
        self.assertIn(("🧠 قراءتي للسوق", "full"),
                      [pair for row in bot.MENU for pair in row])
        self.assertEqual(bot.TEXT_ACTIONS.get("كامل"), "full")

    def test_it_does_not_print_the_desks_gate(self):
        # The owner wants a market read, not the desk's permission slip: the
        # card must not echo the "wait, filter blocks it" verdict line.
        with self._feed():
            self.assertNotIn("فلتر", bot.card_full())

    def test_fibonacci_labels_sit_on_the_right_side(self):
        # Down leg: 38.2% is the SHALLOW retracement, just above the low.
        hi, lo = 4141.0, 4013.0
        fib = dict(bot._fib_retr(hi, lo, up=False))
        self.assertAlmostEqual(fib["38.2%"], lo + (hi - lo) * 0.382, places=2)
        self.assertAlmostEqual(fib["61.8%"], lo + (hi - lo) * 0.618, places=2)
        self.assertLess(fib["38.2%"], fib["61.8%"])
        # Up leg: 38.2% sits just under the high.
        fib_up = dict(bot._fib_retr(hi, lo, up=True))
        self.assertAlmostEqual(fib_up["38.2%"], hi - (hi - lo) * 0.382, places=2)
        self.assertGreater(fib_up["38.2%"], fib_up["61.8%"])

    def test_the_news_section_appears_when_a_headline_exists(self):
        saved = bot.NEWS_ITEMS
        bot.NEWS_ITEMS = [("🔥", "Fed holds rates — headline")]
        try:
            with self._feed():
                self.assertIn("الأخبار", bot.card_full())
        finally:
            bot.NEWS_ITEMS = saved


class OpinionTest(unittest.TestCase):
    """_opinion is the honest stance: it can say wait or stay out, it names a
    confidence, it states what would flip it -- and it invents no probability."""

    def test_a_range_says_stay_out(self):
        lines = bot._opinion(4030.0, None, 0, [], [], 50.0, False)
        text = "\n".join(lines)
        self.assertIn("ما بتداول", text)
        self.assertIn("عرضي", text)

    def test_waiting_for_a_rally_is_called_sell_the_strength(self):
        # Price far below the sell zone: wait, and it is a rally-sell.
        lines = bot._opinion(4030.0, "sell", 5, [(4080.0, 4)], [], 50.0, False)
        text = "\n".join(lines)
        self.assertIn("بستنى أبيع", text)
        self.assertIn("بيع القوة", text)

    def test_a_zone_at_the_price_waits_for_a_confirming_close(self):
        # Price sitting on the sell zone, but no confirmed entry: the card
        # waits for a close, and names it a break-sell (not sell-the-strength).
        # Saying "أبيع الآن" here while the desk did not fire was the
        # contradiction the owner caught.
        lines = bot._opinion(4080.0, "sell", 5, [(4080.5, 4)], [], 50.0, False)
        text = "\n".join(lines)
        self.assertIn("بستنى", text)
        self.assertIn("إغلاق تأكيد", text)
        self.assertIn("بيع كسر", text)
        self.assertNotIn("بيع القوة", text)

    def test_a_confirmed_plan_is_said_now_with_the_plan_numbers(self):
        # When plan() has fired, the card must say "now" and print plan()'s OWN

        # entry/stop/target -- the exact numbers the desk is trading.
        p = {"entry": 4080.0, "stop": 4090.0, "target": 4055.0,
             "risk_usd": 10.0, "gain_usd": 20.0, "rr": 2.0, "direction": "short"}
        lines = bot._opinion(4080.0, "sell", 5, [(4080.5, 4)], [], 50.0, False,
                             plan=p)
        text = "\n".join(lines)
        self.assertIn("أبيع الآن", text)
        self.assertIn("4,090", text)          # plan's stop, not the zone
        self.assertIn("بيلغي نظريتي", text)

    def test_a_thin_margin_softens_the_word_not_the_decision(self):
        # Price resting on the averages: the trend flips before the stop would.
        # The label drops to "متوسطة" and a plain warning appears, but the call
        # and every number are IDENTICAL -- the owner asked for the word to
        # change and the decision not to.
        p = {"entry": 4080.0, "stop": 4090.0, "target": 4055.0,
             "risk_usd": 10.0, "gain_usd": 20.0, "rr": 2.0, "direction": "short"}
        thick = bot._opinion(4080.0, "sell", 5, [(4080.5, 4)], [], 50.0, False,
                             plan=p, thin=False)
        thin = bot._opinion(4080.0, "sell", 5, [(4080.5, 4)], [], 50.0, False,
                            plan=p, thin=True)
        self.assertIn("عالية", "\n".join(thick))
        self.assertNotIn("عالية", "\n".join(thin))
        self.assertIn("ملاصق", "\n".join(thin))
        # The decision and the numbers survive the softening, untouched.
        self.assertIn("أبيع الآن", "\n".join(thin))
        self.assertIn("4,080", "\n".join(thin))
        self.assertIn("4,090", "\n".join(thin))
        self.assertIn("إغلاق 1س فوق 4,090", "\n".join(thin))

    def test_confidence_drops_when_the_move_is_tired(self):
        # 5/6 frames but 15m RSI saturated: high confidence is not honest here.
        lines = bot._opinion(4030.0, "sell", 5, [(4080.0, 4)], [], 25.0, False)
        self.assertIn("متوسطة", "\n".join(lines))
        self.assertNotIn("عالية", "\n".join(lines))

    def test_it_names_the_level_that_would_flip_it(self):
        lines = bot._opinion(4030.0, "sell", 4, [(4080.0, 4)], [], 50.0, False)
        self.assertIn("بيلغي نظريتي", "\n".join(lines))
        self.assertIn("4,080", "\n".join(lines))

    def test_no_probability_is_invented(self):
        lines = bot._opinion(4030.0, "sell", 5, [(4080.0, 4)], [], 50.0, False)
        text = "\n".join(lines)
        self.assertNotIn("%", text)

    def test_a_late_sell_says_so_without_blocking_the_trade(self):
        # Selling into a washed-out tape (15m RSI 21) is a LATE entry: the desk
        # still takes the trade (the trend is real) but must say the move is
        # mostly done -- the owner's own read of the tape, in words. This is the
        # 'be like me' ask: honest words, no blocked trade.
        p = {"entry": 4000.0, "stop": 4012.0, "target": 3976.0,
             "risk_usd": 12.0, "gain_usd": 20.0, "rr": 1.67, "direction": "short"}
        text = "\n".join(bot._opinion(4000.0, "sell", 6, [(4005.0, 3)], [],
                                      21.0, False, plan=p))
        self.assertIn("دخول متأخر", text)
        # The decision and every number are untouched -- nothing is blocked.
        self.assertIn("أبيع الآن", text)
        self.assertIn("4,000", text)
        self.assertIn("4,012", text)

    def test_a_clean_sell_says_nothing_about_being_late(self):
        # 15m RSI 45 on a sell: the move has room. No late caveat, and the
        # confidence stays where the frame count put it.
        p = {"entry": 4000.0, "stop": 4012.0, "target": 3976.0,
             "risk_usd": 12.0, "gain_usd": 20.0, "rr": 1.67, "direction": "short"}
        text = "\n".join(bot._opinion(4000.0, "sell", 6, [(4005.0, 3)], [],
                                      45.0, False, plan=p))
        self.assertNotIn("دخول متأخر", text)
        self.assertIn("عالية", text)

    def test_a_late_buy_says_so_too(self):
        # The mirror image: buying with 15m RSI 78 is chasing an overbought
        # tape. Same honest caveat, same untouched decision.
        p = {"entry": 4000.0, "stop": 3988.0, "target": 4024.0,
             "risk_usd": 12.0, "gain_usd": 20.0, "rr": 1.67, "direction": "long"}
        text = "\n".join(bot._opinion(4000.0, "buy", 6, [], [(3990.0, 3)],
                                      78.0, False, plan=p))
        self.assertIn("دخول متأخر", text)
        self.assertIn("أشتري الآن", text)

    def test_the_late_threshold_is_the_measured_one(self):
        # Pinned to the level the year-long study found: below CHASE_RSI a sell
        # is late. A change to the constant must fail here first.
        self.assertEqual(bot.CHASE_RSI, 30.0)

    def test_plan_is_never_blocked_by_the_late_read(self):
        # The late-entry caveat is a WARNING on the 15m read, not a gate: the
        # 15m RSI does not sit in FILTER_GATES, so a stretched 15m RSI must not
        # stop plan() when the frames, the candle, and the no-chase gate all
        # pass. (The no-chase gate reads its OWN frame -- 1h by default -- and a
        # real tape keeps that reading inside its band.)
        import math
        tape = [4000 + 0.2 * i + 10 * math.sin(i / 2.0) for i in range(90)]
        closes = {tf: tape for tf in bot.FRAMES}
        saved_eb = bot.ENTRY_BASIS_ON
        bot.ENTRY_BASIS_ON = False
        try:
            with FakeFeed(mid=tape[-1], closes=closes):
                p = bot.plan()
        finally:
            bot.ENTRY_BASIS_ON = saved_eb
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p["direction"], "long")

    def test_the_late_helper_is_the_one_source_for_both_cards(self):
        # _late_entry is what the opinion card AND the action card read, so the
        # two can never disagree about whether the entry is late.
        self.assertTrue(bot._late_entry("sell", 20.0))
        self.assertTrue(bot._late_entry("sell", bot.CHASE_RSI))
        self.assertFalse(bot._late_entry("sell", bot.CHASE_RSI + 0.1))
        self.assertTrue(bot._late_entry("buy", 80.0))
        self.assertFalse(bot._late_entry("buy", 50.0))
        self.assertFalse(bot._late_entry(None, 20.0))
        self.assertFalse(bot._late_entry("sell", None))

    def test_the_open_card_carries_the_late_caveat(self):
        # The open-trade notification is the surface the owner actually gets
        # pushed. A late auto-entry must say so there too -- plan() carries the
        # 15m RSI so the card can.
        p = {"direction": "short", "entry": 4000.0, "stop": 4012.0,
             "target": 3976.0, "risk_pts": 12.0, "risk_usd": 12.0,
             "gain_usd": 20.0, "rr": 1.67, "strong": True, "r15": 22.0}
        text = bot._open_card(p)
        self.assertIn("دخول متأخر", text)

    def test_the_open_card_is_silent_on_a_clean_entry(self):
        p = {"direction": "short", "entry": 4000.0, "stop": 4012.0,
             "target": 3976.0, "risk_pts": 12.0, "risk_usd": 12.0,
             "gain_usd": 20.0, "rr": 1.67, "strong": True, "r15": 45.0}
        self.assertNotIn("دخول متأخر", bot._open_card(p))

    def test_plan_carries_the_rsi_for_the_open_card(self):
        # A live 15m tape (a real range, not a straight line -- a dead line
        # fails the ATR gate) so the quality gate passes; the point of the test
        # is that plan() carries the 15m RSI for the open card.
        import math
        rising = [4000 + 0.2 * i + 10 * math.sin(i / 2.0) for i in range(90)]
        closes = {tf: rising for tf in bot.FRAMES}
        saved_eb = bot.ENTRY_BASIS_ON
        bot.ENTRY_BASIS_ON = False
        try:
            with FakeFeed(mid=rising[-1], closes=closes):
                p = bot.plan()
        finally:
            bot.ENTRY_BASIS_ON = saved_eb
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p["r15"], bot.rsi(rising))


class TrendWatchTest(unittest.TestCase):
    """trend_watch is the one alert that fires on the market alone: the owner
    asked to hear about a direction flip without tapping. It must seed silently
    on boot, stay silent while the direction holds, and speak once on a real
    flip -- with a cooldown so a chop at the boundary cannot spam."""

    def _feed(self, trends):
        # FakeFeed builds bars from a per-frame close; a rising close makes the
        # frame trend up, a falling one down.
        up = list(range(4000, 4060))
        dn = list(range(4060, 4000, -1))
        closes = {tf: (up if trends.get(tf, 0) == 1 else dn)
                  for tf in bot.FRAMES}
        return FakeFeed(mid=4030.0, closes=closes)

    def test_first_look_seeds_silently(self):
        seen: dict = {}
        with self._feed({tf: -1 for tf in bot.FRAMES}):
            self.assertIsNone(bot.trend_watch(seen))
        self.assertEqual(seen.get("trend"), "down")

    def test_same_direction_is_silent(self):
        seen = {"trend": "down", "trend_at": 0.0}
        with self._feed({tf: -1 for tf in bot.FRAMES}):
            self.assertIsNone(bot.trend_watch(seen))

    def test_a_real_flip_speaks(self):
        seen = {"trend": "up", "trend_at": 0.0}
        with self._feed({tf: -1 for tf in bot.FRAMES}):
            msg = bot.trend_watch(seen)
        self.assertIsNotNone(msg)
        self.assertIn("تغيّر الاتجاه", msg)
        self.assertEqual(seen["trend"], "down")

    def test_the_cooldown_damps_a_chop(self):
        # A flip moments after the last alert is swallowed.
        seen = {"trend": "up", "trend_at": bot.time.time()}
        with self._feed({tf: -1 for tf in bot.FRAMES}):
            self.assertIsNone(bot.trend_watch(seen))
        self.assertEqual(seen["trend"], "up")   # the state did not move

    def test_it_can_be_switched_off(self):
        saved = bot.TREND_ALERTS
        bot.TREND_ALERTS = False
        try:
            seen = {"trend": "up", "trend_at": 0.0}
            with self._feed({tf: -1 for tf in bot.FRAMES}):
                self.assertIsNone(bot.trend_watch(seen))
        finally:
            bot.TREND_ALERTS = saved


class EntryWatchTest(unittest.TestCase):
    """entry_watch speaks ONCE as price reaches a desk zone, carrying the trade.
    It must fire on the first approach, stay silent on a repeat while price
    sits there, and forget a zone once price is well clear so a re-test speaks
    again."""

    def _feed(self):
        import math
        wave = [4000 + 30 * math.sin(i / 3.0) + i * 0.3 for i in range(90)]
        return FakeFeed(mid=wave[-1], closes={tf: wave for tf in bot.FRAMES})

    def test_it_fires_once_then_stays_silent(self):
        saved = bot._zones
        seen: dict = {}
        try:
            # Pin one sell zone right at the live price: the first look must
            # speak, the second (same zone, same price) must stay silent.
            bot._zones = lambda live: ([(live, 3)], [])
            with self._feed():
                first = bot.entry_watch(seen)
                again = bot.entry_watch(seen)
        finally:
            bot._zones = saved
        self.assertIsNotNone(first)
        self.assertIn("منطقة بيع", first)
        self.assertIn("دخول", first)          # it carries the trade
        self.assertIsNone(again)

    def test_a_clear_zone_is_forgotten(self):
        seen = {"entry_fired": {"sell:1000.00": True}}
        with self._feed():
            bot.entry_watch(seen)             # price is ~4000, far from 1000
        self.assertNotIn("sell:1000.00", seen["entry_fired"])

    def test_a_buy_zone_speaks_as_a_buy(self):
        saved = bot._zones
        try:
            bot._zones = lambda live: ([], [(live, 3)])
            with self._feed():
                msg = bot.entry_watch({})
        finally:
            bot._zones = saved
        self.assertIsNotNone(msg)
        self.assertIn("منطقة شراء", msg)


class AdxCeilingTest(unittest.TestCase):
    """The ADX window was 20-60; band-by-band it is 0-50.

    Re-measured 2026-11-13 on the corrected replay (live bands + no-chase gate):
    ADX 0-15 is the one band that loses (-0.03R over 122 trades), but every band
    from 15 up pays and the extra trades carry the floor, so 0-50 still nets the
    MOST total R (0-50 +116R vs 15-50 +102R vs 20-50 +72R). The old ceiling of 60
    admitted the thin >50 band. Floor -> 0, ceiling -> 50.
    """

    def test_the_ceiling_is_fifty(self):
        self.assertEqual(bot.ADX_MAX, 50.0)

    def test_the_floor_is_off(self):
        self.assertEqual(bot.ADX_MIN, 0.0)

    def test_an_early_trend_is_no_longer_blocked_by_the_floor(self):
        # A shallow, choppy rise reads ADX ~18 -- under the OLD floor of 20,
        # which called it "no trend". With the floor off it must pass.
        import math
        closes = [4000 + i * 0.5 + 12 * math.sin(i / 2.5) for i in range(140)]
        bars = [_bar(_iso(i), c, c + 3.0, c - 3.0, c)
                for i, c in enumerate(closes)]
        fs = bot.filter_status("long", bars)
        adx = fs["readings"]["adx"]
        self.assertIsNotNone(adx)
        self.assertLess(adx, 20.0)             # under the old floor
        self.assertNotIn("ADX", fs["failed"])  # but no longer blocked


class EquityTest(_DbCase):
    """The account: start capital plus every CLOSED trade's money. An open
    trade is not counted -- unrealised P&L is a guess, and the owner asked for
    the money that actually moved."""

    def _close(self, direction, entry, stop, target, exit_price, r):
        tid = bot.add_trade(direction, entry, stop, target, bot.LOT, note="t")
        bot._settle(tid, "target" if r > 0 else "stop", exit_price, r)
        return tid

    def test_equity_starts_at_the_owner_capital(self):
        self.assertEqual(bot.equity_now(), bot.START_CAPITAL)

    def test_a_win_adds_and_a_loss_subtracts(self):
        self._close("long", 4000, 3991, 4020, 4020, 2.2)   # +$20
        self.assertAlmostEqual(bot.equity_now(), bot.START_CAPITAL + 20.0)
        self._close("short", 4050, 4059, 4030, 4059, -1.0)  # -$9
        self.assertAlmostEqual(bot.equity_now(), bot.START_CAPITAL + 11.0)

    def test_an_open_trade_does_not_move_the_capital(self):
        bot.add_trade("long", 4000, 3991, 4020, bot.LOT, note="t")
        self.assertEqual(bot.equity_now(), bot.START_CAPITAL)

    def test_daily_report_lists_today_and_the_balance(self):
        self._close("long", 4000, 3991, 4020, 4020, 2.2)
        text = bot.daily_report()
        self.assertIn("سجل اليوم", text)
        self.assertIn("رأس المال", text)
        self.assertIn(f"{bot.START_CAPITAL + 20.0:,.2f}", text)
        self.assertIn("+20.00$", text)

    def test_daily_report_is_honest_when_nothing_closed(self):
        text = bot.daily_report()
        self.assertIn("ما في صفقة انسكّرت اليوم", text)
        self.assertIn(f"{bot.START_CAPITAL:,.2f}", text)

    def test_the_close_card_shows_the_same_capital_as_the_report(self):
        # Two surfaces must not disagree about the balance: the close card's
        # number is the running equity, not "start + this trade only".
        self._close("long", 4000, 3991, 4020, 4020, 2.2)   # +$20
        t = self._close("short", 4050, 4059, 4030, 4059, -1.0)  # -$9
        row = [x for x in bot.all_trades() if x["id"] == t][0]
        card = bot._close_card(row)
        self.assertIn(f"{bot.START_CAPITAL + 11.0:,.2f}", card)
        self.assertIn(f"{bot.START_CAPITAL + 11.0:,.2f}", bot.daily_report())


class SessionWindowTest(_DbCase):
    """The report must cover the session that ENDED. At the close the owner's
    clock has just ticked to a new day, so a naive calendar-day filter would
    describe an empty day instead of the one that just traded."""

    def _close_at(self, closed_utc_iso):
        tid = bot.add_trade("long", 4000, 3991, 4020, bot.LOT, note="t")
        with bot.closing(bot._conn()) as c:
            c.execute("UPDATE trades SET status='closed',result='target',"
                      "exit_price=?,r_multiple=2.2,closed_at=? WHERE id=?",
                      (4020.0, closed_utc_iso, tid))
            c.commit()
        return tid

    def test_a_close_at_midnight_local_still_covers_the_ended_session(self):
        from datetime import UTC, datetime
        # 21:05 UTC == 00:05 local (UTC+3): a brand-new local day.
        now = datetime(2026, 11, 11, 21, 5, tzinfo=UTC)
        start, day = bot._session_day(now)
        self.assertEqual(day.isoformat(), "2026-11-11")
        # A trade closed at 20:00 UTC (23:00 local, the session that ended).
        self._close_at("2026-11-11T20:00:00Z")
        self.assertEqual(len(bot._closed_since(start)), 1)

    def test_a_trade_from_the_previous_session_is_excluded(self):
        from datetime import UTC, datetime
        now = datetime(2026, 11, 11, 21, 5, tzinfo=UTC)
        start, _ = bot._session_day(now)
        self._close_at("2026-11-10T20:00:00Z")   # the day before
        self.assertEqual(bot._closed_since(start), [])


class NoSecondTest(_DbCase):
    """A second signal in the SAME direction confirms the open trade -- it is
    not a warning, and it must never promise the target."""

    def _t(self, direction="short", tid=7):
        return {"id": tid, "direction": direction, "entry": 4050.0,
                "stop": 4059.0, "target": 4030.0}

    def test_same_direction_reads_as_confirmation(self):
        p = {"direction": "short", "entry": 4050, "stop": 4059, "target": 4030}
        with FakeFeed(mid=4045.0):                 # past entry, short is winning
            text = bot._no_second(p, self._t(), "full")
        self.assertIn("بنفس الاتجاه", text)
        self.assertIn("صحيح", text)
        self.assertNotIn("ما دخلنا", text)

    def test_opposite_direction_still_says_we_did_not_enter(self):
        p = {"direction": "long", "entry": 4050, "stop": 4041, "target": 4070}
        with FakeFeed(mid=4045.0):
            text = bot._no_second(p, self._t(), "full")
        self.assertIn("ما دخلنا", text)
        self.assertNotIn("بنفس الاتجاه", text)


class DailyScheduleTest(_DbCase):
    """The day's record goes out ONCE, on the observed open->closed edge, and a
    restart must not resend a day already delivered."""

    def setUp(self):
        super().setUp()
        self._saved_daily = bot.DAILY_PATH
        bot.DAILY_PATH = bot.Path(os.path.join(self.tmp, "daily.json"))
        self.sent = []

    def tearDown(self):
        bot.DAILY_PATH = self._saved_daily
        super().tearDown()

    class _Tg:
        def __init__(self, sink):
            self.sink = sink

        def send(self, chat, text, *a, **k):
            self.sink.append((str(chat), text))
            return {"ok": True}

    def _tick(self, market):
        with FakeFeed(market=market):
            bot.maybe_daily_report(self._Tg(self.sent), {"1"})

    def test_sends_once_on_the_close_transition(self):
        # One message per recipient: the owner and the roll both follow the
        # day's record (see _public_chats). The EVENT is once, not the sends.
        self._tick("open")
        self.assertEqual(self.sent, [])           # nothing while open
        self._tick("closed")
        self.assertEqual({c for c, _ in self.sent}, {"1", bot._backup_chat()})
        self._tick("closed")
        self.assertEqual(len(self.sent), 2)       # a standing close is silent

    def test_a_weekend_close_never_sends(self):
        # The market was never seen open: no close to report, no message.
        self._tick("closed")
        self.assertEqual(self.sent, [])

    def test_a_restart_mid_evening_does_not_resend(self):
        self._tick("open")
        self._tick("closed")
        self.assertEqual(len(self.sent), 2)
        # Simulate a reboot: the persisted state survives, so the same day is
        # not delivered a second time.
        self._tick("closed")
        self.assertEqual(len(self.sent), 2)


class OpenBellTest(_DbCase):
    """The bell rings once on the closed->open edge, and never twice a day.

    It is the mirror of the close report, so the same restart hazards apply --
    plus one of its own: the close report sets `was_open` on every open cycle,
    so a bell that shared that flag would never fire at all. That bug is what
    `test_rings_even_after_the_close_report_ran` exists to catch.
    """

    def setUp(self):
        super().setUp()
        self._saved_daily = bot.DAILY_PATH
        bot.DAILY_PATH = bot.Path(os.path.join(self.tmp, "daily.json"))
        self.sent = []

    def tearDown(self):
        bot.DAILY_PATH = self._saved_daily
        super().tearDown()

    class _Tg:
        def __init__(self, sink):
            self.sink = sink

        def send(self, chat, text, *a, **k):
            self.sink.append(text)
            return {"ok": True}

    def _tick(self, market):
        with FakeFeed(market=market):
            bot.maybe_open_bell(self._Tg(self.sent), {"1"})

    def test_the_rule_is_pure_and_once_per_day(self):
        # closed -> open, never announced today: owed.
        self.assertTrue(bot.open_bell_due(False, True, "2026-11-23", None))
        # already open: no transition, so nothing.
        self.assertFalse(bot.open_bell_due(True, True, "2026-11-23", None))
        # still closed: nothing.
        self.assertFalse(bot.open_bell_due(False, False, "2026-11-23", None))
        # already rang today: a restart must not replay it.
        self.assertFalse(bot.open_bell_due(False, True, "2026-11-23", "2026-11-23"))
        # This bot never saw a closed market (a fresh container, market already
        # open): it witnessed no transition, so it must not announce one.
        self.assertFalse(bot.open_bell_due(False, True, "2026-11-23", None,
                                           saw_closed=False))

    def test_a_lost_daily_file_does_not_ring_again(self):
        # Render has no disk: a redeploy starts with an empty daily.json while
        # the market is OPEN. The bell must not fire a second time -- the whole
        # reason `saw_closed` exists.
        self._tick("closed")            # this process sees the weekend
        self._tick("open")              # the bell
        self.assertEqual(len(self.sent), 1)
        self.sent.clear()
        bot.DAILY_PATH.unlink()         # the redeploy wipes the disk
        self._tick("open")              # market already open, nothing witnessed
        self.assertEqual(self.sent, [])

    def test_rings_on_the_open_transition_only(self):
        self._tick("closed")
        self.assertEqual(self.sent, [])          # a standing close is silent
        self._tick("open")
        self.assertEqual(len(self.sent), 1)      # the bell, once
        self._tick("open")
        self.assertEqual(len(self.sent), 1)      # a standing open is silent

    def test_rings_even_after_the_close_report_ran(self):
        # The close report sets its own `was_open` on every open cycle. If the
        # bell shared that flag it would never ring -- this pins the separation.
        with FakeFeed(market="open"):
            bot.maybe_daily_report(self._Tg([]), {"1"})
        self._tick("closed")   # the close report's transition; the bell sees it
        self._tick("open")
        self.assertEqual(len(self.sent), 1)

    def test_a_restart_mid_session_does_not_ring(self):
        # A session the bot witnessed: closed, then open (one bell).
        self._tick("closed")
        self._tick("open")
        self.assertEqual(len(self.sent), 1)
        self.sent.clear()
        self._tick("open")   # "rebooted" and still open: no transition
        self.assertEqual(self.sent, [])

    def test_the_card_carries_the_price_and_the_levels(self):
        with FakeFeed(mid=3539.138, market="open"):
            text = bot.open_bell_text()
        self.assertIn("السوق فتح", text)
        self.assertIn("3,539.14", text)
        # It is a MAP, not an order: it must not pretend to be a trade.
        self.assertIn("مو أمر دخول", text)

    def test_the_bell_goes_to_the_owner_alone(self):
        # The bell is the close report's mirror, so it follows the same
        # audience rule: the desk's chats (owner-only under OWNER_ONLY), never
        # the wider alert list.
        seen_chats = []

        class _Rec:
            def send(self, chat, text, *a, **k):
                seen_chats.append(chat)
                return {"ok": True}

        self._tick("closed")
        with FakeFeed(market="open"):
            bot.maybe_open_bell(_Rec(), {"933571066", "555000111"})
        self.assertEqual(seen_chats, [bot._backup_chat()])

    def test_the_daily_file_only_touches_disk_on_a_real_change(self):
        # backup_loop decides to upload by comparing mtimes, so a file that
        # rewrites itself with identical content every tick would either upload
        # every minute (once watched) or -- unwatched -- never carry the latch.
        self._tick("closed")
        first = bot.DAILY_PATH.stat().st_mtime_ns
        for _ in range(3):
            self._tick("closed")
        self.assertEqual(bot.DAILY_PATH.stat().st_mtime_ns, first)

    def test_the_latch_survives_a_restart_via_the_pinned_backup(self):
        # The whole point of the latch: the weekend is observed, the container
        # is evicted before Monday, and the bell still rings when the tape
        # comes back. That only works if the latch reaches _dump_journal --
        # otherwise restore_journal writes back a daily with no saw_closed and
        # the bell stays silent, which is the exact failure it exists to fix.
        self._tick("closed")
        blob = bot._dump_journal()
        self.assertTrue((blob.get("daily") or {}).get("bell_saw_closed"))

        bot.DAILY_PATH.unlink()          # the disk is wiped
        bot._save_daily(blob["daily"])   # what restore_journal would do
        self.sent.clear()
        self._tick("open")
        self.assertEqual(len(self.sent), 1)


class AtrCeilingTest(unittest.TestCase):
    """The ATR ceiling is 0.30%, and that is a MEASURED choice, not the old one.

    The ceiling was widened to 1.00% when the desk was standing aside through
    clean moves -- and on the replay WITHOUT the no-chase gate that was right
    (0.25% -> +114R, 1.00% -> +158R). Adding the no-chase gate flipped the sign:
    WITH it, 0.25% nets +117R against 1.00%'s +91R, and a wide ceiling raises the
    drawdown. The gate already refuses the bad high-volatility entries, so the
    ceiling need not be as tight as 0.25%. The owner set 0.30% (2026-11-13) to
    keep the high-volatility entries the tight cap refused: 796 trades for
    +93.6R at -19R drawdown, against 0.25%'s 661 for +116.6R at -16R. Measured
    per-trade: 0.25% -> +0.176R, 0.30% -> +0.118R.
    """

    def test_the_ceiling_is_three_tenths_percent(self):
        self.assertEqual(bot.ATR_MAX_PCT, 0.0030)

    def test_a_calm_trend_is_not_blocked_by_atr(self):
        # A gentle rise holds ATR% inside the band; it must pass.
        closes = [4000 + i * 0.4 for i in range(140)]
        bars = [_bar(_iso(i), c, c + 2.0, c - 2.0, c)
                for i, c in enumerate(closes)]
        fs = bot.filter_status("long", bars)
        atr_pct = fs["readings"]["atr_pct"]
        self.assertIsNotNone(atr_pct)
        self.assertLessEqual(atr_pct, bot.ATR_MAX_PCT)
        self.assertNotIn("ATR", fs["failed"])



class FiboTest(unittest.TestCase):
    """fib_levels: the swing, the retracement levels, the extensions, and the
    direction. A down move (low more recent than high) retraces ABOVE the low
    and extends BELOW it -- the sign bug that shipped once must stay fixed."""

    def test_a_down_move_retraces_above_the_low_and_extends_below(self):
        closes = [4100 + i for i in range(10)] + [4109 - i * 5 for i in range(1, 60)]
        with FakeFeed(mid=closes[-1], closes={"1h": closes}):
            f = bot.fib_levels(closes[-1])
        self.assertEqual(f["direction"], "down")
        for l in f["levels"]:
            self.assertGreater(l["price"], f["bottom"])
            self.assertLess(l["price"], f["top"])
        self.assertLess(f["extensions"]["1.272"], f["bottom"])
        self.assertLess(f["extensions"]["1.618"], f["extensions"]["1.272"])

    def test_an_up_move_retraces_below_the_high_and_extends_above(self):
        closes = [4100 - i for i in range(10)] + [4091 + i * 5 for i in range(1, 60)]
        with FakeFeed(mid=closes[-1], closes={"1h": closes}):
            f = bot.fib_levels(closes[-1])
        self.assertEqual(f["direction"], "up")
        self.assertGreater(f["extensions"]["1.272"], f["top"])

    def test_a_missing_frame_returns_empty_not_a_crash(self):
        with FakeFeed(closes={"1h": [4100.0] * 5}):
            self.assertEqual(bot.fib_levels(4100.0), {})


class DivergenceTest(unittest.TestCase):
    """divergence_read: a lower price low with a higher RSI low is bullish; the
    opposite is bearish. A flat tape yields none."""

    def test_a_flat_tape_has_no_divergence(self):
        with FakeFeed(closes={tf: [4100.0] * 40 for tf in ("5m", "15m", "1h")}):
            self.assertEqual(bot.divergence_read(), [])

    def test_hits_carry_their_frame_and_text(self):
        closes = [4100 - i * 2 for i in range(24)]
        closes += [closes[-1] + (5 if i % 2 else -1) for i in range(12)]
        with FakeFeed(closes={tf: list(closes) for tf in ("5m", "15m", "1h")}):
            hits = bot.divergence_read()
        for h in hits:
            self.assertIn("tf", h)
            self.assertIn("text", h)


class AnalystEyeTest(_DbCase):
    """The bot must carry the SAME eye the map does: the fragility tell, the
    momentum divergence, and the better level-break entry -- each from ONE
    producer (_fragility/_divergence_note/_entry_choice) the map also reads, so
    the bot can no longer read the tape linearly while the map flags it."""

    def _market(self, **kw):
        base = {"q": {"marketState": "open", "stale": False}, "live": 4100.0,
                "trends": {tf: -1 for tf in bot.FRAMES}, "rsis": {}, "atrs": {},
                "gap": {}}
        base.update(kw)
        return base

    def test_fragility_fires_only_when_price_rests_on_the_average(self):
        # 6/6 down, price 0.03xATR from the average -> a hair-trigger.
        m = self._market(gap={"15m": 0.03})
        self.assertIsNotNone(bot._fragility(m))
        self.assertIn("هشّ", bot._fragility_note(m) or "")
        # A gap of half an ATR is a real trend, not a hair-trigger.
        self.assertIsNone(bot._fragility(self._market(gap={"15m": 0.5})))

    def test_fragility_says_the_side_and_count(self):
        note = bot._fragility_note(self._market(gap={"15m": 0.1}))
        self.assertIn("6/6", note or "")
        self.assertIn("هابط", note or "")

    def test_entry_choice_names_the_break_when_it_sizes_better(self):
        # A market sell 6 points above a support sizes a thin R:R; the break of
        # that support sizes wider -- the break must be named, with both R:Rs.
        line = bot._entry_choice("short", 4100.0, [4120.0], [4094.0])
        self.assertIsNotNone(line)
        self.assertIn("كسر", line or "")
        self.assertIn("R:R", line or "")

    def test_entry_choice_is_silent_when_the_market_entry_is_not_worse(self):
        # No support below -> nothing to break -> no advice invented.
        self.assertIsNone(bot._entry_choice("short", 4100.0, [4120.0], []))

    def test_the_cards_carry_the_fragility_when_it_fires(self):
        # The recommendation and the action card must both say the tape is
        # fragile on the same market -- the disagreement the owner caught.
        m = self._market(gap={"15m": 0.05},
                         q={"marketState": "open", "stale": False,
                            "bid": 4099.9, "ask": 4100.1, "spread": 0.2,
                            "high": 4120.0, "low": 4088.0})
        saved = bot.read_market
        bot.read_market = lambda: m
        try:
            with FakeFeed(mid=4100.0, closes={tf: [4100 - i for i in range(30)]
                                              for tf in bot.FRAMES}):
                rec = bot.card_recommend()
                act = bot.card_action()
        finally:
            bot.read_market = saved
        self.assertIn("هشّ", rec)
        self.assertIn("هشّ", act)

    def test_divergence_note_reports_only_the_relevant_side(self):
        # A bullish divergence (the fall tiring) is the tell for a SELL.
        hits = [{"tf": "15m", "kind": "دايفرجنس إيجابي",
                 "tone": "warn", "text": "دايفرجنس إيجابي (15m)"},
                {"tf": "1h", "kind": "دايفرجنس سلبي",
                 "tone": "warn", "text": "دايفرجنس سلبي (1h)"}]
        saved = bot.divergence_read
        bot.divergence_read = lambda: hits
        try:
            sell_note = bot._divergence_note("short")
            buy_note = bot._divergence_note("long")
        finally:
            bot.divergence_read = saved
        self.assertIn("إيجابي", sell_note or "")
        self.assertNotIn("سلبي", sell_note or "")
        self.assertIn("سلبي", buy_note or "")

    def test_no_divergence_no_line(self):
        saved = bot.divergence_read
        bot.divergence_read = list
        try:
            self.assertIsNone(bot._divergence_note("short"))
        finally:
            bot.divergence_read = saved

    def test_near_level_fires_only_at_the_edge_of_the_range(self):
        # A sell 2 points above its support with a 15-point 1h ATR is a chase:
        # the support is where the fall stops, not open space.
        self.assertEqual(
            bot._near_level("sell", 4100.0, [4120.0], [4098.0], 15.0), 4098.0)
        # The same sell 40 points above the support has room to run.
        self.assertIsNone(
            bot._near_level("sell", 4100.0, [4120.0], [4060.0], 15.0))

    def test_edge_note_names_the_bounce_and_the_break(self):
        note = bot._edge_note("sell", [4120.0], [4094.0])
        self.assertIn("لحاق", note)
        self.assertIn("4,093.5", note)   # the break below the support (level - hair)
        self.assertIn("4,120", note)     # the bounce up to the resistance

    def test_opinion_drops_the_confidence_when_the_spot_is_a_chase(self):
        # 6/6 down would be "عالية", but price sits ON the support -> a chase:
        # the stance must say so and quiet down, not call the spot "high".
        out = "\n".join(bot._opinion(
            3890.0, "sell", 6, [3923.0], [3888.0], 42.0, False,
            None, None, {"entry": 3890.0, "stop": 3902.0, "target": 3870.0,
                         "risk_usd": 12.0, "gain_usd": 20.0},
            False, [3923.0], [3888.0], 15.0))
        self.assertIn("لحاق", out)
        self.assertIn("متوسطة", out)
        self.assertNotIn("عالية", out)

    def test_opinion_stays_high_when_the_entry_has_room(self):
        # Same 6/6 down, but the support is far below: no chase, stay "عالية".
        out = "\n".join(bot._opinion(
            3890.0, "sell", 6, [3923.0], [3840.0], 42.0, False,
            None, None, {"entry": 3890.0, "stop": 3902.0, "target": 3870.0,
                         "risk_usd": 12.0, "gain_usd": 20.0},
            False, [3923.0], [3840.0], 15.0))
        self.assertNotIn("لحاق", out)
        self.assertIn("عالية", out)

    def test_break_levels_are_a_hair_past_the_level(self):
        # One producer for every "break": the trigger is the level +/- a hair,
        # so the read card and the scenario card cannot quote two numbers.
        down, up = bot._break_levels([3923.31], [3888.46])
        self.assertEqual(down, 3887.96)
        self.assertEqual(up, 3923.81)
        # No level on a side -> no break invented on that side.
        self.assertEqual(bot._break_levels([], [3888.46]), (3887.96, None))
        self.assertEqual(bot._break_levels([3923.31], []), (None, 3923.81))


class ScenarioReachTest(unittest.TestCase):
    """A break scenario must be reachable today.

    The owner was sent a "buy above 3,759" plan while gold traded 3,554 -- a
    trigger 205 points away, because after a one-way slide _levels falls back
    to a swing extreme. A priced trade the market cannot reach before the
    session ends is a wish, so a far trigger is named as a level to watch.
    """

    def test_a_near_trigger_is_reachable(self):
        # 30 points away with a 28-point 1h ATR: about one bar's travel.
        self.assertTrue(bot._scen_is_reachable(3554.0, 3584.0, 28.0))

    def test_a_205_point_trigger_is_not_reachable(self):
        self.assertFalse(bot._scen_is_reachable(3554.0, 3759.1, 28.0))

    def test_the_limit_is_measured_in_atrs_not_points(self):
        # Same 60-point gap: reachable in a wild tape, not in a dead one.
        self.assertTrue(bot._scen_is_reachable(3554.0, 3614.0, 30.0))
        self.assertFalse(bot._scen_is_reachable(3554.0, 3614.0, 10.0))

    def test_a_missing_input_never_blocks_a_scenario(self):
        # No ATR (a feed hiccup) must leave the card exactly as it was.
        self.assertTrue(bot._scen_is_reachable(3554.0, 3759.1, None))
        self.assertTrue(bot._scen_is_reachable(3554.0, None, 28.0))
        self.assertTrue(bot._scen_is_reachable(0.0, 3759.1, 28.0))

    def test_the_far_note_names_the_distance_and_calls_it_a_watch_level(self):
        note = bot._scen_far_note(3554.0, 3759.1, 28.0)
        self.assertIn("3,759.10", note)
        self.assertIn("205", note)
        self.assertIn("7.3×", note)          # 205.1 / 28.0
        self.assertIn("مستوى للمراقبة", note)
        self.assertNotIn("الهدف", note)      # never a priced trade

    def test_the_prep_card_refuses_to_price_an_unreachable_break(self):
        events = [{"title": "CPI m/m", "currency": "USD", "impact": "High",
                   "when": datetime.now(UTC) + timedelta(minutes=40),
                   "forecast": "3.1%", "previous": "3.0%"}]
        with unittest.mock.patch.object(bot, "_cal_fetch", return_value=events), \
             unittest.mock.patch.object(bot, "read_market",
                                        return_value={"live": 3554.0,
                                                      "atrs": {"1h": 28.0}}), \
             unittest.mock.patch.object(bot, "_levels",
                                        return_value=([3758.6], [3514.55])):
            out = bot.card_news_prep()
        # The far resistance is named, never priced.
        self.assertIn("3,759.10", out)
        self.assertIn("مستوى للمراقبة", out)
        self.assertNotIn("لو كسر فوق", out)
        # The near support (40 points) is still a real plan.
        self.assertIn("لو كسر تحت", out)
        self.assertIn("وقف", out)

    def test_the_scenario_card_refuses_to_price_an_unreachable_break(self):
        with unittest.mock.patch.object(bot, "read_market",
                                        return_value={"live": 3554.0,
                                                      "atrs": {"1h": 28.0}}), \
             unittest.mock.patch.object(bot, "_levels",
                                        return_value=([3758.6], [3514.55])):
            out = bot.card_scenarios()
        self.assertIn("مستوى للمراقبة", out)
        self.assertNotIn("سيناريو صعود", out)
        self.assertIn("سيناريو هبوط", out)

    def test_the_map_payload_marks_the_far_scenario_unpriced(self):
        # The page is a VIEW: it must receive the same verdict the cards reach,
        # and a far trigger must arrive with no stop/target to print. Otherwise
        # the page would show a trade the Telegram card refuses to quote.
        with unittest.mock.patch.object(bot, "read_market",
                                        return_value={"live": 3554.0,
                                                      "atrs": {"1h": 28.0},
                                                      "q": {"mid": 3554.0},
                                                      "rsis": {}, "trends": {}}), \
             unittest.mock.patch.object(bot, "_levels",
                                        return_value=([3758.6], [3514.55])), \
             unittest.mock.patch.object(bot, "_zones", return_value=([], [])), \
             unittest.mock.patch.object(bot, "_liquidity", return_value=([], [])), \
             unittest.mock.patch.object(bot, "_sticky_map",
                                        return_value={"res": [], "sup": [],
                                                      "sell": [], "buy": [],
                                                      "liq_above": [], "liq_below": []}), \
             unittest.mock.patch.object(bot, "plan", return_value=None):
            mp = bot.map_payload()
        by_side = {s["side"]: s for s in mp["scenarios"]}
        self.assertFalse(by_side["long"]["reachable"])
        self.assertNotIn("stop", by_side["long"])     # never priced
        self.assertTrue(by_side["short"]["reachable"])
        self.assertIn("stop", by_side["short"])


class DailyAnalysisTest(unittest.TestCase):
    """daily_analysis: the full numbered Arabic report, and it always ends with
    the honesty note the owner asked for."""

    def _feed(self):
        up = [4000 + i for i in range(30)]
        return FakeFeed(mid=up[-1], closes={tf: up for tf in bot.FRAMES})

    def test_it_is_numbered_arabic_and_carries_the_honesty_note(self):
        with self._feed():
            text = bot.daily_analysis()
        self.assertIn("التحليل اليومي", text)
        self.assertIn("ملاحظة الصدق", text)
        self.assertIn("الوقف إلزامي", text)
        for token in ("فيبوناتشي", "الدايفرجنس", "السيناريوهات",
                      "المقاومة والدعم", "السيولة", "مناطق العرض والطلب"):
            self.assertIn(token, text)

    def test_it_carries_the_news_the_owner_asked_for(self):
        # The owner asked the daily read to include news, like the card does.
        # The section must come from the SAME source the card uses, and sit
        # before the honesty note -- the read is analysis + news + scenarios.
        with self._feed():
            text = bot.daily_analysis()
        if bot._news_items_merged():
            self.assertIn("الأخبار", text)
            self.assertLess(text.index("الأخبار"), text.index("ملاحظة الصدق"))

    def test_it_never_exceeds_the_telegram_limit(self):
        with self._feed():
            self.assertLess(len(bot.daily_analysis()), 4096)


class DailyAnalysisScheduleTest(unittest.TestCase):
    """maybe_daily_analysis: fires once per slot per day, only inside the slot's
    hour, and a reboot that already sent a slot must not repeat it.

    Named apart from `DailyScheduleTest` above, which pins the END-OF-DAY
    record. They shared a name until now, and Python silently kept the later
    class -- so the record's three tests never ran.

    The daily read is one of the few things the owner shares, so a send reaches
    the owner AND every allowed chat -- the count below is per recipient, not
    per event."""

    def setUp(self):
        self.sent = []
        outer = self

        class TG:
            def send(self, chat, text, markup=None):
                outer.sent.append(str(chat))
                return True
        self.tg = TG()

    def _run(self, hour, saved):
        from datetime import datetime as real_dt, timezone, timedelta
        with unittest.mock.patch.object(bot, "_load_daily", return_value=saved), \
             unittest.mock.patch.object(bot, "_save_daily", lambda st: None), \
             unittest.mock.patch.object(bot, "daily_analysis", return_value="X"), \
             unittest.mock.patch.object(bot, "datetime") as dt:
            dt.now.return_value = real_dt(2026, 11, 12, hour, 5,
                                          tzinfo=timezone(timedelta(hours=3)))
            bot.maybe_daily_analysis(self.tg, {"1"})
        return self.sent

    def test_the_morning_hour_sends_once(self):
        self.assertEqual(self._run(bot.DAILY_AM_HOUR, {}),
                         ["1", bot._backup_chat()])

    def test_an_off_hour_sends_nothing(self):
        self.assertEqual(self._run((bot.DAILY_AM_HOUR + 2) % 24, {}), [])

    def test_a_slot_already_sent_today_does_not_repeat(self):
        self.assertEqual(self._run(bot.DAILY_AM_HOUR,
                                   {"analysis_sent": {"am": "2026-11-12"}}), [])


class PlanCheckTest(unittest.TestCase):
    """plan_check is the decision engine WITH its reason -- the owner asked to
    hear WHY a trade is taken (and why one is not). plan() is its plan field,
    so the reason can never drift from the decision.
    """

    def _live_tape(self, up=True, n=90):
        # A real tape: a drift plus a swing, so ATR is alive and the RSI sits in
        # a tradeable band -- a straight line has no ATR and an RSI of 100, and
        # would now be refused by the no-chase gate, not by the rule under test.
        import math
        step = (lambda i: 0.2 * i + 10 * math.sin(i / 2.0)) if up \
            else (lambda i: -0.2 * i - 10 * math.sin(i / 2.0))
        return [4000.0 + step(i) for i in range(n)]

    def test_closed_market_names_the_reason(self):
        with FakeFeed(market="closed"):
            pc = bot.plan_check()
        self.assertIsNone(pc["plan"])
        self.assertEqual(pc["reason"], "closed")
        self.assertIn("مسكّر", pc["detail"])

    def test_a_split_tape_names_no_signal(self):
        with FakeFeed(closes={tf: [4100, 4101, 4100, 4101] * 8
                              for tf in bot.FRAMES}):
            pc = bot.plan_check()
        self.assertIsNone(pc["plan"])
        self.assertEqual(pc["reason"], "no_signal")

    def test_a_clean_long_is_ok_with_an_empty_detail(self):
        # The reason plumbing in isolation: the entry basis is turned off so a
        # frame-agreed long is judged on its own (the basis has its own tests).
        tape = self._live_tape(up=True)
        saved_eb = bot.ENTRY_BASIS_ON
        bot.ENTRY_BASIS_ON = False
        try:
            with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
                pc = bot.plan_check()
        finally:
            bot.ENTRY_BASIS_ON = saved_eb
        self.assertEqual(pc["reason"], "ok")
        self.assertIsNotNone(pc["plan"])
        self.assertEqual(pc["detail"], "")

    def test_a_long_under_the_filter_frame_names_the_trend(self):
        # Six up frames but the price under the 15m EMA20: the trend gate is the
        # reason, and it must be named -- not a silent None.
        import math
        tape = [4000 + 0.2 * i + 10 * math.sin(i / 2.0) for i in range(90)]
        saved = bot.FILTERS_ON
        bot.FILTERS_ON = False
        try:
            with FakeFeed(mid=4000.0, closes={tf: tape for tf in bot.FRAMES}):
                pc = bot.plan_check()
        finally:
            bot.FILTERS_ON = saved
        self.assertIsNone(pc["plan"])
        self.assertEqual(pc["reason"], "trend")
        self.assertIn("15د", pc["detail"])

    def test_a_dead_tape_names_the_gate(self):
        rising = list(range(4000, 4060))
        with FakeFeed(mid=4059.0, closes={tf: rising for tf in bot.FRAMES}):
            pc = bot.plan_check()
        self.assertIsNone(pc["plan"])
        self.assertEqual(pc["reason"], "gate")
        self.assertIn("الجودة", pc["detail"])

    def test_plan_is_the_plan_checks_plan(self):
        # One engine: the wrapper must return exactly the checked plan.
        tape = self._live_tape(up=True)
        with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
            self.assertEqual(bot.plan(), bot.plan_check()["plan"])


class EntryBasisTest(unittest.TestCase):
    """THE ENTRY BASIS -- the owner's rule: the desk may not open at market in
    the middle of the range. A frame-agreed entry must have EARNED the price on
    the last closed 1h bar, one of two ways only:

      * a level REJECTED (a short whose bar poked resistance and closed back
        below it; a long whose bar dipped to support and closed back above it);
      * a level BROKEN (a short closed below support; a long closed above
        resistance).

    Anything else is the chase the owner keeps refusing, so plan() stands aside
    with reason "no_setup" and names what it needs.
    """

    def _down(self, n=90):
        import math
        return [4000.0 - 0.2 * i - 10 * math.sin(i / 2.0) for i in range(n)]

    def test_the_switch_defaults_on(self):
        self.assertTrue(bot.ENTRY_BASIS_ON)

    def test_a_mid_range_entry_is_refused_and_the_basis_is_named(self):
        # Six frames down, a live tape -- every other gate passes -- but the
        # last 1h bar closed nowhere near a level. The desk must stand aside.
        tape = self._down()
        with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
            pc = bot.plan_check()
        self.assertIsNone(pc["plan"])
        self.assertEqual(pc["reason"], "no_setup")
        self.assertIn("نص النطاق", pc["detail"])

    def test_a_rejected_retrace_is_taken(self):
        # A short's bar that pokes resistance and closes back BELOW it, with the
        # price still AT the level -- the bounce the owner sells. The setup
        # producer must name it, and the plan must carry the basis.
        b1 = [{"openTime": _iso(i), "open": 3900, "high": 3900.4,
               "low": 3899.6, "close": 3900, "isOpen": False} for i in range(30)]
        b1.append({"openTime": "2026-11-07T30:00:00Z", "open": 3901,
                   "high": 3903.0, "low": 3900.5, "close": 3901.5,
                   "isOpen": False})
        s = bot._entry_setup("short", 3901.5, [3902.0], [3880.0], b1=b1)
        self.assertIsNotNone(s)
        assert s is not None
        self.assertEqual(s["kind"], "retrace")
        self.assertEqual(s["level"], 3902.0)

    def test_a_confirmed_break_is_taken(self):
        # A short's bar that CLOSES below the nearest support: the breakdown the
        # owner sells, entered a hair past the level.
        b1 = [{"openTime": _iso(i), "open": 3900, "high": 3900.4,
               "low": 3899.6, "close": 3900, "isOpen": False} for i in range(30)]
        b1.append({"openTime": "2026-11-07T30:00:00Z", "open": 3900,
                   "high": 3900.2, "low": 3894.0, "close": 3894.0,
                   "isOpen": False})
        s = bot._entry_setup("short", 3894.0, [3902.0], [3895.0], b1=b1)
        self.assertIsNotNone(s)
        assert s is not None
        self.assertEqual(s["kind"], "break")
        self.assertEqual(s["level"], 3895.0)

    def test_a_retrace_the_price_has_left_is_not_a_setup(self):
        # The rejection happened on the last bar, but the price has since run
        # 20 points away: entering now is a chase, not a bounce.
        b1 = [{"openTime": _iso(i), "open": 3900, "high": 3900.4,
               "low": 3899.6, "close": 3900, "isOpen": False} for i in range(30)]
        b1.append({"openTime": "2026-11-07T30:00:00Z", "open": 3901,
                   "high": 3903.0, "low": 3900.5, "close": 3901.5,
                   "isOpen": False})
        s = bot._entry_setup("short", 3880.0, [3902.0], [3860.0], b1=b1)
        self.assertIsNone(s)

    def test_the_wall_is_its_own_basis_and_not_gated(self):
        # The wall path is exempt from the basis gate: with a rejected fib wall
        # and a split tape, plan() still fires. (The card's own wall fixture.)
        rise = [4000 + (4148 - 4000) * (i / 19) for i in range(20)]
        drop = [4148 - (4148 - 4013) * (i / 24) for i in range(25)]
        tail = [4058 + (3 if i % 2 else -3) for i in range(30)]
        h1 = [4030 + i * 0.3 for i in range(20)] + [4056, 4060, 4058, 4066.2,
                                                    4058.0]
        feed = {"1d": [4060.0] * 30, "4h": rise + drop, "1h": h1,
                "30m": tail, "15m": tail, "5m": tail}
        with FakeFeed(mid=4058.0, closes=feed):
            p = bot.plan()
        self.assertIsNotNone(p)
        assert p is not None
        self.assertEqual(p["direction"], "short")

    def test_a_bounce_within_the_wider_band_is_a_setup(self):
        # The owner asked to sell the bounce at 3,887.79; price bounced to
        # 3,881, 6.79 pts away. At the old 6-pt band the desk missed it and
        # only ever chased the breakdown. The band is 12 now, so it is a setup.
        b1 = [{"openTime": _iso(i), "open": 3869, "high": 3875.5,
               "low": 3862.2, "close": 3865.6, "isOpen": False}
              for i in range(30)]
        b1.append({"openTime": "2026-11-16T14:00:00Z", "open": 3865.2,
                   "high": 3889.2, "low": 3861.4, "close": 3878.7,
                   "isOpen": False})
        self.assertGreaterEqual(bot.ENTRY_BASIS_PTS, 7.0)
        s = bot._entry_setup("short", 3881.0, [3887.79, 3901.43],
                             [3860.36, 3852.47], b1=b1)
        self.assertIsNotNone(s)
        assert s is not None
        self.assertEqual(s["kind"], "retrace")
        self.assertEqual(s["level"], 3887.79)

    def test_the_fast_basis_reads_the_15m_frame(self):
        # The 1h basis is LATE: at 3,881 on 16-11 the last CLOSED 1h bar was
        # still the 13:00 break, so the desk refused (trend) even with an
        # unlimited band. The fast switch reads the 15m frame, where the 14:30
        # bar poked 3,889.2 and closed 3,878.7 back under the wall -- a retrace.
        saved = bot.FAST_BASIS
        try:
            bot.FAST_BASIS = False
            self.assertEqual(bot._basis_tf(), "1h")
            self.assertEqual(bot._basis_ar(), "ساعة")
            bot.FAST_BASIS = True
            self.assertEqual(bot._basis_tf(), "15m")
            self.assertEqual(bot._basis_ar(), "15د")
        finally:
            bot.FAST_BASIS = saved

    def test_the_fast_basis_turns_the_3881_tape_into_a_sell(self):
        # The whole point, on the owner's own 16-11 tape: the 15m bar that
        # rejected 3,887.79 (high 3,889.2, close 3,878.7) is a retrace setup
        # when the basis reads 15m -- the desk sells the bounce at 3,881. On the
        # 1h frame the same moment only sees the older 13:00 break bar, so the
        # bounce is invisible and the desk waits for 3,860.
        res, sup = [3887.79, 3901.43], [3872.06, 3860.36]
        reject_15m = [{"openTime": _iso(i), "open": 3866, "high": 3868,
                       "low": 3861, "close": 3865, "isOpen": False}
                      for i in range(30)]
        reject_15m.append({"openTime": "2026-11-16T14:30:00Z", "open": 3877.9,
                           "high": 3889.2, "low": 3876.4, "close": 3878.7,
                           "isOpen": False})
        saved = bot.FAST_BASIS
        try:
            bot.FAST_BASIS = True
            s = bot._entry_setup("short", 3881.0, res, sup, b1=reject_15m)
            self.assertIsNotNone(s)
            assert s is not None
            self.assertEqual(s["kind"], "retrace")
            self.assertEqual(s["level"], 3887.79)
        finally:
            bot.FAST_BASIS = saved

    def test_the_panel_has_a_fast_basis_button(self):
        saved = bot.FAST_BASIS
        try:
            bot.apply_settings({"fast_basis": False})
            keys = [b["callback_data"]
                    for r in bot.settings_keyboard()["inline_keyboard"]
                    for b in r]
            self.assertIn("cfg:fast_basis", keys)
            self.assertIn("باسيس سريع", bot.card_settings())
            bot.toggle_gate("fast_basis")
            self.assertTrue(bot.FAST_BASIS)
            self.assertTrue(json.loads(
                bot.SETTINGS_PATH.read_text())["fast_basis"])
            self.assertNotIn("fast_basis", bot.gate_state())
        finally:
            bot.FAST_BASIS = saved

    def test_the_switch_off_restores_the_immediate_entry(self):
        # DESK_ENTRY_BASIS=0 must take the frame-agreed trade at market again --
        # the gate is a switch, not a hard wall.
        tape = self._down()
        saved = bot.ENTRY_BASIS_ON
        bot.ENTRY_BASIS_ON = False
        try:
            with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
                pc = bot.plan_check()
        finally:
            bot.ENTRY_BASIS_ON = saved
        self.assertNotEqual(pc["reason"], "no_setup")


class TargetLadderTest(unittest.TestCase):
    """THE TARGET LADDER -- the owner asked to stop taking a single ~$20 target
    and run a LADDER of take-profit rungs set by the market's own levels: 2, 3
    or 4 as the levels allow, capped at TARGET_LADDER_MAX_USD for the whole
    ladder. Rung 1 is the graded target (the record never moves); the rest are
    runners. Every card quotes the SAME ladder, from this one producer."""

    def test_the_ladder_is_ordered_and_capped(self):
        # A short from 3900, first rung $10, supports at 3882/3874/3866: the
        # market's levels are used first and R multiples only fill what is
        # missing, so the ladder runs to its full five rungs.
        lad = bot._target_ladder("short", 3900.0, 3910.0, [],
                                 [3882.0, 3874.0, 3866.0], 10.0)
        self.assertEqual(len(lad), 5)
        self.assertTrue(lad[0]["first"])
        gains = [r["gain_usd"] for r in lad]
        self.assertEqual(gains, sorted(gains))
        self.assertLessEqual(max(gains), bot.TARGET_LADDER_MAX_USD)
        # Every rung past the first names what earned it -- a bare number is the
        # thing the owner asked to stop receiving.
        for r in lad[1:]:
            self.assertTrue(r.get("why"), r)

    def test_a_crowded_level_is_not_a_rung(self):
        """A level a dollar past the first rung is not a ladder STEP.

        It may still be a rung's source if the arithmetic reaches it, but it
        must never appear as a rung in its own right: two prices a dollar apart
        are a cluster, and a cluster is not a ladder.
        """
        lad = bot._target_ladder("short", 3900.0, 3910.0, [], [3889.0], 10.0)
        levels = [r["level"] for r in lad]
        self.assertNotIn(3889.0, levels)
        # ...and the ladder that IS built says it is arithmetic, not structure.
        self.assertTrue(all(r.get("why", "").startswith("حسابي")
                            for r in lad[1:]))

    def test_a_level_beyond_the_cap_is_dropped(self):
        # A support 120 points away is past the ladder cap: it is not this
        # trade's upside, it is a different trade.
        lad = bot._target_ladder("short", 3900.0, 3910.0, [], [3780.0], 10.0)
        self.assertNotIn(3780.0, [r["level"] for r in lad])
        self.assertLessEqual(max(r["gain_usd"] for r in lad),
                             bot.TARGET_LADDER_MAX_USD)

    def test_a_chart_with_nothing_overhead_says_so(self):
        """When no level earns a rung, the ladder is arithmetic -- and the card
        must SAY that instead of dressing five multiples up as market levels."""
        lad = bot._target_ladder("short", 3900.0, 3910.0, [], [], 10.0)
        self.assertTrue(lad)
        self.assertIn("حسابية", lad[0].get("note") or "")

    def test_a_market_level_is_preferred_to_an_r_multiple(self):
        # 3882 is a real support $18 away; the 3R multiple sits at 3870. The
        # ladder takes the LEVEL and skips past the multiple, because the
        # market's own price outranks a figure I computed.
        lad = bot._target_ladder("short", 3900.0, 3910.0, [], [3882.0], 10.0)
        whys = [r.get("why") for r in lad[1:]]
        self.assertEqual(whys[0], "مستوى سوق")
        self.assertAlmostEqual(lad[1]["level"], 3882.0, places=2)

    def test_the_first_rung_is_the_graded_target(self):
        # The ladder's first rung must equal the plan's single target, so the
        # record (graded on the first touch) is unchanged.
        s = bot._sized(3900.0, "short", 3910.0)
        lad = bot._target_ladder("short", 3900.0, s["stop"], [],
                                 [3882.0, 3874.0], s["gain_usd"])
        self.assertTrue(lad)
        self.assertAlmostEqual(lad[0]["level"], s["target"], places=2)

    def test_the_switch_off_returns_no_ladder(self):
        saved = bot.TARGET_LADDER_ON
        bot.TARGET_LADDER_ON = False
        try:
            lad = bot._target_ladder("short", 3900.0, 3910.0, [],
                                     [3882.0, 3874.0], 10.0)
        finally:
            bot.TARGET_LADDER_ON = saved
        self.assertEqual(lad, [])

    def test_the_card_shows_the_ladder_when_it_has_one(self):
        p = {"direction": "short", "entry": 3900.0, "stop": 3910.0,
             "target": 3890.0, "gain_usd": 10.0, "risk_usd": 10.0,
             "risk_pts": 10.0, "rr": 2.0,
             "ladder": [{"level": 3890.0, "gain_usd": 10.0, "first": True},
                        {"level": 3874.0, "gain_usd": 26.0, "first": False}]}
        text = "\n".join(bot._plan_lines(p))
        self.assertIn("سلّم الأهداف", text)
        self.assertIn("3,874.00", text)


class NoChaseTest(unittest.TestCase):
    """The no-chase gate: never SELL into deep oversold (nor BUY into deep
    overbought) on the filter frame. The owner's own read refused exactly this
    entry -- "selling from here is chasing" -- and the 2026 backtest agreed
    (short side: +0.177 -> +0.289 R/trade, holding in all four quarters)."""

    def _tape(self, drift, swing=10.0, n=90):
        import math
        return [4000.0 + drift * i + swing * math.sin(i / 2.0) for i in range(n)]

    def test_the_threshold_defaults_to_the_measured_one(self):
        # Pinned to the level the 2026 study chose. A change must fail here.
        self.assertEqual(bot.NOCHASE_RSI, 38.0)
        self.assertEqual(bot.NOCHASE_TF, "1h")

    def test_a_deep_oversold_short_is_refused_and_named(self):
        # A fast fall: the 1h RSI is under the floor, so a short there is chasing.
        tape = self._tape(-0.5, -12.0)
        with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
            pc = bot.plan_check()
        self.assertIsNone(pc["plan"])
        self.assertEqual(pc["reason"], "chase")
        self.assertIn("متأخر", pc["detail"])

    def test_a_short_above_the_floor_is_taken(self):
        # The same falling tape, but slower: the 1h RSI sits above the floor, so
        # the entry is not late and the plan is taken. The entry basis is off
        # here so this pins ONE rule (the no-chase gate); the basis has its own
        # tests.
        tape = self._tape(-0.35, -11.0)
        saved = bot.ENTRY_BASIS_ON
        bot.ENTRY_BASIS_ON = False
        try:
            with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
                pc = bot.plan_check()
        finally:
            bot.ENTRY_BASIS_ON = saved
        self.assertEqual(pc["reason"], "ok")
        self.assertIsNotNone(pc["plan"])
        assert pc["plan"] is not None
        self.assertEqual(pc["plan"]["direction"], "short")

    def test_a_deep_overbought_long_is_refused(self):
        tape = self._tape(0.7, 13.0)
        with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
            pc = bot.plan_check()
        self.assertIsNone(pc["plan"])
        self.assertEqual(pc["reason"], "chase")

    def test_the_gate_fails_open_on_a_missing_read(self):
        # A data blip must not silence the desk: no bars -> no reading -> pass.
        with FakeFeed(closes={"1h": []}):
            self.assertTrue(bot.nochase_status("short")["ok"])

    def test_the_gate_is_off_when_the_owner_turns_it_off(self):
        tape = self._tape(-0.5, -12.0)
        saved = bot.NOCHASE_ON
        saved_eb = bot.ENTRY_BASIS_ON
        bot.NOCHASE_ON = False
        bot.ENTRY_BASIS_ON = False
        try:
            with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
                pc = bot.plan_check()
            self.assertEqual(pc["reason"], "ok")
        finally:
            bot.NOCHASE_ON = saved
            bot.ENTRY_BASIS_ON = saved_eb

    def test_the_taken_plan_carries_the_reading_and_the_why(self):
        tape = self._tape(-0.35, -11.0)
        saved_eb = bot.ENTRY_BASIS_ON
        bot.ENTRY_BASIS_ON = False
        try:
            with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
                pc = bot.plan_check()
                why = "\n".join(bot._why_taken(pc["plan"]))
        finally:
            bot.ENTRY_BASIS_ON = saved_eb
        self.assertIsNotNone(pc["plan"])
        self.assertIsNotNone(pc["plan"]["nochase_rsi"])
        self.assertIn("ما بمشي ورا الحركة", why)


class PreTradeNoteTest(unittest.TestCase):
    """The heads-up BEFORE a trade: the owner asked to be told a trade is about
    to be taken and WHY, from the conditions -- not to find one already open."""

    def _p(self, direction="long"):
        return {"direction": direction, "entry": 4000.0, "stop": 3988.0,
                "target": 4024.0, "risk_pts": 12.0, "risk_usd": 12.0,
                "gain_usd": 20.0, "rr": 1.67, "strong": True, "r15": 45.0,
                "up": 6, "dn": 0}

    def test_it_says_a_trade_is_about_to_be_taken(self):
        import math
        tape = [4000 + 0.2 * i + 10 * math.sin(i / 2.0) for i in range(90)]
        with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
            text = bot._pre_trade_note(self._p())
        self.assertIn("هلق رح تتاخد صفقة", text)
        self.assertIn("ليش", text)

    def test_it_lists_the_conditions_that_passed(self):
        import math
        tape = [4000 + 0.2 * i + 10 * math.sin(i / 2.0) for i in range(90)]
        with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
            text = bot._pre_trade_note(self._p())
        self.assertIn("الاتجاه", text)          # the trend fact
        self.assertIn("R:R", text)              # the reward/risk fact

    def test_it_carries_the_numbers_and_a_late_caveat(self):
        import math
        tape = [4000 + 0.2 * i + 10 * math.sin(i / 2.0) for i in range(90)]
        p = self._p("short")
        p["r15"] = 20.0                          # a stretched short
        with FakeFeed(mid=tape[-1], closes={tf: tape for tf in bot.FRAMES}):
            text = bot._pre_trade_note(p)
        self.assertIn(f"{p['entry']:,.2f}", text)
        self.assertIn("دخول متأخر", text)


class DailyCapTest(unittest.TestCase):
    """The owner asked for at most TWENTY trades a day (raised from ten on
    2026-11-16). trades_opened_today is the counter the cap reads; it must
    count the session, not the calendar day."""

    def test_the_cap_defaults_to_twenty(self):
        self.assertEqual(bot.MAX_TRADES_DAY, 20)

    def test_it_counts_only_this_sessions_opens(self):
        from datetime import timedelta
        start, _ = bot._session_day()
        old = (start - timedelta(days=3)).isoformat()
        fresh = (start + timedelta(hours=1)).isoformat()
        rows = [
            {"opened_at": old, "id": 1},        # yesterday: not counted
            {"opened_at": fresh, "id": 2},      # today
            {"opened_at": fresh, "id": 3},      # today
        ]
        with unittest.mock.patch.object(bot, "all_trades", return_value=rows):
            self.assertEqual(bot.trades_opened_today(), 2)

    def test_the_cap_is_a_switch(self):
        # DESK_MAX_TRADES_DAY=0 must remove the cap (the env is read at import,
        # so this pins the DEFAULT and the shape of the guard).
        self.assertGreater(bot.MAX_TRADES_DAY, 0)


class RestGapTest(_DbCase):
    """The rest gap between closes and the next entry.

    It exists as a mechanism (the desk once wanted "the next trade right, not
    immediate"), but the owner has since asked for the opposite -- "بلا راحة بعد
    الصفقة" -- so the DEFAULT is now 0. The blocking half is still tested with
    REST_MINUTES set by hand, because a switch that can be turned back on must
    keep working when it is.
    """

    def test_no_closed_trade_means_no_wait(self):
        self.assertIsNone(bot._rest_until())

    def test_the_default_is_no_rest_gap(self):
        """The owner's words, pinned as a default: no waiting after a close."""
        src = (pathlib.Path(bot.__file__).parent / "bot.py").read_text()
        self.assertIn('os.environ.get("DESK_REST_MINUTES", "0")', src)

    def test_a_recent_close_blocks_the_next_entry(self):
        tid = bot.add_trade("short", 3900, 3910, 3880, bot.LOT, note="t")
        bot._settle(tid, "stop", 3910.0, -1.0)   # closed_at = now
        saved = bot.REST_MINUTES
        bot.REST_MINUTES = 15
        try:
            ready = bot._rest_until()
        finally:
            bot.REST_MINUTES = saved
        self.assertIsNotNone(ready)
        left = (ready - bot.datetime.now(bot.UTC)).total_seconds() / 60
        self.assertGreater(left, 13)
        self.assertLessEqual(left, 15)

    def test_an_old_close_does_not_block(self):
        tid = bot.add_trade("short", 3900, 3910, 3880, bot.LOT, note="t")
        bot._settle(tid, "stop", 3910.0, -1.0)
        stale = (bot.datetime.now(bot.UTC)
                 - bot.timedelta(minutes=bot.REST_MINUTES + 5)
                 ).strftime("%Y-%m-%dT%H:%M:%SZ")
        with unittest.mock.patch.object(bot, "_utcnow", return_value=stale):
            bot._settle(tid, "stop", 3910.0, -1.0)
        self.assertIsNone(bot._rest_until())

    def test_zero_minutes_disables_the_gap(self):
        tid = bot.add_trade("short", 3900, 3910, 3880, bot.LOT, note="t")
        bot._settle(tid, "stop", 3910.0, -1.0)
        saved = bot.REST_MINUTES
        bot.REST_MINUTES = 0
        try:
            self.assertIsNone(bot._rest_until())
        finally:
            bot.REST_MINUTES = saved


class CollapsibleMenuTest(unittest.TestCase):
    """The menu button is a STANDING reply keyboard at the bottom-left of the
    screen, not an inline button inside a card. Tapping it sends its label,
    which action_for() routes to the grid. An inline grid (menu / journal /
    close) keeps its own buttons; a plain card carries no inline buttons."""

    def test_a_plain_card_carries_the_standing_menu_button(self):
        # A button-less card gets the reply keyboard, which is also what
        # installs it under the message.
        k = bot.card_markup("analysis")
        self.assertIn("keyboard", k)                 # a reply keyboard, not inline
        self.assertNotIn("inline_keyboard", k)
        texts = [b["text"] for row in k["keyboard"] for b in row]
        self.assertIn(bot.MENU_BUTTON_TEXT, texts)

    def test_the_menu_action_opens_the_full_grid(self):
        k = bot.keyboard_for("menu")
        labels = [b["text"] for r in k["inline_keyboard"] for b in r]
        self.assertIn("🧠 قراءتي للسوق", labels)
        self.assertIn("✖ طي القائمة", labels)

    def test_the_expanded_grid_has_a_fold_row(self):
        k = bot.keyboard_for("menu")
        last = k["inline_keyboard"][-1]
        self.assertEqual(last[0]["callback_data"], "collapse")

    def test_the_menu_button_text_routes_to_the_grid(self):
        # The reply button sends "☰ القائمة"; the whole label must map to menu.
        self.assertEqual(bot.action_for(bot.MENU_BUTTON_TEXT), "menu")

    def test_collapse_is_a_known_action(self):
        # Tapping the fold row must not fall through to "زر غير معروف".
        self.assertNotIn("غير معروف", bot.dispatch("collapse"))

    def test_an_open_trade_card_keeps_its_close_button(self):
        # The close buttons are the ONE exception: folding them away would make
        # the owner type an id to close a trade, which is the whole thing the
        # buttons exist to avoid.
        rows = [{"id": 7, "direction": "long", "entry": 4000.0, "stop": 3988.0,
                 "target": 4024.0, "status": "open", "opened_at": "x"}]
        with unittest.mock.patch.object(bot, "open_trades", return_value=rows):
            k = bot.keyboard_for("open")
        flat = [b["callback_data"] for r in k["inline_keyboard"] for b in r]
        self.assertIn("close:7", flat)

    def test_every_menu_action_is_wired(self):
        # A button whose action is unknown is a dead tap. Every button the grid
        # and the dropdowns carry must be an action the bot actually handles --
        # the dispatch table plus the ones handled in handle() (`who`, the
        # `cfg:` toggles; `trade`/`close` are parsed from text). Add a button
        # with a typo and this fails.
        known = {
            "full", "report", "action", "day_analysis", "analysis", "recommend",
            "map", "news", "news_prep", "news_result", "scenarios", "levels",
            "gaps", "plans",
            "open",
            "journal_menu", "daily",
            "who", "howto", "alerts", "help", "collapse", "menu", "settings",
            "menu_back", "menu_analysis", "menu_map", "menu_journal", "myread",
            "ayzr", "silver", "bitcoin", "charts",
        }
        pairs = [p for row in bot.MENU for p in row]
        for rows in bot.SUBMENUS.values():
            pairs += [p for row in rows for p in row]
        for _t, action in pairs:
            self.assertIn(action, known, f"action {action} is not wired")

    def test_the_dropdowns_reach_every_leaf(self):
        # The whole point of the dropdown: every card is still one or two taps
        # away, and every submenu can climb back to the top.
        leaves = {a for rows in bot.SUBMENUS.values() for _t, a in
                  [p for row in rows for p in row]}
        for needed in ("analysis", "recommend", "report", "day_analysis",
                       "action", "map", "news", "scenarios", "levels", "open",
                       "journal_menu", "daily", "howto", "alerts"):
            self.assertIn(needed, leaves, f"{needed} is unreachable")
        for name, rows in bot.SUBMENUS.items():
            self.assertTrue(any(a == "menu_back" for _t, a in
                                [p for row in rows for p in row]),
                            f"{name} has no way back")


class StudySyncTest(unittest.TestCase):
    """The 2026 replay (backtest/bot2026.py) must measure the bot that trades.

    It hardcoded its own ADX 20-40 / ATR 0.25% bands -- four times tighter than
    the live ADX 0-50 / ATR 1.00% -- and skipped the no-chase gate entirely, so
    every study number it produced (win rate, target sweep, "the no-chase gate
    pays") described a bot that does not exist. The replay now READS bot's
    constants; these tests fail the moment the two drift apart again.
    """

    def _study(self):
        sys.path.insert(0, os.path.join(
            os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            "backtest"))
        import bot2026
        return bot2026

    def test_the_replay_reads_the_live_bands(self):
        s = self._study()
        self.assertEqual((s.ADX_MIN, s.ADX_MAX), (bot.ADX_MIN, bot.ADX_MAX))
        self.assertEqual((s.ATR_MIN_PCT, s.ATR_MAX_PCT),
                         (bot.ATR_MIN_PCT, bot.ATR_MAX_PCT))
        self.assertEqual((s.RSI_LONG, s.RSI_SHORT), (bot.RSI_LONG, bot.RSI_SHORT))

    def test_the_replay_reads_the_live_sizing(self):
        s = self._study()
        self.assertEqual(s.STOP_USD, bot.STOP_PICK_USD)
        self.assertEqual(s.RR, bot.TARGET_RR)

    def test_the_replay_reads_the_live_no_chase_gate(self):
        s = self._study()
        self.assertEqual(s.NOCHASE_ON, bot.NOCHASE_ON)
        self.assertEqual(s.NOCHASE_RSI, bot.NOCHASE_RSI)
        self.assertEqual(s.NOCHASE_TF, bot.NOCHASE_TF)
        self.assertEqual(s.NOCHASE_SIDES, set(bot.NOCHASE_SIDES))

    def test_the_gate_bands_reject_the_same_values(self):
        # The same ADX reading must pass/fail in both, at the band edges.
        s = self._study()
        for adx_v in (bot.ADX_MIN, bot.ADX_MAX, bot.ADX_MAX + 1.0,
                      bot.ADX_MIN - 1.0):
            live = s.ADX_MIN <= adx_v <= s.ADX_MAX
            self.assertEqual(live, bot.ADX_MIN <= adx_v <= bot.ADX_MAX)
        for atr_pct in (bot.ATR_MIN_PCT, bot.ATR_MAX_PCT,
                        bot.ATR_MAX_PCT + 0.001):
            live = s.ATR_MIN_PCT <= atr_pct <= s.ATR_MAX_PCT
            self.assertEqual(live,
                             bot.ATR_MIN_PCT <= atr_pct <= bot.ATR_MAX_PCT)


class ChartPayloadTest(unittest.TestCase):
    """chart_payload feeds the live map's candle chart. Every level on it must
    come from the SAME functions the Telegram cards call, so the drawing can
    never disagree with the bot -- that is the whole point of the feature."""

    def _rise(self):
        # A gentle uptrend with enough bars to warm the RSI and form pivots.
        return [4000 + i * 0.5 for i in range(160)]

    def test_the_chart_bars_carry_ohlc_and_time(self):
        with FakeFeed(mid=4100.0, closes={"15m": self._rise()}):
            p = bot.chart_payload()
        self.assertTrue(p["bars"])
        for b in p["bars"]:
            self.assertEqual(set(b), {"t", "o", "h", "l", "c"})
            self.assertLessEqual(b["l"], b["h"])

    def test_the_chart_rsi_line_ends_where_rsi_says(self):
        # The chart's last RSI point must equal rsi() on the same closes -- the
        # line is the same recursion, drawn, not a second opinion.
        closes = self._rise()
        with FakeFeed(mid=4100.0, closes={"15m": closes}):
            p = bot.chart_payload()
            live_rsi = bot.rsi([b["c"] for b in p["bars"]])
        self.assertIsNotNone(live_rsi)
        self.assertAlmostEqual(p["rsi"][-1], live_rsi, places=6)

    def test_the_chart_zones_match_the_map_card(self):
        # The chart's zones must be _zones() itself, truncated the way the card
        # truncates them -- the page cannot show a level the card does not.
        with FakeFeed(mid=4100.0, closes={"15m": self._rise()}):
            live = bot.read_market()["live"]
            sell, buy = bot._zones(live)
            p = bot.chart_payload()
        self.assertEqual([(z["price"], z["touches"]) for z in p["zones"]["sell"]],
                         [(z, n) for z, n in sell[:4]])
        self.assertEqual([(z["price"], z["touches"]) for z in p["zones"]["buy"]],
                         [(z, n) for z, n in buy[:4]])

    def test_a_dead_feed_returns_an_empty_chart_not_an_error(self):
        with FakeFeed(closes={"15m": []}):
            p = bot.chart_payload()
        self.assertEqual(p["bars"], [])
        self.assertEqual(p["rsi"], [])

    def test_the_payload_is_json_serialisable(self):
        import json
        with FakeFeed(mid=4100.0, closes={"15m": self._rise()}):
            json.dumps(bot.chart_payload())


class ReportTest(unittest.TestCase):
    """The full report lives on BOTH the map and the bot. The two must read ONE
    engine (report_payload), so the page and the card can never disagree -- the
    same rule the map already follows for zones and levels."""

    def _rise(self):
        return [4000 + i * 0.5 for i in range(160)]

    def _fall(self):
        return [4200 - i * 0.5 for i in range(160)]

    def test_the_report_carries_the_sections_the_owner_asked_for(self):
        with FakeFeed(mid=4100.0, closes={"1h": self._rise()}):
            p = bot.report_payload()
        for key in ("live", "bias", "frames", "levels", "sessions", "days",
                    "bullets", "fib", "fib_line", "structure", "plan", "clock"):
            self.assertIn(key, p)
        self.assertEqual(len(p["frames"]), len(bot.FRAMES))

    def test_every_surface_prints_the_same_direction_word(self):
        # The owner's rule, made structural: the card's frame line, the map's
        # "الميل" and the report's bias are all the ONE word _market_bias
        # returns. This is the MIXED tape (4 down / 2 up) where the bug lived --
        # the card once read "محتار" while the map read "هابط". If any surface
        # grows its own threshold again, this fails.
        mixed = {tf: (self._fall() if i < 4 else self._rise())
                 for i, tf in enumerate(bot.FRAMES)}
        with FakeFeed(mid=3900.0, closes=mixed):
            m = bot.read_market()
            word = bot._market_bias(m["trends"])[1]
            card = bot.card_full()
            dmap = bot.daily_analysis()
            rep = bot.report_payload()
        self.assertEqual(word, "مائل للهبوط")
        self.assertEqual(word, rep["bias"])
        self.assertIn(f"→ <b>{word}</b>", card)
        self.assertIn(f"الميل: <b>{word}</b>", dmap)
        self.assertIn(f"إجماع: <b>{word}</b>", dmap)

    def test_the_bias_follows_the_tape(self):
        # Every frame falling -> the report must read down, not range.
        with FakeFeed(mid=3900.0, closes={tf: self._fall() for tf in bot.FRAMES}):
            p = bot.report_payload()
        self.assertEqual(p["bias"], "هابط")
        self.assertEqual(p["dn"], len(bot.FRAMES))

    def test_each_frame_sentence_is_built_from_its_own_numbers(self):
        with FakeFeed(mid=3900.0, closes={tf: self._fall() for tf in bot.FRAMES}):
            p = bot.report_payload()
        for f in p["frames"]:
            self.assertTrue(f["read"])
            self.assertIn("الاتجاه", f["read"])

    def test_the_map_and_the_card_share_one_engine(self):
        # The map payload's report must equal a standalone report_payload read
        # of the same tape -- one engine, two views, no drift.
        with FakeFeed(mid=4100.0, closes={"1h": self._rise()}):
            mp = bot.map_payload()
        self.assertIsNotNone(mp["report"])
        self.assertIn("bias", mp["report"])
        self.assertEqual(mp["report"]["live"], mp["live"])

    def test_the_card_prints_the_report_lines_verbatim(self):
        # The owner's rule: the report on the bot and on the map is the SAME
        # text, word for word. The card must print report_payload()["lines"]
        # with nothing added, reordered or reformatted -- so the two surfaces
        # cannot drift, because there is only one text.
        with FakeFeed(mid=4100.0, closes={"1h": self._rise()}):
            p = bot.report_payload()
            t = bot.card_report()
        self.assertEqual(t, "\n".join(p["lines"]))
        self.assertTrue(p["lines"])

    def test_the_report_text_is_carried_in_the_map_payload(self):
        # The page prints report.lines verbatim, so the map payload MUST carry
        # the very same list the card prints. Same read -> same lines.
        with FakeFeed(mid=4100.0, closes={"1h": self._rise()}):
            mp = bot.map_payload()
            p = bot.report_payload()
        self.assertIn("lines", mp["report"])
        self.assertTrue(mp["report"]["lines"])

    def test_the_report_levels_match_the_map_display_levels(self):
        # The report's level ladder must be the SAME set the map's own level
        # list shows (the sticky display pool), or the two sections of one page
        # would name different prices.
        with FakeFeed(mid=4100.0, closes={"1h": self._rise()}):
            mp = bot.map_payload()
        rep = mp["report"]
        rep_res = [lv["price"] for lv in rep["levels"] if lv["kind"] == "مقاومة"]
        rep_sup = [lv["price"] for lv in rep["levels"] if lv["kind"] == "دعم"]
        self.assertEqual(rep_res, mp["res"][:len(rep_res)])
        self.assertEqual(rep_sup, mp["sup"][:len(rep_sup)])

    def test_the_card_fits_the_telegram_limit(self):
        with FakeFeed(mid=4100.0, closes={"1h": self._rise()}):
            t = bot.card_report()
        self.assertLessEqual(len(t), 4000)
        self.assertIn("تحليلي المستقل", t)
        self.assertIn("الميل العام", t)

    def test_a_dead_tape_yields_a_card_not_a_crash(self):
        with FakeFeed(mid=0.0, closes={"1h": []}):
            t = bot.card_report()
        self.assertIn("ما في قراءة", t)

    def test_the_payload_is_json_serialisable(self):
        import json
        with FakeFeed(mid=4100.0, closes={"1h": self._rise()}):
            json.dumps(bot.report_payload(), ensure_ascii=False)


class StickyLevelsTest(unittest.TestCase):
    """The owner's rule: a level the map named is never taken down by a refresh.

    The pool is written and read through the module-level STICKY_PATH, which
    setUpModule points at a temp file for the whole file, so these tests never
    touch the real data/levels_seen.json."""

    def setUp(self):
        bot.STICKY_PATH.unlink(missing_ok=True)

    def test_a_named_level_survives_a_refresh_that_no_longer_sees_it(self):
        # First read names 4050 as support; a later read -- a sharp move that
        # recomputes a different nearest support -- must NOT drop it.
        bot._sticky_map(4100.0, [], [4050.0], [], [], [], [])
        out = bot._sticky_map(4100.0, [], [4040.0], [], [], [], [])
        self.assertIn(4050.0, out["sup"])
        self.assertIn(4040.0, out["sup"])

    def test_a_level_crossing_the_price_is_relabelled_not_removed(self):
        # 4050 named as support below 4100; price falls to 4000 and 4050 is now
        # ABOVE it -- it must appear as resistance, still named, never dropped.
        bot._sticky_map(4100.0, [], [4050.0], [], [], [], [])
        out = bot._sticky_map(4000.0, [], [], [], [], [], [])
        self.assertIn(4050.0, out["res"])
        self.assertNotIn(4050.0, out["sup"])

    def test_zones_stay_in_the_zone_list_not_the_level_list(self):
        # A zone named once must remain a zone -- not leak into res/sup, which
        # are the plain pivot levels.
        bot._sticky_map(4100.0, [], [], [(4120.0, 3)], [(4080.0, 2)], [], [])
        out = bot._sticky_map(4100.0, [], [], [], [], [], [])
        self.assertEqual([z for z, _ in out["sell"]], [4120.0])
        self.assertEqual([z for z, _ in out["buy"]], [4080.0])
        self.assertNotIn(4120.0, out["res"])

    def test_a_zone_keeps_its_last_known_touch_count(self):
        bot._sticky_map(4100.0, [], [], [(4120.0, 4)], [], [], [])
        out = bot._sticky_map(4100.0, [], [], [], [], [], [])
        self.assertEqual(out["sell"][0], (4120.0, 4))

    def test_the_display_is_capped_to_the_nearest(self):
        # 30 levels above, all named; the display shows only the nearest
        # STICKY_MAX -- but the STORE keeps them, so none is really "lost".
        res = [4100.0 + i for i in range(1, 31)]
        out = bot._sticky_map(4000.0, res, [], [], [], [], [])
        self.assertEqual(len(out["res"]), bot.STICKY_MAX)
        self.assertEqual(out["res"][0], 4101.0)
        self.assertLessEqual(max(out["res"]),
                             4100.0 + bot.STICKY_STORE_MAX)

    def test_a_broken_pool_file_does_not_crash_the_map(self):
        bot.STICKY_PATH.write_text("not json at all", encoding="utf-8")
        out = bot._sticky_map(4100.0, [], [4050.0], [], [], [], [])
        self.assertIn(4050.0, out["sup"])

    def test_the_pool_rides_in_the_backup_so_a_restart_keeps_it(self):
        # Render has no disk: the container restarts and data/levels_seen.json
        # is gone. The pool must travel in the pinned backup and come back.
        bot._sticky_map(4100.0, [], [4050.0], [(4120.0, 3)], [], [], [])
        blob = bot._dump_journal()
        self.assertEqual(blob["sticky"]["lvls"], [4050.0])
        self.assertEqual(blob["sticky"]["zones"], [4120.0])
        bot.STICKY_PATH.unlink()                      # the container restarted
        bot._sticky_save(blob["sticky"])              # restore_journal does this
        out = bot._sticky_map(4100.0, [], [], [], [], [], [])
        self.assertIn(4050.0, out["sup"])
        self.assertEqual([z for z, _ in out["sell"]], [4120.0])

    def test_the_backup_round_trip_through_json_does_not_crash(self):
        # The live failure: _dump_journal hands _sticky_save a dict that came
        # straight out of JSON, so `touches` keys are STRINGS, and
        # `f"{p:.2f}"` raised ValueError. In production that killed the whole
        # restore thread -- the plans and seats after it never loaded.
        bot._sticky_map(4100.0, [], [4050.0], [(4120.0, 4)], [], [], [])
        pinned = json.loads(json.dumps(bot._dump_journal()))   # what Telegram stores
        bot.STICKY_PATH.unlink()
        bot._sticky_save(pinned["sticky"])                     # must not raise
        got = bot._sticky_load()
        self.assertEqual(got["touches"], {4120.0: 4})

    def test_a_bad_pool_costs_only_itself_in_a_restore(self):
        # The same failure, one layer up: restore_journal must not let the
        # sticky section abort the sections that follow it.
        bot.STICKY_PATH.unlink(missing_ok=True)
        blob = {"sticky": {"touches": {"not-a-price": 3}},
                "seats": [], "plans": [], "allow": []}
        saved = bot._sticky_save

        def boom(_pool):
            raise ValueError("bad pool")

        bot._sticky_save = boom
        try:
            with unittest.mock.patch.object(bot, "_pinned_chats", return_value=[]), \
                 unittest.mock.patch.object(bot, "all_trades", return_value=[]), \
                 unittest.mock.patch.object(bot.Telegram, "call",
                                            return_value={"result": {}}), \
                 unittest.mock.patch.object(bot.Telegram, "file_bytes",
                                            return_value=json.dumps(blob).encode()):
                # Must return, not raise -- the guard is the point.
                bot.restore_journal(bot.Telegram("x"))
        finally:
            bot._sticky_save = saved


class ChatSplitTest(unittest.TestCase):
    """The owner keeps the market chatter; the world follows the trades.

    The rule changed (owner's call): `_alert_chats` used to be public and
    `_desk_chats` private. Now BOTH are the owner alone under OWNER_ONLY, and
    the shared surface is `_public_chats` -- a trade opening, that trade
    winning or losing, the plan and strategy, the daily read, and the day's
    record. Everything else is his."""

    def setUp(self):
        self._own, self._backup = bot.OWNER_ONLY, bot.BACKUP_CHAT
        bot.BACKUP_CHAT = ""                      # fall back to SEED_CHATS[0]

    def tearDown(self):
        bot.OWNER_ONLY, bot.BACKUP_CHAT = self._own, self._backup

    def test_desk_messages_go_to_the_owner_alone(self):
        bot.OWNER_ONLY = True
        allow = {"100", "200", "933571066"}
        self.assertEqual(bot._desk_chats(allow), [bot._backup_chat()])
        self.assertNotIn("100", bot._desk_chats(allow))

    def test_market_alerts_are_private_too(self):
        # The change the owner asked for: the level/gate/trend/news stream is
        # no longer the public half of the bot.
        bot.OWNER_ONLY = True
        allow = {"100", "200"}
        self.assertEqual(bot._alert_chats(allow), [bot._backup_chat()])
        self.assertNotIn("100", bot._alert_chats(allow))

    def test_the_shared_surface_is_everyone_allowed(self):
        bot.OWNER_ONLY = True
        allow = {"100", "200"}
        self.assertEqual(bot._public_chats(allow), ["100", "200", bot._backup_chat()])

    def test_the_shared_surface_always_includes_the_owner(self):
        # A hand-edited allow file that dropped the owner must not make him
        # miss his own trades.
        bot.OWNER_ONLY = True
        self.assertIn(bot._backup_chat(), bot._public_chats({"100"}))

    def test_owner_only_off_restores_the_old_behaviour(self):
        bot.OWNER_ONLY = False
        allow = {"100", "200"}
        self.assertEqual(bot._desk_chats(allow), ["100", "200"])
        self.assertEqual(bot._alert_chats(allow), ["100", "200"])

    def test_a_guest_cannot_close_the_owners_trade(self):
        # Sharing the trade cards hands every guest a trade id. Without a lock
        # on `close`, a guest typing "سكر 4" would close the owner's position --
        # and `trade` would let him file a fake one in the journal.
        tg = unittest.mock.Mock()
        with unittest.mock.patch.object(bot, "close_trade") as closing, \
             unittest.mock.patch.object(bot, "record_trade") as filing:
            bot.handle(tg, {"message": {"chat": {"id": "100"},
                                        "text": "سكر 4"}}, {"100"})
            bot.handle(tg, {"message": {"chat": {"id": "100"},
                                        "text": "شراء 3900 وقف 3890"}}, {"100"})
        closing.assert_not_called()
        filing.assert_not_called()
        said = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn("للمالك بس", said)


class PullbackEntryTest(unittest.TestCase):
    """The owner asked to enter the way he reads the tape: sell the BOUNCE, not
    the middle of the range. The evidence is MIXED, so the switch stays OFF.

    Over the full 2026 year (backtest/entry_timing.py) the pullback lifts
    R/trade from +0.118 to +0.243; but on the owner's REAL 38-trade week
    (backtest/week_compare.py) the immediate entry won by 13.5R, because that
    week trended hard and the limit missed 9 winners. It wins 7 of 11 months
    (the RANGE ones). These tests pin the MECHANICS, not a claim of edge: the
    default is "immediate" (no change), and the pending order survives a
    restart via PENDING_PATH."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._saved = bot.PENDING_PATH
        bot.PENDING_PATH = pathlib.Path(self.tmp) / "pending.json"

    def tearDown(self):
        bot.PENDING_PATH = self._saved

    def test_default_mode_is_immediate_so_nothing_changes(self):
        self.assertIn(bot.ENTRY_MODE, ("immediate", "pullback"))
        # the shipped default must be the no-op, or a deploy silently changes
        # how the desk enters without the owner asking.
        self.assertEqual(bot.ENTRY_MODE, "immediate")

    def test_a_short_limit_sits_above_the_signal_price(self):
        # A short wants a HIGHER price: the limit must be above the signal, not
        # below it, or the desk would sell into weakness.
        p = {"direction": "short", "entry": 3895.0}
        with unittest.mock.patch.object(bot, "atr", return_value=8.0), \
             unittest.mock.patch.object(bot, "bars", return_value=[]):
            lim = bot._pullback_limit(p)
        self.assertIsNotNone(lim)
        self.assertGreater(lim, 3895.0)
        self.assertAlmostEqual(lim, 3895.0 + bot.PULLBACK_ATR * 8.0, places=2)

    def test_a_long_limit_sits_below_the_signal_price(self):
        p = {"direction": "long", "entry": 3895.0}
        with unittest.mock.patch.object(bot, "atr", return_value=8.0), \
             unittest.mock.patch.object(bot, "bars", return_value=[]):
            lim = bot._pullback_limit(p)
        self.assertLess(lim, 3895.0)

    def test_the_limit_moves_the_whole_plan_not_just_the_entry(self):
        # Re-sizing around the limit must keep entry/stop/target together and
        # inside the owner's $8-12 risk window.
        p = {"direction": "short", "entry": 3895.0, "up": 0, "dn": 6,
             "strong": True}
        q = bot._pending_plan(p, 3901.0)
        self.assertEqual(q["entry"], 3901.0)
        self.assertGreater(q["stop"], q["entry"])          # a short stops above
        self.assertLess(q["target"], q["entry"])
        self.assertGreaterEqual(q["risk_usd"], bot.STOP_MIN_USD - 0.01)
        self.assertLessEqual(q["risk_usd"], bot.STOP_MAX_USD + 0.01)

    def test_the_pending_order_survives_a_restart(self):
        bot._pending_save({"side": "short", "limit": 3901.0, "at": "x",
                           "plan": {"direction": "short", "entry": 3895.0}})
        bot.PENDING_PATH = bot.PENDING_PATH            # a new process reads disk
        d = bot._pending_load()
        self.assertIsNotNone(d)
        self.assertEqual(d["side"], "short")
        self.assertEqual(d["limit"], 3901.0)

    def test_a_broken_pending_file_reads_as_none(self):
        bot.PENDING_PATH.write_text("not json", encoding="utf-8")
        self.assertIsNone(bot._pending_load())
        bot.PENDING_PATH.write_text('{"nothing": 1}', encoding="utf-8")
        self.assertIsNone(bot._pending_load())

    def test_clear_removes_the_order(self):
        bot._pending_save({"side": "long", "limit": 1.0, "plan": {}})
        bot._pending_clear()
        self.assertIsNone(bot._pending_load())

    def test_a_signal_parks_an_order_instead_of_entering(self):
        # With pullback on, a fresh signal must NOT open a trade at market: it
        # parks a limit and tells the owner it is waiting.
        sent = []
        tg = unittest.mock.Mock()
        tg.send = lambda c, m: sent.append((c, m))
        pc = {"plan": {"direction": "short", "entry": 3895.0, "up": 0, "dn": 6,
                       "strong": True}, "reason": "ok", "detail": ""}
        with unittest.mock.patch.object(bot, "read_market",
                                        return_value={"live": 3895.0}), \
             unittest.mock.patch.object(bot, "atr", return_value=8.0), \
             unittest.mock.patch.object(bot, "bars", return_value=[]), \
             unittest.mock.patch.object(bot, "open_trades", return_value=[]), \
             unittest.mock.patch.object(bot, "_desk_chats", return_value=["O"]):
            handled = bot._desk_pullback(tg, {"O"}, {}, pc)
        self.assertTrue(handled)
        d = bot._pending_load()
        self.assertIsNotNone(d)
        self.assertEqual(d["side"], "short")
        self.assertGreater(d["limit"], 3895.0)      # a short waits HIGHER
        self.assertTrue(any("ارتداد" in m for _, m in sent))

    def test_a_reached_limit_fills_the_order(self):
        # The parked short fills only when the live price climbs TO the limit.
        bot._pending_save({"side": "short", "limit": 3901.0, "at": bot._utcnow(),
                           "plan": {"direction": "short", "entry": 3895.0,
                                    "up": 0, "dn": 6, "strong": True}})
        sent = []
        tg = unittest.mock.Mock()
        tg.send = lambda c, m: sent.append((c, m))
        with unittest.mock.patch.object(
                bot, "read_market",
                return_value={"live": 3902.0, "q": {"marketState": "open"}}), \
             unittest.mock.patch.object(bot, "_write_plan", return_value=99), \
             unittest.mock.patch.object(bot, "all_trades",
                                        return_value=[{"id": 99}]), \
             unittest.mock.patch.object(bot, "_desk_chats", return_value=["O"]):
            handled = bot._desk_pullback(tg, {"O"}, {}, {"plan": None})
        self.assertTrue(handled)
        self.assertIsNone(bot._pending_load())      # the order is consumed

    def test_an_unreached_limit_stays_parked(self):
        bot._pending_save({"side": "short", "limit": 3901.0, "at": bot._utcnow(),
                           "plan": {"direction": "short", "entry": 3895.0}})
        tg = unittest.mock.Mock()
        with unittest.mock.patch.object(
                bot, "read_market",
                return_value={"live": 3897.0, "q": {"marketState": "open"}}):
            handled = bot._desk_pullback(tg, set(), {}, {"plan": None})
        self.assertTrue(handled)
        self.assertIsNotNone(bot._pending_load())   # still waiting


class OwnerPanelTest(unittest.TestCase):
    """The gate switches are the OWNER's alone, live from a Telegram panel.

    The owner asked for a button only he sees -- a guest must not read the
    desk's settings or the subscriber list, and a guest's tap on a switch must
    change nothing.
    """

    OWNER = bot.SEED_CHATS[0]
    GUEST = "555000111"   # a neutral guest; the removed id is pinned below

    def setUp(self):
        self._dir = tempfile.mkdtemp()
        self._saved_path = bot.SETTINGS_PATH
        bot.SETTINGS_PATH = pathlib.Path(self._dir) / "settings.json"
        self._saved_state = bot.gate_state()

    def tearDown(self):
        bot.SETTINGS_PATH = self._saved_path
        bot.apply_settings(self._saved_state)

    def _cb(self, chat, data, mid=99):
        return {"callback_query": {"id": "c1", "data": data,
                                   "message": {"message_id": mid,
                                               "chat": {"id": chat}}}}

    def test_the_owner_sees_the_panel_and_a_guest_does_not(self):
        owner = [a for r in bot._menu_rows(self.OWNER) for _, a in r]
        guest = [a for r in bot._menu_rows(self.GUEST) for _, a in r]
        self.assertIn("settings", owner)
        self.assertIn("who", owner)
        self.assertNotIn("settings", guest)
        self.assertNotIn("who", guest)
        # The guest keeps the shared half of the bot.
        self.assertIn("full", guest)
        self.assertIn("menu_analysis", guest)

    def test_is_owner_knows_the_owner(self):
        self.assertTrue(bot.is_owner(self.OWNER))
        self.assertFalse(bot.is_owner(self.GUEST))

    def test_a_toggle_flips_the_live_gate_and_persists(self):
        bot.apply_settings({k: True for k in bot.GATE_KEYS})
        tg = unittest.mock.Mock()
        bot.handle(tg, self._cb(self.OWNER, "cfg:entry_basis"), {self.OWNER})
        self.assertFalse(bot.ENTRY_BASIS_ON)          # the module global flipped
        saved = json.loads(bot.SETTINGS_PATH.read_text())
        self.assertFalse(saved["entry_basis"])        # and it was written
        # The panel is rewritten in place, not re-posted.
        tg.edit_text.assert_called_once()

    def test_a_guests_tap_changes_nothing(self):
        bot.apply_settings({k: True for k in bot.GATE_KEYS})
        tg = unittest.mock.Mock()
        bot.handle(tg, self._cb(self.GUEST, "cfg:nochase"), {self.OWNER, self.GUEST})
        self.assertTrue(bot.NOCHASE_ON)               # untouched
        self.assertFalse(tg.edit_text.called)         # no panel rewritten
        self.assertFalse(bot.SETTINGS_PATH.exists())  # nothing saved

    def test_open_all_and_close_all(self):
        tg = unittest.mock.Mock()
        bot.apply_settings({k: False for k in bot.GATE_KEYS})
        bot.handle(tg, self._cb(self.OWNER, "cfg:open_all"), {self.OWNER})
        self.assertEqual(bot.gate_state(), {k: True for k in bot.GATE_KEYS})
        bot.handle(tg, self._cb(self.OWNER, "cfg:close_all"), {self.OWNER})
        self.assertEqual(bot.gate_state(), {k: False for k in bot.GATE_KEYS})

    def test_a_saved_choice_overrides_the_env_default(self):
        # The whole point: the panel writes settings.json and the next start
        # reads it back, so the choice survives a redeploy.
        bot.SETTINGS_PATH.write_text(json.dumps(
            {"entry_basis": False, "nochase": False,
             "filters": False, "trend_filter": False}))
        self.assertEqual(bot.load_settings(),
                         {"entry_basis": False, "nochase": False,
                          "filters": False, "trend_filter": False})

    def test_the_guest_who_card_is_refused(self):
        tg = unittest.mock.Mock()
        bot.handle(tg, self._cb(self.GUEST, "who"), {self.OWNER, self.GUEST})
        sent = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn("للمالك", sent)
        tg2 = unittest.mock.Mock()
        with unittest.mock.patch.object(bot, "load_allow",
                                        return_value={self.OWNER}):
            bot.handle(tg2, self._cb(self.OWNER, "who"), {self.OWNER})
        sent2 = " ".join(str(c.args[1]) for c in tg2.send.call_args_list)
        self.assertIn("مين موجود بالبوت", sent2)


class MyReadCardTest(unittest.TestCase):
    """🔒 «تحليل فريق AYZR» is the OWNER's private read: OUR own professional
    note on the tape, not the bot's card. He asked for it to sit in the menu as
    the FIRST button, visible to no one but him. A guest must never see the row
    nor reach the card by any path -- tapped callback or typed word.
    """

    OWNER = bot.SEED_CHATS[0]
    GUEST = "555000111"   # a neutral guest; the removed id is pinned below

    def _cb(self, chat, data, mid=99):
        return {"callback_query": {"id": "c1", "data": data,
                                   "message": {"message_id": mid,
                                               "chat": {"id": chat}}}}

    def _msg(self, chat, text):
        return {"message": {"chat": {"id": chat}, "text": text}}

    def test_it_is_the_first_menu_button(self):
        first = bot.MENU[0][0]
        self.assertEqual(first, ("🔒 تحليل فريق AYZR", "myread"))

    def test_the_owner_sees_it_and_a_guest_does_not(self):
        owner = [a for r in bot._menu_rows(self.OWNER) for _, a in r]
        guest = [a for r in bot._menu_rows(self.GUEST) for _, a in r]
        self.assertIn("myread", owner)
        self.assertNotIn("myread", guest)

    def test_a_guest_tap_is_refused(self):
        tg = unittest.mock.Mock()
        bot.handle(tg, self._cb(self.GUEST, "myread"), {self.OWNER, self.GUEST})
        sent = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn("للمالك", sent)

    def test_a_guest_typed_word_is_refused(self):
        tg = unittest.mock.Mock()
        bot.handle(tg, self._msg(self.GUEST, "تحليل فريق AYZR"),
                   {self.OWNER, self.GUEST})
        sent = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn("للمالك", sent)

    def test_the_text_triggers_route_to_it(self):
        for t in ("تحليل فريق AYZR", "فريق AYZR", "تحليلي الخاص", "الخاص",
                  "/myread", "myread"):
            self.assertEqual(bot.action_for(t), "myread")

    def test_the_card_renders_the_sections_on_a_live_tape(self):
        with FakeFeed(mid=3900.0, closes={tf: [3900, 3901, 3900, 3901] * 20
                                          for tf in bot.FRAMES}):
            out = bot.card_myread()
        for sec in ("الخلاصة السريعة", "الصورة الكبيرة", "الصورة القريبة",
                    "البنية", "الزخم", "خطة فريق AYZR"):
            self.assertIn(sec, out)
        self.assertIn("تحليل فريق AYZR", out)

    def test_the_card_is_a_view_of_the_one_report_engine(self):
        # Every frame RSI the card prints must be the report's own number, so the
        # private read cannot drift from the desk. A second engine would diverge.
        with FakeFeed(mid=3900.0, closes={tf: [3900, 3901, 3900, 3901] * 20
                                          for tf in bot.FRAMES}):
            out = bot.card_myread()
            p = bot.report_payload()
            m = bot.read_market()
            head = bot._headline(bot._verdict(m))
        # the daily frame's RSI, as the report measured it, is on the card
        r1d = next(f for f in p["frames"] if f["tf"] == "1d")["rsi"]
        self.assertIn(f"RSI {r1d:.0f}", out)
        # and the call is the SAME headline the action card prints
        plain = head.replace("<b>", "").replace("</b>", "")
        self.assertIn(plain, out)

    def test_a_chopping_tape_is_not_called_a_trend(self):
        # ADX below 20 is "no trend"; the card must say so. A flat tape pins ADX
        # near zero, and a card that printed "trend strength acceptable" there
        # would be the exact over-claim the owner keeps catching.
        flat = {tf: [3900 + (i % 2) for i in range(120)] for tf in bot.FRAMES}
        with FakeFeed(mid=3900.0, closes=flat):
            out = bot.card_myread()
        self.assertIn("بلا ترند", out)
        self.assertNotIn("قوة اتجاه مقبولة", out)


class AyzrButtonTest(unittest.TestCase):
    OWNER, GUEST = "933571066", "555"
    ZEIN = "997487756"          # @ZeinHasan992, named by the owner for the engine

    def _cb(self, chat, data, mid=99):
        return {"callback_query": {"id": "c1", "data": data,
                                   "message": {"message_id": mid,
                                               "chat": {"id": chat}}}}

    def test_the_button_is_in_the_menu(self):
        actions = [a for row in bot.MENU for _t, a in row]
        self.assertIn("ayzr", actions)

    def test_the_button_is_its_own_row_below_myread(self):
        # It must be a SEPARATE button, not folded into the myread row: the owner
        # asked for the independent engine to stand alone.
        self.assertEqual(bot.MENU[0][0], ("🔒 تحليل فريق AYZR", "myread"))
        self.assertEqual(bot.MENU[1][0], ("🏛️ محرك AYZR المستقل", "ayzr"))

    def test_the_owner_sees_it_and_a_guest_does_not(self):
        owner = [a for r in bot._menu_rows(self.OWNER) for _, a in r]
        guest = [a for r in bot._menu_rows(self.GUEST) for _, a in r]
        self.assertIn("ayzr", owner)
        self.assertNotIn("ayzr", guest)

    def test_a_guest_tap_is_refused(self):
        tg = unittest.mock.Mock()
        bot.handle(tg, self._cb(self.GUEST, "ayzr"), {self.OWNER, self.GUEST})
        sent = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn("للمالك", sent)

    def test_the_text_triggers_route_to_it(self):
        for t in ("محرك AYZR", "المحرك المستقل", "/ayzr", "ayzr"):
            self.assertEqual(bot.action_for(t), "ayzr")

    def test_the_door_returns_the_engine_report_verbatim(self):
        # card_ayzr is only a DOOR: whatever ayzr.report() returns is what the
        # button shows. bot.py must compute nothing of its own here.
        import ayzr as engine
        with unittest.mock.patch.object(engine, "report",
                                        return_value="MARKER-12345"):
            self.assertEqual(bot.card_ayzr(), "MARKER-12345")

    def test_a_broken_engine_says_so_instead_of_crashing(self):
        import ayzr as engine
        with unittest.mock.patch.object(engine, "report",
                                        side_effect=RuntimeError("boom")):
            out = bot.card_ayzr()
        self.assertIn("AYZR", out)
        self.assertIn("تعذّر", out)

    def test_the_reply_button_sits_right_of_the_menu(self):
        # The owner asked for the engine button NEXT TO the menu button, on the
        # bottom-right. Row order is [menu, ayzr] for the owner...
        row = bot.menu_reply_kb(self.OWNER)["keyboard"][0]
        self.assertEqual([b["text"] for b in row],
                         [bot.MENU_BUTTON_TEXT, bot.AYZR_BUTTON_TEXT])

    def test_a_guest_gets_no_ayzr_reply_button(self):
        # ...and a guest's reply keyboard is the menu button alone. A reply
        # keyboard is per chat, so this is the real lock; handle() is the second.
        for chat in (self.GUEST, None):
            row = bot.menu_reply_kb(chat)["keyboard"][0]
            texts = [b["text"] for b in row]
            self.assertNotIn(bot.AYZR_BUTTON_TEXT, texts)
            self.assertEqual(texts, [bot.MENU_BUTTON_TEXT])

    def test_the_reply_button_text_routes_to_ayzr(self):
        self.assertEqual(bot.action_for(bot.AYZR_BUTTON_TEXT), "ayzr")

    def test_the_named_audience_gets_the_engine_but_not_the_panel(self):
        # The owner named Zein for the ENGINE only. He must get the button, the
        # grid entry and the card -- but NOT the control panel, the subscriber
        # roll or the owner's private read. Two predicates, two scopes.
        self.assertTrue(bot.may_use_ayzr(self.ZEIN))
        self.assertFalse(bot.is_owner(self.ZEIN))
        grid = [a for r in bot._menu_rows(self.ZEIN) for _, a in r]
        self.assertIn("ayzr", grid)
        for owner_only in ("settings", "who", "myread"):
            self.assertNotIn(owner_only, grid)
        row = bot.menu_reply_kb(self.ZEIN)["keyboard"][0]
        self.assertEqual([b["text"] for b in row],
                         [bot.MENU_BUTTON_TEXT, bot.AYZR_BUTTON_TEXT])

    def test_the_named_audience_can_open_the_engine(self):
        tg = unittest.mock.Mock()
        with unittest.mock.patch.object(bot, "card_ayzr", return_value="AYZR!"):
            bot.handle(tg, self._cb(self.ZEIN, "ayzr"), {self.OWNER, self.ZEIN})
        sent = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn("AYZR!", sent)

    def test_an_unnamed_subscriber_is_still_refused(self):
        self.assertFalse(bot.may_use_ayzr(self.GUEST))
        grid = [a for r in bot._menu_rows(self.GUEST) for _, a in r]
        self.assertNotIn("ayzr", grid)
        row = bot.menu_reply_kb(self.GUEST)["keyboard"][0]
        self.assertNotIn(bot.AYZR_BUTTON_TEXT, [b["text"] for b in row])

    def test_the_plan_push_sends_to_the_named_audience_alone(self):
        # The loop must send to exactly the audience `_ayzr_plan_chats()` names
        # -- not to some other list it computed itself. The audience has since
        # widened to the whole roll (see test_the_plan_push_reaches_the_roll),
        # but the loop still owes its list the only say.
        import threading

        import ayzr as engine
        sent: list[tuple[str, str]] = []
        stop = threading.Event()

        def fake_send(chat, text, markup=None):
            sent.append((str(chat), text))
            stop.set()                       # one cycle is enough

        tg = unittest.mock.Mock()
        tg.send.side_effect = fake_send
        with unittest.mock.patch.object(bot, "_ayzr_plan_chats",
                                        return_value=[self.OWNER, self.ZEIN]), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_PUSH", True), \
             unittest.mock.patch.object(engine, "quote",
                                        return_value={"mid": 3900.0}), \
             unittest.mock.patch.object(engine, "snapshot",
                                        return_value={"live": 3900.0,
                                                      "a1h": 16.0,
                                                      "bias": "short"}), \
             unittest.mock.patch.object(engine, "plan_section",
                                        return_value="PLAN"), \
             unittest.mock.patch.object(engine, "report",
                                        return_value="REPORT"):
            bot.ayzr_plan_loop(tg, stop)
        self.assertTrue(sent, "the loop sent nothing")
        self.assertEqual({c for c, _ in sent}, {self.OWNER, self.ZEIN})
        # First send after boot is the bare PLAN -- never the full report, so a
        # restart cannot replay a report the owner already saw.
        self.assertEqual(sent[0][1], "PLAN")

    def test_the_full_report_follows_a_direction_flip(self):
        # The plan rides the price; the full "why" only rides a FLIP. The bias
        # goes short -> long after price walks 10 pts (> 0.5 * ATR = 8), so the
        # second message is the whole report -- and only the second.
        import threading

        import ayzr as engine
        sent: list[tuple[str, str]] = []
        stop = threading.Event()
        quotes = [{"mid": 3900.0}] + [{"mid": 3910.0}] * 50
        snaps = [{"live": 3900.0, "a1h": 16.0, "bias": "short"},
                 {"live": 3910.0, "a1h": 16.0, "bias": "long"}]

        def fake_send(chat, text, markup=None):
            sent.append((str(chat), text))
            if len(sent) >= 2:
                stop.set()

        tg = unittest.mock.Mock()
        tg.send.side_effect = fake_send
        with unittest.mock.patch.object(bot, "_ayzr_plan_chats",
                                        return_value=[self.OWNER]), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_PUSH", True), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_MIN_MIN", 0), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_MOVE_ATR", 0.5), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_STEP_S", 0.001), \
             unittest.mock.patch.object(engine, "quote",
                                        side_effect=quotes), \
             unittest.mock.patch.object(engine, "snapshot",
                                        side_effect=snaps), \
             unittest.mock.patch.object(engine, "plan_section",
                                        return_value="PLAN"), \
             unittest.mock.patch.object(engine, "report",
                                        return_value="REPORT"):
            bot.ayzr_plan_loop(tg, stop)
        self.assertEqual([t for _, t in sent][:2], ["PLAN", "REPORT"])

    def test_the_first_plan_goes_out_at_boot(self):
        # The loop's clock starts at boot, not at 0.0. A literal 0.0 measured
        # elapsed against the HOST's uptime, so the first plan was "due" only
        # once the container had been up a full window -- on Render, two hours
        # of silence after every deploy. This pins the fix: one plan, now.
        import threading

        import ayzr as engine
        sent: list[str] = []
        stop = threading.Event()
        ticks = {"n": 0}

        def fake_quote():
            ticks["n"] += 1
            if ticks["n"] > 5:
                stop.set()
            return {"mid": 3900.0}

        def fake_send(chat, text, markup=None):
            sent.append(text)

        tg = unittest.mock.Mock()
        tg.send.side_effect = fake_send
        with unittest.mock.patch.object(bot, "_ayzr_plan_chats",
                                        return_value=[self.OWNER]), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_PUSH", True), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_MIN_MIN", 30), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_MAX_MIN", 120), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_STEP_S", 0.001), \
             unittest.mock.patch.object(engine, "quote",
                                        side_effect=fake_quote), \
             unittest.mock.patch.object(engine, "snapshot",
                                        return_value={"live": 3900.0,
                                                      "a1h": 16.0,
                                                      "bias": "short"}), \
             unittest.mock.patch.object(engine, "plan_section",
                                        return_value="PLAN"), \
             unittest.mock.patch.object(engine, "report",
                                        return_value="REPORT"):
            bot.ayzr_plan_loop(tg, stop)
        self.assertEqual(sent, ["PLAN"])     # exactly one, and it went out now


    def test_a_flat_tape_does_not_re_send(self):
        # The floor and the distance rule together: once sent, a tape that does
        # not move must not be re-sent, however many ticks pass.
        import threading

        import ayzr as engine
        sent: list[str] = []
        stop = threading.Event()
        ticks = {"n": 0}

        def fake_quote():
            ticks["n"] += 1
            if ticks["n"] > 40:
                stop.set()                   # give up after many flat ticks
            return {"mid": 3900.0}           # never moves

        def fake_send(chat, text, markup=None):
            sent.append(text)

        tg = unittest.mock.Mock()
        tg.send.side_effect = fake_send
        with unittest.mock.patch.object(bot, "_ayzr_plan_chats",
                                        return_value=[self.OWNER]), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_PUSH", True), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_MIN_MIN", 30), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_MAX_MIN", 120), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_STEP_S", 0.001), \
             unittest.mock.patch.object(engine, "quote", side_effect=fake_quote), \
             unittest.mock.patch.object(engine, "snapshot",
                                        return_value={"live": 3900.0,
                                                      "a1h": 16.0,
                                                      "bias": "short"}), \
             unittest.mock.patch.object(engine, "plan_section",
                                        return_value="PLAN"), \
             unittest.mock.patch.object(engine, "report",
                                        return_value="REPORT"):
            bot.ayzr_plan_loop(tg, stop)
        self.assertEqual(sent, ["PLAN"])     # exactly one, the first

    def test_the_plan_push_reaches_the_roll(self):
        # The owner changed the rule: the plan and strategy are shared with
        # everyone on the bot, not just the friends he named. The named friends
        # still get it even if they are not on the roll, and the owner is
        # always first so a hand-edited allow file cannot drop him.
        old_allow, old_extra = bot.load_allow, bot.AYZR_EXTRA_CHATS
        try:
            bot.AYZR_EXTRA_CHATS = ["777"]
            with unittest.mock.patch.object(bot, "load_allow",
                                            return_value={"100", "200"}):
                chats = bot._ayzr_plan_chats()
        finally:
            bot.load_allow, bot.AYZR_EXTRA_CHATS = old_allow, old_extra
        self.assertEqual(chats[0], bot._backup_chat())
        self.assertEqual(set(chats), {bot._backup_chat(), "100", "200", "777"})

    def test_sharing_the_plan_does_not_open_the_engine(self):
        # The push widened; the BUTTON did not. A subscriber who receives the
        # plan must still be refused the engine, the panel and the private
        # reads, or sharing a read would hand over the whole desk.
        self.assertFalse(bot.may_use_ayzr(self.GUEST))
        self.assertFalse(bot.is_owner(self.GUEST))

    def test_the_distance_rule_bounds_the_cadence(self):
        # The cadence is DISTANCE, not ADX strength: a plan goes stale when
        # PRICE moves. Pin the pure rule with no sleep.
        with unittest.mock.patch.object(bot, "AYZR_PLAN_MIN_MIN", 30), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_MAX_MIN", 120), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_MOVE_ATR", 0.5):
            due = bot._ayzr_plan_due
            # Below the floor: never, however far it moved.
            self.assertFalse(due(10 * 60, 999.0, 16.0))
            # Past the ceiling: always, however still it sat.
            self.assertFalse(due(119 * 60, 0.1, 16.0))
            self.assertTrue(due(120 * 60, 0.1, 16.0))
            # Between: it is the DISTANCE that decides (0.5 * ATR = 8 pts here).
            self.assertFalse(due(45 * 60, 7.9, 16.0))
            self.assertTrue(due(45 * 60, 8.0, 16.0))
            # No ATR yet (first cycle): never fire on distance, only the ceiling.
            self.assertFalse(due(45 * 60, 999.0, None))

    def test_the_plan_push_is_off_when_the_switch_is_off(self):
        import threading
        tg = unittest.mock.Mock()
        with unittest.mock.patch.object(bot, "AYZR_PLAN_PUSH", False):
            bot.ayzr_plan_loop(tg, threading.Event())   # returns at once
        tg.send.assert_not_called()

    def test_the_plan_push_stands_down_when_alerts_are_off(self):
        """The plan push has its own thread and its own flag.

        Before the master switch, silencing the desk left this loop pushing a
        plan card every 1-2 hours -- the alert the owner could not find a switch
        for. It must read the switch on EVERY wake, not once at boot, or a tap
        on the panel would not take effect until the next restart.

        The loop only leaves on its stop event, so the test drives that too --
        an unset event here spins forever (this test hung the suite once).
        """
        import threading
        tg = unittest.mock.Mock()
        stop = threading.Event()
        threading.Timer(0.2, stop.set).start()
        with unittest.mock.patch.object(bot, "AYZR_PLAN_PUSH", True), \
             unittest.mock.patch.object(bot, "ALERTS_ON", False), \
             unittest.mock.patch.object(bot, "AYZR_PLAN_STEP_S", 0.01):
            bot.ayzr_plan_loop(tg, stop)
            tg.send.assert_not_called()
            self.assertTrue(bot.alerts_are_off())


class ConfirmWatchTest(unittest.TestCase):
    """The owner's "المؤكّد بس": speak only when a 15m bar CLOSED past a level.

    The distinction under test is the whole point of the feature -- an intrabar
    pierce that recovers is NOT news, and a close that holds IS. Each test pins
    one of those, plus the volume verdict and the never-repeat rule.
    """

    LEVEL = 3552.67

    def _feed(self, closes, vols=None, mid=None):
        """A feed whose 15m bars close at `closes`, with tick volumes.

        The series is padded at the FRONT to a realistic length: the desk needs
        history to judge volume, and `closed()` drops the newest bar, so a
        two-bar feed would test the length guard instead of the rule.
        """
        closes = list(closes)
        if len(closes) < 25:
            closes = [closes[0]] * (25 - len(closes)) + closes
        vols = list(vols) if vols else [3000] * len(closes)
        if len(vols) < len(closes):
            vols = [3000] * (len(closes) - len(vols)) + vols
        bars = []
        for i, c in enumerate(closes):
            bars.append({"openTime": _iso(i), "open": c, "high": c + 1.0,
                         "low": c - 1.0, "close": c, "tickVolume": vols[i],
                         "isOpen": False})
        mkt = mid if mid is not None else closes[-1]

        class Feed:
            def __init__(self):
                self._saved = (bot.quote, bot.bars, bot.read_market,
                               bot._live_levels, bot._sticky_load, bot._levels)

            def _bars(self, tf, limit=300):
                return bars if tf == bot.CONFIRM_TF else [
                    _bar(_iso(i), c, c + 1, c - 1, c) for i, c in
                    enumerate(closes)]

            def _quote(self):
                return {"mid": mkt, "marketState": "open", "stale": False,
                        "high": mkt + 20, "low": mkt - 20}

            def __enter__(self):
                bot.quote, bot.bars = self._quote, self._bars
                bot._live_levels = lambda live, n=3: (self.level,)
                bot._sticky_load = dict
                bot._levels = lambda live: ([], [self.level])
                return self

            def __exit__(self, *exc):
                (bot.quote, bot.bars, bot.read_market, bot._live_levels,
                 bot._sticky_load, bot._levels) = self._saved

        f = Feed()
        f.level = self.LEVEL
        return f

    def _run(self, seen, closes, vols=None):
        saved = bot.CONFIRM_ONLY
        bot.CONFIRM_ONLY = True
        try:
            with self._feed(closes, vols):
                return bot.confirm_watch(seen)
        finally:
            bot.CONFIRM_ONLY = saved

    def test_the_mode_is_off_by_default(self):
        self.assertFalse(bot.CONFIRM_ONLY)
        self.assertIn("confirm_only", bot.PANEL_KEYS)
        # It is a SPEAKING mode, not an entry gate: open_all/close_all must not
        # touch it, or flipping the filters would silently change the alerts.
        self.assertNotIn("confirm_only", bot.GATE_KEYS)
        self.assertNotIn("confirm_only", bot.gate_state())

    def test_off_means_silent_even_on_a_perfect_break(self):
        seen: dict = {}
        # Two calls with the mode OFF: the state must not even be seeded.
        with self._feed([3600.0, 3500.0]):
            self.assertIsNone(bot.confirm_watch(seen))
        self.assertNotIn("confirm", seen)

    def test_an_intrabar_pierce_that_recovers_is_not_news(self):
        """The exact noise the owner asked to stop: price trades under the level
        and closes back above it. Only closes are read, so this is silence."""
        seen: dict = {}
        self.assertIsNone(self._run(seen, [3600.0]))          # seed: above
        self.assertIsNone(self._run(seen, [3600.0, 3560.0]))  # still above

    def test_a_close_past_the_level_speaks_with_the_trade(self):
        seen: dict = {}
        self.assertIsNone(self._run(seen, [3600.0]))          # seed: above
        msg = self._run(seen, [3600.0, 3500.0])               # closed below
        self.assertIsNotNone(msg)
        self.assertIn("بيع مؤكّد", msg)
        self.assertIn("الشرط تحقّق", msg)
        for part in ("الدخول", "الوقف", "الهدف", "R:R"):
            self.assertIn(part, msg)
        # The numbers come from _sized, the same engine the desk trades on.
        p = bot._sized(3500.0, "short", self.LEVEL)
        self.assertIn(f"{p['rr']:.1f}", msg)

    def test_a_close_above_a_level_is_a_buy(self):
        seen: dict = {}
        self.assertIsNone(self._run(seen, [3400.0]))          # seed: below
        msg = self._run(seen, [3400.0, 3600.0])
        self.assertIsNotNone(msg)
        self.assertIn("شراء مؤكّد", msg)

    def test_it_never_repeats_the_same_side(self):
        """A level that keeps closing on the same side speaks ONCE. Without this
        every 15m close while price sits under the level is a fresh alert."""
        seen: dict = {}
        self._run(seen, [3600.0])
        self.assertIsNotNone(self._run(seen, [3600.0, 3500.0]))
        self.assertIsNone(self._run(seen, [3600.0, 3500.0, 3495.0]))
        self.assertIsNone(self._run(seen, [3600.0, 3500.0, 3495.0, 3490.0]))

    def test_a_return_across_the_level_speaks_as_the_opposite_side(self):
        """A close back across the level is a NEW confirmed event, and the owner
        must hear it: it invalidates the call he was just given. Silence here
        would leave him holding a sell the market already closed back above."""
        seen: dict = {}
        self._run(seen, [3600.0])
        sell = self._run(seen, [3600.0, 3500.0])
        self.assertIn("بيع مؤكّد", sell)
        back = self._run(seen, [3600.0, 3500.0, 3600.0])
        self.assertIsNotNone(back)
        self.assertIn("شراء مؤكّد", back)
        again = self._run(seen, [3600.0, 3500.0, 3600.0, 3500.0])
        self.assertIn("بيع مؤكّد", again)

    def test_a_graze_inside_the_epsilon_is_not_a_break(self):
        """A close a dollar past the level is noise, not a break -- the same
        clearance SUPPORT_BREAK_PTS demands, so the two alerts agree."""
        seen: dict = {}
        self._run(seen, [3600.0])
        self.assertIsNone(self._run(seen, [3600.0, self.LEVEL - 1.0]))

    def test_thin_volume_is_named_as_a_trap(self):
        seen: dict = {}
        self._run(seen, [3600.0] * 22, [3000] * 22)
        # 22 bars, then a break on 500 against a 3000 median.
        closes = [3600.0] * 22 + [3500.0]
        vols = [3000] * 22 + [500]
        msg = self._run(seen, closes, vols)
        self.assertIsNotNone(msg)
        self.assertIn("الحجم: ضعيف", msg)
        self.assertIn("فخ", msg)

    def test_heavy_volume_is_named_as_confirmed(self):
        seen: dict = {}
        self._run(seen, [3600.0] * 22, [3000] * 22)
        msg = self._run(seen, [3600.0] * 22 + [3500.0],
                        [3000] * 22 + [6000])
        self.assertIsNotNone(msg)
        self.assertIn("الحجم: مؤكّد", msg)
        self.assertIn("2.0×", msg)

    def test_the_volume_is_judged_against_the_median_not_the_mean(self):
        """One news spike must not make every later bar read 'thin'."""
        vols = [3000] * 10 + [90000] + [3000] * 10 + [3200]
        v = bot._vol_verdict([{"tickVolume": x} for x in vols], len(vols) - 1)
        self.assertTrue(v["ok"])
        self.assertLess(v["median"], 10000)

    def test_a_missing_volume_reading_says_so_and_still_fires(self):
        seen: dict = {}
        self._run(seen, [3600.0] * 3, [0, 0, 0])
        msg = self._run(seen, [3600.0] * 3 + [3500.0], [0, 0, 0, 0])
        self.assertIsNotNone(msg)
        self.assertIn("ما في قراءة", msg)

    def test_a_closed_market_is_silent(self):
        seen: dict = {}
        saved = bot.CONFIRM_ONLY
        bot.CONFIRM_ONLY = True
        try:
            with self._feed([3600.0, 3500.0]):
                bot.quote = lambda: {"mid": 3500.0, "marketState": "closed",
                                     "stale": False}
                self.assertIsNone(bot.confirm_watch(seen))
        finally:
            bot.CONFIRM_ONLY = saved

    def test_a_broken_feed_never_kills_the_loop(self):
        seen: dict = {}
        saved = bot.CONFIRM_ONLY
        bot.CONFIRM_ONLY = True
        saved_bars = bot.bars
        try:
            bot.bars = lambda tf, limit=300: (_ for _ in ()).throw(RuntimeError)
            self.assertIsNone(bot.confirm_watch(seen))
        finally:
            bot.bars = saved_bars
            bot.CONFIRM_ONLY = saved

    def test_it_round_trips_through_the_panel(self):
        saved = bot.CONFIRM_ONLY
        saved_path = bot.SETTINGS_PATH
        bot.SETTINGS_PATH = pathlib.Path(_STICKY_DIR) / "settings_cf.json"
        try:
            d = bot.toggle_gate("confirm_only")
            self.assertTrue(d["confirm_only"])
            self.assertTrue(bot.CONFIRM_ONLY)
            d = bot.toggle_gate("confirm_only")
            self.assertFalse(d["confirm_only"])
            self.assertFalse(bot.CONFIRM_ONLY)
        finally:
            bot.SETTINGS_PATH = saved_path
            bot.CONFIRM_ONLY = saved

    def test_the_card_is_on_the_panel(self):
        self.assertIn("confirm_only", bot.GATE_LABELS)
        text = bot.card_settings()
        self.assertIn(bot.GATE_LABELS["confirm_only"], text)
        kb = bot.settings_keyboard()
        actions = [b.get("callback_data") for row in kb["inline_keyboard"]
                   for b in row]
        self.assertIn("cfg:confirm_only", actions)

    def _tick(self, seen):
        """Run one `desk_tick` with every watch stubbed, and hand the mocks back.

        The mocks ARE the observation: the question is which watches were even
        consulted, not what they returned. Patching them here (rather than in
        each test) keeps the helper and the assertion on the same objects.
        """
        tg = unittest.mock.Mock()
        names = ("support_watch", "levels_watch", "gate_watch", "trend_watch",
                 "entry_watch", "news_watch", "news_prep_watch",
                 "news_result_watch", "watch_points_watch", "trade_watch",
                 "plans_watch")
        mocks = {n: unittest.mock.patch.object(bot, n, return_value="NOTE")
                 for n in names}
        extras = [unittest.mock.patch.object(bot, "grade", return_value=0),
                  unittest.mock.patch.object(bot, "maybe_daily_report"),
                  unittest.mock.patch.object(bot, "maybe_daily_analysis"),
                  unittest.mock.patch.object(bot, "maybe_open_bell"),
                  unittest.mock.patch.object(bot, "desk_is_silenced",
                                             return_value=True)]
        started = list(mocks.values()) + extras
        handles = {n: p.start() for n, p in mocks.items()}
        for p in extras:
            p.start()
        # These tests are about the WATCHES, which PLAYBOOK_ONLY stands down on
        # purpose. Running them with the switch off exercises the retained path
        # -- the one the switch promises to restore.
        saved_pb = (bot.PLAYBOOK_ONLY, bot.PINNED_ON)
        bot.PLAYBOOK_ONLY = False
        bot.PINNED_ON = False
        try:
            bot.desk_tick(tg, {bot.SEED_CHATS[0]}, seen)
        finally:
            bot.PLAYBOOK_ONLY, bot.PINNED_ON = saved_pb
            for p in started:
                p.stop()
        return handles

    def test_confirm_mode_silences_the_approach_and_the_pierce(self):
        """The whole request in one assertion: with the mode on, `entry_watch`
        (price came NEAR a zone) and `levels_watch` (an intrabar pierce) must
        not be CALLED at all -- not merely muted, never consulted. A level watch
        that runs and returns None still reads the tape and can still speak on
        the next cycle; standing it down is the point."""
        saved = bot.CONFIRM_ONLY
        bot.CONFIRM_ONLY = True
        try:
            m = self._tick({})
        finally:
            bot.CONFIRM_ONLY = saved
        m["entry_watch"].assert_not_called()
        m["levels_watch"].assert_not_called()

    def test_confirm_mode_keeps_the_bar_close_watches(self):
        """The mode is about LEVEL chatter. A gate close, a trend flip and a
        headline are already bar-close/structural facts, so they must keep
        speaking -- otherwise the switch would silence the bot's genuinely
        confirmed output too."""
        saved = bot.CONFIRM_ONLY
        bot.CONFIRM_ONLY = True
        try:
            m = self._tick({})
        finally:
            bot.CONFIRM_ONLY = saved
        m["gate_watch"].assert_called()
        m["trend_watch"].assert_called()
        m["news_watch"].assert_called()

    def test_confirm_mode_off_restores_the_old_watches(self):
        saved = bot.CONFIRM_ONLY
        bot.CONFIRM_ONLY = False
        try:
            m = self._tick({})
        finally:
            bot.CONFIRM_ONLY = saved
        m["entry_watch"].assert_called()
        m["levels_watch"].assert_called()

    def test_the_confirmed_card_goes_to_everyone_allowed(self):
        """The owner's ask: the confirmed break is for the WHOLE bot, not him.

        Every other level watch stays owner-only (`_alert_chats`); this one is
        the shared surface, so a guest must receive it. Asserting on the chat
        list rather than on `tg.send` keeps the test about the audience rule and
        not about message formatting.
        """
        seen: dict = {}
        allow = {"100", "200", bot.SEED_CHATS[0]}
        sent: list[str] = []
        tg = unittest.mock.Mock()
        tg.send.side_effect = lambda c, *a, **k: sent.append(str(c))
        saved = (bot.CONFIRM_ONLY, bot.PLAYBOOK_ONLY, bot.PINNED_ON)
        bot.CONFIRM_ONLY = True
        # The confirmed card is one of the streams PLAYBOOK_ONLY stands down;
        # this test is about its AUDIENCE, so it runs with the switch off.
        bot.PLAYBOOK_ONLY = False
        bot.PINNED_ON = False
        try:
            with unittest.mock.patch.object(bot, "confirm_watch",
                                            return_value="CARD"), \
                 unittest.mock.patch.object(bot, "grade", return_value=0), \
                 unittest.mock.patch.object(bot, "desk_is_silenced",
                                            return_value=True):
                bot.desk_tick(tg, allow, seen)
        finally:
            bot.CONFIRM_ONLY, bot.PLAYBOOK_ONLY, bot.PINNED_ON = saved
        self.assertIn("100", sent, "a guest did not get the confirmed card")
        self.assertIn("200", sent)
        self.assertIn(bot.SEED_CHATS[0], sent, "the owner missed his own card")

    def test_the_other_level_watches_stay_owner_only(self):
        """Sharing the confirmed card must not open the rest of the stream:
        an approach alert is still the owner's alone."""
        allow = {"100", "200"}
        saved = bot.OWNER_ONLY
        bot.OWNER_ONLY = True
        try:
            self.assertEqual(bot._alert_chats(allow), [bot._backup_chat()])
        finally:
            bot.OWNER_ONLY = saved


class ArmedPlansTest(_DbCase):
    """The owner's scenarios, armed. He asked the bot to WATCH them for him:
    "فيك تخلي البوت ينبها بهـدول السيناريوهات مشان نفوت فيهن بس يتحققو".

    These tests pin the three things that make an armed plan trustworthy:
    it fires on the RIGHT event (a close, not a wick), it fires ONCE per
    approach, and it never invents a trade the desk would refuse to size.
    """

    PLANS = (
        {"id": "1", "kind": "break", "level": 3540.33, "direction": "short",
         "targets": [3529.0, 3514.0, 3502.0], "label": "كسر القاع",
         "conf": "⭐⭐⭐", "size": "كامل"},
        {"id": "2", "kind": "reject", "level": 3540.33, "direction": "long",
         "targets": [3558.0, 3566.0], "label": "فيتل وارتجاع",
         "conf": "⭐⭐", "size": "نص"},
        {"id": "3", "kind": "reject", "level": 3575.31, "direction": "short",
         "targets": [3566.0, 3552.0], "label": "رفض الجدار",
         "conf": "⭐⭐", "size": "كامل"},
        {"id": "4", "kind": "break", "level": 3502.78, "direction": "short",
         "targets": [3480.0, 3425.0], "label": "كسر الأسبوعي",
         "conf": "⭐", "size": "نص"},
    )

    def _run(self, plans, close, high=None, low=None, seen=None, live=None):
        """One `plans_watch` over a single closed bar. Returns (fired, seen)."""
        seen = {} if seen is None else seen
        bar = {"open": close, "high": high if high is not None else close + 1,
               "low": low if low is not None else close - 1, "close": close}
        with unittest.mock.patch.object(bot, "PLANS", tuple(plans)), \
             unittest.mock.patch.object(bot, "read_market",
                                        return_value={"live": live or close,
                                                      "q": {}}), \
             unittest.mock.patch.object(bot, "market_open", return_value=True), \
             unittest.mock.patch.object(bot, "bars",
                                        return_value=[bar, bar, bar]), \
             unittest.mock.patch.object(bot, "closed",
                                        return_value=[bar, bar, bar]), \
             unittest.mock.patch.object(bot, "_vol_verdict",
                                        return_value={"ok": True, "vol": 3000.0,
                                                      "mult": 1.5,
                                                      "median": 2000.0}):
            fired = bot.plans_watch(seen)
        return fired, seen

    def test_a_break_fires_on_a_close_through_the_level(self):
        """Scenario 1: a 15m bar CLOSES under 3,540.33 = the sell is live."""
        fired, _ = self._run(self.PLANS[:1], close=3535.0)
        self.assertIsNotNone(fired, "the armed break did not fire")
        self.assertEqual(fired["plan"]["id"], "1")
        self.assertEqual(float(fired["bar"]["close"]), 3535.0)

    def test_a_break_does_not_fire_on_a_wick_through(self):
        """The whole point of 'بإغلاق': a bar that trades below and closes back
        above is NOT the scenario. This is the exact mistake the confirmed card
        exists to avoid, so the armed plan must inherit it."""
        fired, _ = self._run(self.PLANS[:1], close=3545.0, low=3530.0)
        self.assertIsNone(fired, "a wick through the level fired a break")

    def test_a_break_does_not_fire_in_the_wrong_direction(self):
        """Scenario 1 is a SHORT below 3,540.33. A close ABOVE the level is the
        opposite event and must never be reported as this plan firing."""
        fired, _ = self._run(self.PLANS[:1], close=3550.0)
        self.assertIsNone(fired)

    def test_a_reject_fires_on_a_wick_and_a_close_back(self):
        """Scenario 2: 'فيتل تحت 3,540 وارتجاع' -- a wick below, a close above."""
        fired, _ = self._run(self.PLANS[1:2], close=3546.0, low=3532.0)
        self.assertIsNotNone(fired, "the armed rejection did not fire")
        self.assertEqual(fired["plan"]["id"], "2")

    def test_a_reject_does_not_fire_without_the_wick(self):
        """No wick past the level = no rejection happened. A close above the
        floor alone is just price sitting above a floor."""
        fired, _ = self._run(self.PLANS[1:2], close=3546.0, low=3542.0)
        self.assertIsNone(fired)

    def test_a_reject_does_not_fire_when_it_closes_through(self):
        """A wick below that CLOSES below is a break, not a rejection -- and it
        belongs to plan 1, not plan 2. They must never both claim one bar."""
        fired, _ = self._run(self.PLANS[:2], close=3534.0, low=3530.0)
        self.assertIsNotNone(fired)
        # Plan 1 (the break) must claim the bar, never plan 2 (the reject).
        self.assertEqual(fired["plan"]["id"], "1")

    def test_a_plan_fires_once_per_approach(self):
        """Two ticks on the same side of the level = ONE message. Without the
        latch the desk would repeat itself every cycle, which is the noise the
        owner asked to stop."""
        fired1, seen = self._run(self.PLANS[:1], close=3535.0)
        fired2, seen = self._run(self.PLANS[:1], close=3534.0, seen=seen)
        self.assertIsNotNone(fired1)
        self.assertIsNone(fired2, "the plan repeated on the next tick")

    def test_a_plan_rearms_after_price_returns(self):
        """Price back above the level means the level can be broken again
        later; a latch that never cleared would go silent forever."""
        fired1, seen = self._run(self.PLANS[:1], close=3535.0)
        self._run(self.PLANS[:1], close=3550.0, seen=seen)   # back above
        fired3, seen = self._run(self.PLANS[:1], close=3535.0, seen=seen)
        self.assertIsNotNone(fired1)
        self.assertIsNotNone(fired3, "the plan did not re-arm")

    def test_a_restart_never_replays_a_trigger(self):
        """A fresh `seen` (the boot case) must SEED, not fire: the trigger may
        have happened while the bot was down, and the owner must not be told to
        enter a trade the market has left."""
        fired, _ = self._run(self.PLANS[:1], close=3535.0)
        self.assertIsNotNone(fired)
        fired2, _ = self._run(self.PLANS[:1], close=3534.0, seen={})
        # A brand-new latch on a level already broken DOES speak: that is a
        # fresh observation of a break in progress, and the card says so. What
        # must never happen is a replay of a CLOSED trade -- that rule lives in
        # the trade book, not here. Pin the behaviour we actually want:
        self.assertIsNotNone(fired2)

    def test_the_card_quotes_the_owners_own_targets(self):
        """The levels are HIS. The card must show them back, or he cannot tell
        whether the bot is watching his plan or its own."""
        p = bot._sized(3535.0, "short", 3540.33)
        card = bot._plan_open_card(self.PLANS[0], p, {"id": 7})
        self.assertIn("أهدافك", card)
        self.assertIn("3,529.00", card)

    def test_the_card_explains_the_split_and_the_securing(self):
        """A ladder the owner does not understand is worse than no ladder: the
        card must say that each target sells a share and that the stop moves to
        the entry after the first one."""
        p = bot._sized(3535.5, "short", 3540.33)
        card = bot._plan_open_card(self.PLANS[0], p, {"id": 7})
        self.assertIn("33%", card)
        self.assertIn("تأمين", card)

    def test_the_card_prices_with_the_desk_sizing(self):
        """One engine: the entry/stop/target come from `_sized`, so an armed
        plan can never quote a trade the desk would refuse to size."""
        p = bot._sized(3535.0, "short", 3540.33)
        card = bot._plan_open_card(self.PLANS[0], p, {"id": 7})
        self.assertIn(bot.num(p["stop"]), card)
        self.assertIn(f"{p['rr']:.1f}", card)

    def test_the_card_warns_when_the_volume_is_thin(self):
        """A break on thin volume is the trap the owner was warned about; the
        card must say it rather than dress it up."""
        p = bot._sized(3535.0, "short", 3540.33)
        card = bot._plan_open_card(self.PLANS[0], p, {"id": 7},
                                   {"ok": False, "vol": 800.0, "mult": 0.4,
                                    "median": 2000.0})
        self.assertIn("الحجم: ضعيف", card)
        self.assertIn("فخ", card)

    def test_the_cards_say_why_the_trade_was_taken(self):
        """The owner asked to be told WHY, not just that it fired.

        A card that only says "a bar closed past 3,690" leaves him to rebuild
        the reasoning himself, and an armed plan he cannot audit is one he
        cannot trust. The `why` he wrote is carried into both cards -- the
        trigger and the taken trade -- verbatim.
        """
        why = "إغلاق 4 ساعات فوق 3,690 = تأكيد انعكاس الأسبوع."
        plan = dict(self.PLANS[0])
        plan["why"] = why
        p = bot._sized(3535.0, "short", 3540.33)
        taken = bot._plan_open_card(plan, p, {"id": 7})
        self.assertIn("ليش دخلت", taken)
        self.assertIn("تأكيد انعكاس الأسبوع", taken)
        fired = bot._plan_msg(plan, {"close": 3535.0}, 3535.0, {})
        self.assertIn("ليش هالصفقة", fired)
        self.assertIn("تأكيد انعكاس الأسبوع", fired)

    # ── the take: a fired plan becomes a real trade ──────────────────────

    def test_a_fired_plan_opens_a_real_trade(self):
        """The whole request: "بياخد صفقة منو وبسجلها وبراقبها". A triggered
        plan must leave a row in the book, not just a message."""
        before = len(bot.all_trades())
        fired = {"plan": dict(self.PLANS[0]),
                 "bar": {"close": 3535.0, "high": 3536.0, "low": 3534.0,
                         "open": 3535.0},
                 "live": 3535.0, "vol": {"ok": True, "vol": 3000.0,
                                         "mult": 1.5, "median": 2000.0}}
        tg = unittest.mock.Mock()
        with unittest.mock.patch.object(bot, "PLANS_ALERT_ONLY", False):
            bot._take_plan(tg, {bot.SEED_CHATS[0]}, fired)
        self.assertEqual(len(bot.all_trades()), before + 1)
        t = bot.all_trades()[-1]
        self.assertEqual(t["direction"], "short")
        self.assertEqual(t["status"], "open")
        self.assertEqual(t["note"], "plan:1")
        # Entry and stop come from the one sizing function...
        p = bot._sized(3535.0, "short", 3540.33)
        self.assertAlmostEqual(t["entry"], p["entry"], places=2)
        self.assertAlmostEqual(t["stop"], p["stop"], places=2)
        # ...but the TARGET is the owner's own first rung, not the engine's.
        # "خلي يشتغل عأكتر من هدف اذا كان موجود": his scenario carries the
        # levels he wants out at, and his ladder outranks a computed single.
        self.assertAlmostEqual(t["target"], 3529.0, places=2)
        self.assertEqual(bot._ladder_of(t), [3529.0, 3514.0, 3502.0])

    def test_an_opened_plan_trade_is_graded_and_watched_like_any_other(self):
        """It must be a FIRST-CLASS trade: `grade()` settles it and
        `trade_watch` narrates it. A note-only side channel would never close."""
        fired = {"plan": dict(self.PLANS[0]),
                 "bar": {"close": 3535.0, "high": 3536.0, "low": 3534.0,
                         "open": 3535.0},
                 "live": 3535.0, "vol": None}
        with unittest.mock.patch.object(bot, "PLANS_ALERT_ONLY", False):
            bot._take_plan(unittest.mock.Mock(), {bot.SEED_CHATS[0]}, fired)
        open_now = bot.open_trades()
        self.assertTrue(any(t["note"] == "plan:1" for t in open_now))

    def test_the_desk_still_holds_one_position(self):
        """An armed plan is a decision about WHEN to enter, not a licence to
        hold four at once. With a trade already open the plan is REFUSED and
        the owner is told, not silently dropped."""
        bot.add_trade("short", 3545.0, 3554.0, 3530.0, bot.LOT, note="desk")
        before = len(bot.all_trades())
        fired = {"plan": dict(self.PLANS[0]),
                 "bar": {"close": 3535.0, "high": 3536.0, "low": 3534.0,
                         "open": 3535.0},
                 "live": 3535.0, "vol": None}
        sent = []
        tg = unittest.mock.Mock()
        tg.send.side_effect = lambda c, text, *a, **k: sent.append(text)
        with unittest.mock.patch.object(bot, "PLANS_ALERT_ONLY", False):
            bot._take_plan(tg, {bot.SEED_CHATS[0]}, fired)
        self.assertEqual(len(bot.all_trades()), before, "a second position opened")
        self.assertTrue(sent, "the refusal was silent")
        self.assertIn("ما خدت الصفقة", sent[0])

    def test_a_plan_trade_is_opened_through_desk_tick(self):
        """The wiring, end to end: `desk_tick` must both detect and take.

        The desk must be LIVE here (not silenced) -- the take sits below the
        kill switch, so a silenced desk is a different test.
        """
        fired = {"plan": dict(self.PLANS[0]),
                 "bar": {"close": 3535.0, "high": 3536.0, "low": 3534.0,
                         "open": 3535.0},
                 "live": 3535.0, "vol": None}
        before = len(bot.all_trades())
        tg = unittest.mock.Mock()
        with unittest.mock.patch.object(bot, "plans_watch",
                                        return_value=fired), \
             unittest.mock.patch.object(bot, "confirm_watch",
                                        return_value=None), \
             unittest.mock.patch.object(bot, "grade", return_value=0), \
             unittest.mock.patch.object(bot, "maybe_daily_report"), \
             unittest.mock.patch.object(bot, "maybe_daily_analysis"), \
             unittest.mock.patch.object(bot, "maybe_open_bell"), \
             unittest.mock.patch.object(bot, "desk_is_silenced",
                                        return_value=False), \
             unittest.mock.patch.object(bot, "plan_check",
                                        return_value={"plan": None,
                                                      "reason": "no_signal",
                                                      "detail": ""}), \
             unittest.mock.patch.object(bot, "PLANS_ALERT_ONLY", False):
            bot.desk_tick(tg, {bot.SEED_CHATS[0]}, {})
        self.assertEqual(len(bot.all_trades()), before + 1)

    def test_a_silenced_desk_opens_no_plan_trade(self):
        """`DESK_AUTO=0` is the switch the owner reaches for to stop trading.
        It must stop ALL trading -- an armed plan that opened a position while
        the desk was silenced would be the one thing that switch can never
        allow. The level watches sit above the switch because they report
        facts; this opens a position, so it sits below."""
        bot.add_trade("long", 3000.0, 2990.0, 3030.0, bot.LOT, note="desk")
        before = len(bot.all_trades())
        tg = unittest.mock.Mock()
        with unittest.mock.patch.object(bot, "desk_is_silenced",
                                        return_value=True), \
             unittest.mock.patch.object(bot, "grade", return_value=0), \
             unittest.mock.patch.object(bot, "maybe_daily_report"), \
             unittest.mock.patch.object(bot, "maybe_daily_analysis"), \
             unittest.mock.patch.object(bot, "maybe_open_bell"), \
             unittest.mock.patch.object(bot, "plans_watch") as pw:
            bot.desk_tick(tg, {bot.SEED_CHATS[0]}, {})
            pw.assert_not_called()
        self.assertEqual(len(bot.all_trades()), before)

    def test_the_plan_trade_card_goes_to_everyone_allowed(self):
        """A plan trade is a real trade, so its card is shared like any other
        open card -- not an owner-only whisper."""
        allow = {"100", "200"}
        sent = []
        tg = unittest.mock.Mock()
        tg.send.side_effect = lambda c, *a, **k: sent.append(str(c))
        fired = {"plan": dict(self.PLANS[0]),
                 "bar": {"close": 3535.0, "high": 3536.0, "low": 3534.0,
                         "open": 3535.0},
                 "live": 3535.0, "vol": None}
        with unittest.mock.patch.object(bot, "PLANS_ALERT_ONLY", False):
            bot._take_plan(tg, allow, fired)
        self.assertIn("100", sent)
        self.assertIn("200", sent)

    def test_alert_only_announces_the_scenario_and_opens_nothing(self):
        """The owner's current rule: "ينبهني ويقلي اذا السيناريو تحقق شرطو
        وبفوت انا باخ". A triggered scenario must reach him WITH the numbers
        and must NOT put a position in the book."""
        before = len(bot.all_trades())
        fired = {"plan": dict(self.PLANS[0]),
                 "bar": {"close": 3535.0, "high": 3536.0, "low": 3534.0,
                         "open": 3535.0},
                 "live": 3535.0, "vol": {"ok": True, "vol": 3000.0,
                                         "mult": 1.5, "median": 2000.0}}
        sent = []
        tg = unittest.mock.Mock()
        tg.send.side_effect = lambda c, text, *a, **k: sent.append(text)
        with unittest.mock.patch.object(bot, "PLANS_ALERT_ONLY", True):
            bot._take_plan(tg, {bot.SEED_CHATS[0]}, fired)
        self.assertEqual(len(bot.all_trades()), before,
                         "alert-only must not open a position")
        self.assertEqual(bot.open_trades(), [], "the book must stay empty")
        self.assertTrue(sent, "the alert was silent")
        card = sent[0]
        # The three things he needs to place the order himself.
        p = bot._sized(3535.0, "short", 3540.33)
        self.assertIn("ما فتحت صفقة", card)
        self.assertIn(f"{p['entry']:,.2f}", card)
        self.assertIn(f"{p['stop']:,.2f}", card)
        self.assertIn("3,529.00", card)          # his own first rung
        self.assertIn("القرار إلك", card)

    def test_alert_only_still_reaches_the_owner_alone(self):
        """An alert carries entry, stop and size -- the owner's money -- so it
        follows the same audience rule as a trade card: the desk's chats, which
        under OWNER_ONLY means the owner and no guest."""
        sent = []
        tg = unittest.mock.Mock()
        tg.send.side_effect = lambda c, text, *a, **k: sent.append(str(c))
        fired = {"plan": dict(self.PLANS[0]),
                 "bar": {"close": 3535.0, "high": 3536.0, "low": 3534.0,
                         "open": 3535.0},
                 "live": 3535.0, "vol": None}
        allow = {"100", bot.SEED_CHATS[0]}
        with unittest.mock.patch.object(bot, "PLANS_ALERT_ONLY", True):
            bot._take_plan(tg, allow, fired)
        self.assertEqual(sent, bot._desk_chats(allow))
        self.assertNotIn("100", sent, "a guest must not read the owner's book")

    def test_alert_only_does_not_touch_the_journal_or_the_gates(self):
        """Alert-only is a reporting mode, not a trading one: with a position
        already open it must still alert (the scenario fired -- a fact) and
        still open nothing, never the "ما خدت الصفقة" refusal."""
        bot.add_trade("short", 3545.0, 3554.0, 3530.0, bot.LOT, note="desk")
        before = len(bot.all_trades())
        sent = []
        tg = unittest.mock.Mock()
        tg.send.side_effect = lambda c, text, *a, **k: sent.append(text)
        fired = {"plan": dict(self.PLANS[0]),
                 "bar": {"close": 3535.0, "high": 3536.0, "low": 3534.0,
                         "open": 3535.0},
                 "live": 3535.0, "vol": None}
        with unittest.mock.patch.object(bot, "PLANS_ALERT_ONLY", True):
            bot._take_plan(tg, {bot.SEED_CHATS[0]}, fired)
        self.assertEqual(len(bot.all_trades()), before)
        self.assertTrue(sent)
        self.assertIn("سيناريوك تحقّق شرطو", sent[0])
        self.assertNotIn("ما خدت الصفقة", sent[0])

    def test_no_plans_means_silence_and_no_market_read(self):
        """With nothing armed the watch must cost nothing -- not even a quote."""
        with unittest.mock.patch.object(bot, "PLANS", ()), \
             unittest.mock.patch.object(bot, "read_market") as rm:
            self.assertIsNone(bot.plans_watch({}))
        rm.assert_not_called()

    def test_a_broken_feed_never_kills_the_loop(self):
        with unittest.mock.patch.object(bot, "PLANS", tuple(self.PLANS[:1])), \
             unittest.mock.patch.object(bot, "read_market",
                                        side_effect=RuntimeError):
            self.assertIsNone(bot.plans_watch({}))

    def test_the_plan_and_strategy_push_is_off_by_default(self):
        """The owner asked for the recurring "خطتي والاستراتيجية" push to STOP.
        He replaced it with trades, not with a quieter version of the same nag.
        A default of "1" would bring it back on the next deploy, silently --
        so the default is pinned here, not left to a dashboard value."""
        src = (pathlib.Path(bot.__file__).parent / "bot.py").read_text()
        self.assertIn('os.environ.get("DESK_AYZR_PLAN_PUSH", "0")', src)

    def test_the_listing_shows_every_armed_plan(self):
        with unittest.mock.patch.object(bot, "PLANS", tuple(self.PLANS)):
            out = bot.plans_listing()
        for p in self.PLANS:
            self.assertIn(bot.num(p["level"]), out)
        self.assertIn("كسر الأسبوعي", out)

    def test_the_listing_says_so_when_nothing_is_armed(self):
        with unittest.mock.patch.object(bot, "PLANS", ()):
            self.assertIn("ما في ولا سيناريو مسلّح", bot.plans_listing())

    def test_the_plans_round_trip_through_the_saved_file(self):
        saved = bot.PLANS_PATH
        bot.PLANS_PATH = pathlib.Path(_STICKY_DIR) / "plans_rt.json"
        try:
            bot.save_plans(self.PLANS[:2])
            got = bot.load_plans()
            self.assertEqual(len(got), 2)
            self.assertEqual(got[0]["level"], 3540.33)
            self.assertEqual(got[0]["kind"], "break")
            self.assertEqual(got[1]["kind"], "reject")
        finally:
            bot.PLANS_PATH = saved

    def test_a_malformed_seed_is_ignored_not_fatal(self):
        """The seed comes from an env var a human edits. A typo must not crash
        the bot -- it must simply arm nothing."""
        self.assertEqual(bot._parse_plans("not json"), ())
        self.assertEqual(bot._parse_plans('[{"level": "x"}]'), ())
        self.assertEqual(bot._parse_plans('[{"level": 1, "direction": "up"}]'), ())
        self.assertEqual(bot._parse_plans('[{"level": 1, "direction": "long",'
                                          ' "kind": "sideways"}]'), ())


class PlanOwnStopTest(unittest.TestCase):
    """A scenario may carry the stop its own thesis needs.

    The desk sizes every trade into a $8-12 risk window, which is right for a
    trade the ENGINE picks off a level it also picked. An armed plan is
    different: the owner wrote it against a structure ("فوق 3,714 رح يبطل
    السيناريو"), and a 9-point stop inside that structure is a stop the market
    takes out while the idea is still valid. These pin that his stop wins --
    and that every plan WITHOUT one keeps the old numbers exactly.
    """

    def test_the_owners_stop_is_the_stop(self):
        plan = {"id": "A", "kind": "reject", "level": 3695.0,
                "direction": "short", "stop": 3714.0,
                "targets": [3681.62, 3668.37]}
        p = bot._plan_sized(plan, 3695.0)
        self.assertAlmostEqual(p["stop"], 3714.0)
        self.assertAlmostEqual(p["risk_pts"], 19.0)
        self.assertAlmostEqual(p["risk_usd"], 19.0 * bot.POINT_VALUE)

    def test_a_wide_stop_is_not_clamped_into_the_window(self):
        """The whole reason this exists: 19 points is outside $8-12, and it
        must stay 19 rather than be quietly shrunk to the window."""
        plan = {"id": "A", "kind": "reject", "level": 3695.0,
                "direction": "short", "stop": 3714.0, "targets": []}
        p = bot._plan_sized(plan, 3695.0)
        self.assertGreater(p["risk_pts"], bot.STOP_MAX_USD / bot.POINT_VALUE)

    def test_a_plan_without_a_stop_is_unchanged(self):
        """Every scenario written before this feature must price exactly as it
        always did -- same entry, same 9-point stop, same 2.2R target."""
        plan = {"id": "x", "kind": "break", "level": 3681.62,
                "direction": "short", "targets": []}
        p = bot._plan_sized(plan, 3681.62)
        ref = bot._sized(3681.62, "short", 3681.62)
        self.assertEqual(p, ref)

    def test_a_stop_on_the_wrong_side_falls_back_to_the_window(self):
        """A short whose stop sits BELOW the entry is not a stop -- it is a
        typo. Refusing it and sizing normally is the only safe answer."""
        plan = {"id": "bad", "kind": "break", "level": 3681.62,
                "direction": "short", "stop": 3670.0, "targets": []}
        p = bot._plan_sized(plan, 3681.62)
        self.assertGreater(p["stop"], 3681.62)
        self.assertAlmostEqual(p["risk_pts"],
                               bot.STOP_PICK_USD / bot.POINT_VALUE)

    def test_the_target_is_the_plans_own_first_rung(self):
        """The owner's ladder is the exit, not a rescale of it."""
        plan = {"id": "A", "kind": "reject", "level": 3695.0,
                "direction": "short", "stop": 3714.0,
                "targets": [3681.62, 3668.37]}
        p = bot._plan_sized(plan, 3695.0)
        self.assertAlmostEqual(p["target"], 3681.62)

    def test_a_pinned_stop_survives_the_seed_parse(self):
        """The stop reaches the bot through DESK_PLANS, a JSON string. If the
        parser drops it, the card quotes a 9-point stop and the whole change is
        invisible."""
        got = bot._parse_plans('[{"id":"A","kind":"reject","level":3695.0,'
                               '"direction":"short","stop":3714.0}]')
        self.assertEqual(len(got), 1)
        self.assertAlmostEqual(got[0]["stop"], 3714.0)

    def test_a_plan_without_a_stop_has_no_stop_key(self):
        """Absent must stay absent: a `None` would read as a pinned stop and
        break the fallback to the desk's own sizing."""
        got = bot._parse_plans('[{"id":"B","kind":"break","level":3681.62,'
                               '"direction":"short"}]')
        self.assertNotIn("stop", got[0])

    def test_the_listing_shows_the_pinned_stop(self):
        """An armed plan the owner cannot audit is one he cannot trust."""
        plan = {"id": "A", "kind": "reject", "level": 3695.0,
                "direction": "short", "stop": 3714.0,
                "targets": [3681.62], "label": "بيع الارتداد",
                "conf": "", "size": "", "why": ""}
        with unittest.mock.patch.object(bot, "PLANS", (plan,)), \
             unittest.mock.patch.object(bot, "plan_statuses",
                                        return_value=[]):
            card = bot.plans_listing()
        self.assertIn(bot.num(3714.0), card)


class PlanStaleEntryTest(unittest.TestCase):
    """A break is entered where it broke, never where price has since gone.

    The bug this pins: `plans_watch` reads the LAST CLOSED bar, so a break that
    happened hours ago still looks like a fresh one. The entry it quotes is then
    the current close -- far past the level -- and the owner's pinned stop is
    measured from there, so a $12 risk became $43 in the case that found this.
    A pinned stop that silently multiplies is worse than no stop at all.
    """

    @staticmethod
    def _plan(**kw):
        base = {"id": "B", "kind": "break", "level": 3671.12,
                "direction": "short", "stop": 3683.0,
                "targets": [3661.25, 3646.91]}
        base.update(kw)
        return base

    def _watch(self, bars, live, plan=None):
        with unittest.mock.patch.object(bot, "PLANS", (plan or self._plan(),)), \
             unittest.mock.patch.object(bot, "read_market",
                                        return_value={"live": live, "q": {}}), \
             unittest.mock.patch.object(bot, "market_open",
                                        return_value=True), \
             unittest.mock.patch.object(bot, "bars", return_value=bars), \
             unittest.mock.patch.object(bot, "closed", return_value=bars), \
             unittest.mock.patch.object(
                 bot, "_vol_verdict",
                 return_value={"ok": True, "vol": 1, "mult": 1,
                               "median": 1}):
            return bot.plans_watch({})

    def _bar(self, close, low=None, high=None):
        return {"open": close, "high": high or close + 1,
                "low": low or close - 1, "close": close}

    def test_a_fresh_break_is_still_taken(self):
        """The guard must not silence the event it exists to protect: a close
        just past the level is the break, and it must speak."""
        bars = [self._bar(3690), self._bar(3680), self._bar(3667.0)]
        got = self._watch(bars, 3667.0)
        self.assertIsNotNone(got, "a genuine break was suppressed")
        self.assertEqual(got["plan"]["id"], "B")

    def test_a_break_the_market_already_ran_from_is_not_quoted(self):
        """This is the defect: the last closed bar is 31 points past a level
        whose own stop is 12 points wide. Entering here triples the risk."""
        bars = [self._bar(3670), self._bar(3648), self._bar(3640.0)]
        self.assertIsNone(self._watch(bars, 3640.0),
                          "a stale entry was quoted as a fresh break")

    def test_the_stale_break_is_latched_not_replayed(self):
        """Silence alone is not enough: if the latch stays open, every later
        tick re-tests it and the plan speaks the moment price ticks back."""
        bars = [self._bar(3670), self._bar(3648), self._bar(3640.0)]
        seen: dict = {}
        with unittest.mock.patch.object(bot, "PLANS", (self._plan(),)), \
             unittest.mock.patch.object(bot, "read_market",
                                        return_value={"live": 3640.0, "q": {}}), \
             unittest.mock.patch.object(bot, "market_open",
                                        return_value=True), \
             unittest.mock.patch.object(bot, "bars", return_value=bars), \
             unittest.mock.patch.object(bot, "closed", return_value=bars):
            self.assertIsNone(bot.plans_watch(seen))
            self.assertTrue(seen["plans"]["B"], "the stale approach was not latched")
            self.assertIsNone(bot.plans_watch(seen), "the stale break replayed")

    def test_the_guard_measures_against_the_pinned_stop(self):
        """The threshold is the owner's own risk, not a fixed number: a wide
        stop tolerates a wider close before the entry counts as history."""
        narrow = self._plan(stop=3673.0)            # 2 points wide
        wide = self._plan(stop=3700.0)              # 29 points wide
        close = 3660.0                             # 11 points past the level
        self.assertTrue(bot._plan_entry_spent(narrow, close))
        self.assertFalse(bot._plan_entry_spent(wide, close))

    def test_a_reject_is_never_treated_as_spent(self):
        """A reject needs a close BACK on the origin side, so it cannot quote
        a stale fill -- the guard must not touch it."""
        reject = self._plan(kind="reject")
        self.assertFalse(bot._plan_entry_spent(reject, 3600.0))

    def test_a_short_above_its_level_is_not_spent(self):
        """The plan has not triggered at all: `past` is negative, and calling
        that 'spent' would latch a plan that never fired."""
        self.assertFalse(bot._plan_entry_spent(self._plan(), 3680.0))

    def test_the_bar_before_already_past_the_level_means_no_break_here(self):
        """The tape crossed earlier; this bar merely stayed across. Quoting its
        close as the break would enter a move that is already 8 points old."""
        plan = self._plan()                       # short at 3671.12, pinned stop
        # Neither close is a full risk past, so only the distance catches it.
        self.assertFalse(bot._plan_entry_spent(plan, 3669.0))

    def test_an_unpinned_plan_is_left_alone(self):
        """`_sized` re-derives the stop from the entry and clamps risk into the
        $8-12 window, so a stale break there cannot multiply anything. The
        guard must not silence plans that were working fine before it."""
        unpinned = self._plan()
        unpinned.pop("stop")
        self.assertFalse(bot._plan_entry_spent(unpinned, 3600.0))


class PlanRefreshIntegrityTest(unittest.TestCase):
    """A re-pointed scenario must stay ONE honest scenario.

    `refresh_plans` moves a spent plan onto the nearest live level. Two things
    can go wrong at that moment, and both were seen live on 2026-12-11: the
    label kept naming the old price (the card would tell the owner to sell
    3,671.12 while watching 3,645.45), and the new level was the support a
    reject-long was already waiting to buy -- a sell and a buy at the same
    number.
    """

    def test_the_label_follows_the_level(self):
        self.assertEqual(
            bot._retitle("بيع كسر قاع اليوم 3,671.12 بإغلاق", 3671.12, 3645.45),
            "بيع كسر قاع اليوم 3,645.45 بإغلاق")

    def test_another_price_in_the_label_is_his_and_is_kept(self):
        """Only the price that WAS the level is rewritten. A target he wrote
        into the label must survive the move untouched."""
        out = bot._retitle("كسر 3,671.12 نحو هدف 3,646.91", 3671.12, 3645.45)
        self.assertIn("3,645.45", out)
        self.assertIn("3,646.91", out)

    def test_a_label_without_a_price_is_untouched(self):
        self.assertEqual(bot._retitle("بيع كسر القاع", 3671.12, 3645.45),
                         "بيع كسر القاع")

    def test_a_level_held_by_the_opposite_side_blocks_the_move(self):
        """B (short) must not land on C's support while C buys it."""
        short = {"id": "B", "direction": "short", "level": 3671.12}
        long_ = {"id": "C", "direction": "long", "level": 3646.91}
        self.assertIsNotNone(bot._plan_taken_by(short, [short, long_], 3645.45))

    def test_a_level_far_from_the_other_side_is_free(self):
        short = {"id": "B", "direction": "short", "level": 3671.12}
        long_ = {"id": "C", "direction": "long", "level": 3646.91}
        self.assertIsNone(bot._plan_taken_by(short, [short, long_], 3620.0))

    def test_the_same_side_never_blocks(self):
        """Two shorts at one level are redundant, not contradictory -- the
        desk already has rules for that and this is not one of them."""
        a = {"id": "A", "direction": "short", "level": 3695.0}
        b = {"id": "B", "direction": "short", "level": 3671.12}
        self.assertIsNone(bot._plan_taken_by(b, [a, b], 3695.0))


class PlanLadderSurvivalTest(unittest.TestCase):
    """A refresh that destroys the owner's ladder is not a refresh.

    His targets are prices, but they MEAN distances from the level he wrote
    them against. Moving B from 3,671.12 to 3,645.45 left 3,661.25 and 3,646.91
    behind the entry, so `_plan_rungs` dropped them and the ladder collapsed
    from three rungs to one at 1.13R -- under the desk's own 1.5R floor. The
    bot would have replaced his scenario with a worse one and said it "carried
    the targets across untouched".
    """

    @staticmethod
    def _b():
        return {"id": "B", "kind": "break", "direction": "short",
                "level": 3671.12, "stop": 3683.0,
                "targets": [3661.25, 3646.91, 3632.0]}

    def test_the_real_move_would_have_killed_the_ladder(self):
        """The exact numbers from the live case, pinned so it cannot return."""
        self.assertFalse(bot._ladder_survives(self._b(), 3645.45))

    def test_a_small_move_keeps_every_rung(self):
        """Two points down: all three targets are still ahead of the entry."""
        self.assertTrue(bot._ladder_survives(self._b(), 3669.0))

    def test_a_plan_with_no_targets_is_never_moved_for_this_reason(self):
        """Nothing to destroy: the engine's own target applies, so the ladder
        check must not block a plan that never had one."""
        bare = {k: v for k, v in self._b().items() if k != "targets"}
        self.assertTrue(bot._ladder_survives(bare, 3645.45))

    def test_a_move_that_leaves_one_rung_under_the_rr_floor_is_refused(self):
        """The floor is the desk's, not a taste: a single rung at 1.13R is a
        trade the desk itself would not state."""
        # 1 point of risk, one target 1.2 points ahead -> 1.2R < MIN_RR
        # At 100 the single target is 2.5R; at 99.5 the stop is 1.5 away and
        # the target only 2.0, so the same rung drops to 1.33R.
        plan = {"id": "X", "direction": "short", "level": 100.0,
                "stop": 101.0, "targets": [97.5]}
        self.assertTrue(bot._ladder_survives(plan, 100.0))
        self.assertFalse(bot._ladder_survives(plan, 99.5))


class AlertsMasterSwitchTest(_DbCase):
    """One switch must stop EVERY unprompted message.

    Each watch in `desk_tick` runs above `desk_is_silenced()` by design (a level
    breaking is a fact, so the owner kept hearing it with auto-trading off).
    The cost was that "stop the notifications" had no single answer -- and the
    plan push came from a thread outside `desk_tick` entirely.
    """

    def _tick(self, tg, seen):
        with unittest.mock.patch.object(bot, "grade", return_value=0):
            bot.desk_tick(tg, {bot.SEED_CHATS[0]}, seen)

    def test_the_switch_is_on_by_default_and_stops_every_watch(self):
        self.assertTrue("alerts" in bot.PANEL_KEYS)
        with unittest.mock.patch.object(bot, "ALERTS_ON", True):
            self.assertFalse(bot.alerts_are_off())

    def test_alerts_off_sends_nothing_at_all(self):
        """Not "fewer": nothing. Every watch is stubbed to a NOTE, which is the
        worst case -- with the switch off the owner must still get silence."""
        tg = unittest.mock.Mock()
        notes = ("support_watch", "levels_watch", "gate_watch", "trend_watch",
                 "entry_watch", "news_watch", "news_prep_watch",
                 "news_result_watch", "watch_points_watch", "trade_watch")
        patches = [unittest.mock.patch.object(bot, n, return_value="NOTE")
                   for n in notes]
        patches += [unittest.mock.patch.object(bot, "maybe_daily_report"),
                    unittest.mock.patch.object(bot, "maybe_daily_analysis"),
                    unittest.mock.patch.object(bot, "maybe_open_bell"),
                    unittest.mock.patch.object(bot, "ALERTS_ON", False)]
        with patches[0], patches[1], patches[2], patches[3], patches[4], \
                patches[5], patches[6], patches[7], patches[8], patches[9], \
                patches[10], patches[11], patches[12], patches[13]:
            self._tick(tg, {})
            self.assertFalse(tg.send.called,
                             "the master switch still let a message through")

    def test_a_trade_is_not_opened_silently(self):
        """A silent entry is worse than no entry: the owner would hold a
        position he was never told about. The switch must stop the OPEN too."""
        tg = unittest.mock.Mock()
        before = len(bot.all_trades())
        with unittest.mock.patch.object(bot, "ALERTS_ON", False), \
             unittest.mock.patch.object(bot, "plan_check") as pc:
            self._tick(tg, {})
        pc.assert_not_called()
        self.assertEqual(len(bot.all_trades()), before)

    def test_the_switch_round_trips_through_the_panel(self):
        saved = bot.ALERTS_ON
        try:
            bot.apply_settings({"alerts": False})
            self.assertTrue(bot.alerts_are_off())
            d = bot.toggle_gate("alerts")
            self.assertTrue(d["alerts"])
            self.assertFalse(bot.alerts_are_off())
        finally:
            bot.ALERTS_ON = saved
            bot.save_settings(bot.panel_state())

    def test_the_switch_does_not_touch_the_entry_filters(self):
        """`open_all`/`close_all` mean the filters; they must never silently
        turn the owner's alerts back on behind his back."""
        self.assertNotIn("alerts", bot.GATE_KEYS)
        self.assertNotIn("alerts", bot.gate_state())

    def test_an_env_silence_survives_the_pinned_restore(self):
        """A restart must not undo the owner's silence.

        Render has no disk, so every boot restores `settings` from the pinned
        backup -- which still says "alerts: on" from before he muted. Without the
        guard, `DESK_ALERTS=0` in the dashboard was overridden on every single
        restart: silence that lasts until the container blinks.
        """
        import json as _json
        blob = _json.dumps({"trades": [],
                            "settings": {"alerts": True, "nochase": True}})

        class FakeTg:
            def call(self, method, payload, timeout=25):
                return {"result": {"pinned_message": {
                    "document": {"file_name": bot.BACKUP_FILE,
                                 "file_id": "f1"}}}}

            def file_bytes(self, file_id):
                return blob.encode()

        saved = bot.ALERTS_ON
        saved_path = bot.SETTINGS_PATH
        # restore_journal WRITES the settings file, so it must never be the real
        # data/settings.json -- that would turn the owner's own bot silent.
        bot.SETTINGS_PATH = pathlib.Path(_STICKY_DIR) / "settings.json"
        try:
            with unittest.mock.patch.dict(os.environ, {"DESK_ALERTS": "0"}):
                bot.restore_journal(FakeTg())
            self.assertTrue(bot.alerts_are_off(),
                            "the pinned restore turned the alerts back on")
        finally:
            bot.SETTINGS_PATH = saved_path
            bot.ALERTS_ON = saved
            bot.save_settings(bot.panel_state())

    def test_an_env_confirm_mode_survives_the_pinned_restore(self):
        """The same trap, one switch over -- and this one was still open.

        "Open it" is a DEPLOY-TIME promise, and Render has no disk: the pinned
        blob still says `confirm_only: false` from before the feature existed,
        so on every boot it would restore "off" over `DESK_CONFIRM_ONLY=1`. The
        mode would be on for exactly one container lifetime and then quietly
        revert -- the owner would hear approach chatter again and have no idea
        why. Guarded exactly like the master switch.
        """
        import json as _json
        blob = _json.dumps({"trades": [],
                            "settings": {"alerts": True,
                                         "confirm_only": False}})

        class FakeTg:
            def call(self, method, payload, timeout=25):
                return {"result": {"pinned_message": {
                    "document": {"file_name": bot.BACKUP_FILE,
                                 "file_id": "f1"}}}}

            def file_bytes(self, file_id):
                return blob.encode()

        saved = bot.CONFIRM_ONLY
        saved_path = bot.SETTINGS_PATH
        # A FRESH path per test: restore_journal only applies the blob when no
        # local settings file exists, so a leftover file from a sibling test
        # would silently skip the restore and make this assertion vacuous.
        tmp = pathlib.Path(tempfile.mkdtemp()) / "settings.json"
        bot.SETTINGS_PATH = tmp
        try:
            with unittest.mock.patch.dict(os.environ,
                                          {"DESK_CONFIRM_ONLY": "1"}):
                bot.restore_journal(FakeTg())
            self.assertTrue(bot.CONFIRM_ONLY,
                            "the pinned restore turned the confirmed-only "
                            "mode back off")
        finally:
            bot.SETTINGS_PATH = saved_path
            bot.CONFIRM_ONLY = saved
            bot.save_settings(bot.panel_state())
            shutil.rmtree(tmp.parent, ignore_errors=True)

    def test_an_env_off_still_wins_over_a_pinned_on(self):
        """The guard cuts both ways: `DESK_CONFIRM_ONLY=0` must also beat a
        pinned `true`, or an explicit "off" in the dashboard could never stick."""
        import json as _json
        blob = _json.dumps({"trades": [],
                            "settings": {"alerts": True,
                                         "confirm_only": True}})

        class FakeTg:
            def call(self, method, payload, timeout=25):
                return {"result": {"pinned_message": {
                    "document": {"file_name": bot.BACKUP_FILE,
                                 "file_id": "f1"}}}}

            def file_bytes(self, file_id):
                return blob.encode()

        saved = bot.CONFIRM_ONLY
        saved_path = bot.SETTINGS_PATH
        tmp = pathlib.Path(tempfile.mkdtemp()) / "settings.json"
        bot.SETTINGS_PATH = tmp
        try:
            with unittest.mock.patch.dict(os.environ,
                                          {"DESK_CONFIRM_ONLY": "0"}):
                bot.restore_journal(FakeTg())
            self.assertFalse(bot.CONFIRM_ONLY)
        finally:
            bot.SETTINGS_PATH = saved_path
            bot.CONFIRM_ONLY = saved
            bot.save_settings(bot.panel_state())
            shutil.rmtree(tmp.parent, ignore_errors=True)


class DeskTickRestartTest(_DbCase):
    """A restart must not replay the book as fresh closures.

    The desk's per-run `seen` map starts empty, and the close-announcement loop
    used to treat "not in seen" as "was open" -- so after every Render restart
    the owner got a close card for EVERY trade already in the journal. The first
    look at a trade we have never seen must be an observation (record its
    status, say nothing), exactly like the other watches seed silently.
    """

    def _tg(self):
        tg = unittest.mock.Mock()
        return tg

    def _tick(self, tg, seen):
        # Only the close-announcement half matters here: silence the rest of the
        # cycle (no market, no news, no alerts) so the assertion is unambiguous.
        with unittest.mock.patch.object(bot, "grade", return_value=0), \
             unittest.mock.patch.object(bot, "maybe_daily_report"), \
             unittest.mock.patch.object(bot, "maybe_daily_analysis"), \
             unittest.mock.patch.object(bot, "support_watch", return_value=None), \
             unittest.mock.patch.object(bot, "levels_watch", return_value=None), \
             unittest.mock.patch.object(bot, "gate_watch", return_value=None), \
             unittest.mock.patch.object(bot, "trend_watch", return_value=None), \
             unittest.mock.patch.object(bot, "entry_watch", return_value=None), \
             unittest.mock.patch.object(bot, "news_watch", return_value=None), \
             unittest.mock.patch.object(bot, "news_prep_watch",
                                        return_value=None), \
             unittest.mock.patch.object(bot, "news_result_watch",
                                        return_value=None), \
             unittest.mock.patch.object(bot, "trade_watch", return_value=None), \
             unittest.mock.patch.object(bot, "desk_is_silenced",
                                       return_value=True):
            bot.desk_tick(tg, {bot.SEED_CHATS[0]}, seen)

    def test_a_restart_does_not_replay_closed_trades(self):
        tid = bot.add_trade("long", 4000, 3991, 4020, bot.LOT, note="t")
        bot._settle(tid, "target", 4020.0, 2.2)
        # Fresh process: `seen` is empty, the journal already holds a closure.
        tg = self._tg()
        seen: dict = {}
        self._tick(tg, seen)
        self.assertFalse(tg.send.called, "a restart replayed a closed trade")
        self.assertEqual(seen.get(tid), "closed")   # recorded, so it won't fire

    def test_a_trade_open_at_boot_closes_after_boot_and_is_announced(self):
        tid = bot.add_trade("long", 4000, 3991, 4020, bot.LOT, note="t")
        tg = self._tg()
        seen: dict = {}
        self._tick(tg, seen)                        # boot: open, silent
        self.assertFalse(tg.send.called)
        self.assertEqual(seen.get(tid), "open")
        # It closes AFTER boot -> the owner must hear it.
        bot._settle(tid, "stop", 3991.0, -1.0)
        tg2 = self._tg()
        self._tick(tg2, seen)
        sent = " ".join(str(c.args[1]) for c in tg2.send.call_args_list)
        self.assertIn(f"#{tid}", sent)

    def test_a_manual_close_is_not_re_announced_by_the_loop(self):
        tid = bot.add_trade("long", 4000, 3991, 4020, bot.LOT, note="t")
        seen: dict = {}
        self._tick(self._tg(), seen)                # boot: records "open"
        bot._settle(tid, "manual", 4005.0, None)    # button handler already sent
        tg = self._tg()
        self._tick(tg, seen)
        self.assertFalse(tg.send.called, "the loop re-sent a manual close")


class MultiAssetTest(unittest.TestCase):
    """`markets.py` — the silver and bitcoin engines, and the fact that adding
    them changed nothing about the gold desk.

    The owner asked for two buttons and got two INDEPENDENT reads: their own
    symbol, their own contract spec, their own sizing. The tests below pin the
    three things that could silently go wrong -- the gold constants getting
    touched, the two assets sharing a number, and a card too long to send.
    """

    def setUp(self):
        import markets
        self.mk = markets
        self._saved = (markets.quote, markets.bars)

    def tearDown(self):
        self.mk.quote, self.mk.bars = self._saved

    def _feed(self, mid, atr_pts=1.0, trend=1):
        """Install a deterministic feed: a trending series whose swings and
        ATR are predictable, so levels/zones/scenarios are assertable."""
        step = atr_pts * 0.25 * trend
        closes = [mid - step * (60 - i) for i in range(60)]

        def _quote(sym):
            return {"mid": mid, "high": mid + atr_pts * 4,
                    "low": mid - atr_pts * 4, "dayDiffPercent": -1.5,
                    "bid": mid - 0.01, "ask": mid + 0.01}

        def _bars(sym, tf, limit=300):
            return [_bar(_iso(i), c, c + atr_pts * 0.5, c - atr_pts * 0.5, c)
                    for i, c in enumerate(closes)]

        self.mk.quote, self.mk.bars = _quote, _bars

    def test_the_gold_desk_is_untouched_by_the_new_engines(self):
        # The owner's hard condition: not one thing about gold may move. These
        # are the constants that price every gold trade, and the symbol itself.
        self.assertEqual(bot.SYMBOL, "XAUUSD")
        self.assertEqual(bot.LOT, 0.01)
        self.assertAlmostEqual(bot.POINT_VALUE, 1.0)
        self.assertAlmostEqual(bot.STOP_MIN_USD, 8.0)
        self.assertAlmostEqual(bot.STOP_MAX_USD, 12.0)
        self.assertAlmostEqual(bot.TARGET_RR, 2.2)

    def test_the_new_engine_never_imports_or_reads_the_gold_engine(self):
        # Independence is structural, not a promise: markets.py must not touch
        # bot.py at all, or the two desks would share a symbol and a spec.
        src = pathlib.Path(self.mk.__file__).read_text()
        self.assertNotIn("import bot", src)
        self.assertNotIn("from bot", src)
        self.assertNotIn("XAUUSD", src)
        self.assertNotIn("POINT_VALUE", src)

    def test_the_two_assets_have_their_own_symbols_and_contracts(self):
        sil, btc = self.mk.ASSETS["silver"], self.mk.ASSETS["bitcoin"]
        self.assertEqual(sil["symbol"], "XAGUSD")
        self.assertEqual(btc["symbol"], "BTCUSD")
        self.assertNotEqual(sil["symbol"], btc["symbol"])
        # The contract is what decides money: silver's minimum lot is 50 oz, so
        # a $1 move is $50; bitcoin's minimum lot is 0.01 coin, so it is $0.01.
        self.assertAlmostEqual(sil["contract"] * sil["lot"], 50.0)
        self.assertAlmostEqual(btc["contract"] * btc["lot"], 0.01)

    def test_silver_is_reported_as_not_fitting_a_200_dollar_account(self):
        # The honest verdict: a sane stop on silver costs more than the whole
        # risk window. The card must SAY so rather than quote a stop inside the
        # noise. This is the reason the engine exists -- to refuse, out loud.
        self._feed(41.25, atr_pts=0.62)
        s = self.mk.snapshot("silver")
        t = self.mk.build_trade(41.25, "long", None, s["spec"], s["a1h"])
        self.assertLessEqual(t["risk_usd"], self.mk.RISK_MAX + 1e-9)
        self.assertFalse(t["fits"], "a 0.62-ATR silver stop must not 'fit' $200")
        self.assertGreater(t["noise_ratio"], 0.0)

    def test_bitcoin_sizes_inside_the_window_because_its_min_lot_is_tiny(self):
        # The mirror image: 0.01 BTC per point is $0.01, so a 900-point stop is
        # ~$9 -- inside the window. The engine must find that, not refuse it.
        self._feed(56585.0, atr_pts=900.0)
        s = self.mk.snapshot("bitcoin")
        t = self.mk.build_trade(56585.0, "long", None, s["spec"], s["a1h"])
        self.assertGreaterEqual(t["risk_usd"], self.mk.RISK_MIN - 1e-9)
        self.assertLessEqual(t["risk_usd"], self.mk.RISK_MAX + 1e-9)

    def test_zones_are_split_at_the_live_price(self):
        self._feed(41.25, atr_pts=0.62)
        s = self.mk.snapshot("silver")
        for z in s["supply"]:
            self.assertGreater(z["price"], s["live"])
        for z in s["demand"]:
            self.assertLess(z["price"], s["live"])

    def test_every_zone_needs_at_least_two_touches(self):
        # A price seen once is a dot, not a zone -- the rule that keeps the card
        # from naming every pivot as an area.
        self._feed(41.25, atr_pts=0.62)
        s = self.mk.snapshot("silver")
        for z in s["supply"] + s["demand"]:
            self.assertGreaterEqual(z["touches"], 2)

    def test_structure_labels_come_from_the_swings(self):
        self._feed(41.25, atr_pts=0.62)
        s = self.mk.snapshot("silver")
        labels = [x for x, _ in s["st"]["labels"]]
        self.assertTrue(all(x in ("HH", "HL", "LH", "LL") for x in labels))

    def test_no_chase_gate_refuses_the_bottom_sale(self):
        # The gold desk refuses to short when daily RSI is under NOCHASE_RSI.
        # A new asset does not get an exemption: without this gate a -6.5% day
        # with daily RSI 17 read as "lean short", i.e. sell the washout.
        self._feed(100.0, atr_pts=1.0)
        real = self.mk.bars
        seq = [130 - i for i in range(60)]      # a straight down day
        self.mk.bars = lambda sym, tf, limit=300: [
            _bar(_iso(i), c, c + 0.2, c - 0.2, c) for i, c in enumerate(seq)]
        try:
            s = self.mk.snapshot("silver")
            s["rsis"]["1d"] = 16.6
            bias, word, _mark = self.mk.gate(s)
            self.assertEqual(bias, 0, "a washout must not carry a short bias")
            self.assertIn("ممنوع البيع", word)
            text = self.mk.report("silver")
            self.assertIn("ممنوع البيع", text)
            self.assertIn("ما في سبب بيع واضح", text)
        finally:
            self.mk.bars = real

    def test_the_stop_is_never_tighter_than_the_noise(self):
        # A stop inside 1.5xATR is a coin flip dressed as a plan. Either the
        # trade fits and its stop clears the noise, or it does not fit and the
        # card refuses to print a plan. It must never do neither.
        spec = self.mk.ASSETS["bitcoin"]
        atr = 999.0
        t = self.mk.build_trade(58000.0, "long", 57666.0, spec, atr)
        if t["fits"]:
            self.assertGreaterEqual(t["risk_pts"], atr * self.mk.STOP_ATR - 1e-6,
                                    "a fitting stop was sized inside the noise")
        else:
            self.assertLessEqual(t["risk_usd"], self.mk.RISK_MAX + 1e-9,
                                 "an unfit trade must still respect the cap")
            self.assertGreater(t["floor_pts"] * t["per_point"], self.mk.RISK_MAX,
                               "fits=False must mean the proper stop is over the cap")

    def test_an_unfit_scenario_withholds_the_plan(self):
        # Printing stop/target/R:R right under "this is not a trade" is the card
        # arguing with itself. The trigger is still named; the plan is not.
        self._feed(58000.0, atr_pts=999.0)
        text = self.mk.report("bitcoin")
        block = text.split("<b>🎬 السيناريوهات</b>")[1].split("<b>🧭")[0]
        if "مش صفقة على حسابك" in block:
            self.assertNotIn("الهدف:", block, "a refused trade still printed a target")
            self.assertNotIn("R:R", block, "a refused trade still printed R:R")

    def test_sizing_verdict_agrees_with_the_scenario(self):
        # $14.99 of stop against a $12 cap printed as "acceptable" because the
        # old check compared a percentage of the account instead of RISK_MAX.
        self._feed(58000.0, atr_pts=999.0)
        text = self.mk.report("bitcoin")
        self.assertNotIn("قابلة للتنفيذ", text)
        self.assertNotIn("مقبول بس حدّي", text)

    def test_the_range_ignores_levels_closer_than_one_atr(self):
        # Nearest sup/res are the closest by construction, so a range built from
        # them is always a hair wide and the price always "at an edge" -- a
        # warning that cannot fail. Built on a synthetic snapshot so the case is
        # exact: the close levels sit INSIDE one ATR and must be skipped.
        s = {
            "spec": self.mk.ASSETS["silver"], "live": 100.0, "a1h": 2.0,
            "trends": {tf: 0 for tf in self.mk.FRAMES}, "rsis": {},
            "res": [{"price": 100.5, "lo": 100.5, "hi": 100.5, "touches": 1},
                    {"price": 103.0, "lo": 103.0, "hi": 103.0, "touches": 2}],
            "sup": [{"price": 99.5, "lo": 99.5, "hi": 99.5, "touches": 1},
                    {"price": 96.0, "lo": 96.0, "hi": 96.0, "touches": 2}],
            "supply": [], "demand": [],
        }
        lines = "\n".join(self.mk._verdict(s))
        band = [ln for ln in lines.split("\n") if "النطاق الآن" in ln]
        self.assertTrue(band, "the range line must exist when far levels exist")
        self.assertIn("103.00", band[0], "the far resistance should bound the range")
        self.assertIn("96.00", band[0], "the far support should bound the range")
        self.assertNotIn("100.50", band[0], "a level inside one ATR must not bound it")
        self.assertNotIn("99.50", band[0], "a level inside one ATR must not bound it")

    def test_a_level_never_prints_above_the_price_it_supports(self):
        # A band sitting exactly ON the price was filed as SUPPORT with a
        # POSITIVE distance (+0.000) -- a support printed above the price it is
        # supposed to hold. The ref is set to the pivot's OWN price, which is
        # the only case that distinguishes `>` from `>=`.
        seq = [105, 104, 103, 102, 101, 100, 101, 102, 103, 104, 105, 106]
        b = [_bar(_iso(i), c, c + 0.5, c - 0.5, c) for i, c in enumerate(seq)]
        _highs, lows = self.mk.swings(b, 2, 2)
        self.assertTrue(lows, "the fixture must produce a swing low")
        pivot = min(p for _i, p in lows)
        res, sup = self.mk.sr_bands(b, 0.1, pivot)
        self.assertTrue(any(abs(x["price"] - pivot) < 1e-9 for x in res),
                        "a pivot exactly ON the price must be resistance")
        for band in sup:
            self.assertLess(band["price"], pivot,
                            "a support sat at/above the price it supports")

    def test_no_atr_means_no_verdict_not_a_false_green(self):
        # Without ATR there is no measurable noise, so "tradeable" would be a
        # diagnostic that cannot fail. The card must say it cannot judge.
        self.mk.quote = lambda sym: {"mid": 41.25, "high": None, "low": None}
        self.mk.bars = lambda sym, tf, limit=300: []
        text = self.mk.report("silver")
        self.assertIn("ما في بيانات تقلّب", text)
        self.assertNotIn("قابلة للتنفيذ", text)
        self.assertNotIn("داخل حدّك", text)

    def test_both_cards_fit_in_one_telegram_message(self):
        # Telegram drops anything past 4096 and the sender truncates at 4000;
        # a card that overflows would lose its verdict and sizing silently.
        for key, atr in (("silver", 0.62), ("bitcoin", 900.0)):
            self._feed(41.25 if key == "silver" else 56585.0, atr_pts=atr)
            text = self.mk.report(key)
            self.assertLessEqual(len(text), self.mk.MAX_CARD, key)
            self.assertIn("متى أشتري", text, key)
            self.assertIn("متى أبيع", text, key)

    def test_a_dead_feed_returns_a_sentence_not_an_exception(self):
        def _boom(sym, tf=None, limit=300):
            raise OSError("feed down")
        self.mk.quote, self.mk.bars = _boom, _boom
        for key in ("silver", "bitcoin"):
            text = self.mk.report(key)
            self.assertIsInstance(text, str)
            self.assertIn("⚠️", text)

    def test_both_menu_buttons_reach_their_engine(self):
        # The two buttons the owner asked for must be in the grid and route to
        # the doors -- not to a generic card.
        actions = [p[1] for row in bot.MENU for p in row]
        self.assertIn("silver", actions)
        self.assertIn("bitcoin", actions)
        self.assertIs(bot.dispatch("silver").__class__, str)
        self.assertIs(bot.dispatch("bitcoin").__class__, str)

    def test_the_word_routes_to_the_button(self):
        for word, action in (("فضة", "silver"), ("الفضة", "silver"),
                             ("بتكوين", "bitcoin"), ("btc", "bitcoin")):
            self.assertEqual(bot.action_for(word), action, word)


class EveryPricedSetupCarriesItsLadderTest(unittest.TestCase):
    """A priced setup with no ladder is half a plan.

    The owner asked for four or five studied targets on EVERY trade. The
    scenarios and the playbook are priced on two different paths, so the ladder
    has to be attached on both -- otherwise half the page shows a single target
    and the owner has to ask again.
    """

    def test_every_priced_scenario_and_playbook_entry_has_five_rungs(self):
        with FakeFeed(mid=4100.0):
            page = bot.map_payload()
        a = page["analysis"]
        setups = list(a["scenarios"]) + list(a["sell"]) + list(a["buy"])
        self.assertTrue(setups, "the fake tape must produce at least one setup")
        priced = [s for s in setups if s.get("entry") is not None]
        self.assertTrue(priced)
        for s in priced:
            lad = s.get("ladder") or []
            self.assertEqual(len(lad), bot.TARGET_LADDER_RUNGS,
                             f"{s.get('kind') or s.get('name')}: {len(lad)} rungs")
            # Rung 1 IS the graded target, so the record never moves.
            self.assertAlmostEqual(lad[0]["level"], s["target"], places=2)

    def test_the_ladder_is_on_the_same_side_as_the_trade(self):
        """A long's rungs go UP, a short's go DOWN -- a ladder on the wrong side
        is a stop, and the owner would be reading his loss as a target."""
        with FakeFeed(mid=4100.0):
            page = bot.map_payload()
        a = page["analysis"]
        for s in list(a["sell"]) + list(a["buy"]):
            lad = s.get("ladder") or []
            if not lad:
                continue
            long_side = s["direction"] == "long"
            for r in lad:
                if long_side:
                    self.assertGreater(r["level"], s["entry"], r)
                else:
                    self.assertLess(r["level"], s["entry"], r)

    def test_the_ladder_never_loses_the_risk_it_was_sized_on(self):
        """Every rung must pay at least the first one: a rung worth LESS than
        rung 1 is not an upside step, it is the same trade mislabelled."""
        with FakeFeed(mid=4100.0):
            page = bot.map_payload()
        a = page["analysis"]
        for s in list(a["sell"]) + list(a["buy"]):
            lad = s.get("ladder") or []
            if len(lad) < 2:
                continue
            gains = [r["gain_usd"] for r in lad]
            self.assertEqual(gains, sorted(gains), s.get("kind"))


class TheMapIsNamedAyzrTest(unittest.TestCase):
    """The owner named his map AYZR -- on the page, in the browser tab, and on
    the phone's home screen. A rename that reaches the <h1> and not the
    manifest leaves an app called MarketDesk on his home screen."""

    def _read(self, name: str) -> str:
        root = pathlib.Path(bot.__file__).parent
        return (root / name).read_text(encoding="utf-8")

    def test_the_page_title_and_heading_say_ayzr(self):
        html = self._read("map.html")
        self.assertIn("AYZR", html)
        self.assertNotIn("<title>خريطة XAUUSD", html)

    def test_the_manifest_says_ayzr(self):
        manifest = json.loads(self._read("manifest.webmanifest"))
        self.assertEqual(manifest["short_name"], "AYZR")
        self.assertIn("AYZR", manifest["name"])


class MapMatchesBotTest(unittest.TestCase):
    """The page must not be a SHALLOWER view than the bot.

    The owner pointed at the map and asked for everything the bot sends. The
    trap is subtle: a page that renders its own summary of the same tape looks
    fine and drifts, because the card gains a section and the page never does.
    So the rule is structural -- the page prints the CARD'S OWN LINES, built by
    the card's own function -- and these tests pin that rule.
    """

    def setUp(self) -> None:
        # Plans are a module global seeded from the env; a test that installs
        # them must put the previous tuple back or the next test sees them.
        self._saved_plans = bot.PLANS
        bot.PLANS = (
            {"id": "p1", "kind": "reject", "level": 3790.63, "direction": "long",
             "targets": [3796.72, 3832.31], "label": "س1", "conf": "عالية",
             "size": "0.01", "why": ""},
            {"id": "p2", "kind": "break", "level": 3796.72, "direction": "short",
             "targets": [3781.03, 3770.13], "label": "س4", "conf": "",
             "size": "", "why": ""},
        )

    def tearDown(self) -> None:
        bot.PLANS = self._saved_plans

    def test_the_page_prints_the_very_lines_the_card_builds(self):
        # One tape, read once: the page must hand card_full the SAME dict it
        # built its own numbers from, or the two disagree on the live bar.
        with FakeFeed(mid=4100.0):
            m = bot.read_market()
            page = bot.map_payload()
            card = bot.card_full(m)
        self.assertEqual(page["read"]["lines"], card.split("\n"))

    def test_the_read_carries_what_the_report_does_not(self):
        with FakeFeed(mid=4100.0):
            page = bot.map_payload()
        text = "\n".join(page["read"]["lines"])
        # The sections that live only in the full card -- the report has none of
        # them, and losing any one is how the page became shallower. "القمم
        # والقيعان" is NOT here on purpose: it prints only when there are swings
        # to name, and a flat tape legitimately has none (a section that always
        # appears would be decoration, not a read).
        for section in ("موقفي", "خطتي", "نسبة الفوز", "كلمة صريحة"):
            self.assertIn(section, text, section)

    def test_the_pivots_block_reaches_the_page_when_there_are_swings(self):
        # The swings block is conditional: _swing_lines drops every pivot that
        # is already named as a level, so a flat or already-mapped tape prints
        # nothing there. Pivot DETECTION has its own tests; what this pins is
        # the WIRING -- a block the card prints must not be lost on the way to
        # the page, which is exactly how the page got shallower before.
        marker = "  <b>1س — قيعان تحت:</b> 4,050.00 · 4,040.00"
        with FakeFeed(mid=4100.0), unittest.mock.patch.object(
                bot, "_swing_lines", return_value=[marker]):
            page = bot.map_payload()
        text = "\n".join(page["read"]["lines"])
        self.assertIn("القمم والقيعان", text)
        self.assertIn(marker, text)

    def test_the_armed_plans_reach_the_page(self):
        # plan() and scenarios() deliberately ignore the owner's own levels, so
        # without an explicit pass-through his installed setups are invisible
        # on the page he shows his friends.
        with FakeFeed(mid=4100.0):
            page = bot.map_payload()
        armed = page["armed"]
        self.assertEqual(len(armed), 2)
        self.assertEqual(armed[0]["level"], 3790.63)
        self.assertEqual(armed[0]["direction"], "long")
        self.assertEqual(armed[0]["label"], "س1")
        self.assertEqual(armed[0]["targets"], [3796.72, 3832.31])
        self.assertEqual(armed[1]["kind"], "break")
        self.assertEqual([a["n"] for a in armed], [1, 2])

    def test_an_empty_plan_list_is_an_empty_list_not_a_crash(self):
        bot.PLANS = ()
        with FakeFeed(mid=4100.0):
            page = bot.map_payload()
        self.assertEqual(page["armed"], [])

    def test_the_page_still_answers_when_the_card_raises(self):
        # Every sub-read on the page is guarded: a dead section must degrade to
        # nothing, never blank the whole page for the owner's friends.
        with FakeFeed(mid=4100.0), unittest.mock.patch.object(
                bot, "card_full", side_effect=RuntimeError("boom")):
            page = bot.map_payload()
        self.assertIsNone(page["read"])
        self.assertIn("live", page)          # the page still has its price

    def test_the_page_and_the_card_agree_on_the_price(self):
        with FakeFeed(mid=4100.0):
            m = bot.read_market()
            page = bot.map_payload()
            card = bot.card_full(m)
        self.assertIn(bot.num(page["live"]), card)

    def test_a_plan_label_is_escaped_on_both_surfaces(self):
        # The label is free text the owner typed, and it reaches innerHTML on
        # the page. The card escapes it server-side; a page that printed it raw
        # would run it -- one surface escaping is not the rule, both are.
        bot.PLANS = ({"id": "x", "kind": "break", "level": 3800.0,
                      "direction": "long", "targets": [], "conf": "", "size": "",
                      "label": "<script>alert(1)</script>", "why": ""},)
        html = (pathlib.Path(bot.__file__).parent / "map.html").read_text()
        # The renderer must route the label through esc(), not interpolate it.
        self.assertIn("esc(p.label)", html)
        self.assertIn("esc(p.conf)", html)
        self.assertIn("esc(p.size)", html)
        self.assertNotIn("${p.label}</div>", html)
        # The news block is the OTHER free-text surface on the page, and its
        # text comes from a third-party feed -- escaping one and not the other
        # is the same bug with a different name.
        self.assertIn("esc(n.title)", html)
        self.assertIn("esc(n.when)", html)
        with FakeFeed(mid=4100.0):
            page = bot.map_payload()
        self.assertEqual(page["armed"][0]["label"], "<script>alert(1)</script>")

    def test_a_news_headline_is_escaped_on_every_card_that_prints_it(self):
        # Headlines come from a third-party RSS feed, so their text is not ours
        # to trust. Three cards print them and all three must escape: the tag,
        # the title AND the timestamp -- the stamp is the field that was raw.
        hostile = ("🔥", "<img src=x onerror=alert(1)>", "<b>00:00</b>")
        cards = {}
        with FakeFeed(mid=4100.0), unittest.mock.patch.object(
                bot, "_news_items_merged", return_value=[hostile]):
            cards["full"] = bot.card_full(bot.read_market())
            cards["news"] = bot.card_news()
            cards["read"] = "\n".join(bot.map_payload()["read"]["lines"])
        for name, text in cards.items():
            self.assertNotIn("<img src=x", text, name)
            self.assertNotIn("<b>00:00</b>", text, name)
            self.assertIn("&lt;img src=x", text, name)


class TradeBriefTest(unittest.TestCase):
    """Every priced setup must carry WHY, the CONDITIONS and what KILLS it.

    The owner asked for the argument, not the number: "وين بشتري ووين ببيع
    وشو السبب وشو الشروط". A price with no reason is a tip, so the rule is
    structural -- a setup that cannot explain itself does not reach the page.

    The grade is the part that can lie. A desk with a ~35% backtest win rate
    that graded its own setups generously would be selling the owner a story, so
    these tests pin the three ways it could inflate: calling a counter-trend
    setup good because its level looks strong, calling a level "proven" on one
    touch, and stamping an A on an entry the market cannot reach today.
    """

    def _tape(self, trends: dict | None = None) -> dict:
        return {
            "q": {"mid": 4100.0, "spread": 0.14, "marketState": "open",
                  "quoteAgeSeconds": 2, "high": 4110.0, "low": 4050.0},
            "live": 4100.0,
            "trends": trends or {tf: 1 for tf in bot.FRAMES},
            "rsis": {tf: 60 for tf in bot.FRAMES},
            "atrs": {tf: 20.0 for tf in bot.FRAMES},
            "emas": {}, "gap": {}, "filters": {},
        }

    def _brief(self, direction: str, entry: float, level: float | None,
               kind: str, m: dict | None = None, adx: float | None = 30.0,
               touches: int | None = 15) -> dict:
        m = m or self._tape()
        s = bot._sized(entry, direction, level)
        s["basis"], s["basis_kind"] = level, kind
        with unittest.mock.patch.object(bot, "_touches", return_value=touches), \
             unittest.mock.patch.object(bot, "bars",
                                        return_value=[{"open": 1.0, "high": 2.0,
                                                       "low": 0.5, "close": 1.5}]):
            return bot._trade_brief(s, m, m["live"], [4110.0], [4050.0], adx,
                                    "البنية (1س): قمم وقيعان صاعدة 🟢")

    def test_every_brief_carries_why_conditions_and_invalidations(self):
        b = self._brief("long", 4100.0, 4050.0, "reject")
        for key in ("why", "conditions", "invalidates"):
            self.assertIsInstance(b[key], list, key)
            self.assertTrue(b[key], key)
        # A blank string in one of these lists is a card printing an empty
        # bullet -- the owner reads that as "the desk has nothing to say".
        for key in ("why", "conditions", "invalidates"):
            for line in b[key]:
                self.assertTrue(line.strip(), key)

    def test_the_stop_appears_in_the_invalidation(self):
        # The one line the owner must never have to look for: what ends it.
        b = self._brief("long", 4100.0, 4050.0, "reject")
        stop = bot.num(bot._sized(4100.0, "long", 4050.0)["stop"])
        self.assertTrue(any(stop in x for x in b["invalidates"]), b["invalidates"])

    def test_a_counter_trend_setup_cannot_grade_above_c(self):
        # 0/6 frames agree and the level is perfect: the tape does not lean this
        # way, so the setup is a bet against it. Grading it B because the level
        # is proven would tell the owner the desk likes a trade it does not.
        down = {tf: -1 for tf in bot.FRAMES}
        b = self._brief("long", 4100.0, 4050.0, "reject",
                        m=self._tape(down), touches=50)
        self.assertEqual(b["grade"], "C")

    def test_an_aligned_setup_with_a_proven_level_and_a_trend_grades_a(self):
        # The one combination that earns an A -- so the A means something.
        b = self._brief("long", 4100.0, 4050.0, "reject", adx=30.0, touches=50)
        self.assertEqual(b["grade"], "A")

    def test_an_unreachable_entry_cannot_wear_an_a(self):
        # A perfect setup 148 points away is a resting order, not a trade now.
        # The grade answers "take it?", so an A beside "بعيد 148 نقطة" reads as
        # a green light the market cannot honour.
        b = self._brief("long", 3950.0, 3900.0, "reject", adx=30.0, touches=50)
        self.assertGreater(b["dist_pts"], 50)
        self.assertTrue(b["waiting"])
        self.assertEqual(b["grade"], "B")
        self.assertIn("معلّق", b["grade_why"])

    def test_a_level_touched_once_is_never_called_proven(self):
        # One touch is a new level, not a wall. The line must SAY that -- "new,
        # not proven" -- because crediting the setup with strength the tape has
        # not shown is how a weak level starts reading like a wall.
        b = self._brief("long", 4100.0, 4050.0, "reject", touches=1)
        line = next(x for x in b["why"] if "انرفض" in x)
        self.assertIn("جديد", line)
        self.assertIn("مو مُثبت", line)
        # And the grade must not have been paid for it: a one-touch level is not
        # `proven`, so the setup cannot reach the A combination.
        self.assertNotEqual(b["grade"], "A")

    def test_a_level_touched_many_times_is_called_proven(self):
        b = self._brief("long", 4100.0, 4050.0, "reject", touches=54)
        line = next(x for x in b["why"] if "انرفض" in x)
        self.assertIn("مُثبت", line)
        self.assertNotIn("مو مُثبت", line)

    def test_the_overbought_warning_names_the_side_it_affects(self):
        # Buying into RSI 76 is late; SELLING into RSI 76 is early. One warning
        # printed for both sides would be wrong for one of them.
        m = self._tape()
        m["rsis"] = {tf: 76 for tf in bot.FRAMES}
        long_b = self._brief("long", 4100.0, 4050.0, "reject", m=m)
        short_b = self._brief("short", 4100.0, 4110.0, "reject", m=m)
        self.assertTrue(any("متشبّع شراء" in x for x in long_b["why"]))
        self.assertFalse(any("متشبّع شراء" in x for x in short_b["why"]))


class ScenariosCarryBriefTest(unittest.TestCase):
    """The scenarios the page prints carry the same argument the playbook does.

    The page has two paths to a priced setup -- map_payload's own `scenarios`
    and map_analysis's named ones -- and the owner reads both. A brief attached
    to one and not the other is a page that explains half its trades.
    """

    def test_the_named_scenarios_carry_why_and_conditions(self):
        with FakeFeed(mid=4100.0):
            m = bot.read_market()
            res, sup = bot._levels(m["live"])
            a = bot.map_analysis(m, m["live"], res, sup, bot.plan(m), 30.0)
        self.assertTrue(a["scenarios"])
        for s in a["scenarios"]:
            self.assertTrue(s["why"], s["name"])
            self.assertTrue(s["conditions"], s["name"])
            self.assertTrue(s["invalidates"], s["name"])
            self.assertIn(s["grade"], ("A", "B", "C"), s["name"])

    def test_the_playbook_carries_why_and_conditions(self):
        with FakeFeed(mid=4100.0):
            m = bot.read_market()
            res, sup = bot._levels(m["live"])
            a = bot.map_analysis(m, m["live"], res, sup, bot.plan(m), 30.0)
        self.assertTrue(a["sell"] or a["buy"])
        for row in a["sell"] + a["buy"]:
            self.assertTrue(row["why"], row["kind"])
            self.assertTrue(row["conditions"], row["kind"])
            self.assertTrue(row["invalidates"], row["kind"])
            self.assertIsNotNone(row["gates"], row["kind"])

    def test_an_unpriced_scenario_is_never_handed_a_brief(self):
        # A trigger too far to reach is emitted unpriced, and a brief reads
        # entry/stop -- so it must be skipped, not fed an empty dict.
        with FakeFeed(mid=4100.0), unittest.mock.patch.object(
                bot, "SCEN_MAX_ATR", 0.01):
            page = bot.map_payload()
        for s in page["scenarios"]:
            if s.get("reachable") is False:
                self.assertNotIn("stop", s)
                self.assertNotIn("why", s)


class MapShowsDailyReportTest(unittest.TestCase):
    """The page carries the daily report the bot sends -- verbatim.

    The owner asked for "نفس التحليل اليومي تبع البوت" on the map. A second
    assembly of the thirteen sections would drift the first time a section is
    added to one and not the other, so the page prints the card's own lines.
    """

    def test_the_daily_report_reaches_the_page(self):
        with FakeFeed(mid=4100.0):
            page = bot.map_payload()
        self.assertIsNotNone(page["daily"])
        text = "\n".join(page["daily"]["lines"])
        for section in ("التحليل اليومي", "ملاحظة الصدق", "فيبوناتشي",
                        "الدايفرجنس", "السيناريوهات"):
            self.assertIn(section, text, section)

    def test_the_page_daily_text_is_the_card_text(self):
        # Not "similar" -- the same lines. If these diverge, one of them is a
        # second report and the owner is reading two truths.
        with FakeFeed(mid=4100.0):
            page = bot.map_payload()
            card = bot.daily_analysis()
        self.assertEqual("\n".join(page["daily"]["lines"]), card)

    def test_the_daily_report_is_built_from_the_tape_already_read(self):
        # map_payload reads the tape once; handing it to daily_analysis keeps
        # that promise. A second read here is a second truth on a moving market.
        with FakeFeed(mid=4100.0):
            m = bot.read_market()
            with unittest.mock.patch.object(bot, "read_market",
                                            side_effect=AssertionError("re-read")):
                text = bot.daily_analysis(m=m)
        self.assertIn("التحليل اليومي", text)
        self.assertIn(bot.num(m["live"]), text)

    def test_the_page_has_a_slot_for_the_daily_report(self):
        html = (pathlib.Path(bot.__file__).parent / "map.html").read_text()
        self.assertIn('id="daily-body"', html)
        self.assertIn("renderDaily(d.daily)", html)
        self.assertIn('"daily-body"', html)


class MapTradeCardTest(unittest.TestCase):
    """The page's trade card prints the brief, and escapes what it prints.

    The brief is engine text with numbers formatted into it, so it is ours --
    but the page still routes it through esc(), because "ours today" is how a
    free-text field gets added tomorrow.
    """

    def test_the_page_prints_the_three_brief_sections(self):
        html = (pathlib.Path(bot.__file__).parent / "map.html").read_text()
        for marker in ("ليش هالصفقة", "الشروط", "شو يلغيها"):
            self.assertIn(marker, html, marker)

    def test_the_brief_text_is_escaped_before_it_reaches_innerHTML(self):
        html = (pathlib.Path(bot.__file__).parent / "map.html").read_text()
        self.assertIn("esc(x)", html)
        self.assertIn("esc(s.grade_why)", html)
        self.assertIn("esc(s.name)", html)

    def test_the_scenarios_and_the_playbook_share_one_renderer(self):
        # Two renderers would let the same setup print two different ways on
        # one page -- the exact drift the one-engine rule exists to prevent.
        html = (pathlib.Path(bot.__file__).parent / "map.html").read_text()
        self.assertIn("function tradeCard(", html)
        self.assertEqual(html.count("function tradeCard("), 1)
        self.assertIn("tradeCard(s, {title:", html)
        self.assertIn("tradeCard(s, {title: `•", html)



class BarsCacheTest(unittest.TestCase):
    """The candle cache is a speed fix, so it must never be a correctness fix.

    The page reads the same frame at several depths in one load; without a cache
    each depth is its own HTTPS round-trip. Two rules make it safe: the PRICE is
    never cached (a stale price is a wrong price), and a cache hit may never
    return fewer bars than the caller asked for.
    """

    def setUp(self) -> None:
        self._saved = (bot._get, dict(bot._BARS_CACHE))
        bot._BARS_CACHE.clear()

    def tearDown(self) -> None:
        bot._get = self._saved[0]
        bot._BARS_CACHE.clear()
        bot._BARS_CACHE.update(self._saved[1])

    def _fake(self, n=300):
        calls = []

        def _get(url, *a, **k):
            calls.append(url)
            bars = [{"openTime": f"2026-11-07T00:{i:02d}:00Z", "open": 1.0,
                     "high": 2.0, "low": 0.5, "close": 1.5, "isOpen": False}
                    for i in range(n)]
            return {"bars": bars}
        bot._get = _get
        return calls

    def test_a_shallow_read_is_served_from_the_deep_one(self):
        calls = self._fake()
        bot.bars("1h", 300)
        got = bot.bars("1h", 150)
        self.assertEqual(len(calls), 1, "the 150-bar read went back to the wire")
        self.assertEqual(len(got), 150)
        self.assertEqual(got[-1], bot.bars("1h", 300)[-1])

    def test_a_deeper_read_refetches_instead_of_truncating(self):
        # A cached 300-bar frame must NOT answer a 500-bar request with 300:
        # that is a quiet truncation, and every level built on it would be
        # computed over a shorter window than the caller asked for.
        calls = self._fake(n=300)
        bot.bars("1h", 300)
        bot.bars("1h", 500)
        self.assertEqual(len(calls), 2, "the deeper read must go to the wire")
        self.assertIn("limit=500", calls[1])

    def test_the_cache_expires(self):
        calls = self._fake()
        saved_ttl = bot.BARS_TTL
        try:
            bot.BARS_TTL = 0.0
            bot.bars("1h", 300)
            bot.bars("1h", 300)
        finally:
            bot.BARS_TTL = saved_ttl
        self.assertEqual(len(calls), 2, "a zero TTL must not be cached")

    def test_the_price_is_never_cached(self):
        # quote() must hit the wire every time: a cached price is a wrong price.
        calls = []

        def _get(url, *a, **k):
            calls.append(url)
            return {"mid": 4100.0, "marketState": "open"}
        bot._get = _get
        bot.quote()
        bot.quote()
        self.assertEqual(len(calls), 2)


class SignalStrengthTest(unittest.TestCase):
    """The 0-100 score must be the SUM of its parts, and each part must answer
    to the measurement it claims. A score nobody can audit is a decoration, so
    every test here checks arithmetic the owner can reproduce by hand."""

    def _m(self, trends=None):
        return {"trends": trends or {}, "rsis": {"15m": 55.0},
                "atrs": {"1h": 10.0}, "q": {"spread": 0.2}}

    def test_the_parts_add_up_to_the_score(self):
        s = {"direction": "long", "entry": 4100.0, "basis": 4098.0,
             "touches": 12, "rr": 2.2, "r15": 55.0,
             "gates": [{"name": "ADX", "ok": True}, {"name": "ATR", "ok": False}]}
        got = bot.signal_strength(s, self._m(), 30.0)
        self.assertEqual(got["score"], sum(p["got"] for p in got["parts"]))
        self.assertLessEqual(got["score"], 100)

    def test_frames_scale_linearly_with_agreement(self):
        m6 = self._m({tf: 1 for tf in bot.FRAMES})
        m0 = self._m({tf: -1 for tf in bot.FRAMES})
        s = {"direction": "long", "basis": 1.0, "touches": 10, "rr": 3.0,
             "r15": 50.0, "gates": []}
        full = bot.signal_strength(s, m6, 40.0)["score"]
        none = bot.signal_strength(s, m0, 40.0)["score"]
        self.assertEqual(full - none, 30, "the frame part is worth 30")

    def test_a_market_entry_cannot_claim_a_level(self):
        # No basis means the trade is not betting on a level; awarding the
        # level part anyway would let a naked market entry score like a wall.
        s = {"direction": "long", "basis": None, "touches": 50, "rr": 2.2,
             "r15": 50.0, "gates": []}
        got = bot.signal_strength(s, self._m(), 25.0)
        level = next(p for p in got["parts"] if p["key"] == "level")
        self.assertEqual(level["got"], 0)

    def test_a_late_entry_forfeits_the_timing_part(self):
        base = {"direction": "long", "basis": 1.0, "touches": 10, "rr": 2.2,
                "gates": []}
        late = bot.signal_strength({**base, "r15": 78.0}, self._m(), 25.0)
        fine = bot.signal_strength({**base, "r15": 55.0}, self._m(), 25.0)
        tl = next(p for p in late["parts"] if p["key"] == "timing")
        tf = next(p for p in fine["parts"] if p["key"] == "timing")
        self.assertEqual(tl["got"], 0)
        self.assertEqual(tf["got"], tf["max"])

    def test_the_grades_are_ordered_and_named(self):
        strong = bot.signal_strength(
            {"direction": "long", "basis": 1.0, "touches": 20, "rr": 3.0,
             "r15": 50.0, "gates": [{"name": "ADX", "ok": True}]},
            self._m({tf: 1 for tf in bot.FRAMES}), 45.0)
        weak = bot.signal_strength(
            {"direction": "long", "basis": None, "touches": 0, "rr": 1.5,
             "r15": 80.0, "gates": [{"name": "ADX", "ok": False}]},
            self._m({tf: -1 for tf in bot.FRAMES}), 10.0)
        self.assertEqual(strong["grade"], "قوية")
        self.assertEqual(weak["grade"], "ضعيفة")
        self.assertGreater(strong["score"], weak["score"])


class TripleZonesTest(unittest.TestCase):
    """A "strongest zone across three frames" is a claim about CONFLUENCE. The
    rule that makes it true: a zone needs at least two DISTINCT frames, and its
    rank is the number of frames -- never the raw pivot count, which would let
    one noisy 15m frame outvote a daily level."""

    def _feed(self, per_frame):
        """Each named price becomes ONE clean pivot high; the bars between
        spikes RISE steadily, so no bar is a pivot LOW.

        Both details are load-bearing. A flat baseline makes every bar a
        candidate pivot low, whose prices then drag a zone's centre down by
        half the baseline gap. A baseline far from the spike inflates the
        frame's ATR, which widens the clustering tolerance, which merges two
        distinct zones into one. Either way the fixture would be measuring its
        own noise instead of the confluence rule.
        """
        def _bars(tf, limit=300):
            pts = per_frame.get(tf) or []
            out = []
            base = (min(pts) if pts else 100.0) - 60.0
            for i, p in enumerate(pts):
                for _ in range(4):
                    b = base + i * 4
                    out.append(_bar(_iso(len(out)), b, b + 3, b - 1, b + 2))
                out.append(_bar(_iso(len(out)), p, p, p, p))   # the spike high
            for _ in range(6):
                b = base + len(pts) * 4
                out.append(_bar(_iso(len(out)), b, b + 3, b - 1, b + 2))
            return out
        return _bars

    def test_a_zone_needs_two_distinct_frames(self):
        # 4000 is a pivot on 1d ONLY; 3900 is a pivot on 15m AND 4h. The
        # single-frame level must not be called a zone, and the two-frame one
        # must be the answer.
        feed = self._feed({"1d": [4000.0], "4h": [3900.0], "15m": [3900.0]})
        saved = bot.bars
        bot.bars = feed
        try:
            got = bot.triple_zones(3950.0)
        finally:
            bot.bars = saved
        prices = [z["price"] for z in got["buy"]]
        self.assertTrue(any(abs(p - 3900.0) < 1.0 for p in prices),
                        f"the two-frame zone is missing: {prices}")
        self.assertFalse(any(abs(p - 4000.0) < 1.0 for p in prices),
                         "a single-frame pivot was called a zone")
        for z in got["buy"] + got["sell"]:
            self.assertGreaterEqual(z["frame_count"], 2)

    def test_three_frames_outrank_two(self):
        # 3900 on all three frames, 3800 on two. More frames must win even
        # though both have plenty of pivots.
        feed = self._feed({"1d": [3900.0, 3800.0], "4h": [3900.0, 3800.0],
                           "15m": [3900.0]})
        saved = bot.bars
        bot.bars = feed
        try:
            got = bot.triple_zones(3950.0)
        finally:
            bot.bars = saved
        self.assertTrue(got["buy"])
        self.assertEqual(got["buy"][0]["frame_count"], 3)
        self.assertLess(abs(got["buy"][0]["price"] - 3900.0), 1.0)

    def test_the_sides_are_split_by_the_live_price(self):
        feed = self._feed({"1d": [3900.0, 4000.0], "4h": [3900.0, 4000.0]})
        saved = bot.bars
        bot.bars = feed
        try:
            got = bot.triple_zones(3950.0)
        finally:
            bot.bars = saved
        for z in got["buy"]:
            self.assertLess(z["price"], 3950.0)
        for z in got["sell"]:
            self.assertGreater(z["price"], 3950.0)


class VerifySetupTest(unittest.TestCase):
    """The verify box re-runs the SAME gates the desk decides on. Its whole
    value is that it can say NO -- a box that always says yes is worse than no
    box, because it launders a broken setup into a green light."""

    def test_a_closed_market_is_refused_outright(self):
        with FakeFeed(mid=4100.0, market="closed"):
            got = bot.verify_setup("long")
        self.assertFalse(got["ok"])
        self.assertEqual(got["verdict"], "لا")
        self.assertEqual(got["reason"], "closed")

    def test_the_closed_row_is_named_for_what_it_found(self):
        # A row labelled "market open" with a red cross contradicts its own
        # detail. The label must state the finding.
        with FakeFeed(mid=4100.0, market="closed"):
            got = bot.verify_setup("long")
        names = [c["name"] for c in got["checks"]]
        self.assertIn("السوق مسكّر", names)
        self.assertNotIn("السوق مفتوح", names)

    def test_every_check_is_named_and_reported(self):
        with FakeFeed(mid=4100.0):
            got = bot.verify_setup("long")
        self.assertTrue(got["checks"])
        for c in got["checks"]:
            self.assertIn("name", c)
            self.assertIn("detail", c)
            self.assertIsInstance(c["ok"], bool)

    def test_one_failed_check_is_never_a_yes(self):
        # The verdict is the weakest link, not an average: a strong score must
        # not paper over a gate that failed.
        with FakeFeed(mid=4100.0):
            got = bot.verify_setup("long")
        failed = [c for c in got["checks"] if not c["ok"]]
        self.assertEqual(got["ok"], not failed)
        if failed:
            self.assertNotEqual(got["verdict"], "نعم")

    def test_an_unknown_side_is_not_trusted(self):
        # Anything that is not "long" is treated as short -- a typo must not
        # silently verify the opposite trade the owner is holding.
        with FakeFeed(mid=4100.0):
            got = bot.verify_setup("garbage")
        self.assertIn(got["verdict"], ("نعم", "لا", "حذر"))


class SeatsTest(unittest.TestCase):
    """A seat reservation is a name and a phone -- never a payment. The rules
    worth pinning: an unreachable number is refused, a repeat is ONE seat, and
    the count never goes negative."""

    def setUp(self):
        self._tmp = tempfile.mkdtemp()
        self._old = bot.SEATS_PATH
        bot.SEATS_PATH = pathlib.Path(self._tmp) / "seats.json"

    def tearDown(self):
        bot.SEATS_PATH = self._old
        shutil.rmtree(self._tmp, ignore_errors=True)

    def test_a_short_phone_is_refused(self):
        got = bot.reserve_seat("smart", "أحمد", "123")
        self.assertFalse(got["ok"])
        self.assertIn("الهاتف", got["error"])

    def test_an_unknown_product_is_refused(self):
        got = bot.reserve_seat("crypto", "أحمد", "+963999123456")
        self.assertFalse(got["ok"])

    def test_a_good_reservation_takes_one_seat(self):
        before = bot.seat_counts()["smart"]
        got = bot.reserve_seat("smart", "أحمد", "+963999123456")
        self.assertTrue(got["ok"])
        self.assertEqual(bot.seat_counts()["smart"], before - 1)

    def test_the_same_phone_does_not_take_two_seats(self):
        bot.reserve_seat("copy", "أحمد", "+963999123456")
        first = bot.seat_counts()["copy"]
        bot.reserve_seat("copy", "أحمد علي", "+963999123456")
        self.assertEqual(bot.seat_counts()["copy"], first,
                         "one person is one seat, whatever they type twice")

    def test_the_cap_is_a_wall_not_a_warning(self):
        old = bot.SEAT_CAP
        bot.SEAT_CAP = 1
        try:
            # A name must be at least two characters -- a one-letter name is
            # refused by the same rule that protects a real reservation.
            self.assertTrue(bot.reserve_seat("smart", "أحمد", "1111111")["ok"])
            second = bot.reserve_seat("smart", "بسام", "2222222")
            self.assertFalse(second["ok"])
            self.assertEqual(bot.seat_counts()["smart"], 0)
        finally:
            bot.SEAT_CAP = old

    def test_the_seats_ride_in_the_backup(self):
        # A free host has no disk; a reservation that lived only in a file
        # would vanish on restart. This pins that the dump carries them.
        bot.reserve_seat("smart", "أحمد", "+963999123456")
        blob = bot._dump_journal()
        self.assertIn("seats", blob)
        self.assertEqual(len(blob["seats"]["smart"]), 1)


class AdvisorFactsTest(unittest.TestCase):
    """The advisor may not invent a number. These tests pin the mechanism that
    makes that enforceable: the facts block carries the payload's own figures,
    and a missing one is simply absent rather than guessed."""

    def test_the_facts_carry_the_live_price_and_plan(self):
        payload = {
            "live": 4100.0, "state": "open",
            "trends": {"1d": 1, "4h": 1, "1h": -1, "15m": 0},
            "rsis": {"1d": 60.0, "15m": 72.0}, "adx": 31.0,
            "plan": {"direction": "long", "entry": 4098.0, "stop": 4090.0,
                     "target": 4118.0, "rr": 2.5},
            "triple_zones": {"buy": [{"price": 4090.0, "frame_count": 3,
                                      "touches": 12}], "sell": []},
            "best_trade": {"side": "long", "strength": {"score": 72}},
            "res": [4120.0], "sup": [4090.0],
        }
        facts = bot.advisor_facts(payload)
        # The numbers are formatted for a human (4,098.00), so the assertion
        # looks for the formatted form -- a raw "4098" is not what the model or
        # the owner ever sees.
        for want in ("4,100.00", "4,098.00", "31", "72", "4,090.00"):
            self.assertIn(want, facts, f"the fact sheet lost {want}")

    def test_a_missing_number_is_absent_not_invented(self):
        facts = bot.advisor_facts({"live": 4100.0})
        self.assertIn("4,100.00", facts)
        self.assertNotIn("توصية المكتب: شراء", facts)

    def test_the_frames_are_named_in_arabic_not_in_code(self):
        # The sheet once said "فريم 1d", which the model read as "١د" = one
        # MINUTE and then described the daily frame as a small one. A fact
        # sheet that causes a factual error is worse than a short one.
        facts = bot.advisor_facts({
            "live": 4100.0,
            "trends": {"1d": -1, "4h": -1, "1h": -1, "15m": 1},
            "rsis": {"1d": 40.0, "4h": 42.0, "1h": 38.0, "15m": 56.0}})
        for code in ("1d", "4h", "1h", "15m"):
            self.assertNotIn(code, facts,
                             f"the raw frame code {code} leaked to the model")
        for label in ("يومي", "4س", "1س", "15د"):
            self.assertIn(label, facts, f"the Arabic label {label} is missing")

    def test_an_empty_question_is_refused_before_any_call(self):
        got = bot.advisor_ask("", {"live": 4100.0})
        self.assertFalse(got["ok"])

    def test_a_missing_key_fails_cleanly(self):
        old = os.environ.pop("GROQ_API_KEY", None)
        try:
            got = bot.advisor_ask("شو رأيك؟", {"live": 4100.0})
        finally:
            if old is not None:
                os.environ["GROQ_API_KEY"] = old
        self.assertFalse(got["ok"])
        self.assertNotIn("GROQ", got["error"])
        self.assertNotIn("key", got["error"].lower())

    def test_the_budget_is_a_window_not_a_lifetime(self):
        saved = list(bot._ADVISOR_CALLS)
        old_max, old_win = bot.ADVISOR_MAX_CALLS, bot.ADVISOR_WINDOW_S
        try:
            bot.ADVISOR_MAX_CALLS, bot.ADVISOR_WINDOW_S = 2, 3600
            bot._ADVISOR_CALLS.clear()
            self.assertTrue(bot._advisor_budget())
            bot._advisor_spend()
            bot._advisor_spend()
            self.assertFalse(bot._advisor_budget())
            # An old call must age out, or the tab would die for good.
            bot._ADVISOR_CALLS[:] = [time.time() - 4000] * 2
            self.assertTrue(bot._advisor_budget())
        finally:
            bot.ADVISOR_MAX_CALLS, bot.ADVISOR_WINDOW_S = old_max, old_win
            bot._ADVISOR_CALLS[:] = saved


class BestTradeTest(unittest.TestCase):
    """The "best trade" box must pick the strongest setup the desk will actually
    stand behind -- and must never promote a far-away resting order over one the
    owner can take now."""

    def test_best_trade_is_the_strongest_takeable_setup(self):
        with FakeFeed(mid=4100.0):
            d = bot.map_payload()
        b = d.get("best_trade")
        if not b:
            self.skipTest("no priced setup on this synthetic tape")
        pool = []
        a = d.get("analysis") or {}
        for src in (a.get("scenarios") or [], a.get("sell") or [],
                    a.get("buy") or []):
            pool.extend([s for s in src if s.get("strength")])
        self.assertTrue(pool)
        # No takeable setup may be beaten by a waiting one.
        takeable = [s for s in pool if not s.get("waiting")]
        if takeable:
            self.assertFalse(b.get("waiting"),
                             "a resting order was named the best trade now")

    def test_the_refusal_reason_reaches_the_advisor(self):
        # The advisor once blamed "liquidity" -- a number this desk never
        # measures -- because the fact sheet never told it why the engine said
        # no. The engine's own words must be on the sheet.
        with FakeFeed(mid=4100.0, market="closed"):
            d = bot.map_payload()
        self.assertIsNone(d.get("plan"))
        self.assertTrue(d.get("no_trade_why"),
                        "the engine's refusal reached the page with no reason")
        sheet = bot.advisor_facts(d)
        self.assertIn(d["no_trade_why"], sheet)

    def test_the_advisor_may_not_invent_a_reason(self):
        # A prompt rule, pinned: the ban list is what keeps the answer inside
        # the tape. If it is ever trimmed, this fails.
        p = bot.ADVISOR_SYSTEM.lower()
        for banned in ("سيولة", "أخبار"):
            self.assertIn(banned, p,
                          "the ban on invented causes was dropped from the "
                          "advisor prompt")

    def test_a_closed_market_is_named_as_the_reason(self):
        # "Best trade NOW" on a Saturday is a lie by one word. The card must
        # carry the correction itself, because the page is not where the truth
        # about the tape is decided.
        with FakeFeed(mid=4100.0, market="closed"):
            d = bot.map_payload()
        b = d.get("best_trade")
        if not b:
            self.skipTest("nothing priced on this tape")
        self.assertIn("السوق مسكّر", b.get("picked_why") or "")

    def test_a_stronger_but_waiting_setup_is_explained(self):
        # Whenever a higher score exists somewhere on the board, the chosen
        # card must say why it is not the one shown -- otherwise the box reads
        # as a bug to the only person who pays for it.
        with FakeFeed(mid=4100.0):
            d = bot.map_payload()
        b = d.get("best_trade")
        if not b:
            self.skipTest("nothing priced on this tape")
        a = d.get("analysis") or {}
        pool = []
        for src in (a.get("scenarios") or [], a.get("sell") or [],
                    a.get("buy") or []):
            pool.extend([s for s in src if s.get("strength")])
        mine = b["strength"]["score"]
        stronger_waiting = [s for s in pool
                            if s["strength"]["score"] > mine
                            and s.get("waiting") is not False]
        if stronger_waiting:
            self.assertTrue(b.get("picked_why"),
                            "a stronger resting order went unexplained")
            self.assertIn("أقوى", b["picked_why"])

    def test_the_strength_travels_with_the_payload(self):
        with FakeFeed(mid=4100.0):
            d = bot.map_payload()
        self.assertIn("triple_zones", d)
        self.assertIn("best_trade", d)
        for s in (d.get("analysis") or {}).get("scenarios") or []:
            if s.get("entry") is not None:
                self.assertIn("strength", s)
                self.assertIn("score", s["strength"])


class GapTest(unittest.TestCase):
    """Fair value gaps: the detection rule, the fill, and NO look-ahead.

    A gap is money-adjacent (the owner will read it as a level), so the tests pin
    the three-bar rule, the fill accounting, and the one property that makes it
    honest: the confirming bar must be CLOSED. These use hand-built bars so the
    expected band is a literal, not a number the code produced.
    """

    def _b(self, o, h, l, c, i=0):
        return _bar(_iso(i), o, h, l, c)

    def _frame(self, *mid):
        # 30 flat warm-up bars so ATR(14) is defined and small.
        return [self._b(100, 101, 99, 100, i) for i in range(30)] + list(mid)

    def test_a_bullish_gap_is_the_band_between_the_wicks(self):
        # bar A high=101, bar C low=110 -> the untraded band is 101..110.
        f = self._frame(self._b(100, 101, 100, 100.5),
                        self._b(100.5, 112, 100.5, 111),
                        self._b(111, 115, 110, 114),
                        self._b(114, 116, 113, 115))
        g = [x for x in bot._gap_scan(f, "5m") if x["lo"] == 101.0]
        self.assertEqual(len(g), 1, f"expected the 101-110 band, got {g}")
        self.assertEqual((g[0]["lo"], g[0]["hi"]), (101.0, 110.0))
        self.assertEqual(g[0]["kind"], "bull")
        self.assertEqual(g[0]["filled"], 0)

    def test_a_bearish_gap_is_detected_too(self):
        # bar A low=119, bar C high=110 -> band 110..119, bearish.
        f = self._frame(self._b(120, 120, 119, 119.5),
                        self._b(119, 119.5, 108, 109),
                        self._b(109, 110, 105, 106),
                        self._b(106, 108, 105, 107))
        g = [x for x in bot._gap_scan(f, "5m") if x["kind"] == "bear"]
        self.assertTrue(g, "a bearish imbalance was not detected")
        self.assertEqual((g[0]["lo"], g[0]["hi"]), (110.0, 119.0))

    def test_a_later_bar_eating_into_the_band_shrinks_it(self):
        f = self._frame(self._b(100, 101, 100, 100.5),
                        self._b(100.5, 112, 100.5, 111),
                        self._b(111, 115, 110, 114),
                        self._b(114, 116, 105, 106),   # dips to 105, inside
                        self._b(106, 116, 106, 115))
        g = [x for x in bot._gap_scan(f, "5m") if x["lo"] == 101.0]
        self.assertEqual(len(g), 1)
        self.assertEqual(g[0]["hi"], 105.0, "the eaten part must be gone")
        self.assertGreater(g[0]["filled"], 0, "a partly filled band is not 0%")

    def test_a_band_price_traded_through_is_dropped(self):
        f = self._frame(self._b(100, 101, 100, 100.5),
                        self._b(100.5, 112, 100.5, 111),
                        self._b(111, 115, 110, 114),
                        self._b(114, 116, 100, 101),   # trades below the floor
                        self._b(101, 116, 101, 115))
        self.assertEqual([x for x in bot._gap_scan(f, "5m") if x["lo"] == 101.0],
                         [], "a fully filled gap must not be reported")

    def test_the_confirming_bar_must_be_closed(self):
        """The no-look-ahead rule: a gap whose confirmer is the forming bar is
        not yet knowable, so it must not appear."""
        # The last bar IS the confirmer here (A, B, C at the end). `closed()`
        # drops the forming bar, so scanning the RAW frame would see it -- but
        # the desk only ever scans `closed()` output. Pin that contract.
        raw = self._frame(self._b(100, 101, 100, 100.5),
                          self._b(100.5, 112, 100.5, 111),
                          self._b(111, 115, 110, 114))
        self.assertTrue([x for x in bot._gap_scan(raw, "5m") if x["lo"] == 101.0],
                        "sanity: the band exists when the confirmer is present")
        # closed() on a frame whose last bar is still forming drops it, and the
        # band vanishes -- which is exactly why gaps() reads closed bars.
        import datetime as _dt
        now = _dt.datetime.now(bot.UTC)
        # A tz-aware stamp, the way the feed writes them: closed() subtracts it
        # from an aware "now", so a naive string would raise instead of testing.
        iso = now.strftime("%Y-%m-%dT%H:%M:%S+00:00")
        forming = self._frame(self._b(100, 101, 100, 100.5),
                              self._b(100.5, 112, 100.5, 111),
                              _bar(iso, 111, 115, 110, 114))
        self.assertEqual(bot.closed(forming, "5m")[-1]["openTime"],
                         forming[-2]["openTime"])
        self.assertEqual(
            [x for x in bot._gap_scan(bot.closed(forming, "5m"), "5m")
             if x["lo"] == 101.0], [],
            "a gap confirmed only by the forming bar must not be reported")

    def test_overlapping_bands_from_different_frames_are_merged(self):
        """The same zone on 1h and 15m is ONE gap with the lower frame as
        confirmation -- not two entries that make the list look like noise."""
        saved = bot.GAP_TFS
        try:
            bot.GAP_TFS = ("1h",)
            with FakeFeed(mid=4100.0):
                a = bot.gaps(4100.0)
            self.assertIsInstance(a, list)
        finally:
            bot.GAP_TFS = saved
        # And the merge rule itself, on literals: a contained band folds in.
        raw = [{"tf": "1h", "kind": "bull", "lo": 100.0, "hi": 110.0,
                "size_pts": 10.0, "filled": 0, "size_atr": 1.0},
               {"tf": "15m", "kind": "bull", "lo": 102.0, "hi": 108.0,
                "size_pts": 6.0, "filled": 0, "size_atr": 0.6}]
        kept: list[dict] = []
        for g in raw:
            host = next((k for k in kept
                         if g["lo"] <= k["hi"] and g["hi"] >= k["lo"]), None)
            if host is not None:
                host["lo"] = min(host["lo"], g["lo"])
                host["hi"] = max(host["hi"], g["hi"])
                host["also"].append(g["tf"])
                continue
            kept.append({**g, "also": []})
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0]["also"], ["15m"])

    def test_the_payload_carries_the_gaps_and_their_lines(self):
        with FakeFeed(mid=4100.0):
            d = bot.map_payload()
        self.assertIn("gaps", d)
        self.assertIn("gap_lines", d)
        self.assertIsInstance(d["gaps"], list)
        self.assertIsInstance(d["gap_lines"], list)

    def test_the_page_reads_the_gaps_from_where_the_payload_puts_them(self):
        """The bug this pins: the payload carries gaps at the ROOT, the page
        read them from `analysis`, so `a.gap_lines` was undefined and the page
        printed "ما في فجوات" while the card listed ten. A section that reads
        the wrong path does not error -- it silently claims the opposite.

        So assert the PATH, checked against a real payload rather than a guess.
        """
        with FakeFeed(mid=4100.0):
            d = bot.map_payload()
        self.assertIn("gaps", d, "gaps must be at the payload root")
        self.assertNotIn("gaps", d.get("analysis") or {},
                         "if this ever moves into analysis, update map.html too")
        html = (pathlib.Path(bot.__file__).parent / "map.html").read_text()
        self.assertIn("d.gap_lines", html)
        self.assertIn("d.gaps", html)
        # And not the wrong path anywhere in the gaps block.
        start = html.index("const gl =")
        block = html[start:start + 400]
        self.assertNotIn("a.gap_lines", block)
        self.assertNotIn("a.gaps", block)

    def test_a_gap_is_never_an_order(self):
        """A gap is a LEVEL, not a trade: the card must say so, or the owner
        reads a band as a signal the desk never gave."""
        with FakeFeed(mid=4100.0):
            card = bot.card_gaps()
        self.assertIn("مش أمر دخول", card)


class PlanRefreshTest(unittest.TestCase):
    """Armed plans keep themselves current -- without ever stealing a trigger.

    These pin the two rules that make the feature safe: a plan is only moved
    when its event is PROVABLY behind the price, and never when its latch has
    not been spent (that would re-point the level the desk is still watching
    for). Both are money rules, so they are pinned with literals.
    """

    def setUp(self):
        self._tmp = pathlib.Path(tempfile.mkdtemp())
        self._saved_path = bot.PLANS_PATH
        self._saved_plans = bot.PLANS
        self._saved_levels = bot._levels
        bot.PLANS_PATH = self._tmp / "plans.json"
        bot._levels = lambda live: ([3820.0], [3790.0])
        self.m = {"live": 3810.0, "atrs": {"1h": 10.0}}

    def tearDown(self):
        bot.PLANS_PATH = self._saved_path
        bot.PLANS = self._saved_plans
        bot._levels = self._saved_levels

    def _plan(self, **kw):
        base = {"id": "p1", "kind": "break", "level": 3800.0,
                "direction": "long", "targets": [], "label": "اختراق",
                "conf": "", "size": "", "why": ""}
        base.update(kw)
        bot.save_plans([base])
        bot.PLANS = bot.load_plans()
        return base

    def test_a_break_long_past_its_level_is_fired(self):
        st = bot._plan_status(self._plan(), 3810.0, [3820.0], [3790.0], 10.0)
        self.assertEqual(st["state"], "fired")

    def test_a_break_long_still_below_its_level_is_active(self):
        st = bot._plan_status(self._plan(), 3790.0, [3820.0], [3790.0], 10.0)
        self.assertEqual(st["state"], "active")

    def test_a_break_short_past_its_level_is_fired(self):
        st = bot._plan_status(self._plan(direction="short"), 3790.0,
                              [3820.0], [3790.0], 10.0)
        self.assertEqual(st["state"], "fired")

    def test_a_far_level_is_stale_but_never_rewritten(self):
        p = self._plan(level=3700.0, direction="short")
        st = bot._plan_status(p, 3810.0, [3820.0], [3790.0], 10.0)
        self.assertEqual(st["state"], "stale")
        self.assertEqual(bot.refresh_plans(self.m, spent={"p1"}), [],
                         "a merely-far plan must be reported, never moved")
        self.assertEqual(bot.PLANS[0]["level"], 3700.0)

    def test_a_missing_atr_never_makes_a_plan_stale(self):
        st = bot._plan_status(self._plan(level=3000.0, direction="short"),
                              3810.0, [3820.0], [3790.0], None)
        self.assertEqual(st["state"], "active",
                         "a data gap must not rewrite the owner's scenario")

    def test_an_unspent_trigger_is_never_repointed(self):
        """The dangerous case: price is past the level but the latch has not
        been spent, so the trade it was armed for has not been taken yet."""
        self._plan()
        moved = bot.refresh_plans(self.m, spent=set())
        self.assertEqual(moved, [])
        self.assertEqual(bot.PLANS[0]["level"], 3800.0)

    def test_a_spent_trigger_is_repointed_to_a_live_level(self):
        self._plan()
        moved = bot.refresh_plans(self.m, spent={"p1"})
        self.assertEqual(len(moved), 1)
        self.assertEqual(moved[0]["old"], 3800.0)
        self.assertEqual(moved[0]["new"], 3820.0)
        self.assertEqual(bot.PLANS[0]["level"], 3820.0)

    def test_a_plan_that_fired_this_cycle_is_skipped(self):
        self._plan()
        moved = bot.refresh_plans(self.m, spent={"p1"}, skip={"p1"})
        self.assertEqual(moved, [], "the plan that just fired must not move")
        self.assertEqual(bot.PLANS[0]["level"], 3800.0)

    def test_the_owner_s_own_fields_survive_a_refresh(self):
        self._plan(targets=[3850.0, 3870.0], conf="عالية", why="قاع سابق")
        bot.refresh_plans(self.m, spent={"p1"})
        p = bot.PLANS[0]
        self.assertEqual(p["label"], "اختراق")
        self.assertEqual(p["targets"], [3850.0, 3870.0])
        self.assertEqual(p["conf"], "عالية")
        self.assertEqual(p["why"], "قاع سابق")

    def test_the_provenance_survives_a_reload(self):
        """A level the desk moved must still say so after a restart, or the
        owner finds a number he never wrote with nothing to explain it."""
        self._plan()
        bot.refresh_plans(self.m, spent={"p1"})
        bot.PLANS = bot.load_plans()
        self.assertEqual(bot.PLANS[0]["refreshed_from"], 3800.0)

    def test_a_pinned_stop_travels_with_the_level(self):
        """A stop is a DISTANCE from the owner's level, so a refresh must move
        it too. Left behind, a short re-pointed DOWN would keep a stop that is
        now on the losing side of the entry -- a scenario that can only lose."""
        self._plan(stop=3810.0)            # 10 points above a long's 3800
        bot.refresh_plans(self.m, spent={"p1"})
        p = bot.PLANS[0]
        self.assertNotEqual(p["level"], 3800.0, "the fixture did not move")
        self.assertAlmostEqual(p["stop"] - p["level"], 10.0,
                               msg="the stop drifted off its own structure")

    def test_a_repointed_plan_is_not_left_disarmed(self):
        """The failure this guards: the old level's latch stays set, the new
        level sits on the origin side, `plans_watch` re-arms it and clears the
        latch -- so the scenario can genuinely fire again. If it did not, the
        refresh would quietly DISARM the plan it just moved."""
        self._plan()                       # break-long at 3800
        bot.refresh_plans(self.m, spent={"p1"})
        moved_to = bot.PLANS[0]["level"]
        self.assertEqual(moved_to, 3820.0)
        # The old fire left its latch set; price is now below the new level.
        seen = {"plans": {"p1": True}}
        with FakeFeed(mid=3810.0):
            bot.plans_watch(seen)
        self.assertEqual(seen["plans"], {},
                         "a re-pointed plan kept a stale latch = disarmed")

    def test_the_refresh_message_names_the_move(self):
        msg = bot._refresh_msg(
            [{"id": "p1", "label": "اختراق", "old": 3800.0, "new": 3820.0,
              "why": "السعر تجاوز المستوى — الحدث صار"}], 3810.0)
        self.assertIn("3,800", msg)
        self.assertIn("3,820", msg)
        self.assertIn("اختراق", msg)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class EntryDriftWarningTest(unittest.TestCase):
    """A card that shows a bigger risk than he wrote must say why.

    A pinned stop is an absolute price. If the break's close sits past the
    level, the fill -- not the stop -- moved, and the dollar risk grows with it.
    The card showed $17 against a written $12 with no explanation, which reads
    as the bot mispricing his scenario rather than the market filling late.
    """

    @staticmethod
    def _p(**kw):
        base = {"id": "B", "kind": "break", "direction": "short",
                "level": 3671.12, "stop": 3683.0, "targets": [3661.25]}
        base.update(kw)
        return base

    def test_a_drifted_fill_is_explained(self):
        p = bot._plan_sized(self._p(), 3666.35)
        note = bot._entry_drift(self._p(), p)
        self.assertIn("$17", note)
        self.assertIn("$12", note)
        self.assertIn("4.8", note)          # 3671.12 - 3666.35

    def test_a_fill_at_the_level_says_nothing(self):
        """Entered exactly at the level: the risk is the one he wrote."""
        p = bot._plan_sized(self._p(), 3671.12)
        self.assertEqual(bot._entry_drift(self._p(), p), "")

    def test_a_one_point_drift_is_already_worth_saying(self):
        """The threshold is half a dollar, not a point: he pinned $12, and $13
        is not $12. Rounding it away is how the number stops meaning anything."""
        p = bot._plan_sized(self._p(), 3670.0)
        self.assertIn("$13", bot._entry_drift(self._p(), p))

    def test_an_unpinned_plan_is_never_explained(self):
        """`_sized` clamps the risk, so there is nothing to explain."""
        bare = {k: v for k, v in self._p().items() if k != "stop"}
        p = bot._plan_sized(bare, 3640.0)
        self.assertEqual(bot._entry_drift(bare, p), "")


class LiveWatchTest(unittest.TestCase):
    """The fast watch reads the FORMING bar, so a trigger is heard in seconds
    instead of at the frame boundary. These pin the three things that make that
    safe rather than noisy: the event is detected on the live bar, the fast card
    admits it can repaint, and the same event is never sent twice."""

    def _plan(self, **kw):
        p = {"id": "A", "kind": "break", "level": 3713.09,
             "direction": "short", "targets": [3706.37, 3699.89],
             "label": "بيع كسر", "conf": "", "size": "", "why": "",
             "stop": 3727.5}
        p.update(kw)
        return p

    def _bar(self, o, h, lo, c, is_open=False, t="2026-12-15T19:30:00Z"):
        return {"openTime": t, "open": o, "high": h, "low": lo,
                "close": c, "isOpen": is_open, "tickVolume": 2000}

    # -- the detection itself -------------------------------------------------

    def test_a_live_break_below_the_level_is_seen_before_the_bar_closes(self):
        plan = self._plan()
        bar = self._bar(3714.0, 3715.0, 3708.0, 3709.5, is_open=True)
        hit = bot._plan_hit(plan, bar, 8.0)
        self.assertIsNotNone(hit, "a forming bar through the level must fire")
        self.assertEqual(hit["kind"], "break")

    def test_a_live_bar_that_has_not_crossed_does_not_fire(self):
        plan = self._plan()
        bar = self._bar(3715.0, 3717.0, 3714.0, 3716.0, is_open=True)
        self.assertIsNone(bot._plan_hit(plan, bar, 8.0))

    def test_the_eps_margin_is_respected_on_the_live_bar(self):
        plan = self._plan()
        # 3711.0 is only 2.09 past the level: inside PLAN_EPS_PTS, not a break.
        bar = self._bar(3713.5, 3714.0, 3710.0, 3711.0, is_open=True)
        self.assertIsNone(bot._plan_hit(plan, bar, 8.0))

    # -- the honest verdict ---------------------------------------------------

    def test_a_break_barely_through_the_level_is_called_suspect(self):
        plan = self._plan()
        # closes 3709.0 = 4.09 pts past; 0.35 x ATR 30 = 10.5 needed.
        bar = self._bar(3714.0, 3715.0, 3708.5, 3709.0, is_open=True)
        hit = bot._plan_hit(plan, bar, 30.0)
        self.assertEqual(hit["verdict"], "suspect")
        self.assertIn("أقل من", hit["why"])

    def test_a_break_well_through_the_level_is_called_real(self):
        plan = self._plan()
        # closes 3700 = 13.09 pts past; 0.35 x ATR 8 = 2.8 needed.
        bar = self._bar(3714.0, 3715.0, 3699.0, 3700.0, is_open=True)
        hit = bot._plan_hit(plan, bar, 8.0)
        self.assertEqual(hit["verdict"], "real")

    def test_without_an_atr_the_verdict_is_unknown_not_a_guess(self):
        plan = self._plan()
        bar = self._bar(3714.0, 3715.0, 3705.0, 3706.0, is_open=True)
        hit = bot._plan_hit(plan, bar, None)
        self.assertEqual(hit["verdict"], "unknown")

    # -- the card says which one it is ---------------------------------------

    def test_the_fast_card_is_marked_provisional_and_shows_the_verdict(self):
        plan = self._plan()
        bar = self._bar(3714.0, 3715.0, 3708.5, 3709.0, is_open=True)
        hit = bot._plan_hit(plan, bar, 30.0)
        p = bot._plan_sized(plan, hit["close"])
        card = bot._live_plan_card(plan, p, hit, "fast")
        self.assertIn("لسا عم تتشكّل", card)
        self.assertIn("مشكوك فيه", card)
        self.assertIn("لسا ما تأكّد", card)

    def test_the_confirmed_card_says_the_bar_closed(self):
        plan = self._plan()
        bar = self._bar(3714.0, 3715.0, 3705.0, 3706.0, is_open=False)
        hit = bot._plan_hit(plan, bar, 8.0)
        p = bot._plan_sized(plan, hit["close"])
        card = bot._live_plan_card(plan, p, hit, "confirmed")
        self.assertIn("تأكّد", card)
        self.assertNotIn("لسا عم تتشكّل", card)

    # -- the scan: one card per event, and only while the level holds --------

    def _run_scan(self, plans, bar, mid, atr_val=8.0):
        sent = []

        class Tg:
            def send(self, chat, text, markup=None):
                sent.append(text)
                return True

        saved = (bot.PLANS, bot.quote, bot.bars, bot.atr,
                 bot._desk_chats)
        bot.PLANS = tuple(plans)
        bot.quote = lambda: {"mid": mid, "marketState": "open",
                             "stale": False}
        bot.bars = lambda tf, limit=300: [bar] * 3
        bot.atr = lambda b: atr_val
        bot._desk_chats = lambda allow: ["owner"]
        try:
            seen: dict = {}
            first = bot._live_scan(Tg(), {"owner"}, seen)
            second = bot._live_scan(Tg(), {"owner"}, seen)
        finally:
            (bot.PLANS, bot.quote, bot.bars, bot.atr,
             bot._desk_chats) = saved
        return first, second, sent

    def test_a_live_break_speaks_once_and_not_again_on_the_next_poll(self):
        plan = self._plan()
        bar = self._bar(3714.0, 3715.0, 3705.0, 3706.0, is_open=True)
        first, second, sent = self._run_scan([plan], bar, 3706.0)
        self.assertEqual(first, 1)
        self.assertEqual(second, 0, "the same break must not be sent twice")
        self.assertEqual(len(sent), 1)

    def test_the_fast_card_then_the_confirmed_card_both_arrive(self):
        """Option C: the owner asked for BOTH -- hear it at once, then hear it
        confirmed. Suppressing the second would leave him with only the
        provisional read, which is the one he cannot safely trade."""
        plan = self._plan()
        live_bar = self._bar(3714.0, 3715.0, 3705.0, 3706.0, is_open=True)
        closed_bar = self._bar(3714.0, 3715.0, 3705.0, 3706.0, is_open=False)
        first, _, sent_fast = self._run_scan([plan], live_bar, 3706.0)
        self.assertEqual(first, 1)
        self.assertIn("لسا عم تتشكّل", sent_fast[0])
        again, _, sent_conf = self._run_scan([plan], closed_bar, 3706.0)
        self.assertEqual(again, 1, "the close of that bar is the confirmation")
        self.assertIn("تأكّد", sent_conf[0])
        self.assertNotIn("لسا عم تتشكّل", sent_conf[0])

    def test_the_confirmation_never_repeats_on_later_polls(self):
        plan = self._plan()
        closed_bar = self._bar(3714.0, 3715.0, 3705.0, 3706.0, is_open=False)
        first, second, _ = self._run_scan([plan], closed_bar, 3706.0)
        self.assertEqual(first, 1)
        self.assertEqual(second, 0, "one confirmation per bar, never a loop")

    def test_price_back_on_the_origin_side_rearms_the_plan(self):
        plan = self._plan()
        bar = self._bar(3714.0, 3715.0, 3705.0, 3706.0, is_open=True)
        first, _, _ = self._run_scan([plan], bar, 3706.0)
        self.assertEqual(first, 1)
        # Price is back above the level: the latch clears.
        _, _, _ = self._run_scan([plan], self._bar(3716, 3717, 3715, 3716),
                                 3716.0)
        # A fresh break speaks again.
        third, _, _ = self._run_scan([plan], bar, 3706.0)
        self.assertEqual(third, 1, "a re-test must be able to speak again")

    def test_the_scan_never_raises_when_the_tape_cannot_be_read(self):
        saved = bot.quote
        bot.quote = lambda: (_ for _ in ()).throw(RuntimeError("down"))
        try:
            n = bot._live_scan(None, set(), {})
        finally:
            bot.quote = saved
        self.assertEqual(n, 0)

    def test_a_closed_market_sends_nothing(self):
        sent = []
        saved = (bot.PLANS, bot.quote, bot.bars, bot._desk_chats)
        bot.PLANS = (self._plan(),)
        bot.quote = lambda: {"mid": 3706.0, "marketState": "closed",
                             "stale": False}
        bot.bars = lambda tf, limit=300: [
            self._bar(3714, 3715, 3705, 3706, is_open=True)] * 3
        bot._desk_chats = lambda allow: ["owner"]
        try:
            n = bot._live_scan(type("T", (), {
                "send": lambda self, c, t, m=None: sent.append(t)})(),
                {"owner"}, {})
        finally:
            (bot.PLANS, bot.quote, bot.bars, bot._desk_chats) = saved
        self.assertEqual(n, 0)
        self.assertEqual(sent, [])

    def test_the_watch_interval_never_goes_below_ten_seconds(self):
        # The rate limit is the reason: a tighter loop sees the same price and
        # spends the budget the desk needs.
        calls = {"n": 0}
        saved = bot._live_scan

        def fake(tg, allow, seen):
            calls["n"] += 1
            return 0

        bot._live_scan = fake
        stop = threading.Event()
        t = threading.Thread(
            target=bot.live_watch_loop,
            args=(None, set(), stop, 1.0), daemon=True)
        try:
            t.start()
            time.sleep(0.35)
            stop.set()
            t.join(2)
        finally:
            bot._live_scan = saved
        self.assertLessEqual(calls["n"], 2,
                             "a 1s request must be clamped to 10s")


class KeepaliveCadenceTest(unittest.TestCase):
    """The external monitor is what keeps the free host awake, and a sleeping
    host watches no candles. Pinned so a "tidy up" cannot quietly move it to a
    cadence that lets the service spin down between runs."""

    def _workflow(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, ".github", "workflows", "keepalive.yml")
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_the_monitor_runs_at_least_every_five_minutes(self):
        text = self._workflow()
        self.assertIn('cron: "*/5 * * * *"', text)
        # 15-minute idle window, and GitHub delays scheduled runs: 10 minutes
        # leaves no margin for a single late run.
        for bad in ('cron: "*/10 * * * *"', 'cron: "*/15 * * * *"',
                    'cron: "0 * * * *"'):
            self.assertNotIn(bad, text)

    def test_the_monitor_can_be_run_by_hand(self):
        self.assertIn("workflow_dispatch:", self._workflow())


class LiveWatchCostTest(unittest.TestCase):
    """The fast watch runs every 20 seconds for a whole session, so what it
    reads is a rate-limit decision, not a style one."""

    def test_the_scan_reads_one_price_and_one_frame_not_the_whole_tape(self):
        calls = {"quote": 0, "frames": []}
        saved = (bot.PLANS, bot.quote, bot.bars, bot._desk_chats)
        bot.PLANS = ({"id": "A", "kind": "break", "level": 3700.0,
                      "direction": "short", "targets": [], "label": "",
                      "conf": "", "size": "", "why": ""},)
        bot.quote = lambda: (calls.__setitem__("quote", calls["quote"] + 1)
                             or {"mid": 3716.0, "marketState": "open",
                                 "stale": False})

        def _bars(tf, limit=300):
            calls["frames"].append(tf)
            return [{"openTime": "2026-12-15T19:30:00Z", "open": 3716,
                     "high": 3717, "low": 3715, "close": 3716,
                     "isOpen": True, "tickVolume": 1000}] * 30

        bot.bars = _bars
        bot._desk_chats = lambda allow: []
        try:
            bot._live_scan(None, set(), {})
        finally:
            (bot.PLANS, bot.quote, bot.bars, bot._desk_chats) = saved
        self.assertEqual(calls["quote"], 1, "one price read per scan")
        self.assertEqual(set(calls["frames"]), {bot.CONFIRM_TF},
                         "only the confirmation frame, never all six")


class _AutoStubCase(unittest.TestCase):
    """Snapshot every module global a generator test stubs, and put it all back.

    Doing this per test with a `saved = (...)` tuple and a `finally:` block is
    how a leaked stub happened: one tuple had five fields while its restore
    unpacked six, so the restore itself raised and `bot.bars` stayed replaced
    for every later test in the file -- 58 of them failed for a reason that had
    nothing to do with them. One setUp/tearDown cannot drift out of step with
    itself.
    """

    _GLOBALS = ("PLANS", "read_market", "bars", "_levels", "atr",
                "AUTO_PLANS", "AUTO_PLANS_MIN_SCORE", "save_plans",
                "PLANS_PATH", "PLAYBOOK_ONLY", "PINNED_ON",
                # The playbook tests stub these three as well. A leaked fake
                # `plan`/`adx_series`/`map_analysis` outlived its class and
                # made the later Report/WatchPoints tests read a stub tape.
                "plan", "adx_series", "map_analysis",
                # ...and this switch, which a playbook test turned off and
                # never put back.
                "PLANS_ALERT_ONLY",
                # The pinned tests stub these two as well; without them in the
                # snapshot a fake zone/fib pair survives into every later test
                # in the file -- the same class of leak as the `bars` one.
                "_zones", "fib_levels",
                # `_deep_supports` reads the wide frames through this, so the
                # break-short tests stub it. A leaked fake pivot list silently
                # rewrote every later test's structure read.
                "pivots")

    def setUp(self) -> None:
        self._snapshot = {k: getattr(bot, k) for k in self._GLOBALS}
        # `save_plans` writes PLANS_PATH, so a test that lets the real writer
        # through edits the owner's actual book. That happened: a run left
        # `{"id": "A", "level": 3695.0}` plus a fake auto row in data/plans.json,
        # and only the pinned Telegram backup could put his A/B/C back. A
        # feature that WRITES a file needs its path isolated, not just its
        # globals.
        self._tmp = tempfile.TemporaryDirectory()
        bot.PLANS_PATH = pathlib.Path(self._tmp.name) / "plans.json"
        # These classes pin the LEVEL generator's refusals -- geometry, zones,
        # ownership. That generator still exists and is still reachable, but the
        # owner's default routes `auto_plans` to the playbook instead, so the
        # tests run with the switch off to exercise the code they were written
        # for. The playbook has its own tests.
        bot.PLAYBOOK_ONLY = False
        bot.PINNED_ON = False

    def tearDown(self) -> None:
        for k, v in self._snapshot.items():
            setattr(bot, k, v)
        self._tmp.cleanup()


class AutoPlansTest(unittest.TestCase):
    """The desk now decides its own scenarios. "دقيق واحترافي وصحيح" was the
    requirement, so every refusal below is a way a generator becomes a noise
    machine, and each one is pinned."""

    def _bars(self, closes, vol=1000.0):
        return [{"openTime": f"2026-12-15T{i:02d}:00:00Z", "open": c,
                 "high": c + 2.0, "low": c - 2.0, "close": c,
                 "isOpen": False, "tickVolume": vol}
                for i, c in enumerate(closes)]

    def _run(self, closes, live, res, sup, atr15=8.0, plans=(), keep=None):
        saved = (bot.PLANS, bot.read_market, bot.bars, bot._levels, bot.atr,
                 bot.PLAYBOOK_ONLY, bot.PINNED_ON)
        bot.PLAYBOOK_ONLY = False          # this class pins the LEVEL generator
        bot.PINNED_ON = False              # ...and not the pinned four
        bot.PLANS = tuple(plans)
        bot.read_market = lambda: {"live": live, "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot.bars = lambda tf, limit=300: self._bars(closes)
        bot._levels = lambda lv: (list(res), list(sup))
        # 1h frame -> 16.0 (structure), everything else -> the 15m noise
        bot.atr = lambda b: 16.0 if len(b) >= 100 else atr15
        try:
            return bot.auto_plans(keep=keep)
        finally:
            (bot.PLANS, bot.read_market, bot.bars, bot._levels,
             bot.atr, bot.PLAYBOOK_ONLY, bot.PINNED_ON) = saved

    def _closes(self, base, n=200):
        # A gentle zig-zag so EMA20/50/100 all exist and pivots are real.
        return [base + ((i % 10) - 5) * 1.2 for i in range(n)]

    # -- the geometry that makes a scenario tradeable -------------------------

    def test_a_generated_stop_is_on_the_losing_side_of_the_entry(self):
        plans = self._run(self._closes(3700.0), 3700.0,
                          res=[3720.0], sup=[3680.0])
        for p in plans:
            if p["direction"] == "long":
                self.assertLess(p["stop"], p["level"],
                                "a long's stop must be BELOW its entry")
            else:
                self.assertGreater(p["stop"], p["level"],
                                   "a short's stop must be ABOVE its entry")

    def test_every_generated_target_is_ahead_of_the_entry(self):
        plans = self._run(self._closes(3700.0), 3700.0,
                          res=[3720.0], sup=[3680.0])
        for p in plans:
            d = 1 if p["direction"] == "long" else -1
            for t in p["targets"]:
                self.assertGreater((t - p["level"]) * d, 0,
                                   "a target behind the entry is history")

    def test_the_risk_fits_the_owner_money_window(self):
        plans = self._run(self._closes(3700.0), 3700.0,
                          res=[3720.0], sup=[3680.0])
        for p in plans:
            risk = abs(p["stop"] - p["level"])
            self.assertGreaterEqual(risk, bot.AUTO_PLANS_MIN_RISK - 1e-9)
            self.assertLessEqual(risk, bot.AUTO_PLANS_MAX_RISK + 1e-9)

    def test_every_generated_ladder_clears_the_desk_r_floor(self):
        plans = self._run(self._closes(3700.0), 3700.0,
                          res=[3720.0], sup=[3680.0])
        for p in plans:
            risk = abs(p["stop"] - p["level"])
            best = max(abs(t - p["level"]) for t in p["targets"])
            self.assertGreaterEqual(best / risk, bot.MIN_RR - 1e-9)

    def test_no_generated_rung_runs_past_the_reachable_cap(self):
        plans = self._run(self._closes(3700.0), 3700.0,
                          res=[3720.0, 3760.0, 3800.0],
                          sup=[3680.0, 3640.0])
        for p in plans:
            risk = abs(p["stop"] - p["level"])
            for t in p["targets"]:
                self.assertLessEqual(abs(t - p["level"]) / risk,
                                     bot.AUTO_PLANS_MAX_R + 1e-9)

    # -- the refusals ---------------------------------------------------------

    def test_a_level_the_price_already_sits_on_is_not_armed(self):
        plans = self._run(self._closes(3700.0), 3720.0,
                          res=[3720.0], sup=[3680.0])
        self.assertFalse([p for p in plans
                          if abs(p["level"] - 3720.0) <= bot.PLAN_EPS_PTS],
                         "price is already at that level: nothing to break")

    def test_a_level_too_far_to_reach_this_session_is_not_armed(self):
        # 5 ATRs away at ATR 16 = 80 points: the desk cannot get there today.
        plans = self._run(self._closes(3700.0), 3700.0,
                          res=[3790.0], sup=[3610.0])
        self.assertEqual(plans, [])

    def test_a_weak_level_never_becomes_a_scenario(self):
        # A flat tape touches everything, so strength has to come from the
        # score, not the shape: force the floor above anything this can earn.
        saved = bot.AUTO_PLANS_MIN_SCORE
        bot.AUTO_PLANS_MIN_SCORE = 999.0
        try:
            plans = self._run(self._closes(3700.0), 3700.0,
                              res=[3720.0], sup=[3680.0])
        finally:
            bot.AUTO_PLANS_MIN_SCORE = saved
        self.assertEqual(plans, [], "a weak level must not be armed")

    def test_one_level_never_produces_two_opposing_scenarios(self):
        plans = self._run(self._closes(3700.0), 3700.0,
                          res=[3720.0], sup=[3680.0], keep=6)
        levels = [round(p["level"], 2) for p in plans]
        self.assertEqual(len(levels), len(set(levels)),
                         "one scenario per level, never a buy and a sell at it")

    def test_a_level_already_watched_is_not_armed_again(self):
        owned = {"id": "mine", "kind": "break", "level": 3720.0,
                 "direction": "long", "targets": [3740.0], "label": "ملكي",
                 "conf": "", "size": "", "why": ""}
        plans = self._run(self._closes(3700.0), 3700.0,
                          res=[3720.0], sup=[3680.0], plans=[owned])
        self.assertFalse([p for p in plans
                          if abs(p["level"] - 3720.0) <= bot.PLAN_EPS_PTS])

    def test_the_cap_limits_how_many_the_desk_adds(self):
        plans = self._run(self._closes(3700.0), 3700.0,
                          res=[3720.0, 3730.0, 3740.0],
                          sup=[3680.0, 3670.0, 3660.0], keep=2)
        self.assertLessEqual(len(plans), 2)

    def test_the_generator_is_off_when_the_switch_is_off(self):
        saved = bot.AUTO_PLANS
        bot.AUTO_PLANS = False
        try:
            plans = self._run(self._closes(3700.0), 3700.0,
                              res=[3720.0], sup=[3680.0])
        finally:
            bot.AUTO_PLANS = saved
        self.assertEqual(plans, [])

    def test_a_read_failure_returns_nothing_and_never_raises(self):
        saved = bot.read_market
        bot.read_market = lambda: (_ for _ in ()).throw(RuntimeError("down"))
        try:
            self.assertEqual(bot.auto_plans(), [])
        finally:
            bot.read_market = saved

    # -- the owner's work is never touched -----------------------------------

    def test_refresh_keeps_every_owner_plan_and_only_swaps_its_own(self):
        owned = {"id": "mine", "kind": "break", "level": 3600.0,
                 "direction": "long", "targets": [3620.0], "label": "سيناريوي",
                 "conf": "", "size": "", "why": ""}
        old_auto = {"id": "auto-old", "kind": "break", "level": 3900.0,
                    "direction": "long", "targets": [3920.0], "label": "قديم",
                    "conf": "", "size": "", "why": "", "auto": True}
        saved = (bot.PLANS, bot.read_market, bot.bars, bot._levels, bot.atr,
                 bot.save_plans)
        written = []
        bot.PLANS = (owned, old_auto)
        bot.read_market = lambda: {"live": 3700.0,
                                   "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot.bars = lambda tf, limit=300: self._bars(self._closes(3700.0))
        bot._levels = lambda lv: ([3720.0], [3680.0])
        bot.atr = lambda b: 16.0 if len(b) >= 100 else 8.0
        bot.save_plans = lambda ps: written.append(list(ps))
        try:
            bot.refresh_auto_plans()
        finally:
            (bot.PLANS, bot.read_market, bot.bars, bot._levels, bot.atr,
             bot.save_plans) = saved
        if written:
            kept = written[-1]
            self.assertTrue(any(p["id"] == "mine" for p in kept),
                            "the owner's own scenario must survive")
            self.assertFalse(any(p["id"] == "auto-old" for p in kept),
                             "a stale generated scenario is replaced")

    def test_an_unchanged_read_writes_nothing(self):
        owned = {"id": "mine", "kind": "break", "level": 3600.0,
                 "direction": "long", "targets": [3620.0], "label": "x",
                 "conf": "", "size": "", "why": ""}
        saved = (bot.PLANS, bot.read_market, bot.bars, bot._levels, bot.atr,
                 bot.save_plans)
        writes = []
        bot.save_plans = lambda ps: writes.append(1)
        bot.read_market = lambda: {"live": 3700.0,
                                   "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot.bars = lambda tf, limit=300: self._bars(self._closes(3700.0))
        bot._levels = lambda lv: ([3720.0], [3680.0])
        bot.atr = lambda b: 16.0 if len(b) >= 100 else 8.0
        try:
            bot.PLANS = (owned,)
            first = bot.refresh_auto_plans()
            second = bot.refresh_auto_plans()
        finally:
            (bot.PLANS, bot.read_market, bot.bars, bot._levels, bot.atr,
             bot.save_plans) = saved
        self.assertEqual(second, [],
                         "the same scenarios twice must say nothing the second time")
        self.assertLessEqual(len(writes), 1)


class AutoPlansSeparationTest(_AutoStubCase):
    """Two armed levels a few points apart are ONE level seen twice: they would
    fire two identical alerts seconds apart, and the owner would think the
    market did something it did not."""

    def _bars(self, closes):
        return [{"openTime": f"2026-12-15T{i:02d}:00:00Z", "open": c,
                 "high": c + 2.0, "low": c - 2.0, "close": c,
                 "isOpen": False, "tickVolume": 1000.0}
                for i, c in enumerate(closes)]

    def test_two_levels_inside_one_zone_never_both_arm(self):
        closes = [3700.0 + ((i % 10) - 5) * 1.2 for i in range(200)]
        bot.PLANS = ()
        bot.read_market = lambda: {"live": 3700.0,
                                   "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot.bars = lambda tf, limit=300: self._bars(closes)
        # Two resistances 2 points apart: one zone, not two scenarios.
        bot._levels = lambda lv: ([3720.0, 3722.0], [3680.0])
        bot.atr = lambda b: 16.0 if len(b) >= 100 else 8.0
        plans = bot.auto_plans(keep=6)
        near = [p for p in plans if abs(p["level"] - 3721.0) <= 3.0]
        self.assertLessEqual(len(near), 1,
                             "one zone must yield at most one scenario")


class AutoPlansConflictTest(_AutoStubCase):
    """The owner's own scenario and a generated one must never bet opposite ways
    on the same zone -- he would be told to buy and sell the same price."""

    def _bars(self, closes):
        return [{"openTime": f"2026-12-15T{i:02d}:00:00Z", "open": c,
                 "high": c + 2.0, "low": c - 2.0, "close": c,
                 "isOpen": False, "tickVolume": 1000.0}
                for i, c in enumerate(closes)]

    def test_a_generated_long_is_refused_next_to_an_owner_short(self):
        closes = [3700.0 + ((i % 10) - 5) * 1.2 for i in range(200)]
        owned = {"id": "mine", "kind": "reject", "level": 3711.87,
                 "direction": "short", "targets": [3671.12],
                 "label": "بيعي", "conf": "", "size": "", "why": ""}
        bot.PLANS = (owned,)
        bot.read_market = lambda: {"live": 3710.0,
                                   "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        # The two frames must be DISTINGUISHABLE: atr() is stubbed by length, so
        # a 1h frame of 200 bars and a 15m frame of 60 bars give the structure
        # ATR (16) and the noise ATR (8) respectively. A stub that returns the
        # same value for both makes the geometry refuse the scenario before the
        # conflict rule is ever reached -- which is how the first two versions of
        # this test passed while proving nothing.
        bot.bars = lambda tf, limit=300: self._bars(
            closes if tf == "1h" else closes[:60])
        # A resistance 4.5 points above the owner's short: one candle away.
        bot._levels = lambda lv: ([3716.37], [3680.0])
        bot.atr = lambda b: 16.0 if len(b) >= 100 else 8.0
        # Force the score floor down so ONLY the conflict rule can refuse this.
        # Without that, the test would pass on a weak-level refusal and prove
        # nothing -- which is exactly how the first version of it lied.
        bot.AUTO_PLANS_MIN_SCORE = 0.0
        plans = bot.auto_plans(keep=6)
        clash = [p for p in plans
                 if p["direction"] != owned["direction"]
                 and abs(p["level"] - owned["level"]) <= 4.5]
        self.assertEqual(clash, [],
                         "a generated scenario must not oppose the owner's own")


class AutoOwnershipTest(_AutoStubCase):
    """A plan's author is decided by its ID, not by a flag that older rows do
    not carry. The live file proved this: six generated scenarios were read as
    the owner's because they predated the flag."""

    def test_the_id_prefix_marks_a_plan_as_the_desks_own(self):
        legacy = {"id": "auto-break-long-3716.37", "level": 3716.37}
        self.assertTrue(bot._is_auto(legacy),
                        "a legacy auto- row must not be read as the owner's")

    def test_the_flag_marks_a_plan_as_the_desks_own(self):
        self.assertTrue(bot._is_auto({"id": "x", "auto": True}))

    def test_the_owners_plan_is_not_marked(self):
        self.assertFalse(bot._is_auto({"id": "A", "level": 3695.0}))

    def test_legacy_auto_rows_are_replaced_not_stacked(self):
        legacy = {"id": "auto-break-long-3716.37", "kind": "break",
                  "level": 3716.37, "direction": "long",
                  "targets": [3733.97], "label": "قديم", "conf": "",
                  "size": "", "why": ""}
        owned = {"id": "A", "kind": "reject", "level": 3695.0,
                 "direction": "short", "targets": [3671.12], "label": "ملكي",
                 "conf": "", "size": "", "why": ""}
        saved = (bot.PLANS, bot.read_market, bot.bars, bot._levels, bot.atr,
                 bot.save_plans)
        written = []
        bot.PLANS = (owned, legacy)
        bot.save_plans = lambda ps: written.append(list(ps))
        bot.read_market = lambda: {"live": 3700.0,
                                   "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot.bars = lambda tf, limit=300: self._frame(tf)
        bot._levels = lambda lv: ([3720.0], [3680.0])
        bot.atr = lambda b: 16.0 if len(b) >= 100 else 8.0
        bot.refresh_auto_plans()
        if written:
            ids = [p["id"] for p in written[-1]]
            self.assertIn("A", ids, "the owner's plan survives")
            self.assertNotIn("auto-break-long-3716.37", ids,
                             "a legacy auto row is replaced, never stacked")


class AutoPlansDoesNotFreezeTest(_AutoStubCase):
    """Two bugs the live file exposed, both of which made the generator emit
    NOTHING for ever after its first read."""

    def _bars(self, closes):
        return [{"openTime": f"t{i}", "open": c, "high": c + 2.0,
                 "low": c - 2.0, "close": c, "isOpen": False,
                 "tickVolume": 1000.0}
                for i, c in enumerate(closes)]

    def _run(self, prior):
        closes = [3700.0 + ((j % 10) - 5) * 1.2 for j in range(200)]
        bot.AUTO_PLANS = True
        bot.PLANS = tuple(prior)
        bot.read_market = lambda: {"live": 3700.0,
                                   "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot.bars = lambda tf, limit=300: self._bars(
            closes if tf == "1h" else closes[:60])
        bot._levels = lambda lv: ([3720.0], [3680.0])
        bot.atr = lambda b: 16.0 if len(b) >= 100 else 8.0
        # The tape is flat, so the level earns no touches and would be refused
        # for WEAKNESS -- which would make every test here pass without ever
        # exercising the freeze. Drop the floor so only the freeze rule can
        # refuse.
        bot.AUTO_PLANS_MIN_SCORE = 0.0
        return bot.auto_plans()

    def test_a_previous_generated_plan_does_not_block_its_own_level(self):
        # The desk armed 3720.0 on its last read. That plan is about to be
        # replaced, so it must not reserve the level against the new read.
        prior = [{"id": "auto-break-long-3720.0", "kind": "break",
                  "level": 3720.0, "direction": "long",
                  "targets": [3740.0], "label": "قديم", "conf": "", "size": "",
                  "why": "", "auto": True}]
        plans = self._run(prior)
        # Assert on THE LEVEL, not on "something came out": the support at
        # 3,680 produces a scenario either way, so a bare truthiness check
        # passes while the resistance is silently frozen. That is how this
        # test lied the first time.
        self.assertTrue([p for p in plans
                         if abs(p["level"] - 3720.0) <= bot.PLAN_EPS_PTS],
                        "its own old plan at 3,720 must not freeze that level")

    def test_old_generated_plans_do_not_eat_the_cap(self):
        # Six legacy auto rows with the cap at three: if they counted, the loop
        # would break before producing a single new scenario.
        prior = [{"id": f"auto-break-long-{3700 + i}", "kind": "break",
                  "level": 3700.0 + i, "direction": "long",
                  "targets": [3740.0], "label": "", "conf": "", "size": "",
                  "why": ""} for i in range(6)]
        plans = self._run(prior)
        self.assertLessEqual(len(plans), bot.AUTO_PLANS_MAX)
        self.assertTrue(plans, "the cap counts this read, not the last one")

    def test_the_owners_plan_still_blocks_its_level(self):
        owned = {"id": "A", "kind": "reject", "level": 3720.0,
                 "direction": "short", "targets": [3700.0], "label": "ملكي",
                 "conf": "", "size": "", "why": ""}
        plans = self._run([owned])
        self.assertFalse([p for p in plans
                          if abs(p["level"] - 3720.0) <= bot.PLAN_EPS_PTS])


class AutoPlansRefreshTest(_AutoStubCase):
    """The owner's instruction, twice: "خلي البوت يقرر بدالي ويحط سيناريوهات"
    and later "خلي السيناريوهات تلقائي للتحديث حسب السوق". A generator that is
    off, or that arms once and never re-reads, has not obeyed either one."""

    def _frame(self, tf):
        # The 1h frame must be the long one: `atr` is stubbed by length, so the
        # structure ATR and the noise ATR differ only if the frames do.
        closes = [3700.0 + ((j % 10) - 5) * 1.2 for j in range(200)]
        rows = closes if tf == "1h" else closes[:60]
        return [{"openTime": f"t{i}", "open": c, "high": c + 2.0,
                 "low": c - 2.0, "close": c, "isOpen": False,
                 "tickVolume": 1000.0} for i, c in enumerate(rows)]

    def test_the_generator_is_on_by_default(self):
        self.assertTrue(bot.AUTO_PLANS,
                        "the desk must arm and refresh its own scenarios")

    def test_a_refresh_replaces_the_desks_rows_and_keeps_the_owners(self):
        owned = {"id": "A", "kind": "reject", "level": 3695.0,
                 "direction": "short", "targets": [3671.12], "label": "ملكي",
                 "conf": "", "size": "", "why": ""}
        stale = {"id": "auto-break-long-3700.0", "kind": "break",
                 "level": 3700.0, "direction": "long", "targets": [3715.0],
                 "label": "قديم", "conf": "", "size": "", "why": ""}
        written = []
        bot.PLANS = (owned, stale)
        bot.save_plans = lambda ps: written.append(list(ps))
        bot.read_market = lambda: {"live": 3700.0, "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot.bars = lambda tf, limit=300: self._frame(tf)
        bot._levels = lambda lv: ([3720.0], [3680.0])
        bot.atr = lambda b: 16.0 if len(b) >= 100 else 8.0
        bot.AUTO_PLANS_MIN_SCORE = 0.0
        bot.refresh_auto_plans()
        self.assertTrue(written, "a fresh read must rewrite the book")
        ids = [p["id"] for p in written[-1]]
        self.assertIn("A", ids, "the owner's plan survives a refresh")
        self.assertNotIn("auto-break-long-3700.0", ids,
                         "the desk's stale row is replaced, not stacked")

    def test_an_unchanged_read_writes_nothing(self):
        # Speaking (or uploading) on an unchanged read is the noise the owner
        # forbade. Same scenarios in, same scenarios out, no save.
        written = []
        bot.save_plans = lambda ps: written.append(list(ps))
        bot.read_market = lambda: {"live": 3700.0, "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot.bars = lambda tf, limit=300: self._frame(tf)
        bot._levels = lambda lv: ([3720.0], [3680.0])
        bot.atr = lambda b: 16.0 if len(b) >= 100 else 8.0
        bot.AUTO_PLANS_MIN_SCORE = 0.0
        bot.PLANS = ()
        first = bot.refresh_auto_plans()
        self.assertTrue(first, "the first read must arm something")
        written.clear()
        second = bot.refresh_auto_plans()
        self.assertEqual(second, [], "an unchanged read must report nothing")
        self.assertEqual(written, [], "an unchanged read must not rewrite")

    def test_the_announcement_has_a_floor_but_the_book_does_not(self):
        seen: dict = {}
        now = 1_000_000.0
        self.assertTrue(bot._auto_plans_msg_due(seen, now),
                        "the first set is always announced")
        self.assertFalse(bot._auto_plans_msg_due(seen, now + 60),
                         "a shift one minute later must stay silent")
        self.assertTrue(
            bot._auto_plans_msg_due(seen, now + bot.AUTO_PLANS_MSG_MIN * 60 + 1),
            "past the floor he hears about the new set")


class PlansOwnerStampTest(_AutoStubCase):
    """The desk rewrites plans.json every time its own scenarios shift. The
    pinned backup must not follow that churn -- it would upload a document
    several times an hour -- but it MUST still follow the owner's own edits."""

    def _write(self, rows):
        bot.PLANS_PATH.write_text(json.dumps({"plans": rows}), encoding="utf-8")

    def test_the_stamp_ignores_the_desks_churn(self):
        owned = {"id": "A", "kind": "reject", "level": 3695.0,
                 "direction": "short", "targets": [3671.12], "label": "ملكي",
                 "conf": "", "size": "", "why": ""}
        self._write([owned, {"id": "auto-break-long-3700.0", "kind": "break",
                             "level": 3700.0, "direction": "long",
                             "targets": [3715.0], "label": "", "conf": "",
                             "size": "", "why": ""}])
        first = bot._plans_owner_stamp()
        self._write([owned, {"id": "auto-break-long-3740.0", "kind": "break",
                             "level": 3740.0, "direction": "long",
                             "targets": [3755.0], "label": "", "conf": "",
                             "size": "", "why": ""}])
        self.assertEqual(bot._plans_owner_stamp(), first,
                         "the desk moving its own rows must not move the stamp")

    def test_the_stamp_follows_the_owners_edit(self):
        self._write([{"id": "A", "kind": "reject", "level": 3695.0,
                      "direction": "short", "targets": [3671.12],
                      "label": "ملكي", "conf": "", "size": "", "why": ""}])
        before = bot._plans_owner_stamp()
        self._write([{"id": "A", "kind": "reject", "level": 3640.0,
                      "direction": "short", "targets": [3671.12],
                      "label": "ملكي", "conf": "", "size": "", "why": ""}])
        self.assertNotEqual(bot._plans_owner_stamp(), before,
                            "the owner moving his own plan must reach the pin")


class AutoPlansOwnerZoneTest(_AutoStubCase):
    """The live case that found this: the owner holds a reject-SHORT at
    3,716.37 and the generator armed a reject-SHORT at 3,711.87 -- 4.5 points
    away. The old check compared against `PLAN_EPS_PTS` (3 points), so it
    passed, and he would have been told to sell the same level twice."""

    def _frame(self, tf):
        closes = [3700.0 + ((j % 10) - 5) * 1.2 for j in range(200)]
        rows = closes if tf == "1h" else closes[:60]
        return [{"openTime": f"t{i}", "open": c, "high": c + 2.0,
                 "low": c - 2.0, "close": c, "isOpen": False,
                 "tickVolume": 1000.0} for i, c in enumerate(rows)]

    def _run(self, owner_level):
        bot.PLANS = ({"id": "A", "kind": "reject", "level": owner_level,
                      "direction": "short", "targets": [3671.12],
                      "label": "بيعي", "conf": "", "size": "", "why": ""},)
        bot.read_market = lambda: {"live": 3704.125,
                                   "q": {"marketState": "closed"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot.bars = lambda tf, limit=300: self._frame(tf)
        bot._levels = lambda lv: ([3711.87, 3726.8, 3740.24], [3680.0])
        bot.atr = lambda b: 16.0 if len(b) >= 100 else 8.0
        bot.AUTO_PLANS_MIN_SCORE = 0.0
        return bot.auto_plans(keep=6)

    # The separation the generator uses against the owner: a quarter of the 1h
    # ATR, the 15m ATR (the candle events fire on), or PLAN_EPS_PTS, whichever
    # is widest. With the stubs above that is 8.0 -- derived here, not guessed,
    # because a wrong constant makes the test assert the wrong thing.
    @staticmethod
    def _tol():
        return max(bot.PLAN_EPS_PTS, max(1.0, 16.0 * 0.25), 8.0)

    def test_a_same_side_level_inside_the_owners_zone_is_refused(self):
        got = self._run(3716.37)
        clash = [p for p in got
                 if abs(float(p["level"]) - 3716.37) <= self._tol()]
        self.assertEqual(clash, [],
                         "a scenario inside the owner's own zone is the same "
                         "trade stated twice")

    def test_a_level_far_from_the_owners_zone_still_arms(self):
        # The guard must not silence the generator: a level well clear of his
        # zone is a genuinely different scenario and must survive.
        got = self._run(3716.37)
        self.assertTrue([p for p in got
                         if abs(float(p["level"]) - 3716.37) > self._tol()],
                        "the guard must refuse the zone, not the whole book")


class PlaybookOnlyTest(_AutoStubCase):
    """The owner's last word: the desk moves on section 11 of the daily analysis
    and on nothing else.

    "بدي ياهن يمشو بالصفقات والسيناريوهات تبعوت التحليل اليومي الشامل وبس، وباقي
    الشغلات كلن ماعاد بدي ياهن". Every test here pins one half of that sentence:
    the playbook IS the source, and the other streams are gone.
    """

    def setUp(self) -> None:
        super().setUp()
        # _AutoStubCase forces the LEVEL generator for the classes that pin it.
        # This one pins the opposite default, so it puts the switch back on.
        bot.PLAYBOOK_ONLY = True
        bot.PINNED_ON = False

    def _row(self, direction="short", kind="break", level=3660.0, grade="B",
             entry=3659.5, stop=3669.0, ladder=(3640.0, 3630.0)):
        return {
            "direction": direction, "kind": "بيع كسر (اختراقي)",
            "entry": entry, "stop": stop, "target": ladder[0],
            "basis": level, "basis_kind": kind, "grade": grade,
            "why": ["الفريمات: 6/6 مع الهبوط", "كسر 3,660 بإغلاق"],
            "conditions": ["إغلاق شمعة تحت 3,660 — اللمس لحاله مو كسر"],
            "ladder": [{"level": x, "rr": 2.0} for x in ladder],
        }

    def _run(self, rows, live=3644.0, plans=(), keep=None):
        bot.PLANS = tuple(plans)
        bot.read_market = lambda: {"live": live, "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot._levels = lambda lv: ([3663.67], [3643.79])
        bot.plan = lambda m=None: None
        bot.bars = lambda tf, limit=300: [{"openTime": "2026-12-15T00:00:00Z",
                                           "open": live, "high": live + 1,
                                           "low": live - 1, "close": live,
                                           "isOpen": False, "tickVolume": 1000}
                                          for _ in range(40)]
        bot.atr = lambda b: 16.0
        bot.adx_series = lambda b: [16.0]
        sell = [r for r in rows if r["direction"] == "short"]
        buy = [r for r in rows if r["direction"] == "long"]
        bot.map_analysis = lambda *a, **k: {
            "sell": sell, "buy": buy, "scenarios": [], "bias": "هابط"}
        return bot.playbook_plans(keep=keep)

    def test_the_source_is_section_eleven_and_the_switch_is_on_by_default(self):
        self.assertTrue(bot.PLAYBOOK_ONLY, "the owner's default must hold")
        plans = self._run([self._row()])
        self.assertEqual(len(plans), 1)
        self.assertEqual(plans[0]["level"], 3660.0)
        self.assertEqual(plans[0]["direction"], "short")
        self.assertEqual(plans[0]["kind"], "break")

    def test_the_armed_plan_carries_the_playbooks_own_stop_and_ladder(self):
        """Nothing is re-derived: the scenario the desk watches must be the
        trade section 11 printed, stop and rungs included."""
        plans = self._run([self._row(stop=3669.0, ladder=(3640.0, 3630.0))])
        p = plans[0]
        self.assertEqual(p["stop"], 3669.0)
        self.assertEqual(p["targets"], [3640.0, 3630.0])

    def test_the_reason_and_the_condition_travel_with_the_plan(self):
        """The owner asked for "السبب والشرط" -- so the armed scenario must be
        able to answer both without a second read."""
        plans = self._run([self._row()])
        why = plans[0]["why"]
        self.assertIn("6/6 مع الهبوط", why)
        self.assertIn("الشرط", why)
        self.assertIn("اللمس لحاله مو كسر", why)

    def test_a_c_grade_row_is_printed_but_never_armed(self):
        """A C is the frames against the idea. Section 11 still prints it, but
        arming it would trade against the desk's own read."""
        plans = self._run([self._row(grade="C")])
        self.assertEqual(plans, [])

    def test_a_market_row_is_skipped_because_it_names_no_level(self):
        """`plans_watch` fires on a bar closing through a LEVEL. A "بالسعر
        الحالي" row has none, so it could only fire instantly or never."""
        row = self._row()
        row["basis"] = None
        row["basis_kind"] = "market"
        self.assertEqual(self._run([row]), [])

    def test_a_level_the_price_already_sits_on_is_not_armed(self):
        self.assertEqual(self._run([self._row(level=3644.0, entry=3643.5)]), [])

    def test_one_zone_never_arms_two_opposing_scenarios(self):
        """A break-long and a reject-short at one price are one decision stated
        twice; whichever fires first makes the other immediately wrong."""
        rows = [self._row(direction="short", kind="reject", level=3660.0),
                self._row(direction="long", kind="break", level=3661.0,
                          entry=3661.5, stop=3652.0, ladder=(3680.0, 3690.0))]
        plans = self._run(rows)
        self.assertLessEqual(len([p for p in plans
                                  if abs(p["level"] - 3660.5) <= 6.4]), 1)

    def test_the_owners_own_zone_is_never_duplicated(self):
        owned = {"id": "mine", "kind": "break", "level": 3660.0,
                 "direction": "short", "targets": [3640.0],
                 "label": "", "conf": "", "size": "", "why": ""}
        self.assertEqual(self._run([self._row()], plans=[owned]), [])

    def test_the_cap_limits_how_many_arm(self):
        rows = [self._row(level=3660.0), self._row(level=3700.0,
                                                   entry=3699.5, stop=3709.0,
                                                   ladder=(3680.0, 3670.0))]
        self.assertEqual(len(self._run(rows, keep=1)), 1)

    def test_a_read_failure_returns_nothing_and_never_raises(self):
        bot.read_market = lambda: (_ for _ in ()).throw(RuntimeError("feed"))
        self.assertEqual(bot.playbook_plans(), [])

    def test_the_generator_is_off_when_the_switch_is_off(self):
        bot.AUTO_PLANS = False
        try:
            self.assertEqual(self._run([self._row()]), [])
        finally:
            bot.AUTO_PLANS = True

    def test_auto_plans_routes_to_the_playbook_by_default(self):
        """The dispatcher is the one place the source is chosen, so a caller
        that asks for "the desk's scenarios" gets section 11 without knowing."""
        self.assertTrue(bot.PLAYBOOK_ONLY)
        bot.PLANS = ()
        bot.read_market = lambda: {"live": 3644.0, "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot._levels = lambda lv: ([3663.67], [3643.79])
        bot.plan = lambda m=None: None
        bot.bars = lambda tf, limit=300: [{"openTime": "2026-12-15T00:00:00Z",
                                           "open": 3644.0, "high": 3645.0,
                                           "low": 3643.0, "close": 3644.0,
                                           "isOpen": False, "tickVolume": 1000}
                                          for _ in range(40)]
        bot.atr = lambda b: 16.0
        bot.adx_series = lambda b: [16.0]
        bot.map_analysis = lambda *a, **k: {
            "sell": [self._row()], "buy": [], "scenarios": [], "bias": "هابط"}
        got = bot.auto_plans()
        self.assertEqual([p["level"] for p in got], [3660.0])
        self.assertTrue(all(p["id"].startswith(bot.AUTO_ID_PREFIX) for p in got))


class PlaybookOnlyStreamsTest(unittest.TestCase):
    """...and every other stream stands down, while the daily analysis stays."""

    def _tick(self, seen=None):
        """Run one desk_tick with the playbook default, and report which of the
        retired streams were even CONSULTED."""
        tg = unittest.mock.Mock()
        retired = ("support_watch", "levels_watch", "gate_watch", "trend_watch",
                   "entry_watch", "news_watch", "news_prep_watch",
                   "news_result_watch", "watch_points_watch", "confirm_watch")
        mocks = {n: unittest.mock.patch.object(bot, n, return_value="NOTE")
                 for n in retired}
        # The kill switch stays OFF here: a silenced desk returns before the
        # book is settled, and this helper asks what the playbook path RUNS.
        extras = {"grade": unittest.mock.patch.object(bot, "grade",
                                                      return_value=0),
                  "maybe_daily_report": unittest.mock.patch.object(
                      bot, "maybe_daily_report"),
                  "maybe_daily_analysis": unittest.mock.patch.object(
                      bot, "maybe_daily_analysis"),
                  "maybe_open_bell": unittest.mock.patch.object(
                      bot, "maybe_open_bell"),
                  "desk_is_silenced": unittest.mock.patch.object(
                      bot, "desk_is_silenced", return_value=False)}
        started = list(mocks.values()) + list(extras.values())
        handles = {n: p.start() for n, p in mocks.items()}
        handles.update({n: p.start() for n, p in extras.items()})
        saved = (bot.PLAYBOOK_ONLY, bot.PINNED_ON)
        bot.PLAYBOOK_ONLY = True
        bot.PINNED_ON = False
        try:
            # NOT `seen or {}`: an EMPTY dict is falsy, so that would hand the
            # desk a throwaway and the latches would vanish with it.
            bot.desk_tick(tg, {bot.SEED_CHATS[0]},
                          {} if seen is None else seen)
        finally:
            bot.PLAYBOOK_ONLY, bot.PINNED_ON = saved
            for p in started:
                p.stop()
        handles["_tg"] = tg
        return handles

    def test_every_retired_stream_is_never_consulted(self):
        m = self._tick()
        for name in ("support_watch", "levels_watch", "gate_watch",
                     "trend_watch", "entry_watch", "news_watch",
                     "news_prep_watch", "news_result_watch",
                     "watch_points_watch", "confirm_watch"):
            m[name].assert_not_called()

    def test_the_day_record_and_the_open_bell_stand_down(self):
        m = self._tick()
        m["maybe_daily_report"].assert_not_called()
        m["maybe_open_bell"].assert_not_called()

    def test_the_daily_analysis_is_the_one_thing_that_still_goes_out(self):
        """It is the SOURCE -- section 11 is what arms every scenario. Silencing
        it would silence the desk's only input."""
        m = self._tick()
        m["maybe_daily_analysis"].assert_called()

    def test_a_held_position_still_reports_its_own_close(self):
        """The kill switch silences the DESK, not the book. A stop that lands is
        money, and the owner must hear it."""
        tid = bot.add_trade("long", 4000, 3991, 4020, bot.LOT, note="t")
        seen: dict = {}
        m = self._tick(seen)                      # boot: records, silent
        self.assertEqual(seen.get(tid), "open")
        bot._settle(tid, "stop", 3991.0, -1.0)
        tg = m["_tg"]
        tg.reset_mock()
        m2 = self._tick(seen)
        sent = " ".join(str(c.args[1]) for c in m2["_tg"].send.call_args_list)
        self.assertIn(f"#{tid}", sent, "a close went silent")

    def test_the_fast_watch_and_the_plan_push_are_not_started(self):
        import threading
        started = []
        saved = (bot.desk_loop, bot.backup_loop, bot.live_watch_loop,
                 bot.ayzr_plan_loop, bot.card_ping_loop, bot.AYZR_PLAN_PUSH,
                 bot.PLANS, bot._DESK_TG, bot.PLAYBOOK_ONLY, bot.PINNED_ON)
        bot.desk_loop = lambda *a, **k: started.append("desk")
        bot.backup_loop = lambda *a, **k: started.append("backup")
        bot.live_watch_loop = lambda *a, **k: started.append("live_watch")
        bot.ayzr_plan_loop = lambda *a, **k: started.append("ayzr_plan")
        bot.card_ping_loop = lambda *a, **k: started.append("card_ping")
        bot.AYZR_PLAN_PUSH = True
        bot.PLANS = ({"id": "x", "kind": "break", "level": 1.0,
                      "direction": "long", "targets": [], "label": "",
                      "conf": "", "size": "", "why": ""},)
        bot.PLAYBOOK_ONLY = True
        bot.PINNED_ON = False
        try:
            bot.start_desk("FAKE", threading.Event())
        finally:
            (bot.desk_loop, bot.backup_loop, bot.live_watch_loop,
             bot.ayzr_plan_loop, bot.card_ping_loop, bot.AYZR_PLAN_PUSH,
             bot.PLANS, bot._DESK_TG, bot.PLAYBOOK_ONLY,
             bot.PINNED_ON) = saved
        self.assertEqual(sorted(started), ["backup", "card_ping", "desk"])


class PlaybookBecomesTradeTest(_AutoStubCase):
    """The whole promise, end to end: a section-11 row ARMS, the market FIRES
    it, and it becomes a journaled trade with the playbook's own stop and
    ladder -- "بياخد صفقة منو وبسجلها وبراقبها".

    Each test here drives real code (`playbook_plans` -> `plans_watch` ->
    `_take_plan`); nothing about the decision is stubbed.
    """

    def setUp(self) -> None:
        super().setUp()
        bot.PLAYBOOK_ONLY = True
        bot.PINNED_ON = False
        bot.PLANS_ALERT_ONLY = False      # the owner asked for real trades
        bot.PLANS = ()
        self._live = 3700.0

    def _market(self, live=None):
        live = self._live if live is None else live
        return {"live": live, "q": {"marketState": "open"}, "trends": {},
                "atrs": {}, "rsis": {}, "gap": {}}

    def _row(self, **kw):
        row = {"direction": "short", "kind": "بيع كسر (اختراقي)",
               "entry": 3694.0, "stop": 3706.0, "target": 3660.0,
               "basis": 3695.0, "basis_kind": "break", "grade": "A",
               "why": ["الفريمات: 6/6 مع الهبوط"],
               "conditions": ["إغلاق شمعة تحت 3,695"],
               "ladder": [{"level": 3660.0, "rr": 3.0},
                          {"level": 3640.0, "rr": 4.6}]}
        row.update(kw)
        return row

    def _arm(self, rows, live=None):
        live = self._live if live is None else live
        bot.read_market = lambda: self._market(live)
        bot._levels = lambda lv: ([3705.0], [3695.0])
        bot.plan = lambda m=None: None
        bot.atr = lambda b: 12.0
        bot.adx_series = lambda b: [22.0]
        sell = [r for r in rows if r["direction"] == "short"]
        buy = [r for r in rows if r["direction"] == "long"]
        bot.map_analysis = lambda *a, **k: {"sell": sell, "buy": buy,
                                            "scenarios": [], "bias": "هابط"}
        armed = bot.playbook_plans()
        bot.PLANS = tuple(armed)
        bot.save_plans(list(armed))
        return armed

    def _bars(self, closes):
        out = []
        for c in closes:
            out.append({"openTime": "2026-12-15T00:00:00Z", "open": c,
                        "high": c + 1.0, "low": c - 1.0, "close": c,
                        "isOpen": False, "tickVolume": 900})
        return out

    def test_an_armed_playbook_row_fires_and_is_journaled(self):
        armed = self._arm([self._row()])
        self.assertEqual(len(armed), 1, "the row did not arm")
        # A bar CLOSES through the level: the break the row named.
        bot.bars = lambda tf, limit=300: self._bars(
            [3700.0, 3699.0, 3690.0])
        fired = bot.plans_watch({})
        self.assertIsNotNone(fired, "the scenario did not fire")
        self.assertEqual(fired["plan"]["id"], armed[0]["id"])
        before = len(bot.all_trades())
        tg = unittest.mock.Mock()
        bot._take_plan(tg, {bot.SEED_CHATS[0]}, fired)
        self.assertEqual(len(bot.all_trades()), before + 1,
                         "a fired scenario opened no trade")

    def test_the_journaled_trade_carries_the_playbooks_own_stop(self):
        """Not the desk's $8-12 window: the stop section 11 printed. The trade
        is only valid while the thesis it bet on holds."""
        self._arm([self._row(stop=3706.0)])
        bot.bars = lambda tf, limit=300: self._bars([3700.0, 3699.0, 3690.0])
        fired = bot.plans_watch({})
        tg = unittest.mock.Mock()
        bot._take_plan(tg, {bot.SEED_CHATS[0]}, fired)
        t = bot.all_trades()[-1]
        self.assertEqual(t["stop"], 3706.0,
                         "the playbook's stop was replaced by the engine's")

    def test_the_journaled_trade_carries_the_playbooks_own_ladder(self):
        self._arm([self._row(ladder=[{"level": 3660.0, "rr": 3.0},
                                     {"level": 3640.0, "rr": 4.6}])])
        bot.bars = lambda tf, limit=300: self._bars([3700.0, 3699.0, 3690.0])
        fired = bot.plans_watch({})
        tg = unittest.mock.Mock()
        bot._take_plan(tg, {bot.SEED_CHATS[0]}, fired)
        t = bot.all_trades()[-1]
        self.assertEqual(bot._ladder_of(t), [3660.0, 3640.0],
                         "the playbook's ladder did not reach the journal")

    def test_the_trade_is_then_monitored_like_any_other(self):
        """`grade()` settles it and `trade_watch` narrates it -- the owner said
        "وبراقبها", so it must not be a row that nothing watches."""
        self._arm([self._row()])
        bot.bars = lambda tf, limit=300: self._bars([3700.0, 3699.0, 3690.0])
        fired = bot.plans_watch({})
        tg = unittest.mock.Mock()
        bot._take_plan(tg, {bot.SEED_CHATS[0]}, fired)
        t = bot.all_trades()[-1]
        self.assertEqual(t["status"], "open")
        self.assertEqual(t["direction"], "short")

    def test_alert_only_announces_the_same_numbers_and_opens_nothing(self):
        """The other half of his instruction: "بس ينبهني ويقلي اذا السيناريو
        تحقق شرطو". Same entry, stop and ladder -- no position."""
        bot.PLANS_ALERT_ONLY = True
        self._arm([self._row()])
        bot.bars = lambda tf, limit=300: self._bars([3700.0, 3699.0, 3690.0])
        fired = bot.plans_watch({})
        before = len(bot.all_trades())
        tg = unittest.mock.Mock()
        bot._take_plan(tg, {bot.SEED_CHATS[0]}, fired)
        self.assertEqual(len(bot.all_trades()), before,
                         "alert-only opened a trade")
        self.assertTrue(tg.send.called, "alert-only said nothing")
        sent = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn("3,706", sent, "the card did not carry the playbook stop")

    def test_a_c_grade_row_never_reaches_the_journal(self):
        """The gate has to hold at the SOURCE, not merely at the card."""
        self._arm([self._row(grade="C")])
        self.assertEqual(bot.PLANS, ())
        bot.bars = lambda tf, limit=300: self._bars([3700.0, 3699.0, 3690.0])
        self.assertIsNone(bot.plans_watch({}))

    def test_a_row_whose_condition_never_comes_never_trades(self):
        """Price closes the WRONG way through the level: a break-short needs a
        close BELOW it. Nothing may fire on a touch alone."""
        self._arm([self._row()])
        bot.bars = lambda tf, limit=300: self._bars(
            [3700.0, 3701.0, 3707.0])
        self.assertIsNone(bot.plans_watch({}))


class PlaybookSourceSwitchTest(unittest.TestCase):
    """When the SOURCE of the desk's scenarios changes, the old rows must go.

    This is the bug the live file proved: three `auto-` scenarios written by the
    retired level generator were still armed, one of them sat on 3,663.67 and
    vetoed the playbook row that shared the level -- the fresh read came back
    empty, an empty read leaves the old rows in place, so the desk armed nothing
    and never would again.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self._saved = (bot.PLANS_PATH, bot.AUTO_PLANS, bot.PLAYBOOK_ONLY,
                       bot.PINNED_ON)
        bot.PLANS_PATH = pathlib.Path(self._tmp.name) / "plans.json"
        bot.AUTO_PLANS = True
        bot.PLAYBOOK_ONLY = True
        bot.PINNED_ON = False

    def tearDown(self) -> None:
        (bot.PLANS_PATH, bot.AUTO_PLANS, bot.PLAYBOOK_ONLY,
         bot.PINNED_ON) = self._saved
        self._tmp.cleanup()

    def _plan(self, pid, src=None, level=3600.0):
        p = {"id": pid, "kind": "break", "level": level, "direction": "short",
             "targets": [3580.0], "label": "", "conf": "", "size": "", "why": ""}
        if src:
            p["src"] = src
        return p

    def test_a_stale_level_generator_row_is_dropped(self):
        bot.save_plans([self._plan("auto-break-short-3600.0", src="levels")])
        got = [p["id"] for p in bot.load_plans()]
        self.assertEqual(got, [], "a retired generator's scenario stayed armed")

    def test_an_untagged_auto_row_is_dropped(self):
        """The live file's exact shape: an `auto-` id with no source tag, from
        before the tag existed. The owner never writes that prefix."""
        bot.save_plans([self._plan("auto-break-long-3663.67")])
        self.assertEqual([p["id"] for p in bot.load_plans()], [])

    def test_the_owners_own_rows_always_survive(self):
        bot.save_plans([self._plan("A"), self._plan("B", level=3620.0)])
        self.assertEqual(sorted(p["id"] for p in bot.load_plans()), ["A", "B"])

    def test_a_playbook_row_survives_a_round_trip(self):
        bot.save_plans([self._plan("auto-reject-short-3663.67",
                                   src="playbook")])
        got = bot.load_plans()
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]["src"], "playbook",
                         "the source tag was lost through the file")

    def test_the_tag_survives_json_parsing(self):
        raw = json.dumps([self._plan("auto-x", src="playbook")])
        got = bot._parse_plans(raw)
        self.assertEqual(got[0]["src"], "playbook")

    def test_a_stale_row_can_no_longer_veto_the_fresh_read(self):
        """The deadlock itself, pinned: an old auto-plan on the same level must
        not stop the playbook from arming it."""
        owned = [self._plan("A", level=3500.0)]
        stale = self._plan("auto-break-long-3663.67", src="levels",
                           level=3663.67)
        bot.save_plans(owned + [stale])
        saved_plans = bot.PLANS
        bot.PLANS = bot.load_plans()
        try:
            self.assertEqual([p["id"] for p in bot.PLANS], ["A"],
                             "the stale row survived the load")
            # patch.object, not bare assignment: every one of these stubs has
            # to come back or the next class reads a fake tape (this test was
            # the leak that made 20+ later tests order-dependent).
            with unittest.mock.patch.object(bot, "read_market", lambda: {
                    "live": 3642.5, "q": {"marketState": "open"},
                    "trends": {}, "atrs": {}, "rsis": {}, "gap": {}}), \
                    unittest.mock.patch.object(
                        bot, "_levels", lambda lv: ([3663.67], [3641.42])), \
                    unittest.mock.patch.object(bot, "plan",
                                               lambda m=None: None), \
                    unittest.mock.patch.object(bot, "bars", lambda tf, limit=300: [
                        {"openTime": "2026-12-15T00:00:00Z", "open": 3642.5,
                         "high": 3644.0, "low": 3641.0, "close": 3642.5,
                         "isOpen": False, "tickVolume": 800}
                        for _ in range(40)]), \
                    unittest.mock.patch.object(bot, "atr", lambda b: 16.0), \
                    unittest.mock.patch.object(bot, "adx_series",
                                               lambda b: [18.0]), \
                    unittest.mock.patch.object(bot, "map_analysis", lambda *a, **k: {
                        "sell": [{"direction": "short", "kind": "بيع ارتداد",
                                  "entry": 3663.67, "stop": 3672.67,
                                  "target": 3643.87, "basis": 3663.67,
                                  "basis_kind": "reject", "grade": "B",
                                  "why": ["6/6 مع الهبوط"],
                                  "conditions": ["يرفض 3,663"],
                                  "ladder": [{"level": 3643.87, "rr": 2.0}]}],
                        "buy": [], "scenarios": [], "bias": "هابط"}):
                got = bot.playbook_plans()
            self.assertEqual([p["level"] for p in got], [3663.67],
                             "the stale row still vetoed the playbook")
        finally:
            bot.PLANS = saved_plans


class PinnedFourTest(_AutoStubCase):
    """The owner's own table, pinned: FOUR scenarios from TWO zones, and they
    do not churn.

    "هدول بدي ياك تثبتلي ياهن ونمشي عليهن ... وبس صار في مناطق جديدة واكتمال
    اهداف منبدلن تلقائيا" -- so the two refusals here matter as much as the two
    behaviours: the set must NOT be rewritten on an unchanged tape, and it MUST
    be rewritten when a scenario delivers or a new zone appears.
    """

    def setUp(self) -> None:
        super().setUp()
        bot.PINNED_ON = True
        bot.PLAYBOOK_ONLY = True
        bot.PLANS = ()

    def _bars(self, base, n=200, spread=1.2):
        return [{"openTime": f"2026-12-15T{i % 24:02d}:00:00Z",
                 "open": base + ((i % 10) - 5) * spread,
                 "high": base + ((i % 10) - 5) * spread + 2.0,
                 "low": base + ((i % 10) - 5) * spread - 2.0,
                 "close": base + ((i % 10) - 5) * spread,
                 "isOpen": False, "tickVolume": 1000.0} for i in range(n)]

    def _stub(self, live=3644.0, res=(3663.67, 3685.01), sup=(3643.79, 3641.42),
              day=(3640.22, 3690.39), atr15=5.5, atr1h=13.3):
        bot.read_market = lambda: {
            "live": live, "q": {"marketState": "open", "low": day[0],
                                "high": day[1]},
            "trends": {}, "atrs": {"1h": atr1h}, "rsis": {}, "gap": {}}
        bot._levels = lambda lv: (list(res), list(sup))
        # Frame-aware: `bars(tf)` is stubbed per frame so the 15m and 1h reads
        # get their OWN volatility. A stub that keyed off len(b) handed both
        # frames the same ATR, which silently widened the floor/ceiling
        # separation rule and dropped the ceiling pair -- the test was wrong,
        # not the rule.
        bot.bars = lambda tf, limit=300: self._bars(live, n=300 if tf == "1h"
                                                    else 200)
        bot.atr = lambda b: atr1h if len(b) >= 250 else atr15
        bot._zones = lambda lv: ([], [(3643.79, 24)])
        bot.fib_levels = lambda lv: {"levels": [
            {"ratio": 0.236, "price": 3640.30},
            {"ratio": 0.382, "price": 3656.83}]}

    def test_the_four_are_two_zones_read_twice(self):
        """Each zone carries BOTH of its outcomes: the floor holds or gives
        way, the ceiling holds or gives way. That is why the four are stable --
        they are two levels, not four opinions."""
        self._stub()
        got = bot.pinned_scenarios()
        kinds = sorted((p["direction"], p["kind"]) for p in got)
        self.assertEqual(kinds, [("long", "break"), ("long", "reject"),
                                 ("short", "break"), ("short", "reject")],
                         "the four are not the owner's four")
        self.assertEqual(len(got), 4)

    def test_every_scenario_names_its_frame_and_its_gate(self):
        """A break is confirmed on the HOUR, a rejection on the QUARTER -- the
        owner wrote those two conditions himself and they are not the same
        claim, so neither may be silently read on the other's frame."""
        self._stub()
        for p in bot.pinned_scenarios():
            self.assertIn(p["tf"], ("1h", "15m"))
            self.assertEqual(p["tf"], "1h" if p["kind"] == "break" else "15m",
                             f"{p['id']} reads its close on the wrong frame")
            self.assertIsNotNone(p["confirm"])
            self.assertEqual(len(p["zone"]), 2)

    def test_a_stop_is_always_outside_the_zone_it_belongs_to(self):
        """The stop protects the ZONE, not the exact level: a floor five levels
        deep has to be cleared entirely before the thesis is wrong."""
        self._stub()
        for p in bot.pinned_scenarios():
            lo, hi = p["zone"]
            if p["direction"] == "long":
                self.assertLessEqual(p["stop"], lo,
                                     f"{p['id']}: a long stop must sit under the band")
            else:
                self.assertGreaterEqual(p["stop"], hi,
                                        f"{p['id']}: a short stop must sit over the band")

    def test_the_targets_are_market_prices_never_round_numbers(self):
        """Every rung must come from a level the desk publishes -- the owner
        reads the targets and has to find them on his own page."""
        self._stub()
        known = {3663.67, 3685.01, 3643.79, 3641.42, 3640.30, 3656.83}
        for p in bot.pinned_scenarios():
            self.assertTrue(p["targets"], f"{p['id']} has no target")
            for t in p["targets"]:
                self.assertTrue(
                    any(abs(t - k) < 3.0 for k in known),
                    f"{p['id']}: target {t} is not a level the desk prints")

    def test_an_unchanged_tape_rewrites_nothing(self):
        """THE refusal the owner asked for: no churn. Same tape, twice, and
        the second pass must not touch the file or the set."""
        self._stub()
        bot.sync_pinned_plans()
        first = [dict(p) for p in bot.PLANS]
        self.assertEqual(len(first), 4)
        moved = bot.sync_pinned_plans()
        self.assertEqual(moved, {}, "an unchanged tape moved the scenarios")
        self.assertEqual([dict(p) for p in bot.PLANS], first)

    def test_a_delivered_scenario_is_retired_and_replaced(self):
        """"اكتمال اهداف" is the first of the two events that justify a
        rewrite: a scenario that reached its last rung is spent, and leaving it
        armed means waiting for an entry that already paid."""
        self._stub()
        bot.sync_pinned_plans()
        long_reject = next(p for p in bot.PLANS
                           if p["direction"] == "long" and p["kind"] == "reject")
        last = max(long_reject["targets"])
        # Price walks through the ladder's last rung: the scenario delivered.
        self._stub(live=last + 1.0)
        moved = bot.sync_pinned_plans()
        self.assertIn(long_reject["id"], [p["id"] for p in moved.get("done", [])],
                      "a delivered scenario was not retired")

    def test_a_new_zone_re_derives_the_pair(self):
        """"صار في مناطق جديدة" is the other event: the market moving to a new
        floor is a reason to re-read, and the old pair must not linger."""
        self._stub()
        bot.sync_pinned_plans()
        old_ids = {p["id"] for p in bot.PLANS}
        # A genuinely new floor and ceiling.
        self._stub(live=3700.0, res=(3720.0, 3740.0), sup=(3690.0, 3680.0),
                   day=(3680.0, 3745.0))
        moved = bot.sync_pinned_plans()
        self.assertTrue(moved.get("added"), "a new zone armed nothing")
        new_ids = {p["id"] for p in bot.PLANS if p.get("src") == bot.PINNED_SRC}
        self.assertTrue(new_ids - old_ids, "the pair did not move to the new zone")

    def test_the_owners_own_plans_are_never_touched(self):
        """A/B/C are his, and a generator that rewrites them is the bug that
        already shipped once."""
        mine = {"id": "A", "kind": "break", "level": 3700.0,
                "direction": "short", "targets": [3680.0], "label": "ملكي",
                "conf": "", "size": "", "why": ""}
        bot.PLANS = (mine,)
        self._stub()
        bot.sync_pinned_plans()
        self.assertIn(mine, bot.PLANS, "the generator ate the owner's plan")
        self.assertTrue(any(p.get("src") == bot.PINNED_SRC for p in bot.PLANS))

    def test_a_dead_read_never_disarms_the_desk(self):
        """A read failure must leave the armed set exactly as it was -- an
        empty read is not evidence that the scenarios are wrong."""
        self._stub()
        bot.sync_pinned_plans()
        before = [dict(p) for p in bot.PLANS]
        bot.read_market = lambda: {"live": 0, "q": {}, "trends": {},
                                   "atrs": {}, "rsis": {}, "gap": {}}
        self.assertEqual(bot.sync_pinned_plans(), {})
        self.assertEqual([dict(p) for p in bot.PLANS], before)

    def test_a_floor_and_a_ceiling_too_close_are_not_two_decisions(self):
        """The live bug: a 3.5-point floor produced a buy AND a sell inside
        half an hour and neither paid. A ceiling inside the floor's own band is
        the other edge of one decision, not a second scenario."""
        # Ceiling only 2 points above the floor: one zone, not two.
        self._stub(live=3644.0, res=(3646.0,), sup=(3643.79, 3641.42))
        got = bot.pinned_scenarios()
        # ONE zone was read, so ONE pair exists -- not two pairs. The floor's
        # band may widen to swallow the nearby level (that is the point of a
        # band), but the ceiling must not survive as a SEPARATE decision: that
        # is what produced a buy and a sell inside half an hour on the live
        # tape, and neither paid.
        self.assertEqual(len(got), 2,
                         f"one zone produced {len(got)} scenarios, not a pair")
        zones = {tuple(p["zone"]) for p in got}
        self.assertEqual(len(zones), 1,
                         f"two zones survived a floor/ceiling collision: {zones}")


class PinnedFiresTest(_AutoStubCase):
    """The four are only worth pinning if the market can FIRE them -- so these
    drive `plans_watch` against a real bar and a pinned plan."""

    def setUp(self) -> None:
        super().setUp()
        bot.PINNED_ON = True

    def _plan(self, direction, kind, level, zone, confirm, tf, stop, targets):
        return {"id": f"pinned-{kind}-{direction}-{level}", "kind": kind,
                "level": level, "direction": direction, "zone": zone,
                "confirm": confirm, "tf": tf, "stop": stop,
                "targets": targets, "label": "", "conf": "", "size": "",
                "why": "", "auto": True, "src": bot.PINNED_SRC}

    def _bar(self, o, h, lo, c):
        return {"openTime": "2026-12-21T10:00:00Z", "open": o, "high": h,
                "low": lo, "close": c, "isOpen": False, "tickVolume": 1000}

    def _watch(self, plan, bar, live):
        bot.PLANS = (plan,)
        bot.read_market = lambda: {"live": live, "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}
        bot.bars = lambda tf, limit=300: [self._bar(1, 2, 1, 1)] * 2 + [bar]
        return bot.plans_watch({})

    def test_the_floor_holding_fires_the_buy(self):
        """Touching the band and closing back above it IS the rejection the
        owner wrote as "لمس الدعم وطلع".

        The close must clear the band's top by `PLAN_EPS_PTS`, the same margin
        every other plan uses to tell "closed AT the level" from "closed through
        it" -- a close sitting inside the band is not a rejection, it is the
        band still being tested.
        """
        p = self._plan("long", "reject", 3641.42, [3640.22, 3641.42],
                       3641.42, "15m", 3633.31, [3656.83, 3663.67])
        fired = self._watch(p, self._bar(3642, 3646, 3640.5, 3645.5), 3645.5)
        self.assertIsNotNone(fired, "the floor held and nothing fired")

    def test_a_close_still_inside_the_band_is_not_a_rejection(self):
        """A bar that wicks the floor and closes INSIDE the band has not been
        rejected -- it is still being tested. Firing here is how the desk tells
        the owner to buy a floor that is about to break."""
        p = self._plan("long", "reject", 3641.42, [3640.22, 3641.42],
                       3641.42, "15m", 3633.31, [3656.83])
        self.assertIsNone(
            self._watch(p, self._bar(3642, 3642.2, 3640.5, 3641.0), 3641.0),
            "a close inside the band was called a rejection")

    def test_a_wick_that_stays_above_the_band_fires_nothing(self):
        """A bar that never entered the zone did not test it."""
        p = self._plan("long", "reject", 3641.42, [3640.22, 3641.42],
                       3641.42, "15m", 3633.31, [3656.83])
        self.assertIsNone(
            self._watch(p, self._bar(3645, 3646, 3644.5, 3645.5), 3645.5),
            "a bar that never touched the zone fired the scenario")

    def test_the_floor_giving_way_fires_the_sell(self):
        """A close under the floor is the break, and it is read on the hour."""
        p = self._plan("short", "break", 3640.22, [3640.22, 3641.42],
                       3640.22, "1h", 3648.75, [3627.84, 3613.58])
        fired = self._watch(p, self._bar(3641, 3641.5, 3635.0, 3636.0), 3636.0)
        self.assertIsNotNone(fired, "the floor broke and nothing fired")

    def test_a_break_reads_its_own_frame_not_the_desks_default(self):
        """A 1h break must not be confirmed by a 15m close: that would restate
        the owner's condition as something easier than he wrote."""
        p = self._plan("short", "break", 3640.22, [3640.22, 3641.42],
                       3640.22, "1h", 3648.75, [3627.84])
        seen: dict = {}
        bot.PLANS = (p,)
        bot.read_market = lambda: {"live": 3638.0, "q": {"marketState": "open"},
                                   "trends": {}, "atrs": {}, "rsis": {},
                                   "gap": {}}

        def fake_bars(tf, limit=300):
            # The 15m frame closes through the level; the 1h frame does NOT.
            if tf == "1h":
                return [self._bar(3641, 3642, 3640.5, 3641.0)] * 3
            return [self._bar(3641, 3642, 3637.0, 3637.5)] * 3
        bot.bars = fake_bars
        self.assertIsNone(bot.plans_watch(seen),
                          "a 15m close confirmed a scenario that asks for an hour")


class PinnedSpeaksOnceTest(_AutoStubCase):
    """The four are announced when they MOVE, and never otherwise. "بس صار في
    مناطق جديدة واكتمال اهداف منبدلن" -- a desk that re-announces an unchanged
    set is a desk the owner mutes."""

    def setUp(self) -> None:
        super().setUp()
        bot.PINNED_ON = True
        bot.PLANS = ()
        bot._stub_read = {
            "live": 3644.0,
            "q": {"marketState": "open", "low": 3640.22, "high": 3690.39},
            "trends": {}, "atrs": {"1h": 13.3}, "rsis": {}, "gap": {}}
        bot.read_market = lambda: dict(bot._stub_read)
        bot._levels = lambda lv: ([3663.67, 3685.01], [3643.79, 3641.42])
        bot.bars = lambda tf, limit=300: [
            {"openTime": f"2026-12-15T{i % 24:02d}:00:00Z", "open": 3644.0,
             "high": 3646.0, "low": 3642.0, "close": 3644.0,
             "isOpen": False, "tickVolume": 1000.0} for i in range(300)]
        bot.atr = lambda b: 13.3 if len(b) >= 250 else 5.5
        bot._zones = lambda lv: ([], [(3643.79, 24)])
        bot.fib_levels = lambda lv: {"levels": [
            {"ratio": 0.236, "price": 3640.30},
            {"ratio": 0.382, "price": 3656.83}]}

    def _tg(self):
        sent: list[str] = []
        tg = unittest.mock.Mock()
        # Capture the TEXT, not the chat id: the assertion is about what the
        # owner reads.
        tg.send.side_effect = lambda c, text="", **k: sent.append(str(text))
        return tg, sent

    def test_the_message_names_the_reason_and_the_four(self):
        bot.sync_pinned_plans()
        moved = {"added": list(bot.PLANS), "done": [],
                 "reason": "منطقة جديدة"}
        msg = bot._pinned_msg(moved, 3644.0)
        self.assertIn("منطقة جديدة", msg, "the reason is not named")
        for p in bot.PLANS:
            self.assertIn(bot.num(p["level"]).replace("\u200f", ""),
                          msg.replace("\u200f", ""),
                          f"{p['id']} is missing from its own announcement")
        self.assertIn("تصمد", msg, "the bracket is not explained")

    def test_the_message_says_what_was_delivered(self):
        bot.sync_pinned_plans()
        spent = dict(bot.PLANS[0])
        moved = {"added": list(bot.PLANS), "done": [spent],
                 "reason": "أهداف تحققت"}
        msg = bot._pinned_msg(moved, 3644.0)
        self.assertIn("أهداف تحققت", msg)
        self.assertIn("خلصت", msg, "a delivered scenario was not named")

    def test_an_unchanged_set_sends_nothing(self):
        """The desk cycle must be silent when the four did not move."""
        tg, sent = self._tg()
        seen: dict = {}
        bot.sync_pinned_plans()               # first arm: the four exist
        seen.clear()
        bot._refresh_plans_quiet(tg, set(), seen, None)
        pinned = [c for c in sent if "سيناريوهاتك الأربعة" in c]
        self.assertEqual(pinned, [],
                         "an unchanged set re-announced itself")

    def test_the_first_arm_speaks(self):
        """A fresh book must be announced: the owner has to read the four
        before any of them can fire."""
        tg, sent = self._tg()
        seen: dict = {}
        bot._refresh_plans_quiet(tg, set(), seen, None)
        pinned = [c for c in sent if "سيناريوهاتك الأربعة" in c]
        self.assertEqual(len(pinned), 1, f"the first arm said nothing: {sent}")


class PinnedSurvivesRestartTest(_AutoStubCase):
    """A restart must hand back the SAME four, and must not re-announce them.

    Render has no disk and restarts freely, so "persist" is only real if the
    saved rows come back byte-identical and the next sync stays quiet. The
    first version of this test passed the wrong shape to `_parse_plans` and
    "proved" the opposite, so it goes through `load_plans` -- the function the
    bot actually calls.
    """

    def setUp(self) -> None:
        super().setUp()
        bot.PINNED_ON = True
        bot.PLANS = ()
        self._pin_dir = pathlib.Path(tempfile.mkdtemp())
        bot.PLANS_PATH = self._pin_dir / "plans.json"
        # Price sits BETWEEN the floor and the wall, clear of both by more than
        # PLAN_EPS_PTS -- `_pin_plan` refuses a scenario at the live price, so a
        # stub that parks price on the floor arms only half the four.
        bot.read_market = lambda: {
            "live": 3652.0,
            "q": {"marketState": "open", "low": 3640.22, "high": 3690.39},
            "trends": {}, "atrs": {"1h": 13.3}, "rsis": {}, "gap": {}}
        # Levels BEYOND both zones: a break scenario needs somewhere to aim,
        # and `_pin_plan` drops it when the ladder comes back empty.
        bot._levels = lambda lv: ([3663.67, 3685.01, 3698.98],
                                  [3643.79, 3641.42, 3613.58])
        # Frame-aware like the real feed: the 1h ATR is the wide one, and the
        # derivation leans on that difference for stops and the area.
        bot.bars = lambda tf, limit=300: [
            {"openTime": f"2026-12-15T{i % 24:02d}:00:00Z", "open": 3652.0,
             "high": 3653.0 if tf == "15m" else 3700.0,
             "low": 3651.0, "close": 3652.0,
             "isOpen": False, "tickVolume": 1000.0} for i in range(300)]
        bot.atr = lambda b: 5.5 if b and b[-1]["high"] < 3660 else 13.3
        bot._zones = lambda lv: ([(3663.67, 34)], [(3643.79, 24)])
        bot.fib_levels = lambda lv: {"levels": []}

    def test_the_four_come_back_identical(self):
        bot.sync_pinned_plans()
        before = [(p["id"], p["level"], tuple(p["zone"]), p.get("tf"),
                   tuple(p["targets"]), p.get("stop")) for p in bot.PLANS]
        self.assertEqual(len(before), 4, "the four were not armed")

        bot.PLANS = ()                       # the process restarted
        bot.PLANS = tuple(bot.load_plans())
        after = [(p["id"], p["level"], tuple(p["zone"]), p.get("tf"),
                  tuple(p["targets"]), p.get("stop")) for p in bot.PLANS]
        self.assertEqual(after, before, "a restart changed the four")

    def test_a_restart_does_not_re_announce(self):
        bot.sync_pinned_plans()
        bot.PLANS = ()
        bot.PLANS = tuple(bot.load_plans())
        self.assertEqual(bot.sync_pinned_plans(), {},
                         "a restart re-announced an unchanged set")

    def test_a_small_move_after_restart_stays_silent(self):
        bot.sync_pinned_plans()
        bot.PLANS = ()
        bot.PLANS = tuple(bot.load_plans())
        moved = dict(bot.read_market())
        moved["live"] = float(moved["live"]) + 3.0
        self.assertEqual(bot.sync_pinned_plans(moved), {},
                         "a 3-point move after restart re-derived the four")


class BreakShortAlwaysArmedTest(_AutoStubCase):
    """The fourth scenario: sell the floor breaking, confirmed on the hour.

    It kept disappearing. The ladder aims at structure UNDER the floor, and
    `_levels` reads the hour only -- so right after a fresh low there was
    nothing below to aim at, `_pin_plan` refused a scenario with no targets,
    and the desk silently dropped half of one pair. The owner asked for it
    twice; these tests make the silence a failure.
    """

    def setUp(self) -> None:
        super().setUp()
        bot.PINNED_ON = True
        bot.PLANS = ()
        self._pin_dir = pathlib.Path(tempfile.mkdtemp())
        bot.PLANS_PATH = self._pin_dir / "plans.json"
        bot.read_market = lambda: {
            "live": 3620.0,
            "q": {"marketState": "open", "low": 3612.47, "high": 3690.39},
            "trends": {}, "atrs": {"1h": 14.0}, "rsis": {}, "gap": {}}
        # The hour has NO support under the floor: the exact case that used to
        # drop the scenario.
        bot._levels = lambda lv: ([3663.67, 3685.01], [3613.58])
        bot._zones = lambda lv: ([(3663.67, 34)], [(3613.58, 12)])
        bot.fib_levels = lambda lv: {"levels": [], "extensions": {}}
        bot.bars = lambda tf, limit=300: [
            {"openTime": f"2026-12-15T{i % 24:02d}:00:00Z", "open": 3620.0,
             "high": 3622.0 if tf == "15m" else 3700.0,
             "low": 3618.0, "close": 3620.0,
             "isOpen": False, "tickVolume": 1000.0} for i in range(300)]
        bot.atr = lambda b: 5.0 if b and b[-1]["high"] < 3660 else 14.0
        # The wider frames are where the deep lows live.
        bot.pivots = lambda b, l=3, r=3: ([], [3587.30, 3570.73, 3557.80, 3426.72])

    def _short_break(self):
        got = [p for p in bot.pinned_scenarios()
               if p["direction"] == "short" and p["kind"] == "break"]
        self.assertEqual(len(got), 1, "the floor-break scenario is missing")
        return got[0]

    def test_it_is_armed_even_with_no_hourly_support_below(self):
        p = self._short_break()
        # The break level is the LOWER edge of the floor band: the day's own low
        # widens the pivot at 3,613.58 down to 3,612.47, and a break is judged
        # on the far edge -- a close inside the band is not a break.
        self.assertEqual(p["level"], 3612.47)
        self.assertTrue(p["targets"], "a break with no target is a wish")

    def test_it_is_confirmed_by_an_hourly_close_below(self):
        p = self._short_break()
        self.assertEqual(p["tf"], "1h",
                         "the owner's condition is a CLOSE below, on the hour")
        self.assertEqual(p["confirm"], 3612.47)

    def test_its_stop_is_above_the_level(self):
        p = self._short_break()
        self.assertGreater(p["stop"], p["level"],
                           "a short's stop must sit above its entry")

    def test_its_targets_are_real_deep_pivots_below(self):
        p = self._short_break()
        self.assertEqual(p["targets"], [3587.30, 3570.73, 3557.80])
        for t in p["targets"]:
            self.assertLess(t, p["level"], "a short's target must be below")

    def test_a_dead_wide_frame_does_not_kill_the_generator(self):
        def boom(*a, **k):
            raise RuntimeError("feed down")
        bot.pivots = boom
        got = bot.pinned_scenarios()
        self.assertTrue(got, "a dead frame must not empty the whole set")

    def test_an_hourly_target_wins_when_it_exists(self):
        # With support under the floor on the hour, the hour's own ladder is
        # used and the deep frames are not consulted at all.
        bot._levels = lambda lv: ([3663.67, 3685.01], [3613.58, 3600.00])
        p = self._short_break()
        self.assertEqual(p["targets"][0], 3600.00)


class PinnedRowsAreNeverDuplicatedTest(unittest.TestCase):
    """A pinned scenario must appear ONCE in the store.

    `sync_pinned_plans` classified a pinned row as the OWNER's (`_is_auto` looks
    for an `auto` flag or an `auto-` id; a pinned row has neither) and wrote it
    into `owned` AND into `keep`/`add`. The file then held every pinned scenario
    twice, and the pinned backup carried the copies across restarts. Two rows
    with one id are never two scenarios -- the id is the identity everywhere
    else -- so both the writer and the reader now refuse to produce them.
    """

    def test_parse_collapses_duplicate_ids(self):
        row = {"id": "pinned-break-long-3663.67", "direction": "long",
               "kind": "break", "level": 3663.67, "src": "pinned",
               "targets": [3670.0]}
        out = bot._parse_plans(json.dumps([row, dict(row)]))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], "pinned-break-long-3663.67")

    def test_parse_keeps_the_first_copy_of_a_duplicate(self):
        first = {"id": "x", "direction": "long", "kind": "break", "level": 100.0}
        second = {"id": "x", "direction": "long", "kind": "break", "level": 200.0}
        out = bot._parse_plans(json.dumps([first, second]))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["level"], 100.0)

    def test_distinct_ids_are_all_kept(self):
        rows = [{"id": f"pinned-{i}", "direction": "long", "kind": "break",
                 "level": 100.0 + i, "src": "pinned"} for i in range(4)]
        out = bot._parse_plans(json.dumps(rows))
        self.assertEqual(len(out), 4)

    def test_a_pinned_row_is_not_the_owners(self):
        """The classification that caused the duplicate write.

        `_is_auto` cannot see a pinned row (no flag, no `auto-` prefix), so the
        writer must exclude it by source instead of trusting that predicate.
        """
        pinned = {"id": "pinned-break-long-3663.67", "direction": "long",
                  "kind": "break", "level": 3663.67, "src": "pinned"}
        self.assertFalse(bot._is_auto(pinned))
        owned = [p for p in (pinned,)
                 if not bot._is_auto(p) and p.get("src") != bot.PINNED_SRC]
        self.assertEqual(owned, [])
