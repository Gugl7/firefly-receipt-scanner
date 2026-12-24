#!/usr/bin/env python3
"""OAuth2 PKCE helper to obtain a Lidl Plus AT refresh token.

Supports two modes:
1. `--playwright`: Launches a visible Chromium/Chrome window via Playwright,
   lets you sign in and enter 2FA normally, and automatically intercepts the
   `com.lidlplus.app://callback?code=...` redirect from network traffic (no
   DevTools or manual copy-pasting required).
2. Default (zero-dependency): Opens the login URL in your regular desktop
   browser and prompts you to paste the `com.lidlplus.app://callback?code=...`
   URL from DevTools Console or Network tab.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import secrets
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any

AUTH_API = "https://accounts.lidl.com"
CLIENT_ID = "LidlPlusNativeClient"
REDIRECT_URI = "com.lidlplus.app://callback"
SCOPE = "openid profile offline_access lpprofile lpapis"


def generate_pkce_pair() -> tuple[str, str]:
    """Generate an RFC 7636 PKCE (code_verifier, S256 code_challenge) pair."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def discover_endpoints(auth_api: str = AUTH_API, timeout: float = 10.0) -> tuple[str, str]:
    """Fetch authorization and token endpoints from Lidl's OIDC discovery document."""
    well_known = f"{auth_api.rstrip('/')}/.well-known/openid-configuration"
    try:
        req = urllib.request.Request(well_known, headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return (
            data.get("authorization_endpoint", f"{auth_api}/connect/authorize"),
            data.get("token_endpoint", f"{auth_api}/connect/token"),
        )
    except Exception:
        return (f"{auth_api}/connect/authorize", f"{auth_api}/connect/token")


def build_authorize_url(
    authorization_endpoint: str,
    code_challenge: str,
    country: str = "AT",
    language: str = "de",
) -> str:
    country_upper = country.strip().upper()
    language_lower = language.strip().lower()
    params = {
        "client_id": CLIENT_ID,
        "response_type": "code",
        "scope": SCOPE,
        "redirect_uri": REDIRECT_URI,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
        "Country": country_upper,
        "language": f"{language_lower}-{country_upper}",
    }
    return f"{authorization_endpoint}?{urllib.parse.urlencode(params)}"


def extract_authorization_code(user_input: str) -> str:
    """Extract the OAuth `code` from a full callback URL, console log line, or raw code string."""
    text = user_input.strip().strip("'\"")
    if not text:
        raise ValueError("Empty input; expected callback URL or authorization code.")

    # Handle pasted browser console line like: Failed to launch 'com.lidlplus.app://callback?code=...'
    if REDIRECT_URI in text:
        start = text.index(REDIRECT_URI)
        text = text[start:].split()[0].strip("'\"")

    if "://" in text or "code=" in text:
        parsed = urllib.parse.urlparse(text)
        query = parsed.query if parsed.query else text
        params = urllib.parse.parse_qs(query)
        codes = params.get("code")
        if codes and codes[0].strip():
            return codes[0].strip()
        raise ValueError("Could not find 'code=' query parameter in the pasted URL.")

    return text


def _try_extract_code_from_candidate(value: str | None) -> str | None:
    if not value or REDIRECT_URI not in value or "code=" not in value:
        return None
    try:
        return extract_authorization_code(value)
    except ValueError:
        return None


def capture_code_with_playwright(
    login_url: str,
    timeout_seconds: int = 300,
) -> str:
    """Open a visible Playwright browser and automatically intercept the OAuth callback code."""
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed in this Python environment. "
            "Install it with `pip install playwright` (or run from lidl-poller/.venv) "
            "or run without --playwright for zero-dependency browser mode."
        ) from exc

    captured: dict[str, str | None] = {"code": None}

    def _record_if_present(candidate: str | None) -> None:
        if captured["code"] is not None:
            return
        code = _try_extract_code_from_candidate(candidate)
        if code:
            captured["code"] = code

    with sync_playwright() as p:
        # Prefer Playwright's Chromium; fall back to system Google Chrome if bundled Chromium isn't installed
        try:
            browser = p.chromium.launch(headless=False)
        except Exception:
            browser = p.chromium.launch(headless=False, channel="chrome")

        try:
            context = browser.new_context(
                viewport={"width": 430, "height": 860},
            )
            page = context.new_page()

            def _on_response(response: Any) -> None:
                headers = getattr(response, "headers", None) or {}
                location = headers.get("location") or headers.get("Location")
                _record_if_present(location)
                _record_if_present(getattr(response, "url", None))

            def _on_request(request: Any) -> None:
                _record_if_present(getattr(request, "url", None))

            def _on_console(msg: Any) -> None:
                text = getattr(msg, "text", None)
                if callable(text):
                    text = text()
                _record_if_present(text)

            page.on("response", _on_response)
            page.on("request", _on_request)
            page.on("requestfailed", _on_request)
            page.on("console", _on_console)

            # Also attach raw CDP Network listeners so custom-scheme 302 redirects are always seen
            try:
                cdp = context.new_cdp_session(page)
                cdp.send("Network.enable")

                def _on_cdp_request(params: dict[str, Any]) -> None:
                    req = params.get("request") or {}
                    _record_if_present(req.get("url"))
                    redir = params.get("redirectResponse") or {}
                    redir_headers = redir.get("headers") or {}
                    for key, val in redir_headers.items():
                        if key.lower() == "location":
                            _record_if_present(str(val))

                def _on_cdp_extra(params: dict[str, Any]) -> None:
                    hdrs = params.get("headers") or {}
                    for key, val in hdrs.items():
                        if key.lower() == "location":
                            _record_if_present(str(val))

                cdp.on("Network.requestWillBeSent", _on_cdp_request)
                cdp.on("Network.responseReceivedExtraInfo", _on_cdp_extra)
            except Exception:
                pass

            print("\n=== Lidl Plus Refresh Token Helper (Playwright Auto-Capture) ===\n")
            print("A browser window has opened. Sign in to Lidl Plus and enter your 2FA code.")
            print("The redirect code will be captured automatically once login completes...\n")

            page.goto(login_url, wait_until="domcontentloaded")

            deadline = time.monotonic() + timeout_seconds
            while captured["code"] is None:
                if page.is_closed():
                    break
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timed out after {timeout_seconds}s waiting for Lidl Plus login redirect."
                    )
                page.wait_for_timeout(250)
        finally:
            browser.close()

    if not captured["code"]:
        raise RuntimeError(
            "Browser was closed before the Lidl Plus OAuth callback code was captured."
        )
    return captured["code"]


