"""
Overview View: Hardware Status, Live Gauges, and Button Matrix.
"""

import os

import gi

gi.require_version('Gtk', '4.0')
gi.require_version('Adw', '1')
import threading
from collections.abc import Callable

from gi.repository import Adw, Gdk, Gio, GLib, Gtk

from fanalinux.core.hardware import (
    KNOWN_RIMS,
    get_base_info,
    get_rim_info,
    load_hardware_config,
    save_hardware_config,
)
from fanalinux.core.pedals import PEDAL_SETS
from fanalinux.core.updates import (
    check_latest,
    get_local_version,
    is_newer,
    load_update_state,
    save_update_state,
)

RESOURCES_DIR = os.path.realpath(os.path.join(os.path.dirname(__file__), "..", "..", "resources"))
# Detected rim type ID -> KNOWN_RIMS entry id (verified art only).
# Rims without renders keep the configured image; the name still updates.
RIM_ART = {
    0x01: "bmw_m3_gt2", 0x08: "csl_p1_v2", 0x09: "mclaren_v1", 0x0A: "formula_v2", 0x0B: "mclaren_gt3",
    0x0C: "endurance_gt3", 0x0D: "csl_wrc", 0x0E: "bentley",
    0x0F: "bmw_gt3", 0x11: "csl_uhub", 0x12: "csl_wrc",
    0x13: "bmw_v2", 0x14: "rs", 0x15: "uhub_v2",
    0x16: "formula_v2", 0x18: "dd_gtx",
    0x1B: "porsche_vision_gt", 0x1C: "formula_v3", 0x1D: "csl_gt3",
}
# Pedal set thumbnails by USB Product ID (resources/pedals); others use an icon.
PEDAL_IMAGES = {0x183B: "clubsport_v3.png"}


