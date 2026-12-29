from __future__ import annotations

import io
import json
import subprocess
import urllib.error
from pathlib import Path

import pytest
from typer.testing import CliRunner

from argus_atlas import dem
from argus_atlas.cli import app
from argus_atlas.gdal_ops import gdalinfo_json
from argus_atlas.hashing import sha256_file
from argus_atlas.models import AtlasError, BBox
from tests.conftest import requires_gdal

runner = CliRunner()

# The stand-in for one GLO-30 COG: 100x100 cells of 0.01° over N45 E010, with the half-pixel
# shift the real tiles carry (their lattice starts half a cell west and north of the degree line).
CELL = 0.01
KEY = dem.tile_key(45, 10)


@pytest.fixture(scope="module")
def mirror(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A local dir laid out like the bucket: <key>/<key>.tif, with N45 E010 only."""
    from tests.conftest import _skip_without_gdal

    _skip_without_gdal()
    root = tmp_path_factory.mktemp("glo30")
    n = 100
    lines = [f"ncols {n}", f"nrows {n}", f"xllcorner {10 - CELL / 2}", f"yllcorner {45 - CELL / 2}", f"cellsize {CELL}"]
    lines += [" ".join(f"{100 + 3 * c + 2 * r}" for c in range(n)) for r in range(n)]
    asc = root / "tile.asc"
    asc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / KEY).mkdir()
    subprocess.run(
        [
            "gdal_translate",
            "-q",
            "-ot",
            "Float32",
            "-a_srs",
            "EPSG:4326",
            "-of",
            "COG",
            str(asc),
            str(root / KEY / f"{KEY}.tif"),
        ],
        check=True,
        capture_output=True,
    )
    return root


def _value(path: Path, lon: float, lat: float) -> float:
    proc = subprocess.run(
        ["gdallocationinfo", "-valonly", "-wgs84", str(path), str(lon), str(lat)],
        check=True,
        capture_output=True,
        text=True,
    )
    return float(proc.stdout.strip())


def test_tile_keys_and_cover() -> None:
    assert dem.tile_key(45, 10) == "Copernicus_DSM_COG_10_N45_00_E010_00_DEM"
    assert dem.tile_key(-34, -1) == "Copernicus_DSM_COG_10_S34_00_W001_00_DEM"
    # north to south, west to east; an edge on the degree line does not pull in the next tile
    keys = dem.tiles_for(BBox(west=-0.5, south=44.5, east=1.0, north=46.0))
    assert keys == [dem.tile_key(45, -1), dem.tile_key(45, 0), dem.tile_key(44, -1), dem.tile_key(44, 0)]
    assert dem.tile_location("https://x.test/", KEY) == f"/vsicurl/https://x.test/{KEY}/{KEY}.tif"
    assert dem.tile_location("/m", KEY) == f"/m/{KEY}/{KEY}.tif"


def test_snap_inward_stays_inside() -> None:
    bbox = BBox(west=10.2, south=45.3, east=10.6, north=45.7)
    xmin, ymin, xmax, ymax = dem.snap_inward(bbox, (9.995, 46.005), (CELL, CELL))
    assert (xmin, ymin, xmax, ymax) == pytest.approx((10.205, 45.305, 10.595, 45.695))
    with pytest.raises(AtlasError, match="smaller than one DEM pixel"):
        dem.snap_inward(BBox(west=10.201, south=45.3, east=10.204, north=45.7), (9.995, 46.005), (CELL, CELL))


def test_snap_outward_contains_the_bbox() -> None:
    bbox = BBox(west=10.2, south=45.3, east=10.6, north=45.7)
    assert dem.snap_outward(bbox, (9.995, 46.005), (CELL, CELL)) == pytest.approx((10.195, 45.295, 10.605, 45.705))
    # an edge already on the lattice stays put
    on = BBox(west=10.205, south=45.305, east=10.595, north=45.695)
    assert dem.snap_outward(on, (9.995, 46.005), (CELL, CELL)) == pytest.approx((10.205, 45.305, 10.595, 45.695))


def test_refuses_too_many_tiles_and_a_wrong_suffix(tmp_path: Path) -> None:
    with pytest.raises(AtlasError, match="touches 25 DEM tiles"):
        dem.fetch_dem(BBox(west=0, south=40, east=5, north=45), tmp_path / "d.tif", source=str(tmp_path))
    with pytest.raises(AtlasError, match="cap is 30"):
        dem.fetch_dem(BBox(west=0, south=40, east=6, north=46), tmp_path / "d.tif", source=str(tmp_path), max_tiles=30)
    with pytest.raises(AtlasError, match="must end in .tif"):
        dem.fetch_dem(BBox(west=0, south=40, east=0.5, north=40.5), tmp_path / "d.png", source=str(tmp_path))


def test_tile_exists_over_http(monkeypatch: pytest.MonkeyPatch) -> None:
    def answer(code: int | None):
        def open_(req, timeout):  # noqa: ANN001, ANN202
            assert req.get_method() == "HEAD" and req.full_url.endswith(f"{KEY}/{KEY}.tif")
            if code is None:
                return io.BytesIO(b"")
            raise urllib.error.HTTPError(req.full_url, code, "x", {}, None)  # type: ignore[arg-type]

        return open_

    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    monkeypatch.setattr(dem._OPENER, "open", answer(None))
    assert dem.tile_exists("https://bucket.test", KEY)
    monkeypatch.setattr(dem._OPENER, "open", answer(404))
    assert not dem.tile_exists("https://bucket.test", KEY)
    monkeypatch.setattr(dem._OPENER, "open", answer(503))
    with pytest.raises(dem.DemSourceError, match="HTTP 503"):
        dem.tile_exists("https://bucket.test", KEY)


@pytest.mark.parametrize(
    ("answers", "exists", "asked"),
    [
        ([405, 206], True, ["HEAD", "GET"]),
        ([501, 404], False, ["HEAD", "GET"]),
        ([503, 200], True, ["HEAD", "HEAD"]),
        ([429, 405, 503, 206], True, ["HEAD", "HEAD", "GET", "GET"]),
        ([405, 405], "HTTP 405", ["HEAD", "GET"]),
        ([503] * 9, "HTTP 503", ["HEAD"] * 3),
        ([400], "HTTP 400", ["HEAD"]),
    ],
)
def test_tile_exists_outlasts_a_source_without_head_and_a_transient_error(
    monkeypatch: pytest.MonkeyPatch, answers: list[int], exists: bool | str, asked: list[str]
) -> None:
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    monkeypatch.setattr("time.sleep", lambda _seconds: None)
    left, seen = list(answers), []

    class Mirror(BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:  # noqa: N802
            seen.append(self.command)
            self.send_response(left.pop(0))
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_GET = do_HEAD  # noqa: N815

        def log_message(self, format: str, *args: object) -> None:  # noqa: A003
            return

    server = HTTPServer(("127.0.0.1", 0), Mirror)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    try:
        source = f"http://127.0.0.1:{server.server_address[1]}"
        if isinstance(exists, str):
            with pytest.raises(dem.DemSourceError, match=exists):
                dem.tile_exists(source, KEY, timeout=2)
        else:
            assert dem.tile_exists(source, KEY, timeout=2) is exists
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert seen == asked


@pytest.mark.parametrize(
    ("scheme", "refusal"),
    # urllib's redirect handler refuses file: itself. It does pass ftp: on, and the opener has no handler for it.
    [("file", "answered HTTP 302"), ("ftp", "unknown url type: ftp")],
)
def test_tile_exists_refuses_a_redirect_off_http(scheme: str, refusal: str) -> None:
    """A DEM source that 302s to file: or ftp: must not be followed."""
    import socket
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread

    class Redirect(BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:  # noqa: N802
            self.send_response(302)
            self.send_header("Location", location)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A003
            return

    # A live listener, so a followed ftp: redirect would connect instead of failing for want of a server.
    ftp = socket.create_server(("127.0.0.1", 0))
    ftp.setblocking(False)
    location = {"file": "file:///etc/passwd", "ftp": f"ftp://127.0.0.1:{ftp.getsockname()[1]}/x"}[scheme]
    server = HTTPServer(("127.0.0.1", 0), Redirect)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        source = f"http://127.0.0.1:{server.server_address[1]}"
        with pytest.raises(dem.DemSourceError, match=refusal):
            dem.tile_exists(source, KEY, timeout=2)
        with pytest.raises(BlockingIOError):  # nothing ever connected
            ftp.accept()
    finally:
        ftp.close()
        server.shutdown()
        thread.join(timeout=2)


@requires_gdal
def test_fetch_dem_clips_inside_the_bbox_without_resampling(mirror: Path, tmp_path: Path) -> None:
    bbox = BBox(west=10.2, south=45.3, east=10.6, north=45.7)
    out = tmp_path / "dem.tif"
    manifest = dem.fetch_dem(bbox, out, source=str(mirror))
    info = gdalinfo_json(out)
    ulx, rx, _, uly, _, ry = info["geoTransform"]
    w, h = info["size"]
    assert (rx, -ry) == pytest.approx((CELL, CELL))
    assert bbox.west <= ulx and ulx + w * rx <= bbox.east and bbox.south <= uly + h * ry and uly <= bbox.north
    assert (w, h) == (39, 39)
    # the same value at the same ground as the tile: nothing was resampled
    assert _value(out, 10.40, 45.50) == _value(mirror / KEY / f"{KEY}.tif", 10.40, 45.50)
    assert manifest["tiles"] == [KEY] and manifest["missing"] == [] and manifest["filled"] is None
    assert manifest["output"]["sha256"] == sha256_file(out)
    assert json.loads(out.with_suffix(".json").read_text()) == manifest

    from argus_atlas.controls import build_controls

    sidecar = build_controls(
        out, BBox(west=10.25, south=45.35, east=10.55, north=45.65), tmp_path / "job", long_side=256
    )
    assert sidecar.dem.sha256 == sha256_file(out)


@requires_gdal
def test_fetch_dem_names_the_missing_tile(mirror: Path, tmp_path: Path) -> None:
    with pytest.raises(AtlasError, match=dem.tile_key(45, 12)) as exc:
        dem.fetch_dem(BBox(west=12.1, south=45.1, east=12.4, north=45.4), tmp_path / "d.tif", source=str(mirror))
    assert "--allow-missing" not in str(exc.value)  # nothing there at all: filling would write only sea
    assert not (tmp_path / "d.tif").exists()

    across = BBox(west=10.8, south=45.2, east=11.3, north=45.5)
    with pytest.raises(AtlasError, match=f"{dem.tile_key(45, 11)}.*--allow-missing"):
        dem.fetch_dem(across, tmp_path / "d.tif", source=str(mirror))
    manifest = dem.fetch_dem(across, tmp_path / "d.tif", source=str(mirror), allow_missing=True)
    assert manifest["tiles"] == [KEY] and manifest["missing"] == [dem.tile_key(45, 11)] and manifest["filled"] == 0
    assert _value(tmp_path / "d.tif", 11.2, 45.3) == 0.0


@requires_gdal
def test_cover_snaps_outward_and_fetches_the_tile_half_a_pixel_away(mirror: Path, tmp_path: Path) -> None:
    bbox = BBox(west=10.2, south=45.3, east=10.6, north=45.7)
    out = tmp_path / "cover.tif"
    manifest = dem.fetch_dem(bbox, out, source=str(mirror), cover=True)
    ulx, rx, _, uly, _, ry = gdalinfo_json(out)["geoTransform"]
    w, h = gdalinfo_json(out)["size"]
    assert ulx <= bbox.west and bbox.east <= ulx + w * rx and uly + h * ry <= bbox.south and bbox.north <= uly
    assert (w, h) == (41, 41) and manifest["snap"] == "outward"
    assert _value(out, 10.40, 45.50) == _value(mirror / KEY / f"{KEY}.tif", 10.40, 45.50)

    # E011's lattice starts half a pixel west of 11°: covering an edge on the degree line needs it
    edge = BBox(west=10.8, south=45.2, east=11.0, north=45.5)
    with pytest.raises(AtlasError, match=dem.tile_key(45, 11)):
        dem.fetch_dem(edge, tmp_path / "edge.tif", source=str(mirror), cover=True)
    filled = dem.fetch_dem(edge, tmp_path / "edge.tif", source=str(mirror), cover=True, allow_missing=True)
    assert filled["missing"] == [dem.tile_key(45, 11)]
    assert dem.fetch_dem(edge, tmp_path / "in.tif", source=str(mirror))["missing"] == []  # inward: E010 alone


@requires_gdal
def test_a_chunk_canvas_is_covered(mirror: Path, tmp_path: Path) -> None:
    from argus_atlas.chunks import canvas_bbox, chunk_grids
    from argus_atlas.mercator import bbox_to_mercator

    tile, size, margin = (10, 541, 367), 512, 64  # lon 10.20..10.55, lat 45.09..45.34
    canvas, _ = chunk_grids(*tile, size=size, margin=margin)
    out = tmp_path / "chunk.tif"
    result = runner.invoke(
        app,
        ["dem", "--tile", "10/541/367", "--size", str(size), "--margin", str(margin)]
        + ["--out", str(out), "--source", str(mirror)],
    )
    assert result.exit_code == 0, result.output
    info = gdalinfo_json(out)
    ulx, rx, _, uly, _, ry = info["geoTransform"]
    w, h = info["size"]
    xmin, ymin, xmax, ymax = bbox_to_mercator(BBox(west=ulx, south=uly + h * ry, east=ulx + w * rx, north=uly))
    cxmin, cymin, cxmax, cymax = canvas.bounds
    assert xmin <= cxmin and cxmax <= xmax and ymin <= cymin and cymax <= ymax
    assert canvas_bbox(*tile, size=size, margin=margin).west >= ulx


@requires_gdal
def test_cli_dem(mirror: Path, tmp_path: Path) -> None:
    out = tmp_path / "dem.tif"
    result = runner.invoke(app, ["dem", "--bbox", "10.2,45.3,10.6,45.7", "--out", str(out), "--source", str(mirror)])
    assert result.exit_code == 0, result.output
    assert KEY in result.output and "Copernicus WorldDEM-30" in result.output and out.is_file()
    missing = runner.invoke(app, ["dem", "--bbox", "12.1,45.1,12.4,45.4", "--out", str(out), "--source", str(mirror)])
    assert missing.exit_code == 2 and dem.tile_key(45, 12) in missing.output
    both = runner.invoke(app, ["dem", "--bbox", "10.2,45.3,10.6,45.7", "--tile", "10/541/367", "--out", str(out)])
    assert both.exit_code == 2 and "exactly one of --bbox or --tile" in both.output
    stray = runner.invoke(app, ["dem", "--bbox", "10.2,45.3,10.6,45.7", "--size", "512", "--out", str(out)])
    assert stray.exit_code == 2 and "only apply to --tile" in stray.output


def test_cover_tiles_clamp_past_the_mercator_cap() -> None:
    # dem --tile z/x/0: the canvas stops at the Web Mercator cap and the outward snap goes past it,
    # where BBox would refuse the window; the tile keys are still those of the real tiles.
    assert dem._tile_keys(10.15, 85.0168, 10.59, 85.05125) == [dem.tile_key(85, 10)]
    assert dem._tile_keys(-180.0001, -0.0001, -179.5, 0.5) == [dem.tile_key(0, -180), dem.tile_key(-1, -180)]


def test_server_has_no_dem_route() -> None:
    from argus_atlas.server import create_app

    paths = {getattr(r, "path", "") for r in create_app().routes}
    assert not any("dem" in p for p in paths), paths


def test_failed_dem_refetch_keeps_previous_raster_and_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed or killed gdalwarp must not leave a partial DEM, or another bbox, under the previous dem.json.

    block_dem reuses dem.tif while that manifest's box contains the request, so an in-place
    ``-overwrite`` that dies before dem.json is rewritten would serve the wrong raster next time.
    """
    from argus_atlas import blocks
    from argus_atlas.models import GdalCommand

    box_a = BBox(west=10.0, south=45.0, east=10.5, north=45.5)
    box_b = BBox(west=20.0, south=50.0, east=20.5, north=50.5)
    sub_a = BBox(west=10.1, south=45.1, east=10.4, north=45.4)
    source = tmp_path / "mirror"
    for lat, lon in ((45, 10), (50, 20)):
        key = dem.tile_key(lat, lon)
        tile = source / key
        tile.mkdir(parents=True)
        (tile / f"{key}.tif").write_bytes(b"cog")

    monkeypatch.setattr(dem.gdal_ops, "require_gdal", lambda: None)
    monkeypatch.setattr(dem, "_lattice", lambda _location: ((0.0, 1.0), (0.01, 0.01)))
    seen: list[Path] = []
    executed_argvs: list[list[str]] = []

    def run_for(tag: str, *, fail: bool = False):  # noqa: ANN202
        def fake_run(argv: list[str]) -> GdalCommand:
            dst = Path(argv[-1])
            seen.append(dst)
            executed_argvs.append([str(arg) for arg in argv])
            # What ``gdalwarp -overwrite`` does to its destination before it fails or is killed.
            dst.write_bytes(b"PARTIAL-" + tag.encode())
            if fail:
                raise dem.gdal_ops.GdalError("gdalwarp timed out")
            dst.write_bytes(b"COMPLETE-" + tag.encode())
            return GdalCommand(tool=str(argv[0]), argv=[str(arg) for arg in argv])

        return fake_run

    inputs = tmp_path / "inputs"
    monkeypatch.setattr(dem.gdal_ops, "run", run_for("A"))
    out = blocks.block_dem(box_a, inputs, source=str(source))
    assert out == inputs / "dem.tif"
    assert out.read_bytes() == b"COMPLETE-A"
    manifest_a = json.loads((inputs / "dem.json").read_text(encoding="utf-8"))
    assert manifest_a["bbox"] == box_a.as_text()
    assert manifest_a["output"]["sha256"] == sha256_file(out)
    # The warp writes to a temporary stage path, and dem.json intentionally rewrites only that
    # destination arg to the published dem.tif so provenance does not point at a deleted temp dir.
    assert seen[-1] != out  # the warp itself must not truncate the published raster
    expected_argv = [str(out) if arg == str(seen[-1]) else arg for arg in executed_argvs[-1]]
    assert manifest_a["commands"][0]["argv"] == expected_argv
    assert not any(".dem-stage-" in arg for arg in manifest_a["commands"][0]["argv"])

    monkeypatch.setattr(dem.gdal_ops, "run", run_for("B", fail=True))
    with pytest.raises(dem.gdal_ops.GdalError, match="gdalwarp timed out"):
        blocks.block_dem(box_b, inputs, source=str(source))

    # The partial write landed only in the stage dir, which is gone; A's pair is untouched.
    assert seen[-1] != out and not seen[-1].exists()
    assert list(inputs.glob(".dem-stage-*")) == []
    assert out.read_bytes() == b"COMPLETE-A"
    assert json.loads((inputs / "dem.json").read_text(encoding="utf-8")) == manifest_a

    # A later block inside A reuses that raster, not a partial file or box B.
    monkeypatch.setattr(dem.gdal_ops, "run", run_for("SHOULD-NOT-RUN", fail=True))
    reused = blocks.block_dem(sub_a, inputs, source=str(source))
    assert reused == out and reused.read_bytes() == b"COMPLETE-A"

    # A dem.tif whose bytes no longer match the manifest is not reused for a box the manifest covers.
    out.write_bytes(b"COMPLETE-B")
    monkeypatch.setattr(dem.gdal_ops, "run", run_for("A-refetched"))
    refetched = blocks.block_dem(sub_a, inputs, source=str(source))
    assert refetched.read_bytes() == b"COMPLETE-A-refetched"
    assert json.loads((inputs / "dem.json").read_text(encoding="utf-8"))["output"]["sha256"] == sha256_file(refetched)
