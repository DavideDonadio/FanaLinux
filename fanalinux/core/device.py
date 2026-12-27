"""
Fanatec Hardware Device Abstraction.

Native Linux hidraw implementation that does not detach the kernel driver.
Maintains concurrent compatibility with evdev gaming inputs.
"""
from __future__ import annotations

import errno
import glob
import logging
import os
import re
from select import select
import threading
import time
from fanalinux.core.protocol import (
    BASE_TYPES,
    BUTTON_MODULES,
    CMD_DISPLAY_PREFIX,
    CMD_INIT,
    CMD_LED_MC,
    CMD_LEGACY_RUMBLE_PREFIX,
    CMD_TUNING,
    FANATEC_VENDOR_ID,
    LED_SUB_FLAGS,
    LED_SUB_RPM,
    RIM_SPECS,
    PID_CLUBSPORT_V2,
    PID_CLUBSPORT_V25,
    PID_CSL_DD,
    PID_CSL_ELITE,
    PID_CSL_ELITE_PS4,
    WHEELBASE_PIDS,
    REPORT_ID_DIRECT_DRIVE,
    REPORT_ID_LEGACY_CMD,
    TUNING_REGISTERS,
    encode_bgr565,
    text_to_segment_bytes,
)
from fanalinux.core.tuning import TuningProfile

logger = logging.getLogger("fanalinux.device")

def parse_hid_ids(uevent_text: str) -> tuple | None:
    """Extract (vendor_id, product_id) from a hidraw uevent dump."""
    match = re.search(r"HID_ID=\S+:([0-9A-Fa-f]+):([0-9A-Fa-f]+)", uevent_text)
    if not match:
        return None
    return int(match.group(1), 16), int(match.group(2), 16)

class FanatecRim:
    def __init__(self, type_id = 0x0A, name = "ClubSport Steering Wheel Formula V2 / V2.5", rev_leds = 9, flag_leds = 6, display = True):
        self.type_id = type_id
        self.name = name
        self.rev_leds = rev_leds
        self.flag_leds = flag_leds
        self.display = display

    @classmethod
    def from_type_id(cls, type_id) -> FanatecRim:

        rim_spec = RIM_SPECS.get(type_id)
        if not rim_spec:
            return cls(-1, "Unknown RIM", 0, 0, False)
        return cls(type_id, *rim_spec)


def _read_sysfs_rim_id():
    """Rim ID from the kernel driver sysfs file (no instance state needed)."""
    for entry in glob.glob("/sys/bus/hid/devices/*:0EB7:*"):
        try:
            path = os.path.join(entry, "rim_id")
            if os.path.exists(path):
                with open(path) as f:
                    return int(f.read().strip())
        except (OSError, ValueError):
            continue
    return None


def read_rim_fw():
    """Rim firmware from the 0.3.0+ sysfs file; None on older drivers."""
    for entry in glob.glob("/sys/bus/hid/devices/*:0EB7:*"):
        try:
            path = os.path.join(entry, "fw_version_rim")
            if os.path.exists(path):
                with open(path) as f:
                    val = f.read().strip()
                    if val:
                        return val
        except (OSError, ValueError):
            continue
    return None


def _format_fw_quad(raw) -> str | None:
    """Decode a 4-byte Fanatec firmware version; None if all 0x00 or all 0xFF.
    Top 2 bits of byte 0 carry a status flag, leaving the low 6 bits as major."""
    if len(raw) < 4:
        return None
    b0, b1, b2, b3 = (int(raw[i]) & 0xFF for i in range(4))
    if b0 == b1 == b2 == b3 and b0 in (0x00, 0xFF):
        return None
    return f"{b0 & 0x3F}.{b1}.{b2}.{b3}"


