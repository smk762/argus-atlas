"""Every variable atlas reads, declared once (cortex ADR-0010). ``.env.example`` is generated from :data:`SETTINGS`,
and CI fails when the two differ::

    python -m argus_cortex.settings --env-example argus_atlas.declared:SETTINGS

Atlas's own variables are ``ARGUS_ATLAS_<NAME>``; the ``ATLAS_*`` names they had before are still read, with a
deprecation warning. Each value comes from the process environment, else the Argus suite file. What keeps its name:

* ``COMFYUI_BASE_URL``, and cortex's ``ARGUS_GPU_*`` and ``ARGUS_COMFYUI_URL`` (the suite-wide peer URL);
* what compose reads, not atlas: ``UID``, ``GID``, ``ATLAS_*_HOST``, ``ATLAS_BIND``, ``ATLAS_PORT``,
  ``ATLAS_IMAGE`` and ``ATLAS_VERSION``.
"""

from __future__ import annotations

from argus_cortex.settings import Setting, service_env

_COMPOSE = "Compose host"
_SERVER = "Server"
_SAFETY = "Safety posture"
_STORAGE = "Storage"
_BACKEND = "Generation backend"
_GPU = "GPU leases (argus-iris broker)"
_SOURCES = "Sources the CLI fetches from"


def _atlas(name: str, help: str, *aliases: str, **kw) -> Setting:  # noqa: A002, ANN003 - Setting's own field names
    return Setting(service_env("atlas", name), help, aliases=aliases, **kw)


# ── Compose host: read by compose.yaml, not by atlas ─────────────────
UID = Setting(
    "UID",
    "Docker: your uid (`id -u`), so job files on the mounts are yours, not root's. Bash does not export UID, so\n"
    "compose only sees it from here. Read by compose.yaml, not by atlas. Outside compose, do not source the whole\n"
    "file: UID is read-only in bash.",
    default="1000",
    section=_COMPOSE,
)
GID = Setting(
    "GID", "Docker: your gid (`id -g`). Read by compose.yaml, not by atlas.", default="1000", section=_COMPOSE
)
DEM_HOST = Setting(
    "ATLAS_DEM_HOST",
    "Docker: the host directory compose mounts at /data/dem. Read by compose.yaml, not by atlas.",
    default="./data/dem",
    example="<DATA_ROOT>/dem",
    section=_COMPOSE,
)
RECIPES_HOST = Setting(
    "ATLAS_RECIPES_HOST",
    "Docker: the host directory compose mounts read-only at /data/recipes. Read by compose.yaml, not by atlas.",
    default="./examples/recipes",
    example="<DATA_ROOT>/recipes",
    section=_COMPOSE,
)
MODELS_HOST = Setting(
    "ATLAS_MODELS_HOST",
    "Docker: the host directory compose mounts read-only at /data/models. Read by compose.yaml, not by atlas.",
    default="./data/models",
    example="<COMFYUI_MODELS_DIR>",
    section=_COMPOSE,
)
JOBS_HOST = Setting(
    "ATLAS_JOBS_HOST",
    "Docker: the host directory compose mounts at /data/out/atlas. Read by compose.yaml, not by atlas.",
    default="./data/jobs",
    example="<DATA_ROOT>/jobs",
    section=_COMPOSE,
)
BIND = Setting(
    "ATLAS_BIND",
    "Docker: the host address the API binds to (127.0.0.1 keeps it off the network). Read by compose.yaml, not by\n"
    "atlas.",
    default="127.0.0.1",
    section=_COMPOSE,
)
IMAGE = Setting(
    "ATLAS_IMAGE",
    "Docker: the tag compose gives the image it builds from this checkout and then runs. It is always built here,\n"
    "never pulled: naming a release (GHCR) tag does not pin one, it only labels the local build with that name.\n"
    "Read by compose.yaml, not by atlas.",
    default="argus-atlas:local",
    section=_COMPOSE,
)
VERSION = Setting(
    "ATLAS_VERSION",
    "Docker: the version stamped into the image, read by compose.yaml and the Dockerfile, not by atlas. Leave it\n"
    "unset for local builds; release images get the tag from CI.",
    section=_COMPOSE,
)

