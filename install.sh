#!/bin/bash
# wb-hcl installer / updater for Wiren Board controllers.
#
#   curl -fsSL https://raw.githubusercontent.com/<owner>/wb-hcl/main/install.sh | bash
#
# Re-running it updates the program and keeps config.json (coordinates, lamps, settings).
# Environment overrides:
#   WB_HCL_REPO=<owner>/<repo>   GitHub repository to download (default below)
#   WB_HCL_REF=main              branch or tag
#   WB_HCL_DIR=/mnt/data/wb-hcl  install directory
#   WB_HCL_PORT=7099             internal web UI port (the gate listens on PORT+20000)
set -euo pipefail

REPO="${WB_HCL_REPO:-ZhuraEN/WB-HCL}"
REF="${WB_HCL_REF:-main}"
NAME="wb-hcl"
UNIT="/etc/systemd/system/${NAME}.service"
GATES_DIR="/etc/wb-homeui/gates.d"
GATE_FILE="${GATES_DIR}/hcl.json"

say()  { printf '\033[1;33m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;31m!!\033[0m %s\n' "$*" >&2; }
die()  { warn "$*"; exit 1; }

[ "$(id -u)" -eq 0 ] || die "Run as root"

if [ -n "${WB_HCL_DIR:-}" ]; then DIR="$WB_HCL_DIR"
elif [ -d /mnt/data ]; then DIR="/mnt/data/${NAME}"     # survives firmware updates on Wiren Board
else DIR="/opt/${NAME}"; fi

# ---- sources: this checkout, or a fresh download from GitHub -------------------
SRC=""
# Only a script run from a file has a checkout next to it. Piped into bash (curl | bash) there is
# no such file and dirname would give the current directory — the installed copy itself, if the
# command is run from inside it.
SELF_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd || true)"
fi
if [ -n "$SELF_DIR" ] && [ -f "$SELF_DIR/app/hcl_bridge.py" ] && [ "$SELF_DIR" != "$DIR" ]; then
    SRC="$SELF_DIR"
else
    TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
    say "Downloading ${REPO}@${REF}"
    curl -fsSL "https://codeload.github.com/${REPO}/tar.gz/${REF}" | tar -xz -C "$TMP" \
        || die "Download failed"
    SRC="$(find "$TMP" -mindepth 1 -maxdepth 1 -type d | head -n1)"
    [ -f "$SRC/app/hcl_bridge.py" ] || die "Unexpected archive layout"
fi

# ---- python ------------------------------------------------------------------
command -v python3 >/dev/null || die "python3 not found"
python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' \
    || die "Python 3.9 or newer is required (found $(python3 -V 2>&1))"
if ! python3 -c 'import ensurepip, venv' 2>/dev/null; then
    say "Installing python3-venv"
    apt-get update -qq && DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-venv
fi

# ---- port --------------------------------------------------------------------
port_busy() { ss -ltnH 2>/dev/null | awk '{print $4}' | grep -qE "[:.]$1\$"; }
PORT="${WB_HCL_PORT:-}"
if [ -z "$PORT" ] && [ -f "$UNIT" ]; then
    PORT="$(sed -n 's/^Environment=WB_HCL_PORT=//p' "$UNIT" | head -n1)"
fi
if [ -z "$PORT" ]; then
    PORT=7099
    while port_busy "$PORT" || port_busy "$((PORT + 20000))"; do PORT=$((PORT + 1)); done
fi
EXTPORT=$((PORT + 20000))

# ---- files -------------------------------------------------------------------
UPGRADE=0; [ -d "$DIR/app" ] && UPGRADE=1
say "Installing into $DIR"
mkdir -p "$DIR"
rm -rf "$DIR/app.new"
cp -r "$SRC/app" "$DIR/app.new"
cp "$SRC/requirements.txt" "$DIR/requirements.txt"
cp "$SRC/install.sh" "$SRC/uninstall.sh" "$DIR/" 2>/dev/null || true
chmod +x "$DIR/install.sh" "$DIR/uninstall.sh" 2>/dev/null || true
rm -rf "$DIR/app.old"; [ -d "$DIR/app" ] && mv "$DIR/app" "$DIR/app.old"
mv "$DIR/app.new" "$DIR/app"
rm -rf "$DIR/app.old"

if [ ! -x "$DIR/venv/bin/python3" ]; then
    say "Creating virtual environment"
    python3 -m venv "$DIR/venv"
fi
say "Installing Python packages"
"$DIR/venv/bin/pip" install -q --disable-pip-version-check --upgrade -r "$DIR/requirements.txt"

# ---- systemd -----------------------------------------------------------------
sed -e "s|@DIR@|$DIR|g" -e "s|@PORT@|$PORT|g" "$SRC/systemd/wb-hcl.service.in" > "$UNIT.new"
mv "$UNIT.new" "$UNIT"
systemctl daemon-reload
systemctl enable "$NAME" >/dev/null 2>&1

# ---- homeui gate (menu "Интеграции" + authenticated port) --------------------
GATE_OK=0
if [ -d "$GATES_DIR" ] && systemctl list-unit-files wb-homeui-backend.service >/dev/null 2>&1; then
    sed -e "s|@PORT@|$PORT|g" -e "s|@EXTPORT@|$EXTPORT|g" "$SRC/systemd/gate.json.in" > "$GATE_FILE.new"
    if ! cmp -s "$GATE_FILE.new" "$GATE_FILE" 2>/dev/null; then
        mv "$GATE_FILE.new" "$GATE_FILE"
        say "Registering the web UI in the Wiren Board menu"
        systemctl restart wb-homeui-backend || warn "wb-homeui-backend restart failed"
    else
        rm -f "$GATE_FILE.new"
    fi
    GATE_OK=1
else
    warn "This firmware has no homeui gates: the web UI listens on 127.0.0.1:${PORT} only."
    warn "Open it through an SSH tunnel: ssh -L ${PORT}:127.0.0.1:${PORT} root@<controller>"
fi

# ---- the classic wb-rules device would fight over /devices/suncalc --------------
OLD_RULES="$(grep -lE "defineVirtualDevice\(\s*['\"]suncalc['\"]" /etc/wb-rules/*.js 2>/dev/null || true)"
if [ -n "$OLD_RULES" ]; then
    warn "These wb-rules scripts also create the 'suncalc' device:"
    printf '     %s\n' $OLD_RULES >&2
    warn "Disable them (rename to .js.disabled) or turn off 'Публиковать устройство suncalc' in the web UI."
fi

if [ "$UPGRADE" = 1 ]; then systemctl restart "$NAME"; else systemctl start "$NAME"; fi
sleep 2
systemctl is-active --quiet "$NAME" || { journalctl -u "$NAME" -n 30 --no-pager; die "Service failed to start"; }

VER="$(sed -n 's/^VERSION = "\(.*\)"$/\1/p' "$DIR/app/hcl_bridge.py")"
say "wb-hcl $VER is running"
if [ "$GATE_OK" = 1 ]; then
    say "Web UI: Wiren Board menu → Интеграции → Освещение HCL  (or http://<controller>:${EXTPORT}/)"
fi
