/** Worker bindings and settings. Secrets come from `wrangler secret`, the rest from wrangler.toml [vars]. */

export interface Env {
  DB: D1Database;

  // Secrets
  TELEGRAM_BOT_TOKEN: string;
  ALLOWED_CHAT_IDS: string;
  DEYE_APP_ID: string;
  DEYE_APP_SECRET: string;
  DEYE_EMAIL: string;
  DEYE_PASSWORD: string;

  // Plain settings (optional)
  DEYE_BASE_URL?: string;
  BATTERY_CAPACITY_KWH?: string;
  LOW_BATTERY_THRESHOLD?: string;
  BATTERY_MIN_SOC?: string;
  BATTERY_EFFICIENCY?: string;
  HIGH_LOAD_W?: string;
  TZ_NAME?: string;
  MONITOR_EVERY_MINUTES?: string;
  LIVE_MAX_MINUTES?: string;
  STALE_ALERT_MINUTES?: string;
  GRID_SIGNAL_KEY?: string;
  UPS_LOAD_KEY?: string;

  // Outage schedule (optional, uploaded from .env together with the secrets)
  OUTAGE_GROUP?: string;
  OUTAGE_NOTIFY_BEFORE_MIN?: string;
}

export const DEFAULT_BASE_URL = "https://eu1-developer.deyecloud.com/v1.0";

export interface DeyeCredentials {
  appId: string;
  appSecret: string;
  email: string;
  password: string;
  baseUrl: string;
}

export interface Config {
  botToken: string;
  allowedChatIds: Set<number>;
  deye: DeyeCredentials;
  batteryCapacityKwh: number;
  lowBatteryThreshold: number;
  batteryMinSoc: number; // charge at which the inverter shuts down, %
  batteryEfficiency: number; // share of the battery energy that reaches the load
  highLoadW: number; // warn above this load during an outage
  timeZone: string;
  monitorEveryMinutes: number;
  liveMaxMinutes: number;
  staleAlertMinutes: number;
  gridSignalKey?: string;
  upsLoadKey?: string;
  outageGroup?: string; // e.g. "3.1"; undefined = the schedule is turned off
  outageNotifyBeforeMin: number;
}

export class ConfigError extends Error {}

function required(env: Env, name: keyof Env): string {
  const value = String(env[name] ?? "").trim();
  if (!value) throw new ConfigError(`${name} is not set (wrangler secret put ${name})`);
  return value;
}

function int(raw: string | undefined, name: string, fallback: number, low: number, high: number): number {
  if (raw === undefined || raw.trim() === "") return fallback;
  const value = Number(raw);
  if (!Number.isInteger(value) || value < low || value > high) {
    throw new ConfigError(`${name} must be an integer between ${low} and ${high}, got ${raw}`);
  }
  return value;
}

function share(raw: string | undefined, name: string, fallback: number, low: number, high: number): number {
  if (raw === undefined || raw.trim() === "") return fallback;
  const value = Number(raw.replace(",", "."));
  if (!(value >= low && value <= high)) throw new ConfigError(`${name} must be between ${low} and ${high}, got ${raw}`);
  return value;
}

function baseUrl(raw: string | undefined): string {
  const url = (raw?.trim() || DEFAULT_BASE_URL).replace(/\/+$/, "");
  if (url.includes("://developer.deyecloud.com") || !url.endsWith("/v1.0")) {
    throw new ConfigError(`DEYE_BASE_URL looks wrong: ${url}. Use e.g. ${DEFAULT_BASE_URL}`);
  }
  return url;
}

export function loadConfig(env: Env): Config {
  const ids = required(env, "ALLOWED_CHAT_IDS")
    .split(/[,;\s]+/)
    .filter(Boolean)
    .map((part) => {
      const id = Number(part);
      if (!Number.isSafeInteger(id)) throw new ConfigError(`ALLOWED_CHAT_IDS has a non-numeric id: ${part}`);
      return id;
    });

  const capacity = Number((env.BATTERY_CAPACITY_KWH ?? "5.12").replace(",", "."));
  if (!(capacity > 0)) throw new ConfigError("BATTERY_CAPACITY_KWH must be a positive number");

  const timeZone = env.TZ_NAME?.trim() || "Europe/Kyiv";
  try {
    new Intl.DateTimeFormat("en", { timeZone });
  } catch {
    throw new ConfigError(`Unknown time zone in TZ_NAME: ${timeZone}`);
  }

  const outageGroup = env.OUTAGE_GROUP?.trim() || undefined;
  if (outageGroup && !/^[1-6]\.[12]$/.test(outageGroup)) {
    throw new ConfigError(`OUTAGE_GROUP must look like 3.1 (1.1 to 6.2), got ${outageGroup}`);
  }

  return {
    botToken: required(env, "TELEGRAM_BOT_TOKEN"),
    allowedChatIds: new Set(ids),
    deye: {
      appId: required(env, "DEYE_APP_ID"),
      appSecret: required(env, "DEYE_APP_SECRET"),
      email: required(env, "DEYE_EMAIL"),
      password: required(env, "DEYE_PASSWORD"),
      baseUrl: baseUrl(env.DEYE_BASE_URL),
    },
    batteryCapacityKwh: capacity,
    lowBatteryThreshold: int(env.LOW_BATTERY_THRESHOLD, "LOW_BATTERY_THRESHOLD", 30, 1, 99),
    batteryMinSoc: share(env.BATTERY_MIN_SOC, "BATTERY_MIN_SOC", 20, 0, 90),
    batteryEfficiency: share(env.BATTERY_EFFICIENCY, "BATTERY_EFFICIENCY", 0.9, 0.5, 1),
    highLoadW: int(env.HIGH_LOAD_W, "HIGH_LOAD_W", 2000, 100, 20000),
    timeZone,
    monitorEveryMinutes: int(env.MONITOR_EVERY_MINUTES, "MONITOR_EVERY_MINUTES", 3, 1, 30),
    liveMaxMinutes: int(env.LIVE_MAX_MINUTES, "LIVE_MAX_MINUTES", 120, 5, 1440),
    staleAlertMinutes: int(env.STALE_ALERT_MINUTES, "STALE_ALERT_MINUTES", 15, 5, 240),
    gridSignalKey: env.GRID_SIGNAL_KEY?.trim() || undefined,
    upsLoadKey: env.UPS_LOAD_KEY?.trim() || undefined,
    outageGroup,
    outageNotifyBeforeMin: int(env.OUTAGE_NOTIFY_BEFORE_MIN, "OUTAGE_NOTIFY_BEFORE_MIN", 30, 5, 180),
  };
}
