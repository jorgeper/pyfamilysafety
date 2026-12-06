"""Tests for catching the OAuth code in a driven browser.

The browser tests start a real headless Edge/Chrome but never contact Microsoft:
the redirect is paused inside the browser before any request is sent.
"""

import asyncio
import sys
import unittest
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fs_core  # noqa: E402,F401
from browser_login import BrowserLoginError, capture_code, classify_redirect, find_browser  # noqa: E402


def redirect_page(query: str) -> str:
    """A local page that navigates to oauth20_desktop.srf, as the end of Microsoft's sign-in does."""
    html = f"<script>location.href='https://login.live.com/oauth20_desktop.srf?{query}'</script>"
    return "data:text/html," + quote(html)


class ClassifyTests(unittest.TestCase):
    def test_code_is_read(self):
        self.assertEqual(classify_redirect("https://login.live.com/oauth20_desktop.srf?code=M.C1_abc&lc=1033"),
                         "M.C1_abc")

    def test_refusals(self):
        for url in ("https://login.live.com/oauth20_desktop.srf?error=access_denied",
                    "https://login.live.com/oauth20_desktop.srf?removed=true",
                    "https://evil.example/oauth20_desktop.srf?code=abc"):
            with self.assertRaises(BrowserLoginError):
                classify_redirect(url)


@unittest.skipUnless(find_browser(), "Edge or Chrome is not installed")
class DrivenBrowserTests(unittest.TestCase):
    def test_code_caught_before_request_leaves_browser(self):
        code = asyncio.run(capture_code(redirect_page("code=M.C1_fake&lc=1033"), headless=True, timeout=60))
        self.assertEqual(code, "M.C1_fake")

    def test_error_redirect_is_reported(self):
        with self.assertRaisesRegex(BrowserLoginError, "access_denied"):
            asyncio.run(capture_code(redirect_page("error=access_denied"), headless=True, timeout=60))


if __name__ == "__main__":
    unittest.main()
