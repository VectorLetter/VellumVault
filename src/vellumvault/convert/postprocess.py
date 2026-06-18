"""
Markdown post-processing for converted PDF/DOCX output.

Real-world Chinese business reports (调研/PPT 导出 PDF/带水印的内部文档) hit
several reproducible failure modes that no single extractor fixes on its own.
Rather than swapping engines for each problem, normalize the output here:

    NFKC          ⼯⽌⻛ → 工止风  (CJK Compatibility Forms from PPT exports)
    Watermarks    "内部资料禁止外传" repeated on every page → drop
    N-gram echo   sentence appearing 2-3× in a row (watermark bleed into prose) → keep one
    Bold style    __x__  → **x**       (asterisks render in more viewers)
    Over-escape   "2\\-3年" → "2-3年"  (mammoth/markitdown escape every punct in CJK)
    Empty bullets dangling "- " / "- \"\"" lines → drop

Order matters: NFKC first (so dedup sees normalized text), then watermarks
(uses page count), then N-gram dedup, then cosmetic.

All passes are pure-Python regex + string ops; safe on any markdown.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter


# ── 1. Unicode normalization ─────────────────────────────────────────────────

# CJK Radicals Supplement (U+2E80–U+2EFF) — NFKC does NOT decompose these
# because they're "radical glyphs" not "compatibility decompositions". But PDF
# extractors love to spit them out for the simplified-form characters they
# represent (especially ⻛ for 风, ⻅ for 见). Map the common ones manually.
_CJK_RADICAL_MAP = {
    "⻛": "风", "⻅": "见", "⻓": "长", "⻔": "门", "⻄": "西",
    "⻜": "飞", "⻢": "马", "⻤": "鬼", "⻥": "鱼", "⻦": "鸟",
    "⻩": "黄", "⻬": "齐", "⻮": "齿", "⻰": "龙", "⻳": "龟",
    "⻁": "虎", "⻂": "衣", "⻇": "巾",
    "⻆": "角", "⻇": "巾", "⻊": "走",
    "⻈": "讠", "⻉": "贝", "⻋": "车",
}


def nfkc_normalize(md: str) -> str:
    """Collapse CJK Compatibility / half-width forms to their canonical glyph.

    Two passes:
    1. NFKC — covers ~1500 substitutions including the Compatibility Ideographs
       block (U+F900–U+FAFF) and half-width forms.
    2. Manual map for the CJK Radicals Supplement block (U+2E80–U+2EFF), which
       NFKC leaves alone because those code points are formally "radicals" not
       "compatibility variants" — but pdf extractors of PPT-derived files use
       them as if they were regular characters."""
    md = unicodedata.normalize("NFKC", md)
    return md.translate(str.maketrans(_CJK_RADICAL_MAP))


# ── 2. Repeating watermark stripping ─────────────────────────────────────────

# A line is a watermark candidate when it's CJK-heavy, short-ish, and recurs.
_WM_MIN_OCCURRENCES = 3        # appears on ≥ this many "pages" (== chunks separated by ≥2 blank lines)
_WM_MAX_LINE_LEN = 60          # watermarks are short; full paragraphs aren't watermarks


def strip_repeated_watermarks(md: str) -> str:
    """Drop lines that recur identically on most pages.

    Heuristic: any short line (≤60 chars, after stripping) that appears at
    least 3 times among non-blank lines is treated as a watermark. We're
    conservative — never strip lines containing markdown structural tokens
    (#, |, ![, table separators) so real content can't be eaten by accident."""
    lines = md.split("\n")
    counts: Counter[str] = Counter()
    for ln in lines:
        s = ln.strip()
        if not s or len(s) > _WM_MAX_LINE_LEN:
            continue
        # Skip anything that's clearly structural markdown.
        if s.startswith(("#", "|", "![", "```", ">", "---")):
            continue
        # Heading/list/bold-leading lines are structural even if short.
        if re.match(r"^[-*+]\s|^\d+[.)]\s|^\*\*", s):
            continue
        counts[s] += 1

    watermarks = {s for s, c in counts.items() if c >= _WM_MIN_OCCURRENCES}
    if not watermarks:
        return md

    return "\n".join(ln for ln in lines if ln.strip() not in watermarks)


# Some PDFs emit watermark text intra-line, separated by extra spaces, e.g.
#   "内 部 资 料 禁 ⽌ 外 传 内 部 资 料 禁 ⽌ 外 传 内 部 资 料 禁 ⽌ 外 传 ..."
# These won't be caught by the line-level watermark pass because they're
# embedded in / next to real content. Match a phrase that repeats inline.
def strip_inline_watermark_phrases(md: str, phrases: list[str] | None = None) -> str:
    """Drop inline-repeated short phrases (spaces between every char are
    normalized first). Works on text that NFKC may have already touched."""
    if not phrases:
        # Auto-detect: find any 4-8 char CJK phrase that repeats ≥2× in a row
        # with optional spacing between chars. Limit to one auto-pass.
        return _auto_strip_inline_repeats(md)
    out = md
    for phrase in phrases:
        # Build regex: "X" → "X\s*X\s*X..." matches 2+ adjacent repeats
        spaced = r"\s*".join(re.escape(c) for c in phrase)
        out = re.sub(
            rf"(?:{spaced}\s*){{2,}}", "", out, flags=re.UNICODE,
        )
    return out


_AUTO_PHRASE_RE = re.compile(
    # 4-12 CJK chars (with optional intra-char spaces) repeated 2+ times.
    r"((?:[一-鿿]\s?){4,12})(?:\1){1,}",
    flags=re.UNICODE,
)

# A single CJK char followed by a whitespace, repeated 4+ times.
# Real Chinese prose almost never has spaces between every character —
# the only common source is text that was positioned char-by-char by a PDF
# rendering pipeline (watermarks, vertical text, image-overlaid headers).
_SPACED_CJK_RUN_RE = re.compile(
    r"(?:[一-鿿]\s+){4,}[一-鿿]?",
    flags=re.UNICODE,
)


def _auto_strip_inline_repeats(md: str) -> str:
    """Two-pass cleanup for watermark-style text bleed:

    Pass 1: collapse adjacent repeats of the same 4-12 char phrase
            ("内部资料禁止外传内部资料禁止外传..." → "内部资料禁止外传").
    Pass 2: detect what the watermark phrase IS by finding any short CJK
            phrase whose all-on-one-line frequency is suspicious, then
            sweep it (with optional intra-char spacing) across the entire
            document including mid-line occurrences.

    Pass 2 catches the case where the watermark is interleaved INSIDE a
    content line, e.g. "内 部 **某结论** 资 料 整体上..." — pymupdf reads
    the watermark overlay positionally and stitches it inline."""

    # Pass 1
    md = _AUTO_PHRASE_RE.sub(lambda m: m.group(1).rstrip(), md)

    # Pass 2: discover candidate watermark phrases (no spaces) from any
    # collapsed adjacent-run we found in pass 1's territory.
    candidates = _AUTO_PHRASE_RE.findall(md)
    # Also pull every long spaced-CJK run as a candidate phrase source.
    for run in _SPACED_CJK_RUN_RE.findall(md):
        compact = re.sub(r"\s+", "", run)
        if 4 <= len(compact) <= 12:
            candidates.append(compact)

    if not candidates:
        # Even with no candidate phrase, collapse very long spaced-CJK runs
        # — these are nearly always watermarks no matter the wording.
        return _SPACED_CJK_RUN_RE.sub("", md)

    # Take the most common short-CJK candidate as the watermark phrase.
    counts: Counter[str] = Counter()
    for phrase in candidates:
        compact = re.sub(r"\s+", "", phrase).strip()
        if compact:
            counts[compact] += 1
    watermark, freq = counts.most_common(1)[0]

    # Strip the full watermark phrase first (with or without intra-char spaces).
    spaced_full = r"\s*".join(re.escape(c) for c in watermark)
    md = re.sub(spaced_full, "", md, flags=re.UNICODE)

    # Then strip every 2+ char substring of the watermark phrase BUT only
    # when intra-char spaces are present. This catches the case where pymupdf
    # interleaves "内 部 ... 资 料 ... 禁 止" inline with content text —
    # we only kept enough chars together to be 2-3-grams, not the full phrase.
    # Requiring intra-char spaces avoids false-positive removal of real words
    # (e.g. "内部" by itself is a common Chinese word — we'd never want to
    # drop it, but "内 部" with a space is almost always watermark bleed).
    for n in range(min(len(watermark), 4), 1, -1):
        for i in range(len(watermark) - n + 1):
            substr = watermark[i : i + n]
            # Require at least one mandatory space between adjacent chars.
            spaced_sub = r"\s+".join(re.escape(c) for c in substr)
            md = re.sub(spaced_sub, "", md, flags=re.UNICODE)

    # Belt and suspenders: any remaining long spaced-CJK run is also a
    # watermark fragment with high probability.
    md = _SPACED_CJK_RUN_RE.sub("", md)

    return md


# ── 3. N-gram dedup (sentence-level echo from watermark/column overlap) ──────

def collapse_repeated_runs(md: str, *, min_len: int = 20) -> str:
    """If a substring of length ≥ min_len repeats immediately after itself
    (possibly with whitespace between), keep one copy.

    Real failure case from a survey-report PDF:
      '58招聘存在安全⻛险问题的⽤户中...58招聘存在安全⻛险问题的⽤户中...招聘存在...'
    Three near-identical runs glued together because the PDF had a watermark
    over a multi-column block and pymupdf read each column variant in turn."""
    # Run line-by-line; cross-line echoes are real paragraph structure.
    out_lines: list[str] = []
    for line in md.split("\n"):
        if len(line) < min_len * 2:
            out_lines.append(line)
            continue
        out_lines.append(_collapse_line_repeats(line, min_len))
    return "\n".join(out_lines)


def _collapse_line_repeats(line: str, min_len: int) -> str:
    """Two-stage collapse:

    Stage A: adjacent exact repeats — "ABCABC" → "ABC". Greedy by length.
    Stage B: non-adjacent repeats of the same 8+ char substring on the same
             line. PDFs with multi-column layouts or watermarks frequently
             produce sentences like:
                 "...而有6成的用户未亲身经历却对16%),而有6成的用户未亲身经历却对)..."
             where the same 14-char phrase appears 3-4 times separated by
             progressively-shorter junk. Stage A misses these (they aren't
             adjacent). Stage B finds the longest substring that appears 3+
             times and removes all but the first occurrence."""

    # Stage A: adjacent exact repeats
    changed = True
    while changed:
        changed = False
        n = len(line)
        for length in range(min(n // 2, 200), min_len - 1, -1):
            for start in range(n - 2 * length + 1):
                a = line[start : start + length]
                b = line[start + length : start + 2 * length]
                if a == b and a.strip():
                    line = line[: start + length] + line[start + 2 * length :]
                    changed = True
                    break
            if changed:
                break

    # Stage B: non-adjacent triple-repeat phrases. Conservative: only fires
    # when the same 8+ char substring appears at least 3 times on this line.
    # Bail after a few rounds to bound worst-case cost on long lines.
    for _ in range(5):
        phrase = _find_repeated_substring(line, min_len=8, min_repeats=3)
        if not phrase:
            break
        first = line.find(phrase)
        if first < 0:
            break
        # Find every occurrence after the first; drop them.
        i = first + len(phrase)
        rest = line[i:].replace(phrase, "")
        line = line[: i] + rest

    return line


def _find_repeated_substring(s: str, *, min_len: int, min_repeats: int) -> str:
    """Return the longest substring of s (length ≥ min_len) that occurs at
    least min_repeats times in s. Empty string if none. O(n²) — fine for
    line-length inputs (typically ≤ 1000 chars)."""
    best = ""
    n = len(s)
    # Walk lengths large→small; stop early at first hit (greedy is fine
    # because we'll re-run the outer caller on the result).
    for length in range(min(n // min_repeats, 200), min_len - 1, -1):
        seen: dict[str, int] = {}
        for i in range(n - length + 1):
            sub = s[i : i + length]
            if not sub.strip() or not re.search(r"[一-鿿]", sub):
                continue
            seen[sub] = seen.get(sub, 0) + 1
            if seen[sub] >= min_repeats and len(sub) > len(best):
                best = sub
        if best:
            return best
    return best


# ── 4. Bold marker normalization ─────────────────────────────────────────────

_UNDERSCORE_BOLD_RE = re.compile(r"(?<!_)__([^_\n][^\n]*?)__(?!_)")


def normalize_bold(md: str) -> str:
    """``__x__`` → ``**x**``. Asterisk-bold is rendered by every major viewer
    (Obsidian, GitHub, VS Code); underscore-bold breaks in CJK contexts
    because zero-width-joining + adjacency with non-ASCII confuses parsers."""
    return _UNDERSCORE_BOLD_RE.sub(r"**\1**", md)


# ── 5. CJK over-escape cleanup ───────────────────────────────────────────────

# mammoth + markitdown both backslash-escape ordinary punctuation that has
# no special meaning when adjacent to CJK. Strip the escape in that context.
_CJK_ESCAPE_RE = re.compile(
    r"\\([-.,;:!?()\[\]{}+/])",
)


def unescape_cjk_punct(md: str) -> str:
    """Remove backslash before punctuation when CJK is on either side.

    Don't touch escapes in code blocks (we'd break them); use a quick
    fence-aware pass that toggles on ``` boundaries."""
    out_lines = []
    in_fence = False
    for line in md.split("\n"):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            out_lines.append(line)
            continue
        if in_fence:
            out_lines.append(line)
            continue
        out_lines.append(_unescape_line(line))
    return "\n".join(out_lines)


def _unescape_line(line: str) -> str:
    def repl(m: re.Match) -> str:
        i = m.start()
        before = line[i - 1] if i > 0 else ""
        after = line[m.end()] if m.end() < len(line) else ""
        # Strip the backslash if either neighbor is CJK, or both neighbors
        # are digits/letters (`2\-3` "2-3" range).
        if _is_cjk(before) or _is_cjk(after):
            return m.group(1)
        if before.isalnum() and after.isalnum():
            return m.group(1)
        return m.group(0)
    return _CJK_ESCAPE_RE.sub(repl, line)


def _is_cjk(ch: str) -> bool:
    if not ch:
        return False
    cp = ord(ch)
    # CJK Unified + Extension A + common punctuation
    return (
        0x4E00 <= cp <= 0x9FFF
        or 0x3400 <= cp <= 0x4DBF
        or 0x3000 <= cp <= 0x303F
        or 0xFF00 <= cp <= 0xFFEF
    )


# ── 6. Empty-bullet / dangling-marker cleanup ────────────────────────────────

_EMPTY_BULLET_RE = re.compile(r"^[ \t]*[-*+](?:\s+[\"“”'‘’]+)?\s*$")


def drop_empty_bullets(md: str) -> str:
    """Drop bullet lines whose payload is empty or whitespace/quotes only.

    Mammoth produces ``- \\n    - **【痛点】**`` for nested lists where the
    outer level is just structural; rendering shows a dot floating in space."""
    return "\n".join(ln for ln in md.split("\n") if not _EMPTY_BULLET_RE.match(ln))


# ── 7. Demote key-value headings ─────────────────────────────────────────────
# Vision models sometimes promote attribute lines ("年龄性别：30-44岁女性")
# to headings because they're displayed in bold/large font in the PDF.
# These lines have a distinctive "label:value" shape and should be bold text.

_KV_HEADING_RE = re.compile(
    r"^(#{2,6})\s+"           # heading marker (H2-H6)
    r"(.{2,8})"               # short label (2-8 chars)
    r"[:：]"                   # colon separator
    r"(.+?)\s*$",             # value
    re.MULTILINE,
)

# Labels that strongly signal a persona/profile attribute — demote these
# unconditionally when they appear as headings.
_PERSONA_LABELS = frozenset([
    "年龄性别", "年龄", "性别", "婚育情况", "婚育", "婚姻",
    "生活城市", "城市", "居住地",
    "目标职业", "职业", "工作",
])


def demote_kv_headings(md: str) -> str:
    """Convert key:value headings to bold text when the label matches
    a known persona-attribute pattern."""
    def _repl(m: re.Match) -> str:
        label = m.group(2).strip()
        value = m.group(3).strip()
        if label in _PERSONA_LABELS:
            return f"**{label}：{value}**"
        return m.group(0)
    return _KV_HEADING_RE.sub(_repl, md)


# ── 7b. Collapse "heading + dot-rating" pairs ────────────────────────────────
# Vision models sometimes render persona radar-chart labels as headings
# followed by a bullet of dots:
#     #### 通勤情况
#     - ●●●
# Collapse these into a single bold line: **通勤情况**：●●●

_DOT_RATING_RE = re.compile(
    r"^(#{2,6})\s+(.{1,8})\s*\n"   # short heading
    r"[-*]\s*([●○•·\s]+)\s*$",     # bullet of dots
    re.MULTILINE,
)


def collapse_dot_ratings(md: str) -> str:
    def _repl(m: re.Match) -> str:
        label = m.group(2).strip()
        dots = m.group(3).replace(" ", "").strip()
        return f"**{label}**：{dots}"
    return _DOT_RATING_RE.sub(_repl, md)


# ── 8. GFM table repair ──────────────────────────────────────────────────────
# pymupdf4llm frequently emits tables where (a) the separator row has fewer
# columns than the header, causing renderers to truncate, and (b) trailing
# empty columns are generated from spatially adjacent but logically separate
# data regions on the page.

_TABLE_LINE_RE = re.compile(r"^\|.*\|$")
_SEP_RE = re.compile(r"^\|[\s:\-|]+\|$")


def fix_table_columns(md: str) -> str:
    """Repair GFM tables: align separator column count to header, drop
    all-empty trailing columns."""
    lines = md.split("\n")
    out: list[str] = []
    i = 0
    while i < len(lines):
        if (i + 1 < len(lines)
                and _TABLE_LINE_RE.match(lines[i])
                and _SEP_RE.match(lines[i + 1])):
            table_start = i
            table_lines: list[str] = [lines[i], lines[i + 1]]
            i += 2
            while i < len(lines) and _TABLE_LINE_RE.match(lines[i]):
                table_lines.append(lines[i])
                i += 1
            fixed = _fix_one_table(table_lines)
            out.extend(fixed)
        else:
            out.append(lines[i])
            i += 1
    return "\n".join(out)


def _split_row(line: str) -> list[str]:
    """Split a GFM row like ``| a | b |`` into [' a ', ' b ']."""
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return line.split("|")


def _fix_one_table(table_lines: list[str]) -> list[str]:
    header_cells = _split_row(table_lines[0])
    ncols = len(header_cells)

    # Pad / trim separator to match header width
    sep_cells = _split_row(table_lines[1])
    while len(sep_cells) < ncols:
        sep_cells.append(" --- ")
    sep_cells = sep_cells[:ncols]

    # Pad / trim all body rows
    rows: list[list[str]] = [header_cells]
    for line in table_lines[2:]:
        cells = _split_row(line)
        while len(cells) < ncols:
            cells.append("")
        rows.append(cells[:ncols])

    # Drop trailing all-empty columns
    while ncols > 1:
        if all(r[ncols - 1].strip() == "" for r in rows):
            for r in rows:
                r.pop()
            sep_cells.pop()
            ncols -= 1
        else:
            break

    def _join(cells: list[str]) -> str:
        return "| " + " | ".join(c.strip() for c in cells) + " |"

    result = [_join(rows[0])]
    result.append("|" + "|".join(" --- " for _ in range(ncols)) + "|")
    for r in rows[1:]:
        result.append(_join(r))
    return result


# ── 8b. Normalize PART headings ─────────────────────────────────────────────
# Vision models process pages independently, so "PART1 …" might be H1 on one
# page and H2 on another. Normalize all PARTx headings to the same level (H1),
# and ensure headings immediately following a PARTx that duplicate it are removed.

_PART_HEADING_RE = re.compile(
    r"^(#{1,6})\s+(PART\s*\d+[\s\.．:：]*.*)$", re.MULTILINE | re.IGNORECASE
)


def normalize_part_headings(md: str) -> str:
    if not _PART_HEADING_RE.search(md):
        return md
    return _PART_HEADING_RE.sub(lambda m: f"# {m.group(2)}", md)


# ── 8. Master pipeline ───────────────────────────────────────────────────────

def cleanup_markdown(md: str, *, source_type: str | None = None) -> str:
    """Run all post-processing passes in the order they need to run.

    source_type is currently unused but reserved for per-format tweaks
    (e.g. skipping watermark detection on .txt input)."""
    if not md:
        return md

    md = nfkc_normalize(md)
    if source_type == "pdf":
        md = normalize_part_headings(md)
        md = demote_kv_headings(md)
        md = collapse_dot_ratings(md)
        md = fix_table_columns(md)
        md = _auto_strip_inline_repeats(md)
        md = strip_repeated_watermarks(md)
        md = collapse_repeated_runs(md, min_len=20)
    md = normalize_bold(md)
    md = unescape_cjk_punct(md)
    md = drop_empty_bullets(md)
    # Collapse triple-blank-line runs left behind by the deletions.
    md = re.sub(r"\n{3,}", "\n\n", md)
    return md.strip() + "\n"
