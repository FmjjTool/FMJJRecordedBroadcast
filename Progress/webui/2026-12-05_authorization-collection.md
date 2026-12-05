# 媒体、采集与结果工具：授权前方案

审计日期：2026-12-05；基线 HEAD `3d9f169d63307f291819e589e507f337e19c6d4b`。仅阅读源码、桌面入口和功能说明；没有启动应用、访问平台、读取真实配置或凭据，分项核对阶段没有修改生产代码或功能guide。逐文件完整 SHA-256 见 `_smoking/webui_authorization_review_20261205/collection/source_manifest.json`；以下行号针对该清单中的工作字节。此文是待批准方案，不是已经实现的能力。

## 先给结论

- 现有 WebUI 的 W18 普通视频/LIVP 播放、保根永久清空、完整 MD5、元信息复制/导出、单图缩放、占位符检索，以及 W22 已保存评论跨页选择/首页末页/页码跳转，都已经存在；不重复列为缺口。
- W18 还缺目录顺序、真实源层级、同源自动播放、独立图片/MOV 关联、永久删分类根。后两项不是已有播放/清空接口换个按钮。永久删分类根默认不建议实施。
- W20 的进程内暂停/继续及刷新重接已存在。跨进程恢复需要新检查点和平台分页合同；平台内部已有部分游标，但当前公开采集接口不接收/返回可恢复游标。历史穷尽也不能靠把 `count=0` 或成功标记改掉实现。
- W21 已有 B站 progressive 重查、微博详情刷新和受控下载。DASH、其它平台刷新/画质及桌面单文件分段/半截续传并不是当前受控下载能力。
- W22 已保存评论再次筛选只能使用已保存子集。首次完整评论会话与“保存原始数据改成全量”应分开决定。B站底层搜索/活动接口确实已经存在，缺的是 Qt-free 的公开 L3 用例及受控结果/下载合同，不是需要重新发明平台 API。

所有建议都保留现有显式确认、未知结果只查询、取消保留已完成部分的边界；现有已保存设置按原值读取，不能统一重置为关闭。涉及新 L3 / L4 合同必须单独授权，不能借 L2 同步自动扩张。下文“可施工”只表示方案边界已足够具体、可供用户单独批准，不代表已经获得施工授权；“仅设计”和“缺材料”均不纳入当前施工授权。

## W18-A：分类目录排序和持久自定义顺序

**状态：仅设计。** folder_order 原生文档事务、桌面并发写策略、目录改名后 key 策略尚未冻结；下列路径是设计候选，不能据此修改共享配置 owner。设计/材料待核，不纳入当前施工授权。

**源码证据。** 桌面 `src/gui_qt/pages/image_sorter_folder_panel.py:232` 默认 custom；`:433` 刷新目录，`:1006` 拖拽后保存；`:1039` / `:1060` 读写 `config/image_sorter/folder_order.json`，兼容旧 list 为根 `/` 以及按相对分类目录为 key 的 dict。桌面 `src/image_sorter/core/folder_manager.py:68` 提供 name / time 排序。Web `src/toolbox/image_sorter_plans.py:125–150` 仅按内置分类加当前观察顺序构造 targets，没有读取上述顺序；`src/toolbox/webui/static/image_sorter_workflow.js:1192–1203` 下拉与目录按钮共用 targets，数字快捷键也按该数组定位。

**现状 → 建议流程。** 现在刷新网页不能使用桌面保存的分类顺序；建议读取同一目录已保存的自定义顺序，排序方式在当前页面选择，网页拖动或上/下移后先预览顺序，确认保存并回读，数字 1–9 与目录按钮一并更新。桌面持久化的是custom列表，不将其会话内time/name模式虚构为已保存设置。新建未登记目录追加，旧顺序中已消失目录不成为文件操作目标。

**分类与最小范围。** 完整跨端同步是“新 L3/L5 配置合同 + L2 接入”，不只是 L2。拟新增独立 `src/toolbox/image_sorter_folder_order.py`（L3，名称是建议而非现有文件）；在 `src/toolbox/config_manager.py` / `src/toolbox/convert_cache_store.py` 添加仅 folder_order 文档的受控读写入口；`image_sorter_plans.py::targets/folder_overview` 只消费该合同；`webui_image_sorter.py`、`webui/services/image_sorter.py`、`webui/app.py` 薄接；`image_sorter_workflow.js` 及必要 CSS 和 Web media-sorter guide。若要桌面与网页并发写也可靠，需要桌面 `_load_custom_order/_save_custom_order` 改用同一 owner；这属于另一个明确列出的桌面写入口改动，不能默默保留无锁整文件覆盖后声称并发安全。

**影响。** 写入排序文件，改变媒体筛选数字快捷键的目标顺序。不移动媒体、不改变分类规则。W18媒体筛选不是八核心中的“自动整理”（后者是OrganizePage/organize_engine）；本项核心间接风险来自共享config_manager/convert_cache_store新增合同，不能改变自动整理/音频/字幕/继续操作等现有配置调用者。已有 `/` dict 与旧 list 必须只读兼容；不能首次 GET 自动改写。CAS 冲突或保存未知时保留草稿、停用旧排序操作并只回读，不自动重发。目录改名/归档后顺序 key 的迁移需明确纳入合同，否则只能报告旧 key 保留。

**可先做的较小选项。** 仅网页会话内按已返回 `name` 排序、上下移动，是纯 L2；不写文件，但不会同步桌面持久顺序。不能据此划掉本项，也不能用现有无 ctime 字段的 DTO 假装支持创建时间排序。