class OverviewView(Adw.PreferencesPage):
    def __init__(
        self,
        device,
        on_rim_changed: Callable[[dict], None] | None = None,
        on_toast_requested: Callable[[str], None] | None = None,
    ):
        super().__init__()
        self.device = device
        self.on_rim_changed = on_rim_changed
        self.on_toast_requested = on_toast_requested
        self._button_chips = {}
        self.hardware_config = load_hardware_config()
        self.current_rim_info = get_rim_info(self.hardware_config.rim_id)
        self._rim_textures = {}
        self._applied_rim_idx = -1
        self._base_img_path = None
        self._rim_detected = False
        self._rim_base_subtitle = None
        self._button_module = None
        self._build_ui()

    def _create_thumbnail(self, image_path: str, fallback_icon: str, size: int = 102, box_width: int = 128, box_height: int = 108) -> tuple[Gtk.Box, Gtk.Image]:
        """Create a clean, strictly sized hardware thumbnail centered in a fixed-geometry container."""
        container = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        container.set_size_request(box_width, box_height)
        container.set_halign(Gtk.Align.START)
        container.set_valign(Gtk.Align.CENTER)
        container.set_hexpand(False)
        container.set_vexpand(False)
        container.set_margin_end(16)

        if os.path.exists(image_path):
            f = Gio.File.new_for_path(image_path)
            tex = Gdk.Texture.new_from_file(f)
            img = Gtk.Image.new_from_paintable(tex)
        else:
            img = Gtk.Image.new_from_icon_name(fallback_icon)

        img.set_pixel_size(size)
        img.set_valign(Gtk.Align.CENTER)
        img.set_halign(Gtk.Align.CENTER)
        img.set_hexpand(True)
        img.set_vexpand(True)
        container.append(img)
        return container, img

    def _build_ui(self):
        # 0. About footer: name, pill, mark on one centered line
        about_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        about_box.set_halign(Gtk.Align.CENTER)
        about_box.set_valign(Gtk.Align.CENTER)
        about_box.set_margin_top(12)
        about_box.set_margin_bottom(4)
        self.about_title = Gtk.Label(label=f"FanaLinux {get_local_version()}")
        self.about_title.add_css_class("about-title")
        about_box.append(self.about_title)
        self.update_btn = Gtk.Button(label="Update")
        self.update_btn.add_css_class("update-btn")
        self.update_btn.set_valign(Gtk.Align.CENTER)
        self.update_btn.set_visible(False)
        self.update_btn.connect("clicked", self._on_update_clicked)
        gh_img = Gtk.Image()
        gh_img.set_pixel_size(22)
        gh_btn = Gtk.Button()
        gh_btn.add_css_class("flat")
        gh_btn.set_tooltip_text("GitHub repository")
        gh_btn.set_valign(Gtk.Align.CENTER)
        gh_btn.set_child(gh_img)
        gh_btn.connect("clicked", self._on_github_clicked)
        about_box.append(gh_btn)
        about_box.append(self.update_btn)
        self._gh_img = gh_img
        self._update_gh_icon()
        Adw.StyleManager.get_default().connect("notify::dark", lambda *a: self._update_gh_icon())
        about_group = Adw.PreferencesGroup()
        about_group.add(about_box)
        self._about_group = about_group

        self._update_url = None
        self._refresh_update_row()
        # Test hook: FANALINUX_NO_UPDATE_CHECK=1 skips the startup check
        # (offline demos), stored state still drives the button.
        if not os.environ.get("FANALINUX_NO_UPDATE_CHECK"):
            threading.Thread(target=self._check_updates_bg, daemon=True).start()
        # Driver update check runs once at startup, only if a driver is present.
        self._ff_update_available = False
        self._ff_button_mode = "install"
        self._ff_installing = False
        if not os.environ.get("FANALINUX_NO_UPDATE_CHECK"):
            threading.Thread(target=self._check_driver_update_bg, daemon=True).start()

        # 1. Device Info Card
        info_group = Adw.PreferencesGroup()
        info_group.set_title("Hardware Status")

        # Determine appropriate hardware thumbnail images based on connected device
        base_info = self._current_base_info()
        base_img_path = os.path.join(RESOURCES_DIR, "bases", base_info.get("image", "csl_dd.png"))
        self._base_img_path = base_img_path
        rim_img_path = os.path.join(RESOURCES_DIR, "rims", self.current_rim_info.get("image", "formula_v2.png"))

        # Base Row (keep native ActionRow layout so thumbnail matches rim/pedal rows)
        self.status_row = Adw.ActionRow()
        self.status_row.set_title(base_info["name"])
        pid_hex = f"0x{self.device.product_id:04X}" if self.device else "0x0020"
        self.status_row.set_subtitle(f"Vendor ID: 0x0EB7 | Product ID: {pid_hex} | PC Mode (Red)")
        base_box, self.base_thumbnail = self._create_thumbnail(base_img_path, "input-gaming-symbolic", size=112, box_width=128, box_height=108)
        self.status_row.add_prefix(base_box)

        self.caps_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self.caps_box.set_margin_top(6)
        self.caps_box.set_visible(False)

        self.boost_badge = Gtk.Label(label="Boost Kit · Off")
        self.boost_badge.add_css_class("hw-pill-inactive")
        self.caps_box.append(self.boost_badge)

        self.fullforce_badge = Gtk.Label(label="FullForce · Off")
        self.fullforce_badge.add_css_class("hw-pill-inactive")
        self.caps_box.append(self.fullforce_badge)

        # Place capability pills directly inside ActionRow's vertical title box
        header = self.status_row.get_first_child()
        child = header.get_first_child() if header else None
        while child is not None:
            if isinstance(child, Gtk.Box) and "title" in child.get_css_classes():
                child.append(self.caps_box)
                break
            child = child.get_next_sibling()

        status_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        status_box.set_valign(Gtk.Align.CENTER)
        status_box.add_css_class("status-indicator-box")

        self.status_dot = Gtk.Image.new_from_icon_name("media-record-symbolic")
        self.status_dot.set_pixel_size(10)
        self.status_dot.add_css_class("status-dot-online")
        status_box.append(self.status_dot)

        self.conn_badge = Gtk.Label(label="Online")
        self.conn_badge.add_css_class("success")
        self.conn_badge.add_css_class("heading")
        status_box.append(self.conn_badge)

        self.status_row.add_suffix(status_box)
        info_group.add(self.status_row)

        # Standalone USB pedals: shown only while a pedal set is plugged in
        self._pedal_pid = None
        self.pedal_row = Adw.ActionRow()
        pedal_box, self.pedal_thumbnail = self._create_thumbnail("", "input-gaming-symbolic", size=64, box_width=128, box_height=108)
        self.pedal_row.add_prefix(pedal_box)
        pedal_status = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        pedal_status.set_valign(Gtk.Align.CENTER)
        pedal_status.add_css_class("status-indicator-box")
        pedal_dot = Gtk.Image.new_from_icon_name("media-record-symbolic")
        pedal_dot.set_pixel_size(10)
        pedal_dot.add_css_class("status-dot-online")
        pedal_status.append(pedal_dot)
        pedal_badge = Gtk.Label(label="Connected")
        pedal_badge.add_css_class("success")
        pedal_badge.add_css_class("heading")
        pedal_status.append(pedal_badge)
        self.pedal_row.add_suffix(pedal_status)
        self.pedal_row.set_visible(False)
        info_group.add(self.pedal_row)

        # Rim Row
        self.rim_row = Adw.ActionRow()
        self.rim_row.set_title("Steering Wheel Rim")
        self.rim_row.set_subtitle(self.current_rim_info["subtitle"])
        rim_box, self.rim_thumbnail = self._create_thumbnail(rim_img_path, "applications-games-symbolic", size=102, box_width=128, box_height=108)
        self.rim_row.add_prefix(rim_box)

        # Detection status badge: the wheel is detected or it is not.
        # No manual selector: the base reports the rim, the UI shows it.
        rim_status = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        rim_status.set_valign(Gtk.Align.CENTER)
        rim_status.add_css_class("status-indicator-box")
        self.rim_dot = Gtk.Image.new_from_icon_name("media-record-symbolic")
        self.rim_dot.set_pixel_size(10)
        self.rim_dot.add_css_class("status-dot-offline")
        rim_status.append(self.rim_dot)
        self.rim_badge = Gtk.Label(label="Not detected")
        self.rim_badge.add_css_class("error")
        self.rim_badge.add_css_class("heading")
        rim_status.append(self.rim_badge)
        self.rim_row.add_suffix(rim_status)

        info_group.add(self.rim_row)

        # Firmware revisions: rim live from 0.3.0+ sysfs, base/motor not yet exposed
        def make_fw_row(title):
            row = Adw.ActionRow()
            row.set_title(title)
            lbl = Gtk.Label(label="—")
            lbl.add_css_class("val-badge")
            lbl.add_css_class("dim-label")
            row.add_suffix(lbl)
            return row, lbl

        self.base_fw_row, self.base_fw_lbl = make_fw_row("Wheelbase Mainboard Firmware")
        info_group.add(self.base_fw_row)
        self.motor_fw_row, self.motor_fw_lbl = make_fw_row("DirectDrive Motor Controller Firmware")
        info_group.add(self.motor_fw_row)
        self.wqr_fw_row, self.wqr_fw_lbl = make_fw_row("Wireless QR Firmware")
        info_group.add(self.wqr_fw_row)
        self.rim_fw_row, self.rim_fw_lbl = make_fw_row("Steering Wheel Rim Firmware")
        info_group.add(self.rim_fw_row)

        # Kernel FFB driver: force feedback needs hid-fanatecff on the system
        self.ff_row = Adw.ActionRow()
        self.ff_row.set_title("Kernel FFB Driver")
        # Pango markup passes through to the subtitle label: project name links out.
        # Explicit color: the dim subtitle styling washes out the theme link color.
        self.ff_row.set_subtitle(
            '<a href="https://github.com/gotzl/hid-fanatecff">'
            '<span foreground="#3584e4">hid-fanatecff</span></a>'
            ": out-of-tree module exposing force feedback")
        ff_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        ff_box.set_valign(Gtk.Align.CENTER)
        self.ff_lbl = Gtk.Label(label="Checking…")
        self.ff_lbl.add_css_class("val-badge")
        ff_box.append(self.ff_lbl)
        self.ff_btn = Gtk.Button(label="Install Driver")
        self.ff_btn.set_valign(Gtk.Align.CENTER)
        self.ff_btn.set_visible(False)
        self.ff_btn.connect("clicked", self._on_install_driver_clicked)
        ff_box.append(self.ff_btn)
        self.ff_row.add_suffix(ff_box)
        info_group.add(self.ff_row)
        self.add(info_group)

        # 2. Live Axes & Telemetry
        axes_group = Adw.PreferencesGroup()
        axes_group.set_title("Live Axes &amp; Inputs")

        # Helper to build consistent aligned axis rows
        def create_axis_row(title, css_class, default_txt, size_w=240, size_h=14):
            row = Adw.ActionRow()
            row.set_title(title)

            box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
            box.set_valign(Gtk.Align.CENTER)

            lbl = Gtk.Label(label=default_txt)
            lbl.set_width_chars(7)
            lbl.set_xalign(1.0)
            lbl.add_css_class("val-badge")

            bar = Gtk.ProgressBar()
            bar.set_size_request(size_w, size_h)
            bar.set_valign(Gtk.Align.CENTER)
            if css_class:
                bar.add_css_class(css_class)

            box.append(lbl)
            box.append(bar)
            row.add_suffix(box)
            return row, lbl, bar

        # Steering
        self.steer_row, self.steer_label, self.steer_bar = create_axis_row(
            "Steering Angle", None, "0.0°", size_w=240
        )
        self.steer_bar.set_fraction(0.5)
        axes_group.add(self.steer_row)

        # Throttle
        self.throttle_row, self.throttle_label, self.throttle_bar = create_axis_row(
            "Throttle (Accelerator)", "gauge-throttle", "0%", size_w=240
        )
        axes_group.add(self.throttle_row)

        # Brake
        self.brake_row, self.brake_label, self.brake_bar = create_axis_row(
            "Brake", "gauge-brake", "0%", size_w=240
        )
        axes_group.add(self.brake_row)

        # Clutch
        self.clutch_row, self.clutch_label, self.clutch_bar = create_axis_row(
            "Clutch", "gauge-clutch", "0%", size_w=240
        )
        axes_group.add(self.clutch_row)

        self.add(axes_group)

        # 3. Button Matrix Visualizer
        btn_group = Adw.PreferencesGroup()
        btn_group.set_title("Button Matrix Live State")
        btn_group.set_description("Buttons, paddles, and FunkySwitch inputs highlight live when pressed")

        self.btn_flow = Gtk.FlowBox()
        self.btn_flow.set_max_children_per_line(9)
        self.btn_flow.set_selection_mode(Gtk.SelectionMode.NONE)
        self.btn_flow.set_homogeneous(True)
        self.btn_flow.set_row_spacing(10)
        self.btn_flow.set_column_spacing(10)
        self.btn_flow.set_margin_top(16)
        self.btn_flow.set_margin_bottom(16)
        self.btn_flow.set_margin_start(16)
        self.btn_flow.set_margin_end(16)

        self._rebuild_button_matrix(self.current_rim_info)

        matrix_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        matrix_box.add_css_class("card")
        matrix_box.add_css_class("matrix-card")
        matrix_box.set_margin_top(8)
        matrix_box.set_margin_bottom(8)
        matrix_box.set_margin_start(2)
        matrix_box.set_margin_end(2)
        matrix_box.append(self.btn_flow)

        btn_group.add(matrix_box)
        self.add(btn_group)

        # About footer last (keeps hardware sections first)
        self.add(self._about_group)

    def _create_and_add_chip(self, chip_id, label_text: str) -> Gtk.Label:
        lbl = Gtk.Label(label=label_text)
        lbl.add_css_class("btn-chip")
        lbl.set_size_request(56, 42)
        lbl.set_valign(Gtk.Align.CENTER)
        lbl.set_halign(Gtk.Align.CENTER)
        self._button_chips[chip_id] = lbl
        self.btn_flow.append(lbl)
        return lbl

    def _rebuild_button_matrix(self, rim_info: dict):
        """Dynamically generate the button matrix tailored to the active steering wheel rim."""
        self._button_chips.clear()
        while child := self.btn_flow.get_first_child():
            self.btn_flow.remove(child)

        active_buttons = rim_info.get("active_buttons")
        if active_buttons:
            for btn_num in active_buttons:
                self._create_and_add_chip(btn_num, f"B{btn_num:02d}")
        else:
            btn_count = rim_info.get("button_count", 18)
            for btn_num in range(1, btn_count + 1):
                self._create_and_add_chip(btn_num, f"B{btn_num:02d}")

        if rim_info.get("has_dpad", True):
            hat_inputs = [
                ("HAT_UP", "D-UP"),
                ("HAT_DOWN", "D-DN"),
                ("HAT_LEFT", "D-LT"),
                ("HAT_RIGHT", "D-RT"),
            ]
            for hat_id, hat_label in hat_inputs:
                self._create_and_add_chip(hat_id, hat_label)

    def _apply_detected_rim(self, idx):
        """Apply the wire-detected rim: art, matrix, dial, config follows."""
        if 0 <= idx < len(KNOWN_RIMS):
            rim_info = KNOWN_RIMS[idx]
            self.hardware_config.rim_id = rim_info["id"]
            save_hardware_config(self.hardware_config)
            self.current_rim_info = rim_info

            # Dynamically rebuild button matrix to match detected rim
            self._rebuild_button_matrix(rim_info)

            # Update prefix image (decoded once per rim, then cached)
            rim_img_path = os.path.join(RESOURCES_DIR, "rims", rim_info.get("image", "formula_v2.png"))
            tex = self._rim_texture(rim_img_path)
            if tex is not None:
                self.rim_thumbnail.set_from_paintable(tex)
                self.rim_thumbnail.set_pixel_size(102)

            if self.on_rim_changed:
                self.on_rim_changed(rim_info)

    def _rim_texture(self, rim_img_path):
        cached = self._rim_textures.get(rim_img_path)
        if cached is None and os.path.exists(rim_img_path):
            try:
                cached = Gdk.Texture.new_from_file(Gio.File.new_for_path(rim_img_path))
            except Exception:
                cached = False
            self._rim_textures[rim_img_path] = cached
        return cached or None

    def _refresh_update_row(self):
        state = load_update_state()
        local = get_local_version()
        tag = state.get("tag")
        if tag and is_newer(local, tag):
            self._update_url = state.get("url")
            self.update_btn.set_label(f"Update to {tag}")
            self.update_btn.set_visible(True)
        else:
            self._update_url = None
            self.update_btn.set_visible(False)
        return False

    def _check_updates_bg(self):
        tag, url = check_latest()
        if tag:
            save_update_state(tag, url)
            GLib.idle_add(self._refresh_update_row)
        else:
            # Offline or error: retry every 15 min until one succeeds.
            GLib.timeout_add_seconds(900, self._retry_update_check)

    def _check_driver_update_bg(self):
        from fanalinux.core import driver_setup
        if not driver_setup.driver_module_present():
            return
        latest = driver_setup.latest_upstream_version()
        if driver_setup.is_upstream_newer(driver_setup.installed_version(), latest):
            self._ff_update_available = True

    def _retry_update_check(self):
        threading.Thread(target=self._check_updates_bg, daemon=True).start()
        return False

    def _launch_url(self, url):
        root = self.get_root()
        parent = root if isinstance(root, Gtk.Window) else None
        Gtk.show_uri_full(parent, url, Gdk.CURRENT_TIME)

    def _on_update_clicked(self, _btn):
        if self._update_url:
            self._launch_url(self._update_url)

    def _update_gh_icon(self):
        try:
            dark = Adw.StyleManager.get_default().get_dark()
        except Exception:
            dark = True
        name = "github-mark-white.svg" if dark else "github-mark.svg"
        try:
            tex = Gdk.Texture.new_from_file(
                Gio.File.new_for_path(os.path.join(RESOURCES_DIR, "icons", name)))
            self._gh_img.set_from_paintable(tex)
        except Exception:
            pass
        return False

    def _on_github_clicked(self, _btn):
        self._launch_url("https://github.com/DavideDonadio/fanalinux")

    def set_ff_driver(self, effects: list, has_wheel: bool = True, module_present: bool = False):
        """Show kernel FFB driver state: live effects if wheel present,
        otherwise module presence (functional check needs hardware)."""
        if getattr(self, "_ff_installing", False):
            self.ff_lbl.set_text("Installing…")
            return
        for cls in ("success", "error"):
            self.ff_lbl.remove_css_class(cls)
        update_ready = bool(module_present and getattr(self, "_ff_update_available", False))
        from fanalinux.core import driver_setup
        ver = driver_setup.installed_version() if module_present else None
        base = ver.split("-")[0] if ver else ""
        if effects:
            self.ff_lbl.set_text(f"Active (v{base})" if base else "Active")
            self.ff_lbl.add_css_class("success")
        elif has_wheel:
            self.ff_lbl.set_text("Missing — no force feedback")
            self.ff_lbl.add_css_class("error")
        elif module_present:
            self.ff_lbl.set_text(f"Installed (v{base})" if base else "Installed (unknown)")
            self.ff_lbl.add_css_class("success")
        else:
            self.ff_lbl.set_text("Not detected - FFB not available")
        if update_ready:
            self.ff_btn.set_label("Update Driver")
            self._ff_button_mode = "update"
            self.ff_btn.set_visible(True)
        elif not module_present:
            self.ff_btn.set_label("Install Driver")
            self._ff_button_mode = "install"
            self.ff_btn.set_visible(True)
        else:
            self.ff_btn.set_visible(False)

    def _on_install_driver_clicked(self, btn):
        from fanalinux.core import driver_setup
        update_mode = getattr(self, "_ff_button_mode", "install") == "update"
        if driver_setup.secure_boot_on():
            sb_note = ("\n\nSecure Boot is enabled: the module will install "
                       "but not load until you sign it or disable Secure Boot.")
        else:
            sb_note = ""
        if update_mode:
            title = "Update Kernel FFB Driver?"
            body = ("Removes the installed module, then clones, builds and installs "
                    f"the latest gotzl/hid-fanatecff via DKMS (needs administrator rights).{sb_note}"
                    "\n\nUnplug/replug the wheel afterwards.")
            action = "Update"
        else:
            title = "Install Kernel FFB Driver?"
            body = ("Clones gotzl/hid-fanatecff, builds it and installs the kernel module "
                    f"via DKMS (needs administrator rights), then reloads udev rules.{sb_note}"
                    "\n\nUnplug/replug the wheel afterwards.")
            action = "Install"
        # Parent must be the toplevel window, not this page.
        dlg = Adw.MessageDialog.new(self.get_root(), title, body)
        dlg.add_response("cancel", "Cancel")
        dlg.add_response("go", action)
        dlg.set_response_appearance("go", Adw.ResponseAppearance.SUGGESTED)
        dlg.set_default_response("cancel")
        dlg.set_close_response("cancel")
        dlg.connect("response", self._on_install_driver_response)
        dlg.present()

    def _on_install_driver_response(self, dlg, response):
        if response != "go":
            return
        self._ff_installing = True
        self.ff_btn.set_visible(False)
        self.ff_lbl.set_text("Installing…")
        threading.Thread(target=self._install_driver_worker, daemon=True).start()

    def _install_driver_worker(self):
        from fanalinux.core import driver_setup
        missing = driver_setup.missing_deps()
        if missing:
            GLib.idle_add(self._finish_driver_install, False,
                          "Missing build tools. Run:\n" + driver_setup.dep_install_hint())
            return
        update_mode = getattr(self, "_ff_button_mode", "install") == "update"
        ok, tail = driver_setup.run_install(update=update_mode)
        GLib.idle_add(self._finish_driver_install, ok, tail)

    def _finish_driver_install(self, ok, tail):
        from fanalinux.core import driver_setup
        driver_setup.invalidate_installed_version()
        self._ff_installing = False
        if ok:
            self._ff_update_available = False
            if self.on_toast_requested:
                self.on_toast_requested("FFB driver installed — unplug/replug the wheel")
        elif self.on_toast_requested:
            last = tail.splitlines()[-1] if tail else "unknown error"
            self.on_toast_requested(f"Driver install failed: {last}")

    @staticmethod
    def _set_fw_label(lbl: Gtk.Label, text: str, active: bool = False) -> None:
        lbl.set_text(text)
        if active:
            lbl.remove_css_class("dim-label")
            lbl.add_css_class("accent")
        else:
            lbl.remove_css_class("accent")
            lbl.add_css_class("dim-label")

    def _current_base_info(self, base_type=None) -> dict[str, str]:
        if base_type is None and self.device is not None:
            sys_info = getattr(self.device, "system_info", None)
            if isinstance(sys_info, dict):
                base_type = sys_info.get("base_type")
        pid = self.device.product_id if self.device else 0x0020
        return get_base_info(pid, base_type=base_type)

    def _update_base_thumbnail(self, base_info: dict[str, str]) -> None:
        img_path = os.path.join(RESOURCES_DIR, "bases", base_info.get("image", "csl_dd.png"))
        if img_path == self._base_img_path:
            return
        self._base_img_path = img_path
        if os.path.isfile(img_path):
            self.base_thumbnail.set_from_paintable(Gdk.Texture.new_from_file(Gio.File.new_for_path(img_path)))

    def _format_rim_subtitle(self) -> str:
        base_sub = self._rim_base_subtitle or ""
        if self._rim_detected and self._button_module:
            return f"{base_sub} · {self._button_module}"
        return base_sub

    def set_rim_detection(self, rim, driver_present: bool = True, fw_version=None) -> None:
        """Show the detected rim, or say so when detection failed.

        Mapped art: follow the wire (dropdown, image, dial).
        Known but unmapped: name from the base, configured image kept.
        Nothing/Unknown: warning state, never a silent substitution."""
        type_id = getattr(rim, "type_id", -1) if rim is not None else -1
        if type_id in RIM_ART:
            self._rim_detected = True
            self._rim_base_subtitle = f"Detected — reported by base (ID 0x{type_id:02X})"
            self.rim_row.set_title(rim.name)
            self.rim_row.set_subtitle(self._format_rim_subtitle())
            self._set_rim_badge("Detected")
            if fw_version:
                self._set_fw_label(self.rim_fw_lbl, fw_version, active=True)
            else:
                self._set_fw_label(
                    self.rim_fw_lbl,
                    "Requires driver 0.3.0+" if driver_present else "Not available",
                    active=False,
                )
            for i, r in enumerate(KNOWN_RIMS):
                if r["id"] == RIM_ART[type_id] and i != self._applied_rim_idx:
                    self._applied_rim_idx = i
                    self._apply_detected_rim(i)
                    break
        elif rim is not None and type_id != -1:
            self._rim_detected = True
            self._rim_base_subtitle = "Detected, no render yet — showing configured image."
            self.rim_row.set_title(rim.name)
            self.rim_row.set_subtitle(self._format_rim_subtitle())
            self._set_rim_badge("Detected")
            if fw_version:
                self._set_fw_label(self.rim_fw_lbl, fw_version, active=True)
            else:
                self._set_fw_label(
                    self.rim_fw_lbl,
                    "Requires driver 0.3.0+" if driver_present else "Not available",
                    active=False,
                )
        else:
            self._rim_detected = False
            self._rim_base_subtitle = "Check the rim connection — showing configured render."
            self.rim_row.set_title("Steering rim not detected")
            self.rim_row.set_subtitle(self._rim_base_subtitle)
            self._set_rim_badge("Requires FFB driver" if not driver_present else "Not detected")
            self._set_fw_label(self.rim_fw_lbl, "—", active=False)

    def _set_rim_badge(self, text: str) -> None:
        needs_driver = text == "Requires FFB driver"
        detected = text == "Detected"
        if detected:
            self.rim_dot.remove_css_class("status-dot-offline")
            self.rim_dot.remove_css_class("status-dot-warning")
            self.rim_dot.add_css_class("status-dot-online")
            self.rim_badge.set_text(text)
            self.rim_badge.remove_css_class("error")
            self.rim_badge.remove_css_class("warning")
            self.rim_badge.add_css_class("success")
        elif needs_driver:
            self.rim_dot.remove_css_class("status-dot-online")
            self.rim_dot.remove_css_class("status-dot-offline")
            self.rim_dot.add_css_class("status-dot-warning")
            self.rim_badge.set_text(text)
            self.rim_badge.remove_css_class("error")
            self.rim_badge.remove_css_class("success")
            self.rim_badge.add_css_class("warning")
        else:
            self.rim_dot.remove_css_class("status-dot-online")
            self.rim_dot.remove_css_class("status-dot-warning")
            self.rim_dot.add_css_class("status-dot-offline")
            self.rim_badge.set_text(text)
            self.rim_badge.remove_css_class("success")
            self.rim_badge.remove_css_class("warning")
            self.rim_badge.add_css_class("error")

    def set_pedals(self, product_id: int | None):
        """Show the standalone USB pedal set, or hide the row when none is plugged in."""
        if product_id == self._pedal_pid:
            return
        self._pedal_pid = product_id
        if product_id is None:
            self.pedal_row.set_visible(False)
            return
        self.pedal_row.set_title(f"Fanatec {PEDAL_SETS.get(product_id, 'USB Pedals')}")
        self.pedal_row.set_subtitle(f"Vendor ID: 0x0EB7 | Product ID: 0x{product_id:04X} | USB Pedals")
        image = os.path.join(RESOURCES_DIR, "pedals", PEDAL_IMAGES.get(product_id, ""))
        if os.path.isfile(image):
            self.pedal_thumbnail.set_from_paintable(Gdk.Texture.new_from_file(Gio.File.new_for_path(image)))
            self.pedal_thumbnail.set_pixel_size(112)
        else:
            self.pedal_thumbnail.set_from_icon_name("input-gaming-symbolic")
            self.pedal_thumbnail.set_pixel_size(64)
        self.pedal_row.set_visible(True)

    def _set_cap_pill(self, lbl: Gtk.Label, text: str, active_class: str | None) -> None:
        lbl.set_text(text)
        for cls in ("hw-pill-boost", "hw-pill-fullforce", "hw-pill-inactive"):
            lbl.remove_css_class(cls)
        lbl.add_css_class(active_class or "hw-pill-inactive")

    def set_system_info(self, info: dict | None, is_online: bool) -> None:
        """Populate base, motor, and wireless QR firmware labels and capability pills."""
        if not is_online:
            self._button_module = None
            self._set_fw_label(self.base_fw_lbl, "—", active=False)
            self._set_fw_label(self.motor_fw_lbl, "—", active=False)
            self._set_fw_label(self.wqr_fw_lbl, "—", active=False)
            self.caps_box.set_visible(False)
            return

        info = info or {}
        base_fw = info.get("base_fw")
        motor_fw = info.get("motor_fw")
        wqr_fw = info.get("wqr_fw")
        self._set_fw_label(self.base_fw_lbl, base_fw or "Not available", active=bool(base_fw))
        self._set_fw_label(self.motor_fw_lbl, motor_fw or "Not available", active=bool(motor_fw))
        self._set_fw_label(self.wqr_fw_lbl, wqr_fw or "Not available", active=bool(wqr_fw))

        self._button_module = info.get("button_module") or None
        if self._rim_detected and self._rim_base_subtitle:
            self.rim_row.set_subtitle(self._format_rim_subtitle())

        has_sys = bool(base_fw)
        self.caps_box.set_visible(has_sys)
        base_type = info.get("base_type")
        if base_type is not None:
            base_info = self._current_base_info(base_type=base_type)
            self.status_row.set_title(base_info["name"])
            self._update_base_thumbnail(base_info)
        if has_sys:
            boost_on = bool(info.get("boost_kit"))
            ff_on = bool(info.get("fullforce"))
            self._set_cap_pill(
                self.boost_badge,
                "Boost Kit · Active" if boost_on else "Boost Kit · Off",
                "hw-pill-boost" if boost_on else None,
            )
            self._set_cap_pill(
                self.fullforce_badge,
                "FullForce · Supported" if ff_on else "FullForce · Off",
                "hw-pill-fullforce" if ff_on else None,
            )

    def set_connection_status(self, is_online: bool):
        """Update hardware status badge and cards based on connection state."""
        if is_online:
            self.status_dot.remove_css_class("status-dot-offline")
            self.status_dot.add_css_class("status-dot-online")
            self.conn_badge.set_text("Online")
            self.conn_badge.remove_css_class("error")
            self.conn_badge.add_css_class("success")
            base_info = self._current_base_info()
            self.status_row.set_title(base_info["name"])
            self._update_base_thumbnail(base_info)
            pid_hex = f"0x{self.device.product_id:04X}" if self.device else "0x0020"
            self.status_row.set_subtitle(f"Vendor ID: 0x0EB7 | Product ID: {pid_hex} | PC Mode (Red)")
            self.rim_row.set_subtitle(self.current_rim_info["subtitle"])
            self._set_fw_label(self.base_fw_lbl, "Not available", active=False)
            self._set_fw_label(self.motor_fw_lbl, "Not available", active=False)
            self._set_fw_label(self.wqr_fw_lbl, "Not available", active=False)
        else:
            self._button_module = None
            self._rim_detected = False
            self.status_dot.remove_css_class("status-dot-online")
            self.status_dot.add_css_class("status-dot-offline")
            self.conn_badge.set_text("Disconnected")
            self.conn_badge.remove_css_class("success")
            self.conn_badge.add_css_class("error")
            base_info = self._current_base_info()
            self.status_row.set_title(base_info["name"])
            self._update_base_thumbnail(base_info)
            self.status_row.set_subtitle("Hardware disconnected — connect USB or power on wheelbase")
            self.rim_row.set_subtitle("No steering wheel rim detected")
            self._set_fw_label(self.base_fw_lbl, "—", active=False)
            self._set_fw_label(self.motor_fw_lbl, "—", active=False)
            self._set_fw_label(self.wqr_fw_lbl, "—", active=False)
            self._set_fw_label(self.rim_fw_lbl, "—", active=False)
            self.caps_box.set_visible(False)
            # Reset live input gauges
            self.update_steering(0.0, 32768)
            self.update_throttle(0.0)
            self.update_brake(0.0)
            self.update_clutch(0.0)
            for btn_id, chip in self._button_chips.items():
                chip.remove_css_class("active")

    def update_steering(self, norm_val: float, raw_val: int):
        active_sen = getattr(self.device, "active_sen", 900)
        max_deg = (active_sen / 2.0) if active_sen > 0 else 450.0
        deg = norm_val * max_deg
        frac = (norm_val + 1.0) / 2.0
        GLib.idle_add(self._apply_steering, deg, frac)

    def _apply_steering(self, deg, frac):
        self.steer_label.set_text(f"{deg:+.1f}°")
        self.steer_bar.set_fraction(max(0.0, min(1.0, frac)))

    def update_throttle(self, val: float):
        GLib.idle_add(self._apply_throttle, val)

    def _apply_throttle(self, val):
        self.throttle_bar.set_fraction(val)
        self.throttle_label.set_text(f"{int(val * 100)}%")

    def update_brake(self, val: float):
        GLib.idle_add(self._apply_brake, val)

    def _apply_brake(self, val):
        self.brake_bar.set_fraction(val)
        self.brake_label.set_text(f"{int(val * 100)}%")

    def update_clutch(self, val: float):
        GLib.idle_add(self._apply_clutch, val)

    def _apply_clutch(self, val):
        self.clutch_bar.set_fraction(val)
        self.clutch_label.set_text(f"{int(val * 100)}%")

    def update_button(self, btn_id, is_pressed: bool):
        GLib.idle_add(self._apply_button, btn_id, is_pressed)

    def _apply_button(self, btn_id, is_pressed: bool):
        if btn_id not in self._button_chips:
            # Auto-expand chip dynamically if an accessory button is pressed beyond configured count
            if isinstance(btn_id, int) and 1 <= btn_id <= 64:
                self._create_and_add_chip(btn_id, f"B{btn_id:02d}")
            else:
                return

        chip = self._button_chips[btn_id]
        if is_pressed:
            chip.add_css_class("active")
        else:
            chip.remove_css_class("active")
