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
