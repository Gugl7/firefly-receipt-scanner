#!/usr/bin/env python3
"""
Unified Receipt Poller Runner (lightweight, pure HTTP — no Chromium required!).

Runs enabled integrations (`lidl`, `dm`, `action`, `obi`, `revolut`, `joe`) on a
schedule and stages receipts into QUEUE_DIR/<source>/ for firefly-receipt-scanner.
"""

import argparse
from datetime import date, timedelta
from html import unescape
import json
import os
import re
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from pollers.action_poller import poll_action
from pollers.common import (
    AuthExpiredError,
    PollerDB,
    is_before_since,
    parse_date_time,
    parse_price,
    post_webhook,
    sha256_short,
    stage_json,
)
from pollers.dm_poller import poll_dm
from pollers.joe_poller import poll_joe_nextcloud
from pollers.lidl_poller import (
    LidlAuthError,
    LidlPlusAdapter,
    extract_html_printed_receipt,
    extract_occurred_at,
)
from pollers.obi_poller import poll_obi
from pollers.revolut_poller import poll_revolut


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
    token_data = _read_json_file(os.path.join(sessions_dir, "lidl_token.json"))
    refresh_token = (
        str(token_data.get("refresh_token") or "").strip()
        or os.environ.get("LIDL_REFRESH_TOKEN", "").strip()
    )
    if not refresh_token or refresh_token == "your-lidl-plus-refresh-token":
        print("[lidl] LIDL_REFRESH_TOKEN not set; skipping.")
        return 0

    country = os.environ.get("LIDL_COUNTRY", "AT").strip().upper() or "AT"
    language = os.environ.get("LIDL_LANGUAGE", "de").strip().lower() or "de"
    raw_max = os.environ.get("LIDL_MAX_RECEIPTS", "").strip()
    max_receipts = int(raw_max) if raw_max.isdigit() and int(raw_max) > 0 else 25

    client = LidlPlusAdapter(refresh_token=refresh_token, country=country, language=language)
    try:
        summaries = client.list_receipts()[:max_receipts]
    except LidlAuthError as e:
        raise AuthExpiredError(str(e)) from e

    queued = 0
    for summary in summaries:
        key = sha256_short(f"lidl_at|{summary.external_id}")
        if db.is_seen("lidl", key):
            continue

        try:
            detail = client.get_receipt_detail(summary.external_id)
        except LidlAuthError as e:
            raise AuthExpiredError(str(e)) from e

        occurred_at = extract_occurred_at(summary, detail)
        date_str, time_str = parse_date_time(occurred_at)
        if is_before_since(date_str, since):
            continue

        html_receipt = extract_html_printed_receipt(detail) or ""
        plain_text = _html_to_plain_text(html_receipt) if html_receipt else ""

        amount = parse_price(detail.get("totalAmount") or summary.raw.get("totalAmount"))
        if amount is None:
            m_tot = re.search(r"(?i)(?:zu\s+zahlen|summe|gesamt)\s+(?:EUR\s*)?(\d+[.,]\d{2})", plain_text)
            amount = parse_price(m_tot.group(1)) if m_tot else 0.0

        m_pan = re.search(r"(?:\*{3,}|[xX]{3,})\s*(\d{4})\b", plain_text)
        card_last_four = m_pan.group(1) if m_pan else ""
        payment_method = "card" if (card_last_four or re.search(r"(?i)\b(?:karte|mastercard|visa|debit|maestro)\b", plain_text)) else (
            "cash" if re.search(r"(?i)\b(?:bar|rückgeld|wechselgeld)\b", plain_text) else ""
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

    interval = max(60, int(os.environ.get("POLL_INTERVAL_SECONDS", "3600")))
    print(f"Starting unified receipt pollers (interval: {interval}s)...")
    while True:
        run_once(args.sources)
        time.sleep(interval)


if __name__ == "__main__":
    main()
