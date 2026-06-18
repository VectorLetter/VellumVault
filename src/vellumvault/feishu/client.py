"""Feishu (Lark) API client for bot messaging."""

from __future__ import annotations

import time
from typing import Optional

import httpx

from ..utils.logger import get_logger


FEISHU_BASE = "https://open.feishu.cn/open-apis"


class FeishuClient:
    """Client for Feishu Open API."""

    def __init__(self, app_id: str, app_secret: str):
        self.app_id = app_id
        self.app_secret = app_secret
        self.log = get_logger()
        self._token: Optional[str] = None
        self._token_expires: float = 0
        self._http = httpx.Client(timeout=30)

    def close(self):
        self._http.close()

    # ── Authentication ──

    def _get_token(self) -> str:
        """Get or refresh tenant access token."""
        if self._token and time.time() < self._token_expires - 60:
            return self._token

        resp = self._http.post(
            f"{FEISHU_BASE}/auth/v3/tenant_access_token/internal",
            json={
                "app_id": self.app_id,
                "app_secret": self.app_secret,
            },
        )
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"Feishu auth failed: {data.get('msg')}")

        self._token = data["tenant_access_token"]
        self._token_expires = time.time() + data.get("expire", 7200)
        self.log.debug("Feishu token refreshed")
        return self._token

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self._get_token()}"}

    # ── Messages ──

    def list_messages(
        self,
        chat_id: str,
        start_time: Optional[str] = None,
        page_size: int = 50,
        page_token: Optional[str] = None,
    ) -> dict:
        """List messages in a chat.

        Args:
            chat_id: The chat to list messages from
            start_time: Unix timestamp (string) to start from
            page_size: Number of messages per page
            page_token: Pagination token

        Returns:
            API response dict with items and page_token
        """
        params = {
            "container_id_type": "chat",
            "container_id": chat_id,
            "sort_type": "ByCreateTimeAsc",
            "page_size": page_size,
        }
        if start_time:
            params["start_time"] = start_time
        if page_token:
            params["page_token"] = page_token

        resp = self._http.get(
            f"{FEISHU_BASE}/im/v1/messages",
            headers=self._headers(),
            params=params,
        )
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"Feishu list_messages failed: {data.get('msg')}")

        return data.get("data", {})

    def send_text(self, chat_id: str, text: str):
        """Send a plain text message to a chat."""
        import json

        resp = self._http.post(
            f"{FEISHU_BASE}/im/v1/messages",
            headers=self._headers(),
            params={"receive_id_type": "chat_id"},
            json={
                "receive_id": chat_id,
                "msg_type": "text",
                "content": json.dumps({"text": text}),
            },
        )
        data = resp.json()
        if data.get("code") != 0:
            self.log.warning(f"Feishu send_text failed: {data.get('msg')}")

    def send_card(self, chat_id: str, card: dict):
        """Send an interactive card message to a chat."""
        import json

        resp = self._http.post(
            f"{FEISHU_BASE}/im/v1/messages",
            headers=self._headers(),
            params={"receive_id_type": "chat_id"},
            json={
                "receive_id": chat_id,
                "msg_type": "interactive",
                "content": json.dumps(card),
            },
        )
        data = resp.json()
        if data.get("code") != 0:
            self.log.warning(f"Feishu send_card failed: {data.get('msg')}")

    def reply_text(self, message_id: str, text: str):
        """Reply to a specific message."""
        import json

        resp = self._http.post(
            f"{FEISHU_BASE}/im/v1/messages/{message_id}/reply",
            headers=self._headers(),
            json={
                "msg_type": "text",
                "content": json.dumps({"text": text}),
            },
        )
        data = resp.json()
        if data.get("code") != 0:
            self.log.warning(f"Feishu reply failed: {data.get('msg')}")

    # ── Chats ──

    def list_p2p_messages(
        self,
        user_open_id: str,
        start_time: Optional[str] = None,
        page_size: int = 50,
    ) -> dict:
        """List P2P (direct) messages between the bot and a user.

        Args:
            user_open_id: The user's open_id (ou_xxx)
            start_time: Unix timestamp string to start from
            page_size: Number of messages per page
        """
        params = {
            "container_id_type": "p2p",
            "container_id": user_open_id,
            "sort_type": "ByCreateTimeAsc",
            "page_size": page_size,
        }
        if start_time:
            params["start_time"] = start_time

        resp = self._http.get(
            f"{FEISHU_BASE}/im/v1/messages",
            headers=self._headers(),
            params=params,
        )
        data = resp.json()
        if data.get("code") != 0:
            raise RuntimeError(f"Feishu list_p2p_messages failed: {data.get('msg')}")

        return data.get("data", {})

    def list_chats(self) -> list[dict]:
        """List all chats the bot is in."""
        chats = []
        page_token = None

        while True:
            params = {"page_size": 100}
            if page_token:
                params["page_token"] = page_token

            resp = self._http.get(
                f"{FEISHU_BASE}/im/v1/chats",
                headers=self._headers(),
                params=params,
            )
            data = resp.json()
            if data.get("code") != 0:
                raise RuntimeError(f"Feishu list_chats failed: {data.get('msg')}")

            items = data.get("data", {}).get("items", [])
            chats.extend(items)

            page_token = data.get("data", {}).get("page_token")
            if not page_token or not data.get("data", {}).get("has_more"):
                break

        return chats
