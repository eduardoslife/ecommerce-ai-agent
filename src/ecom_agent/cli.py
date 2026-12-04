"""Command line: `ecom-agent <command>`.

  serve                         start the MCP server (stdio)
  analyze <photos> --price N    automatic: verdict + listing draft from photos (needs API key)
  stage <report.json|-> --price N [--photos ...] [--dry-run]
                                verdict + queued draft from an analysis done in the Claude app
  verdict ...                   photo to buy/pass verdict
  mp <command>                  marketplace: connect, status, setup, draft, test-listing
  ui [--port 8765] [--phone] [--new-token] [--autostart on|off] [--link]
                                approval dashboard; --phone opens it to your iPhone (Wi-Fi or Tailscale);
                                --autostart on keeps it running; --link prints the iPhone links
  import <report.csv> [--summary-total N] [--commit]
                                import an eBay Transaction report and reconcile
  report <profit|categories|sources|aging|month> [YYYY-MM]
  pending                       list proposals waiting for approval
  approve <id> / reject <id>    the human approval gate
"""

from __future__ import annotations

import argparse
import json
import sys

from . import approvals, importers
from .ledger import reports
from .ledger.backends import ledger_from_env


def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["serve"]:
        from .mcp_server import run
        return run()
    if argv[:1] == ["mp"]:
        from .marketplace.cli import main as mp_main
        try:
            return mp_main(argv[1:])
        except (RuntimeError, ValueError) as e:  # includes auth and API errors
            raise SystemExit(f"Error: {e}")
    if argv[:1] == ["ui"]:
        from .ui.server import serve
        ap = argparse.ArgumentParser(prog="ecom-agent ui")
        ap.add_argument("--port", type=int, default=8765)
        ap.add_argument("--phone", action="store_true", help="also reachable from your iPhone on the same Wi-Fi")
        ap.add_argument("--new-token", action="store_true", help="replace the saved phone link")
        ap.add_argument("--no-browser", action="store_true", help="don't open a browser window")
        ap.add_argument("--autostart", choices=["on", "off"], help="run the dashboard (phone mode) whenever you're logged in")
        ap.add_argument("--link", action="store_true", help="print the iPhone links and exit")
        a = ap.parse_args(argv[1:])
        if a.autostart or a.link:
            from .ui import autostart
            if a.autostart:
                print(autostart.turn_on(a.port) if a.autostart == "on" else autostart.turn_off())
            if a.link or a.autostart == "on":
                for name, url in autostart.links(a.port):
                    print(f"{name}: {url}")
            return None
        return serve(a.port, open_browser=not a.no_browser, phone=a.phone, new_token=a.new_token)
    if argv[:1] == ["stage"]:
        from .chat_stage import main as stage_main
        return stage_main(argv[1:])
    if argv[:1] == ["analyze"]:
        ap = argparse.ArgumentParser(prog="ecom-agent analyze", description="Photos + price -> verdict and staged listing draft")
        ap.add_argument("photos", nargs="+")
        ap.add_argument("--price", type=float, required=True, help="price you paid or the asking price")
        ap.add_argument("--notes", default="", help="what the photos can't show, e.g. 'tested, includes charger'")
        a = ap.parse_args(argv[1:])
        from .marketplace.config import load_dotenv
        load_dotenv()
        from .agent.pipeline import analyze
        try:
            draft = analyze(a.photos, a.price, a.notes)
        except (RuntimeError, ValueError) as e:
            raise SystemExit(f"Error: {e}")
        res = approvals.propose(ledger_from_env(), "publish_listing", draft, reason="automatic analysis")
        v = draft["analysis"]["verdict"]
        print(f"\n{v['decision']}: {draft['title']}")
        print(f"List at ${draft['price']:.2f} · profit at asking ${v['profit_at_asking']:.2f} · risk {v['risk_level']} ({v['risk_score']}/100)")
        for r in v["reasons"]:
            print(f"  - {r}")
        print(f"\nReview it in the dashboard (ecom-agent ui), or: ecom-agent approve {res['action_id']} / reject {res['action_id']}")
        return
    if argv[:1] == ["verdict"]:
        from .agent.verdict import main as verdict_main
        return verdict_main(argv[1:])

    p = argparse.ArgumentParser(prog="ecom-agent", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    imp = sub.add_parser("import")
    imp.add_argument("report")
    imp.add_argument("--summary-total", type=float, help="Net total from the Financial Summary page")
    imp.add_argument("--commit", action="store_true", help="Write new orders to the Sales tab")
    rep = sub.add_parser("report")
    rep.add_argument("kind", choices=["profit", "categories", "sources", "aging", "month"])
    rep.add_argument("month", nargs="?")
    sub.add_parser("pending")
    for name in ("approve", "reject"):
        sub.add_parser(name).add_argument("action_id")
    a = p.parse_args(argv)
    led = ledger_from_env()

    if a.cmd == "import":
        res = importers.import_file(a.report)
        _print(importers.reconcile(res, a.summary_total))
        if a.commit:
            have = {s["order_id"] for s in led.read("Sales")}
            new = [s for s in res.sales if s["order_id"] not in have]
            for s in new:
                led.append("Sales", s)
            print(f"Wrote {len(new)} new orders ({len(res.sales) - len(new)} already in the ledger).")
    elif a.cmd == "report":
        fn = {"profit": reports.profit_by_item, "categories": reports.return_by_category,
              "sources": reports.best_sourcing_channels, "aging": reports.inventory_aging}
        if a.kind == "month":
            if not a.month:
                p.error("report month needs YYYY-MM")
            _print(reports.monthly_summary(led, a.month))
        else:
            _print(fn[a.kind](led))
    elif a.cmd == "pending":
        _print(approvals.pending())
    else:
        try:
            _print(approvals.decide(led, a.action_id, approve=(a.cmd == "approve")))
        except (RuntimeError, ValueError, KeyError) as e:
            raise SystemExit(f"Error: {e}. Nothing was published; the draft is still pending.")


if __name__ == "__main__":
    main()
