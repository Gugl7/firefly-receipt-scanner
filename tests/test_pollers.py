import json
import os
import sys
import tempfile
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

for mod in ["httpx"]:
    try:
        __import__(mod)
    except (ImportError, AttributeError):
        if mod not in sys.modules:
            sys.modules[mod] = MagicMock()

from app.queue_inbox import load_queued_json_receipt, summarize_queue
from pollers.action_poller import build_action_receipt_payload
from pollers.browser_session import _restore_session_cookies, normalize_playwright_cookie
from pollers.common import PollerDB, stage_json
from pollers.dm_poller import filter_dm_store_receipts
from pollers.joe_poller import parse_webdav_propfind
from pollers.obi_poller import build_obi_receipt_payload
from pollers.revolut_poller import build_revolut_transaction_payload


def test_dm_store_filter():
    print("Testing dm store receipt filter...")
    page = {
        "purchaseHistoryItems": [
            {"id": "1", "purchaseType": "MARKET", "totalAmount": "12.65"},
            {"id": "2", "purchaseType": "ONLINE", "totalAmount": "25.00"},
        ]
    }
    store_only = filter_dm_store_receipts(page)
    assert len(store_only) == 1 and store_only[0]["id"] == "1"
    print("dm filter test passed!")


def test_action_payload():
    print("Testing Action GraphQL receipt payload builder...")
    record = {
        "id": "act-123",
        "receiptNumber": "R-999",
        "dateTimeFormat": "14.12.2026 16:45",
        "store": {"name": "Wien Favoriten", "address": "Favoritenstr 1"},
        "price": {"currency": "EUR", "total": "14,95"},
        "products": [
            {"quantity": "2", "description": "Kerze", "totalPriceFormat": "4,98 €"},
            {"quantity": "1", "description": "Box", "totalPriceFormat": "9,97 €"},
        ],
    }
    payload = build_action_receipt_payload(record)
    assert payload["store_name"] == "Action"
    assert payload["amount"] == 14.95
    assert payload["date"] == "2026-12-14"
    assert payload["time"] == "16:45"
    assert payload["transaction_type"] == "withdrawal"
    assert "2 × Kerze" in payload["ocr_text"]

    # Also test German full-text dateTimeFormat like "Freitag, 18. Dezember 2026 um 14:02"
    de_record = dict(record, dateTimeFormat="Freitag, 18. Dezember 2026 um 14:02")
    de_payload = build_action_receipt_payload(de_record)
    assert de_payload["date"] == "2026-12-18", f"Got {de_payload}"
    assert de_payload["time"] == "14:02", f"Got {de_payload}"
    print("Action payload test passed!")


def test_obi_payload():
    print("Testing OBI receipt payload builder...")
    purchase = {
        "purchaseDate": {"date": "2026-11-20T10:15:00+01:00"},
        "storeName": "OBI Wien St. Marx",
        "totalPrice": "42,50 €",
        "details": {
            "articleGroup": {
                "articles": [
                    {"title": "Schrauben Set", "count": "1", "totalPrice": "12,50 €", "isReturn": False},
                    {"title": "Bohrer", "count": "2", "totalPrice": "30,00 €", "isReturn": False},
                ],
                "subtotalLists": [[{"title": "Summe", "price": "42,50 €"}]],
            }
        },
    }
    ref, payload = build_obi_receipt_payload(purchase)
    assert "OBI Wien St. Marx" in ref
    assert payload["store_name"] == "OBI"
    assert payload["amount"] == 42.50
    assert payload["date"] == "2026-11-20"
    assert payload["time"] == "10:15"
    assert "2 × Bohrer" in payload["ocr_text"]
    print("OBI payload test passed!")


def test_revolut_payload():
    print("Testing Revolut Enable Banking transaction payload builder...")
    # 1. Booked EUR purchase
    tx_debit = {
        "status": "BOOK",
        "credit_debit_indicator": "DBIT",
        "transaction_amount": {"amount": "19.80", "currency": "EUR"},
        "booking_date": "2026-12-18",
        "transaction_date": "2026-12-17",
        "creditor": {"name": "BILLA AG"},
        "remittance_information": ["Card payment BILLA"],
        "entry_reference": "rev-ref-001",
    }
    res = build_revolut_transaction_payload(tx_debit, account_name="Revolut")
    assert res is not None
    key, payload = res
    assert len(key) == 16
    assert payload["store_name"] == "BILLA AG"
    assert payload["amount"] == 19.80
    assert payload["date"] == "2026-12-17"
    assert payload["transaction_type"] == "withdrawal"
    assert payload["source_account"] == "Revolut"

    # 2. Pending transaction should be skipped
    tx_pending = dict(tx_debit, status="PDNG")
    assert build_revolut_transaction_payload(tx_pending) is None

    # 3. Top-up credit -> transfer
    tx_topup = {
        "status": "BOOK",
        "credit_debit_indicator": "CRDT",
        "transaction_amount": {"amount": "200.00", "currency": "EUR"},
        "booking_date": "2026-12-18",
        "debtor": {"name": "Bank99"},
        "remittance_information": ["Top-up"],
        "entry_reference": "rev-ref-002",
    }
    _, topup_payload = build_revolut_transaction_payload(tx_topup)
    assert topup_payload["transaction_type"] == "transfer"
    assert topup_payload["amount"] == 200.00
    print("Revolut payload test passed!")


