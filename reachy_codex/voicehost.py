"""Codex's terminal and descendants, confined to a service owned by the Reachy app.

A unique transient systemd user service contains the terminal, voice helper, background server,
and their children. Its supervisor watches the Reachy app's process identity. When that app dies,
the supervisor exits and systemd stops the entire service, including detached descendants. Existing
Codex processes are never adopted or killed. The terminal screen is discarded, not recorded.
"""

from __future__ import annotations

import os
import pty
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from threading import Event, Lock, RLock, Thread
from time import monotonic, sleep
from typing import Any
from uuid import UUID, uuid4

from .remote import TOKEN_ENV, RemoteServer, launch_preferences

COLUMNS, ROWS = 140, 45
OPEN_VOICE, CLOSE_VOICE = b"/voice", b"/voice stop"
COMMAND_SUBMIT_SECONDS = 0.2
VOICE_HELPER = "codex-voice-host"
READY_SECONDS = 8.0
STABLE_SECONDS = 60.0
VOICE_CLOSE_SECONDS = 2.0
VOICE_REOPEN_SECONDS = 15.0
TERMINATE_SECONDS = 5.0
WATCH_SECONDS = 0.2
RESTART_SECONDS = (5.0, 10.0, 20.0, 40.0, 60.0)
OSC_COLOR_QUERY = re.compile(rb"\x1b\](1[01]);\?")
KEPT_VARIABLES = ("HOME", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TZ", "CODEX_HOME")
Log = Callable[[str], None]


class SessionStatus:
    """Extract only the native /status Session UUID; discard all other terminal text."""

    def __init__(self) -> None:
        self.escape = ""
        self.prefix = 0
        self.value = bytearray()
        self.reading = False
        self.thread: str | None = None
        self.updated = Event()

    def feed(self, chunk: bytes) -> None:
        for char in chunk:
            if self.escape:
                if self.escape == "escape":
                    self.escape = "csi" if char == 91 else "osc" if char == 93 else ""
                elif self.escape == "csi":
                    if 64 <= char <= 126:
                        self.escape = ""
                elif self.escape == "osc":
                    if char == 7:
                        self.escape = ""
                    elif char == 27:
                        self.escape = "osc_end"
                elif self.escape == "osc_end":
                    self.escape = "" if char == 92 else "osc"
                continue
            if char == 27:
                self.escape = "escape"
                continue
            if self.reading:
                if not self.value and char in b" \t":
                    continue
                if char in b"0123456789abcdefABCDEF-":
                    self.value.append(char)
                    if len(self.value) == 36:
                        try:
                            self.thread = str(UUID(self.value.decode()))
                            self.updated.set()
                        except ValueError:
                            pass
                        self.reading = False
                        self.value.clear()
                    continue
                self.reading = False
                self.value.clear()
            prefix = b"Session:"
            self.prefix = self.prefix + 1 if char == prefix[self.prefix] else int(char == 83)
            if self.prefix == len(prefix):
                self.prefix = 0
                self.reading = True


def replies(chunk: bytes, rows: int = ROWS) -> bytes:
    """Answers to terminal queries: cursor position, device attributes, colours."""
    answer = b""
    if b"\x1b[6n" in chunk:
        answer += f"\x1b[{rows};1R".encode()
    if b"\x1b[c" in chunk or b"\x1b[0c" in chunk:
        answer += b"\x1b[?62;22c"
    for match in OSC_COLOR_QUERY.finditer(chunk):
        colour = b"dddd/dddd/dddd" if match.group(1) == b"10" else b"1111/1111/1111"
        answer += b"\x1b]" + match.group(1) + b";rgb:" + colour + b"\x1b\\"
    return answer


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def own_processes(proc: Path = Path("/proc")) -> Iterator[tuple[int, str, str]]:
    """Other processes of this user, with executable and argv[0] (never their arguments)."""
    uid, me = os.getuid(), os.getpid()
    for entry in proc.iterdir():
        if not entry.name.isdigit() or int(entry.name) == me:
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
            command = (entry / "cmdline").read_bytes().split(b"\0", 1)[0].decode(errors="replace")
        except OSError:
            continue
        try:
            executable = os.readlink(entry / "exe")
        except OSError:
            executable = ""
        yield int(entry.name), executable, command


def voice_pids(proc: Path = Path("/proc")) -> list[int]:
    return [
        pid
        for pid, executable, command in own_processes(proc)
        if Path(executable).name == VOICE_HELPER or Path(command).name == VOICE_HELPER
    ]


def voice_running(proc: Path = Path("/proc")) -> bool:
    return bool(voice_pids(proc))


def codex_pids(proc: Path = Path("/proc"), home: Path | None = None) -> list[int]:
    """Detect existing Codex processes so startup can refuse to share them; never kill them."""
    packages = str((home or codex_home()) / "packages") + "/"
    return [
        pid
        for pid, executable, command in own_processes(proc)
        if executable.startswith(packages)
        or Path(executable).name in ("codex", VOICE_HELPER)
        or Path(command).name in ("codex", VOICE_HELPER)
    ]


def process_identity(pid: int, proc: Path = Path("/proc")) -> str | None:
    """Linux process start time; a reused PID is a different owner. Zombies are already dead."""
    try:
        fields = (proc / str(pid) / "stat").read_text().rsplit(")", 1)[1].split()
        return None if fields[0] == "Z" else fields[19]
    except (OSError, IndexError):
        return None


def in_unit(pid: int, unit: str, proc: Path = Path("/proc")) -> bool:
    try:
        return any(
            unit in line.split(":", 2)[-1].split("/")
            for line in (proc / str(pid) / "cgroup").read_text().splitlines()
        )
    except OSError:
        return False


def terminal_environment(base: dict[str, str], home: Path, uid: int) -> dict[str, str]:
    """A login-like environment rather than Pollen's daemon's Python and audio settings."""
    env = {name: base[name] for name in KEPT_VARIABLES if name in base}
    env["PATH"] = os.pathsep.join(
        [str(home / ".local" / "bin"), "/usr/local/bin", "/usr/bin", "/bin"]
    )
    runtime = Path(f"/run/user/{uid}")
    if runtime.is_dir():
        env["XDG_RUNTIME_DIR"] = str(runtime)
        if (runtime / "bus").exists():
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={runtime / 'bus'}"
    env.update(TERM="xterm-256color", COLUMNS=str(COLUMNS), LINES=str(ROWS))
    return env


def wait_until(condition: Callable[[], bool], seconds: float) -> bool:
    deadline = monotonic() + seconds
    while not condition():
        if monotonic() >= deadline:
            return False
        sleep(0.1)
    return True


def service_command(
    unit: str,
    parent: int,
    identity: str,
    lease: Path,
    command: list[str],
    cwd: Path,
    env: dict[str, str],
) -> list[str]:
    """Systemd owns all descendants; the supervisor exits when the app goes away."""
    argv = [
        "systemd-run",
        "--user",
        "--pty",
        "--wait",
        "--collect",
        "--quiet",
        f"--unit={unit}",
        f"--working-directory={cwd}",
        "--property=Type=exec",
        "--property=KillMode=control-group",
        f"--property=TimeoutStopSec={TERMINATE_SECONDS:g}s",
        "--property=SendSIGKILL=yes",
        "--property=Restart=no",
    ]
    # The supervisor imports this installation even when the app manager loaded it by path.
    supervisor_env = {**env, "PYTHONPATH": str(Path(__file__).resolve().parent.parent)}
    argv.extend(
        f"--setenv={key}" if key == TOKEN_ENV else f"--setenv={key}={value}"
        for key, value in supervisor_env.items()
    )
    argv += [
        sys.executable,
        "-m",
        "reachy_codex.voicehost",
        "--supervise",
        str(parent),
        identity,
        str(lease),
    ]
    return [*argv, *command]


def supervise(parent: int, identity: str, lease: Path, command: list[str]) -> int:
    """Service main process. Its exit makes systemd stop every process in this service."""
    try:
        if not command or process_identity(parent) != identity or not lease.is_file():
            return 1
        # Refuse direct use without confinement, including accidentally invoking this on a Mac.
        unit = os.environ.get("SYSTEMD_EXEC_PID")
        if unit != str(os.getpid()) or not os.environ.get("INVOCATION_ID"):
            return 1
        if codex_pids():
            return 1
        env = dict(os.environ)
        env.pop("PYTHONPATH", None)
        child = subprocess.Popen(command, env=env)
        while process_identity(parent) == identity and lease.is_file():
            if (status := child.poll()) is not None:
                return status
            sleep(WATCH_SECONDS)
        return 0
    finally:
        lease.unlink(missing_ok=True)
        with suppress(OSError):
            lease.parent.rmdir()


class CodexTerminal:
    """The app's owned Codex service, with a PTY for voice commands and terminal replies."""

    def __init__(
        self,
        command: tuple[str, ...] = ("codex",),
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        log: Log = print,
        clock: Callable[[], float] = monotonic,
        pause: Callable[[float], None] = sleep,
        remote: RemoteServer | None = None,
    ) -> None:
        self.remote = remote
        self.command = [*command, *(remote.arguments() if remote is not None else ())]
        self.cwd = cwd or Path.home() / "reachy" / "work"
        self.env = (
            env
            if env is not None
            else terminal_environment(dict(os.environ), Path.home(), os.getuid())
        )
        if remote is not None:
            self.env = {**self.env, TOKEN_ENV: remote.token}
            if remote.ca_file is not None:
                self.env["SSL_CERT_FILE"] = str(remote.ca_file)
            self.command.extend(
                launch_preferences(Path(self.env.get("CODEX_HOME") or Path.home() / ".codex"))
            )
        self.log, self.clock, self.pause = log, clock, pause
        self.lock, self.lifecycle = Lock(), RLock()
        self.pid: int | None = None
        self.fd: int | None = None
        self.unit: str | None = None
        self.lease: Path | None = None
        self.reader: Thread | None = None
        self.started_at = -float("inf")
        self.exit_code: int | None = None
        self.enabled = True
        self.failures = 0
        self.retry_at: float | None = None
        self.conversation_lock = Lock()
        self.switch_cancel = Event()
        self.switching = False
        self.conversation_thread: str | None = None
        self.status_probe: SessionStatus | None = None

    def binary(self) -> str:
        return shutil.which(self.command[0], path=self.env.get("PATH")) or self.command[0]

    def start(self) -> None:
        with self.lifecycle:
            if not self.enabled or self.running():
                return
            if self.unit is not None:
                self._stop_service()
            identity = process_identity(os.getpid())
            if identity is None or not all(shutil.which(c) for c in ("systemd-run", "systemctl")):
                raise RuntimeError("Codex needs Linux process tracking and a systemd user manager.")
            if codex_pids(home=Path(self.env.get("CODEX_HOME") or codex_home())):
                raise RuntimeError(
                    "Another Codex process is running; stop it before starting Reachy."
                )
            subprocess.run(
                ["systemctl", "--user", "show-environment"],
                env=self.env,
                capture_output=True,
                timeout=5,
                check=True,
            )
            self.cwd.mkdir(parents=True, exist_ok=True)
            self.unit = f"reachy-codex-{uuid4().hex}.service"
            self.lease = Path(tempfile.mkdtemp(prefix="reachy-codex-")) / "active"
            self.lease.touch(mode=0o600)
            argv = service_command(
                self.unit,
                os.getpid(),
                identity,
                self.lease,
                [self.binary(), *self.command[1:]],
                self.cwd,
                self.env,
            )
            try:
                pid, fd = pty.fork()
            except BaseException:
                self._stop_service()
                raise
            if pid == 0:
                try:
                    os.execvpe(argv[0], argv, self.env)
                finally:
                    os._exit(127)
            with self.lock:
                self.pid, self.fd, self.started_at = pid, fd, self.clock()
                self.conversation_thread = None
                self.switch_cancel.clear()
            import fcntl
            import termios

            try:
                fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLUMNS, 0, 0))
                self.reader = Thread(target=self._read, args=(fd,), daemon=True)
                self.reader.start()
            except BaseException:
                self._stop_service()
                raise
            self.log(f"Codex started in its owned service (pid {pid}).")

    def _read(self, fd: int) -> None:
        while True:
            with self.lock:
                if self.fd != fd:
                    return
            try:
                ready, _, _ = select.select([fd], [], [], 0.5)
                chunk = os.read(fd, 65536) if ready else None
            except OSError:
                return
            if chunk == b"":
                return
            if chunk:
                with self.lock:
                    if self.status_probe is not None:
                        self.status_probe.feed(chunk)
                if answer := replies(chunk):
                    self._write(answer)

    def _write(self, data: bytes) -> bool:
        with self.lock:
            if self.fd is None:
                return False
            try:
                os.write(self.fd, data)
            except OSError:
                return False
        return True

    def _command(self, command: bytes) -> bool:
        """Frame complete commands as paste so a busy TUI cannot split them into chat input."""
        with self.lifecycle:
            # We own this composer. Clear a rejected single-line command before replacing
            # it, so a retry can never append to an earlier command's remaining text.
            if not self._write(b"\x05\x15\x1b[200~" + command + b"\x1b[201~"):
                return False
            self.pause(COMMAND_SUBMIT_SECONDS)
            return self._write(b"\r")

    def running(self) -> bool:
        with self.lifecycle:
            if self.pid is None:
                return False
            try:
                done, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                done, status = self.pid, 0
            if done == 0:
                return True
            self.exit_code = os.waitstatus_to_exitcode(status)
            self._release()
            return False

    def _release(self) -> None:
        with self.lock:
            fd, self.pid, self.fd = self.fd, None, None
            self.conversation_thread = None
        if self.reader is not None:
            self.reader.join(timeout=2)
            self.reader = None
        if fd is not None:
            with suppress(OSError):
                os.close(fd)

    def ready(self) -> bool:
        with self.lifecycle:
            return (
                self.enabled and self.running() and self.clock() - self.started_at >= READY_SECONDS
            )

    def voice_running(self) -> bool:
        unit = self.unit
        return unit is not None and any(in_unit(pid, unit) for pid in voice_pids())

    def open_voice(self) -> bool:
        with self.lifecycle:
            return (
                not self.switching
                and self.ready()
                and (self.remote is None or self.conversation_thread is not None)
                and self._command(OPEN_VOICE)
            )

    def selected_conversation(self) -> str | None:
        """Bind the remote follower to this TUI's chat before allowing voice to open."""
        if self.conversation_thread is not None:
            return self.conversation_thread
        if not self.ready() or not self.conversation_lock.acquire(blocking=False):
            return None
        try:
            thread = self._selected_thread(self.clock() + 2.0)
            if thread is not None and not self._switch_aborted():
                self.conversation_thread = thread
            return self.conversation_thread
        finally:
            self.conversation_lock.release()

    def close_voice(self) -> None:
        # Cancellation is visible before waiting for a command's short submission lock.
        self.switch_cancel.set()
        self._close_voice()

    def _close_voice(self) -> None:
        with self.lifecycle:
            if not self.voice_running():
                # A previous /voice can still be queued while no helper exists. End that
                # terminal so it cannot open the microphone after this close request.
                self._stop_service()
                return
            self._command(CLOSE_VOICE)
            if not wait_until(lambda: not self.voice_running(), VOICE_CLOSE_SECONDS):
                self.log("Voice did not close; stopping its owned Codex service.")
                self._stop_service()

    def _switch_aborted(self) -> bool:
        return self.switch_cancel.is_set() or not self.enabled or not self.running()

    def _switch_command(self, command: bytes) -> bool:
        with self.lifecycle:
            return not self._switch_aborted() and self._command(command)

    def _selected_thread(self, deadline: float) -> str | None:
        """Read Codex's selected session without changing chat names or sending a turn."""
        probe = SessionStatus()
        with self.lock:
            self.status_probe = probe
        try:
            if not self._switch_command(b"/status"):
                return None
            until = min(deadline, self.clock() + 2.0)
            while not self._switch_aborted() and self.clock() < until:
                if probe.updated.wait(min(0.05, max(0.0, until - self.clock()))):
                    # A render may include older status cards; use the last complete field
                    # in the frame rather than the first UUID encountered by the reader.
                    self.pause(0.05)
                    return probe.thread
            return None
        finally:
            with self.lock:
                if self.status_probe is probe:
                    self.status_probe = None

    def _restore_voice(self) -> bool:
        with self.lifecycle:
            if self._switch_aborted() or not self._command(OPEN_VOICE):
                return False
        started = wait_until(
            lambda: self._switch_aborted() or self.voice_running(), VOICE_REOPEN_SECONDS
        )
        if self._switch_aborted():
            return False
        if started and self.voice_running():
            return True
        # Cancel a queued /voice as well as an unresponsive helper.
        self.close_voice()
        self.log("Voice did not reopen after changing conversations. Tap left to try again.")
        return False

    def new_conversation(self, connect: Callable[[], Any]) -> str | None:
        """Select a confirmed fresh chat, restoring voice only if it was already listening.

        Server waits never hold the lifecycle lock: a left tap or app shutdown can cancel
        the switch immediately. The existing service and saved conversations stay in place.
        """
        from .conversations import ConversationSwitch

        if not self.conversation_lock.acquire(blocking=False):
            return None
        try:
            with self.lifecycle:
                if not self.ready():
                    return None
                self.switch_cancel.clear()
                self.switching = True
            with connect() as connection:
                switch = ConversationSwitch(
                    connection,
                    self._switch_command,
                    selected_thread=self._selected_thread,
                    clock=self.clock,
                    pause=self.pause,
                    cancelled=self._switch_aborted,
                )
                if not switch.prepare():
                    self.log("Codex is busy. Tap right after the current turn finishes.")
                    return None
                self.conversation_thread = switch.original_thread
                was_listening = self.voice_running()
                if self._switch_aborted():
                    return None
                if was_listening:
                    self._close_voice()
                if self._switch_aborted():
                    return None
                try:
                    thread = switch.start()
                except Exception:
                    if not self._switch_aborted():
                        # Reopening after a failed or delayed switch requires an acknowledged
                        # return to the old chat, not a guessed delay between slash commands.
                        self.conversation_thread = switch.rollback()
                        if was_listening:
                            self._restore_voice()
                    raise
                self.conversation_thread = thread
                if was_listening and not self._restore_voice():
                    return None
                return None if self._switch_aborted() else thread
        except Exception as exc:
            # ConversationSwitch errors are fixed lifecycle descriptions, never server payloads.
            reason = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
            self.log(f"Could not change conversations: {reason}")
            return None
        finally:
            self.switching = False
            self.conversation_lock.release()

    def keep_alive(self) -> None:
        with self.lifecycle:
            if not self.enabled or self.switching:
                return
            now = self.clock()
            if self.running():
                if now - self.started_at > STABLE_SECONDS:
                    self.failures = 0
                return
            if self.retry_at is None:
                delay = RESTART_SECONDS[min(self.failures, len(RESTART_SECONDS) - 1)]
                self.failures += 1
                self.retry_at = now + delay
                self.log(f"Codex exited (code {self.exit_code}); restarting in {delay:.0f}s.")
            elif now >= self.retry_at:
                self.retry_at = None
                self.start()

    def _stop_service(self) -> None:
        # Revoking the lease also handles stop racing service startup or a failed user bus.
        if self.lease is not None:
            self.lease.unlink(missing_ok=True)
        if self.unit is not None:
            # Only the unit whose random name we generated is ever stopped.
            with suppress(OSError, subprocess.SubprocessError):
                subprocess.run(
                    ["systemctl", "--user", "stop", self.unit],
                    env=self.env,
                    capture_output=True,
                    timeout=TERMINATE_SECONDS + 5,
                    check=False,
                )
            if not wait_until(lambda: not self.owned_pids(), TERMINATE_SECONDS + 1):
                raise RuntimeError("Could not stop the owned Codex service.")
        if not wait_until(lambda: not self.running(), TERMINATE_SECONDS) and self.pid is not None:
            # This is our still-unreaped PTY bridge child, never an arbitrary process.
            with suppress(ProcessLookupError):
                os.kill(self.pid, signal.SIGKILL)
            wait_until(lambda: not self.running(), TERMINATE_SECONDS)
        self.unit = None
        if self.lease is not None:
            with suppress(OSError):
                self.lease.parent.rmdir()
            self.lease = None

    def owned_pids(self) -> list[int]:
        unit = self.unit
        return [] if unit is None else [pid for pid, _, _ in own_processes() if in_unit(pid, unit)]

    def stop(self) -> None:
        self.switch_cancel.set()
        with self.lifecycle:
            self.enabled = False
            self._command(CLOSE_VOICE)
            wait_until(lambda: not self.voice_running(), VOICE_CLOSE_SECONDS)
            self._stop_service()


def shutdown(terminal: CodexTerminal, log: Log = print) -> list[int]:
    """Stop only this app's service; its background server is in the same cgroup."""
    terminal.stop()
    survivors = terminal.owned_pids()
    if survivors:
        log(f"Could not stop owned Codex processes {survivors}.")
    return survivors


def main() -> None:
    if len(sys.argv) < 6 or sys.argv[1] != "--supervise":
        raise SystemExit("Voice is started by the Reachy app; the standalone service is obsolete.")
    raise SystemExit(supervise(int(sys.argv[2]), sys.argv[3], Path(sys.argv[4]), sys.argv[5:]))


if __name__ == "__main__":
    main()
