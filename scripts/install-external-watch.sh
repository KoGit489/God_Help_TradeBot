#!/usr/bin/env bash
# Run as the unprivileged monitoring user on an optional independent Linux host.
# Requires an already provisioned restricted SSH identity and a pinned host key.
set -euo pipefail
dest=${1:?supply the read-only username@host}
[[ $dest =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]*@[a-zA-Z0-9.-]+$ && $(id -u) != 0 ]]
base="$HOME/.local/share/tradebot-observer"
units="$HOME/.config/systemd/user"
install -d -m 0700 "$base" "$units"
install -m 0600 "$(dirname "$0")/watch-paper.py" "$base/watch-paper.py"
# Verify the read-only summary before enabling unattended checks.
python3 -IB "$base/watch-paper.py" "$dest"
cat > "$units/tradebot-external.service" <<UNIT
[Unit]
Description=Check remote paper bot independently
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -IB %h/.local/share/tradebot-observer/watch-paper.py $dest
NoNewPrivileges=yes
PrivateTmp=yes
UMask=0077
TimeoutStartSec=60
UNIT
cat > "$units/tradebot-external.timer" <<UNIT
[Unit]
Description=Independent paper outage monitor
[Timer]
OnStartupSec=30
OnUnitActiveSec=2min
AccuracySec=10s
[Install]
WantedBy=timers.target
UNIT
systemctl --user daemon-reload
systemctl --user enable --now tradebot-external.timer
