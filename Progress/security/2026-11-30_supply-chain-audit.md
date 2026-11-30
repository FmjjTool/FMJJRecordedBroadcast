# 依赖与发布安全覆盖审计

> 后续 SEC-14 复查见 [当前三项依赖修复与验收边界](2026-11-30_sec14-review.md)：certifi / soupsieve / urllib3 已分别固定为 2026.11.20 / 4.1.3 / 2.8.0；重新查询全部 57 包、Pillow 60 组去重、Windows 最小功能、11 项冷缓存及原生/许可补证均有实际记录。下文保留各历史批次事实，不代表 SEC-14 整体或发布门禁已通过。

日期：2026-11-30（北京时间）。本文件是 SEC-06 专项证据；任务执行情况汇入当天唯一日报。审计基线为 `53e7828a` 的相关源码，本次未改依赖、下载器或构建代码，未构建、发布、安装、升级或执行外部二进制。真实配置、账户、Cookie、浏览器 profile 与运行实例未接入。

## 第三至五批现行实现与验收边界（2026-11-30）

本节更新下方首轮历史观察。第三、四批已修改安装/下载/构建入口，第五批只补充生产锁的真实隔离安装与有限运行验证，未改业务源码、版本或固定清单；宿主生产环境、独立厂商工具/模型及发行构建未参与，不能放行发布。

- 固定目标为CPython 3.12 Windows AMD64：requirements.lock.cp312-win_amd64.txt与dependency_lock.py记录57包闭包、精确版本/官方wheel URL/长度/SHA-256；来自本轮取得的官方PyPI发行元数据，不以本机缓存摘要建立信任。源码开发requirements仅保留兼容范围。第五批已补完57包真实隔离安装与下述基础兼容验证，仍不代表全应用或其它目标平台通过。
- dependency_installer只接受白名单与固定目标；先下载并复验整个闭包，再用隔离解释器、私有wheel目录、--no-index --no-deps --only-binary=:all: --require-hashes离线pip；剥离继承的PIP/PYTHON/WebUI环境、固定空配置源、总预算上限900秒、取消及Job失败拒绝。安装后核对闭包版本与新子进程导入。失败或取消可能保留已安装部分，不承诺安装事务。
- 标准build在读取版本、PyInstaller检查和清理前验证目标及57包元数据版本，--skip-build不能绕过。此门禁不证明宿主已安装文件字节可信，也没有锁完整打包工具链或执行实际构建。
- component_trust实施固定来源/修订/长度/SHA-256、有界受控传输、取消、路径和原子发布。FFmpeg固定9.1发行sidecar来源；ASR程序固定ModelScope修订63e8a9c94e116efafb015d4780a6bf711c9c326d，五组模型各固定修订与逐文件白名单，详情见component_assets.py。FFmpeg双exe先整组验证后发布新版本目录；ASR先校验来源/目标再探测路径，不读取远端路径直接落盘。
- CLIP与浏览器内核缺发布者完整性清单，自动下载及旧未验证headless fallback明确拒绝；保留用户自行选择本地CLIP文件和系统Edge/Chrome路径。FULL准备/缓存收集/构建在任何清理或主机缓存复制前拒绝。此为功能受限，不表述为已恢复可用或完整供应链闭环。
- 第四批已获用户具体授权：代理解析与新启动统一执行 require_verified_core，受控根内每次核对固定官方 ZIP 及其派生 exe，运行配置准备前与 Popen 前复验，未知 PATH/捆绑/自定义/旧文件不回退；已运行代理不自动停止。设置页取消未验证“已找到”及部分包“可续传”，同步下载说明。28项执行链及完整设置页限定离屏5状态通过；安装器重跑70通过、3符号链接权限跳过。详细逐接口证据见接口盘点第四批。代理API/提供商/网络/通用进程管理不在本次修改内；不承诺同账户攻击者竞争下原子执行。

既有隔离验证：trust38/38，FFmpeg/ASR/CLIP/browser/FULL消费者29/29；代理73项中70通过、3符号链接权限跳过；依赖安装/构建17/17、子进程9/9。依赖红测初14项9失败，子进程红测9项3失败/1错误，修复后原断言通过；新增3项构建门禁覆盖成功与失败。另在一次性venv用两份虚构wheel运行真实离线pip，该次外网尝试0、生产包安装0、宿主安装0，完成后该venv自动清理。Windows Job、超时、取消、输出及线程启动失败使用自有真实辅助进程验证；不启动用户实例。以上旧用例本批未因文档更新重复执行。

