"""「录完一单之后识别出问题」与「改完总额后校验太久」的回归测试。

大部分用例基于 docs 里的参考录屏帧（无需真实 POS），用假时钟控制轮询，
所以测试既快又能精确断言调用次数/等待时间。
"""
from __future__ import annotations

import os
import tempfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

cv2 = pytest.importorskip("cv2")
from PIL import Image  # noqa: E402

import order_entry_bot.ocr as ocr_module  # noqa: E402
import order_entry_bot.pos_driver.visual_driver as vd  # noqa: E402
import order_entry_bot.vision as vision_module  # noqa: E402
from order_entry_bot.config import POSAutomationConfig  # noqa: E402
from order_entry_bot.models import Order, OrderItem  # noqa: E402
from order_entry_bot.ocr import OcrLine  # noqa: E402
from order_entry_bot.pos_driver.base import ItemLookupError, POSDriverError, POSNodeSnapshot  # noqa: E402
from order_entry_bot.pos_driver.visual_driver import MatchResult, VisualPOSDriver  # noqa: E402

VIDEO_ONE_ITEM = Path(__file__).resolve().parents[1] / "docs" / "1订单1商品.mp4"
FIXTURE_CLEAN_144 = Path(__file__).resolve().parent / "fixtures" / "pos_cashier_clean_144dpi.png"


class FakeClock:
    """可控的 time 替代品：sleep 直接推进时间，monotonic 每调用一次也小幅推进。"""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        self.now += 0.01
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.now += max(0.0, float(seconds))


def _load_frame(second: float):
    cap = cv2.VideoCapture(str(VIDEO_ONE_ITEM))
    if not cap.isOpened():
        pytest.skip("无法打开参考视频")
    fps = cap.get(cv2.CAP_PROP_FPS) or 30
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(second * fps))
    ok, frame = cap.read()
    cap.release()
    if not ok or frame is None:
        pytest.skip("无法读取参考视频帧")
    return frame


def _frame_driver(frame, monkeypatch) -> VisualPOSDriver:
    """构造一个以录屏帧当屏幕的驱动（只做截图/模板匹配，不点鼠标键盘）。"""
    _isolate_user_templates(monkeypatch)
    driver = VisualPOSDriver(config=POSAutomationConfig())
    height, width = frame.shape[:2]
    driver.window = SimpleNamespace(left=0, top=0, width=width, height=height)

    def fake_screenshot(region=None):
        if region is None:
            return Image.fromarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
        left, top, w, h = region
        crop = frame[max(0, top) : top + h, max(0, left) : left + w]
        return Image.fromarray(cv2.cvtColor(crop, cv2.COLOR_BGR2RGB))

    monkeypatch.setattr(vd, "screenshot_image", fake_screenshot)
    return driver


def _isolate_user_templates(monkeypatch):
    """测试固定用仓库自带模板：屏蔽真实用户目录里已截取的模板。"""
    empty = Path(tempfile.gettempdir()) / f"oeb_test_empty_templates_{os.getpid()}"
    monkeypatch.setattr(vd, "user_template_dir", lambda: empty)
    monkeypatch.setattr(vision_module, "user_template_dir", lambda: empty)
    return empty


@pytest.fixture(scope="module")
def frames():
    return {
        15.0: _load_frame(15.0),  # 收银页（日期与模板相同）
        32.0: _load_frame(32.0),  # 修改总额折扣弹框打开
        46.0: _load_frame(46.0),  # 收银确认框（重付/确定可见）
        48.0: _load_frame(48.0),  # 打印输出另存为弹窗 + 收银确认框
        52.0: _load_frame(52.0),  # 新一单的空白收银页
    }


