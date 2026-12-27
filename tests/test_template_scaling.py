"""换电脑 / 改 Windows 缩放比例后的 DPI 自适应模板缩放测试。"""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

cv2 = pytest.importorskip("cv2")
from PIL import Image  # noqa: E402

import order_entry_bot.pos_driver.visual_driver as vd  # noqa: E402
from order_entry_bot import vision  # noqa: E402
from order_entry_bot.config import POSAutomationConfig, TemplateConfig  # noqa: E402
from order_entry_bot.pos_driver.visual_driver import VisualPOSDriver  # noqa: E402
from order_entry_bot.template_metadata import (  # noqa: E402
    get_template_reference_dpi,
    load_template_metadata,
    metadata_path,
    record_template_capture,
    save_template_metadata,
    set_legacy_reference_dpi,
)

ASSETS = Path(__file__).resolve().parents[1] / "assets" / "templates"
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pos_cashier_clean_144dpi.png"
LOWRES_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pos_cashier_clean_96dpi.png"
LOWRES_DIALOG_FIXTURE = Path(__file__).resolve().parent / "fixtures" / "pos_discount_dialog_96dpi.png"


def _load_frame(second: float):
    """加载 144 DPI 的实机截屏（参数保留以兼容旧调用；仓库模板已改为实机截图）。"""
    frame = cv2.imread(str(FIXTURE))
    if frame is None:
        pytest.skip("无法读取 144 DPI 实机截屏 fixture")
    return frame


def _scaled_frame(frame, scale: float):
    h, w = frame.shape[:2]
    interpolation = cv2.INTER_AREA if scale < 1 else cv2.INTER_CUBIC
    return cv2.resize(frame, (int(round(w * scale)), int(round(h * scale))), interpolation=interpolation)


class TestTemplateMetadataStore:
    def test_record_capture_writes_reference_dpi_and_window_size(self, tmp_path):
        record_template_capture(
            tmp_path, "barcode_input.png", reference_dpi=144, window_width=1799, window_height=1172
        )
        metadata = load_template_metadata(tmp_path)
        entry = metadata["templates"]["barcode_input.png"]
        assert entry["reference_dpi"] == 144.0
        assert entry["window_width"] == 1799
        assert entry["window_height"] == 1172
        written = json.loads(metadata_path(tmp_path).read_text(encoding="utf-8"))
        assert written["templates"]["barcode_input.png"]["reference_dpi"] == 144.0

    def test_recapture_updates_reference_dpi(self, tmp_path):
        record_template_capture(tmp_path, "date_label.png", reference_dpi=144)
        record_template_capture(tmp_path, "date_label.png", reference_dpi=192)
        assert load_template_metadata(tmp_path)["templates"]["date_label.png"]["reference_dpi"] == 192.0

    def test_per_file_dpi_wins_over_legacy_fallback(self, tmp_path):
        record_template_capture(tmp_path, "barcode_input.png", reference_dpi=120)
        metadata = load_template_metadata(tmp_path)
        metadata = set_legacy_reference_dpi(tmp_path, metadata, 144)
        assert get_template_reference_dpi(metadata, "barcode_input.png") == 120.0
        # 没有自己记录的旧模板才用 legacy 值
        assert get_template_reference_dpi(metadata, "date_label.png") == 144.0
        assert get_template_reference_dpi(metadata, "unknown.png") == 144.0

    def test_missing_or_corrupt_metadata_is_empty(self, tmp_path):
        assert load_template_metadata(tmp_path) == {"version": 1, "templates": {}}
        metadata_path(tmp_path).write_text("{not json", encoding="utf-8")
        assert load_template_metadata(tmp_path) == {"version": 1, "templates": {}}
        metadata_path(tmp_path).write_text(json.dumps({"templates": {"x.png": {"reference_dpi": "bad"}}}))
        assert load_template_metadata(tmp_path)["templates"] == {}

    def test_invalid_dpi_is_ignored(self, tmp_path):
        record_template_capture(tmp_path, "x.png", reference_dpi=0)
        record_template_capture(tmp_path, "y.png", reference_dpi=-10)
        assert load_template_metadata(tmp_path)["templates"] == {}

    def test_save_keeps_only_supported_fields(self, tmp_path):
        save_template_metadata(tmp_path, {"templates": {"a.png": {"reference_dpi": 144}}, "junk": 1})
        reloaded = load_template_metadata(tmp_path)
        assert "junk" not in reloaded
        assert reloaded["templates"]["a.png"]["reference_dpi"] == 144.0


