from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

LXMF = pytest.importorskip("LXMF")
from RNS.vendor import umsgpack  # noqa: E402

from signal_relay.stamp_costs import StampCostSaver  # noqa: E402


def _router(storage: Path):
    """A real LXMRouter without its network start-up: only the state the stamp cost code uses."""
    router = LXMF.LXMRouter.__new__(LXMF.LXMRouter)
    router.storagepath = str(storage)
    router.cost_file_lock = threading.Lock()
    router.outbound_stamp_costs = {}
    return router


def _announce(router, count: int) -> None:
    for index in range(count):
        router.update_stamp_cost(index.to_bytes(16, "big"), 8)


def _wait_for(condition, timeout: float = 5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


def _saved(storage: Path) -> dict:
    return umsgpack.unpackb((storage / "outbound_stamp_costs").read_bytes())


def test_announces_do_not_rewrite_the_file_before_the_interval(tmp_path: Path) -> None:
    router = _router(tmp_path)
    saver = StampCostSaver(router, interval_seconds=60)
    try:
        _announce(router, 20)
        time.sleep(0.3)  # LXMF saves from one background thread per announce.
        assert not (tmp_path / "outbound_stamp_costs").exists()
        assert len(router.outbound_stamp_costs) == 20
    finally:
        saver.close()


def test_the_interval_saves_every_cost_seen_and_then_saves_again(tmp_path: Path) -> None:
    router = _router(tmp_path)
    saver = StampCostSaver(router, interval_seconds=0.2)
    path = tmp_path / "outbound_stamp_costs"
    try:
        _announce(router, 20)
        assert _wait_for(lambda: path.exists() and len(_saved(tmp_path)) == 20)
        _announce(router, 25)
        assert _wait_for(lambda: len(_saved(tmp_path)) == 25)
    finally:
        saver.close()


def test_close_saves_pending_costs_and_stops_the_timer(tmp_path: Path) -> None:
    router = _router(tmp_path)
    saver = StampCostSaver(router, interval_seconds=60)
    _announce(router, 5)
    assert _wait_for(lambda: saver.pending)
    saver.close()
    assert len(_saved(tmp_path)) == 5
    assert not saver.pending


def test_close_writes_nothing_without_pending_costs(tmp_path: Path) -> None:
    StampCostSaver(_router(tmp_path), interval_seconds=60).close()
    assert not (tmp_path / "outbound_stamp_costs").exists()
