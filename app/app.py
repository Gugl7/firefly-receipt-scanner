import asyncio
import base64
import json
import os
import re
import shutil
import sys
import tempfile
import time
import uuid

from fastapi import (
    FastAPI,
    File,
    Form,
    Request,
    UploadFile,
)
from fastapi.middleware.trustedhost import TrustedHostMiddleware
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
import httpx
from fastapi.templating import Jinja2Templates
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from .account_matching import (
    enrich_extracted_data_accounts,
    match_account_for_receipt,
)
from .config import get_settings
from .connections import (
    disconnect_source,
    ensure_enable_banking_cert,
    finish_lidl_oauth,
    finish_revolut_auth,
    get_connections_status,
    save_browser_session,
    save_joe_nextcloud_config,
    select_revolut_account,
    start_lidl_oauth,
    start_revolut_auth,
    test_all_connections,
    test_connection,
)
from .csv_processor import parse_csv_transactions
from .firefly import (
    check_duplicate_transactions,
    get_firefly_asset_accounts,
    get_firefly_budgets,
    get_firefly_categories,
)
from .image_utils import (
    build_attachment_filename,
    detect_file_extension,
    sanitize_filename,
)
from .queue_inbox import (
    list_queued_receipts,
    load_queued_json_receipt,
    remove_queued_file_for_batch_item,
    save_batch_queue_sources,
    summarize_queue,
)
from .receipt_processing import (
    create_transaction_from_data,
    extract_receipt_data,
    extract_receipt_data_from_text,
    refine_csv_transactions_with_llm,
)

# In-memory submission cache to prevent double-click / rapid re-submit duplicates
_recent_submissions: dict[str, tuple[float, str]] = {}


def is_duplicate_submission(submission_id: str) -> bool:
    if not submission_id:
        return False
    now = time.time()
    # Expire entries older than 5 minutes
    expired = [k for k, (ts, _) in _recent_submissions.items() if now - ts > 300]
    for k in expired:
        _recent_submissions.pop(k, None)
    return submission_id in _recent_submissions


def record_submission(submission_id: str, result: str):
    if submission_id:
        _recent_submissions[submission_id] = (time.time(), result)


def sanitize_filename(name: str) -> str:
    """Make a string safe to use as an attachment filename."""
    name = re.sub(r"[^A-Za-z0-9_-]+", "_", name).strip("_")
    return name[:50] or "receipt"


def cleanup_old_batches(max_age_seconds: int = 7200):
    """Remove batch directories older than max_age_seconds (default 2 hours)."""
    base_dir = os.path.join(tempfile.gettempdir(), "receipt_scanner")
    if not os.path.exists(base_dir):
        return
    now = time.time()
    for entry in os.scandir(base_dir):
        if entry.is_dir():
            try:
                if now - entry.stat().st_mtime > max_age_seconds:
                    shutil.rmtree(entry.path, ignore_errors=True)
            except Exception:
                pass


def test_firefly_connection():
    """Test the connection to Firefly III by attempting to fetch categories."""
    try:
        categories = get_firefly_categories()
        if categories is None:
            print("Error: Could not connect to Firefly III. Categories returned None.")
            return False
        print("Successfully connected to Firefly III")
        return True
    except Exception as e:
        print(f"Error connecting to Firefly III: {str(e)}")
        return False


app = FastAPI(title="Receipt to Firefly III")

# Add ProxyHeadersMiddleware to trust X-Forwarded-Proto and X-Forwarded-Host from reverse proxy
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts="*")

# Test Firefly III connection before proceeding
if not test_firefly_connection():
    print("Failed to establish connection to Firefly III. Exiting...")
    sys.exit(1)

# Add trusted host middleware to handle forwarded headers
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["*"])

# Create a static directory if it doesn't exist
os.makedirs("app/static", exist_ok=True)
app.mount("/static", StaticFiles(directory="app/static"), name="static")

# Set up templates (with automatic CSS cache-buster based on styles.css mtime)
templates = Jinja2Templates(directory="app/templates")
try:
    templates.env.globals["css_version"] = str(int(os.path.getmtime("app/static/css/styles.css")))
except OSError:
    templates.env.globals["css_version"] = "1"


def _render_upload_page(
    request: Request,
    asset_accounts: list[str] | None = None,
    success_message: str | None = None,
    error_message: str | None = None,
    active_tab: str = "files",
):
    settings = get_settings()
    if asset_accounts is None:
        asset_accounts = get_firefly_asset_accounts() or ["Cash wallet"]
    queue_dir = getattr(settings, "receipt_queue_dir", "")
    sessions_dir = getattr(settings, "pollers_sessions_dir", "/data/sessions")
    ctx: dict = {
        "request": request,
        "asset_accounts": asset_accounts,
        "ocr_enabled": getattr(settings, "ocr_enabled", False),
        "ocr_skip_llm": getattr(settings, "ocr_skip_llm", False),
        "queue_summary": summarize_queue(queue_dir),
        "connections": get_connections_status(sessions_dir, queue_dir),
        "active_tab": active_tab,
    }
    if success_message:
        ctx["success_message"] = success_message
    if error_message:
        ctx["error_message"] = error_message
    return templates.TemplateResponse("upload.html", ctx)


@app.get("/", response_class=HTMLResponse)
async def root(request: Request, cancel_batch: str | None = None, tab: str = "files"):
    """Serve a simple HTML form for uploading receipts."""
    if cancel_batch:
        batch_dir = os.path.join(tempfile.gettempdir(), "receipt_scanner", cancel_batch)
        shutil.rmtree(batch_dir, ignore_errors=True)
        print(f"Batch {cancel_batch} cancelled and cleaned up.")

    # Fetch asset accounts from Firefly III
    asset_accounts = get_firefly_asset_accounts()

    # If no accounts were fetched, use a default
    if not asset_accounts:
        asset_accounts = ["Cash wallet"]
        print("Using default asset account due to Firefly III connection issues")

    active_tab = tab if tab in ("files", "csv", "text", "connections") else "files"
    return _render_upload_page(request, asset_accounts=asset_accounts, active_tab=active_tab)


@app.post("/connections/lidl/start", response_class=HTMLResponse)
async def connections_lidl_start(request: Request):
    settings = get_settings()
    try:
        start_lidl_oauth(getattr(settings, "pollers_sessions_dir", "/data/sessions"))
        return _render_upload_page(
            request,
            success_message="Lidl Plus sign-in link ready. Open it below, sign in, and paste the callback URL.",
            active_tab="connections",
        )
    except Exception as e:
        return _render_upload_page(request, error_message=str(e), active_tab="connections")


