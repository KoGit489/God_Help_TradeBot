# Deploying the bot to a cloud server (VPS)

Runs the bot 24/7 without your home PC. Sandbox-only; live trading stays off.

## Paper execution recovery

The installed opening strategy has one order owner. On Linux the runner
holds an abstract Unix socket for its entire lifetime, including startup
verification. Other checkouts in that network namespace cannot start a second
runner. Windows uses a kernel file lock in the user temporary directory.
This is a single-host installation. Never run another host against the same
account or trade in it manually while the service is running.

The runner saves each client order ID, order terms, both protective legs
and the pending allocation or closing reason in the paper ledger before
dispatch. Ledger and exit plan writes flush a complete replacement before
publishing it. The runner rebuilds active plans from priced ledger fills
after restart, keeping exit requests latched. Private append-only observations
in `equity_performance.orders.log` include intents, acknowledgments, refusals,
recoveries and cumulative fills. An intent alone never proves submission or
execution. Keep the journal together with the ledger, logs and recordings.

On an unanswered submission the runner blocks new writes. It checks the
account, exact order identity and terms, working orders, priced fill quantities
and two position reads. Every leg must match. If detail has disappeared,
a single matching terminal record from the bounded history search may supply
the missing evidence. It resumes normal protection and closing only after
agreement. A missing ID, unknown submission from an older release, interrupted
write before transmission or persistent mismatch can still require manual
reconciliation. Never clear a marker based on an empty orders page.

While holding, the runner checks the full working list every two minutes
outside critical periods. It continues direct order monitoring when a page
lags. Unknown or contradictory orders require resolution before further writes.
Two empty position reads cannot cancel protection if priced fills still
indicate exposure. The last three minutes before the scheduled exit reserve
account access for risk management, including on shortened sessions. Delays
that reach the closing window produce a critical warning. These safeguards
cannot ensure a fill or overcome a broker outage.

The isolated suite includes `tests/test_execution_guard.py`. It rehearses
interrupted writes, missing acknowledgments, partial exits, delayed inventory,
disputed positions, restart recovery, conflicting history pages and overlapping
runner processes using a fake SDK. No account credentials are required.

## Paper order protection

A definite placement throttle pauses new orders across the paper account. Retry
delays start at 5 seconds and double to 60 seconds, respecting a longer `Retry-After`.
The deadline survives restart. The monitor continues reading holdings, fills and
fresh books when available. It latches software exit signals during the pause.
A separate account-read delay permits observation only. The single order owner
must verify open orders and positions before sending another order.

Inspect `protection_gap`, `placement_unverified`, `placement_reconciled` and
`protection_restored` in the service log. A gap can leave shares temporarily
without broker protection. A requested exit can be delayed while writes are blocked.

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

Discovery reads the live regular-session price, change and volume; the pre-open
scan reads the pre-market lists. A screener estimate may nominate a candidate,
but cannot authorize a CORE MARKET entry. Both tiers refresh
the timestamped Webull book (at most 30 seconds old), require positive bid,
ask and displayed depth on both sides. The installed strategy has no hard spread cap.
The final sizing check uses current account buying power. A quote isn't a
promise that the full order will fill at the displayed price.

## Regular-session strategy: 09:00 scan, main tier, fallback tier

The installed sandbox command, CLI replay and research worker use this strategy
(ledger epoch `dual-session-v4`). Direct library callers can still select legacy bracket mode.

### Paper session with two broker brackets

The main bracket is +30% / -10%. The fallback bracket is +4% / -2%.
Every tier targets 100% of starting buying power. The 2% market-order buffer
applies per order, with residual whole-share attempts under the same total budget.

This section supersedes every description below of peak exits, peak studies, the
peak logger, the peak-mode closing-minute LIMIT exit, LIMIT exit pricing and the retired
10:00 / 1% trailing stop (`regular-band-trailing-v3`). Those sections are kept only as the
record of archived policies (still used for legacy replays and tests); none of it runs in the
installed bot.

- **Main ranks confirmed longs and shorts together.** Momentum and pre-pop compete
  with fades and downside momentum. The same range filters apply in either direction.
  The median high-low range of three to five prior regular sessions must be at least
  25% of the session open. Each needs at least 60/77 of expected prints starting at
  the bell. The 04:00 premarket range through the decision, capped at 09:30, must
  be at least 30% of the low. The history scan rotates both sides and prioritizes their leaders. Invalid, stale, future or missing range evidence fails the main gate.
  A main confirmation must exceed neutral, pass the signal quorum and respect the
  configured threshold. The sell share counts explicit bearish analyst ratings.
  A reversal across the observed open can veto a pick at ranking or submission.
  `python -B scripts/audit_reach.py research/webull/bars --side both` reports historical
  target-first, stop-first and unresolved paths by direction, quarter and completeness.
  Use `--supplemental research/webull/forward-bars` to merge the rolling collection.
  This price study cannot establish borrow, fills or profitability.
- **How the bot ranks main candidates.** Among qualifying setups, the bot favors
  stronger signals with room beyond both range thresholds, directional strength
  relative to the market and lower estimated trading costs. For equal scores,
  it favors candidates whose movement from the open and relative strength
  support keeping a gain. Both scores use information available before entry.
  Neither score is a probability of reaching the target.
- **Opening main entries.** Scan from 09:00 ET. A confirmed main pick no older than
  60 seconds gets a fresh execution check at 09:30 before another full scan.
  Submit the first and subsequent chunks during `[09:30:00, 09:33:00)` ET. Only a
  definite entry share-limit refusal allows a reduced retry and follow-ups for the
  same ticker and side until **before 09:35:00 ET**. New main picks end at 09:33.
  Poll at most 2.5 seconds apart between opening cycles (API work adds latency).
  Wait for priced fills, matching positions and the earlier chunks' brackets
  before increasing exposure.
  At cutoff cancel outstanding entries, reconcile racing fills and retain protection;
  no late retry. A skipped trade or partial deployment is possible.
  Research launches and historical collection defer from 09:29 to 09:35 and in the final two minutes.
- **Adaptive sizing.** `[entry_chunk_policy]` reports a starting ceiling of 199,999 shares,
  not a universal Webull limit. A definite share-limit refusal (`share_limit_retry`)
  halves the actual request, rounded down. Each entry or protection pass allows up to six
  reductions. Recheck funds, unspent starting budget, depth and deadline at each entry.
  The ledger persists the smaller ceiling and `entry_reduced` separately. A small remainder
  or a rejected protective order does not grant extra entry time. No blind retry after a
  timeout or uncertain write. Both tiers step below matching bracket-leg sizes to avoid duplicate orders.
  Split exits reconcile before the next order.
  Main and fallback size long and short orders from buying power, independently
  of the shares displayed at the best price. Each order needs a fresh two-sided
  quote. A large market request can fill partly or at multiple prices. Replay
  fills use only available book sizes and cannot assume a full fill.
  The next order waits for completed fills, matching positions, protective
  orders and an updated quote. The bot stops adding at an exit price or the
  entry deadline. The 100% budget stays fixed. A 2% market-order buffer on
  available buying power, whole shares or broker constraints can leave cash unused.
  Compare `entry_order_accepted` with `entry_filled` and the final `allocation_summary`.
  A fresh bid for a long or ask for a short reaching any existing broker stop or
  target ends further entries for that position. An observed trade can also trigger
  this check. A depth midpoint alone cannot. The bot checks again just before each
  addition, requests cancellation of any outstanding entry remainder and keeps
  managing the existing shares until the broker confirms the exit. Read
  `allocation_summary` at settlement for the final share count, number of filled
  orders, dollars used and percentage of starting buying power. Multiple partial
  fills of the same order count once. Both replay reports compare the initial order
  and subsequent orders with the paper journal separately from promotion evidence.
- **Entries and exits are CORE MARKET orders.** Main and fallback require an affordable
  $1-$20 stock and a valid in-band last, bid and ask. **Neither tier has a hard spread cap**,
  including the final fresh quote check before submission. Reviews cannot restore a cap.
  The fallback evaluates round-trip costs against its smaller target. A wide book
  can trigger an immediate stop in either tier.
  Main momentum accepts outsized gainers only
  with continued strength above the open and in the upper quarter of the range, subject
  to the usual volume and confirmation checks. The entry itself is a
  market order sized with headroom for a fill above the quote. Market orders are CORE-only.
- **Main bracket, one per filled chunk.** For each newly priced main fill the bot submits a
  Webull CORE GTC pair for exactly that chunk's shares: a **+30% take-profit LIMIT** and a
  **10% stop-loss STOP (stop-market)**. For longs the SELL pair uses 130% and 90%
  of the average fill rounded up. For shorts the BUY OCO uses 70% and 110% rounded
  down. Verify `protective_bracket_submitted` and both working legs on Webull.
  `protection_wait` can indicate unverified or insufficient unreserved short shares.
  The bot never reprices earlier pairs. After a fill (`broker_target_fill` or
  `broker_stop_fill`), it cancels the other legs and exits any residual shares at
  CORE MARKET. A definitely refused pair degrades that ticker to a plain GTC stop-loss for the
  day. The bot stops adding shares and watches the +30% target itself (`bracket_degraded`). An HTTP 429 refusal
  backs off and retries; an uncertain submission blocks all new orders until reconciled
  (`order_submission_uncertain`). A stop leg that ends unfilled triggers a market exit
  (`protection_failure_exit`); a lost target leg is replaced by the software target
  (`bracket_target_lost`). The legs keep working through a bot outage. A long's protective
  SELL legs appear right after its fills; they are not immediate sells.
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
- **Closing-minute MARKET exit (both tiers).** There is no peak exit and no trailing stop.
  Anything still open in the last minute of the regular session (15:59 ET; 12:59 on a 13:00
  early close, from the exchange calendar) is closed: the bot cancels working legs and sells
  (or covers) at CORE MARKET, logged as
  `eod_flatten ... submitted N at market; session=CORE; reason=closing_minute`. A bracket exit
  earlier in the day leaves nothing to sell, so there is never a second exit. No entry starts
  after the closing minute begins. If the bot was down through the close, working GTC legs can
  persist. The bot requests an exit at the next open and blocks new
  entries until it is flat.
- **Startup checks.** Verify `[daily_reviews_ready] strategy=dual-session-v4`,
  `[fallback_policy] enabled=True inverse=False starts=15m` and
  `[bracket_exit_ready] dual-bracket-30-10-4-2-v5`. Check `[shadow_ready]`,
  `[joint_research_ready]`, the paper account checks and the current invocation.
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
- **Research.** The execution backtester replays recorded days continuously through the real
  monitor, so the reach gate, the brackets and the closing-minute exit use the live decision
  logic. Simulated brackets are one-cancels-other: a leg's fills shrink its sibling and a
  completed leg cancels it. A replayed market exit whose recorded path ends can only use
  fresh unconsumed depth, with modeled slippage and fees. It cannot fill in a later
  session. A position with no exit in flight is never given a fabricated one: an exit quote
  gap (`exit_quote_gaps`), a truncated exit replay or a position still open at the end of the
  data vetoes promotion. It searches joint ranking/confirmation blends and `exit_chase_polls`
  (1/2/4); a candidate may not lower the same-session exit
  rate (`exit_metric=before_entry_session_close`). The Strategy Lab (`execution_lab`) reports
  this joint evidence with a fixed-exit audit (`lab_execution ... +30% targets hit=N/M;
  stops=...; same-session exits=...`, `[lab_decision] ... fixed +30% / -10% broker bracket
  ... no peak-settings promotion`): it measures the policy and nine stress scenarios,
  including refused brackets (`reject_brackets`) and a 4,999-share order cap, and never
  publishes parameters. A previous v3 Lab report is archived under
  `research/reports/strategy-lab-before-4pct-fallback.json`. A conflicting
  archive gets a unique suffix.
  Both use the uncapped entry policy, count valid wide books as eligible evidence, and
  fill on the appropriate bid/ask side with modeled slippage and fees, including under
  the wider-spread stress scenarios. Missing depth is never fabricated. Reports expose
  `spread_cap_enabled=false` and null effective numeric caps, not a misleading 5% limit.
  Eligibility requires a matching fresh in-band book in either decision window.
  A reduced follow-up does not count as another selection. The mover study
  (version 10) samples pre-open and opening rosters before 09:33. Recorded days are
  recompacted (compaction version 14) so older scans gain reach evidence from the bar archive
  only where the recording predates live reach collection.
  Promotion still requires the existing training, fold, holdout, stress and prospective
  shadow gates; removing a cap is not evidence that the policy is profitable.

### Joint selection research (current policy v11)

This supersedes the execution-only and long-only research descriptions below.
The 27 predeclared combinations use `selection_profile` and `confirmation_profile`
(0 baseline, 1 volume/flow, 2 continuation/news), plus exit retry cadence.
Six ranking challengers per tier bring the total to 39 settings including
the incumbent. Only one training winner proceeds to three walk-forward
periods, holdout, nine stresses, effect-size and bootstrap checks and
at least eight later day-paired trades. Ranking trials also require ten
matching dates for the changed tier in fresh shadow. Observed forward
dates are reserved against future holdout reuse for ranking trials.

#### Automatic paper ranking promotions

A keeps the original order. B tests remaining movement, C stop survival,
D target probability, E momentum persistence, F profitable closing potential
and G the head-to-head winner. After promotion, A can challenge the new
leader. Each ranking trial changes one tier and keeps all other parameters
fixed. Main compares three distinct names of equal review priority before
confirmation. It uses the original scan without waiting for later quotes.
Fallback compares three executable finalists of equal priority after the
usual price, affordability and direction checks. Mandatory participation
retains its place in the search. Incomplete inputs preserve ordinary selection.

D, F and G need estimates from complete 20-session blocks ending before
the first training date. Main uses the original nomination inputs and
one-share outcomes after the 15-second observation window. Fallback uses
the first pre-entry directional rosters. Long and short estimates are
separate. Each candidate keeps the same estimates throughout validation,
shadow and activation. Preserve `research/shadow/inputs/`,
`research/shadow/fits/` and the checksummed journals. Changed definitions
start a new independent series. The controller checks the worker artifact
against the current evidence manifest. One-share observations can train
forecasts but cannot authorize a switch.

