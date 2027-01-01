"""
Connection management for receipt pollers (Lidl, dm, Action, OBI, Revolut, jö Bonus Club).

Stores credentials/sessions in `sessions_dir` (default `/data/sessions`), which is
shared between `receipt-scanner` (web UI) and `receipt-pollers` (background sync).
"""

import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import secrets
import shutil
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
import uuid

import httpx

from .queue_inbox import summarize_queue

# Lidl Plus AT OAuth PKCE constants (same as pollers/lidl_login_helper.py)
LIDL_AUTH_URL = "https://accounts.lidl.com/connect/authorize"
LIDL_TOKEN_URL = "https://accounts.lidl.com/connect/token"
LIDL_CLIENT_ID = "LidlPlusNativeClient"
LIDL_REDIRECT_URI = "com.lidlplus.app://callback"
LIDL_SCOPE = "openid profile offline_access lpprofile lpapis"
LIDL_BASIC_AUTH = "Basic TGlkbFBsdXNOYXRpdmVDbGllbnQ6c2VjcmV0"

ENABLE_BANKING_API = "https://api.enablebanking.com"

BROWSER_STORES = {
    "dm": {
        "title": "dm Austria",
        "subtitle": "Downloads in-store eBon PDFs from Meine Einkäufe",
        "url": "https://account.dm.at/purchases",
        "state_file": "dm_state.json",
    },
    "action": {
        "title": "Action Austria",
        "subtitle": "Imports receipts from Mein Action (GraphQL)",
        "url": "https://www.action.com/de-at/mein-action",
        "state_file": "action_state.json",
    },
    "obi": {
        "title": "OBI Austria",
        "subtitle": "Imports store purchases from heyOBI Einkäufe im Markt",
        "url": "https://www.obi.at/heyobi/customer-center/orders/store",
        "state_file": "obi_state.json",
    },
}


def _ensure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)


def _read_json(path: str) -> dict[str, Any] | None:
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_json(path: str, payload: dict[str, Any]) -> None:
    _ensure_dir(os.path.dirname(os.path.abspath(path)))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, path)


def _mtime_label(path: str) -> str:
    try:
        dt = datetime.fromtimestamp(os.path.getmtime(path), tz=timezone.utc)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except OSError:
        return ""


