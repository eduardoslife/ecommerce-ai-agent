"""Lister: turn an approved draft into a live listing.

A draft is plain data (title, condition, price, category, photos...).
Photos are either hosted https URLs (`image_urls`) or files on this
computer (`local_images`), which are uploaded only at approval. The
agent can only *propose* it through the approval queue; `publish()` runs
when the owner approves, in three calls:
  1. createOrReplaceInventoryItem  - the product record (by SKU)
  2. createOffer                   - price, category, policies, location
  3. publishOffer                  - makes it live, returns the listing ID
Before step 1 it checks which conditions the category allows and, if the
draft's grade isn't one of them, uses the closest allowed grade (e.g.
"Used - Good" becomes plain "Used"); the detail stays in the condition notes.
Re-running for the same SKU updates the item instead of duplicating it.
"""

from __future__ import annotations

from .client import MarketplaceClient, MarketplaceError
from .media import check_photo, upload_photos
from .seller_setup import INVENTORY, load_setup

CONDITIONS = {"NEW", "LIKE_NEW", "NEW_OTHER", "USED_EXCELLENT", "USED_VERY_GOOD", "USED_GOOD",
              "USED_ACCEPTABLE", "FOR_PARTS_OR_NOT_WORKING", "CERTIFIED_REFURBISHED", "SELLER_REFURBISHED"}
# Inventory API condition names -> the numeric IDs categories allow.
CONDITION_IDS = {"NEW": "1000", "NEW_OTHER": "1500", "CERTIFIED_REFURBISHED": "2000", "SELLER_REFURBISHED": "2500",
                 "LIKE_NEW": "2750", "USED_EXCELLENT": "3000", "USED_VERY_GOOD": "4000", "USED_GOOD": "5000",
                 "USED_ACCEPTABLE": "6000", "FOR_PARTS_OR_NOT_WORKING": "7000"}
# If a category doesn't allow the exact grade, the closest allowed one, in order.
# Many electronics categories only allow plain "Used" (USED_EXCELLENT, ID 3000).
FALLBACKS = {
    "USED_VERY_GOOD": ["USED_EXCELLENT", "USED_GOOD"],
    "USED_GOOD": ["USED_EXCELLENT", "USED_VERY_GOOD", "USED_ACCEPTABLE"],
    "USED_ACCEPTABLE": ["USED_EXCELLENT", "USED_GOOD"],
    "USED_EXCELLENT": ["USED_VERY_GOOD", "USED_GOOD"],
    "LIKE_NEW": ["NEW_OTHER", "USED_EXCELLENT"],
    "NEW_OTHER": ["LIKE_NEW", "NEW"],
    "CERTIFIED_REFURBISHED": ["SELLER_REFURBISHED"],
    "SELLER_REFURBISHED": ["USED_EXCELLENT"],
}
REQUIRED = ("sku", "title", "description", "condition", "price", "category_id")


def validate_draft(d: dict) -> list[str]:
    problems = [f"missing {k}" for k in REQUIRED if d.get(k) in (None, "", [])]
    if d.get("condition") and d["condition"] not in CONDITIONS:
        problems.append(f"condition must be one of {sorted(CONDITIONS)}")
    if d.get("title") and len(d["title"]) > 80:
        problems.append("title must be 80 characters or fewer")
    try:
        if float(d.get("price", 0)) <= 0:
            problems.append("price must be positive")
    except (TypeError, ValueError):
        problems.append("price must be a number")
    urls, local = d.get("image_urls") or [], d.get("local_images") or []
    if not urls and not local:
        problems.append("add at least one photo")
    if any(not str(u).startswith("https://") for u in urls):
        problems.append("image URLs must start with https://")
    for path in local:
        try:
            check_photo(path)
        except ValueError as e:
            problems.append(str(e))
    if len(urls) + len(local) > 24:
        problems.append("24 photos maximum")
    return problems


def allowed_conditions(c: MarketplaceClient, category_id: str) -> set[str] | None:
    """Condition IDs the category accepts (Metadata API). None if it can't be checked."""
    try:
        body = c.get(f"/sell/metadata/v1/marketplace/{c.cfg.marketplace_id}/get_item_condition_policies",
                     params={"filter": f"categoryIds:{{{category_id}}}"}, app_auth=True)
        conds = (body.get("itemConditionPolicies") or [{}])[0].get("itemConditions") or []
        return {str(x["conditionId"]) for x in conds if x.get("conditionId")} or None
    except Exception:
        return None


def fit_condition(requested: str, allowed: set[str] | None) -> str:
    """Keep the owner's condition if the category allows it; otherwise the closest allowed one."""
    if not allowed or CONDITION_IDS.get(requested) in allowed:
        return requested
    for alt in FALLBACKS.get(requested, []):
        if CONDITION_IDS[alt] in allowed:
            return alt
    names = sorted(k for k, v in CONDITION_IDS.items() if v in allowed)
    raise ValueError(f"condition {requested} isn't allowed in category; choose one of {names}")