class TestCashierPageRecognition:
    def test_clean_cashier_page_all_required_nodes_found(self, frames, monkeypatch):
        # 仓库自带模板已同步为 144 DPI 实机截图 → 用同一实机截屏验证四个收银节点
        frame = cv2.imread(str(FIXTURE_CLEAN_144))
        assert frame is not None
        driver = _frame_driver(frame, monkeypatch)
        snapshots = driver.inspect_cashier_nodes()
        assert snapshots
        assert all(snapshot.found for snapshot in snapshots), snapshots
        assert driver._is_cashier_page_clean() is True

    def test_payment_dialog_is_not_cashier_ready(self, frames, monkeypatch):
        driver = _frame_driver(frames[46.0], monkeypatch)
        assert not all(snapshot.found for snapshot in driver.inspect_cashier_nodes())
        assert driver._is_cashier_page_clean() is False

    def test_print_save_dialog_is_not_cashier_ready(self, frames, monkeypatch):
        driver = _frame_driver(frames[48.0], monkeypatch)
        assert driver._is_cashier_page_clean() is False

    def test_prepare_cashier_polls_until_transition_finishes(self, monkeypatch):
        driver = VisualPOSDriver(config=POSAutomationConfig(cashier_ready_timeout_seconds=1.0, cashier_ready_poll_seconds=0.01))
        driver.window = SimpleNamespace(left=0, top=0, width=100, height=100)
        monkeypatch.setattr(driver, "_activate_window", lambda: None)
        calls = {"n": 0}
        missing = [POSNodeSnapshot("date_label", False), POSNodeSnapshot("barcode_input", True)]
        ready = [POSNodeSnapshot("date_label", True), POSNodeSnapshot("barcode_input", True)]

        def fake_inspect():
            calls["n"] += 1
            return missing if calls["n"] < 3 else ready

        monkeypatch.setattr(driver, "inspect_cashier_nodes", fake_inspect)
        driver.prepare_cashier()  # 前两次未就绪，第三次才就绪：不应抛错
        assert calls["n"] == 3

    def test_prepare_cashier_times_out_when_page_never_returns(self, monkeypatch):
        driver = VisualPOSDriver(config=POSAutomationConfig(cashier_ready_timeout_seconds=0.2, cashier_ready_poll_seconds=0.01))
        driver.window = SimpleNamespace(left=0, top=0, width=100, height=100)
        monkeypatch.setattr(driver, "_activate_window", lambda: None)
        monkeypatch.setattr(
            driver,
            "inspect_cashier_nodes",
            lambda: [POSNodeSnapshot("barcode_input", False, message="未找到")],
        )
        with pytest.raises(POSDriverError, match="收银页面"):
            driver.prepare_cashier()

    def test_dismiss_print_dialog_catches_a_late_dialog(self, monkeypatch):
        """打印/另存为窗口晚出现：轮询能等到它并取消，而不是过早 ESC 后把它留在屏幕上。"""
        driver = VisualPOSDriver(
            config=POSAutomationConfig(print_dialog_wait_seconds=2.0, print_dialog_poll_seconds=0.2)
        )
        clock = FakeClock()
        monkeypatch.setattr(vd, "time", clock)
        state = {"checks": 0}
        presses: list[str] = []

        def windows_present():
            state["checks"] += 1
            # 前两次检查（前 0.4s）还没有对话框；按 ESC 之后则报告已关闭
            return not presses and state["checks"] >= 3

        monkeypatch.setattr(driver, "_windows_print_dialog_present", windows_present)
        monkeypatch.setattr(driver, "_template_dialog_present", lambda name: False)
        monkeypatch.setattr(driver, "_is_cashier_page_clean", lambda: False)
        monkeypatch.setattr(driver, "_press", lambda key: presses.append(key))

        driver._dismiss_print_dialog(_make_order())

        assert presses == ["esc"]
        # 确实等了几轮（如果像旧代码那样固定 sleep 1.5s 后就判完，这里等不到第 3 次检查）
        assert len(clock.sleeps) >= 2


