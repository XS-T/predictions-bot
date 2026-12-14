import json
import time
from contextlib import contextmanager

from sqlalchemy import (JSON, Boolean, Column, Float, Integer, String, Text,
                        UniqueConstraint, create_engine, event, select)
from sqlalchemy.orm import declarative_base, sessionmaker

from . import config

engine = create_engine(
    config.DB_URL,
    connect_args={"check_same_thread": False, "timeout": 30} if config.DB_URL.startswith("sqlite") else {},
    pool_pre_ping=True,
)

if config.DB_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _pragma(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.close()

SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)
Base = declarative_base()


def now() -> int:
    return int(time.time())


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True)
    username = Column(String(64), unique=True, nullable=False)
    password_hash = Column(String(200), nullable=False)
    token_version = Column(Integer, default=0)  # bump to log out all sessions
    created_at = Column(Integer, default=now)
    role = Column(String(16), default="admin")      # admin (full control) | viewer (read-only). NULL = admin (older DBs)
    totp_secret = Column(String(64), nullable=True) # 2FA secret (pending until enabled)
    totp_enabled = Column(Boolean, default=False)
    totp_last_step = Column(Integer, nullable=True) # last accepted 2FA time step (no code reuse)
    disabled = Column(Boolean, default=False)
    last_login = Column(Integer, nullable=True)


class AuditLog(Base):
    """Every change made from the dashboard (and every login attempt): who, what, where from, and the result."""
    __tablename__ = "audit_log"
    id = Column(Integer, primary_key=True)
    ts = Column(Integer, default=now, index=True)
    username = Column(String(64), index=True)
    role = Column(String(16))
    ip = Column(String(64))
    bot = Column(String(16), index=True)      # hub | cptb | pcbp | all
    action = Column(String(200))
    status = Column(String(16))                # ok | failed | denied | error <code>
    details = Column(JSON)


class Alert(Base):
    """Alerts raised by the hub's monitor (bot down, kill switch, trades, errors, backups...)."""
    __tablename__ = "alerts"
    id = Column(Integer, primary_key=True)
    ts = Column(Integer, default=now, index=True)
    level = Column(String(8))                 # info | warn | error
    bot = Column(String(16))
    kind = Column(String(32))
    title = Column(String(200))
    message = Column(Text)
    delivery = Column(JSON)                   # per channel: sent / failed: reason / skipped


class Setting(Base):
    __tablename__ = "settings"
    key = Column(String(64), primary_key=True)
    value = Column(Text, nullable=False)


class Candle(Base):
    __tablename__ = "candles"
    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), index=True, nullable=False)
    ts = Column(Integer, index=True, nullable=False)  # candle OPEN time, epoch seconds, 1h granularity
    open = Column(Float)
    high = Column(Float)
    low = Column(Float)
    close = Column(Float)
    volume = Column(Float)
    __table_args__ = (UniqueConstraint("symbol", "ts", name="uq_candle"),)


class MinuteCandle(Base):
    """Short candles (PCBP's candle size, default 1 minute) for the coins PCBP has models for."""
    __tablename__ = "minute_candles"
    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), index=True, nullable=False)
    ts = Column(Integer, index=True, nullable=False)  # candle OPEN time
    open = Column(Float)
    high = Column(Float)
    low = Column(Float)
    close = Column(Float)
    volume = Column(Float)
    __table_args__ = (UniqueConstraint("symbol", "ts", name="uq_minute_candle"),)


class AdvisorSignal(Base):
    """What CPTB and PCBP were saying at each decision, recorded live. Training prefers these over replays."""
    __tablename__ = "advisor_signals"
    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), index=True, nullable=False)
    ts = Column(Integer, index=True, nullable=False)   # decision time (candle close)
    values = Column(JSON)                              # the advisor inputs
    sources = Column(JSON)                             # where each came from (cptb_db / cptb_model / pcbp_db / pcbp_model)
    __table_args__ = (UniqueConstraint("symbol", "ts", name="uq_advisor_signal"),)


class ContextSignal(Base):
    """Live market context per coin from the AI assist's web search, stamped with the time it was recorded.
    Training only ever uses a signal at decisions made after it was recorded."""
    __tablename__ = "context_signals"
    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), index=True, nullable=False)
    ts = Column(Integer, index=True, nullable=False)   # when it was recorded
    sentiment = Column(Float)                          # -1 (bearish news) .. +1 (bullish news); 0 = nothing notable
    event_risk = Column(Float)                         # 0..1: chance of an unusual shock in the next day
    n_sources = Column(Integer, default=0)             # cited sources the search really returned
    summary = Column(String(400))
    events = Column(JSON)                              # [{title, url, date}] verified against the search results
    provider = Column(String(20))
    model = Column(String(120))


