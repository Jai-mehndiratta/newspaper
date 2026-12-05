"""FastAPI backend: Telegram webhook ingest + report endpoints."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import time as _time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from . import backfill, matcher, pipeline, r2, store
from .botapi import Bot, notify_owner
from .config import IST, settings, today_ist

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("app")

_STATIC_DIR = Path(__file__).resolve().parent / "static"
_STATIC_INDEX = _STATIC_DIR / "index.html"
_FAVICON_ICO = _STATIC_DIR / "favicon.ico"
_sync_lock = asyncio.Lock()
_stand_cache: dict = {"expires": 0.0, "payload": None}
_channel_highwater: dict[int, int] = {}
_quiet_channels: dict[int, float] = {}
_state: dict = {
    "backfill": False,
    "pending": False,
    "last_sync": None,
    "last_error": None,
}


def _invalidate_stand_cache() -> None:
    _stand_cache["expires"] = 0.0
    _stand_cache["payload"] = None


def _require_admin(token: str | None) -> None:
    if not settings.admin_token:
        raise HTTPException(503, "ADMIN_TOKEN not configured")
    if token != settings.admin_token:
        raise HTTPException(401, "bad admin token")


async def _handle_post(post: dict) -> None:
    meta = pipeline.meta_from_bot_message(post)
    if not meta:
        return
    size = meta.get("file_size") or 0
    if size and size > pipeline.BOT_DOWNLOAD_LIMIT_BYTES:
        pipeline.register(meta, "needs_mtproto", "over 20 MB, Bot API cannot download it")
        log.info("queued for MTProto: %s (%.1f MB)", meta["file_name"], size / 1_048_576)
        return
    try:
        data = await Bot().download(meta["file_id"], max_bytes=pipeline.BOT_DOWNLOAD_LIMIT_BYTES)
    except Exception as exc:
        log.warning("download failed: %s", exc)
        pipeline.register(meta, "failed", str(exc)[:400])
        return

    result = pipeline.process(meta, data, source="bot")
    if result.get("skipped"):
        return
    match = result.get("match") or {}
    if match.get("matched"):
        eds = ", ".join(match.get("editions") or []) or "—"
        await notify_owner(
            f"📰 <b>{html.escape(match['publication'])}</b> · "
            f"{match.get('issue_date') or 'date?'} · {html.escape(eds)}\n"
            f"<code>{html.escape(meta.get('file_name') or '')}</code>\n"
            f"channel: {html.escape(meta.get('channel_title') or str(meta.get('channel_id')))}"
        )
    elif result.get("status") == "no_text":
        await notify_owner(
            f"⚠️ scanned PDF, no text layer: <code>{html.escape(meta.get('file_name') or '')}</code>"
        )


async def _backfill_task(since: str | None, until: str | None, channels: list[str] | None) -> None:
    if _sync_lock.locked():
        return
    async with _sync_lock:
        _state["backfill"] = True
        try:
            from datetime import date

            use_incremental = since is None and until is None and channels is None
            result = await backfill.run_backfill(
                since=date.fromisoformat(since) if since else None,
                until=date.fromisoformat(until) if until else None,
                targets=channels,
                on_processed=_invalidate_stand_cache,
                highwater=_channel_highwater if use_incremental else None,
                quiet_until=_quiet_channels if use_incremental else None,
            )
            _state["last_sync"] = datetime.now(IST).isoformat(timespec="seconds")
            _state["last_error"] = None
            _invalidate_stand_cache()
            if settings.has_r2:
                await asyncio.to_thread(store.backup_snapshot_to_r2, today_ist().isoformat())
            seen = result["seen"]
            if result["lines"]:
                body = (
                    f"<b>Sync done</b> ({result['since']})\n"
                    f"channels: {seen['channels']} · new matched: {seen['matched']} · errors: {seen['errors']}"
                )
                body += "\n\n" + "\n".join(result["lines"][:40])
                if len(result["lines"]) > 40:
                    body += f"\n… and {len(result['lines']) - 40} more"
                await notify_owner(body)
        except Exception as exc:
            _state["last_error"] = str(exc)[:300]
            log.exception("backfill failed")
            await notify_owner(f"❌ Backfill failed: {html.escape(str(exc)[:200])}")
        finally:
            _state["backfill"] = False


def _effective_sync_seconds() -> int:
    cfg = max(60, settings.sync_interval_minutes * 60)
    hour = datetime.now(IST).hour
    # Poll every 90s during morning paper drop (05:00-11:59 IST), 3m otherwise
    cap = 90 if 5 <= hour < 12 else 180
    return min(cfg, cap)


async def _scheduler_loop() -> None:
    """Internal cron loop: keeps today's papers fresh and purges previous days at midnight IST."""
    last_day = today_ist().isoformat()
    if settings.rolling_today_only:
        if settings.has_r2 and not store.rows(edition_date=last_day):
            if await asyncio.to_thread(store.restore_snapshot_from_r2, last_day):
                _invalidate_stand_cache()
                log.info("restored %s index snapshot from R2 (%d docs)", last_day, len(store.rows(edition_date=last_day)))
        store.purge_other_days(last_day)
        if settings.has_user_session and settings.channels and not store.rows(edition_date=last_day):
            log.info("empty shelf for %s on boot — triggering initial sync", last_day)
            asyncio.create_task(_backfill_task(None, None, None))

    while True:
        await asyncio.sleep(_effective_sync_seconds())
        cur_day = today_ist().isoformat()
        if settings.rolling_today_only and cur_day != last_day:
            log.info("IST midnight rollover %s -> %s, purging stale days", last_day, cur_day)
            store.purge_other_days(cur_day)
            _channel_highwater.clear()
            _quiet_channels.clear()
            last_day = cur_day
        if settings.has_user_session and settings.channels and not _sync_lock.locked():
            asyncio.create_task(_backfill_task(None, None, None))


