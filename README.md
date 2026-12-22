# God_Help_TradeBot

Private workspace for a Webull trading bot; test and validate before live trading.

## Current status

The sandbox strategy (`dual-session-v4`) seeks one paper trade every trading day in the
**regular session** (holidays and early closes come from the exchange calendar).

- **The main scan starts at 09:00 ET and ranks longs and shorts together.** Bullish
  momentum and pre-pop compete with bearish momentum and fades. Both directions require
  the same evidence of movement. The median range over three to five prior regular sessions
  must be at least **25%** of the open. Today's premarket range must be at least **30%**
  of its low. Only completed Webull M5 bars through the decision, up to 09:30, count.
  Invalid or missing evidence disqualifies the main pick.
- **How the bot ranks main candidates.** Among qualifying setups, the bot favors
  stronger signals with room beyond both range thresholds, directional strength
  relative to the market and lower estimated trading costs. For equal scores,
  it favors candidates whose movement from the open and relative strength
  support keeping a gain. Both scores use information available before entry.
  Neither score is a probability of reaching the target.
- **Remaining movement.** Every main contender, even a sole candidate, gets
  a directional check before confirmation. If it has consumed the smaller of
  its two measured ranges and moved at least 30% in the trade direction from
  both the relevant extreme (scaled by the scan price) and the prior close,
  the bot waits for another scan unless consecutive observations confirm
  acceleration. The regular fallback window still opens on schedule.
  [Decision checks and replay evidence](SELECTION_DIAGNOSTICS.md#directional-quality-and-replay)
  describes how to verify decisions, exclusions and simulated exits.
- **Historical price study.** The original 173-ticker archive had just 5 targets
  in 17 qualifying gap-ups and 0 in 6 qualifying gap-downs. For the expanded sample,
  see `research/webull/backfill-study.json` and the `historical_prices` section of
  both research reports. The same movement thresholds apply to both directions.
  The frozen sample alternates first-observed bullish and bearish names across
  observation dates. Each qualifying opening gap sets the direction for that day.
  Counts are symbol-days, so a ticker can appear on several days and on either side.
  Compare complete paths, new tickers, calendar quarters, sessions after the ticker
  first appeared and the separate follow-up after the list was frozen.
  A same-bar tie counts as a stop. The last candle overlaps the closing exit and
  is excluded. Coverage below 60/77 of expected prints is excluded. Gaps can hide touches.
  The sample includes dates before discovery. Gap direction misses fades and reversals.
  A target touch from the open says nothing about signal ranking, availability of
  shares to short, fills or costs. These percentages cannot approve a strategy.
  See [the collection and audit commands](DEPLOY.md#expanded-price-history).
- **Opening main entries run from 09:30 to before 09:33 ET.** Both tiers use CORE MARKET orders and target 100% of
  the account's available buying power in whole shares (never a ticker it cannot afford),
  with headroom for a market fill above the quote. No order is sent premarket.
  At **09:30 ET** the bot rechecks its recent confirmed pick against fresh CORE depth,
  tape and buying power without waiting for another full scan.
  Only a definite entry share-limit rejection extends that ticker and side's reduced chunks
  to **before 09:35:00**. New main selections stop at 09:33. The bot checks for fills every 2.5
  seconds or sooner on an order event, and requires reconciled fills and working
  brackets on earlier fills before adding shares. At cutoff it requests cancellation
  of outstanding entries and manages any fills. An unfilled main opportunity leaves the
  later fallback window available. Neither the exact submission
  second nor the fill time, price or full investment is guaranteed.
  Start at up to **199,999 shares** per order. A definite per-order share-limit rejection
  halves the actual request (199,999 to 99,999 to 49,999, up to six reductions per entry).
  Each attempt checks the clock, fresh depth, buying power with market-order headroom,
  and the original budget less priced fills. The campaign remembers smaller limits
  across restarts. A small remainder or a protective-order reduction alone does not extend
  entry time. Timeouts and uncertain submissions are never retried automatically.
  Both tiers step below a matching working bracket-leg size to avoid duplicate orders.
  Main and fallback size long and short orders from buying power, independently
  of the shares displayed at the best price. Each order needs a fresh two-sided
  quote. A large market request can fill partly or at multiple prices. Replay
  fills use only available book sizes and cannot assume a full fill.
  The next order waits for completed fills, matching positions, protective
  orders and an updated quote. The bot stops adding at an exit price or the
  entry deadline. The 100% budget stays fixed. A 2% market-order buffer on
  available buying power, whole shares or broker constraints can leave cash unused.
  Compare `entry_order_accepted` with `entry_filled` and the final `allocation_summary`.
- **Main exits: a broker-held bracket on every filled chunk.** As each main chunk fills, the
  bot places a CORE GTC **+30% take-profit LIMIT** and a **10% stop-loss STOP-MARKET** for
  exactly that chunk's shares. Long SELL orders use 130% and 90% of average fill, rounded
  up to the tick. Short BUY OCO orders use 70% and 110%, rounded down. Unverified short
  holdings or shares already reserved for covers block a new pair. Orders keep their
  original prices. The first fill starts cancellation of the other legs and the bot
  closes any residual position at market after reconciliation. In either direction,
  one target or stop closes the whole position (`broker_target_fill` / `broker_stop_fill`).
  If Webull refuses the pair, that chunk degrades to a plain GTC stop-loss while the bot
  stops adding shares and watches that chunk's +30% target itself (`bracket_degraded`).
  A definite HTTP 429 pauses placements. The same order owner keeps monitoring prices
  and fills, remembers an exit signal even if the price recovers, then reconciles open
  orders before retrying. A `protection_gap` warning means coverage is unconfirmed.
  An uncertain bracket submission stops every new order
  (`order_submission_uncertain`) until it is reconciled. The legs stay at the broker through
  a bot outage. A long's protective SELL legs appear right after its fills; they are not
  immediate market sells.
- **Daily fallback.** While flat, the bot records regular-session observations from
  09:30 ET. At 09:45 it compares confirmed reversals, modest continuations and
  opening-range breaks in both directions. It uses observed price changes, volume
  acceleration, a sampled volume-weighted price, relative strength when available
  and the cost and depth of up to three fresh executable books. The pattern and
  volume requirements ease from 10:30 until 11:00. Ranking favors room for a
  4% move, directional volume, sustained movement and smaller adverse moves
  relative to the 2% stop. Time remaining limits the credit for recent momentum.
  Within a point on the target score, a second score favors holding a gain
  through the close. Fresh quotes update the ranking for price drift, costs
  and how much of the budget the visible book could cover.
  Estimated room for a 4% move can change which names get book checks and
  the ordering of tradable books. It cannot eliminate a fallback candidate.
  Confirmed setups lose eligibility if the entire book crosses back through their
  price boundary. Validation repeats at submission and on later chunks, even after a restart.
  The mandatory participation choice has no pattern requirement.
  From 11:00, if still flat, the bot keeps trying eligible names every cycle,
  including a participation choice when no pattern qualifies. A neutral tie
  prefers long. There is no confidence veto or position discount at this stage.
  A missing book, a halt, unavailable borrowing or buying power, an unreconciled
  order, an outage or the closing deadline can still prevent a fill. The first
  filled campaign uses the day's only trade slot.
- **Fallback protection.** The same broker pairing, failure handling and recovery
  rules apply with a **+4% target and a 2% stop**. Each long chunk uses 104% and
  98% of its actual basis. Short covers use 96% and 102%. Tick rounding applies.
  The bot cancels remaining legs and closes residual shares on the first exit fill.
  These thresholds are price triggers. Spreads, slippage, gaps and fees can make
  a realized loss larger than the stated stop.
- **MARKET exits.** A bot-initiated exit (the closing minute, the software target after a
  refused pair, failed protection, recovery) cancels the working legs first and then sends a
  CORE MARKET order, re-sent after `exit_chase_polls` polls while unfilled. There is no peak
  study and no trailing stop.
- **Closing-minute exit (both tiers).** Anything still open in the last minute of the regular
  session (15:59 ET; 12:59 on a 13:00 early close, from the exchange calendar) is closed: the
  bot cancels any working legs and sells (or covers) at MARKET, logged as
  `eod_flatten ... reason=closing_minute`. If the bot was down through the close, the bot
  attempts to exit any remaining position at the next open. GTC protection cannot
  guarantee a particular execution price.
- **$1-$20 entry band, inclusive, on both tiers.** At submission the bid, ask and last
  must still be in band. Buying power is refreshed before scanning, selection and submission:
  with $12 available, for example, the ask must be at most $11.76 for one whole share
  after 2% market-order headroom. It tries the best eligible affordable pick rather than
  the cheapest ticker; it never dips below $1 to force a trade. A market fill can slip
  outside the quoted band. The price band never blocks protective exits.
- **Main checks direction and volume.** Momentum beyond the usual 20% limit must
  continue from the observed open in the top quarter of the range for a long, or the
  bottom quarter for a short. Both receive the same 0.05 continuation preference.
  The bot skips reads moving against the observed open and rechecks for reversals
  on the execution book. Fades need elevated relative volume. Confirmation requires
  a score above neutral and the configured signal quorum. Only explicit bearish
  analyst recommendations count toward the sell share. Holds stay in the denominator.
  **Both tiers have no hard bid-ask spread ceiling.** Reviews cannot restore one.
  Both rankings account for crossing costs. Wide spreads can consume the
  stop distance immediately, especially with the smaller fallback bracket.
  Market orders and stops can slip further. The inverse fallback is research only.
- **Two additional selection inputs.** Completed five-minute bars provide
  same-time-of-day relative volume and price strength relative to the mean SPY/QQQ
  return over the same window. Each contributes at most +/-0.05 to ranking. Missing,
  incomplete or stale data is reported rather than invented. These are hypotheses to
  evaluate, not proven improvements in returns.
- **Exit reconciliation.** A trigger requests an exit; it does not mean a fill. If a leg
  cancellation is in progress, the bot polls it, accounts for racing fills and retries the
  remaining position. `exit_delayed` is a journal warning after 30 seconds, not a guarantee.
- **Four review logs.** `win_rate.log` grades all trades. `top_mover.log` and
  `top3_mover.log` grade main picks against the final eligible Webull lists.
  `fallback.log` grades five distinct fallback sessions at a time and requires
  four net wins plus positive average net profit, including a modeled $0.005
  per share per leg. A missed fallback batch raises the weight on liquidity and
  execution cost without reducing allocation or disabling participation.
  Each settled trade gets a diagnosis. Main loss adjustments require at least
  two net non-winners in five separate main sessions, with at most one bounded
  adjustment per batch. A single loss cannot rewrite the entry thresholds.
- **Additional studies.** The scanner can request two groups of 20 tickers per
  premarket scan and one group of 20 during regular trading. It rotates both
  directions, reuses same-day range evidence and rejects malformed series.
  The main study measures 88 price, volume and context features and ten directional
  setups, including pre-pop and pre-drop. It reports missing paths, missed targets,
  redundant inputs, market conditions and chronological calibration. Sparse features
  cannot cast extra votes. The main movement thresholds stay fixed.
  The fallback study records the first three distinct contenders overall and
  by direction when available. It compares the first strategy leaders, delayed
  entries, alternate exits and the old inverse read. A later winner cannot fill
  an empty slot in the original ranking. A separate market-data client continues
  sampling after an actual entry until 11:05 ET. Its observations, stored under
  `data/fallback/`, have no order authority. Inspect `parallel_research.main_research`
  and `parallel_research.fallback_research` in both reports. Neither simulated nor
  reconstructed outcomes can count toward promotions or daily reviews.
- **Review epoch (`dual-session-v4`).** The first startup archives earlier reviews,
  adaptive levels and the active execution refinement, then starts four fresh
  batches. This keeps the old 3% fallback target out of the new results. All
  trades, fills and raw data remain intact. The release retains the log files.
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
- **Strategy Lab (joint selection/execution evidence).** The research worker
  (`execution_lab`) replays the bot's own recorded quotes through the real order logic for
  both entry cutoffs, the reach gate, the main bracket (+30% take-profit and 10% stop-loss per
  filled chunk) and fallback bracket (+4% target and 2% stop) with the closing-minute market exit, continuously
  across days. It reports trades split into main and fallback, how many main trades reached
  the +30% target (`target_exits` / `target_rate`) and how many stopped out, P&L, drawdown,
  the same-session exit rate and nine stress scenarios covering wider spreads, slippage, partial
  fills, rejected orders, outages without borrow, refused stops, a **refused
  take-profit/stop-loss pair** (the bot must degrade to a plain stop plus the software
  target), two consecutive bracket throttles, a modeled 4,999-share order cap and thin entry books.
  One stress uses 10 times the simulated starting capital and a 99,999-share cap on the
  same observed depth so that large orders can actually encounter the sizing rule.
  The Lab reports simulated results and never publishes parameters. Both brackets,
  the range thresholds and the closing-minute exit are fixed. Prior lab
  reports are archived on a policy change. The report includes all four logger scores
  and the joint experiment's status, training search, significance and shadow progress.
  The replay may settle an outstanding market exit using fresh unused depth on the last
  observed book. Stale or insufficient depth can leave it unresolved. A target trigger
  counts separately from a whole-position gross return of +30% before fees
  (`realized_targets` / `realized_target_rate`). Slippage and other chunks can change the
  realized return. Recorded quotes cannot establish intrapoll execution order.
- **Target and closing outcomes.** Both reports separate a target trigger from
  the gross return on the entire position. Among eligible training results,
  the search ranks the main +30% hit rate first, then the fallback +4% hit rate.
  It breaks ties by the share of misses closed for a net gain in the closing
  minute, then the average fraction of each target retained across all misses,
  then net profit. Stops and losing closes earn zero credit toward the closing
  measures. A profitable close cannot turn a miss into a target hit.
- **Automatic paper ranking promotions.** Both main and fallback can move
  between rankings A through I. Each challenger competes on one tier while
  the other tier and execution settings stay fixed. A can win its position
  back. The worker selects one training winner, then requires full-size
  recorded execution, three later evaluation periods, an untouched holdout,
  nine stresses and a fresh paired shadow. The changed tier needs at least
  ten paired shadow sessions. The challenger must improve realized targets
  on different picks, preserve daily participation and pass all four logger
  requirements. A qualified change takes effect automatically while flat.
  The bot saves it across restarts and rolls back failed probation.
  See `training_search.ranking_trials`, `ranking_tier` and `ranking_evidence`.
  The separate top-three diagnostics cannot authorize a switch.
- **Learning after each result.** The ledger rebuilds `rolling_reviews` after
  each eligible settlement and each delayed mover grade. The four review logs
  show changes in overall wins, mover-list placement, top-three placement and
  fallback wins after modeled fees. Missing grades stay unknown. The reports
  separate each tier and direction, show descriptive Wilson intervals, and
  compare the last 20 sessions with the preceding 20. Each date has one vote
  per metric. These windows never vote on a promotion. The existing independent
  five-session controls still govern small operational adjustments. A single
  loss cannot rewrite the signal weights. Earlier logs and trades are retained.
- **Directional signal research (H).** `research/shadow/summary.json` contains
  `signal_learning` for main and fallback, including missing or partial rosters,
  the latest measured candidates, recurring loss patterns, and the change in
  later prediction error when an individual term is removed. Positive omission
  gain means the term helped in that comparison. Correlated terms can share
  credit. These scores describe associations and cannot establish causality.
  The 13 inputs cover remaining range, safety, persistence, retention, two
  volume measures, relative strength, extension, failed breaks, retracement,
  exhaustion and two fixed interactions. The opening test uses only completed
  premarket bars. The fallback uses the observed opening range. Missing facts
  stay unknown, including the market regime on older recordings.
  The model fits long and short candidates separately with bounded, regularized
  weights. A market regime can adjust the directional model only with sufficient
  evidence of its own. The score gives 90% weight to reaching the target before
  the stop and 10% to profitable closes on misses, including how close they
  came to the target. It is a ranking score, not a probability.
  Only complete prior 20-session blocks can train H. Each direction needs
  at least 40 measured dates, five names, at most 20% weight per name,
  repeated outcomes and improvement on later ten-session blocks. Poorly
  supported inputs contribute zero. A missing path excludes its directional
  roster for that day. Both backtesters reconstruct the decision from the
  original inputs and report `entry_signals` for settled replay picks. The
  paper ledger keeps the original entry explanation through partial fills.
  Neither execution traces nor the outcomes on which the model was fitted
  can stand in for independent validation. A replacement H model must extend
  the sealed history and earn another full promotion. The paired comparison
  charges for all 45 possible trials, even when some cannot run.
- **Daily directional challenger (I).** See [the research and audit guide](ADAPTIVE_RESEARCH.md).
  Both strategies keep the same entries, position budget and bracket exits.
  A separate paper challenger can begin execution testing with 20 measured
  dates per direction in exceptional cases. It still needs two-sided evidence,
  diverse names, informative contrasts, consistent later forecasts and the
  complete execution promotion process. No history import, partial path,
  auxiliary name, repeated replay, or single loss buys a validation day.
  Check `adaptive_learning` in the shadow, execution and strategy lab reports.
  The 20-date minimum gives no guarantee about qualification or profitability.
- [Historical recovery](HISTORY_RECOVERY.md) covers off-hours Webull repairs,
  dated listings, prior observations, fixed cohorts and optional licensed imports.
  See [the 55 evidence and reliability upgrades](EVIDENCE_UPGRADES.md) for the
  new coverage, timing, validation, replay and recovery checks.
- **Joint signal research.** The separate, credential-free worker tests a predeclared
  3 x 3 x 3 grid: three ranking blends, three confirmation blends and
  `exit_chase_polls` (1, 2 or 4). The default blends retain the live strategy;
  alternatives emphasize volume/flow or follow-through/news. Screening, fallback competition,
  signal quorum, double confirmation, sizing, stops and fills run through the production
  monitor, not an end-of-day winner picker. Books, confirmations, trend checks and observed
  entry size refusals are grouped by decision. Ranking uses the original discovery spread.
  The recorder preserves separate ranking, validation, submission and allocation
  books. Replaying a check never creates another fill opportunity. Both backtesters
  report `decision_audit`. The unchanged policy must reproduce each paper entry's
  symbol, direction and tier on the same poll. Differences in quantity from normalized
  capital are reported separately. Missing checks block promotion.
  A missing trend check is not a neutral tape.
  Completed historical observations seed the
  actual starting logger/adaptive state. Final lists grade outcomes, and influence later
  reviews only after their recorded capture time, never the earlier selection.
  It needs 10 eligible days with a candidate inside either decision window and a matching fresh,
  in-band CORE book. New timestamped two-sided Webull depth with whole-share sizes
  is usable without a trade print; an unverified midpoint is not. Replay models fills on the
  appropriate bid/ask side plus slippage and fees, and preserves those costs under stress.
  It requires at least 58 baseline trades (20 training, three
  folds of 10, 8 holdout), and promotes a setting only if it fills at least as many trades as
  the baseline, beats it on training and is no worse on each validation fold, holdout and stress scenario,
  with a 5 bps effect and a positive day-clustered bootstrap bound, and then improves over at least 8 more
  paired trading days after candidate selection. Different selected tickers are paired by
  market day. Every complete fallback batch needs four net wins and positive expectancy.
  Each strategy needs at least five distinct fallback sessions **per direction** across
  two or more out-of-sample periods per side. Each proposed side needs at least 80% net
  wins, positive expectancy and at least one realized +4% trade. Net win rate
  and expectancy must hold up against the baseline. Stress tests add no sessions.
  The other three targets require
  at least five observations per logger, at least 80% hits overall and 4/5 in every complete
  five-trade batch, with no loss of main-trade coverage or logger hit rates against baseline.
  Each contiguous period expands until it includes at least five baseline main trades.
  The prospective shadow requires five main trades per strategy and expires after
  60 recorded days. Each period must preserve trigger and realized +30% rates
  and exit on time. Training and shadow each need a realized +30% main trade.
  Across the three validation periods, holdout and prospective shadow, each direction
  needs at least five main trades in at least two periods for both strategies.
  Each candidate direction needs positive modeled net profit, a realized +30% trade
  and no regression in trade count or either target rate. The shadow stops at the
  first sufficient sample. Poor outcomes cannot extend it. See `main_by_side` and
  `directional_evidence` in the reports. An absent side has null rates.
  Win-rate includes both tiers; mover and Top-3 grade main only, using the live start-price grader.
  Missing final boards, starting review state, confirmation inputs or historical short-borrow
  decisions veto promotion; unknown borrow is not treated as a rejection that authorizes a different pick.
  Any replay where a held position's exit could not be followed (a quote gap
  while it was held, or a position still open when the data ends) vetoes promotion, and a candidate
  may not lower the same-session exit rate. The bot applies
  a promotion only while flat. It checks all trades during probation for losses, drawdown and
  logger regression. Confirmation requires at least eight trades, five graded main
  picks, five fallback trades and at least one realized target in each tier. After 30 trades
  without usable logger evidence it rolls back rather than declaring success. At one
  trade a day a first promotion is months away, and most runs will honestly report no change.
  The hourly `[execution_research]` log reports the tier, days, trades, replay and cache counts
  and the blocker. A global mover rank, or one measured on final board prices, is not substituted
  for a start-price rank, and backfilling an old recording is not prospective shadow evidence.
- **Parallel paper research.** In addition to the three primary comparisons,
  the bot records the first observation of each ranked ticker and direction,
  including a separate comparison group without the movement filter. A sandbox
  stream watches up to 20 tickers, alternating long and short within each tier.
  The companion simulates independent one-share paths. It cannot submit orders.
  Delayed samples, unverified borrow, data gaps and overflow remain visible.
  The two reports share a `parallel_research` section. Counts of hypothetical
  trades never increase the number of eligible days or change any of the four loggers.
  See [the research guide](DEPLOY.md#parallel-paper-research) for sandbox
  monitoring, optional historical data access and offline replay.
- **Finalist research.** Both reports now show `parallel_research.finalist_research`.
  A keeps the recorded order. B through G compare remaining movement, stop
  survival, target probability, persistence, a profitable closing exit and
  head-to-head selection. Main and fallback use separate long and short histories.
  The top-three hit count measures how often a target appeared anywhere on the
  list. Compare each method's single pick on the same completed dates.
  `main_research.opening_discovery` tracks broader searches and eight bearish
  patterns. `main_research.forward_discovery` checks subsequent sampled quotes,
  borrow and squeeze evidence. These studies run outside order selection.
  Missing forecasts remain blank until earlier independent periods provide
  evidence. The [research guide](DEPLOY.md#parallel-paper-research) explains
  the locks and how to interpret the results.
- **Additional diagnostic comparisons.** Both reports include the same `parallel_research`
  results. The main bar study freezes inputs at 09:25 ET and ranks known tickers
  separately from the retrospective archive. Matched relative volume uses fully
  observed, equal-length windows. Missed runners, stopped rallies and nonrunners
  are separate groups. Forecasts for movement, direction and stop survival train on
  earlier sessions only. The specialist comparisons cover price and volume patterns,
  news, changing book liquidity and potential squeezes with dated short interest.
  Missing evidence stays unknown. A one-share delay study requires fresh books 5, 15
  and 30 seconds after the original executable book. Fallback comparisons also replay
  independent $100,000 budgets and report capital deployed, residual cash and net
  returns by time window, separating observations after entry. No simulated candidate
  counts as a paper trade or authorizes a new signal.
- **Opening comparisons and paper outcomes.** Both reports compare the incumbent
  research ranking with a direction-neutral movement score, a sparse-history setup,
  and separate short exhaustion and support-break signals. The first three distinct
  names are tracked per ranking. Only the leader represents a hypothetical pick.
  The bot records which names reached each paper decision, whether alternate books
  arrived in time, and the best and worst sampled prices while a position was held.
  Interrupted sessions stay visible. Fixed 20-session validation windows preserve
  original inputs and display revisions separately. See the
  [field guide](DEPLOY.md#parallel-paper-research) for definitions and limits.
  The order policy and all four review histories stay unchanged.
- **Collection and retained history.** The recorder stores confirmation components and their
  observed thresholds for a bounded three-read main cohort before selection (the live check
  reuses those same-poll reports), plus a daily isolated review-state seed. After position management,
  a bounded watch follows the submitted pick and up to two other contenders with timestamped execution
  books every ten seconds through the close, even after the live trade ends. Missing or
  stale books are reported as `research_capture_gap`. This is a sampled universe, not
  every listed stock. It does not manufacture historical depth, news, short availability
  or paths for unseen candidates. Older bar-only archives cannot validate this strategy's
  sub-minute execution and cannot bypass the joint recorded-data gates. No historical
  borrow feed is supplied automatically. A priced sandbox short fill supports only the matching
  decision up to its filled quantity. Confirmed borrow denials are retained separately. Incomplete old sessions remain diagnostics.
  The history update preserves the current logger batches, account ledger and raw
  recordings. Research rebuilds affected replays when derived range evidence changes.
  The worker retains up to 365 calendar days of compacted recordings for the 180-session
  evaluation window and forward checks.
  Realized trades are never deleted.
- **Rationale, not proof of an edge.** [SoundHound after Nvidia's stake disclosure](https://finance.yahoo.com/news/nvidias-investment-soundhound-sends-shares-225213724.html)
  traded at $3.42 (+55%) after the open, below its premarket surge;
  [Summit after trial results](https://www.yahoo.com/news/summit-shares-surge-cancer-drug-113132518.html)
  closed at $19.14. Both illustrate why timestamped news and observed follow-through are
  more useful to test than simply buying yesterday's winner. Neither example was used
  as training data or as evidence that the new entry rule is profitable.
- **Logs and history are retained.** When the epoch changes, the deploy script moves the
  previous logs into the release backup folder and the new epoch starts fresh ones.

Neither target, stop price nor daily execution is guaranteed. Short losses can exceed the entry value.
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