class TestItemAdditionDetection:
    def test_repeat_barcode_does_not_reuse_presence_as_proof(self, monkeypatch):
        """数量 2：第 2 次录入同一条码时，OCR「读到这个条码」不能算新增成功。"""
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=0, width=2880, height=1800)
        monkeypatch.setattr(driver, "_activate_window", lambda: None)
        monkeypatch.setattr(
            driver,
            "_match_window_templates",
            lambda names: {name: MatchResult(name=name, found=False) for name in names},
        )
        calls: list[tuple] = []
        monkeypatch.setattr(driver, "_enter_item_once", lambda barcode: calls.append(("enter", barcode)))
        monkeypatch.setattr(
            driver,
            "_wait_for_item_added",
            lambda barcode, **kwargs: calls.append(("wait", barcode, kwargs)),
        )
        quantities = iter([0, 1])
        signatures = iter(["sig-before-first", "sig-before-second"])
        monkeypatch.setattr(driver, "_read_total_quantity_snapshot", lambda: next(quantities))
        monkeypatch.setattr(driver, "_item_list_signature", lambda: next(signatures))

        driver.enter_item(OrderItem(barcode="6932335791046", quantity=2, row_number=2))

        waits = [item for item in calls if item[0] == "wait"]
        assert len(waits) == 2
        # 每轮都是「相对回车前 +1」，而不是旧的 i+1（导致第二轮永远等不到）
        assert [w[2]["expected_total_delta"] for w in waits] == [1, 1]
        assert [w[2]["barcode_already_present"] for w in waits] == [False, True]
        # 只有列表原本为空时的第一次录入才允许用 item_list_row 模板作为新增证据
        assert [w[2]["allow_row_template"] for w in waits] == [True, False]

    def test_stale_signals_do_not_fake_item_added(self, monkeypatch):
        """列表已有行、总量不涨、签名不变时，旧模板/旧条码命中不得判定为成功。"""
        driver = VisualPOSDriver(config=POSAutomationConfig(item_lookup_wait_seconds=2.5))
        driver.window = SimpleNamespace(left=0, top=0, width=2880, height=1800)
        monkeypatch.setattr(vd, "time", FakeClock())
        monkeypatch.setattr(driver, "_read_total_quantity_snapshot", lambda: 1)  # 总数量没有增加
        monkeypatch.setattr(driver, "_item_list_signature", lambda: "same-signature")  # 表格画面也没变
        monkeypatch.setattr(
            driver,
            "_match_window_templates",
            lambda names: {name: MatchResult(name=name, found=True, confidence=0.99) for name in names},
        )
        monkeypatch.setattr(driver, "_detect_item_not_found", lambda: False)
        monkeypatch.setattr(
            ocr_module,
            "read_lines",
            lambda region, scale=1.0: [OcrLine("6932335791046", 0.99, 100, 400)],
        )
        with pytest.raises(ItemLookupError):
            driver._wait_for_item_added(
                "6932335791046",
                before_signature="same-signature",
                before_total_quantity=1,
                expected_total_delta=1,
                expected_barcode_suffix="5791046",
                barcode_already_present=True,
                allow_row_template=False,
            )

    def test_row_template_accepted_for_emptied_cart(self, monkeypatch):
        """回车前没有商品行 → 之后 item_list_row 出现 = 真实的新增证据，应尽快通过。"""
        driver = VisualPOSDriver(config=POSAutomationConfig(item_lookup_wait_seconds=2.5))
        driver.window = SimpleNamespace(left=0, top=0, width=2880, height=1800)
        clock = FakeClock()
        monkeypatch.setattr(vd, "time", clock)
        monkeypatch.setattr(driver, "_read_total_quantity_snapshot", lambda: 0)
        monkeypatch.setattr(driver, "_item_list_signature", lambda: "before")
        monkeypatch.setattr(
            driver,
            "_match_window_templates",
            lambda names: {"item_list_row": MatchResult(name="item_list_row", found=True, confidence=0.99)},
        )
        monkeypatch.setattr(driver, "_detect_item_not_found", lambda: False)
        driver._wait_for_item_added(
            "6932335791046",
            before_signature="before",
            before_total_quantity=0,
            expected_total_delta=1,
            expected_barcode_suffix="5791046",
            barcode_already_present=False,
            allow_row_template=True,
        )
        assert len(clock.sleeps) == 0  # 第一次检查即通过，无需等待

    def _select_all_driver(self, monkeypatch, checked_states):
        driver = VisualPOSDriver(config=POSAutomationConfig())
        monkeypatch.setattr(vd, "time", FakeClock())
        monkeypatch.setattr(driver, "_activate_window", lambda: None)
        checked = iter(checked_states)
        monkeypatch.setattr(driver, "_is_select_all_checked", lambda: next(checked))
        captures = iter([([0] * 100, 10), ([255] * 100, 10), ([255] * 100, 10)])
        monkeypatch.setattr(driver, "_capture_checkbox_pixels", lambda: next(captures))
        clicks: list[object] = []
        monkeypatch.setattr(
            driver, "_click_node_or_point", lambda *args, **kwargs: clicks.append(args) or True
        )
        return driver, clicks

    def test_select_all_stops_as_soon_as_checkmark_is_detected(self, monkeypatch):
        driver, clicks = self._select_all_driver(monkeypatch, [False, True])
        driver.select_all_items()
        assert len(clicks) == 1, "对勾出现就应结束，不能补点第二次把全选切掉"

    def test_select_all_focus_only_pixel_change_does_not_count_as_checked(self, monkeypatch):
        """2026-12-27 低分辨率实机：第一次点击只给复选框加了焦点蓝框（像素差
        4.0%）但对勾没出现、实际 0 行被选中。应继续微调点击，而不是误判成功。"""
        driver, clicks = self._select_all_driver(monkeypatch, [False, False, True])
        driver.select_all_items()
        assert len(clicks) == 2, "像素变化但没有对勾时应继续尝试点击"


