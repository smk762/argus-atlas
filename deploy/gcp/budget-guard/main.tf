# Budget alerts plus a kill switch for a GCP credit (the welcome credit, say). Guide: docs/cloud-bake.md.
#
# The budget tracks GROSS spend (credits excluded) across the whole billing account over the credit window,
# so "75%" means 75% of the credit is gone, not 75% of a bill. Every budget update goes to Pub/Sub; the
# function unlinks billing from the guarded projects once gross spend reaches var.kill_at.
#
# Unlinking billing is the only hard cap GCP has. It stops VMs and can eventually delete resources in those
# projects, which is the point: nothing keeps running into real money after the credit is spent.

terraform {
  required_version = ">= 1.6"
  required_providers {
    google  = { source = "hashicorp/google", version = ">= 6.0, < 8.0" }
    archive = { source = "hashicorp/archive", version = "~> 2.4" }
  }
}

provider "google" {
  project = var.ops_project_id
  region  = var.region
  # The Budgets API bills the request to a quota project; without these it fails with a 403.
  billing_project       = var.ops_project_id
  user_project_override = true
}


locals {
  apis = [
    "billingbudgets.googleapis.com",
    "cloudbilling.googleapis.com",
    "cloudfunctions.googleapis.com",
    "run.googleapis.com",
    "cloudbuild.googleapis.com",
    "artifactregistry.googleapis.com",
    "eventarc.googleapis.com",
    "pubsub.googleapis.com",
    "logging.googleapis.com",
    "iam.googleapis.com",
  ]
}

resource "google_project_service" "apis" {
  for_each           = toset(local.apis)
  service            = each.value
  disable_on_destroy = false
}

resource "google_pubsub_topic" "budget" {
  name       = "budget-alerts"
  depends_on = [google_project_service.apis]
}

# Cloud Billing publishes budget updates only when it can publish to the topic.
# Google documents the publisher as billing-budget-alert@system.gserviceaccount.com
# (organization policy: restricting domain sharing). Without this grant, threshold
# messages are dropped and the kill switch never runs.
resource "google_pubsub_topic_iam_member" "budget_publisher" {
  topic  = google_pubsub_topic.budget.name
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:billing-budget-alert@system.gserviceaccount.com"
}

resource "google_billing_budget" "credit" {
  billing_account = var.billing_account_id
  display_name    = "welcome-credit-guard"

  budget_filter {
    # No project filter: the whole billing account counts against the credit.
    credit_types_treatment = "EXCLUDE_ALL_CREDITS"
    custom_period {
      start_date {
        year  = var.credit_start.year
        month = var.credit_start.month
        day   = var.credit_start.day
      }
      end_date {
        year  = var.credit_end.year
        month = var.credit_end.month
        day   = var.credit_end.day
      }
    }
  }

  amount {
    specified_amount {
      currency_code = var.currency
      # Whole units and the fraction in nanos: the API refuses a decimal in units.
      units = tostring(floor(var.credit_amount))
      nanos = floor((var.credit_amount - floor(var.credit_amount)) * 1000000000 + 0.5)
    }
  }

  dynamic "threshold_rules" {
    for_each = [0.25, 0.5, 0.75, 0.9, 1.0]
    content {
      threshold_percent = threshold_rules.value
    }
  }

  all_updates_rule {
    pubsub_topic   = google_pubsub_topic.budget.id
    schema_version = "1.0"
    # Billing admins (you) keep getting the threshold emails.
    disable_default_iam_recipients = false
  }

  depends_on = [google_project_service.apis, google_pubsub_topic_iam_member.budget_publisher]
}

# --- kill switch -------------------------------------------------------------------------------------------

resource "google_service_account" "kill" {
  depends_on   = [google_project_service.apis]
  account_id   = "budget-kill-switch"
  display_name = "Unlinks billing when the welcome credit is spent"
}

# Project Billing Manager can link/unlink a project's billing and nothing else; Browser adds the
# resourcemanager.projects.get that reading billingInfo needs.
resource "google_project_iam_member" "kill_billing" {
  for_each = { for pr in setproduct(var.guarded_project_ids, ["roles/billing.projectManager", "roles/browser"]) : "${pr[0]}/${pr[1]}" => pr }
  project  = each.value[0]
  role     = each.value[1]
  member   = "serviceAccount:${google_service_account.kill.email}"
}

# Eventarc invokes the function as this SA.
resource "google_project_iam_member" "kill_invoker" {
  project = var.ops_project_id
  role    = "roles/run.invoker"
  member  = "serviceAccount:${google_service_account.kill.email}"
}

# The function's build runs as its own SA (the default would be the compute SA, which this project has no
# Compute API for).
resource "google_service_account" "build" {
  account_id   = "kill-switch-build"
  display_name = "Builds the budget kill-switch function"
  depends_on   = [google_project_service.apis]
}

resource "google_project_iam_member" "build" {
  for_each = toset(["roles/cloudbuild.builds.builder", "roles/logging.logWriter"])
  project  = var.ops_project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.build.email}"
}

resource "google_storage_bucket" "src" {
  name                        = "${var.ops_project_id}-kill-switch-src"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = true
  depends_on                  = [google_project_service.apis]
}

data "archive_file" "fn" {
  type        = "zip"
  source_dir  = "${path.module}/function"
  output_path = "${path.module}/.build/kill-switch.zip"
}

resource "google_storage_bucket_object" "fn" {
  # Content-addressed, so an edit to main.py redeploys the function.
  name   = "kill-switch-${data.archive_file.fn.output_md5}.zip"
  bucket = google_storage_bucket.src.name
  source = data.archive_file.fn.output_path
}

resource "google_cloudfunctions2_function" "kill" {
  name     = "budget-kill-switch"
  location = var.region

  build_config {
    runtime         = "python312"
    entry_point     = "stop_billing"
    service_account = google_service_account.build.id
    source {
      storage_source {
        bucket = google_storage_bucket.src.name
        object = google_storage_bucket_object.fn.name
      }
    }
  }

  service_config {
    max_instance_count    = 1
    available_memory      = "256M"
    timeout_seconds       = 60
    service_account_email = google_service_account.kill.email
    environment_variables = {
      GUARDED_PROJECTS = join(",", var.guarded_project_ids)
      OPS_PROJECT      = var.ops_project_id
      KILL_AT          = tostring(var.kill_at)
      DRY_RUN          = tostring(var.dry_run)
      # Only this budget's messages count: the topic may carry another budget's.
      BUDGET_ID          = basename(google_billing_budget.credit.name)
      BILLING_ACCOUNT_ID = basename(var.billing_account_id)
    }
  }

  event_trigger {
    trigger_region        = var.region
    event_type            = "google.cloud.pubsub.topic.v1.messagePublished"
    pubsub_topic          = google_pubsub_topic.budget.id
    retry_policy          = "RETRY_POLICY_RETRY"
    service_account_email = google_service_account.kill.email
  }

  depends_on = [google_project_iam_member.build, google_project_iam_member.kill_invoker]
}
