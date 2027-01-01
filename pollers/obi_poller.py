"""
OBI Austria (heyOBI) store receipt poller.

When Chromium + playwright-core are available (default inside `receipt-pollers`),
runs inside a persistent per-store Chromium profile (`browser_profiles/obi`)
on `https://www.obi.at/heyobi/customer-center/orders/store` and fetches store
purchases in-page — matching `automatic-invoice`'s `ObiAccount.kt`.

Falls back to direct httpx when running without a browser runtime.
"""

from datetime import date
import json
import os
import re
from typing import Any
from urllib.parse import urlparse

import httpx

from .browser_session import has_browser_runtime, open_store_page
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

OBI_START_URL = "https://www.obi.at/heyobi/customer-center/orders/store"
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


def _is_obi_orders_url(url: str) -> bool:
    p = urlparse(url or "")
    return p.scheme == "https" and p.hostname == "www.obi.at" and bool(
        re.match(r"^/heyobi/customer-center/orders/store/?$", p.path)
    )


OBI_LANDING_URLS = (
    "https://www.obi.at",
    "https://www.obi.at/heyobi",
    "https://www.obi.at/heyobi/customer-center",
)


def _obi_browser_fetch(page: Any) -> dict[str, Any]:
    js = """
    async (mediaType) => {
      const resp = await fetch('/api/heyobi/v1/bffs/receipts/purchases', {
        credentials: 'same-origin',
        headers: {
          'Accept': mediaType,
          'Content-Type': mediaType,
          'X-Obi-Locale': 'de-AT'
        }
      });
      const text = await resp.text();
      return { status: resp.status, ok: resp.ok, text };
    }
    """
    for attempt in range(2):
        res = page.evaluate(js, OBI_MEDIA_TYPE)
        status = int(res.get("status") or 0)
        if status in (401, 403):
            if attempt == 0:
                # Give OBI's SPA a moment to finish silent auth refresh via reload
                page.reload(wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(2500)
                if not _is_obi_orders_url(page.url):
                    raise AuthExpiredError(f"OBI redirected to sign-in ({page.url}); reconnect OBI in Connections tab.")
                continue
            raise AuthExpiredError(f"OBI session expired (HTTP {status}); reconnect OBI in Connections tab.")
        if not res.get("ok"):
            raise RuntimeError(f"OBI API HTTP {status}: {str(res.get('text') or '')[:200]}")
        return json.loads(res.get("text") or "{}")
    raise AuthExpiredError("OBI session expired; reconnect OBI in Connections tab.")


def test_obi_session(session_path: str) -> tuple[str, str]:
    """Verify OBI persistent browser session."""
    if not os.path.isfile(session_path):
        return "not_configured", "Not connected"
    try:
        with open_store_page(
            source="obi",
            session_path=session_path,
            start_url=OBI_START_URL,
            is_ready_url=_is_obi_orders_url,
            landing_urls=OBI_LANDING_URLS,
        ) as page:
            data = _obi_browser_fetch(page)
            if not isinstance(data, dict) or data.get("purchaseGroups") is None:
                return "error", "OBI returned unexpected payload"
        return "ok", "OBI persistent browser session valid"
    except AuthExpiredError as e:
        return "expired", str(e)
    except Exception as e:
        return "error", str(e)[:200]


def _stage_obi_purchases(db: PollerDB, queue_dir: str, data: dict[str, Any], since: date | None) -> int:
    purchases: list[dict[str, Any]] = []
    for grp in data.get("purchaseGroups") or []:
        purchases.extend(grp.get("purchases") or [])

    queued = 0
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


def _poll_obi_browser(db: PollerDB, queue_dir: str, session_path: str, since: date | None = None) -> int:
    with open_store_page(
        source="obi",
        session_path=session_path,
        start_url=OBI_START_URL,
        is_ready_url=_is_obi_orders_url,
        landing_urls=OBI_LANDING_URLS,
    ) as page:
        data = _obi_browser_fetch(page)
    return _stage_obi_purchases(db, queue_dir, data, since)


def _poll_obi_http(db: PollerDB, queue_dir: str, session_path: str, since: date | None = None) -> int:
    cookies = load_session_cookies(session_path, "obi.at")
    if not cookies:
        raise AuthExpiredError("OBI session file has no obi.at cookies; sign in again.")

    headers = {
        "Accept": OBI_MEDIA_TYPE,
        "Content-Type": OBI_MEDIA_TYPE,
        "X-Obi-Locale": "de-AT",
        "Referer": OBI_START_URL,
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    }

    with httpx.Client(cookies=cookies, timeout=30.0, follow_redirects=False) as client:
        resp = client.get(OBI_API_URL, headers=headers)
        if resp.status_code in (401, 403, 302, 303):
            raise AuthExpiredError(f"OBI session expired (HTTP {resp.status_code}); sign in again.")
        resp.raise_for_status()
        data = resp.json()
        update_session_cookies(session_path, ".obi.at", dict(resp.cookies))

    return _stage_obi_purchases(db, queue_dir, data, since)


def poll_obi(
    db: PollerDB,
    queue_dir: str,
    session_path: str,
    since: date | None = None,
) -> int:
    if not os.path.isfile(session_path):
        print(f"[obi] Session file not found ({session_path}); skipping. Connect OBI in Connections tab.")
        return 0

    if has_browser_runtime():
        return _poll_obi_browser(db, queue_dir, session_path, since=since)
    return _poll_obi_http(db, queue_dir, session_path, since=since)
