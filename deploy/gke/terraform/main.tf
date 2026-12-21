locals {
  # The Workload Identity pool every GKE cluster in the project shares. It exists once the first
  # cluster with Workload Identity does, so the bindings below wait for the cluster.
  workload_pool = "${var.project_id}.svc.id.goog"
  namespace     = "switchyard"
}

# ---- APIs ------------------------------------------------------------------------------------

resource "google_project_service" "apis" {
  for_each = toset([
    "cloudresourcemanager.googleapis.com", # the project IAM bindings below
    "compute.googleapis.com",
    "container.googleapis.com",
    "artifactregistry.googleapis.com",
    "bigquery.googleapis.com",
    "storage.googleapis.com",
    "monitoring.googleapis.com",
    "logging.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com", # Workload Identity's tokens for the Google service accounts
  ])

  service = each.value
  # Left on at teardown: turning an API off can break other things in the project, and an
  # enabled API with nothing using it costs nothing.
  disable_on_destroy = false
}

# ---- The cluster -----------------------------------------------------------------------------

# Nodes run as an account of their own with only what nodes need, rather than as the Compute
# Engine default account. In projects made since 2024 that default account may have no roles at
# all, and nodes using it can neither write logs and metrics nor pull images.
resource "google_service_account" "nodes" {
  account_id   = "${var.name}-nodes"
  display_name = "Switchyard GKE nodes"
  depends_on   = [google_project_service.apis]
}

# Logs, metrics (Managed Prometheus's samples and the rule evaluator's reads among them) and
# autoscaling metrics. Image pulls are granted on the repository, below.
resource "google_project_iam_member" "nodes" {
  project = var.project_id
  role    = "roles/container.defaultNodeServiceAccount"
  member  = google_service_account.nodes.member
}

resource "google_container_cluster" "this" {
  name     = var.name
  location = var.region

  # Autopilot: Google runs the nodes and bills the pods by what they request. Workload Identity,
  # Managed Service for Prometheus and the Cloud Storage FUSE driver are on by default.
  enable_autopilot = true

  release_channel {
    channel = "REGULAR"
  }

  cluster_autoscaling {
    auto_provisioning_defaults {
      service_account = google_service_account.nodes.email
      oauth_scopes    = ["https://www.googleapis.com/auth/cloud-platform"]
    }
  }

  dynamic "master_authorized_networks_config" {
    for_each = length(var.control_plane_cidrs) > 0 ? [1] : []
    content {
      dynamic "cidr_blocks" {
        for_each = var.control_plane_cidrs
        content {
          cidr_block   = cidr_blocks.value
          display_name = "allowed"
        }
      }
    }
  }

  # This cluster lives for a day; `terraform destroy` must be able to remove it.
  deletion_protection = false

  depends_on = [google_project_service.apis, google_project_iam_member.nodes]
}

# ---- Images ----------------------------------------------------------------------------------

resource "google_artifact_registry_repository" "images" {
  repository_id = var.name
  location      = var.region
  format        = "DOCKER"
  description   = "Switchyard's gateway, fake provider and warehouse images"
  depends_on    = [google_project_service.apis]
}

resource "google_artifact_registry_repository_iam_member" "nodes_pull" {
  location   = google_artifact_registry_repository.images.location
  repository = google_artifact_registry_repository.images.name
  role       = "roles/artifactregistry.reader"
  member     = google_service_account.nodes.member
}

# ---- Request logs ----------------------------------------------------------------------------

# Every gateway replica writes its Parquet request logs here, through the Cloud Storage FUSE
# driver, and the warehouse loader reads them from here. A bucket is what several pods on
# different nodes can share without a file server.
resource "google_storage_bucket" "request_logs" {
  name                        = "${var.project_id}-${var.name}-request-logs"
  location                    = var.region
  uniform_bucket_level_access = true # FUSE writes under Workload Identity need it
  public_access_prevention    = "enforced"
  force_destroy               = true # teardown deletes the logs with the bucket

  # The gateway renames each file once written, which on a bucket is a copy and a delete. Soft
  # delete would keep, and bill, every deleted copy for a week.
  soft_delete_policy {
    retention_duration_seconds = 0
  }

  depends_on = [google_project_service.apis]
}

# ---- The warehouse ---------------------------------------------------------------------------

# The loader creates the raw dataset and dbt the other two if they are missing. Made here, they
# are also deleted at teardown, with their tables.
resource "google_bigquery_dataset" "warehouse" {
  for_each = toset(["raw", "staging", "marts"])

  dataset_id                 = "${var.bigquery_dataset}_${each.value}"
  location                   = var.bigquery_location
  description                = "Switchyard's warehouse, ${each.value} layer (docs/warehouse.md)"
  delete_contents_on_destroy = true
  depends_on                 = [google_project_service.apis]
}

# ---- Workload identities ---------------------------------------------------------------------

# The gateway's pods reach the bucket as this account, through Workload Identity: no key files.
resource "google_service_account" "gateway" {
  account_id   = "${var.name}-gateway"
  display_name = "Switchyard gateway (writes request logs)"
  depends_on   = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "gateway_writes_logs" {
  bucket = google_storage_bucket.request_logs.name
  role   = "roles/storage.objectUser"
  member = google_service_account.gateway.member
}

resource "google_service_account_iam_member" "gateway_workload_identity" {
  service_account_id = google_service_account.gateway.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${local.workload_pool}[${local.namespace}/gateway]"
  depends_on         = [google_container_cluster.this]
}

# The warehouse loader's Job runs as this one: it reads the request logs and loads BigQuery.
# Data Editor is granted on the project because the loader and dbt create their datasets when
# they are missing, which needs the project-level permission even when the datasets exist.
resource "google_service_account" "warehouse" {
  account_id   = "${var.name}-warehouse"
  display_name = "Switchyard warehouse loader (loads BigQuery)"
  depends_on   = [google_project_service.apis]
}

resource "google_project_iam_member" "warehouse" {
  for_each = toset(["roles/bigquery.dataEditor", "roles/bigquery.jobUser"])

  project = var.project_id
  role    = each.value
  member  = google_service_account.warehouse.member
}

resource "google_storage_bucket_iam_member" "warehouse_reads_logs" {
  bucket = google_storage_bucket.request_logs.name
  role   = "roles/storage.objectViewer"
  member = google_service_account.warehouse.member
}

resource "google_service_account_iam_member" "warehouse_workload_identity" {
  service_account_id = google_service_account.warehouse.name
  role               = "roles/iam.workloadIdentityUser"
  member             = "serviceAccount:${local.workload_pool}[${local.namespace}/warehouse]"
  depends_on         = [google_container_cluster.this]
}
