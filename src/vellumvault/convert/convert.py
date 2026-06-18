"""Unified converter entry point.

Picks the right source-specific module based on the URL (or local file path)
and dispatches. Returns the path of the written markdown file.

Each source module exposes ``convert(url, out_dir, *, uploader=None)`` and
returns the output ``Path``. The ``files`` module additionally accepts
``mode={'text','vision','vision-auto'}`` for PDF processing strategy.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from .uploaders import ImageUploader


def _pick_module(url: str):
    """Return the converter module to use for ``url``."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        # Local file path (or file:// URL)
        from . import files
        return files
    host = parsed.netloc.lower()
    if "mp.weixin.qq.com" in host:
        from . import wechat
        return wechat
    if "zhihu.com" in host:
        from . import zhihu
        return zhihu
    if "xiaohongshu.com" in host or "xhslink.com" in host:
        from . import xiaohongshu
        return xiaohongshu
    if "twitter.com" in host or host == "x.com" or host.endswith(".x.com"):
        from . import x
        return x
    # Fallback: generic web extractor
    from . import web
    return web


def convert(
    url: str,
    out_dir: Path,
    *,
    mode: str = "text",
    uploader: Optional[ImageUploader] = None,
) -> Path:
    """Dispatch to the appropriate converter and return the written file path."""
    mod = _pick_module(url)
    sig = mod.convert.__code__.co_varnames
    kwargs = {}
    if "mode" in sig:
        kwargs["mode"] = mode
    if "uploader" in sig:
        kwargs["uploader"] = uploader
    return mod.convert(url, out_dir, **kwargs)
