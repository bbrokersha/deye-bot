/** Message texts (Ukrainian, Telegram HTML). */

import type { Config } from "./config";
import { DeyeApiError, DeyeAuthError, DeyeError, DeyeUnavailableError, toNumber, type DataPoint, type Snapshot } from "./deye";
import { makeForecast, type Forecast, type LoadSample, type NoOutage } from "./forecast";
import * as m from "./metrics";
import { addDays, dateKey, powerExpected, upcoming, type Outage, type Schedule, type Slot, type Source } from "./outage";

const STALE_AFTER_MIN = 15;
const OFF_SCHEDULE_TITLE = "Відключення не за графіком";

export const MAIN_MENU_TEXT = "☀️ <b>Моніторинг інвертора Deye</b>\n\nНатисніть «Панель»: там світло, батарея і графік відключень.";

export const HELP_TEXT = [
  "☀️ <b>Моніторинг інвертора Deye</b>",
  "",
  "/start — головне меню",
  "/battery — батарея",
  "/grid — мережа",
  "/load — навантаження",
  "/load 2500 — поріг попередження про велике навантаження, Вт",
  "/forecast — чи вистачить батареї до світла",
  "/all — зведення",
  "/schedule — графік планових відключень",
  "/live — повідомлення, що оновлюється щохвилини",
  "/stop — вимкнути /live",
  "/threshold 25 — поріг сповіщення про низький заряд",
  "",
  "Сповіщення приходять самі: коли зникає чи з'являється світло, " +
    "коли батарея сідає нижче порога і коли від інвертора довго немає даних. " +
    "Під час відключення також: про велике навантаження і якщо заряду перестало вистачати.",
].join("\n");

export type Opts = Pick<
  Config,
  | "batteryCapacityKwh"
  | "batteryMinSoc"
  | "batteryEfficiency"
  | "highLoadW"
  | "timeZone"
  | "gridSignalKey"
  | "upsLoadKey"
  | "outageGroup"
>;

// ------------------------------------------------------------------ helpers

const decimal = (value: number, digits: number) => value.toFixed(digits).replace(".", ",");

export function formatPower(watts: number | null): string {
  if (watts === null) return "н/д";
  const w = Math.abs(watts);
  return w >= 1000 ? `${decimal(w / 1000, 2)} кВт` : `${Math.round(w)} Вт`;
}

export function formatDuration(hours: number): string {
  if (hours >= 48) return "понад 2 доби";
  const total = Math.round(hours * 60);
  const h = Math.floor(total / 60);
  const min = total % 60;
  if (h === 0) return `${Math.max(min, 1)} хв`;
  return min === 0 ? `${h} год` : `${h} год ${min} хв`;
}

export function batteryBar(soc: number, segments = 10): string {
  const filled = Math.round((Math.max(0, Math.min(soc, 100)) / 100) * segments);
  return "▰".repeat(filled) + "▱".repeat(segments - filled);
}

export function formatAge(minutes: number): string {
  if (minutes < 1) return "щойно";
  if (minutes < 60) return `${minutes} хв тому`;
  const h = Math.floor(minutes / 60);
  const min = minutes % 60;
  if (h < 24) return min ? `${h} год ${min} хв тому` : `${h} год тому`;
  return `${Math.floor(h / 24)} дн тому`;
}

const minutesSince = (ms: number, now: number) => Math.max(0, Math.floor((now - ms) / 60_000));

function dayKey(ms: number, timeZone: string): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone, year: "numeric", month: "2-digit", day: "2-digit" }).format(ms);
}

/** "14:32" for today, "06.12 14:32" otherwise. */
export function formatClock(ms: number, timeZone: string, now: number): string {
  const time = new Intl.DateTimeFormat("en-GB", { timeZone, hour: "2-digit", minute: "2-digit", hour12: false }).format(ms);
  if (dayKey(ms, timeZone) === dayKey(now, timeZone)) return time;
  const date = new Intl.DateTimeFormat("en-GB", { timeZone, day: "2-digit", month: "2-digit" }).format(ms).replace("/", ".");
  return `${date} ${time}`;
}

