"""
High-Performance Linux Evdev Input Monitor.

Reads low-latency steering, pedal axes, and button matrix states
from /dev/input/ event nodes.
"""

import fcntl
import glob
import logging
import os
import select
import struct
import threading
from collections.abc import Callable

from fanalinux.core.calibration import (
    CalibrationSettings,
    load_calibration_settings,
    save_calibration_settings,
)

logger = logging.getLogger("fanalinux.evdev")

# struct input_event { timeval time; __u16 type; __u16 code; __s32 value; }
EVENT_FORMAT = 'qqHHi'
EVENT_SIZE = struct.calcsize(EVENT_FORMAT)

EV_KEY = 0x01
EV_ABS = 0x03

ABS_X = 0x00       # Steering
ABS_Z = 0x02       # Throttle / Accelerator
ABS_RZ = 0x05      # Brake
ABS_THROTTLE = 0x06 # Clutch / Aux

EV_FF = 0x15

# Standalone Fanatec USB pedal PIDs (must not be bound as the wheelbase node)
_PEDAL_PIDS = frozenset({0x183B, 0x6204, 0x6205, 0x6206})

_EVIOCGID = (2 << 30) | (8 << 16) | (ord("E") << 8) | 0x02


def _eviocgname(size: int) -> int:
    """Compute EVIOCGNAME(len) ioctl number matching the supplied buffer size."""
    return (2 << 30) | (size << 16) | (ord("E") << 8) | 0x06


def _is_pedal_device(node: str, name: str = "", fd: int | None = None) -> bool:
    """True when an evdev node represents standalone Fanatec USB pedals."""
    if "PEDAL" in os.path.basename(node).upper() or "PEDAL" in name.upper():
        return True
    owned_fd = None
    try:
        target_fd = fd
        if target_fd is None:
            owned_fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
            target_fd = owned_fd
        id_buf = bytearray(8)
        fcntl.ioctl(target_fd, _EVIOCGID, id_buf)
        _bustype, _vendor, product, _version = struct.unpack("HHHH", id_buf)
        if product in _PEDAL_PIDS:
            return True
        if not name:
            name_buf = bytearray(256)
            fcntl.ioctl(target_fd, _eviocgname(len(name_buf)), name_buf)
            queried = name_buf.split(b"\x00")[0].decode("utf-8", errors="ignore")
            if "PEDAL" in queried.upper():
                return True
    except OSError:
        pass
    finally:
        if owned_fd is not None:
            try:
                os.close(owned_fd)
            except OSError:
                pass
    return False

FF_EFFECT_NAMES = {
    0x50: "Rumble", 0x51: "Periodic", 0x52: "Constant", 0x53: "Spring",
    0x54: "Friction", 0x55: "Damper", 0x56: "Inertia", 0x57: "Ramp",
}


def decode_ff_effects(bits: int) -> list[str]:
    """Effect names supported by an EV_FF capability bitmask (pure)."""
    return [name for bit, name in sorted(FF_EFFECT_NAMES.items()) if bits & (1 << bit)]


def query_ff_effects(node: str | None) -> list[str]:
    """FF effect names the kernel exposes on an evdev node ([] if unavailable).
    Empty means no kernel FFB driver (e.g. hid-fanatecff) is handling the wheel."""
    if not node:
        return []
    try:
        fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
    except OSError:
        return []
    try:
        req = (2 << 30) | (64 << 16) | (0x45 << 8) | (0x20 + EV_FF)
        buf = bytearray(64)
        fcntl.ioctl(fd, req, buf)
        return decode_ff_effects(int.from_bytes(buf, "little"))
    except OSError:
        return []
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
ABS_HAT0X = 0x10   # D-Pad / FunkySwitch Hat X
ABS_HAT0Y = 0x11   # D-Pad / FunkySwitch Hat Y


