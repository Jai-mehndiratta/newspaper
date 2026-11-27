"""Minimal async Telegram Bot API client (only the methods we need)."""
from __future__ import annotations

import logging

import httpx

from .config import settings

log = logging.getLogger("botapi")
API = "https://api.telegram.org"
FILE_API = "https://api.telegram.org/file"


class BotError(RuntimeError):
    pass


class Bot:
    def __init__(self, token: str | None = None) -> None:
        self.token = token or settings.bot_token
        if not self.token:
            raise BotError("TELEGRAM_BOT_TOKEN is not set")

    async def call(self, method: str, **params) -> dict:
        url = f"{API}/bot{self.token}/{method}"
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(url, json=params)
        data = resp.json() if resp.content else {}
        if not data.get("ok"):
            raise BotError(f"{method} -> {data.get('error_code')} {data.get('description')}")
        return data.get("result", {})

    async def get_me(self) -> dict:
        return await self.call("getMe")

    async def set_webhook(self, base_url: str, secret: str) -> bool:
        url = f"{base_url}/telegram/webhook/{secret}"
        return bool(
            await self.call(
                "setWebhook",
                url=url,
                secret_token=secret,
                allowed_updates=["channel_post", "edited_channel_post", "message"],
                drop_pending_updates=False,
            )
        )

    async def send_message(self, chat_id: str | int, text: str) -> None:
        for chunk in _split(text, 4000):
            await self.call(
                "sendMessage",
                chat_id=chat_id,
                text=chunk,
                parse_mode="HTML",
                disable_web_page_preview=True,
            )

    async def download(self, file_id: str, max_bytes: int | None = None) -> bytes:
        info = await self.call("getFile", file_id=file_id)
        size = int(info.get("file_size") or 0)
        if max_bytes and size > max_bytes:
            raise BotError(f"file too large for Bot API download ({size} bytes)")
        url = f"{FILE_API}/bot{self.token}/{info['file_path']}"
        async with httpx.AsyncClient(timeout=300, follow_redirects=True) as client:
            resp = await client.get(url)
        resp.raise_for_status()
        return resp.content


def _split(text: str, size: int) -> list[str]:
    if len(text) <= size:
        return [text]
    parts, current = [], ""
    for line in text.splitlines(keepends=True):
        if len(current) + len(line) > size:
            parts.append(current)
            current = ""
        current += line
    if current:
        parts.append(current)
    return parts


async def notify_owner(text: str) -> None:
    if not settings.owner_chat_id:
        log.info("OWNER_CHAT_ID not set, digest suppressed: %s", text[:200])
        return
    try:
        await Bot().send_message(settings.owner_chat_id, text)
    except Exception:
        log.exception("could not send digest")