def _dpi_driver(tmp_path, dpi: int = 144, frame=None):
    """构造一个带假窗口句柄/假 DPI 的驱动（不触碰真实屏幕与鼠标）。"""
    driver = VisualPOSDriver(config=POSAutomationConfig())
    driver.window = SimpleNamespace(left=0, top=0, width=100, height=100, _hWnd=12345)
    driver._template_metadata = load_template_metadata(tmp_path)
    return driver


class TestTemplateScaleFactor:
    def test_bundled_templates_use_metadata_reference_144_dpi(self, tmp_path, monkeypatch):
        """assets/templates/metadata.json 记录实机模板为 144 DPI → 96 DPI 窗口缩放 96/144。"""
        monkeypatch.setattr(vd, "user_template_dir", lambda: tmp_path)
        monkeypatch.setattr(vd, "get_window_dpi", lambda hwnd: 96)
        driver = _dpi_driver(tmp_path)
        assert driver._template_scale_factor("barcode_input") == pytest.approx(96 / 144)
        assert driver._template_scale_factor("checkout") == pytest.approx(96 / 144)

    def test_user_template_uses_recorded_capture_dpi(self, tmp_path, monkeypatch):
        (tmp_path / "barcode_input.png").write_bytes(b"fake-png")
        record_template_capture(tmp_path, "barcode_input.png", reference_dpi=96)
        monkeypatch.setattr(vd, "user_template_dir", lambda: tmp_path)
        monkeypatch.setattr(vd, "get_window_dpi", lambda hwnd: 144)
        driver = _dpi_driver(tmp_path)
        assert driver._template_scale_factor("barcode_input") == pytest.approx(144 / 96)
        # 用户目录里没有同名文件（date_label）→ 用仓库模板 metadata 的 144 DPI
        # 当前 DPI 也是 144 → 不需要缩放
        assert driver._template_scale_factor("date_label") is None

    def test_legacy_templates_fall_back_to_legacy_dpi(self, tmp_path, monkeypatch):
        (tmp_path / "barcode_input.png").write_bytes(b"fake-png")
        metadata = load_template_metadata(tmp_path)
        set_legacy_reference_dpi(tmp_path, metadata, 192)
        monkeypatch.setattr(vd, "user_template_dir", lambda: tmp_path)
        monkeypatch.setattr(vd, "get_window_dpi", lambda hwnd: 96)
        driver = _dpi_driver(tmp_path)
        assert driver._template_scale_factor("barcode_input") == pytest.approx(96 / 192)

    def test_per_template_config_override(self, tmp_path, monkeypatch):
        monkeypatch.setattr(vd, "user_template_dir", lambda: tmp_path)
        monkeypatch.setattr(vd, "get_window_dpi", lambda hwnd: 144)
        driver = _dpi_driver(tmp_path)
        driver.config.templates["date_label"] = TemplateConfig("date_label.png", 0.80, None, 144.0)
        # 当前 DPI == 模板 reference_dpi → 无需缩放
        assert driver._template_scale_factor("date_label") is None

    def test_scaling_can_be_disabled(self, tmp_path, monkeypatch):
        monkeypatch.setattr(vd, "user_template_dir", lambda: tmp_path)
        monkeypatch.setattr(vd, "get_window_dpi", lambda hwnd: 144)
        driver = _dpi_driver(tmp_path)
        driver.config.template_scaling_enabled = False
        assert driver._template_scale_factor("barcode_input") is None

    def test_no_hwnd_means_no_scaling(self, tmp_path, monkeypatch):
        monkeypatch.setattr(vd, "user_template_dir", lambda: tmp_path)
        driver = _dpi_driver(tmp_path)
        driver.window = SimpleNamespace(left=0, top=0, width=100, height=100)
        assert driver._window_dpi() is None
        assert driver._template_scale_factor("barcode_input") is None


