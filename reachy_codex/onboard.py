"""Reachy's side of Codex, running on the robot as a Pollen app: Codex is on exactly while it runs.

The app starts Codex's terminal app as its own child (``voicehost``) and turns everything Codex
runs on the robot off again on every way out: the app stopped from the dashboard, the robot put
to sleep or powered off from the control app (which stops the daemon without stopping apps),
another app taking over, or a crash (the kernel then kills Codex's terminal app with it).

While it runs:

- Tapping either antenna opens voice, or closes it when open. Voice closes on its own after five
  quiet minutes. Nothing else ever opens the microphone.
- The robot shows whether it is listening, following the process that holds the microphone:
  head up and antennas raised with a rising chime while listening, head lowered and antennas
  folded halfway with a falling chime when the microphone closes, asleep when Codex is off.
- It follows Codex's background server the way any Codex client does (WebSocket over its private
  Unix socket) and maps what happens to Pollen's recorded gestures: fixed moments (you start
  talking, work is handed to the agent, a tool runs, the agent needs you, the turn ends) each play
  one recording immediately; the tone of what the voice says picks an expression as the words
  arrive, while the robot is otherwise still and at most once every few seconds.

It never answers approval requests, never sends prompts, never stores transcripts, and is the only
motion owner on the robot while it runs. Pollen's app manager runs it through
``reachy_codex.main:ReachyCodex``; motion goes through the Reachy Mini SDK.
"""

from __future__ import annotations

import json
import math
import os
import re
import subprocess
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any, Protocol
from urllib.request import urlopen

import numpy as np

from .catalog import INTENTS
from .motion import MotionController

APP_NAME = "reachy_codex"
DAEMON_API = "http://127.0.0.1:8000/api"
POLL_SECONDS = 3.0
TONE_INTERVAL_SECONDS = 3.0
RECONNECT_MAX_SECONDS = 20.0
ANNOUNCEMENT_LIMIT = 5
WATCH_SECONDS = 0.5  # how often the robot's state and the microphone are checked
WATCH_MISSES = 2  # consecutive bad readings before Codex is turned off
VOICE_IDLE_SECONDS = 300.0
VOICE_START_SECONDS = 15.0  # a tap that has not opened the microphone by then failed
VOICE_PROBE_SECONDS = 5.0
# Pollen's antenna touch, measured against where the antenna is told to be: a push of about 14
# degrees; it re-arms once the antenna is back within about 6 degrees.
ANTENNA_POLL_SECONDS = 0.05
ANTENNA_PRESS_RAD = 0.25
ANTENNA_RELEASE_RAD = 0.10
ANTENNA_MOTION_RAD = 0.02  # a commanded change this large between readings is the robot moving
ANTENNA_SETTLE_SECONDS = 0.5  # readings this soon after commanded motion are ignored
ANTENNA_COOLDOWN_SECONDS = 1.0
ANTENNA_NOTICE_RAD = 0.08
ANTENNA_NOTICE_SECONDS = 2.0
ANTENNA_STATE = (
    "/state/full?with_control_mode=false&with_head_pose=false&with_body_yaw=false"
    "&with_antenna_positions=true&with_target_antenna_positions=true"
)
VOICE_GREETING = "Say a short, friendly hello and that you are listening."
POSE_SECONDS = 0.8
STARTUP_WAKE_SECONDS = 1.5
MOTOR_ENABLE_SECONDS = 2.0
# Chimes go to Pollen's shared playback route, the one Codex's voice uses. Never PipeWire: it
# would take the sound card for itself and silence Codex.
SPEAKER = "reachymini_audio_sink"
CHIMES = {
    "open": (659.25, 880.0),
    "close": (880.0, 587.33),
    "new": (1046.5, 783.99, 1046.5),
    "error": (392.0, 293.66),
}
CHIME_RATE = 16000


@dataclass(frozen=True)
class Pose:
    """A posture held between gestures; positive pitch lowers the head."""

    name: str
    pitch_degrees: float
    antennas: tuple[float, float]


LISTENING_POSE = Pose("listening", 0.0, (-0.1745, 0.1745))  # Pollen's awake pose: antennas up
RESTING_POSE = Pose("resting", 12.0, (-1.0, 1.0))  # head lowered, antennas folded halfway

LISTENING = "attentive1"  # you started talking
ON_IT = "enthusiastic1"  # work handed to the agent, or a turn started
WORKING = "enthusiastic2"  # a tool is running (repeats coalesce in the motion controller)
NEEDS_YOU = "inquiring3"  # waiting on your approval or answer
YOUR_TURN = "success2"  # the agent's turn ended; not a claim that the task succeeded
FAILED = "oops1"  # the agent's turn failed

TOOL_ITEMS = frozenset(
    {
        "commandExecution",
        "fileChange",
        "mcpToolCall",
        "dynamicToolCall",
        "webSearch",
        "collabAgentToolCall",
        "imageGeneration",
    }
)
WAITING_FLAGS = frozenset({"waitingOnApproval", "waitingOnUserInput"})
SENTENCE_END = re.compile(r"[.!?]\s*$")

