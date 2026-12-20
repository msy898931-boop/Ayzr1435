import unittest
import unittest.mock

import bot
import chart_img


def _bars(n=120, start=3600.0, step=0.5, vol=1000):
    out = []
    for i in range(n):
        c = start + i * step
        out.append({"openTime": f"2026-12-20T{i % 24:02d}:00:00Z",
                    "open": c - 0.2, "high": c + 1.0, "low": c - 1.0,
                    "close": c, "volume": 0, "tickVolume": vol, "isOpen": False})
    return out


def _gather(**over):
    b15 = _bars(120)
    b1h = _bars(80, start=3600.0, step=1.0)
    g = {
        "m": {}, "live": 3600.0,
        "res": [3620.0, 3640.0], "sup": [3580.0, 3560.0],
        "sell": [(3620.0, 3), (3640.0, 2)], "buy": [(3580.0, 4)],
        "liq_hi": [3630.0], "liq_lo": [3570.0],
        "b15": b15, "b1h": b1h,
        "box": bot.box_read(b15, bot.atr(b15, 14)),
        "atr1h": bot.atr(b1h, 14),
        "plan": None, "no_trade": "السوق مسكّر", "clock": "18:00",
        "account": 200.0,
    }
    g.update(over)
    return g


class ChartImageTest(unittest.TestCase):
    def test_the_png_is_a_real_png(self):
        g = _gather()
        for im in chart_img.build(g):
            self.assertTrue(im["png"].startswith(b"\x89PNG\r\n\x1a\n"),
                            im["name"])
            # Width and height live in IHDR, bytes 16..24.
            import struct
            w, h = struct.unpack(">II", im["png"][16:24])
            self.assertGreater(w, 800)
            self.assertGreater(h, 600)

    def test_no_plan_means_no_trade_picture(self):
        # The desk must never DRAW a trade it would not take. With plan None,
        # only the levels and the tape go out.
        names = [im["name"] for im in chart_img.build(_gather(plan=None))]
        self.assertEqual(names, ["1_zones_1h.png", "2_zoom_15m.png"])

    def test_a_plan_adds_the_third_picture(self):
        p = {"direction": "short", "entry": 3600.0, "stop": 3608.5,
             "target": 3581.3, "rr": 2.2, "risk_usd": 8.5, "risk_pts": 8.5,
             "gain_usd": 18.7,
             "ladder": [{"level": 3593.2, "gain_usd": 6.8, "first": True,
                         "why": "x"},
                        {"level": 3581.3, "gain_usd": 18.7, "why": "x"}]}
        names = [im["name"] for im in chart_img.build(_gather(plan=p))]
        self.assertEqual(names, ["1_zones_1h.png", "2_zoom_15m.png",
                                 "3_trade_plan.png"])

    def test_every_picture_carries_a_caption(self):
        p = {"direction": "short", "entry": 3600.0, "stop": 3608.5,
             "target": 3581.3, "rr": 2.2, "risk_usd": 8.5, "risk_pts": 8.5,
             "gain_usd": 18.7,
             "ladder": [{"level": 3593.2, "gain_usd": 6.8, "first": True,
                         "why": "x"}]}
        for im in chart_img.build(_gather(plan=p)):
            self.assertGreater(len(im["caption"]), 40, im["name"])

    def test_the_captions_are_arabic(self):
        # The owner reads Arabic; the images are English only because the
        # server has no Arabic font. The text beside them must be Arabic.
        for im in chart_img.build(_gather()):
            self.assertRegex(im["caption"], r"[\u0600-\u06FF]")

    def test_the_zone_caption_names_the_same_prices_as_the_picture(self):
        # One band width for both, or the caption would quote a zone the
        # picture does not draw.
        g = _gather()
        half = chart_img.zone_half(g["atr1h"])
        cap = chart_img.build(g)[0]["caption"]
        for price, _t in g["sell"][:3]:
            self.assertIn(f"{price - half:,.0f}", cap)


class BoxReadTest(unittest.TestCase):
    def test_a_tight_range_is_found_and_its_break(self):
        # 20 bars inside 2 points, then a bar that closes 6 points below.
        b = []
        for i in range(20):
            b.append({"open": 3600.0, "high": 3601.0, "low": 3599.0,
                      "close": 3600.0, "tickVolume": 100, "openTime": ""})
        b.append({"open": 3600.0, "high": 3600.0, "low": 3593.0,
                  "close": 3594.0, "tickVolume": 400, "openTime": ""})
        r = bot.box_read(b, atr_val=4.0, min_bars=6, tf_minutes=15)
        self.assertIsNotNone(r)
        self.assertGreaterEqual(r["bars"], 6)
        self.assertLessEqual(r["width"], 1.5 * 4.0)
        self.assertIsNotNone(r["break"])
        self.assertEqual(r["break"]["dir"], "down")
        self.assertGreater(r["break"]["volume_x"], 1.0)

    def test_a_trending_tape_has_no_box(self):
        # Every bar 3 points higher: no run stays inside the band.
        b = [{"open": 3600.0 + i * 3, "high": 3601.0 + i * 3,
              "low": 3599.0 + i * 3, "close": 3600.0 + i * 3,
              "tickVolume": 100, "openTime": ""} for i in range(30)]
        self.assertIsNone(bot.box_read(b, atr_val=1.0, min_bars=6))

    def test_a_dead_atr_returns_nothing(self):
        self.assertIsNone(bot.box_read(_bars(30), atr_val=None))


