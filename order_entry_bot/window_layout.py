"""Windows 窗口布局工具：把自动录单助手贴靠在伯俊 POS 窗口的右侧。

原来的使用方式是「本软件在主显示器、POS 在扩展显示器」；现在两个窗口都在
同一块显示器上：POS 完整显示在左边，本软件贴在它右边的剩余空间里。

本模块只负责「找到 POS 窗口 → 读取它所在显示器的工作区 → 计算本软件窗口的
位置和大小」，不会主动移动或缩放 POS 窗口。原因是视觉模板按像素采集，POS
窗口尺寸一变模板就会失配；因此这里只把本软件窗口挪到 POS 右边，不碰 POS。

所有坐标都是 Windows 物理像素（调用方需先开启 DPI 感知，见 app.py）。
"""
from __future__ import annotations

import ctypes
import re
import sys
from dataclasses import dataclass
from typing import Iterable

from .config import POSAutomationConfig

_IS_WINDOWS = sys.platform == "win32"


@dataclass(frozen=True)
class Rect:
    """屏幕矩形（物理像素）。"""

    left: int
    top: int
    right: int
    bottom: int

    @property
    def width(self) -> int:
        return self.right - self.left

    @property
    def height(self) -> int:
        return self.bottom - self.top

    def contains(self, other: "Rect") -> bool:
        return (
            self.left <= other.left
            and self.top <= other.top
            and other.right <= self.right
            and other.bottom <= self.bottom
        )

    def intersects(self, other: "Rect") -> bool:
        return not (
            other.left >= self.right
            or other.right <= self.left
            or other.top >= self.bottom
            or other.bottom <= self.top
        )

    def as_tuple(self) -> tuple[int, int, int, int]:
        return self.left, self.top, self.right, self.bottom


@dataclass(frozen=True)
class WindowInfo:
    """一个顶层窗口的快照。"""

    hwnd: int
    title: str
    class_name: str
    rect: Rect
    pid: int


@dataclass(frozen=True)
class SideBySideLayout:
    """同屏并排的布局结果。"""

    ok: bool
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    available_width: int = 0
    pos_fully_visible: bool = True
    message: str = ""


# ---------------------------------------------------------------------------
# Win32 绑定
# ---------------------------------------------------------------------------

if _IS_WINDOWS:  # pragma: no cover - 平台相关
    from ctypes import wintypes

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = ctypes.c_int
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.MonitorFromWindow.restype = wintypes.HANDLE
    _user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL

    MONITOR_DEFAULTTONEAREST = 2


def _require_windows() -> None:
    if not _IS_WINDOWS:  # pragma: no cover - 测试环境可能是非 Windows
        raise RuntimeError("窗口布局功能仅支持 Windows")


def get_window_rect(hwnd: int) -> Rect | None:
    """读取窗口的屏幕矩形（物理像素）；失败返回 None。"""

    if not _IS_WINDOWS:
        return None
    rect = _RECT()
    if not _user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
        return None
    return Rect(int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))


def _window_title(hwnd: int) -> str:
    length = _user32.GetWindowTextLengthW(wintypes.HWND(hwnd))
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(wintypes.HWND(hwnd), buffer, length + 1)
    return buffer.value


def _window_class(hwnd: int) -> str:
    buffer = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(wintypes.HWND(hwnd), buffer, 256)
    return buffer.value


def _window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return int(pid.value)


def list_top_level_windows(include_minimized: bool = False) -> list[WindowInfo]:
    """枚举所有可见、有标题的顶层窗口（按 Z 序，靠前的先返回）。"""

    if not _IS_WINDOWS:
        return []
    result: list[WindowInfo] = []

    def _callback(hwnd, _lparam):
        try:
            if not _user32.IsWindowVisible(hwnd):
                return True
            if not include_minimized and _user32.IsIconic(hwnd):
                return True
            title = _window_title(hwnd)
            if not title:
                return True
            rect = get_window_rect(int(hwnd))
            if rect is None:
                return True
            result.append(
                WindowInfo(
                    hwnd=int(hwnd),
                    title=title,
                    class_name=_window_class(hwnd),
                    rect=rect,
                    pid=_window_pid(hwnd),
                )
            )
        except Exception:  # pragma: no cover - 防御性：单个窗口读取失败不影响其它窗口
            pass
        return True

    _user32.EnumWindows(_WNDENUMPROC(_callback), 0)
    return result


def matches_pos_title(title: str, config: POSAutomationConfig) -> bool:
    """与 POS 驱动一致的窗口标题匹配规则。"""

    if any(keyword and keyword in title for keyword in config.window_title_keywords):
        return True
    try:
        return bool(re.match(config.window_title_regex, title))
    except re.error:
        return False


def find_pos_window(config: POSAutomationConfig | None = None) -> WindowInfo | None:
    """找到当前可见（且未最小化）的伯俊 POS 主窗口。"""

    if config is None:
        config = POSAutomationConfig()
    for window in list_top_level_windows(include_minimized=False):
        if matches_pos_title(window.title, config):
            return window
    return None


def find_windows_by_title_keywords(
    keywords: Iterable[str],
    exclude_hwnds: Iterable[int] = (),
    exclude_pids: Iterable[int] = (),
) -> list[WindowInfo]:
    """按标题关键字查找可见顶层窗口（例如 Windows 的「打印输出另存为」对话框）。"""

    words = [str(word).lower() for word in keywords if str(word).strip()]
    if not words:
        return []
    excluded_hwnds = {int(value) for value in exclude_hwnds}
    excluded_pids = {int(value) for value in exclude_pids}
    found: list[WindowInfo] = []
    for window in list_top_level_windows(include_minimized=False):
        if window.hwnd in excluded_hwnds or window.pid in excluded_pids:
            continue
        lowered = window.title.lower()
        if any(word in lowered for word in words):
            found.append(window)
    return found


