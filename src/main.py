"""Main entrypoint for Desk Information Display (Windows dev simulator & Raspberry Pi Zero 2W)."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Ensure project root is importable when running `python src/main.py`
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import uvicorn

from src.app import create_app
from src.config import LOG_DIR, ensure_directories


def configure_logging(level: str = "INFO") -> None:
    ensure_directories()
    log_file = LOG_DIR / "desk_display.log"
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"

    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
        RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=3, encoding="utf-8"),
    ]
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format=fmt,
        handlers=handlers,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Desk Information Display — ePaper & Epson POS Controller")
    parser.add_argument("--host", default=os.environ.get("DESK_HOST", "0.0.0.0"), help="Web UI bind host")
    parser.add_argument("--port", type=int, default=int(os.environ.get("DESK_PORT", "8000")), help="Web UI port")
    parser.add_argument("--log-level", default="INFO", help="Logging level (DEBUG, INFO, WARNING, ERROR)")
    args = parser.parse_args()

    configure_logging(args.log_level)
    app = create_app()
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level.lower())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
