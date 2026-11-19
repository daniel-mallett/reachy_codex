"""Optional MCP tools for environments supported by the installed ``codex cloud`` CLI.

The environment comes from ``REACHY_CLOUD_ENV`` (an environment ID or its label). The installed
CLI cannot discover the user's current published environment, so this server is not enabled by
default. A supported direct route to that environment remains unresolved. Failed cloud requests
return errors; this server never runs the requested development work locally.

Cloud tasks can use a separate sign-in from the rest of the robot, for an environment that lives
in another ChatGPT workspace: ``REACHY_CLOUD_CODEX_HOME`` names a Codex home holding that sign-in.
It is used only when it actually contains one; voice and the agent keep the robot's own workspace.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

ENVIRONMENT_VARIABLE = "REACHY_CLOUD_ENV"
CLOUD_HOME_VARIABLE = "REACHY_CLOUD_CODEX_HOME"
CLI_TIMEOUT_SECONDS = 60
MAX_DIFF_CHARS = 6000
TASK_FIELDS = ("id", "title", "status", "updated_at", "environment_label", "summary", "url")

Runner = Callable[..., subprocess.CompletedProcess[str]]


def codex_binary() -> str:
    found = os.environ.get("REACHY_CODEX_BIN") or shutil.which("codex")
    return found or str(Path.home() / ".local" / "bin" / "codex")


def cloud_environment_variables() -> dict[str, str]:
    """This process's environment, pointed at the separate cloud sign-in when one exists."""
    variables = dict(os.environ)
    home = variables.get(CLOUD_HOME_VARIABLE, "").strip()
    if home and (Path(home) / "auth.json").is_file():
        variables["CODEX_HOME"] = home
    return variables


def run_cloud(args: list[str], runner: Runner = subprocess.run) -> str:
    """Run one ``codex cloud`` command; its last error line becomes the exception message."""
    completed = runner(
        [codex_binary(), "cloud", *args],
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_SECONDS,
        check=False,
        env=cloud_environment_variables(),
    )
    if completed.returncode != 0:
        lines = (completed.stderr or completed.stdout or "").strip().splitlines()
        raise RuntimeError(lines[-1] if lines else f"codex cloud {args[0]} failed")
    return completed.stdout.strip()


def recent_tasks(limit: int, runner: Runner = subprocess.run) -> list[dict[str, Any]]:
    payload = json.loads(run_cloud(["list", "--json", "--limit", str(limit)], runner))
    return [{key: task.get(key) for key in TASK_FIELDS} for task in payload.get("tasks", [])]


def create_server(runner: Runner = subprocess.run, environment: str | None = None) -> Any:
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    server = MCPServer("Codex Cloud", version="0.1.0", log_level="WARNING")

    def cloud(args: list[str]) -> str:
        try:
            return run_cloud(args, runner)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(annotations=ToolAnnotations(destructive_hint=False, open_world_hint=True))
    def start_cloud_task(task: str, branch: str = "") -> dict[str, Any]:
        """Submit a user-requested task to an environment supported by the Codex Cloud CLI.
        Describe the task fully; it runs without this conversation. Report a launch only after
        this tool succeeds. A cloud failure must not be replaced with local development work.
        """
        env = environment if environment is not None else os.environ.get(ENVIRONMENT_VARIABLE, "")
        if not env.strip():
            raise ToolError("No Codex Cloud environment is configured on this robot yet.")
        args = ["exec", "--env", env.strip()]
        if branch.strip():
            args += ["--branch", branch.strip()]
        url = cloud([*args, "--", task])
        return {"started": True, "task_id": url.rstrip("/").rsplit("/", 1)[-1], "url": url}

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
    def cloud_tasks(limit: int = 5) -> dict[str, Any]:
        """Recent tasks visible to the Codex Cloud CLI, with status and compact summaries."""
        try:
            return {"tasks": recent_tasks(max(1, min(limit, 20)), runner)}
        except (RuntimeError, OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise ToolError(str(exc)) from exc

    @server.tool(annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True))
    def cloud_task_diff(task_id: str) -> dict[str, Any]:
        """The code changes a Codex Cloud task produced, truncated if long. Summarize them in
        words when speaking; never read a diff aloud.
        """
        diff = cloud(["diff", task_id])
        return {
            "task_id": task_id,
            "diff": diff[:MAX_DIFF_CHARS],
            "truncated": len(diff) > MAX_DIFF_CHARS,
        }

    return server


def main() -> None:
    create_server().run(transport="stdio")


if __name__ == "__main__":
    main()
