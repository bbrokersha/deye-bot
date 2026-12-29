import { createHmac } from "node:crypto";
import { afterEach, describe, expect, it, vi } from "vitest";
import { handleUpdate } from "../src/handlers";
import worker from "../src/index";
import type { Env } from "../src/config";
import { evaluate } from "../src/monitor";
import { StateStore } from "../src/state";
import { authorize, handleApi, statusData, verifyInitData } from "../src/webapp";
import { CHAT, config, FakeD1, fakeFetch, json, makeApp, MemoryKV, NOW, snapshot } from "./helpers";

const TOKEN = "42:TEST";
const MIN = 60_000;

/** initData signed the way Telegram signs it. */
function initData(userId = CHAT, authDate = NOW, token = TOKEN): string {
  const fields: Record<string, string> = {
    auth_date: String(Math.floor(authDate / 1000)),
    query_id: "q",
    user: JSON.stringify({ id: userId, first_name: "T" }),
  };
  const check = Object.keys(fields).sort().map((k) => `${k}=${fields[k]}`).join("\n");
  const secret = createHmac("sha256", "WebAppData").update(token).digest();
  return new URLSearchParams({ ...fields, hash: createHmac("sha256", secret).update(check).digest("hex") }).toString();
}

const request = (path: string, data?: string, body?: unknown) =>
  new Request(`https://w.test${path}`, {
    method: body === undefined ? "GET" : "POST",
    headers: data ? { Authorization: `tma ${data}` } : {},
    body: body === undefined ? undefined : JSON.stringify(body),
  });

describe("Mini App access", () => {
  it("accepts only genuine, fresh data", async () => {
    expect(await verifyInitData(initData(), TOKEN, NOW)).toBe(CHAT);
    expect(await verifyInitData(initData(CHAT, NOW, "1:OTHER"), TOKEN, NOW)).toBeNull();
    expect(await verifyInitData(initData().replace("111", "222"), TOKEN, NOW)).toBeNull();
    expect(await verifyInitData(initData(CHAT, NOW - 25 * 3600_000), TOKEN, NOW)).toBeNull();
    expect(await verifyInitData("", TOKEN, NOW)).toBeNull();
  });

  it("lets in only whitelisted users", async () => {
    const allowed = new Set([CHAT]);
    expect(await authorize(request("/api/status", initData()), TOKEN, allowed, NOW)).toBeNull();
    expect((await authorize(request("/api/status"), TOKEN, allowed, NOW))?.status).toBe(401);
    expect((await authorize(request("/api/status", initData(999)), TOKEN, allowed, NOW))?.status).toBe(403);
  });

  it("serves the page to anyone but the data to nobody unsigned", async () => {
    const env = {
      DB: new FakeD1() as unknown as D1Database,
      TELEGRAM_BOT_TOKEN: TOKEN,
      ALLOWED_CHAT_IDS: "111",
      DEYE_APP_ID: "a",
      DEYE_APP_SECRET: "s",
      DEYE_EMAIL: "e@x.y",
      DEYE_PASSWORD: "p",
    } satisfies Env;
    const page = await worker.fetch(request("/app"), env);
    expect(page.headers.get("Content-Type")).toContain("text/html");
    expect(await page.text()).toContain("telegram-web-app.js");
    expect((await worker.fetch(request("/api/status"), env)).status).toBe(401);
  });
});

