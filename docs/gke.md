# Switchyard on GKE Autopilot, for a day (Phase 6)

Phase 1 ran the failure drill on one small machine, so its numbers describe that machine, not the
gateway. This page puts Switchyard on Google Kubernetes Engine for a day to measure it properly: the
drill at one, two and four gateway replicas, each replica given the same half a vCPU. The same day it
runs the objectives and alerts of [slos.md](slos.md) on Google's managed Prometheus, and loads the
warehouse into BigQuery. Then everything is deleted.

[ADR 0013](adr/0013-gke-autopilot-for-a-day.md) says why it is built this way. Everything here is in
[`deploy/gke`](../deploy/gke).

**Status:** it ran on December 21, 2026, for about an hour, and was torn down after. What it measured, and
the fault the first sweep found, are in [phase-6-results.md](phase-6-results.md). CI checks the parts that
need no Google Cloud project (see [What has been checked](#what-has-been-checked)).

## What it creates

| What | Why | Made by |
|---|---|---|
| A GKE Autopilot cluster, regional, in `us-central1` | Runs everything below. Autopilot bills the pods by what they request, not the nodes. | Terraform |
| A service account for the nodes | Logs, metrics and image pulls, and nothing else | Terraform |
| An Artifact Registry repository | The gateway, fake provider and warehouse images, built for `linux/amd64` on your machine | Terraform, then `deploy.sh up` |
| A Cloud Storage bucket for request logs | Every gateway replica writes its Parquet logs there through GKE's Cloud Storage FUSE driver; the warehouse loader reads them | Terraform |
| BigQuery datasets `switchyard_raw`, `_staging` and `_marts` | The warehouse (docs/warehouse.md) | Terraform |
| Service accounts for the gateway and the warehouse loader | Bound to Kubernetes service accounts by Workload Identity, so no key files exist | Terraform |
| The gateway: a Deployment, two Services, an autoscaler and a disruption budget | 0.5 vCPU and 512 MiB a replica, from 1 to 4 replicas on CPU | `deploy.sh up` |
| `fake-a` and `fake-b`, one replica each | The drill's providers, as in `compose.yaml` | `deploy.sh up` |
| Postgres 17, a StatefulSet on a 10 GiB disk | Keys, ledger, audit log | `deploy.sh up` |
| A PodMonitoring and a Rules resource | Managed Prometheus scrapes the gateway every 30 s and evaluates the objectives and alerts | `deploy.sh up` |
| Two Jobs, run when asked | The drill; the warehouse loader | `deploy.sh drill`, `deploy.sh bigquery` |

Nothing gets a public address. The drill runs inside the cluster, and you reach the gateway with
`kubectl port-forward`.

## What a day costs

About **$4 for a day left running**, plus $2.40 if the GKE free tier does not cover the cluster's
fee. Tearing it down after the measurements, a few hours in, costs about $1 to $2. Google's list
prices change: check the [GKE](https://cloud.google.com/kubernetes-engine/pricing),
[Cloud Storage](https://cloud.google.com/storage/pricing), [BigQuery](https://cloud.google.com/bigquery/pricing)
and [Managed Prometheus](https://cloud.google.com/stackdriver/pricing) pages before running it. A new
Google Cloud account's free trial credit would cover all of it.

The assumptions, at `us-central1` list prices in December 2026:

| Item | Assumption | Cost |
|---|---|---|
| Cluster management | $0.10 an hour. The GKE free tier gives each billing account $74.40 a month, one Autopilot cluster's fee. | $2.40 a day, or nothing under the free tier |
| Pods at rest | One gateway replica (0.5 vCPU, 0.5 GiB, and 0.1 vCPU, 0.125 GiB for its FUSE sidecar), two fakes (1 vCPU, 1 GiB each), Postgres (0.5 vCPU, 1 GiB): 3.1 vCPU, 3.6 GiB at $0.0445 a vCPU-hour and $0.0049 a GiB-hour | $0.16 an hour, $3.75 a day |
| Pods during a drill at four replicas | Three more replicas and the drill's 1 vCPU, 1 GiB pod: 5.9 vCPU, 6.5 GiB | $0.30 an hour; a sweep of nine drills takes under an hour |
| The warehouse Job | 1 vCPU, 2 GiB and its sidecar for about five minutes | under a cent |
| Postgres's disk | 10 GiB balanced persistent disk at $0.10 a GiB-month | $0.03 a day |
| Images | About 1 GB stored, at $0.10 a GB-month past the first 0.5 GB; pulls within the region are free | under a cent |
| Request-log bucket | A few MB of Parquet, a few thousand operations | under a cent |
| BigQuery | Load jobs are free; storage and queries stay inside the free tier (10 GB, 1 TB a month); every dbt query is capped at 10 GB billed | nothing |
| Managed Prometheus | About 110 series a gateway replica under the drill (counted on the local stack), scraped every 30 s: about 320,000 samples a replica a day, at $0.06 a million | cents |
| Cloud Logging | Well inside the free 50 GiB a month | nothing |

`deploy.sh status` prints what the pods running at that moment request and cost an hour.

## Before you start

Once, in a browser and in a terminal on your Mac:

1. **A Google Cloud account.** Sign in at <https://console.cloud.google.com> with a Google account.
   A new account is offered free trial credit.
2. **A project.** In the console's project picker, *New project*. Give it a name; note its **project
   ID** (lowercase, such as `switchyard-phase6-4821`), which is what the commands below need.
3. **Billing.** *Billing* → link a billing account to the project. Nothing here runs without one.
4. **A budget alert.** *Billing* → *Budgets & alerts* → *Create budget*: scope it to the project,
   $20, alerts at 50%, 90% and 100%. A budget only sends email; it does not stop anything.
5. **The Google Cloud CLI.** Install it (`brew install --cask google-cloud-sdk`, or the installer at
   <https://cloud.google.com/sdk/docs/install>), then:

   ```bash
   gcloud components install gke-gcloud-auth-plugin   # kubectl's sign-in to GKE
   gcloud auth login                                  # for gcloud itself
   gcloud auth application-default login              # for Terraform
   gcloud config set project PROJECT_ID
   gcloud auth application-default set-quota-project PROJECT_ID
   ```

6. **Docker Desktop**, running, and **kubectl**. Terraform is not needed: `deploy.sh` runs it from
   its official image.

You do not need to enable any APIs by hand: Terraform enables the ones it needs (Compute Engine,
Kubernetes Engine, Artifact Registry, BigQuery, Cloud Storage, Monitoring, Logging, IAM, IAM
credentials, Resource Manager) and leaves them on at teardown. The project must have its default VPC
network, which a new project gets when Compute Engine is enabled.

## Running it

```bash
export SWITCHYARD_GCP_PROJECT=PROJECT_ID     # or pass --project PROJECT_ID to each command
deploy/gke/deploy.sh up
```

`up` prints what it will create and what that costs, shows Terraform's plan and asks before applying
it. Then it builds the three images for `linux/amd64` and pushes them (under emulation on an Apple
Silicon Mac this takes several minutes), creates the Secrets, waits for managed Prometheus to accept
rules (a few minutes on a new cluster), applies the manifests and waits for the pods. The cluster takes
about ten minutes to create, and Autopilot adds nodes as the pods need them. Run `up` again after a
change: it is safe to repeat, and keeps the Secrets it made the first time. If Terraform stops because
an API it just enabled is not ready yet, run `up` again.

The Secret `switchyard` holds an admin token, a prompt-hash key and a Postgres password, generated by
`openssl` and sent straight to the cluster; they are never written to a file. Real providers' keys
are not needed: the drill uses the fake providers. To copy some in from your shell, name them:
`SWITCHYARD_GKE_PROVIDER_KEYS="ANTHROPIC_API_KEY OLLAMA_API_KEY" deploy/gke/deploy.sh up`.

kubectl reaches this cluster through `deploy/gke/.work/kubeconfig`, so your own `~/.kube/config` is
left alone. To use kubectl yourself: `export KUBECONFIG=deploy/gke/.work/kubeconfig`.

### The drill

```bash
deploy/gke/deploy.sh drill 1                         # one replica, 50 requests/s for 40 s
deploy/gke/deploy.sh drill 4 --rps 400 --outage hang
```

`drill N` pins the autoscaler at N replicas, waits for them and for their heartbeats to settle, then
runs [scripts/drill.py](../scripts/drill.py) as a Job in the cluster: the same three checks as Phase 1
(a key over its limit gets 429s, an outage of `fake-a` fails over with no client errors, the ledger
matches what the fakes served). It writes the report to
`docs/results/phase-6/gke-N-replicas-Rrps-OUTAGE.json`, and what each pod was using halfway through to
`….pods.txt`, then puts the autoscaler back.

Two things in the drill are for several replicas, and both work the same against one:

- **It reads every replica.** The gateway's overhead histogram and its ledger buffer are per replica.
  The drill finds every replica through the headless Service `gateway-replicas`, reads each one's
  metrics and flushes each one's ledger before comparing.
- **It spreads requests over the replicas itself.** A Kubernetes Service balances connections, not
  requests, and the drill's client keeps its connections open. In Docker on a Mac, with two replicas
  behind one DNS name, all but one of 2,000 requests went to one replica that way; sent to each
  replica in turn, 1,000 went to each. A capacity measurement needs the second. `--via-service` sends
  requests through the Service instead, to see how a Service spreads them. The report's
  `requests_by_replica` says how they fell.

### Measuring capacity

A replica's capacity here is the highest rate at which every check passes, the gateway's own
overhead stays at a p95 under 50 ms (the [objective](slos.md)), and latency before the outage stays
near its value at low rates. A sweep of nine drills, about half an hour:

```bash
for n in 1 2 4; do
  for per in 50 100 200; do
    deploy/gke/deploy.sh drill "$n" --rps $((n * per))
  done
done
deploy/gke/deploy.sh drill 4 --rps 400 --via-service   # the same load, balanced by connection
deploy/gke/deploy.sh drill 2 --rps 200 --outage hang
```

Extend the rates upward where everything still passes. In each `.pods.txt`, look at what ran out
first. The drill is one Python process on one vCPU: if its pod is near `1000m`, the load generator was
the limit, not the gateway, and its `achieved_rps` falls short of the rate asked for. Each fake is one
process on one vCPU too, and must stay one replica, since the drill checks the ledger against its
counts.

### BigQuery

```bash
deploy/gke/deploy.sh bigquery
```

It flushes every gateway replica's request log to the bucket, then runs the warehouse loader once as
a Job: load what is new, build and test the dbt models, check the warehouse against the Postgres
ledger (`reconcile`), and print the report. The output goes to
`docs/results/phase-6/bigquery-DATE.txt`. Run it after the drills, so their requests are what it
loads.

The loader runs as the warehouse service account through Workload Identity, with BigQuery Data
Editor and Job User on the project and read access to the bucket. On December 21 it loaded 86,654
requests from 57 files, and `reconcile` found the same number of requests and the same cost in the
ledger ([the output](results/phase-6/bigquery-2026-12-21.txt)). On a run of your own, check that
`reconcile` agrees, and that `report` shows the drills' requests under the task `drill`.

### Status, and alerts

`deploy.sh status` lists the pods, the autoscaler, what each pod uses, the Jobs and the cost an hour.

The objectives and alerts are in `deploy/gke/k8s/slo-rules.yaml`, generated from
`deploy/local/slo-rules.yml` by `slo_rules.py`. The expressions are the same; the advice in each
alert names kubectl rather than the Mac. In the console, *Monitoring* → *Metrics explorer* queries
them with PromQL, for example `switchyard:availability_budget_left:30d`.

Alerts go to the managed Alertmanager, which sends them nowhere until it has a receiver. To give it
one, put an Alertmanager configuration in a Secret named `alertmanager` in the `gmp-public` namespace,
under the key `alertmanager.yaml` ([Google's guide](https://cloud.google.com/stackdriver/docs/managed-prometheus/rules-managed)).
For a day's measurement, none is set.

### Tearing it down

```bash
deploy/gke/deploy.sh down
```

It asks first, deletes the `switchyard` namespace (so Postgres's disk is deleted by the cluster's own
storage driver), then shows Terraform's plan to destroy everything else and asks again. Afterwards it
lists any persistent disk left behind. What goes: the cluster, the image repository and its images,
the bucket and its logs, the BigQuery datasets and their tables, and the service accounts. What
stays: the project, the APIs it enabled, and the reports in `docs/results/phase-6`. Check the
project's billing page a day later to see that nothing is still charging; deleting the project
removes anything missed.

Terraform's state is kept in `deploy/gke/terraform` (ignored by git), not in a bucket: one person
creates this and destroys it the same day, so there is nobody to share it with or lock against.
Keep the folder until `down` has finished.

## What is not production-grade, on purpose

- **Postgres in a StatefulSet**, one pod on one zonal disk. Production would use Cloud SQL: automated
  backups and point-in-time recovery, a standby in another zone, upgrades done for you, and private
  IP with IAM sign-in instead of a password in a Secret. For a database that lives a day and holds a
  drill's ledger, none of that is needed.
- **Secrets in Kubernetes Secrets**, made by the deploy script. Production would keep them in Secret
  Manager and mount them with its CSI driver, with rotation and an audit trail.
- **Terraform state on a laptop**, as above. Production would keep it in a versioned bucket.
- **Images built on a laptop.** Production would build them in CI, sign them and admit only signed
  images (Binary Authorization).
- **A public control-plane endpoint.** Every request to it still needs your Google credentials. Set
  `control_plane_cidrs` (for example `["203.0.113.7/32"]` in `terraform.tfvars`) to admit only your
  address; production would use a private cluster.
- **No way in from outside, and no TLS.** Production would put an Ingress or the Gateway API in front,
  with a managed certificate and Cloud Armor.
- **No alert receiver,** as above, and no tracing: the OpenTelemetry Collector and Jaeger of the local
  stack are not deployed. Cloud Trace would take the gateway's spans.
- **One fake of each, one region.** The fakes are single processes by design (the drill checks their
  counts), and their capacity bounds what the drill can measure.

## What has been checked

Without a Google Cloud project, and in CI on every push:

- `terraform fmt -check`, and `terraform validate` against the Google provider 8.12.
- The three kustomize folders, rendered and validated with kubeconform against Kubernetes 1.34's
  schemas, and the PodMonitoring and Rules against Google's own CRD schemas.
- `slo-rules.yaml` is what `slo_rules.py` writes, and promtool runs the local rule tests
  (`deploy/local/slo-rules.test.yml`) against the groups it holds: they fire exactly as the local
  ones do.
- `deploy.sh` with shellcheck.

By hand, on a Mac with Docker:

- The gateway, the fakes and Postgres run with read-only root filesystems as the users the manifests
  give them.
- The changed drill, against two gateway replicas behind one DNS name: all checks passed through the
  name at 100 requests/s, and spread over the replicas in turn at 100 and 400 requests/s. Against
  one gateway, as CI runs it, the error and hang drills passed as before.
- The warehouse Job's commands, read-only, on DuckDB: it loaded both replicas' request logs, built and
  tested the models, and `reconcile` agreed with the ledger on 16,160 requests.
- `deploy.sh`'s rendering, with made-up Terraform outputs, validated as above; its arguments, under
  macOS's bash 3.2.

On GKE, in the run of December 21, 2026:

- Autopilot ran the pods, at one, two and four gateway replicas.
- The Cloud Storage FUSE mount worked for both sides: every replica wrote its request logs there, and
  the warehouse Job read them.
- Workload Identity reached the bucket and BigQuery, without a key file.
- Managed Prometheus accepted the rules, once `up` had learned to wait for its operator on a new
  cluster. What the rules computed there was not saved.
- The liveness probe was wrong: it restarted a gateway that was only busy. The fix, and the numbers
  themselves, are in [phase-6-results.md](phase-6-results.md).
