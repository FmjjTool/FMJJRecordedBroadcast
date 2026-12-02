# SEC-14 许可与构建工具 vendor 证据复核（2026-12-02）

本文为审查交付；原始证据根为 `_smoking/sec14_licenses_completion_20261202/`，下文文件名均相对该目录。原稿SHA-256 `7b344631c895cb92e64169da3ca03a4683c4f068b0ef2f38e80a52583f7d3292`；222项hash/结构复核通过。17:42顶层OSV零命中未涵盖稍后官方补查确认的lxml公告及MuPDF原生公告，见[原生补查](2026-12-02_sec14-native-review.md)；不得把它解释为当前57包没有已知上游安全问题。下文“本目录不入库”指原始ignored取证目录，本文作为整理后的Markdown审查交付入库。

本批只读审查代码、锁文件和已下载的官方固定 wheel，并将公开 HTTP 原始响应与提取文本写入本独占目录。未启动应用、未安装包、未构建/发布、未读取或修改真实配置/Cookie。主 Agent 负责专项报告、NOTICES、日报和提交，本目录不入库。

## 审计范围与已经完成的子项

- 冻结基线为用户授权的 main@cb921162；root 合并后 86e54147 的两个锁文件、build.py、LICENSE、THIRD_PARTY_NOTICES.md 与其相同。本批不引入后续 main WIP。
- 精确运行锁 57 行、构建锁 8 行；packaging 重复，合计 64 个唯一 name/version。65 行固定 wheel 均实际重新计算 SHA-256，与锁一致；65 份顶层 METADATA 全部读取。没有使用宿主安装版代替固定 wheel。
- 运行时 57 包中 54 包有许可候选，共 115 个路径；88 条 License-File 全部解析到 wheel 中现有文件。构建 8 包全部有候选，共 67 个路径；30 条 License-File 全部解析。总计 182 个许可候选路径，正文均已提取，按 SHA-256 命名保存；这些数量不是唯一许可证数量。历史 114 与本批 115 的差异是 pywin32 声明 isapi/README.txt 在根目录与 dist-info/licenses 下各有一份，本批同时索引。
- 运行时 21 包、构建 3 包有本批识别的原生/可执行/模型/字体文件；逐文件路径和大小已登记。此计数只按固定 wheel 文件后缀，不代替编译依赖 provenance 或实际发行清单。
- 最新顶层 OSV 查询：2026-12-02 17:42:27（北京时间），64 个唯一精确版本返回 64 结果，0 命中；原始响应 205 bytes，SHA-256 de4eed3305872924d5b397a299fcc60e261d068739477fe0055547eb1e759095。仅覆盖 PyPI 包级记录。
- 最新工具内嵌 OSV 查询：2026-12-02 17:43:12（北京时间），30 个版本返回 30 结果，4 包命中、16 个 OSV ID、按 alias 去重 9 项；原始响应 1229 bytes，SHA-256 6233feca1a4edba0de568483e070807a8c7db7e6540a8f8f98e901a4cb30d1ae。原始请求/响应、16 份公告全文、去重组及源码边界均保留。

`wheel-inventory.json` 是完整逐包/逐文件证据，`summary.json` 是盘点摘要，`http-manifest.json` 记录首批 25 个来源的精确 URL、时间、响应 hash、解码 hash 与 Git blob 校验，全部 HTTP 200。追加来源与失败分别见 `http-additional*-manifest.json`；原始响应不把网络错误写成上游无许可。

## L-01 pillow-heif 1.7.0

已完成：wrapper BSD-3-Clause、固定 wheel 的 LICENSES_bundled.txt、libheif 1.23.3 同 tag COPYING、libde265 实际 1.1.1 同 tag COPYING、实际 x265 短修订对应源码授权均已取得。libheif 和 libde265 库为 LGPLv3，示例/部分 wrapper 为 MIT。x265 e9b8812 在新的官方 Multicorewareinc/x265 仓库解析为 e9b88125dc21393b3fd8d68e98083bdfb89778a8；该修订 source/x265.h 明示 GPL-2.0-or-later。不能再沿用“实际 4.3 来源只有 404、只取得 4.2 授权”的旧结论，也不能把 COPYING 的 GPLv2 全文等同 GPL2-only 授予。

