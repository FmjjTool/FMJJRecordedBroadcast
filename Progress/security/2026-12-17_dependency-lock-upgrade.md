# 2026-12-17 运行时依赖锁升级记录

## 范围与结论

本记录包含同日六批升级：第一批 9 个低风险条目；第二批 3 个中风险条目（httpx 0.29.0、cryptography 51.0.1、playwright 1.66.0）；第三批 2 个 pydantic 条目（pydantic 2.14.4、pydantic-core 2.50.5）；第四批 1 个 pycryptodome 条目（4.8.0）；第五批 PySide6 6.12.1（更新 pyside6/essentials/addons/shiboken6，新增 pyside6-webengine/pyside6-pdf 6.12.1.140）；第六批 12 个传递依赖全量更新到最新。固定集合由 57 包变为 59 包，依赖闭包完整。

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

playwright 1.66.0 的 wheel METADATA 仅声明 `greenlet`，wheel 内未再引用 `pyee`；`pyee` 条目暂保留在固定集合中但不再作为 playwright 的依赖边。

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

## 第五批：PySide6（4 个升级 + 2 个新增）

| 包 | 旧版本 | 新版本 | wheel 文件 | 字节数 | SHA-256 |
|---|---|---|---|---|---|
| pyside6 | 6.11.2 | 6.12.1 | pyside6-6.12.1-cp310-abi3-win_amd64.whl | 3641 | 16e83d63c1d859e028c0073459119afeed041fd37d6d3bd04915460e1bdfedc6 |
| pyside6-essentials | 6.11.2 | 6.12.1 | pyside6_essentials-6.12.1-cp310-abi3-win_amd64.whl | 81906382 | b5b31abbf2d5c64e8b756d81b198744ef62b0a3c47f0e33ca87523fdd369a9ea |
| pyside6-addons | 6.11.2 | 6.12.1 | pyside6_addons-6.12.1-cp310-abi3-win_amd64.whl | 40544147 | 14c5264550e47d0a0647cee989bb1568021c37c8cec976c39a492a14e9ca2bb7 |
| shiboken6 | 6.11.2 | 6.12.1 | shiboken6-6.12.1-cp310-abi3-win_amd64.whl | 1284082 | 2f1946526681a6b18c5cb9bc3dd40c30d1eb1e074d5ae092ab05ecdd9b50b8ff |
| pyside6-pdf | 新增 | 6.12.1.140 | pyside6_pdf-6.12.1.140-cp310-abi3-win_amd64.whl | 2988697 | e52e2bdac52639e09ad5067ef7b1e91f3a1dc992107658e1f500ff2b35bd4f75 |
| pyside6-webengine | 新增 | 6.12.1.140 | pyside6_webengine-6.12.1.140-cp310-abi3-win_amd64.whl | 131976157 | 53e48784eb270d75e2f6551bcb7285a9774f2a645c75d9be1f001d45caea65b6 |

## 第六批：全量传递依赖最新（12 个）

| 包 | 旧版本 | 新版本 | wheel 文件 | 字节数 | SHA-256 |
|---|---|---|---|---|---|
| anyio | 4.15.1 | 4.16.0 | anyio-4.16.0-py3-none-any.whl | 134521 | c66ae634e0b8228396b801741beb3294326d4b6102f7bba4041c0dfb58c29026 |
| charset-normalizer | 3.5.1 | 3.5.3 | charset_normalizer-3.5.3-cp312-cp312-win_amd64.whl | 214472 | 40b2ba91f0851aa864994b3c7022e4d96d09026717e6a72e44410d6fb3a74a13 |
| flatbuffers | 25.12.19 | 26.12.11 | flatbuffers-26.12.11-py3-none-any.whl | 30962 | d66fbef33012bcb895eed8254f91ced8c3d5ef4ed6019ae3fe96195edd53e6b3 |
| idna | 3.19 | 3.22 | idna-3.22-py3-none-any.whl | 70668 | 31a31af1332d71003834bba75d6ace36b5c68932a27e803d745d3fb0e78988e4 |
| markdown-it-py | 4.2.0 | 4.4.0 | markdown_it_py-4.4.0-py3-none-any.whl | 100181 | 54aabf22be5c222fb6267aa11bed4c616658c7cee1ba0dc9bd87a1e3258395ad |
| packaging | 26.3 | 26.4 | packaging-26.4-py3-none-any.whl | 140049 | 81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2 |
| protobuf | 7.36.2 | 7.37.0 | protobuf-7.37.0-py3-none-any.whl | 181459 | 34913c332e903b77d163aa93648243d050ad93687dae8fdd4ea88a0a88911e6f |
| pycparser | 3.0 | 3.12 | pycparser-3.12-py3-none-any.whl | 62600 | a076f3f489b39b43ed13563a1dafe42447445bec2e294154ec5c57fcdda4c85e |
| pyee | 13.0.1 | 16.1.0 | pyee-16.1.0-py3-none-any.whl | 17220 | 45aaa35313906a780c539bd640ffba106d86dd63d3fd46b76d718bd611682995 |
| soupsieve | 4.1.3 | 4.1.5 | soupsieve-4.1.5-py3-none-any.whl | 62697 | dc826c879da19a5f4bac5bc326dbf02972eaae9fb63da33737ffa176112e073e |
| typing-inspection | 0.4.4 | 0.4.5 | typing_inspection-0.4.5-py3-none-any.whl | 14874 | bc210535442b39e1bf2805e0c7a17dfd6a4ace760c84c7f7d16245d23a6b1c39 |
| urllib3 | 2.8.0 | 2.8.1 | urllib3-2.8.1-py3-none-any.whl | 137362 | 12e17a1ecf5a4b92c85b50e43c624b039033bf0ffadb98f77cd8e53fa57b0435 |

