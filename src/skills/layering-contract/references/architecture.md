# 分层详细规则（Layering Contract）

本文件是 [架构总入口](../SKILL.md) 的分层规范正文；新增、移动、重构模块或跨层调用时完整阅读。数据、平台与桌面到 WebUI 的专项规则按总入口触发表补读。

先阅读 [convention-skill](../../convention-skill/SKILL.md)（拉取、备份、提交、报告及约定 7/9/10）。涉及 Cookie/登录、录播八模块、腾讯文档写入或 UI 视觉时，再分别阅读 [cookie-data-protection](../../cookie-data-protection/SKILL.md)、[cookie-manager](../../cookie-manager/SKILL.md)、[recording-toolbox-core](../../recording-toolbox-core/SKILL.md)、[tcdoc-sync-scope](../../tcdoc-sync-scope/SKILL.md)、[ui-visual-spec](../../ui-visual-spec/SKILL.md)。

本 skill 只约束分层与依赖方向；与其他 skill 冲突时，真实 Cookie 保护、录播核心保护与腾讯文档写入范围优先。

## 定位与适用

**适用场景**：新增、移动或重构模块；新增页面、服务、平台适配器或数据存储；跨层调用；修复“页面太重 / 引擎依赖 UI / 数据双写”等问题。

**不适用场景**：纯文案、纯视觉调整（按 `ui-visual-spec`）、纯业务参数修正。但不得借本 skill 绕过核心八模块保护、Cookie 禁令或腾讯文档白名单。

本 skill 是纯 Markdown 约束，不安装运行时拦截器；由 Agent 阅读后逐项人工核对。目录映射只是当前代码的快照，判断归属以职责为准，不以文件夹名为准。

## 五层 + 横切层

| 层 | 名称 | 职责 | 典型位置 |
| --- | --- | --- | --- |
| **L1** | 入口 / 任务编排层 | 启动与关闭、命令行参数分发、无窗口任务入口、配置/日志/进程生命周期初始化、把任务交给 L2 或 L3 | `main.py`；`toolbox/tcdoc/job.py` 的无窗口入口、`toolbox/account_tracker_job.py`、`toolbox/quark/job.py`、`toolbox/webwiki/analytics_job.py` |
| **L2** | UI 表现层 | 主窗口、导航、页面、对话框、浮层、主题应用、输入校验、结果渲染、调用 L3；只持有界面状态 | `src/gui_qt/main_window.py`、`src/gui_qt/pages/`、`src/gui_qt/theme.py`、`src/gui_qt/navigation.py`、`src/gui_qt/toast.py` |
| **L3** | 应用服务 / 用例层 | 采集、同步、备份、追踪、导出、资产、统计、报告等用例编排；事务边界、去重、重试、限流、进度事件、账号解析、失败回退策略 | `toolbox/tcdoc/job.py`、`toolbox/quark/backup.py`、`toolbox/account_tracker_job.py`、`tracker/accounts.py` 的服务部分、`music/downloader.py`、`exporters/`、`toolbox/livestream_summary/pipeline.py` |
| **L4** | 平台适配 / 领域引擎层 | 平台协议、签名、解析、格式转换、媒体/ASR/ffmpeg 引擎、网盘 API、平台采集器；返回领域对象或 DTO | `platforms/`、`bili/`、`netease/`、`music/scrapers/`、`tracker/collectors/`、`toolbox/*_engine.py`、`toolbox/tcdoc/http_api.py`、`toolbox/quark/api.py`、`baidu/`、`yun139/` |
| **L5** | 基础设施 / 数据层 | 配置、日志、SQLite 存储与索引、文件 IO、浏览器、进程树、Windows 计划任务适配、加密原语、通用工具 | `toolbox/config_manager.py`、`app_logger.py`、`toolbox/durable_io.py`、`toolbox/increment_db.py`、`toolbox/asset_index.py`、`toolbox/browser.py`、`toolbox/*_task.py`、`toolbox/process_tree.py` |
| **X** | 横切层 | 主题、账户/Cookie 管理、定时任务中心、线程桥、日志、toast 等跨层能力 | `src/gui_qt/theme.py`、`src/auth.py`、`toolbox/task_center.py`、`src/gui_qt/common.py` 的 `run_bg/post_to_main`、`src/gui_qt/toast.py` |

## 每层必须与禁止

### L1 入口 / 任务编排层

- 必须：解析参数、初始化配置与日志、选择 GUI 或无窗口路径、处理进程退出兜底。
- 禁止：写采集/解析/同步规则；直接访问平台接口或业务数据库；把业务分支塞进入口函数。

### L2 UI 表现层

