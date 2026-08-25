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


class TestConfigRoundTrip:
    def test_save_and_load_default_config(self, tmp_path):
        path = tmp_path / "config" / "local.json"
        save_default_config(path)
        config = load_config(path)
        assert isinstance(config, AppConfig)
        assert config.pos.quantity_update_strategy == "repeat_barcode"
        assert config.pos.date_dropdown_max_items == 9
        assert config.pos.optional_node_timeout_seconds == 2.0
        assert config.pos.dialog_detect_timeout_seconds == 1.5
        assert "date_label" in config.pos.templates
        assert "barcode_input" in config.pos.points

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