# Ordered: the first matching rule wins, so apologies and problems beat generic positivity.
TONE_RULES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (intent, re.compile(pattern, re.IGNORECASE))
    for intent, pattern in (
        ("oops", r"\b(sorry|oops|my (bad|mistake)|apologi[sz]e)"),
        (
            "concern",
            r"\b(problem|error|fail(ed|ing|ure)?|broken|careful|warning|risk|unfortunately)",
        ),
        ("celebrate", r"\b(all set|it works|passed|shipped|nailed it|success(ful)?)\b"),
        ("grateful", r"\b(thank(s| you)|appreciate)"),
        ("amused", r"\b(haha|ha ha|funny|hilarious|lol)\b"),
        ("surprised", r"\b(wow|whoa|surpris\w*|unexpected)"),
        ("confused", r"\b(not sure|unclear|confus\w*|no idea|don't understand)"),
        ("thinking", r"\b(let me (think|check|look|see)|hmm+|looking into|one (moment|sec))\b"),
        ("calm", r"\b(no worries|take your time|no rush)\b"),
        ("happy", r"\b(great|awesome|glad|nice|love|excellent|perfect)\b"),
        ("acknowledge", r"\b(got it|sure|okay|will do|on it|sounds good|understood|of course)\b"),
    )
)


class Motion(Protocol):
    def express(self, cue: str) -> dict[str, Any]: ...

    def event(self, recording: str) -> dict[str, Any]: ...

    def cancel(self) -> None: ...

    def snapshot(self) -> dict[str, Any]: ...


class Posture(Protocol):
    def rest(self, pose: Pose) -> None: ...


class Voice(Protocol):
    def open_voice(self) -> bool: ...

    def close_voice(self) -> None: ...


class ConversationHost(Voice, Protocol):
    conversation_thread: str | None

    def voice_running(self) -> bool: ...

    def new_conversation(self, connect: Callable[[], Any]) -> str | None: ...


class Connection(Protocol):
    def send(self, message: str) -> None: ...

    def recv(self, timeout: float | None = None) -> str | bytes: ...


def classify(text: str) -> str | None:
    """The expression intent a sentence calls for, or None when nothing stands out."""
    for intent, pattern in TONE_RULES:
        if pattern.search(text):
            return intent
    return None


class Expressions:
    """Decides which gesture, if any, each Codex notification calls for."""

    def __init__(
        self,
        motion: Motion,
        clock: Callable[[], float] = monotonic,
        log: Callable[[str], None] = print,
    ) -> None:
        self.motion, self.clock, self.log = motion, clock, log
        self.sentences: dict[str, str] = {}
        self.toned: dict[str, bool] = {}
        self.waiting: dict[str, bool] = {}
        self.variants: dict[str, int] = {}
        self.last_tone = -float("inf")

    def handle(self, method: str, params: dict[str, Any]) -> str | None:
        """React to one notification; returns the recording requested, if any."""
        thread = str(params.get("threadId", ""))
        raw_item = params.get("item")
        item: dict[str, Any] = raw_item if isinstance(raw_item, dict) else {}
        if method == "thread/realtime/started":
            self.log("voice session started")
        elif method == "thread/realtime/error":
            self.log(f"voice session error: {str(params.get('message', ''))[:200]}")
        elif method == "thread/realtime/closed":
            self.log(
                f"voice session closed: {str(params.get('reason') or 'no reason given')[:200]}"
            )
        if method == "thread/realtime/item/started" and item.get("role") == "user":
            return self._event(LISTENING, method)
        if method == "thread/realtime/itemAdded" and item.get("type") == "handoff_request":
            return self._event(ON_IT, method)
        if method == "turn/started":
            return self._event(ON_IT, method)
        if method == "item/started" and item.get("type") in TOOL_ITEMS:
            if item.get("type") == "mcpToolCall" and str(item.get("server", "")) == "reachy":
                return None
            return self._event(WORKING, method)
        if method == "thread/status/changed":
            return self._status(thread, params.get("status"))
        if method == "turn/completed":
            return self._completed(params.get("turn"))
        if method == "thread/realtime/transcript/delta" and params.get("role") == "assistant":
            return self._spoken(thread, str(params.get("delta", "")))
        if method == "thread/realtime/transcript/done" and params.get("role") == "assistant":
            return self._sentence_end(thread)
        return None

    def _event(self, recording: str, reason: str) -> str:
        result = self.motion.event(recording)
        self.log(f"{reason} -> {recording} ({'queued' if result.get('accepted') else 'coalesced'})")
        return recording

    def _status(self, thread: str, status: Any) -> str | None:
        flags = status.get("activeFlags", []) if isinstance(status, dict) else []
        waiting = bool(WAITING_FLAGS.intersection(flags))
        was_waiting = self.waiting.get(thread, False)
        self.waiting[thread] = waiting
        return self._event(NEEDS_YOU, "waiting on you") if waiting and not was_waiting else None

    def _completed(self, turn: Any) -> str | None:
        status = turn.get("status") if isinstance(turn, dict) else None
        if status == "interrupted":
            self.motion.cancel()
            self.log("turn interrupted -> gesture cancelled")
            return None
        return self._event(FAILED if status == "failed" else YOUR_TURN, f"turn {status}")

    def _spoken(self, thread: str, delta: str) -> str | None:
        sentence = self.sentences.get(thread, "") + delta
        self.sentences[thread] = sentence
        recording = None
        if not self.toned.get(thread):
            intent = classify(sentence)
            if intent is not None:
                recording = self._tone(thread, intent)
        if SENTENCE_END.search(delta):
            recording = recording or self._sentence_end(thread)
        return recording

    def _sentence_end(self, thread: str) -> str | None:
        sentence = self.sentences.pop(thread, "").strip()
        toned = self.toned.pop(thread, False)
        if not toned and sentence.endswith("?"):
            return self._tone(thread, "curious")
        return None

    def _tone(self, thread: str, intent: str) -> str | None:
        """Play an expression only while nothing else is moving, and not too often."""
        self.toned[thread] = True
        now = self.clock()
        state = self.motion.snapshot()
        if (
            now - self.last_tone < TONE_INTERVAL_SECONDS
            or state.get("active")
            or state.get("pending")
        ):
            return None
        choices = INTENTS[intent]
        variant = self.variants.get(intent, 0)
        self.variants[intent] = variant + 1
        recording = choices[variant % len(choices)]
        self.last_tone = now
        result = self.motion.express(recording)
        self.log(
            f"tone {intent} -> {recording} ({'queued' if result.get('accepted') else 'skipped'})"
        )
        return recording


