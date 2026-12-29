import { describe, expect, it } from "vitest";
import * as f from "../src/format";
import * as m from "../src/metrics";
import { config, NOW, snapshot } from "./helpers";

const cfg = config();
const realStation = () =>
  snapshot(
    { GridFrequency: ["49.96", "Hz"], UPSLoadPower: ["945", "W"], GridRelayStatus: ["Pull-in", null] },
    { batterySoc: 100, batteryPower: -25, consumptionPower: 945, wirePower: 1006 },
  );

describe("metrics", () => {
  it("reads a real station: wirePower as import, grid frequency, UPS load, charging sign", () => {
    const s = realStation();
    expect(m.gridImportW(s)).toBe(1006);
    expect(m.gridStatus(s).state).toBe("on");
    expect(m.upsLoadW(s)).toBe(945);
    expect(m.batteryFlow(s)).toEqual({ state: "charging", powerW: 25 });
    expect(m.gridImportW(snapshot({}, { wirePower: -300 }))).toBe(0);
  });

  it("detects an outage and the unknown case", () => {
    expect(m.gridStatus(snapshot({ GridFrequency: ["0", "Hz"] })).state).toBe("off");
    expect(m.gridStatus(snapshot({}, { purchasePower: 0 })).state).toBe("unknown");
  });

  it("estimates runtime", () => {
    expect(m.hoursUntilEmpty(50, 5.12, 512)).toBe(5);
    expect(m.hoursUntilFull(50, 5.12, 1280)).toBe(2);
  });
});

describe("format", () => {
  it("formats numbers the Ukrainian way", () => {
    expect(f.formatPower(420)).toBe("420 Вт");
    expect(f.formatPower(1250)).toBe("1,25 кВт");
    expect(f.formatDuration(9.5)).toBe("9 год 30 хв");
    expect(f.formatDuration(100)).toBe("понад 2 доби");
    expect(f.batteryBar(76)).toBe("▰▰▰▰▰▰▰▰▱▱");
  });

  it("shows cloud time in Kyiv and flags stale data", () => {
    expect(f.formatFreshness(NOW - 3 * 60_000, "Europe/Kyiv", NOW)).toBe("🕒 Дані з хмари: 13:57 (3 хв тому)");
    expect(f.formatFreshness(NOW - 40 * 60_000, "Europe/Kyiv", NOW)).toContain("застаріли");
    expect(f.formatClock(NOW - 24 * 3600_000, "Europe/Kyiv", NOW)).toBe("06.12 14:00");
  });

  it("renders all screens for a real station", () => {
    const s = realStation();
    expect(f.renderBattery(s, cfg, NOW)).toContain("заряджається, <b>25 Вт</b>");
    expect(f.renderGrid(s, cfg, NOW)).toContain("Частота мережі: 49,96 Гц");
    expect(f.renderGrid(s, cfg, NOW)).toContain("Беремо з мережі: <b>1,01 кВт</b>");
    expect(f.renderLoad(s, cfg, NOW)).toContain("З них UPS/backup-вихід: 945 Вт");
    expect(f.renderAll(s, cfg, NOW)).toContain("🏠 Будинок: <b>945 Вт</b> (UPS 945 Вт)");
  });

  it("estimates runtime while discharging", () => {
    const text = f.renderBattery(snapshot({}, { dischargePower: 512, chargePower: 0 }), cfg, NOW);
    expect(text).toContain("розряджається, <b>512 Вт</b>");
    expect(text).toContain("~2 год 42 хв"); // above the 20% reserve, 90% of it, at 512 W
  });
});
