"""SQLite index + on-disk PDF library."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from .config import settings

_SCHEMA = """
CREATE TABLE IF NOT EXISTS documents (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    channel_id    INTEGER NOT NULL,
    channel_title TEXT,
    message_id    INTEGER NOT NULL,
    message_date  TEXT,
    file_unique_id TEXT,
    file_name     TEXT,
    file_size     INTEGER,
    publication   TEXT,
    editions      TEXT,
    editorial     INTEGER DEFAULT 0,
    score         REAL DEFAULT 0,
    issue_date    TEXT,
    edition_date  TEXT,
    page_count    INTEGER DEFAULT 0,
    download_count INTEGER DEFAULT 0,
    snippet       TEXT,
    saved_path    TEXT,
    r2_key        TEXT,
    status        TEXT NOT NULL DEFAULT 'new',
    error         TEXT,
    source        TEXT,
    created_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_doc_msg  ON documents(channel_id, message_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_doc_file ON documents(file_unique_id)
    WHERE file_unique_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_doc_pub ON documents(publication);
CREATE INDEX IF NOT EXISTS ix_doc_status ON documents(status);
"""

_MIGRATIONS = [
    ("edition_date", "ALTER TABLE documents ADD COLUMN edition_date TEXT"),
    ("page_count", "ALTER TABLE documents ADD COLUMN page_count INTEGER DEFAULT 0"),
    ("download_count", "ALTER TABLE documents ADD COLUMN download_count INTEGER DEFAULT 0"),
    ("r2_key", "ALTER TABLE documents ADD COLUMN r2_key TEXT"),
]

_lock = threading.Lock()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@contextmanager
def connect():
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with _lock, connect() as conn:
        conn.executescript(_SCHEMA)
        existing = {
            r["name"] for r in conn.execute("PRAGMA table_info(documents)").fetchall()
        }
        for col, ddl in _MIGRATIONS:
            if col not in existing:
                conn.execute(ddl)


def backup_snapshot_to_r2(edition_date: str) -> bool:
    """Snapshot SQLite index safely via sqlite3.backup() and upload to R2."""
    if not settings.has_r2 or not settings.db_path.exists():
        return False
    from . import r2

    snap = settings.data_dir / "_tmp" / f"index_{edition_date}.db"
    snap.parent.mkdir(parents=True, exist_ok=True)
    try:
        with _lock, connect() as src:
            dst = sqlite3.connect(snap)
            try:
                src.backup(dst)
            finally:
                dst.close()
        r2.upload_file(snap, f"index/{edition_date}.db", content_type="application/octet-stream")
        return True
    except Exception:
        return False
    finally:
        snap.unlink(missing_ok=True)


def restore_snapshot_from_r2(edition_date: str) -> bool:
    """Restore today's SQLite index from R2 if local DB is empty after a restart."""
    if not settings.has_r2:
        return False
    from . import r2

    snap = settings.data_dir / "_tmp" / f"restore_{edition_date}.db"
    try:
        if not r2.download_file(f"index/{edition_date}.db", snap):
            return False
        with _lock:
            for ext in ("", "-wal", "-shm"):
                p = Path(str(settings.db_path) + ext)
                if p.exists():
                    p.unlink(missing_ok=True)
            settings.db_path.parent.mkdir(parents=True, exist_ok=True)
            snap.replace(settings.db_path)
        init_db()
        return True
    except Exception:
        return False
    finally:
        snap.unlink(missing_ok=True)


def slugify(text: str, limit: int = 60) -> str:
    text = re.sub(r"[^\w\s.-]", "", text or "").strip()
    text = re.sub(r"[\s]+", "_", text)
    return (text[:limit] or "unknown").strip("._") or "unknown"


def _lossless_compact(data: bytes) -> bytes:
    """Losslessly re-pack small PDFs via pikepdf; skip >15 MB to stay safe on 512 MB RAM."""
    if len(data) > 15 * 1024 * 1024:
        return data
    try:
        from io import BytesIO
        import pikepdf

        buf = BytesIO()
        with pikepdf.open(BytesIO(data)) as pdf:
            pdf.save(
                buf,
                compress_streams=True,
                object_stream_mode=pikepdf.ObjectStreamMode.generate,
            )
        comp = buf.getvalue()
        return comp if 0 < len(comp) < len(data) else data
    except Exception:
        return data


def save_pdf_file(src_path: Path, publication: str | None, filename: str, message_id: int) -> Path:
    """Losslessly compact a PDF file on disk and move it into data/pdfs/YYYY-MM/<publication>/."""
    import shutil
    import pikepdf

    month = datetime.now(timezone.utc).strftime("%Y-%m")
    folder = settings.pdf_dir / month / slugify(publication or "unsorted")
    folder.mkdir(parents=True, exist_ok=True)
    name = slugify(filename or f"file_{message_id}", limit=90)
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    target = folder / name
    orig_size = src_path.stat().st_size
    if target.exists() and target.stat().st_size != orig_size:
        target = folder / f"{target.stem}__{message_id}.pdf"

    if orig_size <= 15 * 1024 * 1024:
        comp_tmp = src_path.with_suffix(".compact.pdf")
        try:
            with pikepdf.open(src_path) as pdf:
                pdf.save(
                    comp_tmp,
                    compress_streams=True,
                    object_stream_mode=pikepdf.ObjectStreamMode.generate,
                )
            if 0 < comp_tmp.stat().st_size < orig_size:
                shutil.move(str(comp_tmp), str(target))
                src_path.unlink(missing_ok=True)
                return target
        except Exception:
            pass
        finally:
            comp_tmp.unlink(missing_ok=True)

    shutil.move(str(src_path), str(target))
    return target


def save_pdf(data: bytes, publication: str | None, filename: str, message_id: int) -> Path:
    """Store the PDF under data/pdfs/YYYY-MM/<publication>/<name>.pdf"""
    data = _lossless_compact(data)
    month = datetime.now(timezone.utc).strftime("%Y-%m")
    folder = settings.pdf_dir / month / slugify(publication or "unsorted")
    folder.mkdir(parents=True, exist_ok=True)
    name = slugify(filename or f"file_{message_id}", limit=90)
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    target = folder / name
    if target.exists() and target.stat().st_size != len(data):
        target = folder / f"{target.stem}__{message_id}.pdf"
    target.write_bytes(data)
    return target


def insert_document(doc: dict) -> tuple[int | None, bool]:
    """Insert a record. Returns (row id, created?). Duplicates return (existing id, False)."""
    doc = {k: v for k, v in doc.items() if k in _COLUMNS or k == "created_at"}
    doc.setdefault("created_at", _now())
    fields = [
        "channel_id", "channel_title", "message_id", "message_date", "file_unique_id",
        "file_name", "file_size", "publication", "editions", "editorial", "score",
        "issue_date", "edition_date", "page_count", "download_count",
        "snippet", "saved_path", "r2_key", "status", "error", "source", "created_at",
    ]
    values = []
    for f in fields:
        v = doc.get(f)
        if f == "editions" and isinstance(v, (list, tuple)):
            v = json.dumps(list(v))
        if f == "editorial":
            v = 1 if v else 0
        values.append(v)

    with _lock, connect() as conn:
        try:
            cur = conn.execute(
                f"INSERT INTO documents ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
                values,
            )
            return int(cur.lastrowid), True
        except sqlite3.IntegrityError:
            row = conn.execute(
                "SELECT id FROM documents WHERE (channel_id=? AND message_id=?) "
                "OR (file_unique_id IS NOT NULL AND file_unique_id=?)",
                (doc.get("channel_id"), doc.get("message_id"), doc.get("file_unique_id")),
            ).fetchone()
            return (int(row["id"]) if row else None), False


_COLUMNS = {
    "channel_id", "channel_title", "message_id", "message_date", "file_unique_id",
    "file_name", "file_size", "publication", "editions", "editorial", "score",
    "issue_date", "edition_date", "page_count", "download_count",
    "snippet", "saved_path", "r2_key", "status", "error", "source",
}


def update_document(row_id: int, **changes) -> None:
    changes = {k: v for k, v in changes.items() if k in _COLUMNS}
    if not changes:
        return
    if "editions" in changes and isinstance(changes["editions"], (list, tuple)):
        changes["editions"] = json.dumps(list(changes["editions"]))
    if "editorial" in changes:
        changes["editorial"] = 1 if changes["editorial"] else 0
    cols = ", ".join(f"{k}=?" for k in changes)
    with _lock, connect() as conn:
        conn.execute(f"UPDATE documents SET {cols} WHERE id=?", (*changes.values(), row_id))


def get_document(row_id: int) -> dict | None:
    with _lock, connect() as conn:
        row = conn.execute("SELECT * FROM documents WHERE id=?", (row_id,)).fetchone()
    return dict(row) if row else None


def find_by_message(channel_id: int, message_id: int) -> dict | None:
    with _lock, connect() as conn:
        row = conn.execute(
            "SELECT * FROM documents WHERE channel_id=? AND message_id=?",
            (channel_id, message_id),
        ).fetchone()
    return dict(row) if row else None


def find_by_file_id(file_unique_id: str) -> dict | None:
    if not file_unique_id:
        return None
    with _lock, connect() as conn:
        row = conn.execute(
            "SELECT * FROM documents WHERE file_unique_id=?",
            (file_unique_id,),
        ).fetchone()
    return dict(row) if row else None


def rows(edition_date: str | None = None) -> list[dict]:
    with _lock, connect() as conn:
        if edition_date:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM documents WHERE edition_date=? OR (edition_date IS NULL AND issue_date=?) "
                    "ORDER BY message_date DESC",
                    (edition_date, edition_date),
                )
            ]
        return [dict(r) for r in conn.execute("SELECT * FROM documents ORDER BY message_date DESC")]


