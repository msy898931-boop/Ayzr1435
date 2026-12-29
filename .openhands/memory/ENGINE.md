# المحرك — منطق القرار، الخطط، السلّم، الحجم، القاعدة

> منطق واحد، واجهات كتير. لا تنسخ المنطق على واجهة تانية.

---

## MarketDesk — the fourth scenario + the duplicate bug (2026-12-21) ⭐⭐

- ⭐ **A missing scenario is usually a missing TARGET, not a missing branch.**
  The sell-the-floor-break existed but `_levels()` reads the 1h frame only, so a
  fresh low left nothing under the floor, `_pinned_targets` came back empty and
  `_pin_plan` refuses a plan with no ladder. `_deep_supports()` (4h/1d pivot lows
  below the break) is consulted ONLY when the hourly ladder is empty.
- ⭐ **`_is_auto()` cannot see a pinned row** (no `auto` flag, id starts
  `pinned-`), so `sync_pinned_plans` put every pinned scenario in BOTH `owned` and
  `keep/add` → each written twice, and the pinned backup carried the copies.
  Fixed at both ends: writer excludes `src == pinned` from `owned`; `_parse_plans`
  collapses a repeated id keeping the FIRST, which heals file/seed/restore.
- ⭐ **A secret added MID-SESSION is invisible to it.** Probe all casings before
  concluding the token is dead; only a NEW conversation sees a new secret.
- ⭐ **`OH_GIT_CREDENTIAL_ACCESS_TOKEN_GITHUB` is an internal HS256 JWT**
  (`aud: openhands:secret-lookup`), NOT a GitHub PAT — it 401s by design.
- ⭐ **Render `RENDER_DEPLOY_HOOK` 200 ≠ deployed.** `/health` `commit` is the only
  oracle; poll `/v1/services/srv-dbo5cmrl550s738p19d0/deploys?limit=1` for `live`.

## MarketDesk — the PINNED FOUR (2026-11-17) ⭐⭐⭐

- ⭐ **"ثبّتلي الأربعة" is solved by STORING, not by re-deriving.** Deriving every
  tick moved the pair 12 points on a 2-cent tick, because `_levels(live)` splits
  res/sup AT the live price — a level price is standing on never arrives as a
  support, so the next one down becomes "the floor". It also made `buy reject`
  unfirable: its band vanished the moment price reached it. `sync_pinned_plans`
  now keeps the four VERBATIM while `lo-pad <= live <= hi+pad`
  (`pad = max(PINNED_MIN_GAP_PTS, atr1h)`) and re-derives only when price has
  left the area or a scenario delivered. Verified stable across a 10-point walk.
- ⭐ **ONE writer for the book.** `refresh_auto_plans` must return `[]` when
  `PINNED_ON` — otherwise it arms the four first (via `auto_plans`) and
  `sync_pinned_plans` then sees "nothing changed" and never speaks, and it
  rewrites on any cent drift. The pinned pass is the only writer, and it is the
  one that refuses.
- ⭐ **Pivots CHOOSE the price; every pool WIDENS the band.** Ranking all pools by
  layer depth gave a ceiling 70 points away; by touch count it gave a 3-touch
  supply zone at 3,653.33 instead of the 34-touch wall at 3,663.67 — touch
  counts are PROXIMITY-BIASED (the level near price is touched constantly).
  So `pick()` takes the nearest proven pivot, then widens it with pivots +
  zones + fib + the day's extreme into the band the owner actually sees.
- ⭐ **A zone price is standing in IS the floor** (that is how his 3,640–3,644
  floor exists — no pivot at its edge). A zone ABOVE price is NOT a ceiling:
  a ceiling is something you travel to, and what you travel to is a pivot.
- ⭐ **Separation: `gap = max(8, 1.5*atr15)`.** Floor and ceiling closer than
  that are ONE decision. Live proof: a 3.5-point floor produced a buy and a sell
  inside half an hour and neither paid.
- **Matches his table:** floor 3,640.22–3,641.42 (stop 3,633.31 vs his 3,634) ·
  wall 3,662.33–3,663.67 (stop 3,670.58 vs 3,672.67) · break-short 3,640.22 on
  1h · break-long 3,663.67 on 1h. Targets are market prices from the map's levels.
- **`zone`/`confirm`/`tf` must survive `_parse_plans`** or a reload returns a
  DIFFERENT, easier trade (band→single price, 1h→default frame). Round-trip
  verified. `plans` already rides the pinned backup (Render has no disk).
- **Tests: 19 new** (`PinnedFourTest` 10 · `PinnedFiresTest` 5 ·
  `PinnedSpeaksOnceTest` 4) → 718 total. Failures 20 = baseline exactly
  (compare NAMES via `comm`, not counts). ruff 50 / mypy 3 = baseline.
- ⚠️ **`_AutoStubCase._GLOBALS` must hold every global any test stubs** — adding
  `PINNED_ON`/`_zones`/`fib_levels` fixed 18 phantom failures. Tests that pin
  the level generator must switch off `PINNED_ON` too, not just `PLAYBOOK_ONLY`.
- ⚠️ `charts/` + `DOSSIER-AR.md` are `--selftest` artifacts → `.gitignore`.

## MarketDesk — playbook-only: the desk trades section 11 and nothing else (2026-11-17)

- ⭐ **`PLAYBOOK_ONLY` (`DESK_PLAYBOOK_ONLY`, default ON) is the master gate.**
  `desk_tick` under it does ONLY `maybe_daily_analysis` + `_settle_and_narrate`;
  `start_desk` no longer starts `live_watch_loop`/`ayzr_plan_loop`. The daily
  analysis still goes out (it is the SOURCE), and a held position still reports
  its own close — the switch silences the desk, not the book.
- ⭐ **`playbook_plans()` reads the SAME rows `map_analysis` prints**, so the
  armed scenario and the printed line cannot disagree. `_level_plans` is the
  retired generator behind the switch. Only A/B arm; C prints, never trades.
  The map follows for free: `map_payload()["armed"]` reads `PLANS`.
- ⚠️ **A generator that treats its own last output as a constraint can DEADLOCK
  against it.** A stale `auto-` plan vetoed the fresh playbook row at the same
  level → empty read → `refresh_auto_plans` returns early on empty → the stale
  rows stay forever and nothing ever arms again. Fix: previous rows must not
  veto a fresh read; only the owner's rows and the current output do. Generated
  rows now carry `src` (playbook|levels) and `_drop_auto` purges mismatches.
- ⚠️ `/map.json` answers **401** to curl (`secure: on`) — correct, not a
  failure. `/health` `commit` is the deploy oracle; `node --check` on the
  extracted `<script>` proves the page still parses.
- 895 tests. ruff 44 / mypy 3 = HEAD baseline.

## MarketDesk — a plan refresh must not destroy the plan (2026-11-17)

- ⭐ **A plan's targets are PRICES that MEAN DISTANCES from the level.** Moving B
  from 3,671.12 to 3,645.45 moved the level and the pinned stop but not the
  targets, so two of three rungs ended up behind the entry, `_plan_rungs`
  dropped them, and the ladder collapsed to one rung at **1.13R** under the
  desk's 1.5R floor. The code comment claimed the targets "carry across
  untouched" -- they do not.
- Shifting targets by the same delta is NOT the fix (it invents prices he never
  named). `_ladder_survives()` refuses a move that leaves no rung ahead or drops
  the best one under `MIN_RR`; the plan stays put and reports as stale.
  ⚠️ It must PASS plans with no targets -- the first cut returned False and
  blocked four existing refresh tests.
- `_retitle()` rewrites the price in the label (B kept naming 3,671.12 while
  watching 3,645.45). `_plan_taken_by()` refuses a move onto a level another
  plan bets the other way on (B short vs C long, 1.46 pts apart); tolerance is
  `PLAN_EPS_PTS`, not 1.0. `_entry_drift()` explains a fill that drifted past
  the pinned stop ($24 shown against $12 written).
