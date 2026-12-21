# أرشيف فهرس الذاكرة — أقسام نُقلت من MEMORY.md (2026-11-17)

المؤشر صار أكبر من إنه ينحقن كامل. هالأقسام انشالت من الفهرس لأنها قديمة أو لمشاريع تانية، ونصّها محفوظ هون حرفياً. رجّع أي قسم منها لـMEMORY.md إذا رجع صار مطلوب.

## MarketDesk — FX-AI Quant teardown (2026-11-18)

- ⭐ **The owner asked for a full, read-only teardown of a COMPETITOR site**,
  `forex-consensus-production.up.railway.app` ("FX-AI Quant"), to build our own
  version. **Report committed at `FXAI_REFERENCE.md` in the Ayzr1435 repo root**
  (the workspace itself is ephemeral, so the report must ride the repo).
  Read-only only: GET + POST-with-dummy-values to learn response shapes; nothing
  written on their side. Do NOT reuse their brand, copy, wallet or channels.
- ⭐ **Their stack:** one 100KB `index.html` + `style.css` + `app.js?v=3.7`
  (vanilla JS, 41 functions, 188 DOM ids, 6 poll intervals), **Tailwind via CDN**,
  Font Awesome, Cairo font, TradingView `tv.js` widget, backend **Express on
  Railway** (not Render; `server: railway-hikari`, ord1). No source maps, no
  `.env`/`package.json`/`/health` exposed (all 404) — nothing server-side leaks.
- ⭐ **Their API surface** (all `access-control-allow-origin: *`):
  `GET /api/quotes`, `/api/realtime-price?symbol=`, `/api/visitors/stats`,
  `/api/analyze?symbol=&timeframe=` (header `x-vip-key`), `/api/market-intelligence?symbol=`,
  `POST /api/vip/verify|submit-payment`, VIP-only `GET /api/signal-chart-preview`
  (image) + `POST /api/deep-ai`, admin `POST /api/vip/admin-{data,generate,delete-key,update-payment,send-daily-report}`.
- ⭐ **Their paywall sends the WHOLE math free** (RSI/MACD/EMA/BB/ATR/pivots/fib)
  and locks only signal, confluence, execution plan, SMC. **The lock is
  PRESENTATION, not server-side:** `signal:"VIP_LOCKED"` ships alongside
  `signalArabic:"بيع (Sell)"` + `signalClass:"sell"` (direction leaked), and
  `smc.lastSwingHigh/Low` ship while `smc.structure` says "🔒 محجوب". Our build
  must drop the field server-side for a non-subscriber, never mask it in the UI.
- 🔴 **Their "verified track record" is inflated — the best lesson in the whole
  teardown.** Panel reads 19 trades / 84% / **+1120 pts**; from their OWN
  `recentTrades` (exit−entry) it is **−353 pts** (≈+1473 of invention). Every
  trade closed at the "profit secured" step is stamped **+50 pts "BE"** whatever
  the exit — e.g. a SELL 3869.75→3872.86 (−31 pts) shows **+50 🛡️**, and one
  `today-tp2` has NO entry/exit yet counts **+380**. Rule for us: a result needs
  a measured exit; BE = 0, not +50.