def required_aspects(c: MarketplaceClient, category_id: str) -> list[dict] | None:
    """Item specifics the category requires (Taxonomy API), as [{"name", "values"}].
    Cached for a week per category. None if it can't be checked."""
    import json as _json
    import time as _time
    cache = c.cfg.token_file.with_name(f"aspects-{c.cfg.env}.json")
    try:
        data = _json.loads(cache.read_text()) if cache.exists() else {}
    except ValueError:
        data = {}
    hit = data.get(str(category_id))
    if hit and _time.time() - hit["at"] < 7 * 86400:
        return hit["required"]
    try:
        body = c.get("/commerce/taxonomy/v1/category_tree/0/get_item_aspects_for_category",
                     params={"category_id": str(category_id)}, app_auth=True)
    except Exception:
        return None
    req = [{"name": a["localizedAspectName"],
            "values": [v["localizedValue"] for v in a.get("aspectValues", [])][:30]}
           for a in body.get("aspects", []) if (a.get("aspectConstraint") or {}).get("aspectRequired")]
    data[str(category_id)] = {"at": _time.time(), "required": req}
    try:
        cache.write_text(_json.dumps(data))
    except OSError:
        pass
    return req


def missing_aspects(required: list[dict] | None, aspects: dict) -> list[dict]:
    have = {k.strip().lower() for k, v in (aspects or {}).items() if str(v).strip()}
    return [a for a in (required or []) if a["name"].lower() not in have]


def _existing_offer(c: MarketplaceClient, sku: str) -> str | None:
    try:
        offers = c.get(f"{INVENTORY}/offer", params={"sku": sku, "marketplace_id": c.cfg.marketplace_id}).get("offers", [])
    except MarketplaceError as e:
        if e.status == 404:
            return None
        raise
    return offers[0]["offerId"] if offers else None


def publish(c: MarketplaceClient, d: dict) -> dict:
    problems = validate_draft(d)
    if problems:
        raise ValueError("; ".join(problems))
    missing = missing_aspects(required_aspects(c, str(d["category_id"])), d.get("aspects") or {})
    if missing:  # catch it before uploading anything
        raise ValueError("the marketplace requires these item specifics: " + "; ".join(
            a["name"] + (f" (e.g. {', '.join(a['values'][:4])})" if a["values"] else "") for a in missing)
            + ". Add them under Edit listing, then post again.")
    setup = load_setup(c)
    sku = d["sku"]
    condition = fit_condition(d["condition"], allowed_conditions(c, str(d["category_id"])))
    # Photos stay local until approval; upload them now and list the hosted URLs.
    image_urls = upload_photos(c, d.get("local_images") or []) + list(d.get("image_urls") or [])
    def put_item(cond: str) -> None:
        c.put(f"{INVENTORY}/inventory_item/{sku}", {
            "availability": {"shipToLocationAvailability": {"quantity": int(d.get("quantity", 1))}},
            "condition": cond,
            **({"conditionDescription": d["condition_notes"]} if d.get("condition_notes") else {}),
            "product": {"title": d["title"], "description": d["description"], "imageUrls": image_urls,
                        "aspects": {k: [str(v)] for k, v in (d.get("aspects") or {}).items()}},
        })

    put_item(condition)
    offer = {
        "sku": sku, "marketplaceId": c.cfg.marketplace_id, "format": "FIXED_PRICE",
        "availableQuantity": int(d.get("quantity", 1)), "categoryId": str(d["category_id"]),
        "listingDescription": d["description"], "merchantLocationKey": setup["merchantLocationKey"],
        "pricingSummary": {"price": {"value": f"{float(d['price']):.2f}", "currency": "USD"}},
        "listingPolicies": {k: setup[k] for k in ("fulfillmentPolicyId", "paymentPolicyId", "returnPolicyId")},
    }
    offer_id = _existing_offer(c, sku)
    if offer_id:
        c.put(f"{INVENTORY}/offer/{offer_id}", offer)
    else:
        offer_id = c.post(f"{INVENTORY}/offer", offer)["offerId"]
    try:
        listing_id = c.post(f"{INVENTORY}/offer/{offer_id}/publish")["listingId"]
    except MarketplaceError as e:
        # 25021 = condition not valid for the category. Backup for when the
        # category check was unavailable: retry once with plain "Used".
        if "25021" not in str(e) or not condition.startswith("USED_") or condition == "USED_EXCELLENT":
            raise
        condition = "USED_EXCELLENT"
        put_item(condition)
        listing_id = c.post(f"{INVENTORY}/offer/{offer_id}/publish")["listingId"]
    host = "https://sandbox.ebay.com" if c.cfg.env == "sandbox" else "https://www.ebay.com"
    return {"sku": sku, "offer_id": offer_id, "listing_id": listing_id, "env": c.cfg.env,
            "url": f"{host}/itm/{listing_id}", "photos": len(image_urls),
            **({"condition_adjusted": {"from": d["condition"], "to": condition}} if condition != d["condition"] else {})}
