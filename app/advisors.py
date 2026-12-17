"""Advisors: what the other two bots think, turned into inputs this bot learns from.

CPTB (github.com/XS-T/CPTB) and PCBP both run the Crypto Bot code, each on its own Alpaca account with its own
history and models (PCBP carries on the bot that ran from October 2026). They're read the same way:

* every prediction a bot makes is stored in its database with the time it was made and, later, how it turned out.
  The database is read READ-ONLY. A bot's opinion at any moment is the latest prediction it had actually made by
  then, so history is honest: nothing it "knows now" leaks into the past;
* if a bot isn't predicting a coin right now, its current champion model is loaded from its models folder and
  asked directly, for live decisions only;
* each bot's recent track record is an input too, so this bot can learn when to trust which of them.

Live signals are recorded every hour (AdvisorSignal) and training prefers those recordings over replays.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import numpy as np
import pandas as pd
from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from . import config
from .db import AdvisorSignal, MinuteCandle, now, session
from .features import FEATURES

TEACHERS = ("cptb", "pcbp")
LABEL = {"cptb": "CPTB", "pcbp": "PCBP"}


def teacher_dir(bot: str) -> Path:
    return Path(config.CPTB_DATA_DIR if bot == "cptb" else config.PCBP_DATA_DIR)


from . import context  # noqa: E402
from .context import CONTEXT_FEATURES  # noqa: E402

ADVISOR_FEATURES = [
    "cptb_p",        # CPTB's latest probability that a trade wins (its raw model output)
    "cptb_age_h",    # how old that prediction is, in hours
    "cptb_acc",      # how often CPTB's recent graded predictions were right
    "has_cptb",      # 1 when a CPTB opinion was available
    "pcbp_p",        # the same four for PCBP
    "pcbp_age_h",
    "pcbp_acc",
    "has_pcbp",
    "agree",         # +1 both lean the same way, -1 they disagree, 0 unknown
] + CONTEXT_FEATURES  # live market context from the AI assist's web search (app/context.py), when switched on
ALL_FEATURES = FEATURES + ADVISOR_FEATURES
RECORD_VERSION = 2   # 1 = PCBP was the 1-minute program (pcbp_last, pcbp_mean60, ...): its recorded values don't apply

status: dict = {"cptb": {}, "pcbp": {}, "minutes": {}}
_lock = threading.Lock()
_cache: dict = {}


# ================================================================ a teacher's database and models (read-only)

def connect(bot: str) -> sqlite3.Connection:
    """Open a teacher's SQLite database without ever writing to it. While it runs (WAL files present) a plain
    read-only connection sees its live data; when it is stopped cleanly the database is complete and unchanging,
    so it is opened immutable (no lock files needed on a read-only mount)."""
    p = teacher_dir(bot) / "bot.db"
    if not p.exists():
        raise FileNotFoundError(f"{LABEL[bot]} database not found at {p}")
    try:
        con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10)
        con.execute("select 1 from sqlite_master limit 1").fetchone()
        return con
    except sqlite3.OperationalError:
        if Path(str(p) + "-wal").exists():
            raise
        con = sqlite3.connect(f"file:{p.as_posix()}?mode=ro&immutable=1", uri=True, timeout=10)
        con.execute("select 1 from sqlite_master limit 1").fetchone()
        return con


def _cptb_connect() -> sqlite3.Connection:  # kept for callers that predate PCBP running the same code
    return connect("cptb")


def _columns(con, table: str) -> set[str]:
    return {r[1] for r in con.execute(f"pragma table_info({table})")}


def snapshot(bot: str, max_age: float = 60.0) -> dict | None:
    """A teacher's predictions and champion model, cached for a minute. None if it can't be read."""
    hit = _cache.get(bot)
    if hit and time.time() - hit["at"] < max_age:
        return hit["snap"]
    try:
        con = connect(bot)
        try:
            have = _columns(con, "predictions")  # an older database may lack the newer columns
            want = ["id", "symbol", "timeframe", "ts", "created_at", "price", "prob_raw", "prob", "model_version",
                    "horizon", "resolve_ts", "resolved", "outcome", "net_return", "abstain_reason", "excluded"]
            cols = ", ".join(c if c in have else f"null as {c}" for c in want)
            preds = pd.read_sql_query(f"select {cols} from predictions", con)
            champ = con.execute("select id, path, timeframe, horizon, metrics, created_at from models "
                                "where status = 'champion' order by id desc limit 1").fetchone()
            settings = dict(con.execute("select key, value from settings").fetchall())
        finally:
            con.close()
        champion = None
        if champ:
            metrics = json.loads(champ[4]) if champ[4] else {}
            champion = {"version": champ[0], "path": champ[1], "timeframe": champ[2], "horizon": champ[3],
                        "created_at": champ[5], "trained_until": metrics.get("trained_until"),
                        "holdout_auc": (metrics.get("holdout") or {}).get("auc"), "model_type": metrics.get("model_type")}

        def setting(k, default=None):
            try:
                return json.loads(settings[k])
            except (KeyError, ValueError, TypeError):
                return default
        snap = {"preds": preds, "champion": champion, "timeframe": setting("timeframe", "4h"),
                "symbols": setting("symbols", []), "mode": setting("mode", "paper")}
        graded = preds[(preds["resolved"].fillna(0).astype(int) == 1) & preds["outcome"].notna()]
        status[bot] = {"ok": True, "read_at": now(), "predictions": int(len(preds)), "graded": int(len(graded)),
                       "first_prediction": int(preds["ts"].min()) if len(preds) else None,
                       "last_prediction": int(preds["ts"].max()) if len(preds) else None,
                       "champion": champion, "timeframe": snap["timeframe"], "symbols": snap["symbols"],
                       "path": str(teacher_dir(bot))}
    except Exception as e:  # missing mount, permissions, schema change: this bot keeps working without it
        snap = None
        status[bot] = {"ok": False, "error": f"{type(e).__name__}: {e}", "read_at": now(), "path": str(teacher_dir(bot))}
    _cache[bot] = {"at": time.time(), "snap": snap}
    return snap


def cptb_snapshot(max_age: float = 60.0) -> dict | None:
    return snapshot("cptb", max_age)


def _tf_hours(tf: str) -> int:
    return 4 if tf == "4h" else 1


def teacher_features(bot: str, sym: str, T: np.ndarray, snap: dict | None, lookback: int) -> pd.DataFrame:
    p_, age_, acc_, has_ = f"{bot}_p", f"{bot}_age_h", f"{bot}_acc", f"has_{bot}"
    out = pd.DataFrame({p_: np.nan, age_: np.nan, acc_: np.nan, has_: 0.0}, index=range(len(T)))
    if snap is None or not len(snap["preds"]):
        return out
    P = snap["preds"]
    P = P[P["excluded"].fillna(0).astype(int) == 0]
    prob = P["prob_raw"].fillna(P["prob"])
    P = P.assign(p=prob, avail=np.maximum(P["ts"].fillna(0), P["created_at"].fillna(0))).dropna(subset=["p"])
    mine = P[P["symbol"] == sym].sort_values("avail")
    if len(mine):
        avail = mine["avail"].to_numpy(float)
        i = np.searchsorted(avail, T, side="right") - 1
        ok = i >= 0
        ii = np.clip(i, 0, None)
        age = (T - avail[ii]) / 3600.0
        stale = 2 * _tf_hours(str(mine["timeframe"].iloc[-1] or snap["timeframe"])) + 1
        ok &= age <= stale
        out.loc[ok, p_] = mine["p"].to_numpy(float)[ii][ok]
        out.loc[ok, age_] = age[ok]
        out.loc[ok, has_] = 1.0
    # track record (all coins): was it right about win / no win, counted once each outcome was known
    R = P[(P["resolved"].fillna(0).astype(int) == 1) & P["outcome"].notna()].copy()
    if len(R):
        tfh = R["timeframe"].map(lambda t: _tf_hours(str(t))).fillna(4)
        R["known"] = R["resolve_ts"].fillna(R["ts"] + R["horizon"].fillna(6) * tfh * 3600)
        R = R.sort_values("known")
        hit = ((R["p"] > 0.5) == (R["outcome"].astype(int) == 1)).to_numpy(float)
        cum = np.r_[0.0, np.cumsum(hit)]
        k = np.searchsorted(R["known"].to_numpy(float), T, side="right")
        lo = np.maximum(k - lookback, 0)
        n = k - lo
        out[acc_] = np.where(n >= 10, (cum[k] - cum[lo]) / np.maximum(n, 1), np.nan)
    return out


def cptb_features(sym: str, T: np.ndarray, snap: dict | None, lookback: int) -> pd.DataFrame:
    return teacher_features("cptb", sym, T, snap, lookback)


def _model(bot: str, snap: dict):
    """A teacher's champion model, loaded from its (read-only) models folder. Cached by file and modification time."""
    ch = snap.get("champion") if snap else None
    if not ch or not ch.get("path"):
        return None, None
    path = teacher_dir(bot) / "models" / Path(str(ch["path"]).replace("\\", "/")).name
    try:
        key = (str(path), os.path.getmtime(path))
    except OSError:
        return None, ch
    if _cache.get(f"{bot}_model_key") != key:
        import joblib
        try:
            _cache[f"{bot}_model"] = joblib.load(path)
            _cache[f"{bot}_model_key"] = key
        except Exception as e:  # saved by a newer, incompatible version: fall back to its database
            status[bot]["model_error"] = f"{type(e).__name__}: {e}"
            _cache[f"{bot}_model"], _cache[f"{bot}_model_key"] = None, key
    return _cache.get(f"{bot}_model"), ch


