"""Path management and configuration loading/saving."""

from __future__ import annotations

import os
import platform
from pathlib import Path
from typing import TYPE_CHECKING

from src.models import AppConfig

if TYPE_CHECKING:
    from src.storage import Storage

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DB_DIR = PROJECT_ROOT / "db"
LOG_DIR = PROJECT_ROOT / "log"
PREVIEW_DIR = DB_DIR / "previews"
RECEIPTS_DIR = DB_DIR / "receipts"
DB_PATH = DB_DIR / "desk_display.db"


def ensure_directories() -> None:
    for directory in (DB_DIR, LOG_DIR, PREVIEW_DIR, RECEIPTS_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def is_raspberry_pi() -> bool:
    if platform.system().lower() != "linux":
        return False
    model_path = Path("/proc/device-tree/model")
    if model_path.exists():
        try:
            return "raspberry pi" in model_path.read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            return False
    return False


def _load_dotenv_into_environ() -> None:
    env_file = PROJECT_ROOT / ".env"
    if not env_file.exists():
        return
    try:
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError:
        pass


def apply_env_overrides(config: AppConfig) -> AppConfig:
    """Apply optional DESK_* environment variables on top of stored config."""
    _load_dotenv_into_environ()

    display_backend = os.environ.get("DESK_DISPLAY_BACKEND", "").strip()
    if display_backend in ("mock", "waveshare_epd7in5_v2"):
        config.hardware.display_backend = display_backend  # type: ignore[assignment]

    printer_backend = os.environ.get("DESK_PRINTER_BACKEND", "").strip()
    if printer_backend in ("mock", "escpos_serial", "escpos_network"):
        config.hardware.printer_backend = printer_backend  # type: ignore[assignment]

    if os.environ.get("DESK_PRINTER_SERIAL_PORT"):
        config.hardware.printer_serial_port = os.environ["DESK_PRINTER_SERIAL_PORT"].strip()
    if os.environ.get("DESK_PRINTER_BAUDRATE"):
        try:
            config.hardware.printer_baudrate = int(os.environ["DESK_PRINTER_BAUDRATE"].strip())
        except ValueError:
            pass

    printer_flow = os.environ.get("DESK_PRINTER_FLOW_CONTROL", "").strip()
    if printer_flow in ("dsrdtr", "rtscts", "xonxoff", "none"):
        config.hardware.printer_flow_control = printer_flow  # type: ignore[assignment]

    printer_mode = os.environ.get("DESK_PRINTER_MODE", "").strip()
    if printer_mode in ("raster", "escpos_text"):
        config.hardware.printer_mode = printer_mode  # type: ignore[assignment]

    printer_img_quality = os.environ.get("DESK_PRINTER_IMAGE_QUALITY", "").strip()
    if printer_img_quality in ("fast", "balanced", "fine"):
        config.hardware.printer_image_quality = printer_img_quality  # type: ignore[assignment]

    button_backend = os.environ.get("DESK_BUTTON_BACKEND", "").strip()
    if button_backend in ("mock", "gpio"):
        config.hardware.button_backend = button_backend  # type: ignore[assignment]

    if os.environ.get("DESK_PRINTER_HOST"):
        config.hardware.printer_host = os.environ["DESK_PRINTER_HOST"].strip()

    if os.environ.get("DESK_ICLOUD_USERNAME"):
        config.icloud.username = os.environ["DESK_ICLOUD_USERNAME"].strip()
    if os.environ.get("DESK_ICLOUD_APP_PASSWORD"):
        config.icloud.app_password = os.environ["DESK_ICLOUD_APP_PASSWORD"].strip()
    if os.environ.get("DESK_WEBHOOK_API_KEY"):
        config.icloud.webhook_api_key = os.environ["DESK_WEBHOOK_API_KEY"].strip()
    if os.environ.get("DESK_TELEGRAM_BOT_TOKEN"):
        config.telegram.bot_token = os.environ["DESK_TELEGRAM_BOT_TOKEN"].strip()

    return config


def load_config(storage: Storage) -> AppConfig:
    raw = storage.get_setting("app_config")
    if raw:
        try:
            config = AppConfig.model_validate_json(raw)
        except Exception:
            config = AppConfig()
    else:
        config = AppConfig()
        # Safe defaults: on Windows always mock; even on Pi start safe unless configured
        storage.set_setting("app_config", config.model_dump_json())
    return apply_env_overrides(config)


def save_config(storage: Storage, config: AppConfig) -> AppConfig:
    validated = AppConfig.model_validate(config.model_dump())
    storage.set_setting("app_config", validated.model_dump_json())
    return validated
