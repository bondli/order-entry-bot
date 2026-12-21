"""用户模板的采集元数据：记录模板是在多少 DPI（以及多大窗口）下截取的。

Windows 的显示缩放（100%/125%/150%/200%...）会让同一套 POS 界面按 DPI
等比变化物理像素尺寸。模板是像素级比对的，所以不同 DPI 下直接匹配会失配；
只要记住模板「采集时的 DPI」，运行时按 ``当前窗口 DPI / 采集 DPI`` 等比缩放
模板，就能在两台不同缩放比例的电脑之间、以及调整过缩放后继续使用同一套模板。

元数据与模板一起放在用户模板目录（``%USERPROFILE%/OrderEntryBot/templates``）：
``metadata.json``。升级前采集的旧模板没有元数据，由驱动在首次需要时做一次
「采集 DPI 自动发现」（见 visual_driver._ensure_legacy_template_scaling），
把推算出的 DPI 写回 ``legacy_reference_dpi``，之后就不再需要重截模板。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

METADATA_FILENAME = "metadata.json"
METADATA_VERSION = 1

# Windows「更改文本、应用等项目的大小」里的常见档位对应的 DPI
COMMON_REFERENCE_DPIS: tuple[int, ...] = (96, 120, 144, 168, 192, 216, 240, 288, 336)


def metadata_path(template_dir: str | Path) -> Path:
    return Path(template_dir) / METADATA_FILENAME


def _empty_metadata() -> dict:
    return {"version": METADATA_VERSION, "templates": {}}


def load_template_metadata(template_dir: str | Path) -> dict:
    """读取模板元数据；文件不存在或损坏时返回空结构（不让主流程崩掉）。"""

    path = metadata_path(template_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return _empty_metadata()
    if not isinstance(raw, dict):
        return _empty_metadata()

    result: dict = {"version": METADATA_VERSION, "templates": {}}
    templates = raw.get("templates")
    if isinstance(templates, dict):
        for filename, entry in templates.items():
            if not isinstance(entry, dict):
                continue
            reference_dpi = _positive_float(entry.get("reference_dpi"))
            if reference_dpi is None:
                continue
            cleaned: dict = {"reference_dpi": reference_dpi}
            width = entry.get("window_width")
            height = entry.get("window_height")
            if isinstance(width, (int, float)) and width > 0:
                cleaned["window_width"] = int(width)
            if isinstance(height, (int, float)) and height > 0:
                cleaned["window_height"] = int(height)
            if entry.get("captured_at"):
                cleaned["captured_at"] = str(entry["captured_at"])
            result["templates"][str(filename)] = cleaned
    legacy = _positive_float(raw.get("legacy_reference_dpi"))
    if legacy is not None:
        result["legacy_reference_dpi"] = legacy
    return result


def save_template_metadata(template_dir: str | Path, metadata: dict) -> None:
    """原子写回 metadata.json（先写临时文件再替换，避免写一半损坏）。"""

    path = metadata_path(template_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": METADATA_VERSION,
        "templates": metadata.get("templates", {}),
    }
    legacy = _positive_float(metadata.get("legacy_reference_dpi"))
    if legacy is not None:
        payload["legacy_reference_dpi"] = legacy
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(path)


def record_template_capture(
    template_dir: str | Path,
    filename: str,
    *,
    reference_dpi: float,
    window_width: int | None = None,
    window_height: int | None = None,
) -> None:
    """模板截取工具保存一张模板后调用：记录它的采集 DPI 与窗口尺寸。"""

    dpi = _positive_float(reference_dpi)
    if dpi is None:
        return
    metadata = load_template_metadata(template_dir)
    entry: dict = {"reference_dpi": dpi, "captured_at": datetime.now().isoformat(timespec="seconds")}
    if window_width and window_width > 0:
        entry["window_width"] = int(window_width)
    if window_height and window_height > 0:
        entry["window_height"] = int(window_height)
    metadata.setdefault("templates", {})[str(filename)] = entry
    save_template_metadata(template_dir, metadata)


def get_template_reference_dpi(metadata: dict, filename: str) -> float | None:
    """返回某个模板的采集 DPI。

    优先用该模板自己的记录；没有记录（升级前采集的旧模板）时退回
    ``legacy_reference_dpi``（旧模板自动校准得到，或者不存在返回 None）。
    """

    templates = metadata.get("templates") or {}
    entry = templates.get(str(filename)) if isinstance(templates, dict) else None
    if isinstance(entry, dict):
        reference_dpi = _positive_float(entry.get("reference_dpi"))
        if reference_dpi is not None:
            return reference_dpi
    return _positive_float(metadata.get("legacy_reference_dpi"))


def set_legacy_reference_dpi(template_dir: str | Path, metadata: dict, reference_dpi: float) -> dict:
    """把旧模板自动校准得到的采集 DPI 写入元数据文件并返回最新元数据。"""

    dpi = _positive_float(reference_dpi)
    if dpi is None:
        return metadata
    metadata["legacy_reference_dpi"] = dpi
    save_template_metadata(template_dir, metadata)
    return metadata


def _positive_float(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None
