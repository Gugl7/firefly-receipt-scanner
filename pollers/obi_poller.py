"""
OBI Austria (heyOBI) store receipt poller (pure HTTP, no Chromium required).

Reads cookies from a saved session file (`obi_state.json`) and queries
`https://www.obi.at/api/heyobi/v1/bffs/receipts/purchases` directly via httpx,
staging structured `.json` receipts into `<queue_dir>/obi/`.
"""

from datetime import date
import os
from typing import Any

import httpx

from .common import (
    AuthExpiredError,
    PollerDB,
    is_before_since,
    load_session_cookies,
    parse_date_time,
    parse_price,
    sha256_short,
    stage_json,
    update_session_cookies,
)

OBI_API_URL = "https://www.obi.at/api/heyobi/v1/bffs/receipts/purchases"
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
        print(f"[obi] Session file not found ({session_path}); skipping. Upload obi_state.json in Connections tab.")
        return 0

    cookies = load_session_cookies(session_path, "obi.at")
    if not cookies:
        raise AuthExpiredError("OBI session file has no obi.at cookies; sign in again.")

    headers = {
        "Accept": OBI_MEDIA_TYPE,
        "Content-Type": OBI_MEDIA_TYPE,
        "X-Obi-Locale": "de-AT",
        "Referer": "https://www.obi.at/heyobi/customer-center/orders/store",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    }

    queued = 0
    with httpx.Client(cookies=cookies, timeout=30.0, follow_redirects=False) as client:
        resp = client.get(OBI_API_URL, headers=headers)
        if resp.status_code in (401, 403, 302, 303):
            raise AuthExpiredError(f"OBI session expired (HTTP {resp.status_code}); sign in again.")
        resp.raise_for_status()
        data = resp.json()
        update_session_cookies(session_path, ".obi.at", dict(resp.cookies))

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

    return queued
