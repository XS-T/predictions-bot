"""Optional AI assist: an LLM (through OpenRouter or Z.ai) reviews each bot's track record and suggests bounded
changes to its trading settings.

The bots never depend on it: they predict, learn and trade the same way with it off. It sees only aggregate
statistics (graded predictions, calibration, closed-trade results, current settings), never keys, account numbers
or dollar balances. Every suggestion is checked against hard limits; anything else is discarded. By default the
suggestions wait for an admin to apply them. "Auto-apply" only ever applies changes that keep or lower risk, only
on bots trading on paper, and never changes what the model learns (min edge, horizon) - those stay suggestions.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from typing import Any

import httpx

from .db import get_setting, log, set_setting

OPENROUTER_URL = "https://openrouter.ai/api/v1"
ZAI_URL = os.getenv("ZAI_BASE_URL", "https://api.z.ai/api/paas/v4").rstrip("/")
# Z.ai's chat models (docs.z.ai, chat completion). JSON output is supported by the 5.3+ families.
ZAI_MODELS = ["glm-5.4", "glm-5.3", "glm-5.3-flash", "glm-5.3-flashx", "glm-5.2", "glm-5.1", "glm-5", "glm-4.7",
              "glm-4.6"]
PROVIDERS = ("openrouter", "zai")
MODES = ("off", "suggest", "auto")
BOTS = ("hub", "cptb", "pcbp")

# What it may suggest, the hard limits, and the most one review may move a value (fraction of the current value).
# "risk_up": a higher value takes more risk, so auto-apply never raises it. "learning": changes what the model
# learns (a full retrain), so it is only ever a suggestion.
LIMITS: dict[str, dict[str, Any]] = {
    "entry_threshold": {"lo": 0.55, "hi": 0.90, "step": 0.15, "risk_up": False},
    "exit_threshold": {"lo": 0.30, "hi": 0.55, "step": 0.25, "risk_up": False},
    "max_position_pct": {"lo": 0.02, "hi": 0.15, "step": 0.30, "risk_up": True, "int": False},
    "max_open_positions": {"lo": 1, "hi": 5, "step": 1.0, "risk_up": True, "int": True},
    "stop_atr_mult": {"lo": 1.0, "hi": 4.0, "step": 0.30, "risk_up": True},
    "tp_atr_mult": {"lo": 1.5, "hi": 8.0, "step": 0.30, "risk_up": False},
    "max_daily_loss_pct": {"lo": 0.01, "hi": 0.05, "step": 0.40, "risk_up": True},
    "min_edge": {"lo": 0.003, "hi": 0.015, "step": 0.50, "learning": True},
    "horizon_hours": {"choices": [4, 8, 12, 24, 48, 72], "learning": True, "int": True},
}

DEFAULTS = {"provider": "", "model": "", "mode": "suggest", "interval_hours": 24, "bots": list(BOTS),
            "web": True,          # reviews may search the web for current market conditions
            "context": False,     # record live market context per coin for the master model to learn from
            "context_hours": 4}
WEB_SEARCH_RESULTS = 8
NO_WEB_MODELS = ("glm-5.3-flash", "glm-5.3-flashx")  # Z.ai's vision/flash models can't use its web search tool
_models_cache: dict[str, tuple[float, list]] = {}
_lock = threading.Lock()
state = {"running": False, "last_error": None, "last_run": None}


# ------------------------------------------------------------------ configuration
def _key(provider: str) -> str:
    stored = (get_setting("assist_keys", {}) or {}).get(provider) or ""
    env = os.getenv("OPENROUTER_API_KEY" if provider == "openrouter" else "ZAI_API_KEY", "")
    return (stored or env).strip()


def key_source(provider: str) -> str | None:
    if (get_setting("assist_keys", {}) or {}).get(provider):
        return "dashboard"
    if os.getenv("OPENROUTER_API_KEY" if provider == "openrouter" else "ZAI_API_KEY", "").strip():
        return "environment"
    return None


def config() -> dict:
    cfg = {**DEFAULTS, **(get_setting("assist_config", {}) or {})}
    cfg["bots"] = [b for b in cfg.get("bots") or [] if b in BOTS]
    return cfg


def public_config() -> dict:
    cfg = config()
    return {**cfg, "keys": {p: key_source(p) for p in PROVIDERS},
            "available": [p for p in PROVIDERS if _key(p)], "limits": LIMITS, "state": state,
            "zai_base_url": ZAI_URL}


def save_config(body: dict, username: str) -> dict:
    cfg = config()
    keys = dict(get_setting("assist_keys", {}) or {})
    for p in PROVIDERS:
        new = str(body.get(f"{p}_key") or "").strip()
        if new:
            if not re.fullmatch(r"[\x21-\x7e]{16,300}", new):
                raise ValueError(f"That doesn't look like an API key for {p}")
            keys[p] = new
        if body.get(f"clear_{p}_key"):
            keys[p] = ""
    set_setting("assist_keys", keys)
    if "provider" in body:
        prov = body["provider"] or ""
        if prov and prov not in PROVIDERS:
            raise ValueError("Provider must be openrouter or zai")
        if prov and not _key(prov):
            raise ValueError(f"Add a {'OpenRouter' if prov == 'openrouter' else 'Z.ai'} API key first")
        cfg["provider"] = prov
    if "model" in body:
        model = str(body["model"] or "").strip()
        if model and not re.fullmatch(r"[\w.:/@+-]{1,120}", model):
            raise ValueError("That isn't a model name")
        if model and cfg["provider"] == "zai" and model not in ZAI_MODELS:
            raise ValueError(f"Z.ai model must be one of {', '.join(ZAI_MODELS)}")
        cfg["model"] = model
    if "mode" in body:
        if body["mode"] not in MODES:
            raise ValueError("Mode must be off, suggest or auto")
        cfg["mode"] = body["mode"]
    if "interval_hours" in body:
        try:
            iv = int(body["interval_hours"])
        except (TypeError, ValueError):
            raise ValueError("Review every (hours) must be a number")
        if not 6 <= iv <= 168:
            raise ValueError("Review every 6-168 hours")
        cfg["interval_hours"] = iv
    if "bots" in body:
        cfg["bots"] = [b for b in body["bots"] if b in BOTS]
    for flag in ("web", "context"):
        if flag in body:
            cfg[flag] = bool(body[flag])
    if "context_hours" in body:
        try:
            ch = int(body["context_hours"])
        except (TypeError, ValueError):
            raise ValueError("Market context every (hours) must be a number")
        if not 1 <= ch <= 24:
            raise ValueError("Market context every 1-24 hours")
        cfg["context_hours"] = ch
    if (cfg["web"] or cfg["context"]) and cfg["provider"] == "zai" and cfg["model"] in NO_WEB_MODELS:
        raise ValueError(f"{cfg['model']} can't search the web; pick glm-5.3 or another text model, or turn web search off")
    if cfg["provider"] and not _key(cfg["provider"]):
        cfg["provider"] = ""   # its key was removed
    set_setting("assist_config", cfg)
    log(f"AI assist settings changed by {username}: provider {cfg['provider'] or 'none'}, model "
        f"{cfg['model'] or '-'}, mode {cfg['mode']}")
    return public_config()


# ------------------------------------------------------------------ models
def list_models(provider: str, fresh: bool = False) -> list[dict]:
    """Models you can pick. Empty for a provider without a key, so its models only show once one is set."""
    if provider not in PROVIDERS or not _key(provider):
        return []
    if provider == "zai":
        return [{"id": m, "name": m.upper(), "json": not m.startswith("glm-4")}
                for m in ZAI_MODELS]
    hit = _models_cache.get(provider)
    if hit and not fresh and hit[0] > time.time() - 6 * 3600:
        return hit[1]
    r = httpx.get(f"{OPENROUTER_URL}/models", headers={"Authorization": f"Bearer {_key(provider)}"}, timeout=20)
    r.raise_for_status()
    out = []
    for m in r.json().get("data", []):
        params = set(m.get("supported_parameters") or [])
        if "text" not in ((m.get("architecture") or {}).get("output_modalities") or ["text"]):
            continue
        price = m.get("pricing") or {}
        try:
            per_m = (float(price.get("prompt") or 0) * 1e6, float(price.get("completion") or 0) * 1e6)
        except (TypeError, ValueError):
            per_m = (None, None)
        out.append({"id": m["id"], "name": m.get("name") or m["id"], "context": m.get("context_length"),
                    "price_in": per_m[0], "price_out": per_m[1],
                    "json": "response_format" in params or "structured_outputs" in params})
    out.sort(key=lambda x: (not x["json"], x["name"].lower()))
    _models_cache[provider] = (time.time(), out)
    return out


# ------------------------------------------------------------------ the LLM call
SYSTEM_PROMPT = """You review a self-learning crypto trading bot (spot only, long only, on Alpaca) and suggest small, \
evidence-based changes to its trading settings. You get its track record as JSON: graded predictions (each scored as \
the trade it would have made, after fees), calibration (stated probability vs how often it won), closed trades, \
whether trading is locked until predictions prove accurate, and its current settings.

