"""One-time sign-in for the Family Safety MCP server.

Opens Microsoft's sign-in page in your browser. After you sign in (2FA included)
the browser lands on a blank login.live.com page; copy that page's full address
and paste it here. The refresh token is saved to Windows Credential Manager
(service "familysafety-mcp") and is never shown.
"""

from __future__ import annotations

import asyncio
import getpass
import sys
import webbrowser
from urllib.parse import urlencode, urlparse

from fs_core import KEYRING_SERVICE, TokenStore, make_session, remember_secret, setup_logging  # first: repo's library on sys.path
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
    url = url.strip()
    p = urlparse(url)
    if p.scheme != "https" or p.hostname != "login.live.com" or p.path != "/oauth20_desktop.srf":
        raise ValueError("That is not the login.live.com/oauth20_desktop.srf address. Nothing was saved.")
    if "code=" not in p.query:
        raise ValueError("The address has no code in it (sign-in may have been cancelled). Nothing was saved.")
    return url


async def sign_in(redirect_url: str, store: TokenStore) -> None:
    session = make_session()
    try:
        auth = await Authenticator.create(token=redirect_url, client_session=session)
        remember_secret(auth.refresh_token)
        if not auth.refresh_token:
            raise RuntimeError("Microsoft did not return a refresh token.")
        store.save(auth.refresh_token)
    finally:
        await session.close()


def main() -> int:
    setup_logging(to_file=False)
    print("Opening Microsoft sign-in in your browser. Sign in with the parent account that manages your family.")
    print("If it does not open, copy this address into your browser:\n")
    print(AUTHORIZE_URL + "\n")
    webbrowser.open(AUTHORIZE_URL)
    print("After signing in you land on a blank page. Copy its full address from the address bar,")
    redirect = getpass.getpass("then paste it here and press Enter (input is hidden): ")
    try:
        url = check_redirect(redirect)
        asyncio.run(sign_in(url, TokenStore()))
    except Exception as exc:  # noqa: BLE001
        msg = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
        print(f"Sign-in failed: {msg}. Nothing was saved; run login.py again.")
        return 1
    print(f"Signed in. The sign-in is saved in Windows Credential Manager under '{KEYRING_SERVICE}'.")
    print("A running server picks it up on its next tool call.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