**隔离验收。** 虚构嵌套分类、重名叶目录、内置分类、旧 list/dict、新增/消失目录；双调用 CAS、桌面与 Web 并发保存、回读丢失、取消草稿；确认实际快捷目标和当前显示顺序一致。只能用独立副本配置。

## W18-B：真实源目录层级

**状态：可施工，待单独批准。** 固定范围为 `image_sorter_plans.py::scan` 的只读公开字段、`image_sorter_workflow.js`、`image_sorter_workflow.css` 和 `src/skills/software-feature-guide/references/webui/media-sorter.md`；沿用当前最多2000个显示条目、既有遍历预算和五分钟session，只投影本次已经扫描的数据，不新扫、不改refs；不包括共享扫描器、配置 owner、其它 L3/L4/L5 文件。若这四路径不能满足合同，先报告新缺口，不在批准后自行扩大。

**源码证据。** 桌面 `src/gui_qt/pages/image_sorter_widgets.py:311` 设置源目录，`:352` 使用 `ensure_folder_chain_for_file` 建树，`:77–86` 保存父子/深度/根标签。Web 扫描内部 `image_sorter_plans.py:254–267` 已有根身份与相对文件 `rel`，但 `:293–298` 公开每项只给 `folder=Path(base).name`；浏览器 `image_sorter_workflow.js:950` 起只有日期分组，`:991–1002` 来源列仅显示该 basename。相同根名或嵌套父目录无法从公开 DTO 还原。

**现状 → 建议流程。** 现在列表只有来源叶名；建议“来源”树显示各根的稳定服务端标签及其相对子目录，进入/返回只筛当前这次扫描的已显示条目，勾选跨组保留，计数明确仅本次显示范围。

**分类与最小范围。** “公开只读 L3 DTO 扩充 + L2 渲染”，不改变扫描、排序、抽样或文件处理算法。最小 `image_sorter_plans.py::scan` 提供不透明 root/group 标识、服务端安全相对父级、公开标签及 bounded 树；`image_sorter_workflow.js` + 必要 CSS + Web media-sorter guide。既有 L2 service 传递 DTO，无必要不改。不得让浏览器按绝对路径自行重扫，也不把 tree 节点当任意路径参数。

**影响。** 无磁盘写删；页面分组和可见范围改变，不改原始顺序/refs/选择身份。新只读字段必须经现有输出保护；根目录索引不能跨扫描当成稳定永久身份。配置/源身份变化后原树失效；新树只在本次完整成功响应通过现有校验后应用；失败沿原扫描错误处理，不拼接部分树，也不把当前显示子集称为全部来源。按上述最小范围不改八核心入口或共享owner，属于八核心保护区外；不能把W18页面误称为核心OrganizePage。

**隔离验收。** 同 basename 的两个根、嵌套/重叠根、中文路径、空根、已截断 2000 项、随机抽样、日期/来源切换、跨页选择、扫描更新中旧树响应、公开 DTO 不含绝对路径。

## W18-C：选中后自动播放；与 sidecar 分开

**状态：仅设计。** 同源设置与会话启用两种状态的交互/确认策略需先定稿。候选为 `convert_cache_store.py::_IMAGE_SORTER_FIELDS/_image_sorter_patch` 的两个 bool、`image_sorter_workflow.js` 和 Web media-sorter guide；临时会话方案仅后两路径。下文给出可评估的建议，不属于当前施工授权；不能默认选择或混合两方案。

**源码证据。** 桌面 `image_sorter.py:466–473` 读取 `autoplay_video` / `autoplay_live_photo`，`:503–507` 保存；`:1072,1078,1104` 根据两个设置自动播放。Web `convert_cache_store.py:1268–1274` 的公开媒体字段不含这两个 bool，`:1299` bool 白名单也没有它们；`image_sorter_workflow.js:1180–1189` 媒体设置没有自动播放。已有 `webui_image_sorter.py:38` / `webui/services/image_sorter.py:71` 播放管理及 `image_sorter_plans.py:638` playback_source 支持普通视频与 LIVP；`image_sorter_workflow.js:6–105` 已有 prepare/job/release/未知状态闭锁。

**现状 → 建议流程。** 现在显式点播放或使用已启用快捷动作；建议公开两个既有设置，读取桌面已保存值。`src/image_sorter/settings.py:27` 的 False 仅是键缺失时的默认值；已保存 True 必须如实展示 True，不能把首次访问 Web 页等同于关闭、不能重置既有值。首次进入本次 Web 会话时，建议在选项当前值旁明确说明，并由用户显式确认“本次会话启用自动播放”后才让选中动作触发 prepare；该会话确认不写配置。只有用户显式点设置保存才写两个既有键。切换当前普通视频/LIVP时复用现有 prepare；浏览器拒绝有声 autoplay 则提示显式播放，不能为了“自动成功”擅自默认静音。切换前先核实释放原播放器，慢准备/离页继续跟进原任务并释放。

**分类与最小范围。** 两个 bool 的公开读写合同需要 `convert_cache_store.py::_IMAGE_SORTER_FIELDS/_image_sorter_patch`（L5 config owner）变更；`image_sorter_workflow.js`（L2）与 guide 接入；config_manager 现有桥可复用，不需要为此改播放解码器/媒体引擎。既有 playback_source 支持这两类，无需新增播放器。若用户只要网页临时开关，则可仅 JS+guide、同页会话有效，是纯 L2，但这不叫“同源持久设置已同步”。

