/**
 * Planned outage schedule for Lviv: loading, parsing, fallback source, time math.
 *
 * Main source: the backend of poweron.loe.lviv.ua (Lvivoblenergo, official but
 * undocumented). Menu items 238 "Today" and 256 "Tomorrow" hold the schedule as
 * text per group. The list endpoint used by the site itself weighs 2.7 MB and is
 * cached for up to 2 hours; single items are ~3 KB and not cached.
 *
 * Fallback: github.com/yaroslav2901/OE_OUTAGE_DATA, a volunteer mirror (unofficial).
 */

export const LOE_TODAY_URL = "https://api.loe.lviv.ua/api/menu_items/238";
export const LOE_TOMORROW_URL = "https://api.loe.lviv.ua/api/menu_items/256";
export const MIRROR_URL = "https://raw.githubusercontent.com/yaroslav2901/OE_OUTAGE_DATA/main/data/Lvivoblenerho.json";

export const REFRESH_MS = 10 * 60_000;
/** Switching is never exact to the minute: no "off schedule" warning this close to an interval. */
export const GRACE_MS = 10 * 60_000;
const DAY_MIN = 24 * 60;

export type Source = "loe" | "mirror";
/** Minutes from local midnight, e.g. [960, 1080] = 16:00-18:00; the end may be 1440 (24:00). */
export type Slot = [from: number, to: number];

export interface DaySchedule {
  slots: Slot[]; // empty = no outages planned
  asOf: number | null; // "станом на", epoch ms
  source: Source;
}
export type Days = Record<string, DaySchedule>; // "2026-12-18" -> schedule; a missing day is not published

export interface Schedule {
  group: string;
  days: Days;
  attemptedAt: number; // last refresh, successful or not
  checkedAt: number | null; // last successful refresh
  checkedVia: Source | null; // the source that answered then
  failed: boolean; // the last refresh failed, `days` is the saved copy
}

/** The source answered with something we cannot trust or understand. */
export class ScheduleFormatError extends Error {}

// ---------------------------------------------------------------- local time

const formatters = new Map<string, Intl.DateTimeFormat>();

function localParts(ms: number, timeZone: string): number[] {
  let fmt = formatters.get(timeZone);
  if (!fmt) {
    fmt = new Intl.DateTimeFormat("en-US", {
      timeZone, hourCycle: "h23", year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric",
    });
    formatters.set(timeZone, fmt);
  }
  const parts = Object.fromEntries(fmt.formatToParts(ms).map((p) => [p.type, Number(p.value)]));
  return [parts.year, parts.month, parts.day, parts.hour, parts.minute, parts.second];
}

export function dateKey(ms: number, timeZone: string): string {
  const [y, m, d] = localParts(ms, timeZone);
  return `${y}-${String(m).padStart(2, "0")}-${String(d).padStart(2, "0")}`;
}

export function addDays(date: string, days: number): string {
  return new Date(Date.parse(`${date}T00:00:00Z`) + days * 86_400_000).toISOString().slice(0, 10);
}

/** Local wall-clock time (minutes from midnight of `date`) -> epoch ms, with DST. */
export function toEpoch(date: string, minutes: number, timeZone: string): number {
  const wall = Date.parse(`${date}T00:00:00Z`) + minutes * 60_000;
  const offset = (ms: number) => {
    const [y, mo, d, h, mi, s] = localParts(ms, timeZone);
    return Date.UTC(y, mo - 1, d, h, mi, s) - ms;
  };
  const guess = wall - offset(wall);
  return wall - offset(guess);
}

// ------------------------------------------------------------------- parsing

const clockMinutes = (text: string): number => {
  const [h, m] = text.split(":").map(Number);
  const total = h * 60 + m;
  if (!(m < 60 && total <= DAY_MIN)) throw new ScheduleFormatError(`bad time ${text}`);
  return total;
};

function isoDate(text: string): string {
  const [d, m, y] = text.split(".");
  const iso = `${y}-${m}-${d}`;
  const parsed = Date.parse(`${iso}T00:00:00Z`);
  if (Number.isNaN(parsed) || new Date(parsed).toISOString().slice(0, 10) !== iso) throw new ScheduleFormatError(`bad date ${text}`);
  return iso;
}

/** Sort and join touching slots. */
function normalize(slots: Slot[]): Slot[] {
  const out: Slot[] = [];
  for (const [from, to] of [...slots].sort((a, b) => a[0] - b[0])) {
    const last = out.at(-1);
    if (last && from <= last[1]) last[1] = Math.max(last[1], to);
    else out.push([from, to]);
  }
  return out;
}

