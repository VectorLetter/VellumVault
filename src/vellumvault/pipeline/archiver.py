"""Archive video files, transcripts, and summaries."""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Optional

from ..config import ArchiveConfig
from ..models import Summary, Transcript, VideoInfo
from ..utils.logger import get_logger


class Archiver:
    def __init__(self, config: ArchiveConfig):
        self.config = config
        self.log = get_logger()

    def prepare_dir(self, video_info: VideoInfo, platform: str) -> Path:
        """Create and return the archive directory for a video."""
        root = self.config.root_path / "videos"
        root.mkdir(parents=True, exist_ok=True)

        # Generate directory name: YYYY-MM-DD_platform_title
        date_str = datetime.now().strftime("%Y-%m-%d")
        title_short = self._sanitize_filename(video_info.title)[:60]
        dir_name = f"{date_str}_{platform}_{title_short}"

        archive_dir = root / dir_name
        archive_dir.mkdir(parents=True, exist_ok=True)

        return archive_dir

    def save_transcript(
        self, archive_dir: Path, transcript: Transcript
    ) -> str:
        """Save transcript as plain text file."""
        txt_path = archive_dir / "transcript.txt"
        txt_path.write_text(transcript.content, encoding="utf-8")
        self.log.info(f"Transcript saved: {txt_path}")
        return str(txt_path)

    def save_content_md(
        self,
        archive_dir: Path,
        video_info: VideoInfo,
        transcript: Optional["Transcript"] = None,
        summary: Optional["Summary"] = None,
        source_url: str = "",
    ) -> str:
        """Write a unified content.md for a downloaded video — same shape as
        article/document tasks produce. Combines:

          - frontmatter (title, source_url, author, published_at, duration)
          - the title as H1
          - the original description (yt-dlp metadata) as the lead text
          - an embedded reference to ./video.mp4
          - the transcribed subtitles (if available)
          - the AI summary (if available)

        This makes every archive — articles, documents, videos — openable as a
        single ``content.md`` with consistent structure across all platforms."""
        import json as _json

        md_path = archive_dir / "content.md"

        # frontmatter
        fm_lines = ["---"]

        def emit(key: str, value):
            if value in (None, "", []):
                return
            fm_lines.append(f"{key}: {_json.dumps(value, ensure_ascii=False)}")

        emit("title", video_info.title)
        emit("source_url", source_url)
        emit("author", video_info.author)
        emit("published_at", video_info.upload_date or "")
        emit("saved_at", datetime.now().isoformat())
        if video_info.duration:
            mins, secs = divmod(int(video_info.duration), 60)
            emit("duration", f"{mins}分{secs:02d}秒")
        if getattr(video_info, "tags", None):
            emit("tags", list(video_info.tags))
        fm_lines.append("---")

        # body
        body: list[str] = ["", f"# {video_info.title}", ""]

        desc = (video_info.description or "").strip()
        if desc:
            body.append(desc)
            body.append("")

        # Embed video — relative link works in Obsidian and on the filesystem
        body.append("## 视频")
        body.append("")
        body.append("[video.mp4](./video.mp4)")
        body.append("")

        # Always show transcript + summary headings for visual consistency;
        # use placeholders when content is missing rather than dropping the
        # whole section (the absence of "### 视频字幕" would be ambiguous —
        # is there no audio, or did we just not try?).
        body.append("### 视频字幕")
        body.append("")
        if transcript and (transcript.content or "").strip():
            body.append(transcript.content.strip())
        else:
            body.append("_（未识别到可转录的语音）_")
        body.append("")

        if summary and (summary.content or "").strip():
            body.append("### 视频内容总结")
            body.append("")
            body.append(summary.content.strip())
            body.append("")

        md_path.write_text("\n".join(fm_lines) + "\n".join(body), encoding="utf-8")
        self.log.info(f"Content saved: {md_path}")
        return str(md_path)

    def save_illustrated_md(
        self,
        archive_dir: Path,
        video_info: VideoInfo,
        keyframes: list,
        source_url: str = "",
        mode: str = "",
    ) -> str:
        """Write illustrated.md — the image+text artifact pairing each extracted
        keyframe with the subtitles spoken while it was on screen (and, for slide
        decks, the OCR'd page text). Kept as a SEPARATE file so the content.md
        contract is untouched."""
        import json as _json

        md_path = archive_dir / "illustrated.md"

        # frontmatter (same emit() convention as save_content_md)
        fm_lines = ["---"]

        def emit(key: str, value):
            if value in (None, "", []):
                return
            fm_lines.append(f"{key}: {_json.dumps(value, ensure_ascii=False)}")

        emit("title", video_info.title)
        emit("source_url", source_url)
        emit("author", video_info.author)
        emit("mode", mode)
        emit("frame_count", len(keyframes))
        emit("generated_at", datetime.now().isoformat())
        fm_lines.append("---")

        mode_label = {"slides": "幻灯片 OCR", "scene": "镜头", "interval": "固定间隔"}.get(
            mode, mode or "未知"
        )
        body: list[str] = [
            "",
            f"# {video_info.title} · 图文对照",
            "",
            f"> 模式：{mode_label} ｜ 关键帧 {len(keyframes)} 张",
            "",
        ]

        for kf in keyframes:
            ts = int(getattr(kf, "timestamp", 0))
            mins, secs = divmod(ts, 60)
            body.append(f"## [{mins:02d}:{secs:02d}]")
            body.append("")
            body.append(f"![]({kf.path})")
            body.append("")
            ocr = (getattr(kf, "ocr_text", "") or "").strip()
            if ocr:
                body.append("**画面文字**")
                body.append("")
                body.append(ocr)
                body.append("")
            sub = (getattr(kf, "subtitle", "") or "").strip()
            if sub:
                body.append("**字幕**")
                body.append("")
                body.append(sub)
                body.append("")

        md_path.write_text("\n".join(fm_lines) + "\n".join(body), encoding="utf-8")
        self.log.info(f"Illustrated doc saved: {md_path}")
        return str(md_path)

    def save_summary(
        self, archive_dir: Path, summary: Summary, video_info: VideoInfo
    ) -> str:
        """Save summary as Markdown file."""
        md_path = archive_dir / "summary.md"

        # Build Markdown content with metadata header
        md_parts = [
            f"# {video_info.title}",
            "",
            f"- **作者**: {video_info.author}",
            f"- **时长**: {video_info.duration // 60}分{video_info.duration % 60}秒",
            f"- **上传日期**: {video_info.upload_date}",
            f"- **模型**: {summary.model}",
            f"- **生成时间**: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
            "",
            "---",
            "",
            summary.content,
        ]

        md_path.write_text("\n".join(md_parts), encoding="utf-8")
        self.log.info(f"Summary saved: {md_path}")
        return str(md_path)

    def save_metadata(
        self,
        archive_dir: Path,
        video_info: VideoInfo,
        transcript: Transcript,
        summary: Summary,
    ) -> str:
        """Save complete metadata as JSON."""
        meta_path = archive_dir / "metadata.json"

        metadata = {
            "title": video_info.title,
            "author": video_info.author,
            "description": video_info.description,
            "duration": video_info.duration,
            "upload_date": video_info.upload_date,
            "channel_url": video_info.channel_url,
            "thumbnail_url": video_info.thumbnail_url,
            "tags": video_info.tags,
            "transcript_source": transcript.source,
            "transcript_language": transcript.language,
            "summary_model": summary.model,
            "summary_tags": summary.tags,
            "archived_at": datetime.now().isoformat(),
            "files": {
                "video": video_info.video_path,
                "audio": video_info.audio_path,
                "subtitle_srt": transcript.srt_path,
                "summary_md": str(archive_dir / "summary.md"),
                "transcript_txt": str(archive_dir / "transcript.txt"),
            },
        }

        meta_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.log.info(f"Metadata saved: {meta_path}")
        return str(meta_path)

    def cleanup_video(self, video_info: VideoInfo):
        """Remove video file if keep_video is False."""
        if not self.config.keep_video and video_info.video_path:
            video_path = Path(video_info.video_path)
            if video_path.exists():
                video_path.unlink()
                self.log.info(f"Video file removed (keep_video=false): {video_path}")

    @staticmethod
    def _sanitize_filename(name: str) -> str:
        """Remove or replace characters that are invalid in filenames."""
        # Replace problematic characters
        name = re.sub(r'[\\/*?:"<>|]', "", name)
        # Replace spaces and other whitespace
        name = re.sub(r"\s+", "_", name)
        # Remove leading/trailing dots and spaces
        name = name.strip("._")
        return name or "untitled"
