# WebUI API 接口参考（现状基线）

> 更新时间：2026-12-04（北京时间）
> 适用代码：src/toolbox/webui/
> 文档性质：现有 WebUI HTTP 接口的统一目录与调用约定；尚未承诺为对外稳定 API，也不代表所有接口都适合直接开放到公网。

## 1. 当前结论

软件已经有一个独立的、与 Qt 解耦的 HTTP WebUI 服务。路由集中装配在 src/toolbox/webui/app.py，底层服务、鉴权、会话、TLS、请求限制和响应过滤在 src/toolbox/webui/server.py。本文件把这些现有能力整理成一个统一入口，供后续 API 层冻结范围、设计版本和生成 OpenAPI 规范。

当前路由仍是未版本化的 /api/...，请求体和响应 DTO 主要由服务实现约束，尚未有完整的机器可读 schema。因此本目录可用于现状盘点和联调，不能直接当作长期兼容承诺。

## 2. 连接与安全约定

| 项目 | 当前行为 |
| --- | --- |
| 默认服务 | python main.py --webui --webui-port 8765；默认监听 127.0.0.1。实际端口以启动参数和设置页返回为准。 |
| 回环 HTTP | 明文 HTTP 只允许回环 Host；不能用 Forwarded / X-Forwarded-* 头伪造远程 HTTPS。 |
| 非回环访问 | 必须使用原生 TLS；服务端要求 TLS 1.2+ 的证书配置，不能通过关闭证书校验绕过。 |
| 主令牌 | 通过 X-WebUI-Token 请求头传递。查询参数 token 是兼容旧地址的方式，后续公共 API 不建议继续使用。 |
| 短期会话 | POST /api/auth/login 用主令牌换取内存会话票据，默认有效期 12 小时，服务重启失效。 |
| 登出 | POST /api/auth/logout 撤销当前会话票据。 |
| POST 来源校验 | 带 Origin 的 POST 必须与当前服务的 scheme 和 Host 完全一致；无 Origin 的调用仍需完成令牌鉴权。 |
| 健康检查 | GET /api/health 可在未鉴权时返回基础健康状态；带 X-WebUI-Ready 时用于启动就绪挑战。 |

### 鉴权示例

请求头方式：

    GET /api/dashboard/overview HTTP/1.1
    Host: 127.0.0.1:8765
    X-WebUI-Token: <主令牌>

登录换取短期票据：

    POST /api/auth/login HTTP/1.1
    Host: 127.0.0.1:8765
    Content-Type: application/json
    Origin: http://127.0.0.1:8765

    {"token":"<token>"}

成功响应形态为 {"ticket":"<短期票据>","expires_in":43200}；票据只保存在内存中，不写入配置文件。

## 3. 通用请求与响应

- GET 接口使用查询参数；POST 接口通常使用 JSON 请求体。字段名、值域和业务语义以对应 service / 用例实现为准。
- 默认请求体上限为 2 MiB；个别导入接口在路由注册处提高了上限。JSON 深度、结构分隔符、并发连接数和请求读取时间均有限制。
- 普通成功结果返回 JSON DTO。文件、图片、视频流和导出结果可能返回附件或字节流，不能假设所有接口都返回 JSON。
- AttachmentResponse 的内容及隐私过滤结果均须为精确 bytes，最多 128 MiB；响应头与正文按最多 64 KiB 分块完整写入，HEAD 返回相同长度头且不写正文。发送沿用 15 秒单次 socket 超时与 180 秒整次期限，短写、超时或断连后关闭本次连接，不追加第二份错误响应；结束时恢复原超时并收尾本次定时器。这些限制不代替各生成器的内存、磁盘及内容验收，也不承诺硬抢占任意不合作的原生 I/O。
- 经过共用 JSON 出口的业务 DTO 会移除结构化敏感字段并过滤已知凭据样式及进程内已登记敏感串；单字段最多 2 MiB、整份响应最多 8 MiB。最终序列化后再次检查，敏感串若经 JSON 转义、分隔符或文本检查视图重新组合出现，将在发送响应头前返回固定错误。登录接口签发的短期票据保留其明确例外，业务 DTO 不能借同名字段绕过检查。该出口不代替附件、图片像素、原生输出或每个生产者的验收，也不保证识别未知、无标签或任意编码的秘密。
- 错误通常返回对应 HTTP 状态码和 {"error":"面向用户的错误信息"}；错误文本不应包含令牌、Cookie、Authorization 头、签名 URL 或本地敏感路径。
- 长任务通常先返回 {"job":"<12位小写十六进制ID>"}，再通过任务接口查询状态、下载产物或取消任务。

### 长任务接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | /api/jobs/{job_id} | 查询任务公开状态、进度、日志摘要和产物信息。 |
| GET | /api/jobs/{job_id}/download | 下载已登记的任务产物；任务未完成、取消或产物不存在时拒绝。 |
| POST | /api/jobs/{job_id}/cancel | 请求取消仍在运行的任务。取消是协作式的，不能当作立即终止底层 I/O 的保证。 |

2026-12-02 补充：`record_repair` 下载使用本次原生写入器签发的身份、长度和完整 SHA-256 回执，发送响应头前校验，发送全程持有同一只读文件与祖先目录保护；不再按返回路径重新打开。最多并发 4 个、单任务 2 个，每次预校验与发送共用 60 秒期限。活动下载延后剪枝、容量淘汰及关闭清理；服务关闭撤销下载，严格收尾后才释放计数，收尾不明保留归属。校验失败返回固定错误，响应头开始后的短读、超期、断连等仅中断连接，不追加第二份 JSON。其它任务仍沿用既有文件响应，JSON 下载继续通过共用隐私出口。此保护不等于原生阻塞 I/O 硬抢占，也不承诺写入器关闭后的静态存放期禁止变化。

## 4. 路由索引

下表由当前 app.py 的路由注册静态整理，并补充了服务端直接处理的认证路由和循环注册的动态路由。app.py 后续增删接口时，应在同一提交中更新本节。

<!-- ROUTE_INDEX_START -->
当前索引包含 384 条路由记录或路由族。动态路由族已合并展示，实际接口数量随 app.py 的注册变化而变化。2026-12-04 的独立静态清单展开为 430 个唯一 method/path。展示记录数与展开接口数采用不同口径，均不代表业务验收通过数。

### 账号配置（account-config）

| 方法 | 路径 |
| --- | --- |
| POST | /api/account-config/account-groups |
| POST | /api/account-config/add |
| POST | /api/account-config/apply |
| POST | /api/account-config/auto-name |
| POST | /api/account-config/group-delete |
| POST | /api/account-config/group-move |
| POST | /api/account-config/group-save |
| POST | /api/account-config/module |
| POST | /api/account-config/move |
| GET | /api/account-config/overview |
| POST | /api/account-config/parse-room |
| POST | /api/account-config/plan |
| POST | /api/account-config/search |
| POST | /api/account-config/update |

