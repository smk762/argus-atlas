# Baking on a rented GPU

No GPU of your own, or a block too big to tie yours up for? [`deploy/gcp`](https://github.com/smk762/argus-atlas/tree/main/deploy/gcp) is Terraform for running bakes on a spot NVIDIA L4 (24 GB) on Google Cloud. One VM runs ComfyUI and the atlas image side by side, the same arrangement as a local GPU host. New Google Cloud accounts come with a welcome credit, and a spot L4 is cheap enough that the credit covers a lot of chunks. The `budget-guard` module makes sure you stop at the credit instead of running on into your card.

## What you get

- **Nothing exposed.** ComfyUI listens on the VM only. The firewall admits SSH through Google's IAP and nothing else, so no GPU port is ever open to the internet.
- **Weights are mounted, never bundled.** You upload your checkpoint, ControlNet and LoRAs to a private bucket once. Each boot syncs them to the data disk, and atlas hashes them into every job, as on any host.
- **Preemption costs at most one chunk.** A spot VM can be reclaimed at any time. This one *stops* instead of being deleted, and its disks stay, so every finished chunk is still there on the next boot. Work is also pushed to a bucket every 10 minutes and once more at shutdown, for when the disk itself goes (a zone move, a tear-down). Re-running a bake script skips chunks that already have tiles.
- **Seams survive moves.** Each boot pulls earlier jobs back down, so a new chunk seams against neighbours that were baked before.
- **It stops itself.** The VM stops after `max_run_hours` (8 by default), in case you forget.

## Cost

You pay for the VM while it runs, the disks (about 250 GB of `pd-balanced`) while they exist, the buckets, and the download when you pull jobs home. A 1024 px chunk is around 21 MB. Prices change, so check [GPU pricing](https://cloud.google.com/compute/gpus-pricing) for spot `g2-standard-8` in your region. Then multiply by your own seconds per chunk, which `chunk` prints as stage timings.

For scale, one measured run of 60 chunks (1024 px, margin 128, two styles, with SDXL and ControlNet union) on an on-demand L4 took a median of 59 s per chunk from start to tiles. The diffusion step was 47 s of that. The whole run took 67 minutes, or 86 minutes of VM time including boot, labels and publishing. An RTX 3090 baking the same chunks took a median of 36 s, so expect an L4 to take roughly 1.6 times as long.

## Before you start

1. **A billing account and two projects.** Use one project for the budget guard and one for the bake box. Project IDs show up in bucket names, so keep them neutral.
2. **GPU quota.** New projects get no GPU quota, and a free-trial account can't have any. Upgrading to a paid account keeps the remaining credit and lets you ask for quota. In the bake project, go to *IAM & Admin → Quotas* and request **Preemptible NVIDIA L4 GPUs = 1** in your region, plus **GPUs (all regions) = 1**. Approval takes from minutes to a few days.
3. **Tools.** You need `gcloud` and `terraform` (or `tofu`), and you must be signed in to both:

   ```bash
   gcloud auth login && gcloud auth application-default login
   gcloud auth application-default set-quota-project <ops-project-id>
   for p in <ops-project-id> <bake-project-id>; do   # Terraform needs these two before it can enable the rest
     gcloud services enable cloudresourcemanager.googleapis.com serviceusage.googleapis.com --project $p
   done
   ```

## 1. Budget guard (first)

The budget counts **gross** spend, with credits excluded, over the credit window. "75%" therefore means 75% of the credit is gone. Every budget update goes to a Pub/Sub topic. Once spend reaches `kill_at`, a small function unlinks billing from the projects you list. Unlinking is the only hard cap Google Cloud has: VMs stop, and after a grace period the contents of those projects can be deleted. Pull your work home well before then.

```bash
cd deploy/gcp/budget-guard
cp terraform.tfvars.example terraform.tfvars   # currency and amount as Billing > Credits shows them
terraform init && terraform apply
```

It starts in dry-run mode. Send it a fake alert and read the log:

```bash
gcloud pubsub topics publish budget-alerts --project <ops-project-id> \
  --attribute "$(terraform output -raw alert_attributes)" \
  --message '{"costAmount": 999, "budgetAmount": 300, "currencyCode": "USD"}'
gcloud functions logs read budget-kill-switch --region us-central1 --project <ops-project-id> --gen2 --limit 10
```

The attributes say which budget sent the alert; the function ignores a message from any other. You should see `DRY RUN: would unlink billing from <bake-project-id>`. Then set `dry_run = false` and apply again. Budget data lags actual spend by a few hours, so keep `kill_at` around 90% of the credit.

## 2. The bake box

```bash
cd deploy/gcp/bake
cp terraform.tfvars.example terraform.tfvars   # project_id; pin comfyui_ref
terraform init && terraform apply
```

Apply starts the VM. The first boot takes about 15 minutes: it checks the driver, installs ComfyUI and PyTorch, and pulls the atlas image. Follow it with `make log`.

Upload what [Your first bake](https://github.com/smk762/argus-atlas/blob/main/docs/your-first-bake.md) asks for. Weights go in ComfyUI's layout. Recipes and their patched templates go to the data bucket:

```bash
gcloud storage rsync -r <your model tree> gs://$(terraform output -raw models_bucket)   # checkpoints/, controlnet/, loras/
gcloud storage rsync -r <your recipes dir> gs://$(terraform output -raw data_bucket)/atlas/recipes
make down && make up      # the boot sync picks them up
```

Upload only the files your recipes use, because every boot syncs the whole models bucket. If you upload no recipes, the first boot copies the packaged examples. They still need the ControlNet edit from *Your first bake*.

## 3. Bake

On the VM, `atlas <command>` is `argus-atlas` in the image, with the usual container paths: `/data/dem`, `/data/recipes`, `/data/models` and `/data/out/atlas`. It points at the VM's own ComfyUI and has baking and OSM fetches enabled.

```bash
make atlas ARGS="doctor"
make atlas ARGS="dem --bbox 10.55,45.40,10.95,45.90 --out /data/dem/garda.tif"
```

For a block, write the commands into a script, one `atlas chunk …` per line in raster order, as in [Chunks and mosaic](https://github.com/smk762/argus-atlas/blob/main/docs/chunks-and-mosaic.md). Then run it in tmux on the VM, where it survives your SSH session closing:

```bash
make bake SCRIPT=garda-block.sh && make tail
```

If the VM is preempted, run `make up`, then the same `make bake` again. A script that already has paths for another machine can run unchanged if you map them with `compat_links`.

## 4. Home and tear-down

```bash
make pull DEST=./jobs     # gs://<data bucket>/atlas/jobs → here
make down                 # stopped: you pay only for disks and buckets
```

### Optional: publish to Cloudflare R2

If the maps should live somewhere with free egress once the credit is gone, keep the master copy in an R2 bucket and treat the GCS data bucket as scratch:

1. Create the bucket, then an R2 API token (**R2 → Manage API tokens**, *Object Read & Write*, restricted to that bucket).
2. Store the token *value* in Secret Manager in the bake project (`gcloud secrets create <name> --data-file=-`).
3. Set `publish_r2 = { account_id = "…", bucket = "…", token_secret = "<name>" }` and apply. The VM reads the token on each run and derives the S3 key pair from it (key ID = the token's ID, secret = its SHA-256), so no key is stored on the disk.

```bash
make publish                                    # every job → r2://<bucket>/
make publish SRC=antique                        # one style
make publish SRC=antique PREFIX=trial/antique   # elsewhere in the bucket, e.g. to compare before replacing
```

`publish` copies and never deletes, so a VM can't prune the master. To pull to a machine at home, use the same key pair in an `rclone` remote (`provider = Cloudflare`). With rclone older than about 1.64, also set `no_head = true`: R2 rejects the versioned `HEAD` those versions send after each upload.

When you're finished, or a week before the credit runs out, copy the jobs off the data bucket first. `force_destroy_buckets=true` deletes every object in that bucket, including `atlas/jobs`.

```bash
make pull DEST=./jobs             # required: the data bucket is about to be emptied
# or, if R2 is the master copy:
# make publish                    # every job; omit SRC
ls ./jobs                         # confirm the jobs are here before anything is destroyed
```

Only after that copy is checked:

```bash
terraform apply -var force_destroy_buckets=true   # deploy/gcp/bake: allow the buckets to be emptied
terraform destroy
cd ../budget-guard && terraform destroy
```

## When it goes wrong

| Symptom | Cause | Fix |
|---|---|---|
| `apply` fails: `… API has not been used in project …` | An API was enabled a moment ago, or one of the two bootstrap APIs is missing | Wait a minute and apply again; run the bootstrap loop above |
| `apply` or `make up` fails: `ZONE_RESOURCE_POOL_EXHAUSTED` / `STOCKOUT` | Google has no free L4 in that zone; spot runs out first, and at busy times on-demand does too, across regions | Retry later; `spot = false` for on-demand; another zone or region (new projects get one L4 of quota in most regions). Set `bucket_location` to the old region first, so moving the VM doesn't recreate the buckets. A zone move recreates the data disk, and only what was pushed to the bucket comes back. The push at shutdown is cut off after 25 s, so up to 10 minutes of work can be missing: if the VM still starts, run `make ssh`, then `sudo -u atlas /usr/local/bin/atlas-push`, before you move it |
| `apply` fails: `Quota '…NVIDIA_L4_GPUS' exceeded` | No L4 quota in that region | Request it (see *Before you start*) |
| `make log` shows `no NVIDIA driver` | The boot image family changed | `gcloud compute images list --project ubuntu-os-accelerator-images`, then set `boot_image` |
| The guard log shows `HttpError 403 … billingInfo` | The function can't read billing on a project | Every guarded project must be in `guarded_project_ids` (the module grants Browser plus Project Billing Manager there) |
| `doctor`: ComfyUI unreachable | ComfyUI still installing, or crashed | `make ssh`, then `systemctl status comfyui` and `journalctl -u comfyui` |
