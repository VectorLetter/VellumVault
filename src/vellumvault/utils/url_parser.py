"""URL parsing and platform detection utilities."""

from __future__ import annotations

import re
from ..models import Platform


# URL patterns for platform detection
PLATFORM_PATTERNS = [
    (Platform.YOUTUBE, [
        r"(?:https?://)?(?:www\.)?youtube\.com/watch",
        r"(?:https?://)?(?:www\.)?youtube\.com/shorts",
        r"(?:https?://)?youtu\.be/",
        r"(?:https?://)?(?:www\.)?youtube\.com/live",
    ]),
    (Platform.BILIBILI, [
        r"(?:https?://)?(?:www\.)?bilibili\.com/video/",
        r"(?:https?://)?b23\.tv/",
        r"(?:https?://)?(?:www\.)?bilibili\.com/bangumi/",
    ]),
    (Platform.DOUYIN, [
        r"(?:https?://)?(?:www\.)?douyin\.com/video/",
        r"(?:https?://)?v\.douyin\.com/",
    ]),
    (Platform.TIKTOK, [
        r"(?:https?://)?(?:www\.)?tiktok\.com/@.+/video/",
        r"(?:https?://)?vm\.tiktok\.com/",
    ]),
    (Platform.TWITTER, [
        r"(?:https?://)?(?:www\.)?(?:twitter|x)\.com/.+/status/",
    ]),
    (Platform.WECHAT, [
        r"(?:https?://)?channels\.weixin\.qq\.com",
        r"(?:https?://)?finder\.weixin\.qq\.com",
        r"(?:https?://)?mpvideo\.qpic\.cn",
        r"(?:https?://)?weixin\.qq\.com/sph/",
        r"weixin://finder",
    ]),
    # ── 文档（远端 URL 直接指向文档文件）──
    (Platform.DOCUMENT, [
        r"https?://.*\.(?:pdf|docx|doc)(?:[?#]|$)",
    ]),
    # ── 文章（URL → Markdown）──
    # 故意不做"通用 http(s) 兜底"——OTHER 平台已经由 yt-dlp 兜底；
    # 这里只白名单已经支持的文章站，避免随便一个链接被误识别为文章。
    (Platform.ARTICLE, [
        r"(?:https?://)?mp\.weixin\.qq\.com/s/",
        r"(?:https?://)?(?:www\.)?zhihu\.com/(?:p/|question/|zvideo/|answer/)",
        r"(?:https?://)?(?:www\.)?xiaohongshu\.com/",
        r"(?:https?://)?xhslink\.com/",
        # GitHub repos / pull requests / issues / discussions / docs (web.py
        # falls through to trafilatura which extracts the README sensibly)
        r"(?:https?://)?(?:www\.)?github\.com/[\w.-]+/[\w.-]+(?:/|$)",
        # X Article 直链（跳过 yt-dlp，直接走 ConvertHandler → x.py）
        r"(?:https?://)?(?:www\.)?(?:twitter|x)\.com/.+/article/",
    ]),
]


def detect_platform(url: str) -> Platform:
    """Detect which platform a URL belongs to."""
    for platform, patterns in PLATFORM_PATTERNS:
        for pattern in patterns:
            if re.search(pattern, url, re.IGNORECASE):
                return platform
    return Platform.OTHER


def extract_urls(text: str) -> list[str]:
    """Extract all URLs from a text string."""
    url_pattern = r"https?://[^\s<>\"')\]，。、！？》）】　]+"
    urls = re.findall(url_pattern, text)
    # Clean trailing punctuation
    cleaned = []
    for url in urls:
        url = url.rstrip(".,;:!?")
        if len(url) > 10:  # Filter out tiny fragments
            cleaned.append(url)
    return cleaned


def is_valid_video_url(url: str) -> bool:
    """Back-compat shim. Prefer ``is_archivable_url``."""
    return is_archivable_url(url)


def is_archivable_url(url: str) -> bool:
    """Whether a URL is worth queueing as a Vault task.

    Accepts:
      - any URL whose platform is recognized (video sites, article sites,
        document files, twitter/X) — these route through a known pipeline.
      - generic http(s) URLs ≥ 15 chars — yt-dlp's OTHER fallback may handle
        them; if not, the task fails fast with a clear error.

    Rejects:
      - non-http(s) schemes
      - obviously tiny fragments
    """
    if not url.startswith(("http://", "https://")):
        return False
    if len(url) < 15:
        return False
    return True
