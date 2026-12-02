"""Web search pool size: SEARCH_WORKERS (default 16), so a burst of searches doesn't queue behind 4."""

from __future__ import annotations

import os
import subprocess
import sys
import threading
from pathlib import Path

from traveldesk import config
from traveldesk.web.searches import SearchStore


def test_default_pool_is_sixteen():
    assert config.SEARCH_WORKERS == 16
    assert SearchStore().workers == 16


def _workers_with(value: str) -> int:
    """SEARCH_WORKERS as config reads it in a fresh process (config is read once at import)."""
    src = str(Path(config.__file__).resolve().parents[1])
    env = {**os.environ, "SEARCH_WORKERS": value, "PYTHONPATH": src}
    out = subprocess.run(
        [sys.executable, "-c", "from traveldesk import config; print(config.SEARCH_WORKERS)"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return int(out.stdout.strip())


def test_search_workers_env():
    assert _workers_with("5") == 5
    assert _workers_with("0") == 1  # never a pool with no workers


def test_sixteen_searches_run_at_once():
    started, release = threading.Semaphore(0), threading.Event()

    def runner(_text):
        started.release()
        release.wait(5)
        return {"status": "no_match"}

    store = SearchStore(runner=runner, workers=16)
    for i in range(16):
        store.start("UEMP1", f"search {i}")
    try:
        assert all(started.acquire(timeout=5) for _ in range(16))  # none waiting in the queue
    finally:
        release.set()
        store._pool.shutdown(wait=True)
