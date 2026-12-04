"""Human approval gate for every write action.

The agent can only *propose* a change (log a purchase, record a sale,
mark an item listed). Proposals wait in a queue file. A person commits
them from the command line with `ecom-agent approve <id>`, a channel the
model has no tool for. Every proposal, approval and rejection is written
to the ActionLog tab, so there is a full audit trail.
"""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path

from .ledger.backends import Ledger
from .ledger.schema import validate

QUEUE_FILE = Path(os.getenv("APPROVAL_QUEUE", Path.home() / ".ecom_agent" / "pending.json"))

# What each action does to the ledger once approved.
ACTIONS = {
    "log_purchase": ("Inventory", "append"),
    "record_sale": ("Sales", "append"),
    "log_expense": ("Expenses", "append"),
    "update_item": ("Inventory", "update"),
    "publish_listing": ("Marketplace", "api"),
}


def _publish_listing(payload: dict) -> dict:
    """Default executor for publish_listing: runs only after owner approval."""
    from .marketplace.client import MarketplaceClient
    from .marketplace.config import config_from_env
    from .marketplace.listing import publish
    return publish(MarketplaceClient(config_from_env()), payload)


EXECUTORS = {"publish_listing": _publish_listing}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _load(queue: Path) -> dict:
    return json.loads(queue.read_text()) if queue.exists() else {}


def _save(queue: Path, data: dict) -> None:
    queue.parent.mkdir(parents=True, exist_ok=True)
    queue.write_text(json.dumps(data, indent=2))


def _log(ledger: Ledger, action_id: str, action: str, status: str, actor: str, details: dict) -> None:
    ledger.append("ActionLog", {
        "timestamp": _now(), "action_id": action_id, "action": action,
        "status": status, "actor": actor, "details": json.dumps(details, sort_keys=True),
    })


def propose(ledger: Ledger, action: str, payload: dict, reason: str = "",
            queue: Path = QUEUE_FILE) -> dict:
    """Stage a change. Nothing is written to the business tabs yet."""
    if action not in ACTIONS:
        raise ValueError(f"unknown action {action!r}; expected one of {sorted(ACTIONS)}")
    tab, mode = ACTIONS[action]
    if mode == "append":
        problems = validate(tab, payload)
        if problems:
            raise ValueError("; ".join(problems))
    elif mode == "api":
        from .marketplace.listing import validate_draft
        problems = validate_draft(payload)
        if problems:
            raise ValueError("; ".join(problems))
    elif not {"sku", "changes"} <= set(payload):
        raise ValueError("update_item needs 'sku' and 'changes'")
    action_id = secrets.token_hex(3)
    data = _load(queue)
    data[action_id] = {"action": action, "payload": payload, "reason": reason,
                       "proposed_at": _now(), "status": "pending"}
    _save(queue, data)
    _log(ledger, action_id, action, "proposed", "agent", payload)
    return {"action_id": action_id, "status": "pending",
            "next_step": f"A person must run: ecom-agent approve {action_id}"}


def pending(queue: Path = QUEUE_FILE) -> dict:
    return {k: v for k, v in _load(queue).items() if v["status"] == "pending"}


def decide(ledger: Ledger, action_id: str, approve: bool, actor: str = "owner",
           queue: Path = QUEUE_FILE, executors: dict | None = None) -> dict:
    """Commit or reject a staged change. Called from the CLI, never by the agent."""
    data = _load(queue)
    item = data.get(action_id)
    if not item or item["status"] != "pending":
        raise KeyError(f"no pending action {action_id!r}")
    result = None
    if approve:
        tab, mode = ACTIONS[item["action"]]
        p = item["payload"]
        if mode == "api":
            result = (executors or EXECUTORS)[item["action"]](p)
            item["result"] = result
            if result.get("listing_id"):  # mark the item listed in the ledger, if it's there
                try:
                    ledger.update("Inventory", "sku", p["sku"], {"status": "listed",
                                  "listed_date": _now()[:10], "list_price": p["price"]})
                except Exception:
                    pass
        elif mode == "append":
            ledger.append(tab, p)
        elif not ledger.update(tab, "sku", p["sku"], p["changes"]):
            raise KeyError(f"sku {p['sku']!r} not found in {tab}")
    item["status"] = "approved" if approve else "rejected"
    item["decided_at"] = _now()
    _save(queue, data)
    _log(ledger, action_id, item["action"], item["status"], actor,
         {**item["payload"], **({"result": result} if result else {})})
    out = {"action_id": action_id, "status": item["status"]}
    if result:
        out["result"] = result
    return out


def restore(ledger: Ledger, action_id: str, actor: str = "owner", queue: Path = QUEUE_FILE) -> dict:
    """Undo a discard: put a rejected draft back in the queue. Logged as 'restored'."""
    data = _load(queue)
    item = data.get(action_id)
    if not item or item["status"] != "rejected":
        raise KeyError(f"no discarded draft {action_id!r}")
    item["status"] = "pending"
    item.pop("decided_at", None)
    item["restored_at"] = _now()
    _save(queue, data)
    _log(ledger, action_id, item["action"], "restored", actor, {"sku": item["payload"].get("sku")})
    return {"action_id": action_id, "status": "pending"}


def history(queue: Path = QUEUE_FILE, limit: int = 50) -> list[dict]:
    """Decided actions, newest first, with any result (e.g. listing ID)."""
    done = [{"action_id": k, **v} for k, v in _load(queue).items() if v["status"] != "pending"]
    return sorted(done, key=lambda r: r.get("decided_at", ""), reverse=True)[:limit]


def update_pending(ledger: Ledger, action_id: str, changes: dict, actor: str = "owner",
                   queue: Path = QUEUE_FILE) -> dict:
    """Owner edits a staged draft before deciding. Re-validates and logs the edit."""
    data = _load(queue)
    item = data.get(action_id)
    if not item or item["status"] != "pending":
        raise KeyError(f"no pending action {action_id!r}")
    merged = {**item["payload"], **changes}
    tab, mode = ACTIONS[item["action"]]
    if mode == "api":
        from .marketplace.listing import validate_draft
        problems = validate_draft(merged)
    elif mode == "append":
        problems = validate(tab, merged)
    else:
        problems = []
    if problems:
        raise ValueError("; ".join(problems))
    item["payload"] = merged
    item["edited_at"] = _now()
    _save(queue, data)
    _log(ledger, action_id, item["action"], "edited", actor, changes)
    return {"action_id": action_id, "status": "pending"}
