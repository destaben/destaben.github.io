from __future__ import annotations

import inspect
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

RNS = pytest.importorskip("RNS")
from RNS.Interfaces import TCPInterface  # noqa: E402

from signal_relay.reconnect_backoff import install_reconnect_backoff  # noqa: E402

BASE = 0.05


@pytest.fixture
def lookups(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Times of the name lookups made by RNS: one per connection attempt."""
    times: list[float] = []

    def resolve(host, port, **_kwargs):
        times.append(time.monotonic())
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

    class ResolverSocketModule:
        getaddrinfo = staticmethod(resolve)

        def __getattr__(self, name):
            return getattr(socket, name)

    monkeypatch.setattr(TCPInterface, "socket", ResolverSocketModule())
    monkeypatch.setattr(TCPInterface.TCPClientInterface, "RECONNECT_WAIT", BASE)
    # Another test may have started a relay in this process, which installs the backoff on the RNS class itself.
    original = inspect.unwrap(TCPInterface.TCPClientInterface.connect)
    monkeypatch.setattr(TCPInterface.TCPClientInterface, "connect", original)
    monkeypatch.delattr(TCPInterface.TCPClientInterface, "_backoff_next_wait", raising=False)
    # An interface reads its announce limits from the running Reticulum instance; none of them matter here.
    limits = {name: (lambda: 1) for name in dir(RNS.Reticulum) if name.startswith("_default_")}
    monkeypatch.setattr(RNS.Reticulum, "get_instance", staticmethod(lambda: SimpleNamespace(**limits)))
    monkeypatch.setattr(RNS.Reticulum, "panic_on_interface_error", False, raising=False)
    return times


def _client_class(*, max_wait: float, isolated: float = 60, stable: float = 60):
    """The real RNS TCP client with the backoff, as a subclass so other tests keep the original."""

    class Client(TCPInterface.TCPClientInterface):
        pass

    install_reconnect_backoff(
        Client, max_wait_seconds=max_wait, isolated_max_wait_seconds=isolated, stable_seconds=stable
    )
    return Client


def _connect(client_class, port: int):
    return client_class(
        None,
        {
            "name": "node",
            "target_host": "node.example",
            "target_port": str(port),
            # Skips the tunnel set-up, which needs a running RNS Transport.
            "kiss_framing": "yes",
        },
    )


def _client(port: int, **limits: float):
    return _connect(_client_class(**limits), port)


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _wait_for(condition, timeout: float = 10) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.005)
    return condition()


def _stop(client) -> None:
    """Closes the client and waits for its thread: RNS can keep retrying after `detach()` and disturb the next test."""
    client.max_reconnect_tries = 0
    client.detach()
    assert _wait_for(lambda: not client.IN)


def _gaps(times: list[float]) -> list[float]:
    return [later - earlier for earlier, later in zip(times, times[1:])]


def test_an_unreachable_node_is_retried_less_and_less_up_to_the_limit(lookups) -> None:
    client = _client(_closed_port(), max_wait=0.4)
    assert _wait_for(lambda: len(lookups) >= 7)
    _stop(client)

    gaps = _gaps(lookups)
    for gap, expected in zip(gaps, [0.05, 0.1, 0.2, 0.4, 0.4, 0.4]):
        assert gap >= expected * 0.95
    # Without the limit the last wait would be 1.6 s.
    assert gaps[5] < 1.2


def test_a_node_that_comes_back_is_connected_again(lookups) -> None:
    port = _closed_port()
    client = _client(port, max_wait=0.2)
    assert _wait_for(lambda: len(lookups) >= 4)
    assert not client.online

    with socket.create_server(("127.0.0.1", port)):
        assert _wait_for(lambda: client.online)
        _stop(client)


def test_a_short_cut_after_a_stable_connection_is_retried_at_the_first_wait(lookups) -> None:
    port = _closed_port()
    client = _client(port, max_wait=5, stable=0.2)
    assert _wait_for(lambda: len(lookups) >= 5)

    with socket.create_server(("127.0.0.1", port)) as server:
        server.settimeout(10)
        node, _ = server.accept()
        assert _wait_for(lambda: client.online)
        time.sleep(0.5)
        cut_at = time.monotonic()
        node.close()
        assert _wait_for(lambda: lookups[-1] > cut_at)
        # The wait had already grown to 1.6 s before the node came back.
        assert lookups[-1] - cut_at < 0.8
        _stop(client)


def test_a_node_that_accepts_and_drops_connections_is_also_retried_less(lookups) -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        stop = threading.Event()

        def drop_everything() -> None:
            while not stop.is_set():
                try:
                    server.accept()[0].close()
                except OSError:
                    return

        threading.Thread(target=drop_everything, daemon=True).start()
        client = _client(server.getsockname()[1], max_wait=10)
        assert _wait_for(lambda: len(lookups) >= 6)
        for gap, expected in zip(_gaps(lookups), [0.05, 0.1, 0.2, 0.4, 0.8]):
            assert gap >= expected * 0.95
        _stop(client)
        stop.set()


def test_waits_stay_short_while_no_node_is_connected(lookups) -> None:
    client = _client(_closed_port(), max_wait=10, isolated=0.2)
    assert _wait_for(lambda: len(lookups) >= 8)
    _stop(client)
    # Without the shorter limit the seventh wait would be 3.2 s.
    assert max(_gaps(lookups)[:7]) < 1


def test_one_dead_node_passes_the_short_limit_while_another_is_connected(lookups) -> None:
    client_class = _client_class(max_wait=10, isolated=0.1)
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(10)
        healthy = _connect(client_class, server.getsockname()[1])
        node, _ = server.accept()
        assert healthy.online
        lookups.clear()
        dead = _connect(client_class, _closed_port())
        assert _wait_for(lambda: len(lookups) >= 6)
        for gap, expected in zip(_gaps(lookups), [0.05, 0.1, 0.2, 0.4, 0.8]):
            assert gap >= expected * 0.95
        _stop(dead)
        _stop(healthy)
        node.close()


def test_installing_twice_does_not_add_the_wait_twice(lookups) -> None:
    class Client(TCPInterface.TCPClientInterface):
        pass

    install_reconnect_backoff(Client)
    connect = Client.connect
    assert connect is not TCPInterface.TCPClientInterface.connect
    install_reconnect_backoff(Client)
    assert Client.connect is connect


RELAY_SCRIPT = """
import json, socket, sys, time
from dataclasses import replace
from pathlib import Path
from RNS.Interfaces import TCPInterface
from signal_relay.bridge import RelayBridge
from signal_relay.config import Settings

root = Path(sys.argv[1])
lookups = []
real = socket.getaddrinfo
def resolve(host, *args, **kwargs):
    if host == "node.example":
        lookups.append(time.monotonic())
        host = "127.0.0.1"
    return real(host, *args, **kwargs)
socket.getaddrinfo = resolve
TCPInterface.TCPClientInterface.RECONNECT_WAIT = 0.05
settings = replace(
    Settings.from_environment(), mode="reticulum", storage_dir=root / "data", reticulum_config_dir=root / "reticulum"
)
RelayBridge(settings).start()
time.sleep(max(0, lookups[0] + 3 - time.monotonic()))
print("LOOKUPS", json.dumps(len(lookups)), flush=True)
import os
os._exit(0)
"""


def test_the_running_relay_backs_off_from_an_unreachable_node(tmp_path: Path) -> None:
    config = tmp_path / "reticulum"
    config.mkdir()
    (config / "config").write_text(
        "[reticulum]\nenable_transport = no\nshare_instance = no\n[logging]\nloglevel = 2\n"
        "[interfaces]\n[[Node]]\ntype = TCPClientInterface\nenabled = yes\n"
        f"target_host = node.example\ntarget_port = {_closed_port()}\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", RELAY_SCRIPT, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=60,
        env={name: value for name, value in os.environ.items() if not name.startswith("SIGNAL_RELAY_")},
    )
    line = next((line for line in result.stdout.splitlines() if line.startswith("LOOKUPS ")), None)
    assert line is not None, result.stdout + result.stderr
    # Every 0.05 s for 3 s is about 60 attempts; doubling the wait each time leaves 6 or 7.
    assert 2 <= json.loads(line.split(" ", 1)[1]) <= 10
