from __future__ import annotations

import ctypes
import queue
import re
import threading
import time
import traceback
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from .config import AppConfig, load_config
from .driver_factory import create_driver
from .entry_status import filter_pending_orders, load_status_map, status_path as entry_status_path
from .excel_reader import OrderExcelError, load_orders
from .logger import setup_logging
from .models import Order, OrderResult, OrderStatus
from .template_capture import TemplateCaptureDialog
from .window_layout import (
    compute_right_side_layout,
    find_pos_window,
    get_monitor_work_area,
    get_window_rect,
)
from .workflow import OrderEntryWorkflow


DEFAULT_CONFIG_PATH = Path("config/local.json")

# 窗口窄于该宽度时切换紧凑布局（头部按钮换行、操作按钮折成两行），
# 保证在非 4K 显示器上「POS 占左、本软件占右」的并排用法也能完整显示。
COMPACT_WINDOW_WIDTH = 900


def _load_app_config() -> AppConfig:
    """加载 ``config/local.json``（如果存在），使 GUI 和 CLI 共享配置。"""

    if DEFAULT_CONFIG_PATH.exists():
        return load_config(DEFAULT_CONFIG_PATH)
    return load_config(None)


class OrderEntryApp(tk.Tk):
    """用于 Excel 预览和伯俊 POS 批量录入的操作员界面。"""

    def __init__(self) -> None:
        super().__init__()
        # 启动时就加载配置：窗口布局（贴靠 POS 右侧）在后台线程启动前就要用到。
        try:
            self.app_config = _load_app_config()
        except Exception:
            # 配置损坏不应导致界面起不来：回退默认配置，后台线程启动时会再报具体错误。
            self.app_config = AppConfig()
        self.title("自动录单助手")
        self.geometry("1440x900")
        self.minsize(
            max(480, int(self.app_config.window_layout_min_width_px)),
            max(480, int(self.app_config.window_layout_min_height_px)),
        )

        self.queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.workflow: OrderEntryWorkflow | None = None
        self.worker: threading.Thread | None = None
        self.orders: list[Order] = []
        self.total_orders = 0
        self.success_count = 0
        self.failed_count = 0
        self.skipped_count = 0
        self.item_not_found_count = 0
        self.started_monotonic: float | None = None

        self.excel_var = tk.StringVar(value="")
        self.pos_status_var = tk.StringVar(value="正在校验")
        self.file_size_var = tk.StringVar(value="文件大小：—")
        self.order_count_var = tk.StringVar(value="订单数量：—")
        self.current_status_var = tk.StringVar(value="就绪")
        self.processed_var = tk.StringVar(value="已处理 0 / 0")
        self.success_rate_var = tk.StringVar(value="成功率 —")
        self.progress_text_var = tk.StringVar(value="进度 0%")
        self.remaining_var = tk.StringVar(value="预计剩余时间：—")

        self._configure_style()
        self._build_ui()
        self._set_action_state("idle")
        self._compact_mode = False
        self.bind("<Configure>", self._on_window_configure)
        self.after(100, self._poll_queue)
        # 启动后自动把本窗口贴靠到 POS 窗口右侧（同一显示器，POS 完整可见）
        self.after(250, self._arrange_beside_pos)
        self.after(300, self._check_pos_on_startup)

    def _configure_style(self) -> None:
        self.configure(bg="#f6f7fb")
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("Root.TFrame", background="#f6f7fb")
        style.configure("Header.TFrame", background="#ffffff")
        style.configure("Card.TFrame", background="#ffffff", relief="solid", borderwidth=1)
        style.configure("CardTitle.TLabel", background="#ffffff", foreground="#111827", font=("Arial", 11, "bold"))
        style.configure("Muted.TLabel", background="#ffffff", foreground="#5f6b7a", font=("Arial", 10))
        style.configure("HeaderTitle.TLabel", background="#ffffff", foreground="#111827", font=("Arial", 17, "bold"))
        style.configure("HeaderSub.TLabel", background="#ffffff", foreground="#5f6b7a", font=("Arial", 10))
        style.configure("Status.TLabel", background="#eef2ff", foreground="#2563eb", font=("Arial", 10, "bold"), padding=(10, 4))
        style.configure("Connected.TLabel", background="#f1f5f9", foreground="#334155", font=("Arial", 10), padding=(10, 4))
        style.configure("Primary.TButton", background="#4056e8", foreground="#ffffff", font=("Arial", 10, "bold"), padding=(16, 8))
        style.map("Primary.TButton", background=[("active", "#3548cf")], foreground=[("disabled", "#d1d5db")])
        style.configure("Danger.TButton", background="#dc2626", foreground="#ffffff", font=("Arial", 10, "bold"), padding=(16, 8))
        style.map("Danger.TButton", background=[("active", "#b91c1c")])
        style.configure("Plain.TButton", background="#ffffff", foreground="#111827", font=("Arial", 10), padding=(16, 8))
        style.configure("DisabledLike.TButton", background="#eef0f4", foreground="#374151", font=("Arial", 10), padding=(16, 8))
        style.configure("Horizontal.TProgressbar", troughcolor="#f0f1f5", background="#4056e8", bordercolor="#f0f1f5", lightcolor="#4056e8", darkcolor="#4056e8")

    def _build_ui(self) -> None:
        root = ttk.Frame(self, style="Root.TFrame")
        root.pack(fill=tk.BOTH, expand=True)
        self._build_header(root)

        self.content = ttk.Frame(root, style="Root.TFrame", padding=(24, 24, 24, 0))
        # 上面信息区（文件、按钮、进度）只占它需要的高度，不参与纵向拉伸；
        # 把剩余的高度全部留给下面的运行日志。
        self.content.pack(fill=tk.X, expand=False)
        self._build_excel_card(self.content)
        self._build_action_card(self.content)
        self._build_progress_card(self.content)

        self._build_log_panel(root)

    def _build_header(self, parent: ttk.Frame) -> None:
        self.header = ttk.Frame(parent, style="Header.TFrame", padding=(24, 14, 24, 14))
        self.header.pack(fill=tk.X)

        # 宽屏时「图标+标题」与右侧按钮同一行；窄屏时按钮换到标题下方第二行。
        self.header_identity = ttk.Frame(self.header, style="Header.TFrame")
        icon = tk.Canvas(self.header_identity, width=36, height=36, bg="#ffffff", highlightthickness=0)
        icon.pack(side=tk.LEFT, padx=(0, 12))
        icon.create_oval(2, 2, 34, 34, fill="#4056e8", outline="#4056e8")
        icon.create_rectangle(12, 10, 24, 26, outline="#ffffff", width=2)
        icon.create_line(15, 15, 21, 15, fill="#ffffff", width=2)
        icon.create_line(15, 20, 21, 20, fill="#ffffff", width=2)

        titles = ttk.Frame(self.header_identity, style="Header.TFrame")
        titles.pack(side=tk.LEFT)
        ttk.Label(titles, text="自动录单助手", style="HeaderTitle.TLabel").pack(anchor=tk.W)
        ttk.Label(titles, text="Auto Order Entry", style="HeaderSub.TLabel").pack(anchor=tk.W)

        self.header_actions = ttk.Frame(self.header, style="Header.TFrame")
        self.pos_badge = ttk.Label(self.header_actions, textvariable=self.pos_status_var, style="Connected.TLabel")
        self.pos_badge.pack(side=tk.RIGHT)
        ttk.Button(self.header_actions, text="⇥ 贴靠 POS 右侧", style="Plain.TButton", command=self._dock_beside_pos_clicked).pack(side=tk.RIGHT, padx=(0, 12))
        ttk.Button(self.header_actions, text="✂ 模板截取", style="Plain.TButton", command=self._open_template_capture).pack(side=tk.RIGHT, padx=(0, 12))

        self.header_identity.pack(side=tk.LEFT)
        self.header_actions.pack(side=tk.RIGHT)

    def _build_excel_card(self, parent: ttk.Frame) -> None:
        self.excel_card = card = ttk.Frame(parent, style="Card.TFrame", padding=(22, 20, 22, 20))
        card.pack(fill=tk.X, pady=(0, 20))
        ttk.Label(card, text="▣  Excel 数据源", style="CardTitle.TLabel").pack(anchor=tk.W, pady=(0, 14))

        row = ttk.Frame(card, style="Card.TFrame")
        row.pack(fill=tk.X)
        self.excel_entry = ttk.Entry(row, textvariable=self.excel_var, font=("Arial", 11))
        self.excel_entry.pack(side=tk.LEFT, fill=tk.X, expand=True, ipady=9)
        ttk.Button(row, text="选择文件", style="Plain.TButton", command=self._choose_excel).pack(side=tk.LEFT, padx=(12, 0))

        meta = ttk.Frame(card, style="Card.TFrame")
        meta.pack(fill=tk.X, pady=(12, 0))
        ttk.Label(meta, textvariable=self.file_size_var, style="Muted.TLabel").pack(side=tk.LEFT)
        ttk.Label(meta, text="     #", style="Muted.TLabel").pack(side=tk.LEFT)
        ttk.Label(meta, textvariable=self.order_count_var, style="Muted.TLabel").pack(side=tk.LEFT)

    def _build_action_card(self, parent: ttk.Frame) -> None:
        self.action_card = card = ttk.Frame(parent, style="Card.TFrame", padding=(16, 16, 16, 16))
        card.pack(fill=tk.X, pady=(0, 20))
        # 宽屏时两行并排成一行；窄屏时第二行折到下面（见 _apply_responsive_layout）。
        self.action_row_primary = ttk.Frame(card, style="Card.TFrame")
        self.action_row_secondary = ttk.Frame(card, style="Card.TFrame")
        self.preview_button = ttk.Button(self.action_row_primary, text="◉  预览订单", style="Plain.TButton", command=self.preview_orders)
        self.preview_button.pack(side=tk.LEFT)
        ttk.Separator(self.action_row_primary, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=12)
        self.start_button = ttk.Button(self.action_row_primary, text="▷  开始录单", style="Primary.TButton", command=self.start)
        self.start_button.pack(side=tk.LEFT)
        self.pause_button = ttk.Button(self.action_row_secondary, text="Ⅱ  暂停录单", style="Plain.TButton", command=self.pause)
        self.pause_button.pack(side=tk.LEFT, padx=(0, 12))
        self.resume_button = ttk.Button(self.action_row_secondary, text="◉  继续录单", style="Plain.TButton", command=self.resume)
        self.resume_button.pack(side=tk.LEFT, padx=(0, 12))
        self.stop_button = ttk.Button(self.action_row_secondary, text="□  停止录单", style="Danger.TButton", command=self.stop)
        self.stop_button.pack(side=tk.LEFT)

        self.action_row_primary.pack(side=tk.LEFT)
        self.action_row_secondary.pack(side=tk.LEFT, padx=(12, 0))

    def _on_window_configure(self, event: tk.Event) -> None:
        """窗口宽度变化时切换紧凑/常规布局。"""

        # 子控件的 <Configure> 也会经 bindtags 冒泡到顶层窗口，这里只关心窗口本身。
        if event.widget is not self or event.width <= 1:
            return
        compact = int(event.width) < COMPACT_WINDOW_WIDTH
        if compact == self._compact_mode:
            return
        self._compact_mode = compact
        self._apply_responsive_layout()

    def _apply_responsive_layout(self) -> None:
        """按当前宽度重排头部与操作按钮，并收紧窄屏下的内边距。"""

        compact = self._compact_mode

        self.header_identity.pack_forget()
        self.header_actions.pack_forget()
        self.action_row_primary.pack_forget()
        self.action_row_secondary.pack_forget()

        if compact:
            self.header.configure(padding=(14, 10, 14, 10))
            self.header_identity.pack(side=tk.TOP, anchor=tk.W)
            self.header_actions.pack(side=tk.TOP, anchor=tk.W, pady=(8, 0))
            self.content.configure(padding=(12, 12, 12, 0))
            self.excel_card.configure(padding=(12, 12, 12, 12))
            self.action_card.configure(padding=(12, 12, 12, 12))
            self.progress_card.configure(padding=(12, 12, 12, 12))
            self.action_row_primary.pack(side=tk.TOP, fill=tk.X)
            self.action_row_secondary.pack(side=tk.TOP, fill=tk.X, pady=(10, 0))
        else:
            self.header.configure(padding=(24, 14, 24, 14))
            self.header_identity.pack(side=tk.LEFT)
            self.header_actions.pack(side=tk.RIGHT)
            self.content.configure(padding=(24, 24, 24, 0))
            self.excel_card.configure(padding=(22, 20, 22, 20))
            self.action_card.configure(padding=(16, 16, 16, 16))
            self.progress_card.configure(padding=(22, 20, 22, 20))
            self.action_row_primary.pack(side=tk.LEFT)
            self.action_row_secondary.pack(side=tk.LEFT, padx=(12, 0))

    def _set_action_state(self, state: str) -> None:
        """根据 idle/running/paused/stopping 状态启用/禁用操作按钮。"""

        states = {
            "idle": {"preview": tk.NORMAL, "start": tk.NORMAL, "pause": tk.DISABLED, "resume": tk.DISABLED, "stop": tk.DISABLED},
            "running": {"preview": tk.DISABLED, "start": tk.DISABLED, "pause": tk.NORMAL, "resume": tk.DISABLED, "stop": tk.NORMAL},
            "paused": {"preview": tk.DISABLED, "start": tk.DISABLED, "pause": tk.DISABLED, "resume": tk.NORMAL, "stop": tk.NORMAL},
            "stopping": {"preview": tk.DISABLED, "start": tk.DISABLED, "pause": tk.DISABLED, "resume": tk.DISABLED, "stop": tk.DISABLED},
        }
        mapping = states[state]
        self.preview_button.configure(state=mapping["preview"])
        self.start_button.configure(state=mapping["start"])
        self.pause_button.configure(state=mapping["pause"])
        self.resume_button.configure(state=mapping["resume"])
        self.stop_button.configure(state=mapping["stop"])

    def _build_progress_card(self, parent: ttk.Frame) -> None:
        self.progress_card = card = ttk.Frame(parent, style="Card.TFrame", padding=(22, 20, 22, 20))
        card.pack(fill=tk.X, pady=(0, 20))

        top = ttk.Frame(card, style="Card.TFrame")
        top.pack(fill=tk.X, pady=(0, 16))
        ttk.Label(top, text="当前状态", style="Muted.TLabel").pack(side=tk.LEFT)
        ttk.Label(top, textvariable=self.current_status_var, style="Status.TLabel").pack(side=tk.LEFT, padx=(10, 0))
        ttk.Label(top, textvariable=self.success_rate_var, style="Muted.TLabel").pack(side=tk.RIGHT)
        ttk.Label(top, textvariable=self.processed_var, style="Muted.TLabel").pack(side=tk.RIGHT, padx=(0, 24))

        self.progress = ttk.Progressbar(card, maximum=100, value=0, style="Horizontal.TProgressbar")
        self.progress.pack(fill=tk.X)

        bottom = ttk.Frame(card, style="Card.TFrame")
        bottom.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(bottom, textvariable=self.progress_text_var, style="Muted.TLabel").pack(side=tk.LEFT)
        ttk.Label(bottom, textvariable=self.remaining_var, style="Muted.TLabel").pack(side=tk.RIGHT)

    def _build_log_panel(self, parent: ttk.Frame) -> None:
        panel = ttk.Frame(parent, style="Header.TFrame")
        # 运行日志是最需要给用户看的部分：固定上面信息区后，日志面板占满剩余空间。
        panel.pack(fill=tk.BOTH, expand=True)
        title = ttk.Frame(panel, style="Header.TFrame", padding=(24, 14, 24, 8))
        title.pack(fill=tk.X)
        ttk.Label(title, text=">_  运行日志", style="CardTitle.TLabel").pack(anchor=tk.W)

        # height 只是最小请求高度；配合 expand=True，窗口变大时日志框会跟着长高。
        self.log = tk.Text(panel, height=11, wrap=tk.WORD, bg="#ffffff", fg="#1f2937", relief=tk.FLAT, padx=18, pady=10, font=("Consolas", 10))
        self.log.pack(fill=tk.BOTH, expand=True)
        self.log.tag_configure("info", foreground="#2563eb")
        self.log.tag_configure("success", foreground="#16a34a")
        self.log.tag_configure("error", foreground="#dc2626")
        self.log.tag_configure("warning", foreground="#f97316")

    def _choose_excel(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("Excel", "*.xlsx *.xlsm"), ("All files", "*.*")])
        if path:
            self.excel_var.set(path)
            self._load_excel_metadata(show_error=True)

    def _load_excel_metadata(self, show_error: bool = False) -> bool:
        path = self.excel_var.get().strip()
        if not path:
            self.file_size_var.set("文件大小：—")
            self.order_count_var.set("订单数量：—")
            return False
        try:
            excel_path = Path(path)
            self.orders, summary = load_orders(excel_path)
            # 断点续传：再叠加 outputs/entry_status.json 这条权威状态通道，
            # 把已经成功录入过的订单从本次队列里剔除，省掉手工删行的步骤。
            status_map = load_status_map(entry_status_path(_load_app_config().output_dir))
            pending, completed = filter_pending_orders(self.orders, status_map)
            self.orders = pending
            size = excel_path.stat().st_size if excel_path.exists() else 0
            self.total_orders = len(pending)
            self.file_size_var.set(f"文件大小：{_format_size(size)}")
            self.order_count_var.set(f"订单数量：{len(pending)}")
            self.processed_var.set(f"已处理 0 / {len(pending)}")
            self._append_log(f"成功解析 Excel，共 {len(pending)} 条订单，{summary.item_count} 个商品", "success")
            if completed:
                self._append_log(
                    f"断点续传：已跳过 {len(completed)} 条此前录入成功的订单（来源："
                    + "、".join(sorted(set(completed.values())))
                    +                     "）",
                    "warning",
                )
            for warning in summary.warnings:
                self._append_log(f"Excel 警告：{warning}", "warning")
            return True
        except Exception as exc:
            if show_error:
                messagebox.showerror("读取失败", str(exc))
            self._append_log(f"Excel 解析失败：{exc}", "error")
            return False

    def preview_orders(self) -> None:
        if not self._load_excel_metadata(show_error=True):
            return
        self._show_preview_dialog(self.orders)

    def _open_template_capture(self) -> None:
        try:
            TemplateCaptureDialog(self, self)
        except Exception as exc:
            messagebox.showerror("打开失败", str(exc))

    # ------------------------------------------------------------------
    # 同屏并排布局：POS 在左完整显示，本软件贴在它右侧的剩余空间
    # ------------------------------------------------------------------

    def _layout_enabled(self) -> bool:
        return str(self.app_config.window_layout or "").strip().lower() not in (
            "",
            "off",
            "none",
            "disabled",
        )

    def _dock_beside_pos_clicked(self) -> None:
        self._arrange_beside_pos(show_error=True)

    def _arrange_beside_pos(self, show_error: bool = False) -> bool:
        """把本窗口移动到 POS 窗口右侧（不改变 POS 窗口的位置和大小）。

        约束：两者在同一块显示器上；本窗口不与 POS 窗口重叠（POS 完整可见）；
        本窗口完全落在该显示器的工作区（不压任务栏）。右侧空间不够时不会
        强行覆盖 POS，而是提示先调整 POS 窗口后重试。
        """

        if not self._layout_enabled():
            return False
        config = self.app_config
        try:
            pos = find_pos_window(config.pos)
        except Exception as exc:
            message = f"查找 POS 窗口失败: {exc}"
            self._append_log(f"未贴靠 POS：{message}", "warning")
            if show_error:
                messagebox.showwarning("无法贴靠 POS 右侧", message, parent=self)
            return False
        if pos is None:
            message = "未检测到可见且未最小化的伯俊智能POS窗口"
            self._append_log(f"未贴靠 POS：{message}", "warning")
            if show_error:
                messagebox.showwarning(
                    "无法贴靠 POS 右侧",
                    f"{message}。请先打开 POS 并保持它停靠在收银页面，再点「贴靠 POS 右侧」。",
                    parent=self,
                )
            return False

        work_area = get_monitor_work_area(pos.hwnd)
        if work_area is None:
            message = "无法读取 POS 所在显示器的工作区"
            self._append_log(f"未贴靠 POS：{message}", "warning")
            if show_error:
                messagebox.showwarning("无法贴靠 POS 右侧", message, parent=self)
            return False
        layout = compute_right_side_layout(
            work_area,
            pos.rect,
            gap=config.window_layout_gap_px,
            margin=config.window_layout_margin_px,
            min_width=config.window_layout_min_width_px,
            min_height=config.window_layout_min_height_px,
        )
        if not layout.ok:
            message = (
                f"{layout.message}。请先把 POS 窗口调窄或向左移动，"
                "为「自动录单助手」让出空间后再点「贴靠 POS 右侧」。"
            )
            self._append_log(f"未贴靠 POS：{message}", "warning")
            if show_error:
                messagebox.showwarning("无法贴靠 POS 右侧", message, parent=self)
            return False

        # Tk 的 geometry 宽高是客户区尺寸；Windows 实际窗口还会加上标题栏和
        # 边框（在本机 150% 缩放下约多 22px 宽、56px 高）。先按计算值设置一次，
        # 量出实际外框后把多出来的部分从宽高里扣掉，保证外框也不超出工作区、
        # 不压到 POS。
        target_width = layout.width
        target_height = layout.height
        actual = None
        try:
            if self.state() == "zoomed":
                self.state("normal")
            for _ in range(3):
                self.geometry(f"{target_width}x{target_height}+{layout.x}+{layout.y}")
                self.update_idletasks()
                frame = self.wm_frame()
                actual = get_window_rect(int(str(frame), 16)) if frame else None
                if actual is None:
                    break
                overflow_right = max(0, actual.right - (work_area.right - config.window_layout_margin_px))
                overflow_bottom = max(0, actual.bottom - (work_area.bottom - config.window_layout_margin_px))
                if overflow_right == 0 and overflow_bottom == 0:
                    break
                new_width = max(config.window_layout_min_width_px, target_width - overflow_right)
                new_height = max(config.window_layout_min_height_px, target_height - overflow_bottom)
                if new_width == target_width and new_height == target_height:
                    break
                target_width, target_height = new_width, new_height
        except tk.TclError as exc:
            self._append_log(f"贴靠 POS 右侧失败: {exc}", "error")
            if show_error:
                messagebox.showwarning("无法贴靠 POS 右侧", str(exc), parent=self)
            return False

        actual_text = ""
        if actual is not None:
            actual_text = f"，实际外框=({actual.left},{actual.top},{actual.width}x{actual.height})"
            if actual.intersects(pos.rect):
                self._append_log(
                    f"警告：贴靠后本窗口 {actual.as_tuple()} 与 POS 窗口 {pos.rect.as_tuple()} 有重叠，请手动调整",
                    "warning",
                )
            elif not work_area.contains(actual):
                self._append_log(
                    f"警告：贴靠后本窗口 {actual.as_tuple()} 超出显示器工作区 {work_area.as_tuple()}，请手动调整",
                    "warning",
                )
        self._append_log(
            f"已把自动录单助手贴靠在 POS 右侧：POS=({pos.rect.left},{pos.rect.top},{pos.rect.width}x{pos.rect.height})"
            f"，目标=({layout.x},{layout.y},{target_width}x{target_height}){actual_text}",
            "success",
        )
        if not layout.pos_fully_visible:
            self._append_log(
                "提示：POS 窗口当前未完全落在显示器工作区内，请确认 POS 是否被任务栏/屏幕边缘遮挡",
                "warning",
            )
        return True

    def _show_preview_dialog(self, orders: list[Order]) -> None:
        dialog = tk.Toplevel(self)
        dialog.title("预览订单")
        # 预览弹窗限制在本软件窗口的范围内，避免同屏并排时弹窗盖住 POS。
        available_width = max(520, self.winfo_width() - 40)
        available_height = max(420, self.winfo_height() - 60)
        dialog_width = min(1120, available_width)
        dialog_height = min(640, available_height)
        dialog_x = self.winfo_rootx() + max(0, (self.winfo_width() - dialog_width) // 2)
        dialog_y = self.winfo_rooty() + max(0, (self.winfo_height() - dialog_height) // 2)
        dialog.geometry(f"{dialog_width}x{dialog_height}+{dialog_x}+{dialog_y}")
        dialog.transient(self)
        dialog.grab_set()

        root = ttk.Frame(dialog, padding=16)
        root.pack(fill=tk.BOTH, expand=True)
        ttk.Label(root, text=f"共 {len(orders)} 条订单，请核对后再开始录单", font=("Arial", 12, "bold")).pack(anchor=tk.W, pady=(0, 10))

        order_columns = ("order_no", "date", "total", "items", "payment")
        # 窄窗口下弹窗也窄，表格用横向滚动条保证列不被裁掉。
        order_wrap = ttk.Frame(root)
        order_wrap.pack(fill=tk.X)
        order_table = ttk.Treeview(order_wrap, columns=order_columns, show="headings", height=9)
        for column, heading, width in zip(order_columns, ("订单号", "日期", "订单实收", "商品数", "支付方式"), (170, 110, 100, 80, 120), strict=True):
            order_table.heading(column, text=heading)
            order_table.column(column, width=width, anchor=tk.W)
        order_xscroll = ttk.Scrollbar(order_wrap, orient=tk.HORIZONTAL, command=order_table.xview)
        order_table.configure(xscrollcommand=order_xscroll.set)
        order_xscroll.pack(side=tk.BOTTOM, fill=tk.X)
        order_table.pack(fill=tk.X)
        for index, order in enumerate(orders):
            # 用行索引作为 iid：解析时会拒绝重复订单号，但基于索引的 id 可确保对话框的健壮性。
            order_table.insert("", tk.END, iid=str(index), values=(order.order_no, order.order_date.isoformat(), order.total_received, order.item_count, order.payment_method))

        ttk.Label(root, text="商品明细", font=("Arial", 11, "bold")).pack(anchor=tk.W, pady=(16, 8))
        item_columns = ("order_no", "barcode", "quantity", "size_color", "item_received", "row")
        item_wrap = ttk.Frame(root)
        item_wrap.pack(fill=tk.BOTH, expand=True)
        item_table = ttk.Treeview(item_wrap, columns=item_columns, show="headings", height=12)
        for column, heading, width in zip(item_columns, ("订单号", "条码/SKU", "数量", "尺码/颜色", "商品实收", "Excel行"), (170, 190, 70, 180, 100, 70), strict=True):
            item_table.heading(column, text=heading)
            item_table.column(column, width=width, anchor=tk.W)
        item_xscroll = ttk.Scrollbar(item_wrap, orient=tk.HORIZONTAL, command=item_table.xview)
        item_table.configure(xscrollcommand=item_xscroll.set)
        item_xscroll.pack(side=tk.BOTTOM, fill=tk.X)
        item_table.pack(fill=tk.BOTH, expand=True)

        def populate_items(selected_order_no: str | None = None) -> None:
            item_table.delete(*item_table.get_children())
            shown = [order for order in orders if selected_order_no in (None, order.order_no)]
            for order in shown:
                for item in order.items:
                    item_table.insert("", tk.END, values=(order.order_no, item.barcode, item.quantity, item.size_color, item.item_received or "", item.row_number))

        def on_select(_event: object) -> None:
            selected = order_table.selection()
            populate_items(orders[int(selected[0])].order_no if selected else None)

        order_table.bind("<<TreeviewSelect>>", on_select)
        populate_items(None)
        ttk.Button(root, text="关闭", command=dialog.destroy).pack(anchor=tk.E, pady=(12, 0))

    def start(self) -> None:
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("正在运行", "任务已经在运行")
            return
        if not self._load_excel_metadata(show_error=True):
            return
        if not self.orders:
            messagebox.showwarning("没有订单", "请先选择并解析订单 Excel")
            return
        # 开始真实操作前把本窗口贴靠到 POS 右侧（同一显示器、POS 完整可见）。
        # 贴靠失败就不开始：窗口若盖住 POS，视觉识别/点击都会受影响。
        if self._layout_enabled() and not self._arrange_beside_pos(show_error=False):
            messagebox.showwarning(
                "请先调整 POS 窗口",
                "未能把「自动录单助手」放到伯俊智能POS窗口的右侧（未找到 POS，或右侧可用空间不足）。\n"
                "请把 POS 窗口调窄/移到显示器左侧，留出至少 "
                f"{self.app_config.window_layout_min_width_px}px 宽的空间后，"
                "点「贴靠 POS 右侧」或重新开始录单。\n"
                "（如不需要自动贴靠，可在 config/local.json 中把 window_layout 设为 off。）",
                parent=self,
            )
            return
        self.success_count = 0
        self.failed_count = 0
        self.skipped_count = 0
        self.item_not_found_count = 0
        self.started_monotonic = time.monotonic()
        self.progress.configure(value=0)
        self.current_status_var.set("运行中")
        self._set_action_state("running")
        self._update_progress_numbers(processed=0)
        self.worker = threading.Thread(target=self._run_worker, daemon=True)
        self.worker.start()

    def pause(self) -> None:
        if self.workflow:
            self.workflow.pause()
            self.current_status_var.set("已暂停")
            self._set_action_state("paused")

    def resume(self) -> None:
        if self.workflow:
            self.workflow.resume()
            self.current_status_var.set("运行中")
            self._set_action_state("running")

    def stop(self) -> None:
        if self.workflow:
            self.workflow.stop()
            self.current_status_var.set("停止中")
            self._set_action_state("stopping")

    def _run_worker(self) -> None:
        try:
            config = _load_app_config()
            output_dir = Path(config.output_dir)
            logger, log_path = setup_logging(output_dir)
            if DEFAULT_CONFIG_PATH.exists():
                self.queue.put(("log", f"已加载配置文件: {DEFAULT_CONFIG_PATH}"))
            driver = create_driver(config)
            self.workflow = OrderEntryWorkflow(
                driver=driver,
                output_dir=output_dir,
                screenshot_dir=Path(config.screenshot_dir),
                logger=logger,
                progress_callback=lambda msg: self.queue.put(("log", msg)),
                result_callback=lambda result: self.queue.put(("result", result)),
                # 传入源 Excel，批次结束后回写「录单状态」列，便于人工核对与续传
                source_path=self.excel_var.get().strip() or None,
            )
            self.queue.put(("log", f"日志文件: {log_path}"))
            results = self.workflow.run(self.orders)
            self.queue.put(("done", results))
        except OrderExcelError as exc:
            self.queue.put(("error", str(exc)))
        except Exception as exc:
            self.queue.put(("error", f"运行失败: {exc}"))

    def _check_pos_on_startup(self) -> None:
        threading.Thread(target=self._check_pos_worker, daemon=True).start()

    def _check_pos_worker(self) -> None:
        try:
            config = _load_app_config()
            config.pos.startup_timeout_seconds = 10.0
            driver = create_driver(config)
            driver.connect()
            driver.prepare_cashier()
            driver.close()
            self.queue.put(("pos", "客户端已连接"))
            self.queue.put(("log", "伯俊智能POS已打开并停留在收银页面"))
        except Exception as exc:
            self.queue.put(("pos", "客户端未就绪"))
            self.queue.put(("log", f"伯俊智能POS校验失败：{exc}"))

    def _poll_queue(self) -> None:
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "log":
                    self._append_log(str(payload), _log_tag(str(payload)))
                elif kind == "result":
                    self._handle_result(payload)
                elif kind == "done":
                    results = payload if isinstance(payload, list) else []
                    if self.workflow and self.workflow.stopped:
                        self.current_status_var.set("已停止")
                        self._append_log(f"批次已停止，结果 {len(results)} 条", "warning")
                    elif self.failed_count:
                        self.current_status_var.set("失败")
                        self._append_log(f"批次因失败终止，结果 {len(results)} 条", "error")
                    else:
                        self.current_status_var.set("已完成")
                        self._append_log(f"完成，结果 {len(results)} 条", "success")
                        if self.item_not_found_count:
                            self._append_log(
                                f"其中 {self.item_not_found_count} 单因条码查不到被跳过，需人工处理",
                                "warning",
                            )
                    self._set_action_state("idle")
                elif kind == "error":
                    self.current_status_var.set("失败")
                    self._append_log(str(payload), "error")
                    self._set_action_state("idle")
                    messagebox.showerror("错误", str(payload))
                elif kind == "pos":
                    self.pos_status_var.set(str(payload))
        except queue.Empty:
            pass
        self.after(100, self._poll_queue)

    def _handle_result(self, payload: object) -> None:
        result = payload
        if not isinstance(result, OrderResult):
            return
        if result.status == OrderStatus.SUCCESS:
            self.success_count += 1
        elif result.status == OrderStatus.FAILED:
            self.failed_count += 1
            self.current_status_var.set("失败")
        elif result.status == OrderStatus.SKIPPED:
            self.skipped_count += 1
        elif result.status == OrderStatus.ITEM_NOT_FOUND:
            self.item_not_found_count += 1
            self.current_status_var.set("条码查不到，已跳过")
        processed = (
            self.success_count
            + self.failed_count
            + self.skipped_count
            + self.item_not_found_count
        )
        self._update_progress_numbers(processed)

    def _update_progress_numbers(self, processed: int) -> None:
        total = max(self.total_orders, len(self.orders))
        ratio = 0 if total == 0 else processed / total
        self.progress.configure(value=ratio * 100)
        self.processed_var.set(f"已处理 {processed} / {total}")
        self.progress_text_var.set(f"进度 {ratio * 100:.0f}%")
        self.success_rate_var.set("成功率 —" if processed == 0 else f"成功率 {self.success_count / processed * 100:.0f}%")
        if self.started_monotonic and processed > 0 and processed < total:
            elapsed = time.monotonic() - self.started_monotonic
            remaining = elapsed / processed * (total - processed)
            self.remaining_var.set(f"预计剩余时间：{_format_seconds(remaining)}")
        elif processed >= total and total > 0:
            self.remaining_var.set("预计剩余时间：0秒")
        else:
            self.remaining_var.set("预计剩余时间：—")

    def _append_log(self, text: str, tag: str = "info") -> None:
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}]  {text}\n"
        self.log.insert(tk.END, line, tag)
        self.log.see(tk.END)
        if text:
            self.current_status_var.set(_short_status(text))

    def report_callback_exception(self, exc, val, tb) -> None:
        """Tk 按钮回调里的异常不再静默，而是弹窗 + 写入 logs/ui-errors.log。

        PyInstaller 的 --windowed 程序没有控制台，Tk 默认把回调异常打到
        stderr（此时可能是 None）——用户看到的现象就是「点按钮没反应」。
        """

        detail = "".join(traceback.format_exception(exc, val, tb))
        message = f"{type(val).__name__}: {val}"
        try:
            self._append_log(f"界面操作出错: {message}", "error")
        except Exception:
            pass
        try:
            log_dir = Path("logs")
            log_dir.mkdir(parents=True, exist_ok=True)
            with open(log_dir / "ui-errors.log", "a", encoding="utf-8") as fp:
                fp.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n{detail}\n")
        except Exception:
            pass
        try:
            messagebox.showerror("操作失败", f"{message}\n\n{detail[-1500:]}")
        except Exception:
            pass


