"""DeyeClient tests with mocked Deye Cloud responses (respx)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx

from deye_bot.config import DeyeCredentials
from deye_bot.deye_client import (
    DeyeApiError,
    DeyeAuthError,
    DeyeClient,
    DeyeUnavailableError,
    sha256_hex,
)

BASE = "https://deye.test/v1.0"
CREDS = DeyeCredentials(
    app_id="app-1", app_secret="secret-1", email="me@example.com", password="pa$$", base_url=BASE
)

TOKEN_OK = {"success": True, "code": "1000000", "accessToken": "tok-1", "expiresIn": "5183999"}
STATIONS = {"success": True, "stationList": [{"id": 42, "name": "Home"}], "total": 1}
DEVICES = {
    "success": True,
    "deviceListItems": [
        {"deviceSn": "COL1", "deviceType": "COLLECTOR", "stationId": 42},
        {"deviceSn": "INV1", "deviceType": "INVERTER", "stationId": 42},
    ],
}
STATION_LATEST = {
    "success": True,
    "batterySOC": 76.0,
    "batteryPower": 410.0,
    "chargePower": 0.0,
    "dischargePower": 410.0,
    "consumptionPower": 520.0,
    "lastUpdateTime": "1765104000",
}
DEVICE_LATEST = {
    "success": True,
    "deviceDataList": [
        {
            "deviceSn": "INV1",
            "collectionTime": 1765103990,
            "dataList": [{"key": "SomeKey", "value": "12.5", "unit": "W"}],
        }
    ],
}


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def client(clock: FakeClock):
    async with httpx.AsyncClient() as http:
        yield DeyeClient(CREDS, cache_ttl=60, backoff=0, http=http, clock=clock)


def mock_happy_path(router: respx.MockRouter) -> dict[str, respx.Route]:
    return {
        "token": router.post(f"{BASE}/account/token").respond(json=TOKEN_OK),
        "stations": router.post(f"{BASE}/station/list").respond(json=STATIONS),
        "devices": router.post(f"{BASE}/station/device").respond(json=DEVICES),
        "latest": router.post(f"{BASE}/station/latest").respond(json=STATION_LATEST),
        "device": router.post(f"{BASE}/device/latest").respond(json=DEVICE_LATEST),
    }


@respx.mock
async def test_snapshot_happy_path(client: DeyeClient) -> None:
    routes = mock_happy_path(respx.mock)

    snap = await client.get_snapshot()

    assert snap.station_id == 42
    assert snap.inverter_sn == "INV1"
    assert snap.battery_soc == 76.0
    assert snap.discharge_power == 410.0
    assert snap.updated_at is not None and snap.updated_at.timestamp() == 1765104000
    assert snap.device_points["SomeKey"].number == 12.5

    login = routes["token"].calls.last.request
    assert login.url.params["appId"] == "app-1"
    body = json.loads(login.content)
    assert body == {"appSecret": "secret-1", "email": "me@example.com", "password": sha256_hex("pa$$")}

    latest = routes["latest"].calls.last.request
    assert latest.headers["Authorization"] == "Bearer tok-1"
    assert json.loads(latest.content) == {"stationId": 42}
    assert json.loads(routes["device"].calls.last.request.content) == {"deviceList": ["INV1"]}


@respx.mock
async def test_cache_reused_within_ttl_and_refreshed_after(client: DeyeClient, clock: FakeClock) -> None:
    routes = mock_happy_path(respx.mock)

    await client.get_snapshot()
    clock.now += 30
    await client.get_snapshot()
    assert routes["latest"].call_count == 1

    clock.now += 31
    await client.get_snapshot()
    assert routes["latest"].call_count == 2
    # Discovery and login happen only once.
    assert routes["token"].call_count == 1
    assert routes["stations"].call_count == 1


@respx.mock
async def test_relogin_when_token_rejected(client: DeyeClient) -> None:
    routes = mock_happy_path(respx.mock)
    routes["token"].side_effect = [
        httpx.Response(200, json=TOKEN_OK),
        httpx.Response(200, json={**TOKEN_OK, "accessToken": "tok-2"}),
    ]
    routes["latest"].side_effect = [
        httpx.Response(200, json={"success": False, "code": "2101017", "msg": "auth token not found"}),
        httpx.Response(200, json=STATION_LATEST),
    ]

    snap = await client.get_snapshot()

    assert snap.battery_soc == 76.0
    assert routes["token"].call_count == 2
    assert routes["latest"].calls.last.request.headers["Authorization"] == "Bearer tok-2"


@respx.mock
async def test_relogin_when_token_expired(client: DeyeClient, clock: FakeClock) -> None:
    routes = mock_happy_path(respx.mock)
    routes["token"].respond(json={**TOKEN_OK, "expiresIn": "3600"})

    await client.get_snapshot()
    clock.now += 3600  # past expiry minus safety margin
    await client.get_snapshot(force=True)

    assert routes["token"].call_count == 2


@respx.mock
async def test_bearer_prefix_in_token_is_not_doubled(client: DeyeClient) -> None:
    routes = mock_happy_path(respx.mock)
    routes["token"].respond(json={**TOKEN_OK, "accessToken": "Bearer tok-x"})

    await client.get_snapshot()

    assert routes["latest"].calls.last.request.headers["Authorization"] == "Bearer tok-x"


@respx.mock
async def test_bad_credentials_raise_auth_error(client: DeyeClient) -> None:
    respx.post(f"{BASE}/account/token").respond(
        json={"success": False, "code": "2101009", "msg": "password error"}
    )

    with pytest.raises(DeyeAuthError) as err:
        await client.get_snapshot()
    assert "pa$$" not in str(err.value)
    assert "secret-1" not in str(err.value)


@respx.mock
async def test_retries_on_server_error_then_succeeds(client: DeyeClient) -> None:
    routes = mock_happy_path(respx.mock)
    routes["latest"].side_effect = [
        httpx.Response(502),
        httpx.ConnectTimeout("timeout"),
        httpx.Response(200, json=STATION_LATEST),
    ]

    snap = await client.get_snapshot()

    assert snap.battery_soc == 76.0
    assert routes["latest"].call_count == 3


@respx.mock
async def test_gives_up_after_max_attempts(client: DeyeClient) -> None:
    routes = mock_happy_path(respx.mock)
    routes["latest"].side_effect = httpx.ConnectError("down")

    with pytest.raises(DeyeUnavailableError):
        await client.get_snapshot()
    assert routes["latest"].call_count == 3


@respx.mock
async def test_api_error_is_reported(client: DeyeClient) -> None:
    routes = mock_happy_path(respx.mock)
    routes["latest"].respond(json={"success": False, "code": "2100001", "msg": "station not found"})

    with pytest.raises(DeyeApiError) as err:
        await client.get_snapshot()
    assert err.value.code == "2100001"


@respx.mock
async def test_device_latest_failure_keeps_station_data(client: DeyeClient) -> None:
    routes = mock_happy_path(respx.mock)
    routes["device"].respond(json={"success": False, "code": "1", "msg": "boom"})

    snap = await client.get_snapshot()

    assert snap.battery_soc == 76.0
    assert snap.device_points == {}


@respx.mock
async def test_no_stations(client: DeyeClient) -> None:
    routes = mock_happy_path(respx.mock)
    routes["stations"].respond(json={"success": True, "stationList": None, "total": 0})

    with pytest.raises(DeyeApiError):
        await client.get_snapshot()
