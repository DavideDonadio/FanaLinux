"""
Euro Truck Simulator 2 & American Truck Simulator Telemetry Client for Linux.
Reads from POSIX Shared Memory (/dev/shm/SCSTelemetry or /dev/shm/SimTelemetryETS2)
created by the SCS SDK plugin on Linux.

Note on Haptics & Channel Support:
SCS telemetry provides RevLEDs, OLED gear/speed readouts, engine RPM vibration,
and speed-sensitive steering damping. Wheel slip and suspension kerb haptics
are not exported by the SCS truck physics interface.
"""

import logging
import math
import mmap
import os
import struct
import time
from collections.abc import Callable

from fanalinux.core.telemetry.base import BaseTelemetryClient

logger = logging.getLogger("fanalinux.telemetry.scs")

# Possible Linux shared memory paths for SCS Telemetry
SHM_PATHS = [
    "/dev/shm/SCSTelemetry",
    "/dev/shm/SimTelemetryETS2"
]


class SCSTelemetry(BaseTelemetryClient):
    """
    SCS Software Telemetry reader for Euro Truck Simulator 2 and American Truck Simulator.
    Reads binary shared memory at ~40Hz.
    """
    def __init__(self,
                 on_telemetry: Callable | None = None,
                 on_car_detected: Callable[[str], None] | None = None,
                 default_max_rpm: int = 2500,
                 poll_rate_hz: float = 40.0):
        super().__init__(on_telemetry=on_telemetry,
                         on_car_detected=on_car_detected,
                         default_max_rpm=default_max_rpm)
        self.poll_interval = 1.0 / max(10.0, min(100.0, poll_rate_hz))
        self._mmap_obj: mmap.mmap | None = None
        self._fd: int | None = None
        self._last_sim_time: int | None = None
        self._last_render_time: int | None = None
        self._last_paused: bool | None = None
        self._last_time_change: float = time.time()

    def stop(self):
        super().stop()
        self._close_shm()

    def _close_shm(self):
        if self._mmap_obj:
            try:
                self._mmap_obj.close()
            except Exception:
                pass
            self._mmap_obj = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except Exception:
                pass
            self._fd = None
        self._last_sim_time = None
        self._last_render_time = None
        self._last_paused = None
        self._last_time_change = time.time()
        self.is_connected = False

    def _try_open_shm(self) -> bool:
        for path in SHM_PATHS:
            if os.path.exists(path):
                fd = None
                try:
                    fd = os.open(path, os.O_RDONLY)
                    size = os.path.getsize(path)
                    if size >= 1000:
                        mm = mmap.mmap(fd, length=0, access=mmap.ACCESS_READ)
                        self._fd = fd
                        self._mmap_obj = mm
                        self.is_connected = True
                        logger.info(f"Connected to SCS telemetry shared memory at {path} ({size} bytes)")
                        return True
                    else:
                        os.close(fd)
                        fd = None
                except Exception as e:
                    if fd is not None:
                        try:
                            os.close(fd)
                        except OSError:
                            pass
                    logger.debug(f"Failed to open shared memory at {path}: {e}")
        return False

    def _worker(self):
        while self._running:
            if self._mmap_obj is None:
                if not self._try_open_shm():
                    self._stop_event.wait(1.0)
                    continue

            try:
                self.process_frame(self._mmap_obj)
            except Exception as e:
                logger.debug(f"Error reading SCS shared memory: {e}")
                self._close_shm()
                self._stop_event.wait(1.0)
                continue

            self._stop_event.wait(self.poll_interval)

    def process_frame(self, mm: mmap.mmap):
        """
        Parse SCS Telemetry structure (v1.10 - v1.12 layout).
        Key offsets:
          4: bool paused
          504: int32 gear (-1=Rev, 0=Neutral, 1+=Fwd)
          740: float32 engineRpmMax
          948: float32 speed (m/s)
          952: float32 engineRpm
          956: float32 userSteer
          960: float32 userThrottle
          964: float32 userBrake
        """
        if len(mm) < 968:
            return

        # Paused flag at offset 4, game time at offset 8, render time at offset 24
        paused = struct.unpack_from("<?", mm, 4)[0]
        sim_time = struct.unpack_from("<Q", mm, 8)[0]
        render_time = struct.unpack_from("<Q", mm, 24)[0]

        # Resilient freshness watchdog (runs even while paused so exiting from the
        # pause menu times out cleanly instead of pumping 40 Hz zeros forever).
        now = time.time()
        time_ticked = (
            (sim_time != 0 and sim_time != self._last_sim_time)
            or (render_time != 0 and render_time != self._last_render_time)
        )
        pause_changed = self._last_paused is not None and paused != self._last_paused
        if time_ticked or pause_changed:
            if sim_time != 0:
                self._last_sim_time = sim_time
            if render_time != 0:
                self._last_render_time = render_time
            self._last_paused = paused
            self._last_time_change = now
            self.is_connected = True
        else:
            if self._last_paused is None:
                self._last_paused = paused
            if (
                (self._last_sim_time is not None or self._last_render_time is not None or paused)
                and (now - self._last_time_change) > 4.0
            ):
                # Frozen buffer: plugin crashed or game exited (including from pause menu)
                self.is_connected = False
                return

        if paused:
            self._dispatch_telemetry(
                rpm=0,
                gear=0,
                speed_kmh=0.0,
                abs_active=False,
                tc_active=False
            )
            return

        gear = struct.unpack_from("<i", mm, 504)[0]
        rpm_max = struct.unpack_from("<f", mm, 740)[0]
        speed_ms, rpm, steer, throttle, brake = struct.unpack_from("<5f", mm, 948)

        if math.isfinite(rpm_max) and rpm_max > 500.0:
            self.max_rpm = int(rpm_max)
            self.has_authoritative_max = True

        speed_kmh = max(0.0, float(speed_ms * 3.6)) if math.isfinite(speed_ms) else 0.0
        rpm_int = max(0, int(rpm)) if math.isfinite(rpm) else 0
        steer_val = float(steer) if math.isfinite(steer) else 0.0

        # Truck gear representation: gear < 0 is reverse (-1, -2...), 0 is neutral, > 0 forward
        display_gear = gear if gear >= 0 else -1

        self._dispatch_telemetry(
            rpm=rpm_int,
            gear=display_gear,
            speed_kmh=speed_kmh,
            abs_active=False,
            tc_active=False,
            steer_angle=steer_val
        )
