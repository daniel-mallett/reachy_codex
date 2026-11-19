"""On-robot gesture choices and Codex following, with fakes only: no robot, no Codex server."""

import json
from threading import Event
from time import monotonic, sleep

import pytest

from reachy_codex import onboard
from reachy_codex.catalog import INTENTS


class FakeMotion:
    def __init__(self):
        self.events: list[str] = []
        self.sources: list[str] = []
        self.cancels = 0
        self.active: str | None = None

    def express(self, cue):
        self.events.append(cue)
        self.sources.append("context")
        return {"accepted": True, "recording": cue}

    def event(self, recording):
        self.events.append(recording)
        self.sources.append("event")
        return {"accepted": True, "recording": recording}

    def cancel(self):
        self.cancels += 1

    def snapshot(self):
        return {"active": self.active, "pending": None}


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def make(motion=None):
    motion = motion or FakeMotion()
    clock = Clock()
    return onboard.Expressions(motion, clock=clock, log=lambda line: None), motion, clock


def say(expressions, *deltas, role="assistant"):
    for delta in deltas:
        expressions.handle(
            "thread/realtime/transcript/delta", {"threadId": "t1", "role": role, "delta": delta}
        )


def status(*flags):
    return {"threadId": "t1", "status": {"type": "active", "activeFlags": list(flags)}}


def test_fixed_moments_each_play_their_recording():
    expressions, motion, _ = make()
    expressions.handle("thread/realtime/item/started", {"item": {"role": "user"}})
    expressions.handle("thread/realtime/itemAdded", {"item": {"type": "handoff_request"}})
    expressions.handle("item/started", {"item": {"type": "commandExecution"}})
    expressions.handle("thread/status/changed", status("waitingOnApproval"))
    expressions.handle("turn/completed", {"turn": {"status": "completed"}})
    assert motion.events == [
        onboard.LISTENING,
        onboard.ON_IT,
        onboard.WORKING,
        onboard.NEEDS_YOU,
        onboard.YOUR_TURN,
    ]


def test_reachy_tools_and_ordinary_items_do_not_react():
    expressions, motion, _ = make()
    expressions.handle("item/started", {"item": {"type": "mcpToolCall", "server": "reachy"}})
    expressions.handle("item/started", {"item": {"type": "agentMessage"}})
    expressions.handle("thread/realtime/item/started", {"item": {"role": "assistant"}})
    assert motion.events == []


def test_waiting_on_you_reacts_once_per_transition():
    expressions, motion, _ = make()
    idle = {"threadId": "t1", "status": {"type": "idle"}}
    for params in (status("waitingOnUserInput"), status("waitingOnUserInput"), idle, status()):
        expressions.handle("thread/status/changed", params)
    expressions.handle("thread/status/changed", status("waitingOnApproval"))
    assert motion.events == [onboard.NEEDS_YOU, onboard.NEEDS_YOU]


def test_failed_turn_and_interruption():
    expressions, motion, _ = make()
    expressions.handle("turn/completed", {"turn": {"status": "failed"}})
    expressions.handle("turn/completed", {"turn": {"status": "interrupted"}})
    assert motion.events == [onboard.FAILED]
    assert motion.cancels == 1


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("Sorry, that was my mistake.", "oops"),
        ("The tests are failing on main.", "concern"),
        ("All set, it works now.", "celebrate"),
        ("Thanks for waiting.", "grateful"),
        ("Hmm, let me check that.", "thinking"),
        ("Great idea.", "happy"),
        ("Got it.", "acknowledge"),
        ("The file has forty lines.", None),
    ],
)
def test_classify(text, intent):
    assert onboard.classify(text) == intent


def test_tone_fires_as_the_words_arrive_once_per_sentence():
    expressions, motion, _ = make()
    say(expressions, " Great,", " that")
    assert motion.events == [INTENTS["happy"][0]]
    assert motion.sources == ["context"]
    say(expressions, " looks", " great", " too.")
    assert motion.events == [INTENTS["happy"][0]]


def test_tone_never_interrupts_other_motion_and_is_rate_limited():
    motion = FakeMotion()
    motion.active = onboard.WORKING
    expressions, motion, clock = make(motion)
    say(expressions, " Great", " news.")
    assert motion.events == []
    motion.active = None
    say(expressions, " Great", " news.")
    say(expressions, " Awesome.")
    assert motion.events == [INTENTS["happy"][0]]
    clock.now += onboard.TONE_INTERVAL_SECONDS + 0.1
    say(expressions, " Awesome.")
    assert motion.events == [INTENTS["happy"][0], INTENTS["happy"][1]]


def test_plain_question_looks_curious():
    expressions, motion, _ = make()
    say(expressions, " What", " should", " we", " build?")
    assert motion.events == [INTENTS["curious"][0]]


def test_your_speech_never_drives_tone():
    expressions, motion, _ = make()
    say(expressions, "Great job!", role="user")
    assert motion.events == []


class FakeServer:
    """Answers like Codex's background server and records everything the follower sends."""

    def __init__(self, stop, notifications, voice_live=True):
        self.stop, self.sent, self.inbox = stop, [], list(notifications)
        self.voice_live = voice_live

    def send(self, message):
        message = json.loads(message)
        self.sent.append(message)
        replies = {
            "initialize": {},
            "thread/loaded/list": {"data": ["t1"]},
            "thread/resume": {"thread": {}},
        }
        method = message.get("method")
        if method in replies:
            self.inbox.insert(0, {"id": message["id"], "result": replies[method]})
        elif method == "thread/realtime/appendSpeech":
            reply = {"result": {}} if self.voice_live else {"error": {"message": "not active"}}
            self.inbox.insert(0, {"id": message["id"], **reply})

    def recv(self, timeout=None):
        if not self.inbox:
            self.stop.set()
            raise TimeoutError
        return json.dumps(self.inbox.pop(0))


def test_follow_subscribes_to_conversations_and_never_answers_approvals():
    stop = Event()
    server = FakeServer(
        stop,
        [
            {"id": 99, "method": "item/commandExecution/requestApproval", "params": {}},
            {"method": "turn/started", "params": {"threadId": "t1", "turn": {}}},
        ],
    )
    expressions, motion, _ = make()
    onboard.follow(server, expressions, stop, clock=lambda: 0.0)
    assert [message.get("method") for message in server.sent] == [
        "initialize",
        "initialized",
        "thread/loaded/list",
        "thread/resume",
    ]
    assert server.sent[0]["params"]["capabilities"] == {"experimentalApi": True}
    assert server.sent[3]["params"] == {"threadId": "t1", "excludeTurns": True}
    assert not any(message.get("id") == 99 for message in server.sent)
    assert motion.events == [onboard.ON_IT]


