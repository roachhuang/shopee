"""
Login to the Shopee seller portal (auto-filling credentials from .env,
pausing only for CAPTCHA / OTP / 2FA) and boost every eligible product via
each row's 更多 -> 點我置頂推廣 action.

If a saved session already exists and is still valid, login is skipped
entirely and it goes straight to boosting -- safe to run on a recurring
schedule (every 4h5m) without a human present.

Boost slots are a limited, account-wide quota. Once exhausted, a row's
點我置頂推廣 item is replaced by a live HH:MM:SS countdown instead of
being clickable. This script only clicks rows where the option is still
available and leaves locked / not-offered rows alone.

Usage:
    source .venv/bin/activate
    python auto_login.py

Exit behavior:
    Prints a one-line summary, e.g.:
        Boosted 2, locked 1, no option 2, 0 errors.
"""

import re
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

ENV_FILE = Path(__file__).parent / ".env"
STATE_FILE = Path(__file__).parent / "storage_state.json"
PRODUCT_LIST_URL = "https://seller.shopee.tw/portal/product/list/live/all"

BOOST_TEXT = "點我置頂推廣"
COUNTDOWN_RE = re.compile(r"^\d{2}:\d{2}:\d{2}$")
PRODUCT_ID_RE = re.compile(r"商品 ID[:：]\s*(\d+)")


def load_env(path: Path) -> dict[str, str]:
    """Parse KEY=value lines from a .env file into a dict.

    Blank lines, lines starting with "#", and lines without "=" are skipped.
    Surrounding whitespace and single or double quotes are stripped from
    each value.
    """
    values = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, raw_value = line.partition("=")
        key = key.strip()
        value = raw_value.strip().strip("'\"")
        values[key] = value
    return values


def is_logged_in(page) -> bool:
    """Return True unless the page is on the accounts.shopee.tw login host.

    A successful login redirects to a URL containing "is_from_login=true",
    so a plain "login" substring check would report a real login as failed.
    Checking the host avoids that.
    """
    return "accounts.shopee.tw" not in page.url.lower()


def do_login(page, email: str, password: str) -> bool:
    """Fill and submit the seller login form, then wait for a human to finish.

    Dismisses the language picker if shown, submits the credentials, and,
    when a terminal is attached, waits for Enter while the user clears any
    CAPTCHA / OTP / 2FA step. Returns True once the page has left the login
    host, False when running unattended or still on the login page.
    """
    page.goto(PRODUCT_LIST_URL)
    page.wait_for_load_state("networkidle")

    # Dismiss the language-select dialog if it appears (switching to
    # English triggers a full page reload, so wait for that to settle).
    try:
        page.get_by_role("button", name="English").click(timeout=8000)
        page.wait_for_load_state("networkidle")
    except PWTimeout:
        pass

    # Target inputs by their name attribute: the accessible names come from
    # lowercase, language-dependent aria-labels ("Input password", ...).
    username = page.locator("input[name='loginKey']")
    password_box = page.locator("input[name='password']")
    username.wait_for(timeout=15000)
    username.fill(email)
    password_box.fill(password)
    page.get_by_role("button", name=re.compile(r"^log ?in$|^登入$", re.IGNORECASE)).click()

    print("\nCredentials submitted.")
    if not sys.stdin.isatty():
        print("No terminal attached (running unattended) -- can't wait for a human "
              "to clear a CAPTCHA/OTP step. Run this manually once to refresh the "
              "session, then the scheduled runs will skip login again.")
        return False
    print("If Shopee shows a CAPTCHA / OTP / 2FA step, complete it by hand now.")
    print("Once you can see your product list, come back here and press Enter.")
    input()

    # The post-login redirect off accounts.shopee.tw can lag a beat behind
    # you pressing Enter -- poll briefly instead of checking the URL once.
    for _ in range(10):
        if is_logged_in(page):
            return True
        page.wait_for_timeout(500)

    print(f"Still looks like a login page (current URL: {page.url}). "
          "Finish logging in, then re-run this script.")
    return False


def close_stray_menu(page):
    """Best-effort cleanup: dismiss any dropdown/dialog left open after an
    error, so it doesn't block clicks on the next row."""
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    try:
        page.mouse.click(1, 1)
    except Exception:
        pass


def dismiss_tours(page):
    """Click 跳過 (Skip) on any feature-tour popup covering the product list.

    Shopee periodically overlays a new-feature walkthrough (e.g. the
    #aiOptimizerTour "AI 商品優化功能已上線" popup) whose mask intercepts every
    click, which made each row's 更多 click time out and count as an error.
    """
    skip = page.locator("[id$='Tour']").get_by_role("button", name=re.compile(r"^(跳過|Skip)$"))
    for _ in range(3):
        if skip.count() == 0 or not skip.first.is_visible():
            return
        try:
            skip.first.click(timeout=3000)
            page.wait_for_timeout(500)
        except PWTimeout:
            return


def product_ids(page) -> list[str]:
    """Return the product IDs listed on the current page, in row order."""
    labels = page.get_by_text(PRODUCT_ID_RE)
    return [PRODUCT_ID_RE.search(labels.nth(i).inner_text()).group(1)
            for i in range(labels.count())]


def more_button_for(page, product_id: str):
    """Return the 更多 button for a product, looked up by ID at call time.

    Boosting a product can reorder the list, so a fixed nth() index may
    point at a different product by the time it's used. The buttons live in
    a separate pinned right-hand table whose rows line up one-to-one with
    the main table, so the product's current index selects its button.
    """
    index = product_ids(page).index(product_id)
    return page.get_by_role("button", name="更多", exact=True).nth(index)


