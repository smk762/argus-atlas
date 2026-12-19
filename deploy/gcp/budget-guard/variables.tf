variable "billing_account_id" {
  description = "Billing account ID, XXXXXX-XXXXXX-XXXXXX (gcloud billing accounts list)."
  type        = string
}

variable "ops_project_id" {
  description = "Project that hosts the budget topic and the kill-switch function."
  type        = string
}

variable "guarded_project_ids" {
  description = "Projects whose billing is unlinked at var.kill_at. The kill switch unlinks ops_project_id last, whatever the list order."
  type        = list(string)
}

variable "region" {
  type    = string
  default = "us-central1"
}

variable "currency" {
  description = "Must match the billing account's currency (Billing > Account management), or the budget is rejected."
  type        = string
}

variable "credit_amount" {
  description = "Size of the credit in var.currency, as Billing > Credits shows it (a US$300 trial is converted to local currency); the 100% line of the budget."
  type        = number
}

variable "kill_at" {
  description = "Gross spend (credits excluded) at which billing is unlinked. ~90% of the credit: budget data lags a few hours. Same currency as credit_amount (var.currency), and strictly below it."
  type        = number

  validation {
    condition     = var.kill_at > 0 && var.kill_at < var.credit_amount
    error_message = "kill_at must be greater than 0 and below credit_amount; both are amounts in var.currency."
  }
}

variable "dry_run" {
  description = "Log what would be unlinked instead of doing it. Apply with true, test, then flip to false."
  type        = bool
  default     = true
}

variable "credit_start" {
  description = "First day of the credit window (the day you activated it)."
  type        = object({ year = number, month = number, day = number })
}

variable "credit_end" {
  description = "Last day of the credit window (Billing > Credits shows the exact date)."
  type        = object({ year = number, month = number, day = number })
}
