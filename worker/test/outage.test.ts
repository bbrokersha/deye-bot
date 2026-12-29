import { describe, expect, it } from "vitest";
import broken from "../../tests/fixtures/outage/loe_broken_zero_length.json";
import quiet from "../../tests/fixtures/outage/loe_today_no_outage.json";
import today from "../../tests/fixtures/outage/loe_today_outages.json";
import emptyTomorrow from "../../tests/fixtures/outage/loe_tomorrow_empty.json";
import tomorrow from "../../tests/fixtures/outage/loe_tomorrow_outages.json";
import mirror from "../../tests/fixtures/outage/mirror_today.json";
import { loadConfig, type Env } from "../src/config";
import * as f from "../src/format";
import { handleUpdate } from "../src/handlers";
import { evaluate, evaluateSchedule, runSchedule } from "../src/monitor";
import * as o from "../src/outage";
import { StateStore } from "../src/state";
import { CHAT, config, fakeFetch, json, makeApp, MemoryKV, snapshot } from "./helpers";

const TZ = "Europe/Kyiv";
const cfg = config({ outageGroup: "3.1" });
const at = (date: string, time: string) => {
  const [h, m] = time.split(":").map(Number);
  return o.toEpoch(date, h * 60 + m, TZ);
};
const D16 = "2026-12-16";
const D17 = "2026-12-17";
const H = 60;

const day = (slots: o.Slot[], asOf = at(D16, "10:00"), source: o.Source = "loe"): o.DaySchedule => ({ slots, asOf, source });
const schedule = (days: o.Days, extra: Partial<o.Schedule> = {}): o.Schedule => ({
  group: "3.1", days, attemptedAt: 0, checkedAt: at(D16, "12:00"), checkedVia: "loe", failed: false, ...extra,
});

describe("parsers on saved responses", () => {
  it("reads Lvivoblenergo today, tomorrow and a day without outages", () => {
    expect(o.parseLoe(today, "3.1", TZ)).toEqual([D16, day([[6 * H, 9.5 * H], [16.5 * H, 19.5 * H]], at(D16, "21:43"))]);
    expect(o.parseLoe(tomorrow, "3.1", TZ)).toEqual([D17, day([[14 * H, 18.5 * H]], at(D16, "21:11"))]);
    expect(o.parseLoe(tomorrow, "1.2", TZ)![1].slots.at(-1)).toEqual([21 * H, 24 * H]);
    expect(o.parseLoe(quiet, "3.1", TZ)![1].slots).toEqual([]);
    expect(o.parseLoe(emptyTomorrow, "3.1", TZ)).toBeNull();
  });

  it("rejects broken and unknown formats instead of guessing", () => {
    const edit = (from: string, to: string) => ({ rawHtml: today.rawHtml.replace(from, to) });
    for (const bad of [
      broken, // the operator really published "з 00:00 до 00:00"
      {}, null, [],
      { rawHtml: "<p>Сайт на технічному обслуговуванні</p>" },
      edit("Група 3.1.", "Черга 3.1."),
      edit("Група 3.1. Електроенергії немає", "Група 3.1. Можливі відключення"),
      edit("з 06:00 до 09:30, з 16:30", "з 06:00 до 25:30, з 16:30"),
      edit("з 06:00 до 09:30, з 16:30", "з 09:30 до 06:00, з 16:30"),
    ]) {
      expect(() => o.parseLoe(bad, "3.1", TZ)).toThrow(o.ScheduleFormatError);
    }
  });

  it("reads the mirror; it agrees with the official answer for every group", () => {
    for (const main of [1, 2, 3, 4, 5, 6]) {
      for (const sub of [1, 2]) {
        const [date, official] = o.parseLoe(quiet, `${main}.${sub}`, TZ)!;
        const copy = o.parseMirror(mirror, `${main}.${sub}`, TZ)[date];
        expect(copy).toEqual({ ...official, source: "mirror" });
      }
    }
  });

  it("reads half hours in the mirror and rejects unknown codes", () => {
    const hours = Object.fromEntries(Array.from({ length: 24 }, (_, i) => [String(i + 1), "yes"]));
    const wrap = (h: object) => ({ fact: { update: "16.12.2026 10:00", data: { [String(at(D16, "00:00") / 1000)]: { "GPV3.1": { ...hours, ...h } } } } });
    expect(o.parseMirror(wrap({ 7: "second", 8: "no", 9: "first" }), "3.1", TZ)[D16].slots).toEqual([[6.5 * H, 8.5 * H]]);
    expect(() => o.parseMirror(wrap({ 7: "maybe" }), "3.1", TZ)).toThrow(o.ScheduleFormatError);
    expect(() => o.parseMirror({ fact: {} }, "3.1", TZ)).toThrow(o.ScheduleFormatError);
  });
});

