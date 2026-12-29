/**
 * Telegram Mini App backend: who is asking, what to show, what may be changed.
 *
 * The page itself (app.html) is public and holds no data. Every /api/ request
 * must carry the initData Telegram gave the page, signed with the bot token,
 * and belong to a whitelisted chat.
 */

import { DeyeError, type Snapshot } from "./deye";
import { currentLoad, isStale, makeForecast } from "./forecast";
import * as f from "./format";
import * as m from "./metrics";
import { setHighLoad, setThreshold, thresholdOf, updateSchedule, type App } from "./monitor";
import { addDays, dateKey, upcoming } from "./outage";

export const INIT_DATA_MAX_AGE_MS = 24 * 3600_000;

const encoder = new TextEncoder();

async function hmac(key: BufferSource, data: string): Promise<ArrayBuffer> {
  const imported = await crypto.subtle.importKey("raw", key, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return crypto.subtle.sign("HMAC", imported, encoder.encode(data));
}

const hex = (buffer: ArrayBuffer) => [...new Uint8Array(buffer)].map((b) => b.toString(16).padStart(2, "0")).join("");

function sameString(a: string, b: string): boolean {
  let diff = a.length ^ b.length;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

/**
 * The Telegram user id from a genuine, recent initData, otherwise null.
 * https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
 */
export async function verifyInitData(initData: string, botToken: string, now: number): Promise<number | null> {
  const params = new URLSearchParams(initData);
  const hash = params.get("hash");
  if (!hash) return null;
  params.delete("hash");
  const check = [...params].map(([key, value]) => `${key}=${value}`).sort().join("\n");
  const secret = await hmac(encoder.encode("WebAppData"), botToken);
  if (!sameString(hex(await hmac(secret, check)), hash)) return null;

  const issued = Number(params.get("auth_date")) * 1000;
  if (!issued || now - issued > INIT_DATA_MAX_AGE_MS) return null;
  try {
    const id = JSON.parse(params.get("user") ?? "null")?.id;
    return typeof id === "number" ? id : null;
  } catch {
    return null;
  }
}

// ------------------------------------------------------------------ data

/** Bot messages use Telegram HTML; the page shows plain text. */
const plain = (text: string) => text.replace(/<[^>]+>/g, "");

function localMinutes(ms: number, timeZone: string): number {
  const [hours, minutes] = f.formatClock(ms, timeZone, ms).split(":").map(Number);
  return hours * 60 + minutes;
}

function scheduleData(app: App, now: number) {
  const { cfg, state } = app;
  if (!cfg.outageGroup) return null;
  const schedule = state.schedule?.group === cfg.outageGroup ? state.schedule : null;
  const today = dateKey(now, cfg.timeZone);
  const { current, next } = schedule ? upcoming(schedule, cfg.timeZone, now) : { current: null, next: null };
  return {
    group: cfg.outageGroup,
    current, // planned outage in progress
    next, // the nearest one that has not started
    nowMinutes: localMinutes(now, cfg.timeZone),
    failed: schedule?.failed ?? false,
    days: [today, addDays(today, 1)].map((date, i) => ({
      title: i === 0 ? "Сьогодні" : "Завтра",
      date: `${date.slice(8)}.${date.slice(5, 7)}`,
      slots: schedule?.days[date]?.slots ?? null, // null = not published
    })),
  };
}

function liveData(app: App, s: Snapshot, now: number) {
  const { cfg, state } = app;
  const flow = m.batteryFlow(s);
  const fc = makeForecast(s, cfg, now, state.schedule, state.loadSamples);
  return {
    updatedAt: s.updatedAt,
    stale: isStale(s, now),
    soc: s.batterySoc,
    flow: flow.state,
    flowW: flow.powerW,
    grid: m.gridStatus(s, cfg.gridSignalKey).state,
    loadW: currentLoad(s, cfg.upsLoadKey),
    upsW: m.upsLoadW(s, cfg.upsLoadKey),
    gridW: m.gridImportW(s),
    solarW: s.generationPower,
    forecast: {
      enough: fc.enough,
      hours: fc.hours,
      problem: fc.problem,
      note: fc.note,
      from: fc.outage?.from ?? null, // the planned outage the verdict is about
      to: fc.outage?.to ?? null,
    },
  };
}

export async function statusData(app: App) {
  await updateSchedule(app); // cached, normally refreshed by cron
  const now = app.now();
  let live: ReturnType<typeof liveData> | null = null;
  let error: string | null = null;
  try {
    live = liveData(app, await app.deye.getSnapshot(), now);
  } catch (err) {
    if (!(err instanceof DeyeError)) throw err;
    console.warn("Could not fetch Deye data:", err.message);
    error = plain(f.renderError(err));
  }
  return {
    now,
    timeZone: app.cfg.timeZone,
    live,
    error,
    minSoc: app.cfg.batteryMinSoc,
    schedule: scheduleData(app, now),
    history: app.state.history,
    settings: { highLoadW: app.state.highLoadW ?? app.cfg.highLoadW, threshold: thresholdOf(app) },
  };
}

// ------------------------------------------------------------------ routes

const reply = (data: unknown, status = 200) =>
  new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });

const inRange = (value: unknown, low: number, high: number): value is number =>
  Number.isInteger(value) && (value as number) >= low && (value as number) <= high;

async function saveSettings(app: App, request: Request): Promise<Response> {
  const body = (await request.json().catch(() => null)) as { highLoadW?: unknown; threshold?: unknown } | null;
  const { highLoadW, threshold } = body ?? {};
  const badLoad = highLoadW !== undefined && !inRange(highLoadW, 100, 20000);
  const badThreshold = threshold !== undefined && !inRange(threshold, 1, 99);
  if (!body || badLoad || badThreshold) return reply({ error: "Некоректне значення" }, 400);

  if (inRange(highLoadW, 100, 20000)) setHighLoad(app.state, highLoadW);
  if (inRange(threshold, 1, 99)) setThreshold(app.state, threshold);
  return reply({ settings: { highLoadW: app.state.highLoadW ?? app.cfg.highLoadW, threshold: thresholdOf(app) } });
}

/** Is this request from a whitelisted user? */
export async function authorize(request: Request, botToken: string, allowed: Set<number>, now: number): Promise<Response | null> {
  const [scheme, initData] = (request.headers.get("Authorization") ?? "").split(" ");
  const userId = scheme === "tma" && initData ? await verifyInitData(initData, botToken, now) : null;
  if (userId === null) return reply({ error: "Відкрийте панель із бота ще раз" }, 401);
  if (!allowed.has(userId)) return reply({ error: "Немає доступу" }, 403);
  return null;
}

/** Call only after authorize(). */
export async function handleApi(app: App, request: Request): Promise<Response> {
  const { pathname } = new URL(request.url);
  if (request.method === "GET" && pathname === "/api/status") return reply(await statusData(app));
  if (request.method === "POST" && pathname === "/api/settings") return saveSettings(app, request);
  return reply({ error: "Not found" }, 404);
}