# ── Server ───────────────────────────────────────────────────────────
PORT = Setting(
    "ATLAS_PORT",
    "Docker: the host port for the argus-atlas FastAPI server, read by compose.yaml, not by atlas (peer to lens\n"
    ":8100, curator :8101, quarry :8102, forge :8103, proof :8104).",
    default="8105",
    section=_SERVER,
)
CORS_ORIGINS = _atlas(
    "CORS_ORIGINS",
    "Browser origins allowed by `argus-atlas serve --cors` (comma-separated). Named origins may also write; *\n"
    "grants reads only. A page that POSTs must be listed. Unset: http://localhost:3000.",
    "ATLAS_CORS_ORIGINS",
    example="http://localhost:3000",
    section=_SERVER,
)
TRUSTED_HOSTS = _atlas(
    "TRUSTED_HOSTS",
    "DNS names (no port) this server is reached by, comma-separated. A request under any other name is a 403, reads\n"
    "included (DNS-rebinding guard). An IP, localhost, atlas and argus-atlas need no entry; a page served from atlas\n"
    "itself (/docs) under atlas or argus-atlas needs one to write.",
    "ATLAS_TRUSTED_HOSTS",
    section=_SERVER,
)

# ── Safety posture ───────────────────────────────────────────────────
# The examples are off, so uncommenting .env.example wholesale turns nothing on.
ALLOW_BAKE = _atlas(
    "ALLOW_BAKE",
    "Live baking is OFF unless this is 1/true/yes/on. Unset, `argus-atlas bake` refuses (exit 3) and\n"
    "POST /bake/stream returns 403, while controls, tiles and every stored-job GET keep working: the same demo-safe\n"
    "default as forge and proof (argus-halo#7). GET /health echoes it as `read_only`.",
    "ATLAS_ALLOW_BAKE",
    example="0",
    section=_SAFETY,
)
ALLOW_OSM = _atlas(
    "ALLOW_OSM",
    "POST /osm (the server fetching from Overpass) is off unless this is set too. The `osm` and `dem` CLI commands\n"
    "need no flag.",
    "ATLAS_ALLOW_OSM",
    example="0",
    section=_SAFETY,
)
ALLOW_DELETE = _atlas(
    "ALLOW_DELETE",
    'POST /purge/{job_id} and POST /purge (delete jobs, body {"confirm": "purge"}) are off unless this is set. A\n'
    "dev-mode tool for clearing QA leftovers; nothing else (not DEVMODE) turns it on. GET /health echoes it as\n"
    "`delete_allowed`.",
    "ATLAS_ALLOW_DELETE",
    example="0",
    section=_SAFETY,
)

# ── Storage ──────────────────────────────────────────────────────────
JOBS_DIR = _atlas(
    "JOBS_DIR",
    "Paths inside the container: the image sets these and compose mounts the *_HOST directories onto them. Change\n"
    "them only outside compose. Job sidecars, controls, GeoTIFFs and PMTiles: <jobs dir>/<job_id>/job.json.\n"
    "Unset: /data/out/atlas.",
    "ATLAS_JOBS_DIR",
    example="/data/out/atlas",
    section=_STORAGE,
)
DEM_DIR = _atlas(
    "DEM_DIR",
    "Only DEMs (and land polygon files) under this root can be named by the API. Unset: /data/dem.",
    "ATLAS_DEM_DIR",
    example="/data/dem",
    section=_STORAGE,
)
MODELS_DIR = _atlas(
    "MODELS_DIR",
    "Checkpoints + LoRAs in the ComfyUI layout (checkpoints/, loras/). Read-only; used to SHA256-pin the models a\n"
    "bake used, not to load them. Unset: /data/models.",
    "ATLAS_MODELS_DIR",
    example="/data/models",
    section=_STORAGE,
)
RECIPES_DIR = _atlas(
    "RECIPES_DIR",
    "Where `--recipe <name>` finds <name>.json (a path to a recipe file works anywhere). Unset: /data/recipes.",
    "ATLAS_RECIPES_DIR",
    example="/data/recipes",
    section=_STORAGE,
)

