"""
DOCX → Markdown via python-docx, with proper table preservation.

Why not mammoth? mammoth has nicer style mapping for prose, but it walks the
document as a flat run stream — when the source uses tables (which Chinese
business reports lean on heavily for 调研对象 / 用户画像 / 数据汇总), each
cell becomes its own paragraph and the table semantics are completely lost.

This reader walks ``document.element.body`` in document order, so paragraphs
and tables stay interleaved exactly as they appear, and tables become real
GFM tables. Headings come from paragraph style names. Bullets/numbered lists
come from style names + numbering. Inline bold/italic from runs.

Image handling: we don't re-extract images here — mammoth's image path is
strictly better (handles ``w:drawing`` properly). If a doc has many images
the caller can decide to fall back. For now, embedded images are written as
``![](inline-image)`` placeholders that the caller can ignore or rehost.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Iterator, Optional

import docx
from docx.document import Document as _Doc
from docx.oxml.ns import qn
from docx.table import Table, _Cell
from docx.text.paragraph import Paragraph


# ── Iterating body in order (python-docx doesn't expose this directly) ──────

def _iter_block_items(parent) -> Iterator:
    """Yield Paragraph / Table objects in document order. Lifted from the
    python-docx recipe — there's no built-in iterator that preserves order."""
    if isinstance(parent, _Doc):
        parent_elm = parent.element.body
    elif isinstance(parent, _Cell):
        parent_elm = parent._tc
    else:
        raise ValueError("unexpected parent")

    for child in parent_elm.iterchildren():
        if child.tag == qn("w:p"):
            yield Paragraph(child, parent)
        elif child.tag == qn("w:tbl"):
            yield Table(child, parent)


# ── Embedded image extraction ────────────────────────────────────────────────

def _extract_embedded_image(
    element, doc_part, images_dir: Optional[Path]
) -> Optional[str]:
    """Find w:drawing/a:blip in an XML element, extract the image blob, save to
    images_dir, return a relative markdown image ref like ``./images/abc123.png``.
    Returns None if no image found or images_dir is None."""
    if images_dir is None:
        return None
    drawings = element.findall(".//" + qn("w:drawing"))
    if not drawings:
        drawings = element.findall(".//" + qn("w:pict"))
    if not drawings:
        return None
    refs: list[str] = []
    for d in drawings:
        for blip in d.findall(".//" + qn("a:blip")):
            r_embed = blip.get(qn("r:embed"))
            if not r_embed or r_embed not in doc_part.rels:
                continue
            rel = doc_part.rels[r_embed]
            try:
                blob = rel.target_part.blob
                ct = rel.target_part.content_type
            except Exception:
                continue
            ext = {
                "image/png": ".png", "image/jpeg": ".jpg",
                "image/gif": ".gif", "image/bmp": ".bmp",
                "image/tiff": ".tiff", "image/x-emf": ".emf",
                "image/x-wmf": ".wmf",
            }.get(ct, ".png")
            h = hashlib.sha1(blob).hexdigest()[:16]
            fname = h + ext
            images_dir.mkdir(parents=True, exist_ok=True)
            (images_dir / fname).write_bytes(blob)
            refs.append(f"![](./images/{fname})")
    return "<br>".join(refs) if refs else None


# ── Inline run rendering ─────────────────────────────────────────────────────

def _render_runs(paragraph: Paragraph) -> str:
    """Walk runs, emit ``**bold**`` / ``*italic*`` markdown."""
    parts: list[str] = []
    for run in paragraph.runs:
        text = run.text
        if not text:
            continue
        # Both styles together → bold-italic
        if run.bold and run.italic:
            parts.append(f"***{text}***")
        elif run.bold:
            parts.append(f"**{text}**")
        elif run.italic:
            parts.append(f"*{text}*")
        else:
            parts.append(text)
    return "".join(parts).strip()


# ── Style → markdown prefix mapping ──────────────────────────────────────────

