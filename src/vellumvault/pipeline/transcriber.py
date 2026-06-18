"""Video transcription using platform subtitles or faster-whisper."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from ..config import TranscriberConfig
from ..models import Transcript, VideoInfo
from ..utils.logger import get_logger


class Transcriber:
    def __init__(self, config: TranscriberConfig):
        self.config = config
        self.log = get_logger()
        self._whisper_model = None  # Lazy load

    def transcribe(self, video_info: VideoInfo) -> Transcript:
        """Get transcript for a video.

        Priority:
        1. Platform subtitles (if available and preferred)
        2. Whisper transcription from audio
        """
        # Try platform subtitles first
        if self.config.prefer_platform_subs and video_info.platform_subtitles:
            self.log.info("Using platform subtitles")
            return self._use_platform_subs(video_info)

        # Fall back to Whisper
        audio_path = video_info.audio_path or video_info.video_path
        if not audio_path:
            raise RuntimeError("No audio file available for transcription")

        self.log.info("Transcribing with Whisper...")
        return self._whisper_transcribe(audio_path, video_info)

    def _use_platform_subs(self, video_info: VideoInfo) -> Transcript:
        """Parse and use platform-provided subtitles."""
        # Prefer Chinese, then English, then whatever is available
        preferred_order = ["zh-Hans", "zh", "zh-CN", "zh-TW", "en", "en-US"]
        chosen_lang = None
        chosen_path = None

        for lang in preferred_order:
            if lang in video_info.platform_subtitles:
                chosen_lang = lang
                chosen_path = video_info.platform_subtitles[lang]
                break

        if not chosen_path:
            # Just pick the first available
            chosen_lang, chosen_path = next(iter(video_info.platform_subtitles.items()))

        content = self._parse_srt(chosen_path)
        self.log.info(
            f"Platform subtitles loaded: {chosen_lang} "
            f"({len(content)} characters)"
        )

        return Transcript(
            source="platform",
            language=chosen_lang,
            content=content,
            srt_path=chosen_path,
        )

    def _whisper_transcribe(
        self, audio_path: str, video_info: VideoInfo
    ) -> Transcript:
        """Transcribe audio using faster-whisper."""
        model = self._get_whisper_model()

        language = None if self.config.language == "auto" else self.config.language

        self.log.info(
            f"Running Whisper on: {Path(audio_path).name} "
            f"(model: {self.config.whisper_model})"
        )

        segments, info = model.transcribe(
            audio_path,
            language=language,
            beam_size=5,
            vad_filter=True,
            vad_parameters=dict(min_silence_duration_ms=500),
        )

        detected_lang = info.language
        self.log.info(
            f"Detected language: {detected_lang} "
            f"(probability: {info.language_probability:.2%})"
        )

        # Build SRT content and plain text
        srt_lines = []
        text_parts = []
        for i, segment in enumerate(segments, 1):
            start = self._format_timestamp(segment.start)
            end = self._format_timestamp(segment.end)
            text = segment.text.strip()

            srt_lines.append(f"{i}")
            srt_lines.append(f"{start} --> {end}")
            srt_lines.append(text)
            srt_lines.append("")

            text_parts.append(text)

        # Save SRT file
        srt_content = "\n".join(srt_lines)
        archive_dir = Path(video_info.archive_dir) if video_info.archive_dir else Path(audio_path).parent
        srt_path = archive_dir / f"subtitle_whisper_{detected_lang}.srt"
        srt_path.write_text(srt_content, encoding="utf-8")

        content = "\n".join(text_parts)
        self.log.info(
            f"Whisper transcription complete: {len(content)} characters"
        )

        return Transcript(
            source="whisper",
            language=detected_lang,
            content=content,
            srt_path=str(srt_path),
        )

    def _get_whisper_model(self):
        """Lazy load the Whisper model."""
        if self._whisper_model is None:
            from faster_whisper import WhisperModel

            device = self.config.device
            if device == "auto":
                import platform as pf
                if pf.processor() == "arm":
                    # Apple Silicon: use CPU with int8 for best performance
                    device = "cpu"
                    compute_type = "int8"
                else:
                    device = "cpu"
                    compute_type = "int8"
            else:
                compute_type = self.config.compute_type
                if compute_type == "auto":
                    compute_type = "int8"

            self.log.info(
                f"Loading Whisper model: {self.config.whisper_model} "
                f"(device: {device}, compute: {compute_type})"
            )

            self._whisper_model = WhisperModel(
                self.config.whisper_model,
                device=device,
                compute_type=compute_type,
            )

        return self._whisper_model

    @staticmethod
    def _parse_srt(srt_path: str) -> str:
        """Parse SRT file and extract plain text."""
        path = Path(srt_path)
        if not path.exists():
            return ""

        content = path.read_text(encoding="utf-8")
        lines = content.strip().split("\n")

        text_parts = []
        for line in lines:
            line = line.strip()
            # Skip sequence numbers, timestamps, and empty lines
            if not line:
                continue
            if line.isdigit():
                continue
            if "-->" in line:
                continue
            # Remove HTML tags sometimes present in subtitles
            import re
            line = re.sub(r"<[^>]+>", "", line)
            if line:
                text_parts.append(line)

        return "\n".join(text_parts)

    @staticmethod
    def _format_timestamp(seconds: float) -> str:
        """Format seconds as SRT timestamp: HH:MM:SS,mmm"""
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        millis = int((seconds % 1) * 1000)
        return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"
