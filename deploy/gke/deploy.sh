#!/usr/bin/env bash
# Switchyard on GKE Autopilot for a day (docs/gke.md, ADR 0013): create it, run the failure drill
# at several replica counts, load the warehouse into BigQuery once, and tear it all down.
#
#   deploy/gke/deploy.sh [--project ID] up          create everything and deploy the stack
#   deploy/gke/deploy.sh [--project ID] drill N     run the failure drill at N gateway replicas
#       [--rps R] [--duration S] [--outage error|hang] [--via-service]
#   deploy/gke/deploy.sh [--project ID] bigquery    load the request logs into BigQuery, once
#   deploy/gke/deploy.sh [--project ID] status      what runs, and what it costs an hour
#   deploy/gke/deploy.sh [--project ID] down        delete everything up created
#
# --yes answers yes to the questions up and down ask before they create or delete anything, for
# a run whose plan someone has already read and agreed to (SWITCHYARD_GKE_YES=1 does the same).
#
# The project is --project or SWITCHYARD_GCP_PROJECT; the region SWITCHYARD_GCP_REGION
# (us-central1). It needs docker with buildx, gcloud with gke-gcloud-auth-plugin, kubectl and
# openssl. Terraform runs from its official image, so it needs no install. kubectl talks to this
# cluster through deploy/gke/.work/kubeconfig and leaves ~/.kube/config alone.
#
# Written for the bash that ships with macOS (3.2) as well as newer ones.
set -euo pipefail

ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
HERE="$ROOT/deploy/gke"
TF_DIR="$HERE/terraform"
K8S="$HERE/k8s"
RESULTS="$ROOT/docs/results/phase-6"
TERRAFORM_IMAGE=hashicorp/terraform:1.17.3
NAMESPACE=switchyard
PROJECT=${SWITCHYARD_GCP_PROJECT:-}
ASSUME_YES=${SWITCHYARD_GKE_YES:-}
REGION=${SWITCHYARD_GCP_REGION:-us-central1}

# Autopilot's list prices in us-central1, December 2026, for the estimates printed here. Check
# https://cloud.google.com/kubernetes-engine/pricing before relying on them.
VCPU_HOUR=0.0445
GIB_HOUR=0.0049225

# The kubeconfig and the overlays rendered for each run live here, ignored by git.
LOCAL="$HERE/.work"
export KUBECONFIG="$LOCAL/kubeconfig"

WORK=$(mktemp -d)
HPA_RESTORE=""
cleanup() {
  if [[ -n $HPA_RESTORE ]]; then
    echo "Putting the autoscaler back to $HPA_RESTORE replicas"
    kubectl -n "$NAMESPACE" patch hpa gateway --type merge -p \
      "{\"spec\":{\"minReplicas\":${HPA_RESTORE%-*},\"maxReplicas\":${HPA_RESTORE#*-}}}" >/dev/null || true
  fi
  rm -rf "$WORK" "$LOCAL/overlays"
}
trap cleanup EXIT

say() { printf '\n==> %s\n' "$*"; }
note() { printf '    %s\n' "$*"; }
die() {
  printf 'deploy.sh: %s\n' "$*" >&2
  exit 1
}

# The comment at the top of this file.
usage() { awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "${BASH_SOURCE[0]}"; }

confirm() {
  local answer
  if [[ -n $ASSUME_YES ]]; then
    printf '%s [y/N] yes (--yes)\n' "$1"
    return 0
  fi
  read -r -p "$1 [y/N] " answer </dev/tty
  [[ $answer == y || $answer == yes ]]
}

need() {
  local command
  for command in "$@"; do
    command -v "$command" >/dev/null || die "needs $command: see docs/gke.md, Before you start"
  done
}

