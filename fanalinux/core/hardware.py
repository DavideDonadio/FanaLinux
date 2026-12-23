"""
Hardware Profile Detection & Management for Fanatec Wheelbases and Steering Wheels.
Handles auto-detection from USB Vendor/Product IDs and user-selected rim hardware.
"""

import logging
import os
from dataclasses import asdict, dataclass

from fanalinux.core.persistence import load_json_dict, save_json_dict

logger = logging.getLogger("fanalinux.hardware")

CONFIG_PATH = os.path.expanduser("~/.config/fanalinux/hardware.json")

# Known Wheelbases by USB Product ID (Vendor ID always 0x0EB7)
KNOWN_BASES: dict[int, dict[str, str]] = {
    0x0020: {
        "name": "Fanatec CSL DD",
        "desc": "Direct Drive Wheel Base (PC Mode, Red LED)",
        "image": "csl_dd.png",
    },
    0x0021: {
        "name": "Fanatec Gran Turismo DD Pro",
        "desc": "Direct Drive Wheel Base (PC Mode, Red LED)",
        "image": "dd_pro.png",
    },
    0x0006: {
        "name": "Fanatec Podium Wheel Base DD1",
        "desc": "Direct Drive Wheel Base (High-Torque)",
        "image": "dd1.png",
    },
    0x0007: {
        "name": "Fanatec Podium Wheel Base DD2",
        "desc": "Direct Drive Wheel Base (High-Torque)",
        "image": "dd2.png",
    },
    # Belt-driven bases (V2/V2.5/CSL Elite) are out of scope: direct-drive
    # only, per README. Unknown PIDs fall back to the generic entry.
}

# Direct-Drive base info keyed by 0xFF 0x08 byte[2] (distinguishes bases
# sharing USB PID 0x0020 such as CSL DD, GT DD Pro, ClubSport DD/DD+).
KNOWN_BASE_TYPES: dict[int, dict[str, str]] = {
    6: {"name": "Fanatec Podium Wheel Base DD1", "desc": "Direct Drive Wheel Base (High-Torque)", "image": "dd1.png"},
    7: {"name": "Fanatec Podium Wheel Base DD1 PS4", "desc": "Direct Drive Wheel Base (High-Torque)", "image": "dd1.png"},
    8: {"name": "Fanatec Podium Wheel Base DD2", "desc": "Direct Drive Wheel Base (High-Torque)", "image": "dd2.png"},
    9: {"name": "Fanatec Gran Turismo DD Pro", "desc": "Direct Drive Wheel Base (PC Mode, Red LED)", "image": "dd_pro.png"},
    10: {"name": "Fanatec CSL DD", "desc": "Direct Drive Wheel Base (PC Mode, Red LED)", "image": "csl_dd.png"},
    11: {"name": "Fanatec ClubSport DD", "desc": "Direct Drive Wheel Base (12 Nm)", "image": "csl_dd.png"},
    12: {"name": "Fanatec ClubSport DD+", "desc": "Direct Drive Wheel Base (15 Nm)", "image": "csl_dd.png"},
    13: {"name": "Fanatec Podium DD", "desc": "Direct Drive Wheel Base (High-Torque)", "image": "dd1.png"},
    14: {"name": "Fanatec Podium DD+", "desc": "Direct Drive Wheel Base (High-Torque)", "image": "dd2.png"},
}