class Prediction(Base):
    __tablename__ = "predictions"
    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), index=True)
    timeframe = Column(String(8))
    ts = Column(Integer, index=True)           # close time of the candle the prediction was made on
    created_at = Column(Integer, default=now)
    price = Column(Float)
    prob_raw = Column(Float)                   # model output
    prob = Column(Float)                       # after calibration from live track record
    model_version = Column(Integer)
    horizon = Column(Integer)                  # bars
    resolve_ts = Column(Integer, index=True)
    resolved = Column(Boolean, default=False, index=True)
    outcome = Column(Integer, nullable=True)   # 1 = move beat round-trip cost
    fwd_return = Column(Float, nullable=True)      # raw close-to-close move over the horizon
    net_return = Column(Float, nullable=True)      # realistic trade result: fees, spread, stop/target, trailing
    exit_reason = Column(String(16), nullable=True)
    abstain_reason = Column(Text, nullable=True)   # reality check refused to act on it (still graded, never traded)
    excluded = Column(Boolean, default=False)      # flagged by you or by a bad-data range: never learned from
    note = Column(Text, nullable=True)
    features = Column(JSON)


class Position(Base):
    __tablename__ = "positions"
    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), index=True)
    mode = Column(String(8))                   # paper | live
    qty = Column(Float)
    entry_price = Column(Float)
    entry_ts = Column(Integer, default=now)
    entry_fee = Column(Float, default=0.0)
    cost_usd = Column(Float)
    stop = Column(Float)
    take_profit = Column(Float)
    peak_price = Column(Float)
    exit_due_ts = Column(Integer)
    prediction_id = Column(Integer)
    entry_order_id = Column(String(64))
    entry_slippage = Column(Float, nullable=True)   # fill vs mid at decision (Alpaca fill data)
    prob = Column(Float)
    meta_prob = Column(Float, nullable=True)
    features = Column(JSON)


class Trade(Base):
    __tablename__ = "trades"
    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), index=True)
    mode = Column(String(8), index=True)
    qty = Column(Float)
    entry_price = Column(Float)
    exit_price = Column(Float)
    entry_ts = Column(Integer)
    exit_ts = Column(Integer, default=now, index=True)
    fees = Column(Float)
    pnl = Column(Float)
    pnl_pct = Column(Float)
    reason = Column(String(48))
    entry_order_id = Column(String(64))
    exit_order_id = Column(String(64))
    entry_slippage = Column(Float, nullable=True)
    exit_slippage = Column(Float, nullable=True)
    fee_pending = Column(Boolean, default=False)  # Alpaca posts sell fees end of day; reconciled from CFEE
    excluded = Column(Boolean, default=False)     # you marked it "don't learn from this"
    note = Column(Text, nullable=True)
    prob = Column(Float)
    meta_prob = Column(Float, nullable=True)
    features = Column(JSON)


class BuyLog(Base):
    """Every buy the bot made, for the daily spending limit."""
    __tablename__ = "buy_log"
    id = Column(Integer, primary_key=True)
    ts = Column(Integer, default=now, index=True)
    mode = Column(String(8), index=True)
    symbol = Column(String(20))
    usd = Column(Float)


class CoinScan(Base):
    """Latest coin-picker result per coin (what the data says about trading it)."""
    __tablename__ = "coin_scan"
    symbol = Column(String(20), primary_key=True)
    ts = Column(Integer, default=now)
    data = Column(JSON)


class CheckEvent(Base):
    """Every time a reality check stops the bot from trusting something: what, why, and what it did about it."""
    __tablename__ = "check_events"
    id = Column(Integer, primary_key=True)
    ts = Column(Integer, default=now, index=True)
    symbol = Column(String(20), nullable=True)
    kind = Column(String(32))          # stale_data, gap, bad_tick, quote_mismatch, out_of_range, disagreement, ...
    detail = Column(Text)
    action = Column(String(64))        # abstained, skipped_order, ignored_quote, retrain, threshold_up, ...


class BadRange(Base):
    """Candle data you (or the bot) marked as wrong: excluded from training and grading, optionally re-fetched."""
    __tablename__ = "bad_ranges"
    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), index=True)
    start = Column(Integer)
    end = Column(Integer)
    note = Column(Text)
    created_at = Column(Integer, default=now)
    refetched = Column(Integer, nullable=True)


