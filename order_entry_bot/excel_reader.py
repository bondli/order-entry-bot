from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from .entry_status import STATUS_COLUMN_HEADERS, is_success
from .models import ImportSummary, Order, OrderItem


# 严格校验列名，让格式不正确的导出文件尽早失败。
REQUIRED_HEADERS = ("订单号", "订单实收", "商品总数", "支付方式", "条码", "数量", "尺码/颜色", "商品实收")

# 订单 Excel 里表示"此处无值"的占位符。
# 这是一个真实且高频的现象：0 元订单的"商品实收"列常被填成 "---"。
# 若把这些占位符当作非法数字抛异常，一行脏数据会让【整张表】解析失败，
# 表现就是 app 直接弹"读取失败"、一条订单都进不去。
# 因此这里统一把它们视同空值（None / ""）。
_EMPTY_PLACEHOLDERS = frozenset(
    {
        "",
        "-",
        "--",
        "---",
        "----",
        "—",  # 全角破折号 U+2014
        "——",
        "———",
        "–",  # 短破折号 U+2013
        "－",  # 全角连字符 U+FF0D
        "/",
        "//",
        "\\",
        "n/a",
        "na",
        "null",
        "none",
        "nan",
        "无",
        "空",
        "暂无",
        "不适用",
        "无数据",
        # Excel 公式错误值：导出时可能以文本形式落盘
        "#n/a",
        "#value!",
        "#div/0!",
        "#ref!",
        "#name?",
        "#null!",
        "#num!",
    }
)


class OrderExcelError(ValueError):
    """当订单工作簿无法安全解析时抛出。"""


def is_blank_cell(value: Any) -> bool:
    """判断单元格是否应视为"空值"。

    除 ``None`` 和空字符串外，还容忍 Excel 中常见的占位符（``---``、``—``、``/``、
    ``N/A``、``无`` 以及 Excel 公式错误值等）。这些占位符的语义是"该项没有值"，
    不是"数据非法"，所以必须按空值处理而不是抛出解析异常。
    """

    if value is None:
        return True
    if isinstance(value, str):
        return value.strip().lower() in _EMPTY_PLACEHOLDERS
    return False


