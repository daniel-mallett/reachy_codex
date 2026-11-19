import json

import pytest

from reachy_codex import catalog
from reachy_codex.catalog import CATALOG, INTENTS, original, resolve, search


def test_resolve_accepts_aliases_intents_and_exact_names():
    assert resolve("yes") == "yes1"
    assert resolve("attentive") == "attentive1"
    assert resolve("happy", 0) == "cheerful1"
    assert resolve("happy", 1) == "enthusiastic1"
    assert resolve("happy", 2) == "cheerful1"  # Variants wrap around.
    assert resolve(" Amazed1.json ") == "amazed1"
    for bad in ("not-a-recording", "x" * 81, ""):
        with pytest.raises(ValueError):
            resolve(bad)


def test_every_intent_points_at_bundled_recordings():
    for choices in INTENTS.values():
        assert all(name in CATALOG for name in choices)


def test_bundled_recordings_match_the_pinned_catalog():
    assert len(CATALOG) == 85
    for name, info in CATALOG.items():
        move = original(name)
        assert len(move["set_target_data"]) == info["frames"]
        assert move["time"][-1] == pytest.approx(info["duration"])


def test_tampered_recording_is_rejected(monkeypatch, tmp_path):
    move = json.loads((catalog.ASSETS / "yes1.json").read_text())
    move["description"] = "edited"
    (tmp_path / "yes1.json").write_text(json.dumps(move))
    monkeypatch.setattr(catalog, "ASSETS", tmp_path)
    original.cache_clear()
    try:
        with pytest.raises(ValueError, match="integrity"):
            original("yes1")
    finally:
        original.cache_clear()


def test_search_is_case_insensitive_and_bounded():
    names = [match["name"] for match in search("ATTENTIVE1")]
    assert "attentive1" in names
    assert set(search()[0]) == {"name", "description", "duration"}
    assert len(search("", 100)) == 12
    assert len(search("", 0)) == 1
    assert search("zzz-no-such-recording") == []