具体证据：source/x265.h 115431 bytes，SHA-256 93bca0706e247d93dc68f9c4f46baf21c050b8f047412a27426ad94b9108a720；COPYING 18120 bytes，SHA-256 d8afb1bcc7a2cfc603683b168d6987ef0a48e59e0da3693bf55c5d33b67e2b49。官方 4.3 source tar 的发布摘要为 83c53e4c8bbb8f1e33ed59e10a7d621d1d7801ca853910c3eb41f038b8ffb121，与 MSYS2 6957a18 recipe 一致。此处没有重新下载 tar 或重编译，release 摘要相同不等同已验证 wheel DLL 字节由该 tar 构建。

版本差异已有明确配方依据：pillow-heif v1.7.0 的 Windows wheels 流程启用 MSYS2 update 并运行 makepkg --syncdeps；Windows PKGBUILD 只固定 libheif 1.23.3，未锁 x265/libde265 依赖版本。Linux/macOS build_libs.py 才固定 x265 4.2、libde265 1.1.2。因此不能把 Linux/macOS 的固定声明直接用于 Windows 实际 4.3+1-e9b8812 / 1.1.1。

真实剩项：实际 DLL 对应的 MSYS2 包修订、补丁、编译/链接配置与 GCC runtime 例外闭包；与实际产品一起提供适用许可、对应源码和所选 GPL3/LGPL3 路径所需的安装/组合材料。本批没有完整二进制重建或最终分发证据，L-01 整组未关闭。

## L-02 PyMuPDF 2.0 / MuPDF 1.28.5

已完成：精确 PyMuPDF tag 2.0 的 COPYING、README、setup.py 和完整 tree，以及 MuPDF 1.28.5 COPYING 已取得。PyMuPDF COPYING 是完整 AGPLv3，34520 bytes，SHA-256 57c8ff33c9c0cfc3ef00e650a1cc910d7ee479a8bc509f6c9209a7c2a11399d6；wheel 中 64 bytes 的短 COPYING 不再是唯一许可证据。

开源路径已明确：项目 LICENSE 为 GPLv3；AGPLv3 section 13 允许与 GPLv3 作品链接/组合，分别保留各部分适用条款。因此不能以“没有额外商业许可证明”作为必然缺口，也不需要擅自改项目许可证。按已有开源路径落实条件即可。

真实剩项：固定 wheel 包含的实际 MuPDF/4llm/layout 源码及修改/构建闭包、完整许可/著作权保留、二进制分发对应源码提供安排，以及实际修改/远程网络交互触发的 section 13 源码提供条件核验。不能把“仓库有 AGPL 文本或源码链接”直接写为全部义务已履行；也不能在未分析具体使用方式时泛称任何使用都必然触发远程源码提供。

新增原生公告：CNA 原始记录 CVE-2026-112036 明列 MuPDF 1.28.0–1.28.5 的 signature-locking double free。官方 PyMuPDF release 2.0 使用 MuPDF 1.28.5；2.1 使用 1.28.6；最新 2.2 发布于 2026-11-25。源码直接入口为 certificate_engine.load_document_text PDF 分支和 proofreading reader_documents._pdf 的文档读入/文本提取。未找到显式签名 API，不能据此排除底层读入的间接触发；不能只按版本号推定 1.28.6 已包含给定修补 commit。本批没有执行 PoC。漏洞与许可两项分别登记，包级 OSV 0 命中不能覆盖该 MuPDF 公告。

## L-03 Qt / PySide6 6.11.2

