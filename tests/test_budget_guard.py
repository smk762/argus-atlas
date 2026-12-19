"""The budget kill switch: project ids are trimmed, and one failure does not skip the rest."""

from __future__ import annotations

import base64
import importlib.util
import json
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


class _Projects:
    def __init__(self) -> None:
        self.gets: list[str] = []
        self.updates: list[str] = []
        self.fail_get: set[str] = set()

    def getBillingInfo(self, name: str) -> _Call:  # noqa: N802 - Cloud Billing API method name
        self.gets.append(name)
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
    def __init__(self, cost: float) -> None:
        payload = {"costAmount": cost, "budgetAmount": 300, "currencyCode": "USD"}
        self.data = {"message": {"data": base64.b64encode(json.dumps(payload).encode()).decode()}}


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
