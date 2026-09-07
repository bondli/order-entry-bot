from __future__ import annotations

import ctypes
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .config import RelativePoint, TemplateConfig

try:  # pragma: no cover - imports are environment dependent
    import cv2
    import numpy as np
    from PIL import Image, ImageGrab
except Exception:  # pragma: no cover
    cv2 = None
    np = None
    Image = None
    ImageGrab = None

try:  # pragma: no cover - imports are environment dependent
    import pyautogui
except Exception:  # pragma: no cover
    pyautogui = None


ScreenRegion = tuple[int, int, int, int]

# 模板每个进程只加载一次：wait_template 每秒轮询多次，
# 每次从磁盘重新读取同一个 PNG 是浪费的。
_template_cache: dict[str, object] = {}


def _load_template_bgr(template: Path):
    """以 BGR 格式读取模板 PNG，按绝对路径缓存。

    使用 ``cv2.imdecode`` 而非 ``cv2.imread``，以便非 ASCII 项目路径
    （如 Windows 上的中文目录名）能正确加载。
    """

    key = str(template.resolve())
    if key in _template_cache:
        return _template_cache[key]
    data = np.fromfile(str(template), dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_COLOR)
    _template_cache[key] = image
    return image


@dataclass(frozen=True)
class MatchResult:
    name: str
    found: bool
    x: int | None = None
    y: int | None = None
    width: int | None = None
    height: int | None = None
    confidence: float = 0.0
    message: str = ""

    @property
    def center(self) -> tuple[int, int] | None:
        if self.x is None or self.y is None or self.width is None or self.height is None:
            return None
        return self.x + self.width // 2, self.y + self.height // 2


def resource_base() -> Path:
    """返回资源根目录，用于解析相对路径的视觉模板等打包资源。

    PyInstaller onedir 打包后，``--add-data`` 资源位于 ``_internal`` 目录，
    ``sys._MEIPASS`` 指向该目录；源码运行时回退到当前工作目录（项目根）。
    """
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return Path.cwd()


def user_template_dir() -> Path:
    """用户可写的模板目录，存放用户从真实 POS 截取的模板。

    放在用户主目录下，跨重新打包保留；模板截取工具写入此处，
    :func:`resolve_template_file` 优先读取此处。
    """
    return Path.home() / "OrderEntryBot" / "templates"


def resolve_template_file(template_dir: str | Path, filename: str) -> Path:
    """解析单个模板文件路径：用户截取的优先，其次打包资源/源码目录。

    这样用户用截取工具替换的模板会覆盖仓库自带的视频模板，无需重新打包。
    """
    user_path = user_template_dir() / filename
    if user_path.exists():
        return user_path
    rel = Path(template_dir) / filename
    bundled = resource_base() / rel
    if bundled.exists():
        return bundled
    cwd_path = Path.cwd() / rel
    if cwd_path.exists():
        return cwd_path
    # 未找到时回退到用户目录路径（便于截取工具写入或提示缺失）
    return user_path


def require_visual_dependencies() -> None:
    missing: list[str] = []
    if pyautogui is None:
        missing.append("pyautogui")
    if cv2 is None or np is None or Image is None or ImageGrab is None:
        missing.append("opencv-python/numpy/pillow")
    if missing:
        raise RuntimeError("缺少视觉自动化依赖: " + ", ".join(missing))


def _virtual_screen_origin() -> tuple[int, int]:
    """虚拟桌面左上角坐标（外接屏在主屏左侧/上方时为负）。

    SM_XVIRTUALSCREEN=76, SM_YVIRTUALSCREEN=77。仅在 Windows 可用，失败回退 (0,0)。
    """
    try:
        user32 = ctypes.windll.user32
        return int(user32.GetSystemMetrics(76)), int(user32.GetSystemMetrics(77))
    except Exception:
        return 0, 0


def screenshot_image(region: ScreenRegion | None = None):
    """截取屏幕截图。

    在 Windows 多显示器环境下，POS 可能在外部显示器上，其坐标可能为负值。
    若直接给 ImageGrab.grab 传含负坐标的 bbox，部分版本会从主屏 DC 取图，
    导致负坐标（外接屏）区域为空。因此先截整个虚拟桌面（all_screens=True，
    不带 bbox 最可靠），再按虚拟桌面原点偏移裁剪到目标区域。
    """

    require_visual_dependencies()
    vx, vy = _virtual_screen_origin()
    if region is None:
        try:
            return ImageGrab.grab(all_screens=True)
        except TypeError:
            return pyautogui.screenshot()
    left, top, width, height = region
    right, bottom = left + width, top + height
    try:
        full = ImageGrab.grab(all_screens=True)
    except TypeError:  # 旧版 Pillow 不支持 all_screens，退化为 pyautogui
        return pyautogui.screenshot(region=(left, top, width, height))
    cx0 = max(0, min(left - vx, full.width))
    cy0 = max(0, min(top - vy, full.height))
    cx1 = max(0, min(right - vx, full.width))
    cy1 = max(0, min(bottom - vy, full.height))
    if cx1 <= cx0 or cy1 <= cy0:
        return full
    return full.crop((cx0, cy0, cx1, cy1))