/**
 * One menu item -> [date, schedule], or null when nothing is published yet.
 * Wording: "Група 3.1. Електроенергії немає з 06:00 до 09:30, з 16:30 до 19:30."
 *          "Група 3.1. Електроенергія є."
 */
export function parseLoe(item: unknown, group: string, timeZone: string): [string, DaySchedule] | null {
  const html = (item as { rawHtml?: unknown } | null)?.rawHtml;
  if (typeof html !== "string") throw new ScheduleFormatError("rawHtml is missing");
  const text = html.replace(/<[^>]*>/g, "\n").replace(/&nbsp;/g, " ");
  if (!text.trim()) return null;

  const date = /Графік погодинних відключень на (\d\d\.\d\d\.\d{4})/.exec(text);
  const asOf = /станом на (\d\d:\d\d) (\d\d\.\d\d\.\d{4})/.exec(text);
  const line = text.split("\n").map((l) => l.trim()).find((l) => l.startsWith(`Група ${group}.`));
  if (!date || !line) throw new ScheduleFormatError(`no ${date ? `group ${group}` : "date"} in the schedule`);

  const body = line.slice(`Група ${group}.`.length).trim();
  let slots: Slot[] = [];
  if (!/^Електроенергія є\.?$/.test(body)) {
    if (!/^Електроенергії немає( з \d\d:\d\d до \d\d:\d\d,?)+\.?$/.test(body)) throw new ScheduleFormatError(`unknown wording: ${body.slice(0, 80)}`);
    const all = [...body.matchAll(/з (\d\d:\d\d) до (\d\d:\d\d)/g)].map((m): Slot => [clockMinutes(m[1]), clockMinutes(m[2])]);
    if (all.some(([from, to]) => from > to)) throw new ScheduleFormatError(`reversed interval: ${body.slice(0, 80)}`);
    slots = all.filter(([from, to]) => from < to);
    // The operator has published broken schedules with only "з 00:00 до 00:00".
    if (!slots.length) throw new ScheduleFormatError("only zero-length intervals");
  }
  return [
    isoDate(date[1]),
    { slots: normalize(slots), asOf: asOf ? toEpoch(isoDate(asOf[2]), clockMinutes(asOf[1]), timeZone) : null, source: "loe" },
  ];
}

/** Mirror: hours "1".."24", each yes / no / first (first half off) / second (second half off). */
export function parseMirror(data: unknown, group: string, timeZone: string): Days {
  const fact = (data as { fact?: { update?: unknown; data?: Record<string, Record<string, Record<string, string>>> } } | null)?.fact;
  if (!fact?.data || typeof fact.data !== "object") throw new ScheduleFormatError("fact.data is missing");
  const update = /^(\d\d\.\d\d\.\d{4}) (\d\d:\d\d)$/.exec(String(fact.update ?? ""));
  const asOf = update ? toEpoch(isoDate(update[1]), clockMinutes(update[2]), timeZone) : null;

  const days: Days = {};
  for (const [midnight, groups] of Object.entries(fact.data)) {
    const hours = groups?.[`GPV${group}`];
    if (!/^\d{10}$/.test(midnight) || !hours) throw new ScheduleFormatError(`no group ${group} in the mirror`);
    const slots: Slot[] = [];
    for (let hour = 1; hour <= 24; hour++) {
      const start = (hour - 1) * 60;
      const code = hours[String(hour)];
      if (code === "no") slots.push([start, start + 60]);
      else if (code === "first") slots.push([start, start + 30]);
      else if (code === "second") slots.push([start + 30, start + 60]);
      else if (code !== "yes") throw new ScheduleFormatError(`unknown hour code ${code}`);
    }
    days[dateKey(Number(midnight) * 1000, timeZone)] = { slots: normalize(slots), asOf, source: "mirror" };
  }
  return days;
}

// ------------------------------------------------------------------- loading

export interface Loaded {
  source: Source;
  days: Days;
}

export class ScheduleClient {
  constructor(
    private readonly group: string,
    private readonly timeZone: string,
    private readonly fetchFn: typeof fetch = (...args) => fetch(...args),
  ) {}

  private async json(url: string): Promise<unknown> {
    const response = await this.fetchFn(url, {
      headers: { Accept: "application/json", "User-Agent": "deye-bot" },
      signal: AbortSignal.timeout(10_000),
    });
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response.json();
  }

