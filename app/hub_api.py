"""Hub API: accounts and 2FA, users and roles, audit log, alerts, backups, system, and the connectors that let this
one dashboard see and control CPTB and PCBP."""
from __future__ import annotations

import re
import threading

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from starlette.concurrency import run_in_threadpool

from . import alerts, audit, backups, config, hub, totp
from .auth import admin_user, check_pw, current_user, hash_pw, role_of
from .db import User, get_setting, log, session, set_setting

router = APIRouter()
Auth = Depends(current_user)
Admin = Depends(admin_user)
USERNAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{3,32}$")
ROLES = ("admin", "viewer")


def _ip(request: Request) -> str:
    return request.client.host if request.client else "?"


# ------------------------------------------------------------------ me + 2FA
@router.get("/api/me")
def me(user: User = Auth):
    if getattr(user, "service", False):
        return {"username": user.username, "role": "admin", "service": True}
    return {"username": user.username, "role": role_of(user), "totp_enabled": bool(user.totp_enabled),
            "require_2fa": config.REQUIRE_2FA, "last_login": user.last_login,
            "bots": {b: hub.connected(b) for b in ("cptb", "pcbp")}}


@router.post("/api/me/2fa/setup")
def twofa_setup(body: dict, user: User = Auth):
    if user.totp_enabled:
        raise HTTPException(400, "2FA is already on. Turn it off first to move it to a new phone.")
    if not check_pw(str(body.get("password", "")), user.password_hash):
        raise HTTPException(400, "Password is wrong")
    secret = totp.new_secret()
    with session() as s:
        row = s.get(User, user.id)
        row.totp_secret, row.totp_enabled = secret, False
    link = totp.uri(secret, user.username)
    return {"secret": secret, "uri": link, "qr_svg": totp.qr_svg(link)}


@router.post("/api/me/2fa/enable")
def twofa_enable(body: dict, request: Request, user: User = Auth):
    if user.totp_enabled:
        return {"ok": True}
    if not user.totp_secret:
        raise HTTPException(400, "Start the setup first")
    step = totp.verify(user.totp_secret, str(body.get("code", "")), None)
    if step is None:
        raise HTTPException(400, "That code doesn't match. Check the phone's clock and try the newest code.")
    with session() as s:
        row = s.get(User, user.id)
        row.totp_enabled, row.totp_last_step = True, step
    log(f"2FA turned on for {user.username}")
    alerts.raise_alert("info", "hub", "login", f"2FA turned on for {user.username}", f"from {_ip(request)}", cooldown=0)
    return {"ok": True}


@router.post("/api/me/2fa/disable")
def twofa_disable(body: dict, request: Request, user: User = Auth):
    if config.REQUIRE_2FA:
        raise HTTPException(400, "2FA is required on this dashboard. To move it to a new phone, ask an admin to reset it.")
    if not check_pw(str(body.get("password", "")), user.password_hash):
        raise HTTPException(400, "Password is wrong")
    if user.totp_enabled and totp.verify(user.totp_secret, str(body.get("code", "")), user.totp_last_step) is None:
        raise HTTPException(400, "2FA code is wrong")
    with session() as s:
        row = s.get(User, user.id)
        row.totp_enabled, row.totp_secret, row.totp_last_step = False, None, None
    alerts.raise_alert("warn", "hub", "login", f"2FA turned off for {user.username}", f"from {_ip(request)}", cooldown=0)
    return {"ok": True}


# ------------------------------------------------------------------ users
def _user_row(u: User) -> dict:
    return {"id": u.id, "username": u.username, "role": role_of(u), "totp_enabled": bool(u.totp_enabled),
            "disabled": bool(u.disabled), "last_login": u.last_login, "created_at": u.created_at}


def _active_admins(s, excluding: int | None = None) -> int:
    q = select(func.count(User.id)).where((User.role == "admin") | (User.role.is_(None)),
                                          (User.disabled.is_(False)) | (User.disabled.is_(None)))
    if excluding is not None:
        q = q.where(User.id != excluding)
    return s.scalar(q) or 0


@router.get("/api/users")
def users(user: User = Admin):
    with session() as s:
        return [_user_row(u) for u in s.scalars(select(User).order_by(User.id)).all()]


@router.post("/api/users")
def create_user(body: dict, request: Request, user: User = Admin):
    name, pw, role = str(body.get("username", "")).strip(), str(body.get("password", "")), body.get("role", "viewer")
    if not USERNAME_RE.match(name):
        raise HTTPException(400, "Username: 3–32 letters, digits, or . _ - @")
    if len(pw) < 10:
        raise HTTPException(400, "Password: at least 10 characters")
    if role not in ROLES:
        raise HTTPException(400, "Role must be admin or viewer")
    with session() as s:
        if s.scalars(select(User).where(User.username == name)).first():
            raise HTTPException(400, "That username is taken")
        u = User(username=name, password_hash=hash_pw(pw), role=role)
        s.add(u)
        s.flush()
        out = _user_row(u)
    log(f"User '{name}' ({role}) created by {user.username}", "warn")
    alerts.raise_alert("warn", "hub", "login", f"New {role} account: {name}", f"created by {user.username}", cooldown=0)
    return out


