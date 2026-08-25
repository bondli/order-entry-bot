from __future__ import annotations

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path

import cv2
import numpy as np


@dataclass(frozen=True)
class CropSpec:
    name: str
    source: str
    second: float
    box: tuple[float, float, float, float]
    note: str


DEFAULT_SPECS = [
    CropSpec("date_label", "docs/1订单1商品.mp4", 15.0, (0.4820, 0.1022, 0.5590, 0.1278), "单据日期标签（不含日期数字，避免逐日失效）"),
    CropSpec("barcode_input", "docs/1订单1商品.mp4", 15.0, (0.008, 0.725, 0.210, 0.785), "底部商品搜索/条码输入框候选"),
    CropSpec("select_all", "docs/1订单2商品.mp4", 12.0, (0.0035, 0.2000, 0.0556, 0.2278), "商品列表表头全选复选框+序号文本"),
    CropSpec("item_list_row", "docs/1订单2商品.mp4", 12.0, (0.1340, 0.2428, 0.2200, 0.2811), "首行结算类型单元格(----无----)，用于商品录入后校验；空列表时不匹配"),
    CropSpec("order_total_amount", "docs/1订单2商品.mp4", 12.0, (0.9028, 0.7961, 0.9361, 0.8422), "右下角总数量/原金额标签（不含数字，避免随订单金额失效）"),
    CropSpec("total_discount", "docs/1订单1商品.mp4", 15.0, (0.460, 0.855, 0.535, 0.940), "底部总额折扣 F9 按钮候选"),
    CropSpec("batch_discount_dialog", "docs/1订单2商品.mp4", 15.0, (0.4177, 0.1478, 0.5740, 0.1656), "多商品批量改折扣提示文本（您选择了多行明细），用于门控确定按钮点击"),
    CropSpec("batch_discount_confirm", "docs/1订单2商品.mp4", 18.0, (0.535, 0.350, 0.610, 0.420), "多商品批量改折扣提示框确定按钮候选"),
    CropSpec("checkout", "docs/1订单2商品.mp4", 12.0, (0.8226, 0.7861, 0.8674, 0.9167), "右下角收银/F5文本（不含数量金额数字）"),
    CropSpec("special_price_radio", "docs/1订单1商品.mp4", 33.0, (0.3350, 0.1950, 0.4500, 0.2450), "总额折扣弹窗特价选项候选"),
    CropSpec("discount_value_input", "docs/1订单1商品.mp4", 33.0, (0.3500, 0.2050, 0.6476, 0.2400), "特价标签+金额输入框（点击时输入框为空，以空输入框状态截取）"),
    CropSpec("discount_confirm", "docs/1订单1商品.mp4", 33.0, (0.545, 0.350, 0.600, 0.415), "总额折扣弹窗确定按钮候选"),
    CropSpec("member_cancel", "docs/1订单1商品.mp4", 39.0, (0.648, 0.220, 0.692, 0.265), "补录 VIP 弹窗取消按钮候选；当前流程优先ESC取消"),
    CropSpec("cashier_confirm", "docs/1订单1商品.mp4", 42.0, (0.4465, 0.0767, 0.5615, 0.1278), "收银弹窗标题栏；当前流程优先Enter确认"),
    CropSpec("print_dialog", "docs/1订单1商品.mp4", 44.0, (0.7188, 0.7533, 0.7514, 0.7878), "收银付款面板重付按钮（付款完成状态）；Windows打印框仍需在实机补截"),
]


def read_frame(video_path: Path, second: float):
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"无法打开视频: {video_path}")
    fps = cap.get(cv2.CAP_PROP_FPS) or 25
    frame_count = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    target_frame = min(max(int(second * fps), 0), max(frame_count - 1, 0))
    cap.set(cv2.CAP_PROP_POS_FRAMES, target_frame)
    ok, frame = cap.read()
    cap.release()
    if not ok or frame is None:
        raise RuntimeError(f"无法读取视频帧: {video_path} @ {second}s")
    return frame, target_frame, fps, frame_count


def crop_by_ratio(frame, box: tuple[float, float, float, float]):
    height, width = frame.shape[:2]
    left = max(0, min(width - 1, int(box[0] * width)))
    top = max(0, min(height - 1, int(box[1] * height)))
    right = max(left + 1, min(width, int(box[2] * width)))
    bottom = max(top + 1, min(height, int(box[3] * height)))
    return frame[top:bottom, left:right], (left, top, right - left, bottom - top)