class Announcer:
    """Speak only in the selected voice session; discard results from superseded sessions."""

    def __init__(self, limit: int = ANNOUNCEMENT_LIMIT) -> None:
        self.lock = Lock()
        self.queue: deque[str] = deque(maxlen=limit)
        self.voice_thread: str | None = None
        self.expected_thread: str | None = None
        self.active = True
        self.generation = 0

    def reset(
        self,
        thread: str | None = None,
        *,
        active: bool = False,
        only_generation: int | None = None,
    ) -> int | None:
        """Invalidate queued/in-flight speech, optionally only if this request still owns it."""
        with self.lock:
            if only_generation is not None and only_generation != self.generation:
                return None
            self.generation += 1
            self.expected_thread, self.active, self.voice_thread = thread, active, None
            self.queue.clear()
            return self.generation

    def _accepts(self, thread: str) -> bool:
        return self.active and (self.expected_thread is None or thread == self.expected_thread)

    def accepts(self, thread: str) -> bool:
        with self.lock:
            return self._accepts(thread)

    def current(self, generation: int, thread: str) -> bool:
        with self.lock:
            return generation == self.generation and self._accepts(thread)

    def announce(self, text: str) -> None:
        with self.lock:
            self.queue.append(text)

    def announce_current(self, generation: int, thread: str, text: str) -> None:
        with self.lock:
            if generation == self.generation and self._accepts(thread):
                self.queue.append(text)

    def observe(self, method: str, params: dict[str, Any]) -> None:
        if not method.startswith("thread/realtime/"):
            return
        thread = str(params.get("threadId", ""))
        with self.lock:
            if not thread or not self._accepts(thread):
                return
            if method in ("thread/realtime/closed", "thread/realtime/error"):
                if thread == self.voice_thread:
                    self.voice_thread = None
            else:
                self.voice_thread = thread

    def deliveries(self) -> list[tuple[int, str, str]]:
        with self.lock:
            if self.voice_thread is None or not self._accepts(self.voice_thread):
                return []
            due = [(self.generation, self.voice_thread, text) for text in self.queue]
            self.queue.clear()
            return due

    def due(self) -> list[tuple[str, str]]:
        return [(thread, text) for _, thread, text in self.deliveries()]

    def pending(self) -> bool:
        with self.lock:
            return bool(self.queue)

    def withdraw(self, text: str) -> None:
        with self.lock:
            if text in self.queue:
                self.queue.remove(text)

    def take_for(self, thread: str) -> tuple[int, str] | None:
        with self.lock:
            if not self._accepts(thread) or not self.queue:
                return None
            return self.generation, self.queue.popleft()

    def delivered(self, generation: int, thread: str, text: str, success: bool) -> None:
        with self.lock:
            if generation != self.generation or not self._accepts(thread):
                return
            if success:
                self.voice_thread = thread
            else:
                self.queue.appendleft(text)
                if self.voice_thread == thread:
                    self.voice_thread = None

    def voice_live(self, thread: str) -> None:
        with self.lock:
            if self._accepts(thread):
                self.voice_thread = thread

    def voice_closed(self) -> None:
        self.reset(self.expected_thread)


class VoiceKeeper:
    """Closes voice after a quiet stretch and notices a requested voice session that never came up.

    It never opens voice: only an antenna tap does. Voice uses the account's realtime allowance,
    so it is not left open, but it is never closed while the agent still works on a turn.
    """

    def __init__(
        self,
        announcer: Announcer,
        close_voice: Callable[[], None],
        voice_running: Callable[[], bool],
        clock: Callable[[], float] = monotonic,
        log: Callable[[str], None] = print,
        idle_seconds: float = VOICE_IDLE_SECONDS,
    ) -> None:
        self.announcer, self.close_voice, self.voice_running = announcer, close_voice, voice_running
        self.clock, self.log, self.idle_seconds = clock, log, idle_seconds
        self.last_activity = clock()
        self.busy: set[str] = set()
        self.start_requested_at: float | None = None
        self.last_probe = -float("inf")
        self.switching = False

    def observe(self, method: str, params: dict[str, Any]) -> None:
        thread = str(params.get("threadId", ""))
        expected = self.announcer.expected_thread
        if expected is not None and thread and thread != expected:
            return
        if method == "turn/started":
            self.busy.add(thread)
        elif method in ("turn/completed", "thread/closed"):
            self.busy.discard(thread)
        if method.startswith(("thread/realtime/", "turn/", "item/")):
            self.last_activity = self.clock()

    def expect_voice(self) -> None:
        """Voice was just opened by an antenna tap: find its conversation to greet in."""
        self.start_requested_at = self.last_activity = self.clock()

    def forget_voice(self) -> None:
        self.start_requested_at = None
        self.announcer.voice_closed()

    def tick(self) -> None:
        if self.switching:
            return
        now = self.clock()
        if self.voice_running():
            if self.announcer.voice_thread is not None:
                self.start_requested_at = None
            if not self.busy and now - self.last_activity > self.idle_seconds:
                self.close_voice()
                self.forget_voice()
                self.last_activity = now
                self.log("Voice was quiet for five minutes: closing it.")
            return
        if (
            self.start_requested_at is not None
            and now - self.start_requested_at > VOICE_START_SECONDS
        ):
            self.close_voice()
            self.forget_voice()
            self.announcer.withdraw(VOICE_GREETING)
            self.log("Voice did not start. Tap the left antenna to try again.")

    def waiting_for_voice(self) -> bool:
        return (
            not self.switching
            and self.announcer.voice_thread is None
            and self.start_requested_at is not None
        )

    def probe_due(self) -> bool:
        """Whether to try speaking into a conversation whose voice may have just opened."""
        now = self.clock()
        if not self.waiting_for_voice() or not self.announcer.pending():
            return False
        if now - self.last_probe < VOICE_PROBE_SECONDS:
            return False
        self.last_probe = now
        return True


