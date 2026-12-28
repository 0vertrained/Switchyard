#!/bin/bash
# Keep Switchyard running on this Mac, for Ensemble's server to reach over Tailscale.
#
# Get it and start it with one line in Terminal. It needs no git:
#
#   mkdir -p ~/Switchyard && curl -fsSL https://github.com/0vertrained/Switchyard/archive/refs/heads/main.tar.gz | tar -xz --strip-components=1 -C ~/Switchyard && bash ~/Switchyard/deploy/mac/setup.sh
#
# The same line updates it later. The code is refreshed, and what this Mac holds is kept: its keys, in .env,
# and the ledger, in Docker's volumes.
#
# What it does, in order:
#   1. Checks for Docker Desktop and Tailscale, and that the ports it needs are free.
#   2. Writes .env beside compose.yaml the first time: random admin, metrics and hashing keys, the Ollama key, and
#      if you give one, an Anthropic key for Switchyard to fall back to Claude with. It asks for keys without
#      showing them. Only your account can read .env.
#   3. Builds and starts the stack with config/ensemble.yaml, and waits for the gateway.
#   4. Sends one short request through the gateway to Ollama Cloud, with a key made for that and revoked after.
#      If Ollama turns it down (a usage limit, a wrong key), it says so and goes on.
#   5. Shares the gateway's port with your tailnet through Tailscale Serve, at http://<this Mac's Tailscale
#      address>:8080/v1. Everything there needs a key, or one of the tokens that stay in .env, apart from health
#      checks. The dashboards stay on this Mac.
#   6. The first time, makes Ensemble's key and shows it, once.
#   7. Offers to let Ensemble's server reach this Mac, which the server's firewall otherwise refuses, and
#      checks that it can.
#
# Options:
#   --new-key       revoke Ensemble's key and make a new one
#   --ollama-key    ask for the Ollama key again
#   --anthropic-key ask for the Anthropic key again (an empty answer turns the fallback to Claude off)
#   --server NAME   Ensemble's server, as Tailscale names it (default: ensemble)
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
cd "$ROOT"

NEW_KEY=no
ASK_OLLAMA=no
ASK_ANTHROPIC=no
SERVER="${ENSEMBLE_SERVER:-ensemble}"
while [ $# -gt 0 ]; do
  case "$1" in
    --new-key) NEW_KEY=yes ;;
    --ollama-key) ASK_OLLAMA=yes ;;
    --anthropic-key) ASK_ANTHROPIC=yes ;;
    --server)
      [ $# -ge 2 ] || { echo "--server needs a name." >&2; exit 2; }
      SERVER="$2"
      shift
      ;;
    -h | --help) sed -n '2,30p' "$HERE/setup.sh"; exit 0 ;;
    *) echo "Unknown option: $1. Try --help." >&2; exit 2 ;;
  esac
  shift
done

# The port Ensemble's server calls on this Mac's Tailscale address.
TAILNET_PORT=8080

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
stop() { printf '\nStopped: %s\n' "$*" >&2; exit 1; }

compose() { docker compose -f compose.yaml -f deploy/mac/compose.mac.yaml "$@"; }

# keys.py runs inside the gateway's container, where the admin token already is.
admin() { compose exec -T gateway python - "$@" < deploy/mac/keys.py 2>&1; }

# The value of $1 in .env, or nothing.
env_get() {
  [ -f .env ] || return 0
  grep -E "^$1=" .env | tail -n 1 | cut -d= -f2- || true
}

# Set $1 to $2 in .env, in place of any line it had. The file stays readable by this account alone.
env_put() {
  local tmp
  tmp="$(mktemp .env.XXXXXX)"
  if [ -f .env ]; then grep -v -E "^$1=" .env > "$tmp" || true; fi
  printf '%s=%s\n' "$1" "$2" >> "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" .env
}

# Whether version $1 (such as 2.29.1-desktop.1) is at least $2.
version_at_least() {
  awk -v have="${1#v}" -v need="$2" 'BEGIN {
    split(have, h, "."); split(need, n, ".")
    for (i = 1; i <= 3; i++) {
      if (h[i] + 0 > n[i] + 0) exit 0
      if (h[i] + 0 < n[i] + 0) exit 1
    }
    exit 0
  }'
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

# Run as a command, not as the app, even when Tailscale's command is the app itself.
ts() { TAILSCALE_BE_CLI=1 "$TS" "$@"; }

port_taken() { command -v lsof > /dev/null 2>&1 && lsof -nP -iTCP:"$1" -sTCP:LISTEN > /dev/null 2>&1; }

step "Checking this Mac"
command -v docker > /dev/null 2>&1 ||
  stop "Docker is not installed. Install Docker Desktop for Mac (Apple silicon) from docker.com, open it once, and run this again."
docker info > /dev/null 2>&1 ||
  stop "Docker is not running. Open Docker Desktop, wait until it says it is running, and run this again."
