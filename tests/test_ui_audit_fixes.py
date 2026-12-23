"""Focused unit tests for UI & Views audit fixes."""

import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

os.environ["FANALINUX_NO_UPDATE_CHECK"] = "1"

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

Adw.init()


class TestOverviewAndWindowFixes(unittest.TestCase):
    def test_overview_accepts_toast_and_clears_update_flag(self):
        from fanalinux.ui.views.overview import OverviewView

        toasts = []
        dev = MagicMock(product_id=0x0020, connected=False, active_sen=900)
        view = OverviewView(dev, on_toast_requested=toasts.append)
        self.assertEqual(view.on_toast_requested, toasts.append)

        view._ff_update_available = True
        with patch("fanalinux.core.driver_setup.invalidate_installed_version"), \
             patch("fanalinux.core.driver_setup.installed_version", return_value="0.3.0"):
            view._finish_driver_install(True, "")
            self.assertFalse(view._ff_update_available)
            self.assertEqual(len(toasts), 1)
            self.assertIn("installed", toasts[0].lower())

            view.set_ff_driver([], has_wheel=False, module_present=True)
            self.assertFalse(view.ff_btn.get_visible())

    def test_rim_badge_clears_warning_classes(self):
        from fanalinux.ui.views.overview import OverviewView

        dev = MagicMock(product_id=0x0020, connected=False, active_sen=900)
        view = OverviewView(dev)

        view._set_rim_badge("Requires FFB driver")
        self.assertTrue(view.rim_dot.has_css_class("status-dot-warning"))
        self.assertTrue(view.rim_badge.has_css_class("warning"))

        view._set_rim_badge("Not detected")
        self.assertFalse(view.rim_dot.has_css_class("status-dot-warning"))
        self.assertFalse(view.rim_badge.has_css_class("warning"))
        self.assertTrue(view.rim_dot.has_css_class("status-dot-offline"))
        self.assertTrue(view.rim_badge.has_css_class("error"))

    def test_firmware_rows_reflect_connection_and_rim_state(self):
        from fanalinux.core.device import FanatecRim
        from fanalinux.ui.views.overview import OverviewView

        dev = MagicMock(product_id=0x0020, connected=False, active_sen=900)
        view = OverviewView(dev)
        # Initial disconnected state: em-dash dimmed
        for lbl in (view.base_fw_lbl, view.motor_fw_lbl, view.rim_fw_lbl):
            self.assertEqual(lbl.get_text(), "—")
            self.assertTrue(lbl.has_css_class("dim-label"))
            self.assertFalse(lbl.has_css_class("accent"))

        # Base online -> base/motor "Not available" (dimmed)
        view.set_connection_status(True)
        self.assertEqual(view.base_fw_lbl.get_text(), "Not available")
        self.assertEqual(view.motor_fw_lbl.get_text(), "Not available")

        # Rim detected with firmware version -> accent
        rim = FanatecRim(type_id=0x0A, name="ClubSport Formula V2.5")
        view.set_rim_detection(rim, driver_present=True, fw_version="v47")
        self.assertEqual(view.rim_fw_lbl.get_text(), "v47")
        self.assertTrue(view.rim_fw_lbl.has_css_class("accent"))
        self.assertFalse(view.rim_fw_lbl.has_css_class("dim-label"))

        # Rim detected without fw_version (older driver) -> dimmed hint
        view.set_rim_detection(rim, driver_present=True, fw_version=None)
        self.assertEqual(view.rim_fw_lbl.get_text(), "Requires driver 0.3.0+")
        self.assertTrue(view.rim_fw_lbl.has_css_class("dim-label"))

        # Rim not detected / base disconnected -> em-dash dimmed
        view.set_rim_detection(None, driver_present=True, fw_version=None)
        self.assertEqual(view.rim_fw_lbl.get_text(), "—")
        view.set_connection_status(False)
        self.assertEqual(view.base_fw_lbl.get_text(), "—")
        self.assertEqual(view.motor_fw_lbl.get_text(), "—")
        self.assertEqual(view.rim_fw_lbl.get_text(), "—")

    def test_disconnect_clears_stale_rim_and_firmware_hint(self):
        from fanalinux.core.device import FanatecBase, FanatecRim
        from fanalinux.ui.window import MainWindow

        base = FanatecBase()
        base.connected = True
        base.rim = FanatecRim(type_id=0x16, name="ClubSport Steering Wheel F1 Esports V2")
        base.disconnect()
        self.assertIsNone(base.rim)

        win = MainWindow()
        try:
            win.device.rim = FanatecRim(type_id=0x16, name="ClubSport Steering Wheel F1 Esports V2")
            with patch.object(win.device, "check_connection", return_value=False), \
                    patch("fanalinux.ui.window.detect_usb_pedals", return_value=None), \
                    patch("fanalinux.ui.window.driver_setup.driver_module_present", return_value=True), \
                    patch("fanalinux.ui.window.read_rim_fw", return_value=None):
                win._check_hardware_connection()
            self.assertEqual(win.overview_view.rim_badge.get_text(), "Not detected")
            self.assertEqual(win.overview_view.rim_fw_lbl.get_text(), "—")
        finally:
            win._on_close(None)

    def test_window_wires_overview_toast_and_removes_timers_on_close(self):
        from fanalinux.ui.window import MainWindow

        win = MainWindow()
        self.assertEqual(win.overview_view.on_toast_requested, win.show_toast)
        self.assertIsNotNone(win._flush_timer_id)
        self.assertIsNotNone(win._hw_check_timer_id)

        flush_id = win._flush_timer_id
        hw_id = win._hw_check_timer_id

        with patch("fanalinux.ui.window.GLib.source_remove", wraps=GLib.source_remove) as mock_remove:
            win._on_close(None)
            removed = [call.args[0] for call in mock_remove.call_args_list]
            self.assertIn(flush_id, removed)
            self.assertIn(hw_id, removed)

        self.assertIsNone(win._flush_timer_id)
        self.assertIsNone(win._hw_check_timer_id)

    def test_overview_caches_base_image_shows_button_module_and_preserves_rim_subtitle(self):
        from fanalinux.core.device import FanatecRim
        from fanalinux.ui.views.overview import OverviewView

        sys_info = {
            "base_type": 11,  # ClubSport DD
            "base_fw": "2.4.1.0",
            "motor_fw": "1.0.3.2",
            "wqr_fw": "1.1.0.3",
            "boost_kit": False,
            "fullforce": True,
            "button_module": "Podium Button Module Rally",
        }
        dev = MagicMock(product_id=0x0020, connected=True, active_sen=900, system_info=sys_info)
        view = OverviewView(dev)
        self.assertEqual(view.status_row.get_title(), "Fanatec ClubSport DD")

        # Repeated set_system_info with same base image must not re-decode PNG from disk
        with patch("fanalinux.ui.views.overview.Gdk.Texture.new_from_file") as mock_tex:
            view.set_system_info(sys_info, True)
            view.set_system_info(sys_info, True)
            mock_tex.assert_not_called()

        # First detection must preserve "Detected — reported by base" and show button module
        rim = FanatecRim(type_id=0x15, name="ClubSport Universal Hub V2")
        with patch("fanalinux.ui.views.overview.save_hardware_config"):
            view.set_rim_detection(rim, driver_present=True, fw_version="v47")
        sub = view.rim_row.get_subtitle()
        self.assertIn("Detected — reported by base (ID 0x15)", sub)
        self.assertIn("Podium Button Module Rally", sub)

    def test_window_reconnect_preserves_base_type_and_firmware(self):
        from fanalinux.core.device import FanatecRim
        from fanalinux.ui.window import MainWindow

        win = MainWindow()
        try:
            win._hardware_online = False
            win.device.product_id = 0x0020
            win.device.system_info = {
                "base_type": 12,  # ClubSport DD+
                "base_fw": "2.4.1.0",
                "motor_fw": "1.0.3.2",
                "wqr_fw": "1.1.0.3",
                "fullforce": True,
            }
            win.device.rim = FanatecRim(type_id=0x0A, name="ClubSport Formula V2.5")
            with patch.object(win.device, "check_connection", return_value=True), \
                 patch.object(win.device, "refresh_rim"), \
                 patch.object(win.evdev_listener, "is_running", return_value=True), \
                 patch("fanalinux.ui.window.detect_usb_pedals", return_value=None), \
                 patch("fanalinux.ui.window.driver_setup.driver_module_present", return_value=True), \
                 patch("fanalinux.ui.window.read_rim_fw", return_value="v47"), \
                 patch("fanalinux.ui.window.query_ff_effects", return_value=["FF_CONSTANT"]), \
                 patch("fanalinux.ui.views.overview.save_hardware_config"):
                win._check_hardware_connection()

            self.assertEqual(win.overview_view.status_row.get_title(), "Fanatec ClubSport DD+")
            self.assertEqual(win.overview_view.base_fw_lbl.get_text(), "2.4.1.0")
            self.assertEqual(win.overview_view.rim_fw_lbl.get_text(), "v47")
            self.assertIn("Detected — reported by base (ID 0x0A)", win.overview_view.rim_row.get_subtitle())
        finally:
            win._on_close(None)


