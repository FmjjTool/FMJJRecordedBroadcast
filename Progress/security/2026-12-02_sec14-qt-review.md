# SEC-14 可摘入报告的 Qt 公告矩阵

本文为整理后的完整Qt审查交付。原始证据位于 `D:/PythonApps/FMJJRecordedBroadcast/_smoking/sec14_qt_completion_20261202/`（独占ignored取证目录，未改该主工作树生产源码）。原稿SHA-256 `163f7b0fa6ca0ab3b13d663b94b1a6f5210dcf16db5247a41bac75bc6b6e8ecd`；120项递归证据复核通过，证据manifest SHA-256 `560ea151859384c94ff2ec700c14408ba80eb9c121d2f246fccca83106af19c2`。

审查日期：2026-12-02；锁定 Qt/PySide6 6.11.2（CPython 3.12 / Windows AMD64）。官方 HTTP 重新归档时间为北京时间 2026-12-02 17:52:21～17:52:31，51/51 页面 HTTP 200，原始 payload 合计 6,804,693 bytes。前 3 页 45 篇官方公告全部归档，加 Wiki VNC 条目覆盖下列 46 行；第 4、5 页只归档目录。

以下计数是版本条件和组件候选；Core5Compat、Coap、Mqtt、Vnc 在精确锁定四个 wheel 中没有对应独立模块，不计作当前 wheel 已部署漏洞。Qt5Compat GraphicalEffects QML 插件不是 Core5Compat。WebEngine 和 Qt3D assimp 插件在 wheel 中存在，构建裁剪意图不证明最终产物已移除。

固定源码基线 cb921162 的 QMediaPlayer 本地文件调用真实存在；公告 118968 列举的 QSoundEffect / SpatialAudio / 特定后端条件下的 QAudioDecoder 精确调用未定位。QMediaPlayer 是该官方公告建议的替代接口；QImageReader/QPixmap 仍有 SVG 插件间接可达边界。当前合并提交 86e54147 只核对锁与该基线逐字节相同，没有据此认证全部源码相同。

HTTP 证据 ID 对应同目录 http_manifest.json / HTTP_INDEX.md / http/NNN.html；表内 SHA 指原始响应 payload。逐页实际 UTC、状态与抽取文本 SHA 均在 manifest。

## 受影响版本条件的官方公告矩阵