Inspect `recorded.current_rankings` and `training_search.ranking_trials` in
the execution report. The Strategy Lab mirrors progress in `joint_research`.
The changed ranking needs full-position target hits on different picks.
At least two pre-shadow periods and the new shadow must improve. The
paired sign test adjusts for 39 settings. No ticker can provide over 20%
of additional hits. Net gains must survive removal of the best day.
The trial cannot drop incumbent trading dates or increase aggregate stops
on switched picks. Check `ranking_evidence` for the result. All ordinary
gates below still apply. Activation while flat and rollback after failed
probation happen automatically.

The recorder can retain separate validation and submission books for
two alternatives in `decision_trace.ranking_books`. Each needs a distinct
fresh stream tick received by the real checkpoint. Prepared opening picks
use their earlier ranking and new opening checks. Late or missing quotes
and unknown short availability cannot support promotion. Checkpoints never
create fill ticks. The three-name watch prioritizes the paper submission
and two alternatives. No extra orders are placed.

Replays follow later allocation chunks using new observations for the same
alternatives. Missing final allocation checks disqualify the changed pick.
The existing feed retains fast depth in memory for two minutes after the
entry. Main trend checks are single-use. Up to two optional market-data
readers sample the other contenders during a main check. They use the
paper endpoint, request M5 bars and never wait on the order thread.
Only a result available before the corresponding decision can count.
An earlier ranking check cannot also serve as the later trend check.

A replay timeout preserves the selected candidate, its validation progress
and the dates reserved for the trial. On Linux a process lock protects the
research directory while the worker checks for a stale PID after a crash.
After a ranking change both reports limit the replay window to subsequent
full days. Earlier observations stay in the archive. Restored input files
with changed timestamps must match the original observations before a
separate verification receipt allows later research passes to continue.

Inspect `recorded.baseline_objectives` in the execution report and
`baseline.target_objectives` in the Strategy Lab. Among training results that
meet the coverage, profitability and risk checks, selection prioritizes the
whole-position gross +30% main rate and then the +4% fallback rate. For ties,
it favors more profitable closing-minute exits among misses, more net return
as a fraction of the applicable target, then higher net profit. A gain counts
toward the closing measures only if the final fill occurs in the closing minute
of the entry session after a closing-minute trigger. Stops remain in the
denominator. A target trigger alone cannot establish a realized target.

Every complete fallback batch must meet the net-win and expectancy targets.
Both arms need five distinct fallback sessions per direction across at least
two out-of-sample periods on each side. The candidate needs at least one
realized +4% trade in each direction, 80% net wins and positive expectancy
per direction. Inspect `fallback_evidence` for counts and regression checks.
The win-rate and two mover loggers each require
at least five samples each, >=80% hits overall and >=4 wins in every complete
five-trade batch. Main coverage, logger rates, target-trigger rates and whole-position gross
+30% rates cannot regress. Training and prospective shadow each require a realized
+30% main trade. Each contiguous evaluation period needs at least five main picks.
Shadow waits up to 60 recorded days for enough paired and main picks.
The first sufficient prefix is binding. Pooling only the three walk-forward periods,
holdout and shadow, both strategies need at least five main trades per direction in
at least two periods. Each direction needs positive candidate net after modeled fees,
at least one realized +30% trade, and no decrease in count, trigger rate or realized
target rate. Stress tests add no samples. Inspect `main_by_side` and `directional_evidence`.
A recorded short fill supplies at most the cumulative shares confirmed by that book's time.
 A profitable
fallback-only replay cannot satisfy the two main-only mover targets. Final
Webull boards are graded with the live start-price grader (rows whose move
started at $1-$20, plus a pick entered in that band); they
are outcome labels, never future information given to an earlier entry.
Replayed mover tightening occurs only after the archived board's capture time.

Raw recordings now retain confirmation components/thresholds for a bounded
three-read main cohort before selection (reused by the same live poll), and a daily
isolated logger/adaptive-state seed. Replayed confirmations use their own evolving
logger threshold, preserving the observed macro/tape adjustment rather than
reusing the live run's adaptive threshold. A bounded three-candidate watch uses actual
timestamped depth reads for regular-session contenders after position management, every ten seconds through
the close. `research_capture_gap` / `recording_gap` identify unusable observations.
Missing original review state, confirmations, borrow decisions, executable
books, price paths or final boards block promotion rather than being invented.
The recorder also retains confirmed short-borrow denials and links priced Webull short fills
to the exact decision and filled quantity. Unknown outcomes remain missing. No
historical borrow provider is automatically available. The sampled recorded
universe is not the entire stock market. OHLC-only historical archives remain
diagnostic, not a substitute for executable evidence.
`selection_checks` closes a decision, including contenders beyond the initial three.
An observed unknown trend is distinct from a missing check (`trend_gaps`, included
in `missing_signals`). `rejected_sizes` applies to that decision, symbol and side;
it cannot establish that any smaller size filled. A grouped rejection whose only
book is past its allowed window cannot be backdated and counts as an entry quote gap.
The nine stresses include two successive bracket throttles, a 4,999-share ceiling and a separate 99,999-share
ceiling with 10x simulated starting capital and unchanged historical depth.
Check `max_entry_request`, `share_limit_rejections`, `share_limit_retries`,
`extended_entries`, `entry_limits` and blockers together; none are live broker acknowledgments.
`entry_evidence` distinguishes days with a recorded review seed and an in-band
decision from raw book coverage, and counts refusal steps and 09:33-09:35 allocation
checks. Those counts are not proof of a fill, a clean replay or an improvement.
Review `decision_audit` in both reports. The unchanged policy must match the
original entry symbol, side and tier at each decision. Each stage has its own
book in the v14 compact history. Missing or inconsistent checks prevent promotion.
Stressed runs and challengers can make different choices with recorded inputs.
The ledger, prior logs and raw history remain in place across this release.

New joint windows start with the first seeded session of this strategy when available.
Older sessions remain available for diagnostics. Every subsequent day, including sessions
with gaps, stays in the window.

The recorder prioritizes distinct leaders from both directions for the three comparison
slots. The pre-open shortlist persists in `research/webull/forward.json`. Starting
20 minutes after the close, up to 20 symbols per session use shared history request
slots. The separate `research/webull/forward-bars` store retains recent M5 pages up to
45 calendar days or 128 MiB. Existing archives stay intact. Matching prints are
deduplicated and conflicting prints excluded. Only historical rows without a range
field can be enriched during compaction. An explicitly unmeasured decision stays
unmeasured. Bars alone cannot authorize a promotion.

Startup must include `[joint_research_ready] rules=joint-signal-blends-v2`
and `[ranking_research_ready]` with both active ranking letters.
`research/report.json` explains the current blocker; `strategy-lab.json` includes
logger metrics and joint-search progress. Research rules `joint-selection-execution-v40`
and logger rules `four-loggers-net-fallback-v5` invalidate prior replay results.
The replay distinguishes legacy depth-capped requests from current funded requests,
records size refusals and counts only modeled fills in simulated positions.
During opening and closing priority windows, optional candidate recording
uses fresh, unambiguous sandbox stream quotes only. Missing observations
remain gaps. A confirmed closing order rejection can be retried after the
persisted cooldown and fresh broker checks. Uncertain submissions still
require reconciliation. The runner checks for stuck hourly and shadow jobs
after 60 and 10 minutes respectively. It allows 15 seconds for shutdown
before forcing a stop and waits for confirmed exit before replacement.

Compaction stays at version 14. Policy v11 retains the current strategy
epoch, logger batches and journals. The original change to `dual-session-v4` archives all prior
review batches, adjustments and the active refinement once. All four review
batches start fresh. Trades, fills, recorded data and existing log files stay
available. An older review seed raises `review_seed_gaps` and cannot qualify
for promotion. The current window starts with the first new-epoch seed.

The bot applies promotions only while flat. Probation survives restart and
can roll back on losses, drawdown or logger failure. Confirmation requires
at least five graded main trades and five fallback trades, including a
realized +30% main and a realized +4% fallback. Insufficient logger evidence
after 30 trades triggers rollback.

### Parallel paper research

Inspect `research/shadow/summary.json` and the corresponding `parallel_research`
sections of both reports. All the following comparisons are diagnostic only.

- `finalist_research` is shared by the execution report and the strategy lab.
  Read `historical` separately from `forward`. The first uses five-minute
  bars after a 20-session warmup. Last marks are gross proxies at 15:55 ET
  or 12:55 ET on early closes. The second uses fresh single-share quote
  paths, slippage, fees and evidence of short availability. Missing paths,
  recorder interruptions and unknown borrow cannot count as successes.
  Full-allocation feasibility remains a separate execution test.
- Each tier has `joint`, `long` and `short` groups. Main also has a separate
  `bearish` comparison. Post-entry fallback observations are reported separately
  and never train the forecasts. Rosters may overlap. A keeps the original
  order on a common clock, using the expanded ranking as the historical proxy.
  The recorded shortlist can differ from an actual submission after broker
  checks. Rank one, any target among three, and actual paper fills answer
  different questions. An unavailable choice keeps its slot.
- B estimates unused movement from earlier range, directional extension,
  matched volume when available and remaining session time for fallback.
  C measures stop survival from adverse movement and available liquidity
  indicators. D estimates the chance of reaching the target before the stop.
  E measures persistence. F estimates a profitable closing exit among all
  target misses, including stops in the denominator. G compares every pair,
  prioritizing target probability, survival, then closing potential. A missing
  required feature or estimate causes abstention. Ties retain the original
  order. No arm places an order or supplies promotion evidence.
- Forecasts train separately by tier, direction and data source, using only
  prior periods of the original directional roster. Incomplete directional
  paths exclude that day's training group. Each qualifying date shares one vote
  among its names. Each estimate needs 20 qualifying dates and at least five
  distinct tickers. Two fixed bands split at a mean score of 0.5. A band needs
  five dates and five tickers. Both checks cap each name at 20% of weight.
  Band means shrink toward ten days of overall evidence, with one additional
  count per possible event. Predicted returns use bracket bounds in training.
  Comparisons retain the observed net loss even when it exceeds the stop.
  `forecast_checks` compares predictions with measured outcomes by date.
  `close_return` uses closing exits only. `target_fraction` counts positive
  progress on misses, with zero credit for stops. `giveback` requires a
  previously positive executable mark after costs, on a missed target.
- Keep `research/shadow/finalists/` with the existing locks. A separate
  checksummed plan binds the methods and evidence rules to future 20-session
  calendars. The journal records models, predictions, duels and results.
  Each duel is [first rank, second rank, winning rank]. A new definition starts
  a separate series. The first series begins after installation. Replays
  seal only after close plus 20 minutes. A late correction produces
  `source_changed` and leaves the original intact. Treat `invalid` as
  unusable evidence. Investigate the underlying recordings and preserve the
  journal. Missing dates stay on the calendar. Results appear after each
  complete block. The adjusted paired sign diagnostic counts 42 comparisons
  and spends 1/(k × (k + 1)) of the family allowance in period k. Serial
  dependence can still affect this diagnostic. `repeated_for_review` requires
  two consecutive blocks with every date paired, diverse picks, an adjusted
  tail of at most 0.05, improved positive mean net return, no extra stops
  and no worse drawdown. It grants no automatic approval. The separate
  recorded ranking competition handles promotions.
- `main_research.opening_discovery` compares 1, 3, 5, 10, 20 and all
  nominations against the broader known in-band universe. It tracks
  failed breakouts, lower highs, VWAP rejection, support breaks, selling
  acceleration, gap exhaustion, failed recovery and market-relative weakness.
  `main_research.forward_discovery` freezes the first recorded poll in each
  group, observes 15 seconds of market data, then requires a newer source
  quote. It separates reach controls, failed bounces, weakening bids and
  potential squeezes using dated interest. Sparse samples can leave these
  patterns unknown. No extra market subscriptions are required.
- `main_research.opening_comparison` ranks prior-sighting names with a 09:20 ET
  bar available at 09:25. The movement score combines range and volume intensity.
  The movement probability estimates a 30% touch in either direction, including a
  touch after a stop. It requires 20 earlier dates and five symbols in the same
  band. Estimates refresh in ten-date blocks. The target-before-stop outcome is
  separate and ambiguous same-bar hits count as stops. Compare the first pick
  separately from how often any of the first three reached the target. Missing
  paths never promote a lower-ranked name. A blank rate means insufficient data.
- `locked_validation` keeps the initial exploratory history, a fixed primary
  comparison of joint rank one for `competition` and `expanded`, and consecutive
  20-session calendars in `research/shadow/locked/`. Each period begins after the
  original plan date or the preceding window. After the close plus 20 minutes,
  completed replays can seal a paper roster including gaps. Archived ranks wait
  for a drained tracking sweep. Missing dates stay in the block. Check
  `waiting_on_archive`, `missing_archive`, `recorder_gaps` and `changed_sessions`.
  Results appear once the whole block is sealed. Revisions cannot overwrite
  sealed snapshots. Preserve this directory across releases. Existing archive
  tracking ends after 180 calendar days. Later archived comparisons may remain
  pending even as new paper rosters accumulate.
- `opportunity_attribution` separates missing observations, range filters, rank,
  confirmation, submission and recorded paper exits. The first three paper
  contenders per side are recorded before final checks. One submitted order alone
  never establishes a fill. Matched timing and exits describe differences between
  one-share paths and the actual campaign. They cannot establish missed profits.
- `paper_paths` summarizes the new append-only `data/paper_paths/YYYY-MM-DD.jsonl`
  files. `execution_paths` reports the same measurements on execution replays.
  Best and worst gross percentage moves use the long bid or short ask from the
  average entry known at that time through the first exit. Compare full-size
  quotes with total samples. Incomplete paths and gaps above 30 seconds are
  excluded from medians. Shadow paths track later touches after a stop separately.
