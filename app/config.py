"""Global configuration constants for UPS Monitor."""

import os

# USB HID Vendor ID & Product ID (ExeGate / RichComm Megatec F protocol)
VENDOR_ID = 0x0665
PRODUCT_ID = 0x5161

# Local PC Server defaults (fallback if UPS plugged directly into PC)
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000

# 24/7 TV Box Home Server defaults (overridable via environment variables)
BOX_HOST = os.environ.get("UPS_BOX_HOST", "192.168.0.103")
BOX_PORT = int(os.environ.get("UPS_BOX_PORT", "8089"))

# File paths & limits
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_FILE = os.path.join(PROJECT_ROOT, "ups_power_events.csv")
MAX_HISTORY_POINTS = 120
MAX_EVENTS = 100
POLL_INTERVAL_SEC = 1.0  # Polling rate for USB HID