同步文件：`requirements.txt` 对应顶层包下限（pydantic-core 上界调整为 `<2.51`，PySide6 下限提升到 6.12.1）；README 依赖示例；`THIRD_PARTY_NOTICES.md` 版本说明；`src/toolbox/dependency_lock.py` 共 33 条记录，固定集合 59 包；`build.py` 隐私扫描白名单同步更新 6 个已知公开文件哈希。

## 来源与完整性

- 全部来自官方 PyPI JSON（`https://pypi.org/pypi/<name>/<version>/json`）指向的 files.pythonhosted.org wheel。
- 六批共 33/33 wheel 实际下载后重新计算字节数与 SHA-256，与 PyPI 记录一致；证据见 `_smoking/dependency_upgrade_20261217/manifest.json`、`medium/manifest.json`、`high/manifest.json`、`pyside6/manifest.json`、`latest/manifest.json`。
- 实际读取 wheel 内 `*.dist-info/METADATA` 的 License/License-Expression 与 Requires-Dist；固定集合扩为 59 包后依赖闭包完整。
- OSV API 2026-12-17 对 33 个新版本查询：0 条命中（对应 `osv.json`、`medium/osv.json`、`high/osv.json`、`pyside6/osv.json`、`latest/osv.json`）。
- PyMuPDF 2.2：SEC-14 此前记录 2.0 使用 MuPDF 1.28.5、2.1 起使用 1.28.6 并含 CVE-2026-112036 公告；2.2 已跨过该版本范围。本轮未执行 PoC，不把包级 OSV 0 命中当作原生公告闭环。
- PySide6 6.12.1 元包要求 `PySide6_WebEngine==6.12.1.140` 与 `PySide6_Pdf==6.12.1.140`；项目未使用 WebEngine，但为保持元包依赖完整，锁新增这两个包。

## 验证

- `python -m py_compile src/toolbox/dependency_lock.py` 通过；`closure(LOCKED_PACKAGES)` 为 59 包，依赖闭包完整。
- `requirements.txt` 26 项逐项用 `SpecifierSet` 校验，全部包含新锁版本。
- 隔离 venv（`--system-site-packages`，仅复用宿主中本次未升级的包；33 个新 wheel 安装在该 venv 自身 site-packages）中：六批版本读取正确；qrcode 生成二维码 330×330、YAML 解析、lxml XML 解析、pillow-heif 1.9.0 导入、numpy 数组计算、PyMuPDF 写入并读回 PDF 文本、onnxruntime 导入及 CPU provider、httpx URL、cryptography Fernet 加解密、playwright sync/async API 导入、pydantic `SongInfo` 构造与 `model_dump`、pycryptodome AES/Padding 加解密、PySide6 6.12.1 QApplication 离屏构造、QtWebEngineWidgets/QtPdf 导入、httpx/requests/protobuf/cffi 导入均通过。
- 同一 venv 中实际业务模块 `toolbox.certificate_engine`、`toolbox.tcdoc.proofreading.reader_documents`、`toolbox.image_sorter_media` 导入通过；`verify_runtime_lock()` 返回 True。
- Playwright 驱动版本守卫 `src/toolbox/browser_process.py` 使用 `_SUPPORTED_VERSIONS={1.62.0,1.66.0}` 兼容宿主旧环境与升级后环境；`PW_CLI_DISPLAY_VERSION` 读取实际安装版本；宿主 1.62.0 验证 115 个驱动文件、隔离 venv 1.66.0 验证 129 个驱动文件均通过。
- `build.py` 隐私扫描白名单已更新 playwright 1.66.0 与 PySide6 6.12.1 的 6 个文件哈希/字节数，并用 `_privacy_file` 实际扫描这 6 个文件通过（105,922,091 字节）。
- 未覆盖：未重跑全部 59 包离线安装；新版本完整许可材料、WebEngine/Pdf 原生闭包与最终分发验收未重做；未构建、未打包、未发布。