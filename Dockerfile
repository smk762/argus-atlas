# syntax=docker/dockerfile:1
#
# GDAL is a system dependency (gdalwarp, gdaldem, gdal_rasterize, gdal_translate,
# gdalinfo, gdal2tiles.py), so the image starts from OSGeo's GDAL build rather
# than python:*-slim + apt. ubuntu-small-3.11.4 = Ubuntu 24.04, Python 3.12,
# GDAL 3.11.4 with the Python tools (gdal2tiles.py) included.
#
# No generation weights live here: ComfyUI runs on the host GPU and the
# checkpoints/LoRAs are mounted read-only at /data/models for hashing only.
# PMTiles are packed by the Python `pmtiles` library (the [tiles] extra); the Go
# `pmtiles` CLI is not installed (it cannot pack an XYZ directory).
FROM ghcr.io/osgeo/gdal:ubuntu-small-3.11.4

# Pin past the eMudhra/emSign incident. A floating :latest tag can stay cached
# on a pre-0.13.4 digest, which still trusts emSign ECC Root CA - G3.
# https://discuss.python.org/t/information-for-python-users-regarding-emudhra-emsign-ca-certificate-security-incident/109576
COPY --from=ghcr.io/astral-sh/uv:0.13.5 /uv /uvx /bin/

WORKDIR /app

# hatch-vcs derives the version from git history, so the build context must
# include .git (keep it out of .dockerignore) and the image needs git. Nothing
# tracked may be left out of the context either, or git calls the tree dirty.
# urllib (OSM fetch, ComfyUI transport) trusts the system bundle. Ubuntu's
# ca-certificates package lags, so distrust emSign ECC Root CA - G3 and the
# Comodo AAA cross-sign root here. Unaffected emSign roots stay enabled,
# matching certifi 2026.10.19 (discuss.python.org/t/109576).
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && apt-get install -y --only-upgrade ca-certificates \
    && sed -i \
        -e 's|^mozilla/emSign_ECC_Root_CA_-_G3|!mozilla/emSign_ECC_Root_CA_-_G3|' \
        -e 's|^mozilla/Comodo_AAA|!mozilla/Comodo_AAA|' \
        /etc/ca-certificates.conf \
    && update-ca-certificates --fresh >/dev/null \
    && rm -rf /var/lib/apt/lists/*

COPY . .

# Extras baked into the image, synced from uv.lock (--locked fails the build
# if the lock is out of date with pyproject.toml). The system Python is
# Ubuntu's (externally managed), so the package goes into its own venv;
# gdal2tiles.py keeps using /usr/bin/python3 + the system osgeo bindings.
ARG EXTRAS="server,cli,tiles"
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
#
# The project itself is built and installed separately so that the version it
# reports can come from the release tag: the release passes it (without the v)
# as VERSION, and SETUPTOOLS_SCM_PRETEND_VERSION is set only while `uv build`
# makes argus-atlas's wheel. hatch-vcs ignores the per-package
# SETUPTOOLS_SCM_PRETEND_VERSION_FOR_ARGUS_ATLAS (it passes no dist name), and
# the generic variable set around `uv sync` would also version any dependency
# built from source. A local `docker build` leaves VERSION empty and git decides
# (#50).
RUN uv sync --locked --no-install-project --no-cache --python /usr/bin/python3 \
        $(echo "${EXTRAS}" | tr ',' '\n' | sed 's/^/--extra /')
ARG VERSION=""
RUN if [ -n "$VERSION" ]; then export SETUPTOOLS_SCM_PRETEND_VERSION="$VERSION"; fi \
    && uv build --wheel --no-cache --python /usr/bin/python3 --out-dir /tmp/dist \
    && uv pip install --python /opt/venv/bin/python --no-cache --no-deps /tmp/dist/argus_atlas-*.whl \
    && rm -rf /tmp/dist
# A uv venv has no pip of its own, so uv installs the pinned pip 26.2.2 wheel
# (hash-checked) alongside certifi 2026.10.23, pinned by hash — both dropped the emSign roots.
# After the sync, which would remove anything the lock doesn't name.
RUN uv pip install --python /opt/venv/bin/python --no-cache \
        "pip @ https://files.pythonhosted.org/packages/3f/06/3e4420302363fbb71be3c7f35ce042f54bfca330e3e66b3a2e3c4cca579f/pip-26.2.2-py3-none-any.whl#sha256=fd7f4dfa8190e014013b9f08f3e973f4e4c26ffd179a204895533a7254813a70" \
        "certifi @ https://files.pythonhosted.org/packages/32/d1/a3652fe2c19134d0d15922177821d863cbd7e842d53a21bbe7e8e3a1b5ac/certifi-2026.10.23-py3-none-any.whl#sha256=e9b54de76e530bb6cf0ccd036787103acb58fd42ba930ea8bf948ddbaa2f61d1"

ENV PATH="/opt/venv/bin:${PATH}" \
    ARGUS_ATLAS_JOBS_DIR=/data/out/atlas \
    ARGUS_ATLAS_DEM_DIR=/data/dem \
    ARGUS_ATLAS_MODELS_DIR=/data/models

# Run as the base image's unprivileged `ubuntu` user (uid/gid 1000), never root.
# compose.yaml still overrides it with your UID:GID. The data dirs are made and
# owned here so a bare `docker run` (or a fresh named volume, which copies this
# ownership) can write jobs and DEMs; a bind mount keeps its host ownership.
RUN mkdir -p /data/out/atlas /data/dem /data/models \
    && chown -R 1000:1000 /data/out /data/dem
USER 1000:1000

EXPOSE 8105
CMD ["argus-atlas", "serve", "--host", "0.0.0.0", "--port", "8105", "--cors"]
