# Security review: pyfamilysafety (fork of 2.0.0)

This covers the library in this repository, which the server in this folder imports directly.
It is upstream `pyfamilysafety` 2.0.0, reviewed in full on 2026-12-05 before any server code was
written, plus the fixes made in this fork (commit
`306b26f74fb2aa50fe55add72523e29736926fca`, version `2.0.0+jorgeper.1`).

## Verdict

**Safe to use.** Every line of upstream 2.0.0 was read. It talks only to Microsoft
(`login.live.com` and `mobileaggregator.family.microsoft.com`), sends tokens nowhere else, has no
telemetry, runs nothing at install time, and uses no `eval`, `exec`, `pickle`, `subprocess` or
dynamic imports. The published PyPI files match the GitHub source for tag `2.0.0`.

Upstream had one real security problem: it logged the **whole token response, including the
access and refresh tokens, at DEBUG level**. It also failed silently when Microsoft refused a
refresh, and granted a tenth of the requested extra time on approvals. This fork fixes those
and two smaller bugs at the root, with tests. The server keeps its own host allowlist and log
masking as defence in depth.

## What was reviewed

| Item | Value |
|---|---|
| Upstream | github.com/pantherale0/pyfamilysafety, tag `2.0.0` = commit `ab52e2ceabef8d12f9f354fe52f244e7aaad854f` (MIT) |
| PyPI wheel | `pyfamilysafety-2.0.0-py3-none-any.whl`, sha256 `4bc2639f52d86ced135ff18bdffae1c79190dc2a81dabfbf34a20669cae65445` |
| PyPI sdist | `pyfamilysafety-2.0.0.tar.gz`, sha256 `0977620af36e89fca83d00c36a7bdfdca93a3b7ad2446cd7dab820c16c95cf06` |
| Code read | all 14 modules, about 1,000 lines: `__init__`, `api`, `account`, `application`, `authenticator/__init__`, `authenticator/const`, `const`, `device`, `enum`, `exceptions`, `helpers`, `schedule`, `utils`, `_version` |
| Fork | fixes made on top of tag `2.0.0` in one commit (`306b26f`), all read and tested, then merged into `main` |

## Provenance: PyPI matches GitHub

- Both PyPI files matched the SHA-256 PyPI publishes, and the wheel's `RECORD` hashes match.
- Every `.py` file in the wheel is identical to the sdist and to the GitHub tag (after normalising
  line endings), except `_version.py`, which upstream's `release.yml` rewrites from the tag
  before publishing. Expected.
- PyPI has no provenance attestation for this upload, so the build could not be proven to come
  from CI; the byte comparison is what establishes it.
- The server no longer uses the PyPI package at all: it imports the library from this checkout,
  so what runs is exactly the reviewed source in this repo.

## Install time

The library is not installed: it is imported from the repo root, so no `setup.py` runs. Its
`setup.py` only reads `README.md` and `_version.py` and calls `setuptools.setup` anyway. The fork
removed the console-script entry point, which pointed at a `main` that does not exist. Every
other dependency is installed from wheels pinned by hash (`requirements.txt`, `--require-hashes
--no-deps`).

## Network: where it talks

All URLs are constants:

- `https://login.live.com/oauth20_token.srf`: code-for-token exchange and token refresh.
- `https://mobileaggregator.family.microsoft.com/api/...`: 21 endpoints in `const.ENDPOINTS`.

No other host appears in the code. URL path parts are filled with `str.format` from ids that come
from Microsoft's responses or the caller. Requests go through the `aiohttp.ClientSession` the
caller passes in. aiohttp drops `Authorization` on cross-origin redirects, and the server refuses
any request or redirect to any other host (see "Defence in depth").

## Tokens

