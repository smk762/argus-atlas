"""`examples/flow.html` run whole under Node with a stub DOM and server: what a hostile or odd server can do to it."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

PAGE = Path(__file__).resolve().parents[1] / "examples" / "flow.html"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

EVIL = 'x"><img src=x onerror=alert(1)>'

HARNESS = r"""
const { script, search, replies, frames, controls } = JSON.parse(require("fs").readFileSync(0, "utf8"));
const elements = {}, calls = [], bodies = {};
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
  if (options.body) bodies[path] = JSON.parse(options.body);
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
  if (controls) {
    for (const [id, val] of Object.entries(controls)) get(id).value = val;
    await get("run-controls").fire("click");
    await settle();
  }
  if (frames) { await get("run-bake").fire("click"); await settle(); }
  const html = Object.fromEntries(Object.entries(elements).map(([id, e]) => [id, e.innerHTML]));
  console.log(JSON.stringify({ html, calls, bodies, controlsState: get("s-controls").textContent, bake: get("s-bake").textContent, log: get("log").children.map((c) => c.textContent), caps: get("caps").textContent }));
})();
"""


def _run(
    replies: dict, *, search: str = "", frames: list[str] | None = None, controls: dict[str, str] | None = None
) -> dict:
    script = re.findall(r"<script>(.*?)</script>", PAGE.read_text(encoding="utf-8"), re.DOTALL)[-1]
    request = json.dumps(
        {"script": script, "search": search, "replies": replies, "frames": frames, "controls": controls}
    )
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


class _SafetyParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str | None]] = []
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.tags.append(tag.lower())
        self.attrs.extend((name.lower(), value) for name, value in attrs)

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def _assert_escaped_as_text(markup: str, payload: str) -> None:
    assert payload not in markup, f"raw payload appeared in HTML: {markup}"
    parser = _SafetyParser()
    parser.feed(markup)
    assert "img" not in parser.tags, f"injected <img> tag in HTML: {markup}"
    event_attrs = [name for name, _ in parser.attrs if name.startswith("on")]
    assert not event_attrs, f"injected event handler attributes {event_attrs} in HTML: {markup}"
    values = [*parser.text, *(v for _, v in parser.attrs if v is not None)]
    assert any(payload in val for val in values), f"payload missing from text/attributes: {markup}"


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
        _assert_escaped_as_text(page["html"][id_], EVIL)


def test_xss_check_rejects_attribute_breakout() -> None:
    injectable = '<option value="x" onfocus="alert(1)" data-x="onerror">x</option>'
    with pytest.raises(AssertionError):
        _assert_escaped_as_text(injectable, EVIL)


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


def _preset(name: str, *, recommended: bool) -> dict:
    words = {"prompt": f"{name} prompt", "negative": "", "title": name, "blurb": ""}
    return {"name": name, "recommended": recommended, "denoise": 0.5, "cfg": 6, "steps": 30, **words}


FREE_TEXT = {"prompt", "negative", "denoise", "steps", "cfg"}
DONE = ['{"type": "done", "message": "aligned"}\n']


def test_a_locked_page_bakes_an_offered_preset_and_sends_no_free_text() -> None:
    # The first preset is not one the locked menu offers.
    presets = {"presets": [_preset("draft", recommended=False), _preset("antique", recommended=True)]}
    page = _run(_replies(**{"/presets": presets}), search="?job=j&lock=1", frames=DONE)
    body = page["bodies"]["/bake/stream"]
    assert body["preset"] == "antique" and not FREE_TEXT & set(body), body


@pytest.mark.parametrize("presets", [[], [_preset("draft", recommended=False)]])
def test_a_locked_page_with_no_preset_to_offer_refuses_to_bake(presets: list[dict]) -> None:
    page = _run(_replies(**{"/presets": {"presets": presets}}), search="?job=j&lock=1", frames=DONE)
    assert "/bake/stream" not in page["bodies"] and page["bake"] == "pick a preset first"
    assert "Cannot reach" not in page["caps"], "a server with nothing to offer is still reached"


def test_an_unlocked_page_still_sends_the_free_text() -> None:
    page = _run(_replies(), search="?job=j", frames=DONE)
    assert set(page["bodies"]["/bake/stream"]) >= FREE_TEXT


def test_a_job_id_stays_one_path_segment_in_every_request() -> None:
    odd = "a/b?c#d"
    path = "/jobs/a%2Fb%3Fc%23d"
    replies = _replies(**{"/jobs": {"jobs": [{"job_id": odd, "status": "baked"}]}, path: {"sidecar": _job(odd)}})
    page = _run(replies, search="?job=a%2Fb%3Fc%23d", frames=DONE)
    assert "POST /tiles" in page["calls"]
    asked = [call for call in page["calls"] if call.startswith("GET /jobs/")]
    assert len(asked) >= 4 and set(asked) == {f"GET {path}"}, asked


@pytest.mark.parametrize("bad_sea", ["0,5", "sea", "NaN", "Infinity"])
def test_non_numeric_sea_level_is_rejected_without_calling_controls(bad_sea: str) -> None:
    page = _run(_replies(), controls={"jobid": "j1", "sealevel": bad_sea})
    assert "POST /controls" not in page["calls"]
    assert "sea level must be a number" in page["controlsState"]
