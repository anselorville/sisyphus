#!/usr/bin/env bash
# Stop all sisyphus services: frontend, backend, model-gateway and the
# agent-runtime sidecar. Safe to run repeatedly -- cleanup is idempotent.
#
# Only processes from THIS checkout are stopped (scripts/ports.sh): a server
# from another project on one of our ports is reported and left alone.
#
# Usage: scripts/stop.sh

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

source "$REPO_ROOT/scripts/ports.sh"
load_ports || exit 1

echo "==> Stopping sisyphus services..."
# Consumers first (frontend, backend), then what they call (gateway, sidecar).
stop_service frontend
stop_service backend
stop_service gateway
stop_service sidecar

for port in "$FRONTEND_PORT" "$BACKEND_PORT" "$GATEWAY_PORT" "$SIDECAR_PORT"; do
  if port_listening "$port"; then
    echo "    NOTE: port ${port} still answers (another process -- left alone). 'scripts/start.sh status' shows who."
  fi
done

echo "==> All services stopped."
