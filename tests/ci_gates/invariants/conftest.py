"""Use in-memory ports in the always-on gate."""

import socket

import pytest


@pytest.fixture(autouse=True)
def reject_network(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Pure invariants must use a fake port, not a socket connection.")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(socket.socket, "connect_ex", forbidden)
