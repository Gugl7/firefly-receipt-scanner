# Unified Receipt Pollers Setup Guide

One single Docker service (`receipt-pollers`) handles all 6 receipt sources — **Lidl Plus AT**, **dm Austria**, **Action Austria**, **OBI Austria**, **Revolut**, and **jö Bonus Club** — and stages new receipts into `./queue/<source>/`.

Whenever receipts are waiting in `./queue/`, `firefly-receipt-scanner` automatically shows an **📥 Queued Receipts** banner at the top of the upload page where you can review all of them together or one source at a time. Each file is removed from the queue once you submit or skip it.

---

## Overview

| Source | Queue Folder | Format | Auth Method |
| --- | --- | --- | --- |
| **Lidl Plus AT** | `./queue/lidl/` | Thermal PDF | OAuth refresh token (`LIDL_REFRESH_TOKEN`) |
| **dm Austria** | `./queue/dm/` | Original eBon PDF | Playwright browser session (`dm_state.json`) |
| **Action Austria** | `./queue/action/` | Pre-parsed JSON | Playwright browser session (`action_state.json`) |
| **OBI Austria** | `./queue/obi/` | Pre-parsed JSON | Playwright browser session (`obi_state.json`) |
| **Revolut** | `./queue/revolut/` | Pre-parsed JSON | Enable Banking API (RS256 JWT + Account UID) |
| **jö Bonus Club** | `./queue/joe/` | PDF / Image | Watched drop folder (no public API) |

---

## Step 1: Create `pollers/.env`

On your server (or locally before copying):

```bash
cp pollers/.env.example pollers/.env
```

Edit `pollers/.env` and set `ENABLED_POLLERS` to the sources you want active (any unconfigured source is safely skipped):

```env
ENABLED_POLLERS=lidl,dm,action,obi,revolut,joe
POLL_INTERVAL_SECONDS=3600
POLL_LOOKBACK_DAYS=30
```

---

## Step 2: Set Up Each Source

### 1. Lidl Plus Austria (`lidl`)
Run the interactive token helper on your laptop (with a browser):

```bash
python3 -m pip install playwright lidl-plus
playwright install chromium
python3 pollers/lidl_login_helper.py --playwright --write-env pollers/.env
```

- Sign in to Lidl Plus AT and enter your 2FA code.
- The script automatically captures `LIDL_REFRESH_TOKEN` and writes it into `pollers/.env`.
- *(No Playwright on your laptop? Run `python3 pollers/lidl_login_helper.py` without `--playwright` and paste the `com.lidlplus.app://callback?code=...` URL from browser DevTools.)*
- Copy the `LIDL_REFRESH_TOKEN=...` line into `pollers/.env` on your server.
- *(Migrating from the old `lidl-poller/`? Copy `lidl-poller/data/lidl_queue.sqlite3` to `pollers/data/lidl_queue.sqlite3` so already-imported Lidl receipts are not re-queued.)*

---

### 2. dm Austria (`dm`)
> Make sure you scan the dm app at checkout so dm generates an eBon PDF under **Meine Einkäufe**.

On your laptop (with a display):

```bash
python3 pollers/login_helper.py dm
```

1. Sign in at `account.dm.at/purchases` until you see your purchase history.
2. Press **Enter** in the terminal — this saves `pollers/sessions/dm_state.json`.
3. Copy it to your server:
   ```bash
   scp pollers/sessions/dm_state.json root@firefly:~/firefly-receipt-scanner/pollers/sessions/
   ```

---

### 3. Action Austria (`action`)
> Scan your Action digital card at checkout so receipts appear under **Mein Action**.

On your laptop:

```bash
python3 pollers/login_helper.py action
```

1. Sign in at `action.com/de-at/mein-action` until your receipts load.
2. Press **Enter** in the terminal — this saves `pollers/sessions/action_state.json`.
3. Copy it to your server:
   ```bash
   scp pollers/sessions/action_state.json root@firefly:~/firefly-receipt-scanner/pollers/sessions/
   ```

---

### 4. OBI Austria (`obi`)
> Scan your heyOBI card at checkout so purchases appear under **Einkäufe im Markt**.

On your laptop:

