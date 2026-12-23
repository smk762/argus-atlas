from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from argus_atlas import gdal_ops
from argus_atlas.backends.base import BackendError
from argus_atlas.bake import run_bake
from argus_atlas.chunk_pipeline import run_chunk
from argus_atlas.chunks import (
    CHUNK_TIF,
    RESIDUAL_LIMIT,
    TONE_LIMIT,
    chunk_bbox,
    chunk_grids,
    chunk_job_id,
    find_neighbours,
    neighbour_tiles,
    parse_tile,
    validate_seams,
)
from argus_atlas.georef import AlignmentError
from argus_atlas.hashing import sha256_file
from argus_atlas.jobs import copy_job, load_sidecar, save_sidecar
from argus_atlas.mercator import mercator_to_bbox, resolution_at_zoom, tile_bounds
from argus_atlas.metadata import read_png_payload
from argus_atlas.models import AtlasError, BakeParams, ChunkRecord, GdalCommand, Recipe
from argus_atlas.recipes import recipe_params, recipe_record
from argus_atlas.tiles import NotTileableError, TilesError, tile_job
from tests.conftest import requires_gdal
from tests.fakebackend import FakeBackend

# Three z14 tiles well inside the synthetic DEM (lon 10..10.2, lat 45..45.1): B east of A, C south-east of A.
A, B, C = "14/8650/5890", "14/8651/5890", "14/8651/5891"
SIZE, MARGIN = 256, 32
RECIPE = recipe_record(Recipe(name="antique", preset="antique", checkpoint="sd_xl_base_1.0.safetensors"))
# A bake of a chunk job that does not come from its recipe (`bake`, POST /bake/stream).
OTHER = BakeParams(checkpoint="sd_xl_base_1.0.safetensors", seed=7, preset="cyberpunk")


def test_parse_tile() -> None:
    assert parse_tile("14/8650/5890") == (14, 8650, 5890)
    for bad in ("14/8650", "a/b/c", "14/-1/2", "2/4/0", "1/0/2", "1/²/0", "15/0/0", "99999999999/0/0"):
        with pytest.raises(AtlasError):
            parse_tile(bad)


def test_edge_chunks_have_a_valid_archive_bbox() -> None:
    # The first and last XYZ columns sit on the antimeridian: float noise must not push the bounds past ±180.
    for tile in ("0/0/0", "2/0/0", "14/0/8191", "14/16383/8953"):
        _, inner = chunk_grids(*parse_tile(tile), size=SIZE, margin=MARGIN)
        bbox = mercator_to_bbox(*inner.bounds)
        assert -180.0 <= bbox.west < bbox.east <= 180.0


def test_unreadable_job_dirs_are_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "someone-elses-job").mkdir()

    def denied(job_dir: Path) -> None:
        raise PermissionError(13, "Permission denied", str(job_dir / "job.json"))

    monkeypatch.setattr("argus_atlas.chunks.load_sidecar", denied)
    _, inner = chunk_grids(*parse_tile(A), size=SIZE, margin=MARGIN)
    probe = ChunkRecord(z=14, x=8650, y=5890, size=SIZE, margin=MARGIN, inner=inner)
    assert find_neighbours(tmp_path, "antique", probe) == []


def test_chunk_grids_sit_on_the_tile_lattice() -> None:
    canvas, inner = chunk_grids(14, 8650, 5890, size=SIZE, margin=MARGIN)
    xmin, ymin, xmax, ymax = tile_bounds(14, 8650, 5890)
    assert inner.bounds == pytest.approx((xmin, ymin, xmax, ymax), abs=1e-6)
    assert (inner.width, inner.height) == (SIZE, SIZE)
    assert (canvas.width, canvas.height) == (SIZE + 2 * MARGIN, SIZE + 2 * MARGIN)
    assert canvas.resolution == pytest.approx(resolution_at_zoom(14))
    assert canvas.ulx == pytest.approx(xmin - MARGIN * canvas.resolution)
    # 1024 px at zoom 10 is native zoom 12: four tiles across, each exactly a pixel lattice tile
    _, big = chunk_grids(10, 900, 600, size=1024, margin=128)
    assert big.resolution == pytest.approx(resolution_at_zoom(12))


