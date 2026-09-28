"""使用假 POS 驱动的工作流测试（不涉及 GUI 自动化）。"""
from __future__ import annotations

import logging
from datetime import date
from decimal import Decimal

from order_entry_bot.entry_status import load_status_map
from order_entry_bot.models import Order, OrderItem, OrderStatus
from order_entry_bot.pos_driver.base import ItemLookupError, POSDriver, POSDriverError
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
    def __init__(
        self,
        fail_on_order: str | None = None,
        not_found_on_order: str | None = None,
        fail_reset: bool = False,
    ) -> None:
        self.fail_on_order = fail_on_order
        self.not_found_on_order = not_found_on_order
        self.fail_reset = fail_reset
        self.prepare_calls = 0
        self.reset_calls = 0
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
        if self.not_found_on_order and self._current == self.not_found_on_order:
            raise ItemLookupError(f"模拟条码查不到: {item.barcode}")
        self.entered.append(item.barcode)

    def select_all_items(self) -> None:
        pass

    def reset_order(self) -> None:
        self.reset_calls += 1
        if self.fail_reset:
            raise POSDriverError("模拟清空购物车失败")
        self.entered.clear()

    def change_order_total(self, order: Order) -> None:
        pass

    def checkout(self, order: Order) -> bool:
        return True


def make_workflow(driver: POSDriver, tmp_path, source_path=None) -> OrderEntryWorkflow:
    logger = logging.getLogger("test_workflow")
    logger.addHandler(logging.NullHandler())
    return OrderEntryWorkflow(
        driver=driver,
        output_dir=tmp_path / "outputs",
        screenshot_dir=tmp_path / "shots",
        logger=logger,
        source_path=source_path,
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

    def test_item_not_found_skips_order_and_continues(self, tmp_path):
        """条码查不到的单被跳过：不中止批次，且清空购物车后继续下一单。"""
        driver = FakeDriver(not_found_on_order="20260706002")
        workflow = make_workflow(driver, tmp_path)
        results = workflow.run([make_order(f"2026070600{i}") for i in (1, 2, 3)])
        statuses = [r.status for r in results]
        assert statuses == [
            OrderStatus.SUCCESS,
            OrderStatus.ITEM_NOT_FOUND,
            OrderStatus.SUCCESS,
        ]
        # 跳过第 2 单后清空一次购物车；清空后第 3 单重新录入（列表被清空过，故只剩 1 条）。
        assert driver.reset_calls == 1
        assert driver.entered == ["123"]
        assert results[1].failed_step == "录入条码 123"
        assert (tmp_path / "outputs" / "result.xlsx").exists()

    def test_item_not_found_reset_failure_aborts_batch(self, tmp_path):
        """清空购物车失败时按致命错误处理：中止批次并把剩余订单记为 skipped。"""
        driver = FakeDriver(not_found_on_order="20260706002", fail_reset=True)
        workflow = make_workflow(driver, tmp_path)
        results = workflow.run([make_order(f"2026070600{i}") for i in (1, 2, 3)])
        statuses = [r.status for r in results]
        assert statuses == [OrderStatus.SUCCESS, OrderStatus.FAILED, OrderStatus.SKIPPED]
        assert results[1].failed_step == "清空购物车"


class TestEntryStatusPersistence:
    """断点续传：每单状态落盘到 entry_status.json，并回写到源 Excel 的「录单状态」列。"""

    def test_status_file_records_every_result(self, tmp_path):
        driver = FakeDriver(not_found_on_order="20260706002")
        workflow = make_workflow(driver, tmp_path)
        workflow.run([make_order(f"2026070600{i}") for i in (1, 2, 3)])

        status_map = load_status_map(tmp_path / "outputs" / "entry_status.json")
        assert status_map == {
            "20260706001": "成功",
            "20260706002": "条码查不到",
            "20260706003": "成功",
        }

    def test_failed_orders_are_recorded_but_not_marked_success(self, tmp_path):
        driver = FakeDriver(fail_on_order="20260706002")
        workflow = make_workflow(driver, tmp_path)
        workflow.run([make_order(f"2026070600{i}") for i in (1, 2, 3)])

        status_map = load_status_map(tmp_path / "outputs" / "entry_status.json")
        assert status_map["20260706001"] == "成功"
        # 失败单必须记录为失败，绝不能被当成"已完成"而在下次被跳过
        assert status_map["20260706002"] == "失败"
        assert status_map["20260706003"] == "跳过"

    def test_status_column_written_back_to_source_excel(self, tmp_path):
        from openpyxl import Workbook, load_workbook

        source = tmp_path / "orders.xlsx"
        wb = Workbook()
        ws = wb.active
        ws.append(["订单号", "订单实收", "商品总数", "支付方式", "条码", "数量", "尺码/颜色", "商品实收"])
        for i in (1, 2):
            ws.append([f"2026070600{i}", 100, 1, "card", "123", 1, "", None])
        wb.save(source)

        driver = FakeDriver()
        workflow = make_workflow(driver, tmp_path, source_path=source)
        workflow.run([make_order("20260706001"), make_order("20260706002")])

        reread = load_workbook(source)
        sheet = reread.active
        headers = [cell.value for cell in sheet[1]]
        assert "录单状态" in headers
        status_column = headers.index("录单状态") + 1
        assert sheet.cell(row=2, column=status_column).value == "成功"
        assert sheet.cell(row=3, column=status_column).value == "成功"

    def test_write_back_failure_does_not_break_batch(self, tmp_path):
        """源 Excel 路径不存在时（例如被删除）不能把批次带崩。"""

        driver = FakeDriver()
        workflow = make_workflow(driver, tmp_path, source_path=tmp_path / "missing.xlsx")
        results = workflow.run([make_order("20260706001")])
        assert results[0].status == OrderStatus.SUCCESS
        # 权威状态落在 json 里，续传不受回写失败影响
        assert load_status_map(tmp_path / "outputs" / "entry_status.json")["20260706001"] == "成功"