def test_poller_db_and_queue_json_roundtrip():
    print("Testing PollerDB deduplication and queue_inbox JSON loading...")
    with tempfile.TemporaryDirectory() as root:
        db = PollerDB(os.path.join(root, "pollers.sqlite3"))
        qdir = os.path.join(root, "queue")

        assert not db.is_seen("action", "k1")
        payload = {
            "date": "2026-12-31",
            "amount": 4.86,
            "store_name": "Action",
            "description": "Purchase at Action (Wien - Hauptbahnhof)",
            "ocr_text": "Action · Wien - Hauptbahnhof\nFreitag, 18. Dezember 2026 um 14:02\nTotal 4.86 EUR",
        }
        path = stage_json(qdir, "action", "2026-12-31_action_k1.json", payload)
        db.mark_seen("action", "k1", "2026-12-31_action_k1.json")
        assert db.is_seen("action", "k1")

        summary = summarize_queue(qdir)
        assert summary["total"] == 1
        assert summary["by_source"] == {"action": 1}

        with open(path, "rb") as f:
            loaded = load_queued_json_receipt(f.read(), ["Groceries"], ["Monthly"])
        assert loaded["store_name"] == "Action"
        assert loaded["amount"] == 4.86
        assert loaded["date"] == "2026-12-18", f"Expected repaired date 2026-12-18, got {loaded['date']}"
        assert loaded["time"] == "14:02"
        assert loaded["available_categories"] == ["Groceries"]
        assert loaded["image_base64"] == ""
        assert "Action · Wien" in loaded["ocr_text"]
        assert "Action · Wien" in loaded["notes"]
    print("PollerDB and queue JSON roundtrip tests passed!")


def test_joe_webdav_propfind_parser():
    print("Testing Nextcloud WebDAV PROPFIND XML parser...")
    xml = """<?xml version="1.0"?>
    <d:multistatus xmlns:d="DAV:">
      <d:response>
        <d:href>/remote.php/dav/files/marko/Receipts/joe/</d:href>
        <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat>
      </d:response>
      <d:response>
        <d:href>/remote.php/dav/files/marko/Receipts/joe/Billa%20Bon.pdf</d:href>
        <d:propstat><d:prop>
          <d:resourcetype/>
          <d:getetag>"abc123"</d:getetag>
          <d:getcontentlength>4096</d:getcontentlength>
        </d:prop></d:propstat>
      </d:response>
      <d:response>
        <d:href>/remote.php/dav/files/marko/Receipts/joe/notes.txt</d:href>
        <d:propstat><d:prop><d:resourcetype/><d:getetag>"skip1"</d:getetag></d:prop></d:propstat>
      </d:response>
      <d:response>
        <d:href>/remote.php/dav/files/marko/Receipts/joe/subfolder/</d:href>
        <d:propstat><d:prop><d:resourcetype><d:collection/></d:resourcetype></d:prop></d:propstat>
      </d:response>
    </d:multistatus>
    """
    entries = parse_webdav_propfind(xml, "https://cloud.example.com/remote.php/dav/files/marko/Receipts/joe/")
    assert len(entries) == 1, f"Expected 1 receipt, got {entries}"
    assert entries[0]["filename"] == "Billa Bon.pdf"
    assert entries[0]["etag"] == "abc123"
    assert entries[0]["url"] == "https://cloud.example.com/remote.php/dav/files/marko/Receipts/joe/Billa%20Bon.pdf"
    print("Nextcloud WebDAV PROPFIND parser tests passed!")


def test_normalize_playwright_cookie():
    print("Testing Playwright cookie normalization...")
    c = normalize_playwright_cookie(
        {
            "name": "KEYCLOAK_IDENTITY",
            "value": "abc",
            "domain": "signin.dm.at",
            "path": "/auth/",
            "sameSite": "no_restriction",
            "secure": False,
            "httpOnly": True,
            "expirationDate": 1800000000.5,
        }
    )
    assert c is not None
    assert c["sameSite"] == "None"
    assert c["secure"] is True  # SameSite=None requires Secure=True in Chromium
    assert c["httpOnly"] is True
    assert c["expires"] == 1800000000.5
    assert normalize_playwright_cookie({"name": "", "domain": "dm.at"}) is None

    # Verify session-only cookies (expires=-1) are restored across Chromium restarts without overwriting persistent ones
    with tempfile.TemporaryDirectory() as root:
        sp = os.path.join(root, "obi_state.json")
        with open(sp, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "cookies": [
                        {"name": "OBI_SID", "value": "sess123", "domain": ".obi.at", "path": "/", "expires": -1},
                        {"name": "OBI_PERSIST", "value": "old", "domain": ".obi.at", "path": "/", "expires": 1900000000},
                    ]
                },
                f,
            )
        ctx = MagicMock()
        ctx.cookies.return_value = [
            {"name": "OBI_PERSIST", "value": "fresh", "domain": ".obi.at", "path": "/", "expires": 1900000000}
        ]
        _restore_session_cookies(ctx, sp)
        ctx.add_cookies.assert_called_once()
        restored = ctx.add_cookies.call_args[0][0]
        assert len(restored) == 1 and restored[0]["name"] == "OBI_SID"

    print("Playwright cookie normalization test passed!")


if __name__ == "__main__":
    test_dm_store_filter()
    test_action_payload()
    test_obi_payload()
    test_revolut_payload()
    test_poller_db_and_queue_json_roundtrip()
    test_joe_webdav_propfind_parser()
    test_normalize_playwright_cookie()
    print("\nAll poller unit tests passed successfully!")