describe("Mini App data", () => {
  it("returns the state, forecast and a day of history", async () => {
    const { app, deye } = makeApp({ cfg: config({ outageGroup: "3.1" }) });
    const at = (minute: number, soc: number) =>
      snapshot({ GridFrequency: ["0", "Hz"] }, { batterySoc: soc, consumptionPower: 500, updatedAt: NOW + minute * MIN });
    evaluate(app, at(-25 * 60, 90), NOW - 25 * 60 * MIN);
    evaluate(app, at(-6, 71), NOW - 6 * MIN);
    evaluate(app, at(-3, 70), NOW - 3 * MIN);
    evaluate(app, at(-3, 70), NOW); // the same cloud data again
    deye.next = at(-3, 70);

    const data = await statusData(app);
    expect(data.history).toEqual([
      [NOW - 6 * MIN, 71, 500, 0],
      [NOW - 3 * MIN, 70, 500, 0],
    ]);
    expect(data.live).toMatchObject({ soc: 70, grid: "off", loadW: 500, stale: false });
    expect(data.live?.forecast).toMatchObject({ enough: null, from: null, note: "no_schedule" });
    expect(data.schedule?.days.map((d) => d.date)).toEqual(["07.12", "08.12"]);
    expect(data.schedule?.nowMinutes).toBe(14 * 60);
    expect(data.settings).toEqual({ highLoadW: 2000, threshold: 30 });
  });

  it("validates and saves settings", async () => {
    const { app } = makeApp();
    const save = (body: unknown) => handleApi(app, request("/api/settings", undefined, body));
    expect((await save({ highLoadW: 2500, threshold: 25 })).status).toBe(200);
    expect(app.state).toMatchObject({ highLoadW: 2500, threshold: 25 });
    for (const bad of [{ highLoadW: 50 }, { threshold: "25" }, { threshold: 25.5 }, null]) {
      expect((await save(bad)).status).toBe(400);
    }
    expect(app.state).toMatchObject({ highLoadW: 2500, threshold: 25 });
  });

  it("adds the panel button only in private chats", async () => {
    const { app, telegram } = makeApp({ cfg: config({ allowedChatIds: new Set([CHAT, -5]) }) });
    app.appUrl = "https://w.test/app";
    for (const chat of [CHAT, -5]) {
      await handleUpdate(app, { update_id: 1, message: { message_id: 1, chat: { id: chat }, text: "/start" } });
    }
    const [own, group] = telegram.of("sendMessage").map((b) => JSON.stringify(b.reply_markup));
    expect(own).toContain('"web_app":{"url":"https://w.test/app"}');
    expect(group).toBeUndefined(); // no buttons at all
  });
});

describe("settings saved in the panel reach the notifications", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  /** The real worker: signed request -> D1 -> cron -> Telegram message. */
  async function run(settings: unknown, watts: number, soc: number): Promise<string[]> {
    vi.useFakeTimers({ now: NOW, toFake: ["Date"] });
    const { fetch, calls } = fakeFetch({
      "/account/token": () => json({ success: true, accessToken: "t", expiresIn: "5184000" }),
      "/station/list": () => json({ success: true, stationList: [{ id: 1 }] }),
      "/station/device": () => json({ success: true, deviceListItems: [{ deviceType: "INVERTER", deviceSn: "SN" }] }),
      "/station/latest": () => json({ success: true, batterySOC: soc, consumptionPower: watts, lastUpdateTime: NOW / 1000 - 60 }),
      "/device/latest": () =>
        json({ success: true, deviceDataList: [{ deviceSn: "SN", dataList: [{ key: "GridFrequency", value: "0", unit: "Hz" }] }] }),
      "/sendMessage": () => json({ ok: true, result: { message_id: 1 } }),
    });
    vi.stubGlobal("fetch", fetch);
    const env: Env = {
      DB: new FakeD1() as unknown as D1Database,
      TELEGRAM_BOT_TOKEN: TOKEN, ALLOWED_CHAT_IDS: "111",
      DEYE_APP_ID: "a", DEYE_APP_SECRET: "s", DEYE_EMAIL: "e@x.y", DEYE_PASSWORD: "p",
    };
    const saved = await worker.fetch(request("/api/settings", initData(), settings), env);
    expect(saved.status).toBe(200);
    await worker.scheduled({ scheduledTime: NOW } as ScheduledController, env);
    return calls.filter((c) => c.path === "/sendMessage").map((c) => c.body.text);
  }

  it("high load: warns above the saved limit and stays silent below it", async () => {
    expect((await run({ highLoadW: 1500 }, 1700, 90)).join()).toContain("Велике навантаження"); // below the default 2000
    expect((await run({ highLoadW: 2500 }, 2200, 90)).join()).not.toContain("Велике навантаження"); // above the default
  });

  it("low battery: uses the saved percent", async () => {
    expect((await run({ threshold: 50 }, 300, 45)).join()).toContain("нижче 50%");
    expect((await run({ threshold: 20 }, 300, 25)).join()).not.toContain("Батарея нижче");
  });

  it("a cron run in progress does not undo a limit saved meanwhile; an older saved limit survives", async () => {
    const kv = new MemoryKV();
    await kv.put("bot:highload", JSON.stringify({ highLoadW: 1800, highLoadArmed: true, highLoadAt: null })); // old format
    const cron = new StateStore(kv);
    const cronState = await cron.load();
    expect(cronState.highLoadW).toBe(1800);
    await cron.save(cronState);
    expect((await new StateStore(kv).load()).highLoadW).toBe(1800);

    const panel = new StateStore(kv);
    const panelState = await panel.load();
    panelState.highLoadW = 2500;
    await panel.save(panelState);
    cronState.highLoadArmed = false;
    await cron.save(cronState);
    expect((await new StateStore(kv).load()).highLoadW).toBe(2500);
  });
});
