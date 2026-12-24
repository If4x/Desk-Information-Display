"""FastAPI web application, REST API, and lifespan lifecycle for Desk Information Display."""

from __future__ import annotations

import asyncio
import base64
import re
from contextlib import asynccontextmanager
from io import BytesIO
from pathlib import Path
from typing import Any, Optional

from fastapi import Body, FastAPI, File, Form, Header, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from src.config import DB_PATH, PREVIEW_DIR, RECEIPTS_DIR, ensure_directories
from src.hardware.printer import _decorate_receipt_preview, list_serial_ports
from src.models import (
    AppConfig,
    CommandTemplate,
    DitherMethod,
    ReceiptDesignConfig,
    ScreenDesignConfig,
    ScreenView,
    WeatherConfig,
)
from src.services.command_templates import format_help_message
from src.services.scheduler import DeskController
from src.services.telegram_bot import get_chat_limit_usage
from src.services.weather import geocode_city
from src.storage import Storage

WEB_DIR = Path(__file__).resolve().parent / "web"
_CMD_NAME_RE = re.compile(r"^[a-z0-9_]{1,32}$")
_RESERVED_COMMANDS = {"start", "help", "morning", "chore", "screen", "status", "print"}


class LocalChoreCreate(BaseModel):
    title: str
    notes: str = ""
    recurrence: str = "daily"
    days_of_week: list[int] = Field(default_factory=list)
    due_date: Optional[str] = None
    due_time: Optional[str] = None
    priority: int = 0
    list_name: str = "Chores"


class TextPrintRequest(BaseModel):
    title: str = "QUICK NOTE"
    text: str
    sender: str = "Web UI"


class WebhookTasksPayload(BaseModel):
    tasks: list[dict[str, Any]] = Field(default_factory=list)


class TwoFACodeRequest(BaseModel):
    code: str


class TemplatePreviewRequest(BaseModel):
    template: CommandTemplate
    args: str = ""
    sender: str = "Web UI"


