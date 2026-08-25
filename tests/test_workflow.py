"""使用假 POS 驱动的工作流测试（不涉及 GUI 自动化）。"""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal

from order_entry_bot.models import Order, OrderItem, OrderStatus
from order_entry_bot.pos_driver.base import POSDriver, POSDriverError
from order_entry_bot.workflow import OrderEntryWorkflow


def make_order(order_no: str, day: int = 6) -> Order:
    return Order(
        order_no=order_no,
        order_date=date(2026, 7, day),
        total_received=Decimal("100.00"),
        expected_item_count=1,
        payment_method="card",
        items=(OrderItem(barcode="123", quantity=1, row_number=2),),
        source_first_row=2,
    )


class FakeDriver(POSDriver):
    def __init__(self, fail_on_order: str | None = None) -> None:
        self.fail_on_order = fail_on_order
        self.prepare_calls = 0
        self.entered: list[str] = []
        self._current = ""

    def connect(self) -> None:
        pass

    def prepare_cashier(self) -> None:
        self.prepare_calls += 1

    def select_order_date(self, order: Order) -> None:
        self._current = order.order_no

    def enter_item(self, item: OrderItem) -> None:
        if self.fail_on_order and self._current == self.fail_on_order:
            raise POSDriverError("模拟录入失败")
        self.entered.append(item.barcode)

    def select_all_items(self) -> None:
        pass

    def change_order_total(self, order: Order) -> None:
        pass

    def checkout(self, order: Order) -> bool:
        return True


def make_workflow(driver: POSDriver, tmp_path) -> OrderEntryWorkflow:
    logger = logging.getLogger("test_workflow")
    logger.addHandler(logging.NullHandler())
    return OrderEntryWorkflow(
        driver=driver,
        output_dir=tmp_path / "outputs",
        screenshot_dir=tmp_path / "shots",
        logger=logger,
    )


class TestWorkflow:
    def test_successful_batch(self, tmp_path):
        driver = FakeDriver()
        workflow = make_workflow(driver, tmp_path)
        results = workflow.run([make_order("20260706001"), make_order("20260706002")])
        assert [r.status for r in results] == [OrderStatus.SUCCESS, OrderStatus.SUCCESS]
        # 批次级检查 + 订单 2 的逐单复核。
        assert driver.prepare_calls == 2
        assert (tmp_path / "outputs" / "result.xlsx").exists()

    def test_failure_aborts_and_marks_remaining_skipped(self, tmp_path):
        driver = FakeDriver(fail_on_order="20260706002")
        workflow = make_workflow(driver, tmp_path)
        results = workflow.run([make_order(f"2026070600{i}") for i in (1, 2, 3)])
        statuses = [r.status for r in results]
        assert statuses == [OrderStatus.SUCCESS, OrderStatus.FAILED, OrderStatus.SKIPPED]
        assert results[2].failed_step == "未开始"
        assert (tmp_path / "outputs" / "result.xlsx").exists()

    def test_user_stop_marks_remaining_skipped(self, tmp_path):
        driver = FakeDriver()
        workflow = make_workflow(driver, tmp_path)
        orders = [make_order(f"2026070600{i}") for i in (1, 2, 3)]

        original_run_one = workflow._run_one

        def run_one_and_stop(order, index, total):
            result = original_run_one(order, index, total)
            workflow.stop()
            return result

        workflow._run_one = run_one_and_stop
        results = workflow.run(orders)
        statuses = [r.status for r in results]
        assert statuses[0] == OrderStatus.SUCCESS
        assert all(status == OrderStatus.SKIPPED for status in statuses[1:])
        assert workflow.stopped is True

    def test_stopped_property_defaults_false(self, tmp_path):
        workflow = make_workflow(FakeDriver(), tmp_path)
        assert workflow.stopped is False