**影响。** 键缺失时仍为 False，已保存 True/False 均保持；完整方案仅在显式设置保存时写两个既有键，后续桌面也会受影响。会话启用确认只控制本页是否自动触发，不回写默认值。改变只读媒体准备/播放启动时点和文件占用，影响W18分类/删除前的文件释放；不改保留/复制/移动/删除动作。不应点击勾选就自动分类、不重试未知 prepare、不把暂停当释放。LIVP可能写已有永久缓存，这是既有播放链副作用；启用自动播放意味着更早触发该副作用，须明确告知。核心间接范围仅共享convert_cache_store/config桥，必须保证八核心其它设置行为不变；临时L2开关方案没有该共享源码变更。

**隔离验收。** 假媒体/生成视频，缺键默认 False、桌面已存 True/False 原样回显、首次会话未确认不自动触发且不写配置、显式保存才写键、开/关回读、真实浏览器 autoplay 被拒、连续切项、延迟 prepare 后离页、释放失败/超时、普通视频与 LIVP 切换、分类前锁保持。完整应用/frozen/真实编码兼容另标未验。

## W18-D：独立图片 + MOV 实况照片

**状态：仅设计。** 双源证明/句柄所有权与现 playback protocol 是否需扩展尚待固定；不得把“必要时扩展共享 helper”当作可施工范围。设计/材料待核，不纳入当前施工授权。

**源码证据。** 桌面 `image_sorter.py:1386–1397` 查同名 `.mov` 后 `.MOV` 并播放；这是 Qt page 私有方法。Web `image_sorter_plans.py:579–615` 只在被选项是 `.livp` 时选择 LivePlaybackSource，普通图片不会关联 MOV；没有公开关联字段/源生命周期。选择 MOV 本身已经能播放，不等于从图片关联。

**现状 → 建议流程。** 当前图片只能看首帧；建议图片信息显示服务端确认的“关联实况视频”，按原桌面同名优先顺序准备对应 MOV，并继续由既有播放器读取。无同名、多个歧义、链接/身份变化明确无关联或拒绝；不能浏览器猜路径。自动播放仍受 C 的开关控制。

**分类与最小范围。** “新 L3 关联/源所有权合同”，不是现成接口薄接；最小 `image_sorter_plans.py::scan/_SelectingPlaybackSource` 增加受控关联证明/双文件持有，`image_sorter_playback.py` 仅如现有源 protocol 确有必要才扩展，JS+guide 接入。若提取桌面匹配逻辑为共享 Qt-free 规则，应单列 `image_sorter.py::_play_sidecar_live_photo_video` 和新的共享 L3 helper，保持 `.mov→.MOV` 规则，不改 L4/L5 解码器。现阶段不能承诺无需源合同变更。

**影响。** 只读图片和 MOV；不应重命名、搬动或删除任一文件，不把 sidecar 自动纳入分类批次（这会是新的配对处理逻辑，明确不授权）。同时保护两者身份与原相对目录，播放释放未核实阻止后续文件操作。无转码。按本最小范围不改八核心；若为此扩展recording_file_store或公共媒体执行器，则间接影响音频提取、命名投稿、文件迁移等，必须另列具体共享函数，不随本项笼统批准。

**隔离验收。** 同名大小写优先、缺失/二义/中途替换、重解析点/硬链接/跨根/同 basename 子目录、图片或 MOV 被替换、取消时两个句柄均释放、扫描TTL/配置漂移、分类清单仍只包含用户选中项。

## W18-E：永久删除整个分类目录（默认不建议）

**状态：仅设计，默认暂缓。** 根移除、记账顺序、配置收尾均未冻结为一个明确合同；不纳入当前施工授权。

**源码证据。** 桌面 `image_sorter_folder_panel.py:802–835` 禁止内置分类后直接 rmtree，再在 `:837–850` 清顺序键；`image_sorter.py:2041–2095` 另同步 classified_target_folders。Web `image_sorter_plans.py:842` 动作集合只有 folder_archive / folder_clear，没有永久删除根；`:759` 清空说明明确保根。`image_sorter_workflow.js:1202–1203` 已有归档和保根清空。

**建议。** 默认继续保留现有归档/保根清空，不为追求矩阵全勾选添加此危险能力。若用户确实需要，另授权一个独立动作：预览完整目录树→明确不可恢复确认→一次执行→逐项回执，最后删除空分类根。不得把 folder_clear 的“保根”语义改掉。

**拟最小范围（仅供独立决定）。** `image_sorter_plans.py` 新 folder_delete 计划/回执；`media_tree_delete.py::delete_all` 当前`:487–541`仅dispose清单成员，最后核空与根身份，不dispose根，需另加已钉住根的独立终步移除合同，保留现clear保根默认；`webui_image_sorter.py` / L2 service/app仅需要时薄接；JS/guide。原生树模块已有`dispose`，不能据此称根移除已有公开合同。排序 owner 和 classified_target_folders 的清理必须另作为收尾合同，不能宣称文件删除与多份配置原子提交。

**影响。** 永久删除根及所有内容，既有目录身份、保存顺序、快捷目标和 classified 列表会变化；不支持撤销、不自动重放。是否先记 MD5 不能从桌面 rmtree 推断为已有语义：建议保留现有清空先记账的安全顺序，但这会扩大处理规则，必须在此授权单元明确选择。部分/取消/新文件出现可导致根保留；回执必须报告，不能强追删新增内容。W18属于八核心保护区外；排序/配置共享owner若扩展仍有上述核心间接风险，不涉及OrganizePage本身。

