/**
 * Deye inverter Telegram bot on Cloudflare Workers.
 *
 * - fetch:     Telegram webhook (POST /telegram) -> buttons and commands
 *              Mini App page (GET /app) and its data (/api/*)
 * - scheduled: cron every minute -> outage schedule and /live; every N minutes -> inverter notifications
 */

import page from "./app.html";
import { loadConfig, type Config, type Env } from "./config";
import { DeyeClient, sha256Hex } from "./deye";
import { handleUpdate, type Update } from "./handlers";
import { runMonitor, runSchedule, tickLive, type App } from "./monitor";
import { ScheduleClient } from "./outage";
import { D1KeyValue, StateStore } from "./state";
import { Telegram } from "./telegram";
import { authorize, handleApi } from "./webapp";

/** Secret Telegram sends with every webhook call; derived from the bot token, so nothing extra to store. */
export const webhookSecret = async (botToken: string) => (await sha256Hex(`webhook:${botToken}`)).slice(0, 64);

async function createApp(env: Env, cfg: Config): Promise<{ app: App; store: StateStore }> {
  const kv = new D1KeyValue(env.DB);
  const store = new StateStore(kv);
  const app: App = {
    cfg,
    tg: new Telegram(cfg.botToken),
    deye: new DeyeClient(cfg.deye, kv),
    outages: cfg.outageGroup ? new ScheduleClient(cfg.outageGroup, cfg.timeZone) : null,
    state: await store.load(),
    now: Date.now,
  };
  return { app, store };
}

export default {
  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/") return new Response("Deye bot worker is running\n");
    if (request.method === "GET" && url.pathname === "/app") {
      return new Response(page, { headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-cache" } });
    }
    if (url.pathname.startsWith("/api/")) {
      const cfg = loadConfig(env);
      // Checked before anything touches the database or Deye Cloud.
      const denied = await authorize(request, cfg.botToken, cfg.allowedChatIds, Date.now());
      if (denied) return denied;
      const { app, store } = await createApp(env, cfg);
      try {
        return await handleApi(app, request);
      } finally {
        await store.save(app.state);
      }
    }
    if (request.method !== "POST" || url.pathname !== "/telegram") return new Response("Not found\n", { status: 404 });

    const cfg = loadConfig(env);
    if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== (await webhookSecret(cfg.botToken))) {
      return new Response("Forbidden\n", { status: 403 });
    }

    const update = (await request.json()) as Update;
    const { app, store } = await createApp(env, cfg);
    app.appUrl = `${url.origin}/app`;
    try {
      await handleUpdate(app, update);
    } catch (err) {
      // Answer 200 anyway: otherwise Telegram keeps re-sending the same update.
      console.error(`Update ${update.update_id} failed:`, err);
    } finally {
      await store.save(app.state);
    }
    return new Response("ok");
  },

  async scheduled(event: ScheduledController, env: Env): Promise<void> {
    const cfg = loadConfig(env);
    const { app, store } = await createApp(env, cfg);
    try {
      await runSchedule(app);
      await tickLive(app);
      const minute = new Date(event.scheduledTime).getUTCMinutes();
      if (minute % cfg.monitorEveryMinutes === 0) await runMonitor(app);
    } finally {
      await store.save(app.state);
    }
  },
} satisfies ExportedHandler<Env>;
