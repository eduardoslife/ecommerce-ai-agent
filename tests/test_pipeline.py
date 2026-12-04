"""Automatic pipeline with a fake Claude client (no network)."""

from types import SimpleNamespace

from ecom_agent.agent import pipeline

RAW = {
    "checklist_category": "camera", "brand": "Canon", "model": "PowerShot SX740 HS", "variant": "Silver",
    "condition_summary": "Excellent", "identification_confidence": 0.97,
    "observations": [{"id": "serial_plate", "result": "unclear", "note": "not shown"},
                     {"id": "print_quality", "result": "pass", "note": "crisp"},
                     {"id": "mount_condition", "result": "pass", "note": "clean"},
                     {"id": "lens_glass", "result": "unclear", "note": "not shown"},
                     {"id": "body_match", "result": "pass", "note": "matches"},
                     {"id": "region_market", "result": "unclear", "note": "check menus"}],
    "comps": [{"price": 625, "sold": True, "source": "eBay"}, {"price": 625, "sold": True, "source": "forum"},
              {"price": 568, "sold": False, "source": "eBay"}, {"price": 559, "sold": False, "source": "eBay"},
              {"price": 675, "sold": True, "source": "StockX"}],
    "shipping": {"cost_usd": 15, "weight_lb": 1.5, "package": "small box, insured"},
    "listing": {"title": "Canon PowerShot SX740 HS 20.3MP 4K Digital Camera 40x Zoom Wi-Fi Silver",
                "description": "Clean camera.", "condition": "USED_EXCELLENT", "category_id": "31388",
                "aspects": {"Brand": "Canon", "Model": "PowerShot SX740 HS"}},
    "photo_requests": ["serial number label"],
}


class FakeClient:
    def __init__(self, first_pause=False):
        self.calls, self.first_pause = [], first_pause
        self.messages = SimpleNamespace(create=self.create)

    def create(self, **kw):
        self.calls.append(kw)
        if self.first_pause and len(self.calls) == 1:
            return SimpleNamespace(stop_reason="pause_turn", content=[SimpleNamespace(type="text", text="searching")])
        block = SimpleNamespace(type="tool_use", name="report_analysis", input=RAW)
        return SimpleNamespace(stop_reason="tool_use", content=[block])


def test_analyze_builds_draft_and_verdict(tmp_path):
    photo = tmp_path / "a.jpg"; photo.write_bytes(b"\xff\xd8notreallyjpeg")
    client = FakeClient(first_pause=True)
    d = pipeline.analyze([photo], 100, "tested, includes charger", client=client)
    v = d["analysis"]["verdict"]
    assert v["decision"] == "BUY" and v["risk_level"] == "low"
    assert d["price"] == 649.99 and d["category_id"] == "31388" and len(d["title"]) <= 80
    assert d["local_images"] == [str(photo)] and d["analysis"]["cost"] == 100
    assert len(client.calls) == 2  # continued after pause_turn
    tools = client.calls[0]["tools"]
    assert tools[0]["name"] == "web_search" and tools[1]["name"] == "report_analysis"
    assert any(b.get("type") == "image" for b in client.calls[0]["messages"][0]["content"])


def test_list_price_rounds_above_median():
    assert pipeline.list_price([60, 65, 70]) == 67.99


def test_missing_checks_ask_for_more_photos(tmp_path):
    photo = tmp_path / "a.jpg"; photo.write_bytes(b"x")
    thin = {**RAW, "observations": RAW["observations"][:2]}
    client = FakeClient(); client.create = lambda **kw: SimpleNamespace(stop_reason="tool_use",
        content=[SimpleNamespace(type="tool_use", name="report_analysis", input=thin)])
    client.messages = SimpleNamespace(create=client.create)
    assert pipeline.analyze([photo], 100, client=client)["analysis"]["verdict"]["decision"] == "NEED_MORE_PHOTOS"
