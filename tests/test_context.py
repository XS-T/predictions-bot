"""Live market context: web search with verified sources, recorded with a timestamp, learned from without hindsight."""
import json

import httpx
import numpy as np
import pandas as pd
import pytest

from app import advisors, assist, context
from app.db import ContextSignal, session, set_setting


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    set_setting("assist_keys", {})
    set_setting("assist_config", {})
    monkeypatch.setenv("ZAI_API_KEY", "zai-key-0123456789abcdef")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-v1-0123456789abcdef")
    with session() as s:
        s.query(ContextSignal).delete()
    context.state.update(running=False, last_error=None)


def _resp(url, body):
    return httpx.Response(200, request=httpx.Request("POST", url), json=body)


def test_web_search_requests_and_the_sources_they_return(monkeypatch):
    sent = []

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.append(__import__("copy").deepcopy(json))
        if "openrouter" in url:
            if json.get("tools"):
                return httpx.Response(400, request=httpx.Request("POST", url), json={"error": {"message": "tools not supported"}})
            return _resp(url, {"choices": [{"message": {"content": "{}", "annotations": [
                {"type": "url_citation", "url_citation": {"url": "https://example.com/a", "title": "A"}}]}}]})
        return _resp(url, {"choices": [{"message": {"content": "{}"}}],
                           "web_search": [{"title": "B", "link": "https://news.example/b", "publish_date": "2026-12-13"}]})
    monkeypatch.setattr(assist.httpx, "post", fake_post)
    _t, _u, src = assist._chat("zai", "glm-5.3", [{"role": "user", "content": "x"}], json_mode=True, web=True)
    ws = sent[-1]["tools"][0]
    assert ws["type"] == "web_search" and ws["web_search"]["enable"] and ws["web_search"]["search_result"]
    assert "response_format" not in sent[-1], "no JSON mode alongside the search tool"
    assert src == [{"url": "https://news.example/b", "title": "B", "date": "2026-12-13"}]
    _t, _u, src = assist._chat("openrouter", "openai/gpt-5.1", [{"role": "user", "content": "x"}], json_mode=True, web=True)
    assert sent[-2]["tools"][0]["type"] == "openrouter:web_search", "the web search tool first"
    assert sent[-1]["plugins"] == [{"id": "web", "max_results": assist.WEB_SEARCH_RESULTS}], "then the plugin form"
    assert src[0]["url"] == "https://example.com/a"
    with pytest.raises(RuntimeError, match="can't search the web"):
        assist._chat("zai", "glm-5.3-flash", [], json_mode=False, web=True)
    with pytest.raises(ValueError, match="can't search the web"):
        assist.save_config({"provider": "zai", "model": "glm-5.3-flash", "web": True}, "admin")


def test_only_readings_backed_by_real_search_results_count(monkeypatch):
    assist.save_config({"provider": "zai", "model": "glm-5.3", "mode": "suggest", "context": True}, "admin")
    answer = {"market": "Quiet ahead of CPI.", "coins": {
        "BTC/USD": {"sentiment": 0.4, "event_risk": 0.3, "summary": "ETF inflows.",
                    "events": [{"title": "Inflows", "url": "https://www.news.example/btc/", "date": "2026-12-13"}]},
        "ETH/USD": {"sentiment": -0.9, "event_risk": 0.9, "summary": "Made up.",
                    "events": [{"title": "Not real", "url": "https://invented.example/x"}]},
        "SOL/USD": {"sentiment": 5, "event_risk": -2, "summary": "Out of range.",
                    "events": [{"title": "S", "url": "https://news.example/sol"}]}}}
    monkeypatch.setattr(assist, "_chat", lambda *a, **k: (json.dumps(answer), {}, [
        {"url": "https://news.example/btc", "title": "Inflows"}, {"url": "https://news.example/sol", "title": "S"}]))
    monkeypatch.setattr(context, "get_settings", lambda: {"symbols": ["BTC/USD", "ETH/USD", "SOL/USD"]})
    r = context.run("test")
    assert r["ok"], r
    got = {c["symbol"]: c for c in context.latest()["coins"]}
    assert got["BTC/USD"]["sentiment"] == 0.4 and got["BTC/USD"]["sources"] == 1
    assert got["ETH/USD"]["sentiment"] == 0 and got["ETH/USD"]["event_risk"] == 0 and "unverified" in got["ETH/USD"]["summary"]
    assert got["SOL/USD"]["sentiment"] == 1.0 and got["SOL/USD"]["event_risk"] == 0.0, "clamped to range"
    monkeypatch.setattr(assist, "_chat", lambda *a, **k: (json.dumps(answer), {}, []))
    r = context.run("test")
    assert not r["ok"] and "no results" in r["msg"], "no search results: nothing recorded"


def test_features_never_use_a_reading_from_after_the_decision(monkeypatch):
    assist.save_config({"context_hours": 4}, "admin")   # stale after 2*4+1 = 9 hours
    with session() as s:
        s.add_all([ContextSignal(symbol="BTC/USD", ts=10_000, sentiment=0.5, event_risk=0.2, n_sources=2),
                   ContextSignal(symbol="BTC/USD", ts=20_000, sentiment=-0.5, event_risk=0.7, n_sources=1)])
    T = np.array([9_999, 10_000, 15_000, 20_001, 20_000 + 9 * 3600 + 1])
    f = context.features("BTC/USD", T)
    assert f["has_ctx"].tolist() == [0, 1, 1, 1, 0]
    assert np.isnan(f["ctx_sentiment"].iloc[0]) and f["ctx_sentiment"].iloc[2] == 0.5 and f["ctx_sentiment"].iloc[3] == -0.5
    assert f["ctx_age_h"].iloc[2] == pytest.approx(5000 / 3600)
    assert context.features("ETH/USD", T)["has_ctx"].sum() == 0


def test_the_master_sees_context_alongside_the_teachers():
    with session() as s:
        s.add(ContextSignal(symbol="BTC/USD", ts=1_700_000_000, sentiment=0.3, event_risk=0.1, n_sources=3))
    f = pd.DataFrame({"ts": [1_700_000_000 - 7200, 1_700_000_000 + 3600]})  # decisions at candle close: ts + 1h
    out = advisors.attach(f, "BTC/USD", 3600, {"use_cptb": False, "use_pcbp": False})
    assert set(context.CONTEXT_FEATURES) <= set(out.columns) and set(context.CONTEXT_FEATURES) <= set(advisors.ADVISOR_FEATURES)
    assert out["has_ctx"].tolist() == [0.0, 1.0] and out["ctx_sources"].iloc[1] == 3
