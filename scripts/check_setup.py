"""Pre-flight and live deployment verifier for The Morning Stand.

Usage:
    python scripts/check_setup.py                       # local env + offline check
    python scripts/check_setup.py --check-telegram      # verify Telegram auth & resolve CHANNELS (only when Render is NOT syncing!)
    python scripts/check_setup.py --url https://...     # verify live Render or Cloudflare Worker deployment
"""
from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _check_packages() -> bool:
    ok = True
    for pkg in ("fastapi", "uvicorn", "telethon", "pypdf", "httpx", "boto3"):
        try:
            importlib.import_module(pkg)
            print(f"  [OK] package: {pkg}")
        except Exception as exc:
            print(f"  [MISSING] package: {pkg} ({exc})")
            ok = False
    return ok


def _check_env() -> bool:
    from app.config import settings

    checks = [
        ("TELEGRAM_API_ID", bool(settings.api_id), True),
        ("TELEGRAM_API_HASH", bool(settings.api_hash), True),
        ("TELEGRAM_SESSION", bool(settings.session), True),
        ("CHANNELS", bool(settings.channels), True),
        ("ADMIN_TOKEN", bool(settings.admin_token), False),
        ("APP_BASE_URL", bool(settings.app_base_url), False),
        ("TELEGRAM_BOT_TOKEN", bool(settings.bot_token), False),
        ("R2_STORAGE", bool(settings.has_r2), False),
    ]
    all_req = True
    for name, present, required in checks:
        tag = "OK" if present else ("MISSING (required)" if required else "not set (optional)")
        print(f"  [{tag}] {name}")
        if required and not present:
            all_req = False
    return all_req


async def _check_telegram() -> bool:
    from telethon import TelegramClient
    from telethon.sessions import StringSession
    from app import backfill
    from app.config import settings

    if not settings.has_user_session:
        print("  [FAIL] TELEGRAM_API_ID / TELEGRAM_API_HASH / TELEGRAM_SESSION missing in .env")
        return False

    client = TelegramClient(StringSession(settings.session), settings.api_id, settings.api_hash)
    await client.connect()
    try:
        if not await client.is_user_authorized():
            print("  [FAIL] TELEGRAM_SESSION is not authorized — rerun scripts/login.py")
            return False
        me = await client.get_me()
        print(f"  [OK] Telegram session authorized (user id={me.id})")
        if settings.channels:
            entities, errs = await backfill._resolve_targets(client, settings.channels, join_addlist=False)
            print(f"  [OK] Resolved {len(entities)} channel(s) from CHANNELS (errors={errs})")
            if errs:
                return False
        return True
    finally:
        await client.disconnect()


def _check_url(base_url: str) -> bool:
    base = base_url.rstrip("/")
    ok = True
    endpoints = [
        ("/health", "application/json"),
        ("/favicon.ico", "icon"),
        ("/", "text/html"),
        ("/api/stand", "application/json"),
        ("/report.md", "text/plain"),
    ]
    for path, expect_ct in endpoints:
        url = f"{base}{path}"
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; MorningStandCheck/1.0)"})
        try:
            with urllib.request.urlopen(req, timeout=25) as r:
                body = r.read()
                ct = (r.headers.get("Content-Type") or "").lower()
                cc = r.headers.get("Cache-Control") or ""
                if expect_ct not in ct:
                    print(f"  [WARN] {path}: status={r.status} unexpected Content-Type={ct!r}")
                else:
                    extra = ""
                    if path == "/health":
                        h = json.loads(body.decode("utf-8", "replace"))
                        extra = (
                            f" sync_running={h.get('sync_running')}"
                            f" user_session={h.get('user_session')}"
                            f" docs_today={h.get('docs_today')}"
                            f" last_error={h.get('last_error')}"
                        )
                    elif path == "/api/stand":
                        s = json.loads(body.decode("utf-8", "replace"))
                        extra = (
                            f" available={s.get('available_count')}/{s.get('total_publications')}"
                            f" editions={s.get('editions_count')}"
                            f" Cache-Control={cc!r}"
                        )
                    print(f"  [OK] {path}: {r.status} ({len(body)} bytes){extra}")
        except urllib.error.HTTPError as exc:
            print(f"  [FAIL] {path}: HTTP {exc.code}")
            ok = False
        except Exception as exc:
            print(f"  [FAIL] {path}: {exc}")
            ok = False
    return ok


def main() -> None:
    parser = argparse.ArgumentParser(description="Verify Morning Stand setup & live deployment")
    parser.add_argument("--check-telegram", action="store_true", help="Verify Telegram session & CHANNELS (don't run simultaneously with Render)")
    parser.add_argument("--url", help="Verify a live Render or Cloudflare Worker URL")
    args = parser.parse_args()

    ok = True
    print("1. Python packages:")
    ok = _check_packages() and ok

    print("\n2. Local .env configuration:")
    _check_env()

    if args.check_telegram:
        print("\n3. Telegram session & channels:")
        ok = asyncio.run(_check_telegram()) and ok

    if args.url:
        print(f"\n4. Live deployment check ({args.url}):")
        ok = _check_url(args.url) and ok

    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
