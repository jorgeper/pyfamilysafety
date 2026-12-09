# Family Safety MCP server

A local MCP server that lets an AI assistant read and change Microsoft Family Safety screen-time
settings for your kids. It runs on this PC over stdio only (no network port) and talks only to
Microsoft.

There is no official Family Safety API. The server uses the `pyfamilysafety` library in this
repository (a fork of [pantherale0/pyfamilysafety](https://github.com/pantherale0/pyfamilysafety)
2.0.0 with security and correctness fixes), which calls the private API of the Family Safety mobile
app. Microsoft can change or block that at any time. Read [security-review.md](security-review.md)
for what the library does and what the fork fixed.

## Tools

| Tool | What it does |
|---|---|
| `list_kids` | Family members with Family Safety on |
| `get_screen_time(kid, start_date, end_date, by)` | Minutes used, by `device` or `app`; dates `YYYY-MM-DD`, default today, at most 31 days |
| `get_schedule(kid)` | Daily limits per platform and whether each platform is usable now: today's limit, used and left minutes, and extra time granted or a parent's block |
| `get_web_activity(kid, start_date, end_date)` | Websites visited, as Microsoft reports them (raw) |
| `list_pending_requests` | Requests waiting for you, such as "more time please", with when they were asked |
| `set_daily_limit(kid, platform, minutes, days)` | Daily allowance for Desktop, Xbox or Mobile on `all`, `weekdays`, `weekends` or named days |
| `approve_request(request_id, minutes)` | Grant extra screen time for a request |
| `deny_request(request_id)` | Say no to a request |
| `block_app(kid, app)` / `unblock_app(kid, app)` | Block or unblock an app or game the kid used in the last 30 days |

A kid can be named by first name, full name, id, or a nickname from `config.json`.

Microsoft gives a pending request a new id every time it is fetched, so `list_pending_requests`
returns its own `request_id`, built from what stays the same (kid, type, platform, app and the
times it was asked). Approve and deny look the request up again and send Microsoft's current id.

**Every change takes two calls.** The first changes nothing: it returns a plain-English preview
and a `confirm_token`. Only a second call with the same arguments and that token acts. The token
is single-use, expires after 5 minutes, and is bound to those exact arguments; the server checks
the current state again before acting. Each change is written to `logs/changes.log` (no secrets).

Reads are cached for one minute and any change clears the cache. The server never polls on its own.

## How the library is found

The server imports `pyfamilysafety` from this repository's root (`..\pyfamilysafety`): `fs_core.py`
puts the repo root first on `sys.path`. So the server always runs exactly the library code in this
checkout, with no version pin between them, and the library is not installed into the venv.

Everything else is installed from PyPI, pinned to exact versions with hashes in
`requirements.txt`, including the library's own dependencies (`aiohttp`, `python-dateutil`).
`--require-hashes` cannot hash a local folder or a git URL, which is why the library is loaded
from the checkout instead of being installed.

## Setup

Needs Python 3.12 on Windows. In PowerShell:

```powershell
cd Z:\src\pyfamilysafety\familysafety_mcp
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --require-hashes --no-deps -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests
```

`--require-hashes` makes pip refuse any file whose hash is not in `requirements.txt`, and
`--no-deps` stops it from pulling anything not listed.

The library's own tests run from the repo root with the same venv:

```powershell
cd Z:\src\pyfamilysafety
.\familysafety_mcp\.venv\Scripts\python.exe -m unittest discover -s tests
```

Optional: copy `config.example.json` to `config.json` for nicknames and a timezone (an IANA name;
without one the PC's timezone is used). It holds no secrets and is not committed.

## Sign in (once)

```powershell
.\.venv\Scripts\python.exe login.py
```

It opens Microsoft's sign-in page in a separate Edge window (Chrome if Edge is missing). That
window uses a fresh, temporary profile, so your usual browser's sign-ins and extensions are not
involved. Sign in with the parent account that manages your family (2FA works as usual). When
Microsoft redirects to `oauth20_desktop.srf`, login.py catches the code from that request before
it leaves the browser. The window then shows "Signed in" and closes, and its profile is deleted.
Nothing has to be copied.

Why: Microsoft's `oauth20_desktop.srf` page now replaces `code=` in the address bar with
`?removed=true` once it loads, so copying the address no longer works.

How it works: login.py starts the browser with its DevTools protocol on `127.0.0.1` only, on a
random port, for the few minutes of the sign-in. It pauses only requests to
`https://login.live.com/oauth20_desktop.srf*`. No new package is needed (it uses aiohttp, already
pinned). The code and the token are never printed, logged or written to disk. The refresh token
goes only into Windows Credential Manager under `familysafety-mcp`. The server saves the rotated
token each time it refreshes.

**Manual fallback** (`login.py --manual`, for example if the driven window does not work):

1. Run `.\.venv\Scripts\python.exe login.py --manual`. It opens the sign-in page in your usual
   browser.
2. Before signing in, press F12, open the **Network** tab and tick **Preserve log**.
3. Sign in. You land on the "page that is not normally shown" (`?removed=true`).
4. In the Network tab, filter for `oauth20_desktop` and right-click the first request (its URL
   has `code=`). Choose **Copy > Copy URL**.
5. Paste it into the terminal (the input is hidden). A pasted `removed=true` address is refused
   with a hint.

Do this within a few minutes, because the code expires quickly. If you still get
`removed=true` with no code anywhere, use a private window so no existing Microsoft session
interferes.

If a tool answers "Re-login needed: run login.py", the sign-in has expired or been revoked: run
`login.py` again. To sign out, delete the `familysafety-mcp` entry in Credential Manager
(Windows Credentials) or run
`.\.venv\Scripts\python.exe -c "import keyring; keyring.delete_password('familysafety-mcp','refresh_token')"`.

## Register it with an MCP client

The command is this folder's venv Python running `server.py`, with full paths.

**Claude Code**

```powershell
claude mcp add family-safety --scope user -- Z:\src\pyfamilysafety\familysafety_mcp\.venv\Scripts\python.exe Z:\src\pyfamilysafety\familysafety_mcp\server.py
```

**Copilot CLI**: run `/mcp add` in a session, or add to `~/.copilot/mcp-config.json`:

```json
{
  "mcpServers": {
    "family-safety": {
      "type": "local",
      "command": "Z:\\src\\pyfamilysafety\\familysafety_mcp\\.venv\\Scripts\\python.exe",
      "args": ["Z:\\src\\pyfamilysafety\\familysafety_mcp\\server.py"],
      "tools": ["*"]
    }
  }
}
```

**VS Code Copilot** (`.vscode/mcp.json` or the user `mcp.json`):

```json
{
  "servers": {
    "family-safety": {
      "type": "stdio",
      "command": "Z:\\src\\pyfamilysafety\\familysafety_mcp\\.venv\\Scripts\\python.exe",
      "args": ["Z:\\src\\pyfamilysafety\\familysafety_mcp\\server.py"]
    }
  }
}
```

**daemon** and other clients: add a stdio server with the same command and argument. Most clients
take the `mcpServers` shape shown for Copilot CLI (without `type` and `tools` if they do not
know them).

To let an assistant read without being able to change anything, allow only the five read tools
in the client.

## Files

| File | |
|---|---|
| `server.py` | MCP server and tool definitions |
| `family.py` | Family Safety client and the logic behind each tool |
| `fs_core.py` | Library path, token store, masking, logging, host allowlist, confirmations, cache, date helpers |
| `login.py` | One-time sign-in |
| `browser_login.py` | Catches the sign-in code in a driven Edge/Chrome window (DevTools protocol, local only) |
| `tests/` | Unit tests with the network mocked |
| `requirements.in` / `requirements.txt` | Direct dependencies / every dependency pinned with hashes |
| `logs/` | `server.log` and `changes.log`; not committed |

## Taking upstream changes safely

The server lives in its own folder so upstream changes to the library rarely conflict with it.

1. Fetch upstream and read every change to `pyfamilysafety/`:

   ```powershell
   git remote add upstream https://github.com/pantherale0/pyfamilysafety  # once
   git fetch upstream --tags
   git diff HEAD upstream/main -- pyfamilysafety/ setup.py
   ```

   Look again for what the review checks: hosts, token handling and logging, install-time code,
   `eval`/`exec`/`subprocess`/dynamic imports.
2. Merge it into `main`, keeping the fork's fixes, and run both test suites.
3. If the library's dependencies changed, update `requirements.in` and re-pin (next step).
4. Update `security-review.md` with what was reviewed and found.

## Updating the pinned dependencies

Re-pin with hashes using pip-tools in a separate venv:

```powershell
py -3.12 -m venv $env:TEMP\piptools
& $env:TEMP\piptools\Scripts\python.exe -m pip install pip-tools
& $env:TEMP\piptools\Scripts\pip-compile.exe --generate-hashes --allow-unsafe --strip-extras -o requirements.txt requirements.in
```

(`pip-compile --upgrade-package <name>` updates one package and keeps the rest.) Review the
`requirements.txt` diff: any new package is a new dependency to look at. Then reinstall with
`--require-hashes`, run the tests, and commit.
