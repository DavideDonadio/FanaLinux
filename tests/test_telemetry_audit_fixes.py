"""Focused regression tests for the telemetry & dynamic FFB audit fixes."""

import io
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from fanalinux.core.dynamic_ffb_engine import DynamicFFBEngine
from fanalinux.core.haptics import HapticEngine
from fanalinux.core.telemetry.ac import AssettoCorsaTelemetry, parse_ac_packet
from fanalinux.core.telemetry.acc_broadcast import ACCBroadcastTelemetry
from fanalinux.core.telemetry.ams2 import AMS2Telemetry
from fanalinux.core.telemetry.base import PACKET_IGNORED, UdpTelemetryClient
from fanalinux.core.telemetry.f1 import F1Telemetry
from fanalinux.core.telemetry.forza import ForzaTelemetry
from fanalinux.core.telemetry.manager import TelemetryManager
from fanalinux.core.telemetry import pulse as pulse_mod
from fanalinux.core.telemetry.pulse import PulseTelemetry, Redirected
from fanalinux.core.telemetry import scs as scs_mod
from fanalinux.core.telemetry.scs import SCSTelemetry
from fanalinux.core.vibration import VibrationSettings


def _make_scs_buf(sim_time=100, rpm_max=2500.0, speed_ms=20.0, rpm=1500.0, steer=0.1):
    buf = bytearray(1024)
    struct.pack_into("<?", buf, 4, False)
    struct.pack_into("<Q", buf, 8, sim_time)
    struct.pack_into("<i", buf, 504, 5)
    struct.pack_into("<f", buf, 740, rpm_max)
    struct.pack_into("<5f", buf, 948, speed_ms, rpm, steer, 0.5, 0.0)
    return buf


class TestSCSAuditFixes(unittest.TestCase):
    def test_frozen_shm_does_not_reopen_or_leak_fd_and_recovers(self):
        frames = []
        client = SCSTelemetry(on_telemetry=lambda *a, **k: frames.append(a), poll_rate_hz=100.0)
        buf = _make_scs_buf(sim_time=1000)
        open_calls = 0

        def fake_open():
            nonlocal open_calls
            open_calls += 1
            client._mmap_obj = buf
            client.is_connected = True
            return True

        client._try_open_shm = fake_open
        client._running = True
        client._last_sim_time = 1000
        client._last_time_change = time.time() - 10.0  # already frozen

        t = threading.Thread(target=client._worker, daemon=True)
        t.start()
        try:
            time.sleep(0.08)
            self.assertEqual(open_calls, 1, "Frozen shm must not reopen at 40 Hz")
            self.assertFalse(client.is_connected)
            # Resume ticking sim_time in-place -> immediate recovery without reopening
            struct.pack_into("<Q", buf, 8, 1001)
            time.sleep(0.05)
            self.assertTrue(client.is_connected)
            self.assertEqual(open_calls, 1)
            self.assertTrue(frames)
        finally:
            client._running = False
            client._stop_event.set()
            t.join(timeout=2.0)

    def test_try_open_shm_closes_fd_on_mmap_failure(self):
        client = SCSTelemetry()
        closed_fds = []
        with patch.object(scs_mod, "SHM_PATHS", ["/fake/shm"]), \
             patch("os.path.exists", return_value=True), \
             patch("os.open", return_value=42), \
             patch("os.path.getsize", return_value=2048), \
             patch("mmap.mmap", side_effect=OSError("mmap failed")), \
             patch("os.close", side_effect=lambda fd: closed_fds.append(fd)):
            self.assertFalse(client._try_open_shm())
        self.assertEqual(closed_fds, [42])

    def test_non_finite_floats_guarded(self):
        frames = []
        client = SCSTelemetry(on_telemetry=lambda *a, **k: frames.append((a, k)))
        buf = _make_scs_buf(
            sim_time=1,
            rpm_max=float("nan"),
            speed_ms=float("inf"),
            rpm=float("nan"),
            steer=float("-inf"),
        )
        client.process_frame(buf)
        self.assertEqual(len(frames), 1)
        args, kwargs = frames[0]
        self.assertEqual(args[0], 0)
        self.assertEqual(args[2], 0.0)
        self.assertEqual(kwargs["steer_angle"], 0.0)
        self.assertEqual(client.max_rpm, 2500)


class TestACAuditFixes(unittest.TestCase):
    def test_ac_rtcarinfo_offsets(self):
        pkt = bytearray(328)
        pkt[0] = ord("a")
        struct.pack_into("<f", pkt, 8, 120.5)
        pkt[21] = 1
        pkt[22] = 1
        struct.pack_into("<f", pkt, 68, 8100.0)
        struct.pack_into("<f", pkt, 72, -0.45)
        struct.pack_into("<i", pkt, 76, 5)  # 4th gear
        struct.pack_into("<4f", pkt, 84, 100.0, 101.0, 102.0, 103.0)
        struct.pack_into("<4f", pkt, 132, 0.05, 0.06, 0.35, 0.38)
        struct.pack_into("<4f", pkt, 292, 0.11, 0.12, 0.13, 0.14)

        parsed = parse_ac_packet(bytes(pkt))
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed["steer_angle"], -0.45, places=4)
        self.assertEqual(parsed["wheel_speed"], (100.0, 101.0, 102.0, 103.0))
        for actual, expected in zip(parsed["wheel_slip"], (0.05, 0.06, 0.35, 0.38)):
            self.assertAlmostEqual(actual, expected, places=4)
        for actual, expected in zip(parsed["suspension"], (0.11, 0.12, 0.13, 0.14)):
            self.assertAlmostEqual(actual, expected, places=4)

    def test_ac_stop_closes_socket_after_worker_exits(self):
        events = []

        class FakeSock:
            def sendto(self, payload, addr):
                events.append("dismiss")

            def close(self):
                events.append("close")

        client = AssettoCorsaTelemetry()
        client._sock = FakeSock()
        with patch.object(
            AssettoCorsaTelemetry.__mro__[1],
            "stop",
            side_effect=lambda: events.append("super_stop"),
        ):
            client.stop()

        self.assertEqual(events, ["super_stop", "dismiss", "close"])
        self.assertIsNone(client._sock)


