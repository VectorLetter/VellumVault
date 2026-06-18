"""WeChat Video Channel (视频号) downloader.

Strategy: call the public API at sph.litao.workers.dev which parses sph short
links and returns CDN video URLs (no proxy, no browser, no login needed).

If the API is unreachable or the URL is unsupported, raises WeChatNeedsManual
so the task is parked as AWAITING_MANUAL — the user can then handle it via a
local tool like ltaoo/wx_channels_download.

See: https://github.com/ltaoo/wx_channels_download
"""

from __future__ import annotations

import json
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from ..models import VideoInfo
from ..utils.logger import get_logger

API_URL = "https://sph.litao.workers.dev/api/fetch_video_profile"
API_TIMEOUT = 10  # seconds per attempt
CDN_REFERER = "https://channels.weixin.qq.com/"
CDN_ORIGIN = "https://channels.weixin.qq.com"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Common local HTTP-proxy ports for tools the user might run on macOS.
# Probed in order; the first one that's listening is used as a fallback when direct connect fails.
LOCAL_PROXY_CANDIDATES = [
    "http://127.0.0.1:1082",   # Shadowrocket
    "http://127.0.0.1:7890",   # ClashX / Mihomo
    "http://127.0.0.1:6152",   # Surge
    "http://127.0.0.1:10809",  # V2RayN
]


def _detect_local_proxy() -> Optional[str]:
    """Return the first listening local HTTP proxy URL, or None."""
    import socket
    for url in LOCAL_PROXY_CANDIDATES:
        # Parse port from URL
        try:
            port = int(url.rsplit(":", 1)[1])
        except ValueError:
            continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.3)
            try:
                s.connect(("127.0.0.1", port))
                return url
            except (OSError, socket.timeout):
                continue
    return None


class WeChatNeedsManual(Exception):
    """Raised when auto fetch fails — task is parked as AWAITING_MANUAL."""
    pass


