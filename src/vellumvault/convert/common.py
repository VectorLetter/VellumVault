"""
Shared building blocks for all source-specific converters.

Each source module is expected to expose a `convert(url, out_dir) -> Path`
function. They build an `Article`, populate `body_html` or `body_md`, then
call `finalize()` from here to handle images, render frontmatter, and write
the file.

Image hosting:
  * First-pass behaviour is **local-only**: images get written to
    `{out_dir}/images/{sha1}.{ext}` and markdown references them via a
    relative path (`./images/abc.png`). This is Obsidian-friendly and
    survives forever (no external service to die).
  * A pluggable `ImageUploader` protocol is supported via the `uploader`
    parameter — set it to a backend instance (R2/OSS/PicGo) to additionally
    upload and use a public URL in markdown. The local copy is always kept
    as a backup, so the hosted URL can be re-derived later.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup
from markdownify import markdownify as html_to_md

from .uploaders import ImageUploader


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------
@dataclass
class Article:
    title: str = ""
    author: str = ""
    account: str = ""               # source-specific (e.g. WeChat 公众号 name); kept for slug only
    published_at: str = ""
    source_url: str = ""
    source_type: str = ""           # wechat / zhihu / xiaohongshu / x / web — slug only
    saved_at: str = ""              # ISO 8601 of when VideoVault grabbed this
    description: str = ""           # for slug only (not in frontmatter)
    tags: list[str] = field(default_factory=list)
    images: list[dict] = field(default_factory=list)  # internal accounting only
    body_html: str = ""             # raw HTML for body — finalize() will MD-ify
    body_md: str = ""               # if you already have markdown, set this


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# HTTP helper
# ---------------------------------------------------------------------------
DEFAULT_DESKTOP_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36"
)


def http_get(url: str, *, headers: dict | None = None, timeout: float = 25.0,
             retries: int = 2) -> httpx.Response:
    """HTTP GET with automatic retry on transient network errors.

    Real-world signal: ``mp.weixin.qq.com``, ``open.feishu.cn`` and other
    domestic CN endpoints occasionally fail with
    ``[SSL: UNEXPECTED_EOF_WHILE_READING]`` or handshake timeouts under
    launchctl-spawned processes. A single retry (with a tiny backoff) almost
    always succeeds; treating it as a hard error fails good tasks.
    """
    import time as _time
    h = {"User-Agent": DEFAULT_DESKTOP_UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    if headers:
        h.update(headers)
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        if attempt > 0:
            _time.sleep(0.6 * attempt)
        try:
            with httpx.Client(follow_redirects=True, timeout=timeout, headers=h) as c:
                r = c.get(url)
                r.raise_for_status()
                return r
        except (httpx.TransportError, httpx.HTTPStatusError) as e:
            last_exc = e
            # Only retry on network/SSL errors, not on HTTP 4xx/5xx
            if isinstance(e, httpx.HTTPStatusError) and 400 <= e.response.status_code < 500:
                raise
            continue
    assert last_exc is not None
    raise last_exc


# ---------------------------------------------------------------------------
# Image processing — shared by all sources
# ---------------------------------------------------------------------------
def _img_src(img) -> str | None:
    return img.get("data-src") or img.get("data-original") or img.get("src")


def _img_ext(url: str, default: str = "jpg") -> str:
    m = re.search(r"wx_fmt=(\w+)", url)
    if m:
        return m.group(1).lower()
    suffix = Path(urlparse(url).path).suffix.lstrip(".")
    return (suffix or default).lower()


def host_image(
    data: bytes,
    *,
    ext: str = "png",
    out_dir: Path,
    uploader: Optional[ImageUploader] = None,
) -> str:
    """Save image bytes to {out_dir}/images/{sha}.{ext} and return the URL
    that markdown should reference.

    Default (uploader=None): returns a **relative path** like `./images/abc.png`
    — perfect for Obsidian and self-contained archives.

    With an uploader: writes the local copy AND tries to upload; on success
    returns the public URL. On upload failure, falls back to the relative
    path (we never lose an image just because the network blipped)."""
    images_dir = out_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)
    sha = hashlib.sha1(data).hexdigest()[:16]
    ext_clean = ext.lstrip(".").lower() or "png"
    path = images_dir / f"{sha}.{ext_clean}"
    if not path.exists():
        path.write_bytes(data)

    if uploader is None:
        return f"./images/{path.name}"
    try:
        return uploader.upload(path, sha)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] image upload failed, using local path: {e}", file=sys.stderr)
        return f"./images/{path.name}"


def process_images(
    body: BeautifulSoup,
    *,
    article: Article,
    out_dir: Path,
    referer: str | None = None,
    uploader: Optional[ImageUploader] = None,
) -> None:
    """Mutate body in place: download every img and rewrite src to the URL
    `host_image()` returned (local relative path by default, hosted URL if
    an uploader is configured)."""
    headers = {"User-Agent": DEFAULT_DESKTOP_UA}
    if referer:
        headers["Referer"] = referer

    import time as _time
    with httpx.Client(timeout=30.0, follow_redirects=True, headers=headers) as client:
        for idx, img in enumerate(body.find_all("img"), 1):
            src = _img_src(img)
            if not src or src.startswith("data:"):
                continue
            # Retry once on transient errors (timeouts, SSL hiccups) before
            # giving up — CDN images (e.g. xhscdn) flake occasionally.
            data: bytes | None = None
            for attempt in range(2):
                if attempt > 0:
                    _time.sleep(0.5)
                try:
                    r = client.get(src)
                    r.raise_for_status()
                    data = r.content
                    break
                except Exception as e:  # noqa: BLE001
                    if attempt == 1:
                        print(f"[warn] image {idx} download failed: {e}",
                              file=sys.stderr)
            if data is None:
                continue

            ext = _img_ext(src)
            new_url = host_image(data, ext=ext, out_dir=out_dir, uploader=uploader)
            article.images.append({"original": src, "hosted": new_url})
            img["src"] = new_url
            for k in ("data-src", "data-original", "data-w", "data-type", "data-ratio"):
                img.attrs.pop(k, None)


# ---------------------------------------------------------------------------
# Render
# ---------------------------------------------------------------------------
def render_markdown(article: Article) -> str:
    """Render with a SLIM frontmatter — only fields Obsidian / readers care
    about. Image accounting is NOT included (markdown body already contains
    image refs; duplicating into frontmatter is noise)."""
    lines = ["---"]

    def emit(key: str, value):
        if value is None or value == "" or value == []:
            return
        if isinstance(value, list):
            # YAML inline array — fine for tags
            lines.append(f"{key}: [{', '.join(json.dumps(v, ensure_ascii=False) for v in value)}]")
        else:
            lines.append(f"{key}: {json.dumps(value, ensure_ascii=False)}")

    emit("title", article.title)
    emit("source_url", article.source_url)
    emit("author", article.author)
    emit("published_at", article.published_at)
    emit("saved_at", article.saved_at)
    emit("tags", article.tags)

    lines.append("---\n")
    if article.title:
        lines.append(f"# {article.title}\n")
    lines.append(article.body_md)
    return "\n".join(lines)


def html_body_to_md(html: str | BeautifulSoup) -> str:
    md = html_to_md(str(html), heading_style="ATX", bullets="-",
                    strip=["script", "style"])
    return re.sub(r"\n{3,}", "\n\n", md).strip()


# ---------------------------------------------------------------------------
# finalize — every source funnels through here
# ---------------------------------------------------------------------------
def slugify(s: str, maxlen: int = 60) -> str:
    s = re.sub(r"[^\w一-鿿]+", "-", s)[:maxlen].strip("-")
    return s or "untitled"


def finalize(
    article: Article,
    out_dir: Path,
    *,
    image_referer: str | None = None,
    uploader: Optional[ImageUploader] = None,
    filename: str = "content.md",
) -> Path:
    """
    If article.body_html is set, process images + convert to md.
    If only article.body_md is set, skip image processing (caller did it).

    Writes a SINGLE file named `filename` (default: content.md) inside
    out_dir, so the ConvertHandler can pick it up at a predictable path.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    article.saved_at = article.saved_at or now_iso()

    if article.body_html and not article.body_md:
        body = BeautifulSoup(article.body_html, "lxml")
        # Decompose noise tags entirely. markdownify's strip= keeps children,
        # so style/script text would leak into the markdown output.
        for noise in body.find_all(["style", "script", "noscript"]):
            noise.decompose()
        # Drop empty headings (decorative h2/h3 with no text).
        for h in body.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
            if not h.get_text(strip=True):
                h.decompose()
        process_images(body, article=article, out_dir=out_dir,
                       referer=image_referer, uploader=uploader)
        article.body_md = html_body_to_md(body)

    md = render_markdown(article)
    out_path = out_dir / filename
    out_path.write_text(md, encoding="utf-8")
    print(f"[done] wrote {out_path}  ({len(article.images)} image(s))")
    return out_path
