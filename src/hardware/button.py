"""Physical GPIO button (Raspberry Pi) + software virtual button (Windows/Web UI)."""

from __future__ import annotations

import logging
from typing import Callable, Optional

from src.models import HardwareConfig

logger = logging.getLogger(__name__)


class BaseButton:
    def __init__(self) -> None:
        self._callback: Optional[Callable[[], None]] = None

    @property
    def name(self) -> str:
        return "mock"

    def set_callback(self, callback: Callable[[], None]) -> None:
        self._callback = callback

    def trigger_press(self) -> None:
        if self._callback:
            self._callback()

    def close(self) -> None:
        pass


class MockButton(BaseButton):
    """Virtual button triggered via Web UI, REST API, or Telegram command."""

    @property
    def name(self) -> str:
        return "mock"


class GpioButton(BaseButton):
    """Raspberry Pi GPIO momentary push button (active-low with internal pull-up)."""

    def __init__(self, pin: int = 17, debounce_ms: int = 300) -> None:
        super().__init__()
        from gpiozero import Button  # type: ignore[import-not-found]

        self._pin = pin
        self._button = Button(pin, pull_up=True, bounce_time=max(0.05, debounce_ms / 1000.0))
        self._button.when_pressed = self._handle_hw_press
        logger.info("GpioButton initialized on GPIO %d (debounce %dms)", pin, debounce_ms)

    @property
    def name(self) -> str:
        return f"gpio(pin={self._pin})"

    def _handle_hw_press(self) -> None:
        logger.info("Hardware GPIO button pressed (GPIO %d)", self._pin)
        self.trigger_press()

    def close(self) -> None:
        try:
            self._button.close()
        except Exception:
            pass


def create_button(
    config: HardwareConfig,
    on_fallback: Optional[callable] = None,
) -> BaseButton:
    if config.button_backend == "gpio":
        try:
            return GpioButton(pin=config.button_gpio_pin, debounce_ms=config.button_debounce_ms)
        except Exception as exc:
            msg = f"GPIO button unavailable ({exc}); falling back to MockButton."
            logger.warning(msg)
            if on_fallback:
                on_fallback(msg)
    return MockButton()