第五批已实际取得并逐包复验全部57个固定wheel，共417729087字节。仅在独立CPython 3.12.0 Win64 venv中，使用私有wheel目录及 --no-index --no-deps --only-binary=:all: --require-hashes 运行真实离线pip；安装退出0，运行时版本锁核对通过，pip check退出0。随后30个模块导入、NumPy运算、PNG读写、Fernet、AES ZIP、lxml、PyMuPDF和Qt离屏绘制7项最小功能全部通过；导入进程Python网络守卫观测尝试0，不据此声称原生库全部网络系统调用均已监控。缓存复验、安装及基础运行段耗时240.64秒，不包含此前网络预取时间。

安装后的独立核对：57包 / 26个直接依赖 / 53条当前生效依赖边的Python范围、版本约束和声明闭包均通过；从固定wheel的RECORD逐项对照隔离site-packages，9705个文件长度/hash一致，0差异。明确排除66条RECORD自哈希及重定位headers/man/scripts记录，不验证pip生成文件、额外未列文件或宿主环境。53个wheel的.dist-info中发现LICENSE/NOTICE类文件；这是文件/元数据清单，不是完整许可审查。

网络失败轨迹保留：前两次26/36包的历史结果未删除；本批先中断自有IPv6下载以调整路径，再以IPv4优先、3路预取达到56包后在1200.45秒安全取消，未开始pip。最后PySide6 Addons由隔离验证工具使用同一固定URL的3段有界GET补取，拒绝重定向并严格核对206、Content-Range、长度和编码；314.44秒后组装，再由原可信校验器核对完整168208836字节及固定SHA-256，随后原验证脚本逐包复验全部缓存并执行上述离线安装。生产下载器、固定值及最高900秒的安装总预算约束均未修改；不宣称冷缓存全量自动下载已通过时限验收，也未给产品增加续传能力。

Pillow仅对已留存的5条官方OSV快照按ID/alias传递合并，得到5组；固定13.0.0不落入这5份快照记载的受影响范围，旧观察版本11.3.0仍命中。未刷新漏洞库、未用恶意媒体验证可达性，也未修改宿主Pillow，不能推导全部依赖无已知漏洞。完整结果保留在_smoking/security4_20261130_lock的production_lock_result.json、installed_metadata_result.json、installed_payload_result.json、cached_pillow_result.json及分次下载记录，不入库。

仍待：完整应用页面/业务与其它平台/解释器兼容、冷缓存自动下载时限、完整传递与原生/工具链漏洞和许可审查、Pillow新公告与实际可达性、真实发行隐私扫描、独立厂商工具/模型运行及完整GUI；代理其余API/网络/生命周期尚未逐接口验收。现有固定值及有限运行结果不构成无漏洞或可发布保证。

## 第六批：57 个固定 wheel 的许可证据盘点（2026-11-30）

本批静态读取既有已验证缓存，57/57 个 wheel 的长度及 SHA-256 再次与固定清单一致（417729087 字节），逐包核对 METADATA 名称/版本；未联网取包/许可、未安装或执行包代码、未运行构建和用户实例。新增 [逐包许可证据清单](2026-11-30_locked-wheel-license-inventory.md)，记录57包的声明原值、wheel/METADATA摘要及114个声明关联文件的路径、长度和摘要。54包存在候选（53包位于.dist-info内）；88条License-File声明均可解析到实际文件。21包含632个原生后缀文件；此计数不覆盖静态链接或二进制资源。

已证明并修正 THIRD_PARTY_NOTICES.md 的缺漏：pillow-heif 1.7.0 内嵌文件将二进制 wheel 列为GPLv2，不能仅写源码BSD；补列PyMuPDF 2.0的AGPL/商业双许可短声明与两个2.0元数据占位包；按wheel原值记录Qt四包及NumPy复合表达式，撤回“项目GPL声明已完整覆盖Qt全部分发义务”的未验证结论。未改变应用许可、依赖版本、来源/hash或生产实现。