- **What it sends:** OAuth form to `login.live.com` with `client_id=000000000004893A` (the Family
  Safety Android app's public client id), `scope=service::familymobile.microsoft.com::MBI_SSL`,
  `redirect_uri=https://login.live.com/oauth20_desktop.srf`. API calls send
  `Authorization: MSAuth1.0 usertoken="<access token>", type="MSACT"`.
- **User agents:** it presents itself as the Android app (`Family Safety-prod/(v 2.0.6.1139)
  Android/33 google/Pixel 4 XL`, a Chrome-on-Pixel string for sign-in, and
  `X-Requested-With: com.microsoft.familysafety`). That is how it works at all, and it means the
  use is unofficial: Microsoft could block it at any time.
- **Storage:** tokens live only in memory on the `Authenticator`. The library writes nothing to
  disk. The server keeps the refresh token in Windows Credential Manager.
- **Logging:** upstream's `perform_refresh` had `_LOGGER.debug(">> Token response value %s",
  tokens)`, logging both tokens. **Removed in the fork**, along with a line in the sample
  `test.py` that logged the refresh token. Remaining debug lines log endpoint names, URLs (no
  tokens) and status codes.
- **Refused refresh:** upstream did not raise when Microsoft refused a refresh, and kept using the
  old token. **The fork raises `TokenRefreshError`** (a subclass of `Unauthorized`, with the HTTP
  status and OAuth error code but no token). It also clears the stale access token, and handles
  a non-JSON error page instead of raising `ContentTypeError`.

## Dangerous code

None. No `eval`, `exec`, `compile`, `pickle`, `marshal`, `subprocess`, `os.system`, `importlib`,
`__import__`, file writes, environment reads or sockets. Imports are only the standard library,
`aiohttp` and `dateutil`. Callbacks only run functions the caller registers; the server registers
none.

## Bugs fixed in the fork

| Bug in upstream 2.0.0 | Fix | Test |
|---|---|---|
| Full token response logged at DEBUG | line removed | yes |
| Refused refresh fails silently | `TokenRefreshError` raised, stale token cleared | yes |
| `approve_pending_request` converts seconds with ×100 (a tenth of the time) | ×1000 | yes |
| `access_token_expired` raises `TypeError` before the first sign-in | returns True | yes |
| `_update_device_blocked` used `finally: pass`, so a missing field raised | catches `IndexError`/`TypeError` | yes |
| Console script pointing at a non-existent `main` | removed | — |

The library has 11 tests for these (`tests/test_fixes.py`); the server has 21 more.

Still open, not fixed because it could not be checked without the live service:
`Application.block_app` sends `"blocked": False` alongside `"blockState": "BlockedAlways"`;
probably `blockState` is the field that counts.

## Dependencies

The library needs `aiohttp` and `python-dateutil` (no upper bounds upstream). Both are pinned here
to exact versions with hashes, so nothing newer arrives unreviewed.

| Package | Role | Notes |
|---|---|---|
| aiohttp 3.14.5 (+ aiohappyeyeballs, aiosignal, attrs, frozenlist, multidict, propcache, yarl, idna) | HTTP client for every request | Widely used, maintained by aio-libs. `trust_env` is off, so proxy variables are not read. |
| python-dateutil 4.0.0 | timezone helpers | No network. |

The server's own dependencies, also pinned: `mcp` 2.3.0 (official MCP SDK; brings pydantic,
starlette, uvicorn, httpx2 and others for HTTP transports this server does not start, plus
`opentelemetry-api`, a no-op without an exporter, none installed), and `keyring` 25.7.0 (Windows
Credential Manager via `pywin32-ctypes`). These were reviewed for role, not line by line.

## Defence in depth in the server

Kept although the fork fixes the root causes:

1. **Host allowlist:** the HTTP session refuses, before connecting, any request or redirect to a
   host other than `login.live.com` and `mobileaggregator.family.microsoft.com`. Tested.
2. **Log masking:** every log handler masks known secrets and token-shaped strings; `aiohttp`
   logs are held at WARNING. A test runs the real refresh code at DEBUG and checks no token
   appears.
3. **Re-login errors:** a refused refresh or a 401 becomes "Re-login needed: run login.py".
   Rotated refresh tokens are written back to Credential Manager.
4. **Approve time:** the server sends minutes × 60,000 ms itself through the lower-level call.

## Sign-in (login.py)

Microsoft's `oauth20_desktop.srf` page now hides the code from the address bar (`?removed=true`).
`browser_login.py` gets the code from inside the browser instead. It was written for this repo
(about 200 lines, standard library plus aiohttp), with no new dependency.

- **Browser:** it starts the installed Edge (or Chrome) with a new temporary profile, so it
  never touches the person's own profile, cookies or extensions. The profile is deleted
  afterwards, and if the browser does not exit, its process tree is ended by process id.
- **DevTools endpoint:** bound to `127.0.0.1` on a random port, and open only during the sign-in.
  While it is open, another local program running as the same user could connect to it. That
  program could already read the user's Credential Manager entries, so this adds no new access.
- **Which requests are paused:** only `https://login.live.com/oauth20_desktop.srf*`, before the
  request is sent. The code is read from the URL, checked for https, host and path, and the
  browser is answered with a local "Signed in" page.
- **Where the code goes:** only to `login.live.com/oauth20_token.srf`, through the
  allowlisted session.
- **Disclosure:** neither the code nor the token is printed, logged or written to disk.
- **Tests:** headless Edge runs against a local page that redirects to that URL. The test shows
  the code is caught and an error redirect is reported. Microsoft is never contacted.

The manual fallback (`--manual`) asks for the request URL from DevTools. It accepts only an
https `login.live.com/oauth20_desktop.srf` URL with `code=`, and reads it with hidden input.

## Not verified

- Nothing was sent to Microsoft; neither the fork nor the server has been tried against the
  live service.
- `get_web_activity` uses an endpoint the library lists but never calls, with `allowStatus=All`
  from its docs. It may fail or return an unexpected shape.
- Whether Microsoft keeps a day's allowed time windows when a limit is PATCHed without them.
  `set_daily_limit` re-sends the existing windows when it can read them and says so in its preview.
- Whether the limits PATCH accepts `appliesTo: "Desktop"`, given the read names that platform
  `"Windows"` (writes were not tried).

### Schedule read fixed (2026-12-06)

`get_schedule` failed with HTTP 400 because the server's own GET on
`/v4/devicelimits/schedules/{id}` sent no `Plat-Info` header and no `time` query parameter;
Microsoft requires both (checked live, read-only: no header gives "The platformInfo field is
required", `Plat-Info: ALL` gives a different 400, and no `time` gives "Invalid Payload or Query
Parameter"). The server now uses the library's `get_schedule` with `Plat-Info: Windows`, the
library URL-encodes the `time` value (a `+hhmm` offset would otherwise be read as a space), and
`set_daily_limit` treats Desktop and Windows as the same platform when reading the current
schedule. No new hosts or endpoints.

## Taking upstream changes

Read every upstream change to `pyfamilysafety/` and `setup.py` before merging (see README), check
it again for hosts, token handling, logging, install-time code and dangerous calls, and record
what was reviewed here.

### Reviewed upstream changes

- 2026-12-05, merged into the fork's `main`: `fd0bb2a` "Added support for loading current
  schedules" (via PR #42). Adds a `get_schedule` GET on the existing
  `{BASE_URL}/v4/devicelimits/schedules/{USER_ID}` path, `DeviceLimitsSchedule.from_dict`, an
  `Account.to_json` debug helper (skips private fields, so no API or token object), and a
  `CURRENT_TIME` value passed to every request's URL formatting. No new hosts, no dangerous
  calls, nothing new logged except account data in the sample `test.py`. Confirms the schedule
  GET path the server already uses. Both test suites pass after the merge.
