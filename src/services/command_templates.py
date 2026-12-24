"""CLI-style Telegram command parser, dynamic template resolver, and /help generator."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Optional

from src.models import CalendarEvent, CommandTemplate, ReceiptDesignConfig, TaskItem, WeatherData
from src.services.weather import fetch_weather_for_query

if TYPE_CHECKING:
    from src.services.scheduler import DeskController

_DAYS_RE = re.compile(r"^(\d{1,2})d?$")
_KV_RE = re.compile(r"^([a-zA-Z_][a-zA-Z0-9_-]*)=(.*)$")
_BLOCK_RE = re.compile(r"^\{\{\s*([a-zA-Z_][a-zA-Z0-9_]*)(.*?)\s*\}\}$")
_PLACEHOLDER_RE = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_-]*)\}")


@dataclass
class ParsedCommandArgs:
    values: dict[str, str]
    positionals: list[str]
    raw_args: str


@dataclass
class TemplateRenderContext:
    template: CommandTemplate
    values: dict[str, str]
    weather_blocks: dict[str, Optional[WeatherData]]
    reminders_blocks: dict[str, tuple[str, list[TaskItem]]]
    calendar_blocks: dict[str, tuple[str, list[CalendarEvent]]]
    weather_graph_blocks: dict[str, Optional[WeatherData]] = field(default_factory=dict)
    block_options: dict[str, dict[str, str]] = field(default_factory=dict)
    date_format: str = "%A, %d %b %Y · %H:%M"
    checkbox_style: Optional[str] = None
    show_footer_timestamp: bool = False


def parse_bool_attr(val: Optional[str], default: bool = True) -> bool:
    if val is None or val == "":
        return default
    low = str(val).strip().lower()
    if low in ("0", "false", "no", "off", "none"):
        return False
    if low in ("1", "true", "yes", "on"):
        return True
    return default


def safe_strftime(dt: datetime, fmt: str, fallback: str = "%A, %d %b %Y") -> str:
    try:
        return dt.strftime(fmt or fallback)
    except (ValueError, TypeError):
        return dt.strftime(fallback)


def slice_weather_days(weather: WeatherData, days: int) -> WeatherData:
    if len(weather.forecast) <= days:
        return weather
    return weather.model_copy(update={"forecast": list(weather.forecast[:days])})


def morning_config_to_template(design: ReceiptDesignConfig) -> CommandTemplate:
    """Convert a ReceiptDesignConfig into a CommandTemplate for unified rendering."""
    return CommandTemplate(
        id="morning-briefing",
        command="morning",
        name="Good Morning Briefing",
        description="Scheduled daily morning briefing receipt.",
        usage="/morning",
        enabled=True,
        header_title=design.header_title,
        header_subtitle=design.header_subtitle,
        show_date=design.show_date,
        divider_style=design.divider_style,
        font_scale=design.font_scale,
        footer_text=design.footer_text,
        parameters=[],
        body=design.body or "",
    )


def split_cli_tokens(raw_args: str) -> list[str]:
    text = (raw_args or "").strip()
    if not text:
        return []
    try:
        return shlex.split(text)
    except ValueError:
        # Unclosed quote fallback
        return text.split()


def parse_cli_arguments(
    template: CommandTemplate,
    raw_args: str,
    sender: str = "Web UI",
    now: Optional[datetime] = None,
) -> ParsedCommandArgs:
    """Parse CLI-like arguments (--flag val, -f val, key=val, shortcuts, positionals)."""
    now = now or datetime.now()
    tokens = split_cli_tokens(raw_args)

    param_names = {p.name.lower(): p.name for p in template.parameters}
    short_map = {p.short.lower(): p.name for p in template.parameters if p.short.strip()}
    values: dict[str, str] = {p.name: p.default for p in template.parameters}
    explicitly_set: set[str] = set()
    positionals: list[str] = []

    # Keyword aliases that feel natural when typing on a phone (e.g. "/weather location Munich")
    keyword_aliases: dict[str, str] = {}
    for pname_lower, canonical in param_names.items():
        if pname_lower not in ("message", "text", "caption"):
            keyword_aliases[pname_lower] = canonical
    if "location" in param_names:
        keyword_aliases["loc"] = param_names["location"]
        keyword_aliases["city"] = param_names["location"]
        keyword_aliases["in"] = param_names["location"]

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()

        # --key=value or --key value
        if tok.startswith("--") and len(tok) > 2:
            body = tok[2:]
            if "=" in body:
                k, v = body.split("=", 1)
                canonical = param_names.get(k.lower(), k.lower())
                values[canonical] = v
                explicitly_set.add(canonical)
                i += 1
            else:
                canonical = param_names.get(body.lower(), body.lower())
                if i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
                    values[canonical] = tokens[i + 1]
                    explicitly_set.add(canonical)
                    i += 2
                else:
                    values[canonical] = "true"
                    explicitly_set.add(canonical)
                    i += 1
            continue

        # -k value or -k=value
        if tok.startswith("-") and len(tok) >= 2 and not _DAYS_RE.match(tok[1:]):
            body = tok[1:]
            if "=" in body:
                k, v = body.split("=", 1)
                canonical = short_map.get(k.lower(), k.lower())
                values[canonical] = v
                explicitly_set.add(canonical)
                i += 1
            else:
                canonical = short_map.get(body.lower(), body.lower())
                if i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
                    values[canonical] = tokens[i + 1]
                    explicitly_set.add(canonical)
                    i += 2
                else:
                    values[canonical] = "true"
                    explicitly_set.add(canonical)
                    i += 1
            continue

        # key=value
        kv_match = _KV_RE.match(tok)
        if kv_match:
            k, v = kv_match.group(1), kv_match.group(2)
            canonical = param_names.get(k.lower(), k.lower())
            values[canonical] = v
            explicitly_set.add(canonical)
            i += 1
            continue

        # Natural keyword syntax like "location New York"
        if low in keyword_aliases and i + 1 < len(tokens) and not tokens[i + 1].startswith("-"):
            canonical = keyword_aliases[low]
            if canonical.lower() == "location":
                parts = []
                i += 1
                while i < len(tokens):
                    nxt = tokens[i]
                    nxt_low = nxt.lower()
                    if nxt.startswith("-") or nxt_low in ("week", "today", "tomorrow") or _DAYS_RE.match(nxt_low):
                        break
                    if nxt_low in keyword_aliases or _KV_RE.match(nxt):
                        break
                    parts.append(nxt)
                    i += 1
                if parts:
                    values[canonical] = " ".join(parts)
                    explicitly_set.add(canonical)
                continue
            else:
                values[canonical] = tokens[i + 1]
                explicitly_set.add(canonical)
                i += 2
                continue

        # Intuitive shortcuts when template accepts days / day
        if "days" in param_names:
            days_key = param_names["days"]
            if low in ("week", "7d"):
                values[days_key] = "7"
                explicitly_set.add(days_key)
                i += 1
                continue
            if low == "today":
                values[days_key] = "1"
                explicitly_set.add(days_key)
                if "day" in param_names:
                    values[param_names["day"]] = "today"
                    explicitly_set.add(param_names["day"])
                i += 1
                continue
            if low in ("tomorrow", "tmrw", "tmw") and "day" in param_names:
                values[param_names["day"]] = "tomorrow"
                explicitly_set.add(param_names["day"])
                i += 1
                continue
            m_days = _DAYS_RE.match(low)
            if m_days and days_key not in explicitly_set:
                values[days_key] = m_days.group(1)
                explicitly_set.add(days_key)
                i += 1
                continue

        if "day" in param_names and low in ("today", "tomorrow", "tmrw", "tmw", "all", "week"):
            day_key = param_names["day"]
            values[day_key] = "tomorrow" if low in ("tmrw", "tmw") else low
            explicitly_set.add(day_key)
            i += 1
            continue

        # Intuitive shortcuts for maze templates (shape & difficulty)
        if "shape" in param_names and low in (
            "square", "sq", "rect", "round", "circle", "circular", "polar",
            "free", "freeform", "organic", "random", "blob", "diamond", "hex", "hexagon",
        ):
            shape_key = param_names["shape"]
            values[shape_key] = low
            explicitly_set.add(shape_key)
            i += 1
            continue

        if "difficulty" in param_names and low in (
            "easy", "simple", "low", "medium", "med", "normal",
            "hard", "high", "difficult", "expert", "extreme", "insane",
        ):
            diff_key = param_names["difficulty"]
            values[diff_key] = low
            explicitly_set.add(diff_key)
            i += 1
            continue

        positionals.append(tok)
        i += 1

    # Assign remaining positional arguments
    joined_pos = " ".join(positionals).strip()
    values["args"] = joined_pos
    for idx, pval in enumerate(positionals, start=1):
        values[f"arg{idx}"] = pval

    if joined_pos:
        # Prefer free-text parameters first, otherwise first unset declared parameter
        preferred = ("message", "text", "caption", "location", "query")
        assigned = False
        for pref in preferred:
            if pref in param_names and param_names[pref] not in explicitly_set:
                values[param_names[pref]] = joined_pos
                explicitly_set.add(param_names[pref])
                assigned = True
                break
        if not assigned:
            for p in template.parameters:
                if p.name not in explicitly_set:
                    values[p.name] = joined_pos
                    explicitly_set.add(p.name)
                    break

    # Built-in dynamic context placeholders
    values.setdefault("date", now.strftime("%Y-%m-%d"))
    values.setdefault("date_long", now.strftime("%A, %d %b %Y"))
    values.setdefault("weekday", now.strftime("%A"))
    values.setdefault("time", now.strftime("%H:%M"))
    values.setdefault("sender", sender or "Web UI")
    values.setdefault("command", template.command)

    return ParsedCommandArgs(values=values, positionals=positionals, raw_args=raw_args)


def interpolate_text(text: str, values: dict[str, str]) -> str:
    """Safely replace {variable} placeholders without crashing on literal braces."""
    if not text:
        return ""

    def _repl(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in values:
            return str(values[key])
        if key.lower() in values:
            return str(values[key.lower()])
        return ""

    return _PLACEHOLDER_RE.sub(_repl, text)


def _parse_block_attrs(attr_str: str, values: dict[str, str]) -> dict[str, str]:
    resolved = interpolate_text(attr_str, values).strip()
    attrs: dict[str, str] = {}
    for tok in split_cli_tokens(resolved):
        if "=" in tok:
            k, v = tok.split("=", 1)
            attrs[k.strip().lower()] = v.strip()
    return attrs


def _safe_int(val: Any, default: int, lo: int, hi: int) -> int:
    try:
        s = str(val).strip().lower()
        if s == "week":
            return min(hi, 7)
        n = int(s)
        return max(lo, min(hi, n))
    except (ValueError, TypeError):
        return default


def _populate_weather_placeholders(values: dict[str, str], weather: Optional[WeatherData]) -> None:
    if weather is None:
        return
    u = weather.unit
    values["location_label"] = weather.location_name
    values["weather_location"] = weather.location_name
    values["weather_temp"] = f"{round(weather.temperature)}°{u}"
    values["weather_feels_like"] = f"{round(weather.feels_like)}°{u}"
    values["weather_condition"] = weather.condition
    values["weather_humidity"] = f"{weather.humidity}%" if weather.humidity is not None else ""
    values["weather_wind"] = f"{round(weather.wind_speed)} km/h" if weather.wind_speed is not None else ""
    if weather.forecast:
        today_fc = weather.forecast[0]
        values["weather_min"] = f"{round(today_fc.temp_min)}°{u}"
        values["weather_max"] = f"{round(today_fc.temp_max)}°{u}"
        values["weather_rain"] = f"{today_fc.precip_prob}%" if today_fc.precip_prob is not None else ""


async def _resolve_weather_for_block(
    controller: DeskController,
    loc: str,
    days: int,
    prefer_cached_weather: bool,
) -> Optional[WeatherData]:
    if (
        prefer_cached_weather
        and not loc
        and controller.weather_data is not None
        and len(controller.weather_data.forecast) >= days
    ):
        return slice_weather_days(controller.weather_data, days)
    return await fetch_weather_for_query(controller.config.weather, location=loc, days=days)


async def resolve_template_context(
    controller: DeskController,
    template: CommandTemplate,
    raw_args: str,
    sender: str = "Web UI",
    now: Optional[datetime] = None,
    prefer_cached_weather: bool = False,
    date_format: str = "%A, %d %b %Y · %H:%M",
    checkbox_style: Optional[str] = None,
    show_footer_timestamp: bool = False,
    extra_values: Optional[dict[str, str]] = None,
) -> TemplateRenderContext:
    """Parse CLI args and asynchronously fetch any dynamic {{weather}} / {{weather_graph}} / {{reminders}} / {{calendar}} blocks."""
    now = now or datetime.now()
    parsed = parse_cli_arguments(template, raw_args, sender=sender, now=now)
    values = dict(parsed.values)
    if extra_values:
        values.update(extra_values)

    # Helpful default label & weather placeholders from current synced weather
    default_loc = (
        (controller.weather_data.location_name if controller.weather_data else "")
        or controller.config.weather.location_name
        or "Local"
    )
    values.setdefault("location_label", values.get("location") or default_loc)
    _populate_weather_placeholders(values, controller.weather_data)

    weather_blocks: dict[str, Optional[WeatherData]] = {}
    weather_graph_blocks: dict[str, Optional[WeatherData]] = {}
    reminders_blocks: dict[str, tuple[str, list[TaskItem]]] = {}
    calendar_blocks: dict[str, tuple[str, list[CalendarEvent]]] = {}
    block_options: dict[str, dict[str, str]] = {}

    in_code_block = False
    for raw_line in template.body.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        m = _BLOCK_RE.match(stripped)
        if not m:
            continue
        block_name = m.group(1).lower()
        attrs = _parse_block_attrs(m.group(2), values)
        block_options[stripped] = attrs

        if block_name == "weather":
            days = _safe_int(attrs.get("days", values.get("days", "1")), default=1, lo=1, hi=14)
            loc = attrs.get("location", values.get("location", "")).strip()
            w_data = await _resolve_weather_for_block(
                controller, loc=loc, days=days, prefer_cached_weather=prefer_cached_weather
            )
            weather_blocks[stripped] = w_data
            _populate_weather_placeholders(values, w_data)

        elif block_name in ("weather_graph", "temp_graph"):
            loc = attrs.get("location", values.get("location", "")).strip()
            w_data = await _resolve_weather_for_block(
                controller, loc=loc, days=1, prefer_cached_weather=prefer_cached_weather
            )
            weather_graph_blocks[stripped] = w_data
            _populate_weather_placeholders(values, w_data)

        elif block_name in ("reminders", "chores"):
            scope = attrs.get("day", values.get("day", "today")).strip().lower() or "today"
            items = controller.tasks_service.get_tasks_for_scope(scope, now_date=now.date())
            reminders_blocks[stripped] = (scope, items)

        elif block_name == "calendar":
            scope_day = attrs.get("day", values.get("day", "today")).strip().lower() or "today"
            days = _safe_int(attrs.get("days", values.get("days", "1")), default=1, lo=1, hi=14)
            start_date = now.date() + timedelta(days=1) if scope_day == "tomorrow" else now.date()
            end_date = start_date + timedelta(days=days - 1)
            filtered = [
                ev for ev in controller.calendar_events if start_date <= ev.start.date() <= end_date
            ]
            label = (
                "TOMORROW"
                if (scope_day == "tomorrow" and days == 1)
                else "TODAY"
                if days == 1
                else f"NEXT {days} DAYS"
            )
            calendar_blocks[stripped] = (label, filtered)

    return TemplateRenderContext(
        template=template,
        values=values,
        weather_blocks=weather_blocks,
        reminders_blocks=reminders_blocks,
        calendar_blocks=calendar_blocks,
        weather_graph_blocks=weather_graph_blocks,
        block_options=block_options,
        date_format=date_format,
        checkbox_style=checkbox_style,
        show_footer_timestamp=show_footer_timestamp,
    )


async def resolve_morning_template_context(
    controller: DeskController,
    design: Optional[ReceiptDesignConfig] = None,
    now: Optional[datetime] = None,
    prefer_cached_weather: bool = True,
) -> TemplateRenderContext:
    """Resolve the Good Morning receipt template with all dynamic blocks and live data."""
    now = now or datetime.now()
    cfg = design or controller.config.receipt
    tpl = morning_config_to_template(cfg)
    extra = {
        "date_long": safe_strftime(now, cfg.date_format),
        "note": cfg.custom_note,
    }
    return await resolve_template_context(
        controller=controller,
        template=tpl,
        raw_args="",
        sender="Morning Briefing",
        now=now,
        prefer_cached_weather=prefer_cached_weather,
        date_format=cfg.date_format,
        checkbox_style=cfg.checkbox_style,
        show_footer_timestamp=False,
        extra_values=extra,
    )


def build_morning_render_context_sync(
    design: ReceiptDesignConfig,
    weather: Optional[WeatherData],
    events: list[CalendarEvent],
    tasks: list[TaskItem],
    now: Optional[datetime] = None,
) -> TemplateRenderContext:
    """Synchronous resolver for ReceiptRenderer.render_morning_receipt using supplied snapshot data."""
    now = now or datetime.now()
    tpl = morning_config_to_template(design)
    values: dict[str, str] = {
        "date": now.strftime("%Y-%m-%d"),
        "date_long": safe_strftime(now, design.date_format),
        "weekday": now.strftime("%A"),
        "time": now.strftime("%H:%M"),
        "sender": "Morning Briefing",
        "command": "morning",
        "location_label": weather.location_name if weather else "Local",
        "note": design.custom_note,
    }
    _populate_weather_placeholders(values, weather)

    weather_blocks: dict[str, Optional[WeatherData]] = {}
    weather_graph_blocks: dict[str, Optional[WeatherData]] = {}
    reminders_blocks: dict[str, tuple[str, list[TaskItem]]] = {}
    calendar_blocks: dict[str, tuple[str, list[CalendarEvent]]] = {}
    block_options: dict[str, dict[str, str]] = {}

    in_code_block = False
    for raw_line in tpl.body.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("```"):
            in_code_block = not in_code_block
            continue
        if in_code_block:
            continue
        m = _BLOCK_RE.match(stripped)
        if not m:
            continue
        block_name = m.group(1).lower()
        attrs = _parse_block_attrs(m.group(2), values)
        block_options[stripped] = attrs

        if block_name == "weather":
            days = _safe_int(attrs.get("days", "1"), default=1, lo=1, hi=14)
            weather_blocks[stripped] = slice_weather_days(weather, days) if weather is not None else None

        elif block_name in ("weather_graph", "temp_graph"):
            weather_graph_blocks[stripped] = weather

        elif block_name in ("reminders", "chores"):
            scope = attrs.get("day", "today").strip().lower() or "today"
            reminders_blocks[stripped] = (scope, list(tasks))

        elif block_name == "calendar":
            scope_day = attrs.get("day", "today").strip().lower() or "today"
            days = _safe_int(attrs.get("days", "1"), default=1, lo=1, hi=14)
            start_date = now.date() + timedelta(days=1) if scope_day == "tomorrow" else now.date()
            end_date = start_date + timedelta(days=days - 1)
            filtered = [ev for ev in events if start_date <= ev.start.date() <= end_date]
            label = (
                "TOMORROW"
                if (scope_day == "tomorrow" and days == 1)
                else "TODAY"
                if days == 1
                else f"NEXT {days} DAYS"
            )
            calendar_blocks[stripped] = (label, filtered)

    return TemplateRenderContext(
        template=tpl,
        values=values,
        weather_blocks=weather_blocks,
        reminders_blocks=reminders_blocks,
        calendar_blocks=calendar_blocks,
        weather_graph_blocks=weather_graph_blocks,
        block_options=block_options,
        date_format=design.date_format,
        checkbox_style=design.checkbox_style,
        show_footer_timestamp=False,
    )


def format_help_message(templates: list[CommandTemplate], topic: str = "") -> str:
    """Generate intuitive CLI-style /help output for Telegram."""
    enabled = [t for t in templates if t.enabled]
    clean_topic = topic.strip().lstrip("/").lower()

    if clean_topic:
        match = next((t for t in enabled if t.command.lower() == clean_topic), None)
        if not match:
            return f"Unknown command '/{clean_topic}'. Send /help to see all available commands."
        lines = [
            f"/{match.command} — {match.name}",
            match.description or "",
            "",
            f"Usage: {match.usage or '/' + match.command}",
        ]
        if match.parameters:
            lines.append("")
            lines.append("Attributes / Flags:")
            for p in match.parameters:
                flag = f"--{p.name}" + (f", -{p.short}" if p.short else "")
                dflt = f" (default: {p.default})" if p.default != "" else ""
                lines.append(f"  {flag}{dflt}" + (f" — {p.description}" if p.description else ""))
        lines.append("")
        lines.append('Tip: Wrap multi-word values in quotes, e.g. --location "New York".')
        return "\n".join(line for line in lines if line is not None)

    lines = [
        "Desk Display Bot — CLI Command Guide",
        "",
        "Pass attributes like CLI flags or shortcuts:",
        "  • Flags:  /weather --days 5 --location Munich",
        "  • Short:  /weather -d 3 -l Tokyo",
        "  • Quick:  /weather week  |  /weather 5  |  /weather location Berlin",
        '  • Quotes: /message --title "NOTE" "Pick up milk"',
        "",
        "Receipt Template Commands:",
    ]
    for tpl in enabled:
        usage = tpl.usage or f"/{tpl.command}"
        lines.append(f"  {usage}")
        if tpl.description:
            lines.append(f"    {tpl.description}")

    lines.extend(
        [
            "",
            "Built-in Commands:",
            "  /morning — Print today's morning briefing",
            "  /chore <title> — Add a chore for today",
            "  /screen [weather|calendar|chores|status|next] — Switch ePaper screen",
            "  /status — Show Pi & printer status",
            "  /help <command> — Detailed flags for a specific command",
            "",
            "You can also send any plain text or photo directly to print it.",
            "Manage or create new commands in the Web UI → Bot Templates tab.",
        ]
    )
    return "\n".join(lines)
