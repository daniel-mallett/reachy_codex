---
title: Reachy Codex
emoji: 👋
colorFrom: red
colorTo: blue
sdk: static
pinned: false
license: apache-2.0
short_description: Codex voice and gestures on a Reachy Mini Wireless
tags:
 - reachy_mini
 - reachy_mini_python_app
---

# Reachy × Codex

Reachy Codex is a Python app for **Reachy Mini Wireless**. Start it in Reachy Mini Control,
then tap an antenna to talk through the robot's microphone and speaker. The app manages antenna
input, listening cues, expressive motion and the lifetime of the robot's Codex session.
Codex CLI supplies voice, conversation history, authentication, tools and approvals.

## Installation

Use a Reachy Mini Wireless with firmware and SDK **1.14.0**, Python 3.12 in Pollen's app
environment (`/venvs/apps_venv`), and a working systemd user service manager. Install Codex CLI
separately and sign in as the robot user that runs the app. The account needs access to Codex
voice and remote control. The app looks for `codex` in `~/.local/bin`, `/usr/local/bin`,
`/usr/bin` and `/bin`.

1. In a shell on the robot, install the package into Pollen's app environment. This command
   requires Git and read access to the repository.

   ```sh
   /venvs/apps_venv/bin/python -m pip install git+https://github.com/daniel-mallett/reachy_codex.git
   ```

2. Merge the following audio settings into the robot user's `~/.codex/config.toml`. Keep your
   existing sandbox and approval settings. [Example configuration](codex/config.example.toml)

   ```toml
   [audio]
   microphone = "reachymini_audio_src"
   speaker = "reachymini_audio_sink"
   ```

3. Open Reachy Mini Control and start **Reachy Codex**. Voice starts closed. Tap the robot's
   left antenna and listen for the rising chime before speaking.

## Daily use

Start **Reachy Codex** in Reachy Mini Control. Tap **Reachy's left antenna** to open or close
voice in the current conversation. **Tap Reachy's right antenna** to start a new
conversation.
Left and right are from the robot's perspective: the new-chat antenna is on your left when
you face Reachy.

Changing conversations preserves the microphone's on/off state. An open voice connection
briefly closes while Codex switches, then reopens in the new chat; a closed microphone stays
closed. A distinct chime confirms the switch before the greeting, and the previous chat stays in
history. Codex must finish its current turn or approval before switching; a
rejected switch gives an error chime. A left tap during a switch cancels any pending reopen.

The microphone also closes after five quiet minutes, retaining the current conversation.
Startup and reconnection never open the microphone by themselves.

A rising chime and raised listening posture indicate that Codex's voice helper has opened. A
falling chime and lowered resting posture indicate that it has closed. Check the app's journal
for `Voice ON` / `Voice OFF` when diagnosing a tap. Recorded expressions temporarily move the robot
away from its resting posture; the chime and process state are the listening indicators.

Stopping the app stops its Codex terminal, voice helper and any local background server it
started. The app watches the daemon so that putting the robot to sleep or stopping the daemon
also ends the session.

Voice conversations, process cleanup with voice closed, and fresh-chat switching with voice closed
have been tested on the robot. Shutdown and fresh-chat switching during an active voice session
still need hardware verification. [Hardware verification record](docs/approach.md)

### Remote agent host

By default the agent runs on the robot. To use a remote workspace, configure an existing Codex
server that the robot can reach.

The app uses Codex's native `--remote` client when
`~/.config/reachy-codex/remote.json` exists on the robot. This private file contains the server's
root WebSocket `url`, an absolute remote workspace `cwd`, and an absolute `token_file` path.
An optional `ca_file` supplies the server's certificate authority. The token file must belong to
the robot user, have owner-only permissions, and contain a token of at least 32 characters with
no internal whitespace. Network endpoints must use authenticated TLS (`wss://`). Microphone, speaker, antenna input and movement stay on
Reachy; terminal commands and project files belong to the selected server's host.

Model and reasoning effort are forwarded from the robot's preferences. Remote voice selection
comes from the server's effective `realtime.voice` setting for the chat workspace; a client-side
voice override is ignored by Codex 0.167. Changing that server setting takes effect on the next
voice start, without restarting the app.

