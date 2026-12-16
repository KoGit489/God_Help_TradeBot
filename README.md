# God_Help_TradeBot

Private workspace for a Webull trading bot; test and validate before live trading.

## Current status

The sandbox strategy (`regular-band-trailing-v3`) trades at most one ticker per day in the
**regular session** (holidays and early closes come from the exchange calendar).

- **09:00 ET pre-open scan, main tier.** The strongest confirmed read (news, patterns,
  analytics, order flow and more) is bought if bullish and shorted if bearish, using
  the account's available buying power in whole shares (never a ticker it cannot
  afford), with headroom for a market fill above the quote. No order is sent premarket.
  At **09:30 ET** the bot rechecks its recent confirmed pick against fresh CORE depth,
  tape and buying power without waiting for another full scan. Entries are **CORE MARKET
  orders from 09:30:00 to before 09:33:00 ET** for both tiers. Only a definite entry
  share-limit rejection extends that ticker and side's reduced chunks to **before 09:35:00**.
  New selections stop at 09:33. The bot checks for fills every 2.5 seconds or sooner
  on an order event, and requires reconciled
  fills and broker stop coverage before adding shares. At cutoff it requests cancellation
  of outstanding entries and manages any fills. Missing the window means skipping the trade
  or retaining a partial allocation, never chasing at 09:40. Neither the exact submission
  second nor the fill time, price or full investment is guaranteed.
  Start at up to **199,999 shares** per order. A definite per-order share-limit rejection
  halves the actual request (199,999 to 99,999 to 49,999, up to six reductions per entry).
  Each attempt checks the clock, fresh depth, buying power with market-order headroom,
  and the original budget less priced fills. The campaign remembers smaller limits
  across restarts. A small remainder or a protective-stop reduction alone does not extend
  entry time. Timeouts and uncertain submissions are never retried automatically.
  Protective stops use distinct share counts because Webull rejects identical working orders.
- **Fallback tier.** If necessary, the bot can rescore a recent premarket roster once
  before refreshing discovery. Once the opening main review finishes without a pick, fallback keeps
  scanning until an eligible candidate appears or entries close. This handoff survives
  a same-day restart; main gets first look again next trading day. Fallback takes
  the weakest eligible read on its current scan and trades it the other way
  (weak bullish: short; weak bearish: buy), checking up to three pages of 12 live quotes
  per poll, subject to the execution depth budget. Learned tightening only ranks fallback picks; it never vetoes a pick that
  clears the base floors. Fallback maximizes the chance of a daily trade but cannot
  guarantee one: on a day with no affordable, liquid, two-sided quote it stands down.
- **10% initial stop loss (both tiers, kept).** After each fill the bot places a
  broker-held CORE/GTC stop-market order 10% from the average entry (90% of entry for a
  long, 110% for a short). It stays in place until 10:00 ET and remains the floor afterwards:
  the trail can only tighten it, never loosen it. A duplicate rejection is retried with a
  new share count (up to three times) before any emergency exit.
  For a long these protective SELL STOPs can appear before 10:00. They are not immediate
  market sells, but a stop hit or failed protection can still cause an early exit.
- **1% trailing stop from 10:00 ET (both tiers).** The first valid quote timestamped at
  or after 10:00 arms the trail. Without a trade print, the bot follows the bid for longs
  and ask for shorts. A long's stop is the highest price since activation x 0.99
  (rounded up to the tick), a short's the lowest x 1.01 (rounded down). The bot tightens
  each existing broker-held GTC stop in place (Webull amend).
  A quote older than 30 seconds, or dated in the future, never arms or
  moves the trail. If the broker refuses or does not confirm an amend, the last confirmed
  stop stays working, the bot retries the same target after 30 seconds and, if price crosses
  the trail meanwhile, exits at market itself. Webull's native trailing order is DAY-only,
  which is why the bot manages the trail. If the trail would sit looser than the 10% stop
  (price already near or past it at 10:00), the 10% stop stays.
- **MARKET exits, no profit target.** The stop triggers a market sell or
  cover; a bot-initiated exit (software trail crossing, failed protection, recovery) cancels
  the stop first and then sends a CORE MARKET order, re-sent after `exit_chase_polls` polls
  while unfilled. There is no peak study.