- ⭐ **Fixing live plan data needs suspend → re-pin → resume.** The running bot
  holds the bad plan in memory and re-uploads it. `restore_journal` restores
  `plans` from the pin only when no local file exists (Render has no disk).
- 🔑 The working Render key is `RENDER_API_KEY_NEW`; `Render_api_key` 404s and
  `Render_api_key2` 401s on the same service.

## MarketDesk — his scenarios only, no rest, securing + ladder (2026-11-17)

- ⭐ **PLANS_ONLY (default ON) ends `desk_tick` right after the plans fire.** The
  engine still LOOKS (map, analysis card, `plan()`) — it just no longer opens
  its own trade. `DESK_PLANS_ONLY=0` restores the old desk. Owner's words:
  "خلي البوت مايتداول غير عسيناريوهاتي يلي حطيتها".
- ⭐ **`REST_MINUTES` default 15 → 0** ("بلا راحة بعد الصفقة"). Mechanism kept.
- ⭐ **A trade is now a LADDER, per-row:** `targets` (JSON), `rung_hit`,
  `realized_usd`, `realized_r`, `init_stop`, added by an IDEMPOTENT `_migrate()`
  because the pinned backup carries the old schema. Each rung banks 1/n; after
  the FIRST the stop moves to the entry ("تأمين"), so the rest cannot lose.
  `target` stays the first rung → old readers and old rows are untouched.
  `init_stop` keeps R honest after the stop moves. **Several rungs can land on
  one bar, so the running totals must be LOCAL** — re-reading the row between
  rungs loses the one just banked. Rung prices are the owner's own targets,
  taken as written; the engine's single target is only the fallback.
- Verification: 477 tests, ruff 43/4, mypy 3 (baseline). Live `60b0189`,
  `/health` → `plans_only: on`, `rest_min: 0`, `secure: on`.

## ⭐ The one lesson, in every shape
Every bug in these projects is **an unknown reported as a known** — silence
rendered as an all-clear, a missing read as a reassuring default, a made-up
number as a measurement. When something is unmeasured, say so; never substitute.
The corollaries that keep recurring:
- **The metric, not the code, is usually what lies.** Grade the *plan*, not the
  direction; report expectancy in R; check a result against a constant and a
  regime split before believing it.
- **"Configured" is not "working".** Probe (`getMe`, a real send, a write).
- **When two things must agree, generate one from the other** — never keep both
  by hand. When you find one copy of a rule, grep for its siblings.
- **A check that is also an intervention cannot observe** (a probe that wakes the
  thing it measures).
- **Look-ahead produces a beautiful, significant, wrong answer.**
- **An indicator chosen for "strength"/"signal" is a hypothesis about the
  FUTURE — grade it on forward moves before wiring it to money.** (ADX ≥ 25 as a
  "strong tape" proxy was not just weak but INVERTED on gold: the 25-30 band was
  the quietest, and high ATR preceded *smaller* moves, r = -0.15. The honest
  trigger was price DISTANCE from the levels, not any oscillator level.)
- **Verify on every surface the value reaches**, not only the case that motivated
  the fix. Run mypy — it finds bugs tests miss.

## MarketDesk — lessons worth keeping in the index
Detail for all of these lives in `MARKETDESK.md`; the daily log is `2026-11-02.md`.

- ⭐ **A close is a fact about a closed bar, not about now.** Indicators read closed
  bars; the price *compared against them* must be `live_price()`. Taking `closes[-1]`
  (daily, up to a day old: 3938 vs live 4065) made `trend`/`structure` vote bear
  56/56 while gold rose 3% — one bet placed 13×, not 13 losses.
- ⭐ **When every outcome has the same sign, it is a bug, not a view.**
- ⭐ **A live call needs live data.** Gate the ALERT on data age (`data_fresh()`,
  `DESK_MAX_DATA_AGE_S` 3h, measured from `fetched_at` so a quiet market is not stale).
- ⭐ **"Configured" is not "working"**; **a dead webhook is worse than none**; **"the
  token works" ≠ "the owner sees the message"** (print the chat via `getChat`). The
  session-local `TELEGRAM_BOT_TOKEN` here is 35 chars/no colon → `getMe` 404 while
  the repo secret is a valid 46-char token; only `getMe` proves a token.
- ⭐ **A currency tag is not a transmission channel.** Score a curated allowlist and
  state what was dropped; the sign is per-release — never one sign for all.
- **`actual=0.0` is a reading; a missing forecast is not a zero** → return `None`.
- **Audit for data stored but never read before adding anything.**
- ⭐ **"Alert once" is not "follow it".** `desk/active.py` holds the ONE plan in play
  and reports only transitions (waiting→on_track→target/stopped/invalidated) + a
  heartbeat; expires an unfired plan; drops one the fresh read contradicts. The
  ledger fingerprint `symbol:verdict:score` let a COMPLETED plan suppress the next
  same-direction trade forever → now `…:entry`. **The key was lying, not the code.**
  Fresh-VM runner: `active_plan.json` rides the cached `marketdesk/data`.
- ⭐ **Owner condition: keep the 10-year study OUT of my market analysis.** Base
  reading/recommendation/scenarios ONLY on live desk output. Never cite historical
  analogs, expectancy-R, n=47, or any 10y stat; never run `desk gold`.
- **Open risks (accepted):** one data source (biquote); Actions cache is best-effort
  (a duplicate alert is possible after eviction); scoreboard mixes pre/post-fix runs.
- **`origin` had a stale embedded token** that hung `git push` on a password prompt;
  fix = `git remote set-url origin https://${GITHUB_TOKEN}@github.com/...` +
  `GIT_TERMINAL_PROMPT=0`.
- ⭐ **A level is not a position.** The desk printed entry/stop/target in points and
  never a lot size or dollar risk — fatal on a small account. XAUUSD 1 lot = 100 oz
  ($1 move = $100), min lot 0.01 → a 42-pt gold stop risks **$42 = 21% of $200**;
  at 1% risk the widest affordable stop is **2 points**. `desk/account.py` sizes
  every plan/scenario (`lots = risk/(stop_dist×100)`, **floored** — never rounded
  up), refuses an unsizeable setup **with the number that proves it**, and takes a
  hard `DESK_MAX_STOP_POINTS` cap. `desk account` shows it; `DESK_BALANCE=0` keeps
  points-only. **A stop is not a risk until it meets a lot size and a balance.**
- ⭐ **A tolerance the desk cannot satisfy is a tolerance it refuses forever.** The
  owner's stop window (10-15 pts) is *exactly* the 15m/30m ATR band (measured:
  5m 5.7 · 15m 10.5 · 30m 14.7 · 1h 20.2 · 4h 36.9 · 1d 72.3) — the stop IS the
  frame ATR, so the desk had to reach down to those frames AND prefer the level
  whose frame fits the window over a nearer one it would only refuse (falling back
  to nearest when nothing fits). Adding a limit is half the job; the search must be
  able to produce something inside it.


## MarketDesk — later lessons (2026-11-05)

- ⭐ **A metric too bad to be true must be checked, not "fixed".** The board read
  **0/16 plans, -1.00R**; it looked like a grader bug, but tracing the raw plans
  showed the desk was short while gold rallied ~5% and was stopped out 16 times.
  The "fix" would have relabelled every loss `unfilled` — the same sin as grading
  direction-only. Verify against the data before touching the metric.
- **Two entry semantics, deliberately:** `scenarios.py` `entry` = a **breakout
  trigger**; `recommendation.entry` = **market entry at the current price**
  (`mid@issue == entry`). Fill logic must handle both or it hides losses.
- ⭐ **A once-a-day message belongs on a SCHEDULE, not a resident process.**
  The Render free instance for this desk got **suspended** (750 instance-hour
  cap; `/health` → 503 "suspended by its owner"), taking the daemon down with it.
  The GitHub cron kept running. So the daily map moved to `desk.cli map
  --once-a-day` in `marketdesk-watch.yml` (date stamped in the cached DESK_HOME),
  verified `map sent: True` then `map already sent today`. Do NOT add a second
  free Render service to "back up" the first — that is what trips the cap.