- 必须：构建控件、绑定交互、校验用户输入、调用 L3、渲染 DTO/事件、维护界面状态。
- 禁止：直接写 SQL；直接调用平台 HTTP；直接读写凭据文件；直接安装计划任务；在页面内实现线程池、限流、去重、重试、格式匹配等业务编排；直接批量改文件。
- 图片预览等展示型网络 I/O 也应由 L3 统一下载/缓存接口提供，L5 实现由该接口封装，不在页面重复造请求或直连设施。

### L3 应用服务 / 用例层

- 必须：以可脱离 Qt 的函数/类提供用例；接收 DTO/参数，返回结果、进度事件或错误；拥有事务、去重、重试、限流、并发上限与失败回退策略。
- 禁止：`import PySide6`、`import gui_qt`；依赖控件、页面、主题或 `QTimer`；承担渲染与用户提示。

### L4 平台适配 / 领域引擎层

- 必须：封装协议、签名、解析、分页、格式转换、媒体处理；错误以明确异常/结果返回。
- 禁止：依赖 UI、页面状态或 L3 用例；直接写页面数据、凭据或界面配置；把“该不该重试/该用哪个账号”等业务决策藏在适配器里。

### L5 基础设施 / 数据层

- 必须：提供通用、可复用的能力；每个存储声明唯一写入方；路径、连接、锁与事务实现集中。
- 禁止：业务决策、页面专属文案/路径、跨层反向依赖；同一数据仓库出现多个 writer。

### X 横切层

- `theme`：只负责视觉；页面不得自带第二套色板（见 `ui-visual-spec`）。
- `auth` / Cookie 管理：凭据只走统一管理层；L2 只经 L3 管理接口使用认证能力，不直接读取凭据文件，不显示凭据字样（见约定 5/7/9 与 `cookie-manager`）。
- `task_center`：作为 L3 管理接口提供 Windows 计划任务的唯一注册与分发；功能页不得内嵌定时设置（见约定 10）。
- `run_bg/post_to_main`：只做线程桥；不得承载业务状态或数据持久化。
- `toast` / 日志：只做反馈与记录；不得作为业务状态存储。

## 依赖方向铁律

1. 跨层只允许向下调用：**L1 → L2/L3，L2 → L3，L3 → L4/L5，L4 → L5**；L3 内可无环复用 Qt-free 共享服务，不依赖页面级状态。
2. L2 不得为了业务直接 import L4/L5；网络、数据库或文件处理须经 L3 用例接口。需新增接口时先核对本次后端授权；WebUI 任务只能使用既有接口，缺口按下文强制边界处理。
3. L3、L4、L5 不得 import `PySide6`、`gui_qt`。现有反向依赖须登记为已知偏差，仅在本次获准的后端范围内消除；WebUI 任务只报告，未经单独具体授权不得修复，不得作为新代码范例。
4. L4 不得 import L3；L5 不得 import L2/L3/L4；禁止任何循环依赖。
5. 横切层可被适用层使用，但不得反向依赖调用方，也不得变成业务状态仓库。L2 可直接使用主题、导航、toast 和线程桥等纯表现能力；认证、任务管理及其他业务能力仍经 L3 管理接口，不以横切层名义绕过用例。
6. 跨层数据只能通过明确的 DTO、事件或返回值传递，不得共享可变页面对象。

```
L1 入口/任务编排
 ├─ L2 UI 表现 ──→ L3 应用服务 ──→ L4 平台适配 ──→ L5 基础设施/数据
 └─ L1 无窗口任务 ─→ L3 应用服务 ──→ L4 平台适配 ──→ L5 基础设施/数据
                                    X 横切层：theme / auth / task_center / run_bg / toast
```

## 数据与状态规则

1. **一个存储一个规范写入方**：在模块 docstring 声明 owner、schema 版本和派生关系；禁止两个模块同时写同一张表/同一个文件。
2. **去重规则集中**：存储去重与展示去重必须分开命名（如 `storage_dedup` / `display_dedup`），写清作用域；禁止在多处复制去重键逻辑。
3. **禁止双写**：历史遗留的 `collected.db` / `increment.db` 等双轨存储，先声明 primary 与 derived，再逐步收敛；新功能不得再新增双写。
4. **账号模型统一**：新增账号字段先改规范模型与适配器，不在页面里做双向同步、合并或补字段。
5. **常量集中**：平台名称、日期文件夹正则、导出子目录等放到 L4/L5 的单一来源；页面不得复制一份。
6. **凭据零扩散**：真实 Cookie/Token 不进入源码、日志、报告、导出、测试或 Git；页面只使用管理层接口。
7. **计划任务单一入口**：任务注册、计划读写、安装/卸载只走 `task_center` 与「任务」页；功能页只保留说明文案。
8. **中心页只做聚合**：跨页「中心」（如「账号名单」）属于 L2 入口，只调用既有 L3 用例；L5 存储与设施由 L3 封装。中心页不得另写备份、迁移、去重或定时逻辑，也不得持有第二份数据；纯表现横切能力仍按上述例外使用。

