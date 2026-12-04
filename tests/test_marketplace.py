"""Marketplace integration tests against a fake HTTP layer (no network)."""

import json
import time
from urllib.parse import parse_qs, urlparse

import pytest

from ecom_agent import approvals
from ecom_agent.ledger.backends import CsvLedger
from ecom_agent.marketplace import auth, listing, seller_setup
from ecom_agent.marketplace.client import MarketplaceClient, MarketplaceError
from ecom_agent.marketplace.config import MarketplaceConfig


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code, self._body = status, body or {}
        self.content = json.dumps(self._body).encode() if body is not None else b""
        self.text = self.content.decode()

    def json(self):
        return self._body


class FakeHTTP:
    """Routes (METHOD, path-suffix) to responses and records every call."""

    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def _match(self, method, url):
        path = urlparse(url).path
        for (m, suffix), r in self.routes.items():
            if m == method and path.endswith(suffix):
                return r(self.calls[-1]) if callable(r) else r
        return Resp(404, {"errors": [{"errorId": 1, "message": f"no route {method} {path}"}]})

    def request(self, method, url, **kw):
        self.calls.append({"method": method, "url": url, **kw})
        return self._match(method, url)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr("ecom_agent.marketplace.config.STATE_DIR", tmp_path)
    c = MarketplaceConfig(env="sandbox", client_id="cid", client_secret="secret", runame="Ru-Name-SBX")
    return c


TOKEN = Resp(200, {"access_token": "AT1", "expires_in": 7200, "refresh_token": "RT1",
                   "refresh_token_expires_in": 47304000})


def test_consent_url_uses_runame_and_readonly_scopes(cfg):
    q = parse_qs(urlparse(auth.consent_url(cfg, "readonly")).query)
    assert q["redirect_uri"] == ["Ru-Name-SBX"] and q["client_id"] == ["cid"]
    assert "sell.inventory.readonly" in q["scope"][0] and "sell.inventory " not in q["scope"][0] + " "
    assert urlparse(auth.consent_url(cfg)).netloc == "auth.sandbox.ebay.com"


def test_code_is_decoded_from_full_redirect_url():
    url = "https://github.com/eduardoslife/ecommerce-ai-agent?state=x&code=v%5E1.1%23i%5E1&expires_in=299"
    assert auth.code_from_redirect(url) == "v^1.1#i^1"
    assert auth.code_from_redirect("v%5E1.1") == "v^1.1"


def test_exchange_saves_private_token_file_and_refreshes(cfg):
    http = FakeHTTP({("POST", "/identity/v1/oauth2/token"): TOKEN})
    info = auth.exchange_code(cfg, "code123", "listing", http)
    assert info["refresh_valid_days"] == 548
    assert oct(cfg.token_file.stat().st_mode)[-3:] == "600"
    form = http.calls[0]["data"]
    assert form["grant_type"] == "authorization_code" and form["redirect_uri"] == "Ru-Name-SBX"
    assert http.calls[0]["headers"]["Authorization"].startswith("Basic ")
    assert auth.access_token(cfg, http) == "AT1" and len(http.calls) == 1   # cached
    t = json.loads(cfg.token_file.read_text()); t["access_expires_at"] = time.time() - 1
    cfg.token_file.write_text(json.dumps(t))
    http.routes[("POST", "/identity/v1/oauth2/token")] = Resp(200, {"access_token": "AT2", "expires_in": 7200})
    assert auth.access_token(cfg, http) == "AT2"
    assert http.calls[-1]["data"]["grant_type"] == "refresh_token"


def test_not_connected_gives_clear_error(cfg):
    with pytest.raises(auth.AuthError, match="mp connect"):
        auth.access_token(cfg, FakeHTTP({}))


