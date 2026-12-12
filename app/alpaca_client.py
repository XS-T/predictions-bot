"""Minimal Alpaca REST client for crypto, built from docs.alpaca.markets.

Paper and live are separate accounts with separate keys; the API is identical, only the host differs:
  trading (paper):  https://paper-api.alpaca.markets/v2
  trading (live):   https://api.alpaca.markets/v2
  market data:      https://data.alpaca.markets/v1beta3/crypto/us/...   (either key works)
Auth: headers APCA-API-KEY-ID + APCA-API-SECRET-KEY.

Crypto specifics (docs): pairs like "BTC/USD"; order types market/limit/stop_limit; time_in_force gtc|ioc;
fractional qty; spot only (no shorting/margin); trades 24/7; fee is taken from the asset you RECEIVE
(buy fee in coin, sell fee in USD). Positions endpoints use the slash-less symbol ("BTCUSD").
"""
import threading
import time
from datetime import datetime, timezone
from decimal import ROUND_DOWN, Decimal

import httpx

TRADING = {"paper": "https://paper-api.alpaca.markets", "live": "https://api.alpaca.markets"}
DATA = "https://data.alpaca.markets"
TERMINAL = {"filled", "canceled", "expired", "rejected", "done_for_day"}


class AlpacaError(RuntimeError):
    def __init__(self, msg, status=None):
        super().__init__(msg)
        self.status = status


def pos_symbol(symbol: str) -> str:
    return symbol.replace("/", "").upper()


def same_symbol(a: str, b: str) -> bool:
    """Alpaca returns crypto as 'BTC/USD' in some places and legacy 'BTCUSD' in others."""
    return pos_symbol(a or "") == pos_symbol(b or "")


def pair_symbol(sym: str) -> str:
    """'BTCUSD' -> 'BTC/USD' (leaves 'BTC/USD' alone)."""
    if "/" in sym:
        return sym
    for quote in ("USDT", "USDC", "USD", "BTC"):
        if sym.endswith(quote) and len(sym) > len(quote):
            return f"{sym[:-len(quote)]}/{quote}"
    return sym


def fmt_qty(x, max_decimals: int = 9) -> str:
    """Plain decimal string for Alpaca, rounded DOWN (never '1e-05', never more than you hold)."""
    d = Decimal(str(x)).quantize(Decimal(1).scaleb(-max_decimals), rounding=ROUND_DOWN)
    s = format(d, "f").rstrip("0").rstrip(".")
    return s or "0"