class TestDynamicFFBFixes(unittest.TestCase):
    def test_reset_updates_all_sliders_without_redundant_saves(self):
        from fanalinux.core.dynamic_ffb import DynamicFFBSettings
        from fanalinux.ui.views.dynamic_ffb import DynamicFFBView

        custom = DynamicFFBSettings(
            speed_sensitive_enabled=True,
            speed_threshold_min=200,
            speed_threshold_max=350,
            damper_effect_range=90,
            damper_effect_strength=75,
            reverse_damper_enabled=True,
            reverse_damper_strength=80,
            reverse_fade_in=8,
        )
        toasts = []
        with patch("fanalinux.ui.views.dynamic_ffb.load_dynamic_ffb_settings", return_value=custom), \
             patch("fanalinux.ui.views.dynamic_ffb.save_dynamic_ffb_settings") as mock_save:
            view = DynamicFFBView(MagicMock(), on_toast_requested=toasts.append)
            self.assertEqual(len(view._slider_controls), 6)
            mock_save.reset_mock()

            view._on_reset_clicked(None)

            default = DynamicFFBSettings()
            self.assertEqual(mock_save.call_count, 1)
            for attr_name, adj, row_lbl, unit in view._slider_controls:
                expected = getattr(default, attr_name)
                self.assertEqual(int(adj.get_value()), expected, f"Adjustment mismatch for {attr_name}")
                self.assertEqual(row_lbl.get_text(), f"{expected}{unit}", f"Label mismatch for {attr_name}")
            self.assertEqual(view.speed_sw.get_active(), default.speed_sensitive_enabled)
            self.assertEqual(view.rev_sw.get_active(), default.reverse_damper_enabled)
            self.assertEqual(toasts, ["Dynamic FFB settings reset to defaults"])