def load_orders(path: str | Path, sheet_name: str | None = None) -> tuple[list[Order], ImportSummary]:
    """读取伯俊订单工作簿，将商品行分组为订单。"""

    workbook_path = Path(path).expanduser().resolve()
    if not workbook_path.exists():
        raise OrderExcelError(f"Excel 文件不存在: {workbook_path}")

    wb = load_workbook(workbook_path, data_only=True)
    ws = wb[sheet_name] if sheet_name else wb[wb.sheetnames[0]]

    headers = [str(cell.value).strip() if cell.value is not None else "" for cell in ws[1]]
    missing = [header for header in REQUIRED_HEADERS if header not in headers]
    if missing:
        raise OrderExcelError(f"Excel 缺少必要字段: {', '.join(missing)}")

    col = {header: headers.index(header) for header in REQUIRED_HEADERS}
    # 可选列「录单状态」：存在则读取，用于重新上传时跳过已成功的订单（断点续传）。
    # 老文件没有这一列，此时行为与以前完全一致（全量录入）。
    status_col = next((headers.index(name) for name in STATUS_COLUMN_HEADERS if name in headers), None)
    status_header = headers[status_col] if status_col is not None else ""
    orders: list[Order] = []
    warnings: list[str] = []

    current_order_no: str | None = None
    current_total: Decimal | None = None
    current_expected_count: int | None = None
    current_payment = ""
    current_first_row = 0
    current_items: list[OrderItem] = []
    current_entry_status = ""
    seen_order_nos: dict[str, int] = {}

    def flush_current() -> None:
        """封装当前已累积的订单（在新订单开始时调用）。"""

        nonlocal current_order_no, current_total, current_expected_count, current_payment, current_first_row, current_items, current_entry_status
        if current_order_no is None:
            return
        if not current_items:
            raise OrderExcelError(f"订单 {current_order_no} 没有商品行")
        order_date = parse_order_date(current_order_no, current_first_row)
        if current_expected_count is not None and current_expected_count != len(current_items):
            warnings.append(
                f"订单 {current_order_no} 的商品总数为 {current_expected_count}，实际商品行数为 {len(current_items)}"
            )
        orders.append(
            Order(
                order_no=current_order_no,
                order_date=order_date,
                total_received=current_total if current_total is not None else Decimal("0"),
                expected_item_count=current_expected_count,
                payment_method=current_payment,
                items=tuple(current_items),
                source_first_row=current_first_row,
                entry_status=current_entry_status,
            )
        )
        seen_order_nos[current_order_no] = current_first_row

    for excel_row_number, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
        if _is_empty_row(row):
            continue

        raw_order_no = _cell(row, col["订单号"])
        # 只含空白字符的订单号属于明显的格式错误，必须报错——
        # 它与 "---" 这类"显式占位符"不同，静默按续行继承会掩盖真实的数据问题。
        if isinstance(raw_order_no, str) and raw_order_no.strip() == "" and raw_order_no != "":
            raise OrderExcelError(f"第 {excel_row_number} 行订单号只包含空白字符")
        if not is_blank_cell(raw_order_no):
            # 非空订单号表示开始一个新订单。后续空的订单号单元格继承此值，
            # 直到遇到下一个非空订单号。（占位符如 "---" 同样按空值继承处理）
            new_order_no = normalize_order_no(raw_order_no)
            if not new_order_no:
                raise OrderExcelError(f"第 {excel_row_number} 行订单号只包含空白字符")
            if new_order_no != current_order_no:
                # 当前订单号的连续重复视为续行（部分导出文件每行都填充了订单号）。
                # 但如果重复出现一个之前已关闭的订单号，则会在 POS 中重复录入，因此拒绝。
                if new_order_no in seen_order_nos:
                    first_seen = seen_order_nos[new_order_no]
                    raise OrderExcelError(
                        f"订单号 {new_order_no} 重复出现（首次在第 {first_seen} 行，重复在第 {excel_row_number} 行），"
                        "同一订单重复录入会造成POS重复开单，请检查Excel"
                    )
                flush_current()
                current_order_no = new_order_no
                current_total = parse_decimal(_cell(row, col["订单实收"]), "订单实收", excel_row_number)
                current_expected_count = parse_optional_int(_cell(row, col["商品总数"]), "商品总数", excel_row_number)
                current_payment = str(_cell(row, col["支付方式"]) or "").strip()
                current_first_row = excel_row_number
                current_items = []
                # 录单状态挂在订单首行；续行留空即视为继承首行状态。
                current_entry_status = (
                    str(_cell(row, status_col) or "").strip() if status_col is not None else ""
                )
        elif current_order_no is None:
            raise OrderExcelError(f"第 {excel_row_number} 行缺少订单号，且前面没有可继承的订单")

        barcode = normalize_barcode(_cell(row, col["条码"]), excel_row_number)
        quantity = parse_quantity(_cell(row, col["数量"]), excel_row_number)
        item_received = parse_optional_decimal(_cell(row, col["商品实收"]), "商品实收", excel_row_number)
        size_color = str(_cell(row, col["尺码/颜色"]) or "").strip()
        current_items.append(
            OrderItem(
                barcode=barcode,
                quantity=quantity,
                row_number=excel_row_number,
                size_color=size_color,
                item_received=item_received,
            )
        )

    flush_current()

    # 断点续传：把「录单状态」列标为已成功的订单从本次待录队列里剔除。
    # 这样重跑时不需要人工删除已成功的行，直接把同一个文件重新选进来即可。
    completed_count = 0
    if status_col is not None:
        completed_orders = [order for order in orders if is_success(order.entry_status)]
        completed_count = len(completed_orders)
        if completed_count:
            orders = [order for order in orders if not is_success(order.entry_status)]
            warnings.append(
                f"「{status_header}」列已标记 {completed_count} 条订单为成功，本次自动跳过这些订单"
            )
            if not orders:
                raise OrderExcelError(
                    f"Excel 中的 {completed_count} 条订单都已被「{status_header}」列标记为成功，没有需要录入的订单"
                )

    if not orders:
        raise OrderExcelError("Excel 中没有可录入的订单")

    summary = ImportSummary(
        path=workbook_path,
        order_count=len(orders),
        item_count=sum(order.item_count for order in orders),
        warnings=tuple(warnings),
        completed_order_count=completed_count,
    )
    return orders, summary