async def _pending_task() -> None:
    try:
        result = await backfill.fetch_pending()
        await notify_owner(
            f"📥 Pending fetch: {result['downloaded']} downloaded, "
            f"{result['failed']} failed of {result['pending']}."
        )
    except Exception:
        log.exception("pending fetch failed")
    finally:
        _state["pending"] = False


@asynccontextmanager
async def lifespan(app: FastAPI):
    store.init_db()
    if settings.has_bot and settings.app_base_url and settings.webhook_secret:
        try:
            me = await Bot().get_me()
            await Bot().set_webhook(settings.app_base_url, settings.webhook_secret)
            log.info("webhook set for @%s -> %s", me.get("username"), settings.app_base_url)
        except Exception:
            log.exception("could not set webhook")
    log.info(
        "ready: bot=%s user_session=%s channels=%s rolling=%s interval=%sm data=%s",
        settings.has_bot, settings.has_user_session, len(settings.channels),
        settings.rolling_today_only, settings.sync_interval_minutes, settings.data_dir,
    )
    sched = asyncio.create_task(_scheduler_loop())
    try:
        yield
    finally:
        sched.cancel()
        try:
            await sched
        except asyncio.CancelledError:
            pass


app = FastAPI(title="The Morning Stand", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.get("/health")
async def health() -> dict:
    cur = today_ist().isoformat()
    docs_today = len(store.rows(edition_date=cur)) if settings.rolling_today_only else store.stats()["total"]
    return {
        "ok": True,
        "bot": settings.has_bot,
        "user_session": settings.has_user_session,
        "r2": settings.has_r2,
        "channels": len(settings.channels),
        "today_ist": cur,
        "rolling_today_only": settings.rolling_today_only,
        "sync_running": _state["backfill"],
        "last_sync": _state["last_sync"],
        "last_error": _state["last_error"],
        "docs_today": docs_today,
        "data_dir": str(settings.data_dir),
    }


@app.post("/telegram/webhook/{secret}")
async def telegram_webhook(
    secret: str,
    request: Request,
    background: BackgroundTasks,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if not settings.webhook_secret or secret != settings.webhook_secret:
        raise HTTPException(403, "bad secret")
    if x_telegram_bot_api_secret_token and x_telegram_bot_api_secret_token != settings.webhook_secret:
        raise HTTPException(403, "bad secret header")
    update = await request.json()
    post = update.get("channel_post")
    if post:
        background.add_task(_handle_post, post)
    return {"ok": True}


@app.get("/stats")
async def stats() -> dict:
    return store.stats()


@app.get("/report.json")
async def report_json() -> JSONResponse:
    data, _ = store.build_report()
    return JSONResponse(data)


@app.get("/report.md", response_class=PlainTextResponse)
async def report_md() -> str:
    _, md = store.build_report()
    return md


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    if _FAVICON_ICO.exists():
        return FileResponse(
            _FAVICON_ICO,
            media_type="image/x-icon",
            headers={"Cache-Control": "public, max-age=604800"},
        )
    raise HTTPException(404)


@app.get("/", response_class=HTMLResponse)
async def root() -> HTMLResponse:
    if _STATIC_INDEX.exists():
        return HTMLResponse(
            _STATIC_INDEX.read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-cache, must-revalidate"},
        )
    _, md = store.build_report()
    return HTMLResponse(
        f"<pre>{html.escape(md)}</pre>",
        headers={"Cache-Control": "no-cache, must-revalidate"},
    )


def _edition_label(row: dict) -> str:
    fn_l = (row.get("file_name") or "").lower()
    eds = json.loads(row.get("editions") or "[]")
    base = " · ".join(eds) if eds else ("National" if "national" in fn_l else "Main")
    if "hindi" in fn_l:
        return f"{base} (Hindi)"
    return base


def _uploaded_ist(row: dict) -> str | None:
    raw = row.get("created_at") or row.get("message_date")
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return dt.astimezone(IST).strftime("%H:%M IST")
    except Exception:
        return None


@app.get("/api/stand")
async def api_stand() -> JSONResponse:
    now_mono = _time.monotonic()
    stand_cc = "no-cache, must-revalidate"
    if _stand_cache["payload"] is not None and now_mono < _stand_cache["expires"]:
        return JSONResponse(_stand_cache["payload"], headers={"Cache-Control": stand_cc})

    now_ist = datetime.now(IST)
    cur_date = now_ist.date()
    cur_iso = cur_date.isoformat()
    all_rows = store.rows(edition_date=cur_iso) if settings.rolling_today_only else store.rows()

    roster = list(matcher.wanted_aliases().keys())
    grouped: dict[str, list[dict]] = {p: [] for p in roster}
    total_bytes = 0
    total_downloads = 0
    editions_count = 0

    for r in all_rows:
        if r.get("status") not in ("saved", "no_text"):
            continue
        sp = r.get("saved_path")
        has_r2_obj = bool(r.get("r2_key") and settings.has_r2)
        has_local = bool(sp and Path(sp).exists())
        if not has_r2_obj and not has_local:
            continue
        pub = r.get("publication")
        if not pub:
            continue
        grouped.setdefault(pub, [])
        eds = json.loads(r.get("editions") or "[]")
        ed_date = r.get("edition_date") or r.get("issue_date") or cur_iso
        uid = r.get("file_unique_id") or str(r["id"])
        item = {
            "id": r["id"],
            "cache_key": f"{ed_date}-{uid}",
            "file_name": r.get("file_name") or f"{pub}.pdf",
            "file_size": r.get("file_size") or (Path(sp).stat().st_size if has_local else 0),
            "page_count": r.get("page_count") or 0,
            "editions": eds,
            "edition_label": _edition_label(r),
            "editorial": bool(r.get("editorial")),
            "status": r.get("status"),
            "uploaded_ist": _uploaded_ist(r),
            "download_count": r.get("download_count") or 0,
        }
        grouped[pub].append(item)
        total_bytes += item["file_size"]
        total_downloads += item["download_count"]
        editions_count += 1

    publications = []
    available_count = 0
    for pub in roster:
        items = sorted(grouped.get(pub, []), key=lambda x: (x["edition_label"], x["file_name"]))
        if items:
            available_count += 1
        lang = "Hindi" if pub in ("Dainik Jagran", "Dainik Bhaskar") else "English"
        publications.append({
            "publication": pub,
            "language": lang,
            "items": items,
        })

    last_sync_ist = None
    if _state["last_sync"]:
        try:
            last_sync_ist = datetime.fromisoformat(_state["last_sync"]).astimezone(IST).strftime("%H:%M IST")
        except Exception:
            last_sync_ist = _state["last_sync"]

    payload = {
        "today_ist": cur_iso,
        "date_long": f"{now_ist.strftime('%A').upper()}, {now_ist.day} {now_ist.strftime('%B %Y').upper()}",
        "date_short": f"{now_ist.strftime('%a').upper()}, {now_ist.day} {now_ist.strftime('%b').upper()}",
        "sync_running": _state["backfill"],
        "last_sync_ist": last_sync_ist,
        "sync_interval_minutes": max(1, round(_effective_sync_seconds() / 60)),
        "available_count": available_count,
        "total_publications": len(publications),
        "editions_count": editions_count,
        "downloads_today": total_downloads,
        "total_mb": round(total_bytes / 1_048_576, 1),
        "publications": publications,
    }
    _stand_cache["payload"] = payload
    _stand_cache["expires"] = now_mono + 5.0
    return JSONResponse(payload, headers={"Cache-Control": stand_cc})


def _resolve_pdf(doc_id: int) -> tuple[dict, Path | None]:
    doc = store.get_document(doc_id)
    if not doc:
        raise HTTPException(404, "PDF not found")
    if doc.get("r2_key") and settings.has_r2:
        return doc, None
    if not doc.get("saved_path"):
        raise HTTPException(404, "PDF not found")
    path = Path(doc["saved_path"])
    if not path.exists():
        raise HTTPException(404, "PDF file no longer on disk")
    return doc, path


def _pdf_cache_headers(doc: dict, v: str | None) -> dict[str, str]:
    etag_val = f'"{doc.get("edition_date") or ""}-{doc.get("file_unique_id") or doc["id"]}"'
    cc = "public, max-age=86400, immutable" if v else "public, max-age=3600"
    return {"Cache-Control": cc, "ETag": etag_val}


@app.api_route("/api/pdfs/{doc_id}/view.pdf", methods=["GET", "HEAD"])
@app.api_route("/api/pdfs/{doc_id}/view", methods=["GET", "HEAD"])
async def view_pdf(doc_id: int, v: str | None = Query(default=None)):
    doc, path = _resolve_pdf(doc_id)
    name = doc.get("file_name") or (path.name if path else "newspaper.pdf")
    if path is None:
        url = r2.presigned_url(doc["r2_key"], name, inline=True, expires_in=600)
        return RedirectResponse(url=url, status_code=302, headers={"Cache-Control": "no-store"})
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=name,
        content_disposition_type="inline",
        headers=_pdf_cache_headers(doc, v),
    )


@app.api_route("/api/pdfs/{doc_id}/download.pdf", methods=["GET", "HEAD"])
@app.api_route("/api/pdfs/{doc_id}/download", methods=["GET", "HEAD"])
async def download_pdf(request: Request, doc_id: int, v: str | None = Query(default=None)):
    doc, path = _resolve_pdf(doc_id)
    if request.method == "GET":
        store.increment_downloads(doc_id)
        _invalidate_stand_cache()
    name = doc.get("file_name") or (path.name if path else "newspaper.pdf")
    if path is None:
        url = r2.presigned_url(doc["r2_key"], name, inline=False, expires_in=300)
        return RedirectResponse(url=url, status_code=302, headers={"Cache-Control": "no-store"})
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=name,
        headers=_pdf_cache_headers(doc, v),
    )


