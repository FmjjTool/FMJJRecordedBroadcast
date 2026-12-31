# 第三方组件与来源声明

FengMingToolbox（封茗囧菌数据汇总库 · 统一维护工具箱）在开发与分发过程中使用了下列第三方组件。
各组件的著作权归其各自作者所有，本项目按其原始许可证使用，不改变其授权条件。

本文件随 `LICENSE`（GPL-3.0）一并生效，是分发本项目的必要组成部分。

2026-12-02 SEC-14 复核已核验运行57行与构建8行固定wheel（64个唯一版本）的SHA-256和顶层METADATA；运行许可候选115个、构建67个，全部118条License-File均能解析。完整逐包清单、精确上游全文与仍缺的实际分发材料见[许可复核](Progress/security/2026-12-02_sec14-license-review.md)，Qt组件见[Qt矩阵](Progress/security/2026-12-02_sec14-qt-review.md)。下文早期114个路径是历史口径；新增索引的是pywin32同一isapi声明的第二路径，并非新增依赖。未生成最终产物，本文不证明发行条件已经全部落实。

---

## 一、运行时依赖（随发布包分发）

下表保留源码兼容范围。2026-11-30 新增 requirements.lock.cp312-win_amd64.txt，固定 CPython 3.12 / Windows AMD64 的运行时版本及官方 wheel SHA-256（包括 Pillow 13.0.0）；自动依赖安装与标准构建消费该锁。同日后续已在独立 venv 中真实离线安装全部57包并通过基础导入/最小运行验证，宿主环境未安装或升级，未生成发行包；2026-12-17 升级后固定集合为59包（新增 pyside6-webengine/pyside6-pdf）；其它平台、全部原生功能及构建工具链仍未完成审查。固定 wheel 中有53个的.dist-info包含LICENSE/NOTICE类文件，此清单不等于完整许可审查；分发前仍须逐包核对并保留对应版本的许可证与 NOTICE。

| 组件 | 版本要求 | 许可证 | 项目地址 |
|---|---|---|---|
| PySide6 / Essentials / Addons / shiboken6 / WebEngine / Pdf（含 Qt 6 运行库） | 源码 >= 6.5.0；本次固定 6.12.1（WebEngine/Pdf 6.12.1.140） | wheel 元数据：LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0-only；实际 Qt 模块及内嵌组件另核，分发审查未完成 | <https://code.qt.io/cgit/pyside/pyside-setup.git> |
| mutagen | >= 1.46.0 | **GPL-2.0-or-later** | <https://github.com/quodlibet/mutagen> |
| httpx | >= 0.27.0 | BSD-3-Clause | <https://github.com/encode/httpx> |
| requests | >= 2.28.0 | Apache-2.0 | <https://github.com/psf/requests> |
| pydantic / pydantic-core | >= 2.0.0 | MIT | <https://github.com/pydantic/pydantic> |
| cryptography | >= 40.0.0 | Apache-2.0 OR BSD-3-Clause | <https://github.com/pyca/cryptography> |
| pycryptodome | 本次固定 4.8.0 | BSD-2-Clause AND Unlicense AND MIT（部分为公有领域） | <https://github.com/Legrandin/pycryptodome> |
| pyzipper（证书证据 AES ZIP） | == 0.4.0 | MIT（并保留 Python 标准库来源许可） | <https://github.com/danifus/pyzipper> |
| pycryptodomex（pyzipper 加密后端，`Cryptodome` 命名空间） | == 3.24.2 | BSD-2-Clause（部分为公有领域） | <https://github.com/Legrandin/pycryptodome> |
| openpyxl | >= 3.1.0 | MIT | <https://foss.heptapod.net/openpyxl/openpyxl> |
| Pillow | >= 10.0.0 | MIT-CMU (HPND) | <https://github.com/python-pillow/Pillow> |
| pillow-heif | 源码 >= 0.13.0；本次固定 wheel 1.9.0 | 源码 BSD-3-Clause；固定 wheel 的 LICENSES_bundled.txt 声明 binary wheels 为 GPLv2，另列 LGPLv3 / MinGW 等；不能以源码许可概括二进制 | <https://github.com/bigcat88/pillow_heif> |
| numpy | 源码 >= 1.24.0；本次固定 2.5.5 | wheel 元数据：BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0；内嵌声明另核 | <https://github.com/numpy/numpy> |
| qrcode | >= 8.0 | BSD-3-Clause | <https://github.com/lincolnloop/python-qrcode> |
| rich | >= 13.0.0 | MIT | <https://github.com/Textualize/rich> |
| beautifulsoup4 | 最新 | MIT | <https://code.launchpad.net/beautifulsoup> |
| lxml | 最新 | BSD-3-Clause | <https://github.com/lxml/lxml> |
| playwright | >= 1.40.0（可选） | Apache-2.0 | <https://github.com/microsoft/playwright-python> |
| onnxruntime | >= 1.17.0（可选） | MIT | <https://github.com/microsoft/onnxruntime> |
| 7-Zip（内置 `7z.exe` / `7z.dll`） | 26.06 | LGPL-2.1-or-later（含 unRAR 限制条款） | <https://www.7-zip.org/> |
| Dolt（内置 `src/toolbox/bin/dolt/dolt.exe`，可执行文件仅本地保留不入 Git） | 2.9.1 | Apache-2.0；全文见 `src/toolbox/bin/dolt/LICENSES` | <https://github.com/dolthub/dolt> |
| PyYAML | >= 6.0 | MIT | <https://github.com/yaml/pyyaml> |
| PyMuPDF | 本次固定 2.2 | wheel 元数据：Dual Licensed - GNU AFFERO GPL 3.0 or Artifex Commercial License；2.0 的精确tag AGPLv3证据见2026-12-02复核L-02，2.2精确tag/源码对应待复核 | 见2026-12-02许可复核L-02 与 2026-12-17依赖升级记录 |
| pymupdf4llm | 本次固定 2.2 | 占位wheel仅含元数据；2.0 的精确tag AGPLv3证据见L-05，代码已迁入PyMuPDF2.x；2.2生成映射与实际随包材料待验 | 见2026-12-02许可复核L-05 与 2026-12-17依赖升级记录 |
| pymupdf-layout | 本次固定 2.2 | 占位wheel仅含元数据；2.2明确授权/生成映射待核；仓库重定向后的Layout-Demos MIT不能套用 | 见2026-12-02许可复核L-05 与 2026-12-17依赖升级记录 |

