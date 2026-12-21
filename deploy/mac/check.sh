#!/bin/bash
# Check that Switchyard is up on this Mac and that Ensemble's calls go through it. Changes nothing.
#
#   bash ~/Switchyard/deploy/mac/check.sh
#
# To get the newest version of this check first (setup.sh is not run, and nothing restarts):
#
#   curl -fsSL https://github.com/0vertrained/Switchyard/archive/refs/heads/main.tar.gz | tar -xz --strip-components=1 -C ~/Switchyard && bash ~/Switchyard/deploy/mac/check.sh
#
# It looks at Docker and the stack, the gateway, Tailscale Serve, Ensemble's key and the calls Ensemble has
# made with it. If there are no calls, it offers to check from Ensemble's server, over Tailscale SSH, that
# the server can reach this Mac. Last, it says whether any alert is firing (deploy/mac/alerts.sh).
#
# Options:
#   --server NAME   Ensemble's server, as Tailscale names it (default: ensemble)

# Not -e: every check runs, and each says what it found.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
cd "$ROOT" || exit 1

SERVER="${ENSEMBLE_SERVER:-ensemble}"
while [ $# -gt 0 ]; do
  case "$1" in
    --server)
      [ $# -ge 2 ] || { echo "--server needs a name." >&2; exit 2; }
      SERVER="$2"
      shift
      ;;
    -h | --help) sed -n '2,15p' "$HERE/check.sh"; exit 0 ;;
    *) echo "Unknown option: $1. Try --help." >&2; exit 2 ;;
  esac
  shift
done

TAILNET_PORT=8080
fixes=0
IP=""

ok() { printf 'ok    %s\n' "$*"; }
fix() {
  printf 'FIX   %s\n' "$*"
  fixes=$((fixes + 1))
}
step() { printf '\n== %s\n' "$*"; }

compose() { docker compose -f compose.yaml -f deploy/mac/compose.mac.yaml "$@"; }
admin() { compose exec -T gateway python - "$@" < deploy/mac/keys.py 2>&1; }

env_get() {
  [ -f .env ] || return 0
  grep -E "^$1=" .env | tail -n 1 | cut -d= -f2- || true
}

find_tailscale() {
  if [ -n "${SWITCHYARD_TAILSCALE:-}" ]; then
    echo "$SWITCHYARD_TAILSCALE"
  elif command -v tailscale > /dev/null 2>&1; then
    command -v tailscale
  elif [ -x /Applications/Tailscale.app/Contents/MacOS/Tailscale ]; then
    echo /Applications/Tailscale.app/Contents/MacOS/Tailscale
  fi
}
ts() { TAILSCALE_BE_CLI=1 "$TS" "$@"; }

LOCAL_PORT="$(env_get SWITCHYARD_LOCAL_PORT)"
LOCAL_PORT="${LOCAL_PORT:-8080}"

step "Switchyard on this Mac"
docker_up=no
if ! command -v docker > /dev/null 2>&1; then
  fix "Docker is not installed. Run setup.sh first."
elif ! docker info > /dev/null 2>&1; then
  fix "Docker is not running. Open Docker Desktop, wait until it says it is running, and check again."
else
  docker_up=yes
  expected="$(compose config --services 2> /dev/null | wc -l | tr -d ' ')"
  running="$(compose ps --status running --services 2> /dev/null | wc -l | tr -d ' ')"
  if [ "$expected" -gt 0 ] && [ "$running" -ge "$expected" ]; then
    ok "All $expected parts of the stack are running."
  else
    fix "$running of $expected parts of the stack are running. Start the rest: cd $ROOT && docker compose up -d"
  fi
fi

if curl -fsS "http://127.0.0.1:$LOCAL_PORT/readyz" > /dev/null 2>&1; then
  ok "The gateway is ready at http://127.0.0.1:$LOCAL_PORT."
else
  fix "The gateway does not answer at http://127.0.0.1:$LOCAL_PORT. Its log: cd $ROOT && docker compose logs gateway"
fi

TS="$(find_tailscale)"
if [ -z "$TS" ]; then
  fix "Tailscale's command was not found. Install Tailscale and sign in."
