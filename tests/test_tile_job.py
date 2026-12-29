"""tile_job must not write back the job.json it held across the long tile run."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from argus_atlas import jobs, labels
from argus_atlas.jobs import load_sidecar, save_sidecar
from argus_atlas.models import (
    BakeParams,
    BakeRecord,
    BBox,
    FileRef,
    Grid,
    JobSidecar,
    ModelRef,
    TilesRecord,
)
from argus_atlas.tiles import tile_job

SHA = "ab" * 32


def _baked_job(tmp_path: Path) -> tuple[Path, JobSidecar]:
    job_dir = tmp_path / "job"
    job_dir.mkdir()
    sidecar = JobSidecar(
        job_id="job",
        created_at="2026-01-01T00:00:00Z",
        dem=FileRef(path="/data/dem.tif", sha256=SHA),
        bbox=BBox(west=10.0, south=45.0, east=10.2, north=45.1),
        grid=Grid(width=256, height=128, ulx=0.0, uly=0.0, pixel_width=10.0, pixel_height=-10.0),
        resolution=10.0,
        native_zoom=14,
        zoom_range=(12, 14),
        controls={"hillshade": FileRef(path="hillshade.png", sha256=SHA)},
        sources=[],
        bake=BakeRecord(
            params=BakeParams(checkpoint="sd_xl_base_1.0.safetensors", seed=1),
            backend="fake",
            engine_version="0",
            checkpoint=ModelRef(name="sd_xl_base_1.0.safetensors", sha256=SHA),
            image=FileRef(path="fantasy.png", sha256=SHA),
            geotiff=FileRef(path="fantasy.tif", sha256=SHA),
            aligned=True,
            completed_at="2026-01-02T00:00:00Z",
        ),
        timings={"controls": 1.0},
    )
    save_sidecar(job_dir, sidecar)
    return job_dir, sidecar


def _tiles_record() -> TilesRecord:
    return TilesRecord(
        archive=FileRef(path="fantasy.pmtiles", sha256=SHA),
        min_zoom=12,
        max_zoom=14,
        native_zoom=14,
        n_tiles=4,
        tiler="stub",
        packer="stub",
        completed_at="2026-01-04T00:00:00Z",
    )


def _stub_gates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("argus_atlas.tiles.gdal_ops.require_gdal", lambda: None)
    monkeypatch.setattr("argus_atlas.georef.verify_alignment", lambda *_args, **_kwargs: None)


def _fake_build_labels(source: Path, _bbox: object, zoom: int, out: Path, layer: str | None = None) -> dict:
    """What ``label_job`` needs from ``build_labels``, without ogr2ogr."""
    out.write_text('{"type":"FeatureCollection","features":[]}\n', encoding="utf-8")
    manifest = {
        "source": {"path": str(source), "sha256": "cd" * 32, "layer": layer},
        "scheme": "naturalearth",
        "zoom": zoom,
        "cutoff": "SCALERANK <= 4",
        "count": 1,
        "output": {"path": out.name, "sha256": "ef" * 32},
        "created_at": "2026-01-03T00:00:00Z",
        "commands": [{"tool": "ogr2ogr", "argv": ["ogr2ogr", out.name]}],
    }
    labels.manifest_path(out).write_text("{}", encoding="utf-8")
    return manifest


def test_a_labels_or_bake_save_during_tiling_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A labels run or a bake that finishes while tiles are cut must still be in job.json afterwards."""
    job_dir, sidecar = _baked_job(tmp_path)
    places = tmp_path / "places.geojson"
    places.write_text("{}", encoding="utf-8")
    rebake = sidecar.bake.model_copy(update={"backend": "later", "completed_at": "2026-01-03T00:00:00Z"})
    monkeypatch.setattr(labels, "build_labels", _fake_build_labels)
    _stub_gates(monkeypatch)

    def during_tiles(*_args, **_kwargs) -> TilesRecord:
        labels.label_job(job_dir, places, zoom=6)
        current = load_sidecar(job_dir)
        save_sidecar(
            job_dir,
            current.model_copy(update={"bake": rebake, "timings": {**current.timings, "bake": 2.5}}),
        )
        return _tiles_record()

    monkeypatch.setattr("argus_atlas.tiles.build_tiles", during_tiles)
    record = tile_job(job_dir, sidecar)

    saved = load_sidecar(job_dir)
    assert saved.labels is not None and saved.labels.count == 1 and saved.labels.zoom == 6
    assert saved.labels.file.sha256 == "ef" * 32
    assert any(command.tool == "ogr2ogr" for command in saved.commands)
    assert saved.bake == rebake
    assert saved.timings.get("bake") == 2.5
    assert saved.timings.get("controls") == 1.0
    assert saved.tiles is not None and saved.tiles.n_tiles == record.n_tiles == 4
    assert saved.tiles.attribution == record.attribution
    assert "tiles" in saved.timings


def test_a_save_in_the_tiles_write_window_is_not_lost(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The re-read and the write share the job.json lock, so a save between them is not overwritten."""
    job_dir, sidecar = _baked_job(tmp_path)
    real_load = jobs.load_sidecar
    real_save = jobs.save_sidecar
    racers: list[threading.Thread] = []
    racer_entered = threading.Event()
    racer_saved = threading.Event()
    order: list[str] = []
    _stub_gates(monkeypatch)
    monkeypatch.setattr("argus_atlas.tiles.build_tiles", lambda *_a, **_k: _tiles_record())

    def bake_saves() -> None:
        fresh = real_load(job_dir)
        racer_entered.set()
        save_sidecar(job_dir, fresh.model_copy(update={"timings": {**fresh.timings, "bake": 1.5}}))
        order.append("racer")
        racer_saved.set()

    def tracked_save(path: Path, sc: JobSidecar, **kwargs: object) -> Path:
        out = real_save(path, sc, **kwargs)  # type: ignore[arg-type]
        if threading.current_thread() is threading.main_thread():
            order.append("tiles")
        return out

    def load_and_race(path: Path) -> JobSidecar:
        loaded = real_load(path)
        if not racers:  # the re-read just before job.json is written
            racers.append(threading.Thread(target=bake_saves))
            racers[0].start()
            assert racer_entered.wait(5), "racer thread never started"
            # Without the lock, the racer completes its save right here and tile_job overwrites it.
            assert not racer_saved.wait(0.05), "racer acquired save_sidecar while tile_job held the lock"
        return loaded

    monkeypatch.setattr(jobs, "load_sidecar", load_and_race)
    monkeypatch.setattr(jobs, "save_sidecar", tracked_save)
    tile_job(job_dir, sidecar)
    assert racers, "tile_job never re-read job.json under the lock"
    racers[0].join(5)
    assert not racers[0].is_alive()
    assert order == ["tiles", "racer"]
    assert real_load(job_dir).timings.get("bake") == 1.5