export function formatFreshness(updatedAt: number | null, timeZone: string, now: number): string {
  if (updatedAt === null) return "🕒 Час оновлення в хмарі невідомий";
  const minutes = minutesSince(updatedAt, now);
  let line = `🕒 Дані з хмари: ${formatClock(updatedAt, timeZone, now)} (${formatAge(minutes)})`;
  if (minutes >= STALE_AFTER_MIN) line += "\n⚠️ Дані застаріли: інвертор давно не надсилав оновлень";
  return line;
}

const escapeHtml = (text: string) => text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

function formatPoint(p: DataPoint): string {
  const units: Record<string, string> = { hz: "Гц", v: "В", w: "Вт", kw: "кВт" };
  const unit = units[(p.unit ?? "").trim().toLowerCase()] ?? p.unit ?? "";
  const value = toNumber(p.value);
  const shown = value === null ? p.value : decimal(value, unit === "Гц" ? 2 : 1);
  return `${shown} ${unit}`.trim();
}

const gridLabel = (s: m.GridStatus) => ({ on: "✅ є", off: "❌ немає", unknown: "❔ невідомо" })[s.state];

/** "~4 год" at this power, counting only the energy above the shutdown level. */
function runtime(soc: number, powerW: number, o: Opts): string {
  const energy = m.usableEnergyKwh(soc, o.batteryCapacityKwh, o.batteryMinSoc, o.batteryEfficiency);
  return energy > 0 ? `~${formatDuration((energy * 1000) / powerW)}` : "заряд на резерві";
}

/** "76%, 🔻 розряд 410 Вт, ~9 год 30 хв" */
export function batterySummary(s: Snapshot, o: Opts, withTime = true): string {
  const soc = s.batterySoc;
  const parts = [soc !== null ? `<b>${Math.round(soc)}%</b>` : "н/д"];
  const flow = m.batteryFlow(s);
  if (flow.state === "charging") parts.push(`🔌 заряд ${formatPower(flow.powerW)}`);
  if (flow.state === "discharging") {
    parts.push(`🔻 розряд ${formatPower(flow.powerW)}`);
    if (soc !== null && withTime) parts.push(runtime(soc, flow.powerW, o));
  }
  if (flow.state === "idle") parts.push("⏸ без змін");
  return parts.join(", ");
}

// ------------------------------------------------------------------ screens

export function renderBattery(s: Snapshot, o: Opts, now = Date.now()): string {
  const soc = s.batterySoc;
  const lines = ["🔋 <b>Батарея</b>", ""];
  lines.push(soc === null ? "Заряд: н/д" : `Заряд: <b>${Math.round(soc)}%</b>  ${batteryBar(soc)}`);

  const flow = m.batteryFlow(s);
  if (flow.state === "charging") {
    lines.push(`Стан: 🔌 заряджається, <b>${formatPower(flow.powerW)}</b>`);
    const hours = soc !== null && soc < 100 ? m.hoursUntilFull(soc, o.batteryCapacityKwh, flow.powerW) : null;
    if (hours !== null) lines.push(`До повного заряду: ~${formatDuration(hours)}`);
  } else if (flow.state === "discharging") {
    lines.push(`Стан: 🔻 розряджається, <b>${formatPower(flow.powerW)}</b>`);
    if (soc !== null) {
      lines.push(`Вистачить на: <b>${runtime(soc, flow.powerW, o)}</b> за поточного споживання (до ${o.batteryMinSoc}%)`);
    }
  } else if (flow.state === "idle") {
    lines.push("Стан: ⏸ не заряджається і не розряджається");
  } else {
    lines.push("Стан: н/д");
  }

  if (soc !== null) {
    const stored = decimal(m.storedEnergyKwh(soc, o.batteryCapacityKwh), 2);
    lines.push(`Енергії в батареї: ~${stored} з ${decimal(o.batteryCapacityKwh, 2)} кВт·год`);
  }
  lines.push("", formatFreshness(s.updatedAt, o.timeZone, now));
  return lines.join("\n");
}

