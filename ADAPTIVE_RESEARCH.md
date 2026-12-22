# Daily directional research

The new paper challenger is I. Main and fallback compete separately, each with its own long and short model. All four streams use the same rules. Their evidence is separate. The original ranking stays in use until a qualifying challenger completes the full recorded execution process.

The paper loop still attempts a trade on each eligible session. It targets the full account allocation, starts at up to 199,999 affordable shares, and only halves on a confirmed size refusal. Quote depth can constrain fills. Main keeps +30% and −10%. Fallback keeps +4% and −2%. The first exit ends accumulation. The closing-minute exit remains in force, including on early closes. Research cannot place orders, force fills, bypass borrow or alter these rules.

## Reading the reports

* `research/shadow/summary.json` contains `adaptive_learning`. Its schedule orders work by coverage. Each tier reports measured sessions, auxiliary rows, missing data, comparison counts, reasons for waiting and a watchdog decision. The historical section reports first-roster coverage separately.
* `research/report.json` contains `recorded.adaptive_learning`, `baseline_learning_review` when a baseline ran, and the training and validation history. A missing model appears as `waiting_for_prior_evidence`. A model being ready for replay confers no order authority.
* `research/strategy-lab.json` shows the same status beside the continuous replay, original decision checks, logger metrics and stresses. A completed replay's `learning_review` groups selected entries by tier and side, with observed market fields and realized targets.
* Daily locks and precommitted comparisons live under `research/adaptive`. Keep these, the original finalist and signal journals, the history receipts, and `research/ranking-trials` together when restoring backups. Never reset the test sequence to try for a better result.

## Forty checks and research capabilities

### Getting useful information sooner

1. Reconstruct original pre-entry signals from stored scans, using the observation clock.
2. Extend paper observations to up to eight candidates per side and strategy when available.
3. Borrow at most a fifth of a locally supported slope from related evidence with matching sign.
4. Score each date using only earlier results before updating either direction.
5. Allow a first evaluation after ten warm-up and ten later measured dates per side only with strong evidence. With sparse regime coverage the minimum rises to 40.
6. Reuse the five-minute pass for up to 1,265 available dates per strategy on symbols known before the session. The opening prior uses 9:25 Eastern. Fallback compares 15, 30, 60 and 90 minutes after open. See [the expanded evidence guide](EVIDENCE_UPGRADES.md).
7. Record leader misses, other finalists reaching target, and the original, persistence, configured, frozen and current challenger choices on identical complete triples.
8. Shrink estimates using observed local support. Limit individual weights and the combined weight of all signals.
9. Freeze the first three names, then favor less represented setups using the original pre-book order.
10. Allocate observation slots to each direction separately. A busy side cannot fill the other side's quota.

### Coverage and provenance

11. A bounded background queue samples existing quote buffers, retrying missing observations after 1, 2, 4 and 8 seconds. It requests no new subscriptions.
12. Track approaching quote gaps and estimate remaining sessions at the observed collection pace only with sufficient history. This estimates coverage, never approval time.
13. Keep individually measured names from incomplete groups in a separate training-only stream.
14. Check source time, receipt time, session boundaries, delayed flags, observation time and actual availability of archive deliveries.
15. Recover from original paper books and research sidecars. Suppress duplicate books and reject conflicts, excessive reordering and synthetic labels.
16. Support an optional independently identified quote file with a checked manifest. It cannot establish short availability. Late deliveries are checked on a subsequent session without revising an old lock.

### Signal quality

17. Detect highly correlated inputs and reduce redundant weights.
18. Compare signal contribution over earlier and later periods by removing individual contributions.
19. Flag previously helpful signals that have stopped helping.
20. Measure conflicts between strong persistence and weak volume, relative strength or retention.
21. Report conditional error changes by market regime. Missing benchmarks stay unknown.
22. Compare fixed nomination clocks and the historical target or stop order. Exclude ambiguous bars from prior labels.
23. Compare the latest choice to up to ten similar observations from different earlier dates, excluding the same name.
24. Match settled losses to contemporaneous rosters where possible. Distinguish alternative winners, all stops, disagreement with sampled paths and missing evidence.

### Market context

25. Measure directional breadth among peers, excluding the candidate.
26. Use only time-stamped sector memberships with sufficient same-sector peers.
27. Normalize peer trading ranges to each strategy's target.
28. Measure co-movement over consecutive snapshots of common peers.
29. Track relative leadership and rotation of sector and price-band leaders.
30. Estimate how often an entire trio contains a runner from earlier peer-activity groups and compare forecast error to the prior overall rate. This cannot predict which specific name will win.

### Validation and maintenance

31. Give each session at most one concordance observation per direction and discount positive lag-one dependence in the effective contrast count.
32. Apply an accumulating evidence test across four streams and a separate 45-trial adjustment to paired execution comparisons. A ranking selection reserves a durable attempt before evaluation. The execution allowance starts at 0.045, then spends 0.005 divided by n times (n−1) for attempt n.
33. Check eight fixed within-day label rotations as negative controls.
34. Require positive ordering under bounded 10% coefficient perturbations, including over the recent period.
35. Report missing rates separately for the original leaders and additional observations. Keep dates with missing paths out of the corresponding directional test.
36. Require coverage of two known regimes for early eligibility and reject regressions within supported regimes.
37. Seal comparison rankings before the next scan. Audit paired target changes, net differences, stops, abstentions and changed picks.
38. Report coverage and evidence bottlenecks by strategy and side.
39. Schedule the least covered streams first. Allow a common training suffix after reaching coverage only if all original training counts remain sufficient. Folds and holdout stay fixed. Every competing ranking uses the same dates.
40. Withhold a proposal on inconsistent evidence, failed controls or paired deterioration. Verify sealed input lineage again before publication. Keep probation, automatic rollback and the independent release checks.

## Evidence limits

A historical target is a bar crossing, with no claim about fills. A historical miss receives zero positive-close credit. Extra observations enter only as priors after their availability date and deduplication. Original prospective rosters alone supply validation dates. The score gives target ordering priority over profitable closes on misses with a 90/10 blend. It is a ranking measure, with no interpretation as the chance of profit.

The sequential screen compares relative target ordering within measured dates. Under the conditional null described in `adaptive_model.py`, the operational threshold for each stream is four divided by the allowance for its registered protocol. The first allowance is 0.045. The second is 0.0025. The original single-run reference of 80 remains available for diagnostic tests. The paired execution screen uses its own sign test and sequence. Missingness, selection effects, dependence, market changes and repeated research can still produce misleading results. No test guarantees future returns or eliminates overfitting.

## Optional local inputs

No external service is enabled by this release. A research operator can supply `data/sectors.json` as a dictionary keyed by ticker, each value containing `sector` and a timezone-aware ISO `available_at`. Omit any classification that was unknown at the time of the decision.

An authorized quote archive can be placed in `data/supplemental/YYYY-MM-DD.jsonl`. Its adjacent `YYYY-MM-DD.json` manifest needs `day`, a distinct `source`, `authorized_for_research` set to true, the actual first `available_day`, and the lowercase `sha256` of the file. Each line must identify the same source, a dated `time` and `available_at`, observed `quotes` with their own as-of clocks and sizes, and `promotion_eligible` set to false. See the verified delivery fixture in [the recovery tests](tests/test_adaptive_coverage.py). Operator authorization and the file checksum alone cannot verify the provider's accuracy or data rights. Missing data stays unknown.