@pytest.mark.parametrize(
    ("z", "size", "margin", "match"),
    [
        (10, 768, 0, "one of"),
        (10, 1024, 48, "multiple of 32"),
        (10, 1024, 288, "over 1536"),
        (13, 1024, 128, "finer than 14"),
    ],
)
def test_chunk_validation(z: int, size: int, margin: int, match: str) -> None:
    with pytest.raises(AtlasError, match=match):
        chunk_grids(z, 0, 0, size=size, margin=margin)


def test_neighbours_and_ids() -> None:
    assert len(neighbour_tiles(14, 8650, 5890)) == 8
    assert sorted(neighbour_tiles(1, 0, 0)) == [(1, 0, 1), (1, 1, 0), (1, 1, 1)]
    assert chunk_job_id("antique", 14, 8650, 5890) == "antique-14-8650-5890"
    top = chunk_bbox(0, 0, 0)
    assert top.north <= 85.05112878 and top.west == pytest.approx(-180)


def _stats(path: Path) -> list[dict]:
    out = subprocess.run(["gdalinfo", "-json", "-stats", str(path)], capture_output=True, text=True, check=True)
    for aux in path.parent.glob(path.name + ".aux.xml"):
        aux.unlink()
    return json.loads(out.stdout)["bands"]


def _chunk(dem: Path, root: Path, tile: str, models_dir: Path, **kwargs):  # noqa: ANN202
    z, x, y = parse_tile(tile)
    return run_chunk(
        dem,
        tile,
        kwargs.pop("recipe", RECIPE),
        root / chunk_job_id("antique", z, x, y),
        backend=FakeBackend(),
        models_root=models_dir,
        size=SIZE,
        margin=MARGIN,
        **kwargs,
    )


@requires_gdal
def test_controls_only_first_chunk_paints_everything(dem: Path, tmp_path: Path) -> None:
    job_dir = tmp_path / "antique-14-8650-5890"
    sidecar = run_chunk(dem, A, RECIPE, job_dir, size=SIZE, margin=MARGIN, controls_only=True)
    assert sidecar.chunk is not None and sidecar.chunk.tile == A and sidecar.chunk.neighbours == []
    assert {"hillshade", "slope", "seam_init", "seam_mask"} <= set(sidecar.controls)
    assert (sidecar.grid.width, sidecar.grid.height) == (SIZE + 2 * MARGIN, SIZE + 2 * MARGIN)
    assert sidecar.zoom_range == (14, 14) and sidecar.native_zoom == 14
    assert sidecar.recipe == RECIPE and sidecar.bake is None
    assert {"controls", "seams"} <= set(sidecar.timings)
    mask = _stats(job_dir / "seam_mask.png")
    assert mask[0]["minimum"] == 255 and mask[0]["maximum"] == 255, "no neighbours: paint the whole canvas"
    assert len(_stats(job_dir / "seam_init.png")) == 3, "the init image is RGB even from a grey hillshade"


