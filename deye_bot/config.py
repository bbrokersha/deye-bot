"""Application settings loaded from environment variables / `.env`."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dotenv import load_dotenv

# Project root: the directory that contains the `deye_bot` package.
# Paths are resolved from here so the bot works no matter which working
# directory the process was started from (e.g. a PythonAnywhere always-on task).
PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_BASE_URL = "https://eu1-developer.deyecloud.com/v1.0"


class ConfigError(Exception):
    """Raised when required settings are missing or invalid."""


@dataclass(frozen=True)
class DeyeCredentials:
    app_id: str
    app_secret: str = field(repr=False)
    email: str = field(repr=False)
    password: str = field(repr=False)
    base_url: str = DEFAULT_BASE_URL


@dataclass(frozen=True)
class Settings:
    # Secrets are excluded from repr() so they never end up in logs.
    telegram_bot_token: str = field(repr=False)
    deye: DeyeCredentials
    allowed_chat_ids: frozenset[int]
    battery_capacity_kwh: float
    low_battery_threshold: int
    timezone: ZoneInfo
    cache_ttl_seconds: int = 60
    monitor_interval_seconds: int = 180
    live_interval_seconds: int = 60
    live_max_minutes: int = 120
    stale_alert_minutes: int = 15
    # Exact measure point keys from /device/latest. Empty = auto-detect.
    grid_signal_key: str | None = None
    ups_load_key: str | None = None
    # Lvivoblenergo outage group, e.g. "3.1". None = the schedule is turned off.
    outage_group: str | None = None
    outage_notify_before_min: int = 30
    # Charge at which the inverter shuts down, and the share of energy that reaches the load.
    battery_min_soc: float = 20.0
    battery_efficiency: float = 0.9
    # Warn when the load is above this during an outage (/load overrides it).
    high_load_w: int = 2000
    log_level: str = "INFO"
    data_dir: Path = PROJECT_ROOT / "data"
    log_dir: Path = PROJECT_ROOT / "logs"


def _require(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ConfigError(f"Environment variable {name} is required (see .env.example)")
    if "replace-me" in value or value == "you@example.com":
        raise ConfigError(f"{name} still has the placeholder value from .env.example, fill it in .env")
    return value


def _parse_float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw.replace(",", "."))
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if value <= 0:
        raise ConfigError(f"{name} must be positive, got {raw!r}")
    return value


def _parse_int(name: str, default: int, *, low: int, high: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}, got {value}")
    return value


def _parse_share(name: str, default: float, *, low: float, high: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw.replace(",", "."))
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low:g} and {high:g}, got {raw!r}")
    return value


def _parse_chat_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError as exc:
            raise ConfigError(f"ALLOWED_CHAT_IDS contains a non-numeric id: {part!r}") from exc
    if not ids:
        raise ConfigError("ALLOWED_CHAT_IDS must contain at least one chat id")
    return frozenset(ids)


def _parse_outage_group() -> str | None:
    group = os.getenv("OUTAGE_GROUP", "").strip()
    if group and not re.fullmatch(r"[1-6]\.[12]", group):
        raise ConfigError(f"OUTAGE_GROUP must look like 3.1 (1.1 to 6.2), got {group!r}")
    return group or None


def _parse_base_url() -> str:
    url = (os.getenv("DEYE_BASE_URL", "").strip() or DEFAULT_BASE_URL).rstrip("/")
    # A common mistake is pasting the developer portal address instead of the API one.
    if "://developer.deyecloud.com" in url or not url.endswith("/v1.0"):
        raise ConfigError(
            f"DEYE_BASE_URL looks wrong: {url!r}. Use the API address of your region, "
            f"e.g. {DEFAULT_BASE_URL} (Europe) or https://us1-developer.deyecloud.com/v1.0 (US)"
        )
    return url


def load_deye_credentials() -> DeyeCredentials:
    """Only the Deye Cloud part of the settings (used by the probe script)."""
    return DeyeCredentials(
        app_id=_require("DEYE_APP_ID"),
        app_secret=_require("DEYE_APP_SECRET"),
        email=_require("DEYE_EMAIL"),
        password=_require("DEYE_PASSWORD"),
        base_url=_parse_base_url(),
    )


def load_env(env_file: Path | None = None) -> None:
    """Load `.env` from the project root. Real environment variables win."""
    load_dotenv(env_file or PROJECT_ROOT / ".env", override=False)


def load_settings(env_file: Path | None = None) -> Settings:
    """Read and validate all bot settings."""
    load_env(env_file)

    tz_name = os.getenv("TZ_NAME", "").strip() or "Europe/Kyiv"
    try:
        timezone = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"Unknown time zone in TZ_NAME: {tz_name!r}") from exc

    return Settings(
        telegram_bot_token=_require("TELEGRAM_BOT_TOKEN"),
        deye=load_deye_credentials(),
        allowed_chat_ids=_parse_chat_ids(_require("ALLOWED_CHAT_IDS")),
        battery_capacity_kwh=_parse_float("BATTERY_CAPACITY_KWH", 5.12),
        low_battery_threshold=_parse_int("LOW_BATTERY_THRESHOLD", 30, low=1, high=99),
        timezone=timezone,
        cache_ttl_seconds=_parse_int("CACHE_TTL_SECONDS", 60, low=10, high=3600),
        monitor_interval_seconds=_parse_int("MONITOR_INTERVAL_SECONDS", 180, low=60, high=1800),
        # Telegram and the API quota: never edit the live message more often than once a minute.
        live_interval_seconds=_parse_int("LIVE_INTERVAL_SECONDS", 60, low=60, high=600),
        live_max_minutes=_parse_int("LIVE_MAX_MINUTES", 120, low=5, high=1440),
        stale_alert_minutes=_parse_int("STALE_ALERT_MINUTES", 15, low=5, high=240),
        grid_signal_key=os.getenv("GRID_SIGNAL_KEY", "").strip() or None,
        ups_load_key=os.getenv("UPS_LOAD_KEY", "").strip() or None,
        outage_group=_parse_outage_group(),
        outage_notify_before_min=_parse_int("OUTAGE_NOTIFY_BEFORE_MIN", 30, low=5, high=180),
        battery_min_soc=_parse_share("BATTERY_MIN_SOC", 20.0, low=0, high=90),
        battery_efficiency=_parse_share("BATTERY_EFFICIENCY", 0.9, low=0.5, high=1),
        high_load_w=_parse_int("HIGH_LOAD_W", 2000, low=100, high=20000),
        log_level=os.getenv("LOG_LEVEL", "").strip().upper() or "INFO",
    )
