import time
import re
import threading

import numpy as np
from fastapi.concurrency import run_in_threadpool
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import func, select

from . import runtime
from .alpaca_client import outage as alpaca_outage
from . import advisors, config
from .auth import (COOKIE, check_pw, current_user, hash_pw, make_token, rate_limited, record_fail, role_of)
from .brokers import AlpacaBroker, alpaca_selftest, get_broker
from .db import (DEFAULT_SETTINGS, AdvisorSignal, PRIVATE_PREFIXES, Event, ModelVersion, Prediction, Trade, User,
                 get_setting, get_settings, log, now, session, set_setting)
from .engine import engine
from .learner import brain

app = FastAPI(title="Predictions Bot", docs_url=None, redoc_url=None, openapi_url=None)
STATIC = config.BASE_DIR / "app" / "static"
app.mount("/static", StaticFiles(directory=STATIC), name="static")

Auth = Depends(current_user)


CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
       "connect-src 'self'; font-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
       "frame-ancestors 'none'")


@app.exception_handler(Exception)
async def unexpected_error(request: Request, exc: Exception):
    """An unexpected failure still answers with a message the dashboard can show (never a bare 500)."""
    from fastapi.responses import JSONResponse
    log(f"Error on {request.method} {request.url.path}: {type(exc).__name__}: {exc}", "error")
    return JSONResponse({"detail": f"{type(exc).__name__}: {str(exc)[:300]}"}, status_code=500)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    resp.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    if config.COOKIE_SECURE:
        resp.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.url.path.startswith("/api/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    elif "/static/" in request.url.path:
        resp.headers["Cache-Control"] = "no-cache"  # always revalidate: a deploy must never mix old and new files
    return resp


@app.middleware("http")
async def audit_changes(request: Request, call_next):
    """Every state-changing API call is written to the audit log: who, from where, what, and the result."""
    if request.method in ("GET", "HEAD", "OPTIONS") or not request.url.path.startswith("/api/"):
        return await call_next(request)
    body = await request.body()  # cached by Starlette, so the route can still read it
    resp = await call_next(request)
    if request.url.path in ("/api/login", "/api/alerts/seen"):
        return resp  # login writes its own, richer entry; marking alerts read isn't worth logging
    try:
        from . import audit
        await run_in_threadpool(audit.record_request, request, body, resp.status_code)
    except Exception as e:  # noqa: BLE001  (auditing must never break the dashboard)
        log(f"Audit log write failed: {e}", "warn")
    return resp


# ---------------- pages ----------------
def _asset_versions() -> dict[str, str]:
    """A short content hash per static file, added to the page's links, so a browser never runs an old script
    against a new page after a deploy."""
    import hashlib
    return {f.name: hashlib.sha256(f.read_bytes()).hexdigest()[:10] for f in STATIC.iterdir() if f.is_file()}


ASSET_V = _asset_versions()


def page(name: str) -> HTMLResponse:
    """A dashboard page with its links pointed at BASE_PATH (empty when served at the site root)."""
    b = config.BASE_PATH
    html = (STATIC / name).read_text(encoding="utf-8")
    for fname, v in ASSET_V.items():
        html = html.replace(f'/static/{fname}"', f'/static/{fname}?v={v}"')
    html = html.replace('href="/static/', f'href="{b}/static/').replace('src="/static/', f'src="{b}/static/')
    html = html.replace("<head>", f'<head>\n<meta name="base-path" content="{b}">', 1)
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


COOKIE_PATH = config.BASE_PATH or "/"


def _no_pages_when_headless():
    if config.HEADLESS:
        raise HTTPException(404, "This bot is managed by the Predictions Bot hub; it has no dashboard of its own")


@app.get("/")
def index(request: Request):
    _no_pages_when_headless()
    if not request.cookies.get(COOKIE):
        return RedirectResponse(f"{config.BASE_PATH}/login")
    return page("index.html")


@app.get("/healthz")
def healthz():
    """Unauthenticated liveness check for Docker / Portainer / Traefik. Reveals nothing sensitive."""
    from .engine import engine as _engine
    ok = bool(_engine.status.get("running"))
    return Response(content='{"ok":%s}' % ("true" if ok else "false"), media_type="application/json",
                    status_code=200 if ok else 503)


@app.get("/login")
def login_page():
    _no_pages_when_headless()
    return page("login.html")


# ---------------- auth ----------------
class LoginIn(BaseModel):
    username: str
    password: str
    code: str = ""


def _login_failed(ip: str, username: str, why: str):
    from . import alerts, audit
    record_fail(ip)
    log(f"Failed login for '{username[:40]}' from {ip} ({why})", "warn")
    audit.write(username[:64], None, ip, "hub", "login", "failed", {"reason": why})
    alerts.raise_alert("warn", "hub", "login", "Failed dashboard login", f"'{username[:40]}' from {ip}: {why}",
                       key=f"loginfail:{ip}", cooldown=900)


@app.post("/api/login")
def login(body: LoginIn, request: Request, response: Response):
    _no_pages_when_headless()
    from . import audit, totp
    ip = request.client.host if request.client else "?"
    if rate_limited(ip):
        raise HTTPException(429, "Too many attempts. Wait 15 minutes.")
    with session() as s:
        u = s.scalars(select(User).where(User.username == body.username)).first()
    if not u or not check_pw(body.password, u.password_hash):
        _login_failed(ip, body.username, "wrong username or password")
        raise HTTPException(401, "Wrong username or password")
    if u.disabled:
        _login_failed(ip, body.username, "account disabled")
        raise HTTPException(401, "This account is disabled")
    step = None
    if u.totp_enabled:
        if not body.code.strip():
            raise HTTPException(401, "2FA_CODE_REQUIRED")  # password was right: ask for the code (not a failure)
        step = totp.verify(u.totp_secret, body.code, u.totp_last_step)
        if step is None:
            _login_failed(ip, body.username, "wrong or reused 2FA code")
            raise HTTPException(401, "Wrong 2FA code")
    with session() as s:
        row = s.get(User, u.id)
        row.last_login = now()
        if step is not None:
            row.totp_last_step = step
    response.set_cookie(COOKIE, make_token(u), httponly=True, samesite="strict", path=COOKIE_PATH,
                        secure=config.COOKIE_SECURE, max_age=config.SESSION_HOURS * 3600)
    log(f"Login: {u.username} from {ip}")
    audit.write(u.username, role_of(u), ip, "hub", "login", "ok", {"2fa": bool(u.totp_enabled)})
    return {"ok": True, "setup_2fa": config.REQUIRE_2FA and not u.totp_enabled}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE, path=COOKIE_PATH)
    return {"ok": True}