class TestScaledMatchingOnDifferentDpiFrames:
    @pytest.mark.parametrize("dpi", [120, 96])
    def test_required_nodes_match_after_dpi_scaling(self, tmp_path, monkeypatch, dpi):
        """把 144 DPI 实机截屏缩成 120/96 DPI 的屏幕：
        不缩放模板匹配不上；按 DPI 比例缩放后全部命中。"""
        scale = dpi / 144.0
        frame = _scaled_frame(_load_frame(52.0), scale)
        height, width = frame.shape[:2]
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=0, width=width, height=height, _hWnd=12345)
        driver._template_metadata = {"version": 1, "templates": {}}
        monkeypatch.setattr(vd, "user_template_dir", lambda: tmp_path / "empty_user_dir")
        monkeypatch.setattr(vision, "user_template_dir", lambda: tmp_path / "empty_user_dir")
        monkeypatch.setattr(vd, "get_window_dpi", lambda hwnd: dpi)
        monkeypatch.setattr(driver, "_window_region", lambda: (0, 0, width, height))

        def fake_screenshot(region=None):
            return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))

        monkeypatch.setattr(vd, "screenshot_image", fake_screenshot)

        names = ["date_label", "barcode_input", "total_discount", "checkout"]
        # 先证明「不缩放」确实不行（否则这个测试就没意义）
        driver.config.template_scaling_enabled = False
        unscaled = driver._match_window_templates(names)
        assert not all(match.found for match in unscaled.values())
        driver.config.template_scaling_enabled = True

        matches = driver._match_window_templates(names)
        assert all(matches[name].found for name in names), matches
        # 缩放后回报的宽高 = 原始模板 × DPI 比例
        original_width = cv2.imread(str(ASSETS / "barcode_input.png")).shape[1]
        assert matches["barcode_input"].width == int(round(original_width * scale))

        snapshots = driver.inspect_cashier_nodes()
        assert all(snapshot.found for snapshot in snapshots)
        assert driver._is_cashier_page_clean() is True