@router.post("/api/users/{uid}")
def update_user(uid: int, body: dict, user: User = Admin):
    with session() as s:
        u = s.get(User, uid)
        if not u:
            raise HTTPException(404, "No such user")
        changes = []
        if "role" in body and body["role"] != role_of(u):
            if body["role"] not in ROLES:
                raise HTTPException(400, "Role must be admin or viewer")
            if u.id == user.id:
                raise HTTPException(400, "You can't change your own role")
            if body["role"] != "admin" and _active_admins(s, excluding=u.id) == 0:
                raise HTTPException(400, "This is the last admin")
            u.role = body["role"]
            changes.append(f"role → {u.role}")
        if "disabled" in body and bool(body["disabled"]) != bool(u.disabled):
            if u.id == user.id:
                raise HTTPException(400, "You can't disable your own account")
            if body["disabled"] and role_of(u) == "admin" and _active_admins(s, excluding=u.id) == 0:
                raise HTTPException(400, "This is the last admin")
            u.disabled = bool(body["disabled"])
            changes.append("disabled" if u.disabled else "enabled")
        if body.get("password"):
            if len(str(body["password"])) < 10:
                raise HTTPException(400, "Password: at least 10 characters")
            u.password_hash = hash_pw(str(body["password"]))
            changes.append("password reset")
        if body.get("reset_2fa"):
            u.totp_enabled, u.totp_secret, u.totp_last_step = False, None, None
            changes.append("2FA reset")
        if changes:
            u.token_version = (u.token_version or 0) + 1  # signs that user out everywhere
        out = _user_row(u)
    if changes:
        log(f"User '{out['username']}' changed by {user.username}: {', '.join(changes)}", "warn")
        alerts.raise_alert("warn", "hub", "login", f"Account {out['username']} changed", f"{', '.join(changes)} by {user.username}",
                           cooldown=0)
    return out


@router.post("/api/users/{uid}/delete")
def delete_user(uid: int, user: User = Admin):
    with session() as s:
        u = s.get(User, uid)
        if not u:
            raise HTTPException(404, "No such user")
        if u.id == user.id:
            raise HTTPException(400, "You can't delete your own account")
        if role_of(u) == "admin" and _active_admins(s, excluding=u.id) == 0:
            raise HTTPException(400, "This is the last admin")
        name = u.username
        s.delete(u)
    log(f"User '{name}' deleted by {user.username}", "warn")
    alerts.raise_alert("warn", "hub", "login", f"Account {name} deleted", f"by {user.username}", cooldown=0)
    return {"ok": True}


# ------------------------------------------------------------------ audit
@router.get("/api/audit")
def audit_log(limit: int = 200, user_name: str | None = None, bot: str | None = None, before: int | None = None,
              user: User = Admin):
    return audit.query(limit, user_name, bot, before)


# ------------------------------------------------------------------ alerts
@router.get("/api/alerts")
def alert_list(since: int = 0, limit: int = 100, user: User = Auth):
    rows = alerts.recent(since, min(max(limit, 1), 500))
    if role_of(user) != "admin":
        for r in rows:
            r.pop("delivery", None)
    return {"alerts": rows, "last_seen": alerts.last_seen(user.username), "unseen": alerts.unseen_count(user.username)}


@router.post("/api/alerts/seen")
def alert_seen(body: dict, user: User = Auth):
    alerts.mark_seen(user.username, int(body.get("id") or 0))
    return {"ok": True}


@router.get("/api/alerts/settings")
def alert_settings(user: User = Admin):
    return alerts.public_config()


