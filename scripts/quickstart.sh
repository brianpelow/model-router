#!/usr/bin/env bash
# Times the quickstart from a clean clone to a routed request and its record
# (framework sections 10.4, 11.1 and 13.1, target D12: under 15 minutes).
#
#   scripts/quickstart.sh docker   # what the README tells a new engineer to do
#   scripts/quickstart.sh uv       # the same steps without Docker
#
# Exits non-zero if any step fails or the whole run takes longer than the target.
set -euo pipefail

MODE="${1:-docker}"
TARGET_SECONDS="${QUICKSTART_TARGET_SECONDS:-900}"
PORT="${QUICKSTART_PORT:-8080}"
START=$(date +%s)
cd "$(dirname "$0")/.."

say() { printf '[quickstart %4ss] %s\n' "$(( $(date +%s) - START ))" "$*"; }

if [ "$MODE" = "docker" ]; then
  say "building and issuing a key"
  KEY=$(docker compose run --rm -T router router keys issue t-demo 2>/dev/null | tail -n 1)
  say "starting the gateway"
  docker compose up -d --wait
  run() { docker compose exec -T router "$@"; }
  cleanup() { docker compose down -v >/dev/null 2>&1 || true; }
elif [ "$MODE" = "uv" ]; then
  export MR_KEYS="${MR_KEYS:-$(mktemp -d)/keys.yaml}"
  export MR_EVIDENCE="${MR_EVIDENCE:-$(dirname "$MR_KEYS")/evidence.jsonl}"
  say "installing and issuing a key"
  uv sync --locked --extra server >/dev/null 2>&1
  KEY=$(uv run --extra server router keys issue t-demo --keys "$MR_KEYS" 2>/dev/null | tail -n 1)
  say "starting the gateway"
  uv run --extra server router serve --port "$PORT" >/dev/null 2>&1 &
  PID=$!
  run() { uv run --extra server "$@"; }
  cleanup() { kill "$PID" 2>/dev/null || true; }
else
  echo "usage: $0 docker|uv" >&2
  exit 2
fi
trap cleanup EXIT

case "$KEY" in mr_*) ;; *) echo "no key was issued" >&2; exit 1;; esac

for _ in $(seq 1 60); do
  curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1 && break
  sleep 1
done

say "sending a routed request"
RESPONSE=$(curl -fsS -D - "http://127.0.0.1:$PORT/v1/chat/completions" \
  -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" \
  -H "X-Route-Task: summarize" \
  -H "X-Route-Data-Class: internal" \
  -d '{"model": "fast-small", "messages": [{"role": "user", "content": "Hello"}], "max_tokens": 64}')
DECISION=$(printf '%s' "$RESPONSE" | tr -d '\r' | awk -F': ' 'tolower($1)=="x-route-decision-id"{print $2}')
[ -n "$DECISION" ] || { echo "no decision id in the response" >&2; exit 1; }
say "routed, decision $DECISION"

EVIDENCE="${MR_EVIDENCE:-.router/evidence.jsonl}"
run router records "$EVIDENCE" --tenant t-demo | grep -q "$DECISION" \
  || { echo "decision $DECISION has no record" >&2; exit 1; }
run router verify "$EVIDENCE"
run router replay --policy examples/local/policy.yaml --catalog examples/local/catalog.yaml \
  "$EVIDENCE"

ELAPSED=$(( $(date +%s) - START ))
say "clone to routed request and record: ${ELAPSED}s (target ${TARGET_SECONDS}s)"
if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
  echo "Quickstart ($MODE): routed request and record in ${ELAPSED}s, target ${TARGET_SECONDS}s" \
    >> "$GITHUB_STEP_SUMMARY"
fi
[ "$ELAPSED" -le "$TARGET_SECONDS" ]