def test_find_server_socket_prefers_the_managed_server(tmp_path):
    managed = tmp_path / ".codex" / "app-server-control" / "app-server-control.sock"
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "daemon").write_text("")
    sockets = {managed, runtime / "daemon"}
    find = onboard.find_server_socket
    assert find(tmp_path, [runtime], is_socket=lambda path: path in sockets) == managed
    sockets.discard(managed)
    assert find(tmp_path, [runtime], is_socket=lambda path: path in sockets) == runtime / "daemon"
    sockets.clear()
    with pytest.raises(FileNotFoundError):
        find(tmp_path, [runtime], is_socket=lambda path: path in sockets)


@pytest.mark.parametrize("selected", ["mine", None])
def test_remote_follower_only_subscribes_and_reacts_to_its_selected_chat(selected):
    stop = Event()
    server = FakeServer(
        stop,
        [
            {"method": "turn/started", "params": {"threadId": "unrelated", "turn": {}}},
            {"method": "turn/started", "params": {"threadId": "mine", "turn": {}}},
        ],
    )
    expressions, motion, _ = make()
    onboard.follow(server, expressions, stop, clock=lambda: 0.0, selected_thread=lambda: selected)
    assert not any(m.get("method") == "thread/loaded/list" for m in server.sent)
    resumed = [m["params"]["threadId"] for m in server.sent if m.get("method") == "thread/resume"]
    assert resumed == (["mine"] if selected else [])
    assert motion.events == ([onboard.ON_IT] if selected else [])


def test_remote_disconnect_closes_voice_and_sanitizes_connection_error():
    stop = Event()
    events = []
    logs = []

    def connect():
        raise RuntimeError("secret-auth-header")

    def disconnect():
        events.append("close")
        stop.set()

    onboard.run(FakeMotion(), stop, connect=connect, disconnected=disconnect, log=logs.append)
    assert events == ["close"]
    assert "secret-auth-header" not in " ".join(logs)


def test_run_retries_when_codex_is_not_running():
    stop = Event()
    lines: list[str] = []

    def connect():
        stop.set()
        raise FileNotFoundError("Codex's background server is not running on this machine.")

    onboard.run(FakeMotion(), stop, connect=connect, log=lines.append)
    assert len(lines) == 1
    assert "retrying" in lines[0]


def test_announcer_holds_messages_until_voice_is_live():
    announcer = onboard.Announcer()
    announcer.announce("Task done.")
    assert announcer.due() == []
    announcer.observe("thread/realtime/transcript/delta", {"threadId": "t1", "delta": "hi"})
    assert announcer.due() == [("t1", "Task done.")]
    assert announcer.due() == []
    announcer.observe("thread/realtime/closed", {"threadId": "t1"})
    announcer.announce("Later.")
    assert announcer.due() == []


def test_follow_speaks_due_announcements_into_the_live_conversation():
    stop = Event()
    announcer = onboard.Announcer()
    announcer.announce(onboard.VOICE_GREETING)
    server = FakeServer(
        stop,
        [{"method": "thread/realtime/started", "params": {"threadId": "t1"}}, {"method": "noop"}],
    )
    expressions, _, _ = make()
    onboard.follow(server, expressions, stop, clock=lambda: 0.0, announcer=announcer)
    speech = [m for m in server.sent if m.get("method") == "thread/realtime/appendSpeech"]
    assert [m["params"] for m in speech] == [{"threadId": "t1", "text": onboard.VOICE_GREETING}]


def test_announcer_ignores_previous_conversation_and_closed_session_events():
    announcer = onboard.Announcer()
    announcer.reset("new", active=True)
    announcer.observe("thread/realtime/started", {"threadId": "old"})
    assert announcer.voice_thread is None
    announcer.observe("thread/realtime/started", {"threadId": "new"})
    announcer.observe("thread/realtime/closed", {"threadId": "old"})
    assert announcer.voice_thread == "new"
    announcer.voice_closed()
    announcer.observe("thread/realtime/transcript/delta", {"threadId": "new", "delta": "late"})
    assert announcer.voice_thread is None


@pytest.mark.parametrize("success", [False, True])
def test_follow_discards_speech_reply_from_before_conversation_switch(success):
    stop, announcer = Event(), onboard.Announcer()
    announcer.announce("Old greeting")
    announcer.voice_live("t1")

    class SwitchingServer(FakeServer):
        def send(self, message):
            super().send(message)
            if json.loads(message).get("method") == "thread/realtime/appendSpeech":
                announcer.reset("t2", active=True)
                announcer.announce("New greeting")

    server = SwitchingServer(stop, [], voice_live=success)
    expressions, _, _ = make()
    onboard.follow(server, expressions, stop, clock=lambda: 0.0, announcer=announcer)
    assert announcer.voice_thread is None
    assert list(announcer.queue) == ["New greeting"]


def test_follow_never_probes_an_old_conversation_after_switching():
    stop = Event()
    voice, _, _ = keeper(listening=True)
    voice.announcer.reset("t2", active=True)
    voice.expect_voice()
    voice.announcer.announce(onboard.VOICE_GREETING)
    server = FakeServer(stop, [])  # Only t1 is loaded in this snapshot.
    expressions, _, _ = make()
    onboard.follow(
        server, expressions, stop, clock=lambda: 0.0, announcer=voice.announcer, keeper=voice
    )
    assert not any(m.get("method") == "thread/realtime/appendSpeech" for m in server.sent)
    assert voice.announcer.pending()


class FakeVoiceHost:
    def __init__(self, listening=False, ready=True):
        self.requests: list[str] = []
        self.listening, self.ready = listening, ready

    def open_voice(self):
        if not self.ready:
            return False
        self.requests.append("start")
        return True

    def close_voice(self):
        self.requests.append("stop")

    def voice_running(self):
        return self.listening


def keeper(announcer=None, listening=False):
    clock = Clock()
    announcer = announcer or onboard.Announcer()
    host = FakeVoiceHost(listening)
    voice = onboard.VoiceKeeper(
        announcer,
        host.close_voice,
        host.voice_running,
        clock=clock,
        log=lambda line: None,
    )
    return voice, host, clock