def _make_order(total: str = "150.00") -> Order:
    return Order(
        order_no="20260712001",
        order_date=date(2026, 7, 12),
        total_received=Decimal(total),
        expected_item_count=1,
        payment_method="cash",
        items=(OrderItem(barcode="6932335791046", quantity=1, row_number=2),),
        source_first_row=2,
    )


class TestDiscountVerifySpeed:
    def test_dialog_ocr_region_is_compact_and_covers_dialog_widgets(self):
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=0, width=2880, height=1800)
        left, top, width, height = driver._dialog_ocr_region()
        # 旧默认是 70%×76%≈53% 窗口面积；新默认应小于 25%
        assert width * height < 0.25 * 2880 * 1800
        # 实测弹框中的关键文字/按钮都应落在区域内：
        # 标题「修改总额折扣界面」、确定按钮、批量确认框的「确定」
        for px, py in [(1419, 173), (1647, 690), (1548, 468)]:
            assert left <= px <= left + width
            assert top <= py <= top + height

    def test_confirm_fallback_uses_short_timeout_not_10_seconds(self, monkeypatch):
        driver = VisualPOSDriver(config=POSAutomationConfig())
        seen: dict[str, float] = {}
        # 让流程走原来的“弹框还开着”的兜底路径（而不是新的“已关闭早退”）
        monkeypatch.setattr(driver, "_discount_dialog_template_visible", lambda: True)
        monkeypatch.setattr(driver, "_ocr_locate_dialog_button", lambda labels: None)

        def fake_try_find(name, timeout):
            seen["timeout"] = timeout
            return MatchResult(name=name, found=False, message="未找到")

        monkeypatch.setattr(driver, "_try_find_template", fake_try_find)
        monkeypatch.setattr(driver, "_dialog_still_open", lambda: False)  # 回车已经提交、弹框已关
        clicked: list[int] = []
        monkeypatch.setattr(driver, "_click_point", lambda *a, **k: clicked.append(1))

        driver._confirm_discount_dialog()

        assert seen["timeout"] == driver.config.discount_confirm_timeout_seconds
        assert seen["timeout"] <= 1.0
        assert not clicked, "弹框已关闭时不能按坐标盲点收银主界面"

    def test_confirm_skips_ocr_when_enter_already_closed_dialog(self, monkeypatch):
        """回车提交后弹框已关：不应再跑 OCR 找确定按钮（旧流程约 2.5s）。"""
        driver = VisualPOSDriver(config=POSAutomationConfig())
        monkeypatch.setattr(driver, "_discount_dialog_template_visible", lambda: False)
        monkeypatch.setattr(driver, "_dialog_still_open", lambda: False)
        calls = {"ocr": 0}

        def fake_ocr(labels):
            calls["ocr"] += 1
            return None

        monkeypatch.setattr(driver, "_ocr_locate_dialog_button", fake_ocr)
        driver._confirm_discount_dialog()
        assert calls["ocr"] == 0

    def test_amount_poll_succeeds_after_refresh_without_dialog_region_ocr(self, monkeypatch):
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=0, width=2880, height=1800)
        clock = FakeClock()
        monkeypatch.setattr(vd, "time", clock)
        monkeypatch.setattr(
            driver,
            "_match_window_templates",
            lambda names: {
                "order_total_amount": MatchResult(
                    name="order_total_amount", found=True, x=2600, y=1432, width=95, height=83, confidence=0.99
                )
            },
        )
        calls = {"n": 0}
        regions: list[tuple[int, int, int, int]] = []

        def fake_read_lines(region, scale=1.0):
            calls["n"] += 1
            regions.append(region)
            # 前两次金额还没刷新，第三次才出现期望的 150.00
            amount = "236.00" if calls["n"] < 3 else "150.00"
            return [OcrLine(f"原金额: {amount}", 0.99, 10, 10)]

        monkeypatch.setattr(ocr_module, "read_lines", fake_read_lines)

        def fail_if_called():
            raise AssertionError("成功路径不应再对整块弹框做 OCR 判断是否关闭")

        monkeypatch.setattr(driver, "_dialog_still_open", fail_if_called)

        driver._verify_total_discount_applied(_make_order("150.00"))

        assert calls["n"] == 3
        # 只扫描底部金额小区域（不是整块弹框/整窗）
        assert all(width * height < 0.12 * 2880 * 1800 for (_, _, width, height) in regions)

    def test_amount_poll_reports_mismatch_after_timeout(self, monkeypatch):
        driver = VisualPOSDriver(
            config=POSAutomationConfig(
                discount_verify_timeout_seconds=0.5, discount_verify_poll_seconds=0.05
            )
        )
        driver.window = SimpleNamespace(left=0, top=0, width=2880, height=1800)
        clock = FakeClock()
        monkeypatch.setattr(vd, "time", clock)
        monkeypatch.setattr(
            driver,
            "_match_window_templates",
            lambda names: {
                "order_total_amount": MatchResult(
                    name="order_total_amount", found=True, x=2600, y=1432, width=95, height=83, confidence=0.99
                )
            },
        )
        monkeypatch.setattr(
            ocr_module,
            "read_lines",
            lambda region, scale=1.0: [OcrLine("原金额: 236.00", 0.99, 10, 10)],
        )
        monkeypatch.setattr(driver, "_dialog_still_open", lambda: False)

        with pytest.raises(POSDriverError, match="未找到期望特价 150.00"):
            driver._verify_total_discount_applied(_make_order("150.00"))
        # 在超时窗口内确实做了多轮轮询（不是只读一次就失败）
        assert len(clock.sleeps) >= 1

    def test_amount_match_keeps_waiting_while_discount_dialog_still_visible(self, monkeypatch):
        """目标金额恰好等于原金额时，弹框背后的旧金额也会被读到——必须等弹框消失才通过。"""
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=0, width=2880, height=1800)
        clock = FakeClock()
        monkeypatch.setattr(vd, "time", clock)
        state = {"dialog_checks": 0, "ocr_calls": 0, "amount_region_reads": 0}

        def fake_match(names):
            if "order_total_amount" in names:
                return {
                    "order_total_amount": MatchResult(
                        name="order_total_amount", found=True, x=2600, y=1432, width=95, height=83, confidence=0.99
                    )
                }
            if "discount_confirm" in names:
                state["dialog_checks"] += 1
                # 前两次金额匹配时弹框的“确定”按钮模板仍在（还没关）；第三次才消失
                return {
                    "discount_confirm": MatchResult(
                        name="discount_confirm", found=state["dialog_checks"] < 3, confidence=0.99
                    )
                }
            return {}

        monkeypatch.setattr(driver, "_match_window_templates", fake_match)

        def fake_read_lines(region, scale=1.0):
            state["amount_region_reads"] += 1
            return [OcrLine("原金额: 150.00", 0.99, 10, 10)]

        monkeypatch.setattr(ocr_module, "read_lines", fake_read_lines)
        monkeypatch.setattr(
            driver, "_dialog_still_open", lambda: (_ for _ in ()).throw(AssertionError("不应调用 OCR 判关闭"))
        )

        driver._verify_total_discount_applied(_make_order("150.00"))

        assert state["amount_region_reads"] == 3
        assert state["dialog_checks"] == 3
        assert len(clock.sleeps) == 2


