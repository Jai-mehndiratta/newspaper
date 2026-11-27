"""Cloudflare R2 (S3-compatible) storage + presigned URL helper."""
from __future__ import annotations

import logging
import re
import threading
from pathlib import Path
from urllib.parse import quote

import boto3
from botocore.config import Config

from .config import settings

log = logging.getLogger("r2")
_lock = threading.Lock()
_client = None
_client_key: tuple[str, str, str] | None = None


def _slug(text: str, limit: int = 70) -> str:
    s = re.sub(r"[^\w.-]+", "_", (text or "").strip())
    return (s[:limit] or "file").strip("._") or "file"


def get_client():
    global _client, _client_key
    if not settings.has_r2:
        raise RuntimeError("Cloudflare R2 is not configured")
    cur_key = (settings.r2_account_id, settings.r2_access_key_id, settings.r2_secret_access_key)
    with _lock:
        if _client is None or _client_key != cur_key:
            _client = boto3.client(
                "s3",
                endpoint_url=f"https://{settings.r2_account_id}.r2.cloudflarestorage.com",
                aws_access_key_id=settings.r2_access_key_id,
                aws_secret_access_key=settings.r2_secret_access_key,
                region_name="auto",
                config=Config(signature_version="s3v4"),
            )
            _client_key = cur_key
        return _client


def object_key(edition_date: str, publication: str | None, filename: str, message_id: int) -> str:
    pub = _slug(publication or "unsorted", limit=40)
    name = _slug(filename or f"doc_{message_id}", limit=80)
    if not name.lower().endswith(".pdf"):
        name += ".pdf"
    return f"pdfs/{edition_date}/{pub}/{message_id}_{name}"


def upload_file(local_path: Path, key: str, content_type: str = "application/pdf") -> str:
    client = get_client()
    client.upload_file(
        str(local_path),
        settings.r2_bucket,
        key,
        ExtraArgs={"ContentType": content_type},
    )
    return key


def download_file(key: str, dest_path: Path) -> bool:
    """Download an object from R2 to `dest_path`. Returns False if missing."""
    from botocore.exceptions import ClientError

    client = get_client()
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest_path.with_suffix(".r2tmp")
    try:
        client.download_file(settings.r2_bucket, key, str(tmp))
        tmp.replace(dest_path)
        return True
    except ClientError as exc:
        tmp.unlink(missing_ok=True)
        code = (exc.response or {}).get("Error", {}).get("Code", "")
        if code in ("404", "NoSuchKey"):
            return False
        raise
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def presigned_url(key: str, filename: str, inline: bool = False, expires_in: int = 300) -> str:
    client = get_client()
    disp = "inline" if inline else "attachment"
    ascii_name = filename.encode("ascii", "ignore").decode("ascii").replace('"', "") or "newspaper.pdf"
    if not ascii_name.lower().endswith(".pdf"):
        ascii_name += ".pdf"
    encoded = quote(filename, safe="")
    disposition = f"{disp}; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"
    return client.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": settings.r2_bucket,
            "Key": key,
            "ResponseContentType": "application/pdf",
            "ResponseContentDisposition": disposition,
        },
        ExpiresIn=expires_in,
    )


def delete_keys(keys: list[str]) -> int:
    clean = [k for k in keys if k]
    if not clean or not settings.has_r2:
        return 0
    client = get_client()
    deleted = 0
    for i in range(0, len(clean), 1000):
        batch = [{"Key": k} for k in clean[i : i + 1000]]
        resp = client.delete_objects(Bucket=settings.r2_bucket, Delete={"Objects": batch, "Quiet": True})
        deleted += len(batch) - len(resp.get("Errors") or [])
    return deleted
