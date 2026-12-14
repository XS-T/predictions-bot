"""Optional AI assist: providers only when keyed, strict limits on what it may change, safe auto-apply."""
import json

import httpx
import pytest

from app import assist, hub
from app.db import get_setting, set_setting
from tests.test_hub import H, FakeBots, login


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ("assist_keys", "assist_config", "assist_reviews", "assist_history"):
        set_setting(k, {} if k != "assist_history" else [])
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("ZAI_API_KEY", raising=False)
    assist._models_cache.clear()
    assist.state.update(running=False, last_error=None)


def test_a_provider_and_its_models_only_appear_once_its_key_is_set(monkeypatch):
    assert assist.list_models("zai") == [] and assist.list_models("openrouter") == []
    assert assist.public_config()["available"] == []
    monkeypatch.setenv("ZAI_API_KEY", "zai-key-0123456789abcdef")
    assert [m["id"] for m in assist.list_models("zai")][:2] == ["glm-5.4", "glm-5.3"]
    assert assist.public_config()["available"] == ["zai"] and assist.key_source("zai") == "environment"
    calls = []

    def fake_get(url, headers=None, timeout=None):
        calls.append((url, headers))
        return httpx.Response(200, request=httpx.Request("GET", url), json={"data": [
            {"id": "openai/gpt-5.1", "name": "GPT-5.1", "context_length": 400000, "pricing": {"prompt": "0.00000125", "completion": "0.00001"},
             "supported_parameters": ["response_format", "temperature"], "architecture": {"output_modalities": ["text"]}},
            {"id": "x/image-only", "name": "Image", "architecture": {"output_modalities": ["image"]}},
            {"id": "a/plain", "name": "Plain", "supported_parameters": ["temperature"]}]})
    monkeypatch.setattr(assist.httpx, "get", fake_get)
    assist.save_config({"openrouter_key": "sk-or-v1-0123456789abcdef"}, "admin")
    models = assist.list_models("openrouter")
    assert [m["id"] for m in models] == ["openai/gpt-5.1", "a/plain"], "JSON-capable first, image-only models dropped"
    assert models[0]["price_in"] == pytest.approx(1.25) and models[0]["json"] is True
    assert calls[0][1]["Authorization"] == "Bearer sk-or-v1-0123456789abcdef"
    assert assist.key_source("openrouter") == "dashboard"


def test_settings_validation():
    with pytest.raises(ValueError, match="key first"):
        assist.save_config({"provider": "zai"}, "admin")
    assist.save_config({"zai_key": "zai-key-0123456789abcdef"}, "admin")
    with pytest.raises(ValueError, match="Z.ai model must be one of"):
        assist.save_config({"provider": "zai", "model": "gpt-4o"}, "admin")
    cfg = assist.save_config({"provider": "zai", "model": "glm-5.3", "mode": "auto", "interval_hours": 12}, "admin")
    assert cfg["provider"] == "zai" and cfg["mode"] == "auto" and "zai-key" not in json.dumps(cfg), "keys never come back"
    cfg = assist.save_config({"clear_zai_key": True}, "admin")
    assert cfg["provider"] == "" and cfg["available"] == [], "removing the key unsets its provider"


CUR = {"entry_threshold": 0.6, "exit_threshold": 0.45, "max_position_pct": 0.1, "max_open_positions": 3,
       "stop_atr_mult": 2.0, "tp_atr_mult": 4.0, "max_daily_loss_pct": 0.03, "min_edge": 0.006, "horizon_hours": 24}


def test_clamp_keeps_only_safe_bounded_changes():
    kept, rejected = assist.clamp([
        {"setting": "entry_threshold", "value": 0.66, "reason": "overconfident"},
        {"setting": "max_position_pct", "value": 0.5},          # outside limits
        {"setting": "stop_atr_mult", "value": 3.5},              # more than 30% in one step
        {"setting": "trading_enabled", "value": 1},              # not allowed at all
        {"setting": "mode", "value": "live"},
        {"setting": "horizon_hours", "value": 13},               # not one of the choices
        {"setting": "horizon_hours", "value": 12},
        {"setting": "max_open_positions", "value": 4},
    ], CUR)
    got = {k["setting"]: k for k in kept}
    assert set(got) == {"entry_threshold", "horizon_hours", "max_open_positions"}
    assert got["max_open_positions"]["risk_up"] and got["horizon_hours"]["learning"]
    assert {r["setting"] for r in rejected} >= {"max_position_pct", "stop_atr_mult", "trading_enabled", "mode"}
    kept, rejected = assist.clamp([{"setting": "entry_threshold", "value": 0.65}], CUR, {"auto_threshold": True})
    assert not kept and "auto-tune" in rejected[0]["why"]
    kept, rejected = assist.clamp([{"setting": "tp_atr_mult", "value": 2.4}, {"setting": "stop_atr_mult", "value": 2.5}],
                                  {**CUR, "tp_atr_mult": 3.0, "stop_atr_mult": 2.0})
    assert not kept and all("below the stop" in r["why"] for r in rejected)


def _fake_review(monkeypatch, mode, suggestions):
    monkeypatch.setattr(assist, "_summary", lambda bot: {"mode": mode, "settings": {**CUR, "auto_threshold": False}})
    monkeypatch.setattr(assist, "_chat", lambda *a, **k: (json.dumps(
        {"assessment": "Overconfident lately.", "regime": "choppy", "suggestions": suggestions}), {"prompt_tokens": 900}, []))
    applied = []
    monkeypatch.setattr(assist, "apply", lambda bot, changes, user: applied.append((bot, changes)) or {})
    return applied