已完成：精确 pyside-setup 6.11.2 的 LGPL3/GPL3 全文及其 hash 已留存；额外取得 Qt 6.11.2 的 Core、Multimedia、Svg、SpatialAudio 源码头授权表达式。前三组样本允许 LGPL3 / GPL2 / GPL3 / Commercial；SpatialAudio 样本允许 LGPL3 / GPL3 / Commercial。原 build.py 明列拟保留 Core、Gui、Widgets、Network、Svg、OpenGL、OpenGLWidgets、Concurrent、Multimedia、MultimediaWidgets、SpatialAudio DLL，并非所有模块未知。

项目既有 GPL3 可采用这些模块的 GPL3 路径。不要同时把备选 LGPL 组合方式的库替换/重链接要求当作 GPL3 路径的必然额外条件；若采用 LGPL 路径再单独核 LGPL section 4。

真实剩项：最终保留的全部 Qt DLL、插件、FFmpeg/native backend 和第三方组成；它们各自的授权/声明/对应源码；实际产品的许可与著作权保留、适用源码和安装信息提供。样本头及两份全文不能证明整个 compiled closure 已覆盖，尚无实际构建产物，L-03 整组未关闭。

## L-04 flatbuffers 25.12.19

已完成：同 tag 的 Apache2 LICENSE 与 Git blob hash 已验证；完整递归 tree truncated=false，许可候选只有 LICENSE、dart/LICENSE、swift/LICENSE，没有 NOTICE 路径。本批已完成“全文取得”和“同 tag 是否有遗漏 NOTICE”的源码调查，不再维持单次根 NOTICE 404 的不确定状态，不要求补造上游没有的 NOTICE。

真实剩项：Apache2 许可及原版权声明随实际产品保留的验证。wheel 自身无独立许可文件；最终产品未构建，L-04 分发验收尚未关闭。

## L-05 PyMuPDF 2.0 companions

已完成：两个精确 PyPI 2.0 metadata 均实读，确认只是三个 metadata 文件的占位 wheel，无 Python/native 代码。不能把旧 1.x 代码作为实际分发内容，也不能把无许可字段解释为公有领域。

pymupdf4llm 的官方 tag 2.0 具有完整 AGPLv3 LICENSE（34523 bytes，SHA-256 8486a10c4393cee1c25392769ddd3b2d6c242d6ec7928e1414efff7dfb2f07ef），其 README 与 PyPI 描述一致，明确是升级兼容空包、原代码已迁入 PyMuPDF2.x。故已有精确上游开源授权文字与占位用途证据，不能再笼统称两个 companion 都完全找不到官方许可。tag2.0 setup.py 顶部拒绝独立构建，其下旧逻辑不能当实际 placeholder 生成配方；本批未重建 wheel。

真实剩项：pymupdf-layout 2.0 占位元数据的明确上游授权/生成来源仍未取得；pymupdf-layout 仓库 URL 现重定向到 Layout-Demos，其 MIT 许可证不能据此覆盖占位 wheel 或实际 layout 原生实现。pymupdf4llm 精确 tag 的许可证据已补足，但 wheel 的生成映射及随产品材料仍需最终验收。L-05 为部分推进。

## L-06 构建工具、内嵌组件和实际发行物

固定 8 个构建包的许可文件均已提取。PyInstaller 6.22.3 COPYING 明确 GPL2-or-later 和 bootloader exception；runtime hooks、fake runtime modules 为 Apache2，isolated 子模块另有 MIT 选项。hooks-contrib 2026.7 COPYING 明确普通 hooks GPL2-or-later、runtime hooks Apache2。可以关闭其“元数据不完整故授权未知”的文字调查；必须按实际嵌入内容保留适用材料，例外不豁免被单独分发/修改的工具部分。

