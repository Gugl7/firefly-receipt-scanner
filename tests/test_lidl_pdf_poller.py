"""Verification tests for lidl-poller/lidl_pdf_poller.py."""

from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Literal
from unittest.mock import MagicMock, patch

POLLER_DIR = Path(__file__).resolve().parent.parent / "lidl-poller"
sys.path.insert(0, str(POLLER_DIR))

import lidl_pdf_poller as poller  # noqa: E402
import get_refresh_token as auth_helper  # noqa: E402


SAMPLE_HTML_RECEIPT = """
<div class="receipt">
  <pre>
        LIDL ÖSTERREICH GMBH
        FILIALE WIEN 1010
  --------------------------------
  BIO VOLLMILCH 1L           1,49 A
  SEMMEL 3 STK               0,87 A
  --------------------------------
  SUMME EUR                  2,36
  </pre>
</div>
"""


class FakeLidlClient:
    def __init__(
        self,
        summaries: list[poller.ReceiptSummary],
        details: dict[str, dict[str, Any]],
        fail_on_list: Exception | None = None,
        fail_on_detail: dict[str, Exception] | None = None,
    ) -> None:
        self._summaries = summaries
        self._details = details
        self._fail_on_list = fail_on_list
        self._fail_on_detail = fail_on_detail or {}
        self.list_calls = 0
        self.detail_calls: list[str] = []

    def list_receipts(self) -> list[poller.ReceiptSummary]:
        self.list_calls += 1
        if self._fail_on_list is not None:
            raise self._fail_on_list
        return list(self._summaries)

    def get_receipt_detail(self, external_id: str) -> dict[str, Any]:
        self.detail_calls.append(external_id)
        if external_id in self._fail_on_detail:
            raise self._fail_on_detail[external_id]
        return self._details[external_id]


class FakeRenderer:
    def __init__(
        self,
        fail_for_substring: str | None = None,
        on_render_callback=None,
    ) -> None:
        self.fail_for_substring = fail_for_substring
        self.on_render_callback = on_render_callback
        self.render_calls: list[tuple[Path, str]] = []
        self.entered = False
        self.exited = False

    def __enter__(self) -> FakeRenderer:
        self.entered = True
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.exited = True

    def render(
        self,
        html_content: str,
        output_path: Path,
        output_format: Literal["pdf", "png"],
    ) -> None:
        self.render_calls.append((output_path, output_format))
        if self.on_render_callback is not None:
            self.on_render_callback(html_content, output_path, output_format)
        if self.fail_for_substring and self.fail_for_substring in html_content:
            output_path.write_bytes(b"partial-uncommitted-bytes")
            raise RuntimeError("Simulated Chromium crash mid-render")
        if output_format == "pdf":
            output_path.write_bytes(b"%PDF-1.4\n% Fake Lidl Thermal Receipt PDF\n%%EOF\n")
        else:
            output_path.write_bytes(b"\x89PNG\r\n\x1a\nFAKE_PNG_RECEIPT_DATA")


