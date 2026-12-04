"""Lister: turn an approved draft into a live listing.

A draft is plain data (title, condition, price, category, photos...).
Photos are either hosted https URLs (`image_urls`) or files on this
computer (`local_images`), which are uploaded only at approval. The
agent can only *propose* it through the approval queue; `publish()` runs
when the owner approves, in three calls:
  1. createOrReplaceInventoryItem  - the product record (by SKU)
  2. createOffer                   - price, category, policies, location
  3. publishOffer                  - makes it live, returns the listing ID
Re-running for the same SKU updates the item instead of duplicating it.
"""

from __future__ import annotations

from .client import MarketplaceClient, MarketplaceError
from .media import check_photo, upload_photos
from .seller_setup import INVENTORY, load_setup

CONDITIONS = {"NEW", "LIKE_NEW", "NEW_OTHER", "USED_EXCELLENT", "USED_VERY_GOOD", "USED_GOOD",
              "USED_ACCEPTABLE", "FOR_PARTS_OR_NOT_WORKING", "CERTIFIED_REFURBISHED", "SELLER_REFURBISHED"}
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
    setup = load_setup(c)
    sku = d["sku"]
    # Photos stay local until approval; upload them now and list the hosted URLs.
    image_urls = upload_photos(c, d.get("local_images") or []) + list(d.get("image_urls") or [])
    c.put(f"{INVENTORY}/inventory_item/{sku}", {
        "availability": {"shipToLocationAvailability": {"quantity": int(d.get("quantity", 1))}},
        "condition": d["condition"],
        **({"conditionDescription": d["condition_notes"]} if d.get("condition_notes") else {}),
        "product": {"title": d["title"], "description": d["description"], "imageUrls": image_urls,
                    "aspects": {k: [str(v)] for k, v in (d.get("aspects") or {}).items()}},
    })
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
    listing_id = c.post(f"{INVENTORY}/offer/{offer_id}/publish")["listingId"]
    host = "https://sandbox.ebay.com" if c.cfg.env == "sandbox" else "https://www.ebay.com"
    return {"sku": sku, "offer_id": offer_id, "listing_id": listing_id, "env": c.cfg.env,
            "url": f"{host}/itm/{listing_id}", "photos": len(image_urls)}
