"""Unit tests for GameFocusMonitor and FanatecBase.set_ffb_muted() safety mute."""

import io
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from fanalinux.core.device import FanatecBase
from fanalinux.core.focus_monitor import (
    GameFocusMonitor,
    parse_active_window_id,
    parse_client_list,
    parse_wm_pid,
)
from fanalinux.core.protocol import TUNING_REGISTERS
from fanalinux.core.tuning import TuningProfile


class TestFocusMonitorParsers(unittest.TestCase):
    def test_xprop_parsers(self):
        self.assertEqual(
            parse_active_window_id("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x5000003\n"),
            0x5000003,
        )
        self.assertEqual(
            parse_active_window_id("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x200003"),
            0x200003,
        )
        self.assertIsNone(parse_active_window_id("_NET_ACTIVE_WINDOW:  not found."))
        self.assertEqual(
            parse_client_list("_NET_CLIENT_LIST(WINDOW): window id # 0x3800041, 0x5000003, 0x4000004"),
            [0x3800041, 0x5000003, 0x4000004],
        )
        self.assertEqual(parse_wm_pid("_NET_WM_PID(CARDINAL) = 30033"), 30033)
        self.assertIsNone(parse_wm_pid("_NET_WM_PID:  not found."))

    def test_xprop_spy_mutes_on_wayland_proxy_and_unmutes_on_game_focus(self):
        events = []
        mon = GameFocusMonitor(on_focus_changed=events.append)
        mon._xprop = "/usr/bin/xprop"
        mon._target_pid = 30033

        fake_proc = MagicMock()
        fake_proc.stdout = io.StringIO(
            "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x5000003\n"
            "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x200003\n"
            "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x200003\n"
            "_NET_ACTIVE_WINDOW(WINDOW): window id # 0x5000003\n"
        )
        pid_map = {0x5000003: 30033, 0x200003: None}

        with (
            patch("fanalinux.core.focus_monitor.subprocess.Popen", return_value=fake_proc),
            patch.object(mon, "_query_window_pid", side_effect=lambda wid: pid_map.get(wid)),
            patch.object(mon, "_find_game_windows", return_value={0x5000003}),
        ):
            self.assertTrue(mon._run_xprop_spy(30033))

        self.assertEqual(events, [True, False, True])

    def test_xprop_spy_does_not_false_mute_when_game_has_no_x11_window(self):
        events = []
        mon = GameFocusMonitor(on_focus_changed=events.append)
        mon._xprop = "/usr/bin/xprop"
        mon._target_pid = 99999

        fake_proc = MagicMock()
        fake_proc.stdout = io.StringIO("_NET_ACTIVE_WINDOW(WINDOW): window id # 0x200003\n")

        with (
            patch("fanalinux.core.focus_monitor.subprocess.Popen", return_value=fake_proc),
            patch.object(mon, "_query_window_pid", return_value=None),
            patch.object(mon, "_find_game_windows", return_value=set()),
        ):
            mon._run_xprop_spy(99999)

        self.assertEqual(events, [])


class TestDeviceFfbMute(unittest.TestCase):
    def _make_connected_base(self):
        dev = FanatecBase()
        dev.connected = True
        dev._fd = 99
        bufs = []
        dev.write_report = lambda data: bufs.append(list(data)) or len(data)
        return dev, bufs

    def test_mute_writes_ff_zero_preserves_auto_sen_and_blocks_forces(self):
        dev, bufs = self._make_connected_base()
        with patch("fanalinux.core.device.glob.glob", return_value=[]):
            dev.apply_tuning_profile(TuningProfile(slot=1, sen=0, ff=85))
            dev.set_sen(720, preserve_auto=True)
            bufs.clear()

            # Mute FFB -> must write FF=0 while preserving SEN=720 and zeroing forces
            self.assertTrue(dev.set_ffb_muted(True))
            self.assertTrue(dev.ffb_muted)
            tuning_writes = [b for b in bufs if len(b) == 64 and b[:3] == [0xFF, 0x03, 0x00]]
            self.assertEqual(len(tuning_writes), 1)
            self.assertEqual(tuning_writes[0][TUNING_REGISTERS["FF"] + 1], 0)
            self.assertEqual(tuning_writes[0][TUNING_REGISTERS["SEN"] + 1], ((720 // 10) - 127) & 0xFF)

            # Non-zero motor commands are blocked while muted
            bufs.clear()
            dev.send_constant_force(10000)
            dev.send_centering_spring(50)
            dev.send_damper_friction(40)
            dev.send_handle_vibration(200, 200)
            self.assertEqual(bufs, [])

            # Unmute smoothly ramps back to FF=85
            self.assertTrue(dev.set_ffb_muted(False, ramp_steps=3, ramp_step_s=0.01))
            time.sleep(0.15)
            self.assertFalse(dev.ffb_muted)
            ff_seq = [
                b[TUNING_REGISTERS["FF"] + 1]
                for b in bufs
                if len(b) == 64 and b[:3] == [0xFF, 0x03, 0x00]
            ]
            self.assertEqual(ff_seq, [28, 57, 85])

    def test_unmute_respects_emergency_stop(self):
        dev, bufs = self._make_connected_base()
        with patch("fanalinux.core.device.glob.glob", return_value=[]):
            dev.apply_tuning_profile(TuningProfile(slot=1, sen=900, ff=100))
            dev.set_ffb_muted(True)
            dev.emergency_stop()
            bufs.clear()
            self.assertFalse(dev.set_ffb_muted(False, ramp_steps=1, ramp_step_s=0))
            self.assertTrue(dev.output_inhibited)
            self.assertEqual(bufs, [])


if __name__ == "__main__":
    unittest.main()