The client, conversation switcher and event follower use the same endpoint. Only the selected
chat can trigger robot reactions. A connection failure closes voice; recovery never opens it or
switches execution back to the robot. Stopping the robot app leaves the remote server running.
To return to local mode, stop the app, move the private remote configuration aside, and restart.

## Architecture

```text
Pollen app manager
  -> Reachy Codex app
       -> unique systemd service: Codex terminal + background server + voice helper
       -> Codex app-server event follower
       -> one silent-motion controller
       -> antenna input, robot-state watch, listening indicators

Codex voice <-> Pollen shared ALSA devices <-> robot microphone/speaker
```

The robot uses Codex's terminal voice implementation and its existing account login. No separate
Realtime API integration or API key is needed. The app does not log captions or transcripts.
It follows the selected server for lifecycle events and speech tone. Codex handles approval
requests directly with the user.

Motion uses the pinned Pollen recordings through `MotionController`: motion-only uploads,
limited amplitude, and cancellation by the active upload's ID. Speech wobble and face tracking
stay disabled. Each fixed event has a readable recording; tone-selected expressions are rate
limited. A completed response means it is your turn, not that a task succeeded.

Codex uses `reachymini_audio_src` and `reachymini_audio_sink`, the robot's shared ALSA routes.
Chimes use that same playback route. The SDK's media backend is left at its default so the daemon
retains its camera; this app never starts SDK audio capture or playback.

## Deploying a development checkout

To update an existing installation from your development machine, clone the repo and use the
included deployment helper. Replace `robot-host` with your robot's hostname. The helper needs
key-authenticated SSH and a verified host key. It installs the checkout with `--no-deps` and
uses the runtime dependencies already in Pollen's app environment.

```sh
git clone https://github.com/daniel-mallett/reachy_codex.git
cd reachy_codex
python3 scripts/robot.py status pollen@robot-host
python3 scripts/robot.py deploy pollen@robot-host
```

If the robot's verified host key is stored outside `~/.ssh/known_hosts`, set its path first:

```sh
export REACHY_SSH_KNOWN_HOSTS=/path/to/pinned/known_hosts
```

`status` reports daemon, app, media, Codex processes and owned services. `deploy` refuses an active
voice helper or another running app, stops Reachy Codex, preserves the previous checkout in a
numbered backup, and installs the new checkout at `~/reachy-codex`. It leaves the app stopped;
start it in Reachy Mini Control when ready. Host-key checking stays enabled.

## Cloud work

The robot should run and manage Reachy apps. Project repositories, development dependencies,
builds and tests belong in the user's existing Codex Cloud environment.

The Mac relay, dispatcher integration and background cloud-completion watcher have been removed.
The installed CLI could not discover the current published environment, and a supported direct
replacement remains unresolved. Voice and gestures work independently of cloud task dispatch.

`reachy_codex.cloud_tools` remains an optional adapter for environments the installed
`codex cloud` CLI actually supports. It is disabled in the example configuration. Enable it only
after verifying the intended environment through that CLI; failed submissions return an error
and never execute the task locally. This adapter does not relocate the robot's Codex session
or prevent that session from using its other local tools. Cloud-only project execution is still
an architectural requirement, not a completed capability. See the
[architecture record](docs/approach.md#cloud-dispatch).

## Development

```sh
uv sync --group dev
uv run pre-commit install
uv run ruff check .
uv run ruff format --check .
uv run ty check
uv run pytest -q
uv run reachy-mini-app-assistant check .
```

Lint, formatting, types and fake-based tests must pass before a commit. CI checks macOS and Linux.
Tests do not connect to hardware, open media, discover robots, or modify audio defaults. The app launcher refuses to run
on a Mac or without the robot's local daemon. Contributor rules are in [AGENTS.md](AGENTS.md).

[Architecture decisions and outstanding verification](docs/approach.md) distinguish historical
hardware results from the current lifecycle changes.

## License and recordings

Code is [Apache-2.0](LICENSE). The 85 bundled recordings are byte-exact upstream files from
Pollen Robotics' [Reachy Mini Emotions Library](https://huggingface.co/datasets/pollen-robotics/reachy-mini-emotions-library),
pinned by revision and SHA-256; see [provenance](reachy_codex/assets/PROVENANCE.md).