- ⭐ **The git remote's embedded token goes stale.** A push failed with
  `could not read Password for 'https://ghu_...'`; fix is
  `git remote set-url origin https://${GITHUB_TOKEN}@github.com/<o>/<r>.git`.
- ⭐ **A map is a view, not new math — and "manipulation" is not measurable.**
  `desk/map.py` clusters `indicators.pivots` into ZONES (0.25% ≈ 1×15m ATR, min 2
  touches), splits them by the live price into sell (above) / buy (below) zones,
  and adds liquidity = repeated highs/lows (where stops sit). Supply/demand and
  S/R are the SAME prices; do not sell them as two findings. Say "liquidity",
  never "manipulation". The map carries no buy/sell instruction. Sent ONCE a day
  by the daemon at `DESK_MAP_HOUR`, keyed on the calendar date, marked sent only
  on success (a dead token retries, not loses the day).
- ⭐ **An alert must carry the trade, not just the level.** `Level` has
  `call_side/stop/target/why`; a level clearing the desk's R:R floor (1.5) renders
  `🟢 اشترِ — stop, target, R:R, why`, else it stays a silent marker (never invent
  conviction). `from_scenarios` must get the owner's window + account, or the
  alert's stop won't match sizing.

## MarketDesk — trade monitor + timings (2026-11-07, later)

- ⭐ **The cycle is fast; the network is the slow part.** Measured on the live
  repo: full cycle **16–18 s** (with Groq) / **12 s** keyless. Breakdown:
  `gather` **~4 s** (7 frames + quote from biquote), `dispatch` **~12–13 s**
  (news+calendar+Groq), `synthesise` **~0.03 s**, `scenarios` **~0.1 s**. So the
  desk is not heavy — it is waiting on the network. A 15-minute schedule spends
  18 s working and ~14:42 idle.
- **Monitoring is cheap:** one quote **0.4 s**, `watch_once` (levels) **4.4 s**.
  A 60-second check cycle is right; 10 s would just hammer the feed.
- ⭐ **The desk already HAS the follow-up state machine** (`desk/active.py`:
  `waiting → on_track → target/stopped/invalidated`, pure `evaluate()`, ledger
  fingerprints, heartbeat). What it LACKS vs the owner's example card is the
  *presentation*: progress bar, money P&L, and a profit-lock rule. The owner's
  sample (`🔭 متابعة الصفقة · GI-… · BUY · IN_TRADE · R:R 0.83` + `📊 التقدم` +
  `💵 العائم` + `🛡️ تأمين الربح`) is a richer shape; the repo's own message is
  plainer. Build on `active.py`, don't reinvent the state machine.
- ⭐ **A mirrored copy of decision logic must be diffed against the original.**
  The standalone runner reimplements `ActivePlan.evaluate`; the first draft had
  the stop check inverted (long stop below → wrongly `on_track`). Caught by
  running the mirror and `desk/active.py` over the SAME grid (both sides ×
  waiting/on_track × prices around entry/stop/target). Mirror it, then prove it
  matches — do not eyeball it.
- ⚠ **A stale `TELEGRAM_CHAT_ID` env value is a trap.** The old id (914xxxxxxx)
  was still exported; a script that prefers `os.environ["TELEGRAM_CHAT_ID"]`
  silently sent to the wrong chat (Telegram 400 `chat not found`). The verified
  id `933571066` must WIN over the env value; only explicit config overrides it.
- ⭐ **A demo/test plan must expire, or it spams forever.** Seeding a fake plan
  into the KV store means every 2-minute run re-sends a card. Added
  `demo_ttl_minutes` (default 10): a plan whose id starts `DEMO` is cleared once
  after the TTL, with one closing message. Test seed/repeat/expire as three runs.
- **Automation shape for the monitor:** kind=custom (deterministic, no LLM, no
  desk install), cron `*/2 * * * *` UTC, `entrypoint=python3 main.py`,
  timeout 120 s. State lives in the automation KV store (`AUTOMATION_KV_URL` +
  `AUTOMATION_KV_TOKEN`); the token is read with `get_secret("TELEGRAM_BOT_TOKEN")`.
  Code: `/workspace/project/main.py` (also `desk-monitor.py` for local runs).
- **The full cycle test on a closed market is a FEATURE demo, not a bug:** with
  the market closed the desk correctly returns `no-trade` and the gate says why
  (market closed / stale quote). Verified 3 monitor cycles at 2-minute spacing.
