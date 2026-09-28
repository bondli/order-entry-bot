"""录单状态记录（断点续传）的纯逻辑测试，不涉及 GUI。"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from order_entry_bot.entry_status import (
    STATUS_FAILED,
    STATUS_NOT_FOUND,
    STATUS_SUCCESS,
    filter_pending_orders,
    is_success,
    load_status_map,
    record_status,
    save_status_map,
    status_label_for,
    status_path,
)
from order_entry_bot.models import Order, OrderItem, OrderResult, OrderStatus


def make_order(order_no: str, entry_status: str = "") -> Order:
    return Order(
        order_no=order_no,
        order_date=date(2026, 9, 20),
        total_received=Decimal("100.00"),
        expected_item_count=1,
        payment_method="card",
        items=(OrderItem(barcode="123", quantity=1, row_number=2),),
        source_first_row=2,
        entry_status=entry_status,
    )


def make_result(order_no: str, status: OrderStatus) -> OrderResult:
    now = datetime(2026, 9, 28, 11, 0, 0)
    return OrderResult(
        order_no=order_no,
        order_date=date(2026, 9, 20),
        total_received=Decimal("100.00"),
        item_count=1,
        status=status,
        started_at=now,
        finished_at=now,
    )


class TestStatusLabel:
    def test_status_to_label(self):
        assert status_label_for(make_result("1", OrderStatus.SUCCESS)) == STATUS_SUCCESS
        assert status_label_for(make_result("1", OrderStatus.FAILED)) == STATUS_FAILED
        assert status_label_for(make_result("1", OrderStatus.ITEM_NOT_FOUND)) == STATUS_NOT_FOUND

    def test_pending_is_not_success(self):
        assert status_label_for(make_result("1", OrderStatus.PENDING)) == "未录"


class TestIsSuccess:
    def test_success_variants(self):
        for text in ("成功", "已完成", "success", " OK ", "1"):
            assert is_success(text) is True

    def test_non_success_variants(self):
        for text in (None, "", "失败", "条码查不到", "跳过", "未录"):
            assert is_success(text) is False


class TestStatusFile:
    def test_missing_file_returns_empty_map(self, tmp_path: Path):
        assert load_status_map(tmp_path / "nope.json") == {}

    def test_record_and_reload(self, tmp_path: Path):
        target = status_path(tmp_path)
        record_status(target, "20260920001", STATUS_SUCCESS)
        record_status(target, "20260920002", STATUS_NOT_FOUND)
        assert load_status_map(target) == {
            "20260920001": STATUS_SUCCESS,
            "20260920002": STATUS_NOT_FOUND,
        }

    def test_record_is_incremental(self, tmp_path: Path):
        """逐单落盘：中途崩溃也不丢已完成的进度。"""

        target = status_path(tmp_path)
        record_status(target, "20260920001", STATUS_SUCCESS)
        record_status(target, "20260920002", STATUS_SUCCESS)
        assert len(load_status_map(target)) == 2

    def test_corrupt_file_does_not_raise(self, tmp_path: Path):
        target = status_path(tmp_path)
        target.write_text("{not json", encoding="utf-8")
        assert load_status_map(target) == {}

    def test_save_overwrites(self, tmp_path: Path):
        target = status_path(tmp_path)
        save_status_map(target, {"a": STATUS_SUCCESS})
        save_status_map(target, {"b": STATUS_FAILED})
        assert load_status_map(target) == {"b": STATUS_FAILED}


class TestFilterPendingOrders:
    def test_skips_success_from_status_file(self):
        orders = [make_order("A"), make_order("B")]
        pending, completed = filter_pending_orders(orders, {"A": STATUS_SUCCESS})
        assert [order.order_no for order in pending] == ["B"]
        assert completed == {"A": "entry_status.json"}

    def test_skips_success_from_excel_column(self):
        orders = [make_order("A", entry_status="成功"), make_order("B")]
        pending, completed = filter_pending_orders(orders, {})
        assert [order.order_no for order in pending] == ["B"]
        assert completed == {"A": "Excel「录单状态」列"}

    def test_failed_orders_are_not_skipped(self):
        """失败/查不到/跳过的订单必须重新进队列，不能自动当作已完成。"""

        orders = [make_order("A", entry_status="失败"), make_order("B", entry_status="条码查不到")]
        pending, completed = filter_pending_orders(orders, {"B": STATUS_FAILED})
        assert [order.order_no for order in pending] == ["A", "B"]
        assert completed == {}

    def test_all_pending_when_no_status_info(self):
        orders = [make_order("A"), make_order("B")]
        pending, completed = filter_pending_orders(orders, {})
        assert len(pending) == 2
        assert completed == {}
