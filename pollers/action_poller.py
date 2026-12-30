"""
Action Austria receipt poller.

Uses a saved Playwright browser session (`action_state.json`) on
`https://www.action.com/de-at/mein-action` to query Action's GraphQL
`ReceiptList` and `ReceiptDetails` endpoints, staging structured `.json`
receipts directly into `<queue_dir>/action/`.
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

ACTION_URL = "https://www.action.com/de-at/mein-action"

_LIST_QUERY = (
    "query ReceiptList($limit:Int,$offset:String){"
    "receiptList(limit:$limit,offset:$offset){"
    "receipts{id dateTime dateTimeFormat} hasNext offset}}"
)
_DETAIL_QUERY = (
    "query ReceiptDetails($receiptId:String!){"
    "receipt(id:$receiptId){"
    "id receiptNumber dateTimeFormat store{name address} "
    "price{currency total format{otherDiscounts} vat{format{total{vatAmount}}}} "
    "products{quantity description totalPriceFormat}}}"
)


def build_action_receipt_payload(record: dict[str, Any], fallback_datetime: str = "") -> dict[str, Any]:
    """Convert Action GraphQL `receipt` object into firefly-receipt-scanner queued JSON shape."""
    store = record.get("store") or {}
    price = record.get("price") or {}
    dt_raw = str(record.get("dateTimeFormat") or fallback_datetime or "")
    date_str, time_str = parse_date_time(dt_raw)
    if not date_str and fallback_datetime:
        date_str, _ = parse_date_time(fallback_datetime)

    total_val = parse_price(price.get("total"))
    amount = abs(total_val) if total_val is not None else 0.0
    tx_type = "deposit" if (total_val is not None and total_val < 0) else "withdrawal"

    lines = [f"Action · {store.get('name') or ''}".strip(" ·")]
    if store.get("address"):
        lines.append(str(store["address"]))
    if record.get("receiptNumber"):
        lines.append(f"Receipt {record['receiptNumber']}")
    if dt_raw:
        lines.append(dt_raw)
    for prod in record.get("products") or []:
        qty = str(prod.get("quantity") or "").strip()
        desc = str(prod.get("description") or "").strip()
        p_tot = str(prod.get("totalPriceFormat") or "").replace("€", "").replace("EUR", "").strip()
        prefix = f"{qty} × " if qty and qty != "1" else ""
        lines.append(f"{prefix}{desc}  {p_tot}".strip())
    lines.append(f"Total {price.get('total', '')} {price.get('currency', 'EUR')}".strip())

    return {
        "date": date_str,
        "time": time_str,
        "amount": round(amount, 2),
        "store_name": "Action",
        "description": f"Purchase at Action ({store.get('name')})" if store.get("name") else "Purchase at Action",
        "category": "",
        "budget": "",
        "payment_method": "",
        "card_last_four": "",
        "transaction_type": tx_type,
        "ocr_text": "\n".join(lines),
    }


def poll_action(
    db: PollerDB,
    queue_dir: str,
    session_path: str,
    since: date | None = None,
) -> int:
    if not os.path.isfile(session_path):
        print(f"[action] Session file not found ({session_path}); skipping. Run login_helper.py action first.")
        return 0

    from playwright.sync_api import sync_playwright

    queued = 0
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(storage_state=session_path)
        page = context.new_page()
        try:
            page.goto(ACTION_URL, wait_until="domcontentloaded", timeout=45_000)
            page.wait_for_timeout(1500)

            if "/de-at/mein-action" not in page.url:
                raise AuthExpiredError("Action session expired; run login_helper.py action to sign in again.")

            def gql(operation: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
                res = page.evaluate(
                    """async ({operation, query, variables}) => {
                        const body = {
                            operationName: operation,
                            query,
                            variables,
                            extensions: { headers: { 'Accept-Language': 'de-AT' } }
                        };
                        const r = await fetch('/api/graphql', {
                            method: 'POST',
                            credentials: 'same-origin',
                            headers: {
                                'Content-Type': 'application/json',
                                'Accept-Language': 'de-AT',
                                'apollographql-client-name': 'web',
                                'x-apollo-operation-name': operation
                            },
                            body: JSON.stringify(body)
                        });
                        if (r.status === 401 || r.status === 403) return {__auth_error: true};
                        if (!r.ok) return {__error: r.status};
                        return await r.json();
                    }""",
                    {"operation": operation, "query": query, "variables": variables},
                )
                if not isinstance(res, dict) or res.get("__auth_error"):
                    raise AuthExpiredError("Action GraphQL returned unauthorized; sign in again.")
                if res.get("__error") or res.get("errors") or not res.get("data"):
                    raise RuntimeError(f"Action GraphQL error: {res}")
                return res["data"]

            offset = ""
            seen_offsets: set[str] = set()
            while True:
                variables: dict[str, Any] = {"limit": 14}
                if offset:
                    variables["offset"] = offset
                data = gql("ReceiptList", _LIST_QUERY, variables)
                rlist = data.get("receiptList") or {}
                rows = rlist.get("receipts") or []
                recent = False
                for row in rows:
                    rid = str(row.get("id") or "").strip()
                    if not rid:
                        continue
                    dt_raw = str(row.get("dateTime") or row.get("dateTimeFormat") or "")
                    date_str, _ = parse_date_time(dt_raw)
                    if is_before_since(date_str, since):
                        continue
                    recent = True
                    key = sha256_short(f"action|{rid}")
                    if db.is_seen("action", key):
                        continue

                    detail_data = gql("ReceiptDetails", _DETAIL_QUERY, {"receiptId": rid})
                    record = detail_data.get("receipt") or {}
                    payload = build_action_receipt_payload(record, fallback_datetime=dt_raw)
                    fname = f"{payload['date']}_action_{key}.json"
                    stage_json(queue_dir, "action", fname, payload)
                    db.mark_seen("action", key, fname)
                    queued += 1

                if not recent or not rlist.get("hasNext"):
                    break
                next_offset = str(rlist.get("offset") or "")
                if not next_offset or next_offset in seen_offsets or len(seen_offsets) > 50:
                    break
                seen_offsets.add(next_offset)
                offset = next_offset

            context.storage_state(path=session_path)
        finally:
            browser.close()

    return queued
