# SRIKAR — NIFTY option-buying bot (paper-first)

Buys NIFTY **CE/PE only** when a closed 5-minute index candle reacts to a strong **support/resistance confluence zone**
and independent evidence agrees (NIFTY **futures** volume, option-OI shift, candle shape). Telegram alerts for: bot start,
trade taken, breakeven/trailing SL moves, SL hit, target hit, end-of-day summary, bot exit.

> **Read this first.** No part of this strategy has been backtested or forward-tested. Every threshold is an untuned
> placeholder. The offline simulator uses *synthetic* prices and only proves the plumbing, not profitability.
> SEBI's FY26 study found 87.7% of individual F&O traders lost money. Run **paper for weeks** and judge `trades.csv`
> before even thinking about live. This is not financial advice.

## Status

| Part | State |
|---|---|
| Paper trading on GitHub Actions | Built; 57 automated tests pass (logic, orders with a fake broker, alerts, full simulated days) |
| Upstox data calls | Written from Upstox docs, **not run against your account by me** → run the smoke test first |
| Telegram alerts | Built; Telegram API itself **not reachable from my build sandbox** → smoke test sends a real test message |
| Live orders | Coded and guarded, **never exercised against Upstox**. Cannot run on GitHub-hosted runners (see *Going live*) |

## 10-minute setup (paper)

1. Create a GitHub repo, upload these files (keep the folder layout). **Public repo:** GitHub-hosted runners are free
   and unlimited, but your `trades.csv` artifacts are visible to others. **Private repo:** the Free plan has 2,000
   Actions minutes/month, and one SRIKAR day uses ~350 minutes, so roughly 5–6 sessions a month.
2. *Settings → Secrets and variables → Actions → Secrets*: add `UPSTOX_ACCESS_TOKEN`, `TELEGRAM_BOT_TOKEN`,
   `TELEGRAM_CHAT_ID`. Optional: `UPSTOX_ANALYTICS_TOKEN` (see below).
3. *Actions → SRIKAR smoke test → Run workflow.* Every line should say `PASS` and you should get a Telegram message.
   Anything `FAIL` = a data-layer assumption that needs fixing before you trust paper results.
4. The `SRIKAR paper trading` workflow then starts itself at **09:20 IST, Mon–Fri** (cron `50 3 * * 1-5`, UTC).
   Exchange holidays: it sees no candles by 09:30 and exits.
5. After each day download the `srikar-journal-…` artifact: `trades.csv` and `events.log` (every signal *and* every
   reason a signal was skipped).

Local demo with no network or credentials: `python main.py --simulate` (also `--scenario fail|quiet`).
Tests: `python -m unittest discover -s tests`.

## Daily token

Upstox access tokens expire at about **03:30 IST the next day** (Upstox docs). The bot uses only the token; your API
key/secret are *not* needed by SRIKAR (they are only for generating the token) — keep them out of GitHub.
Update `UPSTOX_ACCESS_TOKEN` each morning before 09:20 IST. If it is stale the bot sends a Telegram alert and exits
with code 2. For **paper** you can instead set `UPSTOX_ANALYTICS_TOKEN`: Upstox describes it as a 1-year, read-only
token. I could not confirm from Upstox's pages which endpoints it covers; the open-source repo *chaindeck* relies on it
for the same option-chain/quote/candle calls, and the smoke test will tell you for your account.

## How SRIKAR decides (all numbers editable, none validated)

**1. Price vs volume.** Price levels come from the NIFTY *index*; volume comes from **NIFTY futures only** (NIFTYBEES is
not used). Each morning it picks between the current-month and next-month contract by the previous session's volume
(skipping a contract expiring today), so no roll rule is hard-coded.

**2. S/R ladder.** Independent kinds of evidence are merged into zones when they land at the same price (tolerance
= max(0.25×ATR, 6 pts)). Per family the strongest member counts fully and the rest 25%, so five lines of one kind
cannot fake confluence. Strength = score/12, capped at 100 (a score, **not a probability**). Tradable at ≥ 40.

| Family | Members (weight) |
|---|---|
| options | top-3 call/put OI walls (3, 2, 1.5), max pain (2), zero-gamma (1) |
| prior | prev-day H/L (2.5), prev close (1.5), CPR (1–1.5), prev-week H/L (2) |
| structure | day high/low (2), confirmed swing highs/lows (1.5) |
| volume | session VWAP (2), prior-day and today POC (2) / value-area edges (1.5) — from futures volume |
| round | multiples of 100 (1) and 500 (1.5) |

Zero-gamma gets a low weight on purpose: *GammaPin* (an open-source pre-registered test on 94 Nifty weekly expiries)
found the largest-positive-GEX strike did not beat simple baselines at predicting expiry settlement. That test covers
expiry pinning only, and I did not re-run it.

**3. Setups** (on a *closed* candle, ≥ 09:30 and ≤ 14:15 IST): support bounce → CE, resistance rejection → PE,
breakout → CE, breakdown → PE.

**4. Confirmation** — needs ≥ 2 of: futures volume ≥ 1.3× the median of the previous 20 candles; option-OI shift over 15
minutes (put-heavy near ATM = bullish; a heuristic — OI alone cannot separate writers from buyers); candle shape.
Breakouts/breakdowns *must* have the volume evidence.

