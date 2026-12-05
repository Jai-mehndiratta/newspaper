"""MTProto (user session) side: historical backfill + fetching files the bot cannot.

Run from the web app via POST /admin/backfill or as a CLI:
    python -m app.backfill --since 2026-01-01
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import time as _time
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.functions.chatlists import CheckChatlistInviteRequest, JoinChatlistInviteRequest

from . import matcher, pipeline, store
from .config import IST, settings, today_ist

log = logging.getLogger("backfill")

# Known city/region tokens that are NOT Delhi/Mumbai, used to skip unwanted regional editions pre-download
_OTHER_EDITIONS = {
    "pune", "lucknow", "jaipur", "chandigarh", "kolkata", "kochi", "hyderabad", "goa",
    "chennai", "bhopal", "ahmedabad", "bangalore", "bengaluru", "patna", "siliguri",
    "bhubaneswar", "visakhapatnam", "vishakapatnam", "vijayawada", "tirupati", "kozhikode",
    "madurai", "coimbatore", "mysuru", "mangaluru", "hubballi", "belagavi", "varanasi",
    "ranchi", "rajasthan", "punjab", "patiala", "noida", "navi mumbai", "ludhiana",
    "jammu", "jalandhar", "haryana", "gurgaon", "amritsar", "uttrakhand", "west up",
    "east up", "thane", "sambalpur", "jeypore", "anantapur", "tadepalligudem", "kottayam",
    "kollam", "kannur", "thiruvananthapuram", "dharmapuri", "nagapattinam", "villupuram",
    "vellore", "tirunelveli", "tiruchy", "tiruchirappalli", "trichy", "vizag", "rajahmundry",
    "nellore", "karimnagar", "ananthapur", "mangalore", "hubli", "belgaum", "kalaburagi",
    "shivamogga", "salem", "erode", "thrissur", "palakkad", "malappuram", "amaravati",
    "nagercoil", "puducherry", "pondicherry",
}

_NON_WANTED_PAPERS = (
    "usa today", "new york times", "nyt ", "washington post", "boston globe",
    "chicago tribune", "los angeles times", "globe and mail", "guardian", "independent",
    "the times uk", "the-times-uk", "i newspaper", "daily news", "ft uk", "ft me",
    "ft europe", "ft asia", "kurukshetra", "anandabazar", "eisamay", "lokmat",
    "loksatta", "mumbai samachar", "punjab kesari", "nbt ", "amar ujala",
    "hindustan hindi", "hindustan delhi", "hindustan mumbai", "jansatta", "pioneer ", "tribune", "millennium post",
    "free press", "fpj ", "statesman", "asian age", "mumbai mirror", "ahmedabad mirror",
    "bangalore mirror", "the goan", "haribhumi", "हरिभूमि", "nie ", "_nie_", "dc tabloid", "_dc_",
    "daily vocabulary", "the telegraph", "newsweek", "moneyweek", "national geographic",
    "cricket today", "review of books", "all about history", "discovery of bharat",
    "enterprise it", "corporate tycoons", "yojana", "pratiyogita",
    "newspapers list", "newspaper list", "magazines list", "magazine list", "paid newspapers",
    "daily guardian", "hindi editorial", "hindi editorials",
)

_NON_NEWS_CHANNELS = (
    "international newspapers",
    "magazine",
    "magzine",
    "cuet",
    "newspaper words",
    "study notes",
)


def _should_skip_prefilter(meta: dict, since: date, until: date | None) -> str | None:
    """Fast metadata check before downloading large PDFs."""
    fn = meta.get("file_name") or ""
    norm_fn = matcher.normalise(fn)
    words = set(norm_fn.replace("-", " ").replace("_", " ").split())

    if until and since == until:
        fn_date = matcher.detect_issue_date(fn)
        if fn_date and fn_date != since.isoformat():
            return f"filename date {fn_date} != {since.isoformat()}"

    wanted_editions = {matcher.normalise(e) for e in settings.editions if e.strip()}
    if wanted_editions:
        has_wanted_ed = any(e in words for e in wanted_editions)
        has_other_ed = any(
            (c in norm_fn if " " in c else c in words)
            for c in _OTHER_EDITIONS
            if c not in wanted_editions
        )
        if has_other_ed and not has_wanted_ed:
            return "non-wanted city edition"

    if not settings.include_supplements:
        if any(tok in words for tok in ("brunch", "lounge")):
            return "supplement"
        if any(tok in words for tok in ("school", "city")) and "ht" in words:
            return "supplement"
        if "wealth" in words and "et" in words:
            return "supplement"

    if settings.wanted:
        ch_norm = matcher.normalise(meta.get("channel_title") or "")
        if any(bad in ch_norm for bad in _NON_NEWS_CHANNELS):
            return "non-newspaper channel"
        if any(p in norm_fn for p in _NON_WANTED_PAPERS) and not matcher.classify("", fn).matched:
            return "non-wanted publication"
        if "hindi" in words and any(tok in words for tok in ("editorial", "editorials")) and "english" not in words:
            return "non-wanted publication"

    return None


def extract_addlist_slug(raw: str) -> str | None:
    t = raw.strip().replace("https://", "").replace("http://", "")
    if t.startswith("telegram.me/"):
        t = "t.me/" + t[len("telegram.me/"):]
    if t.startswith("t.me/addlist/"):
        slug = t[len("t.me/addlist/"):].strip("/").split("/")[0].split("?")[0]
        return slug or None
    return None


def resolve_target(raw: str) -> str | int:
    t = raw.strip()
    if not t:
        raise ValueError("empty channel")
    t = t.replace("https://", "").replace("http://", "")
    if t.startswith("telegram.me/"):
        t = "t.me/" + t[len("telegram.me/"):]
    if t.startswith("t.me/"):
        path = t[len("t.me/"):].strip("/")
        if path.startswith("+"):
            raise ValueError(
                "invite links (t.me/+...) cannot be resolved by an account that has not joined. "
                "Join the channel once, then use the numeric t.me/c/<id> form or @username."
            )
        if path.startswith("c/"):
            channel_id = path[2:].split("/")[0]
            return int(f"-100{channel_id}")
        if path.startswith("s/"):
            path = path[2:]
        return "@" + path.split("/")[0]
    return t if t.startswith("@") else t


def _pdf_meta(message, channel) -> dict | None:
    doc = getattr(message, "document", None)
    if not doc:
        return None
    name = ""
    for attr in doc.attributes:
        candidate = getattr(attr, "file_name", None)
        if candidate:
            name = candidate
            break
    mime = getattr(doc, "mime_type", "") or ""
    if not pipeline.looks_like_pdf(name, mime):
        return None
    return {
        "channel_id": channel.id,
        "channel_title": getattr(channel, "title", None),
        "message_id": message.id,
        "message_date": message.date.isoformat() if message.date else "",
        "file_unique_id": f"{doc.id}",
        "file_name": name or f"document_{message.id}.pdf",
        "file_size": getattr(doc, "size", None),
        "caption": getattr(message, "message", "") or "",
    }


async def _download(client: TelegramClient, message) -> bytes | None:
    try:
        data = await client.download_media(message, file=bytes)
        return data if isinstance(data, (bytes, bytearray)) else None
    except Exception:
        log.exception("download failed for message %s", getattr(message, "id", "?"))
        return None


async def _download_to_file(client: TelegramClient, message, dest: Path) -> Path | None:
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        out = await client.download_media(message, file=str(dest))
        if out and Path(out).exists():
            return Path(out)
        dest.unlink(missing_ok=True)
        return None
    except Exception:
        dest.unlink(missing_ok=True)
        log.exception("download failed for message %s", getattr(message, "id", "?"))
        return None


def _report_line(result: dict, meta: dict) -> str | None:
    if result.get("skipped"):
        return None
    match = result.get("match") or {}
    name = meta.get("file_name") or "?"
    if match.get("matched"):
        eds = ", ".join(match.get("editions") or []) or "—"
        return (
            f"✅ <b>{match['publication']}</b> · {match.get('issue_date') or 'date?'} · "
            f"{eds}\n<code>{name}</code>"
        )
    if result.get("status") == "no_text":
        return f"⚠️ scanned PDF (no text layer): <code>{name}</code>"
    return None


async def _resolve_targets(
    client: TelegramClient, targets: list[str], join_addlist: bool = False
) -> tuple[list, int]:
    """Expand @usernames, t.me/... links, and t.me/addlist/... folder links into Telethon entities."""
    entities: list = []
    seen_ids: set[int] = set()
    errors = 0

    def _add(ent) -> None:
        eid = getattr(ent, "id", None)
        if eid is not None and eid in seen_ids:
            return
        if eid is not None:
            seen_ids.add(eid)
        entities.append(ent)

    for raw in targets:
        slug = extract_addlist_slug(raw)
        if slug:
            try:
                invite = await client(CheckChatlistInviteRequest(slug=slug))
                chats = list(getattr(invite, "chats", None) or [])
                if join_addlist:
                    peers_to_join = list(
                        getattr(invite, "missing_peers", None)
                        or getattr(invite, "peers", None)
                        or []
                    )
                    if peers_to_join:
                        input_peers = []
                        for p in peers_to_join:
                            try:
                                input_peers.append(await client.get_input_entity(p))
                            except Exception:
                                pass
                        if input_peers:
                            await client(JoinChatlistInviteRequest(slug=slug, peers=input_peers))
                for chat in chats:
                    _add(chat)
                log.info("expanded addlist %s -> %d chats", slug, len(chats))
            except Exception as exc:
                errors += 1
                log.warning("cannot resolve addlist %s: %s", raw, exc)
            continue

        try:
            entity = await client.get_entity(resolve_target(raw))
            _add(entity)
        except Exception as exc:
            errors += 1
            log.warning("cannot resolve %s: %s", raw, exc)

    return entities, errors


def _edition_key(meta: dict, single_day: str | None = None) -> tuple | None:
    """Group key (publication, editions, variant) so we only download 1 copy per edition."""
    fn = meta.get("file_name") or ""
    m = matcher.classify("", fn)
    if not m.matched:
        return None
    fn_l = fn.lower()
    variant = ""
    if "hindi" in fn_l:
        variant = "hindi"
    elif "school" in fn_l:
        variant = "school"
    elif "city" in fn_l:
        variant = "city"
    dt = single_day or m.issue_date or meta.get("message_date", "")[:10]
    return (m.publication, tuple(sorted(m.editions)) or ("-",), variant, dt)


async def run_backfill(
    since: date | None = None,
    until: date | None = None,
    targets: list[str] | None = None,
    join_addlist: bool = False,
    concurrency: int | None = None,
    on_processed=None,
    highwater: dict[int, int] | None = None,
    quiet_until: dict[int, float] | None = None,
) -> dict:
    if not settings.has_user_session:
        raise RuntimeError("TELEGRAM_SESSION / API_ID / API_HASH are not configured")
    if since is None and until is None and settings.rolling_today_only:
        since = until = today_ist()
        store.purge_other_days(since.isoformat())
    else:
        since = since or settings.since_date
        until = until or settings.until_date
    targets = targets or settings.channels
    concurrency = concurrency or settings.download_concurrency
    since_dt = datetime.combine(since, time.min, tzinfo=IST)
    until_dt = datetime.combine(until + timedelta(days=1), time.min, tzinfo=IST) if until else None
    max_bytes = settings.max_file_mb * 1024 * 1024 if settings.max_file_mb else 0

    seen = {"channels": 0, "pdfs": 0, "matched": 0, "skipped": 0, "errors": 0}
    seen_file_ids: set[str] = set()
    existing_editions: set[tuple] = set()
    if until and since == until:
        for row in store.rows(edition_date=since.isoformat()):
            if row.get("status") in ("saved", "no_text") and row.get("publication"):
                k = _edition_key(row, single_day=since.isoformat())
                if k:
                    existing_editions.add(k)
    candidates: list[tuple[dict, object]] = []
    best_by_edition: dict[tuple, tuple[int, dict, object]] = {}
    lines: list[str] = []

    client = TelegramClient(StringSession(settings.session), settings.api_id, settings.api_hash)
    await client.connect()
    if not await client.is_user_authorized():
        await client.disconnect()
        raise RuntimeError("session is not authorised - regenerate it with scripts/login.py")
    try:
        entities, resolve_errors = await _resolve_targets(client, targets, join_addlist=join_addlist)
        seen["errors"] += resolve_errors

        now_mono = _time.monotonic()
        scan_sem = asyncio.Semaphore(4)

        async def _scan_channel(entity) -> None:
            cid = getattr(entity, "id", None)
            title = getattr(entity, "title", None) or getattr(entity, "username", None) or cid or "?"
            ch_norm = matcher.normalise(str(title))
            if settings.wanted and any(bad in ch_norm for bad in _NON_NEWS_CHANNELS):
                return
            if quiet_until is not None and cid is not None and now_mono < quiet_until.get(cid, 0.0):
                return

            seen["channels"] += 1
            min_id = highwater.get(cid, 0) if (highwater is not None and cid is not None) else 0
            max_seen_id = min_id
            got_any_since = False
            latest_msg_dt = None
            iter_kwargs: dict = {"offset_date": until_dt}
            if min_id > 0:
                iter_kwargs["min_id"] = min_id

            try:
                async with scan_sem:
                    async for message in client.iter_messages(entity, **iter_kwargs):
                        if message.id and message.id > max_seen_id:
                            max_seen_id = message.id
                        if message.date and latest_msg_dt is None:
                            latest_msg_dt = message.date.astimezone(IST)
                        if until_dt and message.date and message.date >= until_dt:
                            continue
                        if message.date and message.date < since_dt:
                            break
                        got_any_since = True
                        meta = _pdf_meta(message, entity)
                        if not meta:
                            continue
                        seen["pdfs"] += 1
                        fid = meta.get("file_unique_id") or ""
                        if fid and (fid in seen_file_ids or store.find_by_file_id(fid)):
                            seen["skipped"] += 1
                            continue
                        if store.find_by_message(int(meta["channel_id"]), int(meta["message_id"])):
                            seen["skipped"] += 1
                            continue
                        if _should_skip_prefilter(meta, since, until):
                            seen["skipped"] += 1
                            continue
                        if fid:
                            seen_file_ids.add(fid)
                        if max_bytes and (meta.get("file_size") or 0) > max_bytes:
                            pipeline.register(meta, "too_large", f"over MAX_FILE_MB={settings.max_file_mb}")
                            continue
                        if until and since == until:
                            meta["edition_date"] = since.isoformat()

                        ed_key = _edition_key(meta, single_day=since.isoformat() if until and since == until else None)
                        if ed_key is not None and ed_key in existing_editions:
                            seen["skipped"] += 1
                            continue
                        size = meta.get("file_size") or 0
                        if ed_key is None:
                            candidates.append((meta, message))
                        else:
                            prev = best_by_edition.get(ed_key)
                            if prev is None:
                                best_by_edition[ed_key] = (size, meta, message)
                            elif size and (prev[0] == 0 or size < prev[0]):
                                seen["skipped"] += 1
                                best_by_edition[ed_key] = (size, meta, message)
                            else:
                                seen["skipped"] += 1
            except Exception as exc:
                seen["errors"] += 1
                log.warning("failed reading %s: %s", title, exc)
                return

            if highwater is not None and cid is not None and max_seen_id > 0:
                highwater[cid] = max_seen_id
            if quiet_until is not None and cid is not None and not got_any_since and min_id == 0:
                # Channels inactive for >7 days only need a periodic check every 30 min
                if latest_msg_dt is None or (since_dt - latest_msg_dt) > timedelta(days=7):
                    quiet_until[cid] = now_mono + 1800.0

        # Phase 1: scan active news channels concurrently
        await asyncio.gather(*(_scan_channel(ent) for ent in entities))

        # Download known matched newspapers FIRST (smallest first), then any ambiguous PDFs
        matched_list = sorted(
            [(meta, msg) for _, meta, msg in best_by_edition.values()],
            key=lambda x: x[0].get("file_size") or 0,
        )
        to_download = matched_list + candidates
        total_mb = sum((m.get("file_size") or 0) for m, _ in to_download) / 1_048_576
        log.info(
            "selected %d PDFs (%.1f MB) from %d seen (%d skipped)",
            len(to_download), total_mb, seen["pdfs"], seen["skipped"],
        )

        # Phase 2: concurrent disk-streamed downloads + non-blocking PDF processing
        sem = asyncio.Semaphore(max(1, concurrency))
        tmp_dir = settings.data_dir / "_tmp"

        async def _worker(meta: dict, message) -> None:
            tmp_path = tmp_dir / f"{meta['channel_id']}_{meta['message_id']}.pdf"
            async with sem:
                saved_tmp = await _download_to_file(client, message, tmp_path)
            if saved_tmp is None:
                pipeline.register(meta, "failed", "download failed")
                seen["errors"] += 1
                return
            result = await asyncio.to_thread(pipeline.process_file, meta, saved_tmp, "backfill")
            if on_processed is not None:
                on_processed()
            if (result.get("match") or {}).get("matched"):
                seen["matched"] += 1
            line = _report_line(result, meta)
            if line:
                lines.append(line)

        await asyncio.gather(*(_worker(meta, msg) for meta, msg in to_download))
    finally:
        await client.disconnect()

    return {
        "since": since.isoformat(),
        "until": until.isoformat() if until else None,
        "seen": seen,
        "lines": lines,
    }


async def fetch_pending() -> dict:
    """Download files the bot could not get (over 20 MB) using the user session."""
    if not settings.has_user_session:
        raise RuntimeError("TELEGRAM_SESSION / API_ID / API_HASH are not configured")
    pending = store.pending_mtproto()
    done = failed = 0
    client = TelegramClient(StringSession(settings.session), settings.api_id, settings.api_hash)
    await client.connect()
    try:
        for row in pending:
            try:
                entity = await client.get_entity(int(row["channel_id"]))
                message = await client.get_messages(entity, ids=int(row["message_id"]))
                if not message or not message.document:
                    store.update_document(row["id"], status="failed", error="message gone")
                    failed += 1
                    continue
                data = await _download(client, message)
                if not data:
                    failed += 1
                    continue
                meta = _pdf_meta(message, entity) or {}
                meta["file_unique_id"] = row.get("file_unique_id")
                pipeline.process(meta, data, source="mtproto")
                done += 1
            except Exception as exc:
                log.exception("pending fetch failed for row %s", row["id"])
                store.update_document(row["id"], status="failed", error=str(exc)[:400])
                failed += 1
    finally:
        await client.disconnect()
    return {"pending": len(pending), "downloaded": done, "failed": failed}


async def _cli() -> None:
    logging.basicConfig(level=logging.INFO)
    store.init_db()
    parser = argparse.ArgumentParser(description="Backfill PDFs from Telegram channels")
    parser.add_argument("--since", help="YYYY-MM-DD (default: SINCE_DATE)")
    parser.add_argument("--until", help="YYYY-MM-DD inclusive upper bound (default: UNTIL_DATE)")
    parser.add_argument("--date", help="YYYY-MM-DD single day (sets both --since and --until)")
    parser.add_argument("--join-addlist", action="store_true", help="join chats in t.me/addlist links")
    parser.add_argument("--pending", action="store_true", help="only fetch pending large files")
    args = parser.parse_args()
    if args.pending:
        print(await fetch_pending())
        return
    if args.date:
        since = until = date.fromisoformat(args.date)
    else:
        since = date.fromisoformat(args.since) if args.since else None
        until = date.fromisoformat(args.until) if args.until else None
    result = await run_backfill(since=since, until=until, join_addlist=args.join_addlist)
    print(f"channels={result['seen']['channels']} pdfs={result['seen']['pdfs']} "
          f"matched={result['seen']['matched']} errors={result['seen']['errors']}")


if __name__ == "__main__":
    asyncio.run(_cli())
