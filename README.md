# The Morning Stand — Automated Telegram Newspaper Stand

A self-hosted digital newsstand (**FastAPI + Telethon + Render + optional Cloudflare Worker & R2**) that monitors your Telegram newspaper channels, filters out junk/wrong editions *before* downloading, classifies publications and editions from filenames + the first 2 PDF pages, and presents today's newspapers in a clean browser reader.

---

## Quick Start with an AI Agent (Recommended)

If you forked or cloned this repository and want an AI coding agent (Antigravity, Claude Code, Codex, Cursor, etc.) to set up and host everything for you:

1. Open this folder in your agent and tell it:
   > **"Read `AGENTS.md` and deploy The Morning Stand using my Telegram, GitHub, Render, and Cloudflare accounts."**
2. Provide your credentials only when prompted (`TELEGRAM_API_ID` / `TELEGRAM_API_HASH` from `my.telegram.org`, interactive OTP for `scripts/login.py`, `CHANNELS`, and Render/Cloudflare login).

See [`AGENTS.md`](AGENTS.md) for the exact step-by-step agent playbook and safety rules.

---

## Features

- **Rolling Today's Stand (`ROLLING_TODAY_ONLY=true`):** Automatically clears previous IST dates at midnight IST (`+05:30`) and keeps only today's issues fresh on screen.
- **Pre-download smart filtering (`app/backfill.py`):**
  - Skips non-wanted city editions (`EDITIONS=Delhi,Mumbai`), non-news/magazine channels, supplements (`INCLUDE_SUPPLEMENTS=false`), promo `*list.pdf` files, and oversized PDFs (`MAX_FILE_MB=200`) before downloading bytes.
  - Deduplicates across multiple channels and picks the smallest clean copy per `(publication, edition, variant, date)`.
- **Unicode + Hindi/English masthead matcher (`app/matcher.py`):** Supports superscript dates (`⁰⁵¹²²⁰²⁶`), short `dd-mm` dates, filename-first date precedence, and Devanagari titles (*Dainik Jagran*, *Dainik Bhaskar*).
- **Fast incremental sync (`app/main.py`):** Concurrent channel scans with per-channel `min_id` highwater marks and adaptive polling (90s during `05:00–11:59 IST`, 3m otherwise).
- **Zero-sleep Free Render + edge PDF cache (`cloudflare/`):** Optional Cloudflare Worker reverse proxy + `*/10 * * * *` cron trigger keeps Render Free awake and caches viewed PDFs at the edge.

---

## Manual Setup (10 Minutes)

### 1. Local install & offline verification
```bash
python -m venv .venv
# Windows: .venv\Scripts\python.exe   |   macOS/Linux: .venv/bin/python
<py> -m pip install -r requirements.txt
<py> scripts/selftest.py
<py> scripts/check_setup.py
```

