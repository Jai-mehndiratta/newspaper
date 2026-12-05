# AGENTS.md — Autonomous Deployment Playbook for *The Morning Stand*

This repository is designed so an AI coding agent can set up, configure, deploy, and verify the entire **The Morning Stand** stack end-to-end. The human operator only needs to supply their own credentials/authorization (Telegram login, Render account, and optionally Cloudflare account + GitHub repo).

---

## Architecture Overview

- **Backend & Web UI (`app/`):** FastAPI app + responsive web front-end (`app/static/index.html`) that scans Telegram channels via Telethon (MTProto user session), extracts text from the first 2 pages of PDFs (`pypdf`), classifies publication/edition/date (`app/matcher.py`), downloads only wanted editions (`app/backfill.py`), and serves them via `/`, `/api/stand`, `/api/pdfs/{id}/view.pdf`, and `/report.md`.
- **Hosting (`render.yaml`):** Ready-to-deploy Render Blueprint (`python 3.12.7`, Singapore region, Free plan, ephemeral `/tmp/newspaper_data` storage).
- **Cloudflare Worker (`cloudflare/`, optional on paid Render, strongly recommended on Free Render):**
  - Pings `ORIGIN/health` every 10 minutes (`crons = ["*/10 * * * *"]`) so Render Free never hits its 15-minute idle sleep timeout.
  - Proxies the app cleanly while bypassing edge cache on `/` and `/api/stand` and caching immutable PDF responses (`/api/pdfs/*?v=...`).
- **Cloudflare R2 (optional):** Set `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` to persist PDFs + SQLite snapshots across Render Free restarts.

---

## Critical Safety Rules for Agents

1. **NEVER commit `.env`, `*.session`, `*.db`, or any credential values.** `.gitignore` already excludes them—verify `git status` before every commit/push.
2. **NEVER reuse someone else's `TELEGRAM_SESSION` or run the same `TELEGRAM_SESSION` simultaneously from two IPs.**
   - Using the same `StringSession` concurrently from your local machine while Render is actively syncing causes Telegram `AuthKeyDuplicatedError` and **permanently revokes the session**.
   - Before running `--check-telegram` or any Telethon command locally while Render is running, check `<render_url>/health` and ensure `sync_running` is `false` (or complete local testing *before* deploying `TELEGRAM_SESSION` to Render).
3. **Never guess or bypass interactive Telegram login/2FA.** Always ask the human to run `python scripts/login.py` (or enter the phone/OTP/2FA code interactively).
4. **Never add private channels the user's Telegram account has not joined.** MTProto cannot resolve `t.me/+...` invite links unless the logged-in account joins them (or pass `--join-addlist` on initial `app.backfill` run).

---

## End-to-End Agent Workflow

Follow these steps in order:

### Step 1: Verify Local Environment & Offline Tests
Create/use a Python 3.12+ virtual environment, install dependencies, and verify the pipeline offline:

```bash
python -m venv .venv
# Windows: .venv\Scripts\python.exe   |   macOS/Linux: .venv/bin/python
<py> -m pip install -r requirements.txt
<py> scripts/selftest.py
<py> scripts/check_setup.py
```

Ensure `selftest.py` prints `self-test OK`.

### Step 2: Gather Human Credentials & Generate Telegram Session
Create `.env` from `.env.example` (if not present) and ask the human for:
1. **`TELEGRAM_API_ID`** and **`TELEGRAM_API_HASH`** from `https://my.telegram.org` (*API development tools*).
2. **`CHANNELS`**: Comma-separated Telegram sources to monitor (`t.me/addlist/<slug>`, `@username`, `t.me/<name>`, or `t.me/c/<id>`).
   - *Important:* The Telegram account used below **must already be a member** of any private channels/folders in `CHANNELS` (or run `<py> -m app.backfill --join-addlist` once for addlist links).
