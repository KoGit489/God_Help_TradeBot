# Deploying the bot to a cloud server (VPS)

Runs the bot 24/7 without your home PC. Sandbox-only; live trading stays off.

## Webull Account Outages

HTTP 503 during startup account verification or the main positions read pauses
normal polling and logs `service_unavailable_backoff`. Retries wait 30, 60,
120, 240, then at most 300 seconds. Startup verifies both remote open orders
and positions together; after a running outage, both are checked again before
polling resumes. Unknown open orders, malformed position data, and other
errors remain fail-closed. Background account research is deferred during
recovery. Order submission errors are not treated as safe read-only retries.

The legacy open-order query follows each `last_client_order_id` cursor until an
empty page, and rejects repeated or malformed records, unavailable pages, and
pagination exceeding 100 requests. Webull warns that this list can lag recent
orders, so an empty result alone does not guarantee that no order exists.
Reconcile uncertain or recently submitted orders directly with the sandbox
account before starting or resuming; never rely solely on an empty list.

Warnings are written to the bot logs; they are not external notifications.
During an outage the bot may be unable to manage an existing position or
working order. Check the sandbox account directly, and never assume it is flat
or clear its ledger merely because the service is waiting or restarting.

During CORE hours, discovery uses screener prices without requesting batched
quotes. Unknown liquidity receives no spread-based ranking bonus and a small
pre-pop score penalty. The final per-symbol quote refresh is skipped for these
fallback-priced candidates; `quote_fallback` records the estimated price used
for sandbox market-order sizing. Full-account entries may use this estimate
only for the same symbol during CORE, within the 60-second discovery refresh
interval. They still re-read buying power at submission. The estimate never
sets a limit price. Paths that have an actual live quote still face the configured spread
check. Exits still use quotes, and outside-hours entries still require
executable quotes for limit pricing. Extended discovery reads Webull's
`extend_hour_last_price` from snapshots with both sides of the spread. Limit
pricing checks the depth response's `quote_time` and rejects quotes more than
30 seconds old. Market fills can differ from the scan
price; this fallback does not guarantee execution price or profitability.

## Trading-Period Peak Workflow

The installed `god-help-tradebot` command now enables `daily_peak_mode`.
Direct library callers retain the legacy brackets unless they explicitly
enable this mode. Backtests retain their selected configuration.

- Periods use America/New_York, including DST: each market day's period runs
  from 04:00 to 04:00 the next morning. Pre-market, regular hours and
  after-hours (04:00-20:00) are followed by Webull's overnight session
  (20:00-04:00). A night belongs to the period that started at 04:00 the
  previous morning. Starting the bot at any time checks the clock and
  scans immediately if the period is open; otherwise it waits for the
  next 04:00.
- **The overnight session is buy-only.** Webull rejects short sales overnight
  (verified on the sandbox: an overnight SHORT returned HTTP 417, while an
  overnight BUY LIMIT was accepted). Only symbols Webull flags
  `overnight_trading_supported` can trade. From 19:59 to 03:59 the scan is
  restricted to those symbols (`overnight_scan`). Main bearish picks and
  bullish fallback reads, which would be shorts, stand down. Bearish
  fallback reads are still bought (paradox). Overnight orders, both entries
  and exits, are LIMIT orders only, flagged `NIGHT`. The broker refuses to
  build an overnight market order. Overnight discovery prices from Webull's
  overnight book (`ovn_bid`/`ovn_ask`). The regular snapshot bid/ask is the
  stale after-hours book at night, so it is used only when no overnight book
  is reported.
- Backup liquidation deadlines, for when the peak exit has not fired yet
  (the bot liquidates at these times regardless of profit):
  - **Shorts:** 19:59.
  - **Longs on symbols without overnight trading:** 19:59.
  - **Longs on overnight-eligible symbols:** 03:59 the next morning. The
    entry log says `backup deadline … 03:59 Eastern (overnight-eligible hold)`.

  The same rules apply to main and fallback. Calendar early-close days end
  extended trading at 17:00, so their deadline is 16:59 with no overnight
  hold. Friday, holiday-eve, early-close and Sunday nights have no overnight
  session, so every position on those days still goes by 19:59 (16:59).
  Weekends, holidays and `exchange_calendar.json` closure overrides remain
  respected. An ineligible long left open after 19:59 (for example, because of
  missing liquidity) is not sent as an overnight order. It liquidates when the
  next 04:00 session opens. No new entry is allowed at or after the deadline
  that applies to it.
- `max_trades_per_day` defaults to 1 per 04:00-04:00 trading period,
  main and fallback combined.
  Closing early does not grant another entry that period. The ledger count
  survives restarts; one position at a time and pending-order reconciliation
  still apply. Allocation chunks remain one trade. A value of 0 disables
  the period cap. Exit management, completion logging, and reviews continue
  after the cap is reached.
  A carried trade closed in the current period also consumes that period's
  allowance, preventing a second ticker after recovery. The exception is an
  overnight-eligible hold whose 03:59 backup exit finishes after 04:00. It
  counts only toward the period it opened in, so the new period still gets
  its trade. Old Sunday positions are overdue under
  the new policy and begin liquidation at the next supported session.
- Every losing completed trade tightens entry gates one bounded step
  (relative volume, required signals, spread, confirmation score). These
  `loss_adaptive` gates persist across restarts and review resets, never
  loosen exits, and pause new entries once every gate is at its limit.
- Eligible long and short stocks can use pre-market, regular hours, and
  after-hours sessions (04:00-20:00). Overnight-eligible longs can also use
  the overnight session (above). Weekends, holidays, unavailable sessions,
  short borrow, and symbol eligibility remain broker restrictions. Outside
  regular hours, short entries and covers are marketable limit orders flagged
  for extended hours, exactly like longs. Shorts share the long liquidation
  deadline (19:59; 16:59 on early-close days). If three different symbols'
  extended-hours short entries are definitively rejected (HTTP 417 /
  `OPENAPI_SIM_REJECTION`) in the same pre-market or after-hours segment, new
  short entries pause for the rest of that segment only (`extended_short_paused`),
  so the bot keeps scanning longs. Regular hours are never paused, and
  after-hours starts fresh.
