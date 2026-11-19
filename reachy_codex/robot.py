"""Small HTTP helpers for daemon status and expressions-only motion."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

DEFAULT_PORT = 8000
HTTP_TIMEOUT = 4


def robot_url(address: str) -> str:
    """Normalise a user-supplied address into ``http://host:port`` for the daemon API."""
    url = address.strip().rstrip("/")
    if "://" not in url:
        url = f"http://{url}"
    parts = urlsplit(url)
    if parts.scheme != "http" or not parts.hostname or parts.username or parts.password:
        raise ValueError("Enter the robot's LAN hostname or IP, optionally with :8000.")
    if parts.path or parts.query or parts.fragment:
        raise ValueError("Enter a robot address without a path, query, or fragment.")
    port = parts.port or DEFAULT_PORT
    host = f"[{parts.hostname}]" if ":" in parts.hostname else parts.hostname
    return f"http://{host}:{port}"


def get_json(url: str) -> Any:
    with urlopen(url, timeout=HTTP_TIMEOUT) as response:
        return json.load(response)


def post(url: str) -> Any:
    with urlopen(Request(url, method="POST"), timeout=HTTP_TIMEOUT) as response:
        return json.load(response)


LIVELINESS_FEATURES = ("wobbling", "tracking")


def disable_liveliness(address: str) -> None:
    """Keep motion expressions-only; attempt both disables even if one endpoint fails.

    Tracking can override recorded head poses and speech wobble adds offsets to them. Neither
    is wanted in this companion session, and neither is re-enabled after a gesture or on exit.
    """
    base = robot_url(address)
    errors = []
    for feature in LIVELINESS_FEATURES:
        try:
            post(f"{base}/api/media/{feature}/disable")
        except Exception as exc:
            errors.append(f"{feature}: {exc}")
    if errors:
        raise RuntimeError("Could not disable automatic motion: " + "; ".join(errors))


def status(address: str) -> dict[str, Any]:
    base = robot_url(address)
    daemon = get_json(f"{base}/api/daemon/status")
    media = get_json(f"{base}/api/media/status")
    app = get_json(f"{base}/api/apps/current-app-status")
    return {"url": base, "daemon": daemon, "media": media, "current_app": app}
