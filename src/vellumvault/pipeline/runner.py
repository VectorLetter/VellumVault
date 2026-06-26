"""Pipeline runner — orchestrates the full download→transcribe→summarize→archive flow."""

from __future__ import annotations

from pathlib import Path

import json

from ..config import AppConfig
from ..db import Database
from ..models import Task, TaskStatus
from ..utils.command_parser import ProcessingOptions
from ..utils.logger import get_logger
from .archiver import Archiver
from .downloader import Downloader
from .keyframe import KeyframeExtractor
from .summarizer import Summarizer
from .transcriber import Transcriber


class PipelineRunner:
    def __init__(self, config: AppConfig, db: Database):
        self.config = config
        self.db = db
        self.log = get_logger()
        self.downloader = Downloader(config.downloader)
        self.transcriber = Transcriber(config.transcriber)
        self.summarizer = Summarizer(config.summarizer)
        self.archiver = Archiver(config.archive)
        self.keyframe_extractor = KeyframeExtractor(config.keyframe, config.vision)

    def _parse_options(self, task: Task) -> ProcessingOptions:
        """Parse processing options from task."""
        opts = ProcessingOptions()
        try:
            data = json.loads(task.options)
            opts.transcribe = data.get("transcribe", True)
            opts.summarize = data.get("summarize", True)
            opts.illustrate = data.get("illustrate", self.config.keyframe.enabled_default)
            opts.illustrate_mode = data.get("illustrate_mode", "auto")
        except (json.JSONDecodeError, TypeError):
            pass
        # Subtitle alignment needs a transcript; force it on when illustrating.
        if opts.illustrate:
            opts.transcribe = True
        return opts

    def process_task(self, task: Task) -> dict:
        """Process a single task through the pipeline.

        Respects ProcessingOptions parsed from the task:
        - download_only: just download, no transcription or summary
        - skip summary: download + transcribe only
        - full pipeline: download + transcribe + summarize (default)
        """
        # ── Article / Document / Twitter tasks use a separate, lightweight
        # pipeline. Twitter joined this group because tweets are
        # text+media+(optional video) mixed content — better archived as a
        # narrative content.md than as a video record. The handler downloads
        # any video via fxtwitter URLs and embeds transcription markers.
        if task.platform in ("article", "document", "twitter"):
            from .convert_handler import ConvertHandler
            handler = ConvertHandler(self.config, self.db, archiver=self.archiver)
            return handler.process(task)

        opts = self._parse_options(task)

        # Count total steps for logging
        total_steps = 1  # download always
        if opts.transcribe:
            total_steps += 1
        if opts.summarize:
            total_steps += 1
        if opts.illustrate:
            total_steps += 1
        total_steps += 1  # archive always
        current_step = 0

        result = {
            "success": False,
            "title": "",
            "summary": "",
            "tags": [],
            "error": None,
            "mode": opts.describe(),
        }

        try:
            # Pre-warm LM Studio in background if summarization will be needed
            if opts.summarize:
                from ..utils.lm_studio import warm_up_async
                warm_up_async(self.config.summarizer.api_base, self.config.summarizer.model)

            # Check if video record already exists (e.g. local file from web UI)
            existing_video = self.db.get_video_by_task(task.id)

            if existing_video:
                # Local file: skip download, use existing record
                current_step += 1
                self.db.update_task_status(task.id, TaskStatus.DOWNLOADING)
                self.log.info(
                    f"[{task.id}] Step {current_step}/{total_steps}: "
                    f"Using existing file (mode: {opts.describe()})"
                )

                from ..models import VideoInfo
                video_id = existing_video["id"]
                archive_dir = Path(existing_video["archive_dir"])
                video_info = VideoInfo(
                    task_id=task.id,
                    title=existing_video["title"] or "",
                    author=existing_video["author"] or "",
                    duration=existing_video["duration"] or 0,
                    video_path=existing_video["video_path"],
                    audio_path=existing_video["audio_path"],
                    archive_dir=str(archive_dir),
                )
                tmp_dir = None
            else:
                # ── Step: Download ──
                current_step += 1
                self.db.update_task_status(task.id, TaskStatus.DOWNLOADING)
                self.log.info(
                    f"[{task.id}] Step {current_step}/{total_steps}: "
                    f"Downloading {task.url} (mode: {opts.describe()})"
                )

                # Create temp download directory
                tmp_dir = self.config.archive.root_path / ".tmp" / str(task.id)

                # Route WeChat Video Channel to special downloader
                if task.platform == "wechat":
                    from .wechat_downloader import WeChatDownloader
                    wechat_dl = WeChatDownloader(
                        tmp_dir,
                        proxy=getattr(self.config.downloader, "proxy", "") or "",
                    )
                    video_info = wechat_dl.download(
                        task.url, task.id,
                        feishu_chat_id=task.feishu_chat_id,
                        feishu_config=self.config.feishu,
                    )
                else:
                    try:
                        video_info = self.downloader.download(task.url, tmp_dir)
                    except RuntimeError as e:
                        # Twitter / X URLs that don't actually contain a video
                        # (Articles, image-only posts, text-only posts) should
                        # fall through to ConvertHandler so we still archive
                        # the tweet text + media.
                        twitter_no_video = task.platform == "twitter" and any(
                            hint in str(e) for hint in (
                                "Unsupported URL",
                                "No video could be found",
                                "no suitable video formats",
                            )
                        )
                        if twitter_no_video:
                            self.log.info(
                                f"[{task.id}] X 链接无视频内容（{str(e)[:80]}），"
                                f"切换到文章/推文解析流程..."
                            )
                            task.platform = "article"
                            self.db.update_task_platform(task.id, "article")
                            from .convert_handler import ConvertHandler
                            handler = ConvertHandler(
                                self.config, self.db, archiver=self.archiver,
                            )
                            return handler.process(task)
                        raise

                video_info.task_id = task.id

                # Prepare archive directory
                archive_dir = self.archiver.prepare_dir(video_info, task.platform)
                video_info.archive_dir = str(archive_dir)

                # Move files to archive directory
                self._move_files(tmp_dir, archive_dir, video_info)

                # Save to database
                video_id = self.db.add_video(
                    task_id=task.id,
                    title=video_info.title,
                    description=video_info.description,
                    author=video_info.author,
                    channel_url=video_info.channel_url,
                    duration=video_info.duration,
                    upload_date=video_info.upload_date,
                    thumbnail_url=video_info.thumbnail_url,
                    tags=video_info.tags,
                    video_path=video_info.video_path,
                    audio_path=video_info.audio_path,
                    archive_dir=str(archive_dir),
                )

            transcript = None
            summary = None

            # ── Step: Transcribe (optional) ──
            if opts.transcribe:
                # Check if transcript already exists (retry resume)
                existing_transcript = self.db.conn.execute(
                    "SELECT * FROM transcripts WHERE video_id = ?", (video_id,)
                ).fetchone()

                if existing_transcript:
                    self.log.info(f"[{task.id}] Transcript already exists, skipping")
                    from ..models import Transcript as TranscriptModel
                    transcript = TranscriptModel(
                        video_id=video_id,
                        source=existing_transcript["source"],
                        language=existing_transcript["language"],
                        content=existing_transcript["content"],
                        srt_path=existing_transcript["srt_path"],
                    )
                else:
                    current_step += 1
                    self.db.update_task_status(task.id, TaskStatus.TRANSCRIBING)
                    self.log.info(f"[{task.id}] Step {current_step}/{total_steps}: Transcribing")

                    transcript = self.transcriber.transcribe(video_info)
                    transcript.video_id = video_id

                    self.archiver.save_transcript(archive_dir, transcript)
                    self.db.add_transcript(
                        video_id=video_id,
                        source=transcript.source,
                        language=transcript.language,
                        content=transcript.content,
                        srt_path=transcript.srt_path,
                    )

            # ── Step: Summarize (optional) ──
            if opts.summarize and transcript:
                # Check if summary already exists (retry resume)
                existing_summary = self.db.conn.execute(
                    "SELECT * FROM summaries WHERE video_id = ?", (video_id,)
                ).fetchone()

                if existing_summary:
                    self.log.info(f"[{task.id}] Summary already exists, skipping")
                    from ..models import Summary as SummaryModel
                    summary = SummaryModel(
                        video_id=video_id,
                        model=existing_summary["model"],
                        content=existing_summary["content"],
                        tags=existing_summary["tags"],
                        summary_path=existing_summary["summary_path"],
                    )
                else:
                    current_step += 1
                    self.db.update_task_status(task.id, TaskStatus.SUMMARIZING)
                    self.log.info(f"[{task.id}] Step {current_step}/{total_steps}: Summarizing")

                    summary = self.summarizer.summarize(transcript, title=video_info.title)
                    summary.video_id = video_id

                    summary_path = self.archiver.save_summary(
                        archive_dir, summary, video_info
                    )
                    summary.summary_path = summary_path
                    self.db.add_summary(
                        video_id=video_id,
                        model=summary.model,
                        content=summary.content,
                        tags=summary.tags,
                        summary_path=summary_path,
                    )

            # ── Step: Illustrate (optional, resumable) — keyframes → illustrated.md ──
            # Runs BEFORE cleanup_video (the video file is still on disk here).
            if opts.illustrate:
                existing_kf = self.db.get_keyframe_set(video_id)
                video_file = video_info.video_path
                if existing_kf:
                    self.log.info(f"[{task.id}] Keyframe set already exists, skipping")
                elif not video_file or not Path(video_file).exists():
                    self.log.warning(
                        f"[{task.id}] illustrate requested but no video file "
                        f"available — skipping 图文对照"
                    )
                else:
                    current_step += 1
                    self.log.info(
                        f"[{task.id}] Step {current_step}/{total_steps}: "
                        f"Extracting keyframes (图文对照)"
                    )
                    from .keyframe import align_subtitles
                    keyframes, resolved_mode = self.keyframe_extractor.extract(
                        video_file, archive_dir, mode=opts.illustrate_mode
                    )
                    align_subtitles(
                        keyframes, transcript.srt_path if transcript else None
                    )
                    illustrated_path = self.archiver.save_illustrated_md(
                        archive_dir, video_info, keyframes,
                        source_url=task.url, mode=resolved_mode,
                    )
                    # Second pass: rewrite the raw frame dump into a flowing
                    # article (punctuation/typos fixed, OCR fused, redundant
                    # images dropped, no timestamps).
                    if self.config.keyframe.compose_article:
                        try:
                            from .composer import ArticleComposer
                            article = ArticleComposer(
                                self.config.summarizer, self.config.keyframe
                            ).compose(
                                keyframes, title=video_info.title,
                                archive_dir=archive_dir, mode=resolved_mode,
                                duration=video_info.duration,
                            )
                            if article:
                                (archive_dir / "article.md").write_text(
                                    article, encoding="utf-8"
                                )
                                self.log.info(f"[{task.id}] article.md composed")
                        except Exception as e:  # noqa: BLE001 — article is best-effort
                            self.log.warning(f"[{task.id}] article compose failed: {e}")
                    self.db.add_keyframe_set(
                        video_id=video_id,
                        mode=resolved_mode,
                        frame_count=len(keyframes),
                        illustrated_path=illustrated_path,
                    )

            # ── Step: Finalize ──
            current_step += 1
            self.db.update_task_status(task.id, TaskStatus.ARCHIVING)
            self.log.info(f"[{task.id}] Step {current_step}/{total_steps}: Archiving")

            # Save metadata
            from ..models import Transcript as TranscriptModel, Summary as SummaryModel
            self.archiver.save_metadata(
                archive_dir,
                video_info,
                transcript or TranscriptModel(),
                summary or SummaryModel(),
            )

            # Save unified content.md — same shape as article/document tasks.
            # Includes the original creator's description (yt-dlp metadata),
            # an embedded link to ./video.mp4, the transcript, and the AI
            # summary. Skip for local-file tasks where there's no
            # creator description to add value beyond summary.md.
            if task.platform != "local":
                self.archiver.save_content_md(
                    archive_dir,
                    video_info,
                    transcript=transcript,
                    summary=summary,
                    source_url=task.url,
                )

            # Clean up video if configured
            self.archiver.cleanup_video(video_info)

            # Clean up temp directory
            if tmp_dir:
                self._cleanup_tmp(tmp_dir)

            # Mark as done
            self.db.update_task_status(task.id, TaskStatus.DONE)
            self.log.info(
                f"[{task.id}] Complete! ({opts.describe()}) "
                f"Archived to: {archive_dir}"
            )

            result["success"] = True
            result["title"] = video_info.title
            result["summary"] = summary.content if summary else ""
            result["tags"] = summary.tags if summary else []
            result["archive_dir"] = str(archive_dir)
            result["duration"] = video_info.duration
            result["author"] = video_info.author

        except Exception as e:
            # WeChat auto-fetch failed → park as AWAITING_MANUAL (not failed)
            from .wechat_downloader import WeChatNeedsManual
            if isinstance(e, WeChatNeedsManual):
                self.log.info(f"[{task.id}] 视频号任务已挂起，等待用户手动处理: {e}")
                self.db.update_task_status(
                    task.id, TaskStatus.AWAITING_MANUAL,
                    error_message="自动获取失败，请在 Web UI 点击 '手动处理' 按钮",
                )
                result["awaiting_manual"] = True
            else:
                self.log.error(f"[{task.id}] Pipeline failed: {e}", exc_info=True)
                self.db.update_task_status(
                    task.id, TaskStatus.FAILED, error_message=str(e)
                )
                result["error"] = str(e)

        return result

    def process_all_pending(self) -> list[dict]:
        """Process all pending tasks, skipping WeChat tasks (need user interaction)."""
        tasks = self.db.get_pending_tasks()
        if not tasks:
            self.log.info("No pending tasks")
            return []

        if not tasks:
            return []

        self.log.info(f"Processing {len(tasks)} pending task(s)")
        results = []
        for task in tasks:
            result = self.process_task(task)
            results.append(result)
        return results

    def _move_files(
        self, src_dir: Path, dest_dir: Path, video_info
    ):
        """Move downloaded files from temp to archive directory."""
        import shutil

        for src_file in src_dir.iterdir():
            if src_file.is_file():
                dest_file = dest_dir / src_file.name
                shutil.move(str(src_file), str(dest_file))

                # Update paths in video_info
                if video_info.video_path and Path(video_info.video_path).name == src_file.name:
                    video_info.video_path = str(dest_file)
                if video_info.audio_path and Path(video_info.audio_path).name == src_file.name:
                    video_info.audio_path = str(dest_file)

        # Update subtitle paths
        new_subs = {}
        for lang, sub_path in video_info.platform_subtitles.items():
            old_name = Path(sub_path).name
            new_path = dest_dir / old_name
            if new_path.exists():
                new_subs[lang] = str(new_path)
        video_info.platform_subtitles = new_subs

    @staticmethod
    def _cleanup_tmp(tmp_dir: Path):
        """Remove temporary download directory."""
        import shutil
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
