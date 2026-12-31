#!/usr/bin/env python3
"""MarketDesk bot — @Ayzr1324_bot.

One self-contained Telegram bot for the owner and the people he adds: a market
reading, a recommendation, the scenarios and levels, plus a personal trade
journal (daily / weekly / monthly) and the open book. Pure stdlib — no pandas,
no requests — so it runs anywhere Python 3 does.

Data comes from biquote (keyless). Nothing here promises a profit: the reading
is analytical, and every result is reported in R, never dressed up as a call.

Run:  python3 bot.py          (long-polls Telegram and answers buttons)
      python3 bot.py --menu   (publishes the menu once, then exits)
      python3 bot.py --selftest
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from datetime import UTC, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html import unescape as _unescape
from itertools import pairwise
from pathlib import Path

HOME = Path(__file__).resolve().parent
DATA = HOME / "data"
DATA.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA / "journal.db"
# The sticky level pool the live map reads (see _sticky_map). Kept on disk so a
# restart does not lose the levels the owner is watching.
STICKY_PATH = DATA / "levels_seen.json"
ALLOW_PATH = DATA / "allow.json"
# The chats thrown off the bot, persisted. The env seed only names the first
# ones; a removal the owner makes from the chat is written here so it outlives
# a restart (see DENY_CHATS and _load_deny).
DENY_PATH = DATA / "deny.json"
OFFSET_PATH = DATA / "offset.json"
# The owner's gate choice, made from the Telegram panel. Kept on disk AND
# carried in the pinned backup, so it outlives a Render restart.
SETTINGS_PATH = DATA / "settings.json"
TOKEN_PATH = HOME / ".tg_token"

API = "https://api.telegram.org"
BIQUOTE = "https://biquote.io"
UA = "Mozilla/5.0 (compatible; MarketDeskBot/1.0)"
SYMBOL = os.environ.get("DESK_SYMBOL", "XAUUSD")

# The desk's ONE Telegram client, published by start_desk so a surface that is
# not the poller (the web panel's close and amend) can announce on the same
# channel the cards already use. It is a handle, not a second bot: nothing here
# opens a connection, and it stays None until an entry point actually starts a
# desk, so a read-only server or a test announces nothing rather than crashing.
_DESK_TG = None

# On a free host the filesystem is ephemeral, so the journal would die with the
# container. Telegram is the free, permanent store already in reach: the journal
# is uploaded as a document and pinned, and restored from that pin at startup.
# DESK_BACKUP_CHAT overrides the chat; by default it is the first allowed chat.
BACKUP_FILE = "marketdesk-backup.json"
BACKUP_CHAT = os.environ.get("DESK_BACKUP_CHAT", "")
# The owner's own messages (a trade opened, closed, refused, or watched, plus
# the day's record and the account) go to the owner ALONE by default. The market
# ALERTS (a level breaking, the direction flipping, a gate opening, price
# reaching a zone) stay for everyone allowed -- a guest is on the bot for those.
# DESK_OWNER_ONLY=0 restores the old behaviour: everything to everyone allowed.
OWNER_ONLY = os.environ.get("DESK_OWNER_ONLY", "1").strip().lower() not in \
    ("0", "false", "no", "off", "")
PIN_PATH = DATA / "pin.json"
# The investment waiting list. A seat reservation is a name, a phone and which
# product -- NOT a payment, and not a customer record beyond what is needed to
# call the person back. Kept on disk like every other small state, and carried
# in the pinned backup so a Render restart cannot lose a reservation.
SEATS_PATH = DATA / "seats.json"
SEAT_CAP = int(os.environ.get("DESK_SEAT_CAP", "50") or "50")
# The owner's last daily-log date. Persisted so a restart cannot resend a day.
DAILY_PATH = DATA / "daily.json"
# When the heartbeat card last went out. Its OWN file, deliberately: the backup
# loop uploads and re-pins a document whenever daily.json's mtime moves, so
# parking this stamp there would put a journal backup in the owner's chat every
# two hours. The cost of a separate file is one extra card after a restart on a
# host with no disk (Render) -- a card he asked for, not a document he did not.
CARD_PING_PATH = DATA / "card_ping.json"

# The ads the owner runs on the app. A list of {id, text, url, image, active,
# added_at}. Kept on disk AND carried in the pinned backup, for the same reason
# every other small state is: a free Render container has no disk, so an ad the
# owner wrote would vanish on the next restart -- and an ad that disappears
# without a word is worse than one he never placed.
ADS_PATH = DATA / "ads.json"
# The image bytes live beside it, one file per ad. They are NOT in ads.json:
# a phone photo base64'd into a JSON blob that rides a Telegram document would
# make the backup megabytes long and re-upload it on every edit.
ADS_IMG_DIR = DATA / "ads"
ADS_MAX_IMG = 4 * 1024 * 1024        # one photo, not a video
ADS_MAX = 12                          # more than a screenful is not an ad, it is a wall

# The people the bot serves from the start. Anyone else who sends /start is
# added to allow.json when DESK_AUTO_ADD is on -- the bot is private, but adding
# a friend must not need a redeploy.
# The owner is FIRST and must stay first: `_backup_chat()` returns
# SEED_CHATS[0], so the pinned journal lives in his chat and never in a guest's.
# The three friends were restored at the owner's request (2026-11-17) after
# being off the bot; they are seeded here as well as in allow.json so a fresh
# Render boot (no disk) brings them back even if the allow file is gone.
SEED_CHATS = ["933571066", "8545528489", "7556758323", "997487756"]

# Chats the owner has thrown off the bot. A deny list rather than just a missing
# seed, because three separate paths hand access back: the seed list, the allow
# file, and the pinned backup's `allow` array -- restored on every boot, since a
# free Render plan has no disk. Subtracting this set at every read is the only
# way "شيلو" stays true after a restart.
DENY_CHATS = {c.strip() for c in
              os.environ.get("DESK_DENY_CHATS", "").split(",")
              if c.strip()}
# The owner is never deniable, whatever the env says.
DENY_CHATS.discard(SEED_CHATS[0])

# A stranger who messages the bot is refused unless the owner opts in. The old
# default added every newcomer and greeted him with "رح يوصلك كل شي" -- which
# handed the owner's trades to anyone who found the bot.
AUTO_ADD = os.environ.get("DESK_AUTO_ADD", "0").strip().lower() not in \
    ("0", "false", "no", "off", "")

# Who the owner lets see the AYZR engine and receive its scheduled plan. It is
# the OWNER plus anyone he names -- NOT `allow`: the owner asked to give this to
# named friends (Zein @ZeinHasan992, Yousef @Yousefalahmad1) without opening it
# to every subscriber, so this stays a separate, explicit list. DESK_AYZR_CHATS
# adds ids (comma-joined).
AYZR_EXTRA_CHATS = [c.strip() for c in
                    os.environ.get("DESK_AYZR_CHATS",
                                   "997487756,7556758323").split(",")
                    if c.strip()]

# ---- the desk's plan, sized to the owner's account ----------------------
# The owner trades gold with $200 and 0.01 lots. On XAUUSD 1 lot is 100 oz, so
# 0.01 lot moves $1 per $1 of gold -- a stop of 9 points is $9 of risk. Every
# number below is in DOLLARS, which is what the account actually feels; the
# point form (points = dollars / POINT_VALUE) is only for the stop line.
ACCOUNT_USD = float(os.environ.get("DESK_ACCOUNT", "200"))
START_CAPITAL = float(os.environ.get("DESK_START_CAPITAL", str(ACCOUNT_USD)))
LOT = 0.01
POINT_VALUE = LOT * 100.0        # $ per point at this lot
STOP_MIN_USD = 8.0               # the owner's window: lose $8-12 at worst
STOP_MAX_USD = 12.0
TARGET_MIN_USD = 15.0            # ...and take $15-20
TARGET_MAX_USD = 20.0
STOP_PICK_USD = 9.0              # the validated sweet spot; a near level may move it
# THE STOP BEYOND A LEVEL. A stop parked one point behind a support is not a
# stop, it is a donation: the 15m ATR is ~10 points, so any wick reaches it
# before the level is even tested. The buffer past the level is a fraction of
# that frame's own volatility, floored so a dead-quiet hour still clears the
# spread. This changes WHERE the stop sits behind the level, never the $8-12
# window the owner set -- when the structural stop is wider than the window the
# window wins, and the card says so instead of pretending the level protects.
STOP_BUFFER_ATR = 0.25           # 0.25 x ATR(15m) past the level
STOP_BUFFER_MIN_PTS = 1.5        # ...but never less than this, whatever the hour
# The target: risk times this, clamped into the reward window. A 2026 sweep
# (with the LIVE bands, see backtest/bot2026.py) put the whole $18-24 range on
# one plateau -- no single value was clearly best, so this keeps the validated
# 2.2. A WIDER stop, or an ATR-scaled stop, both tested WORSE on the same data.
TARGET_RR = 2.2                  # 9 * 2.2 = $19.8, inside the reward window
MIN_RR = 1.5                     # below this a plan is not worth stating
# THE TARGET LADDER. The owner asked to stop taking a single ~$20 target and
# instead run a LADDER of take-profit rungs, set by the market's own levels:
# 2, 3 or 4 rungs as the levels allow, with the whole ladder capped at this many
# dollars. The first rung is still a valid trade (>= MIN_RR); the rest are the
# runner levels the owner may hold for. Grading stays on the FIRST rung, so the
# desk's record is unchanged -- the ladder is the upside plan, not a new bet.
TARGET_LADDER_ON = os.environ.get("DESK_TARGET_LADDER", "1").strip().lower() not in \
    ("0", "off", "no", "false")
# Five rungs, because the owner asked for "أربعة أو خمسة أهداف": with a $9 stop
# and a $20 first rung, 3R-6R land at $27-54, so the cap has to clear 6R or the
# last rungs can never exist. The cap is what keeps "runner" from meaning
# "fantasy" -- past it, a rung is a different trade, not this one's upside.
TARGET_LADDER_MAX_USD = float(os.environ.get("DESK_TARGET_LADDER_MAX", "70") or "70")
TARGET_LADDER_RUNGS = int(os.environ.get("DESK_TARGET_LADDER_RUNGS", "5") or "5")
# SECURING. After the first rung is banked, the stop moves to the entry, so the
# remainder of the trade cannot lose. The owner asked for it by name: "خلي يشتغل
# عتأمين". It is the difference between a ladder and a lottery -- without it,
# banking one rung and giving the rest back is a worse trade than no ladder.
SECURE_ON = os.environ.get("DESK_SECURE", "1").strip().lower() not in \
    ("0", "off", "no", "false")
# The desk's OWN replay over 2026 (the same year as duka_2026.json, the SAME
# rules the desk trades -- see backtest/bot2026.py, which now READS these
# constants instead of hardcoding them). A STUDY figure, never a live reading:
# the owner's journal is the live truth and is used FIRST when it has closed
# trades. The card labels the source so a backtest number is never mistaken for
# a measured one. Measured 2026-11-13 on the shipped config (ADX 0-50, ATR
# 0.08-0.30%, no-chase gate, $9 stop, $20 target): 796 closed trades, 34.9% win,
# +0.118 R/trade, max drawdown -19R, longest losing run 13. The old 37% / 16 came
# from a replay that used ADX 20-40 / ATR 0.25% -- tighter than the live bands --
# and no no-chase gate, so it measured a different bot. (The live stop is the $9
# pick nudged to $8-12 by the nearest level; the replay fixes it at $9, which
# measured the same to 0.002 R.)
STUDY_WIN_RATE = 0.35            # full-year replay; spread makes the live one lower
STUDY_LOSS_STREAK = 13           # longest run of losers in the corrected replay
SHOW_STUDY = os.environ.get("DESK_SHOW_STUDY", "1").strip().lower() not in \
    ("0", "off", "no", "false")
CONFIRM_FRAMES = 4               # a direction needs this many of 6 frames
STRONG_FRAMES = 5                # ...and this many to allow a SECOND trade
MAX_OPEN = 1                     # one trade at a time (raise to 2 to stack)
# A late entry: the frames agree on a trend but the 15m RSI is already
# stretched AGAINST it (selling into a washed-out tape, or buying into an
# overbought one). Measured on the full 2026 sample this is the WORST bucket to
# enter: shorts taken with 15m RSI < 30 win 33% against 37% for the rest, and
# buys taken with RSI > 70 are the worst buys of all. The desk does NOT block
# these -- the trend trade is still valid and blocking it threw away real
# winners -- but it SAYS SO, the way the owner reads the tape himself. This is
# the RSI level past which the entry is "late"; the caveat names it.
CHASE_RSI = 30.0                 # 15m RSI <= this when selling = a late entry
# The entry must agree with the 15m candle, not just the frame tilt: a long
# taken while price sits UNDER the 15m EMA20 is buying into a falling tape.
# On the owner's own journal this filter allowed every winner (#1-6) and
# blocked every loser (#7-9); the 30m version let a loser through, so the
# filter is pinned to 15m. Set to False to disable and take raw frame tilt.
TREND_FILTER_TF = "15m"          # the frame whose EMA20 the entry must respect
# The quality gate (the "combo" filters), read on the 15m frame. A raw frame
# tilt takes far too many trades (measured on 2026: 2702 trades, 33.9% win,
# -55R drawdown); these four gates cut that to the good ones and lift the win
# rate above 40%. Each gate FAILS OPEN when its reading is missing, so a
# broken feed degrades to the old behaviour instead of silencing the desk.
FILTERS_ON = os.environ.get("DESK_FILTERS", "1").strip().lower() not in \
    ("0", "off", "no", "false")
ADX_MIN, ADX_MAX = 0.0, 50.0     # ride a trend, but not an exhausted one
# The textbook "no trend" line: below 20 the tape is chopping, so a read that
# says "trend strength acceptable" at ADX 13 is wrong. ADX_MIN is a GATE floor
# (0 = always pass), not a trend threshold -- they are different questions, so
# they get different names.
ADX_TREND_MIN = 20.0
# Re-measured 2026-11-13 on the CORRECTED replay (backtest/bot2026.py, the LIVE
# bands + the no-chase gate). Band by band on the short side: ADX 0-15 is the
# one band that loses (-0.03R over 122 trades); every band from 15 up pays, and
# the >50 band is thin. Floor -> 0 still nets the MOST total R (0-50 gives +116R
# against 15-50's +102R and 20-50's +72R) because the extra trades are cheap and
# positive. The floor's "bad band" is small and the extra trades carry it.
# The ATR ceiling is the one that MATTERS, and it interacts with the no-chase
# gate: WITHOUT the gate a wide ceiling nets more total R (0.25% -> +114R, 1.00%
# -> +158R), which is why it was widened; WITH the gate the sign flips (0.25% ->
# +117R, 1.00% -> +91R) and a wide ceiling raises the drawdown. The gate already
# refuses the bad high-volatility entries, so the ceiling need not be as tight.
# Set to 0.30% (owner's call, 2026-11-13): it admits 796 trades for +93.6R at a
# -19R drawdown, against 0.25%'s 661 trades for +116.6R at -16R. The tighter cap
# nets MORE R for LESS drawdown; the owner preferred the extra entries at the
# high-volatility edge (the days the tight cap went silent), accepting the lower
# expectancy. Measured, not asserted: 0.25% -> +0.176 R/trade, 0.30% -> +0.118.
ATR_MIN_PCT, ATR_MAX_PCT = 0.0008, 0.0030   # 0.08%-0.30% of price: alive, calm
RSI_LONG = (35.0, 58.0)          # a long is a pullback, not a chase
RSI_SHORT = (42.0, 65.0)         # the short mirror
# Which gates are live. Default "adx,atr": the two that helped on BOTH the
# futures study and the bot's own 6-frame replay. MACD and RSI sit in the
# validated futures combo but measured redundant-to-harmful here -- the 6-frame
# agreement is already a trend filter, so a second momentum gate only cuts the
# trades that pay (2026: full four-gate combo +32R vs adx+atr alone +71R, and
# RSI alone dragged it to +13R). Add them with DESK_FILTER_GATES=adx,atr,macd,rsi.
FILTER_GATES = {g.strip().lower() for g in os.environ.get(
    "DESK_FILTER_GATES", "adx,atr").split(",") if g.strip()}
DEFAULT_GATES = {"adx", "atr"}
# The entry must agree with the 15m candle, not just the frame tilt. The switch
# that APPLIES TREND_FILTER_TF in plan(); see that constant for the evidence.
TREND_FILTER_ON = os.environ.get("DESK_TREND_FILTER", "1").strip().lower() not in \
    ("0", "off", "no", "false")
# The daily cap: the owner asked for at most TWENTY trades a day (raised from
# ten on 2026-11-16). Counted on trades OPENED today (local session), so a fast
# day cannot turn into a churn of a hundred entries. Set DESK_MAX_TRADES_DAY=0
# to remove the cap.
MAX_TRADES_DAY = int(os.environ.get("DESK_MAX_TRADES_DAY", "20") or "20")
# PLANS-ONLY. The owner's final word on what may open a position: "خلي البوت
# مايتداول غير عسيناريوهاتي يلي حطيتها". So the engine keeps its eyes -- it
# still reads the tape, still builds its cards, still says what it sees -- but it
# no longer TAKES its own signals. The only door into the book is a scenario he
# wrote, fired by the market, taken by `_take_plan`.
#
# It is a switch and not a deletion: `studies`/`plan_check` still answer, and
# the map and the analysis card still read the engine, because those are VIEWS.
# Turning it off (DESK_PLANS_ONLY=0) restores the old desk without a revert.
PLANS_ONLY = os.environ.get("DESK_PLANS_ONLY", "1").strip().lower() not in \
    ("0", "off", "no", "false")
# ALERT-ONLY plans. The owner's latest word: "خلي البوت ينبهني لبقا ياخد صفقات
# بس ينبهني ويقلي اذا السيناريو تحقق شرطو وبفوت انا باخ". So a fired scenario
# ANNOUNCES itself with its own entry/stop/targets and opens NOTHING -- he takes
# the trade by hand if he agrees. The gates, the sizing and the journal stay
# untouched; only the book entry is skipped. DESK_PLANS_ALERT_ONLY=0 restores
# auto-taking without a revert.
PLANS_ALERT_ONLY = os.environ.get("DESK_PLANS_ALERT_ONLY", "1").strip().lower() \
    not in ("0", "off", "no", "false")
# PLAYBOOK-ONLY. The owner's final word on the WHOLE desk: "بدي ياهن يمشو
# بالصفقات والسيناريوهات تبعوت التحليل اليومي الشامل وبس، وباقي الشغلات كلن
# ماعاد بدي ياهن". So the section-11 playbook -- WHEN to buy, WHEN to sell,
# each with its reason and its condition -- is the only thing that arms a
# scenario, and every other stream stands down: the level watches, the confirmed
# break, the watch points, the gate and trend flips, the entry approach, the
# news, the in-trade warnings, the day's record and the open bell.
#
# The DAILY ANALYSIS IS NOT TOUCHED. It is the source, not a consumer: it keeps
# its thirteen sections and keeps going out twice a day, because that read is
# the one thing the owner said is right.
#
# A switch and not a deletion, like PLANS_ONLY: DESK_PLAYBOOK_ONLY=0 restores
# every stream and the old level-scored generator, without a code revert.
PLAYBOOK_ONLY = os.environ.get("DESK_PLAYBOOK_ONLY", "1").strip().lower() not in \
    ("0", "off", "no", "false")
# The grades the desk will ARM. `_trade_brief`'s grade answers "take it?", and
# it is deliberately harsh: C means the frames are against the idea. Section 11
# still PRINTS a C setup with its condition -- that is information -- but arming
# a counter-trend C is exactly how a desk becomes a noise machine, and the owner
# asked for "احترافي وبسيط".
PLAYBOOK_GRADES = ("A", "B")
# PINNED FOUR. The owner's final shape: "هدول بدي ياك تثبتلي ياهن ونمشي عليهن"
# -- four scenarios from two zones (the floor holds / gives way, the ceiling
# holds / gives way), kept as they are until a NEW zone appears or a scenario
# reaches its targets. Everything downstream reads `PINNED_ON` (the desk, the
# map, `_drop_auto`), so it lives here with the other master switches and not
# next to the generator that consumes it.
PINNED_ON = os.environ.get("DESK_PINNED", "1").strip().lower() not in \
    ("0", "off", "no", "false")
PINNED_SRC = "pinned"
# The rest gap: after a trade CLOSES (a win or a loss), the desk waits this many
# minutes before it may open the next one. The owner asked for it once -- a fresh
# signal one second after a stop is usually the SAME move taken again. He has
# since asked for the opposite: "بلا راحة بعد الصفقة". A scenario he armed is a
# decision he already made, so a clock has no business queuing behind it.
# DESK_REST_MINUTES>0 brings a gap back without a code change.
REST_MINUTES = int(os.environ.get("DESK_REST_MINUTES", "0") or "0")
# The no-chase filter: do not SELL into deep oversold (or BUY into deep
# overbought) on the filter frame -- that is entering after the move, at the
# edge of the range, where the retrace is most likely. Measured on 2026 with the
# LIVE bands (see backtest/bot2026.py): it halves the trade count and lifts
# R/trade from +0.071 to +0.082 overall (+0.096 -> +0.108 on the short side) and
# cuts the max drawdown from -40R to -25R. The reading is taken on a CLOSED bar
# only: on the forming bar the same rule measured -0.245 R/trade instead of
# +0.108 (it reads a price that has not happened yet).
NOCHASE_ON = os.environ.get("DESK_NOCHASE", "1").strip().lower() not in \
    ("0", "off", "no", "false")
NOCHASE_RSI = float(os.environ.get("DESK_NOCHASE_RSI", "38") or "38")
NOCHASE_TF = os.environ.get("DESK_NOCHASE_TF", "1h").strip()
NOCHASE_SIDES = {s.strip().lower() for s in os.environ.get(
    "DESK_NOCHASE_SIDES", "both").split(",") if s.strip()}
if "both" in NOCHASE_SIDES or not NOCHASE_SIDES:
    NOCHASE_SIDES = {"short", "long"}
# ENTRY TIMING. "immediate" enters at market the moment the signal fires (the
# desk's historical behaviour). "pullback" places a LIMIT PULLBACK_ATR * ATR(15m)
# back from the signal price -- a short sells HIGHER, a long buys LOWER -- and
# waits PULLBACK_WINDOW bars for the retrace, cancelling if it never comes.
# The owner asked to enter the way he reads the tape (sell the bounce, not the
# middle of the range). The evidence is MIXED and the switch stays OFF:
#   * over the full 2026 year (backtest/entry_timing.py, 796 trades) the pullback
#     lifts R/trade from +0.118 to +0.243 and the gain holds in both halves;
#   * but on the owner's REAL week of 38 trades (backtest/week_compare.py) the
#     immediate entry wins by 13.5R (+12.40R vs -1.13R) -- that week was a
#     strong downtrend, where price never retraced and the limit simply missed
#     9 winners worth +16.5R.
# Month by month the pullback wins 7 of 11 months -- the RANGE ones -- and loses
# the strong-trend ones. It is a RANGE tool, not a universal upgrade, so the
# default is "immediate" and nothing changes until the owner turns it on.
ENTRY_MODE = os.environ.get("DESK_ENTRY_MODE", "immediate").strip().lower()
PULLBACK_ATR = float(os.environ.get("DESK_PULLBACK_ATR", "0.5") or "0.5")
PULLBACK_WINDOW = int(os.environ.get("DESK_PULLBACK_WINDOW", "12") or "12")
PENDING_PATH = DATA / "pending.json"
# The support watch: the desk's own nearest support (from _levels) gets a
# dedicated heads-up -- approaching, bounced, or broken -- so the owner hears
# about the level he cares about, not only when a whole plan appears.
SUPPORT_NEAR_PTS = 6.0           # "approaching" band around the level, points
SUPPORT_BREAK_PTS = 3.0          # a 15m close this far under = broken

# The key levels the desk announces a crossing of, beyond its single latched
# support. Taken from pivot clusters across 15m..1d (refresh when the market
# moves well away from them). A crossing of ANY of these speaks once. 4138 and
# 4108 are the owner's two triggers (breakout / breakdown); the owner can extend
# the set at deploy time with DESK_WATCH_LEVELS=4138,4108,4200,...
# Refreshed 2026-11-11: price fell to ~3987, so the old set (all above 4055) held
# nothing near the price. Added the levels that matter on the way down -- today's
# low 3982.5, the 61.8% fib 3976.5, the nearest real support 3937.5, the 50% fib
# 4009.5 and today's open 4038.5 -- so a break or a bounce at these speaks.
WATCH_LEVELS: tuple[float, ...] = (
    3937.5, 3976.5, 3982.5, 4009.5, 4038.5,
    4055.0, 4070.0, 4084.0, 4096.0, 4108.0,
    4119.0, 4132.0, 4138.0, 4147.0, 4168.0, 4192.0)
_extra = os.environ.get("DESK_WATCH_LEVELS", "").strip()
if _extra:
    WATCH_LEVELS = tuple(sorted(set(WATCH_LEVELS) | {
        float(x) for x in _extra.split(",") if x.strip()}))
LEVEL_BAND = 1.0                 # hysteresis: a crossing needs this much clearance
# How far a LIVE pivot may drift from the price before the watch drops it. The
# frozen set never expires, but live pivots are re-read each cycle; latching
# them within this band keeps a broken level around long enough to speak once.
LIVE_LEVEL_BAND = 25.0           # points; ~2x the 1h ATR on gold
# The owner's WATCH POINTS, each with a MEANING -- the honest replacement for
# the blind crossing watch. A round number is not an event; a level that price
# REJECTS is, and the rejection is a trade. So each point carries its identity:
# a RESISTANCE says "a rejection here is a short"; a SUPPORT says "a break below
# is a short". The desk is short-biased here, so the actions are the ones the
# trend supports -- the crossing watch could only ever say "breakout -> BUY",
# which against a 5-frame downtrend is the worst alert the bot could send. The
# owner sets these with DESK_WATCH_POINTS="3770:R,3780:R,3757:S".
# Format: price:R|S (R = resistance, reject -> short; S = support, break -> short).
def _parse_watch_points(spec: str) -> tuple[tuple[float, str], ...]:
    out = []
    for tok in spec.split(","):
        tok = tok.strip()
        if not tok:
            continue
        try:
            p, kind = tok.split(":")
            out.append((float(p), kind.strip().upper()[:1]))
        except (ValueError, IndexError):
            continue
    return tuple(sorted(out))


WATCH_POINTS_PATH = DATA / "watch_points.json"


def _watch_points_default() -> tuple[tuple[float, str], ...]:
    """No seed. A hard-coded default is a set of points the owner never set,
    and they came back every time his own list was emptied -- the levels 3770/
    3780/3757 were frozen from a 4,100 tape and alerted on a 3,650 one. The
    points are his to name; with none named there is nothing to watch."""
    return _parse_watch_points(os.environ.get("DESK_WATCH_POINTS", "") or "")


def load_watch_points() -> tuple[tuple[float, str], ...]:
    """The owner's watch points: his saved file if present, else the env seed.

    Saved so he can add and drop points by typing in the chat (the whole point
    of the feature); the env seed is only the starting set. The file rides the
    pinned backup, so a Render restart cannot lose a point he added.
    """
    try:
        d = json.loads(WATCH_POINTS_PATH.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            pts = d.get("points")
            if isinstance(pts, list):
                return tuple(sorted((float(p), str(k).upper()[:1])
                                    for p, k in pts
                                    if isinstance(p, (int, float))))
    except (ValueError, OSError):
        pass
    return _watch_points_default()


def save_watch_points(points) -> None:
    try:
        WATCH_POINTS_PATH.write_text(
            json.dumps({"points": [[p, k] for p, k in points]}), encoding="utf-8")
    except OSError:
        pass


WATCH_POINTS: tuple[tuple[float, str], ...] = load_watch_points()
# ── ARMED PLANS ──────────────────────────────────────────────────────────────
# The owner's own scenarios, armed so the desk WATCHES them instead of him
# re-reading a chart every hour: "فيك تخلي البوت ينبها بهـدول السيناريوهات مشان
# نفوت فيهن بس يتحققو". A plan is DATA (a level, a side and a kind) -- never a
# second decision engine. When one fires, the trade is priced by `_sized()`,
# exactly as the confirmed card is, so an armed plan can never quote a trade the
# desk would refuse to size.
#
# Two kinds, because the owner named two different events:
#   break  -- a CONFIRM_TF bar CLOSES past the level (his scenarios 1 and 4).
#             The close is the evidence; a wick through is not.
#   reject -- price WICKS past the level and a bar CLOSES back on the origin
#             side (his scenarios 2 and 3: "فيتل تحت X وارتجاع"). Here the
#             rejection IS the entry.
# A `reject` needs a close BACK and a `break` needs a close THROUGH, so the two
# kinds can never both fire on the same bar -- a plan set stays self-consistent
# even when a level carries one of each.
PLANS_PATH = DATA / "plans.json"
# How far past the level a close must land to count as a break. Defaults to the
# same 3 points the confirmed card uses (CONFIRM_EPS_PTS, defined further down);
# it is spelled as a literal here because that constant is defined later in the
# module and this line runs at import.
PLAN_EPS_PTS = float(os.environ.get("DESK_PLAN_EPS", "3") or "3")
# How far a level may drift before a scenario is "far" rather than "live",
# in 1h ATRs. Beyond this the desk cannot reach it in a session, so it is a
# note and not a scenario. Only ever REPORTED, never acted on by itself.
STALE_ATR = float(os.environ.get("DESK_PLAN_STALE_ATR", "3") or "3")


def _parse_plans(spec: str) -> tuple[dict, ...]:
    """Parse the `DESK_PLANS` seed: a JSON list of plan objects.

    JSON rather than a custom grammar because a plan carries a level, a side, a
    kind, a label, a confidence and a target list -- a delimiter format would be
    unreadable at exactly the moment someone needs to edit it in a dashboard.
    """
    try:
        raw = json.loads(spec)
    except (ValueError, TypeError):
        return ()
    out = []
    for i, p in enumerate(raw if isinstance(raw, list) else []):
        if not isinstance(p, dict):
            continue
        try:
            level = float(p["level"])
        except (KeyError, TypeError, ValueError):
            continue
        direction = str(p.get("direction") or "").strip().lower()
        if direction not in ("long", "short"):
            continue
        kind = str(p.get("kind") or "break").strip().lower()
        if kind not in ("break", "reject"):
            continue
        try:
            targets = [float(x) for x in (p.get("targets") or [])]
        except (TypeError, ValueError):
            targets = []
        out.append({
            "id": str(p.get("id") or f"p{i + 1}"),
            "kind": kind, "level": level, "direction": direction,
            "targets": targets,
            "label": str(p.get("label") or "").strip(),
            "conf": str(p.get("conf") or "").strip(),
            "size": str(p.get("size") or "").strip(),
            "why": str(p.get("why") or "").strip(),
            # An explicit stop is the OWNER's structure, not a price the desk
            # picked: a scenario whose thesis dies at 3,714 must stop at 3,714
            # even though the desk's $8-12 window would clamp it to 9 points.
            # Absent (the normal case) the window still decides.
            **({"stop": float(p["stop"])}
               if p.get("stop") is not None else {}),
            # WHICH generator wrote this row. The source can change under a
            # saved file (the desk moved from level-scored plans to the
            # playbook), and a row from the retired generator is not a scenario
            # the owner has seen in the current analysis -- it must not keep
            # trading just because it was armed yesterday. `_drop_auto` uses
            # this to purge the mismatch.
            **({"src": str(p["src"])} if p.get("src") else {}),
            # A PINNED scenario's own three fields. Without them a reload would
            # silently turn a band back into a single price and a 1h confirm
            # back into the desk's default frame -- the stored scenario would
            # come back as a DIFFERENT, easier trade than the one he read.
            **({"zone": [float(p["zone"][0]), float(p["zone"][1])]}
               if isinstance(p.get("zone"), (list, tuple)) and len(p["zone"]) == 2
               else {}),
            **({"confirm": float(p["confirm"])}
               if p.get("confirm") is not None else {}),
            **({"tf": str(p["tf"])} if p.get("tf") else {}),
            # Provenance survives a reload: a level the desk moved on its own
            # must still say so after a restart, or the owner finds a number he
            # never wrote with nothing to explain it.
            **({"refreshed_from": float(p["refreshed_from"]),
                "refreshed_at": str(p.get("refreshed_at") or "")}
               if p.get("refreshed_from") is not None else {}),
        })
    # The id is a plan's identity everywhere else (`plan_statuses`,
    # `_plan_taken_by`, the refresh writers), so two rows sharing one are always
    # a corrupted store, never two scenarios. The old `owned + keep` write did
    # exactly that to every pinned row, and the duplicates then survived in the
    # pinned backup. Collapsing them here cleans a file, an env seed and a
    # restore alike, and keeps the FIRST copy -- the one that was written first.
    seen: set[str] = set()
    unique: list[dict] = []
    for p in out:
        pid = str(p["id"])
        if pid in seen:
            continue
        seen.add(pid)
        unique.append(p)
    return tuple(unique)


# ON by default: the owner asked for it in his words -- "خلي البوت يقرر بدالي
# ويحط سيناريوهات" and again "خلي السيناريوهات تلقائي للتحديث حسب السوق". The
# desk arms its own scenarios from the levels the market has already proved and
# re-reads them every cycle, so they track the tape instead of going stale.
# DESK_AUTO_PLANS=0 stops it without a code change.
AUTO_PLANS = os.environ.get("DESK_AUTO_PLANS", "1").strip().lower() not in \
    ("0", "false", "no", "off")
# How many scenarios the desk may arm at once. The owner's own plans are never
# counted or evicted -- this cap is only on what the DESK adds.
AUTO_PLANS_MAX = int(os.environ.get("DESK_AUTO_PLANS_MAX", "3") or "3")
# A level earns a scenario only at this strength or better. The scale is
# _level_score's: touches, EMA confluence, volume node, ATR distance.
AUTO_PLANS_MIN_SCORE = float(os.environ.get("DESK_AUTO_PLANS_MIN", "10") or "10")
# How far a level may sit from the price, in 1h ATRs, to still be a scenario.
# Beyond this the desk cannot reach it in a session, so it is a wish, not a
# plan -- the same rule `STALE_ATR` already applies to a plan going stale.
AUTO_PLANS_MAX_ATR = float(os.environ.get("DESK_AUTO_PLANS_MAX_ATR", "2.5") or "2.5")
# The risk a generated scenario may carry, in points. The owner's own money
# window is $8-12 at 0.01 lot, so a scenario that risks $22 is one he cannot
# take without breaking his own rule -- and a plan he cannot execute is noise.
AUTO_PLANS_MAX_RISK = float(
    os.environ.get("DESK_AUTO_PLANS_MAX_RISK", str(STOP_MAX_USD / POINT_VALUE))
    or str(STOP_MAX_USD / POINT_VALUE))
AUTO_PLANS_MIN_RISK = float(
    os.environ.get("DESK_AUTO_PLANS_MIN_RISK", str(STOP_MIN_USD / POINT_VALUE))
    or str(STOP_MIN_USD / POINT_VALUE))
# The furthest a generated rung may sit, in R. `_target_ladder` runs to
# TARGET_LADDER_MAX_USD ($70) because it is the upside plan on a card; an armed
# scenario needs targets a session can reach, or it will never be taken out.
AUTO_PLANS_MAX_R = float(os.environ.get("DESK_AUTO_PLANS_MAX_R", "3.0") or "3.0")
# The prefix every generated plan carries in its id, so the desk can always
# tell its own work from the owner's and never overwrite what he wrote.
# How often the desk may ANNOUNCE a fresh set of its own scenarios. The book
# itself is refreshed every cycle -- that is the point of "تحديث حسب السوق" --
# but on a moving tape the armed set can shift several times an hour, and a
# message per shift is noise, not information. The owner hears about the new
# set on a floor, and reads the live set on the map or with one tap.
AUTO_PLANS_MSG_MIN = float(
    os.environ.get("DESK_AUTO_PLANS_MSG_MIN", "30") or "30")

AUTO_ID_PREFIX = "auto-"


def _is_auto(plan: dict) -> bool:
    """Is this scenario the DESK's own work rather than the owner's?

    The `auto` flag alone is not enough. Plans written by an earlier version of
    the generator carry the `auto-` id prefix but no flag, and the live file
    proved it: six of nine scenarios were generated and every one of them was
    read as the owner's -- so they were counted against his cap, never refreshed,
    and a regeneration would have stacked a second set on top of them. The id is
    the durable fact (it is what the generator writes and what survives a
    round-trip through JSON); the flag is a hint that older rows do not have.
    """
    return bool(plan.get("auto")) or str(plan.get("id", "")).startswith(
        AUTO_ID_PREFIX)


def _drop_auto(plans) -> tuple[dict, ...]:
    """Strip the desk's own scenarios while the generator is switched off.

    With the generator ON this is a no-op: the desk's scenarios are kept and
    refreshed normally. With it OFF (`DESK_AUTO_PLANS=0`) this strips them at
    every ENTRY -- the file, the `DESK_PLANS` seed, and the pinned backup -- not
    just at write time. Deleting them from the file alone is not enough on
    Render: the container has no disk, so every restart re-seeds `plans` from the
    pinned Telegram backup and a write-time-only filter would hand them back.
    """
    if not AUTO_PLANS:
        return tuple(p for p in plans if not _is_auto(p))
    # A generated row is only valid while the generator that wrote it is the one
    # running. The owner never writes an `auto-` id, so an auto row with NO
    # source tag is provably an old generated row -- from before the desk moved
    # to the playbook -- and it names a level the current analysis does not
    # print. Watching it would trade a scenario the owner cannot see on his page,
    # so it is dropped here rather than left armed until the next refresh.
    want = (PINNED_SRC if PINNED_ON
            else "playbook" if PLAYBOOK_ONLY else "levels")
    return tuple(p for p in plans
                 if not _is_auto(p) or p.get("src") == want)


def load_plans() -> tuple[dict, ...]:
    """The armed plans: the saved file if present, else the env seed.

    Saved to disk so a plan the owner adds in the chat survives a restart, and
    carried in the pinned backup so it survives a Render container too -- the
    same durability rule the watch points already follow.

    A file that EXISTS wins even when it holds an empty list: that is the owner
    deleting his scenarios, and falling through to `DESK_PLANS` would resurrect
    the ones he just removed (Render keeps that env var, so it outlived every
    delete he made).
    """
    try:
        d = json.loads(PLANS_PATH.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("plans"), list):
            return _drop_auto(_parse_plans(json.dumps(d["plans"])))
    except (ValueError, OSError):
        pass
    return _drop_auto(_parse_plans(os.environ.get("DESK_PLANS", "") or ""))


def save_plans(plans) -> None:
    try:
        PLANS_PATH.write_text(
            json.dumps({"plans": list(plans)}, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


PLANS: tuple[dict, ...] = load_plans()
# A touch inside this band counts as REACHING the point (gold runs fast, so a
# rejection must fire before price has already turned and left).
WATCH_POINT_NEAR = float(os.environ.get("DESK_WATCH_POINT_NEAR", "1.5") or "1.5")
# The green-light watch: the desk's own entry filter is "a long needs price
# above the 15m EMA20". So rather than hard-code the number 4103 (which the
# EMA moves away from within the hour), watch the EMA itself -- the owner hears
# when the desk's OWN gate opens, not when an arbitrary price is touched.
GATE_ARM_PTS = 1.5               # close this far above/below the EMA = a signal
# In-trade monitoring: an open trade must not be silent between entry and exit.
# These fire ONE message each, per trade, when the price gets close to a
# boundary -- so the owner is warned before the stop, and told before the
# target, without a running commentary on every tick.
NEAR_TARGET_FRAC = 0.25          # within this fraction of the entry->target span
NEAR_STOP_FRAC = 0.30            # within this fraction of the entry->stop span
# The entry-zone heads-up: speak once as price enters this band around one of
# the desk's buy/sell zones, carrying the trade it implies -- the owner asked
# to hear BEFORE an entry, not after. ~0.15% of the price on gold.
ENTRY_NEAR_PTS = float(os.environ.get("DESK_ENTRY_NEAR_PTS", "6") or "6")
# A break is confirmed a hair PAST the level, not at it -- a touch is not a
# break. One constant so every card that names a break quotes the same price.
BREAK_EPS = 0.5
# A break scenario is only worth arming if the trigger is REACHABLE today. After
# a one-way slide the 1h pivot list holds no level near the price, so _levels
# falls back to a swing extreme that can sit 200 points away; quoting a trade
# there is a plan the market cannot reach before the session ends. Measured in
# 1h ATRs so it travels with volatility. A trigger further than this is named
# as a level to watch, never priced as a trade.
SCEN_MAX_ATR = float(os.environ.get("DESK_SCEN_MAX_ATR", "3") or "3")
# THE ENTRY BASIS. The owner's rule, stated three times: the desk may NOT open
# at market in the middle of the range. A trade is only taken when price has
# EARNED it one of two ways --
#   * "retrace": price came back to a level (support for a long, resistance for
#     a short) and the last closed 1h bar REJECTED it -- its close came back on
#     the trend's side of the level;
#   * "break": the last closed 1h bar closed a hair PAST the nearest level
#     (below support for a short, above resistance for a long).
# Anything else -- price parked mid-range -- is a chase, and the desk waits.
# This is the switch that turns the rule on; set DESK_ENTRY_BASIS=0 to fall back
# to the old immediate entry. The band is how close counts as "at the level".
# Widened 6 -> 12 pts (owner's call, 2026-11-16): at 6 the desk missed the
# 3,887.79 wall by 0.79 pts when price bounced to 3,881, so it never sold the
# bounce -- it only ever chased the breakdown, at a worse price and a worse R:R.
ENTRY_BASIS_ON = os.environ.get("DESK_ENTRY_BASIS", "1").strip().lower() not in \
    ("0", "off", "no", "false")
ENTRY_BASIS_PTS = float(os.environ.get("DESK_ENTRY_BASIS_PTS", "12") or "12")
# THE BOUNCE ENTRY. A RETRACE (price came back to a level and the last CLOSED
# 1h bar rejected it) is exempt from the 15m candle filter. A sell-the-bounce
# entry sits ABOVE the 15m EMA20 by construction -- the candle filter was built
# to refuse exactly that -- so without this exemption the desk could only ever
# chase the breakdown, never sell the bounce. The rejected level IS the
# confirmation, the same exemption the wall trade already gets. The owner asked
# to sell the bounce at the resistance (2026-11-16). Set DESK_BOUNCE_ENTRY=0 to
# restore the old veto.
BOUNCE_ENTRY = os.environ.get("DESK_BOUNCE_ENTRY", "1").strip().lower() not in \
    ("0", "off", "no", "false")
# THE BASIS FRAME. Which candle the entry basis reads. The 1h default is stable
# but LATE: the bar only closes an hour after the rejection, by which time the
# price has often run away and the frames have flipped. On 16-11 the owner
# wanted the desk to sell the 3,887.79 wall at 3,881; on 1h the basis was still
# the OLD bar (a break) at that moment, so it stayed a "trend" refusal -- even
# with an unlimited band.
ENTRY_BASIS_TF = os.environ.get("DESK_ENTRY_BASIS_TF", "1h").strip() or "1h"
# THE FAST BASIS, a panel switch. When on, the basis is read on the 15m frame
# instead: a wall rejection is recognised ~45 minutes earlier, so the desk sells
# the bounce (3,881) rather than only the breakdown (3,860). Verified on the
# 16-11 tape -- the 14:30 and 14:45 15m bars both rejected 3,887.79. Off by
# default; the owner turns it on from the panel when he wants the bounce.
FAST_BASIS = os.environ.get("DESK_FAST_BASIS", "0").strip().lower() not in \
    ("0", "off", "no", "false")


def _basis_tf() -> str:
    """The frame the entry basis reads RIGHT NOW (the fast switch picks it)."""
    return "15m" if FAST_BASIS else ENTRY_BASIS_TF


def _basis_ar() -> str:
    """The basis frame in the owner's words, for every card that names it."""
    return "15د" if _basis_tf() == "15m" else "ساعة"


# ---- the owner's gate switches (Telegram panel) -------------------------
# Four entry gates, each with an env default the OWNER can flip from a panel
# only he sees. The choice is saved to disk and carried in the pinned backup,
# so it outlives a Render restart; `apply_settings` rewrites the module
# globals, so a toggle takes effect on the next read with no redeploy.
GATE_KEYS = ("entry_basis", "nochase", "filters", "trend_filter")
# The MASTER switch: stop every unprompted word the bot says. Each alert below
# has its own guard, but they all live ABOVE `desk_is_silenced()` on purpose (a
# level breaking or a headline is a fact, so the owner was meant to keep hearing
# them with auto-trading off). That left the owner no single way to say "stop
# talking to me" -- he had to hunt six switches. This one means it: no level
# alerts, no direction flips, no news, no plan push, no trades announced.
# Defined BEFORE `apply_settings(load_settings())` so a saved panel choice wins.
ALERTS_ON = os.environ.get("DESK_ALERTS", "1").strip().lower() not in \
    ("0", "off", "no", "false")
# The news alert is not an entry gate, so `open_all`/`close_all` must not touch
# it -- but it IS a switch the owner controls from the same panel. It must be
# defined BEFORE `apply_settings(load_settings())` below, or a saved choice
# would be clobbered by this default at import.
NEWS_ALERTS_ON = os.environ.get("DESK_NEWS_ALERTS", "1").strip().lower() not in \
    ("0", "off", "no", "false")
# The pre-event alert is its own switch on the owner's panel. It must be defined
# HERE (before `apply_settings(load_settings())`), or a saved choice would be
# clobbered by this default at import.
NEWS_PREP_ON = os.environ.get("DESK_NEWS_PREP", "1").strip().lower() not in \
    ("0", "off", "no", "false")
# The post-event RESULT alert: when a print the desk prepared for actually
# LANDS, tell the owner the number and what price did with it. The prep card
# could only ever show the CONSENSUS; the calendar carries the ACTUAL, which
# `_cal_parse` used to drop. A result is spoken once per event, and only within
# this window of its scheduled time -- a feed can backfill an old number, and a
# stale "the news landed" alert is worse than none. Its own switch, defined HERE
# like the others so a saved panel choice is not clobbered at import.
CAL_RESULT_ON = os.environ.get("DESK_CAL_RESULT", "1").strip().lower() not in \
    ("0", "off", "no", "false")
# THE CONFIRMED-BREAK ONLY mode. The owner's ask: "خليك تخبرني بس بالإشعارات
# المهمة والمؤكدة" -- he does not want to hear that price came NEAR a level, or
# that a level was pierced intrabar and recovered. He wants the one event that
# survives a bar close: a 15m candle that CLOSED past the level, with the volume
# verdict attached and the trade priced.
#
# This is a MODE, not another filter: it changes what the desk says, never what
# it trades. With it on, the chatter watches (approach, intrabar crossing,
# trend flip, gate) stand down and `confirm_watch` is the only voice on levels.
# Defined HERE, before `apply_settings(load_settings())`, or a saved panel choice
# would be clobbered at import.
CONFIRM_ONLY = os.environ.get("DESK_CONFIRM_ONLY", "0").strip().lower() in \
    ("1", "on", "yes", "true")
# The frame whose CLOSE is the confirmation. 15m is the desk's own filter frame
# (TREND_FILTER_TF) -- the bar it already refuses to trade against -- so a close
# past a level on this frame is the same evidence the plan gate reads. A slower
# frame would be late; a faster one (5m) produced 4x the alerts in the 2026
# replay and half of them re-crossed within the hour.
CONFIRM_TF = os.environ.get("DESK_CONFIRM_TF", "15m").strip()
# How far past the level a close must land to count as a break and not a graze.
# Matches SUPPORT_BREAK_PTS so the confirmed alert and the support watch agree on
# what "broken" means -- two answers to one question is how a bot contradicts
# itself.
CONFIRM_EPS_PTS = float(os.environ.get("DESK_CONFIRM_EPS", "3") or "3")
# The volume verdict: the closing bar's tick volume against the median of the
# last CONFIRM_VOL_LOOKBACK bars on the same frame. >= this multiple is "real",
# below is "suspect" -- the owner's own caveat ("إذا كسر بلا حجم، رح يكون فخ").
# 1.0 = "at or above the typical bar". Deliberately NOT 1.5: gold's volume is
# bursty, and a 1.5x bar is rare enough that the verdict would almost always
# read "suspect" and stop meaning anything.
CONFIRM_VOL_MULT = float(os.environ.get("DESK_CONFIRM_VOL", "1.0") or "1.0")
CONFIRM_VOL_LOOKBACK = int(os.environ.get("DESK_CONFIRM_VOL_LOOKBACK", "20") or "20")
_GATE_VAR = {"entry_basis": "ENTRY_BASIS_ON", "nochase": "NOCHASE_ON",
             "filters": "FILTERS_ON", "trend_filter": "TREND_FILTER_ON",
             "bounce_entry": "BOUNCE_ENTRY",
             "fast_basis": "FAST_BASIS",
             "alerts": "ALERTS_ON", "confirm_only": "CONFIRM_ONLY",
             "news_alerts": "NEWS_ALERTS_ON", "news_prep": "NEWS_PREP_ON",
             "news_result": "CAL_RESULT_ON"}
GATE_LABELS = {"entry_basis": "أساس الدخول (عند مستوى)",
               "nochase": "منع المطاردة",
               "filters": "بوابة الجودة (ADX/ATR)",
               "trend_filter": "فلتر شمعة 15د",
               "bounce_entry": "بيع الارتداد (من المستوى)",
               "fast_basis": "باسيس سريع (فريم 15د)",
               "alerts": "🔔 كل الإشعارات (المفتاح الرئيسي)",
               "confirm_only": "✅ المؤكّد بس (إغلاق شمعة)",
               "news_alerts": "تنبيه الأخبار المهمة",
               "news_prep": "تنبيه التحضير قبل الخبر",
               "news_result": "تنبيه نزول الخبر (النتيجة)"}
# Everything the panel shows and persists. `gate_state` stays GATE_KEYS only so
# `open_all`/`close_all` keep meaning "the entry filters"; the news switches and
# the bounce-entry behaviour are carried alongside but flipped on their own.
PANEL_KEYS = GATE_KEYS + ("alerts", "confirm_only", "news_alerts", "news_prep",
                          "news_result", "bounce_entry", "fast_basis")


def load_settings() -> dict:
    try:
        d = json.loads(SETTINGS_PATH.read_text())
        if isinstance(d, dict):
            return {k: bool(d[k]) for k in PANEL_KEYS if k in d}
    except (ValueError, OSError):
        pass
    return {}


def save_settings(d: dict) -> None:
    try:
        SETTINGS_PATH.write_text(json.dumps(d))
    except OSError:
        pass


def gate_state() -> dict:
    """The ENTRY gates only -- what `open_all`/`close_all` mean."""
    return {k: bool(globals()[_GATE_VAR[k]]) for k in GATE_KEYS}


def panel_state() -> dict:
    """Everything the panel shows: the entry gates AND the news switch."""
    return {k: bool(globals()[_GATE_VAR[k]]) for k in PANEL_KEYS}


def apply_settings(d: dict) -> None:
    for k, v in (d or {}).items():
        if k in _GATE_VAR:
            globals()[_GATE_VAR[k]] = bool(v)


def toggle_gate(key: str) -> dict:
    """Flip one switch (gate or the news alert), save it, return the panel."""
    if key not in _GATE_VAR:
        return panel_state()
    d = panel_state()
    d[key] = not d[key]
    apply_settings(d)
    save_settings(d)
    return d


def apply_panel_action(key: str) -> dict:
    """THE one place a panel button changes state.

    The Telegram panel and the web panel both call this, so a tap means the
    same thing on either surface and neither can drift from the other. An
    unknown key changes nothing -- a stale page cannot invent a switch.
    """
    key = str(key or "")
    if key == "open_all":
        apply_settings({k: True for k in GATE_KEYS})
        save_settings(panel_state())
    elif key == "close_all":
        apply_settings({k: False for k in GATE_KEYS})
        save_settings(panel_state())
    else:
        toggle_gate(key)
    return panel_state()


def panel_items() -> list[dict]:
    """The panel as an ordered list of switches, labels and all.

    Built from `GATE_LABELS`, so the web panel shows the owner the SAME Arabic
    wording as the Telegram card -- one vocabulary, not two.
    """
    st = panel_state()
    order = ["alerts", "confirm_only"] + list(GATE_KEYS) + [
        "news_alerts", "news_prep", "news_result", "bounce_entry", "fast_basis"]
    return [{"key": k, "label": GATE_LABELS[k], "on": bool(st[k])}
            for k in order if k in _GATE_VAR]


def is_owner(chat: str) -> bool:
    """The owner's own chat. `who` and the control panel are his alone."""
    return str(chat) in (SEED_CHATS[0], BACKUP_CHAT)


def may_use_ayzr(chat: str) -> bool:
    """Who may open the AYZR engine and hold its standing button: the owner,
    plus the people he named (AYZR_EXTRA_CHATS).

    Deliberately SEPARATE from is_owner: the owner asked to share the ENGINE
    with one friend, not the control panel, the subscriber roll or his private
    reads. So this opens `ayzr` only; everything else stays is_owner.
    """
    return is_owner(chat) or str(chat) in AYZR_EXTRA_CHATS


apply_settings(load_settings())


# ---- menus --------------------------------------------------------------
# The news layer is INFORMATION ONLY -- see card_news(). The owner edits this
# list by hand; nothing here can open, block or size a trade. The card also
# pulls fresh headlines from Google News (keyless RSS) -- still information
# only, still never a trade input.
#
# Default ON: the service is created via the Render API (inline envVars), so
# render.yaml does NOT apply to it -- a default of "0" silently turned the live
# news off in production. On by default here means it works with no dashboard
# trip. Set DESK_NEWS_LIVE=0 to show only the hand-edited NEWS_ITEMS list.
NEWS_LIVE = os.environ.get("DESK_NEWS_LIVE", "1").strip().lower() in (
    "1", "true", "yes", "on")
# The news card pulls fresh headlines from Google News (keyless RSS). Arabic by
# default -- the owner reads Arabic. Google News is keyed by locale, so both the
# queries AND the feed's language/region are Arabic (ar / SA).
# The queries are chosen for SIGNAL, measured live: "الذهب الفوري" and "مؤشر
# الدولار" returned zero retail-price noise, while "سعر الذهب" (4/10) and
# "الدولار" (3/10) pulled karat-21 shop prices and the Canadian/Australian
# dollar. The Fed's rate path and US inflation are the real gold drivers.
# Override with DESK_NEWS_QUERY, pipe-separated for more than one query.
NEWS_QUERIES: tuple[str, ...] = tuple(
    q.strip() for q in os.environ.get(
        "DESK_NEWS_QUERY",
        "الذهب الفوري|مؤشر الدولار|الفيدرالي الفائدة|التضخم الأميركي").split("|")
    if q.strip())
NEWS_LANG = os.environ.get("DESK_NEWS_LANG", "ar").strip()
NEWS_REGION = os.environ.get("DESK_NEWS_REGION", "SA").strip()
# Headlines that mention gold or the dollar but do not move XAUUSD: a local
# retail gold price (عيار = karat), a different currency (the Canadian/Australian
# dollar, the Egyptian pound), a jewellery shop. Dropped from the live feed so
# the card stays signal. Override with DESK_NEWS_NOISE, pipe-separated.
NEWS_NOISE: tuple[str, ...] = tuple(
    w.strip() for w in os.environ.get(
        "DESK_NEWS_NOISE",
        "عيار|الكندي|الأسترالي|الاسترالي|النيوزلندي|الجنيه|محلات|"
        "أسعار الذهب اليوم|"
        "في مصر|في السعودية|في الإمارات|في الكويت|في قطر|في الأردن|"
        "في سوريا|في لبنان|في العراق|في تركيا|في المغرب").split("|")
    if w.strip())
# What actually moves XAUUSD: gold itself, the dollar, and the Fed/rate/inflation
# path that drives both. A headline must mention ONE of these to be shown --
# Google News' fuzzy search happily returns a Russian stock index or a riyal
# rate card, and a blacklist alone can never enumerate every off-topic topic.
# Override with DESK_NEWS_KEEP, pipe-separated.
NEWS_KEEP: tuple[str, ...] = tuple(
    w.strip() for w in os.environ.get(
        "DESK_NEWS_KEEP",
        "ذهب|gold|xau|أونصة|اونصة|أوقية|اوقية|نفيسة|"
        "دولار|dollar|dxy|"
        "فيدرالي|فدرالي|الاحتياطي|المركزي|fomc|باول|"
        "تضخم|inflation|cpi|"
        "فائدة|عائد|yield").split("|")
    if w.strip())
NEWS_CACHE_S = 300               # reuse a fetch for 5 minutes (feeds are slow)
# The news ALERT: speak, unprompted, when an important headline appears. The
# desk normally speaks only on a change, so "important" must be a real EVENT,
# not commentary -- a Fed official's view, a preview or an outlook is not a
# tradeable event and would turn the alert into a feed. Words that mark a
# preview/opinion veto a headline even when it also names an event.
# Override with DESK_NEWS_EVENT, pipe-separated.
NEWS_EVENT: tuple[str, ...] = tuple(
    w.strip() for w in os.environ.get(
        "DESK_NEWS_EVENT",
        "قرار الفائدة|بيانات التضخم|مؤشر أسعار المستهلك|أسعار المستهلك|"
        "التضخم الأميركي|التضخم الأمريكي|تقرير التضخم|"
        "الوظائف الأميركية|التوظيف الأميركي|البطالة الأميركية|الناتج المحلي|"
        "cpi|fomc|nonfarm|payroll|rate decision")
    .split("|") if w.strip())
NEWS_PREVIEW: tuple[str, ...] = tuple(
    w.strip() for w in os.environ.get(
        "DESK_NEWS_PREVIEW",
        "توقعات|يتوقع|هل |قبيل|ترقب|تحت المجهر|استطلاع|مصير|"
        "يرجّح|يرجح|أفضل|محتمل").split("|")
    if w.strip())
# ATTRIBUTION: a headline that reports what someone SAID (an official's view, a
# speech, an interview) is commentary, not the data itself -- even when it names
# an event. A real print reads "التضخم الأميركي يفاجئ الأسواق"; an opinion reads
# "مسؤول بالفيدرالي: التضخم الأمريكي لا يزال مرتفعًا". The owner asked to hear
# only the event, not every official's view of it. Override with
# DESK_NEWS_ATTRIB, pipe-separated.
NEWS_ATTRIB: tuple[str, ...] = tuple(
    w.strip() for w in os.environ.get(
        "DESK_NEWS_ATTRIB",
        "مسؤول|مسئول|مسؤولين|عضو|أعضاء|تصريح|تصريحات|صرّح|صرح|"
        "أكد|يؤكد|أشار|يشير|حذّر|حذر|شدّد|شدد|يرى|رأى|قال|مقال").split("|")
    if w.strip())
# At most one news alert per this many minutes, so a burst of wire copies of the
# SAME event (a dozen outlets, one CPI print) cannot spam the chat.
NEWS_ALERT_COOLDOWN_S = int(
    os.environ.get("DESK_NEWS_ALERT_COOLDOWN", "3600") or "3600")
# How many recent titles the alert remembers, to tell a new headline from one it
# already saw. The feed caps at ~40, so this covers it whole.
NEWS_SEEN_MAX = int(os.environ.get("DESK_NEWS_SEEN_MAX", "80") or "80")
# ---- the economic calendar (the pre-event prep card) ---------------------
# A calendar is a FACT the owner can prepare around: the time of a print and
# what the market expects. It is NOT a forecast -- nobody knows the number
# before it lands, so the card prepares BOTH directions and says so.
#
# Two keyless sources are understood, because the popular one is unreliable:
#   * TradingView's economic calendar JSON (the default). It answers from a
#     datacenter IP where Forex Factory returns HTTP 429 "Too Many Requests";
#     its `importance` runs 1=high, 0=medium, -1=low.
#   * Forex Factory's weekly JSON, kept as a fallback (`DESK_CAL_SOURCE=ff`).
#     Its `impact` is the word High/Medium/Low.
# `_cal_parse` detects the shape, so either URL works.
CAL_SOURCE = os.environ.get("DESK_CAL_SOURCE", "tv").strip().lower()
CAL_URL = os.environ.get("DESK_CAL_URL", "").strip()
CAL_CACHE_S = int(os.environ.get("DESK_CAL_CACHE", "1800") or "1800")
# Which currencies matter for gold: the dollar above all, then the euro and the
# pound (a big EU/UK print moves the dollar index too). Everything else -- the
# NZD services index, a CNY loan print -- is noise for XAUUSD.
CAL_CURRENCIES = tuple(
    c.strip().upper() for c in os.environ.get(
        "DESK_CAL_CURRENCIES", "USD|EUR|GBP").split("|") if c.strip())
# Impact levels kept, as our own words. "High" alone misses too much (retail
# sales, PPI); "Medium" is where most gold-movers live, and "Low" is dropped.
CAL_IMPACTS = tuple(
    i.strip().title() for i in os.environ.get(
        "DESK_CAL_IMPACTS", "High|Medium").split("|") if i.strip())
# Mechanical releases that are not "news" the owner prepares for: auctions of
# bills/notes/bonds and reserve/asset tallies. They carry a Medium tag on some
# feeds and would otherwise become "the next event" and mute a real one.
CAL_NOISE = tuple(
    w.strip().lower() for w in os.environ.get(
        "DESK_CAL_NOISE",
        "auction|bill|note|bond|reserve assets|settlement").split("|")
    if w.strip())
# The pre-event alert fires ONCE per event per lead window; the card looks this
# far ahead for "the next event". Both in minutes.
CAL_LEAD_MIN = int(os.environ.get("DESK_CAL_LEAD_MIN", "60") or "60")
CAL_LEAD_MIN2 = int(os.environ.get("DESK_CAL_LEAD_MIN2", "15") or "15")
# The post-event result window (the switch CAL_RESULT_ON is defined up top, with
# the other panel switches). A result is only spoken within this many minutes of
# the event's scheduled time.
CAL_RESULT_WINDOW_MIN = int(
    os.environ.get("DESK_CAL_RESULT_WINDOW", "30") or "30")
# How far BACK the calendar window reaches. The result alert needs the feed to
# still carry a print that fired minutes ago (its `actual` only appears once it
# releases), so the window cannot start at "now".
CAL_LOOKBACK_H = int(os.environ.get("DESK_CAL_LOOKBACK_H", "6") or "6")
# The result alert must not read a stale list: with the normal 30-minute cache a
# print could be seen up to half an hour late, past its own result window. This
# shorter age is used only by the result watch -- fresh enough to catch the
# number, long enough that a 2-minute tick does not hammer a rate-limited feed.
CAL_RESULT_CACHE_S = int(
    os.environ.get("DESK_CAL_RESULT_CACHE", "240") or "240")
# The automatic direction alert: tell the owner when the desk's net direction
# flips (up / down / range) without a tap. A cooldown damps a chop at the edge.
TREND_ALERTS = os.environ.get("DESK_TREND_ALERTS", "1").strip().lower() in (
    "1", "true", "yes", "on")
TREND_ALERT_COOLDOWN_S = 20 * 60  # at most one direction alert per 20 minutes
# AYZR's independent PLAN push: section 8 of the independent report reaches the
# owner on its own, no tap. The cadence is tied to the MARKET, not a clock, and
# to what actually matters: a plan goes STALE when the PRICE walks away from the
# levels it was written against -- not when a clock ticks. So the loop re-sends
# when price has moved AYZR_PLAN_MOVE_ATR of a 1h ATR since the last send, with
# a floor (never nag faster than AYZR_PLAN_MIN_MIN) and a ceiling (never go
# silent longer than AYZR_PLAN_MAX_MIN). Measured on 48h of real gold 1h/15m
# bars, 0.5/30/120 gives a median 75 min, 38% of gaps <=45m in fast tape, 30%
# pinned at the 2h ceiling in dead tape -- a plan that tracks the market.
#
# Why not ADX "strength": measured, ADX 25-30 was the QUIETEST band on gold
# (mean 5.0 pts/h forward vs 9.8 below ADX 20), and a high ATR slightly
# PRECEDED smaller moves (corr -0.15) -- the classic range-expansion mean
# reversion. ADX does not predict where price goes next; DISTANCE does, because
# distance is what invalidates a level. 0 turns the push off. It is sent to the
# owner plus the AYZR audience he named (_ayzr_plan_chats), never to `allow`.
#
# DEFAULT IS OFF. The owner asked for it to stop -- "بدي ياك تلغيلي اشعار الخطة
# والاستراتيجية يلي عم يجيني كل شوي" -- and he replaced it with something that
# acts instead of narrating: the armed plans now OPEN a trade (`_take_plan`)
# and the trade card is the only message. A default of "1" would bring the
# every-1-to-2-hours nag back on the next deploy without anyone noticing, which
# is exactly the kind of silent return he asked to be rid of. `DESK_AYZR_PLAN_PUSH=1`
# restores it if he ever wants the plain plan back.
AYZR_PLAN_PUSH = os.environ.get("DESK_AYZR_PLAN_PUSH", "0").strip().lower() in (
    "1", "true", "yes", "on")
AYZR_PLAN_MIN_MIN = int(os.environ.get("DESK_AYZR_PLAN_MIN_MIN", "30") or "30")
AYZR_PLAN_MAX_MIN = int(os.environ.get("DESK_AYZR_PLAN_MAX_MIN", "120") or "120")
AYZR_PLAN_MOVE_ATR = float(os.environ.get("DESK_AYZR_PLAN_MOVE_ATR", "0.5") or "0.5")
# The tick the loop wakes on: it reads the cheap quote each step and only pays
# for the full tape read when a send is due. Named so a test can drive it fast.
AYZR_PLAN_STEP_S = float(os.environ.get("DESK_AYZR_PLAN_STEP_S", "60") or "60")
# THE HEARTBEAT CARD: the owner's six numbers, on a fixed two-hour clock
# ("ارسل بطاقة اليوم كل ساعتين"). Fixed, not price-tied, on purpose: he asked
# for a PULSE, and a pulse that fires when price moves is exactly the plan push
# he retired. It speaks only while the market is open, so a weekend is silent
# instead of two days of identical cards, and it goes to the owner alone
# (`_alert_chats`), never to a guest. DESK_CARD_PING=0 turns it off.
CARD_PING_ON = os.environ.get("DESK_CARD_PING", "1").strip().lower() in (
    "1", "true", "yes", "on")
CARD_PING_MIN = int(os.environ.get("DESK_CARD_PING_MIN", "120") or "120")
CARD_PING_STEP_S = float(os.environ.get("DESK_CARD_PING_STEP_S", "60") or "60")
# The owner's clock: hours to add to UTC when a time is shown (Syria = 3, and
# Syria has had no DST since 2022, so a fixed offset is exact). Set
# DESK_TZ_OFFSET=0 to show GMT.
TZ_OFFSET_H = int(os.environ.get("DESK_TZ_OFFSET", "3") or "3")
TZ_LABEL = os.environ.get("DESK_TZ_LABEL", "بتوقيت سوريا")
# The two hours the full daily read goes out, local time: morning and evening.
# The owner asked for the analysis "للبدو يصير وليلي" -- daybreak and night.
DAILY_AM_HOUR = int(os.environ.get("DESK_DAILY_AM_HOUR", "9") or "9")
DAILY_PM_HOUR = int(os.environ.get("DESK_DAILY_PM_HOUR", "21") or "21")
NEWS_ITEMS: list[tuple[str, str]] = [
    ("🔥", "اليوم: تقرير التضخم الأميركي (CPI) — أهم حدث بالأسبوع"),
    ("⚠️", "الـCPI رح يطلع بلا نسبة سنوية (تداعيات الإغلاق) — رقم مشوّه"),
    ("🦅", "وظائف قوية → احتمال رفع فايدة بكسمبر >65% (سلبي للذهب)"),
    ("📉", "تضخم متوقع يبطئ → ممكن يدعم اختراق 4,200 (إيجابي)"),
]

MENU = [
    [("🔒 تحليل فريق AYZR", "myread")],
    [("🏛️ محرك AYZR المستقل", "ayzr")],
    [("🥈 تحليل الفضة", "silver"), ("🟠 تحليل البتكوين", "bitcoin")],
    [("🧠 قراءتي للسوق", "full")],
    [("🥇 التحليل والتوصية", "menu_analysis")],
    [("🗺️ الخرائط والأخبار", "menu_map")],
    [("📂 الصفقات والسجل", "menu_journal")],
    [("⚙️ إعدادات البوت", "settings")],
    [("👥 المشتركين", "who")],
    [("❓ مساعدة", "help")],
    [("✖ طي القائمة", "collapse")],
]

# The dropdown: each group button opens its own short list, so the top grid is
# a handful of rows instead of twelve. Every leaf is a real card the bot
# serves; "↩️ رجوع" climbs back to the top grid.
SUBMENUS = {
    "menu_analysis": [
        [("📊 تحليل الآن", "analysis"), ("🎯 التوصية", "recommend")],
        [("🥇 التحليل التفصيلي", "report")],
        [("📅 التحليل اليومي الشامل", "day_analysis")],
        [("🧭 شو تعمل هلّق", "action")],
        [("↩️ رجوع", "menu_back")],
    ],
    "menu_map": [
        [("📊 شارتات السوق", "charts")],
        [("🗺️ خريطة المناطق", "map"), ("📰 الأخبار", "news")],
        [("⏰ قبل الخبر", "news_prep"), ("🔔 نتيجة خبر", "news_result")],
        [("🎬 السيناريوهات", "scenarios"), ("🔔 المستويات", "levels")],
        [("🕳 الفجوات السعرية", "gaps")],
        [("🎯 السيناريوهات المسلّحة", "plans")],
        [("↩️ رجوع", "menu_back")],
    ],
    "menu_journal": [
        [("📂 الصفقات المفتوحة", "open"), ("📒 السجل", "journal_menu")],
        [("📊 سجل اليوم", "daily")],
        [("➕ سجّل صفقة", "howto"), ("🔔 دليل التنبيهات", "alerts")],
        [("↩️ رجوع", "menu_back")],
    ],
}

# Buttons only the OWNER sees in the top grid: his private AYZR-team read, the
# control panel and the book of who is on the bot. `ayzr` is separate -- it goes
# to the owner AND the AYZR audience he named (see may_use_ayzr / _menu_rows).
GUEST_HIDDEN_ACTIONS = {"settings", "who", "myread", "charts"}


def _menu_rows(chat: str | None = None) -> list:
    """The top grid a chat may see. Default (no chat) keeps every button, so
    `--menu` and tests that build the grid without a chat are unchanged.

    The owner-only switches (`settings`, `who`, `myread`) are dropped for anyone
    but the owner; `ayzr` is dropped for anyone but the owner and the AYZR
    audience he named (may_use_ayzr).
    """
    owner = chat is None or is_owner(chat)
    ayzr_ok = chat is None or may_use_ayzr(chat)
    rows = []
    for row in MENU:
        kept = []
        for pair in row:
            act = pair[1]
            if act == "ayzr":
                if ayzr_ok:
                    kept.append(pair)
            elif act in GUEST_HIDDEN_ACTIONS:
                if owner:
                    kept.append(pair)
            else:
                kept.append(pair)
        if kept:
            rows.append(kept)
    return rows

def _filtered_rows(rows: list, chat: str | None = None) -> list:
    """A submenu with the buttons this chat may not use removed.

    `_menu_rows` already drops the owner's switches from the TOP grid, but the
    dropdowns were handed out unfiltered -- so an owner-only button placed in a
    submenu (the charts) was shown to every guest, and only the second lock in
    handle() stopped it. Hiding a button a tap will refuse is not security, but
    a refusal a guest never has to meet is better than one he does.
    """
    owner = chat is None or is_owner(chat)
    ayzr_ok = chat is None or may_use_ayzr(chat)
    out = []
    for row in rows:
        kept = []
        for pair in row:
            act = pair[1]
            if act == "ayzr" and not ayzr_ok:
                continue
            if act in GUEST_HIDDEN_ACTIONS and not owner:
                continue
            kept.append(pair)
        if kept:
            out.append(kept)
    return out


# The standing menu button: ONE button pinned at the BOTTOM-LEFT of the screen,
# not inside a card. It is a persistent reply keyboard, so it stays under every
# message; tapping it sends its text, which action_for() routes to the grid.
MENU_BUTTON_TEXT = "☰ القائمة"
# AYZR's independent engine gets its OWN standing button, to the RIGHT of the
# menu button. It is a reply button for the same reason the menu is one: the
# owner asked to reach the independent plan without opening the grid first. The
# button is for the OWNER and the AYZR audience he named -- a reply keyboard is
# per chat, so `menu_reply_kb(chat)` builds it only for them (is_owner(chat)),
# and handle() refuses the tap by word as the second lock, like the inline one.
AYZR_BUTTON_TEXT = "🏛️ محرك AYZR"


def menu_reply_kb(chat: str | None = None) -> dict:
    """The standing reply keyboard, per chat.

    Only the OWNER and the AYZR audience he named gain the AYZR button
    (is_owner); anyone else's keyboard -- and an unknown chat (None, from
    `--menu` or a test) -- keeps just the menu button. Least privilege: the
    button that opens the private engine is never built for a chat we cannot
    prove may see it.
    """
    row = [{"text": MENU_BUTTON_TEXT}]
    if chat is not None and may_use_ayzr(chat):
        row.append({"text": AYZR_BUTTON_TEXT})
    return {"keyboard": [row], "resize_keyboard": True, "is_persistent": True}


JOURNAL_MENU = [
    [("📅 السجل اليومي", "j_day"), ("🗓️ السجل الأسبوعي", "j_week")],
    [("📆 السجل الشهري", "j_month"), ("📋 كل الصفقات", "journal")],
    [("🔭 متابعة المفتوحة", "monitor"), ("🏠 القائمة", "menu")],
]

TEXT_ACTIONS = {
    "/start": "menu", "/menu": "menu", "/help": "help",
    "تحليل": "analysis", "توصية": "recommend", "سيناريو": "scenarios",
    "كامل": "full", "شامل": "full", "كل شي": "full", "التحليل الكامل": "full",
    "تفصيلي": "report", "التحليل التفصيلي": "report", "تقرير": "report",
    "التقرير": "report", "تقرير كامل": "report", "تحليلي": "report",
    "تحليل فريق AYZR": "myread", "فريق AYZR": "myread",
    "محرك AYZR": "ayzr", "المحرك المستقل": "ayzr", "/ayzr": "ayzr",
    "🏛️ محرك AYZR": "ayzr",
    "ayzr": "ayzr", "تحليلي الخاص": "myread", "الخاص": "myread",
    "/myread": "myread", "myread": "myread",
    "سيناريوهات": "scenarios", "مستويات": "levels", "مفتوحة": "open",
    "فجوات": "gaps", "الفجوات": "gaps", "فجوة": "gaps", "الفجوة": "gaps",
    "شارت": "charts", "الشارت": "charts", "شارتات": "charts",
    "الشارتات": "charts", "شارتات السوق": "charts", "charts": "charts",
    "فجوات سعرية": "gaps", "الفجوات السعرية": "gaps", "gaps": "gaps",
    "مسلح": "plans", "المسلحة": "plans", "السيناريوهات المسلحة": "plans",
    "خطط": "plans", "الخطط": "plans",
    "الصفقات": "open", "سجل": "journal_menu", "السجل": "journal_menu",
    "يومي": "j_day", "اليوم": "j_day", "أسبوعي": "j_week", "اسبوعي": "j_week",
    "شهري": "j_month", "الشهر": "j_month", "متابعة": "monitor",
    "سجل اليوم": "daily", "سجل اليوم؟": "daily",
    "/daily": "day_analysis", "تحليل يومي": "day_analysis",
    "التحليل اليومي": "day_analysis", "قراءة اليوم": "day_analysis",
    "اعمل": "action", "تنبيهات": "alerts", "التنبيهات": "alerts", "دليل": "alerts",
    "مساعدة": "help", "قائمة": "menu", "القائمة": "menu", "☰ القائمة": "menu",
    "مين": "who", "المشتركين": "who", "المشتركين؟": "who",
    "قبل الخبر": "news_prep", "تحضير الخبر": "news_prep", "الخبر": "news_prep",
    "نتيجة الخبر": "news_result", "نتيجة": "news_result",
    "آخر خبر": "news_result", "اخر خبر": "news_result",
    "فضة": "silver", "الفضة": "silver", "تحليل الفضة": "silver",
    "/silver": "silver", "silver": "silver", "xagusd": "silver",
    "بتكوين": "bitcoin", "البتكوين": "bitcoin", "تحليل البتكوين": "bitcoin",
    "/bitcoin": "bitcoin", "bitcoin": "bitcoin", "btc": "bitcoin",
    "بيتكوين": "bitcoin", "عملة": "bitcoin",
}
TRADE_VERBS = {"سجل", "سجّل", "صفقة", "/trade", "trade"}
CLOSE_VERBS = {"سكر", "سكّر", "أغلق", "اغلق", "اقفل", "أقفل", "/close", "close"}


# ========================================================================
# small helpers
# ========================================================================
def esc(s) -> str:
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def num(v, dp: int = 2) -> str:
    try:
        return f"{float(v):,.{dp}f}"
    except (TypeError, ValueError):
        return "—"


def _get(url: str, timeout: int = 25, headers: dict | None = None):
    hdr = {"User-Agent": UA}
    if headers:
        hdr.update(headers)
    req = urllib.request.Request(url, headers=hdr)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def token_identity(t: str) -> str:
    """The @username this token reaches, or "" if it reaches no bot.

    This is the difference between a token and a *string that looks like* one:
    a stale TELEGRAM_BOT_TOKEN in the environment is a 35-character value, so a
    truthiness test calls it "ok" while every send 404s. Only a getMe round-trip
    can tell them apart.
    """
    if not t:
        return ""
    try:
        r = _get(f"{API}/bot{t}/getMe", timeout=10)
        return (r.get("result") or {}).get("username", "") or ""
    except Exception:  # noqa: BLE001 - unreachable/HTTP error both mean "no"
        return ""


def token() -> str:
    """The bot token, VALIDATED before use.

    A stale TELEGRAM_BOT_TOKEN once pointed at a different, dead bot and
    silently shadowed the right one: every read looked fine and every send
    404'd. So each candidate is checked with getMe and the first one that
    actually reaches a bot wins, whichever store holds it. The local `.tg_token`
    file is the operator's explicit choice and is tried first.

    If nothing verifies (offline, or every candidate is dead) this falls back to
    the first non-empty candidate rather than returning nothing, so a network
    blip at boot cannot leave the bot tokenless -- `--selftest` reports that
    case as DEAD rather than "ok".
    """
    cands: list[str] = []
    if TOKEN_PATH.exists():
        try:
            cands.append(TOKEN_PATH.read_text().strip())
        except OSError:
            pass
    cands += [os.environ.get("TG_TOKEN", ""),
              os.environ.get("TELEGRAM_BOT_TOKEN", "")]
    cands = [c for c in cands if c]
    for t in cands:
        if token_identity(t):
            return t
    return cands[0] if cands else ""


# ========================================================================
# Telegram client
# ========================================================================
class Telegram:
    def __init__(self, tok: str):
        self.tok = tok

    def call(self, method: str, payload: dict, timeout: int = 25) -> dict:
        url = f"{API}/bot{self.tok}/{method}"
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())

    def send(self, chat, text, markup=None) -> bool:
        text = text[:4000]
        payload = {"chat_id": chat, "text": text, "parse_mode": "HTML",
                   "disable_web_page_preview": True}
        if markup is not None:
            payload["reply_markup"] = markup
        try:
            if bool(self.call("sendMessage", payload).get("ok")):
                return True
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError,
                TimeoutError):
            pass
        # A card must never be LOST to a keyboard the client rejects: if the
        # send failed and a reply keyboard rode along, retry without it. The
        # standing menu button is a convenience, not the message.
        if markup is not None and "keyboard" in markup:
            payload.pop("reply_markup", None)
            try:
                return bool(self.call("sendMessage", payload).get("ok"))
            except (urllib.error.URLError, urllib.error.HTTPError, ValueError,
                    TimeoutError):
                return False
        return False

    def answer(self, cid: str, text: str = "") -> None:
        try:
            self.call("answerCallbackQuery",
                      {"callback_query_id": cid, "text": text[:190]})
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError,
                TimeoutError):
            pass

    def edit_markup(self, chat, message_id, markup) -> bool:
        """Replace a message's inline keyboard in place.

        The collapsible menu needs this: folding the list must remove the
        buttons from the message that carries them, not post a new message
        (which is the spam the desk avoids).
        """
        try:
            return bool(self.call("editMessageReplyMarkup",
                                  {"chat_id": chat, "message_id": message_id,
                                   "reply_markup": markup}).get("ok"))
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError,
                TimeoutError):
            return False

    def edit_text(self, chat, message_id, text, markup=None) -> bool:
        """Replace a message's text and keyboard in place.

        The settings panel toggles live in the message that carries them: a tap
        must flip the ✅/⬜ on that same message, not post a new one.
        """
        payload = {"chat_id": chat, "message_id": message_id, "text": text[:4000],
                   "parse_mode": "HTML", "disable_web_page_preview": True}
        if markup is not None:
            payload["reply_markup"] = markup
        try:
            return bool(self.call("editMessageText", payload).get("ok"))
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError,
                TimeoutError):
            return False

    def updates(self, offset: int | None, timeout: int = 30) -> list[dict]:
        payload: dict = {"timeout": timeout,
                         "allowed_updates": ["callback_query", "message"]}
        if offset is not None:
            payload["offset"] = offset
        try:
            body = self.call("getUpdates", payload, timeout=timeout + 20)
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError,
                TimeoutError):
            return []
        return body.get("result") or []

    def send_document(self, chat, name: str, data: bytes, caption: str = "") -> dict | None:
        """Upload a document. multipart/form-data by hand -- pure stdlib."""
        boundary = "----desk" + uuid.uuid4().hex
        parts: list[bytes] = []

        def field(k: str, v: str) -> None:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                         f'name="{k}"\r\n\r\n{v}\r\n'.encode())

        field("chat_id", str(chat))
        if caption:
            field("caption", caption)
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="document"; filename="{name}"\r\n'
                     "Content-Type: application/octet-stream\r\n\r\n".encode())
        parts.append(data)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(parts)
        req = urllib.request.Request(
            f"{API}/bot{self.tok}/sendDocument", data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read().decode()).get("result")
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError,
                TimeoutError):
            return None

    def send_photo(self, chat, name: str, data: bytes, caption: str = "") -> dict | None:
        """Upload an image. Same hand-rolled multipart as send_document.

        A chart is the one message the desk sends that a phone cannot reflow:
        the caption carries the numbers, the picture carries the levels, and
        neither can be replaced by the other.
        """
        boundary = "----desk" + uuid.uuid4().hex
        parts: list[bytes] = []

        def field(k: str, v: str) -> None:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                         f'name="{k}"\r\n\r\n{v}\r\n'.encode())

        field("chat_id", str(chat))
        if caption:
            field("caption", caption[:1000])
            field("parse_mode", "HTML")
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="photo"; filename="{name}"\r\n'
                     "Content-Type: image/png\r\n\r\n".encode())
        parts.append(data)
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        body = b"".join(parts)
        req = urllib.request.Request(
            f"{API}/bot{self.tok}/sendPhoto", data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return json.loads(r.read().decode()).get("result")
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError,
                TimeoutError):
            return None

    def file_bytes(self, file_id: str) -> bytes | None:
        try:
            info = self.call("getFile", {"file_id": file_id}, timeout=30).get("result") or {}
            path = info.get("file_path")
            if not path:
                return None
            url = f"{API}/file/bot{self.tok}/{path}"
            with urllib.request.urlopen(url, timeout=60) as r:
                return r.read()
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError,
                TimeoutError):
            return None

    def pin(self, chat, message_id: int) -> None:
        try:
            self.call("pinChatMessage",
                      {"chat_id": str(chat), "message_id": message_id,
                       "disable_notification": True})
        except (urllib.error.URLError, urllib.error.HTTPError, ValueError,
                TimeoutError):
            pass


def kb(rows) -> dict:
    return {"inline_keyboard": [[{"text": t, "callback_data": d} for t, d in row]
                                for row in rows]}


def nav(action: str) -> dict | None:
    """The keyboard under a normal card: NONE.

    The menu toggle is no longer an inline button inside the card -- it is the
    standing reply keyboard (menu_reply_kb) pinned at the bottom-left of the
    screen, so it is always reachable and a card carries no buttons of its own.
    A card that IS a list (the journal) or an open trade keeps its own inline
    buttons; those are handled in keyboard_for() before this default.
    """
    return None


def keyboard_for(action: str, chat: str | None = None) -> dict | None:
    if action == "journal_menu":
        return kb(JOURNAL_MENU)
    if action in ("menu", "menu_grid", "menu_back"):
        # The expanded list carries every action, plus a row to fold it back.
        return kb(_menu_rows(chat))
    if action in SUBMENUS:
        return kb(_filtered_rows(SUBMENUS[action], chat))
    if action == "settings":
        return settings_keyboard()
    if action == "open":
        return close_keyboard()      # one close button per open trade
    return nav(action)


def card_markup(action: str, chat: str | None = None) -> dict:
    """The markup for an outgoing card: the card's own inline keyboard when it
    has one, otherwise the standing menu button.

    Attaching the reply keyboard to every button-less card is also what INSTALLS
    it: Telegram shows a reply keyboard the first time a message carries it, and
    it then persists, so the owner gets the bottom-left «القائمة» without a
    separate setup message. An inline grid (menu / journal / close) cannot also
    carry a reply keyboard -- one reply_markup per message -- so those keep their
    inline buttons and the reply keyboard stays from the previous card.
    """
    inline = keyboard_for(action, chat)
    return inline if inline is not None else menu_reply_kb(chat)


# ========================================================================
# biquote — quote and candles
# ========================================================================
def quote() -> dict:
    return _get(f"{BIQUOTE}/api/{SYMBOL}")


# Short-lived candle cache. The map page is served by a ThreadingHTTPServer, so
# two readers can touch this at once: the lock is not optional.
BARS_TTL = 5.0
_BARS_CACHE: dict[str, tuple[float, int, list[dict]]] = {}
_BARS_LOCK = threading.Lock()


def bars(tf: str, limit: int = 300) -> list[dict]:
    # A candle frame is cached for a few seconds because ONE page load reads it
    # many times (a single map read asks for 1h at three different depths), and
    # every read is an HTTPS round-trip: the page went from 24s to ~4s. The key
    # is the FRAME, not (frame, depth) -- the deepest fetch already contains
    # every shorter one, so a request for 150 bars is served from the cached
    # 300 instead of going back to the wire. The TTL stays short on purpose: a
    # closed bar only changes on its own boundary, so a few seconds cannot move
    # a level -- while the QUOTE (the price) is never cached at all.
    now = time.monotonic()
    with _BARS_LOCK:
        hit = _BARS_CACHE.get(tf)
        fresh = hit if hit is not None and now - hit[0] < BARS_TTL else None
        if fresh is not None and fresh[1] >= limit:
            return fresh[2][-limit:]
        depth = max(limit, fresh[1]) if fresh is not None else limit
    b = _get(f"{BIQUOTE}/api/{SYMBOL}/ohlc?interval={tf}&limit={depth}")
    out = sorted((b.get("bars") or []), key=lambda x: x["openTime"])
    with _BARS_LOCK:
        _BARS_CACHE[tf] = (now, depth, out)
    return out[-limit:]


TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800,
              "1h": 3600, "4h": 14400, "1d": 86400}


def closed(b: list[dict], tf: str) -> list[dict]:
    """Drop the bar still forming: its close repaints as the bar fills.

    A filter that reads the live bar is reading the future -- the backtest that
    used it measured +58R, but on the last CLOSED bar the same rule is +25R. The
    decision surfaces read closed bars only; the raw frame tilt (a direction,
    not a level) is left as it was.
    """
    if not b:
        return b
    dur = TF_SECONDS.get(tf)
    if not dur:
        return b
    try:
        last = datetime.fromisoformat(b[-1]["openTime"])
    except (ValueError, KeyError):
        return b
    if (datetime.now(UTC) - last).total_seconds() < dur:
        return b[:-1]
    return b


# ========================================================================
# indicators (pure stdlib)
# ========================================================================
def ema(vals: list[float], n: int):
    if len(vals) < n:
        return None
    k = 2 / (n + 1)
    e = sum(vals[:n]) / n
    for v in vals[n:]:
        e = v * k + e * (1 - k)
    return e


def atr(b: list[dict], n: int = 14):
    if len(b) < n + 1:
        return None
    trs = []
    for i in range(1, len(b)):
        h, low, pc = b[i]["high"], b[i]["low"], b[i - 1]["close"]
        trs.append(max(h - low, abs(h - pc), abs(low - pc)))
    if len(trs) < n:
        return None
    a = sum(trs[:n]) / n
    for t in trs[n:]:
        a = (a * (n - 1) + t) / n
    return a


def rsi(vals: list[float], n: int = 14):
    """Wilder's RSI. >50 momentum up, <50 down; >70 stretched, <30 washed."""
    if len(vals) < n + 1:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = vals[i] - vals[i - 1]
        gains += d if d > 0 else 0.0
        losses += -d if d < 0 else 0.0
    ag, al = gains / n, losses / n
    for i in range(n + 1, len(vals)):
        d = vals[i] - vals[i - 1]
        ag = (ag * (n - 1) + (d if d > 0 else 0.0)) / n
        al = (al * (n - 1) + (-d if d < 0 else 0.0)) / n
    if al == 0:
        return 100.0
    return 100.0 - 100.0 / (1.0 + ag / al)


def ema_series(vals: list[float], n: int) -> list[float | None]:
    """EMA over the whole series, aligned to `vals` (None before it warms up)."""
    out: list[float | None] = [None] * len(vals)
    if len(vals) < n:
        return out
    k = 2 / (n + 1)
    e = sum(vals[:n]) / n
    out[n - 1] = e
    for i in range(n, len(vals)):
        e = vals[i] * k + e * (1 - k)
        out[i] = e
    return out


def macd_hist_series(b: list[dict]) -> list[float | None]:
    """MACD histogram (12/26/9): EMA12 - EMA26, minus its own EMA9 signal."""
    cl = [x["close"] for x in b]
    ef, es = ema_series(cl, 12), ema_series(cl, 26)
    line: list[float | None] = []
    for i in range(len(cl)):
        a, c = ef[i], es[i]
        line.append(None if (a is None or c is None) else a - c)
    sig = ema_series([x if x is not None else 0.0 for x in line], 9)
    hist: list[float | None] = []
    for i in range(len(cl)):
        a, c = line[i], sig[i]
        hist.append(None if (a is None or c is None) else a - c)
    return hist


def adx_series(b: list[dict], n: int = 14) -> list[float | None]:
    """Wilder's ADX: trend STRENGTH 0-100, no direction.

    A gate on this is what keeps the desk out of chop: below ~20 the tape has
    no trend to ride, above ~40 the move is already extended and a pullback
    entry is buying the top.
    """
    if len(b) < 2 * n + 1:
        return [None] * len(b)
    plus, minus, trs = [0.0], [0.0], [0.0]
    for i in range(1, len(b)):
        up = b[i]["high"] - b[i - 1]["high"]
        dn = b[i - 1]["low"] - b[i]["low"]
        plus.append(up if (up > dn and up > 0) else 0.0)
        minus.append(dn if (dn > up and dn > 0) else 0.0)
        h, lo, pc = b[i]["high"], b[i]["low"], b[i - 1]["close"]
        trs.append(max(h - lo, abs(h - pc), abs(lo - pc)))

    def wilder(vals: list[float]) -> list[float | None]:
        out: list[float | None] = [None] * len(vals)
        s = sum(vals[1:n + 1])
        out[n] = s
        for i in range(n + 1, len(vals)):
            s = s - s / n + vals[i]
            out[i] = s
        return out

    atr_w, pdm, mdm = wilder(trs), wilder(plus), wilder(minus)
    dx: list[float | None] = [None] * len(b)
    for i in range(len(b)):
        a, p, m = atr_w[i], pdm[i], mdm[i]
        if a and p is not None and m is not None:
            pdi = 100 * p / a if a else 0.0
            mdi = 100 * m / a if a else 0.0
            dx[i] = 100 * abs(pdi - mdi) / (pdi + mdi) if (pdi + mdi) else 0.0
    out: list[float | None] = [None] * len(b)
    if dx[n] is not None:
        out[n] = dx[n]
        for i in range(n + 1, len(b)):
            prev, cur = out[i - 1], dx[i]
            if cur is None or prev is None:
                continue
            out[i] = (prev * (n - 1) + cur) / n
    return out


def pivots(b: list[dict], left: int = 3, right: int = 3):
    highs, lows = [], []
    for i in range(left, len(b) - right):
        h, low = b[i]["high"], b[i]["low"]
        if all(h >= b[i - j]["high"] for j in range(1, left + 1)) and \
           all(h >= b[i + j]["high"] for j in range(1, right + 1)):
            highs.append(h)
        if all(low <= b[i - j]["low"] for j in range(1, left + 1)) and \
           all(low <= b[i + j]["low"] for j in range(1, right + 1)):
            lows.append(low)
    return highs, lows


def _touches(level: float, b: list[dict], tol: float) -> int:
    """How many bars came within `tol` of `level` -- a level's strength.

    A pivot price is a single bar's extreme; what makes it a LEVEL the owner
    cares about is how often price returned to it. Counting touches on the
    frame the level came from is the honest measure of that.
    """
    n = 0
    for x in b:
        if x["low"] - tol <= level <= x["high"] + tol:
            n += 1
    return n


def trend_from(close: float, e20: float | None,
               e50: float | None) -> int:
    """The frame tilt from the price and its two EMAs -- the desk's ONE
    definition of "up" and "down", so every surface and the study agree.

    A frame is UP while price sits ABOVE both averages, DOWN while it sits
    BELOW both, and NEUTRAL in between. The old rule compared the two averages
    alone, blind to where price actually was: when gold fell 114 points in four
    4h bars the 20-EMA had not caught up, so EMA20 still sat above EMA50 and the
    frame read "up" while price was 50 points under both. Price is the truth; the
    averages only smooth it. Price on one side of both is a trend, between them
    is a transition, and the middle case stays neutral rather than guessing.
    """
    if e20 is None or e50 is None:
        return 0
    if close > e20 and close > e50:
        return 1
    if close < e20 and close < e50:
        return -1
    return 0


def frame_trend(b: list[dict]) -> int:
    closes = [x["close"] for x in b]
    if not closes:
        return 0
    return trend_from(closes[-1], ema(closes, 20), ema(closes, 50))


FRAMES = ("1d", "4h", "1h", "30m", "15m", "5m")
# Arabic labels for the frames, so a report reads in the owner's language.
TF_AR = {"1d": "يومي", "4h": "4س", "1h": "1س", "30m": "30د",
         "15m": "15د", "5m": "5د"}
# A TRADE needs CONFIRM_FRAMES of all six; the reading's lean (which way, in
# which word) is the single rule in _market_bias -- one producer, no per-surface
# threshold, so the card and the map can never call one tape two things.


# ONE pool for every market read, not one per call: a read fans out to seven
# upstream requests, and a burst of presses on a free instance must not turn
# into seven threads each. The bound is also backpressure -- a crowd queues
# here instead of hammering a free feed with parallel reads.
_READ_POOL = ThreadPoolExecutor(max_workers=len(FRAMES) + 2,
                               thread_name_prefix="mktread")


def _frame_stats(tf: str) -> tuple[int, float | None, float | None, list[float]]:
    """One frame's trend, ATR, RSI and closes -- or a neutral row if it is dead.

    Guarded HERE, not at the call site, so a dead frame degrades only its own
    column and never kills the whole read.
    """
    try:
        b = bars(tf, 300)
        c = [x["close"] for x in b]
        return frame_trend(b), atr(b), rsi(c), c
    except Exception:  # noqa: BLE001 - one missing frame must not kill the read
        return 0, None, None, []


def read_market() -> dict:
    """One read of the tape: quote plus every frame's trend, ATR and RSI.

    The quote and the six frames are seven INDEPENDENT reads, so they go out at
    once instead of one after another: measured 3.09s sequential against 0.66s
    concurrent on the same feed. Nothing about the data changes -- every call
    still hits the wire, so the read is as fresh as it ever was; only the
    waiting overlaps. That matters because a surface which must re-read the tape
    (the verify box) was paying the full serial cost on every press.
    """
    q_fut = _READ_POOL.submit(quote)
    frame_futs = {tf: _READ_POOL.submit(_frame_stats, tf) for tf in FRAMES}
    q = q_fut.result()
    stats = {tf: f.result() for tf, f in frame_futs.items()}
    live = float(q.get("mid") or q.get("last") or 0)
    trends, atrs, rsis, gap = {}, {}, {}, {}
    for tf in FRAMES:
        trends[tf], atrs[tf], rsis[tf], c = stats[tf]
        a = atrs[tf]
        e20, e50 = (ema(c, 20), ema(c, 50)) if c else (None, None)
        gap[tf] = (min(abs(live - e20), abs(live - e50)) / a
                   if a and e20 is not None and e50 is not None else None)
    # `gap` = how far price sits from BOTH averages on each frame, in ATRs --
    # the margin behind a trend reading. It is INFORMATIONAL: no decision reads
    # it, it only lets the card say when a 6/6 tilt is actually a hair-trigger
    # (price resting on the averages, so a few points flip the whole read).
    return {"q": q, "live": live, "trends": trends, "atrs": atrs,
            "rsis": rsis, "gap": gap}


def market_open(q: dict) -> bool:
    return (str(q.get("marketState")) == "open") and not q.get("stale")


# ========================================================================
# the reading cards
# ========================================================================
def _trend_dir(trends: dict) -> tuple[int | None, int]:
    """The desk's bias as (direction, agreeing-frames).

    direction is -1 down / +1 up / None when neither side reaches CONFIRM_FRAMES;
    the count is that side's tally. ONE place computes it, so every surface that
    prints the structure line passes the SAME bias -- a card cannot say
    "structure up" while its own trend tally says down.
    """
    up = sum(1 for tf in FRAMES if trends.get(tf) == 1)
    dn = sum(1 for tf in FRAMES if trends.get(tf) == -1)
    if dn >= CONFIRM_FRAMES and dn > up:
        return -1, dn
    if up >= CONFIRM_FRAMES and up > dn:
        return 1, up
    return None, max(up, dn)


def _market_bias(trends: dict) -> tuple[int | None, str, str]:
    """The market's lean -- ONE producer of the direction, the WORD and the mark.

    Every surface that states a lean (the read card's frame line, the daily
    map's "الميل", the report page, the verdict) prints THIS, so no two of them
    can call the same tape two different things. That is the whole point: the
    owner caught the card saying "محتار" while the map said "هابط" on one tape,
    because each had its own threshold. Now there is one rule.

    >=5 of six is a direction; a majority is a lean; a tie is range. The count
    already carries the tape -- a "big frames weigh more" rule is a second
    opinion that only ever drifted from the count, so it is gone.
    """
    up = sum(1 for tf in FRAMES if trends.get(tf) == 1)
    dn = sum(1 for tf in FRAMES if trends.get(tf) == -1)
    if dn >= 5:
        return -1, "هابط", "🔴"
    if up >= 5:
        return 1, "صاعد", "🟢"
    if dn > up:
        return -1, "مائل للهبوط", "🟡"
    if up > dn:
        return 1, "مائل للصعود", "🟡"
    return None, "عرضي", "⚪"


def _structure_read(trend_dir: int | None = None,
                    agree: int | None = None) -> str | None:
    """Higher-highs/higher-lows on 1h, OR None when the tape is unreadable.

    Two conditions, both required: the swings must be rising AND price must
    still sit on the right side of the last one. The old version compared the
    last two pivots only, so after price collapsed 120 points below the last
    swing low it still announced "بنية صاعدة" -- a fact about the past that the
    present had already broken. A structure is only live while price respects it.

    `trend_dir` is the desk's OWN bias (-1 down / +1 up, 0/None unknown) and
    `agree` how many of the six frames share it. When the 1h swings point the
    OTHER way, the line says so and labels them short-term -- otherwise the card
    reads "بنية صاعدة" beside a 6/6 down trend and the owner is left to
    reconcile two opposite sentences himself.
    """
    try:
        bh = bars("1h", 200)
        highs, lows = pivots(bh, 3, 3)
        live = float(bh[-1]["close"])
    except Exception:  # noqa: BLE001 - a missing frame must not kill the card
        return None
    if len(highs) < 2 or len(lows) < 2:
        return None
    hh = highs[-1] > highs[-2]
    hl = lows[-1] > lows[-2]
    lh = highs[-1] < highs[-2]
    ll = lows[-1] < lows[-2]
    if hh and hl and live > lows[-1]:
        text = "البنية (1س): قمم وقيعان صاعدة 🟢"
        if trend_dir == -1:
            n = agree or 0
            return (text + f" — بنية قصيرة المدى، عكس الاتجاه العام "
                    f"({n}/6 فريمات هابطة) ⚠️")
        return text + " (بنية صاعدة)"
    if lh and ll and live < highs[-1]:
        text = "البنية (1س): قمم وقيعان هابطة 🔴"
        if trend_dir == 1:
            n = agree or 0
            return (text + f" — بنية قصيرة المدى، عكس الاتجاه العام "
                    f"({n}/6 فريمات صاعدة) ⚠️")
        return text + " (بنية هابطة)"
    if live < lows[-1]:
        return "البنية (1س): انكسر آخر قاع 🔴 (البنية انهارت لتحت)"
    if live > highs[-1]:
        return "البنية (1س): اخترق آخر قمة 🟢 (البنية انفتحت لفوق)"
    return "البنية (1س): مختلطة ⚪ (بلا بنية واضحة)"


def _levels_with_strength(live: float) -> list[str]:
    """Nearest resistances/supports, each tagged with how often price touched it.

    A pivot price is one bar's extreme; the touch count on the 1h frame is what
    turns it into a level worth watching. Tolerance is a quarter of the 1h ATR,
    so a quiet market does not count noise and a wild one still groups a cluster.
    """
    try:
        b1 = bars("1h", 300)
        tol = max(1.0, (atr(b1) or 1.0) * 0.25)
        res, sup = _levels(live)
    except Exception:  # noqa: BLE001 - a missing frame must not kill the card
        return []
    out = []
    if res:
        out.append("مقاومات: " + " · ".join(
            f"{num(x)} ({_touches(x, b1, tol)} لمسة)" for x in res[:3]))
    if sup:
        out.append("دعوم: " + " · ".join(
            f"{num(x)} ({_touches(x, b1, tol)} لمسة)" for x in sup[:3]))
    return out


def _swing_lines(live: float, seen: set[float],
                 tol: float) -> list[str]:
    """The raw pivot swings per frame, minus any already shown as a level.

    The levels above are the zones the desk trades; these are the bare swing
    highs/lows on the frames the owner watches. Two rules keep this from being
    the levels printed a second time: split by the live price (a raw list prints
    pre-drop lows ABOVE the price, which reads as nonsense), and DROP any swing
    within `tol` of a level already named -- a number shown twice is padding.
    """
    out = []
    for tf, label in (("1h", "1س"), ("30m", "30د"), ("15m", "15د")):
        try:
            hs, ls_ = pivots(bars(tf, 150))
        except Exception:  # noqa: BLE001 - a missing frame must not kill the card
            continue
        tops = sorted(x for x in hs if x > live
                      and not any(abs(x - s) <= tol for s in seen))[:3]
        bots = sorted((x for x in ls_ if x < live
                       and not any(abs(x - s) <= tol for s in seen)),
                      reverse=True)[:3]
        parts = []
        if tops:
            parts.append("قمم فوق: " + " · ".join(num(x) for x in tops))
        if bots:
            parts.append("قيعان تحت: " + " · ".join(num(x) for x in bots))
        if parts:
            out.append(f"  {label} — " + " | ".join(parts))
    return out


def _verdict(m: dict) -> dict:
    """The desk's read of this tape, decided ONCE.

    state is one of closed / hold / enter / wait. The 'شو تعمل' card and the
    analysis card's top line both format from THIS dict, so the desk can never
    tell the owner two different things in the same minute. It calls plan(),
    the same engine the auto-desk trades on -- there is no second opinion here.
    """
    if not market_open(m["q"]):
        return {"state": "closed"}
    op = open_trades()
    if op:
        return {"state": "hold", "trade": op[0], "live": m["live"]}
    pc = plan_check(m)
    p = pc["plan"]
    if p is not None:
        return {"state": "enter", "plan": p}
    trends = m["trends"]
    up = sum(1 for tf in FRAMES if trends.get(tf) == 1)
    dn = sum(1 for tf in FRAMES if trends.get(tf) == -1)
    lean, mark = _market_bias(trends)[1:]
    # plan() is now MY read with no quality gate. A confirmed trend is a trade,
    # so a "wait" here means one of two things: the price is retracing a real
    # leg and has not reached the wall yet, or the frames simply disagree.
    # Carry the wall so the 'شو تعمل' card can name the level it is waiting for.
    # Only when the frames do NOT confirm a direction: once they agree, the
    # entry basis (a rejected level or a confirmed break) is the trigger, and
    # showing the fib wall too would name two different levels for one wait.
    wall = None
    if up < CONFIRM_FRAMES and dn < CONFIRM_FRAMES:
        big = _big_leg(m["live"])
        if big is not None:
            bhi, blo, bdown, pos = big
            span = bhi - blo
            if bdown and 0.25 <= pos <= 0.62:
                wall = blo + span * 0.382
            elif not bdown and 0.38 <= pos <= 0.75:
                wall = bhi - span * 0.382
    return {"state": "wait", "up": up, "dn": dn, "wall": wall,
            "lean": lean, "mark": mark,
            # The engine's OWN reason for standing aside, so the card can name
            # the basis it is waiting for (a rejected level or a confirmed
            # break) instead of a generic "no entry".
            "reason": pc["reason"], "detail": pc["detail"],
            "direction": "long" if up >= CONFIRM_FRAMES else
            ("short" if dn >= CONFIRM_FRAMES else None)}


def _headline(v: dict) -> str:
    """One line: what to do right now, from a verdict dict."""
    st = v["state"]
    if st == "closed":
        return "⛔ السوق مسكّر — ما في شي تعمله"
    if st == "hold":
        t = v["trade"]
        d = "شراء 🟢" if t["direction"] == "long" else "بيع 🔴"
        return f"📂 عندك صفقة مفتوحة #{t['id']} ({d}) — خلّيها تشتغل"
    if st == "enter":
        p = v["plan"]
        d = "شراء" if p["direction"] == "long" else "بيع"
        return (f"🟢 ادخل {d} — دخول {num(p['entry'])} · "
                f"وقف {num(p['stop'])} · هدف {num(p['target'])}")
    if v.get("wall"):
        d = "بيع" if v.get("direction") == "short" else "شراء"
        return f"⏸️ استنى — لمس الجدار {num(v['wall'])} ثم {d}"
    if v.get("reason") == "no_setup":
        return "⏸️ استنى — الاتجاه واضح بس ما في أساس للدخول"
    if v["up"] >= CONFIRM_FRAMES:
        return "⏸️ استنى — الاتجاه صاعد بس ما في دخول مؤكد"
    if v["dn"] >= CONFIRM_FRAMES:
        return "⏸️ استنى — الاتجاه هابط بس ما في دخول مؤكد"
    return f"⏸️ استنى — السوق محتار ({v['up']}ص · {v['dn']}هـ)"


def _verdict_detail(v: dict) -> str:
    """The full sentence behind the headline, for the analysis card's verdict."""
    st = v["state"]
    if st == "closed":
        return "⛔ السوق مسكّر — ما في قراءة حيّة."
    if st == "hold":
        return (f"📂 صفقة مفتوحة #{v['trade']['id']} — أنا بيديرها، "
                "ما بفتح جديدة الآن.")
    if st == "enter":
        p = v["plan"]
        d = "شراء 🟢" if p["direction"] == "long" else "بيع 🔴"
        return (f"✅ صفقة جاهزة — {d} · دخول {num(p['entry'])} · "
                f"وقف {num(p['stop'])} · هدف {num(p['target'])} · "
                f"R:R {p['rr']:.2f}")
    if v.get("wall"):
        d = "بيع" if v.get("direction") == "short" else "شراء"
        return (f"⏸️ السعر بيمشي عكس موجة كبيرة — <b>بستنى يلمس الجدار "
                f"{num(v['wall'])}</b> ثم يغلق 1س {d}، وبعدها أدخل.")
    if v.get("reason") == "no_setup":
        return f"⏸️ {v.get('detail') or 'الاتجاه واضح بس ما في أساس للدخول.'}"
    if v["up"] >= CONFIRM_FRAMES:
        return (f"⏸️ الاتجاه <b>صاعد</b> ({v['up']}/6) — بس السعر لسا ما وصل "
                "لزناد الدخول.")
    if v["dn"] >= CONFIRM_FRAMES:
        return (f"⏸️ الاتجاه <b>هابط</b> ({v['dn']}/6) — بس السعر لسا ما وصل "
                "لزناد الدخول.")
    return (f"⏸️ ما في صفقة — الفريمات ما اتفقت ({v['up']}ص · {v['dn']}هـ). "
            f"الميل: {v['mark']} <b>{v['lean']}</b>")


def card_analysis() -> str:
    """A live, detailed read of the tape -- the deep analysis card.

    Everything here is computed at the instant of the tap from the same engine
    the desk trades on: per-frame trend/RSI/ATR, the EMA20 gate, structure
    (higher-highs/lower-lows), the nearest levels with their touch counts, the
    day range, spread and volatility, and finally the desk's own verdict. It
    never invents a trade -- the verdict section says what the desk would do.
    """
    m = read_market()
    q, live, trends, atrs, rsis = (m["q"], m["live"], m["trends"],
                                   m["atrs"], m["rsis"])
    state = "مفتوح ✅" if market_open(q) else "مسكّر ⛔"
    age = q.get("quoteAgeSeconds")
    age_s = f"{int(age)} ثانية" if isinstance(age, (int, float)) else "—"
    names = {"1d": "يومي", "4h": "4س", "1h": "1س", "30m": "30د",
             "15m": "15د", "5m": "5د"}
    icon = {1: "🟢", -1: "🔴", 0: "⚪"}

    lines = [f"📊 <b>تحليل {SYMBOL}</b> — لحظة الطلب"]
    v = _verdict(m)
    lines.append(f"<b>الخلاصة:</b> {_headline(v)}")
    lines.append("")
    lines.append(f"السعر <b>{num(live)}</b> · السوق {state} · "
                 f"عمر التسعيرة {age_s}")
    if q.get("bid") and q.get("ask"):
        lines.append(f"bid {num(q['bid'])} · ask {num(q['ask'])} · "
                     f"سبريد {num(q.get('spread'))}")
    if q.get("dayDiffPercent") is not None:
        lines.append(f"تغيّر اليوم {q['dayDiffPercent']}%")

    # ---- per frame: trend, RSI, ATR -------------------------------------
    lines.append("")
    lines.append("<b>الفريمات (ميل · RSI · تقلب):</b>")
    for tf in FRAMES:
        r = rsis.get(tf)
        r_txt = f"RSI {r:.0f}" if isinstance(r, (int, float)) else "RSI —"
        a = atrs.get(tf)
        a_txt = f"ATR {a:.1f}" if isinstance(a, (int, float)) else "ATR —"
        lines.append(f"  {names[tf]}: {icon[trends.get(tf,0)]} {r_txt} · {a_txt}")

    # ---- momentum read ---------------------------------------------------
    r15 = rsis.get("15m")
    if isinstance(r15, (int, float)):
        if r15 >= 70:
            mom = "متشبّع شراء — احتمال تصحيح"
        elif r15 >= 55:
            mom = "زخم صاعد"
        elif r15 <= 30:
            mom = "متشبّع بيع — احتمال ارتداد"
        elif r15 <= 45:
            mom = "زخم هابط"
        else:
            mom = "زخم محايد"
        lines.append(f"\nزخم 15د: <b>{mom}</b> (RSI {r15:.0f})")

    # ---- the desk's own gate --------------------------------------------
    try:
        b15f = closed(bars(TREND_FILTER_TF, 300), TREND_FILTER_TF)
        ef = ema([x["close"] for x in b15f], 20)
    except Exception:  # noqa: BLE001
        b15f, ef = [], None
    if ef is not None:
        pos = "فوق ✅" if live > ef else "تحت ⬇️"
        lines.append(f"EMA20 ({names[TREND_FILTER_TF]}): السعر {pos} "
                     f"({num(ef)})")

    # ---- indicators (shown as information, NOT a gate) ------------------
    if FILTERS_ON:
        r = filter_status("long", b15f)["readings"]

        def _fmt(v, dp, suf=""):
            return f"{v:.{dp}f}{suf}" if isinstance(v, (int, float)) else "—"

        adx_v, atr_p, rsi_v, macd_v = (r["adx"], r["atr_pct"],
                                       r["rsi"], r["macd_hist"])
        macd_ico = "📈" if (macd_v or 0) > 0 else "📉"
        lines.append(f"المؤشرات: ADX {_fmt(adx_v, 0)} · "
                     f"ATR {_fmt(atr_p * 100 if atr_p else None, 2, '%')}")
        lines.append(f"  RSI {_fmt(rsi_v, 0)} · MACD hist "
                     f"{_fmt(macd_v, 2)} {macd_ico}")

    # ---- structure: are the swings making higher highs / lower lows? -----
    _tdir, _tagree = _trend_dir(trends)
    struct = _structure_read(_tdir, _tagree)
    if struct:
        lines.append(struct)

    # ---- day range position ---------------------------------------------
    hi, lo = q.get("high"), q.get("low")
    if isinstance(hi, (int, float)) and isinstance(lo, (int, float)) and hi > lo:
        pos = (live - lo) / (hi - lo) * 100
        lines.append(f"نطاق اليوم: {num(lo)}–{num(hi)} · السعر عند "
                     f"<b>{pos:.0f}%</b> منه")

    # ---- levels with strength -------------------------------------------
    lines += _levels_with_strength(live)

    # ---- the analyst's eye: the same tells the map shows, one producer -----
    eye: list[str] = []
    frag = _fragility_note(m)
    if frag:
        eye.append(frag)
    _side = ("short" if _tdir == -1 else ("long" if _tdir == 1 else None))
    div = _divergence_note(_side)
    if div:
        eye.append(div)
    if _side:
        ec = _entry_choice(_side, live, *_levels(live))
        if ec:
            eye.append(ec)
    if eye:
        lines.append("")
        lines.append("<b>👁 عين المحلل:</b>")
        lines += eye

    # ---- verdict: the desk's own conclusion -----------------------------
    lines.append("")
    lines.append("<b>حكمي:</b>")
    lines.append(_verdict_detail(v))
    lines.append("\n<i>قراءة تحليلية لحظية — مو وعد ربح.</i>")
    return "\n".join(lines)


def _levels(live: float) -> tuple[list[float], list[float]]:
    """Nearest resistance levels above and support levels below the price.

    Pivots need `right` bars to confirm, so right after a sharp move the newest
    extreme is not yet a pivot and the side it sits on can come back EMPTY -- a
    fast fall to a fresh low leaves no confirmed support below, and the report
    loses its support section and half its scenarios. So each side falls back to
    the recent window's own extreme (the lowest low below price / highest high
    above it) when no pivot qualifies: a real level the owner is watching, not
    an invented one.
    """
    try:
        b = bars("1h", 300)
    except Exception:  # noqa: BLE001
        return [], []
    highs, lows = pivots(b, 3, 3)
    res = sorted({round(h, 2) for h in highs if h > live})
    sup = sorted({round(l, 2) for l in lows if l < live}, reverse=True)
    win = b[-120:]
    if not sup and win:
        swing_lo = min(x["low"] for x in win)
        if swing_lo < live:
            sup = [round(swing_lo, 2)]
    if not res and win:
        swing_hi = max(x["high"] for x in win)
        if swing_hi > live:
            res = [round(swing_hi, 2)]
    return res, sup


def _live_levels(live: float, n: int = 3) -> tuple[float, ...]:
    """The nearest pivots above and below the live price, from the desk's own
    _levels(). WATCH_LEVELS is a FROZEN set pinned when price sat near 4100; as
    the market travels those levels drift far away and the ones that matter now
    (the nearest support and resistance) are not in it at all. These travel with
    the price, so the crossing watch always covers the levels that matter now.
    """
    try:
        res, sup = _levels(live)
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return ()
    return tuple(round(x, 2) for x in (res[:n] + sup[:n]))


def card_levels() -> str:
    m = read_market()
    live = m["live"]
    res, sup = _levels(live)
    if not res and not sup:
        return "🔔 ما قدرت أقرأ المستويات الآن."
    lines = [f"🔔 <b>المستويات</b> — {SYMBOL}",
             f"السعر الحالي <b>{num(live)}</b>", "", "<b>مقاومات (فوق):</b>"]
    lines += [f"  🔺 {num(x)}" for x in res[:4]] or ["  —"]
    lines.append("<b>دعوم (تحت):</b>")
    lines += [f"  🔻 {num(x)}" for x in sup[:4]] or ["  —"]
    lines.append("\n<i>مستويات من قمم/قيعان سابقة على فريم الساعة.</i>")
    return "\n".join(lines)


def card_gaps() -> str:
    """The fair value gaps as a Telegram card -- the same list the page prints.

    Reads `gaps()` once and formats with `gap_lines()`, the one producer both
    surfaces use, so the card and the map cannot describe a band differently.
    """
    try:
        m = read_market()
    except Exception:  # noqa: BLE001
        return "🔔 ما قدرت أقرأ السوق الآن — جرّب بعد شوي."
    live = m.get("live") or 0
    if live <= 0:
        return "🔔 ما في سعر حقيقي الآن — الفجوات بتحتاج سعر حي."
    found = gaps(live)
    lines = [f"🕳 <b>الفجوات السعرية</b> — {SYMBOL}",
             f"السعر الحالي <b>{num(live)}</b>", ""]
    lines += gap_lines(found, limit=8)
    if found:
        above = [g for g in found if g["above"]]
        below = [g for g in found if not g["above"] and not g.get("inside")]
        lines.append("")
        if above:
            lines.append(f"🔺 أقرب فجوة فوقك: <b>{num(above[0]['lo'])}</b> "
                         f"({above[0]['tf']})")
        if below:
            lines.append(f"🔻 أقرب فجوة تحتك: <b>{num(below[0]['hi'])}</b> "
                         f"({below[0]['tf']})")
    # The disclaimer is unconditional: an empty list is also a reading the owner
    # may act on ("ما في فجوات" is not "ادخل"), so it must carry the same
    # warning as a full one.
    lines += ["",
              ("<i>الفجوة منطقة سعرية مش متوازنة — السعر بيرجع كثير يملّيها. "
               "مش أمر دخول.</i>")]
    return "\n".join(lines)


def _break_levels(res: list[float],
                  sup: list[float]) -> tuple[float | None, float | None]:
    """The price that CONFIRMS a break, both directions, from one rule.

    A break is a hair past the level (BREAK_EPS), not a touch. Every card that
    names a break reads this, so the bot cannot quote two different break prices
    for the same level -- the owner caught the read card breaking the day's low
    while the scenario card broke the pivot, two numbers for one idea.
    """
    down = round(sup[0] - BREAK_EPS, 2) if sup else None
    up = round(res[0] + BREAK_EPS, 2) if res else None
    return down, up


def _scen_reach(live: float, trig: float | None, atr_1h: float | None) -> float | None:
    """How many 1h ATRs the trigger sits away from the price, or None.

    None means "do not judge": a missing price, a missing trigger or a missing
    ATR must leave the card behaving exactly as it did before this guard.
    """
    if not trig or not live or not atr_1h or atr_1h <= 0:
        return None
    return abs(trig - live) / atr_1h


def _scen_is_reachable(live: float, trig: float | None,
                       atr_1h: float | None) -> bool:
    """True when a break trigger is close enough to be a plan, not a wish."""
    reach = _scen_reach(live, trig, atr_1h)
    return reach is None or reach <= SCEN_MAX_ATR


def _scen_far_note(live: float, trig: float, atr_1h: float | None) -> str:
    """The honest line for a level too far to trade off today."""
    reach = _scen_reach(live, trig, atr_1h)
    dist = abs(trig - live)
    if reach is None:
        return (f"  — <b>{num(trig)}</b> بعيد {dist:.0f} نقطة — "
                "مستوى للمراقبة، مش صفقة اليوم.")
    return (f"  — <b>{num(trig)}</b> بعيد {dist:.0f} نقطة "
            f"({reach:.1f}× تقلّب الساعة) — مستوى للمراقبة، مش صفقة اليوم.")


def card_scenarios() -> str:
    """The two conditional trades, priced by the desk's own rules.

    A scenario is a plan with a trigger instead of a market entry, so it is
    sized by the same _sized() the live plan uses: risk in the owner's $8-10
    window, target a fixed multiple of it. The trigger is a hair past the level
    (a break, not a touch), and the level is passed to _sized() so a level close
    enough to matter can tighten the stop.
    """
    m = read_market()
    live = m["live"]
    res, sup = _levels(live)
    dn_trig, up_trig = _break_levels(res, sup)
    atr_1h = (m.get("atrs") or {}).get("1h")
    lines = [f"🎬 <b>السيناريوهات</b> — {SYMBOL}",
             f"السعر <b>{num(live)}</b>", ""]
    if not res and not sup:
        lines.append("ما قدرت أقرأ المستويات الآن.")
        return "\n".join(lines)
    if up_trig is not None:
        if not _scen_is_reachable(live, up_trig, atr_1h):
            lines.append(_scen_far_note(live, up_trig, atr_1h))
            lines.append("")
        else:
            p = _sized(up_trig, "long", res[0])
            nxt = f" · المقاومة التالية {num(res[1])}" if len(res) > 1 else ""
            lad = _ladder_line("long", up_trig, p["stop"], res, sup, p["gain_usd"])
            lines += ["<b>🟢 سيناريو صعود</b>",
                      f"  المشغّل: اختراق <b>{num(up_trig)}</b> "
                      f"(+{up_trig - live:.1f} نقطة){nxt}",
                      f"  الوقف: {num(p['stop'])} · الهدف: {num(p['target'])}",
                      f"  R:R ≈ {p['rr']:.2f} (مخاطرة ${p['risk_usd']:.0f})", ""]
            if lad:
                lines.insert(len(lines) - 1, f"  🎯 سلّم الأهداف: {lad}")
    if dn_trig is not None:
        if not _scen_is_reachable(live, dn_trig, atr_1h):
            lines.append(_scen_far_note(live, dn_trig, atr_1h))
            lines.append("")
        else:
            p = _sized(dn_trig, "short", sup[0])
            nxt = f" · الدعم التالي {num(sup[1])}" if len(sup) > 1 else ""
            lad = _ladder_line("short", dn_trig, p["stop"], res, sup, p["gain_usd"])
            lines += ["<b>🔴 سيناريو هبوط</b>",
                      f"  المشغّل: كسر <b>{num(dn_trig)}</b> "
                      f"(−{live - dn_trig:.1f} نقطة){nxt}",
                      f"  الوقف: {num(p['stop'])} · الهدف: {num(p['target'])}",
                      f"  R:R ≈ {p['rr']:.2f} (مخاطرة ${p['risk_usd']:.0f})", ""]
            if lad:
                lines.insert(len(lines) - 1, f"  🎯 سلّم الأهداف: {lad}")
    lines.append("<i>سيناريوهات مشروطة — ما تنفّذ إلا لما يتحقق المشغّل. "
                 f"الوقف والهدف من قواعدي (مخاطرة ${STOP_MIN_USD:.0f}-"
                 f"${STOP_MAX_USD:.0f}، R:R {TARGET_RR}).</i>")
    # A third, honest case: when the trend is absent the desk's own gate says
    # "no trade" -- say so, and give the range instead of a fake breakout.
    try:
        b15 = closed(bars("15m", 300), "15m")
        adx_v = adx_series(b15)[-1] if b15 else None
    except Exception:  # noqa: BLE001
        adx_v = None
    if isinstance(adx_v, (int, float)) and adx_v < ADX_MIN:
        lines.append("")
        lines.append("<b>⚪ سيناريو عرضي (بلا ترند)</b>")
        if res and sup:
            lines.append(f"  النطاق: {num(sup[0])} ↔ {num(res[0])} "
                         f"(ADX {adx_v:.0f} — بلا ترند)")
            lines.append("  اللعب: اشترِ عند الدعم إذا صمد · بِع عند المقاومة إذا رفض")
            lines.append("  <i>ما باخد صفقة ترند لما ADX تحت 20.</i>")
    # The headlines, tied to the direction the TAPE leans (the frame count) --
    # context, not a call. Never the distance to the nearest level: that flipped
    # the wording to "against you" on a 6/6 down tape, contradicting the map.
    lean_dir = _trend_side(m)
    nl = _news_context(lean_dir)
    if nl:
        lines.append("")
        lines.append(nl)
    # The same eye the map carries: the hair-trigger tell and the momentum
    # divergence, so the bot does not read the tape linearly when the map flags
    # it as fragile. Facts from one engine, never a change to the scenarios.
    eye: list[str] = []
    frag = _fragility_note(m)
    if frag:
        eye.append(frag)
    div = _divergence_note(lean_dir)
    if div:
        eye.append(div)
    if eye:
        lines.append("")
        lines += eye
    return "\n".join(lines)


def _zones(live: float) -> tuple[list[tuple[float, int]], list[tuple[float, int]]]:
    """Cluster the 1h pivots into zones, split by the live price.

    A zone is a price where several pivots landed close together (within a
    quarter of the 1h ATR) -- the same price, seen more than once, is what makes
    it worth naming. Returns (sell_zones_above, buy_zones_below), each a list of
    (centre_price, touch_count), nearest first.
    """
    try:
        b = bars("1h", 300)
    except Exception:  # noqa: BLE001 - a missing frame must not kill the card
        return [], []
    highs, lows = pivots(b, 3, 3)
    tol = max(1.0, (atr(b) or 1.0) * 0.25)
    pts = sorted(highs + lows)
    zones: list[list[float]] = []
    for p in pts:
        if zones and p - zones[-1][-1] <= tol:
            zones[-1].append(p)
        else:
            zones.append([p])
    out = []
    for z in zones:
        if len(z) < 2:                       # a single touch is not a zone
            continue
        out.append((sum(z) / len(z), len(z)))
    sell = sorted([z for z in out if z[0] > live])
    buy = sorted([z for z in out if z[0] < live], reverse=True)
    return sell, buy


def _liquidity(live: float) -> tuple[list[float], list[float]]:
    """Repeated highs / lows where stops cluster -- a liquidity pool.

    A level touched many times is where resting stops sit: above equal highs
    (buy-stops of shorts) and below equal lows (sell-stops of longs). Reported as
    liquidity, never as 'manipulation' -- it is just where the orders are.
    """
    try:
        b = bars("1h", 300)
    except Exception:  # noqa: BLE001
        return [], []
    highs, lows = pivots(b, 3, 3)
    tol = max(1.0, (atr(b) or 1.0) * 0.3)

    def clusters(seq):
        seq = sorted(seq)
        out, cur = [], []
        for x in seq:
            if cur and x - cur[-1] <= tol:
                cur.append(x)
            else:
                if len(cur) >= 2:
                    out.append(sum(cur) / len(cur))
                cur = [x]
        if len(cur) >= 2:
            out.append(sum(cur) / len(cur))
        return out

    above = [c for c in clusters(highs) if c > live]
    below = [c for c in clusters(lows) if c < live]
    return sorted(above), sorted(below, reverse=True)


def box_read(b: list[dict], atr_val: float | None = None,
             min_bars: int = 6, max_bars: int = 40,
             width_atr: float = 1.5, tf_minutes: int = 15) -> dict | None:
    """The tightest recent range the price was TRAPPED in, and the bar that left it.

    The owner reads a chart as "السعر كان محصور ٣ ساعات ونص بصندوق ١٦.٥ نقطة،
    كسر لتحت بحجم ٣ أضعاف، نزل وارتد". That sentence is four measurements, and
    each one is computed here rather than eyeballed, so the chart and any card
    that quotes it say the same thing:

      * the BOX: the longest run of bars whose high-low stayed inside
        `width_atr` x ATR. Longest, not widest -- a range earns the name by
        lasting, which is what makes the break matter.
      * the BREAK: the first bar after the box that CLOSES outside it by a
        tenth of an ATR (a wick through the edge is noise, a close is a move).
      * the VOLUME: that bar's tick volume over the MEDIAN of the box's own
        bars -- "3x normal" is relative to the box it left, not to the day.
      * the EXTREME and the BOUNCE: the furthest the move reached, and how far
        price came back off it.

    Returns None when the tape has no qualifying box -- an invented box is
    worse than no box. Pure over the bars and the ATR, so a test pins it.
    """
    if not b or not atr_val or len(b) < min_bars + 2:
        return None
    tol = max(0.5, width_atr * atr_val)

    best: tuple[int, int, int, float, float] | None = None
    last_start = min(len(b) - min_bars, max(0, len(b) - max_bars))
    for s in range(max(0, len(b) - max_bars), last_start + 1):
        hi = lo = None
        for e in range(s, min(len(b) - 1, s + max_bars)):
            hi = b[e]["high"] if hi is None else max(hi, b[e]["high"])
            lo = b[e]["low"] if lo is None else min(lo, b[e]["low"])
            if hi - lo > tol:
                break
            n = e - s + 1
            if n >= min_bars and (best is None or n > best[0]):
                best = (n, s, e, hi, lo)
    if best is None:
        return None
    n, s, e, hi, lo = best

    eps = max(0.1, 0.1 * atr_val)
    brk = None
    for j in range(e + 1, min(len(b), e + 4)):
        c = b[j]["close"]
        if c > hi + eps:
            brk = (j, 1)
            break
        if c < lo - eps:
            brk = (j, -1)
            break

    vols = [x.get("tickVolume") or 0 for x in b[s:e + 1]]
    vols = sorted(v for v in vols if v > 0)
    med = vols[len(vols) // 2] if vols else 0

    out: dict = {
        "start": s, "end": e, "bars": n,
        "minutes": n * tf_minutes,
        "hi": round(hi, 2), "lo": round(lo, 2),
        "width": round(hi - lo, 2),
        "break": None,
    }
    if brk:
        j, d = brk
        out["break"] = {
            "index": j,
            "dir": "down" if d < 0 else "up",
            "close": round(b[j]["close"], 2),
            "volume": int(b[j].get("tickVolume") or 0),
            "volume_x": round((b[j].get("tickVolume") or 0) / med, 1) if med else None,
        }
        after = b[j:]
        if d < 0:
            ext = min(x["low"] for x in after)
            out["extreme"] = round(ext, 2)
            out["bounce"] = round(b[-1]["close"] - ext, 2)
        else:
            ext = max(x["high"] for x in after)
            out["extreme"] = round(ext, 2)
            out["bounce"] = round(ext - b[-1]["close"], 2)
    return out


# ========================================================================
# signal strength out of 100 -- every point earned by something measured
# ========================================================================
# The owner asked for a strength number out of 100. A number nobody can audit
# is a decoration, so this one is a SUM of six parts, each of them a figure the
# desk already read for the same setup: the frame tally, the level's touch
# count, ADX, the R:R, whether the entry is late, and the quality gate. Every
# part is returned alongside the total, so a card can print "72 = 28 فريمات +
# 20 مستوى + 15 ترند + 9 مكافأة" instead of a bare score the owner must trust.
#
# The weights are a judgement, not a measurement, and saying so matters: what
# the number MEANS is that these six things are true of the setup, in the
# proportions below. It is not a win probability and no card may call it one.
STRENGTH_PARTS = (
    ("frames", "الفريمات معك", 30),
    ("level", "المستوى مُثبت", 20),
    ("trend", "قوة الترند (ADX)", 15),
    ("reward", "المكافأة مقابل الخطر", 15),
    ("timing", "الدخول مو متأخر", 10),
    ("gate", "بوابة الجودة", 10),
)


def _strength_parts(s: dict, m: dict, adx_v: float | None) -> list[dict]:
    """Each part of the score, earned or lost, with the figure behind it.

    Deliberately reads only fields already on `s`/`m`: the score must describe
    the setup the card is showing, not a second opinion about the same tape.
    """
    trends = m.get("trends") or {}
    long_side = (s.get("direction") or s.get("side")) == "long"
    agree = sum(1 for tf in FRAMES if trends.get(tf) == (1 if long_side else -1))
    total_frames = len(FRAMES)
    out: list[dict] = []

    # 1. Frame agreement -- the tape leaning with the trade, linearly.
    w = 30
    out.append({"key": "frames", "label": "الفريمات معك", "got":
                round(w * agree / total_frames),
                "max": w, "val": f"{agree}/{total_frames}"})

    # 2. Level proof -- touches on the basis level. A pivot seen once is a
    #    spike; the count is what makes it a wall, so it is the full 20 at 10+
    #    touches and scales below that. No basis (a market entry) earns nothing:
    #    the trade is not betting on a level, so it cannot claim one.
    w = 20
    touches = s.get("touches")
    if s.get("basis") is None or not isinstance(touches, int):
        got, val = 0, "بلا مستوى"
    else:
        got = round(w * min(1.0, touches / 10.0))
        val = f"{touches} لمسة"
    out.append({"key": "level", "label": "المستوى مُثبت", "got": got,
                "max": w, "val": val})

    # 3. Trend strength -- ADX 25 is the usual "a trend exists" line, 40 the
    #    point where it is strong enough to be worth riding. Below 20 there is
    #    no trend to speak of and the part is zero.
    w = 15
    if isinstance(adx_v, (int, float)):
        frac = max(0.0, min(1.0, (adx_v - 20) / 20.0))
        got, val = round(w * frac), f"ADX {adx_v:.0f}"
    else:
        got, val = 0, "—"
    out.append({"key": "trend", "label": "قوة الترند (ADX)", "got": got,
                "max": w, "val": val})

    # 4. Reward vs risk -- a 3R setup earns the lot. Below MIN_RR the desk
    #    would not state the trade at all, so this part is never the reason a
    #    bad setup scores well.
    w = 15
    rr = s.get("rr")
    if isinstance(rr, (int, float)) and rr > 0:
        got, val = round(w * min(1.0, rr / 3.0)), f"R:R {rr:.2f}"
    else:
        got, val = 0, "—"
    out.append({"key": "reward", "label": "المكافأة مقابل الخطر", "got": got,
                "max": w, "val": val})

    # 5. Timing -- the no-chase rule, applied to the score the same way it is
    #    applied to the trade. Selling into deep oversold (or buying into deep
    #    overbought) on the filter frame is the exact entry the owner's own eye
    #    refused, so it forfeits this part outright; a neutral RSI keeps it.
    w = 10
    r15 = s.get("r15")
    if isinstance(r15, (int, float)):
        late = (long_side and r15 >= 70) or (not long_side and r15 <= 30)
        got = 0 if late else w
        val = f"RSI 15د {r15:.0f}" + (" — متأخر" if late else "")
    else:
        got, val = 0, "—"
    out.append({"key": "timing", "label": "الدخول مو متأخر", "got": got,
                "max": w, "val": val})

    # 6. Quality gate -- the four readings the desk already refuses a trade on.
    #    A failed gate costs the part; a missing gate fails OPEN, the same way
    #    it does for the trade, so a data blip never silently marks a setup bad.
    w = 10
    gates = s.get("gates")
    if gates:
        ok = sum(1 for g in gates if g.get("ok"))
        got = round(w * ok / len(gates))
        val = f"{ok}/{len(gates)}"
    else:
        got, val = w, "—"
    out.append({"key": "gate", "label": "بوابة الجودة", "got": got,
                "max": w, "val": val})

    return out


def signal_strength(s: dict, m: dict, adx_v: float | None) -> dict:
    """The strength of one setup, out of 100, with its parts.

    Returns {"score": int, "grade": "قوية"/"متوسطة"/"ضعيفة", "parts": [...]}.
    The score is the sum of the parts -- never a separate formula, so the card
    that shows 72 and the four lines under it always add up to 72.
    """
    parts = _strength_parts(s, m, adx_v)
    score = max(0, min(100, sum(p["got"] for p in parts)))
    if score >= 75:
        grade = "قوية"
    elif score >= 50:
        grade = "متوسطة"
    else:
        grade = "ضعيفة"
    return {"score": score, "grade": grade, "parts": parts}


# ========================================================================
# the three-frame confluence: the strongest place to buy and to sell
# ========================================================================
# The owner asked for "أقوى منطقتي شراء وبيع" across M15 + H4 + 1D. A level on
# ONE frame is that frame's opinion; a price where all three frames left a
# pivot is a place the market has turned from on three different clocks, and
# that is what "strongest" has to mean here. So the zones are built by
# CONFLUENCE: every frame contributes its pivots, the pivots are clustered by
# price, and a cluster's score is the number of DISTINCT FRAMES that touched
# it -- not the number of pivots, which would let one noisy frame outvote two.
TRIPLE_FRAMES = ("15m", "4h", "1d")


def triple_zones(live: float) -> dict:
    """The strongest buy zone below and sell zone above, from 15m + 4h + 1d.

    Each side returns the single best cluster plus the runners-up, every one
    carrying which frames agree and how many touches it has, so a card can say
    WHY it is the strongest rather than naming a price on faith.

    A cluster needs at least TWO distinct frames to be called a zone: one frame
    alone is that frame's pivot, and labelling it "strongest across three
    frames" would be a lie the chart itself contradicts.
    """
    if live <= 0:
        return {"buy": [], "sell": [], "frames": list(TRIPLE_FRAMES)}

    # Each frame's pivots, and the tolerance that frame considers noise. The
    # tolerance is a quarter of the frame's own ATR: a 1d pivot a dollar wide is
    # a real level, while a 15m one a dollar wide is the middle of the noise.
    per_frame: list[tuple[str, list[float], float]] = []
    for tf in TRIPLE_FRAMES:
        try:
            b = bars(tf, 300)
        except Exception as exc:  # noqa: BLE001 - one dead frame must not blank the page
            print(f"triple_zones: {tf} frame unavailable "
                  f"({type(exc).__name__})", flush=True)
            continue
        if not b:
            continue
        highs, lows = pivots(b, 3, 3)
        tol = max(1.0, (atr(b) or 1.0) * 0.25)
        per_frame.append((tf, sorted(highs + lows), tol))
    if not per_frame:
        return {"buy": [], "sell": [], "frames": list(TRIPLE_FRAMES)}

    # Cluster every pivot from every frame by price. The tolerance is the
    # WIDEST the contributing frames allow, so a level the 1d calls one place is
    # not split in two by the 15m's narrower idea of noise.
    widest = max(t for _tf, _p, t in per_frame)
    tagged: list[tuple[float, str]] = []
    for tf, pts, _tol in per_frame:
        tagged.extend((p, tf) for p in pts)
    tagged.sort(key=lambda x: x[0])

    clusters: list[list[tuple[float, str]]] = []
    for p, tf in tagged:
        if clusters and p - clusters[-1][-1][0] <= widest:
            clusters[-1].append((p, tf))
        else:
            clusters.append([(p, tf)])

    zones: list[dict] = []
    for cl in clusters:
        frames = sorted({tf for _p, tf in cl},
                        key=lambda t: TRIPLE_FRAMES.index(t))
        if len(frames) < 2:              # one frame is a pivot, not a zone
            continue
        centre = round(sum(p for p, _tf in cl) / len(cl), 2)
        zones.append({"price": centre, "frames": frames,
                      "frame_count": len(frames), "touches": len(cl)})

    def rank(z: dict) -> tuple:
        # More frames first, then more touches, then nearer to the price: the
        # nearest of two equally-proven zones is the one the trade can reach.
        return (-z["frame_count"], -z["touches"], abs(z["price"] - live))

    buy = sorted([z for z in zones if z["price"] < live], key=rank)
    sell = sorted([z for z in zones if z["price"] > live], key=rank)
    return {"buy": buy[:3], "sell": sell[:3], "frames": list(TRIPLE_FRAMES)}


# ========================================================================
# the sticky level pool -- a named level is never taken down
# ========================================================================
# The owner's rule: once the map has named a support, a resistance, a zone or a
# liquidity pool, it STAYS on the map. A refresh may ADD a level; it may never
# silently drop one. Without this a sharp move recomputed the nearest support
# and the level the owner was watching vanished -- the map contradicted itself
# between two reads a minute apart.
#
# Three families, each sticky on its own so a list keeps its meaning: the pivot
# LEVELS (_levels), the multi-touch ZONES (_zones), and the LIQUIDITY pools
# (_liquidity). Every family is stored whole and re-split by the live price at
# read time, so a level crosses from resistance to support as price moves
# through it -- it is never removed, only re-labelled.
#
# The pool is bounded so it cannot grow forever: each side keeps the STICKY_MAX
# nearest to the price. A level leaves only when that many nearer levels have
# been named, never because a refresh recomputed it away -- the exact failure
# the owner reported.
STICKY_MAX = int(os.environ.get("DESK_STICKY_MAX", "15") or "15")
# What is STORED is larger than what is shown, but still bounded: the farthest
# levels are pruned so the file cannot grow forever. Pruning keeps the nearest,
# so the display (which shows the nearest STICKY_MAX) is unaffected.
STICKY_STORE_MAX = int(os.environ.get("DESK_STICKY_STORE_MAX", "80") or "80")
_STICKY_LOCK = threading.Lock()


def _sticky_load() -> dict:
    """The stored pool: {"lvls": [...], "zones": [...], "liq": [...],
    "touches": {price: count}}, every price a plain float."""
    try:
        blob = json.loads(STICKY_PATH.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}
    if not isinstance(blob, dict):
        return {}
    out: dict = {}
    for k in ("lvls", "zones", "liq"):
        v = blob.get(k)
        if isinstance(v, list):
            out[k] = [float(x) for x in v if isinstance(x, (int, float))]
    tch = blob.get("touches")
    if isinstance(tch, dict):
        out["touches"] = {float(k): int(v) for k, v in tch.items()
                          if isinstance(v, (int, float))}
    return out


def _sticky_save(pool: dict) -> None:
    # Prices arrive as floats from _sticky_load but as STRINGS from the pinned
    # backup (JSON object keys are always strings). Coercing here is what keeps
    # a restore from crashing on `f"{p:.2f}"` -- and that crash used to abort
    # the whole restore, losing the plans, the seats and the push subscriptions
    # that come after it.
    touches = {}
    for p, n in (pool.get("touches") or {}).items():
        try:
            touches[f"{float(p):.2f}"] = int(n)
        except (TypeError, ValueError):
            continue
    body = json.dumps({"lvls": sorted({float(x) for x in pool.get("lvls") or []}),
                       "zones": sorted({float(x) for x in pool.get("zones") or []}),
                       "liq": sorted({float(x) for x in pool.get("liq") or []}),
                       "touches": touches},
                      ensure_ascii=False, indent=1)
    # Write only when the pool actually changed: the map re-reads every hour, and
    # an unchanged pool must not churn the file (or its mtime).
    try:
        if STICKY_PATH.read_text(encoding="utf-8") == body:
            return
    except OSError:
        pass
    try:
        STICKY_PATH.write_text(body, encoding="utf-8")
    except OSError:
        pass


def _sticky_map(live: float, res, sup, sell_z, buy_z, liq_hi, liq_lo) -> dict:
    """Union the fresh levels with the stored pool; a watched level never drops.

    Each family is folded into the pool, the pool is written back, and the whole
    pool is re-split by the CURRENT price -- so a level crosses from resistance
    to support as price moves through it, but is never removed. Each side keeps
    the STICKY_MAX nearest to the price, nearest first.

    This is for the MAP'S DISPLAY only. The plan and the scenarios keep reading
    the FRESH levels: a trade may never be triggered by a stale level the market
    has already left behind.
    """
    with _STICKY_LOCK:
        pool = _sticky_load()
        pool["lvls"] = sorted(set(pool.get("lvls", []))
                              | {round(x, 2) for x in list(res) + list(sup)})
        pool["zones"] = sorted(set(pool.get("zones", []))
                               | {round(z, 2) for z, _ in list(sell_z) + list(buy_z)})
        pool["liq"] = sorted(set(pool.get("liq", []))
                             | {round(x, 2) for x in list(liq_hi) + list(liq_lo)})
        tch = dict(pool.get("touches", {}))
        for z, n in list(sell_z) + list(buy_z):
            tch[round(z, 2)] = n
        pool["touches"] = tch
        # Prune the farthest STORED levels so the file stays bounded; the nearest
        # STICKY_STORE_MAX survive, which always covers the displayed STICKY_MAX.
        def _keep_near(vals: list[float]) -> list[float]:
            return sorted(vals, key=lambda v: abs(v - live))[:STICKY_STORE_MAX]
        pool["lvls"] = _keep_near(pool["lvls"])
        pool["zones"] = _keep_near(pool["zones"])
        pool["liq"] = _keep_near(pool["liq"])
        _sticky_save(pool)

        lv, zo, lq = pool["lvls"], pool["zones"], pool["liq"]
        res_out = sorted(x for x in lv if x > live)[:STICKY_MAX]
        sup_out = sorted((x for x in lv if x < live), reverse=True)[:STICKY_MAX]
        sell_out = [(z, tch.get(z, 0))
                    for z in sorted(x for x in zo if x > live)[:STICKY_MAX]]
        buy_out = [(z, tch.get(z, 0))
                   for z in sorted((x for x in zo if x < live),
                                   reverse=True)[:STICKY_MAX]]
        liq_up = sorted(x for x in lq if x > live)[:3]
        liq_dn = sorted((x for x in lq if x < live), reverse=True)[:3]
    return {"res": res_out, "sup": sup_out, "sell": sell_out, "buy": buy_out,
            "liq_above": liq_up, "liq_below": liq_dn}


def card_map() -> str:
    """The map: where to SELL (zones above) and where to BUY (zones below).

    It is a VIEW of the pivots the desk already uses, not new math: supply and
    demand are the same prices as resistance and support, so the card names them
    once each. Liquidity marks the repeated highs/lows where stops sit. It
    carries no buy/sell instruction -- the recommendation card does that.
    """
    m = read_market()
    live = m["live"]
    sell, buy = _zones(live)
    liq_hi, liq_lo = _liquidity(live)
    lines = [f"🗺️ <b>خريطة {SYMBOL}</b>", f"السعر <b>{num(live)}</b>", ""]
    lines.append("<b>🔴 مناطق البيع (فوق السعر):</b>")
    if sell:
        for z, n in sell[:4]:
            lines.append(f"  🔺 {num(z)} ({n} لمسة)")
    else:
        lines.append("  — ما في منطقة قريبة")
    lines.append("")
    lines.append("<b>🟢 مناطق الشراء (تحت السعر):</b>")
    if buy:
        for z, n in buy[:4]:
            lines.append(f"  🔻 {num(z)} ({n} لمسة)")
    else:
        lines.append("  — ما في منطقة قريبة")
    lines.append("")
    lines.append("<b>💧 سيولة (مكان تجمّع الوقوف):</b>")
    if liq_hi:
        lines.append("  فوق: " + " · ".join(num(x) for x in liq_hi[:3]))
    if liq_lo:
        lines.append("  تحت: " + " · ".join(num(x) for x in liq_lo[:3]))
    if not liq_hi and not liq_lo:
        lines.append("  — بلا تجمّع واضح")
    lines.append("")
    lines.append("<i>خريطة عرضية — العرض والطلب هما نفس الأسعار (مقاومة/دعم). "
                 "ما فيها أمر بيع أو شراء.</i>")
    return "\n".join(lines)


def _display_levels(live: float) -> tuple[list[float], list[float]]:
    """The levels the map DISPLAYS: the sticky pool, split by the live price.

    The map shows the sticky pool -- a level once named is never dropped -- so
    the report reads the SAME set here. A standalone report (the Telegram card)
    therefore names the same prices the live page does; the trade surfaces keep
    the FRESH levels, because a trade may not fire off a level the market left.
    """
    if live <= 0:
        return [], []
    fres, fsup = _levels(live)
    try:
        st = _sticky_map(live, fres, fsup, [], [], [], [])
        return list(st["res"]), list(st["sup"])
    except Exception:  # noqa: BLE001 - a bad pool must not kill the report
        return fres, fsup


def card_report() -> str:
    """The full analysis report as a Telegram card -- the SAME text as the map.

    It prints report_payload()["lines"] verbatim: the very lines the live page
    prints, so the report is word-for-word identical on the two surfaces. One
    text, two views -- they cannot drift, because there is only one text.
    """
    p = report_payload()
    return "\n".join(p["lines"])


def card_myread() -> str:
    """🔒 <b>تحليل فريق AYZR</b> — the desk's OWN private read, the owner's eyes only.

    This is OUR read of the tape, written the way a desk note reads: a plain
    summary first, then the evidence in numbered sections, then the plan. It is
    NOT the bot's card and it does not have to agree with it word for word -- the
    owner asked for the team's own professional read, in its own voice.

    It is still built from the ONE engine, never a second opinion on the same
    tape: every number (price, frames, levels, fib, sessions, the call) comes
    from `report_payload()` and `_verdict()`, so the private note cannot quote a
    price the desk would deny. What is ours is the ORDER, the LANGUAGE and the
    judgement of what matters now -- not a made-up figure.

    Owner-only, two locks: `_menu_rows` hides the button from a guest's grid and
    `handle()` refuses the action for anyone but the owner. Both must hold.
    """
    m = read_market()
    live = m["live"]
    if live <= 0:
        return ("🔒 <b>تحليل فريق AYZR</b>\n"
                "⚠️ ما في قراءة سوق هلّق — جرّب بعد شوي.")
    p = report_payload(m)
    v = _verdict(m)
    fr = {f["tf"]: f for f in p["frames"]}
    up, dn = p["up"], p["dn"]
    neu = len(FRAMES) - up - dn

    try:
        b15 = closed(bars(TREND_FILTER_TF, 300), TREND_FILTER_TF)
        adx_v = adx_series(b15)[-1] if b15 else None
    except Exception:  # noqa: BLE001 - a dead frame must not kill the card
        adx_v = None

    def _tile(tf: str) -> str:
        t = (fr.get(tf) or {}).get("trend")
        return "🟢" if t == 1 else ("🔴" if t == -1 else "⚪")

    def _frame(tf: str) -> str:
        f = fr.get(tf) or {}
        r = f.get("rsi")
        e20 = f.get("ema20")
        side = ""
        if e20 is not None:
            side = "فوق EMA20" if live > e20 else "تحت EMA20"
        bits = [x for x in (f"RSI {r:.0f}" if r is not None else "", side) if x]
        return " · ".join(bits)

    # ---- the header ----------------------------------------------------
    dd = p.get("dayDiffPercent")
    L = [f"🔒 <b>تحليل فريق AYZR</b> · {esc(p['symbol'])}",
         f"🗓️ {p['clock']} {p['tz']}"]
    head = f"السعر <b>{num(live)}</b>"
    if dd is not None:
        head += f" · اليوم {'🔴' if dd < 0 else '🟢'} {dd:+.2f}%"
    L.append(head)
    L.append("")

    # ---- 0. the summary: what we say in one breath ---------------------
    L.append("<b>🧭 الخلاصة السريعة</b>")
    L.append(f"<b>{esc(_headline(v))}</b>")
    L.append(f"الميل العام: {esc(p['bias'])} · "
             f"الفريمات {up}صاعد · {dn}هابط · {neu}عرضي")
    L.append("")

    # ---- 1. the big picture: the multi-day leg -------------------------
    L.append("<b>1️⃣ الصورة الكبيرة (أين نحن في الموجة)</b>")
    days = p.get("days") or []
    if days:
        d4 = days[-4:]
        run = d4[-1]["close"] - d4[0]["open"]
        L.append(f"• آخر {len(d4)} أيام: <b>{run:+.1f}</b> نقطة")
        for d in d4[-3:]:
            L.append(f"   └ {d['date']}: {num(d['open'])}→{num(d['close'])} "
                     f"({d['chg']:+.1f})")
    big_t = [fr.get(tf, {}).get("trend") for tf in ("1d", "4h")]
    b_up = sum(1 for t in big_t if t == 1)
    b_dn = sum(1 for t in big_t if t == -1)
    if b_dn > b_up:
        L.append("👉 <b>الإطار الكبير هابط</b> — البيع هو الاتجاه، "
                 "والطلوع مجرد ارتداد.")
    elif b_up > b_dn:
        L.append("👉 <b>الإطار الكبير صاعد</b> — الشراء هو الاتجاه، "
                 "والنزول مجرد تصحيح.")
    else:
        L.append("👉 الإطار الكبير <b>متعادل</b> — لا ترند واضح على اليومي/4س.")
    if days:
        mhi = max(d["high"] for d in days)
        mlo = min(d["low"] for d in days)
        if mhi > mlo:
            pos = (live - mlo) / (mhi - mlo) * 100
            if pos < 0:
                L.append(f"• السعر <b>كسر أدنى</b> نافذة الأيام "
                         f"({num(mlo)}) — تحت النطاق بامتداد.")
            elif pos > 100:
                L.append(f"• السعر <b>فوق أعلى</b> نافذة الأيام "
                         f"({num(mhi)}) — فوق النطاق بامتداد.")
            else:
                L.append(f"• السعر عند <b>{pos:.0f}%</b> من نطاق الأيام "
                         f"({num(mlo)}–{num(mhi)})")
    L.append("")

    # ---- 2. the near picture: the frames we trade ----------------------
    L.append("<b>2️⃣ الصورة القريبة (الفريمات التنفيذية)</b>")
    for tf in ("1h", "30m", "15m", "5m"):
        L.append(f"• {TF_AR.get(tf, tf)} {_tile(tf)} {_frame(tf)}")
    small_t = [fr.get(tf, {}).get("trend") for tf in ("1h", "30m", "15m", "5m")]
    s_up = sum(1 for t in small_t if t == 1)
    s_dn = sum(1 for t in small_t if t == -1)
    if s_up == s_dn:
        L.append("👉 القصيرة <b>متعادلة</b> — ما في اتجاه نتداوله هون.")
    elif s_up > s_dn:
        L.append("👉 القصيرة تميل <b>لفوق</b> — زخم شراء قصير المدى.")
    else:
        L.append("👉 القصيرة تميل <b>لتحت</b> — زخم بيع قصير المدى.")
    L.append("")

    # ---- 3. structure --------------------------------------------------
    L.append("<b>3️⃣ البنية (قمم وقيعان)</b>")
    L.append(f"• {esc(p['structure'])}" if p.get("structure")
             else "• ما قدرت أقرأ البنية الآن.")
    with suppress(Exception):
        b1 = bars("1h", 200)
        hh, ll = pivots(b1, 3, 3)
        if len(hh) >= 2 and len(ll) >= 2:
            L.append("• قمم 1س: " + " · ".join(num(x) for x in hh[-3:]))
            L.append("• قيعان 1س: " + " · ".join(num(x) for x in ll[-3:]))
    L.append("")

    # ---- 4. momentum ---------------------------------------------------
    L.append("<b>4️⃣ الزخم (هل الحركة حيّة؟)</b>")
    if isinstance(adx_v, (int, float)):
        if adx_v < ADX_TREND_MIN:
            L.append(f"• ADX <b>{adx_v:.1f}</b> (أقل من {ADX_TREND_MIN:.0f}) — "
                     "<b>بلا ترند</b>: السوق متذبذب، والاختراقات الكاذبة كتير.")
        elif adx_v < 25:
            L.append(f"• ADX <b>{adx_v:.1f}</b> — ترند خفيف، اتعامل بحذر.")
        else:
            L.append(f"• ADX <b>{adx_v:.1f}</b> — ترند قوي، الاتجاه يستاهل.")
    r15 = (fr.get("15m") or {}).get("rsi")
    if r15 is not None:
        if r15 >= 70:
            L.append(f"• RSI 15د {r15:.0f} — تشبّع شراء، احترس من التصحيح.")
        elif r15 <= 30:
            L.append(f"• RSI 15د {r15:.0f} — تشبّع بيع، احترس من الارتداد.")
        else:
            L.append(f"• RSI 15د {r15:.0f} — منطقة محايدة، في مجال للحركة.")
    for h in (p.get("divergence") or [])[:2]:
        L.append(f"• 👁 {esc(h['text'])}")
    L.append("")

    # ---- 5. levels -----------------------------------------------------
    if p.get("levels"):
        L.append("<b>5️⃣ المستويات اللي بتحكم</b>")
        rl = [lv for lv in p["levels"] if lv["kind"] == "مقاومة"][:3]
        sl = [lv for lv in p["levels"] if lv["kind"] == "دعم"][:3]
        if rl:
            L.append("🔴 مقاومات: " + " · ".join(
                f"{num(lv['price'])} (بعد {abs(lv['dist']):.0f})" for lv in rl))
        if sl:
            L.append("🟢 دعوم: " + " · ".join(
                f"{num(lv['price'])} (بعد {abs(lv['dist']):.0f})" for lv in sl))
        if rl and sl:
            L.append(f"👉 السعر بين دعم <b>{num(sl[0]['price'])}</b> ومقاومة "
                     f"<b>{num(rl[0]['price'])}</b> — راقب الإغلاق برّاهن.")
        L.append("")

    # ---- 6. fibonacci --------------------------------------------------
    if p.get("fib_line"):
        L.append("<b>6️⃣ فيبوناتشي</b>")
        L.append(f"• {esc(p['fib_line'])}")
        L.append("")

    # ---- 7. sessions ---------------------------------------------------
    s = p.get("sessions") or {}
    ses = []
    for lbl, key in (("آسيا", "asia"), ("لندن", "london"), ("نيويورك", "ny")):
        if s.get(key):
            ses.append(f"{lbl} {num(s[key]['low'])}→{num(s[key]['high'])} "
                       f"({s[key]['pts']:.0f})")
    if ses:
        L.append("<b>7️⃣ نطاق الجلسات (وين تحرّك السعر)</b>")
        L.append("• " + " · ".join(ses))
        L.append("")

    # ---- the plan: what the team would actually do ---------------------
    L.append("━━━━━━━━━━━━━━")
    L.append("🎯 <b>خطة فريق AYZR</b>")
    if v["state"] == "hold":
        t = v["trade"]
        d = 1 if t["direction"] == "long" else -1
        r_now = ((live - float(t["entry"])) * d /
                 abs(float(t["entry"]) - float(t["stop"]))
                 if abs(float(t["entry"]) - float(t["stop"])) else 0)
        L.append(f"📂 عندك صفقة مفتوحة #{t['id']} — حالياً <b>{r_now:+.2f}R</b>")
        L.append("👉 خلّيها: الوقف والهدف شغّالين لحالهن. لا تعزّز بنفس الاتجاه.")
    elif v["state"] == "enter":
        p2 = v["plan"]
        L.append("✅ <b>في صفقة جاهزة — الشروط مكتملة:</b>")
        L += ["   " + x for x in _plan_lines(p2)]
        for line in (_fragility_note(m), _divergence_note(p2["direction"])):
            if line:
                L.append(line)
    elif v["state"] == "closed":
        L.append("⛔ السوق مسكّر — ما في شي نعمله.")
    else:
        # wait: name the basis, never a generic "no entry".
        L.append("⏸️ <b>ما في دخول هلّق — بنستنى أساس.</b>")
        if v.get("wall"):
            want = "بيع" if v.get("direction") == "short" else "شراء"
            L.append(f"👉 السعر بيمشي عكس موجة كبيرة؛ بنستنى يلمس "
                     f"<b>{num(v['wall'])}</b> ويغلق 1س {want}.")
        elif v.get("reason") == "no_setup":
            L.append(f"👉 {esc(v.get('detail') or 'الاتجاه واضح بس بلا أساس.')}")
            L.append("👉 بنستنى يرتد لمستوى ويرفضه، أو يكسره بإغلاق واضح.")
        elif v["up"] >= CONFIRM_FRAMES:
            L.append(f"👉 الاتجاه <b>صاعد</b> ({v['up']}/6) بس السعر لسا ما "
                     "وصل لزناد الدخول.")
        elif v["dn"] >= CONFIRM_FRAMES:
            L.append(f"👉 الاتجاه <b>هابط</b> ({v['dn']}/6) بس السعر لسا ما "
                     "وصل لزناد الدخول.")
        else:
            L.append(f"👉 الفريمات ما اتفقت ({v['up']}ص · {v['dn']}هـ) — "
                     f"الميل {esc(v.get('mark') or '')} <b>{esc(v.get('lean') or '')}</b>.")
    frag = _fragility_note(m)
    if frag and v["state"] != "enter":
        L.append(frag)

    L.append("")
    L.append("<i>📌 قراءة فريق AYZR من بيانات حيّة — اجتهاد فني، مو توصية "
             "ولا وعد ربح. الوقف إلزامي دايماً.</i>")
    return "\n".join(L)


def _report_lines(p: dict) -> list[str]:
    """The report as ONE list of HTML lines -- the canonical text.

    The Telegram card and the live map page both print these lines VERBATIM, so
    the report is word-for-word identical on both. Telegram HTML and the page
    share the same subset (<b>, <i>), so one list serves both.
    """
    live = p["live"]
    if not live:
        return ["⚠️ ما في قراءة سوق هلّق — جرّب بعد شوي."]

    L = [f"🥇 <b>تحليلي المستقل — {esc(p['symbol'])}</b>"]
    dd = p.get("dayDiffPercent")
    head = f"السعر <b>{num(live)}</b>"
    if dd is not None:
        head += f" · اليوم {'🔴' if dd < 0 else '🟢'} {dd:+.2f}%"
    L.append(head)
    L.append(f"<i>{p['clock']} {p['tz']}</i>")

    L.append(f"<b>🧭 الميل العام:</b> {esc(p['bias'])} "
             f"({p['dn']} فريم هابط · {p['up']} صاعد من 6)")

    L.append("")
    L.append("<b>📊 الفريمات:</b>")
    for f in p["frames"]:
        icon = "🔴" if f["trend"] == -1 else ("🟢" if f["trend"] == 1 else "⚪")
        r = f"{f['rsi']:.0f}" if f["rsi"] is not None else "—"
        a = f"{f['atr']:.1f}" if f["atr"] is not None else "—"
        L.append(f"{icon} <b>{f['label']}</b> — RSI {r} · ATR {a}")
        if f["read"]:
            L.append(f"   <i>{esc(f['read'])}</i>")

    if p["structure"]:
        L.append("")
        L.append(f"<b>🏗️ البنية:</b> {esc(p['structure'])}")

    if p["levels"]:
        L.append("")
        L.append("<b>🧭 المستويات:</b>")
        for lv in p["levels"][:8]:
            arrow = "🔺" if lv["kind"] == "مقاومة" else "🔻"
            L.append(f"{arrow} {num(lv['price'])} <i>({lv['dist']:+.0f})</i>")

    if p.get("fragility"):
        L.append("")
        L.append(p["fragility"])

    if p.get("divergence"):
        L.append("")
        L.append("<b>👁 الدايفرجنس:</b>")
        for h in p["divergence"]:
            L.append(f"  {esc(h['text'])}")

    s = p["sessions"]
    sline = []
    for lbl, key in (("آسيا", "asia"), ("لندن", "london"), ("نيويورك", "ny")):
        if s.get(key):
            sline.append(f"{lbl} {num(s[key]['low'])} → {num(s[key]['high'])} "
                         f"({s[key]['pts']:.1f})")
    if sline:
        L.append("")
        L.append("<b>🌏 نطاق الجلسات:</b>")
        L.extend(sline)

    if p["fib_line"]:
        L.append("")
        L.append(f"<b>📐 فيبو:</b> {esc(p['fib_line'])}")

    if p["days"]:
        L.append("")
        L.append("<b>📅 آخر الأيام (فتح · قمة · قاع · إغلاق · تغيّر):</b>")
        for d in p["days"]:
            ic = "🟢" if d["chg"] >= 0 else "🔴"
            L.append(f"{d['date'][5:]} — {num(d['open'])} · {num(d['high'])} · "
                     f"{num(d['low'])} · {num(d['close'])} ({ic} {d['chg']:+.1f})")

    if p["bullets"]:
        L.append("")
        L.append("<b>🎯 الخلاصة:</b>")
        L.extend(f"• {esc(b)}" for b in p["bullets"])

    L.append("")
    L.append("<i>قراءة فنية من بيانات حيّة — مو توصية ولا وعد ربح. "
             "الوقف إلزامي دايماً.</i>")
    return L


def _ema_last(vals: list[float], n: int) -> float | None:
    """The last EMA of a series, or None when there is not enough history."""
    s = ema_series(vals, n)
    return s[-1] if s else None


def fib_levels(live: float) -> dict:
    """Fibonacci retracement + extension over the live swing, the way I read it
    by hand: take the most recent significant swing (the highest high and lowest
    low of the recent 1h window, whichever came LAST is the anchor), project the
    retracement levels the owner watches (23.6 / 38.2 / 50 / 61.8 / 78.6), and
    the extension targets (127.2 / 161.8) beyond the swing.

    The point is not the exact ratio -- it is which levels price has already
    crossed and which one it is sitting on. "the 61.8% broke" is a fact; a bare
    "61.8% = 3976.5" is decoration. Returns the nearest retracement above and
    below, whether the last big level broke, and the extension target.

    Guarded: a missing frame returns {} and the map prints no fibo section.
    """
    try:
        b = bars("1h", 300)
        if len(b) < 40:
            return {}
        # The swing: the extreme high and extreme low of the recent window.
        # Whichever came LAST is where the move ended, so the move ran FROM the
        # other one TO it: a low more recent than the high is a DOWN move (high
        # -> low), and its retracement levels sit ABOVE the low, extensions BELOW.
        win = b[-120:]
        top = max(x["high"] for x in win)
        bot = min(x["low"] for x in win)
        if top <= bot:
            return {}
        i_top = max(i for i, x in enumerate(win) if x["high"] == top)
        i_bot = max(i for i, x in enumerate(win) if x["low"] == bot)
        down = i_bot > i_top          # the low is more recent -> a down move
        rng = top - bot
        ratios = (0.236, 0.382, 0.5, 0.618, 0.786)
        levels: list[dict] = []
        for r in ratios:
            lv = bot + rng * r if down else top - rng * r
            levels.append({"ratio": r, "price": round(lv, 2)})
        # Which level is price sitting on / has crossed? (down: crossed = above)
        above = [l for l in levels if l["price"] > live]
        below = [l for l in levels if l["price"] <= live]
        nearest_above = min(above, key=lambda l: l["price"] - live) if above else None
        nearest_below = max(below, key=lambda l: live - l["price"]) if below else None
        # Extensions beyond the move's end: below the low for a down move, above
        # the high for an up move -- where price goes if the move keeps going.
        ext = {}
        for r in (1.272, 1.618):
            ext[str(r)] = round(bot - rng * (r - 1), 2) if down \
                else round(top + rng * (r - 1), 2)
        return {
            "top": round(top, 2), "bottom": round(bot, 2),
            "direction": "down" if down else "up",
            "levels": levels,
            "nearest_above": nearest_above, "nearest_below": nearest_below,
            "extensions": ext,
        }
    except Exception:  # noqa: BLE001 - a missing frame must not kill the read
        return {}


def fib_read(live: float) -> str:
    """The fibo sentence the map and the daily note show -- a fact, not a chart."""
    f = fib_levels(live)
    if not f:
        return ""
    d = "هابط" if f["direction"] == "down" else "صاعد"
    a = f.get("nearest_above")
    bl = f.get("nearest_below")
    parts = [f"فيبو (موجة {d}): {f['bottom']:.2f} ← {f['top']:.2f}"]
    if bl:
        parts.append(f"السعر فوق {bl['ratio']*100:.1f}% ({bl['price']:.2f})")
    if a:
        parts.append(f"تحت {a['ratio']*100:.1f}% ({a['price']:.2f})")
    if f.get("extensions"):
        parts.append(f"امتداد 127% → {f['extensions']['1.272']:.2f}")
    return " · ".join(parts)


def divergence_read() -> list[dict]:
    """Momentum divergence, the tell that a move is tiring.

    Bullish: price makes a LOWER low while RSI makes a HIGHER low. Bearish: price
    makes a HIGHER high while RSI makes a LOWER high. Checked on 5m, 15m and 1h so
    a short-term tell and a bigger one both speak. Each hit carries its numbers.

    This is a FACT about the last two swings, not a prediction -- the honest
    reading of "the fall is losing steam" without claiming a reversal.
    """
    out: list[dict] = []
    for tf in ("5m", "15m", "1h"):
        try:
            b = closed(bars(tf, 300), tf)
            if len(b) < 40:
                continue
            cl = [x["close"] for x in b]
            now = rsi(cl, 14)
            prev = rsi(cl[:-8], 14)
            if now is None or prev is None:
                continue
            lo_now, lo_prev = min(cl[-8:]), min(cl[-16:-8])
            hi_now, hi_prev = max(cl[-8:]), max(cl[-16:-8])
            if lo_now < lo_prev and now > prev + 2:
                out.append({"tf": tf, "kind": "دايفرجنس إيجابي", "tone": "warn",
                            "text": (f"دايفرجنس إيجابي ({tf}): السعر قاع أدنى "
                                     f"({lo_now:.1f}←{lo_prev:.1f}) بس RSI طلع "
                                     f"({prev:.0f}→{now:.0f}) — الهبوط عم يتعب.")})
            elif hi_now > hi_prev and now < prev - 2:
                out.append({"tf": tf, "kind": "دايفرجنس سلبي", "tone": "warn",
                            "text": (f"دايفرجنس سلبي ({tf}): السعر قمة أعلى "
                                     f"({hi_now:.1f}←{hi_prev:.1f}) بس RSI نزل "
                                     f"({prev:.0f}→{now:.0f}) — الصعود عم يتعب.")})
        except Exception:  # noqa: BLE001 - one frame must not kill the read
            continue
    return out


# ── FAIR VALUE GAPS ──────────────────────────────────────────────────────────
# The owner asked for "الفجوات" on the app and on the bot, refreshed by itself.
# A fair value gap is a three-bar imbalance: the middle bar moves so fast that
# the wicks of the bars either side never overlap, leaving a band of prices that
# traded in one direction only. Price tends to come back and "fill" it.
#
#   bullish FVG : bar[i-1].high <  bar[i+1].low   -> the band is [prev.high, next.low]
#   bearish FVG : bar[i-1].low  >  bar[i+1].high  -> the band is [next.high, prev.low]
#
# NO LOOK-AHEAD, and this is the whole correctness argument: the band is only
# knowable once bar[i+1] has CLOSED, because until then its low/high can still
# move. So the detector walks CLOSED bars and reads bar[i+1] only as a completed
# bar. A gap whose band was never touched is "open"; the moment a later bar
# trades into it, the part it reached is filled, and a fully traded band is
# dropped. Nothing is cached -- the list is rebuilt from bars on every read, so
# it cannot be stale by construction.
GAP_TFS = ("1h", "30m", "15m", "5m")
GAP_MIN_ATR = 0.10        # a band thinner than this fraction of ATR is noise
GAP_LOOKBACK = 80         # bars scanned per frame
GAP_MAX_SHOW = 4          # per frame, nearest first


def _gap_scan(b: list[dict], tf: str) -> list[dict]:
    """Every still-open FVG band in one frame, widest-first.

    `b` must be CLOSED bars, oldest first. Filled bands are dropped; a band that
    price has eaten into keeps only its remaining part, so "فجوة مفتوحة" always
    means the prices still left to fill.

    Deliberately reports NO position: where a band sits relative to "now" is a
    question about the LIVE price, and a frame's own last close can be an hour
    old on the 1h. Positioning happens once, in `gaps()`, against one price.
    """
    if len(b) < 4:
        return []
    a = atr(b, 14)
    if not a or a <= 0:
        return []
    floor = a * GAP_MIN_ATR
    win = b[-GAP_LOOKBACK:]
    out: list[dict] = []
    for i in range(1, len(win) - 1):
        prev, nxt = win[i - 1], win[i + 1]
        ph, pl = float(prev["high"]), float(prev["low"])
        nh, nl = float(nxt["high"]), float(nxt["low"])
        if ph < nl:                       # bullish imbalance
            lo, hi, kind = ph, nl, "bull"
        elif pl > nh:                     # bearish imbalance
            lo, hi, kind = nh, pl, "bear"
        else:
            continue
        if hi - lo < floor:
            continue
        orig = hi - lo
        # Walk the bars AFTER the gap, oldest first: that is the order price
        # actually met them in, so the fill is the real one and not a guess.
        for x in win[i + 2:]:
            xh, xl = float(x["high"]), float(x["low"])
            if kind == "bull":
                if xl <= lo:              # traded through the floor: gone
                    hi = lo
                    break
                hi = min(hi, xl)          # ate into it from above
            else:
                if xh >= hi:
                    hi = lo
                    break
                lo = max(lo, xh)
        size = hi - lo
        if size < floor:                  # filled, or worn down to noise
            continue
        out.append({
            "tf": tf, "kind": kind,
            "lo": round(lo, 2), "hi": round(hi, 2),
            "size_pts": round(size, 1),
            "filled": round(max(0.0, 1.0 - size / orig) * 100),
            "size_atr": round(size / a, 2),
        })
    return out


def gaps(live: float) -> list[dict]:
    """The open fair value gaps across the frames, nearest to `live` first.

    Always rebuilt from the bars, never stored: the owner asked for gaps that
    keep themselves current, and the only way a derived value can never go stale
    is to never remember it. Every band is positioned against the ONE live price
    passed in, so a 1h gap is not placed by an hour-old close.

    Bands that OVERLAP are one band, reported once at its highest frame with the
    lower frames listed as confirmation. Without this the same 3768-3778 zone
    arrived three times (1h, 30m, 15m) and a tape with six bands read as
    twenty-five -- which is not more information, it is the same information
    repeated until it looks like noise.
    """
    raw: list[dict] = []
    for tf in GAP_TFS:                      # 1h first: the highest frame wins
        with suppress(Exception):           # one dead frame, not a dead read
            raw.extend(_gap_scan(closed(bars(tf, 300), tf), tf))
    kept: list[dict] = []
    for g in raw:
        host = next((k for k in kept
                     if g["lo"] <= k["hi"] and g["hi"] >= k["lo"]), None)
        if host is not None:
            # UNION, not truncation: if a 5m band runs past the 1h band that
            # hosts it, the extra prices are still an imbalance. Keeping only
            # the host's narrower edges would hide real prices.
            host["lo"] = min(host["lo"], g["lo"])
            host["hi"] = max(host["hi"], g["hi"])
            host["size_pts"] = round(host["hi"] - host["lo"], 1)
            if g["tf"] not in host["also"]:
                host["also"].append(g["tf"])
            continue
        kept.append({**g, "also": []})
    for g in kept:
        if live > g["hi"]:
            g["dist"], g["above"], g["inside"] = round(live - g["hi"], 1), False, False
        elif live < g["lo"]:
            g["dist"], g["above"], g["inside"] = round(g["lo"] - live, 1), True, False
        else:
            g["dist"], g["above"], g["inside"] = 0.0, False, True
    kept.sort(key=lambda g: (abs(g["dist"]), -g["size_atr"]))
    return kept


def gap_lines(found: list[dict], limit: int = 6) -> list[str]:
    """The gap section as owner-facing Arabic lines -- ONE producer.

    The map page, the Telegram card and the report all print these strings, so
    no surface can describe the same gap differently.
    """
    gs = found[:limit]
    if not gs:
        return ["ما في فجوات سعرية مفتوحة على الفريمات — السوق متوازن."]
    lines: list[str] = []
    for g in gs:
        side = "🟢 فجوة صاعدة" if g["kind"] == "bull" else "🔴 فجوة هابطة"
        if g.get("inside"):
            where = "السعر جوّاتها"
        elif g["above"]:
            where = f"فوق السعر بـ {_pts(g['dist'])}"
        else:
            where = f"تحت السعر بـ {_pts(g['dist'])}"
        fill = f" · متملّية {g['filled']}%" if g["filled"] else " · مفتوحة"
        also = f" + {'/'.join(g['also'])}" if g.get("also") else ""
        lines.append(f"{side} ({g['tf']}{also}) {g['lo']:.2f}–{g['hi']:.2f} · "
                     f"{where}{fill}")
    return lines


def _pts(v: float) -> str:
    """A distance in points: a whole number when it is one, else one decimal.

    "تحت السعر بـ 0" for a band 0.2 away reads as a bug; "بـ 0.2" reads as the
    measurement it is.
    """
    return f"{v:.0f}" if abs(v - round(v)) < 0.05 else f"{v:.1f}"


def daily_analysis(now: datetime | None = None,
                   m: dict | None = None) -> str:
    """THE DAILY READ -- the whole hand-written analysis, once a day, in Arabic.

    This is the piece the owner asked for: the same shape as the analysis I write
    by hand, assembled from the live tape -- every section named and numbered, so
    it reads as a report, not a card. It carries: the snapshot, the big picture,
    the six frames, structure (higher/lower highs and lows), resistance and
    support with touch counts, supply/demand zones, liquidity, Fibonacci, momentum
    divergence, three named scenarios, and a playbook, the news that moves gold
    vs the dollar, then the honest note.

    It is deliberately NOT a promise: every number is measured, the fibo and
    divergence are facts about the swings, and the honesty line says what could
    go wrong. Nothing is invented; a missing piece drops its section.

    `now` lets the caller stamp the time (tests pass a fixed one). `m` lets a
    caller that already read the tape hand it over, so the page pays for ONE
    read instead of two -- the same contract report_payload keeps.
    """
    m = m or read_market()
    q, live = m["q"], m["live"]
    res, sup = _levels(live) if live > 0 else ([], [])
    sell_z, buy_z = _zones(live) if live > 0 else ([], [])
    liq_hi, liq_lo = _liquidity(live) if live > 0 else ([], [])
    trends, rsis, atrs = m["trends"], m.get("rsis") or {}, m.get("atrs") or {}
    up = sum(1 for tf in FRAMES if trends.get(tf) == 1)
    dn = sum(1 for tf in FRAMES if trends.get(tf) == -1)
    _tdir, _tagree = _trend_dir(trends)
    r15 = rsis.get("15m")
    now = now or datetime.now(UTC)

    L: list[str] = []
    L.append(f"📊 <b>التحليل اليومي — XAUUSD</b>")
    L.append(f"🗓️ {now.strftime('%Y-%m-%d')} · {_clock(now)} {TZ_LABEL}")
    L.append("")

    # --- 1. the snapshot ---
    L.append("<b>١) اللقطة اللحظية</b>")
    L.append(f"السعر <b>{num(live)}</b> · سبريد {num(q.get('spread'))} · "
             f"{'🟢 مفتوح' if market_open(q) else '🔴 مسكّر'}")
    dd = q.get("dayDiffPercent")
    if dd is not None:
        L.append(f"تغيّر اليوم <b>{dd:+.2f}%</b>")
    hi, lo = q.get("high"), q.get("low")
    if isinstance(hi, (int, float)) and isinstance(lo, (int, float)) and hi > lo:
        pos = (live - lo) / (hi - lo) * 100
        L.append(f"نطاق اليوم {num(lo)}–{num(hi)} ({hi-lo:.1f} نقطة) · "
                 f"السعر عند <b>{pos:.0f}%</b> منه")
    L.append("")

    # --- 2. the big picture: the multi-day leg ---
    L.append("<b>٢) الصورة الكبيرة (اليومي)</b>")
    with suppress(Exception):
        bd = bars("1d", 30)
        if len(bd) >= 4:
            rows = bd[-4:]
            for x in rows:
                chg = x["close"] - x["open"]
                L.append(f"  {x['openTime'][:10]}: {num(x['open'])}→{num(x['close'])} "
                         f"({chg:+.1f})")
            leg = bd[-1]["close"] - bd[-4]["open"]
            L.append(f"  → حركة آخر 4 أيام: <b>{leg:+.1f}</b> نقطة")
    L.append("")

    # --- 3. the six frames ---
    L.append("<b>٣) الفريمات (ميل · RSI · ATR)</b>")
    for tf in FRAMES:
        t = trends.get(tf)
        icon = "🔴" if t == -1 else ("🟢" if t == 1 else "⚪")
        r = rsis.get(tf)
        a = atrs.get(tf)
        L.append(f"  {TF_AR.get(tf, tf)}: {icon} RSI {r:.0f}" if r is not None
                 else f"  {TF_AR.get(tf, tf)}: {icon}")
        if a is not None:
            L[-1] += f" · ATR {a:.1f}"
    _bd, _bw, _bm = _market_bias(trends)
    L.append(f"  → إجماع: <b>{_bw}</b> ({dn}هـ · {up}ص)")
    L.append("")

    # --- 4. structure ---
    L.append("<b>٤) البنية</b>")
    sr = _structure_read(_tdir, _tagree)
    if sr:
        L.append(f"  {sr}")
    with suppress(Exception):
        b1 = bars("1h", 200)
        hh, ll = pivots(b1, 3, 3)
        if len(hh) >= 2 and len(ll) >= 2:
            L.append(f"  آخر قمم: {' · '.join(num(x) for x in hh[-3:])}")
            L.append(f"  آخر قيعان: {' · '.join(num(x) for x in ll[-3:])}")
    L.append("")

    # --- 5. levels with strength ---
    L.append("<b>٥) المقاومة والدعم</b>")
    L += _levels_with_strength(live) or ["  —"]
    L.append("")

    # --- 6. zones ---
    L.append("<b>٦) مناطق العرض والطلب</b>")
    if sell_z:
        L.append("  عرض (بيع): " + " · ".join(f"{num(p)} ({n} لمسة)"
                                              for p, n in sell_z[:4]))
    if buy_z:
        L.append("  طلب (شراء): " + " · ".join(f"{num(p)} ({n} لمسة)"
                                              for p, n in buy_z[:4]))
    if not sell_z and not buy_z:
        L.append("  —")
    L.append("")

    # --- 7. liquidity ---
    L.append("<b>٧) السيولة</b>")
    if liq_hi:
        L.append("  فوق (ستوبات البائعين): " +
                 " · ".join(num(x) for x in liq_hi[:3]))
    if liq_lo:
        L.append("  تحت (ستوبات الشاريين): " +
                 " · ".join(num(x) for x in liq_lo[:3]))
    if not liq_hi and not liq_lo:
        L.append("  —")
    L.append("")

    # --- 8. fibonacci ---
    L.append("<b>٨) فيبوناتشي</b>")
    fr = fib_levels(live)
    if fr:
        d = "هابط" if fr["direction"] == "down" else "صاعد"
        L.append(f"  موجة {d}: {num(fr['bottom'])} ← {num(fr['top'])}")
        for l in fr["levels"]:
            mark = " ← السعر" if (fr.get("nearest_above") and
                                  abs(l["price"] - fr["nearest_above"]["price"]) < 1) or \
                                 (fr.get("nearest_below") and
                                  abs(l["price"] - fr["nearest_below"]["price"]) < 1) else ""
            L.append(f"    {l['ratio']*100:.1f}% → {num(l['price'])}{mark}")
        L.append(f"  امتداد 127% → {num(fr['extensions']['1.272'])} · "
                 f"161% → {num(fr['extensions']['1.618'])}")
    else:
        L.append("  —")
    L.append("")

    # --- 9. divergence ---
    L.append("<b>٩) الدايفرجنس</b>")
    dv = divergence_read()
    if dv:
        for x in dv:
            L.append(f"  {x['text']}")
    else:
        L.append("  ما في دايفرجنس واضح حالياً.")
    L.append("")

    # --- 10. the three scenarios (the map's own engine) ---
    L.append("<b>١٠) السيناريوهات</b>")
    p = None
    with suppress(Exception):
        p = plan(m)
    adx_v = None
    with suppress(Exception):
        b15 = closed(bars("15m", 300), "15m")
        adx_v = adx_series(b15)[-1] if b15 else None
    a = map_analysis(m, live, res, sup, p, adx_v) if live > 0 else None
    if a:
        L.append(f"  الميل: <b>{a['bias']}</b>")
        for i, s in enumerate(a["scenarios"], 1):
            arrow = "🔴" if s["side"] == "short" else "🟢"
            L.append(f"  {i}. {arrow} <b>{s['name']}</b> ({s.get('tag','')})")
            L.append(f"     مشغّل {num(s['trigger'])} · وقف {num(s['stop'])} · "
                     f"هدف {num(s['target'])} · R:R {s['rr']:.2f}")
        L.append(f"  🎯 الحكم: {a['verdict']}")
    L.append("")

    # --- 11. the playbook ---
    L.append("<b>١١) إيمتى تشتري وإيمتى تبيع</b>")
    if a:
        for side_key, side_lbl in (("sell", "🔴 البيع"), ("buy", "🟢 الشراء")):
            if a[side_key]:
                L.append(f"  {side_lbl}:")
                for pl in a[side_key][:3]:
                    L.append(f"    • {pl['kind']} — {pl['when']}: دخول {num(pl['entry'])} · "
                             f"وقف {num(pl['stop'])} · هدف {num(pl['target'])} · "
                             f"R:R {pl['rr']:.2f}")
                    if pl.get("ladder"):
                        rungs = " · ".join(
                            f"{i + 1}) {num(r['level'])} (+${r['gain_usd']:.0f})"
                            for i, r in enumerate(pl["ladder"]))
                        L.append(f"       🎯 سلّم الأهداف: {rungs}")
    L.append("")

    # --- 12. the news that moves gold vs the dollar (same source as the card) ---
    # The owner asked the daily read to carry news too. Same `_news_items_merged`
    # the card uses, so the two surfaces can never quote different headlines; the
    # lean line reuses `_news_context`, so the daily read, the card and the map
    # all read the news against the SAME direction (`_trend_side`).
    items = _news_items_merged()
    if items:
        L.append("<b>١٢) الأخبار (تأثر الذهب/الدولار)</b>")
        seen_t: set[str] = set()
        for it in items[:3]:
            tag, title = it[0], it[1]
            when = it[2] if len(it) > 2 else ""
            key = str(title)[:40]
            if key in seen_t:
                continue
            seen_t.add(key)
            stamp = f" <i>({esc(str(when))})</i>" if when else ""
            L.append(f"  {esc(str(tag))} {esc(str(title)[:100])}{stamp}")
        nl = _news_context(_trend_side(m))
        if nl:
            L.append(f"  {nl}")
        L.append("  <i>معلومة فقط — مو إشارة دخول.</i>")
        L.append("")

    # --- 13. the honest note (the owner's one non-negotiable) ---
    L.append("<b>١٣) ملاحظة الصدق</b>")
    L.append(f"  {a['honesty'] if a else 'قراءة آلية — ما في ضمان. الوقف إلزامي.'}")
    L.append("")
    L.append("<i>قراءة آلية من بيانات السوق الحيّة — مو نصيحة مالية · الوقف إلزامي دايماً.</i>")
    return "\n".join(L)


def _trade_brief(s: dict, m: dict, live: float, res: list[float],
                 sup: list[float], adx_v: float | None,
                 struct_read: str | None, gate: dict | None = None) -> dict:
    """WHY this trade, WHAT fires it, WHAT kills it, and how good it is.

    The owner asked for the argument behind every price: a number with no
    reason is a tip, and a tip is what this desk refuses. Every clause below is
    a figure the desk already measured -- the frame tally, the level's touch
    count, ADX, RSI, the R:R -- so he can disagree with a REASON instead of a
    number he has no way to check.

    `grade` is deliberately harsh. A needs all three: the frames agree, the
    level is proven (>= 10 touches), the trend is real (ADX >= 25). The backtest
    win rate is ~35%, so a desk that graded its own setups generously would be
    lying to its owner -- there is no A+ on purpose.
    """
    d = 1 if s["direction"] == "long" else -1
    long_side = d == 1
    trends = m.get("trends") or {}
    rsis = m.get("rsis") or {}
    up = sum(1 for tf in FRAMES if trends.get(tf) == 1)
    dn = sum(1 for tf in FRAMES if trends.get(tf) == -1)
    agree, against = (up, dn) if long_side else (dn, up)
    side_txt = "الصعود" if long_side else "الهبوط"
    stop = s["stop"]
    r15 = rsis.get("15m")

    basis = s.get("basis")
    kind = s.get("basis_kind") or "reject"
    touches = None
    if basis is not None:
        with suppress(Exception):
            b1 = bars("1h", 300)
            tol = max(1.0, (atr(b1) or 1.0) * 0.25)
            touches = _touches(basis, b1, tol)

    # ---- WHY: the argument the price is making --------------------------
    why: list[str] = []
    why.append(f"الفريمات: {agree}/6 مع {side_txt}"
               + (f" · {against}/6 ضدّك" if against else " · ولا فريم ضدّك"))
    if kind == "break" and basis is not None:
        why.append(f"كسر {num(basis)} بإغلاق — المستوى اللي كان حابس الحركة "
                   "انفتح، والاتجاه صار عنده طريق")
    elif kind == "reject" and basis is not None:
        if touches is None:
            t = ""
        elif touches >= 10:
            t = f" ({touches} لمسة — مستوى مُثبت)"
        else:
            t = f" ({touches} لمسة بس — مستوى جديد، مو مُثبت)"
        why.append(f"{num(basis)} انرفض قبل{t} — السعر رجع عنه، "
                   "فالحد يلي وقّفه لسا واقف")
    elif kind == "market" and agree < CONFIRM_FRAMES:
        why.append("دخول عكس الاتجاه من السعر الحالي — صيد ارتداد، مو ركوب ترند")
    else:
        why.append("دخول مع الاتجاه بالسعر الحالي، بلا انتظار مستوى")
    if isinstance(adx_v, (int, float)):
        why.append(f"ADX {adx_v:.0f} — "
                   + ("ترند قوي" if adx_v >= 25 else
                      "ترند ضعيف" if adx_v >= 20 else "بلا ترند"))
    if struct_read:
        why.append(struct_read.replace("البنية (1س): ", "البنية: "))
    if isinstance(r15, (int, float)):
        if long_side and r15 >= 70:
            why.append(f"⚠️ RSI 15د {r15:.0f} — متشبّع شراء، يعني الشراء متأخر")
        elif long_side and r15 <= 45:
            why.append(f"RSI 15د {r15:.0f} — السعر تراجع، سعر دخول أفضل")
        elif not long_side and r15 <= 30:
            why.append(f"⚠️ RSI 15د {r15:.0f} — متشبّع بيع، يعني البيع متأخر")
        elif not long_side and r15 >= 55:
            why.append(f"RSI 15د {r15:.0f} — ارتداد لفوق، سعر بيع أفضل")

    # ---- CONDITIONS: what must happen for this to be real ---------------
    conds: list[str] = []
    if kind == "break" and basis is not None:
        conds.append(f"إغلاق شمعة {'فوق' if long_side else 'تحت'} "
                     f"{num(basis)} — اللمس لحاله مو كسر")
    elif kind == "reject" and basis is not None:
        conds.append(f"السعر يوصل {num(basis)} ويغلق راجع "
                     f"{'فوقه' if long_side else 'تحته'} — رفض واضح")
        conds.append("الشمعة تكون مكتملة، مو عم تتشكّل")
    else:
        conds.append("الفريمات تبقى معك وقت التنفيذ")
    if isinstance(r15, (int, float)) and long_side and r15 >= 70:
        conds.append("الأفضل تنتظر RSI ينزل تحت 70 قبل التنفيذ")
    if isinstance(r15, (int, float)) and not long_side and r15 <= 30:
        conds.append("الأفضل تنتظر RSI يطلع فوق 30 قبل التنفيذ")
    spread = (m.get("q") or {}).get("spread")
    conds.append(f"السبريد طبيعي وقت الدخول (هلّق {num(spread)})")

    # ---- INVALIDATION: what makes the idea dead -------------------------
    inval: list[str] = [
        f"إغلاق {'تحت' if long_side else 'فوق'} {num(stop)} — هاد الوقف، والفكرة ميتة"]
    if basis is not None:
        inval.append(f"إغلاق عكس الصفقة ورا {num(basis)} قبل ما تنطلق "
                     "— الإعداد انلغى، ما تعاند")
    if agree >= CONFIRM_FRAMES:
        inval.append(f"الفريمات تنزل تحت {CONFIRM_FRAMES}/6 معك — الإعداد ضعف، "
                     "ما تكبّر الحجم")
    else:
        inval.append(f"الفريمات تزيد ضدّك فوق {len(FRAMES) - CONFIRM_FRAMES}/6 "
                     "— الاتجاه تثبّت ضدّ الفكرة")

    # ---- GRADE ----------------------------------------------------------
    # The frames are the FIRST word, not one of three: a setup that the tape
    # does not lean with cannot be graded well however good its level looks.
    # A reversal bet against 5/6 frames is a "needs proof" trade, and calling
    # it B because the level is proven would sell the owner a story.
    proven = bool(touches and touches >= 10)
    trending = isinstance(adx_v, (int, float)) and adx_v >= 25
    if agree >= 5 and proven and trending:
        grade, grade_why = "A", "الفريمات متفقة · المستوى مُثبت · ترند قوي"
    elif agree >= 4 and (proven or trending):
        grade, grade_why = "B", "الفريمات معك بس شرط ناقص — إعداد مقبول، مو مثالي"
    elif agree >= 4:
        grade, grade_why = "B", ("الفريمات معك، بس المستوى مو مُثبت والترند مو قوي "
                                 "— إعداد مقبول، مو مثالي")
    else:
        grade, grade_why = "C", (f"عكس الاتجاه ({agree}/6 معك) — إعداد بيحتاج "
                                 "إثبات، خفّف الحجم أو اقعد برا")

    # A setup you cannot reach today is a resting order, not a trade now. The
    # grade answers "take it?", so a far entry cannot wear an A -- an A beside
    # "بعيد 148 نقطة" would read as a green light.
    dist_pts = abs(s["entry"] - live)
    atr_1h = (m.get("atrs") or {}).get("1h")
    waiting = dist_pts > 0.25 * (atr_1h or 0)
    if waiting and grade == "A":
        grade = "B"
        grade_why = (f"الإعداد قوي، بس الدخول بعيد {dist_pts:.0f} نقطة — "
                     "طلب معلّق، مو صفقة هلّق")

    gates = None
    if gate:
        r = gate.get("readings") or {}
        failed = set(gate.get("failed") or ())

        def _num(v, dp: int, suffix: str = "") -> str:
            return f"{v:.{dp}f}{suffix}" if isinstance(v, (int, float)) else "—"

        atr_p = r.get("atr_pct")
        gates = [
            {"name": "ADX", "ok": "ADX" not in failed,
             "val": _num(r.get("adx"), 0)},
            {"name": "ATR", "ok": "ATR" not in failed,
             "val": _num(atr_p * 100 if isinstance(atr_p, (int, float)) else None,
                         2, "%")},
            {"name": "MACD", "ok": "MACD" not in failed,
             "val": _num(r.get("macd_hist"), 2)},
            {"name": "RSI", "ok": "RSI" not in failed,
             "val": _num(r.get("rsi"), 0)},
        ]

    # The same distance in 1h ATRs, so "far" is measured against today's
    # volatility and not a fixed number of points.
    dist_atr = (dist_pts / atr_1h) if isinstance(atr_1h, (int, float)) \
        and atr_1h > 0 else None
    return {"why": why, "conditions": conds, "invalidates": inval,
            "grade": grade, "grade_why": grade_why, "touches": touches,
            "r15": r15, "gates": gates,
            "dist_pts": dist_pts, "dist_atr": dist_atr,
            "waiting": waiting}


def map_analysis(m: dict, live: float, res: list[float], sup: list[float],
                 plan_d: dict | None, adx_v: float | None) -> dict:
    """The analysis the owner asked for -- the SAME shape as the read I write by
    hand: a stated bias, THREE named scenarios (continuation / retrace /
    reversal), a when-to-buy / when-to-sell playbook, and an honest note.

    It is deliberately NOT the desk's card. The card shows two conditional
    breakouts; this names the three ways the tape can go and prices each one,
    the way a person would talk it through. Prices still come from _sized() so
    nothing here is a number the desk would not stand behind.
    """
    trends = m["trends"]
    rsis = m.get("rsis") or {}
    r15 = rsis.get("15m")

    # The side comes from ONE producer (_trend_side), so the map's bias, the
    # scenario card's news line and the divergence tell can never lean two ways
    # on the same tape. `bside` stays "sell"/"buy" for the verdict below;
    # `side` is the canonical "short"/"long" the news/divergence helpers take.
    side = _trend_side(m)
    bside = "sell" if side == "short" else "buy" if side == "long" else None
    # The bias WORD comes from the SAME producer the read card and the report
    # use, so "الميل" cannot read "مائل للهبوط" here while the card says "عرضي"
    # on one tape -- the owner caught exactly that.
    bias_dir, bias, _mark = _market_bias(trends)
    down = bias_dir != 1

    # --- the three named scenarios: continuation, retrace, reversal ---
    # "مع الاتجاه · الأرجح" is a CLAIM of preference; it is only true when the
    # frames actually lean. On a tie both continuations are neutral, and calling
    # one of them "the likely one" would be the map inventing an edge.
    if bias_dir in (-1, 1):
        cont_tag, cnt_tag = "مع الاتجاه · الأرجح", "مضاد · نصّ الحجم"
    else:
        cont_tag = cnt_tag = "متوازن — بلا أفضلية"
    scen: list[dict] = []

    # One structure read, shared by every brief below: the scenarios and the
    # playbook must quote the SAME sentence about the same swings.
    struct_read = _structure_read(*_trend_dir(trends))

    # The quality gate, read ONCE on the 15m frame, so every scenario carries the
    # same four readings and a failed gate is NAMED rather than silently ignored
    # -- the desk refuses a trade on a failed gate, so the page must say which
    # gate would refuse it instead of showing a priced trade with no caveat.
    gate_by_side: dict[str, dict] = {}
    with suppress(Exception):
        b15g = bars("15m", 300)
        for _sd in ("long", "short"):
            gate_by_side[_sd] = filter_status(_sd, b15g)

    # The 15m volatility is measured ONCE for the whole read and handed to every
    # _sized() below: the stop buffer is the same number for every setup on this
    # page, and re-reading the frame per setup would be the same figure bought
    # several times -- and could differ mid-read.
    stop_buf = _stop_buffer(live, None)
    # ...and the 1h swing once too: the ladder's fib rungs and the fibo section
    # must describe the SAME swing, so one read serves both.
    fib_d: dict = {}
    with suppress(Exception):
        fib_d = fib_levels(live)

    def scen_add(direction: str, entry: float, basis: float | None,
                 bkind: str, name: str, tag: str, targets: list[float],
                 stop_level: float | None) -> None:
        s = _sized(entry, direction, stop_level, buffer=stop_buf)
        s["basis"] = basis
        s["basis_kind"] = bkind
        lad = _target_ladder(direction, entry, s["stop"], res, sup,
                             s["gain_usd"], fib_d)
        if lad:
            s["ladder"] = lad
        s.update(_trade_brief(s, m, live, res, sup, adx_v, struct_read,
                              gate_by_side.get(direction)))
        # The strength is computed from the FINAL dict -- after the brief, so it
        # scores the touches/gates/R:R the card will actually print, not the
        # inputs they were derived from.
        s["strength"] = signal_strength(s, m, adx_v)
        scen.append({"side": direction, "name": name, "tag": tag,
                     "trigger": entry, "targets": targets, **s})

    if down:
        if sup:
            scen_add("short", sup[0] - BREAK_EPS, sup[0], "break",
                     "استمرار الهبوط", cont_tag, sup[1:4], sup[0])
            scen_add("long", live, None, "market",
                     "ارتداد تصحيحي (قصير)", cnt_tag,
                     ([res[0]] if res else []), sup[0])
        if res:
            scen_add("long", res[0] + BREAK_EPS, res[0], "break",
                     "انعكاس صاعد", "يحتاج إثبات", res[1:4], res[0])
    else:
        if res:
            scen_add("long", res[0] + BREAK_EPS, res[0], "break",
                     "استمرار الصعود", cont_tag, res[1:4], res[0])
            scen_add("short", live, None, "market",
                     "ارتداد تصحيحي (قصير)", cnt_tag,
                     ([sup[0]] if sup else []), res[0])
        if sup:
            scen_add("short", sup[0] - BREAK_EPS, sup[0], "break",
                     "انكاس هابط", "يحتاج إثبات", sup[1:4], sup[0])

    # --- the playbook: WHEN to sell and WHEN to buy, each priced ---
    # Each entry also carries WHY it is a trade, the CONDITIONS that fire it and
    # what KILLS it. The owner asked for the argument, not just a price: a
    # number with no reason is a tip, and a tip is what this desk refuses.
    sell: list[dict] = []
    buy: list[dict] = []

    def with_ladder(direction: str, entry: float, s: dict,
                    basis: float | None = None,
                    bkind: str = "reject") -> dict:
        lad = _target_ladder(direction, entry, s["stop"], res, sup,
                             s["gain_usd"], fib_d)
        out = {**s, "ladder": lad} if lad else dict(s)
        out["basis"] = basis
        out["basis_kind"] = bkind
        out.update(_trade_brief(out, m, live, res, sup, adx_v, struct_read,
                                gate_by_side.get(direction)))
        # Same reason as scen_add: the playbook rows are the SAME setups the
        # Signals tab lists, so a row with no strength would be the one card on
        # the page without a score.
        out["strength"] = signal_strength(out, m, adx_v)
        return out

    if res:
        s = _sized(res[0], "short", res[0], buffer=stop_buf)
        sell.append(with_ladder("short", res[0],
                                {"kind": "بيع ارتداد (متحفّظ)",
                                 "when": f"لمس {num(res[0])} ورفض", **s},
                                basis=res[0], bkind="reject"))
    if sup:
        s = _sized(sup[0] - BREAK_EPS, "short", sup[0], buffer=stop_buf)
        sell.append(with_ladder("short", sup[0] - BREAK_EPS,
                                {"kind": "بيع كسر (اختراقي) ⭐",
                                 "when": f"كسر {num(sup[0])} بإغلاق", **s},
                                basis=sup[0], bkind="break"))
    if plan_d and plan_d.get("direction") == "short":
        s = _sized(live, "short", min(res) if res else None, buffer=stop_buf)
        sell.append(with_ladder("short", live,
                                {"kind": "بيع فوري (مع الاتجاه)",
                                 "when": "بالسعر الحالي", **s},
                                basis=None, bkind="market"))
    if sup:
        s = _sized(sup[0], "long", sup[0], buffer=stop_buf)
        buy.append(with_ladder("long", sup[0],
                               {"kind": "شراء عند الدعم",
                                "when": f"لمس {num(sup[0])} ورفض", **s},
                               basis=sup[0], bkind="reject"))
    if res:
        s = _sized(res[0] + BREAK_EPS, "long", res[0], buffer=stop_buf)
        buy.append(with_ladder("long", res[0] + BREAK_EPS,
                               {"kind": "شراء اختراق",
                                "when": f"إغلاق فوق {num(res[0])}", **s},
                               basis=res[0], bkind="break"))

    # --- the plain-spoken verdict ---
    # "بوضوح" is earned only when the frames actually agree (a direction, not a
    # lean). On a 4/6 tilt the honest word is "مائل" -- the same word the card
    # and the report print, so no surface claims more certainty than the tape.
    clear = bias_dir in (-1, 1)
    if bside == "sell" and isinstance(r15, (int, float)) and r15 <= 30:
        verdict = ("الاتجاه معك للبيع، بس السعر واقف عند القاع ومتشبّع — "
                   "الأحلى بيع ارتداد، مو بيع فوري هون.")
    elif bside == "sell":
        verdict = ("الاتجاه هابط بوضوح — البيع مع الاتجاه هو الأفضل إحصائياً."
                   if clear else
                   "الميل للهبوط — الأفضل بيع مع الميل من مستوى، مو مطاردة.")
    elif bside == "buy" and isinstance(r15, (int, float)) and r15 >= 70:
        verdict = ("الاتجاه صاعد، بس السعر متشبّع شراء — "
                   "الأحلى شراء عند ارتداد، مو مطاردة.")
    elif bside == "buy":
        verdict = ("الاتجاه صاعد بوضوح — الشراء مع الاتجاه هو الأفضل إحصائياً."
                   if clear else
                   "الميل للصعود — الأفضل شراء مع الميل من مستوى، مو مطاردة.")
    else:
        verdict = "التايب مذبذب بلا اتجاه واضح — الأفضل الوقوف جانباً أو اللعب عالنطاق."
    if isinstance(adx_v, (int, float)) and adx_v < ADX_MIN:
        verdict = ("ADX منخفض — بلا ترند واضح. الأفضل اللعب عالنطاق "
                   "(اشترِ عند الدعم · بِع عند المقاومة) أو الوقوف جانباً.")

    # --- the honest note (the owner's one non-negotiable) ---
    if isinstance(r15, (int, float)) and r15 <= 30 and bside == "sell":
        honesty = (f"السوق متشبّع بيع بشدّة (RSI 15د {r15:.0f}). البيع مع الاتجاه "
                   "رابح إحصائياً، بس الدخول عند RSI تحت 30 هو أضعف شريحة. يعني: "
                   "البيع صحيح بس متأخر — خفّف الحجم أو اقعد برا.")
    elif isinstance(r15, (int, float)) and r15 >= 70 and bside == "buy":
        honesty = (f"السوق متشبّع شراء بشدّة (RSI 15د {r15:.0f}). الشراء مع الاتجاه "
                   "رابح إحصائياً، بس الدخول عند RSI فوق 70 هو أضعف شريحة. يعني: "
                   "الشراء صحيح بس متأخر — خفّف الحجم أو اقعد برا.")
    else:
        honesty = ("ما في ضمان — هاد قراءة آلية من بيانات السوق الحيّة، "
                   "والقرار قرارك. الوقف إلزامي دايماً.")

    return {"bias": bias, "side": bside, "verdict": verdict, "honesty": honesty,
            "news_note": _news_context(side),
            "scenarios": scen, "sell": sell, "buy": buy}


def map_insights(m: dict, live: float, res: list[float], sup: list[float],
                 emas: dict, news: list[dict]) -> list[dict]:
    """The analyst's EYE: the things I notice reading the tape that a fixed
    template does not -- each one a plain sentence, each one earned by a number.

    This is the honest answer to "can the map be as flexible as you?". It cannot
    think, but it CAN look at the same tells I look at and say them out loud:
      * a divergence between momentum and price (RSI higher low while price makes
        a lower low) -- the first sign a fall is tiring;
      * price sitting on an average (a hair-trigger 6/6 tilt that a few points
        would flip);
      * a level that price keeps respecting (a wall) vs a thin one;
      * the day's range position -- at the extreme, where late entries are worst;
      * a stretch far from the average (price is extended, a snap-back is due);
      * news that argues with the tape (dollar up / yields up vs gold down).
    Nothing here is a prediction or a probability: each is a FACT with its number,
    and the desk's own rules still decide the trades. No conviction is invented.
    """
    out: list[dict] = []
    trends = m.get("trends") or {}
    up = sum(1 for tf in FRAMES if trends.get(tf) == 1)
    dn = sum(1 for tf in FRAMES if trends.get(tf) == -1)

    # --- momentum divergence: RSI turning while price makes a new extreme ----
    with suppress(Exception):
        for h in divergence_read():
            out.append({"kind": "دايفرجنس", "tone": "warn",
                        "text": h["text"] + " — أول إشارة إن الحركة عم تتعب."})

    # --- price resting on an average: the 6/6 tilt is a hair-trigger
    with suppress(Exception):
        f = _fragility(m)
        if f:
            side = f[0]
            out.append({"kind": "حساس", "tone": "info",
                        "text": (f"الاتجاه {side} {f[1]}/6 بس السعر ملزوق على المتوسط "
                                 f"(على بعد {f[2]:.2f}×ATR). يعني الاتجاه هشّ — شوية نقاط "
                                 "بتقلبو. لا تعاند المستوى هون.")})

    # --- the day's range position: at the extreme, late entries are worst
    with suppress(Exception):
        q = m["q"]
        hi, lo = q.get("high"), q.get("low")
        if isinstance(hi, (int, float)) and isinstance(lo, (int, float)) and hi > lo:
            pos = (live - lo) / (hi - lo) * 100
            if pos <= 10:
                out.append({"kind": "موقع", "tone": "warn",
                            "text": (f"السعر عند {pos:.0f}% من نطاق اليوم — قريب من "
                                     "قاعه. بيع هون = مطاردة؛ الأحلى تنتظر ارتداد لفوق "
                                     "أو كسر واضح.")})
            elif pos >= 90:
                out.append({"kind": "موقع", "tone": "warn",
                            "text": (f"السعر عند {pos:.0f}% من نطاق اليوم — قريب من "
                                     "قمتو. شراء هون = مطاردة؛ الأحلى تنتظر ارتداد لتحت.")})

    # --- a stretch far from the average: price is extended
    with suppress(Exception):
        e = emas.get("15m") or {}
        a15 = (m.get("atrs") or {}).get("15m")
        if e.get("e20") and a15:
            dist = abs(live - e["e20"]) / a15
            if dist >= 2.0:
                out.append({"kind": "تمدّد", "tone": "info",
                            "text": (f"السعر بعيد {dist:.1f}×ATR عن متوسطه 15د — "
                                     "متمدّد. السوق المتمدّد بيرجع للمتوسط غالباً قبل "
                                     "ما يكمل، فانتبه للمطاردة.")})

    # --- a level price keeps respecting: a wall
    with suppress(Exception):
        b1 = bars("1h", 300)
        tol = max(1.0, (atr(b1) or 1.0) * 0.25)
        near = (res[:1] or []) + (sup[:1] or [])
        for lv in near:
            t = _touches(lv, b1, tol)
            if t >= 20:
                out.append({"kind": "حيط", "tone": "info",
                            "text": (f"مستوى {num(lv)} لمسو السعر {t} مرة — حيط قوي. "
                                     "اختراقو بإغلاق معناها كلام كبير.")})

    # --- news that argues with the tape (dollar/yields up vs gold falling)
    with suppress(Exception):
        titles = " ".join((n.get("title") or "") for n in news)
        if dn >= 5 and ("الدولار" in titles or "الفائدة" in titles):
            out.append({"kind": "خبر", "tone": "info",
                        "text": ("الأخبار فيها قوة دولار/رفع فائدة — هاد بيدعم الهبوط "
                                 "على الذهب، فالبيع مع الاتجاه متسق مع الخبر.")})
        elif up >= 5 and ("الدولار" in titles or "الفائدة" in titles):
            out.append({"kind": "خبر", "tone": "warn",
                        "text": ("الأخبار فيها قوة دولار/رفع فائدة — هاد ضد الصعود. "
                                 "انتبه: الشراء مع الاتجاه هون ممكن يخالف الخبر.")})

    return out[:5]


def price_tick() -> dict:
    """A LIGHT read: just the live quote. One HTTP call, no frames, no news.

    The map page wants the price to feel instant, but map_payload() reads six
    frames plus the news feed -- far too heavy to run every few seconds on a
    free instance. This is the honest split: the NUMBER ticks every few seconds
    from here, the ANALYSIS refreshes on its own slower beat.
    """
    q = quote()
    live = float(q.get("mid") or q.get("last") or 0)
    return {"live": live, "state": q.get("marketState"),
            "spread": q.get("spread"),
            "dayDiffPercent": q.get("dayDiffPercent"),
            "ts": datetime.now(UTC).isoformat()}


# ========================================================================
# the investment waiting list -- a reservation, never a payment
# ========================================================================
# The owner asked for an investment tab with two products and a way to reserve
# a seat. What it must NOT do is hold money or pretend to: there is no payment
# path here, no card field, and the page says so twice. A reservation is a name
# and a phone number, which is the least needed to call the person back.
#
# Storage follows the desk's existing shape: a small JSON file on disk, carried
# in the pinned Telegram backup, so a free Render restart cannot lose a seat.
_SEATS_LOCK = threading.Lock()


def load_seats() -> dict:
    """{"smart": [...], "copy": [...]} -- every reservation, oldest first."""
    try:
        blob = json.loads(SEATS_PATH.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {"smart": [], "copy": []}
    if not isinstance(blob, dict):
        return {"smart": [], "copy": []}
    out: dict[str, list] = {"smart": [], "copy": []}
    for k in out:
        v = blob.get(k)
        if isinstance(v, list):
            out[k] = [r for r in v if isinstance(r, dict)]
    return out


def save_seats(seats: dict) -> None:
    tmp = SEATS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(seats, ensure_ascii=False), encoding="utf-8")
    tmp.replace(SEATS_PATH)


def seat_counts() -> dict:
    """The free seats left per product, as the page prints them."""
    s = load_seats()
    return {"smart": max(0, SEAT_CAP - len(s["smart"])),
            "copy": max(0, SEAT_CAP - len(s["copy"]))}


# ---------------------------------------------------------------------------
# The ads the owner runs on the app.
#
# A small list of cards: a headline, optional link, optional photo. The owner
# writes them from his panel; everyone who opens the app sees the active ones.
#
# Two storage decisions worth knowing:
#   * The list is a JSON file carried in the pinned backup, like every other
#     small state -- a free Render container has no disk.
#   * The PHOTO is not in that JSON. A phone photo base64'd into the blob would
#     make the pinned document megabytes long and re-upload it on every trade
#     that closed. Instead the bytes go to disk AND to Telegram as a document,
#     and the ad keeps the returned `file_id`: Telegram keeps the file, so the
#     photo survives a restart that wipes the disk, and the backup stays small.
# ---------------------------------------------------------------------------
_ADS_LOCK = threading.Lock()
_AD_IMG_CACHE: dict[str, bytes] = {}

# What a browser is allowed to show as an image. Checked by MAGIC BYTES, not by
# the name the uploader gave the file: a `.jpg` can hold anything, and serving
# an attacker's bytes from the app's own origin is the one thing a photo field
# must never do.
_AD_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "image/png", "png"),
    (b"\xff\xd8\xff", "image/jpeg", "jpg"),
    (b"GIF87a", "image/gif", "gif"),
    (b"GIF89a", "image/gif", "gif"),
)
_AD_WEBP = (b"RIFF", b"WEBP")


def _sniff_image(raw: bytes) -> tuple[str, str] | None:
    """(mime, ext) for a real image, or None. Magic bytes only."""
    for magic, mime, ext in _AD_MAGIC:
        if raw.startswith(magic):
            return mime, ext
    if len(raw) > 12 and raw.startswith(_AD_WEBP[0]) and raw[8:12] == _AD_WEBP[1]:
        return "image/webp", "webp"
    return None


def load_ads() -> list[dict]:
    """Every ad, newest first. A corrupt file reads as no ads, never a crash."""
    try:
        blob = json.loads(ADS_PATH.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return []
    rows = blob.get("ads") if isinstance(blob, dict) else blob
    if not isinstance(rows, list):
        return []
    out = []
    for r in rows:
        if isinstance(r, dict) and r.get("text"):
            out.append({"id": str(r.get("id") or ""),
                        "text": str(r.get("text") or "")[:280],
                        "url": str(r.get("url") or "")[:500],
                        "image": str(r.get("image") or ""),
                        "mime": str(r.get("mime") or ""),
                        "file_id": str(r.get("file_id") or ""),
                        "active": bool(r.get("active", True)),
                        "added_at": str(r.get("added_at") or "")})
    return out


def save_ads(ads: list[dict]) -> None:
    ADS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = ADS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps({"ads": ads}, ensure_ascii=False), encoding="utf-8")
    tmp.replace(ADS_PATH)


def ads_public() -> list[dict]:
    """The ads the APP shows: active ones only, with a usable image URL.

    The file_id is never handed to a browser -- it is a handle into the bot's
    own Telegram storage, and publishing it would let anyone fetch the file
    without the gate.
    """
    out = []
    for a in load_ads():
        if not a["active"]:
            continue
        out.append({"id": a["id"], "text": a["text"], "url": a["url"],
                    "has_image": bool(a["image"] or a["file_id"])})
    return out


def _ad_index(ads, ad_id) -> int:
    for i, a in enumerate(ads):
        if a["id"] == str(ad_id):
            return i
    return -1


def add_ad(text: str, url: str = "", raw: bytes | None = None) -> tuple[bool, str]:
    """Place an ad. `raw` is the optional photo, already read into memory."""
    text = " ".join((text or "").split())[:280]
    if len(text) < 3:
        return False, "نص الإعلان قصير — اكتب سطراً على الأقل."
    url = (url or "").strip()[:500]
    if url and not url.lower().startswith(("http://", "https://")):
        return False, "الرابط لازم يبدأ بـ http:// أو https://"
    mime, ext = ("", "")
    if raw:
        if len(raw) > ADS_MAX_IMG:
            return False, (f"الصورة كبيرة ({len(raw) // 1024} كيلو) — "
                           f"الحد {ADS_MAX_IMG // (1024 * 1024)} ميغا.")
        sniffed = _sniff_image(raw)
        if sniffed is None:
            return False, "الملف مش صورة — بدنا JPG أو PNG أو WebP أو GIF."
        mime, ext = sniffed
    with _ADS_LOCK:
        ads = load_ads()
        if len(ads) >= ADS_MAX:
            return False, f"في {ADS_MAX} إعلان — احذف واحد قبل ما تضيف."
        ad_id = uuid.uuid4().hex[:10]
        image = ""
        if raw:
            try:
                ADS_IMG_DIR.mkdir(parents=True, exist_ok=True)
                image = f"{ad_id}.{ext}"
                (ADS_IMG_DIR / image).write_bytes(raw)
            except OSError as exc:
                print(f"ad image write failed: {exc}", flush=True)
                image = ""
        ads.insert(0, {"id": ad_id, "text": text, "url": url, "image": image,
                       "mime": mime, "file_id": "", "active": True,
                       "added_at": _utcnow()})
        save_ads(ads)
    if raw and image:
        _ad_upload(ad_id, raw, f"ad-{ad_id}.{ext}")
    # A new ad is the owner SPEAKING to his readers, so every phone hears it --
    # and it is not the market talking, so the desk's silence switch does not
    # apply (`force`). A reader who muted the tape still wants the offer.
    _note_event("ad", "📣 إعلان جديد", text[:120], "/app")
    _push_doorbell(force=True)
    return True, "✅ انحط الإعلان — ظهر بالتطبيق."


def _ad_upload(ad_id: str, raw: bytes, name: str) -> None:
    """Keep a second copy of the photo in Telegram, so a wiped disk is survivable.

    Silent on failure: the ad is already placed and readable from disk, and a
    photo that could not be mirrored is not a reason to refuse the ad. If it
    DOES fail and the disk is later wiped, the ad shows text-only rather than
    breaking the page.
    """
    tg = _DESK_TG
    # `hasattr` rather than a plain None check: this is a best-effort mirror on
    # a path the owner is waiting on, so a client that is not a client (a stub
    # in a test, a half-initialised global) must be skipped, not raise.
    if tg is None or not hasattr(tg, "send_document"):
        return
    try:
        chat = _backup_chat()
        res = tg.send_document(chat, name, raw) or {}
        fid = ""
        doc = res.get("document") if isinstance(res, dict) else None
        if isinstance(doc, dict):
            fid = str(doc.get("file_id") or "")
        elif isinstance(res, dict):
            for ph in (res.get("photo") or []):
                if isinstance(ph, dict) and ph.get("file_id"):
                    fid = str(ph["file_id"])
        if fid:
            with _ADS_LOCK:
                ads = load_ads()
                i = _ad_index(ads, ad_id)
                if i >= 0:
                    ads[i]["file_id"] = fid
                    save_ads(ads)
    except Exception as exc:  # noqa: BLE001 - a mirror copy is best-effort
        print(f"ad image mirror skipped: {type(exc).__name__}", flush=True)


def ad_image(ad_id: str) -> tuple[bytes, str] | None:
    """(bytes, mime) for an ad's photo, from disk or from Telegram's copy."""
    ads = load_ads()
    i = _ad_index(ads, ad_id)
    if i < 0:
        return None
    a = ads[i]
    cached = _AD_IMG_CACHE.get(a["id"])
    if cached:
        return cached, a["mime"] or "image/jpeg"
    if a["image"]:
        try:
            raw = (ADS_IMG_DIR / a["image"]).read_bytes()
            sniffed = _sniff_image(raw)
            if sniffed:
                _AD_IMG_CACHE[a["id"]] = raw
                return raw, sniffed[0]
        except OSError:
            pass
    tg = _DESK_TG
    if a["file_id"] and tg is not None and hasattr(tg, "file_bytes"):
        try:
            raw = tg.file_bytes(a["file_id"])
            if raw:
                sniffed = _sniff_image(raw)
                if sniffed:
                    _AD_IMG_CACHE[a["id"]] = raw
                    return raw, sniffed[0]
        except Exception as exc:  # noqa: BLE001
            print(f"ad image fetch skipped: {type(exc).__name__}", flush=True)
    return None


def set_ad_active(ad_id: str, active: bool) -> tuple[bool, str]:
    """Show or hide an ad without deleting it -- a campaign he pauses."""
    with _ADS_LOCK:
        ads = load_ads()
        i = _ad_index(ads, ad_id)
        if i < 0:
            return False, "ما في هيك إعلان."
        ads[i]["active"] = bool(active)
        save_ads(ads)
    return True, "✅ ظهر الإعلان" if active else "⏸️ انخبّى الإعلان"


def delete_ad(ad_id: str) -> tuple[bool, str]:
    """Remove an ad and its photo."""
    with _ADS_LOCK:
        ads = load_ads()
        i = _ad_index(ads, ad_id)
        if i < 0:
            return False, "ما في هيك إعلان."
        gone = ads.pop(i)
        save_ads(ads)
    _AD_IMG_CACHE.pop(gone["id"], None)
    if gone["image"]:
        try:
            (ADS_IMG_DIR / gone["image"]).unlink()
        except OSError:
            pass
    return True, "🗑️ انحذف الإعلان."


def reserve_seat(kind: str, name: str, phone: str, email: str = "") -> dict:
    """Take one reservation. Returns {"ok", "left"} or {"ok": False, "error"}.

    Validation is deliberately strict on the phone and lenient on everything
    else: a reservation with no reachable number is a lost customer, while an
    odd-looking name is just a name.
    """
    kind = (kind or "").strip().lower()
    if kind not in ("smart", "copy"):
        return {"ok": False, "error": "نوع المنتج غير معروف."}
    name = " ".join((name or "").split())[:80]
    phone = "".join((phone or "").split())[:24]
    email = (email or "").strip()[:120]
    if len(name) < 2:
        return {"ok": False, "error": "الاسم قصير — اكتب اسمك."}
    digits = sum(1 for c in phone if c.isdigit())
    if digits < 7:
        return {"ok": False, "error": "رقم الهاتف ناقص — بدنا رقم نوصل فيه."}
    with _SEATS_LOCK:
        seats = load_seats()
        if len(seats[kind]) >= SEAT_CAP:
            return {"ok": False, "error": "المقاعد امتلأت — سجّلنا اهتمامك، بس ما في مقعد هلّق."}
        # A repeat reservation on the same number is the same person, not a new
        # seat: update the name and keep ONE row, or the count would inflate.
        existing = [r for r in seats[kind] if r.get("phone") == phone]
        if existing:
            existing[0]["name"] = name
            if email:
                existing[0]["email"] = email
        else:
            seats[kind].append({"name": name, "phone": phone, "email": email,
                                "at": datetime.now(UTC).isoformat(timespec="seconds")})
        save_seats(seats)
        left = max(0, SEAT_CAP - len(seats[kind]))
    return {"ok": True, "left": left}


# ========================================================================
# the advisor -- the engine's own numbers, explained
# ========================================================================
# The owner asked for a "المستشار" tab: a place to ask about gold and get an
# answer. The one rule that makes it worth having is that it may not invent a
# number. So the model is handed a FACTS block built from the same payload the
# cards read, and told that anything outside it is unknown. A model asked about
# gold with no facts will happily make up a price; a model told the price and
# told to stay inside it can still be wrong about interpretation, which is why
# the answer is labelled as an explanation of the desk's read, not a new one.
ADVISOR_MODEL = os.environ.get("DESK_ADVISOR_MODEL", "openai/gpt-oss-120b")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
ADVISOR_MAX_Q = 600          # a question, not an essay
ADVISOR_WINDOW_S = 3600
ADVISOR_MAX_CALLS = 40       # per window, per process -- the free tier's budget
_ADVISOR_CALLS: list[float] = []
_ADVISOR_LOCK = threading.Lock()


def _advisor_budget() -> bool:
    """True if one more call fits in this hour's window."""
    now = time.time()
    with _ADVISOR_LOCK:
        _ADVISOR_CALLS[:] = [t for t in _ADVISOR_CALLS
                             if now - t < ADVISOR_WINDOW_S]
        return len(_ADVISOR_CALLS) < ADVISOR_MAX_CALLS


def _advisor_spend() -> None:
    with _ADVISOR_LOCK:
        _ADVISOR_CALLS.append(time.time())


def advisor_facts(payload: dict) -> str:
    """The numbers the advisor is allowed to use, as plain lines.

    Built from the payload the page already received, so the advisor and the
    cards describe ONE tape. Written in Arabic because it is pasted into an
    Arabic answer -- a mixed-language fact sheet invites a mixed-language reply.
    """
    d = payload or {}
    lines: list[str] = []
    live = d.get("live")
    if live:
        lines.append(f"السعر الحالي: {num(live)}")
    if d.get("state"):
        lines.append("السوق: " + ("مفتوح" if d["state"] == "open" else "مسكّر"))
    tr = d.get("trends") or {}
    up = sum(1 for v in tr.values() if v == 1)
    dn = sum(1 for v in tr.values() if v == -1)
    lines.append(f"الفريمات: {up} صعود · {dn} هبوط من {len(tr) or 6}")
    for tf in ("1d", "4h", "1h", "15m"):
        t = tr.get(tf)
        r = (d.get("rsis") or {}).get(tf)
        if t is None and r is None:
            continue
        word = "صاعد" if t == 1 else "هابط" if t == -1 else "عرضي"
        # The LABEL must be the Arabic name, not the raw code. Handing over "1d"
        # let the model read it as "١د" = one MINUTE and describe the daily
        # frame as a small one -- a factual error the sheet itself caused.
        label = TF_AR.get(tf, tf)
        lines.append(f"فريم {label}: {word}"
                     + (f" · RSI {r:.0f}" if isinstance(r, (int, float)) else ""))
    if isinstance(d.get("adx"), (int, float)):
        lines.append(f"ADX 15د: {d['adx']:.0f}")
    p = d.get("plan")
    if p:
        lines.append(f"توصية المكتب: {'شراء' if p['direction'] == 'long' else 'بيع'} "
                     f"دخول {num(p['entry'])} · وقف {num(p['stop'])} · "
                     f"هدف {num(p['target'])} · R:R {p.get('rr', 0):.2f}")
    else:
        lines.append("توصية المكتب: بلا صفقة الآن — المحرّك رافض الدخول.")
        # The refusal has a stated cause in the engine; handing it over is what
        # stops the advisor inventing one (it once blamed "liquidity", a number
        # this desk does not measure).
        why_no = d.get("no_trade_why")
        if why_no:
            lines.append("سبب الرفض (حرفياً من المحرّك): " + str(why_no))
    tri = d.get("triple_zones") or {}
    if tri.get("buy"):
        z = tri["buy"][0]
        lines.append(f"أقوى منطقة شراء: {num(z['price'])} "
                     f"({z['frame_count']} فريم · {z['touches']} لمسة)")
    if tri.get("sell"):
        z = tri["sell"][0]
        lines.append(f"أقوى منطقة بيع: {num(z['price'])} "
                     f"({z['frame_count']} فريم · {z['touches']} لمسة)")
    b = d.get("best_trade")
    if b and b.get("strength"):
        lines.append(f"أفضل صفقة: {'شراء' if b['side']=='long' else 'بيع'} "
                     f"بقوة {b['strength']['score']}/100")
    res = d.get("res") or []
    sup = d.get("sup") or []
    if res:
        lines.append("مقاومات: " + " · ".join(num(x) for x in res[:3]))
    if sup:
        lines.append("دعوم: " + " · ".join(num(x) for x in sup[:3]))
    return "\n".join(lines)


ADVISOR_SYSTEM = (
    "أنت مستشار منصة AYZR للذهب (XAUUSD). تجاوب بالعربي السوري العامي، "
    "بجمل قصيرة وواضحة، بلا فصحى متكلّفة.\n"
    "قواعد صارمة:\n"
    "١. كل رقم تذكره لازم يكون موجود حرفياً ببلوك «أرقام السوق» تحت. ممنوع "
    "تخترع سعر أو مستوى أو مؤشر من عندك. إذا الرقم مو موجود، قول «ما عندي هالرقم».\n"
    "٢. ما تعطي وعد ربح ولا نسبة نجاح. القوة من ١٠٠ هي مجموع قياسات، مو احتمال.\n"
    "٣. إذا المكتب بلا صفقة، قول هيك بصراحة واشرح ليش — الرفض جزء من الشغل.\n"
    "٤. ذكّر بالوقف إذا حكيت عن دخول. بلا وقف ما في صفقة.\n"
    "٥. جوابك ٣-٦ جمل. بلا مقدمات ولا حشو.\n"
    "٦. ممنوع تعيد الأرقام بقائمة أو جدول بآخر الجواب — الأرقام بتظهر عالشاشة "
    "أصلاً. احكي عن معناها بس.\n"
    "٧. سبب الرفض لازم يكون من الأرقام المكتوبة قدامك حرفياً. ممنوع تخترع سبب "
    "ما في بالورقة (سيولة، أخبار، حجم تداول، توقيت جلسة) — إذا السبب مو مكتوب، "
    "قول «المحرّك رافض» وبلا تفسير من عندك.\n"
    "٨. ADX بيقيس قوة الاتجاه، مو التقلب. ATR هو التقلب. لا تخلط بينهم."
)


def advisor_ask(question: str, payload: dict) -> dict:
    """One question, one answer, grounded in the payload's own numbers.

    Returns {"ok": True, "answer": str} or {"ok": False, "error": str}. Every
    failure is named in Arabic and never leaks a key, a URL or a model name.
    """
    q = (question or "").strip()
    if not q:
        return {"ok": False, "error": "اكتب سؤالك أول."}
    if len(q) > ADVISOR_MAX_Q:
        return {"ok": False, "error": "السؤال طويل كتير — اختصرو."}
    key = os.environ.get("GROQ_API_KEY", "").strip()
    if not key:
        return {"ok": False, "error": "المستشار مو موصول هلّق."}
    if not _advisor_budget():
        return {"ok": False,
                "error": "المستشار مشغول كتير هالساعة — جرّب بعد شوي."}
    facts = advisor_facts(payload)
    body = json.dumps({
        "model": ADVISOR_MODEL,
        "messages": [
            {"role": "system", "content": ADVISOR_SYSTEM},
            {"role": "system", "content": "أرقام السوق الحالية:\n" + facts},
            {"role": "user", "content": q},
        ],
        "max_tokens": 400,
        "temperature": 0.4,
    }).encode()
    _advisor_spend()
    req = urllib.request.Request(
        GROQ_URL, data=body,
        headers={"Authorization": f"Bearer {key}",
                 "Content-Type": "application/json",
                 # Cloudflare in front of the API answers a bare urllib request
                 # with 403/1010 before the key is ever read, so the client must
                 # look like a client. Without this every ask failed while curl
                 # succeeded -- the same key, the same body.
                 "User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            got = json.loads(r.read().decode())
        ans = ((got.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        ans = ans.strip()
        if not ans:
            return {"ok": False, "error": "المستشار ما ردّ — جرّب صيغة تانية."}
        return {"ok": True, "answer": ans}
    except Exception as exc:  # noqa: BLE001 - never leak the internals to the page
        print(f"advisor failed: {type(exc).__name__}", flush=True)
        return {"ok": False, "error": "المستشار ما قدر يجاوب هلّق — جرّب بعد شوي."}


def map_payload() -> dict:
    """Every number the live map page needs, in ONE read.

    The web page must not re-derive anything: supply/demand zones, liquidity,
    the scenario trades and the plan all come from the same functions the
    Telegram cards call, so the page can never disagree with the bot. The page
    is a VIEW of the desk, not a second engine.

    Everything is JSON-serialisable (plain floats/strings/lists) and every
    sub-read is individually guarded: one dead frame or feed degrades that
    section to an empty list, it never blanks the page.
    """
    m = read_market()
    q, live = m["q"], m["live"]
    res, sup = _levels(live) if live > 0 else ([], [])
    sell_z, buy_z = _zones(live) if live > 0 else ([], [])
    liq_hi, liq_lo = _liquidity(live) if live > 0 else ([], [])
    # The map's DISPLAY levels are sticky: unioned with every level the page has
    # already named, so a refresh never drops one. The plan and the scenarios
    # below keep the FRESH levels -- a trade must not fire off a stale level.
    sticky = (_sticky_map(live, res, sup, sell_z, buy_z, liq_hi, liq_lo)
              if live > 0 else
              {"res": [], "sup": [], "sell": [], "buy": [],
               "liq_above": [], "liq_below": []})

    # The live plan (the same dict the action card shows), if one exists now.
    # Read through plan_check so the REFUSAL's own reason travels with the
    # payload: the advisor may explain a "no trade", never invent one.
    p = None
    no_trade_why = None
    with suppress(Exception):
        pc = plan_check(m)
        p = pc["plan"]
        if p is None:
            no_trade_why = pc.get("detail") or None

    # Scenario trades, priced by _sized() exactly as card_scenarios does. A
    # trigger too far to reach is emitted UNPRICED (reachable=False, no stop or
    # target) so the page names the level without quoting a trade the market
    # cannot reach -- the same guard the Telegram cards read.
    scen: list[dict] = []
    atr_1h = (m.get("atrs") or {}).get("1h")
    if live > 0:
        _sdir, _sagree = _trend_dir(m.get("trends") or {})
        _struct = _structure_read(_sdir, _sagree)

        def _scen_brief(direction: str, entry: float, level: float | None,
                        kind: str, s: dict) -> dict:
            # Same argument every other priced setup carries, so a page that
            # falls back to these (a failed analysis layer) still shows WHY.
            # An unreachable trigger carries no price, so it carries no brief.
            if "direction" not in s:
                return s
            s = dict(s, basis=level, basis_kind=kind)
            s.update(_trade_brief(s, m, live, res, sup, adx_v=None,
                                  struct_read=_struct))
            return s

        if res:
            trig = res[0] + BREAK_EPS
            reach = _scen_is_reachable(live, trig, atr_1h)
            s = _sized(trig, "long", res[0]) if reach else {}
            scen.append(_scen_brief("long", trig, res[0], "break",
                                    {"side": "long", "trigger": trig,
                                     "level": res[0],
                                     "next": res[1] if len(res) > 1 else None,
                                     "reachable": reach, **s}))
        if sup:
            trig = sup[0] - BREAK_EPS
            reach = _scen_is_reachable(live, trig, atr_1h)
            s = _sized(trig, "short", sup[0]) if reach else {}
            scen.append(_scen_brief("short", trig, sup[0], "break",
                                    {"side": "short", "trigger": trig,
                                     "level": sup[0],
                                     "next": sup[1] if len(sup) > 1 else None,
                                     "reachable": reach, **s}))

    # EMAs per frame -- the levels the owner reads against the price. The raw
    # bars are kept so the report below reuses them (ONE tape read per frame).
    emas: dict = {}
    frame_bars: dict = {}
    for tf in FRAMES:
        with suppress(Exception):
            b = bars(tf, 300)
            c = [x["close"] for x in b]
            frame_bars[tf] = closed(b, tf)
            emas[tf] = {"e20": _ema_last(c, 20), "e50": _ema_last(c, 50)}

    # The late-entry caveat for the live plan, from the ONE helper every card
    # uses, so the page cannot show a late entry without saying so.
    side = None
    if p:
        side = "sell" if p["direction"] == "short" else "buy"
    note = _late_note(side, (m.get("rsis") or {}).get("15m"))

    # News: information only, same source the news card shows.
    news: list[dict] = []
    with suppress(Exception):
        for it in _news_items_merged()[:8]:
            if len(it) == 3:
                news.append({"tag": it[0], "title": it[1], "when": it[2]})
            elif len(it) == 2:
                news.append({"tag": it[0], "title": it[1], "when": ""})

    try:
        b15 = closed(bars("15m", 300), "15m")
        adx_v = adx_series(b15)[-1] if b15 else None
    except Exception:  # noqa: BLE001
        adx_v = None

    # The analysis layer: bias, named scenarios, the buy/sell playbook, verdict.
    analysis = None
    with suppress(Exception):
        analysis = map_analysis(m, live, res, sup, p, adx_v)
        # The extra tells I read by hand: fibo levels and momentum divergence.
        analysis["fibo"] = fib_levels(live)
        analysis["fibo_line"] = fib_read(live)
        analysis["divergence"] = divergence_read()

    # The analyst's eye: the tells a template misses, each earned by a number.
    insights: list[dict] = []
    with suppress(Exception):
        insights = map_insights(m, live, res, sup, emas, news)

    # The full report -- the SAME engine the bot's "التحليل التفصيلي" card reads,
    # so the page and the card can never disagree. Guarded: a failure drops the
    # section, it never blanks the page. It gets the SAME sticky display levels
    # the page's own level list shows, so the report's "المستويات" cannot differ
    # from the "خريطة المستويات" right above it. Pass the reads we already have
    # so the page pays for ONE tape read, not two.
    report = None
    with suppress(Exception):
        report = report_payload(m, sticky["res"], sticky["sup"], frame_bars)

    # The owner's own read -- "قراءتي للسوق" -- as the SAME lines the Telegram
    # card prints, built from the tape already in hand. The page prints them
    # verbatim, so it cannot quietly show a shallower view than the bot: this
    # card carries the stance, the priced entries, the pivots and the honest
    # win-rate, none of which the report above contains.
    read: dict | None = None
    with suppress(Exception):
        read = {"lines": card_full(m).split("\n"), "card": "full"}

    # The DAILY report -- the thirteen numbered sections the bot sends once a
    # day. The owner asked for it on the page, and the only honest way is to
    # print the card's own lines: a second assembly would drift from the card
    # the first time a section is added to one and not the other.
    daily: dict | None = None
    with suppress(Exception):
        daily = {"lines": daily_analysis(m=m).split("\n")}

    # The scenarios the owner ARMED himself (`plans`). They live outside
    # plan()/scenarios() on purpose -- they are his levels, not the desk's --
    # so the page needs them passed explicitly or his own setups would be
    # invisible on the very page he shows his friends.
    armed: list[dict] = []
    with suppress(Exception):
        armed = [{"n": i, "direction": pl["direction"], "kind": pl["kind"],
                  "level": pl["level"], "label": pl.get("label") or "",
                  "targets": list(pl.get("targets") or []),
                  "stop": pl.get("stop"),
                  "conf": pl.get("conf") or "", "size": pl.get("size") or "",
                  "why": pl.get("why") or "",
                  # WHOSE scenario it is. Under PLAYBOOK_ONLY every armed plan
                  # comes from section 11, and the page says so -- the owner must
                  # be able to tell the desk's reading from his own hand.
                  "auto": bool(pl.get("auto"))}
                 for i, pl in enumerate(PLANS, 1)]

    # The strongest place to buy and to sell, from 15m + 4h + 1d. Built once
    # here so the home card and the map's own level list cannot name two
    # different "strongest" zones on one tape.
    tri: dict = {"buy": [], "sell": [], "frames": list(TRIPLE_FRAMES)}
    with suppress(Exception):
        tri = triple_zones(live)

    # The BEST trade on the board: the highest strength among EVERY priced
    # setup the desk stands behind -- the named scenarios AND the playbook rows.
    # Reading only the scenarios picked a 66/100 sell over an 81/100 buy sitting
    # in the same payload, which is the one thing a "best trade" box must never
    # do. It is chosen, never invented: if nothing is priced there is no best
    # trade, and the card says so instead of promoting a level to one.
    best: dict | None = None
    with suppress(Exception):
        pool: list[dict] = []
        seen_keys: set = set()
        for src in (((analysis or {}).get("scenarios") or []),
                    ((analysis or {}).get("sell") or []),
                    ((analysis or {}).get("buy") or [])):
            for s in src:
                if s.get("entry") is None or not s.get("strength"):
                    continue
                key = ((s.get("side") or s.get("direction")),
                       round(float(s["entry"]) * 100))
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                pool.append(s)
        if pool:
            # Order of preference, and each step is a promise the box makes:
            #   1. takeable NOW (`waiting` false) -- a setup 149 points away is a
            #      resting order, and calling it "the best trade now" would be a
            #      green light on something he cannot enter this minute;
            #   2. reachable today;
            #   3. the highest strength.
            top = max(pool, key=lambda s: (
                s.get("waiting") is False,
                s.get("reachable") is not False,
                s["strength"]["score"]))
            best = {k: top.get(k) for k in
                    ("side", "name", "tag", "entry", "stop", "target", "rr",
                     "risk_usd", "gain_usd", "grade", "grade_why", "strength",
                     "ladder", "why", "conditions", "invalidates", "touches",
                     "stop_from_level", "basis", "basis_kind", "reachable",
                     "r15", "gates", "dist_pts", "dist_atr", "waiting")}
            # Why THIS one and not the higher-scoring one, said out loud. A card
            # headed "best trade" that shows 63 while a 81 sits one tab away
            # looks like a bug unless the reason travels with it -- and the
            # reason is a fact about the tape, so the engine states it.
            stronger = [s for s in pool
                        if s["strength"]["score"] > top["strength"]["score"]
                        and s.get("waiting") is not False]
            best["picked_why"] = None
            notes: list[str] = []
            if stronger:
                hi = max(stronger, key=lambda s: s["strength"]["score"])
                far = hi.get("dist_pts")
                notes.append(
                    f"في إعداد أقوى منه ({hi['strength']['score']}/100) بس "
                    + (f"بعيد {far:.0f} نقطة — طلب معلّق ما بينتاخد هلّق."
                       if isinstance(far, (int, float)) and far >= 1
                       else "ما بيتنفّذ بالسعر الحالي."))
            # A closed market is not a "now": saying so is the difference
            # between a plan for Monday and a green light at the weekend. Both
            # notes are kept -- the market state does not explain away a
            # stronger setup, and vice versa.
            if (m.get("q") or {}).get("marketState") not in (None, "open"):
                notes.append("السوق مسكّر هلّق — هاد الإعداد للسوق لما يفتح، "
                             "مو أمر تنفيذ.")
            if notes:
                best["picked_why"] = " ".join(notes)

    return {
        "symbol": SYMBOL,
        "live": live,
        "state": q.get("marketState"),
        "dayDiffPercent": q.get("dayDiffPercent"),
        "dayHigh": q.get("high"),
        "dayLow": q.get("low"),
        "spread": q.get("spread"),
        # The running commit, so the comparison page can say WHICH engine built
        # every number it shows. Render injects RENDER_GIT_COMMIT.
        "commit": (os.environ.get("RENDER_GIT_COMMIT") or "")[:7] or None,
        "trends": m["trends"],
        "rsis": m["rsis"],
        "atrs": m["atrs"],
        "emas": emas,
        "res": sticky["res"][:6],
        "sup": sticky["sup"][:6],
        "sell_zones": [{"price": z, "touches": n} for z, n in sticky["sell"][:5]],
        "buy_zones": [{"price": z, "touches": n} for z, n in sticky["buy"][:5]],
        "liquidity": {"above": sticky["liq_above"][:3],
                      "below": sticky["liq_below"][:3]},
        "plan": p,
        "plan_side": side,
        "no_trade_why": no_trade_why,
        "late_note": note,
        "scenarios": scen,
        "analysis": analysis,
        # The home page's four boxes read these three keys. They are built from
        # the same reads above, so a box cannot contradict the section it
        # summarises.
        "triple_zones": tri,
        "best_trade": best,
        "insights": insights,
        "adx": adx_v,
        "news": news,
        "report": report,
        "read": read,
        "daily": daily,
        "armed": armed,
        # The gaps come from the report this call already built, not a second
        # scan: `report` recomputes them from the same frames, so reading its
        # copy is both cheaper and the only way the two can never disagree.
        "gaps": (report or {}).get("gaps") or [],
        "gap_lines": (report or {}).get("gap_lines") or [],
        "clock": _clock(datetime.now(UTC)),
        "tz": TZ_LABEL,
    }


def _report_read(fr: dict, live: float) -> str:
    """One frame's sentence, derived from its own numbers -- not a template.

    The report must read the tape, not recite it: the trend, where price sits
    against the average, and what the momentum says. Every clause is a fact the
    frame carries, so the sentence changes the moment the frame does.
    """
    tr, r, e20, a = fr["trend"], fr["rsi"], fr["ema20"], fr["atr"]
    parts = [f"الاتجاه {'هابط' if tr == -1 else ('صاعد' if tr == 1 else 'عرضي')}."]
    if e20 is not None:
        parts.append(f"السعر {'فوق' if live > e20 else 'تحت'} EMA20 ({e20:.1f}).")
    if r is not None:
        if r >= 70:
            parts.append(f"RSI {r:.0f} — تشبّع شراء.")
        elif r <= 30:
            parts.append(f"RSI {r:.0f} — تشبّع بيع.")
        elif r < 45:
            parts.append(f"RSI {r:.0f} — زخم ضعيف.")
        elif r > 55:
            parts.append(f"RSI {r:.0f} — زخم قوي.")
        else:
            parts.append(f"RSI {r:.0f} — محايد.")
    if a:
        parts.append(f"ATR {a:.1f} نقطة.")
    return " ".join(parts)


def report_payload(m: dict | None = None,
                   res: list[float] | None = None,
                   sup: list[float] | None = None,
                   frames_bars: dict | None = None) -> dict:
    """The full analysis report -- ONE engine for the map, the bot and the page.

    The owner asked for the report he reads by hand to live on the map AND on
    the bot and update with the market. The only way the two can never disagree
    is to build it once here and let both read it, the same rule the map already
    follows. Everything is derived from the live tape; nothing is a study figure
    dressed up as a reading.

    `m`, `res`, `sup` and `frames_bars` may be supplied by a caller that already
    read the tape (map_payload does), so the page pays for ONE read, not two.
    """
    if m is None:
        m = read_market()
    q, live = m["q"], m["live"]
    if res is None or sup is None:
        res, sup = _display_levels(live)
    fb = frames_bars or {}

    frames: list[dict] = []
    for tf in FRAMES:
        fr: dict = {"tf": tf, "label": TF_AR.get(tf, tf),
                    "trend": m["trends"].get(tf, 0),
                    "rsi": m["rsis"].get(tf), "atr": m["atrs"].get(tf),
                    "ema20": None, "ema50": None}
        with suppress(Exception):
            b = fb.get(tf)
            if b is None:
                b = bars(tf, 300)
            c = [x["close"] for x in b]
            fr["ema20"] = _ema_last(c, 20)
            fr["ema50"] = _ema_last(c, 50)
        fr["read"] = _report_read(fr, live) if live > 0 else ""
        frames.append(fr)

    up = sum(1 for x in frames if x["trend"] == 1)
    dn = sum(1 for x in frames if x["trend"] == -1)
    # The bias WORD from the SAME producer the read card and the map use -- one
    # rule for every surface, so the report can never lean differently.
    _bias_dir, bias, _bias_mark = _market_bias(m.get("trends") or {})

    # The day's session ranges, so the report can say WHERE the move happened.
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    b1h: list[dict] = fb.get("1h") or []
    if not b1h:
        with suppress(Exception):
            b1h = closed(bars("1h", 300), "1h")
    t1 = [x for x in b1h if x["openTime"][:10] == today]

    def _rng(rows: list[dict]) -> dict | None:
        if not rows:
            return None
        hi = max(x["high"] for x in rows)
        lo = min(x["low"] for x in rows)
        return {"low": round(lo, 2), "high": round(hi, 2), "pts": round(hi - lo, 1)}

    sessions = {
        "asia": _rng([x for x in t1 if 0 <= int(x["openTime"][11:13]) < 7]),
        "london": _rng([x for x in t1 if 7 <= int(x["openTime"][11:13]) < 16]),
        "ny": _rng([x for x in t1 if 16 <= int(x["openTime"][11:13]) < 24]),
    }

    # The recent daily bars, so the report carries the multi-day run.
    days: list[dict] = []
    with suppress(Exception):
        for d in closed(bars("1d", 300), "1d")[-8:]:
            days.append({"date": d["openTime"][:10], "open": round(d["open"], 2),
                         "high": round(d["high"], 2), "low": round(d["low"], 2),
                         "close": round(d["close"], 2),
                         "chg": round(d["close"] - d["open"], 1)})

    levels: list[dict] = []
    for rv in res[:6]:
        levels.append({"price": round(rv, 2), "kind": "مقاومة",
                       "dist": round(rv - live, 1)})
    for sv in sup[:6]:
        levels.append({"price": round(sv, 2), "kind": "دعم",
                       "dist": round(sv - live, 1)})

    # The honest conclusion, built from the numbers -- never a fixed script.
    bullets: list[str] = []
    bullets.append(f"الاتجاه العام: {bias} ({dn} فريم هابط · {up} صاعد من 6).")
    if sup:
        bullets.append(f"أقرب دعم {sup[0]:.2f} — كسره لتحت يفتح نزول أعمق.")
    if res:
        bullets.append(f"أقرب مقاومة {res[0]:.2f} — إغلاق ساعة فوقها يعني ارتداد.")
    if sup and len(sup) > 1:
        bullets.append(f"الأهداف النازلة: {sup[0]:.2f} ثم {sup[1]:.2f}.")
    if res and len(res) > 1:
        bullets.append(f"الأهداف الصاعدة: {res[0]:.2f} ثم {res[1]:.2f}.")

    structure = ""
    with suppress(Exception):
        _tdir, _tagree = _trend_dir(m.get("trends") or {})
        structure = _structure_read(_tdir, _tagree) or ""

    plan_d = None
    with suppress(Exception):
        plan_d = plan(m)

    # The fair value gaps, rebuilt from the frames on every read. Recomputed
    # rather than stored, so the page can never show a band the market has
    # already filled.
    gap_list: list[dict] = []
    with suppress(Exception):
        gap_list = gaps(live) if live > 0 else []

    out = {
        "symbol": SYMBOL,
        "live": live,
        "state": q.get("marketState"),
        "dayDiffPercent": q.get("dayDiffPercent"),
        "spread": q.get("spread"),
        "dayHigh": q.get("high"),
        "dayLow": q.get("low"),
        "bias": bias,
        "up": up,
        "dn": dn,
        "frames": frames,
        "levels": levels,
        "res": [round(x, 2) for x in res[:6]],
        "sup": [round(x, 2) for x in sup[:6]],
        "fib": fib_levels(live) if live > 0 else {},
        "fib_line": fib_read(live) if live > 0 else "",
        "divergence": divergence_read() if live > 0 else [],
        "gaps": gap_list,
        "gap_lines": gap_lines(gap_list) if live > 0 else [],
        "fragility": _fragility_note(m) if live > 0 else None,
        "sessions": sessions,
        "days": days,
        "bullets": bullets,
        "structure": structure,
        "plan": plan_d,
        "clock": _clock(datetime.now(UTC)),
        "tz": TZ_LABEL,
    }
    out["lines"] = _report_lines(out)
    return out


def _rsi_series(vals: list[float], n: int = 14) -> list[float | None]:
    """Wilder's RSI over the whole series, aligned to `vals` (None before warmup).

    `rsi()` answers "what is RSI now"; a chart needs the whole line. Same
    recursion, one value per bar, so the last point equals `rsi()` to the float.
    """
    out: list[float | None] = [None] * len(vals)
    if len(vals) < n + 1:
        return out
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = vals[i] - vals[i - 1]
        gains += d if d > 0 else 0.0
        losses += -d if d < 0 else 0.0
    ag, al = gains / n, losses / n
    out[n] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    for i in range(n + 1, len(vals)):
        d = vals[i] - vals[i - 1]
        ag = (ag * (n - 1) + (d if d > 0 else 0.0)) / n
        al = (al * (n - 1) + (-d if d < 0 else 0.0)) / n
        out[i] = 100.0 if al == 0 else 100.0 - 100.0 / (1.0 + ag / al)
    return out


def chart_payload(tf: str = "15m", limit: int = 180) -> dict:
    """The candle chart the live map page draws.

    Every level on it comes from the SAME functions the Telegram cards use
    (`_zones`, `_liquidity`, `_levels`), so the chart cannot disagree with the
    bot. It carries no trade instruction of its own -- it is the tape, drawn.

    Bars are the CLOSED ones plus the live bar (the chart wants to show the
    forming candle), while the zones read the closed tape, exactly as the cards
    do. One dead frame degrades the level lists to empty; it never blanks the
    chart.
    """
    try:
        raw = bars(tf, limit + 1)
        q = quote()
    except Exception:  # noqa: BLE001 - a dead feed must not 500 the page
        return {"tf": tf, "bars": [], "rsi": [], "zones": {}, "liquidity": {}}
    b = raw[-(limit + 1):]
    closes = [x["close"] for x in b]
    # The live price is the QUOTE's, not the last bar's close -- the cards split
    # their zones on this same number, so the chart's zones land identically.
    live = float(q.get("mid") or q.get("last") or 0)
    day = b[-1]["openTime"][:10] if b else ""
    today = [x for x in b if x["openTime"][:10] == day]
    day_hi = max((x["high"] for x in today), default=None)
    day_lo = min((x["low"] for x in today), default=None)

    res, sup = _levels(live) if live > 0 else ([], [])
    sell_z, buy_z = _zones(live) if live > 0 else ([], [])
    liq_hi, liq_lo = _liquidity(live) if live > 0 else ([], [])
    # Same sticky display as the map page: a level drawn once stays drawn.
    sticky = (_sticky_map(live, res, sup, sell_z, buy_z, liq_hi, liq_lo)
              if live > 0 else
              {"res": [], "sup": [], "sell": [], "buy": [],
               "liq_above": [], "liq_below": []})

    return {
        "tf": tf,
        "live": live,
        "dayHigh": day_hi,
        "dayLow": day_lo,
        "bars": [{"t": x["openTime"], "o": x["open"], "h": x["high"],
                  "l": x["low"], "c": x["close"]} for x in b],
        "rsi": _rsi_series(closes),
        "zones": {
            "sell": [{"price": z, "touches": n} for z, n in sticky["sell"][:4]],
            "buy": [{"price": z, "touches": n} for z, n in sticky["buy"][:4]],
        },
        "liquidity": {"above": sticky["liq_above"][:3],
                      "below": sticky["liq_below"][:3]},
        "res": sticky["res"][:3],
        "sup": sticky["sup"][:3],
        "clock": _clock(datetime.now(UTC)),
        "tz": TZ_LABEL,
    }


def card_news() -> str:
    """The news layer -- INFORMATION ONLY, never a trade input.

    The desk has no historical news data, so a news rule could never be
    back-tested; it is shown so the owner knows WHY the tape may be jumpy, and
    is explicitly labelled as not a signal. The desk's entries are unchanged by
    anything here.

    The headlines come from the NEWS_ITEMS list the owner maintains, PLUS a
    best-effort live pull from Google News (keyless RSS) when
    DESK_NEWS_LIVE=1. A failed fetch is silent -- the manual list still shows.
    Times are shown in the owner's clock (DESK_TZ_OFFSET hours from UTC, 3 =
    Syria), because Google stamps headlines in GMT.
    """
    lines = [f"📰 <b>أخبار {SYMBOL}</b>", ""]
    lines.append(f"🕒 آخر تحديث: <b>{_clock(datetime.now(UTC))}</b> {TZ_LABEL}")
    lines.append("")
    items: list[tuple] = _news_items_merged()
    if not items:
        lines.append("— ما في أخبار. حدّث <code>NEWS_ITEMS</code> أو شغّل "
                     "<code>DESK_NEWS_LIVE=1</code>.")
    else:
        seen: set[str] = set()
        for it in items[:12]:
            tag, title = it[0], it[1]
            when = it[2] if len(it) > 2 else ""
            key = str(title)[:40]
            if key in seen:
                continue
            seen.add(key)
            stamp = f"  <i>({esc(str(when))})</i>" if when else ""
            lines.append(f"• {esc(str(tag))} {esc(str(title))}{stamp}")
    lines.append("")
    lines.append("<i>⚠️ معلومة فقط — مو إشارة. ما بفتح صفقة على الخبر، "
                 "وقواعد الدخول ما تتأثر فيه. القرار الخبري إلك.</i>")
    return "\n".join(lines)


def _news_hit(low: str, words: tuple[str, ...]) -> bool:
    """True if any keyword appears in the (lowercased) title.

    A SHORT keyword (4 chars or fewer) must stand as its own word. Without
    that, "هل " matches inside "المستهلك" -- so a real "أسعار المستهلك" print
    was silently dropped as a question -- and "قال" matches inside "مقال".
    """
    for w in words:
        if len(w) <= 4:
            if re.search(rf"\b{re.escape(w)}\b", low):
                return True
        elif w in low:
            return True
    return False


def _news_is_event(title: str) -> bool:
    """True if a headline is a real, tradeable EVENT -- not commentary.

    The alert speaks unprompted, so it must not fire on every Fed official's
    view or every "what to expect" preview. A headline counts only when it names
    an event AND carries none of the preview/opinion/attribution words, so
    "توقعات التضخم" is dropped, "مسؤول بالفيدرالي: التضخم مرتفع" is dropped
    (someone's view), while "التضخم الأميركي يفاجئ الأسواق" fires (the print).
    """
    low = title.lower()
    if _news_hit(low, NEWS_PREVIEW):
        return False
    if _news_hit(low, NEWS_ATTRIB):
        return False
    return _news_hit(low, NEWS_EVENT)


def news_watch(seen: dict) -> str | None:
    """The unprompted alert: one message when an important headline appears.

    Only the LIVE feed is watched -- the owner's hand-edited NEWS_ITEMS list is
    static, so alerting on it would fire the same four lines at every boot. New
    headlines are tracked by TITLE (the feed is newest-first), never by the
    formatted clock: today's stamp is "HH:MM" and an older one "DD/MM HH:MM", so
    comparing those strings would mis-order them. The first look after boot
    seeds every current title and stays silent, so a restart never dumps the
    day's backlog into the chat. A new event fires, and NEWS_ALERT_COOLDOWN_S
    damps a burst of wire copies of the SAME print. The message carries the
    headline's own clock in the owner's time -- the point of the alert.
    """
    if not NEWS_ALERTS_ON or not NEWS_LIVE:
        return None
    try:
        items = _news_fetch()
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None
    titles = [it[1] for it in items]
    prev = seen.get("news_seen")
    if prev is None:
        # Seed silently: the first look records what is already on the wire, so
        # a reboot does not replay it.
        seen["news_seen"] = titles[:NEWS_SEEN_MAX]
        return None
    known = set(prev)
    fresh = [it for it in items if it[1] not in known]
    seen["news_seen"] = (titles + [t for t in prev if t not in set(titles)]
                         )[:NEWS_SEEN_MAX]
    if not fresh:
        return None
    now = time.time()
    if now - seen.get("news_at", 0) < NEWS_ALERT_COOLDOWN_S:
        return None
    hit = next((it for it in fresh if _news_is_event(it[1])), None)
    if hit is None:
        return None
    seen["news_at"] = now
    tag, title, when = hit[0], hit[1], hit[2]
    return (f"🔔 <b>خبر مهم — {SYMBOL}</b>\n\n"
            f"{tag} {esc(title)}\n"
            f"🕒 <b>{when}</b> {TZ_LABEL}\n\n"
            f"<i>⚠️ معلومة فقط — مو إشارة دخول. القرار إلك.</i>")


def _clock(dt: datetime) -> str:
    """A timestamp in the owner's clock, short: HH:MM today, else DD/MM HH:MM."""
    if dt.tzinfo is None:          # a feed that omits the zone is GMT-stamped
        dt = dt.replace(tzinfo=UTC)
    loc = dt.astimezone(timezone(timedelta(hours=TZ_OFFSET_H)))
    today = datetime.now(UTC).astimezone(
        timezone(timedelta(hours=TZ_OFFSET_H))).date()
    return loc.strftime("%H:%M") if loc.date() == today else loc.strftime(
        "%d/%m %H:%M")


_NEWS_CACHE: dict = {"at": 0.0, "items": []}


def _news_one(query: str) -> list[tuple[datetime, str, str, str]]:
    """Gold/dollar headlines for ONE Google News query, newest first.

    The feed is keyed by language/region (NEWS_LANG/NEWS_REGION), so an Arabic
    query returns Arabic headlines. Tagging falls back to a neutral dot when no
    English keyword matches -- an Arabic headline is tagged by the query it came
    from (the first query is the price one), not by an English substring.
    """
    q = urllib.parse.quote(query)
    url = (f"https://news.google.com/rss/search?q={q}"
           f"&hl={NEWS_LANG}&gl={NEWS_REGION}&ceid={NEWS_REGION}:{NEWS_LANG}")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        raw = r.read().decode("utf-8", "ignore")
    parsed: list[tuple[datetime, str, str, str]] = []
    for block in re.findall(r"<item>(.*?)</item>", raw, re.DOTALL)[:10]:
        m = re.search(r"<title>(.*?)</title>", block, re.DOTALL)
        if not m:
            continue
        title = re.sub(r"<!\[CDATA\[|\]\]>", "", m.group(1)).strip()
        title = _unescape(title)
        when, stamp = "", datetime.min.replace(tzinfo=UTC)
        pm = re.search(r"<pubDate>(.*?)</pubDate>", block, re.DOTALL)
        if pm:
            with suppress(Exception):
                stamp = parsedate_to_datetime(pm.group(1).strip())
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=UTC)
                when = _clock(stamp)
        low = title.lower()
        tag = ("🔥" if any(w in low for w in (
                   "cpi", "inflation", "fed", "rate",
                   "تضخم", "فائدة", "فيدرالي", "المركزي"))
               else "📈" if any(w in low for w in (
                   "rally", "gain", "rise", "high", "ارتفاع", "صعود", "يرتفع"))
               else "📉" if any(w in low for w in (
                   "fall", "drop", "slump", "low", "هبوط", "انخفاض", "ينخفض"))
               else "▫️")
        parsed.append((stamp, tag, title[:120], when))
    return parsed


def _news_keep(title: str) -> bool:
    """True if a headline is worth showing: it mentions gold/dollar AND is not
    a retail price or a different currency (see NEWS_NOISE)."""
    low = title.lower()
    if any(w in low for w in NEWS_NOISE):
        return False
    return any(w in low for w in NEWS_KEEP)


def _news_fetch() -> list[tuple[str, str, str]]:
    """Best-effort gold headlines merged from several Google News queries.

    "Gold price" alone misses the drivers the owner asked for: the Fed's rate
    path, US inflation prints and the dollar index. Each focused query is
    fetched, merged, deduped by title and sorted newest first. Titles matching
    NEWS_NOISE (retail karat prices, other currencies) are dropped. Parsed with
    a regex, not an XML parser, so a malformed feed degrades to [] instead of
    raising. The result is cached for NEWS_CACHE_S seconds -- the feeds are
    slow and the RSS cards are tapped far more often than headlines change.
    """
    now = time.monotonic()
    if _NEWS_CACHE["items"] and now - _NEWS_CACHE["at"] < NEWS_CACHE_S:
        return list(_NEWS_CACHE["items"])
    merged: list[tuple[datetime, str, str, str]] = []
    for query in NEWS_QUERIES:
        with suppress(Exception):      # one dead query must not kill the rest
            merged += _news_one(query)
    merged.sort(key=lambda x: x[0], reverse=True)
    out: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for _, tag, title, when in merged:
        if not _news_keep(title):
            continue
        key = title[:40].lower()
        if key in seen:
            continue
        seen.add(key)
        out.append((tag, title, when))
    _NEWS_CACHE["at"], _NEWS_CACHE["items"] = now, out
    return list(out)



# ========================================================================
# the economic calendar — the pre-event prep card
# ========================================================================
_CAL_CACHE: dict = {"at": 0.0, "events": []}
_FF_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
_TV_URL = "https://economic-calendar.tradingview.com/events"
# TradingView's importance scale -> our words. 1 is a top-tier print (CPI, NFP,
# a rate decision), 0 is a normal release, -1 is minor.
_TV_IMPACT = {1: "High", 0: "Medium", -1: "Low", 2: "High", 3: "High"}


def _cal_url() -> str:
    """The URL to fetch. An explicit DESK_CAL_URL wins; else the source default.

    The window starts `CAL_LOOKBACK_H` hours BEFORE now, not at now. A print
    lands at its scheduled minute and only then does the feed carry its
    `actual`; if we asked from now, an event that released two minutes ago
    would already be outside the window and the result alert could never see
    the number it exists to report. The prep card is unaffected -- it looks
    FORWARD (`_cal_next` skips anything already past).
    """
    if CAL_URL:
        return CAL_URL
    if CAL_SOURCE == "ff":
        return _FF_URL
    now = datetime.now(UTC)
    frm = (now - timedelta(hours=CAL_LOOKBACK_H)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z")
    to = (now + timedelta(days=8)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    countries = ",".join(c for c in CAL_CURRENCIES if c in ("US", "EU", "GB"))
    q = urllib.parse.urlencode({"from": frm, "to": to,
                                "countries": countries or "US,EU,GB"})
    return f"{_TV_URL}?{q}"


def _cal_headers() -> dict:
    h = {"User-Agent": UA}
    if CAL_SOURCE != "ff" and not CAL_URL:
        # TradingView serves the JSON to its own page origin; a bare UA is
        # answered but the origin makes it reliable.
        h["Origin"] = "https://www.tradingview.com"
        h["Referer"] = "https://www.tradingview.com/"
    return h


def _cal_parse(raw) -> list[dict]:
    """The raw feed -> the events that matter for gold, both source shapes.

    Understands Forex Factory (`country`/`impact` word/`date`) and TradingView
    (`currency`/`importance` int/`date`). Keeps only High/Medium impact in
    CAL_CURRENCIES with a parseable time, normalising both to ONE dict shape so
    every caller is source-agnostic. A malformed entry is skipped, never raised
    -- a broken feed must degrade to [].
    """
    out: list[dict] = []
    for e in (raw or []):
        try:
            # Prefer the CURRENCY (USD) over the country (US): the filter is by
            # currency, and TradingView carries both while Forex Factory carries
            # only `country`. Forex Factory's country IS the currency code there.
            cur = str(e.get("currency") or e.get("country") or "").upper()
            if "impact" in e:
                impact = str(e["impact"]).title()
            else:
                impact = _TV_IMPACT.get(int(e.get("importance")), "Low")
            if cur not in CAL_CURRENCIES or impact not in CAL_IMPACTS:
                continue
            title = str(e.get("title") or "").strip()
            if any(w in title.lower() for w in CAL_NOISE):
                continue
            when = datetime.fromisoformat(str(e.get("date")))
            if when.tzinfo is None:
                when = when.replace(tzinfo=UTC)
        except (ValueError, TypeError, AttributeError):
            continue
        out.append({"title": title,
                    "currency": cur, "impact": impact, "when": when,
                    "forecast": str(e.get("forecast") if e.get("forecast")
                                    is not None else "").strip(),
                    "previous": str(e.get("previous") if e.get("previous")
                                    is not None else "").strip(),
                    # The number the print LANDED at, when the feed has it.
                    # `actual` is null until the release, then the figure; both
                    # sources name it the same. Kept so the result alert can say
                    # what came out, not just what was expected.
                    "actual": str(e.get("actual") if e.get("actual")
                                  is not None else "").strip()})
    out.sort(key=lambda x: x["when"])
    return out


def _cal_fetch(max_age_s: int | None = None) -> list[dict]:
    """The week's calendar, cached. A failed fetch returns the last good list.

    The feed rate-limits, so this is fetched at most once per CAL_CACHE_S and
    the cache is what every caller reads. On a failed fetch the STALE list is
    returned rather than [], so a hiccup does not blank the card the owner is
    looking at. `max_age_s` overrides the cache age for callers that must not
    read a stale list (the result alert), so a just-landed print is seen.
    """
    now = time.monotonic()
    age = CAL_CACHE_S if max_age_s is None else max_age_s
    if _CAL_CACHE["events"] and now - _CAL_CACHE["at"] < age:
        return list(_CAL_CACHE["events"])
    try:
        raw = _get(_cal_url(), timeout=20, headers=_cal_headers())
    except Exception:  # noqa: BLE001 - a feed hiccup must not kill the card
        return list(_CAL_CACHE["events"])
    # TradingView wraps the list in {"status": "ok", "result": [...]}; Forex
    # Factory returns the bare list. Unwrap so `_cal_parse` sees a list either way.
    if isinstance(raw, dict):
        raw = raw.get("result") or raw.get("events") or []
    events = _cal_parse(raw)
    if events or not _CAL_CACHE["events"]:
        _CAL_CACHE["at"], _CAL_CACHE["events"] = now, events
    return list(events)


def _cal_next(events: list[dict] | None = None,
              now: datetime | None = None,
              impacts: tuple[str, ...] | None = None) -> dict | None:
    """The next event still ahead of `now`, or None.

    "Ahead" is the EVENT's time in UTC. An event that already fired is skipped,
    so the card never tells the owner to prepare for something in the past. An
    optional `impacts` filter keeps only those levels -- the card uses it to
    show the next BIG print when one is coming, not a minor release first.
    """
    events = _cal_fetch() if events is None else events
    now = now or datetime.now(UTC)
    for e in events:
        if e["when"] > now and (impacts is None or e["impact"] in impacts):
            return e
    return None


def _within(events: list[dict], now: datetime, impact: str,
            hours: int) -> bool:
    """True if an event of `impact` lands within `hours` from now."""
    ev = _cal_next(events, now, (impact,))
    return ev is not None and (ev["when"] - now) <= timedelta(hours=hours)


def _cal_when_txt(when: datetime,
                  now: datetime | None = None) -> tuple[str, str]:
    """The event clock in the owner's time, plus how long is left."""
    now = now or datetime.now(UTC)
    loc = when.astimezone(timezone(timedelta(hours=TZ_OFFSET_H)))
    mins = int((when - now).total_seconds() // 60)
    if mins < 60:
        left = f"بعد {max(mins, 0)} دقيقة"
    elif mins < 60 * 24:
        left = f"بعد {mins // 60} ساعة"
    else:
        left = f"بعد {mins // (60 * 24)} يوم"
    today = now.astimezone(
        timezone(timedelta(hours=TZ_OFFSET_H))).date()
    day = "اليوم" if loc.date() == today else loc.strftime("%d/%m")
    return f"{day} {loc.strftime('%H:%M')}", left


def _cal_impact_ar(impact: str) -> str:
    return {"High": "🔴 عالي", "Medium": "🟠 متوسط"}.get(impact, impact)


def card_news_prep() -> str:
    """The pre-event prep card: WHEN the next print lands and BOTH plans.

    This is the honest alternative to "predict the direction". Nobody knows the
    number before it lands, so a forecast would be a lie; instead the card gives
    the one thing that is knowable -- the TIME and the CONSENSUS -- and the two
    trades the desk would take either way, sized by its own _sized(). It also
    states the mechanical lean (a hot print usually lifts the dollar and presses
    gold), clearly labelled as a RULE, not a prediction.
    """
    events = _cal_fetch()
    now = datetime.now(UTC)
    head = f"⏰ <b>التحضير قبل الخبر</b> — {SYMBOL}"
    # Prefer the next HIGH-impact print if it is within ~2 days; otherwise the
    # nearest event of any kept impact. The owner prepares for CPI, not for a
    # house-price index two days out.
    ev = (_cal_next(events, now, ("High",))
          if _within(events, now, "High", hours=48) else None)
    if ev is None:
        ev = _cal_next(events, now)
    if ev is None:
        return (head + "\n\nما في حدث اقتصادي مهم قريب (عالي/متوسط).\n"
                "<i>المصدر: التقويم الاقتصادي. الأحداث القوية عادةً "
                "التضخم، الوظائف، وقرار الفائدة.</i>")
    when_txt, left = _cal_when_txt(ev["when"], now)
    L = [head, ""]
    L.append(f"🗓️ <b>{esc(ev['title'])}</b> ({ev['currency']})")
    L.append(f"🕒 <b>{when_txt}</b> {TZ_LABEL} <i>({left})</i>")
    L.append(f"⚡ الأثر: {_cal_impact_ar(ev['impact'])}")
    if ev["forecast"] or ev["previous"]:
        L.append(f"📊 المتوقّع: <b>{esc(ev['forecast'] or '—')}</b> · "
                 f"السابق: <b>{esc(ev['previous'] or '—')}</b>")
    L.append("")
    # The two plans, from the desk's own levels and _sized -- identical rules to
    # the scenario card, so the prep never quotes a trade the desk would refuse.
    try:
        m = read_market()
        live = m["live"]
        res, sup = _levels(live)
        dn_trig, up_trig = _break_levels(res, sup)
        atr_1h = (m.get("atrs") or {}).get("1h")
    except Exception:  # noqa: BLE001 - the card must render without a feed
        live, res, sup, dn_trig, up_trig = 0.0, [], [], None, None
        atr_1h = None
    L.append("<b>جهّز السيناريوهين (ما حد بيعرف الاتجاه قبل الرقم):</b>")
    if up_trig is not None:
        if not _scen_is_reachable(live, up_trig, atr_1h):
            L.append(_scen_far_note(live, up_trig, atr_1h))
        else:
            p = _sized(up_trig, "long", res[0])
            L.append(f"🟢 لو كسر فوق <b>{num(up_trig)}</b>")
            L.append(f"   دخول {num(p['entry'])} · وقف {num(p['stop'])} · "
                     f"هدف {num(p['target'])} · R:R {p['rr']:.1f}")
    if dn_trig is not None:
        if not _scen_is_reachable(live, dn_trig, atr_1h):
            L.append(_scen_far_note(live, dn_trig, atr_1h))
        else:
            p = _sized(dn_trig, "short", sup[0])
            L.append(f"🔴 لو كسر تحت <b>{num(dn_trig)}</b>")
            L.append(f"   دخول {num(p['entry'])} · وقف {num(p['stop'])} · "
                     f"هدف {num(p['target'])} · R:R {p['rr']:.1f}")
    if up_trig is None and dn_trig is None:
        L.append("— ما قدرت أقرأ المستويات الآن؛ جهّز من عندك.")
    L.append("")
    lean = _cal_lean(ev)
    if lean:
        L.append(f"⚙️ {lean}")
    L.append("")
    L.append("<i>⚠️ الاتجاه بيتحدد عند الرقم نفسه — أنا ما بتنبّأ فيه. "
             "استنّى الشمعة تنسكّر فوق/تحت المشغّل قبل الدخول.</i>")
    return "\n".join(L)


def _cal_lean(ev: dict) -> str | None:
    """The mechanical rule, stated as a RULE and not a prediction.

    A hot US inflation/jobs print usually lifts the dollar and yields, which
    presses gold; a soft print does the opposite. This is the well-known
    mechanical lean, tied to the SURPRISE (actual vs forecast), which nobody
    knows in advance -- so it is a rule the owner applies to the number, never a
    call. Non-USD events return None (their gold effect is second-order).
    """
    if ev.get("currency") != "USD":
        return None
    t = ev.get("title", "").lower()
    hot = any(k in t for k in ("cpi", "inflation", "ppi", "payroll",
                               "nonfarm", "unemployment", "gdp", "retail"))
    if not hot:
        return None
    return ("لو طلع الرقم <b>أعلى</b> من المتوقّع → عادةً الدولار يقوى → "
            "الذهب يضعف. لو طلع <b>أقل</b> → العكس. <i>(قاعدة، مو تنبؤ.)</i>")


def news_prep_watch(seen: dict) -> str | None:
    """The unprompted prep alert: speak once before an important event.

    Fires when the next event is within CAL_LEAD_MIN (the hour heads-up) and
    again within CAL_LEAD_MIN2 (the final call), ONCE per event per window --
    keyed in `seen` by the event's title+time so a restart does not replay an
    alert already sent. A window already OPEN on the first tick after boot is
    SEEDED silently (the desk may have sent it before the restart); a window the
    desk crosses while running speaks. Reuses the prep card body so the alert and
    the card can never disagree.
    """
    if not NEWS_PREP_ON:
        return None
    # The boot flag is set on the FIRST tick whatever it finds, so a restart
    # with no event in the window does not swallow the next event's alert: only
    # a window already OPEN at boot is seeded silently.
    booting = seen.get("prep_booted") is None
    seen["prep_booted"] = True
    try:
        events = _cal_fetch()
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None
    now = datetime.now(UTC)
    ev = _cal_next(events, now)
    if ev is None or ev["impact"] != "High":
        # Only a HIGH-impact print earns an unprompted alert; the card still
        # shows the next event of any kept impact when the owner asks for it.
        return None
    mins = (ev["when"] - now).total_seconds() / 60.0
    lead = None
    if 0 < mins <= CAL_LEAD_MIN2:
        lead = CAL_LEAD_MIN2
    elif 0 < mins <= CAL_LEAD_MIN:
        lead = CAL_LEAD_MIN
    if lead is None:
        return None
    key = f"prep:{ev['title']}:{ev['when'].isoformat()}:{lead}"
    fired = seen.setdefault("prep_fired", {})
    if key in fired:
        return None
    fired[key] = True
    if booting:
        # A restart inside the window must not fire the heads-up it already
        # sent: record this window and stay silent. A LATER window (the 15-min
        # call after a boot in the 60-min window) is a new key and still fires.
        return None
    # Keep the map small: forget keys for events that have already passed.
    for k in list(fired):
        with suppress(Exception):
            stamp = datetime.fromisoformat(k.split(":", 2)[2].rsplit(":", 1)[0])
            if stamp < now - timedelta(hours=6):
                del fired[k]
    when_txt, _ = _cal_when_txt(ev["when"], now)
    body = card_news_prep()
    label = "قبل ربع ساعة" if lead == CAL_LEAD_MIN2 else "بعد ساعة"
    return (f"⏰ <b>تنبيه خبر — {label}</b>\n"
            f"{_cal_impact_ar(ev['impact'])} <b>{esc(ev['title'])}</b> "
            f"({ev['currency']}) · <b>{when_txt}</b>\n\n" + body)


def card_news_result_latest() -> str:
    """The most recent LANDED event, or an honest line when there is none."""
    head = f"🔔 <b>آخر نتيجة خبر — {SYMBOL}</b>"
    try:
        events = _cal_fetch()
    except Exception:  # noqa: BLE001
        events = []
    now = datetime.now(UTC)
    landed = _cal_result_events(events, now)
    landed = [e for e in landed if e["impact"] == "High"]
    if not landed:
        # Widen the window: the owner asking by hand deserves the last print,
        # not only one from the last half hour.
        lo = now - timedelta(hours=12)
        landed = [e for e in events
                  if e.get("actual") and e["impact"] == "High"
                  and lo <= e["when"] <= now]
        landed.sort(key=lambda x: x["when"], reverse=True)
    if not landed:
        return (head + "\n\nما في خبر عالي الأثر نزل مؤخراً.\n"
                "<i>لما ينزل رقم كنت مستنيه، بوصلك تلقائياً.</i>")
    return card_news_result(landed[0])


def _cal_result_events(events: list[dict], now: datetime) -> list[dict]:
    """Events that LANDED (have an `actual`) within the result window.

    Newest first, so a burst of releases in one window is reported in order. An
    event with no `actual` has not printed yet; one older than the window is a
    backfill the desk missed, and alerting on it would be late and misleading.
    """
    lo = now - timedelta(minutes=CAL_RESULT_WINDOW_MIN)
    out = [e for e in events
           if e.get("actual") and lo <= e["when"] <= now]
    out.sort(key=lambda x: x["when"], reverse=True)
    return out


def _cal_surprise(actual: str, forecast: str) -> int:
    """-1 below consensus, 0 on it (or unreadable), +1 above.

    The numbers arrive as display strings ("3.1%", "150K", "-0.2"). We only
    need the SIGN of the surprise, so both are parsed to a float and compared;
    anything unparseable is treated as "no surprise" rather than guessed.
    """
    a = _cal_num(actual)
    f = _cal_num(forecast)
    if a is None or f is None or a == f:
        return 0
    return 1 if a > f else -1


def _cal_num(s: str) -> float | None:
    """A calendar figure -> float, or None. Handles %, K/M suffixes, commas."""
    if not s:
        return None
    t = str(s).strip().replace(",", "").replace("%", "")
    mult = 1.0
    if t[-1:].upper() == "K":
        mult, t = 1e3, t[:-1]
    elif t[-1:].upper() == "M":
        mult, t = 1e6, t[:-1]
    elif t[-1:].upper() == "B":
        mult, t = 1e9, t[:-1]
    with suppress(ValueError):
        return float(t) * mult
    return None


def card_news_result(ev: dict) -> str:
    """The result card for ONE landed event: the number AND what price did.

    The prep card could only prepare both directions; this is the answer. It
    states the actual against the consensus, the mechanical lean of the
    surprise (a RULE, the same one the prep card named), and the price's move
    since the print -- read from the live quote, never predicted.
    """
    L = [f"🔔 <b>نزل خبر — {SYMBOL}</b>", ""]
    L.append(f"<b>{esc(ev['title'])}</b> ({ev['currency']}) · "
             f"{_cal_impact_ar(ev['impact'])}")
    loc = ev["when"].astimezone(timezone(timedelta(hours=TZ_OFFSET_H)))
    L.append(f"🕒 نزل الساعة <b>{loc.strftime('%H:%M')}</b> {TZ_LABEL}")
    L.append("")
    L.append(f"📊 الفعلي: <b>{esc(ev['actual'])}</b> · "
             f"المتوقّع: <b>{esc(ev['forecast'] or '—')}</b> · "
             f"السابق: <b>{esc(ev['previous'] or '—')}</b>")
    surp = _cal_surprise(ev["actual"], ev["forecast"])
    if surp:
        word = "أعلى" if surp > 0 else "أقل"
        L.append(f"⚖️ جاء <b>{word}</b> من المتوقّع.")
    else:
        L.append("⚖️ جاء <b>مطابق</b> للمتوقّع.")
    # The mechanical lean, restated as a rule -- never a call.
    lean = _cal_lean(ev)
    if lean:
        L.append("")
        L.append(f"⚙️ {lean}")
    # What price actually did with the number: a fact from the tape.
    move = _price_since(ev["when"])
    if move is not None:
        first, last, delta = move
        arrow = "🔺" if delta > 0 else ("🔻" if delta < 0 else "▪️")
        L.append("")
        L.append(f"{arrow} <b>تأثير السعر:</b> {num(first)} → "
                 f"<b>{num(last)}</b> "
                 f"({'+' if delta >= 0 else ''}{num(delta)} نقطة)")
    else:
        L.append("")
        L.append("📉 <i>ما قدرت أقرأ حركة السعر حول لحظة الخبر هلّق.</i>")
    L.append("")
    L.append("<i>⚠️ معلومة فقط — مو إشارة دخول. الاتجاه بيتأكد بإغلاق شمعة "
             "فوق/تحت المشغّل. القرار إلك.</i>")
    return "\n".join(L)


def _price_since(when: datetime) -> tuple[float, float, float] | None:
    """(price at the release, latest price, delta) from the 5m tape.

    `when` is the event's scheduled UTC time. We take the CLOSED 5m bar nearest
    at/after the print and the latest quote, so "what price did" is measured
    from the release, not from an arbitrary later read. None when the tape or
    quote is unreadable -- the card must render without inventing a move.
    """
    try:
        b = [x for x in bars("5m", 60)
             if datetime.fromisoformat(x["openTime"]) >= when]
        if not b:
            return None
        first = float(b[0]["open"])
        q = quote()
        last = float(q.get("mid") or q.get("last") or 0.0)
        if not last:
            return None
        return first, last, round(last - first, 2)
    except Exception:  # noqa: BLE001 - a card must never raise
        return None


def news_result_watch(seen: dict) -> str | None:
    """The unprompted result alert: speak once when a prepared print LANDS.

    Keyed by title+time so a restart never replays a result already sent. The
    first tick after boot SEEDS every already-landed event silently -- a desk
    that was down over the release must not dump yesterday's prints into the
    chat -- and only a print that lands WHILE running speaks. Only a HIGH-impact
    event earns the alert, matching the prep alert's bar.
    """
    if not CAL_RESULT_ON:
        return None
    booting = seen.get("result_booted") is None
    seen["result_booted"] = True
    try:
        # A SHORTER cache than the cards use: a print must be caught within its
        # own result window, not up to CAL_CACHE_S late.
        events = _cal_fetch(CAL_RESULT_CACHE_S)
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None
    now = datetime.now(UTC)
    landed = _cal_result_events(events, now)
    fired = seen.setdefault("result_fired", {})
    fresh = None
    for ev in landed:
        if ev["impact"] != "High":
            continue
        key = f"result:{ev['title']}:{ev['when'].isoformat()}"
        if key in fired:
            continue
        fired[key] = True
        if fresh is None and not booting:
            fresh = ev
    # Keep the map small: forget keys for events long past.
    for k in list(fired):
        with suppress(Exception):
            stamp = datetime.fromisoformat(k.split(":", 2)[2])
            if stamp < now - timedelta(days=1):
                del fired[k]
    if fresh is None:
        return None
    return card_news_result(fresh)


def _stop_buffer(entry: float, stop_level: float | None) -> float:
    """How far PAST a level the stop belongs, in points.

    A stop a point behind support is not a stop -- it is a donation, because a
    wick on the 15m frame travels several points before the level is even
    tested. The buffer is a fraction of that frame's own ATR, floored so a dead
    hour still clears the spread. When the frame cannot be read the floor is
    used: a slightly generous stop is a smaller error than a stop inside the
    noise, and this function must never be the reason a trade is refused.

    Capped at the owner's own risk window: the buffer may move the stop, it may
    never widen it past what he said he is willing to lose.
    """
    buf = STOP_BUFFER_MIN_PTS
    with suppress(Exception):
        b15 = bars("15m", 300)
        a = atr(closed(b15, "15m")) if b15 else None
        if isinstance(a, (int, float)) and a > 0:
            buf = max(STOP_BUFFER_MIN_PTS, a * STOP_BUFFER_ATR)
    # The buffer is measured in points, so cap it in points too.
    return min(buf, STOP_MAX_USD / POINT_VALUE)


def _sized(entry: float, direction: str, stop_level: float | None,
           buffer: float | None = None) -> dict:
    """Size one trade from `entry`, the desk's single set of rules.

    Both ends live inside the owner's windows: risk in $8-12, reward in $15-20.
    The stop is placed BEYOND `stop_level` by `buffer` points -- the level
    protects the trade only if the stop sits outside the noise around it -- then
    clamped to the risk window. The target is the risk times TARGET_RR, then
    clamped into the reward window -- and re-floored at risk * MIN_RR so the R:R
    floor can never be broken by the clamp (with a $8-12 risk the floor needs at
    most $18, inside the $20 cap by construction).

    `buffer` defaults to `_stop_buffer()`, read from the 15m frame. A caller
    that already knows the volatility passes it in, so one page load measures it
    once instead of per setup -- and so a test can pin the number.

    plan() and the scenario card both call this, so no surface can quote a
    trade the desk would reject.
    """
    d = 1 if direction == "long" else -1
    pts = STOP_PICK_USD / POINT_VALUE
    if stop_level is not None:
        buf = _stop_buffer(entry, stop_level) if buffer is None else buffer
        # Distance from entry to the stop the LEVEL asks for: past the level by
        # the buffer, never less than the floor the window sets.
        room = (entry - stop_level) * d / POINT_VALUE
        if room > 0:
            pts = min(room + buf, STOP_MAX_USD / POINT_VALUE)
    pts = max(STOP_MIN_USD / POINT_VALUE,
              min(pts, STOP_MAX_USD / POINT_VALUE))
    stop = entry - d * pts * POINT_VALUE
    risk_usd = abs(entry - stop) * POINT_VALUE
    gain_usd = risk_usd * max(TARGET_RR, MIN_RR)
    gain_usd = min(max(gain_usd, TARGET_MIN_USD), TARGET_MAX_USD)
    gain_usd = max(gain_usd, risk_usd * MIN_RR)
    tgt = entry + d * (gain_usd / POINT_VALUE)
    rr = gain_usd / risk_usd if risk_usd else 0.0
    # A level tighter than the window is a stop the MARKET wanted, and the card
    # should say the level set it rather than the $9 default.
    from_level = stop_level is not None and pts < STOP_PICK_USD / POINT_VALUE
    return {"direction": direction, "entry": entry, "stop": stop,
            "target": tgt, "rr": rr, "risk_usd": risk_usd,
            "risk_pts": risk_usd / POINT_VALUE, "gain_usd": gain_usd,
            "stop_from_level": from_level}


def _target_ladder(direction: str, entry: float, stop: float,
                   res: list[float], sup: list[float],
                   first_gain: float, fib: dict | None = None) -> list[dict]:
    """The take-profit ladder, every rung earned by something on the chart.

    The owner asked for four or five rungs instead of a single ~$20 target, and
    for them to be STUDIED -- so a rung is never a round number I invented. Each
    one names its source in `why`, and the sources are tried in order of how
    much they mean:

      1. the graded target (risk x TARGET_RR) -- the first rung, always;
      2. a real level ahead (resistance for a long, support for a short);
      3. a Fibonacci extension of the 1h swing, when the level list runs out;
      4. a plain R multiple, only to fill the last rung or two.

    A level the price can already touch is history, not a target, and two rungs
    a dollar apart are a cluster and not a ladder -- so every rung must clear
    the previous one by `min_step` and the whole ladder is capped at
    TARGET_LADDER_MAX_USD. Rung 1 is the graded target, so the desk's record
    never moves: the ladder is the upside plan, not a new bet.

    Returns [] when the switch is off or nothing qualifies, so every caller
    falls back to the single target.
    """
    if not TARGET_LADDER_ON or TARGET_LADDER_RUNGS < 2:
        return []
    d = 1 if direction == "long" else -1
    first_tgt = entry + d * (first_gain / POINT_VALUE)
    # A ladder must be SPREAD, not two levels a dollar apart: each new rung has
    # to clear the previous one by a real step, so the owner reads a plan and not
    # a cluster.
    min_step = max(POINT_VALUE * 3.0, first_gain * 0.20)
    rungs: list[dict] = [{"level": first_tgt, "gain_usd": first_gain,
                          "first": True, "why": "الهدف الأساسي"}]

    # Candidates in order of meaning: the market's own levels and the swing's
    # extensions are STRUCTURE; an R multiple is only arithmetic filling the
    # gaps between them.
    structural: list[tuple[float, str]] = []
    fillers: list[tuple[float, str]] = []
    levels = sorted((res if direction == "long" else sup),
                    key=lambda x: abs(x - entry))
    for lv in levels:
        if (lv - entry) * d > (first_tgt - entry) * d:
            structural.append((lv, "مستوى سوق"))
    # The fib extensions come from the CALLER's read, never from a fresh fetch:
    # one page load already measured the swing, and a rung must not depend on a
    # second read that could disagree -- or, in a test, on the live market.
    for ratio, lv in ((fib or {}).get("extensions") or {}).items():
        try:
            lv = float(lv)
        except (TypeError, ValueError):
            continue
        if (lv - entry) * d > 0:
            structural.append((lv, "امتداد فيبو "
                               + ratio.replace("1.272", "127")
                               .replace("1.618", "161") + "%"))
    risk_pts = abs(entry - stop)
    if risk_pts > 0:
        # An R multiple is the last resort, and it SAYS so: when the chart has no
        # level above the entry, calling a made-up number a "target" would be the
        # desk inventing structure it cannot see. "حسابي" is the honest label --
        # the rung is a multiple of the risk, nothing more.
        for mult in (3.0, 4.0, 5.0, 6.0):
            fillers.append((entry + d * risk_pts * mult, f"حسابي {mult:.0f}R"))

    def dist(x: tuple[float, str]) -> float:
        return (x[0] - entry) * d

    structural = sorted([c for c in structural
                         if abs(c[0] - entry) * POINT_VALUE <= TARGET_LADDER_MAX_USD],
                        key=dist)
    fillers = sorted([c for c in fillers
                      if abs(c[0] - entry) * POINT_VALUE <= TARGET_LADDER_MAX_USD],
                     key=dist)

    # THE LAST RUNG IS THE MARKET'S, NOT THE ARITHMETIC'S. A filler that happens
    # to be nearer would otherwise eat every slot and bury the one real level
    # overhead -- so the farthest structural candidate inside the cap keeps the
    # last slot, and the fillers may only fill the space BEFORE it. Letting a
    # filler past the reserved level would silently drop the structure the
    # ladder exists to reach.
    reserved = structural[-1] if structural else None
    if reserved is not None:
        pool = structural[:-1] + [f for f in fillers if dist(f) < dist(reserved)]
        limit = TARGET_LADDER_RUNGS - 1
    else:
        pool = structural + fillers
        limit = TARGET_LADDER_RUNGS
    pool = sorted(pool, key=dist)

    for lv, why in pool:
        gain = abs(lv - entry) * POINT_VALUE
        if gain - rungs[-1]["gain_usd"] < min_step:
            continue
        rungs.append({"level": lv, "gain_usd": gain, "first": False,
                      "why": why})
        if len(rungs) >= limit:
            break
    if reserved is not None:
        gain = abs(reserved[0] - entry) * POINT_VALUE
        if gain - rungs[-1]["gain_usd"] >= min_step:
            rungs.append({"level": reserved[0], "gain_usd": gain,
                          "first": False, "why": reserved[1]})
    if len(rungs) < 2:
        return []
    # Say whether the ladder is the market's or the arithmetic's. A ladder made
    # only of R multiples is not a weaker plan -- it is a plan on a chart with
    # nothing overhead, and the owner is owed that sentence rather than a set of
    # numbers dressed up as levels.
    if all(r.get("why", "").startswith("حسابي") for r in rungs[1:]):
        rungs[0]["note"] = ("فوق السعر ما في مستويات مسجّلة — الأهداف حسابية "
                            "بمضاعفات الخطر، مو مستويات سوق")
    return rungs


def _ladder_line(direction: str, entry: float, stop: float,
                 res: list[float], sup: list[float], gain_usd: float,
                 fib: dict | None = None) -> str | None:
    """The ladder as one owner-facing line, or None -- one formatter, so every
    card that shows the ladder shows the SAME numbers."""
    lad = _target_ladder(direction, entry, stop, res, sup, gain_usd, fib)
    if not lad:
        return None
    return " · ".join(f"{i + 1}) {num(r['level'])} (+${r['gain_usd']:.0f})"
                      for i, r in enumerate(lad))


def frame_agrees(direction: str, live: float,
                 b15: list[dict] | None = None) -> bool:
    """Does the live price agree with `direction` on the filter frame?

    A long wants price ABOVE the frame's EMA20, a short BELOW it. A missing
    frame or an unreadable EMA20 returns True: the filter is a guard, and it
    must never be the reason the desk stops trading entirely.
    """
    if not TREND_FILTER_TF:
        return True
    try:
        b = b15 if b15 is not None else bars(TREND_FILTER_TF, 300)
        b = closed(b, TREND_FILTER_TF)
        e = ema([x["close"] for x in b], 20)
        if e is None:
            return True
        return live > e if direction == "long" else live < e
    except Exception:  # noqa: BLE001
        return True


def filter_status(direction: str, b15: list[dict] | None = None) -> dict:
    """The combo's quality gate, read once on the 15m frame.

    Four independent gates, all of which must pass for a plan to be worth
    stating: ADX in a trend band (not chop, not extended), ATR inside a
    volatility band (alive but not wild), MACD histogram turning the entry's
    way, and RSI in a pullback band (a long is a dip, not a chase). Every gate
    fails OPEN when its reading is missing -- the gate is a quality filter, and
    a filter that fails closed is a desk that goes silent on a data blip.

    Returns {"ok", "failed", "readings"} so a card can show the owner exactly
    which gate held a trade back, and by how much.
    """
    try:
        b = b15 if b15 is not None else bars("15m", 300)
    except Exception:  # noqa: BLE001 - a broken feed must not silence the desk
        b = []
    b = closed(b, "15m")
    live = b[-1]["close"] if b else 0.0
    rsi_v = rsi([x["close"] for x in b]) if b else None
    atr_v = atr(b) if b else None
    adx_v = adx_series(b)[-1] if b else None
    hist = macd_hist_series(b)
    h, hp = (hist[-1], hist[-2]) if len(hist) >= 2 else (None, None)
    lo, hi = RSI_LONG if direction == "long" else RSI_SHORT
    atr_pct = (atr_v / live) if (atr_v and live > 0) else None

    gates = {
        "ADX": "adx" not in FILTER_GATES
        or adx_v is None or ADX_MIN <= adx_v <= ADX_MAX,
        "ATR": "atr" not in FILTER_GATES
        or atr_pct is None or ATR_MIN_PCT <= atr_pct <= ATR_MAX_PCT,
        "MACD": "macd" not in FILTER_GATES
        or h is None or hp is None or (h > hp if direction == "long"
                                       else h < hp),
        "RSI": "rsi" not in FILTER_GATES
        or rsi_v is None or lo <= rsi_v <= hi,
    }
    readings = {"rsi": rsi_v, "adx": adx_v, "atr_pct": atr_pct,
                "macd_hist": h, "macd_prev": hp}
    return {"ok": all(gates.values()),
            "failed": [k for k, v in gates.items() if not v],
            "readings": readings}


def _filter_line(fs: dict) -> str:
    """One owner-facing line naming the gate that held a trade back."""
    r = fs["readings"]
    names = {"ADX": "ADX (قوة الاتجاه)", "ATR": "ATR (التقلب)",
             "MACD": "MACD (الزخم)", "RSI": "RSI (التشبّع)"}
    parts = []
    for k in fs["failed"][:2]:
        v = r.get({"ADX": "adx", "ATR": "atr_pct", "MACD": "macd_hist",
                   "RSI": "rsi"}[k])
        if k == "ATR" and v is not None:
            shown = f"{v*100:.2f}%"
        elif v is None:
            shown = "—"
        else:
            shown = f"{v:.0f}" if k != "MACD" else f"{v:+.2f}"
        parts.append(f"{names[k]} {shown}")
    return " · ".join(parts)


def nochase_status(direction: str, b15: list[dict] | None = None) -> dict:
    """The no-chase gate: is this entry buying the top / selling the bottom?

    Selling into deep oversold (or buying into deep overbought) on the filter
    frame means entering AFTER the move, at the edge of the range -- the point
    the owner's own eye refused. It is read on a CLOSED bar only; on the forming
    bar the same rule measured a loss instead of a gain (see the constant).

    Fails OPEN when the reading is missing, like every other gate here: a data
    blip must not silence the desk.
    """
    side = "long" if direction == "long" else "short"
    if not NOCHASE_ON or side not in NOCHASE_SIDES:
        return {"ok": True, "rsi": None, "tf": NOCHASE_TF, "limit": None}
    try:
        b = b15 if NOCHASE_TF == "15m" and b15 is not None \
            else bars(NOCHASE_TF, 300)
        b = closed(b, NOCHASE_TF)
    except Exception:  # noqa: BLE001 - a broken feed must not silence the desk
        b = []
    r = rsi([x["close"] for x in b]) if len(b) > 15 else None
    if r is None:
        return {"ok": True, "rsi": None, "tf": NOCHASE_TF, "limit": None}
    limit = NOCHASE_RSI if side == "short" else 100.0 - NOCHASE_RSI
    ok = (r >= limit) if side == "short" else (r <= limit)
    return {"ok": ok, "rsi": r, "tf": NOCHASE_TF, "limit": limit}


def _no_setup_detail(direction: str, res: list[float],
                     sup: list[float]) -> str:
    """The owner-facing reason the desk is waiting: name BOTH bases it needs.

    A refusal must teach the owner what would change the answer -- "ما في أساس"
    alone is the kind of vague non-answer he keeps catching.
    """
    if direction == "short":
        retrace = min(res) if res else None
        brk = sup[0] if sup else None
        bits = []
        if retrace is not None:
            bits.append(f"ارتداد لـ {num(retrace)} ورفض")
        if brk is not None:
            bits.append(f"كسر {num(brk)} بإغلاق {_basis_ar()}")
        what = " أو ".join(bits) if bits else "مستوى واضح"
        return f"الاتجاه هابط بس ما في أساس — بدي {what}، مو دخول بنص النطاق."
    retrace = max(sup) if sup else None
    brk = res[0] if res else None
    bits = []
    if retrace is not None:
        bits.append(f"ارتداد لـ {num(retrace)} ورفض")
    if brk is not None:
        bits.append(f"إغلاق {_basis_ar()} فوق {num(brk)}")
    what = " أو ".join(bits) if bits else "مستوى واضح"
    return f"الاتجاه صاعد بس ما في أساس — بدي {what}، مو مطاردة."


def _entry_setup(direction: str, live: float,
                 res: list[float], sup: list[float],
                 b1: list[dict] | None = None) -> dict | None:
    """Has the price EARNED an entry on `direction`? The desk's entry basis.

    The owner's rule, stated three times: no entry in the middle of the range.
    Two bases, and only two:
      * "retrace" -- price is AT the level it bets against and the last CLOSED
        basis bar rejected it: a short whose bar poked resistance and closed
        back BELOW it; a long whose bar dipped to support and closed back ABOVE;
      * "break" -- the last CLOSED basis bar closed a hair PAST the level it
        bets with: a short below support (sup[0] - BREAK_EPS), a long above
        resistance (res[0] + BREAK_EPS).
    The bar is the basis frame (1h, or 15m when the fast-basis switch is on).
    Returns {"kind", "level", "entry"} or None. `entry` is the market price the
    trade would take now -- the basis was met on THIS closed bar, so it is the
    desk's own setup, not a chase.
    """
    if direction == "short":
        level = min(res) if res else None
    else:
        level = max(sup) if sup else None
    if level is None:
        return None
    tf = _basis_tf()
    try:
        b1 = closed(b1 if b1 is not None else bars(tf, 300), tf)
    except Exception:  # noqa: BLE001 - a broken feed must not open a trade
        return None
    if not b1:
        return None
    last = b1[-1]
    hi, lo, cl = last["high"], last["low"], last["close"]
    if direction == "short":
        if sup and cl < sup[0] - BREAK_EPS:
            return {"kind": "break", "level": sup[0],
                    "entry": sup[0] - BREAK_EPS}
        # A retrace only counts while price is STILL at the level: a rejection
        # the price has since run away from is a chase, not a bounce.
        if (hi >= level - ENTRY_BASIS_PTS and cl < level
                and abs(live - level) <= ENTRY_BASIS_PTS):
            return {"kind": "retrace", "level": level, "entry": live}
    else:
        if res and cl > res[0] + BREAK_EPS:
            return {"kind": "break", "level": res[0],
                    "entry": res[0] + BREAK_EPS}
        if (lo <= level + ENTRY_BASIS_PTS and cl > level
                and abs(live - level) <= ENTRY_BASIS_PTS):
            return {"kind": "retrace", "level": level, "entry": live}
    return None


def plan_check(m: dict | None = None) -> dict:
    """The one decision engine, WITH its reason -- the owner asked to hear why
    a trade is taken, and (just as important) why one is NOT.

    Returns {"plan": p or None, "reason": <code>, "detail": <owner-facing str>}.
    `plan()` is this function's "plan" field, so every card and the auto-desk
    read one engine and can never disagree.

    The gates, in the order they are checked. A gate that FAILS means NO trade
    -- the owner said "المهم تكون صفقة صحيحة": a trade must clear every gate or
    it is not taken.

      1. closed      -- the market is shut; never a signal on a dead price.
      2. no_signal   -- the frames do not agree and no fib wall was rejected.
      3. trend       -- the 15m candle disagrees with the direction (a long
                        while price sits under the 15m EMA20 = buying a falling
                        tape). His own journal: this kept every winner and
                        blocked every loser.
      4. gate        -- the quality gate (ADX band, ATR band) failed.
      5. chase       -- the entry is late: selling into deep oversold (or buying
                        into deep overbought) on the filter frame. The owner's
                        own eye refused this exact entry, and the backtest
                        agrees (see the NOCHASE_* constants).
    """
    m = m or read_market()
    q, live, trends = m["q"], m["live"], m["trends"]
    if not market_open(q) or live <= 0:
        return {"plan": None, "reason": "closed",
                "detail": "السوق مسكّر — ما بعطي إشارة على سعر ميت."}
    up = sum(1 for tf in FRAMES if trends.get(tf) == 1)
    dn = sum(1 for tf in FRAMES if trends.get(tf) == -1)
    res, sup = _levels(live)

    def sized(direction: str, level: float | None = None,
              entry: float | None = None) -> dict:
        # A long's stop belongs just BELOW the nearest support; a short's just
        # ABOVE the nearest resistance. `level` overrides that when the caller
        # knows the exact wall the trade is betting against. `entry` overrides
        # the market print when the basis named its own price.
        if level is None:
            level = (max(sup) if sup else None) if direction == "long" \
                else (min(res) if res else None)
        p = _sized(live if entry is None else entry, direction, level)
        p["up"], p["dn"] = up, dn
        p["strong"] = (up if direction == "long" else dn) >= STRONG_FRAMES
        # Carry the 15m RSI so the open card can say the entry is late, the
        # same way every other card does. The plan dict is never persisted
        # (_write_plan stores only entry/stop/target), so this is a view field.
        p["r15"] = (m.get("rsis") or {}).get("15m")
        return p

    # 1. A confirmed trend, or the retracement of a dominant leg. Same source as
    #    the card, so the desk and the card cannot disagree.
    direction = None
    level = None
    if up >= CONFIRM_FRAMES:
        direction = "long"
    elif dn >= CONFIRM_FRAMES:
        direction = "short"
    else:
        trig = _wall_trigger(live)
        if trig is not None:
            direction, level, _nxt = trig
    if direction is None:
        return {"plan": None, "reason": "no_signal",
                "detail": (f"الفريمات ما اتفقت ({up}/6 صعود · {dn}/6 هبوط) "
                           f"وما في جدار فيبو مرفوض.")}

    p = sized(direction, level)
    side = "long" if direction == "long" else "short"
    # A wall trade (no frame agreement, the fib retracement was rejected) is by
    # nature COUNTER to the short frames -- so the 15m candle filter, which
    # demands the price agree with the entry, would veto every one of them. The
    # wall is its own confirmation: the 1h bar already touched the wall and
    # closed back on the leg's side. So the trend filter applies ONLY to a
    # frame-agreed entry, not to the wall.
    from_trend = up >= CONFIRM_FRAMES or dn >= CONFIRM_FRAMES

    # THE ENTRY BASIS. The owner's rule: never open at market in the middle of
    # the range. A frame-agreed entry must have EARNED the price -- a level
    # rejected on the last closed 1h bar, or a level broken on it. A wall trade
    # already IS a rejection, so the gate does not apply to it. Computed here
    # but judged LAST, so a more specific refusal (a dead tape, a chase) keeps
    # its own name.
    setup = None
    if ENTRY_BASIS_ON and from_trend:
        setup = _entry_setup(direction, live, res, sup)

    # The 15m bars are read ONCE and shared by both filters, so a plan sized
    # from one read can never be judged against a different one -- and only when
    # a filter that needs them is actually live.
    b15 = None
    if (TREND_FILTER_ON and from_trend) or FILTERS_ON:
        try:
            b15 = bars(TREND_FILTER_TF, 300)
        except Exception:  # noqa: BLE001 - a broken feed must not silence the desk
            b15 = None

    # 2. The trend filter: the entry must agree with the 15m candle. A RETRACE
    #    (sell-the-bounce / buy-the-dip) is EXEMPT when BOUNCE_ENTRY is on: such
    #    an entry sits on the wrong side of the 15m EMA20 by construction -- the
    #    filter was built to refuse exactly it -- so without the exemption the
    #    desk can only chase the breakdown, never sell the bounce. The rejected
    #    level IS the confirmation, the same exemption the wall trade gets.
    bounce = (BOUNCE_ENTRY and setup is not None
              and setup.get("kind") == "retrace")
    if (TREND_FILTER_ON and from_trend and not bounce
            and not frame_agrees(side, live, b15)):
        return {"plan": None, "reason": "trend",
                "detail": ("السعر على فريم 15د ضد اتجاه الصفقة "
                           "(الشمعة ما تأكدت) — ما بدخل ضد الشمعة.")}

    # 3. The quality gate (ADX/ATR), read on the 15m frame. Applied to every
    #    entry, the wall included: a chop tape is not worth trading either way.
    if FILTERS_ON:
        fs = filter_status(side, b15)
        if not fs["ok"]:
            return {"plan": None, "reason": "gate",
                    "detail": f"بوابة الجودة ما تحققت: {_filter_line(fs)}"}

    # 4. The no-chase gate: never SELL into deep oversold / BUY into deep
    #    overbought. The owner's own read refused exactly this entry ("selling
    #    from here is chasing"), and the backtest agrees (see the constants).
    cs = nochase_status(side, b15)
    if not cs["ok"]:
        return {"plan": None, "reason": "chase",
                "detail": (f"دخول متأخر — RSI({cs['tf']}) {cs['rsi']:.0f} "
                           f"{'تحت' if side == 'short' else 'فوق'} "
                           f"{cs['limit']:.0f}: السعر ركض وما بقى فيه مجال، "
                           f"ما بمشي ورا الحركة.")}
    p["nochase_rsi"] = cs["rsi"]
    p["nochase_tf"] = cs["tf"]

    # 5. THE ENTRY BASIS, judged last so a more specific refusal keeps its name.
    #    No rejected level and no confirmed break on the last closed 1h bar
    #    means the price is parked mid-range: that is the chase the owner keeps
    #    refusing, so the desk waits and names what it needs.
    if ENTRY_BASIS_ON and from_trend:
        if setup is None:
            return {"plan": None, "reason": "no_setup",
                    "detail": _no_setup_detail(direction, res, sup)}
        # Size from the basis price, not the raw market print, so the card's
        # entry IS the level the setup names -- one number, not two.
        p = sized(direction, level, entry=setup["entry"])
        p["nochase_rsi"] = cs["rsi"]
        p["nochase_tf"] = cs["tf"]
        p["basis"] = setup["kind"]
        p["basis_level"] = setup["level"]
    # The take-profit ladder, from the market's own levels. Attached to every
    # taken plan (basis or wall) so no card can quote a different ladder.
    ladder = _target_ladder(p["direction"], p["entry"], p["stop"], res, sup,
                            p["gain_usd"], fib_levels(p["entry"]))
    if ladder:
        p["ladder"] = ladder
    return {"plan": p, "reason": "ok", "detail": ""}


def plan(m: dict | None = None) -> dict | None:
    """MY read, sized into a trade -- the desk's one decision engine.

    Thin wrapper over plan_check() so every existing caller keeps working while
    the reason travels with the decision. A trade exists ONLY when every gate
    passes (see plan_check); otherwise this returns None.
    """
    return plan_check(m)["plan"]


def verify_setup(direction: str, entry: float | None = None,
                 m: dict | None = None) -> dict:
    """Re-check ONE recommendation against the same gates, before money moves.

    The owner asked for a "التحقق من التوصية" box: a place to press before
    entering a trade and be told, in the desk's own words, whether the setup is
    still true. The honest answer is not a second opinion -- it is the SAME
    gates plan_check() applies, run again on the tape as it is NOW, so a setup
    that has since broken is refused by the same rule that would have refused it
    at the start.

    `direction` is "long"/"short"; `entry` is the price the owner is about to
    take (defaults to the live print). Returns:

      {"ok": bool, "verdict": "نعم"/"لا"/"حذر", "checks": [{name, ok, detail}],
       "strength": {...} | None, "reason": <code>}

    Every check is named and reported either way -- a green light with no
    visible checks is the tip this desk exists to replace.
    """
    m = m or read_market()
    q, live, trends = m["q"], m["live"], m["trends"]
    side = "long" if direction == "long" else "short"
    long_side = side == "long"
    at = float(entry) if entry else live
    checks: list[dict] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    # 1. The market must be open. Everything below is meaningless on a dead
    #    price, so this check failing ends the verification, not just its row.
    if not market_open(q) or live <= 0:
        # The row is NAMED for what it found, not for what it hoped to find: a
        # check labelled "market open" with a red cross and "market closed" in
        # the detail reads as a contradiction at a glance.
        add("السوق مسكّر", False, "ما في سعر حقيقي نتحقق منه — التوصية "
                                  "معلّقة لحد ما يفتح السوق.")
        return {"ok": False, "verdict": "لا", "checks": checks,
                "strength": None, "reason": "closed"}
    add("السوق مفتوح", True, f"السعر الحالي {num(live)}")

    # 2. The frames -- the FIRST word in the grade, so the first check here.
    agree = sum(1 for tf in FRAMES if trends.get(tf) == (1 if long_side else -1))
    against = sum(1 for tf in FRAMES if trends.get(tf) == (-1 if long_side else 1))
    add("الفريمات معك", agree >= CONFIRM_FRAMES,
        f"{agree}/{len(FRAMES)} مع {('الصعود' if long_side else 'الهبوط')}"
        + (f" · {against} ضدّك" if against else ""))

    # 3. The 15m candle filter -- the exact rule that keeps the desk out of a
    #    falling tape while it is long.
    b15: list[dict] = []
    try:
        b15 = closed(bars("15m", 300), "15m")
    except Exception:  # noqa: BLE001 - a dead frame must not fake a pass
        b15 = []
    if b15:
        bounce = (BOUNCE_ENTRY and False)   # a re-check has no setup kind
        ok = (not TREND_FILTER_ON) or bounce or frame_agrees(side, live, b15)
        add("شمعة 15د معك", ok,
            "الشمعة تؤكد الاتجاه" if ok else
            "الشمعة 15د ضد الصفقة — ما تدخل ضد الشمعة")
    else:
        add("شمعة 15د معك", False, "ما قدرت أقرأ فريم 15د — ما بقدر أأكد")

    # 4. The quality gate, the same four readings plan_check refuses on.
    if b15:
        fs = filter_status(side, b15)
        add("بوابة الجودة", fs["ok"], _filter_line(fs))
    else:
        add("بوابة الجودة", False, "بلا فريم — البوابة ما بتنقرأ")

    # 5. The no-chase rule: never sell deep oversold / buy deep overbought.
    if b15:
        cs = nochase_status(side, b15)
        add("الدخول مو متأخر", cs["ok"],
            f"RSI({cs['tf']}) {cs['rsi']:.0f}" +
            ("" if cs["ok"] else
             f" — تجاوز {cs['limit']:.0f}، السعر ركض وما بقى مجال"))
    else:
        add("الدخول مو متأخر", False, "بلا فريم — ما في قياس")

    # 6. Distance from the live price. A recommendation priced far from where
    #    the market is now is a resting order, not a trade to take this minute
    #    -- saying so prevents entering at a price the setup never named.
    atr_1h = (m.get("atrs") or {}).get("1h")
    dist = abs(at - live)
    far = isinstance(atr_1h, (int, float)) and atr_1h > 0 \
        and dist > 0.25 * atr_1h
    add("السعر قريب من الدخول", not far,
        f"يبعد {dist:.0f} نقطة" + (" — طلب معلّق، مو دخول هلّق" if far else ""))

    # The strength of the setup AS IT IS NOW, built from the same dict shape
    # the cards use, so the verify box and the card cannot disagree.
    res: list[float] = []
    sup: list[float] = []
    with suppress(Exception):
        res, sup = _levels(live)
    basis = None
    if sup and long_side:
        basis = sup[0]
    elif res and not long_side:
        basis = res[0]
    probe: dict = {"direction": side, "entry": at, "basis": basis,
                   "r15": (m.get("rsis") or {}).get("15m")}
    with suppress(Exception):
        probe.update(_sized(at, side, basis))
        probe.update(_trade_brief(probe, m, live, res, sup, None, None,
                                  filter_status(side, b15) if b15 else None))
    strength = None
    with suppress(Exception):
        adx_v = adx_series(b15)[-1] if b15 else None
        strength = signal_strength(probe, m, adx_v)

    # The verdict is the WEAKEST link, not an average: a setup is only worth
    # taking if every gate passes, exactly as plan_check() treats them. One
    # failed check is a "لا" however good the rest looks -- averaging would let
    # a strong score paper over a dead frame.
    failed = [c for c in checks if not c["ok"]]
    ok_all = not failed
    verdict = "نعم" if ok_all else ("حذر" if len(failed) == 1 else "لا")
    return {"ok": ok_all, "verdict": verdict, "checks": checks,
            "strength": strength,
            "reason": "ok" if ok_all else "failed"}


def _plan_lines(p: dict) -> list[str]:
    d = "شراء 🟢" if p["direction"] == "long" else "بيع 🔴"
    # WHY the stop is where it is: the owner asked me to place it myself, so the
    # card has to say what placed it -- the level plus its volatility buffer, or
    # the $9 default when no level was close enough to matter. A stop with no
    # stated reason is the same as no stop.
    if p.get("stop_from_level"):
        stop_why = "خلف المستوى + مساحة تقلّب"
    else:
        stop_why = f"الافتراضي (${STOP_PICK_USD:.0f})"
    lines = [f"{d} · دخول {num(p['entry'])}",
             f"🛡 الوقف {num(p['stop'])} "
             f"(−{p['risk_pts']:.1f} نقطة = −${p['risk_usd']:.0f}) — {stop_why}"]
    ladder = p.get("ladder") or []
    if ladder:
        # The ladder: rung 1 is the graded target, the rest are runners -- each
        # one labelled with the thing on the chart that earns it, so the owner is
        # reading a plan and not five numbers.
        lines.append(f"🎯 الهدف ١ {num(ladder[0]['level'])} "
                     f"(+${ladder[0]['gain_usd']:.0f})")
        if len(ladder) > 1:
            lines.append("🎯 سلّم الأهداف:")
        for i, r in enumerate(ladder[1:], 2):
            why = r.get("why") or ""
            lines.append(f"   {i}) {num(r['level'])} (+${r['gain_usd']:.0f})"
                         + (f" — {why}" if why else ""))
        if ladder[0].get("note"):
            lines.append(f"   <i>{ladder[0]['note']}</i>")
    else:
        lines.append(f"🎯 الهدف {num(p['target'])} "
                     f"(+{p['gain_usd']/POINT_VALUE:.1f} نقطة = "
                     f"+${p['gain_usd']:.0f})")
    lines.append(f"📊 R:R {p['rr']:.2f} · لوت {LOT} · حساب ${ACCOUNT_USD:.0f}")
    return lines


def _news_items_merged() -> list[tuple]:
    """The news the cards show: live pull (if on) PLUS the owner's manual list."""
    items: list[tuple] = []
    if NEWS_LIVE:
        with suppress(Exception):      # a dead feed must not hide the list
            items = list(_news_fetch())
    items += [tuple(x) for x in NEWS_ITEMS]
    return items


def _trend_side(m: dict) -> str | None:
    """The side the frame count leans -- a thin view of the ONE bias producer.

    The news line and the divergence tell are tied to the direction the desk
    leans, and that must be the trend, not the distance to the nearest level:
    the owner caught the scenario card reading the news "against you" (long)
    while the map read it "with you" (short) on the SAME 6/6 down tape. It
    delegates to _market_bias so there is exactly one direction rule.
    """
    d = _market_bias(m.get("trends") or {})[0]
    return "short" if d == -1 else "long" if d == 1 else None


def _news_context(side: str | None) -> str | None:
    """One honest line: does the news lean with or against THIS direction?

    INFORMATION ONLY -- it never changes the plan or the levels, it only tells
    the owner whether the headlines agree with the trade in front of him, the
    same link the report makes by hand. `side` is "short"/"long"/None. Dollar
    strength and Fed rate hikes press gold down; a US inflation print is a
    volatility warning whatever the direction.
    """
    items = _news_items_merged()
    if not items:
        return None
    titles = " ".join(str(it[1]) for it in items)
    hawkish = any(k in titles for k in
                  ("الدولار", "الفائدة", "الفيدرالي", "الفيدرال", "DXY"))
    cpi = "CPI" in titles or "التضخم" in titles
    parts: list[str] = []
    if hawkish and side == "short":
        parts.append("الخبر معك: قوة دولار/رفع فائدة — يدعم الهبوط.")
    elif hawkish and side == "long":
        parts.append("⚠️ الخبر ضدّك: قوة دولار/رفع فائدة — يضغط عالذهب.")
    elif hawkish:
        parts.append("قوة دولار/رفع فائدة — ميل هابط عالذهب.")
    if cpi:
        parts.append("⚠️ خطر تقلّب: بيانات التضخم الأميركي اليوم/قريباً.")
    if not parts:
        return None
    return "📰 <i>" + " ".join(parts) + " (معلومة فقط — مو إشارة)</i>"


def _fragility(m: dict) -> tuple[str, int, float] | None:
    """The hair-trigger fact: (side_label, agreeing_frames, gap_in_ATR) when a
    5/6-6/6 tilt has price resting ON the 15m averages, else None.

    ONE producer for this tell -- the bot's cards AND the map's insights both
    format from here, so the two can never describe the same tape differently.
    It is a FACT (price is g x ATR from the average), not a forecast.
    """
    g = (m.get("gap") or {}).get("15m")
    trends = m.get("trends") or {}
    up = sum(1 for tf in FRAMES if trends.get(tf) == 1)
    dn = sum(1 for tf in FRAMES if trends.get(tf) == -1)
    if isinstance(g, (int, float)) and g < 0.25 and (up >= 5 or dn >= 5):
        return ("هابط", dn, g) if dn >= 5 else ("صاعد", up, g)
    return None


def _fragility_note(m: dict) -> str | None:
    """The hair-trigger warning as a card line -- the owner caught the bot
    calling the tape "هابط" with no word that the tilt was this thin."""
    f = _fragility(m)
    if not f:
        return None
    side, n, g = f
    return (f"⚠️ <b>الاتجاه هشّ</b> — {side} {n}/6 بس السعر ملزوق على "
            f"المتوسط (على بعد {g:.2f}×ATR). شوية نقاط بتقلبو، "
            "فلا تعاند المستوى هون.")


def _divergence_note(side: str | None) -> str | None:
    """The divergence tell, in one owner-facing line -- the map's own
    divergence_read(), the SAME producer, so the bot and the map can never say
    different things about momentum. Reports only the tells that matter for THIS
    side: a bullish divergence for a sell (the fall is tiring), a bearish one for
    a buy. A fact about the last two swings, never a prediction.
    """
    try:
        hits = divergence_read()
    except Exception:  # noqa: BLE001 - a broken frame must not kill the card
        return None
    if not hits:
        return None
    want = "دايفرجنس إيجابي" if side == "short" else (
        "دايفرجنس سلبي" if side == "long" else None)
    pick = [h for h in hits if h.get("kind") == want] if want else hits
    if not pick:
        return None
    return "👁 " + " · ".join(h["text"] for h in pick[:2])


def _entry_choice(side: str, live: float,
                  res: list[float], sup: list[float]) -> str | None:
    """When a break entry beats the market entry, say so with both R:Rs.

    The owner caught the desk showing a market sell (R:R 1.67) when the level
    break -- sell the support break -- sized R:R 2.2, the better trade. This
    compares the two with the SAME _sized() the desk trades on and, only when
    the break is strictly better, names it. No advice is invented: the numbers
    come from one engine.
    """
    try:
        dn_trig, up_trig = _break_levels(res, sup)
        if side == "short" and sup and dn_trig is not None:
            brk = _sized(dn_trig, "short", sup[0])
            mkt = _sized(live, "short", min(res) if res else None)
            if brk["rr"] > mkt["rr"] + 0.05:
                return (f"🎯 <b>الأفضل: بِع كسر {num(dn_trig)}</b> · "
                        f"R:R {brk['rr']:.2f} — بدل الدخول الفوري بالسعر "
                        f"(R:R {mkt['rr']:.2f}).")
        elif side == "long" and res and up_trig is not None:
            brk = _sized(up_trig, "long", res[0])
            mkt = _sized(live, "long", max(sup) if sup else None)
            if brk["rr"] > mkt["rr"] + 0.05:
                return (f"🎯 <b>الأفضل: اشتري اختراق {num(up_trig)}</b> · "
                        f"R:R {brk['rr']:.2f} — بدل الدخول الفوري بالسعر "
                        f"(R:R {mkt['rr']:.2f}).")
    except Exception:  # noqa: BLE001 - a missing level must not kill the card
        return None
    return None


def card_recommend() -> str:
    """The recommendation -- ONE answer, the same one the 'شو تعمل' card gives.

    It reads the shared _verdict() dict, NOT plan() alone: if a trade is already
    open the answer is "manage it", never a fresh "enter" that contradicts the
    action card in the same minute. plan() is the desk's trade engine; _verdict()
    wraps it with the live state (open / closed / wait) so both cards speak from
    one mouth.
    """
    m = read_market()
    v = _verdict(m)
    if v["state"] == "closed":
        return ("🎯 <b>التوصية</b> — XAUUSD\n<b>لا صفقة</b> — السوق مسكّر.\n\n"
                "<i>ما بعطي إشارة على سعر ميت.</i>")
    if v["state"] == "hold":
        t = v["trade"]
        d = 1 if t["direction"] == "long" else -1
        live = m["live"]
        r_now = ((live - float(t["entry"])) * d /
                 abs(float(t["entry"]) - float(t["stop"]))
                 if abs(float(t["entry"]) - float(t["stop"])) else 0)
        dir_txt = "شراء 🟢" if d == 1 else "بيع 🔴"
        frag = _fragility_note(m)
        ftail = f"\n{frag}" if frag else ""
        return ("🎯 <b>التوصية</b> — XAUUSD\n"
                f"📂 <b>عندك صفقة مفتوحة #{t['id']}</b> ({dir_txt}) — "
                "خلّيها تشتغل.\n"
                f"دخل {num(t['entry'])} · وقف {num(t['stop'])} · "
                f"هدف {num(t['target'])}\n"
                f"حالياً <b>{r_now:+.2f}R</b> · السعر {num(live)}\n\n"
                "<i>ما بفتح جديدة بنفس الاتجاه — صفقة وحدة بالمخاطرة.</i>"
                + ftail)
    if v["state"] == "enter":
        p = v["plan"]
        note = _late_note("sell" if p["direction"] == "short" else "buy",
                          m["rsis"].get("15m"))
        tail = f"\n⚠️ {note}" if note else ""
        side = "short" if p["direction"] == "short" else "long"
        # The same eye the map carries: the fragility tell, the momentum
        # divergence, and -- when a level break sizes a better R:R than the
        # market entry -- the better trade named with both R:Rs. All facts, all
        # from one engine; the plan itself is untouched.
        live = m["live"]
        res, sup = _levels(live)
        extra: list[str] = []
        for line in (_fragility_note(m), _divergence_note(side),
                     _entry_choice(side, live, res, sup)):
            if line:
                extra.append(line)
        etail = ("\n" + "\n".join(extra)) if extra else ""
        nl = _news_context(side)
        ntail = f"\n{nl}" if nl else ""
        return ("🎯 <b>التوصية</b> — " + SYMBOL + "\n" +
                "\n".join(_plan_lines(p)) + tail + etail + ntail + "\n\n"
                "<i>التزام بالمخاطرة — كل صفقة على حسابك.</i>")
    # wait: the same conditions the action card states, so the two agree.
    up, dn = v["up"], v["dn"]
    lean, mark = v["lean"], v["mark"]
    frag = _fragility_note(m)
    ftail = f"\n{frag}" if frag else ""
    if v.get("wall"):
        want = "بيع" if v.get("direction") == "short" else "شراء"
        return ("🎯 <b>التوصية</b> — XAUUSD\n"
                f"<b>لا صفقة بعد</b> — لسا ما لمس الجدار "
                f"<b>{num(v['wall'])}</b>.\n"
                f"<i>استنى يلمسه ويغلق 1س {want}، وبعدها ادخل.</i>" + ftail)
    if v.get("reason") == "no_setup":
        return ("🎯 <b>التوصية</b> — XAUUSD\n"
                f"<b>لا صفقة</b> — {v.get('detail')}\n\n"
                "<i>ما بدخل بنص النطاق — بدي ارتداد مرفوض أو كسر مؤكد.</i>"
                + ftail)
    if up >= CONFIRM_FRAMES or dn >= CONFIRM_FRAMES:
        way = "صاعد" if up >= CONFIRM_FRAMES else "هابط"
        return ("🎯 <b>التوصية</b> — XAUUSD\n"
                f"<b>لا صفقة</b> — الاتجاه {way} بس السعر لسا ما وصل "
                "لزناد الدخول.\n\n"
                "<i>ما بدخل عالملاحقة — استنى يرتد للجدار.</i>" + ftail)
    return ("🎯 <b>التوصية</b> — XAUUSD\n"
            f"<b>لا صفقة</b> — الفريمات ما اتفقت "
            f"({CONFIRM_FRAMES}/6 مطلوبة).\n"
            f"ميل القراءة: {mark} <b>{lean}</b>\n\n"
            "<i>ما بعطي إشارة لما السوق محتار.</i>")


def card_ping() -> str:
    """The heartbeat card: the owner's SIX numbers and nothing else.

    He asked for "بطاقة اليوم كل ساعتين" -- a fixed-clock pulse, not a new
    opinion. It formats the SAME `_verdict()` dict every other card reads, so
    the pulse can never contradict the card behind a button in the same minute.
    Returns "" when the market is shut: a card on a dead price is not a card.
    """
    m = read_market()
    v = _verdict(m)
    if v["state"] == "closed":
        return ""
    now = datetime.now(timezone(timedelta(hours=TZ_OFFSET_H)))
    rows = [("💰 السعر", num(m["live"]))]
    if v["state"] == "hold":
        t = v["trade"]
        d = 1 if t["direction"] == "long" else -1
        room = abs(float(t["entry"]) - float(t["stop"])) or 1.0
        r_now = (m["live"] - float(t["entry"])) * d / room
        rows += [("🎯 الدخول", num(t["entry"])),
                 ("🛑 الوقف", num(t["stop"])),
                 ("🏁 الهدف", num(t["target"])),
                 ("✅ الشرط", "خلّيها تشتغل — لا تفتح ثانية بنفس الاتجاه"),
                 ("⚙️ المشغّل", f"صفقة #{t['id']} · {r_now:+.2f}R")]
    elif v["state"] == "enter":
        p = v["plan"]
        ladder = p.get("ladder") or []
        side = "شراء" if p["direction"] == "long" else "بيع"
        tgt = ladder[0]["level"] if ladder else p["target"]
        agree = max(p.get("up", 0), p.get("dn", 0))
        rr = f"R:R {p['rr']:.2f} · مخاطرة ${p['risk_usd']:.0f}"
        rows += [("🎯 الدخول", num(p["entry"])),
                 ("🛑 الوقف", num(p["stop"])),
                 ("🏁 الهدف", num(tgt)),
                 ("✅ الشرط", f"{side} — {agree}/{len(FRAMES)} فريم معك"),
                 ("⚙️ المشغّل", rr)]
    else:
        wall = v.get("wall")
        if wall:
            want = "بيع" if v.get("direction") == "short" else "شراء"
            cond = f"يلمس {num(wall)} ويقفل 1س {want}"
        elif v.get("reason") == "no_setup":
            cond = v.get("detail") or "ما في أساس للدخول"
        else:
            cond = "استنى — السعر لسا ما وصل زناد الدخول"
        lean = f"ميل {v.get('mark', '')} {v.get('lean', '')}"
        tally = f"{v.get('up', 0)}ص/{v.get('dn', 0)}هـ"
        rows += [("🎯 الدخول", "—"), ("🛑 الوقف", "—"), ("🏁 الهدف", "—"),
                 ("✅ الشرط", cond),
                 ("⚙️ المشغّل", f"{lean} · {tally}")]
    body = "\n".join(f"{k} <b>{val}</b>" for k, val in rows)
    return f"🕐 <b>بطاقة الذهب</b> · {now:%H:%M} {TZ_LABEL}\n{body}"


# ========================================================================
# the journal
# ========================================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL, direction TEXT NOT NULL,
    entry REAL NOT NULL, stop REAL NOT NULL, target REAL,
    size REAL, opened_at TEXT NOT NULL, note TEXT,
    status TEXT NOT NULL DEFAULT 'open',
    result TEXT, exit_price REAL, r_multiple REAL, closed_at TEXT
);
"""

# The ladder columns, added by migration rather than by editing SCHEMA: a
# running journal already has rows, and `CREATE TABLE IF NOT EXISTS` would leave
# them without the new fields. `_migrate` adds each one only when it is absent,
# so an old book opens unchanged and a new trade gets the full set.
LADDER_COLUMNS = (
    ("targets", "TEXT"),          # JSON list of rung prices, in order
    ("rung_hit", "INTEGER DEFAULT 0"),   # how many rungs already banked
    ("realized_usd", "REAL DEFAULT 0"),  # money already taken off the table
    ("realized_r", "REAL DEFAULT 0"),    # its R, weighted by portion
    ("init_stop", "REAL"),        # the ORIGINAL stop: the R denominator
)

def _conn() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH, timeout=30)
    c.row_factory = sqlite3.Row
    return c


def _init_db() -> None:
    with closing(_conn()) as c:
        c.executescript(SCHEMA)
        _migrate(c)
        c.commit()


def _migrate(c: sqlite3.Connection) -> None:
    """Add the ladder columns to a journal that predates them.

    Idempotent by construction: each ALTER runs only when the column is missing,
    so this is safe on every boot and on a book restored from the pinned
    backup, which carries the OLD schema."""
    have = {r["name"] for r in c.execute("PRAGMA table_info(trades)")}
    for name, decl in LADDER_COLUMNS:
        if name not in have:
            c.execute(f"ALTER TABLE trades ADD COLUMN {name} {decl}")


def _utcnow() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse(stamp: str | None):
    if not stamp:
        return None
    s = stamp.replace("Z", "+00:00")
    try:
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else d.replace(tzinfo=UTC)
    except ValueError:
        return None


_LAST_EVENT: dict = {}


def _note_event(kind: str, title: str, body: str,
                url: str = "/app?tab=trades") -> None:
    """Remember what just happened, so the notification can SAY it.

    The push is an empty doorbell: the worker wakes and asks `/notify.json` what
    it missed. Without a recorded event that endpoint could only guess -- and it
    guessed the newest OPEN trade, so the phone announced a trade as NEW at the
    moment it closed. One event, written by the funnel that knows what happened.

    In memory on purpose: a push that arrives after a restart falls back to the
    book rather than replaying an event the owner has already read.
    """
    _LAST_EVENT.clear()
    _LAST_EVENT.update({"kind": kind, "title": title, "body": body,
                        "url": url, "at": _utcnow()})


def last_event() -> dict:
    """The last thing the desk told the phones about, or {} when nothing has
    happened since this process started."""
    return dict(_LAST_EVENT)


def _push_doorbell(force: bool = False) -> None:
    """Ring the phones. Silent on every failure.

    A push is a courtesy on top of the Telegram card, never a dependency: if the
    module is missing, the password is unset or the push service is down, the
    trade must still be recorded and the card must still go out. So this
    swallows everything and never blocks the desk -- the actual send runs in a
    thread (`notify_async`).

    `force` bypasses the master silence switch. That switch exists to stop the
    MARKET talking unprompted; an ad the owner just pressed "publish" on is a
    human speaking, so silencing the desk must not silence him.
    """
    try:
        if not force and alerts_are_off():
            return
        import push
        push.notify_async(os.environ.get("DESK_GATE_PASSWORD", "").strip())
    except Exception as exc:  # noqa: BLE001 - a doorbell must never break a trade
        print(f"push doorbell skipped: {type(exc).__name__}", flush=True)


def add_trade(direction, entry, stop, target=None, size=None, note=None,
              targets=None) -> int:
    """Record a new open trade.

    `targets` is the full ladder when there is one: the FIRST rung is also
    written to `target`, so every reader that knows nothing about ladders --
    the list line, the close card, the stats -- keeps working unchanged, and the
    extra rungs live beside it. The original stop is copied to `init_stop`
    because securing the trade MOVES `stop`, and R must stay measured against
    the risk the trade was actually taken at.
    """
    ladder = [float(x) for x in (targets or [])]
    first = ladder[0] if ladder else target
    with closing(_conn()) as c:
        cur = c.execute(
            "INSERT INTO trades (symbol,direction,entry,stop,target,size,"
            "opened_at,note,status,targets,init_stop) "
            "VALUES (?,?,?,?,?,?,?,?,'open',?,?)",
            (SYMBOL, direction, entry, stop, first, size, _utcnow(), note,
             json.dumps(ladder) if ladder else None, stop))
        c.commit()
        tid = int(cur.lastrowid or 0)
    # The phone's doorbell. `add_trade` is the ONE funnel every real entry goes
    # through -- the desk's own trades, an armed plan, and a hand-recorded one --
    # so hooking here cannot miss one. `restore_journal` writes its rows with
    # raw SQL precisely so a restart does not replay the book as new alerts.
    _note_event("open", f"صفقة جديدة #{tid}", _open_event_body(
        direction, entry, stop, first))
    _push_doorbell()
    return tid


def _open_event_body(direction, entry, stop, target) -> str:
    """One line the phone can read without opening the app: the side and the
    three prices, in the same shape the open card uses."""
    side = "شراء 🟢" if direction == "long" else "بيع 🔴"
    parts = [f"{side} · دخل {num(entry)}", f"وقف {num(stop)}"]
    if target is not None:
        parts.append(f"هدف {num(target)}")
    return " · ".join(parts)


def _plan_event_body(snap: dict) -> str:
    """The plan push in one readable line: the side the desk reads and the
    price it read it at. The full card is on Telegram and the app; a phone
    notification that tried to repeat it would be a wall of text."""
    bias = snap.get("bias")
    sides: dict[str, str] = {"long": "شراء 🟢", "short": "بيع 🔴"}
    side = sides.get(str(bias or ""), "حيادي ⚪")
    live = snap.get("live")
    parts = [side]
    if live:
        parts.append(f"السعر {num(live)}")
    up, dn = snap.get("up"), snap.get("dn")
    if up is not None and dn is not None:
        parts.append(f"{up} صاعد · {dn} هابط")
    return " · ".join(parts)


def all_trades() -> list[sqlite3.Row]:
    with closing(_conn()) as c:
        return list(c.execute("SELECT * FROM trades ORDER BY id"))


def open_trades() -> list[sqlite3.Row]:
    with closing(_conn()) as c:
        return list(c.execute("SELECT * FROM trades WHERE status='open' ORDER BY id"))


def _settle(tid, result, exit_price, r) -> None:
    """Close a row. The event is recorded by the ANNOUNCERS, not here: a settle
    is also what a restored backup does, and replaying yesterday's closes as
    fresh notifications is the bug `desk_tick`'s "first look" rule exists for."""
    with closing(_conn()) as c:
        c.execute("UPDATE trades SET status='closed',result=?,exit_price=?,"
                  "r_multiple=?,closed_at=? WHERE id=?",
                  (result, exit_price, r, _utcnow(), tid))
        c.commit()


def _ladder_of(t) -> list[float]:
    """The trade's rung prices, in order. A trade written before ladders (or
    without one) answers with its single target, so every caller has a list."""
    try:
        raw = t["targets"]
    except (IndexError, KeyError):
        raw = None
    if raw:
        try:
            got = [float(x) for x in json.loads(raw)]
            if got:
                return got
        except (ValueError, TypeError):
            pass
    try:
        tgt = t["target"]
    except (IndexError, KeyError):
        tgt = None
    return [float(tgt)] if tgt is not None else []


def _init_risk(t) -> float:
    """The risk the trade was TAKEN at. Securing moves `stop`, so the planned
    risk can only come from `init_stop`; a pre-migration row falls back to its
    stop, which is right because it was never secured."""
    try:
        base = t["init_stop"]
    except (IndexError, KeyError):
        base = None
    return abs(float(t["entry"]) - float(base if base is not None else t["stop"]))


def _risk(t) -> float:
    return abs(t["entry"] - t["stop"])


TRADE_LOG_LIMIT = 25
# How far a hand-typed entry may sit from the live price before it is refused.
# Wide enough for a trade logged hours after the fact, narrow enough that one
# slipped digit on gold (a few dollars) still passes while a wrong decade does
# not. See open_trade().
MAX_ENTRY_DRIFT = 0.03


def trade_log(limit: int = TRADE_LOG_LIMIT) -> dict:
    """The book as DATA, for any surface that is not a Telegram card.

    Open trades first, then the most recent closed ones -- the two things the
    owner opens the panel to see. Every number here is derived from the same
    helpers the cards use (`_planned_r`, `_money`, `_line`), so a row on the
    page and the same row in the chat cannot quote different figures.

    `progress` is where the live price sits between the stop and the target,
    clamped to 0..1: 0 is the stop, 1 is the target. It is None when there is no
    target or no live price, because a progress bar with a guessed price is a
    lie the owner would trade on.
    """
    live = None
    try:
        live = float(quote().get("mid") or 0) or None
    except Exception:  # noqa: BLE001 - a missing price must not blank the book
        live = None
    rows = []
    for t in all_trades():
        if t["status"] != "closed" and t["status"] != "open":
            continue
        d = 1 if t["direction"] == "long" else -1
        risk = _risk(t)
        tgt = t["target"]
        prog = None
        r_now = None
        if t["status"] == "open" and live and tgt is not None and risk:
            span = abs(float(tgt) - float(t["entry"]))
            if span > 0:
                prog = max(0.0, min(1.0, ((live - t["entry"]) * d) / span))
                r_now = (live - t["entry"]) * d / risk
        rows.append({
            "id": t["id"], "direction": t["direction"],
            "entry": t["entry"], "stop": t["stop"], "target": tgt,
            "status": t["status"], "result": t["result"],
            "exit_price": t["exit_price"], "r": t["r_multiple"],
            "money": _money(t), "opened_at": t["opened_at"],
            "closed_at": t["closed_at"], "note": t["note"],
            "planned_r": _planned_r(t), "progress": prog, "r_now": r_now,
            "line": _line(t)})
    opened = [x for x in rows if x["status"] == "open"]
    closed = [x for x in rows if x["status"] == "closed"]
    closed.reverse()                       # newest first, the useful order
    keep = max(int(limit) - len(opened), 0)
    return {"open": opened, "closed": closed[:keep],
            "equity": equity_now(), "start_capital": START_CAPITAL,
            "live": live,
            "stats": stats("all")}


# The columns of `trade_log` a READER may see. Everything else is the owner's
# own bookkeeping: `money` and `equity` are his account balance, `note` is what
# he wrote for himself, and `line` is the Telegram card's private wording.
BOOK_PUBLIC_KEYS = ("id", "direction", "entry", "stop", "target", "status",
                    "result", "exit_price", "r", "opened_at", "closed_at",
                    "planned_r", "progress", "r_now")
# Same rule for the record: wins, losses, R and win rate are the desk's public
# scoreboard; the dollar figures are the balance behind it.
STATS_PUBLIC_KEYS = ("n", "wins", "losses", "win_rate", "total_r",
                     "expectancy_r", "profit_factor", "open")


def book_public(limit: int = TRADE_LOG_LIMIT) -> dict:
    """The trades the AUDIENCE follows, cut from `trade_log` -- not rebuilt.

    The audience was told every trade opened and how it ended, so the same rows
    belong on the app they read. They are cut from the one function that turns
    the journal into data, so a row on the page and the same row in the chat
    cannot quote different figures -- and a field added to the card appears here
    only when it is named in `BOOK_PUBLIC_KEYS`.

    What is NOT published is deliberate: `money` and `equity` are the owner's
    account balance. The Telegram close card shows them to the people he chose;
    a web page is copied, screenshotted and indexed, so the balance stays off it
    while the trade itself -- which he did promise them -- goes on.
    """
    log = trade_log(limit)
    st = log.get("stats") or {}
    out: dict = {"open": [], "closed": [], "live": log.get("live"),
                 "stats": {k: st.get(k) for k in STATS_PUBLIC_KEYS}}
    for side in ("open", "closed"):
        out[side] = [{k: row.get(k) for k in BOOK_PUBLIC_KEYS}
                     for row in log.get(side) or []]
    return out


def open_trade(data: dict) -> tuple[bool, str]:
    """Record a trade from a surface that is not the chat, or say why not.

    Refuses what the chat refuses, for the same reason: the desk measures every
    result in R, and R needs a stop. A direction that is neither long nor short,
    or a stop on the wrong side of the entry, would record a trade whose R is
    negative from birth -- so it is rejected here, loudly, rather than stored
    and graded later into a number the owner would read as a real loss.
    """
    try:
        direction = str(data.get("direction") or "").strip().lower()
        if direction not in ("long", "short"):
            return False, "الاتجاه لازم شراء أو بيع."
        raw_entry = data.get("entry")
        raw_stop = data.get("stop")
        if raw_entry in (None, "") or raw_stop in (None, ""):
            return False, "الأرقام مش مفهومة — دخّل سعر الدخول والوقف."
        entry = float(str(raw_entry))
        stop = float(str(raw_stop))
        target = data.get("target")
        target = float(str(target)) if target not in (None, "") else None
    except (TypeError, ValueError):
        return False, "الأرقام مش مفهومة — دخّل سعر الدخول والوقف."
    if entry <= 0 or stop <= 0:
        return False, "الأسعار لازم تكون أكبر من صفر."
    if target is not None and target <= 0:
        return False, "الهدف لازم يكون أكبر من صفر."
    if direction == "long" and stop >= entry:
        return False, "بالشراء لازم الوقف يكون تحت الدخول."
    if direction == "short" and stop <= entry:
        return False, "بالبيع لازم الوقف يكون فوق الدخول."
    if target is not None:
        if direction == "long" and target <= entry:
            return False, "بالشراء لازم الهدف يكون فوق الدخول."
        if direction == "short" and target >= entry:
            return False, "بالبيع لازم الهدف يكون تحت الدخول."
    # A fat-fingered price is the likeliest way a hand-typed trade goes wrong,
    # and it is silent: an entry 11% off the market still saves fine and then
    # grades to an absurd R the owner would read as a real result. The band is
    # wide enough for a trade he is logging hours late, narrow enough to catch
    # a slipped digit. A missing quote must NOT block the write -- the feed is
    # the thing most likely to be down when he wants to record a trade.
    try:
        live = float(quote().get("mid") or 0)
    except Exception:  # noqa: BLE001
        live = 0.0
    if live > 0:
        far = abs(entry - live) / live
        if far > MAX_ENTRY_DRIFT:
            return False, (f"سعر الدخول بعيد {far * 100:.0f}% عن السوق "
                           f"({num(live)}) — تأكد من الرقم.")
    tid = add_trade(direction, entry, stop, target,
                    data.get("size"), data.get("note"))
    d = "شراء 🟢" if direction == "long" else "بيع 🔴"
    msg = f"✅ انسجّلت الصفقة #{tid} — {d} دخل {num(entry)} · وقف {num(stop)}"
    if target is not None:
        msg += f" · هدف {num(target)}"
    # The audience follows the book, not the way a row got into it. A trade the
    # owner records from his panel is the SAME event as one the desk takes by
    # itself, and the desk's own entries are announced -- so this one is too,
    # or the app and the chat would tell two different stories about one book.
    announce_open(tid, direction, entry, stop, target)
    return True, msg


def announce_open(tid: int, direction, entry, stop, target=None,
                  skip: tuple[str, ...] = ()) -> int:
    """Tell everyone who follows the trades that `tid` just opened.

    A hand-recorded trade has no `plan()` behind it -- no R:R, no ladder, no
    stop rationale -- so the card states only what is actually known: the side
    and the three prices. Inventing the rest would be the one thing a trade card
    must never do.

    `skip` names chats the caller is answering itself, the same rule
    `close_trade` follows: the owner must not read the same event twice.
    """
    tg = _DESK_TG
    if tg is None:
        return 0
    d = "شراء 🟢" if direction == "long" else "بيع 🔴"
    lines = [f"🎯 <b>صفقة جديدة #{tid}</b>", f"{d} · دخول {num(entry)}",
             f"🛡 الوقف {num(stop)}"]
    if target is not None:
        lines.append(f"🎯 الهدف {num(target)}")
    lines.append("\n<i>سجّلها ورح يتابعها لحاله.</i>")
    card = "\n".join(lines)
    sent = 0
    try:
        allow = load_allow()
        for c in _public_chats(allow):
            if c in skip:
                continue
            if tg.send(c, card, menu_reply_kb(c)):
                sent += 1
    except Exception as exc:  # noqa: BLE001 - a failed send must not undo a trade
        print(f"open announce skipped: {type(exc).__name__}", flush=True)
    return sent


def amend_trade(data: dict) -> tuple[bool, str]:
    """Move the stop or the target on an OPEN trade, or say why not.

    The owner's override on a position he is already holding -- the way to cut
    risk, lock a profit, or take a nearer target. It is deliberately narrower
    than editing the row: the entry is NOT amendable (R is measured against it,
    so moving it would rewrite history), the direction is not, and neither is a
    closed trade.

    The rule is about the LIVE price, not the entry. A stop past the entry is a
    locked profit, not an error -- trailing one there is most of the reason to
    amend at all -- but a stop or target already on the wrong side of the
    MARKET means the position is out the moment the desk looks, and that is
    `close`'s job, not something a typo in a stop field should achieve.
    Everything is written to `stop`/`target` only -- the planned risk stays
    `init_stop`, so a secured trade keeps reporting against the risk it was
    actually taken at.
    """
    try:
        tid = int(str(data.get("id") or "").strip())
    except (TypeError, ValueError):
        return False, "ما في رقم صفقة مفهوم."
    rows = [t for t in all_trades() if t["id"] == tid]
    if not rows:
        return False, f"ما في صفقة رقم #{tid}."
    t = rows[0]
    if t["status"] != "open":
        return False, f"الصفقة #{tid} مسكّرة — ما بتنعدّل."

    long = t["direction"] == "long"
    new_stop = data.get("stop")
    new_target = data.get("target")
    if new_stop in (None, "") and new_target in (None, ""):
        return False, "ما في شي للتعديل — دخّل وقف أو هدف."
    try:
        new_stop = float(str(new_stop)) if new_stop not in (None, "") else None
        new_target = float(str(new_target)) if new_target not in (None, "") else None
    except (TypeError, ValueError):
        return False, "الأرقام مش مفهومة."

    if new_stop is not None and new_stop <= 0:
        return False, "الوقف لازم يكون أكبر من صفر."
    if new_target is not None and new_target <= 0:
        return False, "الهدف لازم يكون أكبر من صفر."

    # An OPEN trade is not a new one: a stop past the entry is not an error, it
    # is a locked profit, and trailing one there is the whole point of amending.
    # So the rule is about the LIVE price, not the entry -- a stop already on
    # the wrong side of the market means the position is out the moment the desk
    # looks, which is what `close` is for and must not be reached by a typo in
    # a stop field.
    try:
        live = float(quote().get("mid") or 0)
    except Exception:  # noqa: BLE001 - a dead feed must not block the write
        live = 0.0
    if live > 0:
        if new_stop is not None:
            past = (new_stop >= live) if long else (new_stop <= live)
            if past:
                return False, (f"الوقف ورا السعر الحالي ({num(live)}) — "
                               "الصفقة رح تنسكّر فوراً. استعمل «سكّر» بدلها.")
        if new_target is not None:
            hit = (new_target <= live) if long else (new_target >= live)
            if hit:
                return False, (f"الهدف ورا السعر الحالي ({num(live)}) — "
                               "بينضرب فوراً. تأكد من الرقم.")
        for label, val in (("الوقف", new_stop), ("الهدف", new_target)):
            if val is None:
                continue
            far = abs(val - live) / live
            if far > MAX_ENTRY_DRIFT:
                return False, (f"{label} بعيد {far * 100:.0f}% عن السوق "
                               f"({num(live)}) — تأكد من الرقم.")

    sets, vals = [], []
    if new_stop is not None:
        sets.append("stop=?")
        vals.append(new_stop)
    if new_target is not None:
        sets.append("target=?")
        vals.append(new_target)
    with closing(_conn()) as c:
        c.execute(f"UPDATE trades SET {', '.join(sets)} WHERE id=? "
                  f"AND status='open'", (*vals, tid))
        c.commit()
    row = next(x for x in all_trades() if x["id"] == tid)
    out = [f"✏️ انعدّلت الصفقة #{tid}"]
    if new_stop is not None:
        out.append(f"الوقف صار {num(new_stop)}")
    if new_target is not None:
        out.append(f"الهدف صار {num(new_target)}")
    pr = _planned_r(row)
    if pr is not None:
        out.append(f"المضاعف {pr:.2f}R")
    msg = " · ".join(out)
    # The audience was told this trade opened; a stop that moved is news about
    # a position they are following, so it is announced, not just recorded.
    announce_amend(row, msg)
    return True, msg


def _planned_r(t):
    if t["target"] is None:
        return None
    r = _risk(t)
    return abs(t["target"] - t["entry"]) / r if r else None


def _money(t):
    """The trade's money: the portions BANKED at the rungs plus the portion that
    ran to its exit. A trade with no ladder reduces to the old single-exit
    figure, so an old row and a new one are measured the same way.
    """
    if t["exit_price"] is None:
        return None
    banked = 0.0
    done = 0
    try:
        banked = float(t["realized_usd"] or 0)
        done = int(t["rung_hit"] or 0)
    except (IndexError, KeyError):
        banked, done = 0.0, 0
    size = _size_of(t)
    d = 1 if t["direction"] == "long" else -1
    n = len(_ladder_of(t)) or 1
    left = max(n - done, 0) / n          # the share that settled at exit_price
    pts = (t["exit_price"] - t["entry"]) * d
    return banked + pts * size * 100.0 * left


def _size_of(t) -> float:
    """The lot a trade carries. Every trade has one -- the desk's own are LOT,
    the owner's are parsed -- so a missing size falls back to the desk's."""
    s = t["size"]
    return float(s) if s else LOT


def equity_now() -> float:
    """The account as it stands: START_CAPITAL plus the result of every CLOSED
    trade. An open trade is not counted until it settles -- unrealised P&L on a
    paper book is a guess, and the owner asked for the money that actually
    moved."""
    total = START_CAPITAL
    for t in all_trades():
        if t["status"] != "closed" or t["exit_price"] is None:
            continue
        total += _money(t) or 0.0
    return total


def _equity_after(t) -> float:
    """Running capital after `t` closed, walking the closed trades in order."""
    run = START_CAPITAL
    for x in sorted((x for x in all_trades() if x["status"] == "closed"),
                    key=lambda x: x["closed_at"] or ""):
        run += _money(x) or 0.0
        if x["id"] == t["id"]:
            break
    return run


CLOSE_UTC_HOUR = 21               # the gold session closes at 21:00 UTC


def _session_day(now=None):
    """(start_utc, local_date) of the trading day a report should cover.

    The market closes at 21:00 UTC -- which is midnight on the owner's clock
    (UTC+3). So a report that fires AT the close is standing in the first
    minutes of a brand-new local day, and the day it must describe is the one
    that just ENDED. Anchoring on the local calendar day, and stepping back one
    day when we are within a couple of hours of the close, keeps the report
    about the finished session instead of an empty new one.
    """
    now = now or datetime.now(UTC)
    loc = now.astimezone(timezone(timedelta(hours=TZ_OFFSET_H)))
    close_local_h = (CLOSE_UTC_HOUR + TZ_OFFSET_H) % 24
    if (loc.hour - close_local_h) % 24 < 2:
        loc -= timedelta(days=1)
    start_local = loc.replace(hour=0, minute=0, second=0, microsecond=0)
    return start_local.astimezone(UTC), start_local.date()


def _closed_since(start) -> list:
    """Closed trades at/after `start` (an aware datetime), earliest first."""
    out = []
    for t in all_trades():
        if t["status"] != "closed" or not t["closed_at"]:
            continue
        d = _parse(t["closed_at"])
        if d is not None and d >= start:
            out.append(t)
    return sorted(out, key=lambda t: t["closed_at"] or "")


def today_key() -> str:
    """The trading session's local date as a string -- the key a once-a-day
    notice is remembered under (the daily cap, the daily read)."""
    _, local_date = _session_day()
    return local_date.isoformat()


def trades_opened_today() -> int:
    """How many trades were OPENED in the current trading session.

    The daily cap reads this: the owner asked for at most MAX_TRADES_DAY trades
    a day. The window is the same trading SESSION the daily report uses
    (_session_day), so "today" means the session the market is in, not the
    calendar day that flips at midnight local.
    """
    start, _ = _session_day()
    n = 0
    for t in all_trades():
        d = _parse(t["opened_at"])
        if d is not None and d >= start:
            n += 1
    return n


def _rest_until() -> datetime | None:
    """When the rest gap ends, or None if the desk may open now.

    After a trade closes, wait REST_MINUTES before the next entry: a signal that
    fires one second after a stop is usually the same move taken again. The
    clock is the most recent close time, so a long quiet spell never blocks.
    """
    if REST_MINUTES <= 0:
        return None
    last = None
    for t in all_trades():
        try:
            d = _parse(t["closed_at"])
        except (KeyError, IndexError):
            d = None
        if d is not None and (last is None or d > last):
            last = d
    if last is None:
        return None
    ready = last + timedelta(minutes=REST_MINUTES)
    return ready if datetime.now(UTC) < ready else None


def _secure_on() -> bool:
    return SECURE_ON


def _secure_stop(tid: int, entry: float) -> None:
    """Move the stop to breakeven: the rest of the position can no longer lose.

    Only ever MOVES the stop in the trade's favour -- never back. That used to
    be a comment rather than a rule, and the difference started to matter the
    moment the owner could amend a stop by hand: a stop he had already raised
    ABOVE the entry (profit locked) would have been dragged back down to
    breakeven by the next rung, silently giving his profit away.
    """
    rows = [t for t in all_trades() if t["id"] == tid and t["status"] == "open"]
    if not rows:
        return
    t = rows[0]
    cur = float(t["stop"])
    long = t["direction"] == "long"
    if (cur >= entry) if long else (cur <= entry):
        return                      # already at least as good as breakeven
    with closing(_conn()) as c:
        c.execute("UPDATE trades SET stop=? WHERE id=? AND status='open'",
                  (entry, tid))
        c.commit()


def _grade_trade(t, window) -> tuple[bool, str | None, float | None,
                                     float | None]:
    """Walk one trade over `window`. Returns (settled, result, exit, r).

    First touch wins and a bar that spans the stop and a target still takes the
    stop -- the ambiguity always resolves against the trade, never for it. What
    is new is the ladder: each rung banks its 1/n of the position and, after the
    first one, the stop moves to breakeven ("تأمين"). The last rung closes what
    is left, so the trade's R is the portion-weighted average of every exit.
    """
    long = t["direction"] == "long"
    risk = _init_risk(t)
    rungs = _ladder_of(t)
    if not rungs:
        return False, None, None, None
    n = len(rungs)
    portion = 1.0 / n
    entry = float(t["entry"])
    # Running totals, seeded from the book so a trade graded across several
    # ticks resumes where it left off. Kept locally because several rungs can
    # fall on ONE bar, and re-reading `t` between them would lose the rung that
    # was banked a moment ago.
    banked = int(t["rung_hit"] or 0)
    base_m = float(t["realized_usd"] or 0)
    base_r = float(t["realized_r"] or 0)
    for x in window:
        stop_now = float(t["stop"])
        if (x["low"] <= stop_now) if long else (x["high"] >= stop_now):
            if not banked:
                return True, "stop", stop_now, -1.0
            left = (n - banked) / n
            pts = (stop_now - entry) if long else (entry - stop_now)
            r_left = (pts / risk) if risk else 0.0
            with closing(_conn()) as c:
                c.execute("UPDATE trades SET realized_usd=? WHERE id=?",
                          (base_m + pts * _size_of(t) * 100.0 * left, t["id"]))
                c.commit()
            return True, "stop", stop_now, base_r + r_left * left
        while banked < n:
            rung = rungs[banked]
            if not ((x["high"] >= rung) if long else (x["low"] <= rung)):
                break
            last = banked == n - 1
            pts = (rung - entry) if long else (entry - rung)
            r_here = (pts / risk) if risk else 0.0
            base_m += pts * _size_of(t) * 100.0 * portion
            base_r += r_here * portion
            banked += 1
            with closing(_conn()) as c:
                c.execute(
                    "UPDATE trades SET rung_hit=?, realized_usd=?, realized_r=? "
                    "WHERE id=?", (banked, base_m, base_r, t["id"]))
                c.commit()
            if last:
                return True, "target", rung, base_r
            if SECURE_ON and banked == 1:
                _secure_stop(t["id"], entry)
                t = next(y for y in all_trades() if y["id"] == t["id"])
    return False, None, None, None


def grade() -> int:
    """Walk every open trade forward on 5m bars. First touch wins; a bar that
    spans both the stop and the target takes the stop. Returns how many settled.
    """
    try:
        b = bars("5m", 1000)
    except Exception:  # noqa: BLE001
        return 0
    settled = 0
    for t in open_trades():
        start = _parse(t["opened_at"])
        if start is None:
            continue
        window = [x for x in b if (_parse(x["openTime"]) or start) >= start]
        done, result, exit_price, r = _grade_trade(t, window)
        if done:
            _settle(t["id"], result, exit_price, r)
            settled += 1
    return settled


def _period_cutoff(period: str):
    now = datetime.now(UTC)
    p = (period or "all").lower()
    if p in ("day", "يومي"):
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if p in ("week", "أسبوعي"):
        return now - timedelta(days=7)
    if p in ("month", "شهري"):
        return now - timedelta(days=30)
    return None


def stats(period: str = "all") -> dict:
    cutoff = _period_cutoff(period)
    rows = [t for t in all_trades() if t["status"] == "closed"
            and t["r_multiple"] is not None
            and (cutoff is None or (_parse(t["closed_at"]) or datetime.min.replace(
                tzinfo=UTC)) >= cutoff)]
    if not rows:
        return {"n": 0, "open": len(open_trades())}
    rs = [t["r_multiple"] for t in rows]
    wins = [r for r in rs if r > 0]
    losses = [r for r in rs if r <= 0]
    monies = [_money(t) for t in rows if _money(t) is not None]
    gw = sum(wins)
    gl = abs(sum(losses))
    return {
        "n": len(rows), "wins": len(wins), "losses": len(losses),
        "win_rate": len(wins) / len(rows), "total_r": sum(rs),
        "expectancy_r": sum(rs) / len(rows),
        "profit_factor": (gw / gl) if gl else None,
        "money": sum(monies) if monies else None,
        "profit_money": sum(m for m in monies if m > 0),
        "loss_money": sum(m for m in monies if m <= 0),
        "unpriced": len(rows) - len(monies),
        "open": len(open_trades()),
    }


def _line(t) -> str:
    d = "شراء 🟢" if t["direction"] == "long" else "بيع 🔴"
    head = f"#{t['id']} {d} — دخل {num(t['entry'])} · وقف {num(t['stop'])}"
    if t["target"] is not None:
        head += f" · هدف {num(t['target'])}"
    if t["status"] == "open":
        tail = "  ⏳ مفتوحة"
    elif t["result"] == "target":
        tail = f"  ✅ الهدف — {t['r_multiple']:+.2f}R"
    elif t["result"] == "stop":
        tail = f"  ❌ الوقف — {t['r_multiple']:+.2f}R"
    elif t["result"] == "manual":
        r = f" — {t['r_multiple']:+.2f}R" if t["r_multiple"] is not None else ""
        tail = f"  🔒 أُغلقت يدوياً{r}"
    else:
        tail = f"  ⚪ {t['result'] or 'مغلقة'}"
    m = _money(t)
    if m is not None:
        tail += f" · {m:+,.2f}$"
    return head + tail


def _stats_block(st: dict) -> list[str]:
    cap = (f"💰 <b>رأس المال: {equity_now():,.2f}$</b> "
           f"(البداية {START_CAPITAL:,.0f}$ · "
           f"الفرق {equity_now() - START_CAPITAL:+,.2f}$)")
    if not st.get("n"):
        return ["ما في صفقات مغلقة بهالفترة.", cap]
    pf = st.get("profit_factor")
    pf_s = f"{pf:.2f}" if pf is not None else "—"
    out = [f"الصفقات: <b>{st['n']}</b> · "
           f"<b>{st['wins']}</b> ربح / <b>{st['losses']}</b> خسارة "
           f"({st['win_rate']:.0%})",
           f"النتيجة: <b>{st['total_r']:+.2f}R</b> مجموع · "
           f"توقّع <b>{st['expectancy_r']:+.2f}R</b> · معامل ربح {pf_s}"]
    if st.get("money") is not None:
        out.append(f"المال: <b>{st['money']:+,.2f}$</b> "
                   f"(ربح {st['profit_money']:+,.2f}$ · "
                   f"خسارة {st['loss_money']:+,.2f}$)")
        if st.get("unpriced"):
            out.append(f"<i>{st['unpriced']} صفقة بلا حجم مسجّل — ما انحسبت بالمال.</i>")
    out.append(cap)
    return out


def period_report(period: str) -> str:
    grade()
    titles = {"day": "📅 السجل اليومي", "week": "🗓️ السجل الأسبوعي",
              "month": "📆 السجل الشهري"}
    cutoff = _period_cutoff(period)
    rows = [t for t in all_trades() if t["status"] == "closed"
            and (cutoff is None or (_parse(t["closed_at"]) or
                                    datetime.min.replace(tzinfo=UTC)) >= cutoff)]
    rows.sort(key=lambda t: t["closed_at"] or "")
    st = stats(period)
    L = [f"<b>{titles.get(period, 'السجل')}</b>"]
    L += _stats_block(st)
    if rows:
        L.append("")
        L += ["  " + _line(t) for t in rows]
    L.append("\n<i>التقييم بالـR مو بالنقاط.</i>")
    return "\n".join(L)


def journal_menu_text() -> str:
    grade()
    def head(label, p):
        st = stats(p)
        if not st.get("n"):
            return f"{label}: —"
        return f"{label}: {st['n']} صفقة · {st['win_rate']:.0%} · {st['total_r']:+.2f}R"
    o = stats()
    return "\n".join([
        "📒 <b>سجل الصفقات</b>",
        f"📂 مفتوحة: <b>{o.get('open', 0)}</b>",
        head("📅 اليوم", "day"), head("🗓️ الأسبوع", "week"),
        head("📆 الشهر", "month"), "", "<i>اختر الفترة 👇</i>"])


def full_journal() -> str:
    grade()
    rows = all_trades()
    if not rows:
        return ("📋 <b>كل الصفقات</b>\nما في صفقات بعد.\n\n"
                "سجّل صفقة: <code>سجل شراء 4075 وقف 4069 هدف 4085</code>")
    L = ["📋 <b>كل الصفقات</b>"] + _stats_block(stats())
    L.append("")
    L += ["  " + _line(t) for t in rows]
    return "\n".join(L)


def daily_report() -> str:
    """The end-of-day record the owner asked for: today's trades, and the
    capital they left behind. Sent once when the market closes.

    Money is what the account FELT -- start capital plus every closed trade --
    so the last line is a balance, not a running total the owner has to add up.
    The window is the trading SESSION (see _session_day), not the calendar day:
    the close lands on midnight locally, so the calendar day at the moment of
    sending is the empty new one, never the session that just ended.
    """
    grade()
    start, local_date = _session_day()
    rows = _closed_since(start)
    eq = equity_now()
    L = [f"📊 <b>سجل اليوم</b> — {local_date.strftime('%Y-%m-%d')} "
         f"<i>({TZ_LABEL})</i>", ""]
    if not rows:
        L.append("ما في صفقة انسكّرت اليوم.")
    else:
        day_money = 0.0
        for t in rows:
            m = _money(t) or 0.0
            day_money += m
            L.append(f"  {_line(t)}  → <b>{m:+,.2f}$</b>")
        L.append("")
        L.append(f"نتيجة اليوم: <b>{day_money:+,.2f}$</b> "
                 f"({len(rows)} صفقة)")
    L.append("")
    L.append(f"💰 <b>رأس المال: {eq:,.2f}$</b> "
             f"(البداية {START_CAPITAL:,.0f}$)")
    L.append(f"<i>الفرق: {eq - START_CAPITAL:+,.2f}$ — "
             f"الجمع والطرح من رأس المال نفسه.</i>")
    op = open_trades()
    if op:
        L.append(f"\n📂 لسا مفتوحة: <b>{len(op)}</b> — بتنحسب لما تنسكّر.")
    return "\n".join(L)


def card_open() -> str:
    grade()
    rows = open_trades()
    if not rows:
        return ("📂 <b>الصفقات المفتوحة</b>\n"
                "ما في صفقة مفتوحة هلّق — ما بحمل شي حالياً.\n\n"
                f"💰 <b>رأس المال: {equity_now():,.2f}$</b> "
                f"(البداية {START_CAPITAL:,.0f}$)")
    L = [f"📂 <b>الصفقات المفتوحة</b> — العدد <b>{len(rows)}</b>", ""]
    L += ["  " + _line(t) for t in rows]
    L.append("")
    L.append(f"💰 <b>رأس المال: {equity_now():,.2f}$</b> "
             f"(البداية {START_CAPITAL:,.0f}$)")
    L.append("<i>لسكّر صفقة بيدك، اضغط زرها أو ابعت: "
             "<code>سكر 4</code></i>")
    return "\n".join(L)


def close_keyboard() -> dict | None:
    """One button per open trade, so closing is a tap, not a typed id."""
    rows = open_trades()
    if not rows:
        return None
    return {"inline_keyboard":
            [[{"text": f"🔒 سكّر #{t['id']}", "callback_data": f"close:{t['id']}"}]
             for t in rows]}


def card_who(tg: "Telegram") -> str:
    """Who receives everything: the live allow list, with each name resolved.

    The name is read live from Telegram (first_name/username), so a new chat
    shows up here the moment it is added -- this is the answer to 'who is on
    the bot?', not a stale list.
    """
    chats = sorted(load_allow())
    L = [f"👥 <b>مين موجود بالبوت</b> — العدد <b>{len(chats)}</b>", ""]
    for cid in chats:
        role = "👑 المالك" if cid == _backup_chat() else "👤 مشترك"
        try:
            u = (tg.call("getChat", {"chat_id": cid}) or {}).get("result") or {}
            nm = (str(u.get("first_name") or "") + " " +
                  str(u.get("last_name") or "")).strip() or "—"
            un = f"  @{u['username']}" if u.get("username") else ""
            L.append(f"  {role}  {esc(nm)}{un}")
            L.append(f"       <code>{cid}</code>")
        except Exception:  # noqa: BLE001 - a dead id must not hide the rest
            L.append(f"  {role}  <i>تعذّر الجلب</i>")
            L.append(f"       <code>{cid}</code>")
    L.append("")
    L.append("<i>كل هدول بيوصلهم نفس الشي: الصفقات والإغلاقات.</i>")
    L.append("<i>لإضافة: «ضيف مشترك 123456789» · للإزالة: "
             "«شيل مشترك 123456789».</i>")
    return "\n".join(L)


def card_settings() -> str:
    """The owner's control panel: one line per switch, on/off.

    The four entry gates the desk checks before it opens a trade, plus the news
    alert. Flipping one writes `data/settings.json` (and the pinned backup), so
    it survives a restart -- the Render env vars are only the STARTING value.
    The panel is the owner's alone; a guest never sees it.
    """
    st = panel_state()
    lines = ["⚙️ <b>إعدادات البوت</b> — تحكّم المالك", ""]
    amark = "🟢" if st["alerts"] else "🔴"
    lines.append(f"{amark} <b>{GATE_LABELS['alerts']}</b>: "
                 f"<b>{'مشغّلة' if st['alerts'] else 'مطفّية'}</b>")
    lines.append("<i>مطفّية = البوت ما بيبعت ولا رسالة من حالو — "
                 "لا تنبيهات، لا مستوى انكسر، لا خبر، لا خطة.</i>")
    lines.append("")
    cmark = "🟢" if st["confirm_only"] else "🔴"
    lines.append(f"{cmark} <b>{GATE_LABELS['confirm_only']}</b>: "
                 f"<b>{'مشغّل' if st['confirm_only'] else 'مطفّي'}</b>")
    lines.append("<i>مشغّل = ما بيوصلك تنبيه مستوى إلا لما شمعة "
                 f"{CONFIRM_TF} تسكّر ورا المستوى — مع الحكم على الحجم "
                 "والخطة كاملة. مطفّي = بتسمع كمان الاقتراب والكسر اللحظي.</i>")
    lines.append("")
    for k in GATE_KEYS:
        mark = "🟢" if st[k] else "🔴"
        lines.append(f"{mark} {GATE_LABELS[k]}: "
                     f"<b>{'مشغّل' if st[k] else 'مطفّي'}</b>")
    lines.append("")
    mark = "🟢" if st["news_alerts"] else "🔴"
    lines.append(f"{mark} {GATE_LABELS['news_alerts']}: "
                 f"<b>{'مشغّل' if st['news_alerts'] else 'مطفّي'}</b>")
    mark = "🟢" if st["news_prep"] else "🔴"
    lines.append(f"{mark} {GATE_LABELS['news_prep']}: "
                 f"<b>{'مشغّل' if st['news_prep'] else 'مطفّي'}</b>")
    mark = "🟢" if st["news_result"] else "🔴"
    lines.append(f"{mark} {GATE_LABELS['news_result']}: "
                 f"<b>{'مشغّل' if st['news_result'] else 'مطفّي'}</b>")
    lines.append("")
    bmark = "🟢" if st["bounce_entry"] else "🔴"
    lines.append(f"{bmark} {GATE_LABELS['bounce_entry']}: "
                 f"<b>{'مشغّل' if st['bounce_entry'] else 'مطفّي'}</b>")
    fmark = "🟢" if st["fast_basis"] else "🔴"
    ftf = "15د (سريع)" if st["fast_basis"] else "1س (هادي)"
    lines.append(f"{fmark} {GATE_LABELS['fast_basis']}: "
                 f"<b>{'مشغّل' if st['fast_basis'] else 'مطفّي'}</b> "
                 f"— أساس الدخول يُقرأ على <b>{ftf}</b>")
    lines.append("")
    cap = "بلا حد" if MAX_TRADES_DAY == 0 else f"{MAX_TRADES_DAY} باليوم"
    rest = "بلا راحة" if REST_MINUTES == 0 else f"{REST_MINUTES} دقيقة بعد كل صفقة"
    lines.append(f"📊 <b>حد الصفقات:</b> {cap}")
    lines.append(f"😌 <b>الراحة بعد الصفقة:</b> {rest}")
    lines.append("")
    lines.append("<i>اضغط أي زر لقلبه فوراً — ما بيلزم إعادة نشر.</i>")
    return "\n".join(lines)


def settings_keyboard() -> dict:
    st = panel_state()
    rows = [[(f"{'🟢' if st['alerts'] else '🔴'} {GATE_LABELS['alerts']}",
              "cfg:alerts")]]
    clabel = f"{'🟢' if st['confirm_only'] else '🔴'} {GATE_LABELS['confirm_only']}"
    rows.append([(clabel, "cfg:confirm_only")])
    rows += [[(f"{'🟢' if st[k] else '🔴'} {GATE_LABELS[k]}", f"cfg:{k}")]
             for k in GATE_KEYS]
    rows.append([("🔵 افتح كل الفلاتر", "cfg:open_all"),
                 ("🔒 اقفل كل الفلاتر", "cfg:close_all")])
    nlabel = f"{'🟢' if st['news_alerts'] else '🔴'} {GATE_LABELS['news_alerts']}"
    rows.append([(nlabel, "cfg:news_alerts")])
    plabel = f"{'🟢' if st['news_prep'] else '🔴'} {GATE_LABELS['news_prep']}"
    rows.append([(plabel, "cfg:news_prep")])
    rlabel = f"{'🟢' if st['news_result'] else '🔴'} {GATE_LABELS['news_result']}"
    rows.append([(rlabel, "cfg:news_result")])
    blabel = f"{'🟢' if st['bounce_entry'] else '🔴'} {GATE_LABELS['bounce_entry']}"
    rows.append([(blabel, "cfg:bounce_entry")])
    flabel = f"{'🟢' if st['fast_basis'] else '🔴'} {GATE_LABELS['fast_basis']}"
    rows.append([(flabel, "cfg:fast_basis")])
    rows.append([("🏠 القائمة", "menu")])
    return kb(rows)


def card_monitor() -> str:
    """A follow-up for every open trade: progress, floating, break-even hint."""
    grade()
    rows = open_trades()
    if not rows:
        return card_open()
    try:
        live = float(quote().get("mid") or 0)
    except Exception:  # noqa: BLE001
        live = 0.0
    out = ["🔭 <b>متابعة الصفقات المفتوحة</b>", ""]
    for t in rows:
        d = 1 if t["direction"] == "long" else -1
        risk = _risk(t)
        span = ((t["target"] - t["entry"]) * d) if t["target"] is not None else 0
        pct = max(0.0, min(1.0, (live - t["entry"]) * d / span)) if span else 0.0
        filled = int(round(pct * 10))
        bar = "▰" * filled + "▱" * (10 - filled)
        float_pts = (live - t["entry"]) * d
        out.append(f"#{t['id']} {'شراء 🟢' if d > 0 else 'بيع 🔴'}")
        out.append(f"  السعر {num(live)} · العائم {float_pts:+,.1f} نقطة")
        out.append(f"  التقدم {bar} {pct*100:.0f}%")
        if risk:
            trig = t["entry"] + d * risk * 0.5
            nstop = t["entry"] + d * (risk * 0.5 - 0.5)
            if (live - trig) * d >= 0:
                out.append(f"  🛡 مؤمّن — انقل الوقف إلى {num(nstop)}")
            else:
                out.append(f"  🛡 عند {num(trig)} انقل الوقف إلى {num(nstop)}")
        out.append("")
    return "\n".join(out)


def parse_trade(text: str) -> dict | str:
    """Read 'سجل شراء 4075 وقف 4069 هدف 4085 حجم 0.01' into fields.

    Returns the parsed dict, or a string explaining what is missing. Pure: it
    touches no storage, so a diagnostic (--selftest) can exercise the parser
    without writing a trade into the owner's journal.
    """
    toks = text.split()
    if not toks:
        return "اكتب الصفقة هيك: <code>سجل شراء 4075 وقف 4069 هدف 4085</code>"
    direction = None
    for w in toks:
        if w in ("شراء", "buy", "long"):
            direction = "long"
            break
        if w in ("بيع", "sell", "short"):
            direction = "short"
            break
    nums: dict[str, float] = {}
    key = None
    for w in toks:
        if w in ("وقف", "هدف", "حجم", "دخل", "entry", "stop", "target", "size"):
            key = {"وقف": "stop", "هدف": "target", "حجم": "size",
                   "دخل": "entry"}.get(w, w)
            continue
        try:
            v = float(w)
        except ValueError:
            continue
        if key and key not in nums:
            nums[key] = v
        elif "entry" not in nums:
            nums["entry"] = v
        key = None
    if direction is None:
        return "ما فهمت الاتجاه — اكتب «شراء» أو «بيع»."
    if "stop" not in nums:
        return "الوقف مطلوب — بلا وقف ما في قياس بالـR."
    if "entry" not in nums:
        return "لازم تحدد سعر الدخول."
    return {"direction": direction, "entry": nums["entry"], "stop": nums["stop"],
            "target": nums.get("target"), "size": nums.get("size")}


def record_trade(text: str, skip: tuple[str, ...] = ()) -> str:
    """Parse a trade line and store it in the journal.

    `skip` names chats the caller answers itself, so the audience card does not
    land on the owner's screen twice -- the same rule `close_trade` follows.
    """
    got = parse_trade(text)
    if isinstance(got, str):
        return got
    tid = add_trade(got["direction"], got["entry"], got["stop"],
                    got["target"], got["size"])
    t = [x for x in all_trades() if x["id"] == tid][0]
    d = "شراء 🟢" if got["direction"] == "long" else "بيع 🔴"
    out = [f"✅ انسجّلت الصفقة #{tid}", f"{d} · دخل {num(got['entry'])} · "
           f"وقف {num(got['stop'])}"]
    if got.get("target"):
        out.append(f"هدف {num(got['target'])}")
    pr = _planned_r(t)
    if pr is not None and pr < 1.0:
        out.append(f"⚠️ المضاعف {pr:.2f}R أقل من 1 — خاطرة أكبر من المكسب.")
    out.append("\n<i>رح أتابعها وأسجّل نتيجتها لما تنحسم.</i>")
    # The audience follows the book, so a hand-recorded entry is announced just
    # like a desk entry -- otherwise the app shows a trade nobody was told about.
    announce_open(tid, got["direction"], got["entry"], got["stop"],
                  got.get("target"), skip)
    return "\n".join(out)


def help_text() -> str:
    return ("❓ <b>مساعدة</b>\n"
            "أنا مكتب تحليل للذهب (XAUUSD). أقرأ السوق، وأبعتلك <b>صفقة "
            "مناسبة لحسابك</b> (لوت 0.01، $200): ربح $15-20 وخسارة $8-10، "
            "مع الوقف والهدف. <b>بسجّلها وبسجّل نتيجتها لحالي</b> — "
            "ما في داعي تسجّل شي.\n\n"
            "<b>قواعد الصفقات:</b>\n"
            "• صفقة أولى لمّا يتأكد الاتجاه (4/6 فريمات).\n"
            "• <b>صفقة وحدة بأي وقت</b> — ما بفتح تانية إلا لما "
            "تنسكّر الأولى (وقف أو هدف).\n"
            "• إذا كانت الإشارة قوية وبدك تزيد، سكّر الأولى بيدك أولاً.\n\n"
            "<b>بتقدر تسكّر صفقة بيدك</b> (لما تشوف السوق انقلب):\n"
            "«📂 الصفقات المفتوحة» ← اضغط <b>🔒 سكّر #</b>، أو ابعت "
            "<code>سكر 4</code>.\n\n"
            "<b>وكمان بتقدر تسجّل صفقتك بنفسك</b> (اختياري):\n"
            "<code>سجل شراء 4075 وقف 4069 هدف 4085 حجم 0.01</code>\n\n"
            "<b>رأس المال:</b> ببلّش من <b>$200</b>، وكل صفقة "
            "بينجمع/بينطرح ربحها أو خسارتها <b>من نفس رأس المال</b>. "
            "بتشوفه بكل تقرير، وبينبعتلك <b>سجل اليوم</b> مرة وحدة "
            "لمّا يسكّر السوق (اضغط «📊 سجل اليوم» بأي وقت).\n\n"
            "تابع: «📂 الصفقات المفتوحة» و«📒 السجل» (يومي/أسبوعي/شهري).\n"
            "«👥 المشتركين» بيوريك مين بيوصلو كل شي.\n\n"
            "<i>قراءة تحليلية، مو وعد ربح.</i>")


def card_action() -> str:
    """The one thing to do right now -- the card the owner asked for.

    It reads the same engine as everything else and answers in one line: open a
    trade (with its exact numbers), wait for the gate, stand aside, or manage
    the trade that is already open. It never invents a plan -- if plan() is
    None it says so and gives the single condition that would change the answer.

    It formats from the shared _verdict() dict, the same one the analysis card's
    top line uses, so the two cards cannot contradict each other.
    """
    m = read_market()
    live = m["live"]
    v = _verdict(m)
    head = "🧭 <b>شو تعمل هلّق</b> — " + SYMBOL + "\n"

    if v["state"] == "closed":
        return (head + "⛔ السوق مسكّر — ما في شي تعمله.\n"
                "<i>استنى يفتح السوق.</i>")

    if v["state"] == "hold":
        t = v["trade"]
        d = 1 if t["direction"] == "long" else -1
        r_now = ((live - float(t["entry"])) * d /
                 abs(float(t["entry"]) - float(t["stop"]))
                 if abs(float(t["entry"]) - float(t["stop"])) else 0)
        dir_txt = "شراء 🟢" if d == 1 else "بيع 🔴"
        frag = _fragility_note(m)
        ftail = f"\n\n{frag}" if frag else ""
        return (head + f"📂 عندك صفقة مفتوحة #{t['id']} ({dir_txt}).\n"
                f"دخل {num(t['entry'])} · وقف {num(t['stop'])} · "
                f"هدف {num(t['target'])}\n"
                f"حالياً <b>{r_now:+.2f}R</b> · السعر {num(live)}\n\n"
                "<b>شو تعمل:</b> خلّيها — الوقف والهدف بيشتغلوا لحالهم.\n"
                "<i>لا تزيد على نفس الاتجاه إلا لما تسكّرها.</i>" + ftail)

    if v["state"] == "enter":
        p = v["plan"]
        side = "short" if p["direction"] == "short" else "long"
        note = _late_note("sell" if side == "short" else "buy",
                          m["rsis"].get("15m"))
        tail = f"\n⚠️ {note}" if note else ""
        res, sup = _levels(live)
        extra: list[str] = []
        for line in (_fragility_note(m), _divergence_note(side),
                     _entry_choice(side, live, res, sup)):
            if line:
                extra.append(line)
        etail = ("\n" + "\n".join(extra)) if extra else ""
        return (head + "🟢 <b>ادخل صفقة الآن</b> — الشروط مكتملة:\n" +
                "\n".join(_plan_lines(p)) + tail + etail + "\n\n"
                "<i>سجّلها بالبوت أو بمنصتك — الوقف إلزامي.</i>")

    # wait: say why, and the single condition that flips it.
    if v.get("wall"):
        want = "بيع" if v.get("direction") == "short" else "شراء"
        why = (f"السعر بيمشي عكس موجة كبيرة — لسا ما لمس الجدار "
               f"<b>{num(v['wall'])}</b>.")
        todo = (f"⏸️ <b>استنى</b> يلمس <b>{num(v['wall'])}</b> ويغلق 1س {want}، "
                "وبعدها ادخل.")
    elif v.get("reason") == "no_setup":
        why = v.get("detail") or "الاتجاه واضح، بس ما في أساس للدخول."
        todo = (f"⏸️ <b>استنى</b> يرتد لمستوى ويرفضه، أو يكسره بإغلاق "
                f"{_basis_ar()}.")
    elif v["up"] >= CONFIRM_FRAMES:
        why = "الاتجاه صاعد، بس لسا ما في دخول مؤكد."
        todo = "⏸️ <b>استنى</b> إغلاق 1س يثبّت الاتجاه."
    elif v["dn"] >= CONFIRM_FRAMES:
        why = "الاتجاه هابط، بس لسا ما في دخول مؤكد."
        todo = "⏸️ <b>استنى</b> إغلاق 1س يثبّت الاتجاه."
    else:
        why = f"الفريمات ما اتفقت ({v['up']}ص · {v['dn']}هـ) — السوق محتار."
        todo = "⏸️ <b>استنى</b> يتفق 4 من 6 فريمات على اتجاه."
    _frag = _fragility_note(m)
    return (head + "⏸️ <b>لا تدخل الآن.</b>\n"
            f"<i>{why}</i>\n\n"
            f"<b>شو تعمل:</b> {todo}\n"
            "<i>الواقف بأمان أحسن من الداخل غلط.</i>"
            + (f"\n\n{_frag}" if _frag else ""))


def _fib_retr(hi: float, lo: float, up: bool) -> list[tuple[str, float]]:
    """Fibonacci retracement levels of a swing.

    An UP leg (lo->hi) retraces DOWN from the high: 38.2% sits just under hi.
    A DOWN leg (hi->lo) retraces UP from the low: 38.2% sits just above lo.
    Getting the sides right matters -- the owner reads 38.2% as the shallow one.
    """
    span = hi - lo
    out = []
    for f, label in ((0.382, "38.2%"), (0.5, "50%"), (0.618, "61.8%")):
        out.append((label, hi - span * f if up else lo + span * f))
    return out


def _zigzag(h: list, l: list, thr: float) -> list[tuple[int, float, bool]]:
    """Alternating swing pivots (idx, price, is_high), moves smaller than `thr`
    ignored.

    A pivot from a fixed window (the k-th bar being the local max) turns every
    quiet stretch into a "swing", so a 6-point chop named a leg while a real
    135-point drop was ignored. A threshold makes a pivot mean a MOVE. The FIRST
    leg counts too: the extreme the opening move leaves behind is a pivot, or a
    window that opens inside a big drop loses the drop and keeps only the tail.
    """
    if len(h) < 2:
        return []
    out: list[tuple[int, float, bool]] = []
    up: bool | None = None
    ei, ext = 0, l[0]
    hi_i, hi = 0, h[0]
    lo_i, lo = 0, l[0]
    for i in range(1, len(h)):
        if up is None:
            if h[i] > hi:
                hi_i, hi = i, h[i]
            if l[i] < lo:
                lo_i, lo = i, l[i]
            if hi - lo >= thr:
                # The opening leg runs from whichever extreme came FIRST.
                if hi_i < lo_i:                 # high first -> a down leg
                    out.append((hi_i, hi, True))
                    up, ei, ext = False, lo_i, lo
                else:                           # low first -> an up leg
                    out.append((lo_i, lo, False))
                    up, ei, ext = True, hi_i, hi
        elif up:
            if h[i] > ext:
                ei, ext = i, h[i]
            elif ext - l[i] >= thr:
                out.append((ei, ext, True))
                up, ei, ext = False, i, l[i]
        else:
            if l[i] < ext:
                ei, ext = i, l[i]
            elif h[i] - ext >= thr:
                out.append((ei, ext, False))
                up, ei, ext = True, i, h[i]
    out.append((ei, ext, bool(up)))
    return out


def _big_leg(live: float) -> tuple[float, float, bool, float] | None:
    """The most recent multi-day swing: high, low, is it a DOWN leg, and where
    the price sits in it (0 = at the low, 1 = at the high).

    The day's range is not the leg. After a 135-point drop the next day's range
    is 40 points, so a retracement measured on the day says nothing -- the card
    read 'range' while the price sat at 38.2% of a real drop. Measuring the leg
    the owner can see on his chart is the difference between a read and a report.

    It takes the last two ALTERNATING swing pivots (a thresholded zigzag on 4h),
    not the window's global extremes: over ten days the extremes can be an old
    crash low and a later high, which names a leg the price has already left.
    The last swing is the one still in play.
    """
    try:
        b = bars("4h", 90)          # ~15 days
        if len(b) < 20:
            return None
        h = [x["high"] for x in b]
        l = [x["low"] for x in b]
    except Exception:  # noqa: BLE001 - a missing frame must not kill the card
        return None
    thr = 0.005 * (live or h[-1])   # 0.5%: noise stays out, real legs stay in
    piv = _zigzag(h, l, thr)
    if len(piv) < 2:
        return None
    # The DOMINANT swing, not merely the last leg. In a big drop with a small
    # bounce the LAST leg is the bounce, and naming THAT the "big picture" flips
    # the whole read: the card then says "buy the dip" while the drop the owner
    # sees on his chart is still the trade. Among the recent swings that still
    # hold the price, take the most RECENT one comparable in size to the largest
    # -- so a small bounce does not outvote the drop it retraces, and a drop
    # that is itself the tail of a bigger move back is that bigger move.
    legs: list[tuple[float, float, float, bool]] = []
    for (_, pa, _ah), (_, pb, _bh) in pairwise(piv):
        hi, lo = (pa, pb) if pa > pb else (pb, pa)
        if hi > lo and lo - thr <= live <= hi + thr:
            legs.append((hi - lo, hi, lo, pa > pb))
    if legs:
        biggest = max(x[0] for x in legs)
        for span, hi, lo, bdown in reversed(legs):
            if span >= 0.6 * biggest:
                return hi, lo, bdown, (live - lo) / (hi - lo)
    # Price has left every recent leg; fall back to the last swing.
    (_pi, pp, _p_high), (_ci, cp, _c_high) = piv[-2], piv[-1]
    hi, lo = (pp, cp) if pp > cp else (cp, pp)
    if hi <= lo:
        return None
    return hi, lo, pp > cp, (live - lo) / (hi - lo)


def _wall_trigger(live: float,
                  big: tuple | None = None) -> tuple[str, float, float] | None:
    """The wall trade, or None -- ONE trigger, so plan() and the card cannot
    disagree about whether the retracement has been rejected yet.

    Returns (direction, wall, next_level). The rule is the one the card prints:
    the price must have TOUCHED the fib wall and the last closed 1h bar must
    have closed back on the leg's side of it. That is the "بيع عند الجدار"
    moment; before it, the stance is to wait -- and a desk that opened at market
    would be exactly the disagreement the owner keeps catching.
    """
    big = big if big is not None else _big_leg(live)
    if big is None:
        return None
    bhi, blo, bdown, pos = big
    span = bhi - blo
    try:
        b1 = closed(bars("1h", 300), "1h")
    except Exception:  # noqa: BLE001 - a broken feed must not kill the read
        return None
    if not b1:
        return None
    last = b1[-1]
    if bdown and 0.25 <= pos <= 0.62:
        wall = blo + span * 0.382
        if last["high"] >= wall - ENTRY_NEAR_PTS and last["close"] < wall:
            return "short", wall, blo + span * 0.5
    elif not bdown and 0.38 <= pos <= 0.75:
        wall = bhi - span * 0.382
        if last["low"] <= wall + ENTRY_NEAR_PTS and last["close"] > wall:
            return "long", wall, bhi - span * 0.5
    return None


def _late_entry(side: str | None, r15) -> bool:
    """Is this entry joining a move that has mostly happened?

    The frames say buy/sell, but the 15m RSI is already stretched the OTHER way
    (selling a washed-out tape, buying an overbought one). ONE source for the
    caveat, so the action card and the opinion card cannot disagree about
    whether the entry is late -- the same reason plan() is one engine.
    """
    if not isinstance(r15, (int, float)):
        return False
    if side == "sell":
        return r15 <= CHASE_RSI
    if side == "buy":
        return r15 >= 100.0 - CHASE_RSI
    return False


def _late_note(side: str | None, r15) -> str:
    """The one-line honest caveat for a late entry, or '' when it is not late.
    Every card that shows a trade reads this, so none of them can show a late
    entry without saying so."""
    if not _late_entry(side, r15) or not isinstance(r15, (int, float)):
        return ""
    return (f"<b>دخول متأخر</b> — 15د RSI {r15:.0f}: الحركة مشيت أكترها. "
            "الصفقة صحيحة بس متأخرة — خفّف الحجم أو اقعد برا.")


def _near_level(side: str, live: float, res: list[float], sup: list[float],
                atr1h: float | None) -> float | None:
    """The same-direction level the price is resting ON, or None.

    A sell needs room DOWN to the support; a buy needs room UP to the
    resistance. When that level is closer than a third of the 1h ATR the entry
    is at the EDGE of the range -- the spot the owner calls "لحاق" (chasing):
    the support under a short is the first place the fall stops, not open space.
    """
    room = max(2.0, 0.35 * (atr1h or 0.0))
    lv = sup[0] if (side == "sell" and sup) else (
        res[0] if (side == "buy" and res) else None)
    if lv is not None and abs(live - lv) <= room:
        return lv
    return None


def _edge_note(side: str, res: list[float], sup: list[float]) -> str:
    """The position warning for a stance taken at the edge of the range.

    It names the two better plays -- the bounce or the break -- so the read is
    honest about the spot without contradicting the desk's own market entry
    (the desk still takes the trade; this says the SPOT is a chase). The break
    is named with the SAME trigger _break_levels() gives every other card.
    """
    dn_trig, up_trig = _break_levels(res, sup)
    if side == "sell":
        bits = []
        if res:
            bits.append(f"بِع الارتداد لفوق عند <b>{num(res[0])}</b>")
        if dn_trig is not None:
            bits.append(f"بِع الكسر تحت <b>{num(dn_trig)}</b>")
        tail = (" الأفضل: " + " أو ".join(bits)) if bits else ""
        return f"📍 السعر ملزوق على الدعم — البيع من هون <b>لحاق متأخر</b>.{tail}."
    bits = []
    if sup:
        bits.append(f"اشتري الارتداد لتحت عند <b>{num(sup[0])}</b>")
    if up_trig is not None:
        bits.append(f"اشتري الاختراق فوق <b>{num(up_trig)}</b>")
    tail = (" الأفضل: " + " أو ".join(bits)) if bits else ""
    return f"📍 السعر ملزوق على المقاومة — الشراء من هون <b>لحاق متأخر</b>.{tail}."


def _opinion(live: float, side: str | None, agree: int,
             sell: list, buy: list, r15: float | None,
             mixed: bool, big: tuple | None = None,
             trig: tuple | None = None,
             plan: dict | None = None,
             thin: bool = False,
             res: list | None = None, sup: list | None = None,
             atr1h: float | None = None) -> list[str]:
    """The honest stance, up front: what I would DO, how sure, what flips me.

    This is the difference between a report and a view. It can say "wait" or
    "stay out"; it names a confidence; and it states the level that would prove
    it wrong. It never invents a probability -- the old "~74% / ~26%" was just
    50 + 6 * (frames agreeing), the frame count re-spelled as a percentage.

    `side` is the trend the frames agree on ("sell" for down, "buy" for up, None
    for a range); `agree` is how many frames agree; `mixed` is whether the 1h
    structure read as choppy. A tired move (15m RSI saturated) or a mixed
    structure drops the confidence a notch -- an honest read gets quieter when
    the tape does not support it.

    `big` is the multi-day swing (hi, lo, is_down, where price sits in it). When
    the frames disagree but the price sits at the edge of a real multi-day leg,
    "range, stay out" is wrong: the price is at a DECISION point, and the card
    must say which level decides it. That is the read the owner gets in words.
    """
    conf = "متوسطة"
    if agree >= 5:
        conf = "عالية"
    # `late` = the frames say sell/buy but the 15m RSI is already stretched the
    # other way, so this entry is joining a move that has mostly happened. The
    # desk still takes it (the trend is real, and blocking it threw away real
    # winners) -- but it drops the confidence AND says the entry is late, which
    # is the owner's own read of the tape.
    late = _late_entry(side, r15)
    # `thin` = price is resting on the averages, so the tilt is a hair-trigger.
    # It softens the WORD only; the decision is untouched. A "high confidence"
    # sell whose stop is the same 8 points that would flip the trend is not high
    # confidence -- it is a coin toss wearing a label.
    if late or mixed or thin:
        conf = {"عالية": "متوسطة", "متوسطة": "منخفضة"}.get(conf, conf)

    # `edge` = the price is resting on the same-direction level, so this entry
    # is a chase AT the edge of the range. It drops the confidence one notch
    # (a sell whose first support is 3 points away has no room to run) and names
    # the better spots. It never blocks the desk -- the desk still takes the
    # trend trade; this only stops the card from calling the spot "high".
    res = res or []
    sup = sup or []
    edge = _near_level(side, live, res, sup, atr1h) if side else None
    if edge is not None:
        conf = {"عالية": "متوسطة", "متوسطة": "منخفضة"}.get(conf, conf)

    if side is None:
        # The wall trade fires the moment the rejection closes -- say so, and
        # with the SAME numbers plan() would size, because the desk is opening
        # it now. Anything else here is the card and the desk disagreeing.
        if trig is not None:
            d, wall, _nxt = trig
            s = _sized(live, d, wall)
            flip = ("فوق" if d == "short" else "تحت")
            if d == "short":
                head = (f"\n🔴 <b>موقفي: أبيع الآن</b> — الجدار "
                        f"<b>{num(wall)}</b> انرفض (إغلاق 1س تحته).")
            else:
                head = (f"\n🟢 <b>موقفي: أشتري الآن</b> — الجدار "
                        f"<b>{num(wall)}</b> ثبت (إغلاق 1س فوقه).")
            return [head,
                    f"  دخول <b>{num(s['entry'])}</b> · وقف "
                    f"<b>{num(s['stop'])}</b> · هدف <b>{num(s['target'])}</b> "
                    f"(−${s['risk_usd']:.0f}/+${s['gain_usd']:.0f}).",
                    f"  الثقة <b>{conf}</b> · 🔄 بيلغي نظريتي: إغلاق 1س "
                    f"{flip} {num(wall)}."]
        # A range on the frames can still be a DECISION on the chart: if the
        # price is retracing a real multi-day leg, name the fib wall and the
        # break, instead of a flat "stay out" that hides the setup.
        if big is not None:
            bhi, blo, bdown, pos = big
            if bdown and 0.25 <= pos <= 0.62:
                span = bhi - blo
                wall = blo + span * 0.382
                nxt = blo + span * 0.5
                return [f"\n⚖️ <b>موقفي: بستنى — مو عرضي</b> — ارتداد داخل "
                        f"هبوط (السعر عند <b>{pos * 100:.0f}%</b> من هبوط "
                        f"{span:.0f} نقطة).",
                        f"  الجدار <b>{num(wall)}</b> (فيبو 38.2%) هو يلي "
                        f"بيحسم: يرتد منه → <i>بيع</i> · إغلاق 1س فوقه → "
                        f"<i>انقلاب</i> لـ {num(nxt)}.",
                        f"  الثقة <b>{conf}</b> · 🔄 بيلغي نظريتي: إغلاق 1س فوق "
                        f"{num(wall)} يلغي الهبوط."]
            if not bdown and 0.38 <= pos <= 0.75:
                span = bhi - blo
                wall = bhi - span * 0.382
                nxt = bhi - span * 0.5
                return [f"\n⚖️ <b>موقفي: بستنى — مو عرضي</b> — تصحيح داخل "
                        f"صعود (السعر عند <b>{pos * 100:.0f}%</b> من صعود "
                        f"{span:.0f} نقطة).",
                        f"  الجدار <b>{num(wall)}</b> (فيبو 38.2%) هو يلي "
                        f"بيحسم: يثبت فوقه → <i>شراء</i> · إغلاق 1س تحته → "
                        f"<i>انقلاب</i> لـ {num(nxt)}.",
                        f"  الثقة <b>{conf}</b> · 🔄 بيلغي نظريتي: إغلاق 1س تحت "
                        f"{num(wall)} يلغي الصعود."]
        return ["\n🚫 <b>موقفي: ما بتداول هلّق</b> — السوق عرضي بلا اتجاه "
                "واضح.",
                f"  الثقة <b>{conf}</b> · اقعد برا واستنى اتجاه — التداول "
                "بالعرضي هوّ يلي ياكل الحساب."]

    if plan is not None:
        # A confirmed trend IS the trade: plan() opens it at market right now,
        # so the card must show plan()'s OWN numbers and say "now" -- never
        # "wait for the candle", which was the card and the desk disagreeing.
        d = "🔴 <b>أبيع الآن</b>" if side == "sell" else "🟢 <b>أشتري الآن</b>"
        way = "هابط" if side == "sell" else "صاعد"
        flip = "فوق" if side == "sell" else "تحت"
        caveat = " · خفّف الحجم أو اقعد برا" if conf == "منخفضة" else ""
        out = [f"\n🎯 <b>موقفي:</b> {d} — الاتجاه {way} ({agree}/6 فريمات).",
               f"  دخول <b>{num(plan['entry'])}</b> · وقف "
               f"<b>{num(plan['stop'])}</b> · هدف <b>{num(plan['target'])}</b> "
               f"(−${plan['risk_usd']:.0f}/+${plan['gain_usd']:.0f}).",
               f"  الثقة <b>{conf}</b>{caveat}"]
        if late:
            out.append("  ⚠️ " + _late_note(side, r15))
        if thin:
            out.append(f"  ⚠️ السعر ملاصق للمتوسطات — الاتجاه هامشي: حركة "
                       f"صغيرة بتقلبه. القرار ماشي، بس حجمك صغير.")
        if edge is not None:
            out.append("  " + _edge_note(side, res, sup))
        out.append(f"  🔄 بيلغي نظريتي: إغلاق 1س {flip} {num(plan['stop'])}.")
        return out

    # No confirmed trend (or the market is closed / a trade is held): name the
    # zone we would act on, if there is one.
    if side == "sell":
        zone = sell[0][0] if sell else None
        near = zone is not None and abs(live - zone) <= ENTRY_NEAR_PTS
        if near:
            head = f"⏸️ <b>بستنى</b> — السعر عالمنطقة {num(zone)}، بدي إغلاق تأكيد"
            how = "بيع كسر مع الاتجاه"
        elif zone:
            head = f"⏸️ <b>بستنى أبيع</b> — يرتد لفوق لـ {num(zone)}"
            how = "بيع القوة (مع الاتجاه) — مو بيع كسر"
        else:
            head, how = "⏸️ <b>بستنى</b> — ما في منطقة بيع واضحة", ""
        inv = (f"إغلاق 1س فوق {num(zone)} يلغي الهبوط" if zone
               else "إغلاق فوق قمة اليوم يلغي الهبوط")
    else:
        zone = buy[0][0] if buy else None
        near = zone is not None and abs(live - zone) <= ENTRY_NEAR_PTS
        if near:
            head = f"⏸️ <b>بستنى</b> — السعر عالمنطقة {num(zone)}، بدي إغلاق تأكيد"
            how = "شراء مع الاتجاه"
        elif zone:
            head = f"⏸️ <b>بستنى أشتري</b> — ينزل لـ {num(zone)}"
            how = "شراء الانخفاض (مع الاتجاه)"
        else:
            head, how = "⏸️ <b>بستنى</b> — ما في منطقة شراء واضحة", ""
        inv = (f"إغلاق 1س تحت {num(zone)} يلغي الصعود" if zone
               else "إغلاق تحت قاع اليوم يلغي الصعود")

    lines = [f"\n🎯 <b>موقفي:</b> {head}"]
    if how:
        lines.append(f"  {how}")
    caveat = " · خفّف الحجم أو اقعد برا" if conf == "منخفضة" else ""
    lines.append(f"  الثقة <b>{conf}</b>{caveat}")
    lines.append(f"  🔄 بيلغي نظريتي: {inv}")
    return lines


def card_full(m: dict | None = None) -> str:
    """MY OWN read of the market -- the agent's analysis, not the desk's verdict.

    Every tap goes to the live feed (read_market -> biquote, the same source the
    desk trades on) and rebuilds the whole read from scratch: the day's leg, the
    trend on every frame, momentum with saturation flags, the 1h structure, the
    support/resistance ladder around the price, Fibonacci retracements, the
    buy/sell zones, and MY call -- when to buy and when to sell, with the
    owner's $9/$20 sizing. It never prints the desk's gate; the owner asked for
    a read of the market, not the desk's permission.

    `m` is an optional tape already read by the caller (map_payload hands over
    the six frames it has in hand). One read, one truth -- the page must never
    print a card built from a second, slightly later quote.
    """
    m = m or read_market()
    live = m["live"]
    q = m["q"]
    atrs = m["atrs"]
    rsis = m["rsis"]
    names = {"1d": "يومي", "4h": "4س", "1h": "1س", "30m": "30د",
             "15m": "15د", "5m": "5د"}
    icon = {1: "🟢", -1: "🔴", 0: "⚪"}
    up = sum(1 for tf in FRAMES if m["trends"].get(tf) == 1)
    dn = sum(1 for tf in FRAMES if m["trends"].get(tf) == -1)
    # ONE "which way": the same _trend_side the map and the news line read, so
    # this card cannot call a 4/6 tape "down" while the map calls it "mixed".
    tside = _trend_side(m)
    down = tside == "short"
    up_trend = tside == "long"

    try:
        day_open = float(bars("1d", 5)[-1]["open"])
    except Exception:  # noqa: BLE001
        day_open = live

    L = [f"🥇 <b>قراءتي للذهب</b> — لحظياً",
         f"السعر <b>{num(live)}</b> · السوق "
         f"{'مفتوح ✅' if market_open(q) else 'مسكّر ⛔'} · 🕒 "
         f"{_clock(datetime.now(UTC))} {TZ_LABEL}"]

    # ---- 0. MY stance, up front: what I would do, how sure, what flips me -
    sell, buy = _zones(live)
    trend_side = "sell" if down else ("buy" if up_trend else None)
    agree = dn if down else (up if up_trend else 0)
    st = _structure_read(
        -1 if down else (1 if up_trend else None), agree)
    mixed = bool(st and "مختلطة" in st)
    big = _big_leg(live)
    trig = _wall_trigger(live, big)
    pnow = plan(m)
    # `thin` = the trend flips BEFORE the stop would: the price sits closer to
    # its 1h averages (the frame the flip is stated on) than the trade's own
    # stop distance. Then "high confidence" is a coin toss wearing a label. Read
    # only -- it softens the WORD, never plan() or the ladder.
    g1 = m["gap"].get("1h")
    a1 = m["atrs"].get("1h")
    thin = bool(pnow is not None and g1 is not None and a1
                and g1 * a1 < pnow["risk_pts"])
    res_lv, sup_lv = _levels(live)
    dn_trig, up_trig = _break_levels(res_lv, sup_lv)
    L += _opinion(live, trend_side, agree, sell, buy, rsis.get("15m"), mixed,
                  big, trig, pnow, thin, res_lv, sup_lv, a1)

    # ---- 1. the day's picture -------------------------------------------
    hi, lo = q.get("high"), q.get("low")
    if isinstance(hi, (int, float)) and isinstance(lo, (int, float)) and hi > lo:
        drop = hi - lo
        pct = drop / hi * 100 if hi else 0
        L.append("\n<b>📉 الصورة:</b>")
        L.append(f"  فتح {num(day_open)} · قمة {num(hi)} · قاع {num(lo)}")
        L.append(f"  النطاق {drop:.0f} نقطة ({pct:.1f}%) · السعر عند "
                 f"<b>{(live - lo) / drop * 100:.0f}%</b> منه")

    # ---- 1b. the BIG picture: the multi-day leg the day's range hides ----
    # A 40-point day range inside a 135-point drop is not a range -- it is a
    # retracement, and its fib levels are what decide the next move. Without
    # this line the card called a real decision point "عرضي".
    if big is not None:
        bhi, blo, bdown, pos = big
        span = bhi - blo
        if span >= 3 * (atrs.get("1d") or 1.0) * 0.4:
            leg = "هبوط" if bdown else "صعود"
            a, b_ = (bhi, blo) if bdown else (blo, bhi)
            L.append("\n<b>🗻 الصورة الكبيرة:</b>")
            L.append(f"  آخر موجة <b>{leg}</b>: {num(a)} → {num(b_)} "
                     f"({span:.0f} نقطة) · السعر عند <b>{pos * 100:.0f}%</b> منها")
            fibs = _fib_retr(bhi, blo, not bdown)
            L.append("  فيبو: " + " · ".join(f"{k} <b>{num(v)}</b>"
                                             for k, v in fibs))

    # ---- 2. the frames ---------------------------------------------------
    L.append("\n<b>📊 الفريمات:</b>")
    for tf in FRAMES:
        r = rsis.get(tf)
        rt = f"RSI {r:.0f}" if isinstance(r, (int, float)) else "RSI —"
        L.append(f"  {names[tf]}: {icon[m['trends'].get(tf, 0)]} {rt}")
    _bd, _bw, _bm = _market_bias(m["trends"])
    L.append(f"  → <b>{_bw}</b> {_bm} ({dn}هـ · {up}ص)")
    _frag = _fragility_note(m)
    if _frag:
        L.append(f"  {_frag}")

    r15 = rsis.get("15m")
    r1h = rsis.get("1h")
    if isinstance(r15, (int, float)):
        if r15 <= 30:
            mom = ("تشبّع بيعي قوي — الهبوط متعب، احتمال ارتداد ⚠️"
                   if down else "تشبّع بيعي — احتمال ارتداد لفوق")
        elif r15 >= 70:
            mom = ("تشبّع شرائي قوي — الصعود متعب، احتمال تصحيح ⚠️"
                   if up_trend else "تشبّع شرائي — احتمال تصحيح")
        elif r15 >= 55:
            mom = "زخم صاعد"
        elif r15 <= 45:
            mom = "زخم هابط"
        else:
            mom = "محايد"
        r1 = f" · 1س {r1h:.0f}" if isinstance(r1h, (int, float)) else ""
        L.append(f"\n<b>⚡ الزخم:</b> 15د {r15:.0f}{r1} — <b>{mom}</b>")
    _div = _divergence_note(
        "short" if down else ("long" if up_trend else None))
    if _div:
        L.append(f"  {_div}")

    if st:
        L.append(f"\n<b>🧱 البنية:</b> {st}")

    # ---- 3. the levels: ONE block, not three ----------------------------
    # The ladder, the zones and Fibonacci are three views of the same prices.
    # Printing them as three sections padded the card without adding anything
    # (the same lesson the map taught). So they share one header, and the
    # Fibonacci line only appears when the price is actually near a level.
    L.append("\n<b>🧭 المستويات (خريطة واحدة):</b>")
    ls = _levels_with_strength(live)
    shown: set[float] = set()
    for x in ls:
        L.append(f"  {x}")
    for z, _n in sell[:3] + buy[:3]:
        shown.add(z)
    for x in ls:
        shown.update(float(m.group(1).replace(",", ""))
                     for m in re.finditer(r"([\d,]+\.\d+)", x))
    if sell:
        L.append("  🔴 بيع فوق: " + " · ".join(f"{num(z)} ({n})"
                                               for z, n in sell[:3]))
    if buy:
        L.append("  🟢 شراء تحت: " + " · ".join(f"{num(z)} ({n})"
                                                for z, n in buy[:3]))
    if not sell and not buy:
        L.append("  — ما في مناطق واضحة قريبة")
    if isinstance(hi, (int, float)) and isinstance(lo, (int, float)) and hi > lo:
        chg = q.get("dayDiffPercent")
        up_day = (chg >= 0) if isinstance(chg, (int, float)) else (live >= day_open)
        fibs = _fib_retr(hi, lo, up_day)
        near = min(fibs, key=lambda kv: abs(kv[1] - live))
        if abs(near[1] - live) <= max(3.0, (atrs.get("1h") or 10) * 0.4):
            L.append(f"  ⭐ السعر قريب من فيبو <b>{near[0]}</b> "
                     f"({num(near[1])}) — منطقة قرار <i>(نطاق اليوم)</i>")

    # ---- 5b. the raw swings, minus anything already named as a level -----
    tol_sw = max(1.0, (atrs.get("1h") or 10.0) * 0.25)
    sw = _swing_lines(live, shown, tol_sw)
    if sw:
        L.append("\n<b>🏔️ القمم والقيعان (المحاور — الجديدة):</b>")
        L += sw

    # ---- 6. what I am watching: the triggers, each with its target -------
    # The old section printed "~74% / ~26%". That number was 50 + 6 * (frames
    # agreeing) -- the frame count re-spelled as a percentage, with no
    # predictive content. An honest card names the levels that decide the next
    # move and where each one goes; it does not dress a count up as a
    # probability.
    L.append("\n<b>👀 السيناريوهات (بلا احتمال مخترع):</b>")
    atr1 = atrs.get("1h") or 10.0
    if down:
        # The break is the SAME break every other card names: the nearest pivot
        # support + BREAK_EPS, from _break_levels/_levels -- not the day's low.
        # The owner caught this card breaking 3,878.89 while the scenario card
        # broke the pivot, two numbers for one idea.
        brk = dn_trig if dn_trig is not None else lo
        dn1 = sup_lv[1] if len(sup_lv) > 1 else brk - atr1
        L.append(f"  <b>A</b> استمرار هبوط: كسر <b>{num(brk)}</b> بإغلاق → "
                 f"هدف <b>{num(dn1)}</b>")
        # B and C name the SAME resistance, and that is correct: it is where a
        # bounce dies OR where a close flips the trend. The card must say which
        # is which, or the two read as one. So B is a TOUCH that gets rejected,
        # C is a 1h CLOSE above it -- and each says so in words. Both levels are
        # the nearest resistance ABOVE the price (the same one the levels
        # section shows).
        rev = res_lv[0] if res_lv else live + atr1
        rev_t = res_lv[1] if len(res_lv) > 1 else rev + atr1
        L.append(f"  <b>B</b> ارتداد لفوق: يلمس <b>{num(rev)}</b> ويرتد منها → "
                 f"يرجع يهبط · <i>فرصة بيع</i>")
        L.append(f"  <b>C</b> انقلاب صاعد: إغلاق 1س <b>فوق</b> <b>{num(rev)}</b> "
                 f"<i>(إغلاق، مو مجرد لمس)</i> → هدف <b>{num(rev_t)}</b> · "
                 f"<i>وقّف البيع</i>")
    elif up_trend:
        brk = up_trig if up_trig is not None else hi
        up1 = res_lv[1] if len(res_lv) > 1 else brk + atr1
        L.append(f"  <b>A</b> استمرار صعود: اختراق <b>{num(brk)}</b> بإغلاق → "
                 f"هدف <b>{num(up1)}</b>")
        # Mirror of the down branch: B and C share the nearest support BELOW the
        # price -- a touch that holds (still buy) vs a 1h close below it (flip
        # down).
        rev = sup_lv[0] if sup_lv else live - atr1
        rev_t = sup_lv[1] if len(sup_lv) > 1 else rev - atr1
        L.append(f"  <b>B</b> ارتداد لتحت: يلمس <b>{num(rev)}</b> ويرتد منها → "
                 f"يرجع يطلع · <i>فرصة شراء</i>")
        L.append(f"  <b>C</b> انقلاب هابط: إغلاق 1س <b>تحت</b> <b>{num(rev)}</b> "
                 f"<i>(إغلاق، مو مجرد لمس)</i> → هدف <b>{num(rev_t)}</b> · "
                 f"<i>وقّف الشراء</i>")
    else:
        # Not a clean trend -- but not necessarily a flat range either. If the
        # price is retracing a real multi-day leg, the DECISION is the fib wall
        # and the break of it, not an arbitrary "above/below the price" line.
        _big_ok = False
        if big is not None:
            bhi, blo, bdown, pos = big
            span = bhi - blo
            if span >= 3 * (atrs.get("1d") or 1.0) * 0.4 and 0.2 <= pos <= 0.75:
                _big_ok = True
                if bdown:
                    wall = blo + span * 0.382
                    nxt = blo + span * 0.5
                    L.append(f"  <b>A</b> الارتداد يكمل: إغلاق 1س فوق "
                             f"<b>{num(wall)}</b> → هدف <b>{num(nxt)}</b>")
                    L.append(f"  <b>B</b> الجدار يصمد: يلمس <b>{num(wall)}</b> "
                             f"ويرتد منها → رجوع للقاع <b>{num(blo)}</b> · "
                             f"<i>فرصة بيع</i>")
                    L.append(f"  <b>C</b> استمرار الهبوط: إغلاق 1س <b>تحت</b> "
                             f"<b>{num(blo)}</b> → هدف <b>{num(blo - atr1)}</b> · "
                             f"<i>وقّف الشراء</i>")
                else:
                    wall = bhi - span * 0.382
                    nxt = bhi - span * 0.5
                    L.append(f"  <b>A</b> التصحيح يكمل: إغلاق 1س تحت "
                             f"<b>{num(wall)}</b> → هدف <b>{num(nxt)}</b>")
                    L.append(f"  <b>B</b> الجدار يصمد: يلمس <b>{num(wall)}</b> "
                             f"ويرتد منها → رجوع للقمة <b>{num(bhi)}</b> · "
                             f"<i>فرصة شراء</i>")
                    L.append(f"  <b>C</b> استمرار الصعود: إغلاق 1س <b>فوق</b> "
                             f"<b>{num(bhi)}</b> → هدف <b>{num(bhi + atr1)}</b> · "
                             f"<i>وقّف البيع</i>")
        if not _big_ok:
            L.append(f"  <b>A</b> صعود: فوق <b>{num(live)}</b> → "
                     f"{num(live + atr1)}")
            L.append(f"  <b>B</b> هبوط: تحت <b>{num(live)}</b> → "
                     f"{num(live - atr1)}")
    L.append("  <i>مستويات قرار بأهدافها — مو احتمالات.</i>")

    # ---- 7. THE PLAN: the whole ladder of entries, sized, plus account ---
    # The owner asked for the same depth he gets in chat, live: not one entry
    # but the whole ladder with stop/target/risk, plus how it maps onto his
    # $200 / 0.01 lot. Everything here is computed from the live feed, never
    # hardcoded. A sell that needs a rally up to the zone is "بيع القوة"; a sell
    # at a zone the price is already on is "بيع كسر" -- naming it "بيع القوة"
    # there was simply wrong.
    L.append("\n<b>🎬 خطتي — كل الدخولات (لحظي من السوق):</b>")

    prim: list[dict] = []          # the priority entry's sizing, for the account line

    def _entry_line(entry: float, side: str, tag: str,
                    stop_level: float | None = None) -> str:
        s = _sized(entry, side, stop_level if stop_level is not None else entry)
        if not prim:
            prim.append(s)
        return (f"    • {tag}: <b>{num(entry)}</b> · وقف {num(s['stop'])} · "
                f"هدف {num(s['target'])} <i>(−${s['risk_usd']:.0f}/"
                f"+${s['gain_usd']:.0f})</i>")

    def _plan_line(p: dict, tag: str) -> str:
        # The priority entry IS the trade plan() is opening -- printed from
        # plan()'s own dict, never re-priced, so the card cannot quote a stop
        # the desk is not using.
        prim.append(p)
        return (f"    • {tag}: <b>{num(p['entry'])}</b> · وقف "
                f"{num(p['stop'])} · هدف {num(p['target'])} "
                f"<i>(−${p['risk_usd']:.0f}/+${p['gain_usd']:.0f})</i>")

    def _ladder(tags: list[tuple[float, str]], side: str) -> list[str]:
        out: list[str] = []
        seen: set[float] = set()
        for e, tag in sorted(tags, key=lambda t: -t[0]):
            if any(abs(e - x) < 3 for x in seen):
                continue
            seen.add(e)
            out.append(_entry_line(e, side, tag))
        return out

    if pnow is not None:
        # One trade, one set of numbers: the priority line is plan()'s trade.
        if pnow["direction"] == "short":
            L.append("  🔴 <b>البيع (الأولوية):</b>")
            basis = ("مع الاتجاه الهابط" if down else "الجدار (انرفض)")
        else:
            L.append("  🟢 <b>الشراء (الأولوية):</b>")
            basis = ("مع الاتجاه الصاعد" if up_trend else "الجدار (ثبت)")
        L.append(_plan_line(pnow, basis))
    elif down or (trig is not None and trig[0] == "short"):
        # No trade fired, but the bias is down: show the zones a sell would use.
        L.append("  🔴 <b>البيع (الأولوية):</b>")
        s_tags = [(sell[i][0], f"منطقة بيع {i + 1}")
                  for i in range(min(2, len(sell)))]
        if isinstance(lo, (int, float)):
            s_tags.append((lo, "بيع كسر تحت القاع"))
        L += _ladder(s_tags, "short")
    elif up_trend or (trig is not None and trig[0] == "long"):
        L.append("  🟢 <b>الشراء (الأولوية):</b>")
        b_tags = [(buy[i][0], f"منطقة شراء {i + 1}")
                  for i in range(min(2, len(buy)))]
        L += _ladder(b_tags, "long")
    elif big is not None and big[2] and 0.25 <= big[3] <= 0.62:
        wall = big[1] + (big[0] - big[1]) * 0.382
        L.append(f"  ارتداد داخل هبوط → بِع عند الجدار <b>{num(wall)}</b> · "
                 f"لا تشتري الارتداد")
        L.append(f"    • الزناد: لمس <b>{num(wall)}</b> + إغلاق 1س تحته")
    elif big is not None and not big[2] and 0.38 <= big[3] <= 0.75:
        wall = big[0] - (big[0] - big[1]) * 0.382
        L.append(f"  تصحيح داخل صعود → اشترِ عند الجدار <b>{num(wall)}</b> · "
                 f"لا تبيع التصحيح")
        L.append(f"    • الزناد: لمس <b>{num(wall)}</b> + إغلاق 1س فوقه")
    else:
        L.append("  السوق عرضي → <b>اشترِ عند الدعم · بِع عند المقاومة</b>")

    # -- account ---------------------------------------------------------
    # The numbers here MUST be the priority entry's own, not the config
    # defaults: a $9 line beside a −$12 entry is the card contradicting itself.
    if prim:
        s = prim[0]
        L.append(f"  💰 <b>حسابك ${ACCOUNT_USD:.0f} · {LOT} لوت:</b> نقطة = "
                 f"${POINT_VALUE:.0f} · خطر ${s['risk_usd']:.0f} "
                 f"({s['risk_usd'] / ACCOUNT_USD * 100:.1f}%) · مكسب "
                 f"${s['gain_usd']:.0f} · R:R {s['rr']:.1f}")
    else:
        L.append(f"  💰 <b>حسابك ${ACCOUNT_USD:.0f} · {LOT} لوت:</b> نقطة = "
                 f"${POINT_VALUE:.0f} · خطر ${STOP_PICK_USD:.0f} "
                 f"({STOP_PICK_USD / ACCOUNT_USD * 100:.1f}%) · مكسب "
                 f"${STOP_PICK_USD * TARGET_RR:.0f} · R:R {TARGET_RR:.1f}")
    L.append("  ⚠️ <i>صفقة واحدة فقط · الوقف مقدّس</i>")

    # ---- 8. the news that moves gold vs the dollar ----------------------
    items: list[tuple] = _news_items_merged()
    if items:
        L.append("\n<b>📰 الأخبار (تأثر الذهب/الدولار):</b>")
        seen_t: set[str] = set()
        # Three headlines, not six: the news is context, not the call, and it
        # was eating a fifth of the card while every line ended in "معلومة فقط".
        for it in items[:3]:
            tag, title = it[0], it[1]
            when = it[2] if len(it) > 2 else ""
            key = str(title)[:40]
            if key in seen_t:
                continue
            seen_t.add(key)
            stamp = f" <i>({esc(str(when))})</i>" if when else ""
            L.append(f"  {esc(str(tag))} {esc(str(title)[:100])}{stamp}")
        L.append("  <i>معلومة فقط — مو إشارة دخول.</i>")

    # ---- 9. honest close -------------------------------------------------
    vol = atrs.get("1h")
    L.append("\n<b>⚠️ كلمة صريحة:</b>")
    if isinstance(vol, (int, float)) and live:
        vp = vol / live * 100
        L.append(f"  تقلّب 1س {vol:.1f} نقطة ({vp:.2f}%) — "
                 f"{'عالي، خطر مرتفع' if vp > 0.6 else 'معتدل'}")
    _stop_usd = f"${prim[0]['risk_usd']:.0f}" if prim else f"${STOP_PICK_USD:.0f}"
    L.append(f"  الالتزام بالوقف ({_stop_usd}) أهم من أي توصية.")
    # The win-rate line: the owner's OWN closed trades first (the live truth),
    # and only when he has none does the desk's backtest stand in -- labelled as
    # a backtest, so a study figure is never read as a measured one.
    if SHOW_STUDY:
        try:
            jn = stats("all")
        except Exception:  # noqa: BLE001 - the journal must not kill the card
            jn = {"n": 0}
        if jn.get("n"):
            L.append(f"  📊 <b>نسبتك الحقيقية:</b> {jn['n']} صفقة · "
                     f"فوز {jn['win_rate']:.0%} · مجموع {jn['total_r']:+.1f}R")
        else:
            L.append(f"  📊 <b>نسبة الفوز (باكتست سنة، 796 صفقة):</b> "
                     f"~{STUDY_WIN_RATE:.0%} — تخسر أكتر مما تربح · أطول سلسلة "
                     f"خسارة {STUDY_LOSS_STREAK} صفقة")
            L.append("  <i>هاد رقم دراسة مو رقمك — سجّل صفقاتك ليصير عندك "
                     "سجل حقيقي.</i>")
    L.append("\n<i>قراءتي الفنية من بيانات السوق الحيّة — مو وعد ربح.</i>")
    return "\n".join(L)


def _study_edge() -> dict | None:
    """Measure the desk's timing edge and calibration on the 2026 replay.

    DEV/VALIDATION ONLY -- the owner keeps study numbers off the live cards, so
    this feeds `--score`, never a market card. Returns None when the engine or
    its data is missing, so the score says 'unmeasured' rather than guessing.

    edge = the t-stat of the mean R over the replay (a timing edge needs t >= 2;
    a t near 1 is indistinguishable from luck). calibration = the win rate vs
    the break-even win rate implied by the reward:risk ratio.
    """
    try:
        here = Path(__file__).resolve().parent
        sys.path.insert(0, str(here / "backtest"))
        import bot2026  # type: ignore[import-not-found]
        # The SHIPPED config, or this measures a bot nobody trades: the quality
        # gate (filters) is the biggest determinant of the replay's numbers.
        trades, _ = bot2026.simulate(filters=True, nochase=True)
        rr = float(bot2026.RR)
    except Exception:  # noqa: BLE001 - a missing study must not break the score
        return None
    closed = [t for t in trades if t.get("result")]
    n = len(closed)
    if n < 30:
        return None
    rs = [float(t["R"]) for t in closed]
    mean = sum(rs) / n
    var = sum((r - mean) ** 2 for r in rs) / (n - 1)
    sd = var ** 0.5
    tstat = mean / (sd / n ** 0.5) if sd else 0.0
    wins = sum(1 for t in closed if t["result"] == "target")
    return {"n": n, "mean": mean, "t": tstat,
            "win": wins / n, "be": 1.0 / (1.0 + rr)}


def card_score() -> str:
    """Grade the card by MEASURING it -- never by opinion.

    The lesson from the map and the acceptance work: a score the author gives
    his own work is decoration. So every point below is a computation over the
    rendered card, printed with the number it measured. The /100 is the CARD's
    build quality -- all structural. The two market facts (timing edge,
    calibration) are MEASURED and printed BELOW the score as information, not
    as points: the card can be perfect while the edge is not proven, and mixing
    the two would let a good layout hide a market fact.
    """
    m = read_market()
    live = m["live"]
    card = card_full()
    plain = re.sub(r"<[^>]+>", "", card)

    rows: list[tuple[str, float, float]] = []  # name, got, max

    # -- 1. inside Telegram's hard limit (4096). A card that cannot be sent
    #       scores nothing else. ----------------------------------------------
    n = len(card)
    rows.append((f"الحجم ≤ 4096 (الطول {n})", 20 if n <= 4096 else 0, 20))

    # -- 2. every promised section is present --------------------------------
    want = ["قراءتي للذهب", "موقفي", "الصورة", "الفريمات", "الزخم", "البنية",
            "المستويات", "السيناريوهات", "خطتي", "حسابك"]
    miss = [w for w in want if w not in plain]
    rows.append((f"الأقسام ({len(want) - len(miss)}/{len(want)})",
                 20 * (len(want) - len(miss)) / len(want), 20))

    # -- 3. DUPLICATION: a number printed twice is padding. Count how many of
    #       the swing numbers also appear in the levels block. ----------------
    def _nums(seg: str) -> list[float]:
        return [float(x.replace(",", ""))
                for x in re.findall(r"\d,\d\d\d\.\d\d|\d,\d\d\.\d\d", seg)]
    lev_seg = plain.split("المستويات")[-1].split("القمم")[0]
    sw_seg = plain.split("القمم والقيعان")[-1].split("السيناريوهات")[0]
    lev, sw = set(_nums(lev_seg)), _nums(sw_seg)
    dup = sum(1 for x in sw if any(abs(x - y) <= 2.0 for y in lev))
    dup_pct = (dup / len(sw)) if sw else 0.0
    rows.append((f"تكرار القمم/القيعان ({dup}/{len(sw)})",
                 15 * (1 - dup_pct), 15))

    # -- 4. SCENARIOS: A, B, C present, and B/C must be told apart (a touch vs
    #       a close). The owner's own defect report. --------------------------
    sc = plain.split("السيناريوهات")[-1].split("خطتي")[0]
    sc_ok = (("A" in sc and "B" in sc and "C" in sc)
             and "يلمس" in sc and "إغلاق 1س" in sc)
    rows.append(("السيناريوهات A/B/C واضحة", 15 if sc_ok else 0, 15))

    # -- 5. HONESTY: no invented probability, the invalidation line is there,
    #       and any win-rate line names its SOURCE (باكتست or his own). --------
    honest = 0
    if "احتمال مخترع" in plain or "مو احتمالات" in plain:
        honest += 1
    if "بيلغي نظريتي" in plain:
        honest += 1
    if "نسبة الفوز" not in plain or "باكتست" in plain or "نسبتك الحقيقية" in plain:
        honest += 1
    if "مو وعد ربح" in plain:
        honest += 1
    rows.append((f"الصدق ({honest}/4)", 15 * honest / 4, 15))

    # -- 6. SIZED PLAN: every entry carries BOTH a stop and a target, and the
    #       account block is there. "A trade without a stop is not a trade", so
    #       the invariant is per-ENTRY, not a count of two -- the desk's own
    #       rule is ONE trade at a time, and a single sized entry is complete.
    #       (The old ">=2 entries" proxy contradicted that rule.) -------------
    plan = plain.split("خطتي")[-1].split("الأخبار")[0]
    bullets = [ln for ln in plan.splitlines() if ln.strip().startswith("•")]
    each_ok = bool(bullets) and all("وقف" in b and "هدف" in b for b in bullets)
    plan_ok = each_ok and "حسابك" in plan and "R:R" in plan
    n_stop = sum(1 for b in bullets if "وقف" in b)
    rows.append((f"الخطة مسعّرة ({len(bullets)} دخول · {n_stop} بوقف وهدف)",
                 15 if plan_ok else 0, 15))

    got = sum(r[1] for r in rows)
    mx = sum(r[2] for r in rows)
    L = ["🧮 <b>تقييم الزر — قياس مو رأي</b>",
         f"السعر <b>{num(live)}</b> · الطول <b>{n}</b>/4096", ""]
    for name, g, x in rows:
        mark = "✅" if g >= x else "❌"
        L.append(f"  {mark} {name}: <b>{g:.0f}</b>/{x:.0f}")
    L.append("")
    L.append(f"  🎯 <b>بناء البطاقة: {got:.0f} / {mx:.0f}</b>")
    if miss:
        L.append(f"  ⚠️ ناقص: {' · '.join(miss)}")
    if dup:
        L.append(f"  ⚠️ {dup} رقم مكرر بالمحاور.")
    L.append("  <i>كل نقطة محسوبة من البطاقة — مو رأيي.</i>")

    # -- the two market facts, measured, printed as INFORMATION (not points) --
    L.append("")
    L.append("<b>🔬 حقائق السوق (قياس، مو من الـ100):</b>")
    st = _study_edge()
    if st is None:
        L.append("  ⚪ الحافة/المعايرة: ما في بيانات دراسة هلّق.")
    else:
        t = st["t"]
        verdict = ("معنوية ✅" if t >= 2 else
                   "قريبة (تحتاج t≥2) 🟠" if t >= 1 else "غير معنوية ❌")
        L.append(f"  🔵 الحافة الزمنية: t=<b>{t:+.2f}</b> على {st['n']} صفقة "
                 f"· متوسط {st['mean']:+.3f}R → <b>{verdict}</b>")
        gap = (st["win"] - st["be"]) * 100
        L.append(f"  🔵 المعايرة: فوز {st['win']:.1%} مقابل تعادل "
                 f"{st['be']:.1%} → فرق <b>{gap:+.1f}</b> نقطة")
        L.append("  <i>الحافة تحتاج t≥2 · وهاد رقم دراسة (2026) — مو رقمك.</i>")
    return "\n".join(L)


def alerts_guide() -> str:
    """The map of every alert the desk sends and what to do about each."""
    return ("🔔 <b>دليل التنبيهات</b> — " + SYMBOL + "\n"
            "هاي كل رسالة رح ابعتها، وشو تعمل معها 👇\n\n"
            "<b>1️⃣ صفقة جديدة</b> — «لقطت صفقة»\n"
            "  يعني: الشروط اكتملت وفتح صفقة.\n"
            "  👉 <i>ما تعمل شي — أنا بيديرها. لو بدك، سجّلها بمنصتك.</i>\n\n"
            "<b>2️⃣ انحسمت صفقة</b> — هدف / وقف / يدوي\n"
            "  يعني: الصفقة سكّرت والنتيجة محسوبة بالـR.\n"
            "  👉 <i>راجع النتيجة، وأنا رح افتح جديدة إذا تجددت الشروط.</i>\n\n"
            "<b>3️⃣ قرب الهدف</b> 🎯\n"
            "  يعني: السعر قرّب من هدف صفقة مفتوحة.\n"
            "  👉 <i>لك الخيار: خذ الربح الآن، أو خلّي الهدف يشتغل.</i>\n\n"
            "<b>4️⃣ قرب الوقف</b> ⚠️\n"
            "  يعني: السوق ضد صفقتك.\n"
            "  👉 <i>قرّر: اخرج يدوي بجزء من الخسارة، أو خلّي الوقف يشتغل.</i>\n\n"
            "<b>5️⃣ قرب الدعم</b> 👀\n"
            "  يعني: السعر قرب دعم قوي.\n"
            "  👉 <i>لا تدخل؛ استنى — إذا ارتد = فرصة شراء، إذا كسر = خطر.</i>\n\n"
            "<b>6️⃣ كسر الدعم</b> 🚨\n"
            "  يعني: شمعة 15د سكّرت تحت الدعم.\n"
            "  👉 <i>لا تشتري؛ السوق ضعف. استنى يرجع فوقه.</i>\n\n"
            "<b>7️⃣ رجع فوق الدعم</b> ✅\n"
            "  يعني: السعر رجع فوق الدعم بعد كسره.\n"
            "  👉 <i>ارتداد محتمل — راقب تأكيد الصعود.</i>\n\n"
            "<b>7.5️⃣ اختراق/كسر مستوى مراقب</b> 🚀⚠️\n"
            "  يعني: السعر تعدّى مستوى من قائمة المراقبة (منها 4,138 و4,108).\n"
            "  👉 <i>مستوى مراقب اتكسر — راقب التأكيد قبل الدخول.</i>\n\n"
            "<b>7.7️⃣ وصل نقطة مراقبة</b> 🎯\n"
            "  يعني: السعر وصل مستوى انت حددته (مقاومة أو دعم).\n"
            "  👉 <i>إذا رفض المقاومة أو كسر الدعم = فرصة بيع. الرسالة فيها "
            "الدخول والوقف والهدف.</i>\n"
            "  ⚙️ <i>تديرها بكلمة منك: «راقب 3800» تضيف · «شيل 3800» تشيل · "
            "«نقاطي» تعرضهن.</i>\n\n"
            "<b>8️⃣ باب الشراء / البيع انفتح</b> 🟢🔴\n"
            "  يعني: شمعة 15د سكّرت فوق/تحت EMA20 (فلتري).\n"
            "  👉 <i>إذا الاتجاه العام بنفس الجهة = فرصة دخول.</i>\n\n"
            "<b>9️⃣ رفض صفقة</b> ⚠️\n"
            "  يعني: إشارة جديدة بس ما دخلت (الكتاب ممتلئ، أو "
            "الصفقة الحالية متقدمة/رابحة).\n"
            "  👉 <i>ما تعمل شي — حماية من المخاطرة، مو خطأ.</i>\n\n"
            "<b>🔟 تغيّر الاتجاه</b> 🔄\n"
            "  يعني: صافي اتجاه الفريمات انقلب (صاعد/هابط/عرضي) — تلقائياً "
            "بلا ما تكبس.\n"
            "  👉 <i>حدّث نظرتك: صاعد = شراء الانخفاض · هابط = بيع القوة. "
            "(تنبيه وحدة كل 20 دقيقة كحد أقصى.)</i>\n\n"
            "<b>1️⃣1️⃣ قرب منطقة دخول</b> 🎯\n"
            "  يعني: السعر وصل قرب منطقة بيع أو شراء من مناطق قراءتي.\n"
            "  👉 <i>جهّز أمرك: الرسالة فيها الدخول والوقف والهدف. استنى "
            "تأكيد الشمعة — الوقف إلزامي.</i>\n\n"
            "<b>1️⃣2️⃣ تنبيه خبر قادم</b> ⏰\n"
            "  يعني: خبر مهم (تضخم/وظائف/فائدة) قرّب — بعد ساعة، وبعدها ربع.\n"
            "  👉 <i>جهّز السيناريوهين (فوق/تحت). الاتجاه بيتحدد عند الرقم نفسه، "
            "ما حد بيعرف قبل — استنّى الشمعة تنسكّر قبل الدخول.</i>\n\n"
            "<b>1️⃣3️⃣ نزل الخبر (النتيجة)</b> 🔔\n"
            "  يعني: الرقم نزل فعلاً — الرسالة فيها <b>الفعلي</b> مقابل "
            "<b>المتوقّع</b>، وإذا جاء أعلى أو أقل، و<b>شو عمل السعر</b> من "
            "لحظة الخبر.\n"
            "  👉 <i>هاي الإجابة، مو تحضير: شوف الاتجاه وين راح مع الرقم، "
            "وبلا مطاردة — استنّى إغلاق شمعة فوق/تحت المشغّل.</i>\n\n"
            "📌 <b>القاعدة الذهبية:</b> كل تنبيه بيقوللك «شو تعمل» بسطر — "
            "اقرأ آخر سطر دايماً.\n\n"
            "<i>قراءة تحليلية، مو وعد ربح.</i>")


def card_ayzr() -> str:
    """🏛️ AYZR's INDEPENDENT read -- a separate engine, not this bot's.

    The owner asked for a reader of his own, and for it to live behind its own
    menu button. This function is only the DOOR: it imports `ayzr` lazily (so
    the two engines share no code at import time) and returns that module's own
    report verbatim. bot.py never computes a single number here -- swap the
    engine out and this button would still just print whatever ayzr says.
    """
    try:
        import ayzr
    except Exception as exc:  # noqa: BLE001 - a broken engine must say so
        return f"⚠️ محرك AYZR مو متاح: {esc(str(exc))}"
    try:
        return ayzr.report()
    except Exception as exc:  # noqa: BLE001 - a dead feed must not kill the bot
        return f"⚠️ محرك AYZR تعذّر يقرا السوق: {esc(str(exc))}"


def card_silver() -> str:
    """🥈 Silver — an INDEPENDENT read, from `markets.py`.

    Only the DOOR. The module is imported lazily so the gold engine and this one
    share nothing at import time; bot.py computes no silver number here. The
    symbol, the contract spec and every level live in that module, so the gold
    desk (SYMBOL, POINT_VALUE, the $8-12 window, _sized) is not read or altered
    by this path at all.
    """
    try:
        import markets
    except Exception as exc:  # noqa: BLE001 - a broken engine must say so
        return f"⚠️ محرك الفضة مو متاح: {esc(str(exc))}"
    try:
        return markets.silver()
    except Exception as exc:  # noqa: BLE001 - a dead feed must not kill the bot
        return f"⚠️ محرك الفضة تعذّر يقرا السوق: {esc(str(exc))}"


def card_bitcoin() -> str:
    """🟠 Bitcoin — the same door to the same module, a different asset."""
    try:
        import markets
    except Exception as exc:  # noqa: BLE001
        return f"⚠️ محرك البتكوين مو متاح: {esc(str(exc))}"
    try:
        return markets.bitcoin()
    except Exception as exc:  # noqa: BLE001
        return f"⚠️ محرك البتكوين تعذّر يقرا السوق: {esc(str(exc))}"


def dispatch(action: str) -> str:
    return {
        "analysis": card_analysis,
        "full": card_full,
        "action": card_action,
        "alerts": alerts_guide,
        "recommend": card_recommend,
        "scenarios": card_scenarios,
        "plans": plans_listing,
        "levels": card_levels,
        "gaps": card_gaps,
        "map": card_map,
        "report": card_report,
        "myread": card_myread,
        "ayzr": card_ayzr,
        "silver": card_silver,
        "bitcoin": card_bitcoin,
        "news": card_news,
        "news_prep": card_news_prep,
        "news_result": card_news_result_latest,
        "open": card_open,
        "monitor": card_monitor,
        "journal": full_journal,
        "journal_menu": journal_menu_text,
        "j_day": lambda: period_report("day"),
        "j_week": lambda: period_report("week"),
        "j_month": lambda: period_report("month"),
        "daily": daily_report,
        "day_analysis": daily_analysis,
        "howto": help_text,
        "help": help_text,
        "collapse": lambda: "📊 <b>مكتب تحليل السوق</b>\nالقائمة مطويّة — اضغط «☰ القائمة» لعرض الأزرار.",
        "menu": lambda: "📊 <b>مكتب تحليل السوق</b>\nاختر من الأزرار 👇",
        "menu_back": lambda: "📊 <b>مكتب تحليل السوق</b>\nاختر من الأزرار 👇",
        "menu_analysis": lambda: "🥇 <b>التحليل والتوصية</b>\nاختر 👇",
        "menu_map": lambda: "🗺️ <b>الخرائط والأخبار</b>\nاختر 👇",
        "menu_journal": lambda: "📂 <b>الصفقات والسجل</b>\nاختر 👇",
        "settings": card_settings,
    }.get(action, lambda: f"⚠️ زر غير معروف: {esc(action)}")()


# ========================================================================
# allow-list and the poll loop
# ========================================================================
def _allowed(chats) -> set[str]:
    """The chats that actually keep access: the deny list always wins.

    Every path that could grant access funnels through here -- the seed, the
    allow file, and the pinned backup's `allow` array -- so a chat the owner
    removed cannot come back by any of them.
    """
    deny = DENY_CHATS | _load_deny()
    return {str(c) for c in chats if str(c) not in deny}


def _load_deny() -> set[str]:
    """The removals the owner made from the chat, persisted across restarts.

    DENY_CHATS is the env seed; this file is what the owner adds to it by
    typing "شيل 123456". Without it, a removal would last only until the next
    deploy -- and on Render that is minutes away.
    """
    if DENY_PATH.exists():
        try:
            return {str(c) for c in json.loads(DENY_PATH.read_text())}
        except (ValueError, OSError, TypeError):
            pass
    return set()


def _save_deny(chats: set[str]) -> None:
    chats = {str(c) for c in chats} - {SEED_CHATS[0]}
    DENY_PATH.write_text(json.dumps(sorted(chats)))


def remove_chat(chat: str) -> str:
    """Take a chat off the bot for good and return the reply.

    Both halves are needed: add it to the persisted deny list so no path can
    re-grant it, and drop it from the allow file so the roll is honest now.
    The owner can never be removed -- he would lock himself out of his own bot.
    """
    chat = str(chat).strip()
    if not chat:
        return "🤔 اكتب معرّف الشات: «شيل مشترك 123456789»."
    if chat == SEED_CHATS[0]:
        return "⛔ ما فيك تشيل نفسك من البوت."
    deny = _load_deny() | {chat}
    _save_deny(deny)
    allow = load_allow()
    if chat in allow:
        save_allow(allow - {chat})
    return (f"✅ انشال <code>{esc(chat)}</code> من البوت.\n"
            "<i>ما رح يرجع حتى لو رستَر السيرفر أو رجعت النسخة الاحتياطية.</i>")


def add_chat(chat: str) -> str:
    """Let a chat back on the bot and return the reply.

    The mirror of `remove_chat`: clearing the deny entry is what makes the
    removal reversible by the owner alone, from his own chat.
    """
    chat = str(chat).strip()
    if not chat:
        return "🤔 اكتب معرّف الشات: «ضيف مشترك 123456789»."
    if str(chat) in DENY_CHATS:
        return ("⛔ هالمعرّف محجوب من إعدادات السيرفر.\n"
                "شيلو من قائمة الحجب أولاً.")
    _save_deny(_load_deny() - {chat})
    save_allow(load_allow() | {chat})
    return f"✅ انضاف <code>{esc(chat)}</code> عالبوت."


def load_allow() -> set[str]:
    """The live audience: the file, PLUS the seeds as a floor.

    The seeds used to be a fallback -- they applied only when the allow file was
    missing -- so on Render, where the file always exists (restored from the
    pin, or written by the first add), the seeded chats silently never entered
    the audience. The owner restored three friends and asked for them "مثبّتين":
    a floor is what permanence means here, and a removal still works because
    every path goes through `_allowed`, where the deny file wins.
    """
    got = set(SEED_CHATS)
    if ALLOW_PATH.exists():
        try:
            got |= {str(c) for c in json.loads(ALLOW_PATH.read_text())}
        except (ValueError, OSError, TypeError):
            pass
    return _allowed(got)


def save_allow(chats: set[str]) -> None:
    ALLOW_PATH.write_text(json.dumps(sorted(_allowed(chats))))


def load_offset() -> int | None:
    if OFFSET_PATH.exists():
        try:
            return int(json.loads(OFFSET_PATH.read_text()).get("offset"))
        except (ValueError, OSError, TypeError):
            pass
    return None


def save_offset(off: int) -> None:
    OFFSET_PATH.write_text(json.dumps({"offset": off}))


# ========================================================================
# journal backup -- Telegram is the durable store on an ephemeral host
# ========================================================================
def _backup_chat() -> str:
    """The owner's own chat with the bot.

    The durable copy must live where the owner can see it, so this is
    SEED_CHATS[0] (the owner) and never `sorted(load_allow())[0]` -- that sorted
    the chat ids as strings and picked whichever guest happened to sort first,
    which quietly filed the journal in someone else's conversation.
    """
    return BACKUP_CHAT if BACKUP_CHAT and BACKUP_CHAT not in DENY_CHATS \
        else SEED_CHATS[0]


def _ayzr_plan_chats() -> list[str]:
    """Who receives the pushed AYZR plan and strategy.

    It USED to be the owner plus the people he named (AYZR_EXTRA_CHATS) and
    deliberately not `allow`. The owner changed that rule: the plan and the
    strategy are one of the few things he shares with everyone on the bot (see
    `_public_chats`), so it now reaches every allowed chat, plus the named
    friends even if they are not on the roll, plus the owner himself.

    The AYZR BUTTON is still gated by `may_use_ayzr`, so sharing the pushed
    plan does not open the engine, the control panel or the private reads.
    """
    out: list[str] = []
    for c in (_backup_chat(), *sorted(load_allow()), *AYZR_EXTRA_CHATS):
        if c and c not in out and str(c) not in DENY_CHATS:
            out.append(str(c))
    return out


def _desk_chats(allow: set[str]) -> list[str]:
    """Who hears the DESK's own messages: a trade opened, closed, refused, or
    watched; the day's record and the account.

    Those carry the owner's money -- entry, stop, size, the balance -- so with
    OWNER_ONLY they go to the owner ALONE. A guest on the bot must not read the
    owner's book. Without OWNER_ONLY the desk stays as it was: everyone allowed.
    """
    if OWNER_ONLY:
        return [_backup_chat()]
    return sorted(_allowed(allow))


def _public_chats(allow: set[str]) -> list[str]:
    """Who hears the handful of things the owner shares with everyone: a trade
    opening, that trade winning or losing, the plan and strategy, the daily
    read, and the day's record.

    Everything else -- the level alerts, the gate and trend flips, the news, the
    in-trade warnings, the refusals, the rest gap, the bell -- is the owner's
    alone (see `_alert_chats`). The owner was explicit: the market chatter is
    his, and the rest of the world follows the trades.

    The owner is always included, even if the allow file was hand-edited
    without him, so he never loses his own notifications.
    """
    out = sorted(_allowed(set(allow) | {_backup_chat()}))
    return out


def _alert_chats(allow: set[str]) -> list[str]:
    """Who hears the market ALERTS: a level breaking, the direction flipping, a
    gate opening, price reaching a zone, a headline.

    These USED to go to everyone allowed. The owner changed that rule: he wants
    the whole stream for himself and shares only the trades, the plan, the daily
    read and the day's record (see `_public_chats`). Without OWNER_ONLY the old
    behaviour comes back, so the switch still means what it says.
    """
    if OWNER_ONLY:
        return [_backup_chat()]
    return sorted(_allowed(allow))


def _push_subs() -> list:
    """The phones subscribed to trade alerts, for the pinned backup."""
    try:
        import push
        return push.load_subs()
    except Exception as exc:  # noqa: BLE001 - a backup must not fail on this
        print(f"push subs skipped: {type(exc).__name__}", flush=True)
        return []


def _push_subs_restore(subs) -> None:
    """Put the subscriptions back ONLY when the file is gone.

    A restore runs at every boot on Render. Writing unconditionally would let a
    stale pinned blob overwrite a phone that subscribed since the last backup --
    the same trap the sticky pool and the gate settings already avoid.
    """
    if not isinstance(subs, list) or not subs:
        return
    try:
        import push
        if push.SUBS_PATH.exists():
            return
        push.save_subs([s for s in subs if isinstance(s, dict) and s.get("endpoint")])
    except Exception as exc:  # noqa: BLE001
        print(f"push subs restore skipped: {type(exc).__name__}", flush=True)


def _dump_journal() -> dict:
    return {"version": 1, "symbol": SYMBOL, "saved_at": _utcnow(),
            "trades": [dict(t) for t in all_trades()],
            "allow": sorted(load_allow()),
            "deny": sorted(_load_deny()),
            "daily": _load_daily(),
            "settings": panel_state(),
            "sticky": _sticky_load(),
            "watch_points": [[p, k] for p, k in WATCH_POINTS],
            # The investment waiting list rides here for the same reason the
            # sticky pool does: a free Render container has no disk, so a
            # reservation that lived only in a file would vanish on restart --
            # and a lost reservation is a customer who never hears back.
            "seats": load_seats(),
            # The owner's ads, same reason as the seats: no disk on the free
            # plan, and an ad he wrote must not vanish on a restart. Only the
            # LIST rides here -- the photo is a Telegram file_id, which is a few
            # bytes, not the image itself.
            "ads": load_ads(),
            "plans": [dict(p) for p in PLANS],
            # Same reason as `seats`: no disk on the free plan. A push
            # subscription is the only thing that makes a phone ring, and
            # re-making it needs the owner's hands on the phone -- so a
            # restart must not silently turn his notifications off.
            "push_subs": _push_subs()}


def _plans_owner_stamp() -> str:
    """A stamp that moves only when the OWNER's own plans change.

    The desk rewrites this same file every time its own scenarios shift, which
    on a moving tape is several times an hour. Handing the raw mtime to the
    backup loop would upload a pinned DOCUMENT at that rate -- the exact noise
    the owner forbade ("speak only on change"). Hashing just HIS rows keeps his
    edits durable while the desk's churn stays silent. The desk's rows are not
    lost by this: they are regenerated from the tape on the first cycle after a
    restart, which is cheaper and fresher than restoring yesterday's.
    """
    try:
        d = json.loads(PLANS_PATH.read_text(encoding="utf-8"))
        rows = d.get("plans") if isinstance(d, dict) else None
    except (ValueError, OSError):
        return "0"
    owned = [r for r in (rows or [])
             if isinstance(r, dict) and not _is_auto(r)]
    return hashlib.sha256(
        json.dumps(owned, sort_keys=True, ensure_ascii=False)
        .encode()).hexdigest()


def backup_journal(tg: Telegram) -> bool:
    """Upload the journal as a document and pin it. The pin is the pointer a
    fresh container reads at startup, so the journal outlives the filesystem."""
    chat = _backup_chat()
    data = json.dumps(_dump_journal(), ensure_ascii=False, indent=1).encode()
    res = tg.send_document(
        chat, BACKUP_FILE, data,
        caption=("📒 <b>نسخة احتياطية من السجل</b>\n"
                 f"عدد الصفقات: {len(all_trades())}\n"
                 "<i>لا تحذف هالرسالة — البوت يرجّع منها السجل إذا انعاد تشغيله.</i>"))
    if not res:
        return False
    mid = int(res["message_id"])
    tg.pin(chat, mid)
    # Remember where the pin is, so a restore reads the copy we actually wrote
    # even if the default chat ever changes.
    try:
        PIN_PATH.write_text(json.dumps({"chat": str(chat), "message_id": mid}))
    except OSError:
        pass
    return True


def _pinned_chats() -> list[str]:
    """Chats to look in for the backup, most specific first."""
    chats: list[str] = []
    if PIN_PATH.exists():
        try:
            rec = json.loads(PIN_PATH.read_text())
            if rec.get("chat"):
                chats.append(str(rec["chat"]))
        except (ValueError, OSError):
            pass
    default = _backup_chat()
    if default not in chats:
        chats.append(default)
    return chats


def restore_journal(tg: Telegram) -> int:
    """Restore from the pinned backup. Never touches a non-empty journal."""
    if all_trades():
        return 0
    raw = None
    for chat in _pinned_chats():
        try:
            res = tg.call("getChat", {"chat_id": chat}).get("result") or {}
        except Exception:  # noqa: BLE001
            continue
        doc = ((res.get("pinned_message") or {}).get("document")) or {}
        if doc.get("file_name") != BACKUP_FILE:
            continue
        raw = tg.file_bytes(doc.get("file_id") or "")
        if raw:
            break
    if not raw:
        return 0
    try:
        blob = json.loads(raw.decode())
    except ValueError:
        return 0
    n = 0
    with closing(_conn()) as c:
        for t in blob.get("trades") or []:
            c.execute(
                "INSERT INTO trades (symbol,direction,entry,stop,target,size,"
                "opened_at,note,status,result,exit_price,r_multiple,closed_at,"
                "targets,init_stop,rung_hit,realized_usd,realized_r) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (t.get("symbol") or SYMBOL, t.get("direction"), t.get("entry"),
                 t.get("stop"), t.get("target"), t.get("size"),
                 t.get("opened_at") or _utcnow(), t.get("note"),
                 t.get("status") or "open", t.get("result"),
                 t.get("exit_price"), t.get("r_multiple"), t.get("closed_at"),
                 t.get("targets"), t.get("init_stop"),
                 t.get("rung_hit") or 0, t.get("realized_usd") or 0,
                 t.get("realized_r") or 0))
            n += 1
        c.commit()
    allow = blob.get("allow") or []
    # The deny list first: it is what keeps a removed chat removed, and the
    # allow restore below goes through save_allow, which subtracts it.
    deny = blob.get("deny") or []
    if deny and not DENY_PATH.exists():
        _save_deny(set(deny) | _load_deny())
    if allow and not ALLOW_PATH.exists():
        save_allow(set(allow) | set(SEED_CHATS))
    daily = blob.get("daily") or {}
    if daily and not DAILY_PATH.exists():
        _save_daily(daily)
    # The owner's gate choice outlives the container too: a free Render plan
    # wipes the disk, so the pinned copy is where the choice survives. Only
    # applied when no local file exists, so a fresh local choice always wins.
    settings = blob.get("settings")
    if isinstance(settings, dict) and not SETTINGS_PATH.exists():
        # ...EXCEPT for the switches that are set explicitly in the
        # environment. The panel is normally the source of truth, but these are
        # what the owner reaches for when he wants silence or wants the desk to
        # speak only on a confirmed close, and on Render he has no disk: the
        # pinned blob would restore the OLD value over his deploy-time choice on
        # every single restart. An explicit deploy-time value must survive the
        # thing it is guarding.
        settings = dict(settings)
        for key, env in (("alerts", "DESK_ALERTS"),
                         ("confirm_only", "DESK_CONFIRM_ONLY")):
            env_raw = os.environ.get(env)
            if env_raw is not None:
                settings[key] = env_raw.strip().lower() not in (
                    "0", "off", "no", "false")
        apply_settings(settings)
        save_settings(panel_state())
    # The sticky pool outlives the container too: a restart must not forget the
    # levels the owner was watching, so restore it when the file is absent.
    # Guarded: a bad section must cost only ITSELF. This used to raise and take
    # the plans, the seats and the push subscriptions down with it, so a restart
    # silently restored nothing after the sticky pool.
    sticky = blob.get("sticky")
    if isinstance(sticky, dict) and not STICKY_PATH.exists():
        try:
            _sticky_save(sticky)
        except Exception as exc:  # noqa: BLE001 - one section must not kill the rest
            print("restore: sticky skipped:", exc, flush=True)
    # The phones, restored the same way: only when the file is absent, so a
    # phone that subscribed after the last backup is never dropped by it.
    _push_subs_restore(blob.get("push_subs"))
    armed = blob.get("plans")
    if isinstance(armed, list) and not PLANS_PATH.exists():
        got = _parse_plans(json.dumps(armed))
        save_plans(got)
        globals()["PLANS"] = load_plans()
    wp = blob.get("watch_points")
    if isinstance(wp, list) and not WATCH_POINTS_PATH.exists():
        try:
            save_watch_points(tuple(sorted(
                (float(p), str(k).upper()[:1]) for p, k in wp)))
            globals()["WATCH_POINTS"] = load_watch_points()
        except (TypeError, ValueError):
            pass
    # The waiting list, restored the same way: only when the file is absent, so
    # a reservation taken since the last backup is never overwritten by it.
    seats = blob.get("seats")
    if isinstance(seats, dict) and not SEATS_PATH.exists():
        save_seats({"smart": [r for r in (seats.get("smart") or [])
                              if isinstance(r, dict)],
                    "copy": [r for r in (seats.get("copy") or [])
                             if isinstance(r, dict)]})
    # The ads, restored the same way and for the same reason. Guarded on the
    # file being ABSENT: a backup taken before he paused an ad must not switch
    # it back on at the next boot.
    ads = blob.get("ads")
    if isinstance(ads, list) and not ADS_PATH.exists():
        keep = [a for a in ads if isinstance(a, dict) and a.get("text")]
        if keep:
            save_ads(keep)
    return n


def backup_loop(tg: Telegram, poll_s: int = 60,
                stop: threading.Event | None = None) -> None:
    """Upload only when the journal file changed: a stat every minute is cheap,
    and an idle bot never re-uploads, so the chat stays quiet."""
    last = None
    while not (stop and stop.is_set()):
        try:
            # Watch the allow list and the settings too: a new subscriber or a
            # gate the owner flipped must reach the durable copy even if no
            # trade has happened since -- otherwise the pinned snapshot quietly
            # lags behind who gets the messages and how the desk is set.
            #
            # daily.json is watched for the same reason: it carries the open
            # bell's `bell_saw_closed` latch, and a latch that never reaches the
            # pinned copy is a bell that goes silent after the next restart --
            # the one scenario it exists for. `_save_daily` writes only on a
            # real change, so watching it does not upload every tick.
            stamp = (DB_PATH.stat().st_mtime if DB_PATH.exists() else 0.0,
                     ALLOW_PATH.stat().st_mtime if ALLOW_PATH.exists() else 0.0,
                     SETTINGS_PATH.stat().st_mtime if SETTINGS_PATH.exists() else 0.0,
                     DAILY_PATH.stat().st_mtime if DAILY_PATH.exists() else 0.0,
                     # The owner's armed plans and watch points ride the pinned
                     # copy, but nothing re-uploaded it when they changed -- so
                     # a plan he DROPPED stayed in the blob and came back on the
                     # next Render boot (fresh disk, restore from the pin).
                     # `_plans_owner_stamp` hashes only HIS rows: the desk now
                     # rewrites this file every time its own scenarios shift, and
                     # a raw mtime would upload a document at that rate.
                     _plans_owner_stamp(),
                     WATCH_POINTS_PATH.stat().st_mtime
                     if WATCH_POINTS_PATH.exists() else 0.0,
                     # The deny list too: a removal the owner makes must reach
                     # the pinned copy, or the next boot restores the old
                     # `allow` without the entry that blocks it.
                     DENY_PATH.stat().st_mtime
                     if DENY_PATH.exists() else 0.0,
                     # The ads too: an ad he placed or paused must reach the
                     # pinned copy, or the next boot restores the old list.
                     ADS_PATH.stat().st_mtime if ADS_PATH.exists() else 0.0)
            if stamp != last:
                if backup_journal(tg):
                    last = stamp
        except Exception:  # noqa: BLE001
            pass
        time.sleep(max(30, poll_s))


def action_for(text: str | None) -> str:
    t = (text or "").strip()
    # The standing reply button sends its whole label ("☰ القائمة"), so match the
    # full text before falling back to the first word a typed command uses.
    if t in TEXT_ACTIONS:
        return TEXT_ACTIONS[t]
    first = t.split()[0] if t else ""
    if first in TRADE_VERBS:
        return "trade"
    if first in CLOSE_VERBS:
        return "close"
    return TEXT_ACTIONS.get(first.lower()) or TEXT_ACTIONS.get(first) or "menu"


def handle(tg: Telegram, upd: dict, allow: set[str]) -> str | None:
    cq = upd.get("callback_query")
    msg = upd.get("message")
    if cq is not None:
        data = cq.get("data") or ""
        chat = str(((cq.get("message") or {}).get("chat") or {}).get("id") or "")
        cid = cq.get("id", "")
        # A close button carries its trade id ("close:4"); a nav button is a
        # plain action name. Both flow through `text` so the close parser sees
        # the id the same way it sees a typed "سكر 4".
        action = "close" if data.startswith("close:") else data
        text = data
    elif msg is not None:
        chat = str((msg.get("chat") or {}).get("id") or "")
        text = msg.get("text")
        action = action_for(text)
        cid = ""
    else:
        return None
    if not chat:
        return None
    if chat not in allow:
        if str(chat) in DENY_CHATS or not AUTO_ADD:
            tg.send(chat, "⛔ هالبوت خاص. ما عندك صلاحية.")
            return None
        allow.add(chat)
        save_allow(allow)
        tg.send(chat, "👋 أهلاً بك في مكتب التحليل — تمت إضافتك.\n"
                      "رح يوصلك كل شي: الصفقات، الإغلاقات، والتوصيات.\n"
                      "اضغط «❓ مساعدة» لتعرف أكثر.")
        # Bring the newcomer up to date at once: the desk only speaks on an
        # event, so without this a new chat would wait for the next trade to
        # see anything at all.
        try:
            if open_trades():
                tg.send(chat, card_open(), card_markup("open", chat))
        except Exception:  # noqa: BLE001
            pass
        action = "menu"
    if cid:
        tg.answer(cid, "جارٍ التنفيذ…")
    # The watch points are the owner's own; a typed "راقب 3800" / "شيل 3800" /
    # "نقاطي" is handled here, before the menu, so a guest's tap or word can
    # never reach it. Owner-only, exactly like the panel.
    if msg is not None and is_owner(chat):
        # The subscriber command is checked FIRST: "شيل مشترك 123" starts with
        # the watch-drop verb, so the watch parser would read the id as a price
        # and drop a level instead of the chat.
        sub = parse_sub_command(text)
        if sub is not None:
            verb, target = sub
            out = remove_chat(target) if verb == "remove" else add_chat(target)
            tg.send(chat, out, card_markup("menu", chat))
            return "subscribers"
        cmd = parse_watch_command(text)
        if cmd is not None:
            verb, price, kind_word = cmd
            try:
                live = float(read_market()["live"])
            except Exception:  # noqa: BLE001 - infer with the last known price
                live = 0.0
            out = _apply_watch_command(verb, price, kind_word, live)
            tg.send(chat, out, card_markup("menu", chat))
            return "watch_points"
    # Folding the list edits the message that carries it: no new message, so the
    # owner's chat is not filled with menu copies. The card itself stays, and the
    # standing reply button at the bottom of the screen is untouched.
    if action == "collapse" and cq is not None:
        mid = ((cq.get("message") or {}).get("message_id"))
        if mid:
            tg.edit_markup(chat, mid, {"inline_keyboard": []})
        return "collapse"
    # The settings panel: a tap flips one gate and rewrites the SAME message, so
    # the panel stays a single live card. Owner-only -- a guest's tap is refused
    # without touching a switch.
    if str(action).startswith("cfg:") and cq is not None:
        mid = (cq.get("message") or {}).get("message_id")
        if not is_owner(chat):
            tg.answer(cid, "⛔ هالزر للمالك بس")
            return "settings"
        key = str(action)[4:]
        apply_panel_action(key)
        if mid:
            tg.edit_text(chat, mid, card_settings(), settings_keyboard())
            return "settings"
        action = "settings"
    if action == "charts" and not is_owner(chat):
        # The pictures carry the desk's own zones and, when a trade is live, the
        # owner's entry and size. Same lock as `who`: the button is hidden from
        # a guest's grid and the tap is refused here as the second lock.
        tg.send(chat, "⛔ الشارتات للمالك بس.", card_markup("menu", chat))
        return "charts"
    if action == "charts":
        # A picture cannot come back from `dispatch` -- that returns text -- so
        # this action sends the images itself and answers with a short line.
        n = charts_send(tg, chat)
        out = (f"📊 بعتّك {n} شارتات." if n else
               "⚠️ ما قدرت أرسم الشارتات هلّق — جرّب بعد شوي.")
        tg.send(chat, out, card_markup("menu", chat))
        return "charts"
    if action == "who" and not is_owner(chat):
        # The subscriber list is the owner's book: a guest asking for it gets
        # the plain menu instead of the roll of everyone on the bot.
        out = "⛔ قائمة المشتركين للمالك بس."
        tg.send(chat, out, card_markup("menu", chat))
        return "who"
    if action == "myread" and not is_owner(chat):
        # The owner's private read: a guest's tap (or a typed word) must not
        # reach it, exactly like `who`. The button is already hidden from his
        # grid; this is the second lock, so the card is unreachable by any path.
        out = "⛔ هالتحليل للمالك بس."
        tg.send(chat, out, card_markup("menu", chat))
        return "myread"
    if action == "ayzr" and not may_use_ayzr(chat):
        # AYZR's independent engine goes to the owner and the audience he named
        # (may_use_ayzr covers both). Same two locks as `myread`: hidden from
        # anyone else's grid, and refused here.
        out = "⛔ محرك AYZR للمالك بس."
        tg.send(chat, out, card_markup("menu", chat))
        return "ayzr"
    if action in ("trade", "close") and not is_owner(chat):
        # Writing to the book -- recording a trade or closing one -- is the
        # owner's alone. Every guest now receives the trade cards (a trade
        # opening, and its result), so they all can read a trade id; without
        # this lock a guest could type "سكر 4" and close the owner's position,
        # or file a fake trade in his journal. The card they receive is a
        # read-only view of a book they do not own.
        out = "⛔ سجل الصفقات للمالك بس."
        tg.send(chat, out, card_markup("menu", chat))
        return action
    try:
        if action == "trade":
            out = record_trade(text, skip=(chat,))
        elif action == "close":
            sel = _close_id_or_hint(text)
            # `close_trade` announces to the audience itself, so the chat that
            # pressed the button is skipped here -- otherwise he reads the same
            # closure twice: once as the reply, once as the broadcast.
            out = sel if isinstance(sel, str) else close_trade(sel, skip=(chat,))
        elif action == "who":
            out = card_who(tg)
        elif action == "settings" and not is_owner(chat):
            out = "⛔ إعدادات البوت للمالك بس."
        else:
            out = dispatch(action)
    except Exception as exc:  # noqa: BLE001 - one bad action must not kill the loop
        out = f"⚠️ تعذّر التنفيذ ({esc(exc.__class__.__name__)})."
    tg.send(chat, out, card_markup(action, chat))
    return action


def poll_forever(tg: Telegram, stop: threading.Event | None = None) -> None:
    allow = load_allow()
    off = load_offset()
    while not (stop and stop.is_set()):
        try:
            ups = tg.updates(off, timeout=30)
        except Exception:  # noqa: BLE001 - a network hiccup must not end the loop
            time.sleep(2)
            continue
        for u in ups:
            # One malformed update must never take the whole poller down: that
            # is the difference between a bot that misses one tap and a bot
            # that is silent until the next deploy.
            try:
                handle(tg, u, allow)
            except Exception as exc:  # noqa: BLE001
                print("handle failed:", exc, flush=True)
            off = max(off or 0, int(u["update_id"]) + 1)
        if ups:
            save_offset(off)
        time.sleep(0.5)


def _pending_load() -> dict | None:
    """The one pending pullback order, or None. Corrupt/absent reads as None."""
    try:
        d = json.loads(PENDING_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and d.get("side") else None


def _pending_save(d: dict) -> None:
    try:
        PENDING_PATH.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _pending_clear() -> None:
    try:
        PENDING_PATH.unlink()
    except OSError:
        pass


def _pullback_limit(p: dict, m: dict | None = None) -> float | None:
    """The limit price for a pullback entry, or None if ATR is unavailable.

    A short sells PULLBACK_ATR * ATR(15m) ABOVE the signal price; a long buys
    the same distance BELOW it. ATR is read on the CLOSED 15m bar, like every
    other gate -- a limit set from a forming bar would chase a price that has
    not happened.
    """
    m = m or read_market()
    try:
        b15 = closed(bars(TREND_FILTER_TF, 300), TREND_FILTER_TF)
        a = atr(b15)
    except Exception:  # noqa: BLE001
        a = None
    if not a:
        return None
    d = -1 if p["direction"] == "short" else 1
    return p["entry"] - d * PULLBACK_ATR * a


def _pending_plan(p: dict, limit: float) -> dict:
    """Re-size a plan around the LIMIT price, so entry/stop/target all move
    together and the risk window ($8-12) and R:R are preserved."""
    q = _sized(limit, p["direction"], None)
    for k in ("up", "dn", "strong", "r15", "nochase_rsi", "nochase_tf"):
        if k in p:
            q[k] = p[k]
    q["signal_entry"] = p["entry"]
    return q


def _write_plan(p: dict, note: str = "desk", targets=None) -> int:
    return add_trade(p["direction"], p["entry"], p["stop"], p["target"],
                     LOT, note=note, targets=targets)


def _plan_rungs(plan: dict, p: dict, fired: dict) -> list[float]:
    """The owner's own targets, made usable as a ladder.

    His scenario carries the levels he wants out at. They are taken AS WRITTEN
    when they sit ahead of the entry and in order -- his plan, not a rescaled
    version of it -- and the engine's single target is used only when he gave
    none. Levels the market has already passed are dropped: a rung behind the
    entry is not a target, it is history.
    """
    d = 1 if p["direction"] == "long" else -1
    entry = float(p["entry"])
    ahead = []
    for lv in plan.get("targets") or []:
        try:
            lv = float(lv)
        except (TypeError, ValueError):
            continue
        if (lv - entry) * d > 0:
            ahead.append(lv)
    ahead.sort(key=lambda x: (x - entry) * d)
    if ahead:
        return ahead
    return [float(p["target"])] if p.get("target") is not None else []


def _in_profit(t) -> bool:
    """Is the trade past its entry, in its own direction?

    The cushion that licenses a second trade in the same direction: stacking on
    a position that has not moved would just double the same bet at the same
    price, which is exactly the risk this gate exists to stop.
    """
    d = 1 if t["direction"] == "long" else -1
    try:
        live = float(quote().get("mid") or 0)
    except Exception:  # noqa: BLE001
        return False
    return (live - t["entry"]) * d > 0


def _winning(t) -> bool:
    """Has the trade travelled half-way to its target?

    Past that the move is mature: a fresh entry only chases it, so one position
    is enough and a second same-direction trade is refused.
    """
    span = (t["target"] - t["entry"]) if t["target"] is not None else 0
    if not span:
        return False
    d = 1 if t["direction"] == "long" else -1
    try:
        live = float(quote().get("mid") or 0)
    except Exception:  # noqa: BLE001
        return False
    # Progress is signed; the goal is a distance, so compare against |span|.
    # (Against the signed span, a short at a small LOSS scored as winning.)
    return (live - t["entry"]) * d >= abs(span) * 0.5


def _why_taken(p: dict, m: dict | None = None) -> list[str]:
    """The WHY a trade is being taken -- the conditions that just came true, in
    the owner's language. This is the "ليش" he asked to hear before a trade: the
    same facts the gates checked, printed as the reason they passed.
    """
    m = m or read_market()
    r = m.get("rsis") or {}
    a = m.get("atrs") or {}
    side = "long" if p["direction"] == "long" else "short"
    fs = filter_status(side)
    rd = fs["readings"]
    out = []
    # 0. The basis: the level the entry EARNED, one of the two the owner allows.
    if p.get("basis"):
        lvl = num(p.get("basis_level")) if p.get("basis_level") else "—"
        if p["basis"] == "break":
            out.append(f"✅ أساس الدخول: كسر {lvl} بإغلاق {_basis_ar()}")
        else:
            out.append(f"✅ أساس الدخول: ارتداد لـ {lvl} ورفض")
    # 1. The trend: how many frames agree.
    agree = p.get("dn") if side == "short" else p.get("up")
    way = "هابط" if side == "short" else "صاعد"
    out.append(f"✅ الاتجاه {way} ({agree}/6 فريمات متفقين)")
    # 2. The 15m candle agreement.
    if TREND_FILTER_ON:
        out.append("✅ السعر متوافق مع شمعة 15د (مع الاتجاه)")
    # 3. The quality gate readings, printed as the numbers that passed.
    if FILTERS_ON:
        bits = []
        if rd.get("adx") is not None and "adx" in FILTER_GATES:
            bits.append(f"ADX {rd['adx']:.0f}")
        if rd.get("atr_pct") is not None and "atr" in FILTER_GATES:
            bits.append(f"ATR {rd['atr_pct']*100:.2f}%")
        if bits:
            out.append("✅ بوابة الجودة: " + " · ".join(bits))
    # 4. The no-chase check, printed as the reading that passed.
    if NOCHASE_ON and p.get("nochase_rsi") is not None:
        out.append(f"✅ ما بمشي ورا الحركة: RSI({p.get('nochase_tf', NOCHASE_TF)}) "
                   f"{p['nochase_rsi']:.0f}")
    # 5. The level the stop leans on.
    if p.get("rr"):
        out.append(f"✅ R:R {p['rr']:.2f} (فوق الحد الأدنى {MIN_RR})")
    return out


def _pre_trade_note(p: dict, m: dict | None = None) -> str:
    """The heads-up BEFORE a trade is taken: "هلق رح تتاخد صفقة، والسبب...".

    The owner asked to be told a trade is about to be taken and WHY, from the
    market's conditions -- not to find a trade already open. This is that
    message: the direction, the numbers, and the conditions that came true.
    """
    d = "بيع 🔴" if p["direction"] == "short" else "شراء 🟢"
    L = [f"🔎 <b>هلق رح تتاخد صفقة {d}</b> — {SYMBOL}", ""]
    L.append("<b>ليش؟ الشروط تحققت:</b>")
    L += ["  " + x for x in _why_taken(p, m)]
    L.append("")
    L += _plan_lines(p)
    note = _late_note("sell" if p["direction"] == "short" else "buy",
                      p.get("r15"))
    if note:
        L.append(f"\n⚠️ {note}")
    L.append("")
    L.append("<i>عم سجّلها هلّق — رح تابعها لحالي وأخبرك لما تنسكّر.</i>")
    return "\n".join(L)


def _open_card(p: dict, t=None) -> str:
    e = ("⚡ صفقة قوية" if p.get("strong") else "🎯 لقطت صفقة")
    head = f"{e} — {SYMBOL}" + (f"  ·  #{t['id']}" if t is not None else "")
    side = "sell" if p["direction"] == "short" else "buy"
    note = _late_note(side, p.get("r15"))
    tail = [f"\n⚠️ {note}"] if note else []
    return "\n".join([head] + _plan_lines(p) + tail +
                     ["", "<i>سجّلتها ورح تابعها لحالي.</i>"])


def _close_card(t) -> str:
    d = "شراء 🟢" if t["direction"] == "long" else "بيع 🔴"
    icon, verdict = {
        "target": ("🏁", "✅ <b>الهدف</b> — صفقة رابحة"),
        "stop": ("🛑", "❌ <b>الوقف</b> — صفقة خاسرة"),
        "manual": ("🔒", "🔒 <b>أُغلقت يدوياً</b>"),
    }.get(t["result"], ("⚪", f"⚪ <b>{t['result'] or 'مغلقة'}</b>"))
    m = _money(t)
    lines = [f"{icon} <b>انحسمت الصفقة #{t['id']}</b>",
             f"{d} — {verdict}",
             f"دخل {num(t['entry'])} · خرج {num(t['exit_price'])}"]
    if t["r_multiple"] is not None:
        lines.append(f"النتيجة {t['r_multiple']:+.2f}R")
    if m is not None:
        lines.append(f"{m:+,.2f}$ · رأس المال <b>{_equity_after(t):,.2f}$</b>")
    return "\n".join(lines)


def close_trade(tid: int, price: float | None = None,
                skip: tuple[str, ...] = ()) -> str:
    """Close an open trade by hand at the live price.

    The desk closes its own trades at the stop or the target; this is the
    owner's override -- the way to cut a doubled position. It is priced the
    desk's way (R against the planned risk) and recorded as 'manual', so the
    record never pretends a hand-close was a stop or a target.

    A closure is a fact the audience follows (they were told the trade opened),
    so it is ANNOUNCED from here rather than by whoever happened to trigger it.
    That is what made the panel silent: the Telegram button sent its own reply
    and the loop skipped manual closes to avoid a duplicate, so a close from the
    page reached nobody. `skip` names chats the caller is answering itself.
    """
    rows = [t for t in all_trades() if t["id"] == tid]
    if not rows:
        return f"ما في صفقة رقم #{tid}."
    t = rows[0]
    if t["status"] != "open":
        return f"الصفقة #{tid} مسكّرة أصلاً."
    if price is None:
        try:
            price = float(quote().get("mid") or 0)
        except Exception:  # noqa: BLE001
            price = 0.0
    if price <= 0:
        return "ما قدرت أقرأ السعر — جرّب كمان شوي."
    risk = _risk(t)
    d = 1 if t["direction"] == "long" else -1
    r = ((price - t["entry"]) * d / risk) if risk else None
    _settle(tid, "manual", price, r)
    row = next(x for x in all_trades() if x["id"] == tid)
    announce_close(row, skip)
    return _close_card(row)


def announce_close(t, skip: tuple[str, ...] = ()) -> int:
    """Tell everyone who follows the trades that `t` closed. Returns how many
    were reached.

    Silent when the desk has no Telegram client -- a test, or a read-only server
    that serves the map without polling. A missing client must not turn a close
    into an exception, and it must not pretend it announced anything.
    """
    tg = _DESK_TG
    if tg is None:
        return 0
    sent = 0
    try:
        allow = load_allow()
        for c in _public_chats(allow):
            if c in skip:
                continue
            if tg.send(c, _close_card(t), menu_reply_kb(c)):
                sent += 1
    except Exception as exc:  # noqa: BLE001 - a failed send must not undo a close
        print(f"close announce skipped: {type(exc).__name__}", flush=True)
    _note_event("close", f"انحسمت الصفقة #{t['id']}",
                _close_event_body(t), "/app?tab=trades")
    _push_doorbell()
    return sent


def _close_event_body(t) -> str:
    """The closure in the words the phone needs: what ended it and at what."""
    why = {"target": "✅ الهدف", "stop": "❌ الوقف",
           "manual": "🔒 إغلاق يدوي"}.get(t["result"], "مغلقة")
    d = "شراء 🟢" if t["direction"] == "long" else "بيع 🔴"
    parts = [f"{d} · {why}", f"خرج {num(t['exit_price'])}"]
    if t["r_multiple"] is not None:
        parts.append(f"{t['r_multiple']:+.2f}R")
    return " · ".join(parts)


def announce_amend(t, note: str) -> int:
    """Tell the audience a live trade's stop or target moved.

    They were told the trade opened, so a stop that moved to breakeven is news
    about a position they are following -- not bookkeeping they can be left out
    of.
    """
    tg = _DESK_TG
    if tg is None:
        return 0
    sent = 0
    try:
        allow = load_allow()
        for c in _public_chats(allow):
            if tg.send(c, note, menu_reply_kb(c)):
                sent += 1
    except Exception as exc:  # noqa: BLE001
        print(f"amend announce skipped: {type(exc).__name__}", flush=True)
    _note_event("amend", f"انعدّلت الصفقة #{t['id']}", note, "/app?tab=trades")
    _push_doorbell()
    return sent


def _close_id_or_hint(text: str) -> int | str:
    """The trade id in a close command, or a hint naming the open trades.

    The id may come from a typed command ("سكر 4") or a button ("close:4"), so
    it is read as the first number anywhere in the text. With one open trade
    the id may be omitted; with several it must be given, and the hint lists
    them so the owner can just send the number back.
    """
    m = re.search(r"\d+", text or "")
    if m:
        return int(m.group())
    op = open_trades()
    if not op:
        return "ما في صفقة مفتوحة لسكّرها."
    if len(op) == 1:
        return op[0]["id"]
    return ("في أكثر من صفقة مفتوحة — حدّد الرقم: "
            + " · ".join(f"#{t['id']}" for t in op))


def _no_second(p: dict, t, why: str) -> str:
    d = "شراء" if p["direction"] == "long" else "بيع"
    frm = "شراء 🟢" if t["direction"] == "long" else "بيع 🔴"
    tail = {
        "full": (f"بحمل <b>صفقة وحدة</b> بأي وقت — "
                 f"#{t['id']} {frm} لسا مفتوحة."),
        "weak": (f"الإشارة مو قوية كفاية للتانية (بدها 5/6) — "
                 f"#{t['id']} {frm} لسا مفتوحة."),
        "flat": (f"الأولى #{t['id']} {frm} لسا عند الدخول — "
                 "التانية بتضاعف نفس الرهان بنفس السعر."),
        "mature": (f"الأولى #{t['id']} {frm} مشت نص الطريق — "
                   "التانية بتلحق السعر بس."),
    }[why]
    rule = {
        "full": "قاعدة: صفقة وحدة بأي وقت — سكّر الأولى قبل ما تفتح تانية.",
        "weak": "قاعدة: التانية بدها إشارة قوية (5/6 فريمات).",
        "flat": "قاعدة: زد على رابح، مو على متعادل.",
        "mature": "قاعدة: زد على رابح، مو على سعر راح.",
    }[why]
    # A SECOND signal in the SAME direction is not a warning -- it is the
    # market still confirming the trade already open. State the two facts we
    # actually know: the direction is still confirmed (p vs t), and where the
    # first trade stands right now (measured, never assumed). No promise that
    # it reaches the target -- only the owner's own reading is allowed to say
    # "on track", and only as a status, not a guarantee.
    if p["direction"] == t["direction"]:
        if _winning(t):
            where = "مشت <b>نص الطريق عالهدف</b>"
        elif _in_profit(t):
            where = "لسا <b>رابحة</b> وعالطريق"
        else:
            where = "لسا <b>عند الدخول</b> (ما تحركت بعد)"
        return "\n".join([
            f"✅ <b>إشارة {d} تانية بنفس الاتجاه</b>",
            f"يعني الاتجاه لسا <b>صحيح</b> — وصفقتك الأولى #{t['id']} {frm} "
            f"{where}.",
            f"<i>ما فتحنا تانية — {rule}</i>"])
    return "\n".join([
        f"⚠️ <b>إشارة {d} جديدة</b> — بس {tail}",
        "🛑 <b>ما دخلنا.</b>",
        f"<i>{rule}</i>"])


def desk_is_silenced() -> bool:
    """The kill switch. DESK_AUTO=0 (or off/no/false) stops the desk from
    opening trades and narrating, without touching anything else -- the owner
    can silence the desk from the Render dashboard in seconds."""
    return os.environ.get("DESK_AUTO", "1").strip().lower() in \
        ("0", "off", "no", "false")


def alerts_are_off() -> bool:
    """The master switch: True means say NOTHING unprompted.

    Every watch in `desk_tick` runs ABOVE `desk_is_silenced()` on purpose (a
    level breaking is a fact, not a trade decision), so switching auto-trading
    off did not stop the chatter -- the owner had six switches to hunt through
    and still got the plan push from a separate loop. This is the one answer:
    the watches return nothing, the plan loop stands down, and the trade
    announcements are held. Typed commands and buttons still answer, because
    those are replies to the owner, not the bot talking to itself.
    """
    return not ALERTS_ON


def _load_daily() -> dict:
    if DAILY_PATH.exists():
        try:
            return json.loads(DAILY_PATH.read_text())
        except (ValueError, OSError):
            pass
    return {}


def _save_daily(st: dict) -> None:
    """Persist the daily state, but only when it actually CHANGED.

    `maybe_open_bell` and `maybe_daily_report` both run every desk tick and both
    re-save this file, so writing unconditionally bumped the mtime every couple
    of minutes while the content sat still. That made the file useless as a
    change signal: `backup_loop` watches mtimes, and adding this one would have
    uploaded a Telegram document every minute. Writing only on a real change
    keeps the mtime honest, so the backup can watch it (see backup_loop) and the
    bell's `bell_saw_closed` latch survives a container restart.
    """
    text = json.dumps(st)
    try:
        if DAILY_PATH.exists() and DAILY_PATH.read_text() == text:
            return
    except OSError:
        pass
    try:
        DAILY_PATH.write_text(text)
    except OSError:
        pass


def maybe_daily_report(tg: Telegram, allow: set[str]) -> None:
    """Send the day's record ONCE, at the market close the owner named.

    Triggered on the OBSERVED open->closed transition, not merely "the clock
    says evening": a weekend has no close to report, and a restart mid-evening
    must not resend a day already delivered. The state is persisted, so the
    transition survives a reboot."""
    st = _load_daily()
    try:
        is_open = market_open(quote())
    except Exception:  # noqa: BLE001 - a feed hiccup must not kill the tick
        return
    today = datetime.now(timezone(timedelta(hours=TZ_OFFSET_H))).date().isoformat()
    if is_open:
        if not st.get("was_open"):
            st["was_open"] = True
            _save_daily(st)
        return
    if st.get("was_open") and st.get("last_sent") != today:
        text = daily_report()
        for c in _public_chats(allow):
            tg.send(c, text, menu_reply_kb(c))
        st["was_open"] = False
        st["last_sent"] = today
        _save_daily(st)


def open_bell_due(was_open: bool, is_open: bool, today: str,
                  last_sent: str | None, saw_closed: bool = True) -> bool:
    """Is the open bell owed? Pure, so a test pins the rule with no clock.

    The bell rings on the OBSERVED closed->open transition, once per calendar
    day. Three things must all hold:

      * the market is open now,
      * it was closed the last time this bot looked,
      * and this bot actually SAW it closed (`saw_closed`).

    That last one is the Render case. A free container has no disk, so every
    restart begins with an empty daily.json -- and if the market happens to be
    open at that moment, "was closed" is unknowable. Without `saw_closed` the
    bell would ring again on every deploy, which is a weekend announcement
    arriving four times. A bell announces a transition the bot witnessed; a
    bot that just booted witnessed nothing.
    """
    return (is_open and not was_open and saw_closed
            and last_sent != today)


def open_bell_text(m: dict | None = None) -> str:
    """The message the bell rings with: where the market resumes, and the two
    levels that decide it.

    Deliberately a FACT card, not a plan: the desk's own gates decide trades,
    and a bell that also shouted "buy" would be a second decision engine. It
    names the price, the gap from Friday's close, and the nearest wall each
    way -- the same levels the map showed on Saturday, so the first thing the
    owner reads on Monday is a continuation, not a new story.
    """
    m = m or read_market()
    live = m["live"]
    q = m.get("q") or {}
    res, sup = _levels(live)
    # The title states what is TRUE, not what the caller hoped. The bell only
    # rings on an open market, so in production this reads "السوق فتح" -- but a
    # card that prints "the market opened" above "الحالة: مسكّر" is exactly the
    # self-contradiction this desk exists to refuse, and --selftest caught it.
    opened = market_open(q)
    lines = [f"🔔 <b>{'السوق فتح' if opened else 'قبل الافتتاح'}</b> — {SYMBOL}",
             ""]
    lines.append(f"السعر <b>{num(live)}</b>")
    prev = q.get("prevClose")
    if prev:
        try:
            d = live - float(prev)
            lines.append(f"عن إغلاق الجمعة: <b>{d:+,.2f}</b> "
                         f"({d / float(prev) * 100:+.2f}%)")
        except (TypeError, ValueError):
            pass
    state = "مفتوح ✅" if opened else "مسكّر ⛔"
    lines.append(f"الحالة: {state} · 🕒 "
                 f"{datetime.now(timezone(timedelta(hours=TZ_OFFSET_H))):%H:%M}")
    if res or sup:
        lines += ["", "<b>أقرب المستويات:</b>"]
        if res:
            lines.append(f"  🔺 مقاومة {num(res[0])} "
                         f"(+{num(res[0] - live)} نقطة)")
        if sup:
            lines.append(f"  🔻 دعم {num(sup[0])} "
                         f"(-{num(live - sup[0])} نقطة)")
    lines += ["", "<i>جرس الفتح: خريطة السوق، مو أمر دخول. "
                  "القرار للمحرّك وبواباته.</i>"]
    return "\n".join(lines)


def maybe_open_bell(tg: Telegram, allow: set[str]) -> None:
    """Ring the bell ONCE when the market resumes, then stay quiet.

    A weekend is 48 hours of silence, and the first thing the owner asked for
    after it was to know the moment the tape came back. The state rides
    `_load_daily` (the same persisted blob the close report uses), so a Render
    restart cannot replay the bell.

    `bell_was_open` is a SEPARATE flag from the close report's `was_open`, and
    deliberately so: maybe_daily_report sets `was_open` true every open cycle,
    so sharing it would leave the bell permanently thinking the market had been
    open and it would never ring. Two transitions, two flags, one file.

    `bell_saw_closed` is the honesty flag: it is set only when this bot has
    actually observed a CLOSED market. A freshly deployed container that finds
    the market already open has seen no transition, so it stays silent -- see
    open_bell_due for why that matters on a diskless host.

    It speaks to `_desk_chats`, not `_alert_chats`: the bell is the other end
    of the close report, and the owner asked for one rule at both ends of the
    session. Under OWNER_ONLY that means the owner alone.
    """
    st = _load_daily()
    try:
        is_open = market_open(quote())
    except Exception:  # noqa: BLE001 - a feed hiccup must not kill the tick
        return
    today = datetime.now(timezone(timedelta(hours=TZ_OFFSET_H))).date().isoformat()
    was_open = bool(st.get("bell_was_open"))
    if not is_open:
        if not st.get("bell_saw_closed"):
            st["bell_saw_closed"] = True
            _save_daily(st)
        if was_open:
            st["bell_was_open"] = False
            _save_daily(st)
        return
    if open_bell_due(was_open, is_open, today, st.get("bell_sent"),
                     bool(st.get("bell_saw_closed"))):
        try:
            text = open_bell_text()
        except Exception:  # noqa: BLE001 - the bell must not kill the tick
            text = None
        if text:
            ok = False
            for c in _desk_chats(allow):
                try:
                    # The RETURN matters: tg.send() answers False on a rejected
                    # message rather than raising, so "ok = True" here would
                    # ring a bell that never arrived -- and spend a minute
                    # rendering charts for a message he cannot see.
                    if tg.send(c, text, menu_reply_kb(c)):
                        ok = True
                except Exception:  # noqa: BLE001
                    continue
            if ok:
                st["bell_sent"] = today
                # The bell is the one moment the owner asked for the pictures
                # himself, so it carries them -- to the OWNER only, and only
                # after the text landed, so a chart failure never costs him the
                # bell. One flag guards both, so a restart cannot repeat either.
                charts_send(tg, _backup_chat())
    st["bell_was_open"] = True
    _save_daily(st)


def charts_send(tg: Telegram, chat, g: dict | None = None) -> int:
    """Send the owner the three pictures, and return how many landed.

    He asked for them by hand once ("جاهز بس يفتح السوق مشان تعملي متل هاد
    وتبعتلي ياه"), and the code that drew the first set was never kept -- so
    this is both the reply to that request and the thing that makes the next
    one unnecessary. Every number on the images is the engine's own: the levels
    are `_levels`/`_zones`, the trade is `plan_check`, the box is `box_read`.

    The renderer is imported HERE, not at module scope: it is only needed on
    the rare tick that sends charts, and a broken image module must never stop
    the desk from trading.

    A closed market still gets pictures 1 and 2 (the levels and the tape are
    real, they are just not moving); picture 3 needs a plan and is skipped when
    the engine refuses one -- the desk never draws a trade it would not take.
    """
    try:
        import chart_img
    except Exception as exc:  # noqa: BLE001 - a view must not break the desk
        print(f"charts skipped: {type(exc).__name__}", flush=True)
        return 0
    try:
        g = g or chart_img.gather()
        images = chart_img.build(g)
    except Exception as exc:  # noqa: BLE001
        print(f"charts failed: {type(exc).__name__}", flush=True)
        return 0
    sent = 0
    for im in images:
        try:
            sent += bool(tg.send_photo(chat, im["name"], im["png"],
                                       im["caption"]))
        except Exception:  # noqa: BLE001 - one bad picture must not stop the rest
            print(f"chart {im['name']} failed", flush=True)
    return sent


def maybe_daily_analysis(tg: Telegram, allow: set[str]) -> None:
    """Send the full daily read TWICE a day -- morning and evening -- each once.

    The owner asked for "تحليل يومي كل يوم للبدو يصير وليلي" (a daily analysis,
    morning and night). This is a FACT about the market, not a trade, so it runs
    before the silence switch like the day's record. Keyed on the calendar date
    AND the slot ("am"/"pm"), persisted, so a reboot mid-day neither repeats a
    slot nor loses the other. The hours are configurable (DESK_DAILY_AM_HOUR /
    DESK_DAILY_PM_HOUR, local) and each slot sends only within its hour window,
    so a restart hours later does not fire a stale "morning" read.

    Guarded end to end: a feed hiccup or a send failure never kills the tick.
    """
    st = _load_daily()
    now = datetime.now(timezone(timedelta(hours=TZ_OFFSET_H)))
    today = now.date().isoformat()
    sent = st.get("analysis_sent") or {}
    for slot, hour in (("am", DAILY_AM_HOUR), ("pm", DAILY_PM_HOUR)):
        if now.hour != hour or sent.get(slot) == today:
            continue
        try:
            text = daily_analysis()
        except Exception:  # noqa: BLE001 - a hiccup must not kill the tick
            continue
        ok = False
        for c in _public_chats(allow):
            try:
                tg.send(c, text, menu_reply_kb(c))
                ok = True
            except Exception:  # noqa: BLE001
                continue
        if ok:
            sent[slot] = today
            st["analysis_sent"] = sent
            _save_daily(st)


def support_watch(seen: dict) -> str | None:
    """The dedicated heads-up for the desk's watched support.

    Returns one message on a STATE CHANGE -- approaching, bounced away, or a
    confirmed break (a 15m close under the level) -- and None otherwise. The
    state lives in `seen` so the same fact is never repeated; a standing "you
    are near 4076" every two minutes is exactly the spam the desk must avoid.

    The watched level is LATCHED in seen['support_level']. That matters: the
    desk's nearest support is recomputed from live price, so the moment price
    drops under 4076 the "nearest support" silently becomes 4054 -- and a break
    of 4076 would never be seen. Latching keeps the alert aimed at the level the
    owner is actually watching until it resolves (bounce, or break + move on).
    """
    try:
        m = read_market()
        live = m["live"]
        res, sup = _levels(live)
        level = seen.get("support_level")
        if level is None:
            if not sup:
                return None
            level = sup[0]
            seen["support_level"] = level
        b = bars("15m", 60)
        closed = [x for x in b if not x.get("isOpen")]
        close = float((closed[-1] if closed else b[-1])["close"])
        prev = seen.get("support")

        if close < level - SUPPORT_BREAK_PTS:
            if prev != "broken":
                seen["support"] = "broken"
                return ("🚨 <b>كسر الدعم</b> — XAUUSD\n"
                        f"شمعة 15د أغلقت <b>{num(close)}</b> تحت الدعم "
                        f"<b>{num(level)}</b>.\nالسعر {num(live)} · "
                        "<i>الدعم انكسر — احتمال استمرار الهبوط. "
                        "لا تشتري هنا؛ استنى يرجع فوقه.</i>")
            # already reported: move the watch to the next support below
            if sup and sup[0] < level:
                seen["support_level"] = sup[0]
                seen["support"] = None
            return None

        if prev == "broken" and close > level:
            seen["support"] = "bounced"
            return ("✅ <b>رجع فوق الدعم</b> — XAUUSD\n"
                    f"إغلاق 15د <b>{num(close)}</b> فوق الدعم "
                    f"<b>{num(level)}</b>.\n<i>ارتداد محتمل — "
                    "راقب تأكيد الصعود.</i>")

        if abs(live - level) <= SUPPORT_NEAR_PTS:
            if prev != "near":
                seen["support"] = "near"
                return ("👀 <b>السعر قرب الدعم</b> — XAUUSD\n"
                        f"السعر <b>{num(live)}</b> · الدعم <b>{num(level)}</b> "
                        f"(باقي {live - level:+.1f} نقطة).\n"
                        "<i>لو ارتد من هنا = فرصة شراء. لو كسر بإغلاق = خطر.</i>")
            return None

        if live > level + SUPPORT_NEAR_PTS and prev == "near":
            seen["support"] = "far"
            return ("↗️ <b>ابتعاد عن الدعم</b> — XAUUSD\n"
                    f"السعر <b>{num(live)}</b> رجع فوق الدعم "
                    f"<b>{num(level)}</b>.\n<i>ارتداد ✅</i>")

        # price has moved well above a stale watch: aim at the nearest support
        if live > level + SUPPORT_NEAR_PTS * 4 and sup and sup[0] != level:
            seen["support_level"] = sup[0]
            seen["support"] = None
        return None
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None


def levels_watch(seen: dict) -> str | None:
    """Announce a crossing of a key level, and carry the trade it implies.

    Watches two sets: the FROZEN WATCH_LEVELS the owner pinned, and the nearest
    LIVE pivots from the desk's own _levels(), which travel with the price. The
    frozen set alone goes stale -- pinned when price sat near 4100, it holds no
    level near 4050 -- so the live set is what keeps the alert useful as the
    market moves.

    Live levels are LATCHED in seen['live_levels']: recomputing them from the
    new price each cycle would make a level that was just broken vanish (it is
    now on the other side), and its break would never be seen. A latched level
    is kept until price is far from it, then dropped.

    The side of every level is kept in seen['levels'] so a level that keeps
    holding never repeats, and a price hovering on a level does not flicker. The
    first call (and any newly added level) records its starting side silently.
    """
    try:
        live = float(read_market()["live"])
        raw_sides = seen.get("levels")
        first = raw_sides is None
        sides: dict[str, str] = dict(raw_sides) if raw_sides else {}
        # Latch the live pivots: add any new ones, keep the old until price is
        # far away, so a level's side transition is stable across cycles.
        tracked = seen.setdefault("live_levels", [])
        for lv in _live_levels(live):
            if all(abs(lv - x) > 0.5 for x in tracked):
                tracked.append(lv)
        tracked[:] = [lv for lv in tracked if abs(lv - live) <= LIVE_LEVEL_BAND]
        # support_watch (run just before this one) already narrates the desk's
        # own latched support with richer states (near / bounce / 15m break).
        # A level that lands on it would deliver the same break twice, so its
        # side is still tracked but its event is left to support_watch.
        latched = seen.get("support_level")
        watched = tuple(sorted(set(WATCH_LEVELS) | set(tracked)))
        crossed: list[tuple[float, str]] = []
        for lvl in watched:
            k = f"{lvl:.2f}"
            prev = sides.get(k, "above" if live > lvl else "below")
            if live >= lvl + LEVEL_BAND:
                now = "above"
            elif live <= lvl - LEVEL_BAND:
                now = "below"
            else:
                now = prev
            sides[k] = now
            if not first and now != prev:
                if latched is not None and abs(lvl - latched) <= SUPPORT_NEAR_PTS:
                    continue
                crossed.append((lvl, now))
        seen["levels"] = sides
        if not crossed:
            return None
        # Carry the trade for the ONE level that matters now (nearest the price)
        # and just name the others: a fast move can break several levels at once,
        # and three conflicting plans in one message is noise, not a signal.
        nearest = min(crossed, key=lambda c: abs(c[0] - live))
        msg = _level_cross_msg(nearest[0], nearest[1], live)
        others = [c for c in crossed if c[0] != nearest[0]]
        if others:
            names = "، ".join(num(l) for l, _ in sorted(others, reverse=True))
            msg += f"\n\n<i>كمان انكسرت: {names}</i>"
        return msg
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None


def _level_cross_msg(level: float, side: str, live: float) -> str:
    """The crossing alert, carrying the trade the desk's own rules would take.

    A bare "level broke" leaves the owner to work out entry, stop and target at
    the worst moment. _sized() prices the trade the desk would open on that
    break, so the alert says what to do -- and stays honest when the desk's own
    gate would refuse the trade (no conviction is invented).
    """
    direction = "long" if side == "above" else "short"
    try:
        p = _sized(live, direction, level)
        rr_ok = p["rr"] >= MIN_RR
    except Exception:  # noqa: BLE001 - the alert must still fire without sizing
        p, rr_ok = None, False
    if side == "above":
        head = ("🚀 <b>اختراق مستوى</b> — XAUUSD\n"
                f"السعر <b>{num(live)}</b> طلع فوق <b>{num(level)}</b>.")
    else:
        head = ("⚠️ <b>كسر مستوى</b> — XAUUSD\n"
                f"السعر <b>{num(live)}</b> نزل تحت <b>{num(level)}</b>.")
    if p is not None and rr_ok:
        arrow = "🟢 شراء" if direction == "long" else "🔴 بيع"
        return (head + "\n"
                f"{arrow} عند {num(live)}\n"
                f"  الوقف: {num(p['stop'])} · الهدف: {num(p['target'])}\n"
                f"  R:R ≈ {p['rr']:.2f} · مخاطرة ${p['risk_usd']:.0f}\n"
                "<i>راجع الفلتر والتأكيد قبل الدخول — التنبيه ليس أمراً.</i>")
    return (head + "\n"
            "<i>مستوى انكسر — راقب التأكيد قبل الدخول (الصفقة تحت عتبة R:R).</i>")


def _vol_verdict(b: list[dict], i: int) -> dict:
    """Was the bar that broke the level carried by real volume?

    The owner's own caveat, in his words: "إذا كسر بلا حجم، رح يكون فخ — بيكسر
    ويرتد فوراً لأنه ما في بائع وراه." So the alert must judge the volume, not
    just report it: a break on thin volume is named as suspect, with the reason
    (a break with no seller behind it has nothing to hold it).

    Measured against the MEDIAN of the preceding bars, not the mean: one news
    spike drags a mean far enough that every ordinary bar afterwards reads
    "thin", and the verdict would then be a constant.
    """
    vols = [float(x.get("tickVolume") or 0) for x in b[max(0, i - CONFIRM_VOL_LOOKBACK):i]]
    vols = [v for v in vols if v > 0]
    if not vols:
        return {"ok": None, "vol": None, "median": None, "mult": None}
    med = sorted(vols)[len(vols) // 2]
    vol = float(b[i].get("tickVolume") or 0)
    if med <= 0 or vol <= 0:
        return {"ok": None, "vol": vol or None, "median": med or None,
                "mult": None}
    mult = vol / med
    return {"ok": mult >= CONFIRM_VOL_MULT, "vol": vol, "median": med,
            "mult": mult}


def _confirm_msg(level: float, side: str, bar: dict, live: float,
                 vol: dict, air: float | None) -> str:
    """The confirmed-break card: the trade, the volume verdict, and the reason.

    Shape is the owner's own -- he sent the format he wants back: the condition
    that fired, entry, stop, target(s), R:R, then WHY the trade is worth taking
    and the caveat that would void it. Every number comes from `_sized()`, the
    same function the desk trades on, so the alert can never quote a trade the
    engine would refuse to size.
    """
    direction = "long" if side == "above" else "short"
    close = float(bar["close"])
    arrow = "🟢 شراء" if direction == "long" else "🔴 بيع"
    verb = "فوق" if side == "above" else "تحت"
    # Size from the CLOSE that confirmed the break -- that is the price the
    # evidence happened at, not a market print that has since drifted.
    try:
        p = _sized(close, direction, level)
    except Exception:  # noqa: BLE001 - the alert must fire even unsized
        p = None

    head = ("🟢 <b>شراء مؤكّد</b> — XAUUSD" if direction == "long"
            else "🔴 <b>بيع مؤكّد</b> — XAUUSD")
    lines = [
        head,
        (f"<b>الشرط تحقّق:</b> شمعة {CONFIRM_TF} سكّرت "
         f"<b>{num(close)}</b> {verb} <b>{num(level)}</b> "
         f"(الفرق {abs(close - level):.2f})"),
        "",
    ]
    if p is not None:
        lines += [
            f"{arrow}",
            f"  الدخول: <b>{num(p['entry'])}</b>",
            (f"  الوقف: <b>{num(p['stop'])}</b> "
             f"({p['risk_pts']:.0f} نقطة · −${p['risk_usd']:.0f})"),
            (f"  الهدف: <b>{num(p['target'])}</b> "
             f"({abs(p['target'] - p['entry']):.0f} نقطة · "
             f"+${p['gain_usd']:.0f})"),
            f"  R:R = <b>{p['rr']:.1f}</b>",
        ]
        # The ladder, when the market's own levels allow more than one rung --
        # the same `_target_ladder` every card reads, never a second copy.
        try:
            rungs = _target_ladder(direction, p["entry"], p["stop"],
                                   *_levels(live), p["gain_usd"])
        except Exception:  # noqa: BLE001
            rungs = []
        if rungs:
            extra = " · ".join(num(r["level"]) for r in rungs[1:])
            if extra:
                lines.append(f"  ثم: {extra}")
        if p["rr"] < MIN_RR:
            lines.append("  <i>⚠️ R:R تحت الحد — مو صفقة، بس تنبيه.</i>")
    lines.append("")

    # THE VOLUME VERDICT -- the owner's own caveat, answered.
    if vol.get("ok") is True:
        lines.append(f"📊 <b>الحجم: مؤكّد</b> — {vol['vol']:,.0f} "
                     f"= {vol['mult']:.1f}× المعدّل ({vol['median']:,.0f}). "
                     "في بائع/شاري ورا الحركة.")
    elif vol.get("ok") is False:
        lines.append(f"⚠️ <b>الحجم: ضعيف</b> — {vol['vol']:,.0f} "
                     f"= {vol['mult']:.1f}× المعدّل ({vol['median']:,.0f}). "
                     "<b>هاد الكسر ممكن يكون فخ</b> — كسر بلا حجم بيرتد "
                     "فوراً لأنه ما في حدا يمسكه.")
    else:
        lines.append("📊 <b>الحجم:</b> ما في قراءة — الكسر بلا تأكيد حجم.")

    # THE AIR POCKET: why this break can run. Only claimed when it is TRUE --
    # no level between here and the target means nothing to slow it.
    if air is not None and air >= 10:
        lines.append(f"💨 <b>فراغ هوائي:</b> ما في مستوى لـ<b>{air:.0f} نقطة</b> "
                     f"بعد الكسر — إذا كمّل، بيمشي بسرعة.")

    # The divergence tell, from the ONE producer the map also reads.
    div = _divergence_note("short" if direction == "short" else "long")
    if div:
        lines.append(div)

    lines.append("")
    lines.append("<i>هاد تنبيه إغلاق — مو أمر دخول. "
                 "الوقف إلزامي، والقرار إلك.</i>")
    return "\n".join(lines)


def confirm_watch(seen: dict) -> str | None:
    """Speak ONLY when a bar CLOSED past a level -- the owner's "المؤكّد بس".

    Why this exists: every other level watch speaks on an INTRABAR crossing
    (`levels_watch`) or on an APPROACH (`entry_watch`). Both are honest, and both
    are noise: price pierces a level, recovers, and the owner has been told to
    sell something that never happened. The one event that survives is a bar
    that CLOSED on the other side -- the same evidence `plan_check` reads, which
    is why this card and the plan can never disagree.

    State machine per level, in `seen['confirm']`:
      * the side is seeded on the first look and after every fire, so a restart
        (or a fresh level) never announces a break that happened before boot;
      * a level fires at most once per side per crossing -- price must return to
        the other side before it can speak again, so a chop cannot repeat;
      * levels are LATCHED from `_live_levels` and the sticky pool, so a level
        that the break itself moved to "the other side" is still watched.

    Returns None on any read error: a watch must never kill the loop.
    """
    if not CONFIRM_ONLY:
        return None
    try:
        m = read_market()
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None
    if not market_open(m["q"]):
        return None
    live = m["live"]
    if live <= 0:
        return None
    try:
        b = closed(bars(CONFIRM_TF, 300), CONFIRM_TF)
    except Exception:  # noqa: BLE001
        return None
    if len(b) < 3:
        return None
    last = b[-1]
    close = float(last["close"])

    # The levels worth watching: the desk's own live pivots (they travel with
    # price) plus the sticky pool it has already named, so a level the page
    # shows is never a level the alert has forgotten.
    try:
        levels = set(_live_levels(live))
    except Exception:  # noqa: BLE001
        levels = set()
    with suppress(Exception):
        pool = _sticky_load()
        levels |= {float(x) for k in ("lvls", "zones", "liq")
                   for x in (pool.get(k) or [])}
    if not levels:
        return None

    state: dict = seen.setdefault("confirm", {})
    fired: str | None = None
    for lvl in sorted(levels):
        k = f"{lvl:.2f}"
        prev = state.get(k)
        if close >= lvl + CONFIRM_EPS_PTS:
            now = "above"
        elif close <= lvl - CONFIRM_EPS_PTS:
            now = "below"
        else:
            continue                     # a graze is not a break: leave as-is
        if prev is None:
            state[k] = now               # first look: an observation, not news
            continue
        if now == prev:
            continue                     # same side: already spoken
        state[k] = now
        if fired is None:                # one card per cycle, the nearest break
            fired = k
            best = (lvl, now)
    if fired is None:
        return None
    level, side = best
    vol = _vol_verdict(b, len(b) - 1)
    # The air pocket ahead of the trade: the distance to the NEXT level in the
    # break's direction, from the same fresh levels the plan uses.
    air = None
    with suppress(Exception):
        res, sup = _levels(live)
        ahead = ([x for x in res if x > close] if side == "above"
                 else [x for x in sup if x < close])
        if ahead:
            air = abs(min(ahead, key=lambda x: abs(x - close)) - close)
        else:
            air = abs(live - close) + 40.0   # nothing named ahead: wide open
    return _confirm_msg(level, side, last, live, vol, air)


def _plan_msg(plan: dict, bar: dict, live: float, vol: dict) -> str:
    """The armed-plan card: the owner's own scenario, now that it has TRIGGERED.

    It quotes the plan's own words back (his label and confidence), then prices
    the trade with `_sized()` -- the same function the desk and the confirmed
    card use -- so this card cannot invent a trade the desk would refuse. The
    ladder comes from `_target_ladder`, and the plan's own target list is shown
    beside it as the owner wrote it, because those are HIS levels, not the
    engine's.
    """
    close = float(bar["close"])
    d = plan["direction"]
    arrow = "🟢 شراء" if d == "long" else "🔴 بيع"
    kind_txt = ("كسر بإغلاق" if plan["kind"] == "break"
                else "فيتل وارتجاع")
    head = f"🎯 <b>سيناريو مسلّح انطلق</b> — {SYMBOL}"
    if plan["label"]:
        head += f"\n<b>{esc(plan['label'])}</b>"
    lines = [
        head,
        (f"<b>الحدث:</b> {kind_txt} عند <b>{num(plan['level'])}</b> · "
         f"سكّرت {CONFIRM_TF} على <b>{num(close)}</b>"),
        "",
    ]
    try:
        p = _sized(close, d, plan["level"])
    except Exception:  # noqa: BLE001 - the alert must fire even unsized
        p = None
    if p is not None:
        lines += [
            f"{arrow}",
            f"  الدخول: <b>{num(p['entry'])}</b>",
            (f"  الوقف: <b>{num(p['stop'])}</b> "
             f"({p['risk_pts']:.0f} نقطة · −${p['risk_usd']:.0f})"),
            (f"  الهدف: <b>{num(p['target'])}</b> "
             f"({abs(p['target'] - p['entry']):.0f} نقطة · "
             f"+${p['gain_usd']:.0f})"),
            f"  R:R = <b>{p['rr']:.1f}</b>",
        ]
        if p["rr"] < MIN_RR:
            lines.append("  <i>⚠️ R:R تحت الحد — مو صفقة، بس تنبيه.</i>")
    if plan["targets"]:
        mine = " → ".join(num(t) for t in plan["targets"])
        lines.append(f"  🎯 أهدافك: <b>{mine}</b>")
    if plan.get("why"):
        lines += ["", f"💡 <b>ليش هالصفقة:</b>\n{esc(plan['why'])}"]
    lines.append("")
    if vol.get("ok") is True:
        lines.append(f"📊 <b>الحجم: مؤكّد</b> — {vol['vol']:,.0f} = "
                     f"{vol['mult']:.1f}× المعدّل.")
    elif vol.get("ok") is False:
        lines.append(f"⚠️ <b>الحجم: ضعيف</b> — {vol['vol']:,.0f} = "
                     f"{vol['mult']:.1f}× المعدّل. <b>ممكن يكون فخ.</b>")
    if plan["conf"] or plan["size"]:
        bits = []
        if plan["conf"]:
            bits.append(f"الثقة {plan['conf']}")
        if plan["size"]:
            bits.append(f"الحجم {plan['size']}")
        lines.append(" · ".join(bits))
    lines.append("")
    lines.append("<i>هاد تنبيه — مو أمر دخول. الوقف إلزامي، والقرار إلك.</i>")
    return "\n".join(lines)


def _plan_open_card(plan: dict, p: dict, row, vol: dict | None = None) -> str:
    """The card for an armed plan that was TAKEN, not merely triggered.

    It has to say the three things the owner asked to be true: which scenario
    fired, that the trade is in the book, and that the desk is now watching it.
    """
    d = plan["direction"]
    arrow = "🟢 شراء" if d == "long" else "🔴 بيع"
    kind_txt = "كسر بإغلاق" if plan["kind"] == "break" else "فيتل وارتجاع"
    head = (f"🎯 <b>سيناريوك انطلق — خدت الصفقة</b>"
            f"  ·  #{row['id']}")
    lines = [head]
    if plan["label"]:
        lines.append(f"<b>{esc(plan['label'])}</b>")
    lines += [
        f"<b>الحدث:</b> {kind_txt} عند <b>{num(plan['level'])}</b>",
        "",
        f"{arrow}",
        f"  الدخول: <b>{num(p['entry'])}</b>",
        (f"  الوقف: <b>{num(p['stop'])}</b> "
         f"({p['risk_pts']:.0f} نقطة · −${p['risk_usd']:.0f})"),
        (f"  الهدف: <b>{num(p['target'])}</b> "
         f"({abs(p['target'] - p['entry']):.0f} نقطة · "
         f"+${p['gain_usd']:.0f})"),
        f"  R:R = <b>{p['rr']:.1f}</b>",
    ]
    if plan["targets"]:
        lines.append("  🎯 أهدافك: <b>"
                     + " → ".join(num(t) for t in plan["targets"]) + "</b>")
    if plan.get("why"):
        lines += ["", f"💡 <b>ليش دخلت:</b>\n{esc(plan['why'])}"]
    # The ladder explained: a rung is a partial exit, not a second target to
    # pick from. Without this line the owner cannot tell what "3 أهداف" means
    # for his money -- and a ladder he does not understand is worse than none.
    if len(_plan_rungs(plan, p, {})) > 1:
        lines.append(f"  📐 <b>بطلع بكل هدف "
                     f"{100 // len(_plan_rungs(plan, p, {}))}%</b> "
                     f"من الصفقة — والوقف بينتقل لنقطة الدخول بعد أول هدف "
                     f"(<b>تأمين</b>): الباقي ما بيخسر.")
    if vol:
        if vol.get("ok") is True:
            lines.append(f"📊 <b>الحجم: مؤكّد</b> — {vol['vol']:,.0f} = "
                         f"{vol['mult']:.1f}× المعدّل.")
        elif vol.get("ok") is False:
            lines.append(f"⚠️ <b>الحجم: ضعيف</b> — {vol['vol']:,.0f} = "
                         f"{vol['mult']:.1f}× المعدّل. <b>ممكن يكون فخ.</b>")
    lines += ["", ("<i>سجّلتها بالقاعدة ورح تابعها لحالي — "
                    "بوصلك أول ما تنحسم.</i>")]
    return "\n".join(lines)


def _entry_drift(plan: dict, p: dict) -> str:
    """Say it out loud when the fill drifted past the risk the owner wrote.

    A break is entered at the close that proves it. If that close sits well past
    the level, the pinned stop -- an absolute price -- is further away than he
    planned, and the card would show a bigger dollar risk than he accepted with
    no explanation. He needs to know it is the FILL that moved, not the stop, so
    he can decide whether the trade is still worth taking. Silence here is how a
    $12 scenario quietly becomes a $17 one.
    """
    stop = plan.get("stop")
    if stop is None:
        return ""
    d = 1 if plan["direction"] == "long" else -1
    written = abs(float(stop) - float(plan["level"])) * POINT_VALUE
    actual = float(p.get("risk_usd") or 0)
    if actual <= written + 0.5:
        return ""
    drift = (float(p["entry"]) - float(plan["level"])) * d
    return (f"الدخول تأخّر {abs(drift):.1f} نقطة عن مستواك، فالخطر صار "
            f"${actual:.0f} بدل ${written:.0f} اللي كتبته.")


def _live_plan_card(plan: dict, p: dict, hit: dict, stage: str) -> str:
    """The card for a level crossed on the FORMING bar -- fast, and honest.

    `stage` is "fast" (the bar is still open) or "confirmed" (it closed). The two
    must never look alike: a live-bar read can repaint, so the fast card carries
    a verdict and a warning that the number can still move, while the confirmed
    card is the one a trade should be based on.

    The verdict answers the owner's question -- "is the break fake or real?" --
    with the only honest instrument available before the bar closes: how far the
    price has travelled past the level in ATRs. It is labelled as an early read,
    never as a confirmation.
    """
    d = plan["direction"]
    arrow = "🟢 شراء" if d == "long" else "🔴 بيع"
    kind_txt = "كسر" if plan["kind"] == "break" else "فيتل وارتجاع"
    if stage == "confirmed":
        head = "✅ <b>تأكّد — الشمعة سكّرت</b>"
    else:
        head = "⚡ <b>كسر سريع — الشمعة لسا عم تتشكّل</b>"
    lines = [head]
    if plan["label"]:
        lines.append(f"<b>{esc(plan['label'])}</b>")
    lines += ["", f"<b>الحدث:</b> {kind_txt} عند <b>{num(plan['level'])}</b>",
              f"<b>السعر:</b> <b>{num(hit['close'])}</b>"]
    if stage != "confirmed":
        v = hit.get("verdict")
        if v == "real":
            lines.append(f"📏 <b>الحكم: يبدو حقيقي</b> — {esc(hit.get('why') or '')}")
        elif v == "suspect":
            lines.append(f"⚠️ <b>الحكم: مشكوك فيه</b> — {esc(hit.get('why') or '')}")
        else:
            lines.append("📏 الحكم: ما في تقلّب كافي للحكم — انتبه")
        lines.append("")
        lines.append("⚠️ <i>لسا ما تأكّد: الشمعة الحيّة بتقدر ترجع. "
                     "هاد تنبيه سريع، مش إشارة دخول.</i>")
    else:
        lines.append("✅ <i>الشمعة سكّرت — هاد هو التأكيد اللي بتتداول عليه.</i>")
    rungs = _plan_rungs(plan, p, {})
    lines += ["", f"{arrow}",
              f"  الدخول: <b>{num(p['entry'])}</b>",
              (f"  الوقف: <b>{num(p['stop'])}</b> "
               f"({p['risk_pts']:.0f} نقطة · −${p['risk_usd']:.0f})")]
    if rungs:
        lines.append("  🎯 الأهداف:")
        for i, t in enumerate(rungs, 1):
            gain = (t - p["entry"]) * (1 if d == "long" else -1)
            rr = gain / p["risk_pts"] if p["risk_pts"] else 0
            lines.append(f"     {i}. <b>{num(t)}</b> ({gain:+.1f} نقطة · {rr:+.2f}R)")
    if plan.get("why"):
        lines += ["", f"<i>{esc(plan['why'])}</i>"]
    return "\n".join(lines)


def _plan_alert_card(plan: dict, p: dict, fired: dict, vol: dict | None = None) -> str:
    """The card for a scenario that TRIGGERED under alert-only mode.

    It is not a trade report -- nothing was opened. It has to hand the owner
    everything he needs to place the order himself: which scenario, the exact
    bar that proved it, entry, stop, the ladder, and the R of each rung. The
    numbers come from the same `_sized` the auto-take uses, so the card and the
    trade it replaces can never disagree.
    """
    d = plan["direction"]
    arrow = "🟢 شراء" if d == "long" else "🔴 بيع"
    kind_txt = "كسر بإغلاق" if plan["kind"] == "break" else "فيتل وارتجاع"
    bar = fired.get("bar") or {}
    lines = [f"🔔 <b>سيناريوك تحقّق شرطو — ما فتحت صفقة</b>"]
    if plan["label"]:
        lines.append(f"<b>{esc(plan['label'])}</b>")
    lines += [
        "",
        f"<b>الحدث:</b> {kind_txt} عند <b>{num(plan['level'])}</b>",
    ]
    if bar:
        lines.append(f"<b>الشمعة:</b> إغلاق <b>{num(bar['close'])}</b> "
                     f"(قمة {num(bar['high'])} · قاع {num(bar['low'])})")
    rungs = _plan_rungs(plan, p, fired)
    lines += [
        "",
        f"{arrow}",
        f"  الدخول: <b>{num(p['entry'])}</b>",
        (f"  الوقف: <b>{num(p['stop'])}</b> "
         f"({p['risk_pts']:.0f} نقطة · −${p['risk_usd']:.0f})"),
    ]
    drift = _entry_drift(plan, p)
    if drift:
        lines.append(f"  ⚠️ {drift}")
    if rungs:
        lines.append("  🎯 الأهداف:")
        for i, t in enumerate(rungs, 1):
            gain = (t - p["entry"]) * (1 if d == "long" else -1)
            rr = gain / p["risk_pts"] if p["risk_pts"] else 0
            lines.append(f"     {i}. <b>{num(t)}</b> "
                         f"({gain:+.1f} نقطة · {rr:+.2f}R)")
    if plan.get("why"):
        lines += ["", f"💡 <b>ليش هالسيناريو:</b>\n{esc(plan['why'])}"]
    if vol:
        if vol.get("ok") is True:
            lines.append(f"📊 <b>الحجم:</b> مؤكّد — {vol['vol']:,.0f} "
                         f"({vol['mult']:.1f}× المعدّل).")
        elif vol.get("ok") is False:
            lines.append(f"⚠️ <b>الحجم:</b> ضعيف — {vol['vol']:,.0f} "
                         f"({vol['mult']:.1f}× المعدّل). ممكن يكون فخ.")
    lines += ["", ("<i>القرار إلك: إذا بدك الصفقة، دخّلها بمنصتك "
                    "بالأرقام فوق. ما سجّلت شي بالقاعدة.</i>")]
    return "\n".join(lines)


def _plan_blocked_card(plan: dict, why: str, t=None) -> str:
    """The plan fired but the desk's own gate refused the trade.

    Said once, so the owner knows the scenario was SEEN and not silently
    dropped -- the failure mode that makes an armed plan untrustworthy.
    """
    d = "شراء" if plan["direction"] == "long" else "بيع"
    if why == "full":
        body = (f"في صفقة مفتوحة #{t['id']} — بحمل <b>صفقة وحدة</b> بأي وقت. "
                "سيناريو " + d + f" عند {num(plan['level'])} انطلق وما خدته.")
    else:
        body = (f"بعد صفقة سابقة لسا بستنّى — سيناريو {d} عند "
                f"{num(plan['level'])} انطلق وما خدته.")
    return (f"🎯 <b>سيناريوك انطلق — بس ما خدت الصفقة</b>\n{body}\n\n"
            "<i>القاعدة: صفقة وحدة بأي وقت. إذا بدك تاخدها، "
            "سكّر المفتوحة أول.</i>")


def _plan_entry_spent(plan: dict, close: float) -> bool:
    """Would quoting this close as the entry break the owner's pinned stop?

    Only a plan with a pinned `stop` can be harmed this way. `_sized` re-derives
    the stop from the entry and clamps the risk into the $8-12 window, so a
    stale break on an ordinary plan is a mediocre signal at a normal size. A
    PINNED stop is an absolute price: the further the quoted entry travels from
    the level, the larger the risk grows without the owner changing anything. A
    $12 stop read as $43 in the case that found this -- a 3.6x silent
    multiplication of the one number he chose.

    So the guard fires only when a pinned stop exists AND the close is already
    a full stop-distance past its level: at that point the "break" being read is
    not the bar that broke, it is the market long after. Rejects are untouched
    -- a reject needs a close back on the origin side, which a level the market
    left behind stops satisfying on its own.
    """
    if plan.get("kind") != "break" or plan.get("stop") is None:
        return False
    # Measured from the price the plan says confirms it. A pinned break names
    # its own gate (the band's far edge); reading the raw level would call a
    # break "spent" that has only just reached the gate.
    gate = plan.get("confirm")
    lvl = float(plan["level"] if gate is None else gate)
    d = 1 if plan["direction"] == "long" else -1
    past = (float(close) - lvl) * d
    if past <= 0:
        return False
    risk = abs(float(plan["stop"]) - lvl)
    return past > max(risk, PLAN_EPS_PTS)


def plans_watch(seen: dict) -> dict | None:
    """Speak when one of the owner's ARMED PLANS actually triggers.

    The owner's ask: he wrote four scenarios in the chat and did not want to sit
    and watch for them -- "مشان نفوت فيهن بس يتحققو". So each plan is watched
    the same way `confirm_watch` watches a level, with one difference: a plan
    carries its OWN direction and kind, because the owner already decided what
    the event means.

    `break`: a CONFIRM_TF bar CLOSED past the level, in the plan's direction.
    `reject`: a bar WICKED past the level and CLOSED back on the origin side.

    One-shot per plan, per approach: the latch is cleared once price returns to
    the origin side, so a level re-tested later speaks again. A restart does
    NOT replay an old break: `_plan_entry_spent` refuses a break whose close is
    already a full stop past the level, and latches it. Only the LAST CLOSED
    bar is read, so a break that happened while the desk was down looks exactly
    like a fresh one -- the price tells them apart, not the clock.

    Returns the fired plan with the bar that proved it, or None. The CALLER
    decides whether to take the trade: detection and execution are separate so
    the desk's gates (one position, day cap, rest) can refuse without the latch
    having already been spent.

    Returns None on any read error: a watch must never kill the loop.
    """
    plans = PLANS
    if not plans:
        return None
    try:
        m = read_market()
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None
    if not market_open(m["q"]):
        return None
    live = float(m["live"])
    if live <= 0:
        return None
    # Each plan names the frame its own close is read on. A pinned scenario is
    # confirmed on the hour when it is a BREAK and on the quarter when it is a
    # REJECT -- "إغلاق ساعة تحت الأرضية" and "إغلاق ربع ساعة فوقها" are two
    # different claims, and reading both on one frame would silently restate the
    # owner's condition as something easier. A plan with no `tf` keeps the
    # desk's own CONFIRM_TF, exactly as before.
    cache: dict = {}

    def frame(tf: str):
        if tf not in cache:
            try:
                cache[tf] = closed(bars(tf, 300), tf)
            except Exception:  # noqa: BLE001
                cache[tf] = []
        return cache[tf]

    fired: dict = seen.setdefault("plans", {})
    for plan in plans:
        b = frame(str(plan.get("tf") or CONFIRM_TF))
        if len(b) < 3:
            continue
        last = b[-1]
        close = float(last["close"])
        high = float(last["high"])
        low = float(last["low"])
        key = plan["id"]
        lvl = plan["level"]
        long_side = plan["direction"] == "long"
        # A pinned scenario names the BAND that counts as reaching it, and the
        # price a close must clear. Reading the band instead of the exact level
        # is what lets "لمس 3,640-3,644" be one scenario instead of four: the
        # owner drew a zone, and a wick to the top of it is a test of the floor.
        zone = plan.get("zone")
        lo = float(zone[0]) if zone else lvl
        hi = float(zone[1]) if zone else lvl
        conf = plan.get("confirm")
        if plan["kind"] == "break":
            # A close THROUGH the level, on the plan's own side. The confirm
            # price, when the plan names one, is the level the close must beat.
            gate = float(conf) if conf is not None else lvl
            through = (close >= gate + PLAN_EPS_PTS if long_side
                       else close <= gate - PLAN_EPS_PTS)
            back = (close <= gate - PLAN_EPS_PTS if long_side
                    else close >= gate + PLAN_EPS_PTS)
        else:
            # A WICK past the level and a close BACK on the origin side: a long
            # rejects a floor (wicks below, closes above); a short rejects a
            # ceiling (wicks above, closes below). The wick only has to reach
            # the NEAR edge of the band -- that is what touching a zone means.
            gate = float(conf) if conf is not None else lvl
            if zone:
                # A BAND: the wick only has to REACH the zone -- entering it is
                # what touching a floor means -- and the close has to come back
                # out past the far edge. Demanding `eps` beyond the near edge
                # would have required price to cross most of a 3.5-point band
                # before the rejection counted, which is not a rejection.
                touched = (low <= hi if long_side else high >= lo)
            else:
                touched = (low <= lvl - PLAN_EPS_PTS if long_side
                           else high >= lvl + PLAN_EPS_PTS)
            through = touched and (
                close >= gate + PLAN_EPS_PTS if long_side
                else close <= gate - PLAN_EPS_PTS)
            back = (close < lo if long_side else close > hi)
        if not through:
            if back:
                fired.pop(key, None)     # price left the level: re-arm
            continue
        if _plan_entry_spent(plan, close):
            # The break happened on an older bar and price kept going. Latch it
            # so this approach never speaks, but do NOT quote an entry the
            # market already left: a stale fill inflates the owner's pinned
            # stop to several times the risk he wrote.
            fired[key] = True
            continue
        if fired.get(key):
            continue                     # already spoken for this approach
        fired[key] = True
        return {"plan": plan, "bar": last, "live": live,
                "vol": _vol_verdict(b, len(b) - 1)}
    return None


LIVE_WATCH_S = float(os.environ.get("DESK_LIVE_WATCH_S", "20") or "20")
# How much of the break must be held for the FAST verdict to call it real.
# A break that only just cleared the level is the one that snaps back, so the
# live read asks for a margin before it uses the word "حقيقي".
LIVE_REAL_MULT = float(os.environ.get("DESK_LIVE_REAL_ATR", "0.35") or "0.35")

def _plan_hit(plan: dict, bar: dict, atr15: float | None) -> dict | None:
    """Does THIS bar -- closed or still forming -- prove the plan's event?

    `plans_watch` reads only the last CLOSED bar, which is why a break is
    announced at the frame boundary and not when it happens. This is the same
    test applied to the bar as it stands now, so the owner hears about it within
    one poll instead of up to fifteen minutes later.

    It is deliberately a SEPARATE, PURE function: detection on a live bar must
    never change what the closed-bar path decides, because that path is the one
    a trade is priced from. Two callers, one rule.

    Returns None when the bar does not prove the event, else a dict with the
    event and -- for a break -- an honest `verdict` on whether it looks real:

      {"kind", "close", "bar", "verdict", "why"}
      verdict: "real" | "suspect" | "unknown" (None for a reject)

    The verdict is a MEASUREMENT, never a prediction: how far past the level the
    bar has travelled, in 15m ATRs. A break barely through the level is the one
    that fails, so it is called suspect and the card says so instead of implying
    a confirmation the tape has not given.
    """
    lvl = plan["level"]
    long_side = plan["direction"] == "long"
    close = float(bar["close"])
    high = float(bar["high"])
    low = float(bar["low"])
    d = 1 if long_side else -1
    if plan["kind"] == "break":
        through = (close >= lvl + PLAN_EPS_PTS if long_side
                   else close <= lvl - PLAN_EPS_PTS)
        if not through:
            return None
        past = (close - lvl) * d
        verdict, why = "unknown", ""
        if atr15 and atr15 > 0:
            need = LIVE_REAL_MULT * atr15
            if past >= need:
                verdict = "real"
                why = f"تجاوز المستوى {past:.1f} نقطة ({past / atr15:.2f}× تقلّب 15د)"
            else:
                verdict = "suspect"
                why = (f"بس {past:.1f} نقطة تحت المستوى — أقل من "
                       f"{need:.1f} المطلوبة ({LIVE_REAL_MULT:.2f}× التقلّب)")
        return {"kind": "break", "close": close, "bar": bar,
                "verdict": verdict, "why": why}
    # reject: a wick past the level, closed back on the origin side
    through = (low <= lvl - PLAN_EPS_PTS if long_side
               else high >= lvl + PLAN_EPS_PTS) and (
        close >= lvl + PLAN_EPS_PTS if long_side
        else close <= lvl - PLAN_EPS_PTS)
    if not through:
        return None
    return {"kind": "reject", "close": close, "bar": bar,
            "verdict": None, "why": ""}


def _plan_sized(plan: dict, close: float) -> dict:
    """Price a fired plan, honouring a stop the owner pinned to his own thesis.

    A plan may carry `stop`. When it does, that price IS the stop: the scenario
    is only valid while the structure it bet on holds, so clamping it into the
    desk's $8-12 window would hand back a stop the thesis never named. Risk,
    target and R:R are then derived from the real distance, and the target is
    the plan's own first rung when it has one -- the owner's ladder, not the
    engine's default.

    Without `stop` this is exactly `_sized`, so every plan written before this
    existed keeps the numbers it always had.
    """
    stop = plan.get("stop")
    if stop is None:
        return _sized(close, plan["direction"], plan["level"])
    d = 1 if plan["direction"] == "long" else -1
    stop = float(stop)
    if (close - stop) * d <= 0:
        return _sized(close, plan["direction"], plan["level"])
    risk_pts = abs(close - stop) / POINT_VALUE
    risk_usd = risk_pts * POINT_VALUE
    rungs = _plan_rungs(plan, {"direction": plan["direction"], "entry": close}, {})
    tgt = rungs[0] if rungs else close + d * risk_pts * POINT_VALUE * TARGET_RR
    gain_usd = abs(tgt - close)
    return {"direction": plan["direction"], "entry": close, "stop": stop,
            "target": tgt, "rr": gain_usd / risk_usd if risk_usd else 0.0,
            "risk_usd": risk_usd, "risk_pts": risk_pts,
            "gain_usd": gain_usd, "stop_from_level": True}


def _take_plan(tg: Telegram, allow: set[str], fired: dict) -> None:
    """Act on a triggered armed plan: alert the owner, or take the trade.

    Under PLANS_ALERT_ONLY (the owner's current choice) it ANNOUNCES the
    scenario with its entry, stop and ladder and stops there -- he places the
    order himself. Otherwise it takes the trade as before.

    The owner asked for the scenario to BECOME a trade: "بياخد صفقة منو
    وبسجلها وبراقبها". It is written with `add_trade` (so `grade()` settles it
    and `trade_watch` narrates it like any other) and priced by `_sized`.

    The gates are the SAME ones the engine obeys -- one position at a time and
    the day cap -- because an armed plan is a decision about WHEN to enter, not
    a licence to hold four positions at once. It does NOT pass the engine's
    trend/chase filters: scenario 2 is a counter-trend reversal on purpose, and
    running it through a filter built to reject exactly that would silently
    disarm the owner's own plan.
    """
    plan = fired["plan"]
    close = float(fired["bar"]["close"])
    p = _plan_sized(plan, close)
    p["up"], p["dn"] = 0, 0
    p["strong"] = False
    p["r15"] = None
    if PLANS_ALERT_ONLY:
        # The owner takes it himself. Same numbers, no position, no journal row.
        for c in _desk_chats(allow):
            tg.send(c, _plan_alert_card(plan, p, fired, fired.get("vol")),
                    menu_reply_kb(c))
        return
    op = open_trades()
    if len(op) >= MAX_OPEN:
        for c in _desk_chats(allow):
            tg.send(c, _plan_blocked_card(plan, "full", op[0]),
                    menu_reply_kb(c))
        return
    tid = _write_plan(p, note=f"plan:{plan['id']}",
                      targets=_plan_rungs(plan, p, fired))
    row = next(x for x in all_trades() if x["id"] == tid)
    for c in _public_chats(allow):
        tg.send(c, _plan_open_card(plan, p, row, fired.get("vol")), menu_reply_kb(c))


def _live_scan(tg: Telegram, allow: set[str], seen: dict) -> int:
    """One fast pass over the armed plans, reading the bar AS IT IS NOW.

    The owner's ask, in his words: "يضل مراقب الشمعات بشكل لحظي مشان بس تحقق
    شرط يخبرني فورا مو يطول" -- watch the candles live, and speak the moment a
    condition is met instead of after the frame closes.

    Two events, and they are deliberately different:

      fast      -- the forming bar proves the event. Sent once per approach,
                   marked as provisional with a verdict, because a live bar can
                   repaint.
      confirmed -- the same bar CLOSED proving it. Sent once, and it is the
                   only one a trade should be based on.

    The latch is `seen["live"]`, keyed per plan and per stage, and cleared when
    price returns to the origin side -- so a level re-tested tomorrow speaks
    again, while a level crossed once never spams. `plans_watch` keeps its own
    latch and its own (closed-bar) truth: this function never writes to it, so
    the trade path can never be moved by a live read.

    Returns the number of messages sent (0 when nothing happened), so a test can
    assert on it without a network.
    """
    plans = PLANS
    if not plans:
        return 0
    # NOT read_market(): that reads all six frames to build a trend, and this
    # watch needs one price and one candle frame. Six frames every 20 seconds
    # would be 18 requests a minute against a free feed for information it
    # throws away -- and the rate limit it burns is the desk's own.
    try:
        q = quote()
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return 0
    if not market_open(q):
        return 0
    live = float(q.get("mid") or q.get("last") or 0)
    try:
        b = bars(CONFIRM_TF, 300)
    except Exception:  # noqa: BLE001
        return 0
    if len(b) < 3:
        return 0
    last = b[-1]
    if live <= 0:
        return 0
    atr15 = None
    try:
        atr15 = atr(closed(b, CONFIRM_TF))
    except Exception:  # noqa: BLE001
        atr15 = None
    forming = bool(last.get("isOpen"))
    latched: dict = seen.setdefault("live", {})
    sent = 0
    for plan in plans:
        key = plan["id"]
        lvl = plan["level"]
        long_side = plan["direction"] == "long"
        back = (live <= lvl - PLAN_EPS_PTS if long_side
                else live >= lvl + PLAN_EPS_PTS)
        hit = _plan_hit(plan, last, atr15)
        if hit is None:
            if back:
                latched.pop(f"{key}:fast", None)
                latched.pop(f"{key}:conf", None)
            continue
        if _plan_entry_spent(plan, float(hit["close"])):
            continue                     # the market already left this level
        stage = "fast" if forming else "confirmed"
        lkey = f"{key}:{'fast' if forming else 'conf'}"
        if latched.get(lkey):
            continue
        latched[lkey] = True
        p = _plan_sized(plan, float(hit["close"]))
        p["up"], p["dn"] = 0, 0
        p["strong"] = False
        p["r15"] = None
        card = _live_plan_card(plan, p, hit, stage)
        for c in _desk_chats(allow):
            tg.send(c, card, menu_reply_kb(c))
            sent += 1
    return sent


def live_watch_loop(tg: Telegram, allow: set[str],
                    stop: threading.Event | None = None,
                    every_s: float | None = None) -> None:
    """Poll the armed plans every few seconds so a trigger is heard at once.

    Kept OUT of `desk_loop` on purpose: the desk cycle is a two-minute decision
    loop that also settles trades and narrates the book, and putting a 20-second
    read inside it would either slow the decision or make the desk read the tape
    six times per cycle for nothing. One job per thread.

    The interval is bounded below at 10s: every pass costs one quote read and at
    most one candle read (the candles are cached for a few seconds), and the
    free quote feed is not a firehose. A tighter loop would not see a new price
    -- it would only see the same one and spend the rate limit that the desk
    itself needs.
    """
    step = float(every_s if every_s is not None else LIVE_WATCH_S)
    step = max(10.0, step)
    seen: dict = {}
    while not (stop and stop.is_set()):
        try:
            _live_scan(tg, allow, seen)
        except Exception as exc:  # noqa: BLE001 - the watch must not die
            print("live_watch:", exc, flush=True)
        if stop is not None:
            stop.wait(step)
        else:
            time.sleep(step)


def _plan_status(plan: dict, live: float, res: list[float],
                 sup: list[float], atr_1h: float | None) -> dict:
    """Is this armed plan still worth watching? Pure, so a test pins the rule.

    The owner asked for the scenarios to keep themselves current. The honest
    version of that is not "move them every hour" -- it is to say WHICH ones have
    been overtaken by the tape, because a plan pointing at a level the market
    left behind yesterday is a promise that can never pay.

    Three states, each earned by a measurable test -- never by a feeling:

      fired  -- price is already past the level in the plan's direction. The
                event this plan waited for has HAPPENED; watching it again can
                only fire on a stale approach. This is the one that must speak.
      stale  -- the level is further than STALE_ATR from the price. Not wrong,
                just no longer about this market; the desk cannot reach it in a
                session, so it is a note, not a scenario.
      active -- everything else. Leave it alone.

    A missing ATR or missing levels returns "active": a data gap must never be
    the reason the desk rewrites the owner's own scenario.
    """
    lvl = float(plan["level"])
    long_side = plan["direction"] == "long"
    eps = PLAN_EPS_PTS
    # A pinned scenario is a BAND with its own gate: "the floor gives way" is
    # not fired just because price is a few points under the top of the band,
    # and "the ceiling holds" is not fired while price is still sitting on it.
    # Reading the raw level called both fired the moment price drifted inside
    # the zone -- so a scenario would be reported spent before it ever spoke.
    zone = plan.get("zone")
    conf = plan.get("confirm")
    gate = float(conf) if conf is not None else lvl
    if plan["kind"] == "break":
        if (live >= gate + eps) if long_side else (live <= gate - eps):
            return {"state": "fired", "why": "السعر تجاوز المستوى — الحدث صار"}
    elif zone:
        lo, hi = float(zone[0]), float(zone[1])
        if (live < lo - eps) if long_side else (live > hi + eps):
            return {"state": "fired", "why": "السعر عبر المستوى — الارتداد صار"}
    elif (live < lvl - eps) if long_side else (live > lvl + eps):
        return {"state": "fired", "why": "السعر عبر المستوى — الارتداد صار"}
    if (isinstance(atr_1h, (int, float)) and atr_1h > 0
            and abs(lvl - live) / atr_1h > STALE_ATR):
        return {"state": "stale",
                "why": f"بعيد {abs(lvl - live) / atr_1h:.1f}× تقلّب الساعة"}
    return {"state": "active", "why": ""}


def plan_statuses(m: dict | None = None) -> list[dict]:
    """Every armed plan with its status and the level that would replace it.

    The replacement is the NEAREST live level on the correct side of price for
    the plan's direction and kind -- a break-long watches the resistance above,
    a reject-long watches the support below. It is a PROPOSAL: nothing here
    writes. `refresh_plans()` is the only writer, and it announces every move.
    """
    if not PLANS:
        return []
    m = m or read_market()
    live = m.get("live") or 0
    if live <= 0:
        return []
    res, sup = _levels(live)
    atr_1h = (m.get("atrs") or {}).get("1h")
    out: list[dict] = []
    for plan in PLANS:
        st = _plan_status(plan, live, res, sup, atr_1h)
        # Which side the replacement should come from. A break-long is waiting
        # for a ceiling to give way; a reject-long is waiting for a floor to
        # hold. So the kind decides the side, not the direction alone.
        long_side = plan["direction"] == "long"
        want_above = (plan["kind"] == "break") == long_side
        pool = res if want_above else sup
        near = min(pool, key=lambda x: abs(x - live)) if pool else None
        out.append({"plan": plan, **st, "live": live, "suggest": near,
                    "suggest_dist": round(abs(near - live), 1) if near else None})
    return out


def _retitle(label: str, old: float, new: float) -> str:
    """Rewrite the price a plan's label names, so the title cannot lie.

    The owner writes his labels with the level in them ("كسر قاع اليوم
    3,671.12 بإغلاق"). When `refresh_plans` moves the level, that price becomes
    a description of a scenario that no longer exists -- the card would name
    3,671.12 while watching 3,645.45, and he would place the order the title
    told him to. Only a price matching the OLD level is replaced: any other
    number in the label (a target, a second level) is his and is left alone.
    """
    if not label:
        return label
    for form in (f"{old:,.2f}", f"{old:.2f}", f"{old:,.1f}", f"{old:.0f}"):
        if form in label:
            return label.replace(form, f"{new:,.2f}")
    return label


def _plan_taken_by(plan: dict, others: list[dict], level: float,
                   eps: float | None = None) -> dict | None:
    """Is another plan already betting the OTHER way at this price?

    A break that refreshes onto the support a reject-long is waiting to buy
    turns one desk into two opposing orders at the same number: price falls,
    and the owner is told to sell AND buy within a point of each other. Neither
    is wrong on its own -- the desk has simply run out of distinct scenarios,
    and the honest move is to leave the plan where it is rather than manufacture
    a conflict.

    The tolerance is `PLAN_EPS_PTS`, the same few points that separate "closed
    through the level" from "closed at it". Live case that found this: B at
    3,645.45 against C at 3,646.91 -- 1.46 points, well inside it.
    """
    eps = PLAN_EPS_PTS if eps is None else eps
    for o in others:
        if o["id"] == plan["id"]:
            continue
        if o["direction"] == plan["direction"]:
            continue
        if abs(float(o["level"]) - float(level)) <= eps:
            return o
    return None


def _ladder_survives(plan: dict, level: float) -> bool:
    """Would the owner's own ladder still make sense from this new level?

    A plan's targets are prices, but they mean DISTANCES from the level he
    wrote them against: "break 3,671.12, out at 3,661.25 / 3,646.91 / 3,632.00".
    Move the level to 3,645.45 and two of those rungs are suddenly BEHIND the
    entry -- the ladder he built is gone, and `_plan_rungs` silently drops them,
    leaving one rung at 1.13R against a desk floor of 1.5R.

    Shifting the targets by the same delta is not a fix either: it invents
    prices he never named. A scenario whose ladder the move destroys is not a
    scenario any more, and the honest answer is to say so rather than re-point
    it into something he did not write.
    """
    d = 1 if plan["direction"] == "long" else -1
    targets = [t for t in (plan.get("targets") or []) if t is not None]
    if not targets:
        return True      # nothing to destroy: the engine's target applies
    ahead = []
    for t in targets:
        try:
            t = float(t)
        except (TypeError, ValueError):
            continue
        if (t - level) * d > 0:
            ahead.append(t)
    if not ahead:
        return False
    stop = plan.get("stop")
    if stop is None:
        return True
    risk = abs(float(stop) - level)
    if risk <= 0:
        return False
    best = max(abs(t - level) for t in ahead)
    return best / risk >= MIN_RR


def _vol_node_pct(b: list[dict], level: float, tol: float,
                  bins: int = 60) -> float:
    """What share of the window's volume traded at `level` (within `tol`).

    A price where the market did a lot of business is a price it cares about:
    that is the one measurement in this file that says "people traded here"
    rather than "the line touches here". Built from the same 1h frame the
    levels come from, so the two never disagree about the window.
    """
    if not b:
        return 0.0
    lo = min(x["low"] for x in b)
    hi = max(x["high"] for x in b)
    if hi <= lo:
        return 0.0
    step = (hi - lo) / bins
    prof: dict[int, float] = {}
    for x in b:
        mid = (x["high"] + x["low"] + x["close"]) / 3.0
        i = int((mid - lo) / step)
        prof[i] = prof.get(i, 0.0) + float(x.get("tickVolume") or 0)
    total = sum(prof.values())
    if total <= 0:
        return 0.0
    span = max(1, round(tol / step))
    centre = int((level - lo) / step)
    got = sum(prof.get(i, 0.0) for i in range(centre - span, centre + span + 1))
    return 100.0 * got / total


def _level_score(level: float, b: list[dict], tol: float,
                 emas: list[float | None]) -> dict:
    """How strong is this price? One number, from four honest measurements.

    The owner's own standard, which he stated as the reason he wanted a table at
    all: "المستوى ما بيصير قوي إلا بـ3 لمسات + حجم + التقاء متوسطات". So the
    score is exactly those, plus how far the level sits from the live price in
    ATRs -- a level the price is already sitting on is not a scenario, it is the
    present.

    Every term is capped, so no single reading can carry a level on its own: a
    hundred touches on a dead price still cannot outscore a confluence.

    Returns {"score", "touches", "vol_pct", "emas", "atr_dist"} -- the parts are
    kept because the CARD must explain the number, never just assert it.
    """
    touches = _touches(level, b, tol)
    vol_pct = _vol_node_pct(b, level, tol)
    near = [e for e in emas if e is not None and abs(e - level) <= tol]
    atr_1h = atr(b)
    dist = (abs(level - b[-1]["close"]) / atr_1h) if atr_1h else None
    score = (min(touches, 8) * 1.5 + min(vol_pct, 6.0) * 1.2 + len(near) * 2.0)
    return {"score": round(score, 1), "touches": touches,
            "vol_pct": round(vol_pct, 2), "emas": len(near),
            "atr_dist": dist}


def _auto_plan_for(level: float, kind: str, direction: str,
                   b: list[dict], res: list[float], sup: list[float],
                   tol: float, atr15: float | None = None) -> dict | None:
    """Turn ONE strong level into a scenario, or refuse and say nothing.

    THE STOP. The first version put the stop on the next structural level, and
    that rule produced nothing usable: in a market where levels cluster, the next
    level is either 6 points away (inside one candle) or 28 (four times the
    owner's money window). Neither is a stop. So the rule is the one a breakout
    trader actually uses: the idea is WRONG when price comes back THROUGH the
    level, so the stop sits just beyond it by a buffer that clears the noise.

      buffer = max(1.0 x ATR(15m), MIN_RISK)   -- never inside one candle
      capped at MAX_RISK                       -- never more than he will pay

    A structural level is used instead when one happens to sit inside that same
    band, because then the stop is both meaningful AND affordable. Otherwise the
    buffer stands: "the breakout failed" is a complete reason on its own.

    The ladder comes from `_target_ladder`, the same producer every card reads,
    so a generated scenario and a hand-written one are priced identically.

    Returns None when the geometry does not earn a trade: the volatility is too
    wide for the money window at all, or the ladder cannot clear MIN_RR. A
    scenario that cannot clear it is not a scenario -- it is a coin flip with a
    label, and arming it would train the owner to ignore the desk.
    """
    d = 1 if direction == "long" else -1
    noise = 1.0 * (atr15 or 0.0)
    buffer = max(noise, AUTO_PLANS_MIN_RISK)
    if buffer > AUTO_PLANS_MAX_RISK:
        # The market's own noise exceeds what he is willing to risk: every stop
        # that could survive would break his rule. Say nothing rather than hand
        # him a scenario he must refuse.
        return None
    # Structural candidates on the LOSING side, inside the affordable band.
    if direction == "long":
        struct = sorted((x for x in sup if x < level), key=lambda x: level - x)
    else:
        struct = sorted((x for x in res if x > level), key=lambda x: x - level)
    risk = buffer
    for s in struct:
        dist = abs(s - level)
        if buffer <= dist <= AUTO_PLANS_MAX_RISK:
            risk = dist
            break
    stop = level - d * risk
    first_gain = risk * POINT_VALUE * TARGET_RR
    rungs = _target_ladder(direction, level, stop, res, sup, first_gain)
    # A generated ladder is CAPPED at a reachable R. `_target_ladder` is built
    # for a card that shows the upside plan, and it will happily run to $70 of
    # upside against an $8 risk -- an 8R "target" that is really just the last
    # level on the chart. A scenario is only worth arming if its FIRST rungs are
    # reachable, so the ladder is trimmed to AUTO_PLANS_MAX_R, and rung 1 (the
    # graded target, risk x TARGET_RR) always survives.
    keep: list[dict] = []
    for r in rungs:
        rr = abs(r["level"] - level) / risk
        if rr <= AUTO_PLANS_MAX_R or not keep:
            keep.append(r)
        else:
            break
    rungs = keep
    targets = [round(r["level"], 2) for r in rungs] if rungs else []
    if not targets:
        return None
    best = max(abs(t - level) for t in targets)
    if best / risk < MIN_RR:
        return None                       # the ladder cannot pay for the risk
    return {
        "id": f"{AUTO_ID_PREFIX}{kind}-{direction}-{round(level, 2)}",
        "kind": kind, "level": round(level, 2), "direction": direction,
        "targets": targets, "stop": round(stop, 2),
        "label": f"{'كسر' if kind == 'break' else 'ارتداد'} "
                 f"{'فوق' if direction == 'long' else 'تحت'} {num(level)}",
        "conf": "", "size": "",
        "why": "",                        # filled by the caller, which has the score
        "auto": True, "src": "levels",
    }


def _playbook_plan(row: dict, level: float, kind: str) -> dict | None:
    """One section-11 row as an armed scenario, or None when it cannot be armed.

    The row already carries everything a plan needs -- the level it fires at,
    the side, the playbook's own stop, and its ladder -- so nothing is re-derived
    here: the scenario the desk watches and the line the owner reads are the same
    trade. `stop` rides along so the playbook's thesis stop survives the trip
    through `save_plans`/`_parse_plans`, which keep that field.
    """
    direction = row.get("direction")
    if direction not in ("long", "short"):
        return None
    d = 1 if direction == "long" else -1
    entry = float(row.get("entry") or level)
    rungs = [float(r["level"]) for r in (row.get("ladder") or [])
             if r.get("level") is not None]
    if not rungs and row.get("target") is not None:
        rungs = [float(row["target"])]
    # A rung behind the entry is history, not a target -- the same rule
    # `_plan_rungs` applies when the scenario fires.
    ahead = sorted((r for r in rungs if (r - entry) * d > 0),
                   key=lambda x: (x - entry) * d)
    if not ahead:
        return None
    why = list(row.get("why") or [])[:2]
    conds = list(row.get("conditions") or [])
    if conds:
        why.append(f"الشرط: {conds[0]}")
    out = {
        "id": f"{AUTO_ID_PREFIX}{kind}-{direction}-{round(level, 2)}",
        "kind": kind, "level": round(level, 2), "direction": direction,
        "targets": [round(x, 2) for x in ahead],
        "label": (f"{'كسر' if kind == 'break' else 'ارتداد'} "
                  f"{'فوق' if direction == 'long' else 'تحت'} {num(level)}"),
        "conf": str(row.get("grade") or ""), "size": "",
        "why": " · ".join(why), "auto": True, "src": "playbook",
    }
    if row.get("stop") is not None:
        out["stop"] = round(float(row["stop"]), 2)
    return out


def playbook_plans(m: dict | None = None, keep: int | None = None) -> list[dict]:
    """Arm the section-11 playbook -- and nothing else.

    The owner's final word: the daily analysis's playbook is the ONE source of
    scenarios and trades, "وحط السبب والشرط". So this generator invents no level
    and scores none: it reads the SAME rows the report prints (`map_analysis`),
    so the scenario the desk watches and the line the owner reads cannot
    disagree -- the rule the map already follows for zones.

    A row is armable only when it names a LEVEL EVENT: `basis` plus a
    `basis_kind` of break or reject. A "market" row ("بالسعر الحالي") is skipped
    on purpose -- `plans_watch` fires on a bar closing through a LEVEL, so a
    scenario with no level would either fire instantly or never.

    The grade gate is the playbook's OWN verdict: only A and B arm. A C row is a
    setup with the frames against it; section 11 still PRINTS it with its
    condition, because that is information, but arming it is how a desk starts
    trading against its own read.

    Every refusal the level generator learned still applies, because they are
    properties of a PLAN and not of its source: one scenario per zone, never two
    opposing bets at one price, never inside the owner's own zone, and the cap.
    Returns [] on any read failure -- a generator must never kill the desk.
    """
    if not AUTO_PLANS:
        return []
    try:
        m = m or read_market()
    except Exception:  # noqa: BLE001 - a generator must never kill the desk
        return []
    live = float((m or {}).get("live") or 0)
    if live <= 0:
        return []
    try:
        res, sup = _levels(live)
    except Exception:  # noqa: BLE001 - a generator must never kill the desk
        return []
    p = None
    with suppress(Exception):
        p = plan(m)
    adx_v = None
    atr15 = None
    with suppress(Exception):
        b15 = closed(bars(CONFIRM_TF, 300), CONFIRM_TF)
        adx_v = adx_series(b15)[-1] if b15 else None
        atr15 = atr(b15)
    a = None
    with suppress(Exception):
        a = map_analysis(m, live, res, sup, p, adx_v)
    if not a:
        return []
    tol = 1.0
    with suppress(Exception):
        tol = max(1.0, (atr(bars("1h", 300)) or 1.0) * 0.25)
    conflict_tol = max(PLAN_EPS_PTS, tol, atr15 or 0.0)
    cap = AUTO_PLANS_MAX if keep is None else keep
    taken = [float(x["level"]) for x in PLANS if not _is_auto(x)]

    out: list[dict] = []
    for row in list(a.get("sell") or []) + list(a.get("buy") or []):
        if len(out) >= cap:
            break
        level, kind = row.get("basis"), row.get("basis_kind")
        if level is None or kind not in ("break", "reject"):
            continue
        level = float(level)
        if row.get("grade") not in PLAYBOOK_GRADES:
            continue
        if abs(level - live) <= PLAN_EPS_PTS:
            continue                     # the event already happened
        if any(abs(level - t) <= conflict_tol for t in taken):
            continue                     # the owner already watches this zone
        if any(abs(level - float(o["level"])) <= conflict_tol for o in out):
            continue                     # one zone, one scenario
        cand = _playbook_plan(row, level, kind)
        if cand is None:
            continue
        # Only the OWNER's scenarios and this generation's own output may
        # refuse a candidate. The desk's PREVIOUS scenarios must not: they are
        # about to be replaced by this read, so letting them veto it is a
        # deadlock -- after the source changed, a stale auto-plan sitting on a
        # level blocked the playbook row that shared it, the fresh read came
        # back empty, and an empty read leaves the stale plans in place
        # (`refresh_auto_plans` returns early), so nothing ever armed again.
        if _plan_taken_by(cand, [x for x in PLANS if not _is_auto(x)] + out,
                          level, conflict_tol):
            continue                     # a buy and a sell at one price
        out.append(cand)
        taken.append(level)
    return out[:cap]


# ---- THE PINNED FOUR ------------------------------------------------------
# The owner's decision, in his words: "هدول بدي ياك تثبتلي ياهن ونمشي عليهن".
# Four scenarios, always the same four shapes, and they do NOT churn:
#
#   buy  reject -- the floor held: price came into it and closed back above
#   sell break  -- the floor gave way: a 1h bar closed below it
#   sell reject -- the ceiling held: price came into it and closed back below
#   buy  break  -- the ceiling gave way: a 1h bar closed above it
#
# They are re-derived ONLY when a genuinely new zone appears or a scenario
# reaches its targets. A generator that rewrites its output every cycle is how
# the desk ended up renaming the same level twice an hour; the owner asked for
# the opposite, so a stored scenario is kept verbatim -- its own stop and its
# own ladder, untouched -- until one of those two events happens.
# Two levels closer than this are one zone, not two. Measured on the 15m ATR:
# the floor that produced the four scenarios was five levels inside 3.5 points,
# which the old code printed as five separate supports. Half a 15m ATR is what
# merges them back into the one band the owner drew by hand (3,640-3,644).
PINNED_ZONE_ATR = 0.5
# The stop sits this far past the zone edge, in 1h ATRs. The hour is the frame
# the structure lives on, so its volatility is the right ruler for "outside the
# level". On the tape that produced the owner's own numbers this lands within
# ~2 points of the stops he wrote by hand (3,634 / 3,648 / 3,672.67 / 3,656).
PINNED_STOP_ATR = 0.5
PINNED_TARGETS = 3
# The floor and the ceiling must be at least this far apart, in points, before
# both can be traded: closer than this and the two brackets are one decision.
PINNED_MIN_GAP_PTS = 8.0
# What makes a level "strong" in the owner's sense. This is the SAME bar the
# desk already uses when it grades a setup (10 touches on the 1h frame), not a
# second definition -- a level the desk calls proven on one card must be proven
# on the next, or the two surfaces argue about the same price.
PROVEN_TOUCHES = 10


def _cluster_levels(prices, tol: float) -> list[dict]:
    """Group nearby prices into zones -- the answer to "five layers, not five levels".

    The live tape that started this printed 3,643.79 · 3,641.42 · 3,640.30 as
    three separate supports, plus fib 23.6 at 3,640.30 and the day's low at
    3,640.22. Five facts inside 3.5 points, and the report listed them apart, so
    the single most important thing on the page -- that price is standing on a
    floor five deep -- was the one thing it never said. Clustering says it.

    Returns [{"lo", "hi", "mid", "n"}] sorted by price, where `n` is how many
    distinct levels fell inside the band.
    """
    ps = sorted({round(float(x), 2) for x in prices})
    out: list[dict] = []
    for p in ps:
        if out and p - out[-1]["hi"] <= tol:
            out[-1]["hi"] = p
            out[-1]["n"] += 1
            out[-1]["mid"] = round((out[-1]["lo"] + p) / 2, 2)
        else:
            out.append({"lo": p, "hi": p, "mid": p, "n": 1})
    return out


def _floor_ceiling(live: float, res: list[float], sup: list[float],
                   fib: dict | None,
                   zs: list[tuple[float, int]] | None,
                   zb: list[tuple[float, int]] | None,
                   day_lo: float | None, day_hi: float | None,
                   atr15: float | None,
                   atr1h: float | None = None) -> tuple[dict | None, dict | None]:
    """The floor price is standing on and the wall it is fighting.

    Two steps, and the order matters. The PIVOTS choose the price -- they are
    the levels the report's own resistance/support section prints, so a
    scenario can never point somewhere the owner has not read. Then every pool
    the desk already trusts (pivots, supply/demand zones, fib, the day's own
    extreme) widens that price into the BAND he actually sees, which is how
    five supports inside 3.5 points become the one floor they really are.

    It invents nothing: every price in the result came from a pool the desk
    already publishes.
    """
    tol = max(1.0, (atr15 or 5.0) * PINNED_ZONE_ATR)
    b1h: list = []
    ttol = max(1.0, (atr1h or 1.0) * 0.25)
    with suppress(Exception):
        b1h = bars("1h", 300)
    fib_lv = [l["price"] for l in ((fib or {}).get("levels") or [])]
    touch: dict = {}
    for p, n in list(zs or []) + list(zb or []):
        touch[round(float(p), 2)] = int(n)

    # A LEVEL THE PRICE IS STANDING ON IS STILL THE FLOOR. Filtering strictly
    # `x < live` dropped the floor the moment price ticked two cents into it --
    # 3,640.22 vanished and the next support 12 points down became "the floor",
    # so the four were re-derived by a 0.02 move. That is the churn the owner
    # asked to stop, and it also meant the buy-reject could never fire, because
    # the band it was written for disappeared exactly when price reached it.
    # So a band counts while price is INSIDE it, within one tolerance.
    below = [x for x in sup if x <= live + tol]
    below += [p for p, _ in (zb or []) if p <= live + tol]
    below += [x for x in fib_lv if x <= live + tol]
    if day_lo:
        below.append(float(day_lo))
    above = [x for x in res if x >= live - tol]
    above += [p for p, _ in (zs or []) if p >= live - tol]
    above += [x for x in fib_lv if x >= live - tol]
    if day_hi:
        above.append(float(day_hi))
    # Every price the desk publishes, for widening a chosen pivot into its band.
    all_lv = below + above

    # A scenario must be REACHABLE today. Without this the search could name a
    # ceiling 74 points up on a day that had travelled 50, which is a scenario
    # the desk can never hand the owner. The reach is the day's own range,
    # floored by two hours of volatility so a quiet morning does not shrink it
    # to nothing.
    day_span = (float(day_hi) - float(day_lo)) if (day_hi and day_lo) else 0.0
    reach = max(2.0 * (atr1h or 10.0), day_span)
    below = [x for x in below if live - x <= reach]
    above = [x for x in above if x - live <= reach]

    def proven(price: float) -> int:
        """How many times the market has turned away from this price.

        The desk's own measure (1h frame, quarter of its ATR), so this agrees
        with the touch counts the report prints instead of inventing a second
        definition of "strong".
        """
        t = max((touch.get(round(x, 2), 0) for x in (price,)), default=0)
        return max(t, _touches(price, b1h, ttol) if b1h else 0)

    def pick(pool: list[float]) -> dict | None:
        """THE STRUCTURAL LEVEL, then its band.

        The PIVOTS decide where a scenario lives, because those are the levels
        the owner reads in the report's own resistance/support section -- the
        same numbers, in the same order. Ranking every pool together failed
        twice on the live tape: by layer depth it picked a ceiling 70 points
        away, and by touch count it picked a 3-touch supply zone because a
        level near the current price is touched constantly and a wall 22 points
        up is not. Touch count is proximity-biased; a pivot is not.

        So: the nearest pivot on the right side that has PROVEN itself, else
        the nearest pivot. Then every pool widens that price into the band the
        owner actually sees (pivots, supply/demand zones, fib, the day's own
        extreme), so "3,640.22-3,641.42" is one floor and not three supports.
        """
        cands = sorted((float(x) for x in pool), key=lambda v: abs(v - live))
        if not cands:
            return None
        chosen = next((c for c in cands if proven(c) >= PROVEN_TOUCHES),
                      cands[0])
        band = [x for x in all_lv if abs(x - chosen) <= tol]
        band.append(chosen)
        lo, hi = min(band), max(band)
        return {"lo": round(lo, 2), "hi": round(hi, 2),
                "mid": round(chosen, 2), "n": len({round(x, 2) for x in band})}

    # The CHOICE pool is the pivots alone -- `res`/`sup`, the numbers section 5
    # of the report prints as "المقاومة والدعم". Supply/demand zones and fib
    # are allowed to WIDEN the chosen price into its band, never to choose it:
    # a 3-touch supply area near price is touched constantly and would out-score
    # a real resistance wall simply by sitting closer, which is exactly how the
    # ceiling came out at 3,653.33 instead of the 34-touch 3,663.67 the owner
    # reads on his own page.
    pivots = [float(x) for x in list(res) + list(sup)]
    # WHAT YOU CAN ACT ON NOW IS A PIVOT, OR THE ZONE YOU ARE STANDING IN.
    # Price sitting inside a multi-touch demand zone makes that zone the floor,
    # even though no pivot sits at its edge -- that is what "السعر قاعد على
    # أرضية" means, and it is how the owner's own 3,640-3,644 floor exists.
    # A zone ABOVE price is not a ceiling: it is supply you have to travel to,
    # and the thing you travel to is a pivot. So the containing zone joins both
    # pools while the pivots supply the distance.
    containing = [float(p) for p, _ in (zb or []) if abs(float(p) - live) <= tol]
    containing += [float(p) for p, _ in (zs or []) if abs(float(p) - live) <= tol]
    floor = pick([x for x in pivots + containing if x <= live + tol])
    # SEPARATION, or the four are really two. The floor and the ceiling must be
    # far enough apart that each can move without touching the other, otherwise
    # "buy the hold" and "sell the break" fire on the same few-point wiggle --
    # exactly what happened on the tape that started this, where a 3.5-point
    # floor produced a buy and a sell inside half an hour and neither paid.
    # So a ceiling inside the floor's own band (or within one ATR of it) is not
    # a ceiling: it is the other edge of the same decision.
    gap = max(PINNED_MIN_GAP_PTS, (atr15 or 5.0) * 1.5)
    cands = [x for x in pivots + containing if x >= live - tol]
    if floor:
        cands = [x for x in cands if x - floor["hi"] >= gap]
    return floor, pick(cands)


def _pinned_targets(direction: str, entry: float, cands: list[float],
                    n: int = PINNED_TARGETS) -> list[float]:
    """The next structure levels beyond `entry`, nearest first.

    Taken from the market's own prices only (pivots, fib, the opposite zone), so
    a rung is never a round number. Duplicates inside a point collapse, and a
    level behind the entry is history, not a target.
    """
    d = 1 if direction == "long" else -1
    seen: list[float] = []
    for x in sorted((float(c) for c in cands if c is not None),
                    key=lambda v: (v - entry) * d):
        if (x - entry) * d <= 0:
            continue
        if any(abs(x - s) <= 1.0 for s in seen):
            continue
        seen.append(round(x, 2))
        if len(seen) >= n:
            break
    return seen


def _deep_supports(below: float) -> list[float]:
    """Confirmed pivot lows BELOW `below`, from the frames wider than the hour.

    A floor that gives way needs somewhere to aim, and `_levels` reads the hour
    only: right after a fresh low it has no support left underneath, so the
    break-short scenario was dropped outright -- "الأرضية بتنهار" had no target
    and `_pin_plan` refuses a scenario without one. The 4h and 1d pivots are
    levels the desk already prints on its own charts, so this invents nothing;
    it just looks further down than the hour does.

    Nearest first. A dead frame contributes nothing rather than killing the
    generator, the same rule every other read here follows.
    """
    out: set[float] = set()
    for tf in ("4h", "1d"):
        with suppress(Exception):
            _highs, lows = pivots(bars(tf, 300), 3, 3)
            out.update(round(float(x), 2) for x in lows if x < below)
    return sorted(out, reverse=True)


def _pin_plan(direction: str, kind: str, level: float, zone: list[float],
              confirm: float, tf: str, stop: float, targets: list[float],
              label: str, why: str) -> dict | None:
    """One pinned scenario, in the shape `plans_watch` already understands.

    `zone` is the band that counts as touching the level, `confirm` the price a
    close must clear, and `tf` the frame that close is read on -- three fields
    the older plans did not carry, which is why `plans_watch` treats a plan
    without them exactly as it always did.
    """
    if not targets:
        return None
    d = 1 if direction == "long" else -1
    if (stop - level) * d >= 0:
        return None                       # a stop on the wrong side is not a stop
    return {
        "id": f"{PINNED_SRC}-{kind}-{direction}-{round(level, 2)}",
        "kind": kind, "level": round(level, 2), "direction": direction,
        "zone": [round(float(zone[0]), 2), round(float(zone[1]), 2)],
        "confirm": round(float(confirm), 2), "tf": tf,
        "stop": round(float(stop), 2),
        "targets": [round(float(x), 2) for x in targets],
        "label": label, "conf": "", "size": "",
        "why": why, "auto": True, "src": PINNED_SRC,
    }


def pinned_scenarios(m: dict | None = None) -> list[dict]:
    """The owner's four, re-derived from the tape. Never more, never fewer.

    Two zones make four scenarios, because each zone carries both of its own
    outcomes: the floor can HOLD (buy the reject) or GIVE WAY (sell the break),
    and the ceiling the same. That is exactly the table the owner wrote, and it
    is why the four are stable -- they are two levels, read twice.

    A missing zone drops its pair rather than inventing one. Returns [] on any
    read failure: a generator must never kill the desk.
    """
    if not AUTO_PLANS:
        return []
    try:
        m = m or read_market()
    except Exception:  # noqa: BLE001 - a generator must never kill the desk
        return []
    live = float((m or {}).get("live") or 0)
    if live <= 0:
        return []
    try:
        res, sup = _levels(live)
    except Exception:  # noqa: BLE001
        return []
    fib = {}
    with suppress(Exception):
        fib = fib_levels(live)
    zs: list[tuple[float, int]] = []
    zb: list[tuple[float, int]] = []
    with suppress(Exception):
        zs, zb = _zones(live)
    atr15 = atr1h = None
    with suppress(Exception):
        atr15 = atr(closed(bars("15m", 300), "15m"))
    with suppress(Exception):
        atr1h = atr(closed(bars("1h", 300), "1h"))
    q = (m or {}).get("q") or {}
    floor, ceil = _floor_ceiling(
        live, res, sup, fib, zs, zb, q.get("low"), q.get("high"),
        atr15, atr1h)
    buf = max(1.5, (atr1h or 10.0) * PINNED_STOP_ATR)
    struct = list(res) + list(sup) + [
        l["price"] for l in ((fib or {}).get("levels") or [])]

    out: list[dict] = []
    if floor:
        z = [floor["lo"], floor["hi"]]
        deep = (f"{floor['n']} طبقات" if floor["n"] > 1 else "مستوى")
        # THE FLOOR HOLDS -> buy the rejection, stop under the whole band.
        tgt = _pinned_targets("long", floor["hi"], struct)
        cand = _pin_plan(
            "long", "reject", floor["hi"], z, floor["hi"], "15m",
            floor["lo"] - buf, tgt,
            f"شراء ارتداد من الأرضية {num(floor['lo'])}–{num(floor['hi'])}",
            f"الأرضية {deep} بين {num(floor['lo'])} و{num(floor['hi'])} — "
            f"لمسها وإغلاق 15د فوقها = الشراء، والوقف تحت الطبقة السفلى.")
        if cand:
            out.append(cand)
        # THE FLOOR GIVES WAY -> sell the break, confirmed on the hour.
        # The ladder aims at structure UNDER the floor. When the hour has none
        # (a fresh low), the wider frames supply it -- otherwise this scenario
        # silently vanished, which is the half of the four the owner kept
        # asking for: "بيع بكسر الأرضية مع إغلاق تحتها".
        tgt = _pinned_targets("short", floor["lo"], struct)
        if not tgt:
            tgt = _pinned_targets("short", floor["lo"],
                                  struct + _deep_supports(floor["lo"]))
        cand = _pin_plan(
            "short", "break", floor["lo"], z, floor["lo"], "1h",
            floor["hi"] + buf, tgt,
            f"بيع كسر الأرضية {num(floor['lo'])}",
            f"إغلاق ساعة تحت {num(floor['lo'])} = الأرضية انكسرت، "
            f"وتحتها ستوبات الشاريين.")
        if cand:
            out.append(cand)
    if ceil:
        z = [ceil["lo"], ceil["hi"]]
        thick = (f"{ceil['n']} طبقات" if ceil["n"] > 1 else "مستوى")
        # THE CEILING HOLDS -> sell the rejection, stop over the whole band.
        tgt = _pinned_targets("short", ceil["lo"], struct)
        cand = _pin_plan(
            "short", "reject", ceil["lo"], z, ceil["lo"], "15m",
            ceil["hi"] + buf, tgt,
            f"بيع ارتداد من الحيط {num(ceil['lo'])}–{num(ceil['hi'])}",
            f"الحيط {thick} بين {num(ceil['lo'])} و{num(ceil['hi'])} — "
            f"لمسه وإغلاق 15د تحته = البيع، والوقف فوق الطبقة العليا.")
        if cand:
            out.append(cand)
        # THE CEILING GIVES WAY -> buy the break, confirmed on the hour.
        tgt = _pinned_targets("long", ceil["hi"], struct)
        cand = _pin_plan(
            "long", "break", ceil["hi"], z, ceil["hi"], "1h",
            ceil["lo"] - buf, tgt,
            f"شراء كسر الحيط {num(ceil['hi'])}",
            f"إغلاق ساعة فوق {num(ceil['hi'])} = الحيط انفتح، "
            f"وفوقه ستاوبات البائعين.")
        if cand:
            out.append(cand)
    return out[:4]


def _pinned_done(plan: dict, live: float) -> bool:
    """Has this scenario already delivered? Then it is spent, not stale.

    "مناخد تحديث للسيناريوهات" -- a scenario that reached its last target is
    finished business, and leaving it armed means the desk keeps waiting for an
    entry that already paid. The test is the LAST rung, so a runner is not cut
    short: only the full ladder ends the scenario.
    """
    tg = [float(x) for x in (plan.get("targets") or [])]
    if not tg:
        return False
    last = max(tg) if plan.get("direction") == "long" else min(tg)
    d = 1 if plan.get("direction") == "long" else -1
    return (live - last) * d >= 0


def sync_pinned_plans(m: dict | None = None) -> dict:
    """Keep the four current -- and touch them ONLY when the market moved.

    Two events justify a rewrite, and nothing else does:

      * a scenario reached its targets  -> it is spent, and its pair is re-read;
      * the zone itself changed         -> a NEW zone appeared, which is the one
                                           thing the owner said should trigger a
                                           fresh analysis.

    Anything else returns {} and writes nothing. That is the whole point: the
    desk used to regenerate on every cycle, so the same level was renamed, moved
    and re-announced all day. A stable set is what makes the four watchable.
    """
    if not (PINNED_ON and AUTO_PLANS):
        return {}
    try:
        m = m or read_market()
    except Exception:  # noqa: BLE001 - a generator must never kill the desk
        return {}
    live = float((m or {}).get("live") or 0)
    if live <= 0:
        return {}
    stored = [p for p in PLANS if p.get("src") == PINNED_SRC]
    # A pinned row is NOT the owner's, even though `_is_auto` says so: it has no
    # `auto` flag and its id starts with `pinned-`, not `auto-`. Writing it into
    # `owned` as well as into `keep`/`add` put the same scenario in the file
    # twice, and the desk then read one row as a duplicate it had to police.
    owned = [p for p in PLANS
             if not _is_auto(p) and p.get("src") != PINNED_SRC]
    done = [p for p in stored if _pinned_done(p, live)]
    alive = [p for p in stored if p not in done]

    # THE FOUR STAY VERBATIM WHILE THE MARKET IS STILL IN THEIR AREA. This is
    # the whole request, and it cannot be met by re-deriving every cycle: the
    # level pools are SPLIT AT THE LIVE PRICE, so a floor price is standing on
    # stops arriving as a support at all and the next one down becomes "the
    # floor". Re-deriving on a 2-cent tick moved the pair 12 points -- the exact
    # churn the owner asked to stop, and it also meant the buy-reject could
    # never fire, because its band vanished the moment price reached it.
    #
    # So the scenarios are kept as they were ANNOUNCED, and the only question
    # each cycle is whether the area they describe is still the area price is
    # trading in. One ATR outside the bracket is the boundary: inside it, these
    # are still the right four; outside it, the market has left and the pair is
    # genuinely stale.
    pad = max(PINNED_MIN_GAP_PTS, float((m or {}).get("atrs", {}).get("1h")
                                        or 0) or 10.0)
    if alive:
        lo = min(p["zone"][0] for p in alive)
        hi = max(p["zone"][1] for p in alive)
        if lo - pad <= live <= hi + pad:
            if not done:
                return {}                  # unchanged area, nothing delivered
            # A delivery retires its own scenario; the pair it belonged to is
            # re-read below, because a spent rung changes what is left to aim at.
            if len(alive) == len(stored):
                return {}

    fresh = pinned_scenarios(m)
    if not fresh:
        return {}                          # a bad read must not disarm the desk
    fresh_ids = {p["id"] for p in fresh}
    keep = [p for p in alive if p["id"] in fresh_ids]
    keep_ids = {p["id"] for p in keep}
    add = [p for p in fresh if p["id"] not in keep_ids]
    gone = [p for p in stored if p not in keep]

    if not add and not gone:
        return {}                          # nothing moved: say nothing
    save_plans(list(owned) + list(keep) + list(add))
    globals()["PLANS"] = tuple(list(owned) + list(keep) + list(add))
    return {"added": add, "done": done,
            "reason": "أهداف تحققت" if done else "منطقة جديدة"}


def _level_plans(m: dict | None = None, keep: int | None = None) -> list[dict]:
    """Decide the desk's OWN scenarios from the tape, or none at all.

    The owner asked for this in his words: "خلي البوت يقرر بدالي ويحط
    سيناريوهات، المهم يكون شغلو دقيق واحترافي وصحيح". The honest way to do that
    is not to invent levels -- it is to take the levels the market has already
    proved (the same `_levels`/`_zones` the map draws) and arm the few that are
    strong enough, with a stop derived from structure and a ladder derived from
    the levels ahead.

    THREE refusals, because "accurate" was the requirement and each of these is a
    way a generator becomes a noise machine:

      * a level below AUTO_PLANS_MIN_SCORE is not armed -- weak levels are how a
        bot earns a reputation for crying wolf;
      * a level within PLAN_EPS_PTS of the live price is not armed -- price is
        already there, so the "break" already happened;
      * a level another plan (of any author) already watches is not armed twice.

    The owner's own plans are READ, never written: they are not counted against
    the cap and never evicted. That is the difference between a desk that helps
    and a desk that quietly replaces his work.

    Returns the list of scenarios it would arm -- pure, so a test can pin every
    refusal without a network.
    """
    if not AUTO_PLANS:
        return []
    try:
        m = m or read_market()
    except Exception:  # noqa: BLE001 - a generator must never kill the desk
        return []
    live = float((m or {}).get("live") or 0)
    if live <= 0:
        return []
    try:
        b = bars("1h", 300)
        res, sup = _levels(live)
    except Exception:  # noqa: BLE001 - a generator must never kill the desk
        return []
    if len(b) < 30:
        return []
    tol = max(1.0, (atr(b) or 1.0) * 0.25)
    # The 15m ATR is the noise a stop has to clear: it is the frame the events
    # fire on, so its candle is the one that would take a tight stop out.
    try:
        atr15 = atr(closed(bars(CONFIRM_TF, 300), CONFIRM_TF))
    except Exception:  # noqa: BLE001
        atr15 = None
    closes = [x["close"] for x in b]
    emas = [ema(closes, n) for n in (20, 50, 100)]
    # Only the OWNER's plans block a level. The desk's own previous scenarios do
    # not: they are about to be replaced by this very read, so letting them
    # reserve their levels would freeze the generator on its first output for
    # ever -- every later read would find every candidate "already taken".
    taken = [float(p["level"]) for p in PLANS if not _is_auto(p)]
    cap = AUTO_PLANS_MAX if keep is None else keep

    # Every candidate on both sides, strongest first. A resistance above can be
    # broken (long) or rejected (short); a support below is the mirror.
    cands: list[tuple[float, str, str]] = []
    for lv in res:
        cands.append((lv, "break", "long"))
        cands.append((lv, "reject", "short"))
    for lv in sup:
        cands.append((lv, "break", "short"))
        cands.append((lv, "reject", "long"))

    out: list[dict] = []
    atr_1h = atr(b)
    for lv, kind, direction in cands:
        if len(out) >= cap:
            break
        if abs(lv - live) <= PLAN_EPS_PTS:
            continue                      # price is already here
        # Reachability: a level five ATRs away cannot be traded this session, so
        # arming it would fill the book with scenarios that never trigger. The
        # same measure `STALE_ATR` uses to call a plan stale.
        if atr_1h and abs(lv - live) / atr_1h > AUTO_PLANS_MAX_ATR:
            continue
        # The OWNER's zone, not just his exact number. `PLAN_EPS_PTS` is the
        # few points that separate "closed through the level" from "closed at
        # it"; it is far too tight to separate two SCENARIOS. Live case: he
        # holds a reject-short at 3,716.37 and the generator armed a
        # reject-short at 3,711.87 -- 4.5 points, the same trade stated twice,
        # and it passed the old check. The unit that matters is the candle, so
        # the separation is the same one used against the desk's own rows.
        conflict_tol = max(PLAN_EPS_PTS, tol, atr15 or 0.0)
        if any(abs(lv - t) <= conflict_tol for t in taken):
            continue                      # the owner already watches this zone
        st = _level_score(lv, b, tol, emas)
        if st["score"] < AUTO_PLANS_MIN_SCORE:
            continue
        # ONE scenario per level, never two. A break-long and a reject-short on
        # the same resistance are the same bet at the same price: whichever fires
        # first, the other is immediately wrong -- and the owner would read two
        # opposing instructions about one line. The FIRST candidate wins, and the
        # candidate order (break-long before reject-short) is the desk's standing
        # preference: a break is continuation, and continuation is what a level
        # strong enough to earn a scenario usually delivers.
        #
        # A MINIMUM SEPARATION also applies: two levels a few points apart are
        # one level seen twice, and arming both would fire two identical alerts
        # seconds apart. The gap is a quarter ATR, the same tolerance that
        # decides whether two pivots are one zone.
        if any(abs(lv - float(p["level"])) <= max(PLAN_EPS_PTS, tol) for p in out):
            continue
        plan = _auto_plan_for(lv, kind, direction, b, res, sup, tol,
                              atr15)
        if plan is None:
            continue
        # Never arm a scenario that bets the OTHER way near a plan the owner
        # already wrote. Live case: he holds a reject-SHORT at 3,711.87 and the
        # generator wanted a break-LONG at 3,716.37 -- 4.5 points apart. The
        # plain level check passes (4.5 > PLAN_EPS_PTS) and the quarter-ATR zone
        # check passes too (4.5 > 4.0), so he would be told to sell and buy
        # within one candle of each other.
        #
        # The unit that matters here is the 15m candle: within one candle's
        # range, a buy and a sell are not two scenarios, they are one decision
        # stated twice. `_plan_taken_by` is the existing conflict rule; it is
        # handed that wider tolerance rather than a second copy of the logic.
        if _plan_taken_by(plan, list(PLANS), lv, conflict_tol):
            continue
        plan["why"] = (f"تقييم {st['score']:.1f} · {st['touches']} لمسة · "
                       f"حجم {st['vol_pct']:.1f}% · {st['emas']} متوسط")
        out.append(plan)
        taken.append(lv)
    # Strongest first, so the cap keeps the best ones rather than the nearest;
    # ties broken by distance from the price, so the card reads in the order the
    # market would reach them.
    out.sort(key=lambda p: (-_level_score(float(p["level"]), b, tol, emas)["score"],
                            abs(float(p["level"]) - live)))
    return out[:cap]


def auto_plans(m: dict | None = None, keep: int | None = None) -> list[dict]:
    """The desk's own scenarios, from the ONE source the owner named.

    With PLAYBOOK_ONLY (the default) the source is section 11 of the daily
    analysis -- when to buy, when to sell, with the reason and the condition --
    and nothing else arms a scenario. Without it, the old level-scored generator
    runs, so the switch still means what it says and no code has to be reverted
    to get the previous desk back.
    """
    if PINNED_ON:
        return pinned_scenarios(m)
    if PLAYBOOK_ONLY:
        return playbook_plans(m, keep)
    return _level_plans(m, keep)


def refresh_auto_plans(m: dict | None = None) -> list[dict]:
    """Replace the desk's OWN scenarios with a fresh read, and say what changed.

    Only the `auto-` plans are touched: the owner's are copied across untouched
    and in their original order. A regeneration that produced nothing leaves the
    current ones in place rather than disarming the desk on one bad read -- a
    data gap must never be the reason there is nothing watching.

    Returns the plans it ADDED (so the caller can name them). An unchanged read
    returns [] and writes nothing, which is what keeps the chat quiet.
    """
    if not AUTO_PLANS:
        return []
    # THE PINNED FOUR HAS ITS OWN WRITER. `auto_plans` returns the four when
    # PINNED_ON, so letting this pass also write them would arm them here first
    # -- and then `sync_pinned_plans`, which is the function that knows WHY a
    # rewrite is allowed, would find nothing changed and stay silent forever.
    # Worse, this pass rewrites whenever any derived price drifts by a cent,
    # which is exactly the churn the owner asked to stop. One writer, and it is
    # the one that refuses.
    if PINNED_ON:
        return []
    fresh = auto_plans(m)
    if not fresh:
        return []
    owned = [p for p in PLANS if not _is_auto(p)]
    old = [p for p in PLANS if _is_auto(p)]
    old_key = sorted((p["kind"], p["direction"], round(float(p["level"]), 2))
                     for p in old)
    new_key = sorted((p["kind"], p["direction"], round(float(p["level"]), 2))
                     for p in fresh)
    if old_key == new_key:
        return []                         # same scenarios: say nothing
    save_plans(list(owned) + list(fresh))
    globals()["PLANS"] = tuple(list(owned) + list(fresh))
    return [p for p in fresh
            if (p["kind"], p["direction"], round(float(p["level"]), 2))
            not in set(old_key)]


def _auto_plans_msg(made: list[dict], live: float) -> str:
    """Name the scenarios the desk armed, with the evidence for each."""
    lines = ["🧠 <b>حطّيت سيناريوهات من قراءتي للسوق</b>", ""]
    for p in made:
        d = "🟢 شراء" if p["direction"] == "long" else "🔴 بيع"
        kind = "كسر" if p["kind"] == "break" else "ارتداد"
        lines.append(f"{d} — {kind} عند <b>{num(p['level'])}</b>")
        lines.append(f"   🛑 الوقف {num(p['stop'])} · "
                     f"🎯 {num(p['targets'][0])}")
        if p.get("why"):
            lines.append(f"   <i>{esc(p['why'])}</i>")
        lines.append("")
    lines.append(f"<i>السعر {num(live)} · هدول سيناريوهاتي أنا، "
                 "ما لمست سيناريوهاتك.</i>")
    return "\n".join(lines)


def _pinned_msg(moved: dict, live: float) -> str:
    """Say that the four changed, and WHY -- never silently.

    A scenario that changes shape without a word is worse than a stale one: the
    owner would place an order against a plan he never read. So this names the
    reason first ("أهداف تحققت" / "منطقة جديدة"), then the four as they now
    stand, then the two facts he needs to read them correctly: that each zone
    carries a BRACKET (only one side can happen) and that the other three do not
    disappear while one fires.
    """
    added = moved.get("added") or []
    done = moved.get("done") or []
    lines = ["🎯 <b>سيناريوهاتك الأربعة — تحديث</b>", ""]
    lines.append(f"<i>السبب: {esc(moved.get('reason') or 'منطقة جديدة')}</i>")
    if done:
        lines.append("")
        lines.append("<b>خلصت (جابت أهدافها):</b>")
        for p in done:
            d = "🟢 شراء" if p["direction"] == "long" else "🔴 بيع"
            lines.append(f"   ✔️ {d} · {esc(p.get('label') or '')}")
    if added:
        lines.append("")
        lines.append("<b>السيناريوهات هلّق:</b>")
        for p in added:
            d = "🟢 شراء" if p["direction"] == "long" else "🔴 بيع"
            kind = "كسر" if p["kind"] == "break" else "ارتداد"
            tf = p.get("tf") or CONFIRM_TF
            tf_ar = {"15m": "ربع ساعة", "1h": "ساعة", "30m": "نص ساعة",
                     "4h": "4 ساعات"}.get(tf, tf)
            lines.append(f"{d} · {kind} عند <b>{num(p['level'])}</b> "
                         f"<i>(إغلاق {tf_ar})</i>")
            lines.append(f"   🛑 {num(p['stop'])} · 🎯 "
                         + " ← ".join(num(t) for t in p["targets"][:3]))
            if p.get("why"):
                lines.append(f"   <i>{esc(p['why'])}</i>")
            lines.append("")
    lines.append(f"<i>السعر {num(live)} · الأرضية إلها سيناريوين (بتصمد "
                 "أو بتنكسر) والحيط نفس الشي — بس واحد فيهن بيصير. "
                 "وما بتنشال إلا لما تجيب أهدافها أو تطلع منطقة جديدة.</i>")
    return "\n".join(lines)


def refresh_plans(m: dict | None = None,
                  spent: set[str] | None = None,
                  skip: set[str] | None = None) -> list[dict]:
    """Re-point the plans the tape has overtaken, and say what changed.

    Writes ONLY when a plan is "fired" (its event already happened, so it can
    never fire honestly again) and a live level exists to replace it with. The
    owner's label, targets and note are carried across untouched -- what changes
    is the LEVEL, because that is the only field the market invalidated.

    A "stale" plan is reported but NOT rewritten: it is far, not wrong, and the
    owner may be holding it for a level he expects the market to travel to. Only
    a plan whose trigger is provably behind the price is moved, because that one
    is not a scenario any more -- it is a false alarm waiting to happen.

    `spent` is the set of plan ids whose latch is already SET: the desk has
    already detected and announced that trigger. A plan whose trigger has not
    been spent yet is never moved, because "price is past the level" and "a bar
    closed past the level" can both be true in the same cycle -- and re-pointing
    first would steal the very trade the plan existed to catch. `skip` is the
    plans that fired THIS cycle, for the same reason.

    Returns the list of changes so the caller can TELL him. Never silent: a
    scenario that changes shape without a word is worse than a stale one.
    """
    sts = plan_statuses(m)
    if not sts:
        return []
    spent = spent or set()
    skip = skip or set()
    moved: list[dict] = []
    new_plans: list[dict] = []
    for s in sts:
        p = dict(s["plan"])
        pid = p["id"]
        # Only a plan whose trigger is spent, not firing now, and whose new
        # level actually differs. Anything else is left exactly as he wrote it.
        if (s["state"] == "fired" and s["suggest"] is not None
                and pid in spent and pid not in skip
                and float(s["suggest"]) != float(p["level"])):
            if _plan_taken_by(p, [x["plan"] for x in sts], s["suggest"]):
                # The nearest level belongs to a scenario betting the other
                # way. Moving here would hand the owner a buy and a sell at the
                # same price; leave this one where he put it.
                new_plans.append(p)
                continue
            if not _ladder_survives(p, float(s["suggest"])):
                # His targets are distances from the level he wrote. At the new
                # level his ladder would collapse to a single rung below the
                # desk's own R:R floor, so the move would quietly replace his
                # scenario with a worse one. Leave it and let `_plan_status`
                # report it as stale -- that is the truth.
                new_plans.append(p)
                continue
            old = p["level"]
            p["level"] = float(s["suggest"])
            p["label"] = _retitle(p.get("label") or "", old, p["level"])
            # A stop the owner pinned is a DISTANCE from his level, so it
            # travels with it. Leaving it behind would hand him a stop on the
            # wrong side of the new entry -- a scenario that can only lose.
            if p.get("stop") is not None:
                p["stop"] = float(p["stop"]) + (p["level"] - old)
            p["refreshed_from"] = old
            p["refreshed_at"] = _utcnow()
            moved.append({"id": pid, "label": p.get("label") or "",
                          "old": old, "new": p["level"], "why": s["why"]})
        new_plans.append(p)
    if moved:
        save_plans(new_plans)
        globals()["PLANS"] = load_plans()
    return moved


def _refresh_msg(moved: list[dict], live: float) -> str:
    """The message that announces a scenario re-point -- one line per move."""
    lines = ["🔄 <b>حدّثت السيناريوهات المسلّحة لحالها</b>",
             f"السعر الحالي <b>{num(live)}</b>", ""]
    for mv in moved:
        head = f"<b>{esc(mv['label'])}</b>" if mv["label"] else f"#{esc(mv['id'])}"
        lines.append(f"{head}: <b>{num(mv['old'])}</b> ← "
                     f"<b>{num(mv['new'])}</b>")
        lines.append(f"   <i>{esc(mv['why'])} — المستوى القديم صار ورا السعر، "
                     f"ما بقى ينفع.</i>")
    lines += ["", ("<i>غيّرت المستوى بس — الثقة والأهداف وملاحظاتك متل ما هي. "
                   "الحدث اللي كنت تستناه صار، فحوّلت المراقبة لأقرب مستوى حي.</i>")]
    return "\n".join(lines)


def plans_listing() -> str:
    """The armed plans as a card: what the desk is watching FOR.

    The owner needs to see his own scenarios back, with the state of each latch,
    or an armed plan is a promise he cannot audit.
    """
    plans = PLANS
    if not plans:
        return ("🎯 <b>السيناريوهات المسلّحة</b>\n"
                "<i>ما في ولا سيناريو مسلّح هلّق.</i>\n"
                "البوت بيراقبهن وبيبعتلك لحظة ما يتحققو.")
    lines = ["🎯 <b>السيناريوهات المسلّحة</b>",
             "<i>البوت بيراقب هدول وبيبعتلك لحظة ما ينطلقو.</i>", ""]
    # Status is a NICETY on this card, never a requirement: a dead feed must
    # still show him his scenarios, so a failed read leaves every badge "حي".
    status: dict[str, str] = {}
    with suppress(Exception):
        status = {s["plan"]["id"]: s["state"] for s in plan_statuses()}
    for i, p in enumerate(plans, 1):
        d = p["direction"]
        arrow = "🟢 شراء" if d == "long" else "🔴 بيع"
        kind_txt = "كسر بإغلاق" if p["kind"] == "break" else "فيتل وارتجاع"
        st = status.get(p["id"], "active")
        badge = {"fired": " 🔄 محدّث", "stale": " ⏳ بعيد"}.get(st, " ✅ حي")
        lines.append(f"<b>{i}.</b> {arrow} · {kind_txt} عند "
                     f"<b>{num(p['level'])}</b>{badge}")
        if p["label"]:
            lines.append(f"   <i>{esc(p['label'])}</i>")
        if p.get("refreshed_from") is not None:
            lines.append(f"   🔄 كنت مراقب <b>{num(p['refreshed_from'])}</b> — "
                         f"السعر تجاوزه فحوّلتها.")
        if p["targets"]:
            lines.append("   🎯 " + " → ".join(num(t) for t in p["targets"]))
        if p.get("stop") is not None:
            lines.append(f"   🛑 الوقف <b>{num(p['stop'])}</b>")
        bits = []
        if p["conf"]:
            bits.append(f"الثقة {p['conf']}")
        if p["size"]:
            bits.append(f"الحجم {p['size']}")
        if bits:
            lines.append("   " + " · ".join(bits))
    lines += ["", ("<i>المستويات من قراءتك. البوت بيراقبهن وبيحدّث المستوى "
                   "لحاله بس لما السعر يتجاوزه — وبيخبرك كل مرة.</i>")]
    return "\n".join(lines)


def _watch_point_chats(allow: set[str]) -> list[str]:
    """Who hears a watch-point hit: the OWNER only.

    Unlike a level crossing (a fact for the whole roll), a watch point carries a
    trade plan the owner set himself, so it goes to him alone.
    """
    return [_backup_chat()]


# The words the owner types to manage his watch points from the chat. Arabic
# (his language) plus a couple of latin aliases; matched on the FIRST word.
WATCH_ADD_WORDS = ("راقب", "رااقب", "ضيف", "اضف", "أضف", "add")
WATCH_DROP_WORDS = ("شيل", "الغ", "ألغ", "احذف", "امسح", "ازل", "أزل", "delete",
                    "remove")
WATCH_LIST_WORDS = ("نقاطي", "نقاط", "المراقبة", "نقاطي؟", "watch")
RESIST_WORDS = ("مقاومة", "مقاومه", "resistance", "r")
SUPPORT_WORDS = ("دعم", "support", "s")


def _watch_kind_for(price: float, live: float, word: str | None) -> str:
    """The identity of a watch point: R (reject -> short) or S (break -> short).

    An explicit word wins; otherwise infer from the price -- a level ABOVE the
    live price is resistance, below is support. The owner's two natural cases
    ("watch 3800" above, "watch 3757" below) read correctly with no word.
    """
    w = (word or "").strip().lower()
    if w in RESIST_WORDS:
        return "R"
    if w in SUPPORT_WORDS:
        return "S"
    return "R" if price >= live else "S"


def parse_watch_command(text: str) -> tuple[str, float, str | None] | None:
    """Read a watch-point command from the owner's message, or None.

    Accepts "راقب 3800", "راقب 3800 مقاومة", "شيل 3800", "نقاطي". The number may
    carry a comma (3,800) and the kind word is optional. Pure, so a test pins it
    without a network.
    """
    t = (text or "").strip()
    if not t:
        return None
    parts = t.split()
    head = parts[0]
    if head in WATCH_LIST_WORDS:
        return ("list", 0.0, None)
    verb = "add" if head in WATCH_ADD_WORDS else (
        "drop" if head in WATCH_DROP_WORDS else None)
    if verb is None:
        return None
    price = None
    kind_word = None
    for tok in parts[1:]:
        clean = tok.replace(",", "").replace("،", "")
        try:
            price = float(clean)
            continue
        except ValueError:
            pass
        if kind_word is None:
            kind_word = tok
    if price is None:
        return None
    return (verb, price, kind_word)


SUB_WORDS = ("مشترك", "المشترك", "مشتركين", "عضو", "chat", "sub")


def parse_sub_command(text: str) -> tuple[str, str] | None:
    """Read "شيل مشترك 123" / "ضيف مشترك 123" from the owner's message.

    The word «مشترك» is what separates this from a watch point: without it
    "شيل 123" is still a price. Pure, so a test pins it without a network.
    """
    parts = (text or "").strip().split()
    if len(parts) < 3 or parts[1] not in SUB_WORDS:
        return None
    verb = "remove" if parts[0] in WATCH_DROP_WORDS else (
        "add" if parts[0] in WATCH_ADD_WORDS else None)
    if verb is None:
        return None
    target = parts[2].lstrip("@").strip()
    return (verb, target) if target else None


def _watch_points_listing(points) -> str:
    if not points:
        return "📭 ما عندك نقاط مراقبة حالياً. اكتب مثلاً: «راقب 3800»."
    lines = ["🎯 <b>نقاط مراقبتك</b> — " + SYMBOL, ""]
    for px, kind in points:
        label = "مقاومة (رفض = بيع)" if kind == "R" else "دعم (كسر = بيع)"
        lines.append(f"  • <b>{num(px)}</b> — {label}")
    lines.append("")
    lines.append("<i>لإضافة: «راقب 3800» · للإزالة: «شيل 3800».</i>")
    return "\n".join(lines)


def _apply_watch_command(verb: str, price: float, kind_word: str | None,
                         live: float) -> str:
    """Apply a watch-point command and return the reply. Mutates WATCH_POINTS."""
    global WATCH_POINTS
    if verb == "list":
        return _watch_points_listing(WATCH_POINTS)
    if verb == "drop":
        kept = tuple((p, k) for p, k in WATCH_POINTS
                     if abs(p - price) > WATCH_POINT_NEAR)
        if len(kept) == len(WATCH_POINTS):
            return (f"🤔 ما لقيت نقطة قريبة من <b>{num(price)}</b>.\n"
                    "اكتب «نقاطي» لشوف نقاطك.")
        WATCH_POINTS = kept
        save_watch_points(WATCH_POINTS)
        return (f"✅ شلت نقطة <b>{num(price)}</b>.\n"
                + _watch_points_listing(WATCH_POINTS))
    kind = _watch_kind_for(price, live, kind_word)
    merged = {p: k for p, k in WATCH_POINTS}
    merged[round(price, 2)] = kind
    WATCH_POINTS = tuple(sorted(merged.items()))
    save_watch_points(WATCH_POINTS)
    label = "مقاومة" if kind == "R" else "دعم"
    what = "إذا رفضها السعر = فرصة بيع." if kind == "R" else (
        "إذا كسرها السعر = فرصة بيع.")
    return (f"✅ ضفت نقطة <b>{num(price)}</b> ({label}).\n"
            f"<i>{what} رح تنبهك لما السعر يوصلها.</i>\n\n"
            + _watch_points_listing(WATCH_POINTS))


def watch_points_watch(seen: dict) -> str | None:
    """Speak when price REACHES a named watch point, and say the trade it means.

    Each point is one-shot per approach: the fired set is cleared once price is
    well clear, so a level re-tested later speaks again. A missing feed, or no
    watch points configured, stays silent.
    """
    if not WATCH_POINTS:
        return None
    try:
        m = read_market()
        live = float(m["live"])
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None
    fired = seen.setdefault("watch_points_fired", {})
    for k in list(fired):
        if abs(live - float(k)) > WATCH_POINT_NEAR * 4:
            del fired[k]
    hits = [(px, kind) for px, kind in WATCH_POINTS
            if abs(live - px) <= WATCH_POINT_NEAR]
    if not hits:
        return None
    px, kind = min(hits, key=lambda h: abs(live - h[0]))
    key = f"{px:.2f}"
    if fired.get(key):
        return None
    fired[key] = True
    return _watch_point_msg(px, kind, live)


def _watch_point_msg(px: float, kind: str, live: float) -> str:
    """The watch-point alert: the level, the setup it means, and the trade."""
    if kind == "R":
        head = (f"🎯 <b>السعر وصل مقاومة</b> — {SYMBOL}\n"
                f"السعر <b>{num(live)}</b> · المقاومة <b>{num(px)}</b>")
        why = "إذا رفض السعر هالمستوى (شمعة رفض) = فرصة <b>بيع</b>."
    else:
        head = (f"🎯 <b>السعر وصل دعم</b> — {SYMBOL}\n"
                f"السعر <b>{num(live)}</b> · الدعم <b>{num(px)}</b>")
        why = "إذا كسر السعر هالدعم بإغلاق = فرصة <b>بيع</b>؛ إذا ارتد = انتبه."
    try:
        p = _sized(live, "short", px)
        plan = (f"\n🔴 بيع عند <b>{num(p['entry'])}</b> · "
                f"وقف {num(p['stop'])} (−${p['risk_usd']:.0f}) · "
                f"هدف {num(p['target'])} (+${p['gain_usd']:.0f})\n"
                f"R:R ≈ {p['rr']:.2f}")
    except Exception:  # noqa: BLE001 - the alert must fire without sizing
        plan = ""
    return (head + "\n" + why + plan +
            "\n<i>استنى تأكيد الشمعة قبل الدخول. الوقف إلزامي.</i>")


def gate_watch(seen: dict) -> str | None:
    """The green light: tell the owner when the desk's own entry gate opens.

    The desk only goes long with price above the 15m EMA20 (frame_agrees). So
    the interesting event is not "price touched 4103" but "a 15m candle CLOSED
    on the other side of the EMA the desk itself reads". This watches the EMA,
    not a frozen number, so the alert stays true as the EMA drifts.

    Fires once per crossing (up or down), keyed in `seen`; a repeat of the same
    side is silent. Returns None on any read error -- a watch never kills the
    loop.
    """
    try:
        b = bars(TREND_FILTER_TF, 300)
        closed = [x for x in b if not x.get("isOpen")]
        if not closed:
            return None
        e = ema([x["close"] for x in closed], 20)
        if e is None:
            return None
        close = float(closed[-1]["close"])
        live = read_market()["live"]
        side = "above" if close > e + GATE_ARM_PTS else (
            "below" if close < e - GATE_ARM_PTS else "inside")
        if side == "inside":
            return None
        prev = seen.get("gate")
        if prev is None:
            # First look after boot is an observation, not an event: seed the
            # state silently so the owner is not told the gate "opened" when the
            # bot merely restarted on the same side it was already on.
            seen["gate"] = side
            return None
        if prev == side:
            return None
        seen["gate"] = side
        tf_ar = {"1d": "يومي", "4h": "4س", "1h": "1س", "30m": "30د",
                 "15m": "15د", "5m": "5د"}.get(TREND_FILTER_TF, TREND_FILTER_TF)
        if side == "above":
            return ("🟢 <b>باب الشراء انفتح</b> — XAUUSD\n"
                    f"شمعة {tf_ar} أغلقت <b>{num(close)}</b> فوق "
                    f"EMA20 (<b>{num(e)}</b>).\nالسعر {num(live)} · "
                    "<i>الفلتر صار يوافق الشراء — إذا الاتجاه العام صاعد، "
                    "هي فرصة الدخول.</i>")
        return ("🔴 <b>باب البيع انفتح</b> — XAUUSD\n"
                f"شمعة {tf_ar} أغلقت <b>{num(close)}</b> تحت "
                f"EMA20 (<b>{num(e)}</b>).\nالسعر {num(live)} · "
                "<i>الفلتر صار يوافق البيع — إذا الاتجاه العام هابط، "
                "هي فرصة الدخول.</i>")
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None


def _direction(m: dict) -> str:
    """The desk's net direction from the frame tilt: up / down / range."""
    up = sum(1 for tf in FRAMES if m["trends"].get(tf) == 1)
    dn = sum(1 for tf in FRAMES if m["trends"].get(tf) == -1)
    if dn >= CONFIRM_FRAMES:
        return "down"
    if up >= CONFIRM_FRAMES:
        return "up"
    return "range"


def trend_watch(seen: dict) -> str | None:
    """The automatic direction alert -- speak when the net direction flips.

    The owner asked to be told when the direction changes without tapping, so
    this is the one alert that fires on the market alone. It reads the desk's
    own net direction (CONFIRM_FRAMES of six). Because a market can hover on
    that boundary, a flip must be a real change AND at least TREND_ALERT_COOLDOWN_S
    must have passed since the last alert -- a chop cannot spam. The first look
    after boot seeds the state silently, so a restart never announces a
    direction the market was already in.
    """
    if not TREND_ALERTS:
        return None
    try:
        m = read_market()
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None
    if not market_open(m["q"]):
        return None
    d = _direction(m)
    prev = seen.get("trend")
    now = time.time()
    if prev is None:
        seen["trend"], seen["trend_at"] = d, now
        return None
    if d == prev:
        return None
    if now - seen.get("trend_at", 0) < TREND_ALERT_COOLDOWN_S:
        return None
    seen["trend"], seen["trend_at"] = d, now

    live = m["live"]
    up = sum(1 for tf in FRAMES if m["trends"].get(tf) == 1)
    dn = sum(1 for tf in FRAMES if m["trends"].get(tf) == -1)
    tally = f"{up}ص · {dn}هـ"
    try:
        sell, buy = _zones(live)
    except Exception:  # noqa: BLE001
        sell, buy = [], []

    head = {"up": "🟢 <b>تغيّر الاتجاه → صاعد</b>",
            "down": "🔴 <b>تغيّر الاتجاه → هابط</b>",
            "range": "⚪ <b>تغيّر الاتجاه → عرضي</b>"}[d]
    if d == "down":
        advice = "الأفضل <b>بيع القوة</b> (ارتداد لفوق)"
        zone = f"منطقة بيع قريبة: <b>{num(sell[0][0])}</b>" if sell else ""
    elif d == "up":
        advice = "الأفضل <b>شراء الانخفاض</b>"
        zone = f"منطقة شراء قريبة: <b>{num(buy[0][0])}</b>" if buy else ""
    else:
        advice = "<b>اشترِ عند الدعم · بِع عند المقاومة</b>"
        zone = ""
    lines = [f"{head} — {SYMBOL}",
             f"السعر <b>{num(live)}</b> · الفريمات {tally}"]
    if zone:
        lines.append(zone)
    lines.append(f"<i>{advice}</i>")
    return "\n".join(lines)


def _entry_msg(side: str, zone: float, live: float, direction: str) -> str:
    p = _sized(zone, direction, zone)
    if side == "sell":
        head, d = f"🔴 <b>السعر قرب منطقة بيع</b> — {SYMBOL}", "بيع"
    else:
        head, d = f"🟢 <b>السعر قرب منطقة شراء</b> — {SYMBOL}", "شراء"
    return "\n".join([
        head,
        f"السعر <b>{num(live)}</b> · المنطقة <b>{num(zone)}</b>",
        f"{d}: دخول <b>{num(p['entry'])}</b> · وقف {num(p['stop'])} "
        f"(−${p['risk_usd']:.0f}) · هدف {num(p['target'])} "
        f"(+${p['gain_usd']:.0f})",
        "<i>قراءة فنية — استنى تأكيد الشمعة. الوقف إلزامي.</i>"])


def entry_watch(seen: dict) -> str | None:
    """The entry-zone heads-up -- speak once as price REACHES a desk zone.

    The owner asked to hear when price approaches an entry zone, not after a
    trade opens. So this watches the desk's own buy/sell zones (_zones) and
    fires once per zone per approach, carrying the trade that zone implies --
    entry at the zone, stop and target from _sized. Fired zones are remembered
    in seen['entry_fired'] and forgotten once price is well clear, so a zone
    that price leaves and later re-tests can speak again.
    """
    try:
        m = read_market()
        live = m["live"]
        sell, buy = _zones(live)
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None
    if not market_open(m["q"]):
        return None
    fired = seen.setdefault("entry_fired", {})
    for key in list(fired):
        if abs(live - float(key.split(":")[1])) > ENTRY_NEAR_PTS * 2:
            del fired[key]
    cands = []
    if sell:
        cands.append(("sell", sell[0][0], "short"))
    if buy:
        cands.append(("buy", buy[0][0], "long"))
    near = [c for c in cands if abs(live - c[1]) <= ENTRY_NEAR_PTS]
    if not near:
        return None
    side, zone, direction = min(near, key=lambda c: abs(live - c[1]))
    key = f"{side}:{zone:.2f}"
    if key in fired:
        return None
    fired[key] = True
    return _entry_msg(side, zone, live, direction)


def trade_watch(seen: dict) -> str | None:
    """Narrate an open trade as it approaches its stop or its target.

    The desk already speaks when a trade OPENS and when it CLOSES, but a trade
    can sit for hours and the owner hears nothing. This closes that gap with at
    most two messages per trade:

      * "قرب الهدف" once, when price is within NEAR_TARGET_FRAC of the
        entry->target span -- so the owner can decide to take it or let it run.
      * "قرب الوقف" once, when price is within NEAR_STOP_FRAC of the
        entry->stop span -- so the owner is warned before it hits.

    Keyed per trade id in `seen`, so each message fires once per trade and a
    quiet trade stays quiet. Returns None when there is nothing to say or on any
    read error (a watch never kills the loop).
    """
    try:
        op = open_trades()
        if not op:
            return None
        live = float(quote().get("mid") or 0)
        for t in op:
            if not live or t["target"] is None:
                continue
            d = 1 if t["direction"] == "long" else -1
            entry = float(t["entry"])
            stop = float(t["stop"])
            tgt = float(t["target"])
            span_gain = abs(tgt - entry)
            span_risk = abs(entry - stop)
            if span_gain <= 0 or span_risk <= 0:
                continue
            # Distance still to travel, in the trade's own direction.
            to_tgt = (tgt - live) * d
            to_stop = (live - stop) * d
            dir_txt = "شراء 🟢" if d == 1 else "بيع 🔴"
            if to_tgt <= span_gain * NEAR_TARGET_FRAC:
                key = f"tgt:{t['id']}"
                if seen.get(key) != "said":
                    seen[key] = "said"
                    r_now = (live - entry) * d / span_risk
                    return (f"🎯 <b>قرب الهدف — صفقة #{t['id']}</b>\n"
                            f"{dir_txt} · السعر {num(live)} · الهدف {num(tgt)} "
                            f"(باقي {abs(to_tgt):.1f} نقطة)\n"
                            f"حالياً {r_now:+.2f}R · "
                            "<i>لك الخيار: خذ الربح الآن، أو خلّي الهدف يشتغل.</i>")
            if to_stop <= span_risk * NEAR_STOP_FRAC:
                key = f"stop:{t['id']}"
                if seen.get(key) != "said":
                    seen[key] = "said"
                    r_now = (live - entry) * d / span_risk
                    return (f"⚠️ <b>قرب الوقف — صفقة #{t['id']}</b>\n"
                            f"{dir_txt} · السعر {num(live)} · الوقف {num(stop)} "
                            f"(باقي {abs(to_stop):.1f} نقطة)\n"
                            f"حالياً {r_now:+.2f}R · "
                            "<i>السوق ضد الصفقة. قرّر: تخرج يدوي بجزء من الخسارة، "
                            "أو تخلّي الوقف يشتغل.</i>")
        return None
    except Exception:  # noqa: BLE001 - a watch must never kill the loop
        return None


def _desk_pullback(tg: Telegram, allow: set[str], seen: dict, pc: dict) -> bool:
    """The pullback entry path (ENTRY_MODE == "pullback"). Returns True when it
    has handled this cycle (a parked order, a fill, or a cancel) and the caller
    must NOT also run the immediate-entry path.

    The order is parked on disk so it survives a restart. It is filled when the
    live price reaches the limit; it is cancelled when PULLBACK_WINDOW bars pass
    with no retrace -- the move has left without us, and chasing it is exactly
    what this mode exists to avoid.
    """
    pend = _pending_load()
    if pend is not None:
        try:
            m = read_market()
        except Exception:  # noqa: BLE001 - a broken feed must not drop the order
            return True
        live = m["live"]
        side = pend.get("side")
        limit = float(pend.get("limit") or 0)
        if not market_open(m["q"]) or live <= 0:
            return True
        filled = (side == "short" and live >= limit) or \
                 (side == "long" and live <= limit)
        if filled:
            p = _pending_plan(pend.get("plan") or {}, limit)
            tid = _write_plan(p)
            row = next(x for x in all_trades() if x["id"] == tid)
            seen[tid] = "open"
            _pending_clear()
            for c in _public_chats(allow):
                tg.send(c, _open_card(p, row))
            return True
        at = _parse(pend.get("at"))
        if at is not None and \
                (datetime.now(UTC) - at).total_seconds() > \
                PULLBACK_WINDOW * TF_SECONDS.get("5m", 300):
            _pending_clear()
            for c in _desk_chats(allow):
                tg.send(c, f"⌛ <b>انلغى أمر الارتداد</b> — السعر ما رجع لـ"
                           f"<b>{num(limit)}</b> خلال {PULLBACK_WINDOW} شمعة. "
                           "ما بلحق ورا الحركة.")
            return True
        return True
    # No parked order: a fresh signal may be parked.
    p = pc["plan"]
    if p is None or open_trades():
        return False
    limit = _pullback_limit(p)
    if limit is None:
        return False            # no ATR to size the retrace: fall back to market
    _pending_save({"side": p["direction"], "limit": limit, "at": _utcnow(),
                   "plan": p, "signal_entry": p["entry"]})
    for c in _desk_chats(allow):
        tg.send(c, _pending_note(p, limit))
    return True


def _pending_note(p: dict, limit: float) -> str:
    d = "بيع 🔴" if p["direction"] == "short" else "شراء 🟢"
    return (f"⏳ <b>بانتظار ارتداد لأخذ {d}</b>\n"
            f"الإشارة ظهرت عند <b>{num(p['entry'])}</b>، بس ما بدخل بالسوق — "
            f"بحط أمر عند <b>{num(limit)}</b> وباتنظّر يرجع السعر.\n"
            f"<i>هي طريقة الدخول المقيسة: نبيع الارتداد، ما منتصف النطاق. "
            f"إذا ما رجع خلال {PULLBACK_WINDOW} شمعة، بلغي الأمر.</i>")


def _settle_and_narrate(tg: Telegram, allow: set[str], seen: dict) -> None:
    """Announce the book's own closures and the in-trade warnings.

    Shared by both paths so a held position never goes quiet: under PLAYBOOK_ONLY
    everything else stands down, but a stop or a target that lands is still an
    event the owner is holding money against.
    """
    for t in all_trades():
        st = t["status"]
        was = seen.get(t["id"])
        if was is None:
            # A trade we have never seen: it predates this run (restored from
            # the pinned journal) or was opened outside this loop. Record its
            # status and stay SILENT -- a restart must not replay the whole book
            # as fresh closures. A trade still OPEN at boot is recorded "open",
            # so the close that happens AFTER boot is still announced. This is
            # the same "first look is an observation, not an event" rule the
            # other watches use; the old default of "open" made every restored
            # closed trade look like it had just closed.
            seen[t["id"]] = st
            continue
        if st != was:
            seen[t["id"]] = st
            # Every non-manual closure (the desk's own stop or target) is
            # announced here. A MANUAL close is announced by `close_trade`
            # itself, from whichever surface triggered it -- the chat button or
            # the web panel -- so it is skipped here and nowhere else. The old
            # rule skipped manual closes on the assumption that the button had
            # already sent the card, which left a close from the page silent.
            if st != "open" and t["result"] != "manual":
                for c in _public_chats(allow):
                    tg.send(c, _close_card(t))
                # The desk's OWN stop/target close is a phone event too. The
                # manual path rings through `announce_close`; this branch is the
                # one that never did, so a trade that ended by itself was silent
                # on every phone even though the audience got the card.
                _note_event("close", f"انحسمت الصفقة #{t['id']}",
                            _close_event_body(t), "/app?tab=trades")
                _push_doorbell()
    # In-trade monitoring runs AFTER settle, so it never narrates a trade that
    # this same cycle just closed.
    note = trade_watch(seen)
    if note:
        for c in _desk_chats(allow):
            tg.send(c, note, menu_reply_kb(c))


def _refresh_plans_quiet(tg: Telegram, allow: set[str], seen: dict,
                         fired: dict | None) -> None:
    """Keep the armed scenarios current, and say only what changed.

    Runs AFTER `plans_watch` and after the trade it may have taken, so a plan
    that just fired is never re-pointed out from under the trade it produced.
    `spent` is the latch map plans_watch already keeps: a plan whose trigger has
    not been detected yet is not touched, because moving it would steal the event
    it was armed for.
    """
    with suppress(Exception):
        spent = set((seen.get("plans") or {}).keys())
        just = {fired["plan"]["id"]} if fired else set()
        moved = refresh_plans(spent=spent, skip=just)
        if moved:
            live = fired["live"] if fired else (read_market().get("live") or 0)
            for c in _desk_chats(allow):
                tg.send(c, _refresh_msg(moved, live))
        # The desk's OWN scenarios. Runs AFTER refresh_plans so a plan it just
        # moved is not regenerated in the same cycle, and after `plans_watch` so
        # a plan that just fired is never replaced out from under its trade.
        # `refresh_auto_plans` returns only the NEW scenarios, so an unchanged
        # read sends nothing -- the owner asked to speak only on change.
        added = refresh_auto_plans()
        if added and _auto_plans_msg_due(seen, time.time()):
            live = read_market().get("live") or 0
            for c in _desk_chats(allow):
                tg.send(c, _auto_plans_msg(added, live))
        # (When PINNED_ON, `refresh_auto_plans` above stands down and this is
        # the only writer of the book.)
        # THE PINNED FOUR. Its own pass, because it has a different job: not
        # "arm anything new the tape offers" but "keep these four, and rewrite
        # them ONLY when a zone changed or a scenario delivered". It runs after
        # `refresh_auto_plans` so it sees the set that pass produced, and it
        # speaks only when it actually moved something.
        if PINNED_ON:
            pin_moved = sync_pinned_plans()
            if pin_moved and _auto_plans_msg_due(seen, time.time()):
                live = read_market().get("live") or 0
                for c in _desk_chats(allow):
                    tg.send(c, _pinned_msg(pin_moved, live))


def desk_tick(tg: Telegram, allow: set[str], seen: dict) -> None:
    """One cycle: settle, announce, and maybe open. Split from the loop so it
    can be tested without a network or a live clock."""
    # Re-read the allow list every cycle: a chat added by the poller (someone
    # new typing /start) must receive the desk's trades, and this set is a
    # snapshot taken at boot -- without this the new chat gets a greeting and
    # then silence forever.
    allow |= load_allow()
    grade()
    # The master switch, first and alone: EVERY message below is unprompted, so
    # one flag stops them all. It also stops a trade being OPENED, because a
    # silent entry is worse than no entry -- the owner would hold a position he
    # was never told about.
    if alerts_are_off():
        return
    # PLAYBOOK-ONLY: the daily analysis is the ONE read that keeps going out,
    # because it is the SOURCE -- section 11 of it is what arms every scenario
    # below. Everything else the owner retired: the day's record, the open bell,
    # the confirmed break, the level and support watches, the watch points, the
    # gate and trend flips, the entry approach, the news and its prep/result
    # cards, the in-trade warnings. The book itself keeps settling and its own
    # closes still speak -- a position he holds must never go quiet on him.
    if PLAYBOOK_ONLY:
        maybe_daily_analysis(tg, allow)
        # A close is a FACT about money the owner is holding, so it speaks above
        # the kill switch -- the same ordering the full desk uses.
        _settle_and_narrate(tg, allow, seen)
        if desk_is_silenced():
            return
        fired = plans_watch(seen)
        if fired:
            _take_plan(tg, allow, fired)
        _refresh_plans_quiet(tg, allow, seen, fired)
        return
    # The day's record goes out on the market's close, before the silence
    # switch: it is a fact about the day, not a trade decision, so the owner
    # still gets it when auto-trading is off.
    maybe_daily_report(tg, allow)
    # The open bell: the mirror of the close report. Same reasoning -- a fact
    # about the market, so it speaks before the silence switch.
    maybe_open_bell(tg, allow)
    # The full daily read, morning and evening. Same reasoning: a fact about the
    # market, so it speaks before the silence switch.
    maybe_daily_analysis(tg, allow)
    # THE CONFIRMED-BREAK CARD. Runs FIRST among the level watches and, in
    # confirm-only mode, is the ONLY one that speaks about levels: the owner
    # asked to hear the event that survives a bar close, not the approach or the
    # intrabar pierce. `confirm_watch` returns None when the mode is off, so this
    # costs one branch when it is not in use.
    #
    # It goes to EVERYONE allowed (`_public_chats`), not to `_alert_chats`: the
    # owner asked for the confirmed break to be the one thing the whole bot
    # hears, alongside the trades and the daily read. Every other level watch
    # stays his alone -- this card is the shared surface. Its dollar figures are
    # the engine's own windows ($8-12 risk, $15-20 target), not his balance, so
    # sharing it does not leak his account.
    note = confirm_watch(seen)
    if note:
        for c in _public_chats(allow):
            tg.send(c, note, menu_reply_kb(c))
    # In confirm-only mode the chatter stands down: an approach (`entry_watch`)
    # and an intrabar crossing (`levels_watch`) are exactly the "not confirmed"
    # messages the owner asked to stop receiving. `support_watch` stays because
    # its break IS a 15m close -- the same evidence, from the desk's own latched
    # support, and it names a level the confirm set may not carry.
    if not CONFIRM_ONLY:
        # The support watch runs before the silence switch: a level breaking is a
        # fact about the market, not a trade decision, so the owner still hears it
        # when auto-trading is off.
        note = support_watch(seen)
        if note:
            for c in _alert_chats(allow):
                tg.send(c, note, menu_reply_kb(c))
        note = levels_watch(seen)
        if note:
            for c in _alert_chats(allow):
                tg.send(c, note, menu_reply_kb(c))
    note = watch_points_watch(seen)
    if note:
        for c in _watch_point_chats(allow):
            tg.send(c, note, menu_reply_kb(c))
    note = gate_watch(seen)
    if note:
        for c in _alert_chats(allow):
            tg.send(c, note, menu_reply_kb(c))
    note = trend_watch(seen)
    if note:
        for c in _alert_chats(allow):
            tg.send(c, note, menu_reply_kb(c))
    # `entry_watch` is the APPROACH alert ("price is near a sell zone") -- the
    # clearest example of what the owner does not want in confirm-only mode: it
    # fires before anything happened. `gate_watch` (a 15m EMA close) and
    # `trend_watch` (a direction flip, rate-limited) are bar-close / structural
    # facts with their own cooldowns, so they stay.
    if not CONFIRM_ONLY:
        note = entry_watch(seen)
        if note:
            for c in _alert_chats(allow):
                tg.send(c, note, menu_reply_kb(c))
    # The news alert runs before the silence switch too: an important headline
    # is a fact about the market, not a trade decision, so the owner still
    # hears it when auto-trading is off.
    note = news_watch(seen)
    if note:
        for c in _alert_chats(allow):
            tg.send(c, note, menu_reply_kb(c))
    # The pre-event prep alert: a fact about the calendar, not a trade decision,
    # so it also runs before the silence switch.
    note = news_prep_watch(seen)
    if note:
        for c in _alert_chats(allow):
            tg.send(c, note, menu_reply_kb(c))
    # The result alert: when a prepared print LANDS, say the number and what
    # price did. A fact about the market, so it also runs before the switch.
    note = news_result_watch(seen)
    if note:
        for c in _alert_chats(allow):
            tg.send(c, note, menu_reply_kb(c))
    _settle_and_narrate(tg, allow, seen)
    if desk_is_silenced():
        return
    # THE ARMED PLANS. The owner's own scenarios, taken as TRADES: "بياخد صفقة
    # منو وبسجلها وبراقبها". BELOW the kill switch, unlike the level watches
    # above it: those report facts, this OPENS A POSITION. A silenced desk that
    # still armed a trade would be the one thing `DESK_AUTO=0` must never do --
    # the switch he reaches for to stop trading has to stop ALL trading.
    # Detection (`plans_watch`) and execution (`_take_plan`) are separate so the
    # gates can refuse without the latch being spent on a trade that never
    # happened.
    fired = plans_watch(seen)
    if fired:
        _take_plan(tg, allow, fired)
    _refresh_plans_quiet(tg, allow, seen, fired)
    # PLANS-ONLY: the book now closes here. Everything below is the engine
    # taking its OWN trades -- the day cap announcement, the rest clock, the
    # pullback parking, the immediate entry with its pre-trade note. The owner
    # said "مايتداول غير عسيناريوهاتي يلي حطيتها", so none of it may run.
    #
    # This is a RETURN, not a deletion: the engine's reads still serve the map,
    # the analysis card and `plan()` -- the surfaces that TELL him what the
    # market is doing. He asked the bot to stop TRADING on its own, not to stop
    # LOOKING. `PLANS_ONLY=0` restores the old desk.
    if PLANS_ONLY:
        return
    # The daily cap first: if the session already opened MAX_TRADES_DAY trades,
    # nothing more is taken today whatever the signal says. Announced once.
    if MAX_TRADES_DAY and trades_opened_today() >= MAX_TRADES_DAY:
        if seen.get("day_cap") != today_key():
            seen["day_cap"] = today_key()
            for c in _desk_chats(allow):
                tg.send(c, f"🛑 <b>وصلنا حد اليوم</b> — {MAX_TRADES_DAY} صفقات. "
                           "ما رح افتح غير بكرا.")
        return
    # The rest gap: after a close, wait before the next entry. A close is an
    # event, so the wait is announced ONCE (keyed on the ready minute), not
    # every cycle -- the desk speaks only when something changes.
    ready = _rest_until()
    if ready is not None:
        mins = max(1, int((ready - datetime.now(UTC)).total_seconds() // 60) + 1)
        key = f"rest:{ready.isoformat()}"
        if seen.get("rest_key") != key:
            seen["rest_key"] = key
            for c in _desk_chats(allow):
                tg.send(c, f"😌 <b>راحة بعد الصفقة</b> — بستنّى ~{mins} دقيقة "
                           "قبل ما آخذ التالية. بدي صفقة صحيحة، مو مستعجل.")
        return
    seen.pop("rest_key", None)
    pc = plan_check()
    # The pullback entry path: park a limit and wait for the retrace. It runs
    # even when the plan is None, so a parked order still fills or expires on a
    # cycle where no fresh signal fires. When it has handled the cycle, the
    # immediate-entry path below must not also run.
    if ENTRY_MODE == "pullback" and _desk_pullback(tg, allow, seen, pc):
        return
    p = pc["plan"]
    if p is None:
        return
    op = open_trades()
    conflicts = [t for t in op if t["direction"] == p["direction"]]
    t0 = conflicts[0] if conflicts else (op[0] if op else None)
    why = None
    if len(op) >= MAX_OPEN:
        # The book is full: that is the whole reason, and it does not drift as
        # the price moves, so one message stands until a trade closes.
        why = "full"
    elif conflicts:
        if not _in_profit(t0):
            why = "flat"
        elif _winning(t0):
            why = "mature"
        elif not p["strong"]:
            why = "weak"
    if why is not None:
        # Speak once per open trade per reason: a standing refusal is not a
        # change, and repeating it every cycle is the spam the desk must avoid.
        key = f"refuse:{t0['id']}"
        if seen.get(key) != why:
            seen[key] = why
            for c in _desk_chats(allow):
                tg.send(c, _no_second(p, t0, why))
    else:
        # The heads-up BEFORE the trade: what is about to be taken and WHY, so
        # the owner hears the reason from the conditions, not from a trade that
        # is already open. Sent once per fresh plan (keyed on the entry price so
        # a drifting signal does not repeat it).
        head_key = f"pre:{p['direction']}:{p['entry']:.1f}"
        if seen.get("pre_key") != head_key:
            seen["pre_key"] = head_key
            for c in _desk_chats(allow):
                tg.send(c, _pre_trade_note(p))
        tid = _write_plan(p)
        row = next(x for x in all_trades() if x["id"] == tid)
        seen[tid] = "open"
        for c in _public_chats(allow):
            tg.send(c, _open_card(p, row))


def desk_loop(tg: Telegram, allow: set[str], every_min: int = 2,
              stop: threading.Event | None = None) -> None:
    """The desk that trades its own book, then narrates.

    Every cycle runs desk_tick: settle first, so a book that just cleared a
    trade may open a fresh one the same minute; then decide and, if a plan is
    valid, open it and tell the owner. The loop speaks only on an event -- an
    opened or closed trade -- so a quiet market stays quiet. Every auto-opened
    trade carries a stop, so it is graded exactly like the owner's own.
    """
    seen: dict = {}
    while not (stop and stop.is_set()):
        try:
            desk_tick(tg, allow, seen)
        except Exception as exc:  # noqa: BLE001 - the desk must not die mid-cycle
            print("desk_loop:", exc, flush=True)
        time.sleep(max(30, every_min * 60))


def _auto_plans_msg_due(seen: dict, now: float) -> bool:
    """May the desk announce its own scenarios this cycle? Pure, so a test can
    pin the rule without a clock.

    The BOOK is refreshed on every cycle regardless -- a scenario the tape has
    left is re-pointed whether or not a word goes out. This gate is only about
    the message, because "تحديث حسب السوق" asked for fresh scenarios, not for a
    running commentary on them.
    """
    last = seen.get("auto_plans_msg_at")
    if last is None:
        seen["auto_plans_msg_at"] = now
        return True
    if now - float(last) < AUTO_PLANS_MSG_MIN * 60:
        return False
    seen["auto_plans_msg_at"] = now
    return True


def _ayzr_plan_due(elapsed_s: float, moved: float, atr: float | None) -> bool:
    """Is a fresh plan push due? Pure, so a test pins the rule with no sleep.

    A plan goes stale when PRICE moves, so the trigger is distance, bounded by a
    floor (never nag faster than the floor) and a ceiling (never go silent past
    it, so the owner always gets a heartbeat even in a dead tape).
    """
    if elapsed_s >= AYZR_PLAN_MAX_MIN * 60:
        return True
    if elapsed_s < AYZR_PLAN_MIN_MIN * 60:
        return False
    if not atr:
        return False
    return moved >= AYZR_PLAN_MOVE_ATR * atr


def _card_ping_stamp() -> float:
    """When the last heartbeat went out, 0.0 when there is no record."""
    try:
        return float(json.loads(CARD_PING_PATH.read_text()).get("at") or 0.0)
    except (OSError, ValueError, TypeError):
        return 0.0


def _card_ping_mark(at: float) -> None:
    """Remember the send. A write that fails only costs a repeated card."""
    try:
        CARD_PING_PATH.parent.mkdir(parents=True, exist_ok=True)
        CARD_PING_PATH.write_text(json.dumps({"at": at}))
    except OSError:
        pass


def _card_ping_due(elapsed_s: float) -> bool:
    """Is the heartbeat card due? Pure, so a test pins it with no sleep.

    A FIXED clock, deliberately: the owner asked for "بطاقة كل ساعتين", and the
    price-tied cadence he retired (`_ayzr_plan_due`) is the thing that used to
    nag him every time the tape twitched. One rule, one line, no drift.
    """
    return elapsed_s >= CARD_PING_MIN * 60


def card_ping_loop(tg: Telegram, stop: threading.Event | None = None) -> None:
    """Send the heartbeat card every CARD_PING_MIN minutes, market open only.

    The first card goes out at boot -- that is also the deploy check: if a
    deploy reached the service, the owner sees a card within a minute. While the
    master switch is off nothing is sent and the clock is NOT reset, so he gets
    a fresh card right after he re-enables alerts instead of waiting a window.

    A closed market resets the clock and stays silent: a weekend would otherwise
    be two days of identical cards with a dead price in them.
    """
    if not CARD_PING_ON:
        return
    # The clock is WALL time and it lives on disk, so a restart inside the
    # window (a crash, a redeploy) does not repeat a card the owner already got.
    last = _card_ping_stamp()
    booted = last > 0 and not _card_ping_due(time.time() - last)
    while not (stop and stop.is_set()):
        try:
            if not alerts_are_off() and (
                    not booted or _card_ping_due(time.time() - last)):
                text = card_ping()          # "" while the market is shut
                if text:
                    chats = _alert_chats(load_allow())
                    ok = sum(1 for c in chats
                             if tg.send(c, text, menu_reply_kb(c)))
                    # One line per card (every two hours): the only way to tell
                    # a delivered card from a card that died on a dead token.
                    print(f"card_ping: {ok}/{len(chats)} sent", flush=True)
                last = time.time()
                _card_ping_mark(last)
                booted = True
        except Exception as exc:  # noqa: BLE001 - one bad tick must not kill it
            print("card_ping_loop:", exc, flush=True)
        deadline = time.monotonic() + max(0.0, CARD_PING_STEP_S)
        while not (stop and stop.is_set()) and time.monotonic() < deadline:
            time.sleep(min(1.0, CARD_PING_STEP_S))


def ayzr_plan_loop(tg: Telegram, stop: threading.Event | None = None) -> None:
    """Push AYZR's plan on its own, on a PRICE-tied cadence.

    The owner asked for section 8 to reach him without a tap, "every hour or two
    as the market runs". A plan is not invalidated by a clock but by the PRICE
    walking away from the levels it was written against -- so the loop wakes
    each step, reads the CHEAP quote, and re-sends only when price has moved
    AYZR_PLAN_MOVE_ATR of a 1h ATR since the last send, floored at
    AYZR_PLAN_MIN_MIN and capped at AYZR_PLAN_MAX_MIN. Fast tape -> faster beat;
    dead tape -> the ceiling keeps a heartbeat. The full tape read (snapshot) is
    paid for ONLY when a send is due, not every tick.

    The FULL report is NOT pushed on the clock: it is the "why", and the owner
    only needs the why when it CHANGES. So when the engine's direction FLIPS
    (short <-> long <-> range) the loop sends the WHOLE report instead of the
    bare plan -- the report already ENDS with section 8, so the owner gets the
    plan plus the reason in one message, never the plan twice. The first send
    after boot seeds the direction, so a restart does not replay a report.

    Recipients are everyone on the bot (see `_ayzr_plan_chats`): the plan and
    the strategy are shared, and only the ENGINE -- the button, the panel, the
    private reads -- stays behind `may_use_ayzr`. A dead feed or
    a broken engine is swallowed so the loop cannot die on one bad tick.
    """
    if not AYZR_PLAN_PUSH:
        return
    chats = _ayzr_plan_chats()
    last_bias: str | None = None
    last_px: float | None = None
    atr: float | None = None
    # Seed the clock to NOW, not to 0.0. time.monotonic() is the HOST's uptime,
    # so a literal 0.0 made the first plan "due" only once the container itself
    # had been up for AYZR_PLAN_MAX_MIN -- on Render that is two hours of
    # silence after every deploy, and on a freshly booted host the loop never
    # sent at all. Elapsed is a duration, so it must be measured from boot-of-
    # the-loop.
    sent_at = time.monotonic()
    booted = False
    while not (stop and stop.is_set()):
        try:
            # Re-read the switch each wake, not once at boot: the owner taps the
            # panel and expects silence NOW, and this loop is the one nobody
            # remembers -- it pushed a plan card every 1-2h from its own thread.
            if alerts_are_off():
                time.sleep(min(5.0, AYZR_PLAN_STEP_S))
                continue
            import ayzr
            q = ayzr.quote()
            px = q.get("mid") or q.get("bid") or 0.0
            if px:
                if last_px is None:
                    last_px = px
                elapsed = time.monotonic() - sent_at
                moved = abs(px - last_px)
                # The FIRST plan goes out at boot (the owner should not wait a
                # window for the current read); after that it is the distance
                # rule alone.
                if not booted or _ayzr_plan_due(elapsed, moved, atr):
                    snap = ayzr.snapshot()
                    if snap.get("live"):
                        bias = snap.get("bias")
                        # A flip earns the full "why"; otherwise just the plan.
                        flipped = booted and bias != last_bias
                        text = (ayzr.report(snap) if flipped
                                else ayzr.plan_section(snap))
                        for chat in chats:
                            tg.send(chat, text, menu_reply_kb(chat))
                        # The plan is one of the things the audience is told
                        # about, so it rings the phones too -- otherwise the one
                        # message that says "here is today's plan" was the only
                        # shared event that stayed silent.
                        _note_event("plan", "📋 خطة AYZR", _plan_event_body(snap),
                                    "/app?tab=sig")
                        _push_doorbell()
                        last_bias = bias
                        atr = snap.get("a1h") or atr
                        last_px = snap.get("live") or px
                        sent_at = time.monotonic()
                        booted = True
        except Exception as exc:  # noqa: BLE001 - one bad tick must not kill it
            print("ayzr_plan_loop:", exc, flush=True)
        # Wake on a short step so a stop event is honoured promptly; the step is
        # a named constant so a test drives the loop fast.
        deadline = time.monotonic() + max(0.0, AYZR_PLAN_STEP_S)
        while not (stop and stop.is_set()) and time.monotonic() < deadline:
            time.sleep(min(1.0, AYZR_PLAN_STEP_S))


# ========================================================================
# entry points
# ========================================================================
def _supervise(name: str, fn, args: tuple,
               stop: threading.Event | None) -> None:
    """Run a loop and restart it if it ever dies.

    A host that gives no shell (Render) cannot restart a dead thread itself, so
    each loop is wrapped here: a thread that exits silently turns "the bot
    ignored me" into a mystery. Hosts that restart the process (Fly, a VPS) do
    not need this and start the loops directly.
    """
    while not (stop and stop.is_set()):
        try:
            fn(*args)
            print(f"{name} returned; restarting in 5s", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"{name} crashed: {exc!r}; restarting in 5s", flush=True)
        if stop is not None:
            stop.wait(5)
        else:
            time.sleep(5)


def start_desk(tg: Telegram, stop: threading.Event | None = None,
               supervise: bool = False) -> list[threading.Thread]:
    """Start the desk's background threads. THE one place they are listed.

    Every way of running the desk -- a VPS, Fly, or Render's web wrapper -- goes
    through here, so no entry point can forget a thread and quietly run a
    different bot. That bug already existed: `bot.py`'s own main() started only
    the trade monitor and never the auto-desk, so the "permanent bot for a VPS"
    in the README would watch trades and never open one.

    The desk trades its own book and narrates (this is the auto-trader, and it
    also does the trade monitoring); the backup keeps the journal in its pinned
    Telegram message. The POLLER is deliberately NOT here: the host starts it
    itself, because a VPS wants it in the main thread so Ctrl+C stops the bot,
    while Render wants it supervised like the rest. `supervise` wraps each loop
    in a restarter for a host that gives no shell (Render); a host that can
    restart the process itself (Fly, a VPS) leaves it off.
    """
    allow = load_allow()
    global _DESK_TG
    _DESK_TG = tg
    jobs: list[tuple[str, Callable[..., None], tuple]] = [
        ("desk", desk_loop, (tg, allow, 2, stop)),
        ("backup", backup_loop, (tg, 60, stop))]
    # The heartbeat card. Its own thread because its rule is a clock, not an
    # event: no watch in `desk_tick` can express "every two hours whatever the
    # tape does". Listed HERE, the one place the desk's threads live, so every
    # entry point (Render, a VPS, Fly) gets it.
    if CARD_PING_ON:
        jobs.append(("card_ping", card_ping_loop, (tg, stop)))
    # PLAYBOOK_ONLY: one voice per event. The fast watch re-announces the SAME
    # scenario twice (a provisional "fast" card and then the confirmed one), and
    # AYZR's own plan push is a second opinion on top of section 11. The owner
    # asked for one simple, professional stream, so both stand down and the
    # confirmed-bar path in `plans_watch` is the single announcement.
    if PLANS and not PLAYBOOK_ONLY:
        # The fast watch only exists when there is something to watch. It reads
        # the FORMING bar, so it hears a trigger in seconds instead of at the
        # frame boundary -- the owner's "بس تحقق شرط يخبرني فورا".
        jobs.append(("live_watch", live_watch_loop, (tg, allow, stop)))
    if AYZR_PLAN_PUSH and not PLAYBOOK_ONLY:
        jobs.append(("ayzr_plan", ayzr_plan_loop, (tg, stop)))
    threads: list[threading.Thread] = []
    for name, fn, args in jobs:
        target = (lambda n=name, f=fn, a=args: _supervise(n, f, a, stop)) \
            if supervise else fn
        t = threading.Thread(target=target, args=() if supervise else args,
                             name=name, daemon=True)
        t.start()
        threads.append(t)
    return threads


def token_state() -> str:
    """One line on the token, for --selftest. Proves reachability, not presence.

    A stale TELEGRAM_BOT_TOKEN is a non-empty string that 404s on every send, so
    a truthiness check printed "ok" for a dead token -- the diagnostic hid the
    very bug it existed to catch. MISSING / ok (@name) / DEAD are the only three
    honest answers.
    """
    t = token()
    if not t:
        return "MISSING"
    ident = token_identity(t)
    return f"ok (@{ident})" if ident else "DEAD (has a value, but getMe fails)"


def selftest() -> int:
    print("== token ==", token_state())
    print("== quote ==", quote().get("mid"), quote().get("marketState"))
    print("== frames ==", {tf: len(bars(tf, 50)) for tf in FRAMES})
    print("== analysis ==", card_analysis()[:120].replace("\n", " "))
    print("== recommend ==", card_recommend()[:120].replace("\n", " "))
    print("== ping ==", (card_ping() or "silent (market closed)")[:120].replace("\n", " "))
    print("== levels ==", card_levels()[:120].replace("\n", " "))
    print("== map ==", card_map()[:120].replace("\n", " "))
    print("== report ==", card_report()[:120].replace("\n", " "))
    print("== myread ==", card_myread()[:120].replace("\n", " "))
    print("== ayzr ==", card_ayzr()[:120].replace("\n", " "))
    print("== news ==", card_news()[:120].replace("\n", " "))
    print("== news_prep ==", card_news_prep()[:120].replace("\n", " "))
    print("== news_result ==", card_news_result_latest()[:120].replace("\n", " "))
    print("== scenarios ==", card_scenarios()[:120].replace("\n", " "))
    print("== gaps ==", card_gaps()[:120].replace("\n", " "))
    print("== plans ==", plans_listing()[:120].replace("\n", " "))
    print("== plan status ==", str([(s["plan"]["id"], s["state"])
                                    for s in plan_statuses()])[:120])
    print("== journal ==", journal_menu_text().replace("\n", " | "))
    print("== open ==", card_open()[:80].replace("\n", " "))
    print("== action ==", card_action().replace("\n", " | ")[:160])
    print("== alerts ==", alerts_guide().replace("\n", " | ")[:100])
    sw = support_watch({})
    print("== support ==", (sw or "silent").replace("\n", " ")[:120])
    print("== gate ==", (gate_watch({}) or "silent").replace("\n", " ")[:120])
    tw = trend_watch({"trend": "up", "trend_at": 0.0})
    print("== trend ==", (tw or "silent").replace("\n", " ")[:120])
    ew = entry_watch({})
    print("== entry ==", (ew or "silent").replace("\n", " ")[:120])
    cw = confirm_watch({})
    print("== confirm ==", (cw or "silent").replace("\n", " ")[:120])
    print("== open_bell ==", open_bell_text().replace("\n", " | ")[:140])
    # The charts: every frame is drawn, nothing is sent. A renderer that only
    # fails inside a Telegram upload is a renderer that fails in front of the
    # owner, so this exercises the same path -- build, not send.
    try:
        import chart_img
        _g = chart_img.gather()
        _imgs = chart_img.build(_g)
        print("== charts ==", " | ".join(
            f"{im['name']} {len(im['png']) // 1024}KB" for im in _imgs))
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not crash
        print("== charts == DEAD", type(exc).__name__)
    print("== news live ==", len(_news_fetch()) if NEWS_LIVE else "off")
    print("== trade parse ==", str(parse_trade("سجل شراء 4075 وقف 4069 هدف 4085"))
          .replace("\n", " ")[:120])
    # The panel's two new paths: the book it reads and the write it performs.
    # Both are exercised WITHOUT touching the journal -- trade_log only reads,
    # and open_trade is called on an input it must refuse, so the owner's book
    # is exactly as empty after --selftest as before it.
    try:
        log = trade_log()
        print("== trade log ==", f"open={len(log['open'])} "
              f"closed={len(log['closed'])} equity={log['equity']:.2f} "
              f"live={log['live']}")
    except Exception as exc:  # noqa: BLE001 - a diagnostic must not crash
        print("== trade log == DEAD", exc)
    ok, why = open_trade({"direction": "long", "entry": 1, "stop": 2})
    print("== panel trade guard ==", "ok (refused)" if not ok else "BROKEN",
          "|", why)
    return 0


def main() -> int:
    args = sys.argv[1:]
    _init_db()
    tok = token()
    if "--selftest" in args:
        return selftest()
    if "--score" in args:
        print(re.sub(r"<[^>]+>", "", card_score()))
        return 0
    if not tok:
        print("لا يوجد توكن — ضع التوكن في .tg_token", file=sys.stderr)
        return 2
    tg = Telegram(tok)
    if "--backup" in args:
        n = restore_journal(tg)
        ok = backup_journal(tg)
        print(f"restored {n}, backed up: {ok}, trades: {len(all_trades())}")
        return 0 if ok else 1
    if "--menu" in args:
        ok = tg.send(SEED_CHATS[0], dispatch("menu"),
                     keyboard_for("menu", SEED_CHATS[0]))
        print("menu published:", ok)
        return 0 if ok else 1
    if "--send" in args:
        allow = load_allow()
        for c in allow:
            print(c, tg.send(c, dispatch("menu"), keyboard_for("menu", c)))
        return 0
    print("polling @Ayzr1324_bot …")
    restored = restore_journal(tg)
    if restored:
        print(f"restored {restored} trades from the Telegram backup")
    stop = threading.Event()
    start_desk(tg, stop)
    auto = "off" if desk_is_silenced() else "on"
    print(f"marketdesk: auto-trade {auto}", flush=True)
    try:
        # The poller runs in the main thread so Ctrl+C stops the bot; the desk
        # and the backup were started as daemons by start_desk above.
        poll_forever(tg, stop)
    except KeyboardInterrupt:
        stop.set()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
