#!/bin/bash
# The warehouse on this Mac: the gateway's request logs and the eval results, loaded into
# DuckDB and modelled with dbt. Nothing is sent anywhere; see docs/warehouse.md.
#
#   bash ~/Switchyard/deploy/mac/warehouse.sh             load what is new, build and test the models
#   bash ~/Switchyard/deploy/mac/warehouse.sh report      spend, tasks, eval runs and graded traffic
#   bash ~/Switchyard/deploy/mac/warehouse.sh reconcile   check the warehouse against the ledger
#   bash ~/Switchyard/deploy/mac/warehouse.sh sql "SELECT * FROM switchyard_marts.daily_spend"
#   bash ~/Switchyard/deploy/mac/warehouse.sh load | build
#
# The DuckDB file is data/warehouse/switchyard.duckdb, to open with any DuckDB client when
# nothing else has it open.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
cd "$ROOT" || exit 1

case "${1:-run}" in
  -h | --help) sed -n '2,13p' "$HERE/warehouse.sh"; exit 0 ;;
  run | load | build | reconcile | report | sql) ;;
  *) echo "Unknown command: $1. Try --help." >&2; exit 2 ;;
esac

[ -f .env ] || { echo "Run deploy/mac/setup.sh first." >&2; exit 1; }
mkdir -p data/warehouse
COMPOSE=(docker compose --progress quiet -f compose.yaml -f deploy/mac/compose.mac.yaml --profile warehouse)
"${COMPOSE[@]}" build --quiet warehouse
if [ $# -eq 0 ]; then set -- run; fi
exec "${COMPOSE[@]}" run --rm -T warehouse "$@"
