# Reading the selection diagnostics

The execution researcher and Strategy Lab include the same shadow report under
`parallel_research.selection_diagnostics`. Its source is `research/shadow/summary.json`.
All fields are descriptive. They grant no promotion credit and never write to the
strategy, signals, order queue, repair policy or performance loggers.

## Candidate coverage and opportunity costs

Each of `main_long`, `main_short`, `fallback_long` and `fallback_short` has a separate
entry under `cohorts`. Read the sample counts before comparing outcomes.

* `observed` counts the pre-book leader, ranks two and three, lower ranks and
  controls when available. Main controls failed the range screen. Fallback
  controls include retired paradox picks and nominees outside the joint top
  three, reported separately. The sampling unit is one nomination per group
  and session. The earliest scan wins. A fixed hash breaks ties using only
  session, direction, tier, group, instrument, setup and rank. Neither outcomes
  nor book availability can change the choice. These observations cover the
  existing roster only. An unobserved stock has no inferred outcome.
* `after_entry` holds explicitly marked post-entry observations. `other_tier`
  compares the paper outcome to the earliest joint leader of the opposite
  strategy. A later peer remains a separate post-entry scenario. This comparison
  cannot establish that a second trade, an earlier entry or the same result at
  full size would have been possible.
* `paper` links each paper fill to the first recorded joint nomination of the
  same symbol and direction by fill time. Entry comparisons start at the first
  observed executable quote and use the existing 5, 15 and 30 second delayed
  paths. Earlier and later are relative to the paper fill. Gains and losses
  compare target outcomes to the first shadow entry on matched paths.
* The paper funnel distinguishes the take-profit trigger from achieving the
  whole-position gross target. The fraction of target retained across misses
  gives zero credit to stops and nonpositive or non-closing exits. Attribution
  flags timing, execution, alternative selections or unavailable evidence as
  possible explanations. Matching a name and timestamp cannot prove causality.

Missing paths, stream interruptions, missing short availability, absent
subscriptions and stale quotes cannot become hits. Sampled one-share paths
with modeled costs and gross account returns have different meanings.

## Detecting deterioration

`deterioration` uses observed paper results after the finalist plan lock date.
A group enters `watch` if the most recent five observations have negative average
gross return below the preceding five, together with fewer targets or more
stops. The supervisor shows this as an informational finding. Paper observations
can still inform this check while shadow data is pending. Sparse cohorts stay
in collection. An absent warning cannot establish good performance.

## Comparing competing rankings

`sealed_blocks` verifies frozen forecasts and checksums for completed 20-session
blocks. Partial blocks remain excluded. Comparison rows require three measured
alternatives. The report keeps the two directions and two strategies separate.

* `market` groups performance using completed 09:00–09:30 Eastern five-minute
  prints from both SPY and QQQ. Incomplete inputs remain unknown. The labels
  describe retrospective premarket conditions only. `paper_context` separately
  counts observed paper results under those conditions.
* `redundancy` measures within-slate correlation for remaining movement, safety,
  persistence and retention. A flag requires at least 20 measured dates and
  absolute correlation of 0.90 or higher. This is a diagnostic for overlap.
* `contributions` compares the same fixed equal-weight score with each component
  omitted in turn. It counts changed picks and blocks with improved targets and
  net returns. This is a sensitivity check on a reference score. It does not
  identify a superior live ranking.
* `target_calibration` compares the frozen target probability with observed hits
  and reports mean squared error (Brier score). Dates get equal weight within
  each 20 percentage point probability band. Band 0 starts at zero and band 4
  includes 100%. Dates can occur in multiple bands.
* `disagreement_results` reports the second model relative to the first, only on
  days where their nominations differ. Each model pair can have a different
  sample size. Existing adjusted testing, forward validation and execution
  requirements still govern promotions.

## Recorded execution comparisons

For a recorded experiment, `validation_progress.tier_transitions` counts paired
execution dates separately for walk-forward validation, the untouched test
period after evaluation and the forward shadow trial. Each matrix cell records
the original and candidate strategy and direction, full targets and net change.
Rows with no fill are explicit. Added participation on one date cannot conceal
lost participation on another. Missing, duplicated or conflicting evidence
withholds the affected comparison. Training and stress repeats add no dates.

