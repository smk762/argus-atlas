# Baking on a rented GPU (Google Cloud)

Terraform for running argus-atlas bakes on a spot NVIDIA L4, with an optional budget kill switch for spending a
cloud credit safely. The guide is [docs/cloud-bake.md](../../docs/cloud-bake.md).

| Module | What |
|---|---|
| [`budget-guard/`](budget-guard/) | A budget over your credit window, emails at 25/50/75/90/100%, and a function that unlinks billing from the projects you name once spend reaches `kill_at`. Apply it first. |
| [`bake/`](bake/) | A spot `g2-standard-8` (one L4, 24 GB) running ComfyUI and the atlas image, a persistent data disk, private buckets for weights and work, SSH through IAP only. |

Each module keeps its own local state. `*.tfvars` and state are git-ignored: they name your account.