Rules:
- Only suggest settings listed in "allowed", within their limits. Prefer no change when the evidence is thin \
(under ~100 graded predictions or ~20 trades): say so instead.
- Never suggest more risk to chase losses. If confidence is overstated (actual win rate well below predicted), \
suggest a higher entry threshold or smaller positions, not the opposite.
- Changing min_edge or horizon_hours retrains the model from scratch; suggest them rarely.
- You do not predict prices and must not claim profit is likely.

Answer with JSON only:
{"assessment": "2-4 plain sentences on how the bot is doing", "regime": "one short phrase on market conditions \
the stats suggest, or unknown", "suggestions": [{"setting": "name", "value": number, "reason": "one sentence"}]}"""


def _sources(provider: str, data: dict) -> list[dict]:
    """The pages the provider's web search really returned (used to verify what the model cites)."""
    out = []
    if provider == "openrouter":
        msg = ((data.get("choices") or [{}])[0].get("message") or {})
        for a in msg.get("annotations") or []:
            c = a.get("url_citation") or (a if a.get("type") == "url_citation" else None)
            if isinstance(c, dict) and c.get("url"):
                out.append({"url": c["url"], "title": c.get("title") or "", "date": ""})
    else:
        for r in data.get("web_search") or []:
            if isinstance(r, dict) and r.get("link"):
                out.append({"url": r["link"], "title": r.get("title") or "", "date": r.get("publish_date") or ""})
    seen, uniq = set(), []
    for x in out:
        if x["url"] not in seen:
            seen.add(x["url"])
            uniq.append(x)
    return uniq


