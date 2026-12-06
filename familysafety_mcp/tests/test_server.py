"""Unit tests. No network: the library's HTTP layer and the API are replaced with fakes."""

import asyncio
import io
import logging
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fs_core  # noqa: E402  (puts this repo's pyfamilysafety first on sys.path)
from pyfamilysafety.authenticator import Authenticator  # noqa: E402
from pyfamilysafety.exceptions import Unauthorized  # noqa: E402

from family import FamilyClient, FamilyService  # noqa: E402
from fs_core import (  # noqa: E402
    ConfirmationError, ConfirmationStore, HostNotAllowed, ReloginNeeded, Settings, TokenStore,
    make_session, mask, minutes_to_ms,
)

REFRESH_1 = "M.C123_BAY.0.U." + "r1" * 80
REFRESH_2 = "M.C123_BAY.0.U." + "r2" * 80
ACCESS = "EwB4A+l3BAAU" + "a" * 300
KID_ID = "1234567890"


class FakeKeyring:
    def __init__(self, token=None):
        self.data = {} if token is None else {(fs_core.KEYRING_SERVICE, fs_core.KEYRING_USER): token}

    def get_password(self, service, user):
        return self.data.get((service, user))

    def set_password(self, service, user, value):
        self.data[(service, user)] = value


class FakeSession:
    closed = False

    async def close(self):
        self.closed = True


def token_response(status=200, refresh=REFRESH_2):
    async def handler(self, method, url, body=None, headers=None, data=None):
        if status != 200:
            return {"status": status, "text": "{}", "json": {"error": "invalid_grant"}, "headers": {}}
        return {"status": 200, "text": "", "headers": {}, "json": {
            "access_token": ACCESS, "expires_in": 3600, "refresh_token": refresh, "user_id": "abc"}}
    return handler


ROSTER = {"members": [
    {"id": KID_ID, "role": "User", "isDigitalSafetyEnabled": True, "user": {"firstName": "Alex", "lastName": "Doe"}},
    {"id": "999", "role": "Admin", "isDigitalSafetyEnabled": False, "user": {"firstName": "Parent", "lastName": "Doe"}},
]}
PENDING = {"pendingRequests": [{"id": "req-1", "puid": KID_ID, "type": "DeviceScreenTime", "platform": "Xbox",
                                "lockTime": "2026-12-05T20:00:00Z", "requestedTime": 1800000}]}
APPS = {"appActivity": [
    {"appId": "x:2030093255", "displayName": "Minecraft", "usage": 3600000, "blockState": "NotBlocked",
     "isLegacyBlocked": False, "iconUrl": "", "policy": None},
    {"appId": "appx:Roblox", "displayName": "Roblox", "usage": 600000, "blockState": "NotBlocked",
     "isLegacyBlocked": False, "iconUrl": "", "policy": None},
]}
# Shape of the real schedules GET: the PC platform comes back as "Windows".
SCHEDULES = {"mode": "PerDeviceType", "schedules": [
    {"appliesTo": "Windows", "dailyRestrictions": {
        "sunday": {"allowance": 14400000, "allottedIntervals": [{"begin": "08:00:00", "end": "21:00:00"}]}}},
]}


class FakeAPI:
    def __init__(self, auth):
        self.auth = auth
        self.gets = []
        self.plat_info = {}
        self.writes = []
        self.unauthorized = False

    async def send_request(self, endpoint, body=None, headers=None, platform=None, **kw):
        if self.unauthorized:
            raise Unauthorized()
        if body is not None or endpoint == "set_app_policy":
            self.writes.append((endpoint, body, kw))
            return {"status": 204, "json": ""}
        self.gets.append(endpoint)
        self.plat_info[endpoint] = platform
        data = {"get_accounts": ROSTER, "get_pending_requests": PENDING,
                "get_user_app_screentime_usage": APPS, "get_schedule": SCHEDULES}.get(endpoint, {})
        return {"status": 200, "json": data}

    async def async_process_pending_request(self, request, approved, extension_time=0):
        self.writes.append(("approve" if approved else "deny", request["id"], extension_time))
        return {"status": 204}

    async def async_update_schedule(self, user_id, body):
        self.writes.append(("update_schedule", user_id, body))
        return {"status": 200, "json": {}}


