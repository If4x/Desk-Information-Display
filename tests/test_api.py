"""End-to-end FastAPI tests verifying simulator, virtual button, receipt printing, dithering, and webhook."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from src.app import create_app


def _make_client(tmp_path: Path) -> TestClient:
    app = create_app(
        db_path=tmp_path / "test.db",
        preview_dir=tmp_path / "previews",
        receipts_dir=tmp_path / "receipts",
        start_background_services=False,
    )
    return TestClient(app)


def test_web_ui_and_virtual_button_cycle(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        # Web UI HTML loads with cache-busted static assets so browsers never serve stale JS
        res = client.get("/")
        assert res.status_code == 200
        assert "Desk Information Display" in res.text
        assert "/static/app.js?v=" in res.text
        assert "no-store" in res.headers.get("cache-control", "")

        js_res = client.get("/static/app.js")
        assert js_res.status_code == 200
        assert "no-cache" in js_res.headers.get("cache-control", "")

        # Initial preview PNG is valid 800x480
        png = client.get("/api/screen/preview.png")
        assert png.status_code == 200
        assert png.headers["content-type"] == "image/png"
        img = Image.open(BytesIO(png.content))
        assert img.size == (800, 480)

        # Cycle virtual hardware button: weather -> calendar -> chores -> system_status -> weather
        r1 = client.post("/api/screen/button")
        assert r1.json()["active_view"] == "calendar"

        r2 = client.post("/api/screen/button")
        assert r2.json()["active_view"] == "chores"

        r3 = client.post("/api/screen/button")
        assert r3.json()["active_view"] == "system_status"

        r4 = client.post("/api/screen/button")
        assert r4.json()["active_view"] == "weather"


def test_receipt_simulation_and_image_dithering(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        # Preview morning receipt PNG
        prev = client.get("/api/receipt/preview.png")
        assert prev.status_code == 200
        assert prev.headers["content-type"] == "image/png"

        # Simulate printing morning receipt
        job = client.post("/api/receipt/print/morning").json()
        assert job["success"] is True
        assert job["preview_file"].endswith(".png")

        # Simulate printing custom text
        job_txt = client.post(
            "/api/receipt/print/text",
            json={"title": "HELLO", "text": "Testing on Windows!", "sender": "Dev"},
        ).json()
        assert job_txt["success"] is True

        # Upload and print image with Atkinson dithering
        sample = Image.new("RGB", (320, 200), (140, 140, 140))
        buf = BytesIO()
        sample.save(buf, format="PNG")
        buf.seek(0)

        dither_preview = client.post(
            "/api/receipt/preview/image",
            files={"file": ("photo.png", buf.getvalue(), "image/png")},
            data={"dither": "atkinson", "contrast": "1.2", "caption": "Preview"},
        )
        assert dither_preview.status_code == 200
        assert dither_preview.headers["content-type"] == "image/png"

        job_img = client.post(
            "/api/receipt/print/image",
            files={"file": ("photo.png", buf.getvalue(), "image/png")},
            data={"dither": "floyd_steinberg", "contrast": "1.1", "caption": "Printed photo"},
        ).json()
        assert job_img["success"] is True

        # Print history contains all 3 jobs and serves saved PNGs
        history = client.get("/api/receipt/history").json()
        assert len(history) == 3
        saved_png = client.get(f"/api/receipt/history/{history[0]['preview_file']}")
        assert saved_png.status_code == 200


def test_webhook_auth_and_customization_persistence(tmp_path: Path) -> None:
    with _make_client(tmp_path) as client:
        # Reject wrong API key
        bad = client.post(
            "/api/tasks/webhook",
            headers={"X-API-Key": "wrong-key"},
            json={"tasks": [{"title": "Nope"}]},
        )
        assert bad.status_code == 401

        # Accept valid default API key
        cfg = client.get("/api/config").json()
        api_key = cfg["icloud"]["webhook_api_key"]
        ok = client.post(
            "/api/tasks/webhook",
            headers={"X-API-Key": api_key},
            json={"tasks": [{"title": "Take vitamins", "due_time": "08:00"}]},
        )
        assert ok.status_code == 200
        assert ok.json()["synced"] == 1

        # Customize screen, weather location, & receipt design via PATCH
        screen_cfg = cfg["screen"]
        screen_cfg["date_format"] = "%d %b %Y"
        screen_cfg["forecast_days"] = 3
        screen_cfg["calendar_days"] = 4
        r_screen = client.patch("/api/config/screen", json=screen_cfg)
        assert r_screen.status_code == 200
        assert r_screen.json()["date_format"] == "%d %b %Y"
        assert r_screen.json()["forecast_days"] == 3
        assert r_screen.json()["calendar_days"] == 4

        weather_cfg = cfg["weather"]
        weather_cfg["location_name"] = "Munich"
        weather_cfg["latitude"] = 48.1351
        weather_cfg["longitude"] = 11.5820
        r_weather = client.patch("/api/config/weather", json=weather_cfg)
        assert r_weather.status_code == 200
        assert r_weather.json()["location_name"] == "Munich"

        # Serial ports discovery, test slip, & iCloud sync endpoints respond cleanly
        ports_res = client.get("/api/hardware/serial-ports")
        assert ports_res.status_code == 200
        assert isinstance(ports_res.json(), list)

        test_slip = client.post("/api/hardware/printer/test")
        assert test_slip.status_code == 200
        assert test_slip.json()["success"] is True

        sync_res = client.post("/api/icloud/sync")
        assert sync_res.status_code == 200
        assert "calendar_events" in sync_res.json()

        receipt_cfg = cfg["receipt"]
        receipt_cfg["header_title"] = "RISE & SHINE"
        receipt_cfg["divider_style"] = "stars"
        receipt_cfg["body"] = "# MORNING GRAPH\n{{weather_graph}}\n^ Have a great {weekday}!"
        r_receipt = client.patch("/api/config/receipt", json=receipt_cfg)
        assert r_receipt.status_code == 200
        assert r_receipt.json()["header_title"] == "RISE & SHINE"
        assert "{{weather_graph}}" in r_receipt.json()["body"]

        # Live draft preview endpoint renders unsaved edits with base64 PNG & plain text
        draft = dict(receipt_cfg)
        draft["header_title"] = "DRAFT BRIEFING"
        draft["body"] = "```\n[===]\n```\n{{weather days=1}}\n{{reminders day=today style=circle}}"
        prev = client.post("/api/receipt/preview", json=draft)
        assert prev.status_code == 200
        prev_json = prev.json()
        assert "DRAFT BRIEFING" in prev_json["plain_text"]
        assert "Today: 00h:" in prev_json["plain_text"]
        assert "[===]" in prev_json["plain_text"]
        assert len(prev_json["image_base64"]) > 200

        # Default template endpoint returns fresh default template body
        default_tpl = client.get("/api/receipt/default-template")
        assert default_tpl.status_code == 200
        assert "{{weather days=1}}" in default_tpl.json()["body"]

        # Print morning receipt also supports printing a draft directly
        draft_print = client.post("/api/receipt/print/morning", json=draft)
        assert draft_print.status_code == 200
        assert draft_print.json()["success"] is True

        # Styled tables work in live draft preview for both Morning Receipt and Bot Templates
        tbl_draft = dict(receipt_cfg)
        tbl_draft["body"] = (
            "{{table border=dotted header=light stripe=light}}\n"
            "| Col A | Col B |\n"
            "| :--- | ---: |\n"
            "| [light bold] Weather | {weather_temp} |\n"
        )
        tbl_prev = client.post("/api/receipt/preview", json=tbl_draft)
        assert tbl_prev.status_code == 200
        assert "Weather" in tbl_prev.json()["plain_text"]

        # Persist per-chat Telegram print limits and verify usage/reset endpoints
        full_cfg = client.get("/api/config").json()
        full_cfg["telegram"]["chat_print_limits"] = [
            {"chat_id": 555123, "label": "Guest", "max_prints": 3, "period": "day", "enabled": True}
        ]
        put_res = client.put("/api/config", json=full_cfg)
        assert put_res.status_code == 200
        assert len(put_res.json()["telegram"]["chat_print_limits"]) == 1

        client.app.state.storage.record_telegram_print(555123, "text")
        usage_res = client.get("/api/telegram/limits/usage")
        assert usage_res.status_code == 200
        usage_items = usage_res.json()
        assert usage_items[0]["chat_id"] == 555123
        assert usage_items[0]["used"] == 1
        assert usage_items[0]["remaining"] == 2

        reset_res = client.post("/api/telegram/limits/555123/reset")
        assert reset_res.status_code == 200
        assert reset_res.json()["cleared"] == 1
        assert client.get("/api/telegram/limits/usage").json()[0]["used"] == 0