def test_keeper_never_opens_voice_even_with_pending_speech():
    voice, host, clock = keeper()
    voice.announcer.announce("Task ready.")
    for _ in range(3):
        voice.tick()
        clock.now += onboard.VOICE_START_SECONDS + 1
    assert host.requests == []
    assert voice.announcer.voice_thread is None


def test_keeper_closes_idle_voice_but_not_while_the_agent_works():
    voice, host, clock = keeper(listening=True)
    voice.announcer.voice_live("t1")
    voice.observe("turn/started", {"threadId": "t1"})
    clock.now += onboard.VOICE_IDLE_SECONDS + 1
    voice.tick()
    assert host.requests == []
    voice.observe("turn/completed", {"threadId": "t1"})
    clock.now += onboard.VOICE_IDLE_SECONDS + 1
    voice.tick()
    assert host.requests == ["stop"]
    assert voice.announcer.voice_thread is None


def test_keeper_withdraws_greeting_when_a_tap_failed_to_open_voice():
    voice, host, clock = keeper()
    voice.expect_voice()
    voice.announcer.announce(onboard.VOICE_GREETING)
    clock.now += onboard.VOICE_START_SECONDS + 1
    voice.tick()
    assert not voice.waiting_for_voice()
    assert not voice.announcer.pending()
    assert host.requests == ["stop"]
    voice.tick()
    assert host.requests == ["stop"]


def test_follow_finds_voice_requested_by_a_tap_without_opening_it_again():
    stop = Event()
    voice, host, _ = keeper(listening=True)
    voice.expect_voice()
    voice.announcer.announce(onboard.VOICE_GREETING)
    server = FakeServer(stop, [{"method": "noop"}])
    expressions, _, _ = make()
    onboard.follow(
        server, expressions, stop, clock=lambda: 0.0, announcer=voice.announcer, keeper=voice
    )
    assert host.requests == []
    speech = [m for m in server.sent if m.get("method") == "thread/realtime/appendSpeech"]
    assert [m["params"]["text"] for m in speech] == [onboard.VOICE_GREETING]
    assert voice.announcer.voice_thread == "t1"
    assert not voice.announcer.pending()


def test_follow_keeps_the_greeting_when_requested_voice_is_not_live_yet():
    stop = Event()
    voice, host, _ = keeper()
    voice.expect_voice()
    voice.announcer.announce(onboard.VOICE_GREETING)
    server = FakeServer(stop, [{"method": "noop"}], voice_live=False)
    expressions, _, _ = make()
    onboard.follow(
        server, expressions, stop, clock=lambda: 0.0, announcer=voice.announcer, keeper=voice
    )
    assert host.requests == []
    assert voice.announcer.voice_thread is None
    assert voice.announcer.pending()


class SwitchingVoiceHost(FakeVoiceHost):
    def __init__(self, listening=False, result="new"):
        super().__init__(listening=listening)
        self.conversation_thread = "old"
        self.result, self.cancelled = result, False
        self.entered, self.release = Event(), Event()

    def new_conversation(self, connect):
        self.entered.set()
        assert self.release.wait(2)
        if self.cancelled:
            return None
        if self.result is not None:
            self.conversation_thread = self.result
        return self.result

    def close_voice(self):
        super().close_voice()
        self.cancelled, self.listening = True, False


def conversation_control(listening=False, result="new"):
    terminal = SwitchingVoiceHost(listening=listening, result=result)
    announcer = onboard.Announcer()
    announcer.reset("old", active=listening)
    if listening:
        announcer.voice_live("old")
    clock, stop, chimes = Clock(), Event(), []
    voice = onboard.VoiceKeeper(
        announcer,
        terminal.close_voice,
        terminal.voice_running,
        clock=clock,
        log=lambda line: None,
    )
    control = onboard.ConversationControl(
        terminal,
        voice,
        announcer,
        chimes.append,
        stop,
        connect=lambda: pytest.fail("Fake host must not connect to a real server"),
        log=lambda line: None,
    )
    return control, terminal, voice, chimes, stop


@pytest.mark.parametrize("listening", [False, True])
def test_conversation_switch_preserves_voice_and_confirms_after_completion(listening):
    control, terminal, voice, chimes, _ = conversation_control(listening)
    assert control.request()
    assert terminal.entered.wait(1)
    assert voice.switching
    assert not control.request()
    assert chimes == []
    assert not voice.announcer.active
    voice.last_activity = -1000
    voice.tick()  # An idle timeout must not interrupt a requested switch.
    assert terminal.requests == []
    terminal.release.set()
    control.join()
    assert not voice.switching
    assert terminal.listening is listening
    assert voice.announcer.expected_thread == "new"
    assert chimes == ["new"]
    expected = [("new", onboard.VOICE_GREETING)] if listening else []
    assert voice.announcer.due() == expected
    assert terminal.requests == []


def test_failed_conversation_switch_restores_old_thread_without_greeting():
    control, terminal, voice, chimes, _ = conversation_control(True, result=None)
    assert control.request()
    assert terminal.entered.wait(1)
    terminal.release.set()
    control.join()
    assert voice.announcer.expected_thread == "old"
    assert voice.announcer.voice_thread == "old"
    assert not voice.announcer.pending()
    assert chimes == ["error"]


def test_conversation_switch_rejects_pending_voice_start_without_resetting_it():
    control, terminal, voice, chimes, _ = conversation_control()
    voice.announcer.reset("old", active=True)
    voice.expect_voice()
    voice.announcer.announce(onboard.VOICE_GREETING)
    generation, requested_at = voice.announcer.generation, voice.start_requested_at
    assert not control.request()
    assert voice.start_requested_at == requested_at
    assert voice.announcer.generation == generation
    assert voice.announcer.expected_thread == "old"
    assert list(voice.announcer.queue) == [onboard.VOICE_GREETING]
    assert not control.pending
    assert not voice.switching
    assert not terminal.entered.is_set()
    assert chimes == []


@pytest.mark.parametrize("known_binding", ["expected", "observed"])
def test_failed_switch_preserves_busy_turn_and_previous_voice_binding(known_binding):
    control, terminal, voice, chimes, _ = conversation_control(True, result=None)
    terminal.conversation_thread = None
    if known_binding == "observed":
        voice.announcer.expected_thread = None
    voice.observe("turn/started", {"threadId": "old"})
    assert control.request()
    assert terminal.entered.wait(1)
    terminal.release.set()
    control.join()
    assert voice.busy == {"old"}
    assert voice.announcer.expected_thread == "old"
    assert voice.announcer.voice_thread == "old"
    assert terminal.listening
    voice.last_activity = -1000
    voice.tick()
    assert terminal.requests == []
    assert chimes == ["error"]


