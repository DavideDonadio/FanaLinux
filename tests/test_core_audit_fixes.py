"""Focused regression tests for core hardware & services audit fixes."""

import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


class TestDriverSetupFixes(unittest.TestCase):
    def test_root_command_never_runs_git_and_chains_dkms_removals_with_semicolon(self):
        from fanalinux.core import driver_setup

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = os.path.join(tmp, "repo")
            log_path = os.path.join(tmp, "driver-install.log")
            os.makedirs(repo_dir)
            # Create a real tiny git repo so `git archive`, `status`, `rev-parse`, `describe` run cleanly.
            subprocess.run(["git", "init", repo_dir], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", repo_dir, "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", repo_dir, "remote", "add", "origin", driver_setup.REPO_URL], check=True)
            with open(os.path.join(repo_dir, "install.sh"), "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            subprocess.run(["git", "-C", repo_dir, "add", "install.sh"], check=True)
            subprocess.run(["git", "-C", repo_dir, "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "tag", "0.3.0"], check=True)

            captured_git = []
            captured_pkexec = []
            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if cmd[0] == "git" and len(cmd) > 3 and cmd[3] in ("fetch", "reset"):
                    captured_git.append(cmd)
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if cmd[0] == "pkexec":
                    captured_pkexec.append(cmd)
                    return SimpleNamespace(returncode=0, stdout="ok", stderr="")
                return real_run(cmd, *args, **kwargs)

            with patch.object(driver_setup, "CACHE_DIR", repo_dir), \
                    patch.object(driver_setup, "LOG_PATH", log_path), \
                    patch.object(driver_setup, "_dkms_versions", side_effect=[["0.2.1", "0.2.2"], ["0.2.2"]]), \
                    patch("shutil.which", return_value="/usr/bin/fake"), \
                    patch("subprocess.run", side_effect=fake_run):
                ok, _ = driver_setup.run_install(update=False)

            self.assertTrue(ok)
            self.assertEqual(len(captured_pkexec), 1)
            fetch_cmds = [c for c in captured_git if "fetch" in c]
            self.assertEqual(len(fetch_cmds), 1)
            self.assertNotIn("--depth", fetch_cmds[0])
            root_cmd = captured_pkexec[0][-1]
            # Root must never run git or copy .git
            self.assertNotIn("git ", root_cmd)
            self.assertNotIn("cp -a", root_cmd)
            self.assertIn("sha256sum -c -", root_cmd)
            self.assertIn("tar -xf", root_cmd)
            # Multi-version dkms removals must be independent (|| true per version, chained with ;)
            self.assertIn("(dkms remove -m hid-fanatec -v 0.2.1 --all || true); (dkms remove -m hid-fanatec -v 0.2.2 --all || true)", root_cmd)
            # Rollback only targets previously installed versions, not broken/uninstalled entries
            self.assertIn("dkms install -m hid-fanatec -v 0.2.2", root_cmd)
            self.assertNotIn("dkms install -m hid-fanatec -v 0.2.1", root_cmd)
            # Staged install.sh must have version pinned from tree_version (no .git in stage)
            self.assertIn("version=0.3.0", root_cmd)
            self.assertIn('chmod 755 "$STAGE"', root_cmd)
            self.assertIn("grep -q ': installed'", root_cmd)

    def test_dkms_versions_handles_built_and_original_modules_states(self):
        from fanalinux.core import driver_setup

        sample = (
            "hid-fanatec/0.2.3-18-g6e58466, 7.3.6-300.fc45.x86_64, x86_64: built\n"
            "hid-fanatec/0.3.0, 7.3.6-300.fc45.x86_64, x86_64: installed (Original modules exist)\n"
        )
        fake = SimpleNamespace(returncode=0, stdout=sample, stderr="")
        with patch("subprocess.run", return_value=fake):
            self.assertEqual(driver_setup._dkms_versions(installed_only=True), ["0.3.0"])
            self.assertEqual(
                driver_setup._dkms_versions(installed_only=False),
                ["0.2.3-18-g6e58466", "0.3.0"],
            )

    def test_dirty_cache_tree_is_refused(self):
        from fanalinux.core import driver_setup

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = os.path.join(tmp, "repo")
            log_path = os.path.join(tmp, "driver-install.log")
            os.makedirs(repo_dir)
            subprocess.run(["git", "init", repo_dir], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", repo_dir, "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", repo_dir, "remote", "add", "origin", driver_setup.REPO_URL], check=True)
            with open(os.path.join(repo_dir, "install.sh"), "w") as f:
                f.write("#!/bin/sh\nexit 0\n")
            subprocess.run(["git", "-C", repo_dir, "add", "install.sh"], check=True)
            subprocess.run(["git", "-C", repo_dir, "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "tag", "0.3.0"], check=True)
            # Dirty the tree
            with open(os.path.join(repo_dir, "install.sh"), "a") as f:
                f.write("echo tampered\n")

            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if cmd[0] == "git" and len(cmd) > 3 and cmd[3] in ("fetch", "reset"):
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if cmd[0] == "pkexec":
                    self.fail("pkexec must not be invoked on a dirty tree")
                return real_run(cmd, *args, **kwargs)

            with patch.object(driver_setup, "CACHE_DIR", repo_dir), \
                    patch.object(driver_setup, "LOG_PATH", log_path), \
                    patch.object(driver_setup, "_dkms_versions", return_value=[]), \
                    patch("shutil.which", return_value="/usr/bin/fake"), \
                    patch("subprocess.run", side_effect=fake_run):
                ok, msg = driver_setup.run_install(update=False)

            self.assertFalse(ok)
            self.assertIn("dirty", msg.lower())

    def test_failed_reinstall_with_rollback_never_reports_success(self):
        from fanalinux.core import driver_setup

        with tempfile.TemporaryDirectory() as tmp:
            repo_dir = os.path.join(tmp, "repo")
            log_path = os.path.join(tmp, "driver-install.log")
            os.makedirs(repo_dir)
            subprocess.run(["git", "init", repo_dir], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", repo_dir, "config", "user.name", "Test"], check=True)
            subprocess.run(["git", "-C", repo_dir, "remote", "add", "origin", driver_setup.REPO_URL], check=True)
            with open(os.path.join(repo_dir, "install.sh"), "w") as f:
                f.write("#!/bin/sh\nexit 1\n")
            subprocess.run(["git", "-C", repo_dir, "add", "install.sh"], check=True)
            subprocess.run(["git", "-C", repo_dir, "commit", "-m", "init"], check=True, capture_output=True)
            subprocess.run(["git", "-C", repo_dir, "tag", "0.3.0"], check=True)

            captured_pkexec = []
            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if cmd[0] == "git" and len(cmd) > 3 and cmd[3] in ("fetch", "reset"):
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
                if cmd[0] == "pkexec":
                    captured_pkexec.append(cmd)
                    return SimpleNamespace(returncode=1, stdout="build err\nFANALINUX_ROLLBACK\n", stderr="")
                return real_run(cmd, *args, **kwargs)

            # Reinstall of 0.3.0 fails and rolls back to 0.3.0 (newest of 0.2.9, 0.3.0).
            # Even though 0.3.0 is back in DKMS after rollback, run_install must return False.
            with patch.object(driver_setup, "CACHE_DIR", repo_dir), \
                    patch.object(driver_setup, "LOG_PATH", log_path), \
                    patch.object(
                        driver_setup,
                        "_dkms_versions",
                        side_effect=[["0.2.8-broken", "0.2.9", "0.3.0"], ["0.2.9", "0.3.0"], ["0.3.0"]],
                    ), \
                    patch("shutil.which", return_value="/usr/bin/fake"), \
                    patch("subprocess.run", side_effect=fake_run):
                ok, msg = driver_setup.run_install(update=False)

            self.assertFalse(ok)
            self.assertIn("Previous driver 0.3.0 was restored.", msg)
            root_cmd = captured_pkexec[0][-1]
            # Rollback tries newest installed version first and excludes broken/uninstalled
            self.assertIn("dkms install -m hid-fanatec -v 0.3.0 || dkms install -m hid-fanatec -v 0.2.9", root_cmd)
            self.assertNotIn("dkms install -m hid-fanatec -v 0.2.8-broken", root_cmd)

    def test_installed_version_picks_highest_semver(self):
        from fanalinux.core import driver_setup

        driver_setup.invalidate_installed_version()
        with patch.object(driver_setup, "_dkms_versions", return_value=["0.2.9", "0.2.10", "0.2.3"]):
            self.assertEqual(driver_setup.installed_version(), "0.2.10")
        driver_setup.invalidate_installed_version()


class TestEvdevListenerFixes(unittest.TestCase):
    def test_eviocgname_matches_buffer_size(self):
        from fanalinux.core.evdev_listener import _eviocgname
        self.assertEqual(_eviocgname(256), 0x81004506)
        self.assertEqual(_eviocgname(512), 0x82004506)

    def test_find_device_node_skips_usb_pedals_by_id_and_pid(self):
        from fanalinux.core import evdev_listener
        from fanalinux.core.evdev_listener import EvdevListener

        listener = EvdevListener()

        # 1) by-id path skips pedals and picks wheelbase
        def fake_glob_by_id(pat):
            if pat == "/dev/input/by-id/*Fanatec*-event-joystick":
                return [
                    "/dev/input/by-id/usb-Fanatec_ClubSport_Pedals_V3-event-joystick",
                    "/dev/input/by-id/usb-Fanatec_CSL_DD-event-joystick",
                ]
            return []

        with patch.object(evdev_listener.glob, "glob", side_effect=fake_glob_by_id), \
                patch.object(evdev_listener.os, "open", side_effect=OSError("no device")):
            self.assertEqual(
                listener.find_device_node(),
                "/dev/input/by-id/usb-Fanatec_CSL_DD-event-joystick",
            )

        # 2) /dev/input/event* fallback skips pedal PID (0x183B) even without "PEDAL" in name
        def fake_glob_events(pat):
            if pat == "/dev/input/event*":
                return ["/dev/input/event1", "/dev/input/event2"]
            return []

        fds = {"/dev/input/event1": 101, "/dev/input/event2": 102}

        def fake_ioctl(fd, req, buf):
            if req == evdev_listener._eviocgname(len(buf)):
                label = b"FANATEC Device\x00"
                buf[:len(label)] = label
            elif req == evdev_listener._EVIOCGID:
                pid = 0x183B if fd == 101 else 0x0020
                buf[:8] = struct.pack("HHHH", 0x0003, 0x0EB7, pid, 1)
            return 0

        with patch.object(evdev_listener.glob, "glob", side_effect=fake_glob_events), \
                patch.object(evdev_listener.os, "open", side_effect=lambda p, *_: fds[p]), \
                patch.object(evdev_listener.os, "close"), \
                patch.object(evdev_listener.fcntl, "ioctl", side_effect=fake_ioctl):
            self.assertEqual(listener.find_device_node(), "/dev/input/event2")

    def test_worker_ignores_blocking_io_isolates_callback_and_clears_node_on_disconnect(self):
        from fanalinux.core import evdev_listener
        from fanalinux.core.evdev_listener import EVENT_FORMAT, EV_KEY, EvdevListener

        seen = []

        def flaky_button(btn, pressed):
            seen.append((btn, pressed))
            if len(seen) == 1:
                raise RuntimeError("boom in user callback")

        listener = EvdevListener(on_button=flaky_button)
        listener._fd = 77
        listener.device_node = "/dev/input/event9"
        listener._running = True

        pkt1 = struct.pack(EVENT_FORMAT, 0, 0, EV_KEY, 288, 1)
        pkt2 = struct.pack(EVENT_FORMAT, 0, 0, EV_KEY, 288, 0)
        reads = [BlockingIOError(), pkt1, pkt2, OSError("ENODEV")]

        def fake_read(_fd, _n):
            item = reads.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with patch.object(evdev_listener.select, "select", return_value=([77], [], [])), \
                patch.object(evdev_listener.os, "read", side_effect=fake_read), \
                patch.object(evdev_listener.os, "close") as mock_close:
            listener._worker()

        # Both events were processed despite BlockingIOError and callback exception
        self.assertEqual(seen, [(1, True), (1, False)])
        self.assertFalse(listener._running)
        self.assertIsNone(listener.device_node)
        self.assertIsNone(listener._fd)
        mock_close.assert_called_once_with(77)

        # Calling stop() afterwards must not double-close
        with patch.object(evdev_listener.os, "close") as mock_close2:
            listener.stop()
        mock_close2.assert_not_called()

    def test_start_closes_fd_on_post_open_failure_and_stops_previous(self):
        from fanalinux.core import evdev_listener
        from fanalinux.core.evdev_listener import EvdevListener

        listener = EvdevListener()
        listener.find_device_node = lambda: "/dev/input/event5"

        with patch.object(evdev_listener.os, "open", return_value=55), \
                patch.object(evdev_listener.os, "close") as mock_close, \
                patch.object(evdev_listener.threading, "Thread", side_effect=RuntimeError("thread fail")):
            self.assertFalse(listener.start())

        mock_close.assert_called_once_with(55)
        self.assertIsNone(listener._fd)
        self.assertIsNone(listener.device_node)
        self.assertFalse(listener._running)

        # If already holding an fd, start() calls stop() first
        listener._fd = 66
        listener._running = True
        listener.find_device_node = lambda: None
        with patch.object(evdev_listener.os, "close") as mock_close_prev:
            self.assertFalse(listener.start())
        mock_close_prev.assert_called_once_with(66)
        self.assertIsNone(listener._fd)

    def test_ev_key_autorepeat_is_ignored(self):
        from fanalinux.core.evdev_listener import EV_KEY, EvdevListener

        events = []
        listener = EvdevListener(on_button=lambda btn, pressed: events.append((btn, pressed)))
        listener._process_event(EV_KEY, 288, 1)
        listener._process_event(EV_KEY, 288, 2)  # autorepeat -> ignored
        listener._process_event(EV_KEY, 288, 0)
        self.assertEqual(events, [(1, True), (1, False)])


class TestDeviceFixes(unittest.TestCase):
    def test_check_connection_handles_select_type_error_and_closed_fd(self):
        from fanalinux.core import device as dev_mod
        from fanalinux.core.device import FanatecBase

        dev = FanatecBase()
        dev._fd = 12
        dev.connected = True
        dev.hidraw_path = "/dev/hidraw0"

        with patch.object(dev_mod.os.path, "exists", return_value=True), \
                patch.object(dev_mod, "select", side_effect=TypeError("bad fd")), \
                patch.object(dev_mod.os, "close") as mock_close:
            self.assertFalse(dev.check_connection())
        self.assertFalse(dev.connected)
        self.assertIsNone(dev._fd)
        mock_close.assert_called_once_with(12)

    def test_connect_closes_previous_fd_and_cleans_up_on_init_exception(self):
        from fanalinux.core import device as dev_mod
        from fanalinux.core.device import FanatecBase

        dev = FanatecBase()
        dev._fd = 10  # stale fd
        dev.find_hidraw_path = lambda: ("/dev/hidraw3", 0x0020)
        dev.detect_rim = lambda: (_ for _ in ()).throw(RuntimeError("detect failed"))

        closed = []
        with patch.object(dev_mod.os, "open", return_value=20), \
                patch.object(dev_mod.os, "close", side_effect=lambda fd: closed.append(fd)):
            self.assertFalse(dev.connect())

        self.assertEqual(closed, [10, 20])
        self.assertIsNone(dev._fd)
        self.assertFalse(dev.connected)

    def test_led_methods_snapshot_rim_without_race(self):
        from fanalinux.core.device import FanatecBase, FanatecRim

        class RacingBase(FanatecBase):
            def __init__(self):
                super().__init__()
                self._rim_reads = 0

            @property
            def rim(self):
                self._rim_reads += 1
                # First read sees a rim; a second unsnapshotted read would see None.
                return FanatecRim() if self._rim_reads == 1 else None

            @rim.setter
            def rim(self, value):
                pass

        dev = RacingBase()
        dev.write_report = MagicMock(return_value=64)
        dev.set_revleds([(255, 0, 0)] * 9)
        dev._rim_reads = 0
        dev.set_flagleds([(0, 255, 0)] * 6)
        self.assertEqual(dev.write_report.call_count, 2)

    def test_sysfs_scans_continue_past_failing_entries(self):
        from fanalinux.core import device as dev_mod
        from fanalinux.core.device import _read_sysfs_rim_id, read_rim_fw

        with tempfile.TemporaryDirectory() as tmp:
            bad = os.path.join(tmp, "0003:0EB7:183B.0001")
            good = os.path.join(tmp, "0003:0EB7:0020.0002")
            os.makedirs(bad)
            os.makedirs(good)
            Path(bad, "rim_id").write_text("not_an_int\n")
            Path(good, "rim_id").write_text("10\n")
            Path(bad, "fw_version_rim").write_text("")
            Path(good, "fw_version_rim").write_text("47\n")

            with patch.object(dev_mod.glob, "glob", return_value=[bad, good]):
                self.assertEqual(_read_sysfs_rim_id(), 10)
                self.assertEqual(read_rim_fw(), "47")


class TestPedalsBlockingIOFix(unittest.TestCase):
    def test_session_continues_on_blocking_io_error(self):
        from evdev import AbsInfo, InputEvent, ecodes
        from fanalinux.core import pedals

        mapper = pedals.PedalMapper(100)
        device = MagicMock()
        device.capabilities.side_effect = lambda absinfo=True: {
            ecodes.EV_ABS: [ecodes.ABS_Y],
            ecodes.EV_KEY: [],
        }
        device.absinfo.return_value = AbsInfo(0, 0, 100, 0, 0, 0)
        device.active_keys.return_value = []

        calls = 0

        def poll(*_):
            nonlocal calls
            calls += 1
            if calls >= 2:
                mapper._stop.set()
            return [device], [], []

        device.read.side_effect = [
            BlockingIOError(),
            [InputEvent(0, 0, ecodes.EV_ABS, ecodes.ABS_Y, 50)],
        ]

        virtual = MagicMock()
        virtual.__enter__.return_value = virtual
        with patch.object(pedals.UInput, "from_device", return_value=virtual), \
                patch.object(pedals.select, "select", side_effect=poll):
            mapper._session(device)

        # Did not raise or tear down early; processed second read
        self.assertEqual(mapper.output, 0.5)
        self.assertEqual(calls, 2)


class TestPresetsFixes(unittest.TestCase):
    def test_path_traversal_blocked_on_load_and_delete(self):
        from fanalinux.core import presets

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            presets_dir = root / "presets"
            presets_dir.mkdir()
            outside = root / "secret.json"
            outside.write_text(json.dumps({"name": "secret", "ff": 42}))

            with patch.object(presets, "PRESETS_DIR", presets_dir), \
                    patch.object(presets, "OLD_PRESETS_DIR", root / "old"):
                self.assertIsNone(presets.load_preset("../secret"))
                self.assertFalse(presets.delete_preset("../secret"))
                self.assertTrue(outside.exists())

    def test_factory_preset_deletion_persists_while_default_recreated(self):
        from fanalinux.core import presets

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            presets_dir = root / "presets"
            with patch.object(presets, "PRESETS_DIR", presets_dir), \
                    patch.object(presets, "OLD_PRESETS_DIR", root / "old"):
                initial = presets.list_presets()
                self.assertIn("Drift", initial)
                self.assertIn("Default", initial)

                self.assertTrue(presets.delete_preset("Drift"))
                after_delete = presets.list_presets()
                self.assertNotIn("Drift", after_delete)

                # Removing Default.json manually is still restored on init
                (presets_dir / "Default.json").unlink()
                after_default_removed = presets.list_presets()
                self.assertIn("Default", after_default_removed)
                self.assertNotIn("Drift", after_default_removed)


class TestTuningOverflowFix(unittest.TestCase):
    def test_from_dict_handles_overflow_error(self):
        from fanalinux.core.tuning import TuningProfile

        prof = TuningProfile.from_dict({"ff": float("inf"), "sen": "1e400", "ndp": 35})
        self.assertEqual(prof.ff, 100)   # default
        self.assertEqual(prof.sen, 0)    # default
        self.assertEqual(prof.ndp, 35)


class TestUpdatesPrereleaseFix(unittest.TestCase):
    def test_prerelease_ordering(self):
        from fanalinux.core.updates import is_newer

        self.assertTrue(is_newer("1.0.0-rc1", "1.0.0"))
        self.assertFalse(is_newer("1.0.0", "1.0.0-rc1"))
        self.assertTrue(is_newer("1.0.0-alpha", "1.0.0-beta"))
        self.assertTrue(is_newer("1.0.0-rc2", "1.0.0-rc10"))
        self.assertFalse(is_newer("1.0.0-rc1", "1.0.0-rc1"))


class TestDetectorMigrationSaveFix(unittest.TestCase):
    def test_pre_v3_config_triggers_migration_save(self):
        from fanalinux.core import detector

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "game_profiles.json"
            # Pre-populate all builtin mappings so ONLY config_version < 3 triggers migration save
            mappings = {
                g["id"]: {
                    "enabled": True,
                    "preset": g.get("default_preset", "Default"),
                    "auto_telemetry": g.get("has_telemetry", False),
                }
                for g in detector.BUILTIN_GAMES
            }
            cfg.write_text(json.dumps({
                "config_version": 2,
                "enabled": True,
                "poll_interval": 1.5,
                "fallback_preset": "Default",
                "game_mappings": mappings,
                "custom_games": [],
            }))

            with patch.object(detector, "CONFIG_PATH", cfg), \
                    patch.object(detector, "OLD_CONFIG_PATH", Path(tmp) / "old.json"):
                det = detector.GameDetector()
                self.assertEqual(det.config_version, 3)

            saved = json.loads(cfg.read_text())
            self.assertEqual(saved["config_version"], 3)


class TestCenterCalibrationReport(unittest.TestCase):
    def test_calibrate_center_prefers_sysfs_center_node(self):
        from fanalinux.core.device import FanatecBase

        with tempfile.TemporaryDirectory() as tmp:
            center_file = Path(tmp) / "CENTER"
            center_file.write_text("")
            dev = FanatecBase()
            dev.write_report = MagicMock(return_value=64)
            with patch("glob.glob", return_value=[str(center_file)]):
                ok = dev.calibrate_center()
            self.assertTrue(ok)
            self.assertEqual(center_file.read_text(), "1\n")
            dev.write_report.assert_not_called()

    def test_calibrate_center_falls_back_to_pkexec_on_permission_error(self):
        from fanalinux.core.device import FanatecBase

        dev = FanatecBase()
        dev.write_report = MagicMock(return_value=64)
        fake_res = SimpleNamespace(returncode=0, stdout="", stderr="")
        with patch("glob.glob", return_value=["/sys/class/ftec_tuning/0003:0EB7:0020.000B/CENTER"]), \
                patch("builtins.open", side_effect=PermissionError("denied")), \
                patch("shutil.which", return_value="/usr/bin/pkexec"), \
                patch("subprocess.run", return_value=fake_res) as mock_run:
            ok = dev.calibrate_center()
        self.assertTrue(ok)
        self.assertEqual(mock_run.call_args[0][0][0], "pkexec")
        dev.write_report.assert_not_called()

    def test_calibrate_center_falls_back_to_64_byte_hidraw_report_without_sysfs(self):
        from fanalinux.core.device import FanatecBase

        dev = FanatecBase()
        dev.write_report = MagicMock(return_value=64)
        with patch("glob.glob", return_value=[]):
            ok = dev.calibrate_center()
        self.assertTrue(ok)
        dev.write_report.assert_called_once()
        payload = dev.write_report.call_args[0][0]
        self.assertEqual(len(payload), 64)
        self.assertEqual(payload[:3], [0x01, 0xF9, 0x05])
        self.assertEqual(payload[3:], [0x00] * 61)

    def test_refresh_rim_syncs_active_sen_from_sysfs(self):
        from fanalinux.core import device as dev_mod
        from fanalinux.core.device import FanatecBase

        with tempfile.TemporaryDirectory() as tmp:
            sen_file = Path(tmp) / "SEN"
            sen_file.write_text("450\n")
            base = FanatecBase()
            self.assertEqual(base.active_sen, 900)
            with patch.object(dev_mod, "_read_sysfs_rim_id", return_value=None), \
                    patch("glob.glob", return_value=[str(sen_file)]):
                base.refresh_rim()
            self.assertEqual(base.active_sen, 450)

            # AUTO / 0 keeps existing active_sen instead of clobbering it
            sen_file.write_text("0\n")
            with patch.object(dev_mod, "_read_sysfs_rim_id", return_value=None), \
                    patch("glob.glob", return_value=[str(sen_file)]):
                base.refresh_rim()
            self.assertEqual(base.active_sen, 450)

            # Hardware Auto codes (2530 / 1090) sync active_sen back to 900 and sen_auto=True
            sen_file.write_text("2530\n")
            with patch.object(dev_mod, "_read_sysfs_rim_id", return_value=None), \
                    patch("glob.glob", return_value=[str(sen_file)]):
                base.refresh_rim()
            self.assertEqual(base.active_sen, 900)
            self.assertTrue(base.sen_auto)


class TestCoreAuditBatch3Fixes(unittest.TestCase):
    def test_set_sen_disconnected_and_hidraw_failure_and_belt_clamp(self):
        from fanalinux.core.device import FanatecBase
        from fanalinux.core.protocol import PID_CLUBSPORT_V25
        from fanalinux.core.tuning import TuningProfile

        dev = FanatecBase()
        dev._last_profile = TuningProfile(sen=540)
        dev.sen_auto = False
        # Disconnected: fails without mutating sen_auto
        with patch("fanalinux.core.device.glob.glob", return_value=[]):
            self.assertFalse(dev.set_sen(0))
        self.assertFalse(dev.sen_auto)

        # Connected, sysfs missing, hidraw write fails (returns 0): fails without mutating sen_auto
        dev.connected = True
        dev.write_report = MagicMock(return_value=0)
        with patch("fanalinux.core.device.glob.glob", return_value=[]):
            self.assertFalse(dev.set_sen(0))
        self.assertFalse(dev.sen_auto)

        # Connected, hidraw write succeeds: returns True and updates sen_auto
        dev.write_report = MagicMock(return_value=64)
        with patch("fanalinux.core.device.glob.glob", return_value=[]):
            self.assertTrue(dev.set_sen(0))
        self.assertTrue(dev.sen_auto)

        # Belt base clamps max SEN to 1080
        belt = FanatecBase(product_id=PID_CLUBSPORT_V25)
        belt.connected = True
        belt._last_profile = TuningProfile(sen=900)
        belt.write_report = MagicMock(return_value=64)
        with patch("fanalinux.core.device.glob.glob", return_value=[]):
            self.assertTrue(belt.set_sen(1800))
        self.assertEqual(belt.active_sen, 1080)

    def test_read_system_info_eof_and_disconnect_safety_and_stream_rim_check(self):
        from fanalinux.core import device as dev_mod
        from fanalinux.core.device import FanatecBase

        dev = FanatecBase()
        dev._fd = 0  # fd 0 is valid (must check `is None`, not truthiness)
        dev.connected = True
        dev.write_report = MagicMock(return_value=64)

        # EOF (b"") exits loop immediately on first read instead of spinning
        with patch.object(dev_mod, "select", return_value=([0], [], [])), \
                patch.object(dev_mod.os, "read", return_value=b"") as mock_read:
            self.assertIsNone(dev.read_system_info(timeout=0.5))
        self.assertEqual(mock_read.call_count, 1)

        # Mid-read disconnect / TypeError handled safely
        def drop_fd(*_args):
            dev._fd = None
            return ([0], [], [])

        dev._fd = 5
        with patch.object(dev_mod, "select", side_effect=drop_fd):
            self.assertIsNone(dev.read_system_info(timeout=0.5))

        # _read_stream_rim_id rejects non-0x01 report and accepts 0x01 report on fd 0
        dev._fd = 0
        bad_pkt = bytes([0xFF] + [0] * 29 + [0x16] + [0] * 33)
        good_pkt = bytes([0x01] + [0] * 29 + [0x16] + [0] * 33)
        with patch.object(dev_mod.os, "read", side_effect=[bad_pkt, good_pkt]):
            self.assertIsNone(dev._read_stream_rim_id())
            self.assertEqual(dev._read_stream_rim_id(), 0x16)

    def test_disconnect_clears_state_and_aborts_vibration(self):
        from fanalinux.core.device import FanatecBase
        from fanalinux.core.tuning import TuningProfile

        dev = FanatecBase()
        dev.connected = True
        dev.hidraw_path = "/dev/hidraw0"
        dev.sen_auto = True
        dev._last_profile = TuningProfile()
        dev._abort_vibration = False
        token_before = dev._vibration_token
        dev.disconnect()
        self.assertIsNone(dev.hidraw_path)
        self.assertFalse(dev.sen_auto)
        self.assertIsNone(dev._last_profile)
        self.assertTrue(dev._abort_vibration)
        self.assertEqual(dev._vibration_token, token_before + 1)

    def test_evdev_listener_eof_exits_and_hat_resets(self):
        from fanalinux.core import evdev_listener
        from fanalinux.core.evdev_listener import ABS_HAT0X, ABS_HAT0Y, EV_ABS, EvdevListener

        events = []
        listener = EvdevListener(on_button=lambda b, p: events.append((b, p)))
        listener._process_event(EV_ABS, ABS_HAT0X, -1)
        listener._process_event(EV_ABS, ABS_HAT0Y, 1)
        self.assertEqual(listener._hat_x, -1)
        self.assertEqual(listener._hat_y, 1)

        listener.stop()
        self.assertEqual(listener._hat_x, 0)
        self.assertEqual(listener._hat_y, 0)

        # EOF breaks worker cleanly and disconnects
        listener._fd = 42
        listener.device_node = "/dev/input/event3"
        listener._running = True
        with patch.object(evdev_listener.select, "select", return_value=([42], [], [])), \
                patch.object(evdev_listener.os, "read", return_value=b"") as mock_read, \
                patch.object(evdev_listener.os, "close") as mock_close:
            listener._worker()
        self.assertEqual(mock_read.call_count, 1)
        self.assertFalse(listener._running)
        self.assertIsNone(listener._fd)
        self.assertIsNone(listener.device_node)
        mock_close.assert_called_once_with(42)

    def test_calibration_from_dict_clamps_and_handles_overflow(self):
        from fanalinux.core.calibration import CalibrationSettings

        self.assertEqual(CalibrationSettings.from_dict({"center_raw": -50}).center_raw, 0)
        self.assertEqual(CalibrationSettings.from_dict({"center_raw": 99999}).center_raw, 65535)
        self.assertEqual(CalibrationSettings.from_dict({"center_raw": float("inf")}).center_raw, 32768)
        self.assertEqual(CalibrationSettings.from_dict({"center_raw": "1e400"}).center_raw, 32768)
        self.assertEqual(CalibrationSettings.from_dict({"center_raw": "bad"}).center_raw, 32768)

    def test_presets_seed_marker_omits_failed_writes(self):
        from fanalinux.core import presets

        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "presets"
            with patch.object(presets, "PRESETS_DIR", pdir), \
                    patch.object(presets, "OLD_PRESETS_DIR", Path(tmp) / "old"), \
                    patch.object(presets, "save_json_dict", side_effect=lambda p, _d: Path(p).stem != "Drift"):
                presets.init_default_presets()
            seeded = set((pdir / ".seeded").read_text().splitlines())
            self.assertNotIn("Drift", seeded)
            self.assertIn("Default", seeded)


if __name__ == "__main__":
    unittest.main()