class TestForzaAuditFixes(unittest.TestCase):
    def _build_base(self, size):
        pkt = bytearray(size)
        struct.pack_into("<iI3f", pkt, 0, 1, 1000, 8000.0, 900.0, 6400.0)
        struct.pack_into("<4f", pkt, 68, 0.05, 0.05, 0.06, 0.06)
        struct.pack_into("<4f", pkt, 84, 0.0, 0.0, 0.5, 0.5)  # rear wheelspin
        struct.pack_into("<4f", pkt, 100, 120.0, 120.0, 180.0, 180.0)
        return pkt

    def test_fm7_311_and_fm2023_331_unshifted_offsets(self):
        for size in (311, 331):
            seen = []
            client = ForzaTelemetry(on_telemetry=lambda *a, **k: seen.append((a, k)))
            pkt = self._build_base(size)
            struct.pack_into("<f", pkt, 244, 50.0)  # 180 km/h
            struct.pack_into("<BB", pkt, 303, 255, 0)  # full throttle, no brake
            struct.pack_into("<Bb", pkt, 307, 4, -64)  # 4th gear, steer -64
            self.assertTrue(client.process_packet(bytes(pkt)))
            args, kwargs = seen[0]
            self.assertEqual(args[0], 6400)
            self.assertEqual(args[1], 4)
            self.assertAlmostEqual(args[2], 180.0, places=2)
            self.assertFalse(args[3])  # abs
            self.assertTrue(args[4])   # tc (throttle + rear spin)
            self.assertAlmostEqual(kwargs["steer_angle"], -64 / 127.0, places=3)

    def test_fh4_fh5_324_shifted_offsets(self):
        seen = []
        client = ForzaTelemetry(on_telemetry=lambda *a, **k: seen.append((a, k)))
        pkt = self._build_base(324)
        struct.pack_into("<f", pkt, 256, 40.0)  # 144 km/h
        struct.pack_into("<BB", pkt, 315, 220, 0)  # throttle, no brake
        struct.pack_into("<Bb", pkt, 319, 6, 63)   # 6th gear, steer +63
        self.assertTrue(client.process_packet(bytes(pkt)))
        args, kwargs = seen[0]
        self.assertEqual(args[1], 6)
        self.assertAlmostEqual(args[2], 144.0, places=2)
        self.assertTrue(args[4])
        self.assertAlmostEqual(kwargs["steer_angle"], 63 / 127.0, places=3)

    def test_forza_gear_mapping(self):
        cases = [(0, -1), (11, 0), (1, 1), (5, 5), (10, 10)]
        for raw_gear, expected in cases:
            seen = []
            client = ForzaTelemetry(on_telemetry=lambda *a, **k: seen.append(a[1]))
            pkt = self._build_base(331)
            struct.pack_into("<f", pkt, 244, 10.0)
            struct.pack_into("<Bb", pkt, 307, raw_gear, 0)
            client.process_packet(bytes(pkt))
            self.assertEqual(seen, [expected], f"raw_gear={raw_gear}")


class TestACCBroadcastAuditFixes(unittest.TestCase):
    def _realtime(self, focused):
        return (
            struct.pack("<BHHBBff", 2, 1, 1, 0, 0, 1.0, 2.0)
            + struct.pack("<i", focused)
        )

    def _car(self, car, gear_raw=5, kmh=180):
        return (
            struct.pack("<BHHB", 3, car, 0, gear_raw)
            + struct.pack("<fff", 0.0, 0.0, 0.0)
            + struct.pack("<BHHHHfHI", 1, kmh, 3, 1, 1, 0.5, 12, 0)
        )

    def test_focused_car_overrides_earlier_latched_car(self):
        frames = []
        client = ACCBroadcastTelemetry(on_telemetry=lambda *a, **k: frames.append((a[1], a[2])))
        # Car 5 arrives before realtime_update -> latches car 5
        client._handle_message(self._car(car=5, gear_raw=4, kmh=100))
        self.assertEqual(client._latched_car, 5)
        self.assertEqual(len(frames), 1)

        # Now realtime_update tells us focused car is 2
        client._handle_message(self._realtime(focused=2))
        # Car 5 must be ignored, and car 2 MUST be dispatched (not blackholed)
        client._handle_message(self._car(car=5, gear_raw=4, kmh=100))
        client._handle_message(self._car(car=2, gear_raw=6, kmh=220))
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[-1], (4, 220.0))
        self.assertEqual(client._latched_car, 2)

    def test_stream_timeout_resets_connection_state_for_reregister(self):
        client = ACCBroadcastTelemetry()
        client._connection_id = 7
        client._focused_car = 2
        client._latched_car = 2
        client.is_connected = True
        client._last_rx = time.monotonic() - 10.0
        client._last_register_at = time.monotonic() - 10.0

        registered = []
        client._register = lambda: registered.append(True)

        fake_sock = MagicMock()
        client._running = True
        loop_count = 0

        def fake_select(r, w, x, timeout):
            nonlocal loop_count
            loop_count += 1
            if loop_count >= 2:
                client._running = False
            return ([], [], [])

        with patch("socket.socket", return_value=fake_sock), \
             patch("select.select", side_effect=fake_select):
            client._worker()

        self.assertFalse(client.is_connected)
        self.assertIsNone(client._connection_id)
        self.assertIsNone(client._focused_car)
        self.assertIsNone(client._latched_car)
        # Initial register + re-register after timeout reset
        self.assertGreaterEqual(len(registered), 2)