## 新增代码放置规则

- 新增页面/对话框 → L2；新增用例/流程 → L3；新增平台协议/格式处理 → L4；新增通用能力/存储 → L5；新增启动方式/无窗口入口 → L1。
- 新增 SQLite 表或写入 → L5 存储 + L3 用例；禁止在 L2 写 SQL。
- 新增网络请求 → L4 适配器 + L3 编排；禁止在 L2 直接 `requests/httpx` 做业务。
- 新增导出/资产/报告 → L3 服务；禁止在 L2 实现列映射、分组、去重、文件命名。
- 新增定时任务 → L1 无窗口入口 + L3 `task_center` 注册 + L2「任务」页；禁止功能页加定时控件或弹窗（约定 10）。
- 新增登录/凭据 → 统一认证管理层与平台适配；禁止页面自建登录窗口、凭据输入或第二套存储（约定 9）。
- 新增跨页中心/管理器 → 先按 `convention-skill` 约定 12 判定层级并登记；L2 只聚合，不承载第二套数据或业务逻辑。
- 触及录播八模块 → 先读 `recording-toolbox-core`；本 skill 不构成授权。
- 触及腾讯文档写入 → 先读 `tcdoc-sync-scope` 并核对白名单。

## 评审检查清单

- [ ] 新增/修改的 import 方向符合 L1→L2→L3→L4→L5；没有反向依赖或循环。
- [ ] `rg "PySide6|gui_qt" src/toolbox src/platforms src/tracker src/music src/netease src/bili src/exporters src/auth.py` 只出现已登记的偏差。
- [ ] `rg "requests|httpx|sqlite3|subprocess" src/gui_qt/pages` 没有业务用途；图片预览等展示 I/O 已走统一接口。
- [ ] 页面没有新增数据库写入、平台请求、凭据读写、计划任务安装或线程池编排。
- [ ] 每个存储只有一个写入方；去重键/平台常量/日期规则没有新增副本。
- [ ] 新增凭据只走统一管理层；页面文案不含凭据字样（约定 9）。
- [ ] 新增计划任务只走 `task_center` 与「任务」页（约定 10）。
- [ ] 录播八模块、Cookie、腾讯文档白名单的授权与边界已核对。
- [ ] WebUI 改动仅限 L2；未借接入或同步改动 L3–L5，后端缺口及单独具体授权已分别记录。
- [ ] L3 纯逻辑有测试；L2 有 UI 冒烟；未使用真实 Cookie 做验证。
- [ ] 已更新唯一当日报告并本地提交。
- [ ] skill 保持 Markdown-only，未附带脚本或机器可读配置。

## 已知偏差与迁移

以下是审计中反复出现的模式，不代表已经自动修复；涉及对应模块时逐项确认现状，不要批量返工：

- **L2 承载 L3（剩余）**：`asset` 的目录扫描/平台下载/记录导出/资产索引；采集任务采集、首页统计、回放包、账号 diff、标签匹配已完成服务下沉。
- **已修复（2026-11-17 P4）**：`exporters/wechat_writer.py` 的 PDF 已上移 GUI；`toolbox/live_video.py` 改注入调度；`toolbox/webwiki/server.py` 改用 `toolbox.process_tree`。
- **L5 数据多轨**：`collected.db` 与 `increment.db`、`asset_index.db` 与 `_assets_index.json`、网媒/音乐/信息获取三套账号存储。
- 这些偏差不因本 skill 新增而自动回滚；只在新代码或触及该链路时按授权范围收敛，保留既有行为并补测试。

**建议迁移顺序**：先抽 L3（采集 → 统计 → 资产 → 导出 → 回放包 → 追踪对比 → 标签匹配），再统一 L5 存储与去重，再修反向依赖，最后按页面处理凭据/定时/主题/命名。禁止一次性大重构；此建议不构成 WebUI 任务修改 L3–L5 的授权。

## WebUI 中间层隔离（强制）

WebUI 以独立进程运行，对主程序只是 **L2 显示与交互入口**。以下同时约束代码职责和 Agent 的修改权限；独立进程、文件目录或服务名称均不能放宽边界：