def find_template(
    name: str,
    template_path: str | Path,
    threshold: float,
    region: ScreenRegion | None = None,
) -> MatchResult:
    """在当前屏幕上查找一个模板，使用 OpenCV matchTemplate。

    `region` 使用全局虚拟屏幕坐标表示。返回的 `x/y` 也是全局坐标，
    因此即使 POS 窗口在负坐标的副屏上也可以直接点击。
    """

    require_visual_dependencies()
    template = Path(template_path)
    if not template.exists():
        return MatchResult(name=name, found=False, message=f"模板不存在: {template}")

    try:
        screen = screenshot_image(region=region)
        screen_rgb = np.array(screen)
        template_bgr = _load_template_bgr(template)
        if template_bgr is None:
            return MatchResult(name=name, found=False, message=f"模板无法读取: {template}")
        screen_bgr = cv2.cvtColor(screen_rgb, cv2.COLOR_RGB2BGR)
        result = cv2.matchTemplate(screen_bgr, template_bgr, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        x, y = max_loc
        if region is not None:
            x += region[0]
            y += region[1]
        h, w = template_bgr.shape[:2]
        found = max_val >= threshold
        return MatchResult(
            name=name,
            found=found,
            x=int(x) if found else None,
            y=int(y) if found else None,
            width=int(w) if found else None,
            height=int(h) if found else None,
            confidence=float(max_val),
            message="" if found else f"最高匹配度 {max_val:.3f} 低于阈值 {threshold:.3f}",
        )
    except Exception as exc:  # pragma: no cover - depends on GUI state
        return MatchResult(name=name, found=False, message=str(exc))


def wait_template(
    name: str,
    template: TemplateConfig,
    template_dir: str | Path,
    default_threshold: float,
    timeout_seconds: float,
    base_region: ScreenRegion | None = None,
    poll_seconds: float = 0.2,
) -> MatchResult:
    deadline = time.monotonic() + timeout_seconds
    last = MatchResult(name=name, found=False, message="尚未开始匹配")
    while time.monotonic() < deadline:
        path = resolve_template_file(template_dir, template.path)
        region = combine_regions(base_region, template.region)
        last = find_template(name, path, template.threshold or default_threshold, region)
        if last.found:
            return last
        time.sleep(poll_seconds)
    return last


def combine_regions(base_region: ScreenRegion | None, relative_region: ScreenRegion | None) -> ScreenRegion | None:
    """将 POS 窗口区域与可选的模板特定区域组合。

    模板特定区域是相对于 POS 窗口的。这样当 POS 在外接显示器上最大化时，
    识别结果能保持稳定。
    """

    if base_region is None:
        return relative_region
    if relative_region is None:
        return base_region
    base_left, base_top, _, _ = base_region
    rel_left, rel_top, rel_width, rel_height = relative_region
    return base_left + rel_left, base_top + rel_top, rel_width, rel_height


def click_match(match: MatchResult) -> None:
    require_visual_dependencies()
    center = match.center
    if center is None:
        raise RuntimeError(f"无法点击未识别节点: {match.name} {match.message}")
    pyautogui.click(*center)


def scaled_point_in_region(point: RelativePoint, region: ScreenRegion) -> tuple[int, int]:
    left, top, width, height = region
    x = left + int(point.x / point.basis_width * width)
    y = top + int(point.y / point.basis_height * height)
    return x, y


def click_scaled_point(point: RelativePoint, region: ScreenRegion) -> tuple[int, int]:
    require_visual_dependencies()
    x, y = scaled_point_in_region(point, region)
    pyautogui.click(x, y)
    return x, y


def format_matches(matches: Iterable[MatchResult]) -> str:
    parts: list[str] = []
    for match in matches:
        if match.found and match.center:
            x, y = match.center
            parts.append(f"{match.name}=已识别(x={x}, y={y}, confidence={match.confidence:.3f})")
        else:
            parts.append(f"{match.name}=未识别({match.message})")
    return "; ".join(parts)
