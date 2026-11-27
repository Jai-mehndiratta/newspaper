"""Management CLI for The Morning Stand (local + Render)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import settings  # noqa: E402


def _run(cmd: list[str]) -> int:
    return subprocess.call(cmd, cwd=str(ROOT))


def main() -> None:
    parser = argparse.ArgumentParser(description="Morning Stand CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("validate", help="Validate render.yaml via Render CLI")

    p_status = sub.add_parser("status", help="Check /health and /api/stand")
    p_status.add_argument("--url", default=os.environ.get("APP_BASE_URL") or "http://127.0.0.1:8000")

    p_sync = sub.add_parser("sync", help="Trigger /admin/backfill")
    p_sync.add_argument("--url", default=os.environ.get("APP_BASE_URL") or "http://127.0.0.1:8000")
    p_sync.add_argument("--token", default=settings.admin_token)

    p_deploy = sub.add_parser("deploy", help="Trigger Render deploy for an existing service ID")
    p_deploy.add_argument("service_id", help="Render service id (srv-...)")

    p_logs = sub.add_parser("logs", help="Tail Render logs for a service ID")
    p_logs.add_argument("service_id", help="Render service id (srv-...)")

    args = parser.parse_args()

    if args.cmd == "validate":
        sys.exit(_run(["render", "blueprints", "validate", "render.yaml"]))

    if args.cmd == "status":
        base = args.url.rstrip("/")
        health = httpx.get(f"{base}/health", timeout=15).json()
        stand = httpx.get(f"{base}/api/stand", timeout=15).json()
        print(json.dumps({
            "health": health,
            "available": f"{stand['available_count']}/{stand['total_publications']}",
            "editions": stand["editions_count"],
            "total_mb": stand["total_mb"],
            "downloads_today": stand["downloads_today"],
        }, indent=2))
        return

    if args.cmd == "sync":
        base = args.url.rstrip("/")
        r = httpx.post(
            f"{base}/admin/backfill",
            headers={"X-Admin-Token": args.token},
            timeout=15,
        )
        print(r.status_code, r.text)
        sys.exit(0 if r.is_success else 1)

    if args.cmd == "deploy":
        sys.exit(_run(["render", "deploys", "create", args.service_id, "--wait", "--confirm", "-o", "json"]))

    if args.cmd == "logs":
        sys.exit(_run(["render", "logs", "--resources", args.service_id, "--tail"]))


if __name__ == "__main__":
    main()
