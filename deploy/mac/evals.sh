#!/bin/bash
# Run an eval suite on this Mac: four Claude models, through Switchyard, within a spending cap.
#
#   bash ~/Switchyard/deploy/mac/evals.sh                       the smoke suite, $1.00 cap
#   bash ~/Switchyard/deploy/mac/evals.sh smoke --cap 0.50
#   bash ~/Switchyard/deploy/mac/evals.sh smoke --models anthropic/claude-haiku-5-5,anthropic/claude-sonnet-5-5
#
# The first time, it starts Temporal and the eval worker beside the gateway, and makes the eval
# engine a gateway key of its own: only the models below, at most $5 a day, no samples kept.
# Results are written to data/evals/<run>/ as results.parquet and summary.json, and the run can
# be watched in Temporal's web UI at http://localhost:8233.
#
# A suite is a name in evals/suites (smoke) or a .jsonl or .parquet file in that folder.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
cd "$ROOT" || exit 1

MODELS="anthropic/claude-haiku-4-5,anthropic/claude-haiku-5-5,anthropic/claude-sonnet-5-5,anthropic/claude-opus-5-5"
SUITE="smoke"
CAP="1.00"
if [ $# -gt 0 ] && [ "${1#-}" = "$1" ]; then
  SUITE="$1"
  shift
fi
while [ $# -gt 0 ]; do
  case "$1" in
    --cap) CAP="${2:?--cap needs dollars}"; shift ;;
    --models) MODELS="${2:?--models needs a list}"; shift ;;
    -h | --help) sed -n '2,15p' "$HERE/evals.sh"; exit 0 ;;
    *) echo "Unknown option: $1. Try --help." >&2; exit 2 ;;
  esac
  shift
done
case "$SUITE" in
  *.jsonl | *.parquet) FILE="$SUITE" ;;
  *) FILE="$SUITE.jsonl" ;;
esac
[ -f "evals/suites/$FILE" ] || { echo "No suite at evals/suites/$FILE." >&2; exit 2; }

compose() { docker compose -f compose.yaml -f deploy/mac/compose.mac.yaml --profile evals "$@"; }
env_get() {
  [ -f .env ] || return 0
  grep -E "^$1=" .env | tail -n 1 | cut -d= -f2- || true
}
env_put() {
  local tmp
  tmp="$(mktemp .env.XXXXXX)"
  if [ -f .env ]; then grep -v -E "^$1=" .env > "$tmp" || true; fi
  printf '%s=%s\n' "$1" "$2" >> "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" .env
}

[ -f .env ] || { echo "Run deploy/mac/setup.sh first." >&2; exit 1; }
# The key may call only the models it was made for, so other models get a new key.
if [ -z "$(env_get SWITCHYARD_EVALS_KEY)" ] || [ "$(env_get SWITCHYARD_EVALS_MODELS)" != "$MODELS" ]; then
  echo "Making the eval engine a gateway key for: $MODELS"
  made="$(compose exec -T gateway python - evals-key "$MODELS" < deploy/mac/keys.py 2>&1 || true)"
  case "$made" in
    "key "*)
      env_put SWITCHYARD_EVALS_KEY "${made#key }"
      env_put SWITCHYARD_EVALS_MODELS "$MODELS"
      ;;
    *) echo "The key could not be made: ${made#fail }" >&2; exit 1 ;;
  esac
fi

mkdir -p data/evals
echo "Starting Temporal and the eval worker (the first time builds an image)."
# Not --wait: Temporal's first start can take minutes, and the run below waits for it anyway.
compose up -d --build temporal evals
compose exec -T evals switchyard-evals run "/app/suites/$FILE" --models "$MODELS" --cap "$CAP"
