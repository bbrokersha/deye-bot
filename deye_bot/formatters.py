"""Message texts (Ukrainian, Telegram HTML)."""

from __future__ import annotations

import html
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from deye_bot import metrics
from deye_bot.config import Settings
from deye_bot.deye_client import (
    DataPoint,
    DeyeApiError,
    DeyeAuthError,
    DeyeError,
    DeyeUnavailableError,
    Snapshot,
)
from deye_bot.outage_schedule import LOE, MIRROR, Outage, Schedule, Slot, local_date, power_expected, upcoming

# Cloud data older than this is flagged as stale in every message.
STALE_AFTER_MIN = 15

MAIN_MENU_TEXT = "☀️ <b>Моніторинг інвертора Deye</b>\n\nОберіть, що показати:"

HELP_TEXT = (
    "☀️ <b>Моніторинг інвертора Deye</b>\n\n"
    "/start — головне меню\n"
    "/battery — батарея\n"
    "/grid — мережа\n"
    "/load — навантаження\n"
    "/all — зведення\n"
    "/schedule — графік планових відключень\n"
    "/live — повідомлення, що оновлюється щохвилини\n"
    "/stop — вимкнути /live\n"
    "/threshold 25 — поріг сповіщення про низький заряд\n\n"
    "Сповіщення приходять самі: коли зникає чи з'являється світло, "
    "коли батарея сідає нижче порога і коли від інвертора довго немає даних."
)


@dataclass(frozen=True)
class DisplayOptions:
    capacity_kwh: float
    tz: ZoneInfo
    grid_signal_key: str | None = None
    ups_load_key: str | None = None
    outage_group: str | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> DisplayOptions:
        return cls(
            capacity_kwh=settings.battery_capacity_kwh,
            tz=settings.timezone,
            grid_signal_key=settings.grid_signal_key,
            ups_load_key=settings.ups_load_key,
            outage_group=settings.outage_group,
        )


# --------------------------------------------------------------------------- #
# Formatting helpers
# --------------------------------------------------------------------------- #


def _decimal(value: float, digits: int) -> str:
    """Ukrainian decimal comma: 1.25 -> "1,25"."""
    return f"{value:.{digits}f}".replace(".", ",")


def format_power(watts: float | None) -> str:
    if watts is None:
        return "н/д"
    watts = abs(watts)
    if watts >= 1000:
        return f"{_decimal(watts / 1000, 2)} кВт"
    return f"{watts:.0f} Вт"


def format_duration(hours: float) -> str:
    if hours >= 48:
        return "понад 2 доби"
    total_min = int(round(hours * 60))
    h, m = divmod(total_min, 60)
    if h == 0:
        return f"{max(m, 1)} хв"
    if m == 0:
        return f"{h} год"
    return f"{h} год {m} хв"


def battery_bar(soc: float, segments: int = 10) -> str:
    filled = int(round(max(0.0, min(soc, 100.0)) / 100 * segments))
    return "▰" * filled + "▱" * (segments - filled)


def format_age(minutes: int) -> str:
    if minutes < 1:
        return "щойно"
    if minutes < 60:
        return f"{minutes} хв тому"
    h, m = divmod(minutes, 60)
    if h < 24:
        return f"{h} год {m} хв тому" if m else f"{h} год тому"
    return f"{h // 24} дн тому"


def format_clock(moment: datetime, tz: ZoneInfo, now: datetime | None = None) -> str:
    """"14:32" for today, "06.12 14:32" otherwise."""
    now = now or datetime.now(timezone.utc)
    local = moment.astimezone(tz)
    if local.date() == now.astimezone(tz).date():
        return local.strftime("%H:%M")
    return local.strftime("%d.%m %H:%M")