export function renderGrid(s: Snapshot, o: Opts, now = Date.now()): string {
  const status = m.gridStatus(s, o.gridSignalKey);
  const lines = ["⚡ <b>Мережа</b>", "", `Світло: <b>${gridLabel(status)}</b>`];
  if (status.point) {
    const unit = (status.point.unit ?? "").trim().toLowerCase();
    const label =
      ({ hz: "Частота мережі", v: "Напруга мережі" } as Record<string, string>)[unit] ??
      `Показник інвертора «${escapeHtml(status.point.key)}»`;
    lines.push(`${label}: ${formatPoint(status.point)}`);
  }
  lines.push(`Беремо з мережі: <b>${formatPower(m.gridImportW(s))}</b>`);
  if (status.state === "unknown") {
    lines.push(
      "",
      "ℹ️ Інвертор не передає напругу чи частоту мережі, а з мережі зараз " +
        "нічого не береться, тому наявність світла визначити не вдалося.",
    );
  }
  lines.push("", formatFreshness(s.updatedAt, o.timeZone, now));
  return lines.join("\n");
}

export function renderLoad(s: Snapshot, o: Opts, now = Date.now(), highLoadW: number | null = null): string {
  const lines = [
    "🏠 <b>Навантаження</b>",
    "",
    `Споживання будинку: <b>${formatPower(s.consumptionPower)}</b>`,
    `З них UPS/backup-вихід: ${formatPower(m.upsLoadW(s, o.upsLoadKey))}`,
  ];
  const sources: string[] = [];
  const gridIn = m.gridImportW(s);
  if ((gridIn ?? 0) > m.IDLE_POWER_W) sources.push(`• мережа: ${formatPower(gridIn)}`);
  const flow = m.batteryFlow(s);
  if (flow.state === "discharging") sources.push(`• батарея: ${formatPower(flow.powerW)}`);
  if ((s.generationPower ?? 0) > m.IDLE_POWER_W) sources.push(`• сонце: ${formatPower(s.generationPower)}`);
  if (sources.length) lines.push("", "Звідки енергія:", ...sources);
  const threshold = formatPower(highLoadW ?? o.highLoadW);
  lines.push("", `Попередження без світла: понад ${threshold} (змінити: <code>/load 2500</code>)`);
  lines.push("", formatFreshness(s.updatedAt, o.timeZone, now));
  return lines.join("\n");
}

/** The short answer for the summary and the "power is off" message. */
export function forecastLine(fc: Forecast, o: Opts, now: number): string {
  if (fc.problem === "stale") return "⏳ Прогноз: дані застаріли, не рахую";
  if (fc.problem === "no_soc" || fc.problem === "no_load") return "⏳ Прогноз: бракує даних";
  if (fc.problem === "idle_load") return "⏳ Прогноз: навантаження майже нульове, час не рахую";

  const lasts = fc.hours ? `батареї на ~${formatDuration(fc.hours)}` : `заряд уже на резерві (${o.batteryMinSoc}%)`;
  if (!fc.outage) return `⏳ ${lasts[0].toUpperCase()}${lasts.slice(1)}`;
  const mark = fc.enough ? "✅ так" : "❌ ні";
  let text: string;
  if (fc.grid === "off") {
    text = `⏳ Чи вистачить до світла: <b>${mark}</b>, ${lasts}, за графіком увімкнуть ${clockWithDay(fc.outage.to, o, now)}`;
  } else {
    const when = fc.outage.from > now ? `о ${formatClock(fc.outage.from, o.timeZone, now)}` : "за графіком";
    text = `⏳ На відключення ${when}: <b>${mark}</b>, ${lasts}`;
  }
  if (fc.maxLoadW) text += ` (щоб дотягнути: до ${formatPower(fc.maxLoadW)})`;
  return text;
}

