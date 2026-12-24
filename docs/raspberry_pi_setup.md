# Raspberry Pi Zero 2W Hardware & Deployment Guide

This guide covers deploying **Desk Information Display** on a **Raspberry Pi Zero 2W** with:
- **Waveshare 7.5" V2 4-Grayscale ePaper Display (800×480)** over SPI
- **Epson TM-T88IV M129H (RS232 serial interface)** connected via a **micro-USB OTG → USB-to-RS232 serial adapter**
- **Wi-Fi (`wlan0`)** for internet access (Weather, iCloud CalDAV, Telegram Bot, Web UI)
- **Momentary push button** connected to GPIO 17 & GND to cycle between the 4 screen views

---

## 1. Enable SPI & System Packages

```bash
sudo raspi-config
# Interface Options -> SPI -> Enable
# Reboot if prompted

sudo apt update
sudo apt install -y python3-venv python3-pip git libopenjp2-7 libtiff6 \
  fonts-dejavu-core liblgpio-dev
```

## 2. USB-to-RS232 Serial Connection to Epson TM-T88IV

### Step A: Check the printer's RS232 baudrate & flow control
1. Turn the TM-T88IV off, hold the **FEED** button, and turn it back on to print the **Self-Test / Configuration Sheet**.
2. Note the **Baud Rate** (typically `19200` or `38400` bps), **Data bits** (`8`), **Parity** (`None`), and **Handshaking** (`DTR/DSR`).
3. Make sure your RS232 cable is a **null-modem (crossover) DB9-to-DB25** cable if the printer has a 25-pin serial port (standard Epson serial cables already cross TX/RX and DTR/DSR).

### Step B: Detect the USB-to-RS232 adapter & grant serial permissions
Plug the USB-to-RS232 adapter into the Pi Zero 2W's USB OTG data port and verify Linux recognizes it:

```bash
ls -l /dev/ttyUSB* /dev/serial/by-id/*

# Grant your user permission to access serial ports (re-login or reboot after)
sudo usermod -aG dialout $USER
```

> **Tip:** If you ever unplug/replug USB devices, `/dev/serial/by-id/usb-...` is a persistent symlink that always points to your USB-to-RS232 adapter even if `/dev/ttyUSB0` changes to `/dev/ttyUSB1`. You can also click **Scan USB Ports** in **Web UI → Settings & Status**.

---

## 3. Install Python Environment & Waveshare 7.5" V2 Driver

```bash
cd ~
git clone <your-repo-url> Desk-Information-Display
cd Desk-Information-Display

python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt -r requirements-pi.txt

# Install Waveshare e-Paper Python library
git clone --depth 1 https://github.com/waveshareteam/e-Paper.git /tmp/waveshare-epaper
pip install /tmp/waveshare-epaper/RaspberryPi_JetsonNano/python/
rm -rf /tmp/waveshare-epaper
```

---

## 4. Wire the Push Button (View Switcher)

Connect a standard normally-open momentary push button between:
- **GPIO 17** (Physical Pin **11**)
- **GND** (Physical Pin **9** or **14**)

The software enables the Pi's internal pull-up resistor (`pull_up=True`) and 300ms software debounce. Pressing the button cycles:
1. **Weather** (default, with Date & forecast)
2. **Calendar** (upcoming events)
3. **Chores & Tasks**
4. **System Status & Errors**

(You can change the GPIO pin anytime in **Web UI → Settings & Status**.)

---

## 5. Enable Hardware Drivers in Web UI

Start the app once and open `http://<pi-wifi-ip>:8000`:
```bash
source .venv/bin/activate
python src/main.py
```

In **Settings & Status → Hardware**:
- **ePaper Display Backend**: `Waveshare 7.5" V2 (SPI on Pi)` (Color Mode: `4-Level Grayscale`)
- **POS Printer Backend**: `Epson TM-T88IV (USB-to-RS232 Serial)`
- **Serial Port**: `auto` (auto-detects FTDI `0403:6001`), `/dev/ttyUSB0`, or click **Scan USB Ports** to select your adapter
- **Baudrate & Flow Control**: Match your TM-T88IV self-test sheet (verified: `38400` bps, 8N1, `DTR / DSR`)
- **Print Rendering Mode**: `Fast Native ESC/POS` (full 200 mm/s hardware text + compact `GS v 0` raster only for embedded photos/graphs) or `Full Raster Bitmap` (WYSIWYG, slower over 38400 baud RS-232)
- **GPIO Button Backend**: `Raspberry Pi GPIO Button` (Pin `17`)

Click **Save All Settings**.

---

## 6. iCloud Calendar & Reminders Setup

### iCloud Calendar (CalDAV)
1. Go to [appleid.apple.com](https://appleid.apple.com) → **Sign-In and Security** → **App-Specific Passwords**.
2. Generate a password named `Desk Display`.
3. In Web UI → **Settings & Status → iCloud Calendar**:
   - Check **Enable iCloud CalDAV Calendar Sync**
   - Enter your Apple ID email and the generated `xxxx-xxxx-xxxx-xxxx` App-Specific Password.

### iCloud Reminders (Apple Shortcuts Automation)
Apple removed standard CalDAV VTODO access for upgraded iCloud Reminders. The cleanest, 2FA-free solution is an **Apple Shortcuts Automation** on your iPhone/iPad/Mac:
1. Open the **Shortcuts** app → **Automation** → **New Automation** → **Time of Day** (e.g., `06:55`, daily, *Run Immediately*).
2. Add actions:
   - **Find Reminders** where `Is Not Completed` is true (and optionally `Due Date is Today` or list is `Chores`).
   - **Repeat with Each** reminder → build a Dictionary with `title` (Title), `notes` (Notes), `list_name` (List), and add to a list.
   - **Get Contents of URL**:
     - URL: `http://<pi-wifi-ip>:8000/api/tasks/webhook`
     - Method: `POST`
     - Headers: `X-API-Key: <your Webhook API Key>` and `Content-Type: application/json`
     - Request Body (JSON): `{"tasks": <your list>}`

*(Alternatively, you can also install `pyicloud` and enable direct pyicloud Reminders in Settings, which requires entering an Apple 2FA code periodically in the Web UI.)*

---

## 7. Autostart on Boot (`systemd`)

Create `/etc/systemd/system/desk-display.service`:

```ini
[Unit]
Description=Desk Information Display (ePaper + Epson POS + Telegram)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=pi
WorkingDirectory=/home/pi/Desk-Information-Display
ExecStart=/home/pi/Desk-Information-Display/.venv/bin/python src/main.py --host 0.0.0.0 --port 8000
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

Enable and start:
```bash
sudo systemctl daemon-reload
sudo systemctl enable --now desk-display.service
sudo journalctl -u desk-display.service -f
```
