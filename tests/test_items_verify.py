"""商品表格 OCR 辅助函数的单元测试，以及基于真实 POS 录屏 (docs/1订单2商品.mp4)
的 ``verify_items`` 端到端测试。"""
from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from order_entry_bot.ocr import (
    OcrLine,
    find_barcode_runs,
    group_lines_by_row,
    parse_quantity_text,
    parse_total_quantity,
)


def line(text: str, x: int, y: int, conf: float = 0.99) -> OcrLine:
    return OcrLine(text=text, confidence=conf, center_x=x, center_y=y)


class TestGroupLinesByRow:
    def test_groups_by_vertical_position(self):
        lines = [
            line("b2", 300, 576),
            line("a1", 100, 474),
            line("a2", 300, 478),
            line("b1", 100, 570),
        ]
        rows = group_lines_by_row(lines, tolerance=30)
        assert [[cell.text for cell in row] for row in rows] == [["a1", "a2"], ["b1", "b2"]]

    def test_gap_starts_new_row(self):
        lines = [line("a", 100, 100), line("b", 100, 200)]
        rows = group_lines_by_row(lines, tolerance=30)
        assert len(rows) == 2


class TestParseQuantityText:
    def test_plain_digits(self):
        assert parse_quantity_text("1") == 1
        assert parse_quantity_text("12") == 12

    def test_confusion_translation(self):
        assert parse_quantity_text("l2") == 12

    def test_no_digits(self):
        assert parse_quantity_text("abc") is None


class TestParseTotalQuantity:
    def test_label_formats(self):
        assert parse_total_quantity("总数量:2") == 2
        assert parse_total_quantity("总数量： 12") == 12

    def test_other_labels_ignored(self):
        assert parse_total_quantity("原金额:236.00") is None
        assert parse_total_quantity("236.00") is None


class TestFindBarcodeRuns:
    def test_barcode(self):
        assert find_barcode_runs("6932335791046") == ["6932335791046"]

    def test_short_runs_ignored(self):
        assert find_barcode_runs("DB1250444") == []
        assert find_barcode_runs("100/52") == []

    def test_letter_prefix_not_corrupted(self):
        # 混淆替换表绝对不能在此应用：B->8 会错误地将 DB1250444 等
        # 字母数字商品代码转换为假的条码。
        assert find_barcode_runs("DB1250444") == []
        assert find_barcode_runs("T恤DB1248340") == []


# ---------------------------------------------------------------------------
# 端到端测试：用真实 POS 录屏运行 driver.verify_items
# ---------------------------------------------------------------------------

rapidocr = pytest.importorskip("rapidocr_onnxruntime", reason="需要 rapidocr-onnxruntime")
cv2 = pytest.importorskip("cv2", reason="需要 opencv")

from order_entry_bot import ocr as ocr_module  # noqa: E402
from order_entry_bot.config import POSAutomationConfig  # noqa: E402
from order_entry_bot.models import Order, OrderItem  # noqa: E402
from order_entry_bot.pos_driver.base import POSDriverError  # noqa: E402
from order_entry_bot.pos_driver.visual_driver import VisualPOSDriver  # noqa: E402

VIDEO = Path(__file__).resolve().parents[1] / "docs" / "1订单2商品.mp4"
# 12 秒处帧：完整商品表格可见，无弹窗，两个商品各一个数量。
FRAME_SECOND = 12.0
# 视频条码：第1行 6932335791046 数量1，第2行 6942241593122 数量1。
BARCODE_1 = "6932335791046"
BARCODE_2 = "6942241593122"


@pytest.fixture(scope="module")
def pos_frame():
    cap = cv2.VideoCapture(str(VIDEO))
    if not cap.isOpened():
        pytest.skip("无法打开参考视频")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25
    cap.set(cv2.CAP_PROP_POS_FRAMES, int(FRAME_SECOND * fps))
    ok, frame = cap.read()
    cap.release()
    if not ok or frame is None:
        pytest.skip("无法读取参考视频帧")
    return frame


@pytest.fixture()
def driver(pos_frame, monkeypatch):
    driver = VisualPOSDriver(config=POSAutomationConfig())
    height, width = pos_frame.shape[:2]
    driver.window = SimpleNamespace(left=0, top=0, width=width, height=height)

    def fake_read_lines(region, scale: float = 1.0):
        left, top, w, h = region
        crop = pos_frame[top : top + h, left : left + w]
        return ocr_module.recognize_image(crop, origin=(left, top), scale=scale)

    monkeypatch.setattr(ocr_module, "read_lines", fake_read_lines)
    return driver


def make_order(items: list[tuple[str, int]]) -> Order:
    return Order(
        order_no="20260712001",
        order_date=date(2026, 7, 12),
        total_received=Decimal("236.00"),
        expected_item_count=len(items),
        payment_method="card",
        items=tuple(OrderItem(barcode=b, quantity=q, row_number=i + 2) for i, (b, q) in enumerate(items)),
        source_first_row=2,
    )


class TestVerifyItemsEndToEnd:
    def test_matching_items_pass(self, driver):
        driver.verify_items(make_order([(BARCODE_1, 1), (BARCODE_2, 1)]))

    def test_wrong_quantity_aborts(self, driver):
        with pytest.raises(POSDriverError, match="数量校验失败|总数量校验失败"):
            driver.verify_items(make_order([(BARCODE_1, 2), (BARCODE_2, 1)]))

    def test_missing_barcode_aborts(self, driver):
        with pytest.raises(POSDriverError, match="未在POS商品列表中识别到"):
            driver.verify_items(make_order([(BARCODE_1, 1), ("6900000000000", 1)]))

    def test_extra_order_barcode_aborts(self, driver):
        # 订单只期望一个商品但 POS 表格有两行。
        with pytest.raises(POSDriverError, match="未在POS商品列表中识别到|订单外的条码"):
            driver.verify_items(make_order([("6900000000001", 1)]))


class TestItemTableDataLines:
    def test_header_pos_order_number_is_not_a_product_barcode(self):
        """实机 bug（2026-12-21）：18% 起的 items OCR 区域会扫到
        「挂单数：0 POS单号：A626122114qh197620001」这一行，POS 单号会被
        find_barcode_runs 当成两个条码（62612211、197620001）报成订单外条码。
        过滤后只有表头（数量…）以下的真实商品行参与校验。
        """
        lines = [
            line("挂单数：0P0S单号：A626122114qh197620001", 198, 223),
            line("营业员：lly", 440, 224),
            line("数量", 808, 292),
            line("6923782057748", 490, 362),
            line("6941496151071", 490, 438),
        ]
        driver = VisualPOSDriver(config=POSAutomationConfig())
        kept = driver._item_table_data_lines(lines)
        assert [item.text for item in kept] == ["6923782057748", "6941496151071"]
        assert [run for item in kept for run in find_barcode_runs(item.text)] == [
            "6923782057748",
            "6941496151071",
        ]
