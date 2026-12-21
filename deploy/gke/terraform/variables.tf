variable "project_id" {
  description = "The Google Cloud project to create everything in. It must exist and have billing on."
  type        = string
}

variable "region" {
  description = "Where the cluster, the image repository and the request-log bucket live."
  type        = string
  default     = "us-central1"
}

variable "name" {
  description = "The name of the cluster and the prefix of everything else made here."
  type        = string
  default     = "switchyard"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{2,18}$", var.name))
    error_message = "Use 3 to 19 lowercase letters, digits and hyphens, starting with a letter."
  }
}

variable "bigquery_location" {
  description = "Where the warehouse's datasets live. The loader's default is US."
  type        = string
  default     = "US"
}

variable "bigquery_dataset" {
  description = "The name the warehouse's datasets start with: <name>_raw, _staging and _marts."
  type        = string
  default     = "switchyard"
}

variable "control_plane_cidrs" {
  description = "Addresses allowed to reach the cluster's control plane, such as your own /32. Empty allows any address; every request still needs Google credentials."
  type        = list(string)
  default     = []
}
