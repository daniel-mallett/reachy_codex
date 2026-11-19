"""Refresh the bundled Pollen recordings from the pinned dataset revision and rebuild catalog.json.

Run only when deliberately moving to a new upstream revision; update PROVENANCE.md alongside.
"""

from __future__ import annotations

import hashlib
import json
import ssl
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.request import urlopen

import certifi

REVISION = "873ae49f0b89114b7e535eff0c1f7560d21d9357"
DATASET = "pollen-robotics/reachy-mini-emotions-library"
ROOT = Path(__file__).resolve().parents[1] / "reachy_codex" / "assets"
TLS = ssl.create_default_context(cafile=certifi.where())


def fetch(path: str) -> tuple[str, dict[str, Any]]:
    with urlopen(
        f"https://huggingface.co/datasets/{DATASET}/resolve/{REVISION}/{path}",
        timeout=30,
        context=TLS,
    ) as response:
        data = response.read()
    move = json.loads(data)
    if not move.get("time") or not move.get("set_target_data"):
        raise ValueError(f"Missing trajectory in {path}")
    (ROOT / path).write_bytes(data)
    return path.removesuffix(".json"), {
        "description": move.get("description", ""),
        "duration": move["time"][-1],
        "frames": len(move["set_target_data"]),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def main() -> None:
    with urlopen(
        f"https://huggingface.co/api/datasets/{DATASET}/tree/{REVISION}", timeout=30, context=TLS
    ) as response:
        paths = sorted(
            item["path"] for item in json.load(response) if item["path"].endswith(".json")
        )
    ROOT.mkdir(parents=True, exist_ok=True)
    with ThreadPoolExecutor(max_workers=8) as executor:
        recordings = dict(executor.map(fetch, paths))
    index = {"dataset": DATASET, "revision": REVISION, "recordings": recordings}
    (ROOT / "catalog.json").write_text(json.dumps(index, indent=2) + "\n")
    print(
        json.dumps(
            {
                "recordings": len(recordings),
                "total_frames": sum(m["frames"] for m in recordings.values()),
            }
        )
    )


if __name__ == "__main__":
    main()
