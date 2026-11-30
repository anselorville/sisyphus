#!/usr/bin/env bash
# Restart only the Python backend (the media plane), leaving the sidecar,
# gateway and frontend running. Used by the Device Steward's `service_action`
# tool and handy by hand.
#
#   scripts/restart-backend.sh
#
# The port is WEBRTC_PORT (scripts/ports.env: 7860, or .env). Only this
# checkout's backend is stopped -- a browser or device connected to the port is
# a client, not a listener, and is never touched. Its log is
# /tmp/sisyphus-backend.log. Any open voice connection drops while it restarts.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

source "$REPO_ROOT/scripts/ports.sh"
load_ports || exit 1

BACKEND_LOG="/tmp/sisyphus-backend.log"

echo "==> Stopping backend on port ${BACKEND_PORT}..."
stop_service backend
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
