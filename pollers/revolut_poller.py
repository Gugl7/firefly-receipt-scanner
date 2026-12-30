"""
Revolut (via Enable Banking API) transaction poller.

Authenticates to https://api.enablebanking.com with an RS256 JWT signed by your
Enable Banking private key PEM, fetches booked EUR transactions for your linked
Revolut account UID, and stages structured `.json` items into `<queue_dir>/revolut/`.
"""

from datetime import date, datetime, timedelta, timezone
import json
import os
import re
from typing import Any

import httpx

from .common import (
    AuthExpiredError,
    PollerDB,
    is_before_since,
    parse_price,
    sha256_short,
    stage_json,
)

ENABLE_BANKING_API = "https://api.enablebanking.com"

_REFUND_RE = re.compile(
    r"\b(?:refund(?:ed)?|rückerstattung|erstattung|rückzahlung|retoure|reimbursement)\b",
    re.IGNORECASE,
)
_TOPUP_RE = re.compile(
    r"\b(?:top[ -]?up|cash\s+load|aufladung|kartenaufladung|aufgeladen|bank\s*99)\b",
    re.IGNORECASE,
)


def create_enable_banking_jwt(app_id: str, private_key_pem: str) -> str:
    """Create a short-lived RS256 JWT for Enable Banking API authentication."""
    import jwt

    now = int(datetime.now(timezone.utc).timestamp())
    payload = {
        "iss": "enablebanking.com",
        "aud": "api.enablebanking.com",
        "iat": now,
        "exp": now + 300,
    }
    return jwt.encode(
        payload,
        private_key_pem,
        algorithm="RS256",
        headers={"typ": "JWT", "kid": app_id},
    )


def build_revolut_transaction_payload(
    tx: dict[str, Any],
    account_name: str = "Revolut",
    occurrence_counts: dict[str, int] | None = None,
) -> tuple[str, dict[str, Any]] | None:
    """Convert an Enable Banking booked EUR transaction into (dedup_key, queued JSON payload)."""
    if str(tx.get("status") or "").upper() != "BOOK":
        return None

    indicator = str(tx.get("credit_debit_indicator") or "").upper()
    if indicator not in ("CRDT", "DBIT"):
        return None
    is_credit = indicator == "CRDT"

    amt_obj = tx.get("transaction_amount") or {}
    if str(amt_obj.get("currency") or "").upper() != "EUR":
        return None
    amount_val = parse_price(amt_obj.get("amount"))
    if amount_val is None or abs(amount_val) <= 0:
        return None
    amount = round(abs(amount_val), 2)

    tx_date = (
        str(tx.get("transaction_date") or "").strip()
        or str(tx.get("booking_date") or "").strip()
        or str(tx.get("value_date") or "").strip()
    )
    if not tx_date:
        return None

    party_key = "debtor" if is_credit else "creditor"
    who = str((tx.get(party_key) or {}).get("name") or "").strip()
    remittance = " ".join(str(x).strip() for x in (tx.get("remittance_information") or []) if str(x).strip())
    code_desc = str((tx.get("bank_transaction_code") or {}).get("description") or "").strip()

    combined_text = " ".join(p for p in (who, remittance, code_desc) if p).strip()
    if not is_credit:
        tx_type = "withdrawal"
    elif _REFUND_RE.search(combined_text):
        tx_type = "deposit"
    elif _TOPUP_RE.search(combined_text):
        tx_type = "transfer"
    else:
        tx_type = "deposit"

    ref = str(tx.get("entry_reference") or "").strip()
    if not ref:
        pattern = json.dumps([tx_date, indicator, amount, who, remittance, tx.get("reference_number") or ""])
        counts = occurrence_counts if occurrence_counts is not None else {}
        idx = counts.get(pattern, 0)
        counts[pattern] = idx + 1
        ref = f"{pattern}|{idx}"

    key = sha256_short(f"revolut|{account_name}|{ref}")
    store_name = who or remittance[:80] or code_desc or "Revolut Transaction"
    description = remittance[:140] or (f"Payment to {store_name}" if not is_credit else f"Credit from {store_name}")

    summary_lines = [
        f"{account_name} · Booked {tx.get('booking_date') or tx_date}",
        who,
        remittance,
        code_desc,
        f"{'+' if is_credit else '-'}{amount:.2f} EUR",
    ]
    ocr_text = "\n".join(ln for ln in summary_lines if ln)

    payload = {
        "date": tx_date[:10],
        "time": "",
        "amount": amount,
        "store_name": store_name,
        "description": description,
        "category": "",
        "budget": "",
        "payment_method": "card" if not is_credit else "",
        "card_last_four": "",
        "transaction_type": tx_type,
        "source_account": account_name,
        "ocr_text": ocr_text,
    }
    return key, payload


def poll_revolut(
    db: PollerDB,
    queue_dir: str,
    app_id: str,
    private_key_path: str,
    account_uid: str,
    account_name: str = "Revolut",
    since: date | None = None,
) -> int:
    if not app_id or not account_uid or not private_key_path or not os.path.isfile(private_key_path):
        print("[revolut] Enable Banking credentials not configured; skipping.")
        return 0

    with open(private_key_path, "r", encoding="utf-8") as f:
        pem = f.read()

    token = create_enable_banking_jwt(app_id, pem)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    start_date = (since - timedelta(days=1)) if since else (date.today() - timedelta(days=30))
    queued = 0
    seen_pages: set[str] = set()
    occurrences: dict[str, int] = {}
    continuation = ""

    with httpx.Client(timeout=30.0) as client:
        while True:
            params: dict[str, str] = {
                "date_from": start_date.isoformat(),
                "transaction_status": "BOOK",
            }
            if continuation:
                params["continuation_key"] = continuation

            resp = client.get(
                f"{ENABLE_BANKING_API}/accounts/{account_uid}/transactions",
                headers=headers,
                params=params,
            )
            if resp.status_code in (401, 403, 404):
                raise AuthExpiredError(
                    f"Enable Banking auth/consent expired (HTTP {resp.status_code}). Re-authorize Revolut."
                )
            resp.raise_for_status()
            data = resp.json()

            for tx in data.get("transactions") or []:
                built = build_revolut_transaction_payload(tx, account_name=account_name, occurrence_counts=occurrences)
                if built is None:
                    continue
                key, payload = built
                if is_before_since(payload["date"], since):
                    continue
                if db.is_seen("revolut", key):
                    continue

                fname = f"{payload['date']}_revolut_{key}.json"
                stage_json(queue_dir, "revolut", fname, payload)
                db.mark_seen("revolut", key, fname)
                queued += 1

            continuation = str(data.get("continuation_key") or "").strip()
            if not continuation or continuation in seen_pages or len(seen_pages) > 100:
                break
            seen_pages.add(continuation)

    return queued