@app.post("/connections/lidl/finish", response_class=HTMLResponse)
async def connections_lidl_finish(request: Request, callback_url: str = Form(default="")):
    settings = get_settings()
    try:
        finish_lidl_oauth(getattr(settings, "pollers_sessions_dir", "/data/sessions"), callback_url)
        return _render_upload_page(
            request,
            success_message="Lidl Plus Austria connected! New receipts will be polled automatically.",
            active_tab="connections",
        )
    except Exception as e:
        return _render_upload_page(request, error_message=str(e), active_tab="connections")


@app.post("/connections/session/{source}", response_class=HTMLResponse)
async def connections_upload_session(
    request: Request,
    source: str,
    session_file: UploadFile = File(...),
):
    settings = get_settings()
    try:
        raw = await session_file.read()
        save_browser_session(getattr(settings, "pollers_sessions_dir", "/data/sessions"), source, raw)
        return _render_upload_page(
            request,
            success_message=f"Saved browser session for {source}. New receipts will be polled automatically.",
            active_tab="connections",
        )
    except Exception as e:
        return _render_upload_page(request, error_message=str(e), active_tab="connections")


@app.post("/connections/revolut/cert", response_class=HTMLResponse)
async def connections_revolut_cert(request: Request):
    settings = get_settings()
    try:
        ensure_enable_banking_cert(getattr(settings, "pollers_sessions_dir", "/data/sessions"))
        return _render_upload_page(
            request,
            success_message="Generated Enable Banking RSA certificate. Download it and upload to enablebanking.com.",
            active_tab="connections",
        )
    except Exception as e:
        return _render_upload_page(request, error_message=str(e), active_tab="connections")


@app.get("/connections/revolut/cert.pem")
async def connections_revolut_cert_download():
    settings = get_settings()
    _, cert_pem = ensure_enable_banking_cert(getattr(settings, "pollers_sessions_dir", "/data/sessions"))
    return PlainTextResponse(
        content=cert_pem,
        media_type="application/x-pem-file",
        headers={"Content-Disposition": 'attachment; filename="enable_banking_cert.pem"'},
    )


@app.post("/connections/revolut/start")
async def connections_revolut_start(
    request: Request,
    app_id: str = Form(default=""),
    redirect_url: str = Form(default=""),
    bank_name: str = Form(default="Revolut"),
    country: str = Form(default="AT"),
):
    settings = get_settings()
    target_redirect = (redirect_url or "").strip() or str(
        request.url_for("connections_revolut_callback")
    )
    try:
        auth_url = start_revolut_auth(
            getattr(settings, "pollers_sessions_dir", "/data/sessions"),
            app_id=app_id,
            redirect_url=target_redirect,
            bank_name=bank_name,
            country=country,
        )
        return RedirectResponse(url=auth_url, status_code=303)
    except Exception as e:
        return _render_upload_page(request, error_message=str(e), active_tab="connections")


@app.get("/connections/revolut/callback", response_class=HTMLResponse)
async def connections_revolut_callback(request: Request):
    """Automatic Enable Banking OAuth redirect handler (no manual URL copy-paste needed)."""
    settings = get_settings()
    try:
        res = finish_revolut_auth(
            getattr(settings, "pollers_sessions_dir", "/data/sessions"),
            str(request.url),
        )
        if res.get("account_uid"):
            msg = "Revolut connected automatically! Booked EUR transactions will be polled."
        else:
            msg = "Revolut authorized! Select your EUR account below to finish."
        return _render_upload_page(request, success_message=msg, active_tab="connections")
    except Exception as e:
        return _render_upload_page(request, error_message=str(e), active_tab="connections")


@app.post("/connections/revolut/finish", response_class=HTMLResponse)
async def connections_revolut_finish(request: Request, callback_url: str = Form(default="")):
    settings = get_settings()
    try:
        res = finish_revolut_auth(getattr(settings, "pollers_sessions_dir", "/data/sessions"), callback_url)
        if res.get("account_uid"):
            msg = "Revolut connected! Booked EUR transactions will be polled automatically."
        else:
            msg = "Revolut authorized! Select your EUR account below to finish."
        return _render_upload_page(request, success_message=msg, active_tab="connections")
    except Exception as e:
        return _render_upload_page(request, error_message=str(e), active_tab="connections")


@app.post("/connections/revolut/select", response_class=HTMLResponse)
async def connections_revolut_select(
    request: Request,
    account_uid: str = Form(default=""),
    account_name: str = Form(default="Revolut"),
):
    settings = get_settings()
    try:
        select_revolut_account(
            getattr(settings, "pollers_sessions_dir", "/data/sessions"),
            account_uid=account_uid,
            account_name=account_name,
        )
        return _render_upload_page(
            request,
            success_message=f"Connected Revolut account ({account_name})!",
            active_tab="connections",
        )
    except Exception as e:
        return _render_upload_page(request, error_message=str(e), active_tab="connections")


@app.post("/connections/test-all", response_class=HTMLResponse)
async def connections_test_all(request: Request):
    settings = get_settings()
    sessions_dir = getattr(settings, "pollers_sessions_dir", "/data/sessions")
    queue_dir = getattr(settings, "receipt_queue_dir", "")
    results = test_all_connections(sessions_dir, queue_dir)
    ok_cnt = sum(1 for r in results.values() if r.get("state") == "ok")
    exp_cnt = sum(1 for r in results.values() if r.get("state") == "expired")
    err_cnt = sum(1 for r in results.values() if r.get("state") == "error")
    summary = f"Connection check finished: {ok_cnt} OK"
    if exp_cnt:
        summary += f", {exp_cnt} expired"
    if err_cnt:
        summary += f", {err_cnt} error(s)"
    return _render_upload_page(
        request,
        success_message=summary if (exp_cnt == 0 and err_cnt == 0) else None,
        error_message=summary if (exp_cnt > 0 or err_cnt > 0) else None,
        active_tab="connections",
    )


@app.post("/connections/{source}/test", response_class=HTMLResponse)
async def connections_test_one(request: Request, source: str):
    settings = get_settings()
    sessions_dir = getattr(settings, "pollers_sessions_dir", "/data/sessions")
    queue_dir = getattr(settings, "receipt_queue_dir", "")
    res = test_connection(sessions_dir, queue_dir, source)
    if res.get("state") == "ok":
        return _render_upload_page(
            request,
            success_message=f"{source}: {res.get('message')}",
            active_tab="connections",
        )
    return _render_upload_page(
        request,
        error_message=f"{source}: {res.get('message')}",
        active_tab="connections",
    )


