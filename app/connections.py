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

    # 4. jö Bonus Club (drop folder)
    joe_dir = os.path.join(queue_dir, "joe") if queue_dir else "/data/queue/joe"
    cards.append(
        {
            "id": "joe",
            "title": "jö Bonus Club",
            "subtitle": "BILLA, BILLA PLUS, BIPA, PENNY, ADEG — drop folder (no public API)",
            "auth_type": "drop_folder",
            "connected": True,
            "detail": f"Watching {joe_dir}",
            "queued_count": by_src.get("joe", 0),
            "drop_path": joe_dir,
        }
    )

    return cards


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
    try:
        os.remove(pending_path)
    except OSError:
        pass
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
    return removed
