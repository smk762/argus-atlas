# argus-atlas bakes on a spot L4 (24 GB): ComfyUI + the atlas image on one VM, results synced to a bucket.
# Guide: docs/cloud-bake.md. Apply ../budget-guard first if you are spending a trial credit.
#
# - ComfyUI listens on the VM only (the VPC lets nothing in except IAP SSH), so no GPU is exposed.
# - A persistent data disk holds ComfyUI, its venv, the weights, DEMs and baked chunks; it survives
#   preemption, stop/start and even replacing the VM.
# - Weights come from a private bucket you fill once; they are never baked into an image.
# - Jobs, DEMs and recipes are pushed to the data bucket every 10 min, so a preemption loses at most the chunk in flight
#   (a re-run of a bake script skips chunks that already have tiles).
# - Start/stop with `make up` / `make down`; the VM also stops itself after var.max_run_hours.

terraform {
  required_version = ">= 1.6"
  required_providers {
    google = { source = "hashicorp/google", version = ">= 6.0, < 8.0" }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
  zone    = local.zone
}

locals {
  # Buckets stay put when the VM moves region (a bucket can't change location without being recreated).
  bucket_location = coalesce(var.bucket_location, var.region)
  # Follow var.region unless an explicit zone is set.
  zone = coalesce(var.zone, "${var.region}-a")
}

resource "google_project_service" "apis" {
  for_each           = toset(concat(["compute.googleapis.com", "storage.googleapis.com", "iap.googleapis.com", "oslogin.googleapis.com", "iam.googleapis.com"], var.publish_r2 == null ? [] : ["secretmanager.googleapis.com"]))
  service            = each.value
  disable_on_destroy = false
}

# --- storage -----------------------------------------------------------------------------------------------

resource "google_storage_bucket" "models" {
  name                        = "${var.project_id}-atlas-models"
  location                    = local.bucket_location
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = var.force_destroy_buckets
  depends_on                  = [google_project_service.apis]
}

# atlas/{jobs,dem,recipes}/: everything a bake reads or writes, mirrored from the VM's data disk
resource "google_storage_bucket" "data" {
  name                        = "${var.project_id}-atlas-data"
  location                    = local.bucket_location
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = var.force_destroy_buckets
  depends_on                  = [google_project_service.apis]
}

resource "google_service_account" "bake" {
  account_id   = "atlas-bake"
  display_name = "argus-atlas bake VM"
  depends_on   = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "models_read" {
  bucket = google_storage_bucket.models.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.bake.email}"
}

resource "google_storage_bucket_iam_member" "data_rw" {
  bucket = google_storage_bucket.data.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.bake.email}"
}

# `gcloud storage rsync` also needs storage.buckets.get, which the object roles leave out.
resource "google_storage_bucket_iam_member" "bucket_get" {
  for_each = toset([google_storage_bucket.models.name, google_storage_bucket.data.name])
  bucket   = each.value
  role     = "roles/storage.legacyBucketReader"
  member   = "serviceAccount:${google_service_account.bake.email}"
}

# Publishing to R2 (optional): the VM may read the one secret holding the Cloudflare token.
resource "google_secret_manager_secret_iam_member" "r2_token" {
  count     = var.publish_r2 == null ? 0 : 1
  secret_id = var.publish_r2.token_secret
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.bake.email}"
}

resource "google_project_iam_member" "logs" {
  for_each = toset(["roles/logging.logWriter", "roles/monitoring.metricWriter"])
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.bake.email}"
}

# --- network: egress to the internet, ingress only from IAP --------------------------------------------------

resource "google_compute_network" "atlas" {
  name                    = "atlas"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.apis]
}

resource "google_compute_subnetwork" "atlas" {
  name          = "atlas"
  network       = google_compute_network.atlas.id
  region        = var.region
  ip_cidr_range = "10.20.0.0/24"
}

resource "google_compute_firewall" "iap_ssh" {
  name          = "atlas-iap-ssh"
  network       = google_compute_network.atlas.id
  source_ranges = ["35.235.240.0/20"] # Google's IAP TCP-forwarding range
  target_tags   = ["atlas-bake"]
  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}

# --- the VM ------------------------------------------------------------------------------------------------

resource "google_compute_disk" "data" {
  name = "atlas-data"
  type = "pd-balanced"
  size = var.data_disk_gb
  zone = local.zone
}

resource "google_compute_instance" "bake" {
  name                      = "atlas-bake"
  machine_type              = var.machine_type # g2-* comes with its L4 attached; no guest_accelerator block
  zone                      = local.zone
  tags                      = ["atlas-bake"]
  allow_stopping_for_update = true

  boot_disk {
    initialize_params {
      image = var.boot_image
      size  = 100
      type  = "pd-balanced"
    }
  }

  attached_disk {
    source      = google_compute_disk.data.id
    device_name = "data" # appears as /dev/disk/by-id/google-data
  }

  network_interface {
    subnetwork = google_compute_subnetwork.atlas.id
    access_config {} # ephemeral public IP, egress only (pip, GitHub, GHCR, Copernicus, Overpass)
  }

  scheduling {
    provisioning_model          = var.spot ? "SPOT" : "STANDARD"
    preemptible                 = var.spot
    automatic_restart           = false
    on_host_maintenance         = "TERMINATE"
    instance_termination_action = "STOP" # keep the disks on preemption
    max_run_duration {
      seconds = var.max_run_hours * 3600
    }
  }

  service_account {
    email  = google_service_account.bake.email
    scopes = ["cloud-platform"]
  }

  metadata = {
    enable-oslogin = "TRUE"
    # Spot preemption allows ~30 s; a normal stop allows more. Whatever misses this goes up on the next boot's timer.
    shutdown-script = "timeout 25 sudo -u atlas /usr/local/bin/atlas-push || true"
    startup-script = templatefile("${path.module}/startup.sh.tftpl", {
      models_bucket = google_storage_bucket.models.name
      data_bucket   = google_storage_bucket.data.name
      comfyui_ref   = var.comfyui_ref
      atlas_image   = var.atlas_image
      atlas_build   = var.atlas_build_ref
      torch_index   = var.torch_index
      compat_links  = var.compat_links
      publish_r2    = var.publish_r2
      push_exclude  = var.push_exclude
    })
  }

  # A new image in the family must not recreate the VM; `terraform apply -replace=google_compute_instance.bake` picks it up.
  lifecycle {
    ignore_changes = [boot_disk[0].initialize_params[0].image]
    precondition {
      condition     = startswith(local.zone, "${var.region}-")
      error_message = "zone (${local.zone}) must be in region ${var.region}."
    }
  }

  depends_on = [
    google_storage_bucket_iam_member.models_read,
    google_storage_bucket_iam_member.data_rw,
    google_storage_bucket_iam_member.bucket_get,
    google_secret_manager_secret_iam_member.r2_token,
  ]
}
