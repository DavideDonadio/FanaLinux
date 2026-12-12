"""
Assetto Corsa Telemetry Client for Linux.

Connects directly to Assetto Corsa's native UDP remote telemetry server (port 9996)
to stream RPM, gear, speed, ABS, and TC events in real time.
"""

import json
import logging
import re
import select
import socket
import struct
from collections.abc import Callable
from pathlib import Path

from fanalinux.core.telemetry.base import BaseTelemetryClient

logger = logging.getLogger("fanalinux.telemetry.ac")


def _steam_library_roots() -> list[Path]:
    """Find Steam library roots from libraryfolders.vdf (plus default paths)."""
    roots: list[Path] = []
    candidates = [
        Path.home() / ".local" / "share" / "Steam",
        Path.home() / ".steam" / "steam",
        Path.home() / ".steam" / "debian-installation",
        Path.home() / ".var" / "app" / "com.valvesoftware.Steam" / "data" / "Steam",
    ]
    for base in candidates:
        if base.is_dir() and base not in roots:
            roots.append(base)
        vdf = base / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            try:
                text = vdf.read_text(encoding="utf-8", errors="ignore")
                for m in re.finditer(r'"path"\s+"([^"]+)"', text):
                    p = Path(m.group(1).replace("\\\\", "\\"))
                    if p.is_dir() and p not in roots:
                        roots.append(p)
            except OSError:
                pass
    return roots


def lookup_ac_car_max_rpm(car_name: str, library_roots: list[Path] | None = None) -> int | None:
    """Read the car's exact redline RPM from AC's data/engine.ini (LIMITER=)
    first, falling back to ui/ui_car.json torque/power curve."""
    if not car_name or "/" in car_name or "\\" in car_name or ".." in car_name:
        return None
    roots = library_roots if library_roots is not None else _steam_library_roots()
    for root in roots:
        car_dir = root / "steamapps" / "common" / "assettocorsa" / "content" / "cars" / car_name
        engine_ini = car_dir / "data" / "engine.ini"
        if engine_ini.is_file():
            try:
                text = engine_ini.read_text(encoding="utf-8", errors="ignore")
                m = re.search(r"(?im)^\s*LIMITER\s*=\s*(\d+)", text)
                if m:
                    limiter = int(m.group(1))
                    if 1000 <= limiter <= 25000:
                        return limiter
            except Exception as e:
                logger.debug(f"Could not read AC engine.ini for {car_name}: {e}")

        ui_json = car_dir / "ui" / "ui_car.json"
        if not ui_json.is_file():
            continue
        try:
            data = json.loads(ui_json.read_text(encoding="utf-8", errors="ignore"), strict=False)
            curve = data.get("torqueCurve") or data.get("powerCurve") or []
            rpms = [float(pair[0]) for pair in curve if isinstance(pair, (list, tuple)) and len(pair) >= 2]
            if rpms:
                peak = int(round(max(rpms)))
                if 1000 <= peak <= 25000:
                    return peak
        except Exception as e:
            logger.debug(f"Could not read AC ui_car.json for {car_name}: {e}")
    return None


def decode_ac_handshake_car(resp: bytes) -> str:
    """Decode carName (wchar_t[50] = 100 bytes UTF-16LE) from AC handshake response.
    AC terminates handshake strings with '%' as well as NUL."""
    if len(resp) < 2:
        return ""
    raw = resp[:100]
    if len(raw) % 2 == 1:
        raw = raw[:-1]
    try:
        name = raw.decode("utf-16-le", errors="ignore").split("\x00", 1)[0].split("%", 1)[0].strip()
    except Exception:
        name = ""
    return name


def parse_ac_packet(data: bytes) -> dict | None:
    """Parse an Assetto Corsa RTCarUpdate packet (328-388 bytes, starts with 'a').
    Returns the telemetry fields or None for anything else. Pure: no I/O."""
    if not data or not (320 <= len(data) <= 400 and data[0] == ord('a')):
        return None
    try:
        return {
            "speed_kmh": float(struct.unpack("<f", data[8:12])[0]),
            "abs_active": bool(data[21]),
            "tc_active": bool(data[22]),
            # Ignore isEngineLimiterOn (byte 25) while isInPit (byte 24) is set,
            # because AC's pit-lane speed limiter also asserts byte 25.
            "engine_limiter": bool(data[25]) and not bool(data[24]),
            "rpm": int(struct.unpack("<f", data[68:72])[0]),
            # Gear: 0 = R, 1 = N, 2 = 1st, 3 = 2nd...
            "gear": int.from_bytes(data[76:80], byteorder="little") - 1,
            "steer_angle": float(struct.unpack_from("<f", data, 72)[0]),
            "wheel_speed": tuple(struct.unpack_from("<4f", data, 84)),
            "wheel_slip": tuple(struct.unpack_from("<4f", data, 132)),
            "suspension": tuple(struct.unpack_from("<4f", data, 292)),
        }
    except Exception:
        return None


