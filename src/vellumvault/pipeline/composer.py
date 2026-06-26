"""Compose a readable illustrated article from raw keyframe data.

The keyframe extractor produces fragmented, frame-by-frame data: each frame
carries the narration spoken while it was on screen (from Whisper, which for
Chinese has no punctuation and the occasional homophone typo) plus optional
on-screen OCR text. Read literally that's a choppy ``## [mm:ss]`` dump, not an
article.

``ArticleComposer`` runs a second pass over that data with the local LLM to
produce ``article.md`` — a flowing piece that:

  - restores punctuation, fixes obvious transcription typos (grounded in a
    glossary built from the slides' own OCR — the on-screen text is the
    authoritative spelling), de-duplicates the boundary overlap, merges
    sentences into paragraphs;
  - is organised under section headings derived from the deck's outline;
  - decides, per candidate frame, whether the image adds visual information —
    keeps the useful ones inline near the text that references them, with a
    one-line caption, and drops the rest (plus a perceptual-hash de-dupe so the
    same slide isn't shown twice);
  - fuses the *meaningful* on-screen text into the narrative without inventing
    details the source doesn't contain;
  - carries no timestamps, and opens with a short lead + tags.

Long videos are processed in chunks, with a short tail of the previous chunk's
output passed forward for paragraph continuity. Images are emitted by the model
as ``{{IMG:N|caption}}`` placeholders and substituted afterwards, so the model
never has to reproduce file paths.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

from openai import OpenAI

from ..config import KeyframeConfig, SummarizerConfig
from ..models import Keyframe
from ..utils.logger import get_logger


_SYSTEM_PROMPT = (
    "你是一个把视频内容整理成图文文章的资深编辑。你会收到按时间顺序排列的若干片段，"
    "每个片段包含【解说】（语音转录，可能缺标点、有同音错别字）和可选的【画面文字】"
    "（屏幕上的 OCR 文本）。请严格依据这些材料，把它们改写成连贯、通顺、准确的中文文章。"
)

TAIL_CHARS = 240          # of previous output carried forward for continuity
OCR_CAP = 800             # truncate any single very long OCR block
GLOSSARY_CAP = 50         # max authoritative terms fed to the corrector

# Sparse, high-value visuals → always keep (charts/diagrams/tables/UI).
HIGH_VALUE_TYPES = {"图表", "表格", "示意图", "UI界面"}
# Abundant illustrative footage → keep a curated, budgeted subset.
BROLL_TYPES = {"实拍", "演示录屏", "其它"}


class ArticleComposer:
    def __init__(self, config: SummarizerConfig, keyframe_config: KeyframeConfig):
        self.config = config
        self.kf = keyframe_config
        self.log = get_logger()
        self.client = OpenAI(base_url=config.api_base, api_key=config.api_key)
        self.model = keyframe_config.compose_model or config.model
        # A larger-context model lets us feed more per call → fewer seams.
        self.chunk_chars = 6000 if self.model != config.model else 2200

    def compose(
        self, keyframes: list[Keyframe], title: str = "",
        archive_dir: Optional[Path] = None, mode: str = "", duration: float = 0,
    ) -> str:
        """Return the polished article markdown. Empty list → empty string."""
        frames = [kf for kf in keyframes if (kf.subtitle or kf.ocr_text)]
        if not frames:
            return ""

        from ..utils.lm_studio import ensure_lm_studio
        if not ensure_lm_studio(self.config.api_base, self.model):
            raise RuntimeError("LM Studio 未能启动或精修模型未能加载")

        path_by_index = {kf.index: kf.path for kf in keyframes}
        budget = (
            max(4, round(duration / 60.0 * self.kf.images_per_minute))
            if duration else len(frames)
        )
        keep_set = self._keep_set(frames, budget)          # deterministic keep policy
        glossary = self._build_glossary(keyframes, title)  # A①
        outline = self._build_outline(frames, title)      # A③
        chunks = self._chunk_frames(frames)
        self.log.info(
            f"Composing article: {len(frames)} frames / {len(chunks)} chunk(s) "
            f"on {self.model}; glossary={len(glossary)} terms; "
            f"outline={len(outline)} sections"
        )

        parts: list[str] = []
        tail = ""
        for i, chunk in enumerate(chunks):
            try:
                out = self._compose_chunk(chunk, title, tail, i, len(chunks),
                                          glossary, outline, keep_set)
            except Exception as e:  # noqa: BLE001 — degrade gracefully per chunk
                self.log.warning(f"Article chunk {i+1}/{len(chunks)} failed: {e}")
                out = ""
            if out:
                # Force-append any keep-set image the model forgot to place — at
                # least it lands in the right chunk (≈ right time span).
                placed = {int(x) for x in re.findall(r"\{\{\s*IMG\s*:\s*(\d+)", out)}
                for kf in chunk:
                    if kf.index in keep_set and kf.index not in placed:
                        out += f"\n\n{{{{IMG:{kf.index}|}}}}"
                parts.append(out)
                tail = out[-TAIL_CHARS:]

        body = "\n\n".join(p for p in parts if p.strip())
        body = self._dedup_headings(body, outline)                 # A③ snap + no repeats
        body = self._substitute_images(body, path_by_index, keep_set)  # type-driven keep
        if archive_dir is not None:
            body = self._dedup_images(body, Path(archive_dir))      # B④ phash dedupe
        lead = self._build_lead(body, title)                       # D
        header = f"# {title}\n\n" if title else ""
        front = (lead + "\n\n") if lead else ""
        article = header + front + body.strip() + "\n"
        # Deterministic backstop for stubborn domain homophones (e.g. 语意→语义).
        for bad, good in (self.kf.replacements or {}).items():
            if bad:
                article = article.replace(bad, good)
        return article

    # ── A① Glossary (authoritative spellings from the slides' own OCR) ────────

    def _build_glossary(self, keyframes: list[Keyframe], title: str = "") -> list[str]:
        from collections import Counter

        def cjk_ngrams(s: str) -> list[str]:
            grams = []
            for run in re.findall(r"[一-鿿]{2,}", s or ""):
                for n in (2, 3, 4):
                    grams += [run[i:i + n] for i in range(len(run) - n + 1)]
            return grams

        ascii_c: Counter = Counter()
        cjk_c: Counter = Counter()
        for kf in keyframes:
            ocr = kf.ocr_text or ""
            for tok in re.findall(r"[A-Za-z][A-Za-z0-9.+#&/-]{1,}", ocr):
                if len(tok) >= 2 and not tok.isdigit():
                    ascii_c[tok] += 1
            # Frequent CJK 2-4grams from on-screen text carry the correct spelling
            # of domain terms (e.g. 语义) the transcript gets wrong as homophones
            # (语意). Some noise is harmless — they're all correct spellings.
            cjk_c.update(cjk_ngrams(ocr))

        terms = [t for t, _ in ascii_c.most_common(30)]
        terms += [t for t, c in cjk_c.most_common(80) if c >= 2][:40]
        # The video title is authoritative — seed its terms regardless of count
        # (this reliably anchors the headline term, e.g. 语义).
        for t in cjk_ngrams(title):
            if t not in terms:
                terms.append(t)
        # User-supplied domain terms (highest priority / last word).
        for t in (self.kf.glossary or []):
            if t and t not in terms:
                terms.append(t)
        return terms

    # ── A③ Outline (section headings from the deck) ──────────────────────────

    def _build_outline(self, frames: list[Keyframe], title: str) -> list[str]:
        # Collect each slide's title = first OCR heading line (or first line).
        slide_titles: list[str] = []
        for kf in frames:
            ocr = (kf.ocr_text or "").strip()
            if not ocr:
                continue
            first = next((ln.strip(" #") for ln in ocr.splitlines() if ln.strip()), "")
            if first and (not slide_titles or slide_titles[-1] != first):
                slide_titles.append(first[:40])
        if len(slide_titles) < 3:
            return []
        prompt = (
            (f"文章标题：{title}\n" if title else "")
            + "以下是这次演讲按顺序的幻灯片标题。请提炼出 3-6 个能覆盖全文的文章章节标题，"
            "每行一个，只输出标题本身，不要编号、不要其它文字：\n\n"
            + "\n".join(f"- {t}" for t in slide_titles[:60])
        )
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": "你是一个善于提炼结构的编辑。"},
                          {"role": "user", "content": prompt}],
                max_tokens=300, temperature=0.2,
            )
            text = self._clean_output(resp.choices[0].message.content or "")
            heads = [re.sub(r"^[-*#\d.、\s]+", "", ln).strip()
                     for ln in text.splitlines() if ln.strip()]
            return [h for h in heads if h][:6]
        except Exception as e:  # noqa: BLE001
            self.log.warning(f"outline build failed: {e}")
            return []

    # ── Deterministic image keep-set (from frame types) ──────────────────────

    @staticmethod
    def _keep_set(frames: list[Keyframe], budget: int) -> set[int]:
        """Decide which frames keep their image (see docs/keyframe-image-rules.md).

        - High-value visuals (chart/diagram/table/UI): always keep — they're
          sparse and informative.
        - 封面 ≤ 1, 讲话头 ≤ 2.
        - B-roll / 实拍 / 其它: abundant in movie-style video → keep an
          evenly-spaced subset up to ``budget`` (so a visual story doesn't dump
          one image per shot).
        - 文字页 / 章节过渡 / 转场 / 目录: never (content goes into the prose)."""
        keep: set[int] = set()
        cover = head = 0
        broll: list[int] = []
        for kf in frames:
            t = kf.frame_type
            if t in HIGH_VALUE_TYPES:
                keep.add(kf.index)
            elif t == "封面":
                if cover < 1:
                    keep.add(kf.index); cover += 1
            elif t == "讲话头":
                if head < 2:
                    keep.add(kf.index); head += 1
            elif t in BROLL_TYPES:
                broll.append(kf.index)
            # 文字页 / 章节过渡 / 转场 / 目录 → never imaged

        remaining = max(0, budget - len(keep))
        if broll and remaining > 0:
            if len(broll) <= remaining:
                keep.update(broll)
            else:                                    # evenly spaced sample
                step = len(broll) / remaining
                keep.update(broll[int(i * step)] for i in range(remaining))
        return keep

    # ── Chunking ──────────────────────────────────────────────────────────────

    def _chunk_frames(self, frames: list[Keyframe]) -> list[list[Keyframe]]:
        chunks: list[list[Keyframe]] = []
        cur: list[Keyframe] = []
        size = 0
        for kf in frames:
            block = self._frame_block(kf)
            if cur and size + len(block) > self.chunk_chars:
                chunks.append(cur)
                cur, size = [], 0
            cur.append(kf)
            size += len(block)
        if cur:
            chunks.append(cur)
        return chunks

    @staticmethod
    def _frame_block(kf: Keyframe) -> str:
        ocr = (kf.ocr_text or "").strip()
        if len(ocr) > OCR_CAP:
            ocr = ocr[:OCR_CAP] + "…"
        sub = (kf.subtitle or "").strip()
        lines = [f"【片段 {kf.index}】"]
        if kf.frame_type:
            lines.append(f"画面类型：{kf.frame_type}")
        lines.append(f"解说：{sub}" if sub else "解说：（无）")
        if ocr:
            lines.append(f"画面文字：{ocr}")
        return "\n".join(lines)

    # ── LLM call ───────────────────────────────────────────────────────────────

    def _compose_chunk(
        self, frames: list[Keyframe], title: str, tail: str, idx: int, total: int,
        glossary: list[str], outline: list[str], keep_set: set[int],
    ) -> str:
        blocks = "\n\n".join(self._frame_block(kf) for kf in frames)
        must = [kf.index for kf in frames if kf.index in keep_set]
        must_str = "、".join(str(i) for i in must)
        cont = f"前文结尾（仅供衔接，不要重复输出）：\n…{tail}\n\n" if tail else ""
        gloss = (
            "【权威术语表】以下词条是屏幕上出现的正确写法，转录里的同音错别字一律按此纠正：\n"
            + "、".join(glossary) + "\n\n"
        ) if glossary else ""
        struct = (
            "【文章章节结构（只能用下列标题，必须原样照抄，不得改写或新增）】\n"
            + "\n".join(f"- {h}" for h in outline)
            + "\n只有在内容**第一次进入**某个章节时，才单独一行输出该章节的 `## 标题`"
            "（从上面原样复制）；继续写同一章节时不要重复输出标题。\n\n"
        ) if outline else ""
        prompt = (
            (f"文章标题：{title}\n\n" if title else "")
            + gloss + struct + cont
            + "以下是按时间顺序的片段：\n\n" + blocks
            + "\n\n请把这些片段改写成文章的连续部分，要求：\n"
            "1. 恢复标点、把口语整理成书面通顺的段落；按术语表改正同音错别字——术语表里的词"
            "即使作为更长词语的一部分出现（如术语'X'出现在'X规范''X小组'里），也要保持术语表的写法。\n"
            "2. 严禁重复前文已经叙述过的内容；解说在做总结回顾时一句话带过，只写新增信息。\n"
            "3. 只能依据【解说】和【画面文字】的内容写作，不得补充材料中没有的数字、名称、"
            "细节或结论；不确定的不要写死。\n"
            "4. 【画面文字】里有价值的信息自然融进正文叙述，不要单独罗列 OCR。\n"
            + (
                f"5. 只为下列片段配图（这些是必须保留的图）：{must_str}。在正文中**引用该画面"
                f"内容的那句话之后**，单独一行输出 `{{{{IMG:N|一句话图注}}}}`（N 为片段号，图注"
                f"简述这张图）。**清单之外的片段一律不要配图**；图上的关键数据/关系/界面操作要写进正文。\n"
                if must else
                "5. 本部分没有需要配图的片段，不要输出任何图片标记。\n"
            )
            + "6. 不要输出时间戳、'片段N'字样、'解说/画面文字'标签，不要写前言或结语。\n"
            f"{'7. 这是开头部分，可有简短引入。' if idx == 0 else '7. 这是中间部分，直接承接前文继续写，不要重新开头、不要回顾前文。'}"
        )
        response = self.client.chat.completions.create(
            model=self.model,
            messages=[{"role": "system", "content": _SYSTEM_PROMPT},
                      {"role": "user", "content": prompt}],
            max_tokens=3000,
            temperature=0.1,   # A② low temp → less embellishment / hallucination
        )
        return self._clean_output(response.choices[0].message.content or "")

    # ── D Lead paragraph + tags ──────────────────────────────────────────────

    def _build_lead(self, body: str, title: str) -> str:
        sample = body[:3000]
        prompt = (
            (f"文章标题：{title}\n\n" if title else "")
            + "为下面这篇文章写一段不超过 80 字的导语，再给 3-5 个标签。\n"
            "严格按此两行格式输出，不要加书名号或尖括号，不要其它内容：\n"
            "导语：这里写一段话\n标签：标签1 标签2 标签3\n\n"
            + sample
        )
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[{"role": "system", "content": "你是一个善于提炼的编辑。"},
                          {"role": "user", "content": prompt}],
                max_tokens=300, temperature=0.2,
            )
            text = self._clean_output(resp.choices[0].message.content or "")
        except Exception as e:  # noqa: BLE001
            self.log.warning(f"lead build failed: {e}")
            return ""
        strip = lambda s: s.strip().strip("<>《》").strip()
        lead = re.search(r"导语[:：]\s*(.+)", text)
        tags = re.search(r"标签[:：]\s*(.+)", text)
        out = []
        if lead:
            out.append(f"> {strip(lead.group(1))}")
        if tags:
            toks = re.split(r"[\s,，、#<>]+", tags.group(1).strip())
            toks = [f"`{t}`" for t in (strip(x) for x in toks) if t]
            if toks:
                out.append("标签：" + " ".join(toks[:6]))
        return "\n\n".join(out)

    # ── B⑥ Image substitution with captions ──────────────────────────────────

    @staticmethod
    def _substitute_images(
        text: str, path_by_index: dict[int, str], keep_set: set[int],
    ) -> str:
        """Replace `{{IMG:N|caption}}` with the real image + caption. Only frames
        in the deterministic keep-set survive — any image the model emitted for a
        text/transition frame (or an unknown index) is dropped."""
        def repl(m: "re.Match") -> str:
            n = int(m.group(1))
            cap = (m.group(2) or "").strip()
            path = path_by_index.get(n)
            if not path or n not in keep_set:
                return ""
            block = f"\n\n![]({path})\n\n"
            if cap:
                block += f"*{cap}*\n\n"
            return block
        out = re.sub(r"\{\{\s*IMG\s*:\s*(\d+)\s*(?:\|([^}]*))?\}\}", repl, text)
        return re.sub(r"\n{3,}", "\n\n", out)

    # ── B④ Perceptual-hash de-dupe of kept images ─────────────────────────────

    def _dedup_images(self, text: str, archive_dir: Path) -> str:
        """Drop a kept image (and its caption) if it's near-identical to an
        earlier kept one — the same slide can recur across chunks."""
        try:
            import imagehash
            from PIL import Image
        except Exception:
            return text
        lines = text.split("\n")
        kept_hashes = []
        out_lines = []
        i = 0
        img_re = re.compile(r"^!\[\]\((\.\/keyframes\/[^)]+)\)\s*$")
        while i < len(lines):
            m = img_re.match(lines[i].strip())
            if not m:
                out_lines.append(lines[i])
                i += 1
                continue
            name = Path(m.group(1)).name
            f = archive_dir / "keyframes" / name
            h = None
            try:
                with Image.open(f) as im:
                    h = imagehash.phash(im)
            except Exception:
                h = None
            dup = h is not None and any(
                kh is not None and (h - kh) < self.kf.phash_threshold for kh in kept_hashes
            )
            if dup:
                # skip the image line and an immediately following caption (*..*)
                i += 1
                if i < len(lines) and lines[i].strip().startswith("*") and lines[i].strip().endswith("*"):
                    i += 1
                continue
            kept_hashes.append(h)
            out_lines.append(lines[i])
            i += 1
        return re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines))

    @staticmethod
    def _dedup_headings(text: str, outline: list[str] | None = None) -> str:
        """Each chunk re-emits the section it's in (sometimes lightly reworded),
        so the same `## heading` recurs and the outline interleaves. Snap each
        heading to its canonical outline entry (substring match, ignoring
        punctuation), keep only its first occurrence, and drop empty sections."""
        norm = lambda s: re.sub(r"[^0-9a-z一-鿿]", "", s.lower())
        canon = [(norm(o), o) for o in (outline or []) if norm(o)]
        seen: set[str] = set()
        kept: list[str] = []
        for ln in text.split("\n"):
            m = re.match(r"^(#{2,3})\s+(.+?)\s*$", ln)
            if m:
                h = norm(m.group(2))
                matched = next((o for no, o in canon if no == h or no in h or h in no), None)
                key = norm(matched) if matched else h
                if key in seen:
                    continue            # duplicate heading → drop, keep content
                seen.add(key)
                if matched:
                    ln = f"{m.group(1)} {matched}"   # snap to canonical wording
            kept.append(ln)
        out: list[str] = []
        for i, ln in enumerate(kept):
            if re.match(r"^#{2,3}\s+", ln):
                j = i + 1
                while j < len(kept) and not kept[j].strip():
                    j += 1
                if j < len(kept) and re.match(r"^#{2,3}\s+", kept[j]):
                    continue            # empty section → drop heading
            out.append(ln)
        return re.sub(r"\n{3,}", "\n\n", "\n".join(out))

    @staticmethod
    def _clean_output(content: str) -> str:
        content = re.sub(r"<think>.*?</think>\s*", "", content, flags=re.DOTALL)
        content = re.sub(r"^```(?:markdown)?\s*|\s*```$", "", content.strip())
        return content.strip()


# ── Reconstruct keyframes from an existing illustrated.md (for re-compose) ────

def keyframes_from_illustrated_md(md_text: str) -> list[Keyframe]:
    """Parse an illustrated.md back into Keyframe objects. Used to (re)compose an
    article from already-extracted data without re-running extraction/OCR."""
    body = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", md_text, flags=re.DOTALL)
    sections = re.split(r"\n(?=## \[)", body)
    keyframes: list[Keyframe] = []
    idx = 0
    for sec in sections:
        m_ts = re.match(r"## \[(\d+):(\d+)\]", sec.strip())
        if not m_ts:
            continue
        idx += 1
        ts = int(m_ts.group(1)) * 60 + int(m_ts.group(2))
        m_img = re.search(r"!\[\]\((\.\/keyframes\/[^)]+)\)", sec)
        path = m_img.group(1) if m_img else ""
        ocr = _section_field(sec, "画面文字")
        sub = _section_field(sec, "字幕")
        keyframes.append(Keyframe(index=idx, timestamp=float(ts), path=path,
                                  ocr_text=ocr, subtitle=sub))
    return keyframes


def _section_field(section: str, label: str) -> str:
    """Extract the text under a **label** block up to the next **bold** header."""
    m = re.search(rf"\*\*{label}\*\*\s*\n+(.*?)(?=\n\*\*[^*]+\*\*|\Z)",
                  section, flags=re.DOTALL)
    return m.group(1).strip() if m else ""
