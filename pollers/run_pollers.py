#!/usr/bin/env python3
"""
Unified Receipt Poller Runner (lightweight, pure HTTP — no Chromium required!).

Runs enabled integrations (`lidl`, `dm`, `action`, `obi`, `revolut`, `joe`) on a
schedule and stages receipts into QUEUE_DIR/<source>/ for firefly-receipt-scanner.
"""

import argparse
from datetime import date, timedelta
from html import unescape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import sys
import threading
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from pollers.action_poller import poll_action, test_action_session
from pollers.common import (
    AuthExpiredError,
    PollerDB,
    is_before_since,
    make_http_client,
    parse_date_time,
    parse_price,
    post_webhook,
    sha256_short,
    stage_json,
)
from pollers.dm_poller import poll_dm, test_dm_session
from pollers.joe_poller import poll_joe_nextcloud
from pollers.obi_poller import poll_obi, test_obi_session
from pollers.remote_login import RemoteLoginManager
from pollers.revolut_poller import poll_revolut

LIDL_TOKEN_URL = "https://accounts.lidl.com/connect/token"
LIDL_BASIC_AUTH = "Basic TGlkbFBsdXNOYXRpdmVDbGllbnQ6c2VjcmV0"
LIDL_TICKETS_BASE = "https://tickets.lidlplus.com/api"