class Base(unittest.TestCase):
    def setUp(self):
        self.keyring = FakeKeyring(REFRESH_1)
        self.store = TokenStore(self.keyring)
        self.apis = []

        def api_factory(auth):
            api = FakeAPI(auth)
            self.apis.append(api)
            return api

        patcher = mock.patch.object(Authenticator, "_request_handler", token_response())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = FamilyClient(self.store, session_factory=FakeSession, api_factory=api_factory)
        self.now = [0.0]
        self.confirm = ConfirmationStore(clock=lambda: self.now[0])
        self.changes = []
        self.svc = FamilyService(self.client, Settings({"lexi": "Alex"}, "UTC"), self.confirm,
                                 change_log=lambda a, d, r: self.changes.append((a, d, r)))

    def run_(self, coro):
        return asyncio.run(coro)

    @property
    def api(self):
        return self.apis[-1]


class ConfirmationFlowTests(Base):
    def test_preview_changes_nothing_then_confirm_acts_once(self):
        async def flow():
            p = await self.svc.approve_request("req-1", 30, None)
            self.assertEqual(self.api.writes, [])
            self.assertIn("Alex", p["preview"])
            self.assertIn("30 min", p["preview"])
            done = await self.svc.approve_request("req-1", 30, p["confirm_token"])
            self.assertEqual(done["status"], "done")
            self.assertEqual(len(self.api.writes), 1)
            with self.assertRaises(ConfirmationError):  # single use
                await self.svc.approve_request("req-1", 30, p["confirm_token"])
            self.assertEqual(len(self.api.writes), 1)
        self.run_(flow())
        self.assertEqual(self.changes, [("approve_request", {"request_id": "req-1", "minutes": 30}, "done")])

    def test_token_bound_to_exact_arguments(self):
        async def flow():
            p = await self.svc.approve_request("req-1", 30, None)
            with self.assertRaises(ConfirmationError):
                await self.svc.approve_request("req-1", 120, p["confirm_token"])
            # a mismatch burns the token too
            with self.assertRaises(ConfirmationError):
                await self.svc.approve_request("req-1", 30, p["confirm_token"])
            p2 = await self.svc.block_app("Alex", "Minecraft", None)
            with self.assertRaises(ConfirmationError):  # token from another action
                await self.svc.unblock_app("Alex", "Minecraft", p2["confirm_token"])
        self.run_(flow())
        self.assertEqual(self.api.writes, [])

    def test_token_expires_after_five_minutes(self):
        async def flow():
            p = await self.svc.deny_request("req-1", None)
            self.now[0] += 301
            with self.assertRaisesRegex(ConfirmationError, "expired"):
                await self.svc.deny_request("req-1", p["confirm_token"])
        self.run_(flow())
        self.assertEqual(self.api.writes, [])

    def test_confirm_rechecks_current_state(self):
        async def flow():
            p = await self.svc.deny_request("req-1", None)
            with mock.patch.dict(PENDING, {"pendingRequests": []}):
                with self.assertRaisesRegex(ValueError, "No pending request"):
                    await self.svc.deny_request("req-1", p["confirm_token"])
        self.run_(flow())
        self.assertEqual(self.api.writes, [])

    def test_block_app_sends_policy_for_matched_app(self):
        async def flow():
            p = await self.svc.block_app("lexi", "minecraft", None)
            self.assertIn("Block Minecraft", p["preview"])
            await self.svc.block_app("lexi", "minecraft", p["confirm_token"])
        self.run_(flow())
        endpoint, body, kw = self.api.writes[0]
        self.assertEqual((endpoint, body["blockState"], kw["APP_ID"]), ("set_app_policy", "BlockedAlways", "x:2030093255"))

    def test_set_daily_limit_body(self):
        async def flow():
            p = await self.svc.set_daily_limit("Alex", "xbox", 90, "weekends", None)
            self.assertIn("1 h 30 min", p["preview"])
            await self.svc.set_daily_limit("Alex", "xbox", 90, "weekends", p["confirm_token"])
        self.run_(flow())
        _, user, body = self.api.writes[0]
        self.assertEqual(user, KID_ID)
        self.assertEqual(body["appliesTo"], "Xbox")
        self.assertEqual(body["dailyRestrictions"], {"saturday": {"allowance": 5400000}, "sunday": {"allowance": 5400000}})

    def test_schedule_read_sends_plat_info_and_desktop_matches_windows(self):
        async def flow():
            out = await self.svc.schedule("Alex")
            self.assertEqual(out["schedule"], SCHEDULES)
            self.assertEqual(self.api.plat_info["get_schedule"], "Windows")
            p = await self.svc.set_daily_limit("Alex", "desktop", 60, "sunday", None)
            self.assertIn("Sunday was 4 h 0 min", p["preview"])
            await self.svc.set_daily_limit("Alex", "desktop", 60, "sunday", p["confirm_token"])
        self.run_(flow())
        _, _, body = self.api.writes[0]
        self.assertEqual(body["dailyRestrictions"], {"sunday": {
            "allowance": 3600000, "allottedIntervals": [{"begin": "08:00:00", "end": "21:00:00"}]}})


