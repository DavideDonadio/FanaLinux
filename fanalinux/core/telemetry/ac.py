"""
Assetto Corsa Telemetry Client for Linux.

Connects directly to Assetto Corsa's native UDP remote telemetry server (port 9996)
to stream RPM, gear, speed, ABS, and TC events in real time.
"""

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


def _i32(x: int) -> int:
    x &= 0xFFFFFFFF
    return x - 0x100000000 if x & 0x80000000 else x


def _c_div(a: int, b: int) -> int:
    return _i32(int(a / b)) if b != 0 else 0


def _acd_key(car_name: str) -> bytes:
    """Derive standard Kunos data.acd obfuscation key from the car folder name."""
    n = [b if b < 128 else b - 256 for b in car_name.lower().encode("latin-1", errors="ignore")]
    ln = len(n)
    if ln == 0:
        return b""
    k1 = _i32(sum(n)) & 0xFF
    k2 = 0
    for i in range(0, ln - 1, 2):
        k2 = _i32(_i32(k2 * n[i]) - n[i + 1])
    k2 &= 0xFF
    k3 = 0
    for i in range(1, ln - 3, 3):
        k3 = _i32(_c_div(_i32(k3 * n[i]), _i32(n[i + 1] + 0x1B)) + _i32(-0x1B - n[i - 1]))
    k3 &= 0xFF
    k4 = 0x1683
    for i in range(1, ln):
        k4 = _i32(k4 - n[i])
    k4 &= 0xFF
    k5 = 0x42
    for i in range(1, ln - 4, 4):
        k5 = _i32(_i32(_i32(n[i] + 0x0F) * k5) * _i32(n[i - 1] + 0x0F) + 0x16)
    k5 &= 0xFF
    k6 = 0x65
    for i in range(0, ln - 2, 2):
        k6 = _i32(k6 - n[i])
    k6 &= 0xFF
    k7 = 0xAB
    for i in range(0, ln - 2, 2):
        k7 = _i32(k7 % n[i])
    k7 &= 0xFF
    k8 = 0xAB
    for i in range(0, ln - 1):
        k8 = _i32(_c_div(k8, n[i]) + n[i + 1])
    k8 &= 0xFF
    return f"{k1}-{k2}-{k3}-{k4}-{k5}-{k6}-{k7}-{k8}".encode("ascii")


def _read_acd_text(acd_path: Path, car_name: str, target_name: str = "engine.ini") -> str | None:
    """Read a single file (default engine.ini) in-memory from a standard Kunos data.acd."""
    try:
        raw = acd_path.read_bytes()
    except OSError:
        return None
    if len(raw) < 8:
        return None
    if struct.unpack_from("<i", raw, 0)[0] == -1111:
        return None  # CSP-encrypted archive
    key = _acd_key(car_name)
    if not key:
        return None
    klen = len(key)
    pos = 0
    while pos + 4 <= len(raw):
        name_len = struct.unpack_from("<i", raw, pos)[0]
        pos += 4
        if name_len <= 0 or pos + name_len + 4 > len(raw):
            break
        fname = raw[pos:pos + name_len].decode("utf-8", errors="ignore")
        pos += name_len
        data_len = struct.unpack_from("<i", raw, pos)[0]
        pos += 4
        byte_len = data_len * 4
        if data_len < 0 or pos + byte_len > len(raw):
            break
        if fname.lower() == target_name:
            out = bytes((raw[pos + i * 4] - key[i % klen]) & 0xFF for i in range(data_len))
            return out.decode("utf-8", errors="ignore")
        pos += byte_len
    return None


def _parse_engine_limiter(text: str) -> int | None:
    m = re.search(r"(?im)^\s*LIMITER\s*=\s*(\d+)", text)
    if not m:
        return None
    limiter = int(m.group(1))
    return limiter if 1000 <= limiter <= 25000 else None