# ── Generation backend ───────────────────────────────────────────────
BACKEND = _atlas(
    "BACKEND",
    "Backend key (only `comfyui` ships in v0). Unset: comfyui.",
    "ATLAS_BACKEND",
    example="comfyui",
    section=_BACKEND,
)
COMFYUI_BASE_URL = Setting(
    "COMFYUI_BASE_URL",
    "A ComfyUI reachable FROM THE CONTAINER. The default targets one running on the compose host (compose sets\n"
    "extra_hosts: host.docker.internal:host-gateway). For a remote GPU box use http://<GPU_HOST>:8188 (a real\n"
    "host/IP in your local .env). Unset or empty, the suite-wide ARGUS_COMFYUI_URL is used (here or in the suite\n"
    "file), then http://host.docker.internal:8188. A value that is not an http(s) URL is refused.",
    example="http://host.docker.internal:8188",
    section=_BACKEND,
)
WORKFLOW = _atlas(
    "WORKFLOW",
    "ComfyUI API-format workflow with $placeholders. Unset: the packaged starter\n"
    "(src/argus_atlas/templates/comfyui_sdxl_img2img_control.json). ControlNet choice and weight live in this file,\n"
    "not in Python.",
    "ATLAS_WORKFLOW",
    example="/data/models/workflows/atlas.json",
    section=_BACKEND,
)

# ── GPU leases: cortex's names, shared by every GPU service ──────────
GPU_BROKER_URL = Setting(
    "ARGUS_GPU_BROKER_URL",
    "Host-wide: every argus GPU service on the host reads the same values, so they can live in the suite file. The\n"
    "URL alone switches the broker on; unset is no gating (how atlas ran before). With the broker, a bake holds a\n"
    "`batch` lease on `comfyui` and paints on the ComfyUI the grant names; a block of chunks holds one lease and\n"
    "gives it back between chunks when the broker asks. The tenant and its kinds come from gpu-tenant.yaml, which\n"
    "the image ships at /app/gpu-tenant.yaml; `serve` registers it with the broker at startup.",
    example="http://<GPU_HOST>:8120",
    section=_GPU,
)
GPU_BROKER_TOKEN = Setting(
    "ARGUS_GPU_BROKER_TOKEN",
    "The shared caller token. A secret: only in the host's .env, never in a repo.",
    secret=True,
    section=_GPU,
)
GPU_BROKER_FALLBACK = Setting(
    "ARGUS_GPU_BROKER_FALLBACK",
    "What a bake does when the broker can't be reached. Unset: cortex's default.",
    section=_GPU,
)
GPU_LEASE_TIMEOUT_S = Setting(
    "ARGUS_GPU_LEASE_TIMEOUT_S",
    "How long a lease may wait in the broker's queue, in seconds (cortex default 300). A queued bake fails after\n"
    "it; a background re-bake that should wait for hours needs a large value.",
    example="604800",
    section=_GPU,
)
GPU_PRIORITY = _atlas(
    "GPU_PRIORITY",
    "The class atlas's leases ask for: batch (default) or background, which runs only on capacity nobody else\n"
    "wants (when the broker enforces admission; in observe mode iris grants every lease at once).",
    "ATLAS_GPU_PRIORITY",
    example="background",
    section=_GPU,
)

# ── Sources the CLI fetches from ─────────────────────────────────────
DEM_SOURCE = _atlas(
    "DEM_SOURCE",
    "Copernicus GLO-30 tiles for `argus-atlas dem` (a mirror URL or a local dir).",
    "ATLAS_DEM_SOURCE",
    example="https://copernicus-dem-30m.s3.amazonaws.com",
    section=_SOURCES,
)
OVERPASS_URL = _atlas(
    "OVERPASS_URL",
    "Overpass endpoint for `argus-atlas osm` and POST /osm.",
    "ATLAS_OVERPASS_URL",
    example="https://overpass-api.de/api/interpreter",
    section=_SOURCES,
)

SETTINGS: tuple[Setting, ...] = (
    UID,
    GID,
    DEM_HOST,
    RECIPES_HOST,
    MODELS_HOST,
    JOBS_HOST,
    BIND,
    IMAGE,
    VERSION,
    PORT,
    CORS_ORIGINS,
    TRUSTED_HOSTS,
    ALLOW_BAKE,
    ALLOW_OSM,
    ALLOW_DELETE,
    JOBS_DIR,
    DEM_DIR,
    MODELS_DIR,
    RECIPES_DIR,
    BACKEND,
    COMFYUI_BASE_URL,
    WORKFLOW,
    GPU_BROKER_URL,
    GPU_BROKER_TOKEN,
    GPU_BROKER_FALLBACK,
    GPU_LEASE_TIMEOUT_S,
    GPU_PRIORITY,
    DEM_SOURCE,
    OVERPASS_URL,
)
