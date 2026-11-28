"""Packaging, udev, install/uninstall, and Nix audit fix tests."""

import re
import subprocess
import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))
UDEV_DIR = PROJECT_ROOT / "udev"


class TestUdevRules(unittest.TestCase):
    def test_main_rule_renamed_before_seat_late(self):
        self.assertFalse((UDEV_DIR / "99-fanatec-fanalinux.rules").exists())
        self.assertTrue((UDEV_DIR / "70-fanatec-fanalinux.rules").exists())

    def test_all_uaccess_rules_have_prefix_before_73(self):
        rules_files = sorted(UDEV_DIR.glob("*.rules"))
        self.assertGreaterEqual(len(rules_files), 2)
        for rule_file in rules_files:
            match = re.match(r"^(\d+)-", rule_file.name)
            self.assertIsNotNone(match, f"Missing numeric prefix on {rule_file.name}")
            prefix = int(match.group(1))
            if 'TAG+="uaccess"' in rule_file.read_text():
                self.assertLess(
                    prefix,
                    73,
                    f"{rule_file.name} must run before 73-seat-late.rules",
                )

    def test_autosuspend_rule_targets_usb_device_node(self):
        text = (UDEV_DIR / "70-fanatec-fanalinux.rules").read_text()
        expected = (
            'ACTION=="add", SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", '
            'ATTR{idVendor}=="0eb7", ATTR{power/control}="on"'
        )
        self.assertIn(expected, text)
        self.assertNotIn("0666", text)

    def test_pedal_rules_cover_all_supported_usb_pedal_pids(self):
        pedals_src = (PROJECT_ROOT / "fanalinux" / "core" / "pedals.py").read_text()
        match = re.search(r"PEDAL_SETS\s*=\s*\{([^}]+)\}", pedals_src, re.DOTALL)
        self.assertIsNotNone(match, "PEDAL_SETS not found in pedals.py")
        expected_pids = [
            f"{int(pid, 16):04x}" for pid in re.findall(r"0x([0-9a-fA-F]+)\s*:", match.group(1))
        ]
        self.assertEqual(set(expected_pids), {"183b", "6204", "6205", "6206"})
        text = (UDEV_DIR / "70-fanalinux-pedals.rules").read_text()
        for pid_hex in expected_pids:
            self.assertIn(
                pid_hex,
                text.lower(),
                f"Pedal PID {pid_hex} missing from 70-fanalinux-pedals.rules",
            )


class TestShellScripts(unittest.TestCase):
    def test_install_and_uninstall_bash_syntax(self):
        for script_name in ("install.sh", "uninstall.sh"):
            script = PROJECT_ROOT / script_name
            proc = subprocess.run(
                ["bash", "-n", str(script)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"bash -n failed for {script_name}: {proc.stderr}",
            )

    def test_install_updates_70_rule_and_cleans_legacy_99(self):
        text = (PROJECT_ROOT / "install.sh").read_text()
        self.assertIn("udev/70-fanatec-fanalinux.rules", text)
        self.assertIn("/etc/udev/rules.d/70-fanatec-fanalinux.rules", text)
        self.assertIn("/etc/udev/rules.d/99-fanatec-fanalinux.rules", text)
        self.assertIn('cmp -s "$UDEV_RULE_SRC" "$UDEV_TARGET"', text)
        self.assertIn('rm -f "$UDEV_LEGACY"', text)

    def test_uninstall_removes_both_70_and_legacy_99_rules(self):
        text = (PROJECT_ROOT / "uninstall.sh").read_text()
        self.assertIn("/etc/udev/rules.d/70-fanatec-fanalinux.rules", text)
        self.assertIn("/etc/udev/rules.d/99-fanatec-fanalinux.rules", text)


class TestNixPackaging(unittest.TestCase):
    def test_package_nix_udev_and_python_runtime_deps(self):
        text = (PROJECT_ROOT / "nix" / "package.nix").read_text()
        self.assertIn(
            "install -Dm444 udev/70-fanatec-fanalinux.rules "
            "$out/lib/udev/rules.d/70-fanatec-fanalinux.rules",
            text,
        )
        self.assertNotIn("99-fanatec-fanalinux.rules", text)
        for dep in ("pyzmq", "flatbuffers"):
            self.assertIn(dep, text)
        self.assertIn("pythonRemoveDeps", text)
        for removed in ("isimotor-pulse-types", "isimotor-pulse-client"):
            self.assertIn(f'"{removed}"', text)

    def test_docs_reference_70_rule_not_99(self):
        nix_doc = (PROJECT_ROOT / "docs" / "NIX.md").read_text()
        self.assertIn("udev/70-fanatec-fanalinux.rules", nix_doc)
        self.assertNotIn("99-fanatec-fanalinux.rules", nix_doc)


if __name__ == "__main__":
    unittest.main()
