"""
Local file → Markdown.

Dispatches by extension:
  .pdf          → pymupdf4llm  (best fidelity, table-aware, font-based headings)
  .docx         → mammoth      (preserves headings/lists/tables, custom image handler)
  .doc (legacy) → markitdown   (best-effort; uses libreoffice if available)
  .txt / .md    → read as-is

Image handling: extractors return markdown that references either:
  - a temp local path (pdf, docx custom handler) → ``host_image()`` writes it
    to ``{out_dir}/images/`` and returns ``./images/sha.ext`` (or a hosted URL
    when an ``uploader`` is supplied).
  - an inline data URI (markitdown) → decoded then routed through ``host_image()``.

The resulting markdown's image references end up as relative-path or hosted
URLs depending on the ``uploader`` argument.
"""
from __future__ import annotations

import base64
import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Optional

from .common import Article, finalize, host_image, now_iso
from .postprocess import cleanup_markdown
from .uploaders import ImageUploader


# ---------------------------------------------------------------------------
# Extractors — each returns (markdown_body, title_hint)
# ---------------------------------------------------------------------------
def _from_pdf_vision(path: Path, *, prompt: str | None = None) -> tuple[str, str]:
    """Full vision mode — every page through the VL model. Best quality."""
    from . import vision
    pages = vision.vision_pages(path, prompt=prompt or vision.DEFAULT_PROMPT)
    md = "\n\n".join(pages[i] for i in sorted(pages))
    return md, path.stem


