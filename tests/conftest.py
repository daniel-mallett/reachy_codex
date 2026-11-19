"""No test may open a robot session, real media, or a network connection."""

import socket

import pytest
from reachy_mini import ReachyMini
from reachy_mini.media.media_manager import MediaManager
from reachy_mini.utils import discovery


def hardware_forbidden(*args, **kwargs):
    raise AssertionError("Tests must use fakes; real hardware/network access is forbidden.")


@pytest.fixture(autouse=True)
def never_touch_hardware(monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", hardware_forbidden)
    monkeypatch.setattr(socket, "create_connection", hardware_forbidden)
    monkeypatch.setattr(ReachyMini, "__init__", hardware_forbidden)
    monkeypatch.setattr(MediaManager, "__init__", hardware_forbidden)
    monkeypatch.setattr(discovery, "find_robots", hardware_forbidden)