class TestLowResolutionDisplay:
    def test_96dpi_lowres_real_screenshot_required_nodes_found(self, tmp_path, monkeypatch):
        """实机 1920×1080@100%：1270×791 的 POS 窗口按 96/144 缩放后，低 DPI 字体
        渲染差异会让 date_label / total_discount 的普通 BGR 匹配低于阈值。
        模糊多尺度兜底应能找回它们，且不能误命中不存在的 discount_confirm。"""
        frame = cv2.imread(str(LOWRES_FIXTURE))
        assert frame is not None
        height, width = frame.shape[:2]
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=0, width=width, height=height, _hWnd=12345)
        driver._template_metadata = {"version": 1, "templates": {}}
        monkeypatch.setattr(vd, "user_template_dir", lambda: tmp_path / "none_user_templates")
        monkeypatch.setattr(vision, "user_template_dir", lambda: tmp_path / "none_user_templates")
        monkeypatch.setattr(vd, "get_window_dpi", lambda hwnd: 96)
        monkeypatch.setattr(driver, "_window_region", lambda: (0, 0, width, height))
        def fake_screenshot(region=None):
            return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))

        monkeypatch.setattr(vd, "screenshot_image", fake_screenshot)
        # _radio_circle_center_offset / _is_radio_filled 内部是
        # from order_entry_bot.vision import screenshot_image（运行时取 vision 模块属性）
        monkeypatch.setattr(vision, "screenshot_image", fake_screenshot)
        names = ["date_label", "barcode_input", "total_discount", "checkout", "order_total_amount", "select_all"]
        matches = driver._match_window_templates(names)
        assert all(matches[name].found for name in names), {
            name: (matches[name].found, round(matches[name].confidence, 3)) for name in names
        }
        assert driver._is_cashier_page_clean() is True
        absent = driver._match_window_templates(["discount_confirm"])["discount_confirm"]
        assert absent.found is False, "模糊兜底不能把空白页误判成有折扣确认按钮"

    def test_96dpi_discount_dialog_radio_center_and_probe(self, tmp_path, monkeypatch):
        """2026-12-27 低分辨率实机：对话框左边界离单选列很近，旧的左扩 padding
        把边框当圆圈 → 点击点偏左 25px；旧的固定 24×24 探针又把未选中的空心圆
        误判为已填充 → 不点特价 radio 就把金额敲进折扣率输入框。"""
        frame = cv2.imread(str(LOWRES_DIALOG_FIXTURE))
        assert frame is not None
        height, width = frame.shape[:2]
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=0, width=width, height=height, _hWnd=12345)
        driver._template_metadata = {"version": 1, "templates": {}}
        monkeypatch.setattr(vd, "user_template_dir", lambda: tmp_path / "none_user_templates")
        monkeypatch.setattr(vision, "user_template_dir", lambda: tmp_path / "none_user_templates")
        monkeypatch.setattr(vd, "get_window_dpi", lambda hwnd: 96)
        monkeypatch.setattr(driver, "_window_region", lambda: (0, 0, width, height))
        def fake_screenshot(region=None):
            if region is None:
                return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
            left, top, region_w, region_h = region
            crop = frame[max(0, top):max(0, top) + region_h, max(0, left):max(0, left) + region_w]
            return Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))

        monkeypatch.setattr(vd, "screenshot_image", fake_screenshot)
        monkeypatch.setattr(vision, "screenshot_image", fake_screenshot)
        match = driver._match_window_templates(["special_price_radio"])["special_price_radio"]
        assert match.found, match.message
        offset = driver._radio_circle_center_offset(match)
        assert offset is not None
        click_x = match.center[0] + offset[0]
        click_y = match.center[1] + offset[1]
        # 实机低分辨率截屏里“特价” radio 圆心约在 (429,206)
        assert abs(click_x - 429) <= 4 and abs(click_y - 206) <= 4, (click_x, click_y)
        # 截屏时折扣率选中、特价未选中 → 特价圆心探针必须为 False
        assert driver._is_radio_filled(click_x, click_y) is False
        # 已选中的“折扣率” radio 圆心（约 428,156）探针应为 True，证明探针本身没坏
        assert driver._is_radio_filled(428, 156) is True


