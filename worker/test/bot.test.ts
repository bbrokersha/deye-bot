import { describe, expect, it } from "vitest";
import { loadConfig, type Env } from "../src/config";
import { DeyeUnavailableError } from "../src/deye";
import { handleUpdate, type Update } from "../src/handlers";
import worker, { webhookSecret } from "../src/index";
import { evaluate, startLive, stopLive, tickLive } from "../src/monitor";
import { emptyState, StateStore } from "../src/state";
import { CHAT, FakeD1, makeApp, MemoryKV, NOW, snapshot } from "./helpers";

const ON = { GridFrequency: ["50", "Hz"] as [string, string] };
const OFF = { GridFrequency: ["0", "Hz"] as [string, string] };

describe("notifications", () => {
  it("grid outage and return are sent once, also across invocations", async () => {
    const kv = new MemoryKV();
    const { app } = makeApp();
    let now = NOW;

    // Each check is a separate cron invocation: load state, evaluate, save.
    const check = async (s: ReturnType<typeof snapshot> | null) => {
      const store = new StateStore(kv);
      app.state = await store.load();
      const out = evaluate(app, s, now);
      await store.save(app.state);
      return out;
    };

    expect(await check(snapshot(ON))).toEqual([]); // first reading: no alert
    const off = await check(snapshot(OFF, { updatedAt: now - 60_000 }));
    expect(off).toHaveLength(1);
    expect(off[0]).toContain("Світло зникло");
    expect(await check(snapshot(OFF))).toEqual([]);

    now += 2 * 3600_000;
    const back = await check(snapshot(ON, { updatedAt: now }));
    expect(back[0]).toContain("Світло з'явилося");
    expect(back[0]).toContain("Не було: 2 год 1 хв");
  });

  it("low battery with hysteresis and /threshold override", () => {
    const { app } = makeApp();
    expect(evaluate(app, snapshot({}, { batterySoc: 31 }), NOW)).toEqual([]);
    expect(evaluate(app, snapshot({}, { batterySoc: 29 }), NOW)[0]).toContain("нижче 30%");
    expect(evaluate(app, snapshot({}, { batterySoc: 28 }), NOW)).toEqual([]);
    expect(evaluate(app, snapshot({}, { batterySoc: 33 }), NOW)).toEqual([]);
    expect(evaluate(app, snapshot({}, { batterySoc: 29 }), NOW)).toEqual([]); // not re-armed yet
    evaluate(app, snapshot({}, { batterySoc: 36 }), NOW); // re-armed
    expect(evaluate(app, snapshot({}, { batterySoc: 29 }), NOW)).toHaveLength(1);

    app.state = { ...emptyState(), threshold: 20 };
    expect(evaluate(app, snapshot({}, { batterySoc: 25 }), NOW)).toEqual([]);
  });

  it("stale inverter data, cloud outage and recovery", () => {
    const { app } = makeApp();
    const stale = evaluate(app, snapshot({}, { updatedAt: NOW - 20 * 60_000 }), NOW);
    expect(stale[0]).toContain("Немає даних від інвертора");
    expect(evaluate(app, null, NOW)).toEqual([]); // already notified
    expect(evaluate(app, snapshot(), NOW)[0]).toContain("знову надходять");

    expect(evaluate(app, null, NOW)).toEqual([]);
    expect(evaluate(app, null, NOW + 16 * 60_000)[0]).toContain("Deye Cloud недоступний");
  });

  it("does not write to storage when nothing changed", async () => {
    const kv = new MemoryKV();
    const store = new StateStore(kv);
    const state = await store.load();
    await store.save(state);
    expect(kv.writes).toBe(0);
    state.live["1"] = { messageId: 5, startedAt: NOW };
    await store.save(state);
    expect(kv.writes).toBe(1); // only the changed section
  });
});

describe("/live", () => {
  it("starts, updates once a minute without 'not modified' errors, and stops", async () => {
    const { app, telegram, deye } = makeApp();
    deye.next = snapshot({}, { batterySoc: 77 });
    await startLive(app, CHAT);
    expect(telegram.of("sendMessage")[0].text).toContain("77%");

    await tickLive(app); // same text -> "not modified" is ignored
    deye.next = snapshot({}, { batterySoc: 76 });
    await tickLive(app);
    expect(telegram.of("editMessageText").at(-1).text).toContain("76%");

    expect(await stopLive(app, CHAT)).toBe(true);
    expect(telegram.of("editMessageText").at(-1).text).toContain("Live зупинено");
    expect(app.state.live).toEqual({});
  });

  it("switches itself off after LIVE_MAX_MINUTES and drops deleted messages", async () => {
    const { app, telegram, clock } = makeApp();
    await startLive(app, CHAT);
    clock.now += 3 * 3600_000;
    await tickLive(app);
    expect(app.state.live).toEqual({});
    expect(telegram.of("editMessageText").at(-1).text).toContain("вимкнено автоматично");

    app.state.live[String(CHAT)] = { messageId: 999, startedAt: clock.now };
    await tickLive(app);
    expect(app.state.live).toEqual({});
  });

  it("shows an error instead of failing when Deye is down", async () => {
    const { app, telegram, deye } = makeApp();
    deye.next = new DeyeUnavailableError("down");
    await startLive(app, CHAT);
    expect(telegram.of("sendMessage")[0].text).toContain("недоступний");
  });
});