class _WebhookCaptureServer:
    """Tiny local HTTP server to capture real JSON POST requests from HttpWebhookNotifier."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        events_ref = self.events

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8")
                events_ref.append(json.loads(body))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def log_message(self, format: str, *args: Any) -> None:
                return

        self._server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}/webhook/lidl"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _WebhookCaptureServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


def test_deterministic_receipt_key() -> None:
    print("Testing deterministic receipt_key...")
    ext_id = "280200101234567890"
    expected = hashlib.sha256(f"lidl_at|{ext_id}".encode("utf-8")).hexdigest()[:16]
    actual = poller.derive_receipt_key(ext_id)
    assert actual == expected
    assert len(actual) == 16
    assert poller.derive_receipt_key(ext_id) == actual
    print("Deterministic receipt_key test passed!")


def test_lidl_plus_adapter_wrapping_and_auth_detection() -> None:
    print("Testing LidlPlusAdapter wrapping & auth error detection...")
    init_kwargs: dict[str, Any] = {}

    class DummyApi:
        def __init__(self, language: str, country: str, refresh_token: str) -> None:
            init_kwargs["language"] = language
            init_kwargs["country"] = country
            init_kwargs["refresh_token"] = refresh_token

        def tickets(self) -> list[dict[str, Any]]:
            return [{"id": "AT-001", "date": "2026-12-20T14:22:00Z"}]

        def ticket(self, ticket_id: str) -> dict[str, Any]:
            return {"id": ticket_id, "htmlPrintedReceipt": SAMPLE_HTML_RECEIPT}

    adapter = poller.LidlPlusAdapter(
        refresh_token="secret-refresh-token",
        country="AT",
        language="de",
        api_factory=DummyApi,
    )
    summaries = adapter.list_receipts()
    assert init_kwargs == {
        "language": "de",
        "country": "AT",
        "refresh_token": "secret-refresh-token",
    }
    assert len(summaries) == 1
    assert summaries[0].external_id == "AT-001"
    detail = adapter.get_receipt_detail("AT-001")
    assert "LIDL" in detail["htmlPrintedReceipt"]

    # Simulated 401 HTTP error -> LidlAuthError
    class FakeHttpError(Exception):
        def __init__(self) -> None:
            self.response = MagicMock(status_code=401)
            super().__init__("401 Client Error: Unauthorized")

    class FailingApi:
        def __init__(self, **kwargs: Any) -> None:
            pass

        def tickets(self) -> list[dict[str, Any]]:
            raise FakeHttpError()

    failing_adapter = poller.LidlPlusAdapter(
        refresh_token="expired-token",
        api_factory=FailingApi,
    )
    try:
        failing_adapter.list_receipts()
        raise AssertionError("Expected LidlAuthError")
    except poller.LidlAuthError as exc:
        assert "401" in str(exc)

    # lidl-plus==0.3.5 raises KeyError('expires_in') on failed token refresh
    assert poller.is_auth_error(KeyError("expires_in"))
    assert poller.is_auth_error(KeyError("access_token"))
    assert not poller.is_auth_error(KeyError("some_other_field"))

    print("LidlPlusAdapter tests passed!")


def test_first_run_idempotency_and_missing_html() -> None:
    print("Testing first run, idempotent second run, atomic write, SQLite schema, and missing HTML...")
    with tempfile.TemporaryDirectory() as tmpdir, _WebhookCaptureServer() as webhook:
        root = Path(tmpdir)
        queue_db = root / "state" / "lidl_queue.sqlite3"
        queue_dir = root / "queue"

        summaries = [
            poller.ReceiptSummary(external_id="tx-1001", occurred_at="2026-12-21T09:30:00Z"),
            poller.ReceiptSummary(external_id="tx-1002", occurred_at="2026-12-22T17:45:00Z"),
            poller.ReceiptSummary(external_id="tx-no-html", occurred_at="2026-12-23T11:00:00Z"),
        ]
        details = {
            "tx-1001": {
                "id": "tx-1001",
                "date": "2026-12-21T09:30:00Z",
                "htmlPrintedReceipt": SAMPLE_HTML_RECEIPT,
            },
            "tx-1002": {
                "id": "tx-1002",
                "date": "2026-12-22T17:45:00Z",
                "htmlPrintedReceipt": "<html><head></head><body><pre>LIDL BON 2</pre></body></html>",
            },
            "tx-no-html": {
                "id": "tx-no-html",
                "date": "2026-12-23T11:00:00Z",
                # htmlPrintedReceipt intentionally omitted
            },
        }

        config = poller.PollerConfig(
            refresh_token="valid-token",
            queue_db=queue_db,
            queue_dir=queue_dir,
            output_format="pdf",
            n8n_webhook_url=webhook.url,
        )

        # Verify DB does NOT yet contain the key during render (only inserted after os.replace!)
        def check_pre_commit(_html: str, out_path: Path, _fmt: str) -> None:
            assert out_path.parent == queue_dir, "Temp file must be created inside QUEUE_DIR"
            assert out_path.name.startswith(".lidl_tmp_"), f"Expected temp filename, got {out_path.name}"
            conn = sqlite3.connect(str(queue_db))
            try:
                count = conn.execute("SELECT COUNT(*) FROM receipt_files").fetchone()[0]
                # Count should equal number of ALREADY completed files, never include the in-flight one
                existing_final_files = [p for p in queue_dir.iterdir() if not p.name.startswith(".")]
                assert count == len(existing_final_files)
            finally:
                conn.close()

        client = FakeLidlClient(summaries, details)
        renderer = FakeRenderer(on_render_callback=check_pre_commit)

        # --- FIRST RUN ---
        stdout_buf = io.StringIO()
        with redirect_stdout(stdout_buf):
            rc1 = poller.run_poller(config, client=client, renderer=renderer)

        assert rc1 == 0, f"Expected exit 0, got {rc1}"
        assert stdout_buf.getvalue().strip() == "Queued 2 new file(s)"

        # Check staged files in QUEUE_DIR (no temp files left behind)
        staged_files = sorted(p.name for p in queue_dir.iterdir())
        key1 = poller.derive_receipt_key("tx-1001")
        key2 = poller.derive_receipt_key("tx-1002")
        expected_files = sorted([
            f"2026-12-21_lidl-at_{key1}.pdf",
            f"2026-12-22_lidl-at_{key2}.pdf",
        ])
        assert staged_files == expected_files, f"Got {staged_files}, expected {expected_files}"

        # Verify SQLite schema and rows
        conn = sqlite3.connect(str(queue_db))
        try:
            cols = [row[1] for row in conn.execute("PRAGMA table_info(receipt_files)").fetchall()]
            assert cols == ["receipt_key", "external_id", "file_path", "status", "created_at"]
            rows = conn.execute(
                "SELECT receipt_key, external_id, file_path, status, created_at FROM receipt_files ORDER BY external_id"
            ).fetchall()
            assert len(rows) == 2
            assert rows[0][0] == key1 and rows[0][1] == "tx-1001" and rows[0][3] == "pending_review"
            assert rows[1][0] == key2 and rows[1][1] == "tx-1002" and rows[1][3] == "pending_review"
        finally:
            conn.close()

        # Verify webhooks: exactly one per newly queued file
        assert len(webhook.events) == 2
        ev0, ev1 = webhook.events
        assert ev0 == {
            "event": "receipt_pdf_queued",
            "source": "lidl_plus_at",
            "receipt_key": key1,
            "occurred_at": "2026-12-21T09:30:00Z",
            "file_path": str(queue_dir / f"2026-12-21_lidl-at_{key1}.pdf"),
            "filename": f"2026-12-21_lidl-at_{key1}.pdf",
        }
        assert ev1["event"] == "receipt_pdf_queued"
        assert ev1["receipt_key"] == key2

        # --- SECOND IMMEDIATE RUN (IDEMPOTENCY) ---
        webhook.events.clear()
        client2 = FakeLidlClient(summaries, details)
        renderer2 = FakeRenderer()
        stdout_buf2 = io.StringIO()
        with redirect_stdout(stdout_buf2):
            rc2 = poller.run_poller(config, client=client2, renderer=renderer2)

        assert rc2 == 0
        assert stdout_buf2.getvalue().strip() == "Queued 0 new file(s)"
        assert len(webhook.events) == 0, "Idempotent second run must fire zero webhooks"
        assert client2.detail_calls == ["tx-no-html"], (
            f"Already queued receipts must not re-fetch details; got {client2.detail_calls}"
        )
        assert len(renderer2.render_calls) == 0

    print("First run, idempotency, and missing HTML tests passed!")


def test_png_output_format_and_mid_render_cleanup() -> None:
    print("Testing PNG output format and mid-render temp file cleanup...")
    with tempfile.TemporaryDirectory() as tmpdir, _WebhookCaptureServer() as webhook:
        root = Path(tmpdir)
        queue_db = root / "queue.db"
        queue_dir = root / "queue"

        summaries = [
            poller.ReceiptSummary(external_id="png-ok", occurred_at="2026-12-24T08:00:00Z"),
            poller.ReceiptSummary(external_id="png-boom", occurred_at="2026-12-24T08:05:00Z"),
        ]
        details = {
            "png-ok": {"date": "2026-12-24T08:00:00Z", "htmlPrintedReceipt": "<pre>OK RECEIPT</pre>"},
            "png-boom": {"date": "2026-12-24T08:05:00Z", "htmlPrintedReceipt": "<pre>CRASH_ME</pre>"},
        }

        config = poller.PollerConfig(
            refresh_token="valid-token",
            queue_db=queue_db,
            queue_dir=queue_dir,
            output_format="png",
            n8n_webhook_url=webhook.url,
        )

        client = FakeLidlClient(summaries, details)
        renderer = FakeRenderer(fail_for_substring="CRASH_ME")

        stdout_buf = io.StringIO()
        with redirect_stdout(stdout_buf):
            rc = poller.run_poller(config, client=client, renderer=renderer)

        assert rc == 0
        assert stdout_buf.getvalue().strip() == "Queued 1 new file(s)"

        key_ok = poller.derive_receipt_key("png-ok")
        files = list(queue_dir.iterdir())
        assert [f.name for f in files] == [f"2026-12-24_lidl-at_{key_ok}.png"], (
            f"Temp file should have been cleaned up; found {[f.name for f in files]}"
        )
        assert len(webhook.events) == 1
        assert webhook.events[0]["filename"] == f"2026-12-24_lidl-at_{key_ok}.png"

        conn = sqlite3.connect(str(queue_db))
        try:
            rows = conn.execute("SELECT external_id FROM receipt_files").fetchall()
            assert rows == [("png-ok",)]
        finally:
            conn.close()

    print("PNG format and temp cleanup tests passed!")


def test_auth_failure_sends_single_alert_and_preserves_db() -> None:
    print("Testing simulated auth failure (lidl_auth_expired alert, non-zero exit, clean DB/dir)...")
    with tempfile.TemporaryDirectory() as tmpdir, _WebhookCaptureServer() as webhook:
        root = Path(tmpdir)
        queue_db = root / "queue.db"
        queue_dir = root / "queue"
        queue_dir.mkdir()

        # Pre-seed an existing row to prove auth failure never corrupts SQLite
        with poller.ReceiptQueueStore(queue_db) as store:
            store.record_queued(
                receipt_key="existingkey12345",
                external_id="prev-1",
                file_path=queue_dir / "2026-12-19_lidl-at_existingkey12345.pdf",
            )

        config = poller.PollerConfig(
            refresh_token="expired-token",
            queue_db=queue_db,
            queue_dir=queue_dir,
            output_format="pdf",
            n8n_webhook_url=webhook.url,
        )

        client = FakeLidlClient(
            summaries=[],
            details={},
            fail_on_list=poller.LidlAuthError("401 Unauthorized: refresh_token expired"),
        )
        renderer = FakeRenderer()

        rc = poller.run_poller(config, client=client, renderer=renderer)
        assert rc != 0, "Auth failure must exit non-zero"
        assert rc == poller.EXIT_AUTH_EXPIRED

        assert len(webhook.events) == 1, f"Expected exactly 1 auth alert, got {len(webhook.events)}"
        alert = webhook.events[0]
        assert alert["event"] == "lidl_auth_expired"
        assert alert["source"] == "lidl_plus_at"
        assert "401" in alert["error"]
        assert "occurred_at" in alert

        # Ensure zero temp files left in QUEUE_DIR
        assert list(queue_dir.iterdir()) == []

        # Ensure SQLite DB integrity and pre-existing rows are completely intact
        conn = sqlite3.connect(str(queue_db))
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            assert integrity == "ok"
            rows = conn.execute("SELECT receipt_key, external_id FROM receipt_files").fetchall()
            assert rows == [("existingkey12345", "prev-1")]
        finally:
            conn.close()

    print("Auth failure tests passed!")


def test_playwright_renderer_options_and_lazy_launch() -> None:
    print("Testing PlaywrightReceiptRenderer PDF/PNG options and lazy browser launch...")
    mock_page = MagicMock()
    mock_page.evaluate.return_value = 480  # px
    mock_context = MagicMock()
    mock_context.new_page.return_value = mock_page
    mock_browser = MagicMock()
    mock_browser.new_context.return_value = mock_context
    mock_pw_instance = MagicMock()
    mock_pw_instance.chromium.launch.return_value = mock_browser
    mock_sync_pw = MagicMock()
    mock_sync_pw.return_value.start.return_value = mock_pw_instance

    fake_playwright_sync_api = MagicMock(sync_playwright=mock_sync_pw)

    with patch.dict(sys.modules, {"playwright": MagicMock(), "playwright.sync_api": fake_playwright_sync_api}):
        # 1. Idle context manager must NOT launch Chromium
        with poller.PlaywrightReceiptRenderer():
            pass
        assert not mock_sync_pw.called, "Chromium should not launch when 0 receipts are rendered"

        # 2. PDF and PNG render options
        with tempfile.TemporaryDirectory() as tmpdir:
            pdf_out = Path(tmpdir) / "test.pdf"
            png_out = Path(tmpdir) / "test.png"

            with poller.PlaywrightReceiptRenderer() as renderer:
                renderer.render(SAMPLE_HTML_RECEIPT, pdf_out, "pdf")
                renderer.render(SAMPLE_HTML_RECEIPT, png_out, "png")

            mock_pw_instance.chromium.launch.assert_called_once_with(headless=True)
            mock_page.pdf.assert_called_once()
            pdf_kwargs = mock_page.pdf.call_args.kwargs
            assert pdf_kwargs["width"] == "85mm"
            assert pdf_kwargs["print_background"] is True
            assert pdf_kwargs["margin"] == {
                "top": "2.5mm",
                "right": "2.5mm",
                "bottom": "2.5mm",
                "left": "2.5mm",
            }
            assert pdf_kwargs["height"].endswith("mm")

            mock_page.screenshot.assert_called_once_with(
                path=str(png_out),
                full_page=True,
                type="png",
            )
            mock_browser.close.assert_called_once()
            mock_pw_instance.stop.assert_called_once()

    print("PlaywrightReceiptRenderer tests passed!")


def test_env_config_and_dotenv_loader() -> None:
    print("Testing PollerConfig.from_env and .env loader...")
    with tempfile.TemporaryDirectory() as tmpdir:
        env_file = Path(tmpdir) / ".env"
        env_file.write_text(
            '# Comment\nLIDL_REFRESH_TOKEN="tok_from_file"\nOUTPUT_FORMAT=png\nQUEUE_DIR=/tmp/lidl_q\n',
            encoding="utf-8",
        )
        with patch.dict(os.environ, {"OUTPUT_FORMAT": "pdf"}, clear=True):
            poller.load_dotenv_file(env_file)
            cfg = poller.PollerConfig.from_env()
            assert cfg.refresh_token == "tok_from_file"
            # Existing env var must NOT be overridden by .env
            assert cfg.output_format == "pdf"
            assert cfg.queue_dir == Path("/tmp/lidl_q")
            assert cfg.country == "AT"
            assert cfg.language == "de"

    print("PollerConfig and dotenv tests passed!")


def test_refresh_token_pkce_helper() -> None:
    print("Testing get_refresh_token.py PKCE & callback extraction...")
    verifier, challenge = auth_helper.generate_pkce_pair()
    assert len(verifier) >= 43
    assert "=" not in verifier and "=" not in challenge

    url = auth_helper.build_authorize_url(
        "https://accounts.lidl.com/connect/authorize",
        code_challenge=challenge,
        country="AT",
        language="de",
    )
    assert "client_id=LidlPlusNativeClient" in url
    assert "Country=AT" in url
    assert "language=de-AT" in url
    assert "redirect_uri=com.lidlplus.app%3A%2F%2Fcallback" in url

    assert (
        auth_helper.extract_authorization_code(
            "com.lidlplus.app://callback?code=ABC123XYZ&scope=openid"
        )
        == "ABC123XYZ"
    )
    assert (
        auth_helper.extract_authorization_code(
            "Failed to launch 'com.lidlplus.app://callback?code=FROM_CONSOLE&state=1' because the scheme does not have a registered handler."
        )
        == "FROM_CONSOLE"
    )
    assert auth_helper.extract_authorization_code("RAW_CODE_999") == "RAW_CODE_999"

    # Test Playwright auto-capture with mocked playwright.sync_api
    listeners: dict[str, Any] = {}
    mock_page = MagicMock()
    mock_page.is_closed.return_value = False

    def fake_on(event: str, handler: Any) -> None:
        listeners[event] = handler

    def fake_goto(_url: str, **_kwargs: Any) -> None:
        # Simulate Lidl's 302 redirect Location header with the OAuth callback code
        fake_resp = MagicMock()
        fake_resp.headers = {"location": "com.lidlplus.app://callback?code=AUTO_CAPTURED_777&scope=openid"}
        fake_resp.url = "https://accounts.lidl.com/connect/authorize/callback"
        listeners["response"](fake_resp)

    mock_page.on.side_effect = fake_on
    mock_page.goto.side_effect = fake_goto

    mock_context = MagicMock()
    mock_context.new_page.return_value = mock_page
    mock_browser = MagicMock()
    mock_browser.new_context.return_value = mock_context
    mock_pw = MagicMock()
    mock_pw.chromium.launch.return_value = mock_browser
    mock_sync_pw = MagicMock()
    mock_sync_pw.return_value.__enter__.return_value = mock_pw

    with patch.dict(
        sys.modules,
        {"playwright": MagicMock(), "playwright.sync_api": MagicMock(sync_playwright=mock_sync_pw)},
    ):
        captured_code = auth_helper.capture_code_with_playwright(url, timeout_seconds=10)
        assert captured_code == "AUTO_CAPTURED_777"
        mock_pw.chromium.launch.assert_called_once_with(headless=False)
        mock_browser.close.assert_called_once()

    # Test --write-env helper
    with tempfile.TemporaryDirectory() as tmpdir:
        env_path = Path(tmpdir) / ".env"
        env_path.write_text("OUTPUT_FORMAT=pdf\nLIDL_REFRESH_TOKEN=old_tok\n", encoding="utf-8")
        auth_helper.update_env_file(env_path, "new_tok_123")
        content = env_path.read_text(encoding="utf-8")
        assert "LIDL_REFRESH_TOKEN=new_tok_123" in content
        assert "old_tok" not in content
        assert "OUTPUT_FORMAT=pdf" in content

    print("get_refresh_token.py tests passed!")


if __name__ == "__main__":
    test_deterministic_receipt_key()
    test_lidl_plus_adapter_wrapping_and_auth_detection()
    test_first_run_idempotency_and_missing_html()
    test_png_output_format_and_mid_render_cleanup()
    test_auth_failure_sends_single_alert_and_preserves_db()
    test_playwright_renderer_options_and_lazy_launch()
    test_env_config_and_dotenv_loader()
    test_refresh_token_pkce_helper()
    print("\nALL LIDL PDF POLLER TESTS PASSED SUCCESSFULLY!")