def exchange_code_for_tokens(
    token_endpoint: str,
    code: str,
    code_verifier: str,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Exchange the authorization code and PKCE verifier for access + refresh tokens."""
    basic_auth = base64.b64encode(f"{CLIENT_ID}:secret".encode("utf-8")).decode("ascii")
    form_data = urllib.parse.urlencode(
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": REDIRECT_URI,
            "code_verifier": code_verifier,
        }
    ).encode("utf-8")

    request = urllib.request.Request(
        token_endpoint,
        data=form_data,
        headers={
            "Authorization": f"Basic {basic_auth}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"Token exchange failed (HTTP {exc.code}): {body}") from exc


def update_env_file(env_path: Path, refresh_token: str) -> None:
    """Create or update LIDL_REFRESH_TOKEN in the specified .env file."""
    env_path.parent.mkdir(parents=True, exist_ok=True)
    new_line = f"LIDL_REFRESH_TOKEN={refresh_token}"

    if not env_path.exists():
        env_path.write_text(f"{new_line}\n", encoding="utf-8")
        return

    lines = env_path.read_text(encoding="utf-8").splitlines()
    replaced = False
    updated: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("LIDL_REFRESH_TOKEN="):
            updated.append(new_line)
            replaced = True
        else:
            updated.append(line)

    if not replaced:
        updated.append(new_line)

    env_path.write_text("\n".join(updated) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Obtain a Lidl Plus refresh_token using Playwright auto-capture or your desktop browser."
    )
    parser.add_argument("--country", default="AT", help="Lidl Plus country code (default: AT)")
    parser.add_argument("--language", default="de", help="Lidl Plus language code (default: de)")
    parser.add_argument(
        "--playwright",
        action="store_true",
        help="Open a visible Playwright browser and auto-capture the OAuth callback code (no F12 needed).",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=300,
        help="Seconds to wait for login completion in --playwright mode (default: 300).",
    )
    parser.add_argument(
        "--write-env",
        type=Path,
        default=None,
        help="Optional .env file path to update LIDL_REFRESH_TOKEN in automatically.",
    )
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="In manual mode, print the login URL without attempting to open a browser automatically.",
    )
    args = parser.parse_args(argv)

    code_verifier, code_challenge = generate_pkce_pair()
    auth_endpoint, token_endpoint = discover_endpoints()
    login_url = build_authorize_url(
        auth_endpoint,
        code_challenge=code_challenge,
        country=args.country,
        language=args.language,
    )

    try:
        if args.playwright:
            code = capture_code_with_playwright(login_url, timeout_seconds=args.timeout)
        else:
            print("\n=== Lidl Plus Refresh Token Helper (OAuth2 PKCE) ===\n")
            print("1. Open DevTools (F12 -> Console or Network tab) BEFORE finishing login.")
            print("2. Sign in to Lidl Plus at this URL (complete 2FA if prompted):\n")
            print(f"   {login_url}\n")
            print(
                "3. At the end, the browser will try to redirect to `com.lidlplus.app://callback?code=...`\n"
                "   (this shows in DevTools Console as \"Failed to launch 'com.lidlplus.app://callback?code=...'\"\n"
                "   or in the Network tab as the Location header on /connect/authorize/callback)."
            )
            if not args.no_browser:
                try:
                    webbrowser.open(login_url)
                except Exception:
                    pass
            raw = input(
                "\nPaste the full `com.lidlplus.app://callback?...` URL (or just the `code` value): "
            )
            code = extract_authorization_code(raw)

        tokens = exchange_code_for_tokens(token_endpoint, code=code, code_verifier=code_verifier)
    except Exception as exc:
        print(f"\nError: {exc}", file=sys.stderr)
        return 1

    refresh_token = tokens.get("refresh_token")
    if not refresh_token:
        print(f"\nError: No refresh_token returned in response: {tokens}", file=sys.stderr)
        return 1

    if args.write_env:
        update_env_file(args.write_env, refresh_token)
        print(f"\nSuccess! Updated LIDL_REFRESH_TOKEN in {args.write_env}\n")
    else:
        print("\nSuccess! Add this line to your lidl-poller/.env:\n")
        print(f"LIDL_REFRESH_TOKEN={refresh_token}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
