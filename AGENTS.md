# Working on Reachy Codex

Codex reads this file automatically; Claude Code reads `CLAUDE.md`, which points here.

## What this is

A Python app running on a Reachy Mini Wireless under Pollen's app manager. It owns Codex's
terminal and voice helper; follows a local or explicitly configured remote server's lifecycle and speech-tone
events; and plays silent Pollen recordings. Left antenna taps toggle voice; right taps
start a fresh conversation while preserving the microphone state. The app's lifetime is the
conversation's outer boundary; nothing may keep listening after the app or robot stops.

The old Mac audio bridge is archived on `mac-bridge`; the browser experiment is archived on
`reachy-dot-experiment`. Keep them off `main`.

## Layout

| Path | Role |
| --- | --- |
| `reachy_codex/main.py` | Pollen app entry point and robot-only launcher |
| `reachy_codex/onboard.py` | Event follower, expressions, antennas, listening indicators, daemon-state watch |
| `reachy_codex/voicehost.py` | App-owned Codex terminal and process lifecycle; explicit voice toggle |
| `reachy_codex/conversations.py` | Native chat switching, confirmed with read-only session status |
| `reachy_codex/remote.py` | Private native remote-server configuration, authentication and TLS |
| `reachy_codex/motion.py` | One motion owner; motion-only uploads and cancellation by upload ID |
| `reachy_codex/catalog.py` | Pinned recordings, intents, SHA-256 integrity and bounded scaling |
| `reachy_codex/robot.py` | Daemon HTTP/status helpers and disabling automatic motion |
| `reachy_codex/cloud_tools.py` | Optional MCP for CLI-supported cloud environments; disabled in the example config |
| `codex/` | Robot config example |
| `tests/` | Fake-based tests; no hardware or real network |
| `scripts/` | Asset maintenance and operational helpers |
| `docs/` | Architecture record and unresolved direct cloud integration |
| `.agents/` | Git-ignored session notes and machine-specific context |

## Commands

```sh
uv sync --group dev
uv run pre-commit install
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pytest -q
uv run reachy-mini-app-assistant check .
```

All four checks (lint, format, types, tests) must pass before a commit; pre-commit and CI enforce
them. Keep the ruff version in `pyproject.toml` and `.pre-commit-config.yaml` identical.

## Rules

- **Tests never touch hardware.** No robot session, real media, network discovery or Mac audio
  changes. `tests/conftest.py` blocks SDK sessions and network connections; use injected fakes.
- **Hardware runs need explicit user go-ahead.** Inspect running app/voice state first. Never
  disrupt an active call or kill a process this app does not own.
- **The app owns Codex's whole lifetime.** Stop terminal, voice helper and background server on
  app stop, crash, daemon stop, sleep or takeover. Scope cleanup to the owned process group.
  No independent always-on voice service; fail closed if ownership cannot be established.
  In remote mode this applies to the robot client and voice helper only: never stop the shared
  remote server or unrelated chats. A failed remote connection closes voice and never falls back
  to executing work onboard. Follow only the terminal's selected remote chat.
- **Only an antenna tap opens voice.** Reconnection, startup, cloud completion and timers must
  never open the mic. A cloud result gets a gesture only. Listening indicators follow the actual
  voice-helper state, not a successful command write.
- **Conversation switching preserves microphone state.** Right taps may restore an
  already-open microphone only after the new conversation is confirmed. Left taps and app stop
  cancel pending restoration. Keep prior chats in history; never restart Codex to clear a chat.
  Use native `/clear` and read-only `/status`; never rename chats or send prompts to probe selection.
- **One media owner, one motion owner.** Codex owns active voice capture/playback. Do not construct
  another `MediaManager` or start the SDK's audio streams. Chimes use the shared ALSA playback
  device. Keep the daemon's camera available.
- **Motion is expressions-only.** Use `MotionController` with motion-only uploads
  (`UploadMove*`, `PlayUploadedMoveCmd`), cancel by `upload_id`, never send `StopMoveCmd`, and never
  upload or play a recording's audio. Disable speech wobble and face tracking at startup and exit;
  never re-enable them after a gesture, cancellation or failure.
- **Fixed events are deterministic.** Each lifecycle event uses a fixed readable recording.
  Completion must not claim success. New events replace queued events, repeats coalesce, and
  contextual expressions are not cut short by event gestures.
- **No transcripts in logs.** Discard terminal screen output; log lifecycle state and concise
  event/outcome information. Never answer Codex approvals or bypass its sandbox/trust checks.
- **No knobs for things the program can decide.** Detect normal setups and give clear errors.
  Unusual machine configuration belongs in environment variables/private files, not CLI flags.
- **The SDK pin equals firmware** (`reachy-mini==1.14.0`). Bump deliberately and together.
- **Assets are byte-exact upstream files.** Regenerate only with `scripts/sync_emotions.py`, update
  catalog hashes and `reachy_codex/assets/PROVENANCE.md`. Whitespace fixers exclude the assets.
- **Defaults stay machine-neutral.** No personal IPs, IDs, names or paths in committed config.
  Private settings and `.agents/` hold machine-specific context.
- **The robot is an app runtime, not a development environment.** Project repositories,
  dependencies, builds and tests belong on the selected off-robot host. The Mac cloud relay
  was removed; a supported direct connection remains unresolved. Never treat failed cloud
  submission as permission to perform the requested development work on the robot.
- **Keep the repository lean.** Experiments live on branches; findings go in `docs/approach.md`.
  No unused entry points, optional UIs or spike code on `main`.
- New runtime dependencies go in `pyproject.toml`; run `uv lock` and commit `uv.lock`.