# Known Steering Wheel Rims with Dedicated Image Assets
KNOWN_RIMS = [
    {
        "id": "formula_v2",
        "name": "ClubSport Steering Wheel F1 Esports V2 / Formula V2",
        "subtitle": "ClubSport Steering Wheel F1 Esports V2 (Alcantara, RevLEDs)",
        "image": "formula_v2.png",
        "active_buttons": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 22, 25, 26, 28],
        "button_count": 16,
        "has_dpad": True,
    },
    {
        "id": "formula_v25",
        "name": "ClubSport Steering Wheel Formula V2.5",
        "subtitle": "ClubSport Steering Wheel Formula V2.5 (15 Multi-Color LEDs)",
        "image": "formula_v25.png",
        "button_count": 28,
        "has_dpad": True,
    },
    {
        "id": "formula_v25x",
        "name": "ClubSport Steering Wheel Formula V2.5 X",
        "subtitle": "ClubSport Steering Wheel Formula V2.5 X (Alcantara Grips)",
        "image": "formula_v25x.png",
        "button_count": 28,
        "has_dpad": True,
    },
    {
        "id": "formula_v3",
        "name": "ClubSport Steering Wheel Formula V3",
        "subtitle": "ClubSport Steering Wheel Formula V3 (2.7\" OLED, Magnetic Paddles)",
        "image": "formula_v3.png",
        "button_count": 28,
        "has_dpad": True,
    },
    {
        "id": "mclaren_gt3",
        "name": "CSL Elite Steering Wheel McLaren GT3 V2",
        "subtitle": "CSL Elite Steering Wheel McLaren GT3 V2 (Dual Clutch)",
        "image": "mclaren_gt3.png",
        "button_count": 20,
        "has_dpad": True,
    },
    {
        "id": "csl_gt3",
        "name": "CSL Steering Wheel GT3",
        "subtitle": "CSL Steering Wheel GT3 (Dual Analog Clutches)",
        "image": "csl_gt3.png",
        "button_count": 18,
        "has_dpad": True,
    },
    {
        "id": "bmw_gt3",
        "name": "Podium Steering Wheel BMW M4 GT3",
        "subtitle": "Podium Steering Wheel BMW M4 GT3 (Carbon Chassis)",
        "image": "bmw_gt3.png",
        "button_count": 24,
        "has_dpad": True,
    },
    {
        "id": "porsche_gt3",
        "name": "Podium Steering Wheel Porsche 911 GT3 R",
        "subtitle": "Podium Steering Wheel Porsche 911 GT3 R (Leather)",
        "image": "porsche_gt3.png",
        "button_count": 24,
        "has_dpad": True,
    },
    {
        "id": "porsche_vision_gt",
        "name": "CSL Elite Steering Wheel Porsche Vision GT",
        "subtitle": "CSL Elite Steering Wheel Porsche Vision GT (Concept Livery)",
        "image": "porsche_vision_gt.png",
        "button_count": 20,
        "has_dpad": True,
    },
    {
        "id": "endurance_gt3",
        "name": "Podium Steering Wheel GT3 Endurance",
        "subtitle": "Podium Steering Wheel GT3 Endurance (Button Module Endurance)",
        "image": "endurance_gt3.png",
        "button_count": 24,
        "has_dpad": True,
    },
    {
        "id": "csl_wrc",
        "name": "CSL Elite Steering Wheel WRC",
        "subtitle": "CSL Elite Steering Wheel WRC (Alcantara, Orange Accents)",
        "image": "csl_wrc.png",
        "button_count": 12,
        "has_dpad": True,
    },
    {
        "id": "csl_p1_v2",
        "name": "CSL Steering Wheel P1 V2",
        "subtitle": "CSL Steering Wheel P1 V2 (RevStrips, Lightweight)",
        "image": "csl_p1_v2.png",
        "button_count": 12,
        "has_dpad": True,
    },
    {
        "id": "round_rs",
        "name": "ClubSport Steering Wheel RS (Round)",
        "subtitle": "ClubSport Steering Wheel RS (Leather, RevLEDs)",
        "image": "round_rs.png",
        "button_count": 16,
        "has_dpad": True,
    },
    {
        "id": "drift_v2",
        "name": "ClubSport Steering Wheel Drift V2",
        "subtitle": "ClubSport Steering Wheel Drift V2 (Deep Dish Leather)",
        "image": "drift_v2.png",
        "button_count": 16,
        "has_dpad": True,
    },
    {
        "id": "sparco_gt",
        "name": "ClubSport Steering Wheel SPARCO® GT",
        "subtitle": "ClubSport Steering Wheel SPARCO® GT (Official Sparco Suede)",
        "image": "sparco_gt.png",
        "button_count": 16,
        "has_dpad": True,
    },
    {
        "id": "mclaren_v1",
        "name": "CSL Elite Steering Wheel McLaren GT3 V1",
        "subtitle": "CSL Elite Steering Wheel McLaren GT3 V1 (OLED Display)",
        "image": "mclaren_v1.png",
        "button_count": 20,
        "has_dpad": True,
    },
    {
        "id": "bentley",
        "name": "Podium Steering Wheel Bentley GT3",
        "subtitle": "Podium Steering Wheel Bentley GT3 (Self-Levelling Display)",
        "image": "bentley.png",
        "button_count": 24,
        "has_dpad": True,
    },
    {
        "id": "dd_gtx",
        "name": "Gran Turismo DD Extreme Steering Wheel",
        "subtitle": "Gran Turismo DD Extreme Steering Wheel (OLED Display)",
        "image": "dd_gtx.png",
        "button_count": 20,
        "has_dpad": True,
    },
    {
        "id": "rs",
        "name": "ClubSport Steering Wheel RS",
        "subtitle": "ClubSport Steering Wheel RS (7-Segment Display)",
        "image": "rs.png",
        "button_count": 16,
        "has_dpad": True,
    },
    {
        "id": "uhub_v2",
        "name": "ClubSport Universal Hub V2",
        "subtitle": "ClubSport Universal Hub V2 (Modular Display Unit)",
        "image": "uhub_v2.png",
        "button_count": 16,
        "has_dpad": True,
    },
    {
        "id": "bmw_m3_gt2",
        "name": "ClubSport Steering Wheel BMW M3 GT2",
        "subtitle": "ClubSport Steering Wheel BMW M3 GT2 (Alcantara, RevLEDs)",
        "image": "bmw_m3_gt2.png",
        "button_count": 16,
        "has_dpad": True,
    },
    {
        "id": "bmw_v2",
        "name": "ClubSport Steering Wheel BMW GT2 V2",
        "subtitle": "ClubSport Steering Wheel BMW GT2 V2 (3-Digit Display)",
        "image": "bmw_v2.png",
        "button_count": 16,
        "has_dpad": True,
    },
    {
        # Art shows the V2 unit standing in for the V1 hub (near-identical).
        "id": "csl_uhub",
        "name": "CSL Universal Hub",
        "subtitle": "CSL Universal Hub (No Display, Base Indicators)",
        "image": "csl_uhub.png",
        "button_count": 12,
        "has_dpad": True,
    },
]


