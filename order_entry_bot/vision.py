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

# 模板按进程缓存：wait_template 每秒轮询多次，
# 每次从磁盘重新读取同一个 PNG 是浪费的。
# 但用户随时可能用「模板截取」覆盖同名模板，所以缓存带 (mtime_ns, size)
# 校验，文件变了就重新读。
_template_cache: dict[str, tuple[int, int, object]] = {}
# DPI 缩放后的模板缓存：(路径, mtime_ns, size, 目标宽, 目标高) -> BGR 图像
_scaled_template_cache: dict[tuple[str, int, int, int, int], object] = {}


def _load_template_bgr(template: Path):
    """以 BGR 格式读取模板 PNG，按绝对路径缓存。

    使用 ``cv2.imdecode`` 而非 ``cv2.imread``，以便非 ASCII 项目路径
    （如 Windows 上的中文目录名）能正确加载。
    """

    key = str(template.resolve())
    try:
        stat = template.stat()
        mtime_ns, size = stat.st_mtime_ns, stat.st_size
    except OSError:
        mtime_ns, size = 0, -1
    cached = _template_cache.get(key)
    if cached is not None and cached[0] == mtime_ns and cached[1] == size:
        return cached[2]
    data = np.fromfile(str(template), dtype=np.uint8)
    image = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if image is not None:
        _template_cache[key] = (mtime_ns, size, image)
    return image


def _load_template_bgr_scaled(template: Path, scale: float | None):
    """按 DPI 比例等比缩放模板后返回 BGR 图像。

    ``scale`` 为 None 或约等于 1 时直接返回原模板。缩放后的模板按
    (路径, 文件mtime, 文件大小, 宽, 高) 缓存，轮询时不会反复 resize。
    """

    template_bgr = _load_template_bgr(template)
    if template_bgr is None or scale is None:
        return template_bgr
    try:
        scale_f = float(scale)
    except (TypeError, ValueError):
        return template_bgr
    if not (scale_f > 0) or abs(scale_f - 1.0) < 0.01:
        return template_bgr

    height, width = template_bgr.shape[:2]
    target_width = max(4, int(round(width * scale_f)))
    target_height = max(4, int(round(height * scale_f)))
    try:
        stat = template.stat()
        mtime_ns, size = stat.st_mtime_ns, stat.st_size
    except OSError:
        mtime_ns, size = 0, -1
    key = (str(template.resolve()), mtime_ns, size, target_width, target_height)
    cached = _scaled_template_cache.get(key)
    if cached is not None:
        return cached
    interpolation = cv2.INTER_AREA if scale_f < 1.0 else cv2.INTER_CUBIC
    resized = cv2.resize(template_bgr, (target_width, target_height), interpolation=interpolation)
    _scaled_template_cache[key] = resized
    return resized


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
    template_scale: float | None = None,
) -> MatchResult:
    """在当前屏幕上查找一个模板，使用 OpenCV matchTemplate。

    `region` 使用全局虚拟屏幕坐标表示。返回的 `x/y` 也是全局坐标，
    因此即使 POS 窗口在负坐标的副屏上也可以直接点击。
    """

    require_visual_dependencies()
    try:
        screen = screenshot_image(region=region)
        origin = (region[0], region[1]) if region is not None else (0, 0)
        return find_template_in_image(
            name, template_path, threshold, screen, origin=origin, template_scale=template_scale
        )
    except Exception as exc:  # pragma: no cover - depends on GUI state
        return MatchResult(name=name, found=False, message=str(exc))


def _match_template_bgr(
    name: str,
    template_bgr,
    screen_bgr,
    threshold: float,
    origin: tuple[int, int],
    reported_size: tuple[int, int] | None = None,
) -> MatchResult:
    """在已经截好的 BGR 图像上匹配一个已载入的模板。

    ``reported_size`` 用于「只匹配模板静态部分」的场景：找到的位置是静态部分
    的左上角，但调用方需要知道原始模板对应的区域尺寸。
    """

    result = cv2.matchTemplate(screen_bgr, template_bgr, cv2.TM_CCOEFF_NORMED)
    _, max_val, _, max_loc = cv2.minMaxLoc(result)
    x = int(max_loc[0]) + int(origin[0])
    y = int(max_loc[1]) + int(origin[1])
    h, w = template_bgr.shape[:2]
    if reported_size is not None:
        w, h = reported_size
    found = float(max_val) >= threshold
    return MatchResult(
        name=name,
        found=found,
        x=x if found else None,
        y=y if found else None,
        width=int(w) if found else None,
        height=int(h) if found else None,
        confidence=float(max_val),
        message="" if found else f"最高匹配度 {float(max_val):.3f} 低于阈值 {threshold:.3f}",
    )


