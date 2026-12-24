"""Shared domain models and configuration schemas for Desk Information Display."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator


class ScreenView(str, Enum):
    WEATHER = "weather"
    CALENDAR = "calendar"
    CHORES = "chores"
    SYSTEM_STATUS = "system_status"


SCREEN_VIEW_ORDER: list[ScreenView] = [
    ScreenView.WEATHER,
    ScreenView.CALENDAR,
    ScreenView.CHORES,
    ScreenView.SYSTEM_STATUS,
]


class DitherMethod(str, Enum):
    ATKINSON = "atkinson"
    FLOYD_STEINBERG = "floyd_steinberg"
    BAYER = "bayer"
    THRESHOLD = "threshold"


class CalendarEvent(BaseModel):
    uid: str = ""
    title: str
    start: datetime
    end: Optional[datetime] = None
    all_day: bool = False
    location: str = ""
    calendar_name: str = ""


class TaskItem(BaseModel):
    id: str
    title: str
    notes: str = ""
    source: Literal["local", "webhook", "pyicloud", "caldav", "telegram"] = "local"
    due_date: Optional[str] = None  # YYYY-MM-DD
    due_time: Optional[str] = None  # HH:MM
    completed: bool = False
    recurrence: Literal["once", "daily", "weekdays", "weekends", "weekly"] = "daily"
    days_of_week: list[int] = Field(default_factory=list)  # 0=Mon..6=Sun (for weekly)
    priority: int = 0
    list_name: str = "Chores"


class HourlyTempPoint(BaseModel):
    hour: int  # 0..23
    temp: float


class ForecastDay(BaseModel):
    date: str  # YYYY-MM-DD
    day_label: str
    temp_min: float
    temp_max: float
    weather_code: int
    condition: str
    precip_prob: Optional[int] = None


class WeatherData(BaseModel):
    location_name: str
    temperature: float
    feels_like: float
    humidity: Optional[int] = None
    wind_speed: Optional[float] = None
    weather_code: int = 0
    condition: str = "Clear"
    unit: Literal["C", "F"] = "C"
    fetched_at: datetime = Field(default_factory=datetime.now)
    forecast: list[ForecastDay] = Field(default_factory=list)
    hourly_today: list[HourlyTempPoint] = Field(default_factory=list)
    is_mock: bool = False


class ErrorRecord(BaseModel):
    id: Optional[int] = None
    timestamp: datetime = Field(default_factory=datetime.now)
    component: str
    level: Literal["WARNING", "ERROR"] = "ERROR"
    message: str


class PrintJobRecord(BaseModel):
    id: Optional[int] = None
    timestamp: datetime = Field(default_factory=datetime.now)
    source: str  # morning, web_ui, telegram, api
    title: str
    preview_file: str  # filename inside db/receipts/
    success: bool = True
    error_message: str = ""


class SystemDiagnostics(BaseModel):
    hostname: str
    platform: str
    uptime_seconds: int
    cpu_percent: float
    memory_percent: float
    disk_percent: float
    cpu_temp_c: Optional[float] = None
    wifi_ip: str = "N/A"
    printer_ip: str = ""
    printer_reachable: bool = False
    printer_backend: str = "mock"
    display_backend: str = "mock"
    telegram_running: bool = False
    last_calendar_sync: Optional[str] = None
    last_weather_sync: Optional[str] = None
    last_tasks_sync: Optional[str] = None
    last_morning_print: Optional[str] = None
    next_morning_print: Optional[str] = None
    active_view: ScreenView = ScreenView.WEATHER
    recent_errors: list[ErrorRecord] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Customizable Configuration Schemas (editable in Web UI)
# ---------------------------------------------------------------------------

class HardwareConfig(BaseModel):
    display_backend: Literal["mock", "waveshare_epd7in5_v2"] = "mock"
    display_rotation: Literal[0, 90, 180, 270] = 0
    display_grayscale_mode: Literal["4gray", "1bit"] = "4gray"
    printer_backend: Literal["mock", "escpos_serial", "escpos_network"] = "mock"
    printer_serial_port: str = "auto"  # "auto" (FTDI 0403:6001), "COM15" (Windows), or "/dev/ttyUSB0" (Pi)
    printer_baudrate: int = 38400
    printer_flow_control: Literal["dsrdtr", "rtscts", "xonxoff", "none"] = "dsrdtr"
    printer_read_timeout: float = Field(default=2.0, ge=0.2, le=30.0)
    printer_write_timeout: float = Field(default=5.0, ge=0.5, le=60.0)
    printer_feed_lines: int = Field(default=3, ge=0, le=20)
    printer_host: str = "192.168.10.2"
    printer_port: int = 9100
    printer_width_px: int = 512  # 80mm Epson TM-T88IV printable width (180 dpi)
    printer_mode: Literal["raster", "escpos_text"] = "escpos_text"
    printer_image_quality: Literal["fast", "balanced", "fine"] = "fast"
    printer_cut_paper: bool = True
    button_backend: Literal["mock", "gpio"] = "mock"
    button_gpio_pin: int = 17
    button_debounce_ms: int = 300


class WeatherConfig(BaseModel):
    enabled: bool = True
    location_name: str = "Berlin"
    latitude: float = 52.52
    longitude: float = 13.405
    unit: Literal["C", "F"] = "C"
    use_mock_fallback: bool = True


class ICloudConfig(BaseModel):
    caldav_enabled: bool = False
    caldav_url: str = "https://caldav.icloud.com/"
    username: str = ""
    app_password: str = ""
    calendar_names: list[str] = Field(default_factory=list)  # empty = all calendars
    days_ahead: int = 3
    caldav_reminders_enabled: bool = True
    pyicloud_enabled: bool = False
    pyicloud_password: str = ""
    webhook_api_key: str = "desk-display-secret"
    use_sample_data_when_unconfigured: bool = True


class ChatPrintLimit(BaseModel):
    chat_id: int
    label: str = ""
    max_prints: int = Field(default=5, ge=1, le=10000)
    period: Literal["hour", "day", "week"] = "day"
    enabled: bool = True


class TelegramConfig(BaseModel):
    enabled: bool = False
    bot_token: str = ""
    allowed_chat_ids: list[int] = Field(default_factory=list)  # empty = warn / block unless allow_all
    allow_all_chats: bool = False
    print_sender_header: bool = True
    default_dither: DitherMethod = DitherMethod.ATKINSON
    default_contrast: float = 1.15
    chat_print_limits: list[ChatPrintLimit] = Field(default_factory=list)


class ScreenDesignConfig(BaseModel):
    # Global screen settings
    date_format: str = "%A, %d %b %Y"
    refresh_interval_minutes: int = Field(default=15, ge=1, le=180)
    auto_return_seconds: int = Field(default=60, ge=0, le=3600)  # 0 = stay on chosen view
    font_scale: float = Field(default=1.0, ge=0.75, le=1.4)

    # View 1: Weather
    show_weather_forecast: bool = True
    forecast_days: int = Field(default=4, ge=0, le=4)

    # View 2: Calendar
    calendar_days: int = Field(default=3, ge=2, le=5)
    calendar_start_hour: int = Field(default=8, ge=0, le=12)
    calendar_end_hour: int = Field(default=20, ge=14, le=24)
    max_calendar_events: int = Field(default=20, ge=1, le=50)
    show_event_location: bool = True

    # View 3: Chores
    show_completed_chores: bool = True
    show_chore_source_badge: bool = True
    max_chores_display: int = Field(default=10, ge=1, le=20)

    # View 4: System Status
    max_status_errors: int = Field(default=5, ge=1, le=12)


def build_default_morning_body(design: "ReceiptDesignConfig") -> str:
    """Synthesize a clean editable template body from morning receipt section settings."""
    sections: list[str] = []
    for section in design.section_order:
        if section == "weather" and design.show_weather:
            sections.append("# WEATHER\n{{weather days=1}}")
        elif section == "calendar" and design.show_calendar:
            sections.append("# TODAY'S SCHEDULE\n{{calendar days=1 day=today heading=false}}")
        elif section == "chores" and design.show_chores:
            sections.append("# TODAY'S CHORES & TASKS\n{{reminders day=today}}")
        elif section == "notes" and design.show_notes and design.custom_note.strip():
            note_lines = [
                f"^ {ln.strip()}"
                for ln in design.custom_note.strip().splitlines()
                if ln.strip()
            ]
            if note_lines:
                sections.append("---\n" + "\n".join(note_lines))
    return "\n\n".join(sections)


class ReceiptDesignConfig(BaseModel):
    morning_print_enabled: bool = True
    morning_print_time: str = "07:00"  # HH:MM 24h
    header_title: str = "GOOD MORNING"
    header_subtitle: str = "Daily Briefing"
    show_date: bool = True
    date_format: str = "%A, %d %B %Y"
    divider_style: Literal["double", "dashed", "dotted", "solid", "stars", "none"] = "dashed"
    font_scale: float = Field(default=1.0, ge=0.75, le=1.4)
    checkbox_style: Literal["box", "circle", "brackets"] = "box"

    # Legacy section settings (auto-migrated into `body` when `body` is unset)
    section_order: list[Literal["weather", "calendar", "chores", "notes"]] = Field(
        default_factory=lambda: ["weather", "calendar", "chores", "notes"]
    )
    show_weather: bool = True
    show_calendar: bool = True
    show_chores: bool = True
    show_notes: bool = True
    custom_note: str = "Have a productive day!"
    footer_text: str = "Desk Information Display"
    body: Optional[str] = None

    @model_validator(mode="after")
    def _ensure_template_body(self) -> "ReceiptDesignConfig":
        if self.body is None:
            self.body = build_default_morning_body(self)
        return self


class CommandParameter(BaseModel):
    name: str
    short: str = ""  # optional single-letter short flag, e.g. "d" for -d
    default: str = ""
    description: str = ""


class CommandTemplate(BaseModel):
    id: str = ""
    command: str  # without leading "/", lowercase alphanumeric/underscore
    name: str
    description: str = ""
    usage: str = ""
    enabled: bool = True
    header_title: str = ""
    header_subtitle: str = ""
    show_date: bool = True
    divider_style: Literal["double", "dashed", "dotted", "solid", "stars", "none"] = "dashed"
    font_scale: float = Field(default=1.0, ge=0.75, le=1.4)
    footer_text: str = ""
    parameters: list[CommandParameter] = Field(default_factory=list)
    body: str = ""


class AppConfig(BaseModel):
    hardware: HardwareConfig = Field(default_factory=HardwareConfig)
    weather: WeatherConfig = Field(default_factory=WeatherConfig)
    icloud: ICloudConfig = Field(default_factory=ICloudConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    screen: ScreenDesignConfig = Field(default_factory=ScreenDesignConfig)
    receipt: ReceiptDesignConfig = Field(default_factory=ReceiptDesignConfig)
