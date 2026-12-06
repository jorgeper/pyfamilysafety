"""Tests for the fork's fixes. No network: HTTP is replaced with fakes.

Run: python -m unittest discover -s tests   (or: pytest tests)
"""

import asyncio
import json
import logging
import unittest
from unittest import mock

from pyfamilysafety import FamilySafety
from pyfamilysafety.account import Account
from pyfamilysafety.authenticator import Authenticator
from pyfamilysafety.device import Device
from pyfamilysafety.exceptions import TokenRefreshError, Unauthorized

ACCESS = "EwB-access-" + "a" * 64
REFRESH = "M.C-refresh-" + "r" * 64
NEW_REFRESH = "M.C-rotated-" + "n" * 64


def token_handler(status=200, body=None):
    if body is None:
        body = {"access_token": ACCESS, "expires_in": 3600, "refresh_token": NEW_REFRESH, "user_id": "u1"}

    async def handler(self, method, url, body_=None, headers=None, data=None):
        return {"status": status, "text": json.dumps(body), "json": body, "headers": {}}
    return handler


class FakeSession:
    closed = False


def new_auth():
    auth = Authenticator(client_session=FakeSession())
    auth.refresh_token = REFRESH
    return auth


class TokenLoggingTests(unittest.TestCase):
    def test_refresh_does_not_log_tokens(self):
        with mock.patch.object(Authenticator, "_request_handler", token_handler()):
            with self.assertLogs("pyfamilysafety", level=logging.DEBUG) as logs:
                auth = new_auth()
                asyncio.run(auth.perform_refresh())
        output = "\n".join(logs.output)
        self.assertIn("Performing authenticator refresh", output)
        for secret in (ACCESS, REFRESH, NEW_REFRESH):
            self.assertNotIn(secret, output)
        self.assertEqual(auth.refresh_token, NEW_REFRESH)

    def test_login_does_not_log_tokens(self):
        with mock.patch.object(Authenticator, "_request_handler", token_handler()):
            with self.assertLogs("pyfamilysafety", level=logging.DEBUG) as logs:
                auth = Authenticator(client_session=FakeSession())
                asyncio.run(auth.perform_login("the-auth-code"))
        output = "\n".join(logs.output)
        for secret in (ACCESS, NEW_REFRESH, "the-auth-code"):
            self.assertNotIn(secret, output)


class RefreshFailureTests(unittest.TestCase):
    def test_refused_refresh_raises(self):
        with mock.patch.object(Authenticator, "_request_handler",
                               token_handler(400, {"error": "invalid_grant"})):
            auth = new_auth()
            with self.assertRaises(TokenRefreshError) as ctx:
                asyncio.run(auth.perform_refresh())
        self.assertIsInstance(ctx.exception, Unauthorized)
        self.assertEqual((ctx.exception.status, ctx.exception.error), (400, "invalid_grant"))
        self.assertNotIn(REFRESH, str(ctx.exception))
        self.assertTrue(auth.access_token_expired)

    def test_refresh_failure_clears_previous_access_token(self):
        auth = new_auth()
        with mock.patch.object(Authenticator, "_request_handler", token_handler()):
            asyncio.run(auth.perform_refresh())
        self.assertFalse(auth.access_token_expired)
        with mock.patch.object(Authenticator, "_request_handler", token_handler(401, {})):
            with self.assertRaises(TokenRefreshError):
                asyncio.run(auth.perform_refresh())
        self.assertTrue(auth.access_token_expired)

    def test_200_without_token_raises(self):
        with mock.patch.object(Authenticator, "_request_handler", token_handler(200, {"unexpected": 1})):
            with self.assertRaises(TokenRefreshError):
                asyncio.run(new_auth().perform_refresh())

    def test_refused_login_raises(self):
        with mock.patch.object(Authenticator, "_request_handler", token_handler(400, {"error": "invalid_grant"})):
            with self.assertRaises(TokenRefreshError):
                asyncio.run(Authenticator(client_session=FakeSession()).perform_login("bad-code"))

    def test_non_json_error_page_is_not_a_crash(self):
        class Resp:
            status = 503
            headers = {}

            async def text(self):
                return "<html>Service unavailable</html>"

            async def json(self, content_type="application/json"):
                return json.loads("<html>Service unavailable</html>")

        class Ctx:
            async def __aenter__(self):
                return Resp()

            async def __aexit__(self, *exc):
                return False

        class Session:
            closed = False

            def request(self, **kwargs):
                return Ctx()

        auth = Authenticator(client_session=Session())
        auth.refresh_token = REFRESH
        with self.assertRaises(TokenRefreshError) as ctx:
            asyncio.run(auth.perform_refresh())
        self.assertEqual(ctx.exception.status, 503)

    def test_expired_before_first_token(self):
        self.assertTrue(Authenticator(client_session=FakeSession()).access_token_expired)