class AssettoCorsaTelemetry(BaseTelemetryClient):
    UDP_IP = "127.0.0.1"
    UDP_PORT = 9996

    HANDSHAKE = 0
    SUBSCRIBE_UPDATE = 1
    SUBSCRIBE_SPOT = 2
    DISMISS = 3

    def __init__(self,
                 on_telemetry: Callable | None = None,
                 on_car_detected: Callable[[str], None] | None = None,
                 default_max_rpm: int = 6500):
        super().__init__(on_telemetry=on_telemetry,
                         on_car_detected=on_car_detected,
                         default_max_rpm=default_max_rpm)
        self._sock: socket.socket | None = None

    def stop(self):
        """Stop telemetry thread and send dismiss packet."""
        if self._sock:
            try:
                self._send_command(self.DISMISS)
            except Exception:
                pass
        super().stop()
        sock = self._sock
        if sock:
            try:
                sock.close()
            except Exception:
                pass
            self._sock = None

    def _send_command(self, operation: int):
        sock = self._sock
        if not sock:
            return
        payload = bytearray([
            0x00, 0x00, 0x00, 0x02,  # Identifier
            0x00, 0x00, 0x00, 0x00,  # Version
            operation, 0x00, 0x00, 0x00  # Operation ID
        ])
        try:
            sock.sendto(payload, (self.UDP_IP, self.UDP_PORT))
        except Exception:
            pass

    def _worker(self):
        while self._running:
            try:
                self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                self._sock.setblocking(False)

                # Attempt handshake loop
                while self._running:
                    self._send_command(self.HANDSHAKE)
                    r, _, _ = select.select([self._sock], [], [], 1.5)
                    if r:
                        resp = self._sock.recv(2048)
                        if len(resp) >= 50:
                            car_str = decode_ac_handshake_car(resp)
                            if car_str:
                                self.car_name = car_str
                                car_max = lookup_ac_car_max_rpm(car_str)
                                self.max_rpm = car_max if car_max else self.default_max_rpm
                                logger.info(
                                    f"Connected to Assetto Corsa session: Car={self.car_name}"
                                    + (f" (max_rpm={car_max})" if car_max else "")
                                )
                                if self.on_car_detected:
                                    self.on_car_detected(self.car_name)
                        self._send_command(self.SUBSCRIBE_UPDATE)
                        self.is_connected = True
                        break
                    self._stop_event.wait(1.0)

                # Stream packets loop
                timeout_count = 0
                while self._running and self.is_connected:
                    r, _, _ = select.select([self._sock], [], [], 0.5)
                    if not r:
                        timeout_count += 1
                        if timeout_count > 6:
                            logger.info("Assetto Corsa session ended or timed out")
                            self.is_connected = False
                            break
                        continue

                    timeout_count = 0
                    data = self._sock.recv(2048)
                    parsed = parse_ac_packet(data)
                    if parsed is not None:
                        self._dispatch_telemetry(
                            parsed["rpm"], parsed["gear"], parsed["speed_kmh"],
                            parsed["abs_active"], parsed["tc_active"],
                            wheel_slip=parsed["wheel_slip"],
                            wheel_speed=parsed["wheel_speed"],
                            suspension=parsed["suspension"],
                            steer_angle=parsed["steer_angle"],
                            engine_limiter=parsed["engine_limiter"],
                        )

            except Exception as e:
                if self._running:
                    logger.debug(f"Telemetry socket reconnecting: {e}")
                self.is_connected = False
                self._stop_event.wait(2.0)
            finally:
                if self._sock:
                    try:
                        self._sock.close()
                    except Exception:
                        pass
                    self._sock = None
