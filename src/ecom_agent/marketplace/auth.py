"""OAuth for the marketplace: owner sign-in, token storage and refresh.

Flow (authorization code grant):
  1. `consent_url()` - the owner opens it, signs in on the marketplace's own
     page and approves the listed permissions. The app never sees the password.
  2. The marketplace redirects to the accepted URL with a one-time `code`.
  3. `exchange_code()` trades that code (plus the client secret, which never
     leaves this machine) for an access token and a long-lived refresh token.
  4. `access_token()` returns a valid token, refreshing it when it expires.

Tokens are stored in ~/.ecom_agent/tokens-<env>.json with owner-only
permissions, never in the repo or the ledger.
"""

from __future__ import annotations

import base64
import json
import os
import secrets
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from .config import APP_SCOPE, SCOPES, MarketplaceConfig

EXPIRY_MARGIN = 120  # refresh a little before the token actually expires


class AuthError(RuntimeError):
    pass


def _basic(cfg: MarketplaceConfig) -> str:
    raw = f"{cfg.client_id}:{cfg.client_secret}".encode()
    return "Basic " + base64.b64encode(raw).decode()


def consent_url(cfg: MarketplaceConfig, scope_set: str = "readonly", state: str | None = None) -> str:
    scopes = " ".join(SCOPES[scope_set])
    params = {"client_id": cfg.client_id, "response_type": "code", "redirect_uri": cfg.runame,
              "scope": scopes, "state": state or secrets.token_urlsafe(12)}
    return f"{cfg.auth_host}/oauth2/authorize?" + urlencode(params, quote_via=quote)


def code_from_redirect(text: str) -> str:
    """Accept either the full redirected URL or just the code, and return the
    decoded code. The marketplace URL-encodes it, so decode exactly once."""
    text = text.strip()
    if "code=" in text:
        q = parse_qs(urlparse(text).query) if "://" in text else parse_qs(text.split("?", 1)[-1])
        if "code" not in q:
            raise AuthError("no code found in that URL; did you click Agree?")
        return q["code"][0]  # parse_qs already decodes
    return unquote(text)


def _save(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def _load(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {}


def _token_request(cfg: MarketplaceConfig, http, form: dict) -> dict:
    resp = http.post(f"{cfg.api_host}/identity/v1/oauth2/token", data=form,
                     headers={"Authorization": _basic(cfg),
                              "Content-Type": "application/x-www-form-urlencoded"}, timeout=30)
    body = resp.json() if resp.content else {}
    if resp.status_code != 200:
        raise AuthError(f"token request failed ({resp.status_code}): "
                        f"{body.get('error_description') or body.get('error') or body}")
    return body


def exchange_code(cfg: MarketplaceConfig, code: str, scope_set: str, http) -> dict:
    body = _token_request(cfg, http, {"grant_type": "authorization_code", "code": code,
                                      "redirect_uri": cfg.runame})
    now = time.time()
    tokens = {
        "scope_set": scope_set,
        "access_token": body["access_token"],
        "access_expires_at": now + int(body.get("expires_in", 7200)),
        "refresh_token": body["refresh_token"],
        "refresh_expires_at": now + int(body.get("refresh_token_expires_in", 0)),
    }
    _save(cfg.token_file, tokens)
    return {"scope_set": scope_set, "refresh_valid_days": round(int(body.get("refresh_token_expires_in", 0)) / 86400)}


def access_token(cfg: MarketplaceConfig, http) -> str:
    """A valid user access token, refreshed automatically when needed."""
    t = _load(cfg.token_file)
    if not t:
        raise AuthError("not connected yet; run: ecom-agent mp connect")
    now = time.time()
    if t["access_expires_at"] - EXPIRY_MARGIN > now:
        return t["access_token"]
    if t.get("refresh_expires_at") and t["refresh_expires_at"] < now:
        raise AuthError("sign-in expired; run: ecom-agent mp connect")
    body = _token_request(cfg, http, {"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                      "scope": " ".join(SCOPES[t["scope_set"]])})
    t["access_token"] = body["access_token"]
    t["access_expires_at"] = now + int(body.get("expires_in", 7200))
    _save(cfg.token_file, t)
    return t["access_token"]


def app_token(cfg: MarketplaceConfig, http) -> str:
    """Application token (no owner sign-in) for public data like price comps.
    Cached alongside the user tokens."""
    cache = cfg.token_file.with_name(f"app-token-{cfg.env}.json")
    t = _load(cache)
    if t and t["expires_at"] - EXPIRY_MARGIN > time.time():
        return t["access_token"]
    body = _token_request(cfg, http, {"grant_type": "client_credentials", "scope": " ".join(APP_SCOPE)})
    _save(cache, {"access_token": body["access_token"], "expires_at": time.time() + int(body.get("expires_in", 7200))})
    return body["access_token"]


def disconnect(cfg: MarketplaceConfig) -> bool:
    """Delete local tokens. To fully revoke, also remove the app in the
    marketplace account's permission settings."""
    if cfg.token_file.exists():
        cfg.token_file.unlink()
        return True
    return False