2026-11-30 时点固定 57 包的逐项声明、wheel 与 METADATA 摘要、114 个声明关联文件路径/长度/SHA-256，见 [固定生产 wheel 许可证据清单](Progress/security/2026-11-30_locked-wheel-license-inventory.md)；2026-12-17 升级后为59包（新增 pyside6-webengine/pyside6-pdf）。本批重新验证全部固定 wheel；54 包内发现候选文件（53 包在 .dist-info 内），88 条 License-File 均有对应文件。候选数量不等于完整许可覆盖，包级 MIT/BSD 不概括原生/内嵌组件。pillow-heif、PyMuPDF、Qt、flatbuffers、占位包和内嵌第三方声明共六组未决项详见清单；本文件不是发布放行或已履行全部义务的证明。

2026-12-17 低风险升级更新了 qrcode 8.3.1、PyYAML 6.0.5、lxml 6.2.1、pillow-heif 1.9.0、numpy 2.5.5、PyMuPDF/pymupdf4llm/pymupdf-layout 2.2、onnxruntime 1.32.0 共 9 个固定 wheel；同日第二批中风险升级更新 httpx 0.29.0、cryptography 51.0.1、playwright 1.66.0；pydantic 批次升级 pydantic 2.14.4 / pydantic-core 2.50.5；PySide6 批次升级 PySide6/Essentials/Addons/shiboken6 6.12.1，并新增 WebEngine/Pdf 6.12.1.140，固定集合由 57 包变为 59 包；全量传递依赖批次将 anyio 4.16.0、charset-normalizer 3.5.3、flatbuffers 26.12.11、idna 3.22、markdown-it-py 4.4.0、packaging 26.4、protobuf 7.37.0、pycparser 3.12、pyee 16.1.0、soupsieve 4.1.5、typing-inspection 0.4.5、urllib3 2.8.1 更新到最新。新 wheel 的官方 PyPI JSON、实际字节 SHA-256、METADATA 许可字段与 OSV 查询记录见 [依赖锁升级记录](Progress/security/2026-12-17_dependency-lock-upgrade.md)；新版本完整许可材料复核与最终分发验收尚未重做，本文不据此证明发行条件已全部落实。

