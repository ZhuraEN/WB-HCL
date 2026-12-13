#!/bin/bash
# Removes wb-hcl. Settings (config.json) are kept unless --purge is given.
set -euo pipefail
NAME="wb-hcl"
UNIT="/etc/systemd/system/${NAME}.service"
GATE_FILE="/etc/wb-homeui/gates.d/hcl.json"
PURGE=0; [ "${1:-}" = "--purge" ] && PURGE=1

[ "$(id -u)" -eq 0 ] || { echo "Run as root" >&2; exit 1; }

DIR="$(sed -n 's/^Environment=WB_HCL_DATA=//p' "$UNIT" 2>/dev/null | head -n1)"
[ -n "$DIR" ] || DIR="/mnt/data/${NAME}"

systemctl disable --now "$NAME" 2>/dev/null || true
if [ -x "$DIR/venv/bin/python3" ]; then
    WB_HCL_DATA="$DIR" "$DIR/venv/bin/python3" "$DIR/app/hcl_bridge.py" --clear-mqtt || true
fi
rm -f "$UNIT"; systemctl daemon-reload
if [ -f "$GATE_FILE" ]; then rm -f "$GATE_FILE"; systemctl restart wb-homeui-backend 2>/dev/null || true; fi
rm -rf /run/wb-hcl "$DIR/app" "$DIR/venv" "$DIR/requirements.txt" "$DIR/install.sh"
if [ "$PURGE" = 1 ]; then rm -rf "$DIR"; echo "wb-hcl removed with its settings"
else rm -f "$DIR/uninstall.sh"; echo "wb-hcl removed; settings kept in $DIR (use --purge to delete)"; fi
