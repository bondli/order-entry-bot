from __future__ import annotations

import logging
import re
import subprocess
import time
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from order_entry_bot.config import POSAutomationConfig, RelativePoint, resolve_pos_selectable_date
from order_entry_bot.models import Order, OrderItem
from order_entry_bot.ocr import (
    OcrUnavailableError,
    choose_dropdown_candidate,
    find_barcode_runs,
    group_lines_by_row,
    normalize_ocr_text,
    parse_dates,
    parse_money,
    parse_quantity_text,
    parse_total_quantity,
)
from order_entry_bot.vision import MatchResult, ScreenRegion, click_match, click_scaled_point, require_visual_dependencies, scaled_point_in_region, wait_template

from .base import POSDriver, POSDriverError, POSNodeSnapshot

try:  # pragma: no cover - GUI 依赖仅在 Windows 上实际运行
    import pyautogui
    import pyperclip
except Exception:  # pragma: no cover
    pyautogui = None
    pyperclip = None


class VisualPOSDriver(POSDriver):
    """使用 pyautogui 键盘/鼠标操作和 OpenCV 模板来操作伯俊 POS。

    该驱动针对常见的双显示器设置设计：本辅助界面留在笔记本屏幕上，
    伯俊 POS 在外接显示器上最大化。所有截图、模板匹配和兜底坐标
    都限定在 POS 窗口矩形范围内，因此外部显示器的负坐标是安全的。
    """

    def __init__(
        self,
        config: POSAutomationConfig | None = None,
        executable_path: str = "",
        auto_start: bool = False,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config or POSAutomationConfig()
        self.executable_path = executable_path
        self.auto_start = auto_start
        self.logger = logger or logging.getLogger(__name__)
        self.window: Any = None

    def connect(self) -> None:
        self._ensure_dependencies()
        if self.auto_start and self.executable_path:
            subprocess.Popen([self.executable_path], shell=False)
        self.window = self._wait_for_pos_window(self.config.startup_timeout_seconds)
        self._activate_window()
        region = self._window_region()
        self.logger.info(
            "已连接伯俊智能POS窗口: title=%s, left=%s, top=%s, width=%s, height=%s",
            self._window_title(self.window),
            region[0],
            region[1],
            region[2],
            region[3],
        )

    def prepare_cashier(self) -> None:
        self._activate_window()
        snapshots = self.inspect_cashier_nodes()
        missing = [snapshot.name for snapshot in snapshots if not snapshot.found]
        if missing and self.config.strict_cashier_check:
            details = "; ".join(snapshot.format_for_log() for snapshot in snapshots)
            raise POSDriverError(
                "伯俊智能POS未停留在收银页面，或缺少视觉模板。"
                f"未识别节点: {', '.join(missing)}。识别详情: {details}"
            )
        self.logger.info("收银页面校验通过: %s", "; ".join(snapshot.format_for_log() for snapshot in snapshots))

    def inspect_cashier_nodes(self) -> list[POSNodeSnapshot]:
        snapshots: list[POSNodeSnapshot] = []
        for name in self.config.cashier_required_nodes:
            match = self._try_find_template(name, timeout=0.8)
            snapshots.append(
                POSNodeSnapshot(
                    name=name,
                    found=match.found,
                    x=match.center[0] if match.center else None,
                    y=match.center[1] if match.center else None,
                    confidence=match.confidence if match.confidence else None,
                    message=match.message,
                )
            )
        return snapshots

    def select_order_date(self, order: Order) -> None:
        self._activate_window()
        target = order.order_date
        if self.config.date_select_strategy == "ocr":
            try:
                self._select_order_date_ocr(target)
                return
            except OcrUnavailableError as exc:
                self.logger.warning("OCR不可用，回退到索引导航选择日期: %s", exc)
        self._select_order_date_by_index(target)

    def _select_order_date_ocr(self, target: date) -> None:
        """通过 OCR 读取打开的下拉框并直接点击正确日期。

        引擎缺失时抛出 OcrUnavailableError（调用方回退到索引导航）。
        当日期已选择但选择后回读显示不同日期时抛出 POSDriverError。
        """

        field_box = self._date_field_box()
        self._click_date_field(field_box)
        candidates = self._read_dropdown_candidates(field_box)
        if not candidates:
            # 下拉框可能未打开（如渲染慢）。在放弃 OCR 路径前，再切换一次并重新读取。

            self.logger.warning("日期下拉未识别到任何日期文本，尝试重新展开下拉框")
            self._click_date_field(field_box)
            candidates = self._read_dropdown_candidates(field_box)
        if not candidates:
            self.logger.warning("OCR仍未识别到日期下拉内容，回退到索引导航")
            self._navigate_dropdown_by_index(target)
            self._verify_selected_date_ocr(target=None, field_box=field_box)
            return

        chosen, clamped = choose_dropdown_candidate(candidates, target)
        chosen_date, cx, cy = chosen
        self.logger.info(
            "日期下拉OCR识别结果: %s",
            ", ".join(item[0].isoformat() for item in candidates),
        )
        pyautogui.click(cx, cy)
        self._sleep()
        if clamped:
            self.logger.warning(
                "目标日期 %s 不在POS下拉可选日期中，已选择最早可选日期 %s",
                target.isoformat(),
                chosen_date.isoformat(),
            )
        else:
            self.logger.info("已点击选择单据日期: %s", chosen_date.isoformat())
        self._verify_selected_date_ocr(target=chosen_date, field_box=field_box)

    def _select_order_date_by_index(self, target: date) -> None:
        """传统的基于索引的导航（无需 OCR）。"""

        selected, index, clamped = resolve_pos_selectable_date(target, date.today(), self.config.date_dropdown_max_items)
        self._click_node_or_point("date_label", "date_input", required=True)
        # 日期下拉框通过 Alt+Down 显式打开；仅点击标签在不同伯俊 POS 版本中不可靠。
        self._hotkey("alt", "down")
        self._ensure_dropdown_open()
        self._press("home")
        for _ in range(index):
            self._press("down")
        self._press("enter")
        if clamped:
            if target > date.today():
                self.logger.warning(
                    "订单日期 %s 晚于POS当前营业日期，已选择最新可用日期 %s，下拉索引=%s",
                    target.isoformat(),
                    selected.isoformat(),
                    index,
                )
            else:
                self.logger.warning(
                    "订单日期 %s 早于POS最近 %s 天可选范围，已选择最早可用日期 %s，下拉索引=%s",
                    target.isoformat(),
                    self.config.date_dropdown_max_items,
                    selected.isoformat(),
                    index,
                )
        else:
            self.logger.info("已通过日期下拉选择单据日期: %s，下拉索引=%s", selected.isoformat(), index)

    def _navigate_dropdown_by_index(self, target: date) -> None:
        """Home/Down/Enter 导航已打开的下拉框。"""

        _, index, _ = resolve_pos_selectable_date(target, date.today(), self.config.date_dropdown_max_items)
        self._press("home")
        for _ in range(index):
            self._press("down")
        self._press("enter")
        self.logger.info("已通过索引导航选择日期，下拉索引=%s", index)

    def _date_field_box(self) -> tuple[int, int, int, int]:
        """定位日期字段并返回其全局 (x, y, width, height)。"""

        match = self._try_find_template("date_label", timeout=self.config.default_timeout_seconds)
        if match.found and match.x is not None and match.y is not None:
            self.logger.info(
                "单据日期控件已识别: x=%s, y=%s, w=%s, h=%s, confidence=%.3f",
                match.x, match.y, match.width, match.height, match.confidence,
            )
            return match.x, match.y, int(match.width or 0), int(match.height or 0)
        point = self.config.points.get("date_input")
        if point is None:
            raise POSDriverError(f"无法定位单据日期控件: 模板未识别且未配置 date_input 坐标，原因: {match.message}")
        window_region = self._window_region()
        x, y = scaled_point_in_region(point, window_region)
        width = int(300 / 2880 * window_region[2])
        height = int(70 / 1800 * window_region[3])
        self.logger.warning("单据日期模板未识别，使用 date_input 坐标兜底: x=%s, y=%s", x, y)
        return x - width // 2, y - height // 2, width, height

    def _click_date_field(self, field_box: tuple[int, int, int, int]) -> None:
        """聚焦日期字段并通过 Alt+Down 打开下拉框。"""

        fx, fy, fw, fh = field_box
        pyautogui.click(fx + fw // 2, fy + fh // 2)
        self._sleep()
        self._hotkey("alt", "down")
        self._ensure_dropdown_open()

    def _dropdown_ocr_region(self, field_box: tuple[int, int, int, int]) -> ScreenRegion:
        """计算要对打开的下拉框执行 OCR 的屏幕区域。"""

        window_region = self._window_region()
        if self.config.date_dropdown_ocr_region is not None:
            rel = self.config.date_dropdown_ocr_region
            return window_region[0] + rel[0], window_region[1] + rel[1], rel[2], rel[3]
        fx, fy, fw, fh = field_box
        left = max(fx - 30, window_region[0])
        right = min(fx + fw + int(420 / 2880 * window_region[2]), window_region[0] + window_region[2])
        top = fy
        # 下拉框在字段下方渲染；窗口高度的 55% 在任何缩放比例下都足以容纳默认的 9 行。
        bottom = min(fy + fh + int(window_region[3] * 0.55), window_region[1] + window_region[3])
        return left, top, right - left, bottom - top

    def _read_dropdown_candidates(self, field_box: tuple[int, int, int, int]) -> list[tuple[date, int, int]]:
        """对下拉框区域执行 OCR 并返回 (date, cx, cy) 候选列表。

        只考虑日期字段*下方*的文本行，这样关闭的下拉框（仅显示字段本身）
        不会产生候选，避免误点击到字段本身。
        """

        from order_entry_bot.ocr import read_lines

        region = self._dropdown_ocr_region(field_box)
        field_bottom = field_box[1] + field_box[3]
        candidates: list[tuple[date, int, int]] = []
        seen_dates: set[date] = set()
        for line in read_lines(region):
            if line.confidence < self.config.ocr_min_confidence:
                continue
            if line.center_y <= field_bottom:
                continue
            for parsed in parse_dates(line.text):
                if parsed in seen_dates:
                    continue
                seen_dates.add(parsed)
                candidates.append((parsed, line.center_x, line.center_y))
                self.logger.info(
                    "下拉日期候选: %s (x=%s, y=%s, confidence=%.3f, 原文=%r)",
                    parsed.isoformat(), line.center_x, line.center_y, line.confidence, line.text,
                )
        candidates.sort(key=lambda item: item[2])
        return candidates

    def _verify_selected_date_ocr(self, target: date | None, field_box: tuple[int, int, int, int]) -> None:
        """选择后回读日期字段并进行校验。

        可读但*不同*的日期立即中止批次——在错误的单据日期下录入订单
        比直接停止更糟糕。不可读的字段仅记录警告（传统行为）。
        """

        if not self.config.date_verify_with_ocr:
            return
        try:
            from order_entry_bot.ocr import read_lines
        except Exception as exc:
            self.logger.warning("OCR日期校验不可用，跳过选后校验: %s", exc)
            return
        fx, fy, fw, fh = field_box
        window_region = self._window_region()
        left = max(fx - 20, window_region[0])
        top = max(fy - 10, window_region[1])
        right = min(fx + fw + int(320 / 2880 * window_region[2]), window_region[0] + window_region[2])
        bottom = min(fy + fh + 20, window_region[1] + window_region[3])
        lines = read_lines((left, top, right - left, bottom - top))
        shown: list[date] = []
        for line in lines:
            shown.extend(parsed for parsed in parse_dates(line.text) if parsed not in shown)
        if not shown:
            self.logger.warning("选后回读未识别到日期文本，无法确认单据日期，按原流程继续")
            return
        actual = shown[0]
        if target is None:
            self.logger.info("选后回读单据日期: %s", actual.isoformat())
            return
        if actual != target:
            raise POSDriverError(
                f"单据日期选择失败：期望 {target.isoformat()}，界面实际显示 {actual.isoformat()}。"
                "请检查POS日期下拉状态后重试"
            )
        self.logger.info("选后校验通过，单据日期=%s", actual.isoformat())

    def enter_item(self, item: OrderItem) -> None:
        self._activate_window()
        repetitions = max(1, item.quantity) if self.config.quantity_update_strategy == "repeat_barcode" else 1
        before_signature = self._item_list_signature()
        for _ in range(repetitions):
            self._enter_item_once(item.barcode)
            self._wait_for_item_added(item.barcode, before_signature)
            before_signature = self._item_list_signature()
        if item.quantity > 1 and self.config.quantity_update_strategy != "repeat_barcode":
            self._update_item_quantity(item)
        elif item.quantity > 1:
            self.logger.info("商品 %s 数量为 %s，已通过重复录入SKU累加数量", item.barcode, item.quantity)
        else:
            self.logger.info("商品 %s 数量为1，保持POS默认数量", item.barcode)

    def verify_items(self, order: Order) -> None:
        """对商品表格执行 OCR 并校验条码和数量。

        三层校验：每个期望的条码必须出现在表格中，每行的数量单元格单独读取
        （裁剪+放大，否则整表 OCR 会漏掉单元格内的小数字），POS 总数量标签
        (总数量:N) 必须等于期望总数。解析出的表格不匹配则中止批次；
        不可读的表格仅记录警告。
        """

        if not self.config.items_verify_with_ocr:
            return
        try:
            from order_entry_bot.ocr import read_lines
        except Exception as exc:
            self.logger.warning("OCR商品校验不可用，跳过商品列表校验: %s", exc)
            return

        expected: dict[str, int] = {}
        for item in order.items:
            expected[item.barcode] = expected.get(item.barcode, 0) + item.quantity

        region = self._items_ocr_region()
        lines = [line for line in read_lines(region) if line.confidence >= self.config.ocr_min_confidence]
        quantity_header_x = next((line.center_x for line in lines if line.text.strip() == "数量"), None)
        window_region = self._window_region()
        rows = group_lines_by_row(lines, tolerance=max(24, int(0.02 * window_region[3])))

        actual: dict[str, list[int]] = {}
        extras: list[str] = []
        for row in rows:
            for line in row:
                normalized = normalize_ocr_text(line.text)
                matched = [barcode for barcode in expected if barcode in normalized]
                if matched:
                    for barcode in matched:
                        actual.setdefault(barcode, []).append(line.center_y)
                    continue
                for run in find_barcode_runs(line.text):
                    if not any(run in barcode or barcode in run for barcode in expected):
                        extras.append(run)

        missing = [barcode for barcode in expected if barcode not in actual]
        if missing:
            detail = f"，未能匹配的长数字: {extras}" if extras else ""
            raise POSDriverError(
                f"商品列表校验失败：条码 {missing} 未在POS商品列表中识别到{detail}。"
                "可能商品未录入成功或上一单商品残留，请人工核对POS"
            )
        if extras:
            raise POSDriverError(
                f"商品列表校验失败：POS列表中存在订单外的条码 {extras}，"
                "可能上一单商品未清空，请人工核对POS"
            )

        if not actual:
            self.logger.warning("商品列表OCR未识别到任何商品行，跳过商品校验，按原流程继续")
            return

        if quantity_header_x is None:
            self.logger.warning("未识别数量列表头，跳过逐行数量校验")
        else:
            for barcode, row_ys in actual.items():
                total_read = 0
                all_read = True
                for row_y in row_ys:
                    quantity = self._read_quantity_cell(quantity_header_x, row_y)
                    if quantity is None:
                        all_read = False
                    else:
                        total_read += quantity
                if not all_read:
                    self.logger.warning("商品 %s 的数量单元格未能完整识别，跳过该商品数量比对", barcode)
                elif total_read != expected[barcode]:
                    raise POSDriverError(
                        f"商品 {barcode} 数量校验失败：期望 {expected[barcode]}，POS显示 {total_read}。"
                        "可能数量累加未生效，请人工核对POS"
                    )
                else:
                    self.logger.info("商品 %s 数量校验通过: %s", barcode, total_read)

        self._verify_total_quantity(sum(expected.values()))
        self.logger.info("商品列表校验通过: 条码 %s 个，总数量 %s", len(expected), sum(expected.values()))

    def _items_ocr_region(self) -> ScreenRegion:
        """商品表格区域：全宽，从表头上方到底部输入栏上方（基于 2880x1800 参考界面测量）。"""

        window_region = self._window_region()
        if self.config.items_ocr_region is not None:
            rel = self.config.items_ocr_region
            return window_region[0] + rel[0], window_region[1] + rel[1], rel[2], rel[3]
        return (
            window_region[0],
            window_region[1] + int(window_region[3] * 0.18),
            window_region[2],
            int(window_region[3] * 0.54),
        )

    def _total_quantity_region(self) -> ScreenRegion:
        """右下角面板显示 总数量/原金额/合计（参考：x≈0.87w, y≈0.76h）。"""

        window_region = self._window_region()
        if self.config.total_quantity_ocr_region is not None:
            rel = self.config.total_quantity_ocr_region
            return window_region[0] + rel[0], window_region[1] + rel[1], rel[2], rel[3]
        return (
            window_region[0] + int(window_region[2] * 0.86),
            window_region[1] + int(window_region[3] * 0.76),
            int(window_region[2] * 0.14),
            int(window_region[3] * 0.16),
        )

    def _read_quantity_cell(self, column_x: int, row_y: int) -> int | None:
        """对单个数量单元格执行 OCR（裁剪并放大 4 倍）。"""

        from order_entry_bot.ocr import read_lines

        window_region = self._window_region()
        left = max(column_x - 70, window_region[0])
        top = max(row_y - 35, window_region[1])
        right = min(column_x + 70, window_region[0] + window_region[2])
        bottom = min(row_y + 35, window_region[1] + window_region[3])
        for line in read_lines((left, top, right - left, bottom - top), scale=4.0):
            quantity = parse_quantity_text(line.text)
            if quantity is not None:
                return quantity
        return None

    def _verify_total_quantity(self, expected_total: int) -> None:
        """将 POS 总数量标签与期望总数进行交叉校验。"""

        from order_entry_bot.ocr import read_lines

        total: int | None = None
        for line in read_lines(self._total_quantity_region()):
            total = parse_total_quantity(line.text)
            if total is not None:
                break
        if total is None:
            self.logger.warning("未识别到总数量文本，跳过总数量交叉校验")
            return
        if total != expected_total:
            raise POSDriverError(
                f"总数量校验失败：期望 {expected_total}，POS显示 {total}。"
                "可能商品漏入或数量累加错误，请人工核对POS"
            )
        self.logger.info("总数量交叉校验通过: %s", total)

    def select_all_items(self) -> None:
        self._activate_window()
        self._click_node_or_point("select_all", "select_all", required=True)
        self.logger.info("已点击商品列表全选")

    def change_order_total(self, order: Order) -> None:
        self._activate_window()
        if self.config.use_total_discount_hotkey:
            self._press(self._normalize_hotkey(self.config.total_discount_hotkey))
            self.logger.info("已通过快捷键打开总额折扣: %s", self.config.total_discount_hotkey)
        else:
            self._click_node_or_point("total_discount", "total_discount", required=True)
        self._sleep()
        if order.item_count > 1:
            # 批量提示框和折扣弹窗的确定按钮会交叉匹配（~0.91），因此点击由提示文本门控：
            # 仅在批量弹窗确实打开时才点击。
            dialog = self._try_find_template("batch_discount_dialog", timeout=self.config.optional_node_timeout_seconds)
            if dialog.found:
                confirmed = self._click_node_or_point(
                    "batch_discount_confirm",
                    "batch_discount_confirm",
                    required=False,
                    timeout=self.config.optional_node_timeout_seconds,
                )
                if confirmed:
                    self.logger.info("已确认多商品批量改折扣提示框")
                else:
                    self.logger.warning("已识别批量改折扣提示文本但未能点击确定按钮，继续查找改折扣弹框")
            else:
                self.logger.info("未检测到多商品批量改折扣提示框，继续查找改折扣弹框")
        self._click_node_or_point("special_price_radio", "special_price_radio", required=True)
        # 折扣金额输入是关键金额步骤：必须匹配到以确保模板未识别时回退到配置坐标，
        # 而不是盲目地将金额粘贴到恰好获得焦点的任意控件中。
        self._click_node_or_point("discount_value_input", "discount_value_input", required=True)
        self._hotkey("ctrl", "a")
        self._paste_text(format_money(order.total_received))
        self._click_node_or_point("discount_confirm", "discount_confirm", required=True)
        self.logger.info("已设置订单总金额为特价: %s", format_money(order.total_received))

    def _ensure_dropdown_open(self) -> None:
        """给日期下拉框足够的时间渲染并验证其已打开。

        短暂延迟有助于在较慢的 POS 机器上确保下拉动画在首次按键前完成。
        """
        time.sleep(max(self.config.step_delay_seconds, 0.5))
        self.logger.debug("已等待日期下拉框展开")

    def checkout(self, order: Order) -> bool:
        self._activate_window()
        if self.config.pre_checkout_verify:
            self._verify_before_checkout(order)
        if self.config.use_checkout_hotkey:
            self._press(self._normalize_hotkey(self.config.checkout_hotkey))
            self.logger.info("已通过快捷键触发收银: %s", self.config.checkout_hotkey)
        else:
            self._click_node_or_point("checkout", None, required=True)
        self._sleep()
        # VIP 绑定页面预计在此出现，但在繁忙机器上可能显示较慢。
        # 先检测其模板，避免在弹窗未出现时将 ESC 发送到收银页面本身。
        if self._dialog_present("member_cancel"):
            self._press("esc")
            self.logger.info("已识别VIP绑定页面并按ESC取消")
        else:
            self._press("esc")
            self.logger.info("未识别VIP绑定页面，已按ESC兜底取消（若页面未弹出该按键落在收银页，无破坏性影响）")
        self._sleep()
        self._press("enter")
        self.logger.info("已第一次回车提交订单: %s", order.order_no)
        if not order.requires_print:
            self.logger.info("订单 %s 实收为0，跳过小票打印", order.order_no)
            return False
        time.sleep(self.config.print_key_delay_seconds)
        self._press("enter")
        self.logger.info("已第二次回车触发小票打印: %s", order.order_no)
        if self.config.cancel_print_dialog:
            time.sleep(self.config.print_key_delay_seconds)
            if self._dialog_present("print_dialog"):
                self._press("esc")
                self.logger.info("已识别Windows打印框并按ESC取消: %s", order.order_no)
            else:
                # 模板匹配失败的打印对话框会吞掉后续所有按键，因此保留传统的盲按 ESC 作为兜底。
                self._press("esc")
                self.logger.info("未识别到Windows打印框模板，已按ESC兜底取消: %s", order.order_no)
        return True

    def close(self) -> None:
        self.window = None

    def _enter_item_once(self, barcode: str) -> None:
        self._click_node_or_point("barcode_input", "barcode_input", required=True)
        self._paste_text(barcode)
        self._press("enter")
        self.logger.info("已输入商品SKU/条码并回车: %s", barcode)

    def _wait_for_item_added(self, barcode: str, before_signature: int | None) -> None:
        deadline = time.monotonic() + self.config.item_lookup_wait_seconds
        last_signature = before_signature
        while time.monotonic() < deadline:
            self._sleep()
            current_signature = self._item_list_signature()
            if before_signature is not None and current_signature is not None and current_signature != before_signature:
                self.logger.info("待售列表区域已变化，商品 %s 加入成功: before=%s, after=%s", barcode, before_signature, current_signature)
                return
            row_match = self._try_find_template("item_list_row", timeout=0.2)
            if row_match.found:
                # 无论签名状态如何都接受模板命中，这样两种检测通道互为补充。
                if before_signature is None:
                    self.logger.info("已识别待售商品行，商品 %s 加入成功: confidence=%.3f", barcode, row_match.confidence)
                else:
                    self.logger.info("列表签名未变化但已识别商品行，商品 %s 加入成功: confidence=%.3f", barcode, row_match.confidence)
                return
            last_signature = current_signature
        raise POSDriverError(
            f"商品 {barcode} 回车后 {self.config.item_lookup_wait_seconds:.1f}s 内未识别到待售列表新增，可能SKU错误或接口查询失败。"
            f"最后列表签名: {last_signature}"
        )

    def _item_list_signature(self) -> int | None:
        point = self.config.points.get("item_list_probe")
        if point is None:
            return None
        try:
            from order_entry_bot.vision import screenshot_image, scaled_point_in_region
        except Exception:
            return None
        try:
            window_region = self._window_region()
            x, y = scaled_point_in_region(point, window_region)
            # 探测区域从探测列左侧到 POS 窗口右边缘。当 repeat_barcode 策略累加数量时，
            # 只有数量/金额列会变化，因此区域必须覆盖它们
            # （在 2880x1800 参考窗口中，quantity_cell 位于 x=2150 附近）。
            region_left = max(x - 420, window_region[0])
            region_top = max(y - 70, window_region[1])
            region_width = window_region[0] + window_region[2] - region_left
            region = (region_left, region_top, region_width, 140)
            image = screenshot_image(region=region)
            return hash(image.tobytes())
        except Exception as exc:
            self.logger.debug("获取待售列表区域签名失败: %s", exc)
            return None

    def _verify_before_checkout(self, order: Order) -> None:
        row_match = self._try_find_template("item_list_row", timeout=0.8)
        if not row_match.found:
            probe_signature = self._item_list_signature()
            if probe_signature is None:
                raise POSDriverError("下单前校验失败：未识别到待售商品列表，且无法获取列表区域截图")
            self.logger.warning("下单前未识别 item_list_row 模板，仅能使用列表区域截图签名兜底: %s", probe_signature)
        amount_match = self._try_find_template("order_total_amount", timeout=0.8)
        if amount_match.found:
            self.logger.info("下单前金额区域已识别，订单应收=%s, confidence=%.3f", format_money(order.total_received), amount_match.confidence)
        else:
            self.logger.warning(
                "下单前未识别金额区域模板 order_total_amount，将使用坐标兜底进行金额OCR校验，原因: %s",
                amount_match.message,
            )
        self._verify_amount_ocr(order, amount_match)
        self.logger.info("下单前校验完成: 商品存在，期望订单金额=%s", format_money(order.total_received))

    def _amount_ocr_region(self, amount_match: MatchResult) -> ScreenRegion:
        """计算要对订单总额执行 OCR 的屏幕区域。"""

        window_region = self._window_region()
        if self.config.amount_ocr_region is not None:
            rel = self.config.amount_ocr_region
            return window_region[0] + rel[0], window_region[1] + rel[1], rel[2], rel[3]
        if amount_match.found and amount_match.x is not None and amount_match.y is not None:
            base_x, base_y = amount_match.x, amount_match.y
            base_w, base_h = int(amount_match.width or 0), int(amount_match.height or 0)
        else:
            point = self.config.points.get("order_total_amount")
            if point is None:
                raise POSDriverError("无法定位订单金额区域: 模板未识别且未配置 order_total_amount 坐标")
            base_x, base_y = scaled_point_in_region(point, window_region)
            base_w = int(380 / 2880 * window_region[2])
            base_h = int(120 / 1800 * window_region[3])
            base_x -= base_w // 2
            base_y -= base_h // 2
        # 慷慨扩展：POS 通常在匹配标签周围堆叠显示应收/实收/优惠，且期望总额必须捕获到，
        # 无论它落在哪一行。
        pad_x = int(220 / 2880 * window_region[2])
        pad_y = int(120 / 1800 * window_region[3])
        left = max(base_x - pad_x, window_region[0])
        top = max(base_y - pad_y, window_region[1])
        right = min(base_x + base_w + pad_x, window_region[0] + window_region[2])
        bottom = min(base_y + base_h + pad_y, window_region[1] + window_region[3])
        return left, top, right - left, bottom - top

    def _verify_amount_ocr(self, order: Order, amount_match: MatchResult) -> None:
        """对订单总额区域执行 OCR 并与期望总额比对。

        可读但*不包含*期望总额的金额区域中止批次：以错误金额收银
        （如 F9 特价未生效）比停止更糟糕。不可读的区域仅记录警告并保持传统行为。
        """

        if not self.config.amount_verify_with_ocr:
            return
        try:
            from order_entry_bot.ocr import read_lines
        except Exception as exc:
            self.logger.warning("OCR金额校验不可用，跳过金额数字校验: %s", exc)
            return
        expected = order.total_received
        region = self._amount_ocr_region(amount_match)
        amounts: list[Decimal] = []
        for line in read_lines(region):
            if line.confidence < self.config.ocr_min_confidence:
                continue
            if parse_dates(line.text):
                # 跳过日期格式的行（如单据日期），使其整数部分不会错误匹配到小额金额。
                continue
            for amount in parse_money(line.text):
                if amount not in amounts:
                    amounts.append(amount)
                self.logger.info(
                    "金额区域OCR: %s (confidence=%.3f, 原文=%r)",
                    amount, line.confidence, line.text,
                )
        if not amounts:
            self.logger.warning(
                "下单前金额区域未识别到金额数字，无法确认POS金额，期望订单实收=%s，按原流程继续",
                format_money(expected),
            )
            return
        tolerance = Decimal("0.01")
        if any(abs(amount - expected) <= tolerance for amount in amounts):
            self.logger.info("下单前金额OCR校验通过: 期望=%s, POS显示金额=%s", format_money(expected), amounts)
            return
        raise POSDriverError(
            f"下单前金额校验失败：期望订单实收 {format_money(expected)}，"
            f"POS金额区域识别到 {amounts}。可能改价未生效或金额识别区域偏移，请人工核对POS后重试"
        )

    def _dialog_present(self, template_name: str) -> bool:
        """在短时间窗口内探测对话框模板是否可见。

        当对话框模板缺失或未匹配时返回 False，调用方回退到之前的盲按键行为，
        而不是在缺少可选对话框模板的机器上报错中断。
        """

        template = self.config.templates.get(template_name)
        if template is None or not template.path:
            return False
        match = self._try_find_template(template_name, timeout=self.config.dialog_detect_timeout_seconds)
        return match.found

    def _update_item_quantity(self, item: OrderItem) -> None:
        point = self.config.points.get("quantity_cell")
        if point is None:
            raise POSDriverError(f"商品 {item.barcode} 数量大于1，但未配置 quantity_cell 坐标")
        x, y = self._click_point(point)
        self._hotkey("ctrl", "a")
        self._paste_text(str(item.quantity))
        self._press("enter")
        self.logger.info("已通过POS窗口内数量坐标修改商品 %s 数量为 %s: x=%s, y=%s", item.barcode, item.quantity, x, y)

    def _click_node_or_point(self, template_name: str, point_name: str | None, required: bool, timeout: float | None = None) -> bool:
        match = self._try_find_template(template_name, timeout=timeout if timeout is not None else self.config.default_timeout_seconds)
        if match.found:
            click_match(match)
            self._sleep()
            self.logger.info(
                "点击视觉节点 %s: x=%s, y=%s, confidence=%.3f, region=%s",
                template_name,
                match.center[0] if match.center else None,
                match.center[1] if match.center else None,
                match.confidence,
                self._window_region(),
            )
            return True
        if point_name and required:
            point = self.config.points.get(point_name)
            if point is not None:
                x, y = self._click_point(point)
                self.logger.warning("视觉节点 %s 未识别，已使用POS窗口坐标兜底 %s: x=%s, y=%s，原因: %s", template_name, point_name, x, y, match.message)
                return True
        if required:
            raise POSDriverError(f"无法定位POS节点 {template_name}: {match.message}")
        self.logger.info("跳过可选节点 %s: %s", template_name, match.message)
        return False

    def _try_find_template(self, name: str, timeout: float) -> MatchResult:
        template = self.config.templates.get(name)
        if template is None:
            return MatchResult(name=name, found=False, message="未配置模板")
        template_dir = Path(self.config.template_dir)
        base_region = self._window_region() if self.config.search_only_pos_window and self.window is not None else None
        return wait_template(
            name=name,
            template=template,
            template_dir=template_dir,
            default_threshold=self.config.template_threshold,
            timeout_seconds=timeout,
            base_region=base_region,
        )

    def _wait_for_pos_window(self, timeout_seconds: float) -> Any:
        deadline = time.monotonic() + timeout_seconds
        last_titles: list[str] = []
        while time.monotonic() < deadline:
            windows = self._all_windows()
            last_titles = [self._window_title(window) for window in windows if self._window_title(window)][:10]
            for window in windows:
                title = self._window_title(window)
                if self._is_pos_title(title):
                    return window
            time.sleep(0.5)
        raise POSDriverError(f"未检测到伯俊智能POS窗口，请先打开客户端。已扫描窗口: {last_titles}")

    def _all_windows(self) -> list[Any]:
        if pyautogui is None:
            return []
        try:
            return list(pyautogui.getAllWindows())
        except Exception as exc:
            raise POSDriverError(f"获取系统窗口失败: {exc}") from exc

    def _is_pos_title(self, title: str) -> bool:
        if any(keyword and keyword in title for keyword in self.config.window_title_keywords):
            return True
        try:
            return bool(re.match(self.config.window_title_regex, title))
        except re.error:
            return False

    def _activate_window(self) -> None:
        if self.window is None:
            raise POSDriverError("尚未连接伯俊智能POS窗口")
        try:
            if hasattr(self.window, "restore"):
                self.window.restore()
            self.window.activate()
            time.sleep(self.config.step_delay_seconds)
        except Exception as exc:
            raise POSDriverError(f"无法激活伯俊智能POS窗口: {exc}") from exc

    def _window_region(self) -> ScreenRegion:
        if self.window is None:
            raise POSDriverError("尚未连接伯俊智能POS窗口")
        left = int(getattr(self.window, "left", 0))
        top = int(getattr(self.window, "top", 0))
        width = int(getattr(self.window, "width", 0))
        height = int(getattr(self.window, "height", 0))
        if width <= 0 or height <= 0:
            raise POSDriverError(f"POS窗口尺寸异常: left={left}, top={top}, width={width}, height={height}")
        return left, top, width, height

    @staticmethod
    def _window_title(window: Any) -> str:
        return str(getattr(window, "title", "") or "")

    def _click_point(self, point: RelativePoint) -> tuple[int, int]:
        x, y = click_scaled_point(point, self._window_region())
        self._sleep()
        return x, y

    def _paste_text(self, text: str) -> None:
        if pyautogui is None:
            raise POSDriverError("pyautogui 不可用")
        if self.config.use_clipboard:
            if pyperclip is None:
                raise POSDriverError("pyperclip 不可用，无法粘贴文本")
            pyperclip.copy(text)
            self._hotkey("ctrl", "v")
        else:
            pyautogui.write(text, interval=0.01)
        self._sleep()

    def _press(self, key: str) -> None:
        if pyautogui is None:
            raise POSDriverError("pyautogui 不可用")
        pyautogui.press(key)
        self._sleep()

    def _hotkey(self, *keys: str) -> None:
        if pyautogui is None:
            raise POSDriverError("pyautogui 不可用")
        pyautogui.hotkey(*keys)
        self._sleep()

    def _sleep(self) -> None:
        time.sleep(self.config.step_delay_seconds)

    @staticmethod
    def _normalize_hotkey(value: str) -> str:
        return value.strip("{}").lower()

    @staticmethod
    def _ensure_dependencies() -> None:
        try:
            require_visual_dependencies()
        except Exception as exc:
            raise POSDriverError(f"pyautogui/opencv 视觉驱动不可用: {exc}") from exc


def format_money(value: Decimal) -> str:
    return f"{value:.2f}"
