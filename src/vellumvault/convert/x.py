"""
X (Twitter) → Markdown.

Uses the public fxtwitter.com JSON API — no auth required, no scraping. It
takes a tweet ID and returns clean structured JSON including media URLs.

Supports:
  twitter.com/<user>/status/<id>
  x.com/<user>/status/<id>
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import sys
from typing import Optional

import httpx

from .common import (
    Article, DEFAULT_DESKTOP_UA, _img_ext, finalize, host_image, http_get, now_iso,
)
from .uploaders import ImageUploader


def _localize_md_images(md: str, *, out_dir, uploader: Optional[ImageUploader] = None,
                        referer: str | None = None) -> str:
    """Scan markdown for ![](http...) and rewrite to local (or hosted) URLs.

    Same end result as finalize()'s process_images() but operates on Markdown
    text directly (used when we build body_md instead of body_html — e.g. when
    we have structured source data like Draft.js)."""
    pattern = re.compile(r"!\[([^\]]*)\]\((https?://[^)\s]+)\)")
    headers = {"User-Agent": DEFAULT_DESKTOP_UA}
    if referer:
        headers["Referer"] = referer

    cache: dict[str, str] = {}  # url → new_url, dedupe identical images

    with httpx.Client(timeout=30.0, follow_redirects=True, headers=headers) as client:
        def repl(m: "re.Match") -> str:
            alt, url = m.group(1), m.group(2)
            if url in cache:
                return f"![{alt}]({cache[url]})"
            try:
                r = client.get(url)
                r.raise_for_status()
                data = r.content
            except Exception as e:
                print(f"[warn] x: image download failed: {url[:80]} ({e})", file=sys.stderr)
                return m.group(0)
            ext = _img_ext(url)
            new_url = host_image(data, ext=ext, out_dir=out_dir, uploader=uploader)
            cache[url] = new_url
            return f"![{alt}]({new_url})"

        return pattern.sub(repl, md)


def _tweet_id(url: str) -> str:
    m = re.search(r"(?:status|article)/(\d+)", url)
    if not m:
        raise RuntimeError(f"Could not extract tweet/article id from URL: {url}")
    return m.group(1)


def _is_direct_article_url(url: str) -> bool:
    return bool(re.search(r"/article/\d+", url))


def _from_vxtwitter(tid: str) -> dict:
    """Hit vxtwitter and return data shaped like fxtwitter's tweet dict."""
    vx = http_get(f"https://api.vxtwitter.com/Twitter/status/{tid}").json()
    photos = [{"url": u} for u in (vx.get("mediaURLs") or [])]
    t = {
        "url": vx.get("tweetURL") or f"https://x.com/i/web/status/{tid}",
        "text": vx.get("text", ""),
        "author": {
            "name": vx.get("user_name", ""),
            "screen_name": vx.get("user_screen_name", ""),
        },
        "media": {"photos": photos} if photos else None,
    }
    if (epoch := vx.get("date_epoch")):
        t["created_timestamp"] = epoch
    return t


def _fetch_tweet(tid: str) -> dict:
    """fxtwitter first (richer metadata); vxtwitter on failure or empty content."""
    fx_url = f"https://api.fxtwitter.com/status/{tid}"
    print(f"[info] x: fetching {fx_url}")
    try:
        fx = http_get(fx_url).json()
        if fx.get("code") != 200 or "tweet" not in fx:
            raise RuntimeError(f"fxtwitter: {fx.get('message') or fx}")
        t = fx["tweet"]
    except Exception as e:
        print(f"[warn] fxtwitter failed ({e}) — falling back to vxtwitter")
        return _from_vxtwitter(tid)

    has_content = (t.get("text") or "").strip() or t.get("media")
    if not has_content:
        try:
            vx_t = _from_vxtwitter(tid)
            if vx_t.get("text") or vx_t.get("media"):
                t["text"] = t.get("text") or vx_t["text"]
                if vx_t.get("media"):
                    t["media"] = vx_t["media"]
                print("[info] x: enriched with vxtwitter")
        except Exception as e:
            print(f"[warn] vxtwitter fallback failed: {e}")
    return t


