# SEC-14 原生组件、Pillow 可达性与全应用复查

审查日期：2026-12-02（北京时间）。本文件基于只读源码枚举、宿主运行时快照和公开上游响应归档生成；没有升级宿主依赖、没有改写真实配置/Cookie、没有启动真实应用、没有运行恶意样本或漏洞 PoC。结论：**SEC-14 仍未关闭**。

## 证据范围

原始证据根：`_smoking/sec14_native_completion_20261202/`。

- `host_native_readonly.json`（来自 `_smoking/sec14_completion_20261202/`）：宿主为 Windows 11 AMD64，CPython 3.12.0，OpenSSL 3.0.11，SQLite 3.42.0，zlib 1.2.13，Expat 2.5.0；Python、python312.dll、vcruntime140.dll 的签名状态均为 Valid。
- `http-manifest.json`：27 个来源，21 个成功；涵盖 CPython、OpenSSL、SQLite、Expat、zlib、Pillow、libxml2/lxml、NVD。
- `http-additional-manifest.json`：12/12 成功；补充 Python 3.12.16、Expat 2.11.0、SQLite、zlib、Pillow/OpenJPEG 和 libxml2/lxml。
- `http-additional2-manifest.json`：5/8 成功；三个 GHSA 的 OSV 查询为 HTTP 404，但对应 GitHub Advisory 页面均为 HTTP 200。
- `http-additional3-manifest.json`：6/8 成功；CPython 补丁读取超时，Pillow 源码归档超过采集上限；CVE 原始记录和 OpenSSL 公告成功。
- `http-additional4-manifest.json`：3/4 成功；OpenSSL 2025-09-30 公告、OpenSSL 4.0 页面、Python 3.12.16 changelog 成功；Pillow 的 OSV 查询因为使用 GET/错误方法返回 HTTP 405。
- `wheel_sources/` 与 `wheel-source-manifest.json`：从锁定 wheel 提取的源文件/头文件及 SHA-256。Pillow SBOM 位于 `wheel_sources/pillow/pillow-13.0.0.dist-info/sboms/pillow-13.0.0.cdx.json`。
- 全应用图片矩阵：[2026-12-02_sec14-image-matrix.md](2026-12-02_sec14-image-matrix.md)；Qt 矩阵：[2026-12-02_sec14-qt-review.md](2026-12-02_sec14-qt-review.md)。

HTTP 归档属于时间点证据，响应失败、数据库滞后、网页与 API 不一致均不能被当作“无漏洞”。

## 组件漏洞与调用可达性矩阵