## Directional quality and replay

The live paper loop and recorded replay share `directional-target-room-v1`.
Both long and short candidates use the scan mark. For a long, distance
already traveled is the rise from the observed low divided by that mark.
For a short it is the drop from the observed high divided by the mark.
The main comparison range is the smaller of the median prior regular
session range and the current premarket range. Fallback uses the prior
session estimate with a discount for the fraction of the session left.
The existing matched-volume adjustment also applies when measured.

1. The bot compares the residual range with the tier's target. A shortfall
   equal to half the target costs 5% of the score's magnitude. A full
   shortfall costs 10%. The adjustment applies to ranking only. The paper
   allocation still targets 100% of buying power.
2. Two consecutive directional moves must clear the existing quiet band
   and the second must be faster after allowing for elapsed time to exempt
   the candidate from that discount. Each interval must be 10–120 seconds.
   Repeated polls of the cached roster retain the original discovery clock.
   A missing name or stale observation cannot confirm acceleration.
3. The main screen can defer a name when its measured range is exhausted,
   the directional distance from the extreme is at least 30% of the mark,
   and the move from the prior close is also at least 30%. Confirmed
   acceleration permits the name to continue to the other checks. Zero
   estimated room by itself cannot defer a candidate. A deferral leaves
   later polls free to consider the name again. If the opening window
   ends without an entry, regular fallback still begins at 09:45 ET.
4. Fallback applies the discount independently to the pre-book score and
   the fresh-book score. Unknown room is neutral. Pattern candidates
   retain priority over mandatory participation. Neither score can veto
   fallback. The 11:00 ET mandatory phase and broker checks still apply.

### Reading the evidence

* `decision_trace.quality` is a bounded pre-challenger sample. The chosen
  trade carries its full `entry_signals.quality` record. Percentage fields
  use percentage points. A scan target price is unrounded and predates
  the actual fills. `baseline_quality_review` counts evaluations, so a
  repeated name is not another independent training day.
* `adaptive_learning.opening_archive.qualification_audit` compares the
  original and merged data at 09:25 ET under the same rules. It tracks
  distinct revisions and the reasons for exclusions by direction and
  outcome. Its denominator includes only observable in-band frames.
  Reconstructed premarket opens, observed opens, unavailable values and
  conflicts remain distinguishable. A later regular-session print cannot
  retroactively establish an opening signal.
* `adaptive_learning.historical.population_training.groups` separates
  range-only examples from full profiles. It compares fixed distance
  bands against earlier dates, with one vote per date per population.
  A range-only example cannot train the profile ranker. Intraday shadow
  `quality_outcomes` counts measured outcomes and missing paths on the
  original nominations. Missing or ambiguous paths cannot supply wins.
* `baseline_bracket_research` compares the same simulated fills, and
  `paper_bracket_research` starts from reconciled paper receipts. One
  model protects each chunk and the other uses the share-weighted mean
  acquisition price as fills accumulate. Both use main +30%/−10% and
  fallback +4%/−2% with the same closing-minute deadline. Resting orders
  use available executable depth. Liquidating the balance requires later
  fresh books. Missing paths, mismatched receipts and identical thresholds
  cannot establish a difference. These estimates cannot establish queue
  priority, change broker orders or authorize a promotion.
  An older quote from another recorder can be ignored only before either
  arm triggers, while it cannot trigger either arm. It supplies no depth
  or freshness credit. Conflicting quotes, reversed order in a single
  feed, or an entry receipt arriving after an exit receipt exclude the
  comparison. No receipt is backdated to infer the broker's fill order.

The first recording seeded with both the current strategy and quality
rules starts a new continuous execution window. Every later gap remains
visible. Older recordings are retained for diagnosis, including any
decisions the revised policy would have skipped. Missing counterfactual
orders or books cannot be replaced with hindsight. The old prospective
journals, all four performance loggers and promotion thresholds remain
in place. A new adaptive method fingerprint separates revised estimates
from earlier ones.