`parse-room` 是只读草稿提取：请求严格为 `{id,revision,text}`，revision 必须匹配完整账号存储快照；空 text 只使用当前账号已保存的主页。响应严格为 `{version:1,ok,status,id,revision,room,source,reason}`，仅成功时 room 非空；不回显原链接，不联网、不保存、不启用绑定。明确直播间长链接和快手主页复用既有纯解析器；短链接及需要联网转换的主页返回明确不支持。随后 `plan(operation=live)` 绑定规范化 `{id,room,enabled}`，`apply` 不重新解析，客户端须读回核对；部分或未知结果不得自动重放。认证、完整归属、现有监控及房间冲突保护继续生效。本次也补录该组原已注册的 plan/apply/search/auto-name 四条目录项，目录记录数不等同于全应用验收数。

### 资产库（assets）

| 方法 | 路径 |
| --- | --- |
| POST | /api/assets/db/delete |
| GET | /api/assets/db/rows |
| GET | /api/assets/db/tables |
| POST | /api/assets/download |
| GET | /api/assets/entries |
| GET | /api/assets/entries-status |
| POST | /api/assets/entries/refresh |
| GET | /api/assets/entry |
| GET | /api/assets/local/groups |
| GET | /api/assets/local/preview |
| POST | /api/assets/local/scan |
| GET | /api/assets/local/stat |
| GET | /api/assets/local/thumb |
| POST | /api/assets/no-dl |
| GET | /api/assets/offline/events |
| POST | /api/assets/offline/search |
| GET | /api/assets/summary |

### 认证（auth）

| 方法 | 路径 |
| --- | --- |
| POST | /api/auth/login |
| POST | /api/auth/logout |

### 证书（certificates）

| 方法 | 路径 |
| --- | --- |
| POST | /api/certificates/evidence/cancel |
| POST | /api/certificates/evidence/export |
| POST | /api/certificates/evidence/prepare |
| GET | /api/certificates/evidence/progress |
| GET | /api/certificates/history |

### 采集结果（collected）

| 方法 | 路径 |
| --- | --- |
| POST | /api/collected/clear |
| POST | /api/collected/delete |
| POST | /api/collected/download |
| POST | /api/collected/export |
| GET | /api/collected/items |
| GET | /api/collected/keys |
| GET | /api/collected/overview |

### 封面（cover）

| 方法 | 路径 |
| --- | --- |
| POST | /api/cover/backfill/apply |
| POST | /api/cover/backfill/preview |
| GET | /api/cover/backfill/status |
| POST | /api/cover/generate |
| GET | /api/cover/overview |
| POST | /api/cover/preview |

### 工作台（dashboard）

| 方法 | 路径 |
| --- | --- |
| GET | /api/dashboard/overview |

### 倒数日（day-counter）

| 方法 | 路径 |
| --- | --- |
| GET | /api/day-counter/events |
| POST | /api/day-counter/events/batch/preview |
| POST | /api/day-counter/events/batch/append |
| POST | /api/day-counter/events/save |
| POST | /api/day-counter/events/pin |
| POST | /api/day-counter/events/delete |

列表返回事件 id、title、date、note、pinned 和相对服务端本地日期计算的有符号 days_left。保存请求需提供 title 与 date，可选 note、pinned 和编辑时的 id；事件名称最多 80 字符、备注最多 500 字符。置顶只接受 {id,pinned}，删除只接受 {id}，额外字段拒绝。写入经共享 toolbox.day_counter 用例完成，与桌面端共用本机数据。保存请求体上限 64 KiB，置顶和删除各为 16 KiB。所有路由沿用 WebUI 令牌 / 会话鉴权；POST 同时校验 Origin。删除前的确认由页面执行，HTTP 接口本身不提供独立确认票据。

