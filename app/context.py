"""Live market context for learning: the AI assist searches the web for each coin's news and events, and the master
model gets the result as inputs.

What makes it safe to learn from:
- No lookahead: each reading is stamped with the time it was recorded, and a decision only ever sees readings
  recorded before it. History starts when this is switched on; older rows simply have no context.
- No made-up news: a coin's reading only counts when it cites sources that the web search really returned.
  Otherwise it's stored as "nothing verified" (neutral).
- It earns its place: these inputs join the teachers' opinions in the master's "Does it help?" exam, so with
  Advisors on auto the model only uses them while they measurably help on unseen data.
"""
from __future__ import annotations

import json
import threading
import time

import numpy as np
import pandas as pd
from sqlalchemy import select

from .db import ContextSignal, get_setting, get_settings, log, session

CONTEXT_FEATURES = [
    "ctx_sentiment",   # news direction for the next day, -1..1 (0 = nothing notable)
    "ctx_event_risk",  # chance of an unusual shock in the next day, 0..1
    "ctx_sources",     # how many verified sources backed it
    "ctx_age_h",       # how old the reading is
    "has_ctx",         # 1 when a recent reading exists
]
_lock = threading.Lock()
state = {"running": False, "last_run": None, "last_error": None, "last_market": None}

PROMPT = """You report live crypto market context for an automated trading bot. Search the web for news and \
scheduled events from roughly the last 24 hours, for each coin listed, plus anything market-wide (macro data, \
regulation, exchange problems).

For each coin give:
- "sentiment": -1 to 1, the direction recent news points for the next day (0 when nothing notable).
- "event_risk": 0 to 1, the chance of an unusual price shock in the next day (hacks, delistings, lawsuits, ETF \
decisions, token unlocks, FOMC/CPI, exchange outages).
- "events": up to 3 items {"title", "url", "date"}, using ONLY URLs from your search results. No result, no item.
- "summary": one sentence.
If you found nothing for a coin, give 0, 0, no events. Do not predict prices.

Answer with JSON only: {"market": "one sentence on market-wide conditions", "coins": {"BTC/USD": {...}, ...}}"""


def _norm(url: str) -> str:
    return url.strip().rstrip("/").split("#")[0].lower().replace("http://", "https://").replace("://www.", "://")


def run(reason: str = "scheduled") -> dict:
    from . import assist
    cfg = assist.config()
    if not cfg.get("context") or cfg["mode"] == "off" or not cfg["provider"] or not cfg["model"]:
        return {"ok": False, "msg": "Market context is off, or no provider and model are chosen"}
    if not _lock.acquire(blocking=False):
        return {"ok": False, "msg": "Already running"}
    state["running"] = True
    try:
        coins = list(dict.fromkeys(get_settings()["symbols"]))
        msg = json.dumps({"coins": coins, "now_utc": time.strftime("%Y-%m-%d %H:%M", time.gmtime())})
        text, usage, sources = assist._chat(cfg["provider"], cfg["model"],
                                            [{"role": "system", "content": PROMPT}, {"role": "user", "content": msg}],
                                            json_mode=False, web=True)
        found = {_norm(x["url"]) for x in sources if x.get("url")}
        if not found:
            raise RuntimeError("the web search returned no results, so nothing could be verified")
        out = assist._parse(text)
        now_ = int(time.time())
        rows = []
        for sym in coins:
            c = (out.get("coins") or {}).get(sym) or {}
            events = []
            for e in (c.get("events") or [])[:3]:
                if isinstance(e, dict) and isinstance(e.get("url"), str) and _norm(e["url"]) in found:
                    events.append({"title": str(e.get("title") or "")[:200], "url": e["url"][:500],
                                   "date": str(e.get("date") or "")[:40]})
            try:
                sent = float(np.clip(float(c.get("sentiment") or 0), -1, 1))
                risk = float(np.clip(float(c.get("event_risk") or 0), 0, 1))
            except (TypeError, ValueError):
                sent, risk = 0.0, 0.0
            note = str(c.get("summary") or "")[:300]
            if not events:  # nothing it can back up with a real search result: neutral
                if sent or risk:
                    note = ("(unverified, ignored) " + note)[:300]
                sent, risk = 0.0, 0.0
            rows.append(ContextSignal(symbol=sym, ts=now_, sentiment=sent, event_risk=risk, n_sources=len(events),
                                      summary=note, events=events, provider=cfg["provider"], model=cfg["model"]))
        with session() as s:
            s.add_all(rows)
        state.update(last_run=now_, last_error=None, last_market=str(out.get("market") or "")[:300],
                     last_tokens=usage, last_search_results=len(found))
        log(f"Market context recorded for {len(rows)} coins ({sum(r.n_sources > 0 for r in rows)} with verified "
            f"sources, {len(found)} search results)")
        return {"ok": True, "coins": len(rows)}
    except Exception as e:  # noqa: BLE001
        state["last_error"] = f"{type(e).__name__}: {e}"[:300]
        log(f"Market context failed: {state['last_error']}", "warn")
        return {"ok": False, "msg": state["last_error"]}
    finally:
        state["running"] = False
        _lock.release()


