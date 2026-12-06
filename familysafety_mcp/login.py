"""One-time sign-in for the Family Safety MCP server.

By default it opens Microsoft's sign-in page in a separate Edge (or Chrome)
window with a fresh, temporary profile. Sign in there (2FA included); the
window catches the code from the final redirect itself, because Microsoft's
page now hides it from the address bar (`?removed=true`). With --manual it
opens your usual browser and asks you to paste the redirect address, which you
copy from DevTools (see README). The refresh token is saved to Windows
Credential Manager (service "familysafety-mcp") and is never shown.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys
import webbrowser
from urllib.parse import parse_qs, urlencode, urlparse

from fs_core import KEYRING_SERVICE, TokenStore, make_session, remember_secret, setup_logging  # first: repo's library on sys.path
from browser_login import BrowserLoginError, capture_code, find_browser  # noqa: E402
from pyfamilysafety.authenticator import Authenticator  # noqa: E402
from pyfamilysafety.authenticator.const import CLIENT_ID, REDIRECT_URL, SCOPE  # noqa: E402

AUTHORIZE_URL = "https://login.live.com/oauth20_authorize.srf?" + urlencode({
    "client_id": CLIENT_ID,
    "response_type": "code",
    "redirect_uri": REDIRECT_URL,
    "response_mode": "query",
    "scope": SCOPE,
    "prompt": "login",
})


def check_redirect(url: str) -> str:
    """Validate a pasted oauth20_desktop.srf address and return its code."""
    p = urlparse(url.strip())
    if p.scheme != "https" or p.hostname != "login.live.com" or p.path != "/oauth20_desktop.srf":
        raise ValueError("That is not the login.live.com/oauth20_desktop.srf address. Nothing was saved.")
    q = parse_qs(p.query)
    if q.get("code"):
        return q["code"][0]
    if "removed" in q:
        raise ValueError("That address is the one Microsoft shows after hiding the code (removed=true). "
                         "Copy the request address from DevTools instead (see README). Nothing was saved.")
    raise ValueError("The address has no code in it (sign-in may have been cancelled). Nothing was saved.")


async def sign_in(code: str, store: TokenStore) -> None:
    session = make_session()
    try:
        remember_secret(code)
        auth = Authenticator(client_session=session)
        await auth.perform_login(code)
        remember_secret(auth.refresh_token)
        if not auth.refresh_token:
            raise RuntimeError("Microsoft did not return a refresh token.")
        store.save(auth.refresh_token)
    finally:
        await session.close()


def get_code_from_browser() -> str:
    print("Opening Microsoft sign-in in a separate browser window (a fresh profile, removed afterwards).")
    print("Sign in with the parent account that manages your family. The window closes by itself when done.")
    return asyncio.run(capture_code(AUTHORIZE_URL))


def get_code_manually() -> str:
    print("Opening Microsoft sign-in in your browser. Before signing in, press F12, open the Network tab")
    print("and tick 'Preserve log'. If it does not open, copy this address into your browser:\n")
    print(AUTHORIZE_URL + "\n")
    webbrowser.open(AUTHORIZE_URL)
    print("After signing in, filter the Network tab for 'oauth20_desktop', right-click the request,")
    print("choose Copy > Copy URL (it contains 'code='),")
    return check_redirect(getpass.getpass("then paste it here and press Enter (input is hidden): "))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Sign in to Microsoft Family Safety for the MCP server.")
    parser.add_argument("--manual", action="store_true",
                        help="use your usual browser and paste the redirect address from DevTools")
    args = parser.parse_args(argv)
    setup_logging(to_file=False)
    try:
        if not args.manual and not find_browser():
            print("Neither Edge nor Chrome was found; falling back to --manual.")
            args.manual = True
        code = get_code_manually() if args.manual else get_code_from_browser()
        asyncio.run(sign_in(code, TokenStore()))
    except KeyboardInterrupt:
        print("\nCancelled. Nothing was saved.")
        return 1
    except Exception as exc:  # noqa: BLE001
        msg = str(exc) if isinstance(exc, (ValueError, BrowserLoginError)) else type(exc).__name__
        print(f"Sign-in failed: {msg}. Nothing was saved; run login.py again"
              + ("" if args.manual else " (or login.py --manual)") + ".")
        return 1
    print(f"Signed in. The sign-in is saved in Windows Credential Manager under '{KEYRING_SERVICE}'.")
    print("A running server picks it up on its next tool call.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
