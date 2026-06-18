"""
知乎 → Markdown

Supports:
  - 专栏文章 zhuanlan.zhihu.com/p/<id>
  - 回答      zhihu.com/question/<qid>/answer/<aid>
  - 想法/文章 zhihu.com/p/<id>

Zhihu embeds full article JSON in a <script id="js-initialData">. We prefer
that over scraping DOM — fewer brittle selectors.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from bs4 import BeautifulSoup

from .common import Article, http_get, finalize, now_iso

ZHIHU_REFERER = "https://www.zhihu.com/"


def _zhihu_headers() -> dict:
    h = {
        "User-Agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": ZHIHU_REFERER,
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Upgrade-Insecure-Requests": "1",
    }
    if (cookie := os.getenv("ZHIHU_COOKIE", "").strip()):
        h["Cookie"] = cookie
    return h


def _extract_initial_data(html: str) -> dict | None:
    soup = BeautifulSoup(html, "lxml")
    tag = soup.find("script", id="js-initialData")
    if not tag or not tag.string:
        return None
    try:
        return json.loads(tag.string)
    except json.JSONDecodeError:
        return None


def _iso(ts: int | str | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat()
    except (ValueError, OSError):
        return ""


def _from_zhuanlan(html: str, url: str, data: dict) -> Article:
    """专栏文章 — initialData.initialState.entities.articles[id]"""
    entities = data.get("initialState", {}).get("entities", {})
    articles = entities.get("articles", {})
    # Pick the first (only) article entity.
    if not articles:
        raise RuntimeError("No articles in zhihu initialData.")
    aid, a = next(iter(articles.items()))

    art = Article(
        source_url=url,
        source_type="zhihu",
        saved_at=now_iso(),
        title=a.get("title", ""),
        author=(a.get("author") or {}).get("name", ""),
        published_at=_iso(a.get("created") or a.get("updated")),
        description=a.get("excerpt", ""),
    )
    art.body_html = a.get("content", "")
    return art


def _from_answer(html: str, url: str, data: dict) -> Article:
    """回答 — entities.answers[aid]"""
    entities = data.get("initialState", {}).get("entities", {})
    answers = entities.get("answers", {})
    if not answers:
        raise RuntimeError("No answers in zhihu initialData.")
    aid, a = next(iter(answers.items()))

    questions = entities.get("questions", {})
    qid = str(a.get("question", {}).get("id", "")) if isinstance(a.get("question"), dict) else ""
    q = questions.get(qid, {}) if qid else {}
    question_title = q.get("title", "")
    author = (a.get("author") or {}).get("name", "")

    art = Article(
        source_url=url,
        source_type="zhihu",
        saved_at=now_iso(),
        title=f"{question_title} - {author}的回答" if question_title else "知乎回答",
        author=author,
        published_at=_iso(a.get("createdTime") or a.get("updatedTime")),
        description=a.get("excerpt", ""),
    )
    art.body_html = a.get("content", "")
    return art


def convert(url: str, out_dir: Path, *, uploader=None) -> Path:
    print(f"[info] zhihu: fetching {url}")
    try:
        html = http_get(url, headers=_zhihu_headers()).text
    except Exception as e:
        raise RuntimeError(
            f"zhihu fetch failed ({e}). Tip: paste a browser cookie into "
            "ZHIHU_COOKIE in .env — Zhihu uses a JS anti-bot challenge."
        ) from None
    data = _extract_initial_data(html)
    if data is None:
        raise RuntimeError(
            "Could not parse js-initialData. Likely hit the anti-bot wall — "
            "set ZHIHU_COOKIE in .env (copy `cookie:` header from your browser)."
        )

    if "/answer/" in url:
        art = _from_answer(html, url, data)
    else:
        art = _from_zhuanlan(html, url, data)

    return finalize(art, out_dir, image_referer=ZHIHU_REFERER, uploader=uploader)
