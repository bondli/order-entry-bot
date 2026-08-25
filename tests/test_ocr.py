"""测试 OCR 日期辅助函数（纯解析/选择逻辑）。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from order_entry_bot.ocr import choose_dropdown_candidate, parse_dates, parse_money


class TestParseDates:
    def test_iso_format(self):
        assert parse_dates("2026-08-25") == [date(2026, 8, 25)]

    def test_slash_and_dot_formats(self):
        assert parse_dates("2026/8/5") == [date(2026, 8, 5)]
        assert parse_dates("2026.08.05") == [date(2026, 8, 5)]

    def test_chinese_format(self):
        assert parse_dates("2026年8月25日") == [date(2026, 8, 25)]

    def test_compact_format(self):
        assert parse_dates("20260825") == [date(2026, 8, 25)]

    def test_common_ocr_confusions(self):
        assert parse_dates("2O26-O8-25") == [date(2026, 8, 25)]
        assert parse_dates("2026-08-2S") == [date(2026, 8, 25)]
        assert parse_dates("2026年8月l5日") == [date(2026, 8, 15)]

    def test_embedded_in_label_text(self):
        assert parse_dates("单据日期: 2026-08-25") == [date(2026, 8, 25)]

    def test_invalid_dates_rejected(self):
        assert parse_dates("2026-13-40") == []
        assert parse_dates("没有日期") == []
        assert parse_dates("") == []

    def test_duplicates_deduplicated(self):
        assert parse_dates("2026-08-25 2026-08-25") == [date(2026, 8, 25)]


class TestChooseDropdownCandidate:
    candidates = [
        (date(2026, 8, 25), 100, 200),
        (date(2026, 8, 24), 100, 248),
        (date(2026, 8, 23), 100, 296),
    ]

    def test_target_in_list_clicks_it(self):
        chosen, clamped = choose_dropdown_candidate(self.candidates, date(2026, 8, 24))
        assert chosen[0] == date(2026, 8, 24)
        assert chosen[2] == 248
        assert clamped is False

    def test_older_target_clicks_oldest(self):
        chosen, clamped = choose_dropdown_candidate(self.candidates, date(2026, 7, 1))
        assert chosen[0] == date(2026, 8, 23)
        assert clamped is True

    def test_future_target_clicks_oldest_per_business_rule(self):
        # 业务规则（README）：当目标日期不可选时，始终点击最早可选日期。
        chosen, clamped = choose_dropdown_candidate(self.candidates, date(2026, 9, 1))
        assert chosen[0] == date(2026, 8, 23)
        assert clamped is True

    def test_empty_candidates_raise(self):
        with pytest.raises(ValueError):
            choose_dropdown_candidate([], date(2026, 8, 25))


class TestParseMoney:
    def test_plain_decimal(self):
        assert parse_money("243.00") == [Decimal("243.00")]

    def test_currency_symbols_and_suffix(self):
        assert parse_money("¥243.00") == [Decimal("243.00")]
        assert parse_money("￥243.00元") == [Decimal("243.00")]
        assert parse_money("应收: 243.00") == [Decimal("243.00")]

    def test_thousand_separator(self):
        assert parse_money("1,234.56") == [Decimal("1234.56")]

    def test_common_ocr_confusions(self):
        assert parse_money("24B.00") == [Decimal("248.00")]
        assert parse_money("1O0.50") == [Decimal("100.50")]

    def test_integer_amount_accepted(self):
        assert parse_money("243") == [Decimal("243")]

    def test_decimals_preferred_over_integers(self):
        # 当存在小数金额时，同一行的纯整数会被忽略。
        assert parse_money("2件 243.00") == [Decimal("243.00")]

    def test_date_like_text_falls_back_to_integers(self):
        # 无小数点 -> 整数；驱动层会额外跳过日期行。
        assert parse_money("2026-08-25") == [Decimal("2026"), Decimal("8"), Decimal("25")]

    def test_empty_and_garbage(self):
        assert parse_money("") == []
        assert parse_money("没有数字") == []

    def test_duplicates_deduplicated(self):
        assert parse_money("243.00 243.00") == [Decimal("243.00")]
