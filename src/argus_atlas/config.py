"""Environment configuration — the ``ATLAS_*`` knobs and the path roots.

Every caller-supplied path that reaches the HTTP API is resolved under one of
these roots (:func:`resolve_under_root`), the same idea as argus-proof's export
root: a relative path is joined under the root, an absolute path must already
lie inside it, and anything that escapes is refused.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path

from argus_cortex.peers import PeerRefused, peer_env, peer_url
from argus_cortex.settings import Setting

from argus_atlas.declared import (
    ALLOW_BAKE,
    ALLOW_DELETE,
    ALLOW_OSM,
    BACKEND,
    COMFYUI_BASE_URL,
    CORS_ORIGINS,
    DEM_DIR,
    DEM_SOURCE,
    JOBS_DIR,
    MODELS_DIR,
    OVERPASS_URL,
    RECIPES_DIR,
    TRUSTED_HOSTS,
    WORKFLOW,
)
from argus_atlas.models import AtlasError

ENV_JOBS_DIR = JOBS_DIR.name
ENV_DEM_DIR = DEM_DIR.name
ENV_ALLOW_BAKE = ALLOW_BAKE.name
ENV_BACKEND = BACKEND.name
ENV_COMFYUI_URL = COMFYUI_BASE_URL.name
PEER_COMFYUI = "comfyui"  # the suite-wide name: ARGUS_COMFYUI_URL, also read from the suite settings file
ENV_MODELS_DIR = MODELS_DIR.name
ENV_WORKFLOW = WORKFLOW.name
ENV_CORS_ORIGINS = CORS_ORIGINS.name
ENV_TRUSTED_HOSTS = TRUSTED_HOSTS.name
ENV_ALLOW_OSM = ALLOW_OSM.name
ENV_ALLOW_DELETE = ALLOW_DELETE.name
ENV_OVERPASS_URL = OVERPASS_URL.name
ENV_RECIPES_DIR = RECIPES_DIR.name
ENV_DEM_SOURCE = DEM_SOURCE.name

DEFAULT_JOBS_DIR = "/data/out/atlas"
DEFAULT_DEM_DIR = "/data/dem"
DEFAULT_MODELS_DIR = "/data/models"
DEFAULT_RECIPES_DIR = "/data/recipes"
DEFAULT_BACKEND = "comfyui"
DEFAULT_COMFYUI_URL = "http://host.docker.internal:8188"
DEFAULT_CORS_ORIGINS = "http://localhost:3000"
DEFAULT_PORT = 8105

# Same spellings argus_cortex.server.env_flag accepts. Duplicated (four strings)
# rather than imported because cortex's server module needs starlette, which a
# CLI-only install does not have.
# Passes resolve_under_root gives a path to stop changing (the kernel follows 40 links at most).
_MAX_RESOLVE_PASSES = 40

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _env_path(setting: Setting, default: str, override: str | os.PathLike[str] | None = None) -> Path:
    if override is not None:
        return Path(override).expanduser()
    return Path(setting.get() or default).expanduser()


def jobs_dir(override: str | os.PathLike[str] | None = None) -> Path:
    """Where job sidecars, controls, GeoTIFFs and PMTiles live."""
    return _env_path(JOBS_DIR, DEFAULT_JOBS_DIR, override)


def dem_dir(override: str | os.PathLike[str] | None = None) -> Path:
    """The only root under which the API may name a DEM (or land polygon)."""
    return _env_path(DEM_DIR, DEFAULT_DEM_DIR, override)


def models_dir(override: str | os.PathLike[str] | None = None) -> Path:
    """Checkpoints and LoRAs (ComfyUI layout: ``checkpoints/``, ``loras/``), read-only."""
    return _env_path(MODELS_DIR, DEFAULT_MODELS_DIR, override)


def recipes_dir(override: str | os.PathLike[str] | None = None) -> Path:
    """Where ``--recipe <name>`` finds ``<name>.json`` (a path to a recipe file works anywhere)."""
    return _env_path(RECIPES_DIR, DEFAULT_RECIPES_DIR, override)


def backend_name(override: str | None = None) -> str:
    return override or BACKEND.get() or DEFAULT_BACKEND


def comfyui_url(override: str | None = None) -> str:
    """Where ComfyUI is: *override*, else ``COMFYUI_BASE_URL``, else the suite-wide ``ARGUS_COMFYUI_URL`` (each from
    the environment, then the suite settings file), else the compose-host default.

    A value that is not an absolute ``http(s)`` URL, or ``off``, is an :class:`AtlasError` naming the variable (never
    the value, which may carry credentials): a typo must not send a bake to the default instead.
    """
    if override:
        return override
    try:
        url = peer_url(PEER_COMFYUI, ENV_COMFYUI_URL, default=DEFAULT_COMFYUI_URL)
    except PeerRefused as exc:
        raise AtlasError(f"ComfyUI URL: {exc}") from exc
    if url is None:
        raise AtlasError(f"ComfyUI is turned off ({ENV_COMFYUI_URL} or {peer_env(PEER_COMFYUI)} is 'off')")
    return url


def workflow_path(override: str | os.PathLike[str] | None = None) -> Path | None:
    """An operator workflow template, or ``None`` for the packaged starter."""
    if override is not None:
        return Path(override).expanduser()
    value = WORKFLOW.get()
    return Path(value).expanduser() if value else None


def cors_origins(override: list[str] | None = None) -> list[str]:
    if override is not None:
        return override
    raw = CORS_ORIGINS.get() or DEFAULT_CORS_ORIGINS
    return [o.strip() for o in raw.split(",") if o.strip()]


def trusted_hosts(override: list[str] | None = None) -> list[str]:
    """DNS names a same-host write may use. IP literals and ``localhost`` need no listing."""
    if override is not None:
        return [h.strip() for h in override if h.strip()]
    raw = TRUSTED_HOSTS.get() or ""
    return [h.strip() for h in raw.split(",") if h.strip()]


def bake_allowed(override: bool | None = None) -> bool:
    """Live baking is OFF unless ``ARGUS_ATLAS_ALLOW_BAKE`` is truthy (``1``/``true``/
    ``yes``/``on``) — the demo-safe posture forge and proof share. A set-but-
    unrecognised value counts as off."""
    if override is not None:
        return override
    return (ALLOW_BAKE.get() or "").lower() in _TRUTHY


def osm_allowed(override: bool | None = None) -> bool:
    """``POST /osm`` (the server fetching from Overpass) is OFF unless ``ARGUS_ATLAS_ALLOW_OSM``
    is truthy — same opt-in posture as baking; the CLI ``osm`` command needs no flag."""
    if override is not None:
        return override
    return (ALLOW_OSM.get() or "").lower() in _TRUTHY


def delete_allowed(override: bool | None = None) -> bool:
    """``POST /purge`` and ``POST /purge/{job_id}`` (deleting jobs) are OFF unless ``ARGUS_ATLAS_ALLOW_DELETE``
    is truthy — a dev-mode tool for clearing QA leftovers; no other flag (not ``DEVMODE``) implies it."""
    if override is not None:
        return override
    return (ALLOW_DELETE.get() or "").lower() in _TRUTHY


def overpass_url(override: str | None = None) -> str:
    from argus_atlas.osm import DEFAULT_OVERPASS_URL

    return override or OVERPASS_URL.get() or DEFAULT_OVERPASS_URL


def dem_source(override: str | None = None) -> str:
    """Where ``argus-atlas dem`` finds Copernicus GLO-30 tiles: the public bucket, a mirror, or a local dir."""
    from argus_atlas.dem import DEFAULT_DEM_SOURCE

    return override or DEM_SOURCE.get() or DEFAULT_DEM_SOURCE


def _resolved(path: Path) -> Path:
    """*path* with every symlink followed, or ``OSError`` (``ELOOP``) where a loop leaves one that can't be.

    ``Path.resolve`` gives up at a symlink loop and returns the rest of the path as written, links and all.
    Resolving what came back, until it stops changing, follows those too, so the caller checks where the path
    really leads. A path that ends in the loop itself settles with the link still in it: before Python 3.13
    ``resolve`` raises there, from 3.13 it doesn't, so that is checked here.
    """
    for _ in range(_MAX_RESOLVE_PASSES):
        again = path.resolve()
        if again == path:
            if any(os.path.islink(p) for p in (path, *path.parents)):
                raise OSError(errno.ELOOP, "symlink loop", str(path))
            return path
        path = again
    raise OSError(errno.ELOOP, "path does not settle", str(path))


def resolve_under_root(root: Path, candidate: str, label: str = "path") -> Path:
    """Resolve *candidate* under *root*, refusing anything that escapes it.

    Relative paths are joined under the root; absolute paths are accepted only
    when they already lie inside it. Symlinks are resolved before the check, so
    a link out of the root is refused too.
    """
    if not candidate or "\x00" in candidate:
        raise AtlasError(f"invalid {label}")
    root_resolved = root.expanduser().resolve()
    try:
        given = Path(candidate).expanduser()
        full = _resolved(given if given.is_absolute() else root_resolved / given)
    except (OSError, RuntimeError) as exc:
        # ``~user`` for a user that does not exist, or a symlink loop (a RuntimeError before Python 3.13):
        # a refusal like any other, not a crash.
        raise AtlasError(f"invalid {label} {candidate!r}: it cannot be resolved") from exc
    if full != root_resolved and root_resolved not in full.parents:
        raise AtlasError(f"{label} {candidate!r} escapes the configured root {root}")
    return full