# Terraform from its image, with your application default credentials, read-only.
terraform() {
  local adc="${CLOUDSDK_CONFIG:-$HOME/.config/gcloud}/application_default_credentials.json"
  [[ -f $adc ]] || die "no application default credentials: run gcloud auth application-default login"
  docker info >/dev/null 2>&1 || die "Docker is not running"
  docker run --rm -i --user "$(id -u):$(id -g)" \
    -v "$TF_DIR:/work" -w /work -v "$adc:/adc.json:ro" \
    -e GOOGLE_APPLICATION_CREDENTIALS=/adc.json -e HOME=/tmp \
    -e TF_IN_AUTOMATION=1 -e CHECKPOINT_DISABLE=1 \
    -e TF_VAR_project_id="$PROJECT" -e TF_VAR_region="$REGION" \
    "$TERRAFORM_IMAGE" "$@"
}

k() { kubectl -n "$NAMESPACE" "$@"; }

# Names from Terraform's outputs (outputs.tf, deploy_env), so that they are made in one place.
load_outputs() {
  local outputs key value
  outputs=$(terraform output -raw deploy_env 2>/dev/null) ||
    die "nothing created yet in this folder's Terraform state: run deploy.sh up"
  while IFS='=' read -r key value; do
    case $key in
      PROJECT) [[ $value == "$PROJECT" ]] || die "Terraform's state is for project $value, not $PROJECT" ;;
      REGION) [[ $value == "$REGION" ]] || die "Terraform's state is for region $value, not $REGION" ;;
      CLUSTER) CLUSTER=$value ;;
      REGISTRY) REGISTRY=$value ;;
      BUCKET) BUCKET=$value ;;
      GATEWAY_GSA) GATEWAY_GSA=$value ;;
      WAREHOUSE_GSA) WAREHOUSE_GSA=$value ;;
      BQ_LOCATION) BQ_LOCATION=$value ;;
      BQ_DATASET) BQ_DATASET=$value ;;
    esac
  done <<<"$outputs"
}

get_credentials() {
  mkdir -p "$LOCAL"
  gcloud container clusters get-credentials "$CLUSTER" --region "$REGION" --project "$PROJECT" \
    >/dev/null 2>"$WORK/gcloud.err" || {
    cat "$WORK/gcloud.err" >&2
    return 1
  }
}

