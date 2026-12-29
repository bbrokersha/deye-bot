# Deye Inverter Telegram Bot

![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![aiogram](https://img.shields.io/badge/aiogram-3.x-2CA5E0)
![License: MIT](https://img.shields.io/badge/license-MIT-green)
![Tests](https://github.com/bbrokersha/deye-bot/actions/workflows/tests.yml/badge.svg)

A Telegram bot that monitors a **Deye hybrid inverter with a battery** through the
official **Deye Cloud OpenAPI**. Press a button anywhere in the world and see the
battery level, whether the grid is up and how much the house consumes. The bot
also notifies you on its own when the power goes out or comes back and when the
battery runs low.

Two ways to run it, same features and texts:

- **Python** (`deye_bot/`, aiogram 3): long polling, runs anywhere with Python,
  e.g. as an always-on task on [PythonAnywhere](https://www.pythonanywhere.com).
- **Cloudflare Workers** (`worker/`, TypeScript): webhook + a cron trigger every
  minute, state in D1. Fits in the free plan, nothing to keep running.

No local access to the inverter is needed in either case.

The bot's interface is in Ukrainian.

## Screenshots

<!--
Put images into docs/screenshots/ and uncomment:

| Menu | Battery | Summary | Notification |
|------|---------|---------|--------------|
| ![](docs/screenshots/menu.png) | ![](docs/screenshots/battery.png) | ![](docs/screenshots/all.png) | ![](docs/screenshots/outage.png) |
-->

_Screenshots coming soon._

## Features

- **Inline menu** (`/start`): 🔋 Battery, ⚡ Grid, 🏠 Load, 📊 Summary, 🔄 Refresh.
  - Battery: state of charge, charging/discharging power, estimated runtime at the
    current load (or time until full).
  - Grid: is there power from the grid, how much is imported.
  - Load: house consumption including the UPS/backup output.
  - Every message shows when the cloud last received data, and warns if it is stale.
- **Will it last?** (⏳, `/forecast`, also one line in the summary): how long the
  battery lasts at the average load of the last 20 minutes and whether that covers
  the current planned outage (or the next one while the power is on). If it does
  not, the bot says which load would. During an outage that is not in the schedule
  it shows only the runtime, without inventing a return time.
- **Planned outages** (🗓 Schedule, `/schedule`; Lviv region only): outages of your
  group for today and tomorrow, time left until the next switch, the source and its
  update time. The next outage is also shown in the summary.
- **`/live`**: one message that refreshes every minute; `/stop` (or the button) turns it off.
  It switches itself off after 2 hours to protect the API quota, and survives bot restarts.
- **Notifications** (checked every 3 minutes):
  - grid power lost / restored (with the outage duration);
  - battery below a threshold, 30% by default, changed with `/threshold 25`;
  - no data from the inverter for 15+ minutes (e.g. the router lost power too);
  - 30 minutes before a planned outage and before the power is due back;
  - the schedule of your group changed, or tomorrow's schedule was published;
  - "off schedule": the grid is down although the schedule says it should be up;
  - high load during an outage, above 2000 W by default, changed with `/load 2500`
    (repeated after 20 minutes at the earliest, and only if the load dropped in between);
  - during an outage the forecast changed from "will last" to "will not last" (once).

  Each event is sent once. The last state is stored in a JSON file, so a restart
  does not repeat or miss alerts.
- **Private**: only chat ids from the whitelist get answers; everybody else is ignored.
- **Robust**: request timeouts, retries with exponential backoff, automatic re-login
  when the token expires, friendly error messages instead of crashes, logs to file
  and console.

## How it works

```
Telegram  <──long polling──>  aiogram Dispatcher ── handlers.py (menu, /live, /threshold, /load)
                                     │
                       monitor.py (notifications, /live updater)
                                     │
                    deye_client.py ── 60 s cache ── Deye Cloud OpenAPI
                                     │
                    storage.py ── data/state.json
```

All callers (buttons, `/live`, the monitor) share one cached snapshot, so the
cloud is asked at most about once a minute. The cloud itself refreshes data every
1–5 minutes, so polling faster would only waste the
[API quota](https://developer.deyecloud.com/best-practices) (preliminary: 100k calls per month, 60 per minute).

Deye Cloud endpoints used:

| Endpoint | When | Used for |
|---|---|---|
| `POST /v1.0/account/token` | start, token expiry | access token (password is sent sha256-hashed) |
| `POST /v1.0/station/list` | once | station id |
| `POST /v1.0/station/device` | once | inverter serial number |
| `POST /v1.0/station/latest` | each poll | battery SOC and power, load, grid import, last update time |
| `POST /v1.0/device/latest` | each poll | inverter measure points: grid frequency/voltage, UPS load |
| `POST /v1.0/device/measurePoints` | probe script only | list of keys your inverter reports |

### Outage schedule

| Source | Official | Used |
|---|---|---|
| [poweron.loe.lviv.ua](https://poweron.loe.lviv.ua/) backend, `api.loe.lviv.ua/api/menu_items/238` (today) and `/256` (tomorrow) | yes, but undocumented | first |
| [OE_OUTAGE_DATA](https://github.com/yaroslav2901/OE_OUTAGE_DATA), a volunteer mirror on GitHub | no | when the official one fails or changes its format |

- Both are checked every 10 minutes at most. The bot always names the source and
  the time of the schedule.
- If both fail, the last saved schedule is shown with a warning. An answer the parser
  does not understand counts as a failure, it is never guessed.
- The operator often reissues a schedule without changes. The bot writes only when
  the upcoming hours of your group are different.
- The "off schedule" check uses the time of the inverter data and allows 10 minutes
  around every switch.
- The schedule covers planned hourly outages only, not emergency ones.

## Project structure

```
deye_bot/
  config.py        settings from .env, validation
  deye_client.py   Deye Cloud client: auth, token refresh, retries, cache
  outage_schedule.py  planned outages: sources, parsers, fallback, time math
  metrics.py       battery flow, runtime estimate, grid and UPS detection
  forecast.py      "will it last until the power is back" and the high-load rule
  formatters.py    message texts
  keyboards.py     inline keyboards
  handlers.py      commands, buttons, chat whitelist
  monitor.py       background notifications and the /live updater
  storage.py       JSON state with atomic writes
  tg.py            Telegram helpers (safe edit, broadcast)
  probe.py         prints raw API responses with personal data masked
  setup_env.py     interactive .env wizard
  main.py          entry point
tests/             pytest, Deye API mocked with respx

worker/            the same bot for Cloudflare Workers (TypeScript)
  src/index.ts     fetch (Telegram webhook) and scheduled (cron) handlers
  src/deye.ts      Deye Cloud client, token and station cached in D1
  src/outage.ts    planned outages: sources, parsers, fallback
  src/forecast.ts  battery forecast and the high-load rule
  src/monitor.ts   notifications and /live
  src/handlers.ts  commands, buttons, chat whitelist
  src/state.ts     state in a D1 key-value table
  src/format.ts    message texts
  scripts/         upload secrets from .env, set the webhook
  test/            Vitest, Deye and Telegram faked
```

## Setup

### 1. Deye Cloud API keys

1. Sign in at <https://developer.deyecloud.com> with your Deye Cloud account.
2. Open **Application** and create an application. Choose the data center of your
   account (Europe for Ukraine and the EU).
3. Copy the **AppID** and **AppSecret**.
4. You also need the email and password you use in the Deye Cloud app.

Base URLs: Europe `https://eu1-developer.deyecloud.com/v1.0`,
US `https://us1-developer.deyecloud.com/v1.0`.
An `auth invalid appId` error usually means the app was created in another region.

### 2. Telegram bot and your chat id

1. Open [@BotFather](https://t.me/BotFather), send `/newbot`, choose a name and a
   username. Copy the token.
2. Find your chat id: send any message to [@userinfobot](https://t.me/userinfobot);
   it replies with your numeric `Id`.
3. Open your new bot and press **Start** once, otherwise it cannot message you.

### 3. Configuration

Copy `.env.example` to `.env` and fill it in. `.env` is in `.gitignore`;
never commit it.

The easiest way is the interactive wizard: it asks for each value in the terminal
(secrets are typed hidden) and writes `.env` readable only by you:

```bash
.venv/bin/python -m deye_bot.setup_env
```

| Variable | Required | Default | Meaning |
|---|---|---|---|
| `TELEGRAM_BOT_TOKEN` | yes | | token from @BotFather |
| `DEYE_APP_ID`, `DEYE_APP_SECRET` | yes | | Deye Cloud application keys |
| `DEYE_EMAIL`, `DEYE_PASSWORD` | yes | | Deye Cloud account login |
| `DEYE_BASE_URL` | no | EU URL | API base URL of your region |
| `ALLOWED_CHAT_IDS` | yes | | comma-separated chat ids allowed to use the bot |
| `BATTERY_CAPACITY_KWH` | no | `5.12` | usable battery capacity |
| `LOW_BATTERY_THRESHOLD` | no | `30` | low battery alert, % (`/threshold` overrides it) |
| `BATTERY_MIN_SOC` | no | `20` | charge at which the inverter shuts down (its "Shutdown %"), % |
| `BATTERY_EFFICIENCY` | no | `0.9` | share of the battery energy that reaches the load |
| `HIGH_LOAD_W` | no | `2000` | high load warning during an outage, W (`/load 2500` overrides it) |
| `OUTAGE_GROUP` | no | off | your Lvivoblenergo outage group, `1.1` to `6.2` |
| `OUTAGE_NOTIFY_BEFORE_MIN` | no | `30` | reminder before a planned switch, minutes |
| `TZ_NAME` | no | `Europe/Kyiv` | time zone for displayed times |
| `MONITOR_INTERVAL_SECONDS` | no | `180` | notification check interval |
| `LIVE_MAX_MINUTES` | no | `120` | `/live` switches off after this |
| `STALE_ALERT_MINUTES` | no | `15` | "no data from the inverter" alert |
| `GRID_SIGNAL_KEY`, `UPS_LOAD_KEY` | no | auto | exact measure point keys, see below |
| `LOG_LEVEL` | no | `INFO` | `DEBUG` for more detail |

### 4. Run locally

Requires Python 3.11+.

```bash
git clone https://github.com/bbrokersha/deye-bot.git
cd deye-bot
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env   # then fill it in
.venv/bin/python deye_bot/main.py
```

Send `/start` to your bot. Stop with `Ctrl+C`. Logs go to the console and to
`logs/bot.log`.

### 5. Check what your inverter reports (optional)

```bash
.venv/bin/python -m deye_bot.probe > probe.txt
```

This prints the raw responses of the endpoints above; serial numbers, station
name, address and coordinates are masked. Grid presence and UPS load are
auto-detected by measure point names (`grid` + `freq`/`volt`, `ups`). If your
inverter names them differently, put the exact keys from `device/latest` into
`GRID_SIGNAL_KEY` / `UPS_LOAD_KEY`.

## Deploy to PythonAnywhere

Always-on tasks need a paid account. One task is enough.

1. **Clone.** Open a **Bash console** (Dashboard → Consoles → Bash):

   ```bash
   git clone https://github.com/bbrokersha/deye-bot.git ~/deye-bot
   ```

2. **Virtualenv and dependencies:**

   ```bash
   mkvirtualenv --python=/usr/bin/python3.11 deye-bot
   pip install -r ~/deye-bot/requirements.txt
   ```

   The environment lands in `/home/<user>/.virtualenvs/deye-bot`. Any Python 3.11+
   available on your PythonAnywhere system image works.

3. **Configuration.** Create `.env` next to the code (or upload it on the **Files** tab):

   ```bash
   cp ~/deye-bot/.env.example ~/deye-bot/.env
   nano ~/deye-bot/.env
   ```

4. **Test run** in the console: start the bot, press a button in Telegram, stop it
   with `Ctrl+C`. Only one copy may poll Telegram at a time, so always stop the
   console run (and any local copy) before starting the task.

   ```bash
   ~/.virtualenvs/deye-bot/bin/python ~/deye-bot/deye_bot/main.py
   ```

5. **Always-on task.** Open the **Tasks** tab, find **Always-on tasks** and create a
   task with this command (replace `<user>` with your username):

   ```
   /home/<user>/.virtualenvs/deye-bot/bin/python /home/<user>/deye-bot/deye_bot/main.py
   ```

   The bot does not depend on the working directory: `.env`, `data/` and `logs/` are
   found next to the code.

6. **Logs.** In the task list, open the task's log (the log link next to the task):
   it shows the console output and crash tracebacks. The bot's own log with rotation
   is `~/deye-bot/logs/bot.log`:

   ```bash
   tail -f ~/deye-bot/logs/bot.log
   ```

7. **Update the code:**

   ```bash
   cd ~/deye-bot && git pull
   pip install -r requirements.txt   # only if requirements changed (virtualenv active)
   ```

   Then restart the task on the **Tasks** tab (the restart button next to it).

### Restarts

PythonAnywhere restarts always-on tasks after a crash or server maintenance. The
bot is built for that: it starts without any manual steps, logs in to Deye Cloud
again, restores notification state and `/live` sessions from `data/state.json`,
and does not repeat notifications that were already sent. Unrecoverable errors
(invalid token, broken `.env`) are written to the log with a clear message.

## Deploy to Cloudflare Workers

The `worker/` folder is a port of the bot to [Cloudflare Workers](https://workers.cloudflare.com).
Telegram sends updates to the Worker through a webhook; a cron trigger runs every
minute to refresh `/live` messages and, every `MONITOR_EVERY_MINUTES` (3 by default),
to check for notifications. State, the Deye token and the station id are kept in a
[D1](https://developers.cloudflare.com/d1/) database that Wrangler creates on the
first deploy. Everything fits in the free plan.

Requirements: Node.js 20+, a Cloudflare account, and a filled `.env` in the project
root (see [Configuration](#3-configuration)); the scripts read secrets from it.

```bash
cd worker
npm install
npx wrangler login          # opens the browser once
npm run deploy              # creates the D1 database and prints the Worker URL
npm run secrets             # uploads the secrets from ../.env
npm run webhook https://deye-bot.<your-subdomain>.workers.dev
```

Stop the Python bot first: Telegram delivers updates either by webhook or by long
polling, not both. `npm run webhook delete` switches back.

Settings that are not secret (battery capacity, threshold, time zone, intervals)
live in `[vars]` in [worker/wrangler.toml](worker/wrangler.toml); change them and run
`npm run deploy` again. `DEYE_BASE_URL` there must match your region.
`OUTAGE_GROUP` and `OUTAGE_NOTIFY_BEFORE_MIN` are taken from `.env` by `npm run secrets`,
so your outage group does not end up in the repository.

Useful commands:

```bash
npx wrangler tail           # live logs
npm run webhook info        # webhook status and last delivery error
```

The webhook is protected by Telegram's secret token header: the Worker derives it
from the bot token and rejects requests without it.

## Tests

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

The Deye Cloud API is mocked with [respx](https://lundberg.github.io/respx/), and
Telegram with a fake session that runs updates through the real aiogram Dispatcher.
Covered: login and token re-use, re-login on an expired or rejected token, retries
on timeouts and 5xx, cache TTL, API errors; notification logic across restarts;
`/live`; the chat whitelist; message texts; outage schedule parsers on saved real
responses (`tests/fixtures/outage/`, shared with the Worker), fallback and reminders.

The Worker has its own suite:

```bash
cd worker
npm test
npm run typecheck
```

## Notes and limitations

- The outage schedule works only for Lvivoblenergo (Lviv and the region). Its API is
  undocumented and may change without notice.
- The bot reads only what Deye Cloud has. If the inverter or its Wi-Fi logger has
  no internet (for example, the router is not on a UPS), the cloud stops updating
  and the bot reports stale data instead of a definite outage.
- The OpenAPI does not document the sign of `batteryPower`; the bot prefers the
  unambiguous `chargePower` / `dischargePower` and falls back to `batteryPower`
  with the Deye convention "positive = discharging".
- If the inverter reports no grid frequency or voltage, the grid is detected only
  by import power. Zero import is then shown as "unknown" and does not trigger
  outage alerts.
- Runtime estimates count only the energy above `BATTERY_MIN_SOC`, times
  `BATTERY_EFFICIENCY`, so set the former to the inverter's shutdown SOC. They are
  estimates: the load changes, and the cloud data is a few minutes old, so a short
  peak such as a kettle may be missed.

## Acknowledgements

The [hass-deyecloud](https://github.com/heavenknows1978/hass-deyecloud) Home Assistant
integration helped to confirm how the Deye Cloud OpenAPI behaves in practice.

## License

[MIT](LICENSE)
