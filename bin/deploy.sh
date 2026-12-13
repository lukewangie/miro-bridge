#!/bin/bash
# Install/refresh the Mac side (web UI + auto-pull) as LaunchAgent com.miro-bridge.watch.
# Safe to re-run. Optional env vars:
#   MIRO_BRIDGE_OUT  (default: ~/.miro-bridge/inbox)
#   CALENDAR_NAME    (if set, compiles cal_sync and imports calendar_export_*.json into that Apple Calendar)
set -euo pipefail
cd "$(dirname "$0")/.."
PROJECT="$(pwd -P)"
LABEL=com.miro-bridge.watch
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
OUT="${MIRO_BRIDGE_OUT:-$HOME/.miro-bridge/inbox}"
LOGS="$HOME/Library/Logs/miro-bridge"
ENV_FILE="$HOME/.miro-bridge/bridge.env"

if [ ! -f "$ENV_FILE" ]; then
  echo "Missing $ENV_FILE. Create it first with:"
  echo "  mkdir -p ~/.miro-bridge && chmod 700 ~/.miro-bridge"
  echo "  cat <<'EOF' > ~/.miro-bridge/bridge.env"
  echo "  MIRO_TOKEN=your_miro_token"
  echo "  MIRO_BOARD_ID=your_board_id"
  echo "  EOF"
  echo "  chmod 600 ~/.miro-bridge/bridge.env"
  exit 1
fi

for k in MIRO_TOKEN MIRO_BOARD_ID; do
  grep -q -E "^$k=.+" "$ENV_FILE" || { echo "$k missing in $ENV_FILE"; exit 1; }
done

if [ ! -x .venv/bin/python ]; then
  echo "Creating .venv and installing dependencies..."
  python3 -m venv .venv
  .venv/bin/pip install -q -r requirements.txt
fi

EXTRA_ARGS=""

# Optional Tailscale Serve HTTPS exposure
TSHOST=""
if command -v tailscale >/dev/null 2>&1; then
  TSHOST=$(tailscale status --json 2>/dev/null | python3 -c 'import json,sys; d=json.load(sys.stdin); print((d.get("Self") or {}).get("DNSName","").rstrip("."))' 2>/dev/null || true)
fi
LOCAL_PORT=8818
TS_PORT=8458
if [ -n "$TSHOST" ]; then
  EXTRA_ARGS="${EXTRA_ARGS}    <string>--allow-host</string><string>${TSHOST}:${TS_PORT}</string>
"
fi

# Optional Apple Calendar sync helper
if [ -n "${CALENDAR_NAME:-}" ]; then
  HELPER="$HOME/.miro-bridge/bin/cal_sync"
  mkdir -p "$(dirname "$HELPER")"
  if [ ! -x "$HELPER" ] || [ mac/cal_sync.swift -nt "$HELPER" ] || [ mac/cal_sync.Info.plist -nt "$HELPER" ]; then
    swiftc -O mac/cal_sync.swift -o "$HELPER" -Xlinker -sectcreate -Xlinker __TEXT -Xlinker __info_plist -Xlinker mac/cal_sync.Info.plist
    codesign -s - --force --identifier com.miro-bridge.cal-sync "$HELPER" >/dev/null 2>&1 || true
    echo "built $HELPER"
  fi
  EXTRA_ARGS="${EXTRA_ARGS}    <string>--calendar</string><string>${CALENDAR_NAME}</string>
    <string>--calendar-helper</string><string>${HELPER}</string>
"
fi

mkdir -p "$OUT" "$LOGS" "$(dirname "$PLIST")"
python3 - "$PROJECT" "$HOME" "$OUT" "$EXTRA_ARGS" "$PLIST" <<'PY'
import pathlib, sys
project, home, out, extra, dst = sys.argv[1:6]
tpl = pathlib.Path("bin/com.miro-bridge.watch.plist").read_text(encoding="utf-8")
txt = (tpl.replace("__PROJECT__", project)
          .replace("__HOME__", home)
          .replace("__OUT__", out)
          .replace("__EXTRA_ARGS__", extra.rstrip("\n")))
pathlib.Path(dst).write_text(txt, encoding="utf-8")
PY

plutil -lint "$PLIST" >/dev/null
launchctl bootout "gui/$(id -u)/$LABEL" 2>/dev/null || true
launchctl bootstrap "gui/$(id -u)" "$PLIST"
launchctl kickstart -k "gui/$(id -u)/$LABEL" >/dev/null

if [ -n "$TSHOST" ]; then
  tailscale serve --bg --https="$TS_PORT" "http://127.0.0.1:$LOCAL_PORT" >/dev/null 2>&1 || true
  echo "web UI (Tailscale): https://$TSHOST:$TS_PORT/"
fi
echo "web UI (local): grep 'listening on' $LOGS/watch.log | tail -n 1"
echo "deployed $LABEL -> out=$OUT logs=$LOGS/watch.log"