**5. Vetoes:** ATM IV down ≥ 5% over 15 min; extended candle (body for bounces, range for breakouts > 2.5×ATR); another
strong zone closer than 1×ATR in the trade direction. Straddle, 25Δ skew, PCR are shown in the trade alert but do not gate.

**6. Contract:** nearest expiry ≥ 1 day away (never the expiry day), strike within ATM±3 whose |delta| is closest to
0.55 (band 0.40–0.70), two-sided quote, spread ≤ 3%, premium ≥ ₹20. Lot size is read from Upstox, never hard-coded.

**7. Exits (on option premium):** SL −20%; breakeven at +15%; trailing from +25% (gives back 35% of peak profit);
target +40%; also exits if the index closes beyond the zone (setup failed); force square-off 15:10. Stops are tested
against the **bid**.

**8. Risk:** one position at a time; ≤ 3 trades/day; daily loss cap ₹5,000; 15-min cooldown after a loss; lots limited by
max capital and max loss per trade (defaults 1 lot, ₹30,000, ₹3,000 — **change these**).

**Paper realism:** buys fill at ask + ₹0.10, sells at bid − ₹0.10. Charges: STT 0.15% on option sells is verified
(rate from 1 Apr 2026); brokerage/exchange/SEBI/stamp/GST are approximations — set `SRIKAR_BROKERAGE_PER_ORDER` etc. to
your plan.

## Going live — what the documentation says

* Upstox requires a **registered static IP** for place/modify/cancel order calls (data/portfolio calls are not
  restricted, so paper works from anywhere). You can register a primary and a secondary IP; an IP can belong to only
  one customer; changes are limited to once per calendar week and invalidate existing tokens.
* Standard **GitHub-hosted runners use dynamically assigned IPs** (GitHub docs). Static IPs exist only for *larger
  runners*, which need GitHub Enterprise Cloud, are paid, and are described as IP **ranges** — likely incompatible with
  Upstox's single-IP registration (my inference, not a documented statement).
* So live mode ships as a separate, **manual-only** workflow for a **self-hosted runner** on a machine/VPS whose IP is
  registered with Upstox. It will not start unless `SRIKAR_MODE=live`, `SRIKAR_LIVE_CONFIRM=I_ACCEPT_REAL_MONEY_RISK`
  and the daily token are present; pre-flight then refuses to trade if your IP isn't registered or an open NIFTY position exists.
* One more reported constraint: a broker summary of an NSE circular dated 20 Nov 2026 says static-IP access is limited to
  eligible retail clients. I haven't checked how Upstox applies it to you.
* Live stops are **software stops** (polled every 5 s). If the machine or network dies there is no resting stop at the
  broker. Add a broker-side SL before risking real money.

## API facts: verified vs assumed

Verified in Upstox docs/SDK listings: option chain (`/v2/option/chain`: strike rows with call/put `market_data` —
ltp/volume/oi/prev_oi/bid/ask — and `option_greeks`); intraday & historical candles V3 (rows
`[time, o, h, l, c, volume, oi]`); instrument search with `segments=FUT` + expiry keywords; full market quotes (rate
limits 50/s, 500/min, 2,000 per 30 min); order place (V2 and V3), order details, cancel; positions; token expiry.
**Assumed (smoke test / live pre-flight will show):** the `GET /v2/user/ip` path and field names, V3 response shape,
cancel parameter name, `product="D"` for NIFTY options, the `X-Algo-Name` header behaviour, and exact field names in
futures search rows (`underlying_symbol`, `instrument_type`, `expiry`).

## Known limitations

* Scheduled GitHub jobs are not guaranteed to start on the second and public-repo schedules are auto-disabled after
  60 days without repo activity — watch for the 09:20 "Bot started" alert; no alert = it didn't run.
* OI history starts at bot start, so the OI evidence is unavailable for the first ~15 minutes.
* A runner killed outright (SIGKILL/outage) can't flatten a *live* position; paper is unaffected.
* Futures volume is merged with index prices (index and futures differ by the basis) — fine for confirmation, not exact.
* Backtests are impossible for option-OI/GEX levels (no historical option chains), so forward paper results are the only test.

## Files

`main.py` entry · `srikar/bot.py` loop · `levels.py` ladder · `strategy.py` signals · `selector.py` strike pick ·
`stops.py` SL/trail/target · `risk.py` · `broker.py` paper + live · `notifier.py` Telegram · `chain.py` OI/IV/GEX math ·
`futures.py` contract pick · `marketdata.py`/`upstox.py` API · `simulate.py` offline day · `smoke.py` · `tests/` ·
`.github/workflows/` (paper, live, smoke).

Key env vars (defaults in `srikar/config.py`): `SRIKAR_MAX_LOTS`, `SRIKAR_MAX_DAILY_LOSS`, `SRIKAR_SL_PCT`,
`SRIKAR_TARGET_PCT`, `SRIKAR_MIN_ZONE_STRENGTH`, `SRIKAR_VOL_RATIO_MIN`, `SRIKAR_MIN_EVIDENCE`, `SRIKAR_MIN_DTE`,
`SRIKAR_ENTRY_START/END`, `SRIKAR_FORCE_EXIT`.
