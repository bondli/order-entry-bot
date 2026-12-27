from __future__ import annotations

import logging
import os
import re
import subprocess
import time
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable
from order_entry_bot.config import POSAutomationConfig, RelativePoint, resolve_pos_selectable_date
from order_entry_bot.models import Order, OrderItem
from order_entry_bot.ocr import (
    OcrUnavailableError,
    choose_dropdown_candidate,
    find_barcode_runs,
    group_lines_by_row,
    normalize_ocr_text,
    parse_dates,
    parse_money,
    parse_quantity_text,
    parse_total_quantity,
)
from order_entry_bot.vision import (
    MatchResult,
    ScreenRegion,
    click_match,
    click_scaled_point,
    find_template_in_image,
    find_template_with_static_fallback,
    require_visual_dependencies,
    resource_base,
    resolve_template_file,
    scaled_point_in_region,
    screenshot_image,
    user_template_dir,
    wait_template,
)
from order_entry_bot.template_metadata import (
    COMMON_REFERENCE_DPIS,
    get_template_reference_dpi,
    load_template_metadata,
    set_legacy_reference_dpi,
)
from order_entry_bot.window_layout import find_windows_by_title_keywords, get_window_dpi, matches_pos_title

from .base import ItemLookupError, POSDriver, POSDriverError, POSNodeSnapshot

try:  # pragma: no cover - GUI 依赖仅在 Windows 上实际运行
    import pyautogui
    import pyperclip
except Exception:  # pragma: no cover
    pyautogui = None
    pyperclip = None