else
  IP="$(ts ip -4 2> /dev/null | head -n 1 || true)"
  # A stopped Tailscale still gives its last address, so ask whether it is running too.
  state="$(ts status 2> /dev/null || true)"
  if [ -z "$IP" ] || grep -q "^Tailscale is stopped" <<< "$state"; then
    fix "Tailscale is off on this Mac, so Ensemble's server cannot reach Switchyard. Open Tailscale and connect."
  else
    served="$(ts serve status 2> /dev/null || true)"
    if grep -qE -- "tcp://[^ ]+:$TAILNET_PORT" <<< "$served" && grep -qF -- "|--> tcp://127.0.0.1:$LOCAL_PORT" <<< "$served"; then
      ok "Tailscale Serve forwards http://$IP:$TAILNET_PORT to the gateway."
    elif grep -qE -- "/v1/? +proxy +http://127\.0\.0\.1:$LOCAL_PORT/v1" <<< "$served"; then
      fix "Tailscale Serve shares the gateway the first way setup.sh did it, which Ensemble's server cannot reach by address. Run setup.sh again."
    else
      fix "Tailscale Serve is not sharing the gateway. Run setup.sh again to share it."
    fi
  fi
fi

step "Ensemble's calls"
calls=unknown
if [ "$docker_up" = yes ]; then
  report="$(admin status || true)"
  if grep -qE '^(ok|FIX|none) ' <<< "$report"; then
    printf '%s\n' "$report"
    fixes=$((fixes + $(grep -c '^FIX ' <<< "$report" || true)))
    if grep -q '^none ' <<< "$report"; then calls=no; else calls=yes; fi
  else
    fix "Switchyard's ledger could not be read: $(head -n 1 <<< "$report")"
  fi
else
  fix "Not checked, since Docker is not running."
fi

if [ "$calls" = no ] && [ "$fixes" -eq 0 ] && [ -n "$IP" ]; then
  step "From Ensemble's server"
  printf 'Either nothing in Ensemble has asked for a model yet, or its server cannot reach this Mac.\n'
  printf 'Check from the server, over Tailscale SSH? [y/N] '
  answer=""
  IFS= read -r answer || true
  case "$answer" in
    y | Y | yes | Yes | YES)
      reached="$(ssh -o ConnectTimeout=20 "root@$SERVER" "curl -s -o /dev/null -w '%{http_code} ' --max-time 20 http://$IP:$TAILNET_PORT/v1/models; curl -s -o /dev/null -w '%{http_code}' --max-time 20 http://$IP:$TAILNET_PORT/admin/keys")" || reached="no answer from $SERVER"
      case "$reached" in
        "401 401") ok "The server reaches Switchyard, which asks it for a key. Nothing is in the way." ;;
        "000 "*) fix "The server cannot reach this Mac. On the server, as root: ufw insert 1 allow out on tailscale0 to $IP port $TAILNET_PORT proto tcp" ;;
        "404 404") fix "The server reaches this Mac, but Tailscale Serve shares the gateway the first way setup.sh did it. Run setup.sh again." ;;
        *) fix "The server's check answered '$reached', not '401 401'." ;;
      esac
      ;;
  esac
fi

step "Alerts"
bash "$HERE/alerts.sh" >/dev/null 2>&1
case $? in
  0) ok "No alerts firing. bash $HERE/alerts.sh shows where the objectives stand." ;;
  1) fix "Alerts are firing: bash $HERE/alerts.sh says which, and what to do." ;;
  *) fix "Prometheus could not be asked about alerts: see the stack's state above." ;;
esac

printf '\n'
if [ "$fixes" -gt 0 ]; then
  printf 'Something needs fixing: see FIX above.\n'
  exit 1
elif [ "$calls" = yes ]; then
  printf "Everything checks out: Ensemble's calls go through Switchyard on this Mac.\n"
else
  printf "Switchyard is ready, but Ensemble has not called it yet. In Ensemble's Settings, check that Switchyard\n"
  printf "is under Other model services and switchyard/ensemble is the model that designs, writes and checks code.\n"
  printf "Then send the aide a message, or start a run, and check again.\n"
fi
