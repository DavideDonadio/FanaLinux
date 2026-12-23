"""
EA Sports / Codemasters F1 Series Telemetry Client for Linux.
Connects via Codemasters F1 UDP protocol (port 20777).
Compatible with F1 2018 through F1 25.
"""

import logging
import struct
from collections.abc import Callable

from fanalinux.core.telemetry.base import PACKET_IGNORED, UdpTelemetryClient

logger = logging.getLogger("fanalinux.telemetry.f1")


class F1Telemetry(UdpTelemetryClient):
    UDP_IP = "127.0.0.1"
    UDP_PORT = 20777
    STREAM_LABEL = "F1"
    MIN_PACKET_SIZE = 21

    # Packet IDs
    PACKET_ID_CAR_TELEMETRY = 6
    PACKET_ID_CAR_STATUS = 7

    def __init__(self,
                 on_telemetry: Callable | None = None,
                 on_car_detected: Callable[[str], None] | None = None,
                 default_max_rpm: int = 13500,
                 port: int = 20777):
        super().__init__(on_telemetry=on_telemetry,
                         on_car_detected=on_car_detected,
                         default_max_rpm=default_max_rpm)
        self.UDP_PORT = port

    def process_packet(self, data: bytes):
        """Parse F1 UDP packet header and route payload."""
        try:
            # Common Header:
            # H: m_packetFormat (e.g. 2020..2024)
            # B: m_gameYear (in 2023+) or m_gameMajorVersion
            # B: m_gameMajorVersion / m_gameMinorVersion
            # B: m_gameMinorVersion / m_packetVersion
            # B: m_packetVersion
            # B: m_packetId (byte 5 or 6 depending on header format)
            packet_format = struct.unpack_from("<H", data, 0)[0]
            if packet_format < 2018 or packet_format > 2030:
                return False

            # Header layout by F1 format year:
            # - 2023+: 29 bytes (packet_id @ 6, player_car_index @ 27, 22 cars)
            # - 2020..2022: 24 bytes (packet_id @ 5, player_car_index @ 22, 22 cars)
            # - 2019: 23 bytes (packet_id @ 5, player_car_index @ 22, 20 cars)
            # - 2018: 21 bytes (packet_id @ 3, player_car_index @ 20, 20 cars)
            if packet_format >= 2023:
                header_size = 29
                packet_id_off = 6
                player_idx_off = 27
                num_cars = 22
            elif packet_format >= 2020:
                header_size = 24
                packet_id_off = 5
                player_idx_off = 22
                num_cars = 22
            elif packet_format == 2019:
                header_size = 23
                packet_id_off = 5
                player_idx_off = 22
                num_cars = 20
            else:  # 2018
                header_size = 21
                packet_id_off = 3
                player_idx_off = 20
                num_cars = 20

            if len(data) < header_size:
                return False

            packet_id = data[packet_id_off]
            player_car_index = data[player_idx_off]
            if player_car_index >= num_cars:
                player_car_index = 0

            # Packet 6: Car Telemetry
            if packet_id == self.PACKET_ID_CAR_TELEMETRY:
                # Per-year CarTelemetryData entry stride:
                # 2018: 53B (or 66B float layout), 2019: 66B, 2020: 58B, 2021+: 60B
                remaining = len(data) - header_size
                min_entry = 53 if packet_format == 2018 else (58 if packet_format == 2020 else 60)
                entry_size = max(min_entry, remaining // num_cars)
                offset = header_size + (player_car_index * entry_size)
                if packet_format == 2018 and entry_size < 58:
                    if len(data) >= offset + 9:
                        speed_kmh = float(struct.unpack_from("<H", data, offset)[0])
                        steer = float(struct.unpack_from("<b", data, offset + 3)[0]) / 100.0
                        gear = int(struct.unpack_from("<b", data, offset + 6)[0])
                        engine_rpm = int(struct.unpack_from("<H", data, offset + 7)[0])
                        self._dispatch_telemetry(
                            rpm=engine_rpm,
                            gear=gear,
                            speed_kmh=speed_kmh,
                            abs_active=False,
                            tc_active=False,
                            steer_angle=steer
                        )
                        return True
                    return False

                if len(data) >= offset + 18:
                    speed_kmh = float(struct.unpack_from("<H", data, offset)[0])
                    # offset + 2: throttle (f, 4 bytes)
                    steer = float(struct.unpack_from("<f", data, offset + 6)[0])
                    # offset + 10: brake (f, 4 bytes)
                    # offset + 14: clutch (uint8)
                    # offset + 15: gear (int8)
                    gear = int(struct.unpack_from("<b", data, offset + 15)[0])
                    engine_rpm = int(struct.unpack_from("<H", data, offset + 16)[0])

                    # F1 UDP does not expose live ABS/TC intervention flags
                    # (CarStatusData only carries static assist settings).
                    self._dispatch_telemetry(
                        rpm=engine_rpm,
                        gear=gear,
                        speed_kmh=speed_kmh,
                        abs_active=False,
                        tc_active=False,
                        steer_angle=steer
                    )
                    return True
                return False

            # Packet 7: Car Status
            elif packet_id == self.PACKET_ID_CAR_STATUS:
                # Dynamic status stride: remaining // num_cars (adapts automatically across years)
                remaining = len(data) - header_size
                entry_size = max(45, remaining // num_cars)
                offset = header_size + (player_car_index * entry_size)
                if len(data) >= offset + 19:
                    # maxRPM offset is byte 17 across all packed layouts
                    try:
                        max_rpm = struct.unpack_from("<H", data, offset + 17)[0]
                        if 8000 <= max_rpm <= 18000:
                            self.max_rpm = max_rpm
                            self.has_authoritative_max = True
                    except Exception:
                        pass
                return PACKET_IGNORED

            # Other valid F1 protocol packet IDs (Motion, Session, Lap Data, etc.)
            if 0 <= packet_id <= 15:
                return PACKET_IGNORED

            return False

        except Exception as e:
            logger.debug(f"Error parsing F1 packet: {e}")
