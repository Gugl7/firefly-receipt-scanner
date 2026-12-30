#!/usr/bin/env python3
"""
Unified Receipt Poller Runner.

Runs enabled integrations (`lidl`, `dm`, `action`, `obi`, `revolut`, `joe`) on a
schedule and stages receipts into QUEUE_DIR/<source>/ for firefly-receipt-scanner.
"""

import argparse
from datetime import date, timedelta
import json
import os
from pathlib import Path
import sys
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from pollers.action_poller import poll_action
from pollers.common import AuthExpiredError, PollerDB
from pollers.dm_poller import poll_dm
from pollers.lidl_poller import EXIT_AUTH_EXPIRED, EXIT_OK, PollerConfig as LidlConfig, run_poller as run_lidl_poller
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


def _poll_lidl(queue_dir: str, db_dir: str, sessions_dir: str) -> int:
    token_data = _read_json_file(os.path.join(sessions_dir, "lidl_token.json"))
    refresh_token = (
        str(token_data.get("refresh_token") or "").strip()
        or os.environ.get("LIDL_REFRESH_TOKEN", "").strip()
    )
    if not refresh_token or refresh_token == "your-lidl-plus-refresh-token":
        print("[lidl] LIDL_REFRESH_TOKEN not set; skipping.")
        return 0

    lidl_queue_dir = Path(queue_dir) / "lidl"
    lidl_queue_dir.mkdir(parents=True, exist_ok=True)
    lidl_db = Path(db_dir) / "lidl_queue.sqlite3"
    before = len(list(lidl_queue_dir.glob("*")))

    raw_max = os.environ.get("LIDL_MAX_RECEIPTS", "").strip()
    max_receipts = int(raw_max) if raw_max.isdigit() and int(raw_max) > 0 else None
    raw_fmt = os.environ.get("LIDL_OUTPUT_FORMAT", "pdf").strip().lower()
    output_format = "png" if raw_fmt == "png" else "pdf"

    cfg = LidlConfig(
        refresh_token=refresh_token,
        queue_db=lidl_db,
        queue_dir=lidl_queue_dir,
        output_format=output_format,
        n8n_webhook_url=os.environ.get("N8N_WEBHOOK_URL", "").strip() or None,
        country=os.environ.get("LIDL_COUNTRY", "AT").strip().upper() or "AT",
        language=os.environ.get("LIDL_LANGUAGE", "de").strip().lower() or "de",
        max_receipts=max_receipts,
    )
    code = run_lidl_poller(cfg)
    if code == EXIT_AUTH_EXPIRED:
        raise AuthExpiredError("Lidl refresh token expired; run pollers/lidl_login_helper.py to renew.")
    if code != EXIT_OK:
        raise RuntimeError(f"Lidl poller exited with status {code}")

    after = len(list(lidl_queue_dir.glob("*")))
    return max(0, after - before)


def run_once(only_sources: list[str] | None = None) -> int:
    queue_dir = os.environ.get("QUEUE_DIR", "/data/queue")
    db_path = os.environ.get("QUEUE_DB", "/data/db/pollers.sqlite3")
    db_dir = os.path.dirname(os.path.abspath(db_path))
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
    total_queued = 0

    for source in enabled:
        try:
            if source == "lidl":
                n = _poll_lidl(queue_dir, db_dir, sessions_dir)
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
                print(f"[joe] Watching drop folder {os.path.join(queue_dir, 'joe')} (no public API).")
                n = 0
            else:
                print(f"[{source}] Unknown poller source; skipping.")
                n = 0

            if n > 0:
                print(f"[{source}] Queued {n} new receipt(s).")
            total_queued += n
        except AuthExpiredError as e:
            print(f"[{source}] AUTH EXPIRED: {e}")
        except Exception as e:
            print(f"[{source}] Error during poll: {e}")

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
