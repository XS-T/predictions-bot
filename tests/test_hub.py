"""The hub: login + 2FA, roles, users, audit log, alerts, backups, and the CPTB/PCBP connectors."""
import json
import sqlite3
import tarfile
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app import alerts, audit, backups, config, hub, totp
from app.api import app
from app.auth import ensure_admin
from app.db import Alert, AuditLog, User, get_settings, session, set_setting

H = {"X-Requested-With": "dashboard"}
PW = "test-password-123"


# ------------------------------------------------------------------ helpers
def _code(secret, offset=0):
    return totp.code_at(secret, int(time.time()) // 30 + offset)


def _fresh_client():
    return TestClient(app)


def _reset_user(name="admin", role="admin"):
    ensure_admin()
    with session() as s:
        from app.auth import hash_pw
        u = s.query(User).filter_by(username=name).first()
        if u is None:
            u = User(username=name, password_hash=hash_pw(PW), role=role)
            s.add(u)
        u.password_hash = hash_pw(PW)
        u.role, u.disabled, u.totp_enabled, u.totp_secret, u.totp_last_step = role, False, False, None, None
        u.token_version = (u.token_version or 0) + 1
    from app.auth import _fails
    _fails.clear()


def _enroll(c, password=PW):
    r = c.post("/api/me/2fa/setup", json={"password": password}, headers=H)
    assert r.status_code == 200, r.text
    secret = r.json()["secret"]
    assert r.json()["qr_svg"].startswith("<svg") or "<svg" in r.json()["qr_svg"]
    assert c.post("/api/me/2fa/enable", json={"code": _code(secret)}, headers=H).status_code == 200
    return secret


def login(name="admin", role="admin"):
    """A logged-in client with 2FA set up. Returns (client, secret)."""
    _reset_user(name, role)
    c = _fresh_client()
    assert c.post("/api/login", json={"username": name, "password": PW}).status_code == 200
    secret = _enroll(c)
    return c, secret


# ------------------------------------------------------------------ fake CPTB / PCBP
def _bot_state(equity, symbols, model_version):
    return {"settings": {"mode": "paper", "trading_enabled": True, "kill_switch": False, "symbols": symbols,
                         "timeframe": "4h", "horizon_hours": 24},
            "account": {"equity": equity, "last_equity": equity - 10}, "positions": [],
            "model": {"version": model_version, "metrics": {"holdout": {"auc": 0.58}}}, "engine": {"phase": "waiting"}}


class FakeBots:
    """Answers the hub's internal calls like CPTB and PCBP do (both run the Crypto Bot code), and records what the
    hub sent."""

    def __init__(self):
        self.calls = []
        self.down = {"cptb": False, "pcbp": False}
        self.state = {"cptb": _bot_state(1000.0, ["BTC/USD"], 3),
                      "pcbp": _bot_state(5000.0, ["BTC/USD", "ETH/USD"], 54)}
        self.trades_of = {"cptb": [], "pcbp": []}
        self.validate_of = {"cptb": [{"name": "Engine running", "ok": True, "level": "ok", "detail": ""},
                                     {"name": "Model trained", "ok": False, "level": "fail", "detail": "no model"}],
                            "pcbp": [{"name": "Engine running", "ok": True, "level": "ok", "detail": ""}]}

    # old names the tests below still use for CPTB
    @property
    def cptb(self):
        return self.state["cptb"]

    @property
    def pcbp(self):
        return self.state["pcbp"]

    @property
    def trades(self):
        return self.trades_of["cptb"]

    @trades.setter
    def trades(self, v):
        self.trades_of["cptb"] = v

    @property
    def cptb_down(self):
        return self.down["cptb"]

    @cptb_down.setter
    def cptb_down(self, v):
        self.down["cptb"] = v

    def __call__(self, req: httpx.Request):
        host, path = req.url.host, req.url.path
        body = json.loads(req.content) if req.content else None
        self.calls.append((host, req.method, path, dict(req.headers), body))
        want = "c" * 32 if host == "cptb" else "p" * 32
        if path == "/healthz":
            return httpx.Response(503 if self.down.get(host) else 200, json={"ok": True})
        if self.down.get(host):
            raise httpx.ConnectError("down", request=req)
        if req.headers.get("x-internal-token") != want:
            return httpx.Response(401, json={"detail": "bad token"})
        st = self.state[host]
        if path == "/api/status":
            return httpx.Response(200, json=st)
        if path == "/api/trades":
            return httpx.Response(200, json=self.trades_of[host])
        if path == "/api/events":
            return httpx.Response(200, json=[])
        if path == "/api/validate":
            return httpx.Response(200, json={"checks": self.validate_of[host]})
        if path == "/api/trading":
            st["settings"]["trading_enabled"] = body["enabled"]
            return httpx.Response(200, json={"ok": True})
        if path == "/api/kill":
            st["settings"]["kill_switch"] = body["on"]
            return httpx.Response(200, json={"ok": True})
        if path == "/api/mode":
            return httpx.Response(200, json={"ok": True, "got": body})
        return httpx.Response(404, json={"detail": "Not Found"})


@pytest.fixture
def bots(monkeypatch):
    fake = FakeBots()
    monkeypatch.setattr(hub, "_client", httpx.Client(transport=httpx.MockTransport(fake)))
    return fake


@pytest.fixture
def sent(monkeypatch):
    """Capture alert deliveries instead of sending them (and run them inline)."""
    out = []
    monkeypatch.setattr(alerts, "deliver", lambda level, bot, kind, title, message, force=False:
                        out.append((level, bot, kind, title)) or {"discord": "sent"})

    class Inline:
        def __init__(self, target=None, daemon=None, **_k):
            self.t = target

        def start(self):
            self.t()
    monkeypatch.setattr(alerts.threading, "Thread", Inline)
    alerts._recent.clear()
    return out


# ------------------------------------------------------------------ login, 2FA, roles
def test_login_requires_2fa_setup_then_code():
    _reset_user()
    c = _fresh_client()
    r = c.post("/api/login", json={"username": "admin", "password": PW})
    assert r.status_code == 200 and r.json()["setup_2fa"] is True
    r = c.get("/api/status")
    assert r.status_code == 403 and r.json()["detail"] == "2FA_SETUP_REQUIRED", "nothing works until 2FA is set up"
    assert c.get("/api/me").status_code == 200, "but the account screen does"
    secret = _enroll(c)
    assert c.get("/api/status").status_code == 200

    c2 = _fresh_client()
    r = c2.post("/api/login", json={"username": "admin", "password": PW})
    assert r.status_code == 401 and r.json()["detail"] == "2FA_CODE_REQUIRED"
    assert c2.post("/api/login", json={"username": "admin", "password": PW, "code": "000000"}).status_code == 401
    good = _code(secret)
    used = {_code(secret, -1), _code(secret)}  # enrollment consumed the current step
    nxt = _code(secret, 1)
    r = c2.post("/api/login", json={"username": "admin", "password": PW, "code": nxt})
    assert r.status_code == 200, r.text
    assert c2.post("/api/login", json={"username": "admin", "password": PW, "code": nxt}).status_code == 401, \
        "a code can't be used twice"
    assert good in used


def test_wrong_password_is_audited_and_alerted(sent):
    _reset_user()
    c = _fresh_client()
    assert c.post("/api/login", json={"username": "admin", "password": "nope-nope-nope"}).status_code == 401
    with session() as s:
        row = s.query(AuditLog).order_by(AuditLog.id.desc()).first()
    assert row.action == "login" and row.status == "failed" and row.username == "admin"
    assert any(k == "login" for _l, _b, k, _t in sent)


def test_rate_limit_blocks_guessing():
    _reset_user()
    c = _fresh_client()
    for _ in range(8):
        c.post("/api/login", json={"username": "admin", "password": "wrong-guess!!"})
    assert c.post("/api/login", json={"username": "admin", "password": PW}).status_code == 429


def test_viewer_can_look_but_not_change(bots):
    c, _ = login("viewer1", "viewer")
    assert c.get("/api/status").status_code == 200
    assert c.get("/api/hub/overview").status_code == 200
    assert c.post("/api/trading", json={"enabled": False}, headers=H).status_code == 403
    assert c.post("/api/bot/cptb/kill", json={"on": True}, headers=H).status_code == 403
    assert c.post("/api/hub/kill_all", json={}, headers=H).status_code == 403
    assert c.get("/api/users").status_code == 403
    assert c.get("/api/audit").status_code == 403
    assert c.get("/api/alerts/settings").status_code == 403
    assert c.get("/api/backups").status_code == 403
    assert not any(call[1] == "POST" for call in bots.calls), "nothing reached the bots"


def test_csrf_header_required():
    c, _ = login()
    assert c.post("/api/trading", json={"enabled": True}).status_code == 403


def test_users_admin_guards(sent):
    c, _ = login()
    r = c.post("/api/users", json={"username": "bob", "password": "short", "role": "viewer"}, headers=H)
    assert r.status_code == 400
    with session() as s:
        s.query(User).filter(User.username.in_(["bob", "viewer1"])).delete()
    r = c.post("/api/users", json={"username": "bob", "password": "bob-password-1", "role": "viewer"}, headers=H)
    assert r.status_code == 200, r.text
    bob = r.json()["id"]
    me = [u for u in c.get("/api/users").json() if u["username"] == "admin"][0]["id"]
    assert c.post(f"/api/users/{me}", json={"role": "viewer"}, headers=H).status_code == 400, "can't demote yourself"
    assert c.post(f"/api/users/{me}", json={"disabled": True}, headers=H).status_code == 400
    assert c.post(f"/api/users/{me}/delete", json={}, headers=H).status_code == 400
    # bob logs in, then an admin disables him: his session stops working
    b = _fresh_client()
    assert b.post("/api/login", json={"username": "bob", "password": "bob-password-1"}).status_code == 200
    assert b.get("/api/me").status_code == 200
    assert c.post(f"/api/users/{bob}", json={"disabled": True}, headers=H).status_code == 200
    assert b.get("/api/me").status_code == 401
    assert b.post("/api/login", json={"username": "bob", "password": "bob-password-1"}).status_code == 401
    assert c.post(f"/api/users/{bob}/delete", json={}, headers=H).status_code == 200
    assert any("Account" in t or "account" in t for _l, _b, _k, t in sent)


def test_last_admin_cannot_be_removed():
    c, _ = login()
    with session() as s:
        s.query(User).filter(User.username != "admin").delete()
    r = c.post("/api/users", json={"username": "admin2", "password": "admin2-password", "role": "admin"}, headers=H)
    a2 = r.json()["id"]
    c2, _ = login("admin2", "admin")
    admin_id = [u for u in c2.get("/api/users").json() if u["username"] == "admin"][0]["id"]
    assert c2.post(f"/api/users/{admin_id}", json={"role": "viewer"}, headers=H).status_code == 200
    c3, _ = login("admin2", "admin")  # admin2 now the only admin
    with session() as s:
        s.query(User).filter_by(username="admin").update({"role": "viewer"})
    assert c3.post(f"/api/users/{a2}", json={"disabled": True}, headers=H).status_code == 400
    with session() as s:
        s.query(User).filter_by(username="admin").update({"role": "admin"})
        s.query(User).filter_by(username="admin2").delete()


def test_admin_can_reset_2fa():
    c, _ = login()
    with session() as s:
        s.query(User).filter_by(username="carol").delete()
    cid = c.post("/api/users", json={"username": "carol", "password": "carol-password-1", "role": "viewer"}, headers=H).json()["id"]
    k = _fresh_client()
    k.post("/api/login", json={"username": "carol", "password": "carol-password-1"})
    _enroll(k, "carol-password-1")
    assert c.post(f"/api/users/{cid}", json={"reset_2fa": True}, headers=H).json()["totp_enabled"] is False
    k2 = _fresh_client()
    r = k2.post("/api/login", json={"username": "carol", "password": "carol-password-1"})
    assert r.status_code == 200 and r.json()["setup_2fa"], "after a reset she logs in with her password and enrolls again"


# ------------------------------------------------------------------ audit
def test_audit_records_changes_without_secrets():
    c, _ = login()
    c.post("/api/alerts/settings", json={"smtp": {"host": "mail.example.com", "password": "hunter2-secret"}}, headers=H)
    rows = c.get("/api/audit?limit=5").json()
    row = [r for r in rows if r["action"] == "alerts/settings"][0]
    assert row["user"] == "admin" and row["status"] == "ok"
    assert "hunter2" not in json.dumps(rows), "secrets never reach the audit log"
    assert row["details"]["smtp"]["password"] == "***"


# ------------------------------------------------------------------ alerts
def test_alert_settings_are_write_only_and_validated():
    c, _ = login()
    bad = c.post("/api/alerts/settings", json={"discord_webhook": "https://evil.example.com/hook"}, headers=H)
    assert bad.status_code == 400
    hook = "https://discord.com/api/webhooks/123456/abcDEF_-xyz"
    r = c.post("/api/alerts/settings", json={"discord_webhook": hook, "email_to": "me@example.com",
                                             "smtp": {"host": "smtp.example.com", "port": 465, "security": "ssl",
                                                      "user": "me", "password": "pw-123"}}, headers=H)
    assert r.status_code == 200
    body = c.get("/api/alerts/settings").json()
    assert body["discord_set"] and "abcDEF" not in json.dumps(body) and "pw-123" not in json.dumps(body)
    assert body["smtp"]["password_set"] is True
    st = c.get("/api/status").json()["settings"]
    assert not any(k.startswith("alerts_") for k in st), "alert secrets never appear in the bot's settings"
    assert c.post("/api/settings", json={"alerts_discord_webhook": "x"}, headers=H).status_code == 400
    c.post("/api/alerts/settings", json={"clear_discord": True, "email_to": "", "clear_smtp_password": True}, headers=H)


def test_discord_and_email_delivery(monkeypatch):
    posted, mails = [], []
    monkeypatch.setattr(alerts.httpx, "post", lambda url, json=None, timeout=None:
                        posted.append((url, json)) or httpx.Response(204))

    class FakeSMTP:
        def __init__(self, host, port, timeout=None, context=None):
            self.host = host

        def starttls(self, context=None):
            mails.append("starttls")

        def login(self, u, p):
            mails.append(("login", u))

        def send_message(self, m):
            mails.append(m)

        def quit(self):
            pass
    monkeypatch.setattr(alerts.smtplib, "SMTP", FakeSMTP)
    set_setting("alerts_discord_webhook", "https://discord.com/api/webhooks/1/x")
    set_setting("alerts_email_to", "ops@example.com")
    set_setting("alerts_smtp", {"host": "smtp.example.com", "port": 587, "security": "starttls", "user": "u",
                                "password": "p", "from": "bots@example.com"})
    set_setting("alerts_min_level", "warn")
    res = alerts.deliver("error", "cptb", "kill_switch", "CPTB: kill switch ON", "stopped")
    assert res["discord"] == "sent" and res["email"] == "sent"
    assert posted[0][1]["embeds"][0]["title"] == "CPTB: kill switch ON"
    msg = [m for m in mails if hasattr(m, "get")][0]
    assert msg["To"] == "ops@example.com" and "KILL" not in msg["Subject"].upper() or "CPTB" in msg["Subject"]
    assert "starttls" in mails
    res = alerts.deliver("info", "cptb", "trade", "buy", "")
    assert res["discord"].startswith("skipped"), "below the chosen level"
    monkeypatch.setattr(alerts.httpx, "post", lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("x")))
    res = alerts.deliver("error", "cptb", "error", "boom", "")
    assert res["discord"].startswith("failed"), "a broken channel is reported, never raised"
    set_setting("alerts_discord_webhook", "")
    set_setting("alerts_email_to", "")


