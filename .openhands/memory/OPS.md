# التشغيل — Render، الأمان، الأرشيف، عزل الاختبارات

---

## MarketDesk — access is a DENY list (2026-11-17)

- ⭐ **Removing a chat needs a DENY list, not a shorter SEED_CHATS.** Five paths
  hand access back: the seed, `data/allow.json`, the pinned backup's `allow`
  (replayed EVERY boot -- free Render has no disk), `handle()` which subscribed
  any stranger who messaged, and `DESK_BACKUP_CHAT`. `DENY_CHATS` is subtracted
  in `_allowed()`, and every grant path funnels through it.
- ⭐ **`AUTO_ADD` defaults OFF.** The owner manages the roll from the chat:
  «شيل مشترك 123» / «ضيف مشترك 123». Parse it BEFORE `parse_watch_command` --
  «شيل مشترك …» otherwise reads the id as a price and drops a level.
- ⚠️ A new persisted file that must survive a restart needs THREE things: the
  path filtered on read, an entry in `_dump_journal`, AND its mtime in
  `backup_loop`'s stamp -- `deny.json` was missing the stamp and a removal
  never reached the pin.

## MarketDesk — Render: the quota is a workspace-wide kill switch (2026-11-07)

- ⭐ **750 free instance-hours are per WORKSPACE and shared by every free
  service; run out and Render suspends them ALL** until next month. 11 services
  on the old workspace → all suspended 2026-11-05, `Monthly Quota Exceeded`.
  **One free service only** (~720 h/mo). A second service "as a backup" is what
  trips the cap — the same mistake, wearing a different hat.
- ⭐ **A free web service sleeps after 15 min with no inbound traffic, and a
  sleeping bot answers nothing.** So `/health` + a keep-alive every 5 min. A
  *web* service (not a background worker) because a background worker is a PAID
  type, and a web service can hold the same long-polling threads anyway.
- ⭐ **Render free = no persistent disk, no KV persistence.** `journal.db` is
  ephemeral there; the bot survives a restart, the journal does not. Durable
  needs a paid instance + disk at `/app/data`, or a pinned Telegram backup.
- Render appends a suffix: `marketdesk` → `marketdesk-1o4g.onrender.com`.
- Live: one free web service `marketdesk`, `/health` 200, Telegram 409 (Render
  owns the poll), auto-deploy on, keep-alive workflow run #1 success.
- Details: `.openhands/memory/2026-11-07.md`.

### Render: durable journal + self-keep-alive (2026-11-07, late)
- **Free Render = ephemeral disk.** Durable journal without paying: upload it to
  a chat as a document and **pin** it; restore from `getChat` →
  `pinned_message.document` at boot, only into an empty journal. `getChat`
  returns `pinned_message` **only when something is pinned**.
- **A free service can keep itself warm** by pinging its own
  `RENDER_EXTERNAL_URL` every 10 min (inbound by arrival). It cannot detect an
  outage — that is what an uptime monitor is for.
- **The Render API key is account-scoped** (old key 404s on the new account's
  service). `DELETE /v1/services/<id>` → 204. A deploy stuck at
  `update_in_progress` may already be done — trust a rising `/health` uptime.
- **This GITHUB_TOKEN cannot set Actions variables or create gists** (403), so a
  workflow must carry its own default URL.

### ⭐ "The bot is silent" on Render = the port was bound too late (2026-11-07)
- A Render **web service must bind its port before anything that can block.**
  Calling a network function (a Telegram restore) before `serve_forever` made
  Render's port scan fail → `Port scan timeout reached, no open ports detected`
  → kill and restart, forever. Serve first; do everything else after.
- Diagnose in this order: **`getUpdates`** (a 409 = a poller holds the lock; a
  *result* = nothing is polling) → **`/health` uptime_s** (small = it restarted)
  → Render logs for `Port scan timeout`. **`getWebhookInfo.pending_update_count:
  0`** is the cleanest proof the bot is consuming.
