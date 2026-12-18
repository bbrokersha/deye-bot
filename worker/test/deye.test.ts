import { describe, expect, it } from "vitest";
import { DeyeApiError, DeyeAuthError, DeyeClient, DeyeUnavailableError, sha256Hex } from "../src/deye";
import { config, fakeFetch, json, MemoryKV, NOW } from "./helpers";

const TOKEN = { success: true, code: "1000000", accessToken: "tok-1", expiresIn: "5183999" };
const STATIONS = { success: true, stationList: [{ id: 42, name: "Home" }] };
const DEVICES = {
  success: true,
  deviceListItems: [
    { deviceSn: "COL1", deviceType: "COLLECTOR" },
    { deviceSn: "INV1", deviceType: "INVERTER" },
  ],
};
// Shape of a real single-phase Deye hybrid: purchasePower is null.
const LATEST = {
  success: true,
  batterySOC: 100.0,
  batteryPower: -25.0,
  chargePower: null,
  dischargePower: null,
  consumptionPower: 945.0,
  purchasePower: null,
  wirePower: 1006.0,
  lastUpdateTime: 1765104000.0,
};
const DEVICE = {
  success: true,
  deviceDataList: [
    { deviceSn: "INV1", dataList: [{ key: "GridFrequency", value: "49.96", unit: "Hz" }, { key: "UPSLoadPower", value: "945", unit: "W" }] },
  ],
};

function setup(routes: Record<string, any> = {}) {
  const http = fakeFetch({
    "/account/token": () => json(TOKEN),
    "/station/list": () => json(STATIONS),
    "/station/device": () => json(DEVICES),
    "/station/latest": () => json(LATEST),
    "/device/latest": () => json(DEVICE),
    ...routes,
  });
  const kv = new MemoryKV();
  const clock = { now: NOW };
  const client = new DeyeClient(config().deye, kv, { fetch: http.fetch, now: () => clock.now, sleep: async () => {} });
  const count = (path: string) => http.calls.filter((c) => c.path === path).length;
  return { http, kv, clock, client, count };
}

describe("DeyeClient", () => {
  it("logs in, discovers the station and returns a snapshot", async () => {
    const { client, http } = setup();
    const snap = await client.getSnapshot();

    expect(snap.stationId).toBe(42);
    expect(snap.batterySoc).toBe(100);
    expect(snap.wirePower).toBe(1006);
    expect(snap.updatedAt).toBe(1765104000 * 1000);
    expect(snap.points.GridFrequency.value).toBe("49.96");

    const login = http.calls.find((c) => c.path === "/account/token")!;
    expect(new URL(login.url).searchParams.get("appId")).toBe("app-1");
    expect(login.body).toEqual({ appSecret: "secret-1", email: "me@example.com", password: await sha256Hex("pa$$") });

    const latest = http.calls.find((c) => c.path === "/station/latest")!;
    expect(latest.headers.get("Authorization")).toBe("Bearer tok-1");
    expect(latest.body).toEqual({ stationId: 42 });
    expect(http.calls.find((c) => c.path === "/device/latest")!.body).toEqual({ deviceList: ["INV1"] });
  });

  it("keeps the token and station in storage across invocations", async () => {
    const first = setup();
    await first.client.getSnapshot();

    const second = setup();
    second.kv.data = first.kv.data; // a new Worker invocation, same database
    await second.client.getSnapshot();

    expect(second.count("/account/token")).toBe(0);
    expect(second.count("/station/list")).toBe(0);
    expect(second.count("/station/latest")).toBe(1);
  });

  it("caches the snapshot for 60 s", async () => {
    const { client, clock, count } = setup();
    await client.getSnapshot();
    clock.now += 30_000;
    await client.getSnapshot();
    expect(count("/station/latest")).toBe(1);
    clock.now += 31_000;
    await client.getSnapshot();
    expect(count("/station/latest")).toBe(2);
  });

  it("logs in again when the token is rejected", async () => {
    const { client, http, count } = setup({
      "/account/token": [() => json(TOKEN), () => json({ ...TOKEN, accessToken: "Bearer tok-2" })],
      "/station/latest": [() => json({ success: false, code: "2101017", msg: "auth token not found" }), () => json(LATEST)],
    });
    expect((await client.getSnapshot()).batterySoc).toBe(100);
    expect(count("/account/token")).toBe(2);
    const last = http.calls.filter((c) => c.path === "/station/latest").at(-1)!;
    expect(last.headers.get("Authorization")).toBe("Bearer tok-2"); // "Bearer " prefix not doubled
  });

  it("logs in again when the token expired", async () => {
    const { client, clock, count } = setup({ "/account/token": () => json({ ...TOKEN, expiresIn: "3600" }) });
    await client.getSnapshot();
    clock.now += 3600_000;
    await client.getSnapshot();
    expect(count("/account/token")).toBe(2);
  });

  it("reports bad credentials without leaking secrets", async () => {
    const { client } = setup({ "/account/token": () => json({ success: false, code: "2101021", msg: "auth invalid appId" }) });
    const err = await client.getSnapshot().catch((e) => e);
    expect(err).toBeInstanceOf(DeyeAuthError);
    expect(err.message).toContain("auth invalid appId");
    expect(err.message).not.toContain("secret-1");
    expect(err.message).not.toContain("pa$$");
  });

  it("retries 5xx and network errors", async () => {
    const { client, count } = setup({
      "/station/latest": [
        () => new Response("", { status: 502 }),
        () => Promise.reject(new TypeError("network")),
        () => json(LATEST),
      ],
    });
    expect((await client.getSnapshot()).batterySoc).toBe(100);
    expect(count("/station/latest")).toBe(3);
  });

  it("gives up after 3 attempts", async () => {
    const { client, count } = setup({ "/station/latest": () => new Response("", { status: 503 }) });
    await expect(client.getSnapshot()).rejects.toBeInstanceOf(DeyeUnavailableError);
    expect(count("/station/latest")).toBe(3);
  });

  it("surfaces API errors with their code", async () => {
    const { client } = setup({ "/station/latest": () => json({ success: false, code: "2100001", msg: "no station" }) });
    const err = await client.getSnapshot().catch((e) => e);
    expect(err).toBeInstanceOf(DeyeApiError);
    expect(err.code).toBe("2100001");
  });

  it("keeps station data when device/latest fails", async () => {
    const { client } = setup({ "/device/latest": () => json({ success: false, code: "1", msg: "boom" }) });
    const snap = await client.getSnapshot();
    expect(snap.batterySoc).toBe(100);
    expect(snap.points).toEqual({});
  });
});
