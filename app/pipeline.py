"""Shared ingest pipeline used by both the bot webhook and the MTProto backfill."""
from __future__ import annotations

import logging
from io import BytesIO
from pathlib import Path
from typing import Any

from pypdf import PdfReader

from . import r2, store
from .config import settings, today_ist
from .matcher import classify

log = logging.getLogger("pipeline")

BOT_DOWNLOAD_LIMIT_BYTES = 20 * 1024 * 1024  # Bot API hard limit
SNIPPET_CHARS = 600
PAGES = 2


def looks_like_pdf(file_name: str | None, mime: str | None) -> bool:
    if (file_name or "").lower().endswith(".pdf"):
        return True
    return (mime or "").lower() in ("application/pdf", "application/x-pdf")


def extract_first_pages(data: bytes) -> tuple[str, int]:
    """Text of the first two pages + total page count. Raises on broken PDFs."""
    return _extract_from_reader(PdfReader(BytesIO(data)))


def extract_first_pages_from_path(path: Path) -> tuple[str, int]:
    """Extract text from first two pages directly from a disk file (low RAM)."""
    return _extract_from_reader(PdfReader(path))


def _extract_from_reader(reader: PdfReader) -> tuple[str, int]:
    total = len(reader.pages)
    chunks: list[str] = []
    for page in reader.pages[:PAGES]:
        try:
            chunks.append(page.extract_text() or "")
        except Exception as exc:  # a single bad page should not kill the file
            log.warning("page text extraction failed: %s", exc)
    return "\n".join(chunks).strip(), total


def _snippet(text: str) -> str:
    return " ".join(text.split())[:SNIPPET_CHARS]


def register(meta: dict, status: str, error: str | None = None) -> tuple[int | None, bool]:
    """Record a PDF we know about but have not (or could not) download."""
    doc = dict(meta)
    doc.update(status=status, error=error)
    row_id, created = store.insert_document(doc)
    return row_id, created


def _finalize_record(
    meta: dict,
    existing: dict | None,
    text: str,
    pages: int,
    read_error: str | None,
    saved_path: Path | None,
    match,
) -> dict:
    ed_date = meta.get("edition_date") or match.issue_date or today_ist().isoformat()
    meta.update(
        publication=match.publication,
        editions=match.editions,
        editorial=match.editorial,
        score=match.score,
        issue_date=match.issue_date,
        edition_date=ed_date,
        page_count=pages,
        snippet=_snippet(text),
    )
    if saved_path is not None:
        try:
            meta["file_size"] = saved_path.stat().st_size
        except OSError:
            pass
        if settings.has_r2:
            try:
                key = r2.object_key(
                    ed_date, match.publication, meta.get("file_name") or saved_path.name, int(meta["message_id"])
                )
                r2.upload_file(saved_path, key)
                meta["r2_key"] = key
                if not settings.r2_keep_local:
                    saved_path.unlink(missing_ok=True)
                    saved_path = None
            except Exception as exc:
                log.warning("R2 upload failed, keeping local file: %s", exc)
        meta["saved_path"] = str(saved_path) if saved_path is not None else None

    if not text:
        status = "no_text"  # scanned PDF: no text layer, would need OCR
        meta["error"] = read_error or "no extractable text on first 2 pages"
    elif read_error:
        status = "failed"
        meta["error"] = read_error
    else:
        status = "saved"
        meta["error"] = None

    if existing:
        store.update_document(existing["id"], **{**meta, "status": status})
        row_id, created = existing["id"], False
    else:
        row_id, created = store.insert_document({**meta, "status": status})
        if not created and row_id is not None:
            store.update_document(row_id, **{**meta, "status": status})

    return {
        "skipped": False,
        "row_id": row_id,
        "created": created,
        "status": status,
        "pages": pages,
        "match": match.to_dict(),
    }


def process_file(meta: dict, file_path: Path, source: str) -> dict:
    """Low-RAM disk-backed ingest path: dedupe -> extract -> classify -> save -> index."""
    meta = dict(meta)
    meta["source"] = source

    existing = store.find_by_message(int(meta["channel_id"]), int(meta["message_id"]))
    if existing and existing.get("status") in ("saved", "no_text"):
        file_path.unlink(missing_ok=True)
        return {"skipped": True, "reason": "already processed", "row": existing}

    try:
        text, pages = extract_first_pages_from_path(file_path)
        read_error = None
    except Exception as exc:
        log.warning("cannot read PDF %s: %s", meta.get("file_name"), exc)
        text, pages = "", 0
        read_error = str(exc)

    match = classify(text, meta.get("file_name") or "")
    saved_path = None
    try:
        saved_path = store.save_pdf_file(
            file_path, match.publication, meta.get("file_name") or "", int(meta["message_id"])
        )
    except Exception as exc:
        log.exception("saving PDF failed")
        read_error = f"{read_error or ''} save failed: {exc}".strip()
        file_path.unlink(missing_ok=True)

    return _finalize_record(meta, existing, text, pages, read_error, saved_path, match)


def process(meta: dict, data: bytes | None, source: str) -> dict:
    """Full path: dedupe -> extract -> classify -> save file -> index."""
    meta = dict(meta)
    meta["source"] = source

    existing = store.find_by_message(int(meta["channel_id"]), int(meta["message_id"]))
    if existing and existing.get("status") in ("saved", "no_text"):
        return {"skipped": True, "reason": "already processed", "row": existing}

    if data is None:
        status = "needs_mtproto"
        if (meta.get("file_size") or 0) > settings.max_file_mb * 1024 * 1024 > 0:
            status = "too_large"
        row_id, _ = store.insert_document({**meta, "status": status, "source": source})
        return {"skipped": False, "row_id": row_id, "status": status}

    try:
        text, pages = extract_first_pages(data)
    except Exception as exc:
        log.warning("cannot read PDF %s: %s", meta.get("file_name"), exc)
        text, pages = "", 0
        read_error = str(exc)
    else:
        read_error = None

    match = classify(text, meta.get("file_name") or "")
    saved_path = None
    try:
        saved_path = store.save_pdf(
            data, match.publication, meta.get("file_name") or "", int(meta["message_id"])
        )
    except Exception as exc:
        log.exception("saving PDF failed")
        read_error = f"{read_error or ''} save failed: {exc}".strip()

    return _finalize_record(meta, existing, text, pages, read_error, saved_path, match)


def meta_from_bot_message(post: dict) -> dict[str, Any] | None:
    """Build our document metadata from a Telegram channel_post update."""
    doc = post.get("document")
    if not doc:
        return None
    if not looks_like_pdf(doc.get("file_name"), doc.get("mime_type")):
        return None
    chat = post.get("chat") or {}
    sender = post.get("sender_chat") or chat
    return {
        "channel_id": chat.get("id"),
        "channel_title": chat.get("title") or sender.get("title"),
        "message_id": post.get("message_id"),
        "message_date": str(post.get("date") or ""),
        "file_unique_id": doc.get("file_unique_id"),
        "file_name": doc.get("file_name") or f"document_{post.get('message_id')}.pdf",
        "file_size": doc.get("file_size"),
        "file_id": doc.get("file_id"),
        "caption": post.get("caption") or "",
    }