def test_alert_cooldown_and_unseen(sent):
    c, _ = login()
    before = c.get("/api/alerts").json()["unseen"]
    a = alerts.raise_alert("warn", "cptb", "error", "Same thing", "x", key="k1", cooldown=600)
    b = alerts.raise_alert("warn", "cptb", "error", "Same thing", "x", key="k1", cooldown=600)
    assert a and b is None, "repeats inside the cooldown are dropped"
    body = c.get("/api/alerts").json()
    assert body["unseen"] == before + 1
    c.post("/api/alerts/seen", json={"id": body["alerts"][0]["id"]}, headers=H)
    assert c.get("/api/alerts").json()["unseen"] == 0


# ------------------------------------------------------------------ connectors
def test_overview_and_controls_reach_every_bot(bots, sent):
    c, _ = login()
    ov = c.get("/api/hub/overview").json()
    assert ov["bots"]["cptb"]["up"] and ov["bots"]["cptb"]["equity"] == 1000.0
    assert ov["bots"]["cptb"]["day_pnl"] == pytest.approx(10.0)
    assert ov["bots"]["pcbp"]["up"] and ov["bots"]["pcbp"]["equity"] == 5000.0 and ov["bots"]["pcbp"]["model"]["version"] == 54
    assert ov["bots"]["hub"]["up"]
    r = c.post("/api/hub/pause_all", json={"pause": True}, headers=H).json()["results"]
    assert r == {"hub": "ok", "cptb": "ok", "pcbp": "ok"}
    assert bots.cptb["settings"]["trading_enabled"] is False and bots.pcbp["settings"]["trading_enabled"] is False
    assert get_settings()["trading_enabled"] is False
    acting = [h.get("x-acting-user") for _h, m, _p, h, _b in bots.calls if m == "POST"]
    assert acting and all(a == "admin" for a in acting), "each bot is told which hub user acted"
    r = c.post("/api/hub/kill_all", json={"close": True}, headers=H).json()["results"]
    assert r["cptb"] == "ok" and r["pcbp"] == "ok" and bots.pcbp["settings"]["kill_switch"] and bots.cptb["settings"]["kill_switch"]
    assert {h for h, _m, p, _hd, b in bots.calls if p == "/api/kill" and b and b.get("close_all")} == {"cptb", "pcbp"}
    set_setting("kill_switch", False)