class TestDateLabelStaticFallback:
    def test_full_template_fails_but_static_part_still_matches(self, monkeypatch):
        """模板右半段（日期数字所在）变化后，整模板失配、左侧静态文字仍能命中。"""
        from order_entry_bot.vision import find_template_in_image, find_template_with_static_fallback

        template_path = Path(__file__).resolve().parents[1] / "assets" / "templates" / "date_label.png"
        template_bgr = cv2.imread(str(template_path))
        assert template_bgr is not None
        height, width = template_bgr.shape[:2]
        background = template_bgr[2, 2].copy()
        changed = template_bgr.copy()
        changed[:, int(width * 0.55):] = background  # 抹掉右侧（模拟内容变化导致整模板失配）
        image = Image.fromarray(cv2.cvtColor(changed, cv2.COLOR_BGR2RGB))

        assert not find_template_in_image("date_label", template_path, 0.80, image).found
        fallback = find_template_with_static_fallback(
            "date_label", template_path, 0.80, image, crop_fraction=0.55
        )
        assert fallback.found
        assert fallback.x == 0 and fallback.y == 0
        assert fallback.width == int(template_bgr.shape[1] * 0.55)
        assert fallback.height == template_bgr.shape[0]
        assert "静态" in fallback.message

    def test_driver_uses_static_fallback_for_date_label(self, monkeypatch):
        template_path = Path(__file__).resolve().parents[1] / "assets" / "templates" / "date_label.png"
        template_bgr = cv2.imread(str(template_path))
        height, width = template_bgr.shape[:2]
        changed = template_bgr.copy()
        changed[:, int(width * 0.55):] = template_bgr[2, 2]
        driver = VisualPOSDriver(config=POSAutomationConfig())
        _isolate_user_templates(monkeypatch)
        driver.window = SimpleNamespace(left=0, top=0, width=width, height=height)
        monkeypatch.setattr(
            vd,
            "screenshot_image",
            lambda region=None: Image.fromarray(cv2.cvtColor(changed, cv2.COLOR_BGR2RGB)),
        )
        match = driver._match_window_templates(["date_label"])["date_label"]
        assert match.found
        assert "静态" in match.message


