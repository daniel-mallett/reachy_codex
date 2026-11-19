"""Explicit remote selection and token handling; no sockets or subprocesses."""

import json

import pytest

from reachy_codex.remote import TOKEN_ENV, RemoteServer, load_remote
from reachy_codex.voicehost import CodexTerminal, service_command


@pytest.fixture
def remote_files(tmp_path):
    directory = tmp_path / ".config/reachy-codex"
    directory.mkdir(parents=True)
    token = directory / "token"
    token.write_text("private-token-" * 4)
    token.chmod(0o600)
    config = {"url": "wss://mac.local:8765", "token_file": str(token), "cwd": "/Users/test/work"}
    path = directory / "remote.json"
    path.write_text(json.dumps(config))
    return tmp_path, path, token, config


def test_missing_configuration_is_explicit_local_mode(tmp_path):
    assert load_remote(tmp_path) is None


def test_remote_configuration_keeps_token_out_of_repr_and_process_arguments(remote_files):
    home, _, token, _ = remote_files
    remote = load_remote(home)
    assert remote is not None
    terminal = CodexTerminal(
        remote=remote,
        env={"PATH": "/bin", "CODEX_HOME": str(home / ".codex")},
        cwd=home / "local-runtime",
    )
    assert terminal.command == [
        "codex",
        "--remote",
        remote.url,
        "--remote-auth-token-env",
        TOKEN_ENV,
        "--cd",
        "/Users/test/work",
    ]
    assert terminal.cwd == home / "local-runtime"
    secret = token.read_text()
    assert terminal.env[TOKEN_ENV] == secret
    argv = service_command(
        "owned.service", 1, "100", home / "lease", terminal.command, terminal.cwd, terminal.env
    )
    assert f"--setenv={TOKEN_ENV}" in argv
    assert secret not in " ".join(argv)
    assert secret not in repr(remote)


@pytest.mark.parametrize("bad", ["not json", "{}", "[]", '{"url": 4}'])
def test_configured_errors_never_fall_back_to_local(remote_files, bad):
    home, path, _, _ = remote_files
    path.write_text(bad)
    with pytest.raises(RuntimeError, match="Invalid Reachy remote"):
        load_remote(home)


@pytest.mark.parametrize(
    "url",
    [
        "http://mac",
        "ws://user:secret@mac",
        "ws://mac?token=secret",
        "ws://mac:bad",
        "ws://mac#secret",
        "ws://mac.local",
        "wss://mac.local:9443/rpc",
    ],
)
def test_url_cannot_embed_credentials_or_unsupported_transport(remote_files, url):
    home, path, _, config = remote_files
    config["url"] = url
    path.write_text(json.dumps(config))
    with pytest.raises(RuntimeError, match="Invalid Reachy remote"):
        load_remote(home)


def test_token_requires_owner_only_permissions(remote_files):
    home, _, token, _ = remote_files
    token.chmod(0o644)
    with pytest.raises(RuntimeError, match="private token"):
        load_remote(home)


def test_remote_connection_authenticates_and_errors_never_reveal_token(monkeypatch):
    from websockets.sync import client

    remote = RemoteServer("wss://mac.local", "/Users/test/work", "private-token-" * 4)
    calls = []
    sentinel = object()
    monkeypatch.setattr(
        client, "connect", lambda *args, **kwargs: calls.append((args, kwargs)) or sentinel
    )
    assert remote.connect() is sentinel
    assert calls[0][1]["additional_headers"] == {"Authorization": f"Bearer {remote.token}"}

    def fail(*args, **kwargs):
        raise RuntimeError("request headers " + remote.token)

    monkeypatch.setattr(client, "connect", fail)
    with pytest.raises(RuntimeError, match="configured remote Codex server") as error:
        remote.connect()
    assert remote.token not in str(error.value)


def test_custom_ca_is_added_to_verified_tls_and_passed_to_native_client(remote_files, monkeypatch):
    from websockets.sync import client

    from reachy_codex import remote as module

    home, path, _, config = remote_files
    ca_file = home / "ca-bundle.pem"
    ca_file.write_text("fake certificates")
    config.update(url="wss://mac.local:9443", ca_file=str(ca_file))
    path.write_text(json.dumps(config))
    remote = load_remote(home)
    assert remote is not None
    terminal = CodexTerminal(
        remote=remote, env={"PATH": "/bin", "CODEX_HOME": str(home / ".codex")}
    )
    assert terminal.env["SSL_CERT_FILE"] == str(ca_file)
    calls = []

    class Context:
        def load_verify_locations(self, *, cafile):
            calls.append(cafile)

    context = Context()
    monkeypatch.setattr(module.ssl, "create_default_context", lambda: context)
    monkeypatch.setattr(client, "connect", lambda *args, **kwargs: calls.append(kwargs))
    remote.connect()
    assert calls[0] == str(ca_file)
    assert calls[1]["ssl"] is context


def test_custom_ca_requires_tls(remote_files):
    home, path, token, config = remote_files
    config["ca_file"] = str(token)
    config["url"] = "ws://127.0.0.1:8765"
    path.write_text(json.dumps(config))
    with pytest.raises(RuntimeError, match="Invalid Reachy remote"):
        load_remote(home)


def test_broken_configuration_symlink_does_not_fall_back_to_local(tmp_path):
    directory = tmp_path / ".config/reachy-codex"
    directory.mkdir(parents=True)
    (directory / "remote.json").symlink_to(directory / "missing.json")
    with pytest.raises(RuntimeError, match="Invalid Reachy remote"):
        load_remote(tmp_path)


def test_remote_chats_keep_model_and_effort_without_copying_other_settings(remote_files):
    home, _, _, _ = remote_files
    codex_home = home / ".codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model = "chosen-model"\nmodel_reasoning_effort = "medium"\n'
        'approval_policy = "on-request"\n[realtime]\nvoice = "spruce"\n'
        '[audio]\nmicrophone = "robot-mic"\nspeaker = "robot-speaker"\n'
    )
    remote = load_remote(home)
    assert remote is not None
    terminal = CodexTerminal(remote=remote, env={"CODEX_HOME": str(codex_home)})
    assert terminal.command[-4:] == [
        "--model",
        "chosen-model",
        "-c",
        'model_reasoning_effort="medium"',
    ]
    assert "realtime.voice" not in " ".join(terminal.command)
    assert "approval_policy" not in " ".join(terminal.command)
    assert "robot-mic" not in " ".join(terminal.command)
