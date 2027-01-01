"""
Persistent headless Chromium session manager for browser-backed store pollers
(dm Austria, Action Austria, OBI Austria).

Uses Debian's system Chromium (`/usr/bin/chromium`) via `playwright-core` with a
dedicated persistent user-data profile per store under `<sessions_dir>/browser_profiles/<source>/`,
matching how Slip (`automatic-invoice`) keeps WebView sessions alive across polls:
  - Each visit lets the store's own JS (`DmAuthenticationApi`, Gigya on Action, heyOBI)
    silently renew short-lived access tokens using long-lived SSO cookies.
  - When a fresh `<source>_state.json` is uploaded from the Connections tab / browser
    extension, the profile is automatically re-seeded with all cookies (including
    expiration dates & SameSite attributes) and localStorage entries.
  - A process-wide lock ensures only one Chromium instance runs at a time to keep
    RAM usage low on small servers.
"""

from contextlib import contextmanager
import hashlib
import json
import os
import shutil
import threading
import time
from typing import Any, Callable, Iterator
from urllib.parse import urlparse

from .common import AuthExpiredError, load_session_state

_BROWSER_LOCK = threading.Lock()

DEFAULT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

CHROMIUM_ARGS = [
    "--no-sandbox",
    "--disable-dev-shm-usage",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-sync",
    "--metrics-recording-only",
    "--no-first-run",
    "--mute-audio",
    "--disable-blink-features=AutomationControlled",
]


def find_chromium_executable() -> str | None:
    """Locate system Chromium binary (avoids downloading Playwright's bundled browser)."""
    candidates = [
        os.environ.get("CHROMIUM_EXECUTABLE_PATH", "").strip(),
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def has_browser_runtime() -> bool:
    """Return True if playwright-core and a Chromium executable are available."""
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return False
    return find_chromium_executable() is not None


def _normalize_same_site(raw: Any) -> str:
    val = str(raw or "").strip().lower()
    if val in ("none", "no_restriction"):
        return "None"
    if val == "strict":
        return "Strict"
    return "Lax"


def normalize_playwright_cookie(raw: dict[str, Any]) -> dict[str, Any] | None:
    """Convert a Chrome extension / Playwright storage_state cookie into Playwright add_cookies shape."""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    domain = str(raw.get("domain") or "").strip()
    if not name or not domain:
        return None

    same_site = _normalize_same_site(raw.get("sameSite"))
    secure = bool(raw.get("secure", False))
    # Chromium rejects SameSite=None cookies unless Secure=True
    if same_site == "None":
        secure = True

    cookie: dict[str, Any] = {
        "name": name,
        "value": str(raw.get("value") or ""),
        "domain": domain,
        "path": str(raw.get("path") or "/") or "/",
        "secure": secure,
        "httpOnly": bool(raw.get("httpOnly", False)),
        "sameSite": same_site,
    }

    raw_exp = raw.get("expires")
    if raw_exp is None:
        raw_exp = raw.get("expirationDate")
    if isinstance(raw_exp, (int, float)) and raw_exp > 0:
        cookie["expires"] = float(raw_exp)

    return cookie


def _file_stamp(path: str) -> str:
    """Compute a content-based fingerprint for detecting newly uploaded session JSON files."""
    if not os.path.isfile(path):
        return ""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def _profile_dir_for(session_path: str, source: str) -> str:
    sessions_dir = os.path.dirname(os.path.abspath(session_path))
    return os.path.join(sessions_dir, "browser_profiles", source)


def _export_context_to_state(context: Any, session_path: str, stamp_path: str) -> None:
    """
    Persist Chromium's refreshed cookies back into `<source>_state.json` AND update
    `.seed_stamp` so our own export does not trigger a profile wipe on the next run.
    """
    try:
        cookies = context.cookies()
        state = load_session_state(session_path) if os.path.isfile(session_path) else {}
        if cookies:
            state["cookies"] = cookies
        tmp = session_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, session_path)
        new_stamp = _file_stamp(session_path)
        with open(stamp_path, "w", encoding="utf-8") as f:
            f.write(new_stamp)
    except Exception:
        pass


def _seed_local_storage(context: Any, state: dict[str, Any]) -> None:
    """Seed localStorage entries from uploaded session state via init script per origin."""
    origin_map: dict[str, list[dict[str, str]]] = {}
    for origin_entry in state.get("origins") or []:
        if not isinstance(origin_entry, dict):
            continue
        origin = str(origin_entry.get("origin") or "").strip().rstrip("/")
        entries = origin_entry.get("localStorage") or []
        if origin and isinstance(entries, list) and entries:
            origin_map[origin] = [
                {"name": str(e["name"]), "value": str(e.get("value") or "")}
                for e in entries
                if isinstance(e, dict) and e.get("name")
            ]
    if not origin_map:
        return

    payload_json = json.dumps(origin_map)
    context.add_init_script(
        f"""
        (() => {{
          try {{
            const map = {payload_json};
            const items = map[window.location.origin];
            if (!items) return;
            for (const item of items) {{
              if (window.localStorage.getItem(item.name) === null) {{
                window.localStorage.setItem(item.name, item.value);
              }}
            }}
          }} catch (_) {{}}
        }})();
        """
    )


def _clean_stale_singleton_locks(profile_dir: str) -> None:
    """Remove leftover Chromium Singleton* lock files after an unclean container stop."""
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = os.path.join(profile_dir, name)
        try:
            if os.path.lexists(p):
                os.unlink(p)
        except OSError:
            pass


