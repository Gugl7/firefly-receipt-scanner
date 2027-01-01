"""
Action Austria receipt poller (pure HTTP, no Chromium required).

Reads cookies from a saved session file (`action_state.json`) and queries
Action's GraphQL endpoint (`https://www.action.com/api/graphql`) directly via httpx,
staging structured `.json` receipts into `<queue_dir>/action/`.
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
    make_http_client,
    parse_date_time,
    parse_price,
    sha256_short,
    stage_json,
    update_session_cookies,
)

ACTION_GRAPHQL_URL = "https://www.action.com/api/graphql"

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
    dt_display = str(record.get("dateTimeFormat") or "")
    # Prefer ISO fallback_datetime from ReceiptList for the date, and pull local clock HH:MM from dateTimeFormat
    if fallback_datetime:
        date_str, time_str = parse_date_time(fallback_datetime)
        if dt_display:
            _, display_time = parse_date_time(dt_display)
            if display_time:
                time_str = display_time
    else:
        date_str, time_str = parse_date_time(dt_display)
    dt_raw = dt_display or fallback_datetime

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
        print(f"[action] Session file not found ({session_path}); skipping. Upload action_state.json in Connections tab.")
        return 0

    cookies = load_session_cookies(session_path, "action.com")
    if not cookies:
        raise AuthExpiredError("Action session file has no action.com cookies; sign in again.")

    base_headers = {
        "Content-Type": "application/json",
        "Accept-Language": "de-AT",
        "apollographql-client-name": "web",
        "Origin": "https://www.action.com",
        "Referer": "https://www.action.com/de-at/mein-action",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    }

    queued = 0
    with make_http_client(cookies=cookies, timeout=30.0, follow_redirects=False) as client:
        # Warm up account page first so Action's server can rotate short-lived access cookies via Set-Cookie
        try:
            warm = client.get(
                "https://www.action.com/de-at/mein-action",
                headers={
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "de-AT,de;q=0.9",
                    "User-Agent": base_headers["User-Agent"],
                },
                follow_redirects=True,
            )
            if warm.cookies:
                update_session_cookies(session_path, ".action.com", dict(warm.cookies))
        except Exception:
            pass

        def gql(operation: str, query: str, variables: dict[str, Any]) -> dict[str, Any]:
            headers = dict(base_headers, **{"x-apollo-operation-name": operation})
            body = {
                "operationName": operation,
                "query": query,
                "variables": variables,
                "extensions": {"headers": {"Accept-Language": "de-AT"}},
            }
            resp = client.post(ACTION_GRAPHQL_URL, json=body, headers=headers)
            if resp.status_code in (401, 403, 302, 303):
                raise AuthExpiredError(f"Action session expired (HTTP {resp.status_code}); sign in again.")
            resp.raise_for_status()
            update_session_cookies(session_path, ".action.com", dict(resp.cookies))
            data = resp.json()
            if data.get("errors"):
                err_str = str(data.get("errors"))
                if any(
                    tok in err_str.upper()
                    for tok in ("USER_LOGGED_OUT", "UNAUTHENTICATED", "INVALID ACCESS", "REFRESH TOKEN")
                ):
                    raise AuthExpiredError(f"Action session expired: {err_str[:200]}")
                raise RuntimeError(f"Action GraphQL error: {data}")
            if not data.get("data"):
                raise RuntimeError(f"Action GraphQL error: {data}")
            return data["data"]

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

    return queued