const message = (chatId: number, text: string): Update => ({
  update_id: 1,
  message: { message_id: 7, chat: { id: chatId }, text },
});
const button = (chatId: number, data: string): Update => ({
  update_id: 2,
  callback_query: { id: "q1", from: { id: chatId }, message: { message_id: 7, chat: { id: chatId } }, data },
});

describe("handlers", () => {
  it("ignores chats outside the whitelist", async () => {
    const { app, telegram } = makeApp();
    await handleUpdate(app, message(999, "/start"));
    await handleUpdate(app, button(999, "nav:battery"));
    expect(telegram.calls).toEqual([]);
  });

  it("/start shows only the panel button, commands answer without buttons", async () => {
    const { app, telegram } = makeApp();
    app.appUrl = "https://w.test/app";
    await handleUpdate(app, message(CHAT, "/start"));
    expect(telegram.of("sendMessage")[0].reply_markup).toEqual({
      inline_keyboard: [[{ text: "📱 Панель", web_app: { url: "https://w.test/app" } }]],
    });
    await handleUpdate(app, message(CHAT, "/grid@deye_bot"));
    await handleUpdate(app, message(CHAT, "/live"));
    for (const sent of telegram.of("sendMessage").slice(1)) expect(sent.reply_markup).toBeUndefined();
    expect(telegram.of("sendMessage")[1].text).toContain("Мережа");
  });

  it("a button of an old message turns it into the panel message", async () => {
    const { app, telegram } = makeApp();
    app.appUrl = "https://w.test/app";
    telegram.messages.set(`${CHAT}:7`, "old");
    await handleUpdate(app, button(CHAT, "nav:battery"));
    await handleUpdate(app, button(CHAT, "nav:battery")); // the same text: no error
    const edited = telegram.of("editMessageText")[0];
    expect(edited.text).toContain("Панель");
    expect(edited.reply_markup.inline_keyboard.flat()).toHaveLength(1);
    expect(telegram.of("answerCallbackQuery")).toHaveLength(2);
  });

  it("/threshold shows, validates and saves", async () => {
    const { app, telegram } = makeApp();
    await handleUpdate(app, message(CHAT, "/threshold 25"));
    expect(app.state.threshold).toBe(25);
    await handleUpdate(app, message(CHAT, "/threshold"));
    await handleUpdate(app, message(CHAT, "/threshold abc"));
    const texts = telegram.of("sendMessage").map((b) => b.text);
    expect(texts[1]).toContain("<b>25%</b>");
    expect(texts[2]).toContain("від 1 до 99");
  });

  it("/live and /stop", async () => {
    const { app, telegram } = makeApp();
    await handleUpdate(app, message(CHAT, "/live"));
    expect(Object.keys(app.state.live)).toEqual([String(CHAT)]);
    await handleUpdate(app, button(CHAT, "live:stop"));
    expect(app.state.live).toEqual({});
    await handleUpdate(app, message(CHAT, "/stop"));
    expect(telegram.of("sendMessage").at(-1).text).toContain("вимкнений");
  });
});

describe("worker entry", () => {
  const env = (): Env => ({
    DB: new FakeD1() as unknown as D1Database,
    TELEGRAM_BOT_TOKEN: "42:TEST",
    ALLOWED_CHAT_IDS: "111",
    DEYE_APP_ID: "a",
    DEYE_APP_SECRET: "s",
    DEYE_EMAIL: "e@x.y",
    DEYE_PASSWORD: "p",
  });

  it("rejects webhook calls without the secret header", async () => {
    const res = await worker.fetch(new Request("https://w.test/telegram", { method: "POST", body: "{}" }), env());
    expect(res.status).toBe(403);
  });

  it("accepts webhook calls with the secret and ignores strangers", async () => {
    const request = new Request("https://w.test/telegram", {
      method: "POST",
      headers: { "X-Telegram-Bot-Api-Secret-Token": await webhookSecret("42:TEST") },
      body: JSON.stringify(message(999, "/start")),
    });
    const res = await worker.fetch(request, env());
    expect(res.status).toBe(200);
  });

  it("validates configuration", () => {
    expect(() => loadConfig({ ...env(), DEYE_BASE_URL: "https://developer.deyecloud.com/api" })).toThrow(/DEYE_BASE_URL/);
    expect(() => loadConfig({ ...env(), ALLOWED_CHAT_IDS: "" })).toThrow(/ALLOWED_CHAT_IDS/);
    expect(loadConfig(env()).allowedChatIds.has(111)).toBe(true);
  });
});