class PwIn(BaseModel):
    current: str
    new: str


@app.post("/api/password")
def change_password(body: PwIn, response: Response, user: User = Auth):
    if getattr(user, "service", False):
        raise HTTPException(400, "Change passwords in the hub")
    if not check_pw(body.current, user.password_hash):
        raise HTTPException(400, "Current password is wrong")
    if len(body.new) < 10:
        raise HTTPException(400, "Use at least 10 characters")
    with session() as s:
        u = s.get(User, user.id)
        u.password_hash = hash_pw(body.new)
        u.token_version += 1  # logs out every other session
        user = u
    response.set_cookie(COOKIE, make_token(user), httponly=True, samesite="strict", path=COOKIE_PATH,
                        secure=config.COOKIE_SECURE, max_age=config.SESSION_HOURS * 3600)
    (config.DATA_DIR / "initial_password.txt").unlink(missing_ok=True)
    log("Dashboard password changed")
    return {"ok": True}


# ---------------- read endpoints ----------------
def _keys_configured(env):
    k, sec = config.alpaca_keys(env)
    return bool(k and sec)


@app.get("/api/status")
def status(user: User = Auth):
    st = get_settings()
    mode = st["mode"]
    acct = engine.status.get("account")
    if not acct or "error" in acct:
        try:
            acct = engine.account(mode)
        except Exception as e:
            acct = {"error": str(e)}
    try:
        alp = engine.broker(mode).positions()
    except Exception:
        alp = engine.status.get("alpaca_positions") or {}
    bot = {p.symbol: p for p in engine.open_positions(mode)}
    positions = []
    for sym in sorted(set(alp) | set(bot)):
        a, p = alp.get(sym), bot.get(sym)
        positions.append({
            "symbol": sym, "managed": p is not None, "id": p.id if p else None,
            # quantities, prices and P&L are Alpaca's own numbers
            "qty": a["qty"] if a else p.qty, "avg_entry_price": a["avg_entry_price"] if a else p.entry_price,
            "price": a["current_price"] if a else None, "market_value": a["market_value"] if a else None,
            "cost_basis": a["cost_basis"] if a else p.cost_usd,
            "unrealized_pl": a["unrealized_pl"] if a else None, "unrealized_plpc": a["unrealized_plpc"] if a else None,
            "bot_qty": p.qty if p else None, "stop": p.stop if p else None, "take_profit": p.take_profit if p else None,
            "entry_ts": p.entry_ts if p else None, "exit_due_ts": p.exit_due_ts if p else None,
            "prob": p.prob if p else None, "meta_prob": p.meta_prob if p else None,
        })
    with session() as s:
        mv = s.get(ModelVersion, brain.version) if brain.version else None
    return {
        "user": user.username,
        "engine": {k: v for k, v in engine.status.items() if k not in ("account", "alpaca_positions")},
        "settings": st,
        "account": acct,
        "positions": positions,
        "model": {"version": brain.version, "training": brain.training,
                  "last_train_ts": brain.last_train_ts or (mv.created_at if mv else None),
                  "calibrated": brain.calibrator is not None, "edge_ok": brain.edge_ok,
                  "meta_active": brain.meta is not None,
                  "meta": {k: v for k, v in brain.status.items() if not k.startswith("_")},
                  "metrics": mv.metrics if mv else None},
        "keys": {"paper": _keys_configured("paper"), "live": _keys_configured("live")},
        "spending": engine.spending(mode, st),
        "data_source": config.DATA_SOURCE,
        "server_time": now(),
        "runtime": runtime.info(),
    }


@app.get("/api/equity")
def equity_series(days: int = 30, user: User = Auth):
    """Alpaca's own portfolio history for the active account."""
    try:
        return engine.broker(get_settings()["mode"]).equity_history(max(1, min(days, 365)))
    except Exception as e:
        raise HTTPException(502, f"Alpaca portfolio history unavailable: {e}")


@app.get("/api/alpaca/orders")
def alpaca_orders(limit: int = 100, user: User = Auth):
    """Order history exactly as Alpaca reports it (includes orders you placed yourself)."""
    try:
        rows = engine.broker(get_settings()["mode"]).recent_orders(min(limit, 500)) or []
    except Exception as e:
        raise HTTPException(502, str(e))
    keep = ("id", "client_order_id", "symbol", "side", "type", "status", "qty", "notional", "filled_qty",
            "filled_avg_price", "submitted_at", "filled_at", "asset_class")
    return [{k: o.get(k) for k in keep} | {"by_bot": str(o.get("client_order_id", "")).startswith("bot-")}
            for o in rows]


@app.post("/api/alpaca/selftest")
def selftest(user: User = Auth):
    """Buy + sell a small amount on the Alpaca PAPER account to prove the whole order path works."""
    if config.DATA_SOURCE == "synthetic":
        raise HTTPException(400, "Trade test needs DATA_SOURCE=alpaca and paper keys")
    if not _keys_configured("paper"):
        raise HTTPException(400, "Add ALPACA_PAPER_KEY / ALPACA_PAPER_SECRET to .env first")
    steps = alpaca_selftest("paper")
    return {"ok": all(x["ok"] for x in steps), "steps": steps}


