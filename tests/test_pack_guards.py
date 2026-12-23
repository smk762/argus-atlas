"""Guards for the cloud bake docs, deploy files, serve bind and ignored env files."""

from __future__ import annotations

import subprocess
from pathlib import Path

from typer.main import get_command

from argus_atlas.cli import app

ROOT = Path(__file__).resolve().parents[1]


def test_cloud_bake_teardown_pulls_jobs_before_force_destroy() -> None:
    text = (ROOT / "docs" / "cloud-bake.md").read_text(encoding="utf-8")
    tear = text.split("When you're finished", 1)[1]
    pull_at = tear.find("make pull DEST=./jobs")
    destroy_at = tear.find("terraform apply -var force_destroy_buckets=true")
    assert pull_at != -1 and destroy_at != -1 and pull_at < destroy_at
    assert "terraform apply -var force_destroy_buckets=true && terraform destroy" not in tear


def test_serve_defaults_to_loopback() -> None:
    serve = get_command(app).commands["serve"]
    host = next(param for param in serve.params if param.name == "host")
    assert host.default == "127.0.0.1"
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert '"--host", "0.0.0.0"' in dockerfile
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert '--host, "0.0.0.0"' in compose


def test_env_variants_are_ignored_and_the_example_is_kept() -> None:
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env.*" in lines
    assert "!.env.example" in lines
    ignored = subprocess.run(["git", "check-ignore", "-q", ".env.local"], cwd=ROOT, check=False)
    if ignored.returncode != 128:  # 128: this tree is not a git checkout (some validators)
        kept = subprocess.run(["git", "check-ignore", "-q", ".env.example"], cwd=ROOT, check=False)
        assert ignored.returncode == 0
        assert kept.returncode == 1


def test_publish_without_src_copies_every_job() -> None:
    makefile = (ROOT / "deploy" / "gcp" / "bake" / "Makefile").read_text(encoding="utf-8")
    docs = (ROOT / "docs" / "cloud-bake.md").read_text(encoding="utf-8")
    assert "SRC    ?= antique" not in makefile
    publish = makefile.split("\npublish:\n", 1)[1]
    assert 'atlas-publish "$(SRC)" "$(PREFIX)"' in publish
    assert "make publish                                    # every job" in docs


def test_budget_guard_grants_pubsub_and_checks_kill_at() -> None:
    main = (ROOT / "deploy" / "gcp" / "budget-guard" / "main.tf").read_text(encoding="utf-8")
    variables = (ROOT / "deploy" / "gcp" / "budget-guard" / "variables.tf").read_text(encoding="utf-8")
    assert "roles/pubsub.publisher" in main
    assert "billing-budget-alert@system.gserviceaccount.com" in main
    assert "google_pubsub_topic_iam_member.budget_publisher" in main
    assert "var.kill_at < var.credit_amount" in variables
    assert "OPS_PROJECT" in main


def test_image_pins_certifi_by_hash() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "certifi>=" not in dockerfile
    assert "certifi-2026.10.23-py3-none-any.whl#sha256=" in dockerfile


def test_cloud_bake_says_what_a_zone_move_loses() -> None:
    guide = (ROOT / "docs" / "cloud-bake.md").read_text(encoding="utf-8")
    (row,) = [line for line in guide.splitlines() if "A zone move recreates the data disk" in line]
    assert "only what was pushed" in row and "atlas-push" in row and "everything on it comes back" not in row