| 组件 | 宿主/锁定版本 | 官方或数据库证据 | 已定位应用路径 | 当前判定 | 尚缺闭包 |
| --- | --- | --- | --- | --- | --- |
| CPython / 标准库 | 宿主 3.12.0；捕获的 3.12 系列变更页为 3.12.16 | NVD 3.12.0 查询 20 条候选。与本仓库相关的条件包括 `http.cookies`（CVE-2024-7592、CVE-2026-3644、CVE-2026-6019）、`tarfile`（CVE-2024-6232、CVE-2025-13462）、`venv`、`plistlib`、`xml.dom.minidom`、`webbrowser.open`、解压器及 `xml.etree`/`xml.parsers.expat`（CVE-2026-7210、CVE-2026-15308 等）。CVE-2023-33595 是 3.12.0 alpha 7，不应套用正式版；CVE-2023-6507 明确只影响 POSIX。 | `http.cookies`：`src/music/qq_download.py`、`src/platforms/xianyu.py`、`src/toolbox/bili_upload.py`、`src/toolbox/ticket_http.py`；XML：`src/toolbox/asset_content.py:ET.iterparse`、`src/toolbox/danmaku_convert.py:ET.parse`、`src/toolbox/task_scheduler.py:ElementTree.fromstring`、`src/toolbox/tcdoc/proofreading/reader_documents.py:ET.fromstring`；`webbrowser.open` 有 6 处。未发现 `tarfile`/`plistlib` 直接使用。 | 条件性可达候选；XML 和 cookies 路径不能以“查询无命中”排除。 | 宿主仍为 3.12.0，未执行升级；未对每个入口完成攻击输入、资源上限和补丁版本闭环；`webbrowser.open` 的来源/平台行为仍需逐入口确认。 |
| OpenSSL | 宿主 3.0.11 | NVD 标准库/OpenSSL 查询 50 条；官方 3.0 公告归档覆盖 2025-09-30 至 2026-12-01。2025-09-30 公告要求 OpenSSL 3.0 用户升级到 3.0.18；2026-11/12 公告多次要求升级到 3.0.24，包含 PEM stack、CMS/EC group、AES-SIV AAD、DANE 等条件性问题。 | TLS client/server：`recording_cover_http.py`、`wechat_capture_proxy.py`、`wechat_capture_windows.py`、`wechat_unified_native.py`、`wechat_video_download.py`、`wechat_video_native.py`、`tcdoc/image_delivery.py`、`webui/runner.py`；均为 `ssl.SSLContext` 路径。未找到直接 CMS/PKCS#12/DANE/QUIC API。 | 版本明显落后于已归档的 3.0 修复线；具体 CVE 是否到达当前 TLS 配置需按 API/协议条件继续判定。 | 未取得实际发行目录 DLL 的依赖图、补丁/构建 provenance 或最终打包版本；没有做 TLS、CMS、PKCS#12、DANE 或 QUIC 动态验证。 |
| Expat / `xml.etree` | 宿主 Expat 2.5.0 | 正确厂商 CPE `libexpat_project` 的 NVD 查询有 34 条。CVE-2023-52425/52426、CVE-2024-28757/45490-45492、CVE-2025-59375/66382 以及 2026 年 hash-flood、属性/DTD、回调深度和整数溢出系列均覆盖 2.5.0 或更高旧版本。Expat 2.11.0 变更记录（2026-11-23）列出新的安全修复；CVE-2026-7210 还要求 CPython 侧补丁。 | 上述四条 ElementTree/iterparse 路径；`reader_documents.xml_root` 明确拒绝 DOCTYPE/ENTITY 并限制深度/节点数，但这只保护该函数，不能代表所有标准库 XML 入口。 | **高优先级条件性可达候选**；应用确实解析 XML，当前宿主版本在多个受影响范围内。 | 没有升级授权；没有逐入口确认 parser 配置、输入来源、外部实体/大属性/哈希碰撞条件；没有把 CPython DLL 与 Expat 修复提交做二进制对应。 |
| SQLite | 宿主 SQLite 3.42.0；编译特性快照含 FTS3/4/5、RTree | NVD 查询 16 条；补充的 SQLite 变更/CVE 页面已成功归档。新候选包括 FTS5、FTS3/4、RTree、WAL、CTE/表达式深度、session 和 shell `.recover` 等条件。 | 49 个 `sqlite3.connect` 文本命中、27 个 Python 文件；典型路径为 `src/toolbox/tcdoc/storage_guard.py`、`src/toolbox/tcdoc/storage.py`、`src/toolbox/webwiki/*`、`src/image_sorter/core/sqlite_cache.py`、各业务 store。多数读取路径使用 `mode=ro`，但仍存在业务写库/迁移路径。 | 版本候选需结合文件来源、SQL 形态、虚拟表和是否允许写入判定。proofreading reader 对虚拟表/输入结构有拒绝逻辑，不能泛化到所有数据库读取。 | 未完成 crafted FTS/WAL/RTree/session/CTE 输入的动态闭包；没有逐库建立“外部文件可达→SQL/API→受影响扩展”的证据链；未确认最终打包 SQLite DLL。 |
| zlib / gzip | 宿主 zlib 1.2.13；Pillow SBOM 另记录其自带 zlib 2.3.3 | NVD 3 条：MiniZip CVE-2023-45853 属不受支持组件；`untgz` CVE-2026-22184 属独立演示工具；CVE-2026-27171 涉及 `crc32_combine64`。zlib 1.4 变更记录（2026-11-04）另列 `gzwrite()` CVE-2026-85091 和多个 inflate/deflate 边界修复。 | 应用调用 `zlib.decompress`、`decompressobj`、`compress`、`compressobj`、`crc32`；见 `bili_live.py`、`live_chat.py`、`wechat_video_proxy.py`、`lyrics_engine.py`、`tcdoc/http_api.py`、`tcdoc/tables.py` 等。未检出 `crc32_combine64`、`gzwrite`、MiniZip、`untgz`。 | 已知候选目前多为 API/工具不匹配；普通 `decompress`/`decompressobj` 仍需考虑输入上限和同步阻塞，不能用 MiniZip/untgz 不可达替代完整结论。 | 未做极端压缩比、持续流、分配失败和阻塞解压测试；未闭合 Python 使用的 zlib DLL 与 Pillow 内嵌 zlib 的二进制来源。 |
| libxml2 / lxml | 宿主 libxml2 2.11.9；锁定 lxml 6.1.3 | NVD libxml2 查询 19 条；2.11.9 落在多条历史范围中。OSV-2021-777 仍为无 fixed event 的包级候选。lxml 6.2.1（捕获的 PyPI/changelog）列有安全修复；三个新 GHSA 的 OSV 查询 404，但 GitHub Advisory 页面成功，说明单一 OSV 结果不可作为否定证据。 | 源码仅定位到 `src/gui_qt/pages/settings.py` 的 lxml 版本检测和 `src/toolbox/certificate_engine.py` 的惰性 `python-docx` 导入；未定位业务层 `lxml.etree.parse/fromstring/XInclude` 直接调用。标准库 ElementTree 路径单列于 Expat 行。 | 包级/内嵌库候选未关闭，但当前仓库直接 lxml 解析路径未定位；不能据此写成“已确认远程可利用”，也不能写成“无风险”。 | 未将 lxml 6.1.3 wheel 中的 libxml2 二进制与上游源码/补丁逐一对应；未做 docx、DTD、iterparse、XMLPullParser、CDATA 触发条件动态验证；未对最终 dist DLL 做扫描。 |
| Pillow / OpenJPEG / HEIF | 锁定 Pillow 13.0.0，wheel SHA-256 `ff3fe9eb621fbb9db4c4be33ab946f6bac5f98ab50ca8d3260503653656c961b`；pillow-heif 1.7.0，宿主隔离运行时 libheif 1.23.3 | Pillow 13.0.0 SBOM 记录 OpenJPEG 2.5.4，并记录 cherry-pick commit `91d08b11a72764f6d199f32fa0c1b1abd4edc2ad` 修复 OSV-2025-219。SBOM 也记录 libjpeg-turbo 3.2.0、libtiff 4.7.2、libwebp 1.6.0、libavif 1.4.2、zlib 2.3.3 等内嵌/可选组件。pillow-heif GHSA-48p4-gj45-w9v6 的影响范围覆盖 `<1.23.7`；当前 1.23.3 属候选范围。 | 静态枚举得到 31 个 PIL 导入文件、35 个字面 `Image.open(`，全应用图片矩阵归并为 42 个 Pillow.open 语法点和 120 个 Qt 图片候选。直接路径包括 `archive_safety.py`、`image_fetch.py`、`recording_cover.py`、`webui_shopping_export.py`、`xianyu_shopping.py`、音乐封面、资产页、图片整理器、腾讯文档 `image_probe.py` 等。HEIF opener 注册见 `image_sorter/core/media_info_extractor.py`、`tcdoc/import_local.py`、`tcdoc/proofreading/reader_media.py`。 | Pillow/OpenJPEG 的补丁关系有 SBOM 证据，但缺少实际 `.pyd`/DLL 与补丁的独立构建证明；HEIF 仍是明确的版本候选。部分腾讯文档图片链已走受控 worker，其他桌面/音乐/资产/Qt 入口仍有同步或先 Qt 解码路径。 | 未执行恶意图像、JPEG2000/HEIF、超大帧、帧爆炸、解码器挂起或跨平台动态测试；未完成全部入口的硬墙钟和终止回收验收；未证明最终发行包中的 native DLL 与 wheel SBOM 一致。 |
| MuPDF / PyMuPDF | 锁定 PyMuPDF 2.0，对应官方说明使用 MuPDF 1.28.5；PyMuPDF 2.1 使用 1.28.6，2.2 于 2026-11-25 发布 | CNA 记录 CVE-2026-112036，影响 MuPDF 1.28.0–1.28.5 的 signature-locking double free。该记录未因顶层 PyPI/OSV 0 命中而消失。 | `src/toolbox/certificate_engine.py:load_document_text` 的 PDF 分支；`src/toolbox/tcdoc/proofreading/reader_documents.py` 的 PDF 文本读取/提取分支。未找到显式签名 API，不能排除底层文档读入的间接触发。 | 版本与公告存在条件性重叠；不运行 PoC，不把底层读入直接定性为已利用。 | 未把 wheel 中 MuPDF 原生二进制、精确源码、补丁和构建参数闭环；未完成 AGPL/商业授权选择、源码提供和 section 13 义务的实际发行验收。 |

