"""An explicitly configured native Codex server; missing configuration means local mode."""

from __future__ import annotations

import json
import os
import ssl
import stat
import tomllib
from dataclasses import dataclass, field
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

TOKEN_ENV = "REACHY_CODEX_REMOTE_TOKEN"


def launch_preferences(codex_home: Path) -> tuple[str, ...]:
    """Carry the robot's selected model and effort into each remote chat."""
    path = codex_home / "config.toml"
    if not path.exists():
        return ()
    try:
        config = tomllib.loads(path.read_text())
        arguments: list[str] = []
        model = config.get("model")
        if isinstance(model, str) and model:
            arguments += ["--model", model]
        effort = config.get("model_reasoning_effort")
        if isinstance(effort, str) and effort:
            arguments += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
        # Remote voice starts read realtime.voice from the server's effective config;
        # a client -c override does not select the voice.
        return tuple(arguments)
    except (OSError, ValueError, AttributeError):
        raise RuntimeError("Could not read the robot's Codex preferences.") from None


@dataclass(frozen=True)
class RemoteServer:
    url: str
    cwd: str
    token: str = field(repr=False)
    ca_file: Path | None = None

    def arguments(self) -> tuple[str, ...]:
        return ("--remote", self.url, "--remote-auth-token-env", TOKEN_ENV, "--cd", self.cwd)

    def connect(self) -> Any:
        from websockets.sync.client import connect

        try:
            context = None
            if self.ca_file is not None:
                context = ssl.create_default_context()
                context.load_verify_locations(cafile=str(self.ca_file))
            return connect(
                self.url,
                additional_headers={"Authorization": f"Bearer {self.token}"},
                max_size=2**24,
                open_timeout=5,
                close_timeout=1,
                **({"ssl": context} if context is not None else {}),
            )
        except Exception:
            # Never include a request/header representation containing the capability token.
            raise RuntimeError("The configured remote Codex server is unavailable.") from None


def load_remote(home: Path | None = None) -> RemoteServer | None:
    path = (home or Path.home()) / ".config/reachy-codex/remote.json"
    if not path.exists() and not path.is_symlink():
        return None
    try:
        config = json.loads(path.read_text())
        url, cwd, token_path = config["url"], config["cwd"], config["token_file"]
        if not all(isinstance(value, str) and value for value in (url, cwd, token_path)):
            raise ValueError
        parsed = urlsplit(url)
        try:
            loopback = ip_address(parsed.hostname or "").is_loopback
        except ValueError:
            loopback = parsed.hostname == "localhost"
        if (
            parsed.scheme not in {"ws", "wss"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in {"", "/"}
            or (parsed.scheme == "ws" and not loopback)
            or any(character.isspace() for character in url)
            or not Path(cwd).is_absolute()
            or "\x00" in cwd
        ):
            raise ValueError
        _ = parsed.port  # Validate a supplied port without opening a connection.
        token_file = Path(token_path)
        info = token_file.stat()
        if (
            not token_file.is_absolute()
            or not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size > 4096
        ):
            raise ValueError
        token = token_file.read_text().strip()
        if len(token) < 32 or any(character.isspace() for character in token):
            raise ValueError
        ca_file = None
        if "ca_file" in config:
            ca_file = Path(config["ca_file"])
            if parsed.scheme != "wss" or not ca_file.is_absolute() or not ca_file.is_file():
                raise ValueError
        return RemoteServer(url, cwd, token, ca_file)
    except (OSError, ValueError, KeyError, TypeError):
        raise RuntimeError("Invalid Reachy remote configuration or private token file.") from None