class TestDiscountRadioReference:
    def test_plausible_radio_y_range_rejects_transition_artifacts(self):
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=7, width=1800, height=1174)
        assert driver._special_radio_y_is_plausible(313) is True
        assert driver._special_radio_y_is_plausible(89) is False

    def test_ocr_special_price_label_y_uses_the_static_radio_row(self, monkeypatch):
        """2026-12-21 实机 bug：不能用弹框过渡帧里误命中的模板 y 作参考行。"""
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=0, width=1800, height=1174)
        monkeypatch.setattr(
            ocr_module,
            "read_lines",
            lambda region, scale=1.0: [
                OcrLine("折扣率：", 0.99, 680, 233),
                OcrLine("特价：", 0.99, 680, 306),
                OcrLine("优惠金额：", 0.99, 681, 380),
            ],
        )
        assert driver._ocr_special_price_label_y() == 306

    def test_refresh_prefers_ocr_label_over_bogus_template_match(self, monkeypatch):
        driver = VisualPOSDriver(config=POSAutomationConfig())
        monkeypatch.setattr(driver, "_ocr_special_price_label_y", lambda: 316)
        monkeypatch.setattr(
            driver,
            "_match_window_templates",
            lambda names: {
                "special_price_radio": MatchResult(
                    name="special_price_radio",
                    found=True,
                    x=500,
                    y=62,
                    width=142,
                    height=54,
                    confidence=0.918,
                )
            },
        )
        driver._last_radio_cy = None
        driver._refresh_special_radio_reference()
        assert driver._last_radio_cy == 316

    def test_wait_for_discount_dialog_polls_until_it_appears(self, monkeypatch):
        driver = VisualPOSDriver(config=POSAutomationConfig())
        clock = FakeClock()
        monkeypatch.setattr(vd, "time", clock)
        calls = {"n": 0}

        def fake_still_open():
            calls["n"] += 1
            return calls["n"] >= 3

        monkeypatch.setattr(driver, "_dialog_still_open", fake_still_open)
        assert driver._wait_for_discount_dialog(timeout=2.0) is True
        assert calls["n"] == 3
        assert len(clock.sleeps) == 2


