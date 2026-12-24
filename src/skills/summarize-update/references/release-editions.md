# 标准版与 FULL 内置版

本文件是双版本发布的唯一正文，入口为 [summarize-update](../SKILL.md)。修改 tools/build.py、内置清单、依赖解析或排查“装了仍缺依赖”，以及构建/发布 FULL 时完整读取。总约定、真实凭据与实例保护仍适用；读取本文件不授权构建、发布或接入真实数据。

## 当前状态与两形态

**2026-12-24 现行状态**：tools/build.py保留--prepare-full与--edition standard|full入口，但FULL准备、装配和构建因CLIP/浏览器缺发布者独立完整性清单、完整分发审查未完成而明确拒绝；拒绝发生在复制主机组件、清理构建目录或写入FULL_EDITION之前。标准构建只核对唯一的 CPython 3.15.3 Windows AMD64 59包运行时锁（其中 onnxruntime 为本地源码构建来源，不自动下载，需显式提供wheel），构建工具链只接受 CPython 3.15 Windows AMD64 与 `tools/requirements-build.lock.cp315-win_amd64.txt`。--skip-build不绕过。运行时仍由src/toolbox/edition.py判断形态，updater.py保留分流。下表的FULL内容是形态/恢复验收契约，不表示当前可构建或已完成发行验收。

| 项 | 标准版 | FULL 内置版 |
| --- | --- | --- |
| 定位 | 保持既有轻量形态，外部组件按需准备 | 内置下表指定组件；可选本地总结组件除外 |
| 默认安装器名 | `FengMingToolbox_Setup_<版本>.exe` | `FengMingToolbox_Full_Setup_<版本>.exe` |
| 版本/源码 | 同一 APP_VERSION 与同一发布源码 | 同左，不独立编号 |
| 更新源 | 同一 Release，严格匹配标准前缀 | 同一 Release，严格匹配 FULL 前缀 |
| 安装身份 | 同一 AppId、默认安装目录及配置 | 同左，覆盖安装路径，不做第二套用户数据 |
| 实际体积 | 以本次文件字节数为准 | 以本次文件字节数为准，不承诺固定 MB |

现有 AppId 为 `8F6A2C71-9D4E-4B57-A3C2-7E9F01B5D384`；构建产物名默认取 APP_NAME，使用 --name 时核对更新器前缀，不可因更名导致更新不可达。不要把标准版“不改变既有行为”误写为跨依赖/工具版本“逐字节相同”。

## 形态与资源契约

- edition() 的实际顺序：开发/测试环境变量 `FMJJ_EDITION`（standard/full）→ 程序根 `FULL_EDITION` 标记 → standard。APP_VERSION 只在 `src/version.py` 维护，形态不写成第二版本号。正式验收排除意外环境变量覆盖。
- 标准版与 FULL 共用代码、配置与 AppId，不增加第二更新地址、账户库、配置目录或依赖安装入口。运行数据不可写时的用户目录回退按当前实现核对，不借切换形态迁移/清空真实数据。
- 全局设置是安装/下载/卸载唯一入口；FULL 仅对实际存在并通过检测的内置项显示“已内置”。不能因标记存在便把所有组件判为可用；Git、node+ npm、本地总结等可选项不因此变为内置。

| 组件 | 包内位置 / 当前查找 | 构建与验收要求 |
| --- | --- | --- |
| FFmpeg / ffprobe | `bin/`；utils.py 当前明确自定义优先，留空时安全绝对 PATH → 程序目录（包根、bin、ffmpeg 等候选）→ 受管目录；选定来源校验失败不切换其它版本 | 本机自选工具与应用分发组件区分；捆绑 / 受管组件继续固定包校验，FULL 准备门禁不变；干净环境确认无需系统 PATH |
| Playwright headless shell | `browsers/chromium_headless_shell-<rev>/`；frozen 且包内目录存在时 browsers_dir() 选包内，否则用户 LocalAppData | 只放 headless shell，不放完整 Chromium 或浏览器 profile；启动前设置 PLAYWRIGHT_BROWSERS_PATH |
| 本地转写程序 | `models/whisper-faster.exe` | 从可信的纯程序文件准备，不整目录复制用户 models |
| 转写模型 | `models/faster-whisper-base/`；tools/build.py 的 `WHISPER_MODELS` 当前仅 base | 仅打指定 base；small/medium/large 按需，不因本机已下载而带入 |
| CLIP 图识别 | 形态约定目录为 `models/clip/`；当前 image_embedding.py 只使用用户显式选择的本地 ONNX，不自动挑选包内或默认目录未知模型 | 恢复自动发现前，建立固定可信清单并在每次加载前复验；当前不表示包内模型已可自动使用 |
| 抖音签名 node | Playwright driver 自带 node.exe；multi_downloader._find_node() 为 PATH → driver → 常规/宿主安装位 | 复用已有 driver node，不额外塞 `bin/node/node.exe`；内置 node 不含 npm，不能当作资料站前端构建环境 |
| 7-Zip | 既有 `_internal/toolbox/bin` 资源 | 保持既有 ADD_DATA 与第三方声明 |

