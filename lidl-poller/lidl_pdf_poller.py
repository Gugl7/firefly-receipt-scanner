#!/usr/bin/env python3
"""Deterministic Austrian Lidl Plus receipt poller and staging queue.

Polls recent Austrian Lidl Plus receipts via an adapter around `lidlplus`,
deduplicates via SQLite, renders `htmlPrintedReceipt` to a clean 80mm thermal
PDF (or optional full-page PNG) using headless Chromium (Playwright), atomically
stages the file into `QUEUE_DIR`, and notifies an n8n webhook for human review
before downstream upload to Firefly III.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import re
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, Protocol

SOURCE_NAME = "lidl_plus_at"
RECEIPT_KEY_NAMESPACE = "lidl_at"
DEFAULT_COUNTRY = "AT"
DEFAULT_LANGUAGE = "de"
DEFAULT_OUTPUT_FORMAT: Literal["pdf", "png"] = "pdf"
DEFAULT_WEBHOOK_TIMEOUT_SECONDS = 15.0
DEFAULT_API_TIMEOUT_SECONDS = 30.0

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUTH_EXPIRED = 2

logger = logging.getLogger("lidl_pdf_poller")


class LidlAuthError(RuntimeError):
    """Raised when Lidl Plus authentication or token refresh fails."""


@dataclass(frozen=True)
class PollerConfig:
    refresh_token: str
    queue_db: Path
    queue_dir: Path
    output_format: Literal["pdf", "png"] = DEFAULT_OUTPUT_FORMAT
    n8n_webhook_url: str | None = None
    country: str = DEFAULT_COUNTRY
    language: str = DEFAULT_LANGUAGE
    webhook_timeout: float = DEFAULT_WEBHOOK_TIMEOUT_SECONDS
    api_timeout: float = DEFAULT_API_TIMEOUT_SECONDS
    max_receipts: int | None = None

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> PollerConfig:
        source = os.environ if env is None else env

        refresh_token = source.get("LIDL_REFRESH_TOKEN", "").strip()
        queue_db = Path(source.get("QUEUE_DB", "./data/lidl_queue.sqlite3").strip()).expanduser()
        queue_dir = Path(source.get("QUEUE_DIR", "./queue").strip()).expanduser()

        raw_format = source.get("OUTPUT_FORMAT", DEFAULT_OUTPUT_FORMAT).strip().lower()
        if raw_format not in ("pdf", "png"):
            raise ValueError(
                f"Invalid OUTPUT_FORMAT={raw_format!r}. Supported values are 'pdf' and 'png'."
            )
        output_format: Literal["pdf", "png"] = "pdf" if raw_format == "pdf" else "png"

        webhook_url = source.get("N8N_WEBHOOK_URL", "").strip() or None
        country = source.get("LIDL_COUNTRY", DEFAULT_COUNTRY).strip().upper() or DEFAULT_COUNTRY
        language = source.get("LIDL_LANGUAGE", DEFAULT_LANGUAGE).strip().lower() or DEFAULT_LANGUAGE

        raw_timeout = source.get("WEBHOOK_TIMEOUT_SECONDS", "").strip()
        webhook_timeout = (
            float(raw_timeout) if raw_timeout else DEFAULT_WEBHOOK_TIMEOUT_SECONDS
        )

        raw_api_timeout = source.get("LIDL_API_TIMEOUT", "").strip()
        api_timeout = (
            float(raw_api_timeout) if raw_api_timeout else DEFAULT_API_TIMEOUT_SECONDS
        )

        raw_max = source.get("LIDL_MAX_RECEIPTS", "").strip()
        max_receipts: int | None = None
        if raw_max:
            parsed_max = int(raw_max)
            if parsed_max > 0:
                max_receipts = parsed_max

        return cls(
            refresh_token=refresh_token,
            queue_db=queue_db,
            queue_dir=queue_dir,
            output_format=output_format,
            n8n_webhook_url=webhook_url,
            country=country,
            language=language,
            webhook_timeout=webhook_timeout,
            api_timeout=api_timeout,
            max_receipts=max_receipts,
        )


@dataclass(frozen=True)
class ReceiptSummary:
    external_id: str
    occurred_at: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class QueuedReceipt:
    receipt_key: str
    external_id: str
    occurred_at: str
    file_path: Path
    filename: str


@dataclass
class PollResult:
    queued: list[QueuedReceipt] = field(default_factory=list)
    skipped_existing: int = 0
    skipped_missing_html: int = 0
    failed_render: int = 0


def load_dotenv_file(env_path: Path) -> None:
    """Load key=value pairs from a .env file without overriding existing env vars."""
    if not env_path.is_file():
        return

    try:
        from dotenv import load_dotenv  # type: ignore[import-not-found]

        load_dotenv(dotenv_path=env_path, override=False)
        return
    except ImportError:
        pass

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def derive_receipt_key(external_id: str) -> str:
    """Return deterministic 16-char hex receipt key: sha256('lidl_at|' + external_id)[:16]."""
    payload = f"{RECEIPT_KEY_NAMESPACE}|{external_id}".encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def extract_html_printed_receipt(payload: dict[str, Any] | None) -> str | None:
    """Extract `htmlPrintedReceipt` from a full Lidl ticket payload."""
    if not isinstance(payload, dict):
        return None

    direct = payload.get("htmlPrintedReceipt")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()

    for container_key in ("ticket", "receipt", "data"):
        nested = payload.get(container_key)
        if isinstance(nested, dict):
            nested_html = nested.get("htmlPrintedReceipt")
            if isinstance(nested_html, str) and nested_html.strip():
                return nested_html.strip()

    return None


def extract_occurred_at(summary: ReceiptSummary, detail: dict[str, Any] | None) -> str:
    """Extract purchase timestamp string from ticket detail or summary."""
    candidate_keys = ("date", "dateTime", "purchaseDate", "createdAt", "timestamp")
    if isinstance(detail, dict):
        for key in candidate_keys:
            val = detail.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()

    if summary.occurred_at and summary.occurred_at.strip():
        return summary.occurred_at.strip()

    for key in candidate_keys:
        val = summary.raw.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()

    return utc_now_iso()


def extract_date_prefix(occurred_at: str) -> str:
    """Extract YYYY-MM-DD date prefix from an ISO or Austrian DD.MM.YYYY timestamp."""
    if occurred_at:
        iso_match = re.search(r"(\d{4})-(\d{2})-(\d{2})", occurred_at)
        if iso_match:
            return f"{iso_match.group(1)}-{iso_match.group(2)}-{iso_match.group(3)}"

        at_match = re.search(r"(\d{2})\.(\d{2})\.(\d{4})", occurred_at)
        if at_match:
            return f"{at_match.group(3)}-{at_match.group(2)}-{at_match.group(1)}"

    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def build_staged_filename(occurred_at: str, receipt_key: str, output_format: str) -> str:
    date_prefix = extract_date_prefix(occurred_at)
    return f"{date_prefix}_lidl-at_{receipt_key}.{output_format}"


def is_auth_error(exc: BaseException) -> bool:
    """Determine whether an exception represents an authentication/refresh token failure."""
    if isinstance(exc, LidlAuthError):
        return True

    exc_name = type(exc).__name__.lower()
    if any(
        token in exc_name
        for token in (
            "loginerror",
            "missinglogin",
            "tokenerror",
            "autherror",
            "authenticationerror",
            "unauthorized",
            "invalidtoken",
            "refreshtoken",
        )
    ):
        return True

    # lidl-plus==0.3.5 does `response["expires_in"]` without raise_for_status() on /connect/token
    if isinstance(exc, KeyError) and exc.args and str(exc.args[0]) in (
        "expires_in",
        "access_token",
        "refresh_token",
    ):
        return True

    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if status_code is None:
        status_code = getattr(exc, "code", None)
    if status_code == 401:
        return True

    message = str(exc).lower()
    auth_markers = (
        "401",
        "unauthorized",
        "invalid_grant",
        "invalid_token",
        "token expired",
        "expired token",
        "refresh token",
        "refresh_token",
        "authentication failed",
        "login failed",
        "access token",
    )
    if any(marker in message for marker in auth_markers):
        return True

    if status_code == 403 and any(
        marker in message for marker in ("accounts.lidl", "oauth", "token", "auth")
    ):
        return True

    return False


class LidlReceiptClient(Protocol):
    """Adapter interface around the Lidl Plus API client."""

    def list_receipts(self) -> list[ReceiptSummary]:
        """Return recent receipt summaries from Lidl Plus."""
        ...

    def get_receipt_detail(self, external_id: str) -> dict[str, Any]:
        """Return the full receipt/ticket JSON payload for a given external ID."""
        ...


class LidlPlusAdapter:
    """Concrete adapter wrapping the unofficial `lidlplus` Python package."""

    def __init__(
        self,
        refresh_token: str,
        country: str = DEFAULT_COUNTRY,
        language: str = DEFAULT_LANGUAGE,
        api_timeout: float = DEFAULT_API_TIMEOUT_SECONDS,
        api_factory: Any | None = None,
    ) -> None:
        self._refresh_token = refresh_token.strip()
        self._country = country
        self._language = language
        self._api_timeout = api_timeout
        self._api_factory = api_factory
        self._client: Any | None = None

    def _get_client(self) -> Any:
        if not self._refresh_token:
            raise LidlAuthError("LIDL_REFRESH_TOKEN is missing or empty.")

        if self._client is not None:
            return self._client

        factory = self._api_factory
        if factory is None:
            try:
                from lidlplus import LidlPlusApi  # type: ignore[import-not-found]
            except ImportError as exc:
                raise RuntimeError(
                    "The 'lidl-plus' package is not installed. Run: pip install -r requirements.txt"
                ) from exc
            factory = LidlPlusApi

        try:
            self._client = factory(
                language=self._language,
                country=self._country,
                refresh_token=self._refresh_token,
            )
        except TypeError:
            # Fallback if a package version expects positional (language, country, refresh_token=...)
            try:
                self._client = factory(
                    self._language,
                    self._country,
                    refresh_token=self._refresh_token,
                )
            except Exception as exc:
                if is_auth_error(exc):
                    raise LidlAuthError(str(exc)) from exc
                raise
        except Exception as exc:
            if is_auth_error(exc):
                raise LidlAuthError(str(exc)) from exc
            raise

        if hasattr(self._client, "_TIMEOUT"):
            self._client._TIMEOUT = self._api_timeout

        return self._client

    def list_receipts(self) -> list[ReceiptSummary]:
        client = self._get_client()
        try:
            if hasattr(client, "tickets"):
                raw_items = client.tickets()
            elif hasattr(client, "receipts"):
                raw_items = client.receipts()
            else:
                raise AttributeError(
                    "LidlPlusApi client exposes neither 'tickets()' nor 'receipts()'."
                )
        except Exception as exc:
            if is_auth_error(exc):
                raise LidlAuthError(f"Lidl Plus authentication failed while listing receipts: {exc}") from exc
            raise

        if isinstance(raw_items, dict):
            for key in ("records", "tickets", "receipts", "items"):
                if isinstance(raw_items.get(key), list):
                    raw_items = raw_items[key]
                    break
            else:
                raw_items = []

        summaries: list[ReceiptSummary] = []
        for item in raw_items or []:
            if not isinstance(item, dict):
                continue
            ext_id = item.get("id") or item.get("ticketId") or item.get("receiptId")
            if ext_id is None:
                continue
            ext_id_str = str(ext_id).strip()
            if not ext_id_str:
                continue
            occurred_at = (
                item.get("date")
                or item.get("dateTime")
                or item.get("purchaseDate")
                or item.get("createdAt")
            )
            summaries.append(
                ReceiptSummary(
                    external_id=ext_id_str,
                    occurred_at=str(occurred_at).strip() if occurred_at else None,
                    raw=item,
                )
            )
        return summaries

    def get_receipt_detail(self, external_id: str) -> dict[str, Any]:
        client = self._get_client()
        try:
            if hasattr(client, "ticket"):
                detail = client.ticket(external_id)
            elif hasattr(client, "receipt"):
                detail = client.receipt(external_id)
            else:
                raise AttributeError(
                    "LidlPlusApi client exposes neither 'ticket()' nor 'receipt()'."
                )
        except Exception as exc:
            if is_auth_error(exc):
                raise LidlAuthError(
                    f"Lidl Plus authentication failed while fetching ticket {external_id}: {exc}"
                ) from exc
            raise

        if not isinstance(detail, dict):
            return {}
        return detail


THERMAL_RECEIPT_CSS = """
@page {
    size: 85mm auto;
    margin: 2.5mm;
}
html, body {
    margin: 0;
    padding: 0;
    background: #ffffff;
    color: #000000;
    width: 80mm;
    font-family: "Liberation Mono", "DejaVu Sans Mono", "Courier New", Courier, monospace;
    font-size: 11px;
    line-height: 1.35;
    -webkit-print-color-adjust: exact;
    print-color-adjust: exact;
}
.thermal-receipt-root {
    width: 80mm;
    max-width: 80mm;
    margin: 0 auto;
    padding: 2mm 1.5mm;
    box-sizing: border-box;
    background: #ffffff;
    color: #000000;
    overflow-wrap: anywhere;
}
.thermal-receipt-root pre {
    white-space: pre-wrap;
    margin: 0;
    font-family: inherit;
    font-size: inherit;
}
.thermal-receipt-root table {
    width: 100%;
    border-collapse: collapse;
}
.thermal-receipt-root img {
    max-width: 100%;
    height: auto;
    display: block;
    margin: 2px auto;
}
"""


def build_thermal_receipt_html(raw_html: str) -> str:
    """Wrap or augment Lidl's `htmlPrintedReceipt` with clean 80mm thermal receipt CSS."""
    stripped = raw_html.strip()
    lower = stripped.lower()

    style_tag = f"<style>{THERMAL_RECEIPT_CSS}</style>"
    if "<html" in lower:
        if "</head>" in lower:
            idx = lower.index("</head>")
            return f"{stripped[:idx]}{style_tag}{stripped[idx:]}"
        if "<body" in lower:
            idx = lower.index("<body")
            return f"{stripped[:idx]}<head><meta charset=\"utf-8\">{style_tag}</head>{stripped[idx:]}"
        return f"<!DOCTYPE html><html lang=\"de\"><head><meta charset=\"utf-8\">{style_tag}</head><body>{stripped}</body></html>"

    return (
        "<!DOCTYPE html>"
        "<html lang=\"de\">"
        "<head>"
        "<meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1.0\">"
        f"{style_tag}"
        "</head>"
        "<body>"
        f"<div class=\"thermal-receipt-root\">{stripped}</div>"
        "</body>"
        "</html>"
    )


