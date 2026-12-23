"""
LEDs & Display Telemetry View (FanaLab Equivalent).
Includes Native Assetto Corsa UDP Telemetry Ingestion.
"""

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
import threading
import time

from gi.repository import Adw, GLib, Gtk

from fanalinux.core.telemetry.manager import TelemetryManager


def led_zone_class(index: int) -> str:
    """CSS class for the RevLED preview zone of a 0-based LED index."""
    if index < 3:
        return "led-zone-green"
    if index < 6:
        return "led-zone-yellow"
    if index < 8:
        return "led-zone-red"
    return "led-zone-blue"


class LedsView(Adw.PreferencesPage):
    def __init__(self, device, telemetry_mgr=None, on_toast_requested=None):
        super().__init__()
        self.device = device
        self.on_toast_requested = on_toast_requested
        self._led_dots = []
        self._manual_led_widgets = []

        # Initialize In-Game Telemetry Manager
        self.telemetry_mgr = telemetry_mgr if telemetry_mgr is not None else TelemetryManager(self.device)


        self._build_ui()

    def _build_ui(self):
        # 1. Live In-Game Telemetry Configuration
        telem_group = Adw.PreferencesGroup()
        telem_group.set_title("In-Game Telemetry &amp; Shift Indicators")
        telem_group.set_description(
            "Configure OLED rim display mode and RPM shift points driven automatically "
            "by the background telemetry engine during racing sessions."
        )

        mode_row = Adw.ActionRow()
        mode_row.set_title("OLED In-Game Display Mode")
        mode_row.set_subtitle("Choose what information appears on your rim display while driving")

        self.mode_dropdown = Gtk.DropDown.new_from_strings(["Current Gear (1, 2, 3, N, R)", "Speed (KM/H)"])
        self.mode_dropdown.set_valign(Gtk.Align.CENTER)
        self.mode_dropdown.connect("notify::selected", self._on_mode_changed)
        mode_row.add_suffix(self.mode_dropdown)
        telem_group.add(mode_row)

        redline_row = Adw.ActionRow()
        redline_row.set_title("Shift Point / Redline RPM")
        redline_row.set_subtitle("Auto-learns from telemetry; typing a value overrides auto")

        redline_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        redline_box.set_valign(Gtk.Align.CENTER)

        redline_adj = Gtk.Adjustment(value=6500, lower=2000, upper=22000, step_increment=50, page_increment=500)
        self.redline_spin = Gtk.SpinButton(adjustment=redline_adj, climb_rate=50, digits=0)
        self.redline_spin.set_valign(Gtk.Align.CENTER)
        self.redline_spin.set_numeric(True)
        self.redline_spin.set_size_request(130, 38)
        self.redline_spin.add_css_class("val-badge")

        def _on_redline_changed(spin):
            val = int(spin.get_value())
            self.telemetry_mgr.max_rpm = val
            self.telemetry_mgr.auto_detect_rpm = False
            self.redline_auto_btn.set_active(False)

        self.redline_spin.connect("value-changed", _on_redline_changed)

        self.redline_auto_btn = Gtk.ToggleButton(label="Auto")
        self.redline_auto_btn.set_valign(Gtk.Align.CENTER)
        self.redline_auto_btn.set_active(True)
        self.redline_auto_btn.set_tooltip_text("Re-enable automatic redline learning")
        self.redline_auto_btn.connect("toggled", self._on_redline_auto_toggled)
        redline_box.append(self.redline_spin)
        redline_box.append(self.redline_auto_btn)
        redline_row.add_suffix(redline_box)
        telem_group.add(redline_row)

        range_row = Adw.ActionRow()
        range_row.set_title("RevLED RPM Range (%)")
        range_row.set_subtitle("Bottom % where LEDs begin lighting and top % where shift strobe triggers")

        range_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        range_box.set_valign(Gtk.Align.CENTER)

        start_lbl = Gtk.Label(label="Bottom")
        start_lbl.add_css_class("dim-label")
        start_adj = Gtk.Adjustment(
            value=getattr(self.telemetry_mgr, "rev_start_pct", 55),
            lower=0, upper=90, step_increment=1, page_increment=5,
        )
        self.rev_start_spin = Gtk.SpinButton(adjustment=start_adj, climb_rate=1, digits=0)
        self.rev_start_spin.set_valign(Gtk.Align.CENTER)
        self.rev_start_spin.set_numeric(True)
        self.rev_start_spin.set_size_request(95, 38)
        self.rev_start_spin.add_css_class("val-badge")

        end_lbl = Gtk.Label(label="Top")
        end_lbl.add_css_class("dim-label")
        end_adj = Gtk.Adjustment(
            value=getattr(self.telemetry_mgr, "rev_end_pct", 96),
            lower=50, upper=100, step_increment=1, page_increment=5,
        )
        self.rev_end_spin = Gtk.SpinButton(adjustment=end_adj, climb_rate=1, digits=0)
        self.rev_end_spin.set_valign(Gtk.Align.CENTER)
        self.rev_end_spin.set_numeric(True)
        self.rev_end_spin.set_size_request(95, 38)
        self.rev_end_spin.add_css_class("val-badge")

        self._syncing_rev_range = False

        def _on_rev_range_changed(_spin):
            if self._syncing_rev_range:
                return
            start = int(self.rev_start_spin.get_value())
            end = int(self.rev_end_spin.get_value())
            self.telemetry_mgr.set_rev_range(start, end)
            if (self.telemetry_mgr.rev_start_pct != start
                    or self.telemetry_mgr.rev_end_pct != end):
                self._syncing_rev_range = True
                try:
                    self.rev_start_spin.set_value(self.telemetry_mgr.rev_start_pct)
                    self.rev_end_spin.set_value(self.telemetry_mgr.rev_end_pct)
                finally:
                    self._syncing_rev_range = False

        self.rev_start_spin.connect("value-changed", _on_rev_range_changed)
        self.rev_end_spin.connect("value-changed", _on_rev_range_changed)

        range_box.append(start_lbl)
        range_box.append(self.rev_start_spin)
        range_box.append(end_lbl)
        range_box.append(self.rev_end_spin)
        range_row.add_suffix(range_box)
        telem_group.add(range_row)

        sim_row = Adw.ActionRow()
        sim_row.set_title("Simulate AC Race Lap (Demo Mode)")
        sim_row.set_subtitle("Runs a realistic 12-second acceleration, shifting, and braking sequence without needing pedals")

        sim_btn = Gtk.Button(label="Simulate Race Lap")
        self._manual_led_widgets.append(sim_btn)
        sim_btn.set_size_request(160, 42)
        sim_btn.set_valign(Gtk.Align.CENTER)
        sim_btn.add_css_class("suggested-action")
        sim_btn.add_css_class("pill")
        sim_btn.connect("clicked", self._on_simulate_lap)
        sim_row.add_suffix(sim_btn)
        telem_group.add(sim_row)

        self.add(telem_group)

        # 2. 1-inch OLED Display Manual Controls
        oled_group = Adw.PreferencesGroup()
        oled_group.set_title("OLED Rim Display (Manual Override)")
        oled_group.set_description("Write custom strings directly to the wheel's center OLED display")

        disp_row = Adw.ActionRow()
        disp_row.set_title("Display String")
        disp_row.set_subtitle("Supports up to 3 alphanumeric characters")

        disp_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        disp_box.set_valign(Gtk.Align.CENTER)

        self.disp_entry = Gtk.Entry()
        self.disp_entry.set_max_length(3)
        self.disp_entry.set_placeholder_text("F1")
        self.disp_entry.set_text("F1")
        self.disp_entry.set_width_chars(6)
        self.disp_entry.set_valign(Gtk.Align.CENTER)
        disp_box.append(self.disp_entry)

        send_btn = Gtk.Button(label="Send")
        self._manual_led_widgets.append(send_btn)
        self._manual_led_widgets.append(self.disp_entry)
        send_btn.set_size_request(80, 38)
        send_btn.set_valign(Gtk.Align.CENTER)
        send_btn.add_css_class("suggested-action")
        send_btn.connect("clicked", self._on_send_display)
        disp_box.append(send_btn)

        clear_btn = Gtk.Button(label="Clear")
        self._manual_led_widgets.append(clear_btn)
        clear_btn.set_size_request(80, 38)
        clear_btn.set_valign(Gtk.Align.CENTER)
        clear_btn.connect("clicked", self._on_clear_display)
        disp_box.append(clear_btn)

        disp_row.add_suffix(disp_box)
        oled_group.add(disp_row)
        self.add(oled_group)

        # 3. RevLEDs (9 Multi-Color LEDs) Group
        rev_group = Adw.PreferencesGroup()
        rev_group.set_title("RPM RevLEDs (9 LEDs)")
        rev_group.set_description("Sequential multi-color shift indicators (Green -> Yellow -> Red / Blue)")

        rev_row = Adw.ActionRow()
        rev_row.set_title("RevLED Light Strip")
        rev_row.set_subtitle("Interactive hardware test pattern")

        rev_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        rev_box.set_valign(Gtk.Align.CENTER)

        dots_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        dots_box.set_valign(Gtk.Align.CENTER)
        self._led_dots = []
        for _ in range(9):
            dot = Gtk.Box()
            dot.add_css_class("led-preview-dot")
            dots_box.append(dot)
            self._led_dots.append(dot)
        rev_box.append(dots_box)

        test_rev_btn = Gtk.Button(label="Test RPM Climb")
        self._manual_led_widgets.append(test_rev_btn)
        test_rev_btn.set_size_request(140, 38)
        test_rev_btn.set_valign(Gtk.Align.CENTER)
        test_rev_btn.add_css_class("pill")
        test_rev_btn.connect("clicked", self._on_test_revleds)
        rev_box.append(test_rev_btn)

        rev_row.add_suffix(rev_box)
        rev_group.add(rev_row)
        self.add(rev_group)

        # 4. Flag LEDs (6 Multi-Color LEDs: 3 Left, 3 Right)
        flag_group = Adw.PreferencesGroup()
        flag_group.set_title("Side Flag LEDs (6 LEDs)")
        flag_group.set_description("Cluster alerts for marshaling flags, pit limiter, and ABS warnings")

        flag_row = Adw.ActionRow()
        flag_row.set_title("Flag Simulation")
        flag_row.set_subtitle("Triggers the left and right multi-color flag clusters")

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_box.set_valign(Gtk.Align.CENTER)

        yellow_btn = Gtk.Button(label="Yellow Flag")
        self._manual_led_widgets.append(yellow_btn)
        yellow_btn.set_size_request(105, 38)
        yellow_btn.connect("clicked", lambda b: self._flash_flags((255, 255, 0), "Yellow Flag"))
        btn_box.append(yellow_btn)

        blue_btn = Gtk.Button(label="Blue Flag")
        self._manual_led_widgets.append(blue_btn)
        blue_btn.set_size_request(105, 38)
        blue_btn.connect("clicked", lambda b: self._flash_flags((0, 100, 255), "Blue Flag"))
        btn_box.append(blue_btn)

        red_btn = Gtk.Button(label="Red Flag")
        self._manual_led_widgets.append(red_btn)
        red_btn.set_size_request(105, 38)
        red_btn.connect("clicked", lambda b: self._flash_flags((255, 0, 0), "Red Flag"))
        btn_box.append(red_btn)

        off_btn = Gtk.Button(label="All Off")
        self._manual_led_widgets.append(off_btn)
        off_btn.set_size_request(90, 38)
        off_btn.connect("clicked", lambda b: self._turn_off_all_leds())
        btn_box.append(off_btn)

        flag_row.add_suffix(btn_box)
        flag_group.add(flag_row)
        self.add(flag_group)

    def set_game_active(self, active: bool):
        """Yield manual LED controls while a game profile owns the wheel.
        Telemetry (or the game's own FFB effects) may be driving the LEDs; our clicks would fight it."""
        for widget in self._manual_led_widgets:
            widget.set_sensitive(not active)
            if isinstance(widget, Gtk.Button):
                widget.set_tooltip_text(
                    "Disabled while a game profile is active" if active else None)


    def _on_redline_auto_toggled(self, btn):
        if btn.get_active():
            self.telemetry_mgr.auto_detect_rpm = True
            self.telemetry_mgr.peak_rpm_seen = 0
        else:
            self.telemetry_mgr.auto_detect_rpm = False
            self.telemetry_mgr.max_rpm = int(self.redline_spin.get_value())

    def _on_mode_changed(self, dropdown, param):
        idx = dropdown.get_selected()
        self.telemetry_mgr.display_mode = "gear" if idx == 0 else "speed"

    def _on_simulate_lap(self, btn):
        if not self.device or not self.device.connected:
            if self.on_toast_requested:
                self.on_toast_requested("Device not connected!")
            return

        if self.telemetry_mgr and (self.telemetry_mgr.is_connected or getattr(self.telemetry_mgr, "is_running", False)):
            if self.on_toast_requested:
                self.on_toast_requested("Cannot run demo lap while live telemetry is active!")
            return

        def _sim_worker():
            was_enabled = self.telemetry_mgr.enabled
            self.telemetry_mgr.enabled = True
            redline = float(getattr(self.telemetry_mgr, "max_rpm", 9000))
            start_ratio = getattr(self.telemetry_mgr, "rev_start_pct", 55) / 100.0
            end_ratio = max(start_ratio + 0.05, getattr(self.telemetry_mgr, "rev_end_pct", 96) / 100.0)

            def _preview_dots(rpm_val: int) -> int:
                pct = rpm_val / redline
                if pct >= end_ratio:
                    return 9
                if pct >= start_ratio:
                    return max(1, min(9, int(((pct - start_ratio) / (end_ratio - start_ratio)) * 9) + 1))
                return 0

            try:
                # 1. Idle in Neutral
                self.telemetry_mgr._handle_telemetry(rpm=1800, gear=0, speed_kmh=0, abs_active=False, tc_active=False)
                GLib.idle_add(self._set_gui_dots, 0)
                time.sleep(1.2)

                # 2. Acceleration Gear 1
                for r in range(2500, int(redline * 0.99), 160):
                    self.telemetry_mgr._handle_telemetry(rpm=r, gear=1, speed_kmh=r * 0.012, abs_active=False, tc_active=False)
                    GLib.idle_add(self._set_gui_dots, _preview_dots(r))
                    time.sleep(0.04)

                time.sleep(0.25)

                # 3. Acceleration Gear 2
                for r in range(int(redline * 0.7), int(redline * 0.99), 170):
                    self.telemetry_mgr._handle_telemetry(rpm=r, gear=2, speed_kmh=r * 0.018, abs_active=False, tc_active=False)
                    GLib.idle_add(self._set_gui_dots, _preview_dots(r))
                    time.sleep(0.04)

                time.sleep(0.25)

                # 4. Acceleration Gear 3
                for r in range(int(redline * 0.72), int(redline * 0.99), 170):
                    self.telemetry_mgr._handle_telemetry(rpm=r, gear=3, speed_kmh=r * 0.024, abs_active=False, tc_active=False)
                    GLib.idle_add(self._set_gui_dots, _preview_dots(r))
                    time.sleep(0.04)

                # 5. Heavy Braking into Hairpin (ABS Yellow Flag Trigger)
                self.telemetry_mgr._handle_telemetry(rpm=int(redline * 0.58), gear=2, speed_kmh=90, abs_active=True, tc_active=False)
                time.sleep(0.8)
                self.telemetry_mgr._handle_telemetry(rpm=int(redline * 0.35), gear=1, speed_kmh=45, abs_active=True, tc_active=False)
                time.sleep(0.8)

                # 6. Idle in Neutral & Clear Flags
                self.telemetry_mgr._handle_telemetry(rpm=1800, gear=0, speed_kmh=0, abs_active=False, tc_active=False)
                self.device.set_flagleds([(0, 0, 0)] * 6)
                GLib.idle_add(self._set_gui_dots, 0)
            finally:
                self.telemetry_mgr.enabled = was_enabled
                if not was_enabled and self.device and self.device.connected:
                    self.device.set_revleds([(0, 0, 0)] * 9)
                    self.device.set_flagleds([(0, 0, 0)] * 6)
                    self.device.clear_display()

        threading.Thread(target=_sim_worker, daemon=True).start()
        if self.on_toast_requested:
            self.on_toast_requested("Running Simulated AC Race Lap...")

    def _on_send_display(self, btn):
        text = self.disp_entry.get_text()
        if self.device and self.device.connected:
            self.device.set_display_text(text)
            if self.on_toast_requested:
                self.on_toast_requested(f"Sent '{text}' to wheel OLED display")

    def _on_clear_display(self, btn):
        if self.device and self.device.connected:
            self.device.clear_display()
            if self.on_toast_requested:
                self.on_toast_requested("OLED display cleared")

    def _set_gui_dots(self, active_count):
        for i, dot in enumerate(self._led_dots):
            if i < active_count:
                dot.set_css_classes(["led-preview-dot", led_zone_class(i)])
                dot.set_opacity(1.0)
            else:
                dot.set_css_classes(["led-preview-dot"])
                dot.set_opacity(0.3)

    def _on_test_revleds(self, btn):
        if not self.device or not self.device.connected:
            if self.on_toast_requested:
                self.on_toast_requested("Device not connected!")
            return

        def _worker():
            colors = [
                (0, 255, 0), (0, 255, 0), (0, 255, 0),
                (255, 255, 0), (255, 255, 0), (255, 255, 0),
                (255, 0, 0), (255, 0, 0), (0, 0, 255)
            ]
            for i in range(1, 10):
                current = colors[:i] + [(0, 0, 0)] * (9 - i)
                self.device.set_revleds(current)
                GLib.idle_add(self._set_gui_dots, i)
                time.sleep(0.1)

            for _ in range(2):
                self.device.set_revleds([(255, 255, 255)] * 9)
                GLib.idle_add(self._set_gui_dots, 9)
                time.sleep(0.12)
                self.device.set_revleds([(0, 0, 0)] * 9)
                GLib.idle_add(self._set_gui_dots, 0)
                time.sleep(0.12)

        threading.Thread(target=_worker, daemon=True).start()
        if self.on_toast_requested:
            self.on_toast_requested("Testing RevLED RPM climb sequence")

    def _flash_flags(self, rgb, label):
        if not self.device or not self.device.connected:
            return
        def _worker():
            for _ in range(3):
                self.device.set_flagleds([rgb] * 6)
                time.sleep(0.2)
                self.device.set_flagleds([(0, 0, 0)] * 6)
                time.sleep(0.15)
        threading.Thread(target=_worker, daemon=True).start()
        if self.on_toast_requested:
            self.on_toast_requested(f"Triggered {label} simulation")

    def _turn_off_all_leds(self):
        if self.device and self.device.connected:
            self.device.set_revleds([(0, 0, 0)] * 9)
            self.device.set_flagleds([(0, 0, 0)] * 6)
            self._set_gui_dots(0)
            if self.on_toast_requested:
                self.on_toast_requested("All rim LEDs turned off")