def boost_row(page, product_id: str) -> str:
    """
    Open one product's 更多 menu and boost it if 點我置頂推廣 is
    available. Returns "boosted", "failed" (click didn't take effect),
    "locked" (a countdown is showing in its place), or "no_option" (the
    item isn't offered at all -- either the product is ineligible, e.g.
    out-of-stock, or it's already mid-cooldown itself and Shopee just
    drops the entry from the menu instead of showing a countdown).

    The button is re-resolved by product ID before every click, and the
    menu is whichever .more-dropdown-menu is visible: every row has one in
    the DOM (hidden when closed), so position alone can't identify it.
    """
    more_button_for(page, product_id).click()
    menu = page.locator(".more-dropdown-menu:visible").first
    try:
        menu.wait_for(state="visible", timeout=5000)
    except PWTimeout:
        return "no_option"

    boost_item = menu.get_by_text(BOOST_TEXT, exact=True)
    if boost_item.count() > 0:
        boost_item.first.click()
        # Some accounts show a confirm step after clicking -- click it if
        # it appears, scoped to whatever dialog/popup just opened so we
        # don't hit an unrelated same-named button elsewhere on the page.
        try:
            confirm_scope = page.locator("[role=dialog], .eds-modal, .more-dropdown-menu").last
            confirm_scope.get_by_role("button", name=re.compile("確認|確定")).click(timeout=3000)
        except PWTimeout:
            pass

        # Verify it actually took effect: reopen the menu and check that
        # the item switched to a countdown instead of still offering the
        # boost action.
        page.wait_for_timeout(500)
        close_stray_menu(page)
        more_button_for(page, product_id).click()
        try:
            menu.wait_for(state="visible", timeout=3000)
            succeeded = menu.get_by_text(COUNTDOWN_RE).count() > 0
        except PWTimeout:
            succeeded = True  # menu didn't reopen (already closed) -- assume it applied
        close_stray_menu(page)
        return "boosted" if succeeded else "failed"

    has_countdown = menu.get_by_text(COUNTDOWN_RE).count() > 0
    close_stray_menu(page)  # nothing was selected
    return "locked" if has_countdown else "no_option"


def go_to_next_page(page) -> bool:
    """
    Try to advance pagination. Returns True if it moved to a new page,
    False if there's no next page (or pagination wasn't found at all).
    """
    next_button = page.get_by_role("button", name="Next")
    if next_button.count() == 0:
        next_button = page.locator("button[aria-label='Next page' i], .pagination-next, [class*='next']")
    if next_button.count() == 0:
        return False

    btn = next_button.first
    if not btn.is_enabled():
        return False

    btn.click()
    page.wait_for_load_state("networkidle")
    return True


def boost_all(page) -> tuple[int, int, int, int]:
    """Try to boost every product on every page of the product list.

    Returns counts of (boosted, locked, no_option, errors). An error, either
    a boost that didn't take effect or an exception, prints the product ID
    and reason, and the run carries on with the next product.
    """
    boosted = locked = no_option = errors = 0

    while True:
        dismiss_tours(page)
        for product_id in product_ids(page):
            try:
                result = boost_row(page, product_id)
                if result == "boosted":
                    boosted += 1
                elif result == "locked":
                    locked += 1
                elif result == "no_option":
                    no_option += 1
                else:  # "failed"
                    errors += 1
                    print(f"Product {product_id}: boost click didn't take effect.")
                page.wait_for_timeout(500)  # brief pause between rows
            except Exception as exc:
                errors += 1
                print(f"Product {product_id}: {type(exc).__name__}: {str(exc).splitlines()[0]}")
                close_stray_menu(page)

        if not go_to_next_page(page):
            break

    return boosted, locked, no_option, errors


def main():
    """Boost with the saved session if valid, else log in headed and boost.

    Exits with status 1 if .env lacks credentials or the login fails.
    """
    env = load_env(ENV_FILE)
    email = env.get("email")
    password = env.get("password")
    if not email or not password:
        print(f"Missing email/password in {ENV_FILE}")
        sys.exit(1)

    with sync_playwright() as p:
        # Quick headless check first: if a saved session is still valid,
        # skip login entirely and go straight to boosting.
        if STATE_FILE.exists():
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
                print("Saved session file is unreadable/corrupted -- logging in again.")
                session_ok = False

            if session_ok:
                print("Existing session still valid -- skipping login.")
                boosted, locked, no_option, errors = boost_all(page)
                browser.close()
                print(f"Boosted {boosted}, locked {locked}, no option {no_option}, {errors} errors.")
                return

            browser.close()
            print("Saved session expired -- logging in again.")

        # Fall back to a real, headed login (a human may need to clear a
        # CAPTCHA / OTP / 2FA step).
        browser = p.chromium.launch(headless=False)
        context = browser.new_context()
        page = context.new_page()

        if not do_login(page, email, password):
            browser.close()
            sys.exit(1)

        context.storage_state(path=str(STATE_FILE))
        print(f"Session saved to {STATE_FILE}.")

        boosted, locked, no_option, errors = boost_all(page)
        browser.close()
        print(f"Boosted {boosted}, locked {locked}, no option {no_option}, {errors} errors.")


if __name__ == "__main__":
    main()