其余构建顶层许可为 altgraph MIT、packaging Apache2 OR BSD2、pefile MIT、pip MIT、pywin32-ctypes BSD3、setuptools MIT；pip 的 42 个和 setuptools 的 17 个许可候选覆盖随 wheel 收到的 vendor 声明，不能用顶层 MIT 概括全部 vendor 条件。autocommand 的 LGPL3 等内嵌许可必须按实际使用/分发方式单独保留。

真实剩项：build.py 没有明确把根 LICENSE、THIRD_PARTY_NOTICES 和专项声明连接成可验证的最终产物收集链；未生成标准版/FULL/安装器，不能据“递归安装规则会复制 dist”证明文件已在 dist。CPython、Windows runtime、编译器、Inno Setup 不属于 8 个 PyPI 构建包；原生/解释器依赖、可选 FFmpeg/ASR/mihomo/llama/模型的各实际分发闭包另核。外部可选下载、用户自行选择程序与本次标准产物应按真实包含范围区分，不把未分发组件一律算入当前包；也不能用“可选”豁免实际下载并再分发的材料。FULL 现有门禁不允许绕过。

## 工具 vendor 漏洞边界

固定 pip 26.2.1 的 vendor.txt 包含 certifi 2026.6.17、msgpack 1.1.2、urllib3 2.7.0 和 setuptools 70.3.0；它们不同于应用运行锁中的新版本。

| 包级命中 | alias 去重后公告 | 实际固定 wheel 的边界 |
| --- | --- | --- |
| certifi 2026.6.17 | GHSA-6q48-6c7w-9gw2 / PYSEC-2026-4320 | pip 内确有 CA bundle 和 certifi 代码，TLS 使用条件须按实际 pip session/信任设置核定；未证明全局不可达 |
| msgpack 1.1.2 | CVE-2026-57585、CVE-2026-114613 | pip 内只有纯 Python fallback，无 _cmsgpack 扩展；init 失败回退，CacheControl 调用一次性 loads。已查明不能把两个 C 扩展/复用 C Unpacker 公告直接判为该 pip wheel 的可触发漏洞；CVE-2026-114613 公告明确 pure fallback 不表现该泄漏。未执行恶意输入 |
| setuptools 70.3.0 | CVE-2025-47273、CVE-2026-59890、GHSA-xmj3-9gf7-h52w | vendor.txt 名称代表 pip 的 pkg_resources 子集；ZIP 不含 setuptools/package_index.py、setuptools/wheel.py、setuptools/command/sdist.py。不能把完整 setuptools70.3 的三项实现级漏洞套用到此子集。真实顶层 setuptools84.1 已修复上述范围；setuptools 内 vendor wheel 为0.46.3，并非全份 setuptools70.3 |
| urllib3 2.7.0 | CVE-2026-97687、CVE-2026-97688、CVE-2026-97689 | pip 确实内嵌 urllib3 并由 vendored requests 调用；HTTPS代理TLS、解压Deflate流和chunked首行三个条件须分别分析。顶层应用urllib3升级不修复pip vendor；当前仅有静态边界证据，不宣布工具网络全安全 |

`vendor_sources/` 保存固定 ZIP 路径全表及相关源文件，`vendor-source-manifest.json` 给出精确来源、字节数与 hash。OSV alias 去重保留 API 的原始命中，不为静态筛除删改响应；包级命中和实现适用性分别记录。

## 结论

本批已经完成固定 57+8 wheel 的现有许可文件/声明完整性盘点、精确上游全文补证、64 顶层与 30 vendor 最新 OSV，以及上述可达性边界核查。多个旧“未取得/未知”子项应改为已取证。实际二进制 provenance、完整原生/vendor 闭包、对应源码/安装材料提供、最终产品保留和构建安装验收仍有真实缺口，不能据本批材料宣称 SEC-14 全部关闭。

完整逐包矩阵及 HTTP 索引附在本文件后面。

## 附录A：完整固定包矩阵

许可栏是固定 wheel 的声明；内嵌许可证、候选逐字节内容和 License-File 解析以 wheel-inventory.json 为准，不把该栏视为全部闭包的统一授权。