def due() -> bool:
    from . import assist
    cfg = assist.config()
    if not cfg.get("context") or cfg["mode"] == "off" or not cfg["provider"] or not cfg["model"] or state["running"]:
        return False
    with session() as s:
        last = s.scalar(select(ContextSignal.ts).order_by(ContextSignal.ts.desc()).limit(1)) or 0
    return time.time() - last >= float(cfg.get("context_hours", 4)) * 3600


def max_age_h() -> float:
    from . import assist
    return 2 * float(assist.config().get("context_hours", 4)) + 1


def features(sym: str, T: np.ndarray) -> pd.DataFrame:
    """Context inputs at each decision time T (seconds), from readings recorded before it."""
    with session() as s:
        rows = s.execute(select(ContextSignal.ts, ContextSignal.sentiment, ContextSignal.event_risk,
                                ContextSignal.n_sources).where(ContextSignal.symbol == sym)
                         .order_by(ContextSignal.ts)).all()
    n = len(T)
    out = pd.DataFrame({k: np.full(n, np.nan) for k in CONTEXT_FEATURES})
    out["has_ctx"] = 0.0
    if not rows or not n:
        return out
    ts = np.array([r[0] for r in rows], dtype=float)
    idx = np.searchsorted(ts, np.asarray(T, dtype=float), side="right") - 1   # latest reading at or before T
    ok = idx >= 0
    age = np.where(ok, (np.asarray(T, dtype=float) - ts[np.clip(idx, 0, None)]) / 3600, np.nan)
    ok &= age <= max_age_h()
    i = np.clip(idx, 0, None)
    out.loc[ok, "ctx_sentiment"] = np.array([r[1] for r in rows], dtype=float)[i][ok]
    out.loc[ok, "ctx_event_risk"] = np.array([r[2] for r in rows], dtype=float)[i][ok]
    out.loc[ok, "ctx_sources"] = np.array([r[3] or 0 for r in rows], dtype=float)[i][ok]
    out.loc[ok, "ctx_age_h"] = age[ok]
    out.loc[ok, "has_ctx"] = 1.0
    return out


def latest() -> dict:
    with session() as s:
        last = s.scalar(select(ContextSignal.ts).order_by(ContextSignal.ts.desc()).limit(1))
        rows = s.scalars(select(ContextSignal).where(ContextSignal.ts == last)).all() if last else []
        total = s.query(ContextSignal).count()
    return {"recorded_at": last, "readings_total": total, "state": state,
            "coins": [{"symbol": r.symbol, "sentiment": r.sentiment, "event_risk": r.event_risk,
                       "sources": r.n_sources, "summary": r.summary, "events": r.events or []} for r in rows]}


def used_by_model() -> dict:
    """How the current model's training saw the context inputs (for the dashboard)."""
    from .learner import brain
    from .db import ModelVersion
    with session() as s:
        mv = s.get(ModelVersion, brain.version) if brain.version else None
    adv = ((mv.metrics or {}).get("advisors") or {}) if mv else {}
    return {"rows_with_context": adv.get("rows_with_ctx"), "advisors_used": adv.get("used"),
            "verdict": adv.get("reason") or adv.get("verdict")}


_ = get_setting  # imported for callers that patch settings in tests
