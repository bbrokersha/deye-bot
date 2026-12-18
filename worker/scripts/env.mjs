// Reads the project's ../.env (the same file the Python bot uses). Values are never printed.
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";

export const ENV_PATH = fileURLToPath(new URL("../../.env", import.meta.url));

export function readEnv(path = ENV_PATH) {
  let text;
  try {
    text = readFileSync(path, "utf8");
  } catch {
    throw new Error(`Cannot read ${path}. Create it first: python -m deye_bot.setup_env`);
  }
  const env = {};
  for (const line of text.split(/\r?\n/)) {
    const match = line.match(/^\s*([A-Z0-9_]+)\s*=\s*(.*?)\s*$/);
    if (!match) continue;
    let value = match[2];
    if (/^(['"]).*\1$/.test(value)) value = value.slice(1, -1);
    else value = value.replace(/\s+#.*$/, "");
    env[match[1]] = value;
  }
  return env;
}
