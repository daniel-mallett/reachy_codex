# Architecture and verification record

Last updated: 6 November 2026. Current SDK/firmware pin: 1.14.0. Robot-side Codex inspected during
the lifecycle investigation: 0.166.0.

## The robot runs Codex

The Reachy Mini Wireless can run Codex's terminal app and native voice helper with the user's
account login. That removes the need for a Mac audio bridge or a separately implemented voice
agent. Codex owns conversation state, tools, approvals and audio; the Pollen app owns process
lifetime, gestures and antenna input. Codex's background server provides remote observation and
local event notifications.

The on-robot voice path, event gestures, tone reactions and desktop remote connection worked in
the preceding prototype. They are historical observations, not validation of the new lifecycle
implementation.

## Why lifecycle changed

The prototype ran Codex in an independent user service with `Restart=always`. Stopping the Reachy
app only stopped motion. Pollen's daemon power-off also leaves app processes running. Consequently
Codex could continue listening after the robot appeared asleep.

The Pollen app starts a unique transient systemd user service containing Codex's terminal,
background server, voice helper and descendants. A supervisor watches the app's Linux process
start time and a private lease; if the app dies or revokes the lease, the supervisor exits and
systemd terminates every process in that service. Cleanup never adopts or kills unrelated
Codex processes. The old always-on voice unit was stopped and disabled before implementation began.

App teardown stops the owned service. An independent daemon-state watch closes the session when
the robot stops, sleeps or changes app. An explicit app start gently wakes a sleeping robot before
starting Codex; a later sleep request stops Codex without automatically waking the robot again.

Voice opens only after an antenna tap. It closes on another tap or after five quiet minutes.
Cloud completion is gesture-only. Chimes and resting postures follow the actual voice-helper
state, so typing a command does not falsely announce that the microphone opened.

## Audio and camera

Codex's Linux audio configuration names Pollen's shared `reachymini_audio_src` (dsnoop) and
`reachymini_audio_sink` (dmix), preserving the hardware echo-cancellation route. Chimes must use
that playback device too. Opening the raw ALSA device or an exclusive PipeWire path can prevent
Codex from playing audio.

The hardware speaker PCM control was changed from 51/60 (−9 dB) to 57/60 (−3 dB), a 6 dB increase,
and the new control value was read back. This establishes the applied gain change, not perceived
speech loudness. Audible level, conversational echo/interruption and persistence after reboot
remain unverified.

In SDK 1.14.0, `media_backend="no_media"` asks the daemon to release all media, including the
camera. The app now uses the default backend. Its local GStreamer audio pipeline stays stopped
until explicitly started, which this app never does. The daemon can retain its camera while
Codex uses the shared ALSA devices. During the deployed app run the daemon reported media available
and `released=false`. The rendered camera preview was not assessed; video quality and simultaneous
voice remain unverified.

## Motion and antenna input

One `MotionController` uploads bounded, silent Pollen recordings and cancels only its active
upload ID. Speech wobble and face tracking remain disabled. Fixed lifecycle events coalesce;
contextual tone expressions are limited so they do not continuously interrupt motion.

Antenna detection compares present positions with commanded targets, suppressing readings during
commanded movement and a short settling interval. This avoids treating an expression as a user
tap and supports non-neutral resting antenna poses. Threshold behavior must still be checked
physically.

## Cloud dispatch

The onboard computer is an app runtime. Project repositories, development dependencies, builds
and tests belong in the user's existing Codex Cloud environment. The current Codex terminal still
has a local workspace; instructions to delegate coding do not enforce remote execution.

The installed CLI's cloud-environment lookup could not discover the published environment
available to the desktop. A Mac relay previously used an SSH Unix socket, a request journal,
`codex queue` and a dedicated desktop dispatcher chat. A read-only cloud smoke task completed
through that route and returned its result through the robot's CLI MCP connection. That proved
one handoff, not automatic cloud-only execution of subsequent work.

The user rejected the Mac and dispatcher dependency during the app review. The relay code,
dispatcher instructions and background cloud-completion watcher have been removed. This also
removes completion gestures until a replacement transport is implemented; voice and ordinary
event gestures do not depend on it. The removal does not move general-purpose agent tools to the
cloud or establish a new execution boundary.

