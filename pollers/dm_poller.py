"""
dm Austria eBon PDF poller.

Uses a saved Playwright browser session (`dm_state.json`) to fetch store purchases
from `account.dm.at/purchases` via `window.DmAuthenticationApi.authFetch(...)` and
downloads the original eBon PDFs directly into `<queue_dir>/dm/`.
"""

import base64
from datetime import date
import os
from typing import Any

from .common import (
    AuthExpiredError,
    PollerDB,
    is_before_since,
    parse_date_time,
    sha256_short,
    stage_bytes,
)

DM_PURCHASES_URL = "https://account.dm.at/purchases"
DM_LIST_URL = "https://purchasehistory-prod.services.dmtech.com/v1/purchasehistory"
DM_EBON_URL = "https://ebon-prod.services.dmtech.com/api/customer/ebons"


def filter_dm_store_receipts(page_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Filter dm purchase history to in-store (MARKET) purchases with eBons."""
    items = page_data.get("purchaseHistoryItems") or []
    return [row for row in items if isinstance(row, dict) and row.get("purchaseType") == "MARKET"]


def poll_dm(
    db: PollerDB,
    queue_dir: str,
    session_path: str,
    since: date | None = None,
) -> int:
    if not os.path.isfile(session_path):
        print(f"[dm] Session file not found ({session_path}); skipping. Run login_helper.py dm first.")
        return 0

    from playwright.sync_api import sync_playwright

    queued = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(storage_state=session_path)
        page = context.new_page()
        try:
            page.goto(DM_PURCHASES_URL, wait_until="domcontentloaded", timeout=45_000)
            page.wait_for_timeout(1500)

            if "account.dm.at/purchases" not in page.url:
                raise AuthExpiredError("dm session expired; run login_helper.py dm to sign in again.")

            # Wait for dm's auth helper to initialize
            ready = page.evaluate(
                """async () => {
                    for (let i = 0; i < 50; i++) {
                        if (window.DmAuthenticationApi && window.DmAuthenticationApi.authFetch) return true;
                        await new Promise(r => setTimeout(r, 200));
                    }
                    return false;
                }"""
            )
            if not ready:
                raise AuthExpiredError("dm auth helper did not load; session may have expired.")

            until = ""
            seen_cursors: set[str] = set()
            while True:
                url = f"{DM_LIST_URL}?size=20"
                if until:
                    url += f"&untilDateTimePlaced={until}"

                page_data = page.evaluate(
                    """async (url) => {
                        const r = await window.DmAuthenticationApi.authFetch(url, {headers: {Src: 'web'}});
                        if (r.status === 401 || r.status === 403) return {__auth_error: true};
                        if (!r.ok) return {__error: r.status};
                        return await r.json();
                    }""",
                    url,
                )
                if not isinstance(page_data, dict) or page_data.get("__auth_error"):
                    raise AuthExpiredError("dm returned unauthorized; sign in again.")
                if page_data.get("__error") or page_data.get("ebonFailed"):
                    raise RuntimeError(f"dm purchase history unavailable: {page_data}")

                for row in filter_dm_store_receipts(page_data):
                    receipt_id = str(row.get("id") or "").strip()
                    if not receipt_id:
                        continue
                    date_str, _ = parse_date_time(row.get("dateTimePlaced"))
                    if is_before_since(date_str, since):
                        continue
                    key = sha256_short(f"dm|{receipt_id}")
                    if db.is_seen("dm", key):
                        continue

                    dl_url = f"{DM_EBON_URL}/{receipt_id}/download"
                    b64_pdf = page.evaluate(
                        """async (url) => {
                            const r = await window.DmAuthenticationApi.authFetch(url, {headers: {Src: 'web'}});
                            if (!r.ok) return null;
                            const blob = await r.blob();
                            return await new Promise((resolve, reject) => {
                                const reader = new FileReader();
                                reader.onload = () => resolve(reader.result);
                                reader.onerror = reject;
                                reader.readAsDataURL(blob);
                            });
                        }""",
                        dl_url,
                    )
                    if not b64_pdf or "," not in b64_pdf:
                        print(f"[dm] Could not download eBon PDF for {receipt_id}; skipping.")
                        continue

                    pdf_bytes = base64.b64decode(b64_pdf.split(",", 1)[1])
                    if not pdf_bytes.startswith(b"%PDF-"):
                        print(f"[dm] Downloaded file for {receipt_id} is not a PDF; skipping.")
                        continue

                    fname = f"{date_str}_dm_{key}.pdf"
                    stage_bytes(queue_dir, "dm", fname, pdf_bytes)
                    db.mark_seen("dm", key, fname)
                    queued += 1

                all_rows = page_data.get("purchaseHistoryItems") or []
                last_dt = str(all_rows[-1].get("dateTimePlaced") or "") if all_rows else ""
                last_date, _ = parse_date_time(last_dt) if last_dt else ("", "")
                if not page_data.get("hasMoreElements") or (last_date and is_before_since(last_date, since)):
                    break
                if not last_dt or last_dt in seen_cursors or len(seen_cursors) > 50:
                    break
                seen_cursors.add(last_dt)
                until = last_dt

            # Persist refreshed cookies/storage
            context.storage_state(path=session_path)
        finally:
            browser.close()

    return queued