def parse_system_info_report(data) -> dict | None:
    """Parse firmware and hardware capability flags from Fanatec HID reports.

    Supports:
    - 64-byte system info report (0xFF 0x08 0x0A / 0x0B):
      base FW [5:9], motor FW [12:16], wireless QR FW [19:23],
      rim ID [24], rim FW [25] (0x0A) / [26] (0x0B),
      FullForce flag [49] == 2, Boost Kit flag [53] == 7,
      torque level [55] & 0x0F.
    - 34-byte wheel input report (0x01):
      rim ID [30], rim FW [31], 16-bit LE base FW [32:34].
    """
    n = len(data)
    if n == 64 and data[0] == 0xFF and data[1] == 0x08 and data[2] in BASE_TYPES and data[3] == 0x00:
        base_fw = _format_fw_quad(data[5:9])
        info: dict = {
            "base_type": data[2],
            "base_name": BASE_TYPES[data[2]],
        }
        if base_fw is not None:
            info["base_fw"] = base_fw
            info["motor_fw"] = _format_fw_quad(data[12:16])
            info["wqr_fw"] = _format_fw_quad(data[19:23])
            info["fullforce"] = (data[49] == 2)
            info["boost_kit"] = (data[53] == 7)
            info["torque_level"] = data[55] & 0x0F
        rim_id = data[24]
        if rim_id not in (0x00, 0xFF):
            info["rim_id"] = rim_id
            info["rim_fw"] = data[26 if data[2] == 0x0B else 25]
        btn_mod = BUTTON_MODULES.get(data[31])
        if btn_mod:
            info["button_module"] = btn_mod
        return info if ("base_fw" in info or "rim_id" in info) else None

    if n == 34 and data[0] == 0x01 and data[30] != 0xFF:
        rim_id = data[30]
        if rim_id not in (0x00, 0xFF):
            return {
                "rim_id": rim_id,
                "rim_fw": data[31],
                "base_fw_raw": data[32] | (data[33] << 8),
            }
    return None


def _read_sysfs_sen() -> int | None:
    """Read active steering range (SEN in degrees) from hid-fanatecff sysfs.

    Returns degrees (90..2520), 0 when the wheelbase reports an Auto code
    (2530 on DD bases, 1090 on belt bases), or None if unavailable.
    """
    for path in sorted(glob.glob("/sys/class/ftec_tuning/*/SEN")):
        try:
            with open(path) as f:
                val = int(f.read().strip())
            if val in (1090, 2530):
                return 0
            if 90 <= val <= 2520:
                return val
        except (OSError, ValueError):
            continue
    return None