def _chat(provider: str, model: str, messages: list[dict], json_mode: bool, web: bool = False) -> tuple[str, dict, list]:
    """One chat completion. With web=True the provider searches the web first; returns (text, usage, sources)."""
    key = _key(provider)
    if not key:
        raise RuntimeError(f"No {provider} API key")
    body: dict[str, Any] = {"model": model, "messages": messages, "temperature": 0.2, "max_tokens": 1500}
    if json_mode and not web:   # JSON mode and search tools don't mix on every model; the prompt asks for JSON
        body["response_format"] = {"type": "json_object"}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    if provider == "openrouter":
        url = f"{OPENROUTER_URL}/chat/completions"
        headers["X-Title"] = "Predictions Bot"
        if web:
            body["tools"] = [{"type": "openrouter:web_search", "parameters": {"max_results": WEB_SEARCH_RESULTS}}]
    else:
        url = f"{ZAI_URL}/chat/completions"
        body["thinking"] = {"type": "enabled"} if model.startswith("glm-5") else {"type": "disabled"}
        body["max_tokens"] = 4000  # room for its reasoning before the answer
        if web:
            if model in NO_WEB_MODELS:
                raise RuntimeError(f"{model} can't search the web; pick glm-5.3 or another text model")
            body["tools"] = [{"type": "web_search", "web_search": {
                "enable": True, "search_engine": "search_pro_jina", "search_result": True,
                "search_recency_filter": "oneDay", "count": WEB_SEARCH_RESULTS, "content_size": "medium"}}]

    def post(b):
        return httpx.post(url, headers=headers, json=b, timeout=httpx.Timeout(180, connect=10))
    r = post(body)
    if r.status_code == 400 and provider == "openrouter" and web:
        # older routes take web search as a plugin rather than a tool
        body.pop("tools", None)
        body["plugins"] = [{"id": "web", "max_results": WEB_SEARCH_RESULTS}]
        r = post(body)
    if r.status_code >= 400:
        try:
            msg = r.json().get("error", {}).get("message") or r.text
        except ValueError:
            msg = r.text
        raise RuntimeError(f"{provider} answered {r.status_code}: {str(msg)[:300]}")
    data = r.json()
    content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
    return content, data.get("usage") or {}, _sources(provider, data) if web else []