Pair = tuple[float, float]


class AntennaPress:
    """Pollen's antenna touch, measured against where the antenna is told to be.

    A push moves an antenna away from its commanded position. Readings while the robot itself moves
    the antennas (a gesture or a posture change), and shortly after, are ignored, so a tap counts
    whatever pose the antennas hold, including between and after gestures.
    """

    def __init__(self, clock: Callable[[], float] = monotonic) -> None:
        self.clock = clock
        self.target: Pair | None = None
        self.quiet_until = -float("inf")
        self.armed = [False, False]
        self.deviation = 0.0
        self.blocked = False

    def reset(self) -> None:
        self.target, self.armed, self.deviation = None, [False, False], 0.0
        self.blocked = True

    def update(self, present: Pair, target: Pair) -> str | None:
        """Return the robot's side; the SDK reports positions in right, left order."""
        now = self.clock()
        self.blocked = False
        if self.target is not None and _distance(target, self.target) > ANTENNA_MOTION_RAD:
            self.quiet_until = now + ANTENNA_SETTLE_SECONDS
        self.target = target
        if now < self.quiet_until:
            self.armed, self.deviation, self.blocked = [False, False], 0.0, True
            return None
        deviations = [abs(a - b) for a, b in zip(present, target, strict=True)]
        self.deviation = max(deviations)
        if all(distance >= ANTENNA_PRESS_RAD for distance in deviations):
            self.armed, self.blocked = [False, False], True
            return None
        pressed = None
        for index, distance in enumerate(deviations):
            if not self.armed[index]:
                self.armed[index] = distance <= ANTENNA_RELEASE_RAD
            elif distance >= ANTENNA_PRESS_RAD:
                self.armed[index] = False
                pressed = "right" if index == 0 else "left"
        return pressed


def _distance(first: Pair, second: Pair) -> float:
    return max(abs(a - b) for a, b in zip(first, second, strict=True))


class AntennaToggle:
    """Left tap toggles voice; right tap requests a new conversation.

    The robot answers a tap through ``Presence`` once the microphone actually opens or closes.
    """

    def __init__(
        self,
        read_antennas: Callable[[], tuple[Pair, Pair] | None],
        voice: Voice,
        keeper: VoiceKeeper,
        announcer: Announcer,
        voice_running: Callable[[], bool],
        clock: Callable[[], float] = monotonic,
        log: Callable[[str], None] = print,
        on_new_conversation: Callable[[], bool] | None = None,
    ) -> None:
        self.read_antennas, self.voice, self.keeper = read_antennas, voice, keeper
        self.announcer, self.voice_running, self.clock, self.log = (
            announcer,
            voice_running,
            clock,
            log,
        )
        self.press = AntennaPress(clock)
        self.on_new_conversation = on_new_conversation
        self.right_quiet_until = -float("inf")
        self.quiet_until = -float("inf")
        self.next_notice = -float("inf")
        self.last_error = ""

    def poll(self) -> str | None:
        """Read once; return ``start``, ``stop`` or an accepted ``new`` conversation request."""
        reading = self.read_antennas()
        now = self.clock()
        if reading is None or now < self.quiet_until:
            self.press.reset()
            return None
        pressed = self.press.update(*reading)
        if self.press.blocked:
            return None
        if not pressed and self.press.deviation >= ANTENNA_NOTICE_RAD and now >= self.next_notice:
            self.next_notice = now + ANTENNA_NOTICE_SECONDS
            self.log(
                f"Antenna moved {self.press.deviation:.2f} rad; a tap needs {ANTENNA_PRESS_RAD}."
            )
        if pressed == "left":
            return self.toggle()
        if pressed == "right":
            if now < self.right_quiet_until:
                return None
            self.right_quiet_until = now + ANTENNA_COOLDOWN_SECONDS
            if self.on_new_conversation is not None and self.on_new_conversation():
                self.log("Right antenna tap: requesting a new conversation.")
                return "new"
            self.log("Right antenna tap: could not start a new conversation.")
        return None

    def toggle(self) -> str | None:
        self.quiet_until = self.clock() + ANTENNA_COOLDOWN_SECONDS
        if (
            self.keeper.switching
            or self.voice_running()
            or self.keeper.start_requested_at is not None
        ):
            # Invalidate speech before close_voice can block waiting for a helper to exit.
            # A switch worker may finish as soon as close signals its cancellation.
            self.keeper.forget_voice()
            self.voice.close_voice()
            self.announcer.withdraw(VOICE_GREETING)
            self.log("Left antenna tap: closing voice.")
            return "stop"
        if not self.voice.open_voice():
            self.log("Left antenna tap: Codex is still starting. Tap again in a few seconds.")
            return None
        self.announcer.reset(getattr(self.voice, "conversation_thread", None), active=True)
        self.keeper.expect_voice()
        self.announcer.announce(VOICE_GREETING)
        self.log("Left antenna tap: opening voice.")
        return "start"

    def run(self, stop: Event) -> None:
        while not stop.is_set():
            try:
                self.poll()
                self.last_error = ""
            except Exception as exc:
                self.press.reset()
                if str(exc) != self.last_error:
                    self.last_error = str(exc)
                    self.log(f"Antenna control failed: {exc}")
            stop.wait(ANTENNA_POLL_SECONDS)


