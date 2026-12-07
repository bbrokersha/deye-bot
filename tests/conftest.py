"""Shared test helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from deye_bot.config import DeyeCredentials, Settings
from deye_bot.deye_client import DataPoint, Snapshot

KYIV = ZoneInfo("Europe/Kyiv")
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def make_snapshot(points: dict[str, tuple[str, str]] | None = None, **kwargs) -> Snapshot:
    """Snapshot with sensible defaults; `points` maps key -> (value, unit)."""
    base = dict(
        station_id=1,
        battery_soc=50.0,
        battery_power=None,
        charge_power=None,
        discharge_power=None,
        consumption_power=None,
        generation_power=None,
        grid_power=None,
        purchase_power=None,
        wire_power=None,
        updated_at=NOW - timedelta(minutes=3),
        fetched_at=NOW,
        device_points={k: DataPoint(k, v, u) for k, (v, u) in (points or {}).items()},
    )
    base.update(kwargs)
    return Snapshot(**base)


def make_settings(tmp_path: Path, **kwargs) -> Settings:
    base = dict(
        telegram_bot_token="123:abc",
        deye=DeyeCredentials(app_id="a", app_secret="s", email="e@x.y", password="p"),
        allowed_chat_ids=frozenset({111}),
        battery_capacity_kwh=5.12,
        low_battery_threshold=30,
        timezone=KYIV,
        data_dir=tmp_path,
        log_dir=tmp_path,
    )
    base.update(kwargs)
    return Settings(**base)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)
