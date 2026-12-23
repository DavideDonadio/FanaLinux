"""Regression tests for tuning -> hardware register encoding.

Hardware-free: captures report buffers instead of writing to hidraw.
Locks in the SEN mapping matching hid-fanatecff (hid-ftecff-tuning.c):
DD bases: raw = (deg // 10 - 127) & 0xFF, AUT (2530) = 0x7E (126).
Belt bases: raw = deg // 10, AUT (1090) = 109.
"""

import sys
import unittest
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from fanalinux.core.device import FanatecBase
from fanalinux.core.protocol import TUNING_REGISTERS
from fanalinux.core.tuning import TUNING_METADATA, TuningProfile


def capture_full_buffer(dev, profile):
    """Run apply_tuning_profile with a stubbed transport, return the 64-byte tuning buffer."""
    bufs = []
    dev.write_report = lambda data: bufs.append(list(data)) or len(data)
    dev.apply_tuning_profile(profile)
    full = [b for b in bufs if len(b) == 64 and b[:3] == [0xFF, 0x03, 0x00]]
    assert len(full) == 1, f"expected one full tuning buffer, got {len(bufs)}"
    return full[0]


def reg(buf, name):
    return buf[TUNING_REGISTERS[name] + 1]


class TestTuningTransfer(unittest.TestCase):
    def setUp(self):
        self.dev = FanatecBase()

    def sen_byte(self, sen):
        return reg(capture_full_buffer(self.dev, TuningProfile(slot=1, sen=sen)), "SEN")

    def test_sen_encoding(self):
        # raw = deg // 10 - 127 (mod 256); verified against wheel OLED + lock-to-lock turns
        self.assertEqual(self.sen_byte(900), 219)
        self.assertEqual(self.sen_byte(540), 183)
        self.assertEqual(self.sen_byte(360), 165)
        self.assertEqual(self.sen_byte(2520), 125)
        self.assertEqual(self.sen_byte(90), 138)

    def test_sen_auto_code(self):
        self.assertEqual(self.sen_byte(0), 0x7E)
        self.assertTrue(self.dev.sen_auto)
        self.assertEqual(self.sen_byte(900), 219)
        self.assertFalse(self.dev.sen_auto)

    def test_belt_base_sen_encoding(self):
        from fanalinux.core.protocol import PID_CLUBSPORT_V25
        belt = FanatecBase(product_id=PID_CLUBSPORT_V25)
        self.assertEqual(reg(capture_full_buffer(belt, TuningProfile(slot=1, sen=0)), "SEN"), 109)
        self.assertEqual(reg(capture_full_buffer(belt, TuningProfile(slot=1, sen=900)), "SEN"), 90)
        self.assertEqual(reg(capture_full_buffer(belt, TuningProfile(slot=1, sen=1080)), "SEN"), 108)

    def test_passthrough_registers(self):
        buf = capture_full_buffer(self.dev, TuningProfile(slot=1, ff=50, ndp=70, bli=50, fei=50, ful=50))
        self.assertEqual(reg(buf, "FF"), 50)
        self.assertEqual(reg(buf, "NDP"), 70)
        self.assertEqual(reg(buf, "BLI"), 50)
        self.assertEqual(reg(buf, "FEI"), 50)
        self.assertEqual(reg(buf, "FUL"), 50)
        self.assertEqual(reg(buf, "MPS"), 3)
        self.assertEqual(reg(buf, "ACP"), 1)

        buf2 = capture_full_buffer(self.dev, TuningProfile(slot=1, mps=2, acp=4))
        self.assertEqual(buf2[0x13], 2)  # MPS write offset
        self.assertEqual(buf2[0x14], 4)  # ACP write offset

    def test_scaled_registers(self):
        buf = capture_full_buffer(self.dev, TuningProfile(slot=1, for_mult=60, spr_mult=70, dpr_mult=80, sho=100))
        self.assertEqual(reg(buf, "FOR"), 6)
        self.assertEqual(reg(buf, "SPR"), 7)
        self.assertEqual(reg(buf, "DPR"), 8)
        self.assertEqual(reg(buf, "SHO"), 10)

    def test_slot_byte(self):
        buf = capture_full_buffer(self.dev, TuningProfile(slot=1))
        self.assertEqual(reg(buf, "SLOT"), 1)


class TestOfficialDefaults(unittest.TestCase):
    """Dataclass, UI metadata and shipped preset agree on official Fanatec defaults."""
    def test_metadata_matches_dataclass(self):
        prof = TuningProfile()
        for m in TUNING_METADATA:
            if "default" in m:
                self.assertEqual(getattr(prof, m["id"]), m["default"], m["id"])

    def test_official_fanatec_values(self):
        prof = TuningProfile()
        self.assertEqual((prof.sen, prof.ndp, prof.nfr, prof.int_filter, prof.bli), (0, 50, 0, 11, 0))
        self.assertEqual((prof.ff, prof.fei, prof.brf, prof.ful), (100, 100, 50, 100))
        self.assertEqual((prof.for_mult, prof.spr_mult, prof.dpr_mult), (100, 100, 100))

    def test_default_profile_encodes_official_values(self):
        from fanalinux.core.device import FanatecBase
        dev = FanatecBase()
        buf = capture_full_buffer(dev, TuningProfile(slot=1))
        self.assertEqual(reg(buf, "SEN"), 0x7E)  # AUT (2530)
        self.assertEqual(reg(buf, "NDP"), 50)
        self.assertEqual(reg(buf, "INT"), 11)
        self.assertEqual(reg(buf, "FUL"), 100)

    def test_every_builtin_game_has_tuned_factory_preset_and_incremental_seeding(self):
        import tempfile
        from unittest.mock import patch
        from fanalinux.core import presets
        from fanalinux.core.detector import BUILTIN_GAMES

        for game in BUILTIN_GAMES:
            dp = game["default_preset"]
            self.assertIn(dp, presets.DEFAULT_FACTORY_PRESETS, game["id"])
            self.assertNotEqual(dp, "Default", game["id"])

        # Legacy empty .seeded marker must seed newly added presets without resurrecting deleted legacy ones
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp) / "presets"
            pdir.mkdir()
            (pdir / ".seeded").touch()
            with patch.object(presets, "PRESETS_DIR", pdir), patch.object(presets, "OLD_PRESETS_DIR", Path(tmp) / "old"):
                presets.init_default_presets()
                self.assertTrue((pdir / "Default.json").exists())
                self.assertTrue((pdir / "LMU - rFactor 2.json").exists())
                self.assertTrue((pdir / "iRacing.json").exists())
                self.assertTrue((pdir / "Trucking.json").exists())
                # Deleted legacy preset stays deleted
                self.assertFalse((pdir / "Drift.json").exists())


if __name__ == "__main__":
    unittest.main()
