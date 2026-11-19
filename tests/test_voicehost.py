"""Owned Codex lifecycle, using fake processes and services only."""

import os
import subprocess
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from reachy_codex import voicehost


@pytest.fixture(autouse=True)
def no_real_process_control(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("A voicehost test attempted real process control")

    monkeypatch.setattr(voicehost.subprocess, "run", forbidden)
    monkeypatch.setattr(voicehost.subprocess, "Popen", forbidden)
    monkeypatch.setattr(voicehost.pty, "fork", forbidden)
    monkeypatch.setattr(voicehost.os, "kill", forbidden)
    monkeypatch.setattr(voicehost.os, "waitpid", forbidden)


def test_replies_answer_terminal_queries():
    answer = voicehost.replies(b"\x1b[6n\x1b[c\x1b]10;?\x1b\\\x1b]11;?\x07", rows=45)
    assert b"\x1b[45;1R" in answer
    assert b"\x1b[?62;22c" in answer
    assert b"\x1b]10;rgb:dddd/dddd/dddd" in answer
    assert b"\x1b]11;rgb:1111/1111/1111" in answer
    assert voicehost.replies(b"plain screen output") == b""


def test_status_reader_extracts_only_session_uuid_across_terminal_chunks():
    reader = voicehost.SessionStatus()
    thread = "019ab11e-1234-789a-abcd-0123456789ab"
    screen = (
        b"Private chat text that must be discarded\r\n"
        b"\x1b]0;Session: 00000000-0000-0000-0000-000000000000\x07"
        b"\x1b[2K\x1b[1mSession:\x1b[0m " + thread.encode() + b"\r\n"
    )
    for byte in screen:
        reader.feed(bytes([byte]))
    assert reader.thread == thread
    assert reader.updated.is_set()
    assert reader.value == b""


def test_status_reader_uses_latest_complete_field_and_ignores_invalid_ids():
    reader = voicehost.SessionStatus()
    reader.feed(b"Session: not-a-session\nSession: " + b"a" * 36)
    assert reader.thread is None
    reader.feed(b"Session: 019ab11e-1234-789a-abcd-0123456789ab\r\n")
    reader.feed(b"Session: 019ab11e-5678-789a-abcd-0123456789ab\r\n")
    assert reader.thread == "019ab11e-5678-789a-abcd-0123456789ab"


def process(root, pid, command, executable=None, cgroup=None):
    directory = root / str(pid)
    directory.mkdir()
    (directory / "cmdline").write_bytes(command)
    if executable:
        (directory / "exe").symlink_to(executable)
    if cgroup:
        (directory / "cgroup").write_text(cgroup)
    return directory


def test_voice_detection_uses_executable_not_command_arguments(tmp_path):
    process(tmp_path, 12, b"/usr/bin/rg\0codex-voice-host\0")
    assert not voicehost.voice_running(tmp_path)
    process(tmp_path, 34, b"/somewhere/codex-voice-host\0")
    assert voicehost.voice_pids(tmp_path) == [34]


def test_existing_codex_detection_is_only_a_startup_guard(tmp_path):
    process(tmp_path, 12, b"codex\0")
    process(tmp_path, 34, b"helper\0", "/home/test/.codex/packages/version/server")
    process(tmp_path, 56, b"/usr/bin/sh\0-c\0echo codex-voice-host\0")
    assert sorted(voicehost.codex_pids(tmp_path, Path("/home/test/.codex"))) == [12, 34]


def test_process_identity_handles_spaces_parentheses_and_reused_pids(tmp_path):
    entry = tmp_path / "12"
    entry.mkdir()
    stat = entry / "stat"
    stat.write_text("12 (a tricky ) name) S " + "0 " * 18 + "100 0")
    assert voicehost.process_identity(12, tmp_path) == "100"
    stat.write_text("12 (other) S " + "0 " * 18 + "101 0")
    assert voicehost.process_identity(12, tmp_path) == "101"
    stat.write_text("12 (other) Z " + "0 " * 18 + "101 0")
    assert voicehost.process_identity(12, tmp_path) is None
    assert voicehost.process_identity(99, tmp_path) is None


def test_unit_matching_excludes_other_services(tmp_path):
    process(tmp_path, 12, b"helper", cgroup="0::/user.slice/app.slice/reachy-own.service\n")
    process(tmp_path, 34, b"helper", cgroup="0::/user.slice/app.slice/not-reachy-own.service\n")
    assert voicehost.in_unit(12, "reachy-own.service", tmp_path)
    assert not voicehost.in_unit(34, "reachy-own.service", tmp_path)


def test_terminal_environment_drops_daemon_python_and_audio_overrides():
    env = voicehost.terminal_environment(
        {
            "HOME": "/home/test",
            "CODEX_HOME": "/private/codex",
            "PYTHONPATH": "bad",
            "LD_LIBRARY_PATH": "bad",
            "ALSA_CONFIG_PATH": "bad",
        },
        Path("/home/test"),
        98765,
    )
    assert env["HOME"] == "/home/test"
    assert env["CODEX_HOME"] == "/private/codex"
    assert env["PATH"].startswith("/home/test/.local/bin:")
    assert not {"PYTHONPATH", "LD_LIBRARY_PATH", "ALSA_CONFIG_PATH"} & env.keys()


def test_service_kills_detached_descendants_and_never_restarts_itself(tmp_path):
    argv = voicehost.service_command(
        "reachy-owned.service",
        12,
        "100",
        tmp_path / "active",
        ["/bin/codex"],
        tmp_path,
        {"HOME": "/home/test"},
    )
    assert argv[:5] == ["systemd-run", "--user", "--pty", "--wait", "--collect"]
    assert "--property=KillMode=control-group" in argv
    assert "--property=SendSIGKILL=yes" in argv
    assert "--property=Restart=no" in argv
    assert argv[-5:] == ["--supervise", "12", "100", str(tmp_path / "active"), "/bin/codex"]
    assert b"/voice" not in " ".join(argv).encode()


@pytest.fixture
def supervisor(monkeypatch, tmp_path):
    lease = tmp_path / "lease" / "active"
    lease.parent.mkdir()
    lease.touch()
    monkeypatch.setenv("SYSTEMD_EXEC_PID", str(os.getpid()))
    monkeypatch.setenv("INVOCATION_ID", "test")
    monkeypatch.setattr(voicehost, "codex_pids", lambda **kwargs: [])
    monkeypatch.setattr(voicehost, "process_identity", lambda pid: "100")
    monkeypatch.setattr(voicehost, "sleep", lambda seconds: None)
    return lease


def test_supervisor_refuses_unconfined_or_missing_parent(monkeypatch, supervisor):
    monkeypatch.delenv("INVOCATION_ID")
    assert voicehost.supervise(12, "100", supervisor, ["codex"]) == 1
    monkeypatch.setenv("INVOCATION_ID", "test")
    monkeypatch.setattr(voicehost, "process_identity", lambda pid: None)
    assert voicehost.supervise(12, "100", supervisor, ["codex"]) == 1


def test_supervisor_exits_on_app_crash_or_pid_reuse(monkeypatch, supervisor):
    identities = iter(["100", "100", "101"])
    launched = []
    monkeypatch.setattr(voicehost, "process_identity", lambda pid: next(identities))
    monkeypatch.setattr(
        voicehost.subprocess,
        "Popen",
        lambda command, **kw: launched.append(command) or SimpleNamespace(poll=lambda: None),
    )
    assert voicehost.supervise(12, "100", supervisor, ["codex"]) == 0
    assert launched == [["codex"]]
    assert not supervisor.exists()


def test_revoked_lease_prevents_late_service_start(monkeypatch, supervisor):
    supervisor.unlink()
    assert voicehost.supervise(12, "100", supervisor, ["codex"]) == 1


def test_supervisor_exits_when_app_revokes_lease(monkeypatch, supervisor):
    monkeypatch.setattr(
        voicehost.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(poll=lambda: None)
    )
    monkeypatch.setattr(voicehost, "sleep", lambda seconds: supervisor.unlink())
    assert voicehost.supervise(12, "100", supervisor, ["codex"]) == 0


def test_supervisor_preserves_terminal_exit_status(monkeypatch, supervisor):
    monkeypatch.setattr(
        voicehost.subprocess, "Popen", lambda *a, **kw: SimpleNamespace(poll=lambda: 42)
    )
    assert voicehost.supervise(12, "100", supervisor, ["codex"]) == 42
    assert not supervisor.exists()


def test_supervisor_refuses_existing_codex(monkeypatch, supervisor):
    monkeypatch.setattr(voicehost, "codex_pids", lambda **kwargs: [55])
    assert voicehost.supervise(12, "100", supervisor, ["codex"]) == 1


@pytest.fixture
def terminal(monkeypatch, tmp_path):
    terminal = voicehost.CodexTerminal(
        cwd=tmp_path / "work", env={"PATH": "/bin"}, log=lambda x: None, pause=lambda seconds: None
    )
    monkeypatch.setattr(voicehost, "process_identity", lambda pid: "100")
    monkeypatch.setattr(voicehost, "codex_pids", lambda **kwargs: [])
    monkeypatch.setattr(voicehost.shutil, "which", lambda command, **kwargs: "/bin/" + command)
    monkeypatch.setattr(voicehost, "own_processes", lambda: iter([]))
    monkeypatch.setattr(voicehost, "voice_pids", list)
    return terminal


def test_start_fails_closed_without_confinement(monkeypatch, terminal):
    monkeypatch.setattr(voicehost.shutil, "which", lambda command, **kw: None)
    with pytest.raises(RuntimeError, match="systemd"):
        terminal.start()
    assert terminal.pid is None


def test_start_refuses_existing_processes_without_killing_them(monkeypatch, terminal):
    monkeypatch.setattr(voicehost, "codex_pids", lambda **kwargs: [55])
    with pytest.raises(RuntimeError, match="Another Codex"):
        terminal.start()
    assert terminal.pid is None


def test_start_refuses_unavailable_user_manager(monkeypatch, terminal):
    def unavailable(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "systemctl")

    monkeypatch.setattr(voicehost.subprocess, "run", unavailable)
    with pytest.raises(subprocess.CalledProcessError):
        terminal.start()
    assert terminal.pid is None


def test_voice_presence_is_scoped_to_owned_service(monkeypatch, terminal):
    monkeypatch.setattr(voicehost, "voice_pids", lambda: [12, 34])
    monkeypatch.setattr(voicehost, "in_unit", lambda pid, unit: pid == 34 and unit == "own.service")
    assert not terminal.voice_running()
    terminal.unit = "unrelated.service"
    assert not terminal.voice_running()
    terminal.unit = "own.service"
    assert terminal.voice_running()


def test_unresponsive_voice_stops_owned_service(monkeypatch, terminal):
    writes, stops = [], []
    monkeypatch.setattr(terminal, "_write", lambda data: writes.append(data) or True)
    monkeypatch.setattr(terminal, "voice_running", lambda: True)
    monkeypatch.setattr(voicehost, "wait_until", lambda condition, seconds: condition())
    monkeypatch.setattr(terminal, "_stop_service", lambda: stops.append(True))
    terminal.close_voice()
    assert writes == [b"\x05\x15\x1b[200~/voice stop\x1b[201~", b"\r"]
    assert stops == [True]
    assert terminal.enabled  # restarting the terminal never opens voice


def test_shutdown_stops_only_owned_unit_even_if_user_bus_fails(monkeypatch, terminal, tmp_path):
    calls = []
    terminal.unit = "reachy-owned.service"
    terminal.lease = tmp_path / "active"
    terminal.lease.touch()
    lease = terminal.lease

    def unavailable(command, **kwargs):
        assert not lease.exists()
        calls.append(command)
        raise OSError("bus unavailable")

    monkeypatch.setattr(voicehost.subprocess, "run", unavailable)
    assert voicehost.shutdown(terminal) == []
    assert calls == [["systemctl", "--user", "stop", "reachy-owned.service"]]
    assert terminal.unit is None
    assert not terminal.enabled


def test_shutdown_reports_surviving_owned_processes(monkeypatch, terminal):
    terminal.unit = "reachy-owned.service"
    monkeypatch.setattr(voicehost.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=1))
    monkeypatch.setattr(terminal, "owned_pids", lambda: [12])
    monkeypatch.setattr(voicehost, "wait_until", lambda condition, seconds: condition())
    with pytest.raises(RuntimeError, match="owned Codex service"):
        terminal.stop()
    assert terminal.unit == "reachy-owned.service"