- Run the restore off the critical path (own thread, bounded join), supervise
  every loop (restart a thread that dies), and keep `/health` unable to block.

### ⭐ Chat ids are strings — never `sorted()` them to pick a person (2026-11-07)
- The journal backup was landing in the **guest's** chat, not the owner's:
  `sorted(load_allow())[0]` with ids as strings put `'8545528489'` before
  `'933571066'`. Pick the owner by name (`SEED_CHATS[0]`), never by sort order.
  Owner = `933571066` (@Almalek121 / <owner-name>); guest = `8545528489`
  (@E_1_code / "00").
- The backup lives as a **pinned document** in the owner's chat with the bot —
  that is where the owner can see it. Remember the pin in `data/pin.json` and
  look there first on restore.

### The desk trades its own book (2026-11-07)
- **Gold lot math:** 1 lot = 100 oz, so **0.01 lot = $1 per $1 move** -- the
  owner's $ window *is* the point window. Keep every knob in dollars
  (`POINT_VALUE = LOT*100`); `points = usd / POINT_VALUE`.
- **One engine:** `plan()` returns the sized decision or None; `card_recommend()`
  renders that same plan. Never a second copy -- the card would drift from the
  trade the desk took.
- **A stop inside the noise is not a stop:** place it just beyond the nearest
  level (long below support / short above resistance), then cap into the window.
- **Two-trade rule:** open if `len(open) < MAX_OPEN` and (no same-direction open
  OR read is strong ≥5/6 frames); if the first is ≥50% to target, decline a
  same-direction signal ("the first is enough").
- ⚠️ **Signed vs absolute:** `_winning()` compared signed progress against a
  signed span, so a short at a LOSS counted as winning. Compare `abs(span)`.
- `desk_tick()` split from `desk_loop()` for offline testing; `DESK_AUTO=0` is
  the kill switch.

## MarketDesk — Render: API service vs render.yaml, and the commit oracle (2026-11-10)

- ⭐ **A service created via `POST /v1/services` (inline `envVars`) IGNORES
  `render.yaml`.** The repo Blueprint never applies to it, so a behaviour switch
  must be right in the CODE default. `DESK_NEWS_LIVE` defaulted to 0 → live
  Arabic news was silently OFF in production while working locally. Fixed by
  defaulting it ON in code (`00bd6dd`).
- ⭐ **`/health` `commit` (+ `uptime_s` resetting) is the deployed-commit
  oracle.** `/health` 200 does NOT mean the new code is live. After a manual
  deploy it read `3836698` with `uptime_s` reset — proof. A push alone deploys
  nothing here.
- ⭐ **The new secrets never arrived.** `RENDER_DEPLOY_HOOK` / `RENDER_API_KEY_NEW`
  read empty (`${#VAR}`=0) across a terminal reset and a ~70-name probe, while
  TELEGRAM/GITHUB/Render_api_key inject fine. **Fastest no-secret deploy: paste
  the Deploy Hook URL straight into a browser.** `$Render_api_key` is the OLD
  account's key (0 services); the live service is on the new account.

## MarketDesk — the archive the owner sent (2026-11-12)

- ⭐ **A `work-1-*` download link is a SESSION host — it dies with the sandbox
  that served it.** The owner's link `work-1-shocrkxozkaqdglp…` 404s on curl AND
  in the browser; it is a different host from this session's
  (`work-1-vdueockkqyznsbyj…`). But the archive itself was already on disk:
  `/workspace/Ayzr1435-download/Ayzr1435-full.tar.gz` (6.4 MB gz → 37 MB / 102
  files), with `index.html` beside it and a **SHA-256 that matched the page**
  (`2081bfd4…`). So "the link is dead" ≠ "the file is gone" — check disk first.
