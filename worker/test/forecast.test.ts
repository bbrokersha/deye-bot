import { describe, expect, it } from "vitest";
import { addSample, checkHighLoad, makeForecast } from "../src/forecast";
import * as f from "../src/format";
import { handleUpdate } from "../src/handlers";
import { evaluate } from "../src/monitor";
import type { Schedule, Slot } from "../src/outage";
import { StateStore } from "../src/state";
import { CHAT, config, makeApp, MemoryKV, NOW, snapshot } from "./helpers";

const ON = { GridFrequency: ["50", "Hz"] as [string, string] };
const OFF = { GridFrequency: ["0", "Hz"] as [string, string] };
const CFG = config({ outageGroup: "3.1" });
const TODAY = "2026-12-07"; // NOW is 14:00 in Kyiv
const MIN = 60_000;

const schedule = (days: Record<string, Slot[]>): Schedule => ({
  group: "3.1",
  days: Object.fromEntries(Object.entries(days).map(([date, slots]) => [date, { slots, asOf: null, source: "loe" as const }])),
  attemptedAt: NOW,
  checkedAt: NOW,
  checkedVia: "loe",
  failed: false,
});
const AFTERNOON = schedule({ [TODAY]: [[13 * 60, 18 * 60]] }); // 4 hours left

const off = (load: number, soc = 100, updatedAt = NOW - 3 * MIN) =>
  snapshot(OFF, { consumptionPower: load, batterySoc: soc, updatedAt });
const make = (s: ReturnType<typeof snapshot>, sched = AFTERNOON, now = NOW) => makeForecast(s, CFG, now, sched, []);

describe("forecast", () => {
  it("says whether the battery lasts and how much to cut", () => {
    expect(make(off(500))).toMatchObject({ enough: true, neededHours: 4, maxLoadW: null });
    expect(make(off(1500))).toMatchObject({ enough: false, maxLoadW: 920 });
    expect(f.renderForecast(off(1500), CFG, NOW, AFTERNOON)).toContain("920 Вт");
    expect(f.renderForecast(off(500), CFG, NOW, AFTERNOON)).toContain("увімкнуть 18:00");
  });

  it("averages 20 minutes and counts the same data once", () => {
    const at = NOW - 3 * MIN;
    const history = addSample([[at - 25 * MIN, 9000], [at - 9 * MIN, 200], [at, 5000]], at, 400);
    expect(history).toEqual([[at - 9 * MIN, 200], [at, 400]]);
  });

  it("handles zero load, missing data, stale data and the reserve", () => {
    expect(make(off(0))).toMatchObject({ problem: "idle_load", hours: null, enough: null });
    expect(make(snapshot(OFF)).problem).toBe("no_load");
    expect(make(off(500, 100, NOW - 16 * MIN)).problem).toBe("stale");
    expect(make(off(500, 12))).toMatchObject({ hours: 0, enough: false, maxLoadW: null });
  });

  it("handles midnight, the next outage and unplanned outages", () => {
    const night = Date.UTC(2026, 11, 7, 21, 0); // 23:00 in Kyiv
    const overnight = schedule({ [TODAY]: [[22 * 60, 24 * 60]], "2026-12-08": [[0, 90]] });
    expect(make(off(500, 100, night), overnight, night).neededHours).toBeCloseTo(2.5);

    const evening = schedule({ [TODAY]: [[16 * 60, 20 * 60]] });
    const on = snapshot(ON, { consumptionPower: 1000, batterySoc: 100 });
    expect(make(on, evening)).toMatchObject({ neededHours: 4, enough: false });

    expect(make(off(500), evening)).toMatchObject({ outage: null, note: "off_schedule" });
    expect(f.renderForecast(off(500), CFG, NOW, evening)).not.toContain("увімкнуть 1");
  });

  it("applies the high-load cooldown", () => {
    expect(checkHighLoad(2500, 2000, true, null, NOW)).toEqual({ alert: true, armed: false });
    expect(checkHighLoad(2500, 2000, false, NOW, NOW + 21 * MIN)).toEqual({ alert: false, armed: false });
    expect(checkHighLoad(2500, 2000, true, NOW, NOW + 5 * MIN)).toEqual({ alert: false, armed: true });
    expect(checkHighLoad(2500, 2000, true, NOW, NOW + 21 * MIN)).toEqual({ alert: true, armed: false });
  });
});

describe("notifications and /load", () => {
  it("warns about high load and reports once that the battery no longer lasts, across invocations", async () => {
    const kv = new MemoryKV();
    const { app } = makeApp({ cfg: CFG });
    const step = async (minute: number, grid: typeof ON, load: number) => {
      const store = new StateStore(kv);
      app.state = await store.load();
      app.state.schedule = AFTERNOON;
      const now = NOW + minute * MIN;
      const out = evaluate(app, snapshot(grid, { consumptionPower: load, batterySoc: 100, updatedAt: now }), now);
      await store.save(app.state);
      return out.join("\n");
    };

    expect(await step(0, ON, 500)).toBe("");
    expect(await step(3, OFF, 500)).toContain("Чи вистачить до світла: <b>✅");
    const bad = await step(30, OFF, 2400);
    expect(bad).toContain("Велике навантаження");
    expect(bad).toContain("перестало вистачати");
    expect(await step(55, OFF, 2400)).toBe("");
    await step(58, OFF, 300);
    const again = await step(61, OFF, 2400);
    expect(again).toContain("Велике навантаження");
    expect(again).not.toContain("перестало вистачати");
  });

  it("/load shows the view and /load 2500 sets the threshold", async () => {
    const { app, telegram } = makeApp();
    for (const text of ["/load", "/load 2500", "/load abc"]) {
      await handleUpdate(app, { update_id: 1, message: { message_id: 7, chat: { id: CHAT }, text } });
    }
    const [view, saved, wrong] = telegram.of("sendMessage").map((b) => b.text);
    expect(view).toContain("Споживання будинку");
    expect(saved).toContain("2,50 кВт");
    expect(wrong).toContain("від 100 до 20000");
    expect(app.state.highLoadW).toBe(2500);
  });
});