- Regular-hours orders prefer market orders. A definite rejection stating
  that the order type is unsupported, or market buying power insufficient,
  falls back to a freshly priced limit. Other rejections are not blindly retried.
  CORE discovery can use screened
  prices without quote data, with unknown liquidity penalized in ranking.
  Outside-hours orders are
  marketable limits with a 0.5% quote buffer and confirmed-cancel chasing.
  Replacements follow fresh quotes rather than abandoning the ticker when
  its original price cap is crossed. The buffer is per replacement, not a
  cumulative slippage guarantee. Partial fills, fresh
  buying power, and recovery IDs are checked before replacements.
  A fill is never guaranteed; outside-hours pricing still requires executable quotes.
  Cancellation races block replacements until reconciled. An uncertain
  submission (such as a timeout) persists `submission_uncertain` in the
  account ledger and blocks further automated orders across restarts;
  inspect broker orders/fills and reconcile before manually clearing it.
- `--no-entries` and reconciliation pauses cancel a still-working entry,
  including after restart; confirmed partial positions remain managed. Short
  entries stop at the liquidation minute (19:59, or 16:59 on early-close days)
  even if no exit plan was saved.
  A replacement uses a quote obtained after cancellation. For managed trades,
  exit size is bounded by the unfilled order quantity when chasing, the broker
  position and the ledger's remaining shares. An old order update cannot
  disarm its replacement. A stale nonzero position after all exits have filled
  waits for reconciliation rather than submitting another exit.
- Polling is the default. Optional `--events` subscribes to the selected sandbox
  account and wakes the polling loop on order updates. Only that loop reconciles
  orders; an event cannot override outage or rate-limit backoff.
- Fixed 30% take-profit and 10% stop-loss execution is disabled in this
  mode. Their legacy configuration values remain only sizing inputs.
  Favorable quote extremes persist across restarts. Two adverse samples
  at least five seconds apart, a 1% retracement, and opposing confirmation
  signals can request a profitable exit. Signals include classified
  recent trade-print orderflow when available, not invented orderflow.
- Ordinary reversal exits are suppressed at an estimated loss. Market
  slippage, fees, and borrow costs can still produce a realized loss.
  At the daily deadline the bot OVERRIDES that rule and requests liquidation,
  including at a loss. Halts or unsupported sessions persist liquidation
  intent for the next eligible session; flatness is not guaranteed by
  the deadline. No new position opens until orders and fills reconcile.
- Quote polling while a position or entry is pending is at most five
  seconds apart, or the user's faster interval. Opposing confirmation
  is cached for 30 seconds; discovery remains bounded at 60 seconds.
  API errors and rate-limit backoff override these intervals.
- **Half-profit reserve.** Each winning trade adds half of its realized
  profit (rounded down to the cent) to `profit_reserve_usd` in the account
  ledger and logs `profit_reserve`. Every later entry and allocation chunk
  sizes from broker buying power minus the whole reserve, floored at $0.
  As a result, half of every profit already made is never spent. The reserve
  only grows: losses never draw it down, and it survives restarts. It
  accrues from this release onward and starts at the ledger's current value
  ($0.00 on the existing VPS). Apart from this, buying-power usage is
  unchanged.

### Three Fresh Reviews

On the first peak-mode startup, old review decisions, adaptive gates, and
30%-session results are archived INSIDE the account ledger. Execution
history, fills, active positions, tracked orders, and reconciliation
pauses are never deleted. Subsequent starts do not reset the new reviews.
Back up `equity_performance.json` and `bot_state.json` before deployment.
Do not erase the ledger or use `git clean` to deploy.

`trade_accuracy.log` records all completed trades, each loss refinement, and
each independent batch of five; four positive-gross-P&L trades pass. Misses persistently
tighten volume, spread, signal quorum, and confirmation gates; a miss
at all bounds pauses entries, never exit management. Batch and cumulative
P&L are logged separately; a 4/5 win rate can still lose money.

`main_peak.log` and `fallback_peak.log` record their own after-period grades
and independent batches of five. A hit means the average exit fill is
within 1% of the full Eastern period's high (long) or low (short). Grading
waits until midnight after the CLOSED trade's period ends and pages timestamped
M5 bars backward through the period's boundary (at most four 1,200-bar pages).
The range is 04:00 through that date's extended close. For an
overnight-eligible long, the range also includes that night's overnight bars
through 03:59. The fill must be consistent with the period's range.
It grades traded bars rather than requiring activity in every
five-minute slot. Zero-volume slots do not create extrema. Empty/non-progressing,
malformed or demonstrably truncated responses cannot invent a peak; unavailable
day ranges stay pending. Full-session permissions still need verification.
Review requests remain bounded hourly.

Each missed main/fallback peak batch raises its separate level up to four.
Both reduce the reversal threshold by 0.15 percentage points per level
to react sooner. Main levels also reduce the late-momentum change ceiling
by two percentage points; fallback levels increase relative volume by
0.25 and reduce the screening spread cap by 0.5 points per level. Passing
batches retain prior levels. Durable histories have no time-based expiry;
these are bounded heuristics, not proven accuracy improvements or promises
of finding tomorrow's exact extrema. Keep backups through upgrades.

### Top Gainer / Top Loser reviews (add-on)

Two more main-strategy loggers sit on top of the reviews above; nothing above
changes. After each market day's extended close (+5 minutes, until 03:55 the
next trading morning), the bot captures Webull's final Top Gainer and Top Loser
lists once (DAY_1, PRE_MARKET, AFTER_MARKET; up to 200 rows each) into
`data/top_movers/YYYY-MM-DD.json`. A capture is refused if the lists still show
another day's standings. Each completed **main** trade (never fallback) is then graded:

- `top_mover.log`: did the ticker finish on its direction's list (Top Gainers
  for longs, Top Losers for shorts)? Pre-market holds also use PRE_MARKET,
  after-hours holds use AFTER_MARKET, and core holds use DAY_1.
- `top3_mover.log`: did it finish in the top 3 of that list?

Every five graded main trades form a review with a 4/5 target. Each missed
review raises that logger's level by one, up to 4. Levels persist in the
account ledger (`equity_performance.json`) with no time-based or seasonal
expiry, and passing reviews never lower them. A day whose lists could not be
captured is logged as `top_mover_unavailable` and does not count against a review.
Levels only reorder or filter the **main** roster by live list rank:

| Level | Top Gainer/Loser logger | Top-3 logger |
| --- | --- | --- |
| 0 | unchanged strategy | unchanged strategy |
| 1 | listed candidates first | order by best live rank |
| 2 | rank 1-200 only | rank 1-50 only |
| 3 | rank 1-100 only | rank 1-25 only |
| 4 | rank 1-50 only | rank 1-10 only |

