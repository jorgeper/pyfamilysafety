"""Microsoft Family Safety MCP server (stdio only).

Run by an MCP client:  .venv\\Scripts\\python.exe server.py
Sign in first with:    .venv\\Scripts\\python.exe login.py
"""

from __future__ import annotations

import functools
import logging
from typing import Literal

from fs_core import ConfirmationError, HostNotAllowed, ReloginNeeded, TokenStore, load_settings, mask, setup_logging
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pyfamilysafety.exceptions import HttpException

from family import FamilyClient, FamilyService

log = setup_logging()

INSTRUCTIONS = (
    "Reads and changes Microsoft Family Safety screen-time settings for the user's kids. "
    "Every change tool works in two steps: call it without confirm_token to get a plain-English preview, "
    "show that preview to the user and get their explicit yes, then call again with the same arguments "
    "and the confirm_token. Never confirm on the user's behalf."
)

mcp = MCPServer("family-safety", instructions=INSTRUCTIONS)
_service: FamilyService | None = None


def service() -> FamilyService:
    global _service
    if _service is None:
        _service = FamilyService(FamilyClient(TokenStore()), load_settings())
    return _service


def tool_errors(fn):
    """Turn failures into clear tool errors; never let a token reach the client."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except ReloginNeeded as exc:
            raise ToolError(str(exc)) from None
        except (ConfirmationError, ValueError) as exc:
            raise ToolError(mask(exc)) from None
        except HostNotAllowed as exc:
            log.error("Blocked network access: %s", exc)
            raise ToolError(mask(exc)) from None
        except HttpException as exc:
            log.warning("Family Safety API error in %s: %s", fn.__name__, exc)
            raise ToolError(f"Family Safety API error: {mask(exc)}") from None
        except Exception as exc:  # noqa: BLE001
            log.exception("Unexpected error in %s", fn.__name__)
            raise ToolError(f"Unexpected error: {type(exc).__name__}: {mask(exc)}") from None
    return wrapper


# ---------------------------------------------------------------- read tools

@mcp.tool()
@tool_errors
async def list_kids() -> list[dict]:
    """List family members with Family Safety turned on (name, nickname, role, id)."""
    return await service().kids()


@mcp.tool()
@tool_errors
async def get_screen_time(kid: str, start_date: str | None = None, end_date: str | None = None,
                          by: Literal["device", "app"] = "device") -> dict:
    """Screen time for one kid, in minutes, broken down by device or by app.

    kid: name, nickname or id. Dates are YYYY-MM-DD in the configured timezone; both default to today.
    Range is at most 31 days.
    """
    return await service().screen_time(kid, start_date, end_date, by)


@mcp.tool()
@tool_errors
async def get_schedule(kid: str) -> dict:
    """A kid's device screen-time limits schedule (per platform) and, per platform, whether it is usable now.

    platforms[]: blocked_now (true/false, or null if unknown), reason, today's limit/used/left minutes,
    and allowed_until when a parent granted extra time (or blocked_until when a parent blocked it).
    """
    return await service().schedule(kid)


@mcp.tool()
@tool_errors
async def get_web_activity(kid: str, start_date: str | None = None, end_date: str | None = None) -> dict:
    """Websites a kid visited (Microsoft Edge activity), as Microsoft reports it. Dates YYYY-MM-DD; default today."""
    return await service().web_activity(kid, start_date, end_date)


@mcp.tool()
@tool_errors
async def list_pending_requests() -> list[dict]:
    """Requests from kids waiting for a parent's answer, such as asking for more screen time.

    Each has a request_id that stays valid while the request is pending (pass it to approve_request or
    deny_request), the kid, platform, app, and asked_at (when they asked, local time). A device
    request does not say how much time the kid wants; the parent chooses the minutes when approving.
    """
    return await service().pending()


# ---------------------------------------------------------------- write tools (two-step)

@mcp.tool()
@tool_errors
async def set_daily_limit(kid: str, platform: Literal["Desktop", "Xbox", "Mobile"], minutes: int,
                          days: str = "all", confirm_token: str | None = None) -> dict:
    """Set a kid's daily screen-time allowance for a platform.

    days: 'all', 'weekdays', 'weekends', or names like 'saturday,sunday'. minutes: 0-1440.
    First call (no confirm_token) changes nothing and returns a preview and confirm_token.
    Show the preview to the user; only after they say yes, call again with identical arguments plus confirm_token.
    """
    return await service().set_daily_limit(kid, platform, minutes, days, confirm_token)


@mcp.tool()
@tool_errors
async def approve_request(request_id: str, minutes: int, confirm_token: str | None = None) -> dict:
    """Approve a pending screen-time request, granting this many extra minutes (1-720).

    Two steps: without confirm_token you get a preview; call again with it after the user agrees.
    """
    return await service().approve_request(request_id, minutes, confirm_token)


@mcp.tool()
@tool_errors
async def deny_request(request_id: str, confirm_token: str | None = None) -> dict:
    """Deny a pending screen-time request. Two steps: preview first, then confirm with confirm_token."""
    return await service().deny_request(request_id, confirm_token)


@mcp.tool()
@tool_errors
async def block_app(kid: str, app: str, confirm_token: str | None = None) -> dict:
    """Block an app or game for a kid (it must appear in their last 30 days of activity).

    app: display name or app id. Two steps: preview first, then confirm with confirm_token.
    """
    return await service().block_app(kid, app, confirm_token)


@mcp.tool()
@tool_errors
async def unblock_app(kid: str, app: str, confirm_token: str | None = None) -> dict:
    """Unblock an app or game for a kid. Two steps: preview first, then confirm with confirm_token."""
    return await service().unblock_app(kid, app, confirm_token)


if __name__ == "__main__":
    log.info("Starting family-safety MCP server (stdio)")
    mcp.run("stdio")