- `alternative_coverage` checks new quotes already received at ranking,
  validation and submission for up to two alternatives per direction. Opening
  rechecks without an intraday ranking step are counted separately. The
  `execution` table shows median adverse entry movement, final spread in basis
  points and visible entry dollars, with one median per session. Inspect
  `data/shadow/comparisons/` and `data/shadow/health/`. A failed writer can retry
  after 2, 10 and 30 seconds. Storage and permission failures stop that session.
  Interrupted sessions stay excluded from matched outcomes and from the optional
  quote merge into execution history. Primary recordings and all logs are retained.
- `main_research.point_in_time` restricts each ranking to names seen before that
  day. `matched_volume` compares complete windows ending at 09:25 ET across at
  least three prior sessions. `missed_runners` separates stop-first rallies from
  missed targets. Conditional forecasts require 20 training dates and five symbols.
- `observed_specialists` uses dated news and fresh books. Squeeze labels require
  an independently observed short interest of at least 10% of float. Optional
  `short_interest` maps each symbol to a record with `symbol`, `source`, `asof`,
  `available_at`, `shares_short` and `float_shares`. No short-interest feed is
  included. A shortability flag never supplies short interest.
  Alternatively, supply dated observations in `data/fundamentals/YYYY-MM-DD.jsonl`
  for the session being studied. Each line needs `symbol`, `source`, zoned ISO
  times `asof`, `available_at`, `received_at`, and a positive integer `float_shares`
  or nonnegative integer `shares_short`. An optional `expires_at` may shorten the
  31-day limit. Conflicting, future or stale evidence is withheld. These checks
  validate timing and consistency. Source accuracy still depends on the provider.
  News categories describe recent ticker-associated headlines. They do not
  establish the materiality or direction of the underlying event.
- `short_evidence` distinguishes dated instrument flags, explicit denials and
  priced paper fills. Only independent, dated evidence in the execution recording
  can qualify a short for promotion. A positive instrument flag alone cannot.
- `entry_delays` compares matched paths after 5, 15 and 30 seconds of delay.
  `fallback_research` uses `observed-fallback-v2` with +4% / -2% brackets.
  Compare the original first choices in `competition` with delayed entries
  and the separate strategy leaders in `strategies`. Review idle capital,
  unresolved paths and net returns in independent $100,000 simulations.
  `post_entry_competition` and `post_entry_strategies` capture opportunities
  seen after the actual entry. They stay outside the earlier opportunity set.
  The bracket and alternative exits use the same initial price path. Interrupted
  days, unknown borrow and missing quotes cannot establish a target rate.
- `fallback_research.historical` uses completed five-minute bars at 09:45,
  10:00, 10:30 and 11:00 ET. Only tickers sighted on earlier days qualify.
  The first 20 dates are warmup. The fixed clocks overlap. Compare the first
  ranked signal with the same roster ordered by cumulative volume. Matched
  volume needs three prior complete prefixes. A missing bar before resolution
  leaves the path unmeasured. Same-bar target and stop touches count as stops.
  The final five-minute bar spans liquidation and is excluded. Prices at
  15:55 or 12:55 on half days are diagnostic marks only. Only observed
  closing-minute paper fills qualify for actual profitable-close credit.
- `fallback_research.locked_validation` seals its own volume comparison and
  paper observation windows separately from main. Missing days remain visible.
  Neither historical proxy results nor parallel observations can authorize
  promotion. The fixed 3% fallback control exists only in the shadow study.