The tightest active cutoff applies. Fallback selection, sizing, exits, the
trading period and the backup deadlines are unchanged. Trades entered during
the overnight session are logged `top_mover_not_applicable`, because no final
Top Gainer/Loser list covers them. Overnight scans do not apply list levels.
A day entry held overnight is still graded against its own day's lists. If no main candidate
survives, the existing fallback rules apply as before. Startup logs
`[top_mover_ready] list_level=…/4 top3_level=…/4 graded=… pending=… research_floor=…`.

Research backtest: the research worker replays recorded main rosters (sampled
every 5 minutes) against the archived final lists for all 25 level pairs and
writes `research/top-mover-study.json` (per-day cache
`research/top-mover-study-cache.json`). It recommends a pair only after at
least 10 archived days with picks, when the pair keeps at least 50% of
level 0's coverage, beats its top-3 rate, and does not lower its list rate.
The bot applies a recommendation as a persistent **floor**
(`top_mover_research_floor` / `top3_mover_research_floor`) that only rises;
the effective level is the higher of the floor and the review level. The
archive starts filling at the first nightly capture after deployment, so
expect `insufficient_data` for about the first 10 trading days.

Live inputs:
- **Discovery:** before 09:30, Webull's DAY_1 lists still show the previous
  day's standings, so pre-market discovery also scans the live PRE_MARKET Top
  Gainers list, and after-hours discovery scans AFTER_MARKET. With shorts
  enabled, the matching PRE_MARKET / AFTER_MARKET Top Losers list is scanned
  too. These rows are appended after the existing sources, so snapshots already
  found keep their data; this applies at every level, including 0. Shorts trade
  in every session, so the research study (`STUDY_VERSION` 2) also replays
  pre-market and after-hours short picks.
- **Order flow** now accepts Webull's roughly 15-minute-delayed tick window.
- **News and market news** fall back to Yahoo Finance RSS headlines when Alpha
  Vantage's `NEWS_SENTIMENT` is unavailable. That endpoint is premium-only on
  the current key.
- **Market action:** when SPY and QQQ 5-minute trends agree (cached for 5
  minutes), a falling tape raises the main long confirmation bar by 0.03 and a
  rising tape raises the short bar by 0.03.
- **Patterns:** head-and-shoulders tops and inverse head-and-shoulders (with
  a completed neckline break) join the existing bull/bear flag patterns.
- **Volume and relative volume** are unchanged.

These are bounded heuristics; they do not guarantee that a pick finishes on
either list.

The legacy review sections below describe direct callers with peak mode
disabled. The trading-period workflow replaces their bracket, close-time,
fallback win-review, and 30%-session behaviors in the server command.

## Score-First Allocation and Research

The installed command enables `highest_score_priority`, `full_account_allocation`,
and `research_enabled` alongside peak mode. Main candidates are sorted by their
screening scores rather than price or profile priority. Affordability, quote,
confirmation, and tape checks still apply. The inverse fallback keeps targeting
the weakest eligible read; its strategy is unchanged.

Main takes the first look at each scan. If the confirmation budget runs out,
`confirmation_budget` means that remaining symbol/profile checks resume on
the next poll using current snapshots, not cached order prices. A main pick
needing double confirmation must pass on **two consecutive polls**. A pending
second check is not a rejection. When the main pass finishes without a pick,
the bot evaluates fallback in the same poll. Newly arrived main candidates
that did not fit the budget cannot be used as fallback before examination.

In the installed peak strategy, fallback is eligible within the trading
window, not only after the legacy first-hour delay. It checks relaxed volume
and spread filters, review tightening, allowed direction, buying power and
the configured tape guard. If the weakest inverse pick is ineligible it checks
the next one; if none qualifies it logs `fallback_no_pick` and stands down.
`fallback_policy` at startup shows the effective switches.
`fallback_entry_candidate` is a selection, **not** a broker fill. Main and
fallback still share the same daily trade allowance.

Full allocation uses current broker buying power minus the half-profit
reserve, without a fixed initial campaign budget. The ledger persists one
allocation campaign per selected ticker. It sends at most 199,999 shares per
order, waits for priced fills and matching broker positions, refreshes buying
power, and submits the next capped chunk or the exact affordable whole-share
remainder. Limit sizing uses 100% of buying power at the limit price.
Market orders retain the broker's 2% headroom on each submission; subsequent
chunks consume the remainder. When headroom prevents the last affordable
share, a limit order is used, at the executable ask if the normal buffer
would make it unaffordable. Whole-share dust, fees, broker restrictions and
unavailable liquidity can prevent literal zero cash. The Webull sandbox
balance response has no `buying_power` field: it reports USD `cash_balance`
plus leveraged `day_buying_power` (4x) and `overnight_buying_power` (2x). The
bot uses `buying_power` when Webull reports it, otherwise the USD
`cash_balance`; it never sizes from margin multipliers or account equity. If
both fields are missing, the bot waits. Short proceeds raise cash, so short
follow-up chunks are capped at the starting budget minus filled notional.
Partial canceled/unpriced fills, exits, deadlines and reconciliation pauses
stop or suspend further allocation. Each liquidation order is also capped;
all chunks remain one ledger trade until matched exits and flatness.
Shorts retain existing borrow/margin eligibility checks.

### Approved Research Policy

Research runs hourly in a separate low-priority process, with API credentials
excluded from its environment. It can only use `ResearchBroker` and isolated
simulation ledgers. It cannot place account orders or purchase data. The active
paper bot keeps managing its orders; research failures do not halt it.
The worker can run outside trading hours, including weekends; it is not a
continuous CPU-saturation loop. The 384 MiB address-space ceiling is retained.
Bar-feature export releases cached inputs between symbols, and replay overlays
stream the feature archive, retaining only the latest nonfuture feature within
five minutes of each requested observation. An empty replay does not load that
archive. These memory improvements do not relax data-quality or promotion requirements.

Execution-rule fingerprints distinguish the new hours, sizing and retries.
The current fingerprint is
`eastern-0400-0400-overnight-buy-only-half-profit-reserve-v3`. Old pending
research candidates are archived and cannot reuse previously tested holdout
periods. New promotions require evidence under the new rules; existing account
reviews, loss refinements and execution histories remain.

The research replay enforces the same overnight rules as the live bot:
- Overnight shorts and ineligible symbols are rejected.
- Overnight orders expire at 04:00.
- Recorded overnight eligibility carries across quote-only steps.
- Eligible longs hold to 03:59.
- The half-profit reserve is deducted from buying power.