## Pillow/Qt 全应用可达性结论

`2026-12-02_sec14-image-matrix.md` 对源码做了完整静态枚举：654 个 Python 文件中，42 个 Pillow.open 语法点、120 个 Qt `QImage`/`QPixmap`/`QImageReader` 候选、18 个 QIcon 候选和 11 个 HTML `img` 候选。

已具备较强局部边界的路径包括：腾讯文档 `image_probe.py` 的受控 Windows worker、输入字节/像素/帧数/元数据上限及 Job/IPC 约束；部分资产缩略图的本地/网络字节和像素限制；录制封面链的格式、大小和 verify 后重读。

仍存在全应用缺口：

- `src/gui_qt/pages/image_sorter_widgets.py:MediaViewer.display_image` 先调用 `QPixmap(path)`，失败后才进入 Pillow，前置 Qt 解码没有统一字节、像素、格式、路径竞态或硬截止边界。
- `src/gui_qt/pages/music_tag.py` 对内嵌图片先 `QPixmap.loadFromData`，Pillow 只在后面读取尺寸；候选封面预览在非 WebP 或转换失败时仍可能把原始 bytes 送入 Qt。
- `src/gui_qt/pages/asset.py` 的视频详情 subprocess 分支仍有输出上限/帧像素边界差异，列表缩略图的限制不能自动覆盖详情分支。
- WebUI、资产、音乐、闲鱼、评论、封面、图片整理器和腾讯文档共享不同解码入口；一个受控 worker 的通过结果不能扩张为全应用通过。
- HEIF/AVIF、SVG/浏览器 codec、Qt plugin、FFmpeg 及操作系统原生库仍需按实际发行目录和平台单独核验。