class TestOrderDateDropdownScroll:
    def _prep(self, monkeypatch):
        driver = VisualPOSDriver(config=POSAutomationConfig())
        monkeypatch.setattr(driver, "_date_field_box", lambda: (801, 158, 220, 44))
        monkeypatch.setattr(driver, "_click_date_field", lambda field_box: None)
        monkeypatch.setattr(driver, "_sleep", lambda: None)
        presses: list[str] = []
        clicks: list[tuple[int, int]] = []
        verified: list[date] = []
        monkeypatch.setattr(driver, "_press", lambda key: presses.append(key))
        monkeypatch.setattr(
            driver, "_verify_selected_date_ocr", lambda target, field_box: verified.append(target)
        )
        monkeypatch.setattr(
            vd, "pyautogui", SimpleNamespace(click=lambda x, y: clicks.append((x, y)))
        )
        return driver, presses, clicks, verified

    def test_scroll_to_target_when_older_dates_are_above_visible_list(self, monkeypatch):
        """2026-12-21 实机：下拉默认只显示 12-15~12-21，12-14 在滚动区上方。"""
        driver, presses, clicks, verified = self._prep(monkeypatch)
        visible = [
            (date(2026, 12, 15), 951, 236),
            (date(2026, 12, 16), 951, 276),
            (date(2026, 12, 21), 951, 470),
        ]
        scrolled = [(date(2026, 12, 14), 952, 233)] + visible
        calls = {"n": 0}

        def fake_read(field_box):
            calls["n"] += 1
            return visible if calls["n"] == 1 else scrolled

        monkeypatch.setattr(driver, "_read_dropdown_candidates", fake_read)
        driver._select_order_date_ocr(date(2026, 12, 14))
        assert presses == ["home"]
        assert clicks == [(952, 233)]
        assert verified == [date(2026, 12, 14)]

    def test_selects_earliest_when_target_predates_pos_range(self, monkeypatch):
        """实机 2026-12-21：订单 2026-12-13，但 POS 最早只能选 2026-12-14 →
        按既有业务规则应选择 2026-12-14 并继续，而不是报错中止。"""
        driver, presses, clicks, verified = self._prep(monkeypatch)
        visible = [
            (date(2026, 12, 14), 952, 233),
            (date(2026, 12, 15), 951, 272),
            (date(2026, 12, 21), 951, 470),
        ]
        monkeypatch.setattr(driver, "_read_dropdown_candidates", lambda field_box: visible)
        driver._select_order_date_ocr(date(2026, 12, 13))
        assert "home" in presses
        assert clicks == [(952, 233)]
        assert verified == [date(2026, 12, 14)]

    def test_dropdown_ocr_region_covers_the_whole_visible_date_list(self):
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=7, width=1800, height=1174)
        left, top, width, height = driver._dropdown_ocr_region((801, 158, 220, 44))
        # 实测最后一行 2026-12-21 的 cy≈470，旧区域 bottom≈354 把它截断了
        assert top + height >= 500