describe("time", () => {
  it("handles DST changes", () => {
    expect(new Date(o.toEpoch("2026-12-18", 16 * H, TZ)).toISOString()).toBe("2026-12-18T14:00:00.000Z");
    expect(new Date(o.toEpoch("2027-03-28", 5 * H, TZ)).toISOString()).toBe("2027-03-28T02:00:00.000Z");
    expect(o.toEpoch("2026-10-25", 24 * H, TZ) - o.toEpoch("2026-10-25", 0, TZ)).toBe(25 * 3_600_000);
  });

  it("joins an outage that crosses midnight", () => {
    const days = { [D16]: day([[22 * H, 24 * H]]), [D17]: day([[0, 90]]) };
    expect(o.timeline(days, TZ)).toEqual([{ from: at(D16, "22:00"), to: at(D17, "01:30") }]);
  });
});

describe("sources", () => {
  const LOE_T = "/api/menu_items/238";
  const LOE_N = "/api/menu_items/256";
  const MIRROR = new URL(o.MIRROR_URL).pathname;
  const down = () => new Response("", { status: 503 });
  const client = (routes: Parameters<typeof fakeFetch>[0]) => new o.ScheduleClient("3.1", TZ, fakeFetch(routes).fetch);

  it("uses the official source first", async () => {
    const loaded = await client({ [LOE_T]: () => json(today), [LOE_N]: () => json(tomorrow) }).load(at(D16, "22:00"));
    expect(loaded?.source).toBe("loe");
    expect(Object.keys(loaded!.days)).toEqual([D16, D17]);
  });

  it("falls back to the mirror on an HTTP error or a changed format", async () => {
    for (const bad of [down, () => json({ rawHtml: "<p>new layout</p>" }), () => new Response("<html>")]) {
      const loaded = await client({ [LOE_T]: bad, [LOE_N]: () => json(emptyTomorrow), [MIRROR]: () => json(mirror) }).load(at("2026-12-18", "18:00"));
      expect(loaded?.source).toBe("mirror");
    }
  });

  it("does not trust a mirror without today, or an old official schedule", async () => {
    const loaded = await client({ [LOE_T]: () => json(today), [LOE_N]: () => json(emptyTomorrow), [MIRROR]: () => json(mirror) }).load(at("2026-12-25", "18:00"));
    expect(loaded).toBeNull();
  });

  it("keeps today when only tomorrow is broken", async () => {
    const loaded = await client({ [LOE_T]: () => json(today), [LOE_N]: down }).load(at(D16, "22:00"));
    expect(Object.keys(loaded!.days)).toEqual([D16]);
  });

  it("shows the saved schedule when every source is down, and refreshes every 10 minutes", async () => {
    let answer: o.Loaded | null = { source: "loe", days: { [D16]: day([[960, 1080]]) } };
    let calls = 0;
    const stub = { load: async () => (calls++, answer) };
    const start = at(D16, "12:00");
    const first = await o.refreshSchedule(null, stub, "3.1", TZ, start);
    expect(await o.refreshSchedule(first, stub, "3.1", TZ, start + 5 * 60_000)).toBe(first);
    expect(calls).toBe(1);

    answer = null;
    const saved = await o.refreshSchedule(first, stub, "3.1", TZ, start + 60 * 60_000);
    expect(saved).toMatchObject({ failed: true, checkedAt: start, days: first.days });
    const text = f.renderSchedule(saved, cfg, start + 60 * 60_000);
    expect(text).toContain("з 16:00 до 18:00");
    expect(text).toContain("Перевірено: 12:00 (1 год тому)");
    expect(text).toContain("останній збережений графік");
  });

  it("the mirror replaces a saved day only with a newer version", () => {
    const saved = { [D16]: day([[960, 1080]], at(D16, "15:00")) };
    const older = { [D16]: day([], at(D16, "10:00"), "mirror") };
    const newer = { [D16]: day([], at(D16, "17:00"), "mirror") };
    expect(o.mergeDays(saved, older, D16)).toEqual(saved);
    expect(o.mergeDays(saved, newer, D16)).toEqual(newer);
    expect(o.mergeDays(newer, saved, D16)).toEqual(saved); // the official source always wins
    expect(o.mergeDays({ "2026-12-14": day([]), ...saved }, {}, D16)).toEqual(saved); // old days are dropped
  });
});

