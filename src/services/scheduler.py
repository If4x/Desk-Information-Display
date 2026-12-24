"""Central DeskController coordinating data sync, hardware HAL, screen views, scheduler, and Telegram bot."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Optional

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger
from PIL import Image

from src.config import PREVIEW_DIR, RECEIPTS_DIR, load_config, save_config
from src.hardware.button import BaseButton, create_button
from src.hardware.display import BaseDisplay, create_display
from src.hardware.printer import BasePrinter, create_printer
from src.models import (
    AppConfig,
    CalendarEvent,
    CommandTemplate,
    DitherMethod,
    PrintJobRecord,
    ReceiptDesignConfig,
    SCREEN_VIEW_ORDER,
    ScreenView,
    SystemDiagnostics,
    TaskItem,
    WeatherData,
)
from src.rendering.receipt_renderer import ReceiptRenderer, RenderedReceipt
from src.rendering.screen_renderer import ScreenRenderer
from src.services.command_templates import resolve_morning_template_context, resolve_template_context
from src.services.icloud_calendar import fetch_calendar_events
from src.services.system_status import collect_system_diagnostics
from src.services.tasks_service import TasksService
from src.services.telegram_bot import TelegramBotService
from src.services.weather import fetch_weather
from src.storage import Storage

logger = logging.getLogger(__name__)


class DeskController:
    def __init__(
        self,
        storage: Storage,
        preview_dir: Path = PREVIEW_DIR,
        receipts_dir: Path = RECEIPTS_DIR,
        start_background_services: bool = True,
    ) -> None:
        self.storage = storage
        self.preview_dir = preview_dir
        self.receipts_dir = receipts_dir
        self.preview_path = self.preview_dir / "current_screen.png"
        self.start_background_services = start_background_services

        self.config: AppConfig = load_config(self.storage)
        self.tasks_service = TasksService(self.storage)
        self.screen_renderer = ScreenRenderer()
        self.receipt_renderer = ReceiptRenderer()
        self.telegram_bot = TelegramBotService(self)

        self.display: BaseDisplay = create_display(
            self.config.hardware,
            preview_path=self.preview_path,
            on_fallback=lambda m: self.record_error("display", m, "WARNING"),
        )
        self.printer: BasePrinter = create_printer(
            self.config.hardware,
            receipts_dir=self.receipts_dir,
            on_fallback=lambda m: self.record_error("printer", m, "WARNING"),
        )
        self.button: BaseButton = create_button(
            self.config.hardware,
            on_fallback=lambda m: self.record_error("button", m, "WARNING"),
        )

        self.active_view: ScreenView = ScreenView.WEATHER
        self.weather_data: Optional[WeatherData] = None
        self.calendar_events: list[CalendarEvent] = []
        self.calendar_is_sample: bool = False

        self.last_weather_sync: Optional[str] = None
        self.last_calendar_sync: Optional[str] = None
        self.last_tasks_sync: Optional[str] = None
        self.last_morning_print: Optional[str] = None

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._scheduler = AsyncIOScheduler()
        self._auto_return_handle: Optional[asyncio.TimerHandle] = None
        self._display_lock = asyncio.Lock()

    def record_error(self, component: str, message: str, level: str = "ERROR") -> None:
        try:
            self.storage.log_error(component=component, message=message, level=level)
        except Exception:
            pass

    async def startup(self) -> None:
        self._loop = asyncio.get_running_loop()
        self.button.set_callback(self._on_button_pressed_sync)

        # Initial data sync & first screen render
        await self.sync_all_data()
        await self.refresh_display_only()

        if self.start_background_services:
            self._configure_schedules()
            self._scheduler.start()
            await self.telegram_bot.start(self.config.telegram)

    async def shutdown(self) -> None:
        if self._auto_return_handle:
            self._auto_return_handle.cancel()
        await self.telegram_bot.stop()
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)
        self.button.close()
        self.printer.close()
        self.display.sleep()

    def _on_button_pressed_sync(self) -> None:
        """Invoked from gpiozero thread OR software virtual button."""
        if self._loop and self._loop.is_running():
            self._loop.call_soon_threadsafe(lambda: asyncio.create_task(self.cycle_view()))

    # ------------------------------------------------------------------
    # Configuration & Hardware Reload
    # ------------------------------------------------------------------
    async def update_config(self, new_config: AppConfig) -> AppConfig:
        old_hw = self.config.hardware
        old_tg = self.config.telegram
        old_weather = self.config.weather
        old_icloud = self.config.icloud

        self.config = save_config(self.storage, new_config)

        if self.config.hardware != old_hw:
            self.button.close()
            self.printer.close()
            self.display = create_display(
                self.config.hardware,
                preview_path=self.preview_path,
                on_fallback=lambda m: self.record_error("display", m, "WARNING"),
            )
            self.printer = create_printer(
                self.config.hardware,
                receipts_dir=self.receipts_dir,
                on_fallback=lambda m: self.record_error("printer", m, "WARNING"),
            )
            self.button = create_button(
                self.config.hardware,
                on_fallback=lambda m: self.record_error("button", m, "WARNING"),
            )
            self.button.set_callback(self._on_button_pressed_sync)

        if self.config.weather != old_weather or self.config.icloud != old_icloud:
            await self.sync_all_data()

        if self.start_background_services:
            self._configure_schedules()
            if self.config.telegram != old_tg:
                await self.telegram_bot.start(self.config.telegram)

        await self.refresh_display_only()
        return self.config

    def _configure_schedules(self) -> None:
        # Remove existing managed jobs cleanly
        for job_id in ("screen_refresh", "morning_print"):
            if self._scheduler.get_job(job_id):
                self._scheduler.remove_job(job_id)

        interval_mins = max(1, int(self.config.screen.refresh_interval_minutes))
        self._scheduler.add_job(
            self.scheduled_refresh,
            trigger=IntervalTrigger(minutes=interval_mins),
            id="screen_refresh",
            replace_existing=True,
        )

        if self.config.receipt.morning_print_enabled:
            try:
                hour_str, min_str = self.config.receipt.morning_print_time.split(":")
                hour, minute = int(hour_str), int(min_str)
                self._scheduler.add_job(
                    self.scheduled_morning_print,
                    trigger=CronTrigger(hour=hour, minute=minute),
                    id="morning_print",
                    replace_existing=True,
                )
            except Exception as exc:
                self.record_error("scheduler", f"Invalid morning print time '{self.config.receipt.morning_print_time}': {exc}")

    def _next_morning_print_str(self) -> Optional[str]:
        if not self.config.receipt.morning_print_enabled:
            return None
        job = self._scheduler.get_job("morning_print") if self._scheduler.running else None
        if job and job.next_run_time:
            return job.next_run_time.strftime("%a %H:%M")
        return f"Daily {self.config.receipt.morning_print_time}"

    # ------------------------------------------------------------------
    # Data Sync
    # ------------------------------------------------------------------
    async def sync_weather(self) -> None:
        try:
            self.weather_data = await fetch_weather(self.config.weather)
            self.last_weather_sync = datetime.now().strftime("%H:%M")
        except Exception as exc:
            self.record_error("weather", str(exc))

    async def sync_calendar(self) -> None:
        try:
            events, is_sample = await fetch_calendar_events(self.config.icloud)
            self.calendar_events = events
            self.calendar_is_sample = is_sample
            self.last_calendar_sync = datetime.now().strftime("%H:%M") + (" (demo)" if is_sample else "")
        except Exception as exc:
            self.record_error("calendar", f"CalDAV sync failed: {exc}")

    async def sync_tasks(self) -> None:
        if self.config.icloud.caldav_enabled and self.config.icloud.caldav_reminders_enabled:
            try:
                cd_count = await self.tasks_service.sync_caldav_reminders(self.config.icloud)
                if cd_count > 0:
                    self.last_tasks_sync = f"CalDAV {datetime.now().strftime('%H:%M')}"
            except Exception as exc:
                logger.debug("CalDAV VTODO sync skipped/unavailable: %s", exc)
        if self.config.icloud.pyicloud_enabled:
            try:
                count, msg = await self.tasks_service.sync_pyicloud(self.config.icloud)
                self.last_tasks_sync = datetime.now().strftime("%H:%M")
                if count == 0 and "2FA" in msg:
                    self.record_error("icloud_tasks", msg, "WARNING")
            except Exception as exc:
                self.record_error("icloud_tasks", f"pyicloud sync failed: {exc}")

    async def sync_all_data(self) -> None:
        await asyncio.gather(
            self.sync_weather(),
            self.sync_calendar(),
            self.sync_tasks(),
            return_exceptions=True,
        )

    async def scheduled_refresh(self) -> None:
        logger.info("Running scheduled refresh...")
        await self.sync_all_data()
        await self.refresh_display_only()

    async def scheduled_morning_print(self) -> None:
        logger.info("Running scheduled morning receipt print...")
        await self.print_morning_receipt(source="morning_schedule")

    # ------------------------------------------------------------------
    # Screen & Button Control
    # ------------------------------------------------------------------
    def _schedule_auto_return(self) -> None:
        if self._auto_return_handle:
            self._auto_return_handle.cancel()
            self._auto_return_handle = None

        timeout = int(self.config.screen.auto_return_seconds)
        if timeout > 0 and self.active_view != ScreenView.WEATHER and self._loop:
            self._auto_return_handle = self._loop.call_later(
                timeout,
                lambda: asyncio.create_task(self.set_view(ScreenView.WEATHER, manual=False)),
            )

    async def cycle_view(self) -> ScreenView:
        idx = SCREEN_VIEW_ORDER.index(self.active_view)
        next_view = SCREEN_VIEW_ORDER[(idx + 1) % len(SCREEN_VIEW_ORDER)]
        return await self.set_view(next_view, manual=True)

    async def set_view(self, view: ScreenView, manual: bool = True) -> ScreenView:
        self.active_view = view
        if manual:
            self._schedule_auto_return()
        await self.refresh_display_only()
        return self.active_view

    def get_diagnostics(self) -> SystemDiagnostics:
        return collect_system_diagnostics(
            config=self.config,
            storage=self.storage,
            display_backend=self.display.name,
            printer_backend=self.printer.name,
            printer_reachable=self.printer.check_reachable(),
            printer_endpoint=self.printer.describe_endpoint(),
            telegram_running=self.telegram_bot.is_running,
            active_view=self.active_view,
            last_weather_sync=self.last_weather_sync,
            last_calendar_sync=self.last_calendar_sync,
            last_tasks_sync=self.last_tasks_sync,
            last_morning_print=self.last_morning_print,
            next_morning_print=self._next_morning_print_str(),
        )

    def render_screen_image(self, view: Optional[ScreenView] = None) -> Image.Image:
        target_view = view or self.active_view
        tasks = self.tasks_service.get_todays_tasks()
        diag = self.get_diagnostics() if target_view == ScreenView.SYSTEM_STATUS else None
        return self.screen_renderer.render(
            view=target_view,
            design=self.config.screen,
            weather=self.weather_data,
            events=self.calendar_events,
            tasks=tasks,
            diagnostics=diag,
            grayscale_mode=self.config.hardware.display_grayscale_mode,
        )

    async def refresh_display_only(self) -> None:
        async with self._display_lock:
            try:
                img = await asyncio.to_thread(self.render_screen_image, self.active_view)
                await asyncio.to_thread(self.display.show, img)
            except Exception as exc:
                logger.error("Display refresh failed: %s", exc)
                self.record_error("display", f"Display update failed: {exc}")

    # ------------------------------------------------------------------
    # Receipt Rendering & Printing
    # ------------------------------------------------------------------
    def render_morning_preview(self, design: Optional[ReceiptDesignConfig] = None) -> RenderedReceipt:
        tasks = self.tasks_service.get_todays_tasks()
        return self.receipt_renderer.render_morning_receipt(
            design=design or self.config.receipt,
            weather=self.weather_data,
            events=self.calendar_events,
            tasks=tasks,
            printer_width_px=self.config.hardware.printer_width_px,
        )

    async def render_morning_receipt_async(
        self,
        design: Optional[ReceiptDesignConfig] = None,
        prefer_cached_weather: bool = True,
    ) -> RenderedReceipt:
        ctx = await resolve_morning_template_context(
            self,
            design=design or self.config.receipt,
            prefer_cached_weather=prefer_cached_weather,
        )
        return await asyncio.to_thread(
            self.receipt_renderer.render_command_template_receipt,
            ctx,
            self.config.hardware.printer_width_px,
        )

    async def _execute_print(
        self,
        rendered: RenderedReceipt,
        source: str,
        title: str,
    ) -> PrintJobRecord:
        try:
            preview_file = await asyncio.to_thread(
                self.printer.print_receipt,
                rendered.image,
                rendered.plain_text,
                rendered.escpos_ops,
            )
            return self.storage.record_print_job(
                source=source,
                title=title,
                preview_file=preview_file,
                success=True,
            )
        except Exception as exc:
            err_msg = str(exc)
            logger.error("POS print failed (%s): %s", title, err_msg)
            self.record_error("printer", f"Print '{title}' failed: {err_msg}")
            # Still save preview so user can inspect what failed to print
            preview_file = self.printer._save_preview_file(rendered.image)
            return self.storage.record_print_job(
                source=source,
                title=title,
                preview_file=preview_file,
                success=False,
                error_message=err_msg,
            )

    async def print_morning_receipt(
        self,
        source: str = "web_ui",
        design: Optional[ReceiptDesignConfig] = None,
    ) -> PrintJobRecord:
        await self.sync_all_data()
        rendered = await self.render_morning_receipt_async(
            design=design,
            prefer_cached_weather=True,
        )
        job = await self._execute_print(rendered, source=source, title="Morning Briefing")
        if job.success:
            self.last_morning_print = datetime.now().strftime("%Y-%m-%d %H:%M")
        return job

    async def print_text_message(
        self,
        text: str,
        title: str = "NOTE",
        sender: str = "",
        source: str = "web_ui",
    ) -> PrintJobRecord:
        rendered = await asyncio.to_thread(
            self.receipt_renderer.render_text_receipt,
            text,
            title,
            sender,
            self.config.hardware.printer_width_px,
            self.config.receipt.font_scale,
        )
        return await self._execute_print(rendered, source=source, title=title)

    async def print_image_message(
        self,
        image_bytes: bytes,
        caption: str = "",
        sender: str = "",
        dither: DitherMethod = DitherMethod.ATKINSON,
        contrast: float = 1.15,
        brightness: float = 1.0,
        source: str = "web_ui",
    ) -> PrintJobRecord:
        rendered = await asyncio.to_thread(
            self.receipt_renderer.render_image_receipt,
            image_bytes,
            caption,
            sender,
            self.config.hardware.printer_width_px,
            dither,
            contrast,
            brightness,
        )
        return await self._execute_print(rendered, source=source, title=f"Image ({dither.value})")

    async def render_command_template_preview(
        self,
        template: CommandTemplate,
        raw_args: str = "",
        sender: str = "Web UI",
        prefer_cached_weather: bool = True,
    ) -> tuple[RenderedReceipt, dict[str, str]]:
        ctx = await resolve_template_context(
            self,
            template,
            raw_args=raw_args,
            sender=sender,
            prefer_cached_weather=prefer_cached_weather,
        )
        rendered = await asyncio.to_thread(
            self.receipt_renderer.render_command_template_receipt,
            ctx,
            self.config.hardware.printer_width_px,
        )
        return rendered, ctx.values

    async def execute_command_template(
        self,
        template: CommandTemplate,
        raw_args: str = "",
        sender: str = "Telegram",
        source: str = "telegram",
    ) -> PrintJobRecord:
        rendered, _ = await self.render_command_template_preview(
            template=template,
            raw_args=raw_args,
            sender=sender,
            prefer_cached_weather=False,
        )
        title = f"/{template.command}" + (f" {raw_args[:28]}" if raw_args.strip() else "")
        return await self._execute_print(rendered, source=source, title=title)