The optional `cloud_tools` MCP now calls only the documented `codex cloud` CLI and is disabled in
the example configuration. It is usable only with a CLI-supported environment; failed cloud
requests return errors and never execute the requested task locally. A supported direct route to
the user's current published environment remains unresolved. The existing environment must be
preserved while that route is investigated.

Reports investigated during the CLI issue include [#50182](https://github.com/openai/codex/issues/50182),
[#56995](https://github.com/openai/codex/issues/56995) and
[#58145](https://github.com/openai/codex/issues/58145); recheck upstream before assuming a later
CLI still has the same limitation.

## Archived approaches

Two local development branches preserve the earlier prototypes. `mac-bridge` contains the
Core Audio process-tap, BlackHole virtual microphone, journaled Mac input switching and WebRTC
transport that were tested on hardware. `reachy-dot-experiment` contains the browser experiment.
The first GitHub snapshot starts with the onboard app.

The early direct app-server Realtime experiment worked with an ephemeral V2 session, while V3
rejected that client. No access checks were bypassed, and the spike was removed. Native Codex
voice now provides the supported account-level voice path used by the robot.

## Hardware acceptance on 6 November 2026

The deployed app started Codex's terminal and background server inside one unique systemd service.
No voice helper was present: startup left Codex voice closed. The daemon kept media available
with `released=false`.

Normal stop through the Pollen app manager removed both Codex processes and the owned service.
For the crash check, a fresh app was started and its owned Pollen process received `SIGKILL`.
Both Codex processes disappeared within 0.23 seconds. No voice helper opened during either check.
These results establish process cleanup with voice closed; they do not yet verify closing an
active microphone session.

A subsequent explicit app start with the motors disabled gently woke the robot to enabled mode,
then started Codex's terminal and background server with no voice helper. The daemon's
`goto_sleep` completed with motors disabled and no Codex processes remaining. The app did not
wake the robot again.

The daemon control power-off check started a fresh terminal and background server with no voice
helper, then called `POST /daemon/stop?goto_sleep=true`. The daemon reached `stopped`; both Codex
processes disappeared and no voice helper remained. The daemon was restarted with `wake_up=false`.
A subsequent terminal-only `SIGKILL` removed the old terminal and background server; the app
remained running and created a fresh owned service with both Codex processes and no voice helper.
The robot was left with the app running, voice closed and camera media available. The disabled
legacy `reachy-voice.service` file was removed from the robot. Every hardware check in this
acceptance record left the microphone closed.

The speaker's measured hardware gain was increased by 6 dB as recorded above. No listening test
was used to claim the quiet-speech problem resolved. At that stage the fake-based suite passed
161 tests; it does not substitute for the remaining live voice checks.

## Voice command submission correction

The first user antenna test detected taps but never started the voice helper. The app wrote
`/voice` and Enter in one burst. Codex 0.166.0's
[paste handling](https://github.com/openai/codex/blob/rust-v0.166.0/codex-rs/tui/src/bottom_pane/paste_burst.rs)
treats Enter inside its 120 ms paste window as a newline, leaving the command unsubmitted.
The preceding successful prototype sent text and Enter separately.

Voice commands now write their text, wait 200 ms, then submit Enter while retaining the lifecycle
lock. This applies to both opening and closing voice, including shutdown. Regression tests cover
submission order, failed writes, and a simultaneous stop. The fix is deployed. The user then
confirmed that an antenna tap produced a chime and greeting and that conversation worked well.
This live confirmation does not establish active-microphone shutdown behavior.

## Separate voice and conversation controls — 6 November 2026

The left antenna now toggles voice in the current conversation. A single tap on the
right antenna requests a fresh chat. SDK antenna order is right, left;
simultaneous pushes, missing readings and robot-generated motion require release before a tap can register.

Conversation changes run on a separate worker so a left tap and app shutdown can cancel a
pending microphone reopen. The switch preserves the actual listening state: an open connection
closes briefly and reopens only after the new chat is confirmed; an already closed microphone
stays closed. Existing conversations remain in history. Busy turns and pending voice starts
reject the request without interrupting them. New/error chimes report the outcome.

Codex 0.167.0's terminal is controlled with explicitly framed paste input, followed by Enter.
The earlier 200 ms separation alone does not establish that a busy terminal has consumed the
command. The initial implementation used temporary title acknowledgments, which leaked into
history during failed switches; that approach was removed. Native `/status` reports the selected
session UUID without changing chat names or sending model input. The terminal reader extracts
only that field during a status request and discards all other output. `/clear` is sent once,
without arguments, and a different selected UUID confirms the change. The selected thread's MCP
status is checked before switching because Codex can report an idle thread while its terminal
still blocks new-chat commands during tool startup. A failed switch requires an acknowledged
return to the old chat before voice can reopen; cancellation or an unconfirmed rollback leaves
the microphone closed. Switch feedback uses a separate melody, suppresses the intermediate
voice-close/open cues and finishes before the greeting is queued. Antennas are sampled every
50 ms; accepted or rejected right taps are logged for diagnosis.

After replacing title probes, one real Codex switch on Reachy confirmed a distinct selected
session while the microphone remained closed. The new confirmation cue completed ALSA playback
without an error. The temporary owned runtime stopped with no surviving owned processes, and
the Pollen app was restarted. Three empty validation artifacts from the old implementation were
archived; no unarchived marker names remained. All 214 fake tests passed. Physical tap
feel and switching during an audible voice session remain user checks; microphone-on preservation
and cancellation are covered by fake tests.

## Mac-hosted native client trial — 6 November 2026

**Rolled back at the user's request.** The main agent runs onboard again. The robot's private
remote configuration was moved aside, and the dedicated Mac TLS endpoint and login startup
were disabled. The trial's Mac voice setting was removed; robot Astra/medium, Spruce, antenna
controls and volume were preserved. The restarted app has a local terminal and app-server,
with no voice helper running. Existing chats and the shared Mac daemon were left intact.
Delegating a separate task to a Mac agent remains a future idea, not an implemented feature.

The robot app can now use Codex's native `--remote` client against the existing Mac daemon.
Robot audio and physical controls stay local; agent execution and workspace files are on the Mac.
Private `remote.json` selects the authenticated TLS endpoint, token file, remote cwd and CA bundle.
The robot's model and reasoning effort become explicit client launch preferences so new
chats retain them without modifying the Mac's model defaults. Native remote voice startup reads
the server's effective `realtime.voice` setting and ignores a client override. The Mac setting
was therefore temporarily set to Spruce during the trial.

The native CLI accepts root WebSocket endpoints only and rejects bearer authentication over
unencrypted non-loopback connections. The Mac trial therefore used a standard Caddy TLS frontend:
root route only, bearer authentication, robot/Mac LAN address allowlist, administration disabled,
forwarding to the existing daemon's Unix WebSocket `/rpc`. The robot trusts the private CA in its
own client certificate bundle. The Mac daemon was neither restarted nor duplicated.

The event follower and conversation switcher use the same remote endpoint. Initial native status
confirms the selected chat before voice can open. Subscriptions and reactions are scoped to that
chat; unrelated Mac work is ignored. Connection failure closes voice, with no automatic reopen
or local execution fallback. App shutdown terminates only its owned robot client/helper.

The robot connected with certificate verification; unauthenticated access was rejected. A native
client created a Mac-workspace chat using Astra/medium, and `command/exec` returned `Darwin`.
After MCP startup completed, a native fresh-chat switch succeeded with the microphone closed.
All 235 fake tests, Ruff, type checks and Pollen package validation passed. The user subsequently
confirmed that a voice request ran `uname -s` and spoke `Darwin`. Its persisted chat appeared in
the desktop Recents API, but Codex used an internal realtime-delegation wrapper as the title;
that existing chat was renamed `Reachy on Mac`. A weather lookup reached web search but returned
stale pages; a direct NWS observation request succeeded. The endpoint is LAN-specific and requires
the Mac to be awake.

## Remaining hardware acceptance

Verify app stop and crash while a deliberate voice session is open. Inspect the owned terminal,
background server and voice helper in each case. Terminal crash/restart passed with voice closed;
repeated-failure backoff is covered by fakes only. Restart must leave voice closed. Sleep, explicit
startup from sleep and daemon power-off passed with voice closed; these results do not establish microphone shutdown during an active call.

Physically check a deliberate antenna tap in resting and post-gesture poses, microphone
open/close, audible chimes, usable speech level, natural interruption/echo, and camera-view video
quality during voice. Check the speaker control again after reboot. Record observations rather
than inferring these results from a successful command or process launch.

Deployment and read-only status commands are in the [installation guide](../README.md#installation).
