#!/usr/bin/env python3
"""
Interactive one-time login helper for browser-session pollers (dm, action, obi).

Run this on a machine with a display (e.g. your laptop):
    python3 pollers/login_helper.py dm
    python3 pollers/login_helper.py action
    python3 pollers/login_helper.py obi

It opens a visible browser window, lets you sign in normally (including 2FA),
and saves Playwright storage state to `pollers/sessions/<source>_state.json`,
which you copy to the server under `pollers/sessions/`.
"""

import argparse
import os
import sys

STORE_URLS = {
    "dm": ("https://account.dm.at/purchases", "account.dm.at/purchases"),
    "action": ("https://www.action.com/de-at/mein-action", "/de-at/mein-action"),
    "obi": ("https://www.obi.at/heyobi/customer-center/orders/store", "/heyobi/customer-center/orders/store"),
}


def main() -> None:
    parser = argparse.ArgumentParser(description="Save browser session for dm, action, or obi poller.")
    parser.add_argument("source", choices=sorted(STORE_URLS.keys()), help="Store to sign into.")
    parser.add_argument(
        "--out-dir",
        default=os.path.join(os.path.dirname(__file__), "sessions"),
        help="Directory to write <source>_state.json.",
    )
    args = parser.parse_args()

    url, expected_fragment = STORE_URLS[args.source]
    os.makedirs(args.out_dir, exist_ok=True)
    out_path = os.path.join(args.out_dir, f"{args.source}_state.json")

    from playwright.sync_api import sync_playwright

    print(f"Opening {url} ...")
    print(f"Sign in to your {args.source} account until you can see your receipts, then press Enter here.")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=False)
        context = browser.new_context(
            storage_state=out_path if os.path.isfile(out_path) else None
        )
        page = context.new_page()
        page.goto(url, wait_until="domcontentloaded")

        input("\nPress ENTER once you are signed in and see your purchase history: ")

        if expected_fragment not in page.url:
            print(f"Warning: Current URL is {page.url} (expected '{expected_fragment}'). Saving session anyway.")

        state = context.storage_state()
        if args.source == "dm":
            # Also capture bearer token from DmAuthenticationApi if available
            try:
                tok = page.evaluate(
                    """async () => {
                        if (window.DmAuthenticationApi && window.DmAuthenticationApi.getAccessToken) {
                            return await window.DmAuthenticationApi.getAccessToken();
                        }
                        return null;
                    }"""
                )
                if tok:
                    state["dm_access_token"] = tok
            except Exception:
                pass

        import json
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2)
        browser.close()

    print(f"Saved session to {out_path}")
    print(f"Copy it to your server at: pollers/sessions/{args.source}_state.json")


if __name__ == "__main__":
    main()
