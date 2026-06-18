"""
小红书 (Xiaohongshu) → Markdown.

⚠️  Best effort. Xiaohongshu's anti-scraping is aggressive and may serve a
verification page instead of the note. When that happens we surface a clear
error so the caller can fall back (e.g. ask the user to paste the text).

Strategy:
  1. Follow xhslink.com short links to the canonical xiaohongshu.com URL.
  2. Use a desktop browser UA + Referer.
  3. Parse window.__INITIAL_STATE__ JSON embedded in the page.
  4. Download any video as ./video.mp4 + extract audio as ./audio.mp3.
  5. Emit processing markers that ConvertHandler resolves AFTER conversion:
       <!--vv-video-transcribe:audio.mp3-->
            → replaced with ### 视频字幕 / ### 视频内容总结 sections
       <!--vv-ocr-images-->
            → replaced with ## 📷 图片内容 section (one ### per image,
               OCR text deduplicated against previous image)
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .common import Article, DEFAULT_DESKTOP_UA, http_get, finalize, now_iso

XHS_REFERER = "https://www.xiaohongshu.com/"

# Markers that ConvertHandler post-processes after convert.convert() returns.
# Plain-text tokens wrapped in <p> survive markdownify; HTML comments don't.
MARKER_VIDEO_HTML = '<p>[[VV-VIDEO-TRANSCRIBE:audio.mp3]]</p>'
MARKER_OCR_HTML   = '<p>[[VV-OCR-IMAGES]]</p>'
# Same tokens as they appear in the rendered Markdown (for ConvertHandler regex)
MARKER_VIDEO_RE = re.compile(r"\[\[VV-VIDEO-TRANSCRIBE:([^\]]+)\]\]")
MARKER_OCR_RE   = re.compile(r"\[\[VV-OCR-IMAGES\]\]")


def _extract_initial_state(html: str) -> dict | None:
    m = re.search(
        r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*</script>",
        html, re.DOTALL,
    )
    if not m:
        return None
    blob = m.group(1)
    blob = re.sub(r":\s*undefined", ": null", blob)
    try:
        return json.loads(blob)
    except json.JSONDecodeError:
        return None


def _iso(ts: int | None) -> str:
    if not ts:
        return ""
    try:
        if ts > 1e12:
            ts = ts // 1000
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
    except (ValueError, OSError):
        return ""


def _download_via_httpx(mp4_url: str, out_dir: Path) -> Path | None:
    """Direct stream download with xhs referer/UA. Returns video_path or None."""
    video_path = out_dir / "video.mp4"
    try:
        with httpx.Client(
            follow_redirects=True, timeout=180.0,
            headers={"User-Agent": DEFAULT_DESKTOP_UA, "Referer": XHS_REFERER},
        ) as c:
            with c.stream("GET", mp4_url) as r:
                r.raise_for_status()
                with open(video_path, "wb") as f:
                    for chunk in r.iter_bytes(chunk_size=262144):
                        f.write(chunk)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] xhs: direct video download failed: {e}", file=sys.stderr)
        return None
    if not video_path.exists() or video_path.stat().st_size < 1024:
        return None
    return video_path


def _download_via_ytdlp(page_url: str, out_dir: Path) -> Path | None:
    """Fallback: let yt-dlp handle the xhs page. Returns video_path or None.
    Used when xhs API hides masterUrl behind auth — yt-dlp's xhs extractor
    can sometimes still pull the stream."""
    import sys as _sys
    ytdlp = str(Path(_sys.executable).parent / "yt-dlp")
    out_tmpl = str(out_dir / "video.%(ext)s")
    try:
        r = subprocess.run(
            [ytdlp, "-o", out_tmpl, "--no-warnings",
             "--no-playlist", "--merge-output-format", "mp4", page_url],
            capture_output=True, text=True, timeout=600,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[warn] xhs: yt-dlp fallback raised: {e}", file=_sys.stderr)
        return None
    if r.returncode != 0:
        print(f"[warn] xhs: yt-dlp fallback exit {r.returncode}: "
              f"{r.stderr.strip()[:300]}", file=_sys.stderr)
        return None
    # yt-dlp may output video.mp4 / .webm / etc; pick whatever survived
    for cand in out_dir.glob("video.*"):
        if cand.is_file() and cand.stat().st_size > 1024:
            if cand.suffix.lower() != ".mp4":
                # Convert to mp4 for consistency
                target = out_dir / "video.mp4"
                try:
                    subprocess.run(
                        ["ffmpeg", "-i", str(cand), "-c", "copy", "-y", str(target)],
                        capture_output=True, timeout=600, check=True,
                    )
                    cand.unlink(missing_ok=True)
                    return target
                except Exception:
                    return cand
            return cand
    return None


def _extract_audio(video_path: Path, out_dir: Path) -> Path | None:
    audio_path = out_dir / "audio.mp3"
    try:
        subprocess.run(
            ["ffmpeg", "-i", str(video_path), "-vn",
             "-acodec", "libmp3lame", "-q:a", "2", "-y", str(audio_path)],
            capture_output=True, timeout=600, check=True,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[warn] xhs: audio extraction failed: {e}", file=sys.stderr)
        return None
    return audio_path


def _download_video(mp4_url: str, page_url: str, out_dir: Path) -> tuple[Path | None, Path | None]:
    """Try direct stream URL first; if it's empty or fails, fall back to
    yt-dlp on the page URL. Extract audio via ffmpeg.
    Returns (video_path, audio_path) — either can be None on failure."""
    video_path: Path | None = None
    if mp4_url:
        video_path = _download_via_httpx(mp4_url, out_dir)
    if video_path is None:
        print("[info] xhs: trying yt-dlp fallback...", file=sys.stderr)
        video_path = _download_via_ytdlp(page_url, out_dir)
    if video_path is None:
        return None, None
    audio_path = _extract_audio(video_path, out_dir)
    return video_path, audio_path


def convert(url: str, out_dir: Path, *, uploader=None) -> Path:
    print(f"[info] xiaohongshu: fetching {url}")
    r = http_get(url, headers={"Referer": XHS_REFERER})
    html = r.text
    final_url = str(r.url)

    state = _extract_initial_state(html)
    if state is None:
        hint = ""
        if "验证" in html or "verify" in html.lower():
            hint = " (anti-bot wall detected — try opening in a real browser)"
        raise RuntimeError(
            f"Could not parse __INITIAL_STATE__ from xiaohongshu page{hint}."
        )

    note_map = (state.get("note") or {}).get("noteDetailMap") or {}
    if not note_map:
        raise RuntimeError("xiaohongshu: no noteDetailMap (login may be required).")
    _nid, entry = next(iter(note_map.items()))
    note = entry.get("note") or {}

    art = Article(
        source_url=final_url,
        source_type="xiaohongshu",
        saved_at=now_iso(),
        title=note.get("title", "") or note.get("desc", "")[:50],
        author=(note.get("user") or {}).get("nickname", ""),
        account=(note.get("user") or {}).get("nickname", ""),
        published_at=_iso(note.get("time") or note.get("lastUpdateTime")),
        description=note.get("desc", ""),
    )

    # Body order:
    #   desc text  →  video block (if any)  →  image list  →  OCR marker
    parts: list[str] = []
    desc = note.get("desc", "")
    if desc:
        parts.append("<p>" + desc.replace("\n", "<br/>") + "</p>")

    has_video = False
    if note.get("type") == "video":
        video_info = note.get("video") or {}
        h264 = (video_info.get("stream") or {}).get("h264") or []
        mp4 = ""
        if h264:
            mp4 = h264[0].get("masterUrl") or (h264[0].get("backupUrls") or [""])[0]
        duration = (video_info.get("media") or {}).get("duration")

        # Always attempt download: if mp4 is empty, _download_video falls back
        # to yt-dlp on the page URL.
        print(f"[info] xhs: downloading video ({duration}s, mp4_url={'yes' if mp4 else 'no'})...")
        vpath, apath = _download_video(mp4, final_url, out_dir)
        if vpath:
            has_video = True
            label = f"视频 · {duration}s" if duration else "视频"
            parts.append("<h2>视频</h2>")
            parts.append(
                f'<p><video src="./video.mp4" controls width="100%">{label}</video></p>'
            )
            # ConvertHandler will replace this marker with transcript + summary
            if apath:
                parts.append(MARKER_VIDEO_HTML)
        else:
            parts.append(
                f'<p>[视频]（小红书未返回直链且 yt-dlp 抓取失败，'
                f'请在小红书 App 内查看：<a href="{final_url}">原帖</a>）</p>'
            )

    images = note.get("imageList") or []
    if images:
        parts.append("<h2>图片</h2>")
        for im in images:
            iurl = im.get("urlDefault") or im.get("url") or im.get("urlSizeLarge")
            if iurl:
                parts.append(f'<p><img src="{iurl}" /></p>')
        # OCR marker — ConvertHandler scans local image refs in content.md
        # and appends an OCR section
        parts.append(MARKER_OCR_HTML)

    art.body_html = "\n".join(parts) or "<p>(empty note)</p>"
    return finalize(art, out_dir, image_referer=XHS_REFERER, uploader=uploader)