# The tag of the images the gateway runs, for the Jobs to use the same build.
current_tag() {
  local image
  image=$(k get deployment gateway \
    -o jsonpath='{.spec.template.spec.containers[?(@.name=="gateway")].image}' 2>/dev/null) || true
  [[ -n $image ]] || die "the gateway is not deployed: run deploy.sh up"
  TAG=${image##*:}
}

# Renders one of the kustomize folders (k8s, k8s/jobs/drill, k8s/jobs/warehouse) with the
# images and the Google Cloud names filled in, through an overlay written for this run only.
# kustomize takes only a relative path to it, so the overlay sits at a known depth below here.
render() {
  local base=$1 overlay="$LOCAL/overlays/${1//\//-}"
  shift
  mkdir -p "$overlay"
  {
    cat <<EOF
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources: ["../../../$base"]
images:
  - {name: switchyard-gateway, newName: "$REGISTRY/gateway", newTag: "$TAG"}
  - {name: switchyard-fake-provider, newName: "$REGISTRY/fake-provider", newTag: "$TAG"}
  - {name: switchyard-warehouse, newName: "$REGISTRY/warehouse", newTag: "$TAG"}
EOF
    if [[ $# -gt 0 ]]; then
      echo "patches:"
      local patch
      for patch in "$@"; do
        echo "  - patch: |-"
        printf '%s\n' "$patch" | sed 's/^/      /'
      done
    fi
  } >"$overlay/kustomization.yaml"
  kubectl kustomize --load-restrictor LoadRestrictionsNone "$overlay"
}

render_stack() {
  render k8s \
    "apiVersion: v1
kind: ServiceAccount
metadata:
  name: gateway
  namespace: $NAMESPACE
  annotations: {iam.gke.io/gcp-service-account: $GATEWAY_GSA}" \
    "apiVersion: v1
kind: ServiceAccount
metadata:
  name: warehouse
  namespace: $NAMESPACE
  annotations: {iam.gke.io/gcp-service-account: $WAREHOUSE_GSA}" \
    "apiVersion: v1
kind: PersistentVolume
metadata: {name: switchyard-request-logs}
spec:
  csi: {driver: gcsfuse.csi.storage.gke.io, volumeHandle: $BUCKET}" \
    "apiVersion: v1
kind: ConfigMap
metadata: {name: gcp, namespace: $NAMESPACE}
data: {project: $PROJECT, bigquery-location: $BQ_LOCATION, bigquery-dataset: $BQ_DATASET}"
}

# True once a Job has finished, either way.
job_finished() {
  local types
  types=$(k get job "$1" -o jsonpath='{.status.conditions[?(@.status=="True")].type}' 2>/dev/null) ||
    return 1
  [[ " $types " == *" Complete "* || " $types " == *" Failed "* ]]
}

job_succeeded() {
  [[ $(k get job "$1" -o jsonpath='{.status.succeeded}' 2>/dev/null) == 1 ]]
}

wait_for_job() {
  local name=$1 minutes=$2 waited=0
  until job_finished "$name"; do
    ((waited += 5)) || true
    ((waited < minutes * 60)) || die "the $name Job did not finish in $minutes minutes: kubectl -n $NAMESPACE describe job $name"
    sleep 5
  done
}

# What the running pods request, and so what they cost an hour on Autopilot.
cost_now() {
  k get pods --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{range .spec.containers[*]}{.resources.requests.cpu} {.resources.requests.memory}{"\n"}{end}{range .spec.initContainers[*]}{.resources.requests.cpu} {.resources.requests.memory}{"\n"}{end}{end}' |
    awk -v vcpu="$VCPU_HOUR" -v gib="$GIB_HOUR" '
      function cpu(v) { return v ~ /m$/ ? substr(v, 1, length(v) - 1) / 1000 : v + 0 }
      function mem(v) {
        if (v ~ /Gi$/) return substr(v, 1, length(v) - 2) + 0
        if (v ~ /Mi$/) return substr(v, 1, length(v) - 2) / 1024
        if (v ~ /Ki$/) return substr(v, 1, length(v) - 2) / 1048576
        return v / 1073741824
      }
      NF { c += cpu($1); m += mem($2) }
      END {
        printf "    The running pods request %.2f vCPU and %.2f GiB: about $%.2f an hour,\n", c, m, c * vcpu + m * gib
        printf "    plus $0.10 an hour for the cluster unless the GKE free tier covers it.\n"
      }'
}

# ---- up --------------------------------------------------------------------------------------

build_and_push() {
  if git -C "$ROOT" rev-parse --git-dir >/dev/null 2>&1; then
    TAG=$(git -C "$ROOT" rev-parse --short=12 HEAD)
    if [[ -n $(git -C "$ROOT" status --porcelain -- gateway tools config warehouse pyproject.toml uv.lock) ]]; then
      TAG="$TAG-dirty-$(date -u +%Y%m%d%H%M%S)"
    fi
  else
    TAG=$(date -u +%Y%m%d%H%M%S)
  fi
  say "Building the gateway, fake provider and warehouse images for linux/amd64, tagged $TAG"
  note "They go to $REGISTRY: about 1 GB, \$0.10 a GB a month past the first 0.5 GB."
  note "On an Apple Silicon Mac the builds run under emulation, so expect several minutes."
  note "gcloud adds a credential helper for ${REGISTRY%%/*} to ~/.docker/config.json."
  gcloud auth configure-docker "${REGISTRY%%/*}" --quiet >/dev/null 2>&1
  docker buildx build --platform linux/amd64 --push \
    -f "$ROOT/gateway/Dockerfile" -t "$REGISTRY/gateway:$TAG" "$ROOT"
  docker buildx build --platform linux/amd64 --push \
    -f "$ROOT/tools/fake_provider/Dockerfile" -t "$REGISTRY/fake-provider:$TAG" "$ROOT"
  docker buildx build --platform linux/amd64 --push --build-arg TARGET=bigquery \
    -t "$REGISTRY/warehouse:$TAG" "$ROOT/warehouse"
}

create_secrets() {
  kubectl apply -f "$K8S/namespace.yaml" >/dev/null
  if k get secret switchyard >/dev/null 2>&1; then
    note "The Secret switchyard exists: keeping its admin token, prompt-hash key and Postgres password."
  else
    say "Creating the Secret switchyard: an admin token, a prompt-hash key and a Postgres password"
    note "Generated here with openssl, sent straight to the cluster, never written to a file."
    local admin hash password
    admin=$(openssl rand -hex 32)
    hash=$(openssl rand -hex 32)
    password=$(openssl rand -hex 24)
    k create secret generic switchyard --from-env-file=<(printf '%s\n' \
      "admin-token=$admin" "prompt-hash-key=$hash" "postgres-password=$password" \
      "database-url=postgresql://switchyard:$password@postgres:5432/switchyard") >/dev/null
  fi
  # Real providers' keys go in only when named: SWITCHYARD_GKE_PROVIDER_KEYS="ANTHROPIC_API_KEY".
  # The drill uses the fake providers and needs none.
  if [[ -n ${SWITCHYARD_GKE_PROVIDER_KEYS:-} ]]; then
    local name lines=""
    for name in $SWITCHYARD_GKE_PROVIDER_KEYS; do
      [[ $name =~ ^[A-Z][A-Z0-9_]*_API_KEY$ ]] || die "$name does not look like a provider key's name"
      [[ -n ${!name:-} ]] || die "$name is not set in this shell"
      lines+="$name=${!name}"$'\n'
    done
    say "Copying $SWITCHYARD_GKE_PROVIDER_KEYS from this shell into the Secret provider-keys"
    k create secret generic provider-keys --from-env-file=<(printf '%s' "$lines") \
      --dry-run=client -o yaml | k apply -f - >/dev/null
  fi
}

cmd_up() {
  need docker gcloud gke-gcloud-auth-plugin kubectl openssl
  docker buildx version >/dev/null 2>&1 || die "needs docker buildx"

  say "Switchyard on GKE Autopilot, in project $PROJECT, region $REGION"
  cat <<EOF
    This creates, billed to the project's billing account:
    - an Autopilot cluster: \$0.10 an hour, which the GKE free tier (\$74.40 a month a billing
      account) covers for one cluster
    - its pods, billed by what they request: 3.1 vCPU and 3.6 GiB with one gateway replica,
      about \$0.16 an hour; about \$0.29 an hour during a drill at four replicas
    - a 10 GiB balanced persistent disk for Postgres: about \$0.03 a day
    - an image repository, a request-log bucket and three BigQuery datasets: cents at this size
    - Managed Prometheus samples, every 30 s from each gateway replica: cents a day
    - three service accounts (nodes, gateway, warehouse loader) and their IAM bindings: no charge
    About \$4 for a day left running, \$6.50 if the free tier does not cover the cluster.
    These are December 2026 list prices: check current ones before running.
EOF

  say "Terraform: planning (deploy/gke/terraform, state kept in that folder)"
  terraform init -input=false >/dev/null
  local planned=0
  terraform plan -input=false -detailed-exitcode -out=tfplan || planned=$?
  case $planned in
    0) note "Nothing to change in Google Cloud." ;;
    2)
      confirm "Create or change what this plan lists?" || die "stopped; nothing was changed"
      say "Terraform: applying (a new cluster takes about ten minutes)"
      terraform apply -input=false tfplan
      ;;
    *) die "terraform plan failed: see above" ;;
  esac
  rm -f "$TF_DIR/tfplan"
  load_outputs

  build_and_push
  get_credentials
  create_secrets

  # The objectives are a Managed Prometheus Rules resource, which its operator's webhook checks:
  # on a new cluster the operator waits for a node like everything else, so wait for it too.
  say "Waiting for Managed Prometheus to accept rules (on a new cluster, a few minutes)"
  local waited=0
  until [[ -n $(kubectl -n gke-gmp-system get endpoints gmp-operator \
    -o jsonpath='{.subsets[*].addresses[*].ip}' 2>/dev/null) ]]; do
    ((waited < 900)) || die "Managed Prometheus's operator did not start within 15 minutes"
    sleep 10
    ((waited += 10)) || true
  done

  say "Applying deploy/gke/k8s: the gateway, two fake providers, Postgres and the objectives"
  note "Nothing gets a public address; reach the gateway with kubectl port-forward."
  render_stack | k apply -f -

  say "Waiting for the pods (Autopilot adds nodes as pods need them: the first start takes minutes)"
  local workload
  for workload in statefulset/postgres deployment/fake-a deployment/fake-b deployment/gateway; do
    k rollout status "$workload" --timeout=20m
  done

  say "Up."
  cost_now
  cat <<EOF

    Next:
      deploy/gke/deploy.sh drill 1        the failure drill at one replica (docs/gke.md has a sweep)
      deploy/gke/deploy.sh status         what runs and what it costs
      deploy/gke/deploy.sh down           when done: everything here bills until then

    To use kubectl yourself: export KUBECONFIG=$KUBECONFIG
    To reach the gateway: kubectl -n $NAMESPACE port-forward svc/gateway 8080
    Its admin token: kubectl -n $NAMESPACE get secret switchyard -o jsonpath='{.data.admin-token}' | base64 --decode
EOF
}

