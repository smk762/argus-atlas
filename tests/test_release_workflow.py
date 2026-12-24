"""`release.yml` publishes only a tag whose commit is on a reviewed branch: the guard's own script, on a real repo."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
import yaml

JOBS = yaml.safe_load(
    (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
)["jobs"]
GUARD = "tag-on-branch"


def _needs(job: str) -> set[str]:
    needs = JOBS[job].get("needs", [])
    direct = {needs} if isinstance(needs, str) else set(needs)
    return direct.union(*map(_needs, direct))


def test_every_release_job_waits_for_the_tag_guard() -> None:
    assert [job for job in JOBS if job != GUARD and GUARD not in _needs(job)] == []
    # A job with its own `if` runs after a failed need unless it asks for that need's success.
    for job, spec in JOBS.items():
        condition = str(spec.get("if", ""))
        assert "always()" not in condition, job
        assert "!cancelled()" not in condition or ".result == 'success'" in condition, job


@pytest.fixture(scope="module")
def commits(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, str]]:
    """A checkout with origin/main, origin/dev one commit ahead of it, and a commit on neither."""
    repo = tmp_path_factory.mktemp("release")

    def git(*args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]
        run = subprocess.run(["git", *identity, *args], cwd=repo, check=True, capture_output=True, text=True)
        return run.stdout.strip()

    git("init", "-q", "-b", "work")
    shas = {}
    for name, ref in (("main", "origin/main"), ("dev", "origin/dev"), ("stray", None)):
        git("commit", "-q", "--allow-empty", "-m", name)
        shas[name] = git("rev-parse", "HEAD")
        if ref:
            git("update-ref", f"refs/remotes/{ref}", "HEAD")
    return repo, shas


@pytest.mark.parametrize(
    ("tag", "commit", "published"),
    [
        ("v1.2.0", "main", True),
        ("v1.2.0", "dev", False),
        ("v1.2.0", "stray", False),
        ("v1.2.0rc1", "dev", True),
        ("v1.2.0-rc.1", "dev", True),
        ("v1.2.0a1", "main", True),
        ("v1.2.0rc1", "stray", False),
    ],
)
def test_a_tag_is_published_only_from_its_branch(
    commits: tuple[Path, dict[str, str]], tag: str, commit: str, published: bool
) -> None:
    repo, shas = commits
    (script,) = [step["run"] for step in JOBS[GUARD]["steps"] if "run" in step]
    env = {**os.environ, "GITHUB_REF_NAME": tag, "GITHUB_SHA": shas[commit]}
    # As Actions runs it: bash -e.
    run = subprocess.run(["bash", "-e", "-c", script], cwd=repo, env=env, capture_output=True, text=True, timeout=30)
    assert (run.returncode == 0) is published, run.stdout + run.stderr
    assert published or "::error::" in run.stdout
