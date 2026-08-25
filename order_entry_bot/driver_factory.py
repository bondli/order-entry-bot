from __future__ import annotations

from .config import AppConfig
from .pos_driver import POSDriver
from .pos_driver.visual_driver import VisualPOSDriver


def create_driver(config: AppConfig) -> POSDriver:
    return VisualPOSDriver(
        config=config.pos,
        executable_path=config.pos_executable_path,
        auto_start=config.auto_start_pos,
    )
