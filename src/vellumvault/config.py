"""Configuration loading and validation."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

import yaml
from pydantic import BaseModel, Field


class FeishuConfig(BaseModel):
    app_id: str = ""
    app_secret: str = ""
    chat_ids: list[str] = Field(default_factory=list)
    p2p_user_ids: list[str] = Field(default_factory=list)  # P2P direct message user open_ids
    poll_interval: int = 30


class DownloaderConfig(BaseModel):
    format: str = "bestvideo[height<=1080]+bestaudio/best"
    audio_only: bool = False
    proxy: str = ""
    cookies_file: str = ""


class TranscriberConfig(BaseModel):
    whisper_model: str = "large-v3-turbo"
    device: str = "auto"
    compute_type: str = "auto"
    language: str = "auto"
    prefer_platform_subs: bool = True


class SummarizerConfig(BaseModel):
    api_base: str = "http://localhost:1234/v1"
    api_key: str = "lm-studio"
    model: str = "qwen/qwen3-14b"  # LM Studio 实际服务 id 带 qwen/ 前缀（不带会 400）
    system_prompt: str = (
        "你是一个视频内容分析助手。根据提供的视频字幕或转录文本，生成结构化的内容摘要。\n\n"
        "请按以下格式输出：\n\n"
        "## 核心观点\n（2-3句话概括视频主旨）\n\n"
        "## 关键要点\n（分条列出 3-7 个要点）\n\n"
        "## 标签\n（3-5个关键词标签，用空格分隔）"
    )
    max_tokens: int = 2000


class VisionConfig(BaseModel):
    """Local vision model (qwen3-vl etc. via LM Studio's OpenAI-compatible API).

    Used for OCR-ing slide keyframes and PDF/image pages. Previously these were
    read from VISION_* env vars in convert/vision.py; that env fallback is kept
    for backward compatibility, but config.yaml now takes precedence.
    """
    api_base: str = "http://localhost:1234/v1"
    api_key: str = "lm-studio"
    model: str = "qwen3-vl-30b-a3b-instruct"


class KeyframeConfig(BaseModel):
    """Video keyframe extraction (图文对照). Off by default — it's slow on long
    videos (slides mode OCRs every keyframe through the vision model)."""
    enabled_default: bool = False     # whether normal video tasks extract frames
    phash_threshold: int = 8          # hamming distance for slide-change / dedupe
    scene_threshold: float = 0.4      # ffmpeg `scene` filter threshold (movie mode)
    slides_sample_fps: float = 1.0    # frames/sec sampled in slides mode
    interval_seconds: int = 30        # interval mode: one frame every N seconds
    jpeg_quality: int = 3             # ffmpeg -q:v for extracted JPEGs (2-5 good)
    # ── Keyframe-count control (applied after extraction, before OCR) ──
    # Target count scales with video length: target = minutes * frames_per_minute,
    # then capped by max_frames. When candidates exceed the target, the most
    # visually similar adjacent frames are merged away until the target is met.
    frames_per_minute: float = 3.0    # duration-based target density
    min_gap_seconds: float = 4.0      # drop frames closer than this to the prev kept one
    max_frames: int = 150             # absolute hard cap regardless of duration
    # Second pass: rewrite the raw illustrated.md into a flowing article.md via
    # the local LLM (fix punctuation/typos, merge paragraphs, fuse OCR, drop
    # uninformative images, no timestamps).
    compose_article: bool = True
    # Model used for the article-composition pass. A larger-context model than
    # the summarizer gives fewer chunk seams and better global structure. Empty
    # → fall back to the summarizer model. Uses the summarizer's api_base/key.
    compose_model: str = "qwen3-vl-30b-a3b-instruct"
    # Extra authoritative terms (correct spellings) fed to the corrector so the
    # LLM fixes Whisper homophone typos. On-screen OCR terms are added
    # automatically; add domain terms it can't infer here, e.g. ["语义", "Coze"].
    glossary: list[str] = Field(default_factory=list)
    # Deterministic find→replace applied to the finished article — a reliable
    # backstop for stubborn domain homophones the LLM won't fix (it treats them
    # as proper names), e.g. {"语意": "语义"}. Empty by default.
    replacements: dict[str, str] = Field(default_factory=dict)
    # Target density of illustrative images in the article. Sparse high-value
    # visuals (charts/diagrams/UI) are always kept; abundant B-roll/实拍 in
    # movie-style video is curated down to ≈ minutes × this (evenly spaced).
    images_per_minute: float = 1.0


class ArchiveConfig(BaseModel):
    root_dir: str = "~/VideoArchive"
    keep_video: bool = True

    @property
    def root_path(self) -> Path:
        return Path(self.root_dir).expanduser()


class LoggingConfig(BaseModel):
    level: str = "INFO"


class AppConfig(BaseModel):
    feishu: FeishuConfig = Field(default_factory=FeishuConfig)
    downloader: DownloaderConfig = Field(default_factory=DownloaderConfig)
    transcriber: TranscriberConfig = Field(default_factory=TranscriberConfig)
    summarizer: SummarizerConfig = Field(default_factory=SummarizerConfig)
    vision: VisionConfig = Field(default_factory=VisionConfig)
    keyframe: KeyframeConfig = Field(default_factory=KeyframeConfig)
    archive: ArchiveConfig = Field(default_factory=ArchiveConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)


def load_config(config_path: Optional[str] = None) -> AppConfig:
    """Load configuration from YAML file.

    Search order:
    1. Explicit path argument
    2. VIDEOVAULT_CONFIG environment variable
    3. ./config.yaml (project root)
    4. ~/.config/vellumvault/config.yaml
    5. Fallback to defaults
    """
    search_paths = []

    if config_path:
        search_paths.append(Path(config_path))

    env_path = os.environ.get("VIDEOVAULT_CONFIG")
    if env_path:
        search_paths.append(Path(env_path))

    # Project root: src/vellumvault/config.py → ../../.. = project root
    project_root = Path(__file__).parent.parent.parent
    search_paths.extend([
        Path.cwd() / "config.yaml",
        project_root / "config.yaml",
        Path.home() / ".config" / "vellumvault" / "config.yaml",
    ])

    for path in search_paths:
        if path.exists():
            with open(path) as f:
                data = yaml.safe_load(f) or {}
            return AppConfig(**data)

    # Return defaults if no config file found
    return AppConfig()