def get_monitor_work_area(hwnd: int) -> Rect | None:
    """返回窗口所在显示器的工作区（不含任务栏）。"""

    if not _IS_WINDOWS:
        return None
    monitor = _user32.MonitorFromWindow(wintypes.HWND(hwnd), MONITOR_DEFAULTTONEAREST)
    if not monitor:
        return None
    info = _MONITORINFO()
    info.cbSize = ctypes.sizeof(_MONITORINFO)
    if not _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return None
    work = info.rcWork
    return Rect(int(work.left), int(work.top), int(work.right), int(work.bottom))


def get_monitor_bounds(hwnd: int) -> Rect | None:
    """返回窗口所在显示器的完整矩形（含任务栏区域）。"""

    if not _IS_WINDOWS:
        return None
    monitor = _user32.MonitorFromWindow(wintypes.HWND(hwnd), MONITOR_DEFAULTTONEAREST)
    if not monitor:
        return None
    info = _MONITORINFO()
    info.cbSize = ctypes.sizeof(_MONITORINFO)
    if not _user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        return None
    monitor_rect = info.rcMonitor
    return Rect(
        int(monitor_rect.left),
        int(monitor_rect.top),
        int(monitor_rect.right),
        int(monitor_rect.bottom),
    )


def get_system_dpi() -> int:
    """当前主显示器的 DPI（96=100%，120=125%，144=150%，192=200%）。"""

    if not _IS_WINDOWS:
        return 96
    try:
        gdi32 = ctypes.windll.gdi32
        user32 = ctypes.windll.user32
        user32.GetDC.argtypes = [wintypes.HWND]
        user32.GetDC.restype = wintypes.HDC
        user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        gdi32.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
        gdi32.GetDeviceCaps.restype = ctypes.c_int
        dc = user32.GetDC(None)
        try:
            dpi = int(gdi32.GetDeviceCaps(dc, 88))  # LOGPIXELSX
        finally:
            user32.ReleaseDC(None, dc)
        return dpi if dpi > 0 else 96
    except Exception:
        return 96


def get_window_dpi(hwnd: int) -> int:
    """返回窗口当前所在显示器的有效 DPI。

    模板是按像素采集的：同一套 POS 界面在不同 Windows 缩放比例（DPI）下，
    物理像素尺寸会按 DPI 等比变化。记录模板采集时的 DPI、运行时按
    ``当前 DPI / 采集 DPI`` 等比缩放模板即可跨电脑/跨缩放复用。

    优先用 Windows 10 1607+ 的 ``GetDpiForWindow``（支持 per-monitor DPI）；
    失败时退回系统 DPI。
    """

    if not _IS_WINDOWS:
        return 96
    try:
        user32 = ctypes.windll.user32
        fn = user32.GetDpiForWindow
        fn.argtypes = [wintypes.HWND]
        fn.restype = wintypes.UINT
        dpi = int(fn(wintypes.HWND(hwnd)))
        if dpi > 0:
            return dpi
    except Exception:
        pass
    return get_system_dpi()


# ---------------------------------------------------------------------------
# 纯几何计算（可单元测试，不依赖 Win32）
# ---------------------------------------------------------------------------


def compute_right_side_layout(
    work_area: Rect,
    pos_rect: Rect,
    *,
    gap: int = 12,
    margin: int = 8,
    min_width: int = 1100,
    min_height: int = 720,
) -> SideBySideLayout:
    """计算本软件贴在 POS 右侧时的窗口矩形。

    约束：
      * 本软件窗口不与 POS 窗口重叠（保证 POS 完整可见）；
      * 本软件窗口位于 POS 所在显示器的工作区内（不压任务栏、不出屏）；
      * 窗口至少达到 ``min_width`` × ``min_height``，否则返回 ``ok=False`` 并
        说明还差多少空间。
    """

    gap = max(0, int(gap))
    margin = max(0, int(margin))
    min_width = max(1, int(min_width))
    min_height = max(1, int(min_height))

    # 窗口贴边时 GetWindowRect 常带几像素不可见的阴影边框（如 left=-4），
    # 不能因此就判定「POS 没有完整显示」；留 16px 容差。
    tolerance = 16
    pos_fully_visible = (
        pos_rect.left >= work_area.left - tolerance
        and pos_rect.top >= work_area.top - tolerance
        and pos_rect.right <= work_area.right + tolerance
        and pos_rect.bottom <= work_area.bottom + tolerance
    )
    left = pos_rect.right + gap
    available_width = work_area.right - margin - left
    if available_width < min_width:
        return SideBySideLayout(
            ok=False,
            available_width=max(0, available_width),
            pos_fully_visible=pos_fully_visible,
            message=(
                f"POS 窗口右侧仅剩 {max(0, available_width)}px 可用，"
                f"至少需要 {min_width}px（留白 {gap}px + 窗口最小宽度 {min_width}px + 右边距 {margin}px）"
            ),
        )

    top = work_area.top + margin
    height = work_area.height - 2 * margin
    if height < min_height:
        return SideBySideLayout(
            ok=False,
            available_width=available_width,
            pos_fully_visible=pos_fully_visible,
            message=f"显示器工作区高度仅 {work_area.height}px，至少需要 {min_height + 2 * margin}px",
        )

    return SideBySideLayout(
        ok=True,
        x=left,
        y=top,
        width=available_width,
        height=height,
        available_width=available_width,
        pos_fully_visible=pos_fully_visible,
    )
