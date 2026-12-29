# الويب — الخريطة، اللوحة، البوابة، الرسوم

---

## MarketDesk — the owner's web panel (2026-11-17)

- ⭐ **"Add a shortcut" is what you get when there is NO install button.** Proved
  with Chromium 156 over CDP against the live site: `getInstallabilityErrors`
  returned `[]` and `beforeinstallprompt` fired under every UA (Android,
  Telegram WebView, iOS). The PWA was always installable. The bug: `#install`
  stayed `hidden` unless the event fired, so when a browser withheld it he had
  no button and fell back to the menu, which only offers "add a shortcut". Fixed
  with a 1.5s timer that shows the button anyway (gate/app/panel).
- ⭐ **The panel gets its OWN key, never the gate password.** The gate password
  is shared with friends, so a panel behind it would hand them the switches.
  `DESK_OWNER_KEY` + `desk_owner` cookie + its own throttle. **Empty key =
  panel CLOSED (503); it never falls back to the gate.** Verified live: gate
  password at /panel-login = 401, owner key at /gate = 401, a real gate cookie
  at /panel.json = 401.
- ⭐ **Two surfaces, one function.** `desk.panel_items()` (list + labels from
  `GATE_LABELS`) and `desk.apply_panel_action()` (the flip); the Telegram
  dispatcher now calls that same function instead of its own copy, so the page
  and the card cannot disagree.
- ⭐ **A second app needs a different `id`, `start_url` AND icons.** A shared
  `id` makes Android treat them as one app, so "install" adds a shortcut to the
  wrong screen. The panel has `id=/panel`, its own `panel-*.png` icons.
- 745 tests (727 + 18 panel). ruff/mypy: zero NEW findings vs HEAD (modern ruff
  reports 44 on bot.py, not the stale baseline's 16 -- compare rule SETS, not
  totals). `DOSSIER-AR.md`/`charts/` left untracked on purpose.

## Map page speed + escaping (2026-11-17)

- ⭐ **One page load read the same frame at three depths → three round-trips.**
  `map_payload` was 24.0s; `bars()` now caches each frame for 5s keyed by
  **timeframe only** (`BARS_TTL`/`_BARS_CACHE`/`_BARS_LOCK` — ThreadingHTTPServer,
  so the lock is mandatory). A shallow read is served from the cached deeper
  frame: **24s → 3.6s cold / 0.3s warm**, bar calls 12 → 6 (one per frame).
- ⭐ **Never answer a DEEPER request from a shallower cache** — that is a silent
  truncation and every level built on it uses a shorter window. `hit[1] >= limit`
  serves, else refetch at `max(limit, depth)`. The QUOTE is never cached.
- ⭐ **`map.html` had no escaping helper at all.** A plan's `label` (owner's own
  typing) and news `tag`/`title`/`when` (third-party RSS) went raw into
  `innerHTML`; the cards escaped only the *title*, so `card_full`, `card_news`,
  `daily_analysis` printed a raw `<b>` from the feed. One `esc()` in the page +
  `esc()` on tag/when in all three cards.
- ⚠ **Mutation-check a security test or it may be a no-op.** My first escaping
  test passed with the hole restored — I had reverted only ONE of three sites.
- `PLANS` is read at CALL time and only loads at boot (`data/plans.json` or
  `DESK_PLANS`); there is no runtime "add a plan" path, so no staleness bug.
- Suite **517**, ~56s (the cache speeds the tests too). Commit `6c8b0dd`.

## PWA: the map is the app (2026-12-04)

- ⭐ **The map page is now an installable app** (owner: "make THIS the app").
  `manifest.webmanifest` (start_url /map, standalone, portrait, RTL, dark) +
  `icons/` (4 PNGs) + `sw.js`. NOT a Play Store listing — that was explained
  and declined (25$, identity on the page, WebView-spam rejection).
- ⭐ **No PIL on the free plan → `tools/make_icons.py` writes PNG by hand**
  (RGBA rows + zlib + struct chunks). Never rewrite it with PIL.
- ⭐ **The worker must never pre-cache `/map`** — at install the caller is
  logged out, so it would cache the 302→/login and pin the app on the login
  page forever. Pre-cache icons+manifest only; cache the page after a real load.