class EquitySnapshot(Base):
    __tablename__ = "equity"
    id = Column(Integer, primary_key=True)
    ts = Column(Integer, default=now, index=True)
    mode = Column(String(8))
    equity = Column(Float)
    cash = Column(Float)


class ModelVersion(Base):
    __tablename__ = "models"
    id = Column(Integer, primary_key=True)
    created_at = Column(Integer, default=now)
    path = Column(String(300))
    timeframe = Column(String(8))
    horizon = Column(Integer)
    n_samples = Column(Integer)
    metrics = Column(JSON)
    status = Column(String(16))                # champion | rejected | retired
    notes = Column(Text)


class Event(Base):
    __tablename__ = "events"
    id = Column(Integer, primary_key=True)
    ts = Column(Integer, default=now, index=True)
    level = Column(String(8))
    message = Column(Text)


# ---- Runtime settings (editable from the dashboard) ----
DEFAULT_SETTINGS = {
    "mode": "paper",                  # paper | live
    "trading_enabled": False,         # master on/off for opening trades
    "symbols": ["BTC/USD", "ETH/USD", "SOL/USD", "AVAX/USD", "DOGE/USD", "LINK/USD"],
    "timeframe": "1h",                # 1h | 4h  (hourly: uses PCBP's last hour + CPTB's latest view)
    "model_type": "ensemble",         # ensemble (neural net + trees) | neural | gbm
    "horizon_hours": 24,              # how far ahead it predicts (and the max holding time of a trade)
    "horizon_bars": 24,               # derived: horizon_hours / timeframe hours (kept in sync, not set directly)
    # advisors: learning from the other two bots
    # alerts (Discord / email / browser). Secrets are write-only through the API and never sent back.
    "alerts_discord_webhook": "",
    "alerts_email_to": "",
    "alerts_smtp": {"host": "", "port": 587, "security": "starttls", "user": "", "password": "", "from": ""},
    "alerts_min_level": "warn",       # info | warn | error: lowest level that goes to Discord/email
    "alerts_events": ["bot_down", "kill_switch", "trade", "error", "backup", "validation", "mode", "login"],
    # backups
    "backup_hour": 3,                 # local hour for the daily backup
    "backup_keep_days": 14,
    "learn_from_teacher_trades": True, # CPTB's real closed trades become training examples for this bot
    "advisor_mode": "auto",           # auto: use advisors only while they help on unseen data | always | off
    "use_cptb": True,                 # read CPTB's predictions/model as inputs
    "use_pcbp": True,                 # read PCBP's predictions and models as inputs
    "pcbp_history_days": 90,          # unused since PCBP runs the Crypto Bot code (kept so older settings still load)
    "advisor_lookback": 50,           # graded predictions used for each bot's recent track record
    "history_days": 0,                # 0 = every bar Alpaca has; otherwise only the last N days
    # fee_rate + slippage are NOT user settings: the engine sets them from Alpaca (account crypto_tier ->
    # Alpaca's fee schedule; median bid/ask half-spread from live quotes). Values here are only used until
    # the first Alpaca read succeeds.
    "fee_rate": 0.0025,
    "slippage": 0.0005,
    "min_edge": 0.004,                # extra move required beyond round-trip cost to label a win
    "entry_threshold": 0.58,          # calibrated prob needed to buy
    "exit_threshold": 0.45,           # sell early if prob falls under this
    "auto_threshold": True,           # let the bot tune entry_threshold from its track record
    # Trade data (closed trades as lessons, and the losing-setups filter) only counts once the model's graded
    # predictions have proven good: enough of them, real skill on unseen data, and honest confidence.
    "minute_history_days": 0,           # 1-minute candles to keep: 0 = all Alpaca has (for the multi-timeframe view)
    "trade_learning_gate": True,
    "lock_trading_until_proven": True,  # no buying at all (paper or live) until the same checks pass
    "trade_learning_min_graded": 300,  # graded predictions first
    "trade_learning_min_auc": 0.55,    # the live model's AUC on unseen data (0.5 = coin flip)
    "use_meta_filter": True,          # learn from own trades to veto weak setups
    "min_trades_for_meta": 30,
    "max_position_pct": 0.15,         # of equity per position (scaled by confidence)
    # --- spending limits (0 = no limit; always also capped by Alpaca buying power) ---
    "max_total_invested_usd": 2000.0, # all bot positions together, at cost
    "max_per_coin_usd": 500.0,        # default limit per coin...
    "coin_limits": {},                # ...with per-coin overrides, e.g. {"BTC/USD": 1000}
    "max_per_trade_usd": 500.0,       # any single buy
    "max_daily_spend_usd": 2000.0,    # total bought in any rolling 24 hours
    # --- coin picker ---
    "auto_pick_coins": False,         # re-pick the coin list from the data weekly
    "auto_pick_count": 6,
    "max_open_positions": 4,
    "stop_atr_mult": 2.0,
    "tp_atr_mult": 4.0,
    "trailing_stop": True,
    "max_daily_loss_pct": 0.05,       # kill switch trips at -5% equity on the day
    "retrain_hours": 24,
    # --- reality checks (hallucination control) ---
    "max_data_age_hours": 2,          # newest Alpaca candle older than this -> don't predict
    "max_gap_hours": 3,               # more missing hours than this in the last 48h -> don't predict
    "bad_tick_sigma": 10,             # a candle move bigger than this many typical moves -> suspect data
    "max_quote_deviation": 0.03,      # live quote vs last candle further apart than this -> don't trust either
    "ood_max_features": 3,            # this many features outside anything seen in training -> abstain
    "max_model_disagreement": 0.25,   # neural net and trees differ by more than this -> abstain
    "overconfidence_pause_live": True,  # pause live entries when recent results fall well short of stated confidence
    "paused_symbols": [],             # coins you paused by hand
    "auto_delete_retired": False,     # delete old models automatically after each training run
    "keep_retired_models": 5,         # ...keeping this many of the newest retired ones for rollback
    "recency_half_life_days": 180,
    "kill_switch": False,
}


