"""Entry point: python -m app.main"""
import signal

import uvicorn

from . import config, runtime
from .auth import ensure_admin
from .db import init_db, log


def _stopped(signum, _frame):
    runtime.end()
    raise SystemExit(0)


def main():
    init_db()
    note = runtime.begin()
    if note:
        log(note, "error")
    ensure_admin()
    from .api import app
    from .engine import engine
    from .learner import brain

    brain.load()
    engine.start()
    from .hub import monitor
    monitor.start()  # watches all three bots: alerts, daily backup
    if note:  # the monitor only alerts on errors logged after it starts, so say this one directly
        from . import alerts
        alerts.raise_alert("error", "hub", "restart", "Predictions Bot restarted unexpectedly", note, cooldown=0)
    log(f"Dashboard on http://{config.HOST}:{config.PORT}  (data source: {config.DATA_SOURCE})")
    # Behind Traefik, trust X-Forwarded-For from the proxy so login rate-limiting sees real client IPs.
    # A clean stop (redeploy, docker stop) is recorded; a kill or crash never is. uvicorn shuts down gracefully,
    # then restores these handlers and re-raises the signal, so this runs after its shutdown.
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, _stopped)
    uvicorn.run(app, host=config.HOST, port=config.PORT, log_level="warning", proxy_headers=True,
                forwarded_allow_ips=config.FORWARDED_ALLOW_IPS)
    runtime.end()  # uvicorn versions that return from run() instead of re-raising the signal


if __name__ == "__main__":
    main()
