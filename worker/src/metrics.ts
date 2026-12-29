/** Interpretation of a Snapshot: battery flow, runtime, grid presence, UPS load. Pure functions. */

import { toNumber, type DataPoint, type Snapshot } from "./deye";

export const IDLE_POWER_W = 20;
const GRID_IMPORT_PROOF_W = 50;
const GRID_MIN_FREQUENCY_HZ = 40;
const GRID_MIN_VOLTAGE_V = 150;

export type BatteryState = "charging" | "discharging" | "idle" | "unknown";
export interface BatteryFlow {
  state: BatteryState;
  powerW: number;
}

/**
 * Charging or discharging, and how fast. chargePower/dischargePower are
 * unambiguous and preferred; otherwise batteryPower with the Deye convention
 * "positive = discharging" (confirmed on a real station: -25 W while charging).
 */
export function batteryFlow(s: Snapshot): BatteryFlow {
  const charge = s.chargePower ?? 0;
  const discharge = s.dischargePower ?? 0;
  if (charge > IDLE_POWER_W && charge >= discharge) return { state: "charging", powerW: charge };
  if (discharge > IDLE_POWER_W) return { state: "discharging", powerW: discharge };

  const power = s.batteryPower;
  if (power === null) {
    const unknown = s.chargePower === null && s.dischargePower === null;
    return { state: unknown ? "unknown" : "idle", powerW: 0 };
  }
  if (power > IDLE_POWER_W) return { state: "discharging", powerW: power };
  if (power < -IDLE_POWER_W) return { state: "charging", powerW: -power };
  return { state: "idle", powerW: 0 };
}

export const storedEnergyKwh = (soc: number, capacityKwh: number) =>
  (capacityKwh * Math.max(0, Math.min(soc, 100))) / 100;

/** Energy above the shutdown level, after inverter losses. */
export const usableEnergyKwh = (soc: number, capacityKwh: number, minSoc = 0, efficiency = 1) =>
  Math.max(0, storedEnergyKwh(soc, capacityKwh) - (capacityKwh * minSoc) / 100) * efficiency;

export function hoursUntilEmpty(soc: number, capacityKwh: number, dischargeW: number): number | null {
  return dischargeW > 0 ? (storedEnergyKwh(soc, capacityKwh) * 1000) / dischargeW : null;
}

export function hoursUntilFull(soc: number, capacityKwh: number, chargeW: number): number | null {
  return chargeW > 0 ? ((capacityKwh - storedEnergyKwh(soc, capacityKwh)) * 1000) / chargeW : null;
}

/** Power drawn from the grid. purchasePower is null on some stations; wirePower is the net grid power. */
export function gridImportW(s: Snapshot): number | null {
  if (s.purchasePower !== null) return s.purchasePower;
  if (s.wirePower !== null) return Math.max(s.wirePower, 0);
  return null;
}

const unitOf = (p: DataPoint) => (p.unit ?? "").trim().toLowerCase();

export function pointWatts(p: DataPoint): number | null {
  const value = toNumber(p.value);
  if (value === null) return null;
  if (unitOf(p) === "w") return value;
  if (unitOf(p) === "kw") return value * 1000;
  return null;
}

function findPoint(points: Record<string, DataPoint>, words: string[], units: string[]): DataPoint | undefined {
  const matches = Object.values(points).filter(
    (p) => words.every((w) => p.key.toLowerCase().includes(w)) && units.includes(unitOf(p)),
  );
  // Prefer a "total" value over per-phase ones (L1/L2/L3).
  matches.sort((a, b) => Number(!a.key.toLowerCase().includes("total")) - Number(!b.key.toLowerCase().includes("total")));
  return matches[0];
}

export type GridState = "on" | "off" | "unknown";
export interface GridStatus {
  state: GridState;
  point?: DataPoint;
}

/** Grid presence: inverter grid frequency/voltage if available, otherwise proven by import power. */
export function gridStatus(s: Snapshot, signalKey?: string): GridStatus {
  const point = signalKey
    ? s.points[signalKey]
    : findPoint(s.points, ["grid", "freq"], ["hz"]) ?? findPoint(s.points, ["grid", "volt"], ["v"]);
  const value = point ? toNumber(point.value) : null;
  if (point && value !== null) {
    const limit = unitOf(point) === "hz" ? GRID_MIN_FREQUENCY_HZ : GRID_MIN_VOLTAGE_V;
    return { state: value > limit ? "on" : "off", point };
  }
  if ((gridImportW(s) ?? 0) > GRID_IMPORT_PROOF_W) return { state: "on" };
  return { state: "unknown" };
}

export function upsLoadW(s: Snapshot, key?: string): number | null {
  const point = key ? s.points[key] : findPoint(s.points, ["ups"], ["w", "kw"]);
  return point ? pointWatts(point) : null;
}
