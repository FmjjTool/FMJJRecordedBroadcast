# 2026-12-17 运行时依赖锁低风险升级

## 范围与结论

仅升级 CPython 3.12 Windows AMD64 运行时锁中的 9 个低风险条目；PySide6、pydantic/pydantic-core、cryptography、playwright、pycryptodome 等高风险项保持不动。锁文件 `src/toolbox/dependency_lock.py` 仍为 57 包，依赖闭包无新增包。

## 变更清单

| 包 | 旧版本 | 新版本 | wheel 文件 | 字节数 | SHA-256 |
|---|---|---|---|---|---|
| qrcode | 8.2 | 8.3.1 | qrcode-8.3.1-py3-none-any.whl | 68622 | 2676ce398e63997f1b56398940dd7371188de4953c6443f42f4d039f17a0f905 |
| PyYAML | 6.0.3 | 6.0.5 | pyyaml-6.0.5-cp312-cp312-win_amd64.whl | 154977 | f570b8a68c24563f835c398a63114daabc93edac6d96500018bf944ebe6b3e17 |
| lxml | 6.1.3 | 6.2.1 | lxml-6.2.1-cp312-cp312-win_amd64.whl | 4067467 | 104de12ae0c6fae326225dd5f4b04e73226378acab0e4656b151515a7ab8fff7 |
| pillow-heif | 1.7.0 | 1.9.0 | pillow_heif-1.9.0-cp312-cp312-win_amd64.whl | 6633923 | a5386db4c006163f8b8b1196de9ff0ee7665745cd2c4e195ae23b5b003513f5d |
| numpy | 2.5.4 | 2.5.5 | numpy-2.5.5-cp312-cp312-win_amd64.whl | 12580189 | 919eb420662b0b4ba34889df503f3d5329775b0c1d5f7e5f5af4fba8315b1e30 |
| PyMuPDF | 2.0 | 2.2 | pymupdf-2.2-cp311-abi3-win_amd64.whl | 63054304 | c22e081d07d4b5596ca11c4fda6c8a6bd882205cebe956e063796672374a5e76 |
| pymupdf-layout | 2.0 | 2.2 | pymupdf_layout-2.2-py3-none-any.whl | 1043 | 098d17df7d7904fe1454a7d605539fd1d9098b876fd881b922fd9f8367245d5c |
| pymupdf4llm | 2.0 | 2.2 | pymupdf4llm-2.2-py3-none-any.whl | 1026 | 0e453094d318c5b21cd86ff328383b217d432b8b5c22869adbea823ea2303c27 |
| onnxruntime | 1.31.1 | 1.32.0 | onnxruntime-1.32.0-cp312-cp312-win_amd64.whl | 16698767 | efe7456952c243a05a53d5b8732953625144642c2f3989094277f6217f0c0c40 |

同步文件：`requirements.txt` 的 qrcode、PyYAML、lxml、pillow-heif、numpy、PyMuPDF、onnxruntime 下限；README 依赖示例；`THIRD_PARTY_NOTICES.md` 的对应版本与说明。

## 来源与完整性

- 全部来自官方 PyPI JSON（`https://pypi.org/pypi/<name>/<version>/json`）指向的 files.pythonhosted.org wheel。
- 9/9 wheel 实际下载后重新计算字节数与 SHA-256，与 PyPI 记录一致；证据见 `_smoking/dependency_upgrade_20261217/manifest.json`。
- 实际读取 wheel 内 `*.dist-info/METADATA` 的 License/License-Expression 与 Requires-Dist；依赖闭包仍为 57 包。
- OSV API 2026-12-17 对 9 个新版本查询：0 条命中（`_smoking/dependency_upgrade_20261217/osv.json`）。
- PyMuPDF 2.2：SEC-14 此前记录 2.0 使用 MuPDF 1.28.5、2.1 起使用 1.28.6 并含 CVE-2026-112036 公告；2.2 已跨过该版本范围。本轮未执行 PoC，不把包级 OSV 0 命中当作原生公告闭环。

## 验证

- `python -m py_compile src/toolbox/dependency_lock.py` 通过；`closure(LOCKED_PACKAGES)` 为 57 包，依赖闭包完整。
- `requirements.txt` 26 项逐项用 `SpecifierSet` 校验，全部包含新锁版本。
- 隔离 venv（`--system-site-packages`，仅复用宿主中本次未升级的包；9 个新 wheel 安装在该 venv 自身 site-packages）中：9 个版本读取正确；qrcode 生成二维码 330×330、YAML 解析、lxml XML 解析、pillow-heif 1.9.0 导入、numpy 数组计算、PyMuPDF 写入并读回 PDF 文本、onnxruntime 导入及 CPU provider 均通过。
- 同一 venv 中实际业务模块 `toolbox.certificate_engine`、`toolbox.tcdoc.proofreading.reader_documents`、`toolbox.image_sorter_media` 导入通过；`verify_runtime_lock()` 返回 True。
- 未覆盖：未重跑全部 57 包离线安装；PySide6/pydantic/cryptography/playwright/pycryptodome 高风险项未升级；新版本完整许可材料与原生闭包复核未重做；未构建、未打包、未发布。