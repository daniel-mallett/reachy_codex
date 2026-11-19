# Recorded motion provenance

Authors: Pollen Robotics / Reachy Mini Emotions Library contributors.
Dataset: https://huggingface.co/datasets/pollen-robotics/reachy-mini-emotions-library
Pinned revision: `873ae49f0b89114b7e535eff0c1f7560d21d9357` (Apache-2.0; license text in `LICENSE`,
upstream dataset card in `README.md`).

All 85 `<name>.json` motion files of that revision are cached here byte-for-byte. `catalog.json`
records each file's description, duration, frame count and SHA-256; `reachy_codex.catalog` refuses
any file whose hash no longer matches. Refresh with `scripts/sync_emotions.py` only when deliberately
moving to a new upstream revision, and update this file. The companion `.ogg` sounds are not
downloaded or uploaded: the companion plays motion only.

## Runtime scaling

Before upload every head pose is interpolated toward the identity pose with the SDK's rigid-pose
interpolation (`linear_pose_interpolation`), so rotations stay valid. Deliberate expressions and task
events use amplitude 0.85; automatic activity cues use 0.65 (start) and 0.72 (end). Independently of
the amplitude, each frame is clamped to at most 35° of head rotation, ±25 mm of head translation,
±1.1 rad of antenna travel and ±0.45 rad of body yaw, and playback is cut at 10 s (4 s for task
events, 3 s for activity cues). Timing is otherwise unchanged. The daemon approaches the first pose
over 0.65 s and plays at 50 Hz. No collision setting is changed.

These are numerical bounds, not a physical comfort or collision certification. The `yes1` nod used
as a speaking cue signals activity only; it does not imply agreement with the content.

Tag for derivatives: `reachy_mini_community_moves`.
