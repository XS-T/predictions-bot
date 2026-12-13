"""This process's memory and uptime, so the hub can tell a bot that keeps restarting because it runs out of memory
(the container's limit is too low) from one that's merely busy."""
from __future__ import annotations

import resource
import time

STARTED_AT = time.time()


def _read(path: str) -> str | None:
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _mb(raw: str | None) -> float | None:
    if not raw or raw == "max":
        return None
    try:
        v = int(raw) / 2 ** 20
    except ValueError:
        return None
    return None if v > 2 ** 40 / 2 ** 20 else round(v, 1)  # "no limit" shows up as a huge number on cgroup v1


def info() -> dict:
    limit = _mb(_read("/sys/fs/cgroup/memory.max")) or _mb(_read("/sys/fs/cgroup/memory/memory.limit_in_bytes"))
    used = _mb(_read("/sys/fs/cgroup/memory.current")) or _mb(_read("/sys/fs/cgroup/memory/memory.usage_in_bytes"))
    peak = _mb(_read("/sys/fs/cgroup/memory.peak")) or _mb(_read("/sys/fs/cgroup/memory/memory.max_usage_in_bytes"))
    return {"started_at": round(STARTED_AT), "uptime_s": round(time.time() - STARTED_AT),
            "mem_limit_mb": limit, "mem_used_mb": used, "mem_peak_mb": peak,
            "rss_peak_mb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)}


MIN_LIMIT_MB = 1500
LAST_UNCLEAN: str | None = None  # set at startup when the previous run was killed or crashed   # training with every candle size and the 1-minute history needs about this much


# ---------------- unexpected restarts ----------------
# A heartbeat file in the data folder. A clean stop (redeploy, docker stop) marks it clean; if the next start finds
# it unclean, the process was killed (most often for memory) or crashed, and the bot says so in its log, which
# the hub turns into an alert.
def _state_path():
    from . import config
    return config.DATA_DIR / "runtime_state.json"


def _write(state: dict):
    import json
    import os
    p = _state_path()
    tmp = p.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(state))
        os.replace(tmp, p)
    except OSError:
        pass


def _heartbeat():
    while True:
        time.sleep(30)
        i = info()
        _write({"started_at": i["started_at"], "clean": False, "last_seen": round(time.time()),
                "mem_used_mb": i["mem_used_mb"], "mem_peak_mb": i["mem_peak_mb"], "mem_limit_mb": i["mem_limit_mb"]})


def begin() -> str | None:
    """Call once at startup. Returns a message if the previous run ended without a clean stop."""
    import json
    import threading
    prev = None
    try:
        prev = json.loads(_state_path().read_text())
    except (OSError, ValueError):
        pass
    i = info()
    _write({"started_at": i["started_at"], "clean": False, "last_seen": round(time.time()),
            "mem_limit_mb": i["mem_limit_mb"]})
    threading.Thread(target=_heartbeat, daemon=True, name="heartbeat").start()
    if not prev or prev.get("clean"):
        return None
    global LAST_UNCLEAN
    seen = time.strftime("%Y-%m-%d %H:%M", time.localtime(prev.get("last_seen") or prev.get("started_at") or 0))
    used, peak, lim = prev.get("mem_used_mb"), prev.get("mem_peak_mb"), prev.get("mem_limit_mb")
    worst = max(x for x in (used, peak, 0) if x is not None)
    if lim and worst >= 0.85 * lim:
        why = (f"It was using {worst:.0f} MB of its {lim:.0f} MB memory limit, so it most likely ran out of memory "
               f"and was killed. Raise its memory limit in the stack (…_MEM_LIMIT).")
    else:
        why = ("Its last memory reading was " + (f"{worst:.0f} MB of {lim:.0f} MB" if lim and worst else "unavailable")
               + ", so it may have crashed or the host restarted; check the container log.")
    LAST_UNCLEAN = f"Restarted unexpectedly: the previous run stopped without shutting down (last seen {seen}). {why}"
    return LAST_UNCLEAN


def end():
    """Call after a clean shutdown."""
    i = info()
    _write({"started_at": i["started_at"], "clean": True, "last_seen": round(time.time()),
            "mem_limit_mb": i["mem_limit_mb"]})