def test_connector_blocks_logins_and_unknown_paths(bots):
    c, _ = login()
    assert c.post("/api/bot/cptb/password", json={}, headers=H).status_code == 404
    assert c.post("/api/bot/cptb/login", json={}, headers=H).status_code == 404
    assert c.get("/api/bot/pcbp/../secret").status_code == 404
    assert c.post("/api/bot/pcbp/control/unknown", json={}, headers=H).status_code == 404
    assert c.post("/api/bot/pcbp/login", json={}, headers=H).status_code == 404, "PCBP has the same blocked paths as CPTB"
    assert c.get("/api/bot/nope/status").status_code == 404
    assert c.get("/api/bot/cptb/status").status_code == 200


@pytest.mark.parametrize("bot", ["cptb", "pcbp"])
def test_going_live_needs_the_hub_users_password_and_code(bots, bot):
    c, secret = login()
    r = c.post(f"/api/bot/{bot}/mode", json={"mode": "live", "confirm": "GO LIVE", "password": "wrong-one!", "code": "1"}, headers=H)
    assert r.status_code == 400
    assert not [p for h, _m, p, _hd, _b in bots.calls if h == bot and p == "/api/mode"], "never forwarded without them"
    r = c.post(f"/api/bot/{bot}/mode", json={"mode": "live", "confirm": "GO LIVE", "password": PW,
                                            "code": _code(secret, 1)}, headers=H)
    assert r.status_code == 200, r.text
    sent_body = [b for h, m, p, _hd, b in bots.calls if h == bot and p == "/api/mode"][-1]
    assert "password" not in sent_body and "code" not in sent_body, "the hub user's password never leaves the hub"