class ApproveTests(unittest.TestCase):
    def test_extension_seconds_become_milliseconds(self):
        request = {"id": "req-1", "puid": "kid", "type": "DeviceScreenTime", "platform": "Xbox",
                   "lockTime": None, "requestedTime": None}
        sent = []

        class Api:
            async def async_process_pending_request(self, req, approved, extension_time=0):
                sent.append(extension_time)
                return {"status": 204}

            async def send_request(self, endpoint, **kwargs):
                return {"json": {"pendingRequests": []}}

        fs = FamilySafety.__new__(FamilySafety)
        fs._api = Api()
        fs.pending_requests = [request]
        fs._pending_request_callbacks = []
        ok = asyncio.run(fs.approve_pending_request("req-1", 1800))  # 30 minutes
        self.assertTrue(ok)
        self.assertEqual(sent, [1_800_000])


class ScheduleRequestTests(unittest.TestCase):
    def test_get_schedule_sends_encoded_time_and_plat_info(self):
        from datetime import datetime, timedelta, timezone
        from pyfamilysafety.api import FamilySafetyAPI
        sent = []

        class Resp:
            status = 200
            headers = {}

            async def text(self):
                return "{}"

            async def json(self):
                return {}

        class Ctx:
            async def __aenter__(self):
                return Resp()

            async def __aexit__(self, *exc):
                return False

        class Session:
            closed = False

            def request(self, **kwargs):
                sent.append(kwargs)
                return Ctx()

        auth = Authenticator(client_session=Session())
        auth._access_token = ACCESS
        auth.expires = datetime.now() + timedelta(hours=1)
        fixed = datetime(2026, 12, 7, 9, 30, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
        with mock.patch("pyfamilysafety.api.datetime") as dt:
            dt.now.return_value.astimezone.return_value = fixed
            asyncio.run(FamilySafetyAPI(auth).async_get_schedule("kid"))
        self.assertTrue(sent[0]["url"].endswith("/v4/devicelimits/schedules/kid?time=2026-12-07T09%3A30%3A00%2B0530"))
        self.assertEqual(sent[0]["headers"]["Plat-Info"], "Windows")


class OverrideTests(unittest.TestCase):
    def test_unknown_device_in_override_response(self):
        account = Account(api=None)
        known = Device()
        known.device_id = "known"
        account.devices = [known]
        account._update_device_blocked({"lockablePlatforms": [{
            "appliesTo": "Xbox", "overrides": [{"type": "BlockUntil"}],
            "devices": [{"deviceId": "g:known"}, {"deviceId": "g:not-listed"}],
        }]})
        self.assertTrue(known.blocked)
        self.assertEqual([str(p) for p in account.blocked_platforms], ["Xbox"])

    def test_override_before_devices_loaded(self):
        account = Account(api=None)
        account._update_device_blocked({"lockablePlatforms": [{
            "appliesTo": "Desktop", "overrides": [], "devices": [{"deviceId": "g:pc"}]}]})
        self.assertEqual(account.blocked_platforms, [])


if __name__ == "__main__":
    unittest.main()