六组未决分发审查项为pillow-heif二进制与源码许可边界、PyMuPDF授权选项及全文、Qt实际模块与开源/内嵌声明、flatbuffers独立许可/NOTICE候选缺失、两个PyMuPDF占位包的声明依据、其它内嵌原生第三方声明与源码/打包保留。清单只完成证据定位和纠偏，不断言不兼容、无许可或已可发布。所有包的完整许可审查、工具/模型/解释器/构建链和实际发行材料仍未完成；SEC-14/16保持部分完成。

证据保留在_smoking/security5_20261130_licenses/wheel_license_inventory.json；独立ZIP/声明关联/Markdown回读及范围核对见verification_result.json。仅提交本清单、供应链审计、第三方声明与唯一日报本节增量；临时脚本/证据不入库，不清理此前自动审批拒绝的目录或其它任务产物。

## 首轮历史基线（保留审计轨迹）

> 下文为最初只读审计时的发现及宿主版本观察。其“未修改/未锁定/未修复”描述由本节对应实现取代；漏洞候选仍只是当时查询记录，本轮没有重新联网查询或处理全部候选。

## 验收结论

SEC-06 的覆盖盘点与部分隔离验证已完成，供应链安全补齐仍未完成：生产依赖尚不可复现，部分二进制/模型缺预期完整性清单，隐私扫描存在已证明的漏检，本机 Pillow 11.3.0 命中官方漏洞数据库记录。不能据此放行发布或声明全软件安全完成。

## 依赖与漏洞检查

- `requirements.txt` 共 26 个直接依赖声明，其中只有 `pyzipper==0.4.0`、`pycryptodomex==3.24.2` 精确固定；其余使用下界、范围或未指定版本，没有完整传递依赖及发行文件哈希。受控文件枚举只发现此 requirements，未发现 uv/poetry/Pipfile/pylock 等锁文件。
- `src/toolbox/dependency_installer.py:25` 的固定安装项白名单、防命令注入、打包态拒绝 pip、超时、取消与安全阶段消息均已存在；`:265` 除证据加密依赖外仍按未锁定包名安装，不是可复现构建来源。本次只静态核对，未调用安装接口。
- 在 `Progress/`、`src/skills/`、`requirements.txt`、`build.py` 中检索 pip-audit / osv-scanner / safety / 漏洞扫描等，未找到已有执行记录；这只说明本次查阅范围内未发现，不等于项目历史从未扫描。本机未安装 `pip_audit`。
- 本次通过官方 OSV `POST /v1/querybatch` 查询下表 26 个本机已安装直接包的精确版本；仅发送公开包名和版本，没有发送配置、路径或凭据。请求成功，Pillow 返回 96 条候选记录，其余 25 项此次未返回候选记录。96 含不同数据库/别名记录，不能视为 96 个独立漏洞；无候选不代表无漏洞。
- 这不是生产锁环境或完整传递依赖扫描。尚未扫描 Python、Qt、Chromium、FFmpeg、7-Zip、模型运行库及产物中的实际原生库版本，也未执行恶意样本复现。

| 直接依赖 | 本机元数据版本 |
| --- | --- |
| PySide6 | 6.11.2 |
| httpx | 0.28.1 |
| rich | 15.0.0 |
| openpyxl | 3.1.5 |
| pydantic | 2.13.5 |
| pydantic-core | 2.46.5 |
| requests | 2.34.2 |
| cryptography | 50.0.1 |
| pycryptodome | 3.23.0 |
| qrcode | 8.2 |
| mutagen | 1.48.1 |
| beautifulsoup4 | 4.15.0 |
| PyYAML | 6.0.3 |
| lxml | 6.1.3 |
| websocket-client | 1.9.2 |
| pillow | 11.3.0 |
| pillow-heif | 1.7.0 |
| numpy | 2.5.4 |
| pywin32 | 312 |
| send2trash | 2.2.0 |
| python-docx | 1.2.0 |
| PyMuPDF | 2.0 |
| playwright | 1.62.0 |
| onnxruntime | 1.31.1 |
| pyzipper | 0.4.0 |
| pycryptodomex | 3.24.2 |

已获取下列五条 OSV 详情；均未标 withdrawn，affected versions 显式包含 Pillow 11.3.0。修复版本来自各条记录，不表示统一升级到某版本便解决全部候选记录或兼容性问题。

