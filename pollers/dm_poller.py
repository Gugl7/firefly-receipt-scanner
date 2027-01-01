"""
dm Austria eBon PDF poller.

When Chromium + playwright-core are available (default inside `receipt-pollers`),
runs inside a persistent per-store Chromium profile (`browser_profiles/dm`) and
calls `window.DmAuthenticationApi.authFetch(...)` on `https://account.dm.at/purchases`
— matching `automatic-invoice`'s `DmAccount.kt` so dm's own JS silently renews
short-lived Bearer JWTs using long-lived `signin.dm.at` SSO cookies.

Falls back to direct httpx when running without a browser runtime.
"""

import base64
from datetime import date
import json
import os
import re
from typing import Any
from urllib.parse import urlencode, urlparse

import httpx

from .browser_session import has_browser_runtime, open_store_page
from .common import (
    AuthExpiredError,
    PollerDB,
    is_before_since,
    load_session_cookies,
    load_session_state,
    make_http_client,
    parse_date_time,
    sha256_short,
    stage_bytes,
    update_session_cookies,
)

DM_START_URL = "https://account.dm.at/purchases"
DM_LIST_URL = "https://purchasehistory-prod.services.dmtech.com/v1/purchasehistory"
DM_EBON_URL = "https://ebon-prod.services.dmtech.com/api/customer/ebons"
MAX_PDF_BYTES = 4 * 1024 * 1024


def filter_dm_store_receipts(page_data: dict[str, Any]) -> list[dict[str, Any]]:
    """Filter dm purchase history to in-store (MARKET) purchases with eBons."""
    items = page_data.get("purchaseHistoryItems") or []
    return [row for row in items if isinstance(row, dict) and row.get("purchaseType") == "MARKET"]


def _is_dm_purchases_url(url: str) -> bool:
    p = urlparse(url or "")
    return p.scheme == "https" and p.hostname == "account.dm.at" and bool(re.match(r"^/purchases/?$", p.path))


