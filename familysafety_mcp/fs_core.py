"""Shared pieces for the Family Safety MCP server and login script.

Secrets live only in Windows Credential Manager (via keyring). Nothing here
prints or returns a token; logs pass through a masking filter.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta, tzinfo
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote_plus
from zoneinfo import ZoneInfo

import aiohttp
from yarl import URL

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
# Use the pyfamilysafety in this repo checkout, not an installed copy.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

LOG_DIR = HERE / "logs"
CONFIG_PATH = HERE / "config.json"

KEYRING_SERVICE = "familysafety-mcp"
KEYRING_USER = "refresh_token"

# The only hosts this server or the library may reach.
ALLOWED_HOSTS = frozenset({"login.live.com", "mobileaggregator.family.microsoft.com"})

RELOGIN_MESSAGE = (
    "Re-login needed: run login.py in the family-safety folder, then try again "
    "(the saved Microsoft sign-in is missing, expired or revoked)."
)

PLATFORMS = {"desktop": "Desktop", "xbox": "Xbox", "mobile": "Mobile"}
DAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


class ReloginNeeded(Exception):
    def __init__(self) -> None:
        super().__init__(RELOGIN_MESSAGE)


class HostNotAllowed(Exception):
    pass


# ---------------------------------------------------------------- masking

_TOKEN_LIKE = re.compile(r"[A-Za-z0-9_\-\.\*!\$%=+/~]{60,}")
_TOKEN_FIELDS = re.compile(
    r"""(?i)(["']?(?:access_token|refresh_token|id_token|code|usertoken|authorization)["']?\s*[:=]\s*["']?)([^"',&\s}]+)"""
)
_known_secrets: set[str] = set()


def remember_secret(value: str | None) -> None:
    """Register a secret so it is masked wherever it shows up later."""
    if value and len(value) >= 8:
        _known_secrets.add(value)


def mask(text: Any) -> str:
    s = str(text)
    for secret in sorted(_known_secrets, key=len, reverse=True):
        s = s.replace(secret, "***")
    s = _TOKEN_FIELDS.sub(lambda m: m.group(1) + "***", s)
    return _TOKEN_LIKE.sub(lambda m: m.group(0)[:4] + "***", s)


class MaskingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = mask(record.getMessage())
        record.args = None
        return True


def setup_logging(to_file: bool = True) -> logging.Logger:
    """Configure logging. Never writes to stdout (stdout carries MCP traffic)."""
    logging.getLogger("aiohttp").setLevel(logging.WARNING)
    log = logging.getLogger("familysafety_mcp")
    log.setLevel(logging.INFO)
    if to_file and not log.handlers:
        LOG_DIR.mkdir(exist_ok=True)
        handler = logging.FileHandler(LOG_DIR / "server.log", encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
        handler.addFilter(MaskingFilter())
        root = logging.getLogger()
        root.addHandler(handler)
        root.setLevel(logging.WARNING)
    for h in logging.getLogger().handlers:
        if not any(isinstance(f, MaskingFilter) for f in h.filters):
            h.addFilter(MaskingFilter())
    return log


def log_change(action: str, details: dict, result: str, path: Path | None = None) -> None:
    """Append one line per change to logs/changes.log. No secrets go in."""
    path = path or (LOG_DIR / "changes.log")
    path.parent.mkdir(exist_ok=True)
    entry = {"time": datetime.now().astimezone().isoformat(timespec="seconds"),
             "action": action, "details": details, "result": result}
    with open(path, "a", encoding="utf-8") as f:
        f.write(mask(json.dumps(entry, ensure_ascii=False)) + "\n")


# ---------------------------------------------------------------- config

@dataclass
class Settings:
    nicknames: dict[str, str]
    timezone: str | None

    @property
    def tz(self) -> tzinfo:
        if self.timezone:
            return ZoneInfo(self.timezone)
        return datetime.now().astimezone().tzinfo


def load_settings(path: Path = CONFIG_PATH) -> Settings:
    data: dict = {}
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
    nick = {str(k).lower(): str(v) for k, v in (data.get("nicknames") or {}).items()}
    return Settings(nicknames=nick, timezone=data.get("timezone"))


# ---------------------------------------------------------------- keyring

class TokenStore:
    def __init__(self, backend=None) -> None:
        if backend is None:
            import keyring as backend  # noqa: N813
        self._kr = backend

    def load(self) -> str | None:
        token = self._kr.get_password(KEYRING_SERVICE, KEYRING_USER)
        remember_secret(token)
        return token

    def save(self, token: str) -> None:
        remember_secret(token)
        self._kr.set_password(KEYRING_SERVICE, KEYRING_USER, token)


# ---------------------------------------------------------------- HTTP session

def _host_guard() -> aiohttp.TraceConfig:
    tc = aiohttp.TraceConfig()

    async def on_start(session, ctx, params):
        if params.url.host not in ALLOWED_HOSTS:
            raise HostNotAllowed(f"Blocked request to {params.url.host}")

    async def on_redirect(session, ctx, params):
        location = params.response.headers.get("Location", "")
        target = params.url.join(URL(location)) if location else params.url
        if target.host not in ALLOWED_HOSTS:
            raise HostNotAllowed(f"Blocked redirect to {target.host}")

    tc.on_request_start.append(on_start)
    tc.on_request_redirect.append(on_redirect)
    return tc


def make_session() -> aiohttp.ClientSession:
    """A session that can only talk to Microsoft's sign-in and Family Safety hosts."""
    return aiohttp.ClientSession(
        trace_configs=[_host_guard()],
        trust_env=False,
        timeout=aiohttp.ClientTimeout(total=30),
    )


# ---------------------------------------------------------------- confirmations

class ConfirmationError(Exception):
    pass


class ConfirmationStore:
    """Two-step confirmation: preview issues a token bound to the exact arguments."""

    TTL = 300.0

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._pending: dict[str, tuple[str, str, float]] = {}

    @staticmethod
    def _fingerprint(action: str, args: dict) -> str:
        canon = json.dumps({"action": action, "args": args}, sort_keys=True, default=str)
        return hashlib.sha256(canon.encode()).hexdigest()

    def issue(self, action: str, args: dict) -> str:
        now = self._clock()
        self._pending = {k: v for k, v in self._pending.items() if v[2] > now}
        token = secrets.token_urlsafe(12)
        self._pending[token] = (action, self._fingerprint(action, args), now + self.TTL)
        return token

    def consume(self, token: str, action: str, args: dict) -> None:
        entry = self._pending.pop(token, None)  # single use, whatever happens next
        if entry is None:
            raise ConfirmationError("Unknown or already used confirm_token. Call again without it for a new preview.")
        t_action, fp, expires = entry
        if self._clock() > expires:
            raise ConfirmationError("confirm_token expired (5 minutes). Call again without it for a new preview.")
        if t_action != action or fp != self._fingerprint(action, args):
            raise ConfirmationError("confirm_token does not match these arguments. Nothing was changed; ask for a new preview.")


# ---------------------------------------------------------------- small helpers

def minutes_to_ms(minutes: float) -> int:
    """Milliseconds, as the Family Safety API expects (the library's approve uses x100 by mistake)."""
    return int(round(minutes * 60 * 1000))


def ms_to_minutes(ms: Any) -> float | None:
    if ms is None:
        return None
    return round(float(ms) / 60000, 1)


def parse_date(value: str | None, default: date) -> date:
    if not value:
        return default
    return date.fromisoformat(value)


def api_range(start: date, end: date, tz: tzinfo) -> tuple[str, str]:
    """Format a date range the way the mobile API wants it (local offset, url-encoded)."""
    if end < start:
        raise ValueError("end_date is before start_date")
    if (end - start) > timedelta(days=31):
        raise ValueError("Date range is limited to 31 days")
    b = datetime.combine(start, dtime(0, 0, 0), tzinfo=tz)
    e = datetime.combine(end, dtime(23, 59, 59), tzinfo=tz)
    fmt = "%Y-%m-%dT%H:%M:%S%z"
    return quote_plus(b.strftime(fmt)), quote_plus(e.strftime(fmt))


def expand_days(days: str | list[str]) -> list[str]:
    if isinstance(days, str):
        key = days.strip().lower()
        if key in ("all", "every day", "everyday"):
            return list(DAYS)
        if key == "weekdays":
            return DAYS[:5]
        if key == "weekends":
            return DAYS[5:]
        days = [d for d in re.split(r"[,\s]+", key) if d]
    out = []
    for d in days:
        d = d.strip().lower()
        match = [x for x in DAYS if x.startswith(d[:3])] if len(d) >= 3 else []
        if len(match) != 1:
            raise ValueError(f"Unknown day: {d!r}")
        if match[0] not in out:
            out.append(match[0])
    return sorted(out, key=DAYS.index)


def norm_platform(platform: str) -> str:
    p = PLATFORMS.get(platform.strip().lower())
    if not p:
        raise ValueError("platform must be one of: Desktop, Xbox, Mobile")
    return p


class TTLCache:
    def __init__(self, ttl: float = 60.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.ttl, self._clock, self._data = ttl, clock, {}

    def get(self, key):
        hit = self._data.get(key)
        if hit and hit[0] > self._clock():
            return hit[1]
        self._data.pop(key, None)
        return None

    def put(self, key, value) -> None:
        self._data[key] = (self._clock() + self.ttl, value)

    def clear(self) -> None:
        self._data.clear()
