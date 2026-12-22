# Evidence and reliability upgrades

The daily paper order rules, four performance loggers and existing strategy settings remain in force. The changes below expand what the bot observes and how it checks its own work. The default live paper choice remains with the incumbent until a challenger passes the recorded execution gates. Even a confirmed market price touching a threshold does not prove an order would have filled.

## Historical coverage

1. Reconstruct candidate universes from dated scans, mover boards and optional listing records. Keep the date each name became observable.
2. Index up to three years of scan history and accept up to five years of licensed five-minute data. The existing Webull intraday request horizon remains 180 days.
3. Index names beyond the original 600-name roster. Add fixed groups of up to 600 previously unenrolled names each week as coverage permits.
4. Queue missing premarket and regular-session windows using spare off-hours Webull requests.
5. Keep delisted names in history. Apply dated listing and delisting boundaries where supplied.
6. Accept immutable, authorized batches from independent providers. See [input and storage requirements](HISTORY_RECOVERY.md). No additional provider is enabled.
7. Rebuild gainers and losers for each observed subset. The board contains the three leaders and the rank of every observed mover used in the audit.
8. Preserve bearish observations and allocate room to each direction when forming a cohort.
9. Keep near misses with exactly one known failed range requirement in separate training groups. Score their prior-date estimates after ten dates. They cannot enter a qualified slate.
10. Allow 1,265 dated sessions per strategy in the auxiliary reconstruction, subject to actual data availability.
11. Keep every reconstruction candidate on the first directional roster. Report censoring and additional measured names separately. Partial directional slates remain ineligible for promotion evidence.
12. Compare 09:15, 09:25 and 09:30 Eastern. A decision at or after the bell uses a delayed proxy. Fallback retains its four fixed clocks.
13. Resolve a same-bar conflict only when verified one-minute prices and volume reconcile with the five-minute bar and establish order. Otherwise abstain.
14. Compare prior years by market regime and look for similar earlier dates. Report when a historical comparison became available.
15. Prioritize missing evidence by observed coverage, independent of subsequent outcomes.
16. Rebuild the queue of high-priority ticker, direction and date combinations from raw scans. The original estimate of 35 is a diagnostic reference. Membership can change with data quality.
17. Accept an unambiguous first exit observed before a later gap for an auxiliary opening label. A gap before the event still invalidates it. A historical close has no positive-return credit.
18. Report missing and sparse sessions separately. An empty response does not imply zero volatility.
19. Keep a separate dated sighting registry. Recovered history cannot backdate an original nomination.
20. Seal recurring cohorts with fixed membership. Track follow-up and failures without replacing unavailable names with survivors.
21. Apply known split ratios consistently to price and volume. Exclude unresolved corporate changes.
22. Check permanent security identifiers where supplied. Never bridge an incompatible identity.
23. Record source revisions in separate dated partitions with checksums. An incomplete scan resumes from a checkpoint and stays out of the published index.

## Opening selection and capture

24. Replay the production pre-pop, momentum, loser and fade profiles before later confirmation and broker checks. Preserve the earlier gap comparator.
25. Keep the sign of the opening gap separate from the nominated trade direction.
26. Use observed average volume or estimate it from three to five complete earlier regular sessions.
27. Apply the original preference order before attaching outcomes. The fixed 09:25 profile takes precedence over a duplicate range proxy.
28. Measure the opposing direction for comparison. A ticker cannot create extra daily weight by appearing in both directions.
29. Preserve mixed-direction competition, including the single leading candidate on the first eligible poll.
30. Track discovery sources where available. Counts across overlapping sources are not additive.
31. Keep the observed poll, feature cutoff, proxy entry and first exit clocks distinct.
32. Separate subscription intent, acknowledgement and actual observed quote delivery.
33. Protect up to eight auxiliary nominations per side per strategy and quota-limit incidental samples per name. No new live subscriptions are required.
34. Report latency to the first usable book and first stream observation.
35. Record observed barrier crossings between periodic samples. A crossing is a price observation only.
36. Record available short profiles, requests, approvals or denials and observed fills with their timestamps. Missing locate evidence stays unknown.
37. Separate reported halts, volatility pauses and feed gaps from unexplained silence.
38. Isolate interruptions by name and interval for auxiliary recovery. Impaired primary rosters retain the original exclusions.
39. Record durable writer gaps, heartbeat and retry status. Keep the order loop independent from auxiliary disk writes.

## Learning, validation and operations

40. Process up to ten previously unseen supplemental deliveries per pass, oldest first. A closed date can receive additional observations only through a later seal.
41. Admit a newly observed name at its actual availability. Never overwrite an earlier name's label. Reweight the original day's auxiliary mass for future predictions only.
42. Report received, duplicate, unavailable, invalid, retained and deferred observations. Separately show how many reached each model's cutoff and how many terms changed.
43. Compare fixed runs with no auxiliary data, own strategy, other strategy and both. These measurements cannot select the winning variant.
44. Compare mixed-side forecast errors only on exact observed joint trios with matching time, symbol, side and outcome. Report clipped target-index errors and side differences as diagnostics.
45. Distinguish measured dates from informative contrasts. The best-case estimate assumes every future contrast is perfectly ordered. Sparse streams have no pace estimate.
46. Cap concentration by issuer for both target hits and misses. Symbols stand in when issuer details are unknown.
47. Check whether the forecast gain survives removing a week, issuer or supplied event cluster. Report available attribution coverage.
48. Register each research protocol and its testing allowance. Old dates can warm the new estimator. Prior test dates cannot earn fresh confirmation. Keep every receipt, including unsuccessful runs.
49. Recompute historical safeguards from the exact earlier prefix. Bind pre-open comparison plans to sealed dates. A current warning can still veto a handoff.
50. Continue diagnostic forecasts during a paired regression hold. Require improvement in both targets and net results over a fresh, disjoint ten-change block to clear the paired hold.
51. Both reports use the verified ranking attempt or next unspent attempt for sign-test sensitivity. The minimum gains assume zero offsetting losses and do not confer approval.
52. Both backtesters distinguish in-band entry quotes from continuous replay checks. Check per-day gaps and the window's complete blocker list before interpreting any result.
53. Compare challenger decisions with both the original ranking and the configured incumbent. Preserve abstentions.
54. The supervisor monitors journal lag, ranking holds, storage, observer delivery and archive failures. Missing auxiliary evidence cannot cancel the mandatory paper attempt.
55. Retain original logs. Verify compressed observation mirrors and database partitions. The independent PC recovery task verifies an additional, separate observation copy while the PC is available. It retains the preceding verified copy if the new transfer fails. The VPS continues research and trading independently.

## Reading a release

Inspect `research/shadow/summary.json` for `history_recovery`, `main_research.opening_archive`, `capture_archive` and `adaptive_learning`. The two backtesters expose `execution_readiness`, `detection_study` and `adaptive_learning` under `recorded` in the execution report and at the top level of the strategy lab report. A processing status means a bounded pass needs more time. A measured research status does not authorize a promotion.

Use [the directional research guide](ADAPTIVE_RESEARCH.md) for the original controls. The version ledger starts charging older visible protocols and rejects reusing their test dates. Historical or provider corrections never rewrite a sealed forecast. Dated history, event identifiers, borrow records, full paths and actual stream delivery depend on the sources. No test can eliminate overfitting or guarantee a profitable trade.
