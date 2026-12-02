#!/usr/bin/env bash
# Restart only the Python backend (the media plane), leaving the sidecar,
# gateway and frontend running. Used by the Device Steward's `service_action`
# tool and handy by hand.
#
#   scripts/restart-backend.sh            # graceful TERM, then start
#   scripts/restart-backend.sh --hard     # SIGKILL, then start (see below)
#
# The port is WEBRTC_PORT (scripts/ports.env: 7860, or .env). Only this
# checkout's backend is stopped -- a browser or device connected to the port is
# a client, not a listener, and is never touched. Its log is
# /tmp/sisyphus-backend.log. Any open voice connection drops while it restarts.
#
# --hard exists for the hardware voice terminal. Its WebSocket client
# (esp_websocket_client) reconnects by itself after a *transport* error but
# stops for good after a clean CLOSE handshake, unless the firmware sets
# `enable_close_reconnect`. The board in the field runs a build from before
# that flag was added, so a graceful shutdown leaves it silent until someone
# power-cycles it. SIGKILL resets the TCP connection instead, which the device
# does treat as a transport error -- it comes back on its own in ~3s. The cost
# is skipping the backend's clean shutdown (in-flight turns, log flush), which
# is why this is opt-in rather than the default.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

source "$REPO_ROOT/scripts/ports.sh"
load_ports || exit 1

BACKEND_LOG="/tmp/sisyphus-backend.log"
HARD_STOP=0
case "${1:-}" in
  --hard) HARD_STOP=1 ;;
  "") ;;
  *) echo "usage: $0 [--hard]" >&2; exit 2 ;;
esac

if [[ "$HARD_STOP" -eq 1 ]]; then
  echo "==> Hard-stopping backend on port ${BACKEND_PORT} (abrupt drop)..."
  for pid in $(lsof -tiTCP:"${BACKEND_PORT}" -sTCP:LISTEN 2>/dev/null || true); do
    cmd="$(ps -o command= -p "$pid" 2>/dev/null || true)"
    if _is_owned backend "$cmd"; then
      kill -9 "$pid" 2>/dev/null || true
    else
      echo "    WARNING: port ${BACKEND_PORT} is held by another process (pid=${pid}) -- left alone"
    fi
  done
else
  echo "==> Stopping backend on port ${BACKEND_PORT}..."
  stop_service backend
fi
wait_port_free "$BACKEND_PORT" || {
  echo "==> Backend port ${BACKEND_PORT} is still held by another process -- not starting. See: scripts/start.sh status" >&2
  exit 1
}

echo "==> Starting backend (uv run python -m app.server)..."
nohup uv run python -m app.server >"$BACKEND_LOG" 2>&1 </dev/null &
if wait_port_listening "$BACKEND_PORT"; then
  echo "==> Backend RUNNING on port ${BACKEND_PORT}  log=${BACKEND_LOG}"
else
  echo "==> Backend FAILED to bind port ${BACKEND_PORT} -- see ${BACKEND_LOG}" >&2
  exit 1
fi
