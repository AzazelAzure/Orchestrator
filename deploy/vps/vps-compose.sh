#!/usr/bin/env bash
# Redacted compose wrapper — never let podman-compose dump interpolated -e KEY=value
# to a terminal. Requires COMPOSE_PROJECT_NAME, compose file, and env file.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REDACTOR="${VPS_COMPOSE_REDACTOR:-$SCRIPT_DIR/redact_compose_output.py}"

die() { printf 'vps-compose: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
usage: vps-compose.sh [--project NAME] [--file COMPOSE.yml] [--env-file PATH] <compose-args...>

Environment (or flags):
  COMPOSE_PROJECT_NAME / --project   required project name (e.g. portfolio)
  COMPOSE_FILE / --file              compose YAML (default: docker-compose.yml)
  COMPOSE_ENV_FILE / --env-file      required secrets env file (mode must not be world-readable)

All stdout/stderr from compose is streamed through redact_compose_output.py.
For `up` / `up -d` / `up --build`, success is silent; failures print a redacted log only.
EOF
}

PROJECT_NAME="${COMPOSE_PROJECT_NAME:-}"
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.yml}"
ENV_FILE="${COMPOSE_ENV_FILE:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    --project) PROJECT_NAME="$2"; shift 2 ;;
    --file) COMPOSE_FILE="$2"; shift 2 ;;
    --env-file) ENV_FILE="$2"; shift 2 ;;
    --) shift; break ;;
    -*)
      # allow unknown flags to fall through to compose once required args parsed
      break
      ;;
    *) break ;;
  esac
done

[[ -n "$PROJECT_NAME" ]] || die "COMPOSE_PROJECT_NAME / --project is required"
[[ -n "$ENV_FILE" ]] || die "COMPOSE_ENV_FILE / --env-file is required"
[[ -f "$COMPOSE_FILE" ]] || die "compose file missing: $COMPOSE_FILE"
[[ -f "$ENV_FILE" ]] || die "env file missing: $ENV_FILE"
[[ -f "$REDACTOR" ]] || die "redactor missing: $REDACTOR"

mode="$(stat -c '%a' "$ENV_FILE" 2>/dev/null || stat -f '%OLp' "$ENV_FILE")"
# Reject world-readable (other read bit)
if [[ "$((8#$mode & 4))" -ne 0 ]]; then
  die "env file is world-readable (mode $mode): $ENV_FILE"
fi

if command -v podman-compose >/dev/null 2>&1; then
  COMPOSE_BIN=(podman-compose)
elif docker compose version >/dev/null 2>&1; then
  COMPOSE_BIN=(docker compose)
elif command -v docker-compose >/dev/null 2>&1; then
  COMPOSE_BIN=(docker-compose)
else
  die "no compose provider (podman-compose / docker compose)"
fi

redact() {
  python3 "$REDACTOR" "$@"
}

compose_raw() {
  "${COMPOSE_BIN[@]}" -p "$PROJECT_NAME" -f "$COMPOSE_FILE" --env-file "$ENV_FILE" "$@"
}

# Stream all output through redactor; preserve compose exit code.
compose_safe() {
  local rc=0
  set +e
  set -o pipefail
  compose_raw "$@" 2>&1 | redact
  rc=$?
  set +o pipefail
  set -e
  return "$rc"
}

# Quiet up: capture to tempfile; on success discard; on failure print redacted.
compose_quiet_up() {
  local tmp rc=0
  tmp="$(mktemp)"
  chmod 600 "$tmp"
  set +e
  compose_raw up "$@" >"$tmp" 2>&1
  rc=$?
  set -e
  if [[ "$rc" -eq 0 ]]; then
    rm -f "$tmp"
    return 0
  fi
  printf 'vps-compose: up failed (output redacted):\n' >&2
  redact "$tmp" >&2
  rm -f "$tmp"
  return "$rc"
}

if [[ $# -eq 0 ]]; then
  usage
  exit 2
fi

# Detect up family (first non-global compose verb)
verb=""
for arg in "$@"; do
  case "$arg" in
    -*) continue ;;
    *) verb="$arg"; break ;;
  esac
done

case "$verb" in
  up) compose_quiet_up "${@:2}" ;;
  *) compose_safe "$@" ;;
esac
