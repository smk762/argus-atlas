"""The budget kill switch: whose alerts it obeys, what it unlinks and in which order, and the module around it."""

from __future__ import annotations

import base64
import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_MAIN = _ROOT / "deploy" / "gcp" / "budget-guard" / "function" / "main.py"


class _Call:
    def __init__(self, result: object) -> None:
        self._result = result

    def execute(self) -> object:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _HttpError(Exception):
    def __init__(
        self,
        status: int,
        message: str = "",
        *,
        content: bytes = b"",
        error_details: list[dict] | str = "",
    ) -> None:
        super().__init__(message or f"HTTP {status}")
        self.resp = type("_Resp", (), {"status": status})()
        self.content = content
        self.error_details = error_details


class _Projects:
    def __init__(self) -> None:
        self.gets: list[str] = []
        self.updates: list[str] = []
        self.fail_get: set[str] = set()
        self.fail_errors: dict[str, Exception] = {}

    def getBillingInfo(self, name: str) -> _Call:  # noqa: N802 - Cloud Billing API method name
        self.gets.append(name)
        if name in self.fail_errors:
            return _Call(self.fail_errors[name])
        if name in self.fail_get:
            return _Call(RuntimeError(f"denied {name}"))
        return _Call({"billingEnabled": True})

    def updateBillingInfo(self, name: str, body: dict) -> _Call:  # noqa: N802 - Cloud Billing API method name
        self.updates.append(name)
        return _Call({})


class _Billing:
    def __init__(self, projects: _Projects) -> None:
        self._projects = projects

    def projects(self) -> _Projects:
        return self._projects


class _Event:
    def __init__(self, cost: float, attributes: dict[str, str] | None = None) -> None:
        payload = {"costAmount": cost, "budgetAmount": 300, "currencyCode": "USD"}
        self.data = {"message": {"data": base64.b64encode(json.dumps(payload).encode()).decode()}}
        if attributes is not None:
            self.data["message"]["attributes"] = attributes  # type: ignore[assignment]


def _load(build):  # noqa: ANN001, ANN202
    framework = ModuleType("functions_framework")
    framework.cloud_event = lambda fn: fn  # type: ignore[attr-defined]
    discovery = ModuleType("googleapiclient.discovery")
    discovery.build = build  # type: ignore[attr-defined]
    google = ModuleType("googleapiclient")
    sys.modules["functions_framework"] = framework
    sys.modules["googleapiclient"] = google
    sys.modules["googleapiclient.discovery"] = discovery
    spec = importlib.util.spec_from_file_location("budget_guard_main", _MAIN)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_guarded_project_ids_are_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    projects = _Projects()
    guard = _load(lambda *_a, **_k: _Billing(projects))
    monkeypatch.setenv("KILL_AT", "10")
    monkeypatch.setenv("DRY_RUN", "true")
    monkeypatch.setenv("GUARDED_PROJECTS", "proj-a, proj-b")
    guard.stop_billing(_Event(25))
    assert projects.gets == ["projects/proj-a", "projects/proj-b"]
    assert projects.updates == []


def test_one_project_failure_does_not_skip_the_rest(monkeypatch: pytest.MonkeyPatch) -> None:
    projects = _Projects()
    projects.fail_get.add("projects/bad")
    guard = _load(lambda *_a, **_k: _Billing(projects))
    monkeypatch.setenv("KILL_AT", "10")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("GUARDED_PROJECTS", "ok,bad,later")
    with pytest.raises(RuntimeError, match="billing unlink failed for: bad"):
        guard.stop_billing(_Event(25))
    assert projects.updates == ["projects/ok", "projects/later"]


def test_the_ops_project_is_unlinked_last(monkeypatch: pytest.MonkeyPatch) -> None:
    projects = _Projects()
    guard = _load(lambda *_a, **_k: _Billing(projects))
    monkeypatch.setenv("KILL_AT", "10")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("GUARDED_PROJECTS", "ops,bake")
    monkeypatch.setenv("OPS_PROJECT", "ops")
    guard.stop_billing(_Event(25))
    assert projects.updates == ["projects/bake", "projects/ops"]