def test_left_tap_cancels_a_switch_even_while_voice_is_temporarily_closed():
    control, terminal, voice, chimes, _ = conversation_control(True)
    toggle = onboard.AntennaToggle(
        lambda: None,
        terminal,
        voice,
        voice.announcer,
        terminal.voice_running,
        log=lambda line: None,
    )
    assert control.request()
    assert terminal.entered.wait(1)
    terminal.listening = False
    assert toggle.toggle() == "stop"
    assert terminal.requests == ["stop"]
    terminal.release.set()
    control.join()
    assert not voice.switching
    assert not terminal.listening
    assert not voice.announcer.active
    assert not voice.announcer.pending()
    assert chimes == []


def test_left_tap_invalidates_switch_feedback_before_waiting_for_voice_close():
    control, terminal, voice, chimes, _ = conversation_control(True)
    close = terminal.close_voice

    def close_and_finish_switch():
        close()
        terminal.release.set()
        control.join()

    terminal.close_voice = close_and_finish_switch
    toggle = onboard.AntennaToggle(
        lambda: None,
        terminal,
        voice,
        voice.announcer,
        terminal.voice_running,
        log=lambda line: None,
    )
    assert control.request()
    assert terminal.entered.wait(1)
    assert toggle.toggle() == "stop"
    assert chimes == []
    assert not voice.announcer.active


def test_shutdown_suppresses_conversation_feedback_and_new_requests():
    control, terminal, voice, chimes, stop = conversation_control(True)
    assert control.request()
    assert terminal.entered.wait(1)
    stop.set()
    terminal.close_voice()
    terminal.release.set()
    control.join()
    assert not voice.announcer.active
    assert not voice.announcer.pending()
    assert chimes == []
    assert not control.request()


@pytest.mark.parametrize("cancel", [False, True])
def test_switch_confirmation_finishes_before_greeting_and_close_can_cancel_it(cancel):
    control, terminal, voice, _, _ = conversation_control(True)
    entered, release = Event(), Event()

    def confirm(name):
        assert name == "new"
        entered.set()
        assert release.wait(2)

    control.chime = confirm
    assert control.request()
    terminal.release.set()
    assert entered.wait(1)
    assert voice.switching
    assert not voice.announcer.pending()
    if cancel:
        toggle = onboard.AntennaToggle(
            lambda: None,
            terminal,
            voice,
            voice.announcer,
            terminal.voice_running,
            log=lambda line: None,
        )
        assert toggle.toggle() == "stop"
    release.set()
    control.join()
    assert not voice.switching
    assert voice.announcer.due() == ([] if cancel else [("new", onboard.VOICE_GREETING)])
    assert voice.announcer.pending() is False


REST, PUSHED, RIGHT_PUSHED = (-0.17, 0.17), (-0.17, 0.5), (-0.5, 0.17)


def test_antenna_press_fires_once_per_push_and_rearms_on_release():
    touch = onboard.AntennaPress(clock=Clock())
    assert touch.update(REST, REST) is None
    assert touch.update((-0.17, 0.37), REST) is None
    assert touch.update(PUSHED, REST) == "left"
    assert touch.update((-0.17, 0.57), REST) is None
    assert touch.update((-0.17, 0.22), REST) is None
    assert touch.update(PUSHED, REST) == "left"
    assert touch.update(REST, REST) is None
    assert touch.update(RIGHT_PUSHED, REST) == "right"


def test_antenna_press_uses_the_commanded_pose_after_motion_settles():
    clock = Clock()
    touch = onboard.AntennaPress(clock=clock)
    target = (-1.0, 1.0)
    assert not touch.update(REST, REST)
    assert not touch.update(REST, target)
    clock.now += onboard.ANTENNA_SETTLE_SECONDS / 2
    assert not touch.update(target, target)
    clock.now += onboard.ANTENNA_SETTLE_SECONDS
    assert not touch.update(target, target)
    assert touch.update((-1.3, 1.0), target) == "right"


def test_antenna_cannot_arm_while_already_held_away_from_target():
    touch = onboard.AntennaPress(clock=Clock())
    assert not touch.update(PUSHED, REST)
    assert not touch.update(PUSHED, REST)
    assert not touch.update(REST, REST)
    assert touch.update(PUSHED, REST) == "left"


class FakeAntennas:
    def __init__(self, readings):
        self.readings = list(readings)

    def __call__(self):
        return self.readings.pop(0)


def antenna_toggle(readings, host=None, on_new_conversation=None):
    announcer, clock = onboard.Announcer(), Clock()
    host = host or FakeVoiceHost()
    voice = onboard.VoiceKeeper(
        announcer, host.close_voice, host.voice_running, clock=clock, log=lambda line: None
    )
    toggle = onboard.AntennaToggle(
        FakeAntennas(readings),
        host,
        voice,
        announcer,
        host.voice_running,
        clock=clock,
        log=lambda line: None,
        on_new_conversation=on_new_conversation,
    )
    return toggle, host, clock


def test_antenna_press_opens_voice_then_a_second_press_closes_it():
    toggle, host, clock = antenna_toggle([(REST, REST), (PUSHED, REST)] * 2)
    assert [toggle.poll() for _ in range(2)] == [None, "start"]
    assert host.requests == ["start"]
    host.listening = True
    clock.now += onboard.ANTENNA_COOLDOWN_SECONDS + 1
    assert [toggle.poll() for _ in range(2)] == [None, "stop"]
    assert host.requests == ["start", "stop"]


def test_second_tap_cancels_voice_that_is_still_opening():
    toggle, host, clock = antenna_toggle([(REST, REST), (PUSHED, REST)] * 2)
    assert [toggle.poll() for _ in range(2)] == [None, "start"]
    assert not host.listening
    clock.now += onboard.ANTENNA_COOLDOWN_SECONDS + 1
    assert [toggle.poll() for _ in range(2)] == [None, "stop"]
    assert host.requests == ["start", "stop"]
    assert not toggle.keeper.waiting_for_voice()
    assert not toggle.announcer.pending()


def test_antenna_presses_during_the_cooldown_are_ignored():
    readings = [(REST, REST), (PUSHED, REST), (REST, REST), (PUSHED, REST)]
    toggle, host, _ = antenna_toggle(readings)
    assert [toggle.poll() for _ in range(4)] == [None, "start", None, None]
    assert host.requests == ["start"]