def test_bot_down_and_wrong_key_are_clear(bots, monkeypatch):
    c, _ = login()
    bots.cptb_down = True
    r = c.get("/api/bot/cptb/status")
    assert r.status_code == 503 and "reachable" in r.json()["detail"]
    ov = c.get("/api/hub/overview").json()
    assert ov["bots"]["cptb"]["up"] is False and ov["bots"]["pcbp"]["up"] is True, "one bot down never hides the others"
    bots.cptb_down = False
    monkeypatch.setattr(config, "PCBP_TOKEN", "w" * 32)
    r = c.get("/api/bot/pcbp/status")
    assert r.status_code == 502 and "PCBP_TOKEN" in r.json()["detail"], "a wrong key is never mistaken for a logout"


def test_validate_all_combines_three_bots(bots):
    c, _ = login()
    v = c.get("/api/hub/validate").json()["bots"]
    assert set(v) == {"hub", "cptb", "pcbp"}
    assert v["cptb"]["status"] == "fail" and v["pcbp"]["status"] == "ok"
    assert all(ch["level"] in ("ok", "warn", "fail") for r in v.values() for ch in r["checks"])


# ------------------------------------------------------------------ monitor
def test_monitor_alerts_on_changes_trades_and_outages(bots, sent):
    m = hub.Monitor()
    m.check_bots()          # first pass learns the current state, no alerts
    assert not [s for s in sent if s[1] in ("cptb", "pcbp")]
    bots.cptb["settings"]["kill_switch"] = True
    bots.trades = [{"id": 7, "symbol": "BTC/USD", "qty": 0.01, "entry_price": 60000, "exit_price": 61000, "pnl": 9.5,
                    "pnl_pct": 0.016, "mode": "paper", "reason": "take profit"}]
    bots.cptb["positions"] = [{"id": 4, "managed": True, "symbol": "ETH/USD", "qty": 0.1, "bot_qty": 0.1,
                               "avg_entry_price": 3000, "cost_basis": 300, "prob": 0.64}]
    bots.trades_of["pcbp"] = [{"id": 2, "symbol": "ETH/USD", "qty": 0.2, "entry_price": 3000, "exit_price": 2950, "pnl": -11.0,
                               "pnl_pct": -0.018, "mode": "paper", "reason": "stop"}]
    bots.pcbp["positions"] = [{"id": 9, "managed": True, "symbol": "BTC/USD", "qty": 0.001, "bot_qty": 0.001,
                               "avg_entry_price": 60000, "cost_basis": 60, "prob": 0.7}]
    m.check_bots()
    kinds = [(b, k, t) for _l, b, k, t in sent]
    assert ("cptb", "kill_switch", "CPTB: kill switch ON") in kinds
    assert any(b == "cptb" and t.startswith("CPTB SELL BTC") for b, _k, t in kinds)
    assert any(b == "cptb" and t.startswith("CPTB BUY ETH") for b, _k, t in kinds)
    assert any(b == "pcbp" and t.startswith("PCBP BUY BTC") for b, _k, t in kinds)
    assert any(b == "pcbp" and t.startswith("PCBP SELL ETH") for b, _k, t in kinds), "PCBP's trades alert exactly like CPTB's"
    bots.cptb_down = True
    m.check_bots()
    assert not any(t == "CPTB is down" for _l, _b, _k, t in sent), "one missed poll isn't an outage"
    m.check_bots()
    assert any(t == "CPTB is down" for _l, _b, _k, t in sent)
    bots.cptb_down = False
    m.check_bots()
    assert any(t == "CPTB is back" for _l, _b, _k, t in sent)


