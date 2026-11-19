"""Codex Cloud tools with a fake ``codex`` command: no network, no Codex sign-in."""

import asyncio
import json
import subprocess

import pytest

from reachy_codex import cloud_tools


class FakeCodex:
    """Stands in for ``codex cloud ...`` and records each argument list."""

    def __init__(self, outputs):
        self.calls: list[list[str]] = []
        self.outputs = outputs

    def __call__(self, argv, **kwargs):
        assert kwargs["timeout"] == cloud_tools.CLI_TIMEOUT_SECONDS
        self.calls.append(argv[2:])
        returncode, stdout, stderr = self.outputs.get(argv[2], (0, "", ""))
        return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


def tools(fake, environment="ambition"):
    return cloud_tools.create_server(runner=fake, environment=environment)


def call(server, name, arguments):
    return asyncio.run(server.call_tool(name, arguments))


def test_start_cloud_task_uses_the_configured_environment():
    fake = FakeCodex({"exec": (0, "https://chatgpt.com/codex/tasks/task_e_123\n", "")})
    result = call(tools(fake), "start_cloud_task", {"task": "--fix the flaky test"})
    assert fake.calls == [["exec", "--env", "ambition", "--", "--fix the flaky test"]]
    assert "task_e_123" in str(result)


def test_start_cloud_task_passes_a_branch_when_given():
    fake = FakeCodex({"exec": (0, "https://chatgpt.com/codex/tasks/task_e_9", "")})
    call(tools(fake), "start_cloud_task", {"task": "Add a test", "branch": "develop"})
    assert fake.calls == [["exec", "--env", "ambition", "--branch", "develop", "--", "Add a test"]]


def test_start_cloud_task_refuses_without_an_environment():
    fake = FakeCodex({})
    with pytest.raises(Exception, match="No Codex Cloud environment"):
        call(tools(fake, environment=""), "start_cloud_task", {"task": "Anything"})
    assert fake.calls == []


def test_cli_errors_reach_the_agent_as_tool_errors():
    message = "Error: no cloud environments are available for this workspace"
    fake = FakeCodex({"exec": (1, "", f"warning: noise\n{message}\n")})
    with pytest.raises(Exception, match="no cloud environments are available"):
        call(tools(fake), "start_cloud_task", {"task": "Anything"})
    assert fake.calls == [["exec", "--env", "ambition", "--", "Anything"]]


def test_cloud_tasks_returns_compact_records_with_a_bounded_limit():
    listing = {
        "tasks": [
            {
                "id": "task_e_1",
                "title": "Fix export",
                "status": "ready",
                "updated_at": "2026-11-05T12:00:00Z",
                "environment_label": "ambition",
                "summary": {"files_changed": 2, "lines_added": 10, "lines_removed": 3},
                "url": "https://chatgpt.com/codex/tasks/task_e_1",
                "is_review": False,
            }
        ],
        "cursor": None,
    }
    fake = FakeCodex({"list": (0, json.dumps(listing), "")})
    result = call(tools(fake), "cloud_tasks", {"limit": 99})
    assert fake.calls == [["list", "--json", "--limit", "20"]]
    assert "Fix export" in str(result)
    assert "is_review" not in str(result)


def test_cloud_task_diff_is_truncated():
    fake = FakeCodex({"diff": (0, "+" * (cloud_tools.MAX_DIFF_CHARS + 50), "")})
    result = call(tools(fake), "cloud_task_diff", {"task_id": "task_e_1"})
    assert fake.calls == [["diff", "task_e_1"]]
    assert "'truncated': True" in str(result) or '"truncated":true' in str(result).replace(" ", "")


def test_tools_are_listed_with_read_only_hints():
    tools_listed = asyncio.run(tools(FakeCodex({})).list_tools())
    by_name = {tool.name: tool for tool in tools_listed}
    assert sorted(by_name) == ["cloud_task_diff", "cloud_tasks", "start_cloud_task"]
    assert by_name["cloud_tasks"].annotations.read_only_hint is True
    assert by_name["start_cloud_task"].annotations.destructive_hint is False


def test_cloud_commands_use_a_separate_sign_in_only_when_it_exists(tmp_path, monkeypatch):
    home = tmp_path / "codex-cloud"
    home.mkdir()
    monkeypatch.setenv(cloud_tools.CLOUD_HOME_VARIABLE, str(home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    assert "CODEX_HOME" not in cloud_tools.cloud_environment_variables()
    (home / "auth.json").write_text("{}")
    assert cloud_tools.cloud_environment_variables()["CODEX_HOME"] == str(home)


def test_run_cloud_passes_the_cloud_environment_to_codex(tmp_path, monkeypatch):
    home = tmp_path / "codex-cloud"
    home.mkdir()
    (home / "auth.json").write_text("{}")
    monkeypatch.setenv(cloud_tools.CLOUD_HOME_VARIABLE, str(home))
    seen = {}

    def runner(argv, **kwargs):
        seen.update(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    cloud_tools.run_cloud(["list", "--json"], runner)
    assert seen["CODEX_HOME"] == str(home)
