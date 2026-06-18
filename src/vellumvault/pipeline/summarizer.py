"""AI-powered video content summarization via LM Studio."""

from __future__ import annotations

import re

from openai import OpenAI

from ..config import SummarizerConfig
from ..models import Summary, Transcript
from ..utils.logger import get_logger


class Summarizer:
    def __init__(self, config: SummarizerConfig):
        self.config = config
        self.log = get_logger()
        self.client = OpenAI(
            base_url=config.api_base,
            api_key=config.api_key,
        )

    def summarize_raw_text(self, text: str, title: str = "") -> Summary:
        """Wrap arbitrary text (e.g. article/document markdown body) as a
        synthetic Transcript and reuse the standard summarize() pipeline."""
        fake = Transcript(
            video_id=0,
            source="article",
            language="auto",
            content=text,
        )
        return self.summarize(fake, title=title)

    # Conservative defaults tuned for a 4K-context LM Studio model with
    # max_tokens=2000 output reservation — that leaves ≈2K tokens / ≈3K Chinese
    # chars of headroom for the actual prompt (system + scaffolding + content).
    # If your model has a larger context, raise these to feed it more per call.
    SINGLE_PASS_LIMIT = 4000       # if input ≤ this, single API call
    CHUNK_SIZE        = 2500       # per-chunk char budget when map-reducing
    CHUNK_OVERLAP     = 150        # carry across chunk boundaries for context
    CHUNK_MAX_TOKENS  = 400        # output cap for per-chunk key-point extraction

    def summarize(self, transcript: Transcript, title: str = "") -> Summary:
        """Generate a summary from a transcript using the local LLM.

        Long inputs (PDFs, long YT transcripts, etc.) automatically fall into
        a map-reduce flow: split into chunks → extract key points per chunk →
        synthesise the final summary from the merged key points. This avoids
        the LM Studio "tokens exceed context length" error and keeps quality
        for documents larger than the model's context window."""
        text_len = len(transcript.content or "")
        self.log.info(
            f"Summarizing with {self.config.model} (input: {text_len} chars)"
        )

        # Ensure LM Studio is running and model is loaded (blocking)
        from ..utils.lm_studio import ensure_lm_studio
        if not ensure_lm_studio(self.config.api_base, self.config.model):
            raise RuntimeError("LM Studio 未能启动或模型未能加载，请手动打开 LM Studio")

        if text_len <= self.SINGLE_PASS_LIMIT:
            return self._summarize_one_pass(transcript, title)
        return self._summarize_map_reduce(transcript, title)

    def _summarize_one_pass(self, transcript: Transcript, title: str) -> Summary:
        """Single LLM call — used when the input fits in one prompt."""
        user_prompt = self._build_prompt(transcript, title)
        try:
            response = self.client.chat.completions.create(
                model=self.config.model,
                messages=[
                    {"role": "system", "content": self.config.system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                max_tokens=self.config.max_tokens,
                temperature=0.3,
            )
            content = self._clean_output(response.choices[0].message.content or "")
            tags = self._extract_tags(content)
            self.log.info(f"Summary generated: {len(content)} chars, tags: {tags}")
            return Summary(model=self.config.model, content=content, tags=tags)
        except Exception as e:
            self.log.error(f"Summarization failed: {e}")
            raise RuntimeError(f"LLM summarization failed: {e}") from e

    def _summarize_map_reduce(self, transcript: Transcript, title: str) -> Summary:
        """Long input → chunk → per-chunk key points → final synthesis."""
        text = transcript.content
        chunks = self._split_chunks(text, self.CHUNK_SIZE, self.CHUNK_OVERLAP)
        self.log.info(
            f"Input too long for one pass, map-reduce: "
            f"{len(chunks)} chunks of ~{self.CHUNK_SIZE} chars"
        )

        # ── MAP: per-chunk key point extraction ──
        partials: list[str] = []
        for i, chunk in enumerate(chunks):
            try:
                kp = self._extract_chunk_keypoints(chunk, i, len(chunks), title)
            except Exception as e:
                self.log.warning(f"Chunk {i+1}/{len(chunks)} extraction failed: {e}")
                kp = ""
            partials.append(kp)
            self.log.info(f"  chunk {i+1}/{len(chunks)}: {len(kp)} chars of key points")

        # ── REDUCE: synthesise the final summary from the key points ──
        merged = "\n\n".join(
            f"### 段落 {i+1} 要点\n{p}" for i, p in enumerate(partials) if p.strip()
        )
        if not merged:
            # All chunks failed — degrade gracefully with a truncated single pass
            self.log.warning(
                "All chunk extractions empty; falling back to truncated single pass"
            )
            fake = Transcript(
                video_id=transcript.video_id,
                source=transcript.source,
                language=transcript.language,
                content=text[: self.SINGLE_PASS_LIMIT],
            )
            return self._summarize_one_pass(fake, title)

        # If the merged key-points are themselves too long, recurse: turn them
        # back into a transcript and summarise again. Very rare in practice.
        if len(merged) > self.SINGLE_PASS_LIMIT:
            self.log.info(
                f"Merged key points still {len(merged)} chars — recursing"
            )
            return self._summarize_map_reduce(
                Transcript(content=merged, language="auto", source="map_reduce"),
                title,
            )

        synth_prompt = (
            f"以下是一份长文档分段后提取的要点。请把它们综合成一份完整、连贯的总结，"
            f"遵守 system_prompt 中规定的 markdown 结构（核心观点 / 关键要点 / 标签）。\n"
            f"不要再列段落分隔，直接给最终总结。\n\n"
            f"{'文档标题：' + title if title else ''}\n\n"
            f"{merged}"
        )
        try:
            response = self.client.chat.completions.create(
                model=self.config.model,
                messages=[
                    {"role": "system", "content": self.config.system_prompt},
                    {"role": "user", "content": synth_prompt},
                ],
                max_tokens=self.config.max_tokens,
                temperature=0.3,
            )
            content = self._clean_output(response.choices[0].message.content or "")
            tags = self._extract_tags(content)
            self.log.info(
                f"Map-reduce summary: {len(content)} chars, tags: {tags}"
            )
            return Summary(model=self.config.model, content=content, tags=tags)
        except Exception as e:
            self.log.error(f"Final synthesis failed: {e}")
            raise RuntimeError(f"LLM summarization failed: {e}") from e

    # ── Helpers ──────────────────────────────────────────────────────────

    def _extract_chunk_keypoints(
        self, chunk: str, idx: int, total: int, title: str,
    ) -> str:
        """Pull 3-7 bullet-point key facts from a single chunk. Kept small
        on purpose — the final synthesis step does the narrative work."""
        prompt = (
            f"请从以下文档片段中提取 3-7 条关键信息，每条不超过 40 字。\n"
            f"只输出 markdown 项目符号列表（'-' 开头），不要做总结、不要标题、不要前言后语。\n"
            f"如果片段中没有有价值信息，输出 `（无关键信息）`。\n\n"
            f"{'文档标题：' + title if title else ''}\n"
            f"片段 {idx + 1}/{total}：\n\n"
            f"{chunk}"
        )
        response = self.client.chat.completions.create(
            model=self.config.model,
            messages=[
                {"role": "system",
                 "content": "你是一个精确的信息提取助手，只按要求输出 markdown，不发表评论。"},
                {"role": "user", "content": prompt},
            ],
            max_tokens=self.CHUNK_MAX_TOKENS,
            temperature=0.2,
        )
        return self._clean_output(response.choices[0].message.content or "")

    @staticmethod
    def _split_chunks(text: str, chunk_size: int, overlap: int) -> list[str]:
        """Split on paragraph boundaries when possible, then fall back to a
        hard char split. Overlap preserves continuity across chunk seams."""
        if len(text) <= chunk_size:
            return [text]

        # Try a paragraph-aware split first
        paragraphs = re.split(r"\n\s*\n", text)
        chunks: list[str] = []
        current = ""
        for para in paragraphs:
            if not current:
                current = para
                continue
            if len(current) + len(para) + 2 <= chunk_size:
                current += "\n\n" + para
            else:
                chunks.append(current)
                # Start next chunk with tail of previous for overlap
                tail = current[-overlap:] if overlap and len(current) > overlap else ""
                current = (tail + "\n\n" + para) if tail else para
        if current:
            chunks.append(current)

        # Any single paragraph that still exceeds chunk_size gets hard-split.
        out: list[str] = []
        for c in chunks:
            if len(c) <= chunk_size:
                out.append(c)
                continue
            # Hard split with overlap
            start = 0
            while start < len(c):
                end = min(start + chunk_size, len(c))
                out.append(c[start:end])
                if end == len(c):
                    break
                start = end - overlap
        return out

    @staticmethod
    def _clean_output(content: str) -> str:
        """Strip Qwen3 <think> blocks and surrounding whitespace."""
        content = re.sub(r"<think>.*?</think>\s*", "", content, flags=re.DOTALL)
        return content.strip()

    def _build_prompt(self, transcript: Transcript, title: str) -> str:
        """Build the user prompt with context."""
        parts = []
        if title:
            parts.append(f"视频标题：{title}")
        if transcript.language:
            parts.append(f"语言：{transcript.language}")
        parts.append(f"\n以下是视频的字幕/转录文本：\n\n{transcript.content}")
        return "\n".join(parts)

    @staticmethod
    def _extract_tags(summary_content: str) -> list[str]:
        """Extract tags from the summary output."""
        tags = []
        # Look for the tags section
        tag_match = re.search(
            r"##\s*标签\s*\n(.+?)(?:\n##|\Z)",
            summary_content,
            re.DOTALL,
        )
        if tag_match:
            tag_text = tag_match.group(1).strip()
            # Handle formats like: #tag1 #tag2 or tag1、tag2 or tag1 tag2
            tag_text = tag_text.replace("#", " ").replace("、", " ").replace(",", " ")
            for t in tag_text.split():
                t = t.strip().strip("#").strip()
                if t:
                    tags.append(t)
        return tags[:10]  # Cap at 10 tags
