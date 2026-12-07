"""Async client for the Deye Cloud OpenAPI.

Endpoints and fields follow the official Swagger spec
(https://eu1-developer.deyecloud.com/v2/api-docs):

* ``POST /account/token?appId=..``  -> accessToken, expiresIn (seconds)
* ``POST /station/list``            -> stationList[].id
* ``POST /station/device``          -> deviceListItems[].deviceSn / deviceType
* ``POST /station/latest``          -> batterySOC, batteryPower, chargePower, ...
* ``POST /device/latest``           -> deviceDataList[].dataList[{key, value, unit}]
* ``POST /device/measurePoints``    -> measure point keys of a device

The spec has no refresh-token endpoint, so an expired or rejected token is
handled by logging in again.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

import httpx

from deye_bot.config import DeyeCredentials

log = logging.getLogger(__name__)

# Error code returned when the token is missing/invalid ("auth token not found").
AUTH_ERROR_CODES = frozenset({"2101017"})
# Re-login a bit before the token actually expires.
TOKEN_EXPIRY_MARGIN_S = 300
# Used when the token response has no usable expiresIn.
DEFAULT_TOKEN_TTL_S = 3600
MAX_RETRY_AFTER_S = 30.0


class DeyeError(Exception):
    """Base class for all Deye Cloud errors."""


class DeyeAuthError(DeyeError):
    """Login failed: wrong AppID/AppSecret/email/password."""


class DeyeApiError(DeyeError):
    """The API answered, but with an error or an unexpected payload."""

    def __init__(self, message: str, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class DeyeUnavailableError(DeyeError):
    """Deye Cloud could not be reached (network error, timeout, 429/5xx)."""


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class DataPoint:
    """One measure point from ``/device/latest`` (e.g. key="Battery SOC")."""

    key: str
    value: str
    unit: str | None = None

    @property
    def number(self) -> float | None:
        return to_float(self.value)


@dataclass(frozen=True)
class Snapshot:
    """Latest state of the station.

    Field names mirror the ``/station/latest`` keys. Power values are in W.
    """

    station_id: int
    battery_soc: float | None
    battery_power: float | None
    charge_power: float | None
    discharge_power: float | None
    consumption_power: float | None
    generation_power: float | None
    grid_power: float | None
    purchase_power: float | None
    wire_power: float | None
    updated_at: datetime | None
    fetched_at: datetime
    inverter_sn: str | None = None
    device_points: dict[str, DataPoint] = field(default_factory=dict)
    device_collected_at: datetime | None = None

    @classmethod
    def from_api(
        cls,
        station_id: int,
        station_latest: dict[str, Any],
        device_latest: dict[str, Any] | None = None,
        *,
        inverter_sn: str | None = None,
        fetched_at: datetime | None = None,
    ) -> Snapshot:
        points: dict[str, DataPoint] = {}
        collected_at = None
        if device_latest:
            for device in device_latest.get("deviceDataList") or []:
                if inverter_sn and device.get("deviceSn") != inverter_sn:
                    continue
                collected_at = parse_timestamp(device.get("collectionTime"))
                for item in device.get("dataList") or []:
                    key = item.get("key")
                    if isinstance(key, str) and key:
                        points[key] = DataPoint(key, str(item.get("value", "")), item.get("unit"))
                break

        s = station_latest
        return cls(
            station_id=station_id,
            battery_soc=to_float(s.get("batterySOC")),
            battery_power=to_float(s.get("batteryPower")),
            charge_power=to_float(s.get("chargePower")),
            discharge_power=to_float(s.get("dischargePower")),
            consumption_power=to_float(s.get("consumptionPower")),
            generation_power=to_float(s.get("generationPower")),
            grid_power=to_float(s.get("gridPower")),
            purchase_power=to_float(s.get("purchasePower")),
            wire_power=to_float(s.get("wirePower")),
            updated_at=parse_timestamp(s.get("lastUpdateTime")),
            fetched_at=fetched_at or datetime.now(timezone.utc),
            inverter_sn=inverter_sn,
            device_points=points,
            device_collected_at=collected_at,
        )


def to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def parse_timestamp(value: Any) -> datetime | None:
    """Parse a Unix timestamp (seconds or milliseconds, number or string)."""
    number = to_float(value)
    if number is None or number <= 0:
        return None
    if number > 1e12:  # milliseconds
        number /= 1000
    try:
        return datetime.fromtimestamp(number, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #


class DeyeClient:
    """Deye Cloud client with token management, retries and a short TTL cache."""

    def __init__(
        self,
        credentials: DeyeCredentials,
        *,
        cache_ttl: float = 60,
        timeout: float = 15,
        max_attempts: int = 3,
        backoff: float = 1.0,
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._creds = credentials
        self._cache_ttl = cache_ttl
        self._max_attempts = max(1, max_attempts)
        self._backoff = backoff
        self._clock = clock
        self._http = http or httpx.AsyncClient(timeout=httpx.Timeout(timeout))
        self._owns_http = http is None

        self._token: str | None = None
        self._token_expires_at = 0.0
        self._auth_lock = asyncio.Lock()

        self._station_id: int | None = None
        self._inverter_sn: str | None = None
        self._discovered = False

        self._fetch_lock = asyncio.Lock()
        self._cached: Snapshot | None = None
        self._cached_at = 0.0

    async def __aenter__(self) -> DeyeClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    # ------------------------------------------------------------- snapshot

    @property
    def last_snapshot(self) -> Snapshot | None:
        """Last successfully fetched snapshot (may be older than the TTL)."""
        return self._cached

    async def get_snapshot(self, *, force: bool = False) -> Snapshot:
        """Return the station state, served from cache when it is fresh enough.

        Concurrent callers (buttons, /live, monitor) share one request.
        """
        async with self._fetch_lock:
            if (
                not force
                and self._cached is not None
                and self._clock() - self._cached_at < self._cache_ttl
            ):
                return self._cached

            snapshot = await self._fetch_snapshot()
            self._cached = snapshot
            self._cached_at = self._clock()
            return snapshot

    async def _fetch_snapshot(self) -> Snapshot:
        await self._discover()
        assert self._station_id is not None

        station_latest = await self.station_latest(self._station_id)

        device_latest = None
        if self._inverter_sn:
            # Inverter-level data is optional: the station data alone is still useful.
            try:
                device_latest = await self.device_latest([self._inverter_sn])
            except DeyeError as exc:
                log.warning("device/latest failed, continuing with station data only: %s", exc)

        return Snapshot.from_api(
            self._station_id,
            station_latest,
            device_latest,
            inverter_sn=self._inverter_sn,
        )

    async def _discover(self) -> None:
        """Find the station id and inverter serial once per process."""
        if self._discovered:
            return

        stations = await self.station_list()
        if not stations:
            raise DeyeApiError("No stations found in this Deye Cloud account")
        if len(stations) > 1:
            log.warning("Account has %d stations, using the first one", len(stations))
        station_id = stations[0].get("id")
        if station_id is None:
            raise DeyeApiError("Station list item has no id")
        self._station_id = int(station_id)

        devices = await self.station_devices(self._station_id)
        inverter = next((d for d in devices if d.get("deviceType") == "INVERTER"), None)
        self._inverter_sn = str(inverter["deviceSn"]) if inverter and inverter.get("deviceSn") else None
        if self._inverter_sn is None:
            log.warning("No INVERTER device found in station %s", self._station_id)

        self._discovered = True
        log.info("Using station %s (inverter found: %s)", self._station_id, bool(self._inverter_sn))

    # ---------------------------------------------------------- raw endpoints

    async def station_list(self) -> list[dict[str, Any]]:
        data = await self._call("/station/list", {"page": 1, "size": 200})
        return list(data.get("stationList") or [])

    async def station_latest(self, station_id: int) -> dict[str, Any]:
        return await self._call("/station/latest", {"stationId": int(station_id)})

    async def station_devices(self, station_id: int) -> list[dict[str, Any]]:
        data = await self._call(
            "/station/device", {"page": 1, "size": 200, "stationIds": [int(station_id)]}
        )
        return list(data.get("deviceListItems") or [])

    async def device_latest(self, serials: list[str]) -> dict[str, Any]:
        # The API accepts at most 10 serials per request.
        return await self._call("/device/latest", {"deviceList": serials[:10]})

    async def device_measure_points(self, serial: str) -> dict[str, Any]:
        return await self._call("/device/measurePoints", {"deviceSn": serial})

    # ------------------------------------------------------------------ auth

    async def _get_token(self) -> str:
        async with self._auth_lock:
            if self._token is None or self._clock() >= self._token_expires_at:
                await self._login()
            assert self._token is not None
            return self._token

    def _invalidate_token(self) -> None:
        self._token = None
        self._token_expires_at = 0.0

    async def _login(self) -> None:
        payload = {
            "appSecret": self._creds.app_secret,
            "email": self._creds.email,
            "password": sha256_hex(self._creds.password),
        }
        status, data = await self._post(
            "/account/token", payload, params={"appId": self._creds.app_id}
        )
        if status >= 400 or not data.get("success"):
            # Never include the payload here: it holds secrets.
            raise DeyeAuthError(
                f"Login to Deye Cloud failed (HTTP {status}, code {data.get('code')}): {data.get('msg')}"
            )

        token = str(data.get("accessToken") or "").strip()
        if not token:
            raise DeyeAuthError("Login response has no accessToken")
        if token.lower().startswith("bearer "):
            token = token[7:].strip()

        ttl = to_float(data.get("expiresIn")) or DEFAULT_TOKEN_TTL_S
        ttl = max(60.0, ttl - TOKEN_EXPIRY_MARGIN_S)

        self._token = token
        self._token_expires_at = self._clock() + ttl
        log.info("Logged in to Deye Cloud, token valid for ~%.1f h", ttl / 3600)

    # --------------------------------------------------------------- transport

    async def _call(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Authenticated POST. Re-logs in once if the token was rejected."""
        for attempt in range(2):
            token = await self._get_token()
            status, data = await self._post(
                path, payload, headers={"Authorization": f"Bearer {token}"}
            )
            if _is_auth_error(status, data):
                self._invalidate_token()
                if attempt == 0:
                    log.info("Token rejected on %s (HTTP %s), logging in again", path, status)
                    continue
                break
            if status >= 400:
                raise DeyeApiError(f"{path}: HTTP {status}: {data.get('msg')}", data.get("code"))
            if not data.get("success"):
                raise DeyeApiError(
                    f"{path}: code {data.get('code')}: {data.get('msg')}", data.get("code")
                )
            return data
        raise DeyeAuthError(f"{path}: token rejected even after a fresh login")

    async def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        params: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """POST with retries on network errors, 429 and 5xx.

        Returns ``(status_code, json_body)`` for any other response.
        """
        url = f"{self._creds.base_url}{path}"
        problem = "unknown error"

        for attempt in range(1, self._max_attempts + 1):
            delay = self._backoff * 2 ** (attempt - 1)
            try:
                response = await self._http.post(url, json=payload, params=params, headers=headers)
            except httpx.TimeoutException:
                problem = "timeout"
            except httpx.TransportError as exc:
                problem = f"network error: {type(exc).__name__}"
            else:
                status = response.status_code
                if status == 429 or status >= 500:
                    problem = f"HTTP {status}"
                    retry_after = to_float(response.headers.get("Retry-After"))
                    if retry_after:
                        delay = min(max(delay, retry_after), MAX_RETRY_AFTER_S)
                else:
                    log.debug("POST %s -> HTTP %s", path, status)
                    return status, _json_body(response, path)

            log.warning("POST %s failed (%s), attempt %d/%d", path, problem, attempt, self._max_attempts)
            if attempt < self._max_attempts:
                await asyncio.sleep(delay)

        raise DeyeUnavailableError(f"Deye Cloud unavailable ({path}: {problem})")


def _json_body(response: httpx.Response, path: str) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError as exc:
        if response.status_code >= 400:
            return {}
        raise DeyeApiError(f"{path}: response is not JSON") from exc
    if not isinstance(data, dict):
        raise DeyeApiError(f"{path}: unexpected response type {type(data).__name__}")
    return data


def _is_auth_error(status: int, data: dict[str, Any]) -> bool:
    return status in (401, 403) or str(data.get("code")) in AUTH_ERROR_CODES