@router.post("/api/alerts/settings")
def save_alert_settings(body: dict, user: User = Admin):
    """Secrets are write-only: leave a secret field empty to keep it, or send clear_discord / clear_smtp_password."""
    if "discord_webhook" in body and body["discord_webhook"]:
        hook = str(body["discord_webhook"]).strip()
        if not re.match(r"^https://(discord\.com|discordapp\.com|ptb\.discord\.com|canary\.discord\.com)/api/webhooks/\d+/[\w-]+$", hook):
            raise HTTPException(400, "That doesn't look like a Discord webhook URL (https://discord.com/api/webhooks/…)")
        set_setting("alerts_discord_webhook", hook)
    if body.get("clear_discord"):
        set_setting("alerts_discord_webhook", "")
    if "email_to" in body:
        to = str(body["email_to"]).strip()
        if to and not all(re.match(r"^[^@\s,]+@[^@\s,]+\.[^@\s,]+$", x.strip()) for x in to.split(",")):
            raise HTTPException(400, "Email: one address, or several separated by commas")
        set_setting("alerts_email_to", to)
    if isinstance(body.get("smtp"), dict):
        cur = dict(get_setting("alerts_smtp", {}) or {})
        new = body["smtp"]
        for k in ("host", "user", "from"):
            if k in new:
                cur[k] = str(new[k]).strip()[:200]
        if "port" in new:
            try:
                cur["port"] = int(new["port"])
            except (TypeError, ValueError):
                raise HTTPException(400, "SMTP port must be a number")
            if not 1 <= cur["port"] <= 65535:
                raise HTTPException(400, "SMTP port must be 1–65535")
        if "security" in new:
            if new["security"] not in ("starttls", "ssl", "none"):
                raise HTTPException(400, "SMTP security must be starttls, ssl or none")
            cur["security"] = new["security"]
        if new.get("password"):
            cur["password"] = str(new["password"])
        if body.get("clear_smtp_password"):
            cur["password"] = ""
        set_setting("alerts_smtp", cur)
    if "min_level" in body:
        if body["min_level"] not in alerts.LEVELS:
            raise HTTPException(400, "Level must be info, warn or error")
        set_setting("alerts_min_level", body["min_level"])
    if "events" in body:
        ev = [e for e in body["events"] if e in alerts.EVENT_KINDS]
        set_setting("alerts_events", ev)
    log(f"Alert settings changed by {user.username}")
    return alerts.public_config()


@router.post("/api/alerts/test")
def alert_test(user: User = Admin):
    res = alerts.deliver("info", "hub", "test", "Test alert", f"Sent from the dashboard by {user.username}.", force=True)
    return {"result": res}


# ------------------------------------------------------------------ AI assist (optional)
@router.get("/api/assist")
def assist_get(user: User = Admin):
    from . import assist, context
    return {**assist.public_config(), "reviews": get_setting("assist_reviews", {}) or {},
            "history": (get_setting("assist_history", []) or [])[:20], "context_now": context.latest(),
            "context_in_model": context.used_by_model()}


@router.post("/api/assist/context")
def assist_context(user: User = Admin):
    from . import assist, context
    cfg = assist.config()
    if not cfg.get("context") or cfg["mode"] == "off" or not cfg["provider"] or not cfg["model"]:
        raise HTTPException(400, "Turn on market context and choose a provider and model first")
    if context.state["running"]:
        raise HTTPException(409, "Already running")
    threading.Thread(target=context.run, args=(f"requested by {user.username}",), daemon=True, name="ai-context").start()
    return {"ok": True}


@router.get("/api/assist/models")
def assist_models(provider: str, fresh: bool = False, user: User = Admin):
    from . import assist
    if provider not in assist.PROVIDERS:
        raise HTTPException(400, "Provider must be openrouter or zai")
    try:
        return {"provider": provider, "models": assist.list_models(provider, fresh)}
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, f"Couldn't list {provider} models: {type(e).__name__}: {str(e)[:200]}")


@router.post("/api/assist/settings")
def assist_settings(body: dict, user: User = Admin):
    """API keys are write-only: leave a key empty to keep it, or send clear_openrouter_key / clear_zai_key."""
    from . import assist
    try:
        return assist.save_config(body, user.username)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/api/assist/review")
def assist_review(body: dict | None = None, user: User = Admin):
    from . import assist
    cfg = assist.config()
    if cfg["mode"] == "off" or not cfg["provider"] or not cfg["model"]:
        raise HTTPException(400, "Choose a provider and model, and set the mode to Suggest or Auto-apply first")
    if assist.state["running"]:
        raise HTTPException(409, "A review is already running")
    bots = [b for b in (body or {}).get("bots") or cfg["bots"] if b in assist.BOTS]
    threading.Thread(target=assist.run_review, args=(f"requested by {user.username}", bots), daemon=True,
                     name="ai-assist").start()
    return {"ok": True, "bots": bots}


@router.post("/api/assist/apply")
def assist_apply(body: dict, user: User = Admin):
    from . import assist
    bot = body.get("bot")
    if bot not in assist.BOTS:
        raise HTTPException(400, "Unknown bot")
    try:
        return assist.apply_suggestions(bot, int(body.get("review_id") or 0), list(body.get("settings") or []),
                                        user.username)
    except ValueError as e:
        raise HTTPException(400, str(e))
    except hub.BotError as e:
        raise HTTPException(e.status, e.detail)


# ------------------------------------------------------------------ backups
NAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{6}$")


