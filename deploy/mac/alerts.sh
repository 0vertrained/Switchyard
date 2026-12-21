#!/bin/bash
# What Switchyard's alerts say now, and where its objectives stand (docs/slos.md). Changes nothing.
#
#   bash ~/Switchyard/deploy/mac/alerts.sh            alerts firing or about to, and the objectives
#   bash ~/Switchyard/deploy/mac/alerts.sh --notify   the same, and a macOS notification for each one firing
#
# Prometheus evaluates deploy/local/slo-rules.yml every 30 seconds. Grafana shows the same on its
# Switchyard objectives dashboard, at http://localhost:3000.
#
# Exits 0 when nothing is firing, 1 when something is, and 2 when Prometheus cannot be asked.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
cd "$ROOT" || exit 2

NOTIFY=""
case "${1:-}" in
  "") ;;
  --notify) NOTIFY=yes ;;
  -h | --help) sed -n '2,11p' "$HERE/alerts.sh"; exit 0 ;;
  *) echo "Unknown option: $1. Try --help." >&2; exit 2 ;;
esac

compose() { docker compose -f compose.yaml -f deploy/mac/compose.mac.yaml "$@"; }
# Prometheus has no port on this Mac, so it is asked from inside its own container.
ask() { compose exec -T prometheus wget -qO- "http://localhost:9090/api/v1/$1" 2>/dev/null; }

alerts="$(ask alerts)" || { echo "Prometheus is not answering: is the stack up? Try deploy/mac/check.sh." >&2; exit 2; }
objectives=""
for expr in \
  "1 - switchyard:sli_bad:ratio_rate30d" \
  "switchyard:availability_budget_left:30d" \
  "1 - switchyard:overhead_slow:ratio_rate30d" \
  "switchyard:overhead_budget_left:30d"; do
  encoded="$(python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1]))' "$expr")"
  objectives+="$(ask "query?query=$encoded" || echo '{}')"$'\n'
done

ALERTS_JSON="$alerts" OBJECTIVES_JSON="$objectives" NOTIFY="$NOTIFY" python3 - <<'PY'
import json, os, subprocess, sys

alerts = json.loads(os.environ["ALERTS_JSON"]).get("data", {}).get("alerts", [])
firing = [a for a in alerts if a.get("state") == "firing"]
pending = [a for a in alerts if a.get("state") == "pending"]

def line(a):
    labels = a.get("labels", {})
    where = ", ".join(f"{k} {v}" for k, v in labels.items() if k not in ("alertname", "severity"))
    severity = labels.get("severity", "")
    head = f"{labels.get('alertname')} ({severity}{', ' + where if where else ''})"
    note = a.get("annotations", {})
    return head, note.get("summary", ""), note.get("what_to_do", "")

if not firing and not pending:
    print("No alerts firing.")
for title, items in (("Firing", firing), ("About to fire", pending)):
    if items:
        print(f"{title}:")
        for a in items:
            head, summary, todo = line(a)
            print(f"  {head}\n    {summary}")
            if todo:
                print(f"    What to do: {todo}")

names = ["Requests answered (objective 99.5%)", "  availability budget left",
         "Answers under 50 ms overhead (objective 99%)", "  overhead budget left"]
print("\nOver the last 30 days:")
for name, raw in zip(names, os.environ["OBJECTIVES_JSON"].splitlines(), strict=False):
    try:
        result = json.loads(raw)["data"]["result"]
        value = float(result[0]["value"][1]) if result else None
    except (ValueError, KeyError, IndexError):
        value = None
    shown = "no requests yet" if value is None or value != value else f"{value:.2%}"
    print(f"  {name}: {shown}")

if os.environ.get("NOTIFY"):
    for a in firing:
        head, summary, _ = line(a)
        script = 'display notification (item 2 of argv) with title (item 1 of argv)'
        subprocess.run(["osascript", "-e", f"on run argv\n{script}\nend run", f"Switchyard: {head}", summary],
                       check=False)
sys.exit(1 if firing else 0)
PY
