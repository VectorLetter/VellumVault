"""Image uploader protocol — pluggable backend for hosting article images.

Phase 1 (current): no concrete backends implemented. ``host_image()`` keeps
images local only.

Phase 2 (future): add backend modules under this package, e.g.

    convert/uploaders/r2.py        # Cloudflare R2
    convert/uploaders/aliyun.py    # Aliyun OSS
    convert/uploaders/picgo.py     # PicGo CLI bridge

…each implementing the ``ImageUploader`` protocol below. ``ConvertHandler``
will inspect ``config.yaml`` (key ``convert.image_uploader``) and instantiate
the matching backend, then pass it down through ``convert()`` → ``finalize()``
→ ``host_image()``. No call sites need to change.
"""
from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable


@runtime_checkable
class ImageUploader(Protocol):
    """Implement this to add a hosted backend.

    Contract:
      * ``local_path`` is the already-saved file on disk; you can read it
        or upload its bytes.
      * ``sha`` is the 16-char hex prefix of the file's SHA-1, useful as a
        deterministic object key.
      * Return a publicly-fetchable URL (``https://...``) that can be put
        into markdown as ``![](URL)``.
      * Raise on failure; callers will fall back to the local relative path
        and emit a warning.
    """

    def upload(self, local_path: Path, sha: str) -> str: ...
