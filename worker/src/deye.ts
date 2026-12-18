/**
 * Deye Cloud OpenAPI client (https://eu1-developer.deyecloud.com/v2/api-docs).
 *
 * - POST /account/token?appId=..  -> accessToken, expiresIn (seconds, ~60 days)
 * - POST /station/list, /station/device  -> station id, inverter serial (cached in KV)
 * - POST /station/latest, /device/latest -> live data
 *
 * There is no refresh-token endpoint: an expired or rejected token means a new login.
 */

import type { DeyeCredentials } from "./config";

export class DeyeError extends Error {}
export class DeyeAuthError extends DeyeError {}
export class DeyeUnavailableError extends DeyeError {}
export class DeyeApiError extends DeyeError {
  constructor(message: string, readonly code?: string) {
    super(message);
  }
}

export interface DataPoint {
  key: string;
  value: string;
  unit?: string | null;
}

/** Latest station state. Field names mirror /station/latest; power in W, times in epoch ms. */
export interface Snapshot {
  stationId: number;
  batterySoc: number | null;
  batteryPower: number | null;
  chargePower: number | null;
  dischargePower: number | null;
  consumptionPower: number | null;
  generationPower: number | null;
  purchasePower: number | null;
  wirePower: number | null;
  updatedAt: number | null;
  fetchedAt: number;
  points: Record<string, DataPoint>;
}

/** Small persistent key-value store (Workers KV in production, a Map in tests). */
export interface KeyValue {
  get(key: string): Promise<string | null>;
  put(key: string, value: string): Promise<void>;
}

type Json = Record<string, any>;

const AUTH_ERROR_CODES = new Set(["2101017"]); // "auth token not found"
const TOKEN_MARGIN_MS = 5 * 60_000;
const TOKEN_KEY = "deye:token";
const DISCOVERY_KEY = "deye:discovery";

