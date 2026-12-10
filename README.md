# God_Help_TradeBot

Private workspace for a Webull trading bot; test and validate before live trading.

## Current status

The installed sandbox strategy trades one ticker per day in the **regular session**
(09:30 to the closing minute; holidays and early closes come from the exchange
calendar, so 15:59 on a normal day).

- **09:00 ET pre-open scan, main tier.** The strongest confirmed read (news, patterns,
  analytics, order flow and more) is bought if bullish and shorted if bearish, using
  the account's available buying power in whole shares (never a ticker it cannot
  afford). No order is sent premarket. From the 09:30 open both tiers use CORE/DAY
  limits priced from the executable book, including chunks and replacements. A
  working limit keeps its queue position while it still crosses the book. When the book
  moves beyond it, the bot can reprice the unfilled shares after confirmed cancellation.
  A limit may fill partially or not at all. After fills the bot places a broker-held 10% CORE/GTC stop.
  Positions above 199,999 shares get several stops, each with a distinct share count,
  because Webull rejects a second working order with identical details. A duplicate
  rejection is retried with a new count (up to three times) before any emergency exit.
  There is no profit target: the position leaves into a detected peak or in the closing
  minute, always with a LIMIT order (below).
- **Fallback tier.** At the open the bot refreshes discovery instead of recycling the
  premarket list. Once the opening main review finishes without a pick, fallback keeps
  scanning until an eligible candidate appears or entries close. This handoff survives
  a same-day restart; main gets first look again next trading day. Fallback takes
  the weakest eligible read on its current scan and trades it the other way
  (weak bullish: short; weak bearish: buy). To enter as early after the open as
  possible it checks up to three pages of 12 live quotes per poll. Learned
  tightening only ranks fallback picks (higher quality first); it never vetoes a
  pick that clears the base floors, so a missed review cannot cost the day's trade.
  It has the same broker-held 10% stop, no take-profit, and the same peak and
  closing-minute LIMIT exits. Fallback maximizes the chance of a daily trade but cannot guarantee one: on a
  day with no affordable, liquid, two-sided quote it stands down.
- **Peak exit (main and fallback).** While a position is held the bot reads price, volume and
  relative volume, RSI, candle patterns, trend, order flow (the book), momentum
  deceleration, the retracement from the extreme and news together. After a run of at least
  3% (and 1.5x the recent range) it exits into a peak only when at least three independent
  signals agree on two consecutive polls (or at once when the reading is 15 points over the
  bar); volume fading while price still climbs is one
  of them. News (Yahoo Finance headlines for the stock plus Google News on the Fed and
  rates, inflation and jobs, world events, market movers and the sector) adds up to 12
  points toward an exit when it threatens the position and takes up to 6 off when it
  supports the run. It never exits alone, is cached in the background and never delays an
  order. The closing minute and the 10% stop remain the backstops. The detector is
  calibrated by the peak logger below; no causal detector finds the day's high every time.
- **Every exit is a LIMIT order priced to fill.** A sell is placed 1% below the bid, a
  cover 1% above the ask (2% for forced exits: stop-loss, failed protection, the closing
  minute, an overdue position), and the price widens each time an unfilled exit is
  re-priced (about every ten seconds), capped at 8%. Without a current quote no order is
  sent, the stop stays in place and a working exit is never cancelled without a price for
  its replacement. This almost always fills but is not a guarantee. When
  the broker rejects an exit limit, the 10% stop is re-placed on the next poll (on whatever
  part of the position is still unsold) and the exit
  is retried after 120 seconds, so a rejection can neither leave the position bare nor block
  the closing-minute exit. The broker-held stop itself is a stop-market order.
- **No fixed share-price band on either tier.** The bot skips unaffordable picks for
  the next eligible candidate, refreshing buying power before scans, selection and
  submission. Sub-dollar and expensive stocks are eligible; valid quotes, whole-share
  affordability, liquidity and broker restrictions still apply. A screener price
  can nominate a candidate but cannot price an order. Before entry or
  adding a chunk, the bot checks the current two-sided book and the tier's spread
  limit. Once invested, it waits rather than switching tickers.