describe("screens", () => {
  const s = schedule({ [D16]: day([[360, 570], [990, 1170]], at(D16, "09:43")), [D17]: day([]) });

  it("shows both days, the countdown, the source and the update time", () => {
    const text = f.renderSchedule(s, cfg, at(D16, "14:30"));
    expect(text).toContain("<b>Сьогодні, 16.12</b>, станом на 09:43\n• з 06:00 до 09:30 (3 год 30 хв)\n• з 16:30 до 19:30 (3 год)");
    expect(text).toContain("<b>Завтра, 17.12</b>");
    expect(text).toContain("✅ Відключень не заплановано");
    expect(text).toContain("До відключення: <b>2 год</b> (16:30)");
    expect(text).toContain("📡 Джерело: Львівобленерго (офіційне)");
    expect(f.renderSchedule(s, cfg, at(D16, "17:30"))).toContain("До увімкнення: <b>2 год</b> (19:30)");
    expect(f.renderSchedule({ ...s, checkedVia: "mirror" }, cfg, at(D16, "14:30"))).toContain("Львівобленерго не відповідає");
  });

  it("says when data is missing", () => {
    const text = f.renderSchedule(schedule({}), cfg, at(D16, "14:30"));
    expect(text).toContain("Немає даних");
    expect(text).toContain("Ще не опубліковано");
  });

  it("adds the next outage to the summary", () => {
    const all = (time: string, sched: o.Schedule | null = s) => f.renderAll(snapshot(), cfg, at(D16, time), sched);
    expect(all("14:30")).toContain("🗓 Наступне відключення: <b>16:30</b> (через 2 год)");
    expect(all("17:30")).toContain("🗓 Планове відключення до 19:30 (ще 2 год)");
    expect(all("20:00")).toContain("Наступне відключення: сьогодні й завтра не заплановано");
    expect(all("20:00", schedule({ [D16]: day([]), [D17]: day([[360, 480]]) }))).toContain("<b>завтра о 06:00</b>");
    expect(all("14:30", null)).toContain("немає даних графіка");
    expect(f.renderAll(snapshot(), config(), at(D16, "14:30"), s)).not.toContain("🗓"); // no group in the settings
  });

  it("opens from the menu without asking Deye", async () => {
    const { app, telegram, deye, clock } = makeApp({ cfg, outages: { load: async () => ({ source: "loe", days: s.days }) } });
    clock.now = at(D16, "14:30");
    await handleUpdate(app, { update_id: 1, message: { message_id: 1, chat: { id: CHAT }, text: "/start" } });
    expect(telegram.of("sendMessage")[0].reply_markup.inline_keyboard.at(-1)?.at(-1)).toEqual({ text: "🗓 Графік", callback_data: "nav:schedule" });
    await handleUpdate(app, { update_id: 2, message: { message_id: 1, chat: { id: CHAT }, text: "/schedule" } });
    expect(telegram.of("sendMessage")[1].text).toContain("черга 3.1");
    expect(deye.calls).toBe(0);
  });
});

