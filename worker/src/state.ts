/**
 * Persistent storage in Cloudflare D1 (SQLite), used as a small key-value table.
 *
 * D1 is used instead of Workers KV because KV is eventually consistent (up to
 * ~60 s between locations): the cron job could read a stale "grid on/off"
 * flag and repeat a notification. D1 reads see the latest write.
 *
 * The bot state is split into sections saved separately and only when they
 * changed, so a webhook (e.g. /live) and the cron job do not overwrite each other.
 */

import type { KeyValue } from "./deye";
import type { LoadSample } from "./forecast";
import type { Schedule, Slot } from "./outage";

export class D1KeyValue implements KeyValue {
  private ready: Promise<unknown> | null = null;

  constructor(private readonly db: D1Database) {}

  private init(): Promise<unknown> {
    this.ready ??= this.db.prepare("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL)").run();
    return this.ready;
  }

  async get(key: string): Promise<string | null> {
    await this.init();
    const row = await this.db.prepare("SELECT value FROM kv WHERE key = ?").bind(key).first<{ value: string }>();
    return row?.value ?? null;
  }

  async put(key: string, value: string): Promise<void> {
    await this.init();
    await this.db.prepare("INSERT OR REPLACE INTO kv (key, value) VALUES (?, ?)").bind(key, value).run();
  }
}

export interface LiveSession {
  messageId: number;
  startedAt: number;
}

/** What was already announced about the outage schedule, so nothing is sent twice. */
export interface OutageNotified {
  group: string;
  days: Record<string, Slot[]>; // date -> slots the chat knows about
  offFor: number | null; // start of the outage already reminded about
  onFor: number | null; // end of the outage already reminded about
}

/** [data time (epoch ms), charge %, load W, 1 = grid on / 0 = off] */
export type HistoryPoint = [at: number, soc: number | null, loadW: number | null, grid: 0 | 1 | null];

export interface State {
  threshold: number | null; // set with /threshold, null = from config
  gridOn: boolean | null; // last known grid state
  gridOffSince: number | null;
  lowNotified: boolean;
  staleNotified: boolean;
  failingSince: number | null; // first failed Deye request in a row
  offSchedule: boolean; // "off schedule" was reported for the current outage
  live: Record<string, LiveSession>; // chat id -> live message
  schedule: Schedule | null; // last outage schedule
  outageNotified: OutageNotified | null; // null = first run, nothing announced yet
  loadSamples: LoadSample[]; // last 20 minutes of load
  highLoadW: number | null; // set with /load, null = from config
  highLoadArmed: boolean; // load dropped since the last high-load alert
  highLoadAt: number | null; // time of the last high-load alert
  forecastOk: boolean; // "will last" was true during this outage
  forecastWarned: boolean; // "will not last" was already sent
  history: HistoryPoint[]; // last 24 hours, for the Mini App chart
}

export const emptyState = (): State => ({
  threshold: null,
  gridOn: null,
  gridOffSince: null,
  lowNotified: false,
  staleNotified: false,
  failingSince: null,
  offSchedule: false,
  live: {},
  schedule: null,
  outageNotified: null,
  loadSamples: [],
  highLoadW: null,
  highLoadArmed: true,
  highLoadAt: null,
  forecastOk: false,
  forecastWarned: false,
  history: [],
});

const SECTIONS = {
  "bot:monitor": (s: State) => ({
    gridOn: s.gridOn,
    gridOffSince: s.gridOffSince,
    lowNotified: s.lowNotified,
    staleNotified: s.staleNotified,
    failingSince: s.failingSince,
    offSchedule: s.offSchedule,
  }),
  "bot:live": (s: State) => ({ live: s.live }),
  "bot:threshold": (s: State) => ({ threshold: s.threshold }),
  "bot:schedule": (s: State) => ({ schedule: s.schedule }),
  "bot:outage": (s: State) => ({ outageNotified: s.outageNotified }),
  "bot:load": (s: State) => ({ loadSamples: s.loadSamples, forecastOk: s.forecastOk, forecastWarned: s.forecastWarned }),
  "bot:history": (s: State) => ({ history: s.history }),
  "bot:highload": (s: State) => ({ highLoadArmed: s.highLoadArmed, highLoadAt: s.highLoadAt }),
  "bot:highload-limit": (s: State) => ({ highLoadW: s.highLoadW }), // apart from the cron flags above
} as const;
type SectionKey = keyof typeof SECTIONS;

export class StateStore {
  private saved = new Map<SectionKey, string>();

  constructor(private readonly kv: KeyValue) {}

  async load(): Promise<State> {
    const state = emptyState();
    for (const key of Object.keys(SECTIONS) as SectionKey[]) {
      const raw = await this.kv.get(key);
      if (!raw) continue;
      try {
        Object.assign(state, JSON.parse(raw));
        this.saved.set(key, raw);
      } catch {
        console.error(`State section ${key} is unreadable, using defaults`);
      }
    }
    // Missing sections are defaults: no need to write them until they change.
    for (const [key, pick] of Object.entries(SECTIONS) as [SectionKey, (s: State) => object][]) {
      if (!this.saved.has(key)) this.saved.set(key, JSON.stringify(pick(emptyState())));
    }
    return state;
  }

  /** Write the sections that changed since load/last save. */
  async save(state: State): Promise<void> {
    for (const [key, pick] of Object.entries(SECTIONS) as [SectionKey, (s: State) => object][]) {
      const raw = JSON.stringify(pick(state));
      if (this.saved.get(key) === raw) continue;
      await this.kv.put(key, raw);
      this.saved.set(key, raw);
    }
  }
}