const NO_OUTAGE_NOTES: Partial<Record<NoOutage, string>> = {
  no_schedule: "Часу відключення чи увімкнення не знаю: немає даних графіка.",
  none_planned: "Планових відключень попереду не заплановано.",
  off_schedule: `⚠️ <b>${OFF_SCHEDULE_TITLE}</b>: коли ввімкнуть, невідомо.`,
  overdue: "За графіком світло вже мало з'явитися: коли ввімкнуть, невідомо.",
  grid_unknown: "Чи є зараз світло, визначити не вдалося.",
};

export function renderForecast(
  s: Snapshot,
  o: Opts,
  now = Date.now(),
  schedule: Schedule | null = null,
  samples: LoadSample[] = [],
): string {
  const fc = makeForecast(s, o, now, schedule, samples);
  const lines = ["⏳ <b>Чи вистачить батареї?</b>", "", `Світло: <b>${gridLabel(m.gridStatus(s, o.gridSignalKey))}</b>`];
  const done = () => [...lines, "", formatFreshness(s.updatedAt, o.timeZone, now)].join("\n");

  if (fc.problem === "stale") {
    lines.push("", "Дані застарілі, тому прогноз не роблю: заряд і споживання вже могли змінитися.");
    return done();
  }
  if (fc.soc === null) {
    lines.push("", "Інвертор не передав заряд батареї, порахувати не можу.");
    return done();
  }

  lines.push(`Заряд: <b>${Math.round(fc.soc)}%</b> (резерв ${o.batteryMinSoc}% не рахую)`);
  if (fc.loadW !== null) {
    const kind = fc.samples > 1 ? "середнє за 20 хв" : "поки за одним виміром";
    lines.push(`Навантаження: <b>${formatPower(fc.loadW)}</b> (${kind})`);
  }

  if (fc.problem === "no_load") lines.push("", "Немає даних про навантаження, тому час роботи порахувати не можу.");
  else if (fc.problem === "idle_load") lines.push("", "Навантаження майже нульове, тому час роботи порахувати неможливо.");
  else if (fc.hours) lines.push(`Вистачить на: <b>~${formatDuration(fc.hours)}</b>`);
  else lines.push("", "🪫 Заряд уже на резерві, запасу немає.");

  if (fc.outage) {
    const end = clockWithDay(fc.outage.to, o, now);
    const saved = schedule?.failed ? " (збережений графік)" : "";
    const plan =
      fc.grid === "off"
        ? `за графіком увімкнуть ${end} (через ${until(fc.outage.to, now)})${saved}`
        : `відключення з ${clockWithDay(fc.outage.from, o, now)} до ${end}${saved}`;
    if (fc.enough === null) lines.push("", `${plan[0].toUpperCase()}${plan.slice(1)}`);
    else if (fc.enough) lines.push("", `✅ <b>Вистачить</b>: ${plan}`);
    else {
      lines.push("", `❌ <b>Не вистачить</b>: ${plan}`);
      if (fc.maxLoadW) lines.push(`Щоб дотягнути, зменште споживання до <b>${formatPower(fc.maxLoadW)}</b> або менше.`);
    }
  } else if (fc.note && NO_OUTAGE_NOTES[fc.note]) {
    lines.push("", NO_OUTAGE_NOTES[fc.note]!);
  }
  return done();
}