Reports include `overnight_trades`, `overnight_gross_pnl` and `profit_reserve`.
Promotion requires all four stress scenarios. The fourth is an overnight stress
with 3x overnight spreads, 25% overnight partial fills and 10 bps extra
slippage. Its results feed promotion only through those existing gates.

The approved, fixed policy permits ONLY:

- `max_limit_slippage_percent`: 0.1 through 0.5 percent.
- `entry_chase_polls`: 1 through 4 polls.
- `exit_chase_polls`: 1 through 4 polls.

Training requires at least 100 completed trades. The frozen candidate must pass
three chronological validation windows, each with at least 50 completed trades,
then an untouched holdout with at least 30, then at least 30 paired forward
shadow trades from observations AFTER candidate selection. Net P&L must be
positive and improve after modeled costs; drawdown and loss severity must not
worsen. The holdout also faces wider spreads/slippage, partial/rejected fills,
outages and unavailable borrow. Missing data/depth and unfinished exposure are
not treated as successful fills or forced completed trades.

Corporate actions can be supplied as timestamped split/dividend events. Splits
involving fractional quantities or pending orders block the run rather than
invent reconciliation. Borrow/transaction costs are explicit models, not proof
of actual execution. Win rates and incomplete exposure are reported; a 4/5
batch alone never qualifies a refinement for promotion.

The offline `--backtest` accepts `daily_peak_mode` and `full_account_allocation`
in its config file. It uses a temporary ledger; a multi-order allocation and
its exits count as one completed trade. This basic replay is not a liquidity
test. Research replay also models depth, costs and stress. Both expire DAY
orders at the end of their supported session before processing later quotes.
New recordings distinguish screener-only estimates from observed quotes;
older recordings cannot establish quote provenance retroactively. A research
quote needs executable whole-share depth on both sides to count toward the data
audit. Winning trades do not count as losses in the loss-severity metric.

Policy, dataset fingerprint, stage checkpoints, reports and candidate settings
persist under `research/`. A candidate freezes its dataset through holdout and
shadow validation. Subsequent generations require a new dataset identity and
holdout data later than the previously tested period. Core strategy changes
invalidate prior execution evidence rather than bypass the gates.

Automatic promotion is applied only when the account is flat with no tracked,
pending, allocation or remote working orders and no reconciliation pause. It
changes only the three permitted settings and persists its prior settings in
the account ledger. After 30 closed post-promotion trades, negative P&L after
modeled per-share fees or worse closed-trade drawdown than the shadow baseline
triggers persistent rollback. A rolled-back version cannot immediately return.
Rollback waits for flatness and does not alter management of an open position.

### Historical Data Is Required

The pipeline does NOT claim that five years of full-session data are currently
available. Without them it reports `blocked_data` and does not promote anything.
Supply licensed, point-in-time JSON/JSONL datasets under `research/history/`.
No external download or paid subscription is performed automatically.

Webull minute-bar collection respects its rolling 180-day retention window,
calculated in UTC so DST cannot move a cursor outside the limit. Existing
expired cursors and explicit retention-limit rejections are marked
`retention_limit_reached`, not retried forever. Daily bars retain the five-year
target. Collected price bars and reconstructed features alone are still not a
complete executable strategy dataset; more frequent runs cannot replace
missing historical quotes, signals, universe, or borrow evidence.

The manifest must list dataset-local files and provenance:

```json
{
  "dataset_id": "unique-immutable-dataset-id",
  "source": "licensed point-in-time vendor/export",
  "point_in_time": true,
  "includes_delisted": true,
  "corporate_actions_complete": true,
  "files": ["history.jsonl"],
  "universe": [
    {"symbol": "EXAMPLE", "listed_at": "2010-01-01", "delisted_at": "2025-01-01"}
  ]
}
```

Each step has an aware `time`, candidate `snapshots`, executable bid/ask `quotes`
with `bid_volume` and `ask_volume`, and per-symbol `confirmations` keyed by
`bullish`/`bearish`. Confirmation records need explicit `asof`, `score`, `passed`,
`signals_present`, and the observed capital-flow, analyst, news, pattern and
orderflow fields. Unknown signal groups remain absent. Optional `shortable`
maps, `halted` symbols and `corporate_actions` describe verified historical
constraints. Price-only data are insufficient to certify this entire strategy.

Audit requires five-year coverage, at least 1,000 distinct trading dates, recent
data, listing intervals including delisted securities, and observed signal and
quote-depth data. The bounded in-memory dataset limit is 128 MB; larger datasets
need a partitioned/streaming provider before use. Forward recorder files alone
are not a five-year historical universe. On a 1 GB VPS, large research should
run on a separate machine using the same isolated artifacts. POSIX workers
also cap their address space at 384 MB; larger jobs fail closed rather than
claiming successful validation. A worker killed externally may leave its
lock file; verify no research process is running before removing that lock.

Read-only audit of supplied data (writes only isolated research reports):

```bash
.venv/bin/python -m god_help_tradebot.research --root research --data data --audit
```

Run one isolated research cycle:

```bash
.venv/bin/python -m god_help_tradebot.research --root research --data data
```

Check `research/report.json`, `research/worker.log`, and the app's
`research_promotion`, `research_promotion_blocked`, and `research_rollback`
events. Keep the execution ledger and research artifacts backed up. Validation
and paper fills do not guarantee real-market profitability.

## Historical Input Integrations

The research data layer now reconstructs bullish/bearish chart features from
completed, unadjusted M5 bars using the same pattern code as the bot. It does
not use future bars or forward-adjusted daily prices as intraday inputs.
`research/webull/reconstructed-features.jsonl` contains dated features, sources
and missing groups. The audit overlays these and verified imports only into
missing replay fields; observed confirmation scores/pass decisions are retained.
The resulting replay content is included in the dataset fingerprint.

Quiet-cycle collection alternates bar and input requests within one shared
one-request-per-minute budget. Added read-only adapters cover stock-news cursor
pagination, five-record capital flow, latest analyst ratings, one-minute
footprints, observed quote depth, and the corporate-action endpoint when
supported. They do not place orders or buy data subscriptions. Archive growth
and pagination are bounded; permission and unavailable-endpoint statuses are
reported under `research/webull/inputs/coverage.json`.