WEB_NOTE = """

You can search the web. Use it to check current market conditions (major news, macro events, sharp moves) that \
bear on these settings, and mention what you found in the assessment. The bot's own track record still decides; \
news alone is not a reason for more risk."""


def _parse(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except ValueError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise ValueError("The model didn't answer with JSON")
        return json.loads(m.group(0))


def clamp(suggestions: Any, current: dict, settings_extra: dict | None = None) -> tuple[list, list]:
    """Keep only suggestions for allowed settings, within limits and step size. Returns (kept, rejected)."""
    kept, rejected = [], []
    extra = settings_extra or {}
    seen = set()
    for s in suggestions if isinstance(suggestions, list) else []:
        if not isinstance(s, dict):
            continue
        name, reason = str(s.get("setting") or ""), str(s.get("reason") or "")[:300]
        lim = LIMITS.get(name)
        if not lim or name in seen:
            rejected.append({"setting": name[:60], "why": "not a setting it may change" if not lim else "repeated"})
            continue
        if name == "entry_threshold" and extra.get("auto_threshold"):
            rejected.append({"setting": name, "why": "auto-tune sets this from the bot's own track record"})
            continue
        try:
            v = float(s.get("value"))
        except (TypeError, ValueError):
            rejected.append({"setting": name, "why": "no number"})
            continue
        cur = current.get(name)
        if "choices" in lim:
            if int(v) not in lim["choices"]:
                rejected.append({"setting": name, "why": f"must be one of {lim['choices']}"})
                continue
            v = int(v)
        else:
            if not lim["lo"] <= v <= lim["hi"]:
                rejected.append({"setting": name, "why": f"outside {lim['lo']}-{lim['hi']}"})
                continue
            if isinstance(cur, (int, float)) and cur:
                most = abs(cur) * lim["step"] if not lim.get("int") else lim["step"]
                if abs(v - cur) > most + 1e-12:
                    rejected.append({"setting": name, "why": "too big a change for one review"})
                    continue
            v = int(round(v)) if lim.get("int") else round(v, 4)
        if cur is not None and v == cur:
            continue
        seen.add(name)
        kept.append({"setting": name, "value": v, "current": cur, "reason": reason,
                     "risk_up": bool(lim.get("risk_up")) and cur is not None and v > cur,
                     "learning": bool(lim.get("learning"))})
    after = {**current, **{k["setting"]: k["value"] for k in kept}}
    if after.get("tp_atr_mult") is not None and after.get("stop_atr_mult") is not None \
            and after["tp_atr_mult"] < after["stop_atr_mult"]:
        for k in [k for k in kept if k["setting"] in ("tp_atr_mult", "stop_atr_mult")]:
            kept.remove(k)
            rejected.append({"setting": k["setting"], "why": "take profit would be below the stop"})
    return kept, rejected


# ------------------------------------------------------------------ the review
def _summary(bot: str) -> dict:
    """Aggregate stats only: no keys, account numbers or dollar balances."""
    from . import hub
    from .auth import ServiceUser
    if bot == "hub":
        from . import api
        u = ServiceUser("hub:assist")
        status, perf = api.status(u), api.performance(mode=api.get_settings()["mode"], user=u)
    else:
        status = hub.call(bot, "GET", "api/status", user="hub:assist", timeout=30)
        mode = (status.get("settings") or {}).get("mode", "paper")
        perf = hub.call(bot, "GET", "api/performance", user="hub:assist", params={"mode": mode}, timeout=60)
    st = status.get("settings") or {}
    model = status.get("model") or {}
    hold = (model.get("metrics") or {}).get("holdout") or {}
    trades = perf.get("trades") or {}
    preds = perf.get("predictions") or {}
    return {
        "bot": hub.LABELS.get(bot, bot), "mode": st.get("mode"), "trading_enabled": st.get("trading_enabled"),
        "timeframe": st.get("timeframe"), "coins": st.get("symbols"),
        "model": {"version": model.get("version"), "auc_on_unseen_data": hold.get("auc")},
        "trading_locked_until_predictions_prove_good": (status.get("engine") or {}).get("trading_locked"),
        "trade_gate_checks": [{"name": c.get("name"), "ok": c.get("ok"), "detail": c.get("detail")}
                              for c in ((model.get("meta") or {}).get("trade_gate") or {}).get("checks", [])],
        "predictions": {k: preds.get(k) for k in ("graded", "base_rate", "brier", "signal_count", "signal_hit_rate",
                                                  "signal_avg_move", "direction_accuracy", "recent_100_hit_rate",
                                                  "calibration")},
        "trades": {"count": trades.get("n", 0), "win_rate": trades.get("win_rate"),
                   "profit_factor": trades.get("profit_factor"),
                   "by_exit_reason_count": {k: v.get("n") for k, v in (trades.get("by_reason") or {}).items()},
                   "per_coin_wins": {k: f"{v.get('wins')}/{v.get('n')}" for k, v in (trades.get("by_symbol") or {}).items()}},
        "settings": {k: st.get(k) for k in LIMITS} | {"auto_threshold": st.get("auto_threshold")},
    }


def _current(bot: str) -> dict:
    from . import hub
    if bot == "hub":
        from .db import get_settings
        return get_settings()
    return (hub.call(bot, "GET", "api/status", user="hub:assist", timeout=30).get("settings") or {})


def apply(bot: str, changes: dict, username: str) -> dict:
    """Send setting changes to a bot through its normal settings endpoint (same validation as the dashboard)."""
    from . import hub
    if not changes:
        return {}
    if bot == "hub":
        from . import api
        from .auth import ServiceUser
        return api.update_settings(changes, user=ServiceUser(username))
    return hub.call(bot, "POST", "api/settings", user=username, body=changes, timeout=60)


def review_bot(bot: str, cfg: dict, reason: str) -> dict:
    summary = _summary(bot)
    allowed = {k: ({"choices": v["choices"]} if "choices" in v else {"min": v["lo"], "max": v["hi"]})
               for k, v in LIMITS.items()}
    user_msg = json.dumps({"bot": summary, "allowed": allowed}, default=str)
    json_mode = cfg["provider"] == "openrouter" or not cfg["model"].startswith("glm-4")
    t0 = time.time()
    web = bool(cfg.get("web"))
    text, usage, sources = _chat(cfg["provider"], cfg["model"],
                                 [{"role": "system", "content": SYSTEM_PROMPT + (WEB_NOTE if web else "")},
                                  {"role": "user", "content": user_msg}], json_mode, web=web)
    out = _parse(text)
    kept, rejected = clamp(out.get("suggestions"), {k: summary["settings"].get(k) for k in LIMITS},
                           {"auto_threshold": summary["settings"].get("auto_threshold")})
    rev = {"id": int(time.time() * 1000), "bot": bot, "at": int(time.time()), "reason": reason,
           "provider": cfg["provider"], "model": cfg["model"], "seconds": round(time.time() - t0, 1),
           "assessment": str(out.get("assessment") or "")[:1200], "regime": str(out.get("regime") or "")[:120],
           "suggestions": kept, "rejected": rejected, "applied": [], "mode": summary["mode"],
           "tokens": {k: usage.get(k) for k in ("prompt_tokens", "completion_tokens") if k in usage},
           "sources": sources[:8]}
    if cfg["mode"] == "auto" and summary["mode"] == "paper":
        auto = {s["setting"]: s["value"] for s in kept if not s["risk_up"] and not s["learning"]}
        if auto:
            try:
                apply(bot, auto, "AI assist (auto)")
                rev["applied"] = sorted(auto)
                log(f"AI assist applied to {bot}: " + ", ".join(f"{k}={v}" for k, v in auto.items()))
            except Exception as e:  # noqa: BLE001
                rev["apply_error"] = str(e)[:300]
    return rev


def run_review(reason: str = "scheduled", bots: list | None = None) -> dict:
    cfg = config()
    if cfg["mode"] == "off" or not cfg["provider"] or not cfg["model"]:
        return {"ok": False, "msg": "AI assist is off, or no provider and model are chosen"}
    if not _lock.acquire(blocking=False):
        return {"ok": False, "msg": "A review is already running"}
    state["running"] = True
    try:
        reviews = dict(get_setting("assist_reviews", {}) or {})
        history = list(get_setting("assist_history", []) or [])
        done, errors = [], {}
        from . import hub
        for bot in bots or cfg["bots"]:
            if bot != "hub" and not hub.connected(bot):
                continue  # not part of this stack
            try:
                rev = review_bot(bot, cfg, reason)
            except Exception as e:  # noqa: BLE001
                errors[bot] = f"{type(e).__name__}: {e}"[:300]
                continue
            reviews[bot] = rev
            history = ([rev] + history)[:60]
            done.append(bot)
        set_setting("assist_reviews", reviews)
        set_setting("assist_history", history)
        state["last_run"] = int(time.time())
        state["last_error"] = "; ".join(f"{b}: {e}" for b, e in errors.items()) or None
        if errors:
            log("AI assist review failed for " + state["last_error"], "warn")
        return {"ok": not errors, "reviewed": done, "errors": errors}
    finally:
        state["running"] = False
        _lock.release()


def due() -> bool:
    cfg = config()
    if cfg["mode"] == "off" or not cfg["provider"] or not cfg["model"] or state["running"]:
        return False
    last = max([r.get("at", 0) for r in (get_setting("assist_reviews", {}) or {}).values()] or [0])
    return time.time() - last >= cfg["interval_hours"] * 3600


def apply_suggestions(bot: str, review_id: int, settings: list, username: str) -> dict:
    reviews = dict(get_setting("assist_reviews", {}) or {})
    rev = reviews.get(bot)
    if not rev or rev.get("id") != review_id:
        raise ValueError("That review is no longer the latest one; refresh the page")
    pick = {s["setting"]: s["value"] for s in rev["suggestions"] if s["setting"] in settings}
    if not pick:
        raise ValueError("Nothing to apply")
    current = _current(bot)
    # re-check against today's values: the step limit is relative to the current value
    kept, rejected = clamp([{"setting": k, "value": v, "reason": ""} for k, v in pick.items()],
                           {k: current.get(k) for k in LIMITS}, {"auto_threshold": current.get("auto_threshold")})
    if rejected:
        raise ValueError("Settings changed since the review: " + "; ".join(f"{r['setting']} {r['why']}" for r in rejected))
    apply(bot, {k["setting"]: k["value"] for k in kept}, username)
    rev["applied"] = sorted(set(rev.get("applied", [])) | {k["setting"] for k in kept})
    reviews[bot] = rev
    set_setting("assist_reviews", reviews)
    log(f"AI assist suggestions applied to {bot} by {username}: " + ", ".join(f"{k['setting']}={k['value']}" for k in kept))
    return rev
