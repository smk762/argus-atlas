output "topic" {
  description = "Publish a fake budget message here to test the switch."
  value       = google_pubsub_topic.budget.name
}

output "function" {
  value = google_cloudfunctions2_function.kill.name
}