Latest analyst ratings cannot be backdated. News publication time is separate
from sentiment availability; an old article with a classification retrieved
today is not treated as a historically known sentiment signal. Footprints and
Webull sentiment are diagnostic source data, not silently substituted for the
live tick window or the live news provider. Unsupported overnight footprints,
limited capital-flow history and incomplete historical quote/universe/borrow
data remain provider constraints, not fabricated observations.

The local sandbox check returned five capital-flow records and one rating
record. Footprints returned `UNAUTHORIZED`; news/corporate-action requests were
unavailable through that connection. These statuses do not claim that another
entitlement or provider could never supply the data.

To connect properly dated external archives without changing bot code:

```bash
.venv/bin/python -m god_help_tradebot.historical_inputs --import-file verified-inputs.json
```

The JSON object requires `symbol`, `kind`, `retrieved_at`, `source`, and `records`.
Supported kinds: `news`, `capital_flow`, `analysts`, `orderflow`, `quotes`,
`corporate_actions`, `borrow`, and `universe`. Records need explicit aware
`available_at`/`asof` timestamps for historical use; absent timestamps default
conservatively to retrieval time. News also needs `publish_time`; historical
sentiment needs its own `sentiment_asof`. Quotes need actual bid/ask/depth,
borrow needs a verified boolean, and actions need `effective_at` and a verified
split ratio or dividend amount. The importer does not certify external data
quality or automatically mark a universe/manifest complete.

These integrations preserve all promotion gates. Complete historical execution
and universe evidence still cannot be inferred merely from a price chart.

## Webull Historical Collection

With research enabled, the bot now collects Webull historical bars for observed
tickers. It seeds up to 20 observed symbols at a time, keeps at most 200
symbol/interval series, and fetches one page per minute only when no position
or pending order needs management. Minute and daily series share the same
request cooldown. It does not place orders or purchase subscriptions.

The collector targets at most 180 days for minute bars and five years for daily
bars, matching Webull's limits. These are not promises that every symbol has
that much available history. Expired minute cursors stop rather than retrying
requests outside the rolling limit. The pager
uses capped, end-bounded pages and moves backward until the target, an empty
older page, or a no-progress/permission boundary. The coverage report records
the oldest data actually returned. Each request is capped at 1,200 bars. The
configured sandbox rejected explicit start/end ranges with `ILLEGAL_PARAMETER`
but accepted end-only paging; that verified request shape is used. Daily
requests omit intraday session filters; intraday requests use PRE/RTH/ATH/OVN.

Daily bars are forward-adjusted and remain broad price context; they are never
substituted for intraday executable bid/ask data. Collected M5 bars are likewise
price history, not historical orderflow, borrow availability or a delisted
universe. `research/webull/price-context.json` provides observed close-price
drawdown and bar-range diagnostics, explicitly NOT a full strategy backtest.

State, cursors and deterministic pages persist under `research/webull/`.
`coverage.json` reports gaps and per-series status. Permission errors stop a
series without buying a subscription; 429 errors wait at least five minutes.
A 512 MB raw-bar storage cap stops further collection rather than filling
the VPS disk. Current-ticker coverage has survivorship bias and cannot certify
historical universe completeness.

Bounded read-only collection with an explicit symbol:

```bash
.venv/bin/python -m god_help_tradebot.webull_history --symbols AAPL --timespan M5
.venv/bin/python -m god_help_tradebot.webull_history --symbols AAPL --timespan D
```

Repeat after the cooldown to resume the saved cursor. `--retry-blocked` retries
blocked series after access problems have been resolved; it does not subscribe
to data. Existing sandbox App Key/Secret and OpenAPI market-data entitlements
are required. App market-data subscriptions are not necessarily OpenAPI access.
Never paste raw SDK logs or credentials when sharing collection results.

A fully verified dataset can now declare `coverage_mode: maximum_available`,
`available_window_verified: true`, and exact `available_start`/`available_end`
dates in its research manifest. This allows a shorter verified history with
at least 90 trading dates. It does NOT lower the approved training, validation,
holdout or paired shadow trade-count gates. Historical signal, executable-quote,
borrow and universe requirements still apply. The raw Webull bar collector does
not manufacture those missing inputs, so bars alone cannot trigger promotion.

Official reference: https://developer.webull.com/apis/docs/reference/historical-bars

## What you need

- A small VPS (Ubuntu 22.04+). ~$4–6/month from DigitalOcean, Linode/Akamai,
  Vultr, Hetzner, or a free/cheap tier elsewhere. 1 GB RAM is plenty.
- Your Webull sandbox App Key / App Secret and the exact sandbox account ID. Shorting requires a verified sandbox margin account.
- Your Alpha Vantage API key (optional but recommended for news).

## 1. Create the server

Create an Ubuntu VPS and note its public IP. (If your Webull app uses an IP
whitelist, add this IP under API Management.)

## 2. Connect and install

```bash
ssh root@YOUR_SERVER_IP
apt update && apt install -y python3 python3-pip python3-venv git
```

## 3. Get the code

```bash
git clone https://github.com/KoGit489/God_Help_TradeBot.git
cd God_Help_TradeBot
git checkout main
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install .
```

## 4. Set credentials (environment variables)

```bash
export WEBULL_API_KEY="your_sandbox_app_key"
export WEBULL_API_SECRET="your_sandbox_app_secret"
export WEBULL_ACCOUNT_ID="your_individual_cash_account_id"
export WEBULL_ACCOUNT_SUFFIX="M22A"                  # optional guard, see below
export ALPHAVANTAGE_API_KEY="your_alpha_vantage_key"   # optional
```

To make them survive reboots, add the same lines to `~/.bashrc` (or use a
systemd `Environment=` file — see below).

### Pin the bot to one account (`WEBULL_ACCOUNT_SUFFIX`)

`WEBULL_ACCOUNT_SUFFIX` is optional. When set, the bot only runs against an
account whose `account_id` **or** `account_number` ends with that text
(case-insensitive). If `WEBULL_ACCOUNT_ID` is also set it must match; if it is
not set, the bot picks the single account that matches. A mismatch (or zero or
several matches) stops startup with a clear error instead of trading on the
wrong account.

Check what the credentials see before turning the guard on. This is read-only,
places no orders, and prints only the last four characters of each account:

```bash
.venv/bin/god-help-tradebot --check-account
```

At startup the log also records `[account_ready]` (masked account, type, required
suffix) and `[account_buying_power]` (live buying power after the protected
half-profit reserve). Buying power is re-read from Webull before every scan and every
follow-up order chunk; it is never cached.

