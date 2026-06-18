"""Pipeline handler for article / document tasks.

Independent of the video pipeline. Flow:

  URL or file://path
    │
    ▼
  vellumvault.convert.convert()  →  tmp_dir/content.md + tmp_dir/images/
    │
    ▼
  Parse frontmatter (title/author/source_url/...)
    │
    ▼
  Archiver.prepare_dir()        →  {root}/videos/{date}_{platform}_{title}/
    │
    ▼
  Move content.md + images/ + (original file if uploaded) to archive_dir
    │
    ▼
  Write metadata.json
    │
    ▼
  If options.summarize → call Summarizer on content.md → summary.md
    │
    ▼
  DB update_task_status(DONE)
"""
from __future__ import annotations

import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Optional

import httpx

from ..config import AppConfig
from ..db import Database
from ..models import Summary, Task, TaskStatus, Transcript, VideoInfo
from ..utils.logger import get_logger
from .archiver import Archiver
from .summarizer import Summarizer

# Imports kept local where heavy (convert module pulls trafilatura/pymupdf/...)


# Regex to grab the frontmatter block of a generated content.md
_FM_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n", re.DOTALL)
# Simple "key: value" parser — sufficient for the slim frontmatter we emit
_FM_LINE = re.compile(r'^([a-zA-Z_]+):\s*(.*)$')


# Vision-LLM prompt for OCR'ing a single image. Tuned for Xiaohongshu / Weibo
# style slide images: title + bullets, sometimes pure text screenshots.
_OCR_PROMPT = (
    "你正在把一张图片中的文字内容提取为 Markdown。\n"
    "- 保留视觉上的标题/小标题层级（用 # ## ###）。\n"
    "- 列表用 - 或数字。\n"
    "- 如果是表格，用 Markdown 表格语法。\n"
    "- 如果包含纯插画/装饰图形而没有文字，回一句话描述它表达的核心信息（放在 > 引用块里）。\n"
    "- 不要做总结、不要发表评论，只转写图片里的内容。\n"
    "- 直接输出 Markdown，不要套 ```markdown 代码块。\n"
    "- 如果识别不出任何内容，只输出 `（无文字）`。\n"
)


def _demote_headings(md: str, *, min_level: int = 2) -> str:
    """Bump every Markdown heading down so the highest level is `min_level`.

    Used when embedding OCR output / transcripts inside an article: the host
    document already owns h1/h2, so internal h1s would create competing top
    headings. ``min_level=4`` keeps everything as h4 or smaller."""
    if not md:
        return md

    def _repl(m: "re.Match") -> str:
        hashes = m.group(1)
        new_level = min(6, max(min_level, len(hashes) + (min_level - 1)))
        return "#" * new_level + " "

    return re.sub(r"^(#{1,6})\s+", _repl, md, flags=re.MULTILINE)


def _longest_overlap(a: str, b: str, *, min_len: int = 20) -> int:
    """Return the length L such that a[-L:] == b[:L], maximised.
    Used to dedupe rolling overlap between consecutive OCR'd slide images."""
    max_check = min(len(a), len(b), 2000)
    # Walk from large to small for the first match — O(N) per check, fine for
    # short texts. For very long strings we'd want KMP/suffix-array.
    for L in range(max_check, min_len - 1, -1):
        if a[-L:] == b[:L]:
            return L
    return 0


