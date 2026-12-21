"""测试不需要 GUI 的纯逻辑：配置序列化/反序列化和 POS 日期下拉解析。"""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from order_entry_bot.config import (
    AppConfig,
    POSAutomationConfig,
    app_config_from_dict,
    load_config,
    resolve_pos_selectable_date,
    save_default_config,
)


class TestResolvePosSelectableDate:
    today = date(2026, 8, 25)

    def test_today_is_index_zero(self):
        selected, index, clamped = resolve_pos_selectable_date(self.today, self.today, 9)
        assert (selected, index, clamped) == (self.today, 0, False)

    def test_recent_date_maps_to_its_index(self):
        target = self.today - timedelta(days=3)
        selected, index, clamped = resolve_pos_selectable_date(target, self.today, 9)
        assert (selected, index, clamped) == (target, 3, False)

    def test_oldest_selectable_date_is_in_range(self):
        target = self.today - timedelta(days=8)
        selected, index, clamped = resolve_pos_selectable_date(target, self.today, 9)
        assert (selected, index, clamped) == (target, 8, False)

    def test_older_than_window_clamps_to_oldest(self):
        target = self.today - timedelta(days=30)
        selected, index, clamped = resolve_pos_selectable_date(target, self.today, 9)
        assert selected == self.today - timedelta(days=8)
        assert index == 8
        assert clamped is True

    def test_future_date_clamps_to_today(self):
        target = self.today + timedelta(days=5)
        selected, index, clamped = resolve_pos_selectable_date(target, self.today, 9)
        assert (selected, index, clamped) == (self.today, 0, True)

    def test_max_items_is_sanitized(self):
        selected, index, clamped = resolve_pos_selectable_date(self.today, self.today, 0)
        assert (selected, index, clamped) == (self.today, 0, False)


class TestResolvePosSelectableDateRealWindow:
    """复现"最早日期选不到"的真实场景。

    POS 下拉实测是 09-20 ~ 09-27 共 8 项，而系统日期是 09-28（POS 营业日落后一天），
    旧代码用 `date.today()` 当索引 0、把硬编码的 9 当项数，索引会整体偏一位。
    """

    pos_newest = date(2026, 9, 27)
    system_today = date(2026, 9, 28)

    def test_earliest_item_of_eight_is_index_seven(self):
        selected, index, clamped = resolve_pos_selectable_date(date(2026, 9, 20), self.pos_newest, 8)
        assert (selected, index, clamped) == (date(2026, 9, 20), 7, False)

    def test_system_date_anchor_shifts_index_by_one(self):
        target = date(2026, 9, 21)
        _, real_index, _ = resolve_pos_selectable_date(target, self.pos_newest, 8)
        _, wrong_index, _ = resolve_pos_selectable_date(target, self.system_today, 9)
        assert real_index == 6
        assert wrong_index == 7
        assert real_index != wrong_index

    def test_target_older_than_window_clamps_to_actual_oldest(self):
        selected, index, clamped = resolve_pos_selectable_date(date(2026, 9, 1), self.pos_newest, 8)
        assert selected == date(2026, 9, 20)
        assert index == 7
        assert clamped is True

    def test_target_newer_than_window_clamps_to_actual_newest(self):
        selected, index, clamped = resolve_pos_selectable_date(date(2026, 10, 5), self.pos_newest, 8)
        assert (selected, index, clamped) == (self.pos_newest, 0, True)


class TestConfigRoundTrip:
    def test_save_and_load_default_config(self, tmp_path):
        path = tmp_path / "config" / "local.json"
        save_default_config(path)
        config = load_config(path)
        assert isinstance(config, AppConfig)
        assert config.pos.quantity_update_strategy == "repeat_barcode"
        # 伯俊 POS 日期下拉实测为 8 项（今天 + 前 7 天），旧的 9 会让索引整体偏一位
        assert config.pos.date_dropdown_max_items == 8
        assert config.pos.date_dropdown_item_count_autodetect is True
        assert config.pos.date_candidate_min_confidence == 0.3
        assert config.pos.amount_template_timeout_seconds == 2.0
        assert config.pos.skip_checkout_amount_reverify is True
        assert config.pos.optional_node_timeout_seconds == 2.0
        assert config.pos.dialog_detect_timeout_seconds == 1.5
        # 录单后收银页就绪等待 / 打印框轮询等待
        assert config.pos.cashier_ready_timeout_seconds == 6.0
        assert config.pos.post_checkout_ready_timeout_seconds == 8.0
        assert config.pos.print_dialog_wait_seconds == 5.0
        assert config.pos.print_dialog_title_keywords
        # 改价后的校验：轮询金额小区域，不再等 10s 模板兜底
        assert config.pos.discount_verify_timeout_seconds == 3.0
        assert config.pos.discount_confirm_timeout_seconds <= 1.0
        assert config.pos.dialog_ocr_region is None
        # DPI 自适应模板缩放：仓库模板基准 192 DPI（2880×1800 视频 ≈ 1440×900@200%）
        assert config.pos.template_scaling_enabled is True
        assert config.pos.template_reference_dpi == 192.0
        assert config.pos.template_scale_discovery is True
        assert config.pos.template_scale_min == 0.35
        assert config.pos.template_scale_max == 2.5
        assert config.pos.templates["date_label"].reference_dpi is None
        # 同屏并排布局：默认启用「贴靠 POS 右侧」
        assert config.window_layout == "right_of_pos"
        assert config.window_layout_gap_px == 12
        assert config.window_layout_margin_px == 8
        assert config.window_layout_min_width_px == 1100
        assert config.window_layout_min_height_px == 720
        assert "date_label" in config.pos.templates
        assert "barcode_input" in config.pos.points

    def test_layout_configuration_round_trip(self, tmp_path):
        path = tmp_path / "local.json"
        path.write_text(
            '{"window_layout": "off", "window_layout_gap_px": 4, "window_layout_min_width_px": 900, '
            '"pos": {"cashier_ready_timeout_seconds": 12, "discount_verify_timeout_seconds": 1.5}}',
            encoding="utf-8",
        )
        config = load_config(path)
        assert config.window_layout == "off"
        assert config.window_layout_gap_px == 4
        assert config.window_layout_min_width_px == 900
        assert config.window_layout_margin_px == 8  # 未写的字段保持默认
        assert config.pos.cashier_ready_timeout_seconds == 12
        assert config.pos.discount_verify_timeout_seconds == 1.5

    def test_template_reference_dpi_override_round_trip(self, tmp_path):
        path = tmp_path / "local.json"
        path.write_text(
            '{"pos": {"template_reference_dpi": 144, '
            '"templates": {"date_label": {"path": "date_label.png", "threshold": 0.8, "reference_dpi": 96}}}}',
            encoding="utf-8",
        )
        config = load_config(path)
        assert config.pos.template_reference_dpi == 144
        assert config.pos.templates["date_label"].reference_dpi == 96

    def test_load_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_config(tmp_path / "missing.json")

    def test_unknown_keys_are_ignored(self):
        config = app_config_from_dict({"pos": {"unknown_key": 1, "step_delay_seconds": 0.5}})
        assert config.pos.step_delay_seconds == 0.5
        assert isinstance(config.pos, POSAutomationConfig)

    def test_partial_pos_config_keeps_defaults(self):
        config = app_config_from_dict({"pos": {"template_threshold": 0.7}})
        assert config.pos.template_threshold == 0.7
        assert config.pos.default_timeout_seconds == 10.0
