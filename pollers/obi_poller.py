"""
OBI Austria (heyOBI) store receipt poller.

Uses a saved Playwright browser session (`obi_state.json`) on
`https://www.obi.at/heyobi/customer-center/orders/store` to fetch
`/api/heyobi/v1/bffs/receipts/purchases` and stage structured `.json`
receipts into `<queue_dir>/obi/`.
"""

from datetime import date
import os
from typing import Any

from .common import (
    AuthExpiredError,
    PollerDB,
    is_before_since,
    parse_date_time,
    parse_price,
    sha256_short,
    stage_json,
)

OBI_STORE_URL = "https://www.obi.at/heyobi/customer-center/orders/store"
OBI_API_PATH = "/api/heyobi/v1/bffs/receipts/purchases"
OBI_MEDIA_TYPE = "application/vnd.obi.bff.receipts.purchases.v1+json"


def build_obi_receipt_payload(purchase: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Build (reference_string, queued JSON payload) from an OBI purchase object."""
    raw_date = str((purchase.get("purchaseDate") or {}).get("date") or "")
    date_str, time_str = parse_date_time(raw_date)
    store_branch = str(purchase.get("storeName") or "").strip()
    total_raw = str(purchase.get("totalPrice") or "")
    total_val = parse_price(total_raw)

    group = (purchase.get("details") or {}).get("articleGroup") or {}
    articles = group.get("articles") or []
    subtotals = group.get("subtotalLists") or []
    discounts = subtotals[0][1:] if subtotals and isinstance(subtotals[0], list) else []

    all_returns = bool(articles) and all(bool(a.get("isReturn")) for a in articles)
    if total_val is not None and all_returns:
        total_val = -abs(total_val)

    amount = abs(total_val) if total_val is not None else 0.0
    tx_type = "deposit" if (total_val is not None and total_val < 0) else "withdrawal"

    lines = [f"OBI · {store_branch}".strip(" ·"), date_str]
    for art in articles:
        title = str(art.get("title") or "").strip()
        count = str(art.get("count") or "").strip()
        p_str = str(art.get("totalPrice") or "").strip()
        prefix = f"{count} × " if count and count != "1" else ""
        lines.append(f"{prefix}{title}  {p_str}".strip())
    for disc in discounts:
        lines.append(f"{disc.get('title', 'Discount')}  {disc.get('price', '')}".strip())
    lines.append(f"Total {total_raw} EUR".strip())

    ref = f"{raw_date}|{store_branch}|{total_raw}"
    payload = {
        "date": date_str,
        "time": time_str,
        "amount": round(amount, 2),
        "store_name": "OBI",
        "description": f"Purchase at OBI ({store_branch})" if store_branch else "Purchase at OBI",
        "category": "",
        "budget": "",
        "payment_method": "",
        "card_last_four": "",
        "transaction_type": tx_type,
        "ocr_text": "\n".join(lines),
    }
    return ref, payload


def poll_obi(
    db: PollerDB,
    queue_dir: str,
    session_path: str,
    since: date | None = None,
) -> int:
    if not os.path.isfile(session_path):
        print(f"[obi] Session file not found ({session_path}); skipping. Run login_helper.py obi first.")
        return 0

    from playwright.sync_api import sync_playwright

    queued = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(storage_state=session_path)
        page = context.new_page()
        try:
            page.goto(OBI_STORE_URL, wait_until="domcontentloaded", timeout=45_000)
            page.wait_for_timeout(1500)

            if "/heyobi/customer-center/orders/store" not in page.url:
                raise AuthExpiredError("OBI session expired; run login_helper.py obi to sign in again.")

            data = page.evaluate(
                """async ({apiPath, mediaType}) => {
                    const r = await fetch(apiPath, {
                        credentials: 'same-origin',
                        headers: {
                            'Accept': mediaType,
                            'Content-Type': mediaType,
                            'X-Obi-Locale': 'de-AT'
                        }
                    });
                    if (r.status === 401 || r.status === 403) return {__auth_error: true};
                    if (!r.ok) return {__error: r.status};
                    return await r.json();
                }""",
                {"apiPath": OBI_API_PATH, "mediaType": OBI_MEDIA_TYPE},
            )
            if not isinstance(data, dict) or data.get("__auth_error"):
                raise AuthExpiredError("OBI returned unauthorized; sign in again.")
            if data.get("__error"):
                raise RuntimeError(f"OBI purchases API failed: {data}")

            purchases: list[dict[str, Any]] = []
            for grp in data.get("purchaseGroups") or []:
                purchases.extend(grp.get("purchases") or [])

            seen_counts: dict[str, int] = {}
            for purchase in purchases:
                ref, payload = build_obi_receipt_payload(purchase)
                if is_before_since(payload["date"], since):
                    continue
                seen_counts[ref] = seen_counts.get(ref, 0) + 1
                key = sha256_short(f"obi|{ref}|{seen_counts[ref]}")
                if db.is_seen("obi", key):
                    continue

                fname = f"{payload['date']}_obi_{key}.json"
                stage_json(queue_dir, "obi", fname, payload)
                db.mark_seen("obi", key, fname)
                queued += 1

            context.storage_state(path=session_path)
        finally:
            browser.close()

    return queued
