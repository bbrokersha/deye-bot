/** Notifications (cron) and the /live message. */

import type { Config } from "./config";
import { DeyeError, type DeyeClient, type Snapshot } from "./deye";
import { addSample, checkHighLoad, currentLoad, dataTime, isStale, makeForecast } from "./forecast";
import * as f from "./format";
import * as m from "./metrics";
import { addDays, dateKey, powerExpected, refreshSchedule, timeline, toEpoch, type ScheduleClient, type Slot } from "./outage";
import type { State } from "./state";
import type { Telegram } from "./telegram";

// After a low-battery alert the next one is possible only once the charge
// has risen this many percent above the threshold (no alerts on 29/30/29%).
export const LOW_BATTERY_HYSTERESIS = 5;

export interface App {
  cfg: Config;
  tg: Telegram;
  deye: DeyeClient;
  outages: Pick<ScheduleClient, "load"> | null; // null = OUTAGE_GROUP is not set
  state: State;
  now: () => number;
  appUrl?: string; // address of the Mini App, known only while answering a webhook
}

export const HISTORY_MS = 24 * 3600_000;

export function setThreshold(state: State, percent: number): void {
  state.threshold = percent;
  state.lowNotified = false; // re-arm the alert for the new threshold
}

export function setHighLoad(state: State, watts: number): void {
  state.highLoadW = watts;
  state.highLoadArmed = true;
  state.highLoadAt = null;
}

/** One point per portion of inverter data, for the last 24 hours. */
function recordHistory(state: State, s: Snapshot, gridSignalKey: string | undefined, upsKey: string | undefined): void {
  const at = dataTime(s);
  const grid = m.gridStatus(s, gridSignalKey).state;
  const load = currentLoad(s, upsKey);
  const kept = state.history.filter(([t]) => t > at - HISTORY_MS && t < at);
  kept.push([at, s.batterySoc, load === null ? null : Math.round(load), grid === "unknown" ? null : grid === "on" ? 1 : 0]);
  state.history = kept;
}

export const thresholdOf = (app: Pick<App, "cfg" | "state">) => app.state.threshold ?? app.cfg.lowBatteryThreshold;

/**
 * Compare new data with the saved state, update the state and return the
 * messages to send. `fresh` is null when the Deye request failed.
 */
