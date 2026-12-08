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
  Otherwise it holds until the closing-minute exit; no peak detector or profit target.
- **Fallback tier.** At the open the bot refreshes discovery instead of recycling the
  premarket list. Once the opening main review finishes without a pick, fallback keeps
  scanning until an eligible candidate appears or entries close. This handoff survives
  a same-day restart; main gets first look again next trading day. Fallback takes
  the weakest eligible read on its current scan and trades it the other way
  (weak bullish: short; weak bearish: buy). To enter as early after the open as
  possible it checks up to three pages of 12 live quotes per poll. Learned
  tightening only ranks fallback picks (higher quality first); it never vetoes a
  pick that clears the base floors, so a missed review cannot cost the day's trade.
  It has the same broker-held 10% stop, no take-profit, and the same closing-minute
  exit. Fallback maximizes the chance of a daily trade but cannot guarantee one: on a
  day with no affordable, liquid, two-sided quote it stands down.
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
- **Three loggers, 4 of 5 each:** win rate, Top Gainer/Loser list and Top 3
  list. A miss makes persistent adjustments and logs why. Each writes its own file
  beside `bot.log`. Main picks remain eligible for both list reviews; placement
  is a goal, not a guarantee. The peak logger is retired.
- **New review epoch.** Old grades/adjustments are archived, not deleted. The
  recorded historical HIHO win, #22 list hit and Top-3 miss are carried once into
  the new review batches when verified in the existing ledger; its actual exit
  time and P&L are never rewritten.
- **Strategy lab.** The research worker tests opening selections and stop/close
  outcomes on stored bars, reuses unchanged evidence, logs its work to `strategy_lab.log`,
  and is advisory only: it cannot tune the fixed exit or stop.
  Daily bars count affordable opening selections against a fixed $100,000
  simulated budget. They cannot establish a limit fill or a return. M5 and M1
  separately model entries using the next bar's opening print inside the limit,
  then study the stop and timed exit. Only M1 resolves the closing minute.
  Neither bar study reconstructs the live post-open fallback scanner or its fills.
  New selection inputs use the same calculation against unadjusted M5 history,
  including in M1 exit studies; daily-only history cannot reconstruct them.
  Reports show coverage and old research results are archived before re-evaluation.
- **Logs and history are retained.** This selection update does not reset review
  batches, learned review levels, HIHO's history, or log files. It invalidates old
  research recommendations/evidence and adds signal-coverage diagnostics.
- **Execution backtester.** The separate worker needs point-in-time quotes and
  depth, dated borrow, and evidence of universe and corporate-action coverage.
  It can audit a local historical bundle; without verified data it reports
  `blocked_data` rather than claiming that a candle or a screener price was a fill.
  The hourly `[execution_research]` log reports the blocker, replay count, and any
  reuse of a completed search. No timeline means no feature export for that run.

Neither a 10% loss ceiling, a profitable trade, nor an exact 15:59 fill is guaranteed.
Stops can slip or gap, and exits require broker reconciliation. See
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
