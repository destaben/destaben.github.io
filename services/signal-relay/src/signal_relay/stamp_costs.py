from __future__ import annotations

import threading
from typing import Any

DEFAULT_INTERVAL_SECONDS = 15 * 60


class StampCostSaver:
    """Groups LXMF's stamp cost saves.

    LXMF rewrites its whole `outbound_stamp_costs` file for every delivery announce it hears. On public Reticulum
    nodes that is hundreds of kilobytes every few seconds, which wears out flash storage. The costs stay current in
    memory; only the copy on disk is delayed. An abrupt exit loses at most one interval of costs, and the relay
    learns them again from later announces.
    """

    def __init__(self, router: Any, interval_seconds: float = DEFAULT_INTERVAL_SECONDS) -> None:
        self._save = router.save_outbound_stamp_costs
        self._interval_seconds = interval_seconds
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._closed = False
        router.save_outbound_stamp_costs = self._request_save

    @property
    def pending(self) -> bool:
        with self._lock:
            return self._timer is not None

    def close(self) -> None:
        with self._lock:
            self._closed = True
            timer, self._timer = self._timer, None
        if timer is not None:
            timer.cancel()
            self._save()

    def _request_save(self) -> None:
        with self._lock:
            if self._closed or self._timer is not None:
                return
            self._timer = threading.Timer(self._interval_seconds, self._save_now)
            self._timer.daemon = True
            self._timer.start()

    def _save_now(self) -> None:
        # Cleared before saving, so an announce that arrives during the save schedules the next one.
        with self._lock:
            self._timer = None
        self._save()