def _match_template_bgr_blurred_multiscale(
    name: str,
    template_bgr,
    screen_bgr,
    threshold: float,
    origin: tuple[int, int],
    factors: tuple[float, ...],
) -> MatchResult | None:
    """低分辨率(96 DPI)屏上字体渲染差异的兜底匹配。

    实机：模板是 144 DPI 下截的；换到 1920×1080 @100% 的窗口(约 1270×791)后，
    按 96/144 缩放模板，date_label / total_discount 的 BGR 相关系数只有
    0.63 / 0.74，达不到 0.8 阈值（Windows 低 DPI 下字体笔画更粗、带亚像素彩边，
    和缩小的模板在像素级上差异明显；只是文字内容一模一样）。

    先把两边转灰度并做 3×3 高斯模糊，消掉渲染锐度/彩边差异，再在基准缩放
    附近做小范围多尺度搜索，实测这两张可恢复到 0.86 以上。仅作正常匹配
    失败后的兜底，且兜底阈值至少 0.84，避免把无关模板误认出来。
    """

    if template_bgr is None or screen_bgr is None or not getattr(screen_bgr, "size", 0):
        return None
    height, width = template_bgr.shape[:2]
    if height <= 0 or width <= 0:
        return None
    screen_gray = cv2.GaussianBlur(cv2.cvtColor(screen_bgr, cv2.COLOR_BGR2GRAY), (3, 3), 0)
    best: tuple[float, tuple[int, int], int, int] | None = None
    for factor in factors:
        target_w = max(4, int(round(width * factor)))
        target_h = max(4, int(round(height * factor)))
        if target_w > screen_gray.shape[1] or target_h > screen_gray.shape[0]:
            continue
        interpolation = cv2.INTER_AREA if factor < 1.0 else cv2.INTER_CUBIC
        scaled = cv2.resize(template_bgr, (target_w, target_h), interpolation=interpolation)
        template_gray = cv2.GaussianBlur(cv2.cvtColor(scaled, cv2.COLOR_BGR2GRAY), (3, 3), 0)
        result = cv2.matchTemplate(screen_gray, template_gray, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(result)
        if best is None or max_val > best[0]:
            best = (float(max_val), (int(max_loc[0]), int(max_loc[1])), target_w, target_h)
    if best is None:
        return None
    effective_threshold = max(float(threshold), 0.84)
    if best[0] < effective_threshold:
        return None
    return MatchResult(
        name=name,
        found=True,
        x=best[1][0] + int(origin[0]),
        y=best[1][1] + int(origin[1]),
        width=best[2],
        height=best[3],
        confidence=best[0],
        message=f"模糊多尺度回退匹配（低DPI字体渲染差异）",
    )


def find_template_in_image(
    name: str,
    template_path: str | Path,
    threshold: float,
    image,
    origin: tuple[int, int] = (0, 0),
    template_scale: float | None = None,
) -> MatchResult:
    """在已经截好的 PIL 图像（RGB）中查找模板。

    用于「一次截图、匹配多个模板」：整窗截图只做一次，再在同一张图上跑各个
    ``cv2.matchTemplate``，省去每个模板都重新截屏的开销。
    ``origin`` 是图像左上角的全局屏幕坐标，返回坐标同样是全局坐标。
    ``template_scale`` 是 DPI 比例：模板会先等比缩放到当前屏幕的像素尺寸再匹配
    （例如模板采集时是 192 DPI、现在窗口是 144 DPI → scale=0.75）。
    返回的 ``width/height`` 是缩放后的模板尺寸（即当前画面上的像素尺寸）。
    """

    template = Path(template_path)
    if not template.exists():
        return MatchResult(name=name, found=False, message=f"模板不存在: {template}")
    require_visual_dependencies()
    try:
        screen_rgb = np.array(image)
        template_bgr = _load_template_bgr_scaled(template, template_scale)
        if template_bgr is None:
            return MatchResult(name=name, found=False, message=f"模板无法读取: {template}")
        screen_bgr = cv2.cvtColor(screen_rgb, cv2.COLOR_RGB2BGR)
        primary = _match_template_bgr(name, template_bgr, screen_bgr, threshold, origin)
        if primary.found:
            return primary
        # 只有做了 DPI 缩放（跨 DPI）时才启用模糊多尺度兜底；同 DPI 下仍按原判定。
        if template_scale is not None and abs(float(template_scale) - 1.0) >= 0.01:
            try:
                fallback = _match_template_bgr_blurred_multiscale(
                    name,
                    template_bgr,
                    screen_bgr,
                    threshold,
                    origin,
                    (0.94, 0.97, 1.0, 1.03, 1.06, 1.09, 1.12, 1.15),
                )
                if fallback is not None:
                    return fallback
            except Exception:
                pass
        return primary
    except Exception as exc:  # pragma: no cover - 取决于 GUI 环境
        return MatchResult(name=name, found=False, message=str(exc))


def find_template_with_static_fallback(
    name: str,
    template_path: str | Path,
    threshold: float,
    image,
    origin: tuple[int, int] = (0, 0),
    crop_fraction: float = 0.55,
    template_scale: float | None = None,
) -> MatchResult:
    """匹配模板；整张模板失败时，再用其左侧静态部分匹配一次。

    「单据日期」这类模板里常常把随日期变化的数字也截进去了（仓库自带模板就是
    这样）。日期一换，整张模板的相关性会跌到阈值以下，但左侧的文字部分没变。
    因此整模板没找到时，把模板从左往右截取 ``crop_fraction`` 宽度再匹配一次，
    返回的位置仍是原模板左上角，宽高回报为裁后的静态部分尺寸（供日期字段的
    相对坐标推算使用）。
    """

    full = find_template_in_image(
        name, template_path, threshold, image, origin=origin, template_scale=template_scale
    )
    if full.found:
        return full

    template = Path(template_path)
    if not template.exists():
        return full
    require_visual_dependencies()
    try:
        template_bgr = _load_template_bgr(template)
        if template_bgr is None:
            return full
        fraction = min(1.0, max(0.2, float(crop_fraction)))
        original_width = int(template_bgr.shape[1])
        static_width = max(8, int(original_width * fraction))
        if static_width >= original_width:
            return full
        static_bgr = np.ascontiguousarray(template_bgr[:, :static_width])
        if template_scale is not None:
            try:
                scale_f = float(template_scale)
            except (TypeError, ValueError):
                scale_f = 1.0
            if scale_f > 0 and abs(scale_f - 1.0) >= 0.01:
                interpolation = cv2.INTER_AREA if scale_f < 1.0 else cv2.INTER_CUBIC
                static_bgr = cv2.resize(
                    static_bgr,
                    (
                        max(4, int(round(static_bgr.shape[1] * scale_f))),
                        max(4, int(round(static_bgr.shape[0] * scale_f))),
                    ),
                    interpolation=interpolation,
                )
        screen_rgb = np.array(image)
        screen_bgr = cv2.cvtColor(screen_rgb, cv2.COLOR_RGB2BGR)
        fallback = _match_template_bgr(
            name,
            static_bgr,
            screen_bgr,
            threshold,
            origin,
            reported_size=(static_bgr.shape[1], static_bgr.shape[0]),
        )
        if fallback.found:
            return MatchResult(
                name=name,
                found=True,
                x=fallback.x,
                y=fallback.y,
                width=fallback.width,
                height=fallback.height,
                confidence=fallback.confidence,
                message=f"整模板未命中，按左侧 {fraction:.0%} 静态部分匹配成功（避开日期数字）",
            )
        # 两种方式都没命中时返回置信度更高的那个，方便日志里看原因
        return fallback if fallback.confidence > full.confidence else full
    except Exception as exc:  # pragma: no cover - 取决于 GUI 环境
        return MatchResult(name=name, found=False, message=str(exc))


def wait_template(
    name: str,
    template: TemplateConfig,
    template_dir: str | Path,
    default_threshold: float,
    timeout_seconds: float,
    base_region: ScreenRegion | None = None,
    poll_seconds: float = 0.2,
    template_scale: float | None = None,
) -> MatchResult:
    deadline = time.monotonic() + timeout_seconds
    last = MatchResult(name=name, found=False, message="尚未开始匹配")
    while time.monotonic() < deadline:
        path = resolve_template_file(template_dir, template.path)
        region = combine_regions(base_region, template.region)
        last = find_template(
            name,
            path,
            template.threshold or default_threshold,
            region,
            template_scale=template_scale,
        )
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