def _placeholder_text(t: dict) -> bool:
    """The 'tweet text' is just a URL — e.g. when the user posts a bare link
    to their own X Article. We should treat this as no real content and pull
    metadata from elsewhere (Article preview / linked URL OG tags)."""
    text = (t.get("text") or "").strip()
    if not text:
        return True
    # Single URL or a t.co shortlink is "no text"
    if re.fullmatch(r"https?://\S+", text):
        return True
    return False


def convert(url: str, out_dir: Path, *, uploader=None) -> Path:
    tid = _tweet_id(url)
    t = _fetch_tweet(tid)
    author = t.get("author") or {}
    name = author.get("name", "")
    screen = author.get("screen_name", "")
    handle = f"@{screen}" if screen else ""

    # ── X Article path: fxtwitter returns a `tweet.article` block with
    # title + preview_text + cover_image. The full article body lives in an
    # X SPA that requires JS to render, so we save the structured preview
    # plus an explicit "open in X" link for users to read the full piece.
    article_meta = t.get("article") or {}
    tweet_text = (t.get("text") or "").strip()
    is_article_tweet = bool(article_meta) or "/i/article/" in tweet_text

    if is_article_tweet:
        a_id = article_meta.get("id") or _extract_article_id(tweet_text)
        a_title = (article_meta.get("title") or "").strip() or f"X Article {a_id or tid}"
        a_preview = (article_meta.get("preview_text") or "").strip()
        article_url = f"https://x.com/i/article/{a_id}" if a_id else url

        art = Article(
            source_url=article_url,
            source_type="x-article",
            saved_at=now_iso(),
            author=f"{name} ({handle})".strip() if name or handle else "",
            account=handle,
            title=a_title[:140],
            description=a_preview,
        )
        if (created := article_meta.get("created_at")) or (ts := t.get("created_timestamp")):
            try:
                if created:
                    art.published_at = created
                else:
                    art.published_at = datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
            except (ValueError, OSError):
                pass

        # ── Render the FULL article body ─────────────────────────────────
        # fxtwitter actually returns the full Draft.js contentState at
        # `article.content` (blocks + entityMap), plus a media_entities list.
        # Render directly to Markdown so finalize() skips its HTML→MD path
        # (we set body_md, not body_html).
        body_md_parts: list[str] = []
        cover_url = _article_cover_url(article_meta)
        if cover_url:
            body_md_parts.append(f"![cover]({cover_url})")

        content = article_meta.get("content") or {}
        media_entities = article_meta.get("media_entities") or []
        if content.get("blocks"):
            body_md_parts.append(
                _article_content_to_md(content, media_entities)
            )
        elif a_preview:
            # Fallback when content is empty (older API responses)
            body_md_parts.append(a_preview)

        body_md_parts.append(f"📖 [在 X 中阅读完整文章 →]({article_url})")
        if tweet_text and not _placeholder_text(t):
            body_md_parts.append(f"*原推文：*{tweet_text}")

        body_md = "\n\n".join(body_md_parts)
        # Download all remote images to local images/ (so the archive is
        # self-contained, just like wechat/zhihu paths).
        body_md = _localize_md_images(
            body_md, out_dir=out_dir, uploader=uploader, referer="https://x.com/",
        )
        # Count images for the [done] report
        art.images = [{"original": "(x article)", "hosted": "(see body)"}] * len(
            re.findall(r"!\[[^\]]*\]\(", body_md)
        )
        art.body_md = body_md
        return finalize(art, out_dir, uploader=uploader)

    # ── Regular tweet path ──
    tweet_text = (t.get("text") or "").strip()
    art = Article(
        source_url=t.get("url") or url,
        source_type="x",
        saved_at=now_iso(),
        author=f"{name} ({handle})".strip(),
        account=handle,
        title=tweet_text[:80].replace("\n", " ") or f"Tweet {tid}",
        description=tweet_text,
    )
    if (ts := t.get("created_timestamp")):
        try:
            art.published_at = datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
        except (ValueError, OSError):
            pass

    # Build body: text → embedded videos (downloaded + transcribe marker) → photos
    body_parts: list[str] = []
    if tweet_text:
        body_parts.append(f"<p>{tweet_text.replace(chr(10), '<br/>')}</p>")

    media = t.get("media") or {}
    videos = media.get("videos") or []
    # X provides multiple bitrates for each video; fxtwitter picks the best
    # as media.videos[].url. Download the first one to ./video.mp4.
    if videos:
        vurl = videos[0].get("url") or ""
        if vurl:
            print(f"[info] x: downloading video from tweet...")
            vpath, apath = _download_tweet_video(vurl, out_dir)
            if vpath:
                body_parts.append("<h2>视频</h2>")
                body_parts.append(
                    f'<p><video src="./video.mp4" controls width="100%">video.mp4</video></p>'
                )
                if apath:
                    # ConvertHandler will replace this marker with transcript +
                    # AI summary blocks — same machinery as xiaohongshu.py uses.
                    body_parts.append('<p>[[VV-VIDEO-TRANSCRIBE:audio.mp3]]</p>')
            else:
                body_parts.append(
                    f'<p><a href="{vurl}">[视频（下载失败）]</a></p>'
                )

    photos = media.get("photos") or []
    if photos:
        body_parts.append("<h2>图片</h2>")
        for p in photos:
            if (purl := p.get("url")):
                body_parts.append(f'<p><img src="{purl}" /></p>')

    # Capture any referenced/quoted content at the bottom: quoted tweet,
    # X Article card, or external URL from a Twitter card. Tweets that just
    # link to a long-form Article (very common) carry the real content here.
    ref_link, ref_label = _extract_referenced_link(t)
    if ref_link:
        body_parts.append(
            f'<hr/><p>🔗 引用：<a href="{ref_link}">{ref_label}</a></p>'
        )

    art.body_html = "\n".join(body_parts) or "<p>(empty tweet)</p>"
    return finalize(art, out_dir, image_referer="https://x.com/", uploader=uploader)


