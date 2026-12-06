#!/usr/bin/env bash
# One-shot dev launcher: stops any previously-running sidecar, model-gateway,
# backend AND frontend, then starts them fresh. Safe to re-run repeatedly --
# cleanup is built in. It only ever stops processes from THIS checkout (see
# scripts/ports.sh): another project's server on a port we also use is left
# alone and reported.
#
#   scripts/start.sh            # stop old instances, start everything
#   scripts/start.sh stop       # just stop everything, start nothing
#   scripts/start.sh status     # what runs where, and whether it is stale
#   START_NO_LOG_WINDOWS=1 scripts/start.sh   # don't open Terminal log-tail windows
#
# Ports (scripts/ports.env, table in docs/ports.md): backend 7860, sidecar 7861,
# model-gateway 7862, frontend 1420. The first three can be overridden in .env.
#
# Startup order (sidecar first, per the agent-runtime integration spec):
#   1. Check Node meets agent-runtime/package.json's engines.node requirement.
#   2. Build the sidecar if dist/ is missing (it's gitignored -- a fresh
#      checkout never has it) and start it, waiting for its port to come up.
#   3. Build (if needed) and start the Rust model-gateway.
#   4. Start the Python backend (which bridges to the sidecar over loopback
#      WebSocket -- see app/realtime/event_bridge.py), then the frontend.
# The sidecar and gateway are optional at runtime -- app/server.py and
# app/realtime/event_bridge.py both degrade gracefully if they are unreachable --
# so a sidecar/gateway build or start failure is a warning here, never fatal:
# this script's exit code reflects only backend+frontend, as it always has.
#
# Sidecar:  node agent-runtime/dist/index.js                      (AGENT_RUNTIME_PORT)
# Gateway:  model-gateway/target/release/sisyphus-model-gateway    (MODEL_GATEWAY_PORT)
# Backend:  uv run python -m app.server                            (WEBRTC_PORT)
# Frontend: npm --prefix client run dev  (Vite, fixed port 1420 -- pinned by
#           client/vite.config.ts strictPort, so cleanup and the app's default
#           server address stay predictable. Pure web app: no Rust/Tauri in the
#           run path; src-tauri is unused template scaffolding.)
#
# NOTE: the frontend port is reclaimed from any vite process, including Claude
# Code's own Preview server if one holds 1420 -- intentional, because this script
# runs the stack YOURSELF. Claude Code sessions should keep using the Preview
# feature for the frontend instead.
#
# Logs: /tmp/sisyphus-{sidecar,gateway,backend,frontend}.log

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

# Ports and the "is this one of ours" rule: scripts/ports.sh (reads scripts/ports.env).
source "$REPO_ROOT/scripts/ports.sh"
load_ports || exit 1

# `status` only reads; it starts and stops nothing.
if [[ "${1:-}" == "status" ]]; then
  shift
  exec python3 "$REPO_ROOT/scripts/status.py" "$@"
fi

SIDECAR_LOG="/tmp/sisyphus-sidecar.log"
GATEWAY_LOG="/tmp/sisyphus-gateway.log"
BACKEND_LOG="/tmp/sisyphus-backend.log"
FRONTEND_LOG="/tmp/sisyphus-frontend.log"
SIDECAR_ENTRY="$REPO_ROOT/agent-runtime/dist/index.js"
GATEWAY_DIR="$REPO_ROOT/model-gateway"
GATEWAY_BIN="$GATEWAY_DIR/target/release/sisyphus-model-gateway"

spawn_detached() {
  local log_file="$1"
  shift
  python3 - "$log_file" "$@" <<'PY'
import subprocess, sys
log_path = sys.argv[1]
cmd = sys.argv[2:]
with open(log_path, "wb") as log_fp:
    subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=log_fp,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )
PY
}

echo "==> Stopping any existing services..."
# Consumers first, then what they call. Each stop only touches this checkout's
# listeners (and stray copies of them); anything else is reported and left alone.
stop_service frontend
stop_service backend
stop_service gateway
stop_service sidecar

# Make sure every port is actually free before launching replacements. Without
# this, a new process can fail with EADDRINUSE while the OLD one keeps serving
# stale code -- the "修复不生效" trap in docs/lessons-learned.md.
wait_port_free "$SIDECAR_PORT" || true
wait_port_free "$GATEWAY_PORT" || true
wait_port_free "$BACKEND_PORT" || true
wait_port_free "$FRONTEND_PORT" || true

if [[ "${1:-}" == "stop" ]]; then
  echo "==> Stopped. (start nothing: 'stop' given)"
  exit 0
fi

