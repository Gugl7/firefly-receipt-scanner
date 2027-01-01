"""Shared SQLite deduplication, atomic staging, and parsing helpers for receipt pollers."""

from datetime import date, datetime, timezone
import hashlib
import json
import os
import re
import sqlite3
from typing import Any


class AuthExpiredError(RuntimeError):
    """Raised when a poller's browser session or API consent has expired."""


class PollerDB:
    """SQLite deduplication store shared across all pollers."""

    def __init__(self, db_path: str):
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self.db_path = db_path
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self.db_path)

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS queued_receipts (
                    source TEXT NOT NULL,
                    receipt_key TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    queued_at TEXT NOT NULL,
                    PRIMARY KEY (source, receipt_key)
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS auth_alerts (
                    source TEXT PRIMARY KEY,
                    alerted_at TEXT NOT NULL
                )
                """
            )
            conn.commit()

    def is_auth_alerted(self, source: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM auth_alerts WHERE source = ?", (source,)
            ).fetchone()
            return row is not None

    def mark_auth_alerted(self, source: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO auth_alerts (source, alerted_at) VALUES (?, ?)",
                (source, now),
            )
            conn.commit()

    def clear_auth_alert(self, source: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM auth_alerts WHERE source = ?", (source,))
            conn.commit()

    def is_seen(self, source: str, receipt_key: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM queued_receipts WHERE source = ? AND receipt_key = ?",
                (source, receipt_key),
            ).fetchone()
            return row is not None

    def mark_seen(self, source: str, receipt_key: str, filename: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO queued_receipts (source, receipt_key, filename, queued_at)
                VALUES (?, ?, ?, ?)
                """,
                (source, receipt_key, filename, now),
            )
            conn.commit()


