"""Guards for the cloud bake docs, deploy files, serve bind and ignored env files."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from unittest import mock

import pytest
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


def _is_git_worktree(path: Path) -> bool:
    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"],
        cwd=path,
        capture_output=True,
        text=True,
        check=False,
    )
    if probe.returncode == 0:
        return probe.stdout.strip() == "true"
    if probe.returncode == 128 and "not a git repository" in probe.stderr.lower():
        return False
    raise AssertionError(f"git rev-parse failed ({probe.returncode}): {probe.stderr.strip()}")


def test_env_variants_are_ignored_and_the_example_is_kept() -> None:
    lines = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env.*" in lines
    assert "!.env.example" in lines
    if not _is_git_worktree(ROOT):
        pytest.skip("tree is not a git checkout")
    ignored = subprocess.run(["git", "check-ignore", "-q", ".env.local"], cwd=ROOT, check=False)
    kept = subprocess.run(["git", "check-ignore", "--no-index", "-q", ".env.example"], cwd=ROOT, check=False)
    assert ignored.returncode == 0
    assert kept.returncode == 1


def test_git_worktree_check_does_not_swallow_fatal_errors() -> None:
    dubious = subprocess.CompletedProcess(
        ["git", "rev-parse", "--is-inside-work-tree"],
        returncode=128,
        stdout="",
        stderr="fatal: detected dubious ownership in repository at '/repo'\n",
    )
    with mock.patch("subprocess.run", return_value=dubious), pytest.raises(AssertionError, match="dubious ownership"):
        _is_git_worktree(ROOT)


def test_publish_without_src_copies_every_job(tmp_path: Path) -> None:
    makefile = (ROOT / "deploy" / "gcp" / "bake" / "Makefile").read_text(encoding="utf-8")
    docs = (ROOT / "docs" / "cloud-bake.md").read_text(encoding="utf-8")
    assert "SRC    ?= antique" not in makefile
    publish = makefile.split("\npublish:\n", 1)[1]
    assert 'atlas-publish "$(SRC)" "$(PREFIX)"' in publish
    assert "make publish                                    # every job" in docs

    # The VM's atlas-publish itself, with the arguments that recipe gives it when SRC and PREFIX are unset.
    template = (ROOT / "deploy" / "gcp" / "bake" / "startup.sh.tftpl").read_text(encoding="utf-8")
    script = template.split("cat > /usr/local/bin/atlas-publish <<'EOF'\n", 1)[1].split("\nEOF\n", 1)[0]
    values = {"token_secret": "s", "account_id": "a", "bucket": "maps"}
    script = re.sub(r"(?<!\$)\$\{publish_r2\.(\w+)\}", lambda m: values[m[1]], script).replace("$${", "${")
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in {
        "gcloud": "echo token",
        "curl": 'echo \'{"result": {"id": "key"}}\'',
        "rclone": 'printf "%s\\n" "$@"',
    }.items():
        (stubs / name).write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        (stubs / name).chmod(0o755)

    def copied(*args: str) -> list[str]:
        env = {**os.environ, "PATH": f"{stubs}:{os.environ['PATH']}"}
        run = subprocess.run(
            ["bash", "-c", script, "atlas-publish", *args], env=env, capture_output=True, text=True, timeout=30
        )
        assert run.returncode == 0, run.stderr
        return run.stdout.splitlines()[:3]

    assert copied("", "") == ["copy", "/mnt/data/atlas/jobs/", "r2:maps/"]
    assert copied("antique", "") == ["copy", "/mnt/data/atlas/jobs/antique", "r2:maps/antique"]
    assert copied("antique", "old") == ["copy", "/mnt/data/atlas/jobs/antique", "r2:maps/old"]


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


def test_bake_zone_defaults_from_region() -> None:
    variables = (ROOT / "deploy" / "gcp" / "bake" / "variables.tf").read_text(encoding="utf-8")
    main = (ROOT / "deploy" / "gcp" / "bake" / "main.tf").read_text(encoding="utf-8")
    outputs = (ROOT / "deploy" / "gcp" / "bake" / "outputs.tf").read_text(encoding="utf-8")
    zone_block = variables.split('variable "zone" {', 1)[1].split("\n}\n", 1)[0]
    assert "us-central1-a" not in zone_block and re.search(r"default\s*=\s*null\b", zone_block), zone_block
    assert 'coalesce(var.zone, "${var.region}-a")' in main
    assert "var.zone" not in outputs and "local.zone" in outputs


def _hcl_block(text: str, header: str) -> str:
    """Return the body of the HCL block starting with *header*, bounded by its matching closing brace."""
    start = text.index(header) + len(header)
    depth = 1
    for i in range(start, len(text)):
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[start:i]
    raise AssertionError(f"unclosed HCL block: {header}")


def test_bake_vm_depends_on_r2_token_iam() -> None:
    main = (ROOT / "deploy" / "gcp" / "bake" / "main.tf").read_text(encoding="utf-8")
    instance = _hcl_block(main, 'resource "google_compute_instance" "bake" {')
    depends = instance.split("depends_on", 1)[1].split("]", 1)[0]
    assert "google_secret_manager_secret_iam_member.r2_token" in depends, depends


def test_hcl_block_does_not_leak_into_subsequent_resources() -> None:
    sample = (
        'resource "google_compute_instance" "bake" {\n'
        "  metadata = { a = 1 }\n"
        "}\n"
        'resource "google_compute_instance" "other" {\n'
        "  depends_on = [google_secret_manager_secret_iam_member.r2_token]\n"
        "}\n"
    )
    block = _hcl_block(sample, 'resource "google_compute_instance" "bake" {')
    assert "depends_on" not in block
