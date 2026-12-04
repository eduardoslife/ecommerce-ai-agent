"""Thin REST client for the marketplace's Sell APIs.

Every request goes through `request()`, which adds the owner's token,
raises a readable error on failure, and logs the call to a local audit
file (~/.ecom_agent/api-log-<env>.jsonl). Pass any object with a
requests-style `.request()` / `.post()` as `http` (tests use a fake).
"""

from __future__ import annotations

import json
import time

from . import auth
from .config import MarketplaceConfig


class MarketplaceError(RuntimeError):
    def __init__(self, status: int, method: str, path: str, body):
        self.status, self.body = status, body
        errs = body.get("errors", []) if isinstance(body, dict) else []
        msg = "; ".join(f"{e.get('errorId')}: {e.get('longMessage') or e.get('message')}" for e in errs) or str(body)[:300]
        super().__init__(f"{method} {path} failed ({status}): {msg}")


class MarketplaceClient:
    def __init__(self, cfg: MarketplaceConfig, http=None):
        if http is None:
            import requests
            http = requests.Session()
        self.cfg, self.http = cfg, http
        self.log_file = cfg.token_file.with_name(f"api-log-{cfg.env}.jsonl")

    def _log(self, method: str, path: str, status: int) -> None:
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file.open("a") as f:
            f.write(json.dumps({"ts": time.time(), "method": method, "path": path, "status": status}) + "\n")

    def request(self, method: str, path: str, *, json_body=None, params=None, app_auth: bool = False) -> dict:
        token = auth.app_token(self.cfg, self.http) if app_auth else auth.access_token(self.cfg, self.http)
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json",
                   "Content-Language": "en-US", "X-EBAY-C-MARKETPLACE-ID": self.cfg.marketplace_id}
        if json_body is not None:
            headers["Content-Type"] = "application/json"
        resp = self.http.request(method, f"{self.cfg.api_host}{path}", headers=headers,
                                 json=json_body, params=params, timeout=60)
        self._log(method, path, resp.status_code)
        body = {}
        if resp.content:
            try:
                body = resp.json()
            except ValueError:
                body = {"raw": resp.text[:500]}
        if resp.status_code >= 400:
            raise MarketplaceError(resp.status_code, method, path, body)
        return body

    def get(self, path, **kw):
        return self.request("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.request("POST", path, json_body=body if body is not None else {}, **kw)

    def put(self, path, body, **kw):
        return self.request("PUT", path, json_body=body, **kw)