def _image_to_png_bytes(image) -> bytes:
    buf = BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def create_app(
    db_path: Path = DB_PATH,
    preview_dir: Path = PREVIEW_DIR,
    receipts_dir: Path = RECEIPTS_DIR,
    start_background_services: bool = True,
) -> FastAPI:
    ensure_directories()
    preview_dir.mkdir(parents=True, exist_ok=True)
    receipts_dir.mkdir(parents=True, exist_ok=True)

    storage = Storage(db_path=db_path)
    controller = DeskController(
        storage=storage,
        preview_dir=preview_dir,
        receipts_dir=receipts_dir,
        start_background_services=start_background_services,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await controller.startup()
        try:
            yield
        except asyncio.CancelledError:
            pass
        finally:
            await controller.shutdown()

    app = FastAPI(title="Desk Information Display", version="1.0.0", lifespan=lifespan)
    app.state.controller = controller
    app.state.storage = storage

    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")
    templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))

    def _compute_asset_version() -> str:
        mtimes = []
        for name in ("app.js", "style.css"):
            p = WEB_DIR / "static" / name
            try:
                mtimes.append(str(p.stat().st_mtime_ns))
            except OSError:
                mtimes.append("0")
        return "-".join(mtimes)

    @app.middleware("http")
    async def _static_no_stale_cache(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response

    # ------------------------------------------------------------------
    # Web UI Page
    # ------------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        resp = templates.TemplateResponse(
            request,
            "index.html",
            {"asset_version": _compute_asset_version()},
        )
        resp.headers["Cache-Control"] = "no-store, max-age=0"
        return resp

    # ------------------------------------------------------------------
    # Screen / ePaper Simulator & Button API
    # ------------------------------------------------------------------
    @app.get("/api/screen/preview.png")
    async def screen_preview_png(view: Optional[ScreenView] = None):
        if view is None and controller.preview_path.exists():
            data = controller.preview_path.read_bytes()
        else:
            img = await asyncio.to_thread(controller.render_screen_image, view)
            data = await asyncio.to_thread(_image_to_png_bytes, img.convert("L"))
        return Response(
            content=data,
            media_type="image/png",
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.post("/api/screen/button")
    async def press_virtual_button():
        new_view = await controller.cycle_view()
        return {"active_view": new_view.value}

    @app.post("/api/screen/view/{view}")
    async def switch_screen_view(view: ScreenView):
        new_view = await controller.set_view(view, manual=True)
        return {"active_view": new_view.value}

    @app.post("/api/screen/refresh")
    async def force_screen_refresh():
        await controller.sync_all_data()
        await controller.refresh_display_only()
        return {"status": "ok", "active_view": controller.active_view.value}

    # ------------------------------------------------------------------
    # Receipt Preview & Printing API
    # ------------------------------------------------------------------
    @app.get("/api/receipt/preview.png")
    async def receipt_preview_png():
        rendered = await controller.render_morning_receipt_async(prefer_cached_weather=True)
        decorated = await asyncio.to_thread(_decorate_receipt_preview, rendered.image)
        data = await asyncio.to_thread(_image_to_png_bytes, decorated)
        return Response(
            content=data,
            media_type="image/png",
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.post("/api/receipt/preview")
    async def preview_morning_receipt_draft(design: ReceiptDesignConfig):
        try:
            rendered = await controller.render_morning_receipt_async(
                design=design,
                prefer_cached_weather=True,
            )
            decorated = await asyncio.to_thread(_decorate_receipt_preview, rendered.image)
            png_bytes = await asyncio.to_thread(_image_to_png_bytes, decorated)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "image_base64": base64.b64encode(png_bytes).decode("ascii"),
            "plain_text": rendered.plain_text,
        }

    @app.get("/api/receipt/default-template")
    async def get_default_morning_template():
        return ReceiptDesignConfig().model_dump(mode="json")

    @app.post("/api/receipt/print/morning")
    async def print_morning_now(design: Optional[ReceiptDesignConfig] = Body(default=None)):
        job = await controller.print_morning_receipt(source="web_ui", design=design)
        return job.model_dump(mode="json")

    @app.post("/api/receipt/print/text")
    async def print_text_now(payload: TextPrintRequest):
        if not payload.text.strip():
            raise HTTPException(status_code=400, detail="Text cannot be empty.")
        job = await controller.print_text_message(
            text=payload.text,
            title=payload.title,
            sender=payload.sender,
            source="web_ui",
        )
        return job.model_dump(mode="json")

    @app.post("/api/receipt/preview/image")
    async def preview_image_dither(
        file: UploadFile = File(...),
        caption: str = Form(""),
        sender: str = Form("Web UI"),
        dither: DitherMethod = Form(DitherMethod.ATKINSON),
        contrast: float = Form(1.15),
        brightness: float = Form(1.0),
    ):
        raw = await file.read()
        if not raw:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
        try:
            rendered = await asyncio.to_thread(
                controller.receipt_renderer.render_image_receipt,
                raw,
                caption,
                sender,
                controller.config.hardware.printer_width_px,
                dither,
                contrast,
                brightness,
            )
            decorated = await asyncio.to_thread(_decorate_receipt_preview, rendered.image)
            png_bytes = await asyncio.to_thread(_image_to_png_bytes, decorated)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid image: {exc}") from exc
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Cache-Control": "no-store, max-age=0"},
        )

    @app.post("/api/receipt/print/image")
    async def print_image_now(
        file: UploadFile = File(...),
        caption: str = Form(""),
        sender: str = Form("Web UI"),
        dither: DitherMethod = Form(DitherMethod.ATKINSON),
        contrast: float = Form(1.15),
        brightness: float = Form(1.0),
    ):
        raw = await file.read()
        if not raw:
            raise HTTPException(status_code=400, detail="Uploaded file is empty.")
        try:
            job = await controller.print_image_message(
                image_bytes=raw,
                caption=caption,
                sender=sender,
                dither=dither,
                contrast=contrast,
                brightness=brightness,
                source="web_ui",
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Image conversion failed: {exc}") from exc
        return job.model_dump(mode="json")

    @app.get("/api/receipt/history")
    async def get_print_history(limit: int = 25):
        items = storage.list_print_history(limit=max(1, min(100, limit)))
        return [item.model_dump(mode="json") for item in items]

    @app.get("/api/receipt/history/{filename}")
    async def get_print_history_image(filename: str):
        safe_name = Path(filename).name
        if safe_name != filename or not safe_name.endswith(".png"):
            raise HTTPException(status_code=400, detail="Invalid filename.")
        target = receipts_dir / safe_name
        if not target.exists():
            raise HTTPException(status_code=404, detail="Receipt preview not found.")
        return Response(content=target.read_bytes(), media_type="image/png")

    # ------------------------------------------------------------------
    # Telegram Command Templates API (CRUD + Live Preview + Run)
    # ------------------------------------------------------------------
    @app.get("/api/templates")
    async def list_templates():
        return [t.model_dump(mode="json") for t in storage.list_command_templates()]

    @app.get("/api/templates/help")
    async def preview_help_text(topic: str = ""):
        return {"help_text": format_help_message(storage.list_command_templates(), topic=topic)}

    @app.post("/api/templates")
    async def save_template(tpl: CommandTemplate):
        cmd = tpl.command.strip().lstrip("/").lower()
        if not _CMD_NAME_RE.match(cmd):
            raise HTTPException(
                status_code=400,
                detail="Command name must be 1–32 lowercase letters, digits, or underscores.",
            )
        if cmd in _RESERVED_COMMANDS:
            raise HTTPException(
                status_code=400,
                detail=f"'/{cmd}' is a built-in system command and cannot be overwritten.",
            )
        tpl.command = cmd
        try:
            saved = storage.save_command_template(tpl)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return saved.model_dump(mode="json")

    @app.delete("/api/templates/{template_id}")
    async def delete_template(template_id: str):
        deleted = storage.delete_command_template(template_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Template not found.")
        return {"deleted": True}

    @app.post("/api/templates/preview")
    async def preview_template(payload: TemplatePreviewRequest):
        try:
            rendered, parsed_vals = await controller.render_command_template_preview(
                template=payload.template,
                raw_args=payload.args,
                sender=payload.sender,
            )
            decorated = await asyncio.to_thread(_decorate_receipt_preview, rendered.image)
            png_bytes = await asyncio.to_thread(_image_to_png_bytes, decorated)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {
            "image_base64": base64.b64encode(png_bytes).decode("ascii"),
            "parsed_args": parsed_vals,
            "plain_text": rendered.plain_text,
        }

    @app.post("/api/templates/run")
    async def run_template_now(payload: TemplatePreviewRequest):
        try:
            job = await controller.execute_command_template(
                template=payload.template,
                raw_args=payload.args,
                sender=payload.sender,
                source="web_ui",
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return job.model_dump(mode="json")

    # ------------------------------------------------------------------
    # Chores, Tasks & iCloud Webhook API
    # ------------------------------------------------------------------
    @app.get("/api/tasks")
    async def list_tasks():
        return {
            "today": [t.model_dump(mode="json") for t in controller.tasks_service.get_todays_tasks()],
            "local_rules": [t.model_dump(mode="json") for t in storage.list_local_chores()],
            "synced": [t.model_dump(mode="json") for t in storage.list_synced_tasks()],
        }

    @app.post("/api/tasks/local")
    async def create_local_chore(payload: LocalChoreCreate):
        if not payload.title.strip():
            raise HTTPException(status_code=400, detail="Title is required.")
        item = storage.add_local_chore(
            title=payload.title,
            notes=payload.notes,
            recurrence=payload.recurrence,
            days_of_week=payload.days_of_week,
            due_date=payload.due_date,
            due_time=payload.due_time,
            priority=payload.priority,
            list_name=payload.list_name,
        )
        await controller.refresh_display_only()
        return item.model_dump(mode="json")

    @app.post("/api/tasks/{task_id}/toggle")
    async def toggle_task(task_id: str):
        updated = storage.toggle_local_chore(task_id) or storage.toggle_synced_task(task_id)
        if not updated:
            raise HTTPException(status_code=404, detail="Task not found.")
        await controller.refresh_display_only()
        return updated.model_dump(mode="json")

    @app.delete("/api/tasks/local/{task_id}")
    async def delete_local_chore(task_id: str):
        deleted = storage.delete_local_chore(task_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Chore not found.")
        await controller.refresh_display_only()
        return {"deleted": True}

    @app.post("/api/tasks/webhook")
    async def webhook_ingest_tasks(
        payload: WebhookTasksPayload,
        x_api_key: Optional[str] = Header(default=None),
        authorization: Optional[str] = Header(default=None),
    ):
        expected = controller.config.icloud.webhook_api_key.strip()
        provided = (x_api_key or "").strip()
        if not provided and authorization and authorization.lower().startswith("bearer "):
            provided = authorization[7:].strip()

        if expected and provided != expected:
            raise HTTPException(status_code=401, detail="Invalid webhook API key.")

        count = controller.tasks_service.ingest_webhook_tasks(payload.tasks)
        controller.last_tasks_sync = "Webhook " + __import__("datetime").datetime.now().strftime("%H:%M")
        await controller.refresh_display_only()
        return {"synced": count}

    @app.post("/api/tasks/pyicloud/sync")
    async def sync_pyicloud_now():
        count, msg = await controller.tasks_service.sync_pyicloud(controller.config.icloud)
        await controller.refresh_display_only()
        return {
            "synced": count,
            "message": msg,
            "needs_2fa": controller.tasks_service.pyicloud_needs_2fa,
        }

    @app.post("/api/tasks/pyicloud/2fa")
    async def submit_pyicloud_2fa(payload: TwoFACodeRequest):
        ok, msg = controller.tasks_service.submit_pyicloud_2fa(payload.code)
        if not ok:
            raise HTTPException(status_code=400, detail=msg)
        count, sync_msg = await controller.tasks_service.sync_pyicloud(controller.config.icloud)
        await controller.refresh_display_only()
        return {"verified": True, "synced": count, "message": sync_msg}

    # ------------------------------------------------------------------
    # Weather City Search & Hardware Port Discovery
    # ------------------------------------------------------------------
    @app.get("/api/weather/search")
    async def search_weather_city(q: str = ""):
        return await geocode_city(q)

    @app.get("/api/hardware/serial-ports")
    async def get_serial_ports():
        return await asyncio.to_thread(list_serial_ports)

    @app.post("/api/hardware/printer/test")
    async def print_hardware_test_slip():
        hw = controller.config.hardware
        endpoint = controller.printer.describe_endpoint()
        test_body = (
            f"Backend: {controller.printer.name}\n"
            f"Endpoint: {endpoint}\n"
            f"Mode: {hw.printer_mode} | Quality: {hw.printer_image_quality}\n"
            f"Flow: {hw.printer_flow_control} | Width: {hw.printer_width_px}px | Cut: {'ON' if hw.printer_cut_paper else 'OFF'}\n"
            "Charset check: EUR €  äöü ÄÖÜ ß\n"
            "Connection test completed successfully."
        )
        job = await controller.print_text_message(
            text=test_body,
            title="PRINTER TEST",
            sender="Desk Display",
            source="hardware_test",
        )
        return job.model_dump(mode="json")

    @app.post("/api/icloud/sync")
    async def sync_icloud_now():
        await controller.sync_calendar()
        await controller.sync_tasks()
        await controller.refresh_display_only()
        return {
            "calendar_events": len(controller.calendar_events),
            "calendar_is_sample": controller.calendar_is_sample,
            "tasks_today": len(controller.tasks_service.get_todays_tasks()),
            "last_calendar_sync": controller.last_calendar_sync,
            "last_tasks_sync": controller.last_tasks_sync,
        }

    # ------------------------------------------------------------------
    # Configuration & Diagnostics API
    # ------------------------------------------------------------------
    @app.get("/api/config")
    async def get_config():
        return controller.config.model_dump(mode="json")

    @app.put("/api/config")
    async def put_config(new_config: AppConfig):
        updated = await controller.update_config(new_config)
        return updated.model_dump(mode="json")

    @app.patch("/api/config/screen")
    async def patch_screen_config(screen_cfg: ScreenDesignConfig):
        merged = controller.config.model_copy(deep=True)
        merged.screen = screen_cfg
        updated = await controller.update_config(merged)
        return updated.screen.model_dump(mode="json")

    @app.patch("/api/config/weather")
    async def patch_weather_config(weather_cfg: WeatherConfig):
        merged = controller.config.model_copy(deep=True)
        merged.weather = weather_cfg
        updated = await controller.update_config(merged)
        return updated.weather.model_dump(mode="json")

    @app.patch("/api/config/receipt")
    async def patch_receipt_config(receipt_cfg: ReceiptDesignConfig):
        merged = controller.config.model_copy(deep=True)
        merged.receipt = receipt_cfg
        updated = await controller.update_config(merged)
        return updated.receipt.model_dump(mode="json")

    @app.get("/api/status")
    async def get_status():
        diag = controller.get_diagnostics()
        return {
            "diagnostics": diag.model_dump(mode="json"),
            "calendar_is_sample": controller.calendar_is_sample,
            "weather_is_mock": bool(controller.weather_data and controller.weather_data.is_mock),
            "pyicloud_needs_2fa": controller.tasks_service.pyicloud_needs_2fa,
        }

    @app.get("/api/telegram/limits/usage")
    async def get_telegram_limits_usage():
        return get_chat_limit_usage(storage, controller.config.telegram)

    @app.post("/api/telegram/limits/{chat_id}/reset")
    async def reset_telegram_chat_limit(chat_id: int):
        cleared = storage.clear_telegram_print_usage(chat_id=chat_id)
        return {"chat_id": chat_id, "cleared": cleared}

    @app.delete("/api/status/errors")
    async def clear_error_log():
        storage.clear_errors()
        await controller.refresh_display_only()
        return {"cleared": True}

    return app
