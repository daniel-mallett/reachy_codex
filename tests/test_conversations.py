"""Conversation changes against a fake terminal and metadata-only app server."""

import json

import pytest

from reachy_codex import conversations


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def pause(self, seconds):
        self.now += seconds


class Server:
    def __init__(self, clock):
        self.clock = clock
        self.threads = {
            "other": {"id": "other", "name": "Another chat", "status": {"type": "idle"}},
            "old": {"id": "old", "name": "Original chat", "status": {"type": "idle"}},
        }
        self.selected = "old"
        self.requests = []
        self.commands = []
        self.status_queries = []
        self.replies = []
        self.fail_command = ""
        self.clear_delay = 0.0
        self.selection_delay = 0.0
        self.resume_delay = 0.0
        self.pending_clear = None
        self.pending_selection = None
        self.queued_commands = []
        self.new_number = 0
        self.create = True
        self.select_new = True
        self.silent = False
        self.reply_error = None
        self.mcp_states = ["connected"]
        self.mcp_ready_at = None
        self.mcp_page_size = 100
        self.mcp_silent = False

    def update(self):
        if self.pending_clear is not None and self.clock() >= self.pending_clear[0]:
            _, name = self.pending_clear
            self.pending_clear = None
            self.create_chat(name)
            queued, self.queued_commands = self.queued_commands, []
            for command in queued:
                self.apply_command(command)
        if self.pending_selection is not None and self.clock() >= self.pending_selection[0]:
            _, self.selected = self.pending_selection
            self.pending_selection = None

    def send(self, message):
        self.update()
        request = json.loads(message)
        self.requests.append(request)
        method = request["method"]
        params = request.get("params", {})
        if method == "initialized":
            return
        if method == "initialize":
            result = {}
        elif method == "thread/read":
            assert params["includeTurns"] is False
            result = {"thread": self.threads[params["threadId"]].copy()}
        elif method == "mcpServerStatus/list":
            assert params["threadId"] == self.selected
            states = self.mcp_states
            if self.mcp_ready_at is not None and self.clock() < self.mcp_ready_at:
                states = ["starting"]
            start = int(params.get("cursor", 0))
            end = start + self.mcp_page_size
            result = {
                "data": [{"runtimeStatus": state} for state in states[start:end]],
                "nextCursor": str(end) if end < len(states) else None,
            }
        else:
            pytest.fail(f"Unexpected RPC: {method}")
        response = {"id": request["id"], "result": result}
        if self.reply_error is not None:
            response = {"id": request["id"], "error": {"message": self.reply_error}}
        self.replies.append(json.dumps(response))

    def recv(self, timeout=None):
        if self.silent or (
            self.mcp_silent and self.requests[-1]["method"] == "mcpServerStatus/list"
        ):
            self.clock.pause(timeout or 0.2)
            raise TimeoutError
        return self.replies.pop(0)

    def command(self, data):
        command = data.decode()
        self.commands.append(command)
        if self.fail_command and command.startswith(self.fail_command):
            return False
        if self.pending_clear is not None:
            self.queued_commands.append(command)
        else:
            self.apply_command(command)
        return True

    def selected_thread(self, deadline):
        assert self.clock() < deadline
        self.status_queries.append(deadline)
        self.update()
        # The native terminal queues status behind an unfinished clear.
        return None if self.pending_clear is not None else self.selected

    def apply_command(self, command):
        if command == "/clear":
            if not self.create:
                return
            if self.clear_delay:
                self.pending_clear = (self.clock() + self.clear_delay, None)
            else:
                self.create_chat(None)
        elif command.startswith("/resume "):
            thread_id = command.removeprefix("/resume ")
            if self.resume_delay:
                self.pending_selection = (self.clock() + self.resume_delay, thread_id)
            else:
                self.selected = thread_id
                self.pending_selection = None
        else:
            pytest.fail(f"Unexpected terminal command: {command}")

    def create_chat(self, name):
        self.new_number += 1
        thread_id = f"new{self.new_number}"
        self.threads[thread_id] = {"id": thread_id, "name": name, "status": {"type": "idle"}}
        if self.select_new:
            if self.selection_delay:
                self.pending_selection = (self.clock() + self.selection_delay, thread_id)
            else:
                self.selected = thread_id