def write_status_column(
    path: str | Path,
    status_by_order_no: dict[str, str],
    sheet_name: str | None = None,
) -> int:
    """把录单状态回写到订单 Excel 的「录单状态」列（人工可读的镜像）。

    返回实际写入的订单数。列不存在时自动在表尾新增。
    状态只写在每个订单的**首行**（与 load_orders 的读取规则严格对应）。

    若文件正被 Excel 打开，openpyxl 保存时会抛 ``PermissionError``——由调用方决定
    如何提示用户（权威状态始终保存在 entry_status.json 中，回写失败不影响续传）。
    """

    if not status_by_order_no:
        return 0
    workbook_path = Path(path).expanduser().resolve()
    wb = load_workbook(workbook_path)
    ws = wb[sheet_name] if sheet_name else wb[wb.sheetnames[0]]

    headers = [str(cell.value).strip() if cell.value is not None else "" for cell in ws[1]]
    order_col = headers.index("订单号") + 1 if "订单号" in headers else 1
    status_index = next((i for i, name in enumerate(headers) if name in STATUS_COLUMN_HEADERS), None)
    if status_index is None:
        # 追加一列，表头用第一个候选名
        status_index = len(headers)
        ws.cell(row=1, column=status_index + 1, value=STATUS_COLUMN_HEADERS[0])

    written = 0
    previous_order_no: str | None = None
    for row_number in range(2, ws.max_row + 1):
        raw = ws.cell(row=row_number, column=order_col).value
        if is_blank_cell(raw):
            continue
        current = normalize_order_no(raw)
        if current == previous_order_no:
            # 续行：状态只落在订单首行，这里直接跳过
            continue
        previous_order_no = current
        status = status_by_order_no.get(current)
        if status is None:
            continue
        ws.cell(row=row_number, column=status_index + 1, value=status)
        written += 1

    if written:
        wb.save(workbook_path)
    return written


def parse_order_date(order_no: str, row_number: int) -> date:
    """订单日期由订单号的前八位数字编码。"""

    value = order_no[:8]
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError as exc:
        raise OrderExcelError(f"第 {row_number} 行订单号前 8 位不是有效日期: {order_no}") from exc


def normalize_order_no(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def normalize_barcode(value: Any, row_number: int) -> str:
    # 占位符（如 "---"）按缺条码处理：这类行无法录入，必须明确报错而不是
    # 把 "---" 当成条码去 POS 里查。
    if is_blank_cell(value):
        raise OrderExcelError(f"第 {row_number} 行缺少条码")
    # Excel 经常把长数字条码存储为数值类型。将整数值浮点数转回纯数字，避免末尾的 ".0"。
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def parse_quantity(value: Any, row_number: int) -> int:
    quantity = parse_optional_int(value, "数量", row_number)
    if quantity is None:
        raise OrderExcelError(f"第 {row_number} 行缺少数量")
    if quantity < 1:
        raise OrderExcelError(f"第 {row_number} 行数量必须大于等于 1")
    return quantity


def parse_optional_int(value: Any, field_name: str, row_number: int) -> int | None:
    if is_blank_cell(value):
        return None
    try:
        decimal_value = Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise OrderExcelError(f"第 {row_number} 行 {field_name} 不是有效数字: {value}") from exc
    if decimal_value != decimal_value.to_integral_value():
        raise OrderExcelError(f"第 {row_number} 行 {field_name} 必须是整数: {value}")
    return int(decimal_value)


def parse_decimal(value: Any, field_name: str, row_number: int) -> Decimal:
    parsed = parse_optional_decimal(value, field_name, row_number)
    if parsed is None:
        # 必填金额遇到占位符（"---" 等）时，不能静默当成 0——那会往 POS 里
        # 录入一笔金额错误的订单。明确报错并给出可执行的修复建议。
        if isinstance(value, str) and value.strip():
            raise OrderExcelError(
                f"第 {row_number} 行 {field_name} 填的是占位符 {value!r}，无法确定金额。"
                f"请把「{field_name}」改成具体数字（0 元请填 0）后重新上传"
            )
        raise OrderExcelError(f"第 {row_number} 行缺少 {field_name}")
    return parsed


def parse_optional_decimal(value: Any, field_name: str, row_number: int) -> Decimal | None:
    if is_blank_cell(value):
        # 占位符（"---"、"N/A"、"无" 等）与空单元格同样按"无值"处理。
        return None
    try:
        # 金额在进入 POS 驱动前统一归一化到两位小数。
        return Decimal(str(value).strip()).quantize(Decimal("0.01"))
    except (InvalidOperation, AttributeError) as exc:
        raise OrderExcelError(f"第 {row_number} 行 {field_name} 不是有效金额: {value}") from exc


def _cell(row: tuple[Any, ...], index: int) -> Any:
    return row[index] if index < len(row) else None


def _is_empty_row(row: tuple[Any, ...]) -> bool:
    return all(value in (None, "") for value in row)