The Webull **sandbox** keeps the original one-pick policy, depth budget,
account ledger and logger batches. Check for `[shadow_ready]` at startup and
`[shadow_roster]` and `[shadow_feed]` at an opening with candidates.
`[shadow_gap]` reports capture or subprocess problems. An acknowledged subscription
can still return delayed data or no messages. [Webull's market data FAQ](https://developer.webull.com/apis/docs/market-data-api/faq/)
explains sandbox entitlements. No new live brokerage account is required.

**Forward sampling.** The writer stores the first valid opening observation for
each symbol and side in `data/shadow/YYYY-MM-DD.jsonl`. It retains the ranking,
observed inputs and scan clock, including a still-valid prepared premarket roster.
It watches up to 20 distinct tickers, alternating sides when both are available
and prioritizing main contenders ahead of comparison profiles. An overflow record
can use a separately observed book or a later historical tape. The independent
sandbox stream samples each ticker's quote and print at most once per ten seconds.
It reserves 2 GiB free and stops at 48 MiB per day or 4 GiB total. Keep the files
for replay. Samples received 30 seconds to 20 minutes late are stored separately
under `data/shadow/delayed` and used only for historical comparison.

**Reading results.** During the session a separate process rebuilds
`research/shadow/current.json` from received data about every 30 to 60 seconds.
Review its session date and timestamp. The hourly audit stores completed days
under `research/shadow/days`. The two backtesters expose the same
`parallel_research` summary. Compare fresh forward observations, the main
subset, archived scans, delayed prices and reconstructed tapes separately.
The groups can overlap. The simulated quantity is one share per independent
candidate, with the 30% target and 10% stop priced from its simulated entry.
The simulation crosses the displayed spread with 2 bps adverse slippage and
$0.005 per share per leg. A stop triggered by a print needs a subsequent book.
The closing exit needs a fresh book in the final regular minute, including on
half days. Sampling can miss touches or liquidity changes. The per-share result
omits financing and borrow charges. Short paths without confirmed borrow are
hypothetical. Reported outcomes include gapped paths for inspection. Equal-day
metrics use only closed paths without flagged gaps and with any required borrow
confirmed. They average within each date before averaging dates. Compare by
calendar quarter and profile. No automated threshold selection uses these rates.

**Historical collection.** The hourly audit screens archived opening rosters
and builds a separate premarket list using only the last 09:25 candle, prior
close, price band and already completed range evidence. The premarket list can
include dates before discovery, so it remains exploratory. The request queue in
`research/shadow/requests.json` rotates sessions and directions without using outcomes.
The off-hours process archives recent regular-session Webull prints for watched
names in `research/recent-ticks`. These pages are limited to the latest 1,000 prints
per request. They cannot supply past bid and ask depth.

For full historical quote and trade pages, the optional downloader uses only
the [Alpaca stock quotes](https://docs.alpaca.markets/us/reference/stockquotesingle-1)
and [stock trades](https://docs.alpaca.markets/us/reference/stocktradesingle-1)
data endpoints. It requests completed regular sessions on the SIP feed with
contemporaneous tickers. Configure `APCA_API_KEY_ID` and `APCA_API_SECRET_KEY`
privately in the service environment if already authorized for that feed.
Keep secrets outside Git. Without those variables the status is
`missing_credentials`. Webull collection and paper trading continue.
The task runs outside market hours, allows 60 data requests per scheduled run,
and resumes paginated downloads in `research/ticks/alpaca-v1.sqlite3`.
The database limit is 768 MiB with a 2 GiB free-space reserve.
Both streams must finish before a tape can be replayed. Check `tape_status`
for missing, partial or invalid pairs and `research/shadow/collection.json`
for the latest download attempt. Create `research/shadow/pause` to pause new
companion launches and further downloads. The recorder and ordinary bot continue.

For an authorized local export, give each input file one complete single-symbol
API response page per JSON line in pagination order. Include the symbol, quotes
or trades, and next_page_token with a null final token. Imported tapes stay
marked unverified. An example from an installed checkout follows.

```sh
python -B -m god_help_tradebot.shadow_study --mode import --day 2026-12-15 --symbol ABC --quotes quotes.jsonl --trades trades.jsonl
python -B -m god_help_tradebot.shadow_study --mode audit
```

**Promotion boundary.** The only supplemental input to the actual recorded
strategy replay is timely observed Webull depth after 09:35 for a symbol that
already has a qualifying entry book in the original recording. A fresh sample
can improve exit coverage. It cannot add an entry or another eligible day.
No simulated path, delayed sample or reconstructed tick tape reaches the ledger
or promotion gates. Four separate 4-of-5 rules cover wins, main mover-list
placement, main top-three placement and fallback net wins. The separate paired prospective trial,
walk-forward folds, holdout and all nine stresses still apply. Duplicate sessions,
reordered logger batches and substituted stress days cannot earn promotion.

### Expanded price history

From an installed checkout with Webull sandbox credentials, run the bulk collector
once outside market hours. Resume the same queue with the same command after an
interruption. It requires no order access beyond the existing sandbox configuration.

```sh
python -B -m god_help_tradebot.history_backfill --data data --root research/webull --names 600
python -B -m god_help_tradebot.historical_study --root research/webull --seconds 300
```

The first run freezes up to 600 tickers from recorded scans and captured mover boards,
alternating directions and cycling through observation dates. It requests up to
180 calendar days of unadjusted premarket and regular M5 bars, in blocks of up to
eight completed sessions and 20 tickers. It spaces requests by at least three seconds,
checkpoints in `research/webull/backfill.json` and writes compressed pages under
`backfill-bars`. Missing, rejected and empty series remain visible in the inventory.
A rejected symbol gets no replacement. A single store is limited to 768 MiB with
a 2 GiB free-space reserve. Check provider access, disk and the last error before
intervening in a blocked queue. Keep the original roster and manifest together.

The running bot collects the same roster in separate five-session windows under
`tracking/` for the next 180 calendar days. Trading and the daily shortlist take
priority. The history requests pause from one hour before open until 30 minutes
after close. Create `research/webull/backfill.pause` to pause both bulk and
fixed-roster requests. The ordinary daily shortlist continues.

The hourly worker resumes the study from a per-ticker cache. The second command
above also works offline on a copy of the archives. Check for `status=measured`
in `research/webull/backfill-study.json` and compare the fingerprint in
`research/report.json` and `research/strategy-lab.json`. Missing pages suppress
results. The 09:25 ET continuation comparison tests a fixed top quarter for longs
and bottom quarter for shorts. Missing final candles are reported separately.
Read the quarter, complete-path and post-discovery counts alongside the totals.
Only sessions strictly after the freeze can enter `fixed_roster_followup`.
These diagnostics never enter the parameter search, logger batches or promotion tests.

The recorded archive totals include older recordings. The replay window uses up
to 180 sessions starting at the first current-strategy seed when present. Until then
it can use an older seed. Selection evidence is checked at the recorded roster
time for a bounded scan. Quote freshness, order deadlines and fills use the later
decision clock. The collector cannot reconstruct depth, fills or borrow from bars.

### Selection inputs: matched volume and market-relative strength

The selection rules are `matched-m5-volume-market-strength-v1`. This is a
ranking enhancement, not a change to the 10% stop, closing-minute exit, price-band
policy, signal quorum or execution safeguards. It is not a proven profitability
improvement.

- **Matched-time relative volume:** cumulative completed M5 volume divided by
  mean cumulative volume over the same Eastern-time window in the latest five
  usable prior sessions (at least three, within 21 calendar days). Every required
  bar must exist; missing intervals are not assumed to be zero. Zero-volume
  historical baselines are excluded. Windows use 04:00 through the completed
  premarket cutoff at/before the open; from 09:35 onward they use the regular open
  through the last completed five-minute boundary. Holidays, DST and early closes
  are respected.
- **Market-relative strength:** the stock's window return minus the mean of SPY
  and QQQ window returns, in percentage points. Both benchmarks must cover the
  identical window. This is market-relative, not sector-relative; no sector
  mapping is invented.
- **Contribution:** matched volume adds `0.05 * clamp(log2(ratio), -1, 1)`
  (zero volume receives -0.05); market strength adds
  `0.05 * clamp(direction * excess_return / 2, -1, 1)`, where direction is +1 for
  a bullish read and -1 for a bearish read. Each input is capped at +/-0.05.
  These affect main ranking and the original read ranked by inverse fallback,
  not a new confirmation signal group. Missing inputs contribute no adjustment.
  The existing relative-volume eligibility gate is unchanged.

Live discovery requests unadjusted M5 bars for at most three rotating candidate
symbols per scan and the two shared benchmarks once per completed window.
Candidate priority starts at the strongest and weakest existing price/volume
readings. No extra data reads happen while a position is managed. Permission
errors and unavailable data produce `selection_signal_wait`; rate limits use the
existing loop backoff. `selection_signals` reports per-scan coverage. The bounded
collector cannot guarantee coverage of every ticker before entry.

Recorded snapshots retain `same_time_relative_volume`, `market_relative_strength`,
`selection_history_days`, `selection_asof` and `selection_rules`. Execution replay
uses those exact inputs; a signal timestamp must match the completed decision
window. Old datasets can be enriched from authentic unadjusted M5 archives, never
from future/incomplete bars or fabricated quotes. Recorded availability is not
overwritten. The execution audit and promotion artifact must demonstrate both
new input types; previous-rule evidence cannot certify this strategy.

The Strategy Lab uses the same calculations for its daily opening proxy where M5 history
exists, and re-ranks its M5/M1 candidate sample pools at the relevant tier's entry
time. Daily-only history leaves both inputs absent; M1 exit precision does not
invent missing M5 selection evidence. These remain sampled bar studies that never
change selection, not full historical selection/execution certification. Reports include selection
coverage. The collector also seeds SPY/QQQ M5 history within its existing storage
and request limits; exhausted archive capacity or missing permissions can leave
benchmark history unavailable.

**Selection inputs and the ledger:** adding these inputs did not reset logs, review
levels or batches. Old execution-research, lab and Top Mover study
results are archived/re-evaluated under changed fingerprints rather than reused.
New `selection_signal_policy` and `lab_selection_signals` diagnostics are additive.
The later peak-exit update (`regular-peak-v3`, see "Four review loggers") is what
archives and restarts the win-rate reviews.

### Archived trading rules for legacy replays

> **Archived `regular-peak-v3` description.** See "Paper session with two broker brackets" above for installed entry and exit rules. The timings and LIMIT orders below apply only to legacy replays.

- **The trading window is read from the exchange calendar every day.** The scan
  starts 30 minutes before that day's open (09:00 ET normally), orders are permitted
  from the open (09:30:00) to the closing-minute exit, and anything still open is
  flattened in the last minute of that day's regular session: 15:59 on a normal day,
  12:59 on a 13:00 early close, 13:59 on a 14:00 close. Holidays, weekends, DST, early
  closes and verified exceptional closures move the window automatically (calendar
  handling below); no clock time is hard-coded. No order is placed before the open and
  there are no after-hours or night entries. At startup inside the window the first
  poll can scan.
- **Main tier: confirmed read, broker-held stop, peak or timed LIMIT exit.** The 09:00 pre-pop scan
  ranks four profiles from the live Webull lists, highest score first: pre-pop (most
  active), momentum (gainers), fade and loser (bearish reads). A candidate must clear
  the screening gates (relative volume, spread, a valid positive price,
  affordability, tape alignment, a minimum count of signal groups backed by real data)
  and a confirmation score blended from capital flow, analyst ratings, ticker news,
  chart patterns and order flow, with the SPY/QQQ tape and the broad news backdrop
  moving the bar. Pre-pop candidates need one confirmation pass; the other profiles
  need two consecutive passes. A confirmed bullish read buys and a confirmed bearish
  read shorts. Before 09:30 the pick is only armed (`prepop_armed`); from the open
  the bot can submit a CORE/DAY LIMIT if the pick still qualifies on a fresh book.
  Neither submission exactly at the bell nor a fill is guaranteed. The gates are strict but bounded: losses and missed 4/5
  targets tighten them one bounded step at a time (see the review loggers).
- **Fallback tier: weakest read, other direction, 10% broker stop, peak or timed exit.** When the main
  tier finishes its review with no pick during order hours (as early as 09:30 ET), the
  bot starts scanning for the WEAKEST eligible read on the current roster, not the
  weakest in hindsight or a mandatory 09:30 entry. A weak bullish read is
  shorted and a weak bearish read is bought. The quality check is deliberately loose
  but does not force a daily trade: an affordable stock with a valid bid/ask, a price
  move in either direction, at least 50,000 shares of volume and a spread under 5%
  qualifies, and the tape only breaks ties. The same broker-held 10% stop protects
  filled shares, and the same peak read and closing-minute LIMIT exit close the
  position. There is no profit target. Gaps can still lose more than 10%. Repeated fallback misses raise a
  persistent quality level (up to four) for volume, relative volume and spread. The level
  ranks candidates, preferring picks that clear more of it; it never vetoes a pick that
  clears the base floors above, so learning cannot cost the day's trade. Each poll checks
  up to three pages of 12 live quotes so the entry comes as early as possible. A trade is
  still not guaranteed on a day with no eligible quote.
- **Both tiers use the inclusive $1-$20 band.** Old saved configuration cannot widen it.
  Main ranks by signal quality, not price; fallback still ranks the weakest eligible
  read and trades it inverse. Unaffordable candidates are skipped for the next eligible
  pick. Buying power is fetched before discovery, selection, entry sizing and submission,
  and again for allocation chunks. Missing, non-finite or nonpositive funds block new
  entries rather than substituting a fixed budget. Both tiers require at least one
  affordable whole share at the current quote (using the ask conservatively for shorts).
  Limit sizing uses the buy limit (at least the ask for short sizing). Liquidity,
  spreads, borrow availability and broker restrictions still apply; a daily fill is
  not guaranteed.
- **One trade per market day** (`max_trades_per_day=1`), main and fallback combined.
  Closing early doesn't grant a second trade. The ledger and pending-order checks
  survive restarts. Allocation chunks remain one trade. A ticker the broker rejects
  definitively (for example "no longer easy to borrow") is skipped for the rest of the
  day and the scan moves to the next candidate in the same cycle; there is no
  count-based pause on shorts.
- Every losing MAIN trade tightens the main entry gates one bounded step (relative
  volume, required signals, spread, confirmation score). These `loss_adaptive` gates
  persist across restarts and never loosen; fallback losses do not teach the main
  gates. At the tightening limits the bot keeps trading and `loss_refinement` notes
  that the main gates are at their limits; it does not pause entries.
- Both tiers enter, add shares and replace unfilled entries **only by LIMIT**. Each buy
  limit is buffered above the live ask and each short limit below the live bid (default
  0.5%, rounded to a valid tick); if one share fits at the ask but not the full
  buffer, the buy uses the highest affordable tick in that range.
  Exits are limit orders as well ("Exit orders" below); the only order this strategy
  hands the broker that is not a limit is the protective stop.
  A marketable working entry keeps its place rather than canceling and resubmitting
  the same executable order. If the ask rises above a buy limit or the bid falls
  below a short limit, replacements follow fresh quotes rather than abandoning the ticker when
  its original price cap is crossed. The buffer is per replacement, not a
  cumulative slippage guarantee. Partial fills, fresh
  buying power, and recovery IDs are checked before replacements.
  If the cancel acknowledgement arrives on a later poll during a chase, the
  replacement retains its tier and uses only the unfilled quantity. A reported
  fill, paused account, missing stop coverage or closed entry window does not
  authorize a duplicate order.
  A fill is never guaranteed; limit pricing still requires executable quotes.
  Cancellation races block replacements until reconciled. An uncertain
  submission (such as a timeout) persists `submission_uncertain` in the
  account ledger and blocks further automated orders across restarts;
  inspect broker orders/fills and reconcile before manually clearing it.
- `--no-entries` and reconciliation pauses cancel a still-working entry,
  including after restart; confirmed partial positions remain managed.
  A replacement uses a quote obtained after cancellation. For managed trades,
  exit size is bounded by the unfilled order quantity when chasing, the broker
  position and the ledger's remaining shares. An old order update cannot
  disarm its replacement. A stale nonzero position after all exits have filled
  waits for reconciliation rather than submitting another exit.
  Webull's "ongoing cancellation" means the original order is still being
  reconciled, not that the entire session is blocked. The bot checks the
  tracked order again in the **same** session, with 2–15 seconds of backoff
  between exit attempts, and rereads the broker position before submitting
  the remainder. `exit_delayed` warns after 30 seconds and at most once per
  minute thereafter while it observes the pending position. This is a log
  alert, not a push notification; if it persists, inspect the sandbox orders
  and fills rather than placing a competing exit or clearing the ledger.
- Polling is the default. Optional `--events` subscribes to the selected sandbox
  account and wakes the polling loop on order updates. Only that loop reconciles
  orders; an event cannot override outage or rate-limit backoff.
- **10% protective stop (BOTH tiers):** confirmed priced fills are covered at once by
  standalone Webull `STOP_LOSS` orders, `CORE`, `GTC`, so the broker API handles the
  stop rather than the bot: sell at 90% of the aggregate entry
  average for a long; buy-to-cover at 110% for a short. Tick rounding is toward
  protection. Orders are capped at 199,999 shares each; larger positions get several
  stops with distinct share counts (for example 199,999 + 199,998 + 199,997 + 3)
  because Webull rejects an order identical to a working one ("Duplicate Order").
  A duplicate rejection is retried with a new count up to three times
  (`protection_retry`) before the emergency exit. Partial fills and
  changed average prices update coverage; cancel/rearm introduces a protection gap.
  HTTP 200 is not acceptance: broker working status must reconcile before
  additional allocation/chasing. Any other rejected stop aborts allocation and requests
  an emergency exit; an unknown submission blocks further writes for reconciliation.
  The stop is a stop-market (`STOP_LOSS`) order, the one order this strategy hands the
  broker that is not a limit: it guarantees the trigger, not the fill price, so a gap can
  fill it beyond 10%.
- **Webull limitation:** stops only trigger during regular hours. The whole trading
  window is regular hours, so an accepted CORE stop keeps working on Webull's servers
  even if the bot disconnects. The limitation matters for a position carried outside
  the regular session, which only the bot's emergency bid/ask monitor and marketable
  LIMIT exits can protect. GTC
  expiry/cancellation is reconciled on later polls, not assumed permanent. Gaps,
  halts, outages and execution constraints can cause losses greater than 10%. See the
  [official API FAQ](https://developer.webull.com/apis/docs/trade-api/faq/).
- Protective orders have their own persistent ledger role; the exit
  watchdog never chases them. A timed/emergency exit first confirms cancellation
  and reconciles racing stop fills before submitting the remaining quantity.
  The execution quote and trading session are checked again after reconciliation,
  so a price move or session change during cancellation cannot reuse stale terms.
  Recovery restores stop prices, CORE/GTC settings and client order IDs.
- **Peak exit (both tiers; no profit target).** While a position is open the bot watches for
  the day's peak in the position's direction and exits into it instead of waiting for the
  close. Seven signals are scored together out of 100 points: retracement from the best
  price since entry (22), volume and relative volume fading while price still runs (20),
  RSI (14), candle patterns (14), trend (10), order flow from the Webull book (12) and
  momentum deceleration (8); news adds a bounded adjustment ("Peak news" below). The read
  arms only after a run of at least `peak_min_run_percent` (3%) and 1.5x the recent range
  in the position's favor. It requests an exit when the score reaches `peak_exit_score`
  (62, moved by the persistent sensitivity and raised 4-10 points while the run is still
  healthy: fresh highs, steady volume, closes near the highs), at least three signals are
  individually strong, and that holds for `peak_confirm_polls` (2) consecutive polls; a
  reading 15 points over the bar acts at once. In the last 30 minutes the bar relaxes by up
  to 6 points. Bars, book and volume are optional inputs: below 60 points' worth of usable
  evidence the detector abstains, so a failing feed means "no peak call", never a skipped
  exit, and the closing minute and the 10% stop remain the backstops. A peak exit is logged
  as `exit_triggered ... peak_exit_order: <score, signals>`; `peak_watch` lines show the
  live reading about once a minute.
<a id="peak-evidence-families"></a>

- **Supplementary peak studies (`peak-families-v2`, main and fallback).**
  These are hypotheses, not proven peak predictors. Read these alongside the base
  detector above (including percent giveback, RSI, candles, momentum health and news):

  | Study | Evidence and limits |
  | --- | --- |
  | Market breadth | Fraction of the fixed eleven sector ETFs above their regular-session opens; a sector-participation proxy, not exchange-wide advance/decline counts. All eleven must be fresh. |
  | Sector strength | Mapped sector ETF's return since open minus SPY's same-session return. Explicit mappings in `peakcontext.SYMBOL_SECTORS`; unknown symbols abstain rather than guessing from the ticker. |
  | VWAP extension | Favorable extreme's distance from session VWAP in ATR units, corroborated by a pullback. Requires the session's opening bars, not a clipped rolling-window VWAP. |
  | Prior-session levels | Rejection near the previous completed session's high/low and close. Today's incomplete daily bar is excluded. |
  | Opening range | A failed break beyond the first fifteen regular-session minutes; unavailable before that range completes or if its bars are missing. |
  | Trade tape | Buy share of actual classified prints from the last 60 seconds. Delayed Webull ticks cannot count as current flow. |
  | Liquidity | Widening spreads or declining executable-side displayed depth, accompanied by a pullback. Displayed quotes are not proof of trades or hidden liquidity. |
  | Volatility | ATR expansion against the preceding window, accompanied by a pullback. Compression alone is not treated as a reversal. |
  | Options positioning | Concentration of positive gamma times open interest across at least three strikes in a bounded, near-money, front-expiry sample (up to 20 contracts from one contract page). Tests rejection near the dominant strike, not the sign of dealer inventory. OI is the feed's published inventory statistic, not intraday flow. |
  | Time of day | Prior completed sessions' fifteen-minute reversal frequency, separately after up/down moves. At least ten trials per direction in a time bucket; at most two pages of 1,200 M5 bars. Never uses the current day's later prices. |
  | EMA 9/21 | Price loss, crossover and slopes of the 9- and 21-bar exponential moving averages. At least 21 completed bars; live M1 versus historical M5 horizons are explicitly different. |
  | Structure | Consolidation breaks, failed retests/breakouts and rapid advances that stall; the base detector also checks repeated rejection and lower highs. Giveback is reported in percent and ATR units. Shorts mirror price direction. |
  | Momentum | MACD histogram reversal or divergence at confirmed pivots; extension from EMA50 with a flattening slope; adverse M1 momentum against a favorable completed five-minute trend. Gaps or M5-only data cannot manufacture M1/M5 disagreement. |
  | Participation | Adverse versus favorable candle volume; MFI, OBV and accumulation/distribution divergence between confirmed pivots. Classified prints give counts and mean-size ratios in adjacent 30-second windows when the bounded tick response covers both. |
  | Levels | VWAP anchored to the base of a recent breakout, rejection of a large favorable opening gap, and rejection near the unique highest-volume trade price in the fresh tick sample (not a full-session volume profile). |
  | Liquidity/order flow | Persistent classified buy/sell pressure in both half-minutes, repeated prints at least 3x the sample median size, and same-price touch depletion/refill matched to same-side executions within a 15-second book window. The last is an inference from displayed aggregate size, not order identity. |
  | Regime | Recent versus prior range compression/expansion, volatility-band rejection and signed net progress relative to total price movement. Efficient favorable trends can oppose a reversal call. |
  | Market comparisons | Aligned completed five-minute returns of the held stock and its mapped sector ETF; changes in SPY volatility and stock/SPY correlation in adjacent ten-return windows. The implementation uses sector ETFs, not invented leader or futures prices. |
  | Options/events | Median IV change across at least three identical fresh option contracts sampled 3–10 minutes apart. The [BLS release calendar](https://www.bls.gov/schedule/news_release/bls.ics) contributes bounded risk only in the 30 minutes before a scheduled release **and** during an observed pullback. This is not a comprehensive earnings/Fed calendar. Fresh stock, sector and macro headlines remain a separate news input. |

  Each of the eight families contributes at most its strongest observed study by magnitude;
  the denominator stays eight even when feeds are missing. Together they share a total
  +8/-4-point budget, separate from the existing news amplifier. They cannot create technical votes,
  bypass the existing arming/minimum-evidence requirements, or make a reading decisive.
  `peak_watch` includes study values and `unavailable=...` even when the detector is not armed.
  **The default 3% minimum-run setting remains unchanged**, including its existing
  sensitivity adjustments; extra studies alone would not have armed AVGO's 1.61% run
  at the zero-sensitivity settings used that day.

  The background collector makes at most one refresh batch per minute for the held symbol.
  Prior-session and time-of-day history is cached daily (failed reads retry hourly); the bounded options sample refreshes
  every five minutes. Missing entitlements/SDK methods or failed requests produce
  `peak_context_wait` without blocking orders. Source timestamps expire independently:
  breadth/sector 90 seconds, tape 60 seconds, options 10 minutes, prior-day studies one day.
  The BLS calendar refreshes at most once per six hours on success (hourly retry on failure);
  an unavailable, expired or past event is not used. Only its observed schedule is replayed,
  never a retrospective calendar download. `peak_context_wait` messages also go to the peak
  review log; full exit details are logged while the ledger retains a bounded 600-character excerpt.
  No additional vendor account is required, but Webull's relevant data permissions are.
  Confirm actual availability in the logs; code support does not imply feed entitlement.
- **Exit orders are LIMIT orders priced to fill.** Every regular-session exit (peak,
  closing minute, stop-loss trigger, failed protection, overdue or recovery) is a limit
  priced through the far side of the book: a sell at the lower of the bid and the last
  trade less the collar, a cover at the higher of the ask and the last trade plus the
  collar, rounded to the tick ($0.01 at or above $1, $0.0001 below). The collar is 1% for
  a discretionary exit and 2% for a forced one (stop-loss, failed protection, the closing
  minute, an overdue position). An exit still working after two polls (about ten seconds)
  is cancelled, the fill is reconciled, and it is re-priced from a fresh quote with the
  collar doubled, up to 8%. The replacement is priced before the working order is
  cancelled, and the first price of an exit is taken before the stop is cancelled: with no
  current quote no order is sent (`exit_quote_wait`) and the stop (or the working exit)
  stays in place. If the second quote, taken just after the stop is cancelled, fails, the
  exit goes out at the first price (`exit_quote_reused`) instead of leaving the position with
  neither stop nor exit. A limit priced through the touch fills at the best available
  price in nearly every case, but a fill is not guaranteed: a halt, a broker price band
  (none is documented, so the 8% cap is a judgment) or an empty book can still leave it
  unfilled or rejected.
- **A rejected exit does not leave the position bare or block the close.** The broker stop
  is cancelled before an exit limit is submitted, so the two cannot both fill. If the
  broker definitely rejects the exit, the stop is re-placed on the next poll (on the unsold
  remainder when part of the exit had already filled) and the exit
  is retried after 120 seconds (`exit_blocked` says so); a rejection earlier in the day
  can therefore not stop the closing-minute exit. An uncertain submission (such as a
  timeout) still blocks automated orders until reconciled (`submission_uncertain`).
- **Closing-minute flatten.** If the stop has not closed the
  position, at the last minute of that day's regular session (15:59, or one minute
  before an early close such as 12:59 on a 13:00 close) the bot cancels any working
  entry chunk and the broker stop first, then sells or covers the filled shares with a
  forced LIMIT order (2% collar, widening each re-price; see Exit orders). This applies to main AND fallback. The request starts at 15:59,
  but broker cancellation latency, outages or fills can delay completion; it is not
  a promise of an exact timestamp. A triggered exit persists
  through restarts until fills reconcile, and a position carried from an earlier day
  (an outage or a restart that missed the close) is flattened at the first tradable
  minute instead of being managed as a new trade. A missed prior close is checked
  per symbol; it cannot force an early exit on an unrelated same-day position.

  To investigate an early exit, check the symbol's journal events and compare with
  Webull's order and fill history: `broker_stop_fill` means the broker stop filled;
  `exit_triggered` names a bot-initiated stop, protection failure or peak exit
  (`peak_exit_order`, with the score and signals that fired). The submission line
  (`peak_exit_order`, `stop_loss_order` or `eod_flatten`) shows `type=LIMIT` and the
  limit price, and `eod_flatten` is a timing/recovery decision, not proof of a fill.
- Calendar handling includes DST, Good Friday, observed holidays, early closes
  and verified exceptional closures. Invalid local calendar overrides fail closed
  rather than silently reverting to normal hours. The scan window and the
  closing-minute exit follow each date's real hours (one minute before that date's
  regular close).
- Quote polling while a position or entry is pending is at most five
  seconds apart, or the user's faster interval; the loop also polls every five
  seconds around the open (one minute before to three after) and the closing
  window, even when flat. Discovery remains bounded at 60 seconds.
  API errors and rate-limit backoff override these intervals.
- **Full allocation and affordability:** no share of old or future profits is
  withheld. Buying power is read dynamically before each scan, at selection and
  again before the order, and a candidate whose ask exceeds it is skipped, so the bot
  never reaches for a ticker the account cannot afford. Sizing rounds down to whole
  shares. Whole shares, liquidity and broker constraints still limit actual
  deployment.

### Review loggers (4 of 5, persistent adjustments; three active, peak logger archived)

> **Archived `regular-peak-v3` description.** See "Paper session with two broker brackets" above for installed entry and exit rules. The timings and LIMIT orders below apply only to legacy replays.

On the first `regular-peak-v3` startup, the old win-rate reviews, loss-based gates,
adaptive tightening, take-profit sessions and the superseded execution refinement are
archived INSIDE the account ledger (`review_archives`) and those reviews restart: the
exit policy they measured (a timed market exit) no longer exists, so their 4/5 grades
and the gates tightened by them would not describe the new exits. A ledger migrating
from `regular-close-v2` (the deployed state) keeps its Top Gainer/Loser and Top-3
reviews and levels, with the HIHO entries they already carry, and its profit reserve:
those grade where the pick finished among the day's movers, not how it exited. A ledger
still on `regular-v1` instead resets the Top Mover reviews and reserve, except that its
verified HIHO main-trade **win**, **#22 list hit** and **Top-3 miss** are carried once by
trade ID (the actual fill time, price and P&L unchanged; a historical carry, NOT a claim
that the new strategy was executed or backtested; `historical_carry_unavailable` warns if
the record is missing). Execution history,
fills, active positions, tracked orders and reconciliation pauses are never
deleted; only the old strategy's limit-type pauses are cleared. Subsequent starts
do not reset the reviews. A ledger the loader cannot validate stops startup with
"Equity performance ledger unreadable or belongs to another account; reconcile before
startup". Back up `equity_performance.json` and `bot_state.json`
before deployment (`scripts/deploy-vps.sh` does). Do not erase the ledger or use `git clean` to deploy.

Each logger writes its own rotating file (1 MB, three backups) beside `bot.log`;
every line also still reaches `bot.log` and the journal. Startup logs
`[review_logs]` with the names and directory.

| File | Question | Review |
| --- | --- | --- |
| `win_rate.log` | Did the completed trade (main or fallback) win? | every 5 trades, 4 winners minimum |
| `peak_study.log` | Did the exit land at, or very near, the best price reached after entry? | every 5 trades per tier (main, fallback), 4 minimum |
| `top_mover.log` | Did the main pick finish on its direction's Top Gainer/Loser list? | every 5 graded main trades, 4 minimum |
| `top3_mover.log` | Did it finish in the top 3 of that list? | every 5 graded main trades, 4 minimum |

`strategy_lab.log` is not a review: it is the backtest worker's own log (see
Approved Research Policy).

`win_rate.log` records every completed trade (`trade_completed`, or
`fallback_trade_completed` for the fallback tier), each loss refinement and each
independent batch of five (`trade_performance_review`). Four positive-gross-P&L
trades pass; flat trades count as non-winners. A review line reads like
`3/5 winners; target 4/5; tightened=...; paused=False; main W/T, fallback W/T;
fallback level N/4 (persistent); batch P&L=...; cumulative P&L=...`. A miss
tightens the volume, spread, signal-quorum and confirmation gates one bounded step
when a MAIN trade in the batch lost, and raises the persistent fallback level
(volume floor, relative-volume floor, spread cap; up to four) when a fallback
trade in the batch did not win. A losing main trade also tightens the main gates
by one step of its own. At the main gates' limits another miss does not pause
entries (the line says `main gates already at their tightening limits`), and
management of existing positions is never paused. Batch and cumulative P&L are
logged separately; a 4/5 win rate can still lose money.

### Peak logger (`peak_study.log`) and the exit sensitivity (archived)

> **Archived `regular-peak-v3` description.** See "Paper session with two broker brackets" above for installed entry and exit rules. The timings and LIMIT orders below apply only to legacy replays.

After each session closes, the bot grades every completed daily trade, main and fallback,
against the best price reached after its entry. It reads the trade's one-minute bars from
entry to the close (`peak_bar_extremes`; at most four requests of 1,200 bars per trade, an
hourly retry, four trades per pass) and takes the post-entry high for a long or low for a
short. Only the exit price counts, whichever rule triggered the exit (a peak call, the
closing minute and a stop all score the same). It is a **hit** when the exit is within
`max(1%, 20% of the post-entry high-low range)` of that extreme
(`peak_review_tolerance_percent`, `peak_review_range_fraction`) and a **miss** otherwise,
labelled *early* when the price kept going after the exit and *late* when the extreme had
already passed. A trade still open at the close (`peak_window_missed`) or closed on a later
day is a miss with unknown timing. The bars are trade prints, not executable quotes, and
an exit fill outside the reported range is left ungraded (`peak_review_wait`).

Each tier has its own batches of five with a 4/5 target, logged as `main_peak_review` /
`fallback_peak_review`, for example `0/5 peak exits; target=4/5; early=0; late=5;
sensitivity +0 -> +2 (earlier exits, persistent)`. A batch under four hits moves that
tier's **sensitivity** toward the side that missed more (late misses: earlier exits;
early misses: later exits), by two steps when the lean is three or more and by one
otherwise; a tie goes to the side that left more on the table, and a batch with no timing
evidence changes nothing. Each step lowers (or raises) the exit bar by 3 points and
shortens (or lengthens) the arming run by 10%, up to +/-4. Every miss is written as
`main_peak_investigation` / `fallback_peak_investigation`: its distance from the extreme
against the allowed band, early or late, and the trigger that exited it. The sensitivity is
stored in the account ledger, survives restarts and resets only with the review epoch. At
the +/-4 limit the line says so, and the investigations name what to fix; the Strategy
Lab (below) tunes the base `peak_exit_score` and `peak_min_run_percent` against the same
grading rule. Startup logs `[peak_study_ready] sensitivity main=... fallback=...; reviews
main=... fallback=...; target=4/5 (persistent); ...; exits are LIMIT orders`. The standard
is a target, not a result: a causal exit cannot know the day's high in advance, so
batches below 4/5 are expected until the sensitivity and the lab's evidence settle it.

### Peak news (archived)

> **Archived `regular-peak-v3` description.** See "Paper session with two broker brackets" above for installed entry and exit rules. The timings and LIMIT orders below apply only to legacy replays.

The held stock's exit read also hears the news, from free key-less RSS feeds: Yahoo
Finance headlines for the symbol, and Google News for the macro backdrop (the Fed and
rates, inflation and jobs data, world events such as war, sanctions and tariffs, and
market-mover chatter) and for the stock's sector. Headlines are tagged by keyword
lexicons, weighted by recency (a 45-minute half-life for the stock, 90 minutes for the
macro scope), de-duplicated and combined into a direction-aware pressure: positive when a
reversal against the position is likely, negative when the news supports the run. The
sector is inferred only from the stock's own headlines (the bot holds no sector map).

News can only nudge. `peak.judge_peak` adds up to 12 points toward an exit when the news
threatens the position and takes up to 6 off when it supports the run, only when the price
signals already show strain, and an exit still needs at least three technical signals, so
news never exits alone. `peak_news_weight` (0 to 1.5, default 1.0) scales it; 0 switches
news off. Feeds refresh on background daemon threads (a 3-second timeout; symbols about
every 2 minutes, macro every 15), the signal is answered from the cache and never waits
on the network, and a failing source is backed off for 5 minutes and its headlines are
ignored. Startup logs `[peak_news_ready]` (or `[peak_news_wait]` when the service cannot
start, which leaves the other evidence unchanged). While a position is held `[peak_news]`
reports the cached headline counts and refresh age after a minute and then every 15
minutes, and `[peak_news_wait]` (WARNING) names failing sources at once; all of it is in
`peak_study.log`. The keyword lexicons are heuristics: they miss nuance, Yahoo feeds mix in
peer and market stories, and Google's US edition includes foreign outlets that are
filtered heuristically. The news cannot be replayed historically, so the Strategy Lab and
the execution replay run without it.

### Top Gainer / Top Loser reviews

Two of the three active review loggers grade where each main pick finished among the day's
movers. After each market day's extended close (+5 minutes, until 03:55 the
next trading morning), the bot captures Webull's final Top Gainer and Top Loser
lists once (DAY_1, PRE_MARKET, AFTER_MARKET; up to 200 rows each) into
`data/top_movers/YYYY-MM-DD.json`. A capture is refused if the lists still show
another day's standings. Each completed **main** trade (never fallback) is then
graded on the DAY_1 lists of the day it opened. The $1-$20 band applies to where a
listed move **started**, not where it finished: a returned row's start is its board
price / (1 + its change), i.e. the previous close behind a DAY_1 move, in whole
cents ($1.00-$20.00 inclusive). Ranks count the rows whose move started in the
band, plus the pick itself whenever the bot entered it in the band, so a $19 entry
that runs to $38 is a hit if it holds a place on the list (or in its top 3). A
competitor that started at $15 and ran to $25 counts; one that started at $22 and
fell to $18 does not. These are ranks within Webull's returned board, not
exchange-wide ranks. An unverifiable board (a row without a usable price or change)
is not a miss. Result lines show both prices, e.g. `long 2026-12-14: $1-$20-start
Top Gainer list hit (#1 on DAY_1; started $19.00, board $38.00)`. Both tiers' win-rate
reviews count actual outcomes, including adverse fills outside the quoted entry band.