```bash
python3 pollers/login_helper.py obi
```

1. Sign in at `obi.at/heyobi/customer-center/orders/store` until your store purchases load.
2. Press **Enter** in the terminal — this saves `pollers/sessions/obi_state.json`.
3. Copy it to your server:
   ```bash
   scp pollers/sessions/obi_state.json root@firefly:~/firefly-receipt-scanner/pollers/sessions/
   ```

---

### 5. Revolut via Enable Banking (`revolut`)
Revolut uses the official EU Open Banking (PSD2) API through [Enable Banking](https://enablebanking.com) (free for personal use):

1. **Generate an RSA keypair & certificate** (one-time):
   ```bash
   mkdir -p pollers/sessions
   openssl req -x509 -newkey rsa:2048 -nodes \
     -keyout pollers/sessions/enable_banking_key.pem \
     -out pollers/sessions/enable_banking_cert.pem \
     -days 730 -subj "/CN=FireflyReceiptScanner"
   ```
2. **Register an application in Enable Banking:**
   - Sign in at [enablebanking.com/cp](https://enablebanking.com/cp), create a **Production** application with **AIS** (Account Information Service), upload `enable_banking_cert.pem`, and add a redirect URL (e.g. `https://localhost/callback`).
   - Copy your **Application ID** (`ENABLE_BANKING_APP_ID`).
3. **Link your Revolut account** in Enable Banking (or via `POST /auth` → `POST /sessions`) to obtain your EUR account's `uid` (`ENABLE_BANKING_ACCOUNT_UID`).
4. **Copy the private key and configure `pollers/.env` on your server:**
   ```bash
   scp pollers/sessions/enable_banking_key.pem root@firefly:~/firefly-receipt-scanner/pollers/sessions/
   ```
   In `pollers/.env`:
   ```env
   ENABLE_BANKING_APP_ID=your-enable-banking-app-uuid
   ENABLE_BANKING_PRIVATE_KEY_PATH=/data/sessions/enable_banking_key.pem
   ENABLE_BANKING_ACCOUNT_UID=your-revolut-eur-account-uid
   REVOLUT_ACCOUNT_NAME=Revolut
   ```
   *(Make sure `REVOLUT_ACCOUNT_NAME` matches your Revolut asset account name in Firefly III.)*

---

### 6. jö Bonus Club (`joe` — BILLA, BILLA PLUS, BIPA, PENNY, ADEG)
jö Bonus Club does not provide a public API or customer website for downloading receipts — digital receipts only exist inside the jö mobile app.

- `./queue/joe/` is created automatically on startup.
- Sync or save exported jö digital receipts (PDF or screenshot) into `./queue/joe/` (for example via **Syncthing**, **Nextcloud**, or **FolderSync** from your phone).
- They will immediately appear under **`joe (N)`** in the web app's **📥 Queued Receipts** banner and be parsed with RapidOCR + the Austrian regex parser.

---

## Step 3: Start & Verify on Your Server

```bash
cd ~/firefly-receipt-scanner
docker compose up -d --build
```

Run a manual one-shot poll right away to test all enabled sources:

```bash
docker compose run --rm receipt-pollers python -u /app/pollers/run_pollers.py --once
```

Or test just one source:

```bash
docker compose run --rm receipt-pollers python -u /app/pollers/run_pollers.py --once --sources lidl
docker compose run --rm receipt-pollers python -u /app/pollers/run_pollers.py --once --sources dm action obi
```

Check live logs:

```bash
docker compose logs -f receipt-pollers
```

### When a Session or Consent Expires
- Logs will print `[<source>] AUTH EXPIRED: ...` (other sources keep working normally).
- For **dm / Action / OBI**: re-run `python3 pollers/login_helper.py <source>` on your laptop and copy the updated `<source>_state.json` to `pollers/sessions/` on the server (no container rebuild needed).
- For **Lidl**: re-run `python3 pollers/lidl_login_helper.py --playwright`, update `LIDL_REFRESH_TOKEN` in `pollers/.env`, and run `docker compose restart receipt-pollers`.
- For **Revolut**: renew consent in Enable Banking (required every 90–180 days by PSD2).
