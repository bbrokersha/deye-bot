"""Tests for the JSON state file."""

from __future__ import annotations

import json
from pathlib import Path

from deye_bot.storage import LiveSession, Storage
from tests.conftest import NOW


def test_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    storage = Storage(path)
    storage.state.low_battery_threshold = 25
    storage.state.grid_on = False
    storage.state.grid_off_since = NOW
    storage.state.low_battery_notified = True
    storage.state.live[111] = LiveSession(message_id=42, started_at=NOW)
    storage.save()

    restored = Storage(path).state
    assert restored == storage.state
    assert not list(tmp_path.glob(".state-*.tmp"))  # temp file renamed away


def test_missing_file_gives_defaults(tmp_path: Path) -> None:
    state = Storage(tmp_path / "nope.json").state
    assert state.grid_on is None and state.live == {} and state.low_battery_threshold is None


def test_broken_file_is_moved_aside(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{not json", encoding="utf-8")

    storage = Storage(path)

    assert storage.state.grid_on is None
    assert (tmp_path / "state.broken.json").exists()
    storage.save()
    assert json.loads(path.read_text(encoding="utf-8"))["grid_on"] is None
