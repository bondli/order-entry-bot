"""测试订单 Excel 解析器（纯 openpyxl 逻辑，无需 GUI）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook

from order_entry_bot.excel_reader import (
    OrderExcelError,
    is_blank_cell,
    load_orders,
    parse_order_date,
    write_status_column,
)

HEADERS = ("订单号", "订单实收", "商品总数", "支付方式", "条码", "数量", "尺码/颜色", "商品实收")

# 带「录单状态」列的表头（断点续传）
STATUS_HEADERS = HEADERS + ("录单状态",)


def write_workbook(path: Path, rows: list[tuple]) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.append(list(HEADERS))
    for row in rows:
        ws.append(list(row))
    wb.save(path)
    return path


def write_workbook_with_status(path: Path, rows: list[tuple]) -> Path:
    """写一份带「录单状态」列的订单表。"""

    wb = Workbook()
    ws = wb.active
    ws.append(list(STATUS_HEADERS))
    for row in rows:
        ws.append(list(row))
    wb.save(path)
    return path


class TestLoadOrders:
    def test_basic_grouping_and_inheritance(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [
                ("20260706004", 243.00, 2, "weixin", "6942394154645", 1, "M/黑", 120.00),
                (None, None, None, None, "6942541774139", 2, "L/白", 123.00),
                ("20260706003", 74.00, 1, "card", "6937069250678", 1, "S/蓝", 74.00),
            ],
        )
        orders, summary = load_orders(path)
        assert summary.order_count == 2
        assert summary.item_count == 3
        first, second = orders
        assert first.order_no == "20260706004"
        assert first.order_date == date(2026, 7, 6)
        assert first.total_received == Decimal("243.00")
        assert first.item_count == 2
        assert first.items[1].quantity == 2
        assert second.order_no == "20260706003"

    def test_numeric_barcodes_and_order_numbers(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [(20260706004, 100, 1, "card", 6942394154645, 1, "", None)],
        )
        orders, _ = load_orders(path)
        assert orders[0].order_no == "20260706004"
        assert orders[0].items[0].barcode == "6942394154645"

    def test_item_count_mismatch_warns(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [
                ("20260706004", 243.00, 5, "weixin", "6942394154645", 1, "", None),
                (None, None, None, None, "6942541774139", 1, "", None),
            ],
        )
        _, summary = load_orders(path)
        assert len(summary.warnings) == 1
        assert "商品总数为 5" in summary.warnings[0]

    def test_missing_header_rejected(self, tmp_path):
        wb = Workbook()
        ws = wb.active
        ws.append(["订单号", "条码", "数量"])
        ws.append(["20260706004", "123", 1])
        path = tmp_path / "bad.xlsx"
        wb.save(path)
        with pytest.raises(OrderExcelError, match="缺少必要字段"):
            load_orders(path)

    def test_first_row_without_order_no_rejected(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [(None, None, None, None, "6942394154645", 1, "", None)],
        )
        with pytest.raises(OrderExcelError, match="缺少订单号"):
            load_orders(path)

    def test_blank_order_no_rejected(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [("   ", 100, 1, "card", "6942394154645", 1, "", None)],
        )
        with pytest.raises(OrderExcelError, match="空白"):
            load_orders(path)

    def test_non_contiguous_duplicate_order_no_rejected(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [
                ("20260706004", 100, 1, "card", "111", 1, "", None),
                ("20260706003", 200, 1, "card", "222", 1, "", None),
                ("20260706004", 100, 1, "card", "333", 1, "", None),
            ],
        )
        with pytest.raises(OrderExcelError, match="重复出现"):
            load_orders(path)

    def test_consecutive_repeated_order_no_is_continuation(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [
                ("20260706004", 100, 2, "card", "111", 1, "", None),
                ("20260706004", 100, 2, "card", "222", 3, "", None),
            ],
        )
        orders, summary = load_orders(path)
        assert summary.order_count == 1
        assert orders[0].item_count == 2
        assert orders[0].items[1].quantity == 3

    def test_quantity_must_be_positive_integer(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [("20260706004", 100, 1, "card", "111", 0, "", None)],
        )
        with pytest.raises(OrderExcelError, match="大于等于 1"):
            load_orders(path)

    def test_money_is_quantized(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [("20260706004", 243.005, 1, "card", "111", 1, "", None)],
        )
        orders, _ = load_orders(path)
        assert orders[0].total_received == Decimal("243.00").quantize(Decimal("0.01"))

    def test_empty_workbook_rejected(self, tmp_path):
        wb = Workbook()
        path = tmp_path / "empty.xlsx"
        wb.save(path)
        with pytest.raises(OrderExcelError):
            load_orders(path)


class TestParseOrderDate:
    def test_valid_date(self):
        assert parse_order_date("20260706004", 2) == date(2026, 7, 6)

    def test_invalid_date_rejected(self):
        with pytest.raises(OrderExcelError, match="有效日期"):
            parse_order_date("20261340004", 2)

    def test_short_order_no_rejected(self):
        with pytest.raises(OrderExcelError, match="有效日期"):
            parse_order_date("2026", 2)


class TestPlaceholderTolerance:
    """0 元订单的「商品实收」列常被填成 "---"。

    旧实现只把 None/"" 当空值，``Decimal("---")`` 抛 InvalidOperation ->
    OrderExcelError 从 load_orders 冒出去 -> 一行脏数据让【整张表】一条都进不去。
    这里验证占位符已按"无值"处理。
    """

    def test_dash_placeholder_in_item_received(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [("20260706004", 0, 1, "card", "6942394154645", 1, "M/黑", "---")],
        )
        orders, summary = load_orders(path)
        assert summary.order_count == 1
        assert orders[0].total_received == Decimal("0")
        assert orders[0].items[0].item_received is None

    @pytest.mark.parametrize("placeholder", ["---", "--", "-", "—", "/", "N/A", "无", "", "   "])
    def test_various_placeholders_are_treated_as_blank(self, tmp_path, placeholder):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [("20260706004", 0, 1, "card", "6942394154645", 1, "", placeholder)],
        )
        orders, _ = load_orders(path)
        assert orders[0].items[0].item_received is None

    def test_real_garbage_is_still_rejected(self, tmp_path):
        """这是真正的脏数据而不是占位符，必须继续报错——校验不能放得太松。"""

        path = write_workbook(
            tmp_path / "orders.xlsx",
            [("20260706004", 100, 1, "card", "6942394154645", 1, "", "abc元")],
        )
        with pytest.raises(OrderExcelError, match="不是有效金额"):
            load_orders(path)

    def test_placeholder_order_total_asks_for_manual_fix(self, tmp_path):
        """「订单实收」是必填金额：占位符无法安全推断，必须明确报错而不是当成 0。"""

        path = write_workbook(
            tmp_path / "orders.xlsx",
            [("20260706004", "---", 1, "card", "6942394154645", 1, "", "---")],
        )
        with pytest.raises(OrderExcelError, match="占位符"):
            load_orders(path)

    def test_placeholder_barcode_reports_missing_barcode(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [("20260706004", 0, 1, "card", "---", 1, "", None)],
        )
        with pytest.raises(OrderExcelError, match="缺少条码"):
            load_orders(path)

    @pytest.mark.parametrize("value", [None, "", "  ", "---", "—", "/", "N/A", "无"])
    def test_is_blank_cell(self, value):
        assert is_blank_cell(value) is True

    @pytest.mark.parametrize("value", [0, 0.0, "0", "100.00", "abc"])
    def test_is_blank_cell_false(self, value):
        assert is_blank_cell(value) is False


class TestEntryStatusColumn:
    """「录单状态」列 + 断点续传：重新上传时自动跳过已成功的订单。"""

    def test_completed_order_is_skipped(self, tmp_path):
        path = write_workbook_with_status(
            tmp_path / "orders.xlsx",
            [
                ("20260706004", 100, 1, "card", "111", 1, "", None, "成功"),
                ("20260706003", 200, 1, "card", "222", 1, "", None, ""),
            ],
        )
        orders, summary = load_orders(path)
        assert [order.order_no for order in orders] == ["20260706003"]
        assert summary.order_count == 1
        assert summary.completed_order_count == 1
        assert any("自动跳过" in warning for warning in summary.warnings)

    def test_status_is_read_from_order_first_row_only(self, tmp_path):
        """状态挂在订单首行；续行的状态列不参与判断。"""

        path = write_workbook_with_status(
            tmp_path / "orders.xlsx",
            [
                ("20260706004", 100, 2, "card", "111", 1, "", None, ""),
                (None, None, None, None, "222", 1, "", None, "成功"),
            ],
        )
        orders, summary = load_orders(path)
        assert [order.order_no for order in orders] == ["20260706004"]
        assert orders[0].entry_status == ""
        assert summary.completed_order_count == 0

    def test_all_completed_reports_clear_error(self, tmp_path):
        path = write_workbook_with_status(
            tmp_path / "orders.xlsx",
            [("20260706004", 100, 1, "card", "111", 1, "", None, "成功")],
        )
        with pytest.raises(OrderExcelError, match="没有需要录入的订单"):
            load_orders(path)

    def test_legacy_file_without_status_column_is_unaffected(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [("20260706004", 100, 1, "card", "111", 1, "", None)],
        )
        orders, summary = load_orders(path)
        assert len(orders) == 1
        assert summary.completed_order_count == 0
        assert orders[0].entry_status == ""

    def test_write_status_column_creates_and_round_trips(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [
                ("20260706004", 100, 1, "card", "111", 1, "", None),
                ("20260706003", 200, 1, "card", "222", 1, "", None),
            ],
        )
        written = write_status_column(
            path, {"20260706004": "成功", "20260706003": "条码查不到"}
        )
        assert written == 2
        # 回读：已成功的被跳过，条码查不到的仍留在待录队列
        orders, summary = load_orders(path)
        assert [order.order_no for order in orders] == ["20260706003"]
        assert summary.completed_order_count == 1

    def test_write_status_column_updates_existing_column(self, tmp_path):
        path = write_workbook_with_status(
            tmp_path / "orders.xlsx",
            [("20260706004", 100, 1, "card", "111", 1, "", None, "未录")],
        )
        written = write_status_column(path, {"20260706004": "成功"})
        assert written == 1
        with pytest.raises(OrderExcelError, match="没有需要录入的订单"):
            load_orders(path)

    def test_write_status_column_ignores_unknown_orders(self, tmp_path):
        path = write_workbook(
            tmp_path / "orders.xlsx",
            [("20260706004", 100, 1, "card", "111", 1, "", None)],
        )
        assert write_status_column(path, {"99999999999": "成功"}) == 0