# ---- drill -----------------------------------------------------------------------------------

cmd_drill() {
  local usage="usage: deploy.sh drill N [--rps R] [--duration S] [--outage error|hang] [--via-service]"
  local replicas=${1:-} rps=50 duration=40 outage=error spread=true
  [[ $replicas =~ ^[1-9][0-9]?$ ]] || die "$usage"
  shift
  while [[ $# -gt 0 ]]; do
    case $1 in
      --rps) rps=${2:-}; shift 2 || die "$usage" ;;
      --duration) duration=${2:-}; shift 2 || die "$usage" ;;
      --outage) outage=${2:-}; shift 2 || die "$usage" ;;
      --via-service) spread=false; shift ;;
      *) die "$usage" ;;
    esac
  done
  [[ $rps =~ ^[1-9][0-9]*$ && $duration =~ ^[1-9][0-9]*$ ]] || die "--rps and --duration take whole numbers"
  [[ $outage == error || $outage == hang ]] || die "--outage is error or hang"
  need gcloud gke-gcloud-auth-plugin kubectl
  load_outputs
  get_credentials
  current_tag

  local name="gke-${replicas}-replicas-${rps}rps-${outage}"
  [[ $spread == true ]] || name="$name-via-service"
  mkdir -p "$RESULTS"

  say "Pinning the gateway at $replicas replicas"
  note "Each replica requests 0.6 vCPU and 0.6 GiB with its sidecar: about \$0.03 an hour."
  local min max
  min=$(k get hpa gateway -o jsonpath='{.spec.minReplicas}')
  max=$(k get hpa gateway -o jsonpath='{.spec.maxReplicas}')
  HPA_RESTORE="$min-$max"
  k patch hpa gateway --type merge \
    -p "{\"spec\":{\"minReplicas\":$replicas,\"maxReplicas\":$replicas}}" >/dev/null
  k wait --for=jsonpath='{.status.replicas}'="$replicas" deployment/gateway --timeout=15m >/dev/null
  k wait --for=jsonpath='{.status.readyReplicas}'="$replicas" deployment/gateway --timeout=15m >/dev/null
  # Replicas count each other by a heartbeat every 5 s (rate limits are split by their number),
  # and cluster DNS caches the replicas' addresses for up to 30 s: let both catch up.
  note "All $replicas ready; waiting 30 s for the replicas' heartbeats and DNS to settle."
  sleep 30

  say "The drill: $rps requests/s for $duration s, fake-a answering '$outage' from 25% to 65% of it"
  note "One 1 vCPU pod for a minute or two: under a cent."
  if [[ $spread == true ]]; then
    note "Requests go to each replica in turn."
  else
    note "Requests go through the gateway Service, which balances connections, not requests."
  fi
  k delete job drill --ignore-not-found --wait >/dev/null
  render k8s/jobs/drill "apiVersion: batch/v1