# ------------------------------------------------------------------ backups
def _seed_db(path, rows=50):
    con = sqlite3.connect(path)
    con.execute("pragma journal_mode=wal")
    con.execute("create table if not exists t (id integer primary key, v text)")
    con.executemany("insert into t (v) values (?)", [(f"row{i}",) for i in range(rows)])
    con.commit()
    return con  # left open: backups must work while a bot is writing


def test_backup_round_trip_and_restore(tmp_path):
    cdir, pdir = config.CPTB_DATA_DIR, config.PCBP_DATA_DIR
    con = _seed_db(cdir / "bot.db", 120)
    con.execute("create table if not exists minute_candles (id integer primary key, symbol text, ts integer, close real)")
    con.execute("delete from minute_candles")
    con.executemany("insert into minute_candles (symbol, ts, close) values ('BTC/USD', ?, 1.0)", [(i,) for i in range(5000)])
    con.commit()
    (pdir / "models").mkdir(exist_ok=True)
    (pdir / "models" / "model_BTCUSD.json").write_text('{"w": [1, 2, 3]}')
    m = backups.run_backup("test")
    assert m["ok"], m
    assert m["bots"]["cptb"]["databases"]["bot.db"]["rows"] >= 120
    assert m["bots"]["pcbp"]["files"] >= 1
    names = [b["name"] for b in backups.list_backups()]
    assert m["name"] in names
    with tarfile.open(backups.BACKUP_DIR / m["name"] / "cptb.tar.gz") as t:
        assert "bot.db" in t.getnames()
    con.execute("insert into t (v) values ('after backup')")
    con.commit()
    con.close()
    target = tmp_path / "restore-cptb"
    target.mkdir()
    (target / "bot.db").write_text("current contents")
    out = backups.restore(m["name"], "cptb", target)
    assert out["previous_contents"] and (target / out["previous_contents"].split("/")[-1] / "bot.db").exists()
    rc = sqlite3.connect(target / "bot.db")
    rows = rc.execute("select count(*) from t").fetchone()[0]
    assert rows == 120, "restored exactly the backed-up data"
    assert rc.execute("select count(*) from minute_candles").fetchone()[0] == 0, "1-minute candles are re-downloaded, not backed up"
    assert m["bots"]["cptb"]["databases"]["bot.db"]["left_out"] == {"minute_candles": 5000}
    assert not [p for p in (backups.BACKUP_DIR / m["name"]).iterdir() if p.is_dir()], "no temporary copies left behind"