class TestProfilesFixes(unittest.TestCase):
    def _make_detector(self):
        det = MagicMock()
        det.enabled = True
        det.fallback_preset = "CustomToDelete"
        det.game_mappings = {
            "ac": {"preset": "CustomToDelete", "enabled": True, "auto_telemetry": True},
        }
        det.get_all_games.return_value = [
            {
                "id": "ac",
                "name": "Assetto Corsa",
                "has_telemetry": True,
                "telemetry_type": "ac_udp",
                "default_preset": "Default",
            },
            {
                "id": "rfactor2",
                "name": "rFactor 2",
                "has_telemetry": True,
                "telemetry_type": "pulse",
                "default_preset": "Default",
            },
        ]
        det.get_game_icon_path.return_value = None
        return det

    def test_refresh_preset_lists_preserves_reconciled_default(self):
        from fanalinux.ui.views.profiles import ProfilesView

        det = self._make_detector()
        initial_presets = ["AAA_First", "CustomToDelete", "Default"]
        remaining_presets = ["AAA_First", "Default"]

        with patch("fanalinux.ui.views.profiles.list_presets", return_value=initial_presets), \
             patch.object(ProfilesView, "_pulse_status", return_value=(False, "Not installed")):
            view = ProfilesView(MagicMock(), MagicMock(), det)

        # Simulate reconcile_deleted_preset("CustomToDelete") -> falls back to "Default"
        det.game_mappings["ac"]["preset"] = "Default"
        det.fallback_preset = "Default"
        det.save_config.reset_mock()

        with patch("fanalinux.ui.views.profiles.list_presets", return_value=remaining_presets):
            view.refresh_preset_lists()

        self.assertEqual(det.game_mappings["ac"]["preset"], "Default")
        self.assertEqual(det.fallback_preset, "Default")
        det.save_config.assert_not_called()

        fb_idx = view.fallback_dropdown.get_selected()
        self.assertEqual(view.fallback_dropdown.get_model().get_string(fb_idx), "Default")

        ac_entry = next(entry for entry in view._preset_dropdowns if entry[1] == "ac")
        ac_dd, _gid, _default, ac_exp = ac_entry
        self.assertEqual(ac_dd.get_model().get_string(ac_dd.get_selected()), "Default")
        self.assertEqual(ac_exp.get_subtitle(), "Assigned Profile: Default")

    def test_invalid_list_position_is_ignored(self):
        from fanalinux.ui.views.profiles import ProfilesView

        det = self._make_detector()
        with patch("fanalinux.ui.views.profiles.list_presets", return_value=["Default"]), \
             patch.object(ProfilesView, "_pulse_status", return_value=(False, "Not installed")):
            view = ProfilesView(MagicMock(), MagicMock(), det)

        det.save_config.reset_mock()
        fake_dd = MagicMock()
        fake_dd.get_selected.return_value = Gtk.INVALID_LIST_POSITION
        view._on_fallback_changed(fake_dd, None)
        det.save_config.assert_not_called()

    def test_pulse_subtitles_escape_markup_and_keep_link(self):
        from fanalinux.ui.views.profiles import ProfilesView

        det = self._make_detector()
        unsafe_detail = "Path /games/A & B <test>/Plugins/isiMotor_Pulse.dll"
        with patch("fanalinux.ui.views.profiles.list_presets", return_value=["Default"]), \
             patch.object(ProfilesView, "_pulse_status", return_value=(True, unsafe_detail)):
            view = ProfilesView(MagicMock(), MagicMock(), det)

        row = Adw.ActionRow()
        exp = Adw.ExpanderRow()
        with patch.object(ProfilesView, "_pulse_status", return_value=(False, unsafe_detail)):
            view._on_pulse_uninstalled("rfactor2", exp, row, (False, unsafe_detail))
        sub_uninst = row.get_subtitle()
        self.assertIn("https://github.com/marcgardent/isiMotor-Pulse-Plugin", sub_uninst)
        self.assertIn("A &amp; B &lt;test&gt;", sub_uninst)

        with patch.object(ProfilesView, "_pulse_status", return_value=(False, unsafe_detail)):
            view._on_pulse_installed("rfactor2", exp, row, (False, unsafe_detail))
        sub_inst = row.get_subtitle()
        self.assertIn("https://github.com/marcgardent/isiMotor-Pulse-Plugin", sub_inst)
        self.assertIn("A &amp; B &lt;test&gt;", sub_inst)

    def test_pulse_unavailable_none_preserves_detail_message(self):
        from fanalinux.ui.views.profiles import ProfilesView

        det = self._make_detector()
        err_msg = "Plugin support unavailable — reinstall FanaLinux."
        with patch("fanalinux.ui.views.profiles.list_presets", return_value=["Default"]), \
             patch.object(ProfilesView, "_pulse_status", return_value=(None, err_msg)):
            view = ProfilesView(MagicMock(), MagicMock(), det)

        rf2_exp = next(exp for exp in view._game_expanders if exp.get_title() == "rFactor 2")
        self.assertIsNone(rf2_exp._pulse_installed)
        # Find the Pulse ActionRow child inside the expander and verify detail was not overwritten
        found_err = False
        def _walk(widget):
            nonlocal found_err
            if isinstance(widget, Adw.ActionRow) and widget.get_title() == "isiMotor Pulse Telemetry Plugin":
                if err_msg in (widget.get_subtitle() or ""):
                    found_err = True
            child = widget.get_first_child()
            while child is not None:
                _walk(child)
                child = child.get_next_sibling()
        _walk(rf2_exp)
        self.assertTrue(found_err)