@app.post("/connections/joe/nextcloud", response_class=HTMLResponse)
async def connections_joe_nextcloud(
    request: Request,
    webdav_url: str = Form(default=""),
    username: str = Form(default=""),
    password: str = Form(default=""),
    delete_after_queue: str = Form(default=""),
):
    settings = get_settings()
    sessions_dir = getattr(settings, "pollers_sessions_dir", "/data/sessions")
    queue_dir = getattr(settings, "receipt_queue_dir", "")
    try:
        save_joe_nextcloud_config(
            sessions_dir,
            webdav_url=webdav_url,
            username=username,
            password=password,
            delete_after_queue=delete_after_queue.strip().lower() in ("true", "1", "on", "yes"),
        )
        res = test_connection(sessions_dir, queue_dir, "joe")
        if res.get("state") == "ok":
            return _render_upload_page(
                request,
                success_message="Nextcloud WebDAV folder connected and verified for jö Bonus Club!",
                active_tab="connections",
            )
        return _render_upload_page(
            request,
            error_message=f"Saved Nextcloud settings, but connection check failed: {res.get('message')}",
            active_tab="connections",
        )
    except Exception as e:
        return _render_upload_page(request, error_message=str(e), active_tab="connections")


@app.post("/connections/{source}/disconnect", response_class=HTMLResponse)
async def connections_disconnect(request: Request, source: str):
    settings = get_settings()
    disconnect_source(getattr(settings, "pollers_sessions_dir", "/data/sessions"), source)
    return _render_upload_page(
        request,
        success_message=f"Disconnected {source}.",
        active_tab="connections",
    )


# --- JSON API endpoints for programmatic OAuth / session upload ---

@app.post("/connections/api/lidl/start")
async def api_connections_lidl_start():
    settings = get_settings()
    try:
        auth_url = start_lidl_oauth(getattr(settings, "pollers_sessions_dir", "/data/sessions"))
        return JSONResponse({"ok": True, "auth_url": auth_url})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@app.post("/connections/api/lidl/finish")
async def api_connections_lidl_finish(request: Request):
    settings = get_settings()
    try:
        body = await request.json()
        callback_url = str(body.get("callback_url") or "")
        finish_lidl_oauth(getattr(settings, "pollers_sessions_dir", "/data/sessions"), callback_url)
        return JSONResponse({"ok": True, "source": "lidl"})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@app.post("/connections/api/session/{source}")
async def api_connections_save_session(source: str, request: Request):
    settings = get_settings()
    try:
        raw = await request.body()
        save_browser_session(getattr(settings, "pollers_sessions_dir", "/data/sessions"), source, raw)
        return JSONResponse({"ok": True, "source": source})
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


# --- Built-in interactive Playwright remote login proxy (no browser extension required) ---

_finished_lidl_callbacks: set[str] = set()


def _pollers_api_base() -> str:
    return os.environ.get("POLLERS_API_URL", "http://receipt-pollers:8001").strip().rstrip("/")


@app.post("/connections/api/remote-login/start")
async def api_remote_login_start(request: Request):
    settings = get_settings()
    sessions_dir = getattr(settings, "pollers_sessions_dir", "/data/sessions")
    try:
        body = await request.json()
        source = str(body.get("source") or "").strip().lower()
        payload: dict = {"source": source}
        if source == "lidl":
            payload["auth_url"] = start_lidl_oauth(sessions_dir)
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(f"{_pollers_api_base()}/login/start", json=payload)
        return JSONResponse(resp.json(), status_code=resp.status_code)
    except httpx.RequestError as e:
        return JSONResponse(
            {"ok": False, "error": f"Could not reach receipt-pollers service ({e}). Make sure receipt-pollers is running."},
            status_code=502,
        )
    except Exception as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)


@app.get("/connections/api/remote-login/status")
async def api_remote_login_status():
    settings = get_settings()
    sessions_dir = getattr(settings, "pollers_sessions_dir", "/data/sessions")
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{_pollers_api_base()}/login/status")
        data = resp.json()
        cb = str(data.get("callback_url") or "").strip()
        if data.get("source") == "lidl" and cb and cb not in _finished_lidl_callbacks:
            _finished_lidl_callbacks.add(cb)
            try:
                finish_lidl_oauth(sessions_dir, cb)
                data["done"] = True
                data["state"] = "done"
                data["message"] = "Lidl Plus Austria connected!"
            except Exception as e:
                data["done"] = False
                data["state"] = "error"
                data["error"] = str(e)
                data["message"] = str(e)
        return JSONResponse(data, status_code=resp.status_code, headers={"Cache-Control": "no-store"})
    except httpx.RequestError as e:
        return JSONResponse({"active": False, "state": "error", "error": str(e)}, status_code=502)


@app.get("/connections/api/remote-login/frame")
async def api_remote_login_frame():
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(f"{_pollers_api_base()}/login/frame")
        if resp.status_code == 204:
            return Response(status_code=204, headers={"Cache-Control": "no-store"})
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )
    except httpx.RequestError:
        return Response(status_code=204, headers={"Cache-Control": "no-store"})


@app.post("/connections/api/remote-login/action")
async def api_remote_login_action(request: Request):
    try:
        body = await request.json()
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(f"{_pollers_api_base()}/login/action", json=body)
        return JSONResponse(resp.json(), status_code=resp.status_code)
    except httpx.RequestError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)


@app.post("/connections/api/remote-login/stop")
async def api_remote_login_stop():
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(f"{_pollers_api_base()}/login/stop")
        return JSONResponse(resp.json(), status_code=resp.status_code)
    except httpx.RequestError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=502)