def test_antennas_moved_by_a_gesture_are_not_a_press():
    toggle, host, _ = antenna_toggle([(REST, REST), (PUSHED, PUSHED), (REST, PUSHED)])
    assert [toggle.poll() for _ in range(3)] == [None, None, None]
    assert host.requests == []


def test_antenna_press_while_codex_is_starting_queues_no_greeting():
    toggle, host, _ = antenna_toggle([(REST, REST), (PUSHED, REST)], FakeVoiceHost(ready=False))
    assert [toggle.poll() for _ in range(2)] == [None, None]
    assert host.requests == []
    assert not toggle.announcer.pending()
    assert not toggle.keeper.waiting_for_voice()


def test_missing_antenna_reading_requires_release_before_another_press():
    toggle, host, _ = antenna_toggle([(REST, REST), None, (PUSHED, REST)])
    assert [toggle.poll() for _ in range(3)] == [None, None, None]
    assert host.requests == []


@pytest.mark.parametrize("listening", [False, True])
def test_right_single_tap_requests_new_conversation_without_toggling_voice(listening):
    requests = []
    host = FakeVoiceHost(listening=listening)
    toggle, _, _ = antenna_toggle(
        [(REST, REST), (RIGHT_PUSHED, REST)],
        host,
        on_new_conversation=lambda: requests.append(host.listening) or True,
    )
    assert [toggle.poll() for _ in range(2)] == [None, "new"]
    assert requests == [listening]
    assert host.requests == []
    assert host.listening is listening


def test_right_hold_requests_only_one_conversation_even_after_cooldown():
    requests = []
    toggle, host, clock = antenna_toggle(
        [(REST, REST), (RIGHT_PUSHED, REST), (RIGHT_PUSHED, REST)],
        on_new_conversation=lambda: requests.append("new") or True,
    )
    assert [toggle.poll() for _ in range(2)] == [None, "new"]
    clock.now += onboard.ANTENNA_COOLDOWN_SECONDS + 1
    assert toggle.poll() is None
    assert requests == ["new"]
    assert host.requests == []


@pytest.mark.parametrize("interruption", ["missing", "motion", "both"])
def test_right_tap_after_interruption_requires_release(interruption):
    requests = []
    middle = {
        "missing": None,
        "motion": ((-0.3, 0.3), (-0.3, 0.3)),
        "both": ((-0.5, 0.5), REST),
    }[interruption]
    toggle, host, _ = antenna_toggle(
        [(REST, REST), middle, (RIGHT_PUSHED, REST)],
        on_new_conversation=lambda: requests.append("new") or True,
    )
    assert [toggle.poll() for _ in range(3)] == [None, None, None]
    assert requests == host.requests == []


def test_simultaneous_antenna_push_does_nothing_and_requires_release():
    toggle, host, _ = antenna_toggle(
        [(REST, REST), ((-0.5, 0.5), REST), (PUSHED, REST), (REST, REST), (PUSHED, REST)]
    )
    assert [toggle.poll() for _ in range(5)] == [None, None, None, None, "start"]
    assert host.requests == ["start"]


def test_failed_new_conversation_does_not_toggle_voice_or_report_success():
    requests = []
    toggle, host, _ = antenna_toggle(
        [(REST, REST), (RIGHT_PUSHED, REST)],
        on_new_conversation=lambda: requests.append("new") or False,
    )
    assert [toggle.poll() for _ in range(2)] == [None, None]
    assert requests == ["new"]
    assert host.requests == []


def test_right_tap_cooldown_prevents_repeated_new_conversations():
    requests = []
    toggle, host, clock = antenna_toggle(
        [(REST, REST), (RIGHT_PUSHED, REST)] * 3,
        on_new_conversation=lambda: requests.append("new") or True,
    )
    assert [toggle.poll() for _ in range(2)] == [None, "new"]
    clock.now += 0.3
    assert [toggle.poll() for _ in range(2)] == [None, None]
    clock.now += onboard.ANTENNA_COOLDOWN_SECONDS
    assert [toggle.poll() for _ in range(2)] == [None, "new"]
    assert requests == ["new", "new"]
    assert host.requests == []


def test_new_conversation_cooldown_does_not_delay_left_voice_shutoff():
    toggle, host, clock = antenna_toggle(
        [(REST, REST), (RIGHT_PUSHED, REST), (REST, REST), (PUSHED, REST)],
        FakeVoiceHost(listening=True),
        on_new_conversation=lambda: True,
    )
    assert [toggle.poll() for _ in range(2)] == [None, "new"]
    clock.now += 0.1
    assert [toggle.poll() for _ in range(2)] == [None, "stop"]
    assert host.requests == ["stop"]


def test_opening_voice_by_antenna_queues_a_greeting_and_closing_withdraws_it():
    toggle, host, clock = antenna_toggle([(REST, REST), (PUSHED, REST)] * 2)
    assert [toggle.poll() for _ in range(2)] == [None, "start"]
    assert list(toggle.announcer.queue) == [onboard.VOICE_GREETING]
    assert toggle.keeper.waiting_for_voice()
    host.listening = True
    clock.now += onboard.ANTENNA_COOLDOWN_SECONDS + 1
    assert [toggle.poll() for _ in range(2)] == [None, "stop"]
    assert list(toggle.announcer.queue) == []
    assert not toggle.keeper.waiting_for_voice()


def test_read_antennas_reads_present_and_commanded_positions():
    paths = []

    def fetch(path):
        paths.append(path)
        return {"antennas_position": [0, 0.2], "target_antennas_position": [-0.1, 0.1]}

    assert onboard.read_antennas(fetch) == ((0.0, 0.2), (-0.1, 0.1))
    assert paths == [onboard.ANTENNA_STATE]


@pytest.mark.parametrize("state", [{}, {"antennas_position": [0]}, {"antennas_position": [0, 0]}])
def test_read_antennas_rejects_incomplete_telemetry(state):
    assert onboard.read_antennas(lambda path: state) is None


class FakeMini:
    def __init__(self):
        self.poses: list[dict] = []

    def goto_target(self, **kwargs):
        self.poses.append(kwargs)


class FakePlayback(onboard.SdkMotion):
    """Exercises the real motion queue with a cancellable fake upload/play operation."""

    def __init__(self, mini):
        super().__init__(mini, log=lambda line: None)
        self.played: list[str] = []
        self.cancelled_playbacks = 0
        self.release = Event()

    def _play(self, name, generation):
        self.played.append(name)
        while not self.release.wait(0.01):
            if self._should_cancel(generation):
                self.cancelled_playbacks += 1
                return
        self.release.clear()


