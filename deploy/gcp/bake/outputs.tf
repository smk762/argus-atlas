output "zone" {
  value = local.zone
}

output "models_bucket" {
  value = google_storage_bucket.models.name
}

output "data_bucket" {
  value = google_storage_bucket.data.name
}