- `top_mover.log`: did the ticker finish on its direction's list (Top Gainers
  for longs, Top Losers for shorts)?
- `top3_mover.log`: did it finish in the top 3 of that list?

Every five graded main trades form a review with a 4/5 target. Each missed
review raises that logger's level by one, up to 4, and writes an investigation
line (`top_mover_investigation` / `top3_mover_investigation`): where the pick
finished versus who ACTUALLY led the list (the top 5 for the list logger, the top 3
for the top-3 logger) with each leader's move and relative volume, a plain-language
trait for it (volume surge at 3x or more, outsized move of 15% or more), and the
adjustment now in force. Levels persist in the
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

The tightest active cutoff applies. If no main candidate qualifies, the main tier
has no pick and the fallback tier, which these levels do not filter, takes over
from the open once the main review finishes without a pick. Startup logs
`[top_mover_ready] list_level=…/4 top3_level=…/4 graded=… pending=… research_floor=…`.

Research backtest: the research worker replays recorded main rosters (sampled
every 5 minutes) against the archived final lists for all 25 level pairs and
writes `research/top-mover-study.json` (per-day cache
`research/top-mover-study-cache.json`). It recommends a pair only after at
least 10 archived days with picks, when the pair keeps at least 50% of
level 0's coverage, beats its top-3 rate, and does not lower its list rate.
These comparisons use the same sample to choose and score a pair. They are **advisory
only**: they have no independent holdout and cannot set a live floor. Only actual
graded 4/5 review batches change the effective mover levels in this policy. The
archive fills with each nightly capture, so expect `insufficient_data` until
it holds about 10 trading days with picks. Days recorded before the start-price
rule carry final-price live ranks, which the study skips, so it counts only days
recorded since.