@app.get("/api/alpaca/assets")
def alpaca_assets(user: User = Auth):
    """Crypto pairs Alpaca says are tradable right now (vs USD)."""
    try:
        return engine.broker(get_settings()["mode"]).tradable_symbols()
    except Exception as e:
        raise HTTPException(502, str(e))


@app.get("/api/trades")
def trades(limit: int = 100, mode: str | None = None, user: User = Auth):
    with session() as s:
        q = select(Trade).order_by(Trade.id.desc()).limit(min(limit, 1000))
        if mode:
            q = q.where(Trade.mode == mode)
        rows = s.scalars(q).all()
    return [{"id": t.id, "symbol": t.symbol, "mode": t.mode, "qty": t.qty, "entry_price": t.entry_price,
             "exit_price": t.exit_price, "entry_ts": t.entry_ts, "exit_ts": t.exit_ts, "fees": t.fees,
             "pnl": t.pnl, "pnl_pct": t.pnl_pct, "reason": t.reason, "prob": t.prob, "meta_prob": t.meta_prob,
             "excluded": bool(t.excluded), "note": t.note}
            for t in rows]


@app.get("/api/predictions")
def predictions(limit: int = 60, user: User = Auth):
    with session() as s:
        rows = s.scalars(select(Prediction).order_by(Prediction.id.desc()).limit(min(limit, 500))).all()
    return [{"id": p.id, "symbol": p.symbol, "ts": p.ts, "price": p.price, "prob": p.prob, "prob_raw": p.prob_raw,
             "model_version": p.model_version, "resolve_ts": p.resolve_ts, "resolved": p.resolved,
             "outcome": p.outcome, "fwd_return": p.fwd_return, "net_return": p.net_return,
             "exit_reason": p.exit_reason, "abstain_reason": p.abstain_reason, "excluded": bool(p.excluded),
             "note": p.note} for p in rows]


@app.get("/api/performance")
def performance(mode: str = "paper", user: User = Auth):
    """How good are the predictions and the trades — the bot's report card."""
    st = get_settings()
    with session() as s:
        preds = s.execute(select(Prediction.prob, Prediction.outcome, Prediction.net_return, Prediction.symbol)
                          .where(Prediction.resolved.is_(True), Prediction.outcome.is_not(None),
                                 Prediction.net_return.is_not(None))
                          .order_by(Prediction.id.desc()).limit(5000)).all()
        trades = s.scalars(select(Trade).where(Trade.mode == mode)).all()
    out = {"predictions": {"graded": len(preds)}, "trades": {}}
    if preds:
        p = np.array([r[0] for r in preds])
        y = np.array([r[1] for r in preds])
        fwd = np.array([r[2] for r in preds])
        sig = p >= st["entry_threshold"]
        out["predictions"].update({
            "brier": float(np.mean((p - y) ** 2)),
            "base_rate": float(y.mean()),
            "signal_count": int(sig.sum()),
            "signal_hit_rate": float(y[sig].mean()) if sig.any() else None,
            "signal_avg_move": float(fwd[sig].mean()) if sig.any() else None,
            "direction_accuracy": float(y[p >= 0.5].mean()) if (p >= 0.5).any() else None,
            "avg_net_all": float(fwd.mean()),
            "recent_100_hit_rate": float(y[:100][p[:100] >= st["entry_threshold"]].mean())
            if (p[:100] >= st["entry_threshold"]).any() else None,
        })
        buckets = []
        for lo in np.arange(0.3, 0.8, 0.05):
            m = (p >= lo) & (p < lo + 0.05)
            if m.sum() >= 5:
                buckets.append({"bucket": round(float(lo + 0.025), 3), "predicted": float(p[m].mean()),
                                "actual": float(y[m].mean()), "n": int(m.sum())})
        out["predictions"]["calibration"] = buckets
    if trades:
        pnl = np.array([t.pnl for t in trades])
        wins, losses = pnl[pnl > 0], pnl[pnl <= 0]
        by_sym = {}
        for t in trades:
            d = by_sym.setdefault(t.symbol, {"n": 0, "pnl": 0.0, "wins": 0})
            d["n"] += 1
            d["pnl"] += t.pnl
            d["wins"] += int(t.pnl > 0)
        by_reason = {}
        for t in trades:
            d = by_reason.setdefault(t.reason, {"n": 0, "pnl": 0.0})
            d["n"] += 1
            d["pnl"] += t.pnl
        out["trades"] = {
            "n": len(trades), "total_pnl": float(pnl.sum()), "win_rate": float((pnl > 0).mean()),
            "avg_win": float(wins.mean()) if len(wins) else 0, "avg_loss": float(losses.mean()) if len(losses) else 0,
            "profit_factor": float(wins.sum() / -losses.sum()) if len(losses) and losses.sum() < 0 else None,
            "fees": float(sum(t.fees for t in trades)), "by_symbol": by_sym, "by_reason": by_reason,
        }
    return out


@app.get("/api/models")
def models(limit: int = 100, user: User = Auth):
    import os
    with session() as s:
        rows = s.scalars(select(ModelVersion).order_by(ModelVersion.id.desc()).limit(min(limit, 1000))).all()
        total = s.query(ModelVersion).count()
    out = []
    for m in rows:
        path = brain.model_path(m.path)
        exists = bool(path) and os.path.exists(path)
        out.append({"id": m.id, "created_at": m.created_at, "status": m.status, "n_samples": m.n_samples,
                    "notes": m.notes, "metrics": m.metrics, "timeframe": m.timeframe, "horizon": m.horizon,
                    "model_type": (m.metrics or {}).get("model_type") or "gbm (pre-neural)",
                    "file_exists": exists, "size_bytes": os.path.getsize(path) if exists else 0})
    disk = sum(f.stat().st_size for f in config.MODEL_DIR.glob("*.joblib"))
    return {"models": out, "total": total, "disk_bytes": disk}