def get_connections_status(sessions_dir: str, queue_dir: str) -> list[dict[str, Any]]:
    """Return status cards for all 6 receipt sources."""
    q_summary = summarize_queue(queue_dir)
    by_src = q_summary.get("by_source", {})

    # 1. Lidl Plus AT
    health = _read_json(os.path.join(sessions_dir, ".connection_health.json")) or {}

    def _apply_health(card: dict[str, Any]) -> dict[str, Any]:
        h = health.get(card["id"])
        if isinstance(h, dict):
            card["health_state"] = h.get("state", "")
            card["health_message"] = h.get("message", "")
            card["health_checked_at"] = h.get("checked_at", "")
        else:
            card["health_state"] = ""
            card["health_message"] = ""
            card["health_checked_at"] = ""
        return card

    lidl_path = os.path.join(sessions_dir, "lidl_token.json")
    lidl_data = _read_json(lidl_path)
    lidl_connected = bool(
        (lidl_data and lidl_data.get("refresh_token"))
        or os.environ.get("LIDL_REFRESH_TOKEN", "").strip()
    )
    lidl_detail = (
        f"Refresh token saved ({_mtime_label(lidl_path)})"
        if lidl_data and lidl_data.get("refresh_token")
        else ("Configured via environment" if lidl_connected else "Not connected")
    )
    lidl_pending = _read_json(os.path.join(sessions_dir, ".lidl_pending.json"))

    cards: list[dict[str, Any]] = [
        {
            "id": "lidl",
            "title": "Lidl Plus Austria",
            "subtitle": "Fetches digital Lidl Plus AT receipts as thermal PDFs",
            "auth_type": "lidl_oauth",
            "connected": lidl_connected,
            "detail": lidl_detail,
            "queued_count": by_src.get("lidl", 0),
            "pending_auth_url": lidl_pending.get("auth_url") if lidl_pending else "",
        }
    ]

    # 2. dm, Action, OBI (Playwright browser session JSON)
    for src_id, meta in BROWSER_STORES.items():
        st_path = os.path.join(sessions_dir, meta["state_file"])
        connected = os.path.isfile(st_path) and os.path.getsize(st_path) > 10
        cards.append(
            {
                "id": src_id,
                "title": meta["title"],
                "subtitle": meta["subtitle"],
                "auth_type": "browser_session",
                "connected": connected,
                "detail": f"Session saved ({_mtime_label(st_path)})" if connected else "Not connected",
                "queued_count": by_src.get(src_id, 0),
                "portal_url": meta["url"],
                "helper_cmd": f"python3 pollers/login_helper.py {src_id}",
            }
        )

    # 3. Revolut via Enable Banking
    rev_path = os.path.join(sessions_dir, "revolut_config.json")
    rev_data = _read_json(rev_path)
    cert_path = os.path.join(sessions_dir, "enable_banking_cert.pem")
    has_cert = os.path.isfile(cert_path)
    rev_pending = _read_json(os.path.join(sessions_dir, ".revolut_pending.json"))
    rev_connected = bool(
        (rev_data and rev_data.get("app_id") and rev_data.get("account_uid"))
        or (os.environ.get("ENABLE_BANKING_APP_ID") and os.environ.get("ENABLE_BANKING_ACCOUNT_UID"))
    )
    if rev_data and rev_data.get("account_uid"):
        until = rev_data.get("valid_until", "")[:10]
        acc_label = rev_data.get("account_name") or "Revolut"
        rev_detail = f"Connected to {acc_label}" + (f" (consent until {until})" if until else "")
    elif rev_connected:
        rev_detail = "Configured via environment"
    else:
        rev_detail = "Certificate ready — enter Enable Banking App ID" if has_cert else "Not connected"

    cards.append(
        {
            "id": "revolut",
            "title": "Revolut (Enable Banking)",
            "subtitle": "Imports booked EUR transactions via Open Banking (PSD2)",
            "auth_type": "enable_banking",
            "connected": rev_connected,
            "detail": rev_detail,
            "queued_count": by_src.get("revolut", 0),
            "has_cert": has_cert,
            "pending": rev_pending or {},
        }
    )

    # 4. jö Bonus Club (Nextcloud WebDAV folder or local drop folder)
    joe_dir = os.path.join(queue_dir, "joe") if queue_dir else "/data/queue/joe"
    joe_cfg = _read_json(os.path.join(sessions_dir, "joe_nextcloud.json")) or {}
    joe_nc_url = str(joe_cfg.get("webdav_url") or os.environ.get("NEXTCLOUD_WEBDAV_URL") or "").strip()
    joe_nc_user = str(joe_cfg.get("username") or os.environ.get("NEXTCLOUD_USERNAME") or "").strip()
    joe_nc_pass = str(joe_cfg.get("password") or os.environ.get("NEXTCLOUD_PASSWORD") or "").strip()
    joe_nc_configured = bool(joe_nc_url and joe_nc_user and joe_nc_pass)
    cards.append(
        {
            "id": "joe",
            "title": "jö Bonus Club (Nextcloud Folder)",
            "subtitle": "BILLA, BILLA PLUS, BIPA, PENNY, ADEG — syncs receipts from a Nextcloud WebDAV folder",
            "auth_type": "nextcloud_webdav",
            "connected": joe_nc_configured,
            "detail": (
                f"Syncing {joe_nc_url} as {joe_nc_user}"
                if joe_nc_configured
                else f"Local drop folder {joe_dir} (or connect Nextcloud WebDAV below)"
            ),
            "queued_count": by_src.get("joe", 0),
            "drop_path": joe_dir,
            "webdav_url": joe_nc_url,
            "username": joe_nc_user,
            "delete_after_queue": bool(joe_cfg.get("delete_after_queue", False)),
        }
    )

    return [_apply_health(c) for c in cards]


# --- Lidl Plus PKCE OAuth ---

