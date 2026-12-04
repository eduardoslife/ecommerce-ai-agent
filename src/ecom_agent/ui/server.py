"""Local approval dashboard: `ecom-agent ui`.

A small web server that runs only on this computer (127.0.0.1). It shows
the approval queue as cards with photos, the agent's verdict, authenticity
risk and a profit breakdown, and lets the owner edit, approve or reject.
Approve calls the same approval gate and audit log as the CLI.

Safety:
- Listens on 127.0.0.1 only by default; other devices can't reach it.
- `--phone` opts in to your home Wi-Fi so your iPhone can open it. It then
  uses a saved token (kept in ~/.ecom_agent/ui-token, owner-only) so a Home
  Screen shortcut keeps working; `--new-token` replaces it. Traffic on the
  Wi-Fi is plain HTTP, so use it on a network you trust, or over Tailscale
  when away from home.
- Every request needs a random session token (printed at startup), so other
  websites open in the browser can't trigger an approval.
- The Host header must be localhost, an IP address, or a .local / .ts.net
  name, which blocks DNS-rebinding tricks.
- Photos are served only if they belong to a draft in the queue.
"""

from __future__ import annotations

import ipaddress
import json
import mimetypes
import os
import re
import secrets
import socket
import time
import webbrowser
from dataclasses import asdict
from email.parser import BytesParser
from email.policy import default as email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import approvals
from ..ledger.backends import ledger_from_env
from ..marketplace.config import STATE_DIR
from ..pricing import FeeModel, max_buy_price, net_profit, roi

HTML = Path(__file__).with_name("index.html")
PHOTO_DIR = STATE_DIR / "photos"
TARGET_PROFIT = 40.0
MIN_ROI = 0.30
MAX_UPLOAD = 60 * 1024 * 1024


def economics(payload: dict) -> dict | None:
    """Profit breakdown for a listing draft at its list price."""
    a = payload.get("analysis") or {}
    try:
        price = float(payload.get("price") or 0)
    except (TypeError, ValueError):
        return None
    if price <= 0:
        return None
    cost = float(a.get("cost") or 0)
    ship = float(a.get("shipping") or 0)
    fees = FeeModel().fees(price)
    profit = net_profit(price, cost, shipping_cost=ship)
    return {"price": price, "platform_fees": fees, "shipping": ship, "cost": cost, "profit": profit,
            "roi_pct": round(100 * roi(profit, cost), 1) if cost else None,
            "max_buy_for_target": max_buy_price(price, TARGET_PROFIT, shipping_cost=ship, min_roi=MIN_ROI),
            "target_profit": TARGET_PROFIT, "min_roi_pct": int(MIN_ROI * 100)}


def _env() -> dict:
    try:
        from ..marketplace.config import config_from_env
        cfg = config_from_env()
        return {"env": cfg.env, "connected": cfg.token_file.exists()}
    except Exception as e:  # missing .env etc.
        return {"env": "not configured", "connected": False, "problem": str(e)}


def _card(action_id: str, item: dict) -> dict:
    p = item["payload"]
    return {"action_id": action_id, "action": item["action"], "status": item["status"],
            "proposed_at": item.get("proposed_at"), "decided_at": item.get("decided_at"),
            "payload": {k: v for k, v in p.items() if k != "local_images"},
            "photos": [f"/photo/{action_id}/{i}" for i in range(len(p.get("local_images") or []))]
                      + list(p.get("image_urls") or []),
            "economics": economics(p), "result": item.get("result"),
            "missing_aspects": _missing(p) if item["status"] == "pending" else []}


def _missing(p: dict) -> list[dict]:
    """Required item specifics the draft lacks (empty if it can't be checked)."""
    try:
        from ..marketplace.client import MarketplaceClient
        from ..marketplace.config import config_from_env
        from ..marketplace.listing import missing_aspects, required_aspects
        c = MarketplaceClient(config_from_env())
        return missing_aspects(required_aspects(c, str(p.get("category_id", ""))), p.get("aspects") or {})
    except Exception:
        return []


def _photo_path(action_id: str, n: int) -> Path | None:
    for aid, item in approvals._load(approvals.QUEUE_FILE).items():
        if aid == action_id:
            imgs = item["payload"].get("local_images") or []
            if 0 <= n < len(imgs):
                return Path(imgs[n]).expanduser()
    return None


def _maybe_identify(photo: Path, cost: float, comps: list[float], shipping: float) -> dict | None:
    """Run the Identifier + verdict if an Anthropic API key is configured."""
    if not os.getenv("ANTHROPIC_API_KEY") or not comps:
        return None
    from ..agent.verdict import decide, identify
    ident = identify(photo)
    v = decide(ident, cost, comps, shipping_cost=shipping)
    return {"identification": ident, "verdict": asdict(v)}