class TestLedsFixes(unittest.TestCase):
    def test_redline_auto_toggle_off_disables_auto_and_applies_spin_rpm(self):
        from fanalinux.ui.views.leds import LedsView

        mgr = MagicMock(auto_detect_rpm=True, max_rpm=9000, rev_start_pct=55, rev_end_pct=96)
        view = LedsView(MagicMock(connected=False), telemetry_mgr=mgr)
        self.assertTrue(view.redline_auto_btn.get_active())

        view.redline_auto_btn.set_active(False)

        self.assertFalse(mgr.auto_detect_rpm)
        self.assertEqual(mgr.max_rpm, int(view.redline_spin.get_value()))


class TestVibrationFixes(unittest.TestCase):
    def test_reset_saves_once_and_preview_rearms_output(self):
        from fanalinux.core.vibration import VibrationSettings
        from fanalinux.ui.views.vibration import VibrationView

        dev = MagicMock(connected=True, output_inhibited=True)
        custom = VibrationSettings(abs_enabled=False, abs_strength=9, abs_duration=250)
        with patch("fanalinux.ui.views.vibration.load_vibration_settings", return_value=custom), \
             patch("fanalinux.ui.views.vibration.save_vibration_settings") as mock_save:
            view = VibrationView(dev)
            mock_save.reset_mock()

            view._on_reset_clicked(None)
            self.assertEqual(mock_save.call_count, 1)

        with patch("fanalinux.ui.views.vibration.threading.Thread") as mock_thread:
            view._on_test_clicked(None)
            self.assertFalse(dev.output_inhibited)
            mock_thread.assert_called_once()