- The archive is the **2026-11-11** snapshot of this repo, so it PREDATES today's
  map/chart work (`bot.py` 4203 lines there vs 5285 now; no `map.html`). Contents:
  `bot.py` engine · `app.py` Render wrapper · `tests/test_engine.py` (137) ·
  `backtest/` (duka_2026 year study, 34 MB of it) · `data/journal.db` (empty) ·
  `.openhands/memory/` (the sanitized mirror) · `flybot/` · `render.yaml`.
- ⚠ **A real leak — FIXED 2026-11-17.** The mirror claimed "two personal emails
  were replaced with `<owner-email>`", but `2026-11-07.md`/`2026-11-13.md`/
  `MEMORY.md` still carried the two raw emails and the owner's full name, and the
  repo is **public** (`private: false`). A note that says a redaction happened is
  not the redaction. Now redacted to `<owner-email>` / `<render-account-email>` /
  `<owner-name>`. Note the repo OWNER (`msy898931-boop`) is the URL itself, so
  that string stays — redacting it in prose is theatre. Chat ids stay too: they
  are already in the public `bot.py` `SEED_CHATS`. The remaining `@Almalek121`
  handle is a Telegram public handle, kept for identification.
- ⚠ **A committed mirror can be TRUNCATED by the sandbox.** On session start
  `.openhands/memory/MEMORY.md` had lost its last 153 lines (uncommitted deletion,
  `git status` showed it modified) — the workspace copy the sandbox normally
  injects was missing. Restore with `git checkout -- .openhands/memory/MEMORY.md`
  before editing, or a commit would silently drop that content. The workspace
  source (`/workspace/project/.openhands/memory/`) does not exist on a fresh
  checkout; the repo mirror is all there is.

## MarketDesk — leak redacted + test isolation (2026-11-17)

- ⭐ **Redact only what is NOT already public.** The mirror's note claimed the
  two emails were replaced — they were not (raw in 3 files, repo public). Now
  `<owner-email>` / `<render-account-email>` / `<owner-name>`. The repo-owner
  string `msy898931-boop` (the URL) and the chat ids (in public `bot.py`
  `SEED_CHATS`) are NOT redacted — redacting those is theatre. Commit `54defca`.
