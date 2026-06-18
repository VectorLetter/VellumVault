"""Video downloader using yt-dlp."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Optional

from ..config import DownloaderConfig
from ..models import VideoInfo
from ..utils.logger import get_logger


class Downloader:
    def __init__(self, config: DownloaderConfig):
        self.config = config
        self.log = get_logger()

    def download(self, url: str, output_dir: Path) -> VideoInfo:
        """Download a video and return its metadata.

        Steps:
        1. Fetch metadata (no download)
        2. Download video + audio (or audio only)
        3. Download available subtitles
        """
        output_dir.mkdir(parents=True, exist_ok=True)

        # Step 1: Get metadata
        self.log.info(f"Fetching metadata for: {url}")
        metadata = self._fetch_metadata(url)

        info = VideoInfo(
            title=metadata.get("title", "Untitled"),
            description=metadata.get("description", ""),
            author=metadata.get("uploader", metadata.get("channel", "")),
            channel_url=metadata.get("channel_url", metadata.get("uploader_url", "")),
            duration=int(metadata.get("duration", 0)),
            upload_date=metadata.get("upload_date", ""),
            thumbnail_url=metadata.get("thumbnail", ""),
            tags=metadata.get("tags", []) or [],
        )

        # Step 2: Download video/audio
        self.log.info(f"Downloading: {info.title}")

        if self.config.audio_only:
            audio_path = self._download_audio(url, output_dir)
            info.audio_path = str(audio_path)
        else:
            video_path, audio_path = self._download_video(url, output_dir)
            info.video_path = str(video_path) if video_path else None
            info.audio_path = str(audio_path) if audio_path else None

        # Step 3: Download subtitles
        sub_paths = self._download_subtitles(url, output_dir)
        info.platform_subtitles = sub_paths

        self.log.info(
            f"Download complete: {info.title} "
            f"(duration: {info.duration // 60}m{info.duration % 60}s)"
        )
        return info

    # Error-text fragments that indicate a transient network issue worth
    # retrying — distinct from "real" failures like Unsupported URL / 4xx etc.
    _TRANSIENT_HINTS = (
        "UNEXPECTED_EOF_WHILE_READING",
        "EOF occurred in violation",
        "handshake operation timed out",
        "_ssl.c:",
        "Connection reset",
        "Connection aborted",
        "Read timed out",
        "Temporary failure in name resolution",
    )

    @classmethod
    def _is_transient(cls, stderr: str) -> bool:
        return any(h in stderr for h in cls._TRANSIENT_HINTS)

    def _fetch_metadata(self, url: str) -> dict:
        """Fetch video metadata without downloading. Retries up to twice on
        transient network errors (SSL handshake drops, etc.) before giving up."""
        cmd = [
            "yt-dlp",
            "--dump-json",
            "--no-download",
            "--no-warnings",
            url,
        ]
        if self.config.proxy:
            cmd.extend(["--proxy", self.config.proxy])
        if self.config.cookies_file:
            cmd.extend(["--cookies", self.config.cookies_file])

        import time as _time
        last_err = ""
        for attempt in range(3):  # 1 initial + 2 retries
            if attempt > 0:
                _time.sleep(1.0 * attempt)
                self.log.info(f"yt-dlp 元数据重试 ({attempt}/2): {url}")
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=120
            )
            if result.returncode == 0:
                return json.loads(result.stdout)
            last_err = result.stderr.strip()
            if not self._is_transient(last_err):
                break

        raise RuntimeError(f"Failed to fetch metadata: {last_err}")

    def _download_video(
        self, url: str, output_dir: Path
    ) -> tuple[Optional[Path], Optional[Path]]:
        """Download video and extract audio."""
        video_output = output_dir / "video.%(ext)s"
        audio_output = output_dir / "audio.mp3"

        # Download video
        cmd = [
            "yt-dlp",
            "-f", self.config.format,
            "-o", str(video_output),
            "--no-warnings",
            "--no-playlist",
            url,
        ]
        if self.config.proxy:
            cmd.extend(["--proxy", self.config.proxy])
        if self.config.cookies_file:
            cmd.extend(["--cookies", self.config.cookies_file])

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        if result.returncode != 0:
            raise RuntimeError(f"Download failed: {result.stderr.strip()}")

        # Find the actual video file
        video_file = self._find_file(output_dir, "video.*")

        # Extract audio with ffmpeg
        if video_file:
            self.log.info("Extracting audio...")
            subprocess.run(
                [
                    "ffmpeg", "-i", str(video_file),
                    "-vn", "-acodec", "libmp3lame", "-q:a", "2",
                    "-y", str(audio_output),
                ],
                capture_output=True, timeout=600,
            )

        audio_file = audio_output if audio_output.exists() else None
        return video_file, audio_file

    def _download_audio(self, url: str, output_dir: Path) -> Optional[Path]:
        """Download audio only."""
        audio_output = output_dir / "audio.%(ext)s"

        cmd = [
            "yt-dlp",
            "-f", "bestaudio",
            "-x", "--audio-format", "mp3",
            "--audio-quality", "2",
            "-o", str(audio_output),
            "--no-warnings",
            "--no-playlist",
            url,
        ]
        if self.config.proxy:
            cmd.extend(["--proxy", self.config.proxy])
        if self.config.cookies_file:
            cmd.extend(["--cookies", self.config.cookies_file])

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
        if result.returncode != 0:
            raise RuntimeError(f"Audio download failed: {result.stderr.strip()}")

        return self._find_file(output_dir, "audio.*")

    def _download_subtitles(self, url: str, output_dir: Path) -> dict[str, str]:
        """Download available platform subtitles."""
        cmd = [
            "yt-dlp",
            "--write-subs",
            "--write-auto-subs",
            "--sub-langs", "zh.*,en.*,ja.*",
            "--sub-format", "srt",
            "--skip-download",
            "-o", str(output_dir / "subtitle"),
            "--no-warnings",
            "--no-playlist",
            url,
        ]
        if self.config.proxy:
            cmd.extend(["--proxy", self.config.proxy])
        if self.config.cookies_file:
            cmd.extend(["--cookies", self.config.cookies_file])

        subprocess.run(cmd, capture_output=True, text=True, timeout=300)

        # Find downloaded subtitle files
        subs = {}
        for srt_file in output_dir.glob("subtitle*.srt"):
            # Extract language from filename like subtitle.zh-Hans.srt
            parts = srt_file.stem.split(".")
            if len(parts) > 1:
                lang = parts[-1]
            else:
                lang = "unknown"
            subs[lang] = str(srt_file)

        if subs:
            self.log.info(f"Found platform subtitles: {', '.join(subs.keys())}")
        else:
            self.log.info("No platform subtitles found, will use Whisper")

        return subs

    @staticmethod
    def _find_file(directory: Path, pattern: str) -> Optional[Path]:
        """Find first file matching a glob pattern."""
        files = list(directory.glob(pattern))
        # Exclude subtitle files
        files = [f for f in files if not f.suffix.startswith(".srt")]
        return files[0] if files else None