def test_backup_api_admin_only_and_download(tmp_path):
    c, _ = login()
    body = c.get("/api/backups").json()
    if not body["backups"]:
        backups.run_backup("test")
        body = c.get("/api/backups").json()
    name = body["backups"][0]["name"]
    r = c.get(f"/api/backups/{name}/hub.tar.gz")
    assert r.status_code == 200 and r.content[:2] == b"\x1f\x8b"
    assert c.get("/api/backups/..%2F..%2Fetc/hub.tar.gz").status_code == 404
    assert c.post("/api/backups/settings", json={"hour": 30}, headers=H).status_code == 400
    assert c.post("/api/backups/settings", json={"hour": 4, "keep_days": 7}, headers=H).json() == {"hour": 4, "keep_days": 7}


def test_scheduled_backup_runs_once_per_day(monkeypatch, sent):
    m = hub.Monitor()
    set_setting("backup_hour", time.localtime().tm_hour)
    ran = []
    monkeypatch.setattr(backups, "run_backup", lambda reason: ran.append(reason) or {"ok": True, "name": "x", "bots": {}, "seconds": 1})
    monkeypatch.setattr(backups, "status", lambda: {"running": False, "latest": {"name": time.strftime("%Y-%m-%d_000000"),
                                                                                  "reason": "scheduled"} if ran else None})
    m.check_backup()
    m.check_backup()
    assert ran == ["scheduled"]
    set_setting("backup_hour", 3)