def start_lidl_oauth(sessions_dir: str) -> str:
    """Generate a Lidl Plus AT PKCE authorization URL and persist verifier."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    params = {
        "client_id": LIDL_CLIENT_ID,
        "redirect_uri": LIDL_REDIRECT_URI,
        "response_type": "code",
        "scope": LIDL_SCOPE,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "Country": "AT",
        "language": "de-AT",
    }
    auth_url = f"{LIDL_AUTH_URL}?{urlencode(params)}"
    _write_json(
        os.path.join(sessions_dir, ".lidl_pending.json"),
        {
            "code_verifier": verifier,
            "auth_url": auth_url,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
    )
    return auth_url


def extract_oauth_code(callback_input: str) -> str:
    raw = (callback_input or "").strip()
    if not raw:
        raise ValueError("Please paste the callback URL or authorization code.")
    if "code=" in raw:
        parsed = urlparse(raw)
        qs = parse_qs(parsed.query)
        codes = qs.get("code")
        if codes and codes[0].strip():
            return codes[0].strip()
    return raw


def finish_lidl_oauth(sessions_dir: str, callback_input: str) -> dict[str, Any]:
    """Exchange the pasted Lidl callback URL/code for a refresh token and save it."""
    pending_path = os.path.join(sessions_dir, ".lidl_pending.json")
    pending = _read_json(pending_path)
    if not pending or not pending.get("code_verifier"):
        raise ValueError("No pending Lidl sign-in found. Click 'Start Lidl Sign-In' first.")

    code = extract_oauth_code(callback_input)
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": LIDL_REDIRECT_URI,
        "code_verifier": pending["code_verifier"],
    }
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            LIDL_TOKEN_URL,
            data=form,
            headers={
                "Authorization": LIDL_BASIC_AUTH,
                "Content-Type": "application/x-www-form-urlencoded",
            },
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Lidl token exchange failed (HTTP {resp.status_code}): {resp.text[:300]}")
        data = resp.json()

    refresh_token = str(data.get("refresh_token") or "").strip()
    if not refresh_token:
        raise RuntimeError("Lidl did not return a refresh_token. Try starting sign-in again.")

    saved = {
        "refresh_token": refresh_token,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_json(os.path.join(sessions_dir, "lidl_token.json"), saved)
    _clear_health(sessions_dir, "lidl")
    try:
        os.remove(pending_path)
    except OSError:
        pass
    return saved


# --- Browser session stores (dm, Action, OBI) ---

def save_browser_session(sessions_dir: str, source: str, raw_bytes: bytes) -> str:
    """Validate and save Playwright storage_state JSON for dm, action, or obi."""
    src = source.strip().lower()
    if src not in BROWSER_STORES:
        raise ValueError(f"Unsupported browser session source: {source}")

    try:
        parsed = json.loads(raw_bytes.decode("utf-8"))
    except Exception as e:
        raise ValueError(f"Uploaded file is not valid JSON: {e}") from e

    if not isinstance(parsed, dict) or ("cookies" not in parsed and "origins" not in parsed):
        raise ValueError("Invalid Playwright session file: expected 'cookies' or 'origins' keys.")

    out_path = os.path.join(sessions_dir, BROWSER_STORES[src]["state_file"])
    _write_json(out_path, parsed)
    _clear_health(sessions_dir, src)
    return out_path


# --- Revolut / Enable Banking ---

def ensure_enable_banking_cert(sessions_dir: str) -> tuple[str, str]:
    """Generate (if missing) an RSA-2048 key + self-signed X.509 cert for Enable Banking."""
    _ensure_dir(sessions_dir)
    key_path = os.path.join(sessions_dir, "enable_banking_key.pem")
    cert_path = os.path.join(sessions_dir, "enable_banking_cert.pem")

    if os.path.isfile(key_path) and os.path.isfile(cert_path):
        with open(cert_path, "r", encoding="utf-8") as f:
            return key_path, f.read()

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now = datetime.now(timezone.utc)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Firefly Receipt Scanner AIS")])
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=730))
        .sign(private_key, hashes.SHA256())
    )

    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)

    with open(key_path, "wb") as kf:
        kf.write(key_pem)
    os.chmod(key_path, 0o600)
    with open(cert_path, "wb") as cf:
        cf.write(cert_pem)

    return key_path, cert_pem.decode("utf-8")


def _enable_banking_jwt(app_id: str, key_path: str) -> str:
    import jwt

    with open(key_path, "r", encoding="utf-8") as f:
        pem = f.read()
    now = int(datetime.now(timezone.utc).timestamp())
    return jwt.encode(
        {"iss": "enablebanking.com", "aud": "api.enablebanking.com", "iat": now, "exp": now + 300},
        pem,
        algorithm="RS256",
        headers={"typ": "JWT", "kid": app_id},
    )


def start_revolut_auth(
    sessions_dir: str,
    app_id: str,
    redirect_url: str,
    bank_name: str = "Revolut",
    country: str = "AT",
) -> str:
    """Start Enable Banking OAuth consent for Revolut and return the bank consent URL."""
    clean_app_id = str(uuid.UUID(app_id.strip()))
    clean_redirect = redirect_url.strip()
    if not clean_redirect.startswith("http"):
        raise ValueError("Redirect URL must start with https:// or http://")

    key_path, _ = ensure_enable_banking_cert(sessions_dir)
    token = _enable_banking_jwt(clean_app_id, key_path)
    state = secrets.token_urlsafe(16)
    valid_until = (datetime.now(timezone.utc) + timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ")

    payload = {
        "access": {
            "valid_until": valid_until,
            "transactions": True,
            "balances": False,
            "transactions_extended_history": False,
        },
        "aspsp": {"name": bank_name.strip() or "Revolut", "country": country.strip().upper() or "AT"},
        "psu_type": "personal",
        "redirect_url": clean_redirect,
        "state": state,
    }
    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            f"{ENABLE_BANKING_API}/auth",
            json=payload,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Enable Banking /auth failed (HTTP {resp.status_code}): {resp.text[:300]}")
        data = resp.json()

    auth_url = str(data.get("url") or "").strip()
    if not auth_url:
        raise RuntimeError("Enable Banking did not return an authorization URL.")

    _write_json(
        os.path.join(sessions_dir, ".revolut_pending.json"),
        {
            "app_id": clean_app_id,
            "state": state,
            "redirect_url": clean_redirect,
            "auth_url": auth_url,
            "bank_name": bank_name.strip() or "Revolut",
            "accounts": [],
        },
    )
    return auth_url


def finish_revolut_auth(sessions_dir: str, callback_url: str) -> dict[str, Any]:
    """Exchange Enable Banking callback URL for session + EUR account options."""
    pending_path = os.path.join(sessions_dir, ".revolut_pending.json")
    pending = _read_json(pending_path)
    if not pending or not pending.get("app_id"):
        raise ValueError("No pending Revolut authorization found. Click 'Start Revolut Auth' first.")

    parsed = urlparse(callback_url.strip())
    qs = parse_qs(parsed.query)
    code = (qs.get("code") or [""])[0].strip()
    state = (qs.get("state") or [""])[0].strip()
    if not code:
        raise ValueError("Callback URL does not contain a 'code' query parameter.")
    if pending.get("state") and state and state != pending["state"]:
        raise ValueError("State mismatch — please start Revolut authorization again.")

    key_path = os.path.join(sessions_dir, "enable_banking_key.pem")
    token = _enable_banking_jwt(pending["app_id"], key_path)

    with httpx.Client(timeout=20.0) as client:
        resp = client.post(
            f"{ENABLE_BANKING_API}/sessions",
            json={"code": code},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Enable Banking /sessions failed (HTTP {resp.status_code}): {resp.text[:300]}")
        session = resp.json()

    eur_accounts = []
    for acc in session.get("accounts") or []:
        if str(acc.get("currency") or "").upper() != "EUR":
            continue
        uid = str(acc.get("uid") or "").strip()
        if not uid:
            continue
        iban = str((acc.get("account_id") or {}).get("iban") or "").strip()
        label = str(acc.get("name") or acc.get("product") or "Revolut EUR").strip()
        if iban:
            label = f"{label} · {iban[-4:]}"
        eur_accounts.append({"uid": uid, "label": label})

    if not eur_accounts:
        raise RuntimeError("No EUR account was returned by Enable Banking.")

    valid_until = str((session.get("access") or {}).get("valid_until") or "")
    session_id = str(session.get("session_id") or "")

    if len(eur_accounts) == 1:
        # Auto-select if there is only one EUR account
        return select_revolut_account(
            sessions_dir=sessions_dir,
            app_id=pending["app_id"],
            session_id=session_id,
            valid_until=valid_until,
            account_uid=eur_accounts[0]["uid"],
            account_name=pending.get("bank_name") or "Revolut",
        )

    pending["session_id"] = session_id
    pending["valid_until"] = valid_until
    pending["accounts"] = eur_accounts
    _write_json(pending_path, pending)
    return pending


def select_revolut_account(
    sessions_dir: str,
    account_uid: str,
    account_name: str = "Revolut",
    app_id: str | None = None,
    session_id: str | None = None,
    valid_until: str | None = None,
) -> dict[str, Any]:
    """Save the selected Revolut EUR account UID into revolut_config.json."""
    pending_path = os.path.join(sessions_dir, ".revolut_pending.json")
    pending = _read_json(pending_path) or {}
    final_app = app_id or pending.get("app_id")
    if not final_app:
        raise ValueError("Missing Enable Banking Application ID.")

    saved = {
        "app_id": final_app,
        "session_id": session_id or pending.get("session_id") or "",
        "valid_until": valid_until or pending.get("valid_until") or "",
        "account_uid": account_uid.strip(),
        "account_name": account_name.strip() or "Revolut",
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_json(os.path.join(sessions_dir, "revolut_config.json"), saved)
    _clear_health(sessions_dir, "revolut")
    try:
        os.remove(pending_path)
    except OSError:
        pass
    return saved


def _record_health(sessions_dir: str, source: str, state: str, message: str) -> dict[str, Any]:
    path = os.path.join(sessions_dir, ".connection_health.json")
    health = _read_json(path) or {}
    entry = {
        "state": state,  # "ok" | "expired" | "error" | "not_configured"
        "message": message,
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }
    health[source] = entry
    _write_json(path, health)
    return entry


def _clear_health(sessions_dir: str, source: str) -> None:
    path = os.path.join(sessions_dir, ".connection_health.json")
    health = _read_json(path)
    if health and source in health:
        health.pop(source, None)
        _write_json(path, health)


def _extract_cookies(state: dict[str, Any], domain_suffix: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for c in state.get("cookies") or []:
        dom = str(c.get("domain") or "").lstrip(".").lower()
        name = str(c.get("name") or "")
        val = str(c.get("value") or "")
        if name and (dom == domain_suffix or dom.endswith("." + domain_suffix)):
            cookies[name] = val
    return cookies


def _try_poller_browser_test(sessions_dir: str, source: str) -> dict[str, Any] | None:
    """
    Delegate dm/Action/OBI live connection tests to `receipt-pollers`'s internal
    persistent Chromium control endpoint when configured (`POLLERS_API_URL`).
    Returns the health entry dict on success, or None to fall back to direct HTTP.
    """
    base_url = os.environ.get("POLLERS_API_URL", "").strip().rstrip("/")
    if not base_url:
        return None
    try:
        with httpx.Client(timeout=45.0) as client:
            resp = client.post(f"{base_url}/test/{source}")
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict) and data.get("state"):
                return _record_health(
                    sessions_dir,
                    source,
                    str(data["state"]),
                    str(data.get("message") or ""),
                )
    except Exception:
        pass
    return None


def test_connection(sessions_dir: str, queue_dir: str, source: str) -> dict[str, Any]:
    """Perform a live lightweight API check for a single connection and persist its health."""
    src = source.strip().lower()
    ua = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

    if src in BROWSER_STORES:
        state_file = os.path.join(sessions_dir, BROWSER_STORES[src]["state_file"])
        if not os.path.isfile(state_file):
            return _record_health(sessions_dir, src, "not_configured", "Not connected")
        delegated = _try_poller_browser_test(sessions_dir, src)
        if delegated is not None:
            return delegated

    try:
        if src == "lidl":
            lidl_data = _read_json(os.path.join(sessions_dir, "lidl_token.json")) or {}
            refresh_token = str(lidl_data.get("refresh_token") or os.environ.get("LIDL_REFRESH_TOKEN") or "").strip()
            if not refresh_token:
                return _record_health(sessions_dir, src, "not_configured", "Not connected")
            with httpx.Client(timeout=15.0) as client:
                resp = client.post(
                    LIDL_TOKEN_URL,
                    data={"grant_type": "refresh_token", "refresh_token": refresh_token},
                    headers={
                        "Authorization": LIDL_BASIC_AUTH,
                        "Content-Type": "application/x-www-form-urlencoded",
                        "User-Agent": "okhttp/4.12.0",
                    },
                )
                if resp.status_code in (400, 401, 403):
                    return _record_health(sessions_dir, src, "expired", f"Refresh token expired or invalid (HTTP {resp.status_code}). Reconnect Lidl Plus.")
                if resp.status_code >= 400:
                    return _record_health(sessions_dir, src, "error", f"Lidl auth server returned HTTP {resp.status_code}")
                tok_json = resp.json()
                rotated = str(tok_json.get("refresh_token") or "").strip()
                if rotated and rotated != refresh_token:
                    _write_json(
                        os.path.join(sessions_dir, "lidl_token.json"),
                        {"refresh_token": rotated, "updated_at": datetime.now(timezone.utc).isoformat()},
                    )
                access_tok = str(tok_json.get("access_token") or "").strip()
                if access_tok:
                    t_resp = client.get(
                        "https://tickets.lidlplus.com/api/v2/AT/tickets",
                        params={"pageNumber": "1", "onlyFavorite": "false"},
                        headers={
                            "Authorization": f"Bearer {access_tok}",
                            "Accept": "application/json",
                            "Accept-Language": "AT",
                            "User-Agent": "okhttp/4.12.0",
                        },
                    )
                    if t_resp.status_code in (401, 403):
                        return _record_health(sessions_dir, src, "expired", f"Lidl tickets API rejected token (HTTP {t_resp.status_code}).")
                    if t_resp.status_code >= 400:
                        return _record_health(sessions_dir, src, "error", f"Lidl tickets API returned HTTP {t_resp.status_code}")
            return _record_health(sessions_dir, src, "ok", "Lidl Plus token & tickets API valid")

        if src == "dm":
            state = _read_json(os.path.join(sessions_dir, "dm_state.json"))
            if not state:
                return _record_health(sessions_dir, src, "not_configured", "Not connected")
            cookies = _extract_cookies(state, "dm.at")
            cookies.update(_extract_cookies(state, "dmtech.com"))
            bearer = str(state.get("dm_access_token") or "").strip()
            if not bearer:
                for origin in state.get("origins") or []:
                    for entry in origin.get("localStorage") or []:
                        val = str(entry.get("value") or "")
                        if "access_token" in val or "accessToken" in val:
                            try:
                                parsed = json.loads(val)
                                if isinstance(parsed, dict):
                                    tok = parsed.get("access_token") or parsed.get("accessToken")
                                    if isinstance(tok, str) and tok.strip():
                                        bearer = tok.strip()
                                        break
                            except Exception:
                                pass
                    if bearer:
                        break
            headers = {
                "Src": "web",
                "Accept": "application/json",
                "Origin": "https://account.dm.at",
                "Referer": "https://account.dm.at/purchases",
                "User-Agent": ua,
            }
            if bearer:
                headers["Authorization"] = f"Bearer {bearer}"
            with httpx.Client(cookies=cookies, timeout=15.0) as client:
                resp = client.get(
                    "https://purchasehistory-prod.services.dmtech.com/v1/purchasehistory",
                    params={"size": "1"},
                    headers=headers,
                )
            if resp.status_code in (401, 403):
                hint = " (no bearer token captured — reload Chrome extension and reconnect dm)" if not bearer else ""
                return _record_health(sessions_dir, src, "expired", f"dm session/token expired (HTTP {resp.status_code}){hint}.")
            if resp.status_code >= 400:
                return _record_health(sessions_dir, src, "error", f"dm API returned HTTP {resp.status_code}")
            return _record_health(sessions_dir, src, "ok", "dm session valid")

        if src == "action":
            state = _read_json(os.path.join(sessions_dir, "action_state.json"))
            if not state:
                return _record_health(sessions_dir, src, "not_configured", "Not connected")
            cookies = _extract_cookies(state, "action.com")
            body = {
                "operationName": "ReceiptList",
                "query": "query ReceiptList($limit:Int){receiptList(limit:$limit){receipts{id}}}",
                "variables": {"limit": 1},
                "extensions": {"headers": {"Accept-Language": "de-AT"}},
            }
            headers = {
                "Content-Type": "application/json",
                "Accept-Language": "de-AT",
                "apollographql-client-name": "web",
                "x-apollo-operation-name": "ReceiptList",
                "Origin": "https://www.action.com",
                "Referer": "https://www.action.com/de-at/mein-action",
                "User-Agent": ua,
            }
            with httpx.Client(cookies=cookies, timeout=15.0, follow_redirects=False) as client:
                resp = client.post("https://www.action.com/api/graphql", json=body, headers=headers)
            if resp.status_code in (401, 403, 302, 303):
                return _record_health(sessions_dir, src, "expired", f"Action session expired (HTTP {resp.status_code}). Click Reconnect Action.")
            if resp.status_code >= 400:
                return _record_health(sessions_dir, src, "error", f"Action returned HTTP {resp.status_code}")
            data = resp.json()
            if data.get("errors"):
                err_str = str(data["errors"])
                if any(t in err_str.upper() for t in ("USER_LOGGED_OUT", "UNAUTHENTICATED", "INVALID ACCESS", "REFRESH TOKEN")):
                    return _record_health(sessions_dir, src, "expired", "Action token expired (USER_LOGGED_OUT). Click Reconnect Action.")
                return _record_health(sessions_dir, src, "error", f"Action GraphQL error: {err_str[:160]}")
            return _record_health(sessions_dir, src, "ok", "Action session valid")

        if src == "obi":
            state = _read_json(os.path.join(sessions_dir, "obi_state.json"))
            if not state:
                return _record_health(sessions_dir, src, "not_configured", "Not connected")
            cookies = _extract_cookies(state, "obi.at")
            media = "application/vnd.obi.bff.receipts.purchases.v1+json"
            headers = {
                "Accept": media,
                "Content-Type": media,
                "X-Obi-Locale": "de-AT",
                "Referer": "https://www.obi.at/heyobi/customer-center/orders/store",
                "User-Agent": ua,
            }
            with httpx.Client(cookies=cookies, timeout=15.0, follow_redirects=False) as client:
                resp = client.get("https://www.obi.at/api/heyobi/v1/bffs/receipts/purchases", headers=headers)
            if resp.status_code in (401, 403, 302, 303):
                return _record_health(sessions_dir, src, "expired", f"OBI session expired (HTTP {resp.status_code}). Click Reconnect OBI.")
            if resp.status_code >= 400:
                return _record_health(sessions_dir, src, "error", f"OBI returned HTTP {resp.status_code}")
            return _record_health(sessions_dir, src, "ok", "OBI session valid")

        if src == "revolut":
            rev = _read_json(os.path.join(sessions_dir, "revolut_config.json")) or {}
            app_id = str(rev.get("app_id") or os.environ.get("ENABLE_BANKING_APP_ID") or "").strip()
            uid = str(rev.get("account_uid") or os.environ.get("ENABLE_BANKING_ACCOUNT_UID") or "").strip()
            key_path = os.path.join(sessions_dir, "enable_banking_key.pem")
            if not app_id or not uid or not os.path.isfile(key_path):
                return _record_health(sessions_dir, src, "not_configured", "Not connected")
            token = _enable_banking_jwt(app_id, key_path)
            since_day = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%d")
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(
                    f"{ENABLE_BANKING_API}/accounts/{uid}/transactions",
                    params={"date_from": since_day, "transaction_status": "BOOK"},
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
            if resp.status_code in (401, 403, 404):
                return _record_health(sessions_dir, src, "expired", f"Enable Banking consent expired (HTTP {resp.status_code}). Click Reconnect Revolut.")
            if resp.status_code >= 400:
                return _record_health(sessions_dir, src, "error", f"Enable Banking returned HTTP {resp.status_code}")
            return _record_health(sessions_dir, src, "ok", "Revolut / Enable Banking connection valid")

        if src == "joe":
            joe_cfg = _read_json(os.path.join(sessions_dir, "joe_nextcloud.json")) or {}
            nc_url = str(joe_cfg.get("webdav_url") or os.environ.get("NEXTCLOUD_WEBDAV_URL") or "").strip()
            nc_user = str(joe_cfg.get("username") or os.environ.get("NEXTCLOUD_USERNAME") or "").strip()
            nc_pass = str(joe_cfg.get("password") or os.environ.get("NEXTCLOUD_PASSWORD") or "").strip()
            if nc_url and nc_user and nc_pass:
                target = nc_url.rstrip("/") + "/"
                with httpx.Client(auth=(nc_user, nc_pass), timeout=15.0, follow_redirects=True) as client:
                    resp = client.request("PROPFIND", target, headers={"Depth": "0"})
                if resp.status_code in (401, 403):
                    return _record_health(sessions_dir, src, "expired", f"Nextcloud WebDAV auth failed (HTTP {resp.status_code}). Check App Password.")
                if resp.status_code == 404:
                    return _record_health(sessions_dir, src, "error", "Nextcloud folder not found (HTTP 404). Check folder path.")
                if resp.status_code >= 400:
                    return _record_health(sessions_dir, src, "error", f"Nextcloud WebDAV returned HTTP {resp.status_code}")
                return _record_health(sessions_dir, src, "ok", "Nextcloud WebDAV folder reachable")
            joe_dir = os.path.join(queue_dir, "joe") if queue_dir else "/data/queue/joe"
            os.makedirs(joe_dir, exist_ok=True)
            return _record_health(sessions_dir, src, "ok", f"Local drop folder ready ({joe_dir})")

        return {"state": "error", "message": f"Unknown source: {source}"}
    except httpx.TimeoutException:
        return _record_health(sessions_dir, src, "error", f"Connection to {src} timed out")
    except Exception as e:
        return _record_health(sessions_dir, src, "error", str(e)[:200])


def test_all_connections(sessions_dir: str, queue_dir: str) -> dict[str, dict[str, Any]]:
    """Test all configured connections and return per-source health entries."""
    results: dict[str, dict[str, Any]] = {}
    for src in ("lidl", "dm", "action", "obi", "revolut", "joe"):
        results[src] = test_connection(sessions_dir, queue_dir, src)
    return results


def normalize_nextcloud_webdav_url(raw_url: str, username: str) -> str:
    """Convert a pasted Nextcloud Files browser URL (?dir=...) into its WebDAV endpoint."""
    from urllib.parse import quote, unquote

    url = (raw_url or "").strip().rstrip("/")
    parsed = urlparse(url)
    if "/remote.php/dav/" in parsed.path:
        return url
    if "/apps/files" in parsed.path:
        qs = parse_qs(parsed.query)
        folder = (qs.get("dir") or [""])[0].strip()
        clean_dir = quote(unquote(folder).strip("/"), safe="/")
        user_seg = quote(username.strip(), safe="")
        origin = f"{parsed.scheme}://{parsed.netloc}"
        return f"{origin}/remote.php/dav/files/{user_seg}/{clean_dir}".rstrip("/")
    return url


def save_joe_nextcloud_config(
    sessions_dir: str,
    webdav_url: str,
    username: str,
    password: str,
    delete_after_queue: bool = False,
) -> dict[str, Any]:
    """Save Nextcloud WebDAV credentials for jö Bonus Club folder polling."""
    user = (username or "").strip()
    pw = (password or "").strip()
    url = normalize_nextcloud_webdav_url(webdav_url, user)
    if not url.startswith("http"):
        raise ValueError("WebDAV URL must start with https:// or http:// (e.g. https://cloud.example.com/remote.php/dav/files/user/Receipts/joe)")
    if not user or not pw:
        raise ValueError("Nextcloud username and App Password are required.")

    saved = {
        "webdav_url": url,
        "username": user,
        "password": pw,
        "delete_after_queue": bool(delete_after_queue),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    _write_json(os.path.join(sessions_dir, "joe_nextcloud.json"), saved)
    _clear_health(sessions_dir, "joe")
    return saved


def disconnect_source(sessions_dir: str, source: str) -> bool:
    """Delete stored credentials/session for a given source."""
    src = source.strip().lower()
    targets: list[str] = []
    if src == "lidl":
        targets = ["lidl_token.json", ".lidl_pending.json"]
    elif src in BROWSER_STORES:
        targets = [BROWSER_STORES[src]["state_file"]]
    elif src == "revolut":
        targets = ["revolut_config.json", ".revolut_pending.json"]
    elif src == "joe":
        targets = ["joe_nextcloud.json"]
    else:
        return False

    removed = False
    for name in targets:
        p = os.path.join(sessions_dir, name)
        if os.path.isfile(p):
            try:
                os.remove(p)
                removed = True
            except OSError:
                pass
    if src in BROWSER_STORES:
        prof_dir = os.path.join(sessions_dir, "browser_profiles", src)
        if os.path.isdir(prof_dir):
            try:
                shutil.rmtree(prof_dir, ignore_errors=True)
                removed = True
            except OSError:
                pass
    _clear_health(sessions_dir, src)
    return removed