2026-11-30 后续 SEC-14 修复已将 certifi 固定为 2026.11.20（MPL-2.0）、soupsieve 固定为 4.1.3（MIT）、urllib3 固定为 2.8.0（MIT），三份官方 wheel 的许可文件内容摘要与旧固定版相同；2026-11-30 时点的 57 包声明及更新证据见 [SEC-14 复查](Progress/security/2026-11-30_sec14-review.md)。同版本 Qt 的 LGPL3/GPL3 以及 flatbuffers 的 Apache2 全文已从可信上游取得，实际产物保留仍待验收。pillow-heif 随包汇总列 x265 4.2 / libde265 1.1.2，但本次实际加载为 4.3+1-e9b8812 / 1.1.1，源码与二进制对应仍未闭环；不据此宣称整体许可兼容或可发布。

### 关于 mutagen 与 GPL-3.0

`mutagen` 以 GPL-2.0-or-later 授权，是**本项目整体采用 GPL-3.0 的直接原因**。两者兼容
（GPL-2.0-or-later 允许选择后续版本）。这只说明本项目选择 GPL-3.0 的历史依据，不能据此替代其余依赖、具体二进制和实际分发材料的逐项审查。

### 关于 PySide6 与 LGPL-3.0

本次六个 6.12.1 / 6.12.1.140 wheel 的许可表达式见上表；各包只找到 LicenseRef-Qt-Commercial.txt
这一单独许可文件候选，文件内容为商业许可说明，不能替代开源许可全文与实际模块的第三方声明。
同版本LGPL3/GPL3全文及Core/Multimedia/Svg/SpatialAudio源码头已取得，这些样本支持项目既有GPL3路径；不把备选LGPL路径的重链接要求同时作为GPL3路径的必然义务。最终模块/插件/native闭包、对应源码及适用安装信息与声明保留尚未验，未构建或检查实际发行包，不能声称全部义务已履行。

补充：pillow-heif实际x265短修订已解析为`e9b88125dc21393b3fd8d68e98083bdfb89778a8`，源码头为GPL-2.0-or-later；Windows MSYS2动态依赖解释其与Linux/macOS配方版本差异，实际DLL对应包修订/补丁仍缺。flatbuffers同tag完整tree未发现NOTICE，无须补造；Apache2全文实际随包仍待验。PyInstaller及hooks-contrib的精确COPYING和bootloader exception已取得，授权未知这一调查子项已澄清；完整native/tool/model闭包和最终保留不能由顶层许可替代。

### 关于内置 7-Zip

- 文件：`src/toolbox/bin/7z.exe`、`src/toolbox/bin/7z.dll`，许可证原文见同目录 `7-Zip-License.txt`。
- 版本与来源：7-Zip 26.06 x64 官方发行版，未修改二进制内容。
- 许可证：主要部分按 **GNU LGPL-2.1-or-later** 分发；其中 unRAR 代码带有额外限制
  （仅可用于解压 RAR，不得用于开发 RAR 压缩程序），本项目只调用其解压能力。
- 用途：网盘下载完成后的可选解压，以及项目内的压缩包处理；发布包通过 `tools/build.py`
  的 `ADD_DATA` 一并携带，未改变其授权条件。

### 关于内置 CCTV 投屏取流引擎

- 文件：`src/toolbox/cctv_cast/worker.py`、`pool.py`、`transport.py`、`quality.py`、
  `vendor/ysp-live.py`、`vendor/UPSTREAM.json`，随 `tools/build.py` 的 `ADD_DATA` 一并携带。