def save_photos(folder_name: str, photos: list[tuple[str, bytes]]) -> list[str]:
    folder = PHOTO_DIR / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    local = []
    for i, (name, data) in enumerate(photos[:24]):
        ext = Path(name).suffix.lower() or ".jpg"
        dest = folder / f"{i + 1:02d}{ext}"
        dest.write_bytes(data)
        local.append(str(dest))
    return local


def analyze_and_stage(fields: dict, photos: list[tuple[str, bytes]], analyzer=None) -> dict:
    """Photos + price (+ notes) -> agent analysis -> staged draft for Post listing / Don't list."""
    if not photos:
        raise ValueError("add at least one photo")
    try:
        price = float(fields.get("price") or "")
    except ValueError:
        raise ValueError("enter the price you paid or the seller's asking price")
    if analyzer is None:
        if not os.getenv("ANTHROPIC_API_KEY"):
            raise RuntimeError("add ANTHROPIC_API_KEY to your .env to turn on automatic analysis")
        from ..agent.pipeline import analyze as analyzer
    local = save_photos(time.strftime("auto-%Y%m%d-%H%M%S"), photos)
    draft = analyzer(local, price, fields.get("notes", "").strip())
    out = approvals.propose(ledger_from_env(), "publish_listing", draft, reason="automatic analysis",
                            queue=approvals.QUEUE_FILE)
    return {**out, "verdict": draft["analysis"]["verdict"]["decision"]}