def load_dotenv_file(path: str) -> None:
    if not path or not os.path.isfile(path):
        return
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _read_json_file(path: str) -> dict:
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _html_to_plain_text(html_str: str) -> str:
    text = re.sub(r"(?i)<br\s*/?>|</(?:p|div|tr|li|h[1-6])>", "\n", html_str)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    lines = [" ".join(ln.split()) for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def _write_connection_health(sessions_dir: str, source: str, state: str, message: str) -> None:
    """Persist poller health status so the web UI Connections tab reflects real live state."""
    from datetime import datetime, timezone

    path = os.path.join(sessions_dir, ".connection_health.json")
    health = _read_json_file(path)
    health[source] = {
        "state": state,
        "message": message,
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }
    try:
        os.makedirs(sessions_dir, exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(health, f, indent=2)
        os.replace(tmp, path)
    except Exception:
        pass


def _poll_lidl(db: PollerDB, queue_dir: str, sessions_dir: str, since: date | None = None) -> int:
    token_path = os.path.join(sessions_dir, "lidl_token.json")
    token_data = _read_json_file(token_path)
    refresh_token = (
        str(token_data.get("refresh_token") or "").strip()
        or os.environ.get("LIDL_REFRESH_TOKEN", "").strip()
    )
    if not refresh_token or refresh_token == "your-lidl-plus-refresh-token":
        print("[lidl] LIDL_REFRESH_TOKEN not set; skipping.")
        return 0

    country = os.environ.get("LIDL_COUNTRY", "AT").strip().upper() or "AT"
    raw_max = os.environ.get("LIDL_MAX_RECEIPTS", "").strip()
    max_receipts = int(raw_max) if raw_max.isdigit() and int(raw_max) > 0 else 25

    with make_http_client(timeout=30.0) as client:
        # 1. Exchange refresh_token for a fresh access_token (and persist rotated refresh_token)
        tok_resp = client.post(
            LIDL_TOKEN_URL,
            data={"grant_type": "refresh_token", "refresh_token": refresh_token},
            headers={
                "Authorization": LIDL_BASIC_AUTH,
                "Content-Type": "application/x-www-form-urlencoded",
                "User-Agent": "okhttp/4.12.0",
            },
        )
        if tok_resp.status_code in (400, 401, 403):
            raise AuthExpiredError(f"Lidl refresh token expired (HTTP {tok_resp.status_code}). Reconnect Lidl Plus.")
        tok_resp.raise_for_status()
        tok_json = tok_resp.json()
        access_token = str(tok_json.get("access_token") or "").strip()
        if not access_token:
            raise AuthExpiredError("Lidl token response missing access_token.")

        rotated = str(tok_json.get("refresh_token") or "").strip()
        if rotated and rotated != refresh_token and os.path.isdir(sessions_dir):
            try:
                from datetime import datetime, timezone

                tmp = token_path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(
                        {"refresh_token": rotated, "updated_at": datetime.now(timezone.utc).isoformat()},
                        f,
                        indent=2,
                    )
                os.replace(tmp, token_path)
            except Exception:
                pass

        # 2. Fetch ticket list & details directly via HTTP/2 (matching automatic-invoice LidlTickets)
        api_headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "Accept-Language": country,
            "User-Agent": "okhttp/4.12.0",
        }
        queued = 0
        scanned = 0
        page = 1
        while scanned < max_receipts and page <= 20:
            list_resp = client.get(
                f"{LIDL_TICKETS_BASE}/v2/{country}/tickets",
                params={"pageNumber": str(page), "onlyFavorite": "false"},
                headers=api_headers,
            )
            if list_resp.status_code in (401, 403):
                raise AuthExpiredError(f"Lidl tickets API rejected token (HTTP {list_resp.status_code}).")
            list_resp.raise_for_status()
            batch = list_resp.json()
            rows = batch.get("tickets") or []
            if not rows:
                break

            recent = False
            for row in rows:
                if scanned >= max_receipts:
                    break
                scanned += 1
                tid = str(row.get("id") or "").strip()
                if not tid:
                    continue
                date_str, time_str = parse_date_time(row.get("date"))
                if is_before_since(date_str, since):
                    continue
                recent = True

                key = sha256_short(f"lidl_at|{tid}")
                if db.is_seen("lidl", key):
                    continue

                det_resp = client.get(
                    f"{LIDL_TICKETS_BASE}/v3/{country}/tickets/{tid}",
                    headers=api_headers,
                )
                if det_resp.status_code in (401, 403):
                    raise AuthExpiredError(f"Lidl ticket detail unauthorized (HTTP {det_resp.status_code}).")
                if not det_resp.is_success:
                    print(f"[lidl] Could not fetch ticket {tid} (HTTP {det_resp.status_code}); skipping.")
                    continue
                detail = det_resp.json()

                html_receipt = str(detail.get("htmlPrintedReceipt") or "").strip()
                if html_receipt:
                    plain_text = _html_to_plain_text(html_receipt)
                else:
                    items = detail.get("articles") or detail.get("items") or []
                    item_lines = [
                        f"{it.get('name') or it.get('description') or ''}  {it.get('totalPrice') or it.get('amount') or ''}".strip()
                        for it in items
                        if isinstance(it, dict)
                    ]
                    plain_text = "\n".join(
                        [f"Lidl Plus", str(row.get("date") or date_str), *item_lines, f"Total {row.get('totalAmount', '')} EUR"]
                    ).strip()

                amount = parse_price(detail.get("totalAmount") or row.get("totalAmount"))
                if amount is None:
                    m_tot = re.search(r"(?i)(?:zu\s+zahlen|summe|gesamt)\s+(?:EUR\s*)?(\d+[.,]\d{2})", plain_text)
                    amount = parse_price(m_tot.group(1)) if m_tot else 0.0

                m_pan = re.search(r"(?:\*{3,}|[xX]{3,})\s*(\d{4})\b", plain_text)
                card_last_four = m_pan.group(1) if m_pan else ""
                payment_method = (
                    "card"
                    if (card_last_four or re.search(r"(?i)\b(?:karte|mastercard|visa|debit|maestro)\b", plain_text))
                    else ("cash" if re.search(r"(?i)\b(?:bar|rückgeld|wechselgeld)\b", plain_text) else "")
                )

                payload = {
                    "date": date_str,
                    "time": time_str,
                    "amount": round(abs(amount or 0.0), 2),
                    "store_name": "Lidl",
                    "description": "Purchase at Lidl",
                    "category": "",
                    "budget": "",
                    "payment_method": payment_method,
                    "card_last_four": card_last_four,
                    "transaction_type": "withdrawal",
                    "ocr_text": plain_text,
                }
                fname = f"{date_str}_lidl_{key}.json"
                stage_json(queue_dir, "lidl", fname, payload)
                db.mark_seen("lidl", key, fname)
                queued += 1

            total_count = int(batch.get("totalCount") or 0)
            if not recent or (total_count and scanned >= total_count):
                break
            page += 1

    return queued


def run_once(only_sources: list[str] | None = None) -> int:
    queue_dir = os.environ.get("QUEUE_DIR", "/data/queue")
    db_path = os.environ.get("QUEUE_DB", "/data/db/pollers.sqlite3")
    sessions_dir = os.environ.get("SESSIONS_DIR", "/data/sessions")
    lookback_days = int(os.environ.get("POLL_LOOKBACK_DAYS", "30"))
    since = date.today() - timedelta(days=lookback_days) if lookback_days > 0 else None

    # Ensure jö Bonus Club drop folder exists (jö has no public API/web receipt export)
    os.makedirs(os.path.join(queue_dir, "joe"), exist_ok=True)

    enabled_raw = os.environ.get("ENABLED_POLLERS", "lidl,dm,action,obi,revolut,joe")
    enabled = [s.strip().lower() for s in enabled_raw.split(",") if s.strip()]
    if only_sources:
        enabled = [s.lower() for s in only_sources]

    db = PollerDB(db_path)
    webhook_url = os.environ.get("N8N_WEBHOOK_URL", "").strip()
    public_url = os.environ.get("SCANNER_PUBLIC_URL", "").strip().rstrip("/")
    total_queued = 0
    queued_by_source: dict[str, int] = {}

    for source in enabled:
        try:
            if source == "lidl":
                n = _poll_lidl(db, queue_dir, sessions_dir, since=since)
            elif source == "dm":
                n = poll_dm(db, queue_dir, os.path.join(sessions_dir, "dm_state.json"), since=since)
            elif source == "action":
                n = poll_action(db, queue_dir, os.path.join(sessions_dir, "action_state.json"), since=since)
            elif source == "obi":
                n = poll_obi(db, queue_dir, os.path.join(sessions_dir, "obi_state.json"), since=since)
            elif source == "revolut":
                rev_cfg = _read_json_file(os.path.join(sessions_dir, "revolut_config.json"))
                n = poll_revolut(
                    db=db,
                    queue_dir=queue_dir,
                    app_id=(
                        str(rev_cfg.get("app_id") or "").strip()
                        or os.environ.get("ENABLE_BANKING_APP_ID", "").strip()
                    ),
                    private_key_path=os.environ.get(
                        "ENABLE_BANKING_PRIVATE_KEY_PATH",
                        os.path.join(sessions_dir, "enable_banking_key.pem"),
                    ).strip(),
                    account_uid=(
                        str(rev_cfg.get("account_uid") or "").strip()
                        or os.environ.get("ENABLE_BANKING_ACCOUNT_UID", "").strip()
                    ),
                    account_name=(
                        str(rev_cfg.get("account_name") or "").strip()
                        or os.environ.get("REVOLUT_ACCOUNT_NAME", "Revolut").strip()
                        or "Revolut"
                    ),
                    since=since,
                )
            elif source == "joe":
                joe_cfg = _read_json_file(os.path.join(sessions_dir, "joe_nextcloud.json"))
                nc_url = (
                    str(joe_cfg.get("webdav_url") or "").strip()
                    or os.environ.get("NEXTCLOUD_WEBDAV_URL", "").strip()
                )
                nc_user = (
                    str(joe_cfg.get("username") or "").strip()
                    or os.environ.get("NEXTCLOUD_USERNAME", "").strip()
                )
                nc_pass = (
                    str(joe_cfg.get("password") or "").strip()
                    or os.environ.get("NEXTCLOUD_PASSWORD", "").strip()
                )
                nc_del = bool(
                    joe_cfg.get("delete_after_queue")
                    if "delete_after_queue" in joe_cfg
                    else os.environ.get("NEXTCLOUD_DELETE_AFTER_QUEUE", "").strip().lower() in ("true", "1", "yes")
                )
                n = poll_joe_nextcloud(
                    db=db,
                    queue_dir=queue_dir,
                    webdav_url=nc_url,
                    username=nc_user,
                    password=nc_pass,
                    delete_after_queue=nc_del,
                )
            else:
                print(f"[{source}] Unknown poller source; skipping.")
                n = 0

            # Successful poll clears any prior auth-expired alert for this source
            db.clear_auth_alert(source)
            _write_connection_health(sessions_dir, source, "ok", f"Last poll OK ({n} new)")
            if n > 0:
                print(f"[{source}] Queued {n} new receipt(s).")
                queued_by_source[source] = n
            total_queued += n
        except AuthExpiredError as e:
            print(f"[{source}] AUTH EXPIRED: {e}")
            _write_connection_health(sessions_dir, source, "expired", str(e)[:200])
            if webhook_url and not db.is_auth_alerted(source):
                from datetime import datetime, timezone

                ok = post_webhook(
                    webhook_url,
                    {
                        "event": "auth_expired",
                        "source": source,
                        "error": str(e),
                        "connections_url": f"{public_url}/?tab=connections" if public_url else "",
                        "occurred_at": datetime.now(timezone.utc).isoformat(),
                    },
                )
                if ok:
                    db.mark_auth_alerted(source)
        except Exception as e:
            print(f"[{source}] Error during poll: {e}")
            _write_connection_health(sessions_dir, source, "error", str(e)[:200])

    if total_queued > 0 and webhook_url:
        from datetime import datetime, timezone

        post_webhook(
            webhook_url,
            {
                "event": "receipts_queued",
                "total_queued": total_queued,
                "by_source": queued_by_source,
                "review_url": f"{public_url}/" if public_url else "",
                "occurred_at": datetime.now(timezone.utc).isoformat(),
            },
        )

    print(f"Poll cycle complete. Total newly queued: {total_queued}")
    return total_queued


def _start_control_server(sessions_dir: str, port: int) -> ThreadingHTTPServer | None:
    """
    Internal HTTP server (Docker network only) so `receipt-scanner` can:
      - verify dm/Action/OBI inside their persistent Chromium profiles (`POST /test/<source>`)
      - drive interactive remote login sessions (`POST /login/start`, `GET /login/status`,
        `GET /login/frame`, `POST /login/action`, `POST /login/stop`).
    """
    if port <= 0:
        return None

    login_mgr = RemoteLoginManager(sessions_dir)
    testers = {
        "dm": (test_dm_session, "dm_state.json"),
        "action": (test_action_session, "action_state.json"),
        "obi": (test_obi_session, "obi_state.json"),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def _read_json_body(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 1024 * 1024))
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except Exception:
                return {}

        def _send_json(self, code: int, payload: dict) -> None:
            raw = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/health":
                self._send_json(200, {"ok": True})
                return
            if path == "/login/status":
                self._send_json(200, login_mgr.get_status())
                return
            if path == "/login/frame":
                frame = login_mgr.get_frame()
                if not frame:
                    self.send_response(204)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(frame)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(frame)
                return
            self._send_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            path = self.path.split("?", 1)[0].rstrip("/") or "/"
            if path == "/login/start":
                body = self._read_json_body()
                try:
                    st = login_mgr.start(
                        source=str(body.get("source") or ""),
                        auth_url=str(body.get("auth_url") or ""),
                    )
                    self._send_json(200, {"ok": True, **st})
                except Exception as e:
                    self._send_json(400, {"ok": False, "error": str(e)})
                return
            if path == "/login/action":
                body = self._read_json_body()
                res = login_mgr.enqueue_action(body)
                self._send_json(200 if res.get("ok") else 400, res)
                return
            if path == "/login/stop":
                st = login_mgr.stop()
                self._send_json(200, {"ok": True, **st})
                return

            m = re.match(r"^/test/([a-z0-9_-]+)$", path.lower())
            if not m:
                self._send_json(404, {"error": "not_found"})
                return
            src = m.group(1)
            if src not in testers:
                self._send_json(400, {"error": f"Unsupported browser test source: {src}"})
                return
            fn, fname = testers[src]
            state, msg = fn(os.path.join(sessions_dir, fname))
            _write_connection_health(sessions_dir, src, state, msg)
            from datetime import datetime, timezone

            self._send_json(
                200,
                {
                    "state": state,
                    "message": msg,
                    "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
                },
            )

    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        print(f"[control] Listening on 0.0.0.0:{port} for browser connection checks")
        return server
    except Exception as e:
        print(f"[control] Failed to start control server on port {port}: {e}")
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Run unified receipt pollers.")
    parser.add_argument("--once", action="store_true", help="Run a single poll cycle and exit.")
    parser.add_argument("--env-file", default="", help="Optional .env file to load.")
    parser.add_argument(
        "--sources",
        nargs="*",
        help="Only run specific sources (e.g. lidl dm action obi revolut).",
    )
    args = parser.parse_args()

    if args.env_file:
        load_dotenv_file(args.env_file)

    if args.once:
        run_once(args.sources)
        return

    sessions_dir = os.environ.get("SESSIONS_DIR", "/data/sessions")
    api_port = int(os.environ.get("POLLER_API_PORT", "8001"))
    _start_control_server(sessions_dir, api_port)

    interval = max(60, int(os.environ.get("POLL_INTERVAL_SECONDS", "3600")))
    print(f"Starting unified receipt pollers (interval: {interval}s)...")
    while True:
        run_once(args.sources)
        time.sleep(interval)


if __name__ == "__main__":
    main()
