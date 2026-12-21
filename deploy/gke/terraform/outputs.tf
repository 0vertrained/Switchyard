output "project_id" {
  description = "The project everything here is in."
  value       = var.project_id
}

output "cluster" {
  description = "The Autopilot cluster's name."
  value       = google_container_cluster.this.name
}

output "registry" {
  description = "Where the images are pushed."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
}

output "request_log_bucket" {
  description = "The bucket the gateway writes request logs to and the warehouse loader reads."
  value       = google_storage_bucket.request_logs.name
}

output "gateway_service_account" {
  description = "The Google service account the gateway's Kubernetes service account acts as."
  value       = google_service_account.gateway.email
}

output "warehouse_service_account" {
  description = "The Google service account the warehouse loader's Kubernetes service account acts as."
  value       = google_service_account.warehouse.email
}

output "bigquery_datasets" {
  description = "The warehouse's datasets."
  value       = [for d in google_bigquery_dataset.warehouse : d.dataset_id]
}

# What deploy.sh reads, one KEY=value a line, so that the names live here and only here.
output "deploy_env" {
  description = "Settings for deploy/gke/deploy.sh."
  value = join("\n", [
    "PROJECT=${var.project_id}",
    "REGION=${var.region}",
    "CLUSTER=${google_container_cluster.this.name}",
    "REGISTRY=${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}",
    "BUCKET=${google_storage_bucket.request_logs.name}",
    "GATEWAY_GSA=${google_service_account.gateway.email}",
    "WAREHOUSE_GSA=${google_service_account.warehouse.email}",
    "BQ_LOCATION=${var.bigquery_location}",
    "BQ_DATASET=${var.bigquery_dataset}",
  ])
}
