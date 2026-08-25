from __future__ import annotations

from datetime import datetime
from pathlib import Path


def capture_screenshot(output_dir: str | Path, prefix: str) -> Path | None:
    """在 POS 操作步骤失败后截取完整虚拟桌面（所有显示器）。

    使用 ``Pillow.ImageGrab`` 配合 ``all_screens=True`` 来可靠地截取多显示器设置，
    其中外部 POS 显示器可能具有负坐标。失败时返回 ``None``，以便调用方可以继续执行。
    """

    target_dir = Path(output_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    safe_prefix = "".join(ch for ch in prefix if ch.isalnum() or ch in ("-", "_")) or "screenshot"
    target = target_dir / f"{safe_prefix}-{datetime.now():%Y%m%d-%H%M%S}.png"
    try:
        from PIL import ImageGrab

        try:
            shot = ImageGrab.grab(all_screens=True)
        except TypeError:
            import pyautogui

            shot = pyautogui.screenshot()
        shot.save(target)
        return target
    except Exception:
        return None