两个批量接口均要求鉴权、POST 来源校验与 JSON 对象，拒绝额外字段，请求体各限 2 MiB。两端使用同一份[录入规则](day-counter.md#批量录入)。

- `batch/preview` 只接收 `{text}`。只读返回 `rows`（原文行号 line、状态 new / duplicate / error、提示 message，合法行另含 title、date、note）、待新增数 new、跳过数 skipped、错误数 errors、阻塞原因 problem 和 preview_id。存在错误、超出容量或全部重复时，preview_id 为空。
- `batch/append` 接收预览原文 text、对应 preview_id 和布尔值 `confirmed: true`。在写入锁内重新校验输入、已有事件和容量，只追加新事件，成功返回 `{added, skipped}`。输入无效或预览失效返回 400，存储错误返回 409。结果不确定时先查列表，禁止自动重放。

### 抖音指数（douyin-index）

| 方法 | 路径 |
| --- | --- |
| GET | /api/douyin-index |
| POST | /api/douyin-index/fetch |
| GET | /api/douyin-index/report |
| GET | /api/douyin-index/history |
| POST | /api/douyin-index/search |

历史接口通过请求头 `X-WebUI-Token` 验证令牌或会话。查询参数只接受一个非空的 `name`，取自列表的 `reports[].name`。重复、空值、多余字段、路径和无效目录名均拒绝。只读取本地快照，不请求平台或写入资产。

响应含 `name`、`records`、已返回条数 `total`、读取范围标记 `truncated`、跳过文件数 `skipped`。按采集时间倒序最多返回 1,000 条。每条含采集时间 `fetched_at`、视频统计范围 `days`、数值 `values`、变化量 `changes`、前次采集时间 `previous_at`。同秒记录另有展示序号 `occurrence`。指标键为 `fans`、`likes`、`items`、`week_likes`、`week_fans`、`week_shares`、`week_comments`、`week_items`。缺值或无法比较时对应字段为 `null`。列表中 `history_only` 为真时仍可访问历史。

### 粉丝群（fangroups）

| 方法 | 路径 |
| --- | --- |
| GET | /api/fangroups |
| GET | /api/fangroups/avatar |
| GET | /api/fangroups/history |
| POST | /api/fangroups/query |

### 文件时间（file-time）

| 方法 | 路径 |
| --- | --- |
| GET | /api/file-time |
| POST | /api/file-time/apply |
| POST | /api/file-time/preview |
| POST | /api/file-time/status |

GET /api/file-time 返回本次服务的 service_id（32 位小写十六进制，重启失效）。preview 仍为只读预览；apply 改为异步任务，请求恰含 service_id、request_id（客户端新建的 32 位小写十六进制）、path、recursive、filter、mode、value、offset、confirmed=true。服务校验全部选项后提交，返回 found/state/job/snapshot；通过既有 jobs 查询与取消接口跟踪，取消保留已核对的逐项结果，不承诺撤回已写时间。

POST /api/file-time/status 只接受 service_id、request_id，查询原任务回执。相同编号和选项只返回原任务，编号绑定其它选项时拒绝；查询先于迟到提交时会封存该编号为未启动。服务内最多保留 128 个不淘汰的编号记录，同时只允许一项活动或待核查任务；容量满、服务变化、未知提交或不完整回执均拒绝再次执行，不能自动重发偏移。

页面只保存待核查编号，刷新后先查询原回执。旧编号与合法的新服务编号不同时，用户明确确认旧任务已停止并逐项核对文件当前时间后，页面再次确认服务编号未变化，才能清除本页旧编号并重新预览。默认取消；同服务未知任务、服务读取失败或编号无法清除时继续暂停。恢复不会提交旧任务或自动应用，不提供跨重启的执行日志或自动回滚保证。

### 健康检查（health）

| 方法 | 路径 |
| --- | --- |
| GET | /api/health |

### 媒体筛选（image-sorter）

GET /api/image-sorter 返回 rename_library_spec（21种同源占位符、显式默认模板、限额、valid/reason）及受控 settings.rename_templates/rename_tags；无效旧库仅返回受控空视图，不迁移存储。POST /api/image-sorter/settings 的词库patch必须且仅包含这两个字段，仍要求revision/confirmed并回读，不能混入普通设置或快捷键。POST /api/image-sorter/plan 的rename要求name与template_name二选一，可带最多32个已保存tags；服务器按当前已保存库与持柄来源元数据生成最终文件名，计划冻结版本、摘要和身份，execute继续复核。其它action拒绝模板及分类词字段。

GET /api/image-sorter 另返回 version=1 的 shortcut_spec（28动作、有效性、默认/已存映射、网页可执行/可编辑能力）；无效旧映射不回传原值且自定义模式停用。POST /api/image-sorter/settings 允许独立 patch.shortcuts，仍须 revision 与 confirmed=true，执行边界严格检查动作、1–4按键、类型、冲突及网页保留组合；play_or_keep 的存在性和值必须与原配置完全一致。设置变化使旧扫描和计划失效；保存后须GET回读核对，不自动重放未知保存。

根分类目标 DTO 的 semantic_key 由既有内置分类常量给出；嵌套或自定义目录没有根语义。网页固定保留/收藏键只使用唯一、完整且为根内置的对应目标，仍提交一次性分类计划并显式确认，不直接执行文件变更。

copy/move/delete计划可额外接受next_ref（空串表示本轮无指定下一项），必须属于同一原扫描已显示且不在本批处理范围内的成员。POST /api/image-sorter/scan可单独接受{after_plan_id}，不能混入任何查询覆盖；只对同一进程完整逐项verified/classified_recorded成功、未撤销且设置/源根/工作根未变的回执开放一次只读续扫。先消费资格并撤销旧scan，再完整观察，只返回原显示剩余成员的新refs、after_plan_id与fresh next_ref；未知/取消/部分/重放/过期均拒绝。页面取消意图、离页/重挂载或状态/回执故障不自动续扫，原回执保留，新写操作仍须新计划确认。

普通视频播放使用三个受控接口。`POST /api/image-sorter/playback/prepare` 的请求严格为 `{ref}`，返回 `{job}`；通过原任务查询 `kind=image_sorter_playback_prepare`，成功结果严格为 `{playback_id,size,content_type}`，不包含源路径或 URL。`playback_id` 为 64 位小写十六进制随机句柄，仅在本次服务持有的会话内有效。准备结果未知时只核对原任务，不重复 prepare；取消或错误终态也不能自行当作文件已经释放。

`GET /api/image-sorter/playback/file?playback_id=…` 继续使用现行 WebUI 鉴权与会话票据，只接受唯一、非空的 playback_id 及可选现行 token；未知或重复查询字段拒绝。无 Range 返回 200；单一合法 `bytes` Range 返回 206，范围无效、重复 Range 或多范围返回 416，仍先核验会话及当前源。`HEAD` 使用同一 URL、鉴权与源校验，按 HTTP 语义忽略 Range，返回完整 Content-Length，无正文。文件字节不经过 JSON DTO；失效或源校验失败时拒绝，不回退为路径读取。

`POST /api/image-sorter/playback/release` 的请求严格为 `{playback_id}`；只返回 `{released:true,state:"released"}` 或 `{released:false,state:"closing"}`。仅前者确认文件保护已经收尾，后者仍在收尾；请求失败或结果未知时只重新核对原会话，不重放文件操作。前端先暂停、清除媒体源并重新加载空源，再发 release。服务关闭会停止新会话并撤销本服务持有的会话，不能把关闭请求或超时等同于已经确认释放。

播放持续受扫描约五分钟有效期约束，每次后续校验或读取都会核对；过期不会即时撤回浏览器已缓冲字节。会话在没有活动读取约 30 秒后失效，计时不等同于 HTML 暂停事件；恢复失败须重新准备，原扫描失效时先重新扫描。LIVP 仍为首帧预览，本接口不转码，也不承诺所有 MIME 对应的媒体均可被浏览器解码。

| 方法 | 路径 |
| --- | --- |
| GET | /api/image-sorter |
| POST | /api/image-sorter/delete |
| POST | /api/image-sorter/duplicates |
| POST | /api/image-sorter/md5-filter |
| GET | /api/image-sorter/preview |
| POST | /api/image-sorter/playback/prepare |
| GET | /api/image-sorter/playback/file |
| HEAD | /api/image-sorter/playback/file |
| POST | /api/image-sorter/playback/release |
| POST | /api/image-sorter/rename |
| GET | /api/image-sorter/scan |
| POST | /api/image-sorter/transfer |

### 账号追踪（info-accounts）

| 方法 | 路径 |
| --- | --- |
| GET | /api/info-accounts |
| POST | /api/info-accounts/collect |
| POST | /api/info-accounts/parse |
| POST | /api/info-accounts/settings |

### 后台任务（jobs）

| 方法 | 路径 |
| --- | --- |
| GET | /api/jobs/{job_id} (12 lowercase hex characters) |
| POST | /api/jobs/{job_id}/cancel (12 lowercase hex characters) |
| GET | /api/jobs/{job_id}/download (12 lowercase hex characters) |

### 直播总结（livestream-summary）

| 方法 | 路径 |
| --- | --- |
| GET | /api/livestream-summary |
| GET | /api/livestream-summary/conversation |
| GET | /api/livestream-summary/conversations |
| GET | /api/livestream-summary/saved |

### 资料站（localwiki）

| 方法 | 路径 |
| --- | --- |
| GET | /api/localwiki |
| GET | /api/localwiki/analytics |
| GET | /api/localwiki/settings |

settings 只读返回两项公开端口设置（webwiki_backend_port / webwiki_site_port）、revision、固定根目录（统一导出目录下的「本地资料站」）、当前自有服务端口及待生效状态，不创建目录或探测健康。POST /api/tools/localwiki/settings 严格接受 {values,revision,confirmed:true}，values 仅为 webwiki_backend_port / webwiki_site_port；由原配置 owner 执行 CAS 合并及读回；资料站目录固定，旧配置中的 webwiki_dir 被忽略并在保存时清理。POST /api/tools/localwiki/build 严格接受 {revision,confirmed:true}。当前可信启动／构建材料未齐：网站、小程序及全部启动范围、独立构建和依赖构建的部署／重建均在副作用前拒绝；启动拒绝不创建任务，已捕获自有服务仍可停止。设置保存通过不等于执行链开放或整页验收。

analytics 是独立严格只读查询，只接受可选单个非空 scope=human/qualified/all；重复或未知字段拒绝，不调用旧 overview、不读取访问凭据、不建库。POST /api/tools/localwiki/collect 严格接受 {scope,mode,confirmed:true}，mode=today/date/recent7；date模式还须且仅可增加ISO date（北京时间今天至向前90天），recent7为昨天起七日。返回任务绑定口径、模式、日期顺序与逐日 saved/failed/needs_review/cancelled/not_started及verified，不把部分保存说成整批完成。全局互斥覆盖真实worker生命周期，未知提交不重放。响应必须包含实际整数code=0及相同scope/date；固定公网HTTPS、IP/TLS绑定和有界响应，存储原生持锁/CAS/读回、16MiB/2万快照/300日志/最多16份恢复副本（写入前清理最旧）与非空WAL拒绝。页面/服务/Windows隔离链通过，真实公网、完整build_app及frozen未验。

### 模块（modules）

| 方法 | 路径 |
| --- | --- |
| GET | /api/modules |
| GET | /api/modules/{key} (key matches [a-z_]+) |

### 音乐下载（music-download）

| 方法 | 路径 |
| --- | --- |
| GET | /api/music-download |
| GET | /api/music-download/qualities |

### 完整歌曲与实体批次（music-complete）

| 方法 | 路径 |
| --- | --- |
| POST | /api/music-complete/local/query/start |
| POST | /api/music-complete/local/query |
| POST | /api/music-complete/local/batch |
| POST | /api/music-complete/local/batch/page |
| POST | /api/music-complete/match/start |
| POST | /api/music-complete/match/result |
| POST | /api/music-complete/entity/start |
| POST | /api/music-complete/entity/continue |
| POST | /api/music-complete/entity/query |
| POST | /api/music-complete/entity/batch |
| POST | /api/music-complete/entity/batch/page |
| POST | /api/music-complete/entity/export/prepare |
| POST | /api/music-complete/entity/export/status |
| POST | /api/music-complete/entity/export/start |

本节补记既有 11 条完整歌曲/实体路由及新增 3 条基础信息导出路由。local/query/start、match/start、entity/start 与 entity/continue 返回 job；其余查询/批次接口沿用服务端快照与不透明标识，不接受浏览器任意文件路径或曲目对象。

entity/export/prepare 严格接收 {batch_id,format}，format 固定 basic_all；status 严格接收 {batch_id}；start 严格接收 {plan_id,batch_id,revision,offset,count,format,confirmed}，confirmed 必须为 true、布尔值不能冒充整数。服务端冻结 owner、批次、版本与连续范围，每轮 1–300 首、整批最多 10000 首，plan 只能 claim 一次。来源不完整只能导出显式选中子集，不能冒充整份。最多 8 个批次状态，继承来源 15 分钟期限；活跃/未知任务不会因过期被当作可重放。

start 返回 music_entity_basic_export 任务；沿用 jobs 查询/取消。仅可信 done 终态累计已完成范围，error/cancelled/最终额度失败不计完成。响应丢失不自动重发：先 status 核对，手填任务编号还须核定已完成 result 的批次、revision、plan、offset/count/format/range 与 awaiting_job 回执。这里只导出已有基础字段，不追加平台请求、媒体下载或腾讯文档写回。

原生 seekable 导出 writer 以 no-follow 持柄与不覆盖发布，每个文件由原 writer 封存 identity/size/SHA-256；打包同一读句柄核对成员回执，最终 ZIP 经专用 Job.add_native_file 登记及 DownloadTicket/ControlledDownloadResponse 流式核验，record_repair 不开放外来回执。底层源文件累计 64 MiB、单文件 32 MiB、ZIP 65 MiB、最多 310 个输出及 32 个目录；整轮 native_output_scope 预准入 129 MiB/512 entries 并持合作磁盘锁。busy submit/download 立即拒绝，不阻塞 get/cancel；180 秒和资源上限是合作检查，不能描述为 OS 硬配额或原生 I/O 硬抢占。

### 歌单（music-playlist）

| 方法 | 路径 |
| --- | --- |
| GET | /api/music-playlist |
| GET | /api/music-playlist/platforms |
| GET | /api/music-playlist/report |
| POST | /api/music-playlist/resume/apply |
| GET | /api/music-playlist/resume/options |
| POST | /api/music-playlist/resume/preview |

### 音乐标签（music-tag）

| 方法 | 路径 |
| --- | --- |
| GET | /api/music-tag |
| GET | /api/music-tag/detail |
| POST | /api/music-tag/encoding-preview |
| GET | /api/music-tag/encoding-profiles |
| GET | /api/music-tag/history |
| GET | /api/music-tag/match/options |
| GET | /api/music-tag/picture |
| GET | /api/music-tag/pictures |
| GET | /api/music-tag/rename/options |
| GET | /api/music-tag/settings |
| POST | /api/music-tag/settings |
| POST | /api/music-tag/unlock/candidates |
| POST | /api/music-tag/unlock/decrypt |


音乐草稿新增七条路由：settings GET 返回受限设置与 revision；POST 严格接收 {settings,revision}，64 KiB 请求上限，配置 owner 原生持锁、CAS 和写后读回，未知结果须 GET 核对，不能自动重放。公开键只含 ID3 版本、连接符、并发、搜索条件、来源及字段 modes/overwrite；不接受路径、任意配置键或凭据。

五条草稿 POST 返回 job，沿用任务查询/取消。text/preview 接收 rows/fields/find/replacement/regex/match_case；xlsx/upload 接收 filename 与 base64 data；xlsx/preview 接收服务端 workbook、mapping 与 rows；前三条请求上限各 2 MiB。manual/search 接收 context/title/artist/album/sources，manual/preview 接收 search/candidate/context/fields/lyrics/cover，后两条各 64 KiB。所有 DTO 拒绝额外键、错类型、超界和过期标识；预览不会写媒体，候选载入后仍须原写标签确认。

固定 worker 操作使用应用注入的四槽隔离池及关闭生命周期；共享正则/XLSX输入与结果上限100文件、500行、32列、单字段16 KiB、累计文字512 KiB、比较20,000次，XLSX1 MiB及ZIP展开8 MiB/128项限制。表格和搜索会话各最多4个、各累计4 MiB、TTL300秒；歌词128 KiB、候选封面512 KiB。四来源固定公开HTTPS、DNS/IP固定与原域TLS、禁止重定向/代理和账号头，60秒合作请求预算、20请求/累计32 MiB；独立进程超时/取消终止受控调用。这里仅说明本批范围，不代表既有全音乐链路或公网/完整应用安全验收。

### 网络库（netdisk）

| 方法 | 路径 |
| --- | --- |
| GET | /api/netdisk |
| POST | /api/netdisk/backup |
| POST | /api/netdisk/cloud/download |
| POST | /api/netdisk/cloud/list |
| POST | /api/netdisk/mappings |
| POST | /api/netdisk/mappings/delete |
| POST | /api/netdisk/mappings/enabled |

### 网易云乐迷团（netease-fans）

| 方法 | 路径 |
| --- | --- |
| GET | /api/netease-fans |
| POST | /api/netease-fans/fetch |

### 性能诊断（performance）

| 方法 | 路径 |
| --- | --- |
| GET | /api/performance |
| GET | /api/performance/reports |
| GET | /api/performance/reports/detail |
| GET | /api/performance/reports/download |
| POST | /api/performance/settings |

### 投稿（publish）

| 方法 | 路径 |
| --- | --- |
| GET | /api/publish/categories |
| GET | /api/publish/history |
| POST | /api/publish/history/retry |
| GET | /api/publish/overview |
| POST | /api/publish/precheck |
| GET | /api/publish/templates |
| POST | /api/publish/templates |
| POST | /api/publish/upload |

### 直播录制（record）

| 方法 | 路径 |
| --- | --- |
| POST | /api/record/add |
| GET | /api/record/bridge |
| POST | /api/record/control |
| POST | /api/record/import |
| POST | /api/record/inspect |
| GET | /api/record/overview |
| POST | /api/record/repair |
| GET | /api/record/repair/sources |

### 批量改名（rename-batch）

| 方法 | 路径 |
| --- | --- |
| GET | /api/rename-batch |
| POST | /api/rename-batch/execute |
| POST | /api/rename-batch/preview |

### 系统（system）

| 方法 | 路径 |
| --- | --- |
| GET | /api/system |
| POST | /api/system/backup/config/export |
| GET | /api/system/deps |
| POST | /api/system/deps/install |
| POST | /api/system/dirs |
| GET | /api/system/llm |
| GET | /api/system/llm/sources |
| POST | /api/system/llm/{action} (install-runtime, download-model, import-model, remove-runtime, remove-model) |
| GET | /api/system/settings |
| POST | /api/system/theme |

公共设置导出只接受精确空对象 `{}`，返回 `{"job":"12位小写十六进制ID"}`，任务类型为 `configuration_public_export`。L2 薄服务调用 L3 共享用例，由配置 owner 持柄只读固定来源；状态、取消及下载复用既有任务接口，下载沿用原生回执的身份与摘要复核。范围仅 `config_json_public_subset`，不读取账户存储、不写源配置；未知字段 / 类型、非空目录 / 程序 / 模型路径或安全门禁失败会拒绝整次导出。未接入恢复、其它配置文件或资产导出导入，完整限制见 [系统说明](webui/system.md#公共设置备份)。

### 定时任务（tasks）

| 方法 | 路径 |
| --- | --- |
| GET | /api/tasks |
| POST | /api/tasks/install |
| GET | /api/tasks/schedule |
| POST | /api/tasks/uninstall |
| POST | /api/tasks/run |

在 `GET /api/tasks` 返回的每一行中，`last_result` 包含状态（success / partial / failed / skipped / cancelled / busy / running / stale）、摘要、成功和失败计数、失败对象与原因、开始与结束时间。每类任务只保留最新一条结果。若启动进程已退出，或旧记录缺少 PID 且已超过宽限期，运行中记录会标为 stale（未完成）。结果文件损坏时只显示无有效记录，保留原文件。

`POST /api/tasks/run` 接受 `{"id":"<十类任务之一>","confirmed":true,"mode":"full"}`。省略 `mode` 时按 `full` 执行。若提供该字段，只接受 `"full"`。缺少确认、未知任务、无效模式或额外字段都会在提交前被拒绝。成功提交后返回 `{"job":"..."}`，可通过后台任务接口查询进度与结果。测试与 Windows 计划任务共用执行入口和任务锁，不调用 `schtasks /Run`，也不修改已安装的计划。

### 腾讯文档（tcdoc）

| 方法 | 路径 |
| --- | --- |
| GET | /api/tcdoc/body |
| POST | /api/tcdoc/body/fetch |
| GET | /api/tcdoc/body/image |
| GET | /api/tcdoc/bridge |
| GET | /api/tcdoc/bridge/events |
| POST | /api/tcdoc/bridge/manual/schema |
| POST | /api/tcdoc/bridge/manual/tsv |
| POST | /api/tcdoc/bridge/options |
| POST | /api/tcdoc/bridge/playlist |
| POST | /api/tcdoc/bridge/preview |
| POST | /api/tcdoc/bridge/review |
| POST | /api/tcdoc/bridge/refresh |
| POST | /api/tcdoc/bridge/upload |
| POST | /api/tcdoc/collect |
| GET | /api/tcdoc/data-protection |
| POST | /api/tcdoc/data-protection |
| GET | /api/tcdoc/documents |
| POST | /api/tcdoc/documents/add |
| POST | /api/tcdoc/documents/remove |
| POST | /api/tcdoc/documents/update |
| POST | /api/tcdoc/edit/delete |
| POST | /api/tcdoc/edit/preview |
| POST | /api/tcdoc/edit/review |
| GET | /api/tcdoc/edit/status |
| POST | /api/tcdoc/edit/update |
| GET | /api/tcdoc/mapping/cloud/rows |
| POST | /api/tcdoc/mapping/cloud/{action} (schema, refresh, preview, apply) |
| GET | /api/tcdoc/members |
| POST | /api/tcdoc/members/fetch |
| GET | /api/tcdoc/overview |
| POST | /api/tcdoc/promo/apply |
| POST | /api/tcdoc/promo/preview |
| GET | /api/tcdoc/promo/status |
| GET | /api/tcdoc/recent-changes |
| POST | /api/tcdoc/reports/rebuild |
| GET | /api/tcdoc/revisions |
| POST | /api/tcdoc/revisions/fetch |
| GET | /api/tcdoc/snapshots |
| POST | /api/tcdoc/sync |
| GET | /api/tcdoc/table-rows |
| GET | /api/tcdoc/versions |
| GET | /api/tcdoc/versions/image |
| GET | /api/tcdoc/versions/open |
| GET | /api/tcdoc/versions/rows |
| GET | /api/tcdoc/writeback/preview |
| POST | /api/tcdoc/writeback/review |
| GET | /api/tcdoc/writeback/status |
| POST | /api/tcdoc/writeback/upload |

2026-12-31 起，bridge/review、writeback/review 和 edit/review 准备本次完整候选或所选行的实时校对，返回预览标识及可展示结果。提交上传、修改或删除须携带本次 preview_id 与 confirmed=true，缺校对、过期、重复使用或目标和内容变化会拒绝。官方动态批量上传的 approved_options 须与本次明确批准的新增选项集合完全一致。校对状态只保留在服务端内存，不接受客户端伪造计划或字段许可。Web 行写入仍限官方动态与直播记录，删除最多 20 条。

bridge/refresh 必须提供当前 doc_key 和 tab_id，只刷新所选子表。bridge/manual/tsv 只生成 TSV，bridge/playlist 拒绝旧手工补链。promo/status 与 promo/preview 返回不可用，promo/apply 拒绝已有活动宣传图追加。保留这些兼容地址不表示开放写入。

本地正文 GET /api/tcdoc/body?doc_key=... 返回本次规范文档及最终页面／图片登记的 cache_stamp。POST /api/tcdoc/body/fetch 的成功任务结果也包含该标识。后续 GET /api/tcdoc/body/image 必须提供 doc_key、page_id、image_key 和 expected_stamp（原结果的64位小写十六进制标识）；缺失、非法或与当前所选内容不符时拒绝，不回落到其它存档。图片响应仅为受控规范PNG，不返回本地路径或原附件。缓存读取保持 credential-free／legacy-unbound，只读已配置文档，不据标识授予账户或路径权限；该逻辑内容标识不是文件句柄或数据库与Markdown原子同代证明。

### 票务（tickets）

| 方法 | 路径 |
| --- | --- |
| GET | /api/tickets |
| POST | /api/tickets/export |
| POST | /api/tickets/parse |

### 工具与录播模块（tools）

已保存评论 prepare 的formats可选json/txt/png，PNG最多1000个服务端row_ids且默认不选；export仍消费一次性intent并提交comments_reexport任务，不接受客户端原始评论或元数据。PNG复用三平台纯字段适配和同源长图输出，最多16页、单页32MiB/总128MiB；JSON/TXT各2MiB不变，含PNG任务18条/132MiB。完整页集、来源身份/摘要、最终DTO及任务输出门禁通过后公开附件，失败/取消不自动重放。

| 方法 | 路径 |
| --- | --- |
| GET | /api/tools/artifacts |
| POST | /api/tools/artifacts/comments |
| POST | /api/tools/artifacts/comments/saved/export |
| POST | /api/tools/artifacts/comments/saved/open |
| POST | /api/tools/artifacts/comments/saved/prepare |
| POST | /api/tools/artifacts/comments/saved/query |
| POST | /api/tools/artifacts/comments/saved/release |
| GET | /api/tools/artifacts/file |
| GET | /api/tools/artifacts/preview |
| POST | /api/tools/artifacts/wechat |
| POST | /api/tools/audio/extract |
| GET | /api/tools/audio/overview |
| GET | /api/tools/audio/sources |
| POST | /api/tools/bili/emote/download |
| POST | /api/tools/bili/emote/search |
| POST | /api/tools/bili/garb/download |
| POST | /api/tools/bili/room/clear |
| POST | /api/tools/bili/room/download |
| POST | /api/tools/bili/room/fetch |
| GET | /api/tools/bili/room/query |
| GET | /api/tools/bili/room/request-state |
| POST | /api/tools/bili/room/select |
| POST | /api/tools/bili/up/download |
| GET | /api/tools/calendar/day |
| GET | /api/tools/calendar/days |
| POST | /api/tools/douyin-emoji/clear |
| POST | /api/tools/douyin-emoji/download |
| POST | /api/tools/douyin-emoji/fetch |
| GET | /api/tools/douyin-emoji/query |
| GET | /api/tools/douyin-emoji/request-state |
| POST | /api/tools/douyin-emoji/select |
| POST | /api/tools/fangroups/qq/avatars |
| POST | /api/tools/fangroups/qq/export |
| POST | /api/tools/fangroups/qq/query |
| POST | /api/tools/fangroups/qq/refresh |
| POST | /api/tools/fangroups/qq/remove |
| POST | /api/tools/launcher/launch |
| GET | /api/tools/launcher/overview |
| POST | /api/tools/livestream-summary/chat |
| POST | /api/tools/livestream-summary/models |
| POST | /api/tools/livestream-summary/run |
| POST | /api/tools/livestream-summary/settings |
| POST | /api/tools/livestream-summary/sources |
| POST | /api/tools/livestream-summary/tcdoc/apply |
| POST | /api/tools/livestream-summary/tcdoc/preview |
| POST | /api/tools/livestream-summary/test |
| POST | /api/tools/livestream-summary/transcribe |
| POST | /api/tools/localwiki/collect |
| POST | /api/tools/localwiki/build |
| POST | /api/tools/localwiki/deploy |
| POST | /api/tools/localwiki/password |
| POST | /api/tools/localwiki/projects/start |
| POST | /api/tools/localwiki/rebuild |
| POST | /api/tools/localwiki/repositories/pull |
| POST | /api/tools/localwiki/service/start |
| POST | /api/tools/localwiki/service/stop |
| POST | /api/tools/localwiki/settings |
| GET | /api/tools/migrate/overview |
| POST | /api/tools/migrate/run |
| GET | /api/tools/migrate/scan |
| POST | /api/tools/music-playlist/apply |
| POST | /api/tools/music-playlist/preview |
| POST | /api/tools/music-tag/cover/extract |
| POST | /api/tools/music-tag/lyric/apply |
| POST | /api/tools/music-tag/lyric/search |
| POST | /api/tools/music-tag/match/apply |
| POST | /api/tools/music-tag/match/preview |
| POST | /api/tools/music-tag/rename/apply |
| POST | /api/tools/music-tag/rename/preview |
| POST | /api/tools/music-tag/scan |
| POST | /api/tools/music-tag/text/preview |
| POST | /api/tools/music-tag/xlsx/upload |
| POST | /api/tools/music-tag/xlsx/preview |
| POST | /api/tools/music-tag/manual/search |
| POST | /api/tools/music-tag/manual/preview |
| POST | /api/tools/music-tag/write |
| POST | /api/tools/music/download |
| POST | /api/tools/music/export |
| POST | /api/tools/music/resolve |
| POST | /api/tools/music/search |
| GET | /api/tools/organize/overview |
| GET | /api/tools/organize/preview |
| POST | /api/tools/organize/run |
| POST | /api/tools/organize/sources |
| POST | /api/tools/organize/sources/migrate |
| GET | /api/tools/organize/sources/scan |
| POST | /api/tools/rename/execute |
| GET | /api/tools/rename/overview |
| GET | /api/tools/rename/preview |
| POST | /api/tools/shopping/export |
| GET | /api/tools/shopping/options |
| POST | /api/tools/shopping/parse |
| POST | /api/tools/shopping/taobao/export |
| POST | /api/tools/shopping/taobao/export-json |
| GET | /api/tools/shopping/xianyu/preview |
| POST | /api/tools/shopping/xianyu/save |
| POST | /api/tools/shopping/xianyu/search |
| POST | /api/tools/subtitle/convert |
| POST | /api/tools/subtitle/delete |
| GET | /api/tools/subtitle/overview |
| GET | /api/tools/subtitle/settings |
| POST | /api/tools/subtitle/settings |
| GET | /api/tools/subtitle/sources |
| POST | /api/tools/video/audio/add |
| POST | /api/tools/video/chapters/write |
| POST | /api/tools/video/compress |
| POST | /api/tools/video/convert |
| POST | /api/tools/video/convert-cache/clear |
| POST | /api/tools/video/cut |
| POST | /api/tools/video/detect |
| GET | /api/tools/video/extras |
| POST | /api/tools/video/merge |
| GET | /api/tools/video/metadata |
| POST | /api/tools/video/metadata/write |
| GET | /api/tools/video/overview |
| POST | /api/tools/video/segments/export |
| POST | /api/tools/video/segments/import |
| POST | /api/tools/video/snapshot |
| GET | /api/tools/video/sources |
| GET | /api/tools/video/stream |
| POST | /api/tools/video/subtitle/add |
| GET | /api/tools/video/tracks |
| POST | /api/tools/video/tracks/extract |
| POST | /api/tools/video/tracks/remove |
| POST | /api/tools/weibo-chaohua/collect |
| POST | /api/tools/weibo-chaohua/export |
| POST | /api/tools/weibo-chaohua/parse |

### 账户追踪（trackers）

| 方法 | 路径 |
| --- | --- |
| POST | /api/trackers/collect |
| POST | /api/trackers/collect-one |
| POST | /api/trackers/export |
| POST | /api/trackers/group-export |
| GET | /api/trackers/groups |
| GET | /api/trackers/media |
| GET | /api/trackers/media/history |
| GET | /api/trackers/media/live-history |
| POST | /api/trackers/media/live-history/collect |
| GET | /api/trackers/music |
| GET | /api/trackers/music/history |

### 公众号（wechat）

| 方法 | 路径 |
| --- | --- |
| GET | /api/wechat/accounts |
| POST | /api/wechat/accounts/save |
| GET | /api/wechat/articles |
| POST | /api/wechat/collect |
| POST | /api/wechat/export |
| POST | /api/wechat/index |
| POST | /api/wechat/retry |
| GET | /api/wechat/rss |
| GET | /api/wechat/schema |
| POST | /api/wechat/sync |

### 微博超话（weibo-chaohua）

| 方法 | 路径 |
| --- | --- |
| GET | /api/weibo-chaohua |
| GET | /api/weibo-chaohua/analysis |
<!-- ROUTE_INDEX_END -->

## 5. 暴露边界与后续 API 层建议

现有 /api 同时包含查询、文件读写、媒体处理、平台请求、计划任务、账号配置和腾讯文档操作。它是桌面 WebUI 的内部能力集合，不能直接把全部路由复制成公网 API。

倒数日批量预览和追加仅服务于当前 WebUI。预览标识绑定进程、输入原文和已有事件，服务重启后需要重新预览。标识不能替代鉴权。接口不接受上传文件、备份包或本机路径。

后续正式 API 层建议按以下顺序冻结：

1. 先选定业务范围，优先从只读查询和可撤销任务开始；录播八模块、账号配置、凭据相关接口、平台写入和腾讯文档写回必须逐项列明。
2. 使用独立版本前缀，例如 /api/v1，保留现有 /api 作为 WebUI 兼容层，避免前端改动与公共契约互相牵制。
3. 为每个公开接口补齐 request / response schema、错误码、权限范围、幂等性、分页、任务状态和产物下载约定，再生成 OpenAPI 3 文档。
4. 将用户会话令牌与机器间调用凭证区分；如果需要局域网或公网多用户调用，不能直接把当前单启动令牌当作完整的多租户授权模型。
5. 为公开接口补充隔离环境下的契约测试、未授权拒绝、越界输入、资源权限、超时/配额和失败后无越权副作用验证。

## 6. 不属于本软件 API 文档的内容

- src/toolbox/tcdoc/openapi.py 是腾讯文档官方 OpenAPI 客户端，不是本软件对外 API 规范。
- api.py、src/bili/api.py、src/toolbox/*/api.py 等是平台或网盘适配器，不是统一服务入口。
- src/skills/software-feature-guide/references/webui.md 说明页面功能和限制；本文件说明 HTTP 路由与调用边界，两者需要同步但用途不同。

## 7. 维护要求

- 路由新增、删除、重命名或方法改变时，更新本文件的路由索引和“稳定性/暴露边界”说明。
- 只改变页面调用而未改变 HTTP 契约时，仍应确认请求字段、响应 DTO 和错误行为没有漂移。
- 在 OpenAPI schema 尚未生成前，不要对外宣称“接口完全稳定”或“所有接口都支持公网调用”。

## 8. 账户追踪 JSON 结果与回调保护

音乐和网媒概览、两类指标历史、网媒直播历史、分组列表及两类采集回执，在 L3 出口统一生成经过过滤与最终 JSON 校验的独立结果副本。移除凭据字段，过滤已知凭据样式、本进程登记的敏感文本和链接私密参数；展示指标整条过滤后再截断。无法安全表示、保护不可用、最终 JSON 重组碰撞或资源超限时拒绝返回，错误不带原始对象或异常文本。L2 因取消而重拼采集摘要后再次校验，保护拒绝不会改写成成功回执；已保存业务结果保留，不自动重试或回滚。

公开结果沿用共享限制：单字段 2 MiB、最终 JSON 8 MiB、100000 节点、32 层深度；本文件追加行、分组文本和回执日志时另做累计计费，给固定结果结构预留 64 KiB。用于直播排序、分页和平台去重的值保留经过类型、字节及累计限额校验的原始快照，最终对外结果再过滤，避免敏感值提前隐藏改变顺序或去重。本批新增的展示字段投影只接受对应的精确 JSON 标量、字典、列表或元组，先校验再转换，不通过任意对象的字符串、布尔或比较方法生成展示文本；未改的内部目标选择不据此作同等保证。

直播采集的日志与进度消息、普通采集的进度消息整条过滤、转义换行并作最终 JSON 检查，消息 UTF-8 最多 16 KiB；无法安全表示时停止这次结果传出。普通采集按账号输出经过同一保护的逐项回执日志。这里只保护上述 JSON 结果和实际回调；PNG 导出及图片像素、所有入口的硬期限与全局磁盘配额仍须各自验收，也不能保证识别任意未登记的无标签或编码秘密。


## 9. 账户追踪单采与完整历史契约（2026-12-03）

- 两类概览 GET /api/trackers/music、/media 返回服务端账号 id、清单 revision、历史可用状态与本次概览快照。
- POST /api/trackers/collect-one 的 JSON 恰含 kind（music / media）、id（概览签发值）、revision（非空 64 位小写十六进制）。拒绝名称替代、额外字段、空版本或目标变化；接受后仅返回 {job: 任务 ID}。执行期持同一规范账号清单租约，最多四并发；只读目标，不保存账号或 UID。原批量 / 直播入口兼容既有字段，新页面同时传当前版本。
- 单采仅在进入 jobs.submit 之前，可返回 HTTP 200 的精确未开始回执：{version:1, operation:"tracker_collect_one", status:"not_started", submitted:false, reason:...}。reason 只允许 selection_invalid（选择 / 清单不可用或已变化）、service_unavailable、category_busy。前端仅对该完整结构解除本次标记并要求重新确认；任何提交期异常、普通 HTTP 错误或损坏回执都保持不确定，不自动重放。
- GET /api/trackers/{music|media}/history 的 kind 由路由确定。允许 id / 兼容 name、revision、history_revision、limit（1–200，默认 50）、offset（0–20000）、sort、direction；拒绝重复 / 未知字段（包括空字段）及显式 kind。排序键为返回 columns 的 key，direction 为 asc / desc / 空；默认采集时间倒序。新页面使用 id、revision、200/页。
- 响应包含 columns、完整当前页 rows、total、分页 / 排序、complete、revision 与 history_revision。每行包含 source_index、原始 values、display、deltas、changes 与 error；changes 给 previous / current / delta / direction / text。相邻失败或粉丝口径改变时明确说明，不生成误导增减。先计算源记录相邻关系，再全库排序，最后只展开当前页详情。继续翻页绑定 history_revision；缓存变化时拒绝并要求刷新第一页。页面长普通值及 previous/current 只折叠预览，展开时才创建完整纯文本节点，收起即移除；不通过标题属性复制长值。
- 保存回执区分 collected / saved / verified、失败 / 取消 / needs_review；发布或回读不确定时不自动重放。已知 job 仅 GET 重接，单采没有可用于自动重发的幂等令牌。相同 kind 的单采 / 批量 / 直播采集互斥，取消保留已核对部分。
- 账号历史主存储为每个分类的 `账号历史.db`（SQLite，schema 2；指标按字段拆列），经原生目录持锁、固定来源、事务、完整性检查与发布后读回核对；指标按账号追加、直播按房间号或开播时间+标题去重，损坏、结构不符或超限拒绝读取/写入。旧版 XLSX 仅在回退模式使用，限定 8 MiB 压缩 / 32 MiB 展开、128 个 ZIP 条目、8 表、每表 20,000 记录 / 64 列及全书 250,000 单元格；拒绝链接、公式、外部引用、损坏及超限。旧 XLSX 同一文件最多 16 份恢复副本，写前轮换最旧一份，清理失败停止写入并保留原文件。5 秒扫描为合作式检查，openpyxl 包解析不具可抢占硬超时。
- 实际验收为虚构平台边界的 L3 / owner、生产 AST 路由真实 TCP、隔离浏览器与跨进程测试；未运行完整 build_app、真实平台 / 账户、frozen 或公网验收，不代表全软件网络与硬资源边界已完成。

### 抖音会员表情结果与下载

- fetch 创建或按 collection_id / revision 追加服务端内存结果；query 只读分页，select 按不透明 item_ids 或 all / none 更新选择，clear 按结果版本清空。query 的 revision / page / page_size 只接受唯一十进制参数；所有入口拒绝未知字段和不匹配版本。结果地址、身份与路径不返回浏览器。
- download 只接受 collection_id、revision、request_id，先登记请求再提交固定 douyin_emoji_download 任务；重复同一请求只返回原回执。未知提交不自动重放，request-state 只读核对原请求。worker 返回尚不代表最终成功，必须通过可信 Job 的 active / done / error / cancelled 再判终态；状态无法核实保持 pending / unknown。
- 每次最多 300 项、原图 64 MiB、ZIP 65 MiB，PNG / JPEG / GIF / WebP 全帧受控检查；原生 ZIP 回执经任务下载通道验证。此限额与合作期限不是 OS 硬磁盘配额或原生 I/O 硬抢占，也不代表真实平台与完整应用验收完成。

### 已保存评论复用

- 五条 saved POST 路由分别接 open / query / prepare / export / release。open 只接受标准平台视频目录的 comments.json 相对路径，服务端持有源身份、摘要与不透明 dataset / row_id；不接受客户端原评论或任意输出路径。query 先筛选、整集排序再分页，返回 export_owner.state（idle / active / unknown）与原 Job 标识。
- prepare 只接受 dataset、row_ids、formats，返回 60 秒单次 intent；export 只接受 intent，先消费再提交 comments_reexport，未知提交不会重放。只有可信 Job 的 active=false 且终态明确时才释放已排队快照，公开任务回调与手动确认不能代替 owner 核对。release 释放窗口引用，活动或未知快照继续计费。
- 2 MiB / 2000 条源、4 数据集 / 32 MiB / 10 分钟；输出只在新 Job workspace，最多两个文件 / 合计 4 MiB，JSON/TXT 均受最终隐私门禁。仅复用已保存子集，首次完整内存集与 PNG 再导出未接。

### B站直播间资源

- 六条 room 路由分别接 fetch / query / select / clear / download / request-state。fetch 只接受数字房间或精确 HTTPS 链接；query、request-state 拒绝重复和未知参数，分页与 revision 只接受严格十进制。全部资源地址、身份与冻结选择由 owner 持有。
- download 只接受 collection_id、revision、request_id，登记后提交 bili_room_download；同绑定请求返回原回执，未知请求不自动重放。query / select / clear 绑定服务端结果，替换与清空须核对原下载真正终态。公共资源匿名、表情独立使用统一账户，分段失败不冒作全成功。
- 最多 8 组 / 2005 项 / 8 MiB / 15 分钟；下载最多 300 项、原图 64 MiB、ZIP 65 MiB。复用受控 HTTPS、图片 worker、原生写入回执与持柄任务下载。公开 DTO 在字段与最终序列化两门保持身份和值一致，变化即拒绝；这些限制不是 OS 硬配额或原生 I/O 硬抢占，未代表真实平台或完整应用验收。

### 腾讯本地表格读取约定（2026-12-04）

GET /api/tcdoc/overview 的 tables 包含 stats、sheets 和 cache_stamp。GET /api/tcdoc/table-rows 继续接受文档、工作表、分页与排序参数，并新增可选 expected_stamp；浏览器传回概览中的64位小写十六进制标识。返回新增同次快照的 sheet 与 cache_stamp，原 rows／total／page／pages／page_size 字段保留。首次独立API请求可不带标识；提供标识时，非法或陈旧标识会拒绝。客户端应使用响应的sheet渲染列，不能混用旧概览表头。

GET /api/tcdoc/recent-changes 保留原响应，最多60条。三类表格读取和概览中的推送历史走固定、无凭据的 legacy-unbound 只读任务；不接受本地路径或账户证明，不初始化库或迁移数据。未知结构、非空数据库附属文件、坏数据、超限或内容变化均报错。推送历史的选中尾部最多20个物理行，坏行不再静默跳过。该约定不代表账户身份契约、父端配置读取或整项安全验收完成。

### 工作台文档历史统计（2026-12-04）

GET /api/dashboard/overview 保留原 stats 与 stat_states，新增 doc_metrics，包含 source=legacy-unbound、source_label、source_state、coverage（views／members／readers已记录的文档数）、last_ts 和 note。doc_views／doc_members／doc_readers 在覆盖不足时为 null，状态为 unknown；文档数 doc_count 仍为已知数。确实缺库或空库为0／empty，损坏、忙碌、超限或读取失败为null／error，不能把unknown或error转换为0。该接口明确选用本地未绑定账户历史汇总，不是账户读取失败后的自动回退，也不表示记录已经绑定当前账户。

### 腾讯文档概览的显示配置（2026-12-04）

GET /api/tcdoc/overview 的文档清单和auto字段来自同一次有界显示配置快照，表格读请求也在原adapter确认文档。响应原结构不变，内部config_stamp不作为HTTP账户证明或table expected_stamp。显式空清单保留空，配置损坏、权限或读取失败保持错误，HTTP仍使用现有通用错误响应，不返回本地路径。此设置读取单次最多60秒、固定配置只读且不创建目录；账户指标的可信主体合同及跨多个请求的整轮期限仍为独立边界。