- ⭐ **Never cache a number.** /map.json, /chart.json, /price, /login, /gate,
  /health are excluded; offline says "no connection" instead of a stale price.
- Gate lets manifest/sw/icons through (a launcher fetches them before login,
  they carry no numbers); `/map` still needs the cookie. Icon route is an
  allow-list of 4 names — `/icons/../../app.py` is 404.
- Suite 504. Commit `b3ad873`. Live: 6 assets 200 with right MIME, /map 302
  and /map.json 401 without a cookie, 200/200 with one.

## The gate: friends read the desk, the world does not (2026-12-04)

- ⭐ **The desk was PUBLIC until now.** `/map`, `/map.json`, `/chart.json`,
  `/price` answered any caller with the owner's entry, stop, dollar size and
  journal. He asked for his friends to read it from a phone with **ONE shared
  password**, unlimited friends. Built the gate: `DESK_GATE_PASSWORD` set ->
  stranger gets 302->`/login` (browser) or 401 (API) on every route except
  `/login`, `/gate`, `/health`. Unset -> behaves exactly as before, so nobody
  is ever locked out of his own page.
- ⭐ **The cookie is HMAC-signed over its own expiry -- no session store**,
  the only state that survives a restart on a diskless free plan. Key derived
  from the password, so **changing the password kills every old cookie**. 8
  wrong guesses per client per 15 min. `Secure` only when
  `X-Forwarded-Proto: https`.
- ⚠ **`/health` must stay open** (Render polls it) and must never carry a
  level or a price -- counts and flags only. A test pins that.
- ⚠ **A redirect test must not follow the redirect** -- urllib follows 302,
  so a gate test silently passes on the login page. `_NoRedirect` needed.
- 15 gate tests, real loopback server, no mocks. Suite 498. Commit `58ff877`.
  Live: /map 302, /map.json 401, wrong pw 401, right pw 200 + cookie, /map 200.

# Project memory — index

Three projects live in this workspace. This file is the durable index; the full
detail for each is in the archive beside it.

## MarketDesk — the live map got a chart (2026-11-07)