class ChartsOwnerOnlyTest(unittest.TestCase):
    OWNER = bot.SEED_CHATS[0]
    GUEST = "555000111"

    def _cb(self, chat, data):
        return {"callback_query": {"id": "c1", "data": data,
                                   "message": {"message_id": 9,
                                               "chat": {"id": chat}}}}

    def _submenu_actions(self, chat):
        kb = bot.keyboard_for("menu_map", chat)
        return [b["callback_data"] for r in kb["inline_keyboard"] for b in r]

    def test_the_owner_sees_the_button_and_a_guest_does_not(self):
        self.assertIn("charts", self._submenu_actions(self.OWNER))
        self.assertNotIn("charts", self._submenu_actions(self.GUEST))

    def test_no_owner_only_button_leaks_into_a_submenu(self):
        # The dropdowns were handed out unfiltered: `_menu_rows` hid the
        # owner's switches from the top grid only, so any owner-only button
        # placed in a submenu was SHOWN to every guest. The tap was still
        # refused, but a guest was handed a button that could not work.
        for sub in bot.SUBMENUS:
            guest = [b["callback_data"] for r
                     in bot.keyboard_for(sub, self.GUEST)["inline_keyboard"]
                     for b in r]
            for act in bot.GUEST_HIDDEN_ACTIONS:
                self.assertNotIn(act, guest, f"{act} leaked into {sub}")

    def test_a_guest_tap_sends_no_picture(self):
        tg = unittest.mock.Mock()
        with unittest.mock.patch.object(bot, "charts_send") as cs:
            bot.handle(tg, self._cb(self.GUEST, "charts"),
                       {self.OWNER, self.GUEST})
            cs.assert_not_called()
        sent = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn("للمالك", sent)

    def test_the_owner_tap_sends_the_pictures(self):
        tg = unittest.mock.Mock()
        with unittest.mock.patch.object(bot, "charts_send",
                                        return_value=3) as cs:
            bot.handle(tg, self._cb(self.OWNER, "charts"),
                       {self.OWNER, self.GUEST})
            cs.assert_called_once()
            self.assertEqual(cs.call_args[0][1], self.OWNER)
        sent = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn("3", sent)

    def test_the_typed_words_reach_it(self):
        for t in ("شارت", "الشارتات", "شارتات السوق", "charts"):
            self.assertEqual(bot.action_for(t), "charts")

    def test_a_failed_render_says_so_instead_of_going_silent(self):
        tg = unittest.mock.Mock()
        with unittest.mock.patch.object(bot, "charts_send", return_value=0):
            bot.handle(tg, self._cb(self.OWNER, "charts"), {self.OWNER})
        sent = " ".join(str(c.args[1]) for c in tg.send.call_args_list)
        self.assertIn("ما قدرت", sent)


class ChartsBellTest(unittest.TestCase):
    def test_the_bell_carries_the_charts_to_the_owner_alone(self):
        tg = unittest.mock.Mock()
        tg.send.return_value = True
        st = {"bell_saw_closed": True, "bell_was_open": False,
              "bell_sent": None}
        with unittest.mock.patch.object(bot, "_load_daily", return_value=st), \
             unittest.mock.patch.object(bot, "_save_daily"), \
             unittest.mock.patch.object(bot, "market_open", return_value=True), \
             unittest.mock.patch.object(bot, "open_bell_text",
                                        return_value="🔔 فتح"), \
             unittest.mock.patch.object(bot, "menu_reply_kb",
                                        return_value=None), \
             unittest.mock.patch.object(bot, "charts_send",
                                        return_value=2) as cs:
            bot.maybe_open_bell(tg, {bot.SEED_CHATS[0]})
            cs.assert_called_once()
            self.assertEqual(cs.call_args[0][1], bot._backup_chat())

    def test_no_charts_when_the_bell_did_not_land(self):
        # A bell that never reached him must not spend a minute rendering.
        tg = unittest.mock.Mock()
        tg.send.return_value = False
        st = {"bell_saw_closed": True, "bell_was_open": False,
              "bell_sent": None}
        with unittest.mock.patch.object(bot, "_load_daily", return_value=st), \
             unittest.mock.patch.object(bot, "_save_daily"), \
             unittest.mock.patch.object(bot, "market_open", return_value=True), \
             unittest.mock.patch.object(bot, "open_bell_text",
                                        return_value="🔔 فتح"), \
             unittest.mock.patch.object(bot, "menu_reply_kb",
                                        return_value=None), \
             unittest.mock.patch.object(bot, "charts_send") as cs:
            bot.maybe_open_bell(tg, {bot.SEED_CHATS[0]})
            cs.assert_not_called()

    def test_a_broken_renderer_never_costs_the_bell(self):
        # charts_send swallows its own failures; this pins that it returns 0
        # rather than raising, so the caller's send already happened.
        tg = unittest.mock.Mock()
        with unittest.mock.patch.dict("sys.modules",
                                      {"chart_img": None}):
            self.assertEqual(bot.charts_send(tg, bot.SEED_CHATS[0]), 0)


class BellTitleTest(unittest.TestCase):
    def test_a_closed_market_never_reads_the_market_opened(self):
        # --selftest printed "السوق فتح" above "الحالة: مسكّر" while the market
        # was shut: the title was hardcoded and the state line was computed.
        m = {"live": 3650.0, "q": {"marketState": "closed", "prevClose": 3640.0}}
        out = bot.open_bell_text(m)
        self.assertIn("قبل الافتتاح", out)
        self.assertNotIn("السوق فتح", out)
        self.assertIn("مسكّر", out)

    def test_an_open_market_reads_the_market_opened(self):
        m = {"live": 3650.0, "q": {"marketState": "open", "stale": False, "prevClose": 3640.0}}
        out = bot.open_bell_text(m)
        self.assertIn("السوق فتح", out)
        self.assertIn("مفتوح", out)
