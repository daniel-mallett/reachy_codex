"""Pinned Pollen recordings and semantic selection; descriptions never enter model context."""

from __future__ import annotations

import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

import numpy as np

ASSETS = Path(__file__).parent / "assets"
INDEX: dict[str, Any] = json.loads((ASSETS / "catalog.json").read_text())
CATALOG: dict[str, dict[str, Any]] = INDEX["recordings"]
ALIASES = {"attentive": "attentive1", "yes": "yes1"}
INTENTS: dict[str, tuple[str, ...]] = {
    "acknowledge": ("understanding1", "yes1", "understanding2"),
    "curious": ("curious1", "inquiring1", "inquiring2"),
    "thinking": ("thoughtful1", "thoughtful2"),
    "happy": ("cheerful1", "enthusiastic1"),
    "amused": ("laughing1", "laughing2"),
    "surprised": ("surprised1", "amazed1", "surprised2"),
    "confused": ("confused1", "uncertain1", "lost1"),
    "concern": ("anxiety1", "uncomfortable1"),
    "grateful": ("grateful1", "helpful2"),
    "celebrate": ("success1", "success2", "proud1"),
    "no": ("no1", "no_excited1"),
    "calm": ("calming1", "serenity1"),
    "oops": ("oops1", "oops2"),
    "waiting": ("waiting", "inquiring1"),
}

# Hard bounds applied to every uploaded frame, whatever amplitude is requested.
MAX_HEAD_ROTATION_DEG = 35.0
MAX_HEAD_TRANSLATION_M = 0.025
MAX_ANTENNA_RAD = 1.1
MAX_BODY_YAW_RAD = 0.45
MAX_SEARCH_RESULTS = 12


def resolve(cue: str, variant: int = 0) -> str:
    """Map an intent, alias, or exact recording name to one catalog entry."""
    if not isinstance(cue, str) or len(cue) > 80:
        raise ValueError("Use a short expression intent or exact Pollen recording name.")
    key = cue.strip().lower().removesuffix(".json")
    key = ALIASES.get(key, key)
    if key in INTENTS:
        choices = INTENTS[key]
        return choices[variant % len(choices)]
    if key in CATALOG:
        return key
    raise ValueError(
        "Unknown expression. Use a supported intent or an exact Pollen recording name."
    )


@lru_cache(maxsize=len(CATALOG))
def original(name: str) -> dict[str, Any]:
    """Load one pinned recording, refusing any file that no longer matches the catalog hash."""
    data = (ASSETS / f"{name}.json").read_bytes()
    if hashlib.sha256(data).hexdigest() != CATALOG[name]["sha256"]:
        raise ValueError(f"Recording integrity check failed: {name}")
    return json.loads(data)


def load_move(cue: str, amplitude: float = 0.85, max_duration: float = 10.0) -> dict[str, Any]:
    """Scale a recording toward the neutral pose and clamp it to the hard bounds above.

    Rotation is interpolated on SO(3) so every frame stays a rigid pose; timing is unchanged.
    """
    from reachy_mini.utils.interpolation import linear_pose_interpolation

    if not 0.1 <= amplitude <= 1.0 or not 0.2 <= max_duration <= 15:
        raise ValueError("Invalid gesture amplitude or duration bound.")
    source = original(resolve(cue))
    times, frames = [], []
    for stamp, raw in zip(source["time"], source["set_target_data"], strict=True):
        if stamp > max_duration:
            break
        head = np.array(raw["head"], dtype=float)
        angle = np.arccos(np.clip((np.trace(head[:3, :3]) - 1) / 2, -1, 1))
        factor = float(min(amplitude, np.deg2rad(MAX_HEAD_ROTATION_DEG) / max(angle, 1e-8)))
        head = linear_pose_interpolation(np.eye(4), head, factor)
        head[:3, 3] = np.clip(head[:3, 3], -MAX_HEAD_TRANSLATION_M, MAX_HEAD_TRANSLATION_M)
        frame = dict(raw, head=head.tolist())
        frame["antennas"] = np.clip(
            np.array(raw["antennas"]) * amplitude, -MAX_ANTENNA_RAD, MAX_ANTENNA_RAD
        ).tolist()
        frame["body_yaw"] = float(
            np.clip((raw.get("body_yaw") or 0) * amplitude, -MAX_BODY_YAW_RAD, MAX_BODY_YAW_RAD)
        )
        times.append(stamp)
        frames.append(frame)
    if not frames:
        raise ValueError("Recording contains no frames inside the playback bound.")
    return {"description": source.get("description", ""), "time": times, "set_target_data": frames}


def search(query: str = "", limit: int = 8) -> list[dict[str, Any]]:
    """Case-insensitive substring search over names and descriptions, bounded to 1-12 results."""
    query = query.lower().strip()
    matches = [
        (name, info)
        for name, info in CATALOG.items()
        if query in name.lower() or query in info["description"].lower()
    ]
    return [
        {"name": name, "description": info["description"], "duration": info["duration"]}
        for name, info in matches[: max(1, min(limit, MAX_SEARCH_RESULTS))]
    ]