export function toNumber(value: unknown): number | null {
  if (value === null || value === undefined || value === "" || typeof value === "boolean") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

/** Unix timestamp in seconds or milliseconds (number or string) -> epoch ms. */
export function parseTimestamp(value: unknown): number | null {
  const n = toNumber(value);
  if (n === null || n <= 0) return null;
  return n > 1e12 ? n : n * 1000;
}

export async function sha256Hex(text: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export function snapshotFromApi(
  stationId: number,
  station: Json,
  device: Json | null,
  inverterSn: string | null,
  fetchedAt: number,
): Snapshot {
  const points: Record<string, DataPoint> = {};
  for (const item of device?.deviceDataList ?? []) {
    if (inverterSn && item.deviceSn !== inverterSn) continue;
    for (const p of item.dataList ?? []) {
      if (typeof p.key === "string" && p.key) points[p.key] = { key: p.key, value: String(p.value ?? ""), unit: p.unit };
    }
    break;
  }
  return {
    stationId,
    batterySoc: toNumber(station.batterySOC),
    batteryPower: toNumber(station.batteryPower),
    chargePower: toNumber(station.chargePower),
    dischargePower: toNumber(station.dischargePower),
    consumptionPower: toNumber(station.consumptionPower),
    generationPower: toNumber(station.generationPower),
    purchasePower: toNumber(station.purchasePower),
    wirePower: toNumber(station.wirePower),
    updatedAt: parseTimestamp(station.lastUpdateTime),
    fetchedAt,
    points,
  };
}

export interface DeyeClientOptions {
  fetch?: typeof fetch;
  now?: () => number;
  sleep?: (ms: number) => Promise<void>;
  maxAttempts?: number;
  timeoutMs?: number;
  cacheTtlMs?: number;
}

export class DeyeClient {
  private readonly fetchFn: typeof fetch;
  private readonly now: () => number;
  private readonly sleep: (ms: number) => Promise<void>;
  private readonly maxAttempts: number;
  private readonly timeoutMs: number;
  private readonly cacheTtlMs: number;
  private token: { value: string; expiresAt: number } | null = null;
  private cached: Snapshot | null = null;
  private inflight: Promise<Snapshot> | null = null;

  constructor(
    private readonly creds: DeyeCredentials,
    private readonly store: KeyValue,
    options: DeyeClientOptions = {},
  ) {
    this.fetchFn = options.fetch ?? ((...args) => fetch(...args));
    this.now = options.now ?? Date.now;
    this.sleep = options.sleep ?? ((ms) => new Promise((resolve) => setTimeout(resolve, ms)));
    this.maxAttempts = options.maxAttempts ?? 3;
    this.timeoutMs = options.timeoutMs ?? 15_000;
    this.cacheTtlMs = options.cacheTtlMs ?? 60_000;
  }

  /** Station state; repeated calls within the cache TTL share one request. */
  async getSnapshot(): Promise<Snapshot> {
    if (this.cached && this.now() - this.cached.fetchedAt < this.cacheTtlMs) return this.cached;
    this.inflight ??= this.fetchSnapshot().finally(() => (this.inflight = null));
    this.cached = await this.inflight;
    return this.cached;
  }

  private async fetchSnapshot(): Promise<Snapshot> {
    const { stationId, inverterSn } = await this.discover();
    const station = await this.call("/station/latest", { stationId });
    let device: Json | null = null;
    if (inverterSn) {
      try {
        device = await this.call("/device/latest", { deviceList: [inverterSn] });
      } catch (err) {
        if (!(err instanceof DeyeError)) throw err;
        console.warn("device/latest failed, using station data only:", err.message);
      }
    }
    return snapshotFromApi(stationId, station, device, inverterSn, this.now());
  }

  private async discover(): Promise<{ stationId: number; inverterSn: string | null }> {
    const saved = await this.store.get(DISCOVERY_KEY);
    if (saved) return JSON.parse(saved);

    const list = await this.call("/station/list", { page: 1, size: 200 });
    const station = (list.stationList ?? [])[0];
    if (!station?.id) throw new DeyeApiError("No stations found in this Deye Cloud account");
    const stationId = Number(station.id);

    const devices = await this.call("/station/device", { page: 1, size: 200, stationIds: [stationId] });
    const inverter = (devices.deviceListItems ?? []).find((d: Json) => d.deviceType === "INVERTER");
    const result = { stationId, inverterSn: inverter?.deviceSn ? String(inverter.deviceSn) : null };
    await this.store.put(DISCOVERY_KEY, JSON.stringify(result));
    return result;
  }

  // ------------------------------------------------------------------ auth

  private async getToken(): Promise<string> {
    if (!this.token) {
      const saved = await this.store.get(TOKEN_KEY);
      if (saved) this.token = JSON.parse(saved);
    }
    if (!this.token || this.now() >= this.token.expiresAt) await this.login();
    return this.token!.value;
  }

  private async login(): Promise<void> {
    const payload = {
      appSecret: this.creds.appSecret,
      email: this.creds.email,
      password: await sha256Hex(this.creds.password),
    };
    const query = `?appId=${encodeURIComponent(this.creds.appId)}`;
    const { status, data } = await this.post(`/account/token${query}`, payload);
    if (status >= 400 || !data.success) {
      // Never include the payload: it holds secrets.
      throw new DeyeAuthError(`Login to Deye Cloud failed (HTTP ${status}, code ${data.code}): ${data.msg}`);
    }
    let value = String(data.accessToken ?? "").trim();
    if (!value) throw new DeyeAuthError("Login response has no accessToken");
    if (value.toLowerCase().startsWith("bearer ")) value = value.slice(7).trim();

    const ttlMs = (toNumber(data.expiresIn) ?? 3600) * 1000;
    this.token = { value, expiresAt: this.now() + Math.max(60_000, ttlMs - TOKEN_MARGIN_MS) };
    await this.store.put(TOKEN_KEY, JSON.stringify(this.token));
    console.log(`Logged in to Deye Cloud, token valid for ~${Math.round(ttlMs / 3_600_000)} h`);
  }

  private async invalidateToken(): Promise<void> {
    this.token = null;
    await this.store.put(TOKEN_KEY, "");
  }

  // ------------------------------------------------------------- transport

  /** Authenticated POST; logs in again once if the token was rejected. */
  async call(path: string, payload: Json): Promise<Json> {
    for (let attempt = 0; attempt < 2; attempt++) {
      const token = await this.getToken();
      const { status, data } = await this.post(path, payload, { Authorization: `Bearer ${token}` });
      if (status === 401 || status === 403 || AUTH_ERROR_CODES.has(String(data.code))) {
        await this.invalidateToken();
        if (attempt === 0) continue;
        break;
      }
      if (status >= 400) throw new DeyeApiError(`${path}: HTTP ${status}: ${data.msg}`, data.code);
      if (!data.success) throw new DeyeApiError(`${path}: code ${data.code}: ${data.msg}`, data.code);
      return data;
    }
    throw new DeyeAuthError(`${path}: token rejected even after a fresh login`);
  }

  /** POST with timeout and retries on network errors, 429 and 5xx. */
  private async post(path: string, payload: Json, headers: Record<string, string> = {}): Promise<{ status: number; data: Json }> {
    const url = this.creds.baseUrl + path;
    let problem = "unknown error";
    for (let attempt = 1; attempt <= this.maxAttempts; attempt++) {
      let delay = 1000 * 2 ** (attempt - 1);
      try {
        const response = await this.fetchFn(url, {
          method: "POST",
          headers: { "Content-Type": "application/json", ...headers },
          body: JSON.stringify(payload),
          signal: AbortSignal.timeout(this.timeoutMs),
        });
        if (response.status === 429 || response.status >= 500) {
          problem = `HTTP ${response.status}`;
          const retryAfter = toNumber(response.headers.get("Retry-After"));
          if (retryAfter) delay = Math.min(Math.max(delay, retryAfter * 1000), 30_000);
        } else {
          const data = await response.json().catch(() => {
            if (response.status >= 400) return {};
            throw new DeyeApiError(`${path}: response is not JSON`);
          });
          return { status: response.status, data: data as Json };
        }
      } catch (err) {
        if (err instanceof DeyeError) throw err;
        problem = err instanceof Error && err.name === "TimeoutError" ? "timeout" : "network error";
      }
      console.warn(`POST ${path.split("?")[0]} failed (${problem}), attempt ${attempt}/${this.maxAttempts}`);
      if (attempt < this.maxAttempts) await this.sleep(delay);
    }
    throw new DeyeUnavailableError(`Deye Cloud unavailable (${path.split("?")[0]}: ${problem})`);
  }
}