def _format_size(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / 1024 / 1024:.1f} MB"


def _format_seconds(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds}秒"
    minutes, sec = divmod(seconds, 60)
    return f"{minutes}分{sec}秒"


def _log_tag(text: str) -> str:
    if any(word in text for word in ("失败", "错误", "超时", "未识别")):
        return "error"
    if any(word in text for word in ("警告", "降级", "兜底")):
        return "warning"
    if any(word in text for word in ("成功", "完成", "已连接", "校验通过")):
        return "success"
    return "info"


def _short_status(text: str) -> str:
    text = re.sub(r"^\[[^\]]+\]\s*", "", text).strip()
    return text[:28] + ("..." if len(text) > 28 else "")


def _enable_dpi_awareness() -> None:
    """设为 per-monitor DPI 感知，使窗口坐标与屏幕截图统一为物理像素。

    外接屏常启用 200% 缩放：非 DPI 感知进程的 GetWindowRect 返回逻辑坐标，
    与 ImageGrab 的物理像素不一致，导致按窗口矩形裁剪时左右/上下错位、缺图。
    必须在创建 Tk 根窗口之前调用。
    """
    # 优先 PER_MONITOR_AWARE（已在本机验证可用），失败再尝试 V2 / 系统级
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
        return
    except Exception:
        pass
    try:
        if ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return
    except Exception:
        pass
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass


def main() -> None:
    _enable_dpi_awareness()
    app = OrderEntryApp()
    app.mainloop()


if __name__ == "__main__":
    main()
