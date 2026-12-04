"""One-time seller setup the listing API requires: opt in to business
policies, make sure a payment, return and fulfillment policy exist, and
create an inventory location. Safe to re-run: it reuses what exists.

On a real account you normally already have policies from Seller Hub;
`ensure_setup` then just finds them. In Sandbox it creates them.
"""

from __future__ import annotations

import json
import os

from .client import MarketplaceClient, MarketplaceError

ACCOUNT = "/sell/account/v1"
INVENTORY = "/sell/inventory/v1"
CATEGORY_TYPES = [{"name": "ALL_EXCLUDING_MOTORS_VEHICLES", "default": True}]
LOCATION_KEY = "main-warehouse"


def _first(items: list, key: str):
    return items[0][key] if items else None


def _opt_in(c: MarketplaceClient) -> None:
    progs = c.get(f"{ACCOUNT}/program/get_opted_in_programs").get("programs", [])
    if not any(p.get("programType") == "SELLING_POLICY_MANAGEMENT" for p in progs):
        c.post(f"{ACCOUNT}/program/opt_in", {"programType": "SELLING_POLICY_MANAGEMENT"})


def _policy(c: MarketplaceClient, kind: str, list_key: str, id_key: str, create_body: dict, create: bool):
    mkt = c.cfg.marketplace_id
    found = c.get(f"{ACCOUNT}/{kind}", params={"marketplace_id": mkt}).get(list_key, [])
    if found or not create:
        return _first(found, id_key)
    return c.post(f"{ACCOUNT}/{kind}", {"marketplaceId": mkt, "categoryTypes": CATEGORY_TYPES, **create_body})[id_key]


def _location(c: MarketplaceClient, postal_code: str, create: bool):
    locs = c.get(f"{INVENTORY}/location").get("locations", [])
    if locs:
        return locs[0]["merchantLocationKey"]
    if not create:
        return None
    c.post(f"{INVENTORY}/location/{LOCATION_KEY}", {
        "name": "Main warehouse", "locationTypes": ["WAREHOUSE"], "merchantLocationStatus": "ENABLED",
        "location": {"address": {"postalCode": postal_code, "country": "US"}},
    })
    return LOCATION_KEY


def ensure_setup(c: MarketplaceClient, create_missing: bool | None = None) -> dict:
    """Find (or, in Sandbox, create) everything needed to publish. Saves the
    IDs to ~/.ecom_agent/marketplace-<env>.json and returns them."""
    create = (c.cfg.env == "sandbox") if create_missing is None else create_missing
    if create:
        try:
            _opt_in(c)
        except MarketplaceError as e:
            if e.status != 409:  # already opted in
                raise
    ids = {
        "fulfillmentPolicyId": _policy(c, "fulfillment_policy", "fulfillmentPolicies", "fulfillmentPolicyId", {
            "name": "Standard shipping", "handlingTime": {"value": 1, "unit": "DAY"},
            "shippingOptions": [{"optionType": "DOMESTIC", "costType": "FLAT_RATE", "shippingServices": [{
                "shippingCarrierCode": "USPS", "shippingServiceCode": "USPSPriority",
                "shippingCost": {"value": "0.00", "currency": "USD"}, "freeShipping": True}]}],
        }, create),
        "paymentPolicyId": _policy(c, "payment_policy", "paymentPolicies", "paymentPolicyId", {
            "name": "Standard payment", "immediatePay": True}, create),
        "returnPolicyId": _policy(c, "return_policy", "returnPolicies", "returnPolicyId", {
            "name": "30-day returns", "returnsAccepted": True, "returnPeriod": {"value": 30, "unit": "DAY"},
            "returnShippingCostPayer": "BUYER"}, create),
        "merchantLocationKey": _location(c, os.getenv("EBAY_LOCATION_POSTAL_CODE", "10001"), create),
    }
    missing = [k for k, v in ids.items() if not v]
    if missing:
        raise RuntimeError(f"seller account is missing: {', '.join(missing)}. "
                           "Set these up in Seller Hub (business policies and item location), then re-run.")
    c.cfg.settings_file.parent.mkdir(parents=True, exist_ok=True)
    c.cfg.settings_file.write_text(json.dumps(ids, indent=2))
    return ids


def load_setup(c: MarketplaceClient) -> dict:
    f = c.cfg.settings_file
    if not f.exists():
        raise RuntimeError("seller setup not done yet; run: ecom-agent mp setup")
    return json.loads(f.read_text())