def live_opinion(bot: str, sym: str, T: int, snap: dict | None) -> float | None:
    """Ask a teacher's champion model directly about the candle that just closed (live only, never for history)."""
    from .features import build_features
    from .market_data import BENCH, load_candles, tf_seconds
    from .models import model_X
    model, ch = _model(bot, snap)
    if model is None:
        return None
    if ch.get("trained_until") and T <= int(ch["trained_until"]):
        return None  # it has already trained on this period: its opinion here wouldn't be a real prediction
    tf = ch.get("timeframe") or "4h"
    try:
        df = load_candles(sym, tf, limit=400)
        if len(df) < 250:
            return None
        f = build_features(df, None if sym == BENCH else load_candles(BENCH, tf, limit=400))
        f = f[f["ts"] + tf_seconds(tf) <= T]
        if not len(f):
            return None
        from .mtf import attach as attach_mtf
        row = attach_mtf(f.iloc[-60:], sym, tf_seconds(tf)).iloc[[-1]]  # newer models read every candle size too
        return float(model.predict_proba(model_X(model, row))[:, 1][0])  # each model gets the inputs it trained on
    except Exception as e:
        status[bot]["model_error"] = f"{type(e).__name__}: {e}"
        return None


def cptb_live(sym: str, T: int, snap: dict | None) -> float | None:
    return live_opinion("cptb", sym, T, snap)


