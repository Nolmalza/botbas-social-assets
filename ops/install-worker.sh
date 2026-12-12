#!/usr/bin/env bash
# Idempotent installer for reels-worker systemd units and logrotate config.
# Usage: bash ops/install-worker.sh [--no-start]
set -euo pipefail

NO_START=0
for arg in "$@"; do
  case "$arg" in
    --no-start)
      NO_START=1
      ;;
    -h|--help)
      echo "Usage: bash ops/install-worker.sh [--no-start]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      echo "Usage: bash ops/install-worker.sh [--no-start]" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

install -m 0644 "$SCRIPT_DIR/reels-worker.service" /etc/systemd/system/reels-worker.service
install -m 0644 "$SCRIPT_DIR/reels-worker.timer" /etc/systemd/system/reels-worker.timer
install -m 0644 "$SCRIPT_DIR/logrotate-reels-worker" /etc/logrotate.d/reels-worker

systemctl daemon-reload
systemctl enable reels-worker.timer

if [ "$NO_START" -eq 0 ]; then
  systemctl start reels-worker.timer
fi

echo "reels-worker.timer is-enabled: $(systemctl is-enabled reels-worker.timer 2>/dev/null || true)"
echo "reels-worker.timer is-active:  $(systemctl is-active reels-worker.timer 2>/dev/null || true)"
echo "reels-worker.service is-active: $(systemctl is-active reels-worker.service 2>/dev/null || true)"

for unit in reels-publisher.timer reels-publisher.service; do
  pub_enabled="$(systemctl is-enabled "$unit" 2>/dev/null || true)"
  pub_active="$(systemctl is-active "$unit" 2>/dev/null || true)"
  if [ "$pub_enabled" = "enabled" ] || [ "$pub_active" = "active" ]; then
    echo "WARNING: $unit is enabled=$pub_enabled active=$pub_active (untouched; disable manually with: systemctl disable --now $unit)"
  fi
done
