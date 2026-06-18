"""Poll Feishu for new messages containing video URLs."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Optional

from ..config import FeishuConfig
from ..db import Database
from ..utils.command_parser import parse_instructions
from ..utils.logger import get_logger
from ..utils.url_parser import detect_platform, extract_urls, is_archivable_url
from .client import FeishuClient


# Network errors that should NOT spam WARNING — they're transient (laptop sleep,
# Wi-Fi blip, ISP hiccup). The poller will just retry next cycle.
_TRANSIENT_ERR_HINTS = (
    "UNEXPECTED_EOF_WHILE_READING", "handshake operation timed out",
    "Connection reset", "Connection aborted", "Connection refused",
    "Temporary failure in name resolution", "Network is unreachable",
    "Read timed out", "_ssl.c:", "EOF occurred in violation",
)


def _is_transient(err: Exception) -> bool:
    s = str(err)
    return any(h in s for h in _TRANSIENT_ERR_HINTS)


def _ms_to_seconds(ts) -> str | None:
    """Feishu's /im/v1/messages returns ``create_time`` in MILLISECONDS but its
    ``start_time`` query parameter is interpreted as SECONDS. Storing the raw
    create_time and feeding it back as start_time silently filters the API to
    "anything after year 58353" → always 0 results, no log noise, total silence.

    Normalize to seconds at the boundary so the state file value matches what
    the API expects. Accepts a 13-digit ms string or 10-digit s string and
    always returns a 10-digit second string."""
    if not ts:
        return None
    try:
        n = int(ts)
    except (TypeError, ValueError):
        return None
    # 13-digit value → milliseconds; clip to seconds.
    if n > 10_000_000_000:  # > year 2286 in seconds, so must be ms
        n //= 1000
    return str(n)


# Feishu wraps each message kind in a different body.content schema:
#   text         → {"text": "..."}
#   post         → {"title": "...", "content": [[{tag:text|a, text/href:...}, ...]]}
#   share_chat   → {"chat_id": "..."}
#   share_user   → {"user_id": "..."}
#   interactive  → arbitrary card JSON, may embed URLs anywhere
#   share/link   → ad-hoc fields with "url" / "share_url" / "link"
#
# Rather than write a parser per schema, just stringify body.content and let
# the URL regex hunt for http(s):// anywhere inside. That picks up:
#   - plain text URLs
#   - <a href="..."> in post messages
#   - share/link cards (公众号文章分享卡片 — they embed mp.weixin.qq.com URLs)
#   - any future schema that contains a URL
def _extract_text_and_urls(msg: dict) -> tuple[str, list[str]]:
    """Return (text_for_command_parsing, list_of_urls_found) from a Feishu msg.

    ``text`` is best-effort plain text (for transcribe/summarize hints). For
    non-text messages we just use the raw JSON string — parse_instructions
    only looks for keywords like 仅下载/只转录, which still work."""
    body = msg.get("body") or {}
    raw = body.get("content") or ""
    if not raw:
        return "", []

    text = ""
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            t = parsed.get("text")
            if isinstance(t, str):
                text = t
    except (json.JSONDecodeError, TypeError):
        pass

    # URL hunt over the entire body — robust to schema differences.
    urls = extract_urls(raw)
    return text or raw, urls


class FeishuPoller:
    """Polls Feishu chats for new video URLs and adds them to the task queue."""

    def __init__(self, config: FeishuConfig, db: Database, state_dir: Path):
        self.config = config
        self.db = db
        self.log = get_logger()
        self.client = FeishuClient(config.app_id, config.app_secret)

        # Track last seen message timestamp per chat
        self.state_file = state_dir / "feishu_state.json"
        self._last_timestamps: dict[str, str] = self._load_state()

    def poll(self) -> list[dict]:
        """Poll all configured chats for new messages.

        Returns list of newly created tasks.
        """
        if not self.config.app_id or not self.config.app_secret:
            self.log.debug("Feishu not configured, skipping poll")
            return []

        chat_ids = self.config.chat_ids

        # Auto-discover chats if none configured
        if not chat_ids:
            self.log.info("No chat_ids configured, discovering chats...")
            chats = self.client.list_chats()
            chat_ids = [c["chat_id"] for c in chats]
            if chat_ids:
                self.log.info(f"Found {len(chat_ids)} chat(s)")
            else:
                self.log.warning("No chats found. Send a message to the bot first!")
                return []

        new_tasks = []

        # Poll group chats
        for chat_id in chat_ids:
            tasks = self._poll_chat(chat_id)
            new_tasks.extend(tasks)

        # Poll P2P (direct message) users
        for user_open_id in self.config.p2p_user_ids:
            tasks = self._poll_p2p(user_open_id)
            new_tasks.extend(tasks)

        if new_tasks:
            self.log.info(f"Added {len(new_tasks)} new task(s) from Feishu")

        return new_tasks

    def _poll_chat(self, chat_id: str) -> list[dict]:
        """Poll a single chat for new messages."""
        start_time = _ms_to_seconds(self._last_timestamps.get(chat_id))

        # Skip the last seen message by adding 1 second
        if start_time:
            try:
                start_time = str(int(start_time) + 1)
            except ValueError:
                start_time = None

        try:
            data = self.client.list_messages(
                chat_id=chat_id,
                start_time=start_time,
                page_size=50,
            )
        except Exception as e:
            # "end_time earlier than start_time" means no new messages — not an error
            if "end_time" in str(e) and "start_time" in str(e):
                self.log.debug(f"No new messages in chat {chat_id}")
                return []
            if _is_transient(e):
                self.log.debug(f"Transient poll error (chat {chat_id}): {e}")
            else:
                self.log.warning(f"Failed to poll chat {chat_id}: {e}")
            return []

        items = data.get("items", [])
        if not items:
            return []

        new_tasks = []
        latest_time = start_time

        for msg in items:
            msg_id = msg.get("message_id", "")
            create_time = msg.get("create_time", "")
            msg_type = msg.get("msg_type", "")

            # Track latest timestamp
            if not latest_time or create_time > latest_time:
                latest_time = create_time

            # Process any msg_type that *might* carry a URL — text, post (rich
            # text), share/link cards (公众号文章分享), interactive cards.
            # Skip pure media: image/audio/file/sticker (no URL to be had).
            if msg_type in ("image", "audio", "file", "sticker", "media"):
                continue

            text, urls = _extract_text_and_urls(msg)
            if not urls:
                continue

            options = parse_instructions(text)
            options_json = json.dumps({
                "transcribe": options.transcribe,
                "summarize": options.summarize,
            })

            for url in urls:
                if not is_archivable_url(url):
                    continue

                platform = detect_platform(url)
                task = self.db.add_task(
                    url=url,
                    platform=platform.value,
                    source="feishu",
                    feishu_message_id=msg_id,
                    feishu_chat_id=chat_id,
                    options=options_json,
                )
                if task:
                    new_tasks.append({
                        "task_id": task.id,
                        "url": url,
                        "platform": platform.value,
                        "message_id": msg_id,
                        "chat_id": chat_id,
                    })
                    self.log.info(
                        f"New task from Feishu [{msg_type}]: "
                        f"[{platform.value}] {url} (mode: {options.describe()})"
                    )

        # Update last seen timestamp
        if latest_time:
            self._last_timestamps[chat_id] = latest_time
            self._save_state()

        return new_tasks

    def _poll_p2p(self, user_open_id: str) -> list[dict]:
        """Poll P2P (direct message) conversation with a user."""
        state_key = f"p2p:{user_open_id}"
        start_time = _ms_to_seconds(self._last_timestamps.get(state_key))

        if start_time:
            try:
                start_time = str(int(start_time) + 1)
            except ValueError:
                start_time = None

        try:
            data = self.client.list_p2p_messages(
                user_open_id=user_open_id,
                start_time=start_time,
                page_size=50,
            )
        except Exception as e:
            if "end_time" in str(e) and "start_time" in str(e):
                self.log.debug(f"No new P2P messages from {user_open_id}")
                return []
            if _is_transient(e):
                self.log.debug(f"Transient poll error (P2P {user_open_id}): {e}")
            else:
                self.log.warning(f"Failed to poll P2P {user_open_id}: {e}")
            return []

        items = data.get("items", [])
        if not items:
            return []

        new_tasks = []
        latest_time = start_time

        for msg in items:
            msg_id = msg.get("message_id", "")
            create_time = msg.get("create_time", "")
            msg_type = msg.get("msg_type", "")

            if not latest_time or create_time > latest_time:
                latest_time = create_time

            # Only process messages FROM the user (not from the bot itself)
            sender = msg.get("sender", {})
            if sender.get("sender_type") != "user":
                continue

            if msg_type in ("image", "audio", "file", "sticker", "media"):
                continue

            text, urls = _extract_text_and_urls(msg)
            if not urls:
                continue

            options = parse_instructions(text)
            options_json = json.dumps({
                "transcribe": options.transcribe,
                "summarize": options.summarize,
            })

            # Use the user's open_id as the "chat_id" for replies
            for url in urls:
                if not is_archivable_url(url):
                    continue

                platform = detect_platform(url)
                task = self.db.add_task(
                    url=url,
                    platform=platform.value,
                    source="feishu",
                    feishu_message_id=msg_id,
                    feishu_chat_id=user_open_id,
                    options=options_json,
                )
                if task:
                    new_tasks.append({
                        "task_id": task.id,
                        "url": url,
                        "platform": platform.value,
                        "message_id": msg_id,
                        "chat_id": user_open_id,
                    })
                    self.log.info(
                        f"New task from Feishu P2P [{msg_type}]: "
                        f"[{platform.value}] {url} (mode: {options.describe()})"
                    )

        if latest_time:
            self._last_timestamps[state_key] = latest_time
            self._save_state()

        return new_tasks

    def _load_state(self) -> dict[str, str]:
        if self.state_file.exists():
            return json.loads(self.state_file.read_text())
        return {}

    def _save_state(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(
            json.dumps(self._last_timestamps, indent=2)
        )

    def close(self):
        self.client.close()