class VisualPOSDriver(POSDriver):
    """使用 pyautogui 键盘/鼠标操作和 OpenCV 模板来操作伯俊 POS。

    截图、模板匹配和兜底坐标都限定在 POS 窗口矩形范围内，因此既支持
    「本软件在主屏、POS 在扩展屏」，也支持「两者在同一显示器上，POS 在左、
    本软件贴靠在右」的并排布局（见 window_layout.py）。
    """

    def __init__(
        self,
        config: POSAutomationConfig | None = None,
        executable_path: str = "",
        auto_start: bool = False,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config or POSAutomationConfig()
        self.executable_path = executable_path
        self.auto_start = auto_start
        self.logger = logger or logging.getLogger(__name__)
        self.window: Any = None
        self._last_radio_cy: int | None = None
        # 用户模板采集元数据（metadata.json）；None = 还没加载
        self._template_metadata: dict | None = None
        # 打包资源自带模板的采集元数据（assets/templates/metadata.json）
        self._bundled_template_metadata: dict | None = None
        self._legacy_discovery_attempted = False
        # 由 workflow 注入的停止检查回调，返回 True 表示用户已请求停止
        self.should_stop: Callable[[], bool] | None = None
        # 由 workflow 注入的 GUI「运行日志」回调：关键收银步骤除了写日志文件，
        # 也通过它推送到界面日志框（driver 的普通 logger.info 只写文件，不显示在 UI）。
        self.progress_callback: Callable[[str], None] | None = None

    def _notify_progress(self, message: str) -> None:
        """关键步骤：写日志文件 + 推送到 GUI 运行日志（若已注入 progress_callback）。"""
        self.logger.info(message)
        callback = self.progress_callback
        if callback is not None:
            try:
                callback(message)
            except Exception:
                self.logger.debug("progress_callback 调用失败", exc_info=True)

    def connect(self) -> None:
        self._ensure_dependencies()
        if self.auto_start and self.executable_path:
            subprocess.Popen([self.executable_path], shell=False)
        self.window = self._wait_for_pos_window(self.config.startup_timeout_seconds)
        self._activate_window()
        self._template_metadata = load_template_metadata(user_template_dir())
        region = self._window_region()
        self.logger.info(
            "已连接伯俊智能POS窗口: title=%s, left=%s, top=%s, width=%s, height=%s",
            self._window_title(self.window),
            region[0],
            region[1],
            region[2],
            region[3],
        )
        current_dpi = self._window_dpi()
        if self.config.template_scaling_enabled and current_dpi is not None:
            legacy = self._template_metadata.get("legacy_reference_dpi")
            self.logger.info(
                "模板 DPI 自适应已启用: 当前窗口 DPI=%s（Windows 缩放 %s%%）; 仓库模板基准 DPI=%s; "
                "旧模板校准 DPI=%s; 已记录采集 DPI 的模板=%s 个",
                current_dpi,
                int(round(current_dpi / 96 * 100)),
                self.config.template_reference_dpi,
                legacy,
                len(self._template_metadata.get("templates") or {}),
            )

    def prepare_cashier(self) -> None:
        self._activate_window()
        # 升级前采集的旧模板没有 metadata：先（仅一次）按当前 DPI 做采集 DPI 自动校准
        self._ensure_legacy_template_scaling()
        timeout = max(0.0, float(self.config.cashier_ready_timeout_seconds))
        deadline = time.monotonic() + timeout
        snapshots = self.inspect_cashier_nodes()
        missing = [snapshot.name for snapshot in snapshots if not snapshot.found]
        if missing and timeout > 0:
            self.logger.info(
                "收银页面暂未就绪（未识别: %s），最多等待 %.1fs（上一单的界面可能还在切换）",
                ", ".join(missing), timeout,
            )
        while missing and time.monotonic() < deadline:
            time.sleep(max(0.05, min(float(self.config.cashier_ready_poll_seconds), 0.5)))
            snapshots = self.inspect_cashier_nodes()
            missing = [snapshot.name for snapshot in snapshots if not snapshot.found]
        if missing and self.config.strict_cashier_check:
            details = "; ".join(snapshot.format_for_log() for snapshot in snapshots)
            raise POSDriverError(
                "伯俊智能POS未停留在收银页面，或缺少视觉模板。"
                f"等待 {timeout:.1f}s 后仍未识别节点: {', '.join(missing)}。识别详情: {details}。"
                "若刚换过电脑/改过 Windows 缩放：程序已按 DPI 自动缩放模板；"
                "仍缺失时请确认 POS 窗口足够大（窗口过小会把右侧按钮裁掉），或检查对应模板是否清晰"
            )
        self.logger.info("收银页面校验通过: %s", "; ".join(snapshot.format_for_log() for snapshot in snapshots))

    def inspect_cashier_nodes(self) -> list[POSNodeSnapshot]:
        """检查收银页必备节点（一次窗口截图，同时匹配所有模板）。

        原实现逐个节点调用 wait_template：4 个节点各自截屏、各自等待最多 0.8s，
        既慢又不一致（截的是不同时刻的画面）。现在一次截取 POS 窗口后在同一张
        图上匹配全部模板，既快又能保证是同一帧。
        """

        names = list(self.config.cashier_required_nodes)
        matches = self._match_window_templates(names)
        snapshots: list[POSNodeSnapshot] = []
        for name in names:
            match = matches.get(name) or MatchResult(name=name, found=False, message="未匹配")
            snapshots.append(
                POSNodeSnapshot(
                    name=name,
                    found=match.found,
                    x=match.center[0] if match.center else None,
                    y=match.center[1] if match.center else None,
                    confidence=match.confidence if match.confidence else None,
                    message=match.message,
                )
            )
        return snapshots

    def _match_window_templates(self, names: list[str]) -> dict[str, MatchResult]:
        """截一次 POS 窗口，对多个模板各做一次匹配（不轮询、不 sleep）。"""

        results: dict[str, MatchResult] = {}
        try:
            window_region = self._window_region()
            window_image = screenshot_image(region=window_region)
        except Exception as exc:
            message = f"截取 POS 窗口失败: {exc}"
            return {name: MatchResult(name=name, found=False, message=message) for name in names}

        for name in names:
            template = self.config.templates.get(name)
            if template is None or not template.path:
                results[name] = MatchResult(name=name, found=False, message="未配置模板")
                continue
            path = resolve_template_file(self.config.template_dir, template.path)
            threshold = template.threshold or self.config.template_threshold
            image = window_image
            origin = (window_region[0], window_region[1])
            if template.region is not None:
                rel_left, rel_top, rel_width, rel_height = template.region
                image = window_image.crop(
                    (rel_left, rel_top, rel_left + rel_width, rel_top + rel_height)
                )
                origin = (window_region[0] + rel_left, window_region[1] + rel_top)
            if name == "date_label":
                # 日期标签模板可能包含会变化的日期数字：整模板失败时再匹配
                # 左侧静态文字部分，避免「录完第一单（换了日期）之后」识别失败。
                results[name] = find_template_with_static_fallback(
                    name,
                    path,
                    threshold,
                    image,
                    origin=origin,
                    crop_fraction=self.config.date_label_static_crop_fraction,
                    template_scale=self._template_scale_factor(name),
                )
            else:
                results[name] = find_template_in_image(
                    name,
                    path,
                    threshold,
                    image,
                    origin=origin,
                    template_scale=self._template_scale_factor(name),
                )
        return results

    # ------------------------------------------------------------------
    # DPI 自适应模板缩放
    # ------------------------------------------------------------------

    def _get_template_metadata(self) -> dict:
        if self._template_metadata is None:
            self._template_metadata = load_template_metadata(user_template_dir())
        return self._template_metadata

    def _get_bundled_template_metadata(self) -> dict:
        """仓库/打包自带的 assets/templates/metadata.json（实机截取的模板参考）。"""
        if self._bundled_template_metadata is None:
            try:
                bundled_dir = resource_base() / "assets" / "templates"
                self._bundled_template_metadata = load_template_metadata(bundled_dir)
            except Exception:
                self._bundled_template_metadata = {"version": 1, "templates": {}}
        return self._bundled_template_metadata

    def _window_dpi(self) -> int | None:
        """当前 POS 窗口的 DPI；拿不到（没有窗口句柄）时返回 None（不缩放）。"""

        hwnd = int(getattr(self.window, "_hWnd", 0) or 0)
        if not hwnd:
            return None
        try:
            dpi = int(get_window_dpi(hwnd))
        except Exception as exc:
            self.logger.debug("读取窗口 DPI 失败: %s", exc)
            return None
        return dpi if dpi > 0 else None

    def _template_reference_dpi(self, name: str) -> float | None:
        """该模板采集时的 DPI（决定缩放比例）。未知返回 None。"""

        template = self.config.templates.get(name)
        if template is None or not template.path:
            return None
        if template.reference_dpi:
            try:
                value = float(template.reference_dpi)
            except (TypeError, ValueError):
                value = 0.0
            if value > 0:
                return value
        filename = template.path
        # 用户目录里有同名模板 → 使用 metadata.json（含旧模板自动校准结果）
        if (user_template_dir() / filename).exists():
            return get_template_reference_dpi(self._get_template_metadata(), filename)
        # 仓库自带模板：读取 assets/templates/metadata.json 的采集 DPI
        # （实机截取的模板为 144 DPI）。没有记录时才退回 config 的基准。
        bundled = get_template_reference_dpi(self._get_bundled_template_metadata(), filename)
        if bundled:
            return bundled
        # 兜底：旧的视频模板基准（2880×1800 ≈ 1440×900@200% → 192 DPI）
        try:
            reference = float(self.config.template_reference_dpi or 0)
        except (TypeError, ValueError):
            reference = 0.0
        return reference if reference > 0 else None

    def _template_scale_factor(self, name: str) -> float | None:
        """返回该模板在当前窗口上的 DPI 缩放比例；None 表示不缩放。"""

        if not self.config.template_scaling_enabled:
            return None
        dpi = self._window_dpi()
        if dpi is None:
            return None
        reference = self._template_reference_dpi(name)
        if not reference:
            return None
        scale = float(dpi) / float(reference)
        if abs(scale - 1.0) < 0.015:
            return None
        if scale < self.config.template_scale_min or scale > self.config.template_scale_max:
            self.logger.warning(
                "模板 %s 的 DPI 缩放比例 %.3f 超出允许范围 [%s, %s]，跳过缩放（按原尺寸匹配）",
                name, scale, self.config.template_scale_min, self.config.template_scale_max,
            )
            return None
        return scale

    def _legacy_user_template_filenames(self) -> list[str]:
        """用户目录里存在、但 metadata.json 还没有记录采集 DPI 的模板文件名。"""

        metadata = self._get_template_metadata()
        entries = metadata.get("templates") or {}
        try:
            files = sorted(
                item.name for item in user_template_dir().iterdir() if item.suffix.lower() == ".png"
            )
        except Exception:
            return []
        return [filename for filename in files if filename not in entries]

    def _ensure_legacy_template_scaling(self) -> None:
        """升级前采集的旧模板：自动推算采集 DPI 并写入 metadata.json。

        旧模板没有记录采集时的 DPI。这里在收银页上拿可见的必备节点做「证人」：
        对常见 Windows 缩放档位（96/120/144/...）逐个缩放模板匹配，取匹配度最高
        且达到阈值的那个档位作为这套旧模板的采集 DPI（写入 legacy_reference_dpi）。
        每个驱动实例只尝试一次；结果写盘后以后直接读取，不再试探。
        """

        if self._legacy_discovery_attempted:
            return
        if not self.config.template_scaling_enabled or not self.config.template_scale_discovery:
            return
        try:
            metadata = self._get_template_metadata()
            if metadata.get("legacy_reference_dpi"):
                return
            legacy_files = self._legacy_user_template_filenames()
        except Exception:
            return
        if not legacy_files:
            return
        self._legacy_discovery_attempted = True

        dpi = self._window_dpi()
        if dpi is None:
            return

        # 证人优先选「收银页必备节点」里的旧模板（收银页上必然可见）
        names: list[str] = []
        for name in list(self.config.cashier_required_nodes) + list(self.config.templates):
            template = self.config.templates.get(name)
            if template is not None and template.path in legacy_files and name not in names:
                names.append(name)
        if not names:
            return
        try:
            region = self._window_region()
            image = screenshot_image(region=region)
        except Exception as exc:
            self.logger.debug("旧模板 DPI 校准截图失败: %s", exc)
            return

        try:
            reference_values = {int(value) for value in COMMON_REFERENCE_DPIS}
            reference_values.add(int(round(float(self.config.template_reference_dpi))))
            reference_values.add(int(dpi))
        except Exception:
            reference_values = {96, 120, 144, 168, 192, 216, 240, 288, 336}
        references = [
            ref for ref in sorted(reference_values)
            if ref > 0
            and self.config.template_scale_min <= dpi / ref <= self.config.template_scale_max
        ]
        best: tuple[float, int, str, float] | None = None
        for name in names:
            template = self.config.templates.get(name)
            if template is None:
                continue
            path = resolve_template_file(self.config.template_dir, template.path)
            threshold = template.threshold or self.config.template_threshold
            for ref in references:
                match = find_template_in_image(
                    name,
                    path,
                    0.0,
                    image,
                    origin=(region[0], region[1]),
                    template_scale=dpi / ref,
                )
                if best is None or match.confidence > best[0]:
                    best = (match.confidence, ref, name, threshold)
        if best is None:
            return
        score, reference, witness, threshold = best
        if score < threshold:
            self.logger.warning(
                "旧模板采集 DPI 自动校准失败：最佳候选 DPI≈%s 的匹配度仅 %.3f（阈值 %.2f，模板 %s）。"
                "请确认 POS 停在收银页面且模板清晰；仍不行时可重新截取一次模板",
                reference, score, threshold, witness,
            )
            return
        self.logger.info(
            "旧模板采集 DPI 自动校准成功: 当前窗口 DPI=%s，模板 %s 在采集 DPI≈%s 时匹配度 %.3f（阈值 %.2f）",
            dpi, witness, reference, score, threshold,
        )
        try:
            self._template_metadata = set_legacy_reference_dpi(
                user_template_dir(), metadata, float(reference)
            )
            self.logger.info(
                "已把旧模板采集 DPI≈%s 写入模板元数据；之后换电脑/改缩放/改窗口大小都不需要重截模板",
                reference,
            )
        except Exception as exc:
            self.logger.warning("写入模板元数据失败（不影响本次匹配）: %s", exc)

    def select_order_date(self, order: Order) -> None:
        self._activate_window()
        target = order.order_date
        if self.config.date_select_strategy == "ocr":
            try:
                self._select_order_date_ocr(target)
                return
            except OcrUnavailableError as exc:
                self.logger.warning("OCR不可用，回退到索引导航选择日期: %s", exc)
        self._select_order_date_by_index(target)

    def _select_order_date_ocr(self, target: date) -> None:
        """通过 OCR 读取打开的下拉框并直接点击正确日期。

        引擎缺失时抛出 OcrUnavailableError（调用方回退到索引导航）。
        当日期已选择但选择后回读显示不同日期时抛出 POSDriverError。
        """

        field_box = self._date_field_box()
        fx, fy, fw, fh = field_box
        click_x, click_y = fx + fw // 2, fy + fh // 2
        self.logger.info("准备点击日期值: screen=(%s, %s)", click_x, click_y)
        # 用户确认：直接点击日期文字即可打开下拉框/日历。
        # 不要发 Alt+Down——那会干扰已打开的下拉。
        self._click_date_field(field_box)
        candidates = self._read_dropdown_candidates(field_box)
        if not candidates:
            # 下拉框可能未打开。先关闭残留弹窗+焦点切换，再重新定位再点一次
            self.logger.warning("日期下拉未识别到任何日期文本，重新定位后再点击")
            self._press("escape")
            self._sleep()
            # 重新定位日期值（POS 重绘后位置可能微小变化）
            field_box = self._date_field_box()
            self._click_date_field(field_box)
            candidates = self._read_dropdown_candidates(field_box)
        if not candidates:
            # 最后一次：检查下拉框/日历是否有任何打开迹象
            dropdown_open = self._verify_dropdown_open(field_box)
            if not dropdown_open:
                # 下拉框根本没打开——不能盲发 Home/Down，否则会切到换货等其他控件
                fx, fy, fw, fh = field_box
                raise POSDriverError(
                    "单据日期下拉框未能打开：点击日期值后未检测到任何下拉/日历控件。"
                    f" 请确认在 POS 里手动点击坐标 ({fx+fw//2}, {fy+fh//2}) 是否能打开日期选择，"
                    "然后重试"
                )
            # 下拉已打开但 OCR 读不到文本（可能是日历视图），尝试键盘导航
            self.logger.warning("下拉已打开但OCR未识别到日期文本，使用键盘导航选日期")
            self._navigate_dropdown_by_index(target, field_box=field_box)
            self._verify_selected_date_ocr(target=target, field_box=field_box)
            return

        chosen, clamped = choose_dropdown_candidate(candidates, target)
        if clamped:
            # 日期下拉是向下展开的，一次只显示约 8 行，并且默认滚动到当前
            # 日期（最新）。较早的目标日期（如 2026-12-14）在列表的折叠区
            # 上方，需要先按 Home 把列表滚回最早可见项再读一次。
            self.logger.info(
                "目标日期 %s 不在当前可见的日期候选 %s 中，尝试滚动日期下拉列表再查找",
                target.isoformat(),
                ", ".join(item[0].isoformat() for item in candidates),
            )
            self._press("home")
            self._sleep()
            scrolled = self._read_dropdown_candidates(field_box)
            if scrolled:
                candidates = scrolled
                chosen, clamped = choose_dropdown_candidate(candidates, target)
            if clamped:
                # 滚动到底（Home）后仍然没有目标日期，才说明确实超出 POS 可选
                # 范围。按产品既有规则：此时选「最早可选日期」继续。
                # 例：目标 2026-12-13，但 POS 最早只能选 2026-12-14 → 选 14。
                # （之前的 12-14→12-15 事故是 OCR 区域截断导致漏读，不是
                # 目标日期真的超出范围；那个问题已用扩大区域+滚动修复。）
                self.logger.warning(
                    "目标日期 %s 不在POS日期下拉可选范围（%s ~ %s），按规则选择最早可选日期 %s",
                    target.isoformat(),
                    min(item[0] for item in candidates).isoformat(),
                    max(item[0] for item in candidates).isoformat(),
                    chosen[0].isoformat(),
                )
        chosen_date, cx, cy = chosen
        self.logger.info(
            "日期下拉OCR识别结果: %s",
            ", ".join(item[0].isoformat() for item in candidates),
        )
        pyautogui.click(cx, cy)
        self._sleep()
        self.logger.info("已点击选择单据日期: %s", chosen_date.isoformat())
        self._verify_selected_date_ocr(target=chosen_date, field_box=field_box)

    def _select_order_date_by_index(self, target: date) -> None:
        """传统的基于索引的导航（无需读日期文本）。

        关键修复（日期选不到最早）：不再用 ``date.today()`` 当索引 0、
        也不再拿硬编码的 ``date_dropdown_max_items`` 当项数。打开下拉后先实测
        "最新可选日期 + 项数"，用实测值推算索引；只有 OCR 完全读不到下拉内容时
        才退回配置兜底。这样 POS 营业日滞后、下拉项数变动都不会让索引整体错位。
        """

        field_box = self._date_field_box()
        self._click_date_field(field_box)
        candidates = self._read_dropdown_candidates(field_box)
        # 先验证下拉框真的打开了，再发按键
        if not self._verify_dropdown_open(field_box, candidates):
            self._press("escape")
            self._sleep()
            # 重新定位+再点一次
            field_box = self._date_field_box()
            self._click_date_field(field_box)
            candidates = self._read_dropdown_candidates(field_box)
            if not self._verify_dropdown_open(field_box, candidates):
                fx, fy, fw, fh = field_box
                raise POSDriverError(
                    "单据日期下拉框未能打开：点击日期值后未检测到任何下拉/日历控件。"
                    f" 请确认在 POS 里手动点击坐标 ({fx+fw//2}, {fy+fh//2}) 是否能打开日期选择，"
                    "然后重试"
                )
        anchor, item_count = self._resolve_date_dropdown_anchor(candidates)
        selected, index, clamped = resolve_pos_selectable_date(target, anchor, item_count)
        self._press("home")
        for _ in range(index):
            self._press("down")
        self._press("enter")
        if clamped:
            if target > anchor:
                self.logger.warning(
                    "订单日期 %s 晚于POS最新可选日期 %s，已选择最新可用日期 %s，下拉索引=%s",
                    target.isoformat(),
                    anchor.isoformat(),
                    selected.isoformat(),
                    index,
                )
            else:
                oldest = anchor - timedelta(days=item_count - 1)
                self.logger.warning(
                    "订单日期 %s 早于POS可选范围（共 %s 项，%s ~ %s），已选择最早可用日期 %s，下拉索引=%s",
                    target.isoformat(),
                    item_count,
                    oldest.isoformat(),
                    anchor.isoformat(),
                    selected.isoformat(),
                    index,
                )
        else:
            self.logger.info("已通过日期下拉选择单据日期: %s，下拉索引=%s", selected.isoformat(), index)
        # 索引导航后也校验日期是否正确，防止下拉未打开时按键落到别处
        self._verify_selected_date_ocr(target=selected, field_box=field_box)

    def _navigate_dropdown_by_index(
        self,
        target: date,
        field_box: tuple[int, int, int, int] | None = None,
        candidates: list[tuple[date, int, int]] | None = None,
    ) -> None:
        """Home/Down/Enter 导航已打开的下拉框。

        与 ``_select_order_date_by_index`` 同理：优先用实测的日期范围推算索引，
        而不是"系统日期 + 硬编码项数"。
        """

        if candidates is None and field_box is not None:
            candidates = self._read_dropdown_candidates(field_box)
        anchor, item_count = self._resolve_date_dropdown_anchor(candidates or [])
        _, index, _ = resolve_pos_selectable_date(target, anchor, item_count)
        self._press("home")
        for _ in range(index):
            self._press("down")
        self._press("enter")
        self.logger.info("已通过索引导航选择日期，下拉索引=%s（锚点=%s，项数=%s）", index, anchor.isoformat(), item_count)

    def _date_field_box(self) -> tuple[int, int, int, int]:
        """定位日期值字段并返回其全局 (x, y, width, height)。

        date_label 模板匹配的是"单据日期"文字标签（4 个中文字符）。
        真正可点击的日期值（如 2026-08-25）在该标签右侧，中间隔一个冒号。
        先用 OCR 精确定位日期值，定位失败时再按模板宽度估算偏移。
        """

        # 日期值的位置在同一窗口内是固定的；首次成功定位后缓存，后续订单
        # 直接复用。可省掉每单一次日期标签模板匹配 + 一次 ~2.2s 的 OCR
        # ——实测每单日期选择耗时 6.5s，其中 2.6s 花在重复定位上。
        window_region = self._window_region()
        cached = getattr(self, "_date_field_box_cache", None)
        if cached is not None and cached[0] == window_region:
            vx, vy, vw, vh = cached[1]
            self.logger.info(
                "日期值字段复用缓存: x=%s, y=%s, w=%s, h=%s（点击 x=%s, y=%s）",
                vx, vy, vw, vh, vx + vw // 2, vy + vh // 2,
            )
            return cached[1]
        # 只做一次快速匹配（整模板 → 左侧静态文字兜底）。原实现等
        # default_timeout_seconds（10s）：模板因日期数字变化而失配时，
        # 每单选日期前都要白等满 10 秒才退回坐标兜底。
        match = self._match_window_templates(["date_label"]).get(
            "date_label", MatchResult(name="date_label", found=False, message="未匹配")
        )
        if match.found and match.x is not None and match.y is not None:
            label_w = int(match.width or 0)
            label_h = int(match.height or 24)
            self.logger.info(
                "单据日期标签已识别: x=%s, y=%s, w=%s, h=%s, confidence=%.3f",
                match.x, match.y, label_w, label_h, match.confidence,
            )
            # 第一步：OCR 扫描标签右侧区域，精确识别日期值的位置
            ocr_pos = self._locate_date_value_by_ocr(match.x, match.y, label_w, label_h)
            if ocr_pos is not None:
                vx, vy, vw, vh = ocr_pos
                self.logger.info(
                    "日期值字段OCR定位: x=%s, y=%s, w=%s, h=%s（点击 x=%s, y=%s）",
                    vx, vy, vw, vh, vx + vw // 2, vy + vh // 2,
                )
                self._date_field_box_cache = (window_region, (vx, vy, vw, vh))
                return vx, vy, vw, vh
            # 第二步：OCR 定位失败时按经验偏移估算
            # 从截图实测：标签 w=68，冒号~12px，日期值宽~72px
            # 日期值起点 = 标签起点 + 标签宽 + 冒号宽(≈label_w*0.18)
            colon_w = max(6, int(label_w * 0.18))
            value_x = match.x + label_w + colon_w
            value_w = max(72, int(label_w * 1.06))
            self.logger.warning(
                "日期值OCR定位失败，估算偏移: x=%s, y=%s, w=%s, h=%s（冒号宽 %s）",
                value_x, match.y, value_w, label_h, colon_w,
            )
            estimated = (value_x, match.y, value_w, label_h)
            self._date_field_box_cache = (window_region, estimated)
            return estimated
        point = self.config.points.get("date_input")
        if point is None:
            raise POSDriverError(f"无法定位单据日期控件: 模板未识别且未配置 date_input 坐标，原因: {match.message}")
        window_region = self._window_region()
        x, y = scaled_point_in_region(point, window_region)
        width = int(300 / 2880 * window_region[2])
        height = int(70 / 1800 * window_region[3])
        self.logger.warning("单据日期模板未识别，使用 date_input 坐标兜底: x=%s, y=%s", x, y)
        fallback = (x - width // 2, y - height // 2, width, height)
        self._date_field_box_cache = (window_region, fallback)
        return fallback

    def _locate_date_value_by_ocr(
        self,
        label_x: int,
        label_y: int,
        label_w: int,
        label_h: int,
    ) -> tuple[int, int, int, int] | None:
        """在"单据日期"标签右侧用 OCR 精确识别日期值位置。

        扫描区域从标签冒号处开始向右约 3 倍标签宽，向下最多 30px。
        找到形如 YYYY-MM-DD / YYYY/M/D 的文本即返回其边界框（全局坐标）。
        """
        try:
            from order_entry_bot.ocr import read_lines, parse_dates
        except Exception:
            return None
        # 扫描：从标签起点右移 label_w-4 处开始（跳过标签前3字+冒号）
        scan_x_start = label_x + max(label_w - 4, 0)
        scan_width = max(180, int(label_w * 3.0))
        scan_y = label_y - 4
        scan_height = label_h + 8
        window_region = self._window_region()
        # 限制在 POS 窗口内
        scan_x_start = max(window_region[0], scan_x_start)
        scan_y = max(window_region[1], scan_y)
        scan_width = min(scan_width, (window_region[0] + window_region[2]) - scan_x_start)
        scan_height = min(scan_height, (window_region[1] + window_region[3]) - scan_y)
        if scan_width < 40 or scan_height < 10:
            return None
        candidates: list[tuple[date, int, int]] = []
        for line in read_lines((scan_x_start, scan_y, scan_width, scan_height)):
            if line.confidence < 0.5:
                continue
            dates_found = parse_dates(line.text)
            if not dates_found:
                continue
            # 日期值在标签右侧，且越近越优先
            for d in dates_found:
                candidates.append((d, line.center_x, line.center_y))
                self.logger.info(
                    "  OCR扫描日期值候选: %s cx=%s cy=%s conf=%.2f",
                    d.isoformat(), line.center_x, line.center_y, line.confidence,
                )
        if not candidates:
            return None
        # 取 y 最接近标签中心、x 离标签右侧最近的日期
        label_cy = label_y + label_h // 2
        label_right = label_x + label_w
        candidates.sort(key=lambda c: (abs(c[2] - label_cy), c[1] - label_right))
        _, cx, cy = candidates[0]
        # 日期字符串约 10 字符，宽度估算
        est_w = max(60, int(label_h * 5.0))
        est_h = label_h
        # 向左延伸 1/2 宽确保覆盖日期文本
        vx = cx - est_w // 2
        vy = cy - est_h // 2
        return int(vx), int(vy), int(est_w), int(est_h)

    def _verify_dropdown_open(
        self,
        field_box: tuple[int, int, int, int],
        candidates: list[tuple[date, int, int]] | None = None,
    ) -> bool:
        """点击日期值后，验证下拉框/日历是否实际打开。

        打开的判断标准：日期值下方出现新的文本（日期列表或日历数字），
        或点击前后 header 区域像素签名变化。

        ``candidates`` 允许调用方复用已经读过的下拉候选，避免重复 OCR。
        """

        # 先尝试 OCR 读取候选日期（有则说明下拉已打开）
        if candidates is None:
            candidates = self._read_dropdown_candidates(field_box)
        if candidates:
            self.logger.info("下拉框OCR识别到 %s 个日期，下拉已打开", len(candidates))
            return True
        # 兜底：扫描下拉区域看有无任何高置信度文本（日历通常有数字/月份文字）
        try:
            from order_entry_bot.ocr import read_lines
            region = self._dropdown_ocr_region(field_box)
            any_text = any(
                l.confidence >= 0.6
                for l in read_lines(region)
                if l.center_y > field_box[1] + field_box[3]  # 字段下方
            )
            if any_text:
                self.logger.info("下拉区域检测到文本，认为下拉框/日历已打开")
                return True
        except Exception:
            pass
        return False

    def _click_date_field(self, field_box: tuple[int, int, int, int]) -> None:
        """点击日期值打开下拉框/日历（用户确认点击日期文字即可打开）。"""

        fx, fy, fw, fh = field_box
        cx, cy = fx + fw // 2, fy + fh // 2
        self.logger.info("点击日期值: screen=(%s, %s)，field_box=(%s,%s,%s,%s)", cx, cy, fx, fy, fw, fh)
        pyautogui.click(cx, cy)
        # 下拉框/日历渲染需要时间，等待比普通步进更长
        time.sleep(max(self.config.step_delay_seconds, 1.0))

    def _dropdown_ocr_region(self, field_box: tuple[int, int, int, int]) -> ScreenRegion:
        """计算要对打开的下拉框执行 OCR 的屏幕区域。

        伯俊 POS 的日期下拉框通常在字段上方渲染（因为日期栏在顶部标题行，
        再往上有 7 天历史日期 + 今天共 8 行）。所以区域从字段上方开始扫描，
        向下也覆盖一段以防下拉方向在不同版本里不一致。
        """

        window_region = self._window_region()
        if self.config.date_dropdown_ocr_region is not None:
            rel = self.config.date_dropdown_ocr_region
            return window_region[0] + rel[0], window_region[1] + rel[1], rel[2], rel[3]
        fx, fy, fw, fh = field_box
        left = max(fx - 30, window_region[0])
        right = min(fx + fw + int(420 / 2880 * window_region[2]), window_region[0] + window_region[2])
        # 上方：留 9 行日期的空间（每行约 26px，约 234px，按窗口高度的 22%）
        top_extra = max(234, int(window_region[3] * 0.22))
        # 下方：实测日期下拉是向下展开的（2026-12-21 实机：字段在 y≈180，
        # 8 个候选一直排到 y≈470）。原来只留 13% 高度（≈152px），OCR 区域
        # 到 y≈354 就被截断，只能读到最上面 3 行，于是 12-14 被误判为
        # “不在可选日期中”并钳制选了 12-15。这里留 35% 高度覆盖整个下拉列表。
        bottom_extra = max(140, int(window_region[3] * 0.35))
        top = max(fy - top_extra, window_region[1])
        bottom = min(fy + fh + bottom_extra, window_region[1] + window_region[3])
        return left, top, right - left, bottom - top

    def _read_dropdown_candidates(self, field_box: tuple[int, int, int, int]) -> list[tuple[date, int, int]]:
        """对下拉框区域执行 OCR 并返回 (date, cx, cy) 候选列表。

        排除掉字段当前行（±8px 容差）里显示的已选日期，避免把"当前值"当成候选。

        关键修复（日期选不到最早）：
        原实现用通用阈值 ``ocr_min_confidence``(0.5) 过滤，会把下拉里"最上面/最下面"
        那两行整行丢掉。一旦最早那一行（例如 09-20）被丢掉，
        ``choose_dropdown_candidate`` 就会把"最早可选日期"整体右移到 09-22，
        **而且没有任何自检会报警**。这里改为使用独立且更低的
        ``date_candidate_min_confidence``，并把丢弃的行写进警告日志，做到不静默丢失。
        """

        from order_entry_bot.ocr import read_lines

        region = self._dropdown_ocr_region(field_box)
        fy, fh = field_box[1], field_box[3]
        field_center_y = fy + fh / 2
        field_row_tolerance = max(8, fh * 0.35)
        min_confidence = self.config.date_candidate_min_confidence
        candidates: list[tuple[date, int, int]] = []
        seen_dates: set[date] = set()
        dropped: list[str] = []
        for line in read_lines(region):
            # 跳过字段当前显示行，避免把已选日期也读进候选
            if abs(line.center_y - field_center_y) <= field_row_tolerance:
                continue
            parsed_dates = parse_dates(line.text)
            if not parsed_dates:
                continue
            if line.confidence < min_confidence:
                # 不要静默丢弃：日期行被丢掉会直接导致选错日期，必须留痕
                dropped.append(f"{line.text!r}(conf={line.confidence:.2f})")
                continue
            for parsed in parsed_dates:
                if parsed in seen_dates:
                    continue
                seen_dates.add(parsed)
                candidates.append((parsed, line.center_x, line.center_y))
                self.logger.info(
                    "下拉日期候选: %s (x=%s, y=%s, confidence=%.3f, 原文=%r)",
                    parsed.isoformat(), line.center_x, line.center_y, line.confidence, line.text,
                )
        if dropped:
            self.logger.warning(
                "有 %s 行日期文本因置信度低于 %.2f 被丢弃（可能导致最早/最新日期缺项）: %s",
                len(dropped), min_confidence, dropped,
            )
        candidates.sort(key=lambda item: item[2])
        return candidates

    def _resolve_date_dropdown_anchor(self, candidates: list[tuple[date, int, int]]) -> tuple[date, int]:
        """从已实测的下拉日期候选中推出"索引 0 的日期(锚点)"和"下拉项数"。

        原实现直接用 ``date.today()`` 当索引 0、把 ``date_dropdown_max_items`` 当项数。
        这两者都可能与实际不符：
          * POS 的营业日通常落后系统日期一天；
          * 下拉项数是 POS 端配置，硬编码 9 而实际是 8 会让索引整体偏一位。
        因此优先用刚打开的下拉框实测：最新日期 = 候选中的最大日期，
        项数 = 候选去重后的个数。实测失败时退回配置兜底。
        """

        if candidates:
            dates = {candidate[0] for candidate in candidates}
            anchor = max(dates)
            self.logger.info(
                "日期下拉OCR实测: 项数=%s, 最新(索引0)=%s, 最早=%s",
                len(dates), anchor.isoformat(), min(dates).isoformat(),
            )
            return anchor, len(dates)
        self.logger.warning(
            "未能从下拉框实测日期范围，退回配置值: 锚点=系统日期 %s, 项数=%s",
            date.today().isoformat(), self.config.date_dropdown_max_items,
        )
        return date.today(), self.config.date_dropdown_max_items

    def _verify_selected_date_ocr(self, target: date | None, field_box: tuple[int, int, int, int]) -> None:
        """选择后回读日期字段并进行校验。

        可读但*不同*的日期立即中止批次——在错误的单据日期下录入订单
        比直接停止更糟糕。不可读的字段仅记录警告（传统行为）。
        """

        if not self.config.date_verify_with_ocr:
            return
        try:
            from order_entry_bot.ocr import read_lines
        except Exception as exc:
            self.logger.warning("OCR日期校验不可用，跳过选后校验: %s", exc)
            return
        fx, fy, fw, fh = field_box
        window_region = self._window_region()
        left = max(fx - 20, window_region[0])
        top = max(fy - 10, window_region[1])
        right = min(fx + fw + int(320 / 2880 * window_region[2]), window_region[0] + window_region[2])
        bottom = min(fy + fh + 20, window_region[1] + window_region[3])
        lines = read_lines((left, top, right - left, bottom - top))
        # 回读区域可能顺带扫到旁边的其他日期文本（例如下拉框尚未收起）。
        # 因此不取"第一条"，而是取**垂直位置最接近日期字段中心**的那一行，
        # 否则会把别处的日期误当成字段值，造成误报或漏报。
        field_center_y = fy + fh / 2
        best: tuple[float, date] | None = None
        shown: list[date] = []
        for line in lines:
            for parsed in parse_dates(line.text):
                if parsed not in shown:
                    shown.append(parsed)
                distance = abs(line.center_y - field_center_y)
                if best is None or distance < best[0]:
                    best = (distance, parsed)
        if best is None:
            self.logger.warning("选后回读未识别到日期文本，无法确认单据日期，按原流程继续")
            return
        actual = best[1]
        if len(shown) > 1:
            self.logger.debug("选后回读区域共识别到日期 %s，取最靠近字段中心者 %s", [d.isoformat() for d in shown], actual.isoformat())
        if target is None:
            self.logger.info("选后回读单据日期: %s", actual.isoformat())
            return
        if actual != target:
            raise POSDriverError(
                f"单据日期选择失败：期望 {target.isoformat()}，界面实际显示 {actual.isoformat()}"
                f"（回读区域内识别到的日期: {[d.isoformat() for d in shown]}）。"
                "请检查POS日期下拉状态后重试"
            )
        self.logger.info("选后校验通过，单据日期=%s", actual.isoformat())

    def enter_item(self, item: OrderItem) -> None:
        self._activate_window()
        repetitions = max(1, item.quantity) if self.config.quantity_update_strategy == "repeat_barcode" else 1
        # 只有在「录入前列表里根本没有商品行」时，item_list_row 模板的出现才能
        # 当作新增商品的证据；列表已有行时它永远能命中，不能说明刚刚加了什么。
        row_template_before = self._match_window_templates(["item_list_row"]).get("item_list_row")
        row_template_absent_before = not (row_template_before and row_template_before.found)
        for i in range(repetitions):
            # 每一轮都重新采样「回车前」状态：重复录入同一条码时，上一轮结束后的
            # 总数量/签名才是这一轮的基准。期望增量恒为 1（不是 i+1！）。
            before_signature = self._item_list_signature()
            before_qty = self._read_total_quantity_snapshot()
            self._enter_item_once(item.barcode)
            self._wait_for_item_added(
                item.barcode,
                before_signature=before_signature,
                before_total_quantity=before_qty,
                expected_total_delta=1,
                expected_barcode_suffix=item.barcode[-8:],
                # 第 2 次及以后重复录入同一条码时，条码早就出现在表格里了，
                # 不能再把「OCR 读到这个条码」当成「刚刚加入成功」。
                barcode_already_present=(i > 0),
                allow_row_template=row_template_absent_before and i == 0,
            )
        if item.quantity > 1 and self.config.quantity_update_strategy != "repeat_barcode":
            self._update_item_quantity(item)
        elif item.quantity > 1:
            self.logger.info("商品 %s 数量为 %s，已通过重复录入SKU累加数量", item.barcode, item.quantity)
        else:
            self.logger.info("商品 %s 数量为1，保持POS默认数量", item.barcode)

    def _read_total_quantity_snapshot(self) -> int | None:
        """读一遍右下角"总数量:N"面板，读不到返回 None。

        用作 enter_item 回车前后的增量比较：比单纯图片签名更稳定，
        且即使 item_list_probe 坐标没覆盖到新行也能检测成功。
        """
        try:
            from order_entry_bot.ocr import read_lines
            for line in read_lines(self._total_quantity_region()):
                if line.confidence < 0.4:
                    continue
                total = parse_total_quantity(line.text)
                if total is not None:
                    return total
        except Exception as exc:
            self.logger.debug("读取总数量快照失败: %s", exc)
        return None

    def verify_items(self, order: Order) -> None:
        """对商品表格执行 OCR 并校验条码和数量。

        三层校验：每个期望的条码必须出现在表格中，每行的数量单元格单独读取
        （裁剪+放大，否则整表 OCR 会漏掉单元格内的小数字），POS 总数量标签
        (总数量:N) 必须等于期望总数。解析出的表格不匹配则中止批次；
        不可读的表格仅记录警告。
        """

        if not self.config.items_verify_with_ocr:
            return
        try:
            from order_entry_bot.ocr import read_lines
        except Exception as exc:
            self.logger.warning("OCR商品校验不可用，跳过商品列表校验: %s", exc)
            return

        expected: dict[str, int] = {}
        for item in order.items:
            expected[item.barcode] = expected.get(item.barcode, 0) + item.quantity

        region = self._items_ocr_region()
        all_lines = [line for line in read_lines(region) if line.confidence >= self.config.ocr_min_confidence]
        quantity_header_x = next((line.center_x for line in all_lines if line.text.strip() == "数量"), None)
        # 只保留真实商品行：items OCR 区域在 1174px 高的窗口上会带上表头上方
        # 的「挂单数/POS单号」行，其中的 POS 单号数字会被误当成订单外条码。
        lines = self._item_table_data_lines(all_lines)
        window_region = self._window_region()
        rows = group_lines_by_row(lines, tolerance=max(24, int(0.02 * window_region[3])))

        actual: dict[str, list[int]] = {}
        extras: list[str] = []
        for row in rows:
            for line in row:
                normalized = normalize_ocr_text(line.text)
                matched = [barcode for barcode in expected if barcode in normalized]
                if matched:
                    for barcode in matched:
                        actual.setdefault(barcode, []).append(line.center_y)
                    continue
                for run in find_barcode_runs(line.text):
                    if not any(run in barcode or barcode in run for barcode in expected):
                        extras.append(run)

        missing = [barcode for barcode in expected if barcode not in actual]
        if missing:
            detail = f"，未能匹配的长数字: {extras}" if extras else ""
            raise POSDriverError(
                f"商品列表校验失败：条码 {missing} 未在POS商品列表中识别到{detail}。"
                "可能商品未录入成功或上一单商品残留，请人工核对POS"
            )
        if extras:
            raise POSDriverError(
                f"商品列表校验失败：POS列表中存在订单外的条码 {extras}，"
                "可能上一单商品未清空，请人工核对POS"
            )

        if not actual:
            self.logger.warning("商品列表OCR未识别到任何商品行，跳过商品校验，按原流程继续")
            return

        if quantity_header_x is None:
            self.logger.warning("未识别数量列表头，跳过逐行数量校验")
        else:
            for barcode, row_ys in actual.items():
                total_read = 0
                all_read = True
                for row_y in row_ys:
                    quantity = self._read_quantity_cell(quantity_header_x, row_y)
                    if quantity is None:
                        all_read = False
                    else:
                        total_read += quantity
                if not all_read:
                    self.logger.warning("商品 %s 的数量单元格未能完整识别，跳过该商品数量比对", barcode)
                elif total_read != expected[barcode]:
                    raise POSDriverError(
                        f"商品 {barcode} 数量校验失败：期望 {expected[barcode]}，POS显示 {total_read}。"
                        "可能数量累加未生效，请人工核对POS"
                    )
                else:
                    self.logger.info("商品 %s 数量校验通过: %s", barcode, total_read)

        self._verify_total_quantity(sum(expected.values()))
        self.logger.info("商品列表校验通过: 条码 %s 个，总数量 %s", len(expected), sum(expected.values()))

    def _items_ocr_region(self) -> ScreenRegion:
        """商品表格区域：全宽，从表头上方到底部输入栏上方（基于 2880x1800 参考界面测量）。"""

        window_region = self._window_region()
        if self.config.items_ocr_region is not None:
            rel = self.config.items_ocr_region
            return window_region[0] + rel[0], window_region[1] + rel[1], rel[2], rel[3]
        return (
            window_region[0],
            window_region[1] + int(window_region[3] * 0.18),
            window_region[2],
            int(window_region[3] * 0.54),
        )

    _ITEM_HEADER_TOKENS = ("数量", "条码", "品名", "序号")
    _NON_ITEM_LINE_TOKENS = (
        "挂单数",
        "POS单号",
        "P0S单号",
        "销售单号",
        "营业员",
        "月开卡",
        "单据日期",
        "零售类型",
    )

    def _item_table_data_lines(self, lines: list) -> list:
        """从 items OCR 区域的文本行中只留下真实商品行。

        实机问题（2026-12-21）：窗口高约 1174 时，窗口高度 18% 起的 items OCR
        区域会刚好把表头上方的「挂单数：0 POS单号：A626122114qh197620001」
        这一行也扫进来；该行里的 POS 单号会被 find_barcode_runs 当成两个条码
        （62612211、197620001），导致 verify_items 报「POS列表中存在订单外的
        条码」。表头（序号/条码/数量…）以下才是商品行，表头上方的单号/营业员
        等抬头信息行必须丢弃。
        """
        if not lines:
            return []
        header_y = None
        for token in self._ITEM_HEADER_TOKENS:
            hits = [line.center_y for line in lines if line.text.strip() == token]
            if hits:
                header_y = min(hits)
                break
        data: list = []
        for line in lines:
            if header_y is not None and line.center_y <= header_y:
                continue
            if any(token in line.text for token in self._NON_ITEM_LINE_TOKENS):
                continue
            data.append(line)
        return data

    def _total_quantity_region(self) -> ScreenRegion:
        """右下角面板显示 总数量/原金额/合计（参考：x≈0.87w, y≈0.76h）。"""

        window_region = self._window_region()
        if self.config.total_quantity_ocr_region is not None:
            rel = self.config.total_quantity_ocr_region
            return window_region[0] + rel[0], window_region[1] + rel[1], rel[2], rel[3]
        return (
            window_region[0] + int(window_region[2] * 0.86),
            window_region[1] + int(window_region[3] * 0.76),
            int(window_region[2] * 0.14),
            int(window_region[3] * 0.16),
        )

    def _read_quantity_cell(self, column_x: int, row_y: int) -> int | None:
        """对单个数量单元格执行 OCR（裁剪并放大 4 倍）。

        实机问题（2026-12-21 16:57）：数量列 x≈757 的 ±70px 裁剪会把左侧
        相邻单元格「品名」的尾巴（如 T恤DB3236222）一起 OCR 进来；先读到的
        '22' 被当成数量返回 → 期望 1 却报「POS显示 22」。这里不再取第一条，
        而是取中心最靠近数量列中心的那条候选，并限制最大偏移。
        """

        from order_entry_bot.ocr import read_lines

        window_region = self._window_region()
        left = max(column_x - 70, window_region[0])
        top = max(row_y - 35, window_region[1])
        right = min(column_x + 70, window_region[0] + window_region[2])
        bottom = min(row_y + 35, window_region[1] + window_region[3])
        candidates: list[tuple[float, int, object]] = []
        for line in read_lines((left, top, right - left, bottom - top), scale=4.0):
            quantity = parse_quantity_text(line.text)
            if quantity is not None:
                candidates.append((abs(line.center_x - column_x), quantity, line))
        if not candidates:
            return None
        distance, quantity, line = min(candidates, key=lambda item: item[0])
        max_distance = max(45.0, window_region[2] * 0.025)
        if distance > max_distance:
            self.logger.warning(
                "数量单元格OCR读数偏离数量列中心 %.0fpx（阈值 %.0f），已忽略: 原文=%r x=%s",
                distance, max_distance, line.text, line.center_x,
            )
            return None
        self.logger.info(
            "数量单元格OCR: 数量=%s (x=%.0f, 距列中心%.0fpx, 原文=%r)",
            quantity, line.center_x, distance, line.text,
        )
        return quantity

    def _verify_total_quantity(self, expected_total: int) -> None:
        """将 POS 总数量标签与期望总数进行交叉校验。"""

        from order_entry_bot.ocr import read_lines

        total: int | None = None
        for line in read_lines(self._total_quantity_region()):
            total = parse_total_quantity(line.text)
            if total is not None:
                break
        if total is None:
            self.logger.warning("未识别到总数量文本，跳过总数量交叉校验")
            return
        if total != expected_total:
            raise POSDriverError(
                f"总数量校验失败：期望 {expected_total}，POS显示 {total}。"
                "可能商品漏入或数量累加错误，请人工核对POS"
            )
        self.logger.info("总数量交叉校验通过: %s", total)

    def _capture_checkbox_pixels(self) -> tuple[list[int], int] | None:
        """截取 select_all 整块模板区域的灰度像素（供点击前后对比）。

        实机：select_all 模板 38×42 本身就只有复选框（四周留白），并不像旧
        注释说的“左侧复选框+右侧文字”。旧实现只截左侧 40%（15px）是看不到
        对勾的（勾选前后差异仅约0.6%）；现在截整块 38×42，实测勾选后
        像素差异约4.3%。

        并且记住这个区域：点击之后复选框外观改变，未勾选模板会失配
        （_try_find_template 要白等满 3 秒），所以点击后直接复用基准坐标
        截图，不再重新匹配模板。
        """
        box = getattr(self, "_checkbox_box", None)
        if box is None:
            match = self._try_find_template("select_all", timeout=3.0)
            if not match.found or match.x is None or match.y is None or match.width is None or match.height is None:
                return None
            box = (int(match.x), int(match.y), int(match.width), int(match.height))
            self._checkbox_box = box
        try:
            from order_entry_bot.vision import screenshot_image
        except Exception:
            return None
        try:
            left, top, w, h = box
            image = screenshot_image(region=(left, top, w, h)).convert("L")
            return list(image.getdata()), w
        except Exception as exc:
            self.logger.debug("复选框截图失败: %s", exc)
            return None

    @staticmethod
    def _pixel_diff_ratio(before: list[int], after: list[int]) -> float:
        """计算两帧灰度像素的差异占比（变化像素数 / 总像素数）。"""
        if not before or not after or len(before) != len(after):
            return 0.0
        diff_count = sum(1 for a, b in zip(before, after) if abs(a - b) > 25)
        return diff_count / len(before)

    def _is_select_all_checked(self) -> bool | None:
        """检测表头全选复选框是否已勾选（整块模板区域的深色像素占比）。

        旧实现只裁左侧 40%（15px），根本看不到框中央的对勾 → 始终 0.0%。
        2026-12-27 低分辨率实机：模板缩到 25×28 后，点击表头复选框首先只给
        它“焦点蓝框”——像素差异 4.0%（>3% 阈值）被误当“已全选”，实际 0 行
        被选中 → F9 打开的是单行折扣弹窗、而非批量确认框，随后确认逻辑又把
        弹窗自己的「确定」当批量确认按钮点了，把折扣率按 0 提交。
        真正勾选后整块深色(灰度<150)像素占比约 4%（未勾选 / 仅焦点为 0%），
        所以这里量整块；并复用已定位的 _checkbox_box（勾选后未勾选模板会
        失配，重新模板匹配要白等 3 秒）。
        """
        box = getattr(self, "_checkbox_box", None)
        if box is None:
            match = self._try_find_template("select_all", timeout=3.0)
            if not match.found or match.x is None or match.y is None or match.width is None or match.height is None:
                return None
            box = (int(match.x), int(match.y), int(match.width), int(match.height))
            self._checkbox_box = box
        try:
            from order_entry_bot.vision import screenshot_image
        except Exception:
            return None
        try:
            left, top, w, h = box
            image = screenshot_image(region=(left, top, w, h)).convert("L")
            pixels = list(image.getdata())
            if not pixels:
                return None
            dark_count = sum(1 for value in pixels if value < 150)
            dark_ratio = dark_count / len(pixels)
            self.logger.info("复选框深色占比: %.1f%%", dark_ratio * 100)
            return dark_ratio > 0.015
        except Exception as exc:
            self.logger.debug("复选框勾选状态检测失败: %s", exc)
            return None

    def select_all_items(self) -> None:
        self._activate_window()
        # 每单重新定位复选框（窗口/页面可能移动）；定位结果会在点击后复用
        self._checkbox_box = None
        # 先尝试判断是否已勾选（深色像素法），若已勾选则直接跳过
        already_checked = self._is_select_all_checked()
        if already_checked is True:
            self.logger.info("全选复选框已处于勾选状态，跳过点击")
            return
        # 记录点击前的复选框像素（作为"未勾选"基准）
        baseline = self._capture_checkbox_pixels()
        if baseline is None:
            # 无法截图，点击一次后放行
            self._click_node_or_point("select_all", "select_all", required=True)
            self.logger.info("复选框截图不可用，已点击全选，跳过校验")
            return
        baseline_pixels, _ = baseline
        # 每次尝试对点击坐标做微调，覆盖复选框可能的位置范围
        nudge_offsets = [(0, 0), (-4, 0), (4, 0), (-8, 0), (8, 0), (0, -4), (0, 4), (0, -8), (0, 8)]
        max_attempts = len(nudge_offsets)
        for attempt, (ndx, ndy) in enumerate(nudge_offsets):
            if self.should_stop and self.should_stop():
                raise POSDriverError("用户停止")
            self._click_node_or_point("select_all", "select_all", required=True, nudge_x=ndx, nudge_y=ndy)
            time.sleep(0.3)
            after = self._capture_checkbox_pixels()
            if after is None:
                self.logger.info("全选校验跳过 (尝试 %s/%s): 截图失败", attempt + 1, max_attempts)
                return
            after_pixels, _ = after
            diff_ratio = self._pixel_diff_ratio(baseline_pixels, after_pixels)
            # 判定成功条件：必须是真正出现对勾（深色占比>1.5%）。不能只看
            # 点击前后像素差：低分辨率下点完只是给复选框加了“焦点蓝框”，
            # 差异也有 4.0%，却一行都没选中（2026-12-27 14:14 实机）。
            is_checked = self._is_select_all_checked()
            self.logger.info(
                "全选校验 (尝试 %s/%s, 微调(%s,%s)): 整块复选框像素差异 %.1f%%, 对勾=%s",
                attempt + 1, max_attempts, ndx, ndy, diff_ratio * 100, is_checked,
            )
            if is_checked is True:
                self.logger.info(
                    "已点击商品列表全选并校验通过 (尝试 %s/%s, 微调(%s,%s)): 复选框对勾已出现",
                    attempt + 1, max_attempts, ndx, ndy,
                )
                return
            if diff_ratio > 0.03:
                self.logger.info(
                    "全选校验 (尝试 %s/%s): 像素有变化 %.1f%% 但未检测到对勾（可能是焦点框），继续微调点击",
                    attempt + 1, max_attempts, diff_ratio * 100,
                )
        raise POSDriverError(
            "全选商品失败：连续多次点击后复选框状态无变化。"
            "请检查 select_all 模板是否准确覆盖复选框，或在 POS 中手动全选后继续。"
        )

    # POS 提示"商品查不到"常见的文案片段
    _ITEM_NOT_FOUND_KEYWORDS = (
        "不存在",
        "无此商品",
        "无此货品",
        "未找到",
        "找不到",
        "查询不到",
        "无商品信息",
        "无效的商品",
        "商品无效",
    )

    def _detect_item_not_found(self) -> bool:
        """检测 POS 是否弹出"商品不存在/查不到"提示，检测到则按 ESC 关闭并返回 True。"""

        try:
            from order_entry_bot.ocr import read_lines
        except Exception:
            return False
        try:
            region = self._window_region()
            left = region[0] + int(region[2] * 0.15)
            top = region[1] + int(region[3] * 0.20)
            probe = (left, top, int(region[2] * 0.70), int(region[3] * 0.60))
            for line in read_lines(probe):
                if line.confidence < 0.5:
                    continue
                text = normalize_ocr_text(line.text)
                if any(keyword in text for keyword in self._ITEM_NOT_FOUND_KEYWORDS):
                    self.logger.info("检测到POS\"商品查不到\"提示: %r", line.text)
                    # 关闭提示框，避免阻塞后续订单的操作
                    self._press("esc")
                    return True
        except Exception as exc:
            self.logger.debug("商品查不到弹窗检测失败: %s", exc)
        return False

    def _items_ocr_has_barcode(self) -> bool:
        """OCR 扫描商品表格，判断是否还存在带长数字串（条码）的商品行。"""

        try:
            from order_entry_bot.ocr import read_lines
        except Exception:
            return False
        try:
            lines = self._item_table_data_lines(read_lines(self._items_ocr_region()))
            for line in lines:
                if line.confidence < 0.4:
                    continue
                if find_barcode_runs(line.text):
                    return True
        except Exception as exc:
            self.logger.debug("检测商品表格条码行失败: %s", exc)
        return False

    def _cart_has_items(self) -> bool:
        """判断当前单据是否已有商品：右下角总数量 > 0，或商品表格仍能读到条码行。"""

        qty = self._read_total_quantity_snapshot()
        if qty is not None and qty > 0:
            return True
        return self._items_ocr_has_barcode()

    def reset_order(self) -> None:
        """清空当前单据已录入的商品（全选 + Delete 键）。

        用于"条码查不到"等场景跳过订单后清理残留，避免污染下一单。
        若当前单据本就为空，则静默返回（空列表点全选会失败）。
        """

        self._activate_window()
        if not self._cart_has_items():
            self.logger.info("当前单据商品列表为空，无需清空")
            return
        self.select_all_items()
        self._press("delete")
        self._sleep()
        if self._items_ocr_has_barcode():
            raise POSDriverError(
                "清空购物车失败：全选+Delete 后商品表格仍检测到条码行，请人工核对POS"
            )
        self.logger.info("已清空当前单据商品行（全选+Delete）")

    def change_order_total(self, order: Order) -> None:
        self._activate_window()
        if self.config.use_total_discount_hotkey:
            self._press(self._normalize_hotkey(self.config.total_discount_hotkey))
            self.logger.info("已通过快捷键打开总额折扣: %s", self.config.total_discount_hotkey)
        else:
            self._click_node_or_point("total_discount", "total_discount", required=True)
        self._sleep()
        if order.item_count > 1:
            # 多商品全选后按 F9 会先弹"批量操作确认"提示框（问是否对选中X项统一改价）。
            # 模板来自演示视频，不同分辨率下常常匹配不上，优先用 OCR 扫描屏幕中央弹框
            # 是否出现"批量/选中 X 项/确认/确定/改价"等关键词；找到就按 Enter 确认。
            confirmed = False
            try:
                from order_entry_bot.ocr import read_lines as _rl_bd
                # 用与折扣弹框一致的紧凑弹框区域（批量提示框也在窗口上部中央），
                # 不再对整个「中央 60%×60%」做大区域 OCR。
                cx1, cy1, cw, ch = self._dialog_ocr_region()
                batch_keywords = ("批量", "选中", "项", "改价", "统一", "确认", "确定", "全部")
                found_any = False
                best_btn_cx: int | None = None
                best_btn_cy: int | None = None
                best_dialog_cx: int | None = None
                best_dialog_cy: int | None = None
                for line in _rl_bd((cx1, cy1, cw, ch)):
                    if line.confidence < 0.5:
                        continue
                    if any(k in line.text for k in batch_keywords):
                        found_any = True
                        best_dialog_cx = line.center_x
                        best_dialog_cy = line.center_y
                        self.logger.info(
                            "OCR识别到批量操作提示文本: %r cx=%s cy=%s conf=%.3f",
                            line.text, line.center_x, line.center_y, line.confidence,
                        )
                    # 同时记住"确认/确定"按钮的位置
                    if ("确认" in line.text or "确定" in line.text) and len(line.text) <= 6:
                        best_btn_cx = line.center_x
                        best_btn_cy = line.center_y
                if found_any:
                    # 弹框确定按钮的宽度通常是居中对齐：有就点，没有就按 Enter
                    if best_btn_cx is not None and best_btn_cy is not None:
                        require_visual_dependencies()
                        pyautogui.click(int(best_btn_cx), int(best_btn_cy))
                        self.logger.info(
                            "OCR已点击批量确认按钮: screen=(%s, %s)", best_btn_cx, best_btn_cy
                        )
                        confirmed = True
                    else:
                        self.logger.info("批量提示框已识别(文本=%r附近)，按Enter确认",
                                         best_dialog_cx)
                        self._press("enter")
                        confirmed = True
            except Exception as exc:
                self.logger.warning("批量提示框OCR回退不可用: %s", exc)
            if not confirmed:
                # OCR 没找到时再回退模板匹配（老逻辑）
                dialog = self._try_find_template("batch_discount_dialog", timeout=self.config.optional_node_timeout_seconds)
                if dialog.found:
                    confirmed = self._click_node_or_point(
                        "batch_discount_confirm",
                        "batch_discount_confirm",
                        required=False,
                        timeout=self.config.optional_node_timeout_seconds,
                    )
                    if confirmed:
                        self.logger.info("已确认多商品批量改折扣提示框（模板匹配）")
                    else:
                        self.logger.warning("已识别批量改折扣提示文本但未能点击确定按钮，继续查找改折扣弹框")
                else:
                    # 模板也没匹配：弹框可能"确定"按钮是默认焦点，按Enter尝试一次
                    self.logger.info("模板+OCR均未检测到批量改折扣提示框，Enter兜底尝试")
                    self._press("enter")
                    confirmed = True
            if confirmed:
                self._sleep()
            else:
                self.logger.info("未检测到多商品批量改折扣提示框，继续查找改折扣弹框")
        # 实机问题（2026-12-21 16:18）：点完批量提示的「确定」后只 sleep 了约
        # 0.45s，「修改总额折扣界面」还在渲染过渡中，special_price_radio 模板
        # 会在别处误命中（y=89, conf=0.918）。错误参考 y 让
        # _ocr_check_discount_input_present 的「距 radio 下方≥60px」判断把静态
        # 「特价：」行当成已出现的新输入标签 → 误判为已选中特价 → 不点 radio，
        # 直接把金额写进默认聚焦的「折扣率」输入框。必须先等弹框真正出现。
        if not self._wait_for_discount_dialog():
            raise POSDriverError("按总额折扣快捷键后未等到「修改总额折扣界面」弹框，已中止本单")
        # 每一单都重新确定「特价」单选行的纵向位置，不再沿用上一单的点击坐标
        # （POS 窗口被移动/缩放后旧坐标会让 "是否已选中" 的判断失准）。
        self._refresh_special_radio_reference()
        # ---------- 选中"特价"单选按钮 ----------
        self._select_special_price_radio()
        # ---------- 折扣弹框上 输入金额 + 点击确定 ----------
        # 填入金额有三条路径，依次尝试，任一条通过金额强校验即成功：
        #   1) 依赖"选中 radio 后输入框自动聚焦"，直接逐字输入（现有主路径，最快）；
        #   2) OCR 定位"特价："标签右侧的输入框，点进去再输入（绕开坐标偏移）；
        #   3) 键盘 Tab 循环填充（完全绕开鼠标）。
        # 这样即使主路径因为焦点/坐标问题没生效，也有两条兜底能救回来，
        # 而不是像原实现那样直接抛"改价失败"终止整批。
        amount_text = format_money(order.total_received)
        fill_attempts = (
            ("自动聚焦直接输入", self._fill_discount_amount_autofocus),
            ("OCR定位输入框后输入", self._fill_discount_amount_via_ocr_input),
            ("键盘Tab循环填充", self._fill_discount_amount_via_keyboard),
        )
        last_error: Exception | None = None
        for attempt_index, (attempt_name, fill) in enumerate(fill_attempts):
            if attempt_index > 0 and not self._dialog_still_open():
                # 弹框已经关掉了：说明上一次尝试其实已经提交（只是金额校验没过）。
                # 此时没有"输入框"可填，继续按 Tab/点击反而会误操作收银主界面。
                self.logger.warning("折扣弹框已关闭，不再尝试后续填入路径（%s）", attempt_name)
                break
            try:
                if not fill(amount_text, order.total_received):
                    self.logger.info("填入路径「%s」未能定位/确认输入，尝试下一条", attempt_name)
                    continue
            except Exception as exc:
                self.logger.warning("填入路径「%s」执行异常: %s", attempt_name, exc)
                continue
            try:
                self._verify_total_discount_applied(order)
            except POSDriverError as exc:
                last_error = exc
                self.logger.warning("填入路径「%s」后金额强校验未通过: %s", attempt_name, exc)
                continue
            self.logger.info("已设置订单总金额为特价 %s（填入路径：%s）", amount_text, attempt_name)
            return
        detail = f"（最后一次错误: {last_error}）" if last_error else ""
        raise POSDriverError(
            "F9折扣弹框改价失败："
            + "、".join(name for name, _ in fill_attempts)
            + " 三条路径都未能让收银区显示期望金额，已中止批次"
            + detail
        )

    def _fill_discount_amount_autofocus(self, amount_text: str, expected: Decimal) -> bool:
        """填入路径 1：依赖"选中特价 radio 后输入框自动聚焦"，直接逐字输入。

        不使用 Ctrl+A（POS 不支持）、不使用 Tab 循环（会把焦点移走）；
        用逐字输入而非剪贴板粘贴，避免 POS 不支持 Ctrl+V。
        """

        if pyautogui is None:
            raise POSDriverError("pyautogui 不可用")
        self.logger.info("特价输入框已自动聚焦，直接输入金额: %s", amount_text)
        pyautogui.write(amount_text, interval=0.01)
        self._sleep()
        self._press("enter")
        self._sleep()
        self._confirm_discount_dialog()
        return True

    def _fill_discount_amount_via_ocr_input(self, amount_text: str, expected: Decimal) -> bool:
        """填入路径 2：用 OCR 定位"特价："标签右侧的输入框，点进去再输入。

        这条路径专门解决"自动聚焦不成立 / 输入框坐标有偏移"导致的改价失败。
        返回 False 表示无法定位输入框（应由调用方换下一条路径）。
        """

        position = self._ocr_locate_discount_input(self._last_radio_cy)
        if position is None:
            return False
        if pyautogui is None:
            raise POSDriverError("pyautogui 不可用")
        x, y = position
        self.logger.info("OCR 定位到折扣金额输入框，点击后输入: screen=(%s, %s)", x, y)
        pyautogui.click(int(x), int(y))
        self._sleep()
        pyautogui.write(amount_text, interval=0.01)
        self._sleep()
        self._press("enter")
        self._sleep()
        self._confirm_discount_dialog()
        return True

    def _fill_discount_amount_via_keyboard(self, amount_text: str, expected: Decimal) -> bool:
        """填入路径 3：键盘 Tab 循环填充（完全绕开鼠标坐标）。

        ``_try_keyboard_fill_discount_amount`` 内部已用 OCR 自校验是否真的填进去了。
        """

        filled = self._try_keyboard_fill_discount_amount(amount_text, expected)
        if filled:
            self._confirm_discount_dialog()
        return filled

    def _dialog_has_special_price_input(self, ref_candidate_y: int | None = None) -> bool:
        """判断折扣弹框里是否已经出现"特价："输入标签（等价于 radio 已被选中）。

        复用既有的 ``_ocr_check_discount_input_present``：它强制要求该标签行位于
        radio 行**下方至少 60px**，避免把 radio 本行的静态文字"特价"误判成输入标签
        （那会导致"以为选中了其实没选中"的假阳性）。
        """

        try:
            return self._ocr_check_discount_input_present(
                expected_label_hint="特价",
                ref_candidate_y=ref_candidate_y,
            )
        except Exception as exc:
            self.logger.debug("检测特价输入标签失败: %s", exc)
            return False

    def _refresh_special_radio_reference(self) -> None:
        """用当前窗口的实时画面刷新「特价」单选行的纵向参考位置。

        旧实现把上一单点击 radio 的 y 坐标留作下一单的参考。只要 POS 窗口被
        移动/缩放过，这个旧坐标就不再对应当前弹框里的 radio 行，
        ``_ocr_check_discount_input_present`` 的「距 radio 下方 60px 以上」判断
        会得出错误的"已选中/未选中"结论。每单在选中 radio 之前重新取一次
        （模板命中优先，其次用配置的相对坐标），彻底避免跨单的陈旧状态。
        """

        # 先用 OCR 找弹框里静态的「特价：」标签行：它和 radio 圆圈在同一行，
        # 是当前画面的真实位置。模板匹配在弹框刚打开时的过渡帧可能误命中
        # 别处（实测 y=89 / conf=0.918），不能无条件采信。
        # 弹框刚弹出/淡入的过渡帧里 OCR 偶尔会把标题残影认成一条 y=93 的
        # 「特价：」行；模板匹配也会在别处误命中（y=89）。实测真正的特价行
        # 在窗口高度约 27% 处（1174 高窗口 y≈313），所以只接受
        # 15%~45% 范围内的参考 y，并重试等待画面稳定。
        for _attempt in range(3):
            label_y = self._ocr_special_price_label_y()
            if self._special_radio_y_is_plausible(label_y):
                self._last_radio_cy = int(label_y)
                self.logger.info("特价单选参考行: OCR标签 y=%s", self._last_radio_cy)
                return
            if label_y is not None:
                self.logger.info(
                    "特价单选参考行: OCR标签 y=%s 不在合理范围（可能弹框仍在动画），重试",
                    label_y,
                )
            time.sleep(0.25)
        match = self._match_window_templates(["special_price_radio"]).get("special_price_radio")
        if (
            match is not None
            and match.found
            and match.center is not None
            and self._special_radio_y_is_plausible(match.center[1])
        ):
            self._last_radio_cy = int(match.center[1])
            self.logger.info("特价单选参考行: 模板命中 y=%s (confidence=%.3f)", self._last_radio_cy, match.confidence)
            return
        point = self.config.points.get("special_price_radio")
        if point is not None:
            _, y = scaled_point_in_region(point, self._window_region())
            self._last_radio_cy = int(y)
            self.logger.info("特价单选模板未命中，参考行取配置坐标 y=%s", self._last_radio_cy)
            return
        self._last_radio_cy = None
        self.logger.warning("无法确定特价单选的参考行（模板与配置坐标都不可用）")

    def _special_radio_y_is_plausible(self, y: int | float | None) -> bool:
        """特价单选行是否落在弹框中部的合理纵向区间（15%~45% 窗高）。"""
        if y is None:
            return False
        try:
            _, wt, _, wh = self._window_region()
            return wt + int(wh * 0.15) <= float(y) <= wt + int(wh * 0.45)
        except Exception:
            return True

    def _ocr_special_price_label_y(self) -> int | None:
        """OCR 定位折扣弹框里静态的「特价：」标签行中心 y（与 radio 同一行）。"""
        try:
            from order_entry_bot.ocr import read_lines
        except Exception:
            return None
        try:
            for line in read_lines(self._dialog_ocr_region()):
                if line.confidence < 0.45:
                    continue
                text = line.text.replace(" ", "")
                if "特价" in text and ("：" in text or ":" in text) and "￥" not in text and "¥" not in text:
                    return int(line.center_y)
        except Exception as exc:
            self.logger.debug("OCR 定位特价标签行失败: %s", exc)
        return None

    def _select_special_price_radio(self) -> None:
        """选中 F9 折扣弹框中的"特价"单选按钮。

        关键修复（原实现"大概率选不上"）：
        原逻辑用"点击坐标处 6x6 像素块是否变深"来判定选中态，非常脆弱——
        点击点偏几像素就采到空白；选中态若是浅色/描边样式，灰度永远过不了 160 的阈值。
        一旦误判成"未选中"，循环就会**再点一次**，把刚刚已经选中的 radio 又点掉，
        来回 5 次后必然抛"未能选中'特价'单选按钮"。这就是"无法切换到特价"的直接成因。

        现在的做法：
          1) 点击前先判断是否已处于选中态（弹框已出现"特价："输入标签），已选中就不再点击；
          2) 点击后用**多信号联合判定**（圆心像素填充 OR 弹框出现"特价："输入标签），
             任一命中即认定选中，避免单一脆弱探针产生假阴性；
          3) 只有明确失败才做坐标微调重试，不会"越点越坏"；
          4) 全部尝试失败后再给一次宽限复检，仍未出现输入标签才抛错。
        """

        if self._last_radio_cy is None:
            self._refresh_special_radio_reference()
        nudge_deltas = [(0, 0), (-8, 0), (+8, 0), (0, -4), (0, 4)]

        # 1) 是否已选中只看 radio 圆心像素：模板定位到圆心 → 像素探针。
        #    不再先跑两次 OCR 的 _dialog_has_special_price_input（实测单次
        #    0.4~0.7s，2次+0.3s间隔共约1.4s/单），也不会再有“静态的特价：
        #    标签被误判为已出现输入标签”的假阳性（2026-12-21 16:18 事故）。
        #    圆心已填充才允许跳过点击。
        match = self._try_find_template("special_price_radio", timeout=1.0)
        if match.found and match.center is not None:
            dx, dy = self._node_click_offset("special_price_radio", match)
            if self._is_radio_filled(
                int(match.center[0] + dx), int(match.center[1] + dy)
            ):
                self.logger.info("折扣弹框中\"特价\"已处于选中态（圆心已填充），跳过点击")
                return

        for attempt_i, (ndx, ndy) in enumerate(nudge_deltas):
            if self.should_stop and self.should_stop():
                raise POSDriverError("用户停止")
            clicked = self._try_click_special_radio_with_nudge(ndx, ndy, attempt_i)
            click_x, click_y = clicked.screen_x, clicked.screen_y
            if not clicked.clicked or click_x is None or click_y is None:
                self.logger.info(
                    "特价单选第 %s/%s 次未产生有效点击，微调坐标(%s,%s)后重试",
                    attempt_i + 1, len(nudge_deltas), ndx, ndy,
                )
                continue
            self._remember_last_click("special_price_radio", click_x, click_y)

            # 2) 多信号联合判定：像素填充 或 弹框出现"特价："输入标签
            if self._is_radio_filled(click_x, click_y):
                self.logger.info("特价单选校验通过 (尝试 %s/%s): radio 圆心已填充", attempt_i + 1, len(nudge_deltas))
                return
            if self._dialog_has_special_price_input(click_y):
                self.logger.info(
                    "特价单选校验通过 (尝试 %s/%s): 弹框已出现\"特价：\"输入标签（像素探针未命中，以 OCR 为准）",
                    attempt_i + 1, len(nudge_deltas),
                )
                return
            self.logger.info(
                "特价单选第 %s/%s 次校验未通过，微调坐标(%s,%s)后重试",
                attempt_i + 1, len(nudge_deltas), ndx, ndy,
            )

        # 3) 宽限复检：像素探针可能全程读不准，但 OCR 已经能证明输入标签出现
        time.sleep(0.3)
        if self._dialog_has_special_price_input(self._last_radio_cy):
            self.logger.warning(
                "特价单选：像素探针全程未命中，但弹框已出现\"特价：\"输入标签，按已选中继续"
            )
            return
        raise POSDriverError(
            f"F9折扣弹框中未能选中'特价'单选按钮（{len(nudge_deltas)}次点击后，像素探针与OCR均未确认选中）。"
            "请检查 special_price_radio 模板是否准确覆盖'特价'圆圈，或手工更换更清晰的模板截图。"
        )

    def _confirm_discount_dialog(self) -> None:
        """点击折扣弹框的"确认/确定"按钮（优先 OCR 定位，其次模板/坐标）。

        性能要点：模板兜底只等 ``discount_confirm_timeout_seconds``（默认 0.8s）。
        旧实现用的是 ``default_timeout_seconds``（10s）——如果按下回车时弹框
        已经提交并关闭，这里还要对着收银页面白等满 10 秒才去校验金额，这就是
        「改完订单总额之后校验时间太长」的最大来源。

        安全性：OCR 和模板都没找到按钮时，先确认弹框是否还开着。弹框已关闭
        就直接返回（交给金额强校验收尾）；只有确认弹框还开着才按坐标兜底，
        避免对着已经关闭的弹框位置盲点收银主界面。
        """

        # 回车提交后弹框通常立刻就关了。先用一次单模板匹配看「折扣确定」是否
        # 还在：不在 → 再用一次 OCR 确认已关闭就直接返回。旧路径即使已关闭
        # 也要先 OCR 找按钮（≈0.9s）→ 模板等满 0.8s → OCR 判断关闭（≈0.8s）。
        if not self._discount_dialog_template_visible():
            if not self._dialog_still_open():
                self.logger.info("折扣弹框已关闭（回车可能已提交），无需再点确定按钮")
                return

        confirm_pos = self._ocr_locate_dialog_button(("确认", "确定"))
        if confirm_pos is not None:
            require_visual_dependencies()
            x, y = confirm_pos
            pyautogui.click(int(x), int(y))
            self.logger.info("OCR定位折扣确定按钮并点击: screen=(%s, %s)", x, y)
            self._sleep()
            return

        template_match = self._try_find_template(
            "discount_confirm", timeout=self.config.discount_confirm_timeout_seconds
        )
        if template_match.found and template_match.center is not None:
            dx, dy = self._node_click_offset("discount_confirm", template_match)
            center_x, center_y = template_match.center
            require_visual_dependencies()
            pyautogui.click(int(center_x + dx), int(center_y + dy))
            self.logger.info(
                "模板定位折扣确定按钮并点击: screen=(%s, %s) confidence=%.3f",
                center_x + dx, center_y + dy, template_match.confidence,
            )
            self._sleep()
            return

        if not self._dialog_still_open():
            self.logger.info("折扣弹框已关闭（回车可能已提交），无需再点确定按钮")
            return

        point = self.config.points.get("discount_confirm")
        if point is not None:
            try:
                x, y = self._click_point(point)
                self.logger.warning("折扣确定按钮模板未识别，已使用 POS 窗口坐标兜底: x=%s, y=%s", x, y)
                return
            except Exception as exc:
                self.logger.warning("折扣确定按钮坐标兜底失败: %s", exc)
        self.logger.warning("未能定位折扣确定按钮（弹框仍开着），交由金额强校验收尾")

    # 折扣弹框上的特征标签：只要能 OCR 到其中之一，就说明弹框还开着。
    # 用"文字"而不是"模板是否命中"做判据——模板在不同分辨率下经常匹配不上，
    # 但文字一定能读到，因此更可靠。
    _DISCOUNT_DIALOG_SIGNS = ("特价", "应付金额", "优惠金额", "折扣比例", "整单折扣", "应收金额")

    def _dialog_still_open(self) -> bool:
        """OCR 扫描弹框中心区域，判断 F9 折扣弹框是否仍然开着。"""

        try:
            from order_entry_bot.ocr import read_lines
        except Exception:
            return False
        try:
            for line in read_lines(self._dialog_ocr_region()):
                if line.confidence < 0.5:
                    continue
                if any(sign in line.text for sign in self._DISCOUNT_DIALOG_SIGNS):
                    self.logger.info(
                        "检测到折扣弹框仍开着: 文本=%r cx=%s cy=%s conf=%.3f",
                        line.text, line.center_x, line.center_y, line.confidence,
                    )
                    return True
        except Exception as exc:
            self.logger.debug("弹框关闭检测异常: %s", exc)
        return False

    def _wait_for_discount_dialog(self, timeout: float = 4.0) -> bool:
        """轮询等待 F9「修改总额折扣界面」弹框真正出现（最多 timeout 秒）。

        只在刚点完「批量提示确认」后稍等一次 sleep 不够：弹框动画期间画面
        里还没有弹框，special_price_radio 模板可能误命中其它区域，导致后续
        「特价是否已选中」的判断错误（进而把金额写进折扣率输入框）。
        """
        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if self._dialog_still_open():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.15)

    def _wait_for_dialog_closed(self, timeout: float) -> bool:
        """轮询等待折扣弹框关闭，返回 True 表示已确认关闭。

        原实现是无条件 ``time.sleep(2.0)``——不管弹框早就关了还是没关，都白等满 2 秒。
        改成 0.2s 步长轮询后，正常情况下第一次检测就能返回（约省 1.8 秒/单）。
        """

        deadline = time.monotonic() + max(0.0, timeout)
        while True:
            if not self._dialog_still_open():
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)

    def _verify_total_discount_applied(self, order: Order, window_closed_timeout: float | None = None) -> None:
        """F9 折扣弹框点击"确定"后，强校验底部收银金额是否已更新为期望总额。

        直接轮询底部金额区域（小区域 OCR）：读到期望金额立即返回；金额尚未
        刷新就隔一小段时间再读，直到 ``discount_verify_timeout_seconds`` 用完。

        相比旧实现（先对整块弹框区域 OCR 判断是否关闭 → 再等 order_total_amount
        模板最多 2 秒 → 最后只校验一次金额）：
          * 成功路径通常只需一次小区域 OCR（约 0.3~0.5s）；
          * 金额刷新慢时不会立刻误报失败，而是在超时内继续轮询；
          * 超时后区分「弹框还开着」和「弹框已关但金额不对」，给对应的报错。

        ``window_closed_timeout`` 仅保留给旧调用方：不传时使用
        ``discount_verify_timeout_seconds``。
        """

        expected = order.total_received
        timeout = (
            self.config.discount_verify_timeout_seconds
            if window_closed_timeout is None
            else float(window_closed_timeout)
        )
        timeout = max(0.0, timeout)
        if not self.config.amount_verify_with_ocr:
            # 未启用金额 OCR 时退回旧逻辑：只等弹框关闭
            if not self._wait_for_dialog_closed(timeout):
                self._press("esc")
                self._sleep()
                raise POSDriverError(
                    "F9折扣弹框未正常关闭（改价确定按钮可能点错/未生效），"
                    "已按ESC尝试关闭。本次订单中止，请检查特价单选、输入位置、确定按钮是否匹配。"
                )
            return

        # 只用一次快速模板匹配来定位金额区域（不再等待模板超时）。
        # 找不到就用配置的 order_total_amount 相对坐标兜底（_amount_ocr_region 内处理）。
        match = self._match_window_templates(["order_total_amount"]).get(
            "order_total_amount", MatchResult(name="order_total_amount", found=False, message="未匹配")
        )
        if not match.found and "order_total_amount" not in self.config.points:
            raise POSDriverError(
                "改价后无法定位底部金额校验区域，缺少 order_total_amount 模板/坐标。"
                "为避免错误提交，已中止批次。"
            )

        verify_started = time.monotonic()
        deadline = verify_started + timeout
        attempts = 0
        last_ok = False
        last_amounts: list[Decimal] = []
        last_lines: list[str] = []
        while True:
            attempts += 1
            last_ok, last_amounts, last_lines = self._scan_amount_for_expected(order, match)
            if last_ok and not self._discount_dialog_template_visible():
                self.logger.info(
                    "改价强校验通过（第 %s 次轮询，用时约 %.2fs）: 收银区已显示期望金额 %s"
                    "（扫描到金额=%s）",
                    attempts,
                    time.monotonic() - verify_started,
                    format_money(expected),
                    [str(a) for a in last_amounts],
                )
                return
            if last_ok:
                # 金额已对上，但“确定”按钮的模板还看得见：弹框可能还在关闭动画/
                # 还没真正提交。此时不能直接通过（尤其当订单原价恰好等于目标金额
                # 时，弹框背后的旧金额也会被读到），继续轮询等它消失。
                self.logger.info("金额已匹配但折扣确定按钮模板仍可见（弹框可能尚未关闭），继续等待…")
            if time.monotonic() >= deadline:
                break
            time.sleep(max(0.02, float(self.config.discount_verify_poll_seconds)))

        self.logger.info(
            "改价强校验: 轮询 %s 次（%.1fs）仍未匹配，OCR行数=%s, 扫描到金额=%s, 期望特价=%s",
            attempts, timeout, len(last_lines), [str(a) for a in last_amounts], format_money(expected),
        )
        if last_lines:
            self.logger.debug("改价强校验 OCR 原始行: %s", last_lines)
        dialog_open = self._dialog_still_open()
        if last_ok and not dialog_open:
            # 模板提示弹框还在，但 OCR 确认弹框已关闭且金额已匹配 → 可以接受
            self.logger.info(
                "改价强校验通过：金额已匹配且 OCR 确认折扣弹框已关闭（%s）", format_money(expected)
            )
            return
        if dialog_open:
            self._press("esc")
            self._sleep()
            raise POSDriverError(
                "F9折扣弹框未正常关闭（改价确定按钮可能点错/未生效），"
                "已按ESC尝试关闭。本次订单中止，请检查特价单选、输入位置、确定按钮是否匹配。"
            )
        raise POSDriverError(
            f"改价后金额强校验失败：{timeout:.1f}s 内轮询 {attempts} 次，收银区扫描到的金额 "
            f"{[str(a) for a in last_amounts]} 中未找到期望特价 {format_money(expected)}。"
            "改价可能未生效，或收银区刷新超时，已中止本次订单。"
        )

    def _discount_dialog_template_visible(self) -> bool:
        """快速模板判断 F9 折扣弹框的“确定”按钮是否还在画面上。

        OCR 判断「弹框是否还开着」要扫一大块文字（0.5~1.5s）。在金额刚对上的
        成功路径上，用一张截图 + ``discount_confirm`` 单模板匹配（约 0.1s）先做
        快速确认；模板若提示还在，则继续轮询而不是立刻通过。模板不可靠时最终
        仍由 OCR（``_dialog_still_open``）做兜底判断。
        """

        match = self._match_window_templates(["discount_confirm"]).get("discount_confirm")
        return bool(match and match.found)

    def _scan_amount_for_expected(
        self, order: Order, amount_match: MatchResult
    ) -> tuple[bool, list[Decimal], list[str]]:
        """扫描一次收银底部金额区域。

        不纠结标签归属（应收/实收/原金额等），只要 OCR 读到的金额里存在与
        ``order.total_received`` 相等的值即通过。
        返回 ``(是否匹配, 扫描到的金额列表, OCR 原始文本行)``。
        """

        try:
            from order_entry_bot.ocr import read_lines
        except Exception as exc:
            raise POSDriverError(
                f"改价后金额强校验失败：OCR不可用({exc})，无法确认改价是否生效，为安全中止批次"
            )
        expected = order.total_received
        tolerance = Decimal("0.01")
        region = self._amount_ocr_region(amount_match)
        all_amounts: list[Decimal] = []
        all_lines: list[str] = []
        try:
            lines = read_lines(region)
        except Exception as exc:
            raise POSDriverError(
                f"改价后金额强校验失败：金额区域 OCR 异常({exc})，无法确认改价是否生效，为安全中止批次"
            )
        for line in lines:
            if line.confidence < self.config.ocr_min_confidence:
                continue
            all_lines.append(line.text)
            for amount in parse_money(line.text):
                if amount not in all_amounts:
                    all_amounts.append(amount)
        ok = any(abs(amount - expected) <= tolerance for amount in all_amounts)
        return ok, all_amounts, all_lines

    def checkout(self, order: Order) -> bool:
        self._activate_window()
        if self.config.pre_checkout_verify:
            self._verify_before_checkout(order)
        if self.config.use_checkout_hotkey:
            self._notify_progress(
                f"按下 {self.config.checkout_hotkey.upper()} 预提交订单：打开收银界面（订单 {order.order_no}）"
            )
            self._press(self._normalize_hotkey(self.config.checkout_hotkey))
            self.logger.info("已通过快捷键触发收银: %s", self.config.checkout_hotkey)
        else:
            self._notify_progress(
                f"点击「收银」按钮预提交订单：打开收银界面（订单 {order.order_no}）"
            )
            self._click_node_or_point("checkout", None, required=True)
        self._sleep()
        # VIP 绑定页面预计在此出现，但在繁忙机器上可能显示较慢。
        # 先检测其模板，避免在弹窗未出现时将 ESC 发送到收银页面本身。
        if self._dialog_present("member_cancel"):
            self._press("esc")
            self.logger.info("已识别VIP绑定页面并按ESC取消")
        else:
            self._press("esc")
            self.logger.info("未识别VIP绑定页面，已按ESC兜底取消（若页面未弹出该按键落在收银页，无破坏性影响）")
        # VIP取消后，POS需要时间弹出结算确认框。等2秒确保确认框已渲染，否则回车会丢失。
        time.sleep(2.0)
        self._notify_progress(
            f"首次回车：确认支付（订单 {order.order_no}，应收 {format_money(order.total_received)}）"
        )
        self._press("enter")
        self.logger.info("已第一次回车提交订单: %s", order.order_no)
        if not order.requires_print:
            self.logger.info("订单 %s 实收为0，跳过小票打印", order.order_no)
            if self.config.cancel_print_dialog:
                self._ensure_cashier_ready_after_checkout(order)
            return False
        # 提单后仍需间隔一段时间按第二次回车（即使 POS 没有开启自动打印，
        # 这第二次回车仍是完成/确认当前结算所必需的）。区别只在于：
        # print_after_checkout=False 时不会再弹打印/另存为窗口，直接等收银页就绪。
        time.sleep(self.config.print_key_delay_seconds)
        self._notify_progress(f"第二次回车：最终结单（订单 {order.order_no}）")
        self._press("enter")
        if self.config.print_after_checkout:
            self.logger.info("已第二次回车触发小票打印: %s", order.order_no)
        else:
            self.logger.info("已第二次回车确认订单（POS 未开启自动打印）: %s", order.order_no)
        if self.config.cancel_print_dialog:
            if self.config.print_after_checkout:
                self._dismiss_print_dialog(order)
            else:
                self.logger.info("print_after_checkout=False：跳过打印/另存为窗口轮询")
            # 取消打印框之后，POS 还要切回空白收银页（收银确认框 / 另存为对话框
            # 可能还在）。以前是直接 return，下一单的 prepare_cashier 用一次短
            # 模板检查去撞这个过渡态，经常报「未停留在收银页面」——这就是
            # 「录完一单之后识别出问题」的主要来源。现在等页面真正恢复再继续。
            self._ensure_cashier_ready_after_checkout(
                order, check_print_windows=self.config.print_after_checkout
            )
        return self.config.print_after_checkout

    def _print_dialog_windows(self) -> list:
        """按窗口标题查找 Windows 的打印 /「打印输出另存为」等对话框窗口。"""

        try:
            hwnd = int(getattr(self.window, "_hWnd", 0) or 0)
            return find_windows_by_title_keywords(
                self.config.print_dialog_title_keywords,
                exclude_hwnds={hwnd} if hwnd else (),
                exclude_pids={os.getpid()},
            )
        except Exception as exc:
            self.logger.debug("按窗口标题查找打印对话框失败: %s", exc)
            return []

    def _windows_print_dialog_present(self) -> bool:
        """是否检测到 Windows 的打印 /「打印输出另存为」等对话框窗口。"""

        windows = self._print_dialog_windows()
        for window in windows:
            self.logger.debug(
                "检测到打印/另存为窗口: title=%r hwnd=%s pid=%s",
                window.title, window.hwnd, window.pid,
            )
        return bool(windows)

    def _template_dialog_present(self, template_name: str) -> bool:
        """单次截图 + 单模板匹配（不轮询等待）。"""

        match = self._match_window_templates([template_name]).get(template_name)
        return bool(match and match.found)

    def _dismiss_print_dialog(self, order: Order) -> None:
        """轮询等待打印/另存为对话框出现并按 ESC 取消，而不是固定 sleep 后盲按。

        旧的固定等待（dialog_detect_timeout_seconds）在慢机器上会过早按 ESC：
        对话框稍后才弹出来，就会残留在屏幕上挡住下一单的所有识别。这里改为：
          * 轮询「Windows 打印/另存为窗口标题」和旧版 ``print_dialog`` 模板；
          * 一旦出现就按 ESC，并继续轮询确认它确实消失；
          * 若期间 POS 已回到空白收银页，说明这一单已经完成，直接结束；
          * 等待超时仍未发现对话框时，仍保留一次 ESC 兜底（与旧行为一致）。
        """

        wait_seconds = max(0.0, float(self.config.print_dialog_wait_seconds))
        poll_seconds = max(0.05, min(float(self.config.print_dialog_poll_seconds), 1.0))
        deadline = time.monotonic() + wait_seconds
        dialog_seen = False
        seen_by_title = False
        while True:
            seen_by_title = self._windows_print_dialog_present()
            if seen_by_title or self._template_dialog_present("print_dialog"):
                dialog_seen = True
                break
            if self._is_cashier_page_clean():
                # 已经回到空白收银页：没有打印框要取消，直接进入就绪确认
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(poll_seconds)

        if not dialog_seen:
            # 兼容旧流程：识别不到打印框时也盲按一次 ESC。
            self._press("esc")
            self.logger.info(
                "未检测到打印/另存为对话框或已回到收银页，已按 ESC 兜底: %s", order.order_no
            )
            return

        self.logger.info(
            "已识别打印/另存为对话框（%s）并按 ESC 取消: %s",
            "Windows 窗口标题" if seen_by_title else "print_dialog 模板",
            order.order_no,
        )
        self._press("esc")
        close_deadline = time.monotonic() + max(0.5, float(self.config.post_checkout_ready_timeout_seconds))
        while time.monotonic() < close_deadline:
            if not self._windows_print_dialog_present() and not self._template_dialog_present("print_dialog"):
                return
            time.sleep(poll_seconds)
        self.logger.warning("按 ESC 后打印/另存为对话框仍未消失: %s", order.order_no)

    def _is_cashier_page_clean(self) -> bool:
        """当前画面是否是干净的空白收银页（所有必备节点都在）。"""

        try:
            snapshots = self.inspect_cashier_nodes()
        except Exception as exc:
            self.logger.debug("检查收银页是否就绪失败: %s", exc)
            return False
        return bool(snapshots) and all(snapshot.found for snapshot in snapshots)

    def _wait_for_cashier_ready(self, timeout: float, check_print_windows: bool = True) -> bool:
        """轮询等待 POS 回到收银页，超时返回 False。

        等待期间如果又冒出「打印/另存为」窗口（例如打印框在 ESC 之后才出现），
        会再按一次 ESC 把它关掉，而不是干等到超时。
        ``check_print_windows=False`` 用于 POS 未开启自动打印的场景：跳过
        打印窗口的枚举/ESC，只检查收银页是否就绪。
        """

        timeout = max(0.0, float(timeout))
        poll_seconds = max(0.05, min(float(self.config.cashier_ready_poll_seconds), 0.5))
        deadline = time.monotonic() + timeout
        dismissed_hwnds: set[int] = set()
        last_dismiss_at = 0.0
        while True:
            if self._is_cashier_page_clean():
                return True
            if check_print_windows:
                windows = self._print_dialog_windows()
                new_windows = [window for window in windows if window.hwnd not in dismissed_hwnds]
                if new_windows and (time.monotonic() - last_dismiss_at) >= 0.5:
                    self.logger.info(
                        "等待收银页就绪时仍检测到打印/另存为窗口（title=%r），按 ESC 取消",
                        new_windows[0].title,
                    )
                    self._press("esc")
                    dismissed_hwnds.update(window.hwnd for window in new_windows)
                    last_dismiss_at = time.monotonic()
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll_seconds)

    def _ensure_cashier_ready_after_checkout(self, order: Order, check_print_windows: bool = True) -> None:
        """收银（并取消打印框）后，确认 POS 已回到空白收银页。

        这一步是「录完一单之后」识别失败的防线：等页面真正恢复后再返回，
        下一单的 prepare_cashier 看到的就是稳定画面。等待超时则直接抛错，
        避免把还没确认完成的订单记成成功、把错误推迟到下一单。
        """

        timeout = max(0.0, float(self.config.post_checkout_ready_timeout_seconds))
        if self._wait_for_cashier_ready(timeout, check_print_windows=check_print_windows):
            self.logger.info("订单 %s 收银完成，POS 已回到空白收银页", order.order_no)
            return
        raise POSDriverError(
            f"订单 {order.order_no} 收银后 {timeout:.1f}s 内 POS 未回到可录单的收银页面"
            "（可能仍停留在收银确认 / 打印 / 另存为对话框，或页面未刷新）。"
            "为避免重复开单，已中止批次；请人工确认该单是否已完成后再决定是否重试。"
        )

    def close(self) -> None:
        self.window = None

    def _enter_item_once(self, barcode: str) -> None:
        self._click_node_or_point("barcode_input", "barcode_input", required=True)
        self._paste_text(barcode)
        self._press("enter")
        self.logger.info("已输入商品SKU/条码并回车: %s", barcode)

    def _wait_for_item_added(
        self,
        barcode: str,
        before_signature: str | None,
        before_total_quantity: int | None = None,
        expected_total_delta: int = 1,
        expected_barcode_suffix: str | None = None,
        barcode_already_present: bool = False,
        allow_row_template: bool = False,
    ) -> None:
        """回车后等待商品进入待售列表。4 条正向判定通道，任意一条命中即成功。

        通道（越靠前越可信）：
        1) 总数量面板 增量匹配：before_total_quantity + expected_total_delta
        2) OCR 扫商品表格：出现与当前期望条码一致的长数字串（或其后缀子串）——
           仅当该条码本轮之前不在表格里时才启用（重复录入同一条码时会跳过，
           因为条码本来就一直在列表里，不能证明「刚刚加了一条」）
        3) 图片签名变化：商品表格区域（不含顶部时间/日期）的哈希与 before_signature 不同
        4) 模板匹配命中：item_list_row 模板在商品表格中可见 ——
           仅当「回车前列表还没有商品行」时才启用（列表已有行时模板恒命中，
           这是旧实现里第二个及以后商品「秒判成功」的假阳性来源）

        另有两条"查不到"判定：
        - POS 中央弹窗出现"不存在/无此商品/未找到"等关键词 → 立即判定；
        - 整个等待窗口内所有通道均未命中 → 判定为条码查不到/未加入。

        两种"查不到"都抛 ItemLookupError，由 workflow 归为 ITEM_NOT_FOUND：
        跳过该订单、清理购物车，并继续处理后续订单（不再中止整批）。
        """
        # 超时：配置值最小 2.5s（伯俊查库有时 >1s），用户调大就用用户的
        wait_seconds = max(self.config.item_lookup_wait_seconds, 2.5)
        deadline = time.monotonic() + wait_seconds
        poll_interval = min(max(self.config.step_delay_seconds, 0.08), 0.2)
        last_signature = before_signature
        last_qty = before_total_quantity
        first_seen_empty = before_signature is None and before_total_quantity in (None, 0)
        barcode_suffix = expected_barcode_suffix or (barcode[-8:] if len(barcode) >= 8 else barcode)

        def _check_qty_delta() -> bool:
            if before_total_quantity is None:
                return False
            cur = self._read_total_quantity_snapshot()
            if cur is None:
                return False
            nonlocal last_qty
            last_qty = cur
            if cur >= before_total_quantity + expected_total_delta:
                self.logger.info(
                    "总数量面板递增检测通过: before=%s after=%s 期望+=%s 商品=%s",
                    before_total_quantity, cur, expected_total_delta, barcode,
                )
                return True
            return False

        def _check_ocr_barcode() -> bool:
            try:
                from order_entry_bot.ocr import read_lines as _rl_ib
            except Exception:
                return False
            try:
                region = self._items_ocr_region()
                lines = self._item_table_data_lines(_rl_ib(region))
                for line in lines:
                    if line.confidence < 0.4:
                        continue
                    text = line.text
                    # 整串匹配：OCR 把条码识别对了
                    if barcode in text or barcode_suffix in text:
                        self.logger.info(
                            "OCR已在商品表格中识别条码 %s 片段(%s): 行=%r cx=%s cy=%s conf=%.2f",
                            barcode, barcode_suffix, text, line.center_x, line.center_y, line.confidence,
                        )
                        return True
                    # find_barcode_runs 找>=8位数字，并做"期望是它子串/它是期望子串"宽松比较
                    for run in find_barcode_runs(text):
                        if run in barcode or barcode in run:
                            self.logger.info(
                                "OCR已在商品表格中识别候选条码数字串 %s (期望=%s): 行=%r cx=%s cy=%s conf=%.2f",
                                run, barcode, text, line.center_x, line.center_y, line.confidence,
                            )
                            return True
            except Exception as exc:
                self.logger.debug("OCR条码检测异常: %s", exc)
            return False

        # 弹窗检测成本较高（大区域 OCR），每 0.5s 检查一次，且跳过最初一小段避免读到残影
        next_dialog_check = time.monotonic() + 0.4
        while True:
            now = time.monotonic()
            if now >= deadline:
                break

            # 通道 1：总数量递增
            if _check_qty_delta():
                return

            # 通道 2：OCR 扫表格条码行（条码此前不在表格里才具备证明力）
            if not barcode_already_present and _check_ocr_barcode():
                return

            # 通道 3：图片签名变化
            current_signature = self._item_list_signature()
            if current_signature is not None:
                last_signature = current_signature
                if before_signature is not None and current_signature != before_signature:
                    self.logger.info(
                        "待售列表区域签名变化，商品 %s 加入成功: before=%s after=%s",
                        barcode, before_signature, current_signature,
                    )
                    return

            # 通道 4：item_list_row 模板命中（仅限回车前列表为空的情况；
            # 用单次截图匹配，不再等模板超时 0.15s）
            if allow_row_template:
                row_match = self._match_window_templates(["item_list_row"]).get("item_list_row")
                if row_match is not None and row_match.found:
                    self.logger.info(
                        "回车前列表为空、现在模板命中待售商品行，商品 %s 加入成功: confidence=%.3f",
                        barcode, row_match.confidence,
                    )
                    return

            # 查不到判定：POS 明确提示"商品不存在/查不到"。成本较高（大区域 OCR），
            # 放在正向通道之后、每 0.5s 一次，避免拖慢正常成功路径。
            if now >= next_dialog_check:
                next_dialog_check = now + 0.5
                if self._detect_item_not_found():
                    raise ItemLookupError(
                        f"商品 {barcode} 在 POS 中查询不到（检测到\"商品不存在\"类提示），跳过该订单"
                    )

            # 用精确 time.sleep 轮询（不依赖 _sleep 的 step_delay，可能用户设得太大）
            time.sleep(poll_interval)

        raise ItemLookupError(
            f"商品 {barcode} 回车后 {wait_seconds:.1f}s 内未加入待售列表，"
            f"判定为条码查不到或无此商品"
            f"（回车前购物车{'为空' if first_seen_empty else '已有商品'}）。"
            f"最后签名: {last_signature}; 最后总数量: {last_qty} (回车前: {before_total_quantity})"
        )

    def _item_list_signature(self) -> str | None:
        """商品表格区域的画面签名（16 字节十六进制）。

        旧实现取的是「以 item_list_probe 为中心、整窗宽度、500px 高」的区域，
        里面包含顶部的日期/时间文字——时间每秒都在变，签名也就每秒都变，
        于是「签名变化 = 商品已加入」的通道会误报成功。现在只取商品表格
        区域（与 OCR 校验同一个 items_ocr_region，不含顶部栏），再缩小 4 倍
        做哈希，既能感知数量/行变化，又不受时间文字影响。
        """

        try:
            import hashlib

            region = self._items_ocr_region()
            if region[2] <= 0 or region[3] <= 0:
                return None
            image = screenshot_image(region=region)
            small = image.resize(
                (max(40, region[2] // 4), max(16, region[3] // 4))
            ).convert("L")
            return hashlib.blake2b(small.tobytes(), digest_size=16).hexdigest()
        except Exception as exc:
            self.logger.debug("获取待售列表区域签名失败: %s", exc)
            return None

    def _verify_before_checkout(self, order: Order) -> None:
        # 单次截图匹配即可：这里只是“商品列表可见/存在”的辅助确认，没必要等模板超时
        row_match = self._match_window_templates(["item_list_row"]).get(
            "item_list_row", MatchResult(name="item_list_row", found=False, message="未匹配")
        )
        if not row_match.found:
            probe_signature = self._item_list_signature()
            if probe_signature is None:
                raise POSDriverError("下单前校验失败：未识别到待售商品列表，且无法获取列表区域截图")
            self.logger.warning("下单前未识别 item_list_row 模板，仅能使用列表区域截图签名兜底: %s", probe_signature)

        if self.config.skip_checkout_amount_reverify:
            # 改价流程 _verify_total_discount_applied 已经对同一笔金额做过强校验，
            # 这里再跑一遍属于重复劳动：_verify_amount_ocr 最多 3 轮大区域 OCR，
            # 每轮之间还要 sleep 1.2 秒。默认跳过；需要恢复时把配置项设为 False。
            self.logger.info(
                "下单前跳过重复金额校验（改价流程已强校验）。如需恢复请将 skip_checkout_amount_reverify 设为 False"
            )
            self.logger.info("下单前校验完成: 商品存在，期望订单金额=%s", format_money(order.total_received))
            return

        amount_match = self._match_window_templates(["order_total_amount"]).get(
            "order_total_amount", MatchResult(name="order_total_amount", found=False, message="未匹配")
        )
        if amount_match.found:
            self.logger.info("下单前金额区域已识别，订单应收=%s, confidence=%.3f", format_money(order.total_received), amount_match.confidence)
        else:
            self.logger.warning(
                "下单前未识别金额区域模板 order_total_amount，将使用坐标兜底进行金额OCR校验，原因: %s",
                amount_match.message,
            )
        self._verify_amount_ocr(order, amount_match)
        self.logger.info("下单前校验完成: 商品存在，期望订单金额=%s", format_money(order.total_received))

    def _amount_ocr_region(self, amount_match: MatchResult) -> ScreenRegion:
        """计算要对订单总额执行 OCR 的屏幕区域。"""

        window_region = self._window_region()
        if self.config.amount_ocr_region is not None:
            rel = self.config.amount_ocr_region
            return window_region[0] + rel[0], window_region[1] + rel[1], rel[2], rel[3]
        if amount_match.found and amount_match.x is not None and amount_match.y is not None:
            base_x, base_y = amount_match.x, amount_match.y
            base_w, base_h = int(amount_match.width or 0), int(amount_match.height or 0)
        else:
            point = self.config.points.get("order_total_amount")
            if point is None:
                raise POSDriverError("无法定位订单金额区域: 模板未识别且未配置 order_total_amount 坐标")
            base_x, base_y = scaled_point_in_region(point, window_region)
            base_w = int(380 / 2880 * window_region[2])
            base_h = int(120 / 1800 * window_region[3])
            base_x -= base_w // 2
            base_y -= base_h // 2
        # 慷慨扩展：POS 通常在匹配标签周围堆叠显示应收/实收/优惠，且期望总额必须捕获到，
        # 无论它落在哪一行。
        pad_x = int(220 / 2880 * window_region[2])
        pad_y = int(120 / 1800 * window_region[3])
        left = max(base_x - pad_x, window_region[0])
        top = max(base_y - pad_y, window_region[1])
        right = min(base_x + base_w + pad_x, window_region[0] + window_region[2])
        bottom = min(base_y + base_h + pad_y, window_region[1] + window_region[3])
        return left, top, right - left, bottom - top

    def _dialog_ocr_region(self) -> ScreenRegion:
        """计算 F9 折扣弹框 / 批量操作提示框的 OCR 扫描区域。

        实测（2880×1800 录屏）：
          * 「修改总额折扣界面」弹框约在窗口 x 31%~66%、y 6%~42%；
          * 「温馨提示」批量确认框约在 x 38%~62%、y 5%~30%。
        原来的默认区域是窗口 18%~88% × 12%~88%（约 53% 面积），一次 OCR 要
        1.5s 左右；现在默认收窄到 x 27%~73%、y 3%~47%（约 20% 面积），
        足以覆盖上面两种弹框，OCR 时间约为原来的三分之一。
        不同分辨率/主题下弹框位置若有偏移，可在配置里用 ``dialog_ocr_region``
        （相对 POS 窗口的 left/top/width/height）覆盖。
        """

        wl, wt, ww, wh = self._window_region()
        if self.config.dialog_ocr_region is not None:
            left, top, width, height = self.config.dialog_ocr_region
            return wl + left, wt + top, width, height
        return (
            wl + int(ww * 0.27),
            wt + int(wh * 0.03),
            max(1, int(ww * 0.46)),
            max(1, int(wh * 0.44)),
        )

    def _ocr_locate_discount_input(self, ref_candidate_y: int | None = None) -> tuple[int, int] | None:
        """在 F9 折扣弹框内用 OCR 定位"特价/金额"输入框。

        选择规则（按优先级，越靠前优先级越高）：
        1) 含"特价：/应付金额：/应收金额：/实际金额：/金额："等带冒号标签且**不含￥/¥**；
           ￥ 前缀的行通常是只读展示（优惠金额/合计展示），**不能作为输入框**。
        2) 若调用方给出了 special_price_radio 的参考 y（ref_candidate_y），
           优先选择与参考 y 距离最近的标签（特价标签就在特价单选按钮正下方一行附近）。
        3) 找到标签后，用字符宽度估算其右缘，再向右偏移 1~2 个字符宽
           （30~60px）点击输入控件空白处；不再用大偏移避免跳到下一行展示数字。

        失败返回 None（回退模板匹配/坐标兜底）。
        """
        try:
            from order_entry_bot.ocr import read_lines
        except Exception as exc:
            self.logger.warning("OCR定位折扣输入框不可用: %s", exc)
            return None
        region = self._dialog_ocr_region()
        # 只保留「可编辑标签特征」：含冒号且含关键字；只读展示数字(带￥/¥/纯数字)一律剔除
        editable_label_keywords = ("特价", "应付金额", "应收金额", "实际金额", "收金额", "金额")
        # (right_edge_x, center_y, priority_score, est_label_width, raw_text)
        label_hits: list[tuple[int, int, float, int, str]] = []
        # 每字符宽度（像素）：中文约 char_ref_w，数字约 0.6 × char_ref_w
        char_ref_w = max(14, int(region[3] * 0.022))

        def _est_width(txt: str) -> int:
            w = 0
            for ch in txt:
                if "\u4e00" <= ch <= "\u9fff" or ch in "￥¥：:（）()/-":
                    w += char_ref_w
                else:
                    w += max(8, int(char_ref_w * 0.6))
            return max(20, w)

        for line in read_lines(region):
            if line.confidence < 0.45:
                continue
            txt = line.text
            # --- 关键过滤：只读展示数字行直接跳过 ---
            #   a) 含 ￥/¥：大概率是只读展示的优惠金额/实收合计，不能点
            #   b) 纯数字（2~12 位小数）：也是展示数字，不能点
            if "￥" in txt or "¥" in txt:
                self.logger.info("折扣弹框OCR排除只读展示行(含￥): %r cx=%s cy=%s",
                                 txt, line.center_x, line.center_y)
                continue
            if re.fullmatch(r"\s*[\d,.]+\s*", txt) and 2 <= len(txt.strip().rstrip('.')) <= 12:
                self.logger.info("折扣弹框OCR排除纯数字展示行: %r cx=%s cy=%s",
                                 txt, line.center_x, line.center_y)
                continue
            # --- 选可编辑的金额类标签（必须有关键字+通常带冒号）---
            if any(k in txt for k in editable_label_keywords):
                w_est = _est_width(txt)
                right_edge = line.center_x + w_est // 2
                # 排序分数：
                #   - 「特价」= 强首选（priority += 10000）
                #   - 带冒号 = 确认是标签（priority += 5000）
                #   - 与 ref_candidate_y 距离越近分数越高（-distance）
                #   - 2026-08-31 新增 y 硬性门槛：输入标签行必须在 radio 下方 >= 60px
                #     （radio 本行的"特价：" OCR 误识别结果不再污染）
                score: float = 0.0
                if "特价" in txt:
                    score += 10000.0
                if "：" in txt or ":" in txt:
                    score += 5000.0
                # y 门槛 + 距离打分
                if ref_candidate_y is not None:
                    dy = line.center_y - ref_candidate_y
                    if dy < 60:
                        # 距 radio 行 < 60px：radio 本行 / 紧挨radio的同一半行文字，
                        # 绝不可能是下方独立的"特价：输入框"标签，直接大扣分
                        score -= 20000.0
                        self.logger.info(
                            "折扣弹框OCR候选输入标签因距radio过近(%spx)丢弃: %r cy=%s radio_y=%s",
                            dy, txt, line.center_y, ref_candidate_y,
                        )
                    else:
                        # 越接近"下方 60~180px 黄金区间"越加分
                        if dy <= 180:
                            score += 5000.0
                        score -= abs(dy - 120) * 0.3
                else:
                    center_y = region[1] + region[3] // 2
                    score -= abs(line.center_y - center_y) * 0.1
                label_hits.append((right_edge, line.center_y, score, w_est, txt))
                self.logger.info(
                    "折扣弹框OCR候选输入标签: %r（cx=%s cy=%s 估宽=%s 估右缘=%s 分数=%.1f 参考y=%s）",
                    txt, line.center_x, line.center_y, w_est, right_edge, score, ref_candidate_y,
                )
        if not label_hits:
            self.logger.warning("折扣弹框OCR未找到任何可编辑金额标签，回退模板匹配/坐标")
            return None
        # 分数越高越好
        label_hits.sort(key=lambda t: t[2], reverse=True)
        rx, cy, score, w_est, txt = label_hits[0]
        # 点击偏移：标签右缘向右 1~2 个字符宽（避免大偏移跳到下一行）
        offset = max(28, min(int(char_ref_w * 2.0), 60))
        click_x = int(rx) + offset
        click_y = int(cy)
        self.logger.info(
            "折扣输入框最终定位: 标签=%r 右缘x=%s y=%s 偏移+%spx -> click=(%s,%s) 分数=%.1f",
            txt, rx, cy, offset, click_x, click_y, score,
        )
        return click_x, click_y

    def _ocr_locate_dialog_button(self, labels: tuple[str, ...]) -> tuple[int, int] | None:
        """在弹框区域内用 OCR 定位 2~6 个汉字长度的按钮文字并返回其中心坐标。

        labels 例如 ("确认", "确定") 或 ("取消",)。失败返回 None。
        """
        try:
            from order_entry_bot.ocr import read_lines
        except Exception as exc:
            self.logger.warning("OCR定位对话框按钮不可用: %s", exc)
            return None
        region = self._dialog_ocr_region()
        # 先找"确认/确定"等精确匹配（最短匹配优先）
        best: tuple[int, int] | None = None
        best_len = 999
        for line in read_lines(region):
            if line.confidence < 0.5:
                continue
            stripped = line.text.strip()
            if len(stripped) < 2 or len(stripped) > 6:
                continue
            if any(lbl in stripped for lbl in labels):
                if len(stripped) < best_len:
                    best = (int(line.center_x), int(line.center_y))
                    best_len = len(stripped)
                    self.logger.info(
                        "折扣弹框OCR: 命中按钮 %r（cx=%s, cy=%s, conf=%.3f）",
                        line.text, line.center_x, line.center_y, line.confidence,
                    )
        if best is not None:
            self.logger.info("OCR定位对话框按钮: label~%s -> click=%s", labels, best)
        return best

    def _verify_amount_ocr(self, order: Order, amount_match: MatchResult) -> None:
        """对订单总额区域执行 OCR 并与期望总额比对。

        读取策略：
        - 多次重试读取（改价弹框关闭后，底部应收栏可能 1~2 秒才刷新）；
        - 区分"应收/实收/合计/应付"（真正的付款金额）与"原金额"（改价前，仅供参考）；
        - 优先用应收类标签匹配金额，找不到才退回到原金额/无标签数字；
        - 过滤明显不属于单笔零售订单的大额累计数字（会员积分、历史流水等）。
        """

        if not self.config.amount_verify_with_ocr:
            return
        try:
            from order_entry_bot.ocr import read_lines
        except Exception as exc:
            self.logger.warning("OCR金额校验不可用，跳过金额数字校验: %s", exc)
            return
        expected = order.total_received
        max_plausible = max(expected * 10, expected + Decimal("5000"))
        tolerance = Decimal("0.01")
        # 应收/实收类标签（这才是改价后真正要付给收银台的金额）
        actual_pay_labels = ("应收", "实收", "合计", "应付", "优惠后")
        # 参考类标签（改价前的原价；不代表最终应付，仅作参考基准）
        reference_labels = ("原金额", "金额", "总额")

        region = self._amount_ocr_region(amount_match)
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            if attempt > 1:
                self.logger.info("金额OCR第 %s 次重试（POS底部数字可能还在刷新）...", attempt)
                time.sleep(1.2)
            # 收集 OCR 行
            lines_info = []
            for line in read_lines(region):
                if line.confidence < self.config.ocr_min_confidence:
                    continue
                has_pay = any(l in line.text for l in actual_pay_labels)
                has_ref = any(l in line.text for l in reference_labels)
                line_amounts = [a for a in parse_money(line.text)]
                lines_info.append({
                    "text": line.text,
                    "cx": line.center_x,
                    "cy": line.center_y,
                    "conf": line.confidence,
                    "amounts": line_amounts,
                    "has_pay": has_pay,
                    "has_ref": has_ref,
                })
                if line_amounts:
                    self.logger.info(
                        "金额区域OCR: amounts=%s pay=%s ref=%s (conf=%.3f, 原文=%r, 尝试=%s)",
                        line_amounts, has_pay, has_ref, line.confidence, line.text, attempt,
                    )
            # 阶段 1：应收类标签
            amounts: list[Decimal] = []
            for info in lines_info:
                if not info["has_pay"]:
                    continue
                for a in info["amounts"]:
                    if a > max_plausible:
                        self.logger.info("忽略过大金额 %s (应收标签行，原文=%r)", a, info["text"])
                        continue
                    if a not in amounts:
                        amounts.append(a)
            if amounts:
                if any(abs(a - expected) <= tolerance for a in amounts):
                    self.logger.info(
                        "金额OCR校验通过(应收类标签): 期望=%s, POS显示=%s (尝试 %s/%s)",
                        format_money(expected), amounts, attempt, max_attempts,
                    )
                    return
                self.logger.info(
                    "应收类标签金额 %s 未匹配期望 %s，若还有尝试次数则继续重试",
                    amounts, format_money(expected),
                )
                continue
            # 阶段 2：原金额/参考类标签（用户没做改价时，"应收"标签可能缺失，
            #          "原金额：X" 就代表应付金额）
            ref_amounts: list[Decimal] = []
            for info in lines_info:
                if not info["has_ref"]:
                    continue
                for a in info["amounts"]:
                    if a > max_plausible:
                        self.logger.info("忽略过大金额 %s (参考标签行，原文=%r)", a, info["text"])
                        continue
                    if a not in ref_amounts:
                        ref_amounts.append(a)
            if ref_amounts:
                self.logger.info("应收类标签未识别，改用参考标签: amounts=%s", ref_amounts)
                if any(abs(a - expected) <= tolerance for a in ref_amounts):
                    self.logger.info(
                        "金额OCR校验通过(参考标签): 期望=%s, POS显示=%s (尝试 %s/%s)",
                        format_money(expected), ref_amounts, attempt, max_attempts,
                    )
                    return
                self.logger.info(
                    "参考标签金额 %s 未匹配期望 %s，若还有尝试次数则继续重试",
                    ref_amounts, format_money(expected),
                )
                continue
            # 阶段 3：纯金额数字（兜底）
            raw_amounts: list[Decimal] = []
            for info in lines_info:
                if info["has_pay"] or info["has_ref"]:
                    continue
                for a in info["amounts"]:
                    if a > max_plausible:
                        self.logger.info("忽略过大金额 %s (无标签行，原文=%r)", a, info["text"])
                        continue
                    if a not in raw_amounts:
                        raw_amounts.append(a)
            if raw_amounts:
                self.logger.info("标签行均未识别，使用无标签纯金额: amounts=%s", raw_amounts)
                if any(abs(a - expected) <= tolerance for a in raw_amounts):
                    self.logger.info(
                        "金额OCR校验通过(无标签): 期望=%s, POS显示=%s (尝试 %s/%s)",
                        format_money(expected), raw_amounts, attempt, max_attempts,
                    )
                    return
                self.logger.info(
                    "无标签金额 %s 未匹配期望 %s，若还有尝试次数则继续重试",
                    raw_amounts, format_money(expected),
                )
                continue
            self.logger.warning("第 %s/%s 次未识别到任何有效金额数字", attempt, max_attempts)
        # 三次都没匹配到期望金额，且有有效数字
        self.logger.warning(
            "下单前金额区域经 %s 次重试仍未匹配到期望金额 %s（仅为安全提醒，若确实未生效会收银失败），按原流程继续",
            max_attempts, format_money(expected),
        )

    def _dialog_present(self, template_name: str) -> bool:
        """在短时间窗口内探测对话框模板是否可见。

        当对话框模板缺失或未匹配时返回 False，调用方回退到之前的盲按键行为，
        而不是在缺少可选对话框模板的机器上报错中断。
        """

        template = self.config.templates.get(template_name)
        if template is None or not template.path:
            return False
        match = self._try_find_template(template_name, timeout=self.config.dialog_detect_timeout_seconds)
        return match.found

    def _update_item_quantity(self, item: OrderItem) -> None:
        point = self.config.points.get("quantity_cell")
        if point is None:
            raise POSDriverError(f"商品 {item.barcode} 数量大于1，但未配置 quantity_cell 坐标")
        x, y = self._click_point(point)
        self._hotkey("ctrl", "a")
        self._paste_text(str(item.quantity))
        self._press("enter")
        self.logger.info("已通过POS窗口内数量坐标修改商品 %s 数量为 %s: x=%s, y=%s", item.barcode, item.quantity, x, y)

    def _node_click_offset(self, template_name: str, match: MatchResult) -> tuple[int, int]:
        """某些模板"可点击热区"不等于模板中心，返回相对模板中心的偏移 (dx, dy)。

        - select_all / checkbox 类模板：左侧是方形勾选框，右侧是"全选/□"文字。
          中心落在文字上无效，必须向左偏移到勾选框里（约模板宽度 25% 处）。
        - special_price_radio / discount_ratio_radio：
          旧版本用固定比例 -0.37w 估算圆圈中心，但用户截取模板尺寸各异（122x44、332x90…），
          比例固定会"几乎点到但差一点点"。这里改为调用专用函数：
          运行时对屏幕上匹配到的矩形截图，在左半段灰度图里找"最暗的圆形连通块"，
          直接计算其质心 -> 返回相对 match.center 的精确 dx/dy。
        """
        if template_name in ("select_all",):
            # 2026-12-21 实机：用户截的 select_all 模板 38×42 本身就只有
            # 复选框（没有“右侧全选文字”）。实测点模板中心(39,294)不中、
            # 向左偏9px(30,297)也不中，偏4px(35,294/34,297)才能命中。
            # 因此取 w*0.11≈4px 的左偏，第一次点击就选中（旧代码偏9px，
            # 要试到第3次才成功，白耗约2s）。
            w = int(match.width or 0)
            return -max(2, int(w * 0.11)), 0
        if template_name in ("special_price_radio", "discount_ratio_radio"):
            precise = self._radio_circle_center_offset(match)
            if precise is not None:
                return precise
            # 截图分析失败时退回经验值（122x44 模板实测圆圈中心 dx≈-0.35w，再右移 20px、下移 4px）
            w = int(match.width or 0)
            return -int(w * 0.35) + 20, 4
        return 0, 0

    def _radio_circle_center_offset(self, match: MatchResult) -> tuple[int, int] | None:
        """从屏幕匹配矩形的实时截图里，定位左侧"暗圆圈单选按钮"质心。

        只在 match 已找到且有 x/y/w/h 时可用。返回相对 match.center 的 dx/dy。
        失败返回 None（调用方回退到固定比例偏移）。

        关键修复（2026-08-31）：之前把"特价"等汉字暗块误识别成"圆圈"，导致返回 dx=-2 点在文字上。
        现在采取 **x 坐标优先** 策略：单选圆圈一定在整段模板最左侧、最靠边，所以：
        1) 搜索区仅取「左 26%」宽度，彻底排除右侧汉字；
        2) 硬性阈值：返回质心相对截图左段必须落在 < 18% 宽度范围，否则直接作废；
        3) 通过不了则直接硬编码 dx = -0.43w（用户模板 122x44 实测圆圈中心 x=18）。
        """
        try:
            from order_entry_bot.vision import screenshot_image
        except Exception:
            return None
        if match.x is None or match.y is None or match.width is None or match.height is None:
            return None
        mx, my = int(match.x), int(match.y)
        mw, mh = int(match.width), int(match.height)
        if mw < 10 or mh < 10:
            return None
        try:
            # 右侧/上下放宽裁剪（避免圆圈边缘被模板 bbox 切到），但左侧绝不外扩：
            # 低分辨率窗口下对话框左边界离单选按钮列只有二十多像素，旧代码向左
            # 扩 pad_x 后会把对话框左侧的深色边框线截进搜索区；质心检测又把
            # 最靠左的边框线当成“圆圈” → 点击点偏左约 25px，落在圆外，还误报
            # “圆心 100% 已填充” → 不点特价 radio，金额被写进默认聚焦的折扣率
            # 框（2026-12-27 14:23 实机复现）。因此搜索区从 match.x 本身开始。
            pad_x = min(20, max(4, mw // 8))
            pad_y = min(10, max(2, mh // 6))
            region = (mx, my - pad_y, mw + pad_x, mh + pad_y * 2)
            image = screenshot_image(region=region).convert("L")
        except Exception as exc:
            self.logger.debug("radio 截图失败回退固定偏移: %s", exc)
            return None
        iw, ih = image.size
        if iw < 10 or ih < 10:
            return None

        # —— 搜索区域收窄到整幅截图左 26%（文字再窄也不会伸进这里，圆圈必在此）——
        search_right_x = max(5, int(iw * 0.26))
        pixels = image.load()
        samples: list[int] = []
        for x in range(search_right_x):
            for y in range(ih):
                samples.append(pixels[x, y])
        if not samples:
            return None
        samples.sort()
        low_p = samples[max(0, int(len(samples) * 0.15))]
        mid_p = samples[len(samples) // 2]
        threshold = int((low_p + mid_p) / 2)
        threshold = max(55, min(threshold, 225))
        dark = [[1 if pixels[x, y] < threshold else 0 for y in range(ih)] for x in range(search_right_x)]
        total_dark = sum(sum(row) for row in dark)
        best_cx_rel: int | None = None
        best_cy_rel: int | None = None
        best_score = -1.0
        if total_dark >= 5:
            visited = [[False] * ih for _ in range(search_right_x)]
            for sx in range(search_right_x):
                for sy in range(ih):
                    if visited[sx][sy] or not dark[sx][sy]:
                        continue
                    q = [(sx, sy)]
                    visited[sx][sy] = True
                    pts: list[tuple[int, int]] = []
                    while q:
                        x, y = q.pop()
                        pts.append((x, y))
                        for dxn, dyn in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                            nx, ny = x + dxn, y + dyn
                            if 0 <= nx < search_right_x and 0 <= ny < ih and not visited[nx][ny] and dark[nx][ny]:
                                visited[nx][ny] = True
                                q.append((nx, ny))
                    if len(pts) < 4:
                        continue
                    ccx = sum(p[0] for p in pts) / len(pts)
                    ccy = sum(p[1] for p in pts) / len(pts)
                    # 强制：圆圈中心绝对不能越过整图 18% 宽度（汉字即使残笔也不可能落到这么左）
                    if ccx >= iw * 0.18:
                        continue
                    r_sum = sum(((p[0] - ccx) ** 2 + (p[1] - ccy) ** 2) ** 0.5 for p in pts) / len(pts)
                    if r_sum < 1.5:
                        continue
                    # 评分：越靠左 ×5 + 越圆 ×3 + 大小合适（半径=行高的 30~55%）×2
                    leftness = 1.0 - ccx / max(1.0, iw * 0.18)
                    r_var = 0.0
                    for p in pts:
                        d = ((p[0] - ccx) ** 2 + (p[1] - ccy) ** 2) ** 0.5
                        r_var += abs(d - r_sum)
                    r_var = r_var / max(1, len(pts))
                    circularity = r_sum / max(0.1, r_sum + r_var)
                    size_ok = 1.0 - abs(r_sum / max(1.0, ih * 0.42) - 1.0)
                    size_ok = max(0.0, min(1.0, size_ok))
                    score = leftness * 5.0 + circularity * 3.0 + size_ok * 2.0
                    if score > best_score:
                        best_score = score
                        cx_screen = mx + ccx
                        cy_screen = (my - pad_y) + ccy
                        mc_x = mx + mw / 2.0
                        mc_y = my + mh / 2.0
                        best_cx_rel = int(round(cx_screen - mc_x))
                        best_cy_rel = int(round(cy_screen - mc_y))
        # —— 即使分析通过，最后再强制 dx 不能落在「-0.30w 以内」，圆圈必然是左偏 > 30% w
        min_dx_mandatory = -int(mw * 0.30)
        if best_cx_rel is not None and best_cx_rel >= min_dx_mandatory:
            self.logger.info(
                "radio 圆圈分析作废(不够左): 得到dx=%s 最小要求dx≤%s。回退硬编码 dx=-0.43w",
                best_cx_rel, min_dx_mandatory,
            )
            best_cx_rel = None
            best_cy_rel = None
        if best_cx_rel is None:
            # 硬编码兜底：122x44 模板实测圆圈中心在 x=18（相对中心 dx = 18-61 = -43 ≈ -0.35w）
            best_cx_rel = -int(mw * 0.35)
            best_cy_rel = 0
            self.logger.info(
                "radio 圆圈直接硬编码兜底: dx=%s dy=0 (w=%s)",
                best_cx_rel, mw,
            )
        self.logger.info(
            "radio 圆圈精确定位: match=%s,%s,%sx%s 阈值=%s 相对中心偏移 dx=%s dy=%s 评分=%.3f",
            mx, my, mw, mh, threshold, best_cx_rel, best_cy_rel, best_score,
        )
        # 注意：不要在最后再加固定像素的“向右下修正”。早期版本针对某张特定模板
        # 加过 (+20, +4)，但对从当前真实界面截取的模板（如 142×54 的
        # special_price_radio.png，圆圈质心约在模板内 x=19.5）检测结果本身已经
        # 准确落在圆心上；再加 +20 会把点击点推到圆圈右侧的空白处，导致「特价」
        # 选不上。这里直接返回基于实际像素质心算出的偏移。
        return best_cx_rel, best_cy_rel

    # 简单命名元组，用于 _try_click_special_radio_with_nudge 返回值
    def _try_click_special_radio_with_nudge(self, ndx: int, ndy: int, attempt_index: int) -> "SimpleNamespace":
        """点击 special_price_radio（支持额外 x/y 像素级微调）。

        返回 SimpleNamespace(clicked:bool, screen_x:int|None, screen_y:int|None)。
        之所以不用 _click_node_or_point 直接调用，是因为后者的 clamp 会把 ndx 吃掉；
        这里先按 _node_click_offset 算点，再**额外加 ndx/ndy** 并允许略微跳出模板 bbox。
        """
        from types import SimpleNamespace
        ns = SimpleNamespace(clicked=False, screen_x=None, screen_y=None)
        match = self._try_find_template(
            "special_price_radio",
            timeout=3.0,
        )
        if not match.found or match.center is None or match.x is None or match.y is None:
            # 回退：老 _click_node_or_point 兜底点一次（含坐标点）
            self.logger.info("尝试 %s: special_price_radio 模板未命中，回退 _click_node_or_point", attempt_index + 1)
            try:
                clicked_ok = self._click_node_or_point("special_price_radio", "special_price_radio", required=True)
                # 记录一次粗略的点击坐标：优先用模板中心，模板未识别时从配置点兜底坐标计算
                if match.center is not None:
                    dx, dy = self._node_click_offset("special_price_radio", match)
                    ns.screen_x = match.center[0] + dx + ndx
                    ns.screen_y = match.center[1] + dy + ndy
                else:
                    point = self.config.points.get("special_price_radio")
                    if point is not None:
                        fx, fy = click_scaled_point(point, self._window_region())
                        ns.screen_x = fx + ndx
                        ns.screen_y = fy + ndy
                        self.logger.info("特价单选回退：模板未识别，使用配置点坐标 screen=(%s,%s)", ns.screen_x, ns.screen_y)
                if clicked_ok:
                    ns.clicked = True
            except POSDriverError:
                ns.clicked = False
            return ns
        require_visual_dependencies()
        cx, cy = match.center
        dx, dy = self._node_click_offset("special_price_radio", match)
        # 直接点击圆圈检测返回的质心，不再钳制到模板 bbox 内。
        # 原因：_radio_circle_center_offset 截图时已带 padding，圆圈质心可能落在
        # 模板左边界外几像素；若硬钳制回模板内会偏离圆心导致漏点。
        tx = cx + dx + ndx
        ty = cy + dy + ndy
        pyautogui.click(int(tx), int(ty))
        self.logger.info(
            "特价单选 (尝试 %s): 圆心(%s,%s) + 微调(%s,%s) -> 点击(%s,%s). 模板bbox=%s,%s,%s,%s conf=%.3f",
            attempt_index + 1, cx + dx, cy + dy, ndx, ndy, tx, ty,
            match.x, match.y, match.width, match.height, match.confidence,
        )
        self._sleep()
        ns.clicked = True
        ns.screen_x = int(tx)
        ns.screen_y = int(ty)
        return ns

    def _try_keyboard_fill_discount_amount(self, amount_text: str, expected_decimal) -> bool:
        """键盘Tab跳转填充特价金额（完全绕开鼠标点"输入框位置"的坐标误差）。

        流程：
          - 先按 Shift+Tab 回到弹框顶端控件（重置焦点栈，避免按多次方向也乱）
          - 循环 0..max_tabs:
              * Ctrl+A 清空当前控件
              * 粘贴 amount_text + 回车
              * <可选> 若弹框中 OCR 扫到 "优惠金额：" 右侧或底部 "￥{期望金额}"，
                说明输入已落到特价输入框上，则返回 True。
              * 否则按 Tab 移到下一个控件，继续试。

        返回 True 表示已通过 Tab 填入并 OCR 校验通过；False 表示需要回退鼠标方式。
        """
        try:
            from order_entry_bot.ocr import read_lines as _rl_kf
            from order_entry_bot.ocr import parse_money as _parse_kf
        except Exception:
            _rl_kf = None  # noqa: F841
            _parse_kf = None  # noqa: F841
        tolerance = Decimal("0.01")
        max_tabs = 6
        # 先回到弹框起始焦点：按几下 Shift+Tab 清掉之前残留在 F9 按钮或确认键上的焦点
        for _ in range(4):
            self._hotkey("shift", "tab")
            self._sleep()
        for step in range(max_tabs + 1):
            # 1) 尝试填一次
            self._hotkey("ctrl", "a")
            self._sleep()
            self._paste_text(amount_text)
            self._press("enter")
            self._sleep()
            # 2) OCR验证：弹框中是否读到底部"￥+期望金额"（在优惠金额/应收栏上体现）
            ok = False
            if _rl_kf is not None:
                try:
                    region = self._dialog_ocr_region()
                    for line in _rl_kf(region):
                        if line.confidence < 0.45:
                            continue
                        txt = line.text
                        # 含￥ 的展示数字行如果读到期望金额，说明输入已被计算并渲染到只读区
                        if ("￥" in txt or "¥" in txt) and ("优惠" in txt or "实收" in txt or "应收" in txt or "金额" in txt or len(txt) <= 18):
                            amounts = [a for a in parse_money(txt)]
                            if amounts and any(abs(a - Decimal(str(expected_decimal))) <= tolerance for a in amounts):
                                self.logger.info(
                                    "键盘Tab填充特价: step=%s OCR读到￥只读区显示%s 命中期望%s -> 通过",
                                    step, amounts, amount_text,
                                )
                                ok = True
                                break
                    if not ok:
                        # 兜底：用"输入框区域OCR找不到期望数字"作为反向弱校验：
                        # 若 ￥优惠金额 行尚未刷新但输入框里已出现数字（不含￥），
                        # 且数字==期望，则也视为通过（有些POS回车后不改只读区，点"确定"后才刷）
                        # 这种情形我们不强判OK，只在最后一步 step==max_tabs 时接受
                        if step == max_tabs and self._dialog_has_expected_amount(
                            expected=Decimal(str(expected_decimal)),
                            tolerance=tolerance,
                            allow_label=True,
                        ):
                            self.logger.info(
                                "键盘Tab填充特价: step=%s 最后一步 输入框标签区命中期望%s -> 通过",
                                step, amount_text,
                            )
                            ok = True
                except Exception as exc:
                    self.logger.debug("键盘Tab填充 OCR校验异常: %s", exc)
            if ok:
                return True
            # 按 Tab 移到下一个控件
            if step < max_tabs:
                self._press("tab")
                self._sleep()
        self.logger.info("键盘Tab填充特价 %s 次尝试均未OCR确认通过，回退鼠标点击输入框", max_tabs + 1)
        return False

    def _dialog_has_expected_amount(self, expected: Decimal, tolerance: Decimal, allow_label: bool) -> bool:
        """折扣弹框内部 OCR 再扫：是否有任何金额数字(标签或￥行)命中期望。"""
        try:
            from order_entry_bot.ocr import read_lines
        except Exception:
            return False
        try:
            region = self._dialog_ocr_region()
        except Exception:
            return False
        for line in read_lines(region):
            if line.confidence < 0.45:
                continue
            txt = line.text
            if not allow_label and ("￥" not in txt and "¥" not in txt):
                continue
            amounts = [a for a in parse_money(txt)]
            if amounts and any(abs(a - expected) <= tolerance for a in amounts):
                return True
        return False

    def _ocr_check_discount_input_present(
        self,
        expected_label_hint: str = "特价",
        ref_candidate_y: int | None = None,
    ) -> bool:
        """弹框区域 OCR：特价单选点完后，真的在"radio 正下方独立一行"出现 特价：... 输入标签吗？

        关键修复(2026-08-31)：radio 按钮左侧文字本身就写"特价"，OCR 经常把这一行也识别成"特价："
        导致假阳性（点没点中都以为中了）。所以本函数**强制要求：输入标签行在 radio 行下方至少 60px 以上**。
        """
        try:
            from order_entry_bot.ocr import read_lines
        except Exception:
            return False
        try:
            region = self._dialog_ocr_region()
        except Exception:
            return False
        # 连续两次 OCR（中间 0.3s），避免弹框动画
        for i in range(2):
            hits: list[tuple[str, int, int, float]] = []
            for line in read_lines(region):
                if line.confidence < 0.45:
                    continue
                txt = line.text
                # 1) 含 ￥ 的是展示数字（哪怕旁边是标签文字），一律跳过
                if "￥" in txt or "¥" in txt:
                    continue
                if expected_label_hint and expected_label_hint in txt:
                    # 2) 必须带冒号：静态的"○ 特价"文字通常不跟冒号，真实输入标签一定是"特价："
                    has_colon = ("：" in txt or ":" in txt)
                    if not has_colon:
                        continue
                    hits.append((txt, line.center_x, line.center_y, float(line.confidence)))
            # 选择满足"在 radio 下方 >= 60px"（真正输入框所在行）的第一个命中
            radio_y_guard_below = 60 if ref_candidate_y is not None else 20
            radio_y_guard_below_max = 260
            for txt, cx, cy, conf in hits:
                if ref_candidate_y is None:
                    self.logger.info(
                        "弹框OCR检测到可编辑标签(无y参考) %r -> 认为特价单选已选中. 行=%r cx=%s cy=%s (快照 %s)",
                        expected_label_hint, txt, cx, cy, i + 1,
                    )
                    return True
                dy = cy - ref_candidate_y
                if radio_y_guard_below <= dy <= radio_y_guard_below_max:
                    self.logger.info(
                        "弹框OCR检测到可编辑标签 %r (距radio y+%spx，符合真实输入框位置) -> 特价单选已选中. 行=%r cx=%s cy=%s radio_y=%s (快照 %s)",
                        expected_label_hint, dy, txt, cx, cy, ref_candidate_y, i + 1,
                    )
                    return True
                if -30 <= dy < radio_y_guard_below:
                    # 紧邻 radio 下方 0~60px，可能是 radio 本行或同一半行文字的残像，谨慎跳过
                    self.logger.info(
                        "弹框OCR检测到疑似假阳性(距radio仅+%spx，判定为radio本行静态文字忽略): %r cy=%s radio_y=%s (快照 %s)",
                        dy, txt, cy, ref_candidate_y, i + 1,
                    )
                    continue
                # dy 为负 = 命中了 radio 上方的文字（上一条折扣比例？），也跳过
            if i == 0:
                time.sleep(0.3)
        return False

    def _is_radio_filled(self, center_x: int, center_y: int) -> bool:
        """通过像素分析判断指定坐标的单选按钮是否已选中（圆心被填充）。

        未选中的 radio：圆心为白色/浅色，只有外圈深色描边。
        已选中的 radio：圆心有填充点（可能是深色，也可能是彩色/灰色）。

        用两条互补规则，**任一命中即认为已选中**，避免单一阈值产生假阴性：
          1) 圆心 6x6 区域深色像素（灰度 < 160）占比 > 12% —— 覆盖深色填充；
          2) 圆心 6x6 的**平均灰度明显低于**外圈环带（低 25 以上）—— 覆盖彩色/灰色填充
             （这类填充的灰度可能高于 160，原实现只看规则 1，必然漏判）。

        重要：本探针只是"多信号"之一，调用方的 ``_select_special_price_radio``
        还会用 OCR 交叉验证。所以这里宁可放宽也不要漏判——漏判会触发重复点击，
        把刚刚已经选中的 radio 又点掉。
        """

        try:
            from order_entry_bot.vision import screenshot_image
        except Exception:
            return False
        try:
            # 低分辨率下 radio 会随 DPI 缩小（96/144≈0.667）。旧探针固定用
            # 24×24 区域 + 距离 8~11 的“外圈环带”，在 96 DPI 下这个环带会落在
            # 圆外纯白背景上：未选中的空心圆 圆心均值223 / 外圈均值255，差值
            # 32>25 → 规则2 误报“圆心已填充”，于是不点「特价」radio、把金额
            # 敲进默认的折扣率输入框（2026-12-27 14:23 实机复现）。
            # 现在按模板缩放比等比缩放探针区域、内圈与环带半径。
            scale = None
            try:
                scale = self._template_scale_factor("special_price_radio")
            except Exception:
                scale = None
            scale = float(scale) if scale and scale > 0 else 1.0
            # 截取以圆心为中心的 24×24（按 DPI 缩放）区域，覆盖整个 radio 圆圈
            size = max(12, int(round(24 * scale)))
            half = size // 2
            region = (center_x - half, center_y - half, size, size)
            image = screenshot_image(region=region).convert("L")
            pixels = image.load()
            w, h = image.size
            inner = max(6, int(round(6 * scale)))
            pad = (size - inner) // 2
            dark_count = 0
            inner_total = 0
            inner_sum = 0
            ring_sum = 0
            ring_total = 0
            cx, cy = size / 2, size / 2
            for x in range(size):
                for y in range(size):
                    if x >= w or y >= h:
                        continue
                    value = pixels[x, y]
                    distance = ((x - cx) ** 2 + (y - cy) ** 2) ** 0.5
                    if pad <= x < pad + inner and pad <= y < pad + inner:
                        inner_total += 1
                        inner_sum += value
                        if value < 160:  # 深色阈值放宽，覆盖蓝色/灰色填充
                            dark_count += 1
                    elif 8 * scale <= distance <= 11 * scale:
                        # 外圈环带：作为"未填充底色"的参考基准
                        ring_total += 1
                        ring_sum += value
            if inner_total == 0:
                return False
            dark_ratio = dark_count / inner_total
            inner_mean = inner_sum / inner_total
            ring_mean = ring_sum / ring_total if ring_total else inner_mean
            self.logger.info(
                "radio 选中态像素检测: 中心(%s,%s) 深色占比=%.1f%%, 圆心均值=%.1f, 外圈均值=%.1f",
                center_x, center_y, dark_ratio * 100, inner_mean, ring_mean,
            )
            # 规则 1：深色填充
            if dark_ratio > 0.12:
                return True
            # 规则 2：圆心比外圈明显更暗（彩色/灰色填充）
            return inner_mean <= ring_mean - 25
        except Exception as exc:
            self.logger.debug("radio 选中态像素检测失败: %s", exc)
            return False

    def _remember_last_click(self, template_name: str, click_x, click_y) -> None:
        """记录最后一次的点击坐标（仅用于 F9 折扣输入框定位的参考 y）。"""
        if template_name == "special_price_radio" and click_y is not None:
            self._last_radio_cy = int(click_y)

    def _click_node_or_point(self, template_name: str, point_name: str | None, required: bool, timeout: float | None = None, nudge_x: int = 0, nudge_y: int = 0) -> bool:
        match = self._try_find_template(template_name, timeout=timeout if timeout is not None else self.config.default_timeout_seconds)
        if match.found:
            dx, dy = self._node_click_offset(template_name, match)
            if dx == 0 and dy == 0 and nudge_x == 0 and nudge_y == 0:
                click_match(match)
                if match.center is not None:
                    self._remember_last_click(template_name, *match.center)
            else:
                require_visual_dependencies()
                if match.center is None:
                    raise RuntimeError(f"无法点击未识别节点: {match.name} {match.message}")
                # 带偏移地点击（保持在模板范围内）
                cx, cy = match.center
                w = int(match.width or 0)
                h = int(match.height or 0)
                left = match.x if match.x is not None else (cx - w // 2)
                top = match.y if match.y is not None else (cy - h // 2)
                tx = min(max(left + 4, cx + dx + nudge_x), left + w - 4)
                ty = min(max(top + 4, cy + dy + nudge_y), top + h - 4)
                pyautogui.click(int(tx), int(ty))
                self._remember_last_click(template_name, tx, ty)
                self.logger.info(
                    "点击视觉节点 %s（热区偏移 dx=%s,dy=%s 微调(%s,%s)）: x=%s, y=%s  模板=%s,%s,%s,%s confidence=%.3f region=%s",
                    template_name, dx, dy, nudge_x, nudge_y,
                    int(tx), int(ty),
                    left, top, w, h,
                    match.confidence,
                    self._window_region(),
                )
                self._sleep()
                return True
            self._sleep()
            self.logger.info(
                "点击视觉节点 %s: x=%s, y=%s, confidence=%.3f, region=%s",
                template_name,
                match.center[0] if match.center else None,
                match.center[1] if match.center else None,
                match.confidence,
                self._window_region(),
            )
            return True
        if point_name and required:
            point = self.config.points.get(point_name)
            if point is not None:
                x, y = self._click_point(point)
                self.logger.warning("视觉节点 %s 未识别，已使用POS窗口坐标兜底 %s: x=%s, y=%s，原因: %s", template_name, point_name, x, y, match.message)
                return True
        if required:
            raise POSDriverError(f"无法定位POS节点 {template_name}: {match.message}")
        self.logger.info("跳过可选节点 %s: %s", template_name, match.message)
        return False

    def _try_find_template(self, name: str, timeout: float) -> MatchResult:
        template = self.config.templates.get(name)
        if template is None:
            return MatchResult(name=name, found=False, message="未配置模板")
        template_dir = self.config.template_dir
        base_region = self._window_region() if self.config.search_only_pos_window and self.window is not None else None
        if name == "select_all" and base_region is not None:
            # 「全选」复选框在表头，而每条商品行的行复选框外观与它几乎一样。
            # 低分辨率(96 DPI)下实测：表头匹配度 0.946，行1/行2 是 0.958 ——
            # 直接取全局最佳会点到【第一行的行复选框】，只选中一行！
            # 之后 F9 不会弹「多行明细是否继续」提示，而是直接弹折扣弹框；
            # 旧的批量确认逻辑又会把弹框里的「确定」当成提示框确定去点，
            # 导致把折扣率按 0 提交（2026-12-27 14:14 实机事故）。
            # select_all 模板永远只用于表头复选框，这里把搜索范围限制在窗口
            # 顶部 28% 的表头带（实测表头复选框中心在约 24% 窗高处）。
            wl, wt, ww, wh = base_region
            base_region = (wl, wt, ww, max(40, int(round(wh * 0.28))))
        return wait_template(
            name=name,
            template=template,
            template_dir=template_dir,
            default_threshold=self.config.template_threshold,
            timeout_seconds=timeout,
            base_region=base_region,
            template_scale=self._template_scale_factor(name),
        )

    def _wait_for_pos_window(self, timeout_seconds: float) -> Any:
        deadline = time.monotonic() + timeout_seconds
        last_titles: list[str] = []
        while time.monotonic() < deadline:
            windows = self._all_windows()
            last_titles = [self._window_title(window) for window in windows if self._window_title(window)][:10]
            for window in windows:
                title = self._window_title(window)
                if self._is_pos_title(title):
                    return window
            time.sleep(0.5)
        raise POSDriverError(f"未检测到伯俊智能POS窗口，请先打开客户端。已扫描窗口: {last_titles}")

    def _all_windows(self) -> list[Any]:
        if pyautogui is None:
            return []
        try:
            return list(pyautogui.getAllWindows())
        except Exception as exc:
            raise POSDriverError(f"获取系统窗口失败: {exc}") from exc

    def _is_pos_title(self, title: str) -> bool:
        # 与 window_layout 的窗口查找共用同一套标题匹配规则
        return matches_pos_title(title, self.config)

    def _activate_window(self) -> None:
        if self.window is None:
            raise POSDriverError("尚未连接伯俊智能POS窗口")
        # 激活是尽力而为：截图/模板匹配不依赖前台，失败不应阻断启动校验。
        hwnd = int(getattr(self.window, "_hWnd", 0) or 0)
        try:
            if hwnd:
                self._set_foreground(hwnd)
            else:
                if getattr(self.window, "isMinimized", False) and hasattr(self.window, "restore"):
                    self.window.restore()
                try:
                    self.window.activate()
                except Exception:
                    pass
            time.sleep(self.config.step_delay_seconds)
        except Exception:
            pass

    @staticmethod
    def _set_foreground(hwnd: int) -> None:
        """稳健地把窗口置到前台并保持最大化。

        - 仅最小化时还原，最大化窗口保持最大化（避免被缩小）。
        - 通过 AttachThreadInput 绕过 Windows 前台限制，后台线程也能置前。
        - 失败静默，不抛异常（截图/匹配不依赖前台）。
        """
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.IsIconic.restype = wintypes.BOOL
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.ShowWindow.restype = wintypes.BOOL
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.AttachThreadInput.restype = wintypes.BOOL
        user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        user32.SetForegroundWindow.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        try:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            cur_tid = kernel32.GetCurrentThreadId()
            fg = user32.GetForegroundWindow()
            fg_tid = 0
            attached = False
            if fg and fg != hwnd:
                fg_tid = user32.GetWindowThreadProcessId(fg, None)
                if fg_tid:
                    attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
            try:
                user32.SetForegroundWindow(hwnd)
                user32.BringWindowToTop(hwnd)
            finally:
                if attached:
                    user32.AttachThreadInput(cur_tid, fg_tid, False)
        except Exception:
            pass

    def _window_region(self) -> ScreenRegion:
        if self.window is None:
            raise POSDriverError("尚未连接伯俊智能POS窗口")
        left = top = right = bottom = 0
        hwnd = int(getattr(self.window, "_hWnd", 0) or 0)
        if hwnd:
            import ctypes

            class _RECT(ctypes.Structure):
                _fields_ = [
                    ("left", ctypes.c_long),
                    ("top", ctypes.c_long),
                    ("right", ctypes.c_long),
                    ("bottom", ctypes.c_long),
                ]

            rect = _RECT()
            if ctypes.windll.user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                left, top, right, bottom = int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        if right <= left or bottom <= top:  # 回退到 pygetwindow 属性
            left = int(getattr(self.window, "left", 0))
            top = int(getattr(self.window, "top", 0))
            right = left + int(getattr(self.window, "width", 0))
            bottom = top + int(getattr(self.window, "height", 0))
        width, height = right - left, bottom - top
        if width <= 0 or height <= 0:
            raise POSDriverError(f"POS窗口尺寸异常: left={left}, top={top}, width={width}, height={height}")
        return left, top, width, height

    @staticmethod
    def _window_title(window: Any) -> str:
        return str(getattr(window, "title", "") or "")

    def _click_point(self, point: RelativePoint) -> tuple[int, int]:
        x, y = click_scaled_point(point, self._window_region())
        self._sleep()
        return x, y

    def _paste_text(self, text: str) -> None:
        if pyautogui is None:
            raise POSDriverError("pyautogui 不可用")
        if self.config.use_clipboard:
            if pyperclip is None:
                raise POSDriverError("pyperclip 不可用，无法粘贴文本")
            pyperclip.copy(text)
            self._hotkey("ctrl", "v")
        else:
            pyautogui.write(text, interval=0.01)
        self._sleep()

    def _press(self, key: str) -> None:
        if pyautogui is None:
            raise POSDriverError("pyautogui 不可用")
        pyautogui.press(key)
        self._sleep()

    def _hotkey(self, *keys: str) -> None:
        if pyautogui is None:
            raise POSDriverError("pyautogui 不可用")
        pyautogui.hotkey(*keys)
        self._sleep()

    def _sleep(self) -> None:
        time.sleep(self.config.step_delay_seconds)

    @staticmethod
    def _normalize_hotkey(value: str) -> str:
        return value.strip("{}").lower()

    @staticmethod
    def _ensure_dependencies() -> None:
        try:
            require_visual_dependencies()
        except Exception as exc:
            raise POSDriverError(f"pyautogui/opencv 视觉驱动不可用: {exc}") from exc


def format_money(value: Decimal) -> str:
    return f"{value:.2f}"
