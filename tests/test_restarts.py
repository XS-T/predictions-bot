"""A start after the previous run was killed (usually for memory) or crashed is reported; a clean stop isn't."""
import json

from app import config, runtime


def test_unclean_restarts_are_reported_and_clean_ones_are_not(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(runtime, "LAST_UNCLEAN", None)
    monkeypatch.setattr(runtime.threading if hasattr(runtime, "threading") else __import__("threading"), "Thread",
                        lambda *a, **k: type("T", (), {"start": lambda self: None})())
    assert runtime.begin() is None, "first start ever"
    runtime.end()
    assert runtime.begin() is None, "after a clean stop"
    # killed while using 1,950 of 2,048 MB
    (tmp_path / "runtime_state.json").write_text(json.dumps(
        {"started_at": 1, "clean": False, "last_seen": 1_765_000_000, "mem_used_mb": 1950.0, "mem_limit_mb": 2048.0}))
    note = runtime.begin()
    assert note and "ran out of memory" in note and runtime.LAST_UNCLEAN == note
    (tmp_path / "runtime_state.json").write_text(json.dumps(
        {"started_at": 1, "clean": False, "last_seen": 1_765_000_000, "mem_used_mb": 400.0, "mem_limit_mb": 2048.0}))
    note = runtime.begin()
    assert note and "crashed or the host restarted" in note
