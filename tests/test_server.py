from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import ANY

import pytest
from fastapi.testclient import TestClient

from argus_atlas import __version__
from argus_atlas.backends.base import BackendStatus
from argus_atlas.jobs import JobStore
from argus_atlas.models import BBox, FileRef, Grid, JobSidecar, LabelsRecord, TilesRecord
from argus_atlas.png import write_png
from argus_atlas.server import create_app
from tests.conftest import HAS_GDAL, requires_gdal
from tests.fakebackend import FakeBackend


@pytest.fixture
def roots(tmp_path: Path) -> dict[str, Path]:
    for name in ("jobs", "dem", "models"):
        (tmp_path / name).mkdir()
    return {"jobs": tmp_path / "jobs", "dem": tmp_path / "dem", "models": tmp_path / "models"}


@pytest.fixture
def client(roots: dict[str, Path]) -> TestClient:
    """Default posture: baking disabled (no ATLAS_ALLOW_BAKE)."""
    return TestClient(create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"], models_dir=roots["models"]))


def _seed_job(jobs_root: Path, job_id: str = "seeded") -> JobSidecar:
    """A hand-written controls job (no GDAL needed) with a real hillshade PNG."""
    grid = Grid(width=128, height=64, ulx=1114000.0, uly=5640000.0, pixel_width=100.0, pixel_height=-100.0)
    store = JobStore(jobs_root)
    job_dir = store.dir(job_id)
    png = write_png(job_dir / "hillshade.png", 128, 64)
    from argus_atlas.hashing import sha256_file

    sidecar = JobSidecar(
        job_id=job_id,
        created_at="2026-10-17T00:00:00+00:00",
        dem=FileRef(path="/data/dem/dem.tif", sha256="a" * 64),
        bbox=BBox(west=10.0, south=45.0, east=10.1, north=45.05),
        grid=grid,
        resolution=100.0,
        native_zoom=11,
        zoom_range=(9, 11),
        controls={"hillshade": FileRef(path="hillshade.png", sha256=sha256_file(png))},
    )
    store.save(sidecar)
    return sidecar


def test_health(client: TestClient) -> None:
    resp = client.get("/health")
    body = resp.json()
    assert resp.status_code == 200  # ok and degraded both answer 200
    assert body["status"] == ("ok" if HAS_GDAL else "degraded")  # GDAL is the one required dependency
    assert body["service"] == "argus-atlas" and body["version"] == __version__
    assert body["read_only"] is True  # baking disabled by default
    assert body["osm_allowed"] is False  # and so is fetching OSM from the server
    assert "commit" in body
    assert (body["gdal"] is None) is (not HAS_GDAL)


def test_health_is_a_service_health_that_keeps_atlas_fields(client: TestClient) -> None:
    from argus_cortex.service import ServiceHealth

    from argus_atlas.models import ATLAS_VERSION

    body = client.get("/health").json()
    health = ServiceHealth.model_validate(body)
    assert health.service == "argus-atlas" and health.read_only is True
    assert health.wire == {"atlas_version": ATLAS_VERSION}
    assert health.checks["gdal"].required and health.checks["gdal"].ok is HAS_GDAL
    assert "comfyui" not in health.checks  # baking is off: the backend is not this host's dependency
    # Every field /health had before the contract is still top-level, with the same type.
    for name in ("status", "service", "version", "commit", "read_only", "osm_allowed", "delete_allowed", "gdal"):
        assert name in body, name
    assert body["delete_allowed"] is False and isinstance(body["read_only"], bool)


def test_health_without_checks_asks_no_dependency(roots: dict[str, Path]) -> None:
    probes: list[str] = []

    class Probed(FakeBackend):
        def probe(self):  # noqa: ANN202
            probes.append("probe")
            return super().probe()

    app = create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"], allow_bake=True, backend_factory=Probed)
    c = TestClient(app)
    shallow = c.get("/health?checks=0")
    assert shallow.status_code == 200 and shallow.json()["checks"] == {} and probes == []
    assert shallow.json()["status"] == "ok" and shallow.json()["read_only"] is False
    full = c.get("/health").json()
    assert full["checks"]["comfyui"] == {"ok": True, "detail": "0.0", "latency_ms": ANY, "required": False}


def test_an_unreachable_comfyui_never_degrades_health_or_names_its_address(roots: dict[str, Path]) -> None:
    class Down(FakeBackend):
        def probe(self):  # noqa: ANN202
            return BackendStatus(name=self.name, reachable=False, detail="http://comfy.invalid:8188 refused")

    c = TestClient(create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"], allow_bake=True, backend_factory=Down))
    resp = c.get("/health")
    assert resp.status_code == 200 and "comfy.invalid" not in resp.text
    assert resp.json()["checks"]["comfyui"]["ok"] is False
    assert resp.json()["status"] == ("ok" if HAS_GDAL else "degraded")


def test_osm_403_when_disabled_and_inputs_lists_dem_dir(client: TestClient, roots: dict[str, Path]) -> None:
    resp = client.post("/osm", json={"name": "x", "bbox": "10,45,10.1,45.1"})
    assert resp.status_code == 403 and "ATLAS_ALLOW_OSM" in resp.json()["detail"]
    (roots["dem"] / "srtm.tif").write_bytes(b"not really")
    (roots["dem"] / "mosaic.vrt").write_bytes(b"<VRTDataset/>")  # GDAL virtual mosaics count as DEMs
    (roots["dem"] / "osm" / "garda").mkdir(parents=True)
    (roots["dem"] / "osm" / "garda" / "water.geojson").write_text("{}")
    (roots["dem"] / "osm" / "garda" / "osm.json").write_text(
        json.dumps({"bbox": "10,45,11,46", "zoom": 11, "osm_base": "t", "layers": {"water": {"path": "water.geojson"}}})
    )
    (roots["dem"] / "too" / "deep" / "for" / "us").mkdir(parents=True)
    (roots["dem"] / "too" / "deep" / "for" / "us" / "x.tif").write_bytes(b"")
    body = client.get("/inputs").json()
    assert body["dems"] == ["mosaic.vrt", "srtm.tif"]
    assert body["vectors"] == ["osm/garda/water.geojson"]
    assert body["osm"] == [
        {
            "name": "osm/garda",
            "bbox": "10,45,11,46",
            "zoom": 11,
            "osm_base": "t",
            "layers": {"water": "osm/garda/water.geojson"},
        }
    ]


@requires_gdal
def test_osm_route_writes_under_dem_dir(roots: dict[str, Path]) -> None:
    from tests.test_osm import _OSM_XML

    app = create_app(
        jobs_dir=roots["jobs"],
        dem_dir=roots["dem"],
        models_dir=roots["models"],
        allow_osm=True,
        osm_fetcher=lambda q, u: _OSM_XML.encode(),
    )
    c = TestClient(app)
    assert c.get("/health").json()["osm_allowed"] is True
    assert c.post("/osm", json={"name": "../escape", "bbox": "10.02,45.01,10.18,45.09"}).status_code == 400
    resp = c.post(
        "/osm",
        json={"name": "aoi", "bbox": "10.02,45.01,10.18,45.09", "zoom": 11, "layers": ["water", "roads", "buildings"]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["layers"] == {"water": "osm/aoi/water.geojson", "roads": "osm/aoi/roads.geojson"} and body[
        "skipped"
    ] == ["buildings"]
    assert (roots["dem"] / "osm" / "aoi" / "osm.json").is_file()
    assert c.get("/inputs").json()["osm"][0]["name"] == "osm/aoi"
    # baking stays refused: the guard is per-route
    assert c.post("/bake/stream", json={"job_id": "x", "checkpoint": "c"}).status_code == 403


@pytest.mark.parametrize("bad_json", ["null", "[1, 2, 3]", '{"layers": null}', '{"layers": ["water"]}'])
def test_inputs_skips_non_object_osm_manifest(roots: dict[str, Path], bad_json: str) -> None:
    bad_dir = roots["dem"] / "osm" / "broken"
    bad_dir.mkdir(parents=True)
    (bad_dir / "osm.json").write_text(bad_json, encoding="utf-8")

    good_dir = roots["dem"] / "osm" / "good"
    good_dir.mkdir(parents=True)
    (good_dir / "osm.json").write_text(
        json.dumps({"bbox": "0,0,1,1", "zoom": 10, "layers": {"water": {"path": "water.geojson"}}}),
        encoding="utf-8",
    )

    c = TestClient(create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"], models_dir=roots["models"]))
    resp = c.get("/inputs")
    assert resp.status_code == 200, resp.text
    assert [e["name"] for e in resp.json()["osm"]] == ["osm/good"]


def test_concurrent_osm_requests_for_the_same_name_are_claimed(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    from argus_atlas import gdal_ops, osm
    from argus_atlas.models import GdalCommand

    started = threading.Event()
    finish = threading.Event()
    monkeypatch.setattr(gdal_ops, "require_gdal", lambda: None)

    def fake_run(argv: list[str]) -> GdalCommand:
        Path(argv[5]).write_text("{}")
        return GdalCommand(tool=argv[0], argv=list(argv))

    monkeypatch.setattr(osm.gdal_ops, "run", fake_run)

    def slow_fetch(q: str, u: str) -> bytes:
        started.set()
        assert finish.wait(10)
        return b'<?xml version="1.0"?><osm version="0.6"/>'

    c = TestClient(
        create_app(
            jobs_dir=roots["jobs"],
            dem_dir=roots["dem"],
            models_dir=roots["models"],
            allow_osm=True,
            osm_fetcher=slow_fetch,
        )
    )
    first: list[int] = []
    t = threading.Thread(
        target=lambda: first.append(
            c.post("/osm", json={"name": "aoi", "bbox": "10,45,10.1,45.1", "layers": ["water"]}).status_code
        )
    )
    t.start()
    try:
        assert started.wait(10)
        second = c.post("/osm", json={"name": "aoi", "bbox": "20,50,20.1,50.1", "layers": ["water"]})
        assert second.status_code == 409 and "busy" in second.json()["detail"]
    finally:
        finish.set()
        t.join(10)
    assert first == [200]


def test_bake_stream_403_when_disabled_but_jobs_readable(client: TestClient, roots: dict[str, Path]) -> None:
    _seed_job(roots["jobs"])
    refused = client.post("/bake/stream", json={"job_id": "seeded", "checkpoint": "c"})
    assert refused.status_code == 403
    assert "ATLAS_ALLOW_BAKE" in refused.json()["detail"]
    # An invalid body still 403s: the guard runs before validation.
    assert client.post("/bake/stream", json={}).status_code == 403
    # Stored-job reads keep working.
    assert client.get("/jobs").status_code == 200
    assert [j["job_id"] for j in client.get("/jobs").json()["jobs"]] == ["seeded"]
    got = client.get("/jobs/seeded")
    assert got.status_code == 200 and got.json()["status"] == "controls"
    assert got.json()["sidecar"]["grid"]["width"] == 128
    preview = client.get("/jobs/seeded/preview/hillshade")
    assert preview.status_code == 200 and preview.headers["content-type"] == "image/png"
    assert client.get("/jobs/seeded/preview/fantasy").status_code == 404
    assert client.get("/jobs/seeded/preview/evil").status_code == 400
    assert client.get("/jobs/seeded/archive").status_code == 404
    assert client.get("/jobs/nope").status_code == 404
    # An id that fails the strict charset is a 400; an encoded slash never even matches a route.
    assert client.get("/jobs/..evil/preview/hillshade").status_code == 400
    assert client.get("/jobs/..%2F..%2Fetc/preview/hillshade").status_code in (400, 404)


def test_allow_bake_from_env_and_kwarg(roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ATLAS_ALLOW_BAKE", "1")
    env_app = TestClient(create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"]))
    assert env_app.get("/health").json()["read_only"] is False
    # explicit kwarg wins over the env; a typo'd value resolves to off
    off = TestClient(create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"], allow_bake=False))
    assert off.get("/health").json()["read_only"] is True
    monkeypatch.setenv("ATLAS_ALLOW_BAKE", "enabled")
    assert (
        TestClient(create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"])).get("/health").json()["read_only"] is True
    )


def test_cross_site_writes_and_rebound_hosts_are_refused(roots: dict[str, Path]) -> None:
    app = TestClient(
        create_app(
            jobs_dir=roots["jobs"],
            dem_dir=roots["dem"],
            cors=True,
            cors_origins=["http://studio.local"],
        )
    )
    body = {"dem": "missing.tif", "bbox": [10.02, 45.01, 10.18, 45.09]}
    # Origin absent: curl and the CLI still write.
    assert app.post("/controls", json=body).status_code == 404
    # A named CORS origin may write.
    assert app.post("/controls", json=body, headers={"Origin": "http://studio.local"}).status_code == 404
    # Any other page is refused, even a simple POST CORS would deliver.
    refused = app.post("/controls", json=body, headers={"Origin": "http://evil.example"})
    assert refused.status_code == 403 and "cross-site" in refused.json()["detail"]
    # Same-host by DNS name is refused unless the host is trusted (DNS rebinding).
    rebound = app.post(
        "/controls",
        json=body,
        headers={"Origin": "http://evil.example", "Host": "evil.example"},
    )
    assert rebound.status_code == 403
    trusted = TestClient(
        create_app(
            jobs_dir=roots["jobs"],
            dem_dir=roots["dem"],
            cors_origins=["http://studio.local"],
            trusted_hosts=["atlas.lan"],
        )
    )
    assert (
        trusted.post(
            "/controls",
            json=body,
            headers={"Origin": "http://atlas.lan", "Host": "atlas.lan"},
        ).status_code
        == 404
    )


def test_403_keeps_cors_headers(roots: dict[str, Path]) -> None:
    app = TestClient(
        create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"], cors=True, cors_origins=["http://studio.local"])
    )
    refused = app.post("/bake/stream", json={}, headers={"Origin": "http://studio.local"})
    assert refused.status_code == 403
    assert refused.headers["access-control-allow-origin"] == "http://studio.local"
    assert refused.headers.get("access-control-allow-credentials") == "true"
    preflight = app.options(
        "/bake/stream", headers={"Origin": "http://studio.local", "Access-Control-Request-Method": "POST"}
    )
    assert preflight.status_code == 200


@pytest.mark.parametrize("configured", [["*"], ["http://studio.local", "*"]])
def test_wildcard_cors_does_not_enable_credentials_or_reflect_origin(
    roots: dict[str, Path], configured: list[str]
) -> None:
    app = TestClient(create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"], cors=True, cors_origins=configured))
    resp = app.get("/jobs", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 200
    assert resp.headers.get("access-control-allow-origin") == "*"
    assert "access-control-allow-credentials" not in resp.headers


def test_controls_path_escape_is_400(client: TestClient, roots: dict[str, Path]) -> None:
    body = {"dem": "../../etc/passwd", "bbox": [10.02, 45.01, 10.18, 45.09]}
    resp = client.post("/controls", json=body)
    assert resp.status_code == 400 and "escapes" in resp.json()["detail"]
    outside = roots["dem"].parent / "outside.tif"
    outside.write_bytes(b"x")
    resp = client.post("/controls", json={**body, "dem": str(outside)})
    assert resp.status_code == 400 and "escapes" in resp.json()["detail"]
    # A name under the root that doesn't exist is a 404, not a traversal error.
    assert client.post("/controls", json={**body, "dem": "missing.tif"}).status_code == 404
    # A land file is held to the same root.
    (roots["dem"] / "dem.tif").write_bytes(b"x")
    for land in ("/etc/hosts", "../outside.tif"):
        resp = client.post("/controls", json={**body, "dem": "dem.tif", "land": land})
        assert resp.status_code == 400 and "escapes" in resp.json()["detail"], land
    # Bad bbox strings are a 400 too, before GDAL is consulted.
    assert client.post("/controls", json={"dem": "dem.tif", "bbox": "1,2,3"}).status_code == 400


def test_doctor_reports_without_gdal_or_engine(client: TestClient) -> None:
    body = client.get("/doctor").json()
    assert set(body) >= {"gdal", "pmtiles", "backend", "bake_allowed", "jobs_dir", "dem_dir"}
    assert body["bake_allowed"] is False
    assert body["backend"]["name"] == "comfyui" and body["backend"]["reachable"] is False


@requires_gdal
def test_full_flow_controls_bake_tiles(roots: dict[str, Path], dem: Path, models_dir: Path) -> None:
    import shutil

    shutil.copy(dem, roots["dem"] / "dem.tif")
    app = TestClient(
        create_app(
            jobs_dir=roots["jobs"],
            dem_dir=roots["dem"],
            models_dir=models_dir,
            allow_bake=True,
            backend_factory=FakeBackend,
        )
    )
    made = app.post(
        "/controls", json={"dem": "dem.tif", "bbox": "10.02,45.01,10.18,45.09", "long_side": 256, "job_id": "flow"}
    )
    assert made.status_code == 200, made.text
    assert made.json()["sidecar"]["grid"]["width"] % 64 == 0
    assert (
        app.post(
            "/controls", json={"dem": "dem.tif", "bbox": [10.02, 45.01, 10.18, 45.09], "job_id": "flow"}
        ).status_code
        == 409
    )

    # Tiles before a bake: nothing aligned to tile yet.
    assert app.post("/tiles", json={"job_id": "flow"}).status_code == 409

    with app.stream(
        "POST",
        "/bake/stream",
        json={"job_id": "flow", "checkpoint": "sd_xl_base_1.0.safetensors", "lora": "fantasy_map.safetensors"},
    ) as resp:
        assert resp.status_code == 200
        frames = [json.loads(line) for line in resp.iter_lines() if line]
    kinds = [f["type"] for f in frames]
    assert kinds[0] == "controls" and kinds[-1] == "done"
    assert kinds.index("generate") < kinds.index("georeference")
    assert app.get("/jobs/flow").json()["status"] == "baked"
    assert app.get("/jobs/flow/preview/fantasy").status_code == 200

    tiled = app.post("/tiles", json={"job_id": "flow"})
    assert tiled.status_code == 200, tiled.text
    record = tiled.json()
    assert record["max_zoom"] == record["native_zoom"] and record["n_tiles"] > 0
    assert app.post("/tiles", json={"job_id": "flow", "max_zoom": record["native_zoom"] + 1}).status_code == 400
    archive = app.get("/jobs/flow/archive")
    assert archive.status_code == 200 and archive.content[:7] == b"PMTiles"
    assert app.get("/jobs/flow").json()["status"] == "tiled"
    # the archive carries the bake payload, so a tileset can be ranked without its job dir
    from pmtiles.reader import MemorySource, Reader

    meta = Reader(MemorySource(archive.content)).metadata()
    assert meta["argus_bake"]["job_id"] == "flow" and "params" in meta["argus_bake"]
    # a preset by name fills the knobs, and a bad one is a 400
    assert (
        app.post(
            "/bake/stream", json={"job_id": "flow", "checkpoint": "sd_xl_base_1.0.safetensors", "preset": "nope"}
        ).status_code
        == 400
    )
    assert app.get("/presets").json()["presets"][0]["name"]


# -- POST /purge (ATLAS_ALLOW_DELETE) ------------------------------------------------------------------

CONFIRM = {"confirm": "purge"}


def _deleting(roots: dict[str, Path], **kwargs) -> TestClient:  # noqa: ANN003
    return TestClient(create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"], allow_delete=True, **kwargs))


def test_purge_403_when_disabled(client: TestClient, roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_job(roots["jobs"])
    assert client.get("/health").json()["delete_allowed"] is False
    for path in ("/purge/seeded", "/purge"):
        refused = client.post(path, json=CONFIRM)
        assert refused.status_code == 403 and "ATLAS_ALLOW_DELETE" in refused.json()["detail"]
    assert (roots["jobs"] / "seeded" / "job.json").is_file()
    monkeypatch.setenv("ATLAS_ALLOW_DELETE", "1")
    env_app = TestClient(create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"]))
    assert env_app.get("/health").json()["delete_allowed"] is True
    # bake and osm stay refused when only deleting is on
    assert env_app.post("/bake/stream", json={}).status_code == 403
    assert env_app.post("/osm", json={}).status_code == 403


def test_purge_one_job(roots: dict[str, Path]) -> None:
    _seed_job(roots["jobs"], "keep")
    _seed_job(roots["jobs"], "drop")
    (roots["jobs"] / "drop" / "fantasy.tif").write_bytes(b"baked")
    c = _deleting(roots)
    for body in (None, {}, {"confirm": "yes"}, {"confirm": "purge", "extra": 1}):
        assert c.post("/purge/drop", json=body).status_code == 400
    assert c.post("/purge/drop", content=b"not json").status_code == 400
    resp = c.post("/purge/drop", json=CONFIRM)
    assert resp.status_code == 200 and resp.json() == {"deleted": ["drop"]}
    assert not (roots["jobs"] / "drop").exists() and (roots["jobs"] / "keep" / "job.json").is_file()
    assert c.post("/purge/drop", json=CONFIRM).status_code == 404
    assert [j["job_id"] for j in c.get("/jobs").json()["jobs"]] == ["keep"]


def test_purge_one_removes_a_broken_job(roots: dict[str, Path]) -> None:
    (roots["jobs"] / "broken").mkdir()
    (roots["jobs"] / "broken" / "job.json").write_text("{not json")
    c = _deleting(roots)
    assert c.post("/purge/broken", json=CONFIRM).status_code == 200
    assert not (roots["jobs"] / "broken").exists()


def test_purge_stays_inside_the_jobs_dir(roots: dict[str, Path], tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "job.json").write_text("{}")
    (roots["jobs"] / "link").symlink_to(outside, target_is_directory=True)
    (roots["jobs"] / "notajob").mkdir()  # no job.json: not a job, never deleted
    c = _deleting(roots)
    # Escaped, so the client does not fold the dots away and the id reaches the handler.
    # (`..%2Foutside` decodes to two segments and never matches the route at all.)
    for bad in ("%2E%2E", "%2E", "..%5Coutside", "..evil", ".hidden"):
        resp = c.post(f"/purge/{bad}", json=CONFIRM)
        assert resp.status_code == 400 and "invalid job id" in resp.json()["detail"], bad
    assert c.post("/purge/link", json=CONFIRM).status_code == 404
    assert c.post("/purge/notajob", json=CONFIRM).status_code == 404
    assert c.post("/purge", json=CONFIRM).json() == {"deleted": [], "skipped": []}
    assert (outside / "job.json").is_file() and (roots["jobs"] / "link").is_symlink()
    assert (roots["jobs"] / "notajob").is_dir()


def test_purge_refuses_a_job_that_is_baking(roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    import argus_atlas.bake

    _seed_job(roots["jobs"], "baking")
    _seed_job(roots["jobs"], "idle")
    started, finish = threading.Event(), threading.Event()

    def slow_bake(*args, **kwargs) -> None:  # noqa: ANN002, ANN003
        started.set()
        assert finish.wait(10)

    monkeypatch.setattr(argus_atlas.bake, "run_bake", slow_bake)
    c = TestClient(
        create_app(
            jobs_dir=roots["jobs"],
            dem_dir=roots["dem"],
            models_dir=roots["models"],
            allow_bake=True,
            allow_delete=True,
            backend_factory=FakeBackend,
        )
    )
    baker = threading.Thread(target=lambda: c.post("/bake/stream", json={"job_id": "baking", "checkpoint": "c"}))
    baker.start()
    try:
        assert started.wait(10)
        refused = c.post("/purge/baking", json=CONFIRM)
        assert refused.status_code == 409 and "busy" in refused.json()["detail"]
        # a second bake of the same job is refused too
        assert c.post("/bake/stream", json={"job_id": "baking", "checkpoint": "c"}).status_code == 409
        assert c.post("/purge", json=CONFIRM).json() == {"deleted": ["idle"], "skipped": ["baking"]}
    finally:
        finish.set()
        baker.join(10)
    assert (roots["jobs"] / "baking" / "job.json").is_file()
    assert c.post("/purge/baking", json=CONFIRM).status_code == 200
    assert not (roots["jobs"] / "baking").exists()


def test_a_client_gone_while_its_bake_is_queued_does_not_leave_the_job_busy(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every worker thread is taken by another bake, so this one is still queued when its client disconnects."""
    import asyncio
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import argus_atlas.bake

    _seed_job(roots["jobs"], "queued")
    monkeypatch.setattr(argus_atlas.bake, "run_bake", lambda *a, **k: None)
    app = create_app(
        jobs_dir=roots["jobs"],
        dem_dir=roots["dem"],
        models_dir=roots["models"],
        allow_bake=True,
        backend_factory=FakeBackend,
    )
    body = json.dumps({"job_id": "queued", "checkpoint": "c"}).encode()
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},  # what uvicorn declares: a disconnect cancels the response
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/bake/stream",
        "raw_path": b"/bake/stream",
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8105),
    }

    async def post(*, hang_up: bool) -> int:
        answered = asyncio.Event()
        statuses: list[int] = []
        sent = False

        async def receive() -> dict:
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await (answered.wait() if hang_up else asyncio.Event().wait())
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            if message["type"] == "http.response.start":
                statuses.append(message["status"])
                answered.set()

        await asyncio.wait_for(app(dict(scope), receive, send), 10)
        return statuses[0]

    async def scenario() -> tuple[int, int]:
        loop = asyncio.get_running_loop()
        pool = ThreadPoolExecutor(max_workers=1)
        loop.set_default_executor(pool)
        free = threading.Event()
        pool.submit(free.wait, 20)
        try:
            abandoned = await post(hang_up=True)
        finally:
            free.set()
        await asyncio.wrap_future(pool.submit(lambda: None))  # queued behind the abandoned bake
        return abandoned, await post(hang_up=False)

    assert asyncio.run(scenario()) == (200, 200)  # a leaked claim answers the second with 409


def test_an_unexpected_bake_failure_ends_the_stream_with_an_error_frame(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import argus_atlas.bake

    _seed_job(roots["jobs"], "crash")

    def crash(*args, **kwargs) -> None:  # noqa: ANN002, ANN003
        raise KeyError("boom")  # not an AtlasError, and no frame emitted

    monkeypatch.setattr(argus_atlas.bake, "run_bake", crash)
    c = TestClient(
        create_app(
            jobs_dir=roots["jobs"],
            dem_dir=roots["dem"],
            models_dir=roots["models"],
            allow_bake=True,
            backend_factory=FakeBackend,
        )
    )
    with c.stream("POST", "/bake/stream", json={"job_id": "crash", "checkpoint": "c"}) as resp:
        assert resp.status_code == 200
        frames = [json.loads(line) for line in resp.iter_lines() if line]
    assert frames[-1]["type"] == "error" and "KeyError" in frames[-1]["message"]
    # the claim was released: another bake of the job is not refused as busy
    with c.stream("POST", "/bake/stream", json={"job_id": "crash", "checkpoint": "c"}) as resp:
        assert resp.status_code == 200


def test_controls_rechecks_the_id_once_claimed(roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    import argus_atlas.controls
    from argus_atlas import gdal_ops

    _seed_job(roots["jobs"], "taken")
    (roots["dem"] / "dem.tif").write_bytes(b"x")
    real_exists = JobStore.exists
    checks: list[str] = []

    def exists(self: JobStore, job_id: str) -> bool:  # the first check ran before the other request wrote job.json
        checks.append(job_id)
        return False if len(checks) == 1 else real_exists(self, job_id)

    built: list[str] = []
    monkeypatch.setattr(JobStore, "exists", exists)
    monkeypatch.setattr(gdal_ops, "require_gdal", lambda: None)
    monkeypatch.setattr(argus_atlas.controls, "build_controls", lambda *a, **k: built.append("over it"))
    c = TestClient(create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"], models_dir=roots["models"]))
    resp = c.post("/controls", json={"dem": "dem.tif", "bbox": "10,45,10.1,45.05", "job_id": "taken"})
    assert resp.status_code == 409 and "already exists" in resp.json()["detail"]
    assert built == []


def _purge_on_first_load(monkeypatch: pytest.MonkeyPatch, c: TestClient) -> list[int]:
    """Patch JobStore.load so a purge of the job runs right after its first read."""
    import threading

    real_load = JobStore.load
    purges: list[int] = []
    started = threading.Event()  # set before the purge runs, so a load inside it cannot start another

    def load(self: JobStore, job_id: str) -> JobSidecar:
        sidecar = real_load(self, job_id)
        if not started.is_set():
            started.set()
            t = threading.Thread(target=lambda: purges.append(c.post(f"/purge/{job_id}", json=CONFIRM).status_code))
            t.start()
            t.join(10)
            assert not t.is_alive(), "the purge did not finish: the interleaving was not exercised"
        return sidecar

    monkeypatch.setattr(JobStore, "load", load)
    return purges


def test_bake_never_runs_on_a_job_purged_before_its_claim(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import argus_atlas.bake

    _seed_job(roots["jobs"], "gone")
    baked: list[str] = []
    monkeypatch.setattr(argus_atlas.bake, "run_bake", lambda *a, **k: baked.append("ran"))
    c = TestClient(
        create_app(
            jobs_dir=roots["jobs"],
            dem_dir=roots["dem"],
            models_dir=roots["models"],
            allow_bake=True,
            allow_delete=True,
            backend_factory=FakeBackend,
        )
    )
    purges = _purge_on_first_load(monkeypatch, c)
    resp = c.post("/bake/stream", json={"job_id": "gone", "checkpoint": "c"})
    assert purges == [200] and resp.status_code == 404 and baked == []
    assert not (roots["jobs"] / "gone").exists()
    assert c.post("/bake/stream", json={"job_id": "gone", "checkpoint": "c"}).status_code == 404  # claim released


def test_tiles_reads_the_job_only_once_claimed(roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    _seed_job(roots["jobs"], "kept")
    c = _deleting(roots)
    purges = _purge_on_first_load(monkeypatch, c)
    assert c.post("/tiles", json={"job_id": "kept"}).status_code == 409  # not baked
    assert purges == [409] and (roots["jobs"] / "kept" / "job.json").is_file()


def _digest() -> str:
    return "ab" * 32


def test_labels_route_serves_the_file_inside_the_job(client: TestClient, roots: dict[str, Path]) -> None:
    """A labels file that stays in the job directory is the one the viewer route returns."""
    sidecar = _seed_job(roots["jobs"])
    job_dir = roots["jobs"] / sidecar.job_id
    body = '{"type":"FeatureCollection","features":[]}\n'
    (job_dir / "labels.geojson").write_text(body)
    sidecar.labels = LabelsRecord(
        source=FileRef(path="/data/places.geojson", sha256=_digest()),
        scheme="osm",
        zoom=11,
        cutoff="city",
        count=0,
        file=FileRef(path="labels.geojson", sha256=_digest()),
        completed_at="2026-10-17T00:00:00+00:00",
    )
    JobStore(roots["jobs"]).save(sidecar)
    resp = client.get("/jobs/seeded/labels")
    assert resp.status_code == 200 and resp.text == body


def test_artifact_routes_do_not_follow_a_symlink_out_of_the_job(client: TestClient, roots: dict[str, Path]) -> None:
    """GET /jobs/{id}/labels (and the preview and archive routes) read JobStore paths.

    A job.json can name labels.geojson, and that name can be a symlink to a file outside the job
    directory. The route must not return that file.
    """
    sidecar = _seed_job(roots["jobs"])
    job_dir = roots["jobs"] / sidecar.job_id
    secret = roots["jobs"].parent / "outside.txt"
    secret.write_text("OUTSIDE")
    for name in ("hillshade.png", "labels.geojson", "fantasy.pmtiles"):
        path = job_dir / name
        path.unlink(missing_ok=True)
        path.symlink_to(secret)
    sidecar.labels = LabelsRecord(
        source=FileRef(path="/data/places.geojson", sha256=_digest()),
        scheme="osm",
        zoom=11,
        cutoff="city",
        count=1,
        file=FileRef(path="labels.geojson", sha256=_digest()),
        completed_at="2026-10-17T00:00:00+00:00",
    )
    sidecar.tiles = TilesRecord(
        archive=FileRef(path="fantasy.pmtiles", sha256=_digest()),
        min_zoom=9,
        max_zoom=11,
        native_zoom=11,
        n_tiles=1,
        tiler="gdal2tiles.py",
        packer="pmtiles",
        completed_at="2026-10-17T00:00:00+00:00",
    )
    JobStore(roots["jobs"]).save(sidecar)
    for url in ("/jobs/seeded/labels", "/jobs/seeded/preview/hillshade", "/jobs/seeded/archive"):
        resp = client.get(url)
        assert resp.status_code == 404, url
        assert "OUTSIDE" not in resp.text
    assert secret.read_text() == "OUTSIDE"


_READS = ("/health", "/doctor", "/presets", "/inputs", "/jobs", "/jobs/x", "/jobs/x/archive", "/openapi.json")


def test_a_rebound_host_reads_nothing(roots: dict[str, Path]) -> None:
    """A page on a DNS name rebound to atlas carries that name as Host: every read is refused, not only writes."""
    app = create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"], cors=True, trusted_hosts=["listed.example"])
    client = TestClient(app)
    for host in ("evil.example:8105", "atlas.evil.example", ""):
        for path in _READS:
            resp = client.get(path, headers={"Host": host, "Origin": "http://localhost:3000"})
            assert (resp.status_code, resp.json()) == (403, {"detail": "untrusted Host"}), (host, path)
            # CORS stays outermost, so a UI can read why it was refused.
            assert resp.headers["access-control-allow-origin"] == "http://localhost:3000"
    for host in ("127.0.0.1:1", "[::1]:1", "localhost", "atlas", "argus-atlas:1", "listed.example"):
        assert client.get("/health", headers={"Host": host}).status_code == 200, host


def test_its_own_name_is_trusted_for_reads_only(roots: dict[str, Path]) -> None:
    client = TestClient(create_app(jobs_dir=roots["jobs"], dem_dir=roots["dem"]))
    headers = {"Host": "atlas:8105", "Origin": "http://atlas:8105"}
    refused = client.post("/controls", json={"dem": "x.tif", "bbox": [10, 45, 10.1, 45.1]}, headers=headers)
    assert refused.status_code == 403 and "cross-site" in refused.json()["detail"]