class TestTuningFixes(unittest.TestCase):
    def test_reset_defaults_syncs_slot_and_preset_entry(self):
        from fanalinux.ui.views.tuning import TuningView

        toasts = []
        view = TuningView(MagicMock(connected=False), on_toast_requested=toasts.append)
        view.slot_dropdown.set_selected(3)  # Slot 4
        view.preset_entry.set_text("Custom GT3")
        toasts.clear()

        view._on_reset_defaults(None)

        self.assertEqual(view.profile.slot, 1)
        self.assertEqual(view.slot_dropdown.get_selected(), 0)
        self.assertEqual(view.preset_entry.get_text(), "Default")
        self.assertEqual(len(toasts), 1)
        self.assertIn("Reset parameters", toasts[0])

    def test_sen_step_up_from_zero_snaps_to_90_and_down_to_zero(self):
        from fanalinux.ui.views.tuning import TuningView

        view = TuningView(MagicMock(connected=False))
        sen_adj = view._controls["sen"]
        sen_adj.set_value(0)
        self.assertEqual(int(sen_adj.get_value()), 0)

        # Stepping +10 from 0 (Auto) must jump to 90 instead of trapping at 0
        sen_adj.set_value(10)
        self.assertEqual(int(sen_adj.get_value()), 90)

        # Stepping -10 from 90 must snap back to 0 (Auto)
        sen_adj.set_value(80)
        self.assertEqual(int(sen_adj.get_value()), 0)

    def test_refresh_presets_prioritizes_saved_preset_entry(self):
        from fanalinux.ui.views.tuning import TuningView

        with patch("fanalinux.ui.views.tuning.list_presets", return_value=["AAA", "Default"]):
            view = TuningView(MagicMock(connected=False))
        view.preset_dropdown.set_selected(0)  # "AAA"
        view.preset_entry.set_text("ZZZ_New")

        with patch("fanalinux.ui.views.tuning.list_presets", return_value=["AAA", "Default", "ZZZ_New"]):
            view.refresh_presets()

        idx = view.preset_dropdown.get_selected()
        self.assertEqual(view.preset_dropdown.get_model().get_string(idx), "ZZZ_New")