class TestLegacyTemplateDiscovery:
    def test_legacy_templates_auto_discover_capture_dpi_and_persist(self, tmp_path, monkeypatch):
        # 旧模板：用户目录里有四个收银页模板，但 metadata.json 不存在
        for name in ("date_label", "barcode_input", "total_discount", "checkout"):
            shutil.copyfile(ASSETS / f"{name}.png", tmp_path / f"{name}.png")
        assert not metadata_path(tmp_path).exists()

        frame = _load_frame(52.0)  # 实机截屏本身就是 144 DPI
        height, width = frame.shape[:2]
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=0, width=width, height=height, _hWnd=12345)
        driver._template_metadata = load_template_metadata(tmp_path)
        monkeypatch.setattr(vd, "user_template_dir", lambda: tmp_path)
        monkeypatch.setattr(vision, "user_template_dir", lambda: tmp_path)
        monkeypatch.setattr(vd, "get_window_dpi", lambda hwnd: 144)
        monkeypatch.setattr(driver, "_window_region", lambda: (0, 0, width, height))
        monkeypatch.setattr(
            vd,
            "screenshot_image",
            lambda region=None: Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)),
        )

        assert driver._template_scale_factor("barcode_input") is None  # 校准前不知道采集 DPI
        driver._ensure_legacy_template_scaling()

        saved = load_template_metadata(tmp_path)
        assert saved.get("legacy_reference_dpi") == 144.0
        assert driver._template_metadata.get("legacy_reference_dpi") == 144.0
        # 当前窗口 144 DPI 与校准出的模板参考 DPI 144 相同 → 无需缩放
        assert driver._template_scale_factor("barcode_input") is None
        matches = driver._match_window_templates(["date_label", "barcode_input", "total_discount", "checkout"])
        assert all(match.found for match in matches.values()), matches

    def test_discovery_does_not_run_twice_in_same_driver(self, tmp_path, monkeypatch):
        for name in ("barcode_input", "total_discount", "checkout", "date_label"):
            shutil.copyfile(ASSETS / f"{name}.png", tmp_path / f"{name}.png")
        frame = _load_frame(52.0)
        height, width = frame.shape[:2]
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=0, width=width, height=height, _hWnd=12345)
        driver._template_metadata = load_template_metadata(tmp_path)
        monkeypatch.setattr(vd, "user_template_dir", lambda: tmp_path)
        monkeypatch.setattr(vision, "user_template_dir", lambda: tmp_path)
        monkeypatch.setattr(vd, "get_window_dpi", lambda hwnd: 144)
        monkeypatch.setattr(driver, "_window_region", lambda: (0, 0, width, height))
        calls = {"n": 0}

        def fake_screenshot(region=None):
            calls["n"] += 1
            return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))

        monkeypatch.setattr(vd, "screenshot_image", fake_screenshot)
        driver._ensure_legacy_template_scaling()
        first_calls = calls["n"]
        assert first_calls >= 1
        driver._ensure_legacy_template_scaling()
        assert calls["n"] == first_calls


class TestTemplateCacheInvalidation:
    def test_overwritten_template_is_reloaded(self, tmp_path):
        src = ASSETS / "barcode_input.png"
        target = tmp_path / "barcode_input.png"
        shutil.copyfile(src, target)
        first = vision._load_template_bgr(target)
        assert first.shape[:2] == (75, 369)
        # 模拟「模板截取」覆盖同名文件：换一张不同尺寸的模板
        smaller = cv2.resize(first, (300, 60), interpolation=cv2.INTER_AREA)
        tmp_file = target.with_name("new.png")
        cv2.imwrite(str(tmp_file), smaller)
        tmp_file.replace(target)
        second = vision._load_template_bgr(target)
        assert second.shape[:2] == (60, 300)

    def test_scaled_template_cache_is_reused_and_invalidated(self, tmp_path, monkeypatch):
        src = ASSETS / "barcode_input.png"
        target = tmp_path / "barcode_input.png"
        shutil.copyfile(src, target)
        calls = {"n": 0}
        real_resize = cv2.resize

        def counting_resize(*args, **kwargs):
            calls["n"] += 1
            return real_resize(*args, **kwargs)

        monkeypatch.setattr(vision.cv2, "resize", counting_resize)
        first = vision._load_template_bgr_scaled(target, 0.5)
        second = vision._load_template_bgr_scaled(target, 0.5)
        assert first.shape == second.shape
        assert first is second
        assert calls["n"] == 1
        # 文件被覆盖后缓存失效并重新缩放
        before_altered = calls["n"]
        altered = cv2.resize(first, (200, 30), interpolation=cv2.INTER_AREA)
        assert calls["n"] == before_altered + 1  # 这次 resize 是测试自己做的，不是缓存
        tmp_file = target.with_name("altered.png")
        cv2.imwrite(str(tmp_file), altered)
        tmp_file.replace(target)
        third = vision._load_template_bgr_scaled(target, 0.5)
        assert third.shape[1] == 100
        assert calls["n"] == before_altered + 2
