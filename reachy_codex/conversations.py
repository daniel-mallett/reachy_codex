"""Confirm terminal conversation changes through metadata, without reading chat turns."""

from __future__ import annotations

import json
from collections.abc import Callable
from time import monotonic, sleep
from typing import Any, Protocol

PREPARE_SECONDS = 5.0
MCP_READY_SECONDS = 5.0
SWITCH_SECONDS = 10.0
ROLLBACK_SECONDS = 5.0
POLL_SECONDS = 0.1
MCP_READY_STATES = {"connected", "authenticationRequired", "failed", "cancelled", "disabled"}


class _ConfirmationTimeoutError(RuntimeError):
    pass


class Connection(Protocol):
    def send(self, message: str) -> None: ...

    def recv(self, timeout: float | None = None) -> str | bytes: ...


class ConversationSwitch:
    """One explicit switch; the caller owns the connection and microphone lifecycle.

    The status reader confirms the terminal's selected session without modifying chat history.
    It receives an absolute deadline and must stop on cancellation or deadline expiry.
    """

    def __init__(
        self,
        connection: Connection,
        command: Callable[[bytes], bool],
        *,
        selected_thread: Callable[[float], str | None],
        clock: Callable[[], float] = monotonic,
        pause: Callable[[float], None] = sleep,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> None:
        self.connection, self.command = connection, command
        self.selected_thread = selected_thread
        self.clock, self.pause, self.cancelled = clock, pause, cancelled
        self.original_thread: str | None = None
        self.new_thread: str | None = None
        self.next_id = 1
        self.initialized = False

    def _check(self, deadline: float) -> float:
        if self.cancelled():
            raise RuntimeError("Conversation switch cancelled.")
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise _ConfirmationTimeoutError(
                "Codex did not confirm the conversation switch in time."
            )
        return remaining

    def _rpc(self, method: str, params: dict[str, Any], deadline: float) -> dict[str, Any]:
        self._check(deadline)
        request_id = self.next_id
        self.next_id += 1
        try:
            self.connection.send(json.dumps({"id": request_id, "method": method, "params": params}))
            while True:
                remaining = self._check(deadline)
                try:
                    raw = self.connection.recv(timeout=min(remaining, 0.2))
                except TimeoutError:
                    continue
                message = json.loads(raw)
                if not isinstance(message, dict) or message.get("id") != request_id:
                    # Notifications and approval requests are never answered here.
                    continue
                if "error" in message:
                    raise RuntimeError("Codex rejected the conversation request.")
                result = message.get("result")
                if not isinstance(result, dict):
                    raise RuntimeError("Codex returned invalid conversation metadata.")
                return result
        except RuntimeError:
            raise
        except Exception:
            raise RuntimeError("Codex conversation connection failed.") from None

    def _send(self, command: str, deadline: float) -> None:
        self._check(deadline)
        if not self.command(command.encode()):
            raise RuntimeError("Could not send the conversation command to Codex.")

    def _idle(self, thread_id: str, deadline: float) -> bool:
        thread = self._rpc(
            "thread/read", {"threadId": thread_id, "includeTurns": False}, deadline
        ).get("thread")
        if not isinstance(thread, dict) or thread.get("id") != thread_id:
            raise RuntimeError("Codex returned invalid conversation metadata.")
        status = thread.get("status")
        return isinstance(status, dict) and status.get("type") == "idle"

    def _selection(self, deadline: float) -> str | None:
        self._check(deadline)
        thread_id = self.selected_thread(deadline)
        self._check(deadline)
        return thread_id

    def _mcp_ready(self, thread_id: str) -> bool:
        # MCP startup makes the terminal busy even while the thread reports idle.
        deadline = self.clock() + MCP_READY_SECONDS
        try:
            while True:
                pending = False
                cursor: str | None = None
                cursors: set[str] = set()
                while True:
                    params: dict[str, Any] = {"threadId": thread_id}
                    if cursor is not None:
                        params["cursor"] = cursor
                    result = self._rpc("mcpServerStatus/list", params, deadline)
                    statuses = result.get("data")
                    if not isinstance(statuses, list):
                        raise RuntimeError("Codex returned invalid connection metadata.")
                    for status in statuses:
                        state = status.get("runtimeStatus") if isinstance(status, dict) else None
                        if not isinstance(state, str):
                            return False
                        if state in {"notStarted", "starting"}:
                            pending = True
                        elif state not in MCP_READY_STATES:
                            return False
                    cursor = result.get("nextCursor")
                    if cursor is None:
                        break
                    if not isinstance(cursor, str) or cursor in cursors:
                        raise RuntimeError("Codex returned invalid connection pagination.")
                    cursors.add(cursor)
                if not pending:
                    return True
                self.pause(min(POLL_SECONDS, self._check(deadline)))
        except _ConfirmationTimeoutError:
            return False

    def prepare(self) -> bool:
        """Find the selected idle chat before the caller changes microphone state."""
        deadline = self.clock() + PREPARE_SECONDS
        if not self.initialized:
            self._rpc(
                "initialize",
                {
                    "clientInfo": {"name": "reachy_conversation_switch", "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True},
                },
                deadline,
            )
            self._check(deadline)
            self.connection.send(json.dumps({"method": "initialized"}))
            self.initialized = True
        self.original_thread = self._selection(deadline)
        if self.original_thread is None or not self._idle(self.original_thread, deadline):
            return False
        return self._mcp_ready(self.original_thread)

    def start(self) -> str:
        """Create a chat and confirm terminal selection; never opens the microphone."""
        if self.original_thread is None:
            raise RuntimeError("Prepare the conversation switch first.")
        deadline = self.clock() + SWITCH_SECONDS
        self._send("/clear", deadline)
        while True:
            thread_id = self._selection(deadline)
            if (
                thread_id is not None
                and thread_id != self.original_thread
                and self._idle(thread_id, deadline)
            ):
                self.new_thread = thread_id
                return thread_id
            self.pause(min(POLL_SECONDS, self._check(deadline)))

    def rollback(self) -> str:
        """Return to the original chat and confirm selection before voice can reopen."""
        if self.original_thread is None:
            raise RuntimeError("The original conversation is unknown.")
        deadline = self.clock() + ROLLBACK_SECONDS
        self._send(f"/resume {self.original_thread}", deadline)
        while True:
            if self._selection(deadline) == self.original_thread:
                return self.original_thread
            self.pause(min(POLL_SECONDS, self._check(deadline)))