@app.post("/queue/review")
async def review_queued_receipts(
    request: Request,
    source: str = Form(default=""),
):
    """Load staged receipts from RECEIPT_QUEUE_DIR (all or a specific source) into batch review."""
    try:
        cleanup_old_batches()
        settings = get_settings()
        queue_dir = getattr(settings, "receipt_queue_dir", "")
        queued = list_queued_receipts(queue_dir, source_filter=source or None)

        asset_accounts = get_firefly_asset_accounts() or ["Cash wallet"]
        chosen_account = asset_accounts[0]

        if not queued:
            return templates.TemplateResponse(
                "upload.html",
                {
                    "request": request,
                    "asset_accounts": asset_accounts,
                    "ocr_enabled": getattr(settings, "ocr_enabled", False),
                    "ocr_skip_llm": getattr(settings, "ocr_skip_llm", False),
                    "queue_summary": summarize_queue(queue_dir),
                    "success_message": "No queued receipts found to review.",
                },
            )

        batch_id = str(uuid.uuid4())
        batch_dir = os.path.join(tempfile.gettempdir(), "receipt_scanner", batch_id)
        os.makedirs(batch_dir, exist_ok=True)

        queue_mapping: dict[str, str] = {}
        first_bytes: bytes | None = None
        first_filename: str | None = None
        first_json_data: dict | None = None
        staged_count = 0

        categories = get_firefly_categories() or ["Groceries", "Dining", "Shopping", "Other"]
        budgets = get_firefly_budgets() or ["Monthly", "Weekly", "Other"]

        for item in queued:
            try:
                with open(item["path"], "rb") as f_src:
                    content = f_src.read()
            except OSError as e:
                print(f"Warning: Could not read queued receipt {item['path']}: {e}")
                continue
            if not content:
                continue

            idx = staged_count
            is_json_item = item["filename"].lower().endswith(".json")
            if is_json_item:
                try:
                    parsed_json = load_queued_json_receipt(content, categories, budgets)
                except Exception as e:
                    print(f"Warning: Invalid queued JSON receipt {item['path']}: {e}")
                    continue
                with open(os.path.join(batch_dir, f"{idx}.json"), "w", encoding="utf-8") as f_j:
                    json.dump(parsed_json, f_j)
                if idx == 0:
                    first_json_data = parsed_json
            else:
                with open(os.path.join(batch_dir, f"{idx}.dat"), "wb") as f_out:
                    f_out.write(content)
                with open(os.path.join(batch_dir, f"{idx}.name"), "w", encoding="utf-8") as f_name:
                    f_name.write(item["filename"])
                if idx == 0:
                    first_bytes = content
                    first_filename = item["filename"]

            queue_mapping[str(idx)] = item["path"]
            staged_count += 1

        if staged_count == 0 or (first_bytes is None and first_json_data is None):
            shutil.rmtree(batch_dir, ignore_errors=True)
            return templates.TemplateResponse(
                "upload.html",
                {
                    "request": request,
                    "asset_accounts": asset_accounts,
                    "ocr_enabled": getattr(settings, "ocr_enabled", False),
                    "ocr_skip_llm": getattr(settings, "ocr_skip_llm", False),
                    "queue_summary": summarize_queue(queue_dir),
                    "success_message": "No readable queued receipts found.",
                },
            )

        save_batch_queue_sources(batch_dir, queue_mapping)
        print(
            f"Loaded {staged_count} queued receipt(s) (source={source or 'all'}) into batch {batch_id}."
        )

        if first_json_data is not None:
            extracted_data = first_json_data
        else:
            extracted_data = await extract_receipt_data(
                first_bytes,
                filename=first_filename or "receipt_1.pdf",
            )
        extracted_data = enrich_extracted_data_accounts(
            extracted_data,
            asset_accounts,
            extracted_data.get("source_account") or chosen_account,
        )
        duplicates = check_duplicate_transactions(
            extracted_data.get("date", ""),
            extracted_data.get("amount", 0.0),
            extracted_data.get("store_name", ""),
        )
        submission_id = str(uuid.uuid4())

        return templates.TemplateResponse(
            "review.html",
            {
                "request": request,
                "extracted_data": extracted_data,
                "batch_id": batch_id,
                "current_index": 0,
                "batch_total": staged_count,
                "created_count": 0,
                "asset_accounts": asset_accounts,
                "duplicates": duplicates,
                "submission_id": submission_id,
            },
        )
    except Exception as e:
        print(f"Error loading queued receipts: {str(e)}")
        return templates.TemplateResponse(
            "error.html",
            {
                "request": request,
                "error_message": f"Error loading queued receipts: {str(e)}",
            },
        )


