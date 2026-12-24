"""Tests for CLI-style Telegram command templates, argument parser, /help, and Web UI API."""

from __future__ import annotations

import base64
from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from src.app import create_app
from src.models import CommandParameter, CommandTemplate
from src.services.command_templates import format_help_message, parse_cli_arguments
from src.services.telegram_bot import extract_command_and_args


def _weather_tpl() -> CommandTemplate:
    return CommandTemplate(
        id="tpl-weather",
        command="weather",
        name="Weather Report",
        description="Weather forecast",
        usage="/weather [today|week|<days>] [location <city>]",
        parameters=[
            CommandParameter(name="days", short="d", default="1", description="Forecast days"),
            CommandParameter(name="location", short="l", default="", description="City name"),
        ],
        body="{{weather days={days} location={location}}}",
    )


def _reminders_tpl() -> CommandTemplate:
    return CommandTemplate(
        id="tpl-reminders",
        command="reminders",
        name="Reminders",
        parameters=[CommandParameter(name="day", short="d", default="today")],
        body="{{reminders day={day}}}",
    )


def _message_tpl() -> CommandTemplate:
    return CommandTemplate(
        id="tpl-message",
        command="message",
        name="Message",
        parameters=[
            CommandParameter(name="message", short="m", default=""),
            CommandParameter(name="title", short="t", default="MESSAGE"),
        ],
        header_title="{title}",
        body="{message}",
    )


def test_cli_argument_parsing_styles() -> None:
    w = _weather_tpl()

    assert parse_cli_arguments(w, "").values["days"] == "1"
    assert parse_cli_arguments(w, "week").values["days"] == "7"
    assert parse_cli_arguments(w, "5").values["days"] == "5"
    assert parse_cli_arguments(w, "5d").values["days"] == "5"

    p_loc = parse_cli_arguments(w, "location Munich")
    assert p_loc.values["location"] == "Munich"
    assert p_loc.values["days"] == "1"

    p_multi = parse_cli_arguments(w, "location New York week")
    assert p_multi.values["location"] == "New York"
    assert p_multi.values["days"] == "7"

    p_flags = parse_cli_arguments(w, '--days 4 --location "San Francisco"')
    assert p_flags.values["days"] == "4"
    assert p_flags.values["location"] == "San Francisco"

    p_short = parse_cli_arguments(w, "-d 3 -l Tokyo")
    assert p_short.values["days"] == "3"
    assert p_short.values["location"] == "Tokyo"

    r = _reminders_tpl()
    assert parse_cli_arguments(r, "").values["day"] == "today"
    assert parse_cli_arguments(r, "tomorrow").values["day"] == "tomorrow"
    assert parse_cli_arguments(r, "--day all").values["day"] == "all"

    m = _message_tpl()
    pm = parse_cli_arguments(m, '--title "SHOPPING" Milk bread coffee')
    assert pm.values["title"] == "SHOPPING"
    assert pm.values["message"] == "Milk bread coffee"


def test_extract_command_and_help_text() -> None:
    assert extract_command_and_args("/weather@MyDeskBot week -l Berlin") == ("weather", "week -l Berlin")
    assert extract_command_and_args("/reminders tomorrow") == ("reminders", "tomorrow")
    assert extract_command_and_args("/ascii") == ("ascii", "")

    tpls = [_weather_tpl(), _reminders_tpl()]
    help_all = format_help_message(tpls)
    assert "/weather" in help_all
    assert "/reminders" in help_all
    assert "--days" in help_all

    help_weather = format_help_message(tpls, topic="weather")
    assert "--days, -d" in help_weather
    assert "--location, -l" in help_weather


