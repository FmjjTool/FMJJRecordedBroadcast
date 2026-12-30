<div align="center">

<img src="assets/readme/app-icon.png" alt="FengMingToolbox 应用图标" width="88">

# FengMingToolbox

**封茗囧菌数据汇总库 · 统一维护工具箱**

内容采集 · 资源归档 · 录播后期 · 音乐工具 · 数据追踪

<img src="assets/readme/badges.svg" alt="v3.0.6 · Windows 10 / 11 x64 · PySide6 / Qt6 · GPL-3.0" width="550">

[下载标准版](https://github.com/FmjjTool/FMJJRecordedBroadcast/releases/tag/3.0.6) · [项目主页](https://github.com/FmjjTool/FMJJRecordedBroadcast) · [功能说明](src/skills/software-feature-guide/SKILL.md)

[软件运行预览](#软件运行预览) · [核心功能](#核心功能) · [快速开始](#快速开始) · [常见问题](#常见问题) · [更新日志](#更新日志)

制作：**歆慕（XINMU）**

</div>

---

面向「封茗囧菌数据汇总库」的 Windows 桌面一体化工具箱，把内容采集、录播后期、音乐工具、直播录制、账号追踪、票务购物和本地工具集中到一个窗口。

- **环境**：Windows 10/11 x64 · Python 3.15.3 · PySide6（Qt6）
- **定位**：多平台内容下载器 + 录播后期工具箱 + 数据追踪台
- **界面**：工作台首页、线形图标导航、`Ctrl+K` 全局搜索、浅色/深色主题
- **架构**：GUI 层 `src/gui_qt/` 与引擎层 `src/` 解耦；页面懒加载

## 软件运行预览

12 个功能视图，覆盖采集、归档、录播、音乐与本地工具。点击图片查看大图，也可以通过每张图下方的主题链接打开对应原图。

<table>
  <tr>
    <th width="50%">工作台</th>
    <th width="50%">资源归档</th>
  </tr>
  <tr>
    <td align="center">
      <a href="assets/screenshots/workbench-light.png">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/previews/workbench-dark.png">
          <img src="assets/screenshots/previews/workbench-light.png" alt="工作台演示运行截图：总览数据规模、近七天新增趋势与内容分布。" width="540" loading="lazy">
        </picture>
      </a>
    </td>
    <td align="center">
      <a href="assets/screenshots/archive-light.png">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/previews/archive-dark.png">
          <img src="assets/screenshots/previews/archive-light.png" alt="资源归档演示运行截图：按平台、作者和资源状态筛选，集中检查媒体完整性。" width="540" loading="lazy">
        </picture>
      </a>
    </td>
  </tr>
  <tr>
    <td>总览数据规模、近七天新增趋势与内容分布。<br><sub>2026-11-27 · <a href="assets/screenshots/workbench-light.png">浅色原图</a> / <a href="assets/screenshots/workbench-dark.png">深色原图</a></sub></td>
    <td>按平台、作者和资源状态筛选，集中检查媒体完整性。<br><sub>2026-12-29 · <a href="assets/screenshots/archive-light.png">浅色原图</a> / <a href="assets/screenshots/archive-dark.png">深色原图</a></sub></td>
  </tr>
</table>

<table>
  <tr>
    <th width="50%">采集任务</th>
    <th width="50%">公众号文章归档</th>
  </tr>
  <tr>
    <td align="center">
      <a href="assets/screenshots/collection-light.png">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/previews/collection-dark.png">
          <img src="assets/screenshots/previews/collection-light.png" alt="采集任务演示运行截图：批量输入链接，按账号和分组组织采集任务。" width="540" loading="lazy">
        </picture>
      </a>
    </td>
    <td align="center">
      <a href="assets/screenshots/articles-light.png">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/previews/articles-dark.png">
          <img src="assets/screenshots/previews/articles-light.png" alt="公众号文章归档演示运行截图：筛选公众号文章，批量导出 HTML、PDF、Word 与 Markdown。" width="540" loading="lazy">
        </picture>
      </a>
    </td>
  </tr>
  <tr>
    <td>批量输入链接，按账号和分组组织采集任务。<br><sub>2026-11-20 · <a href="assets/screenshots/collection-light.png">浅色原图</a> / <a href="assets/screenshots/collection-dark.png">深色原图</a></sub></td>
    <td>筛选公众号文章，批量导出 HTML、PDF、Word 与 Markdown。<br><sub>2026-11-27 · <a href="assets/screenshots/articles-light.png">浅色原图</a> / <a href="assets/screenshots/articles-dark.png">深色原图</a></sub></td>
  </tr>
</table>

<table>
  <tr>
    <th width="50%">歌单制作</th>
    <th width="50%">票务解析</th>
  </tr>
  <tr>
    <td align="center">
      <a href="assets/screenshots/playlist-light.png">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/previews/playlist-dark.png">
          <img src="assets/screenshots/previews/playlist-light.png" alt="歌单制作演示运行截图：匹配多平台歌曲，集中预览活动歌单与匹配结果。" width="540" loading="lazy">
        </picture>
      </a>
    </td>
    <td align="center">
      <a href="assets/screenshots/tickets-dark.png">
        <img src="assets/screenshots/previews/tickets-dark.png" alt="票务解析演示运行截图：查看演出、票价与场馆信息，整理活动资料。" width="540" loading="lazy">
      </a>
    </td>
  </tr>
  <tr>
    <td>匹配多平台歌曲，集中预览活动歌单与匹配结果。<br><sub>2026-11-24 · <a href="assets/screenshots/playlist-light.png">浅色原图</a> / <a href="assets/screenshots/playlist-dark.png">深色原图</a></sub></td>
    <td>查看演出、票价与场馆信息，整理活动资料。<br><sub>2026-12-15 · <a href="assets/screenshots/tickets-dark.png">深色原图</a></sub></td>
  </tr>
</table>

<table>
  <tr>
    <th width="50%">直播录制</th>
    <th width="50%">账号指标预览</th>
  </tr>
  <tr>
    <td align="center">
      <a href="assets/screenshots/live-recording-light.png">
        <img src="assets/screenshots/previews/live-recording-light.png" alt="直播录制演示运行截图：集中管理多平台主播，查看监控状态与录制任务。" width="540" loading="lazy">
      </a>
    </td>
    <td align="center">
      <a href="assets/screenshots/account-metrics-light.png">
        <img src="assets/screenshots/previews/account-metrics-light.png" alt="账号指标预览演示运行截图：在资源归档中查看账号快照与指标变化趋势。" width="540" loading="lazy">
      </a>
    </td>
  </tr>
  <tr>
    <td>集中管理多平台主播，查看监控状态与录制任务。<br><sub>2026-11-26 · <a href="assets/screenshots/live-recording-light.png">浅色原图</a></sub></td>
    <td>在资源归档中查看账号快照与指标变化趋势。<br><sub>2026-12-20 · <a href="assets/screenshots/account-metrics-light.png">浅色原图</a></sub></td>
  </tr>
</table>

<table>
  <tr>
    <th width="50%">腾讯文档</th>
    <th width="50%">聊天导出</th>
  </tr>
  <tr>
    <td align="center">
      <a href="assets/screenshots/tcdoc-light.png">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/previews/tcdoc-dark.png">
          <img src="assets/screenshots/previews/tcdoc-light.png" alt="腾讯文档演示运行截图：浏览本地同步表格，切换数据与历史记录。" width="540" loading="lazy">
        </picture>
      </a>
    </td>
    <td align="center">
      <a href="assets/screenshots/chat-export-light.png">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/previews/chat-export-dark.png">
          <img src="assets/screenshots/previews/chat-export-light.png" alt="聊天导出演示运行截图：浏览会话、引用消息与表情，增量归档聊天记录。" width="540" loading="lazy">
        </picture>
      </a>
    </td>
  </tr>
  <tr>
    <td>浏览本地同步表格，切换数据与历史记录。<br><sub>2026-11-27 · <a href="assets/screenshots/tcdoc-light.png">浅色原图</a> / <a href="assets/screenshots/tcdoc-dark.png">深色原图</a></sub></td>
    <td>浏览会话、引用消息与表情，增量归档聊天记录。<br><sub>2026-12-26 · <a href="assets/screenshots/chat-export-light.png">浅色原图</a> / <a href="assets/screenshots/chat-export-dark.png">深色原图</a></sub></td>
  </tr>
</table>

<table>
  <tr>
    <th width="50%">视频操作</th>
    <th width="50%">长图拼接</th>
  </tr>
  <tr>
    <td align="center">
      <a href="assets/screenshots/video-editor-light.png">
        <picture>
          <source media="(prefers-color-scheme: dark)" srcset="assets/screenshots/previews/video-editor-dark.png">
          <img src="assets/screenshots/previews/video-editor-light.png" alt="视频操作演示运行截图：在时间轴上标记多个片段，集中查看切割任务。" width="540" loading="lazy">
        </picture>
      </a>
    </td>
    <td align="center">
      <a href="assets/screenshots/image-stitch-dark.png">
        <img src="assets/screenshots/previews/image-stitch-dark.png" alt="长图拼接演示运行截图：调整图片顺序与间距，预览并导出拼接长图。" width="540" loading="lazy">
      </a>
    </td>
  </tr>
  <tr>
    <td>在时间轴上标记多个片段，集中查看切割任务。<br><sub>2026-11-26 · <a href="assets/screenshots/video-editor-light.png">浅色原图</a> / <a href="assets/screenshots/video-editor-dark.png">深色原图</a></sub></td>
    <td>调整图片顺序与间距，预览并导出拼接长图。<br><sub>2026-12-26 · <a href="assets/screenshots/image-stitch-dark.png">深色原图</a></sub></td>
  </tr>
</table>

> 以上为不同日期留存的隔离演示环境截图，包含虚构示例数据，页面布局以当前版本为准。有浅深两套素材的页面会随阅读主题切换；其余保留截图时的外观。

## 快速开始

直接使用可前往 [v3.0.6 下载页面](https://github.com/FmjjTool/FMJJRecordedBroadcast/releases/tag/3.0.6) 获取标准版；从源码运行请按以下步骤准备环境。

### 环境要求

必需：

- Windows 10/11（x64）
- Python **3.15.3**（Windows x64）
- `pip install -r requirements.txt`
  - 关键依赖：`PySide6>=6.12.1`、`httpx`、`openpyxl`、`pydantic` / `pydantic-core`、`cryptography`、`mutagen` 等
  - `pydantic-core` 需保持 `>=2.50.5,<2.51`，避免 `pydantic` 版本不匹配导致 `SystemError`

可选（缺失时相关功能降级）：

| 依赖 | 用途 |
|---|---|
| `ffmpeg` / `ffprobe` | 视频转换、音频提取、直播预览/录制、截图 |
| Node.js v18+ | 抖音 `a_bogus` 签名（解析/采集/登录验证） |
| Playwright + 系统 Edge/Chrome | 抖音直播、部分平台兜底解析、浏览器登录 |
| `websocket-client` | B站弹幕录制、抖音直播 |
| Inno Setup 6 | 仅打包安装器时需要 |

### 安装并运行

```powershell
git clone https://github.com/FmjjTool/FMJJRecordedBroadcast.git
cd FMJJRecordedBroadcast

python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

python main.py
```

也可以直接双击根目录的 `FMJJRecordedBroadcast.exe`（启动器会寻找 Python 3.15.3 并启动 `main.py`）。打包后的 exe 本身无控制台窗口。

首次运行会自动生成 `config/` 默认配置、`logs/` 日志目录等；数据目录可通过全局设置调整。

## 核心功能

| 功能区域 | 主要能力 |
| --- | --- |
| 工作台与全局 | 数据概览、趋势图、全局搜索、主题、设置与任务管理 |
| 内容采集 | 多平台链接批量解析、下载、评论与文章导出 |
| 资产管理与网络库 | 资源分类预览、完整性检查、网盘浏览与增量备份 |
| 录播工具箱 | 整理、视频处理、命名投稿、音频与字幕处理 |
| 直播与弹幕 | 多平台开播监控、直播录制、分段与弹幕归档 |
| 音乐工具 | 五平台搜索下载、标签编辑、封面与歌词匹配 |
| 账号追踪与腾讯文档 | 指标追踪、数据快照、表格同步与本地校对 |
| 票务与购物 | 演出、商品、票档、SKU 和宣传图整理 |
| 本地工具 | 本地资料站、直播总结、聊天导出、图片与文件处理 |

<details>
<summary><strong>展开完整功能介绍</strong></summary>

- **工作台与全局**
  - 默认首页展示已获取总数、覆盖平台、近 7 天/今日新增、平台分布与趋势图、常用工具快捷入口。
  - 全局设置：默认工作目录、统一导出目录、主题自动切换、配置/资产备份恢复、FFmpeg 路径、依赖检查。
  - 定时任务统一在「任务」页管理（腾讯文档监控、网媒/音乐账号追踪、网盘备份、站点访问统计等），由 Windows 计划任务执行，关闭软件也生效。
  - 统一账号与 Cookie 管理：13 平台 Cookie，Fernet 加密存储；支持扫码登录（B站 / 网易云 / QQ音乐）和系统 Edge/Chrome 内嵌浏览器登录。

- **内容采集**
  - 「采集任务」：多行链接批量解析下载、文件导入、暂停/取消、勾选批量下载；支持 B站 / 抖音 / 微博及快手 / 小红书 / 好看等平台。
  - 「采集结果」：按平台浏览、筛选、导出 JSON / XLSX / MD、下载、删除；已获取数据持久化到 SQLite（`config/collected.db`）。
  - 采集工具：视频评论、B站资源（表情包/直播表情/装扮/收藏集/空间）、公众号文章（HTML/PDF/Word/Markdown）、抖音表情、乐迷团统计。

- **资产管理与网络库**
  - 已获取资源按目录/分类浏览与预览；数据库浏览增量采集库（`increment.db`）；本地资源扫描、缩略图、预览播放。
  - 网络库：夸克 / 百度 / 移动云盘 / 115 网盘目录浏览与断点下载，可选自动解压；多组本地目录 → 云端备份，支持大小+MD5 去重、排除规则和定时计划任务。

- **录播工具箱**
  - 自动整理、视频操作（转换/切割/合并/压缩/提取轨道/截图/元数据）、音频提取、字幕转换/歌词转换、日历浏览、文件迁移、快捷跳转。
  - 字幕/歌词转换支持 `.bcc/.json/.ass/.srt/.txt` 及多种音乐歌词格式，输出 TXT/LRC/ASS/SRT 等。

- **直播与弹幕**
  - 抖音弹幕姬、B站弹幕姬、多平台直播录制。
  - 支持抖音 / B站 / 快手 / 微博 / 小红书 / 网易云 / CCTV / 自定义直播源；开播监控、清晰度选择、断流重连、分段、封面、WebHook。
  - B站支持纯 HTTP FLV 流式录制与 BililiveRecorder 同款弹幕 XML；前六类平台支持弹幕 JSONL。

- **音乐工具**
  - 音乐搜索下载：酷狗 / QQ音乐 / 网易云 / 酷我 / 5sing 五平台搜索对比；网易云支持 search/song/playlist/album 与多档音质；下载失败自动换源。
  - 音乐标签：17 种格式标签编辑、网络匹配、封面/歌词编辑、批量改名、BPM 检测、波形图、响度标准化副本；支持 30+ 加密音乐格式解密。

- **账号追踪与腾讯文档**
  - 网媒/音乐账号长期追踪：卡片化指标、涨绿跌红、按间隔或定时采集、按组导出 PNG。
  - 抖音指数、粉丝群查询与快照；腾讯文档监控包含指标采集、表格同步、历史/修订/成员、中间层上传与本地图片回填。
  - 写入范围受项目规则约束，仅允许已授权的文档与工作表，Agent 不代用户在线写入。

- **票务与购物**
  - 票务解析：大麦 / 秀动 / B站会员购演出搜索、详情、票档、场馆与宣传图。
  - 购物解析：淘宝店铺/商品、抖音商城、B站小店；支持商品详情、SKU、主图和表格/JSON 导出。

- **本地工具**
  - 本地资料站：拉取 `webwiki` / `webwiki-api` 等仓库，重建数据并启动本地 Wiki（固定位于 `download/本地资料站`，只监听 `127.0.0.1`）。
  - 直播总结：支持转录 TXT/SRT 分块总结，可选 OpenAI 兼容接口或本地 Ollama / LM Studio，也可使用完全离线的规则保底。
  - 聊天记录、图片操作（裁切、扫描优化、长图拼接）、套版封面制作、媒体筛选分类、批量重命名等。

</details>

## 目录结构

```text
FMJJRecordedBroadcast/
├── main.py                       # 应用入口
├── FMJJRecordedBroadcast.exe     # Windows 启动器
├── icon.ico                      # 应用 / 安装器图标
├── requirements.txt              # 运行依赖
├── tools/
│   ├── build.py                  # PyInstaller + Inno Setup 打包
│   ├── commit_code.py            # Git 差异检查 / 提交 / 推送
│   ├── launcher.cs               # 启动器源码
│   └── requirements-build.lock.cp315-win_amd64.txt
├── src/
│   ├── gui_qt/                   # PySide6 GUI 与功能页面
│   ├── toolbox/                  # 录播、直播、采集、配置等引擎
│   ├── platforms/                # 平台解析
│   ├── tracker/                  # 账号追踪
│   ├── music/ / netease/ / bili/ # 音乐与平台底层
│   ├── exporters/                # 导出
│   ├── version.py                # 版本号唯一来源
│   └── skills/                   # 项目规则与功能说明
├── config/                       # 运行配置、Cookie、数据库（不入库）
├── download/                     # 采集与导出数据（不入库）
├── logs/                         # 运行日志（不入库）
├── models/                       # 可选本地模型（不入库）
├── assets/screenshots/            # README 软件运行截图
├── Progress/                     # 当日总结与历史进度记录
├── README.md
├── AGENTS.md                     # 项目级 Agent / 开发规则入口
├── LICENSE
└── THIRD_PARTY_NOTICES.md        # 第三方组件与许可证声明
```

更详细的页面说明见 [功能说明](src/skills/software-feature-guide/SKILL.md)，开发与发布约束见 [AGENTS.md](AGENTS.md)。

## 配置与数据

- 配置目录优先为 `<应用根>/config`，不可写时回退到 `%APPDATA%\FengMingToolbox\config`。
- 常用文件：
  - `config/config.json`：全局设置（输出目录、转码、重命名、主题、日志保留数量等）。
  - `config/cookies.json`：加密 Cookie 仓库。
  - `config/collected.db` / `config/increment.db`：已获取数据与增量采集 SQLite 数据库。
  - `config/accounts.txt` / `config/groups.json`：采集账号与分组。
- 默认导出目录为 `<应用根>/download`，可在「全局设置」修改。
- 备份 `config/` 与 `download/` 即可保留大部分个人数据；两者均被 `.gitignore` 排除，不进入仓库和安装包。
- 日志位于 `logs/app_*.log`，默认保留最新 50 个（`convert.max_log_files`，设为 `0` 关闭轮转清理）。

## 开发与构建

### 版本与发布

- 版本号唯一来源：`src/version.py`（`APP_NAME` / `APP_DISPLAY_NAME` / `APP_VERSION` / `APP_PUBLISHER`）。
- 发版流程：修改 `src/version.py` → 本地提交 → `python tools/build.py`。
- 当前版本仅提供标准版；FULL 内置版暂未提供。
- 第三方组件来源、许可证与随包分发声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

### 打包

```powershell
python tools/build.py                    # 完整：PyInstaller 绿色版 → 隐私扫描 → Inno Setup 安装器
python tools/build.py --no-installer     # 只出绿色版
python tools/build.py --skip-build       # 复用 dist/，仅重编安装器
python tools/build.py --name 自定义名称   # 自定义产物目录 / exe 名
```

产物：

- 绿色版：`dist/<名称>/<名称>.exe`
- 安装器：`dist/installer/<名称>_Setup_<版本>.exe`

打包后会自动执行隐私扫描；`config/`、`download/`、`logs/`、Cookie、账号数据、缓存目录等命中即中止打包。

### 检查差异与提交

```powershell
python tools/commit_code.py --check              # 在线检查本地与云端差异
python tools/commit_code.py --check --limit 0    # 展示完整列表
python tools/commit_code.py --check --offline    # 仅使用本地远端缓存，不代表云端最新
python tools/commit_code.py --dry-run            # 只预览，不写入
python tools/commit_code.py -m "更新说明"         # 本地提交
python tools/commit_code.py --push-only          # 仅推送已有提交
```

检查工具会核对 `origin` 地址、获取远端状态并列出领先/落后/分叉、独有提交、文件变化和未提交内容；默认不输出源码补丁，不读取应用配置或登录数据。需要 Python 3.10+ 与 Git。

## 常见问题

**Q：提示未检测到 ffmpeg？**

A：视频转换、音频提取、B站下载、直播录制依赖 ffmpeg。安装完整版并把 `bin` 加入 PATH，重启软件；程序也会尝试常见安装路径。

**Q：抖音解析或采集提示缺少 Node？**

A：安装 Node.js 18+，确保 `node` 在 PATH；抖音 `a_bogus` 签名需要它。

**Q：抖音直播没有礼物/弹幕？**

A：礼物消息需要登录抖音 Cookie；同时需要 Playwright 与系统 Edge/Chrome。遇到验证码时按提示手动完成验证。

**Q：Cookie 登录窗口打不开或换电脑后失效？**

A：登录优先使用系统 Edge/Chrome；两者都没有时可在 Cookie 管理页下载采集引擎或手动粘贴。Cookie 密钥与本机 MachineGuid 绑定，换机后需重新登录。

**Q：`pip install` 或启动时报 `pydantic-core` / `SystemError`？**

A：按 `requirements.txt` 重新安装，保持 `pydantic-core>=2.50.5,<2.51`，使用干净虚拟环境后重启终端。

**Q：B站下载像卡住了？**

A：B站下载前有 3~60 秒随机等待以防反爬，属于正常行为；界面仍会显示进度。

**Q：数据存在哪里？怎么备份？**

A：主要数据在 `config/` 和 `download/`；日志在 `logs/`。备份前两个目录即可，均不会提交到 Git。

## 更新日志

### v3.0.6（2026-12-24）

- 新增微博 / B站 / 淘宝 / 抖音聊天记录导出与本地查看；支持增量/全量、会话管理与搜索。
- 图片裁切与扫描优化：批量对齐、周边透视拉直/多件拆分/异形透明裁切、局部原像素对比与周期纹理测量。
- 音乐工具补齐五平台解析与榜单适配，标签页增加歌词/封面目录匹配、BPM、波形与响度标准化。
- 直播新增 CCTV 与自定义直播源，完善快手/小红书弹幕与清晰度、HLS 取流和录制收尾反馈。
- 归档目录按分类展示，补充腾讯文档管理后台指标与近期活动同步、网盘备份去重修复、桌面体验与标准版打包修复。
- 本版本仅提供标准版，暂不提供 FULL 内置版。

### v3.0.5（2026-12-19）

- 登录与账号：5sing 改用系统浏览器完成验证；修复 Playwright 登录窗口异常；账号勾选支持整行点击。
- 精简多个页面布局与入口；弹幕渲染支持全片模式；完善直播录制焦点样式与空闲内存回收。
- 补齐票务分享图、音乐统计与构建工具链升级（Playwright 1.66、PySide6、固定锁校验）。

### v3.0.4（2026-12-13）

- 腾讯文档校对与写入、WebUI 网页端与微信解析继续补齐。
- 音乐工具、B站投稿、购物票务、本地资料站、直播总结与证书工具多项更新。
- 安全与稳定性改造继续落地；本版本仅提供标准版。

更早版本记录见 Git 历史与 `Progress/` 日志。

## 许可证与声明

本项目以 **GNU General Public License v3.0** 授权，全文见 [LICENSE](LICENSE)。

- 再分发或发布衍生版本时，请保留「歆慕（XINMU）· FengMingToolbox」署名及项目地址。
- 修改过的文件需注明已修改及修改日期；衍生作品需以 GPL-3.0 或兼容许可证公开对应源码。
- 必须随附 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) 中的全部第三方声明。
- 本项目仅供个人学习、研究与内容整理使用，请遵守所访问平台的用户协议及所在地法律法规；因使用本项目产生的后果由使用者自行承担。

完整第三方组件清单、许可证原文与引用范围见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

---

**制作：歆慕** · 数据汇总库：<https://docs.qq.com/sheet/DRnd3bkhkQUR1aEJr>