@app.post("/extract")
async def extract_receipt(
    request: Request,
    source_account: str = Form(default=""),
    files: list[UploadFile] = File(default=[]),
    file: UploadFile | None = File(default=None),
    receipt_text: str = Form(default=""),
    csv_file: UploadFile | None = File(default=None),
    csv_source_account: str = Form(default=""),
    system_prompt: str = Form(default=""),
    csv_system_prompt: str = Form(default=""),
    text_system_prompt: str = Form(default=""),
    use_ocr: str = Form(default=""),
):
    try:
        cleanup_old_batches()

        # Determine default source account from Firefly III
        asset_accounts = get_firefly_asset_accounts() or ["Cash wallet"]
        chosen_account = (
            source_account.strip()
            if source_account and source_account.strip()
            else asset_accounts[0]
        )

        # 1. Check if receipt text was submitted (Text mode)
        cleaned_text = receipt_text.strip() if receipt_text else ""
        if cleaned_text:
            text_prompt = (text_system_prompt or system_prompt or "").strip()
            print("Processing receipt from text input...")
            extracted_txs = await extract_receipt_data_from_text(
                cleaned_text, system_prompt=text_prompt
            )
            if not isinstance(extracted_txs, list):
                extracted_txs = [extracted_txs]

            if not extracted_txs:
                return templates.TemplateResponse(
                    "error.html",
                    {
                        "request": request,
                        "error_message": "Could not extract any transactions from the provided text. Please verify the text and try again.",
                    },
                )

            # If multiple transactions were extracted, launch a batch session
            if len(extracted_txs) > 1:
                print(
                    f"Multi-transaction text input: extracted {len(extracted_txs)} transactions."
                )
                batch_id = str(uuid.uuid4())
                batch_dir = os.path.join(tempfile.gettempdir(), "receipt_scanner", batch_id)
                os.makedirs(batch_dir, exist_ok=True)

                with open(os.path.join(batch_dir, "batch_type.txt"), "w") as f_type:
                    f_type.write("text")

                # Enrich all transactions with account mappings and persist as {idx}.json
                enriched_txs = []
                for idx, tx_data in enumerate(extracted_txs):
                    enriched = enrich_extracted_data_accounts(
                        tx_data, asset_accounts, source_account
                    )
                    enriched_txs.append(enriched)
                    target_json = os.path.join(batch_dir, f"{idx}.json")
                    with open(target_json, "w", encoding="utf-8") as f_out:
                        json.dump(enriched, f_out, ensure_ascii=False)

                first_tx = enriched_txs[0]
                duplicates = check_duplicate_transactions(
                    first_tx.get("date", ""),
                    first_tx.get("amount", 0.0),
                    first_tx.get("store_name", ""),
                )
                submission_id = str(uuid.uuid4())

                return templates.TemplateResponse(
                    "review.html",
                    {
                        "request": request,
                        "extracted_data": first_tx,
                        "batch_id": batch_id,
                        "current_index": 0,
                        "batch_total": len(enriched_txs),
                        "created_count": 0,
                        "asset_accounts": asset_accounts,
                        "duplicates": duplicates,
                        "submission_id": submission_id,
                    },
                )

            # Single transaction mode
            single_tx = enrich_extracted_data_accounts(
                extracted_txs[0], asset_accounts, source_account
            )
            duplicates = check_duplicate_transactions(
                single_tx.get("date", ""),
                single_tx.get("amount", 0.0),
                single_tx.get("store_name", ""),
            )
            submission_id = str(uuid.uuid4())

            return templates.TemplateResponse(
                "review.html",
                {
                    "request": request,
                    "extracted_data": single_tx,
                    "batch_id": "",
                    "current_index": 0,
                    "batch_total": 1,
                    "created_count": 0,
                    "asset_accounts": asset_accounts,
                    "duplicates": duplicates,
                    "submission_id": submission_id,
                },
            )

        # 2. Check if a CSV file was uploaded (CSV mode)
        all_files = [f for f in files if f.filename]
        if file and file.filename and file not in all_files:
            all_files.append(file)

        csv_upload = None
        if csv_file and csv_file.filename:
            csv_upload = csv_file
        else:
            for f in all_files:
                if f.filename and f.filename.lower().endswith(".csv"):
                    csv_upload = f
                    break

        if csv_upload:
            print(f"Processing CSV upload: {csv_upload.filename}...")
            csv_bytes = await csv_upload.read()
            if not csv_bytes:
                return templates.TemplateResponse(
                    "error.html",
                    {
                        "request": request,
                        "error_message": "Uploaded CSV file was empty. Please select a valid CSV file.",
                    },
                )

            effective_account = (
                csv_source_account.strip()
                if csv_source_account and csv_source_account.strip()
                else chosen_account
            )

            csv_prompt = (csv_system_prompt or system_prompt or "").strip()

            parsed_txs = parse_csv_transactions(
                csv_bytes,
                default_account=effective_account,
                asset_accounts=asset_accounts,
            )

            # If deterministic parser found 0 transactions and a prompt was provided, try LLM fallback on raw CSV text
            if not parsed_txs and csv_prompt:
                print("Deterministic CSV parsing found 0 rows. Attempting LLM extraction from CSV text...")
                try:
                    from .csv_processor import decode_csv_bytes
                    csv_text = decode_csv_bytes(csv_bytes)
                    # Limit sample to first 25 non-empty lines to prevent token timeouts
                    csv_lines = [l for l in csv_text.splitlines() if l.strip()]
                    sample_text = "\n".join(csv_lines[:25])
                    extracted_txs = await asyncio.wait_for(
                        extract_receipt_data_from_text(sample_text, system_prompt=csv_prompt),
                        timeout=15.0,
                    )
                    if extracted_txs:
                        parsed_txs = [
                            enrich_extracted_data_accounts(tx, asset_accounts, effective_account)
                            for tx in extracted_txs
                        ]
                except Exception as e:
                    print(f"Warning: Fallback LLM text extraction for CSV failed or timed out: {e}")

            # If transactions were found and a custom prompt was provided, refine them using fast parallel LLM
            if parsed_txs and csv_prompt:
                try:
                    parsed_txs = await asyncio.wait_for(
                        refine_csv_transactions_with_llm(
                            parsed_txs,
                            system_prompt=csv_prompt,
                            categories=get_firefly_categories(),
                            budgets=get_firefly_budgets(),
                            asset_accounts=asset_accounts,
                        ),
                        timeout=20.0,
                    )
                except Exception as e:
                    print(
                        f"Warning: CSV LLM refinement failed or timed out ({e}), proceeding with parsed transactions."
                    )

            if not parsed_txs:
                return templates.TemplateResponse(
                    "error.html",
                    {
                        "request": request,
                        "error_message": "Could not find any valid transactions in the CSV file. Please make sure the CSV contains date and amount columns.",
                    },
                )

            print(f"Parsed {len(parsed_txs)} transactions from CSV.")

            # Create batch session directory to store parsed transactions
            batch_id = str(uuid.uuid4())
            batch_dir = os.path.join(tempfile.gettempdir(), "receipt_scanner", batch_id)
            os.makedirs(batch_dir, exist_ok=True)

            with open(os.path.join(batch_dir, "batch_type.txt"), "w") as f_type:
                f_type.write("csv")

            if csv_prompt:
                with open(os.path.join(batch_dir, "system_prompt.txt"), "w", encoding="utf-8") as f_sp:
                    f_sp.write(csv_prompt)

            for idx, tx_data in enumerate(parsed_txs):
                target_json = os.path.join(batch_dir, f"{idx}.json")
                with open(target_json, "w", encoding="utf-8") as f_out:
                    json.dump(tx_data, f_out, ensure_ascii=False)

            first_tx = parsed_txs[0]
            duplicates = check_duplicate_transactions(
                first_tx.get("date", ""),
                first_tx.get("amount", 0.0),
                first_tx.get("store_name", ""),
            )
            submission_id = str(uuid.uuid4())

            return templates.TemplateResponse(
                "review.html",
                {
                    "request": request,
                    "extracted_data": first_tx,
                    "batch_id": batch_id,
                    "current_index": 0,
                    "batch_total": len(parsed_txs),
                    "created_count": 0,
                    "asset_accounts": asset_accounts,
                    "duplicates": duplicates,
                    "submission_id": submission_id,
                },
            )

        # 3. Files mode (Images or PDFs)
        if not all_files:
            return templates.TemplateResponse(
                "error.html",
                {
                    "request": request,
                    "error_message": "Please upload at least one receipt file (image/PDF) or paste receipt text.",
                },
            )

        # Create batch session directory to store remaining images
        batch_id = str(uuid.uuid4())
        batch_dir = os.path.join(tempfile.gettempdir(), "receipt_scanner", batch_id)
        os.makedirs(batch_dir, exist_ok=True)

        valid_count = 0
        first_bytes = None
        first_filename = None

        for idx, upload_file in enumerate(all_files):
            contents = await upload_file.read()
            if contents:
                target_path = os.path.join(batch_dir, f"{valid_count}.dat")
                with open(target_path, "wb") as f_out:
                    f_out.write(contents)
                name_path = os.path.join(batch_dir, f"{valid_count}.name")
                with open(name_path, "w") as f_name:
                    f_name.write(upload_file.filename or "")
                if valid_count == 0:
                    first_bytes = contents
                    first_filename = upload_file.filename
                valid_count += 1

        if valid_count == 0 or not first_bytes:
            shutil.rmtree(batch_dir, ignore_errors=True)
            return templates.TemplateResponse(
                "error.html",
                {
                    "request": request,
                    "error_message": "Uploaded files were empty. Please try again with valid receipt images.",
                },
            )

        files_prompt = (system_prompt or csv_system_prompt or text_system_prompt or "").strip()
        if files_prompt:
            with open(os.path.join(batch_dir, "system_prompt.txt"), "w", encoding="utf-8") as f_sp:
                f_sp.write(files_prompt)

        effective_use_ocr = None
        if use_ocr and use_ocr.strip():
            effective_use_ocr = (use_ocr.strip().lower() in ("true", "1", "on", "yes"))
            with open(os.path.join(batch_dir, "use_ocr.txt"), "w") as f_ocr:
                f_ocr.write(str(effective_use_ocr))

        print(
            f"Created batch {batch_id} with {valid_count} receipts. Processing receipt 1 of {valid_count}..."
        )

        # Process the first image
        extracted_data = await extract_receipt_data(
            first_bytes,
            filename=first_filename or "receipt_1.jpg",
            system_prompt=files_prompt,
            use_ocr=effective_use_ocr,
        )
        extracted_data = enrich_extracted_data_accounts(
            extracted_data, asset_accounts, source_account
        )

        duplicates = check_duplicate_transactions(
            extracted_data.get("date", ""),
            extracted_data.get("amount", 0.0),
            extracted_data.get("store_name", ""),
        )
        submission_id = str(uuid.uuid4())

        return templates.TemplateResponse(
            "review.html",
            {
                "request": request,
                "extracted_data": extracted_data,
                "batch_id": batch_id,
                "current_index": 0,
                "batch_total": valid_count,
                "created_count": 0,
                "asset_accounts": asset_accounts,
                "duplicates": duplicates,
                "submission_id": submission_id,
            },
        )
    except TimeoutError as e:
        return templates.TemplateResponse(
            "error.html",
            {
                "request": request,
                "error_message": f"Operation timed out: {str(e)}",
            },
        )
    except Exception as e:
        return templates.TemplateResponse(
            "error.html", {"request": request, "error_message": str(e)}
        )