@requires_gdal
def test_chunk_bakes_crops_and_tiles_inside_the_tile(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    sidecar = _chunk(dem, tmp_path, A, models_dir)
    job_dir = tmp_path / sidecar.job_id
    assert sidecar.status == "tiled"
    assert sidecar.chunk is not None and sidecar.chunk.image is not None and sidecar.chunk.image.path == CHUNK_TIF
    assert sidecar.bake is not None and sidecar.bake.params.recipe == "antique"
    info = json.loads(
        subprocess.run(["gdalinfo", "-json", str(job_dir / CHUNK_TIF)], capture_output=True, text=True).stdout
    )
    assert info["size"] == [SIZE, SIZE]
    assert sidecar.tiles is not None and (sidecar.tiles.min_zoom, sidecar.tiles.max_zoom) == (14, 14)
    assert sidecar.tiles.n_tiles == 1, "a 256 px chunk at its native zoom is exactly its own tile"
    assert {"controls", "seams", "verify", "generate", "georeference", "crop", "tiles"} <= set(sidecar.timings)
    assert all(v >= 0 for v in sidecar.timings.values())
    assert any(c.argv[:1] == ["gdal_translate"] and "-srcwin" in c.argv for c in sidecar.commands)


@requires_gdal
def test_neighbours_are_pasted_into_the_margin(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    _chunk(dem, tmp_path, A, models_dir)
    b = _chunk(dem, tmp_path, B, models_dir, mask_feather=0)  # hard mask: exact pixel counts
    assert b.chunk is not None and [n.tile for n in b.chunk.neighbours] == [A]
    # A is west of B: the kept strip is the margin's width and the tile's height
    side = SIZE + 2 * MARGIN
    mask = _stats(tmp_path / b.job_id / "seam_mask.png")[0]
    assert mask["mean"] == pytest.approx(255 * (1 - MARGIN * SIZE / side**2), abs=0.01)

    c = _chunk(dem, tmp_path, C, models_dir, mask_feather=0)
    assert c.chunk is not None and [n.tile for n in c.chunk.neighbours] == [A, B]
    kept = MARGIN * MARGIN + MARGIN * SIZE  # A touches C's corner, B its top edge
    mask = _stats(tmp_path / c.job_id / "seam_mask.png")[0]
    assert mask["mean"] == pytest.approx(255 * (1 - kept / side**2), abs=0.01)


@requires_gdal
def test_seam_init_carries_the_neighbours_pixels(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    a = _chunk(dem, tmp_path, A, models_dir)
    b = run_chunk(dem, B, RECIPE, tmp_path / "antique-14-8651-5890", size=SIZE, margin=MARGIN, controls_only=True)
    # The pixel just west of B's tile edge is A's easternmost column.
    canvas = b.grid
    xmin, _, _, ymax = tile_bounds(*parse_tile(B))
    px, py = MARGIN - 1, MARGIN + SIZE // 2
    x_m = canvas.ulx + (px + 0.5) * canvas.resolution
    y_m = canvas.uly - (py + 0.5) * canvas.resolution
    assert x_m < xmin

    def value(path: Path, x: float, y: float) -> list[str]:
        out = subprocess.run(
            ["gdallocationinfo", "-valonly", "-geoloc", str(path), repr(x), repr(y)],
            capture_output=True,
            text=True,
            check=True,
        )
        return out.stdout.split()

    seam = tmp_path / b.job_id / "seam_init.tif"
    assert value(seam, x_m, y_m) == value(tmp_path / a.job_id / CHUNK_TIF, x_m, y_m)


@requires_gdal
def test_neighbour_rules(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    a = _chunk(dem, tmp_path, A, models_dir)
    other = recipe_record(Recipe(name="neon", preset="cyberpunk", checkpoint="sd_xl_base_1.0.safetensors"))
    b_neon = run_chunk(dem, B, other, tmp_path / "neon-14-8651-5890", size=SIZE, margin=MARGIN, controls_only=True)
    assert b_neon.chunk is not None and b_neon.chunk.neighbours == [], "another recipe's chunks are not neighbours"

    probe = load_sidecar(tmp_path / "neon-14-8651-5890").chunk
    assert probe is not None
    assert [n.tile for n in find_neighbours(tmp_path, "antique", probe)] == [A]

    (tmp_path / a.job_id / CHUNK_TIF).write_bytes(b"tampered")
    with pytest.raises(AtlasError, match="changed since"):
        find_neighbours(tmp_path, "antique", probe)


@requires_gdal
def test_a_512_px_chunk_cuts_two_zooms_without_slivers(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    sidecar = run_chunk(
        dem,
        "13/4325/2945",
        RECIPE,
        tmp_path / "antique-13-4325-2945",
        backend=FakeBackend(),
        models_root=models_dir,
        size=512,
        margin=64,
    )
    assert sidecar.native_zoom == 14 and sidecar.zoom_range == (13, 14)
    assert sidecar.tiles is not None and sidecar.tiles.n_tiles == 1 + 4, "the tile itself plus its four children"


@requires_gdal
def test_tiles_never_start_coarser_than_the_chunk(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    sidecar = _chunk(dem, tmp_path, A, models_dir)
    with pytest.raises(TilesError, match="own zoom 14"):
        tile_job(tmp_path / sidecar.job_id, sidecar, min_zoom=13)


@requires_gdal
def test_a_bake_outside_the_recipe_is_not_its_chunk(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    a = _chunk(dem, tmp_path, A, models_dir)
    a_dir = tmp_path / a.job_id
    # A variant baked next to A (`bake --out`) neither blocks A's neighbours nor stands in for A.
    variant = tmp_path / f"{a.job_id}-v2"
    copy_job(a_dir, variant)
    run_bake(variant, OTHER, FakeBackend(), models_root=models_dir)
    copied = load_sidecar(variant)
    assert copied.recipe is None and copied.chunk is not None and copied.chunk.image is not None
    b = _chunk(dem, tmp_path, B, models_dir)
    assert b.chunk is not None and [n.tile for n in b.chunk.neighbours] == [A]
    # Re-baking A itself with other params takes it out of the recipe's map, and its payload says so.
    run_bake(a_dir, OTHER, FakeBackend(), models_root=models_dir)
    assert load_sidecar(a_dir).recipe is None
    payload = read_png_payload(a_dir / "fantasy.png")
    assert payload is not None and payload["recipe_sha256"] is None
    c_dir = tmp_path / chunk_job_id("antique", *parse_tile(C))
    c = run_chunk(dem, C, RECIPE, c_dir, size=SIZE, margin=MARGIN, controls_only=True)
    assert c.chunk is not None and [n.tile for n in c.chunk.neighbours] == [B]


def test_blend_and_crop_commands_are_told_apart_from_the_controls() -> None:
    from argus_atlas.chunks import is_bake_command

    job = Path("/jobs/j")
    assert is_bake_command(
        GdalCommand(tool="gdal_translate", argv=["gdal_translate", "x", str(job / f".{CHUNK_TIF}.part")])
    )
    assert is_bake_command(
        GdalCommand(tool="gdal_calc", argv=["gdal_calc", "--outfile", str(job / ".blend-ab12/kept.tif")])
    )
    assert is_bake_command(
        GdalCommand(tool="gdal_translate", argv=["gdal_translate", str(job / ".fantasy_blend.tif.part")])
    )
    for argv in (["gdalwarp", str(job / "dem_warped.tif")], ["gdal_translate", str(job / "seam_init.tif"), "x.png"]):
        assert not is_bake_command(GdalCommand(tool=argv[0], argv=argv))


def test_seam_commands_are_told_apart_from_the_controls() -> None:
    from argus_atlas.chunks import is_seam_command

    job = Path("/jobs/j")
    assert is_seam_command(GdalCommand(tool="gdal_translate", argv=["gdal_translate", str(job / "seam_init.tif")]))
    assert is_seam_command(GdalCommand(tool="gdalwarp", argv=["gdalwarp", "n.tif", str(job / "seam_init.tif")]))
    assert is_seam_command(GdalCommand(tool="gdal_rasterize", argv=["gdal_rasterize", str(job / "seam_mask.tif")]))
    assert is_seam_command(
        GdalCommand(tool="gdal_proximity", argv=["gdal_proximity.py", str(job / "seam_distance.tif")])
    )
    assert not is_seam_command(GdalCommand(tool="gdalwarp", argv=["gdalwarp", str(job / "dem_warped.tif")]))


@requires_gdal
def test_a_rebake_replaces_the_blend_and_crop_commands(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    _chunk(dem, tmp_path, A, models_dir)
    b = _chunk(dem, tmp_path, B, models_dir)
    assert b.chunk is not None and b.chunk.blend is not None
    job_dir = tmp_path / b.job_id

    def crops(commands: list[GdalCommand]) -> int:
        return sum(1 for c in commands if "-srcwin" in c.argv)

    assert crops(b.commands) == 1
    for seed in (2, 3):
        again = run_bake(job_dir, recipe_params(RECIPE.recipe, seed=seed), FakeBackend(), models_root=models_dir)
        assert crops(again.commands) == 1, "one crop: the tile on disk, not every bake's"
        assert len(again.commands) == len(b.commands), "the blend/crop commands replace the last bake's"
    assert load_sidecar(job_dir).commands == again.commands


@requires_gdal
def test_a_failed_rebake_keeps_the_published_chunk(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    a = _chunk(dem, tmp_path, A, models_dir)
    with pytest.raises(BackendError, match="engine down"):
        run_chunk(
            dem,
            A,
            RECIPE,
            tmp_path / a.job_id,
            backend=FakeBackend(fail="engine down"),
            models_root=models_dir,
            size=SIZE,
            margin=MARGIN,
        )
    kept = load_sidecar(tmp_path / a.job_id)
    assert kept.status == "tiled" and kept.chunk is not None and a.chunk is not None
    assert kept.chunk.image == a.chunk.image


@requires_gdal
def test_chunks_of_one_recipe_never_overlap(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    # 13/4325/2945 at 512 px also cuts zoom 14, A among its tiles.
    run_chunk(
        dem,
        "13/4325/2945",
        RECIPE,
        tmp_path / "antique-13-4325-2945",
        backend=FakeBackend(),
        models_root=models_dir,
        size=512,
        margin=64,
    )
    a_dir = tmp_path / chunk_job_id("antique", *parse_tile(A))
    with pytest.raises(AtlasError, match="overlaps 14/8650/5890"):
        run_chunk(dem, A, RECIPE, a_dir, size=SIZE, margin=MARGIN, controls_only=True)
    assert not a_dir.exists(), "refused before anything was written"


@requires_gdal
def test_a_symlink_to_a_chunk_is_not_a_second_holder(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    a = _chunk(dem, tmp_path, A, models_dir)
    (tmp_path / "latest").symlink_to(tmp_path / a.job_id, target_is_directory=True)
    b_dir = tmp_path / chunk_job_id("antique", *parse_tile(B))
    b = run_chunk(dem, B, RECIPE, b_dir, size=SIZE, margin=MARGIN, controls_only=True)
    assert b.chunk is not None and [n.tile for n in b.chunk.neighbours] == [A]


@requires_gdal
def test_a_failed_crop_is_recorded(
    dem: Path, tmp_path: Path, models_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_dir = tmp_path / chunk_job_id("antique", *parse_tile(A))
    run_chunk(dem, A, RECIPE, job_dir, size=SIZE, margin=MARGIN, controls_only=True)
    crop = gdal_ops.crop_argv
    monkeypatch.setattr(gdal_ops, "crop_argv", lambda src, dst, xoff, yoff, w, h: crop(src, dst, xoff, yoff, w - 1, h))
    with pytest.raises(AlignmentError):
        run_bake(job_dir, recipe_params(RECIPE.recipe, seed=1), FakeBackend(), models_root=models_dir)
    sidecar = load_sidecar(job_dir)
    assert sidecar.bake is not None and (sidecar.bake.error or "").startswith("crop failed")
    assert "crop" in sidecar.timings
    with pytest.raises(NotTileableError, match="never cropped"):
        tile_job(job_dir, sidecar)


def _value(path: Path, x: float, y: float) -> list[int]:
    out = subprocess.run(
        ["gdallocationinfo", "-valonly", "-geoloc", str(path), repr(x), repr(y)],
        capture_output=True,
        text=True,
        check=True,
    )
    return [int(float(v)) for v in out.stdout.split()]


def _seam_jump(root: Path, west: str, east: str) -> int:
    """Largest RGB difference between the last column of *west*'s crop and the first of *east*'s, mid-height."""
    xmin, ymin, _, ymax = tile_bounds(*parse_tile(east))
    res = resolution_at_zoom(14)
    y = (ymin + ymax) / 2
    a = _value(root / chunk_job_id("antique", *parse_tile(west)) / CHUNK_TIF, xmin - res / 2, y)
    b = _value(root / chunk_job_id("antique", *parse_tile(east)) / CHUNK_TIF, xmin + res / 2, y)
    return max(abs(p - q) for p, q in zip(a[:3], b[:3], strict=True))


def test_seam_settings_are_validated() -> None:
    with pytest.raises(AtlasError, match="mask feather"):
        validate_seams(256, 32, mask_feather=64, feather=64)
    with pytest.raises(AtlasError, match="half the tile"):
        validate_seams(256, 32, mask_feather=0, feather=129)
    validate_seams(256, 32, mask_feather=32, feather=128)


@requires_gdal
def test_the_soft_mask_fades_on_the_neighbours_side(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    _chunk(dem, tmp_path, A, models_dir)
    b = run_chunk(dem, B, RECIPE, tmp_path / "antique-14-8651-5890", size=SIZE, margin=MARGIN, controls_only=True)
    side = SIZE + 2 * MARGIN
    mask = _stats(tmp_path / b.job_id / "seam_mask.png")[0]
    hard = 255 * (1 - MARGIN * SIZE / side**2)
    assert mask["minimum"] == 0 and mask["maximum"] == 255
    assert mask["mean"] > hard + 1, "part of the kept strip is now partly repainted"
    # the tile itself is still painted in full: the fade lives in the margin
    canvas = b.grid
    xmin, _, _, ymax = tile_bounds(*parse_tile(B))
    inside = (xmin + canvas.resolution / 2, ymax - SIZE / 2 * canvas.resolution)
    assert _value(tmp_path / b.job_id / "seam_mask.tif", *inside) == [255]


@requires_gdal
def test_blend_closes_the_seam_and_keeps_the_painted_canvas(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    # The fake backend paints the same left-to-right gradient on every canvas, so unblended
    # neighbours jump by ~200 levels at the seam.
    raw = tmp_path / "raw"
    _chunk(dem, raw, A, models_dir, feather=0, tone=False)
    plain = _chunk(dem, raw, B, models_dir, feather=0, tone=False)
    assert plain.chunk is not None and plain.chunk.blend is None
    raw_jump = _seam_jump(raw, A, B)
    assert raw_jump > 150

    blended = tmp_path / "blended"
    a = _chunk(dem, blended, A, models_dir)
    assert a.chunk is not None and a.chunk.blend is None, "no neighbours, nothing to match"
    b = _chunk(dem, blended, B, models_dir)
    assert b.chunk is not None and b.chunk.blend is not None
    assert len(b.chunk.blend.offset) == 3 and b.chunk.blend.feather == 64
    assert max(abs(o) for o in b.chunk.blend.offset) == pytest.approx(24.0), "the tone shift is capped"
    # Real seams are a few levels off; this one is ~200, so both caps are reached and it closes by their sum.
    assert _seam_jump(blended, A, B) <= raw_jump - (TONE_LIMIT + RESIDUAL_LIMIT) + 6
    job_dir = blended / b.job_id
    assert b.bake is not None and b.bake.geotiff is not None
    assert sha256_file(job_dir / "fantasy.tif") == b.bake.geotiff.sha256, "fantasy.tif stays as painted"
    assert sha256_file(job_dir / "fantasy_blend.tif") == b.chunk.blend.image.sha256
    assert "blend" in b.timings and not list(job_dir.glob(".blend-*")), "work files are cleaned up"
    desc = json.loads(
        subprocess.run(["gdalinfo", "-json", str(job_dir / CHUNK_TIF)], capture_output=True, text=True).stdout
    )["metadata"][""]["TIFFTAG_IMAGEDESCRIPTION"]
    assert json.loads(desc)["chunk"] == B, "the crop still carries the bake payload"
    bands = json.loads(
        subprocess.run(["gdalinfo", "-json", str(job_dir / CHUNK_TIF)], capture_output=True, text=True).stdout
    )["bands"]
    assert [band["colorInterpretation"] for band in bands] == ["Red", "Green", "Blue"], "mosaics with plain crops"


@requires_gdal
def test_seams_work_from_a_read_only_working_directory(
    dem: Path, tmp_path: Path, models_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # gdal_proximity and gdal_fillnodata drop scratch files into the cwd; the image's /app is not
    # writable by the baking user. Skipped only for root, who can write anywhere: CI and compose's `test` aren't.
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o555)
    monkeypatch.chdir(locked)
    try:
        if os.access(locked, os.W_OK):
            pytest.skip("running as root: a read-only directory is still writable")
        _chunk(dem, tmp_path, A, models_dir)
        b = _chunk(dem, tmp_path, B, models_dir)
        assert b.chunk is not None and b.chunk.blend is not None
    finally:
        locked.chmod(0o755)


@requires_gdal
def test_a_rebake_crashing_outside_atlas_keeps_the_published_chunk(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    a = _chunk(dem, tmp_path, A, models_dir)

    class Oom(FakeBackend):
        def generate(self, request, out_png, progress=None):  # noqa: ANN001, ANN202
            raise RuntimeError("CUDA out of memory")

    with pytest.raises(RuntimeError, match="CUDA"):
        run_chunk(dem, A, RECIPE, tmp_path / a.job_id, backend=Oom(), models_root=models_dir, size=SIZE, margin=MARGIN)
    kept = load_sidecar(tmp_path / a.job_id)
    assert kept.status == "tiled" and kept.chunk is not None and a.chunk is not None
    assert kept.chunk.image == a.chunk.image


@requires_gdal
def test_seams_rerun_drops_footprints_of_gone_neighbours(dem: Path, tmp_path: Path, models_dir: Path) -> None:
    import shutil

    a = _chunk(dem, tmp_path, A, models_dir)
    b_dir = tmp_path / "antique-14-8651-5890"
    run_chunk(dem, B, RECIPE, b_dir, size=SIZE, margin=MARGIN, controls_only=True)
    assert _stats(b_dir / "seam_mask.png")[0]["minimum"] == 0
    shutil.rmtree(tmp_path / a.job_id)
    b = run_chunk(dem, B, RECIPE, b_dir, size=SIZE, margin=MARGIN, controls_only=True)
    assert b.chunk is not None and b.chunk.neighbours == []
    assert _stats(b_dir / "seam_mask.png")[0]["minimum"] == 255


@requires_gdal
def test_a_seam_rerun_keeps_one_set_of_seam_commands(dem: Path, tmp_path: Path) -> None:
    from argus_atlas.chunks import build_seams, is_seam_command
    from argus_atlas.jobs import load_sidecar

    job_dir = tmp_path / "antique-14-8650-5890"
    first = run_chunk(dem, A, RECIPE, job_dir, size=SIZE, margin=MARGIN, controls_only=True)
    seam = [c for c in first.commands if is_seam_command(c)]
    assert seam, "the first seam pass records its commands"
    again = build_seams(job_dir, load_sidecar(job_dir), [])
    assert len([c for c in again.commands if is_seam_command(c)]) == len(seam)
    assert len(again.commands) == len(first.commands), "a re-run replaces the last seam commands"
    third = build_seams(job_dir, load_sidecar(job_dir), [])
    assert len(third.commands) == len(first.commands)
    assert load_sidecar(job_dir).commands == third.commands


def _hand_written_chunk(root: Path, tile: str) -> Path:
    """A published chunk of ``antique`` written by hand (no GDAL): job.json plus a crop with its digest."""
    from argus_atlas.models import BakeRecord, FileRef, ModelRef
    from tests.test_server import _seed_job

    z, x, y = parse_tile(tile)
    sidecar = _seed_job(root, chunk_job_id("antique", z, x, y))
    job_dir = root / sidecar.job_id
    (job_dir / CHUNK_TIF).write_bytes(b"crop of " + tile.encode())
    crop = FileRef(path=CHUNK_TIF, sha256=sha256_file(job_dir / CHUNK_TIF))
    _, inner = chunk_grids(z, x, y, size=SIZE, margin=MARGIN)
    sidecar.chunk = ChunkRecord(z=z, x=x, y=y, size=SIZE, margin=MARGIN, inner=inner, image=crop)
    sidecar.recipe = RECIPE
    sidecar.bake = BakeRecord(
        params=BakeParams(checkpoint="sd_xl_base_1.0.safetensors", seed=7, recipe="antique"),
        backend="fake",
        engine_version="0",
        checkpoint=ModelRef(name="sd_xl_base_1.0.safetensors", sha256="b" * 64),
        image=FileRef(path="fantasy.png", sha256="c" * 64),
        aligned=True,
        completed_at="2026-10-17T00:00:00+00:00",
    )
    save_sidecar(job_dir, sidecar)
    return job_dir


def test_a_crop_that_cannot_be_read_is_not_a_published_chunk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from argus_atlas import chunks as chunks_mod

    job_dir = _hand_written_chunk(tmp_path, A)
    assert chunks_mod.published_chunk(job_dir) is not None

    def gone(path: Path) -> str:  # deleted or replaced between the listing and the read
        raise FileNotFoundError(path)

    monkeypatch.setattr(chunks_mod, "sha256_file", gone)
    assert chunks_mod.published_chunk(job_dir) is None


def test_a_neighbours_crop_must_sit_in_its_job_dir(tmp_path: Path) -> None:
    root = tmp_path / "style"
    job_dir = _hand_written_chunk(root, A)
    z, x, y = parse_tile(B)
    _, inner = chunk_grids(z, x, y, size=SIZE, margin=MARGIN)
    probe = ChunkRecord(z=z, x=x, y=y, size=SIZE, margin=MARGIN, inner=inner)
    assert [n.tile for n in find_neighbours(root, "antique", probe)] == [A]

    # A job.json naming a file outside its job, with that file's own digest: the digest proves nothing.
    outside = tmp_path / "elsewhere.tif"
    outside.write_bytes((job_dir / CHUNK_TIF).read_bytes())
    job = job_dir / "job.json"
    for path in (str(outside), "../../elsewhere.tif"):
        data = json.loads(job.read_text())
        data["chunk"]["image"]["path"] = path
        job.write_text(json.dumps(data))
        with pytest.raises(AtlasError, match="outside the job directory"):
            find_neighbours(root, "antique", probe)


@requires_gdal
def test_a_failed_seam_rerun_drops_the_deleted_seam_controls(
    dem: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from argus_atlas.chunks import SEAM_INIT_KIND, SEAM_MASK_KIND, build_seams

    job_dir = tmp_path / "antique-14-8650-5890"
    sidecar = run_chunk(dem, A, RECIPE, job_dir, size=SIZE, margin=MARGIN, controls_only=True)
    assert SEAM_INIT_KIND in sidecar.controls and SEAM_MASK_KIND in sidecar.controls

    def boom(argv, **kwargs):  # noqa: ANN001, ANN003, ANN202
        raise gdal_ops.GdalError("gdal fell over")

    monkeypatch.setattr(gdal_ops, "run", boom)
    with pytest.raises(gdal_ops.GdalError):
        build_seams(job_dir, sidecar, [])
    saved = load_sidecar(job_dir)
    assert SEAM_INIT_KIND not in saved.controls and SEAM_MASK_KIND not in saved.controls
    assert all((job_dir / ref.path).is_file() for ref in saved.controls.values())


@requires_gdal
def test_seams_of_a_relative_job_dir_land_in_it(dem: Path, tmp_path: Path, models_dir: Path, monkeypatch) -> None:  # noqa: ANN001
    _chunk(dem, tmp_path, A, models_dir)
    monkeypatch.chdir(tmp_path)
    b = run_chunk(dem, B, RECIPE, Path("antique-14-8651-5890"), size=SIZE, margin=MARGIN, controls_only=True)
    assert b.chunk is not None and len(b.chunk.neighbours) == 1
    assert _stats(tmp_path / "antique-14-8651-5890" / "seam_mask.png")[0]["minimum"] == 0


def test_an_invalid_chunk_ends_the_stream_with_an_error_frame(tmp_path: Path) -> None:
    events = []
    with pytest.raises(AtlasError, match="not/a/tile"):
        run_chunk(
            tmp_path / "dem.tif", "not/a/tile", RECIPE, tmp_path / "job", controls_only=True, progress=events.append
        )
    assert [e.type for e in events] == ["error"]
    with pytest.raises(AtlasError, match="backend"):
        run_chunk(tmp_path / "dem.tif", A, RECIPE, tmp_path / "job", size=SIZE, margin=MARGIN, progress=events.append)
    assert [e.type for e in events] == ["error", "error"]


@requires_gdal
@pytest.mark.parametrize("name", [".fantasy_blend.tif.part", ".fantasy_chunk.tif.part"])
def test_a_gdal_failure_in_the_blend_or_the_crop_leaves_no_part(
    dem: Path, tmp_path: Path, models_dir: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    from argus_atlas import gdal_ops

    _chunk(dem, tmp_path, A, models_dir)
    real = gdal_ops.run

    def full_disk(argv: list[str], **kwargs):  # noqa: ANN003, ANN202
        command = real(argv, **kwargs)
        if Path(argv[-1]).name == name:  # written, then the tool exits non-zero
            raise gdal_ops.GdalError(f"{argv[0]} exited 1: No space left on device")
        return command

    monkeypatch.setattr(gdal_ops, "run", full_disk)
    monkeypatch.setattr("argus_atlas.chunks.run", full_disk, raising=False)
    with pytest.raises(gdal_ops.GdalError, match="No space left"):
        _chunk(dem, tmp_path, B, models_dir)
    assert not list(tmp_path.glob(f"*/{name}*"))


@requires_gdal
@pytest.mark.parametrize("failure", [OSError("disk gone"), KeyboardInterrupt()])
def test_a_rerun_that_fails_to_stamp_keeps_the_crop_without_the_geotiff(
    dem: Path, tmp_path: Path, models_dir: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    from argus_atlas import gdal_ops

    a = _chunk(dem, tmp_path, A, models_dir)
    real = gdal_ops.stamp_argv

    def broken(png: Path, tif: Path, *args, **kwargs):  # noqa: ANN002, ANN003, ANN202
        if tif.name == ".fantasy.tif.part":
            raise failure
        return real(png, tif, *args, **kwargs)

    monkeypatch.setattr(gdal_ops, "stamp_argv", broken)
    with pytest.raises(type(failure)):
        _chunk(dem, tmp_path, A, models_dir)  # the same request paints the same PNG
    kept = load_sidecar(tmp_path / a.job_id)
    assert a.bake is not None and kept.bake is not None and a.chunk is not None and kept.chunk is not None
    assert kept.bake.image == a.bake.image and kept.chunk.image == a.chunk.image and kept.status == "tiled"
    assert not (tmp_path / a.job_id / "fantasy.tif").exists() and kept.bake.geotiff is None
