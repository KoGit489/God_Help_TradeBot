# Paper bot supervision

The trading process keeps order authority. The supervisor never places, cancels or replaces an order,
opens an account connection, or edits the strategy, ledger, logs, evidence, credentials or source.
The clock and calendar use US Eastern time. All files below are relative to the VPS checkout.

## Operation

| Schedule | Independent work |
|---|---|
| Each poll, at most one snapshot every ten seconds | Capture the most recent position read, local synchronized order statuses, event counts, timing, account recovery and the protected strategy contract. A daemon handles disk I/O. |
| Once a minute | Audit trade arithmetic, protection, the active policy, installed file checksums, worker output freshness, logger presence, resource pressure and the separate test results. |
| 08:20 | Run the short isolated suite before the scan. An absent or failed result from 09:00 onward blocks new research promotions. |
| 17:15 | Run the staged release suite from private temporary storage with no network, credentials, account files or writable source. Failures, skips and implausibly small runs fail the gate. |
| 18:15 | Audit the last three completed sessions from raw observations, replay saved regressions, probe detectors with synthetic faults and healthy cases, evaluate retry rules and write a rolling weekly summary. Saturday uses a larger bank. |
| Hourly research | Check for persistent deterioration of a confirmed strategy using the previous configuration on the same subsequent recorded sessions. |
| Every ten minutes on the optional external Windows host | Check the two independent timestamps, timer, service and release over pinned SSH. Log changes and alert on repeated faults while the user is signed in. |

Use `systemctl list-timers 'tradebot-*'` and `journalctl -u 'tradebot-observer@*' -u 'tradebot-tests@*'`.
Inspect `maintenance/status.json` first. It contains current alerts, tests and performance standards.
`maintenance/weekly.json` summarizes incidents, successful interventions, recent evidence and detector
results. `maintenance/nightly.json` and `maintenance/archive/` include the per-session evidence.
`maintenance/journal/`, `maintenance/days/` and `maintenance/maintenance_lab/` preserve the repair history.
Treat pulse and research files as private. The external watcher only requests a restricted summary.
No trading log is reset. Missing raw data stays missing, including any loss of the quote stream.

## Safety and adaptation

* The observer compares the installed paper policy, daily trade cap, full account allocation intent,
  main +30% / -10%, fallback +4% / -2%, scan, fallback, and native protection settings. It distinguishes
  requested shares, affordability, liquidity and the broker's fill. The 100% setting does not guarantee
  full utilization. The independent checker recalculates cash outcomes, opening and closing timing,
  position direction and bracket coverage using raw evidence. Unknown evidence cannot establish success.
* A stale bot, account recovery, price gaps, invalid report, or missing test can have different causes.
  Waiting for enough eligible observations is expected. Genuine discrepancies are preserved for review.
  No supervisor result can authorize a strategy promotion. Unhealthy or absent diagnostics hold back new
  promotions while trading, exit protection, existing broker recovery and research continue.
* Only two maintenance requests are understood. One advances the existing credential-free research timer
  outside market hours. The other rechecks the existing live shadow companion while the market is open.
  The runner rechecks protection, exposure, existing jobs, freshness, the critical windows and cooldowns.
  Requests expire after three minutes, with at most three requests per Eastern day and thirty minutes
  between requests. The first five minutes of a fault allow normal recovery. Only acknowledged and
  verified outcomes count toward learning. Never clear a paused or uncertain ledger to fix an alarm.
* The maintenance compiler produces constrained retry rules and reproducible test cases. It does not
  evaluate arbitrary source code. Three distinct verified recovery dates are followed by two new
  prospective dates. Persistent failures, unnecessary retries, expiry and failed detector tests can
  disable a rule. The simulator probes both missed alerts and false positives. It cannot promote trades.
* Trading changes still face the existing folds, unused holdout, stress, logger and forward-paper gates.
  A confirmed version retains its predecessor. Each fixed 40-session comparison uses two disjoint
  20-session periods. Reversion requires validated paired replays, direction and tier coverage,
  diversity, adjusted significance and matching realized paper losses. Gaps cannot move the window.
  The controller verifies sealed evidence and a flat account between sessions before restoring known
  settings. See `research/continuity/`. No single loss trains a new ranking.
* Wider code proposals can be prepared off-host in an isolated checkout with a reproducing test,
  a proposed change, regression results and a rollback plan. Source, test standards, credentials,
  broker permissions and deployment commands are outside the maintenance compiler's authority.
  Unreviewed arbitrary patches never run on the server. Routine approved maintenance rules need no operator.

## Release procedure

On this Ubuntu VPS prepare `/opt/tradebot-checks/env` with Python 3.12, pytest 9 and matching
Webull SDK and requests versions. The runtime environment stays separate. Fetch and verify the
intended revision on origin/main. Use only a trusted release and a verified flat account outside
trading hours. Run each stage to completion. Keep the current service running if staging fails.

```bash
set -euo pipefail
rev=$(git rev-parse origin/main)
git show "$rev:scripts/install-maintenance.sh" | bash -s -- stage "$rev"
git show "$rev:scripts/install-maintenance.sh" | bash -s -- arm "$rev"
git show "$rev:scripts/deploy-vps.sh" | TRADEBOT_ARCHIVE_LOGS=0 bash -s -- "$rev"
bash scripts/install-maintenance.sh enable "$rev"
```

The first stage runs Linux tests in a temporary unprivileged service. The arm step enables observation
on the next trading service restart. Enable installs the timers and runs the short tests and the nightly
inspection immediately. Check the active service, poll and observer timestamps, release, test counts and
the preserved ledger before considering a release healthy. Timers do not replay missed heavy jobs at boot.
A missed run will be visible until the next pass. For an off-hours rerun use
`systemctl start tradebot-tests@full.service`, then `systemctl start tradebot-observer@nightly.service`.
To pause external checks use Task Scheduler to disable “God Help TradeBot - off-host health”.
Rerun `scripts/install-paper-watch.ps1 -Destination username@host` from a trusted Windows checkout
to install or update that task. Health and alert history are under the local app data folder GodHelpTradeBot.
The PC needs its existing pinned SSH host and key. An offline PC cannot send an outage notification.