**隔离验收。** 仅虚构 NTFS 分类树；内置/工作根/源根/配置/缓存范围拒绝，成员变化零执行、清理根失败、取消/部分/未知、只删除已审清单、不跨重解析点；配置收尾失败不伪装整个事务成功。

## W20-A：跨进程断点恢复；不是进程内继续按钮

**状态：仅设计。** 先固定一个平台的游标/页幂等合同、持久预算计数与断点存储合同；不得以批准本段为由修改整个平台 parser。设计/材料待核，不纳入当前施工授权。

**源码证据。** `account_collection_runtime.py:110–123` capability 明确 budget_resume/download_resume=False；`:454–529` 重新验证请求，采集用 persist 批次入库后 read_by_keys，回执 resumable=False/restartable=True。`account_collection.py:192–199` 公开 collect_accounts 只接 checkpoint callable；`:382–400` 调 parser.fetch_user_posts，返回 list；`:476` 取消可保留已取回部分。`webui/services/info_accounts.py:16–17,40–55` 控制器保存在进程内 dict。平台内部实际有游标：`platforms/douyin.py:626–696` max_cursor、`platforms/bilibili.py:798–799` offset/has_more、`platforms/acfun.py:403–468` pcursor；它们不是可跨进程继续的公共合同。

**现状 → 建议流程。** 现在重启服务后只能新采，不能保证比原10000条预算推进更旧内容；建议每个平台先交付一页结果/next_cursor/终止原因/账号来源证明的公开分页合同。一个页批入库并回读后才持久保存下一页断点。重启列出可恢复任务，用户确认账号/范围未变后继续；未知页提交先按稳定作品ID核对，不能自动重复下载。

**分类与最小范围。** 这是“新 L3 恢复用例 + L4 平台分页合同 + L5 检查点存储”，确实改变处理逻辑。不能给六个平台一个假通用游标。建议先只做一个平台（例如现有有严格HTTP页结构的抖音），最小 `account_collection.py` / `account_collection_runtime.py`、该平台 parser 及它实际使用的分页 provider（抖音为 `platforms/douyin.py` / `douyin_posts_http.py`），新增 Qt-free `toolbox/collection_checkpoint_store.py`（建议路径，需原生受控读写），L2 `services/info_accounts.py` / `static/info_accounts.js` / app routes与guide。接入其它平台逐个授权、不能默认修改所有 parser。既有桌面不切到新恢复用例。

**影响。** 新增非凭据检查点文件/数据库，保存平台/账号稳定身份、范围、已确认页与next cursor，绝不保存Cookie/令牌或把带凭据URL作为游标。分页、入库、取消边界和重启行为改变；收集结果与断点不能假称跨文件原子事务，需幂等页ID和读回。失败不自动推进cursor；账号/范围/版本变化拒绝恢复。已有增量、日期、限流和去重保留。现有条数上限10000和采集时间30分钟应按同一恢复任务累计继承，重启/暂停/重试均不能归零；条数、已消耗请求/字节等计数在发起下一页前持久化保守预留，未知页不退回预留。进程 monotonic 时间戳不能跨重启复用；拟持久化累计已消耗时长并在崩溃未确认区间保守扣除，另用不延长的绝对到期时间，检测时钟回拨/记录不可信则拒绝恢复，不能重新给30分钟。精确计时及崩溃扣除格式尚待设计冻结，因此本项仅设计。`download_resume=False` 保持，跨进程继续不自动恢复下载，也不补发前次未知下载；用户另起明确下载时使用独立受控计划，并不得绕过原累计下载预算/期限。涉及账号/平台数据层，无核心八模块算法直接影响；若复用共享文件/任务组件需证明不改变其其它调用者。

**隔离验收。** 虚构分页provider与临时库，逐个注入“入库前崩溃/入库后断点前崩溃/断点写后响应丢失”、游标重复/到期/结构变更、账号变更、版本不兼容、损坏存储/锁/链接、暂停/取消恢复；核无重复发布、无跳页、无凭据持久化。真实平台稳定游标/穷尽仍必须另验，不能仅mock通过宣称。

## W20-B：平台历史穷尽

**状态：缺材料。** 缺逐平台经核实的终止字段、完整页链及范围证据；不纳入当前施工授权。

`account_collection_runtime.py:528` 明确 `platform_exhaustion_verified=False`；`account_collection.py:277` 起将count=0转大请求数但仍受max_items。小红书 `platforms/xiaohongshu.py:234` 当前来源不是完整分页历史合同。建议保持该限制，W20-A交付后也只有平台明确终止标记+完整页链+范围证明的平台才可显示“本次范围已遍历”，不承诺“平台全部历史”。这一项属于平台契约与验收不足，不是UI遗漏。若要实施必须逐平台列接入范围，先不授权全平台“穷尽”。

## W21-A：B站 DASH 双流合并和对应画质

**状态：仅设计。** 双流选择/临时与最终总预算/媒体身份/发布与取消合同尚待固定；`media_download_http.py` 是否扩展未明确前只属设计候选。设计/材料待核，不纳入当前施工授权。