## 冷缓存时限、原生工具链和平台闭包

现有 `src/toolbox/component_trust.py` 具备 30 秒连接/响应阶段预算、1,800 秒总预算、逐块大小/hash 校验、取消检查、fsync、临时文件校验和原子提升；`dependency_installer.py` 会传递剩余预算。静态复查仍保留以下未闭合项：进度回调没有独立截止；本地 write/flush/fsync/verify 是同步操作；DNS 有界 daemon 线程返回后可能短暂存活；NetworkBudget 的关闭 join 只有 0.3 秒证据；进程输出读取和进度回调没有独立最坏时限。目标路径拒绝情况已按 2026-12-03 本地源码勘误记录，见文末跟进。尚未执行 DNS 卡顿、持续慢读、阻塞写盘/fsync、阻塞回调和清理竞争测试。

`host_native_readonly.json` 显示 Python 与 DLL 签名有效，但 `ISCC.exe`、`cl.exe`、`clang.exe`、`gcc.exe`、`docker.exe` 未发现，只有 `wsl.exe` 路径。未完成受控原生编译、真实标准版/FULL 构建、安装器构建、最终 dist/安装器成员扫描、动态 DLL 加载图和 Linux/macOS 运行；当前锁文件只覆盖 CPython 3.12 / Windows AMD64，不能代表其他平台。