class TestUdpNonTelemetryAndF1Fixes(unittest.TestCase):
    def _f1_header(self, packet_id, fmt=2023):
        return struct.pack(
            "<HBBBBBQfIIBB",
            fmt, 23, 1, 0, 1, packet_id, 123, 1.0, 1, 1, 0, 255
        ).ljust(29, b"\x00")

    def test_f1_status_updates_max_rpm_without_fake_abs_tc_and_returns_ignored(self):
        frames = []
        client = F1Telemetry(on_telemetry=lambda *a, **k: frames.append(a))

        status = bytearray(55)
        status[0] = 2  # TC assist Full
        status[1] = 1  # ABS assist On
        struct.pack_into("<H", status, 17, 14200)
        status_pkt = self._f1_header(7) + bytes(status) * 22
        res = client.process_packet(status_pkt)
        self.assertIs(res, PACKET_IGNORED)
        self.assertFalse(bool(res))
        self.assertEqual(client.max_rpm, 14200)

        # Other valid packet IDs (e.g. Packet 0 Motion) return PACKET_IGNORED
        self.assertIs(client.process_packet(self._f1_header(0) + bytes(100)), PACKET_IGNORED)
        # Junk returns False
        self.assertIs(client.process_packet(b"\x00" * 30), False)

        # Telemetry packet dispatches abs=False, tc=False
        telem = bytearray(60)
        struct.pack_into("<H", telem, 0, 280)
        struct.pack_into("<b", telem, 15, 7)
        struct.pack_into("<H", telem, 16, 12000)
        self.assertIs(client.process_packet(self._f1_header(6) + bytes(telem) * 22), True)
        self.assertEqual(len(frames), 1)
        self.assertFalse(frames[0][3])
        self.assertFalse(frames[0][4])

    def test_ams2_non_physics_returns_ignored_and_is_falsy(self):
        client = AMS2Telemetry()
        non_phys = bytearray(600)
        non_phys[10] = 3  # valid non-physics packet type
        res = client.process_packet(bytes(non_phys))
        self.assertIs(res, PACKET_IGNORED)
        self.assertFalse(bool(res))
        self.assertIs(client.process_packet(bytes(20)), False)

    def test_udp_worker_does_not_flap_on_ignored_packets_but_disconnects_on_junk(self):
        class DummyUdp(UdpTelemetryClient):
            UDP_IP = "127.0.0.1"
            MIN_PACKET_SIZE = 2

            def process_packet(self, data: bytes):
                if data == b"OK":
                    return True
                if data == b"IG":
                    return PACKET_IGNORED
                return False

        free = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
        free.close()

        client = DummyUdp()
        client.UDP_PORT = port
        client.start()
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # Wait for bind & connect with one valid frame
            deadline = time.time() + 3.0
            while not client.is_connected and time.time() < deadline:
                sender.sendto(b"OK", ("127.0.0.1", port))
                time.sleep(0.05)
            self.assertTrue(client.is_connected)

            # Burst of 20 PACKET_IGNORED datagrams must NOT disconnect
            for _ in range(20):
                sender.sendto(b"IG", ("127.0.0.1", port))
            time.sleep(0.15)
            self.assertTrue(client.is_connected)

            # Burst of 10 junk datagrams MUST disconnect (timeout_count > 6)
            for _ in range(10):
                sender.sendto(b"XX", ("127.0.0.1", port))
            deadline = time.time() + 2.0
            while client.is_connected and time.time() < deadline:
                time.sleep(0.05)
            self.assertFalse(client.is_connected)
        finally:
            sender.close()
            client.stop()


class TestManagerAndHapticsFixes(unittest.TestCase):
    def test_low_rev_truck_not_clamped_to_3000_rpm(self):
        dev = MagicMock()
        dev.connected = True
        dev.active_sen = 900
        mgr = TelemetryManager(dev)
        mgr.enabled = True
        mgr.active_telemetry_type = "scs_shm"
        scs = SCSTelemetry()
        scs.max_rpm = 2200
        mgr.active_client = scs

        # 2000 / 2200 = 90.9% -> should light most RevLEDs (whereas 2000/3000 = 66% would barely light 2)
        mgr._handle_telemetry(rpm=2000, gear=8, speed_kmh=80.0, abs_active=False, tc_active=False)
        revleds = dev.set_revleds.call_args[0][0]
        lit = sum(1 for c in revleds if c != (0, 0, 0))
        self.assertGreaterEqual(lit, 7)

        # HapticEngine must also honor 2200 max_rpm without clamping to 3000
        settings = VibrationSettings(rev_enabled=True, rev_threshold=90, rev_strength=8)
        haptics = HapticEngine(dev, settings=settings)
        haptics._running = True
        haptics.update_telemetry(rpm=2050, max_rpm=2200, abs_active=False, tc_active=False, speed_kmh=80.0)
        self.assertTrue(haptics._pulse_active)

    def test_manager_guards_non_finite_speed_in_speed_display_mode(self):
        dev = MagicMock()
        dev.connected = True
        dev.active_sen = 900
        mgr = TelemetryManager(dev)
        mgr.enabled = True
        mgr.display_mode = "speed"
        mgr._handle_telemetry(rpm=3000, gear=2, speed_kmh=float("nan"), abs_active=False, tc_active=False)
        dev.set_display_text.assert_called_with("000")
        mgr._handle_telemetry(rpm=3000, gear=2, speed_kmh=float("inf"), abs_active=False, tc_active=False)


