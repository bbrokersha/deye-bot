"""Interactive `.env` setup: `python -m deye_bot.setup_env`.

Asks for each setting in the terminal; secrets are typed hidden. Press Enter
to keep the current value. Other lines in `.env` are preserved.
"""

from __future__ import annotations

import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import getpass  # noqa: E402
import os  # noqa: E402

from deye_bot.config import DEFAULT_BASE_URL, PROJECT_ROOT  # noqa: E402

ENV_PATH = PROJECT_ROOT / ".env"
EXAMPLE_PATH = PROJECT_ROOT / ".env.example"

# (key, prompt, secret, default)
FIELDS = [
    ("TELEGRAM_BOT_TOKEN", "Telegram bot token from @BotFather", True, None),
    ("ALLOWED_CHAT_IDS", "Your Telegram chat id (several: comma-separated)", False, None),
    ("DEYE_APP_ID", "Deye Cloud AppID", False, None),
    ("DEYE_APP_SECRET", "Deye Cloud AppSecret", True, None),
    ("DEYE_EMAIL", "Deye Cloud account email", False, None),
    ("DEYE_PASSWORD", "Deye Cloud account password", True, None),
    ("DEYE_BASE_URL", "Deye Cloud API base URL", False, DEFAULT_BASE_URL),
    ("BATTERY_CAPACITY_KWH", "Battery capacity, kWh", False, "5.12"),
    ("LOW_BATTERY_THRESHOLD", "Low battery alert threshold, %", False, "30"),
    ("OUTAGE_GROUP", "Outage group in Lviv region, e.g. 3.1 (Enter to skip)", False, None),
]
OPTIONAL = {"OUTAGE_GROUP"}
PLACEHOLDERS = {"replace-me", "123456789:replace-me", "you@example.com", "123456789"}


def read_lines(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def current_values(lines: list[str]) -> dict[str, str]:
    values = {}
    for line in lines:
        if "=" in line and not line.lstrip().startswith("#"):
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def ask(key: str, prompt: str, secret: bool, current: str | None) -> str:
    has_value = bool(current) and current not in PLACEHOLDERS
    hint = ("set, Enter to keep" if secret else current) if has_value else None
    label = f"{prompt} [{hint}]: " if hint else f"{prompt}: "
    while True:
        value = (getpass.getpass(label) if secret else input(label)).strip()
        if value:
            return value
        if has_value:
            return current  # type: ignore[return-value]
        if key in OPTIONAL:
            return ""
        print(f"  {key} is required.")


def main() -> None:
    lines = read_lines(ENV_PATH) or read_lines(EXAMPLE_PATH)
    values = current_values(lines)
    print(f"Writing {ENV_PATH}\nSecrets are not shown while typing.\n")

    answers = {}
    for key, prompt, secret, default in FIELDS:
        answers[key] = ask(key, prompt, secret, values.get(key) or default)

    # Replace existing keys in place, append missing ones, keep everything else.
    out, done = [], set()
    for line in lines:
        key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
        if key in answers:
            out.append(f"{key}={answers[key]}")
            done.add(key)
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in answers.items() if k not in done]

    ENV_PATH.write_text("\n".join(out) + "\n", encoding="utf-8")
    os.chmod(ENV_PATH, 0o600)  # readable only by you
    print("\nSaved. Next: python -m deye_bot.probe > probe.txt")


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nCancelled, .env was not changed.")