3. Have the human run `<py> scripts/login.py` interactively (enters phone number, Telegram OTP code, and 2FA password if enabled). It writes `TELEGRAM_SESSION` and `OWNER_CHAT_ID` to `.env`.
4. *(Optional)* **`TELEGRAM_BOT_TOKEN`** from `@BotFather` for owner sync summaries/bot webhook.

*(Optional local smoke check before deploy)*:
```bash
<py> scripts/check_setup.py --check-telegram
```

### Step 3: Push Code to the User's GitHub Repository
Ensure the repository is pushed cleanly to the user's own GitHub repo (`main` branch) with **no `.env` or local data committed**.

```bash
git status
git push -u origin main
```

### Step 4: Deploy Backend on Render (`render.yaml`)
Using the Render MCP/CLI/API (if connected) or guiding the user via Render Dashboard (**New → Blueprint → connect their GitHub repo**):
1. Deploy from `render.yaml` (`name: morning-stand`, `runtime: python`, `plan: free`).
2. Set the `sync: false` secrets on the Render service from Step 2 (and confirm `APP_BASE_URL` matches the service's assigned `https://<service>.onrender.com` URL):
   - Required: `TELEGRAM_API_ID`, `TELEGRAM_API_HASH`, `TELEGRAM_SESSION`, `CHANNELS`, `APP_BASE_URL`
   - Optional: `TELEGRAM_BOT_TOKEN`, `OWNER_CHAT_ID`, `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`
3. Note: `ADMIN_TOKEN` and `WEBHOOK_SECRET` are auto-generated by `render.yaml` on Blueprint creation (`generateValue: true`).
4. Wait for the Render deploy to become `live`, then verify:
   ```bash
   <py> scripts/check_setup.py --url https://<your-service>.onrender.com
   ```
   Wait until `sync_running=false` and check `<url>/report.md` to confirm publications matched cleanly.

### Step 5: Deploy Cloudflare Worker (`cloudflare/`) — Recommended for Free Render
If using Render Free (or wanting edge PDF caching):
1. Check `cloudflare/wrangler.toml` and set `ORIGIN` under `[vars]` to the exact Render URL from Step 4:
   ```toml
   [vars]
   ORIGIN = "https://<your-service>.onrender.com"
   ```
   *(You can either deploy via Wrangler CLI, Cloudflare Dashboard, or Cloudflare MCP—remember not to leave another person's URL in `wrangler.toml` if pushing back publicly, or deploy via `--var ORIGIN:https://...` / dashboard env var).*
2. Authenticate and deploy from `cloudflare/`:
   ```bash
   cd cloudflare
   npx wrangler login   # or use Cloudflare MCP / API token
   npx wrangler deploy
   ```
3. Confirm in Cloudflare Dashboard or Wrangler that the Cron Trigger **`*/10 * * * *`** is active on the Worker.
4. Verify the Worker URL:
   ```bash
   <py> scripts/check_setup.py --url https://<your-worker>.<your-subdomain>.workers.dev
   ```
   Confirm `/health`, `/favicon.ico` (`200`), `/` (`200`, `Cache-Control: no-cache, must-revalidate`), and `/api/stand` (`200`, `Cache-Control: no-cache, must-revalidate`) all pass.

---

## Customization Notes (If the User Wants Different Papers/Editions)
- **Publications:** `WANTED` env var (defaults to 12 Indian papers + English Editorial). Add/tune aliases in `app/matcher.py::ALIASES`.
- **City editions:** `EDITIONS` env var (default `Delhi,Mumbai`). Regional skips live in `app/backfill.py::_OTHER_EDITIONS`.
- **Supplements & unwanted channels/papers:** Configured via `INCLUDE_SUPPLEMENTS` (`false`), `_NON_NEWS_CHANNELS`, and `_NON_WANTED_PAPERS` in `app/backfill.py`.
- **Polling speed:** Morning peak (`05:00–11:59 IST`) polls every `min(SYNC_INTERVAL_MINUTES*60, 90)` seconds (`90s`); rest of day caps at `180s` (`app/main.py::_effective_sync_seconds`).