## 5. Run it

```bash
source .venv/bin/activate
god-help-tradebot
# or: python -m god_help_tradebot
```

Logs go to `bot.log`. Stop with `Ctrl+C`.

## 6. Keep it running after you disconnect (systemd)

Create `/etc/systemd/system/tradebot.service`:

```ini
[Unit]
Description=God Help TradeBot
After=network.target

[Service]
Type=simple
WorkingDirectory=/root/God_Help_TradeBot
Environment=WEBULL_API_KEY=your_sandbox_app_key
Environment=WEBULL_API_SECRET=your_sandbox_app_secret
Environment=WEBULL_ACCOUNT_ID=your_individual_cash_account_id
Environment=WEBULL_ACCOUNT_SUFFIX=M22A
Environment=ALPHAVANTAGE_API_KEY=your_alpha_vantage_key
ExecStart=/root/God_Help_TradeBot/.venv/bin/god-help-tradebot
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
```

Then:

```bash
systemctl daemon-reload
systemctl enable --now tradebot
journalctl -u tradebot -f     # watch logs live
```

### Safe updates and fresh operational logs

For an existing VPS already running the 04:00-20:00 release, use the pinned
updater for a routine deployment. **Check the Webull sandbox directly for
positions and working orders first**, and run outside the trading window.
Replace `FULL_COMMIT` with the full tested hash from local `main`:

```bash
(
  set -euo pipefail
  cd /root/God_Help_TradeBot
  rev=FULL_COMMIT
  git fetch origin main
  test "$(git rev-parse origin/main)" = "$rev"
  git show "${rev}:scripts/deploy-vps.sh" | bash -s -- "$rev"
)
```

The [updater](./scripts/deploy-vps.sh) builds the pinned wheel before stopping
the service, checks for active or unresolved ledger state, backs up the ledger
and configuration, fast-forwards local `main`, and installs that exact wheel.
It preserves logs, recordings, reviews and research. Startup is checked against
the new systemd invocation, not old logs. If a step after stopping fails, inspect
the service and the printed backup path before restarting; readiness is not
assumed. This is not a first-time installer or a broker flatness check.

To deploy during a trading session (04:00-20:00, or the 20:00-04:00 overnight
session once this release is installed), for example for an urgent fix,
prefix the updater with `TRADEBOT_DEPLOY_WHEN_FLAT=1`:
`git show "${rev}:scripts/deploy-vps.sh" | TRADEBOT_DEPLOY_WHEN_FLAT=1 bash -s -- "$rev"`.
It still refuses unless the ledger has no active position, order, allocation,
pause or uncertain submission, and it re-checks after stopping the service (an
entry placed meanwhile restarts the old service and aborts). The bot resumes
from its saved state with today's entry allowance intact.

**Optional log reset only** (not part of a routine deployment):

Stop the service before replacing installed code or rotating files. Back up
the account ledger, exit plans, configuration and learning state first.
Never delete `equity_performance.json`, `bot_state.json`, `study_state.json`,
recorded `data/`, or `research/` to clear logs. Unknown orders, a reconciliation
pause or an overdue position must be resolved rather than hidden by a reset.

On the VPS, after pushing the tested commit to GitHub:

```bash
set -e
cd /root/God_Help_TradeBot
git fetch origin main
git merge --ff-only origin/main
systemctl stop tradebot
umask 077
backup="/root/tradebot-backups/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$backup"
for f in equity_performance.json bot_state.json study_state.json bot_config.json; do
  if [ -f "$f" ]; then cp -p -- "$f" "$backup/"; fi
done
.venv/bin/python -m pip install .
# Clear only known operational log files and their rotations, after backing up.
find . -maxdepth 1 -type f \( -name 'bot.log' -o -name 'bot.log.[0-9]*' \
  -o -name 'trade_accuracy.log' -o -name 'trade_accuracy.log.[0-9]*' \
  -o -name 'main_peak.log' -o -name 'main_peak.log.[0-9]*' \
  -o -name 'fallback_peak.log' -o -name 'fallback_peak.log.[0-9]*' \
  -o -name 'top_mover.log' -o -name 'top_mover.log.[0-9]*' \
  -o -name 'top3_mover.log' -o -name 'top3_mover.log.[0-9]*' \
  -o -name 'webull_data_sdk.log*' -o -name 'webull_trade_sdk.log*' \) \
  -exec cp -p -- {} "$backup/" \; -exec truncate -s 0 -- {} \;
if [ -f research/worker.log ]; then
  cp -p research/worker.log "$backup/research-worker.log"
  truncate -s 0 research/worker.log
fi
systemctl start tradebot
sleep 5
systemctl show tradebot --no-pager -p ActiveState -p MainPID -p NRestarts
invocation="$(systemctl show tradebot --no-pager -p InvocationID --value)"
journalctl --no-pager "_SYSTEMD_INVOCATION_ID=$invocation"
```

Review the fresh startup lines for `account_ready`, `daily_peak_mode`,
`account_buying_power` and any errors. Do not print the service environment:
it contains credentials. Systemd's journal is shared with other services;
do **not** use a global journal vacuum to clear only bot logs. The invocation
filter above shows just the fresh run without deleting unrelated history.
Starting the service before 04:00 on November 30, 2026 arms it for that morning;
it scans when the window opens, but entries and fills still require valid data,
eligibility and strategy gates.

## Safety notes

### Actual five-trade review

`trade_review_enabled=true` (default) maintains `equity_performance.json` for the
configured sandbox API account. This is separate from recorded-day replay study.
It records executed entry/exit prices and quantities, gross realized P&L, outcomes,
pending client order IDs, and review history. Source quote prices are not stored
in this ledger. Existing journal logs are not imported as historical trades.

Each new batch of five completed trades must contain at least four positive-P&L
winners. Flat trades count as non-winners; no-trade days do not count, and split
or partial exits count as one trade only after matching exits and broker flatness
are confirmed. Pending orders and cumulative fill checkpoints survive restarts.
Unrelated remote orders still block startup; an account mismatch or corrupt ledger
requires manual reconciliation. A crash before an acknowledged order ID is saved
can still require manual order reconciliation; do not bypass that interlock.

If a completed order-detail response lacks a price, the broker checks the
U.S.-supported order-history endpoint at most once every five minutes. It only
accepts a positive `filled_price` from an exact client-order-ID, symbol, side,
and filled-quantity match. New entries remain paused until tracked fills are
recorded, trades finalize, and the account is flat with no tracked orders.
Unmatched or unavailable history never clears the pause.