def test_api_errors_are_readable(cfg):
    auth.exchange_code(cfg, "c", "listing", FakeHTTP({("POST", "/oauth2/token"): TOKEN}))
    http = FakeHTTP({("GET", "/x"): Resp(400, {"errors": [{"errorId": 25002, "longMessage": "Bad price"}]})})
    with pytest.raises(MarketplaceError, match="25002: Bad price"):
        MarketplaceClient(cfg, http).get("/x")


def _connected_client(cfg, routes):
    auth.exchange_code(cfg, "c", "listing", FakeHTTP({("POST", "/oauth2/token"): TOKEN}))
    return MarketplaceClient(cfg, FakeHTTP(routes))


def test_sandbox_setup_creates_missing_policies_and_location(cfg):
    c = _connected_client(cfg, {
        ("GET", "/program/get_opted_in_programs"): Resp(200, {"programs": []}),
        ("POST", "/program/opt_in"): Resp(200, {}),
        ("GET", "/fulfillment_policy"): Resp(200, {"fulfillmentPolicies": []}),
        ("POST", "/fulfillment_policy"): Resp(201, {"fulfillmentPolicyId": "F1"}),
        ("GET", "/payment_policy"): Resp(200, {"paymentPolicies": [{"paymentPolicyId": "P9"}]}),
        ("GET", "/return_policy"): Resp(200, {"returnPolicies": []}),
        ("POST", "/return_policy"): Resp(201, {"returnPolicyId": "R1"}),
        ("GET", "/location"): Resp(200, {"locations": []}),
        ("POST", "/location/main-warehouse"): Resp(204),
    })
    ids = seller_setup.ensure_setup(c)
    assert ids == {"fulfillmentPolicyId": "F1", "paymentPolicyId": "P9", "returnPolicyId": "R1",
                   "merchantLocationKey": "main-warehouse"}
    assert json.loads(cfg.settings_file.read_text()) == ids


def test_production_setup_never_creates_anything(cfg):
    object.__setattr__(cfg, "env", "production")
    c = _connected_client(cfg, {
        ("GET", "/fulfillment_policy"): Resp(200, {"fulfillmentPolicies": []}),
        ("GET", "/payment_policy"): Resp(200, {"paymentPolicies": []}),
        ("GET", "/return_policy"): Resp(200, {"returnPolicies": []}),
        ("GET", "/location"): Resp(200, {"locations": []}),
    })
    with pytest.raises(RuntimeError, match="Seller Hub"):
        seller_setup.ensure_setup(c)
    assert all(call["method"] == "GET" for call in c.http.calls)


DRAFT = {"sku": "SKU-1", "title": "Canon AE-1 Program", "description": "Works great.", "condition": "USED_EXCELLENT",
         "price": 199, "category_id": "15230", "image_urls": ["https://example.com/a.jpg"], "aspects": {"Brand": "Canon"}}


def test_draft_validation():
    assert listing.validate_draft(DRAFT) == []
    bad = {**DRAFT, "condition": "MINT", "image_urls": ["http://x"], "title": "x" * 81, "price": 0}
    assert len(listing.validate_draft(bad)) == 4


def test_publish_runs_item_offer_publish(cfg):
    c = _connected_client(cfg, {
        ("PUT", "/inventory_item/SKU-1"): Resp(204),
        ("GET", "/offer"): Resp(404, {"errors": [{"errorId": 25713, "message": "not found"}]}),
        ("POST", "/offer"): Resp(201, {"offerId": "O1"}),
        ("POST", "/offer/O1/publish"): Resp(200, {"listingId": "L1"}),
    })
    cfg.settings_file.write_text(json.dumps({"fulfillmentPolicyId": "F1", "paymentPolicyId": "P1",
                                             "returnPolicyId": "R1", "merchantLocationKey": "main-warehouse"}))
    res = listing.publish(c, DRAFT)
    assert res["listing_id"] == "L1" and res["url"] == "https://sandbox.ebay.com/itm/L1" and res["photos"] == 1
    offer = [x for x in c.http.calls if x["method"] == "POST" and x["url"].endswith("/offer")][0]["json"]
    assert offer["pricingSummary"]["price"] == {"value": "199.00", "currency": "USD"}
    assert offer["listingPolicies"]["returnPolicyId"] == "R1"


