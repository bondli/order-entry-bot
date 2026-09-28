from __future__ import annotations

import ctypes
import queue
import re
import threading
import time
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
from .workflow import OrderEntryWorkflow


DEFAULT_CONFIG_PATH = Path("config/local.json")


def _load_app_config() -> AppConfig:
    """加载 ``config/local.json``（如果存在），使 GUI 和 CLI 共享配置。"""

    if DEFAULT_CONFIG_PATH.exists():
        return load_config(DEFAULT_CONFIG_PATH)
    return load_config(None)


class OrderEntryApp(tk.Tk):
    """用于 Excel 预览和伯俊 POS 批量录入的操作员界面。"""

    def __init__(self) -> None:
        super().__init__()
        self.title("自动录单助手")
        self.geometry("1440x900")
        self.minsize(1100, 720)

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
        self.after(100, self._poll_queue)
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

        content = ttk.Frame(root, style="Root.TFrame", padding=(24, 24, 24, 0))
        content.pack(fill=tk.BOTH, expand=True)
        self._build_excel_card(content)
        self._build_action_card(content)
        self._build_progress_card(content)

        spacer = ttk.Frame(content, style="Root.TFrame")
        spacer.pack(fill=tk.BOTH, expand=True)
        self._build_log_panel(root)

    def _build_header(self, parent: ttk.Frame) -> None:
        header = ttk.Frame(parent, style="Header.TFrame", padding=(24, 14, 24, 14))
        header.pack(fill=tk.X)

        icon = tk.Canvas(header, width=36, height=36, bg="#ffffff", highlightthickness=0)
        icon.pack(side=tk.LEFT, padx=(0, 12))
        icon.create_oval(2, 2, 34, 34, fill="#4056e8", outline="#4056e8")
        icon.create_rectangle(12, 10, 24, 26, outline="#ffffff", width=2)
        icon.create_line(15, 15, 21, 15, fill="#ffffff", width=2)
        icon.create_line(15, 20, 21, 20, fill="#ffffff", width=2)

        titles = ttk.Frame(header, style="Header.TFrame")
        titles.pack(side=tk.LEFT)
        ttk.Label(titles, text="自动录单助手", style="HeaderTitle.TLabel").pack(anchor=tk.W)
        ttk.Label(titles, text="Auto Order Entry", style="HeaderSub.TLabel").pack(anchor=tk.W)

        status = ttk.Frame(header, style="Header.TFrame")
        status.pack(side=tk.RIGHT)
        self.pos_badge = ttk.Label(status, textvariable=self.pos_status_var, style="Connected.TLabel")
        self.pos_badge.pack(side=tk.RIGHT)
        ttk.Button(status, text="✂ 模板截取", style="Plain.TButton", command=self._open_template_capture).pack(side=tk.RIGHT, padx=(0, 12))

    def _build_excel_card(self, parent: ttk.Frame) -> None:
        card = ttk.Frame(parent, style="Card.TFrame", padding=(22, 20, 22, 20))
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
        card = ttk.Frame(parent, style="Card.TFrame", padding=(16, 16, 16, 16))
        card.pack(fill=tk.X, pady=(0, 20))
        self.preview_button = ttk.Button(card, text="◉  预览订单", style="Plain.TButton", command=self.preview_orders)
        self.preview_button.pack(side=tk.LEFT)
        ttk.Separator(card, orient=tk.VERTICAL).pack(side=tk.LEFT, fill=tk.Y, padx=12)
        self.start_button = ttk.Button(card, text="▷  开始录单", style="Primary.TButton", command=self.start)
        self.start_button.pack(side=tk.LEFT, padx=(0, 12))
        self.pause_button = ttk.Button(card, text="Ⅱ  暂停录单", style="Plain.TButton", command=self.pause)
        self.pause_button.pack(side=tk.LEFT, padx=(0, 12))
        self.resume_button = ttk.Button(card, text="◉  继续录单", style="Plain.TButton", command=self.resume)
        self.resume_button.pack(side=tk.LEFT, padx=(0, 12))
        self.stop_button = ttk.Button(card, text="□  停止录单", style="Danger.TButton", command=self.stop)
        self.stop_button.pack(side=tk.LEFT)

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
        card = ttk.Frame(parent, style="Card.TFrame", padding=(22, 20, 22, 20))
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
        panel.pack(fill=tk.BOTH, expand=False)
        title = ttk.Frame(panel, style="Header.TFrame", padding=(24, 14, 24, 8))
        title.pack(fill=tk.X)
        ttk.Label(title, text=">_  运行日志", style="CardTitle.TLabel").pack(anchor=tk.W)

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

    def _show_preview_dialog(self, orders: list[Order]) -> None:
        dialog = tk.Toplevel(self)
        dialog.title("预览订单")
        dialog.geometry("1120x640")
        dialog.transient(self)
        dialog.grab_set()

        root = ttk.Frame(dialog, padding=16)
        root.pack(fill=tk.BOTH, expand=True)
        ttk.Label(root, text=f"共 {len(orders)} 条订单，请核对后再开始录单", font=("Arial", 12, "bold")).pack(anchor=tk.W, pady=(0, 10))

        order_columns = ("order_no", "date", "total", "items", "payment")
        order_table = ttk.Treeview(root, columns=order_columns, show="headings", height=9)
        for column, heading, width in zip(order_columns, ("订单号", "日期", "订单实收", "商品数", "支付方式"), (170, 110, 100, 80, 120), strict=True):
            order_table.heading(column, text=heading)
            order_table.column(column, width=width, anchor=tk.W)
        order_table.pack(fill=tk.X)
        for index, order in enumerate(orders):
            # 用行索引作为 iid：解析时会拒绝重复订单号，但基于索引的 id 可确保对话框的健壮性。
            order_table.insert("", tk.END, iid=str(index), values=(order.order_no, order.order_date.isoformat(), order.total_received, order.item_count, order.payment_method))

        ttk.Label(root, text="商品明细", font=("Arial", 11, "bold")).pack(anchor=tk.W, pady=(16, 8))
        item_columns = ("order_no", "barcode", "quantity", "size_color", "item_received", "row")
        item_table = ttk.Treeview(root, columns=item_columns, show="headings", height=12)
        for column, heading, width in zip(item_columns, ("订单号", "条码/SKU", "数量", "尺码/颜色", "商品实收", "Excel行"), (170, 190, 70, 180, 100, 70), strict=True):
            item_table.heading(column, text=heading)
            item_table.column(column, width=width, anchor=tk.W)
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
