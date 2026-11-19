"""Pollen app entry point for Codex voice and gestures on a Reachy Mini Wireless."""

from __future__ import annotations

import sys
import threading

from reachy_mini import ReachyMini, ReachyMiniApp


class ReachyCodex(ReachyMiniApp):
    """The app owns Codex's lifetime; the daemon keeps its camera available.

    The SDK's default LOCAL media backend leaves audio stopped until explicitly started.
    This app never starts it: Codex uses Pollen's shared ALSA capture/playback devices directly.
    ``no_media`` would release the daemon's camera as well, so it must not be requested here.
    """

    custom_app_url = None

    def run(self, reachy_mini: ReachyMini, stop_event: threading.Event) -> None:
        from .onboard import run_app

        # Pollen's app manager forwards stdout to the robot's journal.
        run_app(reachy_mini, stop_event, log=lambda line: print(line, flush=True))


def main() -> None:
    """Run on the robot through Pollen's app manager (or an explicit local invocation)."""
    if sys.platform != "linux":
        raise SystemExit("Reachy Codex runs on the robot. Start it in Reachy Mini Control.")
    app = ReachyCodex()
    if not app.daemon_on_localhost:
        raise SystemExit("Reachy Codex needs the robot's local daemon. Start Reachy Mini first.")
    try:
        app.wrapped_run()
    except KeyboardInterrupt:
        app.stop()


if __name__ == "__main__":
    main()
