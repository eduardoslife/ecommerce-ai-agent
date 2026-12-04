"""Marketplace connection settings, read from a local .env file.

Secrets never live in code, the repo or the ledger. Copy .env.example to
.env (git-ignored) and fill in the values from the developer portal.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

STATE_DIR = Path(os.getenv("ECOM_AGENT_HOME", Path.home() / ".ecom_agent"))

HOSTS = {
    "sandbox": {"auth": "https://auth.sandbox.ebay.com", "api": "https://api.sandbox.ebay.com"},
    "production": {"auth": "https://auth.ebay.com", "api": "https://api.ebay.com"},
}

_BASE = "https://api.ebay.com/oauth/api_scope"
SCOPES = {
    # Look, don't touch: sales sync, finances, policies and inventory, read-only.
    "readonly": [_BASE, f"{_BASE}/sell.inventory.readonly", f"{_BASE}/sell.account.readonly",
                 f"{_BASE}/sell.fulfillment.readonly", f"{_BASE}/sell.finances"],
    # Adds what the listing agent needs. Publishing still waits on owner approval.
    "listing": [_BASE, f"{_BASE}/sell.inventory", f"{_BASE}/sell.account",
                f"{_BASE}/sell.fulfillment.readonly", f"{_BASE}/sell.finances"],
}
APP_SCOPE = [_BASE]  # application token, for public data such as price comps


def load_dotenv(path: str | Path | None = None) -> None:
    """Minimal .env loader: KEY=VALUE lines, # comments. Never overrides
    variables already set in the environment."""
    candidates = [Path(path)] if path else [Path.cwd() / ".env", Path(__file__).resolve().parents[3] / ".env"]
    for p in candidates:
        if p.is_file():
            for line in p.read_text().splitlines():
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
            return


@dataclass(frozen=True)
class MarketplaceConfig:
    env: str
    client_id: str
    client_secret: str
    runame: str
    marketplace_id: str = "EBAY_US"

    @property
    def auth_host(self) -> str:
        return HOSTS[self.env]["auth"]

    @property
    def api_host(self) -> str:
        return HOSTS[self.env]["api"]

    @property
    def token_file(self) -> Path:
        return STATE_DIR / f"tokens-{self.env}.json"

    @property
    def settings_file(self) -> Path:
        return STATE_DIR / f"marketplace-{self.env}.json"


def config_from_env() -> MarketplaceConfig:
    load_dotenv()
    env = os.getenv("EBAY_ENV", "sandbox").lower()
    if env not in HOSTS:
        raise ValueError("EBAY_ENV must be 'sandbox' or 'production'")
    missing = [k for k in ("EBAY_CLIENT_ID", "EBAY_CLIENT_SECRET", "EBAY_RUNAME") if not os.getenv(k)]
    if missing:
        raise RuntimeError(f"missing in .env: {', '.join(missing)} (see .env.example)")
    return MarketplaceConfig(env=env, client_id=os.environ["EBAY_CLIENT_ID"],
                             client_secret=os.environ["EBAY_CLIENT_SECRET"],
                             runame=os.environ["EBAY_RUNAME"],
                             marketplace_id=os.getenv("EBAY_MARKETPLACE_ID", "EBAY_US"))