version="$(docker compose version --short 2> /dev/null || true)"
[ -n "$version" ] || stop "Docker Compose is missing. Update Docker Desktop and run this again."
version_at_least "$version" 2.24.4 ||
  stop "Docker Compose $version is too old: 2.24.4 or newer is needed. Update Docker Desktop and run this again."

TS="$(find_tailscale)"
[ -n "$TS" ] || stop "Tailscale's command was not found. Install Tailscale from tailscale.com or the App Store, sign in, and run this again."
IP="$(ts ip -4 2> /dev/null | head -n 1 || true)"
[ -n "$IP" ] || stop "Tailscale is not connected. Open Tailscale, connect, and run this again."
say "Docker Compose $version, and this Mac is $IP on your tailnet."

LOCAL_PORT="$(env_get SWITCHYARD_LOCAL_PORT)"
LOCAL_PORT="${LOCAL_PORT:-8080}"
GRAFANA_PORT="$(env_get SWITCHYARD_GRAFANA_PORT)"
GRAFANA_PORT="${GRAFANA_PORT:-3000}"
JAEGER_PORT="$(env_get SWITCHYARD_JAEGER_PORT)"
JAEGER_PORT="${JAEGER_PORT:-16686}"
# The ports are Switchyard's own once it runs, so they are only checked before it does.
if [ -z "$(compose ps --status running --quiet gateway 2> /dev/null || true)" ]; then
  for pair in "SWITCHYARD_LOCAL_PORT:$LOCAL_PORT" "SWITCHYARD_GRAFANA_PORT:$GRAFANA_PORT" "SWITCHYARD_JAEGER_PORT:$JAEGER_PORT"; do
    name="${pair%%:*}"
    port="${pair#*:}"
    if port_taken "$port"; then
      stop "Port $port is in use by another program on this Mac. Stop that program, or give Switchyard another port by adding the line $name=$((port + 10000)) to $ROOT/.env, and run this again."
    fi
  done
fi

step "Keys for this Mac"
[ -n "$(env_get COMPOSE_FILE)" ] || env_put COMPOSE_FILE compose.yaml:deploy/mac/compose.mac.yaml
[ -n "$(env_get SWITCHYARD_CONFIG)" ] || env_put SWITCHYARD_CONFIG ensemble.yaml
for name in SWITCHYARD_ADMIN_TOKEN SWITCHYARD_METRICS_TOKEN SWITCHYARD_PROMPT_HASH_KEY GRAFANA_ADMIN_PASSWORD; do
  [ -n "$(env_get "$name")" ] || env_put "$name" "$(openssl rand -hex 24)"
done
if [ "$ASK_OLLAMA" = yes ] || [ -z "$(env_get OLLAMA_API_KEY)" ]; then
  say "Switchyard calls Ollama Cloud with a key of its own. Make one at ollama.com, under Settings and Keys,"
  say "named for this Mac so it can be revoked alone, and paste it here. It is not shown as you paste."
  printf 'Ollama key: '
  ollama_key=""
  IFS= read -rs ollama_key || true
  printf '\n'
  [ -n "$ollama_key" ] || stop "No key was given."
  env_put OLLAMA_API_KEY "$ollama_key"
  ollama_key=""
fi
# Asked once; an empty answer is kept, so it is not asked again unless --anthropic-key is given.
if [ "$ASK_ANTHROPIC" = yes ] || ! grep -qE '^ANTHROPIC_API_KEY=' .env; then
  say "When Ollama cannot answer (a usage limit, an outage), Switchyard can fall back to Claude through"
  say "Anthropic's API. Paste an Anthropic API key to turn that on, or press Enter to skip. It is not shown."
  printf 'Anthropic key (optional): '
  anthropic_key=""
  IFS= read -rs anthropic_key || true
  printf '\n'
  env_put ANTHROPIC_API_KEY "$anthropic_key"
  if [ -n "$anthropic_key" ]; then say "Claude is the fallback."; else say "No fallback to Claude."; fi
  anthropic_key=""
fi
chmod 600 .env
say "Kept in $ROOT/.env, which only your account can read."

step "Building and starting Switchyard (the first time takes a few minutes)"
if ! compose up -d --build --wait --wait-timeout 600; then
  compose ps || true
  compose logs --tail 30 gateway || true
  stop "The stack did not start. What Docker said is above."
fi
ready=no
for _ in $(seq 60); do
  if curl -fsS "http://127.0.0.1:$LOCAL_PORT/readyz" > /dev/null 2>&1; then
    ready=yes
    break
  fi
  sleep 2
done
[ "$ready" = yes ] || stop "The gateway did not become ready. Its log: cd $ROOT && docker compose logs gateway"
say "The gateway answers at http://127.0.0.1:$LOCAL_PORT, on this Mac only."

step "Sending one short request through it to Ollama Cloud"
result="$(admin check || true)"
OLLAMA_OK=yes
case "$result" in
  "ok anthropic/"*)
    say "${result#ok }."
    say "Ollama did not answer, so Claude did. Switchyard falls back to it until Ollama answers again."
    ;;
  "ok "*) say "${result#ok }." ;;
  *)
    OLLAMA_OK=no
    say "It did not get through: ${result#fail }"
    say "The rest goes on: this is between Switchyard and Ollama. See the note at the end."
    ;;