Live inputs:
- **Discovery:** before 09:30, Webull's DAY_1 lists still show the previous
  day's standings, so the pre-open scan ranks live on the PRE_MARKET Top Gainers
  and Losers lists and switches to DAY_1 from the open. Final grading always
  uses DAY_1. A live rank uses the same start-price rule: a candidate's place
  among rows whose move started at $1-$20, counting itself, because the bot would
  enter it in the band.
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

The legacy review sections near the end of this file (the actual and fallback
five-trade reviews and the five-session take-profit review) describe direct
callers with regular-session mode disabled. The server command replaces their bracket,
fallback win-review and 30%-session behaviors with the four loggers above.

## Score-First Allocation and Research

The installed command enables `highest_score_priority`, `full_account_allocation`,
`allow_fallback`, `paradox_fallback` and `research_enabled` alongside regular-session mode
(the compatibility field is still named `daily_peak_mode`; it enables the regular-session
strategy, including the peak exit and LIMIT exits).
Main candidates are sorted by their screening scores rather than price or profile
priority. Affordability, quote, confirmation, and tape checks still apply. The
fallback tier is the only relaxed tier. The installed policy pins `scan_lead_minutes=30`
and `fallback_after_minutes=0` even on an upgrade from the older timing settings.
Main always gets the first look.
Neither tier is a proven optimum; a larger window allows more observations, not
guaranteed better fills.

At the bell the first regular-session scan bypasses the premarket discovery cache;
a premarket book cannot authorize a regular-session entry. Main reviews the opening roster first. If the confirmation budget runs out,
`confirmation_budget` means that remaining symbol/profile checks resume on
the next poll using current snapshots, not cached order prices. A main pick
needing double confirmation must pass on **two consecutive polls**. A pending
second check is not a rejection and cannot trigger the fallback. When the pass
finishes without a pick during order hours, `fallback_scan_started` marks the handoff.
Fallback checks that scan and subsequent refreshed rosters, without repeatedly running
main confirmations. A wide spread or inadequate volume can mean waiting much later or
staying flat. The ledger records the handoff date across restarts; it expires next day.
Startup `fallback_policy` reports
`enabled=True inverse=True starts=0m after the open; broker-held 10% stop, no target;
closing-minute exit` with the current volume and spread floors and the persistent
fallback level (which ranks picks and never vetoes them), ending
`pages_per_poll=3; stop_chunks=distinct`; the deploy script requires that ending.
Legacy fallback code and historical attribution are retained for
direct-library compatibility and recovery.

Full allocation uses current broker buying power without a profit deduction.
Before enriching the discovery roster, the bot skips prices above the
current account budget. It rechecks affordability against the quotes when
ranking, and buying power again before submission. A discounted short sell
limit is not treated as a discount on the stock's value.
The ledger persists one
allocation campaign per selected ticker. It sends at most 199,999 shares per
order, waits for priced fills and matching broker positions, refreshes buying
power, and submits the next capped chunk or the exact affordable whole-share
remainder. Limit sizing uses 100% of buying power at the limit price.
Each subsequent entry chunk is also a limit. The final affordable
share can be ordered at the executable ask if the normal buffer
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
`allocation_started`, `allocation_fill`, `allocation_wait`, `allocation_chunk`
and `allocation_stopped` report starting buying power, priced fill dollars,
unused starting budget and campaign age. The unused amount is not a second
broker balance. Missing or wide quotes mean try another eligible candidate
while flat, or wait on the held symbol. A repeated identical allocation wait
is reported at most once a minute. To follow these events without printing
service credentials:

```bash
journalctl -u tradebot --since today --no-pager -o cat |
  grep -E '\[(allocation_[a-z_]+|exit_triggered|exit_reconciliation_wait|exit_delayed|exit_filled|protective_stop_submitted)\]'
```

`recording_gap` is a warning that an observation could not be written. Check
disk space, write permissions and subsequent recordings; a gap is missing
research evidence, not proof that the symbol had no trades.

### Approved Research Policy

Research runs hourly in a separate low-priority process, with API credentials
excluded from its environment. It can only use `ResearchBroker` and isolated
simulation ledgers. It cannot place account orders or purchase data. The active
paper bot keeps managing its orders; research failures do not halt it.
The worker can run outside trading hours, including weekends; it is not a
continuous CPU-saturation loop. The 384 MiB address-space ceiling is retained.
Each hourly `[execution_research]` line in `research/worker.log` includes status, the
data tier, the reason, progress (`have`, `required`, estimated days), the replay and
cache counts, recorded-day and trade counts, audit blockers, and `companion_errors` for
that invocation's Lab/top-mover failures. Zero replays can mean insufficient data
or reused evidence; inspect the reason rather than the timestamp. A crash writes
`research/error.json` (a Lab or top-mover failure writes its own `*-error.json`), and an
exit code of 0 alone does not prove those companion studies succeeded.

The pipeline has two data tiers. The **recorded tier** (below) is what runs here: the bot's
own recordings are the dataset. The **history tier** needs a verified vendor bundle in
`research/history`; when a ready bundle exists it wins, an experiment already in flight
finishes in its own tier, and switching tiers archives the old experiment.

History tier: without an installed timeline the worker skips feature export. With one, it
checks the source hashes and refreshes the export as needed. Standalone `--audit`
and external bundle checks consume existing overlays: if the bundle needs locally
reconstructed features, prepare them first with
`.venv/bin/python -m god_help_tradebot.research --root research --export-features`.
Bar-feature export releases cached inputs between symbols, and replay overlays
stream the feature archive, retaining only the latest nonfuture feature within
five minutes of each requested observation. An empty replay does not load that
archive. These memory improvements do not relax data-quality or promotion requirements.

Execution-rule fingerprints distinguish the new hours, sides, stop and exits. Old pending
research candidates are archived and cannot reuse previously tested holdout
periods. New promotions require evidence under the new rules; existing account
reviews, loss refinements and execution histories remain.

The research replay uses the same regular-session entry gates, full buying power, the
10% broker stop on BOTH tiers, the live peak exit (the replay brokers serve minute bars) and
the closing-minute flatten. Every exit is a LIMIT order that fills only when the replayed
quote crosses it and is re-priced by the same watchdog; there are no MARKET orders. A CORE/GTC stop
can fill whenever the market is open. Broker execution continues during a modeled
client outage; it does not continue through a symbol halt. Stop rejection, partial
fills, trigger gaps and cancellation races have dedicated regression tests. Open
exposure is not turned into a fictitious closing fill at the end of a replay.
On-time exit rates and missed exit windows count BOTH tiers. A completed exit
before the opening session's closing bell is on time (including a 15:59 fill);
an unclosed trade is a miss once that bell is observed. Ending the data before
the bell cannot invent a fill: exposure stays open and cannot qualify a promotion.
Stress tests remain required for promotion.

Replay uses the same dated main-to-fallback handoff and working-limit checks as
the monitor. Quote-only or idle ticks are still processed, but do not rewrite
an unchanged simulation ledger. This does not change the live account ledger.
Replay metrics include `entry_limits` per tier: accepted entry orders, how many
had any fill, and how many filled completely before the tape ended. Chunks and
replacements count separately. These are observed-book simulation counts, not
the probability of a live fill or a reason to promote settings.

The approved, fixed policy permits ONLY:

- `max_limit_slippage_percent`: 0.1 through 0.5 percent.
- `entry_chase_polls`: 1 through 4 polls.
- `exit_chase_polls`: 1 through 4 polls.

