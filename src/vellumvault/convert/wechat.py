"""WeChat Official Account article → Markdown."""
from __future__ import annotations

import re
import sys
from pathlib import Path

from bs4 import BeautifulSoup, Tag

from .common import Article, http_get, finalize, now_iso

WECHAT_UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
    "MicroMessenger/8.0.49(0x18003137) NetType/WIFI Language/zh_CN"
)
WECHAT_REFERER = "https://mp.weixin.qq.com/"


def _first_match(text: str, *patterns: str) -> str:
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            return m.group(1).strip()
    return ""


def convert(url: str, out_dir: Path, *, uploader=None) -> Path:
    print(f"[info] wechat: fetching {url}")
    html = http_get(url, headers={"User-Agent": WECHAT_UA}).text
    soup = BeautifulSoup(html, "lxml")

    body = soup.select_one("#js_content")
    if body is None:
        raise RuntimeError("Could not find #js_content — URL expired or not a wechat article.")

    art = Article(source_url=url, source_type="wechat", saved_at=now_iso())

    if (t := soup.select_one("#activity-name")):
        art.title = t.get_text(strip=True)
    else:
        art.title = _first_match(html, r'var msg_title\s*=\s*["\']([^"\']+)["\']')

    # nickname = 公众号名（显示用）; user_name = 内部 gh_id
    art.account = _first_match(html, r'var nickname\s*=\s*["\']([^"\']+)["\']')
    # 作者：先取 DOM 里的 #js_name 或 author 文本，再退化到 author_name JS 变量
    if (a := soup.select_one("#js_name")):
        art.author = a.get_text(strip=True)
    else:
        art.author = _first_match(html, r'var author_name\s*=\s*["\']([^"\']+)["\']')

    ts = _first_match(html, r'var ct\s*=\s*["\'](\d+)["\']',
                      r'"publish_time"\s*:\s*"(\d+)"')
    if ts:
        from datetime import datetime, timezone
        try:
            art.published_at = datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
        except (ValueError, OSError):
            pass

    art.description = _first_match(html, r'var msg_desc\s*=\s*["\']([^"\']+)["\']')
    _normalize_headings(body)
    _normalize_videos(body)
    # Some articles ship empty <h2>/<h3> as visual decoration — drop them.
    for h in body.find_all(["h1", "h2", "h3", "h4", "h5", "h6"]):
        if not h.get_text(strip=True):
            h.decompose()
    art.body_html = str(body)

    return finalize(art, out_dir, image_referer=WECHAT_REFERER, uploader=uploader)


# ---------------------------------------------------------------------------
# Heading recovery — wechat editors use inline-styled spans, not <h*> tags.
# Heuristic: a <span>/<section> with bold + font-size >= 18px, sitting alone
# in its block, gets promoted to <h2> or <h3>.
# ---------------------------------------------------------------------------
def _font_size(style: str) -> int:
    m = re.search(r"font-size\s*:\s*(\d+)px", style or "")
    return int(m.group(1)) if m else 0


def _is_bold(style: str) -> bool:
    s = (style or "").lower()
    return "font-weight:bold" in s or "font-weight: bold" in s or "font-weight:700" in s


def _normalize_videos(body) -> None:
    """
    Replace WeChat Channels (视频号) / mpvoice embeds with a visible link.
    The CDN URLs require WeChat session to actually play, but surfacing them
    (rather than dropping the placeholder) lets the user know it's there.
    """
    factory = BeautifulSoup("", "lxml")
    # 视频号
    for v in body.find_all("mp-common-videosnap"):
        url = v.get("data-url") or ""
        nickname = v.get("data-nickname") or v.get("data-username") or "视频号"
        title = v.get("data-title") or "视频"
        p = factory.new_tag("p")
        a = factory.new_tag("a", href=url) if url else factory.new_tag("span")
        a.string = f"[视频号 · {nickname}] {title}"
        p.append(a)
        v.replace_with(p)
    # 微信原生视频
    for v in body.find_all(["mpvideo", "mp-common-mpvideo"]):
        vid = v.get("data-mpvid") or v.get("data-vid") or ""
        link = f"https://mp.weixin.qq.com/mp/readtemplate?t=pages/video_player_tmpl&vid={vid}" if vid else ""
        p = factory.new_tag("p")
        a = factory.new_tag("a", href=link) if link else factory.new_tag("span")
        a.string = "[视频]"
        p.append(a)
        v.replace_with(p)
    # mpvoice 语音
    for v in body.find_all("mpvoice"):
        name = v.get("name") or "语音"
        p = factory.new_tag("p")
        p.string = f"[语音] {name}"
        v.replace_with(p)


def _normalize_headings(body) -> None:
    """Walk body, promote bold+large spans to <h2>/<h3> in place."""
    # Pass 1: collect candidates — bold span/section with non-trivial font.
    candidates = []
    for tag in body.find_all(["span", "section", "strong"]):
        text = tag.get_text(strip=True)
        if not text or len(text) > 60:           # headings are short
            continue
        style = tag.get("style", "")
        size = _font_size(style)
        bold = _is_bold(style) or tag.name == "strong"
        # Bubble size up through ancestor spans (wechat nests style inheritance)
        anc = tag.parent
        while size == 0 and anc and anc.name in ("span", "section"):
            size = _font_size(anc.get("style", ""))
            anc = anc.parent
        if bold and size >= 18:
            candidates.append((tag, size, text))

    if not candidates:
        return

    sizes = sorted({s for _, s, _ in candidates}, reverse=True)
    # Map largest size → h2, second → h3, rest → h4.
    level_of = {sz: ("h2" if i == 0 else "h3" if i == 1 else "h4")
                for i, sz in enumerate(sizes)}

    # Build new tags using the body's owning soup.
    soup = body if isinstance(body, BeautifulSoup) else body.find_parent() or body
    # safer: grab via Tag's `_get_root()` doesn't exist — use BeautifulSoup factory
    factory = BeautifulSoup("", "lxml")

    seen_blocks = set()
    for tag, size, _ in candidates:
        # Walk up to the block container that owns this line.
        block = tag
        while block.parent and block.parent is not body and block.parent.name in (
            "span", "strong", "section",
        ):
            block = block.parent
        if id(block) in seen_blocks or block.parent is None:
            continue
        seen_blocks.add(id(block))
        # Use the BLOCK's full text — the "1." prefix often lives outside the
        # bold span as a sibling text node of the section.
        full_text = block.get_text(strip=True)
        if not full_text or len(full_text) > 80:
            continue
        new = factory.new_tag(level_of[size])
        new.string = full_text
        try:
            block.replace_with(new)
        except (ValueError, AttributeError):
            pass
