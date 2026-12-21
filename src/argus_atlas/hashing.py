"""SHA256 of files, the identity the job sidecar pins: argus-cortex's, re-exported under atlas's own import path.

The DEM, every control PNG, the checkpoint and LoRA, the painted PNG and the GeoTIFF are all recorded by content
hash, never by name alone. ``sha256_cached`` memoizes a multi-GB checkpoint's digest for the process, one entry per
path (see ``argus_cortex.hashing``).
"""

from __future__ import annotations

from argus_cortex.hashing import CACHE_MAX, sha256_cached, sha256_file

__all__ = ["CACHE_MAX", "sha256_cached", "sha256_file"]