**源码证据。** `media_download_engine.py:44–57` dash_mux=False、parallel_files；`:134–161` 只允许最高/1080P/720P/480P，查询 fnval=0，仅durl，缺stream明确拒绝；`:259` 每段progressive单独输出。`download_ops.py:430–439,458–477,487–580` 是当前受控链；桌面 `gui_qt/pages/info_results.py:753` 使用legacy download_items_mixed，与当前Web用例不同。

**现状 → 建议流程。** 当前高画质或DASH-only拒绝；建议从相同作品/cid的受控播放接口选明确video/audio轨，下载两条受控源并校验，受控本地FFmpeg以stream copy合并到临时产物，再验格式/轨道/大小后无覆盖发布。指定画质不满足仍拒绝；“最高”明确按本次可用DASH档选取，不拿progressive结果冒充。

**分类与拟最小范围。** 新 L3编排/媒体下载引擎合同 + subprocess/媒体输出规则，确实改变处理逻辑；`media_download_engine.py`、`download_ops.py` 返回能力和回执、新增 `toolbox/media_download_mux.py`（建议L3 owner）；只有现有HTTP方法不足时另列`media_download_http.py`局部扩充。已有 `src/toolbox/media_process.py:33–73` 的 `media_command/run_media`可处理多个本地`-i`，并固定协议、媒体EXE持有与subprocess控制，优先原样复用，不默认修改共享执行器。L2 collected/自动下载 capability会受影响，前端只显示真能力；guide同步。无需改桌面legacy链。

**确有旧实现，但不能直接绕接。** `src/bilibili_download.py:59–81`已有DASH请求，`:84–103`选轨，`:219–318`下载后用`run_media -c copy`合并；其中目标档缺失会回退最高（`:89–91`），且使用独立临时目录及`os.replace`发布。直接调用会改变当前“不静默降档/原生no-clobber/统一预算”合同；可以复用规则和共享执行器，不能把legacy整条链换进当前Web用例。

**影响。** 两输入+临时合并+最终文件增加本次磁盘/流量/CPU和进程；音画轨选择、最终文件数量、编码容器和最高档口径改变。取消必须停止自建受控子进程并核实退出，失败清本次临时产物、保留此前已发布文件；禁止shell/下载外部工具/真实实例。预算覆盖双流、临时/最终增长和合并输出；不因重试重置。会间接使用核心“视频操作/音频提取/命名投稿”共用FFmpeg来源和subprocess组件，但不修改那些模块算法。

**隔离验收。** 假playurl完整/缺轨/错cid/错档，生成的双轨假视频，受控工具路径/启动spy与独立进程取消、音画长度差/损坏/超限、合并前后失败、已有同名目标、不可信CDN、身份变化、日志泄露；验现有progressive和微博分支保持。真实平台/编码和frozen另验。

## W21-B：抖音/小红书/快手过期直链和画质刷新

**状态：缺材料。** 缺逐平台经核实的画质/媒体身份响应合同及实际 provider 的逐函数范围；不能批准笼统“复用API”。设计/材料待核，不纳入当前施工授权。

**源码证据。** `media_download_engine.py:54–56` 三平台refresh=False，`:267–280` 微博已有受控detail刷新，其它指定画质仍拒绝。`download_ops.py:141,163,196` 有legacy刷新，但会调用 parse_video/parser.parse 并原位改VideoInfo；`:380–408` 旧混合链自行刷新后下载，不能直接从L2绕接。

**现状 → 建议流程。** 当前可信存量直链有效时可下，过期或指定画质未核实则明确限制；建议逐个平台、按服务器记录稳定作品ID重新查询该平台既有provider，校验作品/作者/媒体类型后冻结公开媒体计划，再交当前受控下载。禁止把浏览器提交的任意页面URL作为回退。小红书若必须依赖短效访问参数，则只在provider内使用可信记录私有字段，不回给浏览器/日志。

**分类与最小范围。** 新 L3平台下载刷新适配 + 必要 L4 provider安全合同；优先每平台独立单元。`media_download_engine.py::plan` 与新增对应平台refresh helper（建议 `toolbox/media_download_refresh.py` 或按平台分文件）、`download_ops.py::download_capabilities`（如非自动转发）及guide；只列真实被调用的 provider（抖音 multi_downloader / parser，小红书 platforms/xiaohongshu，快手 platforms/kuaishou）和其HTTP依赖待进一步逐函数清单，不能现在笼统授权整个provider或把未知契约当实现承诺。当前静态证据足够确认缺口，不足确认每个平台现有响应能可靠映射所有画质。

**影响。** 增加平台请求，改变取链接/画质/媒体类型时点。旧函数原位回填不能不经审查照搬；建议新计划副本不回写历史采集记录。账号变化、平台结构变化、未知档位/过期仍拒绝；失败不自动回退低画质、不吞异常后假成功，不自动无限刷新。自动下载与结果下载共用，W20也受影响。与核心八模块无直接算法变更。

**隔离验收。** 每个平台虚构响应，ID错配、作品删除/权限、图集背景音不是视频、画质不存在、URL到期/重定向/错CDN、身份变化、取消/预算/日志；核原记录不被改写，未知契约保持unsupported。真实平台响应合同尚待独立证据，不能仅mock解除不支持。

