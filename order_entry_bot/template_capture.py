"""从真实 POS 收银页面截取视觉模板的小工具。

仓库自带的模板来自演示视频，受分辨率/缩放影响往往匹配不上目标电脑；
本工具让操作者在自己的 POS 全屏环境下，用鼠标框选并保存每个模板，
保存到用户主目录的 ``OrderEntryBot/templates``，匹配时优先读取，无需重新打包。
"""

from __future__ import annotations

import ctypes
import os
import re
import subprocess
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any

from PIL import Image, ImageGrab, ImageTk

from .config import AppConfig, load_config
from .template_metadata import load_template_metadata, record_template_capture
from .vision import resolve_template_file, user_template_dir
from .window_layout import get_window_dpi

# 模板名 -> 中文说明（顺序即列表展示顺序）
TEMPLATE_DESCRIPTIONS: dict[str, str] = {
    "date_label": "单据日期标签（不含日期数字，避免逐日失效）",
    "barcode_input": "左下角“商品搜索”条码输入框",
    "select_all": "商品列表表头全选复选框",
    "item_list_row": "待售商品列表首行单元格（用于录入校验）",
    "order_total_amount": "右下角总数量/金额标签（不含数字）",
    "total_discount": "底部总额折扣 F9 按钮",
    "batch_discount_dialog": "多商品批量改折扣提示文本",
    "batch_discount_confirm": "批量改折扣提示框“确定”按钮",
    "special_price_radio": "总额折扣弹窗“特价”选项",
    "discount_value_input": "特价金额输入框（空状态）",
    "discount_confirm": "总额折扣弹窗“确定”按钮",
    "checkout": "右下角收银/F5 文本",
    "member_cancel": "VIP 弹窗取消按钮（流程优先 ESC）",
    "cashier_confirm": "收银弹窗标题栏（流程优先 Enter）",
    "print_dialog": "收银付款面板重付按钮候选",
}


def _is_pos_title(title: str, config: AppConfig) -> bool:
    if any(k and k in title for k in config.pos.window_title_keywords):
        return True
    try:
        return bool(re.match(config.pos.window_title_regex, title))
    except re.error:
        return False


def find_pos_window(config: AppConfig) -> Any:
    """复用驱动一致的标题匹配规则，返回伯俊 POS 窗口对象。"""
    try:
        import pygetwindow as gw
    except Exception as exc:  # pragma: no cover
        raise RuntimeError(f"无法加载 pygetwindow: {exc}") from exc
    candidates: list[str] = []
    for win in gw.getAllWindows():
        title = str(getattr(win, "title", "") or "")
        if not title:
            continue
        candidates.append(title)
        if _is_pos_title(title, config):
            return win
    raise RuntimeError("未检测到伯俊智能POS窗口，请先打开客户端并停留在收银页面。")


class _RECT(ctypes.Structure):
    _fields_ = [
        ("left", ctypes.c_long),
        ("top", ctypes.c_long),
        ("right", ctypes.c_long),
        ("bottom", ctypes.c_long),
    ]


def _window_rect(window: Any) -> tuple[int, int, int, int]:
    """一次性读取窗口矩形，避免 pygetwindow 多次读取产生的不一致。"""
    hwnd = int(getattr(window, "_hWnd", 0) or 0)
    user32 = ctypes.windll.user32
    if hwnd:
        rect = _RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
    # 回退到 pygetwindow 属性
    left = int(getattr(window, "left", 0))
    top = int(getattr(window, "top", 0))
    right = left + int(getattr(window, "width", 0))
    bottom = top + int(getattr(window, "height", 0))
    return left, top, right, bottom


def _virtual_screen_origin() -> tuple[int, int]:
    """虚拟桌面左上角坐标（外接屏在主屏左侧时为负）。SM_XVIRTUALSCREEN=76, SM_YVIRTUALSCREEN=77。"""
    user32 = ctypes.windll.user32
    return int(user32.GetSystemMetrics(76)), int(user32.GetSystemMetrics(77))


