# 项目级强制入口（所有 Agent 必读）

操作前完整阅读本文件、[总约定](src/skills/convention-skill/SKILL.md)、[真实 Cookie 绝对保护](src/skills/cookie-data-protection/SKILL.md)；任何更新前再读 [核心八模块保护](src/skills/recording-toolbox-core/SKILL.md)。然后按任务加载下表主入口及其相关 references，已读且未变化的不重复读取。

本文件只维护入口与不可忽略边界；19 条约定的现行正文及领域细则路由在 convention-skill，不再复制整套流程。用户明确要求规则修订时可在指定范围合并、更新，不能把技能整理视为应用改动或线上写入授权。

## 主技能入口

| 主入口 | 触发与内容 |
| --- | --- |
| [convention-skill](src/skills/convention-skill/SKILL.md) | 所有操作；Git / 报告 / 入口约定；并行时读 coordination |
| [cookie-data-protection](src/skills/cookie-data-protection/SKILL.md) | 所有操作前必读；真实 Cookie 无例外保护 |
| [cookie-manager](src/skills/cookie-manager/SKILL.md) | 应用账户、认证接口、登录能力与隔离验证 |
| [testing-quality-gates](src/skills/testing-quality-gates/SKILL.md) | 任何更新前核对实例保护；代码改动 / 测试 / 清理按分支阅读 |
| [layering-contract](src/skills/layering-contract/SKILL.md) | 新增 / 重构 / 跨层；数据、平台、桌面→WebUI 同步按分支阅读 |
| [security-baseline](src/skills/security-baseline/SKILL.md) | 安全相关接口逐个落实底层防护与验收；密钥、日志、文件、ZIP、subprocess、网络、依赖、打包 |
| [ui-visual-spec](src/skills/ui-visual-spec/SKILL.md) | UI 视觉、交互 / 文案、程序导出图、录屏帖子与媒体提取按分支阅读；下拉 / 复选等须原生内置，不叠透明层或外嵌仿制组件，详见原生控件分支 |
| [fengming-livestream-summary](src/skills/fengming-livestream-summary/SKILL.md) | 封茗囧菌转录 / 文件总结；全文纠错、只提重点、同主题合并，严格纯文本模板且无附加内容 |
| [summarize-update](src/skills/summarize-update/SKILL.md) | 明确推送 / 发布，或构建、内置清单、依赖解析与缺依赖排查；双版本按分支阅读 |
| [software-feature-guide](src/skills/software-feature-guide/SKILL.md) | 页面功能、入口、路径与限制，按页面读 references |
| [tcdoc-sync-scope](src/skills/tcdoc-sync-scope/SKILL.md) | 腾讯文档同步 / 写回 / 表格修改 / 导出覆盖前必读 |
| [recording-toolbox-core](src/skills/recording-toolbox-core/SKILL.md) | 更新前核对八模块直接 / 间接影响与具体授权 |
| [quick-commands](src/skills/quick-commands/SKILL.md) | /短语、要点或技能路由查询，仅读原文生成摘要 |

项目只保留上述 13 个主技能入口。专项细则集中在所属主目录的 references/，快捷指令直接指向现行正文，不保留旧名转交目录。技能发现按实际目录枚举；单目录导出只携带该目录，跨技能依赖仍须按链接同时提供。

## 开工与收尾

仓库更新前完整读 [Git / Markdown / 日报细则](src/skills/convention-skill/references/git-workflow.md)：status、核对基线与必要非提交恢复点、核对 origin、按直连→代理→其它逐档成功 fetch、祖先关系及左右独有提交比较。完成前置状态、恢复点与分支映射核对后，优先在仓库根目录运行 `python tools/commit_code.py --check` 一次获取检查事实；用法与失败回退集中在该细则。远端领先只快进，本地领先保留，推送前按总约定将本地未推送提交合并为一次更新，分叉展示差异后询问，不强推。非 main / worktree 先确认基线与目标映射。

并行工作读 [协作细则](src/skills/convention-skill/references/coordination.md)：默认直接在当前 main 修改，不因多聊天创建支线；一个文件一个 writer，共享文件串行更新。目标文件与其他改动完全无关时，按路径修改自己的文件并保留他人 WIP；同文件或无法安全保留时才用独立 worktree。**2026-12-13 起默认整项项目任务完整收尾后集中 commit 一次，尽量减少每日次数**：先完成约定改动、适用验证、必要说明和北京时间唯一日报，再按明确路径提交并报告哈希。不为改前备份、阶段检查点、每轮编辑、跨日或单独日报频繁提交；只有用户当次明确“先提交 / 保存当前版本”等要求才可例外，且标注未完成项。不重写已推送的云端历史；**2026-12-21 起推送到云端前，本地未推送的多个提交必须先合并（squash）为一次更新提交再 push**（只合并未推送提交，合并前留本地恢复点，普通快进推送，禁止强制推送；细则见 Git 细则约定 2），不自定每日硬上限。GitHub 多档不可达且用户明确本地最新时，记录远端未验证；不自动推送。