# --- Step 1: Node version check --------------------------------------------
# The sidecar's own package.json pins a minimum Node version; check it up
# front so a too-old Node produces one clear message here instead of an
# opaque crash from `tsc`/`node` later. Never fatal to the whole script --
# see the header comment for why.
NODE_OK=0
if command -v node &>/dev/null; then
  REQUIRED_NODE_RANGE="$(node -p "require('$REPO_ROOT/agent-runtime/package.json').engines.node" 2>/dev/null || true)"
  REQUIRED_NODE_VERSION="${REQUIRED_NODE_RANGE#>=}"
  CURRENT_NODE_VERSION="$(node --version 2>/dev/null | sed 's/^v//' || true)"
  if [[ -z "$REQUIRED_NODE_VERSION" || -z "$CURRENT_NODE_VERSION" ]]; then
    echo "==> WARNING: could not verify Node version against agent-runtime/package.json engines.node -- attempting to start the sidecar anyway."
    NODE_OK=1
  elif [[ "$(printf '%s\n%s\n' "$REQUIRED_NODE_VERSION" "$CURRENT_NODE_VERSION" | sort -V | head -n1)" == "$REQUIRED_NODE_VERSION" ]]; then
    NODE_OK=1
  else
    echo "==> WARNING: Node ${CURRENT_NODE_VERSION} does not satisfy agent-runtime's required engines.node (>=${REQUIRED_NODE_VERSION}) -- skipping the sidecar (backend/frontend still start)."
  fi
else
  echo "==> WARNING: node not found on PATH -- skipping the agent-runtime sidecar (backend/frontend still start)."
fi

# --- Step 2: build (if needed) and start the sidecar ------------------------
# dist/ is gitignored, so it is missing on a fresh checkout -- and it silently
# goes STALE whenever the TypeScript sources change (the old build keeps
# answering and "fixes don't take effect", see docs/lessons-learned.md). So
# rebuild when dist is missing OR any source / dependency manifest is newer.
sidecar_needs_build() {
  [[ ! -f "$SIDECAR_ENTRY" ]] && return 0
  local newer
  newer="$(find "$REPO_ROOT/agent-runtime/src" "$REPO_ROOT/agent-runtime/package.json" \
    "$REPO_ROOT/agent-runtime/package-lock.json" "$REPO_ROOT/agent-runtime/tsconfig.json" \
    -type f -newer "$SIDECAR_ENTRY" -print -quit 2>/dev/null || true)"
  [[ -n "$newer" ]]
}

if [[ "$NODE_OK" -eq 1 ]] && sidecar_needs_build; then
  echo "==> Building agent-runtime sidecar (dist/ missing or older than its sources)..."
  if ! npm --prefix "$REPO_ROOT/agent-runtime" run build; then
    echo "==> WARNING: agent-runtime build failed -- skipping the sidecar (backend/frontend still start)."
    NODE_OK=0
  fi
fi

if [[ "$NODE_OK" -eq 1 && -f "$SIDECAR_ENTRY" ]]; then
  echo "==> Starting sidecar (node agent-runtime/dist/index.js) on port ${SIDECAR_PORT}..."
  # Source .env into this subshell first (set -a auto-exports every var it
  # defines) so cloud LLM provider keys (ANTHROPIC_API_KEY, DEEPSEEK_API_KEY,
  # etc.) reach the sidecar's process env -- pi-ai (the sidecar's provider
  # auth layer, see @earendil-works/pi-ai) resolves those directly from
  # process.env, and unlike the Python backend (which loads .env itself via
  # python-dotenv), plain `node dist/index.js` never reads .env on its own.
  (
    cd "$REPO_ROOT"
    set -a
    [[ -f "$REPO_ROOT/.env" ]] && source "$REPO_ROOT/.env"
    set +a
    AGENT_RUNTIME_PORT="$SIDECAR_PORT" spawn_detached "$SIDECAR_LOG" node "$SIDECAR_ENTRY"
  ) >/dev/null 2>&1 </dev/null
fi

# --- Step 3: wait for the sidecar to be healthy (if we tried to start it) --
SIDECAR_OK=0
if [[ "$NODE_OK" -eq 1 && -f "$SIDECAR_ENTRY" ]]; then
  wait_port_listening "$SIDECAR_PORT" && SIDECAR_OK=1 || true
  if [[ "$SIDECAR_OK" -ne 1 ]]; then
    echo "==> WARNING: sidecar did not bind port ${SIDECAR_PORT} within timeout -- check ${SIDECAR_LOG} (backend/frontend still start)."
  fi
fi

# --- Step 3.5: build (if needed) and start Rust model-gateway ---------------
GATEWAY_OK=0
gateway_needs_build() {
  [[ ! -x "$GATEWAY_BIN" ]] && return 0
  local newer
  newer="$(find "$GATEWAY_DIR/src" "$GATEWAY_DIR/Cargo.toml" \
    -type f -newer "$GATEWAY_BIN" -print -quit 2>/dev/null || true)"
  [[ -n "$newer" ]]
}