### 运行时57包

| 名称 | 固定版本 | wheel声明/元数据 | 许可候选路径数 | License-File数 | native/可执行等路径数 |
| --- | --- | --- | ---: | ---: | ---: |
| annotated-types | 0.8.0 | MIT | 1 | 1 | 0 |
| anyio | 4.15.1 | MIT | 1 | 1 | 0 |
| beautifulsoup4 | 4.15.0 | MIT License | 2 | 2 | 0 |
| certifi | 2026.11.20 | MPL-2.0 | 1 | 1 | 0 |
| cffi | 2.1.1 | MIT-0 | 1 | 1 | 1 |
| charset-normalizer | 3.5.1 | MIT | 1 | 1 | 2 |
| colorama | 0.4.6 | BSD License | 1 | 1 | 0 |
| cryptography | 50.0.1 | Apache-2.0 OR BSD-3-Clause | 3 | 3 | 1 |
| et-xmlfile | 2.0.0 | MIT | 3 | 3 | 0 |
| flatbuffers | 25.12.19 | Apache 2.0 | 0 | 0 | 0 |
| greenlet | 3.5.6 | MIT AND PSF-2.0 | 2 | 2 | 3 |
| h11 | 0.16.0 | MIT | 1 | 1 | 0 |
| httpcore | 1.0.9 | BSD-3-Clause | 1 | 1 | 0 |
| httpx | 0.28.1 | BSD-3-Clause | 1 | 0 | 0 |
| idna | 3.19 | BSD-3-Clause | 1 | 1 | 0 |
| lxml | 6.1.3 | BSD-3-Clause | 2 | 2 | 7 |
| markdown-it-py | 4.2.0 | MIT License | 2 | 2 | 0 |
| mdurl | 0.1.2 | MIT License | 1 | 0 | 0 |
| mutagen | 1.48.1 | GPL-2.0-or-later | 1 | 1 | 0 |
| networkx | 3.7 | BSD-3-Clause | 1 | 1 | 0 |
| numpy | 2.5.4 | BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | 20 | 17 | 42 |
| onnxruntime | 1.31.1 | MIT License | 2 | 0 | 6 |
| openpyxl | 3.1.5 | MIT | 1 | 1 | 0 |
| packaging | 26.3 | Apache-2.0 OR BSD-2-Clause | 3 | 3 | 0 |
| pillow | 13.0.0 | MIT-CMU | 1 | 1 | 8 |
| pillow-heif | 1.7.0 | BSD-3-Clause | 2 | 2 | 7 |
| playwright | 1.62.0 | Apache-2.0 | 8 | 1 | 4 |
| protobuf | 7.36.2 | 3-Clause BSD License | 1 | 0 | 1 |
| psutil | 7.2.2 | BSD-3-Clause | 1 | 1 | 1 |
| pycparser | 3.0 | BSD-3-Clause | 1 | 1 | 0 |
| pycryptodome | 3.23.0 | BSD, Public Domain | 2 | 2 | 42 |
| pycryptodomex | 3.24.2 | BSD, Public Domain | 2 | 2 | 42 |
| pydantic | 2.13.5 | MIT | 1 | 1 | 0 |
| pydantic-core | 2.46.5 | MIT | 1 | 1 | 1 |
| pyee | 13.0.1 | MIT | 1 | 1 | 0 |
| pygments | 2.21.0 | BSD-2-Clause | 2 | 2 | 0 |
| pymupdf | 2.0 | Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial License | 1 | 0 | 24 |
| pymupdf-layout | 2.0 | 未声明；见候选全文/专项L项 | 0 | 0 | 0 |
| pymupdf4llm | 2.0 | 未声明；见候选全文/专项L项 | 0 | 0 | 0 |
| pyside6 | 6.11.2 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | 1 | 1 | 0 |
| pyside6-addons | 6.11.2 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | 1 | 1 | 181 |
| pyside6-essentials | 6.11.2 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | 1 | 1 | 239 |
| python-docx | 1.2.0 | MIT | 1 | 1 | 0 |
| pywin32 | 312 | PSF | 18 | 8 | 60 |
| pyyaml | 6.0.3 | MIT | 1 | 1 | 1 |
| pyzipper | 0.4.0 | MIT | 3 | 3 | 0 |
| qrcode | 8.2 | BSD | 1 | 0 | 0 |
| requests | 2.34.2 | Apache-2.0 | 2 | 2 | 0 |
| rich | 15.0.0 | MIT | 1 | 1 | 0 |
| send2trash | 2.2.0 | BSD-3-Clause | 1 | 1 | 0 |
| shiboken6 | 6.11.2 | LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only | 1 | 1 | 13 |
| soupsieve | 4.1.3 | MIT | 1 | 1 | 0 |
| tabulate | 0.10.0 | MIT | 1 | 1 | 0 |
| typing-extensions | 4.16.0 | PSF-2.0 | 1 | 1 | 0 |
| typing-inspection | 0.4.4 | MIT | 1 | 1 | 0 |
| urllib3 | 2.8.0 | MIT | 1 | 1 | 0 |
| websocket-client | 1.9.2 | Apache-2.0 | 1 | 1 | 0 |