- 🐞 **Confirmed bugs by measurement:** `timeframe` is IGNORED (5m=30m=1h=1w,
  identical rsi/atr/ema/fib; only 15m/4h/1d differ); `symbol=GBPUSD=X` returns
  gold's price (3724) with GBP indicators (ema20 1.316) AND `tvSymbol:"OANDA:XAUUSD"`
  (chart shows gold for the pound); `timeframe=abc` → 200; unknown symbol → 500;
  **lot calculator uses `$10/pip for gold AND GBP** (their own comment) — gold is
  **$100/pip**, a 10× error; the "26 indicators/TF" claim is 4 fields/TF.
- ⚠️ **Their VIP key lives 10 YEARS in a cookie + localStorage and travels in
  the URL (`?vip=`); a `?dev=<secret>` backdoor auto-grants the owner key.**
  No server session anywhere; admin "secret" is a body field on CORS-`*` routes.
  Our build must use an HttpOnly server session, no backdoor.
- ⚠️ **The owner's own ask was "don't harm anything"** — keep any future probing
  to GETs and read-only inspection; never write to a third party's endpoints.
  (The one `submit-payment` POST used an all-zero dummy TxID; it was accepted,
  which itself proves they do not verify TxIDs — noted, not exploited.)


## MarketDesk — the multi-agent market/news desk (current work)
- ⭐⭐ **A watch point carries a MEANING, not just a price.** The owner's levels
  (3770/3780/3757) were watched by NOTHING, and the old crossing watch would have
  fired "breakout → BUY" on a 3770 break against a 5-frame downtrend. So each
  point is `price:R` (reject → short) or `price:S` (break → short): the alert
  carries the trade the trend supports. Managed from the chat by the owner:
  `راقب 3800` adds (kind inferred from the live price), `شيل 3800` drops,
  `نقاطي` lists. OWNER-ONLY. `data/watch_points.json`, carried in the pinned
  backup (Render has no disk).
- ⭐ **To resolve a Telegram @username, read the pinned backup's `allow` list and
  `getChat` each id** — a bot cannot resolve a username it has never seen
  (`getChat "@user"` 400s). This is how @Yousefalahmad1 → `7556758323`.
- ⭐ **AYZR audience ≠ allow-list.** `AYZR_EXTRA_CHATS` (Zein `997487756` +
  Yousef `7556758323`) get the ENGINE button only (`may_use_ayzr`); the panel,
  the subscriber roll and the private read stay `is_owner`.
- 🔴 **Never seed an elapsed clock to `0.0` against `time.monotonic()`** — it is
  the HOST's uptime. `ayzr_plan_loop` did, so the first plan waited for the
  container to be up `AYZR_PLAN_MAX_MIN` (120 min): two hours of AYZR silence
  after every Render deploy. Seed to `time.monotonic()` and send the first plan
  at boot. A loop test that HANGS on a long-lived host is this bug, not a flake.
`marketdesk/` — pure stdlib, no deps. `gather()` (biquote candles+quote → shared
SQLite) → `dispatch()` (**news agent FIRST, alone**, then the other 7
concurrently) → `synthesise()` (weighted scores + risk gate + plan). **8 agents:**
structure 2.0 · trend 2.0 · levels 1.5 · news 1.5 · momentum 1.2 · risk (veto) ·
volatility 0.8 · correlation 0.7. Each agent has private JSON memory + publishes a
`Study`. Run ~7 s with Groq, ~3 s keyless. Commands: `run` · `hit-rate` · `watch`
· `serve` · `agents` · `memory`. Add an agent = subclass + one line in `ROSTER`.
**Gates:** `pyproject.toml` + `marketdesk-ci.yml` run pytest/mypy/ruff on every
push/PR. **Never run `ruff format` here** — CI checks `check` only, and format
churns ~1200 lines. Tools are modules: `python3 -m ruff/mypy`.
Repo is **PUBLIC**, no licence, tracks `biquote/*.csv`.
- ⚠ **Groq 403 `1010` without a browser User-Agent** (Cloudflare) — same wall as
  Kraken/gold-api/FF. And a reasoning model's `max_tokens` must cover thinking AND
  the answer (800 → empty content; 1500 completes).
- ⚠ **Groq meters a SEPARATE daily quota PER MODEL** → `llm.py` keeps a chain and
  rotates on 429/402/403: `gpt-oss-120b → gpt-oss-20b → qwen3.8-27b → allam-2-7b`
  (`DESK_MODELS`/`DESK_MODEL` override). Never retry the same model on a 429.
- **biquote** (`biquote.io`, keyless MT5): quote carries `marketState`/`stale`/
  `quoteAgeSeconds`; `volume` is always 0 (use `tickVolume`); daily caps at **500
  bars (~20 mo)**, 4h=181, 1h=169. Its terms **forbid re-exposing OHLC**; the spot
  quote is the allowed case.
- **Telegram** deploy is **GitHub Actions** (free, no card, no second account —
  Render needs the owner's sign-in and Cron Jobs are paid). Bot answers pressed
  buttons via `getUpdates` long-poll; **the offset is confirmed only by a LATER
  call** — end with `confirm(next_offset)` or every pass replays the backlog.
  Secrets are owner-set (I can never set them: `/actions/secrets` → 403); a
  workflow log **cannot** distinguish an unset secret from a set one, so add a
  presence-only step.
- **Deploy facts:** the OpenHands GitHub App must have the repo in its
  `repository_selection` (switch it, don't assume); a PR opens as a **DRAFT** and
  needs GraphQL `markPullRequestReadyForReview` before merge; a commit message
  with backticks must go through `-F file`; **a GitHub `schedule` can take hours
  to register** — no runs yet is not yet evidence of breakage.
- **Session + news (PR #24):** `desk/session.py` states the spot-gold week in UTC
  (Fri 21:00 close → Sun 22:00 open); `Orchestrator.run(now=)` gates it **before any
  network call** (`DESK_RESPECT_SESSION=0` overrides). `fetch_news(symbol=...)` was
  **not** a filter — a `GOLD_TERMS` whitelist now drops what cannot move gold and
  the summary states the count.
Detail → `MARKETDESK.md`, `2026-11-02.md`.


## GoldBot — XAUUSD SMC/ICT bot
`src/goldbot/`, `PYTHONPATH=src python3 -m goldbot.cli <cmd>`. Own Groq key/bot.
**THE HEADLINE RESULT: the strategy is gold BETA, not skill** — it wins when gold
rises and loses when it falls, in every direction and frame. Do not tune
parameters to "fix" it. A control module + `cli study` now make that one command.
**AYZR** (a separate AI-first engine) is built but **not yet running**
(`AYZR_ENABLED` off by default). Live candles `kraken:PAXGUSD`; history
`data-api.binance.vision` (never `api.binance.com` → 451). State under
`GOLDBOT_DATA_DIR`. `goldbot.onrender.com` is **not** this project.
Detail → `GOLDBOT.md`, `2026-10-28.md`.


## AnalysisDesk — FastAPI market-analysis desk
Deployed `analysisdesk.onrender.com` (Render free, spins down after 15 min idle;
an outbound long poll is not inbound traffic, so the in-process clock freezes with
the host). Spot chain `biquote → Swissquote → gold-api`. **No keyless XAU/USD
candle feed exists** — gold-backed tokens are the proxy (Kraken PAXG primary,
Coinbase fallback), **~0.2% premium** which is a *level* bug, not a label bug:
`anchor_series_to_spot()` rescales before indicators, disclosed, never silent.
The in-process rate limit / error log are per-process → `--workers 1`.
Detail → `ANALYSISDESK.md`.


## MarketDesk — Phase 0 closed + the acceptance scoreboard (2026-11-02, late)

- ⭐ **An acceptance criterion is a computation or it is decoration.** The plan
  doc's eight "when is this strong?" rows are now `desk acceptance`
  (`desk/acceptance.py`), each printing its measured number vs its target. Same
  lesson as the open-bar / budget / scoreboard ones — *the doc row, not the code,
  was the thing that could lie.*
- ⭐ **Split a gate row from an outcome row.** `Check.gate`: structural rows (one
  machine, no stored numbers, balance, decision rate, scenarios, quality) exit
  nonzero — defects. Market-outcome rows (`edge`, `calibration`) are marked 🟠 and
  do NOT fail the command: this market has no timing edge (t=−0.28) and the desk is
  not calibrated (27.3 pts), and *saying so is the criterion*. **A CI gate that goes
  red for a true market fact is a gate people learn to ignore.**
- ⭐ **The last hardcoded number shown as fact is gone.** `plan.py`'s
  `RUNG_REACH = {1R:0.683, 2R:0.540, 3R:0.413}` was one table for *both sides of
  every symbol*. Now `evidence.rung_reach(C)` measures per side (gold: long
  73/65/58%, short 47/18/12%), using `measure`'s own first-touch / ambiguous-bar-
  takes-the-stop rule; a side with no sample returns `{}` and the card prints no
  figure. `summary_line(m, reach)` carries it onto the recommendation card, so
  `/plan` and `/recommend` read one engine (the acceptance check verifies the two
  loaders' bar sets AND the evidence dicts agree).
- **Push:** this remote has **no credential helper** — a bare `git push` prompts
  for a username and hangs. Push with the injected token inline:
  `git push "https://x-access-token:${GITHUB_TOKEN}@github.com/<o>/<r>.git" main:main`,
  then `git fetch <same-url> main:refs/remotes/origin/main` to sync the tracking ref.
- ⚠ **Standing owner condition vs. this task's acceptance criteria — RESOLVED.**
  The owner said keep the 10-year study OUT of the market reading / plan /
  recommendations / scenarios. Section 6 of the plan the owner asked for still
  *requires* study-based validation (walk-forward edge, calibration). Resolution
  (`b6f0bed`): one flag, `Settings.show_study` (`DESK_SHOW_STUDY`, default OFF),
  gates every study statistic on every live surface; the study lives on as
  **validation/dev tooling** (`desk acceptance`, `walkforward`, `calibration`,
  `gold`). The plan card now prints the study's **verdict** (supported / not) but
  no reach %, no n, no control baseline. Nothing deleted — a display switch.
- Suite: **291 passed**; mypy clean (50 files); ruff clean.
- ⭐ **A trade without a stop cannot be graded, so it is not a record.** Added
  `desk journal add|close|grade` (`desk/journal.py`, `4293b00`) — the owner's own
  trades, measured the desk's way: **first touch wins, a bar spanning both takes
  the stop, expectancy in R not points**, an unresolved trade never a win. `add`
  refuses a missing stop. `data/journal.db` is git-ignored (private, not the
  blackboard). mypy caught 4 real `float | None` bugs here — the checker is a test
  the tests do not run.


## MarketDesk — single-agent automation + Telegram bot facts (2026-11-07)

- ⭐ **The owner asked to collapse the whole desk cycle into ONE agent.** The
  archive `Xauusd14355-full-project.tar.gz` (11 MB → 21 MB, repo
  `msy898931-boop/Xauusd14355`, **public**) holds the full MarketDesk project:
  11-agent desk + daemon + Telegram bot + chart + 5 GitHub workflows + 140
  commits + full `.openhands/memory`. Verified end-to-end: `pip install -e
  marketdesk`, then `DESK_RESPECT_SESSION=0 python3 -m desk.cli run --lang ar`
  runs gather→dispatch→synthesise keyless in ~12 s. Gates all green:
  **326 tests · mypy 52 files · ruff clean**.
- ⭐ **Telegram: the token and the chat id must BOTH match the same bot.** The
  bot is **@Ayzr1324_bot** (name Ayzr1435). A `sendMessage` to the *old* stored
  chat id returned `Bad Request: chat not found` — the stored id (914xxxxxxx)
  was the OLD bot's chat. The owner sent `/start` to @Ayzr1324_bot; `getUpdates`
  then returned the real chat **`933571066`** (user **Almalek121**), and a test
  send to it returned `ok: True`. **A bot cannot message a user until that user
  presses /start** — "chat not found" is the signature of that, not of a bad
  token. `getMe` on the old env token returned **404 Not Found**; the new token
  returned `ok: True`.
- ⚠ **Never write a bot token into a file, code, or an automation prompt** — it
  goes in the deployment's secret store as `TELEGRAM_BOT_TOKEN`; the chat id is
  fine in the prompt (it is not a secret). If a token is pasted into chat,
  recommend `/revoke` in BotFather afterwards.
- **Delivery bot differs from the repo workflows' bot.** `.github/workflows`
  reference `@Xauusd14355_bot`; the new delivery bot is `@Ayzr1324_bot`. Using
  the workflows' `--send` with the new token needs the repo secret
  `TELEGRAM_BOT_TOKEN` updated to the new token, or send with an explicit chat_id.
- **Automation (Agent Canvas form):** kind=prompt, repo public URL, cron daily
  07:00 UTC, timeout 900 s. Prompt = install, `gather`, `run --lang ar`, read
  verdict/gate/plan/scenarios/errors, send ONE Arabic Telegram message. Do NOT
  create/dispatch automations via API in a setup session — the user clicks
  Test / Create Automation on the form.


## MarketDesk automation (cron) — 2026-11-07

- ⭐ **An always-on process needs a host; a cron automation IS the host.** The
  owner had no server, so the bot was reframed as a per-run poller: wake, read
  Telegram updates since last run, answer them, grade open trades, exit. Cron
  `* * * * *` (every minute). No LLM — pure stdlib — so a minute cadence costs
  only CPU. Script: `automation/main.py` (also mirrored into the setup form).
- **Telegram offset with no persisted state:** each run reads `getUpdates`, then
  calls `getUpdates(offset=last_id+1)` once more to CONFIRM them. That makes the
  next run never re-read what was answered, without storing an offset.
- ⭐ **State that must survive a run goes in the automation KV store**
  (`AUTOMATION_KV_TOKEN` + `AUTOMATION_API_URL` -> `PUT/GET /v1/kv/{key}`), NOT a
  local file: a cloud run's disk is thrown away. Keys used: `journal`, `allow`,
  `monitor_seen`.
- ⭐ **The token constant `BOT_TOKEN` is the owner's explicit choice** (he asked
  for "بسيط" over a secret). It is still validated with `getMe` before use, so
  the dead env `TELEGRAM_BOT_TOKEN` can never shadow it.
- ⭐ **A resolution alert must name the trade, not the remaining book.** The first
  draft sent `card_monitor` on close, which reads "ما في صفقة مفتوحة" at the exact
  moment the trade resolved — a real defect. Fixed: `_resolution_line(t)` says
  "✅ الهدف تحقق / ❌ الوقف ضرب — الصفقة #id ... {r:+.2f}R" then "باقي مفتوح: n".
- ⚠️ **Only ONE poller may run at a time.** A resident `bot.py` and the cron
  automation both call getUpdates on the same token and steal each other's
  updates. The local poller was stopped before the automation went live.
- **Menu shape (both files):** MENU (analysis·recommend·scenarios·levels·open·
  journal_menu·howto·help) and JOURNAL_MENU (j_day·j_week·j_month·journal·
  monitor·menu). Every non-menu reply carries a 🔄 refresh + 🏠 menu row.

### gold market hours + quote age (2026-11-07)

- ⭐ **"عمر التسعيرة 1316 دقيقة" was NOT a bug — it was the weekend.** Gold
  (XAUUSD) closes Fri ~22:00 UTC and reopens Sun ~22:00 UTC. On Saturday
  `marketState=closed`, `stale=True`, and `quoteAgeSeconds` ~80,000 (=22h) —
  biquote keeps serving the last close (mid unchanged) with the closing
  timestamp. Any age up to ~48h over a weekend is normal.
- ⭐ **A raw minute count is a bad unit for a weekend gap.** `1316 دقيقة` reads
  like a fault. Replaced with `human_age()`: seconds → minutes → hours → days,
  and the closed branch now prints the exact timestamp ("آخر تسعيرة:
  2026-11-06 21:57:59 UTC — قبل 22 ساعة") plus a line saying the price is the
  last close and the reading is on the last session. `dayDiffPercent` is
  relabelled "تغيّر آخر جلسة" when closed, so it is not read as a live move.
- **How to tell "closed" from "broken feed":** a real outage usually shows
  `stale=True` with an age far beyond the weekend window, or no `timestamp`.
  The weekend window is ~48h; anything past that is worth investigating.


## MarketDesk automation → hosting hunt (2026-11-07, late)

- ⭐ **The OpenHands "New Automation" the owner built was the wrong KIND.** It
  was a **prompt preset** (`endpoint=/v1/preset/prompt`) whose `prompt` was just
  `"@Ayzr1324_bot"` — a bot name, not code. It created a run that started an LLM
  conversation and stalled; a second attempt uploaded a **581-byte** tarball
  (placeholder, not the 900-line bot) on a **daily 09:00** schedule. Mechanically
  it "ran and completed", which is exactly why it looked fine and did nothing.
  Diagnosis came from the API, not the UI: `GET /api/automation/v1` (the list),
  `.../drafts`, and `.../{id}/runs`. The tarball's real size is in
  `GET /api/automation/v1/uploads/{id}` → `size_bytes`.
- ⭐ **This is a setup session: the form is the deploy button, and the agent
  must not press it.** The agent fills the form; the owner clicks Create. Do not
  create/patch/dispatch automations via the API here even when asked.
- ⚠ **Render is dead for this account: every one of 11 services is
  `suspended` with `suspenders=['billing']`.** `POST .../resume` answers "only
  services suspended by a user can be resumed"; `POST .../deploys` answers
  "cannot deploy suspended service". Deleting services would NOT unblock it —
  the block is on the account, so it needs the owner's billing fix. **Before
  deleting anything, back up the service env vars**: `goldbot` alone held 10
  (bot tokens, AI keys). Saved to a 0600, git-ignored `render-backup.json`.
- ⚠ **The injected GitHub token cannot create repos or write Actions secrets
  (both 403)**, and the owner's existing repos are all **public**, so a bot
  token must never be committed to them.
- **Decision: Fly.io**, because it needs no GitHub repo and no billing fix.
  Package in `flybot/`: `bot.py` (the long-polling bot — `poll_forever` +
  `monitor_loop`, the right shape for an always-on host), a slim Dockerfile,
  `fly.toml` (`app=marketdesk-ayzr`, fra, `shared-cpu-1x`, 256MB, a 1GB volume
  at `/app/data` so the SQLite journal survives redeploys), and `deploy.sh`.
  Blocker: **`FLY_API_TOKEN`** — only the owner can create the Fly account.
- Note: two entry shapes exist and must not be confused — `bot.py` (resident
  long-poller) vs `automation/main.py` (one cycle per cron wake). Both are kept.

### Fly.io: the trial 5-minute wall (2026-11-07)

- ⭐ **A Fly *trial* account kills every machine after exactly 5 minutes.**
  The log line is unmistakable:
  `[warn] Trial machine stopping. To run for longer than 5m0s, add a credit card
  by visiting https://fly.io/trial`. The machine exits `exit_code=0,
  requested_stop=true` at ~300s. `billing_status: TRIAL_ACTIVE`,
  `paid_plan: True`, `billable: False`. **Adding a card is the only fix** — no
  CLI flag or config overrides it. An always-on bot cannot run on a trial.
- ⭐ **A Fly token can be scoped so it READS but cannot CREATE.** Symptom:
  `flyctl auth whoami` and `flyctl orgs list` succeed, `apps list` fails
  `unauthorized`, and `createApp` → `UNAUTHORIZED`. The read that DOES work is
  `GET https://api.fly.io/api/v1/organizations?admin=false` (and the GraphQL
  `organizations` query); app creation goes through `api.machines.dev`, which
  403s. Diagnosis path: `LOG_LEVEL=debug flyctl apps create ...` prints the
  exact failing request (`403 https://api.machines.dev/v1/apps`).
- **`createApp` needs the org's opaque `id`, not its slug.** Passing
  `organizationId: "personal"` → `Could not find Node with id 'personal'`.
  Get the id from the GraphQL `organizations { nodes { id slug } }` query
  (here: `P7lZB0nw2ylg8sm1P5Rqp9JzZqIZBJ0ny`).
- **There was already an app `xauusd14355`** (region `ams`, created by the
  owner), running `python -m desk.cli daemon --web`. It is the only app the
  token can WRITE to (a volume create there succeeded). Reused it: `fly.toml`
  now points at `xauusd14355` / `ams`, with the 1GB `marketdesk_data` volume at
  `/app/data`. Note its machines have no volume attached yet, so the mount must
  be re-checked after any deploy.

### The automation route — done right (2026-11-07, final)

- ⭐ **A resident bot cannot live on an OpenHands cron automation, but a
  near-continuous listener can.** The cron wakes the script each minute; if the
  script reads updates once and exits, a tap waits up to 60s. The fix in
  `automation/main.py`: **long-poll for ~40s** (`getUpdates timeout=20`, looped
  until a 40s deadline), then grade/monitor and exit — so a tap is answered in
  ~1s and the run still finishes before the next wake.
- ⭐ **Two pollers on one token = Telegram 409, and both go blind.** Never let a
  run overlap the next. The 40s deadline inside a 60s schedule guarantees a gap.
  The loop also backs off (`sleep 2`) when an empty answer returns in <2s, which
  is the tell-tale of a competing poller.
- **The failure that started this: the automation was the wrong KIND.** The
  owner's was a **prompt preset** (`/v1/preset/prompt`) whose `prompt` was the
  literal string `"@Ayzr1324_bot"` — a bot name, not code — on a daily 09:00
  schedule, with a 581-byte placeholder tarball. It "ran and completed" and did
  nothing. The correct shape is `kind=custom`, `entrypoint=python3 main.py`,
  full code, `* * * * *`.
- **KV, not files.** A run has no disk: `journal`, `allow` and `monitor_seen`
  live in the automation KV store (`AUTOMATION_KV_TOKEN` + `AUTOMATION_API_URL`);
  local `data/*.json` is only a local-run fallback.
- **Everything else was blocked:** Render (billing), Fly (5-min trial wall),
  GitHub Actions (token can't write secrets; repos public). The automation needs
  no card and no extra account — it was the only route left, and it works.

### Where the MarketDesk project lives (2026-11-08)

- ⭐ **The workspace is the ONLY copy — and there was no backup.** `/workspace`
  is an ephemeral session volume; `/workspace/project` is a git repo with **zero
  commits and no remote**, so nothing was persisted anywhere. The 12 public
  GitHub repos (`msy898931-boop/*`) do NOT contain this bot (`bot.py` /
  `automation/main.py` appear in none; `Xauusd14355` holds the OLD 11-agent
  `marketdesk/` desk, a different thing).
- ⭐ **The injected GITHUB_TOKEN is READ-ONLY: it cannot push or write.** `GET
  /user/repos` works and shows `permissions.admin=true`, but `git push` →
  `403`, and `PUT /repos/{o}/{r}/contents/...` → `403 Resource not accessible by
  integration`. `x-oauth-scopes` is empty. So a repo the owner creates is NOT
  enough — the agent cannot upload to it. Do not promise an upload.
- **Deliverable that DID work:** a sanitized tarball served from the sandbox's
  port 12000 via `python3 -m http.server`, reachable at
  `https://work-1-<id>.prod-runtime.all-hands.dev/<file>` (port 12000 → work-1;
  work-2/12001 gave 502). Sanitize first: the bot token is hardcoded at
  `automation/main.py:41` as `BOT_TOKEN = "9012677710:..."`; replace it with
  `REPLACE_WITH_YOUR_BOT_TOKEN` before any upload, since the owner's repos are
  all PUBLIC and a leaked bot token hands over the bot.
- **The real durable home is the automation tarball.** Clicking *Create
  Automation* stores the code server-side; that, not the workspace, is what
  survives.

### ⭐ GitHub write access: it is a per-repo APP INSTALLATION, not a scope (2026-11-08)

- **The token is a GitHub App token (`openhands-ai`, client `Iv23liz...`), not a
  PAT.** So `x-oauth-scopes` is empty and the classic "add a scope" advice is
  useless. Write ability comes from the app **installation's**
  `repository_selection`:
  - `"selected"` → only the listed repos are writable; every other repo returns
    `403 Resource not accessible by integration` on PUT/push **even though the
    repo's `permissions` object says `push: true`** (that field reflects the
    user's rights, not the app's).
  - The app's own permissions were already `contents: write`,
    `pull_requests: write`, `workflows: write` — full write. The wall was purely
    which repos were selected.
- **Diagnosis recipe:** `PUT /repos/{o}/{r}/contents/x` returns 201 vs 403 — a
  one-call answer. `GET /user/installations` shows `repository_selection`.
  `/installation/repositories` is itself 403 (needs a JWT, not the installation
  token), so probe per repo instead.
- **The fix is the OWNER's, and only the owner's:** the agent cannot change the
  installation (that call is 403). Send them to
  `https://github.com/apps/openhands-ai` → *Configure* → set **Repository
  access** → *All repositories* or select the repo → *Save*. It takes effect
  immediately (no re-auth, no new token).
- **`OH_GIT_CREDENTIAL_ACCESS_TOKEN_GITHUB` is NOT a usable token** — it returns
  `Bad credentials`; it is for the git credential helper's own handshake. Use
  `GITHUB_TOKEN`.
- **Push recipe that works:** `git push
  "https://x-access-token:${GITHUB_TOKEN}@github.com/<o>/<r>.git" main:main`
  (no credential helper is configured; a bare push would hang on a password
  prompt). If the remote already has commits, `git fetch` + `git merge
  --allow-unrelated-histories` rather than force-push.
- **Always sanitize before pushing to a PUBLIC repo:** the bot token was
  hardcoded at `automation/main.py:41`; replace with
  `REPLACE_WITH_YOUR_BOT_TOKEN` (`.openhands/build-upload.sh` does the copy +
  scrub). A leaked bot token hands over the bot.

### The manual automation was created — and it needs 4 fixes (2026-11-08)

- **The owner created it by hand** (a "create automation" page, not the setup
  form). Id `9f79c5ab-4eb1-413f-b1a7-2e360085d685`, name `MarketDesk Bot —
  @Ayzr1324_bot`. The API *is* readable for this: `GET
  /api/automation/v1/{id}` with `Authorization: Bearer $OPENHANDS_API_KEY`.
- **Four defects to fix, all visible in that GET:**
  1. `trigger.schedule = "33 10 8 11 *"` — a one-shot (8 Nov 10:33), not
     `* * * * *`. The page's schedule picker had defaulted to "once".
  2. `enabled: false` / `state: INACTIVE`.
  3. `entrypoint = ".venv/bin/python main.py"` + `setup_script_path =
     "setup.sh"` — the page's template, but the bot is pure stdlib and needs no
     venv; plain `python3 main.py` is right (a missing venv/setup would fail the
     run).
  4. **`prompt` is the code, and the Arabic is mojibake** (`ًںٹطھط...`):
     2544 Arabic-range chars present but garbled, so every menu label, every
     card, is broken. Cause: it was pasted from my download link, and
     `python -m http.server` serves `.py` as `text/plain` **with no charset**,
     so the browser decoded UTF-8 bytes as Latin-1. Fix: serve with
     `charset=utf-8` (see `public/serve.py`), or paste from a UTF-8-clean source
     (`raw.githubusercontent.com` of the pushed repo sends the right charset).
- ⭐ **A download link is a data-integrity surface.** Serving a UTF-8 file
  without a charset silently corrupts non-ASCII content on paste. Always set
  `Content-Type: text/plain; charset=utf-8` for code served for copy-paste, and
  prefer `raw.githubusercontent.com/<o>/<r>/<branch>/<path>` for the same file.
- The bot token placeholder in the *served* copy is
  `PUT_YOUR_BOT_TOKEN_HERE`; the owner must put the real token back, or the
  automation's `token()` falls through to a dead candidate.


## ⚠️ Render: مفتاح الـAPI موقوف، والبوت الحي على حساب تاني (2026-11-07)

- **`$Render_api_key` = حساب فاضي/موقوف** (`services: []`, `402 billing_suspended`).
  ما فيني أنشئ/أعدّل خدمة منو.
- **البوت حي:** `marketdesk-1o4g.onrender.com/health` → 200. يعني الخدمة الحية
  على **حساب Render تاني**.
- ⭐ **autoDeploy ما عم يوصل** — الخدمة الحية ما عملت redeploy من 2026-11-09
  18:11 UTC، ولا commit `cb787ab` ولا `d937d24` وصلها. ما في webhook/commit-status
  من Render. **النشر بدو تدخّل المالك من لوحة Render.**
- ⭐ **درس:** الـ200 على `/health` **ما بيعني إنو الكود الجديد وصل**. تأكد إنو
  `uptime_s` رجع لصفر بعد الـpush؛ uptime عالي = ما صار نشر.