## 许可和发行材料交叉边界

许可专项已补足若干上游文本，但仍有六类未闭环：pillow-heif 二进制与实际 x265/libde265 对应；PyMuPDF/MuPDF 原生源码、授权路径和 section 13；Qt/PySide6 模块对应和可替换性；flatbuffers 产物中的 Apache-2.0 保留；pymupdf-layout 2.0 占位 wheel 的精确授权/生成来源；原生、工具链、模型、FFmpeg/ASR/代理以及标准版/FULL/安装器的实际分发闭包。完整许可审查不能由 57 个 wheel 的顶层 METADATA 替代。详见 [2026-12-02_sec14-license-review.md](2026-12-02_sec14-license-review.md)。

## 最终判定

本轮完成了原生版本快照、官方/NVD/CNA 响应归档、Pillow SBOM 与 OpenJPEG 补丁关系提取、全应用 Pillow/Qt 静态入口枚举以及冷缓存/工具链/平台缺口收口。证据足以支持“SEC-14 仍有可达候选与发行闭包缺口”，不足以支持“所有漏洞均不可达”“Pillow/OpenJPEG 已完全验证”“全平台安全”“冷缓存最坏时限已证明”或“完整许可审查已完成”。

后续需要独立授权并按范围推进：组件/锁升级、受控恶意样本与挂起回收测试、实际发行目录 native provenance、跨平台矩阵、完整工具链构建和最终分发许可验收。

## 2026-12-03 跟进：路径门禁勘误与未关闭项

本节仅根据当前本地源码作静态跟进；12-02 的宿主版本、公告归档、原生/许可结论和图片矩阵仍是各自时间点的冻结证据。本次按用户“本地最新，离线继续”推进，未重新 fetch 或获取上游公告，未新增全应用扫描、动态测试或发行证据。

`src/toolbox/component_trust.py:_checked_path` 已在 Path 规范化前检查原始路径前缀，显式拒绝 UNC、设备/NT 路径及非本地长路径，并继续检查危险路径分量、祖先链接/重解析点和既有目标的普通单链接文件属性。原“模块内没有显式拒绝 UNC/远端目标”的表述据此校正；存在路径拒绝逻辑不等于已证明所有本地路径背后的文件系统均无远端或阻塞行为，也不替代路径竞态与运行验证。

冷缓存硬墙钟缺口仍保留：同步 write/flush/fsync/hash/replace/unlink/cleanup、进度回调、DNS daemon 线程、进程创建/输出读取/停止/收尾及 watcher join 均未由本节证明可硬抢占；现有合作式预算和有界等待不能替代端到端最坏时限。DNS 卡顿、持续慢读、阻塞写盘/fsync、阻塞回调和清理竞争测试仍未补齐。

后续商品本地图/头像与音乐封面预览的局部 worker 接入，以及 PicturesDialog 本地图片批量导入的后续实现范围，登记在[图片矩阵的 12-03 跟进](2026-12-02_sec14-image-matrix.md)与[当前 SEC-14 报告](2026-11-30_sec14-review.md)。这些局部修补不关闭全应用图片入口、冷缓存硬时限、原生 provenance、平台、发行或许可缺口；SEC-14 仍未关闭。