@pytest.fixture
def switch():
    clock = Clock()
    server = Server(clock)
    change = conversations.ConversationSwitch(
        server,
        server.command,
        selected_thread=server.selected_thread,
        clock=clock,
        pause=clock.pause,
    )
    return change, server, clock


@pytest.mark.parametrize("status", ["active", "systemError", "notLoaded"])
def test_busy_or_unavailable_chat_rejects_before_any_terminal_commands(switch, status):
    change, server, _ = switch
    server.threads["old"]["status"] = {
        "type": status,
        "activeFlags": ["waitingOnApproval"],
    }
    assert not change.prepare()
    assert server.commands == []
    assert change.original_thread == "old"


def test_unknown_terminal_selection_rejects_without_any_mutation(switch):
    change, server, _ = switch
    server.selected = None
    assert not change.prepare()
    assert server.commands == []


def test_prepare_checks_only_the_selected_chat_without_changing_any_title(switch):
    change, server, _ = switch
    server.selected = "other"
    server.threads["old"]["status"] = {"type": "active"}
    server.threads["other"]["name"] = None
    assert change.prepare()
    assert change.original_thread == "other"
    assert server.threads["other"]["name"] is None
    assert server.threads["old"]["name"] == "Original chat"
    assert server.commands == []
    reads = [r["params"]["threadId"] for r in server.requests if r["method"] == "thread/read"]
    assert reads == ["other"]


def test_prepare_waits_for_mcp_startup_even_when_thread_is_idle(switch):
    change, server, clock = switch
    server.mcp_ready_at = 0.4
    assert change.prepare()
    assert clock() >= 0.4
    assert server.threads["old"]["name"] == "Original chat"
    assert server.commands == []


@pytest.mark.parametrize("state", ["notStarted", "starting", None, "unknown"])
def test_unresolved_mcp_state_rejects_before_clear_or_microphone_changes(switch, state):
    change, server, clock = switch
    server.mcp_states = [state]
    assert not change.prepare()
    assert clock() <= conversations.MCP_READY_SECONDS
    assert server.threads["old"]["name"] == "Original chat"
    assert server.commands == []


def test_mcp_readiness_checks_all_pages_and_accepts_terminal_failure_states(switch):
    change, server, _ = switch
    server.mcp_states = ["connected", "disabled", "authenticationRequired", "failed", "cancelled"]
    server.mcp_page_size = 2
    assert change.prepare()
    requests = [r for r in server.requests if r["method"] == "mcpServerStatus/list"]
    assert [r["params"].get("cursor") for r in requests] == [None, "2", "4"]
    server.mcp_states[-1] = "unknown"
    assert not change.prepare()


def test_empty_mcp_configuration_is_ready(switch):
    change, server, _ = switch
    server.mcp_states = []
    assert change.prepare()


def test_mcp_status_timeout_rejects_with_original_chat_untouched(switch):
    change, server, clock = switch
    server.mcp_silent = True
    assert not change.prepare()
    assert clock() <= conversations.MCP_READY_SECONDS
    assert server.selected == "old"
    assert server.threads["old"]["name"] == "Original chat"


def test_cancellation_interrupts_mcp_readiness_wait(switch):
    change, server, clock = switch
    server.mcp_states = ["starting"]
    change.cancelled = lambda: clock() >= 0.3
    with pytest.raises(RuntimeError, match="cancelled"):
        change.prepare()
    assert clock() < conversations.MCP_READY_SECONDS
    assert server.commands == []


def test_fresh_chat_is_selected_and_previous_chat_remains_available(switch):
    change, server, _ = switch
    assert change.prepare()
    assert change.start() == "new1"
    assert server.selected == "new1"
    assert server.threads["old"]["name"] == "Original chat"
    assert server.threads["new1"]["name"] is None
    assert server.commands == ["/clear"]
    assert {request["method"] for request in server.requests} == {
        "initialize",
        "initialized",
        "thread/read",
        "mcpServerStatus/list",
    }


def test_creation_does_not_confirm_selection_until_the_terminal_adopts_it(switch):
    change, server, clock = switch
    server.selection_delay = 0.7
    assert change.prepare()
    assert change.start() == "new1"
    assert clock() >= 0.7
    assert server.selected == "new1"
    assert server.threads["old"]["name"] == "Original chat"
    assert server.commands == ["/clear"]
    assert len(server.status_queries) > 2


