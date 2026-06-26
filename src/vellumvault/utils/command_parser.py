"""Parse natural language instructions to determine processing options.

Supports flexible Chinese expressions like:
  "只下载"  "下载就行"  "不用处理"     → download only
  "不要总结" "跳过总结"  "别总结了"     → skip summary
  "不要字幕" "不用转录"               → skip transcription (and summary)
  "总结一下" "帮我总结" "只要摘要"     → summary only (skip keeping video)
  "https://..." (no instructions)     → full pipeline (default)
"""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class ProcessingOptions:
    """What to do with a video URL."""
    download: bool = True       # Always True — we always download
    transcribe: bool = True     # Generate/extract subtitles
    summarize: bool = True      # AI summary
    notify: bool = True         # Send result to Feishu
    illustrate: bool = False    # Extract keyframes → illustrated.md (图文对照)
    illustrate_mode: str = "auto"  # auto / slides / scene / interval

    @property
    def download_only(self) -> bool:
        return not self.transcribe and not self.summarize

    def describe(self) -> str:
        """Human-readable description of what will be done."""
        steps = ["下载"]
        if self.transcribe:
            steps.append("转录")
        if self.summarize:
            steps.append("总结")
        if self.illustrate:
            steps.append("图文")
        return " → ".join(steps)


# ── Keyword patterns ──
# Each rule: (compiled regex pattern, field overrides)

_DOWNLOAD_ONLY_PATTERNS = [
    r"只下载",
    r"仅下载",
    r"下载就行",
    r"下载即可",
    r"下载就好",
    r"不用处理",
    r"不需要处理",
    r"不用分析",
    r"只要视频",
    r"仅保存",
    r"只存",
    r"存一下就行",
    r"先存着",
    r"存个档",
]

_SKIP_SUMMARY_PATTERNS = [
    r"不要总结",
    r"不用总结",
    r"跳过总结",
    r"别总结",
    r"不需要总结",
    r"不总结",
    r"不要摘要",
    r"不用摘要",
    r"不用AI",
    r"不要AI",
]

_SKIP_TRANSCRIBE_PATTERNS = [
    r"不要字幕",
    r"不用字幕",
    r"跳过字幕",
    r"不需要字幕",
    r"不要转录",
    r"不用转录",
    r"跳过转录",
]

_SUMMARY_ONLY_PATTERNS = [
    r"只要总结",
    r"仅总结",
    r"总结一下",
    r"帮我总结",
    r"总结就行",
    r"总结即可",
    r"只要摘要",
    r"只需要总结",
    r"给个摘要",
    r"出个总结",
    r"概括一下",
]


def _build_regex(patterns: list[str]) -> re.Pattern:
    """Build a compiled regex from a list of patterns."""
    combined = "|".join(patterns)
    return re.compile(combined, re.IGNORECASE)


_RE_DOWNLOAD_ONLY = _build_regex(_DOWNLOAD_ONLY_PATTERNS)
_RE_SKIP_SUMMARY = _build_regex(_SKIP_SUMMARY_PATTERNS)
_RE_SKIP_TRANSCRIBE = _build_regex(_SKIP_TRANSCRIBE_PATTERNS)
_RE_SUMMARY_ONLY = _build_regex(_SUMMARY_ONLY_PATTERNS)


def parse_instructions(text: str) -> ProcessingOptions:
    """Parse natural language text to determine processing options.

    Args:
        text: The full message text (may include URLs mixed with instructions)

    Returns:
        ProcessingOptions with appropriate flags set
    """
    opts = ProcessingOptions()

    # Remove URLs from text so we only match instructions
    text_no_urls = re.sub(r"https?://\S+", "", text).strip()

    if not text_no_urls:
        # Just a URL with no instructions → full pipeline
        return opts

    # Check patterns in priority order (most specific first)
    if _RE_DOWNLOAD_ONLY.search(text_no_urls):
        opts.transcribe = False
        opts.summarize = False
        return opts

    if _RE_SUMMARY_ONLY.search(text_no_urls):
        # Summary needs transcription internally, but user just wants the summary
        opts.transcribe = True
        opts.summarize = True
        return opts

    if _RE_SKIP_TRANSCRIBE.search(text_no_urls):
        # No transcription means no summary either
        opts.transcribe = False
        opts.summarize = False
        return opts

    if _RE_SKIP_SUMMARY.search(text_no_urls):
        opts.summarize = False
        return opts

    return opts
