# Switchyard on GKE Autopilot, for a day (docs/gke.md, ADR 0013).
#
# State is kept in this folder (terraform.tfstate, ignored by git), not in a remote backend:
# one person creates this, measures with it and destroys it, so there is no one to share state
# with or to lock against. deploy/gke/deploy.sh runs Terraform from its official image.

terraform {
  required_version = ">= 1.9"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 8.12"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region

  # Every resource made here carries these, so the bill can be read by them.
  default_labels = {
    app     = "switchyard"
    purpose = "phase-6-measurement"
  }
}
