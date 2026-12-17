import os
import sys
import time
import glob
import fcntl
import ctypes
import subprocess
import threading
import logging
import csv
import json
from datetime import datetime, timedelta
from collections import deque
import requests

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")


# Linux USBDEVFS ioctl definitions
class usbdevfs_ctrltransfer(ctypes.Structure):
    _fields_ = [
        ("bRequestType", ctypes.c_uint8),
        ("bRequest", ctypes.c_uint8),
        ("wValue", ctypes.c_uint16),
        ("wIndex", ctypes.c_uint16),
        ("wLength", ctypes.c_uint16),
        ("timeout", ctypes.c_uint32),
        ("data", ctypes.c_void_p),
    ]


class usbdevfs_bulktransfer(ctypes.Structure):
    _fields_ = [
        ("ep", ctypes.c_uint32),
        ("len", ctypes.c_uint32),
        ("timeout", ctypes.c_uint32),
        ("data", ctypes.c_void_p),
    ]


USBDEVFS_CLAIMINTERFACE = (2 << 30) | (ord("U") << 8) | 15 | (4 << 16)
USBDEVFS_CONTROL = (3 << 30) | (ord("U") << 8) | 0 | (ctypes.sizeof(usbdevfs_ctrltransfer) << 16)
USBDEVFS_BULK = (3 << 30) | (ord("U") << 8) | 2 | (ctypes.sizeof(usbdevfs_bulktransfer) << 16)


def normalize_battery_voltage(batt_v: float, batt_mode: str = "auto") -> tuple:
    try:
        v = float(batt_v)
    except (TypeError, ValueError):
        return 0.0, 1.0

    mode = (batt_mode or "auto").lower()
    if mode == "24v":
        divisor = 2.0
    elif mode == "36v":
        divisor = 3.0
    elif mode == "48v":
        divisor = 4.0
    elif mode == "12v":
        divisor = 1.0
    else:  # auto
        if v > 36.0:
            divisor = 4.0
        elif v > 18.0:
            divisor = 2.0
        else:
            divisor = 1.0
    return (v / divisor if divisor > 0 else v), divisor


def estimate_battery_pct(batt_v: float, on_battery: bool, is_batt_low: bool, batt_mode: str = "auto") -> int:
    norm_v, _ = normalize_battery_voltage(batt_v, batt_mode)
    v = norm_v

    if is_batt_low:
        return max(0, min(10, int(round((v - 10.0) * 8))))

    if not on_battery:
        if v >= 12.70: return 100
        if v >= 12.55: return 97
        if v >= 12.40: return 92
        if v >= 12.25: return 85
        if v >= 12.10: return 75
        if v >= 11.95: return 65
        if v >= 11.80: return 50
        if v >= 11.55: return 35
        if v >= 11.25: return 20
        return 10

    points = [
        (12.60, 100), (12.45, 90), (12.30, 80), (12.15, 70),
        (12.00, 55), (11.80, 40), (11.55, 25), (11.25, 12), (10.20, 0),
    ]
    if v >= points[0][0]: return 100
    if v <= points[-1][0]: return 0
    for i in range(len(points) - 1):
        v_hi, p_hi = points[i]
        v_lo, p_lo = points[i + 1]
        if v_lo <= v <= v_hi:
            span = v_hi - v_lo
            t = (v - v_lo) / span if span else 0.0
            return int(round(p_lo + t * (p_hi - p_lo)))
    return 0