class FanatecBase:
    def __init__(self, product_id: int = PID_CSL_DD, vendor_id: int = FANATEC_VENDOR_ID):
        self.vendor_id = vendor_id
        self.product_id = product_id
        self.rim = None
        self._fd: int | None = None
        self.hidraw_path: str | None = None
        self.connected = False
        self._abort_vibration = False
        self._vibration_token = 0
        self.output_inhibited = False # Set by the emergency cutoff, no output until user action re-arms
        self.ffb_muted = False        # Set while the active game is tabbed out (FF=0 hardware safety)
        self._ffb_mute_token = 0
        self.active_sen = 900
        self.sen_auto = False
        self._active_auto_sen = 0
        self.system_info: dict = {}
        self._last_profile: TuningProfile | None = None
        self._lock = threading.RLock()

    def find_hidraw_path(self) -> tuple[str, int] | None:
        """Locate the Fanatec hidraw device: (devpath, product_id) or None."""

        for entry in glob.glob("/sys/class/hidraw/hidraw*"):
            uevent_path = os.path.join(entry, "device", "uevent")
            if os.path.exists(uevent_path):
                try:
                    with open(uevent_path, "r") as f:
                        content = f.read().upper()
                        ids = parse_hid_ids(content)
                        if ids and ids[0] == self.vendor_id:
                            dev_name = os.path.basename(entry)
                            dev_path = f"/dev/{dev_name}"
                            if ids[1] in WHEELBASE_PIDS:
                                return dev_path, ids[1]
                except Exception:
                    pass
        return None

    def _is_belt_base(self) -> bool:
        return self.product_id in (
            PID_CLUBSPORT_V2, PID_CLUBSPORT_V25, PID_CSL_ELITE, PID_CSL_ELITE_PS4,
        )

    def refresh_rim(self) -> None:
        """Re-read the rim and active SEN from sysfs (cheap, no stream steal).
        Keeps the UI honest across rim hot-swap and on-wheel SEN changes."""
        rim_id = _read_sysfs_rim_id()
        self.rim = FanatecRim.from_type_id(rim_id) if rim_id is not None else None
        sen = _read_sysfs_sen()
        if sen == 0:
            self.active_sen = 900
            self.sen_auto = True
        elif sen is not None:
            self.active_sen = sen

    def detect_rim(self) -> FanatecRim | None:
        # Primary: kernel driver sysfs (always present, no timing race).
        # Fallback: one-shot hidraw read (driver-less systems, wheel turning).
        rim_id = _read_sysfs_rim_id()
        if rim_id is None:
            rim_id = self._read_stream_rim_id()
        if rim_id is None:
            return None
        return FanatecRim.from_type_id(rim_id)

    def _read_stream_rim_id(self):
        # Instance: needs the open hidraw fd.
        with self._lock:
            if self._fd is None:
                return None
            try:
                payload = os.read(self._fd, 64)
            except (BlockingIOError, OSError, ValueError, TypeError):
                return None
        if len(payload) < 31 or payload[0] != 0x01:
            return None
        return payload[30]  # Rim Type ID lives here


    def read_system_info(self, timeout: float = 0.25) -> dict | None:
        """Request and parse the 64-byte 0xFF 0x08 0x0A/0x0B system info report.

        Populates self.system_info with base/motor/wireless QR firmware versions
        and Boost Kit / FullForce / torque flags when the base replies.
        """
        with self._lock:
            if self._fd is None or not self.connected:
                return None
        try:
            self.write_report([REPORT_ID_DIRECT_DRIVE, 0x08, 0x02] + [0x00] * 61)
            deadline = time.monotonic() + max(0.0, timeout)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                with self._lock:
                    fd = self._fd
                    if fd is None or not self.connected:
                        return None
                r, _, _ = select([fd], [], [], remaining)
                if not r:
                    break
                with self._lock:
                    if self._fd is None or self._fd != fd or not self.connected:
                        return None
                    payload = os.read(self._fd, 64)
                if not payload:
                    break
                parsed = parse_system_info_report(payload)
                if parsed and "base_fw" in parsed:
                    self.system_info = parsed
                    logger.info(
                        f"System info: base={parsed.get('base_fw')} "
                        f"motor={parsed.get('motor_fw')} "
                        f"wqr={parsed.get('wqr_fw')} "
                        f"boost={parsed.get('boost_kit')} "
                        f"fullforce={parsed.get('fullforce')}"
                    )
                    return parsed
        except (BlockingIOError, OSError, ValueError, TypeError):
            pass
        return None

    def connect(self) -> bool:
        """Find and open the native Fanatec hidraw node."""
        self.system_info = {}
        match = self.find_hidraw_path()
        if not match:
            logger.warning("No Fanatec hidraw node found.")
            self.connected = False
            return False

        path, product_id = match
        self.product_id = product_id

        try:
            with self._lock:
                self.system_info = {}
                if self._fd is not None:
                    try:
                        os.close(self._fd)
                    except Exception:
                        pass
                    self._fd = None
                self._fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
                self.hidraw_path = path
                self.connected = True
                logger.info(f"Connected to Fanatec on {path}")
                self.rim = self.detect_rim()
                sen = _read_sysfs_sen()
                if sen == 0:
                    self.active_sen = 900
                    self.sen_auto = True
                elif sen is not None:
                    self.active_sen = sen
                try:
                    self.read_system_info()
                except Exception:
                    pass
                # Channel probe: a failed write (mocked or real) may drop the
                # connection, so report the post-write state, not the open.
                try:
                    self.write_report([REPORT_ID_LEGACY_CMD] + CMD_INIT)
                except Exception:
                    pass
                return self.connected

        except Exception as e:
            logger.error(f"Failed to open hidraw node {path}: {e}")
            with self._lock:
                self.connected = False
                fd = self._fd
                self._fd = None
                if fd is not None:
                    try:
                        os.close(fd)
                    except Exception:
                        pass
            return False

    def disconnect(self):
        """
        Close connection to device node.
        Callers should ensure telemetry is stopped and best-effort display/LED blanking is performed prior to calling disconnect().
        """
        # Under the same lock writers hold: no close mid-write, no double-close.
        with self._lock:
            self.connected = False
            self.rim = None
            self.system_info = {}
            self.hidraw_path = None
            self.sen_auto = False
            self._active_auto_sen = 0
            self.ffb_muted = False
            self._ffb_mute_token = getattr(self, "_ffb_mute_token", 0) + 1
            self._last_profile = None
            self._abort_vibration = True
            self._vibration_token = getattr(self, "_vibration_token", 0) + 1
            fd = self._fd
            self._fd = None
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass

    def check_connection(self) -> bool:
        """
        Verify device node presence and active connection.
        Returns True if connected and healthy, False otherwise.
        Automatically reconnects if the hardware is plugged back in.
        """
        with self._lock:
            if not self.connected or self._fd is None:
                fd = None
                hidraw_path = None
            else:
                fd = self._fd
                hidraw_path = self.hidraw_path

        if fd is None:
            match = self.find_hidraw_path()
            if match:
                return self.connect()
            return False

        if not hidraw_path or not os.path.exists(hidraw_path):
            self.disconnect()
            return False

        try:
            _, _, x = select([fd], [], [fd], 0)
            if x:
                self.disconnect()
                return False
        except (OSError, ValueError, TypeError):
            self.disconnect()
            return False
        return True

    def write_report(self, data: list[int]) -> int:
        """Write raw HID report buffer directly to hidraw with thread safety and non-blocking retry."""
        if self._fd is None or not self.connected:
            return 0
        should_disconnect = False
        bytes_written = 0
        with self._lock:
            if self._fd is None or not self.connected:
                return 0
            payload = bytes(data)
            for attempt in range(2):
                try:
                    bytes_written = os.write(self._fd, payload)
                    break
                except BlockingIOError:
                    time.sleep(0.002)
                    continue
                except (OSError, ValueError) as e:
                    err_code = getattr(e, 'errno', None)
                    if err_code in (errno.EAGAIN, errno.EWOULDBLOCK):
                        time.sleep(0.002)
                        continue
                    # Fatal hardware disconnection error (ENODEV, EIO, EBADF)
                    logger.warning(f"Fatal device error during write (disconnecting): {e}")
                    should_disconnect = True
                    break
                except Exception as e:
                    logger.error(f"Error writing report to hidraw: {e}")
                    break

        if should_disconnect:
            self.disconnect()

        return bytes_written

    def set_revleds(self, colors: list[tuple[int, int, int]]):
        """Set the multi-color RevLEDs on the rim (count from detected rim)."""
        rim = self.rim
        count = rim.rev_leds if rim else 9
        buf = [REPORT_ID_DIRECT_DRIVE, CMD_LED_MC, LED_SUB_RPM]
        for r, g, b in colors[:count]:
            val = encode_bgr565(r, g, b)
            buf.append((val >> 8) & 0xFF)
            buf.append(val & 0xFF)
        buf.extend([0x00] * (64 - len(buf)))
        self.write_report(buf)

    def set_flagleds(self, colors: list[tuple[int, int, int]]):
        """Set the Flag LEDs on the rim (count from detected rim)."""
        rim = self.rim
        count = rim.flag_leds if rim else 6
        buf = [REPORT_ID_DIRECT_DRIVE, CMD_LED_MC, LED_SUB_FLAGS]
        for r, g, b in colors[:count]:
            val = encode_bgr565(r, g, b)
            buf.append((val >> 8) & 0xFF)
            buf.append(val & 0xFF)
        buf.extend([0x00] * (64 - len(buf)))
        self.write_report(buf)

    def set_display_text(self, text: str):
        """Send up to 3 characters to the rim's 7-segment / OLED display."""
        s1, s2, s3 = text_to_segment_bytes(text)
        payload = [REPORT_ID_LEGACY_CMD] + CMD_DISPLAY_PREFIX + [s1, s2, s3]
        self.write_report(payload)

    def clear_display(self):
        """Clear the rim display back to blank."""
        payload = [REPORT_ID_LEGACY_CMD] + CMD_DISPLAY_PREFIX + [0x00, 0x00, 0x00]
        self.write_report(payload)

    def apply_tuning_profile(
        self,
        profile: TuningProfile,
        *,
        _preserve_auto: bool = False,
        _allow_ff_write: bool = False,
    ) -> bool:
        """Write all tuning attributes from the profile into the hardware registers."""
        if not _preserve_auto:
            self._last_profile = profile
            self._active_auto_sen = 0
        try:
            sen_val = int(getattr(profile, "sen", 0))
        except (ValueError, TypeError):
            sen_val = 0

        # Encode SEN to match hid-fanatecff (hid-ftecff-tuning.c):
        # - 2520° DD bases (CSL DD / DD Pro / DD1 / DD2): raw = (deg // 10 - 127) & 0xFF,
        #   AUT (2530) = 0x7E (126).
        # - 1080° belt bases (CSW / CSL Elite): raw = deg // 10, AUT (1090) = 109 (0x6D).
        is_belt_base = self._is_belt_base()
        is_auto = sen_val <= 0 or sen_val < 45

        if is_auto:
            raw_sen = 109 if is_belt_base else 0x7E  # AUT code (1090 / 2530)
            new_active_sen = 900
        elif sen_val < 90:
            raw_sen = 9 if is_belt_base else ((9 - 127) & 0xFF)
            new_active_sen = 90
        elif is_belt_base:
            clamped = min(sen_val, 1080)
            raw_sen = (clamped // 10) & 0xFF
            new_active_sen = clamped
        else:
            clamped = min(sen_val, 2520)
            raw_sen = ((clamped // 10) - 127) & 0xFF
            new_active_sen = clamped

        try:
            slot = max(1, min(5, int(float(getattr(profile, "slot", 1)))))
        except (ValueError, TypeError):
            slot = 1

        # 1. Select Slot
        buf = [REPORT_ID_DIRECT_DRIVE, CMD_TUNING, 0x01, slot & 0xFF] + [0x00] * 60
        self.write_report(buf)
        time.sleep(0.01)

        # 2. Build full tuning report buffer with all registers populated safely coerced
        def safe_int(attr, default=0):
            try:
                return int(getattr(profile, attr, default))
            except (ValueError, TypeError):
                return default

        ff_val = 0 if (getattr(self, "ffb_muted", False) and not _allow_ff_write) else max(0, min(100, safe_int("ff", 100)))
        reg_values = {
            "SLOT": slot,
            "SEN": raw_sen,
            "FF": ff_val,
            "FFS": 1 if bool(getattr(profile, "ffs", 1)) and str(getattr(profile, "ffs", 1)) not in ("0", "False") else 0,
            "NDP": max(0, min(100, safe_int("ndp", 50))),
            "NFR": max(0, min(100, safe_int("nfr", 0))),
            "NIN": max(0, min(100, safe_int("nin", 0))),
            "INT": max(0, min(20, safe_int("int_filter", 11))),
            "FEI": max(0, min(100, safe_int("fei", 100))),
            "FOR": max(0, min(12, safe_int("for_mult", 100) // 10)),
            "SPR": max(0, min(12, safe_int("spr_mult", 100) // 10)),
            "DPR": max(0, min(12, safe_int("dpr_mult", 100) // 10)),
            "SHO": max(0, min(10, safe_int("sho", 100) // 10)),
            "BLI": max(0, min(100, safe_int("bli", 0))),
            "BRF": max(0, min(100, safe_int("brf", 50))),
            "FUL": max(0, min(100, safe_int("ful", 100))),
            "MPS": max(0, min(3, safe_int("mps", 3))),
            "ACP": max(1, min(4, safe_int("acp", 1))),
        }

        # NOTE: DRI does not exist on Direct-Drive bases (hidden by Fanatec's own app).
        out_buf = [REPORT_ID_DIRECT_DRIVE, CMD_TUNING, 0x00] + [0x00] * 61
        for reg_name, raw_val in reg_values.items():
            if reg_name in TUNING_REGISTERS:
                addr = TUNING_REGISTERS[reg_name]
                out_buf[addr + 1] = int(raw_val) & 0xFF
        written = self.write_report(out_buf)
        ok = bool(written and written > 0)
        if ok:
            self.active_sen = new_active_sen
            if not _preserve_auto:
                self.sen_auto = is_auto
        time.sleep(0.01)
        return ok

    def set_sen(self, degrees: int, *, preserve_auto: bool = False) -> bool:
        """Set steering sensitivity (SEN) in degrees (0 = Auto) on the wheelbase.

        Prefers hid-fanatecff's `/sys/class/ftec_tuning/*/SEN` single-register
        attribute when writable, and falls back to re-sending the last applied
        tuning profile with the updated SEN over hidraw.
        """
        if not self.connected:
            return False

        max_sen = 1080 if self._is_belt_base() else 2520
        if degrees <= 0:
            target = 0
        else:
            target = max(90, min(max_sen, int(round(degrees / 10.0)) * 10))

        for path in sorted(glob.glob("/sys/class/ftec_tuning/*/SEN")):
            try:
                with open(path, "w") as f:
                    f.write(f"{target}\n")
                if preserve_auto:
                    self._active_auto_sen = target
                else:
                    self.sen_auto = (target == 0)
                    self._active_auto_sen = 0
                self.active_sen = 900 if target == 0 else target
                return True
            except OSError:
                continue

        if self._last_profile is not None:
            from dataclasses import replace
            try:
                updated = replace(self._last_profile, sen=target)
            except TypeError:
                updated = TuningProfile(sen=target)
            if self.apply_tuning_profile(updated, _preserve_auto=True):
                if preserve_auto:
                    self._active_auto_sen = target
                else:
                    self.sen_auto = (target == 0)
                    self._active_auto_sen = 0
                return True

        return False

    def _write_ff_strength(self, ff_pct: int) -> bool:
        """Write wheelbase FF strength (0-100%) preserving active SEN/Auto-SEN."""
        if not self.connected:
            return False
        clamped = max(0, min(100, int(ff_pct)))
        for path in sorted(glob.glob("/sys/class/ftec_tuning/*/FF")):
            try:
                with open(path, "w") as f:
                    f.write(f"{clamped}\n")
                return True
            except OSError:
                continue

        if self._last_profile is not None:
            from dataclasses import replace
            sen_to_keep = (
                self._active_auto_sen
                if (self.sen_auto and getattr(self, "_active_auto_sen", 0))
                else self._last_profile.sen
            )
            try:
                updated = replace(self._last_profile, ff=clamped, sen=sen_to_keep)
            except TypeError:
                updated = TuningProfile(ff=clamped, sen=sen_to_keep)
            return self.apply_tuning_profile(updated, _preserve_auto=True, _allow_ff_write=True)
        return False

    def set_ffb_muted(self, muted: bool, *, ramp_steps: int = 4, ramp_step_s: float = 0.08) -> bool:
        """Safety FFB mute (used when the active sim loses window focus).

        When muted: drops hardware FF strength to 0% and zeroes active forces so
        background game FFB cannot snap the wheel.
        When unmuted: smoothly ramps FF back to the active profile's strength
        (aborted immediately if muted again, emergency-stopped, or disconnected).
        """
        with self._lock:
            self._ffb_mute_token = getattr(self, "_ffb_mute_token", 0) + 1
            token = self._ffb_mute_token
            if muted:
                if self.ffb_muted:
                    return True
                self.ffb_muted = True
                self.stop_all_forces()
                ok = self._write_ff_strength(0) if self.connected else False
                logger.info("Focus safety: muted wheelbase FFB (FF=0%)")
                return ok

            if not self.ffb_muted:
                return True
            self.ffb_muted = False
            if not self.connected or self.output_inhibited:
                return False
            self.stop_all_forces()
            target_ff = max(0, min(100, int(getattr(self._last_profile, "ff", 100))))

        steps = max(1, int(ramp_steps))
        if steps == 1 or ramp_step_s <= 0 or target_ff <= 0:
            return self._write_ff_strength(target_ff)

        def _ramp():
            for i in range(1, steps + 1):
                with self._lock:
                    if (
                        self._ffb_mute_token != token
                        or self.ffb_muted
                        or self.output_inhibited
                        or not self.connected
                    ):
                        return
                lvl = max(1, int(round(target_ff * (i / steps)))) if i < steps else target_ff
                self._write_ff_strength(lvl)
                if i < steps:
                    time.sleep(ramp_step_s)
            logger.info(f"Focus safety: restored wheelbase FFB (FF={target_ff}%)")

        threading.Thread(target=_ramp, daemon=True, name="FFBRampThread").start()
        return True

    def calibrate_center(self) -> bool:
        """Trigger hardware center calibration in wheelbase non-volatile memory.

        Prefers hid-fanatecff's `/sys/class/ftec_tuning/*/CENTER` sysfs trigger
        (the kernel driver owns the primary HID interface that accepts the
        64-byte `0x01 0xF9 0x05` report). Falls back to `pkexec` if `CENTER`
        exists but isn't writable by the current user, and to a direct 64-byte
        hidraw report when `hid-fanatecff` is absent.
        """
        center_nodes = sorted(glob.glob("/sys/class/ftec_tuning/*/CENTER"))
        for path in center_nodes:
            try:
                with open(path, "w") as f:
                    f.write("1\n")
                return True
            except PermissionError:
                import shutil
                import subprocess
                if shutil.which("pkexec"):
                    try:
                        r = subprocess.run(
                            ["pkexec", "sh", "-c", 'printf 1 > "$1"', "--", path],
                            capture_output=True, text=True, timeout=60,
                        )
                        if r.returncode == 0:
                            return True
                    except Exception as e:
                        logger.warning(f"pkexec CENTER calibration failed: {e}")
                return False
            except OSError as e:
                logger.warning(f"Sysfs CENTER write failed on {path}: {e}")

        payload = [REPORT_ID_LEGACY_CMD, 0xF9, 0x05] + [0x00] * 61
        return self.write_report(payload) > 0

    def send_constant_force(self, level: int):
        """
        Send constant torque command to direct drive motor.
        level: signed integer from -32768 (full left) to +32767 (full right). 0 = no force.
        """
        # Check and write hold the same (reentrant) lock: no force can slip
        # between the inhibit gate and the HID write.
        with self._lock:
            if self.output_inhibited or (getattr(self, "ffb_muted", False) and level != 0):
                return
            if self._fd is None or not self.connected:
                return
            if level == 0:
                # Disable slot 0
                payload = [REPORT_ID_LEGACY_CMD, 0x03, 0x08, 0x00, 0x80, 0x00, 0x00, 0x01]
            else:
                clamped = max(-32768, min(32767, int(level)))
                val = (clamped + 0x8000) & 0xFFFF
                payload = [REPORT_ID_LEGACY_CMD, 0x01, 0x08, val & 0xFF, (val >> 8) & 0xFF, 0x00, 0x00, 0x01]
            self.write_report(payload)

    def send_centering_spring(self, strength: int = 50):
        """
        Engage hardware autocenter spring effect.
        strength: 0 to 100% (0 disables the spring).
        """
        with self._lock:
            if self.output_inhibited or (getattr(self, "ffb_muted", False) and strength > 0):
                return
            if self._fd is None or not self.connected:
                return
            if strength <= 0:
                payload = [REPORT_ID_LEGACY_CMD, 0x13, 0x0B, 0x80, 0x80, 0x00, 0x00, 0x00]
            else:
                coeff = max(1, min(15, int((strength / 100.0) * 15)))
                k = (coeff << 4) | coeff
                payload = [REPORT_ID_LEGACY_CMD, 0x11, 0x0B, 0x80, 0x80, k, 0x00, 0xFF]
            self.write_report(payload)

    def send_damper_friction(self, friction: int = 50):
        """
        Apply mechanical friction/damper resistance to wheel rotation.
        friction: 0 to 100% (0 disables friction).
        """
        with self._lock:
            if self.output_inhibited or (getattr(self, "ffb_muted", False) and friction > 0):
                return
            if self._fd is None or not self.connected:
                return
            if friction <= 0:
                payload = [REPORT_ID_LEGACY_CMD, 0x43, 0x0C, 0x00, 0x00, 0x00, 0x00, 0x00]
            else:
                coeff = max(1, min(255, int((friction / 100.0) * 255)))
                payload = [REPORT_ID_LEGACY_CMD, 0x41, 0x0C, coeff, 0x00, coeff, 0x00, 0xFF]
            self.write_report(payload)

    def send_handle_vibration(self, left: int = 0, right: int = 0):
        """
        Trigger rim grip vibration motors and peripheral pedal rumble motors.
        left, right: 0 to 255 intensity.
        """
        with self._lock:
            if self.output_inhibited or (getattr(self, "ffb_muted", False) and (left > 0 or right > 0)):
                return
            if self._fd is None or not self.connected:
                return
            payload = [
                REPORT_ID_LEGACY_CMD,
                *CMD_LEGACY_RUMBLE_PREFIX,
                max(0, min(255, int(left))),
                max(0, min(255, int(right))),
                0x00
            ]
            self.write_report(payload)

    def vibrate_wheel(self, intensity: int = 100, duration: float = 1.0, freq: int = 18):
        """
        Execute symmetric zero-rotation tactile rumble through the direct drive motor
        and peripheral pedal rumble motors concurrently.
        intensity: 0 to 100%.
        duration: duration in seconds.
        freq: oscillation frequency in Hz (optimal 18 Hz for wheel mechanical inertia).
        """
        if self._fd is None or not self.connected:
            return

        with self._lock:
            self._vibration_token = getattr(self, "_vibration_token", 0) + 1
            current_token = self._vibration_token
            self._abort_vibration = False

        clamped_intensity = max(0, min(100, int(intensity)))
        amp = int((clamped_intensity / 100.0) * 6000)

        # Trigger peripheral pedal/handle rumble packet concurrently
        pedal_val = int((clamped_intensity / 100.0) * 255)
        self.send_handle_vibration(pedal_val, pedal_val)

        if amp <= 0:
            self.send_constant_force(0)
            self.send_handle_vibration(0, 0)
            return

        period = 1.0 / max(1, freq)
        half = period / 2.0
        end_time = time.time() + duration

        while time.time() < end_time and not self._abort_vibration and self._vibration_token == current_token:
            self.send_constant_force(amp)
            time.sleep(half)
            if self._abort_vibration or self._vibration_token != current_token:
                break
            self.send_constant_force(-amp)
            time.sleep(half)

        # Only reset forces if no newer vibration has superseded this one
        if self._vibration_token == current_token:
            self.send_constant_force(0)
            self.send_handle_vibration(0, 0)

    def stop_all_forces(self):
        """Emergency stop: zero and disable all active motor effects and vibrations."""
        self._abort_vibration = True
        self.send_constant_force(0)
        self.send_centering_spring(0)
        self.send_damper_friction(0)
        self.send_handle_vibration(0, 0)

    def emergency_stop(self):
        """Zero all forces, then inhibit: atomic under the device lock so no
        background thread can interleave a force between the zeroes and the gate."""
        with self._lock:
            self.stop_all_forces()
            self.output_inhibited = True