class EvdevListener:
    def __init__(self,
                 on_steering: Callable[[float, int], None] | None = None,
                 on_throttle: Callable[[float], None] | None = None,
                 on_brake: Callable[[float], None] | None = None,
                 on_clutch: Callable[[float], None] | None = None,
                 on_button: Callable[[int, bool], None] | None = None):
        self.on_steering = on_steering
        self.on_throttle = on_throttle
        self.on_brake = on_brake
        self.on_clutch = on_clutch
        self.on_button = on_button

        self._running = False
        self._thread: threading.Thread | None = None
        self._fd: int | None = None
        self._fd_lock = threading.Lock()
        self.device_node: str | None = None

        # Steering Calibration Offset (Persistent)
        self.calibration: CalibrationSettings = load_calibration_settings()
        self.center_raw: int = self.calibration.center_raw
        self._hat_x: int = 0
        self._hat_y: int = 0

    def set_center_raw(self, raw_val: int):
        """Set the calibrated center position and persist to disk."""
        self.center_raw = int(raw_val)
        self.calibration.center_raw = self.center_raw
        save_calibration_settings(self.calibration)
        logger.info(f"Steering center updated to raw value {self.center_raw}")

    def reset_center(self):
        """Reset steering center to factory default (32768)."""
        self.set_center_raw(32768)

    def _close_fd(self) -> None:
        """Close the active evdev descriptor once under lock."""
        with self._fd_lock:
            fd = self._fd
            self._fd = None
        if fd is not None:
            try:
                os.close(fd)
            except Exception:
                pass

    def find_device_node(self) -> str | None:
        """Locate the Fanatec wheelbase joystick event node (excluding USB pedals)."""
        # Check by-id symlinks first
        patterns = [
            "/dev/input/by-id/*Fanatec*-event-joystick",
            "/dev/input/by-id/*FANATEC*-event-joystick",
            "/dev/input/by-id/*Fanatec*-event*",
            "/dev/input/by-id/*FANATEC*-event*",
        ]
        for pat in patterns:
            for match in sorted(glob.glob(pat)):
                if not _is_pedal_device(match):
                    return match

        # Scan all /dev/input/event* nodes by querying hardware name
        for node in sorted(glob.glob("/dev/input/event*")):
            fd = None
            try:
                fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
                buf = bytearray(256)
                fcntl.ioctl(fd, _eviocgname(len(buf)), buf)
                name = buf.split(b'\x00')[0].decode('utf-8', errors='ignore')
                if "FANATEC" in name.upper() and not _is_pedal_device(node, name=name, fd=fd):
                    return node
            except Exception:
                pass
            finally:
                if fd is not None:
                    try:
                        os.close(fd)
                    except Exception:
                        pass
        return None

    def start(self) -> bool:
        """Start the background evdev polling thread."""
        if self._running or self._fd is not None or self._thread is not None:
            self.stop()

        node = self.find_device_node()
        if not node:
            logger.warning("No Fanatec evdev node found.")
            return False

        try:
            fd = os.open(node, os.O_RDONLY | os.O_NONBLOCK)
            with self._fd_lock:
                self._fd = fd
            self.device_node = node

            # Probe axis min/max values dynamically using EVIOCGABS
            self._axis_ranges = {}
            EVIOCGABS = lambda axis: 0x80184540 + axis
            for axis_code in [ABS_X, ABS_Z, ABS_RZ, ABS_THROTTLE]:
                buf = bytearray(24)
                try:
                    fcntl.ioctl(fd, EVIOCGABS(axis_code), buf)
                    _, min_v, max_v, _, _, _ = struct.unpack("iiiiii", buf)
                    self._axis_ranges[axis_code] = (min_v, max_v)
                except Exception:
                    pass

            self._hat_x = 0
            self._hat_y = 0
            self._running = True
            self._thread = threading.Thread(target=self._worker, daemon=True)
            self._thread.start()
            logger.info(f"EvdevListener started on {node}")
            return True
        except Exception as e:
            logger.error(f"Failed to open evdev node {node}: {e}")
            self._running = False
            self._close_fd()
            self.device_node = None
            return False

    def is_running(self) -> bool:
        """Check if listener is actively running with an open event node."""
        return self._running and self._fd is not None

    def stop(self):
        """Stop the background polling thread."""
        self._running = False
        self.device_node = None
        self._hat_x = 0
        self._hat_y = 0
        if self._thread:
            self._thread.join(timeout=1.0)
            self._thread = None
        self._close_fd()

    def _worker(self):
        """Worker loop reading events."""
        while self._running:
            with self._fd_lock:
                fd = self._fd
            if fd is None:
                break
            try:
                r, _, _ = select.select([fd], [], [], 0.05)
                if not r:
                    continue

                raw = os.read(fd, EVENT_SIZE * 32)
            except BlockingIOError:
                continue
            except Exception as e:
                if self._running:
                    logger.info(f"Evdev device disconnected: {e}")
                self._running = False
                self.device_node = None
                self._close_fd()
                break

            if not raw:
                if self._running:
                    logger.info("Evdev device reached EOF; disconnecting.")
                self._running = False
                self.device_node = None
                self._close_fd()
                break

            for i in range(0, len(raw), EVENT_SIZE):
                chunk = raw[i:i + EVENT_SIZE]
                if len(chunk) == EVENT_SIZE:
                    sec, usec, etype, code, value = struct.unpack(EVENT_FORMAT, chunk)
                    try:
                        self._process_event(etype, code, value)
                    except Exception as cb_err:
                        logger.error(f"Evdev callback error: {cb_err}")

    def _normalize_pedal(self, code: int, value: int) -> float:
        ranges = getattr(self, "_axis_ranges", {})
        default_max = 255 if code == ABS_THROTTLE else 65535
        min_v, max_v = ranges.get(code, (0, default_max))
        span = max(1, max_v - min_v)
        # Invert: raw unpressed is max, raw fully pressed is min
        norm = 1.0 - ((value - min_v) / float(span))
        return max(0.0, min(1.0, norm))

    def _process_event(self, etype: int, code: int, value: int):
        if etype == EV_ABS:
            if code == ABS_X and self.on_steering:
                # Normalize each side of center against the probed axis range
                # so off-midpoint centers and non-64k axes stay symmetric.
                ranges = getattr(self, "_axis_ranges", {})
                min_v, max_v = ranges.get(ABS_X, (0, 65535))
                center = float(self.center_raw)
                if value >= center:
                    span = max(1.0, float(max_v) - center)
                else:
                    span = max(1.0, center - float(min_v))
                normalized = (value - center) / span
                normalized = max(-1.0, min(1.0, normalized))
                self.on_steering(normalized, value)
            elif code == ABS_Z and self.on_throttle:
                self.on_throttle(self._normalize_pedal(code, value))
            elif code == ABS_RZ and self.on_brake:
                self.on_brake(self._normalize_pedal(code, value))
            elif code == ABS_THROTTLE and self.on_clutch:
                self.on_clutch(self._normalize_pedal(code, value))
            elif code == ABS_HAT0X and self.on_button:
                # D-Pad / FunkySwitch X: -1 = Left, 1 = Right, 0 = Released
                prev_x = getattr(self, "_hat_x", 0)
                if prev_x != value:
                    if prev_x == -1:
                        self.on_button("HAT_LEFT", False)
                    elif prev_x == 1:
                        self.on_button("HAT_RIGHT", False)
                    if value == -1:
                        self.on_button("HAT_LEFT", True)
                    elif value == 1:
                        self.on_button("HAT_RIGHT", True)
                    self._hat_x = value
            elif code == ABS_HAT0Y and self.on_button:
                # D-Pad / FunkySwitch Y: -1 = Up, 1 = Down, 0 = Released
                prev_y = getattr(self, "_hat_y", 0)
                if prev_y != value:
                    if prev_y == -1:
                        self.on_button("HAT_UP", False)
                    elif prev_y == 1:
                        self.on_button("HAT_DOWN", False)
                    if value == -1:
                        self.on_button("HAT_UP", True)
                    elif value == 1:
                        self.on_button("HAT_DOWN", True)
                    self._hat_y = value

        elif etype == EV_KEY and self.on_button:
            if value == 2:
                return
            # Map Linux evdev joystick key codes to 1-based button numbers
            if 288 <= code <= 303:
                btn_num = code - 288 + 1      # Buttons 1..16 (BTN_TRIGGER..BTN_TOP2)
            elif 704 <= code <= 743:
                btn_num = code - 704 + 17     # Buttons 17..56 (BTN_TRIGGER_HAPPY1..40)
            elif 304 <= code <= 319:
                btn_num = code - 304 + 81     # Gamepad buttons mapped to 81..96 (non-overlapping)
            else:
                btn_num = code
            is_pressed = (value == 1)
            self.on_button(btn_num, is_pressed)
