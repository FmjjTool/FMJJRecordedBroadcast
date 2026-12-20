# -*- coding: utf-8 -*-
"""周边扫描件自动裁剪命令行工具。

对扫描/拍摄的周边图片自动完成：
  1. 识别纯色背景上的单个或多个商品，拆分为独立图片；
  2. 自动拉直倾斜；
  3. 去除背景（圆角矩形 / 圆形透明，整幅满版图保持不透明）；
  4. 统一导出 PNG（BMP 自动转 PNG，保留透明通道）。

多张独立图片时按 `名称_1.png`、`名称_2.png` 依次命名；单张时输出 `名称.png`。

用法：
    python auto_crop.py <图片或文件夹> [更多输入 ...] [-o 输出目录] [-r]

示例：
    python auto_crop.py "D:\\WindowsDocs\\桌面\\本次周边扫描件" -o "D:\\WindowsDocs\\桌面\\本次周边扫描件_裁剪"
"""

import argparse
import os
import sys
import time

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_ROOT = os.path.dirname(os.path.abspath(__file__))
_SRC = os.path.join(_ROOT, "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from PySide6.QtGui import QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

import gui_qt.pages.image_crop as image_crop  # noqa: E402

SUPPORTED_EXTS = (".bmp", ".png", ".jpg", ".jpeg", ".webp")


def collect_inputs(inputs, recursive=False):
    """展开输入列表为待处理的图片路径（保持稳定顺序）。"""
    files = []
    for raw in inputs:
        path = os.path.abspath(raw)
        if os.path.isfile(path):
            if path.lower().endswith(SUPPORTED_EXTS):
                files.append(path)
            else:
                print(f"跳过不支持的格式：{path}")
            continue
        if not os.path.isdir(path):
            print(f"跳过不存在的路径：{path}")
            continue
        if recursive:
            for root, dirs, names in os.walk(path):
                dirs.sort()
                for name in sorted(names):
                    if name.lower().endswith(SUPPORTED_EXTS):
                        files.append(os.path.join(root, name))
        else:
            for name in sorted(os.listdir(path)):
                full = os.path.join(path, name)
                if os.path.isfile(full) and name.lower().endswith(SUPPORTED_EXTS):
                    files.append(full)
    # 去重并保持顺序
    seen = set()
    unique = []
    for path in files:
        key = os.path.normcase(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return unique


def unique_path(path):
    """目标已存在时追加序号，避免覆盖已有文件。"""
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    index = 2
    while True:
        candidate = f"{stem}_{index}{ext}"
        if not os.path.exists(candidate):
            return candidate
        index += 1


def process_image(path, out_dir):
    """处理单张图片，返回 (输出路径列表, 跳过原因或 None)。"""
    image = QImage(path)
    if image.isNull():
        return [], "无法读取图片"
    pieces = image_crop.rectify_page(image)
    if not pieces:
        return [], "未检测到有效主体"
    base = os.path.splitext(os.path.basename(path))[0] or "image"
    outputs = []
    multi = len(pieces) > 1
    for index, piece in enumerate(pieces, 1):
        name = f"{base}_{index}.png" if multi else f"{base}.png"
        target = unique_path(os.path.join(out_dir, name))
        if not piece["work"].save(target, "PNG"):
            return outputs, f"保存失败：{target}"
        outputs.append(target)
    return outputs, None


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="周边扫描件自动裁剪：拆分多图、拉直、透明背景并导出 PNG。")
    parser.add_argument("inputs", nargs="+", help="图片文件或文件夹路径")
    parser.add_argument("-o", "--output", default=os.path.join(os.getcwd(), "auto_crop_out"),
                        help="输出目录（默认：当前目录下 auto_crop_out）")
    parser.add_argument("-r", "--recursive", action="store_true", help="递归扫描子文件夹")
    args = parser.parse_args(argv)

    files = collect_inputs(args.inputs, args.recursive)
    if not files:
        print("没有找到可处理的图片。")
        return 1

    out_dir = os.path.abspath(args.output)
    os.makedirs(out_dir, exist_ok=True)
    app = QApplication.instance() or QApplication([])

    started = time.time()
    total_pieces = 0
    skipped = []
    for index, path in enumerate(files, 1):
        name = os.path.basename(path)
        t0 = time.time()
        try:
            outputs, reason = process_image(path, out_dir)
        except Exception as exc:  # noqa: BLE001
            outputs, reason = [], f"处理异常：{exc}"
        if reason:
            skipped.append((name, reason))
            print(f"[{index}/{len(files)}] {name} → 跳过（{reason}）")
            continue
        total_pieces += len(outputs)
        names = "、".join(os.path.basename(out) for out in outputs)
        print(f"[{index}/{len(files)}] {name} → {names}（{time.time() - t0:.1f}s）")

    print(f"\n完成：{len(files) - len(skipped)}/{len(files)} 张，共导出 {total_pieces} 个 PNG，"
          f"耗时 {time.time() - started:.1f}s")
    print(f"输出目录：{out_dir}")
    if skipped:
        print("跳过：")
        for name, reason in skipped:
            print(f"  - {name}：{reason}")
    del app
    return 0 if not skipped else 2


if __name__ == "__main__":
    sys.exit(main())
