from __future__ import annotations

from pathlib import Path

import pytest

from argus_atlas import gdal_ops
from argus_atlas.georef import AlignmentError, epsg_from_info, stamp, verify_alignment
from argus_atlas.models import JobSidecar
from argus_atlas.png import write_png
from tests.conftest import requires_gdal

pytestmark = requires_gdal


def test_stamp_passes_gate_and_writes_epsg3857(job: tuple[Path, JobSidecar]) -> None:
    job_dir, sidecar = job
    png = write_png(job_dir / "fantasy.png", sidecar.grid.width, sidecar.grid.height)
    tif = job_dir / "fantasy.tif"
    command = stamp(png, tif, sidecar.grid)
    assert command.tool == "gdal_translate" and tif.is_file()
    info = verify_alignment(tif, sidecar.grid)
    assert info["size"] == [sidecar.grid.width, sidecar.grid.height]
    assert epsg_from_info(info) == 3857
    assert not list(job_dir.glob(".fantasy.tif.part*"))


def test_one_pixel_off_fails_gate_without_geotiff(job: tuple[Path, JobSidecar]) -> None:
    job_dir, sidecar = job
    png = write_png(job_dir / "fantasy.png", sidecar.grid.width + 1, sidecar.grid.height)
    with pytest.raises(AlignmentError, match="canvas is"):
        stamp(png, job_dir / "fantasy.tif", sidecar.grid)
    assert png.is_file(), "the PNG is kept for inspection"
    assert not (job_dir / "fantasy.tif").exists()
    assert not list(job_dir.glob(".fantasy.tif.part*"))


def test_verify_alignment_rejects_wrong_corners_and_srs(job: tuple[Path, JobSidecar], tmp_path: Path) -> None:
    job_dir, sidecar = job
    png = write_png(job_dir / "fantasy.png", sidecar.grid.width, sidecar.grid.height)
    g = sidecar.grid
    shifted = tmp_path / "shifted.tif"
    gdal_ops.run(
        [
            "gdal_translate",
            "-a_srs",
            "EPSG:3857",
            "-a_ullr",
            repr(g.ulx + 5.0),
            repr(g.uly),
            repr(g.lrx + 5.0),
            repr(g.lry),
            str(png),
            str(shifted),
        ]
    )
    with pytest.raises(AlignmentError, match="corners"):
        verify_alignment(shifted, g)

    wrong_srs = tmp_path / "wrong_srs.tif"
    gdal_ops.run(
        ["gdal_translate", "-a_srs", "EPSG:4326", "-a_ullr", "10", "46", "11", "45", str(png), str(wrong_srs)],
    )
    with pytest.raises(AlignmentError, match="EPSG:4326"):
        verify_alignment(wrong_srs, g)


def test_stale_pam_sidecars_never_override_the_stamp(job: tuple[Path, JobSidecar]) -> None:
    """A leftover .aux.xml (of the temp part, or of the old tif) is removed, not applied."""
    job_dir, sidecar = job
    png = write_png(job_dir / "fantasy.png", sidecar.grid.width, sidecar.grid.height)
    tif = job_dir / "fantasy.tif"
    bogus = "<PAMDataset><GeoTransform>0, 1, 0, 0, 0, -1</GeoTransform></PAMDataset>"
    (job_dir / ".fantasy.tif.part.aux.xml").write_text(bogus)
    (job_dir / "fantasy.tif.aux.xml").write_text(bogus)
    stamp(png, tif, sidecar.grid)
    assert not (job_dir / "fantasy.tif.aux.xml").exists()
    assert not list(job_dir.glob(".fantasy.tif.part*"))
    verify_alignment(tif, sidecar.grid)


def test_a_gdal_failure_leaves_neither_the_part_nor_the_old_geotiff(job: tuple[Path, JobSidecar]) -> None:
    """A PNG cut short passes the size check (its header is whole), then gdal_translate fails on it."""
    job_dir, sidecar = job
    png = write_png(job_dir / "fantasy.png", sidecar.grid.width, sidecar.grid.height)
    tif = job_dir / "fantasy.tif"
    stamp(png, tif, sidecar.grid)
    png.write_bytes(png.read_bytes()[:60])  # the re-bake's canvas
    with pytest.raises(gdal_ops.GdalError):
        stamp(png, tif, sidecar.grid)
    assert not tif.exists(), "the old GeoTIFF describes the canvas before this one"
    assert not list(job_dir.glob(".fantasy.tif.part*"))
