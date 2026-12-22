r"""Interactive one-time Telethon login helper to discover VIP channel chat_ids.

Usage:
    .\.venv\Scripts\python.exe scripts\list_dialogs.py
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from telethon import TelegramClient  # noqa: E402

from src.brandnew_vip.config import Settings  # noqa: E402


async def main() -> None:
    settings = Settings()
    if not settings.telegram_api_id or not settings.telegram_api_hash:
        print("ERROR: Set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env first (from https://my.telegram.org).")
        raise SystemExit(1)

    session_path = str(settings.resolved_session_path())
    client = TelegramClient(session_path, int(settings.telegram_api_id), settings.telegram_api_hash)

    if settings.telegram_phone:
        await client.start(phone=settings.telegram_phone)
    else:
        await client.start()
    print("\n=== Joined Channels & Groups (copy exact chat_id into .env) ===")
    async for dialog in client.iter_dialogs():
        if dialog.is_channel or dialog.is_group:
            kind = "CHANNEL" if dialog.is_channel and not dialog.is_group else "GROUP"
            print(f"{dialog.id:>16}  [{kind:<7}]  {dialog.name}")
    print("===============================================================\n")
    print(f"Session saved at: {session_path}.session")
    await client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