- **Two additional selection inputs.** Completed five-minute bars provide
  same-time-of-day relative volume and price strength relative to the mean SPY/QQQ
  return over the same window. Each contributes at most +/-0.05 to ranking;
  eligibility, confirmation, affordability, stops and exit time are unchanged.
  Both main and inverse fallback use them. Missing, incomplete or stale data is
  reported rather than invented; collection is bounded, so not every candidate
  necessarily has both inputs on every scan. These are hypotheses to evaluate,
  not proven improvements in returns.
- **Exit reconciliation.** The clock or a protective failure requests an exit; it does not mean a fill.
  If a stop cancellation is in progress, the bot polls it, accounts for racing
  fills and retries the remaining position in the same session. `exit_delayed`
  is a journal warning after 30 seconds, not a guarantee of execution.
- **Peak studies (main and fallback).** Eight families cover price structure, momentum
  (including EMA 9/21, EMA50 and MACD), participation, price levels, liquidity/order flow,
  volatility/regime, market/sector comparisons, and options/events. A missing feed is not
  a vote. For example, an M5-only archive cannot supply a one-minute trend, a displayed
  refill is not evidence of hidden inventory, and a scheduled BLS release predicts no direction.
  [The study guide](./DEPLOY.md#peak-evidence-families) lists what each family actually measures.
  Correlated studies share budgets (at most +8/-4 supplementary score points altogether); they cannot arm
  the detector, add independent votes or bypass confirmation. The default 3% arming setting
  and the existing persistent sensitivity adjustments are unchanged.
  `peak_watch` reports the readings even when unarmed, including unavailable sources.
  Unknown sectors, delayed tape, absent options permissions and thin history stay unavailable,
  not invented. Options concentration is not known dealer inventory; ETF breadth is a proxy.
- **Four loggers, 4 of 5 each:** win rate, Top Gainer/Loser list, Top 3 list and the
  **peak logger**. A miss makes persistent adjustments and logs why. Each writes its own
  file beside `bot.log` (`win_rate.log`, `top_mover.log`, `top3_mover.log`,
  `peak_study.log`). After the close the peak logger grades every completed trade against
  the day's best price after entry (the high for a long, the low for a short, from M1
  bars): the exit passes when it was within the larger of 1% and 20% of that post-entry
  range of the extreme. For each tier a batch of five needs four passes; fewer moves the
  exit sensitivity (later exits when they were early, earlier when late), persistently
  across restarts, and every miss is investigated in the log. Main picks remain eligible
  for both list reviews; placement is a goal, not a guarantee.
  The hit band and all four targets stay unchanged across this release. A hit with a
  closing-minute trigger is a good fill by this metric, **not** a successful detector call.
  Batch summaries report `detector_triggers` and `hits_on_detector_trigger` separately.
- **Review epoch (`regular-peak-v3`).** The older win-rate grades, the gates they
  tightened and the execution refinement are archived, not deleted, and restart because
  the exit policy they measured is gone. The Top Gainer/Loser and Top-3 histories and the
  profit reserve carry over. These supplementary studies keep that epoch and its existing
  reviews; only the incompatible lab and execution-research evidence is re-evaluated.
- **Strategy lab (tunes the peak exit, within bounds).** The research worker replays the
  stored five-minute (180-day) and one-minute bars through the same peak detector the bot runs,
  grades every exit with the peak logger's rule, and tests the configured `peak_exit_score` and
  `peak_min_run_percent` against bounded neighbours (score within 6 points, minimum run within
  1.0). The earliest 60% of days only choose a candidate; it must then beat the configured
  settings on the later, untouched days: 150+ samples over 30+ days, a gain of 1.5 peak
  hit-rate points or 0.15% mean return without trailing on the other, within noise in every
  walk-forward fold and the final holdout, a positive day-clustered bootstrap bound, and no
  worse under slippage, late-entry, gap-through, borrow-denied and recent-regime stress. The
  one-minute tape can only veto. The same candidate must qualify on two runs with new data,
  changes are at least three days apart, and a published pair is withdrawn after two runs in
  which it is no longer non-inferior. A qualifying bar-study proposal must additionally pass
  the first 20 eligible recorded days *after* it was frozen: paired improvement, bootstrap,
  both half-windows and all execution stresses, with no reduction in fills. Missing peak
  inputs or a price path cut short before the candidate exits veto publication. This forward
  check is long-only because borrow evidence is not recorded; it does not validate short fills.
  The bot applies a publication only while flat. The
  default is no change. The lab logs to `strategy_lab.log` (`[lab_progress]` every 15 seconds,
  resumable from `research/lab-cache`), and can never touch the stop, the closing minute or the
  exit pricing. Its replays have no historical news or order book and read five-minute bars
  where the live detector reads one-minute bars, so it is a calibrator, not proof. The opening
  selection proxy does not reconstruct the live post-open fallback scanner or its fills.
  Old research results are archived before re-evaluation.
