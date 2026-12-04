"""`ecom-agent mp <command>`: connect to the marketplace and list items.

  connect [--scopes readonly|listing]  sign in and approve permissions
  status                               show connection and seller setup
  setup                                find (or, in Sandbox, create) policies and location
  draft  ...                           propose a listing for owner approval
  test-listing                         Sandbox only: propose a sample listing
Tip: run `ecom-agent ui` to review and approve drafts in your browser.
  disconnect                           delete local tokens
"""

from __future__ import annotations

import argparse
import json
import time
import webbrowser
from pathlib import Path

from .. import approvals
from ..ledger.backends import ledger_from_env
from . import auth, seller_setup
from .client import MarketplaceClient
from .config import config_from_env

SAMPLE_IMAGE = "https://raw.githubusercontent.com/eduardoslife/ecommerce-ai-agent/main/data/sample/test-listing.jpg"


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _connect(cfg, scope_set: str) -> None:
    url = auth.consent_url(cfg, scope_set)
    print(f"\n[{cfg.env.upper()}] Opening the sign-in page. If it doesn't open, copy this link into your browser:\n\n{url}\n")
    print("Sign in" + (" with your Sandbox test user" if cfg.env == "sandbox" else "") + " and click Agree.")
    print("You'll land on the GitHub repo page. Copy the FULL address from the browser bar and paste it here.\n")
    try:
        webbrowser.open(url)
    except Exception:
        pass
    pasted = input("Paste the address here: ")
    code = auth.code_from_redirect(pasted)
    import requests
    info = auth.exchange_code(cfg, code, scope_set, requests.Session())
    print(f"\nConnected ({cfg.env}, {scope_set} permissions). "
          f"Sign-in stays valid for about {info['refresh_valid_days']} days; tokens refresh automatically.")


def _status(cfg) -> dict:
    out = {"environment": cfg.env, "connected": cfg.token_file.exists()}
    if out["connected"]:
        t = json.loads(cfg.token_file.read_text())
        out["permissions"] = t.get("scope_set")
        out["sign_in_valid_days"] = round((t.get("refresh_expires_at", 0) - time.time()) / 86400)
        c = MarketplaceClient(cfg)
        progs = c.get("/sell/account/v1/program/get_opted_in_programs").get("programs", [])
        out["programs"] = [p.get("programType") for p in progs]
    out["seller_setup_saved"] = cfg.settings_file.exists()
    return out


def _draft_from_args(a) -> dict:
    if a.from_json:
        with open(a.from_json) as f:
            return json.load(f)
    aspects = dict(kv.split("=", 1) for kv in (a.aspect or []))
    return {"sku": a.sku, "title": a.title, "description": a.description, "condition": a.condition,
            "condition_notes": a.notes, "price": a.price, "category_id": a.category,
            "image_urls": a.image or [], "local_images": [str(Path(p).expanduser().resolve()) for p in (a.photo or [])],
            "aspects": aspects, "quantity": a.quantity}


def main(argv: list[str]) -> None:
    p = argparse.ArgumentParser(prog="ecom-agent mp", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("connect")
    c.add_argument("--scopes", choices=["readonly", "listing"], default="readonly")
    sub.add_parser("status")
    sub.add_parser("setup")
    sub.add_parser("disconnect")
    sub.add_parser("test-listing")
    d = sub.add_parser("draft")
    d.add_argument("--from-json", help="draft fields in a JSON file")
    d.add_argument("--sku"); d.add_argument("--title"); d.add_argument("--description")
    d.add_argument("--condition", default="USED_EXCELLENT"); d.add_argument("--notes")
    d.add_argument("--price", type=float); d.add_argument("--category")
    d.add_argument("--image", action="append", help="https photo URL (repeat for more)")
    d.add_argument("--photo", action="append", help="photo file on this computer, uploaded at approval (repeatable)")
    d.add_argument("--aspect", action="append", help="item specific, e.g. Brand=Canon (repeatable)")
    d.add_argument("--quantity", type=int, default=1)
    a = p.parse_args(argv)
    cfg = config_from_env()

    if a.cmd == "connect":
        _connect(cfg, a.scopes)
    elif a.cmd == "status":
        _print(_status(cfg))
    elif a.cmd == "setup":
        _print(seller_setup.ensure_setup(MarketplaceClient(cfg)))
    elif a.cmd == "disconnect":
        print("Local sign-in removed." if auth.disconnect(cfg) else "Nothing to remove.")
        print("To fully revoke, also remove the app in your account's permission settings.")
    elif a.cmd in ("draft", "test-listing"):
        if a.cmd == "test-listing":
            if cfg.env != "sandbox":
                raise SystemExit("test-listing only runs in Sandbox (EBAY_ENV=sandbox).")
            draft = {"sku": f"SBX-TEST-{int(time.time())}", "title": "Canon AE-1 Program 35mm Film Camera - Sandbox Test",
                     "description": "Sandbox test listing created by the E-commerce AI Agent. Not a real item.",
                     "condition": "USED_EXCELLENT", "price": 199.00, "category_id": "15230",
                     "image_urls": [SAMPLE_IMAGE],
                     "aspects": {"Brand": "Canon", "Model": "AE-1 Program", "Type": "SLR", "Format": "35mm"}}
        else:
            draft = _draft_from_args(a)
        res = approvals.propose(ledger_from_env(), "publish_listing", draft,
                                reason=f"{cfg.env} listing draft")
        print(f"\nDraft staged for {cfg.env.upper()}: {draft['title']} at ${float(draft['price']):.2f}")
        print("Nothing is live yet. Review it, then publish with:\n")
        print(f"  ecom-agent approve {res['action_id']}\n")