### 构建8包

| 名称 | 固定版本 | wheel声明/元数据 | 许可候选路径数 | License-File数 | native/可执行等路径数 |
| --- | --- | --- | ---: | ---: | ---: |
| altgraph | 0.17.5 | MIT | 1 | 1 | 0 |
| packaging | 26.3 | Apache-2.0 OR BSD-2-Clause | 3 | 3 | 0 |
| pefile | 2024.8.26 | MIT | 1 | 1 | 0 |
| pip | 26.2.1 | MIT | 42 | 22 | 6 |
| pyinstaller | 6.22.3 | GPLv2-or-later with a special exception which allows to use PyInstaller to build and distribute non-free programs (including commercial ones) | 1 | 1 | 4 |
| pyinstaller-hooks-contrib | 2026.7 | COPYING: GPL-2.0-or-later（普通hooks）; Apache-2.0（runtime hooks） | 1 | 1 | 0 |
| pywin32-ctypes | 0.2.3 | BSD-3-Clause | 1 | 0 | 0 |
| setuptools | 84.1.0 | MIT | 17 | 1 | 8 |

## 附录B：精确HTTP来源和响应摘要

完整URL、完成时间、最终URL与解码字节数见相应manifest；下表给原始响应摘要，避免把解码文本hash误写成HTTP响应hash。

