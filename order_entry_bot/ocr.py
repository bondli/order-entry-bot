"""用于读取 POS UI 文字的 OCR 辅助模块（RapidOCR / ONNX Runtime）。

主要用于单据日期下拉流程：下拉框的值每天都在变化，因此模板匹配无法验证它们——
必须读取实际文本。引擎首次使用时延迟加载并进程级缓存。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

_engine = None


class OcrUnavailableError(RuntimeError):
    """当 OCR 引擎无法导入或初始化时抛出。"""


@dataclass(frozen=True)
class OcrLine:
    """一条识别出的文本行，其中心点使用全局屏幕坐标。"""

    text: str
    confidence: float
    center_x: int
    center_y: int


def _get_engine():
    global _engine
    if _engine is None:
        try:
            from rapidocr_onnxruntime import RapidOCR
        except Exception as exc:  # pragma: no cover - depends on environment
            raise OcrUnavailableError(
                "未安装 rapidocr-onnxruntime，无法使用OCR识别日期。"
                "请执行 pip install rapidocr-onnxruntime，或将 date_select_strategy 配置为 index"
            ) from exc
        try:
            _engine = RapidOCR()
        except Exception as exc:  # pragma: no cover - depends on environment
            raise OcrUnavailableError(f"OCR引擎初始化失败: {exc}") from exc
    return _engine


def recognize_image(image, origin: tuple[int, int] = (0, 0), scale: float = 1.0) -> list[OcrLine]:
    """对 PIL/numpy 图像执行 OCR 并返回识别出的文本行。

    ``origin`` 是图像在全局屏幕坐标中的偏移量；返回的中心点会转换为全局坐标，
    以便直接点击。``scale`` > 1 会在识别前对图像进行放大，大幅提升对数量单元格等
    小字体的检测效果。
    """

    import numpy as np

    engine = _get_engine()
    array = np.array(image)
    if scale != 1.0:
        import cv2

        array = cv2.resize(array, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
    result, _ = engine(array)
    lines: list[OcrLine] = []
    for item in result or []:
        box, text, confidence = item
        xs = [point[0] / scale for point in box]
        ys = [point[1] / scale for point in box]
        center_x = origin[0] + int((min(xs) + max(xs)) / 2)
        center_y = origin[1] + int((min(ys) + max(ys)) / 2)
        lines.append(OcrLine(text=str(text), confidence=float(confidence), center_x=center_x, center_y=center_y))
    return lines


def read_lines(region: tuple[int, int, int, int], scale: float = 1.0) -> list[OcrLine]:
    """对全局屏幕区域执行 OCR 并返回识别出的文本行。

    ``region`` 使用全局虚拟屏幕坐标 ``(left, top, width, height)``；
    返回的中心点会转回全局坐标，以便直接点击。
    """

    from .vision import screenshot_image

    image = screenshot_image(region=region)
    return recognize_image(image, origin=(region[0], region[1]), scale=scale)


# OCR 在日期类文本中的常见混淆字符。这些拉丁字母从不出现在中文 UI 标签中，
# 因此全局替换对日期解析是安全的。
_CONFUSION_TABLE = str.maketrans(
    {
        "O": "0",
        "o": "0",
        "Q": "0",
        "l": "1",
        "I": "1",
        "|": "1",
        "Z": "2",
        "z": "2",
        "S": "5",
        "s": "5",
        "G": "6",
        "B": "8",
        "g": "9",
    }
)

_DATE_PATTERNS = (
    re.compile(r"(20\d{2})\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})"),
    re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日"),
    re.compile(r"(?<!\d)(20\d{2})(\d{2})(\d{2})(?!\d)"),
)


def parse_dates(text: str) -> list[date]:
    """从 OCR 识别出的文本行中提取所有有效日期。

    支持 ``2026-08-25``、``2026/8/5``、``2026.08.25``、``20260825`` 和
    ``2026年8月25日`` 等格式，容忍常见的 OCR 数字/字母混淆。
    """

    normalized = text.translate(_CONFUSION_TABLE)
    found: list[date] = []
    for pattern in _DATE_PATTERNS:
        for match in pattern.finditer(normalized):
            try:
                candidate = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                continue
            if candidate not in found:
                found.append(candidate)
    return found


def choose_dropdown_candidate(
    candidates: list[tuple[date, int, int]],
    target: date,
) -> tuple[tuple[date, int, int], bool]:
    """选择要点击的下拉框项。

    ``candidates`` 是从打开的下拉框中读取的 ``(date, center_x, center_y)`` 元组列表。
    业务规则：目标日期在列表中时点击目标日期，否则点击最早可选日期（参见 README 操作流程）。
    返回 ``(chosen, clamped)``。
    """

    if not candidates:
        raise ValueError("下拉候选为空，无法选择")
    for candidate in candidates:
        if candidate[0] == target:
            return candidate, False
    oldest = min(candidates, key=lambda item: item[0])
    return oldest, True


_MONEY_DECIMAL_PATTERN = re.compile(r"(?<![\d.])(\d{1,9}(?:,\d{3})*\.\d{1,2})(?![\d.])")
_MONEY_INTEGER_PATTERN = re.compile(r"(?<![\d.])(\d{1,9})(?![\d.])")
_BARCODE_RUN_PATTERN = re.compile(r"\d{8,}")
_TOTAL_QUANTITY_PATTERN = re.compile(r"总数量\s*[:：]?\s*(\d{1,4})")
_QUANTITY_PATTERN = re.compile(r"\d{1,4}")


def normalize_ocr_text(text: str) -> str:
    """对原始识别文本应用 OCR 混淆替换表。"""

    return text.translate(_CONFUSION_TABLE)


def group_lines_by_row(lines: list[OcrLine], tolerance: int) -> list[list[OcrLine]]:
    """按垂直中心点将 OCR 识别行分组为表格行。

    文本行按 ``center_y`` 排序后聚类：当与前一行的垂直间距超过 ``tolerance`` 时，
    开始一个新行。每个返回的行按从左到右排序。
    """

    rows: list[list[OcrLine]] = []
    for line in sorted(lines, key=lambda item: item.center_y):
        if rows and abs(line.center_y - rows[-1][-1].center_y) <= tolerance:
            rows[-1].append(line)
        else:
            rows.append([line])
    for row in rows:
        row.sort(key=lambda item: item.center_x)
    return rows


def find_barcode_runs(text: str) -> list[str]:
    """查找类似条码的长数字串（>= 8 位数字）。

    刻意使用 *原始* OCR 文本，不经过混淆替换表：像 ``DB1250444`` 这样的商品代码
    如果经过替换会被错误转为假的 8 位数字串（``B`` -> ``8``），产生虚假的"未知条码"
    告警。条码列读取时是纯数字，因此原始匹配就足够了。
    """

    return _BARCODE_RUN_PATTERN.findall(text)


def parse_quantity_text(text: str) -> int | None:
    """解析数量单元格的值，如 ``1`` 或 ``12``。"""

    match = _QUANTITY_PATTERN.search(normalize_ocr_text(text))
    return int(match.group(0)) if match else None


def parse_total_quantity(text: str) -> int | None:
    """解析 POS 总数量标签，如 ``总数量:2`` -> ``2``。"""

    match = _TOTAL_QUANTITY_PATTERN.search(normalize_ocr_text(text))
    return int(match.group(1)) if match else None


def parse_money(text: str) -> list[Decimal]:
    """从 OCR 识别出的文本行中提取金额。

    支持 ``243.00``、``¥243.00``、``￥243.00元``、千位分隔符如 ``1,234.56``
    以及纯整数。优先返回小数格式的数字；仅当没有小数金额时才会返回纯整数，
    这样 ``2026-08-25`` 类似的日期文本就不会污染金额校验。
    """

    normalized = (
        text.translate(_CONFUSION_TABLE)
        .replace("，", ",")
        .replace("￥", "")
        .replace("¥", "")
        .replace("元", "")
    )
    found: list[Decimal] = []

    def collect(pattern: re.Pattern[str]) -> list[Decimal]:
        amounts: list[Decimal] = []
        for match in pattern.finditer(normalized):
            try:
                amount = Decimal(match.group(1).replace(",", ""))
            except InvalidOperation:
                continue
            if amount not in amounts:
                amounts.append(amount)
        return amounts

    found = collect(_MONEY_DECIMAL_PATTERN)
    if not found:
        found = collect(_MONEY_INTEGER_PATTERN)
    return found