| 数据库记录 | 已核对的内容 | 记录中的修复版本 |
| --- | --- | --- |
| GHSA-22hg-r758-rrw9 / CVE-2026-112390 | MIC 的嵌套 TIFF 可能引发死循环 | 13.0.0 |
| GHSA-24rc-8hj2-v98c / CVE-2026-96638 | BMP RLE 解码内存放大拒绝服务 | 13.0.0 |
| GHSA-254f-3936-288h / CVE-2026-112391 | PdfParser 无界递归 | 13.0.0 |
| PYSEC-2026-165 / GHSA-wjx4-4jcj-g98j | 版本范围已命中，细节与可达性待评估 | 12.2.0 |
| PYSEC-2026-2249 / CVE-2026-25990 | 版本范围已命中，细节与可达性待评估 | 12.1.1 |

来源为 OSV 官方 API 的 `v1/vulns/<上述ID>` 记录，其 references 指向 Pillow 上游安全公告和 PyPA/GitHub advisory 数据。下一步须按实际图片入口与完整依赖图去重、确认可达性、评估修复版本及回归范围；不自动升级宿主环境，也不借升级改动受保护的录播八模块。

## 二进制、模型与发布调用链

| 接口/调用链 | 已有底层防护 | 实际验证与剩余缺口 |
| --- | --- | --- |
| `build.py:466 _download_file` → `:484 prepare_full_vendor` | HTTPS 默认验证、连接/读取超时、分块写 `.part` 后替换 | 静态：非空旧文件直接复用；下载未核对预期 SHA-256/固定修订及最大字节数。FULL 的 FFmpeg 来自 PATH，转写程序来自本机，内核来自 LocalAppData；缺来源/版本/签名/哈希清单。未执行准备或复制真实组件。 |
| `build.py:558 stage_full_bundle` | 阻止可选 LLM/GGUF 混入，检查若干必要文件存在 | 静态：存在性不证明可信完整；headless shell 完整性未纳入强制 missing 清单。未构建验证。 |
| 全局设置 `settings.py:2392 _install_ffmpeg` → `:48 _extract_ffmpeg_binaries` | 固定 HTTPS 来源，只取固定 ffmpeg/ffprobe 目标文件名 | 静态：浮动 release URL，无预期哈希/签名；顺序覆盖两个 exe，解压失败可能只更新一项；无解压资源限额。影响录播核心共享工具，修改需具体范围授权。 |
| `asr_engine.py:815 download_program` / `:826 download_model` | HTTPS、分块、取消、临时写入、模型列表 | 静态：使用 master 修订，列表与下载内容未按预期哈希验证；模型相对路径来自远端列表，缺根目录拒绝证据。此文件属于音频提取保护调用链，本轮未修改或调用。 |
| `image_embedding.py:351 download_default_model` → `:407 _download_one` | 分块/超时/取消、拒绝 HTML、最小体积、ONNX 加载验证、原子替换 | 静态：main 修订及镜像回退，无固定模型哈希；可加载不证明来源可信。未下载/加载模型。 |
| `browser.py:144 download_headless_shell` → Playwright driver CLI | 参数数组、1200秒超时、返回码及文件存在检测 | 静态：下载/校验委托驱动，当前镜像优先；本轮未核对驱动内部校验与浏览器版本来源，不可写成哈希已验证。 |
| `proxy/install.py:283 download_core` / `:267 install_from_zip` → `:230 _extract` | 固定版本 v1.19.34、挑选 exe、声明最大 exe 体积、最小体积、临时文件替换 | 静态：镜像/自定义源 + 大小判断不等于可信哈希；无固定 SHA-256/签名；`_fetch` 未实时限制最大响应体。只读审计，未下载、导入或启动代理。 |
| `livestream_summary/optional_runtime.py:432 _download` → 安装 CPU/Vulkan/GGUF | 固定版本/修订、预期大小/SHA-256、URL白名单与重定向校验、实时字节上限、取消/失败删除临时文件、ZIP限额及链接拒绝 | 静态确认已有较完整防护，不能写成所有下载器均无校验。本轮未实际下载/安装或执行推理，仍属已有但本轮未验收。 |
| `build.py:439 write_sha256sums` → `updater.py:187 fetch_expected_sha` → `:205 download` | 发布清单、安装器大小及 SHA-256、`.part` 后替换、缺清单拒绝、取消/失败清理 | 隔离 public `download` API 7 项通过，见下文；只验证假网络及假安装器。清单与安装器来自同一 Release，不是独立签名；未验证真实发布、安装及等待退出行为。 |

