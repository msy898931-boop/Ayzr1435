# تلغرام — البوت، الإشعارات، البطاقات، المستقبِلون

---

## Install + trade push notifications — shipped (2026-12-05)

- ⭐ **Chrome grades the page the owner LANDS on.** Install failed because the
  first hop is `/login`, and only `app.html` had a manifest. Fix = manifest +
  icons + install button on the login page. `getInstallabilityErrors: []` on
  `/login` is the only oracle; the app page passing proves nothing.
- ⭐ **Empty push = no RFC 8291 encryption, no new dependency.** `push.py` signs
  the VAPID ES256 JWT in pure stdlib and POSTs a ZERO-LENGTH body. The worker
  wakes, fetches `/notify.json` with the gate cookie it already has, and builds
  the text from `open_trades()` — the same journal `_open_card` reads. Nothing
  user-visible comes from the push: a spoofed push only makes the phone ask.
- ⭐ **The VAPID key is DERIVED from `GATE_PASSWORD`** — Render's free container
  has no disk, so a random key at boot orphans every subscription on restart.
  Changing the password rotates it (old phones 410); no password → `/vapid`
  answers **503**, never an empty key (that makes `subscribe()` throw garbage).
- ⭐ **Subscriptions ride in the pinned backup**, restored ONLY when the file is
  absent — unconditional restore drops a phone that subscribed since.
- ⭐ **`add_trade` is the ONE funnel**, so the doorbell hangs there;
  `restore_journal`'s raw SQL keeps it off the restart path for free.
- ⚠️ **A test that writes a row must repoint `bot.DB_PATH`.** `test_gate.py` did
  not, and six `note='test'` rows landed in the real journal. Caught only by
  `--selftest` printing "open trades: 7".
- ⚠️ **Stale `__pycache__` fakes a broken file** — after breakage-injection,
  clear it before believing a failure.
- No playwright in this image: drive Chrome over **CDP** (raw WebSocket +
  `Runtime.evaluate`; port from `ps aux`). Real proof: FCM 201, and the worker's
  `getNotifications()` returned the Arabic trade line.
- Deployed `952a5c2`; `/vapid` 200, `/notify.json` + `/subscribe` 401 to a
  stranger. Suite 579 → **594**. ruff 44/4/0/1, mypy 3, journal empty.

## MarketDesk — the two-layer notification rule (2026-11-17)

- ⭐ **Everything to the owner; guests get exactly SIX things:** trade entry,
  trade win/loss, the plan, the strategy, the daily analysis, the end-of-day
  record. Everything else (levels, gates, trend flips, news, in-trade warnings,
  refusals, rest gap, bell) is the owner's alone. The helpers ARE the design:
  `_public_chats` = the six, `_alert_chats` = owner-only chatter,
  `_desk_chats` = the roll. `OWNER_ONLY=0` restores the old behaviour.
- ⚠⚠ **Sharing a card that carries an IDENTIFIER is a write-surface change.**
  Making the trade cards public gave every guest a trade id, and `handle()`'s
  `trade`/`close` branches had NO permission check — a guest could type
  "سكر 4" and close a real position. Both are `is_owner`-gated now. Whenever a
  view is widened, ask what the fields in it unlock.
- ⚠ **A duplicate class name silently deletes tests.** Two classes were named
  `DailyScheduleTest`; Python kept the later one and the end-of-day record's
  three tests never ran. Only ruff F811 (redefinition) shows it — the suite
  count does not. Renamed to `DailyAnalysisScheduleTest`.
- ⚠ **Send-count tests now count RECIPIENTS, not events.** Assert on the set of
  chats, not `len(...) == 1`.
- Baselines on the fresh box: bot.py ruff **43**, tests ruff **4**, mypy **3**.
  Suite **408**. Deployed `a3ea418`; `/health` commit is the only oracle.

## MarketDesk — news RESULT alert (2026-11-17)

- ⭐ **The calendar always carried the print; `_cal_parse` dropped `actual`.**
  Kept it. `news_result_watch` now speaks ONCE when a High-impact print LANDS
  (within `CAL_RESULT_WINDOW_MIN`=30 of its time, seeded silently on boot, keyed
  `result:<title>:<when>`), via `card_news_result`: actual vs forecast vs
  previous, the surprise sign, `_cal_lean`, and the price move from the release
  bar (`_price_since`). Panel switch `news_result` (env `DESK_CAL_RESULT`).
