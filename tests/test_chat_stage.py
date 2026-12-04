import json

import pytest

from ecom_agent import approvals, chat_stage
from ecom_agent.ledger.backends import CsvLedger

REPORT = {
    "checklist_category": "audio", "brand": "Kenwood", "model": "KGC-4042A", "variant": "5-band EQ",
    "condition_summary": "Used, light dust", "identification_confidence": 0.98,
    "observations": [{"id": i, "result": r, "note": "n"} for i, r in [
        ("serial_match", "unclear"), ("logo_alignment", "pass"), ("materials", "pass"),
        ("packaging", "unclear"), ("accessories", "unclear"), ("replaced_parts", "pass")]],
    "comps": [{"price": p, "sold": True, "source": "marketplace"} for p in (249.99, 225, 185, 299, 300)],
    "shipping": {"cost_usd": 8, "weight_lb": 1.5},
    "listing": {"title": "Kenwood KGC-4042A Car Graphic Equalizer - Tested", "description": "Tested working.",
                "condition": "USED_EXCELLENT", "category_id": "79839", "aspects": {"Brand": "Kenwood"}},
}


def test_dry_run_gives_verdict_without_photos():
    d = chat_stage.build(REPORT, 60, "tested, works", [])
    s = chat_stage.summary(d)
    assert s["decision"] == "BUY" and s["list_price"] == 259.99 and s["max_buy"] > 150
    assert "local_images" not in d and d["analysis"]["source"] == "chat"
    assert d["sku"].startswith("SBX-KENWOOD-KGC-4042A-")


def test_bad_report_is_refused():
    with pytest.raises(ValueError):
        chat_stage.build({**REPORT, "comps": []}, 60, "", [])


def test_stage_queues_with_mapped_photo_paths(tmp_path, monkeypatch, capsys):
    mount = tmp_path / "mnt"; (mount / ".ecom_agent/photos/X").mkdir(parents=True)
    (mount / ".ecom_agent/photos/X/1.jpg").write_bytes(b"\xff\xd8jpeg")
    monkeypatch.setattr("ecom_agent.ledger.backends.ledger_from_env", lambda: CsvLedger(tmp_path / "led"))
    rep = tmp_path / "r.json"; rep.write_text(json.dumps(REPORT))
    q = tmp_path / "q.json"
    chat_stage.main([str(rep), "--price", "60", "--notes", "tested", "--queue", str(q),
                     "--photos", "/Users/me/.ecom_agent/photos/X/1.jpg", "--path-map", f"/Users/me={mount}"])
    out = json.loads(capsys.readouterr().out)
    item = approvals.pending(q)[out["queued"]["action_id"]]
    assert item["payload"]["local_images"] == ["/Users/me/.ecom_agent/photos/X/1.jpg"]  # Mac path kept