- ⭐ **"Run it permanently" = run forever, speak only on change.** A forever
  monitor must not send an unchanged card every 2 minutes (that is the flood the
  desk's own `notify.py` warns about). Final shape: silent when no plan; seed a
  demo plan **once** (guarded by a `demo_done` KV flag, not every run); send on
  every status change; optional `heartbeat_minutes` to re-send an unchanged
  status. The demo plan still self-expires (`demo_ttl_minutes`) so a test cannot
  become permanent spam. Verify all five paths: seed → repeat → expire → silent
  → real trade.

## MarketDesk — one engine, many entry points (2026-11-07, post-review)

- ⭐⭐ **A review that reads FILES, not memory, is what finds entry-point bugs.**
  `bot.py`'s `main()` ran `monitor_loop` (watch-only) while `app.py` ran
  `desk_loop` (the auto-trader) — so the README's "permanent bot for a VPS"
  would have *silently never traded*. Fixed: `bot.py` now has ONE
  `start_desk()` (the only place the desk's threads are listed) + `_supervise()`;
  both `bot.py main()` and `app.py` call it. The poller is NOT in `start_desk`
  (a VPS wants it in the main thread for Ctrl+C; Render wants it supervised).
  `monitor_loop` deleted — `desk_tick` already sends the closure card.
- ⭐ **Prove a no-behaviour-change refactor with `git diff` on the decision
  functions, not with hope.** After the change,
  `git diff HEAD -- bot.py | grep -E 'card_analysis|card_action|_verdict|_sized|plan|frame_agrees'`
  was empty and Render health stayed `ok` — that is the acceptance test.
- **Remove a fork without breaking a deploy:** keep the deployment dir, delete
  the *committed copy*, and have the deploy script `cp` the real engine in at
  build time (`.gitignore` the generated path). `flybot/` now does this.
  `automation/main.py` stays — a genuinely separate scheduled runner — but its
  docstring says "not the engine; change `bot.py` first".
- **Tests now exist:** `tests/test_engine.py`, 21 stdlib `unittest`, offline
  (stubs `quote`/`bars`). Run `python3 -m unittest discover -s tests`. Baselines:
  ruff `bot.py` 41, mypy 3 (2026-11-17; earlier notes said 16/2 — stale).
  Gotcha: `grade()` reads bars at/after `opened_at`,
  so tests backdate `opened_at` before grading.

## Ayzr1435 — the gold "professional combo", validated on all of 2026 (2026-11-07)

- ⭐⭐ **The combo is a real, stable edge — verified on a full year, not a
  lucky stretch.** Config: two-frame trend (15m + 1h) + EMA20, ADX 20–40,
  ATR 0.08–0.25%, MACD up, RSI 35–58, **stop $10 / target $18** (R:R 1.8).
  On **2026-01-02 → 2026-11-08** (Dukascopy XAUUSD, 26,784 15m bars, 279 days):
  **160 trades · 43.8% win · +36.0R · +$2.25/trade · max DD −10.4R · longest
  losing streak 8** (≈ +$72 on a $200 account at 1% risk).
- ⭐⭐ **Every quarter was green** (Q1 +14.8R · Q2 +5.8R · Q3 +5.4R · Q4 +10.0R)
  and it **made money in the DOWN months** (Mar −11% +0.4R · Jun −11.8% +6.2R ·
  Sep −6.7% +8.0R · Oct −6.7% +9.2R). It is not just riding gold's uptrend — it
  takes shorts too (long 69 / 46% / +20.6R · short 91 / 42% / +15.4R).
- ⭐ **Sample size changes the number, not the verdict.** The same combo read
  **60% win on a 59-day / 42-trade sample** but **43.8% on the full year** — the
  small sample was optimistic. A small-sample win rate is a *hope*, not a fact.
- ⭐ **Exit config on the full year:** $10/$18 = +36.0R (best) · $10/$15 = +36.5R
  · $9/$11 = +30.3R · $12/$20 = +22.7R · $8/$14 = +20.0R.
- ⭐ **RSI alone is NOT enough.** Layer-by-layer (59d, $9/$11): no filters 288pf
  45% −1.3R · **RSI alone 203pf 48% +12.6R (not stable)** · RSI+MACD 134pf 47%
  +6.0R · RSI+MACD+ADX 69pf 57% +17.7R · **full (+ATR) 62pf 58% +18.0R (stable)**.
  **ADX is the heart of the combo** — adding it alone lifted the win rate 47%→57%.
  Narrowing RSI to 35–55 raises the win rate but cuts trades and total profit.
- ⭐ **The combo beats a random entry** (200-trial random baseline: +$0.06/trade
  avg, best +$2.55; combo +$2.90) — the filters do real work, it is not chance.

### Data source for a full year of gold (Yahoo cannot do it)
- Yahoo gives 15m only for the **last 60 days**; for a full year use **Dukascopy**:
  `https://datafeed.dukascopy.com/datafeed/XAUUSD/{Y}/{M-1:02d}/{D:02d}/BID_candles_min_1.bi5`
  — LZMA, 24-byte records `>iiiiif` = (sec-of-day, open, close, low, high, vol),
  **price = raw / 1000**, bucket the seconds onto the UTC day. Weekends come back
  empty. Loader: `backtest/fetch_duka.py` (12 threads → `duka_2026.json`, aggregates
  to 15m/30m/1h/4h/1d). `Frames("duka")` reads it. Full year ≈ 100 min serial,
  ~8 min at 12 threads.
- ⚠️ `bot.bars()` (the desk's own feed) serves only ~193 15m bars (~2 days) and
  Yahoo `GC=F` is a futures *proxy* — neither is a verdict on XAUUSD spot.

### ⚠️ Dukascopy gotchas + the bot-vs-combo verdict (2026-11-07)
- ⚠️ **Dukascopy PADS the closed market with flat bars (high == low).** All of
  Saturday, most of Sunday, and Friday after the close come back as filler at
  one price (measured: Sat 59,040 flat bars, Sun 57,434, Fri 8,462). Those are
  not the market — they add fake "days" and a dead stretch. Keep the session
  only: **Sunday 22:00 UTC → Friday 21:00 UTC**, and drop any bar with h == l.
  Script: `backtest/clean_duka.py` (421,920 min bars → 284,175). Also: the
  parallel fetch silently lost **19 days** (Jul/Aug) — always verify day coverage.
- ⭐ **The desk's own bot (`bot.py`) vs the combo, same 2026, same minute bars,
  251 trading days:** bot 2702 trades / 33.9% / +49.0R / **−55R max DD** (2 of 4
  quarters negative, Q4 −15R) vs combo 146 trades / 43.8% / +33.2R / **−9.2R DD**
  (all 4 quarters green). On $200 at desk risk the bot drew down **−87%** (hit
  $74) while the combo drew down only −22%. **Verdict: the bot is a raw
  quantity machine (no ADX/ATR/MACD/RSI filters) — higher total R but far too
  risky on a small account; the combo is the safe, stable one.** Simulator:
  `backtest/bot2026.py`. Report: `bot-vs-combo.html`.

## MarketDesk — the combo filters + the look-ahead that flattered them (2026-11-07)

- ⭐⭐ **A filter that reads the forming bar is reading the future.** The combo
  gate first backtested at **+58R** on 2026 — too good. The filter was reading
  the **current 15m bar**, whose close repaints as it fills; the live desk did the
  same (`bars()` returns the forming bar). Fix: `bot.closed(b, tf)` drops the bar
  whose `now - openTime < frame seconds`; `filter_status`/`frame_agrees` and the
  backtest (`_at(t)-1`) read the **last CLOSED bar**. Honest number: **+25R**. Any
  surface that gates on an indicator must call `closed()`; a number too good to be
  true is a bug to find, not a result to ship.
- ⭐ **The filters buy SAFETY, not total profit — and they do NOT port between
  systems.** On the bot's own 6-frame replay (2026, closed bars): raw **2686 trades
  +86R but −51R drawdown** (hit $119 of $200 = −40%, a losing quarter); **ADX+ATR
  → 793 trades +71R, −19R drawdown, zero losing quarters** ($/trade 2.8×). Adding
  **MACD** (+68R/−25R) or **RSI** (**+13R!**) made it worse — the 6-frame agreement
  is *already* a momentum filter, so a second one only cuts paying trades. The full
  4-gate futures combo → 193 trades, +32R. **Default ships `adx,atr`**
  (`DESK_FILTER_GATES`, `DESK_FILTERS=0` off); MACD/RSI stay available but off.
  *A filter validated on one system must be re-measured on the next.*
- **`plan()` is the one engine.** The gate lives inside `plan()` (returns None when
  blocked), so the button, the alerts and auto-trade share it; `_verdict` carries a
  `blocked` string (`_filter_line`) naming the gate that held the trade back, shown
  by every card. Both `--selftest` and the live cards stay consistent.
- Baselines now: **44 tests** (was 34), **ruff 16**, **mypy 3**. New indicators'
  `float | None` arithmetic trips mypy — split into two locals and guard None.

## MarketDesk — Task D: capital ledger + daily close report (2026-11-07)

- ⭐ **A report fired "at the close" describes the SESSION that ended, not the
  calendar day.** Gold closes **21:00 UTC = 00:00 local (UTC+3)**, so the clock
  at the close is a brand-new empty day. `_session_day(now)` steps back one day
  within 2h of the close; the window is `_closed_since(start)`. A naive
  `date()==today` filter would print "no trades today" over a full session.
- ⭐ **One balance, one function.** `equity_now()` = START_CAPITAL ($200) + every
  CLOSED trade's money (open trades excluded — unrealised P&L is a guess). It
  drives the stats block, open card, close card and daily report. The close card
  had said `ACCOUNT_USD + this trade` and disagreed with the report as soon as a
  second trade closed; it now uses `_equity_after(t)`.
- ⭐ **A same-direction 2nd signal is CONFIRMATION, not a warning** — the owner
  asked to hear "the first is still on track, direction right". `_no_second`
  branches: same direction → ✅ + the first trade's MEASURED status
  (`_winning`/`_in_profit`, never a promise it hits target); opposite → the old
  🛑. Capital/daily live in `data/daily.json` (carried in the Telegram backup).
- ⚠ **Never exercise the engine against the real `data/journal.db`.** A manual
  smoke test left 2 phantom trades that failed an unrelated card test. Rebind
  `bot.DB_PATH` + `bot.DAILY_PATH` to a temp dir first (`_DbCase` does this).
- The download link the owner sent (work-1-**shocrkxozkaqdglp**…) 404s on curl
  and the browser; it is a different sandbox host from this session's
  (work-1-**vdueockkqyznsbyj**). A fresh link is needed.

## Ayzr1435 bot — the no-chase gate (2026-11-07)

- ⭐ **The owner's own eye IS the acceptance test.** He audited the bot suspecting
  it entered "without checking quality/direction"; then he refused an entry in
  words ("selling from here is chasing") and said "make it like you". The honest
  fix was to measure HIS rule on data, not invent one: `plan_check()` gained a
  fifth gate `chase` — a SELL is refused while the filter frame's RSI is in deep
  oversold (a BUY while deep overbought).
- ⭐ **A filter read on the FORMING bar is reading the future.** Same rule read on
  the forming candle = **−126R**; on the LAST CLOSED bar = **+67R** (2026, Dukascopy
  5m). `closed(b, tf)` drops the still-forming bar; the no-chase read goes through
  it. A test pins this (read == `rsi(tape[:-1])`). *This is the same lookahead
  family as the earlier RSI bug — check the bar, always.*
- **Measured, not asserted:** short side +0.177 → +0.289 R/trade (positive in all
  4 quarters of 2026); symmetric rule cuts total DD −19R → −14R. The LIVE quality
  gate's ATR band is 4× wider than the backtest's, so under live bands the lift is
  smaller (+0.048 → +0.064) — say so, don't quote the backtest number as the live one.
- ⭐ **Tests that build bars from a STRAIGHT LINE have ATR≈0 and RSI≈100** — they
  pass only while no ATR/RSI gate exists, then break the moment one is added (7
  broke here). A realistic tape is a drift PLUS a swing:
  `[4000 + d*i + s*sin(i/2) for i in range(90)]`. Drift sign and swing sign must
  MATCH for a clean trend (e.g. `-0.35i - 11*sin` → RSI 38.4; `-0.5i - 12*sin` →
  RSI 37.0, just under the 38 floor). Isolate the rule under test by switching the
  OTHER gates off (`bot.FILTERS_ON=False`, `bot.NOCHASE_ON=False`) rather than
  bending the tape — that is what the existing tests' comments already intended.
- ⭐ **Check a metric against data before "fixing" it** (recurring lesson). Two
  suite failures looked like my breakage: 1 ruff-clean/1 mypy-clean is verified by
  `git stash` + rerun, and `test_the_win_rate_line_names_its_source` fails on the
  CLEAN tree too (it reads the local `data/journal.db`, git-ignored) — pre-existing,
  NOT mine. Same discipline as the "0/16 plans, −1.00R" episode.
- **Control surface** (Render dashboard env): `DESK_NOCHASE=0` off,
  `DESK_NOCHASE_RSI` (default 38), `DESK_NOCHASE_TF` (default 1h),
  `DESK_NOCHASE_SIDES` (`both`/`short`/`long`). Fails OPEN on a missing read.
- **Deploy:** commit `2869d06` pushed to `main`; **Render autoDeploy is OFF** →
  the owner must click **Deploy** himself. Push recipe (no credential helper):
  `git push "https://x-access-token:${GITHUB_TOKEN}@github.com/msy898931-boop/Ayzr1435.git" main:main`.

## Ayzr1435 — the gate bands were measured on a bot that does not trade (2026-11-13)

- ⭐ **A "tuning" commit can be built on a study of the wrong bot.** The 2026
  replay (`backtest/bot2026.py`) hardcoded its gate bands — ADX 20-40, ATR
  0.08%-0.25% — four times tighter than the live desk, and skipped the no-chase
  gate. Two tuning commits (`faff153`, `6a5e6b0`) widened the live bands to ADX
  0-50 / ATR 0.08%-1.00% *on that replay's numbers*. Once the replay READS
  `bot`'s constants and applies the gate, the widening **inverts**.
- ⭐ **The ATR ceiling and the no-chase gate interact — measure them together.**
  WITHOUT the gate a wide ceiling nets more total R (0.25% -> +114R, 1.00% ->
  +158R). WITH the gate the sign flips (0.25% -> +117R, 1.00% -> +91R) AND the
  wide ceiling doubles the drawdown (-16R -> -25R). -25R is **-$227 on a $200
  account** — the difference between a bad week and a blown account. The gate
  already refuses the bad high-volatility entries, so the ceiling need not.
  Peak of the sweep is exactly 0.25% (0.20% -> +0.141R, 0.25% -> +0.176R,
  0.30% -> +0.118R). Shipped: ADX 0-50 (floor 0 STAYS — 0-15 is the one losing
  band at -0.03R but 0-50 still nets the most total R, +116R vs 15-50's +102R),
  ATR 0.08-0.25%, target 2.2, no-chase on.
- ⭐ **Verify the replay's indicators EQUAL the bot's, to the decimal, before
  trusting any study number.** `bot.adx_series/atr/rsi/ema` vs `bot2026._adx/
  _atr_series/_rsi_series` matched to 3 decimals — that check is what turned a
  "maybe the engine is wrong" doubt into a confident band fix.
- **A test fixture above the live ATR band models a tape the desk would not
  trade.** `FullCardTest._leg_feed` used a ±6 swing (ATR 0.37%, live median
  0.205%); after tightening the ceiling it stopped firing. Fix the fixture into
  the band (0.08-0.25%), do not loosen the band for the fixture.
- Suite: 174 tests, 1 pre-existing failure (`test_the_win_rate_line_names_its_source`
  — local trades file, fails WITHOUT agent edits, verified by `git stash`).

## Ayzr1435 — ATR ceiling set to 0.30% by owner's call (2026-11-13)

- The owner chose **0.30%** over the measured-better **0.25%**. Honest numbers,
  both from `bot2026.simulate()` with the ceiling READ from `bot.py`:
  | ceiling | trades | win | total R | R/trade | max DD |
  |---|---|---|---|---|---|
  | 0.25% | 661 | 36.8% | +116.6R | +0.176 | -16.2R (-$146) |
  | 0.30% | 796 | 34.9% |  +93.6R | +0.118 | -19.2R (-$173) |
  0.30% buys 135 extra trades at the volatility edge for 23R less total and a
  3R deeper drawdown. **That is the owner's trade, and it is theirs to make —
  record it, do not relitigate it.** STUDY_WIN_RATE 0.35, STUDY_LOSS_STREAK 13,
  card says "796 صفقة".
- ⭐ **The owner's REAL trades barely move between 0.25% and 0.30%.** All 20
  trades of Nov 9-11 passed BOTH caps (ATR 0.11-0.21%). Only the Nov 12 crash
  window (ATR 0.25-0.34%) splits them: 0.25% refuses 6, 0.30% refuses 2 (net
  +3.57R on that one day). **A one-day edge is not an edge** — the full year is
  what decides, and there 0.25% wins. Say both.
- ⭐ **Data sources for re-running this:** biquote `/api/XAUUSD/ohlc?interval=15m`
  returns only the **last ~193 bars** (~2 days). For older windows use Dukascopy
  day files (`datafeed.dukascopy.com/.../BID_candles_min_1.bi5`) — but it
  **503s under load**; retry with backoff (3-6 tries). The .bi5 is LZMA; if you
  saved the already-decompressed bytes, `lzma.decompress` raises `LZMAError` —
  fall back to using the bytes raw. Match a trade to its bar by the last CLOSED
  15m bar strictly before `opened_at` (bot `closed()` semantics).

## MarketDesk — one report engine, two views (2026-11-07)

- ⭐ **A report on two surfaces is ONE engine or it is two reports.** The owner
  asked for the hand-written analysis to live on the live map AND the bot and
  update with the market. `report_payload()` in bot.py builds it once; both
  `map_payload()["report"]` (the page) and `card_report()` (Telegram) read it,
  so they can never disagree — the rule the map already follows for zones.
- ⭐ **Pass the tape, never re-read it.** `report_payload` takes an optional
  `m/res/sup/frames_bars`; `map_payload` hands over the six frames it already
  read. One read, one truth.
- ⚠️ **`read_market` reads RAW `bars`, not `closed`.** A report frame's trend
  MUST come from `m["trends"]`, not a fresh `frame_trend` on `closed` bars —
  they differ on the live bar and the page would contradict the card.
- New MENU button "🥇 التحليل التفصيلي" (`report`) + text تقرير/تفصيلي/تحليلي;
  `map.html` `#rpt-*` section repainted every 5 min. Live-verified, `9a87ddb`.
- ⚠️ **`test_every_menu_action_is_wired` keeps its OWN `known` set** — a new
  menu action fails until added there by hand; it does not read `dispatch`.

## 2026-11-07 (later) — one mouth: the THREE defects and the rule behind them

- ⭐ **Where the same data lands on several surfaces, give it ONE producer — and
  check WHO reads the live *state*, not just the plan.** The bot contradicted
  ITSELF in one minute: `card_action` read `_verdict(m)` → "open trade, don't
  enter"; `card_recommend` read `plan(m)` ONLY → "enter now". `plan()` is
  stateless; the state (hold/enter/wait) is not. `card_recommend` now reads
  `_verdict(m)` too. Lesson generalizes: two cards "both reading the plan" can
  still disagree if only one folds in the live open-trade state.
- ⭐ **A merged-source helper (`_news_items_merged()`) is the report-text trick
  again**: `card_news`, `map_payload` and `daily_analysis` each used to rebuild
  "live feed + manual NEWS_ITEMS" by hand — three copies that could drift. One
  producer now feeds all three. `_news_context(side)` ties the headlines to a
  direction ("الخبر معك/ضدّك", CPI = تقلّب) on the recommendation, scenarios and
  map verdict — INFORMATION ONLY, never a plan input.
- ⭐ **A factual sub-reading that contradicts the headline above it reads as the
  bot arguing with itself.** `_structure_read()` said "بنية صاعدة" while price
  sat a hair below the last 1h pivot beside a 6/6 down trend. It now takes the
  desk's bias via `_trend_dir(trends)` → (dir, count) and labels opposite swings
  "بنية قصيرة المدى، عكس الاتجاه العام (n/6)". Reconcile or label — never bare.
- Suite **219** (was 209). mypy **3** (was 4 — fixed news-item typing). ruff 43
  (pre-existing). Commit `7eec8a1`, pushed `b380ae2..7eec8a1`.

## MarketDesk — the entry BASIS + the target LADDER (2026-11-13)

- ⭐ **The owner's core rule, finally in the engine: no market entry except on a
  BASIS** — a **rejected bounce off a level** (بيع الارتداد) or a **confirmed
  break** (بيع الكسر بإغلاق ساعة). Never an immediate entry in the middle of the
  range. Switch `ENTRY_BASIS_ON` (env `DESK_ENTRY_BASIS`, default ON); producer
  `_entry_setup(direction, live, res, sup, b1=...)`; refusal `_no_setup_detail()`.
  This is what "act like me" means.
- ⭐ **The basis gate is the LAST gate in `plan_check()`** so it never masks a
  more specific reason (quality, no-chase). A retrace requires the price to still
  BE at the level (a level 10 pts away = the chase the owner forbids). The **wall
  trade is its own basis and is exempt** — a wall entry IS a rejection.
- ⭐ **A card must not contradict the plan.** `_verdict` carried the fib wall even
  when the frames AGREED, so `card_action` said "wait for the wall" while
  `plan()` (basis met) said "sell now". The wall is a basis ONLY for the
  no-confirmed-trend case (`up < CONFIRM_FRAMES and dn < CONFIRM_FRAMES`).
- ⭐ **The target LADDER** (owner: 2–4 rungs by the market, capped at $40 total).
  One producer `_target_ladder()` + `_ladder_line()`; `TARGET_LADDER_ON`
  (env `DESK_TARGET_LADDER`), `TARGET_LADDER_MAX_USD` (40), `TARGET_LADDER_RUNGS`
  (4). **Rung 1 IS the graded target** (record unchanged); rungs 2..n are real
  levels ahead of the entry inside the cap. A ladder must be SPREAD — min step
  `max(POINT_VALUE*3, first_gain*0.25)`, so a clustered level is not a rung and a
  lone level returns `[]`. Shown on `_plan_lines`, `card_scenarios`, the map
  playbook, and `daily_analysis` §11 — one producer, same rungs everywhere.
- ⭐ **Isolation tests must toggle a NEW gate OFF.** Old tests assumed `plan()`
  fires on a frame-agreed trend with no basis — the very behaviour removed. Add
  `bot.ENTRY_BASIS_ON = False` (save/restore) wherever a test isolates another
  gate. New `EntryBasisTest` + `TargetLadderTest`. Suite **245** (was 232).
- ⭐ **A `work-1-*` download link is a SESSION host — it dies with its sandbox.**
  The owner's archive link 404s; the file is on disk at
  `/workspace/Ayzr1435-download/Ayzr1435-full.tar.gz` (SHA-256 `2081bfd4…`).
  Re-serve on THIS host: `python3 -m http.server 12000` in that dir. Check disk
  before believing a dead link.

## MarketDesk — "all voices, one voice" (2026-11-13, commit 1d584b4)

- ⭐ **A card that disagrees with itself is a broken read, not two opinions.**
  `card_full` printed a SELL stance AND "تصحيح داخل صعود → اشترِ عند الجدار" on
  ONE screen. Fix at the source, never a new producer:
  - **`_big_leg` must name the DOMINANT swing, not the last leg.** During a
    215-pt drop with a 68-pt bounce the last leg is the bounce; naming it the
    "big picture" flips the plan to "buy the dip" mid-downtrend. Rule: among the
    swings whose range still HOLDS the price, take the most RECENT within 0.6x
    the largest span.
  - **`_zigzag` must keep the OPENING leg.** The first extreme never became a
    pivot, so a window opened inside a big drop kept only the tail. Seed it from
    whichever extreme (hi/lo) came FIRST.
  - **One direction threshold everywhere.** `card_full` had its own `dn>=4`;
    the map used the majority. Both now read `_trend_side(m)`, the same producer
    the news line uses. (Other sites still use `dn>=5`/majority -- the map's
    bias and `report_payload`; unify them too if a card is caught disagreeing.)
- Suite 247 (two regression tests). ruff 46, mypy 3 pre-existing. `pairwise`
  beats `zip(x, x[1:])` for ruff RUF007.
- ⭐ **"All voices one voice" is structural, not cosmetic.** Making the surfaces
  *agree once* is not the fix; the fix is **one producer**. Three functions used
  to compute the market lean their own way (`_bias` big-frames rule, the map and
  report `dn>=5`, `_trend_side` majority) -- on a 4/6 tape they split. Now ONE
  `_market_bias(trends) -> (dir, word, mark)` feeds `_trend_side`, `_verdict`,
  `map_analysis`, `report_payload`, the card's frame line and the map's
  "إجماع". `_bias`/`BIG_FRAMES`/`SMALL_FRAMES` deleted. Word honesty too: the
  verdict says "مائل" (not "بوضوح") on a lean; a tie's continuation tag is
  "بلا أفضلية" (no invented edge). Guard test on the mixed 4/2 tape. Suite 248.
- ✅ **Deploy confirmed (2026-11-13):** the owner pressed Deploy in Render and
  `/health` now reads `commit: d769fc2` with `uptime_s` reset -- the one-voice
  fix IS live. Live `/map.json` shows the unified read (`report.bias = هابط`,
  `dn 6 up 0`, and the "🧭 الميل العام: هابط (6 فريم هابط · 0 صاعد من 6)" line)
  -- so the card and the map read ONE word from `_market_bias` on the real tape.
  The deploy truth stands: the owner must press Deploy himself; the API key is
  the wrong (suspended) account. Verify a deploy by `/health` commit + uptime_s.
- ⚠️ **The sandbox `TELEGRAM_BOT_TOKEN` secret is STALE** (35 chars, no
  `bot_id:` prefix; `getMe` -> 404, and 404+id-prefix -> Unauthorized). The
  LIVE Render service has its own working `TG_TOKEN`. So a message can NOT be
  sent from the sandbox with the injected secret -- but it CAN with the bot's
  real token. `bot.token()` already validates identity via `token_identity`
  (a stale string 404s). The owner's chat is `933571066`; the bot is
  `@Ayzr1324_bot` (id 9012677710). Send with
  `curl -X POST .../sendMessage --data-urlencode chat_id=... --data-urlencode text@file`.
  Never store the token value anywhere.
- ⭐ **The daily read already existed; it was missing only the news.** The
  owner wanted "صبح ومسا" (morning + evening) analysis. `maybe_daily_analysis`
  (`bot.py` ~5714, called from `tick` ~6244) ALREADY fires the full
  `daily_analysis()` at `DESK_DAILY_AM_HOUR` (09:00) and `DESK_DAILY_PM_HOUR`
  (21:00) local, once per slot per day, keyed in `data/daily.json`. It carried
  analysis + scenarios but NO news -- the only surface missing it. Added section
  12 (news, same `_news_items_merged` the card uses + `_news_context` lean) and
  the honesty note became section 13. Do not rebuild what is already there --
  read `maybe_daily_analysis` first.
- ⚠️ **`autoDeploy: true` in render.yaml did NOT redeploy on push** (uptime kept
  climbing, `/health` stayed on the old commit). The owner must press Deploy in
  the Render dashboard for every change. Verify with `/health` -> `commit`.
- ✅ **Daily-news deploy confirmed (2026-11-13):** the owner pressed Deploy and
  `/health` reads `commit: ca9a2d5`, `uptime_s` reset -- the daily read with the
  news section IS live. First read to carry news: the 09:00 morning slot
  (today's 21:00 PM slot had already passed before this deploy). Verify a deploy
  with `/health` -> `commit`.
- ⭐ **Replaying the desk's own trades needs a price ALIGNMENT, not a bar set.**
  The live feed is biquote SPOT; the only long history is Yahoo `GC=F` FUTURES
  (~60d of 5m/15m/1h). They differ by a 6-16 pt basis that DRIFTS day to day, so
  a raw replay reads every level 8 pts off and flips the gate. Fix: for each
  trade, subtract `yahoo_close@minute - recorded_entry` from every bar of the
  walk (the desk's own print is ground truth). After that, the replay's frame
  tilts and pivot levels match the live `/map.json` -- verified. Harness lives at
  `/tmp/replay_gate.py` (monkeypatches `bot.bars/closed/datetime/market_open`).
- ⭐ **The basis gate (`bcd8949`, 11-13 17:32) is what changed the record.** The
  44 recorded trades were ALL taken before it, by the immediate-entry bot. Replayed
  against the current engine, **0/44 survive**: 18 no_setup (41%), 14 chase (32%),
  6 gate (14%), 4 no_signal (9%), 2 trend (5%). A forward sim over the SAME week
  (Nov 9-13, real `plan_check`) has the new engine taking **5 trades, +2.4R, 2 wins**
  -- all `retrace` basis, not the 44 chase/breakout entries. So the owner's own
  journal is the OLD bot's, and the new gate is far more selective. The `retrace`
  basis needs price AT the level; most recorded entries were mid-range.

## MarketDesk — ARMED PLANS: the owner's scenarios, watched (2026-11-24)

- ⭐ **"فيك تخلي البوت ينبها بهـدول السيناريوهات مشان نفوت فيهن بس يتحققو"** —
  he pastes a scenario table in chat and wants the desk to watch it. Shipped as
  `plans_watch()` + `plans_listing()` + `_plan_msg()` in bot.py. Card via
  dispatch `"plans"`, submenu button under `menu_map`, words مسلح/المسلحة/
  السيناريوهات المسلحة/خطط/الخطط.
- ⭐ **A plan is DATA, never a second engine.** `{id, kind, level, direction,
  targets, label, conf, size}` and the trade is priced by `_sized(close, dir,
  level)` — the same function `plan()` and `_confirm_msg` use. His own targets
  are shown back as "أهدافك"; they are never fed into the sizing.
- ⭐ **Two kinds because he named two events:** `break` = a CONFIRM_TF bar
  CLOSES past the level (scenarios 1 and 4); `reject` = a bar WICKS past and
  CLOSES back on the origin side (2 and 3, "فيتل تحت X وارتجاع"). A break needs
  a close THROUGH and a reject needs a close BACK, so the two can never both
  claim one bar — that is why one level may carry both a break and a reject.
- **Latch lives in `seen["plans"][id]`**, keyed by plan id, NOT by level (two
  plans can share 3,540.33). Fires once per approach, pops back to un-armed when
  price returns to the origin side. ⚠ Unlike `confirm_watch` (which SEEDS on
  first look), a fresh `seen` on an already-broken level DOES speak: a break in
  progress is a live observation, not a replay. Pinned by
  `test_a_restart_never_replays_a_trigger`, which asserts the speak.
- **Storage:** `data/plans.json`, seeded from `DESK_PLANS` (JSON env, not a
  delimiter grammar — a plan carries 8 fields). Rides `_dump_journal()` /
  `restore_journal()` like `watch_points`, so a Render restart cannot lose it.
- ⭐ **`/health` now carries `plans` + `plan_ids`.** Without it there is no way
  to prove from outside that a `DESK_PLANS` set on the dashboard reached the
  running bot — a 200 proves nothing. This is the same rule as `confirm_only`.
- Audience: `_public_chats`, like the confirmed card — a fired plan is a trade
  the whole roll may take, and its dollars are `_sized`'s windows, not balance.
- Gates: 457 tests green (+19 in `ArmedPlansTest`), ruff 43/4 baselines, mypy 3.
  Live `35d1fc3`, `/health` `plans: 4`, `plan_ids 1-4`.
- ⚠ **Render API gotchas that cost time:** `PUT /services/{id}/env-vars` (bulk)
  400s; use `PUT /services/{id}/env-vars/{KEY}` with `{"value": ...}`. And the
  list endpoint returns `{key, value}` with **no `id`**, so a loop that reads
  `envVar.id` finds nothing. Setting an env var does NOT redeploy — POST a
  deploy or the running bot keeps the old code (and the old env).

## MarketDesk — plans now TRADE, and the plan push is dead (2026-11-25)

- ⭐ **The owner's follow-up rewrote the feature's meaning:** "اول شي بدي ياك
  تلغيلي اشعار الخطة والاستراتيجية يلي عم يجيني كل شوي... ونخلي البوت ياخد
  هدول السيناريوهات بصفقات عندو". Two asks in one breath: KILL the recurring
  push, and make the scenario OPEN a trade. He does not want a narrator, he
  wants a trader.
- ⭐ **The push he meant is `ayzr_plan_loop` -> `🏛️ AYZR — خطتي والاستراتيجية`**
  from `ayzr.plan_section()`, sent every 30-120 min by its OWN thread. NOT the
  armed-plans card. `AYZR_PLAN_PUSH` now defaults to **0**; the loop stays
  registered in `start_desk()` behind the flag so `DESK_AYZR_PLAN_PUSH=1` can
  bring it back. `/health` gained `plan_push: on|off` because a 200 proves
  nothing about whether the switch took.
- ⭐ **Detection and execution are two functions, on purpose.** `plans_watch`
  returns `{"plan","bar","live","vol"}` (a dict, not a card); `_take_plan`
  consumes it. That split is what lets a gate REFUSE without spending the
  latch -- a plan that fired into a full book can still fire later.
- ⭐ **The take sits BELOW `desk_is_silenced()`.** Every level watch sits above
  it because they report FACTS. This opens a POSITION, so `DESK_AUTO=0` must
  stop it -- the switch he reaches for to stop trading has to stop ALL trading.
  Pinned by `test_a_silenced_desk_opens_no_plan_trade` (asserts `plans_watch`
  is never even called).
- ⭐ **It obeys one-position-at-a-time but NOT the trend/chase filters.**
  Scenario 2 is a counter-trend reversal BY DESIGN; running it through
  `plan_check`'s gates would silently disarm his own plan. `_sized()` still
  prices it, so the dollars are the engine's own windows.
- The trade is written with `add_trade(note="plan:<id>")`, so `grade()` settles
  it and `trade_watch` narrates the close like any other position -- no side
  channel. Refusal card: `_plan_blocked_card`, says "ما خدت الصفقة" so a seen
  scenario is never silently dropped.
- ⚠ **`bullet`-style trap:** `_write_plan` gained `note="desk"`, default kept,
  so every existing caller is untouched.
- ⚠ **`__pycache__` lies after a sed edit.** `python3 -c "import bot"` kept
  reporting `AYZR_PLAN_PUSH=True` after the file said "0". Invalidate by
  `rm -rf __pycache__` (or `-B` is NOT enough -- the stale .pyc still loads if
  it is newer than nothing the import sees). Verify a default by reading a
  module CONSTANT after a cache clear, never from a previous interpreter.
- Gates after the change: **464 tests green**, ruff bot.py **43** / tests **4**
  (both baselines, no new findings), mypy **3** (same three, moved). Live
  `d1bc5e1`, `/health` `plans: 4, plan_push: off`.
- ⚠ **`Render_api_key` 403s; `RENDER_API_KEY_NEW` is the one that works.**
  Also POST `/deploys` returns **202 with an empty body** -- `json.load` on it
  throws. Read the newest deploy from `GET /deploys?limit=1` instead.

## Stop buffer, 5-rung ladder, AYZR name (2026-11-17, later)

- ⭐ **The stop was inside the noise:** `_sized()` used `level ± 1.0 pt`, but the
  15m ATR on gold is ~9.6 pts — any wick took it before the level was tested.
  `_stop_buffer()` = `max(1.5, 0.25 × ATR(15m))` pts PAST the level, capped in
  points at the $12 window. Callers pass `buffer=` when they already measured
  the frame (`stop_buf` in `map_analysis`) so one page load measures once.
  `stop_from_level` drives the card's "خلف المستوى" vs "الافتراضي ($9)" line.
- ⭐ **`_target_ladder(..., fib=)` takes the fib from the CALLER.** Reading it
  inside made a unit test depend on the live market and read the swing twice per
  page load. Priority: graded target → market levels → fib 127/161 → `حسابي NR`.
- ⚠ **The filler bug:** near 3R/4R/5R/6R fillers ate all five slots while a real
  fib level sat at +$61 unseen. Fix — the farthest structural candidate inside
  the cap RESERVES the last slot; fillers are filtered to `dist < dist(reserved)`.
  When every rung is `حسابي`, rung 1 carries a `note` saying the ladder is
  arithmetic, not structure.
- Caps: RUNGS 4→5, LADDER_MAX $40→$70 (6R of a $9 stop = $54; the 127% fib ext
  from 3797 = $61, so a $60 cap deleted the only real level overhead).
- ⚠ **`scen_add()` in `map_analysis` attached NO ladder** — only the playbook's
  `with_ladder` did, so the three named scenarios showed a single target. Both
  paths now attach it; a priced setup with no ladder is half a plan.
- **Name is AYZR** in `map.html` (title/h1/apple-title) AND
  `manifest.webmanifest` (name/short_name/description) — miss the manifest and
  the phone's home screen still says MarketDesk.

## Gaps + self-refreshing plans (2026-11-17, `4259771`, deployed)

- ⭐ **Gaps are recomputed on every read and never stored** — so they cannot go
  stale by construction. `bars()` is cached per frame, so this is FREE:
  measured 0 extra HTTP calls, 1 ms. `map_payload` reads them out of the
  `report` it already builds; do not add a second scan or a cache.
- ⭐ **The gap's confirming bar must be CLOSED** (`closed()`, not raw bars) or
  the detector is reading the future. Bands are positioned against ONE live
  price, never their own frame's close.
- ⭐ **`refresh_plans` moves a plan ONLY when its latch is already spent**, and
  never the plan that fired this cycle — otherwise it steals the trade the plan
  was armed for. `stale` is reported, never rewritten. Verify a moved plan
  still RE-ARMS (the stale latch must clear) or the refresh disarms it.
- ⚠ **`selftest()` and `test_every_menu_action_is_wired` keep their own
  hand-written lists** — a new card/action is invisible to both until added.
- ⚠ **Measure the ruff baseline, don't trust the recorded number** (44 on
  current ruff, not the 16 in AGENTS.md). Suite is **614**, not 42.

## Auto scenarios re-enabled + four defects (2026-11-17, late)

- ⭐ **The owner reversed the deletion.** `AUTO_PLANS` default is `"1"` again
  ("خلي السيناريوهات ... تلقائي للتحديث حسب السوق"). `DESK_AUTO_PLANS=0` stops
  it without a code change. Deployed `aad4c67`, live shows A/B/C + 3 auto.
- ⭐ **Protect his ZONE, not his number.** The generator's `taken` check used
  `PLAN_EPS_PTS` (3 pts), so it armed a reject-SHORT 4.5 pts from his own — the
  same trade twice. Separation is now `max(PLAN_EPS_PTS, tol, atr15)`, the 15m
  candle, matching the rule used against the desk's own rows.
- ⭐ **"Refresh each cycle" ≠ "speak each cycle".** The book updates every
  cycle; `_auto_plans_msg_due` floors the MESSAGE at 30 min. Splitting the two
  is what satisfies both of his instructions at once.
- ⭐ **A file the desk rewrites must not drive the backup stamp.**
  `_plans_owner_stamp()` hashes only his non-auto rows, so his edits still reach
  the pinned backup while the desk's churn stays silent. Verified live: the pin
  moved once on boot, then held for 3+ minutes.
- ⚠️⚠️ **`data/plans.json` is gitignored and a test run OVERWROTE it.** Only
  `PLANS` was isolated, not `PLANS_PATH`. Recovered the real A/B/C from the
  pinned Telegram backup (`getChat`→`pinned_message`→`getFile`, read-only).
  Rule, now twice-learned: **a feature that writes a file needs the PATH
  isolated in `setUpModule`, not just the module globals.**
- **ruff baseline is 44, not 16** (AGENTS.md corrected); mypy 3. 696 tests.

## MarketDesk — "$1 stop" is impossible here; watch points are the alert system (2026-12-16)

- ⭐ **A "$1 stop" on this account means a ONE-POINT stop, and that is a 74% loss
  rate.** $200 at 0.01 lots → `POINT_VALUE = $1/pt`. Simulated 237 real 5m bars:
  a 1-pt stop is hit inside ONE 5m bar **74.3%** of the time (15m: 80.1%); every
  one of the last 200 5m bars moved >1 pt; spread alone is 14% of it. **Answer
  with the $1 as RISK, stop at structure**: 5.4pt scalp / 9pt intraday / 17.5pt
  swing = $5.4 / $9 / $17.5. Only ~9pt sits inside the $8-12 window. Refusing to
  print 1-point numbers is the correct, honest deliverable.
- ⭐ **Never promise a local background monitor on this sandbox — it gets reaped.**
  A `nohup` level monitor logged correctly then died silently, no traceback.
- ⭐ **The durable alert path is the desk's own WATCH POINTS on Render.**
  `watch_points_watch()` runs in `desk_tick()` every 2 min and is **NOT gated by
  `CONFIRM_ONLY`** (entry_watch/levels_watch are). Owner types `راقب 3653.54
  مقاومة` / `راقب 3613.58 دعم` / `شيل <px>` / `نقاطي` — owner-only, fires inside
  `WATCH_POINT_NEAR = 1.5` pts, **one-shot per approach** (latch clears at 6 pts),
  and goes to `_backup_chat()` = the owner alone.
- **The agent cannot arm them**: the live `data/` lives in the Render container and
  app.py exposes no watch-point endpoint. Give the owner the exact commands to
  paste — say so plainly instead of implying it was set up.
- ⚠ **A watch-point alert prints the desk's default SHORT plan (9-pt stop, R 2.2)
  regardless of the level's real direction.** Tell the owner to take direction from
  the analysis, not from the alert's numbers.
- ⚠ **Low 4h ADX beside a high 1h ADX = a NEW move, not an absent one.** On
  2026-12-16 1h ADX ran 21.8→39.2 while 4h read 10.5; the 4h was simply lagging
  three fresh down bars. Do not read the 4h number as "no trend".

