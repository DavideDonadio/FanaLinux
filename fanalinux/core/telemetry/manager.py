"""
Telemetry Manager: Bridges sim games to Fanatec LEDs and OLED Display.
Includes Adaptive Peak RPM Auto-Calibration and Car Database.
"""

import logging
import math
import os
import time
from typing import Any

from fanalinux.core.dynamic_ffb_engine import DynamicFFBEngine
from fanalinux.core.haptics import HapticEngine
from fanalinux.core.persistence import load_json_dict, save_json_dict
from fanalinux.core.telemetry.ac import AssettoCorsaTelemetry
from fanalinux.core.telemetry.acc_broadcast import ACCBroadcastTelemetry
from fanalinux.core.telemetry.ams2 import AMS2Telemetry
from fanalinux.core.telemetry.beamng import BeamNGTelemetry
from fanalinux.core.telemetry.dirt import DirtRallyTelemetry
from fanalinux.core.telemetry.f1 import F1Telemetry
from fanalinux.core.telemetry.forza import ForzaTelemetry
from fanalinux.core.telemetry.pulse import PulseTelemetry
from fanalinux.core.telemetry.scs import SCSTelemetry

logger = logging.getLogger("fanalinux.telemetry.manager")

LEDS_SETTINGS_PATH = os.path.expanduser("~/.config/fanalinux/leds.json")

TELEMETRY_FACTORIES = {
    "ac_udp": AssettoCorsaTelemetry,
    "acc_broadcast": ACCBroadcastTelemetry,
    "ams2_udp": AMS2Telemetry,
    "beamng_outgauge": BeamNGTelemetry,
    "dirt_udp": DirtRallyTelemetry,
    "f1_udp": F1Telemetry,
    "forza_udp": ForzaTelemetry,
    "pulse": PulseTelemetry,
    "scs_shm": SCSTelemetry,
}


