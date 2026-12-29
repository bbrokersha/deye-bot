/** Fakes for Deye Cloud, Telegram and D1, shared by the tests. */

import type { Config } from "../src/config";
import { DeyeClient, type KeyValue, type Snapshot } from "../src/deye";
import type { App } from "../src/monitor";
import { emptyState } from "../src/state";
import { Telegram } from "../src/telegram";

export const NOW = Date.UTC(2026, 11, 7, 12, 0); // 14:00 in Kyiv
export const CHAT = 111;

export class MemoryKV implements KeyValue {
  data = new Map<string, string>();
  writes = 0;
  async get(key: string) {
    return this.data.get(key) ?? null;
  }
  async put(key: string, value: string) {
    this.writes++;
    this.data.set(key, value);
  }
}

/** Just enough of D1 for D1KeyValue. */
export class FakeD1 {
  rows = new Map<string, string>();
  prepare(sql: string) {
    let args: unknown[] = [];
    const stmt = {
      bind: (...values: unknown[]) => ((args = values), stmt),
      first: async () => (sql.startsWith("SELECT") && this.rows.has(String(args[0])) ? { value: this.rows.get(String(args[0])) } : null),
      run: async () => {
        if (sql.startsWith("INSERT")) this.rows.set(String(args[0]), String(args[1]));
        return { success: true };
      },
    };
    return stmt;
  }
}

export const config = (overrides: Partial<Config> = {}): Config => ({
  botToken: "42:TEST",
  allowedChatIds: new Set([CHAT]),
  deye: { appId: "app-1", appSecret: "secret-1", email: "me@example.com", password: "pa$$", baseUrl: "https://deye.test/v1.0" },
  batteryCapacityKwh: 5.12,
  lowBatteryThreshold: 30,
  batteryMinSoc: 20,
  batteryEfficiency: 0.9,
  highLoadW: 2000,
  timeZone: "Europe/Kyiv",
  monitorEveryMinutes: 3,
  liveMaxMinutes: 120,
  staleAlertMinutes: 15,
  outageNotifyBeforeMin: 30,
  ...overrides,
});

export function snapshot(points: Record<string, [string, string | null]> = {}, overrides: Partial<Snapshot> = {}): Snapshot {
  return {
    stationId: 1,
    batterySoc: 50,
    batteryPower: null,
    chargePower: null,
    dischargePower: null,
    consumptionPower: null,
    generationPower: null,
    purchasePower: null,
    wirePower: null,
    updatedAt: NOW - 3 * 60_000,
    fetchedAt: NOW,
    points: Object.fromEntries(Object.entries(points).map(([key, [value, unit]]) => [key, { key, value, unit }])),
    ...overrides,
  };
}

// ----------------------------------------------------------------- fake HTTP

type Handler = (body: any, request: Request) => Response | Promise<Response>;
export const json = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), { status, headers: { "Content-Type": "application/json" } });

/** fetch() routed by URL path; records every call. */
export function fakeFetch(routes: Record<string, Handler | Handler[]>) {
  const calls: { path: string; body: any; headers: Headers; url: string }[] = [];
  const fn = async (input: RequestInfo | URL, init?: RequestInit) => {
    const request = new Request(input, init);
    const url = new URL(request.url);
    const body = request.method === "POST" ? await request.clone().json().catch(() => null) : null;
    const path = url.pathname.replace(/^\/v1\.0/, "").replace(/^\/bot[^/]+/, "");
    calls.push({ path, body, headers: request.headers, url: request.url });
    const route = routes[path];
    if (!route) throw new Error(`unexpected request ${path}`);
    const handler = Array.isArray(route) ? (route.length > 1 ? route.shift()! : route[0]) : route;
    return handler(body, request);
  };
  return { fetch: fn as typeof fetch, calls };
}

/** Telegram Bot API that remembers messages, like the real one. */
export function fakeTelegram() {
  const messages = new Map<string, string>();
  let nextId = 100;
  const { fetch, calls } = fakeFetch({
    "/sendMessage": (b) => {
      const id = nextId++;
      messages.set(`${b.chat_id}:${id}`, b.text);
      return json({ ok: true, result: { message_id: id } });
    },
    "/editMessageText": (b) => {
      const key = `${b.chat_id}:${b.message_id}`;
      if (!messages.has(key)) return json({ ok: false, error_code: 400, description: "Bad Request: message to edit not found" });
      if (messages.get(key) === b.text) return json({ ok: false, error_code: 400, description: "Bad Request: message is not modified" });
      messages.set(key, b.text);
      return json({ ok: true, result: true });
    },
    "/answerCallbackQuery": () => json({ ok: true, result: true }),
  });
  const of = (method: string) => calls.filter((c) => c.path === `/${method}`).map((c) => c.body);
  return { tg: new Telegram("42:TEST", fetch), calls, of, messages };
}

/** A DeyeClient stub that returns a given snapshot or throws. */
export class StubDeye {
  next: Snapshot | Error = snapshot();
  calls = 0;
  async getSnapshot() {
    this.calls++;
    if (this.next instanceof Error) throw this.next;
    return this.next;
  }
}

export function makeApp(overrides: Partial<App> = {}) {
  const telegram = fakeTelegram();
  const deye = new StubDeye();
  const clock = { now: NOW };
  const app: App = {
    cfg: config(),
    tg: telegram.tg,
    deye: deye as unknown as DeyeClient,
    outages: null,
    state: emptyState(),
    now: () => clock.now,
    ...overrides,
  };
  return { app, telegram, deye, clock };
}