**另一个已证实差异，建议暂缓。** 桌面 `info_results.py:276–277` 宣告单文件分段；`media_downloader.py:187,212,322–374` 有Range/半截续传。当前受控下载 `media_download_engine.py:48–49,368` 与 `download_ops.py:439,575` 明确single_file_segments/resume=False。这不在现矩阵W21主残项的完整承诺中，若用户追求完全一致须单独列范围；不能把threads开大即称同步。实现会改变远端请求并发、临时文件、续传证明/ETag与取消恢复语义，建议保留现状。

## W22-A：首次完整评论会话（不改原始文件保存范围）

**状态：仅设计。** 私有完整结果交付与最终任务成功来源证明尚需设计冻结，拟配额也须单独决定。候选范围明确为 `webui_collect_tools.py::comments_run` 的私有结果交付、`comments_result_operations.py` 的 live 来源与共用配额、`webui/services/artifacts.py` 的暂存/完成/close 接线、`webui/app.py` 的 live 薄路由、`static/video_comments.js` 和 Web collection-tools guide；不新增平台请求、不改 parser、raw writer 或 PNG 渲染算法。不包含“必要时抽取其它共享 helper”的开放范围；设计/材料待核，不纳入当前施工授权。

**源码证据。** 桌面 `gui_qt/pages/video_comments.py:448–452` 保存完整comments到self.videos，`:494` 可反复筛；Web `webui_collect_tools.py:343–349` 有完整本次comments，但`:381–398` 最终DTO只有视频计数/产物，没有会话句柄。`CommentsResultOperations.open_saved:469–498` 只能 rel→saved_subset；`video_comments.js:450–452` 也强制该scope。

**现状 → 建议流程。** 当前必须首次抓取时筛选/导出，再从已保存子集复筛；建议抓取成功建立有界、按服务器持有原始结果的短期会话，用户可在同会话切视频/筛选/跨页选择/导出而不用重新抓取。保留当前raw/PNG首次保存行为；会话导出使用现有格式与受控writer，来源明确标“本次抓取结果”，不称平台完整评论。

**分类与最小范围。** 新 L3数据集/身份/生命周期合同 + L2接线。建议在现 `CommentsResultOperations` owner 中新增 live 来源注册与明确 `source_kind=live_request`，保留 `open_saved` 的 `saved_subset` 语义；复用其规范化/筛选/导出，不伪造comments.json，也不另建第二套可各自占32MiB的池。`comments_run` 只向服务端私有收集器交付完整本次结果，原筛选、导出及调用次序保持；私有收集器先暂存，输出 finish 和原任务成功判定均核实后才使会话可查询，并绑定原 job/request/视频稳定ID。最终公共DTO/任务成功判定失败、取消或未知时不公开可用句柄，销毁本次暂存；活动或未知导出仍按原 job_probe 确认后释放。不得把全部raw评论直接放入Job公共DTO或浏览器localStorage。若这五代码路径不能满足来源证明，先报告设计缺口，不能自行扩大。

**拟默认与硬上限（均未实现，需随本单元批准）。** 同一服务端 owner 的 live + saved 合计最多4个数据集、32MiB计入内存；单数据集最多16MiB，按真实保留对象、规范化副本、索引与预留开销计入，预留不足直接不建会话，4是数量上限而非保证可同时容纳4份16MiB。live沿用现作者请求后端最多20个视频的边界，不把当前页面1–10偷偷改大；所有视频合计最多2000条评论、50000节点、深度20，不是每视频各给一份额度。会话自成功发布起600秒固定TTL、不滑动续期；分页默认50条、最大100条；导出意图60秒。JSON/TXT各最多2MiB；PNG最多1000条、16页、单页32MiB、总128MiB；同一次导出最多18个文件/132MiB。以上分别复用现 `comments_result_operations.py:28–42` 与当前导出服务上限，不放宽既有 saved 限额。

**超限结果。** 2000条/内存/节点等任一超限时不截断后伪称“完整会话”，只不给 live 句柄并清本次 live 暂存；原首次抓取/筛选/已有导出按原合同完成并回执，不能为开会话重抓、放宽限额或自动再次导出。用户仍可从已保存产物打开 saved_subset。失败/取消的部分抓取不发布普通 live 成功会话；若未来要展示部分会话，须另列设计和授权。

**影响。** 本次额外内存、TTL/计数/节点/字节配额和导出身份。无新抓取次数、无修改平台parser、无默认额外保存。full session成功后才能公开句柄；抓取取消/失败保留还是销毁已取部分必须明确，建议不把未核实完整抓取发布为普通成功，会话部分状态单列。关闭/重启会话失效；活动/未知导出仍占配额，不能浏览器关闭就释放底层。保留已发布文件，不自动重抓或重导。无核心八模块直接影响。

**隔离验收。** 三平台虚构comments，抓取1次后两轮相反筛选可恢复被初筛排除的行、多视频隔离/跨页选择、原filtered raw字节和调用次数不变、超限/TTL/重复句柄/取消/未知导出/close、输出保护及PNG预算、live/saved来源不可混用。

## W22-B：把“保存原始数据”改为保存首次抓取全量（单独选择）

**状态：仅设计。** 原始数据全量范围、首次导出与部分失败回执的用户选择需先冻结；候选为 `webui_collect_tools.py::comments_run`、`static/video_comments.js` 与 Web collection-tools guide 三路径，现 L2传递回执不需要变更。下文仅供评估语义变化；不纳入当前施工授权，不能顺带修改底层writer或其它结果映射。

**源码证据。** Web `webui_collect_tools.py:355–359` 传 `filtered` 给save_raw；桌面 `video_comments.py:620` 传 `v['comments']`。现有saved_subset说明准确，不能静默声称两端一致。