export function renderAll(
  s: Snapshot,
  o: Opts,
  now = Date.now(),
  schedule: Schedule | null = null,
  samples: LoadSample[] = [],
): string {
  const ups = m.upsLoadW(s, o.upsLoadKey);
  let load = `<b>${formatPower(s.consumptionPower)}</b>`;
  if (ups !== null) load += ` (UPS ${formatPower(ups)})`;
  const lines = [
    "📊 <b>Зведення</b>",
    "",
    `⚡ Світло: <b>${gridLabel(m.gridStatus(s, o.gridSignalKey))}</b>`,
    `🔋 Батарея: ${batterySummary(s, o, false)}`,
    `🏠 Будинок: ${load}`,
    `🔌 З мережі: ${formatPower(m.gridImportW(s))}`,
  ];
  if ((s.generationPower ?? 0) > m.IDLE_POWER_W) lines.push(`☀️ Сонце: ${formatPower(s.generationPower)}`);
  lines.push(forecastLine(makeForecast(s, o, now, schedule, samples), o, now));
  if (o.outageGroup) {
    lines.push(`🗓 ${nextOutageLine(schedule, o, now)}`);
    const off = m.gridStatus(s, o.gridSignalKey).state === "off";
    if (off && powerExpected(schedule, o.timeZone, s.updatedAt ?? now)) lines.push(OFF_SCHEDULE);
  }
  lines.push("", formatFreshness(s.updatedAt, o.timeZone, now));
  return lines.join("\n");
}

export const VIEWS = {
  battery: renderBattery,
  grid: renderGrid,
  load: renderLoad,
  all: renderAll,
  forecast: renderForecast,
} as const;
export type View = keyof typeof VIEWS;
export const isView = (v: string): v is View => v in VIEWS;

export const renderLive = (
  s: Snapshot,
  o: Opts,
  now = Date.now(),
  schedule: Schedule | null = null,
  samples: LoadSample[] = [],
) =>
  `${renderAll(s, o, now, schedule, samples)}\n\n🔴 Live: оновлюється щохвилини. Зупинити: /stop`;

// ---------------------------------------------------------- outage schedule

export const OFF_SCHEDULE = `⚠️ <b>${OFF_SCHEDULE_TITLE}</b>`;

const SOURCE_NAMES: Record<Source, string> = {
  loe: "Львівобленерго (офіційне)",
  mirror: "OE_OUTAGE_DATA (запасне, неофіційне)",
};