# ================================================================ putting it together

def attach(f: pd.DataFrame, sym: str, tfs: int, st: dict, live: bool = False) -> pd.DataFrame:
    """Add the advisor inputs to a feature frame for one coin (rows = candles, `ts` = candle open time)."""
    f = f.copy()
    T = (f["ts"].to_numpy(float) + tfs)
    snaps = {}
    with _lock:
        for bot in TEACHERS:
            snaps[bot] = snapshot(bot) if st.get(f"use_{bot}", True) else None
            c = teacher_features(bot, sym, T, snaps[bot], int(st.get("advisor_lookback", 50)))
            for col in c.columns:
                f[col] = c[col].to_numpy()
            f[f"source_{bot}"] = np.where(f[f"has_{bot}"] > 0, f"{bot}_db", "")
    if live and len(f):
        for bot in TEACHERS:
            if st.get(f"use_{bot}", True) and not f[f"has_{bot}"].iloc[-1]:
                v = live_opinion(bot, sym, int(T[-1]), snaps[bot])
                if v is not None:
                    f.loc[f.index[-1], [f"{bot}_p", f"{bot}_age_h", f"has_{bot}"]] = [v, 0.0, 1.0]
                    f.loc[f.index[-1], f"source_{bot}"] = f"{bot}_model"
    if not live:  # prefer what was actually recorded live at the time over a replay
        with session() as s:
            rec = s.execute(select(AdvisorSignal.ts, AdvisorSignal.values, AdvisorSignal.sources)
                            .where(AdvisorSignal.symbol == sym)).all()
        if rec:
            by_ts = {int(r[0]): (r[1] or {}, r[2] or {}) for r in rec}
            for i, t in zip(f.index, T.astype(int)):
                if t not in by_ts:
                    continue
                vals, srcs = by_ts[t]
                current = vals.get("v") == RECORD_VERSION
                for bot in TEACHERS:
                    if bot == "pcbp" and not current:
                        continue  # recorded when PCBP was the 1-minute program: not the same opinion
                    for k in (f"{bot}_p", f"{bot}_age_h", f"{bot}_acc", f"has_{bot}"):
                        if k in vals:
                            f.at[i, k] = np.nan if vals[k] is None else vals[k]
                    if srcs.get(bot):
                        f.at[i, f"source_{bot}"] = srcs[bot]
    c = context.features(sym, T)   # readings recorded before each decision only
    for col in CONTEXT_FEATURES:
        f[col] = c[col].to_numpy()
    sc = np.sign(f["cptb_p"].to_numpy(float) - 0.5)
    sp = np.sign(f["pcbp_p"].to_numpy(float) - 0.5)
    f["agree"] = np.nan_to_num(sc * sp, nan=0.0)
    return f