@app.post("/create-transaction")
async def create_transaction(
    request: Request,
    date: str = Form(...),
    time: str = Form(""),
    amount: float = Form(...),
    store_name: str = Form(...),
    description: str = Form(...),
    notes: str = Form(""),
    category: str = Form(""),
    budget: str = Form(""),
    source_account: str = Form(""),
    transaction_type: str = Form("withdrawal"),
    destination_account: str = Form(""),
    attach_receipt: str = Form(""),
    image_base64: str = Form(""),
    original_filename: str = Form(""),
    original_file_base64: str = Form(""),
    batch_id: str = Form(""),
    current_index: int = Form(0),
    batch_total: int = Form(1),
    created_count: int = Form(0),
    action: str = Form("create"),
    submission_id: str = Form(""),
    split_payload: str = Form(""),
):
    try:
        def resolve_attachment(index: int) -> tuple[bytes | None, str]:
            if not attach_receipt:
                return None, "receipt.jpg"

            att_bytes = None
            att_name = None

            # 1. Prefer reading raw original file from batch directory on disk
            if batch_id:
                b_dir = os.path.join(tempfile.gettempdir(), "receipt_scanner", batch_id)
                d_path = os.path.join(b_dir, f"{index}.dat")
                n_path = os.path.join(b_dir, f"{index}.name")
                if os.path.exists(d_path):
                    try:
                        with open(d_path, "rb") as f_d:
                            att_bytes = f_d.read()
                        if os.path.exists(n_path):
                            with open(n_path, "r", encoding="utf-8") as f_n:
                                att_name = f_n.read().strip()
                    except Exception as e:
                        print(f"Warning: Failed reading original attachment from batch disk: {e}")

            # 2. Fallback to original_file_base64
            if not att_bytes and original_file_base64:
                try:
                    att_bytes = base64.b64decode(original_file_base64)
                    att_name = original_filename or None
                except Exception as e:
                    print(f"Warning: Failed decoding original_file_base64: {e}")

            # 3. Final fallback to image_base64 (preview image)
            if not att_bytes and image_base64:
                try:
                    att_bytes = base64.b64decode(image_base64)
                    att_name = original_filename or "receipt.jpg"
                except Exception as e:
                    print(f"Warning: Failed decoding image_base64: {e}")

            final_name = build_attachment_filename(
                store_name=store_name,
                date_str=date,
                original_filename=att_name or original_filename,
                file_bytes=att_bytes,
            )
            return att_bytes, final_name

        # 1. Process current receipt (create transaction or skip)
        if action == "create" and submission_id and is_duplicate_submission(submission_id):
            print(
                f"Duplicate submission detected for ID {submission_id}. Skipping duplicate creation."
            )
        elif action == "create":
            attachment_bytes, final_attachment_name = resolve_attachment(current_index)

            parsed_splits = []
            if split_payload and split_payload.strip():
                try:
                    raw_parsed = json.loads(split_payload)
                    if isinstance(raw_parsed, list):
                        for sp in raw_parsed:
                            if isinstance(sp, dict):
                                try:
                                    sp_amt = float(sp.get("amount", 0.0) or 0.0)
                                except (ValueError, TypeError):
                                    sp_amt = 0.0
                                sp_type = (sp.get("split_type") or sp.get("type") or "withdrawal").strip().lower()
                                sp_acc = (sp.get("account") or "").strip()
                                sp_dest = (sp.get("destination_account") or sp.get("dest_account") or "").strip()
                                sp_desc = (sp.get("description") or "").strip()
                                sp_cat = (sp.get("category") or "").strip()
                                if sp_amt > 0:
                                    parsed_splits.append({
                                        "split_type": sp_type,
                                        "account": sp_acc,
                                        "destination_account": sp_dest,
                                        "description": sp_desc,
                                        "category": sp_cat,
                                        "amount": sp_amt,
                                        "payment_method": sp.get("payment_method", ""),
                                        "card_last_four": sp.get("card_last_four", ""),
                                    })
                except Exception as e:
                    print(f"Warning: Failed to parse split_payload: {e}")

            if not source_account and parsed_splits:
                for sp in parsed_splits:
                    if sp.get("account") and sp.get("split_type") != "transfer":
                        source_account = sp["account"]
                        break
                if not source_account and parsed_splits:
                    source_account = parsed_splits[0].get("account") or ""

            clean_category = (
                category.strip()
                if category and category.strip().lower() not in ("none", "null")
                else None
            )

            clean_budget = (
                budget.strip()
                if budget and budget.strip().lower() not in ("none", "null")
                else None
            )

            receipt_payload = {
                "date": date,
                "time": time,
                "amount": amount,
                "store_name": store_name,
                "description": description,
                "notes": notes,
                "category": clean_category or "",
                "budget": clean_budget or "",
                "source_account": source_account,
                "transaction_type": transaction_type,
                "destination_account": destination_account,
            }
            if len(parsed_splits) >= 2:
                receipt_payload["splits"] = parsed_splits

            # Create the transaction in Firefly III with the original file format
            result = await create_transaction_from_data(
                receipt_payload,
                source_account,
                image_bytes=attachment_bytes,
                filename=final_attachment_name,
            )

            if result and "Failed to create" in result:
                return templates.TemplateResponse(
                    "error.html",
                    {
                        "request": request,
                        "error_message": result,
                        "batch_id": batch_id,
                        "current_index": current_index,
                        "batch_total": batch_total,
                        "created_count": created_count,
                        "source_account": source_account,
                    },
                )
            if submission_id:
                record_submission(submission_id, result)
            created_count += 1
            if batch_id:
                bdir = os.path.join(tempfile.gettempdir(), "receipt_scanner", batch_id)
                remove_queued_file_for_batch_item(
                    bdir, current_index, getattr(get_settings(), "receipt_queue_dir", "")
                )
        elif action == "create_all":
            # 1. Create the current edited transaction first
            attachment_bytes, final_attachment_name = resolve_attachment(current_index)

            parsed_splits = []
            if split_payload and split_payload.strip():
                try:
                    raw_parsed = json.loads(split_payload)
                    if isinstance(raw_parsed, list):
                        for sp in raw_parsed:
                            if isinstance(sp, dict):
                                try:
                                    sp_amt = float(sp.get("amount", 0.0) or 0.0)
                                except (ValueError, TypeError):
                                    sp_amt = 0.0
                                sp_type = (sp.get("split_type") or sp.get("type") or "withdrawal").strip().lower()
                                sp_acc = (sp.get("account") or "").strip()
                                sp_dest = (sp.get("destination_account") or sp.get("dest_account") or "").strip()
                                sp_desc = (sp.get("description") or "").strip()
                                sp_cat = (sp.get("category") or "").strip()
                                if sp_amt > 0:
                                    parsed_splits.append({
                                        "split_type": sp_type,
                                        "account": sp_acc,
                                        "destination_account": sp_dest,
                                        "description": sp_desc,
                                        "category": sp_cat,
                                        "amount": sp_amt,
                                        "payment_method": sp.get("payment_method", ""),
                                        "card_last_four": sp.get("card_last_four", ""),
                                    })
                except Exception as e:
                    print(f"Warning: Failed to parse split_payload: {e}")

            if not source_account and parsed_splits:
                for sp in parsed_splits:
                    if sp.get("account") and sp.get("split_type") != "transfer":
                        source_account = sp["account"]
                        break
                if not source_account and parsed_splits:
                    source_account = parsed_splits[0].get("account") or ""

            clean_category = (
                category.strip()
                if category and category.strip().lower() not in ("none", "null")
                else None
            )

            clean_budget = (
                budget.strip()
                if budget and budget.strip().lower() not in ("none", "null")
                else None
            )

            receipt_payload = {
                "date": date,
                "time": time,
                "amount": amount,
                "store_name": store_name,
                "description": description,
                "notes": notes,
                "category": clean_category or "",
                "budget": clean_budget or "",
                "source_account": source_account,
                "transaction_type": transaction_type,
                "destination_account": destination_account,
            }
            if len(parsed_splits) >= 2:
                receipt_payload["splits"] = parsed_splits

            res0 = await create_transaction_from_data(
                receipt_payload,
                source_account,
                image_bytes=attachment_bytes,
                filename=final_attachment_name,
            )
            created_count += 1
            if submission_id:
                record_submission(submission_id, res0)
            if batch_id:
                bdir0 = os.path.join(tempfile.gettempdir(), "receipt_scanner", batch_id)
                remove_queued_file_for_batch_item(
                    bdir0, current_index, getattr(get_settings(), "receipt_queue_dir", "")
                )

            # 2. Process all remaining items in the batch
            if batch_id:
                batch_dir = os.path.join(tempfile.gettempdir(), "receipt_scanner", batch_id)
                batch_prompt = ""
                sp_p = os.path.join(batch_dir, "system_prompt.txt")
                if os.path.exists(sp_p):
                    try:
                        with open(sp_p, "r", encoding="utf-8") as f_sp:
                            batch_prompt = f_sp.read().strip()
                    except Exception:
                        pass

                for rem_idx in range(current_index + 1, batch_total):
                    json_p = os.path.join(batch_dir, f"{rem_idx}.json")
                    dat_p = os.path.join(batch_dir, f"{rem_idx}.dat")
                    item_data = None
                    item_bytes = None
                    item_fname = f"receipt_{rem_idx + 1}"

                    if os.path.exists(json_p):
                        try:
                            with open(json_p, "r", encoding="utf-8") as f_j:
                                item_data = json.load(f_j)
                        except Exception as e:
                            print(f"Error reading JSON for item {rem_idx + 1}: {e}")
                    elif os.path.exists(dat_p):
                        try:
                            with open(dat_p, "rb") as f_d:
                                item_bytes = f_d.read()
                            name_p = os.path.join(batch_dir, f"{rem_idx}.name")
                            if os.path.exists(name_p):
                                with open(name_p, "r", encoding="utf-8") as f_n:
                                    item_fname = f_n.read().strip() or item_fname
                            batch_ocr = None
                            ocr_flag = os.path.join(batch_dir, "use_ocr.txt")
                            if os.path.exists(ocr_flag):
                                try:
                                    with open(ocr_flag, "r") as f_ocr:
                                        batch_ocr = (f_ocr.read().strip() == "True")
                                except Exception:
                                    pass
                            item_data = await extract_receipt_data(
                                item_bytes,
                                filename=item_fname,
                                system_prompt=batch_prompt,
                                use_ocr=batch_ocr,
                            )
                        except Exception as e:
                            print(f"Error extracting data for item {rem_idx + 1}: {e}")

                    if item_data:
                        try:
                            item_acc = item_data.get("source_account") or source_account or "Cash wallet"
                            item_attachment_name = build_attachment_filename(
                                store_name=item_data.get("store_name", "tx"),
                                date_str=item_data.get("date", ""),
                                original_filename=item_fname,
                                file_bytes=item_bytes,
                            )
                            await create_transaction_from_data(
                                item_data,
                                item_acc,
                                image_bytes=item_bytes,
                                filename=item_attachment_name,
                            )
                            created_count += 1
                            remove_queued_file_for_batch_item(
                                batch_dir, rem_idx, getattr(get_settings(), "receipt_queue_dir", "")
                            )
                        except Exception as e:
                            print(f"Error creating transaction for item {rem_idx + 1}: {e}")

                shutil.rmtree(batch_dir, ignore_errors=True)

            return _render_upload_page(
                request,
                success_message=f"All {created_count} transactions created successfully!",
            )
        else:
            print(f"Skipped receipt {current_index + 1} of {batch_total}")
            if batch_id:
                bdir_skip = os.path.join(tempfile.gettempdir(), "receipt_scanner", batch_id)
                remove_queued_file_for_batch_item(
                    bdir_skip, current_index, getattr(get_settings(), "receipt_queue_dir", "")
                )

        # 2. Check if there are more receipts in the batch
        next_index = current_index + 1
        if batch_id and next_index < batch_total:
            batch_dir = os.path.join(tempfile.gettempdir(), "receipt_scanner", batch_id)
            next_json_path = os.path.join(batch_dir, f"{next_index}.json")
            next_file_path = os.path.join(batch_dir, f"{next_index}.dat")

            if os.path.exists(next_json_path):
                print(
                    f"Processing next batch item {next_index + 1} of {batch_total} from JSON..."
                )
                try:
                    with open(next_json_path, "r", encoding="utf-8") as f_in:
                        next_extracted_data = json.load(f_in)

                    asset_accounts = get_firefly_asset_accounts() or [source_account]
                    next_extracted_data = enrich_extracted_data_accounts(
                        next_extracted_data,
                        asset_accounts,
                        next_extracted_data.get("source_account") or source_account,
                    )
                    duplicates = check_duplicate_transactions(
                        next_extracted_data.get("date", ""),
                        next_extracted_data.get("amount", 0.0),
                        next_extracted_data.get("store_name", ""),
                    )
                    next_submission_id = str(uuid.uuid4())

                    return templates.TemplateResponse(
                        "review.html",
                        {
                            "request": request,
                            "extracted_data": next_extracted_data,
                            "batch_id": batch_id,
                            "current_index": next_index,
                            "batch_total": batch_total,
                            "created_count": created_count,
                            "asset_accounts": asset_accounts,
                            "duplicates": duplicates,
                            "submission_id": next_submission_id,
                        },
                    )
                except Exception as e:
                    print(f"Error loading JSON data for item {next_index + 1}: {e}")
                    return templates.TemplateResponse(
                        "error.html",
                        {
                            "request": request,
                            "error_message": f"Error loading transaction {next_index + 1} of {batch_total}: {str(e)}",
                            "batch_id": batch_id,
                            "current_index": next_index,
                            "batch_total": batch_total,
                            "created_count": created_count,
                            "source_account": source_account,
                        },
                    )
            elif os.path.exists(next_file_path):
                print(
                    f"Processing next batch receipt {next_index + 1} of {batch_total}..."
                )
                try:
                    with open(next_file_path, "rb") as f_in:
                        next_bytes = f_in.read()

                    next_filename = None
                    name_path = os.path.join(batch_dir, f"{next_index}.name")
                    if os.path.exists(name_path):
                        with open(name_path, "r") as f_name:
                            next_filename = f_name.read().strip() or None

                    batch_prompt = ""
                    sp_p = os.path.join(batch_dir, "system_prompt.txt")
                    if os.path.exists(sp_p):
                        try:
                            with open(sp_p, "r", encoding="utf-8") as f_sp:
                                batch_prompt = f_sp.read().strip()
                        except Exception:
                            pass

                    batch_ocr = None
                    ocr_flag = os.path.join(batch_dir, "use_ocr.txt")
                    if os.path.exists(ocr_flag):
                        try:
                            with open(ocr_flag, "r") as f_ocr:
                                batch_ocr = (f_ocr.read().strip() == "True")
                        except Exception:
                            pass

                    next_extracted_data = await extract_receipt_data(
                        next_bytes,
                        filename=next_filename or f"receipt_{next_index + 1}.jpg",
                        system_prompt=batch_prompt,
                        use_ocr=batch_ocr,
                    )
                    asset_accounts = get_firefly_asset_accounts() or [source_account]
                    next_extracted_data = enrich_extracted_data_accounts(
                        next_extracted_data, asset_accounts, source_account
                    )

                    duplicates = check_duplicate_transactions(
                        next_extracted_data.get("date", ""),
                        next_extracted_data.get("amount", 0.0),
                        next_extracted_data.get("store_name", ""),
                    )

                    next_submission_id = str(uuid.uuid4())

                    return templates.TemplateResponse(
                        "review.html",
                        {
                            "request": request,
                            "extracted_data": next_extracted_data,
                            "batch_id": batch_id,
                            "current_index": next_index,
                            "batch_total": batch_total,
                            "created_count": created_count,
                            "asset_accounts": asset_accounts,
                            "duplicates": duplicates,
                            "submission_id": next_submission_id,
                        },
                    )
                except Exception as e:
                    print(
                        f"Error extracting data for receipt {next_index + 1}: {e}"
                    )
                    return templates.TemplateResponse(
                        "error.html",
                        {
                            "request": request,
                            "error_message": f"Error parsing receipt {next_index + 1} of {batch_total}: {str(e)}",
                            "batch_id": batch_id,
                            "current_index": next_index,
                            "batch_total": batch_total,
                            "created_count": created_count,
                            "source_account": source_account,
                        },
                    )

        # 3. All receipts in the batch have been processed: clean up
        if batch_id:
            batch_dir = os.path.join(tempfile.gettempdir(), "receipt_scanner", batch_id)
            shutil.rmtree(batch_dir, ignore_errors=True)

        if created_count > 1:
            success_msg = f"All {created_count} transactions created successfully!"
        elif created_count == 1:
            success_msg = "Transaction created successfully!"
        else:
            success_msg = "Batch processing finished (no transactions were created)."

        return _render_upload_page(request, success_message=success_msg)
    except Exception as e:
        return templates.TemplateResponse(
            "error.html",
            {
                "request": request,
                "error_message": str(e),
                "batch_id": batch_id,
                "current_index": current_index,
                "batch_total": batch_total,
                "created_count": created_count,
                "source_account": source_account,
            },
        )


@app.get("/api/check-duplicate")
async def api_check_duplicate(date: str = "", amount: float = 0.0, store_name: str = ""):
    """Check Firefly III for potential duplicate transactions."""
    if not date or amount <= 0:
        return {"duplicates": [], "count": 0}
    try:
        duplicates = check_duplicate_transactions(date, amount, store_name)
        return {"duplicates": duplicates, "count": len(duplicates)}
    except Exception as e:
        print(f"Error in api_check_duplicate: {e}")
        return {"duplicates": [], "count": 0}