# ---------------- reality checks & corrections ----------------
@app.get("/api/checks")
def checks(user: User = Auth):
    from . import reality
    from .db import BadRange, CheckEvent
    from .market_data import load_candles
    st = get_settings()
    coins = []
    for sym in dict.fromkeys(["BTC/USD"] + st["symbols"]):
        h = load_candles(sym, "1h", limit=60)
        last = int(h["ts"].iloc[-1]) + 3600 if len(h) else None
        c = (engine.status.get("checks") or {}).get(sym, {})
        coins.append({"symbol": sym, "last_candle_close": last,
                      "age_hours": round((now() - last) / 3600, 1) if last else None,
                      "ok": c.get("ok"), "problems": c.get("problems", []), "ood_features": c.get("ood_features", []),
                      "components": c.get("components"), "paused": sym in (st.get("paused_symbols") or [])})
    with session() as s:
        events = s.scalars(select(CheckEvent).order_by(CheckEvent.id.desc()).limit(150)).all()
        ranges = s.scalars(select(BadRange).order_by(BadRange.id.desc())).all()
        n_abst = s.query(Prediction).filter(Prediction.abstain_reason.is_not(None)).count()
        n_exp = s.query(Prediction).filter(Prediction.excluded.is_(True)).count()
        n_ext = s.query(Trade).filter(Trade.excluded.is_(True)).count()
        abst = s.execute(select(Prediction.net_return).where(Prediction.abstain_reason.is_not(None),
                                                             Prediction.net_return.is_not(None))).all()
    conf = reality.confidence_report()
    rep = engine.status.get("reality") or {}
    return {
        "coins": coins, "confidence": conf, "ood_rate_48h": reality.ood_rate(),
        "guard_pause": bool(get_setting("guard_pause", False)), "model_has_ranges": bool(brain.feature_ranges),
        "monitor": {k: v for k, v in rep.items() if k in ("ood_alert",)},
        "abstained": n_abst, "abstained_graded": len(abst),
        "abstained_would_have_won": float(np.mean([r[0] > 0 for r in abst])) if abst else None,
        "excluded_predictions": n_exp, "excluded_trades": n_ext,
        "events": [{"ts": e.ts, "symbol": e.symbol, "kind": e.kind, "detail": e.detail, "action": e.action} for e in events],
        "bad_ranges": [{"id": r.id, "symbol": r.symbol, "start": r.start, "end": r.end, "note": r.note,
                        "refetched": r.refetched, "created_at": r.created_at} for r in ranges],
    }


@app.post("/api/predictions/{pid}/flag")
def flag_prediction(pid: int, body: dict, user: User = Auth):
    with session() as s:
        p = s.get(Prediction, pid)
        if not p:
            raise HTTPException(404, "No such prediction")
        p.excluded = bool(body.get("excluded", True))
        p.note = (body.get("note") or "")[:500] or p.note
    brain.refit_calibrator()
    log(f"Prediction #{pid} {'excluded from' if body.get('excluded', True) else 'returned to'} learning by "
        f"{user.username}" + (f": {body.get('note')}" if body.get("note") else ""), "warn")
    return {"ok": True}


@app.post("/api/trades/{tid}/flag")
def flag_trade(tid: int, body: dict, user: User = Auth):
    with session() as s:
        t = s.get(Trade, tid)
        if not t:
            raise HTTPException(404, "No such trade")
        t.excluded = bool(body.get("excluded", True))
        t.note = (body.get("note") or "")[:500] or t.note
    brain.refit_meta()
    log(f"Trade #{tid} {'excluded from' if body.get('excluded', True) else 'returned to'} learning by "
        f"{user.username}" + (f": {body.get('note')}" if body.get("note") else ""), "warn")
    return {"ok": True}


