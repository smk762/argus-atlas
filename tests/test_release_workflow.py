"""`release.yml` publishes only a tag whose commit is on a reviewed branch: the guard's own script, on a real repo."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

WORKFLOW = yaml.safe_load(
    (Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
)
JOBS = WORKFLOW["jobs"]
GUARD = "tag-on-branch"


def _needs(job: str, jobs: dict[str, dict] = JOBS) -> set[str]:
    needs = jobs[job].get("needs", [])
    direct = {needs} if isinstance(needs, str) else set(needs)
    return direct.union(*(_needs(dep, jobs) for dep in direct))


def _assert_every_job_waits_for_guard(jobs: dict[str, dict]) -> None:
    assert [job for job in jobs if job != GUARD and GUARD not in _needs(job, jobs)] == []
    # A job with its own `if` runs after a failed need unless it asks for that need's success.
    for job, spec in jobs.items():
        condition = str(spec.get("if", ""))
        assert "always()" not in condition, job
        assert "failure()" not in condition or f"needs.{GUARD}.result == 'success'" in condition, job
        if "!cancelled()" in condition:
            needs = spec.get("needs", [])
            direct = {needs} if isinstance(needs, str) else set(needs)
            checked = set(re.findall(r"needs\.([A-Za-z0-9_-]+)\.result\s*==\s*'success'", condition))
            guarded = {dep for dep in checked if dep in direct and (dep == GUARD or GUARD in _needs(dep, jobs))}
            assert guarded, job


def test_every_release_job_waits_for_the_tag_guard() -> None:
    _assert_every_job_waits_for_guard(JOBS)


@pytest.mark.parametrize(
    ("health_json", "expected_ok"),
    [
        ('{"version":"0.7.1","commit":"abc1234"}', True),
        ('{"version":"0.7.1","commit":"wrong99"}', False),
        ('{"version":"0.7.1"}', False),
    ],
)
def test_release_image_health_check_verifies_commit_matches_github_sha(
    tmp_path: Path, health_json: str, expected_ok: bool
) -> None:
    steps = JOBS["publish-image"]["steps"]
    health_step = next(s for s in steps if "/health" in s.get("name", ""))
    script = health_step["run"]
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (
        ("docker", "#!/usr/bin/env bash\nexit 0\n"),
        ("curl", "#!/usr/bin/env bash\nprintf '%s\\n' \"$STUB_HEALTH\"\n"),
        (
            "jq",
            f"#!{sys.executable}\n"
            "import json, re, sys\n"
            "expr = sys.argv[-1]\n"
            "raw = sys.stdin.read().strip()\n"
            "data = json.loads(raw) if raw else {}\n"
            "m = re.match(r'^\\.([A-Za-z0-9_]+)\\s*//\\s*empty$', expr)\n"
            "val = data.get(m.group(1), '') if m else ''\n"
            "if val:\n"
            "    print(val)\n",
        ),
    ):
        stub = bin_dir / name
        stub.write_text(body, encoding="utf-8")
        stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}",
        "IMAGE": "ghcr.io/example/argus-atlas:0.7.1",
        "WANT": "0.7.1",
        "GITHUB_SHA": "abc1234",
        "STUB_HEALTH": health_json,
    }
    run = subprocess.run(["bash", "-e", "-c", script], env=env, capture_output=True, text=True, timeout=30)
    assert (run.returncode == 0) is expected_ok, run.stdout + run.stderr


def _grants_id_token_write(perms: object) -> bool:
    if perms is None:
        return False
    if isinstance(perms, str):
        if perms == "write-all":
            return True
        if perms == "read-all":
            return False
        raise AssertionError(f"unexpected scalar permissions: {perms!r}")
    if isinstance(perms, dict):
        return perms.get("id-token") == "write"
    raise AssertionError(f"unexpected permissions type: {perms!r}")


def _assert_id_token_write_scoped(workflow: dict) -> None:
    top_perms = workflow.get("permissions")
    assert not _grants_id_token_write(top_perms), top_perms
    if isinstance(top_perms, dict):
        assert "id-token" not in top_perms, top_perms
    id_token_jobs = {name for name, spec in workflow["jobs"].items() if _grants_id_token_write(spec.get("permissions"))}
    assert id_token_jobs == {"publish-testpypi", "publish-pypi"}, id_token_jobs


def test_publish_image_pushes_verified_build_without_rebuilding() -> None:
    steps = JOBS["publish-image"]["steps"]
    build_indices = [i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith("docker/build-push-action@")]
    assert len(build_indices) == 1, f"expected one build-push-action step, got {build_indices}"
    build_idx = build_indices[0]
    build_with = steps[build_idx].get("with") or {}
    assert build_with.get("load") is True
    assert build_with.get("push") is False
    assert "steps.meta.outputs.tags" in str(build_with.get("tags", ""))
    health_idx = next(i for i, s in enumerate(steps) if "/health" in s.get("name", ""))
    push_idx = next(i for i, s in enumerate(steps) if "push" in s.get("name", "").lower())
    assert build_idx < health_idx < push_idx
    assert "docker push" in steps[push_idx].get("run", "")


def test_id_token_write_is_scoped_to_pypi_publish_jobs() -> None:
    _assert_id_token_write_scoped(WORKFLOW)


@pytest.mark.parametrize(
    "bad_workflow",
    [
        {"permissions": "write-all", "jobs": {"publish-testpypi": {}, "publish-pypi": {}}},
        {
            "permissions": {"contents": "read"},
            "jobs": {
                "build": {"permissions": "write-all"},
                "publish-testpypi": {"permissions": {"id-token": "write"}},
                "publish-pypi": {"permissions": {"id-token": "write"}},
            },
        },
    ],
)
def test_id_token_scope_check_rejects_write_all(bad_workflow: dict) -> None:
    with pytest.raises(AssertionError):
        _assert_id_token_write_scoped(bad_workflow)


@pytest.mark.parametrize(
    "bad_if",
    [
        "failure()",
        "failure() || cancelled()",
        "!cancelled() && needs.other_job.result == 'success'",
    ],
)
def test_guard_check_rejects_failure_conditions(bad_if: str) -> None:
    jobs = {GUARD: {}, "publish": {"needs": GUARD, "if": bad_if}}
    with pytest.raises(AssertionError, match="publish"):
        _assert_every_job_waits_for_guard(jobs)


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
