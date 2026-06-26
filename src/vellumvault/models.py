"""Data models for VideoVault."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class TaskStatus(str, Enum):
    PENDING = "pending"
    DOWNLOADING = "downloading"
    TRANSCRIBING = "transcribing"
    SUMMARIZING = "summarizing"
    ARCHIVING = "archiving"
    DONE = "done"
    FAILED = "failed"
    AWAITING_MANUAL = "awaiting_manual"  # WeChat: auto-fetch failed, waiting for user to trigger manual mode


class Platform(str, Enum):
    YOUTUBE = "youtube"
    BILIBILI = "bilibili"
    DOUYIN = "douyin"
    TIKTOK = "tiktok"
    TWITTER = "twitter"
    WECHAT = "wechat"
    ARTICLE = "article"      # 微信公众号、知乎、小红书、通用网页 → Markdown
    DOCUMENT = "document"    # PDF / DOCX / DOC / TXT / MD（本地上传或 URL）→ Markdown
    OTHER = "other"


@dataclass
class Task:
    id: Optional[int] = None
    url: str = ""
    platform: str = ""
    status: TaskStatus = TaskStatus.PENDING
    error_message: Optional[str] = None
    source: str = "cli"  # feishu / cli
    feishu_message_id: Optional[str] = None
    feishu_chat_id: Optional[str] = None
    options: str = "{}"  # JSON string of ProcessingOptions
    created_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None


@dataclass
class VideoInfo:
    """Video metadata from yt-dlp."""
    task_id: int = 0
    title: str = ""
    description: str = ""
    author: str = ""
    channel_url: str = ""
    duration: int = 0  # seconds
    upload_date: str = ""
    thumbnail_url: str = ""
    tags: list[str] = field(default_factory=list)
    video_path: Optional[str] = None
    audio_path: Optional[str] = None
    thumbnail_path: Optional[str] = None
    archive_dir: Optional[str] = None
    platform_subtitles: dict[str, str] = field(default_factory=dict)
    # lang -> file path of downloaded subs


@dataclass
class Transcript:
    """Subtitle / transcript data."""
    video_id: int = 0
    source: str = ""  # platform / whisper
    language: str = ""
    content: str = ""
    srt_path: Optional[str] = None


@dataclass
class Summary:
    """AI-generated summary."""
    video_id: int = 0
    model: str = ""
    content: str = ""
    tags: list[str] = field(default_factory=list)
    summary_path: Optional[str] = None


@dataclass
class Keyframe:
    """A single extracted video keyframe paired with its subtitle window.

    Produced by pipeline.keyframe.KeyframeExtractor and rendered into
    illustrated.md by Archiver.save_illustrated_md.
    """
    index: int = 0                      # 1-based ordering
    timestamp: float = 0.0              # seconds into the video
    path: str = ""                      # relative path, e.g. "./keyframes/0001_0034.jpg"
    ocr_text: str = ""                  # vision-model page text (slides mode only)
    subtitle: str = ""                  # transcript text covering this frame's window
    frame_type: str = ""                # vision-classified type (封面/图表/讲话头/…)
