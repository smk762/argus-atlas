output "topic" {
  description = "Publish a fake budget message here to test the switch."
  value       = google_pubsub_topic.budget.name
}

output "alert_attributes" {
  description = "Attributes a fake budget message needs: the switch ignores messages from any other budget."
  value       = "budgetId=${basename(google_billing_budget.credit.name)},billingAccountId=${basename(var.billing_account_id)}"
}

output "function" {
  value = google_cloudfunctions2_function.kill.name
}
