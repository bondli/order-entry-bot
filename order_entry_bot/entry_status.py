"""录单状态记录与断点续传支持。

背景（优化项 1）：批量录单中途失败后，操作员需要手工删除订单文件里"已经录成功"的行，
再把剩下的重新选给程序继续，非常繁琐。这里提供两条互补的状态通道：

1. ``outputs/entry_status.json`` —— 程序写入的权威状态记录（订单号 -> 状态）。
   它是权威源的原因：订单 Excel 很可能被操作员一直开着，直接写 xlsx 会
   ``PermissionError``；JSON 旁路文件则随时可写、且不受 Excel 占用影响。
2. 订单 Excel 的「录单状态」列 —— 人工可读的镜像，批次结束后尽力回写。

重新上传订单文件时，只要任一通道标记为"成功"，该订单就会被跳过。
**失败单永远不会自动重试**：POS 里很可能已经录了一半，自动重跑会重复开单，
必须人工核对后处理。
"""
from __future__ import annotations

import json
from pathlib import Path

from .models import Order, OrderResult, OrderStatus

# 写入状态文件 / Excel 状态列的文案（面向操作员，用中文短标签）
STATUS_SUCCESS = "成功"
STATUS_FAILED = "失败"
STATUS_NOT_FOUND = "条码查不到"
STATUS_SKIPPED = "跳过"
STATUS_PENDING = "未录"

STATUS_FILE_NAME = "entry_status.json"

# 「录单状态」列在订单 Excel 中的候选表头（兼容多种历史写法）
STATUS_COLUMN_HEADERS = ("录单状态", "录单结果", "状态")

# 判定为"已成功"的文本（含历史/英文写法），命中即跳过该订单
_SUCCESS_TEXTS = frozenset({"成功", "已完成", "完成", "success", "ok", "done", "true", "1"})


def status_label_for(result: OrderResult) -> str:
    """把一次录单结果映射为面向操作员的状态文案。"""

    mapping = {
        OrderStatus.SUCCESS: STATUS_SUCCESS,
        OrderStatus.FAILED: STATUS_FAILED,
        OrderStatus.ITEM_NOT_FOUND: STATUS_NOT_FOUND,
        OrderStatus.SKIPPED: STATUS_SKIPPED,
    }
    return mapping.get(result.status, STATUS_PENDING)


def is_success(status_text: str | None) -> bool:
    """判断状态文本是否表示"该订单已成功录入"。"""

    if not status_text:
        return False
    return status_text.strip().lower() in _SUCCESS_TEXTS


def status_path(output_dir: str | Path) -> Path:
    """返回状态旁路文件的路径（位于输出目录下）。"""

    return Path(output_dir) / STATUS_FILE_NAME


def load_status_map(path: str | Path) -> dict[str, str]:
    """读取状态旁路文件；文件缺失或损坏时返回空字典（不阻塞录单）。"""

    target = Path(path)
    if not target.exists():
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    return {str(key): str(value) for key, value in raw.items()}


def save_status_map(path: str | Path, status_map: dict[str, str]) -> None:
    """把状态映射整体写回旁路文件（先写临时文件再替换，避免写一半损坏）。"""

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(status_map, ensure_ascii=False, indent=2, sort_keys=True)
    temp = target.with_suffix(target.suffix + ".tmp")
    temp.write_text(payload, encoding="utf-8")
    temp.replace(target)


def record_status(path: str | Path, order_no: str, status_text: str) -> None:
    """追加/更新一条订单状态记录。写失败只记录在调用方日志里，不打断录单。"""

    status_map = load_status_map(path)
    status_map[order_no] = status_text
    save_status_map(path, status_map)


def filter_pending_orders(orders: list[Order], status_map: dict[str, str]) -> tuple[list[Order], dict[str, str]]:
    """剔除"已成功"的订单，返回 ``(待录入订单, 被判为已完成的订单号->来源)``。

    状态来源优先级（任一命中即视为已完成）：
      1) ``entry_status.json``（程序写的权威记录）；
      2) 订单 Excel 的「录单状态」列（人工可读的镜像）。

    只有成功状态会被跳过。失败 / 条码查不到 / 跳过 的订单仍会重新进入队列，
    但 POS 侧需要人工先确认没有残留单据（见 workflow.reset_order）。
    """

    pending: list[Order] = []
    completed: dict[str, str] = {}
    for order in orders:
        if is_success(order.entry_status):
            completed[order.order_no] = "Excel「录单状态」列"
            continue
        if is_success(status_map.get(order.order_no)):
            completed[order.order_no] = STATUS_FILE_NAME
            continue
        pending.append(order)
    return pending, completed