class TestQuantityCellOCR:
    def test_uses_candidate_nearest_to_quantity_column_not_first_line(self, monkeypatch):
        """实机 bug（2026-12-21 16:57）：±70px 裁剪把左邻品名尾部 DB3236222 的
        '22' 也读进来且排在前面 → 期望 1 却校验成 22。应取离数量列中心最近的 '1'。"""
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=7, width=1800, height=1174)
        monkeypatch.setattr(
            ocr_module,
            "read_lines",
            lambda region, scale=1.0: [
                OcrLine("22", 0.999, 697, 368),
                OcrLine("1", 0.996, 762, 370),
            ],
        )
        assert driver._read_quantity_cell(757, 362) == 1

    def test_ignores_candidate_far_from_quantity_column(self, monkeypatch):
        driver = VisualPOSDriver(config=POSAutomationConfig())
        driver.window = SimpleNamespace(left=0, top=7, width=1800, height=1174)
        monkeypatch.setattr(
            ocr_module,
            "read_lines",
            lambda region, scale=1.0: [OcrLine("22", 0.999, 697, 368)],
        )
        assert driver._read_quantity_cell(757, 362) is None


class TestNoPrintCheckout:
    def test_second_enter_still_sent_but_print_dialog_wait_skipped(self, monkeypatch):
        """POS 关闭自动打印时：仍需等 print_key_delay_seconds 后按第二次回车，
        只是不再轮询打印/另存为窗口。"""
        config = POSAutomationConfig(print_after_checkout=False, print_key_delay_seconds=2.0)
        driver = VisualPOSDriver(config=config)
        clock = FakeClock()
        monkeypatch.setattr(vd, "time", clock)
        monkeypatch.setattr(driver, "_activate_window", lambda: None)
        monkeypatch.setattr(driver, "_verify_before_checkout", lambda order: None)
        monkeypatch.setattr(driver, "_sleep", lambda: None)
        presses: list[str] = []
        monkeypatch.setattr(driver, "_press", lambda key: presses.append(key))
        monkeypatch.setattr(driver, "_dialog_present", lambda name: False)
        messages: list[str] = []
        driver.progress_callback = messages.append
        dismissed: list[object] = []
        monkeypatch.setattr(driver, "_dismiss_print_dialog", lambda order: dismissed.append(order))
        ready: list[bool] = []
        monkeypatch.setattr(
            driver,
            "_ensure_cashier_ready_after_checkout",
            lambda order, check_print_windows=True: ready.append(check_print_windows),
        )
        order = _make_order("150.00")
        result = driver.checkout(order)
        assert presses.count("enter") == 2, "第二次回车不能省"
        assert dismissed == [], "关闭自动打印时不应轮询打印窗口"
        assert ready == [False], "等待收银页就绪时也应跳过打印窗口检查"
        assert result is False
        assert clock.sleeps == [2.0, 2.0]
        text = "\n".join(messages)
        assert "F5 预提交订单" in text, "F5 预提交订单的日志应推到 GUI 运行日志"
        assert "首次回车：确认支付" in text
        assert "第二次回车：最终结单" in text

    def test_ready_wait_can_skip_print_window_polling(self, monkeypatch):
        driver = VisualPOSDriver(config=POSAutomationConfig())
        clock = FakeClock()
        monkeypatch.setattr(vd, "time", clock)
        seq = iter([False, True])
        monkeypatch.setattr(driver, "_is_cashier_page_clean", lambda: next(seq))

        def fail_windows():
            raise AssertionError("check_print_windows=False 时不应轮询打印窗口")

        monkeypatch.setattr(driver, "_print_dialog_windows", fail_windows)
        assert driver._wait_for_cashier_ready(2.0, check_print_windows=False) is True