def wait_until(condition, timeout=2.0):
    deadline = monotonic() + timeout
    while not condition() and monotonic() < deadline:
        sleep(0.01)
    assert condition()


def test_onboard_motion_uses_the_owned_upload_queue_and_newest_event_wins():
    motion = FakePlayback(FakeMini())
    motion.start()
    try:
        assert motion.event("attentive1")["accepted"]
        wait_until(lambda: motion.played == ["attentive1"])
        assert motion.event("attentive1") == {"accepted": False, "reason": "already_showing"}
        motion.event("success2")
        wait_until(lambda: motion.played == ["attentive1", "success2"])
        assert motion.cancelled_playbacks == 1
        motion.release.set()
        wait_until(lambda: motion.snapshot()["active"] is None)
    finally:
        motion.close()


def test_spoken_tone_finishes_before_a_new_tool_event_plays():
    motion = FakePlayback(FakeMini())
    expressions, _, _ = make(motion)
    motion.start()
    try:
        say(expressions, "Great news.")
        wait_until(lambda: motion.played == [INTENTS["happy"][0]])
        assert motion.snapshot()["active_source"] == "context"
        expressions.handle("item/started", {"item": {"type": "commandExecution"}})
        assert motion.snapshot()["pending"] == onboard.WORKING
        motion.release.set()
        wait_until(lambda: motion.played == [INTENTS["happy"][0], onboard.WORKING])
        assert motion.cancelled_playbacks == 0
    finally:
        motion.close()


def test_onboard_motion_returns_to_the_latest_listening_pose_after_a_gesture():
    mini = FakeMini()
    motion = FakePlayback(mini)
    motion.start()
    try:
        motion.rest(onboard.RESTING_POSE)
        wait_until(lambda: len(mini.poses) == 1)
        motion.event("attentive1")
        wait_until(lambda: len(motion.played) == 1)
        motion.rest(onboard.LISTENING_POSE)
        motion.release.set()
        wait_until(lambda: len(mini.poses) == 2)
        assert mini.poses[-1]["antennas"] == list(onboard.LISTENING_POSE.antennas)
        assert mini.poses[-1]["duration"] == onboard.POSE_SECONDS
    finally:
        motion.close()


def test_onboard_motion_restores_the_same_pose_after_a_gesture():
    mini = FakeMini()
    motion = FakePlayback(mini)
    motion.start()
    try:
        motion.rest(onboard.LISTENING_POSE)
        wait_until(lambda: len(mini.poses) == 1)
        motion.event("attentive1")
        wait_until(lambda: len(motion.played) == 1)
        motion.release.set()
        wait_until(lambda: len(mini.poses) == 2)
        assert mini.poses[-1]["antennas"] == list(onboard.LISTENING_POSE.antennas)
    finally:
        motion.close()


class FakePosture:
    def __init__(self):
        self.poses = []

    def rest(self, pose):
        self.poses.append(pose)


def test_presence_only_announces_actual_microphone_transitions():
    posture, chimes, lines = FakePosture(), [], []
    presence = onboard.Presence(posture, chimes.append, log=lines.append)
    for listening in (False, False, True, True, False, False):
        presence.update(listening)
    assert posture.poses == [onboard.RESTING_POSE, onboard.LISTENING_POSE, onboard.RESTING_POSE]
    assert chimes == ["open", "close"]
    assert len(lines) == 3
    assert lines[0].startswith("Voice OFF:")
    assert lines[1].startswith("Voice ON:")
    assert lines[2].startswith("Voice OFF:")


def test_presence_chimes_immediately_if_microphone_is_already_open():
    posture, chimes = FakePosture(), []
    onboard.Presence(posture, chimes.append, log=lambda line: None).update(True)
    assert posture.poses == [onboard.LISTENING_POSE]
    assert chimes == ["open"]


def test_presence_tracks_switch_microphone_state_without_restart_chimes():
    posture, chimes = FakePosture(), []
    presence = onboard.Presence(posture, chimes.append, log=lambda line: None)
    presence.update(True)
    presence.update(False, switching=True)
    presence.update(True, switching=True)
    presence.update(True)
    assert posture.poses == [onboard.LISTENING_POSE, onboard.RESTING_POSE, onboard.LISTENING_POSE]
    assert chimes == ["open"]


def test_presence_confirms_explicit_close_after_switch_suppression_ends():
    posture, chimes = FakePosture(), []
    presence = onboard.Presence(posture, chimes.append, log=lambda line: None)
    presence.update(True)
    presence.update(False, switching=True)
    assert chimes == ["open"]
    presence.update(False)
    presence.update(False)
    assert chimes == ["open", "close"]


def test_chimes_finish_serially_on_shared_playback_device():
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    entered, release, second_ready = Event(), Event(), Event()
    events = []

    def play(command, **kwargs):
        cue = "new" if kwargs["input"] == onboard.chime_samples(onboard.CHIMES["new"]) else "close"
        assert command[:4] == ["aplay", "-q", "-D", onboard.SPEAKER]
        events.append("start:" + cue)
        if cue == "new":
            entered.set()
            assert release.wait(2)
        events.append("finish:" + cue)
        return SimpleNamespace(returncode=0)

    chime = onboard.Chime(run=play)

    def close():
        second_ready.set()
        chime.play("close")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(chime.play, "new")
        assert entered.wait(1)
        second = pool.submit(close)
        assert second_ready.wait(1)
        release.set()
        first.result()
        second.result()
    assert events == ["start:new", "finish:new", "start:close", "finish:close"]


def robot_watch():
    daemon = {
        "state": "running",
        "backend_status": {"ready": True, "motor_control_mode": "enabled"},
    }
    app = {"info": {"name": onboard.APP_NAME}, "state": "running"}
    replies = {"/daemon/status": daemon, "/apps/current-app-status": app}
    return onboard.RobotWatch(replies.__getitem__), daemon, app


def test_robot_watch_allows_only_its_awake_running_app():
    watch, _, _ = robot_watch()
    assert watch.check() is None
    assert watch.can_move()


@pytest.mark.parametrize("state", ["stopping", "stopped", "error", None])
def test_robot_watch_stops_on_daemon_shutdown(state):
    watch, daemon, _ = robot_watch()
    daemon["state"] = state
    assert watch.check() is not None
    assert not watch.can_move()