| CVE | 模块、6.11.2 条件、修复边界与源码关联 | 官方 URL | HTTP 原文证据 |
| --- | --- | --- | --- |
| 2026-101201 | QtCore QJsonDocument / Qt5Compat QBinaryJson；6.9.0–6.11.2 受影响；6.11.3 修复。Core 存在，直接 API 未定位；Core5Compat 独立组件排除 | https://www.qt.io/blog/security-advisory-cve-2026-101201 | 007；HTTP 200；126623 bytes；`d9ed35bb2991016a48158b0f32df3db63574961ae83726fb206e70e00024bcd0` |
| 2026-105924 | QtCore QCborValue→JSON；6.9.0–6.11.2 和 6.12.0；6.11.3/6.12.1 修复。Core 存在，直接 API 未定位 | https://www.qt.io/blog/security-advisory-cve-2026-105924 | 011；HTTP 200；125987 bytes；`e45d1772167cbcc0f86ee22a7198dd34f9dfc2ff7dcea333684782cb8a001ebd` |
| 2026-95620 | QtNetwork QNAM HTTP/2 UAF；6.9.0–6.11.2；6.11.3 修复。组件存在，直接 API 未定位 | https://www.qt.io/blog/security-advisory-cve-2026-95620 | 035；HTTP 200；125336 bytes；`71c296ecfe9732948a54caa81ac43d0b1fd010ad0454e6b6ee9f1b59e9b719ce` |
| 2026-96432 | QtNetwork QNAM HTTP/2 空指针；6.9.0–6.11.2；6.11.3 修复，不是 6.11.2 修复 | https://www.qt.io/blog/security-advisory-cve-2026-96432 | 036；HTTP 200；125450 bytes；`5e6e10f4b308be029f73f12e13fc41504c99f2e7f13c8cc605b11f909869d6f9` |
| 2026-116337 | QtNetwork HTTP 响应资源消耗；6.11.2 在受影响跨度；官方升级解法列 6.8.10/6.12.1，另附 6.11 补丁。不假设 6.11.3 修复 | https://www.qt.io/blog/security-issue-cve-2026-116337 | 046；HTTP 200；127637 bytes；`21fb5bbb769c1a0a554fc843ee623b072acf86f2d045c4c00a438ce1cffe7b23` |
| 2026-82292 | QtXml QDomDocument::setContent，ReturnNullNode 条件；至 6.11.2；6.11.3 修复。组件在 wheel，直接 API 未定位，构建拟裁剪 | https://www.qt.io/blog/security-advisory-cve-2026-82292 | 033；HTTP 200；126093 bytes；`b5369440469b975395af49b24331d872c79653d243b459c34fadcaa98eaed953` |
| 2026-15037 | QtXml QDom 注释/CDATA/PI 序列化注入；所有 Qt6<6.12 默认策略受影响；6.12 改默认。6.11 需显式 ReturnNullNode/DropInvalidChars；直接 API 未定位 | https://www.qt.io/blog/security-advisory-cve-2026-15037-xml-injection | 027；HTTP 200；127018 bytes；`0a59b097d33a9ef8e471c0e8851b7121c7b4067cd1018c71a69b1a248ac3544d` |
| 2026-100140 | Qt5Compat QXmlSimpleReader 整数溢出；至 6.11.2，另含 6.12.0；6.11.3 修复。锁定 wheel Core5Compat 组件排除，直接 API 未定位 | https://www.qt.io/blog/security-advisory-cve-2026-100140 | 006；HTTP 200；128351 bytes；`c12cac1fc737edeefc5c548d7d9a30f4e053922594f621256211e9f1c4308de7` |
| 2026-97845 | Qt5Compat QXmlSimpleReader 不受控递归；至 6.11.2；6.11.3 修复。锁定 wheel 组件排除，直接 API 未定位 | https://www.qt.io/blog/security-advisory-cve-2026-97845 | 037；HTTP 200；127526 bytes；`94017d869ffbb6209eb64e44548e5a5732022e6cc9c41bee878e74d8ae5b382c` |
| 2026-105925 | Qt5Compat QXmlSimpleReader 内存耗尽；至 6.11.2，另含 6.12.0；6.11.3 修复。锁定 wheel 组件排除，直接 API 未定位 | https://www.qt.io/blog/security-advisory-cve-2026-105925 | 012；HTTP 200；127454 bytes；`6318255239ea263f2467d86d92f1e95bdde0a6b8b24054b4cadb37f789c45b94` |
| 2026-107479 | Qt5Compat QTextCodec 转换整数截断；至 6.11.2；6.11.3 修复。锁定 wheel 组件排除 | https://www.qt.io/blog/security-advisory-cve-2026-107479-integer-truncation-vulnerability-in-qtextcodec-conversion-functions-impacts-qt-framework | 017；HTTP 200；127199 bytes；`4e53d151f0775b0c25d70aa789d06c15967d974e30041dfcb73022b24e877be5` |
| 2026-107590 | Qt5Compat QTextCodec iconv 后端越界写；至 6.11.2；6.11.3 修复。锁定 wheel 组件排除；不能忽略 iconv 编译条件 | https://www.qt.io/blog/security-advisory-cve-2026-107590 | 018；HTTP 200；125530 bytes；`60972af6a4dafade3a622cf71152b463c8242ef5c44df50b671bc3e531ac03ac` |
| 2026-107472 | Qt5Compat QTextCodec TSCII 越界读；至 6.11.2；6.11.3 修复。锁定 wheel 组件排除 | https://www.qt.io/blog/security-advisory-cve-2026-107472 | 016；HTTP 200；125938 bytes；`9077a5b1534eba7accda57d6bb0d7064df47883aa7e57df80ccac510126ea66c` |
| 2026-103645 | Qt5Compat QTextCodec fromUnicode/toUnicode；仅 ICU 构建；至 6.11.2；6.11.3 修复。锁定 wheel 组件排除 | https://www.qt.io/blog/security-advisory-cve-2026-103645 | 008；HTTP 200；125576 bytes；`79e1f7c66287ffcfbacb8019d20eab8b88812467a4cd2b3908fc623302c4832b` |
| 2026-114366 | QtWebSockets QWebSocket 认证信息泄露；至 6.11.2，另含 6.12.0；6.11.3 修复。组件在 wheel，API 未定位，构建拟裁剪 | https://www.qt.io/blog/security-issue-cve-2026-114366 | 045；HTTP 200；125853 bytes；`b299195fb9575e5245a0ea2186154375a436a13a4b53290a1967c605d008ddf8` |
| 2026-114369 | QtWebSockets QWebSocket/QWebSocketServer 握手 CPU 消耗；至 6.12.0；官方列 6.8.10/6.12.1，附 6.11 补丁。不能以 6.11.3 统关 | https://www.qt.io/blog/security-advisory-cve-2026-114369 | 022；HTTP 200；127559 bytes；`5bd708a1cf834666facc29587d959ab1a036c8378e12481200f4e9c9c8c0be3d` |
| 2026-105923 | QtQuick VectorImage/QTriangulator 空指针；至 6.11.2；6.11.3 修复。无 API/QML，构建拟裁剪 | https://www.qt.io/blog/security-advisory-cve-2026-105923 | 010；HTTP 200；125306 bytes；`3ae4e85118e0d2b8540f797226a6b1a0cacac06ae7a42f97a5d54ff6789404a9` |
| 2026-123706 | QtQuick VectorImage 越界写；至 6.12.0；仅不支持 32-bit index buffers 的少数嵌入式 GPU；6.12.1 修复，6.11 有补丁。无 API/QML | https://www.qt.io/blog/security-advisory-cve-2026-123706-qt | 025；HTTP 200；125821 bytes；`425de86505cead2dcb15139b7074d00c8365f65fdd34ed04edcfcf31d6ec5063` |
| 2026-118968 | QtMultimedia WAV；6.11.0–6.12.0；6.12.1 修复、6.11 有补丁。QSoundEffect/SpatialAudio；QAudioDecoder 仅 WASM 或无媒体后端插件时。代码使用官方建议替代接口 QMediaPlayer | https://www.qt.io/blog/security-advisory-cve-2026-118968-denial-of-service-vulnerability-in-wav-audio-decoding-impacts-qt | 024；HTTP 200；125971 bytes；`b37c319e521a8d56f5b5b2a8c0af3bc0850fa84021449b9d0e67a5fd15d8331c` |
| 2026-110944 | QHttpServer 请求内存耗尽；6.4.0–6.11.2 和 6.12.0；6.11.3 修复。组件在 wheel，API 未定位，构建拟裁剪 | https://www.qt.io/blog/security-advisory-cve-2026-110944 | 019；HTTP 200；125840 bytes；`d07eb93c32999983cc62b6573e4fc1ccd2943219ef18e6f0789cef014002c0d2` |
| 2026-103653 | QtCoAP QCoapInternalReply::createFromFrame 越界读；至 6.11.2；6.11.3 修复。锁定 wheel 组件排除 | https://www.qt.io/blog/security-advisory-cve-2026-103653 | 009；HTTP 200；126459 bytes；`77d863ac14a0eddc9402014d3b179064f99d3baa91fdb98be0d3f4d3567f573b` |
| 2026-107457 | QtMQTT QMqttClient 内存损坏；至 6.11.2；6.11.3 修复。锁定 wheel 组件排除 | https://www.qt.io/blog/security-advisory-cve-2026-107457 | 015；HTTP 200；125281 bytes；`6d9474b6d8f2f80bf457cb374cc7860826e321aab66b1bb9faf0405048642881` |
| 2026-111487 | Qt3D assimp scene import 越界写；至 6.11.2 和 6.12.0；公告列 6.11.3 修复。插件在 wheel，API 未定位；需发行物查验插件残留 | https://www.qt.io/blog/security-advisory-cve-2026-111487 | 020；HTTP 200；128096 bytes；`6aa6411550c948a5c45f2d70de54c580fba2c71cb207f014e159392f025220a4` |
| 2026-79680 | Qt VNC Server 密码认证绕过；6.9.0–6.11.2；6.11.3 修复。Wiki 条目；锁定 wheel 组件排除 | https://wiki.qt.io/List_of_known_vulnerabilities_in_Qt_products#CVE-2026-79680: | 001；HTTP 200；89258 bytes；`c3dabb3c3457de2c034cca99913a05d14f6e8b971464a89e2d338909bdf90884` |