class TestDynamicFFBAuditFixes(unittest.TestCase):
    def _engine(self):
        dev = MagicMock()
        dev.connected = True
        dev.output_inhibited = False
        settings = MagicMock(
            reverse_damper_enabled=False,
            speed_sensitive_enabled=True,
            speed_threshold_min=50,
            speed_threshold_max=100,
            damper_effect_strength=100,
            damper_effect_range=90,  # half_range = 45 deg
        )
        return DynamicFFBEngine(dev, settings=settings), dev

    def test_no_2x_jump_at_half_range_boundary(self):
        eng, dev = self._engine()
        # active_sen = 900 -> max_deg = 450. steer_angle = 45/450 = 0.10 -> actual_deg = 45.0 == half_range
        eng.update_telemetry(150.0, 3, 45.0 / 450.0, active_sen=900)
        at_boundary = dev.send_damper_friction.call_args[0][0]
        self.assertEqual(at_boundary, 50)

        # Just past half_range (45.3 deg): must taper DOWN from 50, never jump to ~99
        eng.update_telemetry(150.0, 3, 45.3 / 450.0, active_sen=900)
        past_boundary = dev.send_damper_friction.call_args[0][0]
        self.assertLessEqual(past_boundary, at_boundary)
        self.assertGreaterEqual(past_boundary, 48)

        # At 45 + 30 = 75 deg: tapers cleanly to 0
        eng.update_telemetry(150.0, 3, 75.0 / 450.0, active_sen=900)
        self.assertEqual(dev.send_damper_friction.call_args[0][0], 0)

    def test_failed_send_does_not_cache_damping(self):
        eng, dev = self._engine()
        dev.send_damper_friction.side_effect = OSError("USB transient error")
        eng.update_telemetry(150.0, 3, 0.0, active_sen=900)
        self.assertEqual(eng._last_applied_damping, -1)

        # Next frame succeeds and caches 100
        dev.send_damper_friction.side_effect = None
        eng.update_telemetry(150.0, 3, 0.0, active_sen=900)
        self.assertEqual(eng._last_applied_damping, 100)
        self.assertEqual(dev.send_damper_friction.call_count, 2)