**现状 → 可选流程。** 如果用户希望与桌面一致，“保存原始数据”保存本次抓到的全部评论，PNG仍按当前筛选；成功回执分开列raw_saved与PNG筛选数。旧JSON仍标saved_subset，不能倒推补回以前未保存的评论。

**分类与最小范围。** 真实改变原导出处理语义；最小 `webui_collect_tools.py::comments_run`、`static/video_comments.js` 文案/计数、Web collection-tools guide。不改底层save_raw、评论HTTP或PNG渲染算法。

**影响。** 保存更多文本/图片，可能原filtered能过预算而full超过2MiB/256引用/64MiB图片；文本/引用结构可先检查，但实际图片字节和PNG渲染体积只能在处理时继续核实。现流程逐视频取数与发布，后续视频或PNG超限可能发生在此前视频已产出raw/PNG之后，不能承诺整批在任何写入前拒绝或原子回滚。应报告准确失败阶段、已发布文件与未完成部分，保留已完成副作用，清理本次拥有的未发布临时文件，不自动撤销、补拉或重试；不能为补全放宽安全预算。raw可能包含用户本来通过筛选排除的公开评论，虽经现有敏感过滤也必须明确选择。不覆盖旧产物。此项与A独立：A不必改变raw范围，B单独做也不等于有完整内存会话。

**隔离验收。** 初筛只剩1条但full多条，raw全量/PNG子集计数，空筛raw仍可保存；文本/引用预检拒绝、图片传输中超限、后视频失败、raw已发后PNG失败，逐一核已发布/未完成/临时清理回执与无自动回滚；取消、legacy saved JSON复筛兼容。

## W22-C：B站收藏集关键词搜索（只读，独立于活动下载）

**状态：仅设计。** 已确认旧API存在，但新窄L4的endpoint/响应字段、请求/体积/总时长配额、身份lease与游客回退合同尚未冻结；不应列为现成可施工薄接。设计/材料待核，不纳入当前施工授权。

**源码证据。** `bili/api.py:162` 已有garb_search。桌面 `bili_garb.py:217–286` 最多3页搜索、properties.type与dlc_act_id、去重、跳转。Web `webui_bili_tools.py:74` 只有emote_search，`:206` 仅garb_download；`webui/app.py:523–533` 只有表情搜索/装扮下载路由；`static/app.js:777` 的B站卡没有收藏集搜索。

**现状 → 建议流程。** 在B站资源选“装扮/收藏集搜索”，关键词查询现有API，经服务器构造有界结果表；装扮结果可填回已有item_id入口，收藏集结果可先显示活动ID/类型，未交付D时不承诺活动资源可下载。

**分类与最小范围。** 新 Qt-free L3查询合同，L2不得直接调L4 bili.api。最小 `webui_bili_tools.py` 新公开garb_search（或独立L3 facade）；新增窄`src/bili/collection_api.py`（建议L4路径）仅复用该固定endpoint/params和响应字段，提供有界读取/精确主机与重定向/身份/取消/总预算，保留原`api_get`及其它调用者行为；`services/artifacts.py` / `webui/app.py` 薄接，`static/app.js` 搜索UI，bili-resources/Web collection guide。

**已证实底层缺口。** `src/bili/api.py:63–81`创建`httpx.Client(follow_redirects=True)`并在必要时游客转登录；`:104–108`直接`client.get/r.json()`，当前方法无可传的体积预算/取消/身份lease。上层限结果数不能限制这次已发生的响应读取。新接口不能直接调用它后宣称底层门禁已满足；建议只为新收藏集功能增加窄L4入口，避免广改现有共享API。新入口需保留原游客优先和已授权统一认证语义；不得刷新、迁移、写真实Cookie。

**影响。** 新增平台只读请求，不写磁盘、不触发购买/抽卡/账号更改。结果排序/分页/去重必须复刻桌面口径；活动跳转必须使用dlc_act_id，不能误把商城item_id当act_id；失败无自动无限翻页。无核心八模块影响。

**隔离验收。** 虚构3页、重复jump_link与ID、空/混合type、错误/超长/敏感输出、活动ID与商品ID不同、迟到响应不污染新搜索；核无下载/写入、API次数上限。平台真实契约未验须如实保留。

## W22-D：B站收藏集活动资源、识别与选择下载

**状态：仅设计。** 逐卡池聚合和受控选择/传输合同、视频配额与桌面包装精确范围尚待冻结；下列新文件仅是设计候选。设计/材料待核，不纳入当前施工授权。

**源码证据。** `bili/api.py:174–185` 已有act_basic/asset_bag/lottery_home_detail；桌面 `bili_garb.py:36–155` lottery_files不是真纯函数，`:92–96` 内部还逐卡池调API；`:444–477` 合并asset_bag隐藏卡池再组文件；`:344–380` 装扮失败可尝试act识别。共享 `bili_assets.py:74,203,249` 只有suit/space/room文件清单，没有活动完整公开用例。Web `webui_bili_tools.py:193–235` 只能识item_id/space/suit并全装扮下载，缺act类型/活动清单/结果生命周期。

**现状 → 建议流程。** 用户输入活动ID/官方链接或C选中活动→后台只读加载基础/隐藏卡池/各卡池详情→服务器持有资源清单，显示来源与完成/部分失败→用户勾选图片/视频后确认下载。本批新活动流程与原装扮下载分开，不能把无资源的item_id自动改送任意接口。活动识别是只读查询，绝不执行购买/抽卡/兑换。

