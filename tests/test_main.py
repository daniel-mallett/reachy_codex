"""The Pollen entry point must not accidentally connect to a robot from a development Mac."""

import pytest

from reachy_codex import main


def test_mac_invocation_exits_before_app_construction(monkeypatch):
    monkeypatch.setattr(main.sys, "platform", "darwin")
    monkeypatch.setattr(main, "ReachyCodex", lambda: pytest.fail("constructed an app on a Mac"))
    with pytest.raises(SystemExit, match="runs on the robot"):
        main.main()


def test_no_local_daemon_exits_without_network_discovery(monkeypatch):
    class FakeApp:
        daemon_on_localhost = False

        def wrapped_run(self):
            pytest.fail("attempted a remote robot connection")

    monkeypatch.setattr(main.sys, "platform", "linux")
    monkeypatch.setattr(main, "ReachyCodex", FakeApp)
    with pytest.raises(SystemExit, match="local daemon"):
        main.main()