SUGG = [{"setting": "entry_threshold", "value": 0.66, "reason": "a"}, {"setting": "max_position_pct", "value": 0.08, "reason": "b"},
        {"setting": "max_open_positions", "value": 4, "reason": "c"}, {"setting": "min_edge", "value": 0.008, "reason": "d"}]


def test_auto_apply_only_lowers_risk_only_on_paper_and_never_retrains(monkeypatch):
    cfg = {"provider": "zai", "model": "glm-5.3", "mode": "auto"}
    applied = _fake_review(monkeypatch, "paper", SUGG)
    rev = assist.review_bot("cptb", cfg, "test")
    assert applied == [("cptb", {"entry_threshold": 0.66, "max_position_pct": 0.08})]
    assert rev["applied"] == ["entry_threshold", "max_position_pct"] and len(rev["suggestions"]) == 4
    applied = _fake_review(monkeypatch, "live", SUGG)
    assist.review_bot("cptb", cfg, "test")
    assert applied == [], "a live bot only ever gets suggestions"
    applied = _fake_review(monkeypatch, "paper", SUGG)
    assist.review_bot("cptb", {**cfg, "mode": "suggest"}, "test")
    assert applied == []


def test_bad_model_output_is_an_error_not_a_change(monkeypatch):
    monkeypatch.setattr(assist, "_summary", lambda bot: {"mode": "paper", "settings": CUR})
    monkeypatch.setattr(assist, "_chat", lambda *a, **k: ("I think you should go all in!", {}, []))
    with pytest.raises(ValueError, match="JSON"):
        assist.review_bot("hub", {"provider": "zai", "model": "glm-5.3", "mode": "auto"}, "t")
    assert assist._parse('```json\n{"assessment": "ok", "suggestions": []}\n```')["assessment"] == "ok"


def test_endpoints_and_applying_a_review_to_cptb(monkeypatch):
    fake = FakeBots()
    seen = []

    def bot_api(req):
        if req.url.host == "cptb" and req.url.path == "/api/settings" and req.method == "POST":
            seen.append(json.loads(req.content))
            fake.cptb["settings"].update(json.loads(req.content))
            return httpx.Response(200, json={"changed": json.loads(req.content)})
        return fake(req)
    monkeypatch.setattr(hub, "_client", httpx.Client(transport=httpx.MockTransport(bot_api)))
    fake.cptb["settings"].update(CUR)
    c, _ = login()
    v, _ = login("viewer1", "viewer")
    assert v.get("/api/assist").status_code == 403, "admins only"
    r = c.get("/api/assist/models", params={"provider": "zai"})
    assert r.status_code == 200 and r.json()["models"] == [], "no key, no models"
    assert c.post("/api/assist/settings", json={"zai_key": "zai-key-0123456789abcdef"}, headers=H).status_code == 200
    assert c.post("/api/assist/settings", json={"provider": "zai", "model": "glm-5.3", "mode": "suggest"}, headers=H).status_code == 200
    a = c.get("/api/assist").json()
    assert a["keys"]["zai"] == "dashboard" and "zai-key" not in json.dumps(a)
    rev = {"id": 42, "bot": "cptb", "at": 1, "suggestions": [{"setting": "exit_threshold", "value": 0.4, "current": 0.45,
           "reason": "x", "risk_up": False, "learning": False}], "rejected": [], "applied": []}
    set_setting("assist_reviews", {"cptb": rev})
    r = c.post("/api/assist/apply", json={"bot": "cptb", "review_id": 41, "settings": ["exit_threshold"]}, headers=H)
    assert r.status_code == 400 and "latest" in r.json()["detail"]
    r = c.post("/api/assist/apply", json={"bot": "cptb", "review_id": 42, "settings": ["exit_threshold"]}, headers=H)
    assert r.status_code == 200, r.text
    assert seen == [{"exit_threshold": 0.4}] and get_setting("assist_reviews")["cptb"]["applied"] == ["exit_threshold"]


def test_what_is_sent_to_the_model(monkeypatch):
    sent = []

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.append((url, headers, json))
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "choices": [{"message": {"content": '{"assessment": "fine", "suggestions": []}'}}], "usage": {"prompt_tokens": 10}})
    monkeypatch.setattr(assist.httpx, "post", fake_post)
    monkeypatch.setenv("ZAI_API_KEY", "zai-key-0123456789abcdef")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-0123456789abcdef")
    summary = assist._summary("hub")
    text = json.dumps(summary, default=str)
    assert "equity" not in text and "key" not in text.lower().replace("keys", ""), "no balances or keys"
    assert set(summary["settings"]) >= set(assist.LIMITS)
    rev = assist.review_bot("hub", {"provider": "zai", "model": "glm-5.3", "mode": "suggest", "web": False}, "t")
    url, headers, body = sent[-1]
    assert url.endswith("/chat/completions") and "api.z.ai" in url and headers["Authorization"].startswith("Bearer zai-")
    assert body["model"] == "glm-5.3" and body["response_format"] == {"type": "json_object"} and body["thinking"]["type"] == "enabled"
    assert rev["assessment"] == "fine"
    assist.review_bot("hub", {"provider": "openrouter", "model": "openai/gpt-5.1", "mode": "suggest", "web": False}, "t")
    url, headers, body = sent[-1]
    assert url == "https://openrouter.ai/api/v1/chat/completions" and "thinking" not in body
    user_msg = json.loads(body["messages"][1]["content"])
    assert user_msg["allowed"]["horizon_hours"] == {"choices": [4, 8, 12, 24, 48, 72]}
