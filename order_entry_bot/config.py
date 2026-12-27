from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from datetime import date
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class RelativePoint:
    """从参考 POS 窗口捕获并缩放到当前 POS 窗口的坐标。"""

    x: float
    y: float
    basis_width: int = 2880
    basis_height: int = 1800


@dataclass
class TemplateConfig:
    """单个 POS UI 节点的视觉模板匹配配置。"""

    path: str = ""
    threshold: float = 0.82
    region: tuple[int, int, int, int] | None = None
    # 可选：这个模板采集时的 DPI（96=100%、120=125%、144=150%、192=200%）。
    # 不填时：用户模板用模板目录 metadata.json 里记录的采集 DPI（旧模板自动
    # 校准），仓库自带模板用 POSAutomationConfig.template_reference_dpi。
    reference_dpi: float | None = None


@dataclass
class POSAutomationConfig:
    """基于 pyautogui/opencv 的 POS 自动化可调参数设置。"""

    window_title_keywords: list[str] = field(default_factory=lambda: ["伯俊智能POS", "伯俊智能BPOS", "伯俊", "BPOS"])
    window_title_regex: str = ".*伯俊.*BPOS.*|.*伯俊智能BPOS.*|.*伯俊智能POS.*|.*BPOS.*"
    startup_timeout_seconds: float = 30.0
    default_timeout_seconds: float = 10.0
    optional_node_timeout_seconds: float = 2.0
    dialog_detect_timeout_seconds: float = 1.5
    step_delay_seconds: float = 0.2
    # 第一次回车提交后，等这么久再按第二次回车（关闭自动打印时也必须按）。
    print_key_delay_seconds: float = 2.0
    item_lookup_wait_seconds: float = 3.0
    pre_checkout_verify: bool = True
    cancel_print_dialog: bool = True
    # POS 是否会在第二次回车后弹出小票打印/另存为对话框（不是指要不要第二次回车：
    # 关闭自动打印时第二次回车仍然是确认订单所必需的）。
    # False = POS 端已关闭自动打印：仍然等 print_key_delay_seconds 后按第二次
    # 回车，但跳过打印窗口轮询，直接等收银页就绪。
    print_after_checkout: bool = True
    quantity_update_strategy: str = "repeat_barcode"
    # 日期下拉的项数（今天 + 前 N-1 天）。伯俊 POS 实测通常只有 8 项。
    # 该值仅作为 OCR 读不到下拉内容时的兜底；能读到实测项数时以实测为准，
    # 否则项数与实际不符会让"最早可选日期"和下拉索引整体错位。
    date_dropdown_max_items: int = 8
    # 是否在打开下拉后，用 OCR 实测日期项数与日期范围（推荐开启）
    date_dropdown_item_count_autodetect: bool = True
    # 日期候选行的最低 OCR 置信度。
    # 刻意低于通用阈值 ocr_min_confidence：日期文本高度结构化（YYYY-MM-DD），
    # 只要能解析成合法日期就应采纳；用 0.5 的通用阈值会把下拉里"最上面/最下面"
    # 那两行整行丢掉，导致最早可选日期静默右移（例如 09-20 变成 09-22）。
    date_candidate_min_confidence: float = 0.3
    # 日期下拉选择策略："ocr" 读取下拉值并点击正确项；"index" 使用传统的 Home/Down 导航。
    date_select_strategy: str = "ocr"
    ocr_min_confidence: float = 0.5
    # 打开日期下拉框的可选 OCR 截取区域，相对于 POS 窗口：(left, top, width, height)。
    # None = 在日期标签匹配位置周围自动计算。
    date_dropdown_ocr_region: tuple[int, int, int, int] | None = None
    date_verify_with_ocr: bool = True
    # 收银页面就绪等待：批次开始和每单结束后的 prepare_cashier 会反复做
    # 「一次截图 + 多模板匹配」，直到所有必备节点都识别出来或用完超时。
    # 上一单选后界面还在切回收银页时，原来的单次短超时检查很容易误报
    # 「未停留在收银页面」，等待就绪后再继续。
    cashier_ready_timeout_seconds: float = 6.0
    cashier_ready_poll_seconds: float = 0.25
    # 收银提交并取消打印框后，等待 POS 回到空白收银页的超时。
    post_checkout_ready_timeout_seconds: float = 8.0
    # 第二次回车后等待 Windows 打印/「打印输出另存为」窗口出现的最长时间。
    # 原实现固定等 dialog_detect_timeout_seconds 就盲按 ESC：慢机器上对话框
    # 晚出现时 ESC 落空，残留对话框会挡住下一单的识别。现在改为轮询窗口标题
    # （以及旧版模板）直到看到对话框或被确认已回到收银页。
    print_dialog_wait_seconds: float = 5.0
    print_dialog_poll_seconds: float = 0.2
    print_dialog_title_keywords: list[str] = field(
        default_factory=lambda: [
            "将打印输出另存为",
            "打印输出另存为",
            "另存为",
            "Save Print Output As",
            "打印预览",
        ]
    )
    # 收银前金额校验：OCR 识别订单总额区域，与 Excel 中的期望订单总额进行比对。
    amount_verify_with_ocr: bool = True
    # 订单总额区域的可选 OCR 截取区域，相对于 POS 窗口：(left, top, width, height)。
    # None = 在 order_total_amount 模板匹配/兜底坐标周围自动计算。
    amount_ocr_region: tuple[int, int, int, int] | None = None
    # 商品列表校验：OCR 识别商品表格，校验每个条码是否已录入且数量与 Excel 订单一致。
    items_verify_with_ocr: bool = True
    # 商品表格的可选 OCR 截取区域，相对于 POS 窗口：(left, top, width, height)。
    # None = 自动（窗口上部约 18%..72%，全宽）。
    items_ocr_region: tuple[int, int, int, int] | None = None
    # 右下角总数量标签（总数量:N）的可选 OCR 截取区域，相对于 POS 窗口。
    total_quantity_ocr_region: tuple[int, int, int, int] | None = None
    use_clipboard: bool = True
    total_discount_hotkey: str = "f9"
    checkout_hotkey: str = "f5"
    use_total_discount_hotkey: bool = True
    use_checkout_hotkey: bool = True
    # 定位 order_total_amount 模板的超时。原实现用的是 default_timeout_seconds（10s），
    # 模板一旦匹配不上就要白等满 10 秒；该区域本来就有配置坐标兜底，不需要这么长。
    amount_template_timeout_seconds: float = 2.0
    # 改价点"确定"后等待收银区金额变成期望值的总超时。改成轮询金额区域：
    # 金额一刷新就立即返回，不再先整块 OCR 判断弹框是否关闭、再等模板超时。
    discount_verify_timeout_seconds: float = 3.0
    discount_verify_poll_seconds: float = 0.1
    # 改价弹框上 OCR 找不到"确定"按钮时，模板兜底最多等待的时间。
    # 之前用的是 default_timeout_seconds（10 秒）：如果回车已经提交、弹框早就
    # 关了，还会白等满 10 秒，这就是「改完总额之后校验太久」的最大来源。
    discount_confirm_timeout_seconds: float = 0.8
    # 弹框 OCR 区域（相对于 POS 窗口的 (left, top, width, height)）。
    # None = 使用实测的紧凑区域（窗口上部中央：折扣弹框 / 批量确认框都在这里）。
    # 原来默认扫描窗口中央 70%×76%，一次 OCR 约 1.5s；紧凑区域只要约 0.5s。
    dialog_ocr_region: tuple[int, int, int, int] | None = None
    # 日期标签模板的静态部分占比（从左往右取模板宽度的一部分做匹配）。
    # 有的模板（包括仓库自带模板）会把日期数字也截进去，日期一变整张模板就
    # 匹配不上；整模板失败时改用左侧「单据日期」这段静态文字再匹配一次。
    date_label_static_crop_fraction: float = 0.55
    # 收银前是否再次做金额 OCR 校验。改价流程（_verify_total_discount_applied）
    # 已经做过一次金额强校验，这里默认跳过，避免同一件事校验两遍。
    skip_checkout_amount_reverify: bool = True
    template_dir: str = "assets/templates"
    template_threshold: float = 0.82
    # ---- DPI 自适应模板缩放（换电脑/改 Windows 缩放比例后无需重截模板）----
    # 模板是按像素采集的：同一界面在不同 Windows DPI 下物理像素尺寸按比例变化。
    # 运行时按「当前窗口 DPI / 模板采集 DPI」等比缩放模板再匹配。
    template_scaling_enabled: bool = True
    # 仓库自带模板来自 2880×1800 参考视频（逻辑 1440×900 @200%）→ 采集 DPI 192
    template_reference_dpi: float = 192.0
    template_scale_min: float = 0.35
    template_scale_max: float = 2.5
    # 升级前采集的旧模板没有 metadata.json：首次使用时在收银页面上做一次
    # 多 DPI 试探，自动推算其采集 DPI 并写回 metadata.json（以后不再试探）。
    template_scale_discovery: bool = True
    strict_cashier_check: bool = True
    search_only_pos_window: bool = True
    cashier_required_nodes: list[str] = field(default_factory=lambda: ["date_label", "barcode_input", "total_discount", "checkout"])
    templates: dict[str, TemplateConfig] = field(
        default_factory=lambda: {
            "date_label": TemplateConfig("date_label.png", 0.80),
            "barcode_input": TemplateConfig("barcode_input.png", 0.78),
            "select_all": TemplateConfig("select_all.png", 0.78),
            "item_list_row": TemplateConfig("item_list_row.png", 0.78),
            "order_total_amount": TemplateConfig("order_total_amount.png", 0.78),
            "total_discount": TemplateConfig("total_discount.png", 0.80),
            "batch_discount_dialog": TemplateConfig("batch_discount_dialog.png", 0.78),
            "batch_discount_confirm": TemplateConfig("batch_discount_confirm.png", 0.78),
            "special_price_radio": TemplateConfig("special_price_radio.png", 0.78),
            "discount_value_input": TemplateConfig("discount_value_input.png", 0.78),
            "discount_confirm": TemplateConfig("discount_confirm.png", 0.80),
            "checkout": TemplateConfig("checkout.png", 0.80),
            "member_cancel": TemplateConfig("member_cancel.png", 0.80),
            "cashier_confirm": TemplateConfig("cashier_confirm.png", 0.78),
            "print_dialog": TemplateConfig("print_dialog.png", 0.78),
        }
    )
    points: dict[str, RelativePoint] = field(
        default_factory=lambda: {
            "date_input": RelativePoint(460, 132),
            "select_all": RelativePoint(38, 378),
            "barcode_input": RelativePoint(320, 1330),
            "quantity_cell": RelativePoint(2150, 430),
            "item_list_probe": RelativePoint(920, 430),
            "order_total_amount": RelativePoint(2510, 1520),
            "special_price_radio": RelativePoint(1028, 396),
            "discount_value_input": RelativePoint(1590, 398),
            "discount_confirm": RelativePoint(1648, 692),
            "member_cancel": RelativePoint(1930, 436),
            "total_discount": RelativePoint(1420, 1620),
        }
    )


