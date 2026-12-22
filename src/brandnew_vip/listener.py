"""Read-only Telethon listener watching configured VIP Telegram channels."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable

from .config import Settings
from .schemas import GroupCode

logger = logging.getLogger(__name__)

MessageCallback = Callable[[GroupCode, str, str, int, int | None, bool], Awaitable[None]]


def normalize_channel_id(chat_id: int) -> int:
    """Normalize -100XXXXXXXXXX and raw channel IDs into comparable integer keys."""
    s = str(chat_id)
    if s.startswith("-100") and len(s) > 4:
        return int(s[4:])
    return abs(chat_id)


class VipTelegramListener:
    """Strictly read-only MTProto listener for VIP signal channels.

    Never sends messages into watched channels and never scrapes historical messages.
    """

    def __init__(self, settings: Settings, on_message: MessageCallback) -> None:
        self.settings = settings
        self.on_message = on_message
        self._client = None
        self._chat_map: dict[int, tuple[GroupCode, str]] = {}
        self._watched_ids: list[int] = []

        for code, (chat_id, name, _enabled) in settings.group_configs().items():
            if chat_id is None:
                continue
            self._watched_ids.append(chat_id)
            self._chat_map[normalize_channel_id(chat_id)] = (code, name)

    @property
    def configured(self) -> bool:
        return bool(
            self.settings.telegram_api_id
            and self.settings.telegram_api_hash
            and self._watched_ids
        )

    async def start(self) -> bool:
        """Connect Telethon client and register live message/edit handlers."""
        if not self.configured:
            logger.warning(
                "Telethon listener disabled (set TELEGRAM_API_ID, TELEGRAM_API_HASH, and at least one VIP_G*_CHAT_ID)."
            )
            return False

        from telethon import TelegramClient, events

        session_path = str(self.settings.resolved_session_path())
        self._client = TelegramClient(
            session_path,
            int(self.settings.telegram_api_id),  # type: ignore[arg-type]
            self.settings.telegram_api_hash,
        )

        async def _handle_event(event: object, is_edit: bool) -> None:
            try:
                chat_id = getattr(event, "chat_id", None)
                if chat_id is None:
                    return
                group_info = self._chat_map.get(normalize_channel_id(int(chat_id)))
                if group_info is None:
                    return
                group_code, group_name = group_info
                msg = getattr(event, "message", None)
                text = (getattr(msg, "raw_text", None) or getattr(msg, "message", None) or "").strip()
                if not text:
                    return
                msg_id = int(getattr(msg, "id", 0) or 0)
                reply_to = getattr(msg, "reply_to", None)
                reply_to_msg_id = getattr(reply_to, "reply_to_msg_id", None) if reply_to else None
                await self.on_message(
                    group_code,
                    group_name,
                    text,
                    msg_id,
                    int(reply_to_msg_id) if reply_to_msg_id is not None else None,
                    is_edit,
                )
            except Exception as exc:  # noqa: BLE001
                logger.exception("Error handling Telethon message event: %s", exc)

        @self._client.on(events.NewMessage(chats=self._watched_ids))
        async def _on_new(event: object) -> None:
            await _handle_event(event, is_edit=False)

        @self._client.on(events.MessageEdited(chats=self._watched_ids))
        async def _on_edit(event: object) -> None:
            await _handle_event(event, is_edit=True)

        await self._client.connect()
        if not await self._client.is_user_authorized():
            logger.error(
                "Telethon session '%s' is not authorized. Run scripts/list_dialogs.py once interactively first.",
                session_path,
            )
            await self._client.disconnect()
            self._client = None
            return False

        logger.info("Telethon read-only listener active on %d VIP channel(s).", len(self._watched_ids))
        return True

    async def stop(self) -> None:
        if self._client is not None:
            try:
                await self._client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