class WeChatDownloader:

    def __init__(self, output_dir: Path, proxy: str = ""):
        self.output_dir = output_dir
        self.proxy = proxy or ""
        self.log = get_logger()

    def download(self, url: str, task_id: int,
                 feishu_chat_id: str = None,
                 feishu_config=None,
                 manual_only: bool = False) -> VideoInfo:
        if manual_only:
            # Manual mode is currently a no-op — the API is the only auto path,
            # and there's no local manual workflow yet. Surface this clearly.
            raise WeChatNeedsManual(
                "尚未实现本地手动模式。请使用外部工具（如 wx_channels_download）下载后，"
                "再以本地文件形式提交任务。"
            )

        self.log.info(f"[{task_id}] 视频号：调用 sph 解析 API...")
        profile = self._fetch_profile(url, task_id)
        feed = profile.get("feedInfo") or {}

        video_url = self._pick_video_url(feed)
        if not video_url:
            raise WeChatNeedsManual(
                f"API 返回结果未包含视频地址。可能此链接不是公开视频，"
                f"或 sph.litao.workers.dev 服务异常。"
            )

        self.log.info(f"[{task_id}] ✅ API 已返回视频地址 ({self._pick_quality(feed)})")
        return self._download_and_pack(video_url, feed, profile.get("authorInfo") or {}, task_id)

    # ── API call ──

    def _fetch_profile(self, url: str, task_id: int) -> dict:
        """Call the sph parsing API. Strategy:
        1. Try direct connect (most networks just work).
        2. If that fails AND a local HTTP proxy is detected (Shadowrocket/Clash/etc.),
           retry through it. sph.litao.workers.dev is a Cloudflare Worker — in mainland
           China, direct TLS handshake is unstable; an off-shore proxy usually fixes it.
        """
        payload = json.dumps({"url": url})

        # Attempt 1: direct
        body, err_direct = self._curl_api(payload, proxy=None)
        if body is not None:
            return self._parse_api_response(body)

        # Attempt 2: through local proxy if available
        proxy = _detect_local_proxy()
        if proxy:
            self.log.info(f"[{task_id}] 直连失败，尝试本地代理 {proxy} ...")
            body, err_proxy = self._curl_api(payload, proxy=proxy)
            if body is not None:
                return self._parse_api_response(body)
            raise WeChatNeedsManual(
                f"sph 解析 API 直连和代理均失败。直连: {err_direct} | 代理 {proxy}: {err_proxy}"
            )

        raise WeChatNeedsManual(
            f"sph 解析 API 不可达，且未检测到本地代理。请打开 Shadowrocket/Clash 等代理工具后重试。详情: {err_direct}"
        )

    @staticmethod
    def _curl_api(payload: str, proxy: Optional[str]) -> tuple[Optional[str], str]:
        """Run one curl POST attempt. Returns (body, "") on success, (None, err) on failure."""
        cmd = [
            "curl", "-fsS", "-4",
            "--max-time", str(API_TIMEOUT),
            "--retry", "2", "--retry-delay", "1", "--retry-all-errors",
            "-X", "POST", API_URL,
            "-H", "Content-Type: application/json",
            "-H", "Accept: application/json",
            "-H", f"User-Agent: {UA}",
            "--data-binary", payload,
        ]
        if proxy:
            cmd[1:1] = ["-x", proxy]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=API_TIMEOUT * 3 + 10,
            )
        except subprocess.TimeoutExpired as e:
            return None, f"timeout: {e}"
        if result.returncode != 0:
            return None, f"curl exit {result.returncode}: {result.stderr.strip()[:200]}"
        return result.stdout, ""

    @staticmethod
    def _parse_api_response(body: str) -> dict:
        try:
            data = json.loads(body)
        except json.JSONDecodeError as e:
            raise WeChatNeedsManual(f"sph 解析 API 返回非 JSON: {body[:200]}") from e
        if data.get("errCode") not in (0, None):
            raise WeChatNeedsManual(
                f"sph 解析 API 返回错误 errCode={data.get('errCode')} "
                f"errMsg={data.get('errMsg')}"
            )
        return data.get("data") or {}

    @staticmethod
    def _pick_video_url(feed: dict) -> Optional[str]:
        # Prefer H265 (smaller for same quality), then H264, then default
        for key in ("h265VideoInfo", "h264VideoInfo"):
            info = feed.get(key) or {}
            if info.get("videoUrl"):
                return info["videoUrl"]
        return feed.get("videoUrl")

    @staticmethod
    def _pick_quality(feed: dict) -> str:
        if (feed.get("h265VideoInfo") or {}).get("videoUrl"):
            return "H265"
        if (feed.get("h264VideoInfo") or {}).get("videoUrl"):
            return "H264"
        return "default"

    # ── Download ──

    def _download_and_pack(self, video_url: str, feed: dict,
                           author: dict, task_id: int) -> VideoInfo:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        out_path = self.output_dir / "video.mp4"

        self.log.info(f"[{task_id}] 下载视频 (带 Referer)...")
        result = subprocess.run(
            ["curl", "-fL", "-o", str(out_path),
             "--user-agent", UA,
             "--referer", CDN_REFERER,
             "-H", f"Origin: {CDN_ORIGIN}",
             "--max-time", "3600", video_url],
            capture_output=True, timeout=3600,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"curl 下载失败 (exit {result.returncode}): "
                f"{result.stderr.decode(errors='replace')[:300]}"
            )

        size = out_path.stat().st_size if out_path.exists() else 0
        if size < 100 * 1024:
            head = b""
            try:
                head = out_path.read_bytes()[:200]
            except Exception:
                pass
            raise RuntimeError(
                f"下载失败：文件过小 ({size} bytes)。CDN URL 可能已过期。"
                f"前 200 字节: {head!r}"
            )
        self.log.info(f"[{task_id}] 视频下载完成: {size / 1024 / 1024:.1f} MB")

        # Save cover
        thumbnail_path: Optional[str] = None
        cover_url = feed.get("coverUrl")
        if cover_url:
            cover_path = self.output_dir / "cover.jpg"
            try:
                subprocess.run(
                    ["curl", "-fL", "-o", str(cover_path),
                     "--user-agent", UA, "--referer", CDN_REFERER,
                     "--max-time", "60", cover_url],
                    capture_output=True, timeout=120, check=False,
                )
                if cover_path.exists() and cover_path.stat().st_size > 1024:
                    thumbnail_path = str(cover_path)
            except Exception as e:
                self.log.warning(f"[{task_id}] 封面下载失败 (忽略): {e}")

        # Extract audio
        audio_path = self.output_dir / "audio.mp3"
        subprocess.run(
            ["ffmpeg", "-i", str(out_path), "-vn", "-acodec", "libmp3lame",
             "-q:a", "2", "-y", str(audio_path)],
            capture_output=True, timeout=600,
        )

        # Probe duration
        duration = 0
        try:
            probe = subprocess.run(
                ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", str(out_path)],
                capture_output=True, text=True, timeout=30,
            )
            duration = int(float(probe.stdout.strip()))
        except Exception:
            pass

        # Metadata from API
        description = (feed.get("description") or "").strip()
        title = description.split("\n", 1)[0][:80] if description else "视频号视频"
        upload_date = ""
        ts = feed.get("createtime")
        if isinstance(ts, (int, float)) and ts > 0:
            upload_date = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d")

        return VideoInfo(
            task_id=task_id,
            title=title,
            description=description,
            author=author.get("nickname") or "微信视频号",
            duration=duration,
            upload_date=upload_date,
            thumbnail_url=cover_url or "",
            video_path=str(out_path),
            audio_path=str(audio_path) if audio_path.exists() else None,
            thumbnail_path=thumbnail_path,
        )


def is_wechat_channel_url(url: str) -> bool:
    patterns = [
        r"channels\.weixin\.qq\.com",
        r"finder\.weixin\.qq\.com",
        r"mpvideo\.qpic\.cn",
        r"weixin\.qq\.com/sph/",
        r"weixin://finder",
    ]
    return any(re.search(p, url, re.IGNORECASE) for p in patterns)