def test_the_ops_project_keeps_billing_while_another_unlink_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unlinking ops stops this function, so the retry that fixes the failed project needs it linked."""
    projects = _Projects()
    projects.fail_get.add("projects/bake")
    guard = _load(lambda *_a, **_k: _Billing(projects))
    monkeypatch.setenv("KILL_AT", "10")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("GUARDED_PROJECTS", "ops,bake,other")
    monkeypatch.setenv("OPS_PROJECT", "ops")
    with pytest.raises(RuntimeError, match="billing unlink failed for: bake"):
        guard.stop_billing(_Event(25))
    assert projects.updates == ["projects/other"]
    projects.fail_get.clear()  # the retry
    guard.stop_billing(_Event(25))
    assert projects.updates[-1] == "projects/ops" and "projects/bake" in projects.updates


OURS = {"budgetId": "b-1", "billingAccountId": "AAAAAA-BBBBBB-CCCCCC", "schemaVersion": "1.0"}


@pytest.mark.parametrize(
    ("attributes", "acts"),
    [
        (OURS, True),
        ({**OURS, "budgetId": "b-2"}, False),
        ({**OURS, "billingAccountId": "DDDDDD-EEEEEE-FFFFFF"}, False),
        (None, False),
    ],
)
def test_only_the_guarded_budget_pulls_the_switch(
    monkeypatch: pytest.MonkeyPatch, attributes: dict[str, str] | None, acts: bool
) -> None:
    projects = _Projects()
    guard = _load(lambda *_a, **_k: _Billing(projects))
    monkeypatch.setenv("KILL_AT", "10")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("GUARDED_PROJECTS", "bake")
    monkeypatch.setenv("BUDGET_ID", OURS["budgetId"])
    monkeypatch.setenv("BILLING_ACCOUNT_ID", OURS["billingAccountId"])
    guard.stop_billing(_Event(25, attributes))
    assert projects.updates == (["projects/bake"] if acts else [])


def _normalized_requirement_names(lines: list[str]) -> set[str]:
    return {
        re.sub(r"[-_.]+", "-", re.split(r"[<>=!~\[ ]", line.strip(), maxsplit=1)[0]).lower()
        for line in lines
        if line.strip() and not line.lstrip().startswith(("#", "-"))
    }


def test_requirement_names_are_pep503_normalized() -> None:
    assert _normalized_requirement_names(["Pillow", "python_dateutil>=2", "-c constraints.txt", "# comment"]) == {
        "pillow",
        "python-dateutil",
    }


def test_the_function_installs_only_pinned_and_hashed_packages() -> None:
    """Cloud Build installs requirements.txt as it is, so a loose line there is whatever PyPI serves that day."""
    function = _MAIN.parent
    text = (function / "requirements.txt").read_text(encoding="utf-8")
    entries = [e for e in re.sub(r"\\\n", " ", text).splitlines() if e.strip() and not e.lstrip().startswith("#")]
    loose = [e for e in entries if not re.match(r"[\w.-]+==[\w.]+\s.*--hash=sha256:[0-9a-f]{64}", e)]
    assert entries and not loose, loose
    wanted = (function / "requirements.in").read_text(encoding="utf-8").splitlines()
    names = _normalized_requirement_names(wanted)
    assert names and names <= _normalized_requirement_names([e.split("==", 1)[0] for e in entries])


def test_terraform_tells_the_switch_which_budget_it_guards() -> None:
    main = (_ROOT / "deploy" / "gcp" / "budget-guard" / "main.tf").read_text(encoding="utf-8")
    assert re.search(r"BUDGET_ID\s*=\s*basename\(google_billing_budget\.credit\.name\)", main)
    assert re.search(r"BILLING_ACCOUNT_ID\s*=\s*basename\(var\.billing_account_id\)", main)


def test_a_fractional_credit_reaches_the_budget_as_units_and_nanos() -> None:
    main = (_ROOT / "deploy" / "gcp" / "budget-guard" / "main.tf").read_text(encoding="utf-8")
    amount = main.split("specified_amount {", 1)[1].split("}", 1)[0]
    assert re.search(r"units\s*=\s*tostring\(floor\(var\.credit_amount\)\)", amount), amount
    # Billing's Money takes nanos as a whole number of billionths: scaled and rounded, not the bare fraction.
    nanos = re.search(r"nanos\s*=\s*(.+)", amount)
    assert nanos, amount
    assert nanos[1].strip() == "floor((var.credit_amount - floor(var.credit_amount)) * 1000000000 + 0.5)", nanos[1]


_SHARED_DIR_RE = re.compile(
    r"(?:^|[\s\"'=:/])(?:/tmp|/var/tmp|/dev/shm)(?:/|$|[\s\"':;])"  # noqa: S108 - refused paths, never opened
)


def _uses_shared_staging_dir(line: str) -> bool:
    return bool(_SHARED_DIR_RE.search(line))


def test_the_bake_script_is_never_staged_in_a_shared_directory() -> None:
    makefile = (_ROOT / "deploy" / "gcp" / "bake" / "Makefile").read_text(encoding="utf-8")
    recipe = [line for line in makefile.splitlines() if line.startswith("\t") and "bake.sh" in line]
    assert any("compute scp" in line and "$(VM):atlas-bake.sh" in line for line in recipe)
    assert any("sudo install" in line and '"$$HOME/atlas-bake.sh"' in line for line in recipe)
    assert not [line for line in recipe if _uses_shared_staging_dir(line)]


@pytest.mark.parametrize("bad", ["scp x vm:/tmp/bake.sh", "scp x vm:/var/tmp/bake.sh", "scp x vm:/dev/shm/bake.sh"])
def test_shared_staging_dir_guard_catches_all_world_writable_dirs(bad: str) -> None:
    assert _uses_shared_staging_dir(bad)
    assert not _uses_shared_staging_dir('sudo install "$$HOME/atlas-bake.sh" /home/atlas/bake.sh')


@pytest.mark.parametrize("status", [403, 404])
def test_permanent_project_error_does_not_trigger_retry_loop(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], status: int
) -> None:
    projects = _Projects()
    projects.fail_errors["projects/missing"] = _HttpError(status, "not found or forbidden")
    guard = _load(lambda *_a, **_k: _Billing(projects))
    monkeypatch.setenv("KILL_AT", "10")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("GUARDED_PROJECTS", "missing,bake,ops")
    monkeypatch.setenv("OPS_PROJECT", "ops")
    guard.stop_billing(_Event(25))
    assert projects.updates == ["projects/bake"]
    out = capsys.readouterr().out
    assert "ERROR: missing: permanent billing unlink failure" in out
    assert "ops: billing kept until the other projects are unlinked" in out


@pytest.mark.parametrize("status", [429, 503])
def test_transient_project_error_still_raises_for_retry(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    projects = _Projects()
    projects.fail_errors["projects/bake"] = _HttpError(status, "transient")
    guard = _load(lambda *_a, **_k: _Billing(projects))
    monkeypatch.setenv("KILL_AT", "10")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("GUARDED_PROJECTS", "bake,ops")
    monkeypatch.setenv("OPS_PROJECT", "ops")
    with pytest.raises(RuntimeError, match="billing unlink failed for: bake"):
        guard.stop_billing(_Event(25))
    assert projects.updates == []


@pytest.mark.parametrize("reason", ["rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"])
def test_403_rate_limit_error_raises_for_retry_without_unlinking_ops(
    monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    payload = json.dumps({"error": {"code": 403, "errors": [{"reason": reason}]}}).encode()
    projects = _Projects()
    projects.fail_errors["projects/bake"] = _HttpError(403, reason, content=payload)
    guard = _load(lambda *_a, **_k: _Billing(projects))
    monkeypatch.setenv("KILL_AT", "10")
    monkeypatch.setenv("DRY_RUN", "false")
    monkeypatch.setenv("GUARDED_PROJECTS", "bake,ops")
    monkeypatch.setenv("OPS_PROJECT", "ops")
    with pytest.raises(RuntimeError, match="billing unlink failed for: bake"):
        guard.stop_billing(_Event(25))
    assert projects.gets == ["projects/bake"]
    assert projects.updates == []