- **Contingency closing-minute exit (both tiers).** If the trail (or the 10% stop) has not
  closed the position by the last minute of the regular session (15:59 ET; 12:59 on a 13:00
  early close, from the exchange calendar), the bot cancels the stop and sells (or covers) at
  MARKET, logged as `eod_flatten ... reason=closing_minute`. The trail is not moved in that
  minute. If the bot was down through the close, the position is exited at market at the
  next open (`reason=missed_prior_close`); the GTC stop protects it meanwhile, but an
  overnight gap can fill far beyond it.
- **$1-$20 entry band, inclusive, on both tiers.** At submission the bid, ask and last
  must still be in band. Buying power is refreshed before scanning, selection and submission:
  with $12 available, for example, the ask must be at most $11.76 for one whole share
  after 2% market-order headroom. It tries the best eligible affordable pick rather than
  the cheapest ticker; it never dips below $1 to force a trade. A market fill can slip
  outside the quoted band. The price band never blocks protective exits.
- **Main targets continuing gainers, not just large overnight gaps.** Unusual volume,
  position in the day's range and existing confirmation still matter. A momentum long
  above the usual gain ceiling (default +20%) can qualify if it is above its observed
  open and in the upper quarter of its range. This continuation gets a bounded +0.05
  ranking preference. Pre-pop, fade, bearish momentum and inverse fallback remain.
  **Both tiers have no hard bid-ask spread ceiling.** Reviews cannot restore one.
  The spread component still rewards tighter books but saturates at 5% of midpoint;
  it does not distinguish all wider books or guarantee cheap execution. Inverse fallback
  deliberately chooses weak reads. A wide spread can cost more than the entire 1%
  trail distance or trigger a stop immediately; MARKET orders and stops can slip further.
- **Two additional selection inputs.** Completed five-minute bars provide
  same-time-of-day relative volume and price strength relative to the mean SPY/QQQ
  return over the same window. Each contributes at most +/-0.05 to ranking. Missing,
  incomplete or stale data is reported rather than invented. These are hypotheses to
  evaluate, not proven improvements in returns.
- **Exit reconciliation.** A trigger requests an exit; it does not mean a fill. If a stop
  cancellation is in progress, the bot polls it, accounts for racing fills and retries the
  remaining position. `exit_delayed` is a journal warning after 30 seconds, not a guarantee.
- **Three loggers, 4 of 5 each:** win rate, Top Gainer/Loser list and Top 3 list, each in its
  own file beside `bot.log` (`win_rate.log`, `top_mover.log`, `top3_mover.log`). The peak
  logger and peak studies were removed with the peak exit; old `peak_study.log` files are
  archived by the deploy script, not deleted. Startup logs `[trailing_stop_ready]`, and every
  trail step is logged as `trailing_stop_armed` / `trailing_stop_confirmed` (or
  `trailing_stop_exit` when the bot exits itself).
- **Review epoch (`regular-band-trailing-v3`).** Actual fills and previous reviews are
  retained, but win-rate, mover-list and Top-3 batches, adaptive levels and execution
  refinements restart: capped-policy results are not evidence for the uncapped policy.
  Both tiers' actual wins and losses count even if the market fill slipped outside
  the entry band. The two mover reviews grade main trades against Webull's returned
  gainer/loser rows, keeping the rows whose move **started** at $1-$20 (board price /
  (1 + change), i.e. the previous close) before ranking. The pick itself always counts
  when the bot entered it at $1-$20, wherever it finished: a stock bought at $19 that
  runs to $38 is a hit if it ranks on that list or in its top 3. These aren't
  exchange-wide ranks.
  The separate mover study compares 25 combinations of rank restrictions on pre-open
  and opening rosters before 09:33 ET, not later picks; it reports
  recommendations but cannot change a live setting on that in-sample evidence.
- **Strategy Lab (joint selection/execution evidence).** The research worker replays the bot's own recorded
  quotes through the real order logic for both entry cutoffs and the fixed 10:00 / 1% policy with the
  closing-minute market exit, continuously across days, and reports trades, P&L, drawdown,
  the same-session exit rate and seven execution stresses, including a modeled 4,999-share
  order cap, wider spreads, slippage, partial fills, rejected orders and refused stop amends.
  One stress uses 10 times the simulated starting capital and a 99,999-share cap on the
  same observed depth so that large orders can actually encounter the new sizing rule.
  These are simulations, not actual fills. The Lab never publishes parameters: the 10% stop,
  the 1% trail, the 10:00 activation and the closing-minute exit are fixed. Results are
  cached and re-used. It includes all three logger scores and the joint experiment's status,
  training search, significance and shadow progress. A replayed market exit whose recorded path ends fills once against the last
  observed book (with the modeled slippage and fees) instead of drifting into a later session.