@dataclass
class AppConfig:
    pos: POSAutomationConfig = field(default_factory=POSAutomationConfig)
    # 相对于程序运行的目录，exe 所在目录/outputs/
    output_dir: str = "outputs"
    screenshot_dir: str = "outputs/screenshots"
    auto_start_pos: bool = False
    pos_executable_path: str = ""
    # 窗口布局："right_of_pos"（默认）= 把本软件贴靠在 POS 右侧
    # （两者同一块显示器，POS 完整可见）；"off" = 保持旧行为，不自动移动窗口。
    window_layout: str = "right_of_pos"
    # 本软件窗口与 POS 窗口之间的间隙 / 与显示器工作区边缘的留白（物理像素）
    window_layout_gap_px: int = 12
    window_layout_margin_px: int = 8
    # 贴靠后本软件窗口的最小尺寸；右侧空间不足时不会覆盖 POS，而是提示用户调整。
    # 默认 560 是为了兼容 1920×1080 等低分辨率显示器：POS 占左侧后右边
    # 往往只剩六百多像素（实测 1920 宽屏上 POS 占 1270 → 只剩 635px），
    # 界面在窄窗口下自动切换紧凑布局（标题/按钮折行）。
    window_layout_min_width_px: int = 560
    window_layout_min_height_px: int = 720


