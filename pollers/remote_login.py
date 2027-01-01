"""
Interactive headless Chromium remote login manager for `receipt-pollers`.

Allows signing into Lidl Plus, dm, Action, and OBI directly inside the server's
persistent Chromium profiles from the web UI Connections tab — no browser extension
and no VNC/extra Docker packages required.

Playwright's sync API is single-threaded, so one dedicated background thread owns
the active browser context, processes queued mouse/keyboard actions, captures JPEG
frames, and auto-detects login completion (saving the native persistent profile
or capturing Lidl's `com.lidlplus.app://callback?code=...` OAuth redirect).
"""

import json
import os
import queue
import re
import shutil
import threading
import time
from typing import Any
from urllib.parse import urlparse

from .browser_session import (
    CHROMIUM_ARGS,
    DEFAULT_UA,
    _BROWSER_LOCK,
    _clean_stale_singleton_locks,
    _export_context_to_state,
    find_chromium_executable,
)

VIEWPORT_WIDTH = 1024
VIEWPORT_HEIGHT = 700
IDLE_TIMEOUT_SECONDS = 300.0

STORE_LOGIN_META: dict[str, dict[str, Any]] = {
    "dm": {
        "start_url": "https://account.dm.at/purchases",
        "state_file": "dm_state.json",
        "landing_urls": {"https://account.dm.at", "https://www.dm.at"},
    },
    "action": {
        "start_url": "https://www.action.com/de-at/mein-action/",
        "state_file": "action_state.json",
        "landing_urls": {"https://www.action.com", "https://www.action.com/de-at"},
    },
    "obi": {
        "start_url": "https://www.obi.at/heyobi/customer-center/orders/store",
        "state_file": "obi_state.json",
        "landing_urls": {
            "https://www.obi.at",
            "https://www.obi.at/heyobi",
            "https://www.obi.at/heyobi/customer-center",
        },
    },
    "lidl": {
        "start_url": "",
        "state_file": "",
        "landing_urls": set(),
    },
}


def _probe_store_ready(page: Any, source: str) -> bool:
    """Return True if the store page is authenticated and its receipt API responds OK."""
    url = page.url or ""
    p = urlparse(url)
    if p.scheme != "https":
        return False

    try:
        if source == "dm":
            if p.hostname != "account.dm.at" or not re.match(r"^/purchases/?$", p.path):
                return False
            ok = page.evaluate(
                """
                async () => {
                  if (!(window.DmAuthenticationApi && window.DmAuthenticationApi.authFetch)) return false;
                  const r = await window.DmAuthenticationApi.authFetch(
                    'https://purchasehistory-prod.services.dmtech.com/v1/purchasehistory?size=1',
                    { headers: { Src: 'web' } }
                  );
                  return Boolean(r && r.ok);
                }
                """
            )
            return bool(ok)

        if source == "action":
            if p.hostname != "www.action.com" or not re.match(r"^/de-at/mein-action(?:/|$)", p.path):
                return False
            ok = page.evaluate(
                """
                async () => {
                  const r = await fetch('/api/graphql', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: {
                      'Content-Type': 'application/json',
                      'Accept-Language': 'de-AT',
                      'apollographql-client-name': 'web',
                      'x-apollo-operation-name': 'ReceiptList'
                    },
                    body: JSON.stringify({
                      operationName: 'ReceiptList',
                      query: 'query ReceiptList($limit:Int){receiptList(limit:$limit){receipts{id}}}',
                      variables: { limit: 1 },
                      extensions: { headers: { 'Accept-Language': 'de-AT' } }
                    })
                  });
                  if (!r.ok) return false;
                  const data = await r.json();
                  return Boolean(data && data.data && data.data.receiptList && Array.isArray(data.data.receiptList.receipts));
                }
                """
            )
            return bool(ok)

        if source == "obi":
            if p.hostname != "www.obi.at" or not re.match(r"^/heyobi/customer-center/orders/store/?$", p.path):
                return False
            ok = page.evaluate(
                """
                async () => {
                  const t = 'application/vnd.obi.bff.receipts.purchases.v1+json';
                  const r = await fetch('/api/heyobi/v1/bffs/receipts/purchases', {
                    credentials: 'same-origin',
                    headers: { Accept: t, 'Content-Type': t, 'X-Obi-Locale': 'de-AT' }
                  });
                  return Boolean(r && r.ok);
                }
                """
            )
            return bool(ok)
    except Exception:
        return False

    return False