export function evaluate(app: Pick<App, "cfg" | "state">, fresh: Snapshot | null, now: number): string[] {
  const { cfg, state } = app;
  const staleMs = cfg.staleAlertMinutes * 60_000;
  const out: string[] = [];

  if (fresh === null) {
    state.failingSince ??= now;
    if (now - state.failingSince >= staleMs && !state.staleNotified) {
      state.staleNotified = true;
      out.push(f.notifyCloudDown(state.failingSince, now));
    }
    return out;
  }
  state.failingSince = null;
  state.loadSamples = addSample(state.loadSamples, dataTime(fresh), currentLoad(fresh, cfg.upsLoadKey));
  recordHistory(state, fresh, cfg.gridSignalKey, cfg.upsLoadKey);

  // Data stopped coming from the inverter (e.g. the router lost power).
  if (fresh.updatedAt !== null) {
    const stale = now - fresh.updatedAt >= staleMs;
    if (stale && !state.staleNotified) {
      state.staleNotified = true;
      out.push(f.notifyStale(fresh.updatedAt, cfg, now));
    } else if (!stale && state.staleNotified) {
      state.staleNotified = false;
      out.push(f.notifyDataBack(fresh, cfg));
    }
  }

  // Grid lost / restored.
  const grid = m.gridStatus(fresh, cfg.gridSignalKey);
  if (grid.state !== "unknown") {
    const isOn = grid.state === "on";
    const at = fresh.updatedAt ?? now;
    const previous = state.gridOn;
    // Judged by the time of the inverter data, which reaches the cloud with a delay.
    const expected = cfg.outageGroup ? powerExpected(state.schedule, cfg.timeZone, at) : null;
    const offSchedule = !isOn && expected === true && now - at < staleMs;
    const report = offSchedule && !state.offSchedule;
    // An unknown schedule (null) neither raises nor clears the flag.
    if (isOn || expected === false) state.offSchedule = false;
    else if (offSchedule) state.offSchedule = true;
    state.gridOn = isOn;
    if (previous === null) {
      state.gridOffSince = isOn ? null : at; // first reading: remember, do not notify
    } else if (previous !== isOn) {
      if (isOn) {
        out.push(f.notifyGridOn(fresh, cfg, at, state.gridOffSince, now));
        state.gridOffSince = null;
      } else {
        state.gridOffSince = at;
        const line = f.forecastLine(makeForecast(fresh, cfg, now, state.schedule, state.loadSamples), cfg, now);
        out.push(f.notifyGridOff(fresh, cfg, at, now, report, line));
      }
    }
    // Already off: e.g. the planned outage has ended but the power is not back.
    if (report && previous !== true) out.push(f.notifyOffSchedule(state.gridOffSince, cfg, now));
  }

  // Low battery.
  const soc = fresh.batterySoc;
  if (soc !== null) {
    const threshold = thresholdOf(app);
    if (soc < threshold && !state.lowNotified) {
      state.lowNotified = true;
      out.push(f.notifyLowBattery(fresh, cfg, threshold));
    } else if (soc >= threshold + LOW_BATTERY_HYSTERESIS && state.lowNotified) {
      state.lowNotified = false;
    }
  }

  // High load while running on the battery.
  if (grid.state === "on") state.highLoadArmed = true;
  const watts = currentLoad(fresh, cfg.upsLoadKey);
  if (grid.state === "off" && watts !== null && !isStale(fresh, now)) {
    const limit = state.highLoadW ?? cfg.highLoadW;
    const check = checkHighLoad(watts, limit, state.highLoadArmed, state.highLoadAt, now);
    state.highLoadArmed = check.armed;
    if (check.alert) {
      state.highLoadAt = now;
      out.push(f.notifyHighLoad(watts, fresh, cfg, limit));
    }
  }

  // Once per outage: the battery no longer lasts until the power is back.
  if (grid.state === "on") state.forecastOk = state.forecastWarned = false;
  if (grid.state === "off") {
    const fc = makeForecast(fresh, cfg, now, state.schedule, state.loadSamples);
    if (fc.enough) state.forecastOk = true;
    else if (fc.enough === false && state.forecastOk && !state.forecastWarned) {
      state.forecastWarned = true;
      out.push(f.notifyForecastShort(fc, cfg, now));
    }
  }
  return out;
}

async function trySnapshot(app: App): Promise<Snapshot | null> {
  try {
    return await app.deye.getSnapshot();
  } catch (err) {
    if (!(err instanceof DeyeError)) throw err;
    console.warn("Deye request failed:", err.message);
    return null;
  }
}

export async function runMonitor(app: App): Promise<void> {
  const messages = evaluate(app, await trySnapshot(app), app.now());
  for (const text of messages) await app.tg.broadcast(app.cfg.allowedChatIds, text);
}

// ----------------------------------------------------------- outage schedule

/** Download the schedule if the saved one is older than 10 minutes. Never throws on source errors. */
export async function updateSchedule(app: App): Promise<void> {
  const { cfg, state } = app;
  if (!app.outages || !cfg.outageGroup) return;
  state.schedule = await refreshSchedule(state.schedule, app.outages, cfg.outageGroup, cfg.timeZone, app.now());
}

