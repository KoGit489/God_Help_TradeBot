#!/usr/bin/env bash
# Run from the VPS checkout after fetching and verifying the release on origin/main.
set -euo pipefail
umask 077
rev=${1:?Pass the full tested Git commit}
[[ $rev =~ ^[0-9a-f]{40}$ && $(git rev-parse refs/remotes/origin/main) == "$rev" ]] ||
  { echo "Refusing deployment: expected commit is not origin/main." >&2; exit 1; }
cd "$(git rev-parse --show-toplevel)"
[[ $(git branch --show-current) == main ]] && git merge-base --is-ancestor HEAD "$rev" &&
  git diff --quiet && git diff --cached --quiet ||
  { echo "VPS main must be clean and fast-forwardable. Nothing was stopped." >&2; exit 1; }

py="$PWD/.venv/bin/python"
preflight() {
  "$py" - <<'PY'
import json
import os
from datetime import datetime
from pathlib import Path
from god_help_tradebot.schedule import EASTERN, equity_order_session

# TRADEBOT_DEPLOY_WHEN_FLAT=1 permits a deploy while any session accepts orders (including the regular 09:30 session),
# but only while the ledger below is flat; the check repeats after the service stops, so an entry placed meanwhile
# aborts and restarts it.
if equity_order_session(datetime.now(EASTERN)) != "CLOSED" and os.environ.get("TRADEBOT_DEPLOY_WHEN_FLAT") != "1":
    raise SystemExit("Deploy outside the trading window so position management is not interrupted "
                     "(or set TRADEBOT_DEPLOY_WHEN_FLAT=1 to deploy now while the ledger is flat).")
state = json.loads(Path("equity_performance.json").read_text())
if state["paused"] or state["active"] or state["orders"] or state.get("allocation") or state.get("submission_uncertain"):
    raise SystemExit("Ledger is not clear. Reconcile in the sandbox before deploying; do not erase state.")
PY
}
preflight
mkdir -p "$HOME/tradebot-backups"
release=$(mktemp -d "$HOME/tradebot-backups/$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
echo "Release files and state backup: $release"
mkdir "$release/source" "$release/wheels"
git archive "$rev" | tar -x -C "$release/source"
"$py" -m pip wheel --no-deps --wheel-dir "$release/wheels" "$release/source"
wheels=("$release"/wheels/*.whl)
[[ ${#wheels[@]} == 1 && -f ${wheels[0]} ]]
# Everything that can fail on the new release runs before the service is stopped.
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$release/source/src" "$py" - "$release/source/src" <<'PY' ||
import importlib
import pkgutil
import sys
from pathlib import Path

import god_help_tradebot

if not Path(god_help_tradebot.__file__).resolve().is_relative_to(Path(sys.argv[1]).resolve()):
    raise SystemExit("The import check did not load the new release.")
for module in pkgutil.iter_modules(god_help_tradebot.__path__):
    importlib.import_module(f"god_help_tradebot.{module.name}")
PY
  { echo "The new release does not import cleanly. Nothing was stopped." >&2; exit 1; }
archive_logs=${TRADEBOT_ARCHIVE_LOGS:-auto}
if [[ $archive_logs == auto ]]; then
  # config.py has package-relative imports, so read the epoch from its source instead of running it.
  archive_logs=$("$py" - "$release/source" <<'PY'
import ast
import json
import sys
from pathlib import Path

config = ast.parse((Path(sys.argv[1]) / "src/god_help_tradebot/config.py").read_text(encoding="utf-8"))
(epoch,) = [ast.literal_eval(node.value) for node in config.body if isinstance(node, ast.Assign)
            and [target.id for target in node.targets if isinstance(target, ast.Name)] == ["STRATEGY_EPOCH"]]
daily = json.loads(Path("equity_performance.json").read_text()).get("daily_reviews") or {}
print(int(daily.get("strategy") != epoch))
PY
  ) || { echo "Could not compare the strategy epoch with the ledger. Nothing was stopped." >&2; exit 1; }
fi
[[ $archive_logs == 0 || $archive_logs == 1 ]] ||
  { echo "TRADEBOT_ARCHIVE_LOGS must be auto, 0 or 1. Nothing was stopped." >&2; exit 1; }
preflight
was_active=false
if systemctl is-active --quiet tradebot; then was_active=true; fi
systemctl stop tradebot
trap 'echo "Deployment interrupted after stop. Check tradebot status and the backup at $release; do not clear state." >&2' ERR
if ! preflight; then
  if $was_active; then systemctl start tradebot; fi
  echo "Stopped before changing code or packages; previous service state restored." >&2
  exit 1
fi
cp -p equity_performance.json "$release/"
for file in equity_performance.orders.log bot_state.json bot_config.json study_state.json exchange_calendar.json; do
  if [[ -f $file ]]; then cp -p "$file" "$release/"; fi
done
mkdir "$release/research"
# recorded/, replay-cache.jsonl and lab-cache/ are rebuilt from the recorder files and the archive, so they are not copied.
for file in baseline.json active-baseline.json policy.json report.json state.json promotion.json shadow.json \
    rollback.json error.json strategy-lab.json strategy-lab-state.json lab-findings.json strategy-lab-error.json \
    top-mover-study.json top-mover-study-cache.json top-mover-study-error.json; do
  if [[ -f research/$file ]]; then cp -p "research/$file" "$release/research/"; fi
done
if [[ -d research/reports && ! -L research/reports ]]; then cp -a research/reports "$release/research/"; fi
if [[ -d research/continuity && ! -L research/continuity ]]; then cp -a research/continuity "$release/research/"; fi
for folder in shadow rankings fits adaptive adaptive-history ranking-trials; do
  if [[ -d research/$folder && ! -L research/$folder ]]; then cp -a "research/$folder" "$release/research/"; fi
done
if [[ -d maintenance && ! -L maintenance ]]; then cp -a maintenance "$release/"; fi
if [[ $archive_logs == 1 ]]; then
  mkdir "$release/logs"
  for log in bot.log win_rate.log peak_study.log top_mover.log top3_mover.log strategy_lab.log \
      fallback.log trade_accuracy.log main_peak.log fallback_peak.log; do
    for file in "$log" "$log.1" "$log.2" "$log.3"; do
      if [[ -f $file && ! -L $file ]]; then mv -- "$file" "$release/logs/"; fi
    done
  done
  if [[ -f research/worker.log && ! -L research/worker.log ]]; then
    mv -- research/worker.log "$release/logs/research-worker.log"
  fi
  # Both Webull SDK clients can rotate their own logs hourly.
  for file in webull_{trade,data}_sdk.log{,.*}; do
    if [[ -f $file && ! -L $file ]]; then mv -- "$file" "$release/logs/"; fi
  done
fi
git merge --ff-only "$rev"
"$py" -m pip install --no-deps --force-reinstall "${wheels[0]}"
.venv/bin/god-help-tradebot --help >/dev/null
systemctl start tradebot
invocation=$(systemctl show tradebot --no-pager -p InvocationID --value)
[[ -n $invocation ]]
for attempt in {1..30}; do
  systemctl is-active --quiet tradebot
  [[ $(systemctl show tradebot --no-pager -p InvocationID --value) == "$invocation" ]]
  logs=$(journalctl --no-pager -o cat "_SYSTEMD_INVOCATION_ID=$invocation" |
    sed -nE '/\[(account_ready|account_buying_power|regular_session_mode|fallback_policy|daily_reviews_ready|bracket_exit_ready|reach_gate_policy|trade_review_ready|selection_signal_policy|entry_universe|entry_chunk_policy|joint_research_ready)\]/p')
  if [[ $logs == *"[account_ready]"* && $logs == *"[fallback_policy] enabled=True inverse=False starts=15m"* &&
        $logs == *"4% target and 2% stop; closing-minute market exit"* &&
        $logs == *"scan_until=eligible_pick_or_cutoff; market_only=True; pages_per_poll=3; stop_chunks=distinct"* &&
        $logs == *"scan starts 30 minutes before the open; CORE MARKET entries from 09:30 ET; cutoff 09:33, extended to 09:35 only after an entry share-limit rejection"* &&
        $logs == *"[entry_chunk_policy] initial_cap=199999; definite share-limit reductions=6; displayed_share_cap=disabled (both tiers);"* &&
        $logs == *"main = highest ranked confirmed LONG or SHORT with 30% range evidence (prior-session median range >= 25% and premarket range >= 30%)"* &&
        $logs == *"fallback = two-sided reversal, continuation or breakout with mandatory participation from 11:00 ET"* &&
        $logs == *"MAIN holds a broker CORE GTC +30% take-profit and 10% stop-loss on every filled chunk; FALLBACK holds +4% and 2% protection"* &&
        $logs == *"anything still open exits at MARKET in the closing minute (15:59 ET); no peak exit, no overnight carry"* &&
        $logs == *"[daily_reviews_ready] strategy=dual-session-v4"* && $logs == *"paused=False"* &&
        $logs == *"all four logger targets=4/5; positive fallback net expectancy"* &&
        $logs == *"[joint_research_ready] rules=joint-signal-blends-v2"* &&
        $logs == *'[entry_universe] $1-$20 inclusive; spread cap=disabled (both tiers)'* &&
        $logs == *"[bracket_exit_ready] dual-bracket-30-10-4-2-v5; main: CORE GTC +30% take-profit limit and 10% stop-loss per filled chunk"* &&
        $logs == *"[reach_gate_policy] rules=prior-rth-median-range-premarket-range-v1; main needs prior-session median range >= 25% and premarket range >= 30%"* &&
        $logs == *"[selection_signal_policy] rules=matched-m5-volume-market-strength-v1"* ]] &&
      grep -Eq 'startup buying power \$[0-9,.]*[1-9][0-9,.]* ' <<<"$logs"; then
    printf '%s\n' "$logs" | sed -E 's/\[(account_ready|account_buying_power)\].*/[\1] verified/'
    printf 'Running commit %s\n' "$(git rev-parse HEAD)"
    exit 0
  fi
  sleep 2
done
echo "Startup readiness not confirmed within 60 seconds. Inspect this invocation; do not assume trading is ready." >&2
exit 1
