// Points the Telegram bot at the Worker.
// Usage:
//   npm run webhook https://deye-bot.<you>.workers.dev   set the webhook
//   npm run webhook info                                   show the current webhook
//   npm run webhook delete                                 remove it (to go back to the Python bot)
import { createHash } from "node:crypto";
import { readEnv } from "./env.mjs";

// Must match webhookSecret() in src/index.ts.
const webhookSecret = (token) => createHash("sha256").update(`webhook:${token}`).digest("hex").slice(0, 64);

async function telegram(token, method, body) {
  const response = await fetch(`https://api.telegram.org/bot${token}/${method}`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body ?? {}),
  });
  const data = await response.json();
  if (!data.ok) throw new Error(`${method}: ${data.description}`);
  return data.result;
}

try {
  const token = readEnv().TELEGRAM_BOT_TOKEN;
  if (!token) throw new Error("TELEGRAM_BOT_TOKEN is missing in .env");
  const arg = process.argv[2];

  if (arg === "info") {
    const info = await telegram(token, "getWebhookInfo");
    console.log({ url: info.url || "(none)", pending: info.pending_update_count, lastError: info.last_error_message });
  } else if (arg === "delete") {
    await telegram(token, "deleteWebhook");
    console.log("Webhook removed. Long polling (the Python bot) works again.");
  } else if (arg && /^https:\/\//.test(arg)) {
    const url = `${arg.replace(/\/+$/, "").replace(/\/telegram$/, "")}/telegram`;
    await telegram(token, "setWebhook", {
      url,
      secret_token: webhookSecret(token),
      allowed_updates: ["message", "callback_query"],
      drop_pending_updates: true,
    });
    console.log(`Webhook set to ${url}`);
  } else {
    console.error("Usage: npm run webhook <https://worker-url> | info | delete");
    process.exit(1);
  }
} catch (error) {
  console.error(error.message);
  process.exit(1);
}