## Qt WebEngine / Chromium 五组公告

| 公告 | 影响范围与修复边界 | 官方 URL | HTTP 原文证据 |
| --- | --- | --- | --- |
| CVE-2026-111497，Brotli | 6.8.0–6.8.9、6.9.0–6.11.3；补丁或 6.8.10/Qt WebEngine 6.140.0+。6.11.3 仍受影响 | https://www.qt.io/blog/security-advisory-cve-2026-111497-qt-webengine | 021；HTTP 200；126729 bytes；`d9e0c0de803f02f4a82553ce132f6a72fa06a0abdacb5e23d968acfe64c8bda1` |
| CVE-2026-87491，V8 | 同上，范围含 6.11.3；6.8.10/6.140.0 或公告补丁。涉及 WebAssembly/Turboshaft 条件 | https://www.qt.io/blog/security-advisory-third-party-chromium-vulnerability-cve-2026-87491-fixed-in-chrome-153.0.8010.36-impacts-qt-webengine | 042；HTTP 200；129929 bytes；`f786143847cadbaf9c78dc8647550b1ae5e919655b6993d2c305b6a4e60e4beb` |
| Chrome 153.0.8010.48，22 个 CVE | 6.8.0–6.8.9、6.9.0–6.11.2；6.11.3/6.140.0、6.8.10；2026-11-26 公告 | https://www.qt.io/blog/security-advisory-chrome-153-0-8010-48-webengine | 003；HTTP 200；128528 bytes；`65d337ba30c6462c4101462d328f52d03ef3a8081c4f368120511f736273b6ca` |
| Chrome 153.0.8010.52，9 个 CVE | 同上；6.11.3/6.140.0、6.8.10；2026-11-30 公告 | https://www.qt.io/blog/security-advisory-chrome-153-0-8010-52-webengine | 004；HTTP 200；125659 bytes；`a1d6df5cf45eee5ae668fc53376b17acfe5313f67b4086c934b61d10414ea89f` |
| Chrome 154.0.8037.93，18 个 CVE | 同上；6.11.3/6.140.0、6.8.10；2026-11-30 公告 | https://www.qt.io/blog/security-advisory-chrome-154-0-8037-93-webengine | 005；HTTP 200；129422 bytes；`042cffee8a1abcf3c8b6ea6be70fff2ef50d4a55fc2079964aab4ce53e4de8dd` |