def _dm_browser_fetch_json(page: Any, url: str) -> dict[str, Any]:
    """Execute `window.DmAuthenticationApi.authFetch(url, {headers: {Src: 'web'}})` inside dm's page."""
    js = """
    async (targetUrl) => {
      for (let i = 0; i < 60 && !(window.DmAuthenticationApi && window.DmAuthenticationApi.authFetch); i++) {
        await new Promise(r => setTimeout(r, 250));
      }
      if (!(window.DmAuthenticationApi && window.DmAuthenticationApi.authFetch)) {
        return { error: 'no_auth_api', status: 0 };
      }
      const resp = await window.DmAuthenticationApi.authFetch(targetUrl, { headers: { Src: 'web' } });
      const text = await resp.text();
      return { status: resp.status, ok: resp.ok, text };
    }
    """
    last_err: Exception | None = None
    for attempt in range(2):
        try:
            res = page.evaluate(js, url)
        except Exception as e:
            # DmAuthenticationApi may trigger a silent SSO navigation/reload on first call
            last_err = e
            if attempt == 0:
                page.wait_for_timeout(2500)
                if not _is_dm_purchases_url(page.url):
                    raise AuthExpiredError("dm redirected to sign-in; reconnect dm in Connections tab.") from e
                continue
            raise
        if not isinstance(res, dict):
            raise RuntimeError("Unexpected dm browser fetch result")
        if res.get("error") == "no_auth_api":
            if not _is_dm_purchases_url(page.url):
                raise AuthExpiredError("dm redirected to sign-in; reconnect dm in Connections tab.")
            raise AuthExpiredError("dm login helper (DmAuthenticationApi) did not load; reconnect dm.")
        status = int(res.get("status") or 0)
        if status in (401, 403):
            if attempt == 0:
                page.reload(wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(2000)
                if not _is_dm_purchases_url(page.url):
                    raise AuthExpiredError("dm session expired; reconnect dm in Connections tab.")
                continue
            raise AuthExpiredError(f"dm session expired (HTTP {status}); reconnect dm in Connections tab.")
        if not res.get("ok"):
            raise RuntimeError(f"dm purchase history HTTP {status}: {str(res.get('text') or '')[:200]}")
        return json.loads(res.get("text") or "{}")
    raise RuntimeError(f"dm browser fetch failed: {last_err}")


def _dm_browser_fetch_pdf(page: Any, receipt_id: str) -> bytes | None:
    """Download eBon PDF through `DmAuthenticationApi.authFetch` and return raw PDF bytes."""
    url = f"{DM_EBON_URL}/{receipt_id}/download"
    js = """
    async ([targetUrl, maxBytes]) => {
      const resp = await window.DmAuthenticationApi.authFetch(targetUrl, { headers: { Src: 'web' } });
      if (!resp.ok) return { status: resp.status, b64: null };
      const blob = await resp.blob();
      if (blob.size > maxBytes) return { status: 413, b64: null };
      const dataUrl = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(new Error('FileReader failed'));
        reader.readAsDataURL(blob);
      });
      const idx = String(dataUrl).indexOf(',');
      return { status: resp.status, b64: idx >= 0 ? String(dataUrl).slice(idx + 1) : '' };
    }
    """
    res = page.evaluate(js, [url, MAX_PDF_BYTES])
    if not isinstance(res, dict):
        return None
    status = int(res.get("status") or 0)
    if status in (401, 403):
        raise AuthExpiredError(f"dm eBon download unauthorized (HTTP {status}); reconnect dm.")
    b64 = res.get("b64")
    if not b64:
        print(f"[dm] Could not download eBon PDF for {receipt_id} (HTTP {status}); skipping.")
        return None
    raw = base64.b64decode(b64)
    if not raw.startswith(b"%PDF-"):
        print(f"[dm] Downloaded eBon for {receipt_id} is not a PDF; skipping.")
        return None
    return raw


def test_dm_session(session_path: str) -> tuple[str, str]:
    """Verify dm persistent browser session (renewing short-lived JWT automatically)."""
    if not os.path.isfile(session_path):
        return "not_configured", "Not connected"
    try:
        with open_store_page(
            source="dm",
            session_path=session_path,
            start_url=DM_START_URL,
            is_ready_url=_is_dm_purchases_url,
            landing_urls=("https://account.dm.at", "https://www.dm.at"),
        ) as page:
            data = _dm_browser_fetch_json(page, f"{DM_LIST_URL}?size=1")
            if not isinstance(data, dict) or data.get("purchaseHistoryItems") is None:
                return "error", "dm purchase history returned unexpected payload"
        return "ok", "dm persistent browser session valid"
    except AuthExpiredError as e:
        return "expired", str(e)
    except Exception as e:
        return "error", str(e)[:200]


def _poll_dm_browser(
    db: PollerDB,
    queue_dir: str,
    session_path: str,
    since: date | None = None,
) -> int:
    queued = 0
    with open_store_page(
        source="dm",
        session_path=session_path,
        start_url=DM_START_URL,
        is_ready_url=_is_dm_purchases_url,
        landing_urls=("https://account.dm.at", "https://www.dm.at"),
    ) as page:
        until = ""
        seen_cursors: set[str] = set()
        while True:
            params: dict[str, str] = {"size": "20"}
            if until:
                params["untilDateTimePlaced"] = until
            page_data = _dm_browser_fetch_json(page, f"{DM_LIST_URL}?{urlencode(params)}")
            if not isinstance(page_data, dict) or page_data.get("ebonFailed"):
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

                pdf_bytes = _dm_browser_fetch_pdf(page, receipt_id)
                if not pdf_bytes:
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

    return queued


# --- Pure-HTTP fallback (used only when Chromium/playwright-core is not installed) ---

def _extract_dm_bearer_token(state: dict[str, Any]) -> str | None:
    direct = str(state.get("dm_access_token") or "").strip()
    if direct:
        return direct
    for origin in state.get("origins") or []:
        for entry in origin.get("localStorage") or []:
            val = str(entry.get("value") or "")
            if "access_token" in val or "accessToken" in val:
                try:
                    parsed = json.loads(val)
                    if isinstance(parsed, dict):
                        tok = parsed.get("access_token") or parsed.get("accessToken")
                        if tok and isinstance(tok, str):
                            return tok.strip()
                except Exception:
                    pass
    return None


def _poll_dm_http(
    db: PollerDB,
    queue_dir: str,
    session_path: str,
    since: date | None = None,
) -> int:
    state = load_session_state(session_path)
    cookies = load_session_cookies(session_path, "dm.at")
    bearer = _extract_dm_bearer_token(state)

    headers = {
        "Src": "web",
        "Accept": "application/json",
        "Origin": "https://account.dm.at",
        "Referer": "https://account.dm.at/purchases",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    }
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"

    queued = 0
    with make_http_client(cookies=cookies, timeout=30.0) as client:
        until = ""
        seen_cursors: set[str] = set()
        while True:
            params: dict[str, str] = {"size": "20"}
            if until:
                params["untilDateTimePlaced"] = until
            resp = client.get(DM_LIST_URL, params=params, headers=headers)
            if resp.status_code in (401, 403):
                raise AuthExpiredError("dm session/token expired; reconnect dm in Connections tab.")
            if resp.cookies:
                update_session_cookies(session_path, ".dm.at", dict(resp.cookies))
            resp.raise_for_status()
            page_data = resp.json()
            if not isinstance(page_data, dict) or page_data.get("ebonFailed"):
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

                dl_resp = client.get(f"{DM_EBON_URL}/{receipt_id}/download", headers=headers)
                if dl_resp.status_code in (401, 403):
                    raise AuthExpiredError("dm eBon download unauthorized; reconnect dm in Connections tab.")
                if not dl_resp.is_success or not dl_resp.content.startswith(b"%PDF-"):
                    continue
                fname = f"{date_str}_dm_{key}.pdf"
                stage_bytes(queue_dir, "dm", fname, dl_resp.content)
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

    return queued


def poll_dm(
    db: PollerDB,
    queue_dir: str,
    session_path: str,
    since: date | None = None,
) -> int:
    if not os.path.isfile(session_path):
        print(f"[dm] Session file not found ({session_path}); skipping. Connect dm in Connections tab.")
        return 0

    if has_browser_runtime():
        return _poll_dm_browser(db, queue_dir, session_path, since=since)
    return _poll_dm_http(db, queue_dir, session_path, since=since)