| 证据名 | 完成UTC | HTTP状态 | 原始响应SHA-256 | 解码文本SHA-256 |
| --- | --- | ---: | --- | --- |
| pymupdf_2_COPYING | 2026-12-02T09:42:21.764963+00:00 | 200 | ae585ff5ac3d9f6fcbccaf650dcbd67b425f1aa21b1738939c6a3e9b12e31c15 | 57c8ff33c9c0cfc3ef00e650a1cc910d7ee479a8bc509f6c9209a7c2a11399d6 |
| pymupdf_2_README | 2026-12-02T09:42:21.679668+00:00 | 200 | 20d0d83a0c8ea44e2ba31af7d4a5875734c6f60cf0ea41fd7dedba4525e26ca6 | 27171944cd3cb425fdc5424d09bcf8aaf3a6b21a5bcaa0adedacafba48e9d2f3 |
| pymupdf_2_setup | 2026-12-02T09:42:21.741688+00:00 | 200 | 5e6f862aa0aa792edfe6c14b56562d7c2444721a69557c8f4d1af63983f09e32 | 2e50f674f66de33b997d91ca3647b038786978d03c6e8a1455fd839ea7f9e680 |
| pymupdf_2_tree | 2026-12-02T09:42:22.373736+00:00 | 200 | 08c4fd32509cb4cef70115f574f95b03776415e128ed05987a39a00f86fb8e07 | — |
| mupdf_1285_COPYING | 2026-12-02T09:42:22.336112+00:00 | 200 | 7fd133fa31ee5d2fdfd445dbfa42954323f08c716eb1c9b8d84bd6840614e6b3 | 57c8ff33c9c0cfc3ef00e650a1cc910d7ee479a8bc509f6c9209a7c2a11399d6 |
| pymupdf_releases | 2026-12-02T09:42:22.504347+00:00 | 200 | 5bb163e5f201c12538aa1f1a8918cc21d37101dcb3c8576249b94446fad4f45b | — |
| mupdf_CVE_2026_112036 | 2026-12-02T09:42:22.813382+00:00 | 200 | 8ed9e689aeb3010ef4ee8860e6b22995d62ef96be993363b4627a174533ca4c2 | — |
| pillow_heif_170_wheels | 2026-12-02T09:42:22.911892+00:00 | 200 | 4fb78527fff86a831eaa2f196d9edc98610e95bb38b619e36e50dcc0907d8d29 | 20d319c99028d6264558adcefecd846a1949a524c7ad1ae26bd70d0bd7a2ef30 |
| pillow_heif_170_buildlibs | 2026-12-02T09:42:22.933622+00:00 | 200 | 57f889fc5b766b175e6d246a6fe683641e2f174790deafe92deebb96a9b8e251 | 4bee2d77cd749a4563756977df01b879d4dff2b040b4ba10f59cd6b9d9f324d4 |
| pillow_heif_170_windows | 2026-12-02T09:42:22.994343+00:00 | 200 | a3836a79c8bff49e6eec71d6ff68a86f5c8195ff5bc8a33b77c6e171e2921cc1 | aea339fe4f22dee423c317a6f2a5a3d800ebcad4e40cb911c2700f1477ae3218 |
| x265_e9b8812_commit | 2026-12-02T09:42:23.470745+00:00 | 200 | 5d01dc44165298849f8ab102c03357cf457109b6fcc128a2ad88b76428f35932 | — |
| x265_e9b8812_header | 2026-12-02T09:42:24.298403+00:00 | 200 | 5374c38fbf9e794e14b750706d33aa0e42191505cd34f87014d12ffec82033b6 | 93bca0706e247d93dc68f9c4f46baf21c050b8f047412a27426ad94b9108a720 |
| x265_e9b8812_COPYING | 2026-12-02T09:42:23.483425+00:00 | 200 | 808fddb81f6640f2758f42f9d58dc5192700e90086ff7e3c47df29f4899dc06f | d8afb1bcc7a2cfc603683b168d6987ef0a48e59e0da3693bf55c5d33b67e2b49 |
| x265_43_release | 2026-12-02T09:42:23.500984+00:00 | 200 | d4fdaa981501d5219d805ceaacd2734bad93b4567bd17490e7e9dc1312ec020f | — |
| x265_msys2_43_recipe | 2026-12-02T09:42:24.105266+00:00 | 200 | edaa4b79a950c093248a352fb8a393907f96618b551e0b21c4856efca51a9b9f | fe843669fb3a7bebf6ab0ede3a360e23226c42d727a5b52062469fe66411ce41 |
| libde265_111_COPYING | 2026-12-02T09:42:24.121509+00:00 | 200 | 273b6a1592fed1d6654b2031380aa9185ee6a76fb26baaaab463ec0cc1c04de4 | 02cc1585a20677992e0ba578fa692635dc193735f2691dc81de924b51c4e8020 |
| flatbuffers_251219_tree | 2026-12-02T09:42:24.620428+00:00 | 200 | 0d63d6d6916862816c5c1779d0284c19b3a37ca302ff0fb3813383ece363fc9d | — |
| flatbuffers_251219_LICENSE | 2026-12-02T09:42:24.735604+00:00 | 200 | c4f72819c2a7cd22feef0b8a806e9140ca695c5eb750306cf54349b6b6208631 | cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30 |
| qt_6112_LGPL3 | 2026-12-02T09:42:24.930811+00:00 | 200 | da7eabb7bafdf7d3ae5e9f223aa5bdc1eece45ac569dc21b3b037520b4464768 | — |
| qt_6112_GPL3 | 2026-12-02T09:42:25.634764+00:00 | 200 | 8ceb4b9ee5adedde47b31e975c1d90c73ad27b6b165a1dcd80c7c545eb65b903 | — |
| pymupdf_layout_2_pypi | 2026-12-02T09:42:24.845804+00:00 | 200 | 878e59731c8d0b1bf10609ad3cf0d1094c2691ba6323711cad46706b29d17549 | — |
| pymupdf4llm_2_pypi | 2026-12-02T09:42:24.973930+00:00 | 200 | 2c1d9b3975c2557991165e6a1e0c370b7c07aad57ec55621f0465406b9d0d133 | — |
| pymupdf4llm_2_LICENSE | 2026-12-02T09:42:25.583465+00:00 | 200 | be14814a9272071151375bce05341b9f2714af05b124da7dcf009950a6c68084 | 8486a10c4393cee1c25392769ddd3b2d6c242d6ec7928e1414efff7dfb2f07ef |
| pymupdf4llm_2_README | 2026-12-02T09:42:25.407483+00:00 | 200 | b765107a679df97e05c52c36b888f455fd8106614b8cc36b1d182ffab1fb4f5d | 46b3856fa2d29704872784638e278c77f5c1c2ea7a120dcf3f81161c9b90c901 |
| pymupdf4llm_2_setup | 2026-12-02T09:42:25.456503+00:00 | 200 | cec1a8bbd61506bc1442ebb47debd578f11cd0d898af34fa266da71a669b8078 | 82dcde5d041a5fc8b64d54023e2db1119a8f2ab7cf39f0b09445262d5ae75454 |
| libheif_1233_COPYING | 2026-12-02T09:51:55.164977+00:00 | URLError | — | — |
| libheif_1233_LICENSE | 2026-12-02T09:51:55.163403+00:00 | URLError | — | — |
| qt_6112_spatialaudio | 2026-12-02T09:51:55.887833+00:00 | HTTPError | — | — |
| qt_6112_multimedia | 2026-12-02T09:51:55.887833+00:00 | 200 | 980e312fee46ab1ca8099f44ea17fb5ce293e3e85bc372ac48f5fb9998d988fd | — |
| qt_6112_svg | 2026-12-02T09:51:55.736111+00:00 | 200 | 282715c52738a91732f86ce3c9ad90700ede2a32c55c1962600aec3ef87b88a4 | — |
| qt_6112_audioengine | 2026-12-02T09:52:59.156048+00:00 | 200 | b20ffe3347bfc18b2ae3f02d1093ea06d848520bc8ce90ce3010d99ed2f01c6c | — |
| qt_6112_qtbase_global | 2026-12-02T09:52:59.011949+00:00 | 200 | 701afb76d34526593d7bd128219f2db5abccd029cdba7b9e115305c3cd558aac | — |
| libheif_1233_COPYING_api | 2026-12-02T09:52:58.991609+00:00 | 200 | 5fec2c1cccc3d34631e7b2f91e7d576ebe7e4e78d9adb2072df0811701dd733f | — |

libheif 1.23.3 COPYING 追加API响应已另解码到 http/libheif_1233_COPYING.decoded.txt：44366 bytes，SHA-256 fa81ce652315b013359d6e8e4744335f31a50c7c192907176d3632f78a3b4596。两条raw.githubusercontent.com失败为WinError10054；初次SpatialAudio拼写qspatialaudioengine.h为404，后续实际qaudioengine.h为200，均不据失败推断模块无源码/无许可。