def _detect_pdf_genre(path: Path) -> str:
    """
    Classify PDF into 'doc' / 'ppt' / 'scan' to pick the right strategy.

    Signals used:
      - page aspect ratio (PPT is usually landscape ≥ 1.2)
      - median text characters per page (scan ≈ 0, doc large, ppt small)
      - image-area coverage per page (ppt high, doc low)
    """
    import pymupdf
    doc = pymupdf.open(path)
    try:
        n = len(doc)
        if n == 0:
            return "doc"
        widths = [p.rect.width for p in doc]
        heights = [p.rect.height for p in doc]
        text_lens = [len(p.get_text("text").strip()) for p in doc]
        img_ratios = []
        for p in doc:
            page_area = p.rect.width * p.rect.height
            img_area = 0.0
            try:
                for info in p.get_image_info():
                    bbox = info.get("bbox")
                    if bbox:
                        img_area += (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
            except Exception:
                pass
            img_ratios.append(img_area / page_area if page_area else 0.0)
    finally:
        doc.close()

    avg_aspect = sum(w / h for w, h in zip(widths, heights)) / n
    median_text = sorted(text_lens)[n // 2]
    avg_img_ratio = sum(img_ratios) / n

    # Scan: barely any text layer.
    if median_text < 20:
        return "scan"
    # PPT: landscape pages OR images cover > 40% of page area on average.
    if avg_aspect > 1.2 or avg_img_ratio > 0.4:
        return "ppt"
    return "doc"


def _from_pdf_auto(path: Path, *, out_dir: Path,
                   uploader: Optional[ImageUploader] = None) -> tuple[str, str]:
    """
    Genre-aware PDF conversion. See _detect_pdf_genre.
    """
    from . import vision

    genre = _detect_pdf_genre(path)
    print(f"[info] detected PDF genre: {genre}", flush=True)

    if genre == "scan":
        return _from_pdf_vision(path, prompt=vision.DEFAULT_PROMPT)
    if genre == "ppt":
        return _from_pdf_vision(path, prompt=vision.PPT_PROMPT)

    # genre == "doc": hybrid logic.
    import pymupdf
    import pymupdf4llm

    threshold = int(os.getenv("VISION_AUTO_THRESHOLD", "80"))
    doc = pymupdf.open(path)
    try:
        page_texts = [p.get_text("text") for p in doc]
    finally:
        doc.close()

    def _density(t: str) -> int:
        return len(t.replace(" ", "").replace("\n", "").replace("\t", ""))

    sparse = [i for i, t in enumerate(page_texts) if _density(t) < threshold]
    dense = [i for i in range(len(page_texts)) if i not in sparse]
    print(f"[info] auto mode: {len(sparse)}/{len(page_texts)} pages → vision, "
          f"{len(dense)} → pymupdf4llm", flush=True)

    vision_md = vision.vision_pages(path, pages_to_process=sparse) if sparse else {}

    text_md_pages: dict[int, str] = {}
    if dense:
        img_dir = Path(tempfile.mkdtemp(prefix="md-pdf-img-"))
        try:
            chunks = pymupdf4llm.to_markdown(
                str(path),
                pages=dense,
                page_chunks=True,
                write_images=True,
                image_path=str(img_dir),
                image_format="png",
            )
            for chunk in chunks:
                idx = chunk.get("metadata", {}).get("page")
                if idx is None:
                    continue
                if idx not in dense and (idx - 1) in dense:
                    idx -= 1
                text_md_pages[idx] = _rehost_local_images(
                    chunk["text"], img_dir, out_dir=out_dir, uploader=uploader,
                )
        finally:
            shutil.rmtree(img_dir, ignore_errors=True)

    parts: list[str] = []
    for i in range(len(page_texts)):
        if i in vision_md and vision_md[i]:
            parts.append(vision_md[i])
        elif i in text_md_pages and text_md_pages[i].strip():
            parts.append(text_md_pages[i])
    md = "\n\n".join(parts)
    md = _merge_cross_page_tables(md)
    return md, path.stem


def _from_pdf(path: Path, *, out_dir: Path,
              uploader: Optional[ImageUploader] = None) -> tuple[str, str]:
    import pymupdf4llm
    img_dir = Path(tempfile.mkdtemp(prefix="md-pdf-img-"))
    try:
        md = pymupdf4llm.to_markdown(
            str(path),
            write_images=True,
            image_path=str(img_dir),
            image_format="png",
        )
        md = _rehost_local_images(md, img_dir, out_dir=out_dir, uploader=uploader)
    finally:
        shutil.rmtree(img_dir, ignore_errors=True)
    md = _merge_cross_page_tables(md)
    return md, path.stem


def _merge_cross_page_tables(md: str) -> str:
    """Stitch cross-page tables that pymupdf4llm splits."""
    sep_re = re.compile(r"^\s*\|[\s\|\-:]+\|\s*$")
    row_re = re.compile(r"^\s*\|.*\|\s*$")
    lines = md.split("\n")
    drop: set[int] = set()
    i = 0
    n = len(lines)
    while i < n:
        a = lines[i]
        if not (row_re.match(a) and not sep_re.match(a)):
            i += 1
            continue
        j = i + 1
        while j < n and not lines[j].strip():
            j += 1
        if (
            j + 1 < n
            and row_re.match(lines[j]) and not sep_re.match(lines[j])
            and sep_re.match(lines[j + 1])
            and a.count("|") == lines[j + 1].count("|")
        ):
            for k in range(i + 1, j):
                drop.add(k)
            drop.add(j + 1)
            i = j + 2
            continue
        i += 1
    return "\n".join(l for k, l in enumerate(lines) if k not in drop)


def _from_docx(path: Path, *, out_dir: Path,
               uploader: Optional[ImageUploader] = None) -> tuple[str, str]:
    """DOCX → Markdown.

    Strategy: python-docx for body (preserves table structure as GFM tables —
    mammoth flattens every cell into its own paragraph and you lose the
    semantics). Then run mammoth purely for image extraction and splice
    the hosted image URLs back in.

    If python-docx fails (corrupt doc, unsupported element), fall back to
    mammoth so the user still gets *something* — possibly without tables."""
    try:
        from .docx_reader import docx_to_markdown
        md = docx_to_markdown(path, images_dir=out_dir / "images")
    except Exception as e:
        print(f"[warn] python-docx failed ({e}); falling back to mammoth", flush=True)
        md = _from_docx_mammoth(path, out_dir=out_dir, uploader=uploader)
        return md, path.stem

    # docx_to_markdown now extracts embedded images inline (in table cells
    # and paragraphs) to images_dir. No need to re-extract and append at the
    # end — that was only needed when we couldn't inline them.
    return md, path.stem


def _from_docx_mammoth(path: Path, *, out_dir: Path,
                       uploader: Optional[ImageUploader] = None) -> str:
    import mammoth

    def _img_handler(image):
        with image.open() as src:
            data = src.read()
        ext = (image.content_type or "image/png").split("/")[-1]
        url = host_image(data, ext=ext, out_dir=out_dir, uploader=uploader)
        return {"src": url}

    with open(path, "rb") as f:
        result = mammoth.convert_to_markdown(
            f, convert_image=mammoth.images.img_element(_img_handler)
        )
    return _clean_mammoth_output(result.value)


def _extract_docx_images(path: Path, *, out_dir: Path,
                         uploader: Optional[ImageUploader] = None) -> str:
    """Pull images out of a docx via the zip backing store. Returns a markdown
    snippet with one ``![](url)`` per image, or empty string if none."""
    import zipfile
    refs: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            for name in zf.namelist():
                if not name.startswith("word/media/"):
                    continue
                ext = name.rsplit(".", 1)[-1].lower() if "." in name else "png"
                if ext not in {"png", "jpg", "jpeg", "gif", "webp", "bmp"}:
                    continue
                data = zf.read(name)
                url = host_image(data, ext=ext, out_dir=out_dir, uploader=uploader)
                refs.append(f"![]({url})")
    except (zipfile.BadZipFile, KeyError):
        return ""
    return "\n\n".join(refs)


def _clean_mammoth_output(md: str) -> str:
    def _heading_clean(m: re.Match) -> str:
        hashes, text = m.group(1), m.group(2)
        text = re.sub(r"_{2}(.+?)_{2}", r"\1", text)
        text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
        text = re.sub(r"(\d)\\\.", r"\1.", text)
        return f"{hashes} {text.strip()}"
    return re.sub(r"^(#{1,6})\s+(.+?)\s*$", _heading_clean, md, flags=re.MULTILINE)


def _from_doc(path: Path, *, out_dir: Path,
              uploader: Optional[ImageUploader] = None) -> tuple[str, str]:
    """Old .doc format — markitdown (shells out to libreoffice if available)."""
    try:
        from markitdown import MarkItDown
    except ImportError as e:
        raise RuntimeError(
            "markitdown not installed — required for legacy .doc files."
        ) from e
    md = MarkItDown()
    result = md.convert(str(path))
    body = _rehost_data_uris(result.text_content, out_dir=out_dir, uploader=uploader)
    return body, path.stem


def _from_text(path: Path, *, out_dir: Path,
               uploader: Optional[ImageUploader] = None) -> tuple[str, str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    return text, path.stem


# ---------------------------------------------------------------------------
# Image rehosting helpers
# ---------------------------------------------------------------------------
def _rehost_local_images(md: str, img_dir: Path, *, out_dir: Path,
                         uploader: Optional[ImageUploader] = None) -> str:
    """Find ![](path) where path is inside img_dir, save via host_image, rewrite URL."""
    pattern = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")

    def repl(m: re.Match) -> str:
        alt, src = m.group(1), m.group(2)
        candidate = (img_dir / Path(src).name)
        if not candidate.exists():
            candidate = Path(src)
            if not candidate.is_absolute() and not candidate.exists():
                return m.group(0)
        try:
            data = candidate.read_bytes()
        except OSError:
            return m.group(0)
        ext = candidate.suffix.lstrip(".") or "png"
        new_url = host_image(data, ext=ext, out_dir=out_dir, uploader=uploader)
        return f"![{alt}]({new_url})"

    return pattern.sub(repl, md)


_DATA_URI_RE = re.compile(
    r"!\[([^\]]*)\]\(data:image/(\w+);base64,([A-Za-z0-9+/=]+)\)"
)


def _rehost_data_uris(md: str, *, out_dir: Path,
                      uploader: Optional[ImageUploader] = None) -> str:
    """Decode data:image/... base64 refs and route through host_image."""
    def repl(m: re.Match) -> str:
        alt, ext, b64 = m.group(1), m.group(2), m.group(3)
        try:
            data = base64.b64decode(b64)
        except (ValueError, base64.binascii.Error):
            return m.group(0)
        url = host_image(data, ext=ext, out_dir=out_dir, uploader=uploader)
        return f"![{alt}]({url})"
    return _DATA_URI_RE.sub(repl, md)


# ---------------------------------------------------------------------------
# Public entry
# ---------------------------------------------------------------------------
_DISPATCH = {
    ".pdf":      ("pdf",  _from_pdf),
    ".docx":     ("docx", _from_docx),
    ".doc":      ("doc",  _from_doc),
    ".txt":      ("txt",  _from_text),
    ".md":       ("md",   _from_text),
    ".markdown": ("md",   _from_text),
}


def convert(
    path: str | Path,
    out_dir: Path,
    *,
    mode: str = "text",
    uploader: Optional[ImageUploader] = None,
) -> Path:
    """
    mode (PDF only; ignored for other formats):
      "text"        — pymupdf4llm only (default, fast, free)
      "vision"      — every PDF page through the VL model (slowest, best)
      "vision-auto" — VL fallback for sparse / PPT / scan pages (smart)
    """
    p = Path(path).expanduser().resolve()
    if not p.exists():
        raise FileNotFoundError(p)
    ext = p.suffix.lower()
    if ext not in _DISPATCH:
        raise RuntimeError(f"Unsupported file type: {ext}")
    source_type, fn = _DISPATCH[ext]

    # PDF: pick extractor by mode.
    if ext == ".pdf":
        if mode == "vision":
            # _from_pdf_vision doesn't need out_dir/uploader (vision_pages
            # produces inline markdown without image references).
            body_md, title = _from_pdf_vision(p)
        elif mode == "vision-auto":
            body_md, title = _from_pdf_auto(p, out_dir=out_dir, uploader=uploader)
        else:
            body_md, title = _from_pdf(p, out_dir=out_dir, uploader=uploader)
    else:
        body_md, title = fn(p, out_dir=out_dir, uploader=uploader)

    print(f"[info] file: {source_type} ({mode}) → {p.name}")

    # Post-process to fix the empirically observed failure modes (CJK NFKC,
    # watermark stripping, sentence-echo collapse, escape cleanup, etc.).
    # See convert/postprocess.py for the full list of passes.
    body_md = cleanup_markdown(body_md, source_type=source_type)

    # Title selection strategy:
    #   .txt / .md  → the user already named the file meaningfully; trust path.stem
    #                  (don't pick a random H2 from inside the body)
    #   .pdf / .doc / .docx → no semantic filename; mine the first substantial
    #                          heading from the body. Strip it out of the body so
    #                          the rendered H1 (from frontmatter) doesn't duplicate it.
    if source_type in ("txt", "md"):
        title = p.stem
    else:
        for hm in re.finditer(r"^(#{1,3})\s+(.+?)\s*$", body_md, re.MULTILINE):
            candidate = hm.group(2).strip()
            meaningful = re.sub(r"[\W_]+", "", candidate, flags=re.UNICODE)
            if len(meaningful) >= 3:
                title = re.sub(r"\*\*(.+?)\*\*", r"\1", candidate)
                title = re.sub(r"_{2}(.+?)_{2}", r"\1", title)
                title = re.sub(r"\*(.+?)\*", r"\1", title).strip()
                body_md = body_md.replace(hm.group(0), "", 1).lstrip("\n")
                break

    # Frontmatter renders an H1 for the title, so internal headings must shift
    # down to avoid competing H1s. If the body has multiple H1s (e.g. a multi-
    # chapter report), shift ALL headings by 1 to preserve relative hierarchy.
    # If only isolated H1s remain, just demote those to H2 (legacy behavior).
    remaining_h1s = re.findall(r"^#\s+.+$", body_md, re.MULTILINE)
    if len(remaining_h1s) > 1:
        def _shift_all(m: re.Match) -> str:
            hashes = m.group(1)
            text = m.group(2)
            new_level = min(6, len(hashes) + 1)
            return "#" * new_level + " " + text
        body_md = re.sub(r"^(#{1,5})\s+(.+?)\s*$", _shift_all, body_md, flags=re.MULTILINE)
    else:
        def _h1_repl(m: re.Match) -> str:
            text = m.group(1).strip()
            meaningful = re.sub(r"[\W_]+", "", text, flags=re.UNICODE)
            return "" if len(meaningful) < 3 else f"## {text}"
        body_md = re.sub(r"^#\s+(.+?)\s*$", _h1_repl, body_md, flags=re.MULTILINE)
    body_md = re.sub(r"\n{3,}", "\n\n", body_md).strip()

    # Count images for the report (after rehosting they're hosted URLs).
    img_count = len(re.findall(r"!\[[^\]]*\]\(", body_md))

    art = Article(
        source_url=str(p),
        source_type=source_type,
        title=title,
        saved_at=now_iso(),
        body_md=body_md,            # already markdown — finalize will skip HTML path
    )
    # Populate images list with the count for the report only.
    art.images = [{"original": "(local file)", "hosted": "(see body)"}] * img_count
    return finalize(art, out_dir, uploader=uploader)
