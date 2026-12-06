"""Catch the OAuth redirect in a browser window that login.py drives.

Microsoft's oauth20_desktop.srf page now strips `code=` from the address bar
(it shows `?removed=true`), so copying the address no longer works. Instead,
login.py starts Edge (or Chrome) with a fresh, temporary profile and watches
it over the Chrome DevTools Protocol. When the sign-in redirects to
oauth20_desktop.srf, the request is paused before it leaves the browser, the
code is read from its URL, and the browser is shown a local "signed in" page
instead. The code is never printed, logged or written to disk.

The DevTools endpoint listens on 127.0.0.1 only, on a random port, for the
few minutes of the sign-in; the browser and its profile are removed after.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import aiohttp

REDIRECT_PATTERN = "https://login.live.com/oauth20_desktop.srf*"

DONE_PAGE = (
    "<!doctype html><meta charset=utf-8><title>Signed in</title>"
    "<body style='font-family:sans-serif;margin:3em'><h2>{title}</h2><p>{text}</p>"
)


class BrowserLoginError(Exception):
    """Sign-in in the driven browser did not produce a code."""


def find_browser() -> str | None:
    """Edge first (always on Windows), then Chrome."""
    roots = [os.environ.get(k) for k in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    names = [r"Microsoft\Edge\Application\msedge.exe", r"Google\Chrome\Application\chrome.exe"]
    for name in names:
        for root in roots:
            if root and (Path(root) / name).is_file():
                return str(Path(root) / name)
    return None


def classify_redirect(url: str) -> str:
    """Return the code from an oauth20_desktop.srf URL, or raise BrowserLoginError."""
    p = urlparse(url)
    if p.scheme != "https" or p.hostname != "login.live.com" or p.path != "/oauth20_desktop.srf":
        raise BrowserLoginError("unexpected redirect")
    q = parse_qs(p.query)
    if q.get("code"):
        return q["code"][0]
    if q.get("error"):
        raise BrowserLoginError(f"Microsoft refused the sign-in ({q['error'][0]})")
    raise BrowserLoginError("the redirect had no code")


def _page(title: str, text: str) -> str:
    return base64.b64encode(DONE_PAGE.format(title=title, text=text).encode()).decode()


async def _wait_for_port_file(profile: Path, proc: subprocess.Popen, timeout: float = 30) -> str:
    port_file = profile / "DevToolsActivePort"
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if proc.poll() is not None:
            raise BrowserLoginError("the browser closed before sign-in started")
        try:
            port, path = port_file.read_text().split()[:2]
            return f"ws://127.0.0.1:{int(port)}{path}"
        except (OSError, ValueError):
            await asyncio.sleep(0.2)
    raise BrowserLoginError("the browser did not start its DevTools endpoint")


class _Cdp:
    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.next_id = 0
        self.pending: dict[int, asyncio.Future] = {}
        self.events: asyncio.Queue = asyncio.Queue()
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        async for msg in self.ws:
            if msg.type != aiohttp.WSMsgType.TEXT:
                break
            data = json.loads(msg.data)
            fut = self.pending.pop(data.get("id"), None)
            if fut is not None:
                if not fut.done():
                    fut.set_result(data)
            elif "method" in data:
                await self.events.put(data)
        await self.events.put({"method": "_closed"})

    async def send(self, method: str, params: dict | None = None, session: str | None = None) -> dict:
        self.next_id += 1
        msg = {"id": self.next_id, "method": method, "params": params or {}}
        if session:
            msg["sessionId"] = session
        fut = asyncio.get_running_loop().create_future()
        self.pending[self.next_id] = fut
        await self.ws.send_str(json.dumps(msg))
        data = await asyncio.wait_for(fut, 30)
        if "error" in data:
            raise BrowserLoginError(f"browser control failed: {data['error'].get('message')}")
        return data.get("result", {})


async def _capture(cdp: _Cdp, authorize_url: str, timeout: float) -> str:
    targets = (await cdp.send("Target.getTargets"))["targetInfos"]
    page = next((t for t in targets if t.get("type") == "page"), None)
    if page is None:
        page = {"targetId": (await cdp.send("Target.createTarget", {"url": "about:blank"}))["targetId"]}
    session = (await cdp.send("Target.attachToTarget", {"targetId": page["targetId"], "flatten": True}))["sessionId"]
    await cdp.send("Fetch.enable", {"patterns": [{"urlPattern": REDIRECT_PATTERN, "requestStage": "Request"}]}, session)
    await cdp.send("Page.navigate", {"url": authorize_url}, session)

    end = time.monotonic() + timeout
    while True:
        left = end - time.monotonic()
        if left <= 0:
            raise BrowserLoginError("timed out waiting for sign-in")
        try:
            ev = await asyncio.wait_for(cdp.events.get(), left)
        except asyncio.TimeoutError:
            raise BrowserLoginError("timed out waiting for sign-in") from None
        method = ev.get("method")
        if method in ("_closed", "Target.detachedFromTarget", "Inspector.detached"):
            raise BrowserLoginError("the browser window was closed before sign-in finished")
        if method != "Fetch.requestPaused":
            continue
        params = ev["params"]
        try:
            code = classify_redirect(params["request"]["url"])
        except BrowserLoginError as exc:
            body = _page("Sign-in did not finish", f"{exc}. Go back to the terminal.")
            await cdp.send("Fetch.fulfillRequest", {"requestId": params["requestId"], "responseCode": 200,
                                                    "responseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                                                    "body": body}, session)
            raise
        body = _page("Signed in", "You can close this window and go back to the terminal.")
        await cdp.send("Fetch.fulfillRequest", {"requestId": params["requestId"], "responseCode": 200,
                                                "responseHeaders": [{"name": "Content-Type", "value": "text/html"}],
                                                "body": body}, session)
        return code


async def capture_code(authorize_url: str, browser: str | None = None, timeout: float = 600,
                       headless: bool = False) -> str:
    """Open authorize_url in a driven browser window and return the OAuth code."""
    browser = browser or find_browser()
    if not browser:
        raise BrowserLoginError("neither Edge nor Chrome was found")
    profile = Path(tempfile.mkdtemp(prefix="familysafety-login-"))
    args = [browser, f"--user-data-dir={profile}", "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0", "--no-first-run", "--no-default-browser-check",
            "--disable-sync", "--disable-extensions", "--new-window", "about:blank"]
    if headless:
        args.insert(1, "--headless=new")
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603
    try:
        ws_url = await _wait_for_port_file(profile, proc)
        async with aiohttp.ClientSession(trust_env=False) as http:
            async with http.ws_connect(ws_url, max_msg_size=0) as ws:
                cdp = _Cdp(ws)
                try:
                    return await _capture(cdp, authorize_url, timeout)
                finally:
                    try:
                        await asyncio.wait_for(cdp.send("Browser.close"), 5)
                    except Exception:  # noqa: BLE001
                        pass
                    cdp.reader.cancel()
    finally:
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            # Kill the whole tree (GPU, renderer and crashpad children too), by process id.
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],  # noqa: S603,S607
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            proc.wait(10)
        for _ in range(20):
            shutil.rmtree(profile, ignore_errors=True)
            if not profile.exists():
                break
            time.sleep(0.25)
