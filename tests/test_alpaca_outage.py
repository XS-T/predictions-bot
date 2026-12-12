"""Alpaca unreachable (maintenance, outage): calls fail fast instead of each waiting out timeouts and retries."""
import httpx
import pytest

from app import alpaca_client as ac


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    ac._outage.clear()
    monkeypatch.setattr(ac.time, "sleep", lambda _s: None)
    yield
    ac._outage.clear()


def _client(handler):
    c = ac.AlpacaClient("k", "s", "paper")
    c.http = httpx.Client(transport=httpx.MockTransport(handler))
    return c


def test_an_unreachable_host_fails_fast_then_recovers(monkeypatch):
    calls = {"n": 0}
    up = {"ok": False}

    def handler(req):
        calls["n"] += 1
        if not up["ok"]:
            raise httpx.ConnectTimeout("timed out", request=req)
        return httpx.Response(200, json={"status": "ACTIVE"})
    c = _client(handler)
    with pytest.raises(ac.AlpacaError, match="Network error"):
        c.account()
    assert calls["n"] == 2, "a connection failure is tried twice, not three times"
    assert ac.outage("paper-api.alpaca.markets")
    for _ in range(5):
        with pytest.raises(ac.AlpacaError, match="unreachable since"):
            c.account()
    assert calls["n"] == 2, "while it's down, nothing waits on the network"
    # the data host is tracked separately
    assert ac.outage("data.alpaca.markets") is None
    # after the pause it's tried again, and success clears the outage
    up["ok"] = True
    now = ac.time.time()
    monkeypatch.setattr(ac.time, "time", lambda: now + ac.OUTAGE_SECONDS + 1)
    assert c.account()["status"] == "ACTIVE" and ac.outage() is None


def test_a_server_error_is_not_an_outage():
    def handler(req):
        return httpx.Response(503, text="maintenance")
    c = _client(handler)
    with pytest.raises(ac.AlpacaError, match="503"):
        c.account()
    assert ac.outage() is None, "Alpaca answered, so it's reachable; normal retries apply"