def test_listing_is_only_published_after_owner_approval(tmp_path):
    led, q, published = CsvLedger(tmp_path / "led"), tmp_path / "q.json", []
    p = approvals.propose(led, "publish_listing", DRAFT, queue=q)
    assert published == []
    out = approvals.decide(led, p["action_id"], approve=True, queue=q,
                           executors={"publish_listing": lambda d: published.append(d) or {"listing_id": "L1", "sku": d["sku"]}})
    assert published == [DRAFT] and out["result"]["listing_id"] == "L1"
    assert [r["status"] for r in led.read("ActionLog")] == ["proposed", "approved"]
    with pytest.raises(ValueError):
        approvals.propose(led, "publish_listing", {**DRAFT, "price": -5}, queue=q)


def test_local_photos_upload_only_at_publish(cfg, tmp_path):
    photo = tmp_path / "item.jpg"; photo.write_bytes(b"\xff\xd8fakejpeg")
    d = {**DRAFT, "image_urls": [], "local_images": [str(photo)]}
    assert listing.validate_draft(d) == []
    assert "photo not found" in " ".join(listing.validate_draft({**d, "local_images": ["/nope.jpg"]}))
    c = _connected_client(cfg, {
        ("POST", "/create_image_from_file"): Resp(201, {"imageUrl": "https://i.ebayimg.com/x.jpg"}),
        ("PUT", "/inventory_item/SKU-1"): Resp(204),
        ("GET", "/offer"): Resp(200, {"offers": [{"offerId": "O7"}]}),
        ("PUT", "/offer/O7"): Resp(204),
        ("POST", "/offer/O7/publish"): Resp(200, {"listingId": "L7"}),
    })
    cfg.settings_file.write_text(json.dumps({"fulfillmentPolicyId": "F1", "paymentPolicyId": "P1",
                                             "returnPolicyId": "R1", "merchantLocationKey": "k"}))
    res = listing.publish(c, d)
    item = [x for x in c.http.calls if x["method"] == "PUT" and "inventory_item" in x["url"]][0]["json"]
    assert item["product"]["imageUrls"] == ["https://i.ebayimg.com/x.jpg"] and res["listing_id"] == "L7"
    upload = [x for x in c.http.calls if "create_image_from_file" in x["url"]][0]
    assert upload["url"].startswith("https://apim.sandbox.ebay.com") and "image" in upload["files"]


def test_owner_can_edit_pending_draft(tmp_path):
    led, q = CsvLedger(tmp_path / "led"), tmp_path / "q.json"
    p = approvals.propose(led, "publish_listing", DRAFT, queue=q)
    approvals.update_pending(led, p["action_id"], {"price": 149.99}, queue=q)
    assert approvals.pending(q)[p["action_id"]]["payload"]["price"] == 149.99
    with pytest.raises(ValueError):
        approvals.update_pending(led, p["action_id"], {"price": -1}, queue=q)
    approvals.decide(led, p["action_id"], approve=False, queue=q)
    assert approvals.history(q)[0]["status"] == "rejected"
    assert [r["status"] for r in led.read("ActionLog")] == ["proposed", "edited", "rejected"]


def test_condition_fits_category():
    assert listing.fit_condition("USED_GOOD", {"1000", "1500", "3000", "7000"}) == "USED_EXCELLENT"  # plain "Used"
    assert listing.fit_condition("USED_GOOD", {"3000", "4000", "5000"}) == "USED_GOOD"              # allowed as is
    assert listing.fit_condition("USED_GOOD", None) == "USED_GOOD"                                    # can't check: unchanged
    with pytest.raises(ValueError):
        listing.fit_condition("USED_GOOD", {"1000"})