def extract_templates(project_root: Path, output_dir: Path, specs: list[CropSpec], debug_dir: Path | None = None) -> list[dict]:
    output_dir.mkdir(parents=True, exist_ok=True)
    if debug_dir is not None:
        debug_dir.mkdir(parents=True, exist_ok=True)
    metadata: list[dict] = []
    frame_cache: dict[tuple[str, float], tuple[object, int, float, int]] = {}

    for spec in specs:
        video_path = project_root / spec.source
        cache_key = (str(video_path), spec.second)
        if cache_key not in frame_cache:
            frame_cache[cache_key] = read_frame(video_path, spec.second)
        frame, frame_no, fps, frame_count = frame_cache[cache_key]
        source_frame_value = ""
        if debug_dir is not None:
            source_frame_path = debug_dir / f"{spec.name}_frame.png"
            cv2.imwrite(str(source_frame_path), frame)
            source_frame_value = str(source_frame_path.relative_to(project_root))
        crop, pixel_box = crop_by_ratio(frame, spec.box)
        template_path = output_dir / f"{spec.name}.png"
        cv2.imwrite(str(template_path), crop)
        metadata.append(
            {
                **asdict(spec),
                "video": spec.source,
                "second": spec.second,
                "frame_no": frame_no,
                "fps": fps,
                "frame_count": frame_count,
                "source_frame": source_frame_value,
                "template": str(template_path.relative_to(project_root)),
                "pixel_box": pixel_box,
                "warning": "视频模板仅为初版候选，目标 Windows 外接屏全屏 POS 环境仍需复核。",
            }
        )
    return metadata


def write_preview(output_dir: Path, specs: list[CropSpec]) -> Path:
    images = []
    for spec in specs:
        path = output_dir / f"{spec.name}.png"
        image = cv2.imread(str(path))
        if image is None:
            continue
        height, width = image.shape[:2]
        # 适配 300x260 画布：最大宽度 240，并留出 30px 的标题垂直偏移空间
        # （针对 checkout.png 等较高的模板）。
        scale = min(1.0, 240 / width, 222 / height)
        thumb = cv2.resize(image, (max(1, int(width * scale)), max(1, int(height * scale))))
        canvas = 255 * np.ones((260, 300, 3), dtype="uint8")
        x = max(0, (300 - thumb.shape[1]) // 2)
        y = 30
        canvas[y : y + thumb.shape[0], x : x + thumb.shape[1]] = thumb
        cv2.putText(canvas, path.name, (8, 22), cv2.FONT_HERSHEY_SIMPLEX, 0.55, (0, 0, 255), 1, cv2.LINE_AA)
        images.append(canvas)
    if not images:
        raise RuntimeError("未生成任何模板图片，无法创建预览图")
    cols = 3
    rows = (len(images) + cols - 1) // cols
    sheet = 245 * np.ones((rows * 260, cols * 300, 3), dtype="uint8")
    for index, image in enumerate(images):
        row, col = divmod(index, cols)
        sheet[row * 260 : (row + 1) * 260, col * 300 : (col + 1) * 300] = image
    preview_path = output_dir / "template_preview.jpg"
    cv2.imwrite(str(preview_path), sheet)
    return preview_path


def main() -> None:
    parser = argparse.ArgumentParser(description="从参考录屏中提取伯俊 POS 视觉模板候选。")
    parser.add_argument("--project-root", default=".", help="项目根目录")
    parser.add_argument("--output-dir", default="assets/templates", help="模板输出目录")
    parser.add_argument("--debug-dir", default="", help="可选：输出完整来源帧的调试目录")
    args = parser.parse_args()

    project_root = Path(args.project_root).resolve()
    output_dir = project_root / args.output_dir
    debug_dir = project_root / args.debug_dir if args.debug_dir else None
    metadata = extract_templates(project_root, output_dir, DEFAULT_SPECS, debug_dir)
    preview_path = write_preview(output_dir, DEFAULT_SPECS)
    metadata_path = output_dir / "video_template_metadata.json"
    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已生成 {len(metadata)} 个模板候选")
    print(f"预览图: {preview_path}")
    print(f"元数据: {metadata_path}")


if __name__ == "__main__":
    main()