esac

step "Sharing the gateway with your tailnet"
# A TCP forward, not Serve's HTTP mode: that one finds its handler by the name a caller used, and Ensemble's
# server, which does not use Tailscale's DNS, calls by address. The HTTP share of /v1 that setup.sh made
# before goes first.
ts serve --http="$TAILNET_PORT" --set-path=/v1 off > /dev/null 2>&1 || true
ts serve --tcp="$TAILNET_PORT" off > /dev/null 2>&1 || true
ts serve --bg --tcp="$TAILNET_PORT" "tcp://127.0.0.1:$LOCAL_PORT" ||
  stop "Tailscale Serve did not start. What it said is above."
URL="http://$IP:$TAILNET_PORT/v1"
say "Your tailnet reaches it at $URL. Calls need a key, and the admin API and metrics the tokens in .env."

step "Ensemble's key"
if [ "$NEW_KEY" = yes ]; then result="$(admin key --new || true)"; else result="$(admin key || true)"; fi
KEY=""
case "$result" in
  "key "*)
    KEY="${result#key }"
    say "Made: only the route ensemble, at most \$5 a day, and a fifth of its calls kept, redacted, for 30 days."
    ;;
  "exists "*) say "Ensemble has one already (${result#exists }). To replace it, run this again with --new-key." ;;
  *) stop "Ensemble's key could not be made: ${result#fail }" ;;
esac

step "Letting Ensemble's server reach this Mac"
RULE="ufw insert 1 allow out on tailscale0 to $IP port $TAILNET_PORT proto tcp"
say "Ensemble's server refuses to start connections to your devices. To call Switchyard it needs one"
say "exception: this Mac, $IP, on port $TAILNET_PORT, where Switchyard answers only to a key."
say "This runs one command on '$SERVER' as root, over Tailscale SSH:"
say "  $RULE"
printf 'Run it now? [y/N] '
answer=""
IFS= read -r answer || true
done_it=no
case "$answer" in
  y | Y | yes | Yes | YES)
    # The rule, then two checks from the server: calls ask for a key (401), and so does the admin API (401).
    remote="$RULE > /dev/null && { curl -s -o /dev/null -w '%{http_code} ' --max-time 20 $URL/models; curl -s -o /dev/null -w '%{http_code}' --max-time 20 http://$IP:$TAILNET_PORT/admin/keys; }"
    if reached="$(ssh -o ConnectTimeout=20 "root@$SERVER" "$remote")"; then
      if [ "$reached" = "401 401" ]; then
        say "Done. The server reaches Switchyard, which asks it for a key."
        done_it=yes
      else
        say "The rule is in, but the server's check answered '$reached', not '401 401'."
      fi
    else
      say "That did not work. What ssh said is above."
    fi
    ;;
esac
if [ "$done_it" = no ]; then
  say "To do it yourself, open a terminal on the server (ssh root@$SERVER with Tailscale on, or the"
  say "droplet's Recovery Console on DigitalOcean) and run:"
  say "  $RULE"
fi
say "To take it back later, on the server: ${RULE/insert 1 allow/delete allow}"

step "What is left: three settings in Ensemble"
say "Open Ensemble (http://$SERVER:4317), then Settings:"
say "  1. Other model services: choose Switchyard."
say "     Address  $URL"
if [ -n "$KEY" ]; then
  say "     Key      $KEY"
  say "     The key is shown this once and is not kept on this Mac. Paste it only into Ensemble."
else
  say "     Key      the one made the first time this ran. Lost it? Run this again with --new-key."
fi
say "  2. Models: switchyard/ensemble for the model that designs, writes and checks code. The lighter"
say "     roles and the aide use it too while their own fields are empty."
say "  3. Backup models: the Ollama model you use now, such as gemma4:31b. While this Mac sleeps or is off,"
say "     calls go there, and Switchyard is tried again five minutes later."
say ""
say "On this Mac:"
say "  Dashboards  http://localhost:$GRAFANA_PORT (Grafana's By task row shows Ensemble's roles)"
say "  Traces      http://localhost:$JAEGER_PORT"
say "  Admin API   http://127.0.0.1:$LOCAL_PORT/admin/..., with SWITCHYARD_ADMIN_TOKEN from $ROOT/.env"
say "  Update      run the line you started with again"
say "  Stop        cd $ROOT && docker compose down (the ledger is kept; add -v to delete it too)"
say ""
say "To keep it running, turn on starting Docker Desktop when you sign in (Docker Desktop, Settings, General)."
say "A MacBook sleeps when its lid is closed; Ensemble uses its backup model until it wakes."
if [ "$OLLAMA_OK" = no ]; then
  say ""
  say "Note: the check above did not get through, so calls through Switchyard will fail until it does."
  say "If Ollama is out of usage, give Switchyard a fallback: run this again with --anthropic-key. If a key"
  say "was refused, run this again with --ollama-key or --anthropic-key. Then: bash $ROOT/deploy/mac/check.sh"
fi
