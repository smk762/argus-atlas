"""`examples/flow.html` run whole under Node with a stub DOM and server: what a hostile or odd server can do to it."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[1] / "examples" / "flow.html"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

EVIL = 'x"><img src=x onerror=alert(1)>'

HARNESS = r"""
const { script, search, replies, frames } = JSON.parse(require("fs").readFileSync(0, "utf8"));
const elements = {}, calls = [];
const element = () => {
  const on = {};
  return { value: "", innerHTML: "", textContent: "", style: {}, dataset: {}, children: [], checked: false, tagName: "DIV",
    addEventListener: (kind, fn) => { on[kind] = fn; }, fire: (kind) => on[kind] && on[kind]({}),
    dispatchEvent(event) { return this.fire(event.type); }, appendChild(child) { this.children.push(child); },
    querySelectorAll: () => [] };
};
const get = (id) => (elements[id] ??= element());
globalThis.document = { getElementById: get, createElement: element };
globalThis.window = { addEventListener() {} };
globalThis.location = { search };
class Any { constructor() { return new Proxy(this, { get: (t, k) => (k === "getLayer" || k === "getSource" ? () => null : () => ({ layers: [] })) }); } }
globalThis.maplibregl = { Map: Any, NavigationControl: Any, ScaleControl: Any, addProtocol() {} };
globalThis.pmtiles = { Protocol: Any, PMTiles: Any };
get("server").value = "http://atlas";
globalThis.fetch = async (url, options = {}) => {
  const path = url.slice(get("server").value.length);
  calls.push(`${options.method || "GET"} ${path}`);
  if (path === "/bake/stream") {
    const chunks = frames.map((f) => new TextEncoder().encode(f));
    return { ok: true, body: { getReader: () => ({ read: async () => (chunks.length ? { value: chunks.shift(), done: false } : { done: true }) }) } };
  }
  return { ok: true, text: async () => JSON.stringify(replies[path] ?? {}) };
};
const settle = async () => { for (let i = 0; i < 20; i++) await new Promise((r) => setImmediate(r)); };
(async () => {
  new Function(script)();
  await settle();
  if (frames) { await get("run-bake").fire("click"); await settle(); }
  const html = Object.fromEntries(Object.entries(elements).map(([id, e]) => [id, e.innerHTML]));
  console.log(JSON.stringify({ html, calls, log: get("log").children.map((c) => c.textContent), caps: get("caps").textContent }));
})();
"""


def _run(replies: dict, *, search: str = "", frames: list[str] | None = None) -> dict:
    script = re.findall(r"<script>(.*?)</script>", PAGE.read_text(encoding="utf-8"), re.DOTALL)[-1]
    request = json.dumps({"script": script, "search": search, "replies": replies, "frames": frames})
    proc = subprocess.run(["node", "-e", HARNESS], input=request, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _job(job_id: str) -> dict:
    return {
        "job_id": job_id,
        "grid": {"width": 64, "height": 64},
        "resolution": 1.0,
        "native_zoom": 14,
        "controls": {"hillshade": {}},
        "bbox": {"west": 0, "south": 0, "east": 1, "north": 1},
        "bake": {"aligned": True, "image": {}, "params": {"preset": None, "seed": 1}},
        "tiles": None,
    }


def _replies(**changes: object) -> dict:
    return {
        "/health": {"version": "1", "gdal": "3", "read_only": False, "osm_allowed": True},
        "/inputs": {"root": "/data/dem", "dems": ["a.tif"], "vectors": ["osm/a/water.geojson"], "osm": []},
        "/presets": {"presets": []},
        "/jobs": {"jobs": [{"job_id": "j", "status": "controls"}]},
        "/jobs/j": {"sidecar": _job("j")},
        **changes,
    }


def test_names_from_the_server_are_shown_as_text() -> None:
    preset = {"name": EVIL, "title": EVIL, "recommended": True, "blurb": "", "denoise": 1, "cfg": 1, "steps": 1}
    page = _run(
        _replies(
            **{
                "/health": {"version": EVIL, "gdal": EVIL, "read_only": True, "osm_allowed": False},
                "/inputs": {"root": EVIL, "dems": [EVIL], "vectors": [f"{EVIL}/{EVIL}.geojson"], "osm": []},
                "/presets": {"presets": [preset]},
                "/jobs": {"jobs": [{"job_id": EVIL, "status": EVIL}]},
            }
        )
    )
    for id_ in ("caps", "dem", "vectors", "preset", "existing"):
        assert "onerror" in page["html"][id_], f"{id_}: the name should be there, as text"
        assert "<img" not in page["html"][id_] and 'x">' not in page["html"][id_], page["html"][id_]


def test_a_server_address_from_the_link_cannot_add_markup() -> None:
    page = _run(_replies(), search='?job=j&server=http://atlas/"onerror="alert(1)')
    assert page["html"]["control-thumbs"].startswith("<figure><img")
    assert '"onerror="' not in page["html"]["control-thumbs"]


@pytest.mark.parametrize("end", ["\n", ""])
def test_the_last_frame_counts_with_or_without_its_newline(end: str) -> None:
    frames = ['{"type": "generate", "message": "pain', 'ting"}\n{"type": "done", "message": "aligned"}' + end]
    page = _run(_replies(), search="?job=j", frames=frames)
    assert page["log"] == ["[generate] painting", "[done] aligned"]
    assert "POST /tiles" in page["calls"], "a finished bake goes on to the tiles"
