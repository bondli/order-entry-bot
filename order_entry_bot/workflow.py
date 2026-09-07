from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from time import monotonic

from .models import Order, OrderResult, OrderStatus
from .pos_driver.base import POSDriver, POSDriverError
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
    ) -> None:
        self.driver = driver
        self.output_dir = Path(output_dir)
        self.screenshot_dir = Path(screenshot_dir)
        self.logger = logger or logging.getLogger(__name__)
        self.progress_callback = progress_callback
        self.result_callback = result_callback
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
                success_count = sum(1 for item in results if item.status == OrderStatus.SUCCESS)
                failed_count = sum(1 for item in results if item.status == OrderStatus.FAILED)
                skipped_count = sum(1 for item in results if item.status == OrderStatus.SKIPPED)
                elapsed = monotonic() - batch_start_monotonic
                self._emit(
                    f"批次结束: end={datetime.now():%Y-%m-%d %H:%M:%S}, elapsed={elapsed:.1f}s, "
                    f"total_orders={len(orders)}, success={success_count}, failed={failed_count}, skipped={skipped_count}"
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