def create_draft(fields: dict, photos: list[tuple[str, bytes]]) -> dict:
    env = _env()["env"]
    sku = (fields.get("sku") or "").strip() or f"{'SBX-' if env == 'sandbox' else ''}ITEM-{time.strftime('%Y%m%d-%H%M%S')}"
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,50}", sku):
        raise ValueError("SKU may use letters, numbers, dot, dash and underscore only (max 50)")
    local = save_photos(sku, photos)

    def num(k, default=0.0):
        try:
            return float(fields.get(k) or default)
        except ValueError:
            raise ValueError(f"{k} must be a number")

    comps = [float(x) for x in re.split(r"[,\s]+", fields.get("comps", "")) if x.strip()]
    aspects = {}
    for line in (fields.get("aspects") or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            if k.strip() and v.strip():
                aspects[k.strip()] = v.strip()
    analysis = {"cost": num("cost"), "shipping": num("shipping"), "comps": comps,
                "notes": fields.get("notes", "").strip()}
    if fields.get("run_agent") and local:
        found = _maybe_identify(Path(local[0]), analysis["cost"], comps, analysis["shipping"])
        if found:
            analysis.update(found)
    payload = {"sku": sku, "title": fields.get("title", "").strip(), "description": fields.get("description", "").strip(),
               "condition": fields.get("condition", "USED_EXCELLENT"),
               "condition_notes": fields.get("condition_notes", "").strip() or None,
               "price": num("price"), "category_id": fields.get("category_id", "").strip(),
               "local_images": local, "aspects": aspects, "quantity": int(num("quantity", 1)), "analysis": analysis}
    payload = {k: v for k, v in payload.items() if v is not None}
    return approvals.propose(ledger_from_env(), "publish_listing", payload, reason="created in dashboard",
                             queue=approvals.QUEUE_FILE)


class Handler(BaseHTTPRequestHandler):
    token = ""
    port = 8765
    phone = False

    def log_message(self, fmt, *args):  # quiet console
        pass

    # ---- helpers
    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, obj) -> None:
        self._send(code, json.dumps(obj, default=str).encode())

    def _allowed(self) -> bool:
        if not host_ok(self.headers.get("Host") or "", self.phone):
            return False
        q = parse_qs(urlparse(self.path).query)
        given = self.headers.get("X-Token") or (q.get("t") or [""])[0]
        return secrets.compare_digest(given, self.token)

    def _body(self) -> bytes:
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_UPLOAD:
            raise ValueError("upload too large (60 MB max)")
        return self.rfile.read(n)

    def _form(self) -> tuple[dict, list]:
        ctype = self.headers.get("Content-Type", "")
        if "multipart/form-data" not in ctype:
            raise ValueError("expected a form upload")
        msg = BytesParser(policy=email_policy).parsebytes(
            f"Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n".encode() + self._body())
        fields, photos = {}, []
        for part in msg.iter_parts():
            name = part.get_param("name", header="content-disposition")
            fname = part.get_filename()
            if fname:
                data = part.get_payload(decode=True) or b""
                if data:
                    photos.append((fname, data))
            elif name:
                fields[name] = part.get_content().strip() if part.get_content_maintype() == "text" else ""
        return fields, photos

    # ---- routes
    def do_GET(self):
        if not self._allowed():
            return self._send(403, b"Forbidden: open the link printed in Terminal.", "text/plain")
        path = urlparse(self.path).path
        if path == "/":
            return self._send(200, HTML.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/state":
            data = approvals._load(approvals.QUEUE_FILE)
            pend = [_card(k, v) for k, v in data.items() if v["status"] == "pending" and v["action"] == "publish_listing"]
            hist = [_card(h["action_id"], h) for h in approvals.history(approvals.QUEUE_FILE) if h["action"] == "publish_listing"]
            return self._json(200, {**_env(), "pending": pend, "history": hist[:20],
                                    "agent_available": bool(os.getenv("ANTHROPIC_API_KEY"))})
        m = re.fullmatch(r"/photo/([0-9a-f]{6})/(\d+)", path)
        if m:
            p = _photo_path(m.group(1), int(m.group(2)))
            if not p or not p.is_file():
                return self._send(404, b"not found", "text/plain")
            return self._send(200, p.read_bytes(), mimetypes.guess_type(p.name)[0] or "image/jpeg")
        return self._send(404, b"not found", "text/plain")

    def do_POST(self):
        if not self._allowed():
            return self._json(403, {"error": "forbidden"})
        path = urlparse(self.path).path
        try:
            led = ledger_from_env()
            if path in ("/api/approve", "/api/reject"):
                body = json.loads(self._body() or b"{}")
                out = approvals.decide(led, body["action_id"], approve=(path == "/api/approve"),
                                       queue=approvals.QUEUE_FILE)
                return self._json(200, out)
            if path == "/api/restore":
                body = json.loads(self._body() or b"{}")
                return self._json(200, approvals.restore(led, body["action_id"], queue=approvals.QUEUE_FILE))
            if path == "/api/edit":
                body = json.loads(self._body() or b"{}")
                allowed = {"title", "description", "condition", "condition_notes", "price", "category_id", "aspects"}
                changes = {k: v for k, v in body.get("changes", {}).items() if k in allowed}
                if "price" in changes:
                    changes["price"] = float(changes["price"])
                if "aspects" in changes:  # merge item specifics; an empty value removes one
                    cur = dict(approvals.pending(approvals.QUEUE_FILE).get(body["action_id"], {})
                               .get("payload", {}).get("aspects") or {})
                    for k, val in (changes["aspects"] or {}).items():
                        k, val = str(k).strip()[:65], str(val).strip()[:65]
                        if k:
                            cur.pop(k, None) if not val else cur.__setitem__(k, val)
                    changes["aspects"] = cur
                return self._json(200, approvals.update_pending(led, body["action_id"], changes,
                                                                 queue=approvals.QUEUE_FILE))
            if path == "/api/draft":
                fields, photos = self._form()
                return self._json(200, create_draft(fields, photos))
            if path == "/api/analyze":
                fields, photos = self._form()
                return self._json(200, analyze_and_stage(fields, photos))
            return self._json(404, {"error": "not found"})
        except (KeyError, ValueError, RuntimeError) as e:
            return self._json(400, {"error": str(e).strip('"')})


def host_ok(host_header: str, phone: bool) -> bool:
    """Local names only. With --phone, also IP addresses and .local / Tailscale
    names. Arbitrary domain names are refused, which defeats DNS rebinding."""
    h = host_header.strip().lower()
    host = h[1:h.index("]")] if h.startswith("[") and "]" in h else h.split(":")[0]
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    if not phone:
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return host.endswith(".local") or host.endswith(".ts.net")


def lan_ip() -> str:
    """This computer's address on the Wi-Fi (no packets are sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def saved_token(new: bool = False) -> str:
    f = STATE_DIR / "ui-token"
    if f.exists() and not new:
        tok = f.read_text().strip()
        if len(tok) >= 20:
            return tok
    f.parent.mkdir(parents=True, exist_ok=True)
    tok = secrets.token_urlsafe(24)
    f.write_text(tok)
    f.chmod(0o600)
    return tok


def serve(port: int = 8765, open_browser: bool = True, phone: bool = False, new_token: bool = False) -> None:
    from ..marketplace.config import load_dotenv
    load_dotenv()
    Handler.token = saved_token(new_token) if phone else secrets.token_urlsafe(18)
    Handler.port = port
    Handler.phone = phone
    server = ThreadingHTTPServer(("0.0.0.0" if phone else "127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/?t={Handler.token}"
    if phone:
        from .autostart import links
        phone_lines = "\n".join(f"iPhone, {n}: {u}" for n, u in links(port))
        print(f"\nApproval dashboard running for your iPhone.\nThis computer: {url}\n"
              f"{phone_lines}\n\n"
              "Send the iPhone link to yourself (AirDrop or Notes), open it in Safari, then\n"
              "Share > Add to Home Screen. Keep the Mac awake: run with `caffeinate -i`,\n"
              "or set it up once with: ecom-agent ui --autostart on\n\nPress Control+C to stop.")
    else:
        print(f"\nApproval dashboard running on this computer only.\nOpen: {url}\n\nPress Control+C to stop.")
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()