def sha256_short(text: str, length: int = 16) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def parse_price(raw: Any) -> float | None:
    """Parse European/standard price strings like '1.234,56 €' or '-12.90' into float."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    s = str(raw).strip()
    if not s:
        return None
    negative = "-" in s or "−" in s
    cleaned = re.sub(r"[^\d.,]", "", s)
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        cleaned = cleaned.replace(",", ".")
    try:
        val = float(cleaned)
        return -abs(val) if negative else val
    except ValueError:
        return None


_MONTH_MAP = {
    "jan": 1, "jän": 1, "jaen": 1, "januar": 1, "jänner": 1, "january": 1,
    "feb": 2, "februar": 2, "february": 2,
    "mär": 3, "maer": 3, "märz": 3, "maerz": 3, "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "mai": 5, "may": 5,
    "jun": 6, "juni": 6, "june": 6,
    "jul": 7, "juli": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "okt": 10, "oktober": 10, "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dez": 12, "dezember": 12, "dec": 12, "december": 12,
}
_TEXT_MONTH_DATE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\.?\s+(" + "|".join(_MONTH_MAP.keys()) + r")\.?\s+(\d{4})(?!\d)",
    re.IGNORECASE,
)


def parse_date_time(raw: str | None) -> tuple[str, str]:
    """Parse ISO, numeric European, or German/English text-month datetime into (YYYY-MM-DD, HH:MM)."""
    if not raw or not str(raw).strip():
        return datetime.now().strftime("%Y-%m-%d"), ""
    s = str(raw).strip()

    # ISO-8601 (with optional timezone Z / +01:00)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        has_time = "T" in s or ":" in s
        return dt.strftime("%Y-%m-%d"), (dt.strftime("%H:%M") if has_time else "")
    except ValueError:
        pass

    for fmt, has_time in (
        ("%d.%m.%Y %H:%M:%S", True),
        ("%d.%m.%Y %H:%M", True),
        ("%d.%m.%Y, %H:%M", True),
        ("%d.%m.%Y", False),
        ("%Y-%m-%d %H:%M:%S", True),
        ("%Y-%m-%d %H:%M", True),
        ("%Y-%m-%d", False),
    ):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.strftime("%Y-%m-%d"), (dt.strftime("%H:%M") if has_time else "")
        except ValueError:
            continue

    m_time = re.search(r"\b([01]?\d|2[0-3]):([0-5]\d)\b", s)
    time_out = f"{int(m_time.group(1)):02d}:{m_time.group(2)}" if m_time else ""

    m_txt = _TEXT_MONTH_DATE_RE.search(s)
    if m_txt:
        month = _MONTH_MAP.get(m_txt.group(2).lower())
        if month:
            try:
                dt = datetime(int(m_txt.group(3)), month, int(m_txt.group(1)))
                return dt.strftime("%Y-%m-%d"), time_out
            except ValueError:
                pass

    m_dmy = re.search(r"(?<!\d)(\d{1,2})\.(\d{1,2})\.(\d{4})(?!\d)", s)
    if m_dmy:
        try:
            dt = datetime(int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1)))
            return dt.strftime("%Y-%m-%d"), time_out
        except ValueError:
            pass

    m_date = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    date_out = m_date.group(0) if m_date else datetime.now().strftime("%Y-%m-%d")
    return date_out, time_out


def is_before_since(date_str: str, since: date | None) -> bool:
    if not since or not date_str:
        return False
    try:
        return date.fromisoformat(date_str[:10]) < since
    except ValueError:
        return False


def stage_bytes(queue_dir: str, source: str, filename: str, data: bytes) -> str:
    """Atomically write raw bytes (e.g. PDF) into <queue_dir>/<source>/<filename>."""
    target_dir = os.path.join(queue_dir, source)
    os.makedirs(target_dir, exist_ok=True)
    target_path = os.path.join(target_dir, filename)
    tmp_path = os.path.join(target_dir, f".{filename}.tmp")
    with open(tmp_path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, target_path)
    return target_path


def make_http_client(**kwargs: Any):
    """Create an httpx.Client with HTTP/2 enabled when `h2` is installed."""
    import httpx

    try:
        import h2  # noqa: F401
        kwargs.setdefault("http2", True)
    except ImportError:
        pass
    return httpx.Client(**kwargs)


def post_webhook(webhook_url: str, payload: dict[str, Any], timeout: float = 15.0) -> bool:
    """POST a JSON event to n8n (or any webhook URL). Never raises."""
    url = (webhook_url or "").strip()
    if not url:
        return False
    try:
        import httpx

        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, json=payload)
            if resp.status_code >= 400:
                print(f"[webhook] HTTP {resp.status_code} from {url}: {resp.text[:200]}")
                return False
            return True
    except Exception as e:
        print(f"[webhook] Failed to notify {url}: {e}")
        return False


def stage_json(queue_dir: str, source: str, filename: str, payload: dict[str, Any]) -> str:
    """Atomically write a pre-parsed receipt JSON into <queue_dir>/<source>/<filename>."""
    encoded = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
    return stage_bytes(queue_dir, source, filename, encoded)


def load_session_cookies(session_path: str, domain_suffix: str) -> dict[str, str]:
    """Load cookies matching `domain_suffix` from a Playwright storage_state JSON file."""
    with open(session_path, "r", encoding="utf-8") as f:
        state = json.load(f)
    cookies: dict[str, str] = {}
    for c in state.get("cookies") or []:
        dom = str(c.get("domain") or "").lstrip(".").lower()
        name = str(c.get("name") or "")
        value = str(c.get("value") or "")
        if name and (dom == domain_suffix or dom.endswith("." + domain_suffix)):
            cookies[name] = value
    return cookies


def load_session_state(session_path: str) -> dict[str, Any]:
    with open(session_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def update_session_cookies(session_path: str, domain: str, new_cookies: dict[str, str]) -> None:
    """Merge refreshed HTTP cookies back into the Playwright storage_state JSON."""
    if not new_cookies or not os.path.isfile(session_path):
        return
    try:
        state = load_session_state(session_path)
        existing = state.get("cookies") or []
        by_name = {str(c.get("name")): c for c in existing if isinstance(c, dict) and c.get("name")}
        for k, v in new_cookies.items():
            if k in by_name:
                by_name[k]["value"] = v
            else:
                existing.append({"name": k, "value": v, "domain": domain, "path": "/"})
        state["cookies"] = existing
        tmp = session_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, session_path)
    except Exception:
        pass
