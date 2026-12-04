"""Dashboard server: access control, state, edit and draft upload (no network)."""

import json
import threading

import pytest
import requests

from ecom_agent import approvals


@pytest.fixture
def ui(tmp_path, monkeypatch):
    monkeypatch.setenv("LEDGER_CSV_DIR", str(tmp_path / "ledger"))
    monkeypatch.setattr(approvals, "QUEUE_FILE", tmp_path / "q.json")
    from ecom_agent.ui import server
    monkeypatch.setattr(server, "PHOTO_DIR", tmp_path / "photos")
    monkeypatch.setattr(server, "_env", lambda: {"env": "sandbox", "connected": True})
    server.Handler.token = "tok"
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", tmp_path
    srv.shutdown()


H = {"X-Token": "tok"}


def test_requires_token_and_localhost_host(ui):
    base, _ = ui
    assert requests.get(f"{base}/api/state").status_code == 403
    assert requests.get(f"{base}/api/state", headers={**H, "Host": "evil.example"}).status_code == 403
    assert requests.post(f"{base}/api/approve", json={"action_id": "abc123"}).status_code == 403
    assert requests.get(f"{base}/?t=tok").status_code == 200


def test_draft_upload_edit_and_reject(ui):
    base, tmp = ui
    photo = tmp / "p.jpg"; photo.write_bytes(b"\xff\xd8jpeg")
    r = requests.post(f"{base}/api/draft", headers=H, files=[("photos", ("p.jpg", photo.read_bytes(), "image/jpeg"))],
                      data={"title": "Thing", "price": "30", "category_id": "139973", "description": "d",
                            "condition": "USED_GOOD", "cost": "5", "shipping": "4", "comps": "28, 32"})
    assert r.status_code == 200, r.text
    aid = r.json()["action_id"]
    state = requests.get(f"{base}/api/state", headers=H).json()
    card = state["pending"][0]
    assert card["economics"]["profit"] == round(30 - (30 * 0.136 + 0.40) - 4 - 5, 2)
    assert requests.get(f"{base}{card['photos'][0]}?t=tok").content == b"\xff\xd8jpeg"
    assert requests.post(f"{base}/api/edit", headers=H, json={"action_id": aid, "changes": {"price": "-1"}}).status_code == 400
    assert requests.post(f"{base}/api/edit", headers=H, json={"action_id": aid, "changes": {"price": "35"}}).status_code == 200
    assert requests.post(f"{base}/api/reject", headers=H, json={"action_id": aid}).json()["status"] == "rejected"
    assert requests.get(f"{base}/api/state", headers=H).json()["history"][0]["payload"]["price"] == 35.0


def test_photos_outside_queue_are_not_served(ui):
    base, _ = ui
    assert requests.get(f"{base}/photo/abcdef/0?t=tok").status_code == 404
    assert requests.get(f"{base}/photo/../../etc/passwd?t=tok").status_code == 404


def test_analyze_stages_auto_draft(ui, monkeypatch):
    base, tmp = ui
    from ecom_agent.ui import server

    def fake_analyzer(photos, price, notes):
        return {"sku": "SBX-ITEM-1", "title": "Canon PowerShot SX740 HS Silver", "description": "d", "condition": "USED_EXCELLENT",
                "price": 649.99, "category_id": "31388", "local_images": photos,
                "analysis": {"cost": price, "shipping": 15, "comps": [625], "source": "auto",
                             "verdict": {"decision": "BUY", "risk_level": "low", "risk_score": 23, "reasons": []}}}
    real = server.analyze_and_stage
    monkeypatch.setattr(server, "analyze_and_stage", lambda f, p: real(f, p, analyzer=fake_analyzer))
    r = requests.post(f"{base}/api/analyze", headers=H, files=[("photos", ("c.jpg", b"\xff\xd8x", "image/jpeg"))],
                      data={"price": "100", "notes": "tested"})
    assert r.status_code == 200 and r.json()["verdict"] == "BUY", r.text
    card = requests.get(f"{base}/api/state", headers=H).json()["pending"][0]
    assert card["payload"]["analysis"]["source"] == "auto" and card["economics"]["cost"] == 100
    assert requests.post(f"{base}/api/analyze", headers=H, files=[("photos", ("c.jpg", b"x", "image/jpeg"))],
                         data={"price": ""}).status_code == 400


def test_host_check_phone_mode():
    from ecom_agent.ui.server import host_ok
    assert host_ok("127.0.0.1:8765", False) and host_ok("localhost:8765", False)
    assert not host_ok("192.168.1.20:8765", False)          # phone mode off: LAN refused
    assert host_ok("192.168.1.20:8765", True)                # phone mode: LAN IP ok
    assert host_ok("eduardos-mac.local:8765", True)
    assert host_ok("mac.tail1234.ts.net:8765", True)
    assert host_ok("[::1]:8765", False)
    assert not host_ok("evil.example.com:8765", True)        # DNS rebinding refused


def test_saved_token_persists(tmp_path, monkeypatch):
    import ecom_agent.ui.server as srv
    monkeypatch.setattr(srv, "STATE_DIR", tmp_path)
    a = srv.saved_token(); assert srv.saved_token() == a
    assert (tmp_path / "ui-token").stat().st_mode & 0o077 == 0
    assert srv.saved_token(new=True) != a


def test_restore_discarded_draft(tmp_path):
    from ecom_agent import approvals
    from ecom_agent.ledger.backends import CsvLedger
    import pytest
    led = CsvLedger(tmp_path)
    q = tmp_path / "pending.json"
    out = approvals.propose(led, "publish_listing", {"sku": "SBX-T1", "title": "Test item", "description": "d",
                            "condition": "USED_GOOD", "price": 50, "category_id": "79839",
                            "image_urls": ["https://example.com/a.jpg"]}, queue=q)
    approvals.decide(led, out["action_id"], approve=False, queue=q)
    assert approvals.restore(led, out["action_id"], queue=q)["status"] == "pending"
    with pytest.raises(KeyError):
        approvals.restore(led, out["action_id"], queue=q)  # only discarded drafts can be restored


def test_autostart_plist_runs_phone_mode():
    from ecom_agent.ui.autostart import plist_dict
    d = plist_dict(8765, python="/x/.venv/bin/python")
    assert d["ProgramArguments"][:3] == ["/usr/bin/caffeinate", "-i", "/x/.venv/bin/python"]
    assert "--phone" in d["ProgramArguments"] and "--no-browser" in d["ProgramArguments"]
    assert d["RunAtLoad"] and d["KeepAlive"]