describe("schedule notifications", () => {
  /** Every check is a separate cron invocation: load state, evaluate, save. */
  function harness() {
    const kv = new MemoryKV();
    const { app } = makeApp({ cfg });
    return async (time: string, days: o.Days, date = D16) => {
      const store = new StateStore(kv);
      app.state = await store.load();
      app.state.schedule = schedule(days);
      const out = evaluateSchedule(app, at(date, time));
      await store.save(app.state);
      return out;
    };
  }

  it("reminds before the outage and before the power is back, once", async () => {
    const check = harness();
    const days = { [D16]: day([[960, 1080]]) };
    expect(await check("15:00", days)).toEqual([]); // first run: nothing to announce
    expect(await check("15:29", days)).toEqual([]);
    const off = await check("15:30", days);
    expect(off).toHaveLength(1);
    expect(off[0]).toContain("Через 30 хв планове відключення");
    expect(off[0]).toContain("З 16:00 до 18:00");
    expect(off[0]).toContain("Львівобленерго");
    expect(await check("15:31", days)).toEqual([]);
    expect(await check("17:29", days)).toEqual([]);
    const on = await check("17:30", days);
    expect(on).toHaveLength(1);
    expect(on[0]).toContain("Через 30 хв планове увімкнення");
    expect(await check("17:31", days)).toEqual([]);
    expect(await check("18:00", days)).toEqual([]);
  });

  it("reports a change only when the hours of the group change", async () => {
    const check = harness();
    await check("09:00", { [D16]: day([[960, 1080]]) });
    expect(await check("10:00", { [D16]: day([[960, 1080]], at(D16, "09:50")) })).toEqual([]); // reissued, same hours
    const changed = await check("13:00", { [D16]: day([[960, 1170]]) });
    expect(changed).toHaveLength(1);
    expect(changed[0]).toContain("Графік на сьогодні змінився");
    expect(changed[0]).toContain("Було: з 16:00 до 18:00\nСтало: <b>з 16:00 до 19:30</b>");
    const cancelled = await check("14:00", { [D16]: day([]) });
    expect(cancelled[0]).toContain("Стало: <b>без відключень</b>");
    expect(await check("14:01", { [D16]: day([]) })).toEqual([]);
  });

  it("ignores edits of hours that have passed", async () => {
    const check = harness();
    await check("09:00", { [D16]: day([[360, 480], [960, 1080]]) });
    expect(await check("10:00", { [D16]: day([[360, 450], [960, 1080]]) })).toEqual([]);
  });

  it("announces tomorrow once and stays silent at midnight", async () => {
    const check = harness();
    const evening = { [D16]: day([]), [D17]: day([[840, 1110]]) };
    await check("20:00", { [D16]: day([]) });
    const fresh = await check("21:15", evening);
    expect(fresh).toHaveLength(1);
    expect(fresh[0]).toContain("Графік на завтра, 17.12");
    expect(fresh[0]).toContain("З 14:00 до 18:30");
    expect(await check("21:25", evening)).toEqual([]);
    expect(await check("00:05", evening, D17)).toEqual([]);
  });

  it("works through cron: loads, notifies, saves nothing twice", async () => {
    const { app, telegram, clock } = makeApp({ cfg, outages: { load: async () => ({ source: "loe", days: { [D16]: day([[960, 1080]]) } }) } });
    clock.now = at(D16, "15:20");
    await runSchedule(app);
    clock.now = at(D16, "15:30");
    await runSchedule(app);
    await runSchedule(app);
    expect(telegram.of("sendMessage")).toHaveLength(1);
  });
});

describe("check against the inverter", () => {
  const grid = (on: boolean, time: string, date = D16) => snapshot({ GridFrequency: [on ? "50" : "0", "Hz"] }, { updatedAt: at(date, time) });
  function setup(days: o.Days = { [D16]: day([[960, 1080]]) }) {
    const { app } = makeApp({ cfg });
    app.state.schedule = schedule(days);
    return { app, see: (on: boolean, time: string) => evaluate(app, grid(on, time), at(D16, time) + 2 * 60_000) };
  }

  it("marks an unplanned outage once", () => {
    const { see } = setup();
    see(true, "11:00");
    const off = see(false, "12:00");
    expect(off).toHaveLength(1);
    expect(off[0]).toContain("Світло зникло");
    expect(off[0]).toContain("Відключення не за графіком");
    expect(see(false, "12:10")).toEqual([]);
    see(true, "12:30");
    expect(see(false, "13:00")[0]).toContain("не за графіком");
  });

  it("stays calm during a planned outage, warns when it drags on", () => {
    const { see, app } = setup();
    see(true, "15:00");
    expect(see(false, "15:55")[0]).not.toContain("не за графіком"); // a little early is fine
    expect(see(false, "18:08")).toEqual([]);
    const late = see(false, "18:15");
    expect(late).toHaveLength(1);
    expect(late[0]).toContain("Відключення не за графіком");
    expect(late[0]).toContain("немає з 15:55");
    expect(see(false, "18:20")).toEqual([]);
    expect(f.renderSchedule(app.state.schedule!, cfg, at(D16, "18:20"), app.state.offSchedule)).toContain("не за графіком");
  });

  it("says nothing without a schedule or with old inverter data", () => {
    const { see } = setup({});
    see(true, "11:00");
    expect(see(false, "12:00")[0]).not.toContain("не за графіком");
    const { app } = setup();
    evaluate(app, grid(true, "11:00"), at(D16, "11:01"));
    expect(evaluate(app, grid(false, "12:00"), at(D16, "13:00")).join()).not.toContain("не за графіком");
  });
});

it("validates OUTAGE_GROUP", () => {
  const env = { TELEGRAM_BOT_TOKEN: "t", ALLOWED_CHAT_IDS: "1", DEYE_APP_ID: "a", DEYE_APP_SECRET: "s", DEYE_EMAIL: "e", DEYE_PASSWORD: "p" } as Env;
  expect(loadConfig(env).outageGroup).toBeUndefined();
  expect(loadConfig({ ...env, OUTAGE_GROUP: "3.1" })).toMatchObject({ outageGroup: "3.1", outageNotifyBeforeMin: 30 });
  expect(() => loadConfig({ ...env, OUTAGE_GROUP: "7.1" })).toThrow(/OUTAGE_GROUP/);
});