# ------------------------------------------------------------------ pages
def test_pages_send_security_headers():
    c = _fresh_client()
    r = c.get("/login")
    assert r.status_code == 200
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline" not in csp.split("script-src")[1].split(";")[0]
    assert "<script>" not in r.text, "no inline scripts (the CSP would block them)"
    assert r.headers["x-frame-options"] == "DENY"
    assert c.get("/cptb/").status_code == 404, "the old pass-through dashboards are gone"
    assert c.get("/api/bots").status_code in (401, 404)


def test_pcbp_gets_exactly_cptbs_dashboard_paths():
    for p in ("status", "trades", "predictions", "learning", "settings", "events", "models", "validate", "equity"):
        assert hub.forward_allowed("pcbp", "GET", p) == hub.forward_allowed("cptb", "GET", p), p
    for p in ("settings", "trading", "kill", "mode", "retrain"):
        assert hub.forward_allowed("pcbp", "POST", p) == hub.forward_allowed("cptb", "POST", p), p
    for p in ("login", "logout", "password"):
        assert not hub.forward_allowed("pcbp", "POST", p)


def test_master_overview_endpoint():
    c, _ = login()
    r = c.get("/api/master")
    assert r.status_code == 200, r.text
    d = r.json()
    assert {"model", "gate", "graduation", "versions", "daily", "opinions"} <= set(d)
    names = [x["name"] for x in d["gate"]["checks"]]
    assert "Graded predictions" in names
    g = next(x for x in d["gate"]["checks"] if x["name"] == "Graded predictions")
    assert "value" in g and "need" in g  # the overview draws progress bars from these
    assert set(d["opinions"]) == set(get_settings()["symbols"])


