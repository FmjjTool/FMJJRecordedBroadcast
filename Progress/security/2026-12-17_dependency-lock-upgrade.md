# 2026-12-17 运行时依赖锁升级记录

## 范围与结论

本记录包含同日四批升级：第一批 9 个低风险条目；第二批 3 个中风险条目（httpx 0.29.0、cryptography 51.0.1、playwright 1.66.0）；第三批 2 个 pydantic 条目（pydantic 2.14.4、pydantic-core 2.50.5）；第四批 1 个 pycryptodome 条目（4.8.0）。PySide6 高风险项仍保持不动，留待单独批次。锁文件 `src/toolbox/dependency_lock.py` 仍为 57 包，依赖闭包无新增包。

## 第一批：低风险（9 个）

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

## 第二批：中风险（3 个）

| 包 | 旧版本 | 新版本 | wheel 文件 | 字节数 | SHA-256 |
|---|---|---|---|---|---|
| httpx | 0.28.1 | 0.29.0 | httpx-0.29.0-py3-none-any.whl | 73532 | 6734dcf742ced6e8018e45d3f9f7728975b6b3e1085a24f3e2c056069d858bd1 |
| cryptography | 50.0.1 | 51.0.1 | cryptography-51.0.1-cp311-abi3-win_amd64.whl | 3968981 | 4cff43c6fde29acf0466adca952a9be5832e08fc4486d2e2bc500578b15c4854 |
| playwright | 1.62.0 | 1.66.0 | playwright-1.66.0-py3-none-win_amd64.whl | 42725282 | 7e5dc3ecbe73242f85dc0379dcb18f39938a9ab2463cc960662bd7cd3becaf7d |

playwright 1.66.0 的 wheel METADATA 仅声明 `greenlet`，wheel 内未再引用 `pyee`；为保持 57 包固定集合不变，`pyee` 条目暂保留但不再作为 playwright 的依赖边。

## 第三批：pydantic（2 个）

| 包 | 旧版本 | 新版本 | wheel 文件 | 字节数 | SHA-256 |
|---|---|---|---|---|---|
| pydantic | 2.13.5 | 2.14.4 | pydantic-2.14.4-py3-none-any.whl | 494865 | 653a2ad9f6d8858529c77c72717d0ea991d6c6837fe683246b2f4b2bbfc3fadc |
| pydantic-core | 2.46.5 | 2.50.5 | pydantic_core-2.50.5-cp312-cp312-win_amd64.whl | 2269672 | baa107902f8e38011a5f79836d905eb6bfaac1d4b0bd09fc86509b711d0b09c8 |

pydantic 2.14.4 要求 `pydantic-core==2.50.5`、`typing-extensions>=4.16.0`、`typing-inspection>=0.4.4`，现有锁版本均满足。

## 第四批：pycryptodome（1 个）

| 包 | 旧版本 | 新版本 | wheel 文件 | 字节数 | SHA-256 |
|---|---|---|---|---|---|
| pycryptodome | 3.23.0 | 4.8.0 | pycryptodome-4.8.0-cp39-abi3-win_amd64.whl | 2030413 | c8898b32d09d64b8101f02092f398e4754436a979c3d2a7897cfa8af2bccf008 |

同步文件：`requirements.txt` 对应顶层包下限（pydantic-core 上界调整为 `<2.51`）；README 依赖示例；`THIRD_PARTY_NOTICES.md` 版本说明；`src/toolbox/dependency_lock.py` 共 15 条记录。

## 来源与完整性

- 全部来自官方 PyPI JSON（`https://pypi.org/pypi/<name>/<version>/json`）指向的 files.pythonhosted.org wheel。
- 四批共 15/15 wheel 实际下载后重新计算字节数与 SHA-256，与 PyPI 记录一致；证据见 `_smoking/dependency_upgrade_20261217/manifest.json`、`medium/manifest.json`、`high/manifest.json`。
- 实际读取 wheel 内 `*.dist-info/METADATA` 的 License/License-Expression 与 Requires-Dist；依赖闭包仍为 57 包。
- OSV API 2026-12-17 对 15 个新版本查询：0 条命中（对应 `osv.json`、`medium/osv.json`、`high/osv.json`）。
- PyMuPDF 2.2：SEC-14 此前记录 2.0 使用 MuPDF 1.28.5、2.1 起使用 1.28.6 并含 CVE-2026-112036 公告；2.2 已跨过该版本范围。本轮未执行 PoC，不把包级 OSV 0 命中当作原生公告闭环。

## 验证

- `python -m py_compile src/toolbox/dependency_lock.py` 通过；`closure(LOCKED_PACKAGES)` 为 57 包，依赖闭包完整。
- `requirements.txt` 26 项逐项用 `SpecifierSet` 校验，全部包含新锁版本。
- 隔离 venv（`--system-site-packages`，仅复用宿主中本次未升级的包；15 个新 wheel 安装在该 venv 自身 site-packages）中：四批版本读取正确；qrcode 生成二维码 330×330、YAML 解析、lxml XML 解析、pillow-heif 1.9.0 导入、numpy 数组计算、PyMuPDF 写入并读回 PDF 文本、onnxruntime 导入及 CPU provider、httpx URL、cryptography Fernet 加解密、playwright sync/async API 导入、pydantic `SongInfo` 构造与 `model_dump`、pycryptodome AES/Padding 加解密均通过。
- 同一 venv 中实际业务模块 `toolbox.certificate_engine`、`toolbox.tcdoc.proofreading.reader_documents`、`toolbox.image_sorter_media` 导入通过；`verify_runtime_lock()` 返回 True。
- 未覆盖：未重跑全部 57 包离线安装；PySide6 高风险项未升级；新版本完整许可材料与原生闭包复核未重做；未构建、未打包、未发布。