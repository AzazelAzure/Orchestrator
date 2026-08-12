#!/usr/bin/env bash
# Thin Orchestrator VPS compose entry — always redacted.
# Prefer: hq-vps-compose orch <args>
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
ENV_FILE="${ORCH_ENV_FILE:-$ROOT/.env.vps}"
FILE="${ORCH_COMPOSE_FILE:-$ROOT/deploy/vps/docker-compose.bluegreen.yml}"
[[ -f "$FILE" ]] || FILE="$ROOT/docker-compose.yml"
exec env VPS_COMPOSE_REDACTOR="$ROOT/deploy/vps/redact_compose_output.py" \
  bash "$ROOT/deploy/vps/vps-compose.sh" \
  --project "${COMPOSE_PROJECT_NAME:-orchestrator}" \
  --file "$FILE" \
  --env-file "$ENV_FILE" \
  "$@"