运行时当前只自动尝试系统Edge → Chrome；缺少可信清单的headless自动下载及未验证旧缓存执行已暂停。上表的包内浏览器目录是既有形态契约，不能据目录存在恢复该执行路径。恢复必须先完成固定可信清单、执行校验及隔离兼容验收，并核对共享影响授权。

## FULL 解除拒绝的必要门禁（SEC-16，尚未完成）

以下项目全部具有证据后，才可另行恢复准备、装配与构建；保留 `--prepare-full` / `--edition full` 命令不代表已放行。

1. **CLIP 清单**：从发布者固定不可变 revision 的元数据独立取得精确文件名、长度、SHA-256、许可及所需外置权重闭包，审查后写入源码清单。镜像、自有缓存或下载后自行计算的摘要不能充当来源凭据。当前未取得本轮可验的发布者清单；推荐下载与未知默认模型自动选择继续拒绝。
2. **浏览器清单**：明确与生产锁定 Playwright 匹配的 revision、平台及架构；核对浏览器 ZIP 的独立可信长度/hash，以及解压后的执行文件、DLL、资源和许可闭包。Playwright wheel 校验不认证另行下载的浏览器 ZIP；缺任一项不得执行旧缓存，也不能通过 executable_path / channel / env / ignore_default_args 或额外命令行参数绕过统一启动约束。
3. **下载与装配**：在独立空缓存下验证固定来源、TLS、DNS/重定向边界、总时限、字节上限、取消、损坏/截断、链接/路径逃逸与失败不覆盖；在复制宿主组件或清理构建目录前核验完整分发清单，不复制宿主缓存凑齐文件。
4. **实际功能**：干净 Windows 中验证离线首次启动、只读安装位置、浏览器所需采集、CLIP 真实图片编码、FFmpeg/转写/签名等原生功能；对本次影响的真实平台与八模块范围先核对授权。假模型、mock driver、假内核和静态检查只能证明对应拒绝/接线，不能代替真实运行验收。
5. **许可与产物**：逐项审查本次固定组件许可和分发要求，完成实际标准/FULL 构建、整包隐私扫描、无用户配置/profile/日志/可选 LLM 的检查，以及版本/形态/升级保留验证；记录最终产物字节与 SHA-256。没有实际产物则不得宣称发行验收通过。

2026-11-30 本轮只验证了 FULL 准备、装配与 CLI（包括 `--skip-build`）在危险副作用前拒绝；未解除门禁、未复制或构建发行产物。

## 当前实现的验收风险

当前实现和仍需验收的边界如下；历史存在性检查和写探针问题已由本轮安全实现取代：

- prepare_full_vendor() / stage_full_bundle()直接拒绝不完整的FULL准备与装配，不再把警告或文件存在性当完整可信证据；恢复前仍须逐文件可信清单、浏览器完整性、干净环境启动与许可验收。禁止为完成构建而跳过门禁或复制宿主缓存。
- asr_engine.get_models_dir()已改为无写探针的安全目录选择；程序与模型下载使用固定修订、逐文件长度/hash及受控发布，执行前复验。目录可选不代表Program Files权限及整组模型运行兼容已验收；只读安装条件和真实转写仍须在隔离环境单独验证。
- 全局设置的 `_FULL_BUNDLED` 当前覆盖 ffmpeg、ffprobe、pw_shell、asr_program、asr_model、clip_model，且检测 ok 才标“已内置”。不要写成“所有检测项均已内置、无条件零缺失”。

本轮若只是技能维护，只记录这些边界，不为文档整理自动修改 tools/build.py、运行时、用户安装或真实配置。

## 构建与隐私

1. 完整发布按主入口授权与版本流程。准备独立构建目录，使用已确认的本次发布源码（含待提交的版本号修改），不引用用户运行目录。最终 tag 内容必须与构建源码对应。标准版先构建并验收，再构建 FULL；后一次构建会清理共享 `dist/<name>` 与 `build/`，先保存前一形态的验证结论和安装器。
2. python tools/build.py --prepare-full当前明确停止，不复制PATH中FFmpeg、宿主转写程序或浏览器缓存。恢复时只能使用已审查的固定组件清单，核对来源、长度/hash、许可与输出范围；供应商目录不能含账户、profile、日志或历史输出，不以已有本机文件替代可信来源。
3. 标准版使用 python tools/build.py --edition standard；FULL 使用 python tools/build.py --edition full。FULL 装配把 `bin/`、`models/`、`browsers/` 追加到 `dist/<name>/` 并写 `FULL_EDITION`。标准版产物中不得有该标记或残留 FULL 组件。
4. 不使用 --skip-build 把残留 FULL 目录直接重新封成标准版；若显式跳过构建，必须先验证目录正是本次指定源码与形态。失败停止，不能绕过隐私扫描或删除保护。
5. tools/build.py 隐私扫描和可选 LLM 排除必须通过。`config/`、`logs/`、`download/`、真实 Cookie/Token、账号数据、浏览器 profile、用户缓存不得入包。模型本身的 `models/**/config.json` 是参数文件，不等于真实应用配置；仅按当前扫描的明确例外核对，不扩成通用 config 白名单。
6. 对每个实际声明发布的安装器记录名称、字节数、形态与 SHA-256。tools/build.py 按本版本磁盘存在的标准/FULL 安装器写 `SHA256SUMS.txt`，每包一行；清单中的每包都必须来自本次已验证产物，不能悄悄混入旧文件。
7. 同一个 Release 上传安装器与一份校验文件：标准单包通常 2 个必需资产，标准+FULL 通常 3 个；有额外获准资产时按实际清单核对，不固化资产数。

