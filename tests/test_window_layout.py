"""同屏并排布局（POS 在左、自动录单助手在右）的几何计算测试。"""
from __future__ import annotations

import sys

import pytest

from order_entry_bot.window_layout import Rect, compute_right_side_layout


class TestComputeRightSideLayout:
    def test_docks_to_right_of_pos_without_overlap(self):
        work = Rect(0, 0, 3840, 2088)
        pos = Rect(113, 71, 1912, 1243)  # 本机实测：POS 窗口 1799x1172
        layout = compute_right_side_layout(work, pos, gap=12, margin=8, min_width=1100, min_height=720)
        assert layout.ok
        app = Rect(layout.x, layout.y, layout.x + layout.width, layout.y + layout.height)
        assert app.left >= pos.right + 12
        assert not app.intersects(pos)
        assert work.contains(app)
        assert layout.width == 3840 - 8 - (1912 + 12)
        assert layout.height == 2088 - 16
        assert layout.pos_fully_visible

    def test_insufficient_width_does_not_overlap_pos(self):
        work = Rect(0, 0, 1920, 1040)
        pos = Rect(0, 0, 1900, 1000)  # POS 几乎占满整块屏
        layout = compute_right_side_layout(work, pos, gap=12, margin=8, min_width=1100, min_height=720)
        assert not layout.ok
        assert layout.available_width == 0
        assert "至少需要 1100px" in layout.message

    def test_narrow_remaining_space_still_fits_compact_window(self):
        # 非 4K 显示器：POS 占据左侧后右边仅剩 658px，紧凑布局（最小 640px）仍应贴靠成功
        work = Rect(0, 0, 1920, 1040)
        pos = Rect(0, 0, 1242, 1000)
        layout = compute_right_side_layout(work, pos, gap=12, margin=8, min_width=640, min_height=720)
        assert layout.ok
        assert layout.available_width == 1920 - 8 - (1242 + 12)
        assert layout.width == layout.available_width

    def test_lowres_1920_with_1270px_pos_still_docks_with_560_min_width(self):
        # 2026-12-27 实机：1920×1080@100%，POS 窗口约占 1270px → 右侧只剩 635px；
        # 旧默认最小宽度 640 会让贴靠失败（差 5px）。新默认 560 应能正常贴靠。
        work = Rect(0, 0, 1920, 1040)
        pos = Rect(-5, 3, 1265, 794)
        layout = compute_right_side_layout(work, pos, gap=12, margin=8, min_width=560, min_height=720)
        assert layout.ok
        assert layout.available_width == 1920 - 8 - (1265 + 12) == 635
        assert layout.width == 635

    def test_partial_space_below_minimum_reports_available_width(self):
        work = Rect(0, 0, 1920, 1040)
        pos = Rect(0, 0, 1400, 1000)
        layout = compute_right_side_layout(work, pos, gap=12, margin=8, min_width=1100, min_height=720)
        assert not layout.ok
        assert layout.available_width == 1920 - 8 - 1412

    def test_small_height_fails(self):
        work = Rect(0, 0, 3000, 700)
        pos = Rect(0, 0, 1000, 680)
        layout = compute_right_side_layout(work, pos, gap=12, margin=8, min_width=1100, min_height=720)
        assert not layout.ok
        assert "高度" in layout.message

    def test_works_on_secondary_monitor_with_offset(self):
        work = Rect(1920, 40, 5760, 2100)  # 副屏在主屏右侧，且任务栏/偏移不同
        pos = Rect(1960, 80, 3560, 1560)
        layout = compute_right_side_layout(work, pos, gap=16, margin=10, min_width=1100, min_height=720)
        assert layout.ok
        assert layout.x == pos.right + 16
        assert layout.y == work.top + 10
        app = Rect(layout.x, layout.y, layout.x + layout.width, layout.y + layout.height)
        assert work.contains(app)
        assert not app.intersects(pos)

    def test_tolerates_few_pixels_outside_work_area(self):
        # 窗口贴边时 GetWindowRect 常带几像素不可见阴影边框（left=-4 之类）
        work = Rect(0, 0, 3840, 2088)
        pos = Rect(-4, 6, 1795, 1178)
        layout = compute_right_side_layout(work, pos, gap=12, margin=8, min_width=1100, min_height=720)
        assert layout.ok
        assert layout.pos_fully_visible
        assert layout.x == 1795 + 12

    def test_pos_off_screen_is_flagged(self):
        work = Rect(0, 0, 3840, 2088)
        pos = Rect(-200, 6, 1795, 1178)  # POS 左侧有 200px 在屏幕外
        layout = compute_right_side_layout(work, pos, gap=12, margin=8, min_width=1100, min_height=720)
        assert layout.ok
        assert layout.pos_fully_visible is False


class TestWindowEnumeration:
    @pytest.mark.skipif(sys.platform != "win32", reason="仅 Windows 提供 Win32 窗口枚举")
    def test_list_top_level_windows_returns_rects(self):
        from order_entry_bot.window_layout import list_top_level_windows

        windows = list_top_level_windows()
        assert windows, "Windows 上至少应能枚举到任务栏等可见窗口"
        for window in windows[:20]:
            assert window.hwnd > 0
            assert window.title
            assert window.rect.width > 0 and window.rect.height > 0
