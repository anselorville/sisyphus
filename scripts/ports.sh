# shellcheck shell=bash
# Ports and process identity for the Sisyphus launch scripts (start.sh, stop.sh,
# restart-backend.sh). Source it; it does not start or stop anything by itself.
#
#   source "$REPO_ROOT/scripts/ports.sh" && load_ports
#
# The table comes from scripts/ports.env -- the same file scripts/ports.py reads.
# Precedence for the configurable services: environment > .env > ports.env.
# Written for bash 3.2 (macOS /bin/bash): no associative arrays, no ${x^^}.
#
# Run it directly to print the resolved ports (tests/test_ports.py does this):
#   bash scripts/ports.sh

SISYPHUS_REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
_SISYPHUS_PORTS_FILE="$SISYPHUS_REPO_ROOT/scripts/ports.env"

# _ports_read <file> <KEY> -- the value of KEY in a dotenv-style file. The last
# occurrence wins and a trailing "  # comment" is dropped (as in scripts/ports.py).
_ports_read() {
  [[ -f "$1" ]] || return 0
  awk -v key="$2" '
    index($0, key "=") == 1 {
      value = substr($0, length(key) + 2)
      sub(/[ \t]+#.*$/, "", value)
      sub(/^[ \t]+/, "", value)
      sub(/[ \t\r]+$/, "", value)
      last = value
    }
    END { print last }
  ' "$1"
}

# _port_setting <VARIABLE> -- environment > .env > scripts/ports.env.
_port_setting() {
  local value="${!1:-}"
  [[ -n "$value" ]] || value="$(_ports_read "$SISYPHUS_REPO_ROOT/.env" "$1")"
  [[ -n "$value" ]] || value="$(_ports_read "$_SISYPHUS_PORTS_FILE" "$1")"
  printf '%s' "$value"
}

# load_ports -- sets SIDECAR_PORT, GATEWAY_PORT, BACKEND_PORT, FRONTEND_PORT.
# The frontend port is fixed (vite and Tauri are pinned to it), so it is read
# from ports.env only.
load_ports() {
  SIDECAR_PORT="$(_port_setting AGENT_RUNTIME_PORT)"
  GATEWAY_PORT="$(_port_setting MODEL_GATEWAY_PORT)"
  BACKEND_PORT="$(_port_setting WEBRTC_PORT)"
  FRONTEND_PORT="$(_ports_read "$_SISYPHUS_PORTS_FILE" FRONTEND_PORT)"
  local name
  for name in SIDECAR_PORT GATEWAY_PORT BACKEND_PORT FRONTEND_PORT; do
    if ! [[ "${!name}" =~ ^[0-9]+$ ]]; then
      echo "ERROR: ${name} is not a port number: '${!name}' (check .env and scripts/ports.env)" >&2
      return 1
    fi
  done
}

# _port_of <service> / _marker_of <service>
_port_of() {
  case "$1" in
    sidecar) echo "$SIDECAR_PORT" ;;
    gateway) echo "$GATEWAY_PORT" ;;
    backend) echo "$BACKEND_PORT" ;;
    frontend) echo "$FRONTEND_PORT" ;;
  esac
}

_marker_of() {
  case "$1" in
    sidecar) _ports_read "$_SISYPHUS_PORTS_FILE" MARK_SIDECAR ;;
    gateway) _ports_read "$_SISYPHUS_PORTS_FILE" MARK_GATEWAY ;;
    backend) _ports_read "$_SISYPHUS_PORTS_FILE" MARK_BACKEND ;;
    frontend) _ports_read "$_SISYPHUS_PORTS_FILE" MARK_FRONTEND ;;
  esac
}

# _is_owned <service> <command> -- the same rule as scripts/ports.py is_owned().
_is_owned() {
  local marker
  marker="$(_marker_of "$1")"
  [[ -n "$marker" && "$2" == *"$marker"* ]] || return 1
  [[ "$1" == frontend ]] && return 0
  [[ "$2" == *"$SISYPHUS_REPO_ROOT/"* ]]
}

# listener_pid <port> -- the first process with a LISTEN socket on the port.
listener_pid() {
  lsof -tiTCP:"$1" -sTCP:LISTEN 2>/dev/null | head -n1 || true
}

# port_listening <port> -- something answers on loopback (IPv4 or IPv6).
port_listening() {
  nc -z 127.0.0.1 "$1" >/dev/null 2>&1 || nc -z ::1 "$1" >/dev/null 2>&1
}

# wait_port_listening <port> / wait_port_free <port> -- up to ~15 s.
wait_port_listening() {
  local tries=0
  while (( tries < 30 )); do
    port_listening "$1" && return 0
    sleep 0.5
    tries=$((tries + 1))
  done
  return 1
}

wait_port_free() {
  local tries=0
  while (( tries < 30 )); do
    port_listening "$1" || return 0
    sleep 0.5
    tries=$((tries + 1))
  done
  return 1
}

# stop_service <service> -- stop this checkout's <service>: whatever listens on
# its port, plus stray copies that never bound it (hung during start-up).
# Anything else on that port is reported and left alone. TERM first, so the
# sidecar and backend shut down cleanly; KILL only if they are still there
# after ~5 s.
stop_service() {
  local service="$1" port pid cmd pids="" alive tries
  port="$(_port_of "$service")"
  for pid in $(lsof -tiTCP:"$port" -sTCP:LISTEN 2>/dev/null || true); do
    cmd="$(ps -o command= -p "$pid" 2>/dev/null || true)"
    if _is_owned "$service" "$cmd"; then
      pids="$pids $pid"
    else
      echo "    WARNING: port ${port} is held by another process (pid=${pid}: ${cmd:0:90}) -- left alone"
    fi
  done
  while read -r pid cmd; do
    [[ -n "${pid:-}" ]] || continue
    case " $pids " in *" $pid "*) continue ;; esac
    if _is_owned "$service" "$cmd"; then pids="$pids $pid"; fi
  done < <(ps -axo pid=,command=)
  pids="${pids# }"
  [[ -n "$pids" ]] || return 0

  echo "    Stopping ${service} on port ${port}: ${pids}"
  kill $pids 2>/dev/null || true
  tries=0
  while (( tries < 10 )); do
    alive=""
    for pid in $pids; do
      if kill -0 "$pid" 2>/dev/null; then alive="$alive $pid"; fi
    done
    alive="${alive# }"
    [[ -n "$alive" ]] || return 0
    pids="$alive"
    sleep 0.5
    tries=$((tries + 1))
  done
  echo "    ${service} did not exit after TERM -- sending KILL: ${pids}"
  kill -9 $pids 2>/dev/null || true
}

# Run directly: print the resolved ports, one NAME=value per line.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  load_ports || exit 1
  echo "AGENT_RUNTIME_PORT=${SIDECAR_PORT}"
  echo "MODEL_GATEWAY_PORT=${GATEWAY_PORT}"
  echo "WEBRTC_PORT=${BACKEND_PORT}"
  echo "FRONTEND_PORT=${FRONTEND_PORT}"
fi