def head_pose(pitch_degrees: float) -> np.ndarray:
    """A level head turned by ``pitch_degrees`` about its side axis, as Pollen's SDK builds it."""
    angle = math.radians(pitch_degrees)
    pose = np.eye(4)
    pose[:3, :3] = [
        [math.cos(angle), 0.0, math.sin(angle)],
        [0.0, 1.0, 0.0],
        [-math.sin(angle), 0.0, math.cos(angle)],
    ]
    return pose


class SdkMotion(MotionController):
    """One motion worker: bounded silent uploads, then the current microphone posture.

    Recorded gestures use the pinned catalog and cancel only their own upload ID. Posture changes
    run on that same worker, so an SDK posture never competes with an uploaded gesture.
    """

    def __init__(self, mini: Any, log: Callable[[str], None] = print) -> None:
        super().__init__(
            "localhost", emit=lambda event, **fields: log(str(fields.get("message", event)))
        )
        self.mini, self.log = mini, log
        self.pose: Pose | None = None
        self.settled = True

    def rest(self, pose: Pose) -> None:
        with self.lock:
            self.pose, self.settled = pose, False

    def _next(self, now: float) -> tuple[str, int] | None:
        request = super()._next(now)
        if request:
            with self.lock:
                self.settled = False
        elif not self.stopping.is_set():
            self._settle()
        return request

    def _settle(self) -> None:
        with self.lock:
            if (
                self.settled
                or self.pose is None
                or self.pending is not None
                or self.active is not None
            ):
                return
            pose, self.settled = self.pose, True
        try:
            self.mini.goto_target(
                head=head_pose(pose.pitch_degrees),
                antennas=list(pose.antennas),
                duration=POSE_SECONDS,
            )
        except Exception as exc:
            self.log(f"Could not hold the {pose.name} pose: {exc}")


def chime_samples(notes: Iterable[float], rate: int = CHIME_RATE) -> bytes:
    """Short soft tones as 16-bit stereo PCM, faded in and out so they do not click."""
    parts = []
    for frequency in notes:
        t = np.arange(int(rate * 0.11)) / rate
        fade = np.minimum(1.0, np.minimum(t, t[-1] - t) / 0.01)
        parts += [0.3 * np.sin(2 * np.pi * frequency * t) * fade, np.zeros(int(rate * 0.03))]
    mono = (np.concatenate(parts) * 32767).astype("<i2")
    return np.repeat(mono, 2).tobytes()


