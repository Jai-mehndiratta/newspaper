"""Runtime configuration. Everything comes from env vars (see .env.example)."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

IST = timezone(timedelta(hours=5, minutes=30))


def today_ist() -> date:
    """Current calendar date in India Standard Time (+05:30)."""
    return datetime.now(IST).date()


def _load_dotenv(path: Path = Path(".env")) -> None:
    """Tiny .env loader so local runs need no extra dependency."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


_load_dotenv()

_READY = False


def _init() -> None:
    global _READY
    if not _READY:
        _load_dotenv()
        _READY = True


def _csv(name: str, default: str = "") -> list[str]:
    raw = os.environ.get(name, default)
    return [p.strip() for p in raw.split(",") if p.strip()]


@dataclass(frozen=True)
class Settings:
    bot_token: str = ""
    api_id: int = 0
    api_hash: str = ""
    session: str = ""
    app_base_url: str = ""
    webhook_secret: str = ""
    admin_token: str = ""
    owner_chat_id: str = ""
    data_dir: Path = Path("./data")
    channels: list[str] = field(default_factory=list)
    since_date: date = date(2026, 1, 1)
    until_date: date | None = None
    rolling_today_only: bool = True
    sync_interval_minutes: int = 10
    download_concurrency: int = 3
    include_supplements: bool = False
    max_file_mb: int = 200
    r2_account_id: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket: str = ""
    r2_keep_local: bool = False
    wanted: list[str] = field(default_factory=list)
    editions: list[str] = field(default_factory=lambda: ["Delhi", "Mumbai"])

    @property
    def has_r2(self) -> bool:
        return bool(
            self.r2_account_id
            and self.r2_access_key_id
            and self.r2_secret_access_key
            and self.r2_bucket
        )

    @property
    def pdf_dir(self) -> Path:
        return self.data_dir / "pdfs"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "index.db"

    @property
    def has_bot(self) -> bool:
        return bool(self.bot_token)

    @property
    def has_user_session(self) -> bool:
        return bool(self.session and self.api_id and self.api_hash)


def _parse_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw.strip())
    except Exception:
        return date(2026, 1, 1)


def _parse_optional_date(raw: str) -> date | None:
    raw = raw.strip()
    if not raw:
        return None
    try:
        return date.fromisoformat(raw)
    except Exception:
        return None


def _parse_bool(raw: str, default: bool = False) -> bool:
    val = raw.strip().lower()
    if not val:
        return default
    return val in ("1", "true", "yes", "on")


def _build() -> Settings:
    _init()
    data_dir = Path(os.environ.get("DATA_DIR", "./data")).expanduser()
    return Settings(
        bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        api_id=int(os.environ.get("TELEGRAM_API_ID") or 0),
        api_hash=os.environ.get("TELEGRAM_API_HASH", "").strip(),
        session=os.environ.get("TELEGRAM_SESSION", "").strip(),
        app_base_url=os.environ.get("APP_BASE_URL", "").rstrip("/"),
        webhook_secret=os.environ.get("WEBHOOK_SECRET", "").strip(),
        admin_token=os.environ.get("ADMIN_TOKEN", "").strip(),
        owner_chat_id=os.environ.get("OWNER_CHAT_ID", "").strip(),
        data_dir=data_dir,
        channels=_csv("CHANNELS"),
        since_date=_parse_date(os.environ.get("SINCE_DATE", "2026-01-01")),
        until_date=_parse_optional_date(os.environ.get("UNTIL_DATE", "")),
        rolling_today_only=_parse_bool(os.environ.get("ROLLING_TODAY_ONLY", "true"), True),
        sync_interval_minutes=max(1, int(os.environ.get("SYNC_INTERVAL_MINUTES") or 10)),
        download_concurrency=max(1, int(os.environ.get("DOWNLOAD_CONCURRENCY") or 3)),
        include_supplements=_parse_bool(os.environ.get("INCLUDE_SUPPLEMENTS", "false"), False),
        max_file_mb=int(os.environ.get("MAX_FILE_MB") or 200),
        r2_account_id=os.environ.get("R2_ACCOUNT_ID", "").strip(),
        r2_access_key_id=os.environ.get("R2_ACCESS_KEY_ID", "").strip(),
        r2_secret_access_key=os.environ.get("R2_SECRET_ACCESS_KEY", "").strip(),
        r2_bucket=os.environ.get("R2_BUCKET", "").strip(),
        r2_keep_local=_parse_bool(os.environ.get("R2_KEEP_LOCAL", "false"), False),
        wanted=_csv(
            "WANTED",
            "The Hindu,Indian Express,Economic Times,Times of India,Financial Express,"
            "Business Line,Mint,Business Standard,Hindustan Times,English Editorial,"
            "Dainik Jagran,Dainik Bhaskar",
        ),
        editions=_csv("EDITIONS", "Delhi,Mumbai") or ["Delhi", "Mumbai"],
    )


settings = _build()


def reload() -> Settings:
    global settings
    settings = _build()
    return settings
