# Lidl Plus Austria Receipt Poller & Staging Queue

Decoupled Python 3.11+ poller that fetches Austrian Lidl Plus receipts (`AT` / `de`), deduplicates them in SQLite, renders `htmlPrintedReceipt` to clean 80mm thermal PDFs (or optional PNGs) via Playwright, stages them atomically into `QUEUE_DIR`, and posts webhook notifications to n8n for human review (e.g., Nextcloud Talk approval) before uploading to `firefly-receipt-scanner`.

## Setup

```bash
cd lidl-poller
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

> On headless Linux servers, if Chromium system libraries are missing, run:
> ```bash
> playwright install-deps chromium
> ```

### Obtain a Lidl Plus Refresh Token

**Option A — Playwright auto-capture (recommended, no DevTools copy-paste):**

```bash
# Uses Playwright (falls back to system Chrome automatically if bundled Chromium isn't installed locally)
python3 lidl-poller/get_refresh_token.py --playwright --write-env lidl-poller/.env
```

A visible browser window opens; sign in to Lidl Plus AT and enter your 2FA code. The script intercepts `com.lidlplus.app://callback?code=...` from network traffic automatically, exchanges it for `LIDL_REFRESH_TOKEN`, and writes it straight into `lidl-poller/.env`.

**Option B — Zero-dependency manual browser mode (if Playwright isn't installed on your laptop):**

```bash
python3 lidl-poller/get_refresh_token.py
```

1. Open DevTools (`F12` → **Console** or **Network** tab) in the browser window that opens.
2. Sign in to your Lidl Plus AT account and complete 2FA.
3. Copy the `com.lidlplus.app://callback?code=...` URL from DevTools Console (`Failed to launch 'com.lidlplus.app://callback?code=...'`) or Network tab, paste it into the terminal prompt, and copy the printed `LIDL_REFRESH_TOKEN=...` line into `lidl-poller/.env`.

### Configure Environment

```bash
cp .env.example .env
# Edit .env and set LIDL_REFRESH_TOKEN, QUEUE_DB, QUEUE_DIR, OUTPUT_FORMAT, N8N_WEBHOOK_URL
```

## Running

### Docker Compose (Recommended)

From the repository root:

```bash
cp lidl-poller/.env.example lidl-poller/.env
# Edit lidl-poller/.env and set LIDL_REFRESH_TOKEN and N8N_WEBHOOK_URL

docker compose build lidl-poller
docker compose up -d
docker compose logs -f lidl-poller
```

- By default, `lidl-poller` runs every **30 minutes** (`POLL_INTERVAL_SECONDS=1800`) and persists files on the host in `lidl-poller/queue/` and `lidl-poller/data/lidl_queue.sqlite3`.
- To trigger an immediate one-shot poll manually:
  ```bash
  docker compose run --rm lidl-poller python /app/lidl_pdf_poller.py
  ```
- If `LIDL_REFRESH_TOKEN` expires, `lidl-poller` fires **one** `lidl_auth_expired` webhook and pauses cleanly (no alert spam). After updating `lidl-poller/.env`, run:
  ```bash
  docker compose restart lidl-poller
  ```
- Note for n8n: inside the container `file_path` is `/data/queue/<filename>`, while on the host it is `./lidl-poller/queue/<filename>`. If you mount `./lidl-poller/queue` into n8n, use `filename` from the webhook payload (e.g. `/lidl-queue/{{ $json.body.filename }}`).

### Manual / CLI (Host venv)

```bash
.venv/bin/python lidl_pdf_poller.py
```

Or pass an explicit `.env` path:

```bash
.venv/bin/python lidl_pdf_poller.py --env-file /etc/lidl-poller/.env
```

### Cron Example (every 30 minutes)

```cron
*/30 * * * * /path/to/lidl-poller/.venv/bin/python /path/to/lidl-poller/lidl_pdf_poller.py >> /var/log/lidl-poller.log 2>&1
```

### n8n Execute Command Node

```bash
/path/to/lidl-poller/.venv/bin/python /path/to/lidl-poller/lidl_pdf_poller.py
```

Exit codes:
- `0`: Poll completed normally (stdout prints `Queued N new file(s)`).
- `2`: Authentication / refresh token expired (`lidl_auth_expired` webhook fired once).
- `1`: Configuration or unexpected runtime error.

## Webhook Events

### New Receipt Queued

```json
{
  "event": "receipt_pdf_queued",
  "source": "lidl_plus_at",
  "receipt_key": "a1b2c3d4e5f60718",
  "occurred_at": "2026-12-24T10:15:00Z",
  "file_path": "/path/to/queue/2026-12-24_lidl-at_a1b2c3d4e5f60718.pdf",
  "filename": "2026-12-24_lidl-at_a1b2c3d4e5f60718.pdf"
}
```

### Authentication Expired

```json
{
  "event": "lidl_auth_expired",
  "source": "lidl_plus_at",
  "error": "Lidl Plus authentication failed while listing receipts: 401 Unauthorized",
  "occurred_at": "2026-12-24T10:30:00Z"
}
```