def increment_downloads(row_id: int) -> None:
    with _lock, connect() as conn:
        conn.execute(
            "UPDATE documents SET download_count = COALESCE(download_count, 0) + 1 WHERE id=?",
            (row_id,),
        )


def purge_other_days(keep_date: str) -> dict:
    """Remove rows, local PDF files, and R2 objects not belonging to `keep_date` (YYYY-MM-DD)."""
    removed_rows = 0
    removed_files = 0
    stale_r2_keys: list[str] = []
    with _lock, connect() as conn:
        stale = conn.execute(
            "SELECT id, saved_path, r2_key FROM documents WHERE COALESCE(edition_date, issue_date, '') != ?",
            (keep_date,),
        ).fetchall()
        for r in stale:
            sp = r["saved_path"]
            if sp:
                p = Path(sp)
                if p.exists():
                    try:
                        p.unlink()
                        removed_files += 1
                    except Exception:
                        pass
            if r["r2_key"]:
                stale_r2_keys.append(r["r2_key"])
            conn.execute("DELETE FROM documents WHERE id=?", (r["id"],))
            removed_rows += 1
        keep_paths = {
            str(Path(r["saved_path"]).resolve())
            for r in conn.execute("SELECT saved_path FROM documents WHERE saved_path IS NOT NULL").fetchall()
            if r["saved_path"]
        }
    if stale_r2_keys and settings.has_r2:
        try:
            from . import r2

            r2.delete_keys(stale_r2_keys)
        except Exception:
            pass
    if settings.pdf_dir.exists():
        for f in list(settings.pdf_dir.rglob("*.pdf")):
            if str(f.resolve()) not in keep_paths:
                try:
                    f.unlink()
                    removed_files += 1
                except Exception:
                    pass
        for d in sorted(settings.pdf_dir.rglob("*"), reverse=True):
            if d.is_dir():
                try:
                    d.rmdir()
                except Exception:
                    pass
    return {"removed_rows": removed_rows, "removed_files": removed_files}


