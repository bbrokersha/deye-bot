/** Minimal Telegram Bot API client and keyboards (no framework needed for a webhook bot). */

export class TelegramError extends Error {
  constructor(message: string, readonly code: number) {
    super(message);
  }
}

export interface InlineButton {
  text: string;
  callback_data: string;
}
export type Keyboard = { inline_keyboard: InlineButton[][] };

export type EditResult = "ok" | "not_modified" | "gone";

const GONE_MARKERS = ["message to edit not found", "message can't be edited", "chat not found"];

export class Telegram {
  constructor(
    private readonly token: string,
    private readonly fetchFn: typeof fetch = (...args) => fetch(...args),
  ) {}

  async call<T = any>(method: string, payload: Record<string, unknown>): Promise<T> {
    const response = await this.fetchFn(`https://api.telegram.org/bot${this.token}/${method}`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: AbortSignal.timeout(15_000),
    });
    const data = (await response.json().catch(() => ({}))) as { ok?: boolean; result?: T; description?: string; error_code?: number };
    if (!data.ok) throw new TelegramError(`${method}: ${data.description ?? response.status}`, data.error_code ?? response.status);
    return data.result as T;
  }

  async send(chatId: number, text: string, keyboard?: Keyboard): Promise<number> {
    const message = await this.call<{ message_id: number }>("sendMessage", {
      chat_id: chatId,
      text,
      parse_mode: "HTML",
      reply_markup: keyboard,
    });
    return message.message_id;
  }

  /** Telegram rejects an edit with identical content ("message is not modified"); that is not an error. */
  async edit(chatId: number, messageId: number, text: string, keyboard?: Keyboard): Promise<EditResult> {
    try {
      await this.call("editMessageText", { chat_id: chatId, message_id: messageId, text, parse_mode: "HTML", reply_markup: keyboard });
      return "ok";
    } catch (err) {
      const message = err instanceof Error ? err.message.toLowerCase() : "";
      if (message.includes("message is not modified")) return "not_modified";
      if (GONE_MARKERS.some((marker) => message.includes(marker))) return "gone";
      throw err;
    }
  }

  async answer(callbackId: string, text?: string): Promise<void> {
    try {
      await this.call("answerCallbackQuery", { callback_query_id: callbackId, text });
    } catch (err) {
      console.warn("answerCallbackQuery failed:", (err as Error).message); // e.g. query too old
    }
  }

  /** One failing chat must not stop the others. */
  async broadcast(chatIds: Iterable<number>, text: string): Promise<void> {
    for (const chatId of chatIds) {
      try {
        await this.send(chatId, text);
      } catch (err) {
        console.error(`Could not notify chat ${chatId}:`, (err as Error).message);
      }
    }
  }
}

// ------------------------------------------------------------------ keyboards

export const VIEW_BUTTONS = {
  battery: "🔋 Батарея",
  grid: "⚡ Мережа",
  load: "🏠 Навантаження",
  all: "📊 Все",
  forecast: "⏳ Чи вистачить?",
} as const;

export const SCHEDULE_BUTTON = "🗓 Графік";

const button = (text: string, data: string): InlineButton => ({ text, callback_data: data });

export function mainMenu(withSchedule = false): Keyboard {
  const buttons = Object.entries(VIEW_BUTTONS).map(([view, label]) => button(label, `nav:${view}`));
  if (withSchedule) buttons.push(button(SCHEDULE_BUTTON, "nav:schedule"));
  const rows: InlineButton[][] = [];
  for (let i = 0; i < buttons.length; i += 2) rows.push(buttons.slice(i, i + 2));
  return { inline_keyboard: rows };
}

export const viewMenu = (view: string): Keyboard => ({
  inline_keyboard: [[button("🔄 Оновити", `nav:${view}`), button("⬅️ Меню", "nav:menu")]],
});

export const liveMenu = (): Keyboard => ({ inline_keyboard: [[button("⏹ Зупинити live", "live:stop")]] });