`build_full_vendor/` 是本地构建材料，不提交不推送。体积预算应来自本次组件测量，模型权重压缩率不能沿用可执行文件的估值。若工具或托管限制导致需分卷，先给出安装/更新兼容方案，不擅自变更发行格式。

## 本地总结组件不随 FULL 内置

用户于 2026-11-26 明确指定，优先于“全部外部依赖内置”等概括：

1. CPU 引擎、Vulkan GPU 引擎与 GGUF 大语言模型始终为用户自选可选组件，标准/FULL 均不预装、不自动下载，不因缺少它们计入必需依赖缺失或显示“已内置”。这不改变 ASR、CLIP、FFmpeg 与浏览器原有清单。
2. 安装/下载仍只在全局设置；CPU/GPU 与模型分别选择，总结功能页只消费已配置组件，不新建安装入口。
3. 存放于 `optional_components/local_llm/`，不可写时使用运行时 LocalAppData 后备位置；这些目录和模型不属于 `build_full_vendor`，不得复制进任何发行包。
4. 引擎采用受控官方 llama.cpp 固定版本和下载校验，保留原始许可/第三方声明；GGUF 许可按各自模型卡，不以引擎许可概括权重。不默认引入 llama-cpp-python 或 CUDA 大包。
5. PyInstaller/.spec 排除开发环境 llama_cpp，保留其他功能依赖。FULL 装配前及最终标准/FULL 产物都应阻断 `optional_components/local_llm`、GGUF、llama-server、llama 库误收集；发现时中止，不自动删除用户已下载内容。
6. CPU、Vulkan 真实推理、硬件兼容和实际包体积分别验收；静态排除/夹具扫描不能写成真实构建或推理通过。

## 更新与形态切换

- updater 按互斥前缀选择标准或 FULL，禁止模糊匹配串包；同一 `SHA256SUMS.txt` 为各资产提供对应行。
- FULL 包必须与同版本标准包/发布源码一致，不能拿上一版 FULL 冒充本版。某版仅供标准时，Release 明确说明，FULL 客户端应提示当前无 FULL 包；不假称本版双包齐全。
- 标准→FULL 为相同 AppId 覆盖升级；FULL→标准可能残留内置组件与标记，不宣称简单覆盖就变干净标准版。说明卸载重装或受控切换方案，任何执行仍需用户针对具体安装操作的授权，真实凭据禁令不放宽。
- 不为了切换形态删除真实配置、账户或下载记录；升级数据保留测试只用独立虚构数据和隔离安装。

## 许可与验收

发布前核对 THIRD_PARTY_NOTICES.md 中 FFmpeg 构建对应 GPL/LGPL、Playwright/Chromium NOTICE、Node.js、转写程序/模型、CLIP 与 7-Zip 的实际来源和许可；不内置带不兼容专有组件（如 libfdk-aac）的 FFmpeg。来源或许可不清晰即停止该组件分发，不能用旧版本声明代替本次核对。

| 验收 | 必须证明的结果 |
| --- | --- |
| 干净且隔离的 Windows 环境 | 未靠本机 FFmpeg/node/浏览器/模型 PATH 掩盖缺失 |
| 断网安装与首次启动 | 声明内置组件不需要临时联网下载；可选本地总结仍保持可选 |
| 只读安装权限 | Program Files 场景下浏览器、ASR、CLIP 路径实际有效，用户数据走正常回退 |
| 功能抽测 | FFmpeg、base 转写、图识别、抖音签名、所需浏览器路径及弹幕长连接分别验证，未测明确标注 |
| 形态与更新 | 标记/环境变量解析正确，两形态只挑对应安装器、哈希校验通过 |
| 虚构数据覆盖升级 | 标准→FULL 的假配置与下载记录保留；不接触真实账户 |
| 资产/隐私 | 本地、校验文件与 Release 的名称/字节/哈希一致，无运行数据、凭据或可选 LLM 误打包 |

功能抽测必须先核对录播八模块等授权，不能因发布文档列为验收就自行进入保护区。完整结果与未验证项按主入口和总约定报告。
