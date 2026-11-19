import json
from threading import Event

import numpy as np
import pytest

from reachy_codex import robot
from reachy_codex.catalog import MAX_HEAD_ROTATION_DEG, MAX_HEAD_TRANSLATION_M
from reachy_codex.motion import MotionController, load_move


@pytest.fixture(autouse=True)
def gestures_never_toggle_automatic_motion(monkeypatch):
    """Completion, cancellation and failures must all leave daemon liveliness alone."""
    posted = []
    monkeypatch.setattr(robot, "post", lambda url: posted.append(url) or {"status": "ok"})
    yield
    assert posted == []


def rotation_deg(head: np.ndarray) -> float:
    return float(np.rad2deg(np.arccos(np.clip((np.trace(head[:3, :3]) - 1) / 2, -1, 1))))


def test_latest_request_wins_and_cancels_the_active_gesture():
    controller = MotionController("test")
    assert controller.express("yes") == {"accepted": True, "recording": "yes1"}
    assert controller._next(0) == ("yes1", 0)
    assert controller._next(0) is None  # One gesture at a time.
    assert not controller._should_cancel(0)
    assert controller.express("happy")["recording"] == "cheerful1"
    assert controller._should_cancel(0)  # The newer request cancels the active one.
    assert controller.snapshot()["pending"] == "cheerful1"
    controller.active = None
    assert controller._next(0) == ("cheerful1", 1)
    controller.active = None
    assert controller.express("happy")["recording"] == "enthusiastic1"  # Intent variants rotate.
    controller.cancel()
    assert controller.snapshot()["pending"] is None
    assert controller._next(0) is None
    with pytest.raises(ValueError, match="Unknown expression"):
        controller.express("not-a-recording")


def test_failure_backoff_delays_the_next_gesture():
    controller = MotionController("test")
    controller.cooldown_until = 10
    controller.express("yes")
    assert controller._next(9) is None
    assert controller._next(10) == ("yes1", 0)


def test_events_preempt_each_other_coalesce_and_never_cut_contextual_motion():
    controller = MotionController("test")
    controller.express("oops")
    assert controller._next(0) == ("oops1", 0)
    assert controller.event("understanding2")["accepted"]  # Queues behind the context gesture…
    assert not controller._should_cancel(0)  # …without cutting it short.
    controller.active = None
    assert controller._next(0) == ("understanding2", 0)
    assert controller.event("understanding2") == {"accepted": False, "reason": "already_showing"}
    assert controller.event("come1")["accepted"]  # A newer event preempts an event gesture.
    assert controller._should_cancel(0)
    controller.active = None
    assert controller._next(0) == ("come1", 1)
    controller.express("concern")  # Context replaces a queued event and cancels an active one.
    assert controller._should_cancel(1)
    controller.cancel()
    assert controller.snapshot()["pending_source"] is None
    with pytest.raises(ValueError, match="exact recording"):
        controller.event("thinking")


@pytest.mark.parametrize("name", ["attentive", "yes", "surprised1", "rage1", "dance1", "no1"])
def test_scaled_recordings_remain_rigid_and_inside_hard_bounds(name):
    move = load_move(name)
    for frame in move["set_target_data"]:
        head = np.array(frame["head"])
        np.testing.assert_allclose(head[:3, :3].T @ head[:3, :3], np.eye(3), atol=1e-7)
        assert np.linalg.det(head[:3, :3]) == pytest.approx(1)
        assert rotation_deg(head) <= MAX_HEAD_ROTATION_DEG + 1e-6
        assert np.all(np.abs(head[:3, 3]) <= MAX_HEAD_TRANSLATION_M + 1e-9)
        assert np.all(np.abs(np.array(frame["antennas"])) <= 1.1)
        assert abs(frame["body_yaw"]) <= 0.45


@pytest.mark.parametrize("name", ["attentive", "yes"])
def test_reduced_amplitude_keeps_gestures_gentle(name):
    for frame in load_move(name, amplitude=0.35)["set_target_data"]:
        assert rotation_deg(np.array(frame["head"])) < 9


def test_playback_bound_and_argument_validation():
    full = load_move("boredom1")
    short = load_move("boredom1", max_duration=5)
    assert full["time"][-1] > 5 >= short["time"][-1]
    assert len(short["set_target_data"]) < len(full["set_target_data"])
    for amplitude, duration in ((0.05, 10), (1.5, 10), (0.5, 0.1), (0.5, 20)):
        with pytest.raises(ValueError, match="Invalid gesture"):
            load_move("yes", amplitude, duration)


@pytest.mark.parametrize("fail_motion", [False, True])
def test_worker_uploads_only_motion_and_reports_failures(fail_motion):
    commands, events = [], []
    finished = Event()

    def emit(event, **values):
        events.append(event)
        if event in ("motion_finished", "motion_error"):
            finished.set()

    class Socket:
        def __init__(self):
            self.upload_id = ""
            self.replies = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send(self, command):
            payload = json.loads(command)
            commands.append(payload)
            self.upload_id = payload["upload_id"]

        def recv(self, timeout):
            self.replies += 1
            return json.dumps(
                {
                    "type": "play_uploaded_move",
                    "upload_id": self.upload_id,
                    "started" if self.replies == 1 else "finished": True,
                }
            )

    def connector(*args, **kwargs):
        if fail_motion:
            raise ConnectionError("motion socket unavailable")
        return Socket()

    controller = MotionController("test", emit, connector)
    controller.start()
    try:
        assert controller.express("yes")["accepted"]
        assert finished.wait(3), "motion worker did not report a result"
    finally:
        controller.close()
    if fail_motion:
        assert "motion_error" in events
        assert controller.snapshot()["error"]
        assert not commands
    else:
        assert "motion_started" in events and "motion_finished" in events
        types = [c["type"] for c in commands]
        assert types[0] == "upload_move_start" and "play_uploaded_move" in types
        assert not any("audio" in t for t in types)
        assert controller.snapshot()["started"] == 1


def test_cancel_is_scoped_to_current_upload_and_never_stops_other_owners():
    commands = []
    controller = MotionController("test")

    class Socket:
        replies = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send(self, command):
            commands.append(json.loads(command))

        def recv(self, timeout):
            self.replies += 1
            if self.replies == 1:
                controller.cancel()
            return json.dumps(
                {
                    "type": "play_uploaded_move",
                    "upload_id": commands[-1]["upload_id"],
                    "started" if self.replies == 1 else "cancelled": True,
                }
            )

    controller.connector = lambda *args, **kwargs: Socket()
    controller._play("yes", controller.cancel_generation)
    cancellation = [c for c in commands if c["type"] == "cancel_move"]
    assert len(cancellation) == 1
    assert cancellation[0]["upload_id"] == commands[0]["upload_id"]
    assert "stop_move" not in [c["type"] for c in commands]
    assert controller.snapshot()["cancelled"] == 1
