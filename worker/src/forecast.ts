/**
 * Will the battery last until the power is back? Pure functions, no I/O.
 * Same rules as deye_bot/forecast.py.
 */

import type { Snapshot } from "./deye";
import * as m from "./metrics";
import { dateKey, GRACE_MS, timeline, type Outage, type Schedule } from "./outage";

export const LOAD_WINDOW_MS = 20 * 60_000;
export const STALE_AFTER_MS = 15 * 60_000;
export const HIGH_LOAD_REPEAT_MS = 20 * 60_000;
// The power is still on this long into a planned outage: it may yet be cut.
// Later than that it is considered to have returned early.
const LATE_CUT_MS = 30 * 60_000;

/** [when the inverter measured it (epoch ms), watts] */
export type LoadSample = [at: number, watts: number];

export type NoOutage = "no_group" | "no_schedule" | "none_planned" | "off_schedule" | "overdue" | "grid_unknown";

export interface Forecast {
  grid: m.GridState;
  soc: number | null;
  loadW: number | null; // average over LOAD_WINDOW_MS
  samples: number;
  hours: number | null; // null: cannot be estimated, see `problem`
  problem: "stale" | "no_soc" | "no_load" | "idle_load" | null;
  outage: Outage | null; // the planned outage the verdict is about
  note: NoOutage | null; // why there is no outage
  neededHours: number | null;
  enough: boolean | null;
  maxLoadW: number | null; // the load that would last long enough
}

export interface ForecastOptions {
  timeZone: string;
  outageGroup?: string;
  batteryCapacityKwh: number;
  batteryMinSoc: number;
  batteryEfficiency: number;
  gridSignalKey?: string;
  upsLoadKey?: string;
}

export const dataTime = (s: Snapshot) => s.updatedAt ?? s.fetchedAt;
export const isStale = (s: Snapshot, now: number) => s.updatedAt !== null && now - s.updatedAt >= STALE_AFTER_MS;

/**
 * House consumption in W. consumptionPower already includes the UPS/backup
 * output, so the two are never added. The larger one is taken in case a station
 * fills only one.
 */
export function currentLoad(s: Snapshot, upsKey?: string): number | null {
  const known = [s.consumptionPower, m.upsLoadW(s, upsKey)].filter((v): v is number => v !== null);
  return known.length ? Math.max(0, ...known) : null;
}

/** History of the last LOAD_WINDOW_MS. The same cloud data is counted once. */
export function addSample(samples: LoadSample[], at: number, watts: number | null): LoadSample[] {
  const kept = samples.filter(([t]) => t >= at - LOAD_WINDOW_MS && t <= at && !(watts !== null && t === at));
  if (watts !== null) kept.push([at, watts]);
  return kept.sort(([a], [b]) => a - b);
}

/** The planned outage the battery has to cover, or why there is none. */
function outageFor(schedule: Schedule | null, tz: string, now: number, grid: m.GridState): [Outage | null, NoOutage | null] {
  if (grid === "unknown") return [null, "grid_unknown"];
  if (!schedule) return [null, "no_schedule"];
  const outages = timeline(schedule.days, tz);
  const todayKnown = !!schedule.days[dateKey(now, tz)];
  if (grid === "off") {
    const current = outages.find((o) => o.from - GRACE_MS <= now && now < o.to);
    if (current) return [current, null];
    if (!todayKnown) return [null, "no_schedule"];
    if (outages.some((o) => o.to <= now && now <= o.to + GRACE_MS)) return [null, "overdue"];
    return [null, "off_schedule"];
  }
  const ahead = outages.find((o) => o.to > now && now < o.from + LATE_CUT_MS);
  if (ahead) return [ahead, null];
  return [null, todayKnown ? "none_planned" : "no_schedule"];
}

export function makeForecast(
  s: Snapshot,
  o: ForecastOptions,
  now: number,
  schedule: Schedule | null,
  samples: LoadSample[],
): Forecast {
  const fc: Forecast = {
    grid: m.gridStatus(s, o.gridSignalKey).state,
    soc: s.batterySoc,
    loadW: null,
    samples: 0,
    hours: null,
    problem: null,
    outage: null,
    note: null,
    neededHours: null,
    enough: null,
    maxLoadW: null,
  };
  if (isStale(s, now)) return { ...fc, problem: "stale" };
  if (s.batterySoc === null) return { ...fc, problem: "no_soc" };

  const history = addSample(samples, dataTime(s), currentLoad(s, o.upsLoadKey));
  fc.samples = history.length;
  if (history.length) fc.loadW = history.reduce((sum, [, w]) => sum + w, 0) / history.length;

  const energyWh = m.usableEnergyKwh(s.batterySoc, o.batteryCapacityKwh, o.batteryMinSoc, o.batteryEfficiency) * 1000;
  if (energyWh <= 0) fc.hours = 0;
  else if (fc.loadW === null) fc.problem = "no_load";
  else if (fc.loadW < m.IDLE_POWER_W) fc.problem = "idle_load";
  else fc.hours = energyWh / fc.loadW;

  if (!o.outageGroup) fc.note = "no_group";
  else [fc.outage, fc.note] = outageFor(schedule?.group === o.outageGroup ? schedule : null, o.timeZone, now, fc.grid);

  if (fc.outage) {
    const start = fc.grid === "off" ? now : Math.max(fc.outage.from, now);
    fc.neededHours = (fc.outage.to - start) / 3_600_000;
    if (fc.hours !== null) fc.enough = fc.hours >= fc.neededHours;
    if (fc.enough === false && energyWh > 0) fc.maxLoadW = Math.floor(energyWh / fc.neededHours / 10) * 10;
  }
  return fc;
}

/**
 * Whether to send a high-load alert and whether the alert stays armed. After an
 * alert the next one needs both: the load has dropped to the threshold or below,
 * and HIGH_LOAD_REPEAT_MS has passed.
 */
export function checkHighLoad(
  watts: number,
  threshold: number,
  armed: boolean,
  lastAlert: number | null,
  now: number,
): { alert: boolean; armed: boolean } {
  if (watts <= threshold) return { alert: false, armed: true };
  if (armed && (lastAlert === null || now - lastAlert >= HIGH_LOAD_REPEAT_MS)) return { alert: true, armed: false };
  return { alert: false, armed };
}