@router.get("/api/backups")
def backup_list(user: User = Admin):
    return {"status": backups.status(), "backups": backups.list_backups(),
            "settings": {"hour": get_setting("backup_hour", 3), "keep_days": get_setting("backup_keep_days", 14)}}


@router.post("/api/backups/run")
def backup_run(user: User = Admin):
    if backups.status()["running"]:
        raise HTTPException(400, "A backup is already running")

    def go():
        m = backups.run_backup(f"manual by {user.username}")
        if not m.get("ok"):
            alerts.raise_alert("error", "hub", "backup", "Backup FAILED", m.get("error") or "see System page", cooldown=0)
    threading.Thread(target=go, daemon=True).start()
    return {"ok": True}


@router.post("/api/backups/settings")
def backup_settings(body: dict, user: User = Admin):
    if "hour" in body:
        h = int(body["hour"])
        if not -1 <= h <= 23:
            raise HTTPException(400, "Hour must be 0–23, or -1 for no automatic backups")
        set_setting("backup_hour", h)
    if "keep_days" in body:
        d = int(body["keep_days"])
        if not 1 <= d <= 365:
            raise HTTPException(400, "Keep 1–365 days")
        set_setting("backup_keep_days", d)
    return {"hour": get_setting("backup_hour", 3), "keep_days": get_setting("backup_keep_days", 14)}


@router.get("/api/backups/{name}/{bot}.tar.gz")
def backup_download(name: str, bot: str, user: User = Admin):
    if not NAME_RE.match(name) or bot not in ("hub", "cptb", "pcbp"):
        raise HTTPException(404, "No such backup")
    p = backups.BACKUP_DIR / name / f"{bot}.tar.gz"
    if not p.is_file():
        raise HTTPException(404, "No such backup")
    return FileResponse(p, media_type="application/gzip", filename=f"{bot}-{name}.tar.gz")


# ------------------------------------------------------------------ hub: all bots
@router.get("/api/hub/overview")
def hub_overview(user: User = Auth):
    from .api import status
    return hub.overview(lambda: status(user), user.username)


@router.get("/api/hub/validate")
def hub_validate(user: User = Auth):
    from .api import validate
    return hub.validate_all(lambda: validate(user))


@router.post("/api/hub/pause_all")
def hub_pause_all(body: dict, user: User = Auth):
    pause = bool(body.get("pause", True))
    res = hub.pause_all(user.username, pause)
    alerts.raise_alert("warn", "all", "mode", f"All bots {'paused' if pause else 'resumed'}", f"by {user.username}: {res}",
                       cooldown=0)
    return {"results": res}


@router.post("/api/hub/kill_all")
def hub_kill_all(body: dict, user: User = Auth):
    res = hub.kill_all(user.username, bool(body.get("close", False)))
    alerts.raise_alert("error", "all", "kill_switch", "KILL SWITCH: all bots",
                       f"by {user.username}{' (positions closed)' if body.get('close') else ''}: {res}", cooldown=0)
    return {"results": res}


@router.get("/api/hub/system")
def hub_system(user: User = Admin):
    return hub.system_info()


# ------------------------------------------------------------------ connectors to CPTB / PCBP
@router.api_route("/api/bot/{bot}/{path:path}", methods=["GET", "POST"])
async def bot_api(bot: str, path: str, request: Request, user: User = Auth):
    if bot not in ("cptb", "pcbp"):
        raise HTTPException(404, "Unknown bot")
    if not hub.forward_allowed(bot, request.method, path):
        raise HTTPException(404, f"{hub.LABELS[bot]} has no '{path}' the hub can use")
    body = None
    if request.method == "POST":
        try:
            body = await request.json() if await request.body() else {}
        except ValueError:
            raise HTTPException(400, "Body must be JSON")
        if not isinstance(body, dict):
            raise HTTPException(400, "Body must be a JSON object")
        if bot in hub.CPTB_LIKE and path.strip("/") == "mode" and body.get("mode") == "live":
            from .api import confirm_identity  # the hub checks the person; the bot trusts the hub's key
            await run_in_threadpool(confirm_identity, user, str(body.pop("password", "")), str(body.pop("code", "")))
    params = dict(request.query_params)
    try:
        return await run_in_threadpool(hub.call, bot, request.method, f"api/{path.strip('/')}", user=user.username,
                                       body=body, params=params or None, timeout=180)
    except hub.BotError as e:
        if e.status == 401:  # the bot refused the hub's key: never let the browser mistake it for a hub logout
            raise HTTPException(502, f"{hub.LABELS[bot]} refused the hub's internal key. Check {bot.upper()}_TOKEN "
                                     f"matches the bot's key in the stack settings.")
        raise HTTPException(e.status if 400 <= e.status < 600 else 502, e.detail)