def _ts(v):
    if isinstance(v, (int, float)):
        return int(v)
    from datetime import datetime, timezone
    d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    return int((d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp())


@app.post("/api/badranges")
def add_bad_range(body: dict, user: User = Auth):
    from . import reality
    from .db import BadRange
    from .market_data import refetch
    sym = str(body.get("symbol", "")).upper().replace("-", "/")
    if not SYMBOL_RE.match(sym):
        raise HTTPException(400, "Pick a coin, e.g. ETH/USD")
    try:
        start, end = _ts(body["start"]), _ts(body["end"])
    except Exception:
        raise HTTPException(400, "start and end must be dates/times")
    if end < start or end - start > 120 * 86400:
        raise HTTPException(400, "End must be after start, and the range at most 120 days")
    with session() as s:
        r = BadRange(symbol=sym, start=start, end=end, note=(body.get("note") or "")[:500])
        s.add(r)
        s.flush()
        rid = r.id
    msg = ""
    if body.get("refetch", True):
        try:
            n = refetch(sym, start, end)
            with session() as s:
                s.get(BadRange, rid).refetched = now()
            msg = f"re-downloaded {n} candles from Alpaca"
        except Exception as e:
            msg = f"re-download failed: {e}"
    n_ex = reality.exclude_predictions_in_ranges()
    log(f"Bad data range #{rid} for {sym} marked by {user.username} ({msg}; {n_ex} predictions excluded)", "warn")
    return {"ok": True, "id": rid, "refetch": msg, "excluded_predictions": n_ex}


@app.post("/api/badranges/{rid}/delete")
def delete_bad_range(rid: int, user: User = Auth):
    from .db import BadRange
    with session() as s:
        r = s.get(BadRange, rid)
        if not r:
            raise HTTPException(404, "No such range")
        sym = r.symbol
        s.delete(r)
        for p in s.scalars(select(Prediction).where(Prediction.note == f"bad data range #{rid}")):
            p.excluded, p.note = False, None
    log(f"Bad data range #{rid} ({sym}) removed by {user.username}", "warn")
    return {"ok": True}


@app.post("/api/guard/resume")
def guard_resume(user: User = Auth):
    set_setting("guard_pause", False)
    log(f"Reality-check pause on live entries lifted by {user.username}", "warn")
    return {"ok": True}


# ---------------- coin picker ----------------
@app.get("/api/coins")
def coins(user: User = Auth):
    from . import coinpicker
    return {"state": coinpicker.state, "results": coinpicker.results(),
            "last_scan": get_setting("last_coin_scan"), "current": get_settings()["symbols"]}


@app.post("/api/coins/scan")
def coins_scan(user: User = Auth):
    from . import coinpicker
    if coinpicker.state["running"]:
        raise HTTPException(409, "A scan is already running")
    if brain.model is None:
        raise HTTPException(400, "Train a model first — the scan scores each coin by the model's picks")
    coinpicker.start_scan(brain, engine.broker(get_settings()["mode"]))
    log(f"Coin scan started by {user.username}")
    return {"ok": True}


@app.get("/api/horizons")
def horizons(user: User = Auth):
    try:
        return brain.horizon_report(get_settings())
    except Exception as e:
        raise HTTPException(500, f"Horizon check failed: {e}")


@app.post("/api/models/{vid}/delete")
def delete_model(vid: int, user: User = Auth):
    try:
        freed = brain.delete_model(vid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True, "freed_bytes": freed}


@app.post("/api/models/cleanup")
def cleanup_models(body: dict, user: User = Auth):
    keep = int(body.get("keep", 0))
    if not 0 <= keep <= 500:
        raise HTTPException(400, "keep must be between 0 and 500")
    return {"ok": True, **brain.prune(keep)}


@app.post("/api/models/{vid}/activate")
def activate_model(vid: int, user: User = Auth):
    try:
        brain.activate(vid)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return {"ok": True}


@app.get("/api/events")
def events(limit: int = 150, level: str | None = None, user: User = Auth):
    with session() as s:
        q = select(Event).order_by(Event.id.desc()).limit(min(limit, 1000))
        if level:
            q = q.where(Event.level == level)
        rows = s.scalars(q).all()
    return [{"ts": e.ts, "level": e.level, "message": e.message} for e in rows]


# ---------------- control endpoints ----------------
SYMBOL_RE = re.compile(r"^[A-Z0-9]{2,10}/USD$")
LOCKED = {"mode", "kill_switch", "fee_rate", "slippage", "horizon_bars", "guard_pause"}  # costs come from Alpaca, not the user
RANGES = {
    "horizon_hours": (1, 168), "history_days": (0, 5000), "fee_rate": (0, 0.02), "slippage": (0, 0.01),
    "min_edge": (0, 0.05), "entry_threshold": (0.5, 0.95), "exit_threshold": (0.05, 0.6),
    "min_trades_for_meta": (10, 1000), "max_position_pct": (0.01, 1.0), "max_open_positions": (1, 20),
    "stop_atr_mult": (0.5, 10), "tp_atr_mult": (0.5, 20), "max_daily_loss_pct": (0.005, 0.5),
    "retrain_hours": (1, 720), "keep_retired_models": (0, 500), "max_total_invested_usd": (0, 1e8), "max_per_coin_usd": (0, 1e8),
    "max_per_trade_usd": (0, 1e8), "max_daily_spend_usd": (0, 1e8), "auto_pick_count": (1, 30), "max_data_age_hours": (1, 48), "max_gap_hours": (0, 48),
    "bad_tick_sigma": (3, 100), "max_quote_deviation": (0.002, 0.5), "ood_max_features": (1, 30),
    "max_model_disagreement": (0.05, 1.0), "recency_half_life_days": (14, 3650),
    "trade_learning_min_graded": (0, 100000), "minute_history_days": (0, 5000), "trade_learning_min_auc": (0.5, 0.8),
    "pcbp_history_days": (2, 365), "advisor_lookback": (10, 1000),
}


@app.post("/api/settings")
def update_settings(body: dict, user: User = Auth):
    changed = {}
    for k, v in body.items():
        if k in ("fee_rate", "slippage"):
            raise HTTPException(400, f"'{k}' is read from Alpaca (fee tier / live spread), not set by hand")
        if k in LOCKED or k not in DEFAULT_SETTINGS or k.startswith(PRIVATE_PREFIXES):
            raise HTTPException(400, f"'{k}' can't be changed here")
        default = DEFAULT_SETTINGS[k]
        if isinstance(default, bool):
            v = bool(v)
        elif isinstance(default, (int, float)):
            try:
                v = type(default)(v)
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must be a number")
            lo, hi = RANGES.get(k, (-1e18, 1e18))
            if not lo <= v <= hi:
                raise HTTPException(400, f"{k} must be between {lo} and {hi}")
        elif k == "symbols":
            v = [str(x).strip().upper().replace("-", "/") for x in v if str(x).strip()]
            bad = [x for x in v if not SYMBOL_RE.match(x)]
            if bad or not v:
                raise HTTPException(400, f"Bad symbols: {bad or 'empty list'} (use e.g. BTC/USD)")
            try:
                tradable = set(engine.broker(get_settings()["mode"]).tradable_symbols())
            except Exception as e:
                raise HTTPException(502, f"Couldn't check symbols with Alpaca: {e}")
            missing = [x for x in v if x not in tradable]
            if missing:
                raise HTTPException(400, f"Not tradable on Alpaca: {', '.join(missing)}")
        elif k == "coin_limits":
            if not isinstance(v, dict):
                raise HTTPException(400, "coin_limits must be {coin: dollars}")
            clean = {}
            for sym, amt in v.items():
                sym = str(sym).strip().upper().replace("-", "/")
                if not SYMBOL_RE.match(sym):
                    raise HTTPException(400, f"Bad coin in limits: {sym}")
                if amt in (None, ""):
                    continue  # blank = use the default per-coin limit
                try:
                    amt = float(amt)
                except (TypeError, ValueError):
                    raise HTTPException(400, f"Limit for {sym} must be a number")
                if not 0 <= amt <= 1e8:
                    raise HTTPException(400, f"Limit for {sym} must be 0 or more")
                clean[sym] = amt
            v = clean
        elif k == "paused_symbols":
            v = [str(x).strip().upper() for x in (v or []) if str(x).strip()]
        elif k == "timeframe":
            if v not in ("1h", "4h"):
                raise HTTPException(400, "timeframe must be 1h or 4h")
        elif k == "model_type":
            if v not in ("ensemble", "neural", "gbm"):
                raise HTTPException(400, "model_type must be ensemble, neural or gbm")
        elif k == "advisor_mode":
            if v not in ("auto", "always", "off"):
                raise HTTPException(400, "advisor_mode must be auto, always or off")
        set_setting(k, v)
        changed[k] = v
    # keep the horizon a whole number of candles, and the derived bar count in sync
    if {"horizon_hours", "timeframe"} & changed.keys():
        st = get_settings()
        tfh = 4 if st["timeframe"] == "4h" else 1
        hh = st["horizon_hours"]
        if "horizon_hours" in changed and hh % tfh:
            raise HTTPException(400, f"With {st['timeframe']} candles the horizon must be a multiple of {tfh} hours")
        if hh % tfh:  # timeframe switched under an incompatible horizon: round up
            hh = (hh // tfh + 1) * tfh
            set_setting("horizon_hours", hh)
            changed["horizon_hours"] = hh
        set_setting("horizon_bars", hh // tfh)
    if changed:
        log(f"Settings changed: {changed}")
        if {"timeframe", "horizon_hours", "min_edge", "symbols", "model_type", "stop_atr_mult", "tp_atr_mult",
                "trailing_stop", "history_days", "advisor_mode", "use_cptb", "use_pcbp"} & changed.keys():
            log("Model-shaping settings changed — retraining", "warn")
            threading.Thread(target=brain.train, kwargs={"reason": "settings changed"}, daemon=True).start()
    return {"ok": True, "changed": changed}


@app.get("/api/advisors")
def advisors_status(user: User = Auth):
    """What CPTB and PCBP look like from here, and whether learning from them is paying off."""
    st = get_settings()
    rep = advisors.report(st)
    with session() as s:
        mv = s.get(ModelVersion, brain.version) if brain.version else None
        rep["value"] = ((mv.metrics or {}).get("advisor_value") if mv else None)
        hist = s.scalars(select(ModelVersion).order_by(ModelVersion.id)).all()
    rep["value_history"] = [{"version": m.id, "created_at": m.created_at, **((m.metrics or {}).get("advisor_value") or {})}
                            for m in hist if (m.metrics or {}).get("advisor_value")]
    rep["mode"] = st.get("advisor_mode", "auto")
    # the master: exam results per training run (newest first), graduation, and all three bots' real trades
    from . import teachers
    exams = [{"version": m.id, "created_at": m.created_at, "status": m.status, **((m.metrics or {}).get("teacher_exam") or {})}
             for m in reversed(hist) if (m.metrics or {}).get("teacher_exam")]
    rep["exams"] = exams[:50]
    rep["graduation"] = teachers.graduation(exams)
    rep["teacher_trades"] = (mv.metrics or {}).get("teacher_trades") if mv else None
    rep["samples_by_source"] = (mv.metrics or {}).get("samples_by_source") if mv else None
    try:
        rep["results"] = teachers.results(30, float(st["fee_rate"]) + float(st["slippage"]))
    except Exception as e:  # noqa: BLE001
        rep["results"] = {"error": str(e)[:200]}
    return rep


@app.get("/api/master")
def master_summary(days: int = 60, user: User = Auth):
    """The master model at a glance (Overview tab): model, predictions gate, graduation, exam per training run,
    daily honesty of its confidence, and what all three bots say right now."""
    from . import teachers
    st = get_settings()
    days = max(7, min(days, 365))
    with session() as s:
        hist = s.scalars(select(ModelVersion).order_by(ModelVersion.id)).all()
        mv = s.get(ModelVersion, brain.version) if brain.version else None
        since = now() - days * 86400
        rows = s.execute(select(Prediction.ts, Prediction.prob, Prediction.outcome, Prediction.net_return)
                         .where(Prediction.resolved.is_(True), Prediction.outcome.is_not(None),
                                Prediction.ts >= since, Prediction.excluded.is_not(True))).all()
        latest = {}
        for sym in st["symbols"]:
            a = s.scalars(select(AdvisorSignal).where(AdvisorSignal.symbol == sym)
                          .order_by(AdvisorSignal.ts.desc()).limit(1)).first()
            latest[sym] = {"ts": a.ts, **(a.values or {})} if a else None
    versions = []
    for m in hist[-60:]:
        met = m.metrics or {}
        ex = met.get("teacher_exam") or {}
        t = ex.get("teachers") or {}
        versions.append({"version": m.id, "created_at": m.created_at, "status": m.status,
                         "auc": (met.get("holdout") or {}).get("auc"),
                         "master_alone": ex.get("master_alone"), "master_with_teachers": ex.get("master_with_teachers"),
                         "cptb": (t.get("cptb") or {}).get("teacher"), "pcbp": (t.get("pcbp") or {}).get("teacher")})
    exams = [{"version": v["version"], **((m.metrics or {}).get("teacher_exam") or {})}
             for v, m in zip(versions, hist[-60:]) if (m.metrics or {}).get("teacher_exam")][::-1]
    thr = float(st["entry_threshold"])
    daily = {}
    for ts, p, y, net in rows:
        d = daily.setdefault(int(ts // 86400) * 86400, {"n": 0, "p": 0.0, "y": 0, "sig": 0, "sig_hit": 0, "net": 0.0})
        d["n"] += 1
        d["p"] += p or 0.0
        d["y"] += int(y or 0)
        d["net"] += net or 0.0
        if p is not None and p >= thr:
            d["sig"] += 1
            d["sig_hit"] += int(y or 0)
    met = (mv.metrics or {}) if mv else {}
    live = engine.status.get("latest") or {}
    return {
        "model": {"version": brain.version, "training": brain.training,
                  "last_train_ts": brain.last_train_ts or (mv.created_at if mv else None), "edge_ok": brain.edge_ok, "auc": (met.get("holdout") or {}).get("auc"),
                  "model_type": st.get("model_type"), "blend_weight": met.get("blend_w_nn"), "components_auc": met.get("components_auc"),
                  "samples_by_source": met.get("samples_by_source"), "candle_samples": met.get("candle_samples")},
        "gate": brain.prediction_gate(st), "graduation": teachers.graduation(exams), "latest_exam": exams[0] if exams else None,
        "versions": versions, "threshold": thr,
        "daily": [{"ts": k, "n": v["n"], "stated": v["p"] / v["n"], "actual": v["y"] / v["n"],
                   "signals": v["sig"], "signal_hit_rate": (v["sig_hit"] / v["sig"]) if v["sig"] else None,
                   "avg_net": v["net"] / v["n"]} for k, v in sorted(daily.items())],
        "opinions": {sym: {"master": (live.get(sym) or {}).get("prob"), "abstain": (live.get(sym) or {}).get("abstain"),
                           "teachers": latest.get(sym)} for sym in st["symbols"]},
    }


@app.post("/api/trading")
def toggle_trading(body: dict, user: User = Auth):
    on = bool(body.get("enabled"))
    set_setting("trading_enabled", on)
    log(f"Trading {'ENABLED' if on else 'PAUSED'} by {user.username}", "warn")
    return {"ok": True}


@app.post("/api/kill")
def kill(body: dict, user: User = Auth):
    on = bool(body.get("on", True))
    set_setting("kill_switch", on)
    if on:
        set_setting("trading_enabled", False)
        if body.get("close_all"):
            engine.close_all("kill switch")
    log(f"Kill switch {'ON' if on else 'reset'} by {user.username}", "warn")
    return {"ok": True}


class ModeIn(BaseModel):
    mode: str
    password: str = ""
    confirm: str = ""
    code: str = ""


def confirm_identity(user, password: str, code: str):
    """Password (and 2FA code, when the account has 2FA) for the most dangerous actions: going live."""
    from . import totp
    if getattr(user, "service", False):
        return
    if not check_pw(password, user.password_hash):
        raise HTTPException(400, "Password is wrong")
    if getattr(user, "totp_enabled", False):
        step = totp.verify(user.totp_secret, code, user.totp_last_step)
        if step is None:
            raise HTTPException(400, "2FA code is wrong (or already used)")
        with session() as s:
            s.get(User, user.id).totp_last_step = step


@app.post("/api/mode")
def set_mode(body: ModeIn, user: User = Auth):
    if body.mode not in ("paper", "live"):
        raise HTTPException(400, "mode must be paper or live")
    if engine.open_positions(get_settings()["mode"]):
        raise HTTPException(400, "Close the bot's open positions first (each mode trades a different Alpaca account)")
    if body.mode == "live":
        if config.DATA_SOURCE == "synthetic":
            raise HTTPException(400, "Live trading is disabled in synthetic demo mode")
        confirm_identity(user, body.password, body.code)
        if body.confirm != "GO LIVE":
            raise HTTPException(400, 'Type GO LIVE to confirm')
        gate = brain.prediction_gate()
        if get_settings().get("lock_trading_until_proven", True) and not gate["ok"]:
            raise HTTPException(400, "Predictions haven't proven accurate yet: " + "; ".join(
                f"{c['name']}: {c['detail']}" for c in gate["checks"] if not c["ok"]))
        try:
            info = AlpacaBroker("live").check()
        except Exception as e:
            raise HTTPException(400, f"Can't use your Alpaca live account: {e}")
        if info["problems"]:
            raise HTTPException(400, "Alpaca live account not ready: " + "; ".join(info["problems"]))
        engine.reset_brokers()
        set_setting("trading_enabled", False)  # start live paused; you turn it on deliberately
        log(f"Switched to LIVE mode by {user.username}. Alpaca account {info['account']}, "
            f"equity ${info['equity']:,.2f}, crypto buying power ${info['buying_power']:,.2f}, "
            f"fee tier {info.get('crypto_tier') or '?'} (taker {info['taker_fee'] * 100:.2f}%). "
            f"Trading paused.", "warn")
    else:
        log(f"Switched to PAPER mode by {user.username}", "warn")
    set_setting("mode", body.mode)
    return {"ok": True}


@app.post("/api/account/test")
def account_test(body: dict, user: User = Auth):
    """Read-only check of an Alpaca account (paper or live). Never places orders."""
    env = body.get("env", "paper")
    if env not in ("paper", "live"):
        raise HTTPException(400, "env must be paper or live")
    try:
        b = get_broker(env)
        info = b.check()
        info["positions"] = len(b.positions())
    except Exception as e:
        raise HTTPException(400, str(e))
    return {"ok": not info["problems"], **info}


@app.post("/api/retrain")
def retrain(user: User = Auth):
    if brain.training:
        raise HTTPException(409, "Already training")
    threading.Thread(target=brain.train, kwargs={"reason": "manual"}, daemon=True).start()
    return {"ok": True}


@app.post("/api/positions/{pid}/close")
def close_pos(pid: int, user: User = Auth):
    try:
        pnl = engine.close_position(pid, "manual")
    except Exception as e:
        raise HTTPException(400, str(e))
    if pnl is None:
        raise HTTPException(404, "No such position")
    return {"ok": True, "pnl": pnl}


@app.post("/api/close_all")
def close_all(user: User = Auth):
    engine.close_all()
    return {"ok": True}


# ---------------- validation: is trading and learning actually working? ----------------
@app.get("/api/validate")
def validate(user: User = Auth):
    """Each check is ok / warn / fail with a plain-language detail. Read-only and cheap (no orders placed;
    the paper trade test is separate: POST /api/alpaca/selftest)."""
    from .market_data import load_candles, tf_seconds
    from . import reality
    st = get_settings()
    nowt = now()
    checks = []

    def add(name, ok, detail, warn=False):
        checks.append({"name": name, "ok": bool(ok), "level": "ok" if ok else ("warn" if warn else "fail"), "detail": detail})

    rt = runtime.info()
    lim, peak = rt["mem_limit_mb"], rt["mem_peak_mb"] or rt["rss_peak_mb"]
    if lim is not None and lim < runtime.MIN_LIMIT_MB:
        add("Memory", False, f"container memory limit is {lim:.0f} MB; training needs about {runtime.MIN_LIMIT_MB} MB "
            f"(raise it in the stack, e.g. 2g). Too little memory gets the container killed and restarted.")
    else:
        add("Memory", lim is None or peak is None or peak < 0.85 * lim,
            (f"peak {peak:.0f} MB of {lim:.0f} MB limit" if lim and peak else f"peak {peak or 0:.0f} MB, no limit set")
            + f" · up {rt['uptime_s'] / 3600:.1f}h", warn=True)
    if runtime.LAST_UNCLEAN and rt["uptime_s"] < 86400:
        add("Restarts", False, runtime.LAST_UNCLEAN, warn=True)
    es = engine.status
    tick_age = nowt - es["last_tick"] if es.get("last_tick") else None
    starting = rt["uptime_s"] < 600 and tick_age is None  # just started: first sync can take minutes
    add("Engine running", (es.get("running") and tick_age is not None and tick_age < 180) or starting,
        f"last tick {tick_age:.0f}s ago" if tick_age is not None else
        ("starting up (first data sync)" if starting else "no tick yet"))
    acct = es.get("account") or {}
    down = alpaca_outage()
    add("Alpaca account reachable", (bool(acct) and not acct.get("error")) or (not acct and starting),
        (f"Alpaca unreachable since {time.strftime('%H:%M', time.localtime(down['since']))} ({down['error']}) - "
         f"often Alpaca maintenance (status.alpaca.markets); the bot keeps retrying and doesn't trade meanwhile"
         if down else acct.get("error")) if acct.get("error") or down else
        (f"{acct.get('status', '?')} · crypto {acct.get('crypto_status', '?')} · equity "
         f"${float(acct.get('equity') or 0):,.2f}" if acct else "starting up" if starting else "not synced yet"))
    stale = []
    for sym in st["symbols"]:
        h = load_candles(sym, "1h", limit=1)
        age = (nowt - (int(h["ts"].iloc[-1]) + 3600)) / 3600 if len(h) else None
        if age is None or age > st["max_data_age_hours"]:
            stale.append(f"{sym} ({'none' if age is None else f'{age:.1f}h old'})")
    add("Market data fresh", not stale, "every coin's newest candle is recent" if not stale else "stale: " + ", ".join(stale))
    add("Model trained", brain.model is not None, f"champion v{brain.version}" if brain.model is not None else "no model yet")
    if brain.model is not None:
        age_h = (nowt - brain.last_train_ts) / 3600 if brain.last_train_ts else None
        add("Retraining on schedule", age_h is not None and age_h < 2 * st["retrain_hours"] + 2,
            f"last training {age_h:.1f}h ago (every {st['retrain_hours']}h)" if age_h is not None else "not trained since start", warn=True)
        with session() as s:
            mv = s.get(ModelVersion, brain.version)
            auc = ((mv.metrics or {}).get("holdout") or {}).get("auc") if mv else None
        add("Model beats a coin flip on unseen data", auc is not None and auc > 0.5,
            f"holdout AUC {auc:.3f}" if auc is not None else "no holdout score")
        add("Edge after fees on unseen data", brain.edge_ok, "yes" if brain.edge_ok else
            "no after-fee edge yet: live trading is blocked until there is one", warn=True)
    if st.get("lock_trading_until_proven", True):
        g = brain.prediction_gate(st)
        add("Predictions proven (trading unlocked)", g["ok"], "yes: graded predictions passed every check" if g["ok"] else
            "trading locked until: " + "; ".join(f"{c['name']} {c['detail']}" for c in g["checks"] if not c["ok"]), warn=True)
    tfs = tf_seconds(st["timeframe"])
    with session() as s:
        last_pred = s.scalar(select(func.max(Prediction.created_at)))
        graded = s.scalar(select(func.count()).select_from(Prediction).where(Prediction.resolved.is_(True))) or 0
        due = s.scalar(select(func.count()).select_from(Prediction).where(
            Prediction.resolved.is_(False), Prediction.resolve_ts < nowt - 2 * tfs)) or 0
        errors = s.scalar(select(func.count()).select_from(Event).where(Event.level == "error", Event.ts > nowt - 86400)) or 0
    add("Making predictions every candle", last_pred is not None and nowt - last_pred < 2 * tfs + 600,
        f"latest {(nowt - last_pred) / 60:.0f} min ago" if last_pred else "none yet")
    add("Grading predictions (learning from outcomes)", due == 0,
        f"{graded:,} graded" + (f"; {due} overdue" if due else ""))
    cf = reality.confidence_report()
    add("Confidence matches reality", not cf.get("overconfident"),
        f"said {cf['stated']:.0%}, won {cf['actual']:.0%} (last {cf['n']})" if cf.get("n") else "not enough graded signals yet",
        warn=True)
    add("Kill switch clear", not st.get("kill_switch"), "clear" if not st.get("kill_switch") else "ON")
    add("No reality-check pause", not st.get("guard_pause"), "clear" if not st.get("guard_pause") else "live entries paused", warn=True)
    add("Trading enabled", st.get("trading_enabled"), "on" if st.get("trading_enabled") else "paused", warn=True)
    add("No errors in the last 24h", errors == 0, f"{errors} error(s) in the log" if errors else "none", warn=True)
    fails = [c for c in checks if c["level"] == "fail"]
    return {"ok": not fails, "checks": checks, "at": nowt, "mode": st["mode"]}


# ---------------- hub: users, 2FA, audit, alerts, backups, and the CPTB/PCBP connectors ----------------
from . import hub_api  # noqa: E402  (imports from this module lazily)

app.include_router(hub_api.router)