def record_live(sym: str, T: int, row: pd.Series):
    """Store what the advisors said at this decision, so later training uses the real live values."""
    vals = {k: (None if pd.isna(row.get(k)) else float(row.get(k))) for k in ADVISOR_FEATURES}
    vals["v"] = RECORD_VERSION
    srcs = {bot: row.get(f"source_{bot}") or "" for bot in TEACHERS}
    with session() as s:
        stmt = sqlite_insert(AdvisorSignal).values(symbol=sym, ts=int(T), values=vals, sources=srcs)
        s.execute(stmt.on_conflict_do_update(index_elements=["symbol", "ts"],
                                             set_={"values": stmt.excluded["values"], "sources": stmt.excluded["sources"]}))


def sync_minutes(symbols: list[str], days: int, min_interval: float = 55.0) -> int:
    """Kept for compatibility: the 1-minute store is kept in sync by app/minutes.py."""
    return 0


def report(st: dict) -> dict:
    """Everything the dashboard's Teachers tab shows about where the opinions come from."""
    snaps = {bot: (snapshot(bot) if st.get(f"use_{bot}", True) else None) for bot in TEACHERS}
    coins = {}
    for sym in st["symbols"]:
        with session() as s:
            n_min = s.scalar(select(func.count()).select_from(MinuteCandle).where(MinuteCandle.symbol == sym)) or 0
            last = s.scalars(select(AdvisorSignal).where(AdvisorSignal.symbol == sym)
                             .order_by(AdvisorSignal.ts.desc()).limit(1)).first()
            n_live = s.scalar(select(func.count()).select_from(AdvisorSignal).where(AdvisorSignal.symbol == sym)) or 0
        coins[sym] = {**{f"{bot}_follows": sym in ((snaps[bot] or {}).get("symbols") or []) for bot in TEACHERS},
                      "short_candles": n_min, "live_signals": n_live,
                      "latest": ({"ts": last.ts, **(last.values or {}), "sources": last.sources} if last else None)}
    return {**{bot: {**status.get(bot, {}), "enabled": bool(st.get(f"use_{bot}", True))} for bot in TEACHERS},
            "minutes": status.get("minutes", {}), "coins": coins, "features": ADVISOR_FEATURES}