**分类与最小范围。** 新 L3聚合/服务器选择/受控下载合同；新 `toolbox/bili_collection_workflow.py`（建议路径），`bili_assets.py` 增加接收已抓详情的纯活动文件清单，`gui_qt/pages/bili_garb.py::lottery_files`改为保留原取数/异常次序的薄包装后委托共享枚举，明确保证原资源/顺序/镜像优先完全相同，而不是直接import Qt函数。L4使用C拟新增的`bili/collection_api.py`固定活动三个接口；`bili/links.py`仅复用解析纯函数。新`toolbox/bili_collection_download.py`（建议路径）负责有界媒体传输/输出，优先复用现受控HTTP/原生writer原语，不能复用legacy DownloadTask假称已有控制。L2 artifacts/app/app.js+guide。视频不能沿用仅图片的room/emoji ZIP验收，须独立媒体类型/字节/取消/输出证据。

**已证实不能直接拿旧下载器接线。** `bili/download.py:41–63`允许自动重定向、无累计字节限额、直接`open(.part, wb)`与`os.replace`；`:82–145`stop仅在提交future前观察，已在途单文件没有stop检查。安全接入新活动下载需新窄合同；不借此改原装扮/表情/桌面下载器。

**影响。** 增加基础+资产包+逐卡池请求，下载大量图片和视频；输出路径/重名策略、镜像优先与部分失败必须明确。保留桌面规则的资源名称与去重顺序，同时对Web路径做受控投影，不能把API提供的path/URL直接当写路径。取消/失败保留已发布、清本次临时，未知任务只查询；不自动重新取清单后重发下载。与命名投稿无关联，避免因为“B站”触碰其核心。

**隔离验收。** 虚构act/bag/lotteries涵盖隐藏卡池、卡图/视频/镜像/兑换展示图/勋章/动画/权益/UP头像，完整清单与桌面对照；item_id/act_id区分、未知字段/空部分失败、资源总量/字节/路径/网络预算、非图片视频类型与魔数、取消/重复提交/未知状态/close，原garb/emote/up入口回归。真实平台、完整app/frozen不包含在mock验收结论。

## 建议给用户的授权拆分顺序

| 单元 | 当前判定 | 可供单独批准的施工边界 / 先完成事项 |
| --- | --- | --- |
| W18-A 目录顺序 | 仅设计 | 先冻folder_order文档事务、桌面并发写与key迁移；不批准共享owner修改 |
| W18-B 来源层级 | 可施工，待批准 | scan只读DTO、workflow JS/CSS、Web media-sorter guide四路径 |
| W18-C 自动播放 | 仅设计 | 先定同源设置/会话启用策略；读原值、缺键False、先会话确认、显式保存才写配置 |
| W18-D 图片/MOV关联 | 仅设计 | 先冻双源身份/持有/释放合同与准确共享函数 |
| W18-E 永久删根 | 仅设计，默认暂缓 | 先单独决定根移除、记账及配置收尾语义 |
| W20-A 持久恢复 | 仅设计 | 单平台页合同、崩溃幂等、跨重启累计条数/时长与存储格式 |
| W20-B 历史穷尽 | 缺材料 | 平台终止字段、完整页链、范围证明 |
| W21-A DASH | 仅设计 | 双轨身份、明确画质、临时/最终累计预算、取消与发布合同 |
| W21-B 其它平台刷新 | 缺材料 | 逐平台画质/身份结构与真实provider函数清单 |
| W22-A 首次评论会话 | 仅设计 | 先冻私有交付/成功来源合同；live/saved共池与上述配额为建议待定，不改raw范围 |
| W22-B 全量raw | 仅设计 | 先定范围与部分失败回执；候选三路径，明确会产生部分已发布产物 |
| W22-C 收藏集搜索 | 仅设计 | 先冻窄L4与额度/身份/回退合同，旧api_get不能直接作安全底层 |
| W22-D 活动选择下载 | 仅设计 | 先冻聚合、服务器选择、图片/视频传输预算及桌面包装范围 |

本审查共13个独立决定：1个“可施工、待单独批准”，10个“仅设计”，2个“缺材料”。“仅设计/缺材料”不属于当前施工授权。另有桌面Range分段/半截续传差异单独记录为默认暂缓，不混入这13项计数。

1. 如需先完成只读展示，优先批准 W18-B；W22-C 虽是只读查询，也需先补齐窄L4合同，不能因只读跳过底层门禁。
2. W18-C 先确定两方案和会话启用策略，不能把当前已保存 True 重置为 False，也不能进入页面就自动保存；此时仅设计。
3. W22-A 与 W22-B 先分别冻结设计；会话不隐含全量raw，全量raw也不意味着已交付完整会话，目前均不列可施工。
4. 其它项先完成表中明确设计/材料，再向用户给出冻结后的逐文件施工范围；不能用本设计候选笼统覆盖后续共享文件修改。

## 验收边界

本轮没有实施、没有运行任何测试；以上是未来授权后可执行的隔离计划。必须用程序副本、独立config/download/logs/端口、虚构账号及平台响应；无需也不得复制真实Cookie或登录存储。每单元分“L3合同/HTTP薄接/实际浏览器”三层记录；只读静态复核不冒充浏览器或真实平台通过。修改共享owner前再核最新SHA与writer，单文件串行，日报/Git由root统一协调。
