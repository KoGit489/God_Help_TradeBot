#!/usr/bin/env bash
# Run from the VPS checkout. Stage a trusted origin/main commit before deploying it.
set -euo pipefail
mode=${1:?stage, arm, or enable}
rev=${2:?supply tested commit}
[[ $rev =~ ^[0-9a-f]{40}$ && $(git rev-parse origin/main) == "$rev" ]]
[[ $PWD == /root/God_Help_TradeBot && $(id -u) == 0 ]]
checks=/opt/tradebot-checks
dest=$checks/releases/$rev
units=/etc/systemd/system
umask 022
[[ ! -L "$checks" && ! -L "$PWD/maintenance" ]]
test -x "$checks/aligned-312/bin/python"
if [[ $mode == stage ]]; then
  install -d -m 0755 "$checks/releases"
  if [[ -e "$dest" ]]; then
    echo "Already staged. Validating against origin/main before running tests."
    git archive "$rev" src tests scripts pyproject.toml DEPLOY.md README.md | .venv/bin/python -IB -c '
from pathlib import Path
import sys, tarfile
directory = Path(sys.argv[1])
with tarfile.open(mode="r|", fileobj=sys.stdin.buffer) as archive:
    for f in archive:
        if f.isfile():
            path=directory / f.name
            if path.is_symlink() or path.read_bytes() != archive.extractfile(f).read():
                raise SystemExit("Staged source mismatch")
' "$dest"
  fi
  if [[ ! -e "$dest" ]]; then
    build=$(mktemp -d "$checks/releases/stage-XXXXXX")
    git archive "$rev" src tests scripts pyproject.toml DEPLOY.md README.md | tar -x -C "$build"
    chmod -R a+rX "$build"
    mv -T "$build" "$dest"
  fi
  [[ -d $dest && ! -L $dest ]]
  unit="tradebot-stage-${rev:0:12}-$$"
  result=0
  systemd-run --quiet --wait --unit="$unit" --collect \
    -p DynamicUser=yes -p User=tradebot-checks -p StateDirectory=tradebot-checks -p ProtectHome=yes -p PrivateNetwork=yes \
    -p NoNewPrivileges=yes -p ProtectSystem=strict -p PrivateTmp=yes -p PrivateDevices=yes \
    -p MemoryMax=400M -p CPUQuota=85% -p Nice=15 -p RuntimeMaxSec=1350 \
    "$checks/aligned-312/bin/python" -IB "$dest/scripts/check-release.py" full || result=$?
  journalctl --no-pager -u "$unit.service" -o cat -n 30
  exit "$result"
fi
[[ $mode == arm || $mode == enable ]]
.venv/bin/python -IB - "$rev" <<'PY'
from pathlib import Path
from datetime import datetime, timezone
import sys, json
result=json.loads((Path('/var/lib/tradebot-checks')/sys.argv[1]/'full.json').read_text())
assert result["release"]==sys.argv[1] and result["passed"] is True and result["count"]>=2278
import importlib.metadata
assert result["environment"]["python"]==list(sys.version_info[:3])
assert all(importlib.metadata.version(k)==v for k,v in result["environment"]["dependencies"].items())
assert 0 <= (datetime.now(timezone.utc)-datetime.fromisoformat(result["at"])).total_seconds() < 86400
PY
install -d -m 0700 "$PWD/maintenance" "$units/tradebot.service.d"
if [[ $mode == arm ]]; then
  # Only the installed release understands this switch. Restart via deploy-vps.sh.
  printf '[Service]\nEnvironment=TRADEBOT_SUPERVISED=1\nEnvironment=TRADEBOT_RELEASE=%s\n' "$rev" > "$units/tradebot.service.d/paper-health.conf"
  systemctl daemon-reload
  exit
fi
[[ $(git rev-parse HEAD) == "$rev" ]]
systemctl is-active --quiet tradebot
cat > "$units/tradebot-tests@.service" <<UNIT
[Unit]
Description=Credential-free paper bot regression tests (%i)
[Service]
Type=oneshot
ExecStart=$checks/aligned-312/bin/python -IB $dest/scripts/check-release.py %i
StateDirectory=tradebot-checks
User=tradebot-checks
DynamicUser=yes
PrivateNetwork=yes
PrivateTmp=yes
PrivateDevices=yes
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
MemoryMax=400M
CPUQuota=75%
Nice=15
TimeoutStartSec=1350
UNIT
cat > "$units/tradebot-observer@.service" <<UNIT
[Unit]
Description=Independent paper service inspection (%i)
[Service]
Type=oneshot
WorkingDirectory=$PWD
Environment=TRADEBOT_RELEASE=$rev
ExecStart=$PWD/.venv/bin/python -IB -m god_help_tradebot.supervisor %i
PrivateNetwork=yes
PrivateTmp=yes
PrivateDevices=yes
NoNewPrivileges=yes
RestrictAddressFamilies=AF_UNIX
ProtectSystem=strict
ProtectProc=invisible
ProtectKernelTunables=yes
ProtectControlGroups=yes
ReadWritePaths=$PWD/maintenance
InaccessiblePaths=-/root/.ssh -/root/.config -$PWD/.env -$PWD/.git -/etc/systemd/system/tradebot.service -/run/systemd/private -/run/dbus
CapabilityBoundingSet=
UMask=0077
Nice=12
MemoryMax=220M
CPUQuota=40%
TimeoutStartSec=180
UNIT
create_timer() {
  local unit=$1 calendar=$2
  cat > "$units/$unit.timer" <<UNIT
[Unit]
Description=Scheduled paper checks $unit
[Timer]
OnCalendar=$calendar
AccuracySec=5s
Persistent=false
[Install]
WantedBy=timers.target
UNIT
}
cat > "$units/tradebot-catchup.service" <<UNIT
[Unit]
Description=Reconcile missed paper inspections
[Service]
Type=oneshot
WorkingDirectory=$PWD
ExecStart=$PWD/.venv/bin/python -IB $dest/scripts/catch-up.py $rev
PrivateNetwork=yes
PrivateTmp=yes
NoNewPrivileges=yes
ProtectSystem=strict
RestrictAddressFamilies=AF_UNIX
ReadWritePaths=$PWD/maintenance
InaccessiblePaths=-/root/.ssh -/root/.config -$PWD/.env -$PWD/.git
UMask=0077
TimeoutStartSec=45
UNIT
create_timer tradebot-catchup '*-*-* *:04,14,24,34,44,54:30'
create_timer tradebot-tests@preopen '*-*-* 08:20:00 America/New_York'
create_timer tradebot-tests@full '*-*-* 17:15:00 America/New_York'
create_timer tradebot-observer@nightly '*-*-* 18:15:00 America/New_York'
create_timer tradebot-observer@tick '*-*-* *:*:15'
systemctl daemon-reload
systemd-analyze verify tradebot-observer@tick.service tradebot-tests@full.service
systemctl enable --now tradebot-{observer@tick,observer@nightly,tests@preopen,tests@full,catchup}.timer
systemctl start tradebot-tests@preopen.service
systemctl start tradebot-observer@nightly.service
systemctl start tradebot-observer@tick.service
systemctl list-timers --no-pager 'tradebot-*'