def _extract_referenced_link(t: dict) -> tuple[str, str]:
    """Inspect a fxtwitter tweet dict for any external link the user attached
    that we'd otherwise drop. Returns ``(url, display_text)`` — both empty
    when nothing meaningful is found.

    Priority:
      1. ``tweet.quote.article`` — quoted X Article (use real title)
      2. ``tweet.quote.url``     — any quoted tweet
      3. ``tweet.twitter_card`` URL if it's a dict with a `url` field
      4. URL entities from raw_text.facets (external URLs only)
    """
    # Quoted tweet, possibly with embedded article metadata
    quote = t.get("quote") or {}
    q_article = quote.get("article") or {}
    if q_article.get("id"):
        title = (q_article.get("title") or "").strip() or "引用文章"
        return f"https://x.com/i/article/{q_article['id']}", title
    if quote.get("url"):
        # Try to use the quoted tweet's first non-empty text as label
        q_text = (quote.get("text") or "").strip()
        q_raw = (quote.get("raw_text") or {}).get("text", "").strip()
        label = (q_text or q_raw or quote["url"])[:60]
        # If label is just a t.co URL, prefer a generic indicator
        if label.startswith("https://t.co/") or label == quote["url"]:
            label = "引用推文"
        return quote["url"], label

    # twitter_card sometimes carries a structured object with a destination URL
    card = t.get("twitter_card")
    if isinstance(card, dict):
        card_url = card.get("url") or card.get("expanded_url") or ""
        if card_url:
            return card_url, (card.get("title") or card_url)[:60]

    # External URL facets from raw_text (skip media facets — those are images
    # already rendered above)
    raw = t.get("raw_text") or {}
    for facet in raw.get("facets") or []:
        if facet.get("type") in ("media", "image", "video"):
            continue
        url = facet.get("replacement") or facet.get("original")
        if url and not url.startswith("https://x.com/") and not url.startswith("https://twitter.com/"):
            return url, (facet.get("display") or url)[:60]

    return "", ""