Below 4/5, the policy tightens relative-volume quorum, available signal count,
entry spread, and confirmation-score gates with bounded steps. The changes take
effect in the running loop and persist across restarts; fallback volume gates
tighten too, while price priority and inverse execution remain. At all tightening
limits, another missed target pauses new entries, not management of existing
positions. Missing execution prices or disappearing positions without matching
fills also require manual reconciliation; they are not invented as wins/losses.

Keep and back up the ledger across updates. Do not delete it when resetting the
paper account or changing account IDs; reconcile/archive it deliberately first.
The automatic replay study is disabled while actual-trade review is enabled;
recordings remain available for manual analysis. Five trades are a very small
sample. Tightening is a heuristic policy, not verified improvement or a guarantee
of 80% wins, profitability, or durability across future market regimes. Fees and
borrow costs are not included in the ledger's gross P&L.

### Fallback five-trade review

New long and short fallback entries are tagged at order tracking and counted
only once their fills reconcile and the position is flat. Previously untagged
trades are not guessed or imported. `fallback_trade_completed` logs each
trade's gross realized P&L. `fallback_performance_review` logs each group of
five fallback trades, the number of winners, batch and cumulative fallback
P&L through that batch, and the current tightening level. A 4/5 batch can
still lose money, so check both figures.

A score below 4/5 raises the fallback screening level by one, up to four.
Each level adds 0.25 to the fallback relative-volume minimum and reduces the
snapshot spread cap by 0.5 percentage points. Good batches retain the current
level. This review changes only fallback screening and does not itself pause
entries. Fallback trades still count toward the separate all-trades review.
History and tightening survive restarts and upgrades as long as the account's
`equity_performance.json` is retained and backed up. These tighter filters are
a heuristic, not evidence that future trades will be more accurate.

### Five-session take-profit review

The equity ledger also records one result per observed regular U.S. trading
session, finalized after the close and after tracked fills reconcile. A hit is
at least one completed long or short trade recorded that session with a gross
realized return of 30% or more on entry notional. A short's profit is its entry
proceeds minus the cost to cover. Prior long-only misses are corrected when
the ledger has qualifying short fills. An observed no-trade session is a miss;
unobserved sessions are not invented. Existing verified fills seed their close
dates. A 2.52% win therefore earns a session slot, not a 30% hit. Market-wide
gainers and unrealized price moves are not credited as bot results.

`[take_profit_session]` logs each day and `[take_profit_review]` logs each
non-overlapping five-session review. After any review below four hits, the
ledger persistently prefers eligible pre-pop long setups over momentum longs
when account-price priority is active, retaining price order within each
profile. Short slots, fallback, confirmation rules, win-review gates,
position sizing and exits are unchanged. This is a ranking heuristic, not
evidence of an edge. Do not retune the strategy from five observations alone.

Ticker news confirmation uses timestamped coverage available in the prior 72
hours at fetch time. Sparse coverage pulls both bullish and bearish sentiment
toward neutral. The daily cache remains in place to limit requests, so it is
not a real-time catalyst feed. A move from the prior close may already have
happened before the open; neither the headline nor the gap certifies a
tradable 30% move after entry, especially around halts and fixed-price deals.

When Webull ranking rows include `open` and `pre_close`, the explosive-move
score separates the opening gap from the move since the open. Directional
follow-through gets more weight, strong relative volume supports it, and a
move against the proposed direction can offset gap credit. Both longs and
shorts use this calculation without extra API calls. Missing opening fields
retain the original score. The result affects momentum and bearish profile
scores, not price priority, entry gates or risk limits. New recordings retain
the inputs for replay; older files still load but lack the signal. Measure
outcomes on later sessions before relying on this heuristic.

### Scanner recovery

Equity discovery refreshes once per 60 seconds and starts at most four
100-symbol quote batches per pass. Each batch gets at most one retry after
unsupported symbols named by Webull are removed from the current process cache,
so quote enrichment is capped at eight snapshot requests per pass. Additional
invalid symbols wait for a later pass. HTTP 429 stops further quote/screener
requests for that cycle and backs off for 300 seconds; it does not count toward
the fatal consecutive-error halt. Other errors still use the normal halt/restart
guard. `entry_blocked` events include a concise rejection reason.

### Account-price-priority mode

Set `account_price_priority` to `true` in `bot_config.json` to ignore the legacy
`min_symbol_price` / `max_symbol_price` interval and fixed dollar-risk/value caps.
Normal candidates are ranked by descending stock price, then screen score, while
retaining confirmation, trend, spread, volume, timing, and recovery gates. The
bounded discovery scanner is not an exhaustive scan of every US stock.

The bot reports buying power at startup as `[account_buying_power]`, refreshes
it before each new candidate scan and selection, and again before entry. It
uses 98% for legacy market-order sizing, rounds down to whole shares, and retains the 199,999
share limit. Long sizing uses the latest ask; short sizing uses the latest bid.
Missing or nonpositive buying power blocks entries, with no fixed-budget fallback.
Zero buying power is preserved; account equity is never substituted for missing
buying power. Cash balance is used only when the buying-power field is absent,
which is the normal Webull sandbox response.
Missing funds block entry scans without disabling existing-position exit management.
Whole shares, the share cap, market-price changes, and broker margin rules can
leave funds unused or cause rejection. Webull's day and overnight margin buying
power include leverage and are not used. Full-budget sizing is highly concentrated.
The installed command's full-allocation mode instead continues with follow-up
chunks and a limit-order remainder, as described above.

Fallback retains its existing relaxed filters and first-hour/tape protections.
With `paradox_fallback` enabled, the weakest eligible screen score takes
priority across bullish and bearish reads, with higher price breaking equal
scores in account-price-priority mode. Bullish fallback reads are shorted;
bearish fallback reads are bought. Without Paradox, account-price-priority
fallback still ranks highest affordable price first. Weakest score is a heuristic,
not a measured probability of loss. Buying-power eligibility is not proof that
a particular stock is borrowable or its short margin requirement is satisfied.

To enable shorts, set `allow_shorts` to `true` and set `WEBULL_ACCOUNT_ID` in the
service environment to the exact sandbox margin account ID returned by OpenAPI.
Startup requires a matching account with `account_type=MARGIN`; an unknown type
or cash account blocks startup. No automatic account switching is performed.
Confirm the sandbox account has no positions or working orders before changing
accounts; preserve and reconcile local recovery state instead of deleting it.
Live order submission remains disabled.