- 来源：[akiralereal/iptv](https://github.com/akiralereal/iptv)（GPL-3.0）的
  `extractors/yangshipin/cast/`；其中 `vendor/ysp-live.py` 上游为
  [waastudios/ysptp-docker](https://github.com/waastudios/ysptp-docker) v9.5.0
  （commit `b7c0fb3e6cc372c362ddf10caae39bf641ea81c2`），文件未修改，
  SHA-256 `ca9fd3efb912c9dd45163acb17945aac242f1e4aac2cd0d26314271f5a4aa0fd`。
- 许可证：**GPL-3.0**，与本项目 `LICENSE`（GPL-3.0）兼容，按原始许可使用。
- 用途：录制 CCTV 公开频道时按需启动本机回环 worker，通过央视频设备协议获取未加密
  投屏 HLS 流；不读取用户 Cookie/账户数据，匿名设备状态仅保存在 `config/cache/cctv_cast/`；
  固定传 `--no-engine`，不启动其 Node 伴生引擎，不执行上游外部脚本。

---

## 二、外部程序（不在本仓库内分发）

当前下载器固定使用 gyan.dev FFmpeg 9.1 essentials、ModelScope 的固定转写程序/模型修订，以及 mihomo v1.19.34 官方 ZIP，具体 URL、长度与摘要见 component_assets.py 及 proxy/install.py。固定摘要只证明与选定发行文件一致，不替代该二进制及其依赖的许可审查；转写可执行文件的完整依赖/许可审查仍未闭环。CLIP、独立 headless shell 自动下载及 FULL 收集/构建因完整可信清单尚未验收而明确停止；不再默认复制宿主程序和浏览器缓存进入 FULL。用户主动选择的外部工具/模型仍是单独的来源边界。

| 程序 | 说明 |
|---|---|
| **FFmpeg / ffprobe** | 视频转换、切割、合并、抽帧、元数据写入均调用用户本机已有的 FFmpeg。本项目不打包、不附带其二进制，用户需自行安装并遵守其许可证。若使用 `--enable-gpl` 构建版本，其 GPL 义务由使用者自行承担；建议使用 LGPL 构建版。 |
| **faster-whisper** | 可选的字幕转写后端，由用户自行安装，本项目不随包分发。 |
| **CLIP 图像编码器（ONNX）** | 资产页「图识别（以图搜图）」的可选本地模型，由用户自行下载，本项目不随包分发；模型许可证以下载来源的发布页为准（推荐 Xenova/clip-vit-base-patch32，其来源模型为 MIT）。 |
| **BiRefNet_HR（ONNX）** | 图片裁切页「周边」模式的可选扫描精裁模型，由用户在全局设置按需下载到 `models/scan_crop/`，不随安装包分发；来源：<https://github.com/ZhengPeng7/BiRefNet/releases/tag/v1>，仓库许可证为 **MIT**。固定发布资产 `BiRefNet_HR-general-epoch_130.onnx`，下载逐字节校验长度与 SHA-256。 |
| **SAM 2.1 base_plus（ONNX）** | 可选扫描精裁模型，由用户按需下载到 `models/scan_crop/`，不随安装包分发；来源：<https://huggingface.co/onnx-community/sam2.1-hiera-base-plus-ONNX>（基于 `facebook/sam2.1-hiera-base-plus` 的 ONNX 转换），模型卡声明 **Apache-2.0**。固定提交逐文件校验长度与 SHA-256，使用前须遵守原始模型及仓库许可。 |
| **必剪 / 剪映** | 字幕转换通过其公开接口调用，不包含任何其客户端代码或资源。 |
| **mihomo（Clash Meta）内核** | 「网络代理」页的内置代理内核，可选组件，由用户在该页或全局设置中自行下载，本项目不随仓库分发其二进制。内核按 **GPL-3.0** 授权，来源：<https://github.com/MetaCubeX/mihomo>。本项目只以其命令行方式启动并调用其本地控制接口，未修改内核代码；分发该二进制时须同时提供其对应源码与许可证。节点（提供商）内容由用户自行提供，与本项目无关。 |
| **llama.cpp（本地总结 CPU / Vulkan GPU 引擎）** | 可选的本地文本推理组件，固定官方版本 **b12758**，用户在全局设置中按需下载 CPU 或 Vulkan GPU 模块，标准版与 FULL 安装包均不内置。来源：<https://github.com/ggml-org/llama.cpp/releases/tag/b12758>；核心项目许可证为 **MIT**，原文：<https://github.com/ggml-org/llama.cpp/blob/b12758/LICENSE>。本项目只调用未修改的独立程序及本机接口，不引入 `llama-cpp-python`；下载组件必须保留其随附的 LICENSE、NOTICE 与第三方声明，Vulkan 等第三方库/驱动仍按各自许可证使用，不将核心 MIT 声明当作其全部依赖的统一许可。 |
| **本地总结 GGUF 模型** | 与推理引擎分开配置，由用户按需下载或选择自行持有的本地文件，标准版与 FULL 均不附带。每个模型的许可、适用条件与来源以对应发布者的模型卡和 LICENSE 为准；GGUF 文件格式不改变模型权重原有的许可条件，不能把 llama.cpp 的 MIT 许可延伸到模型权重。 |

---

## 三、已并入本项目的第三方代码

### Unlock Music（音乐解锁）

- 项目地址：<https://git.unlock-music.dev/um/web>（原 GitHub 仓库已于 2022 年因 DMCA 投诉下架）
- 许可证：**MIT**
- 许可证原文：<https://git.unlock-music.dev/um/web/src/branch/master/LICENSE>
- 引用范围：`src/music_unlock.py`（全格式解密算法移植）与 `src/toolbox/_unlock_keys.json`（密钥表）
- 说明：本项目将 Unlock Music 的 TypeScript 解密算法移植为 Python，覆盖 ncm / qmc / mflac / mgg / kgm / kwm / xm / tm / x2m 等格式。MIT 与 GPL-3.0 兼容，此处保留其原始版权声明。

```
MIT License

Copyright (c) Unlock Music contributors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

> 提示：该算法的用途受《中华人民共和国著作权法》关于「规避技术措施」条款的约束。本项目仅在
> 用户对**自己合法持有**的音频文件做格式恢复时提供便利，不提供任何内容分发能力。

---

## 四、参考与致谢（未复制源代码）

| 来源 | 用途 | 说明 |
|---|---|---|
| **dycast**（<https://github.com/skmcj/dycast>） | 抖音直播弹幕 | 仅参考其记录的 protobuf **字段号**（通信协议的事实性信息），解析逻辑为独立实现，未复制其源代码。原仓库未声明许可证，本项目与其无代码层面的派生关系。 |
| **BililiveRecorder**（<https://github.com/Bililive/BililiveRecorder>，GPL-3.0） | 录播录制 | 参考其 FLV 流式转存与弹幕 XML 格式的设计思路，未复制其 C# 源代码。 |
| **video-parser** | 多平台视频解析 | 参考多平台解析的整体思路，具体实现为本项目独立编写。 |
| **EchoMusic**（用户提供的 `EchoMusic-main_2.zip`，package 声明 GPL-3.0-only）与 **KuGouMusicApi**（<https://github.com/MakcRe/KuGouMusicApi>，MIT） | 歌曲榜单查询 | 参考歌曲榜单交互及原生接口路径、参数、签名协议和字段含义；Qt / WebUI、响应归一化与受控传输为独立实现，不复制 Vue / Electron 组件、图标、图片或运行依赖。 |

如后续引入其他开源实现，须在此登记来源、许可证与引用范围。

---

## 五、构建工具链

| 工具 | 许可证 | 说明 |
|---|---|---|
| PyInstaller | GPL-2.0-with-exception | 其许可证附带例外条款，明确允许用其打包任意许可的应用程序，不影响本项目的 GPL-3.0 授权。 |

---

## 六、本项目自身的许可

- 许可证：**GNU General Public License v3.0**，全文见根目录 `LICENSE`。
- 著作权人：歆慕（XINMU）及本项目贡献者。
- 项目地址：<https://github.com/FmjjTool/FMJJRecordedBroadcast>

在遵守 GPL-3.0 的前提下，你可以自由使用、修改和再分发本项目。再分发时须保留本文件与
`LICENSE`，并在修改过的文件中注明修改内容与日期。

---

## 七、免责声明

本项目为粉丝向的数据归档与录播后期辅助工具，仅供个人学习、研究与内容整理使用。

- 使用者应遵守所访问平台的用户协议、robots 协议及所在地法律法规，不得用于批量抓取、
  商业分发或其他侵害第三方权益的用途。
- 本项目不提供、不存储任何账号凭据；所有登录态由使用者在本地自行配置并保管。
- 因使用本项目产生的任何法律风险与后果，由使用者自行承担。

---

最后更新：2026-12-17
