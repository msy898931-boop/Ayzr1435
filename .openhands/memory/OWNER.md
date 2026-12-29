# المالك — تفضيلاته وطريقة التحليل اللي وافق عليها وحالة السوق

> اقرأ هالملف أول شي بأي جلسة فيها سؤال عن السوق أو طلب تحليل.

---

## MarketDesk — البوت المطوّر + نوافذ المالك (2026-11-07)

- ⭐ **"خلي البوت يحكي كلشي قلتو" = طبقة عرض، مو محرّك جديد.** طلب المالك =
  البوت يعطي نفس التحليل (مستويات/سيناريوهات/إيمت ولماذا). الحل: `card_map`
  (مناطق بيع/شراء + سيولة) + `card_news` (معلومة فقط) + سيناريو عرضي بـ
  `card_scenarios` (ADX<20)، مربوطين بالـMENU/dispatch. **الأخبار ما تدخل الصفقة
  أبداً** — `NewsTest` يثبت `plan()` نفس الشي قبل/بعد الأخبار؛ ما في داتا أخبار
  تاريخية، فقاعدة خبريّة ما بتنختبر → معلومة، مو إشارة.
- ⭐ **نافذة المالك ($8-12 وقف / $15-20 هدف) بتحتاج حصر الطرفين.** `_sized`: احصر
  الهدف بين TARGET_MIN/MAX، بعدين أرضِه على `risk × MIN_RR`. TARGET_RR=2.2.
  ⚠️ خطر $12×1.5=$18 ≤ $20، فالترتيب يضمن R:R≥1.5 دايماً. ($12 وقف لوحده كان
  بيطلع هدف $26.4 — خارج النافذة.)
- ⭐ **داتا السنة: `backtest/duka_2026.json`** (251 يوم، 6 فريمات، 56841 شمعة 5د،
  2026-01-01..11-08). `bot2026.load()` → series جاهزة؛ `fullgrid.build_signals()`
  مرة وحدة ثم `simulate(b5,sig,stop,tgt)` لأي إعداد (apple-to-apple).
  `duka_2026_min.json` شكله `[epoch,o,h,l,c]` — ما ينفع مع الloader.
- ⭐ **النتيجة السنوية (تكلفة $0.5/صفقة):** $9/$18 → +26.9R · **$9/$20 → +50.3R،
  تراجع −17.1R، صفر أرباع سالبة** · $10/$20 → +43.8R · $12/$20 → +28.5R ·
  $8/$16 → +6.4R · $9/$15 → +12.3R. → **$9/$20 هو الأفضل** (هدف $20 يتفوّق على
  $18 رغم صفقات أقل 743 مقابل 793 — الجودة بتغلب الكمية).
- **تجربة أسبوع (2026-11-01..11-08، شمعة بشمعة، صفقة وحدة):** $9/$20 = 10 صفقات
  4ر/6خ = **+$26** · $9/$18 = نفس الإشارات = **+$18**. التقارير:
  `week-trial.html`, `bot-upgraded.html`, `market-analysis.html` بـ`/workspace/project`.
- Baselines: **51 tests** (كانوا 44)، ruff 16، mypy 3 — **صفر خطأ جديد مني**.

## MarketDesk — how the owner wants MARKET ANALYSIS (2026-11-24) ⭐⭐⭐

