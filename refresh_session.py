"""
Refresh storage_state.json from the Shopee login in your desktop Chrome.

Shopee rejects password logins from the headed browser auto_login.py opens
("invalid account or password", even with the right password), so the
session is refreshed from a browser you are already logged into instead:
log in to seller.shopee.tw in your normal Chrome, then run this script.

It copies Chrome's cookie database, decrypts the shopee.tw cookies with the
"Chrome Safe Storage" key from your login keyring, and writes them in
Playwright's storage_state format. The new session is tested headlessly
against the product list first (nothing is boosted); only if it works is
the old storage_state.json backed up to storage_state.json.bak and
replaced. Cookie values are never printed.

Linux only (GNOME keyring / Secret Service).

Usage:
    uv run python refresh_session.py [--profile "Profile 1"]
"""

import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

import secretstorage
from cryptography.hazmat.primitives import hashes, padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

STATE_FILE = Path(__file__).parent / "storage_state.json"
BACKUP_FILE = STATE_FILE.with_name("storage_state.json.bak")
CHROME_DIR = Path.home() / ".config" / "google-chrome"
PRODUCT_LIST_URL = "https://seller.shopee.tw/portal/product/list/live/all"
SESSION_COOKIE = "SPC_SC_SESSION"
CHROME_EPOCH_OFFSET = 11644473600  # seconds from 1601-01-01 to 1970-01-01
SAMESITE = {-1: "Lax", 0: "None", 1: "Lax", 2: "Strict"}


def keyring_password() -> bytes:
    """Return Chrome's cookie-encryption password from the Secret Service."""
    bus = secretstorage.dbus_init()
    collection = secretstorage.get_default_collection(bus)
    if collection.is_locked():
        collection.unlock()
    for item in collection.get_all_items():
        if item.get_label() == "Chrome Safe Storage":
            return item.get_secret()
    sys.exit("Chrome Safe Storage key not found in the keyring.")


def derive_key(password: bytes) -> bytes:
    """Derive the 16-byte AES key Chrome uses for cookies on Linux."""
    kdf = PBKDF2HMAC(algorithm=hashes.SHA1(), length=16, salt=b"saltysalt", iterations=1)
    return kdf.derive(password)


def decrypt(blob: bytes, keys: dict[bytes, bytes], strip_host_hash: bool) -> str:
    """Decrypt one v10/v11 encrypted_value blob from Chrome's cookie table.

    Chrome prepends a 32-byte hash of the cookie's host to the plaintext
    from cookie-database schema version 24 on; strip_host_hash removes it.
    """
    decryptor = Cipher(algorithms.AES(keys[blob[:3]]), modes.CBC(b" " * 16)).decryptor()
    raw = decryptor.update(blob[3:]) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    raw = unpadder.update(raw) + unpadder.finalize()
    return (raw[32:] if strip_host_hash else raw).decode("utf-8")


def read_cookies(db_path: Path) -> list[dict]:
    """Return the shopee.tw cookies from a copy of Chrome's cookie database."""
    keys = {b"v11": derive_key(keyring_password()), b"v10": derive_key(b"peanuts")}
    con = sqlite3.connect(db_path)
    version = int(con.execute("select value from meta where key='version'").fetchone()[0])
    cookies = []
    rows = con.execute(
        "select host_key, name, path, expires_utc, is_secure, is_httponly, samesite, "
        "value, encrypted_value from cookies where host_key like '%shopee.tw'"
    )
    for host, name, path, expires, secure, httponly, samesite, value, encrypted in rows:
        if encrypted:
            value = decrypt(encrypted, keys, strip_host_hash=version >= 24)
        cookies.append({
            "name": name,
            "value": value,
            "domain": host,
            "path": path,
            "expires": expires / 1_000_000 - CHROME_EPOCH_OFFSET if expires else -1,
            "httpOnly": bool(httponly),
            "secure": bool(secure),
            "sameSite": SAMESITE.get(samesite, "Lax"),
        })
    con.close()
    return cookies


def session_works(state_path: Path) -> bool:
    """Load the product list headlessly with this session; True if not sent to login."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_context(storage_state=str(state_path)).new_page()
        page.goto(PRODUCT_LIST_URL)
        try:
            page.wait_for_load_state("networkidle", timeout=20000)
        except PWTimeout:
            pass
        ok = "accounts.shopee.tw" not in page.url.lower()
        browser.close()
    return ok


def main() -> None:
    """Copy, decrypt, test and install the Chrome session; exit 1 on failure."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--profile", default="Default",
                        help='Chrome profile folder name (default: "Default")')
    args = parser.parse_args()

    source = CHROME_DIR / args.profile / "Cookies"
    if not source.exists():
        sys.exit(f"No Chrome cookie database at {source}")

    with tempfile.TemporaryDirectory() as tmp:
        db_copy = Path(tmp) / "Cookies"
        shutil.copy2(source, db_copy)  # Chrome keeps the original locked while running
        cookies = read_cookies(db_copy)

        session = next((c for c in cookies if c["name"] == SESSION_COOKIE), None)
        if session is None:
            sys.exit(f"No {SESSION_COOKIE} cookie in Chrome profile {args.profile!r}: "
                     "log in to seller.shopee.tw there first.")

        candidate = Path(tmp) / "storage_state.json"
        candidate.write_text(json.dumps({"cookies": cookies, "origins": []}, indent=2))
        if not session_works(candidate):
            sys.exit("The copied session was sent to the login page, so storage_state.json "
                     "was left unchanged. Log in to seller.shopee.tw in Chrome again, then re-run.")

        if STATE_FILE.exists():
            shutil.copy2(STATE_FILE, BACKUP_FILE)
        shutil.copyfile(candidate, STATE_FILE)
        STATE_FILE.chmod(0o600)

    expires = datetime.fromtimestamp(session["expires"]).strftime("%Y-%m-%d %H:%M")
    print(f"Session refreshed from Chrome profile {args.profile!r}: {len(cookies)} cookies, "
          f"{SESSION_COOKIE} expires {expires}.")


if __name__ == "__main__":
    main()