def test_template_api_crud_preview_and_run(tmp_path: Path) -> None:
    app = create_app(
        db_path=tmp_path / "test.db",
        preview_dir=tmp_path / "previews",
        receipts_dir=tmp_path / "receipts",
        start_background_services=False,
    )
    with TestClient(app) as client:
        # Seeded default templates exist (including /maze)
        res = client.get("/api/templates")
        assert res.status_code == 200
        tpls = res.json()
        cmds = {t["command"] for t in tpls}
        assert {"weather", "reminders", "calendar", "message", "ascii", "maze"}.issubset(cmds)

        # /maze template parses intuitive shape + difficulty CLI shortcuts and renders a maze
        maze_tpl = next(t for t in tpls if t["command"] == "maze")
        m_prev = client.post(
            "/api/templates/preview",
            json={"template": maze_tpl, "args": "free hard", "sender": "Tester"},
        )
        assert m_prev.status_code == 200
        m_body = m_prev.json()
        assert m_body["parsed_args"]["shape"] == "free"
        assert m_body["parsed_args"]["difficulty"] == "hard"
        assert "FREE MAZE" in m_body["plain_text"]
        assert "HARD" in m_body["plain_text"]

        # Weather template preview includes the daily temperature graph
        weather_tpl = next(t for t in tpls if t["command"] == "weather")
        w_prev = client.post(
            "/api/templates/preview",
            json={"template": weather_tpl, "args": "", "sender": "Tester"},
        )
        assert w_prev.status_code == 200
        w_body = w_prev.json()
        assert "Today: 00h:" in w_body["plain_text"]
        w_img = Image.open(BytesIO(base64.b64decode(w_body["image_base64"])))
        assert w_img.width > 500 and w_img.height >= 420

        # Reject reserved system command
        bad = client.post(
            "/api/templates",
            json={"command": "help", "name": "Bad", "body": "Nope"},
        )
        assert bad.status_code == 400

        # Create a custom ASCII art template
        custom_tpl = {
            "command": "rocket",
            "name": "ASCII Rocket",
            "description": "Print an ASCII rocket",
            "usage": "/rocket [label]",
            "enabled": True,
            "header_title": "",
            "show_date": False,
            "divider_style": "none",
            "parameters": [{"name": "label", "short": "l", "default": "LAUNCH!", "description": "Label"}],
            "body": "```\n   /\\\n  /  \\\n  |  |\n /____\\\n```\n^ {label}",
        }
        created = client.post("/api/templates", json=custom_tpl)
        assert created.status_code == 200
        saved = created.json()
        assert saved["command"] == "rocket"
        assert saved["id"]

        # /api/templates/help automatically includes the newly created command
        help_res = client.get("/api/templates/help").json()
        assert "/rocket" in help_res["help_text"]

        # Preview returns valid PNG + parsed CLI attributes
        prev = client.post(
            "/api/templates/preview",
            json={"template": saved, "args": "--label Liftoff!", "sender": "Tester"},
        )
        assert prev.status_code == 200
        body = prev.json()
        assert body["parsed_args"]["label"] == "Liftoff!"
        img = Image.open(BytesIO(base64.b64decode(body["image_base64"])))
        assert img.width > 500 and img.height > 100

        # Execute & print template -> recorded in print history
        run = client.post(
            "/api/templates/run",
            json={"template": saved, "args": "To the moon", "sender": "Tester"},
        )
        assert run.status_code == 200
        assert run.json()["success"] is True

        history = client.get("/api/receipt/history").json()
        assert any("/rocket" in h["title"] for h in history)

        # Delete custom template
        deleted = client.delete(f"/api/templates/{saved['id']}")
        assert deleted.status_code == 200

        # Bot templates also support standalone {{weather_graph}}, style=box, and heading=false
        combo_tpl = {
            "command": "brief",
            "name": "Quick Brief",
            "header_title": "BRIEF",
            "body": "{{weather_graph}}\n# SCHEDULE\n{{calendar days=1 heading=false}}\n# TASKS\n{{reminders day=today style=box}}",
        }
        combo_prev = client.post(
            "/api/templates/preview",
            json={"template": combo_tpl, "args": "", "sender": "Tester"},
        )
        assert combo_prev.status_code == 200
        combo_txt = combo_prev.json()["plain_text"]
        assert "Today: 00h:" in combo_txt
        assert "[SCHEDULE]" in combo_txt
        assert "[TODAY]" not in combo_txt
        assert "[ ] " in combo_txt or "[X] " in combo_txt
