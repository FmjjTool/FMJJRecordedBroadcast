# 扫描件批处理脚本（scan_batch）

本目录收录 2026-12-22 至 2026-12-24 扫描件全量处理批次（372 张源扫描、543 件逐张输出、30 组互补合并图）使用的处理脚本与配置数据，从过程目录 `_smoking/scan_analysis/batch_continue/` 整理入库。

## 目录内容

- `batch_continue/`：主流程与复核脚本
  - `batch_pipeline.py`：按分类与边界配置导出逐张透明 PNG、处理记录、预览和对照图。
  - `final_catalog.py`：修复 PNG 的 DPI 元数据、校验源/成品/合并记录、生成总览 HTML、清单与链接校验。
  - `write_delivery_notes.py`：生成交付说明 `处理说明.md`。
  - `audit_v2/`：第二轮全量复查与边界修订脚本（候选生成、合并图重建、候选提升、待精修复核、`finalize.py` 一键收尾等）。
  - 顶层 `classify_*.json`、`*_boundaries.json`、`*_orientation.json`：分件分类、逐图边界多边形与方向配置。
- `inventory.json`：372 张源扫描的只读基线清单（文件名、尺寸、SHA-256）。
- `superseded_native_outputs/final_20261222/archive_manifest.json`：过程文件归档清单（`write_delivery_notes.py` 校验用）。

## 运行环境

- Python 3.12
- 依赖：`numpy`、`Pillow`、`opencv-python-headless`、`scipy`
- `batch_pipeline.py` 会优先加载 `batch_continue/vendor`（若本地存在），否则从当前 Python 环境导入 `cv2`。

## 默认输入与输出

脚本中的默认路径保持原批次设置：

- 源扫描（只读）：`D:/扫描件`
- 成品输出：`D:/扫描件处理_全量_20261222`

迁移到其它目录时修改 `batch_pipeline.py`、`final_catalog.py` 顶部的 `SOURCE` / `DEST` 常量。

## 常用入口

```powershell
# 按编号重导出（示例：重新导出 0007、0010）
python scan_batch/batch_continue/batch_pipeline.py --numbers 7,10 --refresh

# 元数据修复 / 校验 / 总览生成 / 链接检查
python scan_batch/batch_continue/final_catalog.py --metadata --verify --catalog --links

# 完整收尾流程（元数据 → 校验 → 总览 → 链接 → 交付说明 → 合并总览图）
python scan_batch/batch_continue/audit_v2/finalize.py
```

## 说明

- 原扫描只读：导出脚本只读取 `D:/扫描件`，不会覆盖源文件。
- 成品保持原像素密度与实物比例，仅做旋转/平移，不缩放、不拉伸、不透视。
- 透明材料（透明文件夹、透明袋、透明尺等）内部底色与源扫描截断按交付说明标注为材质限制；边界配置 `audit_boundaries.json` 中对已复核为“无安全可裁扫描台余量”的条目保留保守边界。
- `audit_v2/` 与各 `*_diagnostics` 目录下的部分脚本是复核阶段的一次性辅助脚本，运行时依赖未入库的候选图/诊断输出；主流程脚本与边界配置已完整入库。
- 本目录只包含脚本与文本/JSON 配置，不包含源扫描、成品 PNG、过程诊断大文件或真实凭据。