- ⭐ **THE APPROVED FORMAT. He said it explicitly: "كل ما بقلك حللي هيك
  بتحللي عجبني شغلك لاتنسى".** When he asks for a market analysis, deliver
  THIS, unprompted, every time:
  1. **Same feed as the bot — `biquote.io` / MetaTrader 5 (`/api/XAUUSD`,
     `/api/XAUUSD/ohlc?interval=&limit=`).** NEVER swap the source. I once
     switched to Yahoo `GC=F` to be "independent"; that is the wrong reading of
     "independent". It is off by **~7 points** (a whole stop) and its weekly
     gap differs (55.10 vs 30.66) because COMEX futures open/close on a
     different clock than spot FX. He caught it and asked "ليش غيرت مصدر
     البيانات ليييش".
  2. **Independence = I compute every indicator MYSELF from the raw bars**
     (EMA20/50/200, RSI14, ATR14, ADX/+DI/−DI, MACD, Bollinger %B, Stochastic)
     — not that I fetch a different provider. Scripts live in `/tmp/bq/`
     (`ind.py`, `struct.py`, `last.py`).
  3. **Structure + gaps, always:** swing highs/lows per frame, unfilled daily
     gaps AND fair-value gaps on 5 frames (15m/30m/1h/4h/1d), each marked
     OPEN/FILLED and ABOVE/BELOW/INSIDE the price.
  4. **Confluence buckets** — group every level into 10-point bins with a
     weight, so the report names the strongest wall and the strongest floor
     instead of listing levels.
  5. **ATR-normalised distances** (`pts / 15m ATR`) — never raw points alone.
  6. **Strict divergence test**: require RSI delta ≥ 2.5 AND ≥ 3 bars apart,
     else say "no divergence". Weak 1.0-point deltas are noise; I once called
     one a bullish divergence and had to retract it 15 minutes later.
  7. Scenarios with entry/stop/targets/R:R, ranked, plus an explicit
     "what I would NOT take and why", the invalidation levels, and a
     "where I could be wrong" section. Say plainly where I disagree with
     the engine and why.
- ⚠ **The engine does NOT compute price gaps or FVGs** (`grep gap bot.py` =
  only "rest gap" and distance-from-EMA). So the gap work is my own value-add —
  it is not a second copy of the engine, and it must not be presented as if
  the bot agrees.

## ⭐ READ FIRST: handoff for the gold analysis session (2026-12-19)

- **`HANDOFF-2026-12-19.md` in this directory is the resume point.** It carries
  the full gold/dollar analysis handed to the owner on 2026-12-18: every level,
  every cross-asset number, the three scenarios with probabilities, the trade
  plan day by day, and the verdict on tickVolume/order flow.
- The owner asked explicitly for a backup that survives the conversation being
  closed and reopened. When he says «كمّل من محل ما وقفنا», read that file,
  re-check the live price, and compare the market to the plan — do NOT rebuild
  the report from scratch.
- ⚠ **The next-week economic calendar was never obtained** (three sources
  refused). Do not invent dates. It is the biggest hole in that report.
- ⚠ **The owner's rule stands: never name files, functions, env vars, URLs or
  hashes in chat.** This handoff is for the agent, not for him.

## MarketDesk — مكتب التداول: تفضيلات المالك وحالة السوق (2026-12-28)

- ⭐ **المالك يريد الردود بالعربية السورية فقط، بلا ذكر أي تفاصيل داخلية**
  (أسماء ملفات، دوال، متغيرات، روابط، معرّفات خدمات) في الردود الموجهة له.
  التحليل نفسه من السوق مباشرة: `bot.quote()` و`bot.bars(tf,n)` من وحدة
  `bot`، والفريمات المدعومة 5m/15m/30m/1h/4h/1d (لا يوجد 1w).
- ⭐ **"بطاقة" تعني ٦ أرقام فقط** (سعر، دخول، وقف، هدف، شرط، مشغّل) —
  المالك طلبها صراحةً بعد أن استهلكت الردود الطويلة رصيده (كان يصل $5).
  ⚠️ الردود الطويلة + سحب البيانات المتكرر لكل رسالة هي أكبر بند استهلاك.
  القاعدة: بطاقة افتراضياً، والتفصيل فقط عند الطلب الصريح.
