// Uploads the secrets from ../.env to the Worker with `wrangler secret bulk`.
// Usage: npm run secrets
import { spawnSync } from "node:child_process";
import { ENV_PATH, readEnv } from "./env.mjs";

const NAMES = ["TELEGRAM_BOT_TOKEN", "ALLOWED_CHAT_IDS", "DEYE_APP_ID", "DEYE_APP_SECRET", "DEYE_EMAIL", "DEYE_PASSWORD"];
// Uploaded only when set. Kept out of wrangler.toml, so your outage group is not published on GitHub.
const OPTIONAL = ["OUTAGE_GROUP", "OUTAGE_NOTIFY_BEFORE_MIN"];

try {
  const env = readEnv();
  const missing = NAMES.filter((name) => !env[name] || /replace-me|you@example\.com/.test(env[name]));
  if (missing.length) throw new Error(`Fill these in ${ENV_PATH} first: ${missing.join(", ")}`);

  const names = [...NAMES, ...OPTIONAL.filter((name) => env[name])];
  const secrets = Object.fromEntries(names.map((name) => [name, env[name]]));
  console.log(`Uploading ${names.length} secrets: ${names.join(", ")}`);
  const result = spawnSync("npx", ["wrangler", "secret", "bulk"], {
    input: JSON.stringify(secrets),
    stdio: ["pipe", "inherit", "inherit"],
  });
  process.exit(result.status ?? 1);
} catch (error) {
  console.error(error.message);
  process.exit(1);
}