if [[ -d "$GATEWAY_DIR" ]] && command -v cargo &>/dev/null; then
  if gateway_needs_build; then
    echo "==> Building Rust model-gateway (release)..."
    (cd "$GATEWAY_DIR" && cargo build --release) || echo "==> WARNING: model-gateway build failed -- Python fallback pool will be used."
  fi
  if [[ -x "$GATEWAY_BIN" ]]; then
    echo "==> Starting Rust model-gateway on port ${GATEWAY_PORT}..."
    (
      cd "$REPO_ROOT"
      set -a
      [[ -f "$REPO_ROOT/.env" ]] && source "$REPO_ROOT/.env"
      set +a
      MODEL_GATEWAY_PORT="$GATEWAY_PORT" spawn_detached "$GATEWAY_LOG" "$GATEWAY_BIN"
    ) >/dev/null 2>&1 </dev/null
    wait_port_listening "$GATEWAY_PORT" && GATEWAY_OK=1 || true
    if [[ "$GATEWAY_OK" -ne 1 ]]; then
      echo "==> WARNING: model-gateway did not bind port ${GATEWAY_PORT} within timeout -- check ${GATEWAY_LOG}"
    fi
  fi
fi

# --- Step 4: start the Python backend, then the frontend --------------------
echo "==> Starting backend (uv run python -m app.server) on port ${BACKEND_PORT}..."
# The outer redirections fully detach the launcher subshells (not just the
# nohup'd children) from this script's stdio -- without them, a caller that
# pipes our output (e.g. `scripts/start.sh | tee`) hangs at EOF because the
# lingering subshell still holds the pipe's write end.
(cd "$REPO_ROOT" && spawn_detached "$BACKEND_LOG" uv run python -m app.server)

echo "==> Starting frontend (npm --prefix client run dev) on port ${FRONTEND_PORT}..."
(cd "$REPO_ROOT" && spawn_detached "$FRONTEND_LOG" npm --prefix client run dev)

BACKEND_OK=0
FRONTEND_OK=0
wait_port_listening "$BACKEND_PORT" && BACKEND_OK=1 || true
wait_port_listening "$FRONTEND_PORT" && FRONTEND_OK=1 || true
SIDECAR_PID="$(listener_pid "$SIDECAR_PORT")"
GATEWAY_PID="$(listener_pid "$GATEWAY_PORT")"
BACKEND_PID="$(listener_pid "$BACKEND_PORT")"
FRONTEND_PID="$(listener_pid "$FRONTEND_PORT")"

echo ""
echo "==> Summary"
if [[ "$SIDECAR_OK" -eq 1 ]]; then
  echo "    Sidecar:  RUNNING  pid=${SIDECAR_PID}  ws://127.0.0.1:${SIDECAR_PORT}  log=${SIDECAR_LOG}"
else
  echo "    Sidecar:  NOT RUNNING (optional -- see ${SIDECAR_LOG} if this is unexpected)"
fi
if [[ "$GATEWAY_OK" -eq 1 ]]; then
  echo "    Gateway:  RUNNING  pid=${GATEWAY_PID}  http://127.0.0.1:${GATEWAY_PORT}  log=${GATEWAY_LOG}"
else
  echo "    Gateway:  NOT RUNNING (Python fallback pool active -- see ${GATEWAY_LOG} if unexpected)"
fi
if [[ "$BACKEND_OK" -eq 1 ]]; then
  echo "    Backend:  RUNNING  pid=${BACKEND_PID}  http://localhost:${BACKEND_PORT}  log=${BACKEND_LOG}"
else
  echo "    Backend:  FAILED to bind port ${BACKEND_PORT} -- check ${BACKEND_LOG}"
fi
if [[ "$FRONTEND_OK" -eq 1 ]]; then
  echo "    Frontend: RUNNING  pid=${FRONTEND_PID}  http://localhost:${FRONTEND_PORT}  log=${FRONTEND_LOG}"
else
  echo "    Frontend: FAILED to bind port ${FRONTEND_PORT} -- check ${FRONTEND_LOG}"
fi
echo "    Details and health: scripts/start.sh status"
# Exit status only reflects backend+frontend -- same contract as before this
# task's sidecar integration -- the sidecar degrades gracefully by design
# (see the header comment), so its absence alone must not fail this script.
[[ "$BACKEND_OK" -eq 1 && "$FRONTEND_OK" -eq 1 ]] || exit 1
echo ""
echo "    Open http://localhost:${FRONTEND_PORT} and press the power switch to connect."

# --- Open log-tail windows (macOS Terminal); set START_NO_LOG_WINDOWS=1 to skip ---
if [[ -z "${START_NO_LOG_WINDOWS:-}" ]] && command -v osascript &>/dev/null && [[ "$(uname)" == "Darwin" ]]; then
  echo ""
  echo "==> Opening log-tail windows..."
  if [[ "$SIDECAR_OK" -eq 1 ]]; then
    osascript -e "tell app \"Terminal\" to do script \"echo '=== Sidecar log: ${SIDECAR_LOG} ===' && tail -f ${SIDECAR_LOG}\"" &
  fi
  osascript -e "tell app \"Terminal\" to do script \"echo '=== Backend log: ${BACKEND_LOG} ===' && tail -f ${BACKEND_LOG}\"" &
  osascript -e "tell app \"Terminal\" to do script \"echo '=== Frontend log: ${FRONTEND_LOG} ===' && tail -f ${FRONTEND_LOG}\"" &
  echo "    Terminal windows opened for log monitoring."
fi