class RemoteLoginManager:
    """Manages a single active interactive Playwright login session at a time."""

    def __init__(self, sessions_dir: str):
        self.sessions_dir = sessions_dir
        self._state_lock = threading.Lock()
        self._action_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._latest_frame: bytes | None = None
        self._last_activity = 0.0
        self._status: dict[str, Any] = {
            "active": False,
            "source": "",
            "state": "idle",  # idle | starting | ready | done | error
            "message": "",
            "url": "",
            "done": False,
            "callback_url": "",
            "error": "",
            "width": VIEWPORT_WIDTH,
            "height": VIEWPORT_HEIGHT,
        }

    def get_status(self) -> dict[str, Any]:
        with self._state_lock:
            return dict(self._status)

    def get_frame(self) -> bytes | None:
        with self._state_lock:
            return self._latest_frame

    def _set_status(self, **kwargs: Any) -> None:
        with self._state_lock:
            self._status.update(kwargs)

    def stop(self) -> dict[str, Any]:
        self._stop_event.set()
        self._action_queue.put({"type": "stop"})
        t = self._thread
        if t and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=8.0)
        with self._state_lock:
            self._latest_frame = None
            if self._status.get("state") not in ("done",):
                self._status.update(
                    {
                        "active": False,
                        "state": "idle",
                        "message": "Login session closed.",
                    }
                )
            return dict(self._status)

    def start(self, source: str, auth_url: str = "") -> dict[str, Any]:
        src = (source or "").strip().lower()
        if src not in STORE_LOGIN_META:
            raise ValueError(f"Unsupported remote login source: {source}")
        if src == "lidl" and not (auth_url or "").strip():
            raise ValueError("Lidl remote login requires auth_url.")

        # Stop any previous session cleanly before starting a new one
        self.stop()
        while not self._action_queue.empty():
            try:
                self._action_queue.get_nowait()
            except queue.Empty:
                break

        self._stop_event.clear()
        self._last_activity = time.monotonic()
        with self._state_lock:
            self._latest_frame = None
            self._status = {
                "active": True,
                "source": src,
                "state": "starting",
                "message": f"Starting server browser for {src}...",
                "url": auth_url or STORE_LOGIN_META[src]["start_url"],
                "done": False,
                "callback_url": "",
                "error": "",
                "width": VIEWPORT_WIDTH,
                "height": VIEWPORT_HEIGHT,
            }

        self._thread = threading.Thread(
            target=self._run_session,
            args=(src, auth_url.strip()),
            daemon=True,
        )
        self._thread.start()
        return self.get_status()

    def enqueue_action(self, action: dict[str, Any]) -> dict[str, Any]:
        self._last_activity = time.monotonic()
        if not self.get_status().get("active"):
            return {"ok": False, "error": "No active login session."}
        self._action_queue.put(action)
        return {"ok": True}

    def _run_session(self, source: str, auth_url: str) -> None:
        exe_path = find_chromium_executable()
        if not exe_path:
            self._set_status(
                active=False,
                state="error",
                error="Chromium is not installed in receipt-pollers.",
                message="Chromium is not installed in receipt-pollers.",
            )
            return

        meta = STORE_LOGIN_META[source]
        start_url = auth_url if source == "lidl" else meta["start_url"]
        state_file = meta["state_file"]
        session_path = os.path.join(self.sessions_dir, state_file) if state_file else ""
        profile_dir = (
            os.path.join(self.sessions_dir, "browser_profiles", source)
            if source != "lidl"
            else os.path.join(self.sessions_dir, "browser_profiles", "_lidl_tmp")
        )
        stamp_path = os.path.join(profile_dir, ".seed_stamp")

        if not _BROWSER_LOCK.acquire(timeout=15.0):
            self._set_status(
                active=False,
                state="error",
                error="Another poll or login is currently using the browser. Try again in a few seconds.",
                message="Browser busy; try again shortly.",
            )
            return

        try:
            from playwright.sync_api import sync_playwright

            if source == "lidl" and os.path.isdir(profile_dir):
                shutil.rmtree(profile_dir, ignore_errors=True)
            os.makedirs(profile_dir, exist_ok=True)
            _clean_stale_singleton_locks(profile_dir)

            lidl_callback_holder: dict[str, str] = {"url": ""}

            with sync_playwright() as p:
                context = p.chromium.launch_persistent_context(
                    user_data_dir=profile_dir,
                    executable_path=exe_path,
                    headless=True,
                    args=CHROMIUM_ARGS,
                    user_agent=DEFAULT_UA,
                    locale="de-AT",
                    timezone_id="Europe/Vienna",
                    viewport={"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT},
                )
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    page.set_default_timeout(20000)

                    if source == "lidl":
                        def _capture_lidl(candidate: str) -> None:
                            if (
                                candidate
                                and candidate.startswith("com.lidlplus.app://callback")
                                and "code=" in candidate
                                and not lidl_callback_holder["url"]
                            ):
                                lidl_callback_holder["url"] = candidate

                        def _on_request(req: Any) -> None:
                            _capture_lidl(req.url)

                        def _on_response(resp: Any) -> None:
                            try:
                                loc = resp.headers.get("location") or resp.headers.get("Location") or ""
                                _capture_lidl(loc)
                            except Exception:
                                pass

                        def _on_req_failed(req: Any) -> None:
                            _capture_lidl(req.url)

                        page.on("request", _on_request)
                        page.on("response", _on_response)
                        page.on("requestfailed", _on_req_failed)
                        try:
                            context.route(
                                "com.lidlplus.app://**",
                                lambda route: (_capture_lidl(route.request.url), route.abort()),
                            )
                        except Exception:
                            pass

                    self._set_status(
                        state="ready",
                        message=f"Loading {source} sign-in page...",
                        url=start_url,
                    )
                    try:
                        page.goto(start_url, wait_until="domcontentloaded", timeout=30000)
                    except Exception as e:
                        # Lidl may redirect immediately to com.lidlplus.app:// if already signed in
                        if not lidl_callback_holder["url"]:
                            print(f"[remote-login:{source}] initial goto note: {e}")

                    self._set_status(
                        state="ready",
                        message="Sign in below — this window will close automatically once connected.",
                        url=page.url or start_url,
                    )

                    last_probe = 0.0
                    last_frame_at = 0.0
                    redirected_from_landing = False

                    while not self._stop_event.is_set():
                        if time.monotonic() - self._last_activity > IDLE_TIMEOUT_SECONDS:
                            self._set_status(
                                active=False,
                                state="error",
                                error="Login session timed out after 5 minutes of inactivity.",
                                message="Timed out after 5 minutes of inactivity.",
                            )
                            break

                        # 1. Process all pending user actions
                        had_action = False
                        while True:
                            try:
                                act = self._action_queue.get_nowait()
                            except queue.Empty:
                                break
                            atype = str(act.get("type") or "").lower()
                            if atype == "stop":
                                self._stop_event.set()
                                break
                            had_action = True
                            try:
                                if atype == "click":
                                    x = max(0.0, min(float(act.get("x", 0)), float(VIEWPORT_WIDTH)))
                                    y = max(0.0, min(float(act.get("y", 0)), float(VIEWPORT_HEIGHT)))
                                    page.mouse.click(x, y)
                                elif atype == "dblclick":
                                    x = max(0.0, min(float(act.get("x", 0)), float(VIEWPORT_WIDTH)))
                                    y = max(0.0, min(float(act.get("y", 0)), float(VIEWPORT_HEIGHT)))
                                    page.mouse.dblclick(x, y)
                                elif atype == "type":
                                    txt = str(act.get("text") or "")
                                    if txt:
                                        page.keyboard.insert_text(txt)
                                elif atype == "key":
                                    k = str(act.get("key") or "").strip()
                                    if k:
                                        page.keyboard.press(k)
                                elif atype == "scroll":
                                    dy = float(act.get("delta_y", 300))
                                    page.mouse.wheel(0, dy)
                                elif atype == "reload":
                                    page.reload(wait_until="domcontentloaded", timeout=20000)
                                elif atype == "back":
                                    page.go_back(wait_until="domcontentloaded", timeout=15000)
                            except Exception as e:
                                print(f"[remote-login:{source}] action {atype} note: {e}")

                        if self._stop_event.is_set():
                            break

                        # 2. Check Lidl callback capture
                        if source == "lidl":
                            cb = lidl_callback_holder["url"]
                            if not cb and (page.url or "").startswith("com.lidlplus.app://callback"):
                                cb = page.url
                            if cb:
                                self._set_status(
                                    active=False,
                                    state="done",
                                    done=True,
                                    callback_url=cb,
                                    message="Lidl Plus authorization code captured! Finishing sign-in...",
                                )
                                break

                        # 3. Check store login completion every ~1.2s
                        now = time.monotonic()
                        if source != "lidl" and (now - last_probe) >= 1.2:
                            last_probe = now
                            cur_url = (page.url or "").split("#")[0].split("?")[0].rstrip("/")
                            if cur_url in meta["landing_urls"] and not redirected_from_landing:
                                redirected_from_landing = True
                                try:
                                    page.goto(start_url, wait_until="domcontentloaded", timeout=20000)
                                except Exception:
                                    pass
                            elif _probe_store_ready(page, source):
                                _export_context_to_state(context, session_path, stamp_path)
                                self._mark_health_ok(source)
                                self._set_status(
                                    active=False,
                                    state="done",
                                    done=True,
                                    url=page.url or start_url,
                                    message=f"Connected {source} in persistent server browser!",
                                )
                                break

                        # 4. Capture JPEG frame (~4 FPS or immediately after an input event)
                        if had_action or (now - last_frame_at) >= 0.25:
                            if had_action:
                                page.wait_for_timeout(120)
                            try:
                                jpeg = page.screenshot(type="jpeg", quality=68)
                                with self._state_lock:
                                    self._latest_frame = jpeg
                                    self._status["url"] = page.url or self._status.get("url", "")
                                last_frame_at = time.monotonic()
                            except Exception:
                                pass

                        page.wait_for_timeout(100)
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
                    if source == "lidl" and os.path.isdir(profile_dir):
                        shutil.rmtree(profile_dir, ignore_errors=True)
        except Exception as e:
            self._set_status(
                active=False,
                state="error",
                error=str(e)[:250],
                message=f"Browser login error: {str(e)[:200]}",
            )
        finally:
            _BROWSER_LOCK.release()

    def _mark_health_ok(self, source: str) -> None:
        from datetime import datetime, timezone

        path = os.path.join(self.sessions_dir, ".connection_health.json")
        health: dict[str, Any] = {}
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        health = loaded
            except Exception:
                pass
        health[source] = {
            "state": "ok",
            "message": f"{source} signed in via persistent server browser",
            "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        }
        try:
            os.makedirs(self.sessions_dir, exist_ok=True)
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(health, f, indent=2)
            os.replace(tmp, path)
        except Exception:
            pass