def test_unselected_new_chat_times_out_and_rollback_confirms_old_selection(switch):
    change, server, _ = switch
    server.select_new = False
    assert change.prepare()
    with pytest.raises(RuntimeError, match=r"confirm.*in time"):
        change.start()
    assert change.new_thread is None
    assert change.rollback() == "old"
    assert server.selected == "old"
    assert server.threads["old"]["name"] == "Original chat"
    assert server.threads["new1"]["name"] is None
    assert server.commands == ["/clear", "/resume old"]


def test_clear_failure_keeps_old_chat_and_allows_verified_rollback(switch):
    change, server, _ = switch
    server.create = False
    assert change.prepare()
    with pytest.raises(RuntimeError, match=r"confirm.*in time"):
        change.start()
    assert change.rollback() == "old"
    assert set(server.threads) == {"old", "other"}
    assert server.threads["old"]["name"] == "Original chat"


def test_rollback_waits_for_delayed_clear_then_confirms_original_chat(switch):
    change, server, clock = switch
    server.clear_delay = conversations.SWITCH_SECONDS + 0.3
    assert change.prepare()
    with pytest.raises(RuntimeError, match=r"confirm.*in time"):
        change.start()
    assert server.pending_clear is not None
    assert change.rollback() == "old"
    assert clock() >= server.clear_delay
    assert server.selected == "old"
    assert server.threads["old"]["name"] == "Original chat"


def test_failed_command_write_cannot_report_a_new_conversation(switch):
    change, server, _ = switch
    assert change.prepare()
    server.fail_command = "/clear"
    with pytest.raises(RuntimeError, match="Could not send"):
        change.start()
    assert change.new_thread is None
    assert server.selected == "old"


def test_cancelled_switch_sends_no_later_commands(switch):
    change, server, _ = switch
    assert change.prepare()
    before = list(server.commands)
    change.cancelled = lambda: True
    with pytest.raises(RuntimeError, match="cancelled"):
        change.start()
    with pytest.raises(RuntimeError, match="cancelled"):
        change.rollback()
    assert server.commands == before


def test_rollback_waits_until_original_chat_is_selected(switch):
    change, server, clock = switch
    assert change.prepare()
    assert change.start() == "new1"
    server.resume_delay = 0.4
    assert change.rollback() == "old"
    assert clock() >= 0.4
    assert server.selected == "old"


def test_cancellation_interrupts_waiting_for_new_selection(switch):
    change, server, clock = switch
    server.select_new = False
    assert change.prepare()
    change.cancelled = lambda: clock() >= 0.4
    with pytest.raises(RuntimeError, match="cancelled"):
        change.start()
    assert clock() < conversations.SWITCH_SECONDS
    assert server.commands == ["/clear"]


def test_cancellation_interrupts_waiting_for_metadata(switch):
    change, server, clock = switch
    server.silent = True
    change.cancelled = lambda: clock() >= 0.4
    with pytest.raises(RuntimeError, match="cancelled"):
        change.prepare()
    assert clock() < conversations.PREPARE_SECONDS
    assert server.commands == []


def test_rpc_timeout_is_bounded_without_retaining_server_error_text(switch):
    change, server, clock = switch
    server.silent = True
    with pytest.raises(RuntimeError, match=r"confirm.*in time"):
        change.prepare()
    assert clock() <= conversations.PREPARE_SECONDS
    server.silent = False
    server.replies.clear()
    server.reply_error = "A private message that must not be logged"
    with pytest.raises(RuntimeError, match=r"^Codex rejected the conversation request\.$"):
        change.prepare()


def test_approval_requests_and_notifications_are_not_answered(switch):
    change, server, _ = switch
    server.replies.extend(
        [
            json.dumps({"id": "approval", "method": "item/commandExecution/requestApproval"}),
            json.dumps({"method": "thread/status/changed", "params": {"threadId": "other"}}),
        ]
    )
    assert change.prepare()
    assert all("method" in request for request in server.requests)
    assert all(request.get("id") != "approval" for request in server.requests)


def test_start_and_rollback_require_an_identified_original_chat(switch):
    change, _, _ = switch
    with pytest.raises(RuntimeError, match="Prepare"):
        change.start()
    with pytest.raises(RuntimeError, match="unknown"):
        change.rollback()