1. **WebUI 任务仅可改 L2**：限于界面展示、交互绑定、基础输入校验、按既有契约传参、DTO/HTTP 薄适配、界面状态与结果/进度渲染。前端、路由及服务适配中均不得实现业务规则、扫描/导出算法、去重、重试、调度或持久化逻辑。按实际职责判层，不因代码位于 `webui/` 或名为 service/adapter 就认定为 L2。
2. **只调用既有 L3 接口**：可静态只读核对 L3–L5 的接口与实现；业务操作必须经既有、已批准的 L3 用例，不直接 import 或调用 L4 引擎与 L5 设施，不绕过 L3 操作业务网络、数据库或文件。调用接口不等于修改底层代码；通过既有接口执行本次获准的读写，不等于把 WebUI 降为只读页面。
3. **L3–L5 禁止随 WebUI 改动**：不得新增、修改、删除、迁移或重构这些层的代码、接口签名、业务默认值、字段表、规则、引擎及存储；既有 Web 专用 L3（如 `toolbox/webui_tools.py`、`asset_query.py`、`live_record_status.py`、`webui_modules.py`）同样受保护。不得以接入、同步、补齐功能、兼容、抽取共享逻辑或顺手修复为由越界，也不得把逻辑搬进 L2 或新建包装层规避。
4. **缺接口先报告**：列明既有接口缺少的参数、结果或能力及受阻功能，完成可独立进行的 L2 部分；不擅自补后端、不复制第二套业务逻辑、不伪造执行成功。后端改动必须作为单独列明的变更，取得用户对本次具体层、模块、文件、行为与影响的明确授权后，才可在该范围实施；已有具体授权不重复询问。桌面→WebUI 同步、四处接线或完整功能验收要求均不能替代该授权。
5. **既有中间层保持隔离**：已有独立 L3 Web 用例与桌面页面分文件、不共享可变页面状态，内部按原调用链复用 Qt-free 共享 L3 服务和 L4/L5；这是既有依赖说明，不授予 WebUI 任务修改它们的权限。L3–L5 禁止 `import PySide6`、`import gui_qt`，不依赖桌面窗口、控件、`QTimer` 或桌面页面单例。不得为 WebUI 改动桌面页面行为或将其逻辑搬到 L3；需此类抽取时同样走单独具体授权。
6. **故障隔离**：WebUI 子进程崩溃、被停止或令牌失效，不得影响桌面实例与正在进行的桌面任务；WebUI 启动的子进程（隧道、扫描线程等）由 WebUI 侧自行回收。此职责不授权 WebUI 任务改动 L1 或底层生命周期设施。
7. **数据边界**：Web 中间层只执行只读或用户明确授权的写入；返回 DTO 不含绝对路径；与桌面共享的存储仍保持唯一写入方。调用授权不扩大真实数据、凭据、核心八模块或腾讯文档的保护范围。
8. **验证隔离**：WebUI 的测试与验证默认使用隔离副本（独立 `config/`、`download/`、`logs/`、独立端口），不接入用户实例；真实 `config/` 与 `download/` 默认只读。确需接入指定非凭据数据时仅按 [隔离测试正文](../../testing-quality-gates/references/isolated-testing.md) 的本次申请、快照与整文件还原执行；真实 Cookie 永不例外。禁止在主工作区运行可能隐式创建或改写配置的验证脚本。

任何 WebUI 相关的新文档、skill、页面或用例，都必须遵守本节；规则维护不自动回滚历史或其他任务的改动，也不代表安装了运行时拦截。真实 Cookie 保护、录播核心保护及腾讯文档写入限制仍适用。桌面端功能同步须先检查既有 L3 接口，后端缺口如实报告；流程与验收口径见 [webui-sync](webui-sync.md)。

## 与其他 skill 的关系

- `convention-skill`：负责拉取、备份、提交、报告与总约定；本 skill 只补充分层。
- [桌面到 WebUI 同步](webui-sync.md)：负责既有接口的 L2 接入、后端缺口与验收；本文件定义分层职责及 WebUI 修改权限，触发时两者同时适用。
- `cookie-data-protection` / `cookie-manager`：负责真实凭据保护与统一登录；本 skill 不授权任何凭据写入。
- `recording-toolbox-core`：负责八个核心模块保护；本 skill 不授权核心重构。
- `tcdoc-sync-scope`：负责腾讯文档写入白名单；本 skill 不放宽写入范围。
- `ui-visual-spec`：负责视觉与主题；本 skill 只管层间职责。
- 约定 10（任务页）：负责定时任务入口；本 skill 要求定时设置只出现在 L2「任务」页与 L3 `task_center`。