def _enumerate_monitors() -> list[tuple[int, int, int, int, bool]]:
    """枚举所有显示器的物理矩形 (left, top, right, bottom, is_primary)。"""
    from ctypes import wintypes

    user32 = ctypes.windll.user32

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        ]

    class _MONITORINFOEX(ctypes.Structure):
        _fields_ = [
            ("cbSize", ctypes.c_uint),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", ctypes.c_uint),
            ("szDevice", ctypes.c_wchar * 32),
        ]

    result: list[tuple[int, int, int, int, bool]] = []

    def _cb(hmon, _hdc, _lprect, _lparam):
        mi = _MONITORINFOEX()
        mi.cbSize = ctypes.sizeof(_MONITORINFOEX)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            result.append((int(r.left), int(r.top), int(r.right), int(r.bottom), bool(mi.dwFlags & 1)))
        return 1

    CMPFUNC = ctypes.WINFUNCTYPE(ctypes.c_int, wintypes.HANDLE, wintypes.HDC, ctypes.POINTER(_RECT), wintypes.LPARAM)
    user32.EnumDisplayMonitors(None, None, CMPFUNC(_cb), 0)
    return result


def _capture_pos_image(config: AppConfig) -> Image.Image:
    window = find_pos_window(config)
    # 把 POS 切到前台，避免被其它窗口遮挡导致截图不完整（activate 不会缩小最大化窗口）
    try:
        if not getattr(window, "isMinimized", False):
            window.activate()
            time.sleep(0.3)
    except Exception:
        pass

    # 只抓 POS 自身的窗口矩形。
    # 旧实现优先抓 POS 所在的「整块显示器」——在「本软件在主屏、POS 在扩展屏
    # 全屏」时没问题；现在改成两者同屏并排（POS 在左、本软件贴靠在右），
    # 再抓整块显示器就会把本软件的窗口也截进去，所以改为始终按 POS 窗口取景。
    left, top, right, bottom = _window_rect(window)

    # 先截整个虚拟桌面（all_screens=True 不带 bbox 最可靠，能正确处理负坐标外接屏），
    # 再按虚拟屏原点偏移裁剪到目标显示器/窗口矩形。
    full = ImageGrab.grab(all_screens=True)
    vx, vy = _virtual_screen_origin()
    cx0 = max(0, min(left - vx, full.width))
    cy0 = max(0, min(top - vy, full.height))
    cx1 = max(0, min(right - vx, full.width))
    cy1 = max(0, min(bottom - vy, full.height))
    if cx1 <= cx0 or cy1 <= cy0:
        raise RuntimeError(f"POS 区域裁剪失败：rect=({left},{top},{right},{bottom}), virtual=({vx},{vy}), img={full.size}")
    return full.crop((cx0, cy0, cx1, cy1))