项目技能只允许 Markdown（SKILL.md + 可选 .md 子文档）；用户对当次脚本 / 结构化配置的明确要求才构成例外，不沉淀为默认。普通文档校验不启动应用，不清理其它代码任务的测试或缓存。

## 必须守住的范围

- **真实 Cookie**：保存值、归属 / 时间、加密表示、真实存储、快照 / 旧副本均禁止 Agent 修改、删除、迁移、刷新或复制到测试环境，无测试 / 修复 / 确认后覆盖例外。整文件仅改总开关也禁止；意外变化停止，不自行回写或回滚。
- **用户运行中实例**：默认不得关闭、结束或重启，不覆盖运行中的 exe / 目录。本次具体授权且已提示录制 / 采集中断风险才可按实例保护执行。Agent 自建且确认完全隔离的进程可正常收尾，不误杀共享进程。
- **逐接口安全底层**：本次每个新增、修改或重新接入的安全相关接口及受影响调用链，必须按 [security-baseline](src/skills/security-baseline/SKILL.md#逐接口安全底层强制) 落实底层防护、失败拒绝与隔离验证；不能只加界面限制或写文档就算安全完成。缺口如实阻塞，安全要求不扩大受限底层、真实数据或外部操作授权。
- **测试与真实数据**：默认程序副本 + 独立 config/download/logs/端口 + 虚构数据，本项目无 --work-dir。真实目录默认只读，接入指定非凭据数据或真实实例须本次列范围、快照与 SHA-256、整文件还原方案并获同意；失败或还原不完整停止写入报告。真实 Cookie 永无例外。烟测、harness、临时数据与过程图只放 _smoking/；最终证据才放 Progress/ui/<日期>/。测试后先按质量门禁验证再清理本任务拥有的测试，tests 不入库，不清他人活动文件。
- **核心八模块**：自动整理、视频操作、命名投稿、音频提取、字幕转换、继续操作、日历浏览、文件迁移，含入口 / 路由 / 页面 / 引擎与共享代码的间接影响，须有本次具体模块及范围授权。全局优化、重构、清理、登录统一不构成授权；规则维护只改文档。
- **腾讯文档**（2026-12-06 用户明确授权，2026-12-20 增补，现行）：目标文档仍限定《封茗囧菌数据汇总库》`doc_key=DRnd3bkhkQUR1aEJr`，**表级不再写死两张表，由界面当前选中的表决定**；底层 `import_local.validate_target` / `protection_rules.validate_payload` 校验「文档 + 合法 tab_id」，配合字段预检、逐条读回与写入锁。已明确授权录入（单行 + 批量新增 / 补字段）的表：官方动态 `ss_h2uh2s`、直播记录 `ss_1xgstm`、完整歌曲 `ss_ktwk0t`、线下活动 `ss_e1kkm2`、周边图鉴 `ss_ekd4cz`；其它文档一律禁写，未在界面选中 / 未通过校验的目标拒绝。歌单制作的软件用户触发专用例外仍保留：仅向线下活动 `ss_e1kkm2` 中所选已有行的 活动歌单_网易云 / 活动歌单_酷狗 / 活动歌单_QQ 三列回填成功平台公开 URL，已有不同链接保留，失败 / 未知停止且不自动重试，由 `LocalImportClient.update_playlist_link` 专用校验。2026-12-20 增补「管理后台」两格自动写回专用例外：主文档指标采集成功后，仅将本次最新采集的浏览量写入该文档「管理后台」工作表 `33mt1g` 的 `AZ171`、成员数写入 `AZ173`，只改这两个单元格的数值与标准文字样式（宋体 10 号、黑色、左对齐文本数值、非粗体 / 斜体 / 下划线 / 删除线；背景色与其它单元格、公式、格式或结构不变）；由 `src/toolbox/tcdoc/dashboard_metrics.py` 固定文档 / 工作表 / 单元格 / 数值与样式校验并写前读旧值、写后读回，已是目标值不写，失败 / 未知只记录不自动重试；其它目标仍禁写。同日再增补「管理后台」近期日程同步例外：主文档指标采集成功或线下活动表 `ss_e1kkm2` 表格同步成功后，从本地「线下活动」快照取活动日期 ≥ 当天、按日期升序前 9 场，按行从左到右填入 `33mt1g` 的 9 个槽位名称格 `Z5/AC5/AF5`、`Z7/AC7/AF7`、`Z9/AC9/AF9`（合并格左上角，写文本）与日期格 `AB5/AE5/AH5`、`AB7/AE7/AH7`、`AB9/AE9/AH9`（写日期值），不改「还剩 N 天」倒计时格、格式、背景或其它单元格；未占用槽位原本「目前无活动」占位不动，曾写入活动的空槽恢复名称并写当天日期值；由 `dashboard_metrics.py` 固定校验并读回，快照缺失 / 失败 / 未知只记录且不重试。2027-01-02 再增补官方动态封面的单条覆盖选择：软件用户在资产页「腾讯文档比对」中可对单条已有行选择「追加缺少图片」或「覆盖为本地全部图片」；覆盖仅限官方动态 `ss_h2uh2s` 的「封面图」字段单行整列替换（其它字段与表不开放），必须用户显式选择并二次确认（默认取消），写前实时核对 recordID / 标题 / 日期与云端旧图未变，写后读回图片数量、标题顺序、唯一非空 id 且确认旧图 id 已移除，底层由 `LocalImportClient.replace_image_field` 固定校验文档 / 表 / 列 / recordID / 非空唯一 imageID 清单；追加方式保持原规则，不因本次增补放宽其它入口。**本条约束的是 Agent 代用户执行的操作**：软件用户在界面选中表并确认上传属软件功能，按上述范围放行；Agent 仍不得代用户在线写入，不得借「仅新增 / 仅追加 / 手工粘贴 / 导出覆盖」绕过门禁。动作、记录与门禁仍按 [范围约束](src/skills/tcdoc-sync-scope/SKILL.md) 核对；越界后停止报告，不自动再次写入或回滚。
- **统一管理入口**：应用账户统一总管理器，业务页无凭据控件 / Cookie 字样 / 登录引导；计划只在任务页经 task_center，依赖安装只在全局设置。配置 / 资产备份恢复只在全局设置，网盘增量上传仍在网络库。宿主开发工具可只读使用既有原生认证，不复制或迁移应用凭据。
- **UI 与跨端**：下拉、复选、单选等标准控件使用框架原生内置组件和交互，不叠透明点击层、不用外嵌仿制或自绘替身，按 [原生控件规则](src/skills/ui-visual-spec/references/native-controls.md) 验证绘制与命中同源、一次操作只切换一次；规则不授权全局替换或核心模块改造。主题使用 theme.py 唯一色板；视觉 / 交互 / 表格 / 图片各按主入口对应 reference，新增功能说明同步 guide。**能不滚动就不滚动**：空间足够时直接展示完整表单，先调整布局与空间分配，确实超出后才按 [按需滚动规则](src/skills/ui-visual-spec/references/screen-visual.md#55-超出可视范围时怎么摆) 使用必要滚动，不隐藏或裁切内容伪装；仅约束本次及今后获准的界面改动。页面不恢复帮助按钮 / 浮层或顶部标题说明。WebUI 任务仅限 L2 表现与薄适配，只能调用既有 L3 接口，不直连 L4/L5；禁止借 WebUI 新增、修改、迁移或重构 L3–L5（含既有 Web 专用 L3）。缺接口须报告缺口，底层变更须单独列明并获本次具体授权；同步要求不扩大权限，按 layering 的 Web 同步 reference 判定 L2 接入、后端阻塞或桌面专属，三层验收如实报告；技能整并不授权改核心模块。
- **总结与发布**：实际“总结文章”须可读取文件，纠错 / 分类 / 模板完整读取，数据库按索引取用；维护关键词不触发总结。普通总结不 push / 打包 / 改版本 / tag / Release。明确推送仅同步指定代码，明确完整发布才按发布流程，不扩张动作。

## 快捷指令

完整映射只维护在 [quick-commands](src/skills/quick-commands/SKILL.md)。保留 /约定、/网络、/管理入口、/Cookie保护、/登录、/核心模块、/分层、/平台适配、/安全、/运行中、/数据、/出图、/视觉、/交互、/腾讯文档、/总结文章、/直播总结、/更新发布、/双版本、/并行、/测试、/测试清理、/隔离测试、/功能说明、/WebUI同步、/shaman、/快捷指令。摘要不代替实际任务必读规范，也不触发任何外部操作。