## 已修复或版本排除的本轮公告

| 项目 | 官方边界与 6.11.2 判定 | 官方 URL | HTTP 原文证据 |
| --- | --- | --- | --- |
| CVE-2026-8461 | Qt bundled FFmpeg 内存破坏；至 6.11.1。官方明确 6.11.2 包含 FFmpeg 7.1.5 修复；wheel 成员 SHA 不独立证明该补丁 | https://www.qt.io/blog/security-advisory-cve-2026-8461 | 034；HTTP 200；125179 bytes；`0dc6f539283be574669c0f300aabd2676ad1de0da3d1012e886fe41d4edb4641` |
| CVE-2026-105946 | QtNetwork NTLM；至 6.11.1，6.11.2 修复 | https://www.qt.io/blog/security-advisory-cve-2026-105946 | 013；HTTP 200；127074 bytes；`a071188bc2ce15b62641ee7fd9c149464d3f4ab03f97d70cb30c1cba0868b4f2` |
| CVE-2026-107157 | QCborValue::fromCbor，64-bit；至 6.11.1，6.11.2 修复 | https://www.qt.io/blog/security-advisory-cve-2026-107157 | 014；HTTP 200；126020 bytes；`278ba7913e1f66286b0601d445f2b918725a7ffc33551efdd60025fb653a4155` |
| CVE-2026-16762 | QXmlStreamReader CPU DoS；至 6.11.1，6.11.2 修复 | https://www.qt.io/blog/cve-2026-16762 | 002；HTTP 200；126278 bytes；`fbe9cca07502392dacc34353edd3478c99f2f8d8e9d8ba5e8948831e90a0aad7` |
| CVE-2026-8168 | SVG 深度递归；至 6.11.1，6.11.2 修复 | https://www.qt.io/blog/security-advisory-cve-2026-8168 | 032；HTTP 200；130749 bytes；`d374a6497f8e88a254202c492ed21736c33a445fd8c66863586897fee2a6c3bf` |
| CVE-2026-78253 | QXmlStreamReader::readElementText 栈耗尽；至 6.11.1，6.11.2 修复 | https://www.qt.io/blog/security-advisory-cve-2026-78253 | 030；HTTP 200；127316 bytes；`e4c25e311fb2f40be8aedd6f4684fca86be1d0cdccbe9f6fb527905a51b2a327` |
| CVE-2026-79616 | QtQuick Context2D.path/PathSvg.path；至 6.11.1，6.11.2 修复 | https://www.qt.io/blog/security-advisory-cve-2026-79616 | 031；HTTP 200；127543 bytes；`11ed14655e1cea9732ff5136fe010f771ae90680adf4cac53160cad65718132a` |
| CVE-2026-76151 | QtNetwork Cache-Control，64-bit；至 6.11.1，6.11.2 修复 | https://www.qt.io/blog/security-advisory-cve-2026-76151 | 029；HTTP 200；127350 bytes；`8aa4fff1c4323b635e6de81f9939143918d3f276d418d6e0daeb687a23770611` |
| CVE-2026-19248 | QDomNode 析构递归；至 6.11.1，6.11.2 修复 | https://www.qt.io/blog/security-advisory-cve-2026-19248 | 028；HTTP 200；128127 bytes；`b793c08e32de27ffe23f6f6ffe745e7cf7d7073a142626d0cbe55619fb724b58` |
| CVE-2026-13326 | QtNFC QNdefNfcTextRecord；至 6.11.1，6.11.2 修复 | https://www.qt.io/blog/security-advisory-cve-2026-13326 | 026；HTTP 200；128251 bytes；`ccea5457d36ce1d9b3e1c10d1805d9a1d610438ffae68284c04664d027f2b816` |
| CVE-2026-11573 | QDom 序列化栈耗尽；至 6.8.1，6.8.2/6.9.0 已修复 | https://www.qt.io/blog/security-advisory-cve-2026-11573 | 023；HTTP 200；128704 bytes；`3fc7cc53ae5ad327890a50e515b812a7dc89e3d7ea0da4cbc2b048faedd48511` |
| CVE-2026-9499 | QTextCodec::codecForName；至 6.11.0，6.11.1 修复；Core5Compat 组件另排除 | https://www.qt.io/blog/security-advisory-out-of-bounds-read-vulnerability-in-qtextcodeccodecforname | 039；HTTP 200；129292 bytes；`b6d0b7d4b9e94ef3475403ca1a3c84d9c05e2274ca772fe294c04dce154846b8` |
| CVE-2026-6210 | SVG marker/mask；6.11.1 已修复 | https://www.qt.io/blog/security-advisory-type-confusion-and-heap-buffer-overflow-vulnerability-in-qt-svg-marker-handling | 043；HTTP 200；128136 bytes；`81da45fecede9b60e102e7febfd76b64f854210747ba11c2d8147eb7fd7f27b0` |
| 无 CVE 的 dr_wav 公告 | 仅 6.10.0–6.10.2；6.10.3/6.11.0 已修复；不能与 118968 混为一项 | https://www.qt.io/blog/security-advisory-recently-reported-dr_wav-issue-impacts-qt | 041；HTTP 200；125276 bytes；`c3c7f8cf3439944bda7fe9b912fd591260ae4dbb40d1e265c8fe29d976925444` |
| CVE-2025-14576 | VectorImage QML 注入；6.8.7/6.10.2 已修复 | https://www.qt.io/blog/security-advisory-qml-code-injection-in-vectorimage | 040；HTTP 200；128455 bytes；`00bd35014fcaae1a799fb782095c30f098b195cfb98393c572378b6a557d824c` |
| CVE-2025-14575 | Qt OpenSSL CA 搜索路径，Unix/Linux、不含 macOS；6.9.2 已修复，也非当前 Windows 目标 | https://www.qt.io/blog/security-advisory-untrusted-search-path-vulnerability-in-openssl | 044；HTTP 200；127732 bytes；`29908570ea14826ae71cd923a2360851d7c0b4bc8d362a4ffd2692f7f4c33c57` |
| CVE-2025-12385 | QtQuick Text img 尺寸；至 6.10.0，6.10.1 已修复 | https://www.qt.io/blog/security-advisory-improper-validation-of-img-tag-size-in-text-component-parser | 038；HTTP 200；130317 bytes；`7979670db451512c7f0cc486aea335e2caa01964ff523afffb5db36543c243f8` |

