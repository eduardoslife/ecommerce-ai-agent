"""Automatic pipeline: photos + price -> verdict and a ready-to-approve draft.

One Claude call does the judgment work, with the photos and a web search
tool: identify the item, report authenticity observations per checklist
item, research comparable sale prices, estimate shipping, pick a category
and write the listing. Plain code then does the parts that must be
deterministic and testable: risk scoring, fees, profit, max buy price and
the BUY / PASS / NEED_MORE_PHOTOS verdict.

The owner only enters the price (paid or asking) and optional notes about
what can't be seen in a photo (tested, accessories). The result is staged
in the approval queue; nothing is bought or listed without a click.
"""

from __future__ import annotations

import base64
import io
import json
import math
import os
import time
from dataclasses import asdict
from pathlib import Path

from .authenticity import load_checklist
from .verdict import MODEL, decide

WEB_SEARCH_TOOL = os.getenv("ANTHROPIC_WEB_SEARCH_TOOL", "web_search_20250305")
MAX_PHOTOS = 6
MAX_SIDE = 1568

# Starter map of leaf categories for this business. The model picks one, or a
# category ID it is certain of; the marketplace validates it at publish.
CATEGORIES = {
    "31388": "Digital cameras (point & shoot, mirrorless, DSLR bodies)",
    "15230": "Film cameras",
    "3323": "Camera lenses",
    "112529": "Headphones",
    "14969": "Home audio amplifiers & preamps",
    "48647": "Record players / turntables",
    "14990": "Home speakers & subwoofers",
    "79839": "Car audio signal processors & equalizers",
    "18795": "Car amplifiers",
    "139973": "Video games",
    "139971": "Video game consoles",
    "9355": "Cell phones & smartphones",
    "171485": "Tablets & eReaders",
    "177": "PC laptops & netbooks",
    "111422": "Apple laptops",
}
CONDITIONS = ["NEW", "NEW_OTHER", "USED_EXCELLENT", "USED_VERY_GOOD", "USED_GOOD",
              "USED_ACCEPTABLE", "FOR_PARTS_OR_NOT_WORKING"]

REPORT_TOOL = {
    "name": "report_analysis",
    "description": "Report the full analysis of the item. Call exactly once, after researching prices.",
    "input_schema": {
        "type": "object",
        "properties": {
            "checklist_category": {"type": "string", "enum": ["camera", "audio", "other_electronics"]},
            "brand": {"type": "string"},
            "model": {"type": "string"},
            "variant": {"type": "string"},
            "condition_summary": {"type": "string", "description": "Visible condition only."},
            "identification_confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "observations": {"type": "array", "items": {"type": "object", "properties": {
                "id": {"type": "string"}, "result": {"type": "string", "enum": ["pass", "unclear", "concern"]},
                "note": {"type": "string"}}, "required": ["id", "result", "note"]}},
            "comps": {"type": "array", "description": "Recent comparable prices in USD for the same model and similar condition. Prefer sold prices.",
                      "items": {"type": "object", "properties": {
                          "price": {"type": "number"}, "sold": {"type": "boolean"},
                          "condition": {"type": "string"}, "source": {"type": "string"}, "title": {"type": "string"}},
                          "required": ["price", "sold", "source"]}},
            "shipping": {"type": "object", "properties": {
                "weight_lb": {"type": "number"}, "package": {"type": "string"}, "cost_usd": {"type": "number"}},
                "required": ["cost_usd"]},
            "listing": {"type": "object", "properties": {
                "title": {"type": "string", "maxLength": 80},
                "description": {"type": "string"},
                "condition": {"type": "string", "enum": CONDITIONS},
                "condition_notes": {"type": "string"},
                "category_id": {"type": "string"},
                "aspects": {"type": "object", "additionalProperties": {"type": "string"}}},
                "required": ["title", "description", "condition", "category_id", "aspects"]},
            "photo_requests": {"type": "array", "items": {"type": "string"},
                               "description": "Specific extra photos that would settle open questions."},
        },
        "required": ["checklist_category", "brand", "model", "condition_summary", "identification_confidence",
                     "observations", "comps", "shipping", "listing"],
    },
}

SYSTEM = """You are the analysis agent for a small e-commerce business that resells used electronics.
Rules:
- Describe only what is visible or what the owner's notes state. Never invent specs, accessories or test results.
- Never call an item authentic or fake. For each checklist item report pass, unclear or concern with a short note.
- Research prices with web search: same model, similar condition, recent, USD. Prefer completed/sold prices and say which are asking prices. Aim for 5-8 comps. Do not invent numbers.
- Shipping: estimate packed weight and a typical USPS Ground Advantage cost with insurance for valuable items.
- Listing: factual title (max 80 characters, no ALL CAPS, no keyword spam), a clear honest description, condition from the allowed list, item specifics (Brand, Model, Type, Color, MPN when known), and a category ID from the provided list (or one you are certain of).
- If the owner's notes say something wasn't tested, the description must say so.
- Finish by calling report_analysis exactly once."""


