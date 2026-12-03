"""
Headless check of whether storage_state.json still holds a valid Shopee
seller session. Sends a desktop notification (notify-send) only when the
session has expired, so you know to log in to seller.shopee.tw in desktop
Chrome and run `refresh_session.py` before the next scheduled boost run
fails.

Usage:
    source .venv/bin/activate
    python check_session.py
"""

import json
import subprocess
from datetime import datetime
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

STATE_FILE = Path(__file__).parent / "storage_state.json"
PRODUCT_LIST_URL = "https://seller.shopee.tw/portal/product/list/live/all"


def is_logged_in(page) -> bool:
    """Return True unless the page is on the accounts.shopee.tw login host."""
    return "accounts.shopee.tw" not in page.url.lower()


def notify(title: str, body: str) -> None:
    """Show a desktop notification, or print it if notify-send isn't installed."""
    try:
        subprocess.run(["notify-send", title, body], check=False)
    except FileNotFoundError:
        print(f"{title}: {body}")


def session_expiry() -> str:
    """Describe when the SPC_SC_SESSION cookie in STATE_FILE expires."""
    try:
        cookies = json.loads(STATE_FILE.read_text())["cookies"]
        expires = next(c["expires"] for c in cookies if c["name"] == "SPC_SC_SESSION")
    except (OSError, ValueError, KeyError, StopIteration):
        return "expiry unknown"
    if expires <= 0:
        return "browser-session cookie, no fixed expiry"
    return "SPC_SC_SESSION expires " + datetime.fromtimestamp(expires).strftime("%Y-%m-%d %H:%M")


def main() -> None:
    """Check the saved session; notify if missing/expired, else print Session OK."""
    if not STATE_FILE.exists():
        notify("Shopee session missing", "storage_state.json not found -- log in to seller.shopee.tw in Chrome, then run refresh_session.py.")
        return

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(storage_state=str(STATE_FILE))
            page = context.new_page()
            page.goto(PRODUCT_LIST_URL)
            try:
                page.wait_for_load_state("networkidle", timeout=15000)
            except PWTimeout:
                pass
            session_ok = is_logged_in(page)
        except Exception:
            session_ok = False
        browser.close()

    if not session_ok:
        notify(
            "Shopee session expired",
            "Log in to seller.shopee.tw in Chrome, then run: "
            "cd ~/projects/shopee && uv run python refresh_session.py",
        )
    else:
        print(f"Session OK ({session_expiry()})")


if __name__ == "__main__":
    main()