@dataclass
class HardwareConfig:
    rim_id: str = "formula_v2"


def load_hardware_config() -> HardwareConfig:
    """Load hardware configuration from ~/.config/fanalinux/hardware.json."""
    data = load_json_dict(CONFIG_PATH)
    if data is not None:
        try:
            return HardwareConfig(**data)
        except Exception as e:
            logger.warning(f"Could not parse hardware config: {e}")
    return HardwareConfig(rim_id="formula_v2")


def save_hardware_config(config: HardwareConfig):
    """Save hardware configuration to ~/.config/fanalinux/hardware.json."""
    if save_json_dict(CONFIG_PATH, asdict(config)):
        logger.info(f"Saved hardware config: rim_id={config.rim_id}")


def get_base_info(product_id: int, base_type: int | None = None) -> dict[str, str]:
    """Retrieve wheelbase model name and image by system-report base_type or USB PID."""
    if base_type is not None and base_type in KNOWN_BASE_TYPES:
        return KNOWN_BASE_TYPES[base_type]
    return KNOWN_BASES.get(product_id, {
        "name": f"Fanatec Wheelbase (PID 0x{product_id:04X})",
        "desc": f"USB Product ID: 0x{product_id:04X}",
        "image": "csl_dd.png",
    })


def get_rim_info(rim_id: str) -> dict[str, str]:
    """Retrieve steering wheel rim details by rim ID."""
    for rim in KNOWN_RIMS:
        if rim["id"] == rim_id:
            return rim
    return KNOWN_RIMS[0]