`THIRD_PARTY_NOTICES.md` 已列 Python 包、7-Zip、mihomo、llama.cpp 等来源和许可，属于现有声明；本轮未把本机二进制与声明逐个校验，未断言许可证审查已完整。

## 隐私扫描实际覆盖

`build.py:395 privacy_scan` 读取目标目录的文件名/目录名，并调用 `optional_llm_bundle_hits`。命中即 `sys.exit`，`main()` 在安装器生成前执行此扫描。它没有读取文件内容、检查内嵌归档或可靠识别所有凭据快照。

在独立 `_smoking/security_20261130_supply/` 从当前源码 AST 仅提取扫描常量及函数，设置独立 ROOT，只创建虚构文件。未导入或运行构建主入口，未扫描真实 dist。源码 SHA-256 为 `997713280d3896108282cfd8adf664d8d8dc430f9046b00850283ebdbd19e282`。12 项观察断言全部通过；“通过”表示准确复现现有覆盖，包括漏检。

| 夹具 | 实际行为 | 判定 |
| --- | --- | --- |
| 普通假程序 | 放行 | 正常路径 |
| `cookies.json` | 拒绝 | 既有防护有效 |
| `config/settings.txt` | 拒绝 | 既有防护有效 |
| `accounts.json` | 拒绝 | 既有防护有效 |
| `app_20261130_000000.log` | 拒绝 | 既有防护有效 |
| `models/demo.gguf` | 拒绝 | 既有防护有效 |
| `bin/llama-server.exe` | 拒绝 | 既有防护有效 |
| `models/demo/config.json` 模型参数 | 放行 | 明确例外 |
| 中性文件名中含虚构秘密标记 | 放行 | 内容扫描缺口已证明 |
| `COOKIES.JSON` | 放行 | Windows 大小写别名漏检已证明 |
| `CONFIG/settings.txt` | 放行 | 目录大小写漏检已证明 |
| `profile/storage_state.json` | 放行 | 登录快照/profile 覆盖缺口已证明 |

因此需要补充大小写规范化、凭据/profile 名称与内容检查，并控制误报例外；规则须处理源文件、归档/二进制边界及可扫描范围，失败时阻断发布。本轮没有把“新增扫描记录”写成“扫描底层已补齐”。

## 隔离回归与清理

- `python -B _smoking/security_20261130_supply/privacy_audit.py`：上述 12 项观察断言通过。
- `python -B _smoking/security_20261130_supply/updater_audit.py`：选定 updater 源码副本、fake requests、独立临时文件；正常下载、SHA不符、大小不符、缺校验文件、清单缺记录、预先取消、传输失败共 7 项通过。六种失败均保留已有假安装器并清理 `.part`，没有网络或安装副作用。
- `python -B _smoking/security_20261130_supply/dependency_snapshot.py`：26 个公开直接包版本的 OSV 查询成功；不是依赖修复验证。
- 测试创建的临时夹具由 `TemporaryDirectory` 回收，没有后台进程或监听端口；可复用 harness 按规则留在本任务 `_smoking/`，不入库。没有清理共享 tests 或其他任务文件。

## 仍需推进

1. 为受支持生产/打包环境解析并锁定完整依赖及发行文件哈希；隔离安装与兼容回归后再采用，不直接把宿主 metadata 当生产锁。
2. 对 Pillow 候选公告去重并按实际图片入口评估、修复、回归；传递依赖及原生组件追加版本/漏洞核对。
3. 为 FFmpeg、ASR、CLIP、代理内核及 FULL 收集资源建立可信版本/修订、来源、预期哈希/签名和失败拒绝；核心音频/视频相关项先取得具体范围授权。
4. 修复已证明的 privacy_scan 漏检，补充内容扫描并验证误报例外与发布阻断；实际发布前再跑完整干净产物扫描。
5. 真正构建、安装、升级和平台/硬件验证尚未执行，本次不以源码审计或假安装器测试代替这些验收。
