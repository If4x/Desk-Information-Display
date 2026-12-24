"""System diagnostics & health snapshot for View 3 (ePaper) and Web UI."""

from __future__ import annotations

import platform
import socket
import time
from pathlib import Path
from typing import Optional

import psutil

from src.models import AppConfig, ScreenView, SystemDiagnostics
from src.storage import Storage

_START_TIME = time.time()


def _detect_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.5)
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        try:
            return socket.gethostbyname(socket.gethostname())
        except OSError:
            return "127.0.0.1"


def _read_cpu_temp_c() -> Optional[float]:
    thermal = Path("/sys/class/thermal/thermal_zone0/temp")
    if thermal.exists():
        try:
            milli_c = int(thermal.read_text(encoding="utf-8").strip())
            return round(milli_c / 1000.0, 1)
        except (OSError, ValueError):
            return None
    return None


def collect_system_diagnostics(
    config: AppConfig,
    storage: Storage,
    display_backend: str,
    printer_backend: str,
    printer_reachable: bool,
    telegram_running: bool,
    active_view: ScreenView,
    last_weather_sync: Optional[str],
    last_calendar_sync: Optional[str],
    last_tasks_sync: Optional[str],
    last_morning_print: Optional[str],
    next_morning_print: Optional[str],
    printer_endpoint: Optional[str] = None,
) -> SystemDiagnostics:
    try:
        cpu = psutil.cpu_percent(interval=None)
    except Exception:
        cpu = 0.0
    try:
        mem = psutil.virtual_memory().percent
    except Exception:
        mem = 0.0
    try:
        disk = psutil.disk_usage("/").percent
    except Exception:
        disk = 0.0

    if not printer_endpoint:
        if printer_backend == "escpos_serial":
            printer_endpoint = f"{config.hardware.printer_serial_port} @{config.hardware.printer_baudrate}"
        elif printer_backend == "escpos_network":
            printer_endpoint = f"{config.hardware.printer_host}:{config.hardware.printer_port}"
        else:
            printer_endpoint = "mock"

    return SystemDiagnostics(
        hostname=socket.gethostname(),
        platform=f"{platform.system()} {platform.release()}",
        uptime_seconds=int(time.time() - _START_TIME),
        cpu_percent=cpu,
        memory_percent=mem,
        disk_percent=disk,
        cpu_temp_c=_read_cpu_temp_c(),
        wifi_ip=_detect_local_ip(),
        printer_ip=printer_endpoint,
        printer_reachable=printer_reachable,
        printer_backend=printer_backend,
        display_backend=display_backend,
        telegram_running=telegram_running,
        last_calendar_sync=last_calendar_sync,
        last_weather_sync=last_weather_sync,
        last_tasks_sync=last_tasks_sync,
        last_morning_print=last_morning_print,
        next_morning_print=next_morning_print,
        active_view=active_view,
        recent_errors=storage.list_errors(limit=config.screen.max_status_errors),
    )