class TelemetryManager:
    def __init__(self, device):
        self.device = device
        self.enabled = False
        self.display_mode = "gear"  # "gear", "speed", or "custom"
        self.max_rpm = 6500         # Sane baseline (adaptive tracking will refine)
        self.peak_rpm_seen = 0
        self.auto_detect_rpm = True
        self.rev_start_pct = 55
        self.rev_end_pct = 96
        self._load_led_settings()

        self._clients: dict[str, Any] = {}
        self.active_telemetry_type = "ac_udp"
        self.active_client = self._get_client("ac_udp")

        self.haptic_engine = HapticEngine(self.device)
        self.dynamic_ffb_engine = DynamicFFBEngine(self.device)
        self._last_gear = None
        self._last_speed_txt = None
        self._last_flag_state = None
        self._last_rev_colors = None
        self._limiter_strobe = False
        self._last_strobe_at = 0.0
        self._stream_was_alive = False
        self._last_frame_at = 0.0
        self._auto_sen_applied = 0
        self._prev_rpm = None
        self._prev_gear_for_rpm = None

    def _get_client(self, telem_type: str):
        if telem_type not in self._clients:
            factory = TELEMETRY_FACTORIES.get(telem_type, AssettoCorsaTelemetry)
            self._clients[telem_type] = factory(
                on_telemetry=self._handle_telemetry,
                on_car_detected=self.set_car_name
            )
        return self._clients[telem_type]

    def invalidate_output_caches(self):
        """Forget cached hardware state after emergency stops and reconnects."""
        self._last_gear = None
        self._last_speed_txt = None
        self._last_flag_state = None
        self._last_rev_colors = None
        self._limiter_strobe = False
        self._last_strobe_at = 0.0
        self._auto_sen_applied = 0
        try:
            self.dynamic_ffb_engine.invalidate_cache()
        except Exception:
            pass

    # Health is measured by dispatched telemetry frames, not UDP datagrams:
    # parsers silently drop short/wrong-type packets, so a junk stream must
    # not count as alive. Matches the SCS frozen-buffer timeout.
    STREAM_LOST_AFTER = 4.0

    def check_stream_health(self):
        """Zero stuck motor outputs if the stream dies silently.
        Polled from the UI heartbeat: on the alive->lost transition,
        clear haptic levels and the damper overlay (timeout path never
        calls stop(), so without this the last forces stick on the wheel).
        Also covers a game exit while Auto-Profile is disabled."""
        if not self.enabled:
            self._stream_was_alive = False
            return
        alive = (time.monotonic() - self._last_frame_at) < self.STREAM_LOST_AFTER
        if self._stream_was_alive and not alive:
            logger.warning("Telemetry stream lost: clearing haptic and damper outputs")
            try:
                self.haptic_engine.zero_outputs()
            except Exception:
                pass
            try:
                self.dynamic_ffb_engine.reset()
            except Exception:
                pass
            if getattr(self, "_auto_sen_applied", 0) and getattr(self.device, "sen_auto", False):
                try:
                    self.device.set_sen(0, preserve_auto=True)
                except Exception:
                    pass
            self._auto_sen_applied = 0
        self._stream_was_alive = alive

    @property
    def is_connected(self) -> bool:
        return bool(self.active_client and getattr(self.active_client, "is_connected", False))

    @property
    def is_running(self) -> bool:
        return bool(self.enabled or (self.active_client and getattr(self.active_client, "is_running", False)))

    def start(self, telemetry_type: str | None = None):
        target_type = telemetry_type or self.active_telemetry_type or "ac_udp"
        switching_type = self.active_telemetry_type != target_type

        # Stop previous client BEFORE enabling to free ports (e.g. 20777) and avoid races
        if self.active_client and switching_type:
            try:
                self.active_client.stop()
            except Exception:
                pass
            if self._auto_sen_applied and getattr(self.device, "sen_auto", False):
                try:
                    self.device.set_sen(0, preserve_auto=True)
                except Exception:
                    pass
            self._auto_sen_applied = 0

        self._last_gear = None
        self._last_speed_txt = None
        self._last_flag_state = None
        self._last_rev_colors = None
        self._limiter_strobe = False
        self._last_strobe_at = 0.0
        self.peak_rpm_seen = 0
        self._prev_rpm = None
        self._prev_gear_for_rpm = None

        self.active_telemetry_type = target_type
        self.active_client = self._get_client(target_type)
        if self.auto_detect_rpm:
            default_max = getattr(self.active_client, "default_max_rpm", None)
            self.max_rpm = int(default_max) if isinstance(default_max, (int, float)) and default_max >= 500 else 6500
        self.enabled = True
        self.active_client.start()
        self.haptic_engine.start()

    def stop(self):
        self.enabled = False
        self._stream_was_alive = False
        self._last_gear = None
        self._last_speed_txt = None
        self._last_flag_state = None
        self._last_rev_colors = None
        self._limiter_strobe = False
        self._last_strobe_at = 0.0
        # Stop all instantiated clients FIRST so no worker frame can re-apply SEN or outputs
        for client in self._clients.values():
            try:
                client.stop()
            except Exception:
                pass
        if self._auto_sen_applied and getattr(self.device, "sen_auto", False):
            try:
                self.device.set_sen(0, preserve_auto=True)
            except Exception:
                pass
        self._auto_sen_applied = 0
        self.peak_rpm_seen = 0
        self._prev_rpm = None
        self._prev_gear_for_rpm = None
        self.haptic_engine.stop()
        self.dynamic_ffb_engine.reset()
        if self.device and self.device.connected:
            self.device.set_revleds([(0, 0, 0)] * 9)
            self.device.set_flagleds([(0, 0, 0)] * 6)
            self.device.clear_display()

    def _load_led_settings(self):
        data = load_json_dict(LEDS_SETTINGS_PATH)
        if not data:
            return
        try:
            start = int(data.get("rev_start_pct", 55))
            end = int(data.get("rev_end_pct", 96))
        except (TypeError, ValueError):
            return
        self.rev_start_pct, self.rev_end_pct = self._clamp_rev_range(start, end)

    @staticmethod
    def _clamp_rev_range(start_pct: int, end_pct: int) -> tuple[int, int]:
        start = max(0, min(90, int(start_pct)))
        end = max(50, min(100, int(end_pct)))
        if end < start + 5:
            end = min(100, start + 5)
            start = max(0, end - 5)
        return start, end

    def set_rev_range(self, start_pct: int, end_pct: int):
        """Update and persist the RevLED bottom/top percentage window."""
        self.rev_start_pct, self.rev_end_pct = self._clamp_rev_range(start_pct, end_pct)
        self._last_rev_colors = None
        save_json_dict(LEDS_SETTINGS_PATH, {
            "rev_start_pct": self.rev_start_pct,
            "rev_end_pct": self.rev_end_pct,
        })

    def set_car_name(self, car_name: str):
        """Reset peak RPM tracking when switching cars so auto-learn adapts cleanly."""
        self.peak_rpm_seen = 0
        self._prev_rpm = None
        self._prev_gear_for_rpm = None
        if getattr(self, "auto_detect_rpm", True):
            client = getattr(self, "active_client", None)
            default_max = getattr(client, "default_max_rpm", None) if client is not None else None
            self.max_rpm = int(default_max) if isinstance(default_max, (int, float)) and default_max >= 500 else 6500

    def _handle_telemetry(self, rpm: int, gear: int, speed_kmh: float, abs_active: bool, tc_active: bool,
                          wheel_slip=(0.0, 0.0, 0.0, 0.0),
                          wheel_speed=(0.0, 0.0, 0.0, 0.0),
                          suspension=(0.0, 0.0, 0.0, 0.0),
                          steer_angle=0.0):
        if not self.enabled or not self.device or not self.device.connected:
            return

        if not math.isfinite(speed_kmh):
            speed_kmh = 0.0

        self._last_frame_at = time.monotonic()

        client = getattr(self, "active_client", None)
        if getattr(self.device, "sen_auto", False) and client is not None:
            car_lock = int(getattr(client, "steer_lock_deg", 0) or 0)
            if 90 <= car_lock <= 2520:
                target_sen = max(90, min(2520, int(round(car_lock / 10.0)) * 10))
                if target_sen != getattr(self, "_auto_sen_applied", 0):
                    try:
                        if self.device.set_sen(target_sen, preserve_auto=True):
                            self._auto_sen_applied = target_sen
                            logger.info(f"Auto-SEN: set wheelbase range to {target_sen}° for car")
                    except Exception as e:
                        logger.debug(f"Auto-SEN update skipped: {e}")
            elif car_lock == 0 and getattr(self, "_auto_sen_applied", 0) != 0:
                try:
                    self.device.set_sen(0, preserve_auto=True)
                except Exception as e:
                    logger.debug(f"Auto-SEN restore skipped: {e}")
                self._auto_sen_applied = 0
        client_max_rpm = getattr(client, "max_rpm", 0) if client is not None else 0
        client_default_max = getattr(client, "default_max_rpm", None) if client is not None else None
        client_auth_flag = getattr(client, "has_authoritative_max", False) if client is not None else False
        has_authoritative_max = bool(
            (isinstance(client_auth_flag, bool) and client_auth_flag and client_max_rpm and client_max_rpm > 0)
            or (client_max_rpm and client_max_rpm > 0 and client_max_rpm != client_default_max)
            or (client_max_rpm and 500 <= client_max_rpm < 3000)
        )

        # Adaptive Peak Tracking: learns the car's actual rev ceiling live when
        # the sim/car doesn't report max_rpm, and expands upward if a car ever
        # legitimately revs past the baseline in a forward gear.
        prev_rpm = getattr(self, "_prev_rpm", None)
        prev_gear = getattr(self, "_prev_gear_for_rpm", None)
        self._prev_rpm = rpm
        self._prev_gear_for_rpm = gear
        if self.auto_detect_rpm:
            if (
                not has_authoritative_max
                and isinstance(client_default_max, (int, float))
                and client_default_max >= 500
                and self.peak_rpm_seen == 0
                and self.max_rpm < int(client_default_max)
            ):
                self.max_rpm = int(client_default_max)
            now = time.monotonic()
            dt = max(0.001, now - getattr(self, "_last_rpm_at", now))
            self._last_rpm_at = now
            if gear > 0 and (prev_gear is None or gear >= prev_gear):
                allowed_jump = max(500.0, 15000.0 * dt)
                climb_ok = (prev_rpm is None) or (rpm - prev_rpm <= allowed_jump)
                if rpm > self.peak_rpm_seen and climb_ok:
                    self.peak_rpm_seen = rpm
                    if self.peak_rpm_seen > self.max_rpm and not has_authoritative_max:
                        self.max_rpm = self.peak_rpm_seen

        # 1. Update OLED Display
        display_sent = False
        if self.display_mode == "gear":
            if gear != self._last_gear:
                self._last_gear = gear
                gear_str = "R" if gear < 0 else ("N" if gear == 0 else str(gear))
                self.device.set_display_text(gear_str)
                display_sent = True
        elif self.display_mode == "speed":
            speed_int = max(0, min(999, int(speed_kmh)))
            speed_txt = f"{speed_int:03d}"
            if speed_txt != getattr(self, "_last_speed_txt", None):
                self._last_speed_txt = speed_txt
                self.device.set_display_text(speed_txt)
                display_sent = True

        # 2. Update 9 RevLEDs
        # Scale: rev lights start at rev_start_pct and strobe at rev_end_pct.
        # When Auto-Detect is enabled, prefer protocol-reported max_rpm
        # (e.g. SCS trucks ~2000-2500 RPM, F1 13500 RPM) without clamping
        # low-rev vehicles up to 3000 RPM. Manual override always wins.
        if not self.auto_detect_rpm:
            effective_max = max(500, int(self.max_rpm))
        elif has_authoritative_max:
            effective_max = max(500, int(client_max_rpm))
        else:
            effective_max = max(3000, self.max_rpm)
        pct = max(0.0, min(1.0, rpm / effective_max))
        start_ratio = getattr(self, "rev_start_pct", 55) / 100.0
        end_ratio = max(start_ratio + 0.05, getattr(self, "rev_end_pct", 96) / 100.0)
        
        # Shift spectrum: Green (LED 1..3), Yellow (4..6), Red (7..8), Blue (9)
        colors = [
            (0, 255, 0), (0, 255, 0), (0, 255, 0),
            (255, 255, 0), (255, 255, 0), (255, 255, 0),
            (255, 0, 0), (255, 0, 0), (0, 0, 255)
        ]

        if pct >= end_ratio:
            # Shift limit reached: Strobe all blue/white at ~12 Hz instead of every telemetry frame
            now_strobe = time.monotonic()
            if (now_strobe - getattr(self, "_last_strobe_at", 0.0)) >= 0.08:
                self._limiter_strobe = not self._limiter_strobe
                self._last_strobe_at = now_strobe
            active_colors = [(0, 150, 255)] * 9 if self._limiter_strobe else [(0, 0, 0)] * 9
        elif pct >= start_ratio:
            self._limiter_strobe = False
            self._last_strobe_at = 0.0
            # Map start_ratio..end_ratio evenly across all 9 LEDs (1..9)
            active_count = int(((pct - start_ratio) / (end_ratio - start_ratio)) * 9) + 1
            active_count = max(1, min(9, active_count))
            active_colors = colors[:active_count] + [(0, 0, 0)] * (9 - active_count)
        else:
            self._limiter_strobe = False
            self._last_strobe_at = 0.0
            active_colors = [(0, 0, 0)] * 9

        rev_colors = tuple(active_colors)
        now_led = time.monotonic()
        last_rev_at = getattr(self, "_last_rev_sent_at", 0.0)
        if rev_colors != getattr(self, "_last_rev_colors", None) or (now_led - last_rev_at) >= 0.5:
            if display_sent:
                # Give the rim MCU a brief gap after a 0x01 OLED display report
                # so it doesn't drop the immediately following 0xFF RevLED report.
                time.sleep(0.005)
            self._last_rev_colors = rev_colors
            self._last_rev_sent_at = time.monotonic()
            self.device.set_revleds(active_colors)

        # 3. Handle Flag LEDs on ABS / TC alerts with state tracking and black turn-off
        flag_state = "ABS" if abs_active else ("TC" if tc_active else "OFF")
        if flag_state != getattr(self, "_last_flag_state", None):
            self._last_flag_state = flag_state
            if abs_active:
                self.device.set_flagleds([(255, 255, 0)] * 6)  # Yellow ABS warning
            elif tc_active:
                self.device.set_flagleds([(0, 100, 255)] * 6)   # Blue TC warning
            else:
                self.device.set_flagleds([(0, 0, 0)] * 6)        # Turn off LEDs

        # 4. Trigger Haptic Vibration Pulses (ABS, TC, Rev Limiter, Engine, Wheel Lock/Spin, Slip)
        self.haptic_engine.update_telemetry(
            rpm, effective_max, abs_active, tc_active, speed_kmh,
            wheel_slip=wheel_slip,
            wheel_speed=wheel_speed,
            suspension=suspension,
            steer_angle=steer_angle
        )

        # 5. Execute Dynamic FFB Damper Overlay (Speed-Sensitive & Reverse Driving Damper)
        active_sen = getattr(self.device, "active_sen", 900)
        if active_sen <= 0:
            active_sen = 900
        self.dynamic_ffb_engine.update_telemetry(
            speed_kmh, gear, steer_angle,
            wheel_speed=wheel_speed,
            active_sen=active_sen
        )
