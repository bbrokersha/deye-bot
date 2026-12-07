"""Print raw Deye Cloud responses for your station, with personal data masked.

Usage (from the project root):

    python -m deye_bot.probe > probe.txt

Needs only the DEYE_* variables from `.env`. Serial numbers, station name,
address, coordinates and contacts are masked, so the output is safe to share.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import asyncio  # noqa: E402
import json  # noqa: E402
import logging  # noqa: E402
from typing import Any  # noqa: E402

from deye_bot.config import ConfigError, load_deye_credentials, load_env  # noqa: E402
from deye_bot.deye_client import DeyeClient, DeyeError  # noqa: E402

SENSITIVE_KEYS = {
    "locationAddress", "locationLat", "locationLng",
    "contactPhone", "ownerName", "deviceId", "requestId",
}
# Serial numbers and the station name are masked by value instead (see probe()),
# because "name"-like keys also appear in measure point data we want to see.


def mask(value: str) -> str:
    return value[:2] + "*" * max(0, len(value) - 4) + value[-2:] if len(value) > 4 else "****"


def scrub(data: Any, secrets: set[str]) -> Any:
    """Recursively mask sensitive fields and any occurrence of known serials."""
    if isinstance(data, dict):
        return {
            k: "<masked>" if k in SENSITIVE_KEYS and v not in (None, "") else scrub(v, secrets)
            for k, v in data.items()
        }
    if isinstance(data, list):
        return [scrub(v, secrets) for v in data]
    if isinstance(data, str):
        for secret in secrets:
            data = data.replace(secret, mask(secret))
        return data
    return data


def dump(title: str, data: Any, secrets: set[str]) -> None:
    print(f"\n===== {title} =====")
    print(json.dumps(scrub(data, secrets), ensure_ascii=False, indent=2))


async def probe() -> None:
    async with DeyeClient(load_deye_credentials(), max_attempts=2) as client:
        stations = await client.station_list()
        if not stations:
            print("No stations found in this account.")
            return
        station_id = int(stations[0]["id"])

        devices = await client.station_devices(station_id)
        serials = {str(d["deviceSn"]) for d in devices if d.get("deviceSn")}
        serials |= {str(s["name"]) for s in stations if s.get("name")}
        inverters = [str(d["deviceSn"]) for d in devices if d.get("deviceType") == "INVERTER"]

        dump("station/list", stations, serials)
        dump("station/device", devices, serials)
        dump("station/latest", await client.station_latest(station_id), serials)

        if not inverters:
            print("\nNo INVERTER device found, skipping device endpoints.")
            return
        dump("device/measurePoints", await client.device_measure_points(inverters[0]), serials)
        dump("device/latest", await client.device_latest(inverters[:1]), serials)


def main() -> None:
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    load_env()
    try:
        asyncio.run(probe())
    except ConfigError as exc:
        sys.exit(f"Configuration error: {exc}")
    except DeyeError as exc:
        sys.exit(f"Deye Cloud error: {exc}")


if __name__ == "__main__":
    main()
