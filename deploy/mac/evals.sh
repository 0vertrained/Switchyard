#!/bin/bash
# Evals on this Mac, through Switchyard, each within a spending cap.
#
#   bash ~/Switchyard/deploy/mac/evals.sh                       the smoke suite, four Claude models, $1.00 cap
#   bash ~/Switchyard/deploy/mac/evals.sh smoke --cap 0.50 --models anthropic/claude-haiku-5-5
#   bash ~/Switchyard/deploy/mac/evals.sh SUITE --judge MODEL   graded by a judge model, not by exact match
#
# Grading Ensemble's real answers, and checking a judge against you:
#
#   bash ~/Switchyard/deploy/mac/evals.sh samples [--limit 200]  Ensemble's sampled calls, as a suite
#   bash ~/Switchyard/deploy/mac/evals.sh grade SUITE            grade its answers by hand at http://localhost:8899
#                                [--target 100] [--order balanced|task|suite]  one role at a time with task
#   bash ~/Switchyard/deploy/mac/evals.sh judge SUITE [--judge MODEL] [--cap 3.00] [--batch]
#                                                              a judge grades the same answers (Sonnet 5.5 by default)
#   bash ~/Switchyard/deploy/mac/evals.sh agreement SUITE        how far the judge's grades match yours
#
# Or two judges, and you grade only the answers they disagree on:
#
#   bash ~/Switchyard/deploy/mac/evals.sh panel SUITE [--judges A,B] [--cap 3.00] [--batch]
#                                                              both judges grade it (Sonnet 5.5 and Opus 5.5
#                                                              by default, each within the cap), then the result
#
# --batch sends the judgments through Anthropic's batch API: half the price, but they take
# minutes to hours, not seconds (most end within the hour, a few take up to a day). A batch
# is sent only if its worst case, every judgment as long as it is allowed to be, fits under
# the cap and the eval key's daily budget; that worst case is about twice the likely cost.
#   bash ~/Switchyard/deploy/mac/evals.sh grade SUITE --disputed  grade just the answers they disagree on
#   bash ~/Switchyard/deploy/mac/evals.sh panel SUITE --report    the result again, with your grades, no new runs
#
# Comparing models on the same prompts, every answer graded by both judges:
#
#   bash ~/Switchyard/deploy/mac/evals.sh compare SUITE --models A,B,C [--batch] [--cap 12] [--answer-cap 20]
#                                                    [--concurrency 2]
#                                                              each model answers SUITE's prompts once; both
#                                                              judges grade each model's answers (--cap is
#                                                              each judge run's; --answer-cap all answers';
#                                                              --concurrency answers asked at once, 1 for a
#                                                              PC that answers one at a time)
#   bash ~/Switchyard/deploy/mac/evals.sh grade SUITE-MODEL --disputed  grade one model's disputed answers
#   bash ~/Switchyard/deploy/mac/evals.sh compare RUN --report [--disputes higher]
#                                                              the models side by side, with your grades; with
#                                                              --disputes higher (or mean), disputes you have not
#                                                              graded are settled by the higher judge (or the mean)
#   bash ~/Switchyard/deploy/mac/evals.sh compare SUITE --models A,B,C --run-id RUN
#                                                              pick a comparison up again where it stopped
#
# What the gateway's routing policies would have done on a comparison's prompts, scored on its
# graded answers, beside each model alone and the best any router could do (docs/router.md):
#
#   bash ~/Switchyard/deploy/mac/evals.sh policies RUN[,RUN] [--route ensemble] [--disputes higher]
#
# A routing policy fitted to one or more comparisons of the same suite, checked on prompts it did not
# learn from, and written to data/evals/learned-policy.yaml (docs/router.md):
#
#   bash ~/Switchyard/deploy/mac/evals.sh learn RUN[,RUN] [--tolerance 0.05] [--disputes higher]
#
# The eval engine's key may spend $5 a day. A batch is sent only if its worst case fits, so a
# comparison judged in batches needs more for the day it runs, then the $5 again:
#
#   bash ~/Switchyard/deploy/mac/evals.sh budget 60             raise the eval key's daily budget to $60
#   bash ~/Switchyard/deploy/mac/evals.sh budget 5              and back
#
# Catching a change that makes answers worse:
#
#   bash ~/Switchyard/deploy/mac/evals.sh baseline RUN           keep a finished run as its suite's baseline
#   bash ~/Switchyard/deploy/mac/evals.sh gate RUN [--max-drop 0.05] [--max-cost-rise 0.2]
#                                                              fail if RUN does worse than that baseline
#
# The first time, it starts Temporal and the eval worker beside the gateway, and makes the eval
# engine a gateway key of its own: only the models it is asked for, at most $5 a day, no samples
# kept. Results are written to data/evals/<run>/ as results.parquet and summary.json, and runs
# can be watched in Temporal's web UI at http://localhost:8233. Sampled suites and your grades
# stay in data/evals/suites and data/evals/grades, on this Mac only.
#
# A suite is a name or a .jsonl or .parquet file in evals/suites (smoke) or data/evals/suites.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
cd "$ROOT" || exit 1