**Recorded tier (the bot's own recordings).** No vendor bundle, delisted universe or borrow
history exists here, so the dataset is what the bot recorded itself. The recorder's
`data/YYYY-MM-DD.jsonl` files (one line per poll) are streamed a line at a time, never loaded
whole, into compact copies in `research/recorded/` (`index.json` plus one file per completed
day, fingerprinted by the raw file's hash and kept for 200 calendar days; today's partial file
is excluded). A day is eligible when it holds a regular-session entry attempt with an
executable entry quote. Replays re-execute only the symbols the live bot evaluated at the
moments it recorded, enter longs only (no borrow availability is recorded, so shorts cannot be
validated), and use the recorded held-position M1 bars, volume, news pressure and dated
study inputs when available. They do not reconstruct deeper books, missing options or news.
Each experiment:

1. waits for 10 eligible completed days (`blocked_data`, with an estimate of the trading days still needed);
2. replays the baseline over the newest days until a window holds 58 baseline trades: 20 for
   training (at most 60 days), three walk-forward folds of 10, and a holdout of 8 (`blocked_trades`;
   after a rejected or discarded experiment the holdout must lie after the previous holdout,
   `blocked_new_holdout`);
3. picks at most one single-setting candidate on the training days from `max_limit_slippage_percent`
   0.1/0.3/0.5, `entry_chase_polls` 1/2/4 and `exit_chase_polls` 1/2/4, and searches again only after 5
   more verified days when nothing qualified (`no_supported_refinement`);
4. validates it: no worse than the baseline on every fold, on the holdout and in each of the six
   stress scenarios, with at least 5 bps of the baseline's traded notional as out-of-sample gain, a
   positive lower bound on a seeded 95% bootstrap over at least 10 out-of-sample days (resampling
   whole days) and more days improved than worsened. Every stage also keeps the existing net P&L,
   drawdown, loss-severity, win-rate and on-time-exit criteria, and **a setting that fills fewer
   trades than the baseline never qualifies**, because fills outrank profit here;
5. waits for a forward shadow of 8 paired trades on days after the window (`awaiting_forward_shadow`,
   rejected after 60 days) and for 5 recorded days since the previous execution change
   (`blocked_interval`);
6. writes `promotion.json`, which carries all its evidence so the bot re-derives every gate before applying it.

The bot applies it only while flat. Its first 8 live trades are a probation: a net loss after
modeled per-share fees, or a closed drawdown above the baseline's worst, triggers a persistent
rollback (`research_rollback`, `research/rollback.json`) and that version cannot return; otherwise
the promotion is confirmed. A promotion the bot never applies is withdrawn (`promotion_unapplied`).
Every finished replay is cached in `research/replay-cache.jsonl`, keyed by the day's hash, the full
configuration (so a Lab-applied peak value can never reuse a stale replay), the stress scenario and
the execution rules, so a run that spends its 240 second budget stops (`blocked_replay_budget`)
and the next hourly run continues. At one or two trades a day, 58 baseline trades take roughly 30 to
60 recorded trading days, and the shadow adds about 8 to 10 more plus the 5 day interval: expect two
to five months before a first possible execution promotion. Promotions are rare by design and "no
change" is the expected outcome. The compaction and entry-chain assumptions are untested on
real recorder files until the first compacted days appear, the 8-trade probation is noisy, and the
bot does not rotate the raw recorder files, so keep an eye on `df -h`.

History tier: training requires at least 100 completed trades. The frozen candidate must pass
three chronological validation windows, each with at least 50 completed trades,
then an untouched holdout with at least 30, then at least 30 paired forward
shadow trades from observations AFTER candidate selection. Net P&L must be
positive and improve after modeled costs; drawdown and loss severity must not
worsen. Win rate and the fraction of attempts fully exited before the opening
day's closing bell must not worsen either. Missing metrics cannot qualify a
promotion. The holdout also faces wider spreads/slippage, partial/rejected fills,
native-stop rejection, outages and unavailable borrow. Missing data/depth and unfinished exposure are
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
quote needs a fresh source timestamp and executable whole-share depth on both sides.
Without a trade print, only explicitly identified Webull depth with a matching
midpoint reference qualifies. That midpoint is not a trade or fill; simulated stops
use bid for longs, ask for shorts. Old generic midpoint records remain excluded.
Repeated observations of the same
book do not replenish liquidity. Winning trades do not count as losses in the loss-severity metric.

Policy, dataset fingerprint, stage checkpoints, reports and candidate settings
persist under `research/`. A candidate freezes its dataset through holdout and
shadow validation. Subsequent generations require a new dataset identity and
holdout data later than the previously tested period. Core strategy changes
invalidate prior execution evidence rather than bypass the gates.
An error-free training grid with no suitable candidate is reused on identical
inputs (`unchanged_training_no_match`). An error-free, nonqualifying shadow
comparison is reused until its inputs change (`unchanged_forward_shadow`).
Execution errors are not reusable negative evidence. On a nonempty dataset
the audit still reads and hashes input files; skipping a replay is not zero I/O.

Automatic promotion is applied only when the account is flat with no tracked,
pending, allocation or remote working orders and no reconciliation pause. It
changes only the three permitted settings and persists its prior settings in
the account ledger. History tier: after 30 closed post-promotion trades, negative P&L after
modeled per-share fees or worse closed-trade drawdown than the shadow baseline
triggers persistent rollback (the recorded tier uses the 8-trade probation above).
A rolled-back version cannot immediately return.
Rollback waits for flatness and does not alter management of an open position.

### Strategy lab and `strategy_lab.log` (fixed-policy audit; peak tuning archived)

> **Archived `regular-peak-v3` description.** See "Paper session with two broker brackets" above for installed entry and exit rules. The timings and LIMIT orders below apply only to legacy replays.

The same research worker also runs the **strategy lab** every time it launches (on
the first tick after the bot starts, then hourly). It does not wait for the
market: weekends, holidays and nights are treated like any other day, because it
works on bars that are already stored. Its input is the bar archive the history
collector keeps under `research/webull/bars` (targets: five years of daily bars and
up to 180 days of M5/M1 bars, subject to actual coverage); the lab itself never downloads or buys data and has no
credentials. Each run:

1. Ranks the four main screens first, then the weakest inverse fallback if no
   main candidate qualifies. The daily opening print is a selection proxy, not
   a reconstruction of the 09:00 scan. Lab v6 reports `selected_days` for main,
   fallback when needed, and the independent fallback comparison. Daily OHLC
   cannot establish a later executable limit fill before the deadline, so these
   are selections, not trades, win rates or compounded P&L. Affordability is
   checked against a fixed $100,000 simulated starting budget.
2. Replays ranked candidate samples with the fixed 10% stop and timed exit on M5,
   and separately on actual M1 RTH bars (`m1_precision`, `[lab_m1]`). Each sample
   uses the initial simulated cash budget, not a shared portfolio or live balance.
   The opening main/fallback rosters are a proxy. Without a recorded discovery
   roster and book, the Lab cannot infer which new inverse pick the live scanner
   found at 10:15 or how later cancel/replaces filled. Only the execution replay
   can evaluate those observations.
   The decision bar's open proxies the limit reference; only the immediately
   following bar's open strictly inside the limit, with modeled slippage still
   inside or at the limit, can model an entry. A wick, missing bar or closing
   bar is not evidence of an entry. A skipped sample is unresolved, not proof
   that a live order would not have filled.
   **Precision matters:** M5 cannot resolve
   15:59, so it exits at the final M5 bar's OPEN (normally 15:55), excluding the
   future range of that bar. M1 exits at the observed closing-minute OPEN
   (normally 15:59, 12:59 on a 13:00 early close), not that minute's eventual
   high/low/close. Bar prices are not executable quotes.
   Sparse or missing M1 history does not disable the daily or M5 studies.
3. Grades the available samples under all stress scenarios on a full pass. The
   displayed scenario rotates by Eastern day, reusing those saved summaries
   when inputs are unchanged rather than rereading bars. The scenarios are
   `baseline`, `wide_slippage` (0.35% per side), `borrow_denied` (30% of shorts
   refused), `late_entry`, `bootstrap` (200 resamples), `recent_regime` (latest 40% of
   days) and `gap_through` (stops fill at the touched bar's worst price; losses
   can exceed 10%).
4. **Peak-exit study (`lab_peak`).** Replays the peak detector (`peak.py`, the code the bot
   runs) over the same main and fallback samples, once with the configured
   `peak_exit_score` / `peak_min_run_percent` and once for each bounded neighbour
   (score +/-2, 4, 6; minimum run +/-0.5, 1.0; clamped to 50-80 and 1-5). Each exit is graded
   with the peak logger's own rule (`state.peak_allowed_percent`: within the larger of 1% and
   20% of the post-entry range of the extreme) and by net return after the modeled costs and
   the 10% stop. The earliest 60% of days only choose one candidate. The later days, which that
   choice never saw, are split into three walk-forward folds and a final holdout, and the
   candidate must show: at least 150 samples over 30 days; a gain of 1.5 hit-rate points or
   0.15% mean return without trailing by more than 0.5 points / 0.05% on the other; no fold or
   holdout more than 2 points / 0.25% behind; a day-clustered bootstrap (400 resamples) whose
   5th percentile is positive on one metric; no worse than the configured settings under wide
   slippage, late entry, gap-through, borrow-denied and the recent regime; and no veto from the
   observed one-minute tape (which can veto, never promote).
5. **Publication.** The same candidate must qualify on two runs with genuinely new data (a
   re-read of unchanged pages never counts), changes are at least three days apart, and a
   published pair is withdrawn after two new-data runs in which it is no longer non-inferior.
   A bar-study qualification is now a **proposal**, not permission to change live settings.
   It must also pass the first 20 eligible recorded days strictly after the proposal date,
   with at least 20 baseline and candidate trades, positive paired-bootstrap lower bound,
   the execution research effect-size gate, non-inferiority in both ten-day halves, and all
   seven execution stress scenarios. Fewer fills, missing peak observations, or a recorded
   price path that ends before a candidate exit veto promotion. The window freezes once
   selected, including its file fingerprints; changed or missing files reject the evidence.
   A failed candidate cannot retry against a more flattering later window.
   Completed replays are cached within the existing lab time budget. `lab_forward` and
   `recorded_forward` report waiting, resuming, rejected or passed. This confirmation is
   long-only (there is no recorded borrow evidence), not proof of short execution quality.
   Only after both gates does `research/lab-findings.json` carry `parameters` (`peak_exit_score` and
   `peak_min_run_percent`, both or neither; `{}` means "use the configured values"). The default
   is no change: most runs publish nothing, and `lab_decision` says why in words. The lab can
   never change the stop, the closing minute, the LIMIT-exit pricing or any other setting, and
   the worker always hands it the configured baseline, never its own published values.

New recorder rows carry `peak_inputs`: completed M1 bars with their real volume, source-dated
context and direction-aware news. Unchanged bar windows are omitted from subsequent rows and
restored causally during replay. Compaction v3 records `peak_source_polls` per completed day.
The prospective report sums these as `observed_source_polls`: counts of polls containing each
source, **not** independent samples or proof of that source's predictive value. Invalid inputs
are counted as `bad_peak_input`; future bars are rejected. V1 observations remain readable
for diagnostics but do not count as v2 evidence. Missing, stale or old-rules held-position
inputs are reported as `peak_input_gaps` and cannot support a promotion. Historical bar-only lab replays use the same bar-derived
studies but cannot reconstruct missing news, book, breadth, sector, options or seasonality.
Lab v10 and execution rules v16 invalidate incompatible cached research and findings.
The review epoch and account ledger are retained: this release does not erase trading history.

`strategy_lab.log` sits beside `bot.log` (the worker writes it; rotating 1 MB, three
backups) and records every step in plain words with a tag: `lab_start`, `lab_reuse`,
`lab_affordability`, `lab_selection_signals`, `lab_data`, `lab_progress`, `lab_main`,
`lab_fallback`, `lab_coverage`, `lab_recent`, `lab_m5`, `lab_m1`, `lab_stress`, `lab_peak`,
`lab_decision` and `lab_limits`. `lab_coverage` reports on how many
market days main or fallback had an affordable opening pick; the gap is the days the
bot would have stood down. When the archive has too little data
it says so (`waiting for data`) instead of guessing. A run has a 300 s budget and keeps its
progress per symbol in `research/lab-cache/` (each file capped at 16 MB), printing
`[lab_progress]` every 15 s; one that reaches the budget logs a warning `lab_decision`,
publishes nothing and resumes at the next launch, while an unchanged archive is answered from
the cache.
Same-day launches normally skip archive inventory
for six hours. A new Eastern day checks page paths, sizes and modification times;
ordinary page changes may wait up to six hours. Rules, configuration, cash,
calendar changes and newly eligible daily bars can invalidate evidence earlier.
`generated_at` is report time; `evidence_at` is grading time. Neither is the last
market observation: check the actual coverage dates and `evidence_reused`.
Machine-readable results are in `research/strategy-lab.json` (report),
`research/strategy-lab-state.json` (run history and the promotion state) and
`research/lab-findings.json` (what the bot reads); a failure is written to
`research/strategy-lab-error.json` and `research/worker.log` and never touches the bot.

