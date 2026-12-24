"""Async Telegram bot with dynamic CLI-style receipt templates and live status feedback."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Optional

from src.models import ScreenView, TelegramConfig
from src.services.command_templates import format_help_message

if TYPE_CHECKING:
    from src.services.scheduler import DeskController
    from src.storage import Storage

logger = logging.getLogger(__name__)


def compute_limit_window_start(period: str, now: datetime) -> datetime:
    """Return window start: rolling 60 min (hour), calendar midnight (day), or Monday 00:00 (week)."""
    if period == "hour":
        return now - timedelta(hours=1)
    if period == "week":
        monday = now - timedelta(days=now.weekday())
        return monday.replace(hour=0, minute=0, second=0, microsecond=0)
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def check_chat_print_limit(
    storage: Storage,
    config: TelegramConfig,
    chat_id: int,
    now: Optional[datetime] = None,
) -> tuple[bool, Optional[str]]:
    """Check whether a Telegram chat_id is within its configured print quota."""
    ref = now or datetime.now()
    matching = [r for r in config.chat_print_limits if r.enabled and r.chat_id == chat_id]
    for rule in matching:
        window_start = compute_limit_window_start(rule.period, ref)
        used = storage.count_telegram_prints_since(chat_id, window_start)
        if used >= rule.max_prints:
            if rule.period == "hour":
                oldest = storage.get_oldest_telegram_print_since(chat_id, window_start)
                if oldest is not None:
                    secs_left = max(60, int((oldest + timedelta(hours=1) - ref).total_seconds()))
                    mins_left = max(1, (secs_left + 59) // 60)
                    reset_hint = f"Try again in {mins_left} min."
                else:
                    reset_hint = "Try again later this hour."
            elif rule.period == "week":
                reset_hint = "Resets Monday at 00:00."
            else:
                reset_hint = "Resets tomorrow at 00:00."
            return (
                False,
                f"Print limit reached ({used}/{rule.max_prints} per {rule.period}). {reset_hint}",
            )
    return True, None


def get_chat_limit_usage(
    storage: Storage,
    config: TelegramConfig,
    now: Optional[datetime] = None,
) -> list[dict]:
    """Return current usage stats for all configured per-chat print limits."""
    ref = now or datetime.now()
    items: list[dict] = []
    for rule in config.chat_print_limits:
        window_start = compute_limit_window_start(rule.period, ref)
        used = storage.count_telegram_prints_since(rule.chat_id, window_start)
        items.append(
            {
                "chat_id": rule.chat_id,
                "label": rule.label,
                "max_prints": rule.max_prints,
                "period": rule.period,
                "enabled": rule.enabled,
                "used": used,
                "remaining": max(0, rule.max_prints - used),
                "exceeded": rule.enabled and used >= rule.max_prints,
            }
        )
    return items


def extract_command_and_args(text: str) -> tuple[str, str]:
    """Parse '/cmd@bot arg1 --flag val' -> ('cmd', 'arg1 --flag val')."""
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return "", raw
    parts = raw.split(None, 1)
    head = parts[0][1:]
    if "@" in head:
        head = head.split("@", 1)[0]
    rest = parts[1].strip() if len(parts) > 1 else ""
    return head.lower(), rest


class TelegramBotService:
    def __init__(self, controller: DeskController) -> None:
        self.controller = controller
        self._app = None
        self._running = False

    @property
    def is_running(self) -> bool:
        return self._running

    def _is_authorized(self, chat_id: int, config: TelegramConfig) -> bool:
        if config.allow_all_chats:
            return True
        return chat_id in config.allowed_chat_ids

    async def start(self, config: TelegramConfig) -> None:
        await self.stop()
        if not config.enabled or not config.bot_token.strip():
            logger.info("Telegram bot disabled or token not set.")
            return

        try:
            from telegram import Update
            from telegram.ext import Application, CommandHandler, ContextTypes, MessageHandler, filters
        except ImportError as exc:
            msg = f"python-telegram-bot not installed: {exc}"
            logger.warning(msg)
            self.controller.record_error("telegram", msg, "WARNING")
            return

        async def check_auth(update: Update) -> bool:
            if not update.effective_chat or not update.effective_message:
                return False
            chat_id = update.effective_chat.id
            cfg = self.controller.config.telegram
            if not self._is_authorized(chat_id, cfg):
                await update.effective_message.reply_text(
                    f"Unauthorized chat.\nYour Chat ID is: `{chat_id}`\n"
                    "Add this ID to Allowed Chat IDs in the Desk Display Web UI.",
                    parse_mode="Markdown",
                )
                return False
            return True

        async def check_print_quota(update: Update) -> bool:
            if not update.effective_chat or not update.effective_message:
                return False
            allowed, err_msg = check_chat_print_limit(
                self.controller.storage,
                self.controller.config.telegram,
                update.effective_chat.id,
            )
            if not allowed:
                await update.effective_message.reply_text(f"error: {err_msg}")
                return False
            return True

        async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not await check_auth(update):
                return
            topic = context.args[0] if context.args else ""
            templates = self.controller.storage.list_command_templates()
            await update.effective_message.reply_text(format_help_message(templates, topic=topic))

        async def cmd_print(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not await check_auth(update):
                return
            msg = update.effective_message
            await msg.reply_text("received")
            text = " ".join(context.args).strip() if context.args else ""
            if not text:
                await msg.reply_text("error: Usage: /print <message text>")
                return
            if not await check_print_quota(update):
                return
            await msg.reply_text("generating")
            try:
                sender = update.effective_user.full_name if update.effective_user else "Telegram"
                job = await self.controller.print_text_message(
                    text=text,
                    title="TELEGRAM NOTE",
                    sender=sender if self.controller.config.telegram.print_sender_header else "",
                    source="telegram",
                )
                if job.success:
                    self.controller.storage.record_telegram_print(update.effective_chat.id, command="/print")
                    await msg.reply_text("done")
                else:
                    await msg.reply_text(f"error: {job.error_message}")
            except Exception as exc:
                await msg.reply_text(f"error: {exc}")

        async def cmd_morning(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not await check_auth(update):
                return
            msg = update.effective_message
            await msg.reply_text("received")
            if not await check_print_quota(update):
                return
            await msg.reply_text("generating")
            try:
                job = await self.controller.print_morning_receipt(source="telegram")
                if job.success:
                    self.controller.storage.record_telegram_print(update.effective_chat.id, command="/morning")
                    await msg.reply_text("done")
                else:
                    await msg.reply_text(f"error: {job.error_message}")
            except Exception as exc:
                await msg.reply_text(f"error: {exc}")

        async def cmd_chore(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not await check_auth(update):
                return
            msg = update.effective_message
            await msg.reply_text("received")
            title = " ".join(context.args).strip() if context.args else ""
            if not title:
                await msg.reply_text("error: Usage: /chore <task title>")
                return
            try:
                task = self.controller.storage.add_local_chore(
                    title=title,
                    recurrence="once",
                    source="telegram",
                )
                await self.controller.refresh_display_only()
                await msg.reply_text(f"done — added chore: {task.title}")
            except Exception as exc:
                await msg.reply_text(f"error: {exc}")

        async def cmd_screen(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not await check_auth(update):
                return
            msg = update.effective_message
            await msg.reply_text("received")
            arg = (context.args[0].lower() if context.args else "next").strip()
            view_map = {
                "weather": ScreenView.WEATHER,
                "1": ScreenView.WEATHER,
                "calendar": ScreenView.CALENDAR,
                "cal": ScreenView.CALENDAR,
                "2": ScreenView.CALENDAR,
                "chores": ScreenView.CHORES,
                "tasks": ScreenView.CHORES,
                "3": ScreenView.CHORES,
                "status": ScreenView.SYSTEM_STATUS,
                "4": ScreenView.SYSTEM_STATUS,
            }
            try:
                if arg in view_map:
                    await self.controller.set_view(view_map[arg], manual=True)
                else:
                    await self.controller.cycle_view()

                preview = self.controller.preview_path
                if preview.exists():
                    with preview.open("rb") as fh:
                        await msg.reply_photo(
                            photo=fh,
                            caption=f"done — active screen: {self.controller.active_view.value}",
                        )
                else:
                    await msg.reply_text(f"done — active screen: {self.controller.active_view.value}")
            except Exception as exc:
                await msg.reply_text(f"error: {exc}")

        async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not await check_auth(update):
                return
            msg = update.effective_message
            await msg.reply_text("received")
            try:
                diag = self.controller.get_diagnostics()
                text = (
                    f"Host: {diag.hostname} ({diag.wifi_ip})\n"
                    f"Display: {diag.display_backend} [{diag.active_view.value}]\n"
                    f"Printer: {diag.printer_backend} ({diag.printer_ip}) "
                    f"({'ONLINE' if diag.printer_reachable else 'OFFLINE'})\n"
                    f"CPU: {diag.cpu_percent:.0f}% | RAM: {diag.memory_percent:.0f}%\n"
                    f"Next morning print: {diag.next_morning_print or 'Disabled'}\n"
                    f"Recent errors: {len(diag.recent_errors)}"
                )
                await msg.reply_text(text)
            except Exception as exc:
                await msg.reply_text(f"error: {exc}")

        async def handle_dynamic_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            """Dispatch any user-defined CLI command template with live status feedback."""
            if not await check_auth(update):
                return
            msg = update.effective_message
            cmd_name, raw_args = extract_command_and_args(msg.text or "")
            if not cmd_name:
                return

            await msg.reply_text("received")

            tpl = self.controller.storage.get_command_template(cmd_name)
            if not tpl or not tpl.enabled:
                await msg.reply_text(
                    f"error: Unknown command '/{cmd_name}'. Send /help to list available commands."
                )
                return

            if not await check_print_quota(update):
                return

            await msg.reply_text("generating")
            try:
                sender = update.effective_user.full_name if update.effective_user else "Telegram"
                job = await self.controller.execute_command_template(
                    template=tpl,
                    raw_args=raw_args,
                    sender=sender if self.controller.config.telegram.print_sender_header else "",
                    source="telegram",
                )
                if job.success:
                    self.controller.storage.record_telegram_print(update.effective_chat.id, command=f"/{cmd_name}")
                    await msg.reply_text("done")
                else:
                    await msg.reply_text(f"error: {job.error_message}")
            except Exception as exc:
                logger.warning("Dynamic command /%s failed: %s", cmd_name, exc)
                await msg.reply_text(f"error: {exc}")

        async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not await check_auth(update):
                return
            msg = update.effective_message
            text = (msg.text or "").strip()
            if not text:
                return
            await msg.reply_text("received")
            if not await check_print_quota(update):
                return
            await msg.reply_text("generating")
            try:
                sender = update.effective_user.full_name if update.effective_user else "Telegram"
                job = await self.controller.print_text_message(
                    text=text,
                    title="TELEGRAM MESSAGE",
                    sender=sender if self.controller.config.telegram.print_sender_header else "",
                    source="telegram",
                )
                if job.success:
                    self.controller.storage.record_telegram_print(update.effective_chat.id, command="text")
                    await msg.reply_text("done")
                else:
                    await msg.reply_text(f"error: {job.error_message}")
            except Exception as exc:
                await msg.reply_text(f"error: {exc}")

        async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
            if not await check_auth(update):
                return
            msg = update.effective_message
            file_obj = None
            if msg.photo:
                file_obj = await msg.photo[-1].get_file()
            elif msg.document and msg.document.mime_type and msg.document.mime_type.startswith("image/"):
                file_obj = await msg.document.get_file()
            if not file_obj:
                return

            await msg.reply_text("received")
            if not await check_print_quota(update):
                return
            await msg.reply_text("generating")
            try:
                raw_bytes = bytes(await file_obj.download_as_bytearray())
                sender = update.effective_user.full_name if update.effective_user else "Telegram"
                caption = (msg.caption or "").strip()
                tg_cfg = self.controller.config.telegram
                job = await self.controller.print_image_message(
                    image_bytes=raw_bytes,
                    caption=caption,
                    sender=sender if tg_cfg.print_sender_header else "",
                    dither=tg_cfg.default_dither,
                    contrast=tg_cfg.default_contrast,
                    source="telegram",
                )
                if job.success:
                    self.controller.storage.record_telegram_print(update.effective_chat.id, command="photo")
                    await msg.reply_text("done")
                else:
                    await msg.reply_text(f"error: {job.error_message}")
            except Exception as exc:
                await msg.reply_text(f"error: {exc}")

        try:
            app = Application.builder().token(config.bot_token.strip()).build()
            app.add_handler(CommandHandler(["start", "help"], cmd_help))
            app.add_handler(CommandHandler("print", cmd_print))
            app.add_handler(CommandHandler("morning", cmd_morning))
            app.add_handler(CommandHandler("chore", cmd_chore))
            app.add_handler(CommandHandler("screen", cmd_screen))
            app.add_handler(CommandHandler("status", cmd_status))
            # Any other /command resolves live against user-defined command templates
            app.add_handler(MessageHandler(filters.COMMAND, handle_dynamic_command))
            app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_photo))
            app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))

            await app.initialize()
            await app.start()
            if app.updater:
                await app.updater.start_polling(drop_pending_updates=True)

            self._app = app
            self._running = True
            logger.info("Telegram bot started successfully.")
        except Exception as exc:
            self._app = None
            self._running = False
            err = f"Failed to start Telegram bot: {exc}"
            logger.error(err)
            self.controller.record_error("telegram", err, "ERROR")

    async def stop(self) -> None:
        if self._app is not None:
            try:
                if self._app.updater and self._app.updater.running:
                    await self._app.updater.stop()
                await self._app.stop()
                await self._app.shutdown()
            except Exception as exc:
                logger.warning("Error stopping Telegram bot: %s", exc)
            finally:
                self._app = None
                self._running = False