MODELS="anthropic/claude-haiku-4-5,anthropic/claude-haiku-5-5,anthropic/claude-sonnet-5-5,anthropic/claude-opus-5-5"
JUDGE=""
GRADER="exact"
CAP=""
LIMIT="200"
TARGET="100"
ORDER="balanced"
JUDGES="anthropic/claude-sonnet-5-5,anthropic/claude-opus-5-5"
DISPUTED=""
REPORT_ONLY=""
BATCH=""
MODELS_GIVEN=""
ANSWER_CAP="20.00"
RUN=""
CONCURRENCY="2"
ROUTE="ensemble"
DISPUTES="you"
TOLERANCE="0.05"

ACTION="run"
case "${1:-}" in
  samples | grade | judge | agreement | panel | compare | policies | learn) ACTION="$1"; shift ;;
  budget)
    [ -f .env ] || { echo "Run deploy/mac/setup.sh first." >&2; exit 1; }
    said="$(docker compose -f compose.yaml -f deploy/mac/compose.mac.yaml exec -T gateway \
      python - evals-budget ${2:+"$2"} < deploy/mac/keys.py 2>&1 || true)"
    case "$said" in
      "budget "*) echo "The eval key may spend ${said#budget }."; exit 0 ;;
      *) echo "${said#fail }" >&2; exit 1 ;;
    esac
    ;;
  baseline | gate)
    # Both read a finished run's folder; no worker or key needed. Options go to the command.
    ACTION="$1"
    shift
    [ -n "${1:-}" ] && [ "${1#-}" = "$1" ] || { echo "Name a run, such as smoke-20261219-101500-ab12." >&2; exit 2; }
    [ -f .env ] || { echo "Run deploy/mac/setup.sh first." >&2; exit 1; }
    docker compose -f compose.yaml -f deploy/mac/compose.mac.yaml --profile evals build --quiet evals
    exec docker compose -f compose.yaml -f deploy/mac/compose.mac.yaml --profile evals \
      run --rm --no-deps -T evals switchyard-evals "$ACTION" "$@"
    ;;
esac
SUITE=""
if [ $# -gt 0 ] && [ "${1#-}" = "$1" ]; then
  SUITE="$1"
  shift
fi
while [ $# -gt 0 ]; do
  case "$1" in
    --cap) CAP="${2:?--cap needs dollars}"; shift ;;
    --models) MODELS="${2:?--models needs a list}"; MODELS_GIVEN=yes; shift ;;
    --answer-cap) ANSWER_CAP="${2:?--answer-cap needs dollars}"; shift ;;
    --concurrency) CONCURRENCY="${2:?--concurrency needs a number}"; shift ;;
    --route) ROUTE="${2:?--route needs a route name}"; shift ;;
    --disputes) DISPUTES="${2:?--disputes needs you, higher or mean}"; shift ;;
    --tolerance) TOLERANCE="${2:?--tolerance needs a share, such as 0.05}"; shift ;;
    --run-id) RUN="${2:?--run-id needs the run id of a comparison}"; shift ;;
    --judge) JUDGE="${2:?--judge needs a model}"; shift ;;
    --limit) LIMIT="${2:?--limit needs a number}"; shift ;;
    --target) TARGET="${2:?--target needs a number}"; shift ;;
    --order) ORDER="${2:?--order needs balanced, task or suite}"; shift ;;
    --judges) JUDGES="${2:?--judges needs two models}"; shift ;;
    --disputed) DISPUTED="--disputed" ;;
    --report) REPORT_ONLY=yes ;;
    --batch) BATCH="--batch" ;;
    -h | --help) sed -n '2,75p' "$HERE/evals.sh"; exit 0 ;;
    *) echo "Unknown option: $1. Try --help." >&2; exit 2 ;;
  esac
  shift