@app.post("/api/pdfs/{doc_id}/track")
async def track_pdf_download(doc_id: int) -> dict:
    if store.get_document(doc_id):
        store.increment_downloads(doc_id)
        _invalidate_stand_cache()
    return {"ok": True}


@app.post("/admin/backfill")
async def run_backfill_endpoint(
    background: BackgroundTasks,
    x_admin_token: str | None = Header(default=None),
    token: str | None = Query(default=None),
    since: str | None = Query(default=None),
    until: str | None = Query(default=None),
    channels: str | None = Query(default=None, description="comma separated, overrides CHANNELS"),
):
    _require_admin(x_admin_token or token)
    if _sync_lock.locked() or _state["backfill"]:
        raise HTTPException(409, "backfill already running")
    targets = [c.strip() for c in channels.split(",") if c.strip()] if channels else None
    background.add_task(_backfill_task, since, until, targets)
    return {
        "started": True,
        "since": since or settings.since_date.isoformat(),
        "until": until or (settings.until_date.isoformat() if settings.until_date else None),
    }


@app.post("/admin/fetch-pending")
async def fetch_pending_endpoint(
    background: BackgroundTasks,
    x_admin_token: str | None = Header(default=None),
    token: str | None = Query(default=None),
):
    _require_admin(x_admin_token or token)
    if _state["pending"]:
        raise HTTPException(409, "fetch already running")
    _state["pending"] = True
    background.add_task(_pending_task)
    return {"started": True, "pending": len(store.pending_mtproto())}


@app.post("/admin/digest")
async def digest_endpoint(
    x_admin_token: str | None = Header(default=None),
    token: str | None = Query(default=None),
):
    _require_admin(x_admin_token or token)
    data, _ = store.build_report()
    lines = ["<b>Current index</b>"]
    for pub, items in data["matched"].items():
        lines.append(f"• {html.escape(pub)}: {len(items)}")
    if not data["matched"]:
        lines.append("nothing matched yet")
    await notify_owner("\n".join(lines))
    return {"sent": bool(settings.owner_chat_id), "stats": data["stats"]}


@app.get("/admin/status")
async def admin_status(
    x_admin_token: str | None = Header(default=None),
    token: str | None = Query(default=None),
):
    _require_admin(x_admin_token or token)
    return {
        "running": dict(_state),
        "pending_mtproto": len(store.pending_mtproto()),
        "stats": store.stats(),
    }