def _download_tweet_video(video_url: str, out_dir: Path) -> tuple[Path | None, Path | None]:
    """Stream-download a video URL (from fxtwitter media.videos[].url) and
    extract audio. Returns (video_path, audio_path) — either can be None."""
    import subprocess
    video_path = out_dir / "video.mp4"
    audio_path = out_dir / "audio.mp3"

    headers = {
        "User-Agent": DEFAULT_DESKTOP_UA,
        "Referer": "https://x.com/",
    }
    try:
        with httpx.Client(follow_redirects=True, timeout=300.0, headers=headers) as c:
            with c.stream("GET", video_url) as r:
                r.raise_for_status()
                with open(video_path, "wb") as f:
                    for chunk in r.iter_bytes(chunk_size=262144):
                        f.write(chunk)
    except Exception as e:  # noqa: BLE001
        print(f"[warn] x: video download failed: {e}", file=sys.stderr)
        return None, None
    if not video_path.exists() or video_path.stat().st_size < 1024:
        return None, None
    try:
        subprocess.run(
            ["ffmpeg", "-i", str(video_path), "-vn",
             "-acodec", "libmp3lame", "-q:a", "2", "-y", str(audio_path)],
            capture_output=True, timeout=600, check=True,
        )
    except Exception as e:  # noqa: BLE001
        print(f"[warn] x: audio extraction failed: {e}", file=sys.stderr)
        return video_path, None
    return video_path, audio_path


def _extract_article_id(text: str) -> str | None:
    m = re.search(r"/i/article/(\d+)", text)
    return m.group(1) if m else None


def _article_cover_url(article_meta: dict) -> str | None:
    """fxtwitter article.cover_media has a media_id we can use to build
    an image URL. The most reliable image we have is the high-res one
    embedded in the metadata structure, if any."""
    cover = article_meta.get("cover_media") or {}
    media_info = cover.get("media_info") or {}
    for key in ("original_img_url", "img_url", "url"):
        if cover.get(key):
            return cover[key]
        if media_info.get(key):
            return media_info[key]
    if (mid := cover.get("media_id")):
        return f"https://pbs.twimg.com/media/{mid}?format=jpg&name=large"
    return None


# ── X Article body renderer ────────────────────────────────────────────────
# X Articles are stored in Draft.js content state. fxtwitter exposes this
# verbatim at `article.content`. We render the blocks into Markdown.
#
# Block types we handle:
#   unstyled              → paragraph
#   header-one/two/three  → # / ## / ###
#   header-four/five/six  → #### / ##### / ######
#   unordered-list-item   → -
#   ordered-list-item     → 1.
#   blockquote            → >
#   code-block            → ```
#   atomic                → image (resolved via entityMap + media_entities)
#
# Inline styles handled: BOLD, ITALIC, CODE, UNDERLINE.
# Entity ranges handled: LINK (→ [text](url)), MEDIA/IMAGE (→ image after block).


def _resolve_media_url(media_id: str, media_entities: list) -> str | None:
    if not media_id:
        return None
    for me in media_entities:
        if me.get("media_id") == media_id or me.get("id") == media_id:
            info = me.get("media_info") or {}
            for key in ("original_img_url", "url", "img_url", "preview_image_url"):
                if info.get(key):
                    return info[key]
                if me.get(key):
                    return me[key]
    return None


def _normalize_entity_map(em) -> dict:
    """fxtwitter returns entityMap as ``[{key, value}, ...]`` (not as a
    standard Draft.js {key: value} dict). Normalise either shape into a
    flat ``{key: value}`` lookup."""
    if isinstance(em, dict):
        return em
    out: dict = {}
    if isinstance(em, list):
        for item in em:
            if isinstance(item, dict) and "key" in item:
                out[str(item["key"])] = item.get("value") or {}
    return out