class ReceiptRenderer(Protocol):
    """Interface for rendering receipt HTML into PDF or PNG files."""

    def __enter__(self) -> ReceiptRenderer: ...

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None: ...

    def render(
        self,
        html_content: str,
        output_path: Path,
        output_format: Literal["pdf", "png"],
    ) -> None: ...


class PlaywrightReceiptRenderer:
    """Headless Chromium renderer styled for 80mm thermal receipts.

    Launches Chromium lazily on the first `render()` call so idempotent runs
    with zero new receipts avoid browser startup overhead.
    """

    # 85mm at 96 CSS DPI ~= 321px
    VIEWPORT_WIDTH_PX = 321
    VIEWPORT_HEIGHT_PX = 900
    PDF_WIDTH_MM = "85mm"
    PDF_MARGIN = {"top": "2.5mm", "right": "2.5mm", "bottom": "2.5mm", "left": "2.5mm"}

    def __init__(self) -> None:
        self._playwright: Any | None = None
        self._browser: Any | None = None
        self._context: Any | None = None

    def __enter__(self) -> PlaywrightReceiptRenderer:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _ensure_browser(self) -> Any:
        if self._context is not None:
            return self._context

        try:
            from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Playwright is not installed. Run: pip install -r requirements.txt && playwright install chromium"
            ) from exc

        self._playwright = sync_playwright().start()
        self._browser = self._playwright.chromium.launch(headless=True)
        self._context = self._browser.new_context(
            viewport={
                "width": self.VIEWPORT_WIDTH_PX,
                "height": self.VIEWPORT_HEIGHT_PX,
            },
            device_scale_factor=2,
        )
        return self._context

    def render(
        self,
        html_content: str,
        output_path: Path,
        output_format: Literal["pdf", "png"],
    ) -> None:
        context = self._ensure_browser()
        styled_html = build_thermal_receipt_html(html_content)
        page = context.new_page()
        try:
            page.set_content(styled_html, wait_until="load")
            if output_format == "pdf":
                page.emulate_media(media="print")
                scroll_height_px = page.evaluate(
                    "() => Math.max("
                    "document.body ? document.body.scrollHeight : 0, "
                    "document.documentElement ? document.documentElement.scrollHeight : 0"
                    ")"
                )
                # Convert CSS px (96 DPI) to mm plus top/bottom margin buffer
                content_height_mm = max(60.0, (float(scroll_height_px) * 25.4 / 96.0) + 10.0)
                page.pdf(
                    path=str(output_path),
                    width=self.PDF_WIDTH_MM,
                    height=f"{content_height_mm:.1f}mm",
                    print_background=True,
                    margin=self.PDF_MARGIN,
                )
            elif output_format == "png":
                page.emulate_media(media="screen")
                page.screenshot(
                    path=str(output_path),
                    full_page=True,
                    type="png",
                )
            else:
                raise ValueError(f"Unsupported output format: {output_format}")
        finally:
            page.close()

    def close(self) -> None:
        if self._context is not None:
            try:
                self._context.close()
            finally:
                self._context = None
        if self._browser is not None:
            try:
                self._browser.close()
            finally:
                self._browser = None
        if self._playwright is not None:
            try:
                self._playwright.stop()
            finally:
                self._playwright = None