def pending_mtproto() -> list[dict]:
    with _lock, connect() as conn:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM documents WHERE status IN ('needs_mtproto', 'too_large') "
                "ORDER BY message_date DESC"
            )
        ]


def stats() -> dict:
    with _lock, connect() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM documents").fetchone()["c"]
        matched = conn.execute(
            "SELECT COUNT(*) c FROM documents WHERE publication IS NOT NULL"
        ).fetchone()["c"]
        by_pub = {
            r["publication"] or "unmatched": r["c"]
            for r in conn.execute(
                "SELECT publication, COUNT(*) c FROM documents "
                "WHERE publication IS NOT NULL GROUP BY publication ORDER BY c DESC"
            )
        }
        by_status = {
            r["status"]: r["c"]
            for r in conn.execute("SELECT status, COUNT(*) c FROM documents GROUP BY status")
        }
    return {"total": total, "matched": matched, "by_publication": by_pub, "by_status": by_status}


def message_link(channel_id: int, message_id: int) -> str | None:
    """t.me/c/<internal id>/<msg> works for members of private channels."""
    if not channel_id:
        return None
    internal = str(abs(channel_id))
    if internal.startswith("100"):
        internal = internal[3:]
    return f"https://t.me/c/{internal}/{message_id}"


def build_report() -> tuple[dict, str]:
    all_rows = rows()
    matched = [r for r in all_rows if r.get("publication")]
    unmatched = [
        r for r in all_rows
        if not r.get("publication") and r.get("status") == "saved"
    ]
    for r in all_rows:
        r["link"] = message_link(r["channel_id"], r["message_id"])

    grouped: dict[str, list[dict]] = {}
    for r in matched:
        grouped.setdefault(r["publication"], []).append(r)

    data = {
        "generated_at": _now(),
        "since": settings.since_date.isoformat(),
        "stats": stats(),
        "matched": grouped,
        "unmatched": unmatched,
    }

    lines = [
        "# Newspaper PDF index",
        "",
        f"Generated: {data['generated_at']}  ",
        f"Scanning since: {data['since']}  ",
        f"Channels: {', '.join(settings.channels) or '(none configured)'}",
        "",
        f"**{len(matched)} matched / {len(all_rows)} PDFs seen**",
        "",
    ]
    for pub in sorted(grouped):
        items = grouped[pub]
        lines.append(f"## {pub} — {len(items)}")
        lines.append("")
        lines.append("| Issue date | Edition | Editorial | Size | File | Link |")
        lines.append("|---|---|---|---|---|---|")
        for r in items:
            size = f"{(r.get('file_size') or 0) / 1_048_576:.1f} MB"
            eds = ", ".join(json.loads(r.get("editions") or "[]")) or "—"
            lines.append(
                f"| {r.get('issue_date') or '—'} | {eds} | "
                f"{'yes' if r.get('editorial') else '—'} | {size} | "
                f"{r.get('file_name') or '—'} | {r.get('link') or '—'} |"
            )
        lines.append("")

    problems = [
        r for r in all_rows
        if r.get("status") in ("needs_mtproto", "too_large", "no_text", "failed")
    ]
    if problems:
        lines += ["## Needs attention", "", "| Status | File | Channel | Link |", "|---|---|---|---|"]
        for r in problems:
            lines.append(
                f"| {r['status']} | {r.get('file_name') or '—'} | "
                f"{r.get('channel_title') or r.get('channel_id')} | {r.get('link') or '—'} |"
            )
        lines.append("")

    if unmatched:
        lines += [f"## Unmatched PDFs — {len(unmatched)}", ""]
        for r in unmatched[:200]:
            lines.append(f"- {r.get('file_name') or '—'} ({r.get('channel_title') or '?'})")
        lines.append("")

    return data, "\n".join(lines)