done

[ -f .env ] || { echo "Run deploy/mac/setup.sh first." >&2; exit 1; }
compose() { docker compose -f compose.yaml -f deploy/mac/compose.mac.yaml --profile evals "$@"; }
env_get() {
  grep -E "^$1=" .env | tail -n 1 | cut -d= -f2- || true
}
env_put() {
  local tmp
  tmp="$(mktemp .env.XXXXXX)"
  grep -v -E "^$1=" .env > "$tmp" || true
  printf '%s=%s\n' "$1" "$2" >> "$tmp"
  chmod 600 "$tmp"
  mv "$tmp" .env
}

# The suite's path inside the eval worker, which sees evals/suites as /app/suites and
# data/evals as /data/evals.
suite_path() {
  local file
  case "$SUITE" in
    "") echo "Name a suite. Try --help." >&2; exit 2 ;;
    *.jsonl | *.parquet) file="$SUITE" ;;
    *) file="$SUITE.jsonl" ;;
  esac
  if [ -f "evals/suites/$file" ]; then
    echo "/app/suites/$file"
  elif [ -f "data/evals/suites/$file" ]; then
    echo "/data/evals/suites/$file"
  else
    echo "No suite named $SUITE in evals/suites or data/evals/suites." >&2
    exit 2
  fi
}

# The key may call only the models it was made for, so a model it lacks gets a new key that
# keeps the old ones too.
ensure_key() {
  local have want model
  have="$(env_get SWITCHYARD_EVALS_MODELS)"
  want="$have"
  for model in ${1//,/ }; do
    case ",$want," in
      *",$model,"*) ;;
      *) want="${want:+$want,}$model" ;;
    esac
  done
  if [ -n "$(env_get SWITCHYARD_EVALS_KEY)" ] && [ "$want" = "$have" ]; then return 0; fi
  if [ -n "$(env_get SWITCHYARD_EVALS_KEY)" ]; then
    # The same key, let call more models: it keeps its budget and what it spent today.
    echo "Letting the eval engine's key call: $want"
    made="$(compose exec -T gateway python - evals-key "$want" < deploy/mac/keys.py 2>&1 || true)"
  else
    echo "Making the eval engine a gateway key for: $want"
    made="$(compose exec -T gateway python - evals-key "$want" --new < deploy/mac/keys.py 2>&1 || true)"
  fi
  case "$made" in
    "key "*)
      env_put SWITCHYARD_EVALS_KEY "${made#key }"
      env_put SWITCHYARD_EVALS_MODELS "$want"
      ;;
    "models "*) env_put SWITCHYARD_EVALS_MODELS "$want" ;;
    *) echo "The key could not be changed: ${made#fail }" >&2; exit 1 ;;
  esac
}

start_worker() {
  mkdir -p data/evals/suites data/evals/grades
  echo "Starting Temporal and the eval worker (the first time builds an image)."
  # Not --wait: Temporal's first start can take minutes, and the commands below wait for it.
  compose up -d --build temporal evals
}