def lookup_ac_car_max_rpm(car_name: str, library_roots: list[Path] | None = None) -> int | None:
    """Read the car's exact physics rev limiter (LIMITER=) from unpacked
    data/engine.ini or directly in-memory from packed data.acd."""
    if not car_name or "/" in car_name or "\\" in car_name or ".." in car_name:
        return None
    roots = library_roots if library_roots is not None else _steam_library_roots()
    for root in roots:
        car_dir = root / "steamapps" / "common" / "assettocorsa" / "content" / "cars" / car_name
        engine_ini = car_dir / "data" / "engine.ini"
        if engine_ini.is_file():
            try:
                limiter = _parse_engine_limiter(engine_ini.read_text(encoding="utf-8", errors="ignore"))
                if limiter is not None:
                    return limiter
            except Exception as e:
                logger.debug(f"Could not read AC engine.ini for {car_name}: {e}")

        acd_path = car_dir / "data.acd"
        if acd_path.is_file():
            text = _read_acd_text(acd_path, car_name, "engine.ini")
            if text:
                limiter = _parse_engine_limiter(text)
                if limiter is not None:
                    return limiter
    return None


def _parse_steer_lock(text: str) -> int | None:
    """Extract STEER_LOCK (half-range in degrees) from AC car.ini and return
    full lock-to-lock steering range in degrees (STEER_LOCK * 2)."""
    m = re.search(r"^\s*STEER_LOCK\s*=\s*([0-9]+(?:\.[0-9]+)?)", text, re.MULTILINE | re.IGNORECASE)
    if not m:
        return None
    full_deg = int(round(float(m.group(1)) * 2.0))
    return full_deg if 90 <= full_deg <= 2520 else None


def lookup_ac_controls_lock() -> int | None:
    """Read Assetto Corsa's configured wheel range ([STEER] LOCK= in controls.ini).
    AC expects the wheelbase SEN to match this value for 1:1 steering; per-car
    soft-lock is computed by AC itself relative to it."""
    candidates = [
        root / "steamapps" / "compatdata" / "244210" / "pfx" / "drive_c"
        / "users" / "steamuser" / "Documents" / "Assetto Corsa" / "cfg" / "controls.ini"
        for root in _steam_library_roots()
    ]
    best_path: Path | None = None
    best_mtime = -1.0
    for path in candidates:
        if path.is_file():
            try:
                mtime = path.stat().st_mtime
                if mtime > best_mtime:
                    best_mtime = mtime
                    best_path = path
            except OSError:
                continue
    if best_path is None:
        return None
    try:
        text = best_path.read_text(encoding="utf-8", errors="ignore")
        m_sec = re.search(r"^\s*\[STEER\]\s*$(.*?)(?=^\s*\[|\Z)", text, re.MULTILINE | re.DOTALL | re.IGNORECASE)
        block = m_sec.group(1) if m_sec else text
        m_lock = re.search(r"^\s*LOCK\s*=\s*([0-9]+(?:\.[0-9]+)?)", block, re.MULTILINE | re.IGNORECASE)
        if m_lock:
            deg = int(round(float(m_lock.group(1))))
            if 90 <= deg <= 2520:
                return deg
    except Exception as e:
        logger.debug(f"Could not read AC controls.ini: {e}")
    return None


def lookup_ac_car_steer_lock(car_name: str, library_roots: list[Path] | None = None) -> int | None:
    """Look up an AC car's full steering lock (degrees) from data/car.ini or data.acd."""
    if not car_name or "/" in car_name or "\\" in car_name or ".." in car_name:
        return None
    roots = library_roots if library_roots is not None else _steam_library_roots()
    for root in roots:
        car_dir = root / "steamapps" / "common" / "assettocorsa" / "content" / "cars" / car_name
        car_ini = car_dir / "data" / "car.ini"
        if car_ini.is_file():
            try:
                deg = _parse_steer_lock(car_ini.read_text(encoding="utf-8", errors="ignore"))
                if deg is not None:
                    return deg
            except Exception as e:
                logger.debug(f"Could not read AC car.ini for {car_name}: {e}")

        acd_path = car_dir / "data.acd"
        if acd_path.is_file():
            text = _read_acd_text(acd_path, car_name, "car.ini")
            if text:
                deg = _parse_steer_lock(text)
                if deg is not None:
                    return deg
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
                                cfg_lock = lookup_ac_controls_lock()
                                self.steer_lock_deg = cfg_lock if cfg_lock else 0
                                logger.info(
                                    f"Connected to Assetto Corsa session: Car={self.car_name}"
                                    + (f" (max_rpm={car_max})" if car_max else "")
                                    + (f" (controls_lock={cfg_lock}°)" if cfg_lock else "")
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
