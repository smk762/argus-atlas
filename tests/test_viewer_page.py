"""`examples/viewer.html` run whole under Node with a stub DOM, map and server: what loading jobs leaves on the map."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[1] / "examples" / "viewer.html"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

HARNESS = r"""
const { script, jobs, steps, labelsStatus, search } = JSON.parse(require("fs").readFileSync(0, "utf8"));
const elements = {}, held = {}, mapOn = {}, winOn = {}, docOn = {}, addedArchives = [], fetches = [];
const element = () => {
  const on = {};
  return { value: "80", innerHTML: "", textContent: "", checked: true, disabled: false, classList: { toggle() {} },
    addEventListener: (kind, fn) => { on[kind] = fn; }, fire: (kind, ev = { target: {} }) => on[kind](ev), appendChild() {} };
};
const get = (id) => (elements[id] ??= element());
// What a step holds back answers only when a later step releases it.
const gate = (key) => (held[key] ? held[key].promise : Promise.resolve());
globalThis.document = {
  hidden: false,
  getElementById: get,
  createElement: element,
  addEventListener: (kind, fn) => { (docOn[kind] ??= []).push(fn); },
};
globalThis.window = {
  addEventListener: (kind, fn) => { (winOn[kind] ??= []).push(fn); },
};
globalThis.location = { search: search || "", protocol: "http:", origin: "http://page" };
const sources = {}, layers = [{ id: "town", type: "symbol", "source-layer": "place" }, { id: "road", type: "symbol", "source-layer": "transportation_name" }];
const visibility = {}, paint = {}, pmtilesKeys = [];
class Map_ {
  on(kind, fn) { mapOn[kind] = fn; if (kind === "load") fn(); }
  once(kind, fn) { fn(); }
  addControl() {} fitBounds() {}
  setPaintProperty(id, prop, value) { paint[`${id}:${prop}`] = value; }
  getStyle() { return { layers }; }
  getLayer(id) { return layers.find((l) => l.id === id); }
  getSource(id) { return sources[id]; }
  addSource(id, source) { if (sources[id]) throw new Error(`source ${id} exists`); sources[id] = source; }
  removeSource(id) { delete sources[id]; }
  addLayer(layer) { layers.push(layer); }
  removeLayer(id) { layers.splice(layers.findIndex((l) => l.id === id), 1); }
  setLayoutProperty(id, _name, value) { visibility[id] = value; }
}
class Control {}
globalThis.maplibregl = { Map: Map_, NavigationControl: Control, ScaleControl: Control, addProtocol() {} };
class PMTiles {
  constructor(source) { this.source = typeof source === "string" ? { getKey: () => source } : source; }
  async getHeader() {
    const key = this.source.getKey();
    pmtilesKeys.push(key);
    await gate("archive:" + key.split("/")[4]);
    return { minLon: 0, minLat: 0, maxLon: 1, maxLat: 1, minZoom: 1, maxZoom: 2 };
  }
}
globalThis.pmtiles = { Protocol: class { add(a) { addedArchives.push(a.source.getKey()); } }, PMTiles };
get("server").value = "http://atlas";
globalThis.fetch = async (url) => {
  fetches.push(url);
  const parts = url.split("/");
  if (parts[3] === "jobs" && parts.length === 4) {
    return {
      ok: true,
      status: 200,
      json: async () => ({
        jobs: Object.keys(jobs).map((id) => ({
          job_id: id, has_archive: true, width: 64, height: 64, native_zoom: 10, created_at: "2026-01-01T00:00:00Z",
        })),
      }),
    };
  }
  const id = parts[4];
  if (parts[5] === "labels") {
    const code = (labelsStatus && labelsStatus[id]) || 200;
    return code === 200
      ? { ok: true, status: 200, json: async () => ({ type: "FeatureCollection", job: id, features: [] }) }
      : { ok: false, status: code };
  }
  await gate("job:" + id);
  return jobs[id] ? { ok: true, json: async () => ({ sidecar: jobs[id] }) } : { ok: false, status: 404 };
};
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };
const prevented = [];
(async () => {
  new Function(script)();
  for (const [step, value] of steps) {
    if (step === "hold") { held[value] = {}; held[value].promise = new Promise((r) => { held[value].release = r; }); }
    if (step === "release") held[value].release();
    if (step === "load") { get("job").value = value; get("load").fire("click"); }
    if (step === "map-error") mapOn.error({ sourceId: value, error: new Error("HTTP 404") });
    if (step === "keydown") {
      let flag = false;
      const ev = { code: value.code, repeat: false, target: value.target || { tagName: "BODY" }, preventDefault() { flag = true; } };
      for (const fn of winOn.keydown || []) fn(ev);
      prevented.push(flag);
    }
    if (step === "blur") { for (const fn of winOn.blur || []) fn({}); }
    if (step === "hide") { document.hidden = true; for (const fn of docOn.visibilitychange || []) fn({}); }
    if (step === "open-file") {
      const f = { name: value.name, size: value.size, lastModified: value.lastModified ?? 0, slice: () => ({ arrayBuffer: async () => new ArrayBuffer(0) }) };
      get("file").fire("change", { target: { files: [f] } });
    }
    if (step === "open-labels") {
      const f = { name: value.name, text: async () => JSON.stringify(value.geojson) };
      get("labels-file").fire("change", { target: { files: [f] } });
    }
    await settle();
  }
  await settle();
  const url = (id) => { const s = sources[id]; return s ? s.url || s.data : null; };
  console.log(JSON.stringify({
    fantasy: url("atlas-fantasy"), hillshade: url("atlas-hillshade"), labels: url("atlas-labels-dots"),
    status: get("status").textContent, visibility, paint, prevented, pmtilesKeys, addedArchives, fetches,
    server: get("server").value, hillshadeOff: get("show-hillshade").disabled, labelsOff: get("show-labels").disabled }));
})();
"""


def _job(name: str, *, hillshade: bool = True, labels: bool = True) -> dict:
    return {
        "grid": {"ulx": 0, "uly": 0, "width": 64, "height": 64, "pixel_width": 1, "pixel_height": -1},
        "controls": {"hillshade": {"path": "hillshade.png"}} if hillshade else {},
        "labels": {"count": 1, "cutoff": f"cutoff-{name}"} if labels else None,
        "bake": {"checkpoint": {"name": f"ckpt-{name}"}, "lora": None, "params": {"seed": 1}, "aligned": True},
    }


def _run(
    jobs: dict[str, dict],
    *steps: tuple[str, object],
    labels_status: dict[str, int] | None = None,
    search: str = "",
) -> dict:
    script = re.findall(r"<script>(.*?)</script>", PAGE.read_text(encoding="utf-8"), re.DOTALL)[-1]
    request = json.dumps(
        {"script": script, "jobs": jobs, "steps": steps, "labelsStatus": labels_status or {}, "search": search}
    )
    proc = subprocess.run(["node", "-e", HARNESS], input=request, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@pytest.mark.parametrize("slow", ["job:a", "archive:a"])
@pytest.mark.parametrize("b_labels", [True, False])
def test_a_late_answer_never_draws_over_the_job_picked_since(slow: str, b_labels: bool) -> None:
    jobs = {"a": _job("a"), "b": _job("b", labels=b_labels)}
    page = _run(jobs, ("hold", slow), ("load", "a"), ("load", "b"), ("release", slow))
    assert page["fantasy"] == "pmtiles://http://atlas/jobs/b/archive"
    assert page["hillshade"] == "http://atlas/jobs/b/preview/hillshade"
    assert page["labels"] == ({"type": "FeatureCollection", "job": "b", "features": []} if b_labels else None)
    assert page["status"].startswith("b:") and "ckpt-b" in page["status"] and "ckpt-a" not in page["status"]


def test_a_late_failure_does_not_replace_the_status_of_the_job_picked_since() -> None:
    page = _run({"b": _job("b")}, ("hold", "job:a"), ("load", "a"), ("load", "b"), ("release", "job:a"))
    assert page["status"].startswith("b:") and "failed" not in page["status"]


def test_the_basemap_place_names_come_back_when_the_labels_go() -> None:
    jobs = {"a": _job("a"), "b": _job("b", labels=False)}
    page = _run(jobs, ("load", "a"))
    assert page["visibility"]["town"] == "none" and page["visibility"]["road"] == "visible"
    page = _run(jobs, ("load", "a"), ("load", "b"))
    assert page["labels"] is None and page["labelsOff"]
    assert page["visibility"]["town"] == "visible"


def test_the_hillshade_control_is_offered_only_for_a_preview_that_exists() -> None:
    jobs = {"a": _job("a"), "bare": _job("bare", hillshade=False)}
    assert not _run(jobs, ("load", "a"))["hillshadeOff"]
    page = _run(jobs, ("load", "a"), ("load", "bare"))
    assert page["hillshade"] is None and page["hillshadeOff"]
    page = _run(jobs, ("load", "a"), ("map-error", "atlas-hillshade"))
    assert page["hillshade"] is None and page["hillshadeOff"]
    assert page["status"].startswith("a:") and "hillshade not shown: HTTP 404" in page["status"]


def test_a_failed_labels_request_surfaces_error_instead_of_reporting_success() -> None:
    page = _run({"a": _job("a", labels=True)}, ("load", "a"), labels_status={"a": 500})
    assert page["labels"] is None and page["labelsOff"]
    assert "place names not shown" in page["status"] and "place name(s)" not in page["status"]


def test_a_stale_load_does_not_register_its_archive_with_the_protocol() -> None:
    jobs = {"a": _job("a"), "b": _job("b")}
    page = _run(jobs, ("hold", "archive:a"), ("load", "a"), ("load", "b"), ("release", "archive:a"))
    assert page["addedArchives"] == ["http://atlas/jobs/b/archive"]


@pytest.mark.parametrize(
    "target",
    [
        {"tagName": "BUTTON"},
        {"tagName": "SELECT"},
        {"tagName": "TEXTAREA"},
        {"tagName": "DIV", "isContentEditable": True},
    ],
)
def test_space_peek_ignores_interactive_controls(target: dict) -> None:
    page = _run({"a": _job("a")}, ("load", "a"), ("keydown", {"code": "Space", "target": target}))
    assert page["prevented"] == [False]
    assert page["paint"]["atlas-fantasy:raster-opacity"] == pytest.approx(0.8)


@pytest.mark.parametrize("leave", ["blur", "hide"])
def test_space_peek_resets_when_window_loses_focus(leave: str) -> None:
    base_opacity = 0.8
    page = _run(
        {"a": _job("a")},
        ("load", "a"),
        ("keydown", {"code": "Space", "target": {"tagName": "BODY"}}),
    )
    assert page["prevented"] == [True]
    assert page["paint"]["atlas-fantasy:raster-opacity"] == pytest.approx(0.0)

    page = _run(
        {"a": _job("a")},
        ("load", "a"),
        ("keydown", {"code": "Space", "target": {"tagName": "BODY"}}),
        (leave, None),
    )
    assert page["prevented"] == [True]
    assert page["paint"]["atlas-fantasy:raster-opacity"] == pytest.approx(base_opacity)


def test_reopened_local_file_with_same_name_and_size_gets_fresh_cache_key() -> None:
    page = _run(
        {},
        ("open-file", {"name": "fantasy.pmtiles", "size": 4096, "lastModified": 1000}),
        ("open-file", {"name": "fantasy.pmtiles", "size": 4096, "lastModified": 1000}),
    )
    assert len(page["pmtilesKeys"]) == 2
    assert page["pmtilesKeys"][0] != page["pmtilesKeys"][1], page["pmtilesKeys"]


def test_opening_local_raster_preserves_local_labels_but_clears_server_labels() -> None:
    local_fc = {"type": "FeatureCollection", "features": []}
    page = _run(
        {},
        ("open-labels", {"name": "labels.geojson", "geojson": local_fc}),
        ("open-file", {"name": "fantasy.pmtiles", "size": 4096}),
    )
    assert page["labels"] == local_fc and not page["labelsOff"]

    from_server = _run(
        {"a": _job("a", labels=True)},
        ("load", "a"),
        ("open-file", {"name": "fantasy.pmtiles", "size": 4096}),
    )
    assert from_server["labels"] is None and from_server["labelsOff"]


def test_query_string_refuses_untrusted_server_origin_but_allows_loopback() -> None:
    blocked = _run({"a": _job("a")}, search="?server=https://evil.example&job=a")
    assert blocked["fetches"] == []
    assert blocked["server"] == "http://atlas"
    assert "untrusted" in blocked["status"].lower()

    allowed = _run({"a": _job("a")}, search="?server=http://localhost:8105&job=a")
    assert allowed["server"] == "http://localhost:8105"
    assert any(u.startswith("http://localhost:8105/jobs") for u in allowed["fetches"])