const hhmm = (minutes: number) => `${String(Math.floor(minutes / 60)).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;
const slotText = ([from, to]: Slot) => `з ${hhmm(from)} до ${hhmm(to)}`;
const dayMonth = (date: string) => `${date.slice(8)}.${date.slice(5, 7)}`;
const until = (ms: number, now: number) => formatDuration((ms - now) / 3_600_000);

const dayName = (date: string, o: Opts, now: number) => {
  const today = dateKey(now, o.timeZone);
  if (date === today) return "сьогодні";
  return date === addDays(today, 1) ? "завтра" : dayMonth(date);
};

/** "16:00", "завтра о 06:00" */
function clockWithDay(ms: number, o: Opts, now: number): string {
  const date = dateKey(ms, o.timeZone);
  const time = formatClock(ms, o.timeZone, ms);
  const name = dayName(date, o, now);
  return name === "сьогодні" ? time : `${name} о ${time}`;
}

/** The line for "📊 Все". */
export function nextOutageLine(schedule: Schedule | null, o: Opts, now: number): string {
  const today = dateKey(now, o.timeZone);
  if (!schedule?.days[today]) {
    const next = schedule ? upcoming(schedule, o.timeZone, now).next : null;
    if (!next) return "Наступне відключення: немає даних графіка";
  }
  const { current, next } = upcoming(schedule!, o.timeZone, now);
  const saved = schedule!.failed ? " (збережений графік)" : "";
  if (current) return `Планове відключення до ${clockWithDay(current.to, o, now)} (ще ${until(current.to, now)})${saved}`;
  if (next) return `Наступне відключення: <b>${clockWithDay(next.from, o, now)}</b> (через ${until(next.from, now)})${saved}`;
  const known = schedule!.days[addDays(today, 1)] ? "сьогодні й завтра не заплановано" : "сьогодні не заплановано";
  return `Наступне відключення: ${known}${saved}`;
}

/** Where the data is from and how fresh it is. */
function sourceLines(schedule: Schedule, dates: string[], o: Opts, now: number): string[] {
  const sources = [...new Set(dates.map((d) => schedule.days[d]?.source).filter((s): s is Source => !!s))];
  const lines: string[] = [];
  if (sources.length) lines.push(`📡 Джерело: ${sources.map((s) => SOURCE_NAMES[s]).join(", ")}`);
  if (schedule.checkedAt !== null) {
    lines.push(`🕒 Перевірено: ${formatClock(schedule.checkedAt, o.timeZone, now)} (${formatAge(minutesSince(schedule.checkedAt, now))})`);
  }
  if (schedule.failed) lines.push("⚠️ Джерела зараз недоступні, показано останній збережений графік");
  else if (schedule.checkedVia === "mirror") lines.push("⚠️ Львівобленерго не відповідає, перевірено за запасним джерелом");
  return lines;
}

export function renderSchedule(schedule: Schedule, o: Opts, now = Date.now(), offSchedule = false): string {
  const today = dateKey(now, o.timeZone);
  const dates = [today, addDays(today, 1)];
  const lines = [`🗓 <b>Графік відключень, черга ${schedule.group}</b>`];
  if (offSchedule) lines.push("", `${OFF_SCHEDULE}: світло зараз мало б бути`);

  for (const [i, date] of dates.entries()) {
    const day = schedule.days[date];
    const asOf = day?.asOf ? `, станом на ${formatClock(day.asOf, o.timeZone, now)}` : "";
    lines.push("", `<b>${i === 0 ? "Сьогодні" : "Завтра"}, ${dayMonth(date)}</b>${asOf}`);
    if (!day) lines.push(i === 0 ? "Немає даних" : "Ще не опубліковано, зазвичай з'являється ввечері");
    else if (!day.slots.length) lines.push("✅ Відключень не заплановано");
    else lines.push(...day.slots.map((s) => `• ${slotText(s)} (${formatDuration((s[1] - s[0]) / 60)})`));
  }

  const { current, next } = upcoming(schedule, o.timeZone, now);
  if (current) lines.push("", `⏳ До увімкнення: <b>${until(current.to, now)}</b> (${clockWithDay(current.to, o, now)})`);
  else if (next) lines.push("", `⏳ До відключення: <b>${until(next.from, now)}</b> (${clockWithDay(next.from, o, now)})`);

  lines.push("", ...sourceLines(schedule, dates, o, now));
  return lines.join("\n").trimEnd();
}

const slotsText = (slots: Slot[]) => (slots.length ? slots.map(slotText).join(", ") : "без відключень");

function notifySource(schedule: Schedule, date: string, o: Opts, now: number): string {
  const day = schedule.days[date];
  if (!day) return "";
  const asOf = day.asOf ? `, станом на ${formatClock(day.asOf, o.timeZone, now)}` : "";
  const saved = schedule.failed ? "\n⚠️ Джерела недоступні, це збережений графік" : "";
  return `\n📡 ${SOURCE_NAMES[day.source]}${asOf}${saved}`;
}

export const notifyBeforeOff = (s: Schedule, outage: Outage, o: Opts, now: number) =>
  `⏳ <b>Через ${until(outage.from, now)} планове відключення</b>\n` +
  `З ${clockWithDay(outage.from, o, now)} до ${clockWithDay(outage.to, o, now)}, черга ${s.group}` +
  notifySource(s, dateKey(outage.from, o.timeZone), o, now);

export const notifyBeforeOn = (s: Schedule, outage: Outage, o: Opts, now: number) =>
  `💡 <b>Через ${until(outage.to, now)} планове увімкнення</b>\n` +
  `За графіком світло має з'явитися о ${formatClock(outage.to, o.timeZone, outage.to)}, черга ${s.group}` +
  notifySource(s, dateKey(outage.to - 1, o.timeZone), o, now);

export function notifySchedule(s: Schedule, date: string, before: Slot[] | undefined, o: Opts, now: number): string {
  const name = dayName(date, o, now);
  const slots = slotsText(s.days[date].slots);
  const text = before
    ? `🔄 <b>Графік на ${name} змінився</b>, черга ${s.group}\nБуло: ${slotsText(before)}\nСтало: <b>${slots}</b>`
    : `🗓 <b>Графік на ${name}, ${dayMonth(date)}</b>, черга ${s.group}\n${slots[0].toUpperCase()}${slots.slice(1)}`;
  return text + notifySource(s, date, o, now);
}

