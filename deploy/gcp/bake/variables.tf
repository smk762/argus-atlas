variable "project_id" {
  type = string
}

variable "region" {
  description = "Pick one with spot L4 capacity; latency doesn't matter for batch bakes."
  type        = string
  default     = "us-central1"
}

variable "bucket_location" {
  description = "Bucket location; defaults to region. Set it when moving the VM to another region so the buckets (and your weights) stay."
  type        = string
  default     = null
}

variable "zone" {
  description = "Zone inside var.region; defaults to ${var.region}-a."
  type        = string
  default     = null
}

variable "machine_type" {
  description = "g2-standard-8 = 1x L4 24 GB, 8 vCPU, 32 GB RAM. g2-standard-4 (16 GB RAM) is tight for SDXL plus GDAL."
  type        = string
  default     = "g2-standard-8"
}

variable "spot" {
  description = "Spot VMs cost a fraction of on-demand but can be preempted, and a region can run out of them; false = on-demand, still stopped by max_run_hours."
  type        = bool
  default     = true
}

variable "boot_image" {
  description = "Ubuntu with the NVIDIA driver preinstalled. Check the family still exists: gcloud compute images list --project ubuntu-os-accelerator-images"
  type        = string
  default     = "projects/ubuntu-os-accelerator-images/global/images/family/ubuntu-accelerator-2404-amd64-with-nvidia-580"
}

variable "torch_index" {
  description = "PyTorch wheel index matching the driver's CUDA."
  type        = string
  default     = "https://download.pytorch.org/whl/cu128"
}

variable "data_disk_gb" {
  type    = number
  default = 150
}

variable "max_run_hours" {
  description = "The VM stops itself after this long, in case you forget `make down`."
  type        = number
  default     = 8
}

variable "comfyui_ref" {
  description = "ComfyUI tag or commit. Match the GPU host's so bakes are comparable."
  type        = string
  default     = "master"
}

variable "atlas_image" {
  description = "The argus-atlas image to pull (releases publish ghcr.io/smk762/argus-atlas:<version>)."
  type        = string
  default     = "ghcr.io/smk762/argus-atlas:0.5.0"
}

variable "atlas_build_ref" {
  description = "Build the image from this argus-atlas commit or tag instead of pulling atlas_image; tagged argus-atlas:<ref>."
  type        = string
  default     = ""
}

variable "compat_links" {
  description = "Optional symlinks (path => target under /mnt/data) so bake scripts written for another host run unchanged."
  type        = map(string)
  default     = {}
}

variable "publish_r2" {
  description = <<-EOT
    Optional: publish finished jobs to a Cloudflare R2 bucket with `make publish` (copy only, never deletes).
    token_secret is a Secret Manager secret in this project holding a Cloudflare API token value scoped to
    that bucket (R2 > Manage API tokens, Object Read & Write). The VM derives the S3 key pair from it per run.
  EOT
  type = object({
    account_id   = string
    bucket       = string
    token_secret = string
  })
  default = null
}

variable "push_exclude" {
  description = "Regex of paths under /mnt/data/atlas to leave out of the GCS sync (both ways), e.g. \"^jobs/big-run/\" for work published elsewhere."
  type        = string
  default     = ""
}

variable "force_destroy_buckets" {
  description = "Let `terraform destroy` delete non-empty buckets. Set true only after pulling the maps home."
  type        = bool
  default     = false
}