class BoxUPSDriver:
    def __init__(self, data_dir="/data/data/com.termux/files/home/exegate_ups_monitor"):
        self.data_dir = data_dir
        os.makedirs(self.data_dir, exist_ok=True)
        self.log_file = os.path.join(self.data_dir, "ups_power_events.csv")
        self.chat_file = os.path.join(self.data_dir, "telegram_chats.json")
        self.fd = None
        self._usb_intf_name = None
        self.running = False
        self.thread = None
        self.tg_thread = None
        self.lock = threading.Lock()
        self._seq = 0

        # Dedicated ExeGate UPS Telegram Bot
        self.config_file = os.path.join(self.data_dir, "bot_config.json")
        self.tg_token = os.environ.get("TG_BOT_TOKEN", "")
        self.tg_chat_ids = set()
        self.tg_enabled = True
        self._load_config()
        self._load_chat_ids()

        self.ui_settings_file = os.path.join(self.data_dir, "ui_settings.json")
        self.ui_settings = {
            "electricity_tariff": 1.94,
            "self_consumption_watts": 15.0,
            "accumulated_kwh": 0.0,
            "language": "ru",
            "ups_model": "UNB-1200",
            "ups_rated_watts": 750,
            "ups_model_name": "ExeGate SpecialPro UNB-1200",
            "ups_battery_mode": "auto",
            "toast_notif_enabled": False,
            "sound_enabled": False,
        }
        try:
            if os.path.exists(self.ui_settings_file):
                with open(self.ui_settings_file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        self.ui_settings.update(loaded)
        except Exception as e:
            logging.error(f"Error loading ui_settings.json: {e}")

        self.rated_watts = int(self.ui_settings.get("ups_rated_watts", 750) or 750)
        self.accumulated_kwh = float(self.ui_settings.get("accumulated_kwh", 0.0) or 0.0)
        self.last_save_kwh_time = time.monotonic()

        self.current_status = {
            "connected": False,
            "timestamp": None,
            "time_short": "--:--:--",
            "seq": 0,
            "in_v": 0.0,
            "fault_v": 0.0,
            "out_v": 0.0,
            "load_pct": 0,
            "load_watts": 0,
            "rated_watts": self.rated_watts,
            "ups_model_name": self.ui_settings.get("ups_model_name", "ExeGate SpecialPro UNB-1200"),
            "freq": 0.0,
            "batt_v": 0.0,
            "batt_pct": 0,
            "temp": 0.0,
            "status_bits": "00000000",
            "raw_frame": "",
            "telemetry_frozen": False,
            "freeze_sec": 0.0,
            "is_battery": False,
            "is_batt_low": False,
            "is_avr": False,
            "is_avr_boost": False,
            "is_avr_trim": False,
            "mode_code": "DISCONNECTED",
            "mode_title": "Connecting...",
            "mode_title_ru": "Подключение...",
            "mode_desc": "Waiting for USB UPS connection",
            "mode_desc_ru": "Ожидание связи с ИБП по USB",
            "status_color": "#9ca3af",
        }

        self.history = deque(maxlen=120)
        self.events = deque(maxlen=100)
        self.last_mode_code = None
        self.last_poll_time = time.monotonic()
        self.last_avr_tg_time = -1e9
        self.avr_tg_cooldown_sec = 1800.0  # 30 min cooldown for severe AVR alerts
        self.avr_tg_low_v_threshold = 195.0
        self.avr_tg_high_v_threshold = 250.0

        self.energy_status = {
            "load_watts": 0.0,
            "self_watts": float(self.ui_settings.get("self_consumption_watts", 15.0)),
            "total_watts": 0.0,
            "tariff": float(self.ui_settings.get("electricity_tariff", 1.94)),
            "cost_per_hour": 0.0,
            "cost_per_day": 0.0,
            "cost_per_month": 0.0,
            "accumulated_kwh": round(self.accumulated_kwh, 4),
            "accumulated_cost": round(self.accumulated_kwh * float(self.ui_settings.get("electricity_tariff", 1.94)), 2),
        }

        self._load_csv_events()

    def _atomic_write_json(self, path: str, data) -> None:
        tmp_path = f"{path}.{os.getpid()}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, path)
        except Exception as e:
            logging.error(f"Error saving {path}: {e}")
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass

    def save_ui_settings(self, new_settings: dict) -> dict:
        if not isinstance(new_settings, dict):
            raise ValueError("Settings payload must be a JSON object")

        with self.lock:
            if "electricity_tariff" in new_settings:
                val = float(new_settings["electricity_tariff"])
                self.ui_settings["electricity_tariff"] = max(0.0, min(10000.0, val))
                self.energy_status["tariff"] = self.ui_settings["electricity_tariff"]
            if "self_consumption_watts" in new_settings:
                val = float(new_settings["self_consumption_watts"])
                self.ui_settings["self_consumption_watts"] = max(0.0, min(1000.0, val))
                self.energy_status["self_watts"] = self.ui_settings["self_consumption_watts"]
            if "accumulated_kwh" in new_settings:
                val = max(0.0, float(new_settings["accumulated_kwh"]))
                self.accumulated_kwh = val
                self.ui_settings["accumulated_kwh"] = round(val, 4)
            if "language" in new_settings and str(new_settings["language"]).lower() in ("en", "ru"):
                self.ui_settings["language"] = str(new_settings["language"]).lower()
            if "ups_rated_watts" in new_settings:
                w = max(50, min(20000, int(float(new_settings["ups_rated_watts"]))))
                self.ui_settings["ups_rated_watts"] = w
                self.rated_watts = w
            if "ups_model" in new_settings:
                self.ui_settings["ups_model"] = str(new_settings["ups_model"]).strip()[:80]
            if "ups_model_name" in new_settings:
                self.ui_settings["ups_model_name"] = str(new_settings["ups_model_name"]).strip()[:80]
            if "ups_battery_mode" in new_settings:
                bm = str(new_settings["ups_battery_mode"]).lower().strip()
                if bm in ("auto", "12v", "24v", "36v", "48v"):
                    self.ui_settings["ups_battery_mode"] = bm
            if "toast_notif_enabled" in new_settings:
                self.ui_settings["toast_notif_enabled"] = bool(new_settings["toast_notif_enabled"])
            if "sound_enabled" in new_settings:
                self.ui_settings["sound_enabled"] = bool(new_settings["sound_enabled"])

            self._atomic_write_json(self.ui_settings_file, self.ui_settings)
            return dict(self.ui_settings)

    def reset_accumulated_kwh(self) -> None:
        with self.lock:
            self.accumulated_kwh = 0.0
            self.ui_settings["accumulated_kwh"] = 0.0
            self.energy_status["accumulated_kwh"] = 0.0
            self.energy_status["accumulated_cost"] = 0.0
            self._atomic_write_json(self.ui_settings_file, self.ui_settings)

    def _load_config(self):
        if os.path.exists(self.config_file):
            try:
                with open(self.config_file, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
                    if not self.tg_token:
                        self.tg_token = cfg.get("telegram_bot_token", "")
                    chats = cfg.get("telegram_chat_ids", [])
                    if isinstance(chats, list):
                        self.tg_chat_ids.update(str(x) for x in chats)
            except Exception as e:
                logging.error(f"Error loading bot_config.json: {e}")
        self.tg_enabled = bool(self.tg_token)

    def _load_chat_ids(self):
        if os.path.exists(self.chat_file):
            try:
                with open(self.chat_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, list):
                        self.tg_chat_ids.update(str(x) for x in data)
            except Exception as e:
                logging.error(f"Error loading chat ids: {e}")

    def _save_chat_ids(self):
        self._atomic_write_json(self.chat_file, list(self.tg_chat_ids))

    def _load_csv_events(self):
        if not os.path.exists(self.log_file):
            return
        try:
            with open(self.log_file, "r", encoding="utf-8", errors="ignore") as f:
                reader = csv.reader(f)
                next(reader, None)
                rows = list(reader)
                for r in rows[-100:]:
                    if len(r) >= 6 and r[0] and not r[0].startswith("Timestamp"):
                        try:
                            self.events.appendleft({
                                "timestamp": r[0],
                                "time_short": r[0].split(" ")[1] if " " in r[0] else r[0],
                                "mode": r[1],
                                "in_v": float(r[2]) if r[2] else 0.0,
                                "out_v": float(r[3]) if r[3] else 0.0,
                                "load_pct": int(float(r[4])) if r[4] else 0,
                                "batt_v": float(r[5]) if r[5] else 0.0,
                            })
                        except (ValueError, IndexError):
                            continue
        except Exception as e:
            logging.error(f"Error loading CSV events: {e}")

    def compute_analytics(self, period: str = "7d") -> dict:
        now = datetime.now()
        if period == "24h":
            start_date = now - timedelta(hours=24)
        elif period == "7d":
            start_date = now - timedelta(days=7)
        elif period == "30d":
            start_date = now - timedelta(days=30)
        else:
            period = "all"
            start_date = datetime.min

        rows = []
        if os.path.exists(self.log_file):
            try:
                with open(self.log_file, "r", encoding="utf-8", errors="ignore") as f:
                    reader = csv.reader(f)
                    next(reader, None)
                    for r in reader:
                        if len(r) >= 4 and r[0] and not r[0].startswith("Timestamp"):
                            try:
                                dt = datetime.strptime(r[0].strip(), "%Y-%m-%d %H:%M:%S")
                                if dt >= start_date:
                                    rows.append({
                                        "dt": dt,
                                        "mode": (r[1] or "").upper(),
                                        "in_v": float(r[2]) if r[2] else 0.0,
                                        "out_v": float(r[3]) if r[3] else 0.0,
                                        "load_pct": float(r[4]) if len(r) > 4 and r[4] else 0.0,
                                    })
                            except Exception:
                                pass
            except Exception:
                pass

        rows.sort(key=lambda x: x["dt"])

        battery_events = 0
        avr_events = 0
        avr_boost = 0
        avr_trim = 0
        online_events = 0
        batt_duration_sec = 0.0
        valid_voltages = []
        hourly = [0] * 24
        daily_map = {}

        first_dt = rows[0]["dt"] if rows else now
        curr = (start_date if period != "all" else first_dt).date()
        end_curr = now.date()
        while curr <= end_curr:
            d_str = curr.strftime("%Y-%m-%d")
            daily_map[d_str] = {
                "date": d_str,
                "label": curr.strftime("%d.%m"),
                "battery": 0,
                "avr": 0,
                "total": 0,
            }
            curr += timedelta(days=1)

        for i, r in enumerate(rows):
            m = r["mode"]
            h = r["dt"].hour
            d_str = r["dt"].strftime("%Y-%m-%d")
            if 0 <= h < 24:
                hourly[h] += 1

            if d_str not in daily_map:
                daily_map[d_str] = {
                    "date": d_str,
                    "label": r["dt"].strftime("%d.%m"),
                    "battery": 0,
                    "avr": 0,
                    "total": 0,
                }
            daily_map[d_str]["total"] += 1

            if "BATT" in m or "АКБ" in m or "БАТАР" in m:
                battery_events += 1
                daily_map[d_str]["battery"] += 1
                if i + 1 < len(rows):
                    delta = (rows[i + 1]["dt"] - r["dt"]).total_seconds()
                    batt_duration_sec += delta if 0 < delta < 3600 else 30.0
                else:
                    batt_duration_sec += 30.0
            elif "AVR" in m or "СТАБИЛ" in m or "BOOST" in m or "TRIM" in m:
                avr_events += 1
                daily_map[d_str]["avr"] += 1
                if "TRIM" in m or "ПОНИЖ" in m:
                    avr_trim += 1
                else:
                    avr_boost += 1
            elif "ONLINE" in m or "НОРМ" in m or "NORMAL" in m:
                online_events += 1

            if 50.0 < r["in_v"] <= 350.0:
                valid_voltages.append(r["in_v"])

        mins = int(batt_duration_sec // 60)
        secs = int(batt_duration_sec % 60)
        dur_str = f"{mins}m {secs}s" if mins < 60 else f"{mins // 60}h {mins % 60}m"
        dur_str_ru = f"{mins} мин {secs} сек" if mins < 60 else f"{mins // 60} ч {mins % 60} мин"

        period_total_hours = max(
            1.0, (now - (start_date if period != "all" else first_dt)).total_seconds() / 3600.0
        )
        outage_hours = batt_duration_sec / 3600.0
        stability = round(
            max(0.0, min(100.0, 100.0 * (1.0 - (outage_hours / period_total_hours)))), 2
        )

        tariff = float(self.energy_status.get("tariff", 1.94))
        self_watts = float(self.energy_status.get("self_watts", 15.0))
        avg_load_watts = float(self.energy_status.get("load_watts", 120.0))
        total_watts_est = avg_load_watts + self_watts
        kwh_period_est = round((total_watts_est * period_total_hours) / 1000.0, 2)
        cost_period_est = round(kwh_period_est * tariff, 2)

        total_modes_count = battery_events + avr_events + max(1, online_events)
        battery_pct = round((battery_events / max(1, total_modes_count)) * 100, 1)
        avr_pct = round((avr_events / max(1, total_modes_count)) * 100, 1)
        online_pct = round(max(0.0, 100.0 - battery_pct - avr_pct), 1)

        return {
            "period": period,
            "summary": {
                "total_events": len(rows),
                "battery_events": battery_events,
                "avr_events": avr_events,
                "avr_boost_events": avr_boost,
                "avr_trim_events": avr_trim,
                "battery_duration_sec": int(batt_duration_sec),
                "battery_duration_str": dur_str,
                "battery_duration_str_ru": dur_str_ru,
                "stability_score": stability,
                "min_in_v": min(valid_voltages) if valid_voltages else 0.0,
                "avg_in_v": round(sum(valid_voltages) / len(valid_voltages), 1) if valid_voltages else 0.0,
                "max_in_v": max(valid_voltages) if valid_voltages else 0.0,
                "kwh_estimate": kwh_period_est,
                "cost_estimate": cost_period_est,
            },
            "daily_timeline": list(daily_map.values()),
            "modes_distribution": {
                "battery": battery_events,
                "avr": avr_events,
                "online": online_events,
                "battery_pct": battery_pct,
                "avr_pct": avr_pct,
                "online_pct": online_pct,
            },
            "hourly_distribution": hourly,
        }

    def _find_usb_device(self):
        for p in glob.glob("/sys/bus/usb/devices/*"):
            try:
                with open(os.path.join(p, "idVendor")) as f:
                    v = f.read().strip()
                with open(os.path.join(p, "idProduct")) as f:
                    pr = f.read().strip()
                if v == "0665" and pr == "5161":
                    intf_name = f"{os.path.basename(p)}:1.0"
                    self._usb_intf_name = intf_name
                    unbind_path = "/sys/bus/usb/drivers/usbhid/unbind"
                    if os.path.exists(f"/sys/bus/usb/drivers/usbhid/{intf_name}"):
                        try:
                            with open(unbind_path, "w") as uf:
                                uf.write(intf_name)
                            logging.info(f"Unbound {intf_name} from usbhid")
                        except Exception:
                            pass
                    with open(os.path.join(p, "busnum")) as f:
                        bus = int(f.read().strip())
                    with open(os.path.join(p, "devnum")) as f:
                        dev = int(f.read().strip())
                    return f"/dev/bus/usb/{bus:03d}/{dev:03d}"
            except Exception:
                pass
        self._usb_intf_name = None
        return None

    def _ensure_usb_permissions(self, dev_path, force=False):
        if force or not os.access(dev_path, os.R_OK | os.W_OK):
            try:
                subprocess.run(
                    ["su", "0", "chmod", "666", dev_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=5,
                )
                logging.info(f"Updated permissions (666) on {dev_path}")
            except Exception as e:
                logging.warning(f"Failed to chmod {dev_path}: {e}")

    def _unbind_usbhid(self, intf_name, force=False):
        if not intf_name:
            return
        if not force and not os.path.exists(f"/sys/bus/usb/devices/{intf_name}/driver"):
            return
        try:
            subprocess.run(
                ["su", "0", "sh", "-c", f"echo -n '{intf_name}' > /sys/bus/usb/drivers/usbhid/unbind"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
            time.sleep(0.1)
        except Exception as e:
            logging.warning(f"Failed to unbind {intf_name}: {e}")

    def _connect(self):
        if self.fd is not None:
            try:
                os.close(self.fd)
            except Exception:
                pass
            self.fd = None

        dev_path = self._find_usb_device()
        if not dev_path or not os.path.exists(dev_path):
            return False

        intf_name = self._usb_intf_name or "4-1:1.0"

        try:
            self._unbind_usbhid(intf_name)
            self._ensure_usb_permissions(dev_path)

            try:
                self.fd = os.open(dev_path, os.O_RDWR)
            except PermissionError:
                self._ensure_usb_permissions(dev_path, force=True)
                self.fd = os.open(dev_path, os.O_RDWR)

            intf = ctypes.c_uint32(0)
            try:
                fcntl.ioctl(self.fd, USBDEVFS_CLAIMINTERFACE, intf)
            except Exception:
                self._unbind_usbhid(intf_name, force=True)
                fcntl.ioctl(self.fd, USBDEVFS_CLAIMINTERFACE, intf)

            logging.info(f"Connected and claimed interface on {dev_path}")
            return True
        except Exception as e:
            logging.error(f"Error opening {dev_path}: {e}")
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except Exception:
                    pass
            self.fd = None
            return False

    def _query_q1(self):
        if self.fd is None:
            if not self._connect():
                return None, "UPS disconnected"

        try:
            cmd = b"Q1\r".ljust(8, b"\x00")
            c_buf = ctypes.create_string_buffer(cmd, 8)
            ctrl = usbdevfs_ctrltransfer()
            ctrl.bRequestType = 0x21
            ctrl.bRequest = 0x09
            ctrl.wValue = 0x0200
            ctrl.wIndex = 0
            ctrl.wLength = 8
            ctrl.timeout = 2000
            ctrl.data = ctypes.cast(c_buf, ctypes.c_void_p).value
            fcntl.ioctl(self.fd, USBDEVFS_CONTROL, ctrl)

            full_resp = b""
            for _ in range(10):
                in_buf = ctypes.create_string_buffer(8)
                bulk = usbdevfs_bulktransfer()
                bulk.ep = 0x81
                bulk.len = 8
                bulk.timeout = 1000
                bulk.data = ctypes.cast(in_buf, ctypes.c_void_p).value
                fcntl.ioctl(self.fd, USBDEVFS_BULK, bulk)
                chunk = bytes(in_buf.raw[:8])
                full_resp += chunk
                if b"\r" in full_resp:
                    break

            raw_str = full_resp.decode("latin1", errors="ignore").strip()
            return self._parse_telemetry(raw_str)
        except Exception as e:
            logging.warning(f"USB query error: {e}")
            if self.fd is not None:
                try:
                    os.close(self.fd)
                except Exception:
                    pass
                self.fd = None
            return None, str(e)

    def _parse_telemetry(self, raw_text):
        text = raw_text.strip()
        if "(" in text:
            text = text[text.find("(") + 1:]
        else:
            return None, f"Malformed frame: {raw_text}"

        for end_char in ("\r", "\n", "\0", ")"):
            if end_char in text:
                text = text[:text.find(end_char)]

        parts = text.split()
        if len(parts) < 8:
            return None, f"Not enough fields: {text}"

        try:
            in_v = float(parts[0])
            fault_v = float(parts[1])
            out_v = float(parts[2])
            load_pct = int(parts[3])
            freq = float(parts[4])
            batt_v = float(parts[5])
            temp = float(parts[6])

            clean_bits = "".join(c for c in parts[7] if c in "01")
            status_bits = clean_bits[:8].ljust(8, "0")

            if in_v > 350.0 or out_v > 350.0 or freq > 75.0 or batt_v > 65.0:
                return None, f"Out-of-range telemetry: {text}"

            is_battery = status_bits[0] == "1"
            is_batt_low = status_bits[1] == "1"
            avr_bit = status_bits[2] == "1"

            v_diff = out_v - in_v
            is_avr_boost = (not is_battery) and ((avr_bit and v_diff > 0) or v_diff >= 12 or (in_v > 0 and in_v <= 210 and out_v > in_v + 6))
            is_avr_trim = (not is_battery) and ((avr_bit and v_diff < 0) or v_diff <= -12 or (in_v >= 245 and v_diff <= -8))
            is_avr = is_avr_boost or is_avr_trim or ((not is_battery) and avr_bit)

            batt_mode = str(self.ui_settings.get("ups_battery_mode", "auto") or "auto")
            batt_pct = estimate_battery_pct(batt_v, is_battery, is_batt_low, batt_mode)
            load_watts = int(round((load_pct / 100.0) * self.rated_watts))

            if is_battery:
                if is_batt_low:
                    mode_code = "BATT_LOW"
                    mode_title = "BATTERY LOW"
                    mode_title_ru = "Батарея разряжена!"
                    mode_desc = "Critical battery level!"
                    mode_desc_ru = "Критически низкий заряд АКБ!"
                    status_color = "#ef4444"
                else:
                    mode_code = "BATTERY"
                    mode_title = "ON BATTERY"
                    mode_title_ru = "От батареи"
                    mode_desc = "AC disconnected, running on inverter"
                    mode_desc_ru = "Сеть 220В отключена, работа от инвертора"
                    status_color = "#f59e0b"
            elif is_avr_boost:
                mode_code = "AVR_BOOST"
                mode_title = "[AVR] BOOST (+)"
                mode_title_ru = "AVR: Повышение (+)"
                mode_desc = f"Voltage sag ({in_v}V), AVR boosting output"
                mode_desc_ru = f"Просадка сети ({in_v}В), стабилизатор повышает"
                status_color = "#3b82f6"
            elif is_avr_trim:
                mode_code = "AVR_TRIM"
                mode_title = "[AVR] TRIM (-)"
                mode_title_ru = "AVR: Понижение (-)"
                mode_desc = f"Overvoltage ({in_v}V), AVR trimming output"
                mode_desc_ru = f"Перенапряжение ({in_v}В), стабилизатор понижает"
                status_color = "#8b5cf6"
            elif is_avr:
                mode_code = "AVR"
                mode_title = "AVR STABILIZATION"
                mode_title_ru = "AVR Стабилизация"
                mode_desc = f"Mains voltage stabilization ({in_v}V -> {out_v}V)"
                mode_desc_ru = f"Стабилизация напряжения ({in_v}В -> {out_v}В)"
                status_color = "#3b82f6"
            else:
                mode_code = "ONLINE"
                mode_title = "NORMAL (LINE)"
                mode_title_ru = "Сеть в норме"
                mode_desc = "Line normal, bypass active"
                mode_desc_ru = "Напряжение в норме, питание от сети"
                status_color = "#10b981"

            return {
                "in_v": in_v,
                "fault_v": fault_v,
                "out_v": out_v,
                "load_pct": load_pct,
                "load_watts": load_watts,
                "rated_watts": self.rated_watts,
                "freq": freq,
                "batt_v": batt_v,
                "batt_pct": batt_pct,
                "temp": temp,
                "status_bits": status_bits,
                "raw_frame": raw_text,
                "is_battery": is_battery,
                "is_batt_low": is_batt_low,
                "is_avr": is_avr,
                "is_avr_boost": is_avr_boost,
                "is_avr_trim": is_avr_trim,
                "mode_code": mode_code,
                "mode_title": mode_title,
                "mode_title_ru": mode_title_ru,
                "mode_desc": mode_desc,
                "mode_desc_ru": mode_desc_ru,
                "status_color": status_color,
            }, None
        except Exception as e:
            return None, f"Parse error: {e}"

    def send_telegram(self, message: str, custom_keyboard: bool = True, target_chat: str = None):
        if not self.tg_enabled or not self.tg_token:
            return

        def _send():
            url = f"https://api.telegram.org/bot{self.tg_token}/sendMessage"
            payload = {
                "text": message,
                "parse_mode": "HTML",
            }
            if custom_keyboard:
                payload["reply_markup"] = {
                    "keyboard": [
                        [{"text": "⚡ Статус сети и ИБП"}, {"text": "🔋 Заряд АКБ"}],
                        [{"text": "📈 Напряжение в розетке"}, {"text": "💡 Нагрузка (Вт)"}],
                    ],
                    "resize_keyboard": True,
                }
            chats = [target_chat] if target_chat else list(self.tg_chat_ids)
            for chat_id in chats:
                try:
                    payload["chat_id"] = str(chat_id).strip()
                    requests.post(url, json=payload, timeout=5)
                except Exception as e:
                    logging.warning(f"Telegram send error: {e}")

        threading.Thread(target=_send, daemon=True).start()

    def _format_status_message(self):
        st = self.current_status
        return (
            f"⚡ <b>Монитор питания — ExeGate SpecialPro</b>\n\n"
            f"🔌 Режим: <b>{st.get('mode_title_ru', 'Сеть')}</b>\n"
            f"📉 Входная сеть: <b>{st.get('in_v', 0.0)} В</b>\n"
            f"⚡ Выход ИБП: <b>{st.get('out_v', 0.0)} В</b>\n"
            f"🔋 Заряд аккумулятора: <b>{st.get('batt_pct', 0)}%</b> ({st.get('batt_v', 0.0)} В)\n"
            f"💡 Текущая нагрузка: <b>{st.get('load_pct', 0)}%</b> (~{st.get('load_watts', 0)} Вт)\n"
            f"🌡️ Температура: {st.get('temp', 0.0)} °C\n"
            f"🕒 Время замера: {st.get('time_short', '--:--:--')}\n"
            f"🌐 Веб-дашборд: <code>http://192.168.0.103:8089</code>"
        )

    def _telegram_bot_loop(self):
        offset = 0
        while self.running:
            try:
                url = f"https://api.telegram.org/bot{self.tg_token}/getUpdates?offset={offset}&timeout=15"
                r = requests.get(url, timeout=20)
                if r.status_code == 200:
                    data = r.json()
                    for upd in data.get("result", []):
                        offset = upd["update_id"] + 1
                        msg = upd.get("message", {})
                        chat = msg.get("chat", {})
                        cid = str(chat.get("id", ""))
                        text = (msg.get("text") or "").strip().lower()

                        if cid and cid not in self.tg_chat_ids:
                            self.tg_chat_ids.add(cid)
                            self._save_chat_ids()
                            logging.info(f"Added new Telegram chat ID: {cid}")

                        st = self.current_status
                        if text in ("/start", "/help"):
                            welcome = (
                                f"👋 <b>Привет! Я бот мониторинга твоего ИБП ExeGate SpecialPro.</b>\n\n"
                                f"Я круглосуточно слежу за твоей электросетью и сразу сообщу, если отключится свет или просядет вольтаж.\n\n"
                                f"{self._format_status_message()}"
                            )
                            self.send_telegram(welcome, target_chat=cid)
                        elif any(k in text for k in ["заряд", "батаре", "акб", "batt"]):
                            msg_text = (
                                f"🔋 <b>Состояние аккумулятора ИБП:</b>\n\n"
                                f"• Заряд АКБ: <b>{st.get('batt_pct', 0)}%</b>\n"
                                f"• Напряжение: <b>{st.get('batt_v', 0.0)} В</b>\n"
                                f"• Температура: <b>{st.get('temp', 0.0)} °C</b>\n"
                                f"• Режим: <b>{st.get('mode_title_ru', 'Норма')}</b>"
                            )
                            self.send_telegram(msg_text, target_chat=cid)
                        elif any(k in text for k in ["розетк", "вольт", "напряжен", "сеть", "volt"]):
                            msg_text = (
                                f"📈 <b>Напряжение электросети:</b>\n\n"
                                f"• Входная сеть (розетка): <b>{st.get('in_v', 0.0)} В</b>\n"
                                f"• Выход ИБП на приборы: <b>{st.get('out_v', 0.0)} В</b>\n"
                                f"• Частота: <b>{st.get('freq', 50.0)} Гц</b>\n"
                                f"• Статус AVR: <b>{st.get('mode_title_ru', 'Сеть')}</b>"
                            )
                            self.send_telegram(msg_text, target_chat=cid)
                        elif any(k in text for k in ["нагруз", "ватт", "load", "watt", "энерг", "руб"]):
                            en = self.energy_status
                            msg_text = (
                                f"💡 <b>Энергопотребление и нагрузка:</b>\n\n"
                                f"• Нагрузка: <b>{st.get('load_pct', 0)}%</b> (~<b>{st.get('load_watts', 0)} Вт</b>)\n"
                                f"• Номинал ИБП: <b>{self.rated_watts} Вт</b>\n"
                                f"• Расход в час: ~<b>{en.get('cost_per_hour', 0.0)} руб</b>\n"
                                f"• Расход в сутки: ~<b>{en.get('cost_per_day', 0.0)} руб</b>\n"
                                f"• Накоплено: <b>{en.get('accumulated_kwh', 0.0)} кВт·ч</b> ({en.get('accumulated_cost', 0.0)} руб)"
                            )
                            self.send_telegram(msg_text, target_chat=cid)
                        elif any(k in text for k in ["статус", "status", "ups", "ибп", "power", "инфо"]):
                            self.send_telegram(self._format_status_message(), target_chat=cid)
            except Exception:
                time.sleep(2)
            time.sleep(1)

    def start(self):
        if not self.running:
            self.running = True
            self.thread = threading.Thread(target=self._poll_loop, daemon=True)
            self.thread.start()

            if self.tg_enabled and self.tg_token:
                self.tg_thread = threading.Thread(target=self._telegram_bot_loop, daemon=True)
                self.tg_thread.start()
                logging.info("Box UPS driver poll thread and Telegram bot started.")
            else:
                logging.info("Box UPS driver poll thread started (Telegram disabled — no token).")

    def stop(self):
        self.running = False
        if self.fd is not None:
            try:
                os.close(self.fd)
            except Exception:
                pass
            self.fd = None

    def _poll_loop(self):
        while self.running:
            t0 = time.monotonic()
            data, err = self._query_q1()
            now = datetime.now()
            now_str = now.strftime("%Y-%m-%d %H:%M:%S")
            time_short = now.strftime("%H:%M:%S")

            with self.lock:
                self._seq += 1
                if data:
                    self.current_status.update({
                        "connected": True,
                        "timestamp": now_str,
                        "time_short": time_short,
                        "seq": self._seq,
                        **data,
                    })

                    self.history.append({
                        "time": time_short,
                        "in_v": data["in_v"],
                        "out_v": data["out_v"],
                        "load_pct": data["load_pct"],
                        "batt_v": data["batt_v"],
                        "batt_pct": data["batt_pct"],
                    })

                    mode_code = data["mode_code"]
                    if mode_code != self.last_mode_code:
                        if self.last_mode_code is not None:
                            self.events.appendleft({
                                "timestamp": now_str,
                                "time_short": time_short,
                                "mode": data["mode_title"],
                                "in_v": data["in_v"],
                                "out_v": data["out_v"],
                                "load_pct": data["load_pct"],
                                "batt_v": data["batt_v"],
                            })
                            self._append_csv(data)
                            logging.info(f"STATUS CHANGE: {self.last_mode_code} -> {mode_code}")

                            # Dedicated Telegram Alerts for Power Events
                            if mode_code in ("BATTERY", "BATT_LOW"):
                                self.send_telegram(
                                    f"🚨 <b>Внимание: СВЕТ ОТКЛЮЧЕН!</b>\n\n"
                                    f"🔋 ИБП перешел на работу от аккумулятора\n"
                                    f"⚡ Напряжение сети: <b>0.0 В</b>\n"
                                    f"🔌 Выход на устройства: {data['out_v']} В\n"
                                    f"📊 Заряд АКБ: <b>{data['batt_pct']}%</b> ({data['batt_v']} В)\n"
                                    f"💡 Нагрузка: {data['load_pct']}% (~{data['load_watts']} Вт)\n"
                                    f"🕒 Время: {time_short}"
                                )
                            elif self.last_mode_code in ("BATTERY", "BATT_LOW") and mode_code == "ONLINE":
                                self.send_telegram(
                                    f"✅ <b>СВЕТ ВКЛЮЧЕН!</b>\n\n"
                                    f"🔌 Питание в сети восстановлено: <b>{data['in_v']} В</b>\n"
                                    f"🔋 Заряд аккумулятора: {data['batt_pct']}%\n"
                                    f"🕒 Время: {time_short}"
                                )
                            elif mode_code == "AVR_BOOST":
                                now_tg = time.monotonic()
                                if (
                                    data["in_v"] < self.avr_tg_low_v_threshold
                                    and (now_tg - self.last_avr_tg_time) >= self.avr_tg_cooldown_sec
                                ):
                                    self.last_avr_tg_time = now_tg
                                    self.send_telegram(
                                        f"⚠️ <b>Сильная просадка напряжения в розетке!</b>\n\n"
                                        f"📉 Входная сеть: <b>{data['in_v']} В</b> (ниже {int(self.avr_tg_low_v_threshold)} В)\n"
                                        f"⚡ Стабилизатор AVR вытягивает выход до: <b>{data['out_v']} В</b>\n"
                                        f"🕒 Время: {time_short}"
                                    )
                            elif mode_code == "AVR_TRIM":
                                now_tg = time.monotonic()
                                if (
                                    data["in_v"] > self.avr_tg_high_v_threshold
                                    and (now_tg - self.last_avr_tg_time) >= self.avr_tg_cooldown_sec
                                ):
                                    self.last_avr_tg_time = now_tg
                                    self.send_telegram(
                                        f"⚠️ <b>Сильное повышение напряжения в розетке!</b>\n\n"
                                        f"📈 Входная сеть: <b>{data['in_v']} В</b> (выше {int(self.avr_tg_high_v_threshold)} В)\n"
                                        f"⚡ Стабилизатор AVR снижает выход до: <b>{data['out_v']} В</b>\n"
                                        f"🕒 Время: {time_short}"
                                    )

                        self.last_mode_code = mode_code
                else:
                    self.current_status.update({
                        "connected": False,
                        "timestamp": now_str,
                        "time_short": time_short,
                        "seq": self._seq,
                        "mode_code": "DISCONNECTED",
                        "mode_title": "Connecting...",
                        "mode_title_ru": "Подключение...",
                        "mode_desc": err or "Waiting for UPS",
                        "mode_desc_ru": err or "Ожидание связи с ИБП",
                        "status_color": "#ef4444",
                    })

                # Energy calculations
                now_mono = time.monotonic()
                dt = now_mono - self.last_poll_time
                self.last_poll_time = now_mono
                connected = self.current_status.get("connected", False)
                load_w = float(self.current_status.get("load_watts", 0)) if connected else 0.0
                cur_self_w = float(self.energy_status.get("self_watts", 15.0))
                cur_tariff = float(self.energy_status.get("tariff", 1.94))
                total_w = (load_w + cur_self_w) if connected else 0.0

                if connected and 0 < dt < 10.0:
                    self.accumulated_kwh += (total_w * dt) / 3600000.0
                    if now_mono - self.last_save_kwh_time > 30.0:
                        self.last_save_kwh_time = now_mono
                        self.ui_settings["accumulated_kwh"] = round(self.accumulated_kwh, 4)
                        self._atomic_write_json(self.ui_settings_file, self.ui_settings)

                cost_hr = (total_w / 1000.0) * cur_tariff
                self.energy_status = {
                    "load_watts": round(load_w, 1),
                    "self_watts": cur_self_w,
                    "total_watts": round(total_w, 1),
                    "tariff": cur_tariff,
                    "cost_per_hour": round(cost_hr, 2),
                    "cost_per_day": round(cost_hr * 24.0, 2),
                    "cost_per_month": round(cost_hr * 24.0 * 30.0, 2),
                    "accumulated_kwh": round(self.accumulated_kwh, 4),
                    "accumulated_cost": round(self.accumulated_kwh * cur_tariff, 2),
                }

            elapsed = time.monotonic() - t0
            time.sleep(max(0.1, 1.0 - elapsed))

    def _append_csv(self, data):
        try:
            with open(self.log_file, "a", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow([
                    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    data["mode_title"],
                    data["in_v"],
                    data["out_v"],
                    data["load_pct"],
                    data["batt_v"],
                    data["temp"],
                    data["status_bits"],
                ])
        except Exception as e:
            logging.error(f"Error appending CSV: {e}")

    def get_snapshot(self):
        with self.lock:
            return {
                "status": dict(self.current_status),
                "history": list(self.history),
                "events": list(self.events),
                "energy": dict(self.energy_status),
                "shutdown": {
                    "shutdown_active": False,
                    "seconds_left": 0,
                    "shutdown_delay": 60,
                    "shutdown_reason": "",
                    "settings": {
                        "auto_shutdown_enabled": False,
                        "shutdown_battery_pct": 15,
                        "shutdown_delay_sec": 60,
                        "toast_notif_enabled": bool(self.ui_settings.get("toast_notif_enabled", False)),
                        "sound_enabled": bool(self.ui_settings.get("sound_enabled", False)),
                        "ups_model": self.ui_settings.get("ups_model", "UNB-1200"),
                        "ups_model_name": self.ui_settings.get("ups_model_name", "ExeGate SpecialPro UNB-1200"),
                        "ups_rated_watts": int(self.ui_settings.get("ups_rated_watts", 750)),
                        "ups_battery_mode": self.ui_settings.get("ups_battery_mode", "auto"),
                        "electricity_tariff": float(self.energy_status.get("tariff", 1.94)),
                        "self_consumption_watts": float(self.energy_status.get("self_watts", 15.0)),
                        "language": self.ui_settings.get("language", "ru"),
                    },
                },
            }