- **حالة السوق 2026-12-28 (١١ ساعة من المراقبة):**
  المدى اليومي ٦١.٩ من متوسط ٦٢.٥ = ٩٩٪ مستهلك (السوق مات مساءً).
  منطقة القيمة (٧٠٪ من حجم كانون الأول) كانت ٣٥٩٠–٣٦٨٠ و**انكسرت من تحت**.
  القيعان: ٣٦٠٦.٧٠ ← ٣٦٢٢.٣٢ ← ٣٥٨٥.١٦ ← ٣٥٨١.٥٨. القمم نازلة ٩ مرات.
  **أرضية مزدوجة ٣٥٦٧.٨٨/٣٥٦٨.٠١ عمرها ٦ أيام = كل قرار الأسبوع يدور حولها.**
  مثلث هابط ارتفاعه ٩٥ نقطة بينحلّ ~٣٠/١٢–١/١ (هدف ٣٤٧٣ تحت / ٣٧٥٧ فوق).
  المدى الأسبوعي ٣٠٪ فقط مستهلك — إذاً في ~١٤٠ نقطة حركة قادمة هالأسبوع.
- ⚠️ **درس دفع ثمنه:** البيع عند كسر ٣٥٨٥.١٦ (١٣ نقطة فوق أرضية مزدوجة)
  انضرب وقفه (‎−١٠$). القاعدة: لا تبيع كسراً قريباً من قاع مزدوج قوي.
- **الصفقة القائمة:** شراء ٣٥٦٨–٣٥٧٤ · وقف ٣٥٦١.٥ · أهداف ٣٥٨١.٥٨ /
  ٣٥٩٠.٠٩ / ٣٦٠٥.٢٣ · بشرط شمعة صاعدة بعد لمس الأرضية.
  بديل: بيع ٣٦٠٥.٢٣ · وقف ٣٦١٢.٦ · هدف ٣٥٧٠.٧٣.

## MarketDesk — 2026-12-29: the floor broke, and what it taught

- ⭐⭐ **The 6-day double bottom 3567.88/3568.01 BROKE.** Day 3624.07→3537.46 =
  **86.61 pts (1.41x ADR)**. The 6-week range compression released in ONE day
  (weekly 61.9 → 106). Value-area floor 3590.09, cluster 3570.73 also gone.
- ⭐ **Compression predicts MAGNITUDE, never DIRECTION.** I said "150 points
  owed" for two days — right on size, wrong on side. Never attach a bias to it.
- ⭐ **An old floor ages into resistance, not into strength.** "It held 6 days
  so it is hard to break" is backwards: every buyer there is underwater, so the
  level is a stack of stops. A broken 6-day floor is the BEST sell zone after.
- **Template that made 4.22R** (the only big win of the week): sell ON a level
  that rejected repeatedly (3618.50 = 61.8% refused 4x, wicks growing
  2.37→4.17→5.76→6.15, 3-peak RSI divergence 65.2→63.3→60.9), take 60% at
  1.5-2R, stop to entry, let 40% run. Owner banked +14.44 then +13.00.
- **Scoreboard (honest):** −7.37 (sell 3605.23, stopped) · **+27.44** (sell
  3618.50) · −5.00 (owner's own buy 3585, stop 3580 — small stop, clean loss).
  Net **+15.07**. One 4.22R winner paid for both losers.
- ⚠️ **Saying "not from here" is a position.** Owner asked to buy the 13:38
  free-fall; I refused (zero bullish 1m closes, 10 red in a row). It fell
  another 48 pts. Refusals earned more than any entry that day.
- **Wednesday setup (carry forward):** SELL 3568 (broken floor) SL 3577.50 →
  3552.88 R1.56 · 3541 R2.81 · 3525 R4.50 · 3518.24 R5.21 · 3502.78 (Nov 20
  low) R6.84. Invalidation: 15m close >3570.73, 1h close >3577.50.
- **Oversold at the close:** 30m RSI 19.8 · 1h 20.7 · 15m 20.7. Volume vacuum
  3530-3540 holds 1.2% of the day → a break of 3537.46 travels fast to ~3525.