- ⭐ **The bot already HAD a live map page — I nearly built a second one.** The
  owner said "رسملي ياها على مخطط... بدي ياها تصير متلكن تماماً" (draw it on a
  chart, exactly like the bot's). I started hand-rolling a standalone
  `public/xauusd-map.html`, then found `app.py` already serves `/map` (page) +
  `/map.json` + `/price` on the Render web service. **The right move was to ADD
  the candle chart to the existing live page, not ship a separate static file.**
  Lesson: before drawing "like the bot", grep the repo for an existing web
  surface (`app.py` `do_GET`, `map.html`). The owner's "exactly like the bot"
  meant *same numbers*, and the page already had them.
- ⭐ **A chart level must split on the QUOTE price, not the last bar's close.**
  First cut took `live` from `closes[-1]`, so the chart's `_zones` landed one
  zone off the card's (`(4099,24)` vs `(4101,24)`). The cards split zones on
  `quote()["mid"]`; `chart_payload()` now reads the same `quote()` and the zones
  match the card byte-for-byte. Test `test_the_chart_zones_match_the_map_card`
  pins it.
- ⭐ **Draw the RSI line with the SAME recursion, not a reimplementation.**
  `_rsi_series()` is `rsi()` unrolled over the series; its last point equals
  `rsi(closes)` to the float (test asserts `places=6`). A chart that re-derives
  an indicator is a second engine that will drift.
- **A far zone must not squash the tape.** Clip the price window to candles +
  day range; a zone outside it is skipped (`inRange`), never allowed to stretch
  the y-axis. Also truncate zones to the card's `[:4]` / liquidity `[:3]` — the
  page may not show a level the Telegram card does not.
- New surface: `bot.chart_payload(tf, limit)` → `{bars,rsi,zones,liquidity,res,
  sup,dayHigh,dayLow,live,...}`; `app.py` `/chart.json` (cached `CHART_CACHE_S=20`);
  `map.html` `drawChart()` canvas + `chartTick()` every 30s. Suite **179 tests**
  (5 new ChartPayloadTest pass; the 1 pre-existing `test_the_win_rate_line_
  names_its_source` fail is unrelated). ruff/mypy at baseline. Pushed `19fc4ce`.
- ⚠ **Render autoDeploy is OFF** for this service — every push still needs the
  owner to click **Deploy**. The chart is on `main`, not yet live.

## MarketDesk — تسجيل صفقة من اللوحة ومتابعتها (2026-11-17)

- ⭐ **المتابعة ما كانت ناقصة — كانت غير مرئية.** `grade()` بتحسم كل صفقة مفتوحة
  على 5m (أول لمسة؛ شمعة بلمس الوقف والهدف = الوقف)، `_close_card` بتبعت النتيجة،
  `trade_watch` بتنذر قبل الوقف/الهدف. أي صفقة مسجّلة من اللوحة بتمرق بنفس الحلقة.
- ⭐ **باب كتابة وحدة `open_trade()`** — نفس رفض الشات: بلا وقف ما في R، ووقف/هدف
  عالجهة الغلط مرفوض. **وحماية انزلاق 3%** (`MAX_ENTRY_DRIFT`): غلطة رقم بتنحفظ
  عادي وبتتقيّم لـ R عبثي المالك بيقرأه كنتيجة. ⚠️ فيد السعر لو وقع ما بيمنع الكتابة.
- ⭐ **`/app` خلف البوابة المشتركة** → تبويب «صفقاتي» مخفي لحد ما `/panel/trades`
  يرجّع 200 (كوكي المالك بس). الصديق بيشوف صفر تبويب وصفر أرقام بالـHTML.
- `trade_log()` مصدر البيانات الوحيد (نفس `_planned_r`/`_money`/`_line` تبع الكروت)،
  و`progress` = `None` بلا هدف — شريط مخمّن كذبة. الاختبارات 761 (+16)، منشور `52428a5`.

## MarketDesk — the map link the owner asked for (2026-11-12)
- ⭐ **The live bot on Render is BEHIND `main`.** `/health` reads
  `commit: 5b3d570` while `origin/main` is `9b09b57` — and `5b3d570` is an
  ANCESTOR of main, so the live page is an OLDER map (12 sections, **no chart**).
  My local `map.html` already has those 12 + the candle chart + fibo + divergence.
  So "make it like the bot" was already exceeded locally; the gap is a DEPLOY, not
  code. `/health` `commit` is the only oracle — 200 alone proves nothing.
- ⭐ **The read differs for a real reason, and it is my copy that is right.** Live
  `plan: short` (entry 3875.8) because `5b3d570` has **no no-chase gate**; my
  newer `bot.py` refuses (`1h RSI 27.7 < NOCHASE_RSI 38` = selling into the
  bottom) → `plan: None`. Same engine, one deliberate improvement. Say this out
  loud when showing both — it is not a bug.
- **`map_server.py`** (new, untracked): serves ONLY the map page — reuses
  `app.Health` so `/map`, `/map.json`, `/chart.json`, `/price`, `/health` are
  byte-identical to the bot's — but starts **no poller and no desk**. Running
  `app.py` here would open a second Telegram long-poll and 409 the live bot.
  Verified: log has 0 Telegram mentions, `/map` 200 (22 436 b), chart colors
  present. Port 12000 → `work-1-vdueockkqyznsbyj…/map`.
- Owner condition restated: **only the owner gets messages; no test notifications
  to anyone else.** The map server sends nothing at all.

## Map page: hourly analysis + sticky levels (2026-11-07, late)

- ⭐ **A named level is never taken down — a UNION re-split by price.** The live
  map recomputed `_levels`/`_zones`/`_liquidity` each read, so a sharp move
  dropped the level the owner was watching. `_sticky_map()` (bot.py) unions the
  fresh levels with a pool in `data/levels_seen.json` (three SEPARATE families:
  pivot levels, multi-touch zones, liquidity) and re-splits the whole pool by the
  live price: a level crosses resistance↔support, but is never removed, only
  re-labelled. Display shows the nearest `STICKY_MAX`; store keeps the nearest
  `STICKY_STORE_MAX` so the file stays bounded.
- ⭐ **Sticky = DISPLAY only; the trade reads the FRESH level.** `plan()` and
  `map_analysis()` keep the fresh levels. A trade must never fire off a stale
  level the market has already left.
- ⭐ **Render has no disk → the sticky pool rides in the pinned backup.**
  `_dump_journal()` carries `sticky`; `restore_journal()` writes it back when the
  file is absent. Do NOT add the sticky mtime to `backup_loop`'s change-stamp:
  it changes hourly, so the bot would send a Telegram document every hour —
  the owner said speak only on change.
- The analysis now refreshes **hourly** (`setInterval(tick, 3600000)` in
  map.html); the price keeps ticking every 5s. The header says so.
- ⭐ **A feature that WRITES a file needs test isolation.** `setUpModule()` in
  tests/test_engine.py points `bot.STICKY_PATH` at a temp dir, or a test run
  pollutes the real `data/levels_seen.json` with fake levels.
- Ruff here has **no config file**, so N802/E402 are OFF and `# noqa: N802`
  itself errors (RUF100). Baseline for tests/test_engine.py is 4 errors.
- Suite now **189 tests, 1 pre-existing failure** (`test_the_win_rate_line_names_
  its_source`). Commits `915605a`, `1195f77`. Render autoDeploy OFF.

## 2026-11-07 (later still) — the comparison page is LIVE, not hand-written

- ⭐ **A hand-written "presentation" page is the same sin as a hardcoded metric.**
  `comparison.html` was a static artifact: prices from one moment, stale the
  next, and it silently disagreed with the live map. Rebuilt as `/compare`
  (alias `/comparison`) in `app.py`, reading the SAME `/map.json` every 5s — so
  it can never go stale or contradict. `/map` ⇄ `/compare` cross-link.
- ⭐ **The one honest exception: a snapshot must be LABELLED as one.** The
  analyst's own read is hand-written, so it is date-stamped and marked "ثابت
  بتاريخ …" while everything else is live. That is how a static block coexists
  with a live page without lying.
- `map_payload` now carries `dayHigh`/`dayLow` (from the quote) and `commit`
  (`RENDER_GIT_COMMIT`[:7]) so a page can show the day range and name the
  engine that built every number. New fields are additive — the map ignores
  them.
- Suite still **219**; mypy 3 (pre-existing); ruff 46 (baseline, app.py's 3 are
  old). Commit `4dbf6a5`, pushed `a67ed42..4dbf6a5`.

## Map: the trade argument on every setup (2026-11-17)

- ⭐ **A price with no reason is a tip.** `_trade_brief()` emits
  `why/conditions/invalidates/grade/grade_why/gates/dist_pts/dist_atr/waiting`,
  and it rides on BOTH priced paths — `map_payload()["scenarios"]` AND
  `map_analysis()["scenarios"|"sell"|"buy"]`. Brief on one = half the page
  explains itself. An unreachable trigger stays unpriced and gets NO brief
  (guard `"direction" not in s`, not `not s`).
- ⭐ **Three ways a grade can lie, all closed:** frames speak first (0/6 ⇒ C
  however proven the level) · 1 touch is "جديد، مو مُثبت" (proven needs ≥10) ·
  an entry further than 0.25×ATR(1h) cannot wear an A → B, "طلب معلّق".
- ⭐ **`daily_analysis(now, m=None)` accepts the tape** `map_payload` already
  read, so `map_payload()["daily"]["lines"]` is byte-identical to the card.
- ⚠ **`targets` = the next levels on the path, not a take-profit.** Printing
  one 148 points away beside a 17-point TP read as the target; the page now
  filters to levels beyond the TP and labels them "بعد الهدف — لو كمّل".
- Page order: trades → scenarios → levels → eye → daily → read, with a `.jump`
  nav. One `tradeCard()` renderer for scenarios + playbook; `paintCard()` for
  daily/report/read.

## App page: truth in labels (2026-11-17)

- ⭐ **"Absent" is not "true".** `not s.get("waiting", False)` treated a MISSING
  key as takeable, so a distant resting order could outrank a real entry. The
  best-trade sort now requires `s.get("waiting") is False`.
- ⭐ **A "best trade NOW" card must carry its own justification.** `picked_why`
  names the stronger-but-waiting setup (score + points away) AND the closed
  market, joined — both facts, neither one excusing the other.
- ⭐ **A check row is named for what it FOUND, not what it hoped.** The closed
  path says "السوق مسكّر", not "السوق مفتوح" with a red cross.
- ⭐ **An advisor with no stated reason INVENTS one** — it blamed "liquidity",
  which this desk never measures. Ship `no_trade_why` from `plan_check`'s
  `detail` (so `map_payload` must call `plan_check`, not `plan`) and ban
  invented causes in the prompt. ADX = trend strength; ATR = volatility.
- ⚠ `/verify` is **GET `?side=`**; `/reserve` takes **`kind`** (smart|copy).
  Browser smoke tests write REAL rows into `data/seats.json` — clean up after.
- Baseline: 576 tests, ruff 48, mypy 3.

## Ads: one written page, one read page (2026-11-17)

- ⭐ **A route that exists is not a route that answers.** `/panel/ads` was
  handled in `_panel_route` but missing from the `if path in (...)` dispatch
  tuple in `do_GET` -- so the owner got 401 from his own panel. A new panel
  route needs BOTH places.
- ⭐ **`/ad-image/<id>` accepts the gate cookie OR the owner cookie.** Readers
  hold the gate; the owner writing ads holds the owner cookie and must see his
  own photo. It also had to sit ABOVE the gate check, or the gate refused the
  request before the route ran. A test found this; reading did not.
- **Sniff bytes, not the declared type.** A photo goes up as a data URL so the
  write stays `application/json` (the CSRF rule); `add_ad` then checks magic
  bytes and the route serves with `nosniff`.
- **`file_id` never leaves the server** -- it is a handle into Telegram storage,
  so publishing it would bypass the gate. `ads_public()` rebuilds each dict.
- Ads ride the pinned backup, restore only when the file is ABSENT, and
  `ADS_PATH` is in `backup_loop`'s stamp.
- ⚠ **A test leaked `bot._DESK_TG` as the string "FAKE"** and my best-effort
  photo mirror swallowed the AttributeError. Fixed both: the test restores the
  global, and the mirror checks `hasattr`. Swallowed exceptions hide this class
  of bug -- print the type at minimum.

## MarketDesk — the three charts, drawn without a library (2026-11-17)

- ⭐ **The bot can now DRAW, and it cost no dependency.** No `requirements.txt`
  on purpose (Render installs nothing), so matplotlib/PIL can never ship.
  `chart_img.py` writes PNG by hand — `zlib` pixels, `struct` chunks — and
  `gather()` reads every number from `bot`'s own functions, so a picture can
  never disagree with a card. No plan → no third picture: never draw a trade
  the desk would refuse.
- ⭐ **`/health` reports `charts: {ok, images, kb}`**, drawn once per process.
  The only outside proof the renderer runs where the bot runs — a 200 on
  `/health` says nothing about an on-demand photo. Live `{ok: True, 2, 42}`.
- ⚠️ **`render.yaml`'s buildCommand names each file.** A new module absent
  from it is never compiled, so its syntax error passes the build and surfaces
  the first time the feature runs. Add every new top-level module there.
- ⚠️ **`SUBMENUS` were handed out UNFILTERED** — `_menu_rows` hid owner-only
  buttons from the TOP grid only, so an owner-only button in a dropdown was
  SHOWN to every guest (tap still refused). `_filtered_rows` now filters every
  dropdown. Also fixed: the open bell counted `ok = True` without reading
  `tg.send()`'s return, and `open_bell_text` printed "السوق فتح" above
  "مسكّر ⛔" — `--selftest` caught the last one.
- Charts go out on the open bell (owner alone, after the text lands) and on the
  leaf "📊 شارتات السوق". Labels scale 2 + `_stack_labels` de-collision; bands
  draw BEFORE candles or they hide the tape. 859 tests, baselines kept.


