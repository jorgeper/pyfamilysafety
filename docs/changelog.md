# Changelog

## 2.0.0+jorgeper.1 (fork)

Fixes on top of upstream 2.0.0, in github.com/jorgeper/pyfamilysafety:

- Token refresh no longer logs the token response (it held the access and refresh tokens) at DEBUG.
  The sample `test.py` no longer logs the refresh token either.
- A refused login or refresh raises `TokenRefreshError` (a subclass of `Unauthorized`) and clears
  the access token, instead of silently keeping the old one. Non-JSON error pages no longer raise
  `ContentTypeError`.
- `Authenticator.access_token_expired` is `True` before the first token, instead of raising `TypeError`.
- `FamilySafety.approve_pending_request` converts seconds to milliseconds with `× 1000` (was `× 100`).
- Override responses that name a device missing from `Account.devices` no longer raise `IndexError`.
- Removed the `pyfamilysafety` console script, which pointed at a `main` that does not exist.

## Upstream

Release history is published on GitHub:

**[Releases — pantherale0/pyfamilysafety](https://github.com/pantherale0/pyfamilysafety/releases)**

The current development version is defined in `pyfamilysafety._version`:

```python
import pyfamilysafety
print(pyfamilysafety.__version__)
```