  private async official(today: string): Promise<Days> {
    const [first, second] = await Promise.allSettled([this.json(LOE_TODAY_URL), this.json(LOE_TOMORROW_URL)]);
    if (first.status === "rejected") throw first.reason;
    const days: Days = {};
    const current = parseLoe(first.value, this.group, this.timeZone);
    // Shortly after midnight "Today" still holds yesterday; anything older is not live data.
    if (current && current[0] < addDays(today, -1)) throw new ScheduleFormatError(`outdated schedule for ${current[0]}`);
    if (current) days[current[0]] = current[1];
    try {
      if (second.status === "rejected") throw second.reason;
      const next = parseLoe(second.value, this.group, this.timeZone);
      // Both items may hold the same date around midnight: the newer one wins.
      if (next && (days[next[0]]?.asOf ?? 0) <= (next[1].asOf ?? 0)) days[next[0]] = next[1];
    } catch (err) {
      console.warn("Tomorrow's schedule is unavailable:", (err as Error).message);
    }
    return days;
  }

  private async mirror(today: string): Promise<Days> {
    const days = parseMirror(await this.json(MIRROR_URL), this.group, this.timeZone);
    if (!days[today]) throw new ScheduleFormatError("the mirror has no schedule for today");
    return days;
  }

  /** Official source first, then the mirror. null = both failed. */
  async load(now: number): Promise<Loaded | null> {
    const today = dateKey(now, this.timeZone);
    for (const source of ["loe", "mirror"] as const) {
      try {
        return { source, days: await (source === "loe" ? this.official(today) : this.mirror(today)) };
      } catch (err) {
        console.warn(`Outage schedule: source ${source} failed:`, (err as Error).message);
      }
    }
    return null;
  }
}

/**
 * Combine a saved schedule with a fresh answer. The official source always wins;
 * the mirror replaces a saved day only with a newer version, so switching
 * sources never brings an old schedule back.
 */
export function mergeDays(saved: Days, fresh: Days, today: string): Days {
  const merged: Days = { ...saved };
  for (const [date, day] of Object.entries(fresh)) {
    const old = merged[date];
    if (!old || day.source === "loe" || (day.asOf ?? 0) > (old.asOf ?? 0)) merged[date] = day;
  }
  // Yesterday is kept for outages that cross midnight.
  return Object.fromEntries(Object.entries(merged).filter(([date]) => date >= addDays(today, -1)).sort());
}

export async function refreshSchedule(
  saved: Schedule | null, client: Pick<ScheduleClient, "load">, group: string, timeZone: string, now: number,
): Promise<Schedule> {
  const base = saved?.group === group ? saved : null; // the group was changed in the settings
  if (base && now - base.attemptedAt < REFRESH_MS - 15_000) return base;
  const fresh = await client.load(now);
  return {
    group,
    days: mergeDays(base?.days ?? {}, fresh?.days ?? {}, dateKey(now, timeZone)),
    attemptedAt: now,
    checkedAt: fresh ? now : base?.checkedAt ?? null,
    checkedVia: fresh ? fresh.source : base?.checkedVia ?? null,
    failed: fresh === null,
  };
}

// ------------------------------------------------------------------- queries

export interface Outage {
  from: number; // epoch ms
  to: number;
}

/** All known outages in time order; 22:00-24:00 and 00:00-01:30 become one. */
export function timeline(days: Days, timeZone: string): Outage[] {
  const out: Outage[] = [];
  for (const [date, day] of Object.entries(days).sort(([a], [b]) => (a < b ? -1 : 1))) {
    for (const [start, end] of day.slots) {
      const from = toEpoch(date, start, timeZone);
      const to = toEpoch(date, end, timeZone);
      const last = out.at(-1);
      if (last && from <= last.to) last.to = Math.max(last.to, to);
      else out.push({ from, to });
    }
  }
  return out;
}

export interface Upcoming {
  current: Outage | null; // planned outage in progress
  next: Outage | null; // the nearest one that has not started
}

export function upcoming(schedule: Schedule, timeZone: string, now: number): Upcoming {
  const all = timeline(schedule.days, timeZone);
  return {
    current: all.find((o) => o.from <= now && now < o.to) ?? null,
    next: all.find((o) => o.from > now) ?? null,
  };
}

/** Should there be power at `at`? null = no schedule for that day. */
export function powerExpected(schedule: Schedule | null, timeZone: string, at: number): boolean | null {
  if (!schedule?.days[dateKey(at, timeZone)]) return null;
  return !timeline(schedule.days, timeZone).some((o) => at >= o.from - GRACE_MS && at <= o.to + GRACE_MS);
}
