"""Generate a Telethon StringSession once, locally, and copy it into TELEGRAM_SESSION."""
from __future__ import annotations

import asyncio
import os
import re
import sys
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import _load_dotenv  # noqa: E402

_load_dotenv(ROOT / ".env")


def _upsert_env(env_path: Path, updates: dict[str, str]) -> None:
    if not env_path.exists():
        return
    lines = env_path.read_text(encoding="utf-8").splitlines()
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        m = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", line)
        if m and m.group(1) in updates:
            key = m.group(1)
            out.append(f"{key}={updates[key]}")
            seen.add(key)
        else:
            out.append(line)
    for key, val in updates.items():
        if key not in seen:
            out.append(f"{key}={val}")
    env_path.write_text("\n".join(out) + "\n", encoding="utf-8")


async def main() -> None:
    api_id = os.environ.get("TELEGRAM_API_ID", "").strip()
    api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
    if not api_id or not api_hash:
        print("Set TELEGRAM_API_ID and TELEGRAM_API_HASH in .env first (https://my.telegram.org).")
        sys.exit(1)

    client = TelegramClient(StringSession(), int(api_id), api_hash)
    await client.start()  # asks for phone, code and 2FA password if set
    session = client.session.save()
    me = await client.get_me()
    await client.disconnect()

    env_path = ROOT / ".env"
    if env_path.exists():
        _upsert_env(env_path, {"TELEGRAM_SESSION": session, "OWNER_CHAT_ID": str(me.id)})
        print(f"\nSaved TELEGRAM_SESSION and OWNER_CHAT_ID={me.id} into {env_path}")

    print("\nLogged in as:", me.first_name, f"(@{me.username})" if me.username else "")
    print("\nTELEGRAM_SESSION= (for Render env vars, keep secret)\n")
    print(session)
    print("\nOWNER_CHAT_ID:", me.id)


if __name__ == "__main__":
    asyncio.run(main())