class TestCalibrationFixes(unittest.TestCase):
    def test_update_steering_returns_after_settle(self):
        from fanalinux.ui.views.calibration import CalibrationView

        dev = MagicMock(connected=True, active_sen=900)
        view = CalibrationView(dev)
        view._settle_pending = True
        view.evdev_listener = MagicMock()

        idle_calls = []
        with patch("fanalinux.ui.views.calibration.GLib.idle_add", side_effect=lambda fn, *a: idle_calls.append((fn, a))):
            view.update_steering(0.5, 49152)

        self.assertFalse(view._settle_pending)
        view.evdev_listener.set_center_raw.assert_called_once_with(49152)
        self.assertEqual(len(idle_calls), 1)
        self.assertEqual(idle_calls[0][0], view.wheel_dial.set_angle)
        self.assertEqual(idle_calls[0][1], (0.0,))

    def test_disconnected_toggles_return_true_to_veto(self):
        from fanalinux.ui.views.calibration import CalibrationView

        dev = MagicMock(connected=False)
        view = CalibrationView(dev)
        self.assertTrue(view._on_spring_toggled(view.spring_sw, True))
        self.assertTrue(view._on_friction_toggled(view.friction_sw, True))

    def test_settle_timer_is_cancelled_on_repeat_and_cleared_on_timeout(self):
        from fanalinux.ui.views.calibration import CalibrationView

        dev = MagicMock(connected=True)
        view = CalibrationView(dev)

        with patch("fanalinux.ui.views.calibration.GLib.timeout_add_seconds", side_effect=[101, 202]), \
             patch("fanalinux.ui.views.calibration.GLib.source_remove") as mock_remove:
            view._finish_set_center(True)
            self.assertEqual(view._settle_timer_id, 101)
            mock_remove.assert_not_called()

            view._finish_set_center(True)
            mock_remove.assert_any_call(101)
            self.assertEqual(view._settle_timer_id, 202)

            view._settle_timeout()
            self.assertIsNone(view._settle_timer_id)
            self.assertFalse(view._settle_pending)

        view.on_disconnected()

    def test_calibration_animation_live_sliders_and_disconnect_reset(self):
        from fanalinux.ui.views.calibration import CalibrationView

        dev = MagicMock(connected=True)
        view = CalibrationView(dev)

        # Clicking button must not play calibration badge before hardware confirms
        view.wheel_dial._on_btn_clicked(None)
        self.assertFalse(view.wheel_dial._just_calibrated)
        view._finish_set_center(False)
        self.assertFalse(view.wheel_dial._just_calibrated)

        # Live spring/friction slider changes forward to hardware while active
        view.spring_sw.set_active(True)
        dev.send_centering_spring.reset_mock()
        view.spring_adj.set_value(75)
        dev.send_centering_spring.assert_called_with(75)

        view.friction_sw.set_active(True)
        dev.send_damper_friction.reset_mock()
        view.friction_adj.set_value(65)
        dev.send_damper_friction.assert_called_with(65)

        # Disconnect resets switches, dial, and timers cleanly without errors
        dev.connected = False
        view.wheel_dial.set_angle(45.0)
        view.on_disconnected()
        self.assertFalse(view.spring_sw.get_active())
        self.assertFalse(view.friction_sw.get_active())
        self.assertEqual(view.wheel_dial.angle_deg, 0.0)
        self.assertIsNone(view._settle_timer_id)


if __name__ == "__main__":
    unittest.main()
