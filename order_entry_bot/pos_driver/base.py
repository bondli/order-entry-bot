from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from order_entry_bot.models import Order, OrderItem


class POSDriverError(RuntimeError):
    """当 POS 自动化步骤失败时抛出。"""


class ItemLookupError(POSDriverError):
    """条码在 POS 中查询不到（商品不存在/回车后未加入待售列表）。

    与一般 POSDriverError 区分：调用方应将该订单标记为跳过并继续处理后续订单，
    而不是中止整批。抛出前通常已记录的购物车状态可能需要清理（见 reset_order）。
    """


@dataclass(frozen=True)
class POSNodeSnapshot:
    name: str
    found: bool
    x: int | None = None
    y: int | None = None
    confidence: float | None = None
    message: str = ""

    def format_for_log(self) -> str:
        if not self.found:
            return f"{self.name}=未识别({self.message})"
        confidence = "" if self.confidence is None else f", confidence={self.confidence:.3f}"
        coords = "" if self.x is None or self.y is None else f", x={self.x}, y={self.y}"
        return f"{self.name}=已识别{coords}{confidence}"


class POSDriver(ABC):
    @abstractmethod
    def connect(self) -> None:
        """连接到 POS 应用程序。"""

    @abstractmethod
    def prepare_cashier(self) -> None:
        """确保 POS 已打开且当前停留在收银/录单页面。"""

    def inspect_cashier_nodes(self) -> list[POSNodeSnapshot]:
        """返回重要的 UI 节点识别结果，用于日志和诊断。"""

        return []

    @abstractmethod
    def select_order_date(self, order: Order) -> None:
        """选择订单的单据日期。"""

    @abstractmethod
    def enter_item(self, item: OrderItem) -> None:
        """录入一个条码并在需要时更新数量。"""

    def verify_items(self, order: Order) -> None:
        """校验 POS 商品列表是否与订单匹配（条码和数量）。

        可选钩子：不支持 OCR 的驱动保持默认的空操作。
        """

        return None

    @abstractmethod
    def select_all_items(self) -> None:
        """全选已录入的商品行。"""

    @abstractmethod
    def reset_order(self) -> None:
        """清空当前单据已录入的商品行（用于跳过订单后清理残留）。

        实现要求：若当前单据本就没有商品，应静默返回而不是报错。
        失败时抛出 POSDriverError，调用方应将本次批次视为致命错误。
        """

    @abstractmethod
    def change_order_total(self, order: Order) -> None:
        """打开总额折扣弹窗并设置订单总额。"""

    @abstractmethod
    def checkout(self, order: Order) -> bool:
        """完成收银。返回 True 表示触发了收据打印。"""

    def close(self) -> None:
        """在需要时释放资源。"""