- Penny-stock entries require valid live bid/ask prices and a spread within the
  configured limit, but no longer require displayed bid/ask sizes. This can
  increase entry attempts when size fields are absent; it does not guarantee a
  sandbox fill, and market orders can slip or remain unfilled.
- `exit_liquidity_wait` means an existing exit is still pending without usable
  quote size. The bot does not repeatedly cancel and replace it without usable
  size. `cancel_pending` means replacement is blocked awaiting server
  confirmation. Neither event means the position is flat.
- The exchange calendar includes standard weekday holidays, Good Friday,
  Thanksgiving, Christmas, Juneteenth, and known early-close rules. Verified
  NYSE/Nasdaq closure headlines refresh once hourly and persist exact-date
  overrides to `exchange_calendar.json`; ambiguous, undated, or unofficial news
  is ignored. Verified early-close notices persist the exact close time; the
  bot submits EOD flatten at close minus one minute (for example, 12:59 p.m.
  for a 1:00 p.m. close or 1:59 p.m. for a 2:00 p.m. close).
- Legacy mode (peak mode disabled; the installed command uses the trading-period
  rules above). Entry cutoff (one minute before close) and CORE market close are separate.
  All monitor entries, take-profits, stops, flatten orders, and exit retries
  use MARKET/CORE. They pause outside regular hours; no NIGHT limit-order
  fallback is submitted. An unfinished EOD liquidation request persists and
  resumes at the next regular open, including after a restart; existing exit
  fills are logged before normal candidate scanning resumes. A new entry starts
  only after broker positions confirm flat and existing account buying-power,
  price-priority, spread, confirmation, and sizing rules pass again.
  Missing
  liquidity can still leave overnight exposure. A fatal loop halt exits nonzero
  so the unit's `Restart=on-failure` policy can act; this does not guarantee
  execution. Startup now queries server-side open orders and refuses to start
  if any exist or their response cannot be verified. Resolve those orders
  explicitly before restarting; the bot does not silently cancel them.

### Resetting the sandbox

1. Keep `tradebot` stopped while resetting. Webull support confirmed that this
  deployment's API test account is linked to its app paper-trading account.
  Select that linked account, never a live brokerage account.
2. Use the linked paper-trading account's Reset Account / Reset Assets control.
  Do not assume the same linkage for another account: verify it with Webull.
  Do not use Reset Key: it rotates credentials, not account assets.
3. After reset, query positions AND server-side open orders. Confirm both are
  empty and verify the starting cash before resuming the service.
4. Only then archive old local `data/`, `study_state.json`, and `bot_state.json`
  before starting a fresh study. Deleting those files never resets Webull.
5. Support recommends AAPL/TSLA/SPY for order-flow checks. They may exceed the
  strategy's price ceiling; use a separate sandbox test rather than relaxing
  strategy filters. Local paper replays do not prove sandbox execution quality.

- The bot only ever talks to `api.sandbox.webull.com` — simulated money.
- Never commit `.env` or real keys. On the server, prefer systemd `Environment=`
  or a locked-down `.env` (`chmod 600 .env`).
- First cloud run: watch `journalctl -u tradebot -f` for the first entry.

### Preactivation review

- The strategy retains the configured $1-$20 default price interval, pre-pop
  priority, momentum chase cap (+20% default), normal confirmation gates,
  and opposite-direction weakest-score fallback after the first hour.
  Pending second confirmations and unexamined budget-overflow candidates do
  not count as rejected signals and cannot trigger the paradox fallback.
- The weakest screen score is a heuristic, not a calibrated probability of
  failure. Neither paradox selection nor historical winning days prove an edge.
- TP/SL remain 30%/10% by default, anchored to confirmed entry fills. EOD
  flatten starts one minute before exchange close; this is a submission time,
  not a guarantee of liquidation before the bell.
- Short direction survives saved-state recovery. Cancellation must be
  confirmed before replacement; a fill racing cancellation blocks replacement.
- Study results are simulated replays, not the actual account's daily P&L.
  Replays omit live news/confirmation and do not reproduce the sandbox matching
  engine. Fixed-date comparisons, earlier-win protection and bounded nudges
  reduce some fitting risks but do not prevent overfitting. For the initial
  monitored sessions, recommend explicitly setting `study_auto_improve` to
  `false`; recording and reports remain available without promoting changes.
- Observe `quote_rejected`, `spread_rejected`, `exit_liquidity_wait`, and
  `cancel_pending` logs when reviewing paper runs. Do not treat entries submitted
  without displayed size as proof of available execution liquidity.

### Market-only execution and scan capacity

- The monitor submits market orders rather than patient limit entries. Market
  orders cross the spread and may slip or remain unfilled when executable
  depth is absent. Existing spread, depth, sizing and direction gates remain.
  The broker and paper simulator still support other order types for isolated
  API testing, but the running strategy does not submit them.
- Legacy `entry_limit_spread_fraction` and `entry_chase_polls` settings are
  accepted for configuration compatibility but do not alter market-only entries.
- SDK 3.0.2 documents 200 non-paginated rows per screener ranking. Discovery
  uses daily/3-minute/5-minute gainers and losers plus relative-volume, volume,
  turnover, turnover-rate and amplitude activity lists. With shorts enabled,
  that is up to 2,200 raw rows (2,600 pre-market and after-hours, which add the
  live session's Top Gainers and Top Losers), not guaranteed unique stocks.
  `screener_list_limit` defaults to 200; an existing lower override still applies.
- Symbols are deduplicated and price-filtered before quote enrichment. A pass
  starts up to four 100-symbol batches and makes at most one invalid-symbol
  retry per batch (eight quote requests maximum). The offset rotates through
  larger eligible pools; discovery refreshes no more often than every 60
  seconds. Rate limits remain possible because screeners, confirmations, exits,
  and other clients sharing the app key also consume API capacity; monitor
  `[rate_limit_backoff]` events rather than raising scan volume preemptively.
- `[scan_summary]` reports observed unique, price-eligible and quote-enriched
  counts. Actual coverage depends on API responses, entitlements, overlap and
  failed batches. The confirmation budget remains five per cycle by default.
  This is a bounded scan expansion, not a measured hardware maximum or a
  claim to scan every US listing. Follow live counts and 429s before raising
  resource use further.