def _restore_session_cookies(context: Any, session_path: str) -> None:
    """
    Chromium discards session-only cookies (`expires <= 0`) whenever `context.close()` exits.
    Re-inject any session-only cookies saved from the previous run if Chromium dropped them,
    without overwriting persistent cookies that Chromium already kept on disk.
    """
    if not os.path.isfile(session_path):
        return
    try:
        state = load_session_state(session_path)
        existing_keys = {
            (str(c.get("name") or ""), str(c.get("domain") or "").lstrip(".").lower(), str(c.get("path") or "/"))
            for c in (context.cookies() or [])
        }
        to_restore: list[dict[str, Any]] = []
        for raw in state.get("cookies") or []:
            if not isinstance(raw, dict):
                continue
            raw_exp = raw.get("expires")
            if raw_exp is None:
                raw_exp = raw.get("expirationDate")
            is_session_cookie = not isinstance(raw_exp, (int, float)) or raw_exp <= 0
            if not is_session_cookie:
                continue
            norm = normalize_playwright_cookie(raw)
            if not norm:
                continue
            key = (norm["name"], norm["domain"].lstrip(".").lower(), norm["path"])
            if key not in existing_keys:
                to_restore.append(norm)
        if to_restore:
            try:
                context.add_cookies(to_restore)
            except Exception:
                for ck in to_restore:
                    try:
                        context.add_cookies([ck])
                    except Exception:
                        pass
    except Exception:
        pass


@contextmanager
def open_store_page(
    source: str,
    session_path: str,
    start_url: str,
    is_ready_url: Callable[[str], bool],
    landing_urls: tuple[str, ...] = (),
    settle_timeout_sec: float = 25.0,
) -> Iterator[Any]:
    """
    Launch (or reuse) a persistent Chromium profile for `source`, navigate to `start_url`,
    allow automatic SSO redirects & JS token renewal to finish, and yield the Playwright `Page`.

    Raises `AuthExpiredError` if the store redirects to a sign-in page and never reaches
    a URL accepted by `is_ready_url`.
    """
    from playwright.sync_api import sync_playwright

    exe_path = find_chromium_executable()
    if not exe_path:
        raise RuntimeError("Chromium executable not found; install chromium in receipt-pollers.")

    profile_dir = _profile_dir_for(session_path, source)
    stamp_path = os.path.join(profile_dir, ".seed_stamp")
    has_state_file = os.path.isfile(session_path)
    has_profile = os.path.isdir(profile_dir) and os.path.isfile(stamp_path)

    if not has_state_file and not has_profile:
        raise AuthExpiredError(f"{source} session not connected yet.")

    with _BROWSER_LOCK:
        current_stamp = _file_stamp(session_path) if has_state_file else ""
        saved_stamp = ""
        if os.path.isfile(stamp_path):
            try:
                with open(stamp_path, "r", encoding="utf-8") as f:
                    saved_stamp = f.read().strip()
            except OSError:
                saved_stamp = ""

        needs_reseed = bool(current_stamp and current_stamp != saved_stamp)
        seed_state: dict[str, Any] = {}
        if needs_reseed:
            seed_state = load_session_state(session_path)
            if os.path.isdir(profile_dir):
                shutil.rmtree(profile_dir, ignore_errors=True)
            os.makedirs(profile_dir, exist_ok=True)
        else:
            os.makedirs(profile_dir, exist_ok=True)
            _clean_stale_singleton_locks(profile_dir)

        with sync_playwright() as p:
            context = p.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                executable_path=exe_path,
                headless=True,
                args=CHROMIUM_ARGS,
                user_agent=DEFAULT_UA,
                locale="de-AT",
                timezone_id="Europe/Vienna",
                viewport={"width": 1280, "height": 800},
            )
            try:
                if needs_reseed:
                    raw_cookies = seed_state.get("cookies") or []
                    valid_cookies = [
                        c for c in (normalize_playwright_cookie(rc) for rc in raw_cookies) if c is not None
                    ]
                    if valid_cookies:
                        # Add cookies individually on fallback so one malformed cookie never blocks the rest
                        try:
                            context.add_cookies(valid_cookies)
                        except Exception:
                            for ck in valid_cookies:
                                try:
                                    context.add_cookies([ck])
                                except Exception:
                                    pass
                    _seed_local_storage(context, seed_state)
                    with open(stamp_path, "w", encoding="utf-8") as f:
                        f.write(current_stamp)
                else:
                    _restore_session_cookies(context, session_path)

                page = context.pages[0] if context.pages else context.new_page()
                page.set_default_timeout(25000)

                # Block heavy media/fonts to save RAM and speed up page loads
                def _abort_heavy(route: Any) -> None:
                    if route.request.resource_type in ("image", "media", "font"):
                        route.abort()
                    else:
                        route.continue_()

                page.route("**/*", _abort_heavy)

                page.goto(start_url, wait_until="domcontentloaded", timeout=30000)

                deadline = time.monotonic() + settle_timeout_sec
                redirected_from_landing = False
                norm_landings = {u.rstrip("/") for u in landing_urls}

                while time.monotonic() < deadline:
                    cur = (page.url or "").split("#")[0].split("?")[0].rstrip("/")
                    if is_ready_url(page.url or ""):
                        # Give SPA auth helpers a brief moment to settle
                        page.wait_for_timeout(800)
                        if is_ready_url(page.url or ""):
                            break
                    elif cur in norm_landings and not redirected_from_landing:
                        # Store completed SSO and landed on home page; navigate once to receipt history
                        redirected_from_landing = True
                        page.goto(start_url, wait_until="domcontentloaded", timeout=25000)
                    page.wait_for_timeout(400)

                if not is_ready_url(page.url or ""):
                    host = urlparse(page.url or "").hostname or page.url
                    raise AuthExpiredError(
                        f"{source} redirected to sign-in ({host}); reconnect {source} in Connections tab."
                    )

                yield page
            finally:
                _export_context_to_state(context, session_path, stamp_path)
                try:
                    context.close()
                except Exception:
                    pass