case "$ACTION" in
  samples)
    mkdir -p data/evals/suites
    SUITE="${SUITE:-ensemble-$(date +%Y%m%d)}"
    out="data/evals/suites/${SUITE%.jsonl}.jsonl"
    tmp="$(mktemp "$out.XXXXXX")"
    said="$(mktemp)"
    trap 'rm -f "$tmp" "$said"' EXIT
    if ! compose exec -T gateway python - samples "$LIMIT" < deploy/mac/keys.py > "$tmp" 2> "$said"; then
      echo "The samples could not be read: $(tail -n 3 "$said")" >&2
      exit 1
    fi
    case "$(head -c 10 "$tmp")" in
      '{"error":'*) echo "The samples could not be read: $(head -n 1 "$tmp")" >&2; exit 1 ;;
    esac
    grep -E "^Skipped" "$said" || true
    count="$(grep -c . "$tmp" || true)"
    if [ "$count" = "0" ]; then
      echo "No samples to grade yet. Switchyard keeps about one Ensemble call in five; run Ensemble some more."
      exit 0
    fi
    chmod 600 "$tmp"
    mv "$tmp" "$out"
    echo "Wrote $count of Ensemble's calls to $out, newest first."
    echo "Grade them:  bash $HERE/evals.sh grade $(basename "$out" .jsonl)"
    ;;

  grade)
    path="$(suite_path)"
    port="$(env_get SWITCHYARD_GRADE_PORT)"
    port="${port:-8899}"
    mkdir -p data/evals/grades
    compose build --quiet evals
    url="http://localhost:$port"
    echo "Opening $url. Press 1 to 5 for each answer; press Ctrl+C here when you are done."
    if command -v open > /dev/null; then (sleep 4; open "$url") > /dev/null 2>&1 & fi
    # A container of its own, gone when you stop it; grades are saved as you give them.
    compose run --rm --no-deps -p "127.0.0.1:$port:8899" evals \
      switchyard-evals grade "$path" --host 0.0.0.0 --port 8899 --target "$TARGET" --order "$ORDER" \
      ${DISPUTED:+"$DISPUTED"}
    ;;

  judge)
    path="$(suite_path)"
    JUDGE="${JUDGE:-anthropic/claude-sonnet-5-5}"
    ensure_key "$JUDGE"
    start_worker
    # "recorded" grades the answers the suite holds: nothing is asked again, only judged.
    compose exec -T evals switchyard-evals run "$path" --models recorded \
      --grader judge --judge "$JUDGE" --cap "${CAP:-3.00}" ${BATCH:+"$BATCH"}
    echo
    echo "Compare with your grades:  bash $HERE/evals.sh agreement ${SUITE%.*}"
    ;;

  panel)
    path="$(suite_path)"
    name="$(basename "${SUITE%.*}")"
    if [ -z "$REPORT_ONLY" ]; then
      case "$JUDGES" in
        *,*,*) echo "--judges takes two models." >&2; exit 2 ;;
        *,*) ;;
        *) echo "--judges takes two models, such as $JUDGES." >&2; exit 2 ;;
      esac
      ensure_key "$JUDGES"
      start_worker
      judge_with() {
        compose exec -T evals switchyard-evals run "$path" --models recorded \
          --grader judge --judge "$1" --cap "${CAP:-3.00}" ${BATCH:+"$BATCH"}
      }
      if [ -n "$BATCH" ]; then
        # Batched judges spend their time waiting on the provider, so both wait at once.
        pids=""
        for judge in ${JUDGES//,/ }; do
          echo "Sending $judge's judgments as a batch."
          judge_with "$judge" &
          pids="$pids $!"
        done
        failed=""
        for pid in $pids; do wait "$pid" || failed=yes; done
        [ -z "$failed" ] || { echo "A judge's run failed; see above." >&2; exit 1; }
        echo
      else
        for judge in ${JUDGES//,/ }; do
          echo "Judging with $judge."
          judge_with "$judge"
          echo
        done
      fi
    else
      compose build --quiet evals
    fi
    compose run --rm --no-deps -T evals switchyard-evals panel "$name"
    echo
    echo "Grade what they disagree on:  bash $HERE/evals.sh grade $name --disputed"
    echo "Then the result again:        bash $HERE/evals.sh panel $name --report"
    ;;

  compare)
    if [ -n "$REPORT_ONLY" ]; then
      [ -n "$SUITE" ] || { echo "Name the comparison's run, such as ensemble-20261220-20261221-100000-ab12." >&2; exit 2; }
      compose build --quiet evals
      compose run --rm --no-deps -T evals switchyard-evals compare "$SUITE" --disputes "$DISPUTES"
      exit $?
    fi
    path="$(suite_path)"
    [ -n "$MODELS_GIVEN" ] || {
      echo "Name the models to compare: --models ollama-cloud/gemma4:31b,ollama-cloud/kimi-k2.7-code" >&2
      exit 2
    }
    case "$JUDGES" in
      *,*,*) echo "--judges takes two models." >&2; exit 2 ;;
      *,*) ;;
      *) echo "--judges takes two models, such as $JUDGES." >&2; exit 2 ;;
    esac
    ensure_key "$MODELS,$JUDGES"
    start_worker
    set -- compare-run "$path" --models "$MODELS" --judges "$JUDGES" --cap "${CAP:-12.00}" \
      --answer-cap "$ANSWER_CAP" --concurrency "$CONCURRENCY"
    if [ -n "$BATCH" ]; then set -- "$@" --batch; fi
    if [ -n "$RUN" ]; then set -- "$@" --run-id "$RUN"; fi
    # The runs go on in Temporal if this stops (a closed terminal, a sleeping Mac); --run-id
    # picks the comparison up again without paying twice.
    compose exec -T evals switchyard-evals "$@"
    ;;

  policies | learn)
    [ -n "$SUITE" ] || { echo "Name a comparison's run, such as ensemble-20261220-20261221-100000-ab12." >&2; exit 2; }
    config="$(env_get SWITCHYARD_CONFIG)"
    costs=()
    # What each recorded answer cost, from the ledger by way of the warehouse, when there is one.
    if [ -f data/warehouse/switchyard.duckdb ]; then
      echo "Loading the newest request logs into the warehouse, for what each recorded answer cost."
      if bash "$HERE/warehouse.sh" load >/dev/null 2>&1 &&
        bash "$HERE/warehouse.sh" sql --jsonl "SELECT request_id, max(cost_usd) AS cost_usd FROM switchyard_raw.requests GROUP BY request_id" \
          > data/evals/recorded-costs.jsonl 2>/dev/null; then
        costs=(--recorded-costs /data/evals/recorded-costs.jsonl)
      else
        echo "The warehouse could not say; recorded answers' costs are estimated instead." >&2
      fi
    fi
    compose build --quiet evals
    if [ "$ACTION" = learn ]; then
      compose run --rm --no-deps -T evals switchyard-evals learn-policy "$SUITE" \
        --config "/app/config/${config:-ensemble.yaml}" --route "$ROUTE" --disputes "$DISPUTES" \
        --tolerance "$TOLERANCE" --write /data/evals/learned-policy.yaml ${costs[@]+"${costs[@]}"}
    else
      compose run --rm --no-deps -T evals switchyard-evals score-policies "$SUITE" \
        --config "/app/config/${config:-ensemble.yaml}" --route "$ROUTE" --disputes "$DISPUTES" ${costs[@]+"${costs[@]}"}
    fi
    ;;

  agreement)
    [ -n "$SUITE" ] || { echo "Name a suite. Try --help." >&2; exit 2; }
    compose build --quiet evals
    compose run --rm --no-deps -T evals switchyard-evals agreement "$(basename "${SUITE%.*}")"
    ;;

  run)
    SUITE="${SUITE:-smoke}"
    path="$(suite_path)"
    needed="$MODELS"
    if [ -n "$JUDGE" ]; then
      GRADER="judge"
      needed="$MODELS,$JUDGE"
    fi
    ensure_key "$needed"
    start_worker
    set -- run "$path" --models "$MODELS" --grader "$GRADER" --cap "${CAP:-1.00}"
    if [ -n "$JUDGE" ]; then set -- "$@" --judge "$JUDGE"; fi
    compose exec -T evals switchyard-evals "$@"
    ;;
esac
