---
name: software-feature-guide
description: "软件页面功能与使用说明。用于功能介绍、页面说明、使用教程、某页怎么用、软件功能索引；按页面读取 references，不默认加载全量页面正文。"
---

# 软件功能说明（按页面读取）

## 定位

-   软件内的「功能介绍」「使用说明」「使用教程」按钮与浮层已全部移除；页面不再提供介绍入口。
-   本 skill 是功能说明的唯一维护处。新增、改名、调整入口/保存路径/限制时同步更新本文，不重新添加页面内帮助控件。
-   本文只说明用户可见功能，不改变数据结构、同步范围、统一账号管理及录播八模块的既有授权边界。
-   桌面端功能变化后同步到 WebUI 的接入流程、桌面专属判定与验收口径见 [桌面到 WebUI 同步](../layering-contract/references/webui-sync.md)；页面功能说明仍只在本 skill 维护。

本入口负责定位与导航，详细业务说明按页保存在 `references/`。这些说明面向用户解释既有能力，不是 Agent 登录、停止实例、写入真实数据或修改受保护模块的授权。当前统一登录入口显示名是「账号与登录」；约定所称「Cookie 管理」指同一个管理器，未因本轮整理改名。

## 读取路由

1. 先用下面索引定位具体页面，只完整读取相应的 Markdown；跨页任务再读取相关页。
2. 涉及页签命名、表格通用操作时读取 [通用页面说明](references/common.md)。
3. 询问 WebUI 能力先读 [WebUI 服务与页面索引](references/webui.md)，再读其列出的对应 Web 页面，不默认展开全部 Web 功能。
4. 询问 HTTP API、鉴权、任务下载或后续 API 层设计先读 [WebUI API 接口参考](references/webui-api.md)，它记录现有路由基线和未版本化边界。
5. 腾讯文档写入先完整读 [范围约束](../tcdoc-sync-scope/SKILL.md)。2026-12-06 起文档限定《封茗囧菌数据汇总库》，表级由界面当前选中的表决定（官方动态 / 直播记录 / 完整歌曲 / 线下活动 / 周边图鉴已明确授权录入），不再写死两张表；歌单制作仍按其专用例外回填所选已有活动行的三个平台歌单列，不授予 Agent 在线补写许可。
6. 本 skill 目录整体导出即可携带全部页面说明；本 skill 的名称、入口路径与 ID 保持不变。

## 导出目录

下文的分类路径均相对于「全局设置」中的导出目录，未自定义时为程序根目录下的 `download/`。使用 `src/toolbox/config_manager.py` 的 `export_category_path` 时，按分类检查当前导出根目录。对应的旧目录已存在就继续在原处读写，即使它为空或新旧目录同时存在。没有旧目录才用新分类路径。程序不会自动搬迁、合并或删除旧目录。页面指定固定位置或允许自选目录的，按该页设置处理。

## 页面索引

> 页面注册（名称、侧栏分组、页面类路径、搜索别名、首页卡片文案）的唯一入口是 `src/gui_qt/page_index.py`：新增/改名只改这一处，`main_window.PAGE_CLASSES` 与侧栏、面包屑、搜索、首页卡片都由它派生；页面类、侧栏、容器页签、首页卡片与索引应保持一一对应；此文不把历史测试文件路径当作常驻实现。本文表格只做功能说明。