def test_nan_from_a_bot_never_breaks_the_page(bots):
    """A bot's JSON with NaN/Infinity (Python writes it, strict JSON readers reject it) is relayed with nulls, not a
    bare 500 that leaves the page saying 'Not connected:' with no reason."""
    c, _ = login()
    orig = bots.__call__

    def with_nan(req):
        if req.url.host == "pcbp" and req.url.path == "/api/learning":
            return httpx.Response(200, content=b'{"models": {"BTC/USD": {"network_share": NaN, "threshold": Infinity}}}',
                                  headers={"content-type": "application/json"})
        return orig(req)
    hub._client = httpx.Client(transport=httpx.MockTransport(with_nan))
    r = c.get("/api/bot/pcbp/learning")
    assert r.status_code == 200, r.text
    assert r.json()["models"]["BTC/USD"] == {"network_share": None, "threshold": None}


def test_unexpected_errors_answer_with_a_message(monkeypatch):
    from app import api as api_mod
    c, _ = login()
    monkeypatch.setattr(api_mod.brain, "prediction_gate", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    r = TestClient(app, raise_server_exceptions=False).get("/api/master", cookies=c.cookies)
    assert r.status_code == 500 and "RuntimeError: boom" in r.json()["detail"]


def test_a_dropped_connection_is_retried_not_shown_as_an_error(bots, monkeypatch):
    """The intermittent 502: a pooled connection the bot had just closed. Reads are retried; the page never sees it."""
    monkeypatch.setattr(hub.time, "sleep", lambda _s: None)
    c, _ = login()
    orig, drops = bots.__call__, {"n": 0}

    def flaky(req):
        if req.url.host == "pcbp" and req.url.path == "/api/status" and drops["n"] < 2:
            drops["n"] += 1
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=req)
        return orig(req)
    hub._client = httpx.Client(transport=httpx.MockTransport(flaky))
    r = c.get("/api/bot/pcbp/status")
    assert r.status_code == 200 and drops["n"] == 2
    posts = {"n": 0}

    def drop_posts(req):
        if req.url.host == "pcbp" and req.method == "POST":
            posts["n"] += 1
            raise httpx.RemoteProtocolError("Server disconnected", request=req)
        return orig(req)
    hub._client = httpx.Client(transport=httpx.MockTransport(drop_posts))
    r = c.post("/api/bot/pcbp/trading", json={"enabled": False}, headers=H)
    assert r.status_code == 503 and posts["n"] == 1, "a change that may have reached the bot is never sent twice"


def test_restarts_are_alerted_with_the_memory_hint(bots, sent):
    m = hub.Monitor()
    bots.pcbp["runtime"] = {"started_at": 1000, "mem_limit_mb": 512.0}
    m.check_bots()
    assert not [x for x in sent if x[1] == "pcbp" and "restarted" in x[3]]
    bots.pcbp["runtime"] = {"started_at": 2000, "mem_limit_mb": 512.0}
    m.check_bots()
    hit = [x for x in sent if x[1] == "pcbp" and "restarted" in x[3]]
    assert hit and hit[0][0] == "warn"
    bots.pcbp["runtime"] = {"started_at": 3000, "mem_limit_mb": 512.0}
    m.check_bots()
    bots.pcbp["runtime"] = {"started_at": 4000, "mem_limit_mb": 512.0}
    m.check_bots()
    assert [x for x in sent if x[1] == "pcbp" and "3 times" in x[3] and x[0] == "error"]


def test_the_same_check_failing_on_several_bots_is_one_alert(bots, sent):
    """An Alpaca outage makes every bot fail 'Alpaca account reachable' at once: one alert, not one per bot."""
    down = {"name": "Alpaca account reachable", "ok": False, "level": "fail", "detail": "Alpaca unreachable since 13:23"}
    bots.validate_of["cptb"] = [down]
    bots.validate_of["pcbp"] = [down]
    m = hub.Monitor()
    m.check_validation()
    titles = [x[3] for x in sent if "Alpaca account reachable" in x[3]]
    assert len(titles) == 1 and "CPTB" in titles[0] and "PCBP" in titles[0], titles
    assert not [t for t in titles if t.startswith("CPTB: ")]
    bots.validate_of["cptb"] = [{**down, "ok": True, "level": "ok", "detail": "ACTIVE"}]
    bots.validate_of["pcbp"] = [{**down, "ok": True, "level": "ok", "detail": "ACTIVE"}]
    m.last_validate = 0
    m.check_validation()
    back = [x[3] for x in sent if "passing again: Alpaca account reachable" in x[3]]
    assert len(back) == 1 and "CPTB" in back[0] and "PCBP" in back[0]