class ApproveTimeTests(Base):
    def test_minutes_are_sent_as_milliseconds(self):
        self.assertEqual(minutes_to_ms(30), 1_800_000)

        async def flow():
            p = await self.svc.approve_request("req-1", 30, None)
            await self.svc.approve_request("req-1", 30, p["confirm_token"])
        self.run_(flow())
        self.assertEqual(self.api.writes, [("approve", "req-1", 1_800_000)])

    def test_uses_this_repos_library(self):
        import pyfamilysafety
        self.assertEqual(Path(pyfamilysafety.__file__).resolve().parent.parent, fs_core.REPO_ROOT)


class ReloginTests(Base):
    def test_no_saved_token(self):
        self.keyring.data.clear()
        with self.assertRaisesRegex(ReloginNeeded, "run login.py"):
            self.run_(self.svc.kids())

    def test_refresh_refused_by_microsoft(self):
        with mock.patch.object(Authenticator, "_request_handler", token_response(status=400)):
            with self.assertRaises(ReloginNeeded):
                self.run_(self.svc.kids())
        self.assertEqual(self.keyring.get_password(fs_core.KEYRING_SERVICE, fs_core.KEYRING_USER), REFRESH_1)

    def test_api_401_means_relogin(self):
        async def flow():
            await self.svc.kids()
            self.api.unauthorized = True
            self.client.cache.clear()
            with self.assertRaises(ReloginNeeded):
                await self.svc.kids()
        self.run_(flow())

    def test_tool_returns_clear_error(self):
        import server
        from mcp.server.mcpserver.exceptions import ToolError
        self.keyring.data.clear()
        with mock.patch.object(server, "_service", self.svc):
            with self.assertRaisesRegex(ToolError, "Re-login needed: .*run login.py"):
                self.run_(server.list_kids())

    def test_rotated_token_is_saved(self):
        self.run_(self.svc.kids())
        self.assertEqual(self.keyring.get_password(fs_core.KEYRING_SERVICE, fs_core.KEYRING_USER), REFRESH_2)


class CacheTests(Base):
    def test_reads_cached_and_writes_clear_cache(self):
        async def flow():
            await self.svc.kids()
            await self.svc.kids()
            self.assertEqual(self.api.gets.count("get_accounts"), 1)
            p = await self.svc.deny_request("req-1", None)
            await self.svc.deny_request("req-1", p["confirm_token"])
            await self.svc.kids()
            self.assertEqual(self.api.gets.count("get_accounts"), 2)
        self.run_(flow())