- ⚠ **A redaction commit hides the value from HEAD, not from HISTORY.** The old
  commit still holds the raw emails and the repo is public; a real purge needs
  `git filter-repo` + force-push (needs the owner's OK). Said so to the owner.
- ⭐ **A gitignored path a test READS needs the same isolation as one it
  WRITES.** `data/journal.db` is gitignored → a clean checkout has no `trades`
  table → `open_trades()` died with "no such table" in 2 tests. `setUpModule()`
  now redirects `bot.DB_PATH` (temp) + `_init_db()`, like it already did for
  `STICKY_PATH`. The one study test now tolerates a missing
  `backtest/duka_2026.json` (asserts the "no study data" branch). Suite **288
  green** on a clean AND a working checkout. Commit `ded953b`.
- ⚠ **The committed memory index can be truncated by the sandbox** (lost 153
  lines, uncommitted, this session). `git checkout -- .openhands/memory/MEMORY.md`
  first. The workspace source dir does NOT exist on a fresh checkout.
- ⚠ **Lint baselines in the notes were STALE.** Re-measured: ruff `bot.py` **41**
  (was noted 16), ruff `tests/test_engine.py` **5** (was noted 4), mypy **3**.
  `AGENTS.md` corrected to 288 tests / ruff 41. `ruff`/`mypy` need
  `pip install` in this image. Always re-run, never trust the note.


## MarketDesk — deployed + the Render env-var trap (2026-11-24)

- ⭐ **Live is now `49d1647`: `alerts: on`, `confirm_only: on`.** Verified from
  outside, three times: `/health` is the only oracle that a deploy took the
  promise. `commit` changed AND both flags flipped in the same payload.
- ⭐ **`confirm_only` needed the SAME env-over-blob guard as `alerts`.** The
  pinned settings blob wins on every boot (Render has no disk), and it still
  said `confirm_only: false` from before the feature existed — so
  `DESK_CONFIRM_ONLY=1` would have survived exactly one container lifetime.
  Generalised to a `(settings key, env var)` table; both directions tested
  (env 1 beats pinned false, env 0 beats pinned true).
- ⚠⚠ **`PUT /v1/services/{id}/env-vars` REPLACES the whole list.** Sending two
  keys wiped `TG_TOKEN`, `DESK_SYMBOL` and four gate vars. 200 + a body echoing
  my keys looked like success; the live container kept serving from memory, so
  `/health` stayed green and the damage would only appear on the NEXT restart
  (`app.py` → "no token", exit 2). **A green `/health` after an env change
  proves nothing about the env.** Read the full list, append, PUT all of it
  back, then GET and compare the count.
- ⚠ **A test that writes `settings.json` must use its OWN temp dir.** Two new
  restore tests shared `_STICKY_DIR`, so the first left a file behind and the
  second's `not SETTINGS_PATH.exists()` guard skipped the restore — the
  assertion went vacuous (and broke a sibling test). Fresh `mkdtemp` per test +
  `shutil.rmtree` in `finally`.
- 436 tests green; ruff 43 / tests 4 / mypy 3 — all == HEAD baseline.
  ⚠ mypy caught a real one the suite did not: reusing the name `raw` (already
  `bytes | None` in `restore_journal`) for an env string → `str | None`
  assignment error. Renamed to `env_raw`.
- ⭐ **The owner's panel choice is durable; the pinned blob is the proof.**
  Read it: `getChat(owner)` → `pinned_message.document` →
  `getFile` → download → `blob["settings"]`. It said `alerts: false` — his own
  mute — while `confirm_only` was on from the env. Two sources, two values, no
  contradiction. ⚠ Never leave `DESK_ALERTS` in Render: an env value beats the
  blob every boot and would undo his silence. ⚠ Telegram `getChat` needs a
  FORM body, not JSON (`400: chat_id is empty`).


## Test isolation — the order-dependence bug (2026-12-30)

- ⭐ **A test that stubs a module global with `=` instead of `patch.object` is a
  landmine for every test that runs AFTER it, and every one of them passes when
  run alone.** Measured: 21 of 927 red in discovery order, all green in
  isolation. Four separate leaks, fixed in one pass:
  - `PlaybookSourceSwitchTest` bare-assigned `read_market/_levels/plan/bars/atr/
    adx_series/map_analysis` (→ `KeyError: '15m'` in `ReadMarketTest`);
  - `_AutoStubCase._GLOBALS` did not list `plan`, `adx_series`, `map_analysis`,
    `PLANS_ALERT_ONLY`, so the snapshot restore silently skipped them;
  - `WatchPointsTest` read the SHARED module journal while `restore_journal()`
    refuses a non-empty journal, so a class that journaled a trade made it
    assert against a restore that never ran (class now owns a temp DB);
  - `tests/test_gate.py` had NO module isolation → `_dump_journal()` hit the
    real gitignored `data/journal.db` ("no such table: trades"); it now has
    `setUpModule/tearDownModule` redirecting `bot.DB_PATH` + `_init_db()`.
- **The diagnostic that works** (counting failures does not): run each test
  class in ONE process and diff the identity of every callable module global
  before/after the class; the first class with a non-empty diff is the leak.
  `/tmp/bq/leak2.py` is the throwaway version of it.
- **A snapshot list is the part that drifts**, not the restore code — when you
  add a stub to a test, add the name to `_GLOBALS` (or use `patch.object`).
- Baselines re-measured this day: **927 tests**, ruff `bot.py` 44, ruff
  `tests/test_engine.py`+`test_gate.py` 11, mypy 3. `AGENTS.md` corrected.