def _prep_image(path: Path) -> tuple[str, str]:
    """Downscale for the API (max side 1568px) and return (media_type, base64)."""
    data = path.read_bytes()
    try:
        from PIL import Image, ImageOps
        try:
            import pillow_heif  # optional, for iPhone HEIC photos
            pillow_heif.register_heif_opener()
        except ImportError:
            pass
        im = ImageOps.exif_transpose(Image.open(io.BytesIO(data))).convert("RGB")
        im.thumbnail((MAX_SIDE, MAX_SIDE))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
        return "image/jpeg", base64.standard_b64encode(buf.getvalue()).decode()
    except Exception:
        mt = {".png": "image/png", ".webp": "image/webp", ".gif": "image/gif"}.get(path.suffix.lower(), "image/jpeg")
        return mt, base64.standard_b64encode(data).decode()


def _prompt(price: float, notes: str) -> str:
    checklists = {c: load_checklist(c) for c in ("camera", "audio", "other_electronics")}
    return (
        f"The owner can buy (or bought) this item for ${price:.2f}.\n"
        f"Owner notes: {notes or '(none)'}\n\n"
        "1) Identify the item from the photos. 2) Go through the authenticity checklist for its category "
        "and report one observation per check id. 3) Search the web for recent comparable prices. "
        "4) Estimate shipping. 5) Write the listing. 6) Call report_analysis.\n\n"
        f"Authenticity checklists:\n{json.dumps(checklists, indent=1)}\n\n"
        f"Category IDs to choose from:\n{json.dumps(CATEGORIES, indent=1)}"
    )


def _call_claude(photos: list[Path], price: float, notes: str, client=None, max_turns: int = 4) -> dict:
    """Run the analysis call, continuing if the server pauses a long search turn."""
    if client is None:
        import anthropic
        client = anthropic.Anthropic()
    content = []
    for p in photos[:MAX_PHOTOS]:
        mt, b64 = _prep_image(p)
        content.append({"type": "image", "source": {"type": "base64", "media_type": mt, "data": b64}})
    content.append({"type": "text", "text": _prompt(price, notes)})
    messages = [{"role": "user", "content": content}]
    tools = [{"type": WEB_SEARCH_TOOL, "name": "web_search", "max_uses": 6}, REPORT_TOOL]
    for _ in range(max_turns):
        resp = client.messages.create(model=MODEL, max_tokens=4000, system=SYSTEM, tools=tools, messages=messages)
        for block in resp.content:
            if getattr(block, "type", None) == "tool_use" and block.name == "report_analysis":
                return block.input
        messages.append({"role": "assistant", "content": resp.content})
        if resp.stop_reason != "pause_turn":
            messages.append({"role": "user", "content": "Now call report_analysis with your findings."})
    raise RuntimeError("the agent didn't return an analysis; try again or add clearer photos")


def list_price(comp_prices: list[float]) -> float:
    """List a little above the median comp, ending in .99, so offers land near market."""
    from ..pricing import comp_stats
    med = comp_stats(comp_prices).median
    target = med * 1.04
    return round(max(0.99, math.ceil(target) - 0.01), 2)


def analyze(photos: list[str | Path], price: float, notes: str = "", client=None) -> dict:
    """Full analysis. Returns a listing draft whose `analysis` holds the verdict,
    comps, shipping estimate and identification."""
    paths = [Path(p).expanduser() for p in photos]
    if not paths:
        raise ValueError("add at least one photo")
    raw = _call_claude(paths, price, notes, client=client)
    comps = [float(c["price"]) for c in raw.get("comps", []) if c.get("price") and float(c["price"]) > 0]
    if not comps:
        raise RuntimeError("couldn't find comparable prices; add notes (model number) or try again")
    ship = float((raw.get("shipping") or {}).get("cost_usd") or 0)
    ident = {"category": raw["checklist_category"], "brand": raw["brand"], "model": raw["model"],
             "variant": raw.get("variant", ""), "condition": raw["condition_summary"],
             "identification_confidence": raw["identification_confidence"], "observations": raw["observations"]}
    v = decide(ident, price, comps, shipping_cost=ship)
    L = raw["listing"]
    sku_env = "SBX-" if os.getenv("EBAY_ENV", "sandbox") == "sandbox" else ""
    draft = {
        "sku": f"{sku_env}ITEM-{time.strftime('%Y%m%d-%H%M%S')}",
        "title": L["title"][:80].strip(),
        "description": L["description"].strip(),
        "condition": L["condition"] if L["condition"] in CONDITIONS else "USED_GOOD",
        "condition_notes": (L.get("condition_notes") or "").strip() or None,
        "price": list_price(comps),
        "category_id": str(L["category_id"]),
        "aspects": {k: str(val) for k, val in (L.get("aspects") or {}).items() if str(val).strip()},
        "local_images": [str(p) for p in paths],
        "analysis": {"cost": price, "shipping": ship, "comps": comps, "notes": notes,
                     "comp_details": raw.get("comps", []), "shipping_details": raw.get("shipping"),
                     "photo_requests": raw.get("photo_requests", []),
                     "identification": ident, "verdict": asdict(v), "source": "auto"},
    }
    return {k: val for k, val in draft.items() if val is not None}
