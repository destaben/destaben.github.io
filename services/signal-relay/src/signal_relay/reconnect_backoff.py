from __future__ import annotations

import functools
import threading
import time
import weakref
from typing import Any

DEFAULT_MAX_WAIT_SECONDS = 60 * 60
DEFAULT_ISOLATED_MAX_WAIT_SECONDS = 5 * 60
DEFAULT_STABLE_SECONDS = 60


def install_reconnect_backoff(
    interface_class: Any,
    max_wait_seconds: float = DEFAULT_MAX_WAIT_SECONDS,
    isolated_max_wait_seconds: float = DEFAULT_ISOLATED_MAX_WAIT_SECONDS,
    stable_seconds: float = DEFAULT_STABLE_SECONDS,
) -> None:
    """Makes RNS TCP clients wait longer after each failed reconnection.

    RNS retries a lost node every `RECONNECT_WAIT` (5) seconds for ever and has no option for it, so one dead public
    node means a name lookup every 5 seconds. With this, each interface doubles its own wait up to the limit. It goes
    back to the first wait only after a connection that lasted, so a node that accepts and drops connections is also
    retried less and less.

    When no node is connected, the relay itself has probably lost its connection, so the wait stays under the shorter
    `isolated_max_wait_seconds` and the relay is back soon after the connection returns.

    RNS sleeps `RECONNECT_WAIT` before every call to `connect()`; the rest of the wait is added here. Call it before
    `RNS.Reticulum()`, which creates the interfaces.
    """
    if hasattr(interface_class, "_backoff_next_wait"):
        return

    original_connect = interface_class.connect
    interfaces: weakref.WeakSet[Any] = weakref.WeakSet()
    interfaces_lock = threading.Lock()

    def any_online() -> bool:
        with interfaces_lock:
            return any(interface.online for interface in interfaces)

    @functools.wraps(original_connect)
    def connect(self: Any, initial: bool = False) -> bool:
        with interfaces_lock:
            interfaces.add(self)
        if not initial:
            first_wait = self.RECONNECT_WAIT
            connected_at, self._backoff_connected_at = self._backoff_connected_at, None
            if connected_at is not None and time.monotonic() - first_wait - connected_at >= stable_seconds:
                self._backoff_next_wait = None
            wait = first_wait if self._backoff_next_wait is None else self._backoff_next_wait
            if not any_online():
                wait = min(wait, isolated_max_wait_seconds)
            self._backoff_next_wait = min(wait * 2, max_wait_seconds)
            time.sleep(max(0, wait - first_wait))
        connected = original_connect(self, initial=initial)
        if connected:
            self._backoff_connected_at = time.monotonic()
        return connected

    interface_class._backoff_next_wait = None
    interface_class._backoff_connected_at = None
    interface_class.connect = connect