class Chime:
    """Plays listening and conversation feedback on Reachy's speaker without blocking."""

    def __init__(
        self, run: Callable[..., Any] = subprocess.run, log: Callable[[str], None] = print
    ) -> None:
        self.run, self.log = run, log
        self.lock = Lock()

    def __call__(self, name: str) -> None:
        Thread(target=self.play, args=(name,), daemon=True).start()

    def play(self, name: str) -> None:
        """Finish one cue before the next; switch workers can wait before greeting."""
        with self.lock:
            self._play(chime_samples(CHIMES[name]))

    def _play(self, samples: bytes) -> None:
        command = ["aplay", "-q", "-D", SPEAKER, "-t", "raw", "-f", "S16_LE"]
        command += ["-r", str(CHIME_RATE), "-c", "2"]
        try:
            result = self.run(command, input=samples, capture_output=True, timeout=5, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            self.log(f"Chime failed: {exc}")
            return
        if result.returncode != 0:
            self.log(f"Chime failed: {result.stderr.decode(errors='replace').strip()[-200:]}")


class Presence:
    """Shows whether Reachy is listening, following the process that holds the microphone.

    Listening: head up, antennas raised, a rising chime. Not listening: head lowered, antennas
    folded halfway, a falling chime. The first call only sets the pose, silently.
    """

    def __init__(
        self, motion: Posture, chime: Callable[[str], None], log: Callable[[str], None] = print
    ) -> None:
        self.motion, self.chime, self.log = motion, chime, log
        self.listening: bool | None = None
        self.switching = False
        self.switch_origin: bool | None = None

    def update(self, listening: bool, *, switching: bool = False) -> None:
        was_switching = self.switching
        if switching and not was_switching:
            self.switch_origin = self.listening
        self.switching = switching
        changed, first = listening != self.listening, self.listening is None
        self.listening = listening
        if changed:
            self.motion.rest(LISTENING_POSE if listening else RESTING_POSE)
            if listening:
                self.log("Voice ON: Reachy is listening. Tap the left antenna to stop.")
            else:
                self.log("Voice OFF: the microphone is closed. Tap the left antenna to talk.")
        if switching:
            return
        if was_switching:
            # A successful switch retains the original mic state. A left tap or failed
            # reopen can instead leave it closed: announce that once suppression ends.
            changed = self.switch_origin is not None and listening != self.switch_origin
            self.switch_origin = None
        if changed and (listening or not first):
            self.chime("open" if listening else "close")


class RobotWatch:
    """Whether Codex may keep running: the daemon is up, the robot awake, and this app current.

    Every failure turns Codex off: the robot put to sleep, the control app's power-off (which stops
    the daemon without stopping apps), the daemon gone, or another app taking over.
    """

    def __init__(self, fetch: Callable[[str], Any], app: str = APP_NAME) -> None:
        self.fetch, self.app = fetch, app
        self.misses = 0
        self.asleep = 0

    def check(self) -> str | None:
        """None while all is well, else why Codex must stop."""
        try:
            daemon, current = self._read()
        except Exception:
            self.misses += 1
            return "Reachy's daemon stopped answering" if self.misses >= WATCH_MISSES else None
        self.misses = 0
        if daemon.get("state") != "running":
            return f"Reachy's daemon is {daemon.get('state')}"
        backend = daemon.get("backend_status") or {}
        if not backend.get("ready"):
            return "Reachy's motors are not ready"
        self.asleep = self.asleep + 1 if backend.get("motor_control_mode") == "disabled" else 0
        if self.asleep >= WATCH_MISSES:
            return "Reachy went to sleep"
        if (current.get("info") or {}).get("name") != self.app:
            return "Another app took over Reachy"
        if current.get("state") not in ("starting", "running"):
            return "Reachy's app is stopping"
        return None

    def startup_mode(self, stop: Event) -> str:
        """Require a confirmed live daemon and this starting/running app before waking it."""
        if stop.is_set():
            raise RuntimeError("Reachy's app stopped before Codex could start.")
        try:
            daemon, current = self._read()
        except Exception as exc:
            raise RuntimeError("Reachy's daemon is unavailable; Codex cannot start.") from exc
        backend = daemon.get("backend_status") or {}
        mode = backend.get("motor_control_mode")
        if (
            stop.is_set()
            or daemon.get("state") != "running"
            or not backend.get("ready")
            or (current.get("info") or {}).get("name") != self.app
            or current.get("state") not in ("starting", "running")
            or mode not in ("enabled", "disabled")
        ):
            raise RuntimeError("Reachy must be ready and running this app before Codex can start.")
        return str(mode)

    def prepare_start(self, mini: Any, stop: Event) -> None:
        """Wake only for this deliberate app start, before Codex or its motion worker exists.

        The pinned SDK backend sets every motor target to its measured position before enabling
        torque. Wait for that acknowledgement, then move smoothly and silently to the resting
        pose. Runtime sleep still stops the app; it never calls this startup path again.
        """
        if self.startup_mode(stop) == "enabled":
            return
        mini.enable_motors()
        deadline = monotonic() + MOTOR_ENABLE_SECONDS
        while self.startup_mode(stop) != "enabled":
            if monotonic() >= deadline:
                raise RuntimeError("Reachy's motors did not enable; Codex cannot start.")
            stop.wait(0.05)
        mini.goto_target(
            head=head_pose(RESTING_POSE.pitch_degrees),
            antennas=list(RESTING_POSE.antennas),
            duration=STARTUP_WAKE_SECONDS,
        )
        if self.startup_mode(stop) != "enabled":
            raise RuntimeError("Reachy went to sleep during startup; Codex will stay off.")

    def can_move(self) -> bool:
        """Whether this app may still put the robot to sleep: it is up, awake and still ours."""
        try:
            daemon, current = self._read()
        except Exception:
            return False
        backend = daemon.get("backend_status") or {}
        return (
            daemon.get("state") == "running"
            and bool(backend.get("ready"))
            and backend.get("motor_control_mode") == "enabled"
            and (current.get("info") or {}).get("name") == self.app
            and current.get("state") in ("starting", "running", "stopping")
        )

    def _read(self) -> tuple[dict[str, Any], dict[str, Any]]:
        return self.fetch("/daemon/status") or {}, self.fetch("/apps/current-app-status") or {}


def daemon_get(path: str, timeout: float = 1.0) -> Any:
    with urlopen(DAEMON_API + path, timeout=timeout) as response:
        return json.load(response)


def read_antennas(fetch: Callable[[str], Any] = daemon_get) -> tuple[Pair, Pair] | None:
    """(measured, commanded) antenna angles from the daemon."""
    state = fetch(ANTENNA_STATE) or {}
    present, target = state.get("antennas_position"), state.get("target_antennas_position")
    if not present or not target or len(present) != 2 or len(target) != 2:
        return None
    return (float(present[0]), float(present[1])), (float(target[0]), float(target[1]))


def find_server_socket(
    home: Path,
    runtime_dirs: Iterable[Path],
    is_socket: Callable[[Path], bool] = Path.is_socket,
) -> Path:
    """Codex's managed background server socket, else the newest per-user daemon socket."""
    managed = home / ".codex" / "app-server-control" / "app-server-control.sock"
    if is_socket(managed):
        return managed
    candidates = [
        path
        for directory in runtime_dirs
        if directory.is_dir()
        for path in directory.iterdir()
        if is_socket(path)
    ]
    if not candidates:
        raise FileNotFoundError("Codex's background server is not running on this machine.")
    return max(candidates, key=lambda path: path.stat().st_mtime)


def follow(
    connection: Connection,
    expressions: Expressions,
    stop: Event,
    clock: Callable[[], float] = monotonic,
    announcer: Announcer | None = None,
    keeper: VoiceKeeper | None = None,
    selected_thread: Callable[[], str | None] | None = None,
) -> None:
    """Subscribe to every loaded conversation and feed its notifications to ``expressions``.

    Due announcements are spoken through the live voice conversation; when voice was just opened
    and its conversation is not known yet, each subscribed conversation is tried in turn. Server
    requests (approvals, questions) are never answered here; the person answers them.
    """
    next_id = 1
    pending: dict[int, tuple[str, str]] = {}
    speech: dict[int, tuple[int, str]] = {}
    subscribed: set[str] = set()
    initialized = False
    next_poll = 0.0
    scoped_thread: str | None = None

    def request(method: str, params: dict[str, Any], thread: str = "") -> int:
        nonlocal next_id
        pending[next_id] = (method, thread)
        connection.send(json.dumps({"id": next_id, "method": method, "params": params}))
        next_id += 1
        return next_id - 1

    def speak(thread: str, text: str, generation: int) -> None:
        if announcer is None or not announcer.current(generation, thread):
            return
        params = {"threadId": thread, "text": text}
        speech[request("thread/realtime/appendSpeech", params, thread)] = (generation, text)

    def probe(thread: str) -> None:
        if announcer is not None and (delivery := announcer.take_for(thread)) is not None:
            generation, text = delivery
            speak(thread, text, generation)

    request(
        "initialize",
        {
            "clientInfo": {"name": "reachy_onboard", "title": "Reachy", "version": "0.1.0"},
            "capabilities": {"experimentalApi": True},
        },
    )
    while not stop.is_set():
        now = clock()
        if initialized and now >= next_poll:
            if selected_thread is None:
                request("thread/loaded/list", {})
            else:
                scoped_thread = selected_thread()
                for previous in subscribed - {scoped_thread}:
                    request("thread/unsubscribe", {"threadId": previous})
                subscribed.intersection_update({scoped_thread} if scoped_thread else set())
                if scoped_thread is not None and scoped_thread not in subscribed:
                    in_flight = {thread for _, thread in pending.values()}
                    if scoped_thread not in in_flight:
                        request(
                            "thread/resume",
                            {"threadId": scoped_thread, "excludeTurns": True},
                            scoped_thread,
                        )
            next_poll = now + POLL_SECONDS
        if initialized and announcer is not None:
            for generation, thread, text in announcer.deliveries():
                speak(thread, text, generation)
        if initialized and keeper is not None:
            keeper.tick()
            candidates = sorted(thread for thread in subscribed if keeper.announcer.accepts(thread))
            if candidates and keeper.probe_due():
                probe(candidates[int(now) % len(candidates)])
        try:
            message = json.loads(connection.recv(timeout=0.5))
        except TimeoutError:
            continue
        if not isinstance(message, dict):
            continue
        if "method" in message:
            if "id" not in message:
                raw = message.get("params")
                params: dict[str, Any] = raw if isinstance(raw, dict) else {}
                method = str(message["method"])
                if selected_thread is not None:
                    # Check again between polls: a chat switch invalidates old events at once.
                    current = selected_thread()
                    if current is None or params.get("threadId") != current:
                        continue
                if method == "thread/closed":
                    subscribed.discard(str(params.get("threadId", "")))
                if announcer is not None:
                    announcer.observe(method, params)
                if keeper is not None:
                    keeper.observe(method, params)
                expressions.handle(method, params)
            continue
        message_id = message.get("id", -1)
        method, thread = pending.pop(message_id, ("", ""))
        if method == "initialize":
            connection.send(json.dumps({"method": "initialized"}))
            initialized = True
        elif method == "thread/loaded/list":
            result = message.get("result") or {}
            in_flight = {thread for _, thread in pending.values()}
            for loaded in result.get("data", []):
                if loaded not in subscribed and loaded not in in_flight:
                    request("thread/resume", {"threadId": loaded, "excludeTurns": True}, loaded)
        elif method == "thread/resume" and "result" in message:
            if selected_thread is not None and thread != selected_thread():
                request("thread/unsubscribe", {"threadId": thread})
                continue
            subscribed.add(thread)
            if keeper is not None and keeper.waiting_for_voice():
                probe(thread)
        elif method == "thread/realtime/appendSpeech" and announcer is not None:
            delivery = speech.pop(message_id, None)
            if delivery is not None:
                generation, text = delivery
                announcer.delivered(generation, thread, text, "result" in message)


def connect_to_server() -> Any:
    from websockets.sync.client import unix_connect

    path = find_server_socket(Path.home(), [Path(f"/tmp/codex-daemon-{os.getuid()}")])
    return unix_connect(
        str(path), uri="ws://localhost/", max_size=2**24, open_timeout=5, close_timeout=1
    )


class ConversationControl:
    """Switch chats off the antenna thread so a left tap can always close voice."""

    def __init__(
        self,
        terminal: ConversationHost,
        keeper: VoiceKeeper,
        announcer: Announcer,
        chime: Callable[[str], None],
        stop: Event,
        connect: Callable[[], Any] = connect_to_server,
        log: Callable[[str], None] = print,
    ) -> None:
        self.terminal, self.keeper, self.announcer = terminal, keeper, announcer
        self.chime, self.stop, self.connect, self.log = chime, stop, connect, log
        self.lock = Lock()
        self.pending = False
        self.worker: Thread | None = None

    def request(self) -> bool:
        with self.lock:
            if self.stop.is_set() or self.pending or self.keeper.start_requested_at is not None:
                return False
            self.pending = self.keeper.switching = True
            previous_thread = self.announcer.expected_thread or self.announcer.voice_thread
            generation = self.announcer.reset()
            assert generation is not None
            self.worker = Thread(
                target=self._switch,
                args=(generation, previous_thread),
                name="reachy-conversation",
                daemon=True,
            )
            try:
                self.worker.start()
            except Exception:
                self.pending = self.keeper.switching = False
                self.announcer.reset(
                    self.terminal.conversation_thread or previous_thread,
                    active=self.terminal.voice_running(),
                )
                raise
            return True

    def _switch(self, generation: int, previous_thread: str | None) -> None:
        thread: str | None = None
        try:
            if not self.stop.is_set():
                thread = self.terminal.new_conversation(self.connect)
        except Exception as exc:
            self.log(f"Conversation switch failed ({type(exc).__name__}).")
        finally:
            try:
                active = not self.stop.is_set() and self.terminal.voice_running()
                current = self.terminal.conversation_thread or thread or previous_thread
                claimed = self.announcer.reset(current, active=active, only_generation=generation)
                # Closing voice while the worker ran invalidates this generation. Do not
                # resurrect its greeting, indicator or success sound after that left tap.
                if claimed is not None and not self.stop.is_set():
                    self.keeper.last_activity = self.keeper.clock()
                    if thread is not None:
                        self.keeper.busy.clear()
                    if active:
                        if current is not None:
                            self.announcer.voice_live(current)
                        else:
                            self.keeper.expect_voice()
                    self.chime("new" if thread is not None else "error")
                    if thread is not None and active and not self.stop.is_set():
                        self.announcer.announce_current(claimed, thread, VOICE_GREETING)
                    self.log(
                        "New conversation ready."
                        if thread is not None
                        else "Could not switch conversations."
                    )
            finally:
                with self.lock:
                    self.pending = self.keeper.switching = False

    def join(self) -> None:
        if self.worker is not None and self.worker.ident is not None:
            self.worker.join(timeout=1)


def run(
    motion: Motion,
    stop: Event,
    connect: Callable[[], Any] = connect_to_server,
    log: Callable[[str], None] = print,
    announcer: Announcer | None = None,
    keeper: VoiceKeeper | None = None,
    selected_thread: Callable[[], str | None] | None = None,
    disconnected: Callable[[], None] | None = None,
) -> None:
    """Follow Codex until stopped, reconnecting with capped backoff when its server goes away."""
    expressions = Expressions(motion, log=log)
    delay = 1.0
    while not stop.is_set():
        try:
            with connect() as connection:
                log("Following Codex on the configured host.")
                delay = 1.0
                follow(
                    connection,
                    expressions,
                    stop,
                    announcer=announcer,
                    keeper=keeper,
                    selected_thread=selected_thread,
                )
        except Exception as exc:
            if disconnected is not None:
                disconnected()
            log(f"Codex server unavailable ({type(exc).__name__}); retrying in {delay:.0f}s")
            stop.wait(delay)
            delay = min(delay * 2, RECONNECT_MAX_SECONDS)


def run_app(mini: Any, stop: Event, log: Callable[[str], None] = print) -> None:
    """Own Codex and motion for exactly the lifetime of this awake Pollen app."""
    from . import voicehost
    from .remote import load_remote
    from .robot import disable_liveliness

    if stop.is_set():
        return
    remote = load_remote()
    terminal = (
        voicehost.CodexTerminal(log=log)
        if remote is None
        else voicehost.CodexTerminal(log=log, remote=remote)
    )
    connect = connect_to_server if remote is None else remote.connect
    motion = SdkMotion(mini, log=log)
    watch = RobotWatch(daemon_get)
    workers: list[Thread] = []
    codex_stopped = False
    chime = Chime(log=log)
    presence = Presence(motion, chime, log)
    conversations: ConversationControl | None = None

    def disable_automatic_motion() -> None:
        try:
            disable_liveliness("localhost")
        except Exception as exc:
            log(f"Could not switch off automatic head motion: {exc}")

    try:
        # Validate ownership before changing daemon settings, then recheck before waking.
        watch.startup_mode(stop)
        disable_liveliness("localhost")
        watch.prepare_start(mini, stop)
        terminal.start()
        motion.start()
        announcer = Announcer()
        announcer.reset()
        keeper = VoiceKeeper(announcer, terminal.close_voice, terminal.voice_running, log=log)
        conversations = ConversationControl(
            terminal, keeper, announcer, chime.play, stop, connect=connect, log=log
        )

        def disconnected() -> None:
            pending = keeper.start_requested_at is not None or keeper.switching
            keeper.forget_voice()
            if pending or terminal.voice_running():
                terminal.close_voice()

        toggle = AntennaToggle(
            read_antennas,
            terminal,
            keeper,
            announcer,
            terminal.voice_running,
            log=log,
            on_new_conversation=conversations.request,
        )
        workers = [
            Thread(target=toggle.run, args=(stop,), name="reachy-antennas", daemon=True),
            Thread(
                target=run,
                args=(motion, stop),
                kwargs={
                    "log": log,
                    "announcer": announcer,
                    "keeper": keeper,
                    "connect": connect,
                    "selected_thread": terminal.selected_conversation if remote else None,
                    "disconnected": disconnected if remote else None,
                },
                name="reachy-events",
                daemon=True,
            ),
        ]
        for worker in workers:
            worker.start()
        while not stop.is_set():
            if reason := watch.check():
                log(f"Stopping Codex: {reason}.")
                break
            terminal.keep_alive()
            keeper.tick()
            presence.update(terminal.voice_running(), switching=keeper.switching)
            stop.wait(WATCH_SECONDS)
    finally:
        stop.set()
        # Stop the microphone first, even if motion or a background request cannot finish.
        try:
            survivors = voicehost.shutdown(terminal, log=log)
            if survivors:
                raise RuntimeError(f"Codex did not stop completely: {survivors}")
            codex_stopped = True
            if presence.listening:
                presence.update(False)
            log("Codex OFF: the owned terminal, microphone and local services have stopped.")
        finally:
            if conversations is not None:
                conversations.join()
            for worker in workers:
                if worker.ident is not None:
                    worker.join(timeout=1)
            try:
                motion.close()
            finally:
                disable_automatic_motion()
            if codex_stopped and watch.can_move():
                # SDK goto_sleep also plays audio; use its documented sleep pose silently.
                from reachy_mini.reachy_mini import (
                    SLEEP_ANTENNAS_JOINT_POSITIONS,
                    SLEEP_HEAD_POSE,
                )

                mini.goto_target(
                    head=SLEEP_HEAD_POSE,
                    antennas=SLEEP_ANTENNAS_JOINT_POSITIONS,
                    duration=2.0,
                )