def test_publish_uses_allowed_condition(cfg):
    c = _connected_client(cfg, {
        ("POST", "/oauth2/token"): TOKEN,  # application token for the Metadata API
        ("GET", "/get_item_condition_policies"): Resp(200, {"itemConditionPolicies": [{"categoryId": "79839",
            "itemConditions": [{"conditionId": "1000"}, {"conditionId": "3000"}, {"conditionId": "7000"}]}]}),
        ("PUT", "/inventory_item/SKU-1"): Resp(204),
        ("GET", "/offer"): Resp(200, {"offers": [{"offerId": "O9"}]}),
        ("PUT", "/offer/O9"): Resp(204),
        ("POST", "/offer/O9/publish"): Resp(200, {"listingId": "L9"}),
    })
    cfg.settings_file.write_text(json.dumps({"fulfillmentPolicyId": "F1", "paymentPolicyId": "P1",
                                             "returnPolicyId": "R1", "merchantLocationKey": "k"}))
    res = listing.publish(c, {**DRAFT, "condition": "USED_GOOD", "category_id": "79839"})
    item = [x for x in c.http.calls if x["method"] == "PUT" and "inventory_item" in x["url"]][0]["json"]
    assert item["condition"] == "USED_EXCELLENT"
    assert res["condition_adjusted"] == {"from": "USED_GOOD", "to": "USED_EXCELLENT"}


def test_publish_retries_with_plain_used_on_condition_error(cfg):
    attempts = []
    def publish_route(call):
        attempts.append(call)
        if len(attempts) == 1:
            return Resp(400, {"errors": [{"errorId": 25021, "message": "condition id is invalid for the category"}]})
        return Resp(200, {"listingId": "L10"})
    c = _connected_client(cfg, {   # no Metadata route: the category check is unavailable
        ("PUT", "/inventory_item/SKU-1"): Resp(204),
        ("GET", "/offer"): Resp(200, {"offers": [{"offerId": "O10"}]}),
        ("PUT", "/offer/O10"): Resp(204),
        ("POST", "/offer/O10/publish"): publish_route,
    })
    cfg.settings_file.write_text(json.dumps({"fulfillmentPolicyId": "F1", "paymentPolicyId": "P1",
                                             "returnPolicyId": "R1", "merchantLocationKey": "k"}))
    res = listing.publish(c, {**DRAFT, "condition": "USED_GOOD"})
    items = [x["json"]["condition"] for x in c.http.calls if x["method"] == "PUT" and "inventory_item" in x["url"]]
    assert items == ["USED_GOOD", "USED_EXCELLENT"] and res["listing_id"] == "L10"
    assert res["condition_adjusted"]["to"] == "USED_EXCELLENT"


def test_publish_stops_early_when_required_specifics_missing(cfg):
    c = _connected_client(cfg, {
        ("POST", "/oauth2/token"): TOKEN,
        ("GET", "/get_item_aspects_for_category"): Resp(200, {"aspects": [
            {"localizedAspectName": "Connectivity", "aspectConstraint": {"aspectRequired": True},
             "aspectValues": [{"localizedValue": "Wired"}, {"localizedValue": "Wireless"}]},
            {"localizedAspectName": "Brand", "aspectConstraint": {"aspectRequired": True}},
            {"localizedAspectName": "Color", "aspectConstraint": {"aspectRequired": False}}]}),
    })
    cfg.settings_file.write_text(json.dumps({"fulfillmentPolicyId": "F1", "paymentPolicyId": "P1",
                                             "returnPolicyId": "R1", "merchantLocationKey": "k"}))
    with pytest.raises(ValueError, match="Connectivity"):
        listing.publish(c, {**DRAFT, "category_id": "14990", "aspects": {"Brand": "JBL"}})
    assert not [x for x in c.http.calls if "inventory_item" in x["url"]]  # nothing created
    assert listing.missing_aspects(listing.required_aspects(c, "14990"), {"brand": "JBL", "Connectivity": "Wired"}) == []
