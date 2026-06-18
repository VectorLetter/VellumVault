"""Send processing results back to Feishu as formatted cards."""

from __future__ import annotations

from ..config import FeishuConfig
from ..utils.logger import get_logger
from .client import FeishuClient


class FeishuNotifier:
    """Sends task results back to Feishu chats."""

    def __init__(self, config: FeishuConfig):
        self.config = config
        self.log = get_logger()
        self.client = FeishuClient(config.app_id, config.app_secret)

    def notify_success(self, chat_id: str, result: dict):
        """Send a success card with summary to Feishu."""
        if not self.config.app_id:
            return

        title = result.get("title", "Untitled")
        author = result.get("author", "")
        duration = result.get("duration", 0) or 0
        summary = result.get("summary", "")
        tags = result.get("tags", [])
        mode = result.get("mode", "下载 → 转录 → 总结")

        # Articles/documents have no duration — only show the clock for videos.
        meta_bits = []
        if author:
            meta_bits.append(f"👤 {author}")
        if duration:
            meta_bits.append(f"⏱️ {duration // 60}:{duration % 60:02d}")
        meta_line = "  ·  ".join(meta_bits)
        tags_str = " ".join(f"#{t}" for t in tags) if tags else ""

        # Download-only mode: simple notification
        if not summary:
            content = (f"{meta_line}\n" if meta_line else "") + f"📋 模式：{mode}"
            card = {
                "config": {"wide_screen_mode": True},
                "header": {
                    "template": "green",
                    "title": {"tag": "plain_text", "content": f"✅ {title}"},
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": content,
                        },
                    },
                ],
            }
            try:
                self.client.send_card(chat_id, card)
                self.log.info(f"Feishu notification sent: {title} ({mode})")
            except Exception as e:
                self.log.warning(f"Failed to send Feishu notification: {e}")
            return

        # Truncate summary for card display
        if len(summary) > 2000:
            summary = summary[:2000] + "\n\n..."

        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "green",
                "title": {"tag": "plain_text", "content": f"✅ {title}"},
            },
            "elements": [
                *([{
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": meta_line},
                }] if meta_line else []),
                {"tag": "hr"},
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": summary,
                    },
                },
            ],
        }

        if tags_str:
            card["elements"].append({"tag": "hr"})
            card["elements"].append({
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"🏷️ {tags_str}",
                },
            })

        try:
            self.client.send_card(chat_id, card)
            self.log.info(f"Feishu notification sent: {title}")
        except Exception as e:
            self.log.warning(f"Failed to send Feishu notification: {e}")

    def notify_failure(self, chat_id: str, url: str, error: str):
        """Send a failure notification to Feishu."""
        if not self.config.app_id:
            return

        card = {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "red",
                "title": {"tag": "plain_text", "content": "❌ 处理失败"},
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": f"**URL:** {url}\n\n**错误:** {error[:500]}",
                    },
                },
            ],
        }

        try:
            self.client.send_card(chat_id, card)
        except Exception as e:
            self.log.warning(f"Failed to send Feishu error notification: {e}")

    def close(self):
        self.client.close()