class TestPulseAtomicInstallFix(unittest.TestCase):
    def test_atomic_extract_and_zip_cleanup_on_success_and_failure(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("sub/isiMotor_Pulse.dll", b"FAKE_DLL_BYTES")
        good_zip = buf.getvalue()

        bad_buf = io.BytesIO()
        with zipfile.ZipFile(bad_buf, "w") as zf:
            zf.writestr("readme.txt", b"no dll here")
        bad_zip = bad_buf.getvalue()

        with tempfile.TemporaryDirectory() as tmpdir:
            cache_path = Path(tmpdir) / "isiMotor_Pulse.dll"

            class FakeResp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

            # Failure case: no DLL in archive -> tmp_zip cleaned up, cache not created
            with patch.object(pulse_mod, "PULSE_DLL_CACHE", cache_path), \
                 patch("urllib.request.build_opener") as mock_opener, \
                 patch("urllib.request.urlopen", return_value=FakeResp(bad_zip)):
                mock_opener.return_value.open.side_effect = Redirected("https://example.com/tag/v1.0")
                with self.assertRaises(RuntimeError):
                    PulseTelemetry.ensure_plugin_dll()
                self.assertFalse(cache_path.exists())
                self.assertFalse(cache_path.with_suffix(".zip").exists())

            # Success case: atomic replace creates cache, tmp_zip and temp files removed
            with patch.object(pulse_mod, "PULSE_DLL_CACHE", cache_path), \
                 patch("urllib.request.build_opener") as mock_opener, \
                 patch("urllib.request.urlopen", return_value=FakeResp(good_zip)):
                mock_opener.return_value.open.side_effect = Redirected("https://example.com/tag/v1.0")
                res = PulseTelemetry.ensure_plugin_dll()
                self.assertEqual(res, cache_path)
                self.assertEqual(cache_path.read_bytes(), b"FAKE_DLL_BYTES")
                self.assertFalse(cache_path.with_suffix(".zip").exists())
                self.assertEqual(list(Path(tmpdir).iterdir()), [cache_path])


class TestRevLedDeduplication(unittest.TestCase):
    def test_set_revleds_skipped_when_colors_unchanged_and_resets_on_invalidate(self):
        from fanalinux.core.telemetry.manager import TelemetryManager

        dev = MagicMock()
        dev.connected = True
        dev.active_sen = 900
        mgr = TelemetryManager(dev)
        mgr.enabled = True
        mgr.auto_detect_rpm = False
        mgr.max_rpm = 6500
        mgr.haptic_engine = MagicMock()
        mgr.dynamic_ffb_engine = MagicMock()

        # First idle frame sends all-off once; repeated identical frames do not spam HID.
        mgr._handle_telemetry(rpm=1000, gear=1, speed_kmh=20.0, abs_active=False, tc_active=False)
        mgr._handle_telemetry(rpm=1050, gear=1, speed_kmh=21.0, abs_active=False, tc_active=False)
        self.assertEqual(dev.set_revleds.call_count, 1)

        # Higher RPM changes LED pattern -> sends once; identical frame -> skipped.
        mgr._handle_telemetry(rpm=5000, gear=2, speed_kmh=80.0, abs_active=False, tc_active=False)
        mgr._handle_telemetry(rpm=5000, gear=2, speed_kmh=80.0, abs_active=False, tc_active=False)
        self.assertEqual(dev.set_revleds.call_count, 2)

        # Cache invalidation forces re-send on next identical frame.
        mgr.invalidate_output_caches()
        mgr._handle_telemetry(rpm=5000, gear=2, speed_kmh=80.0, abs_active=False, tc_active=False)
        self.assertEqual(dev.set_revleds.call_count, 3)

    def test_custom_rev_range_and_no_car_name_hardcoding(self):
        from fanalinux.core.telemetry import manager as mgr_mod
        from fanalinux.core.telemetry.manager import TelemetryManager

        with tempfile.TemporaryDirectory() as tmp:
            cfg = str(Path(tmp) / "leds.json")
            with patch.object(mgr_mod, "LEDS_SETTINGS_PATH", cfg):
                dev = MagicMock()
                dev.connected = True
                dev.active_sen = 900
                mgr = TelemetryManager(dev)
                mgr.enabled = True
                mgr.haptic_engine = MagicMock()
                mgr.dynamic_ffb_engine = MagicMock()

                # Car name string matching must not seed 13500; stays at neutral baseline for auto-learn.
                mgr.set_car_name("rss_formula_hybrid_2024")
                self.assertEqual(mgr.max_rpm, 6500)
                self.assertEqual(mgr.peak_rpm_seen, 0)

                # Custom bottom/top range persists and controls LED activation & strobe.
                mgr.set_rev_range(20, 99)
                mgr.auto_detect_rpm = False
                mgr.max_rpm = 10000
                # Even if protocol reports a different max_rpm, manual redline wins.
                mgr.active_client.max_rpm = 15000
                mgr.active_client.default_max_rpm = 6500

                # 2500 / 10000 = 25% (>= 20% bottom) -> at least 1 LED lit (would be 0 under old 55%)
                mgr._handle_telemetry(rpm=2500, gear=1, speed_kmh=40.0, abs_active=False, tc_active=False)
                colors_25 = dev.set_revleds.call_args[0][0]
                self.assertTrue(any(c != (0, 0, 0) for c in colors_25))

                # 9700 / 10000 = 97% (< 99% top) -> solid rev bar, NOT blue strobe
                mgr._handle_telemetry(rpm=9700, gear=3, speed_kmh=180.0, abs_active=False, tc_active=False)
                colors_97 = dev.set_revleds.call_args[0][0]
                self.assertNotEqual(colors_97, [(0, 150, 255)] * 9)

                # Reload from disk preserves persisted range
                mgr2 = TelemetryManager(dev)
                self.assertEqual((mgr2.rev_start_pct, mgr2.rev_end_pct), (20, 99))

    def test_downshift_and_neutral_spikes_do_not_poison_max_rpm(self):
        from fanalinux.core.telemetry.manager import TelemetryManager

        dev = MagicMock()
        dev.connected = True
        dev.active_sen = 900
        mgr = TelemetryManager(dev)
        mgr.enabled = True
        mgr.auto_detect_rpm = True
        mgr.haptic_engine = MagicMock()
        mgr.dynamic_ffb_engine = MagicMock()

        # Normal pull in 3rd gear up to 11500
        mgr._handle_telemetry(rpm=11500, gear=3, speed_kmh=180.0, abs_active=False, tc_active=False)
        self.assertEqual(mgr.max_rpm, 11500)

        # Downshift money-shift spike in 2nd gear to 13500 must NOT poison max_rpm
        mgr._handle_telemetry(rpm=13500, gear=2, speed_kmh=175.0, abs_active=False, tc_active=False)
        self.assertEqual(mgr.max_rpm, 11500)

        # Neutral rev spike must NOT poison max_rpm
        mgr._handle_telemetry(rpm=14000, gear=0, speed_kmh=0.0, abs_active=False, tc_active=False)
        self.assertEqual(mgr.max_rpm, 11500)

    def test_ac_utf16_car_name_and_acd_limiter_lookup(self):
        from fanalinux.core.telemetry.ac import (
            _acd_key,
            decode_ac_handshake_car,
            lookup_ac_car_max_rpm,
        )

        # Full UTF-16LE car name (>25 chars, '%'-terminated as AC sends) must decode cleanly
        name = "rss_formula_rss_supreme_25"
        hs = (name + "%garbage").encode("utf-16-le").ljust(100, b"\x00") + b"\x00" * 100
        self.assertEqual(decode_ac_handshake_car(hs), name)

        # lookup_ac_car_max_rpm reads LIMITER= from packed data.acd and prefers unpacked data/engine.ini
        with tempfile.TemporaryDirectory() as tmp:
            car_dir = Path(tmp) / "steamapps" / "common" / "assettocorsa" / "content" / "cars" / name
            car_dir.mkdir(parents=True)
            key = _acd_key(name)
            payload = b"[ENGINE_DATA]\nLIMITER=9500\n"
            fname = b"engine.ini"
            acd_bytes = bytearray()
            acd_bytes += struct.pack("<i", len(fname)) + fname
            acd_bytes += struct.pack("<i", len(payload))
            for i, b in enumerate(payload):
                acd_bytes += struct.pack("<i", (b + key[i % len(key)]) & 0xFF)
            (car_dir / "data.acd").write_bytes(bytes(acd_bytes))
            self.assertEqual(lookup_ac_car_max_rpm(name, library_roots=[Path(tmp)]), 9500)

            # Unpacked data/engine.ini takes precedence over data.acd
            data_dir = car_dir / "data"
            data_dir.mkdir()
            (data_dir / "engine.ini").write_text("[ENGINE_DATA]\nLIMITER=9200\nMINIMUM=2800\n")
            self.assertEqual(lookup_ac_car_max_rpm(name, library_roots=[Path(tmp)]), 9200)

    def test_authoritative_max_rpm_not_inflated_by_overshoot_and_led9_reachable(self):
        from fanalinux.core.telemetry.manager import TelemetryManager

        dev = MagicMock()
        dev.connected = True
        dev.active_sen = 900
        mgr = TelemetryManager(dev)
        mgr.enabled = True
        mgr.auto_detect_rpm = True
        mgr.rev_start_pct = 55
        mgr.rev_end_pct = 98
        mgr.haptic_engine = MagicMock()
        mgr.dynamic_ffb_engine = MagicMock()
        mgr.active_client = MagicMock()
        mgr.active_client.max_rpm = 9500
        mgr.active_client.default_max_rpm = 6500

        # Transient rev-limiter overshoot to 9850 must not raise effective_max above 9500
        mgr._handle_telemetry(rpm=9850, gear=3, speed_kmh=200.0, abs_active=False, tc_active=False)
        # Just below 98% of 9500 (9250/9500 = 97.37%) must light all 9 solid LEDs (including LED 9 blue)
        mgr._handle_telemetry(rpm=9250, gear=3, speed_kmh=195.0, abs_active=False, tc_active=False)
        colors_9250 = dev.set_revleds.call_args[0][0]
        self.assertEqual(colors_9250[-1], (0, 0, 255))

        # At 98% of 9500 (9320/9500 = 98.1%) must still strobe (would fail if effective_max was 9850)
        mgr._limiter_strobe = False
        mgr._handle_telemetry(rpm=9320, gear=3, speed_kmh=198.0, abs_active=False, tc_active=False)
        colors_9320 = dev.set_revleds.call_args[0][0]
        self.assertEqual(colors_9320, [(0, 150, 255)] * 9)

    def test_lmu_executable_with_spaces_detected(self):
        from fanalinux.core.detector import BUILTIN_GAMES, match_game_process

        lmu = next(g for g in BUILTIN_GAMES if g["id"] == "lmu")
        exes = [e.lower() for e in lmu["executables"]]
        self.assertIn("le mans ultimate.exe", exes)
        # Matches both Proton argv[0] and 15-char Linux /proc/<pid>/comm
        self.assertTrue(any(
            match_game_process("", [r"Z:\mnt\games\SteamLibrary\steamapps\common\Le Mans Ultimate\Le Mans Ultimate.exe"], e)
            for e in exes
        ))
        self.assertTrue(any(
            match_game_process("le mans ultimat", [], e)
            for e in exes
        ))

    def test_ac_controls_lock_lookup_and_auto_sen_per_car(self):
        from fanalinux.core.telemetry.ac import lookup_ac_controls_lock
        from fanalinux.core.telemetry.manager import TelemetryManager

        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = (
                Path(tmp) / "steamapps" / "compatdata" / "244210" / "pfx" / "drive_c"
                / "users" / "steamuser" / "Documents" / "Assetto Corsa" / "cfg"
            )
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "controls.ini").write_text("[STEER]\nLOCK=900\n", encoding="utf-8")
            self.assertEqual(lookup_ac_controls_lock(library_roots=[Path(tmp)]), 900)

        # When device.sen_auto is True, TelemetryManager applies car steer_lock_deg and restores 0 on stop
        dev = MagicMock()
        dev.connected = True
        dev.sen_auto = True
        dev.active_sen = 900
        dev.set_sen.return_value = True
        mgr = TelemetryManager(dev)
        mgr.enabled = True
        mgr.haptic_engine = MagicMock()
        mgr.dynamic_ffb_engine = MagicMock()
        mgr.active_client = MagicMock()
        mgr.active_client.max_rpm = 9500
        mgr.active_client.default_max_rpm = 6500
        mgr.active_client.steer_lock_deg = 450

        mgr._handle_telemetry(rpm=5000, gear=2, speed_kmh=100.0, abs_active=False, tc_active=False)
        dev.set_sen.assert_called_once_with(450, preserve_auto=True)

        # Subsequent frame with same steer lock does not re-send
        mgr._handle_telemetry(rpm=5500, gear=2, speed_kmh=110.0, abs_active=False, tc_active=False)
        dev.set_sen.assert_called_once()

        # Dropping car_lock back to 0 restores hardware Auto (0)
        mgr.active_client.steer_lock_deg = 0
        mgr._handle_telemetry(rpm=5500, gear=2, speed_kmh=110.0, abs_active=False, tc_active=False)
        self.assertEqual(dev.set_sen.call_args_list[-1].args, (0,))
        self.assertEqual(dev.set_sen.call_args_list[-1].kwargs, {"preserve_auto": True})
        self.assertEqual(mgr._auto_sen_applied, 0)

        # Re-apply and verify invalidate_output_caches clears cache so reconnect re-applies
        mgr.active_client.steer_lock_deg = 450
        mgr._handle_telemetry(rpm=5000, gear=2, speed_kmh=100.0, abs_active=False, tc_active=False)
        self.assertEqual(mgr._auto_sen_applied, 450)
        mgr.invalidate_output_caches()
        self.assertEqual(mgr._auto_sen_applied, 0)
        calls_before = dev.set_sen.call_count
        mgr._handle_telemetry(rpm=5000, gear=2, speed_kmh=100.0, abs_active=False, tc_active=False)
        self.assertEqual(dev.set_sen.call_count, calls_before + 1)

        # Stopping telemetry stops clients first, then restores hardware Auto (0)
        mgr.stop()
        self.assertEqual(dev.set_sen.call_args_list[-1].args, (0,))
        self.assertEqual(dev.set_sen.call_args_list[-1].kwargs, {"preserve_auto": True})
        self.assertEqual(mgr._auto_sen_applied, 0)

        # When device.sen_auto is False (fixed SEN preset), TelemetryManager never overrides SEN
        dev2 = MagicMock()
        dev2.connected = True
        dev2.sen_auto = False
        dev2.active_sen = 900
        mgr2 = TelemetryManager(dev2)
        mgr2.enabled = True
        mgr2.haptic_engine = MagicMock()
        mgr2.dynamic_ffb_engine = MagicMock()
        mgr2.active_client = MagicMock()
        mgr2.active_client.max_rpm = 9500
        mgr2.active_client.default_max_rpm = 6500
        mgr2.active_client.steer_lock_deg = 450
        mgr2._handle_telemetry(rpm=5000, gear=2, speed_kmh=100.0, abs_active=False, tc_active=False)
        dev2.set_sen.assert_not_called()

    def test_revled_strobe_rate_limited(self):
        dev = MagicMock()
        dev.connected = True
        dev.active_sen = 900
        mgr = TelemetryManager(dev)
        mgr.enabled = True
        mgr.auto_detect_rpm = False
        mgr.max_rpm = 10000
        mgr.rev_start_pct = 55
        mgr.rev_end_pct = 96
        mgr.haptic_engine = MagicMock()
        mgr.dynamic_ffb_engine = MagicMock()

        # First frame at limiter flashes blue immediately
        mgr._handle_telemetry(rpm=9800, gear=3, speed_kmh=180.0, abs_active=False, tc_active=False)
        self.assertEqual(dev.set_revleds.call_args[0][0], [(0, 150, 255)] * 9)
        calls_after_first = dev.set_revleds.call_count

        # Immediate back-to-back frames within 80ms must NOT toggle or spam HID
        mgr._handle_telemetry(rpm=9800, gear=3, speed_kmh=180.0, abs_active=False, tc_active=False)
        mgr._handle_telemetry(rpm=9800, gear=3, speed_kmh=180.0, abs_active=False, tc_active=False)
        self.assertEqual(dev.set_revleds.call_count, calls_after_first)

        # Once 80ms elapses, strobe toggles to off
        mgr._last_strobe_at -= 0.09
        mgr._handle_telemetry(rpm=9800, gear=3, speed_kmh=180.0, abs_active=False, tc_active=False)
        self.assertEqual(dev.set_revleds.call_args[0][0], [(0, 0, 0)] * 9)

    def test_adaptive_rpm_never_drops_below_baseline_and_respects_authoritative_flag(self):
        dev = MagicMock()
        dev.connected = True
        dev.active_sen = 900
        mgr = TelemetryManager(dev)
        mgr.enabled = True
        mgr.auto_detect_rpm = True
        mgr.haptic_engine = MagicMock()
        mgr.dynamic_ffb_engine = MagicMock()

        # First pull at 4001 RPM must NOT collapse max_rpm from 6500 down to 4001
        mgr._handle_telemetry(rpm=4001, gear=1, speed_kmh=40.0, abs_active=False, tc_active=False)
        self.assertEqual(mgr.max_rpm, 6500)

        # F1 client seeds baseline from default_max_rpm (13500) when no CarStatus yet
        mgr.peak_rpm_seen = 0
        mgr.max_rpm = 6500
        mgr.active_client = F1Telemetry()
        mgr._handle_telemetry(rpm=5000, gear=1, speed_kmh=60.0, abs_active=False, tc_active=False)
        self.assertEqual(mgr.max_rpm, 13500)

        # Explicit has_authoritative_max=True holds even when max_rpm == default_max_rpm
        ac = AssettoCorsaTelemetry()
        ac.max_rpm = 6500
        ac.has_authoritative_max = True
        mgr.active_client = ac
        mgr.peak_rpm_seen = 0
        mgr.max_rpm = 6500
        mgr._handle_telemetry(rpm=6800, gear=2, speed_kmh=100.0, abs_active=False, tc_active=False)
        self.assertEqual(mgr.max_rpm, 6500)

    def test_scs_paused_exit_times_out_and_stops_zero_spam(self):
        frames = []
        client = SCSTelemetry(on_telemetry=lambda *a, **k: frames.append(a))
        buf = _make_scs_buf(sim_time=5000)
        # Active driving frame
        client.process_frame(buf)
        self.assertTrue(client.is_connected)
        self.assertEqual(len(frames), 1)

        # Enter pause menu -> dispatches zero frame
        struct.pack_into("<?", buf, 4, True)
        client.process_frame(buf)
        self.assertTrue(client.is_connected)
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[-1][:3], (0, 0, 0.0))

        # Game exits from pause menu: buffer stays paused and frozen > 4s
        client._last_time_change = time.time() - 5.0
        client.process_frame(buf)
        self.assertFalse(client.is_connected)
        self.assertEqual(len(frames), 2, "Timed-out paused buffer must stop pumping zero frames")

        # Resuming / unpausing recovers immediately
        struct.pack_into("<?", buf, 4, False)
        struct.pack_into("<Q", buf, 8, 5001)
        client.process_frame(buf)
        self.assertTrue(client.is_connected)
        self.assertEqual(len(frames), 3)

    def test_f1_2020_58byte_stride_and_2019_23byte_header(self):
        # F1 2020: 24-byte header, 22 cars, 58-byte CarTelemetryData entries (total 1307B)
        frames = []
        client = F1Telemetry(on_telemetry=lambda *a, **k: frames.append((a, k)))
        player_idx = 5
        hdr_2020 = bytearray(24)
        struct.pack_into("<H", hdr_2020, 0, 2020)
        hdr_2020[5] = 6  # PACKET_ID_CAR_TELEMETRY
        hdr_2020[22] = player_idx
        entries_2020 = bytearray(58 * 22)
        off = player_idx * 58
        struct.pack_into("<H", entries_2020, off, 295)
        struct.pack_into("<f", entries_2020, off + 6, -0.25)
        struct.pack_into("<b", entries_2020, off + 15, 7)
        struct.pack_into("<H", entries_2020, off + 16, 12100)
        pkt_2020 = bytes(hdr_2020) + bytes(entries_2020) + b"\x00" * 7
        self.assertEqual(len(pkt_2020), 1307)
        self.assertTrue(client.process_packet(pkt_2020))
        self.assertEqual(frames[-1][0][:3], (12100, 7, 295.0))
        self.assertAlmostEqual(frames[-1][1]["steer_angle"], -0.25, places=3)

        # F1 2019: 23-byte header, 20 cars, 66-byte CarTelemetryData entries (total 1347B)
        hdr_2019 = bytearray(23)
        struct.pack_into("<H", hdr_2019, 0, 2019)
        hdr_2019[5] = 6
        hdr_2019[22] = 3
        entries_2019 = bytearray(66 * 20)
        off19 = 3 * 66
        struct.pack_into("<H", entries_2019, off19, 260)
        struct.pack_into("<f", entries_2019, off19 + 6, 0.3)
        struct.pack_into("<b", entries_2019, off19 + 15, 6)
        struct.pack_into("<H", entries_2019, off19 + 16, 11400)
        pkt_2019 = bytes(hdr_2019) + bytes(entries_2019) + b"\x00" * 4
        self.assertEqual(len(pkt_2019), 1347)
        self.assertTrue(client.process_packet(pkt_2019))
        self.assertEqual(frames[-1][0][:3], (11400, 6, 260.0))

    def test_dynamic_ffb_reset_when_inhibited_invalidates_cache_to_none(self):
        dev = MagicMock()
        dev.connected = True
        dev.output_inhibited = False
        settings = MagicMock(
            reverse_damper_enabled=False,
            speed_sensitive_enabled=True,
            speed_threshold_min=50,
            speed_threshold_max=100,
            damper_effect_strength=80,
            damper_effect_range=90,
        )
        eng = DynamicFFBEngine(dev, settings=settings)
        eng.update_telemetry(150.0, 3, 0.0, active_sen=900)
        self.assertEqual(eng._last_applied_damping, 80)

        # Inhibit output and reset -> must not send and must invalidate cache to None
        dev.output_inhibited = True
        dev.send_damper_friction.reset_mock()
        eng.reset()
        dev.send_damper_friction.assert_not_called()
        self.assertIsNone(eng._last_applied_damping)

        # Un-inhibit and reset again -> sends 0 and caches 0
        dev.output_inhibited = False
        eng.reset()
        dev.send_damper_friction.assert_called_once_with(0)
        self.assertEqual(eng._last_applied_damping, 0)

    def test_haptics_honors_friction_limits(self):
        dev = MagicMock()
        dev.connected = True
        high_limit = VibrationSettings(
            understeer_enabled=True, understeer_strength=8, understeer_friction_limit=30.0,
            oversteer_enabled=True, oversteer_strength=8, oversteer_friction_limit=30.0,
            wheel_lock_enabled=False, wheel_spin_enabled=False,
        )
        eng = HapticEngine(dev, settings=high_limit)
        eng._running = True
        # Moderate 0.25 slip delta must NOT fire when friction limit is 30 deg (thresh 0.50)
        eng.update_telemetry(rpm=3000, max_rpm=8000, abs_active=False, tc_active=False,
                             speed_kmh=80.0, wheel_slip=(0.30, 0.30, 0.05, 0.05), steer_angle=0.5)
        self.assertFalse(eng._pulse_active)

        # Same 0.25 slip delta MUST fire when friction limit is lowered to 0 deg (thresh 0.08)
        eng.settings.understeer_friction_limit = 0.0
        eng.update_telemetry(rpm=3000, max_rpm=8000, abs_active=False, tc_active=False,
                             speed_kmh=80.0, wheel_slip=(0.30, 0.30, 0.05, 0.05), steer_angle=0.5)
        self.assertTrue(eng._pulse_active)

    def test_detector_prefers_active_pid_and_clears_on_disable_and_reconciles_default_preset(self):
        from fanalinux.core.detector import GameDetector

        det = GameDetector.__new__(GameDetector)
        det._enabled = True
        det.active_game = {"id": "assetto_corsa", "name": "Assetto Corsa"}
        det.active_pid = 200
        det.game_mappings = {"assetto_corsa": {"enabled": True, "preset": "GT3"}}
        det.custom_games = [{"id": "custom1", "preset": "Old", "default_preset": "Old", "executables": []}]
        det.fallback_preset = "Default"
        det.save_config = MagicMock()

        # Reconcile clears both preset and default_preset on custom_games
        det.reconcile_deleted_preset("Old")
        self.assertEqual(det.custom_games[0]["preset"], "Default")
        self.assertEqual(det.custom_games[0]["default_preset"], "Default")

        # scan_once prefers active_pid (200) even if PID 100 appears first in /proc
        fake_files = {
            "/proc/100/cmdline": b"Z:\\ac\\acs.exe\x00",
            "/proc/100/comm": "acs.exe\n",
            "/proc/200/cmdline": b"Z:\\ac\\acs.exe\x00",
            "/proc/200/comm": "acs.exe\n",
        }

        def fake_open(path, mode="r", *args, **kwargs):
            if path not in fake_files:
                raise FileNotFoundError(path)
            data = fake_files[path]
            return io.BytesIO(data) if "b" in mode else io.StringIO(data)

        with patch("os.listdir", return_value=["100", "200"]), \
             patch("builtins.open", side_effect=fake_open):
            match = det.scan_once()
        self.assertIsNotNone(match)
        self.assertEqual(match["pid"], 200)

        # Disabling detector clears active_game and active_pid cleanly
        det.enabled = False
        self.assertIsNone(det.active_game)
        self.assertIsNone(det.active_pid)

    def test_pulse_falls_back_to_visual_steering_wheel_range(self):
        from types import SimpleNamespace
        from fanalinux.core.telemetry.pulse import PulseTelemetry

        telem = SimpleNamespace(
            vehicle_name="Team Qatar by Iron Lynx 2026 #62:LM",
            engine_max_rpm=7800,
            engine_rpm=4093,
            gear=1,
            forward_speed_kmh=57.9,
            physical_steering_wheel_range=0.0,
            visual_steering_wheel_range=719.0,
            ecu=None,
        )
        self.assertEqual(PulseTelemetry._resolve_wheel_range(telem), 719)
        telem.physical_steering_wheel_range = 540.0
        self.assertEqual(PulseTelemetry._resolve_wheel_range(telem), 540)
        telem.physical_steering_wheel_range = 0.0
        telem.visual_steering_wheel_range = 0.0
        self.assertEqual(PulseTelemetry._resolve_wheel_range(telem), 0)


if __name__ == "__main__":
    unittest.main()