- ⚠️ **Adding a `*_watch` to `desk_tick` breaks tests that mock the other
  watches by name** — add it to `DeskTickRestartTest._tick`'s patch list, and a
  new menu button to `test_every_menu_action_is_wired`'s own `known` set.
- ⚠️ **`git push` did not auto-deploy here; POST `$RENDER_DEPLOY_HOOK`.** Verify
  with `/health` → `commit`. Shipped `b975ba3`, 361 tests green, baselines
  ruff 41/5, mypy 3.

| project | where | detail |
|---|---|---|
| **GoldBot** | `src/goldbot/`, bot `@Xauusd1435_bot` | `GOLDBOT.md` |
| **AnalysisDesk** | `msy898931-boop/analysisdesk`, `/workspace/project` | `ANALYSISDESK.md` |
| **MarketDesk** | `msy898931-boop/Xauusd14355`, `/workspace/project/marketdesk` | `MARKETDESK.md` |

Daily logs (`YYYY-MM-DD.md`) hold the working notes; read one on demand.
**The user speaks Levantine Arabic — answer in Arabic.** Code/comments English.
Never echo secrets (`GROQ_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).

## MarketDesk — Telegram recipients (2026-11-07, later still)

- **Two subscribers on the delivery bot `@Ayzr1324_bot`:**
  - **<owner-name> / @Almalek121 → chat `933571066`** (the owner)
  - **"00" / @E_1_code → chat `8545528489`** (a friend the owner added)
- ⭐ **A bot cannot message anyone who has not pressed /start.** The friend
  appeared in `getUpdates` only after he sent `/start`; that call is what unlocks
  the chat. To find a new recipient: `getUpdates` → read `message.chat.id`. Do
  NOT guess or reuse an id.
- **Broadcast:** the monitor's `chat_id` takes a comma-separated list
  (`"933571066,8545528489"`), and `send()` fans out with `all(...)` so one bad
  chat cannot silence the others.
- **Every message to a human carries an AI-disclosure line** ("أُرسل بواسطة وكيل
  OpenHands (AI)…"). Keep it on any outbound content a person reads.
- **A closed-market "تحليل" is still worth sending** — the decision is honestly
  `no-trade`, but the levels/scenarios/structure are the useful part. Send the
  read; do not dress it up as a call.

## MarketDesk — @Ayzr1324_bot (the owner's ONE bot), 2026-11-07

- ⭐ **The repo is `/workspace/Ayzr1435` (remote `msy898931-boop/Ayzr1435`), NOT
  `/workspace/project`.** `/workspace/project` holds a STALE 35 KB `bot.py` and a
  git dir with **no commits**; the live 273 KB bot + `app.py` + `map.html` are in
  `/workspace/Ayzr1435` (Render's `render.yaml` builds `bot.py app.py` there, and
  `app.py` serves `map.html` from its own dir). Always edit and commit in
  `/workspace/Ayzr1435`.
- ⭐ **"The report is the same" means ONE text, not one engine.** `report_payload`
  was already shared, but each surface re-formatted the payload, and the report
  read FRESH `_levels` while the map showed the STICKY pool — so the page
  contradicted its own level list. Fix (`8d34cee`): `report_payload()["lines"]` is
  built ONCE; `card_report()` returns it and `map.html` prints it verbatim. The
  report now reads `_display_levels()` (the sticky pool the map shows); trade
  surfaces (plan/scenarios/recommend) keep the FRESH levels on purpose. 209 tests.
- ⭐ **The owner has exactly ONE bot: `@Ayzr1324_bot` (id 9012677710).** The
  repo also names two other bots in its own memory (`@Xauusd14355_bot`,
  `@Xauusd1435_bot` / GoldBot) — those belong to the CODE, not to him. He said
  plainly: "هاد البوت نفسو بدي عليه تشتغل … ماضل عندي غيرو". Do not build on the
  repo's bot; build on his.
- ⭐ **The environment's `TELEGRAM_BOT_TOKEN` is a DEAD token for a different
  bot** — `getMe` returns 404 and the prefix is `AAHX…`, not `9012677710:…`.
  A `token()` that read the env first made every SEND 404 while every local read
  looked fine. Fix: the local `.tg_token` file (mode 600) wins over the env.
  Always confirm with `getMe` that the token in use is `@Ayzr1324_bot`.
- **The bot lives in `/workspace/project/bot.py`** — one self-contained stdlib
  file (no repo, no desk install). Cards: analysis / recommendation / scenarios
  / levels / open trades / journal (day·week·month). Journal is a local SQLite
  (`data/journal.db`). Menus: `MENU` + `JOURNAL_MENU`; both recipients
  (`933571066` owner, `8545528489` friend) are seeded in `data/allow.json`, and
  a new `/start` self-adds to that file.
- **Run it forever:** `nohup ./run-bot.sh &` (restarts on exit). Poll loop +
  a 2-minute monitor thread that pushes a follow-up when an open trade's status
  changes.
- **The journal grades the desk's way:** 5m bars, first touch wins, a bar that
  spans both takes the stop, results in R, an unpriced trade (no size) is named
  and never counted as $0.

## The bot is live — resident poller + watchdog (2026-11-08)

- **`bot.py` is the resident bot** (sqlite journal at `data/journal.db`, not KV —
  that is the *scheduled* bot's shape). It reads the token from `.tg_token`
  first, then `TG_TOKEN`/`TELEGRAM_BOT_TOKEN`. It seeds two chats and **adds
  anyone who messages it** to `data/allow.json` (a third chat, `997487756`,
  joined this way — the allow-list is self-growing by design).
- **Two concurrent pollers make Telegram answer 409 and blind BOTH.** Before
  starting the resident bot, check the scheduled automation is not polling, and
  vice-versa. `getWebhookInfo` must show no webhook.
- **`watchdog.sh`** restarts the bot if it dies, but only inside this container.
  It is a crash-restart, **not durability** — the container is ephemeral.
- ⭐ **A running bot is not a durable bot.** The owner asked "if I stay here, can
  it keep running?" — the honest answer: yes while the session lives (it is
  detached via `nohup`, survives closing the tab), but the session is a
  temporary runtime and I cannot make it permanent. Permanent options, in
  order of what I recommended: the automation (once its `Custom` kind sticks),
  Fly.io (`flybot/` is ready, needs `FLY_API_TOKEN`), or his own machine/VPS.
- **Clean up after a smoke test.** My `--selftest` and a direct send left a
  trade (`id 6`, `opened_at 2026-11-08T10:08:03Z`) in the owner's journal.
  Deleted it by (id, opened_at) so only my row went. Test writes to a user's
  data must be rolled back.
- The token in the *pushed* repo stays `REPLACE_WITH_YOUR_BOT_TOKEN`; the
  *served* `main-ready.py` / `marketdesk-custom.tar.gz` carry the real one and
  must never be committed.

## MarketDesk — owner-only card = TWO locks (2026-11-17)

- ⭐ **«تحليل فريق AYZR» lives IN THE MENU, as the FIRST row, and the OWNER only
  sees it.** The owner settled the design over three rounds: not a floating
  button under a message — a menu row, first, hidden from a guest's grid. Do not
  re-litigate this; it is the spec.
- ⭐ **"A view of the one engine" ≠ "the same card".** The card takes every
  NUMBER from `report_payload()` + `_verdict()` (nothing invented), but the
  ORDER, the LANGUAGE and the JUDGEMENT are the team's OWN — it need not match
  the bot word for word. The owner asked for the team's read, not a clone.
- ⭐ **"Only the owner sees it" is TWO mechanisms, and hiding is not refusing.**
  (1) `GUEST_HIDDEN_ACTIONS` drops the row from a guest's grid AND (2) a refusal
  in `handle()` for the action — a guest can still TAP a stale callback or TYPE
  the trigger word. `myread` follows `who` exactly. Pin both in a test.
- ⚠ **A live render catches what green tests miss.** The card shipped two
  presentation bugs the unit tests could not see: a NEGATIVE range percent
  («عند -14%») when price broke below the window, and a support distance printed
  with a stray minus. Always eyeball the live card before saying "done".
- ⚠ **`ADX_MIN` (0.0) is a GATE floor, not a trend threshold.** `x < ADX_MIN`
  is a DEAD branch. Use `ADX_TREND_MIN = 20.0` for "no trend". The dead branch
  still exists in `card_scenarios` (~bot.py:1680).
- ⚠ **`test_every_menu_action_is_wired` keeps its OWN `known` set** — a new
  MENU action must be added there by hand.
- ⚠ **`Telegram.send()` returns a bool, not the API dict** — `res.get("ok")`
  raises `AttributeError`. Use the bool.
- ⚠ **`ruff`/`mypy` are not installed on a fresh box** — `pip install ruff mypy`
  before checking the baselines (bot.py 41, tests 5, mypy 3).
- `--selftest` must build EVERY card (AGENTS.md); add the new card to it.

## MarketDesk — the master alert switch (2026-11-17)

- ⭐ **`DESK_AUTO=0` never silenced the bot, by design.** Every watch in
  `desk_tick` runs ABOVE `desk_is_silenced()` on purpose — a level breaking is a
  fact, not a trade decision — so the owner hunting six switches still got level
  alerts, trend flips, news, prep and a plan card every 1-2h. Silence needed one
  switch that means "say nothing", not six that mean "trade less".
- `ALERTS_ON` / `alerts_are_off()` is that switch. Guards: top of `desk_tick`
  (returns before ANY watch, so no trade is opened silently either) and
  `ayzr_plan_loop` **re-read on every wake** — a panel tap must take effect now,
  not at the next restart. Deliberately NOT a `GATE_KEY`, so `open_all`/
  `close_all` keep meaning the entry filters.
- ⭐ **An explicit env value must survive the pinned restore.** Render has no
  disk, so `restore_journal` rewrites `settings` from the Telegram backup on every
  boot — a `DESK_ALERTS=0` set in the dashboard was overridden every restart.
  `restore_journal` now lets `DESK_ALERTS` win over the blob.
- `/health` reports `alerts: on|off` — the only outside proof a deploy took the
  silence. (200 alone proves nothing; the `commit` field is the real oracle.)
- ⚠ **A test that passes an unset `stop` event to `ayzr_plan_loop` hangs the
  whole suite** — the loop only leaves on that event. Drive it with
  `threading.Timer`. Same class of bug: an assertion placed AFTER the `with
  patch(...)` block reads the restored global, not the patched one.
- ⚠ A test calling `restore_journal` must redirect `bot.SETTINGS_PATH` — it
  WRITES settings, and the real file would silence the owner's own bot.
- Deployed `3c71e18`, live `/health` shows `alerts: on`. 415 tests green.

## MarketDesk — "المؤكّد بس": confirmed-close alerts (2026-11-24)

- Owner's ask: speak ONLY on important + confirmed events. His own model:
  "15m candle **closes** above 3572.43 → buy" and "15m candle **closes**
  below 3552.67 **with volume > 3000** → sell", each with entry/stop/target/R:R.
  The shape is CONDITION → trade, never "price near a level".
- ⭐ **`confirm_watch()` + `_confirm_msg()`** (bot.py), gated by `CONFIRM_ONLY`
  (env `DESK_CONFIRM_ONLY`, panel key `confirm_only`, default OFF). Reads only
  CLOSED 15m bars (`CONFIRM_TF`) and speaks when a close lands past a live or
  sticky level by > `CONFIRM_EPS_PTS` (3.0 — same clearance as
  `SUPPORT_BREAK_PTS`, so the two alerts agree on "broken").
- ⭐ **It is a SPEAKING mode, not a filter** — it never changes what the desk
  trades. Kept OUT of `GATE_KEYS` on purpose: `open_all`/`close_all` must not
  silently change how much the owner hears. There is a test pinning this.
- ⭐ **In confirm mode three watches are never CALLED**: `entry_watch`
  (approach), `levels_watch` (intrabar pierce), `support_watch` (its 15m break
  is the same evidence → would double-speak). `gate_watch`, `trend_watch`,
  `news_*`, `trade_watch` stay (already bar-close/structural).
- **Volume verdict**: closing bar's `tickVolume` vs the **median** of the prior
  20 bars; ≥1.0× = confirmed, below = "ممكن يكون فخ". Median not mean, or one
  news spike makes every later bar read "thin" forever.
- ⚠ Our stop is the engine's 12-pt/$12 window, NOT the 8-pt stop in the owner's
  buy example. The card quotes `_sized()`, the engine's own numbers — one
  engine, many views. Say this out loud instead of hardcoding his figures.
- ⚠ **`closed()` drops the newest bar** — a short test feed tests the
  `len(b) < 3` guard, not the rule. Pad the feed.
- ⚠ **`mock.patch.object()` returns a `_patch`; the mock is `p.start()`'s
  return.** A helper must hand its own handles back, or the test's assertion
  hits `_patch` (no `assert_called`) or a later inner patch shadows it.
- 434 tests green; ruff 43 / tests 4 / mypy 3 — all == HEAD baseline.
  ⚠ Compare ruff against `git show HEAD:bot.py`, NOT the 16 in AGENTS.md: a
  fresh ruff 0.17.6 reports 43 on HEAD. Rule that bit: **ISC004**.

## MarketDesk — the confirmed card is SHARED (2026-11-24)

- ⭐ Owner asked for the confirmed-break card to reach EVERY subscriber, not
  him. `confirm_watch` now sends via `_public_chats` (every allowed chat); all
  other level watches stay `_alert_chats` (owner alone). It is the third shared
  surface beside trade cards and the daily read.
- ⭐ Its `$` numbers are `_sized`'s windows (risk $8-12, target $15-20), NOT the
  owner's balance — safe to share. Balance only appears on the close card.
- ⚠ **"المؤكّد بس" alone is SILENT.** The master switch (`alerts_are_off()`)
  returns before `confirm_watch` is ever called. Both must be ON. Probe:
  ALERTS_ON=False → watch not called, 0 sends.

## MarketDesk — the audience sees the book, the push says what happened (2026-11-17)

- ⭐ **A book the audience was TOLD about must be a book they can READ.** Every
  open/close was announced in Telegram, but `/app` had no public tab -- the only
  book was the owner's `صفقاتي` behind `/panel/trades`. `book_public()` cuts
  `trade_log()` to `BOOK_PUBLIC_KEYS`, `/book.json` serves it behind the gate,
  and the app's `trades` tab reads it. One projection, so the page and the card
  cannot quote different figures.
- ⭐ **The balance is not published, on purpose.** `money`/`equity`/
  `start_capital`/`note`/`line` are the owner's; a web page is screenshotted and
  indexed. `STATS_PUBLIC_KEYS` keeps win rate, R, profit factor -- the scoreboard
  -- and drops the dollars. The owner's own tab keeps reading `/panel/trades`.
- ⭐ **A push is TOLD, never guessed.** `_note_event(kind,title,body,url)` +
  `last_event()` feed `/notify.json`. The old payload read the newest OPEN trade,
  so a CLOSE announced the next open trade as news. `_settle` must never record
  an event (`restore_journal` replays closes through it).
- ⭐ **A deep link must name a tab that EXISTS.** Every event said `tab=book`;
  the section is `t-trades`, so every notification opened a blank tab.
  `DeepLinkTest` now greps bot.py/app.py/app.html and asserts each `?tab=`
  matches a real section.
- ⚠ **`nav.tabs button{display:flex}` outranks `[hidden]`** -- the owner's tab
  was visible to friends. Fixed with `button[hidden]{display:none}` + `dropMine()`
  removing the section, button and poll on a 401.


## البطاقة كل ساعتين (2026-12-31، `66af345`)

- ⭐ **طلب المالك «ارسل بطاقة اليوم كل ساعتين» = ساعة، مو إشارة.** الطلب صريح:
  نبض ثابت كل ساعتين. لا تحوّله لجدول مربوط بالسعر (`_ayzr_plan_due` كان كذلك
  وألغاه المالك 11-17 لأنه ناغ).
- `card_ping()` = **ستة حقول بالضبط** (السعر · الدخول · الوقف · الهدف · الشرط ·
  المشغّل) مبنيّة من `_verdict()` نفسه اللي بيقرأه `card_recommend` — فما في
  بطاقة تناقض بطاقة. ترجع `""` لما السوق مسكّر (ما في بطاقة على سعر ميت).
- `card_ping_loop()`: أول بطاقة عند الإقلاع (وهي فحص النشر)، بعدها كل
  `CARD_PING_MIN`=120 دقيقة، للـ`_alert_chats` (المالك فقط)، وبتوقف لما
  `alerts_are_off()`. `DESK_CARD_PING=0` يطفيها، `DESK_CARD_PING_MIN` يغيّر النافذة.
- ⚠ أي thread جديد لازم ينضاف بـ`start_desk()` **و**بتستات `start_desk` الثلاثة
  (كل واحدة بتعمل stub لكل loop وبتقارن اللائحة حرفياً) — وإلا الـloop بيشتغل
  فعلياً داخل الاختبارات على `tg="FAKE"`.