- **Replay fidelity.** New recorder rows retain the actual completed M1 bars and volume,
  dated supplementary context and direction-aware news used by the live detector. Unchanged
  bar windows are stored once, not every poll. Historical bar-only studies report missing
  context rather than retroactively fetching today's news/options. Old recordings remain
  readable, but insufficient peak evidence cannot authorize a promotion.
- **Logs and history are retained.** When the epoch changes, the deploy script moves the
  previous logs into the release backup folder and the new epoch starts fresh ones;
  nothing is deleted.
- **Execution backtester.** A separate, credential-free worker tunes only the order-handling
  knobs (`max_limit_slippage_percent`, `entry_chase_polls`, `exit_chase_polls`) inside fixed
  bounds. Its dataset is the bot's own recorder files: completed days are compacted into
  `research/recorded/` and replayed through the real order logic, including the peak exit and
  LIMIT exits that fill only when the replayed quote crosses. It needs 10 completed days with an
  executable entry quote and a 58-trade baseline window (20 training, three folds of 10, 8
  holdout). A setting is promoted only if it fills at least as many trades as the baseline and
  beats it on training, every fold, the holdout and every stress scenario, shows a 5 bps effect
  with a positive day-clustered bootstrap bound, and then wins 8 more paired trades on days
  after the window. The bot applies it only while flat and rolls it back if its first 8 live
  trades lose money. Replays are long-only (no borrow data is recorded) and re-execute only the
  symbols the bot evaluated, so at one or two trades a day a first promotion is months away and
  most runs will honestly report no change. A verified vendor history bundle in
  `research/history`, when supplied, is used instead under the stricter original gates, and
  without either dataset it reports `blocked_data` rather than treating a candle or a screener
  price as a fill. The hourly `[execution_research]` log reports the tier, days, trades,
  replay and cache counts and the blocker.

Neither a 10% loss ceiling, a profitable trade, an exact 15:59 fill nor the day's peak
is guaranteed. Stops can slip or gap, a LIMIT exit priced through the touch fills almost
always but not certainly, and exits require broker reconciliation. See
[deployment and strategy details](./DEPLOY.md) for the loggers, safe updater and
recovery checks.

The broker-independent foundation includes:

- Explicit price, position-value, and dollar-risk guardrails.
- Decimal-based position sizing and take-profit planning.
- Deterministic paper-mode candidate screening using price, momentum, volume, spread, and range position.
- Virtual cash, positions, market/limit/stop fills, and long OCO-style target/stop behavior.
- U.S. trading-session detection with holiday and early-close handling.
- Webull sandbox adapter backed by the official OpenAPI SDK: authenticated quotes,
  positions, real order previews, and simulated place/cancel against `api.sandbox.webull.com`.
- No live trading: `live_mode` cannot be enabled and production endpoints are never used.

Sandbox credentials come from Webull OpenAPI Management; the bot targets the
configured **sandbox margin account** for shorts. Verify the selected account
with `god-help-tradebot --check-account`; do not print credentials.

Run the tests with:

```powershell
$env:PYTHONPATH = "$PWD\src"
py -3 -m pytest -q
```

Sandbox setup:

1. Copy `.env.example` to `.env` in the project root.
2. Fill in the Webull sandbox credentials only.
3. Keep `.env` local and uncommitted; it is already ignored by Git.
4. Follow the [sandbox startup checks](./DEPLOY.md) before enabling entries.
