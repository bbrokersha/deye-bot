/** Telegram update routing: commands, buttons and the chat whitelist. */

import * as f from "./format";
import { startLive, stopLive, thresholdOf, updateSchedule, type App } from "./monitor";
import { mainMenu, viewMenu, type Keyboard } from "./telegram";

interface Chat {
  id: number;
}
interface Message {
  message_id: number;
  chat: Chat;
  text?: string;
}
interface CallbackQuery {
  id: string;
  from: { id: number };
  message?: Message;
  data?: string;
}
export interface Update {
  update_id: number;
  message?: Message;
  callback_query?: CallbackQuery;
}

type Screen = f.View | "schedule";
const isScreen = (app: App, name: string): name is Screen => f.isView(name) || (name === "schedule" && !!app.cfg.outageGroup);

async function renderScreen(app: App, view: Screen): Promise<string> {
  if (view === "schedule" || view === "all" || view === "forecast") await updateSchedule(app); // cached, normally refreshed by cron
  if (view === "schedule") return f.renderSchedule(app.state.schedule!, app.cfg, app.now(), app.state.offSchedule);
  try {
    const snapshot = await app.deye.getSnapshot();
    const { schedule, loadSamples, highLoadW } = app.state;
    if (view === "load") return f.renderLoad(snapshot, app.cfg, app.now(), highLoadW);
    if (view === "all" || view === "forecast") return f.VIEWS[view](snapshot, app.cfg, app.now(), schedule, loadSamples);
    return f.VIEWS[view](snapshot, app.cfg, app.now());
  } catch (err) {
    console.warn("Could not fetch Deye data:", (err as Error).message);
    return f.renderError(err);
  }
}

export async function handleUpdate(app: App, update: Update): Promise<void> {
  const chatId = update.message?.chat.id ?? update.callback_query?.message?.chat.id ?? update.callback_query?.from.id;
  if (chatId === undefined) return;
  if (!app.cfg.allowedChatIds.has(chatId)) {
    console.warn(`Ignored update from chat ${chatId}`);
    return;
  }
  if (update.message?.text) await onCommand(app, chatId, update.message.text);
  else if (update.callback_query) await onButton(app, chatId, update.callback_query);
}

async function onCommand(app: App, chatId: number, text: string): Promise<void> {
  const match = /^\/([a-z_]+)(?:@\w+)?(?:\s+(.*))?$/is.exec(text.trim());
  if (!match) return;
  const command = match[1].toLowerCase();
  const args = (match[2] ?? "").trim();

  if (command === "start" || command === "menu") return void (await app.tg.send(chatId, f.MAIN_MENU_TEXT, mainMenu(!!app.cfg.outageGroup)));
  if (command === "help") return void (await app.tg.send(chatId, f.HELP_TEXT));
  // "/load 2500" sets the threshold, a bare "/load" opens the view.
  if (command === "load" && args) return onLoadThreshold(app, chatId, args);
  if (isScreen(app, command)) return void (await app.tg.send(chatId, await renderScreen(app, command), viewMenu(command)));
  if (command === "live") return startLive(app, chatId);
  if (command === "stop") {
    if (!(await stopLive(app, chatId))) await app.tg.send(chatId, "Live-режим і так вимкнений. Увімкнути: /live");
    return;
  }
  if (command === "threshold") return onThreshold(app, chatId, args);
}

async function onThreshold(app: App, chatId: number, args: string): Promise<void> {
  const value = args.replace(/%$/, "");
  if (!value) {
    await app.tg.send(chatId, `Поріг сповіщення про низький заряд: <b>${thresholdOf(app)}%</b>\nЗмінити: <code>/threshold 25</code>`);
    return;
  }
  const n = Number(value);
  if (!/^\d+$/.test(value) || n < 1 || n > 99) {
    await app.tg.send(chatId, "Вкажіть число від 1 до 99, наприклад: <code>/threshold 25</code>");
    return;
  }
  app.state.threshold = n;
  app.state.lowNotified = false; // re-arm the alert for the new threshold
  await app.tg.send(chatId, `✅ Поріг сповіщення змінено: <b>${n}%</b>`);
}

async function onLoadThreshold(app: App, chatId: number, args: string): Promise<void> {
  const value = args.replace(/\s*(вт|w)$/i, "");
  const n = Number(value);
  if (!/^\d+$/.test(value) || n < 100 || n > 20000) {
    await app.tg.send(chatId, "Вкажіть поріг у ватах від 100 до 20000, наприклад: <code>/load 2500</code>");
    return;
  }
  app.state.highLoadW = n;
  app.state.highLoadArmed = true;
  app.state.highLoadAt = null;
  await app.tg.send(chatId, `✅ Поріг великого навантаження: <b>${f.formatPower(n)}</b>`);
}

async function onButton(app: App, chatId: number, query: CallbackQuery): Promise<void> {
  const data = query.data ?? "";

  if (data === "live:stop") {
    const stopped = await stopLive(app, chatId);
    return app.tg.answer(query.id, stopped ? "Live зупинено" : "Live вже вимкнений");
  }
  if (!data.startsWith("nav:")) return app.tg.answer(query.id);

  const view = data.slice(4);
  let text: string;
  let keyboard: Keyboard;
  if (view === "menu") {
    [text, keyboard] = [f.MAIN_MENU_TEXT, mainMenu(!!app.cfg.outageGroup)];
  } else if (isScreen(app, view)) {
    [text, keyboard] = [await renderScreen(app, view), viewMenu(view)];
  } else {
    return app.tg.answer(query.id);
  }

  // "🔄 Оновити" and view buttons redraw the same message.
  const result = query.message ? await app.tg.edit(chatId, query.message.message_id, text, keyboard) : "gone";
  if (result === "gone") await app.tg.send(chatId, text, keyboard);
  await app.tg.answer(query.id, result === "not_modified" ? "Нових даних ще немає" : undefined);
}