class ConvertHandler:
    """Handle article / document tasks (URL → MD, PDF/DOCX → MD).

    Re-uses VideoVault's Archiver + Summarizer plumbing, but bypasses the
    video-specific download/transcribe steps entirely.
    """

    def __init__(self, config: AppConfig, db: Database, archiver: Archiver):
        self.config = config
        self.db = db
        self.archiver = archiver
        self.log = get_logger()

    # ----------------------------------------------------------------------
    # Public entry: called from runner.process_task()
    # ----------------------------------------------------------------------
    def process(self, task: Task) -> dict:
        """Process one article/document task end-to-end.

        Returns a dict shaped like other pipeline results
        (keys: id, status, archive_dir, title, error if any).
        """
        # Result shape mirrors PipelineRunner.process_task so the Feishu
        # notifier (and other downstream consumers) can treat article /
        # document / twitter tasks the same as video tasks.
        result = {
            "id": task.id,
            "status": "done",
            "success": True,
            "platform": task.platform,
            "title": "",
            "author": "",
            "duration": 0,
            "summary": "",
            "tags": [],
            "mode": "抓取 → 解析 → 总结",
            "error": None,
        }
        try:
            opts = self._parse_options(task.options)

            # Step 1: convert source → markdown
            self.db.update_task_status(task.id, TaskStatus.DOWNLOADING)
            self.log.info(f"[{task.id}] 抓取/解析 → Markdown ...")
            tmp_dir = self.config.archive.root_path / ".tmp" / f"convert_{task.id}"
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir)
            tmp_dir.mkdir(parents=True, exist_ok=True)

            source_for_convert, original_file = self._materialize_input(task, tmp_dir)
            md_path = self._run_convert(source_for_convert, tmp_dir, task)

            # Step 2: parse frontmatter to recover metadata
            content_text = md_path.read_text(encoding="utf-8")
            fm = self._parse_frontmatter(content_text)
            title = fm.get("title") or self._fallback_title(task, original_file)
            self.log.info(f"[{task.id}] 解析完成，标题：{title}")

            # Step 3: prepare archive dir using VideoInfo as the carrier
            video_info = VideoInfo(
                task_id=task.id,
                title=title,
                author=fm.get("author", ""),
                description=fm.get("description", ""),
                upload_date=(fm.get("published_at") or fm.get("saved_at") or "")[:10],
                # Reuse video_path slot to point at content.md (Archiver only uses
                # title for naming; this slot is a convenient handle for the file).
            )
            self.db.update_task_status(task.id, TaskStatus.ARCHIVING)
            archive_dir = self.archiver.prepare_dir(video_info, task.platform)

            # Step 4: move content.md + images/ + original file backup
            self._move_outputs(tmp_dir, archive_dir, md_path, original_file)
            content_in_archive = archive_dir / "content.md"
            video_info.video_path = str(content_in_archive)  # for metadata.json files map
            video_info.archive_dir = str(archive_dir)
            # Also move any video.mp4 / audio.mp3 produced by source modules
            for extra in ("video.mp4", "audio.mp3"):
                src = tmp_dir / extra
                if src.exists():
                    shutil.move(str(src), str(archive_dir / extra))

            # Step 4.5: resolve any in-body processing markers emitted by source
            # modules (e.g. xiaohongshu: video transcribe, image OCR). This runs
            # BEFORE the AI summary so the summary sees the transcribed text.
            self._resolve_markers(content_in_archive, archive_dir, task)

            # Step 5: optional AI summary
            summary_path: Optional[Path] = None
            summary_obj = None
            if opts.get("summarize"):
                summary_path, summary_obj = self._summarize(
                    content_in_archive, title, task.id,
                )

            # Step 6: write our own metadata.json (cleaner than the video one)
            self._write_metadata(
                archive_dir, video_info, task, fm,
                summary_path=summary_path,
                original_file=archive_dir / original_file.name if original_file else None,
            )

            # Step 7: register video record + complete
            self.db.add_video(
                task_id=task.id,
                title=video_info.title,
                description=video_info.description,
                author=video_info.author,
                channel_url="",
                duration=0,
                upload_date=video_info.upload_date,
                thumbnail_url="",
                tags=fm.get("tags", []) if isinstance(fm.get("tags"), list) else [],
                video_path=str(content_in_archive),
                audio_path=None,
                archive_dir=str(archive_dir),
            )
            self.db.update_task_status(task.id, TaskStatus.DONE)
            self.log.info(f"[{task.id}] 完成 → {archive_dir}")
            result.update(
                archive_dir=str(archive_dir),
                title=title,
                author=video_info.author or "",
                summary=(summary_obj.content if summary_obj else ""),
                tags=(summary_obj.tags if summary_obj else
                      (fm.get("tags", []) if isinstance(fm.get("tags"), list) else [])),
            )
            # Cleanup tmp
            shutil.rmtree(tmp_dir, ignore_errors=True)
            return result

        except Exception as e:
            self.log.error(f"[{task.id}] Convert pipeline failed: {e}", exc_info=True)
            self.db.update_task_status(
                task.id, TaskStatus.FAILED, error_message=str(e)
            )
            result["status"] = "failed"
            result["success"] = False
            result["error"] = str(e)
            return result

    # ----------------------------------------------------------------------
    # Steps
    # ----------------------------------------------------------------------
    def _materialize_input(self, task: Task, tmp_dir: Path) -> tuple[str, Optional[Path]]:
        """Translate task.url into something convert.convert() can consume.

        Returns (source_str, original_file_path_for_backup).
        - file://... → strip prefix, return local path
        - https://...pdf/.docx URL → download into tmp_dir, return local path
        - other URLs → return as-is (web/wechat/zhihu/xhs/x dispatch)
        """
        url = task.url
        if url.startswith("file://"):
            local = Path(url[len("file://"):])
            return str(local), local

        # Remote document URL → download to tmp first
        if task.platform == "document":
            suffix = Path(url.split("?", 1)[0]).suffix.lower() or ".bin"
            local = tmp_dir / f"original{suffix}"
            self.log.info(f"[{task.id}] 下载远端文档: {url}")
            with httpx.Client(follow_redirects=True, timeout=120.0) as c:
                r = c.get(url)
                r.raise_for_status()
                local.write_bytes(r.content)
            return str(local), local

        # Article URL: convert.convert() handles fetching internally
        return url, None

    def _run_convert(self, source: str, tmp_dir: Path, task: Task) -> Path:
        """Call the convert module and return path to content.md inside tmp_dir."""
        from ..convert.convert import convert as _convert

        # PDF mode selection: "vision-auto" routes sparse-text / PPT-aspect /
        # scanned pages through the local vision model while keeping
        # dense-text pages on pymupdf4llm. For business reports (PPT exports,
        # 调研报告, slide decks) this dramatically improves output vs pure
        # text mode — text-only mode mangles tables and loses chart context.
        # The hybrid only invokes the VL model when needed, so cost is bounded.
        out_path = _convert(source, tmp_dir, mode="vision-auto", uploader=None)

        # The convert module writes to `tmp_dir/content.md` by default. If a
        # specific source module ever returns a different filename, normalise:
        if out_path.name != "content.md":
            target = tmp_dir / "content.md"
            out_path.rename(target)
            out_path = target
        return out_path

    def _parse_frontmatter(self, md_text: str) -> dict:
        m = _FM_RE.match(md_text)
        if not m:
            return {}
        block = m.group(1)
        out: dict = {}
        for line in block.splitlines():
            mm = _FM_LINE.match(line)
            if not mm:
                continue
            key, raw = mm.group(1), mm.group(2).strip()
            # Inline array: tags: ["a", "b"]
            if raw.startswith("[") and raw.endswith("]"):
                try:
                    out[key] = json.loads(raw)
                except json.JSONDecodeError:
                    out[key] = []
                continue
            # Quoted scalar
            if (raw.startswith('"') and raw.endswith('"')) or (
                raw.startswith("'") and raw.endswith("'")
            ):
                try:
                    out[key] = json.loads(raw) if raw.startswith('"') else raw[1:-1]
                except json.JSONDecodeError:
                    out[key] = raw[1:-1]
            else:
                out[key] = raw
        return out

    def _fallback_title(self, task: Task, original_file: Optional[Path]) -> str:
        if original_file is not None:
            return original_file.stem or "untitled"
        # URL-derived best effort
        return task.url.rsplit("/", 1)[-1][:50] or "untitled"

    def _move_outputs(
        self,
        tmp_dir: Path,
        archive_dir: Path,
        md_path: Path,
        original_file: Optional[Path],
    ) -> None:
        """Move content.md + images/ + original file backup into archive_dir."""
        # content.md
        target_md = archive_dir / "content.md"
        if target_md.exists():
            target_md.unlink()
        shutil.move(str(md_path), str(target_md))

        # images/
        src_images = tmp_dir / "images"
        if src_images.exists() and any(src_images.iterdir()):
            dst_images = archive_dir / "images"
            if dst_images.exists():
                shutil.rmtree(dst_images)
            shutil.move(str(src_images), str(dst_images))

        # original file backup (only for uploaded files / downloaded documents)
        if original_file is not None and original_file.exists():
            backup = archive_dir / original_file.name
            if not backup.exists():
                shutil.copy2(original_file, backup)

    # ── Marker resolution ─────────────────────────────────────────────────
    # Source modules (e.g. xiaohongshu.py) can emit plain-text tokens in the
    # rendered markdown to request post-processing the convert layer alone
    # cannot do — like Whisper transcription or LLM vision OCR. We resolve
    # them here before the final summary so the summary sees everything.

    _VIDEO_MARKER_RE = re.compile(r"\[\[VV-VIDEO-TRANSCRIBE:([^\]]+)\]\]")
    _OCR_MARKER_RE   = re.compile(r"\[\[VV-OCR-IMAGES\]\]")

    def _resolve_markers(self, content_path: Path, archive_dir: Path, task: Task) -> None:
        """Find [[VV-...]] markers in content.md and replace each with the
        resolved Markdown block (transcripts, OCR results)."""
        text = content_path.read_text(encoding="utf-8")
        original = text

        # Video transcribe + summarize
        for m in self._VIDEO_MARKER_RE.finditer(text):
            audio_rel = m.group(1).strip()
            replacement = self._resolve_video_marker(audio_rel, archive_dir, task)
            text = text.replace(m.group(0), replacement, 1)

        # Image OCR (rolling dedupe, hierarchy-aware)
        if self._OCR_MARKER_RE.search(text):
            replacement = self._resolve_ocr_marker(text, archive_dir, task)
            text = self._OCR_MARKER_RE.sub(replacement, text, count=1)

        if text != original:
            content_path.write_text(text, encoding="utf-8")

    def _resolve_video_marker(self, audio_rel: str, archive_dir: Path, task: Task) -> str:
        """Transcribe + summarize the audio file. Returns markdown block."""
        audio_path = archive_dir / audio_rel
        if not audio_path.exists():
            self.log.warning(f"[{task.id}] 视频音频不存在：{audio_path}")
            return f"_（音频文件缺失：{audio_rel}）_"

        self.log.info(f"[{task.id}] 转录视频音频 → Whisper ...")
        self.db.update_task_status(task.id, TaskStatus.TRANSCRIBING)
        try:
            from .transcriber import Transcriber
            transcriber = Transcriber(self.config.transcriber)
            vinfo = VideoInfo(
                task_id=task.id,
                title="(xiaohongshu video)",
                audio_path=str(audio_path),
                video_path=str(audio_path),
            )
            transcript = transcriber.transcribe(vinfo)
            transcript_text = (transcript.content or "").strip()
        except Exception as e:
            self.log.error(f"[{task.id}] 视频转录失败：{e}")
            return f"_（视频转录失败：{e}）_"

        # Save transcript.txt for completeness
        try:
            (archive_dir / "transcript.txt").write_text(transcript_text, encoding="utf-8")
        except Exception:
            pass

        # Summarize the transcript
        summary_md = ""
        if transcript_text:
            try:
                self.log.info(f"[{task.id}] 总结视频内容 → LM Studio ...")
                self.db.update_task_status(task.id, TaskStatus.SUMMARIZING)
                summarizer = Summarizer(self.config.summarizer)
                summary = summarizer.summarize_raw_text(
                    transcript_text, title="（视频内容）",
                )
                summary_md = (summary.content or "").strip()
            except Exception as e:
                self.log.warning(f"[{task.id}] 视频总结失败（继续）：{e}")
                summary_md = f"_（视频总结失败：{e}）_"

        # Re-indent any headings inside transcript/summary so they nest under our H3
        transcript_indented = _demote_headings(transcript_text, min_level=4)
        summary_indented = _demote_headings(summary_md, min_level=4)

        parts = ["### 视频字幕", "", transcript_indented or "_（无内容）_"]
        if summary_md:
            parts += ["", "### 视频内容总结", "", summary_indented]
        return "\n".join(parts)

    def _resolve_ocr_marker(self, full_text: str, archive_dir: Path, task: Task) -> str:
        """OCR all images that appear earlier in the markdown body via vision
        LLM, dedupe rolling overlaps, return the section markdown.

        The replacement is a regex-substitution string, so $/\\ chars from
        the OCR output would break re.sub. We return a constant that includes
        no backreferences."""
        # Collect images in document order from content.md
        # Pattern matches both ./images/x.png and absolute paths
        image_refs = re.findall(r"!\[[^\]]*\]\((\./images/[^)\s]+)\)", full_text)
        if not image_refs:
            return ""  # nothing to OCR

        # Dedupe while preserving order
        seen: set[str] = set()
        ordered: list[str] = []
        for ref in image_refs:
            if ref not in seen:
                seen.add(ref)
                ordered.append(ref)

        self.log.info(f"[{task.id}] OCR {len(ordered)} 张图（vision 模型）...")
        from ..convert import vision as vis

        per_image_md: list[str] = []
        for idx, ref in enumerate(ordered, 1):
            local = archive_dir / ref.lstrip("./")
            if not local.exists():
                per_image_md.append(f"_（图 {idx} 文件缺失：{ref}）_")
                continue
            try:
                data = local.read_bytes()
                ocr = vis.transcribe_page(data, prompt=_OCR_PROMPT, timeout=180.0).strip()
            except Exception as e:
                self.log.warning(f"[{task.id}] 图 {idx} OCR 失败：{e}")
                per_image_md.append(f"_（图 {idx} OCR 失败：{e}）_")
                continue
            per_image_md.append(ocr or "_（图 {idx} 无可识别内容）_".replace("{idx}", str(idx)))

        # Dedupe rolling overlap between consecutive images (e.g. slide decks
        # where slide N's bottom repeats at top of slide N+1), then concat
        # naturally — no "图 N" labels, no per-image heading. The reader sees
        # one coherent block of content that picks up where the article ends.
        # Internal headings from each image are demoted to nest under the
        # article's existing hierarchy.
        dedup: list[str] = []
        for i, md in enumerate(per_image_md):
            if not md.strip():
                continue
            demoted = _demote_headings(md, min_level=3)
            if i == 0 or not dedup:
                dedup.append(demoted)
                continue
            prev = dedup[-1]
            ov = _longest_overlap(prev, demoted, min_len=20)
            dedup.append(demoted[ov:] if ov else demoted)

        text = "\n\n".join(dedup).strip()
        # Return as a literal — escape backslashes/backreferences for re.sub
        return text.replace("\\", "\\\\")

    def _summarize(self, content_path: Path, title: str, task_id: int):
        """Run the article/document content through the summarizer.

        Returns (summary_path, Summary) so the caller can surface content+tags
        on the task result (used by the Feishu notifier card)."""
        self.db.update_task_status(task_id, TaskStatus.SUMMARIZING)
        text = content_path.read_text(encoding="utf-8")
        # Strip frontmatter so the LLM sees just the body
        body = _FM_RE.sub("", text, count=1).lstrip()

        summarizer = Summarizer(self.config.summarizer)
        summary = summarizer.summarize_raw_text(body, title=title)

        summary_path = content_path.parent / "summary.md"
        md_parts = [
            f"# {title}",
            "",
            f"- **模型**: {summary.model}",
            f"- **生成时间**: {datetime.now().strftime('%Y-%m-%d %H:%M')}",
            "",
            "---",
            "",
            summary.content,
        ]
        summary_path.write_text("\n".join(md_parts), encoding="utf-8")
        self.log.info(f"[{task_id}] Summary saved: {summary_path}")
        return summary_path, summary

    def _write_metadata(
        self,
        archive_dir: Path,
        video_info: VideoInfo,
        task: Task,
        frontmatter: dict,
        *,
        summary_path: Optional[Path] = None,
        original_file: Optional[Path] = None,
    ) -> None:
        meta_path = archive_dir / "metadata.json"
        files_map = {
            "content_md": str(archive_dir / "content.md"),
        }
        images_dir = archive_dir / "images"
        if images_dir.exists():
            files_map["images_dir"] = str(images_dir)
            files_map["image_count"] = sum(1 for _ in images_dir.iterdir())
        if summary_path is not None:
            files_map["summary_md"] = str(summary_path)
        if original_file is not None and original_file.exists():
            files_map["original"] = str(original_file)

        metadata = {
            "title": video_info.title,
            "author": video_info.author,
            "source_url": frontmatter.get("source_url") or task.url,
            "published_at": frontmatter.get("published_at", ""),
            "saved_at": frontmatter.get("saved_at", ""),
            "tags": frontmatter.get("tags", []) if isinstance(frontmatter.get("tags"), list) else [],
            "platform": task.platform,
            "archived_at": datetime.now().isoformat(),
            "files": files_map,
        }
        meta_path.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.log.info(f"Metadata saved: {meta_path}")

    @staticmethod
    def _parse_options(opts_json: str) -> dict:
        try:
            return json.loads(opts_json or "{}")
        except (json.JSONDecodeError, TypeError):
            return {}
