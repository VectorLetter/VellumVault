"""
Generic web page → Markdown.

Pipeline:
  1. Try site-specific selector (GitHub README, Substack, etc.) — best fidelity.
  2. Fall back to Mozilla Readability (preserves more structure than trafilatura,
     including images).
  3. Last resort: trafilatura.

Metadata always comes from trafilatura's extractor (best at <meta> parsing).
"""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import urlparse

import trafilatura
from bs4 import BeautifulSoup
from readability import Document
from trafilatura.metadata import extract_metadata

from .common import Article, http_get, finalize, now_iso


# ---------------------------------------------------------------------------
# Site-specific selectors. Add more here as needed.
# Each entry: (domain_substring, css_selector)
# ---------------------------------------------------------------------------
SITE_SELECTORS: list[tuple[str, str]] = [
    ("github.com",    "article.markdown-body"),
    ("substack.com",  "div.body.markup"),
    ("medium.com",    "article"),
    ("claude.com",    "div.u-rich-text-blog, article, main"),
    ("anthropic.com", "article, [class*='rich-text-blog'], main"),
]


def _site_specific_body(url: str, html: str) -> str | None:
    host = urlparse(url).netloc.lower()
    for needle, sel in SITE_SELECTORS:
        if needle in host:
            node = BeautifulSoup(html, "lxml").select_one(sel)
            if node:
                return str(node)
    return None


def _readability_body(html: str) -> str | None:
    try:
        doc = Document(html)
        summary = doc.summary(html_partial=True)  # full HTML for parsing
        if summary and len(summary) > 200:
            return summary
    except Exception:
        return None
    return None


def _trafilatura_body(html: str) -> str | None:
    return trafilatura.extract(
        html,
        output_format="html",
        include_images=True,
        include_links=True,
        include_tables=True,
        favor_recall=True,
    )


# ---------------------------------------------------------------------------
# Image URL fixup: Next.js / Vercel wrap real CDN URLs in /_next/image?url=...
# Decode those so we hit the real CDN, not the proxy.
# ---------------------------------------------------------------------------
def _unwrap_next_images(body_html: str, base_url: str) -> str:
    soup = BeautifulSoup(body_html, "lxml")
    base = f"{urlparse(base_url).scheme}://{urlparse(base_url).netloc}"
    from urllib.parse import unquote, urljoin
    for img in soup.find_all("img"):
        src = img.get("src", "")
        if not src:
            continue
        m = re.search(r"/_next/image\?url=([^&]+)", src)
        if m:
            img["src"] = unquote(m.group(1))
        elif src.startswith("/"):
            img["src"] = urljoin(base, src)
    return str(soup)


def convert(url: str, out_dir: Path, *, uploader=None) -> Path:
    print(f"[info] web: fetching {url}")
    html = http_get(url).text

    # Layered extraction: site → readability → trafilatura.
    body_html = (
        _site_specific_body(url, html)
        or _readability_body(html)
        or _trafilatura_body(html)
    )
    if not body_html:
        raise RuntimeError("Could not extract body from this page.")

    body_html = _unwrap_next_images(body_html, url)

    meta = extract_metadata(html)
    art = Article(
        source_url=url,
        source_type="web",
        saved_at=now_iso(),
        title=(meta.title if meta else "") or "",
        author=(meta.author if meta else "") or "",
        account=(meta.sitename if meta else "") or "",
        published_at=(meta.date if meta else "") or "",
        description=(meta.description if meta else "") or "",
    )
    art.body_html = body_html
    return finalize(art, out_dir, image_referer=url, uploader=uploader)