def _apply_inline(text: str, inline_styles: list, entity_ranges: list,
                  entity_map: dict) -> str:
    """Apply inline styles + LINK entities to a single block of text.
    Operates on character positions so we sort marks by offset and wrap."""
    if not inline_styles and not entity_ranges:
        return text

    # Build a list of (start, end, open, close) edits, then apply in reverse
    edits: list[tuple[int, int, str, str]] = []
    style_wrap = {
        "BOLD":      ("**", "**"),
        "ITALIC":    ("*",  "*"),
        "CODE":      ("`",  "`"),
        "UNDERLINE": ("__", "__"),
    }
    for st in inline_styles or []:
        style = st.get("style")
        wrap = style_wrap.get(style)
        if not wrap:
            continue
        s = st.get("offset", 0)
        e = s + st.get("length", 0)
        edits.append((s, e, wrap[0], wrap[1]))

    for er in entity_ranges or []:
        key = str(er.get("key"))
        ent = (entity_map or {}).get(key) or {}
        if ent.get("type") != "LINK":
            continue
        url = (ent.get("data") or {}).get("url") or ""
        if not url:
            continue
        s = er.get("offset", 0)
        e = s + er.get("length", 0)
        edits.append((s, e, "[", f"]({url})"))

    # Apply edits from rightmost to leftmost to keep offsets valid
    edits.sort(key=lambda x: (x[0], -x[1]))
    out = text
    for s, e, opn, cls in reversed(edits):
        out = out[:s] + opn + out[s:e] + cls + out[e:]
    return out


def _article_content_to_md(content: dict, media_entities: list) -> str:
    """Render a Draft.js contentState (blocks + entityMap) into Markdown."""
    blocks = content.get("blocks") or []
    entity_map = _normalize_entity_map(content.get("entityMap"))

    out_lines: list[str] = []
    ol_index = 0
    prev_type = None
    in_code_block = False

    for block in blocks:
        btype = block.get("type", "unstyled")
        text = block.get("text", "")
        inline = block.get("inlineStyleRanges") or []
        eranges = block.get("entityRanges") or []

        # Close an open code-block fence when we leave code-block run
        if in_code_block and btype != "code-block":
            out_lines.append("```")
            in_code_block = False

        # Maintain ordered-list-item counter
        if btype == "ordered-list-item":
            if prev_type != "ordered-list-item":
                ol_index = 0
            ol_index += 1
        else:
            ol_index = 0

        rendered = _apply_inline(text, inline, eranges, entity_map)

        if btype == "header-one":
            out_lines.append(f"# {rendered}")
        elif btype == "header-two":
            out_lines.append(f"## {rendered}")
        elif btype == "header-three":
            out_lines.append(f"### {rendered}")
        elif btype == "header-four":
            out_lines.append(f"#### {rendered}")
        elif btype == "header-five":
            out_lines.append(f"##### {rendered}")
        elif btype == "header-six":
            out_lines.append(f"###### {rendered}")
        elif btype == "unordered-list-item":
            out_lines.append(f"- {rendered}")
        elif btype == "ordered-list-item":
            out_lines.append(f"{ol_index}. {rendered}")
        elif btype == "blockquote":
            out_lines.append(f"> {rendered}")
        elif btype == "code-block":
            if not in_code_block:
                out_lines.append("```")
                in_code_block = True
            out_lines.append(rendered)
        elif btype == "atomic":
            # Atomic blocks reference media via entityRanges → entityMap
            for er in eranges:
                ent = entity_map.get(str(er.get("key"))) or {}
                etype = ent.get("type")
                data = ent.get("data") or {}
                if etype in ("MEDIA", "IMAGE"):
                    # MEDIA entity: data.mediaItems[].mediaId → media_entities[].original_img_url
                    media_items = data.get("mediaItems") or []
                    for mi in media_items:
                        mid = mi.get("mediaId") or mi.get("media_id")
                        url = _resolve_media_url(mid, media_entities)
                        if url:
                            out_lines.append(f"![]({url})")
                    # Some payloads put mediaId directly on data
                    if not media_items:
                        mid = data.get("mediaId") or data.get("media_id")
                        url = _resolve_media_url(mid, media_entities) if mid else None
                        if url:
                            out_lines.append(f"![]({url})")
        else:
            # unstyled / unknown → paragraph
            if rendered.strip():
                out_lines.append(rendered)
            else:
                out_lines.append("")  # blank line preserves spacing

        # Close code-block fence if next block is not code-block
        # (peek by checking after the loop is simpler — do post-pass)
        prev_type = btype

    # Close trailing code-block fence if the article ended inside one
    if in_code_block:
        out_lines.append("```")

    md = "\n\n".join(line for line in out_lines if line is not None)
    md = re.sub(r"\n{3,}", "\n\n", md).strip()
    return md
