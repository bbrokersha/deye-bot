<div align="center">

# ⚡ Deye Inverter Telegram Bot

**Is the power on? Will the battery last until it is back?**<br>
A Telegram bot and Mini App for a home with a Deye hybrid inverter, a battery and planned outages.

[![tests](https://github.com/bbrokersha/deye-bot/actions/workflows/tests.yml/badge.svg)](https://github.com/bbrokersha/deye-bot/actions/workflows/tests.yml)
![TypeScript](https://img.shields.io/badge/TypeScript-Cloudflare_Workers-F38020?logo=cloudflare&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![Telegram Mini App](https://img.shields.io/badge/Telegram-Mini_App-26A5E4?logo=telegram&logoColor=white)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

<img src="docs/screenshots/power-on.png" width="260" alt="Main screen, power is on: battery 92%, enough for the next outage, schedule for two days">
<img src="docs/screenshots/power-off.png" width="260" alt="Main screen, power is off: battery 71%, lasts about 2 h 21 min, enough until the power is back">
<img src="docs/screenshots/details.png" width="260" alt="Details: charge and load for the last 24 hours, alert thresholds">

<sub>The Mini App with demo data. The interface is in Ukrainian.</sub>

</div>

## Why

During planned outages in Lviv the house runs on a battery. The inverter's own app shows
numbers, but not the answer everybody at home wants: *will it last?* This bot combines live
inverter data with the official outage schedule and answers in one screen that needs no
explanation. It also writes first when something happens.

It uses the official [Deye Cloud OpenAPI](https://developer.deyecloud.com), so no access to
the home network is needed.

## Features

**📱 Mini App.** One phone screen, no scrolling: power on or off, battery, forecast, and
today's and tomorrow's outages on a timeline. The last 24 hours and the alert thresholds are
one tap away.

**⏳ Battery forecast.** Uses the average load of the last 20 minutes, the energy above the
inverter's shutdown level and the schedule. If the battery will not last, the bot says which
load would.

**🗓 Outage schedule.** Lviv region, by outage group, from the official source with a
fallback.

**🔔 Notifications.** Each event is reported once, also after a restart:

| Event | When |
|---|---|
| Power lost / restored | with the forecast, or with the length of the outage |
| Planned switch ahead | 30 minutes before the power goes off or comes back |
| Schedule changed or published | only if the upcoming hours of your group differ |
| Outage not in the schedule | the power is off although it should be on |
| Battery will no longer last | the forecast turned from "yes" to "no" during an outage |
| High load on the battery | above 2000 W, adjustable |
| Low battery | below 30%, adjustable |
| No data from the inverter | for 15 minutes, for example if the router lost power |

**🔒 Private.** Only whitelisted Telegram users get answers. The Mini App checks Telegram's
signature on every request.

<details>
<summary><b>Commands</b></summary>

| Command | Shows or does |
|---|---|
| `/start` | the panel button (Worker) or the menu (Python) |
| `/all`, `/battery`, `/grid`, `/load` | summary, battery, grid, house load |
| `/forecast` | will the battery last |
| `/schedule` | outages for today and tomorrow |
| `/live`, `/stop` | one message refreshed every minute, for up to 2 hours |
| `/threshold 25` | low battery alert, % |
| `/load 2500` | high load alert, W |

</details>

## Two implementations

| | Cloudflare Workers (`worker/`) | Python (`deye_bot/`) |
|---|---|---|
| Stack | TypeScript, no runtime dependencies | aiogram 3, httpx |
| Telegram | webhook | long polling |
| Background work | cron trigger every minute | asyncio tasks |
| State | D1 (SQLite) | JSON file with atomic writes |
| Interface | Mini App and commands | inline buttons and commands |
| Hosting | free plan, no server | any machine with Python |

Forecast, schedule and notification rules are the same in both. Run only one at a time:
Telegram delivers updates either to a webhook or to long polling.

## How it works

```mermaid
flowchart LR
    TG["Telegram chat"] -- webhook --> W
    APP["Mini App"] -- "signed requests" --> W
    CRON["Cron, every minute"] --> W
    W["Cloudflare Worker"] --> D1[("D1: state, 24 h history")]
    W --> DEYE["Deye Cloud OpenAPI"]
    W --> LOE["Lvivoblenergo schedule"]
    LOE -. "if it fails" .-> MIRROR["Volunteer mirror"]
    W -- notifications --> TG
```

A few decisions worth knowing about:

- **Grid state** comes from the grid frequency or voltage the inverter measures. Zero import
  alone is not treated as an outage.
- **D1 instead of KV.** KV is eventually consistent, so a cron run could read an old "power
  is on" flag and repeat a notification.
- **Nothing is guessed.** Old data gives no forecast, an outage outside the schedule gets no
  invented return time, and a schedule the parser does not understand counts as a failure.
- **Alerts do not flap.** Low battery re-arms 5% above the threshold; high load repeats after
  20 minutes at the earliest and only if the load dropped in between.

<details>
<summary><b>Mini App security</b></summary>

The page at `/app` is public but holds no data. Every request to `/api/` carries the
`initData` that Telegram gave the page. The Worker checks its HMAC signature with the bot
token, rejects data older than 24 hours and answers only users from `ALLOWED_CHAT_IDS`. This
happens before the database or Deye Cloud is touched. The webhook is protected by Telegram's
secret token header.

</details>

<details>
<summary><b>Data sources</b></summary>

**Deye Cloud** refreshes its data every 1–5 minutes. All callers share a 60-second cache to
save the [API quota](https://developer.deyecloud.com/best-practices).

| Endpoint | Used for |
|---|---|
| `POST /account/token` | access token (the password is sent sha256-hashed) |
| `POST /station/list`, `/station/device` | station id and inverter serial number, once |
| `POST /station/latest` | battery, load, grid import |
| `POST /device/latest` | grid frequency and voltage, UPS load |

**Outage schedule**, checked every 10 minutes at most:

1. [poweron.loe.lviv.ua](https://poweron.loe.lviv.ua/) backend by Lvivoblenergo: official,
   but undocumented.
2. [OE_OUTAGE_DATA](https://github.com/yaroslav2901/OE_OUTAGE_DATA), a volunteer mirror, when
   the first one fails.

If both fail, the last saved schedule is shown with a warning.

</details>

## Setup

### 1. Get the keys

- **Deye Cloud:** sign in at [developer.deyecloud.com](https://developer.deyecloud.com),
  open **Application**, create one in the data center of your account (Europe for Ukraine and
  the EU) and copy the **AppID** and **AppSecret**.
- **Telegram:** create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
  [@userinfobot](https://t.me/userinfobot) tells you your numeric id.

### 2. Configure

```bash
git clone https://github.com/bbrokersha/deye-bot.git
cd deye-bot
cp .env.example .env    # then fill it in; .env is never committed
```

Required: `TELEGRAM_BOT_TOKEN`, `DEYE_APP_ID`, `DEYE_APP_SECRET`, `DEYE_EMAIL`,
`DEYE_PASSWORD`, `ALLOWED_CHAT_IDS`.

<details>
<summary><b>Optional settings</b></summary>

The Python version reads all of them from `.env`. For the Worker they live in `[vars]` of
[worker/wrangler.toml](worker/wrangler.toml), except the two `OUTAGE_` ones, which are
uploaded from `.env` so your group is not published.

| Variable | Default | Meaning |
|---|---|---|
| `OUTAGE_GROUP` | off | Lvivoblenergo outage group, `1.1` to `6.2` |
| `OUTAGE_NOTIFY_BEFORE_MIN` | `30` | reminder before a planned switch, minutes |
| `BATTERY_CAPACITY_KWH` | `5.12` | battery capacity |
| `BATTERY_MIN_SOC` | `20` | charge at which the inverter shuts down (its "Shutdown %") |
| `BATTERY_EFFICIENCY` | `0.9` | share of the battery energy that reaches the load |
| `LOW_BATTERY_THRESHOLD` | `30` | low battery alert, % |
| `HIGH_LOAD_W` | `2000` | high load alert during an outage, W |
| `STALE_ALERT_MINUTES` | `15` | "no data from the inverter" alert |
| `LIVE_MAX_MINUTES` | `120` | `/live` switches itself off after this |
| `DEYE_BASE_URL` | Europe | API address of your region |
| `TZ_NAME` | `Europe/Kyiv` | time zone |
| `GRID_SIGNAL_KEY`, `UPS_LOAD_KEY` | auto | exact measure point keys, see below |
| `MONITOR_EVERY_MINUTES` | `3` | check interval, Worker only |
| `MONITOR_INTERVAL_SECONDS` | `180` | check interval, Python only |
| `LOG_LEVEL` | `INFO` | Python only |

If grid state or UPS load is not detected, run `python -m deye_bot.probe` (after the Python
setup below). It prints what your inverter reports, with personal data masked. Put the exact
keys into `GRID_SIGNAL_KEY` and `UPS_LOAD_KEY`.

</details>

### 3. Deploy to Cloudflare Workers

Needs Node.js 20+ and a free Cloudflare account.

```bash
cd worker
npm install
npx wrangler login
npm run deploy          # creates the D1 database, prints the Worker URL
npm run secrets         # uploads the secrets from ../.env
npm run webhook https://deye-bot.<your-subdomain>.workers.dev
```

Send `/start` to the bot and open **📱 Панель**. The Mini App needs no registration in
BotFather; its button works in private chats, not in groups.

Later, `npm run deploy` is enough to update. `npx wrangler tail` shows live logs and
`npm run webhook info` the webhook status.

<details>
<summary><b>Or run the Python version</b></summary>

If the Worker was used before, run `npm run webhook delete` in `worker/` first.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python deye_bot/main.py
```

`.venv/bin/python -m deye_bot.setup_env` is an interactive way to fill in `.env`.

To keep it running on [PythonAnywhere](https://www.pythonanywhere.com) (always-on tasks need
a paid account), clone the repository there, create the virtualenv and `.env` the same way,
and add an always-on task:

```
/home/<user>/deye-bot/.venv/bin/python /home/<user>/deye-bot/deye_bot/main.py
```

After `git pull`, restart the task. State is kept in `data/state.json`, logs in
`logs/bot.log`, so a restart neither repeats nor loses notifications.

</details>

## Tests

```bash
# Python
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest

# Worker
cd worker && npm test && npm run typecheck
```

Deye Cloud and Telegram are faked. Schedule parsers run on saved real responses shared by both
versions, and the Worker tests follow a setting from the signed Mini App request through the
database and cron to the Telegram message. GitHub Actions runs everything on each push.

<details>
<summary><b>Project structure</b></summary>

```
worker/                 Cloudflare Workers version
  src/index.ts          webhook, Mini App and cron entry points
  src/app.html          Mini App page, no build step
  src/webapp.ts         Mini App API: signature check, data, settings
  src/monitor.ts        notifications and /live
  src/forecast.ts       battery forecast and the high-load rule
  src/outage.ts         outage schedule: sources, parsers, time math
  src/deye.ts           Deye Cloud client
  src/state.ts          state in D1
  src/handlers.ts       commands and the whitelist
  src/format.ts         message texts

deye_bot/               Python version, split the same way
tests/                  Python tests and shared schedule fixtures
```

</details>

## Limitations

- The outage schedule covers only Lvivoblenergo and only planned outages. Its API is
  undocumented and may change.
- Data is a few minutes old, so a short peak such as a kettle can be missed.
- If the router or the inverter's Wi-Fi logger loses power, the cloud gets no data. The bot
  then reports missing data, not an outage. Power the router from the inverter.
- The forecast is an estimate based on the recent load.

## Acknowledgements

[hass-deyecloud](https://github.com/heavenknows1978/hass-deyecloud) helped to confirm how the
Deye Cloud OpenAPI behaves in practice.

## License

[MIT](LICENSE)