The bot reads `lab-findings.json` at startup and every 10 minutes and logs
`strategy_lab_report`. A published `peak_exit_score` / `peak_min_run_percent` pair is validated
(current version and epoch, both values finite and inside the lab's bounds) and applied only
while the account is flat, or at startup before anything has traded; it logs
`strategy_lab_applied` with the hit rate and mean return it was chosen on. A later finding that no longer
publishes a setting returns it to the configured value. The lab archives old
state/report/findings under `research/reports/` when its rules change and starts a new history.
Execution fingerprints and top-mover study fingerprints change as well,
so old candidates or cached recommendations cannot be applied. Raw bars,
recorded observations, final mover lists and licensed historical data are kept.
Do not clear them: the new policy can replay existing evidence without pretending
the old policy's grades belong to the new one.

Known limits (also logged on every run): signals are rebuilt from bars only (no
historical news, analytics, order book or quotes), so the peak replay runs without the detector's
flow and news signals, with `confirm_polls=1` and no logger sensitivity, and on five-minute bars
where the live detector reads one-minute bars; daily prices are
forward-adjusted (historical affordability is approximate) and the symbols were
collected because they recently moved, which favors survivors; intraday history
covers only about 180 days; the live fallback requires a completed main review and an
executable book. The archive is also a backfill that is never refreshed: a
symbol's newest bar is the day the collector first saw it (`lab_data` prints the
archive's first and last dates). The 180-day intraday study window ends at the
newest eligible daily archive date, not the current wall clock. A publication is a bounded
change to two settings, backed by strict gates, not a promise of profit; expect most runs to publish nothing.
Bar studies do not model broker queues, limit chases, historical margin
requirements, fees or partial fills. The credential-free worker never reads
or trades the live account. Coverage keeps growing after deployment;
`waiting_for_data` and `insufficient_data` are honest outcomes, not successful backtests.

Watch it with:

```bash
tail -n 40 /root/God_Help_TradeBot/strategy_lab.log
journalctl -u tradebot --no-pager --since "1 hour ago" | grep -E "strategy_lab_report|research_wait"
grep -F '[execution_research]' /root/God_Help_TradeBot/research/worker.log | tail -n 2
```

### Historical Data Is Required

The history tier does NOT claim that five years of full-session data are currently
available, and none is supplied here. Without a verified bundle in `research/history/`
the pipeline runs on the recorded tier described above; with neither enough recorded days
nor a bundle it reports `blocked_data` and does not promote anything.
Supply licensed, point-in-time JSON/JSONL datasets under `research/history/`.
No external download or paid subscription is performed automatically.

Webull minute-bar collection respects its rolling 180-day retention window,
calculated in UTC so DST cannot move a cursor outside the limit. Existing
expired cursors and explicit retention-limit rejections are marked
`retention_limit_reached`, not retried forever. Daily bars retain the five-year
target. Collected price bars and reconstructed features alone are still not a
complete executable strategy dataset; more frequent runs cannot replace
missing historical quotes, signals, universe, or borrow evidence. The strategy
lab described above is deliberately separate from this promotion pipeline: it
works on whatever bars are archived, so it is a calibration aid rather than a
certification, and it can only move the two peak-exit settings inside fixed bounds (never the
stop, the closing minute, the exit pricing or any execution setting).

Obtain a licensed export and verify the provider, coverage statements, export
reference and file digests against trusted originals. A hash detects changes;
it cannot establish whether a vendor actually covered delistings or actions.
Do **not** fill in the declarations below just to clear a blocked audit.
The source directory needs `manifest.json` and dataset-local members:

```json
{
  "dataset_id": "unique-immutable-dataset-id",
  "source": "licensed point-in-time vendor/export",
  "source_ref": "<verifiable export or receipt ID>",
  "point_in_time": true,
  "includes_delisted": true,
  "corporate_actions_complete": true,
  "files": ["history.jsonl"],
  "universe_file": "universe.json",
  "corporate_actions_file": "actions.json",
  "sha256": {
    "history.jsonl": "<SHA-256>",
    "universe.json": "<SHA-256>",
    "actions.json": "<SHA-256>"
  }
}
```

Both reference files must identify `source`, `source_ref`, aware `retrieved_at`,
inclusive ISO-date `coverage_start` and `coverage_end`, `complete: true`, and
`records`. Universe evidence also declares `point_in_time` and `includes_delisted`;
rows give `symbol`, aware `available_at`, `listed_at` and optional `delisted_at`.
Action rows give `symbol`, aware `available_at` and `effective_at` and either
`type: "split"` with `ratio` or `type: "dividend"` with `amount`. An empty
covered actions file asserts verified **no events**, not unknown coverage.

Each step has an aware `time`, candidate `snapshots`, executable `quotes` with
`symbol`, aware source `asof`, observed positive `bid`, `ask`, `last`,
`bid_volume` and `ask_volume`, and per-symbol `confirmations` keyed by
`bullish`/`bearish`. Confirmation records need explicit `asof`, `score`, `passed`,
`signals_present`, and the observed capital-flow, analyst, news, pattern and
orderflow fields. Unknown signal groups remain absent. A book older than 30
seconds, future-dated, crossed, synthetic or lacking whole-share depth on
either side is not executable. Use `borrow: {"TICKER": {"shortable": false,
"asof": "<aware timestamp>", "source": "<desk/export>"}}`; an optional
`expires_at` can shorten the 24-hour maximum. `false` means observed denial;
missing evidence or a bare `shortable` flag cannot authorize a short. A known
book or borrow observation can carry forward only while fresh, never backward.
`halted` symbols and verified corporate actions still constrain the replay.

Audit normally requires five-year coverage and at least 1,000 distinct trading
dates (or the documented, verified maximum-available exception, at least 90
dates), recent data, listing intervals including delisted securities, and observed signal and
quote-depth data. The bounded in-memory dataset limit is 128 MB; larger datasets
need a partitioned/streaming provider before use. Forward recorder files alone
are not a five-year historical universe. On a 1 GB VPS, large research should
run on a separate machine using the same isolated artifacts. POSIX workers
also cap their address space at 384 MB; larger jobs fail closed rather than
claiming successful validation. A worker killed externally may leave its
lock file; verify no research process is running before removing that lock.

Check a **local** bundle without installing it. Only after verifying its
provenance and passing the check, use `--install` to audit a staged copy and
install it under `research/history`. It refuses to overwrite an existing
history directory; do not delete existing history just to bypass this check.

```bash
.venv/bin/python -m god_help_tradebot.history_bundle --source /path/to/licensed-bundle --root research --hashes
.venv/bin/python -m god_help_tradebot.history_bundle --source /path/to/licensed-bundle --root research
.venv/bin/python -m god_help_tradebot.history_bundle --source /path/to/licensed-bundle --root research --install
```

Read-only audit of installed data (writes only isolated research reports):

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

With research enabled, the bot collects Webull historical bars for observed
tickers. Every five minutes it seeds up to 20 discovered movers
(prioritizing main contenders and the weakest eligible natural reads) plus the symbols of its 20 most recent trades, keeps at
most 400 symbol/interval series and observes the same shared request cooldown
only when no position or pending order needs management. New admissions reserve
12 series slots for M1, leaving 388 for daily/M5 without evicting populated
legacy series. With all queues pending, bar slots rotate **3 daily : 2 M5 : 1 M1**;
adding M1 does not increase the total request rate. A series that fails four times is parked for 24 hours so it
cannot starve the others, and a malformed bar is dropped, never repaired. The
archive therefore fills over days at that one-page-per-minute pace; the strategy
lab reads whatever has been collected. Each series is a backfill that starts when
its symbol is first seen and walks backward, so it is never refreshed with later
days; new symbols keep joining until the series cap or the storage cap is reached.
Minute and daily series share the same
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
requests omit intraday session filters; M5 uses PRE/RTH/ATH/OVN and M1 requests
delayed RTH bars only.

Daily bars are forward-adjusted and remain broad price context; they are never
substituted for intraday executable bid/ask data. Collected M5/M1 bars are likewise
price history, not historical orderflow, borrow availability or a delisted
universe. `research/webull/price-context.json` provides observed close-price
drawdown and bar-range diagnostics, explicitly NOT a full strategy backtest.

State, cursors and deterministic pages persist under `research/webull/`.
`coverage.json` reports gaps and per-series status. Permission errors stop a
series without buying a subscription; 429 errors wait at least five minutes.
A 512 MiB raw-bar storage cap stops further collection rather than filling
the VPS disk. M1 is capped at 64 MiB and cannot consume the last 8 MiB of the
shared budget. Current-ticker coverage has survivorship bias and cannot certify
historical universe completeness.

Bounded read-only collection with an explicit symbol:

```bash
.venv/bin/python -m god_help_tradebot.webull_history --symbols AAPL --timespan M5
.venv/bin/python -m god_help_tradebot.webull_history --symbols AAPL --timespan M1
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
suffix) and `[account_buying_power]` (current sandbox buying power).
Buying power is re-read from Webull before every scan and every
follow-up order chunk; it is never cached.

## 5. Run it

```bash
source .venv/bin/activate
god-help-tradebot
# or: python -m god_help_tradebot
```

The service writes to `bot.log`. The four review loggers (`win_rate.log`, `fallback.log`,
`top_mover.log`, `top3_mover.log`) and the strategy lab (`strategy_lab.log`) write
beside it. Stop with `Ctrl+C`.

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

For an existing VPS, use the pinned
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
  git show "${rev}:scripts/deploy-vps.sh" | TRADEBOT_ARCHIVE_LOGS=0 bash -s -- "$rev"
)
```

The [updater](./scripts/deploy-vps.sh) builds the pinned wheel and import-checks
every module of the new release before stopping the service (a failure there
leaves the running bot untouched), checks for active or unresolved ledger state,
backs up the ledger and configuration, fast-forwards local `main`, and installs
that exact wheel.
It preserves recordings and accounting and backs up the small research state/report
files. By default, an epoch change automatically archives the named application
logs (`bot.log`, the review logs, `strategy_lab.log` and the superseded
`peak_study.log`, `trade_accuracy.log`, `main_peak.log` and `fallback_peak.log`) and their numbered
rotations to the release backup's `logs/` directory
while the service is stopped; `research/worker.log` is archived too. The epoch
comparison is read from the new release's source before the service is stopped. Use
`TRADEBOT_ARCHIVE_LOGS=1` to force a fresh operational log set or `=0` to retain
the current files. For the change to `dual-session-v4`, the commands here
use `TRADEBOT_ARCHIVE_LOGS=0`. The review batches restart inside the ledger
while the service continues appending to the same log files.
Explicit archiving also covers both Webull SDK log families. The bot exits any open
position at market in the closing minute, but a position can still be open after an outage,
so check the sandbox for positions before
any deploy; the updater refuses while its ledger shows one. The system journal, raw research data and order/fill records are never
cleared. Startup is checked against
the new systemd invocation, not old logs. If a step after stopping fails, inspect
the service and the printed backup path before restarting; readiness is not
assumed. This is not a first-time installer or a broker flatness check.

To deploy while any session accepts orders (including the regular 09:30 session),
prefix the updater with `TRADEBOT_DEPLOY_WHEN_FLAT=1`:
`git show "${rev}:scripts/deploy-vps.sh" | TRADEBOT_DEPLOY_WHEN_FLAT=1 TRADEBOT_ARCHIVE_LOGS=0 bash -s -- "$rev"`.
It still refuses unless the ledger has no active position, order, allocation,
pause or uncertain submission, and it re-checks after stopping the service (an
entry placed meanwhile restarts the old service and aborts). The bot resumes
from its saved state with today's entry allowance intact.

To inspect just the new service invocation after the updater reports success:

```bash
systemctl show tradebot --no-pager -p ActiveState -p MainPID -p NRestarts
invocation="$(systemctl show tradebot --no-pager -p InvocationID --value)"
journalctl --no-pager "_SYSTEMD_INVOCATION_ID=$invocation" |
  grep -E '\[(account_ready|regular_session_mode|entry_chunk_policy|account_buying_power|daily_reviews_ready|fallback_policy|review_logs|top_mover_ready|bracket_exit_ready|reach_gate_policy|historical_trade_carried|historical_carry_unavailable)\]'
```

Review the fresh startup lines for `account_ready`, `regular_session_mode` (it must say
`CORE MARKET entries from 09:30 ET; cutoff 09:33, extended to 09:35 only after an entry share-limit rejection`
and `MAIN holds a broker CORE GTC +30% take-profit and 10% stop-loss on every filled chunk`), `entry_chunk_policy` (`initial_cap=199999; definite share-limit reductions=6; displayed_share_cap=disabled (both tiers);`),
`account_buying_power`, `fallback_policy` (`market_only=True`),
`review_logs`, `top_mover_ready`, `bracket_exit_ready`, `reach_gate_policy` and any errors. The updater checks
these markers itself before reporting success. Do not print the service environment:
it contains credentials. Systemd's journal is shared with other services;
do **not** use a global journal vacuum to clear only bot logs. The invocation
filter above shows just the fresh run without deleting unrelated history.
Starting the service outside the trading window arms it for the next trading
morning; it begins scanning 30 minutes before that day's open (09:00 ET on a
regular day) and trades from the open, but entries and fills still require valid
data, eligibility and strategy gates.

Read the loggers any time (the files sit in the service's working directory):

```bash
cd /root/God_Help_TradeBot
ls -l bot.log win_rate.log top_mover.log top3_mover.log fallback.log strategy_lab.log
tail -n 20 win_rate.log top_mover.log top3_mover.log fallback.log
tail -n 40 strategy_lab.log
```

`strategy_lab.log` can stay empty or missing for a few minutes after a restart: the
worker launches its first pass shortly after startup, and a pass is skipped while
the archive has no new data.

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

The installed strategy grades main and fallback adjustments on separate batches
of five distinct trading sessions per tier. Two or more net misses in a main
batch permit one bounded adjustment to volume, signal count and confirmation.
A failed fallback batch raises the emphasis on liquidity and costs. Neither
change reinstates a spread ceiling or reduces the allocation. Adjustments
persist across restarts. The bot still attempts daily participation when flat.
Missing execution prices or disappearing positions without matching fills
require reconciliation before the bot can grade the trade.

Keep and back up the ledger across updates. Do not delete it when resetting the
paper account or changing account IDs; reconcile/archive it deliberately first.
The installed research worker runs independently of the actual-trade reviews.
Five trades are a very small sample. A review cannot establish future win
rates or profitability. The ledger reports gross P&L before fees and borrow
costs. Review diagnostics show modeled fees separately.

### Fallback five-trade review (legacy library mode)

The remainder of this subsection describes legacy library behavior. The
installed paper strategy includes fallback trades in `win_rate.log` and also
grades them in `fallback.log` under the current net-win and expectancy rules.

New long and short fallback entries are tagged at order tracking and counted
only once their fills reconcile and the position is flat. Previously untagged
trades are not guessed or imported. `fallback_trade_completed` logs each
trade's gross realized P&L. `fallback_performance_review` logs each group of
five fallback trades, the number of winners, batch and cumulative fallback
P&L through that batch, and the current tightening level. A 4/5 batch can
still lose money, so check both figures.

A score below 4/5 raises the fallback quality-preference level by one, up to four.
In the installed strategy, volume, relative volume and spread thresholds only
rank fallback picks; they never impose a spread veto. Both entry tiers remain
uncapped after a loss or restart. Good batches retain the current level. Legacy
library modes may still enforce their configured caps. This review does not
itself pause entries. Fallback trades still count toward the separate all-trades review.
History and tightening survive restarts and upgrades as long as the account's
`equity_performance.json` is retained and backed up. These tighter filters are
a heuristic, not evidence that future trades will be more accurate.

### Five-session take-profit review (legacy library mode)

The opening bracket strategy uses its own target metrics in the execution lab.
The notes below apply to direct library callers with peak mode off.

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
invalid symbols wait for a later pass. The installed bot budgets depth calls across
execution and research. While flat the opening scan reserves 12 calls at the bell,
releasing one every five seconds down to three, still within 29 calls per rolling minute.
A depth HTTP 429 pauses that endpoint for 60 seconds,
not independent order reconciliation. Other loop-level rate limits back off
for 5, 10, 20, 40, then at most 60 seconds (legacy: 300 seconds); this does not count toward
the fatal consecutive-error halt. Other errors still use the normal halt/restart
guard. `entry_blocked` events include a concise rejection reason.

### Legacy library price-priority ranking (not the installed regular-session ranking)

Direct library callers can set `account_price_priority` to `true` to ignore the legacy
`min_symbol_price` / `max_symbol_price` interval and fixed dollar-risk/value caps.
With `highest_score_priority` off, normal candidates are ranked by descending stock
price, then screen score, while retaining confirmation, trend, spread, volume, timing,
and recovery gates. The
bounded discovery scanner is not an exhaustive scan of every US stock.
The installed regular-session strategy pins both flags on: it ignores the band
but ranks main candidates by score, never by share price. The legacy band remains
available to library callers with `account_price_priority` off.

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

In this legacy mode the fallback retains its relaxed filters and first-hour/tape
protections. (The installed daily strategy's fallback is described above: it opens
from the regular open after a completed main review and uses the tape only to break ties.)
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
  sandbox fill, and a limit order can remain unfilled.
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
- Legacy mode (peak mode disabled; direct library callers only. The installed command
  uses the regular-session rules above, where every exit is a LIMIT order). Entry cutoff
  (one minute before close) and CORE market close are separate.
  In legacy mode all monitor entries, take-profits, stops, flatten orders, and exit retries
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

- The strategy requires affordable $1-$20 entries with no hard spread cap on either tier.
  Low-priced stocks can gap or have very little executable depth. The strategy retains pre-pop
  tie priority, a momentum chase cap except for volume-backed continuation, normal confirmation gates,
  and separate fallback competition from 09:45 ET. A missing setup triggers
  mandatory participation at 11:00 ET, subject to execution safety and book availability.
- Main uses the broker +30% / -10% pair. Fallback uses +4% / -2%. Closing-minute
  liquidation starts at close minus one minute, including shortened sessions.
  Cancellation and execution can take longer than that minute.
- Short direction survives saved-state recovery. Cancellation must be
  confirmed before replacement; a fill racing cancellation blocks replacement.
- Study results are simulations. Recorded confirmations, observed depth and
  fixed dates help test decision quality. A replay cannot reproduce the
  exchange order queue or guarantee a fill. Holdout periods, prior-session
  inputs and limited candidate searches reduce overfitting risk.
- Observe `quote_rejected`, `spread_rejected`, `exit_liquidity_wait`, and
  `cancel_pending` logs when reviewing paper runs. Do not treat entries submitted
  without displayed size as proof of available execution liquidity.

### Archived limit-order execution and scan capacity (legacy mode)

- Entries and exits are limit orders, not market orders. A buy never pays above its
  working limit; a short never sells below it, so a fast move can leave an entry
  unfilled. `entry_chase_polls` governs entry cancel/reprice attempts and
  `exit_chase_polls` exit re-pricing (each re-price widens the exit collar; see "Exit
  orders"); a replacement requires confirmed cancellation. Existing spread, depth, sizing and direction
  gates remain in force. The protective stop is a separate stop-market order.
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