def load_config(path: str | Path | None = None) -> AppConfig:
    if path is None:
        return AppConfig()
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(f"配置文件不存在: {config_path}")
    data = json.loads(config_path.read_text(encoding="utf-8"))
    return app_config_from_dict(data)


def save_default_config(path: str | Path) -> None:
    config_path = Path(path)
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(_to_jsonable(asdict(AppConfig())), ensure_ascii=False, indent=2), encoding="utf-8")


def app_config_from_dict(data: dict[str, Any]) -> AppConfig:
    """从 CLI/UI 加载的 JSON 构建类型化配置对象。

    未知键会被忽略，这样移除已废弃功能后旧的本地配置文件不会报错。
    被忽略的键会以警告级别记录日志，便于操作人员发现拼写错误或过期的配置。
    """

    import logging

    logger = logging.getLogger("order_entry_bot.config")
    pos_data, pos_dropped = _filter_keys(dict(data.get("pos", {})), POSAutomationConfig)
    if pos_dropped:
        logger.warning("配置文件 pos 段中以下字段未被识别，已忽略: %s", ", ".join(pos_dropped))
    if "points" in pos_data:
        pos_data["points"] = {
            key: RelativePoint(**value) if isinstance(value, dict) else value
            for key, value in pos_data.get("points", {}).items()
        }
    if "templates" in pos_data:
        pos_data["templates"] = {
            key: TemplateConfig(**value) if isinstance(value, dict) else value
            for key, value in pos_data.get("templates", {}).items()
        }
    pos_config = POSAutomationConfig(**pos_data)
    return AppConfig(
        pos=pos_config,
        output_dir=data.get("output_dir", "outputs"),
        screenshot_dir=data.get("screenshot_dir", "outputs/screenshots"),
        auto_start_pos=bool(data.get("auto_start_pos", False)),
        pos_executable_path=data.get("pos_executable_path", ""),
        window_layout=str(data.get("window_layout", "right_of_pos")),
        window_layout_gap_px=int(data.get("window_layout_gap_px", 12)),
        window_layout_margin_px=int(data.get("window_layout_margin_px", 8)),
        window_layout_min_width_px=int(data.get("window_layout_min_width_px", 560)),
        window_layout_min_height_px=int(data.get("window_layout_min_height_px", 720)),
    )