/** Reminders and schedule changes to send now; updates what was announced. */
export function evaluateSchedule(app: Pick<App, "cfg" | "state">, now: number): string[] {
  const { cfg, state } = app;
  const { schedule } = state;
  if (!cfg.outageGroup || schedule?.group !== cfg.outageGroup) return [];
  const tz = cfg.timeZone;
  const today = dateKey(now, tz);
  const out: string[] = [];

  const firstRun = state.outageNotified?.group !== schedule.group;
  const known = firstRun ? { group: schedule.group, days: {}, offFor: null, onFor: null } : state.outageNotified!;

  // New or changed schedule. Past hours do not matter: compare only what is ahead.
  const ahead = (date: string, slots: Slot[]) =>
    JSON.stringify(slots.map(([a, b]) => [Math.max(toEpoch(date, a, tz), now), toEpoch(date, b, tz)]).filter(([, end]) => end > now));
  const days: Record<string, Slot[]> = {};
  for (const date of [today, addDays(today, 1)]) {
    const slots = schedule.days[date]?.slots;
    const before = known.days[date];
    if (!slots) {
      if (before) days[date] = before;
      continue;
    }
    days[date] = slots;
    if (firstRun) continue; // a fresh install: remember, do not notify
    if (!before || ahead(date, before) !== ahead(date, slots)) out.push(f.notifySchedule(schedule, date, before, cfg, now));
  }

  // Reminders, once per outage start and end.
  const soon = now + cfg.outageNotifyBeforeMin * 60_000;
  let { offFor, onFor } = known;
  for (const outage of timeline(schedule.days, tz)) {
    if (outage.from > now && outage.from <= soon && offFor !== outage.from) {
      offFor = outage.from;
      out.push(f.notifyBeforeOff(schedule, outage, cfg, now));
    }
    if (outage.from <= now && outage.to > now && outage.to <= soon && onFor !== outage.to) {
      onFor = outage.to;
      out.push(f.notifyBeforeOn(schedule, outage, cfg, now));
    }
  }
  state.outageNotified = { group: schedule.group, days, offFor, onFor };
  return out;
}

/** Called every minute by cron, so reminders come on time. */
export async function runSchedule(app: App): Promise<void> {
  await updateSchedule(app);
  for (const text of evaluateSchedule(app, app.now())) await app.tg.broadcast(app.cfg.allowedChatIds, text);
}

// ---------------------------------------------------------------------- /live

async function liveText(app: App): Promise<string> {
  try {
    return f.renderLive(await app.deye.getSnapshot(), app.cfg, app.now(), app.state.schedule, app.state.loadSamples);
  } catch (err) {
    return f.renderError(err);
  }
}

export async function startLive(app: App, chatId: number): Promise<void> {
  if (app.state.live[chatId]) await stopLive(app, chatId, "⏹ Live перенесено в нове повідомлення.");
  const messageId = await app.tg.send(chatId, await liveText(app));
  app.state.live[chatId] = { messageId, startedAt: app.now() };
}

export async function stopLive(app: App, chatId: number, note = "⏹ Live зупинено."): Promise<boolean> {
  const session = app.state.live[chatId];
  if (!session) return false;
  delete app.state.live[chatId];
  try {
    const snapshot = await app.deye.getSnapshot();
    const summary = f.renderAll(snapshot, app.cfg, app.now(), app.state.schedule, app.state.loadSamples);
    await app.tg.edit(chatId, session.messageId, `${summary}\n\n${note}`);
  } catch (err) {
    console.warn("Could not finalize live message:", (err as Error).message);
  }
  return true;
}

/** Called every minute by cron. */
export async function tickLive(app: App): Promise<void> {
  const chats = Object.keys(app.state.live);
  if (!chats.length) return;
  const maxMs = app.cfg.liveMaxMinutes * 60_000;
  let text: string | null = null;

  for (const chat of chats) {
    const chatId = Number(chat);
    const session = app.state.live[chat];
    if (app.now() - session.startedAt >= maxMs) {
      const duration = f.formatDuration(app.cfg.liveMaxMinutes / 60);
      await stopLive(app, chatId, `⏹ Live вимкнено автоматично через ${duration}. Увімкнути знову: /live`);
      continue;
    }
    text ??= await liveText(app); // one Deye request for all chats
    try {
      if ((await app.tg.edit(chatId, session.messageId, text)) === "gone") delete app.state.live[chat];
    } catch (err) {
      console.warn(`Live update failed in chat ${chat}:`, (err as Error).message);
    }
  }
}
