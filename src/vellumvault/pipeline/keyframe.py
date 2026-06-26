"""Keyframe extraction + frame-subtitle alignment (图文对照).

Turns a downloaded video into a sequence of `Keyframe`s — the visually
important frames — so the archive can be rendered as an image+text document
(``illustrated.md``) instead of subtitles-only.

Two extraction strategies, mirroring the two kinds of source material:

  - **slides**  PPT / tutorial style: long static stretches punctuated by
                discrete changes. We sample at a low fps, group consecutive
                near-identical frames into "stable runs" via perceptual hash,
                and keep the LAST frame of each run — for slides that build up
                incrementally (bullets appearing one by one) that's the most
                complete frame.
  - **scene**   movie / continuous style: we let ffmpeg's `scene` filter find
                shot boundaries and grab one frame per shot.

``auto`` samples the video and picks slides vs scene from how static it is.
``interval`` is a dumb every-N-seconds fallback.

Frame extraction goes through ffmpeg (already a dependency); perceptual hashing
uses Pillow + imagehash. No OpenCV.
"""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from ..config import KeyframeConfig, VisionConfig
from ..models import Keyframe
from ..utils.logger import get_logger
from . import convert_handler  # for _demote_headings / _longest_overlap (pure helpers)


class KeyframeExtractor:
    def __init__(self, config: KeyframeConfig, vision_config: VisionConfig):
        self.config = config
        self.vision_config = vision_config
        self.log = get_logger()

    # ── Public API ──────────────────────────────────────────────────────────

    def extract(
        self,
        video_path: str,
        archive_dir: Path,
        *,
        mode: str = "auto",
        ocr: Optional[bool] = None,
    ) -> tuple[list[Keyframe], str]:
        """Extract keyframes from ``video_path`` into ``archive_dir/keyframes/``.

        Returns ``(keyframes, resolved_mode)``. ``keyframes`` carry ``index``,
        ``timestamp`` and a relative ``path``; ``subtitle`` is filled later by
        :func:`align_subtitles`. In slides mode each frame is also OCR'd through
        the vision model (unless ``ocr`` is forced off).
        """
        src = Path(video_path)
        if not src.exists():
            raise FileNotFoundError(f"video file not found for keyframes: {video_path}")

        resolved = mode if mode in ("slides", "scene", "interval") else self._detect_mode(src)
        self.log.info(f"Keyframe extraction mode: {resolved} (requested: {mode})")

        kf_dir = archive_dir / "keyframes"
        kf_dir.mkdir(parents=True, exist_ok=True)
        # Clear any stale frames from a previous run so the dir matches the new
        # illustrated.md exactly (no orphans on re-extraction).
        for old in kf_dir.glob("*.jpg"):
            old.unlink()

        with tempfile.TemporaryDirectory(prefix="vv_keyframes_") as tmp:
            tmp_dir = Path(tmp)
            if resolved == "slides":
                picks = self._extract_slides(src, tmp_dir)
            elif resolved == "scene":
                picks = self._extract_scene(src, tmp_dir)
            else:
                picks = self._extract_interval(src, tmp_dir)

            before = len(picks)
            picks = self._thin_picks(picks, self._probe_duration(src))
            if len(picks) != before:
                self.log.info(f"Keyframes thinned: {before} → {len(picks)}")

            keyframes = self._materialize(picks, kf_dir)

        # Classify every frame's type (drives the keep-image rules), and OCR the
        # text-bearing ones. slides → full OCR on all; scene → OCR only the
        # slide-like frames (charts/UI/text embedded in footage). ocr=False skips
        # all vision.
        if ocr is not False and keyframes:
            self._label_frames(keyframes, kf_dir, resolved)

        return keyframes, resolved

    # ── Mode detection ──────────────────────────────────────────────────────

    def _detect_mode(self, src: Path) -> str:
        """Heuristic: sample every 2s, measure how often a frame is near-identical
        to its predecessor. Mostly-static (slide decks) → slides, else scene."""
        with tempfile.TemporaryDirectory(prefix="vv_detect_") as tmp:
            frames = self._sample_fps(src, Path(tmp), fps=0.5, limit=120)
            if len(frames) < 3:
                return "scene"  # too short to tell; scene is the safer default
            hashes = [self._phash(p) for _, p in frames]
            static = sum(
                1 for a, b in zip(hashes, hashes[1:])
                if a is not None and b is not None and (a - b) < self.config.phash_threshold
            )
            ratio = static / max(1, len(hashes) - 1)
            self.log.info(f"Mode detect: static_ratio={ratio:.2f} over {len(hashes)} samples")
            return "slides" if ratio >= 0.5 else "scene"

    # ── Slides ────────────────────────────────────────────────────────────────

    def _extract_slides(self, src: Path, tmp_dir: Path) -> list[tuple[float, Path]]:
        fps = self.config.slides_sample_fps or 1.0
        frames = self._sample_fps(src, tmp_dir, fps=fps)
        if not frames:
            return []

        # Group consecutive near-identical frames into stable runs; keep the
        # last frame of each run (most complete for incremental builds), tagged
        # with the run's START timestamp (when the slide first appeared).
        picks: list[tuple[float, Path]] = []
        kept_hashes: list = []
        run_start_ts = frames[0][0]
        prev_hash = self._phash(frames[0][1])
        last_in_run = frames[0]

        def flush(run_ts: float, frame: tuple[float, Path]):
            h = self._phash(frame[1])
            # cross-run dedupe: skip slides we've effectively already kept
            if h is not None and any(
                kh is not None and (h - kh) < self.config.phash_threshold for kh in kept_hashes
            ):
                return
            picks.append((run_ts, frame[1]))
            kept_hashes.append(h)

        for ts, path in frames[1:]:
            h = self._phash(path)
            changed = (
                prev_hash is None or h is None or (h - prev_hash) >= self.config.phash_threshold
            )
            if changed:
                flush(run_start_ts, last_in_run)
                run_start_ts = ts
            last_in_run = (ts, path)
            prev_hash = h
        flush(run_start_ts, last_in_run)  # final run

        return picks[: self.config.max_frames]

    # ── Scene ───────────────────────────────────────────────────────────────

    def _extract_scene(self, src: Path, tmp_dir: Path) -> list[tuple[float, Path]]:
        timestamps = self._scene_boundaries(src)
        if 0.0 not in timestamps:
            timestamps = [0.0] + timestamps  # always capture the opening shot
        timestamps = timestamps[: self.config.max_frames]

        picks: list[tuple[float, Path]] = []
        kept_hashes: list = []
        for i, ts in enumerate(timestamps):
            out = tmp_dir / f"scene_{i:05d}.jpg"
            if not self._grab_frame(src, ts, out):
                continue
            h = self._phash(out)
            if h is not None and any(
                kh is not None and (h - kh) < self.config.phash_threshold for kh in kept_hashes
            ):
                continue
            picks.append((ts, out))
            kept_hashes.append(h)
        return picks

    def _scene_boundaries(self, src: Path) -> list[float]:
        """Parse ffmpeg `scene` filter showinfo output for shot-boundary times."""
        thr = self.config.scene_threshold
        cmd = [
            "ffmpeg", "-i", str(src),
            "-vf", f"select='gt(scene,{thr})',showinfo",
            "-f", "null", "-",
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        except (subprocess.SubprocessError, OSError) as e:
            self.log.warning(f"scene detection failed ({e}); falling back to interval")
            return []
        times = [float(m) for m in re.findall(r"pts_time:([0-9.]+)", proc.stderr)]
        return sorted(set(times))

    # ── Interval ──────────────────────────────────────────────────────────────

    def _extract_interval(self, src: Path, tmp_dir: Path) -> list[tuple[float, Path]]:
        duration = self._probe_duration(src)
        step = max(1, self.config.interval_seconds)
        times: list[float] = []
        t = 0.0
        while t < duration and len(times) < self.config.max_frames:
            times.append(t)
            t += step
        picks: list[tuple[float, Path]] = []
        for i, ts in enumerate(times):
            out = tmp_dir / f"iv_{i:05d}.jpg"
            if self._grab_frame(src, ts, out):
                picks.append((ts, out))
        return picks

    # ── Keyframe-count control ──────────────────────────────────────────────

    def _thin_picks(
        self, picks: list[tuple[float, Path]], duration: float
    ) -> list[tuple[float, Path]]:
        """Reduce keyframe count to a duration-scaled target.

        1. Drop frames closer than ``min_gap_seconds`` to the previous kept one
           (kills 2-second animation/build splits and cursor flicker).
        2. Cap at ``minutes * frames_per_minute`` (clamped to ``max_frames``):
           while over target, merge the most visually similar *adjacent* pair —
           dropping the earlier frame, keeping the later (more complete for
           incremental builds)."""
        if not picks:
            return picks

        gap = self.config.min_gap_seconds
        if gap and gap > 0:
            kept = [picks[0]]
            for ts, p in picks[1:]:
                if ts - kept[-1][0] >= gap:
                    kept.append((ts, p))
            picks = kept

        target = self.config.max_frames
        fpm = self.config.frames_per_minute
        if fpm and fpm > 0 and duration > 0:
            target = max(1, round(duration / 60.0 * fpm))
        target = min(target, self.config.max_frames)

        if len(picks) > target:
            hashes = [self._phash(p) for _, p in picks]
            while len(picks) > target:
                best_i, best_d = 0, None
                for i in range(len(picks) - 1):
                    a, b = hashes[i], hashes[i + 1]
                    d = (a - b) if (a is not None and b is not None) else 999
                    if best_d is None or d < best_d:
                        best_d, best_i = d, i
                picks.pop(best_i)      # drop earlier, keep the later (more complete)
                hashes.pop(best_i)

        return picks

    # ── ffmpeg helpers ──────────────────────────────────────────────────────

    def _sample_fps(
        self, src: Path, tmp_dir: Path, *, fps: float, limit: int = 0
    ) -> list[tuple[float, Path]]:
        """Dump frames at `fps` frames/sec. Returns [(timestamp_seconds, path)]."""
        pattern = tmp_dir / "f_%05d.jpg"
        cmd = [
            "ffmpeg", "-i", str(src),
            "-vf", f"fps={fps}",
            "-q:v", str(self.config.jpeg_quality),
        ]
        if limit:
            cmd += ["-frames:v", str(limit)]
        cmd += ["-y", str(pattern)]
        try:
            subprocess.run(cmd, capture_output=True, timeout=3600)
        except (subprocess.SubprocessError, OSError) as e:
            self.log.warning(f"frame sampling failed: {e}")
            return []
        out = []
        for p in sorted(tmp_dir.glob("f_*.jpg")):
            n = int(p.stem.split("_")[1])  # 1-based frame number
            out.append(((n - 1) / fps, p))
        return out

    def _grab_frame(self, src: Path, ts: float, out: Path) -> bool:
        """Seek to `ts` seconds and grab a single frame (input seeking = fast)."""
        cmd = [
            "ffmpeg", "-ss", f"{ts:.3f}", "-i", str(src),
            "-frames:v", "1", "-q:v", str(self.config.jpeg_quality),
            "-y", str(out),
        ]
        try:
            subprocess.run(cmd, capture_output=True, timeout=120)
        except (subprocess.SubprocessError, OSError) as e:
            self.log.warning(f"frame grab @ {ts:.1f}s failed: {e}")
            return False
        return out.exists() and out.stat().st_size > 0

    def _probe_duration(self, src: Path) -> float:
        cmd = [
            "ffprobe", "-v", "quiet", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(src),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            return float(proc.stdout.strip())
        except (subprocess.SubprocessError, OSError, ValueError):
            return 0.0

    # ── Hashing / file placement ──────────────────────────────────────────────

    @staticmethod
    def _phash(path: Path):
        try:
            import imagehash
            from PIL import Image
            with Image.open(path) as im:
                return imagehash.phash(im)
        except Exception:
            return None

    @staticmethod
    def _materialize(picks: list[tuple[float, Path]], kf_dir: Path) -> list[Keyframe]:
        """Copy chosen temp frames into the archive's keyframes/ dir with stable,
        time-stamped names, and return Keyframe records (subtitle empty for now)."""
        keyframes: list[Keyframe] = []
        for i, (ts, tmp_path) in enumerate(picks, 1):
            mins, secs = divmod(int(ts), 60)
            name = f"{i:04d}_{mins:02d}{secs:02d}.jpg"
            dest = kf_dir / name
            shutil.copyfile(tmp_path, dest)
            keyframes.append(
                Keyframe(index=i, timestamp=float(ts), path=f"./keyframes/{name}")
            )
        return keyframes

    # ── Vision: per-frame type classification + OCR ──────────────────────────

    def _label_frames(self, keyframes: list[Keyframe], kf_dir: Path, mode: str) -> None:
        """Set kf.frame_type for every frame and OCR the text-bearing ones.

        slides → one combined classify+OCR call per frame.
        scene  → a cheap classify-only call per frame; full OCR only for the
                 slide-like frames (charts / UI / text embedded in footage)."""
        from ..convert import vision
        from ..utils.lm_studio import ensure_lm_studio

        try:
            ensure_lm_studio(self.vision_config.api_base, self.vision_config.model)
        except Exception as e:  # noqa: BLE001 — vision is best-effort
            self.log.warning(f"LM Studio wake for vision failed: {e}")

        prev = ""
        for kf in keyframes:
            data = (kf_dir / Path(kf.path).name).read_bytes()
            if mode == "slides":
                try:
                    ftype, md = vision.classify_and_transcribe(
                        data, vision_config=self.vision_config)
                except Exception as e:  # noqa: BLE001
                    self.log.warning(f"vision classify+OCR failed: {e}")
                    continue
                kf.frame_type = ftype
                md = convert_handler._demote_headings(md, min_level=4)
                ov = convert_handler._longest_overlap(prev, md, min_len=20)
                kf.ocr_text = md[ov:].strip() if ov else md.strip()
                prev = md
            else:
                try:
                    kf.frame_type = vision.classify_frame(
                        data, vision_config=self.vision_config)
                except Exception as e:  # noqa: BLE001
                    self.log.warning(f"vision classify failed: {e}")
                    continue
                if kf.frame_type in vision.SLIDE_LIKE:
                    try:
                        md = vision.transcribe_page(
                            data, prompt=vision.PPT_PROMPT,
                            vision_config=self.vision_config)
                        kf.ocr_text = convert_handler._demote_headings(
                            md, min_level=4).strip()
                    except Exception as e:  # noqa: BLE001
                        self.log.warning(f"vision OCR failed: {e}")


# ── Subtitle alignment ──────────────────────────────────────────────────────

_SRT_TS = re.compile(
    r"(\d{2}):(\d{2}):(\d{2})[,.](\d{3})\s*-->\s*(\d{2}):(\d{2}):(\d{2})[,.](\d{3})"
)


def parse_srt_segments(srt_path: str) -> list[tuple[float, float, str]]:
    """Parse an SRT into [(start_sec, end_sec, text)]. Inverse of
    Transcriber._format_timestamp; tolerant of both ',' and '.' separators."""
    path = Path(srt_path)
    if not path.exists():
        return []
    segments: list[tuple[float, float, str]] = []
    blocks = re.split(r"\n\s*\n", path.read_text(encoding="utf-8").strip())
    for block in blocks:
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if not lines:
            continue
        ts_line = next((ln for ln in lines if "-->" in ln), None)
        if not ts_line:
            continue
        m = _SRT_TS.search(ts_line)
        if not m:
            continue
        h1, m1, s1, ms1, h2, m2, s2, ms2 = (int(x) for x in m.groups())
        start = h1 * 3600 + m1 * 60 + s1 + ms1 / 1000
        end = h2 * 3600 + m2 * 60 + s2 + ms2 / 1000
        text_lines = [ln for ln in lines if "-->" not in ln and not ln.isdigit()]
        text = re.sub(r"<[^>]+>", "", " ".join(text_lines)).strip()
        if text:
            segments.append((start, end, text))
    return segments


def align_subtitles(keyframes: list[Keyframe], srt_path: Optional[str]) -> None:
    """Fill each keyframe's ``subtitle`` with the transcript spoken between this
    frame's timestamp and the next frame's (the last frame runs to the end).

    Mutates ``keyframes`` in place. No-op when there's no SRT.
    """
    if not srt_path:
        return
    segments = parse_srt_segments(srt_path)
    if not segments:
        return
    for i, kf in enumerate(keyframes):
        window_start = kf.timestamp
        window_end = keyframes[i + 1].timestamp if i + 1 < len(keyframes) else float("inf")
        texts = [
            text for (start, end, text) in segments
            if start < window_end and end > window_start  # any overlap with window
        ]
        kf.subtitle = " ".join(texts).strip()