class _RegionSelectDialog(tk.Toplevel):
    """在 POS 窗口截图上拖框选中一个矩形区域并返回裁剪结果。

    支持滚轮缩放、滚动条平移、窗口最大化，便于精确框选小元素。
    """

    def __init__(self, master: tk.Misc, image: Image.Image, on_saved, on_cancel) -> None:
        super().__init__(master)
        self.title("框选模板区域")
        self.transient(master)
        self.grab_set()
        self.image = image
        self.on_saved = on_saved
        self.on_cancel = on_cancel
        self.start: tuple[float, float] | None = None
        self.rect_id: int | None = None
        self.last_box: tuple[float, float, float, float] | None = None
        self.scale = 1.0
        self.ox = 0.0
        self.oy = 0.0
        # 中键平移状态
        self._pan_anchor = None

        sw = max(1, self.winfo_screenwidth())
        sh = max(1, self.winfo_screenheight())
        self.geometry(f"{min(int(sw * 0.88), 1700)}x{min(int(sh * 0.88), 980)}")
        self.minsize(900, 600)
        self.resizable(True, True)

        top = tk.Frame(self, bg="#1f2937")
        top.pack(fill=tk.X)
        self.info_var = tk.StringVar(value="滚轮缩放、滚动条平移；按住左键在画面上拖框选中区域")
        tk.Label(top, textvariable=self.info_var, bg="#1f2937", fg="#ffffff", font=("Arial", 10, "bold")).pack(side=tk.LEFT, padx=12, pady=5)
        tk.Button(top, text="放大", bg="#374151", fg="white", command=lambda: self._zoom_by(1.3)).pack(side=tk.RIGHT, padx=4, pady=4)
        tk.Button(top, text="缩小", bg="#374151", fg="white", command=lambda: self._zoom_by(1 / 1.3)).pack(side=tk.RIGHT, padx=4, pady=4)
        tk.Button(top, text="适应窗口", bg="#374151", fg="white", command=self._fit).pack(side=tk.RIGHT, padx=4, pady=4)
        tk.Button(top, text="实际大小", bg="#374151", fg="white", command=lambda: self._set_scale(1.0)).pack(side=tk.RIGHT, padx=4, pady=4)

        mid = tk.Frame(self)
        mid.pack(fill=tk.BOTH, expand=True)
        mid.rowconfigure(0, weight=1)
        mid.columnconfigure(0, weight=1)
        self.canvas = tk.Canvas(mid, bg="#0f1115", highlightthickness=0, cursor="crosshair")
        self.canvas.grid(row=0, column=0, sticky=tk.NSEW)
        vsb = ttk.Scrollbar(mid, orient=tk.VERTICAL, command=self.canvas.yview)
        vsb.grid(row=0, column=1, sticky=tk.NS)
        hsb = ttk.Scrollbar(mid, orient=tk.HORIZONTAL, command=self.canvas.xview)
        hsb.grid(row=1, column=0, sticky=tk.EW)
        self.canvas.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)

        bar = tk.Frame(self, bg="#eef0f4", height=54)
        bar.pack(fill=tk.X, side=tk.BOTTOM)
        tk.Button(bar, text="保存模板", bg="#16a34a", fg="white", font=("Arial", 10, "bold"), width=14, command=self._save).pack(side=tk.RIGHT, padx=10, pady=8)
        tk.Button(bar, text="重选", bg="#6b7280", fg="white", width=10, command=self._reset).pack(side=tk.RIGHT, padx=4, pady=8)
        tk.Button(bar, text="取消", bg="#dc2626", fg="white", width=10, command=self._cancel).pack(side=tk.RIGHT, padx=4, pady=8)

        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._move)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<ButtonPress-2>", self._pan_start)
        self.canvas.bind("<B2-Motion>", self._pan_move)
        self.canvas.bind("<ButtonRelease-2>", self._pan_end)
        self.canvas.bind("<Configure>", lambda _e: self._render())
        self.protocol("WM_DELETE_WINDOW", self._cancel)

        self.after(80, self._fit)

    # ---- 缩放/渲染 ----
    def _disp_size(self) -> tuple[int, int]:
        return max(1, int(self.image.size[0] * self.scale)), max(1, int(self.image.size[1] * self.scale))

    def _render(self) -> None:
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())
        dw, dh = self._disp_size()
        # scrollregion 取可视区与图像的较大者；图像小于可视区时居中显示
        sx = max(cw, dw)
        sy = max(ch, dh)
        self.ox = (sx - dw) / 2
        self.oy = (sy - dh) / 2
        disp = self.image.resize((dw, dh), Image.LANCZOS)
        self.tk_img = ImageTk.PhotoImage(disp)
        self.canvas.delete("all")
        self.canvas.create_image(self.ox, self.oy, anchor=tk.NW, image=self.tk_img)
        self.canvas.config(scrollregion=(0, 0, sx, sy))
        self.rect_id = None
        self.start = None
        self.last_box = None

    def _fit(self) -> None:
        self.update_idletasks()
        cw = max(1, self.canvas.winfo_width())
        ch = max(1, self.canvas.winfo_height())
        ow, oh = self.image.size
        self.scale = max(0.02, min(cw / ow, ch / oh))
        self._render()
        self.canvas.xview_moveto(0.0)
        self.canvas.yview_moveto(0.0)
        self.info_var.set("滚轮缩放、滚动条平移；按住左键在画面上拖框选中区域")

    def _set_scale(self, scale: float) -> None:
        self._zoom_to(max(0.02, min(4.0, scale)), None)

    def _zoom_by(self, factor: float) -> None:
        self._zoom_to(max(0.02, min(4.0, self.scale * factor)), None)

    def _on_wheel(self, event) -> None:
        factor = 1.25 if event.delta > 0 else 1 / 1.25
        self._zoom_to(max(0.02, min(4.0, self.scale * factor)), (event.x, event.y))

    def _zoom_to(self, new_scale: float, center_widget_xy) -> None:
        if abs(new_scale - self.scale) < 1e-4:
            return
        old = self.scale
        # 以光标处（或窗口中心）为锚点保持画面稳定
        if center_widget_xy is not None:
            cx = self.canvas.canvasx(center_widget_xy[0])
            cy = self.canvas.canvasy(center_widget_xy[1])
        else:
            cx = self.canvas.canvasx(self.canvas.winfo_width() / 2)
            cy = self.canvas.canvasy(self.canvas.winfo_height() / 2)
        ix, iy = cx / old, cy / old
        self.scale = new_scale
        self._render()
        self.update_idletasks()
        dw, dh = self._disp_size()
        new_cx, new_cy = ix * new_scale, iy * new_scale
        half_w = self.canvas.winfo_width() / 2
        half_h = self.canvas.winfo_height() / 2
        self.canvas.xview_moveto(max(0.0, min(1.0, (new_cx - half_w) / dw)))
        self.canvas.yview_moveto(max(0.0, min(1.0, (new_cy - half_h) / dh)))
        self.info_var.set(f"缩放 {self.scale * 100:.0f}%；按住左键拖框选中区域")

    # ---- 中键平移 ----
    def _pan_start(self, event) -> None:
        self._pan_anchor = (self.canvas.canvasx(event.x), self.canvas.canvasy(event.y))
        self.canvas.configure(cursor="fleur")

    def _pan_move(self, event) -> None:
        if not self._pan_anchor:
            return
        dx = self.canvas.canvasx(event.x) - self._pan_anchor[0]
        dy = self.canvas.canvasy(event.y) - self._pan_anchor[1]
        if dx or dy:
            self.canvas.xview_scroll(int(-dx / max(1, self.scale)), "units")
            self.canvas.yview_scroll(int(-dy / max(1, self.scale)), "units")
        self._pan_anchor = (self.canvas.canvasx(event.x), self.canvas.canvasy(event.y))

    def _pan_end(self, event) -> None:
        self._pan_anchor = None
        self.canvas.configure(cursor="crosshair")

    # ---- 框选 ----
    def _press(self, event) -> None:
        x = self.canvas.canvasx(event.x)
        y = self.canvas.canvasy(event.y)
        self.start = (x, y)
        if self.rect_id is not None:
            self.canvas.delete(self.rect_id)
        self.rect_id = self.canvas.create_rectangle(x, y, x, y, outline="#22c55e", width=2)

    def _move(self, event) -> None:
        if self.start is None or self.rect_id is None:
            return
        x = self.canvas.canvasx(event.x)
        y = self.canvas.canvasy(event.y)
        x0, y0 = self.start
        self.canvas.coords(self.rect_id, x0, y0, x, y)
        self.info_var.set(f"框选中：{abs(x - x0):.0f}×{abs(y - y0):.0f}（显示像素）")

    def _release(self, event) -> None:
        if self.start is None:
            return
        x = self.canvas.canvasx(event.x)
        y = self.canvas.canvasy(event.y)
        x0, y0 = self.start
        self.last_box = (min(x0, x), min(y0, y), max(x0, x), max(y0, y))
        w = self.last_box[2] - self.last_box[0]
        h = self.last_box[3] - self.last_box[1]
        ow = w / self.scale
        oh = h / self.scale
        self.info_var.set(f"已选 {w:.0f}×{h:.0f}（实际 {ow:.0f}×{oh:.0f} 像素），点“保存模板”确认")

    def _reset(self) -> None:
        if self.rect_id is not None:
            self.canvas.delete(self.rect_id)
            self.rect_id = None
        self.start = None
        self.last_box = None
        self.info_var.set("滚轮缩放、滚动条平移；按住左键在画面上拖框选中区域")

    def _save(self) -> None:
        if self.last_box is None:
            self.info_var.set("请先在画面上拖框选中区域")
            return
        x0, y0, x1, y1 = self.last_box
        if x1 - x0 < 4 or y1 - y0 < 4:
            self.info_var.set("区域太小，请放大后重新框选")
            return
        # canvas 坐标 -> 原始截图像素坐标（扣除居中偏移 ox/oy）
        ix0 = max(0, int((x0 - self.ox) / self.scale))
        iy0 = max(0, int((y0 - self.oy) / self.scale))
        ix1 = min(self.image.size[0], int((x1 - self.ox) / self.scale))
        iy1 = min(self.image.size[1], int((y1 - self.oy) / self.scale))
        if ix1 <= ix0 or iy1 <= iy0:
            self.info_var.set("框选不在画面范围内，请重新框选")
            return
        crop = self.image.crop((ix0, iy0, ix1, iy1))
        self.on_saved(crop)
        self.destroy()

    def _cancel(self) -> None:
        self.on_cancel()
        self.destroy()


