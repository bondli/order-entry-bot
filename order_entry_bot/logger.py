from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path


def setup_logging(output_dir: str | Path | None = None) -> tuple[logging.Logger, Path]:
    """在 logs 目录下创建基于日期的调试日志。

    日志始终写入 *当前工作目录* 下的 ``logs`` 文件夹（通常是可执行文件所在的项目根目录）。
    这让操作人员无论是从项目目录运行还是运行 PyInstaller 打包的 exe 都能方便找到日志。
    """

    log_dir = Path("logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{datetime.now():%Y-%m-%d}.txt"

    logger = logging.getLogger("order_entry_bot")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    file_handler = logging.FileHandler(log_path, encoding="utf-8")
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)
    return logger, log_path
