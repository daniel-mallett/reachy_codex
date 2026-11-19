"""One owner for the robot's silent gestures: one plays at a time and the latest request wins."""

from __future__ import annotations

import json
from collections.abc import Callable
from threading import Event, Lock, Thread
from time import monotonic
from typing import Any
from uuid import uuid4

from .catalog import CATALOG, load_move, resolve
from .robot import robot_url

Emitter = Callable[..., None]
Connector = Callable[..., Any]

UPLOAD_CHUNK_CHARS = 12_000  # The JS SDK slices at 12 KB; the daemon ceiling is 16 KB.
PLAY_FREQUENCY_HZ = 50
INITIAL_GOTO_SECONDS = 0.65
FAILURE_BACKOFF_SECONDS = 5.0
COMPLETION_GRACE_SECONDS = 5.0


def _silent_emit(*args: Any, **kwargs: Any) -> None:
    pass


class MotionController:
    """Plays recorded gestures on the daemon through its typed WebSocket commands.

    Uploads carry motion only (never sound). A new request replaces whatever is queued and cancels
    the gesture in progress by its own upload ID, so nothing else moving the robot is interrupted.
    """

    def __init__(
        self,
        address: str,
        emit: Emitter = _silent_emit,
        connector: Connector | None = None,
    ) -> None:
        self.address, self.emit, self.connector = address, emit, connector
        self.lock = Lock()
        self.stopping = Event()
        self.thread: Thread | None = None
        self.cancel_generation = 0
        self.active: str | None = None
        self.pending: str | None = None
        self.cooldown_until = 0.0
        self.error = ""
        self.started = self.finished = self.cancelled = 0
        self.variants: dict[str, int] = {}
        self.pending_source: str | None = None
        self.active_source: str | None = None

    def start(self) -> None:
        self.thread = Thread(target=self._run, name="reachy-motion", daemon=True)
        self.thread.start()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "recordings": len(CATALOG),
                "active": self.active,
                "pending": self.pending,
                "error": self.error,
                "started": self.started,
                "finished": self.finished,
                "cancelled": self.cancelled,
                "active_source": self.active_source,
                "pending_source": self.pending_source,
            }

    def express(self, cue: str) -> dict[str, Any]:
        """Queue one gesture by intent, alias, or exact recording name; the latest request wins."""
        with self.lock:
            if self.stopping.is_set():
                raise RuntimeError("Motion controller is stopped.")
            variant = self.variants.get(cue, 0)
            recording = resolve(cue, variant)
            self.variants[cue] = variant + 1
            self.pending = recording
            self.pending_source = "context"
            if self.active is not None:
                self.cancel_generation += 1
            return {"accepted": True, "recording": recording}

    def event(self, recording: str) -> dict[str, Any]:
        """Fixed lifecycle signal: the newest event wins, but a contextual gesture finishes first.

        An event replaces whatever is queued and cancels an earlier *event* gesture still playing,
        so "your turn" shows up promptly. The same event arriving while its gesture plays is
        coalesced (tool bursts). A contextual expression chosen by Codex is never cut short.
        """
        with self.lock:
            if self.stopping.is_set():
                raise RuntimeError("Motion controller is stopped.")
            if recording not in CATALOG:
                raise ValueError("Lifecycle gestures require an exact recording name.")
            if self.active == recording and self.active_source == "event":
                return {"accepted": False, "reason": "already_showing"}
            self.pending, self.pending_source = recording, "event"
            if self.active is not None and self.active_source == "event":
                self.cancel_generation += 1
            return {"accepted": True, "recording": recording}

    def cancel(self) -> None:
        with self.lock:
            self.pending = None
            self.pending_source = None
            self.cancel_generation += 1

    def close(self) -> None:
        self.stopping.set()
        self.cancel()
        if self.thread is not None:
            self.thread.join(timeout=8)
            if self.thread.is_alive():
                raise RuntimeError("Motion worker did not stop; refusing a second motion owner.")

    def _next(self, now: float) -> tuple[str, int] | None:
        with self.lock:
            if self.active is not None or self.pending is None or now < self.cooldown_until:
                return None
            self.active, self.pending = self.pending, None
            self.active_source, self.pending_source = self.pending_source, None
            return self.active, self.cancel_generation

    def _should_cancel(self, generation: int) -> bool:
        with self.lock:
            return self.stopping.is_set() or generation != self.cancel_generation

    def _run(self) -> None:
        while not self.stopping.is_set():
            request = self._next(monotonic())
            if request:
                name, generation = request
                try:
                    self._play(name, generation)
                except Exception as exc:
                    with self.lock:
                        self.error = str(exc)
                        self.cooldown_until = monotonic() + FAILURE_BACKOFF_SECONDS
                    self.emit("motion_error", message=f"Gesture failed: {exc}")
                finally:
                    with self.lock:
                        self.active = None
                        self.active_source = None
            self.stopping.wait(0.05)

    def _play(self, name: str, generation: int) -> None:
        """Upload the motion-only trajectory and play it, cancelling by upload ID when asked."""
        from reachy_mini.io.protocol import (
            CancelMoveCmd,
            PlayUploadedMoveCmd,
            UploadMoveChunkCmd,
            UploadMoveFinishCmd,
            UploadMoveStartCmd,
        )
        from websockets.sync.client import connect

        move = load_move(name)
        wire = json.dumps(move, separators=(",", ":"))
        chunks = [wire[i : i + UPLOAD_CHUNK_CHARS] for i in range(0, len(wire), UPLOAD_CHUNK_CHARS)]
        upload_id = str(uuid4())
        connector = self.connector or connect
        with connector(
            robot_url(self.address).replace("http://", "ws://") + "/ws/sdk",
            open_timeout=3,
            close_timeout=1,
            max_size=2**20,
        ) as socket:

            def send(command: Any) -> None:
                socket.send(command.model_dump_json())

            if self._should_cancel(generation):
                return
            send(
                UploadMoveStartCmd(
                    upload_id=upload_id,
                    total_chunks=len(chunks),
                    description=f"Reachy Codex {name}",
                    estimated_duration_s=move["time"][-1],
                )
            )
            for index, chunk in enumerate(chunks):
                send(UploadMoveChunkCmd(upload_id=upload_id, chunk_index=index, chunk=chunk))
            send(UploadMoveFinishCmd(upload_id=upload_id))
            send(
                PlayUploadedMoveCmd(
                    upload_id=upload_id,
                    initial_goto_duration=INITIAL_GOTO_SECONDS,
                    play_frequency=PLAY_FREQUENCY_HZ,
                )
            )
            terminal = False
            started = False
            last_cancel = -float("inf")
            sent_at = monotonic()
            deadline = sent_at + move["time"][-1] + COMPLETION_GRACE_SECONDS
            try:
                while monotonic() < deadline:
                    now = monotonic()
                    # Retrying the scoped cancel covers daemon scheduling/approach races.
                    if (
                        self._should_cancel(generation)
                        and (started or now - sent_at >= 0.3)
                        and now - last_cancel >= 0.3
                    ):
                        send(CancelMoveCmd(upload_id=upload_id))
                        last_cancel = now
                    try:
                        reply = json.loads(socket.recv(timeout=0.1))
                    except TimeoutError:
                        continue
                    if (
                        reply.get("type") != "play_uploaded_move"
                        or reply.get("upload_id") != upload_id
                    ):
                        continue
                    if reply.get("error"):
                        raise RuntimeError(reply["error"])
                    started = started or bool(reply.get("started"))
                    for event in ("started", "finished", "cancelled"):
                        if reply.get(event):
                            with self.lock:
                                setattr(self, event, getattr(self, event) + 1)
                                self.error = ""
                            self.emit(
                                "motion_" + event,
                                message=f"{name}: {event}",
                                name=name,
                                upload_id=upload_id,
                            )
                    if reply.get("finished") or reply.get("cancelled"):
                        terminal = True
                        return
                raise TimeoutError("No motion completion received from Reachy")
            finally:
                if not terminal:
                    send(CancelMoveCmd(upload_id=upload_id))