def test_robot_watch_stops_after_confirmed_sleep():
    watch, daemon, _ = robot_watch()
    daemon["backend_status"]["motor_control_mode"] = "disabled"
    assert not watch.can_move()
    assert watch.check() is None
    assert watch.check() == "Reachy went to sleep"


def test_robot_watch_recovers_from_one_missing_reading_but_stops_on_repeated_failure():
    watch, _, _ = robot_watch()
    original = watch.fetch

    def unavailable(path):
        raise OSError("daemon unavailable")

    watch.fetch = unavailable
    assert watch.check() is None
    watch.fetch = original
    assert watch.check() is None
    watch.fetch = unavailable
    assert watch.check() is None
    assert watch.check() == "Reachy's daemon stopped answering"
    assert not watch.can_move()


def test_robot_watch_does_not_move_after_another_app_takes_over():
    watch, _, app = robot_watch()
    app["info"]["name"] = "other_app"
    assert watch.check() == "Another app took over Reachy"
    assert not watch.can_move()


def test_robot_watch_stops_when_the_app_is_stopping():
    watch, _, app = robot_watch()
    app["state"] = "stopping"
    assert watch.check() == "Reachy's app is stopping"


def test_voice_session_start_errors_and_close_are_logged():
    lines: list[str] = []
    expressions = onboard.Expressions(FakeMotion(), clock=Clock(), log=lines.append)
    expressions.handle("thread/realtime/started", {"threadId": "t1"})
    expressions.handle("thread/realtime/error", {"threadId": "t1", "message": "mic busy"})
    expressions.handle("thread/realtime/closed", {"threadId": "t1", "reason": "requested"})
    assert lines == [
        "voice session started",
        "voice session error: mic busy",
        "voice session closed: requested",
    ]


class ImmediateStop(Event):
    """The supervisor's polling waits are instantaneous in orchestration tests."""

    def wait(self, timeout=None):
        return self.is_set()


@pytest.fixture
def app_runtime(monkeypatch):
    from reachy_codex import remote, robot, voicehost

    monkeypatch.setattr(remote, "load_remote", lambda: None)

    calls = []
    stop = ImmediateStop()
    config = {
        "allowed": True,
        "reason": "Reachy went to sleep",
        "startup_failure": None,
        "shutdown_failure": None,
        "survivors": [],
        "loop_failure": False,
        "lose_ownership": False,
    }

    class Terminal:
        def __init__(self, log):
            pass

        def start(self):
            calls.append("terminal.start")
            if config["startup_failure"] == "terminal":
                raise RuntimeError("terminal startup failed")

        def keep_alive(self):
            calls.append("terminal.keep_alive")
            if config["loop_failure"]:
                raise RuntimeError("supervisor failed")

        def open_voice(self):
            pytest.fail("The app must never open the microphone without an antenna tap")

        def close_voice(self):
            calls.append("voice.close")

        def voice_running(self):
            return False

    class Motion(FakeMotion):
        def __init__(self, mini, log):
            super().__init__()

        def start(self):
            calls.append("motion.start")
            if config["startup_failure"] == "motion":
                raise RuntimeError("motion startup failed")

        def close(self):
            calls.append("motion.close")

        def rest(self, pose):
            calls.append("motion.rest")

    class Watch:
        def __init__(self, fetch):
            pass

        def startup_mode(self, stop):
            if stop.is_set() or not config["allowed"]:
                raise RuntimeError("Reachy must be ready and running this app.")
            return "enabled"

        def prepare_start(self, mini, stop):
            self.startup_mode(stop)
            calls.append("watch.prepare_start")

        def can_move(self):
            return config["allowed"]

        def check(self):
            if config["lose_ownership"]:
                config["allowed"] = False
            return None if config["loop_failure"] else config["reason"]

    class Worker:
        def __init__(self, target, args=(), kwargs=None, name="", daemon=True):
            self.name = name
            self.ident = None

        def start(self):
            if config["startup_failure"] == "worker" and self.name == "reachy-antennas":
                raise RuntimeError("worker startup failed")
            self.ident = 1
            calls.append("start:" + self.name)

        def join(self, timeout):
            assert stop.is_set()
            assert "terminal.shutdown" in calls
            calls.append("join:" + self.name)

    class Mini(FakeMini):
        def goto_target(self, **kwargs):
            super().goto_target(**kwargs)
            calls.append("mini.sleep")

    class Chime:
        def __init__(self, log):
            pass

        def __call__(self, name):
            calls.append("chime:" + name)

        play = __call__

    def shutdown(terminal, log):
        assert stop.is_set()
        calls.append("terminal.shutdown")
        if config["shutdown_failure"]:
            raise RuntimeError("Codex did not stop")
        return config["survivors"]

    monkeypatch.setattr(voicehost, "CodexTerminal", Terminal)
    monkeypatch.setattr(voicehost, "shutdown", shutdown)
    monkeypatch.setattr(onboard, "SdkMotion", Motion)
    monkeypatch.setattr(onboard, "RobotWatch", Watch)
    monkeypatch.setattr(onboard, "Thread", Worker)
    monkeypatch.setattr(onboard, "Chime", Chime)

    def disable_liveliness(address):
        calls.append("disable.motion")
        if config["startup_failure"] == "liveliness":
            raise RuntimeError("liveliness startup failed")

    monkeypatch.setattr(robot, "disable_liveliness", disable_liveliness)
    return calls, stop, config, Mini()


def test_app_stops_codex_before_workers_motion_and_sleep(app_runtime):
    calls, stop, _, mini = app_runtime
    onboard.run_app(mini, stop, log=lambda line: None)
    assert calls.index("watch.prepare_start") < calls.index("terminal.start")
    assert calls.index("terminal.start") < calls.index("motion.start")
    assert calls.count("watch.prepare_start") == 1
    assert calls.index("terminal.shutdown") < calls.index("join:reachy-antennas")
    assert calls.index("terminal.shutdown") < calls.index("motion.close")
    assert calls.index("motion.close") < calls.index("mini.sleep")
    assert calls.count("disable.motion") == 2
    assert {call for call in calls if call.startswith("start:")} == {
        "start:reachy-antennas",
        "start:reachy-events",
    }
    assert stop.is_set()


def test_app_already_stopped_does_not_start_anything(app_runtime):
    calls, stop, _, mini = app_runtime
    stop.set()
    onboard.run_app(mini, stop, log=lambda line: None)
    assert calls == []


