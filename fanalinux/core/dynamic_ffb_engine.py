"""
Dynamic Force Feedback Engine (FanaLab 'FFB Dynamique' Parity).
Calculates and injects real-time PC-side telemetry damping overlays:
1. Speed-Sensitive Dynamic Damper (Stabilizes high-speed straights)
2. Reverse Driving Safety Damper (Prevents violent DD wheel snapping when rolling backwards)
"""

import logging
import time

from fanalinux.core.dynamic_ffb import DynamicFFBSettings, load_dynamic_ffb_settings

logger = logging.getLogger("fanalinux.dynamic_ffb")


class DynamicFFBEngine:
    def __init__(self, device, settings: DynamicFFBSettings | None = None):
        self.device = device
        self.settings = settings or load_dynamic_ffb_settings()
        self._last_applied_damping = -1
        self._reverse_fade_current = 0.0  # Smooth ramping for reverse damper
        self._last_update_time = time.time()

    def reload_settings(self):
        """Reload settings from disk."""
        self.settings = load_dynamic_ffb_settings()

    def update_telemetry(self, speed_kmh: float, gear: int, steer_angle: float,
                         wheel_speed=(0.0, 0.0, 0.0, 0.0), active_sen: int = 900):
        """
        Process incoming sim telemetry frame and compute damper overlay.
        steer_angle is normalized from -1.0 to 1.0 (-active_sen/2 to +active_sen/2 degrees).
        """
        if not self.device or not self.device.connected:
            return

        now = time.time()
        dt = max(0.001, min(0.1, now - self._last_update_time))
        self._last_update_time = now

        target_damping = 0

        # 1. Reverse Driving Safety Damper (reverse gear or rolling backwards in neutral)
        rolling_backwards = any(ws < -1.0 for ws in wheel_speed) if wheel_speed else False
        is_reverse = (gear < 0) or (gear == 0 and rolling_backwards)
        if self.settings.reverse_damper_enabled and is_reverse and (abs(speed_kmh) > 3.0 or rolling_backwards):
            # Time-based smooth ramp: fade_in 1..10 maps to 2.0s down to 0.2s ramp duration
            ramp_duration = max(0.2, (11 - self.settings.reverse_fade_in) * 0.2)
            self._reverse_fade_current = min(1.0, self._reverse_fade_current + (dt / ramp_duration))
            target_damping = int(self.settings.reverse_damper_strength * self._reverse_fade_current)
        else:
            self._reverse_fade_current = 0.0

            # 2. Speed-Sensitive Dynamic Damper
            if self.settings.speed_sensitive_enabled and speed_kmh >= self.settings.speed_threshold_min:
                # Calculate speed scaling factor (0.0 to 1.0)
                speed_range = max(10, self.settings.speed_threshold_max - self.settings.speed_threshold_min)
                speed_factor = min(1.0, max(0.0, (speed_kmh - self.settings.speed_threshold_min) / speed_range))

                # Calculate angle window factor scaled by active SEN
                max_deg = (active_sen / 2.0) if active_sen > 0 else 450.0
                actual_deg = abs(steer_angle * max_deg)
                half_range = max(5.0, self.settings.damper_effect_range / 2.0)

                if actual_deg <= half_range:
                    angle_factor = 1.0 - (actual_deg / half_range) * 0.5
                else:
                    # Taper off smoothly from 0.5 to 0.0 beyond the configured range
                    angle_factor = max(0.0, 0.5 * (1.0 - ((actual_deg - half_range) / 30.0)))

                target_damping = int(self.settings.damper_effect_strength * speed_factor * angle_factor)

        # Apply target damping to hardware if changed. Only record the value
        # when output is actually live: an inhibited/disconnected write is
        # discarded, and caching it would suppress the re-apply forever.
        target_damping = max(0, min(100, target_damping))
        if target_damping != self._last_applied_damping:
            if self.device and self.device.connected and not getattr(self.device, "output_inhibited", False):
                try:
                    self.device.send_damper_friction(target_damping)
                    self._last_applied_damping = target_damping
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"Could not apply dynamic damping: {e}")
            else:
                self._last_applied_damping = -1

    def invalidate_cache(self):
        """Forget the last applied value so the next frame re-applies.
        Call after emergency stops, disconnects and output re-arms: the
        hardware was zeroed behind this engine's back."""
        self._last_applied_damping = -1

    def reset(self):
        """Reset applied damping back to zero."""
        self._reverse_fade_current = 0.0
        if self._last_applied_damping is None or self._last_applied_damping > 0:
            if self.device and self.device.connected and not getattr(self.device, "output_inhibited", False):
                try:
                    self.device.send_damper_friction(0)
                    self._last_applied_damping = 0
                    return
                except Exception as e:  # noqa: BLE001
                    logger.debug(f"Could not reset dynamic damping: {e}")
            self._last_applied_damping = None