export const notifyOffSchedule = (since: number | null, o: Opts, now: number) =>
  `${OFF_SCHEDULE}\nЗа графіком світло має бути, але мережі немає` +
  (since !== null ? ` з ${formatClock(since, o.timeZone, now)}` : "");

// ------------------------------------------------------------ notifications

export const notifyGridOff = (s: Snapshot, o: Opts, at: number, now: number, offSchedule = false, forecast = "") =>
  `🔴 <b>Світло зникло</b> о ${formatClock(at, o.timeZone, now)}\n${offSchedule ? `${OFF_SCHEDULE}\n` : ""}` +
  `🔋 Батарея: ${batterySummary(s, o, !forecast)}${forecast ? `\n${forecast}` : ""}`;

export function notifyGridOn(s: Snapshot, o: Opts, at: number, offSince: number | null, now: number): string {
  let text = `🟢 <b>Світло з'явилося</b> о ${formatClock(at, o.timeZone, now)}`;
  if (offSince !== null && at > offSince) text += `\nНе було: ${formatDuration((at - offSince) / 3_600_000)}`;
  return `${text}\n🔋 Батарея: ${batterySummary(s, o)}`;
}

export const notifyLowBattery = (s: Snapshot, o: Opts, threshold: number) =>
  `🪫 <b>Батарея нижче ${threshold}%</b>\n🔋 ${batterySummary(s, o)}`;

export function notifyHighLoad(watts: number, s: Snapshot, o: Opts, threshold: number): string {
  const lines = [`⚠️ <b>Велике навантаження без світла: ${formatPower(watts)}</b>`];
  if (s.batterySoc !== null) {
    const lasts = runtime(s.batterySoc, watts, o);
    lines.push(
      lasts.startsWith("~")
        ? `За такого споживання батареї вистачить на ${lasts} (до ${o.batteryMinSoc}%).`
        : "Заряд уже на резерві.",
    );
  }
  lines.push("Перевірте бойлер, чайник, обігрівач.");
  lines.push(`Поріг: ${formatPower(threshold)}, змінити: <code>/load 2500</code>`);
  return lines.join("\n");
}

export const notifyForecastShort = (fc: Forecast, o: Opts, now: number) =>
  `❗ <b>Заряду перестало вистачати до світла</b>\n${forecastLine(fc, o, now)}`;

export const notifyStale = (lastUpdate: number, o: Opts, now: number) =>
  `⚠️ <b>Немає даних від інвертора</b> вже ${minutesSince(lastUpdate, now)} хв ` +
  `(останні о ${formatClock(lastUpdate, o.timeZone, now)}).\n` +
  "Можливо, зник інтернет або живлення роутера чи логера.";

export const notifyCloudDown = (since: number, now: number) =>
  `⚠️ <b>Deye Cloud недоступний</b> вже ${minutesSince(since, now)} хв. Свіжих даних немає.`;

export const notifyDataBack = (s: Snapshot, o: Opts) =>
  `✅ <b>Дані від інвертора знову надходять</b>\n🔋 Батарея: ${batterySummary(s, o)}`;

export function renderError(err: unknown): string {
  if (err instanceof DeyeAuthError) {
    return "🔑 Не вдалося увійти в Deye Cloud.\nПеревірте DEYE_APP_ID, DEYE_APP_SECRET, email і пароль.";
  }
  if (err instanceof DeyeUnavailableError) return "📡 Deye Cloud зараз недоступний. Спробуйте трохи пізніше.";
  if (err instanceof DeyeApiError) return "⚠️ Deye Cloud повернув помилку. Спробуйте трохи пізніше.";
  if (err instanceof DeyeError) return "⚠️ Не вдалося отримати дані з Deye Cloud.";
  return "⚠️ Сталася неочікувана помилка.";
}