def test_app_requires_confirmed_ownership_before_starting_codex(app_runtime):
    calls, stop, config, mini = app_runtime
    config["allowed"] = False
    with pytest.raises(RuntimeError, match="running this app"):
        onboard.run_app(mini, stop, log=lambda line: None)
    assert "terminal.start" not in calls
    assert "mini.sleep" not in calls
    assert "terminal.shutdown" in calls


@pytest.mark.parametrize("component", ["liveliness", "terminal", "motion", "worker"])
def test_app_partial_startup_failure_still_stops_owned_codex(app_runtime, component):
    calls, stop, config, mini = app_runtime
    config["startup_failure"] = component
    with pytest.raises(RuntimeError, match="startup failed"):
        onboard.run_app(mini, stop, log=lambda line: None)
    assert calls.index("terminal.shutdown") < calls.index("motion.close")
    assert stop.is_set()
    if component == "liveliness":
        assert "terminal.start" not in calls
        assert "motion.start" not in calls


def test_app_unexpected_supervisor_failure_still_stops_codex(app_runtime):
    calls, stop, config, mini = app_runtime
    config["loop_failure"] = True
    with pytest.raises(RuntimeError, match="supervisor failed"):
        onboard.run_app(mini, stop, log=lambda line: None)
    assert calls.index("terminal.shutdown") < calls.index("motion.close")
    assert stop.is_set()


@pytest.mark.parametrize("failure", ["shutdown_failure", "survivors"])
def test_app_never_looks_asleep_when_codex_shutdown_failed(app_runtime, failure):
    calls, stop, config, mini = app_runtime
    config[failure] = True if failure == "shutdown_failure" else [123]
    with pytest.raises(RuntimeError, match="did not stop"):
        onboard.run_app(mini, stop, log=lambda line: None)
    assert "mini.sleep" not in calls
    assert "motion.close" in calls
    assert calls[-1] == "disable.motion"


def test_app_stop_event_closes_codex_without_another_antenna_tap(app_runtime, monkeypatch):
    calls, stop, config, mini = app_runtime
    config["reason"] = None
    monkeypatch.setattr(stop, "wait", lambda timeout: stop.set())
    onboard.run_app(mini, stop, log=lambda line: None)
    assert calls.count("terminal.keep_alive") == 1
    assert calls.index("terminal.shutdown") < calls.index("motion.close")


def test_app_replacement_stops_codex_without_moving_the_other_app(app_runtime):
    calls, stop, config, mini = app_runtime
    config["lose_ownership"] = True
    config["reason"] = "Another app took over Reachy"
    onboard.run_app(mini, stop, log=lambda line: None)
    assert "terminal.shutdown" in calls
    assert "mini.sleep" not in calls


class StartupMini(FakeMini):
    def __init__(self, daemon):
        super().__init__()
        self.daemon = daemon
        self.enables = 0

    def enable_motors(self):
        self.enables += 1
        self.daemon["backend_status"]["motor_control_mode"] = "enabled"


def test_deliberate_app_start_wakes_a_sleeping_robot_silently_before_codex():
    watch, daemon, app = robot_watch()
    daemon["backend_status"]["motor_control_mode"] = "disabled"
    app["state"] = "starting"
    mini = StartupMini(daemon)
    watch.prepare_start(mini, Event())
    assert mini.enables == 1
    assert len(mini.poses) == 1
    assert mini.poses[0]["antennas"] == list(onboard.RESTING_POSE.antennas)
    assert mini.poses[0]["duration"] == onboard.STARTUP_WAKE_SECONDS
    assert watch.can_move()
    # Sleeping after startup only produces a shutdown reason; it never wakes again.
    daemon["backend_status"]["motor_control_mode"] = "disabled"
    assert watch.check() is None
    assert watch.check() == "Reachy went to sleep"
    assert mini.enables == 1


def test_starting_an_already_awake_robot_does_not_reenable_or_reposition_it():
    watch, daemon, _ = robot_watch()
    mini = StartupMini(daemon)
    watch.prepare_start(mini, Event())
    assert mini.enables == 0
    assert mini.poses == []


@pytest.mark.parametrize("invalid", ["daemon", "motors", "app", "stopping", "mode", "stop"])
def test_startup_never_wakes_without_confirmed_active_app_ownership(invalid):
    watch, daemon, app = robot_watch()
    daemon["backend_status"]["motor_control_mode"] = "disabled"
    stop = Event()
    if invalid == "daemon":
        daemon["state"] = "stopped"
    elif invalid == "motors":
        daemon["backend_status"]["ready"] = False
    elif invalid == "app":
        app["info"]["name"] = "other_app"
    elif invalid == "stopping":
        app["state"] = "stopping"
    elif invalid == "mode":
        daemon["backend_status"]["motor_control_mode"] = "gravity_compensation"
    else:
        stop.set()
    mini = StartupMini(daemon)
    with pytest.raises(RuntimeError):
        watch.prepare_start(mini, stop)
    assert mini.enables == 0
    assert mini.poses == []


def test_startup_never_wakes_when_daemon_cannot_be_read():
    watch, daemon, _ = robot_watch()

    def unavailable(path):
        raise OSError("daemon unavailable")

    watch.fetch = unavailable
    mini = StartupMini(daemon)
    with pytest.raises(RuntimeError, match="unavailable"):
        watch.prepare_start(mini, Event())
    assert mini.enables == 0
    assert mini.poses == []


def test_startup_rechecks_ownership_after_enabling_motors():
    watch, daemon, app = robot_watch()
    daemon["backend_status"]["motor_control_mode"] = "disabled"

    class ReplacedMini(StartupMini):
        def enable_motors(self):
            super().enable_motors()
            app["info"]["name"] = "other_app"

    mini = ReplacedMini(daemon)
    with pytest.raises(RuntimeError, match="running this app"):
        watch.prepare_start(mini, Event())
    assert mini.enables == 1
    assert mini.poses == []


def test_startup_does_not_allow_codex_if_stopped_during_the_wake_pose():
    watch, daemon, _ = robot_watch()
    daemon["backend_status"]["motor_control_mode"] = "disabled"
    stop = Event()

    class StoppedMini(StartupMini):
        def goto_target(self, **kwargs):
            super().goto_target(**kwargs)
            stop.set()

    mini = StoppedMini(daemon)
    with pytest.raises(RuntimeError, match="stopped"):
        watch.prepare_start(mini, stop)
    assert mini.enables == 1
    assert len(mini.poses) == 1
