"""测试订单 Excel 解析器（纯 openpyxl 逻辑，无需 GUI）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook

from order_entry_bot.excel_reader import OrderExcelError, load_orders, parse_order_date

HEADERS = ("订单号", "订单实收", "商品总数", "支付方式", "条码", "数量", "尺码/颜色", "商品实收")


def write_workbook(path: Path, rows: list[tuple]) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.append(list(HEADERS))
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