def render_and_stage_atomically(
    renderer: ReceiptRenderer,
    html_content: str,
    queue_dir: Path,
    filename: str,
    output_format: Literal["pdf", "png"],
) -> Path:
    """Render into a temp file in `queue_dir` and atomically rename via `os.replace`."""
    queue_dir.mkdir(parents=True, exist_ok=True)
    final_path = queue_dir / filename

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=queue_dir,
            prefix=".lidl_tmp_",
            suffix=f".{output_format}",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)

        renderer.render(html_content, tmp_path, output_format)

        if not tmp_path.exists() or tmp_path.stat().st_size == 0:
            raise RuntimeError(f"Renderer produced an empty file for {filename}.")

        os.replace(tmp_path, final_path)
        tmp_path = None
        return final_path
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                logger.warning("Failed to remove temporary file %s", tmp_path)


class ReceiptQueueStore:
    """SQLite deduplication store for queued receipt artifacts."""

    SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS receipt_files (
        receipt_key TEXT PRIMARY KEY,
        external_id TEXT NOT NULL,
        file_path TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending_review',
        created_at TEXT NOT NULL
    );
    """

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self._conn: sqlite3.Connection | None = None

    def __enter__(self) -> ReceiptQueueStore:
        self.open()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def open(self) -> None:
        if self._conn is not None:
            return
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        with conn:
            conn.execute(self.SCHEMA_SQL)
        self._conn = conn

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            self.open()
        assert self._conn is not None
        return self._conn

    def exists(self, receipt_key: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM receipt_files WHERE receipt_key = ? LIMIT 1",
            (receipt_key,),
        ).fetchone()
        return row is not None

    def record_queued(
        self,
        receipt_key: str,
        external_id: str,
        file_path: Path,
        status: str = "pending_review",
        created_at: str | None = None,
    ) -> None:
        timestamp = created_at or utc_now_iso()
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO receipt_files (receipt_key, external_id, file_path, status, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (receipt_key, external_id, str(file_path), status, timestamp),
            )


class WebhookNotifier(Protocol):
    """Interface for posting receipt queue and auth alerts to n8n."""

    def notify_receipt_queued(self, receipt: QueuedReceipt) -> None: ...

    def notify_auth_expired(self, error_message: str) -> None: ...


class HttpWebhookNotifier:
    """HTTP JSON POST webhook client using the Python standard library."""

    def __init__(self, webhook_url: str | None, timeout: float = DEFAULT_WEBHOOK_TIMEOUT_SECONDS) -> None:
        self.webhook_url = webhook_url.strip() if webhook_url else None
        self.timeout = timeout

    def _post_json(self, payload: dict[str, Any]) -> None:
        if not self.webhook_url:
            logger.info(
                "N8N_WEBHOOK_URL is not configured; skipping webhook event=%s",
                payload.get("event"),
            )
            return

        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            self.webhook_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "lidl-pdf-poller/1.0",
            },
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:
            status = getattr(response, "status", 200)
            if status >= 400:
                raise RuntimeError(f"Webhook returned HTTP {status}")

    def notify_receipt_queued(self, receipt: QueuedReceipt) -> None:
        payload = {
            "event": "receipt_pdf_queued",
            "source": SOURCE_NAME,
            "receipt_key": receipt.receipt_key,
            "occurred_at": receipt.occurred_at,
            "file_path": str(receipt.file_path),
            "filename": receipt.filename,
        }
        self._post_json(payload)

    def notify_auth_expired(self, error_message: str) -> None:
        payload = {
            "event": "lidl_auth_expired",
            "source": SOURCE_NAME,
            "error": error_message,
            "occurred_at": utc_now_iso(),
        }
        self._post_json(payload)


def poll_receipts(
    config: PollerConfig,
    client: LidlReceiptClient,
    store: ReceiptQueueStore,
    renderer: ReceiptRenderer,
    notifier: WebhookNotifier,
) -> PollResult:
    """Poll recent Lidl Plus AT receipts, render new ones atomically, record in SQLite, and notify."""
    result = PollResult()
    summaries = client.list_receipts()

    if config.max_receipts is not None:
        summaries = summaries[: config.max_receipts]

    for summary in summaries:
        receipt_key = derive_receipt_key(summary.external_id)
        if store.exists(receipt_key):
            logger.debug("Skipping already queued receipt %s (%s)", receipt_key, summary.external_id)
            result.skipped_existing += 1
            continue

        detail = client.get_receipt_detail(summary.external_id)
        html_receipt = extract_html_printed_receipt(detail)
        if not html_receipt:
            logger.warning(
                "Skipping receipt external_id=%s (key=%s): missing htmlPrintedReceipt",
                summary.external_id,
                receipt_key,
            )
            result.skipped_missing_html += 1
            continue

        occurred_at = extract_occurred_at(summary, detail)
        filename = build_staged_filename(occurred_at, receipt_key, config.output_format)

        try:
            staged_path = render_and_stage_atomically(
                renderer=renderer,
                html_content=html_receipt,
                queue_dir=config.queue_dir,
                filename=filename,
                output_format=config.output_format,
            )
        except Exception:
            logger.exception(
                "Failed to render receipt external_id=%s (key=%s); skipping.",
                summary.external_id,
                receipt_key,
            )
            result.failed_render += 1
            continue

        # Record row in SQLite ONLY after atomic move into QUEUE_DIR has succeeded
        store.record_queued(
            receipt_key=receipt_key,
            external_id=summary.external_id,
            file_path=staged_path,
            status="pending_review",
        )

        queued = QueuedReceipt(
            receipt_key=receipt_key,
            external_id=summary.external_id,
            occurred_at=occurred_at,
            file_path=staged_path,
            filename=filename,
        )
        result.queued.append(queued)

        try:
            notifier.notify_receipt_queued(queued)
        except Exception:
            logger.exception(
                "Receipt %s was queued at %s, but webhook notification failed.",
                receipt_key,
                staged_path,
            )

    return result


def run_poller(
    config: PollerConfig,
    client: LidlReceiptClient | None = None,
    renderer: ReceiptRenderer | None = None,
    notifier: WebhookNotifier | None = None,
) -> int:
    """Execute one full poll cycle, handling auth errors with a single alert and non-zero exit."""
    active_notifier = notifier or HttpWebhookNotifier(
        webhook_url=config.n8n_webhook_url,
        timeout=config.webhook_timeout,
    )
    active_client = client or LidlPlusAdapter(
        refresh_token=config.refresh_token,
        country=config.country,
        language=config.language,
        api_timeout=config.api_timeout,
    )
    active_renderer = renderer or PlaywrightReceiptRenderer()

    try:
        with ReceiptQueueStore(config.queue_db) as store:
            with active_renderer:
                result = poll_receipts(
                    config=config,
                    client=active_client,
                    store=store,
                    renderer=active_renderer,
                    notifier=active_notifier,
                )
    except LidlAuthError as auth_err:
        logger.error("Lidl Plus authentication expired or invalid: %s", auth_err)
        try:
            active_notifier.notify_auth_expired(str(auth_err))
        except Exception:
            logger.exception("Failed to deliver lidl_auth_expired webhook notification.")
        return EXIT_AUTH_EXPIRED
    except Exception as exc:
        if is_auth_error(exc):
            logger.error("Lidl Plus authentication error: %s", exc)
            try:
                active_notifier.notify_auth_expired(str(exc))
            except Exception:
                logger.exception("Failed to deliver lidl_auth_expired webhook notification.")
            return EXIT_AUTH_EXPIRED
        logger.exception("Unhandled error while polling Lidl Plus receipts.")
        return EXIT_ERROR

    print(f"Queued {len(result.queued)} new file(s)")
    return EXIT_OK


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Poll Austrian Lidl Plus receipts and stage clean PDF/PNG files for review."
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=Path(__file__).resolve().parent / ".env",
        help="Optional path to .env file (default: .env next to lidl_pdf_poller.py).",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="Logging verbosity (default: INFO).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        stream=sys.stderr,
    )

    if args.env_file:
        load_dotenv_file(args.env_file)

    try:
        config = PollerConfig.from_env()
    except ValueError as exc:
        logger.error("Configuration error: %s", exc)
        return EXIT_ERROR

    return run_poller(config)


if __name__ == "__main__":
    raise SystemExit(main())