### 2. Telegram session setup
1. Get `TELEGRAM_API_ID` and `TELEGRAM_API_HASH` from [my.telegram.org](https://my.telegram.org) (*API development tools*).
2. Copy `.env.example` to `.env` and fill in `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, and `CHANNELS` (e.g. a `t.me/addlist/<slug>`, `@channel`, or `t.me/<name>`).
3. Run the interactive login once locally (prompts for phone, OTP code, and 2FA password):
   ```bash
   <py> scripts/login.py
   ```
   This saves your private `TELEGRAM_SESSION` and `OWNER_CHAT_ID` to `.env`.
4. Run locally to verify:
   ```bash
   <py> -m uvicorn app.main:app --reload --port 8000
   ```
   Visit `http://127.0.0.1:8000/`, `/health`, and `/report.md`.

> **Important:** Do not run your local `.env` session simultaneously while Render is actively syncing with the same `TELEGRAM_SESSION`—Telegram will revoke concurrent sessions on different IPs (`AuthKeyDuplicatedError`).

### 3. Deploy to Render (`render.yaml`)
1. Push your fork/clone to GitHub (**`.env` is gitignored — never commit secrets**).
2. In Render: **New → Blueprint** → pick your repository.
3. Fill in the `sync: false` environment variables in Render Dashboard:
   - `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_SESSION`
   - `CHANNELS`
   - `APP_BASE_URL` (`https://<your-render-service>.onrender.com`)
   - Optional: `TELEGRAM_BOT_TOKEN`, `OWNER_CHAT_ID`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`
4. Verify once live:
   ```bash
   <py> scripts/check_setup.py --url https://<your-render-service>.onrender.com
   ```

### 4. Deploy Cloudflare Worker (Recommended on Free Render)
Render's Free plan sleeps after 15 minutes of inactivity and wipes `/tmp/newspaper_data` on restart. Deploy the Worker in `cloudflare/` to keep Render awake 24/7 (`*/10 * * * *`) and cache PDF views:

1. Edit `cloudflare/wrangler.toml` and set `ORIGIN` to your Render URL:
   ```toml
   [vars]
   ORIGIN = "https://<your-render-service>.onrender.com"
   ```
2. Deploy:
   ```bash
   cd cloudflare
   npx wrangler login
   npx wrangler deploy
   ```
3. Verify the Worker URL:
   ```bash
   <py> scripts/check_setup.py --url https://<your-worker>.<your-subdomain>.workers.dev
   ```

---

## Repository Structure

```
AGENTS.md                 AI-agent step-by-step deployment & troubleshooting guide
app/
  config.py               Environment configuration & IST helpers
  matcher.py              Unicode/Devanagari normalisation, publication/edition/date scoring
  backfill.py             MTProto pre-filter, dedupe, concurrent channel scanner & downloader
  pipeline.py             First-2-page PDF extraction, classification, local/R2 storage
  store.py                SQLite index, R2 snapshot backup/restore, Markdown/JSON report builder
  botapi.py               Optional Telegram Bot API client (webhook & owner notifications)
  main.py                 FastAPI app, adaptive internal scheduler, PDF reader & admin routes
  r2.py                   Optional Cloudflare R2 (S3-compatible) storage client
  static/                 Frontend HTML UI + Morning Stand favicon
cloudflare/
  worker.js               Reverse proxy + edge PDF cache + 10-min Render keepalive cron
  wrangler.toml           Wrangler config + cron trigger (`*/10 * * * *`)
scripts/
  login.py                Generates TELEGRAM_SESSION StringSession locally
  selftest.py             Zero-credential offline pipeline test
  check_setup.py          Pre-flight env check & live deployment verifier
render.yaml               Render Blueprint (Python 3.12.7 web service)
.env.example              Template for all required and optional environment variables
```

---

## Environment Variables

| Variable | Required | Default / Notes |
|---|---|---|
| `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` | Yes | From `my.telegram.org` |
| `TELEGRAM_SESSION` | Yes | Generated once via `scripts/login.py` (**keep secret**) |
| `CHANNELS` | Yes | Comma-separated `@username`, `t.me/...`, `t.me/addlist/...`, or `t.me/c/<id>` |
| `APP_BASE_URL` | Recommended | Your Render URL (`https://<service>.onrender.com`) |
| `ADMIN_TOKEN` | Recommended | Protects `/admin/*` endpoints (auto-generated in `render.yaml`) |
| `ROLLING_TODAY_ONLY` | No | `true` (purges old days at midnight IST) |
| `SYNC_INTERVAL_MINUTES` | No | `2` in `render.yaml` (caps at `90s` in morning IST, `180s` rest of day) |
| `DOWNLOAD_CONCURRENCY` | No | `3` in `render.yaml` |
| `EDITIONS` | No | `Delhi,Mumbai` |
| `WANTED` | No | 12 default publications (see `app/config.py`) |
| `INCLUDE_SUPPLEMENTS` | No | `false` |
| `MAX_FILE_MB` | No | `200` |
| `R2_*` | No | Optional Cloudflare R2 storage (`R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`, `R2_KEEP_LOCAL`) |
| `TELEGRAM_BOT_TOKEN` / `OWNER_CHAT_ID` | No | Optional Bot webhook & Telegram sync summaries |

---

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/` | Web UI (*The Morning Stand*) |
| `GET` | `/api/stand` | Live JSON payload driving the frontend |
| `GET` | `/api/pdfs/{id}/view.pdf` | Inline PDF viewer stream (or R2 redirect) |
| `GET` | `/api/pdfs/{id}/download.pdf` | Attachment PDF download |
| `GET` | `/report.md` / `/report.json` | Detailed diagnostic report (matched, `needs attention`, unmatched) |
| `GET` | `/health` | Config & sync status JSON (also pinged by Cloudflare Cron) |
| `POST` | `/admin/backfill` | Trigger sync manually (`X-Admin-Token`) |
| `GET` | `/admin/status` | View sync state & DB counts (`X-Admin-Token`) |

Respect Telegram's terms and only pull from channels you are authorized to access.