def resolve_pos_selectable_date(target: date, today: date, max_items: int) -> tuple[date, int, bool]:
    """将目标订单日期解析为 POS 下拉框中可选的日期。

    伯俊 POS 下拉框只展示最近几天的单据日期，按最新优先排列：
    索引 0 为最新可选日期，最后一个索引为最早可选日期。若目标日期超出列表范围，
    则选择最早/最新可选日期（``clamped=True``）。

    :param today: **锚点日期，即下拉列表里索引 0 对应的那一天**。
        注意它不是"系统当前日期"：POS 的营业日通常落后系统日期一天，
        传系统日期会让整条索引偏一位。调用方应优先使用从下拉框实测到的
        最新日期（见 ``VisualPOSDriver._resolve_date_dropdown_anchor``）。
    :param max_items: 下拉框的项数。同样应以实测项数为准，配置值只是兜底。
    """

    safe_max_items = max(1, max_items)
    oldest = today.fromordinal(today.toordinal() - safe_max_items + 1)
    if target > today:
        return today, 0, True
    if target < oldest:
        return oldest, safe_max_items - 1, True
    index = (today - target).days
    return target, index, False


def _filter_keys(data: dict[str, Any], dataclass_type: type) -> tuple[dict[str, Any], list[str]]:
    allowed = {item.name for item in fields(dataclass_type)}
    filtered: dict[str, Any] = {}
    dropped: list[str] = []
    for key, value in data.items():
        if key in allowed:
            filtered[key] = value
        else:
            dropped.append(key)
    return filtered, dropped


def _to_jsonable(value: Any) -> Any:
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, dict):
        return {key: _to_jsonable(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_to_jsonable(item) for item in value]
    return value