def test_restart_has_backoff_and_never_opens_voice(monkeypatch, terminal):
    now, starts = [0.0], []
    terminal.clock = lambda: now[0]
    monkeypatch.setattr(terminal, "start", lambda: starts.append(now[0]))
    terminal.keep_alive()
    assert starts == []
    now[0] = 4
    terminal.keep_alive()
    assert starts == []
    now[0] = 5
    terminal.keep_alive()
    assert starts == [5]
    terminal.enabled = False
    now[0] = 100
    terminal.keep_alive()
    assert starts == [5]


@pytest.mark.parametrize("previously_cancelled", [False, True])
def test_start_owns_service_and_only_explicit_open_types_voice(
    monkeypatch, terminal, previously_cancelled
):
    import fcntl

    commands, writes, closes, state = [], [], [], {"exited": False, "now": 0.0}
    real_close = os.close

    def run(command, **kwargs):
        commands.append(command)
        if "stop" in command:
            state["exited"] = True
        return SimpleNamespace(returncode=0)

    class Reader:
        def __init__(self, **kwargs):
            pass

        def start(self):
            pass

        def join(self, **kwargs):
            pass

    monkeypatch.setattr(voicehost.subprocess, "run", run)
    monkeypatch.setattr(voicehost.pty, "fork", lambda: (55, 44))
    monkeypatch.setattr(
        voicehost.os, "waitpid", lambda pid, flags: (pid if state["exited"] else 0, 0)
    )
    monkeypatch.setattr(voicehost.os, "write", lambda fd, data: writes.append((fd, data)))
    monkeypatch.setattr(
        voicehost.os, "close", lambda fd: closes.append(fd) if fd == 44 else real_close(fd)
    )
    monkeypatch.setattr(fcntl, "ioctl", lambda *args: None)
    monkeypatch.setattr(voicehost, "Thread", Reader)
    terminal.clock = lambda: state["now"]
    if previously_cancelled:
        terminal.switch_cancel.set()
    terminal.start()
    assert not terminal.switch_cancel.is_set()
    unit, lease = terminal.unit, terminal.lease
    assert unit is not None and unit.startswith("reachy-codex-")
    assert lease is not None and lease.is_file()
    assert writes == []
    assert not terminal.open_voice()
    state["now"] = 9
    assert terminal.open_voice()
    assert writes == [(44, b"\x05\x15\x1b[200~/voice\x1b[201~"), (44, b"\r")]
    terminal.stop()
    assert commands[-1] == ["systemctl", "--user", "stop", unit]
    assert not lease.exists()
    assert terminal.pid is None
    assert closes == [44]