def minutes_since(moment: datetime, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    return max(0, int((now - moment).total_seconds() // 60))


def format_freshness(updated_at: datetime | None, tz: ZoneInfo, now: datetime | None = None) -> str:
    """Footer telling when the cloud last received data from the inverter."""
    if updated_at is None:
        return "🕒 Час оновлення в хмарі невідомий"
    minutes = minutes_since(updated_at, now)
    line = f"🕒 Дані з хмари: {format_clock(updated_at, tz, now)} ({format_age(minutes)})"
    if minutes >= STALE_AFTER_MIN:
        line += "\n⚠️ Дані застаріли: інвертор давно не надсилав оновлень"
    return line


def format_point(point: DataPoint) -> str:
    units = {"hz": "Гц", "v": "В", "w": "Вт", "kw": "кВт"}
    unit = units.get((point.unit or "").strip().lower(), point.unit or "")
    value = point.number
    digits = 2 if unit == "Гц" else 1
    shown = _decimal(value, digits) if value is not None else point.value
    return f"{shown} {unit}".strip()


def grid_label(status: metrics.GridStatus) -> str:
    return {"on": "✅ є", "off": "❌ немає", "unknown": "❔ невідомо"}[status.state]


def battery_summary(snapshot: Snapshot, opts: DisplayOptions) -> str:
    """One line: "76%, 🔻 розряд 410 Вт, ~9 год 30 хв"."""
    soc = snapshot.battery_soc
    parts = [f"<b>{soc:.0f}%</b>" if soc is not None else "н/д"]
    flow = metrics.battery_flow(snapshot)
    if flow.state == "charging":
        parts.append(f"🔌 заряд {format_power(flow.power_w)}")
    elif flow.state == "discharging":
        parts.append(f"🔻 розряд {format_power(flow.power_w)}")
        if soc is not None:
            hours = metrics.hours_until_empty(soc, opts.capacity_kwh, flow.power_w)
            if hours is not None:
                parts.append(f"~{format_duration(hours)}")
    elif flow.state == "idle":
        parts.append("⏸ без змін")
    return ", ".join(parts)


# --------------------------------------------------------------------------- #
# Screens
# --------------------------------------------------------------------------- #


def render_battery(snapshot: Snapshot, opts: DisplayOptions, now: datetime | None = None) -> str:
    lines = ["🔋 <b>Батарея</b>", ""]
    soc = snapshot.battery_soc

    if soc is None:
        lines.append("Заряд: н/д")
    else:
        lines.append(f"Заряд: <b>{soc:.0f}%</b>  {battery_bar(soc)}")

    flow = metrics.battery_flow(snapshot)
    if flow.state == "charging":
        lines.append(f"Стан: 🔌 заряджається, <b>{format_power(flow.power_w)}</b>")
        if soc is not None and soc < 100:
            hours = metrics.hours_until_full(soc, opts.capacity_kwh, flow.power_w)
            if hours is not None:
                lines.append(f"До повного заряду: ~{format_duration(hours)}")
    elif flow.state == "discharging":
        lines.append(f"Стан: 🔻 розряджається, <b>{format_power(flow.power_w)}</b>")
        if soc is not None:
            hours = metrics.hours_until_empty(soc, opts.capacity_kwh, flow.power_w)
            if hours is not None:
                lines.append(f"Вистачить на: <b>~{format_duration(hours)}</b> за поточного споживання")
    elif flow.state == "idle":
        lines.append("Стан: ⏸ не заряджається і не розряджається")
    else:
        lines.append("Стан: н/д")

    if soc is not None:
        lines.append(
            f"Енергії в батареї: ~{_decimal(metrics.stored_energy_kwh(soc, opts.capacity_kwh), 2)} "
            f"з {_decimal(opts.capacity_kwh, 2)} кВт·год"
        )

    lines += ["", format_freshness(snapshot.updated_at, opts.tz, now)]
    return "\n".join(lines)


def render_grid(snapshot: Snapshot, opts: DisplayOptions, now: datetime | None = None) -> str:
    status = metrics.grid_status(snapshot, opts.grid_signal_key)
    lines = ["⚡ <b>Мережа</b>", "", f"Світло: <b>{grid_label(status)}</b>"]
    if status.point is not None:
        unit = (status.point.unit or "").strip().lower()
        label = {"hz": "Частота мережі", "v": "Напруга мережі"}.get(unit)
        label = label or f"Показник інвертора «{html.escape(status.point.key)}»"
        lines.append(f"{label}: {format_point(status.point)}")
    lines.append(f"Беремо з мережі: <b>{format_power(metrics.grid_import_watts(snapshot))}</b>")
    if status.state == "unknown":
        lines += [
            "",
            "ℹ️ Інвертор не передає напругу чи частоту мережі, а з мережі зараз "
            "нічого не береться, тому наявність світла визначити не вдалося.",
        ]
    lines += ["", format_freshness(snapshot.updated_at, opts.tz, now)]
    return "\n".join(lines)


def render_load(snapshot: Snapshot, opts: DisplayOptions, now: datetime | None = None) -> str:
    lines = [
        "🏠 <b>Навантаження</b>",
        "",
        f"Споживання будинку: <b>{format_power(snapshot.consumption_power)}</b>",
    ]
    ups = metrics.ups_load_watts(snapshot, opts.ups_load_key)
    lines.append(f"З них UPS/backup-вихід: {format_power(ups)}")

    sources = []
    grid_in = metrics.grid_import_watts(snapshot)
    if (grid_in or 0) > metrics.IDLE_POWER_W:
        sources.append(f"• мережа: {format_power(grid_in)}")
    flow = metrics.battery_flow(snapshot)
    if flow.state == "discharging":
        sources.append(f"• батарея: {format_power(flow.power_w)}")
    if (snapshot.generation_power or 0) > metrics.IDLE_POWER_W:
        sources.append(f"• сонце: {format_power(snapshot.generation_power)}")
    if sources:
        lines += ["", "Звідки енергія:", *sources]

    lines += ["", format_freshness(snapshot.updated_at, opts.tz, now)]
    return "\n".join(lines)


def render_all(
    snapshot: Snapshot, opts: DisplayOptions, now: datetime | None = None, schedule: Schedule | None = None
) -> str:
    status = metrics.grid_status(snapshot, opts.grid_signal_key)
    ups = metrics.ups_load_watts(snapshot, opts.ups_load_key)
    load = f"<b>{format_power(snapshot.consumption_power)}</b>"
    if ups is not None:
        load += f" (UPS {format_power(ups)})"

    lines = [
        "📊 <b>Зведення</b>",
        "",
        f"⚡ Світло: <b>{grid_label(status)}</b>",
        f"🔋 Батарея: {battery_summary(snapshot, opts)}",
        f"🏠 Будинок: {load}",
        f"🔌 З мережі: {format_power(metrics.grid_import_watts(snapshot))}",
    ]
    if (snapshot.generation_power or 0) > metrics.IDLE_POWER_W:
        lines.append(f"☀️ Сонце: {format_power(snapshot.generation_power)}")
    if opts.outage_group:
        moment = now or datetime.now(timezone.utc)
        lines.append(f"🗓 {next_outage_line(schedule, opts, moment)}")
        if status.state == "off" and power_expected(schedule, opts.tz, snapshot.updated_at or moment):
            lines.append(OFF_SCHEDULE)
    lines += ["", format_freshness(snapshot.updated_at, opts.tz, now)]
    return "\n".join(lines)


VIEWS = {
    "battery": render_battery,
    "grid": render_grid,
    "load": render_load,
    "all": render_all,
}


def render_live(
    snapshot: Snapshot, opts: DisplayOptions, now: datetime | None = None, schedule: Schedule | None = None
) -> str:
    return render_all(snapshot, opts, now, schedule) + "\n\n🔴 Live: оновлюється щохвилини. Зупинити: /stop"


# --------------------------------------------------------------------------- #
# Outage schedule
# --------------------------------------------------------------------------- #

OFF_SCHEDULE = "⚠️ <b>Відключення не за графіком</b>"

SOURCE_NAMES = {
    LOE: "Львівобленерго (офіційне)",
    MIRROR: "OE_OUTAGE_DATA (запасне, неофіційне)",
}


def _hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _slot_text(slot: Slot) -> str:
    return f"з {_hhmm(slot[0])} до {_hhmm(slot[1])}"


def _slots_text(slots: tuple[Slot, ...]) -> str:
    return ", ".join(map(_slot_text, slots)) if slots else "без відключень"


def _until(moment: datetime, now: datetime) -> str:
    return format_duration((moment - now).total_seconds() / 3600)


def _day_name(day: date, opts: DisplayOptions, now: datetime) -> str:
    today = local_date(now, opts.tz)
    if day == today:
        return "сьогодні"
    return "завтра" if day == today + timedelta(days=1) else f"{day:%d.%m}"


def _clock_with_day(moment: datetime, opts: DisplayOptions, now: datetime) -> str:
    """"16:00" or "завтра о 06:00"."""
    time = format_clock(moment, opts.tz, moment)
    name = _day_name(local_date(moment, opts.tz), opts, now)
    return time if name == "сьогодні" else f"{name} о {time}"


def next_outage_line(schedule: Schedule | None, opts: DisplayOptions, now: datetime) -> str:
    """The line for "📊 Все"."""
    today = local_date(now, opts.tz)
    current, following = upcoming(schedule, opts.tz, now) if schedule else (None, None)
    if schedule is None or (today not in schedule.days and following is None):
        return "Наступне відключення: немає даних графіка"
    saved = " (збережений графік)" if schedule.failed else ""
    if current:
        return f"Планове відключення до {_clock_with_day(current.end, opts, now)} (ще {_until(current.end, now)}){saved}"
    if following:
        start = following.start
        return f"Наступне відключення: <b>{_clock_with_day(start, opts, now)}</b> (через {_until(start, now)}){saved}"
    both = today + timedelta(days=1) in schedule.days
    return f"Наступне відключення: {'сьогодні й завтра' if both else 'сьогодні'} не заплановано{saved}"


def render_schedule(
    schedule: Schedule, opts: DisplayOptions, now: datetime | None = None, off_schedule: bool = False
) -> str:
    now = now or datetime.now(timezone.utc)
    today = local_date(now, opts.tz)
    lines = [f"🗓 <b>Графік відключень, черга {schedule.group}</b>"]
    if off_schedule:
        lines += ["", f"{OFF_SCHEDULE}: світло зараз мало б бути"]

    shown = []
    for title, day in (("Сьогодні", today), ("Завтра", today + timedelta(days=1))):
        item = schedule.days.get(day)
        as_of = f", станом на {format_clock(item.as_of, opts.tz, now)}" if item and item.as_of else ""
        lines += ["", f"<b>{title}, {day:%d.%m}</b>{as_of}"]
        if item is None:
            lines.append("Немає даних" if day == today else "Ще не опубліковано, зазвичай з'являється ввечері")
            continue
        shown.append(item)
        if not item.slots:
            lines.append("✅ Відключень не заплановано")
        lines += [f"• {_slot_text(s)} ({format_duration((s[1] - s[0]) / 60)})" for s in item.slots]

    current, following = upcoming(schedule, opts.tz, now)
    if current:
        lines += ["", f"⏳ До увімкнення: <b>{_until(current.end, now)}</b> ({_clock_with_day(current.end, opts, now)})"]
    elif following:
        start = following.start
        lines += ["", f"⏳ До відключення: <b>{_until(start, now)}</b> ({_clock_with_day(start, opts, now)})"]

    lines.append("")
    if shown:
        names = dict.fromkeys(SOURCE_NAMES.get(item.source, item.source) for item in shown)
        lines.append(f"📡 Джерело: {', '.join(names)}")
    if schedule.checked_at:
        age = format_age(minutes_since(schedule.checked_at, now))
        lines.append(f"🕒 Перевірено: {format_clock(schedule.checked_at, opts.tz, now)} ({age})")
    if schedule.failed:
        lines.append("⚠️ Джерела зараз недоступні, показано останній збережений графік")
    elif schedule.checked_via == MIRROR:
        lines.append("⚠️ Львівобленерго не відповідає, перевірено за запасним джерелом")
    return "\n".join(lines).rstrip()


def _notify_source(schedule: Schedule, day: date, opts: DisplayOptions, now: datetime) -> str:
    item = schedule.days.get(day)
    if item is None:
        return ""
    as_of = f", станом на {format_clock(item.as_of, opts.tz, now)}" if item.as_of else ""
    saved = "\n⚠️ Джерела недоступні, це збережений графік" if schedule.failed else ""
    return f"\n📡 {SOURCE_NAMES.get(item.source, item.source)}{as_of}{saved}"


def notify_before_off(schedule: Schedule, outage: Outage, opts: DisplayOptions, now: datetime) -> str:
    return (
        f"⏳ <b>Через {_until(outage.start, now)} планове відключення</b>\n"
        f"З {_clock_with_day(outage.start, opts, now)} до {_clock_with_day(outage.end, opts, now)}, "
        f"черга {schedule.group}" + _notify_source(schedule, local_date(outage.start, opts.tz), opts, now)
    )


def notify_before_on(schedule: Schedule, outage: Outage, opts: DisplayOptions, now: datetime) -> str:
    last_day = local_date(outage.end - timedelta(seconds=1), opts.tz)
    return (
        f"💡 <b>Через {_until(outage.end, now)} планове увімкнення</b>\n"
        f"За графіком світло має з'явитися о {format_clock(outage.end, opts.tz, outage.end)}, "
        f"черга {schedule.group}" + _notify_source(schedule, last_day, opts, now)
    )


def notify_schedule(
    schedule: Schedule, day: date, before: tuple[Slot, ...] | None, opts: DisplayOptions, now: datetime
) -> str:
    """A new schedule (`before` is None) or a changed one."""
    name = _day_name(day, opts, now)
    slots = _slots_text(schedule.days[day].slots)
    if before is None:
        text = f"🗓 <b>Графік на {name}, {day:%d.%m}</b>, черга {schedule.group}\n{slots[0].upper()}{slots[1:]}"
    else:
        text = (
            f"🔄 <b>Графік на {name} змінився</b>, черга {schedule.group}\n"
            f"Було: {_slots_text(before)}\nСтало: <b>{slots}</b>"
        )
    return text + _notify_source(schedule, day, opts, now)


def notify_off_schedule(since: datetime | None, opts: DisplayOptions, now: datetime) -> str:
    start = f" з {format_clock(since, opts.tz, now)}" if since else ""
    return f"{OFF_SCHEDULE}\nЗа графіком світло має бути, але мережі немає{start}"


# --------------------------------------------------------------------------- #
# Notifications
# --------------------------------------------------------------------------- #


def notify_grid_off(snapshot: Snapshot, opts: DisplayOptions, at: datetime, off_schedule: bool = False) -> str:
    return (
        f"🔴 <b>Світло зникло</b> о {format_clock(at, opts.tz)}\n"
        + (f"{OFF_SCHEDULE}\n" if off_schedule else "") +
        f"🔋 Батарея: {battery_summary(snapshot, opts)}"
    )


def notify_grid_on(
    snapshot: Snapshot, opts: DisplayOptions, at: datetime, off_since: datetime | None
) -> str:
    text = f"🟢 <b>Світло з'явилося</b> о {format_clock(at, opts.tz)}"
    if off_since is not None and at > off_since:
        hours = (at - off_since).total_seconds() / 3600
        text += f"\nНе було: {format_duration(hours)}"
    return text + f"\n🔋 Батарея: {battery_summary(snapshot, opts)}"


def notify_low_battery(snapshot: Snapshot, opts: DisplayOptions, threshold: int) -> str:
    return (
        f"🪫 <b>Батарея нижче {threshold}%</b>\n"
        f"🔋 {battery_summary(snapshot, opts)}"
    )


def notify_stale(last_update: datetime, opts: DisplayOptions, now: datetime | None = None) -> str:
    return (
        f"⚠️ <b>Немає даних від інвертора</b> вже {minutes_since(last_update, now)} хв "
        f"(останні о {format_clock(last_update, opts.tz, now)}).\n"
        "Можливо, зник інтернет або живлення роутера чи логера."
    )


def notify_data_back(snapshot: Snapshot, opts: DisplayOptions) -> str:
    return f"✅ <b>Дані від інвертора знову надходять</b>\n🔋 Батарея: {battery_summary(snapshot, opts)}"


def render_error(exc: Exception) -> str:
    """User-facing text for an error. Details go to the log, not to the chat."""
    if isinstance(exc, DeyeAuthError):
        return (
            "🔑 Не вдалося увійти в Deye Cloud.\n"
            "Перевірте DEYE_APP_ID, DEYE_APP_SECRET, email і пароль у файлі .env."
        )
    if isinstance(exc, DeyeUnavailableError):
        return "📡 Deye Cloud зараз недоступний. Спробуйте трохи пізніше."
    if isinstance(exc, DeyeApiError):
        return "⚠️ Deye Cloud повернув помилку. Спробуйте трохи пізніше."
    if isinstance(exc, DeyeError):
        return "⚠️ Не вдалося отримати дані з Deye Cloud."
    return "⚠️ Сталася неочікувана помилка. Деталі записані в лог."