## 计数与边界

- 24 个非 WebEngine 版本条件候选；Core5Compat 7 项及 Coap/Mqtt/Vnc 各 1 项有锁定 wheel 独立组件排除证据，不能按版本继续计成已部署漏洞。
- WebEngine 五组为 Brotli 1 项、V8 1 项及 Chromium 22/9/18 项，共 51 个不同组件版本候选。6.11.3 仍在 Brotli/V8 官方受影响范围，不能统一以升级到 6.11.3 关闭。
- 116337、114369、123706、118968 官方有 6.11 补丁，但升级解法不以 6.11.3 统一关闭。116337 affected/fixed 端点重合、105925 的 6.8.10 重合，原文歧义保留。
- 17 条已修复/版本排除项逐行列出；8461 的 FFmpeg 7.1.5 判断来自 Qt 官方 bundled release 公告，成员 SHA 不独立证明原生库补丁或来源。
- 未做最终 dist/安装器成员扫描、动态 DLL 加载图、原生库补丁 provenance 或跨平台运行；此矩阵不认证全应用不可达、Qt 全部无漏洞或 SEC-14 整体完成。

合并锁 SHA-256：`cb6d6b0c6d62cbb07be6bf1ac4e6b155c485f8277db624a4c3862bbc06d21efd`。
HTTP manifest SHA-256：`f17354ac07eaf6cb3c8d6d8c5360bcfb6b6c511800cfa4ccdff4b22d0710dc85`；HTTP 索引 SHA-256：`44be7556b2b4dd97b1f927c7779eb9558a2c5b24fdfdca582b058e569adbef01`。
