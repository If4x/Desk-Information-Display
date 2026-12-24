# Desk Information Display

A lightweight Python application for a **Raspberry Pi Zero 2W** paired with a **Waveshare 7.5" V2 4-Grayscale ePaper display (800×480)** and an **Epson TM-T88IV M129H** thermal POS printer (connected via a **USB-to-RS232 serial adapter**), fully testable on **Windows** with built-in hardware simulators.

## Key Features

- **4-Screen 4-Grayscale ePaper Interface** (cycled via a physical GPIO button on the Pi or a virtual button in the Web UI):
  1. **Weather** (default): Current date, location, today's 24-hour temperature curve, and a compact iconless multi-day forecast (Open-Meteo, no API key required).
  2. **Calendar**: Multi-column schedule grid with hourly timeslots and spanning event blocks (auto-synced via iCloud CalDAV).
  3. **Chores & Tasks**: Compact, readable chore list (local recurring chores + iCloud Reminders + Telegram-added chores).
  4. **System Status & Diagnostics**: Host/CPU/RAM/Disk/temp, Wi-Fi IP, USB-RS232 printer status (`OK`/`OFF`), sync timestamps, next morning print, and recent error logs.
  - Auto-returns to the default Weather screen after a configurable timeout.
- **Automated Morning Receipt**: Prints today's weather, calendar events, chores checklist, and custom note every morning on the Epson TM-T88IV.
- **Customizable Web UI**:
  - Live **800×480 ePaper simulator** & **80mm thermal receipt preview** + full **Print History** gallery.
  - **Screen Designer** (titles, layout, font scale, refresh interval, date/time format, forecast days, header/footer style).
  - **Receipt Designer** (schedule time, reorderable/toggleable sections, divider & checkbox styles, font scale, custom note/footer).
  - **Print Lab** to test text printing and B&W image dithering (**Atkinson**, **Floyd-Steinberg**, **Bayer 4×4**, **Threshold**).
- **Telegram Bot**:
  - Send any text message or photo/image to print it immediately (photos are EXIF-oriented, resized to 576px, and converted to crisp 1-bit B&W).
  - Commands: `/print`, `/morning`, `/chore`, `/screen [weather|calendar|chores|status|next]`, `/status`.
  - Chat ID whitelist for security.
- **Full Windows Dev & Simulator Mode**: Runs on Windows with zero Pi hardware using `MockDisplay`, `MockPrinter`, `MockButton`, and sample calendar/weather fallback data.

## Quick Start on Windows (Development & Simulation)

```powershell
# 1. Create and activate a virtual environment
python -m venv .venv
.\.venv\Scripts\Activate.ps1

# 2. Install dependencies
pip install -r requirements.txt

# 3. Run the application (starts in mock hardware mode by default)
python src/main.py
```

Open **http://localhost:8000** in your browser.

- Click **Press Hardware Button** to cycle between Weather, Calendar, Chores, and System Status.
- Click **Print Now** to generate a realistic simulated 80mm receipt in **Recent Print History**.
- Use **Screen Designer** and **Receipt Designer** to customize layouts with instant live previews.
- Use **Telegram & Print Lab** to upload any image and test Atkinson / Floyd-Steinberg / Bayer / Threshold B&W thermal conversion.

## Testing with the Real Epson TM-T88IV Printer on Windows

You can connect the **Epson TM-T88IV** directly to your Windows PC via the **FTDI FT232R USB-to-RS232 adapter** (with null-modem RS-232 cable) while keeping the ePaper display and GPIO button in mock simulator mode — no Windows printer driver is needed:

1. Open **Settings & Status → Hardware (Windows / Raspberry Pi)** in the Web UI (or set env vars in `.env`):
   - **POS Printer Backend**: `Epson TM-T88IV (USB-to-RS232 Serial)` (`DESK_PRINTER_BACKEND=escpos_serial`)
   - **Serial Port**: `auto` (auto-detects FTDI `VID:PID 0403:6001` on any COM port) or click **Scan USB Ports** to pin a specific port such as `COM15`
   - **RS232 Baudrate**: `38400 bps` (8N1)
   - **RS232 Flow Control**: `DTR / DSR` (`dsrdtr=True`, read timeout `2.0s`, write timeout `5.0s`)
   - **Print Rendering Mode**: `Fast Native ESC/POS (Recommended — 200 mm/s + Images)` — prints text/headers/banners/dividers at full hardware speed (~300–900 bytes instead of ~40 KB bitmaps) while still printing embedded photos and weather graphs via raster (`512 px`, 180 dpi)
2. Click **Save All Settings**, then click **Test Print** to send a raw ESC/POS verification slip (`ESC @`, `ESC t 16`, `ESC d 3`, `GS V 66 0` partial cut).

## Running Automated Tests

```powershell
pytest -v
```

## Raspberry Pi Zero 2W Deployment

See [docs/raspberry_pi_setup.md](docs/raspberry_pi_setup.md) for complete setup instructions covering:
- Connecting the **Epson TM-T88IV** via a **USB-to-RS232 serial adapter** (`/dev/ttyUSB0`, DTR/DSR flow control, `dialout` group).
- Enabling SPI & installing the Waveshare 7.5" V2 driver.
- Wiring the momentary push button to GPIO 17 + GND.
- Creating an Apple App-Specific Password (CalDAV) and an Apple Shortcuts automation for iCloud Reminders.
- Running automatically on boot with `systemd`.