def test_fork_failure_revokes_startup_lease(monkeypatch, terminal):
    def fail():
        raise OSError("fork failed")

    monkeypatch.setattr(voicehost.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(voicehost.pty, "fork", fail)
    with pytest.raises(OSError, match="fork failed"):
        terminal.start()
    assert terminal.lease is None
    assert terminal.unit is None


def test_fallback_kill_targets_only_unreaped_owned_bridge(monkeypatch, terminal):
    killed = []
    terminal.pid = 55
    terminal.unit = "reachy-owned.service"
    monkeypatch.setattr(voicehost.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    monkeypatch.setattr(voicehost, "wait_until", lambda condition, seconds: condition())
    monkeypatch.setattr(voicehost.os, "waitpid", lambda pid, flags: (pid if killed else 0, 0))
    monkeypatch.setattr(voicehost.os, "kill", lambda pid, signum: killed.append(pid))
    terminal.stop()
    assert killed == [55]
    assert terminal.pid is None


def test_concurrent_running_checks_reap_child_once(monkeypatch, terminal):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, release = Event(), Event()
    calls = []
    terminal.pid = 55

    def waitpid(pid, flags):
        calls.append(pid)
        entered.set()
        assert release.wait(1)
        return pid, 0

    monkeypatch.setattr(voicehost.os, "waitpid", waitpid)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(terminal.running)
        assert entered.wait(1)
        second = pool.submit(terminal.running)
        release.set()
        assert not first.result()
        assert not second.result()
    assert calls == [55]


def test_canceling_pending_open_stops_service_before_a_late_microphone_start(monkeypatch, terminal):
    stops = []
    monkeypatch.setattr(terminal, "voice_running", lambda: False)
    monkeypatch.setattr(terminal, "_stop_service", lambda: stops.append(True))
    terminal.close_voice()
    assert stops == [True]
    assert terminal.enabled


def test_restart_cleans_previous_owned_service_before_testing_for_other_codex(
    monkeypatch, terminal
):
    calls = []
    terminal.unit = "previous-owned.service"

    def stop_service():
        calls.append("stop-owned")
        terminal.unit = None

    def existing(**kwargs):
        assert terminal.unit is None
        calls.append("check-existing")
        return [99]

    monkeypatch.setattr(terminal, "_stop_service", stop_service)
    monkeypatch.setattr(voicehost, "codex_pids", existing)
    with pytest.raises(RuntimeError, match="Another Codex"):
        terminal.start()
    assert calls == ["stop-owned", "check-existing"]


@pytest.mark.parametrize("action", ["open", "close", "stop"])
def test_slash_commands_use_explicit_paste_before_enter(monkeypatch, terminal, action):
    events = []
    terminal.pause = lambda seconds: events.append(("pause", seconds))
    monkeypatch.setattr(terminal, "_write", lambda data: events.append(("write", data)) or True)
    monkeypatch.setattr(terminal, "ready", lambda: True)
    monkeypatch.setattr(terminal, "voice_running", lambda: True)
    monkeypatch.setattr(voicehost, "wait_until", lambda condition, seconds: True)
    monkeypatch.setattr(terminal, "_stop_service", lambda: events.append(("stop",)))
    if action == "open":
        assert terminal.open_voice()
    elif action == "close":
        terminal.close_voice()
    else:
        terminal.stop()
    command = voicehost.OPEN_VOICE if action == "open" else voicehost.CLOSE_VOICE
    assert events[:3] == [
        ("write", b"\x05\x15\x1b[200~" + command + b"\x1b[201~"),
        ("pause", voicehost.COMMAND_SUBMIT_SECONDS),
        ("write", b"\r"),
    ]


def test_failed_command_write_does_not_submit_enter(monkeypatch, terminal):
    writes = []
    monkeypatch.setattr(terminal, "ready", lambda: True)
    monkeypatch.setattr(terminal, "_write", lambda data: writes.append(data) or False)
    terminal.pause = lambda seconds: pytest.fail("Failed command must not wait or submit Enter")
    assert not terminal.open_voice()
    assert writes == [b"\x05\x15\x1b[200~/voice\x1b[201~"]


def test_stop_cannot_overtake_a_pending_command_enter(monkeypatch, terminal):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    between_writes, release = Event(), Event()
    events = []

    def pause(seconds):
        between_writes.set()
        assert release.wait(1)

    terminal.pause = pause
    monkeypatch.setattr(terminal, "ready", lambda: True)
    monkeypatch.setattr(terminal, "_write", lambda data: events.append(data) or True)
    monkeypatch.setattr(terminal, "_stop_service", lambda: events.append("stopped"))
    with ThreadPoolExecutor(max_workers=2) as pool:
        opening = pool.submit(terminal.open_voice)
        assert between_writes.wait(1)
        stopping = pool.submit(terminal.stop)
        release.set()
        assert opening.result()
        stopping.result()
    assert events == [
        b"\x05\x15\x1b[200~/voice\x1b[201~",
        b"\r",
        b"\x05\x15\x1b[200~/voice stop\x1b[201~",
        b"\r",
        "stopped",
    ]


@pytest.fixture
def conversation(monkeypatch, terminal):
    from reachy_codex import conversations

    state = SimpleNamespace(
        listening=False,
        busy=False,
        fail=False,
        fail_rollback=False,
        events=[],
        on_start=lambda: None,
    )

    class Switch:
        original_thread = "old"

        def __init__(self, connection, command, **kwargs):
            pass

        def prepare(self):
            return not state.busy

        def start(self):
            assert not state.listening
            state.events.append("new")
            state.on_start()
            if state.fail:
                raise RuntimeError("New chat rejected")
            return "fresh"

        def rollback(self):
            state.events.append("rollback")
            if state.fail_rollback:
                raise RuntimeError("Selection unknown")
            return "old"

    def command(data):
        state.events.append(data)
        if data == voicehost.CLOSE_VOICE:
            state.listening = False
        elif data == voicehost.OPEN_VOICE:
            state.listening = True
        return True

    def stop_service():
        state.events.append("stopped")
        state.listening = False

    monkeypatch.setattr(conversations, "ConversationSwitch", Switch)
    monkeypatch.setattr(terminal, "ready", lambda: True)
    monkeypatch.setattr(terminal, "running", lambda: True)
    monkeypatch.setattr(terminal, "voice_running", lambda: state.listening)
    monkeypatch.setattr(terminal, "_command", command)
    monkeypatch.setattr(terminal, "_stop_service", stop_service)
    monkeypatch.setattr(voicehost, "wait_until", lambda condition, seconds: condition())
    return state


@pytest.mark.parametrize("listening", [False, True])
def test_new_conversation_preserves_actual_microphone_state(terminal, conversation, listening):
    conversation.listening = listening
    assert terminal.new_conversation(nullcontext) == "fresh"
    assert terminal.conversation_thread == "fresh"
    assert conversation.listening is listening
    assert conversation.events == (
        [voicehost.CLOSE_VOICE, "new", voicehost.OPEN_VOICE] if listening else ["new"]
    )
    assert not terminal.switching


def test_busy_chat_rejection_does_not_touch_microphone(terminal, conversation):
    conversation.listening = conversation.busy = True
    assert terminal.new_conversation(nullcontext) is None
    assert conversation.listening
    assert conversation.events == []


def test_failed_switch_restores_voice_only_after_confirmed_rollback(terminal, conversation):
    conversation.listening = conversation.fail = True
    assert terminal.new_conversation(nullcontext) is None
    assert terminal.conversation_thread == "old"
    assert conversation.listening
    assert conversation.events == [voicehost.CLOSE_VOICE, "new", "rollback", voicehost.OPEN_VOICE]


def test_unconfirmed_rollback_leaves_microphone_closed(terminal, conversation):
    conversation.listening = conversation.fail = conversation.fail_rollback = True
    assert terminal.new_conversation(nullcontext) is None
    assert not conversation.listening
    assert voicehost.OPEN_VOICE not in conversation.events


@pytest.mark.parametrize("cancel", ["close_voice", "stop"])
def test_left_tap_or_shutdown_cancels_reopening_during_switch(terminal, conversation, cancel):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    entered, release = Event(), Event()

    def pending_switch():
        entered.set()
        assert release.wait(2)

    conversation.on_start = pending_switch
    conversation.listening = True
    with ThreadPoolExecutor(max_workers=2) as pool:
        switching = pool.submit(terminal.new_conversation, nullcontext)
        assert entered.wait(1)
        # Must complete while the server response remains pending, not wait for its lock.
        pool.submit(getattr(terminal, cancel)).result(timeout=1)
        release.set()
        assert switching.result() is None
    assert not conversation.listening
    assert voicehost.OPEN_VOICE not in conversation.events


def test_reopen_timeout_cancels_queued_voice_command(monkeypatch, terminal, conversation):
    conversation.listening = True
    original_command = terminal._command

    def command(data):
        original_command(data)
        if data == voicehost.OPEN_VOICE:
            conversation.listening = False  # accepted command, helper never appeared
        return True

    monkeypatch.setattr(terminal, "_command", command)
    assert terminal.new_conversation(nullcontext) is None
    assert conversation.events[-1] == "stopped"
    assert terminal.switch_cancel.is_set()


def test_terminal_exit_discards_previous_conversation_binding(monkeypatch, terminal):
    terminal.pid = 55
    terminal.conversation_thread = "previous-chat"
    monkeypatch.setattr(voicehost.os, "waitpid", lambda pid, flags: (pid, 0))
    assert not terminal.running()
    assert terminal.conversation_thread is None


def test_selected_thread_uses_read_only_status_and_discards_probe(monkeypatch, terminal):
    commands = []
    thread = "019ab11e-1234-789a-abcd-0123456789ab"

    def command(data):
        commands.append(data)
        terminal.status_probe.feed(b"Session: " + thread.encode())
        return True

    monkeypatch.setattr(terminal, "_switch_aborted", lambda: False)
    monkeypatch.setattr(terminal, "_switch_command", command)
    assert terminal._selected_thread(terminal.clock() + 1) == thread
    assert commands == [b"/status"]
    assert terminal.status_probe is None


def test_cancelled_status_read_discards_probe(monkeypatch, terminal):
    monkeypatch.setattr(terminal, "_switch_aborted", lambda: True)
    monkeypatch.setattr(terminal, "_switch_command", lambda data: False)
    assert terminal._selected_thread(terminal.clock() + 1) is None
    assert terminal.status_probe is None


def test_remote_voice_cannot_open_before_its_selected_chat_is_known(monkeypatch, terminal):
    from reachy_codex.remote import RemoteServer

    terminal.remote = RemoteServer("ws://mac.local", "/Users/test/work", "secret" * 8)
    commands = []
    monkeypatch.setattr(terminal, "ready", lambda: True)
    monkeypatch.setattr(terminal, "_command", lambda command: commands.append(command) or True)
    assert not terminal.open_voice()
    assert commands == []
    terminal.conversation_thread = "selected"
    assert terminal.open_voice()
    assert commands == [voicehost.OPEN_VOICE]


def test_initial_remote_binding_uses_status_and_cannot_race_a_switch(monkeypatch, terminal):
    reads = []
    monkeypatch.setattr(terminal, "ready", lambda: True)
    monkeypatch.setattr(terminal, "_switch_aborted", lambda: False)
    monkeypatch.setattr(
        terminal, "_selected_thread", lambda deadline: reads.append(deadline) or "mine"
    )
    with terminal.conversation_lock:
        assert terminal.selected_conversation() is None
    assert reads == []
    assert terminal.selected_conversation() == "mine"
    assert terminal.selected_conversation() == "mine"
    assert len(reads) == 1