| 页面 | 代码入口 | 主要内容 |
| --- | --- | --- |
| [采集任务](references/collection-tasks.md) | `src/gui_qt/pages/info_accounts.py` | 批量账号追踪、作品抓取、增量入库 |
| [采集结果](references/collection-results.md) | `src/gui_qt/pages/info_results.py` | 分平台分页、跨页勾选、完整导出与下载 |
| 采集工具 | `src/gui_qt/pages/containers.py`（`InfoToolsPage`） | 依次为 [视频评论](references/video-comments.md)、[B站资源](references/bili-resources.md)、[公众号文章](references/wechat-articles.md)、[抖音表情](references/douyin-emoji.md)、[乐迷团统计](references/netease-fans.md) 五个页签 |
| [腾讯文档](references/tcdoc.md) / [桌面校对](references/tcdoc-proofreading.md) | `src/gui_qt/pages/tcdoc.py` | 功能来源与字段校对、最终值预览、原中间层同步、表格/指标历史与云端编辑 |
| [账号名单](references/accounts.md) | `src/gui_qt/pages/account_registry.py` | 已并入「账号与登录 → 账号配置」，仅保留兼容路由 |
| [资料站](references/localwiki.md) | `src/gui_qt/pages/localwiki.py` | 微信小程序主程序与 Wiki 网站的仓库更新和运行范围选择 |
| [资产库](references/assets.md) | `src/gui_qt/pages/asset.py` | 资源归档、采集记录、本地文件、活动视频；配置与资产备份统一在全局设置 |
| [网络库](references/netdisk.md) | `src/gui_qt/pages/netdisk.py` | 网盘备份 + 网盘下载两个页签（先备份后下载） |
| [视频评论](references/video-comments.md) | `src/gui_qt/pages/video_comments.py` | 抖音 / B站 / 微博评论抓取、作者模式、筛选与长图导出 |
| [B站资源](references/bili-resources.md) | `src/gui_qt/pages/bili_resource.py` | 表情包、装扮/收藏集、用户空间 |
| [音乐账号](references/account-tracking.md#音乐账号) | `src/gui_qt/pages/music_tracker.py` | 五个音乐平台的账号采集、历史与变化图 |
| [网媒账号](references/account-tracking.md#网媒账号) | `src/gui_qt/pages/tracker.py` | 五个网媒平台的账号采集、历史与变化图，另可获取抖音直播历史 |
| [抖音指数](references/douyin-index.md) | `src/gui_qt/pages/douyin_index.py` | 达人数据、作品与粉丝分析 |
| [粉丝群](references/fan-groups.md) | `src/gui_qt/pages/fan_groups_page.py` | 抖音/微博/B站公开粉丝群；QQ群分享链接/登录按群号订阅 |
| [微博超话](references/weibo-chaohua.md) | `src/gui_qt/pages/weibo_chaohua.py` | 超话访客态采集与历史分析 |
| [票务解析](references/tickets.md) | `src/gui_qt/pages/tickets_page.py` | 大麦 / 秀动 / B站会员购（留空搜索封茗囧菌，获取 → 入库 → 分享） |
| [购物解析](references/shopping.md) | `src/gui_qt/pages/shopping_hub.py` | 淘宝 / 抖音商城 / B站小店 / 闲鱼（留空选默认来源，获取 → 入库 → 分享，支持勾选批量处理） |
| [公众号文章](references/wechat-articles.md) | `src/gui_qt/pages/wechat_article.py` | 公众号资料、文章归档、历史同步与正文图片导出 |
| [直播总结](references/livestream-summary.md) | `src/gui_qt/pages/livestream_summary.py` | 转录总结、模型接口 / 本地 CPU·GPU / 规则模式与模型参数 |
| [聊天记录](references/chat-export.md) | `src/gui_qt/pages/chat_export.py` | 微博 / B站 / 淘宝 / 抖音聊天记录抓取、本机会话导出 PDF / TXT / CSV、账号备注、本机查看与删除 |
| [抖音表情](references/douyin-emoji.md) | `src/gui_qt/pages/douyin_emoji_page.py` | 会员表情栏、直播收集与弹幕包补收（采集工具第 4 个页签） |
| [乐迷团统计](references/netease-fans.md) | `src/gui_qt/pages/netease_fans.py` | 网易云歌手乐迷团今日听歌与成员统计快照（采集工具第 5 个页签） |
| [歌曲下载](references/music-download.md) | `src/gui_qt/pages/containers.py` 的 `MusicSearchDownloadPage`，继承 `src/gui_qt/pages/netease.py` 的 `NeteasePage` | 单页：五平台对比 / 单平台解析 / 下载 / 导出（原「音乐信息获取」已并入） |
| [歌曲榜单](references/music-ranking.md) | `src/gui_qt/pages/music_ranking.py` | 独立搜索歌曲版本，查询跨平台累计上榜与具体榜单最高名次 |
| [音乐标签](references/music-tags.md) | `src/gui_qt/pages/music_tag.py` | 音频标签/封面/歌词编辑，四平台网络匹配 |
| [歌单制作](references/music-playlist.md) | `src/gui_qt/pages/music_playlist.py` | 桌面 / WebUI 仅从线下活动曲目编排跨平台歌单，默认最新活动，完整歌单名可编辑，确认后制作并向所选已有活动行的网易云 / 酷狗 / QQ 三列回填成功公开链接，保留不同旧链接 |
| [自动整理](references/organize.md) | `src/gui_qt/pages/organize.py` | 来源视频按日期迁移到工作目录 |
| [视频操作](references/video-editor.md) | `src/gui_qt/pages/editor.py` | 视频预览与彩色片段标记、转换、合并、切割与字幕选段、压缩、轨道、截图与元数据 |
| [命名投稿](references/naming-upload.md) | `src/gui_qt/pages/rename.py` | 直播录屏逐条标准命名 |
| [音频提取](references/audio-extraction.md) | `src/gui_qt/pages/audio.py` | 视频音轨提取、音频转字幕与转录选项 |
| [字幕转换](references/subtitle-conversion.md) | `src/gui_qt/pages/subtitle.py` | 字幕格式批量转换与运行日志 |
| [日历浏览](references/recording-workflow.md#日历浏览) | `src/gui_qt/pages/calendar.py` | 按年月日查找和打开工作目录中的日期文件夹 |
| [文件迁移](references/recording-workflow.md#文件迁移) | `src/gui_qt/pages/migrate.py` | 按日期移动或复制文件夹，处理重复文件 |
| [快捷跳转](references/recording-workflow.md#快捷跳转) | `src/gui_qt/pages/launcher.py` | 网站多层收藏夹（导入书签 HTML / 搜索 / 编辑 / 新建文件夹与网站，图标按视口懒加载并缓存）与程序分页面板（程序固定 4 列 × 3 行槽位，不按数量合并放大），网站网格按实际行列铺满内容区，右侧中部直接标完整「网站 / 软件」的两个 28×28 圆形浮点按钮叠放在内容区上层（不占布局列）切换，按项设置进程跟随 |

| [歌词转换](references/lyrics-conversion.md) | `src/gui_qt/pages/lyrics_tool.py` | 「字幕转换」内的「歌词转换」页签，支持歌词格式转换、KRC 加解密 |
| [图片操作](references/image-crop.md) | `src/gui_qt/pages/image_crop.py` | 网图、周边、扫描优化和[长图拼接](references/image-crop.md#长图拼接) |
| [媒体筛选](references/media-sorter.md) | `src/gui_qt/pages/image_sorter.py` | 图片 / 视频分类、重复检测、复检与双图比较 |
| [批量改名](references/batch-rename.md) | `src/gui_qt/pages/rename_batch.py` | 八类规则批量改名 |
| [刷题工具](references/quiz.md) | `src/gui_qt/pages/quiz.py` | 本机题库导入、题目子集、答题与考试、错题复习、历史和成绩导出 |
| [倒数日](references/day-counter.md) | `src/gui_qt/pages/day_counter.py` | 单条和批量录入、预览去重、编辑、置顶、筛选与倒数 / 已过天数 |
| [封面制作](references/cover-maker.md) | `src/gui_qt/pages/cover_maker.py` | 底图 + 三段文字封面、识别本地视频标题日期并批量补封面 |
| [证书制作](references/certificate-maker.md) | `src/gui_qt/pages/certificate_maker.py` | 协议录入、选项复核、自动水印、历史回填、两页认证证书与记录批量加密导出 |
| [抖音弹幕姬](references/danmaku.md) / [B站弹幕姬](references/danmaku.md) | `src/gui_qt/pages/douyin_danmaku.py`、`src/gui_qt/pages/bili_danmaku.py` | 从「直播录制」打开独立窗口 `src/gui_qt/danmaku_window.py`，在「抖音弹幕」「B站弹幕」页签采集或回放 |
| [直播录制](references/live-recording.md) | `src/gui_qt/pages/live_record.py`，内嵌 `src/gui_qt/live_record_window.py` | 多平台开播监控与录制 |
| [网络代理](references/global-settings.md#网络代理) | `src/gui_qt/pages/proxy.py` | 应用内代理、提供商导入、节点测速与内核启停 |
| [性能诊断](references/performance.md) | `src/gui_qt/pages/performance.py` | 可选启动自动监控、性能采样、页面 / 任务耗时、Python 分配快照与报告导出 |
| [工作台](references/dashboard.md) | `src/gui_qt/pages/home.py` | 本地只读总览、趋势与指标下钻 |
| [账号与登录](references/accounts.md) | `src/gui_qt/cookie_manager.py` | 统一账号配置、登录状态；约定名为「Cookie 管理」 |
| [定时任务](references/scheduled-tasks.md) | `src/gui_qt/pages/tasks.py` | 统一计划任务设置、安装与删除；[静默执行与统一命令](references/scheduled-task-execution.md) |
| [全局设置与后台运行](references/global-settings.md) | `src/gui_qt/pages/settings.py` | 目录、内存与日志、备份恢复、主题、依赖组件、更新与后台模式 |
| [WebUI 独立服务](references/webui.md) | `src/toolbox/webui/` | 服务访问与按页面能力索引 |
| [WebUI API 接口参考](references/webui-api.md) | `src/toolbox/webui/app.py`、`server.py` | HTTP 路由、鉴权、通用响应与后续版本化 API 层基线 |

## 维护约定

-   页面新增或调整功能时，先改代码，再更新本 skill 对应 references 页面；不在页面重新加入功能介绍控件。
-   页面顶端不显示页面标题与说明文字，页面身份由顶栏和侧栏提供；功能说明只在本 skill 维护。
-   新增或调整页面交互（弹窗形态、空态、进度与取消、分页、按钮文案）时，同步核对 [ui-visual-spec](../ui-visual-spec/SKILL.md) 的交互与反馈分支；外观与布局按同一主入口的屏幕视觉分支核对。功能说明仍写在本 skill，不把交互规范复制进功能章节。
-   本文档不构成录播八模块、Cookie 数据、腾讯文档写入范围的改动授权。
