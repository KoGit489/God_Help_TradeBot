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