kind: Job
metadata: {name: drill, namespace: $NAMESPACE}
spec:
  template:
    spec:
      containers:
        - name: drill
          env:
            - {name: DRILL_RPS, value: \"$rps\"}
            - {name: DRILL_DURATION, value: \"$duration\"}
            - {name: DRILL_OUTAGE, value: $outage}
            - {name: DRILL_SPREAD, value: \"$spread\"}" | k apply -f - >/dev/null

  # Halfway through the outage phase, note what each pod is using, to see what ran out first.
  local waited=0 log
  while :; do
    log=$(k logs job/drill 2>/dev/null) || true
    grep -q '^2\. Outage' <<<"$log" && break
    job_finished drill && break
    ((waited += 2)) || true
    ((waited < 600)) || die "the drill did not start in 10 minutes: kubectl -n $NAMESPACE describe job drill"
    sleep 2
  done
  if ! job_finished drill; then
    sleep $((duration / 2))
    {
      echo "# kubectl top pods, halfway through the drill's outage phase"
      k top pods 2>&1 || true
      echo
      echo "# kubectl get pods -o wide"
      k get pods -o wide 2>&1 || true
    } >"$RESULTS/$name.pods.txt"
  fi
  wait_for_job drill 20

  k logs job/drill >"$WORK/drill.log"
  sed '/^--- drill report ---$/,$d' "$WORK/drill.log"
  sed '1,/^--- drill report ---$/d' "$WORK/drill.log" >"$WORK/report.json"
  if [[ -s $WORK/report.json ]]; then
    cp "$WORK/report.json" "$RESULTS/$name.json"
    say "Saved docs/results/phase-6/$name.json and $name.pods.txt"
    grep -q "\"replicas\": $replicas," "$RESULTS/$name.json" ||
      note "Warning: the drill did not find $replicas replicas; see \"replicas\" in the report."
  else
    note "The drill wrote no report; its log is above."
  fi
  job_succeeded drill || die "the drill failed: its checks are above"
}

# ---- bigquery --------------------------------------------------------------------------------

cmd_bigquery() {
  need gcloud gke-gcloud-auth-plugin kubectl
  load_outputs
  get_credentials
  current_tag
  mkdir -p "$RESULTS"

  say "Flushing every gateway replica's request log to gs://$BUCKET"
  local pod
  for pod in $(k get pods -l app.kubernetes.io/name=gateway -o name); do
    # The admin token stays in the pod: the request is made there, with its own environment.
    k exec "$pod" -c gateway -- python -c 'import os, urllib.request as u
r = u.Request("http://127.0.0.1:8080/admin/flush", method="POST",
              headers={"Authorization": "Bearer " + os.environ["SWITCHYARD_ADMIN_TOKEN"]})
print(u.urlopen(r, timeout=60).read().decode())' ||
      note "Could not flush $pod; reconcile will show any requests missing from the load."
  done

  say "Loading BigQuery in $PROJECT ($BQ_LOCATION): the loader, dbt build, reconcile and report"
  note "One 1 vCPU, 2 GiB pod for a few minutes. Load jobs are free; each dbt query is capped at"
  note "10 GB billed, inside the free tier's 1 TB a month; storage at this size is in its 10 GB."
  k delete job warehouse --ignore-not-found --wait >/dev/null
  render k8s/jobs/warehouse | k apply -f - >/dev/null
  wait_for_job warehouse 30
  local out
  out="$RESULTS/bigquery-$(date -u +%Y-%m-%d).txt"
  k logs job/warehouse -c warehouse | tee "$out"
  say "Saved ${out#"$ROOT"/}"
  note "The datasets: https://console.cloud.google.com/bigquery?project=$PROJECT"
  job_succeeded warehouse || die "the load or one of its checks failed: see above"
}

# ---- status ----------------------------------------------------------------------------------

cmd_status() {
  need gcloud gke-gcloud-auth-plugin kubectl
  load_outputs
  get_credentials || die "cannot reach the cluster $CLUSTER"
  say "Pods"
  k get pods -o wide
  say "The gateway's autoscaler"
  k get hpa gateway
  say "CPU and memory in use"
  k top pods 2>/dev/null || note "(not available yet)"
  say "Jobs"
  k get jobs 2>/dev/null
  say "Cost"
  cost_now
  if [[ -d $RESULTS ]]; then
    say "Results in docs/results/phase-6"
    ls "$RESULTS"
  fi
}

# ---- down ------------------------------------------------------------------------------------

cmd_down() {
  need gcloud kubectl
  say "Tearing down Switchyard in project $PROJECT"
  cat <<EOF
    This deletes the namespace switchyard (its pods, and Postgres with its disk), then the
    cluster, the image repository and its images, the request-log bucket and its files, the
    BigQuery datasets and their tables, and the service accounts. The project, its enabled APIs
    and the results in docs/results/phase-6 stay.
EOF
  confirm "Delete all of it?" || die "stopped; nothing was deleted"

  load_outputs
  if get_credentials; then
    say "Deleting the namespace, so the persistent disk goes with the cluster's own tools"
    kubectl delete namespace "$NAMESPACE" --ignore-not-found --wait --timeout=10m
    kubectl delete pv switchyard-request-logs --ignore-not-found
    local waited=0 drivers
    while :; do
      drivers=$(kubectl get pv -o jsonpath='{.items[*].spec.csi.driver}' 2>/dev/null) || true
      [[ $drivers == *pd.csi* ]] || break
      ((waited < 300)) || {
        note "A persistent disk is still being deleted; the check after teardown lists it if it stays."
        break
      }
      sleep 5
      ((waited += 5)) || true
    done
  else
    note "Cannot reach the cluster; going on with Terraform."
  fi

  say "Terraform: planning the teardown"
  terraform plan -destroy -input=false -out=tfplan
  confirm "Destroy what this plan lists?" || die "stopped; the cluster's workloads are gone, the rest stays"
  terraform apply -input=false tfplan
  rm -f "$TF_DIR/tfplan"
  rm -rf "$LOCAL"

  say "Checking for disks left behind"
  local left
  left=$(gcloud compute disks list --project "$PROJECT" --filter='name~^pvc-' \
    --format='value(name,zone.basename())' 2>/dev/null) || true
  if [[ -n $left ]]; then
    note "These disks remain and still bill; delete them in the console or with gcloud:"
    printf '      %s\n' "$left"
  else
    note "None. Billing: https://console.cloud.google.com/billing?project=$PROJECT"
  fi
}

# ---- main ------------------------------------------------------------------------------------

main() {
  while [[ $# -gt 0 ]]; do
    case $1 in
      --project) PROJECT=${2:-}; shift 2 || die "--project needs an id" ;;
      --project=*) PROJECT=${1#*=}; shift ;;
      --yes) ASSUME_YES=1; shift ;;
      -h | --help) usage; exit 0 ;;
      *) break ;;
    esac
  done
  local command=${1:-}
  [[ $# -gt 0 ]] && shift
  case $command in
    up | drill | bigquery | status | down) ;;
    *) usage >&2; exit 2 ;;
  esac
  [[ $PROJECT =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]] ||
    die "set SWITCHYARD_GCP_PROJECT or pass --project with a Google Cloud project id"
  "cmd_$command" "$@"
}

main "$@"