class TemplateCaptureDialog(tk.Toplevel):
    """模板截取主对话框：列出全部模板，逐个框选保存。"""

    def __init__(self, master: tk.Misc, app: Any) -> None:
        super().__init__(master)
        self.app = app
        self.title("模板截取工具")
        self.geometry("760x620")
        self.transient(master)
        self.grab_set()

        try:
            self.config = load_config(None)
        except Exception:
            self.config = load_config(None)
        self._template_metadata = load_template_metadata(user_template_dir())

        tk.Label(self, text="从真实 POS 收银页面截取模板", font=("Arial", 14, "bold")).pack(anchor=tk.W, padx=18, pady=(16, 4))
        tk.Label(
            self,
            text=(
                "1. 先把“伯俊智能POS”打开并停留在收银页面\n"
                "2. 在下方列表选中一个模板，点“截取选中”\n"
                "3. 在弹出的 POS 画面上拖框选中对应区域，点“保存模板”\n"
                "4. 截取的模板保存在用户主目录 OrderEntryBot\\templates，并记录采集时的 DPI 与窗口尺寸；"
                "之后换电脑或改 Windows 缩放/窗口大小会自动按 DPI 等比缩放模板，无需重截"
            ),
            justify=tk.LEFT,
            fg="#5f6b7a",
            font=("Arial", 9),
        ).pack(anchor=tk.W, padx=18)

        body = ttk.Frame(self, padding=12)
        body.pack(fill=tk.BOTH, expand=True)
        columns = ("name", "desc", "status")
        self.tree = ttk.Treeview(body, columns=columns, show="headings", height=14)
        self.tree.heading("name", text="模板名")
        self.tree.heading("desc", text="说明")
        self.tree.heading("status", text="状态")
        self.tree.column("name", width=160, anchor=tk.W)
        self.tree.column("desc", width=420, anchor=tk.W)
        self.tree.column("status", width=120, anchor=tk.CENTER)
        self.tree.pack(fill=tk.BOTH, expand=True)
        for name, desc in TEMPLATE_DESCRIPTIONS.items():
            self.tree.insert("", tk.END, iid=name, values=(name, desc, ""))

        bar = ttk.Frame(self, padding=(12, 4, 12, 12))
        bar.pack(fill=tk.X)
        ttk.Button(bar, text="截取选中", command=self._capture_selected).pack(side=tk.LEFT)
        ttk.Button(bar, text="刷新状态", command=self._refresh_status).pack(side=tk.LEFT, padx=8)
        ttk.Button(bar, text="打开模板目录", command=self._open_dir).pack(side=tk.LEFT)
        ttk.Button(bar, text="关闭", command=self.destroy).pack(side=tk.RIGHT)

        self._refresh_status()

    def _template_filename(self, name: str) -> str | None:
        spec = self.config.pos.templates.get(name)
        return spec.path if spec else None

    def _refresh_status(self) -> None:
        user_dir = user_template_dir()
        for name in TEMPLATE_DESCRIPTIONS:
            filename = self._template_filename(name)
            if not filename:
                self.tree.item(name, values=(name, TEMPLATE_DESCRIPTIONS[name], "未配置"))
                continue
            if (user_dir / filename).exists():
                entry = (self._template_metadata.get("templates") or {}).get(filename)
                if isinstance(entry, dict) and entry.get("reference_dpi"):
                    status = f"✓ 已截取（DPI {int(round(float(entry['reference_dpi'])))}）"
                else:
                    status = "✓ 已截取"
            else:
                resolved = resolve_template_file(self.config.pos.template_dir, filename)
                status = "默认模板" if resolved.exists() else "缺失"
            self.tree.item(name, values=(name, TEMPLATE_DESCRIPTIONS[name], status))

    def _capture_selected(self) -> None:
        selected = self.tree.selection()
        if not selected:
            messagebox.showinfo("提示", "请先在列表中选中一个模板", parent=self)
            return
        name = selected[0]
        filename = self._template_filename(name)
        if not filename:
            messagebox.showerror("错误", f"模板 {name} 未在配置中定义", parent=self)
            return
        self._run_capture(name, filename)

    def _run_capture(self, name: str, filename: str) -> None:
        # 截图只取 POS 窗口矩形。同屏并排时本工具在 POS 右侧，本就不在取景范围；
        # 这里仍在截图前把工具窗口临时隐藏一下，防止用户手动把窗口拖到 POS 上
        # 或其它窗口遮挡导致模板里混入本程序自身的像素。
        self.update_idletasks()
        image: Image.Image | None = None
        error: Exception | None = None
        try:
            self.withdraw()
            self.update_idletasks()
            time.sleep(0.15)
            image = _capture_pos_image(self.config)
        except Exception as exc:
            error = exc
        finally:
            try:
                self.deiconify()
            except Exception:
                pass
        if error is not None or image is None:
            messagebox.showerror("截取失败", str(error), parent=self)
            return

        # 记录采集时的 DPI：模板取自 POS 窗口截图 → 用当前 POS 窗口的 DPI
        capture_dpi = 96
        try:
            pos_window = find_pos_window(self.config)
            hwnd = int(getattr(pos_window, "_hWnd", 0) or 0)
            if hwnd:
                capture_dpi = int(get_window_dpi(hwnd))
        except Exception:
            pass
        capture_size = image.size

        def on_saved(crop: Image.Image) -> None:
            target_dir = user_template_dir()
            target = target_dir / filename
            try:
                target_dir.mkdir(parents=True, exist_ok=True)
                crop.save(target)
            except Exception as exc:
                # 打包成 --windowed 程序后没有控制台，异常不能静默：
                # 明确弹窗告诉用户写入失败的原因和目录。
                messagebox.showerror(
                    "保存模板失败",
                    f"写入失败: {type(exc).__name__}: {exc}\n目录: {target_dir}\n\n"
                    "如果程序当前放在受限制的文件夹里（例如某些沙箱工作区、只读目录），"
                    "请把整个 OrderEntryBot 文件夹复制到普通目录（如桌面）后再运行。",
                    parent=self,
                )
                return
            try:
                record_template_capture(
                    target_dir,
                    filename,
                    reference_dpi=capture_dpi,
                    window_width=capture_size[0],
                    window_height=capture_size[1],
                )
                self._template_metadata = load_template_metadata(target_dir)
            except Exception as exc:
                try:
                    self.app._append_log(f"写入模板元数据失败（模板仍已保存）: {exc}", "warning")
                except Exception:
                    pass
            self._refresh_status()
            self.after(60, lambda: messagebox.showinfo("已保存", f"{name} 已保存到\n{target}", parent=self))

        def on_cancel() -> None:
            pass

        _RegionSelectDialog(self, image, on_saved, on_cancel)

    def _open_dir(self) -> None:
        target_dir = user_template_dir()
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            messagebox.showerror(
                "无法创建模板目录",
                f"{target_dir}\n{type(exc).__name__}: {exc}\n\n"
                "如果程序当前放在受限制的文件夹里（例如某些沙箱工作区、只读目录），"
                "请把整个 OrderEntryBot 文件夹复制到普通目录（如桌面）后再运行。",
                parent=self,
            )
            return
        try:
            os.startfile(str(target_dir))  # type: ignore[attr-defined]
            return
        except Exception as first_exc:
            # 个别环境下 ShellExecute 打不开目录：退回直接用 explorer.exe 打开
            try:
                subprocess.Popen(["explorer.exe", str(target_dir)])
                return
            except Exception as second_exc:
                messagebox.showerror(
                    "无法打开", f"{target_dir}\n{first_exc}\n{second_exc}", parent=self
                )