def _migrate():
    """Add columns introduced by newer versions to an existing SQLite database (keeps your data)."""
    from sqlalchemy import inspect, text
    insp = inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not insp.has_table(table.name):
                continue
            have = {c["name"] for c in insp.get_columns(table.name)}
            for col in table.columns:
                if col.name not in have:
                    conn.execute(text(f'ALTER TABLE {table.name} ADD COLUMN "{col.name}" {col.type.compile(engine.dialect)}'))
                    print(f"[INFO] DB upgrade: added {table.name}.{col.name}", flush=True)


def init_db():
    Base.metadata.create_all(engine)
    _migrate()
    with session() as s:  # upgrade: older versions stored the horizon in bars only
        if s.get(Setting, "horizon_hours") is None and s.get(Setting, "horizon_bars") is not None:
            bars = json.loads(s.get(Setting, "horizon_bars").value)
            tf = json.loads(s.get(Setting, "timeframe").value) if s.get(Setting, "timeframe") else "4h"
            s.add(Setting(key="horizon_hours", value=json.dumps(int(bars) * (4 if tf == "4h" else 1))))
        # the old 2-year history default becomes "everything Alpaca has" (a value you changed yourself is kept)
        hd = s.get(Setting, "history_days")
        if hd is not None and json.loads(hd.value) == 730 and s.get(Setting, "migrated_history_all") is None:
            hd.value = json.dumps(0)
            s.add(Setting(key="migrated_history_all", value="true"))
    with session() as s:
        for k, v in DEFAULT_SETTINGS.items():
            if s.get(Setting, k) is None:
                s.add(Setting(key=k, value=json.dumps(v)))


@contextmanager
def session():
    s = SessionLocal()
    try:
        yield s
        s.commit()
    except Exception:
        s.rollback()
        raise
    finally:
        s.close()


def get_setting(key, default=None):
    with session() as s:
        row = s.get(Setting, key)
        if row is None:
            return DEFAULT_SETTINGS.get(key, default)
        return json.loads(row.value)


# Hub-only settings that never go into the bot's settings (and never to the browser through /api/status):
# alert channels hold secrets (webhook URL, SMTP password); seen-markers are per user.
PRIVATE_PREFIXES = ("alerts_", "backup_")


def get_settings() -> dict:
    with session() as s:
        out = {k: v for k, v in DEFAULT_SETTINGS.items() if not k.startswith(PRIVATE_PREFIXES)}
        for row in s.scalars(select(Setting)):
            if not row.key.startswith(PRIVATE_PREFIXES):
                out[row.key] = json.loads(row.value)
        return out


def set_setting(key, value):
    with session() as s:
        row = s.get(Setting, key)
        if row is None:
            s.add(Setting(key=key, value=json.dumps(value)))
        else:
            row.value = json.dumps(value)


def log(message: str, level: str = "info"):
    print(f"[{level.upper()}] {message}", flush=True)
    try:
        with session() as s:
            s.add(Event(level=level, message=message[:2000]))
    except Exception:
        pass
