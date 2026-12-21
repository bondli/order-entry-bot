from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from time import monotonic

from .excel_reader import write_status_column
from .entry_status import (
    filter_pending_orders,
    load_status_map,
    record_status,
    status_label_for,
    status_path as entry_status_path,
)
from .models import Order, OrderResult, OrderStatus
from .pos_driver.base import ItemLookupError, POSDriver, POSDriverError
from .result_writer import write_results
from .screenshots import capture_screenshot


ProgressCallback = Callable[[str], None]
ResultCallback = Callable[[OrderResult], None]


class OrderEntryWorkflow:
    """协调 Excel 订单、POS 操作和结果文件的一次批量运行。"""

    def __init__(
        self,
        driver: POSDriver,
        output_dir: str | Path,
        screenshot_dir: str | Path,
        logger: logging.Logger | None = None,
        progress_callback: ProgressCallback | None = None,
        result_callback: ResultCallback | None = None,
        source_path: str | Path | None = None,
    ) -> None:
        self.driver = driver
        self.output_dir = Path(output_dir)
        self.screenshot_dir = Path(screenshot_dir)
        self.logger = logger or logging.getLogger(__name__)
        self.progress_callback = progress_callback
        self.result_callback = result_callback
        # 源订单 Excel 路径：批次结束后用于回写「录单状态」列（断点续传的可读镜像）。
        self.source_path = Path(source_path) if source_path else None
        self._pause_event = threading.Event()
        self._pause_event.set()
        self._stop_event = threading.Event()

    def pause(self) -> None:
        self._pause_event.clear()
        self._emit("已暂停")

    def resume(self) -> None:
        self._pause_event.set()
        self._emit("已继续")

    def stop(self) -> None:
        self._stop_event.set()
        self._pause_event.set()
        self._emit("收到停止请求")

    @property
    def stopped(self) -> bool:
        """是否已请求停止或批次因失败而中止。"""

        return self._stop_event.is_set()

    def run(self, orders: list[Order]) -> list[OrderResult]:
        """运行一个批次，每完成一个订单后持久化结果工作簿。

        从未被启动的订单（用户停止或失败后中止）会以 ``skipped`` 状态
        追加到结果工作簿中，方便操作人员准确核对哪些订单还需要手动录入。
        """

        results: list[OrderResult] = []
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)
        # 断点续传用的权威状态文件：每完成一单就落盘，中途崩溃也不丢进度
        status_file = entry_status_path(self.output_dir)
        batch_started_at = datetime.now()
        batch_start_monotonic = monotonic()
        total_items = sum(order.item_count for order in orders)
        self._emit(
            f"批次开始: start={batch_started_at:%Y-%m-%d %H:%M:%S}, "
            f"total_orders={len(orders)}, total_items={total_items}"
        )

        processed_indexes = 0
        try:
            # 注入停止检查回调，让 driver 在重试循环中能及时响应停止
            if hasattr(self.driver, "should_stop"):
                self.driver.should_stop = self._stop_event.is_set
            # 注入 GUI 运行日志回调：F5 预提交 / 首次回车支付 / 二次回车结单等
            # 关键节点由 driver 通过它推到界面日志框（普通 logger 信息只写文件）。
            if hasattr(self.driver, "progress_callback"):
                self.driver.progress_callback = self.progress_callback
            self._emit("正在连接并校验伯俊智能POS收银页面")
            self.driver.connect()
            self.driver.prepare_cashier()
            self._log_pos_nodes("开始前POS关键节点")

            for index, order in enumerate(orders, start=1):
                processed_indexes = index
                if self._stop_event.is_set():
                    self._emit("任务已停止")
                    processed_indexes = index - 1
                    break
                self._pause_event.wait()
                result = self._run_one(order, index, len(orders))
                results.append(result)
                if self.result_callback:
                    self.result_callback(result)
                write_results(results, self.output_dir)
                # 立刻记录状态：即使随后批次失败/被停止，已成功的订单也已被标记，
                # 下次重新上传同一文件时会自动跳过。
                self._record_status(status_file, result.order_no, status_label_for(result))
                if result.status == OrderStatus.FAILED:
                    self._emit("关键步骤失败，已按要求终止本次批量录单")
                    break
        except Exception as exc:
            self.logger.exception("批次启动或POS校验失败")
            self._emit(f"批次失败: {exc}")
            raise
        finally:
            try:
                self.driver.close()
            finally:
                self._record_skipped_orders(orders, results, processed_indexes)
                # 补记未启动订单的状态，并把状态列回写到源 Excel（尽力而为）
                for result in results:
                    self._record_status(status_file, result.order_no, status_label_for(result))
                self._write_status_back(status_file)
                success_count = sum(1 for item in results if item.status == OrderStatus.SUCCESS)
                failed_count = sum(1 for item in results if item.status == OrderStatus.FAILED)
                skipped_count = sum(1 for item in results if item.status == OrderStatus.SKIPPED)
                not_found_count = sum(1 for item in results if item.status == OrderStatus.ITEM_NOT_FOUND)
                elapsed = monotonic() - batch_start_monotonic
                self._emit(
                    f"批次结束: end={datetime.now():%Y-%m-%d %H:%M:%S}, elapsed={elapsed:.1f}s, "
                    f"total_orders={len(orders)}, success={success_count}, failed={failed_count}, "
                    f"skipped={skipped_count}, item_not_found={not_found_count}"
                )
        return results

    def _record_skipped_orders(self, orders: list[Order], results: list[OrderResult], processed_indexes: int) -> None:
        """将未启动的订单以跳过行追加到结果工作簿中。"""

        if processed_indexes >= len(orders):
            return
        recorded = {result.order_no for result in results}
        now = datetime.now()
        added_count = 0
        for order in orders[processed_indexes:]:
            if order.order_no in recorded:
                continue
            results.append(
                OrderResult(
                    order_no=order.order_no,
                    order_date=order.order_date,
                    total_received=order.total_received,
                    item_count=order.item_count,
                    status=OrderStatus.SKIPPED,
                    started_at=now,
                    finished_at=now,
                    failed_step="未开始",
                    error="批次提前结束，订单未录入",
                )
            )
            recorded.add(order.order_no)
            added_count += 1
        if added_count:
            self._emit(f"已补记 {added_count} 条未开始订单为 skipped")
            write_results(results, self.output_dir)

    def _record_status(self, status_file: Path, order_no: str, status_text: str) -> None:
        """把单条订单状态写入断点续传状态文件。

        这是"重新上传时自动跳过已成功订单"的权威依据。写失败只记警告，
        绝不打断录单主流程。
        """

        try:
            record_status(status_file, order_no, status_text)
        except Exception as exc:
            self.logger.warning("写入录单状态失败（不影响录单）: %s", exc)

    def _write_status_back(self, status_file: Path) -> None:
        """批次结束后把录单状态回写到源订单 Excel 的「录单状态」列。

        这是给操作员看的可读镜像；权威记录始终在 entry_status.json 里，
        因此回写失败（例如 Excel 正被打开）不影响断点续传。
        """

        if self.source_path is None:
            return
        try:
            status_map = load_status_map(status_file)
            written = write_status_column(self.source_path, status_map)
            if written:
                self._emit(f"已把 {written} 条订单的录单状态回写到「{self.source_path.name}」")
        except PermissionError:
            self.logger.warning("订单 Excel 被占用，跳过状态列回写: %s", self.source_path)
            self._emit(
                f"「{self.source_path.name}」正被其他程序占用，已跳过状态列回写。"
                "状态已记录在 outputs/entry_status.json，重新上传时仍会自动跳过已成功订单。"
            )
        except Exception as exc:
            self.logger.warning("回写录单状态列失败（不影响断点续传）: %s", exc)

    def _run_one(self, order: Order, index: int, total: int) -> OrderResult:
        result = OrderResult(
            order_no=order.order_no,
            order_date=order.order_date,
            total_received=order.total_received,
            item_count=order.item_count,
            status=OrderStatus.RUNNING,
            started_at=datetime.now(),
        )
        step = "开始"

        def event(message: str) -> None:
            result.events.append(message)
            self._emit(message)

        try:
            event(f"[{index}/{total}] 开始订单 {order.order_no}")

            if index > 1:
                # 上一个订单的收银流程可能让 POS 停留在非预期页面。
                # 在操作任何控件之前先校验收银页面，确保尽早失败而不是盲目点击。
                step = "收银页面校验"
                self.driver.prepare_cashier()

            step = "选择订单日期"
            self.driver.select_order_date(order)
            event(f"已选择日期 {order.order_date.isoformat()}")

            for item in order.items:
                if self._stop_event.is_set():
                    result.status = OrderStatus.SKIPPED
                    result.failed_step = "用户停止"
                    event(f"订单 {order.order_no} 被停止")
                    return self._finish(result)
                self._pause_event.wait()
                step = f"录入条码 {item.barcode}"
                self.driver.enter_item(item)
                event(f"已录入条码 {item.barcode}，数量 {item.quantity}")

            step = "商品列表校验"
            self.driver.verify_items(order)
            event(f"商品列表校验通过，共 {order.item_count} 个商品")

            step = "全选商品"
            self.driver.select_all_items()
            event("已全选商品")

            step = "修改订单总额"
            self.driver.change_order_total(order)
            event(f"已修改订单总额 {order.total_received}")

            step = "收银并打印"
            result.print_triggered = self.driver.checkout(order)
            event("已完成收银流程" if result.print_triggered else "已完成收银流程，未触发打印")

            result.status = OrderStatus.SUCCESS
            event(f"订单 {order.order_no} 录入成功")
            return self._finish(result)
        except ItemLookupError as exc:
            # 条码在 POS 中查不到：跳过该单（不中止批次），并清空购物车避免残留污染下一单。
            self.logger.warning("订单 %s 在步骤 %s 条码查不到，跳过该单: %s", order.order_no, step, exc)
            result.status = OrderStatus.ITEM_NOT_FOUND
            result.failed_step = step
            result.error = str(exc)
            event(f"订单 {order.order_no} 条码查不到，已跳过：{exc}")
            try:
                self.driver.reset_order()
                event("已清空购物车，继续处理下一单")
            except Exception as reset_exc:
                # 清空失败意味着 POS 中残留本单商品，继续录单会污染后续订单，按致命错误处理。
                self.logger.exception("订单 %s 清空购物车失败", order.order_no)
                result.status = OrderStatus.FAILED
                result.failed_step = "清空购物车"
                result.error = f"{exc}；清空购物车失败: {reset_exc}"
                event(f"清空购物车失败，终止批次: {reset_exc}")
            return self._finish(result)
        except Exception as exc:
            # 用户主动停止：标记为跳过，不作为失败
            if self._stop_event.is_set() or (isinstance(exc, POSDriverError) and "用户停止" in str(exc)):
                self.logger.info("订单 %s 在步骤 %s 被用户停止", order.order_no, step)
                result.status = OrderStatus.SKIPPED
                result.failed_step = "用户停止"
                result.error = "用户主动停止"
                event(f"订单 {order.order_no} 被停止")
                return self._finish(result)
            self.logger.exception("订单 %s 在步骤 %s 失败", order.order_no, step)
            result.status = OrderStatus.FAILED
            result.failed_step = step
            result.error = str(exc)
            result.screenshot_path = capture_screenshot(self.screenshot_dir, order.order_no)
            event(f"订单 {order.order_no} 失败: {step} - {exc}")
            if result.screenshot_path:
                event(f"失败截图: {result.screenshot_path}")
            return self._finish(result)

    @staticmethod
    def _finish(result: OrderResult) -> OrderResult:
        result.finished_at = datetime.now()
        return result

    def _log_pos_nodes(self, title: str) -> None:
        try:
            snapshots = self.driver.inspect_cashier_nodes()
        except POSDriverError as exc:
            self._emit(f"{title}: 获取失败 - {exc}")
            return
        if not snapshots:
            self._emit(f"{title}: 无节点快照")
            return
        self._emit(f"{title}: " + "; ".join(snapshot.format_for_log() for snapshot in snapshots))

    def _emit(self, message: str) -> None:
        self.logger.info(message)
        if self.progress_callback:
            self.progress_callback(message)