class MaskingTests(unittest.TestCase):
    def test_mask_patterns(self):
        fs_core.remember_secret("short-secret-123")
        text = (f'refresh_token={REFRESH_1}&x=1 {{"access_token": "{ACCESS}"}} '
                f'MSAuth1.0 usertoken="{ACCESS}" plain short-secret-123')
        out = mask(text)
        for secret in (REFRESH_1, ACCESS, "short-secret-123"):
            self.assertNotIn(secret, out)
        self.assertIn("x=1", out)
        self.assertEqual(mask("Alex used Minecraft for 30 minutes"), "Alex used Minecraft for 30 minutes")

    def test_refresh_token_never_reaches_log_handlers(self):
        fs_core.setup_logging(to_file=False)
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(fs_core.MaskingFilter())
        root = logging.getLogger()
        root.addHandler(handler)
        old = root.level
        root.setLevel(logging.DEBUG)
        try:
            with mock.patch.object(Authenticator, "_request_handler", token_response()):
                async def go():
                    auth = Authenticator(client_session=FakeSession())
                    auth.refresh_token = REFRESH_1
                    await auth.perform_refresh()
                asyncio.run(go())
            logging.getLogger("familysafety_mcp").warning("leak? %s", ACCESS)
        finally:
            root.removeHandler(handler)
            root.setLevel(old)
        out = stream.getvalue()
        self.assertNotIn(ACCESS, out)
        self.assertNotIn(REFRESH_2, out)
        self.assertIn("leak?", out)

    def test_change_log_has_no_secrets(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "changes.log"
            fs_core.log_change("approve_request", {"request_id": "req-1", "note": ACCESS}, "done", path)
            line = path.read_text(encoding="utf-8")
        self.assertIn("approve_request", line)
        self.assertNotIn(ACCESS, line)


class NetworkGuardTests(unittest.TestCase):
    def test_other_hosts_are_blocked_before_connecting(self):
        async def go():
            async with make_session() as s:
                await s.get("https://example.com/")
        with self.assertRaises(HostNotAllowed):
            asyncio.run(go())

    def test_login_only_accepts_microsoft_redirect(self):
        import login
        self.assertIn("prompt=login", login.AUTHORIZE_URL)
        with self.assertRaises(ValueError):
            login.check_redirect("https://evil.example/oauth20_desktop.srf?code=abc")
        with self.assertRaises(ValueError):
            login.check_redirect("https://login.live.com/oauth20_desktop.srf?error=access_denied")
        ok = "https://login.live.com/oauth20_desktop.srf?code=M.C1_abc&lc=1033"
        self.assertEqual(login.check_redirect(ok), "M.C1_abc")
        with self.assertRaisesRegex(ValueError, "removed=true.*DevTools"):
            login.check_redirect("https://login.live.com/oauth20_desktop.srf?removed=true")

    def test_sign_in_saves_token_and_prints_nothing(self):
        import login
        keyring = FakeKeyring()
        out = io.StringIO()
        with mock.patch.object(Authenticator, "_request_handler", token_response()), \
                mock.patch.object(login, "make_session", FakeSession), mock.patch("sys.stdout", out):
            asyncio.run(login.sign_in("M.C1_code", TokenStore(keyring)))
        self.assertEqual(keyring.get_password(fs_core.KEYRING_SERVICE, fs_core.KEYRING_USER), REFRESH_2)
        self.assertEqual(out.getvalue(), "")


class InputTests(Base):
    def test_ranges_and_days(self):
        self.assertEqual(fs_core.expand_days("weekdays")[-1], "friday")
        self.assertEqual(fs_core.expand_days("sat, sun"), ["saturday", "sunday"])
        with self.assertRaises(ValueError):
            fs_core.expand_days("someday")
        today = datetime(2026, 12, 5).date()
        with self.assertRaises(ValueError):
            fs_core.api_range(today, today - timedelta(days=1), Settings({}, "UTC").tz)
        b, _ = fs_core.api_range(today, today, Settings({}, "America/Los_Angeles").tz)
        self.assertEqual(b, "2026-12-05T00%3A00%3A00-0800")

    def test_minutes_validated(self):
        with self.assertRaises(ValueError):
            self.run_(self.svc.set_daily_limit("Alex", "Xbox", 2000, "all", None))
        with self.assertRaises(ValueError):
            self.run_(self.svc.set_daily_limit("Alex", "Phone", 60, "all", None))


if __name__ == "__main__":
    unittest.main()