def _heading_level(style_name: str) -> int | None:
    """Returns 1-6 for "Heading 1" through "Heading 6", else None.
    Also handles localized style names: "标题 1" / "标题 2" (Chinese Word)."""
    if not style_name:
        return None
    s = style_name.lower()
    for prefix in ("heading ", "标题 ", "titre "):  # en / zh / fr
        if s.startswith(prefix):
            try:
                lvl = int(s[len(prefix):].strip())
                if 1 <= lvl <= 6:
                    return lvl
            except ValueError:
                return None
    # Some templates use "Heading1" without space
    m = s.replace("heading", "").replace("标题", "").strip()
    if m.isdigit():
        lvl = int(m)
        if 1 <= lvl <= 6:
            return lvl
    return None


def _is_list_paragraph(paragraph: Paragraph) -> tuple[bool, bool]:
    """Returns (is_list, is_numbered). Uses style name + numPr presence."""
    style = (paragraph.style.name or "").lower() if paragraph.style else ""
    is_list = "list" in style or "bullet" in style or "number" in style
    is_numbered = "number" in style or "ordered" in style
    # XML numPr is the authoritative signal but harder to read; style name is
    # good enough for the common case (Word's built-in List Paragraph style).
    pPr = paragraph._p.pPr
    if pPr is not None and pPr.find(qn("w:numPr")) is not None:
        is_list = True
    return is_list, is_numbered


# ── Table rendering ──────────────────────────────────────────────────────────

def _render_table(table: Table, doc_part=None, images_dir: Optional[Path] = None) -> str:
    """Emit a GFM table. Multi-paragraph cells get joined with `<br>` so the
    structure stays single-row per logical record."""
    rows: list[list[str]] = []
    max_cols = 0
    for r in table.rows:
        cells = []
        for c in r.cells:
            # Join inner paragraphs with <br>; collapse runs of whitespace
            cell_text = "<br>".join(
                _render_runs(p) or p.text.strip() for p in c.paragraphs
            )
            cell_text = cell_text.replace("|", "\\|").strip()
            if not cell_text:
                img_ref = _extract_embedded_image(c._tc, doc_part, images_dir)
                if img_ref:
                    cell_text = img_ref
            cells.append(cell_text)
        rows.append(cells)
        if len(cells) > max_cols:
            max_cols = len(cells)

    if not rows or max_cols == 0:
        return ""

    # Pad short rows so all are the same width.
    for r in rows:
        while len(r) < max_cols:
            r.append("")

    header = rows[0]
    body = rows[1:]
    lines = [
        "| " + " | ".join(header) + " |",
        "|" + "|".join([" --- "] * max_cols) + "|",
    ]
    lines.extend("| " + " | ".join(r) + " |" for r in body)
    return "\n".join(lines)


# ── Paragraph rendering ──────────────────────────────────────────────────────

def _render_paragraph(p: Paragraph) -> str:
    text = _render_runs(p)
    if not text:
        return ""

    style_name = p.style.name if p.style else ""
    lvl = _heading_level(style_name)
    if lvl is not None:
        # Strip bold markers from headings — Word often makes headings bold
        # and that produces "## **text**" which most viewers handle but a
        # few render as literal asterisks.
        text = text.replace("**", "")
        return f"{'#' * lvl} {text}"

    is_list, is_numbered = _is_list_paragraph(p)
    if is_list:
        marker = "1." if is_numbered else "-"
        return f"{marker} {text}"

    # Quote style
    if "quote" in style_name.lower():
        return f"> {text}"

    return text


# ── Public entry ─────────────────────────────────────────────────────────────

def docx_to_markdown(path: Path, *, images_dir: Optional[Path] = None) -> str:
    """Convert .docx → markdown, preserving tables as GFM tables.

    If *images_dir* is provided, embedded images (charts, pictures) inside
    table cells are extracted there and referenced inline via ``![](./images/…)``.
    """
    document = docx.Document(str(path))
    doc_part = document.part
    out: list[str] = []
    for block in _iter_block_items(document):
        if isinstance(block, Paragraph):
            rendered = _render_paragraph(block)
            if rendered:
                out.append(rendered)
        elif isinstance(block, Table):
            rendered = _render_table(block, doc_part=doc_part, images_dir=images_dir)
            if rendered:
                out.append(rendered)
    return "\n\n".join(out)