def rfc3339(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Alpaca unreachable (maintenance, outage, network): after a connection fails, calls to that host fail at once for a
# while instead of each waiting out timeouts and retries. Without this every engine tick and every dashboard
# request sat for a minute or more per call, the bot stopped answering the hub ("is down"), and the hourly
# data sync and predictions fell hours behind.
OUTAGE_SECONDS = 60
_outage: dict[str, dict] = {}  # host -> {"until": ts, "since": ts, "error": str}
_outage_lock = threading.Lock()


def outage(host: str | None = None) -> dict | None:
    """The current outage for a host (or any host), if one is in effect."""
    now_ = time.time()
    with _outage_lock:
        for h, o in _outage.items():
            if (host is None or h == host) and o["until"] > now_:
                return {"host": h, **o}
    return None


def _host(url: str) -> str:
    return url.split("/")[2] if "://" in url else url


def _mark_down(host: str, err: str):
    now_ = time.time()
    with _outage_lock:
        o = _outage.get(host)
        since = o["since"] if o and o["until"] > now_ - OUTAGE_SECONDS else now_
        _outage[host] = {"until": now_ + OUTAGE_SECONDS, "since": since, "error": err}


def _mark_up(host: str):
    with _outage_lock:
        _outage.pop(host, None)


class AlpacaClient:
    def __init__(self, key: str, secret: str, env: str = "paper", timeout=20):
        if not key or not secret:
            raise AlpacaError(f"Alpaca {env} API key/secret not set in .env")
        self.env = env
        self.http = httpx.Client(timeout=httpx.Timeout(timeout, connect=5.0), headers={
            "APCA-API-KEY-ID": key, "APCA-API-SECRET-KEY": secret, "User-Agent": "predictions-bot/1.0"})

    # ---------- core ----------
    def _req(self, method, url, params=None, json=None, retries=3, ok404=False):
        host = _host(url)
        o = outage(host)
        if o:
            raise AlpacaError(f"Alpaca ({host}) unreachable since {time.strftime('%H:%M', time.localtime(o['since']))} "
                              f"({o['error']}); trying again within {OUTAGE_SECONDS}s")
        for attempt in range(retries):
            try:
                r = self.http.request(method, url, params=params, json=json)
            except httpx.HTTPError as e:
                connect = isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout))
                if attempt == retries - 1 or (connect and attempt >= 1):
                    if connect or isinstance(e, httpx.TimeoutException):
                        _mark_down(host, type(e).__name__)
                    raise AlpacaError(f"Network error talking to Alpaca: {e!r}")
                time.sleep(1.5 * (attempt + 1))
                continue
            _mark_up(host)
            if r.status_code == 429 or r.status_code >= 500:
                if attempt == retries - 1:
                    raise AlpacaError(f"Alpaca {r.status_code}: {r.text[:300]}", r.status_code)
                reset = r.headers.get("X-RateLimit-Reset")
                wait = max(1.0, float(reset) - time.time()) if reset and reset.isdigit() else 2 ** attempt
                time.sleep(min(wait, 30))
                continue
            if r.status_code == 404 and ok404:
                return None
            if r.status_code in (401, 403) and "/v2/orders" not in url:
                raise AlpacaError(f"Alpaca rejected the {self.env} API key ({r.status_code}). Paper and live keys are "
                                  f"different — check you used the {self.env} pair. {r.text[:200]}", r.status_code)
            if r.status_code >= 400:
                try:
                    msg = r.json().get("message", r.text)
                except Exception:
                    msg = r.text
                raise AlpacaError(f"Alpaca {r.status_code}: {msg[:300]}", r.status_code)
            return r.json() if r.content else {}

    def _t(self, method, path, **kw):
        return self._req(method, TRADING[self.env] + path, **kw)

    # ---------- trading ----------
    def account(self):
        return self._t("GET", "/v2/account")

    def crypto_assets(self):
        return self._t("GET", "/v2/assets", params={"asset_class": "crypto", "status": "active"})

    def asset(self, symbol: str):
        # Looked up from the crypto asset list instead of /v2/assets/{symbol}: a "BTC/USD" path segment needs
        # URL-encoding / legacy symbology, and the list works the same on paper and live.
        return next((a for a in self.crypto_assets() or [] if same_symbol(a.get("symbol"), symbol)), None)

    def position(self, symbol: str):
        return next((p for p in self.positions() or [] if same_symbol(p.get("symbol"), symbol)), None)

    def positions(self):
        return self._t("GET", "/v2/positions")

    def submit_order(self, symbol, side, qty=None, notional=None, client_order_id=None, tif="gtc"):
        body = {"symbol": symbol, "side": side, "type": "market", "time_in_force": tif}
        if qty is not None:
            body["qty"] = fmt_qty(qty)
        else:
            body["notional"] = fmt_qty(notional, 2)
        if client_order_id:
            body["client_order_id"] = client_order_id
        return self._t("POST", "/v2/orders", json=body, retries=1)

    def close_position(self, symbol: str):
        """Liquidate the whole position (Alpaca handles fractional dust). Returns the closing order."""
        return self._t("DELETE", f"/v2/positions/{pos_symbol(symbol)}", retries=1)

    def order(self, order_id: str):
        return self._t("GET", f"/v2/orders/{order_id}")

    def order_by_client_id(self, client_order_id: str):
        return self._t("GET", "/v2/orders:by_client_order_id", params={"client_order_id": client_order_id},
                       ok404=True)

    def orders(self, status="all", limit=100, after: int | None = None, symbols: list[str] | None = None):
        params = {"status": status, "limit": limit, "direction": "desc"}
        if after:
            params["after"] = rfc3339(after)
        if symbols:
            params["symbols"] = ",".join(symbols)
        return self._t("GET", "/v2/orders", params=params)

    def activities(self, activity_type: str, after: int | None = None, page_size=100):
        """All activities of one type (e.g. CFEE crypto fees, FILL), newest first, following pagination."""
        out, token = [], None
        while True:
            params = {"direction": "desc", "page_size": page_size}
            if after:
                params["after"] = rfc3339(after)
            if token:
                params["page_token"] = token
            page = self._t("GET", f"/v2/account/activities/{activity_type}", params=params) or []
            out.extend(page)
            if len(page) < page_size:
                return out
            token = page[-1]["id"]

    def portfolio_history(self, period="1M", timeframe="1H"):
        return self._t("GET", "/v2/account/portfolio/history",
                       params={"period": period, "timeframe": timeframe,
                               "intraday_reporting": "continuous", "pnl_reset": "no_reset"})

    def cancel_order(self, order_id: str):
        return self._t("DELETE", f"/v2/orders/{order_id}", ok404=True)

    # ---------- market data ----------
    def bars(self, symbols: list[str], start: int, end: int, timeframe="1Hour") -> dict:
        """Returns {symbol: [bar,...]} following next_page_token pagination."""
        out, token = {}, None
        while True:
            params = {"symbols": ",".join(symbols), "timeframe": timeframe, "start": rfc3339(start),
                      "end": rfc3339(end), "limit": 10000, "sort": "asc"}
            if token:
                params["page_token"] = token
            resp = self._req("GET", f"{DATA}/v1beta3/crypto/us/bars", params=params)
            for sym, rows in (resp.get("bars") or {}).items():
                out.setdefault(sym, []).extend(rows)
            token = resp.get("next_page_token")
            if not token:
                return out
            time.sleep(0.3)

    def latest_quotes(self, symbols: list[str]) -> dict:
        resp = self._req("GET", f"{DATA}/v1beta3/crypto/us/latest/quotes", params={"symbols": ",".join(symbols)})
        return resp.get("quotes") or {}

    def latest_trades(self, symbols: list[str]) -> dict:
        resp = self._req("GET", f"{DATA}/v1beta3/crypto/us/latest/trades", params={"symbols": ",".join(symbols)})
        return resp.get("trades") or {}
