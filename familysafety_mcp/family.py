"""Family Safety client and the logic behind each MCP tool.

Wraps pyfamilysafety's low-level FamilySafetyAPI (the copy in this repo). It avoids
FamilySafety.update(), which fetches every member's devices, spending and usage on
each call.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

import aiohttp

from fs_core import (  # first: puts this repo's pyfamilysafety on sys.path
    ConfirmationStore,
    ReloginNeeded,
    Settings,
    TokenStore,
    TTLCache,
    api_range,
    expand_days,
    log_change,
    make_session,
    mask,
    minutes_to_ms,
    ms_to_minutes,
    norm_platform,
    parse_date,
)
from pyfamilysafety.api import FamilySafetyAPI  # noqa: E402
from pyfamilysafety.application import Application  # noqa: E402
from pyfamilysafety.authenticator import Authenticator  # noqa: E402
from pyfamilysafety.enum import DayOfWeek, OverrideTarget  # noqa: E402
from pyfamilysafety.exceptions import HttpException, Unauthorized  # noqa: E402
from pyfamilysafety.schedule import AllottedInterval, DailyRestriction, DeviceLimitsSchedule  # noqa: E402

log = logging.getLogger("familysafety_mcp")

# The schedules GET needs ?time= (the library's get_schedule adds it) and a concrete
# Plat-Info header: without one it is a 400, and "ALL" is refused too. Any concrete
# platform returns every platform's schedule; "Windows" also returns the linked devices.
SCHEDULE_PLAT_INFO = "Windows"
# set_daily_limit says "Desktop"; the schedules read calls the same platform "Windows".
PLATFORM_ALIASES = {"desktop": {"desktop", "windows"}}


class FamilyClient:
    """Holds the signed-in session; refreshes and stores the rotating refresh token."""

    def __init__(self, store: TokenStore, session_factory: Callable[[], aiohttp.ClientSession] = make_session,
                 api_factory: Callable[[Authenticator], Any] = FamilySafetyAPI, cache: TTLCache | None = None) -> None:
        self._store = store
        self._session_factory = session_factory
        self._api_factory = api_factory
        self._lock = asyncio.Lock()
        self._auth: Authenticator | None = None
        self._api = None
        self._saved_token: str | None = None
        self.cache = cache or TTLCache(60.0)

    async def _reset(self) -> None:
        if self._auth is not None and not self._auth.client_session.closed:
            await self._auth.client_session.close()
        self._auth = self._api = None

    def _persist(self) -> None:
        token = self._auth.refresh_token if self._auth else None
        if token and token != self._saved_token:
            self._store.save(token)
            self._saved_token = token
            log.info("Refresh token rotated and saved to Credential Manager")

    async def _ready(self):
        async with self._lock:
            if self._api is None:
                token = self._store.load()
                if not token:
                    raise ReloginNeeded()
                self._saved_token = token
                self._auth = Authenticator(client_session=self._session_factory())
                self._auth.refresh_token = token
                try:
                    await self._auth.perform_refresh()
                except Unauthorized:  # includes TokenRefreshError: Microsoft refused the token
                    await self._reset()
                    raise ReloginNeeded() from None
                self._persist()
                self._api = self._api_factory(self._auth)
            return self._api

    async def run(self, fn: Callable[[Any], Awaitable[Any]]):
        """Run fn(api). The library refreshes an expired token itself and raises on refusal."""
        api = await self._ready()
        try:
            return await fn(api)
        except Unauthorized:
            await self._reset()
            raise ReloginNeeded() from None
        finally:
            self._persist()

    async def get(self, endpoint: str, use_cache: bool = True, **kwargs) -> Any:
        key = (endpoint, tuple(sorted(kwargs.items())))
        if use_cache:
            hit = self.cache.get(key)
            if hit is not None:
                return hit
        resp = await self.run(lambda api: api.send_request(endpoint, **kwargs))
        data = resp.get("json")
        self.cache.put(key, data)
        return data

    async def write(self, fn: Callable[[Any], Awaitable[Any]]):
        try:
            return await self.run(fn)
        finally:
            self.cache.clear()

    async def close(self) -> None:
        await self._reset()


def _fmt_minutes(minutes: float | None) -> str:
    if minutes is None:
        return "unknown"
    h, m = divmod(int(round(minutes)), 60)
    return f"{h} h {m} min" if h else f"{m} min"


def _find_platform_schedule(data: Any, platform: str) -> dict | None:
    """Find {'appliesTo': platform, 'dailyRestrictions': ...} anywhere in a response of unknown shape."""
    names = PLATFORM_ALIASES.get(platform.lower(), {platform.lower()})
    if isinstance(data, dict):
        if str(data.get("appliesTo", "")).lower() in names and "dailyRestrictions" in data:
            return data
        children = data.values()
    elif isinstance(data, list):
        children = data
    else:
        return None
    for child in children:
        found = _find_platform_schedule(child, platform)
        if found:
            return found
    return None


def _day_restriction(sched: dict, day: str) -> dict | None:
    dr = sched.get("dailyRestrictions")
    if isinstance(dr, dict):
        for k, v in dr.items():
            if str(k).lower() == day:
                return v
    if isinstance(dr, list):
        for v in dr:
            if str(v.get("dayOfWeek", v.get("day", ""))).lower() == day:
                return v
    return None


_MS_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:?\d{2})?$")


def _parse_ms_time(value: Any) -> datetime | None:
    """Parse Microsoft's timestamps, e.g. '2026-12-09T01:18:25.8513058' (7 fraction digits, no zone,
    meaning UTC) or '2026-12-09T01:53:11.5071764+00:00'. Returns an aware datetime, or None."""
    if not isinstance(value, str):
        return None
    m = _MS_TIME.match(value.strip())
    if not m:
        return None
    base, frac, zone = m.groups()
    text = base + (f".{(frac + '000000')[:6]}" if frac else "")
    zone = zone or "+00:00"
    text += "+00:00" if zone == "Z" else zone
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _local_iso(value: Any, tz) -> str | None:
    dt = _parse_ms_time(value)
    return dt.astimezone(tz).isoformat(timespec="seconds") if dt else None


def _request_key(r: dict) -> str:
    """A request id that stays the same between lookups.

    Microsoft gives a pending request a new "id" on every fetch, so that id cannot be handed to a
    user and matched later. Kid, type, platform, app, lock time and request time do stay the same.
    """
    parts = (r.get("puid"), r.get("type"), r.get("platform"), r.get("appId") or r.get("appName"),
             r.get("lockTime"), r.get("requestedTime"))
    raw = "|".join("" if p is None else str(p) for p in parts)
    return "req-" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _timespan(value: Any) -> timedelta | None:
    """'08:00:00' or '1.00:00:00' (.NET TimeSpan, days.hh:mm:ss) to a timedelta."""
    m = re.match(r"^(?:(\d+)\.)?(\d{1,2}):(\d{2})(?::(\d{2}))?", str(value or ""))
    if not m:
        return None
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return timedelta(days=d, hours=h, minutes=mi, seconds=s)


def _platform_status(platform: str, own: list, all_devices: list, sched: dict | None,
                     schedule_known: bool, now: datetime, tz) -> dict:
    """Whether a platform is usable right now, from overrides, today's allowance and allowed hours.

    An override is a parent's "AllowUntil" (extra time, e.g. an approved request) or "BlockUntil";
    one set on AllDevices applies to every platform. The newest active override wins over the limit.
    """
    out: dict[str, Any] = {"platform": platform}
    active = []
    for o in list(own) + (list(all_devices) if platform != "AllDevices" else []):
        until = _parse_ms_time(o.get("validUntil"))
        if until is None or until > now:
            active.append((o, until))
    active.sort(key=lambda x: _parse_ms_time(x[0].get("lastModified")) or datetime.min.replace(tzinfo=timezone.utc))
    if sched is not None and sched.get("enabled", True) and sched.get("isLimitSet", True):
        local_now = now.astimezone(tz)
        day = _day_restriction(sched, local_now.strftime("%A").lower()) or {}
        allowance = day.get("allowance")
        used = ms_to_minutes(sched.get("usage"))
        limit = ms_to_minutes(allowance)
        out["today"] = {"limit_minutes": limit, "used_minutes": used,
                        "left_minutes": max(0.0, round(limit - (used or 0), 1)) if limit is not None else None}
        since_midnight = local_now - local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        windows = [(_timespan(i.get("begin")), _timespan(i.get("end")))
                   for i in day.get("allottedIntervals") or [] if isinstance(i, dict)]
        windows = [(b, e) for b, e in windows if b is not None and e is not None]
        if limit is not None and (used or 0) >= limit:
            blocked, reason = True, "out of time for today"
        elif windows and not any(b <= since_midnight < e for b, e in windows):
            blocked, reason = True, "outside allowed hours"
        else:
            blocked, reason = False, "within today's limit"
    elif sched is not None or schedule_known:
        blocked, reason = False, "no time limit set"
    else:
        blocked, reason = None, "unknown: the limits schedule could not be read"
    if active:
        o, until = active[-1]
        kind = str(o.get("overrideType", ""))
        when = until.astimezone(tz).isoformat(timespec="seconds") if until else None
        if kind.lower().startswith("allow"):
            blocked, reason = False, "extra time granted" + (f" until {when}" if when else "")
            out["allowed_until"] = when
        elif kind.lower().startswith("block"):
            blocked, reason = True, "blocked by a parent" + (f" until {when}" if when else "")
            out["blocked_until"] = when
    out["blocked_now"] = blocked
    out["reason"] = reason
    out["overrides"] = own
    return out


class FamilyService:
    def __init__(self, client: FamilyClient, settings: Settings,
                 confirmations: ConfirmationStore | None = None, change_log=log_change,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.client = client
        self.settings = settings
        self.confirmations = confirmations or ConfirmationStore()
        self._log_change = change_log
        self._clock = clock

    # ------------------------------------------------------------ kids

    async def kids(self) -> list[dict]:
        roster = await self.client.get("get_accounts")
        nick_by_name = {v.lower(): k for k, v in self.settings.nicknames.items()}
        kids = []
        for m in roster.get("members", []):
            if not m.get("isDigitalSafetyEnabled"):
                continue
            user = m.get("user") or {}
            first = user.get("firstName") or ""
            kids.append({
                "id": str(m.get("id")),
                "name": first,
                "last_name": user.get("lastName"),
                "nickname": nick_by_name.get(first.lower()),
                "role": m.get("role"),
            })
        return kids

    async def resolve_kid(self, kid: str) -> dict:
        kids = await self.kids()
        want = kid.strip().lower()
        want = self.settings.nicknames.get(want, want).lower()
        for k in kids:
            full = f"{k['name']} {k['last_name'] or ''}".strip().lower()
            if want in (k["id"].lower(), k["name"].lower(), full):
                return k
        names = ", ".join(k["name"] for k in kids) or "none"
        raise ValueError(f"No family member called {kid!r}. Known: {names}")

    # ------------------------------------------------------------ reads

    def _range(self, start_date: str | None, end_date: str | None) -> tuple[date, date, str, str]:
        today = datetime.now(self.settings.tz).date()
        end = parse_date(end_date, today)
        start = parse_date(start_date, end)
        b, e = api_range(start, end, self.settings.tz)
        return start, end, b, e

    async def screen_time(self, kid: str, start_date: str | None, end_date: str | None, by: str) -> dict:
        k = await self.resolve_kid(kid)
        start, end, b, e = self._range(start_date, end_date)
        out: dict[str, Any] = {"kid": k["name"], "start_date": start.isoformat(), "end_date": end.isoformat(), "by": by}
        if by == "device":
            report = await self.client.get("get_user_device_screentime_usage", USER_ID=k["id"], BEGIN_TIME=b,
                                           END_TIME=e, DEVICE_COUNT=10, platform="ALL")
            devices = await self.client.get("get_user_devices", USER_ID=k["id"])
            names = {str(d.get("deviceId", "")).replace("g:", ""): d.get("deviceName")
                     for d in (devices or {}).get("devices", [])}
            agg = (report or {}).get("deviceUsageAggregates") or {}
            out["total_minutes"] = ms_to_minutes(agg.get("totalScreenTime"))
            out["daily_average_minutes"] = ms_to_minutes(agg.get("dailyAverage"))
            out["devices"] = sorted((
                {"device": names.get(str(d.get("deviceId", "")).replace("g:", ""), d.get("deviceId")),
                 "minutes": ms_to_minutes(d.get("timeUsed"))}
                for d in agg.get("deviceAggregates", [])), key=lambda x: -(x["minutes"] or 0))
            if not agg:
                out["raw"] = report
        elif by == "app":
            report = await self.client.get("get_user_app_screentime_usage", USER_ID=k["id"], BEGIN_TIME=b,
                                           END_TIME=e, platform="ALL")
            apps = (report or {}).get("appActivity")
            if apps is None:
                out["raw"] = report
            else:
                out["apps"] = sorted((
                    {"app": a.get("displayName"), "app_id": a.get("appId"),
                     "minutes": ms_to_minutes(a.get("usage")),
                     "blocked": a.get("blockState") in ("Blocked", "BlockedAlways") or bool(a.get("isLegacyBlocked"))}
                    for a in apps), key=lambda x: -(x["minutes"] or 0))
                out["total_minutes"] = round(sum(a["minutes"] or 0 for a in out["apps"]), 1)
        else:
            raise ValueError("by must be 'device' or 'app'")
        return out

    async def schedule(self, kid: str) -> dict:
        k = await self.resolve_kid(kid)
        out: dict[str, Any] = {"kid": k["name"]}
        try:
            out["schedule"] = await self.client.get("get_schedule", USER_ID=k["id"], platform=SCHEDULE_PLAT_INFO)
        except HttpException as exc:
            out["schedule"] = None
            out["schedule_note"] = f"Could not read the limits schedule ({mask(exc)}); this endpoint is unofficial."
        overrides = await self.client.get("get_override_device_restrictions", USER_ID=k["id"], platform="ALL")
        lockable = (overrides or {}).get("lockablePlatforms", [])
        all_devices = next((p.get("overrides") or [] for p in lockable if p.get("appliesTo") == "AllDevices"), [])
        now = self._clock()
        out["platforms"] = [
            _platform_status(p.get("appliesTo"), p.get("overrides") or [], all_devices,
                             _find_platform_schedule(out["schedule"], p.get("appliesTo") or "")
                             if out["schedule"] is not None else None,
                             out["schedule"] is not None, now, self.settings.tz)
            for p in lockable
        ]
        return out

    async def web_activity(self, kid: str, start_date: str | None, end_date: str | None) -> dict:
        k = await self.resolve_kid(kid)
        start, end, b, e = self._range(start_date, end_date)
        data = await self.client.get("get_user_web_activity", USER_ID=k["id"], BEGIN_TIME=b, END_TIME=e,
                                     ALLOW_STATUS="All")
        return {"kid": k["name"], "start_date": start.isoformat(), "end_date": end.isoformat(),
                "note": "Raw response from an endpoint the library lists but does not wrap.", "activity": data}

    async def _pending_raw(self, use_cache: bool = True) -> list[dict]:
        data = await self.client.get("get_pending_requests", use_cache=use_cache)
        return list((data or {}).get("pendingRequests", []))

    async def pending(self) -> list[dict]:
        names = {k["id"]: k["name"] for k in await self.kids()}
        tz = self.settings.tz
        out = []
        for r in await self._pending_raw():
            item = {
                "request_id": _request_key(r),
                "kid": names.get(str(r.get("puid")), r.get("puid")),
                "type": r.get("type"),
                "platform": r.get("platform"),
                "app": r.get("appName") or r.get("displayName"),
                # requestedTime is when the kid asked, not an amount: Microsoft does not say how much
                # more time is wanted; the parent picks the minutes when approving.
                "asked_at": _local_iso(r.get("requestedTime"), tz) or _local_iso(r.get("lockTime"), tz),
                "locked_at": _local_iso(r.get("lockTime"), tz),
                "message": r.get("message"),
                "details": {k: v for k, v in r.items() if k not in ("id", "puid", "type", "platform")},
                "can_approve_here": r.get("type") == "DeviceScreenTime",
            }
            if isinstance(r.get("requestedTime"), (int, float)):
                item["requested_minutes"] = ms_to_minutes(r["requestedTime"])
            out.append(item)
        return out

    # ------------------------------------------------------------ two-step writes

    async def two_step(self, action: str, args: dict, confirm_token: str | None,
                       prepare: Callable[[], Awaitable[tuple[str, Callable[[], Awaitable[Any]]]]]) -> dict:
        """prepare() validates against current state and returns (preview text, executor)."""
        if not confirm_token:
            text, _ = await prepare()
            token = self.confirmations.issue(action, args)
            return {"status": "preview — nothing changed", "preview": text, "confirm_token": token,
                    "expires_in_seconds": int(self.confirmations.TTL),
                    "next": "To apply, call this tool again with the same arguments and this confirm_token."}
        self.confirmations.consume(confirm_token, action, args)
        text, execute = await prepare()  # re-check against current state before acting
        try:
            await execute()
        except Exception as exc:
            self._log_change(action, args, f"failed: {type(exc).__name__}")
            raise
        self._log_change(action, args, "done")
        return {"status": "done", "summary": text}

    async def set_daily_limit(self, kid: str, platform: str, minutes: int, days: str | list[str],
                              confirm_token: str | None) -> dict:
        args = {"kid": kid, "platform": platform, "minutes": minutes, "days": days}

        async def prepare():
            if not isinstance(minutes, int) or not 0 <= minutes <= 1440:
                raise ValueError("minutes must be a whole number from 0 to 1440")
            k = await self.resolve_kid(kid)
            plat = norm_platform(platform)
            day_list = expand_days(days)
            current = None
            try:
                current = _find_platform_schedule(
                    await self.client.get("get_schedule", use_cache=False, USER_ID=k["id"],
                                          platform=SCHEDULE_PLAT_INFO), plat)
            except HttpException:
                pass
            restrictions, notes = {}, []
            for d in day_list:
                existing = _day_restriction(current, d) if current else None
                intervals = [AllottedInterval(i["begin"], i["end"]) for i in (existing or {}).get("allottedIntervals", [])
                             if isinstance(i, dict) and "begin" in i and "end" in i]
                restrictions[DayOfWeek(d)] = DailyRestriction(minutes_to_ms(minutes), intervals)
                if existing and existing.get("allowance") is not None:
                    notes.append(f"{d.title()} was {_fmt_minutes(ms_to_minutes(existing['allowance']))}")
            text = (f"Set {k['name']}'s {plat} daily screen time limit to {_fmt_minutes(minutes)} on "
                    f"{', '.join(d.title() for d in day_list)}.")
            if notes:
                text += " Currently: " + "; ".join(notes) + ". Allowed time windows on those days are kept."
            elif current is None:
                text += (" The current schedule could not be read, so existing allowed time windows for those days"
                         " are not sent and may be reset by Microsoft.")
            target = {"Desktop": OverrideTarget.DESKTOP, "Xbox": OverrideTarget.XBOX, "Mobile": OverrideTarget.MOBILE}[plat]
            sched = DeviceLimitsSchedule(platform=target, daily_restrictions=restrictions)

            async def execute():
                body = sched.to_dict()
                body["time"] = datetime.now(self.settings.tz).strftime("%Y-%m-%dT%H:%M:%S%z")
                await self.client.write(lambda api: api.async_update_schedule(user_id=k["id"], body=body))

            return text, execute

        return await self.two_step("set_daily_limit", args, confirm_token, prepare)

    async def _find_request(self, request_id: str) -> tuple[dict, str]:
        """Find a pending request in a fresh lookup by the stable id from list_pending_requests.

        Microsoft's own id changes on every fetch, so match by _request_key; Microsoft's id of this
        same lookup is still accepted. The returned dict carries this lookup's Microsoft id, which is
        what an approve or deny must send.
        """
        matches = [r for r in await self._pending_raw(use_cache=False)
                   if request_id in (_request_key(r), str(r.get("id")))]
        if len(matches) > 1:
            raise ValueError(f"More than one pending request matches {request_id!r}; use the Family Safety app.")
        if matches:
            names = {k["id"]: k["name"] for k in await self.kids()}
            return matches[0], names.get(str(matches[0].get("puid")), "a family member")
        raise ValueError(f"No pending request with id {request_id!r} (it may have been handled or expired).")

    async def approve_request(self, request_id: str, minutes: int, confirm_token: str | None) -> dict:
        args = {"request_id": request_id, "minutes": minutes}

        async def prepare():
            if not isinstance(minutes, int) or not 1 <= minutes <= 720:
                raise ValueError("minutes must be a whole number from 1 to 720")
            req, name = await self._find_request(request_id)
            if req.get("type") != "DeviceScreenTime":
                raise ValueError(f"Requests of type {req.get('type')!r} cannot be approved here; use the Family Safety app.")
            ms = minutes_to_ms(minutes)
            text = f"Approve {name}'s request for more screen time on {req.get('platform') or 'their device'}: give {_fmt_minutes(minutes)} more."

            async def execute():
                # The API takes the extension in milliseconds.
                await self.client.write(lambda api: api.async_process_pending_request(req, True, ms))

            return text, execute

        return await self.two_step("approve_request", args, confirm_token, prepare)

    async def deny_request(self, request_id: str, confirm_token: str | None) -> dict:
        args = {"request_id": request_id}

        async def prepare():
            req, name = await self._find_request(request_id)
            if req.get("type") != "DeviceScreenTime":
                raise ValueError(f"Requests of type {req.get('type')!r} cannot be denied here; use the Family Safety app.")
            text = f"Deny {name}'s request for more screen time on {req.get('platform') or 'their device'}."

            async def execute():
                await self.client.write(lambda api: api.async_process_pending_request(req, False))

            return text, execute

        return await self.two_step("deny_request", args, confirm_token, prepare)

    async def _find_app(self, k: dict, app: str) -> dict:
        today = datetime.now(self.settings.tz).date()
        b, e = api_range(today - timedelta(days=30), today, self.settings.tz)
        report = await self.client.get("get_user_app_screentime_usage", use_cache=False, USER_ID=k["id"],
                                       BEGIN_TIME=b, END_TIME=e, platform="ALL")
        apps = (report or {}).get("appActivity", [])
        want = app.strip().lower()
        exact = [a for a in apps if want in (str(a.get("appId", "")).lower(), str(a.get("displayName", "")).lower())]
        matches = exact or [a for a in apps if want in str(a.get("displayName", "")).lower()]
        if len(matches) == 1:
            return matches[0]
        if not matches:
            raise ValueError(f"{k['name']} has not used an app matching {app!r} in the last 30 days.")
        raise ValueError("More than one app matches: " + "; ".join(
            f"{a.get('displayName')} ({a.get('appId')})" for a in matches[:10]) + ". Use the exact name or app id.")

    async def _set_app_block(self, action: str, kid: str, app: str, block: bool, confirm_token: str | None) -> dict:
        args = {"kid": kid, "app": app}

        async def prepare():
            k = await self.resolve_kid(kid)
            a = await self._find_app(k, app)
            verb = "Block" if block else "Unblock"
            text = f"{verb} {a.get('displayName')} ({a.get('appId')}) for {k['name']}."
            if block:
                text += " It stays blocked until you unblock it."

            async def execute():
                obj = Application(None, k["id"])
                obj.app_id = a.get("appId")

                async def go(api):
                    obj._api = api
                    await (obj.block_app() if block else obj.unblock_app())

                await self.client.write(go)

            return text, execute

        return await self.two_step(action, args, confirm_token, prepare)

    async def block_app(self, kid: str, app: str, confirm_token: str | None) -> dict:
        return await self._set_app_block("block_app", kid, app, True, confirm_token)

    async def unblock_app(self, kid: str, app: str, confirm_token: str | None) -> dict:
        return await self._set_app_block("unblock_app", kid, app, False, confirm_token)