- **Joint signal research.** The separate, credential-free worker tests a predeclared
  3 x 3 x 3 grid: three ranking blends, three confirmation blends and
  `exit_chase_polls` (1, 2 or 4). The default blends retain the live strategy;
  alternatives emphasize volume/flow or follow-through/news. Screening, inverse fallback,
  signal quorum, double confirmation, sizing, stops and fills run through the production
  monitor, not an end-of-day winner picker. Books, confirmations, trend checks and observed
  entry size refusals are grouped by decision. A missing trend check is not a neutral tape.
  Completed historical observations seed the
  actual starting logger/adaptive state. Final lists grade outcomes, and influence later
  reviews only after their recorded capture time, never the earlier selection.
  It needs 10 eligible days with a candidate from 09:30 to before 09:33 ET and a matching fresh,
  in-band CORE book. New timestamped two-sided Webull depth with whole-share sizes
  is usable without a trade print; an unverified midpoint is not. Replay models fills on the
  appropriate bid/ask side plus slippage and fees, and preserves those costs under stress.
  It requires a 58-trade baseline window (20 training, three
  folds of 10, 8 holdout), and promotes a setting only if it fills at least as many trades as
  the baseline, beats it on training and is no worse on each validation fold, holdout and stress scenario,
  with a 5 bps effect and a positive day-clustered bootstrap bound, and then improves over 8 more
  paired trading days after candidate selection. Different selected tickers are paired by
  market day, not by identical symbol. **Each stage must also meet all three logger targets**:
  at least five observations per logger, at least 80% hits overall and 4/5 in every complete
  five-trade batch, with no loss of main-trade coverage or logger hit rates against baseline.
  Win-rate includes both tiers; mover and Top-3 grade main only, using the live start-price grader.
  Missing final boards, starting review state, confirmation inputs or historical short-borrow
  decisions veto promotion; unknown borrow is not treated as a rejection that authorizes a different pick.
  Any replay where the trail could not be followed (a quote gap
  while armed, or a position still open when the data ends) vetoes promotion, and a candidate
  may not lower the same-session exit rate. The bot applies
  a promotion only while flat and watches its first 8 live trades for losses, drawdown and
  logger regression. Confirmation waits for at least five graded main picks; after 30 trades
  without usable logger evidence it rolls back rather than declaring success. At one
  trade a day a first promotion is months away, and most runs will honestly report no change.
  The hourly `[execution_research]` log reports the tier, days, trades, replay and cache counts
  and the blocker. A global mover rank, or one measured on final board prices, is not substituted
  for a start-price rank, and backfilling an old recording is not prospective shadow evidence.
- **Collection and retained history.** The recorder stores confirmation components and their
  observed thresholds for a bounded three-read main cohort before selection (the live check
  reuses those same-poll reports), plus a daily isolated review-state seed. After position management,
  a bounded watch follows up to three observed regular-session main contenders with timestamped execution
  books every ten seconds through the close, even after the live trade ends. Missing or
  stale books are reported as `research_capture_gap`. This is a sampled universe, not
  every listed stock; it does not manufacture historical depth, news, short availability
  or paths for unseen candidates. Older bar-only archives cannot validate this strategy's
  sub-minute execution and cannot bypass the joint recorded-data gates. No historical
  borrow feed is supplied automatically. Incomplete old sessions remain diagnostics.
  This research upgrade preserves the v3 logger history; only incompatible
  research experiments/caches reset. Logs and realized trades are not cleared.
- **Rationale, not proof of an edge.** [SoundHound after Nvidia's stake disclosure](https://finance.yahoo.com/news/nvidias-investment-soundhound-sends-shares-225213724.html)
  traded at $3.42 (+55%) after the open, below its premarket surge;
  [Summit after trial results](https://www.yahoo.com/news/summit-shares-surge-cancer-drug-113132518.html)
  closed at $19.14. Both illustrate why timestamped news and observed follow-through are
  more useful to test than simply buying yesterday's winner. Neither example was used
  as training data or as evidence that the new entry rule is profitable.
- **Logs and history are retained.** When the epoch changes, the deploy script moves the
  previous logs into the release backup folder and the new epoch starts fresh ones.

Neither a 10% loss ceiling, a profitable trade nor a fill at the stop price is guaranteed.
Market orders fill at the prevailing price, stops can slip or gap (especially after an outage
that misses the close),
and exits require broker reconciliation. See [deployment and strategy details](./DEPLOY.md)
for the loggers, safe updater and recovery checks.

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
