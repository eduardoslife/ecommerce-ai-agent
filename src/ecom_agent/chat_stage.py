"""Stage an item analyzed in the Claude app: `ecom-agent stage`.

The owner sends photos and the price in a Claude chat. Claude does the
judgment work there (identify, authenticity observations, price comps,
shipping, listing text) and writes it as a report in the same shape as
the pipeline's `report_analysis` tool. This command does everything else
with the same deterministic code as the dashboard: risk score, fees,
profit, max buy price, verdict, list price, and, unless --dry-run,
a draft in the approval queue. No Anthropic API key or per-use cost.

    ecom-agent stage report.json --price 60 --notes "tested" --dry-run
    ecom-agent stage report.json --price 60 --notes "tested" --photos a.jpg b.jpg

Use `-` to read the report from stdin. `--path-map MAC=MOUNT` lets it run
where the Mac's folders are mounted under another path (Claude's bridge to
the Mac): photo paths stay Mac paths in the draft, checked via the mount.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
import time
from pathlib import Path

from . import approvals
from .agent import pipeline
from .marketplace import listing

REQUIRED = ("checklist_category", "brand", "model", "condition_summary", "identification_confidence",
            "observations", "comps", "shipping", "listing")


def check_report(r: dict) -> list[str]:
    problems = [f"report missing {k}" for k in REQUIRED if k not in r]
    if not problems:
        if not [c for c in r["comps"] if float(c.get("price") or 0) > 0]:
            problems.append("report has no comparable prices")
        for k in ("title", "description", "condition", "category_id"):
            if not (r["listing"] or {}).get(k):
                problems.append(f"listing missing {k}")
    return problems


def build(report: dict, price: float, notes: str, photos: list[str], sku: str | None = None) -> dict:
    """Same draft the automatic pipeline makes, from a report written in chat."""
    problems = check_report(report)
    if problems:
        raise ValueError("; ".join(problems))
    real_call = pipeline._call_claude
    pipeline._call_claude = lambda *a, **k: report  # no API call: the report came from the chat
    try:
        draft = pipeline.analyze(photos or ["(no photo yet)"], price, notes)
    finally:
        pipeline._call_claude = real_call
    if not photos:
        draft.pop("local_images", None)
    slug = re.sub(r"[^A-Z0-9]+", "-", f"{report['brand']}-{report['model']}".upper()).strip("-")[:30]
    draft["sku"] = sku or f"{draft['sku'].split('ITEM-')[0]}{slug}-{time.strftime('%m%d%H%M')}"
    draft["analysis"]["source"] = "chat"
    return draft


def summary(draft: dict) -> dict:
    a, v = draft["analysis"], draft["analysis"]["verdict"]
    return {"decision": v["decision"], "list_price": draft["price"], "paid": a["cost"],
            "profit": v.get("profit_at_asking"), "max_buy": v.get("max_buy_price"),
            "expected_sale": v.get("expected_sale"), "risk": f"{v.get('risk_level')} ({v.get('risk_score')}/100)",
            "comps": a["comps"], "shipping": a["shipping"], "reasons": v.get("reasons"),
            "photo_requests": a.get("photo_requests", []), "sku": draft["sku"], "title": draft["title"],
            "condition": draft["condition"], "category_id": draft["category_id"]}


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(prog="ecom-agent stage", description="Verdict and queued draft from a chat analysis")
    ap.add_argument("report", help="report JSON file, or - for stdin")
    ap.add_argument("--price", type=float, required=True, help="price paid or asking price")
    ap.add_argument("--notes", default="", help="owner's notes, e.g. 'tested, works'")
    ap.add_argument("--photos", nargs="*", default=[], help="photo paths on the Mac")
    ap.add_argument("--sku")
    ap.add_argument("--dry-run", action="store_true", help="show the verdict only; queue nothing")
    ap.add_argument("--path-map", help="MAC_PREFIX=MOUNT_PREFIX, for checking photos via a mount")
    ap.add_argument("--queue", help="approval queue file (default ~/.ecom_agent/pending.json)")
    a = ap.parse_args(argv)
    from .marketplace.config import load_dotenv
    load_dotenv()  # EBAY_ENV (test vs live account) and ledger settings
    report = json.load(sys.stdin if a.report == "-" else open(a.report))
    try:
        draft = build(report, a.price, a.notes, a.photos, a.sku)
    except ValueError as e:
        raise SystemExit(f"Error: {e}")
    out = {"verdict": summary(draft)}
    if not a.dry_run:
        if not a.photos:
            raise SystemExit("Error: add --photos to queue a draft (or use --dry-run)")
        if a.path_map:
            mac, mount = a.path_map.split("=", 1)
            real = listing.validate_draft

            def mapped(d):  # check photos where they're mounted; keep Mac paths in the draft
                t = copy.deepcopy(d)
                t["local_images"] = [p.replace(mac, mount, 1) for p in t.get("local_images", [])]
                return real(t)
            listing.validate_draft = mapped
        queue = Path(a.queue) if a.queue else approvals.QUEUE_FILE
        from .ledger.backends import ledger_from_env
        try:
            out["queued"] = approvals.propose(ledger_from_env(), "publish_listing", draft,
                                              reason=f"chat analysis: {draft['analysis']['verdict']['decision']}", queue=queue)
        except ValueError as e:
            raise SystemExit(f"Error: {e}")
    print(json.dumps(out, indent=1, default=str))
