# SEC-04 接口安全存量盘点与局部隔离验收

## 追加现行状态：SEC-17正文历史、额度候选与运行时独审（2026-12-03）

本节仅补充候选实现与反例结论，**SEC-17仍OPEN、原口径12大包不减，未提升任何候选生产能力**；详见[专项现行独审节](SEC-17_2026-12-03.md#续批正文历史-sql额度候选与运行时声明独审2026-12-03)。

- D2原owner四表v3最终80/80；history独立v4九字段、删除页历史保留、last+1 ID、20000条/16MiB/4000批次、26个真实archive AST golden及SQL往返，原同组1/64→64/64、扩展72/72。后续独审仍找到三处cleanup首错覆盖和doc_key子类计量缺口，旧通过数不抵销反例。新history_cleanup_successor同组2/12→12/12、补充5/5、原72原字节回归72/72；失败清理仅一次、如实未确认、受保护阶段失败session拒复用。没有fixed-base authority/online raw sink/bundle/caller/CAS或SQLite峰值证明。
- D4 token/创建集合/真实Windows文件sink与copied Q22仅隔离接缝；最终普通同组57项基线17pass/6fail/34error，正逆各57/57，但独立描述符/stream归属仍实际RED。后续专项自动安全审核拒绝后停止，无修复、复测或重委派；candidate_qualified=false，生产reserve_plan仍拒绝。DPL01–07、其它writer/DB全峰值/跨进程部署均缺。
- D7纯声明与lease模型纠正frozen FFprobe独立工具映射：固定同组3/6→6/6；原99未改98/99保留旧错误fixture冲突，只修fixture的V2为99/99、附加19/19。Root核83项清单、8生产源、除fixture外AST一致；无实际loader/执行lease/runtime/DLL/publisher/frozen验收，production profile仍空。
- 证据分别在_smoking/sec17_body_generation_20261203/{owner_successor,history_successor,root_history_review,history_cleanup_successor}、sec17_entry_budget_20261203/token_successor、sec17_runtime_closure_20261203/policy_successor及其Root读回目录。大括号仅为目录简写，不是执行命令。候选均未接生产，不把纯模型/SQL/AST/普通套件拼成全应用覆盖。
- 前一离线正文/图片D3子项已实际提交f790bd53b1d1568804c1d87144d3de8360350ab0；并行Web增量后提交前再次Python12/12、Node25/25，自有14路径已入库。此次仅三报告自有段本地提交，沿用本轮10:36:46成功fetch，不是重新fetch；保留他人WIP/index，不push/构建/发布。
- C1空合同、五类整体验收及原受拒HANDLE专项仍阻塞；本次D4专项拒绝另作为该包内部阻塞如实保留。无真实Cookie/配置/业务数据/API/用户实例操作，受拒专项与历史受拒清理未换工具重试。

## 追加现行状态：SEC-17离线正文受管读取与同内容图片（2026-12-03）

本节只更新D3本地正文子项，[专项报告](SEC-17_2026-12-03.md#续批离线正文固定读取同内容图片与迟到响应拒绝2026-12-03)记录逐接口底层与证据；SEC-17仍OPEN、已知12大包不减。

- 新schema2固定local_body_cache／local_body_asset_chunk，credential-free、legacy-unbound，无客户端path/account/proof。archive已知闭合schema、immutable短连接、SQL先验/JSON预检；缺/空库不创建、不迁移，非空WAL/journal拒绝。stamp绑定规范doc+最终pages/assets，chunk复验整图SHA；逻辑标识不是SQLite HANDLE或MD/DB同代证明。
- GUI离线及在线图片统一受管worker，纯投影不再补读旧库；原receipt与三种文字导出保留。Web route/service/JS透传expected_stamp，缺/陈旧拒绝并只返回规范PNG；同doc重绘迟到POST启动watchJob的真实RED已最小修复。name字节漏计8MiB由原1/3到同组3/3，8388608允许／8388609拒绝。
- 当前源native18/18、旧version bridge11/11、lazy package3/3；独立56fixture为55符合+1未选MD5列N/A，26请求拒绝/10补充/80execute目录及文件hash不变。Qt offscreen14/14（L3/async/export fake）；Web精确Python12/12+Node假DOM23/25→25/25。各组不相加，非完整应用或浏览器验收。V3九源清单7df3d841...在_smoking/sec17_body_cache_20261203。
- D2输入候选150/150但原65仍61/65，merge候选136/136及legacy62/62均未生产提升；path小包装20配对median−1.4247%无收益，不提升、不重跑2016。大集合原失败、D1/D2/其余D3/D4/D7、C1空生产合同、五类整体验收和受拒句柄专项均保留。64MiB仅协议返回压缩bytes，不是实际磁盘IO硬限额。全部虚构隔离数据，无真实凭据/数据/API/用户实例或发布；受拒专项/历史清理未重试。

## 追加现行状态：SEC-17正文source文件数合同与最大集合失败（2026-12-03）

本节只增加[专项本批](SEC-17_2026-12-03.md#续批正文source文件数合同与封包首错最大集合未验收2026-12-03)事实；SEC-17仍OPEN、已知12大包不减。

- generations三处数量门禁统一exact source：body私有2016，其它四source1024，无公共max_files参数；Candidate/CAS/锁/字节/60秒不变。Root纯验证器45/45、独审131；五source各2文件完整小回归6/6。均不证明生产认证、大集合或D4 entry额度。
- 原样StorageContext代码与私有固定context的两组各41/61→60/61，2016整链均未通过，1076.375/460.563秒GenerationError，现场各2016 payload+1 manifest+0 current。约60秒后窗口仅推断，未捕获traceback触发行；不放宽deadline/删检查，准备性WIP保存不构成2016整链GO。
- ZIP后继只修候选首错/收尾：Root同组48/50→50/50，扩展65/65；故障后raw IO为0、字节不变、原IdentityChanged对象及abort1/finish0。Root精确AST/真实stdlibZIP/私有work另15/15。未提升生产，无owner/SQL闭包/CAS/D4通过；各组不相加。冻结与旧RED均在_smoking/sec17_body_generation_20261203。
- D2 caller同代reader/输入兼容、D4 writer图及D7 runtime差距仅只读盘点；重复stat热点仅小N只读计数，优化尚无生产GO。D1/D2/D3离线/D4全writer/D7、C1空生产合同与五类验收仍缺；受拒SQLite句柄专项与历史受拒清理未重试。
- 仅1生产源＋三报告自有节本地WIP提交，沿用本轮10:36:46直连fetch成功事实，保留并行main/WIP/index。虚构隔离副本，无真实Cookie/配置/库/媒体/API/用户实例，无push/安装/构建/版本或发布动作，证据长期留存。

## 追加现行状态：SEC-17正文受管整轮、旧版本桥与额度基础（2026-12-03）

本节限定取代旧正文父尾链及旧完整版本公开读取未受管观察；**SEC-17仍OPEN，已知12大包不减**。[专项现行续批](SEC-17_2026-12-03.md#续批正文整轮硬截止旧公开版本桥与额度基础2026-12-03)详列逐接口实现、证据与限制。

- collector.preview→body_preview固定worker，capture ticket至保存/读回/snapshot/version/capture/context/browser close同原scope/一次预算；父pages_of及Web cached尾链移除。strict DTO、SQL类型/累计/JSON预检；单字节C取消最多2秒且不延原deadline，未确认保存数null/unknown，安全停止不转取消成功。
- parent-only原scope/doc/digest receipt贯穿Qt异步像素/真实document.destroyed重入/resize/open；导出冻结receipt/doc/req/liveness/正文，逐sink check与原scope.effect，set_doc/close/destroy重入拒绝，原异常及已发布进度保留。Web纯投影保留最终guard/effect。原2秒stage62/62（全部armed/预持两HANDLE/API返回signal）、6秒61/61、control尾字节2/2；原caller45正逆保留，导出RED后当前15源69正逆均通过；Root DTO/SQL36/36、旧schema1实际metrics链15/15。边界不同不相加，history/probe/images未全重跑。
- 旧公开version_service/versions list/read/table/asset委托schema2，≤60秒整链、跨块stamp和node/text/ASCII总量限额，禁父owner fallback；协议/Root各24、实际native11。credential-free legacy-unbound保持；encoded asset不冒称像素认证。
- D4 P1-a只增只读Usage/Plan、strict v2 lease、当前SID/root无落盘Global mutex及DACL复核，协议/Root各24及Win3211；旧14定义不变，reserve_plan始终拒绝、零v2 writer启用，既有漏洞RED仍0/5，不声称配额修复。
- 原53/61、58/61、身份/像素/Qt重入RED保留；正文7源/支持/caller/fixture分列_smoking/sec17_body_worker_20261203/FINAL_MANIFEST.json，Root汇总/独审在sec17_body_delivery_20261203。D1/D2/D3离线/D4全writer/D7、C1空合同及五类整体验收仍缺；受拒SQLite句柄专项/历史清理未重试。仅虚构隔离数据，无真实Cookie/配置/库/媒体/API/用户实例，无push/安装/构建/改版/发布。

## 追加现行状态：SEC-17 指标采集代与本地版本受管读取（2026-12-03）

本批只关闭指标来源与本地版本读取的已验子项，SEC-17 整项仍 OPEN，已知剩余仍为12大包。完整接口、失败边界、逐组证据与未覆盖项见 [SEC-17 本批专项](SEC-17_2026-12-03.md)。

- metrics 实际 owner 在可信 self／close 后准备并验证 SQL／JSON／XLSX，以单 current CAS 发布；metrics_reader 四类受管读取／重建及桌面、Web、工作台／校对聚合接线，不再自行直读旧库。父 receipt 不制造账户 proof；C1生产契约仍空，依赖账户的入口明确拒绝，无 legacy 自动认领。
- schema2 五个 credential-free 本地读取操作覆盖索引／metadata／整表分页／Unicode正文块／asset块；桌面与Web均接入，stamp贯穿图片到受控像素／安全PNG。legacy-unbound只读保持显式；桌面60秒整链、Web前端取消只停续读与迟到显示，不宣称杀死服务器在途GET。
- Root 当前源 owner50/50、asset76/76、协议54/54、聚合13/13、metrics caller39/39；实际M-core native整链15/15（43worker退出）、asset native两轮各18/18、桌面版本两平台各33/33、Web adapter7/7／Edge15/15／实际native到raster14/14、HTTP薄层18/18；Root最终local native20/20、metrics native18/18。各组重叠且fixture不同，不相加或拼称完整应用验收。
- Windows Job收尾增加持有成员HANDLE并验证signaled；实际12轮及15项故障边界通过。原schema1回归保持history82/82、probe39/40、images57/58；后两组各一旧AST冻结断言失效，另有补充，不改标全绿。41源AST／内存compile／SHA及29证据无漂移冻结：`_smoking/sec17_metrics_delivery_20261203/seal-1796277369861723400/FINAL_MANIFEST.json`，SHA `0de017bd0faaf80d02140f6926d6d26541449ca02395b588d3db22aea349c1dc`。
- D1全源准入、D2正文／表格generation、D3全入口截止、D4全writer／entry／metadata、D7信任及五类整体验收仍缺；旧完整读取Python入口不因GUI接线通过而算受管。SQLite句柄TOCTOU受拒专项与历史受拒清理未重试；无真实Cookie／数据／API／用户实例，无push／构建／安装／发布。

初始盘点：2026-11-30；最新完成：2026-12-02（北京时间）。本文件是专项盘点证据；唯一当日日报与 `task.md` 由主 Agent 汇总。

## 追加现行状态：SEC-17 修订成员不可变代与固定代读取（2026-12-02）

本批接入 revisions、members 两个实际 owner 及桌面／Web 列表 reader，不代表 D2 或 SEC-17 整体完成，已知剩余仍为 12 大包。初版引擎、owner 和 images 部分源码曾由共享 checkpoint `1bdc6930` 纳入历史；该 checkpoint 不作为验收。本批新增／修订八个生产文件并补齐以下边界。

- 真实 self 预检及成功 close 后才取得 storage context／准备候选；同一 CAS 基线复制，封闭 workspace 限制写入，准备及发布分别预留全峰值。SQLite、JSON、Excel 全部成功才发布一个 current；两源发布前各阶段失败、换号、取消保留旧 current，已发布完整新代不自动回滚。DDL、实际 stream 写入、flush/fsync／替换持协作 effect；外部导出不得覆盖 accounts 命名空间，XLSX 不产生未预留的 OS worksheet 临时 XML。
- 新 history_reader 在同一原 scope 预检后只读取得当前账户的固定 view，rows／total／meta 同代；续页 generation 只作相等断言，不选账户／历史路径。无 current 返回严格空 DTO，零 init／mkdir／reserve／legacy fallback。桌面每次最多 2000 条链式全部加载，成员最多 5000；迟到身份／刷新／导航／关闭后不追加。Web 旧 rows／users shape 保留，但 service 返回点检查不等于最终 HTTP 发送 lease。
- runtime 两端严格验证 DTO、账户深路径及同代三文件，worker 只认可原 exact scope 的 principal；父进程不凭 IPC 账户字段制造 proof。两类 receipt 私有身份／快照不可普通重绑，递归预算、累计文本、键、整数及编码上限先于大复制／排序，篡改／并发异常永久 stop；显示／返回使用无别名副本。

Owner 两轮 55/55、engine 两轮 25/25；Root 独立重跑 owner55/55、engine25/25、真实两 owner＋reader SQLite/JSON/XLSX 链26/26、纯协议39/39、runtime协议104/104及真实 Windows owned-worker82/82。GUI／Web 最小隔离宿主 offscreen、windows 各33/33；实际 QTimer／QTableWidget，业务dispatcher、身份及 run_bg 为 fixture。Native 的 capture/read owner 自然边界为 fixture，不能与另一组 SQLite 测试拼称完整原生存储整链。原 owner 资源边界 RED41/55 保留；部分早期 reader/native 失败为预期或 fixture 错误，未放宽生产。offscreen 字体缺字不计可读视觉验收，windows截图已回看。

28 源 AST／无导入 compile／SHA 冻结 `_smoking/sec17_history_reader_20261202/final_source_manifest.json`，SHA `bfcd30d7dfb8542dfdce38a7f73ab3710c149a44dabc00ea67b875697a458ffe`；两轮 owner 修补 receipt `bdc2403563f406b540f73124ec3e643fb7163760b60b5416895fda92bc5c8710`，独立静态补审与 GUI 证据各自保留原摘要。Images 新 runtime 回归如实为原57/58＋1项限定 AST 补充，不改写成原58/58；唯一旧断言被本次三个获准 GUI 方法变化淘汰。

生产 C1 合同仍为空：新增账户采集与读取明确 fail closed，绝不注册 fixture proof、猜 uid／昵称／票据摘要或认领旧未绑定库。旧库仅保留显式 legacy-unbound 只读接口，不自动迁移。D2 仍缺 body／tables／metrics；D1 全源、D3 全入口、D4 全 writer、D7 信任及五类整体验收仍开放。D3 只读映射另确认现有11个固定操作，Web generic worker并不兜底其它腾讯入口；计划采集本体已监督，缺完整入口验收。未触碰真实凭据／配置／业务库／API／用户实例，无线上写入、push、构建或发布；受拒 SQLite 句柄专项及清理均未重试。

## 追加现行状态：SEC-17 三类caller非创建路径（2026-12-02）

仅body_images、versions、image_delivery三生产文件，7个creating getter调用点改用既有EXPORT_CATEGORIES与get_export_dir_readonly。覆盖safe_image_path/collect_page_images、版本目录与资产根/默认tables.db与pages.db、prepare_copy_images。原路径保护、取消后owned cleanup、图片/索引/ZIP/NTFS发布sink及原reserve保持，不修改共享config/resource guard或DB owner。

旧实际入口8/8先复现提前建根；最终同SHA正向32/32、逆序32/32，Root独立32/32。每轮6次实际Windows image worker，真实resource lease、atomic sink、只读SQLite→ZIP、NTFS source/publish/pin；坏路径/空结果/缺资源/预取消/身份/quota拒绝与原异常、owned临时清理覆盖。12源AST/无导入compile/SHA一致，Root完整diff审阅；源与红绿证据冻结 _smoking/sec17_remaining_callers_delivery_20261202/final_source_manifest.json。实际getter/browser decorator AST，scope/DOM/transport为明确虚构边界，不是完整应用或真实平台验证。

仅三类caller子项，D4/SEC-17仍OPEN、12包不减；全writer、future entry/目录/metadata、DB/WAL及images._absolute等仍缺，既有有效reserve可留control lock。无OS硬配额或恶意目录/SQLite句柄专项承诺；历史受拒专项与清理未重试。只独立源码副本、config/download/logs/temp及虚构数据，无真实Cookie/账户/媒体/API/用户实例，未安装、构建或外部写入。

## 追加现行状态：SEC-17 FFprobe原生资源子包（2026-12-02）

新增TCDoc专属ffprobe_process.py，reader_media仅_video委托与移除不用import；原18项固定argv、suffix/demuxer、fd单源、20秒原deadline、4MiB及strict JSON保持。owner独占目录/源/程序ExitStack pins；suspended创建→固定768MiB进程/1GiB Job/2进程限制→assign→resume，独立2槽/输出线程/watchdog。只有进程reap、整树empty、reader/watchdog停止与句柄关闭确认后释放pins/槽；pipe/native query/close/线程创建不确定均quarantine并阻后续成功，取消原异常实例保留。共享process_tree/media/subprocess模块未改。

旧实际reader→shared guard→真实Windows child RED3资源断言失败（flags8192/额度0）；新59/59及逆序59/59，Root独立59/59。可信host Python受控子程序实际查询flags8968与805306368/1073741824/2；VirtualAlloc不触页commit实证单进程/聚合限额，active-process cap、子代、suspended/quiet/backpressure/close-block deadline、真实源共享写拒绝与程序NT pin。argv转host fixture/发现与来源验证明确fake，实际FFprobe未执行；故障注入独立标识，含owner/reader/watcher/cleaner start前后、assign/resume/pipe/query/close与原取消。中间57项fixture teardown过早查询失败保留，增加有界empty等待，生产未放宽。Root完整review、18无关AST节点与命令/deadline不变、七源AST/无导入compile/SHA冻结 _smoking/sec17_ffprobe_delivery_20261202/final_source_manifest.json；自有进程退出、线程0。

D7仅资源子项完成，DLL/publisher/可信运行时加载闭包、真实FFprobe兼容、frozen与发行许可仍OPEN，SEC-17已知12包不减。不保证可抢占OS的Popen创建调用或任意阻塞native API/caller callback；watchdog实证仅child可用后的owned树。仅自有隔离副本和虚构媒体，无真实Cookie/业务库/平台/用户实例；未重试受拒专项/清理，无构建安装或未知EXE执行。

## 追加现行状态：SEC-17 不可变采集代引擎（2026-12-02）

新增唯一owner generations.py，事务单位为可信账户+文档+source（body/tables/revisions/members/metrics）。只接受当前精确JobIdentityScope.require_principal封闭上下文，无字符串账户/root/proof覆盖或生产测试契约。声明文件集合及合计payload上限在stage前固定并全物理根reserve；write_bytes/copy_file限写并记录digest，manifest严格schema/path/size/hash/set，跨进程resource gate内复验原身份和expected generation+digest，以单current原子replace发布。旧代/失败候选保留、重启不晋升孤儿；只读view固定旧代，read_bytes再校验，sqlite_uri仅mode=ro&immutable=1桥。

独立引擎最终同SHA两轮24/24，Root另复跑24/24。实际复制七源、真实JobIdentityScope/session/principal签发链，私有虚构self契约只装入复制源；生产契约仍空。覆盖A/B及doc/source/scope隔离、坏输入零账户写、严格集合/设备名/冲突/哈希/schema、关闭一致SQLite只读URI、源变动/hardlink、双进程CAS恰一赢家、固定旧view/重启、whole-root峰值、共享candidate竞写与锁交错/等待取消、发布前失败保旧、replace后取消保完整新代及主异常优先。网络audit拒绝、写入限自有_smoking；进程/线程正常收尾。Root完整静态review与七源AST/无导入compile/SHA绑定 _smoking/sec17_generation_delivery_20261202/final_source_manifest.json。

仅引擎构件，不关闭D1/D2/D4/C1或SEC-17、已知12包不减。四owner+metrics前序准备stage另须写前reserve，所有派生/图片/版本及reader仍未接；跨source/多文档job不具聚合原子承诺。CONTROL_BYTES仅控制byte余量，未来目录/entry/OSmetadata和恶意文件系统native pin未证明；只读URI不监控外部连接寿命。未修复/重试受拒SQLite句柄专项，无真实Cookie/数据/API/用户实例，无GC或自动旧数据迁移。

## 追加现行状态：SEC-17 图片下载caller顺序（2026-12-02）

仅images.py四定义：_target_path/_relative用只读canonical根；_safe_image_path用现有只读配置组合根，保留取消后owned part清理，不新增活动检查；_download原mkdir块移至响应头和真实reserve后，在scope.effect内复验并创建。DB/download_doc、HTTP/身份/MIME/长度/流量/decoder/并发/retry/发布规则未改。

实际旧入口RED6/6→最终GREEN41/41。真实httpx MockTransport、文件sink/reserve与image_probe Windows Job/全帧decoder（8次gateway），成功未mock。覆盖早拒零业务目录、quota保旧、lease+effect先于mkdir、取消原异常/owned part、根外/设备/穿越/hardlink/替换inode、HTTP/TLS/头/坏图/短流/超长/预算/写盘/发布/缓存/重试。audit拒绝为空；Windows NUL只放行stdlib精确DEVNULL调用。初轮MD5夹具、DEVNULL审计误判与正常reserve一次creating getter的错误预期均留档，仅修定位并加强来源断言，生产未放宽。

Root复核四定义外AST一致、10源AST/内存compile/SHA，冻结_smoking/sec17_image_caller_20261202/final_source_manifest.json。有效quota拒绝可留既有control lock，_absolute旧creating data_dir独立caller未改，future entry/metadata/全writer/DB-WAL仍缺。D4与SEC-17保持OPEN，已知12包不减。仅虚构独立根，无真实凭据/API/业务数据/用户实例；未重试受拒SQLite专项或历史清理。

## 追加现行状态：SEC-17 诊断整轮硬截止与剩余契约（2026-12-02）

collector.probe→固定browser_probe→原诊断owner/真实_write_diagnostic→context/browser/Playwright关闭→严格相对artifact DTO，整轮位于现有suspended Windows worker/owned Job。公开入口先纯校验四字段，再创建根与worker；父端仅建立绑定原scope的私有回执，probe_path复验后纯Path重建，不stat/read/mkdir。桌面唯一caller的done先验原回执，结束busy不触发DB刷新尾链；未改Windows生命周期和诊断sink。

旧实际公开入口/Qt方法在父PID及迟到换身份成功共3项RED；最终专项40/40、复测40/40、原三job与四history回归110/110，组间不相加覆盖率。覆盖8个静默阶段（含write/close）、子孙进程、原预算、父checkpoint、身份/迟到deadline、schema/恶意IPC、保护或依赖失败、callback阻塞/失败和两类2槽恢复。Qt为实际_probe AST与真实离屏QWidget/signal/event-loop，非整页或视觉验收；Playwright/auth/config/http为虚构边界，真实Windows worker与诊断sink。初轮扩展green_v2 16/37因测试误用内部reason；最终同时断言公开SessionStopped与context原reason，未放宽生产契约，失败证据保留。

Root独立diff/AST复核和20源无导入compile/SHA冻结于_smoking/sec17_probe_20261202/final_source_manifest.json，绑定最新tables ae355696…；测试进程/线程已收尾。该子项不关闭D3或SEC-17，已知12包不减。D1/D2/D7只读复核另确认：D1尚无账户准入/分区，C1可信主体契约仍空；D2跨文件引擎与虚构验收可独立实施，不能整体归为等待C1，四owner及metrics/reader尚待接入；D7仍缺独立FFprobe总资源及DLL/publisher/frozen可信闭包。该审阅未当作运行通过。SQLite句柄TOCTOU自动安全审核拒绝专项及历史清理均未重试。

## 追加现行状态：SEC-17 表格导出caller顺序（2026-12-02）

仅修改 tables.export_excel 的默认路径解析及删除 caller 预mkdir，复用 revision._history_dir 与原 doc_stem；Workbook、DB逻辑、共享sink均未改。实际调用链 export_excel→Workbook→_save_workbook/_atomic_output/reserve_output 验收最终17/17；旧入口4/4提前建目录RED保留。

覆盖默认/显式/根外路径、真实XLSX重新打开及原格式、invalid peak/设备/穿越的零根拒绝、保存前及ZIP写入后取消、实际已用额度拒绝、replace失败保旧、租约存在后才建业务目录及既有sink回归。DB init/connect/workflow与配置I/O为虚构adapter，真实sink/reserve未mock；无网络/SQLite/子进程/真实数据接入。Root复核除export_excel外AST一致，1生产+7依赖AST/无导入compile/SHA冻结于_smoking/sec17_table_caller_20261202/final_source_manifest.json。

这只关闭该caller路径提前创建目录的子项；有效总额拒绝可创建既有.tcdoc-resource.lock，未来metadata/entry、其它writer及DB/WAL不在本批，D4及SEC-17仍open，已知12包不减。测试证据留_smoking，未重试历史受拒动作。

## 追加现行状态：SEC-17 CLI snapshot manifest（2026-12-02）

本批仅接入 import_pending.main --snapshot 的本地清单落盘；D4/C1/D1与SEC-17保持未完成，已知剩余12包。

| 实际接口与边界 | 实现/隔离验收 | 保留限制 |
| --- | --- | --- |
| main --snapshot → _snapshot_manifest_path → make_manifest → _write_snapshot_manifest → revision._atomic_output | 现有只读canonical根、专用中间层范围，producer前及writer前验证；PureWindowsPath设备名/穿越/链接/目录拒绝。逐chunk JSONEncoder继承实际128MiB sink、全根预留、fsync/replace保旧。实际main同套RED 21/25失败→GREEN25/25、零skip。 | producer/读取/认证/上传为虚构边界，不执行真实DB/API；不是全CLI/全writer/OSquota或抗恶意路径交换保证。 |

覆盖非默认配置根与原格式/回执、坏路径零producer和零业务写、真实hardlink/junction、设备名、额度及实际128MiB上限、write/fsync/replace/编码失败保旧、生成后及chunk内身份/取消原对象。后期错误用例断言确实触达指定原生故障边界，未把早拒当作通过。SQLite/auth为0；urllib3导入的_has_ipv6触发1次socket创建尝试，审计在创建前拒绝，无对外请求；不能报告审计网络计数0。

Root复核70个原有顶层定义（除main）AST未变，1生产+4关键依赖AST/无导入compile与字节SHA冻结于_smoking/sec17_cli_manifest_20261202/final_source_manifest.json。config_manager是已测精确共享WIP，不冒称clean-checkout全应用验收。子任务一次清理自有8路径/2191文件/575428519B，保留最终红绿源码、脚本与证据；不动他人活动文件或受拒专项。

## 追加现行状态：SEC-17 修订成员硬截止与主体契约核对（2026-12-02）

本批仅闭合修订／成员四公开调用链的受管进程硬截止；D3、C1、D1 与 SEC-17 整体仍开放，已知剩余 12 包。

| 接口/实际执行边界 | 实现与隔离证据 | 未覆盖/失败语义 |
| --- | --- | --- |
| history.fetch_revisions / fetch_members → fixed worker → ticket/collect/save/_Receipt DTO | 固定 history_revisions/history_members；输入路径/文档/类型有界，原 scope 一次性预算移交，父仅重建 Path 回执、不重绑身份、不重跑 owner。 | 原 owner 为虚构 adapter；未验证真实 SQLite/平台；既有本地提交不整体回滚。 |
| webui_tcdoc_revisions.fetch / maintenance.collect_members → fixed Web worker → artifact DTO → TCDocService/JobManager | fixed web_revisions/web_members；仅相对 artifact，公开入口先校验 key/full，父 job.checkpoint 绑定原 scope；固定状态错误锁存。最终真实受管 Windows worker 回归110/110；fresh-root非法输入3/3；状态线程9/9。 | 实际 JobManager 取消后 error、result=None；拒成功发布，可能已有部分 owner 结果。非完整GUI/Web/计划/frozen验收。 |
| Cookie self → principal → storage账户准入（只读核对） | 已核对官方公开 OAuth 授权/userinfo/返回码文档；未获得内部 Cookie self uid/tinyid 与 OAuth 的可信映射。_VERIFIED_SELF_CONTRACTS 仍空，require_principal 未接 storage，data_dir 未分区。 | C1外部契约及D1实现未完成。OpenID绑定/解绑可能变，unionID文档唯一性限同开发者账号应用；不能自造稳定主体或凭昵称/摘要关联。未请求真实API。 |

证据冻结于_smoking/sec17_history_members_20261202/final_source_manifest.json（5生产+13依赖），含RED、旧107/108失败、最终110/110及3/3和9/9。旧失败是非阻塞close后即时容量断言；最终有界等待自有状态线程后仍严格验worker/status各2槽，未改生产close语义。纯源码AST/内存compile不替代运行验收；owner/config/auth/http为虚构adapter。未触碰真实Cookie/配置/业务数据/用户实例或受拒SQLite句柄专项；未重试受拒清理。C1公开契约审阅全文及SHA回执一并冻结，保持缺口，不冒称D1接线。

## 追加现行状态：SEC-17 桌面正文手动导出（2026-12-02）

本批只闭合桌面正文三个现有动作经两个实际方法落盘的合作 payload 额度，D4 与 SEC-17 仍未完成，已知剩余仍为 12 包。

| 实际接口/执行边界 | 实现与实际隔离证据 | 保留边界 |
| --- | --- | --- |
| _DocPreviewPanel._save_text / _export_each_page → text_exports.export_texts | 新 Qt-free L3 owner，默认目录只读解析；plain DTO/同父目录/去重/2000条/128MiB，编码前字符界限及64Ki字符块精确预核BOM/CRLF；全批先预留后mkdir/temp，全部stage后逐个replace。实际Qt离屏构造与两入口、真实sink最终36/36。 | 逐文件原子，非整批事务；已替换部分保留并报X/Y；非完整GUI/Windows视觉/真实平台验收。 |
| owner checkpoint/effect/reserve与cleanup | 始终guard.check_active后才运行可选callback；停止身份+custom check的旧FAIL已修为任何root/control创建前拒绝。211006B实际分块暂存=整批预留，覆盖并发、旧目标空间、write/flush/fsync/replace、fdopen失败、身份取消、主异常及清理优先级。 | root entry/lease元数据与其它writer未闭合；路径检查是协作预检，不是句柄级抗交换或OSquota。 |

RED中两真实GUI入口在虚构1024额度/已有900B时仍写至2451B与4002B；该证据及后续green_03中35/36的自定义callback缺口保留。最终36/36审计拒绝为空；root复核GUI除两方法外AST一致、L3无Qt依赖。精确2生产/6依赖AST/无导入compile、各源及报告SHA见_smoking/sec17_gui_export_20261202/final_source_manifest.json。应用/config-manager/browser边界为虚构adapter，不外推真实库/API。Web现有导出为响应下载，与桌面文件选择器落盘不同，本批只读核对，不新增writer。测试只在源码副本与fresh虚构root，未触碰真实凭据/配置/数据/用户实例；证据保留_smoking不入库。

## 追加现行状态：SEC-17 文本与原子导出额度（2026-12-02）

本批只闭合非数据库输出 sink 的合作 payload 写前预留，不关闭 D4 或 SEC-17；已知剩余仍为 12 包。

| 实际入口/执行边界 | 实现与隔离验证 | 保留边界 |
| --- | --- | --- |
| revision._json_snapshot / _save_workbook；members JSON/XLSX、tables XLSX、report.build_report实际caller | _atomic_output在业务mkdir/mkstemp前预留128MiB，原累计cap包含Windows文本CRLF；lease覆盖ZIP收尾、flush/fsync、replace及自有temp清理。真实JSON/openpyxl与caller成功/拒绝/根外/取消34/34。 | caller读库为虚构read adapter，未执行DB专项；部分caller提前建目录，未解决全默认路径fallback。 |
| archive.export_snapshot / collector._write_diagnostic → resource_guard.reserve_output | Markdown UTF-8-sig及诊断UTF-8精确payload含Windows换行；默认sink目录在reserve后创建；根外显式输出不误计腾讯根。独立20/20，旧两writer超额RED和helper取消被cleanup覆盖FAIL均保留。 | archive自动上游snapshot_path等仍可先mkdir；诊断失败保留本次owned部分文件。 |
| reserve_output → 既有reserve | 严格peak/check/path，解析canonical根不mkdir；active并发预留、body与reserve后check原异常优先级通过；成功body清理失败仍拒绝。 | 未改既有reserve/_gate/_reserved；lock/lease元数据、新entry名额、其它writer及DB/WAL缺口保留。不是OS quota或恶意路径交换保证。 |

精确4生产/10静态依赖AST/无导入compile、源码及8份报告SHA冻结于_smoking/sec17_quota_20261202/final_source_manifest.json；各组不相加为覆盖率。真实配置、Cookie/账户、业务数据、网络及用户实例均未接入。原子writer的失败保旧结论限发布前，既有DB提交及发布后不可撤销；128MiB是保守预留，可能在实际输出更小时提前拒绝。SQLite句柄TOCTOU先前自动安全审核拒绝专项未重试，历史清理亦未重试。证据保留_smoking不入库。

## 追加现行状态：SEC-17 FFprobe 单源句柄输入（2026-12-02）

本节取代历史“FFprobe仅限制网络、仍可打开嵌套本地路径”的现行状态。D6仅完成标准libavformat IO单源约束，**SEC-17整项仍未完成**；原生解析漏洞、OS文件/网络沙箱、内存与DLL/发布者信任不在本批结论内。

- 实际执行边界：reader_media._video在本地NTFS原生只读目录/文件pin范围内新开source并seek(0)，仅把同一已打开常规文件作为stdin交给FFprobe；固定URL为fd:、protocol_whitelist为fd，不含媒体pathname、不传任意-fd、无file/pathname回退。原固定demuxer/entries、程序pin、环境、20秒合作预算、4MiB输出及严格JSON保留。
- 共享runner默认关闭stdin_file，仅接受精确FileIO或BufferedReader及其精确FileIO raw，验证已打开/readable/not writable/seekable/regular；与任何非None input互斥。保留shell=False/close_fds/挂起→Job→恢复/树回收，runner不seek或关闭caller流。Python rb不能证明native句柄只读、缓冲逻辑offset可不同；此reader实际新开原生只读源且seek0，不把通用参数校验冒称OS访问控制。
- 证据：旧reader合同RED及旧runner未知参数RED保留；runner36/36（34行为及2项限制诊断），旧默认同组10/10，独立真实FFprobe14/14。含>8MiB尾moov MP4/MOV、AVI/MKV/AMR、实际read_media/read_file、fd0 seek、根/嵌套file/http/https/concat白名单拒绝、fd:3拒绝、4MiB输出超限/8MiB对照、pin及post-Popen取消/超时。独立27个owned PID退出、Job成员确认、audit空；runner21个owned直接child及真实孙进程结束、源SHA不变。各组重叠不相加。
- 复核：9种固定demuxer官方8.0完整主源码与通用IO复核未发现标准IO具体绕过；该源码不是本机开发commit，未穷举所有codec/第三方/DV helper。15源码及依赖AST/无导入compile、精确SHA与最终报告冻结于_smoking/sec17_fd_20261202/final_source_manifest.json。runner=6543eb4eeb11f18c7d4101e81a9e9467711e5961fdc5f4bacbcb6faac122d6c4；reader=e8a1e13ad79ea08af0313edb8c561313511c1b7f1ef61c824795a5f3632043a9。本机ffprobe SHA914e635de2360e124f9520f990bbdf3de04b021bff1b07f64867a957b4d3fffe，仅作本机能力证据，非publisher信任证明。
- 已知剩余13→12包：开发5（D1账户分区/旧数据、D2跨文件generation事务、D3全部入口硬截止、D4全writer写前额度、D7原生资源/信任）、外部主体契约1、验收5、受拒专项1。SQLite句柄TOCTOU后续只读专项仍因自动安全审核拒绝而未重试；不是待用户授权。本批只用精确源码副本与虚构媒体，不接真实Cookie/配置/数据或网络、不启停用户实例；证据保留_smoking不入库，历史受拒操作不重试。

## 追加现行状态：SEC-17 音频标签受控隔离（2026-12-02）

本节仅取代下方历史批次中“音频Mutagen仍在主进程”的现行状态；其余历史证据及限制保留，**SEC-17整项仍未完成**。新增audio_probe，reader_media实际音频入口和main最早分流接入；共享music标签实现、图片适配器和其它调用不改。

- 底层边界：本地NTFS父子各自固定源目录/文件与必要程序源码，源最多512MiB，固定私管道请求；音频独立2槽、20秒期限、独立watchdog、自建Windows Job每进程768MiB/总1GiB/最多2进程。14个固定字符串标签和5个有限数字或None属性，单串2MiB UTF-8/总JSON4MiB、严格结构/重复键/深度/节点拒绝；错误固定化、取消原异常保留，收尾不确定保槽及pin，不回主进程解析。
- 最终证据：旧read_media实际入口触发父Mutagen导入的RED保留；实现43/43，独立20/20，后者含真实WAV/FLAC、Unicode长歌词、实际readers.read_file、source main私有入口、真实-S缺依赖、原生pin/Job限额与成员、取消/超时/两槽复用及非音频分派。独立31个owned PID全退出，父decoder imports/audit/quarantine为空。实现故障模块另外保留2个预期隔离槽验证收尾不确定，原生树实际已结束。两组重叠不相加；父Python audit不是OS沙箱。
- 精确来源：audio_probe SHA-256=5bbdae249978aca64a4ca05eba97e32c951473a28806417021a6867e084e91b5；main=0183095b540003d18e6770ff4003df127a839a7b63592d2f045b00d9e9a03ce1；reader_media=7537f3acd527b4c8880301167d63481fb88ea29fefca456d8646d2d2eade07d2。_smoking/sec17_audio_20261202/final_source_manifest.json绑定3生产/7依赖AST与compile及报告SHA；根侧确认reader除_audio、main除音频分流外AST一致。测试中两个包初始化器用空夹具，真实初始化器只做静态核验，不称完整应用启动验证。
- 保留限制：load_tags原有部分异常返回空标签语义，非完整格式验证；音频与图片槽位分别计数；实际frozen、完整原生内存/DLL/发布者信任及OS文件/网络沙箱未由本批验收。没有真实Cookie/配置/媒体/业务数据、平台请求或用户实例操作。测试及失败现场保留_smoking不入库、不清理。
- 已知剩余由14减为13包：开发6（账户分区/旧数据、跨文件generation事务、全部入口硬截止、全writer额度、FFprobe嵌套输入、原生资源/信任）、外部主体契约1、验收5（真实兼容、完整GUI/Web/CLI/计划、frozen、发行隐私/许可、其它OS）、受拒专项1。SQLite句柄级专项仍是自动安全审核拒绝，未重试或替代执行；不计为待用户授权。本轮14:22:31北京时间直连fetch成功，当时本地19/远端0；保留并行main及他人索引，仅精确路径本地提交，不推送。

## 追加现行状态：SEC-17 受控任务、图片交付与媒体读取（2026-12-02）

本节接续下方历史批次，限定更新本轮已实施边界，历史证据保留；**SEC-17整项仍未完成**。用户已明确本地最新及本轮全部剩余开发授权，下面技术和证据缺口不记为待授权。实际22生产文件、完整接口矩阵与证据见[唯一当日日报本节](../2026-12-02_当日总结.md#sec-17-续批受控任务图片交付与媒体读取2026-12-02)。

| 入口 / 实际防护位置 | 本轮实现与最终隔离证据 | 明确未覆盖 |
| --- | --- | --- |
| HTTP/browser → JobIdentityScope | credentialed client首业务前强制self预检、唯一空u、严格JSON及固定API外层状态；网络预检失败/失效/未知/guest零标识永久停止。独立35/35。 | 生产可信self契约表为空；require_principal仍只有定义，实际reader/writer分区未接，不能称账号持久化全部fail-closed。官方OAuth身份没有核实到Cookie self的映射。 |
| collect_all/sync_tables/run_scheduled → job_runtime → main worker | Windows受控worker、2槽/900秒/单进程768MiB/整Job2GiB/16进程、固定IPC、独立watchdog、caller取消、状态线程/队列上限；硬失败旧scope锁存。整scope未消费预算一次性移交，父不续用/重派，根漂移在mkdir前拒绝。实际32/32。 | 仅三入口；manager/Popen/OS阻塞非绝对父返回保证；已提交本地结果可能保留，不是跨文件整体事务。 |
| Web collect/sync → JobManager复制/终态/事件 | 同启动scope的check/effect及caller checkpoint延续至最终发布和lease退出；与既有修订/成员/正文共五类。Web29/29、预算26/26。 | 进程transport为替身，不能代替实际Windows32、完整Web或真实腾讯验收。 |
| GUI/body/version/bridge → image_delivery → Web/clipboard/系统消费者 | 匿名受控TLS目标/逐跳白名单；workerRGBA再自编码无原元数据PNG。Qt raw pixel/默认资源拒绝、迟到回调拒绝与关闭释放，同父窗一额外dialog、剪贴板文件持续pin。新源delivery17/17、raster11/11、Qt离屏13/13及Windows13/13和附加终态/重复窗检查。 | 非完整应用GUI或原件导出验收；实际frozen/编码兼容/其它OS未验。 |
| import_local/三补图caller → pinned read/worker/quota | 单20MiB、摘要/同句柄，转换PNG worker与64MiB生命周期额度；缓存也decode、全根预留和拒覆盖发布。缓存/comment/race按实际读块与网络共享批次输入预算，RED复现缓存漏计后修复，完整导入35/35刷新及独立预算组见最终manifest。 | 未执行真实OpenAPI写入、真实媒体/平台；协作读取预算不是OS总内存/磁盘硬quota。 |
| proofreading.reader_media → image_probe.metadata_image / FFprobe受控runner | 图片metadata固定7键/JSON64KiB/深8/4096节点，父进程不解码；真实worker11/11。FFprobe固定程序和输入、20秒/4MiB输出、严格JSON，接线10/10、实际owned进程8/8。 | 音频mutagen仍主进程；FFprobe嵌套本地输入、原生内存/DLL来源和完整编码未闭环。缺HEIF为导入阻断/边界注入，非原生未安装环境。 |
| resource_guard完整物理根 | DB/WAL/log/report/全部代/stage/残留均核账，加活跃峰值预留，12/12。 | DB/log等全部writer尚未接写前reserve；非OS硬quota/句柄级恶意路径交换保证。 |

最终SHA与无导入AST/compile见本地_smoking/sec17_closure_20261202/final_source_manifest.json；各组重叠不累加。相关两份功能说明同步，最终虚构Qt证据位于Progress/ui/2026-12-02/sec17_*.png。没有真实凭据/配置/业务库/平台或用户实例接入；FFmpeg/FFprobe仅既有本地工具只读pin，owned Job处理隔离虚构MP4。本轮11:04:30北京时间直连fetch成功，当时本地7/远端0，随后main并行提交保留，精准本地提交不推送。

仍缺可信Cookie服务器principal及实际账户存储/旧数据策略、SQLite主库/sidecar句柄级TOCTOU、跨DB/JSON/Excel/Markdown不可变generation+manifest/CAS/固定代reader整体事务、全部任务硬截止与全writer额度、音频/原生媒体边界、真实兼容/完整跨端/计划/frozen/发行隐私许可/其它OS。自动安全审核拒绝了SQLite路径保护后续只读专项（可能网络安全风险/Trusted Access for Cyber），该动作未执行且未替代重试；历史受拒清理也未重试，证据保留_smoking不入库。不能因本节局部绿色勾选SEC-17。

## 追加现行状态：SEC-17 认证响应、SQLite 附属文件与桌面像素预览（2026-12-02）

本轮跨日完成，接续用户对 SEC-17 剩余接口和必要 owner/共享调用链的具体授权；Git 多档连接失败后，用户再次确认“本地最新，继续本地修改与提交”。以下限定更新历史缺口，不删除历史证据；SEC-17 整项继续未完成。生产修改为 15 个文件，全部仅用隔离源码副本及虚构数据验证。

| 接口及调用链 | 本轮底层防护 | 实际证据与结果 | 限定 |
| --- | --- | --- | --- |
| `_SessionClient.request_json(user_info)` → revision / members `_login_user` | JSON/tree 验证后按 user_info 专属契约检查：`login is False` 或严格整数 `12100` 永久 IdentityChanged；未知、非 True、错误/非整数代码永久 SessionStopped，矛盾响应优先拒绝；共享 scope 与兄弟 client 一同停止，安全异常不被附加显示信息回退吞掉。 | identity `principal_review_20261201_8dc5ef08/red_final` 旧版 11/38，`green_final` 38/38；独立重跑同一集成 harness 38/38，另独立严格类型矩阵 1296 组合通过，均绑定 http_api SHA afc83a678959a227f9593d675120d4c55eb68a29d4bde306e940a99fb9272be0。 | 普通 HttpError 仍按原有附加信息不可用语义处理；不是所有网络失败均拒绝的强认证预检，没有把 uid、昵称、Cookie/hash 视为可靠服务器 principal。其它 endpoint 不套此登录契约。 |
| `storage_guard.connect` → archive / revision / members / metrics / tables / images / versions 及迁移备份 | 统一文件型 SQLite 连接入口；连接前检查主库和已存在 `-wal/-shm/-journal` 的祖先链接、reparse、普通单链接类型，连接后复验路径与任务状态；workflow lock 创建前预检。只读使用受控 Path URI；images.stats 显式关闭，metrics 配置/row_factory 失败也关闭。 | `_smoking/sec17_followup_20261201/sidecars_setup_final_report.json` 7/7，含 15 owner×sidecar 硬链接分支、15 目录分支、普通活动 WAL、readonly 拒写、连接后停止、版本只读源及连接关闭；`storage_setup_final_report.json` 40/40。新增配置失败用例同 harness RED 7 中 1 失败→GREEN 7/7；独立复核 8/8，其中身份矩阵不另计为独立 1296 个方法。连接全关、network0、audit[]。 | 只拒绝被检查时已存在且被观察到的不安全文件；未提供 SQLite VFS/原生持柄 no-follow，路径交换及 sidecar TOCTOU 仍未闭环。FULL/fsync 不代表实际断电耐久。 |
| Windows `image_probe.raster_image` → `preview_images` → Qt 正文 / 采集版本内嵌图片 | 原始压缩图仅在既有 Job 受控 worker 校验全帧后转为首帧 RGBA；父进程严格验证元数据、stride、精确长度，Qt 只用原始像素构造并 copy。单图边长≤2048、≤4194304 像素/16MiB，单预览≤200图/64MiB，进程级像素/拷贝保守账本 256MiB。拒绝默认 file/data/网络/qrc/未知资源回退；切换、关闭、销毁取消并释放，迟到回调不发布旧资源。 | `images/qt_raster_20261201` 主11/11、扩展6/6（真实worker协议拒绝、双槽、超时、Job内存与进程数限制）；旧metadata/wrapper 31/31；当前root依赖的保存→导出→版本组合18/18。独立 `raster_review_1201/final_green_01` 13/13，真实Qt绘制拒绝data/file。先RED复现父wrapper保留导致像素账本残留，以及None允许Qt默认解码，修后同边界GREEN；最终quota/quarantine均0。 | 20秒预览是合作检查，单worker至多10秒；版本仍先走既有metadata probe，再做RGBA worker，前段读取不能硬抢占。256MiB不是全应用RSS硬限制；Job不是文件/网络OS沙箱。外部原图、导出、剪贴板桥及Web浏览器解码不在此Qt预览闭环内。 |

- 源码冻结：`_smoking/sec17_followup_20261201/final_source_manifest.json`；15生产源与5个未改依赖 AST/无导入编译20/20，当前源码与各组复制源SHA一致。图片三方冻结与独立报告见 `raster_review_1201/freeze_comparison.json`；存储与身份独立报告见 `review_20261201_b6182a/review.md`。各组有重复和交叉，不相加作独立测试总数或覆盖率。
- 隔离与留存：真实Cookie/登录快照/账户/配置/业务库、腾讯线上与用户实例均未接入；自建隔离进程按对应报告收尾。测试基座与红绿证据按用户授权长期保留_smoking，不入库。独立存储review仅清理自有两个虚构SQLite目录的命令在进程创建前被自动策略以`blocked by policy`拒绝，0删除；图片组清理自有clones/__pycache__也在进程创建前被同策略拒绝，0删除。不重试、不换工具绕过，也不重试历史受拒实验/清理。
- Git：本轮远端未验证，按用户确认本地最新在共享main继续；保留其它聊天提交、WIP及暂存。仅提交本轮15源、功能说明、专项本节与12-02唯一日报本节，不纳入他人guide说明行移动；不push、改版、构建、tag或Release。
- **仍未闭环**：可靠服务器principal/账户分区；恶意路径及SQLite sidecar句柄级TOCTOU；跨DB/JSON/Excel/Markdown的不可变generation+manifest整体事务；全job硬截止、含DB/WAL/log/report的全数据根额度；bridge原始图片调用链及外部查看器的独立边界。真实Cookie-only/localStorage/API/CDN/编码兼容、完整GUI/Web/CLI/计划、frozen构建发行隐私/许可与其它OS均未验；非Windows worker仍失败拒绝。既有提交/发布及在途请求不可撤回。

## 追加现行状态：SEC-17 身份租约、协作存储与受控图片解码（2026-12-01）

本轮接续用户对 SEC-17 剩余接口及必要 owner/共享/L3–L5 的明确授权。以下结论限定更新下方历史记录中已被本轮替代的缺口，不删除历史证据；SEC-17 整项继续未完成。本轮仅代码与虚构数据隔离验收，没有真实账户或线上操作。

| 接口/实际调用链 | 本轮执行边界与底层防护 | 实际隔离验证 | 限制与未覆盖 |
| --- | --- | --- | --- |
| `auth.cookie_identity_snapshot/lease` → `session.JobIdentityScope` → HTTP / browser | 不可变内存身份、受控 repr、统一管理器线程及跨进程租约；scope 固定 epoch/文件版本，识别协作 A→B→A；只在以后用户显式成功保存时更新代次，不迁移旧值。请求发送/响应头持租约，body 不长期占用；401/403 永久分类停止。900 秒及请求/字节/解码等计数在同 scope 累计，浏览器 context 受控且限制未知网络。 | 身份主组17/17、transport12/12、独立review8/8，真实虚构 manager 的线程/子进程互斥；四身份源冻结 SHA 最终复核一致。 | 仅协调参与协议的 manager writer，不阻止非协作写入、恶意替换锁目录或撤回在途请求；未证明服务器 principal，不能把 Cookie/hash 当持久账户键。 |
| 四 owner `capture_ticket` → collect → `save(expected_generation)`；history / collector / job / Web 用例 | 文档键在建目录/加锁前严格类型、格式与长度校验；generation 为 SQLite 正整数 int64，溢出拒绝。正文、表格、修订、成员网络前签票，保存 CAS 拒绝过时结果；表格 unchanged 也复验。本地私有回执不信任远程 generation，完整 workflow gate 覆盖保存至派生输出，安全错误不降为普通取消或成功。 | 最终精确提交组合 owner40/40，caller33/33（另2个旧版 RED 观察单列）；最新编排只读复核8/8，含实际抽取 `_run_scheduled` 的 quota 原异常透传及后续动作0。 | 代次不是账号分区；多批次列表可跨时点；锁只约束参与方，不构成多文件整体事务。 |
| revision / members / archive / tables / metrics SQLite 与备份 / JSON / Excel | 线程与跨进程可重入 DB 工作流锁；已知 schema 严格枚举，未知/未来结构在修改 DDL/journal 前拒绝。固定迁移单事务，独立 `.pre-sec17-*` 备份保留既有旧版文件，逻辑摘要一致才复用；BEGIN IMMEDIATE 后再核对。commit/replace 持身份租约，FULL/fsync；成员 incomplete 拒绝。页面/记录/统计及三个指标数据集在各自单读快照物化，关闭 DB 后生成 Excel，平台文本固定文本单元格。 | 上述40/40覆盖真实 SQLite、跨进程锁/CAS、旧库迁移、未知结构字节不变、备份冲突、写入/发布失败保旧与离线零身份；最终纯 tables blob 的 images→tables→Excel→versions18/18。全部连接关闭、网络0、audit0。 | 不是多 DB/JSON/Excel/Markdown 原子事务；FULL/fsync 和异常退出不代表实际断电耐久，未解决 SQLite sidecar/VFS 恶意路径交换。 |
| `body_images/images/versions/webui_tcdoc_body` → `image_probe` → Windows Job | 主进程 stdlib gateway，只传图片字节和数字策略；spawn decoder 独占 Pillow，全帧 seek/load，不读改主进程 Pillow flags。默认10秒、最多256帧、单帧5000万/累计2亿像素；每应用进程2槽。先暂停创建→assign Job→resume；每进程768MiB、Job1GiB、最多2进程，超时/取消只终止自建树并确认收尾，否则隔离槽位。非 Windows/缺安全依赖拒绝。 | 图片主组15/15+probe16/16、网络/额度12/12、图片库7/7、限额5/5；最新依赖组合共享/精确提交候选分别18/18，同一18场景重复；最新Job/双进程索引5/5，审计空且自建进程收尾。 | 资源与生命周期隔离，不是文件/网络 OS 沙箱；2槽不是机器全局配额；Qt 显示仍可能原生二次解码；真实 frozen 构建仅有代码分流验证。 |
| `resource_guard.reserve` → 图片/正文图片/采集版本；正文 index | 三树默认4GiB峰值预留；受控主锁与每预留 OS 锁，实际文件/残留part/tmp/活跃预留保守核账，失锁后回收协议元数据但不删历史资源。核账有条目/时间上限，静态reparse/hardlink拒绝；cleanup gate失败仍关闭租约。正文发现起120秒/单页128MiB共同预算，HTTP与缓存逐块计费，页面内异常亦保留已读计数；计数协议异常或内容长度不符失败拒绝，无法证明计数即停止后续图；失败不退额度，短Content-Length先拒绝再超写；index跨进程锁覆盖读合并至replace。 | 资源20/20，cleanup原实现泄漏句柄RED→GREEN（下一次核账可回收）；正文页预算RED旧版读取130MiB突破128MiB，修后25/25与独立32/32，64次共128MiB后第65次不请求；最新组合18/18与Job5/5含真实双进程索引合并、quota停止及过时保存后五业务表和PNG/XLSX/tcdoc SHA全保全。 | 不含DB/WAL/log/report，不能称全数据根配额；静态路径检查不是句柄级抗恶意junction交换。 |
| Web 三类任务 → `bind_publication_guard(check,effect)` → result / state / finished | 原身份租约延续至业务返回后的复制、保存及最终可见状态；state lock下发布，租约进入/退出失败均清result/files并拒绝成功，结束释放身份引用；旧check-only兼容、未绑定任务零新增身份读取。 | Web最终13/13，含虚构真实manager并发writer、deadline/cancel/error与三个service入口；两个文件冻结SHA复核一致。Qt相关两tab11/11（真实PySide6/offscreen、完整页面源码，虚构app/config/owner）；总身份读取60，其中离线身份读取0。 | 不撤回已完成发布，不代表真实HTTP/前端/原生浏览器或全GUI验收；Qt用例不是生产线程池与真实SQL组合。 |

- 最终精确来源：`_smoking/sec17_completion_20261201/root/final_snapshot.json`，25个生产文件及1个既有依赖复制、AST/编译26/26；纯 tables 提交候选 SHA=`a413cbdf37b30ee5bdab03ec358f09a46b926bb793e96022f78822ea00bf63c2`，共享源码另保留他人工作表标题修复。guide同样保留他人说明行但从本任务提交排除；本文件其它任务两处修改已由共享main先行提交，候选以最新HEAD重合并保留。
- 精确提交组合复验：`storage/final_exact_root_report.json`（40/40）与 `root/callers_0274a67c26164811934e36bd0a98040d/report.json`（33当前通过+2旧版RED观察），均相对上述证据根。存储追加输入边界同harness旧版40组出现55失败/5错误，修后两轮40/40；subTest失败数不是独立用例数。
- 图片最终组合索引：`images/page_budget/final_36ab02bc72f4426bb1dae6cb1c743dc2/page_budget_final_manifest.json`；历史17/18报告保留，原因是夹具误认为save_doc会写doc_meta.rev，最终改用专用StaleCaptureError及五表/三工件全保全断言。最终body SHA为2a02c3c9395c509b289f7d596a26bf25f9dae83d4ebcc116251ec9be9c951e26；页预算25/25、独立实际函数32/32、实际inline JS隔离执行6/6及图片主组15/15、共享/精确候选组合各18/18均绑定该源。旧Job/索引5/5绑定未改实现；既有图片55项与新增组合存在重叠，不相加作独立用例数或覆盖率。
- 最新root审阅：`identity/final_root_1796132177596383700/report.json` 8/8；它的tables快照早于最后输入装饰器delta，仅用于未变的root编排/身份/Web检查。最终tables由40/40、18/18与33项精确组合覆盖。Qt11/11、身份组与Web13/13仍各自绑定冻结源码，不冒充新全应用回归。
- 隔离与留存：只复制选定源码，所有配置/目录/账号/数据均虚构，真实Cookie/快照/配置/业务库、腾讯线上与用户实例均未触碰。历史拒绝的清理不重试，保留本任务脚本、红绿报告和虚构证据，不提交_smoking或测试产物；不push、构建、改版本、tag或Release。
- **仍未闭环**：可靠服务器principal与账户分区；句柄级抗恶意路径/SQLite sidecar TOCTOU；跨文件不可变generation+manifest整体事务；全job硬截止与全数据根配额；Qt二次原生解码隔离。真实Cookie-only/localStorage/API/CDN/编码兼容、真实平台/完整桌面-WebUI-CLI-计划链、实际frozen构建、发行隐私/许可与其它OS均未验，当前图片worker非Windows明确拒绝。上述限制阻止SEC-17整项勾选。

## 追加现行状态：桌面与 Web 本地列表单次加载同快照（2026-12-01）

本批接续 `cf217c18`，仅修改两个 owner、新增 `history` 本地读用例及桌面/Web 四处列表调用，沿用用户已明确的 SEC-17 剩余接口与必要 L3–L5 授权。下方历史“页面仍分别 loader/meta”的状态由本节限定更新；一次加载的三元组自洽，不将桌面多次滚动追加宣称为固定快照会话。

| 接口/实际调用链 | 风险与底层实现 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| `revision.load_rows_with_meta` → `_read_rows/_read_meta` | 同一初始化、短连接与 `BEGIN` 完整物化 rows/total/meta；复用既有SQL、映射、路径/身份保护与连接收尾。 | 主组41/41；本接口新旧schema×离线/scope四种真实writer竞态全部同代；原生COUNT/rows/meta拒绝与身份停止不返回成功。 | 旧独立load_rows/meta接口仍各自读取；不提供跨调用持久快照。 |
| `members.load_users_with_meta` → `_read_users/_read_meta` | 同一事务取得active名单、总数与元数据，返回先经过with退出和存储装饰器最终复验。 | 同41项中对应四种真实竞态、空/缺meta、limit、原生拒绝、实际close后停止全部通过。 | total与平台records原口径不合并；未知旧schema/原子身份提交未验。 |
| `history.load_revisions/load_members` → 唯一owner | Qt-free普通薄用例，原参数转交，不新建任务身份、不用采集回执check_result处理读tuple。 | 完整调用链64/64和独立10/10覆盖参数、真实存储装饰器、离线零身份及错误传播；独立组另以真实SQLite读回。 | owner实际SQL并发另由41项证明；调用组数据函数为可控替身，不是网络/完整业务验收。 |
| 桌面 `_load_more_revisions/_refresh_members` work → history | 局部导入同一用例，一次得到原三元组，保留limit/offset、空文档、apply/render与失效结果抑制逻辑。 | 上述64项实际闭包；完整TcDocPage源码+真实QApplication/offscreen相关两tab构造/加载/渲染/错误/空文档7/7，离线身份读取0、事件收尾。 | 虚构app/config与主题/sort/FlowLayout/Skeleton等表现依赖；使用完整冻结TcDocPage/BasePage源码；非原生主题/全GUI或真实线程池。多批次追加可跨时点。 |
| Web `TCDocService.revisions/members` → history → owner | 保留原文档strip/空键拒绝、limit clamp与rows/users、int(total)、meta字段，单次调用共同快照用例。 | 64项完整冻结服务方法与独立10项精确AST方法执行覆盖正常/空键/边界与失败；根侧AST仅允许两方法变动。 | 未运行真实HTTP服务、路由/前端或浏览器；页面接入/布局对齐未新增验收声明。 |

- 主组同harness SHA-256=`51bba52c88e3c80c71e0a39f10a0a2abbf8b5c15985967a0dbd76ce905f1eec1`：旧组合41项33通过/8预期失败/0error，新接口41/41；相同generation断言，入口显式legacy→snapshot。绿测82/82连接关闭、10次rollback、8独立writer真实commit，三次共24PID只读复查无残留；audit/回调/线程为空。close异常在实际close后注入，不冒充原生OS close失败。
- 证据根 `_smoking/sec17_page_snapshot_20261201/`：`storage_review/red_complete_report.json`、`green_complete_report.json`、`source_verification.json`、`writer_process_snapshot.json`与`REVIEW.md`；`caller_review/final_report.json`指向64/7两组报告与副本；独立`independent_review/final_verification.json`为10/10。根侧`root/ast_preservation.json`与`root/frozen_verification.json`核对冻结来源、原实现保留和资源事实。各组有重叠，不相加作覆盖率；首轮offscreen方框字体图和夹具过程证据保留。
- 精确SHA-256：revision=`9daa6267e701cbd6a66de623e4d6106bcf0cf91646a1fac11989f0bf648e2c7f`；members=`18b65fdd2ed4c381b08d5f0c8978b21204ecc110a96ad3aed09d1ce0f329a2a1`；history=`89266110f99d7a69107a89d6c36c63b8943265fab4ac40fd172381bb87eaf0f3`；desktop=`7e4388561c48e492006e689b080a7e8c642302f503165a839bca721be9bb678b`；Web service=`6ccffcc4eec36985c4c9189c1039008d7f39dacac7045d42db96e6e062d87a6f`。原owner函数、schema/迁移/Excel/发布AST不变；不把前批旧哈希测试改标为本批全回归。
- 隔离留存：完整选定源码副本、虚构config/session/owner/app、真实SQLite与离屏Qt；Python audit hook不是OS沙箱。不接真实Cookie/快照/配置/业务数据、腾讯线上或用户实例；不改核心八模块，不push/构建/发布。本批测试与虚构产物按既有授权保留，未尝试清理。
- **SEC-17仍未完成**：多批次固定代际、最后检查到请求/commit/replace/发布原子性、ABA/路径TOCTOU、跨进程发布CAS/互斥、owner账号原子提交/账号分区/DB单writer、全job硬期限与磁盘总配额、未知旧schema/断电持久性、真实平台/完整桌面-WebUI-CLI-计划链与构建发行隐私许可。

## 追加现行状态：修订与成员分页、Excel 及增量判断一致快照（2026-12-01）

本批接续 SEC-17，仅修改 `tcdoc/revision.py` 与 `tcdoc/members.py`，沿用用户本次清单内实施及必要 L3–L5 授权。下方前批“loader/Excel 一致性仅静态发现”的状态由本节限定更新；没有修改桌面/Web 调用方或界面，SEC-17 整项仍未完成。

| 接口/实际调用链 | 风险与底层实现 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| `revision.load_rows` → `_read_rows` → COUNT/rows | 原先总数与记录可能跨代；首次 SELECT 前经既有 `_sql` 开 `BEGIN`，私有读取器复用同一连接/快照，保留原 SQL、字段、排序、limit/offset 与返回签名。 | 与下列接口共用最终 **100/100**；原版同一 harness 为 80 通过、20 个并发断言失败。此接口新旧 schema × 离线/任务 scope 的真实独立 writer 在第二 SELECT 前提交 B，返回仍为 A 的总数及记录。零/单条/负 limit、offset/负 offset、第二 SELECT 原生拒绝、身份停止与连接收尾通过。 | 只保证一次 loader 内一致，随后另行调用 `meta` 的页面展示仍可能跨代；没有改变既有负 limit 语义或新增查询限额。 |
| `members.load_users` → `_read_users` → active COUNT/rows | 同型 `BEGIN` 固定 active 名单与总数；复用原权限/昵称排序和字段映射，不另开连接或初始化数据库。 | 上述 **100/100** 包含四种真实并发场景、已知旧 schema 迁移、排序/limit、正常/空库、原生查询拒绝和身份变化；成员 owner 独立兼容/安全 **10/10** 另验 active/其他文档过滤、映射、公式文本与默认导出路径。 | 不把接口返回 total 与独立元数据中的平台记录口径强行合并；跨调用展示一致性未实现。 |
| `revision._load_known` → known rows / last_ts | 原先 A 已知记录与 B 最新时间可能混用并影响增量停止判断；首次 rows 查询前开读事务，两次查询共用快照。 | 上述组中四种真实并发场景均从原失败转绿；正常/空记录/缺失元数据、第二查询原生拒绝、查询中/实际 reader 关闭时换号均覆盖。 | 只固定本次增量判断输入，不保证网络采集期间外部数据库不再变化，也不保证采集/保存跨系统原子性。 |
| 两模块 `export_excel` → 同连接 rows/meta → Workbook / `_save_workbook` | 各自初始化一次，在同一 `BEGIN` 中调用本模块私有读取器取得主表与说明，离开连接上下文后再创建工作簿；不再调用分别开连接的 public loader/meta。目标、样式、单元格字符串防护及原子发布代码保持不变。 | 上述组真实读取最终 xlsx 主表与说明，四种并发组合/模块均为同代；原生 authorizer 拒绝、SQL/reader close/ZIP write 身份失效、Windows 实际占用致 replace 失败均保留旧输出。成员 **10/10** 另验 Workbook 构造前连接关闭、公式文本及默认路径。 | 不保证多个导出进程按最新批次发布；已发布文件不因后来身份变化撤回，文件路径 TOCTOU 与发布 CAS 未完成。 |
| 两模块 public `meta` → `_read_meta` → 单 SELECT/原映射 | 仅抽出同连接读取器供 Excel 复用；public meta 仍各自初始化、短连接、单 SELECT，保留原缺失/非法 JSON 回退和字段。 | 主组覆盖缺失元数据，成员 **10/10** 核对映射/非法 JSON；根侧 AST 核对原 SQL、元数据转换、public 签名及 Excel target 至发布后缀一致。返回表达式须先经过连接退出与身份复验后才能返回。 | 两个 public API 先后调用仍不属于同一个数据库快照；本批不提供跨调用快照会话。 |

- 精确来源 SHA-256：revision=`ef7ca39b779116f5ecc9098ce3df755524b295a3cf8ebe4d4e33ca1b9d26e731`，members=`615d16788efe136989b2a7739fc913aed2ed8713217b68261b655ea3dee5c2e3`。session/http_api/browser_identity 三依赖与主组冻结副本和报告一致。红绿最终 harness SHA=`f3949f5abecabdec9bab907cbf367149b4ad90d392cac3207c580e2ccde295b9`，没有通过放宽断言修绿。
- 证据根：`_smoking/sec17_snapshot_reads_20261201/`。主组 `storage_review/red_complete_report.json`、`green_complete_report.json`、`source_verification.json`、`REVIEW.md`；成员 `member_owner/candidate/fd834f1ad9554fc18c9c5fce493b49c2/report.json`；独立 `independent_review/report.json` 与 `REVIEW.md`；根侧 `root/ast_semantic_preservation.json`、`root/frozen_verification.json`。原20/90项中间结果保留，最终100项已包含这些范围；100、58与10组范围有重叠，不相加作总数或覆盖率。
- 独立兼容与退出复核：最终 **58/58**，包括28项正常读取 DTO 精确对比、8项真实 Excel 全单元格/样式/说明对比、1项离线零身份读取、7项实际连接/SQL形状及14项真实复制 JobIdentityScope 在 SELECT 后/原生 close 后失效；234/234连接关闭、7次 rollback、22个 Workbook，审计拒绝及临时文件为空，旧输出保留。报告与 REVIEW 位于 independent_review/，报告 SHA-256=`f20a8d02bf24ed05157621021e68813e7f7ff6d04d75577170532c9eae5a3316`。首次准备导入因虚构 tables 依赖缺装饰器而停止、尚未执行用例，补齐夹具后在新目录一次通过；未执行的可选 BEGIN 拒绝准备脚本不计入证据。三组范围重叠，不相加作总数或覆盖率。
- 主组使用完整源码副本、虚构内存身份/config、真实 SQLite/旧库迁移/OpenPyXL/ZIP 与独立 writer；绿测 200/200 连接关闭、33 次实际 rollback、20 个 writer 退出、2 个原生锁关闭；审计拒绝/回调错误/残留线程均为空，无 `.tmp` 及 OpenPyXL 临时文件残留，实际数据库与导出证据保留。所有阶段80个 writer 后续只读进程快照均已退出。Python audit hook 不等于 OS 沙箱。未读取/复制/改动真实 Cookie、快照、配置/业务库或腾讯线上，不启动/关闭用户实例；测试证据按本轮既有长期留存授权保留，未尝试清理或重试历史拒绝动作。
- **仍未完成**：桌面 `pages/tcdoc.py` 的两个列表 work 与 Web `services/tcdoc.py` 列表 DTO 仍分别调用 loader/meta，跨调用展示可能不一致；最后身份检查到请求/commit/replace/发布的原子性、ABA/路径 TOCTOU、跨进程发布顺序 CAS/互斥、账号分区/DB 单 writer、全 job 硬期限/磁盘总配额、未知旧 schema/断电持久性、真实平台/完整桌面/WebUI/CLI/计划链及实际构建发行隐私/许可审查仍缺。

## 追加现行状态：腾讯文档修订一致快照与图片读取边界（2026-12-01）

本批接续 SEC-17，生产范围为 `tcdoc/revision.py`、`tcdoc/body_images.py`、`tcdoc/versions.py` 与既有 Web L3 `webui_tcdoc_body.py`，沿用用户本次清单内实施及必要底层授权。只验收下列局部执行边界，既有身份检查继续保留，SEC-17 整项不勾选。

| 接口/实际调用链 | 风险与底层实现 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| `revision._write_json_snapshot` → rows/meta 两次 SELECT → JSON 原子发布 | 通过既有 `_sql` 在首次 SELECT 前开启读事务，使记录、标题、作者与抓取时间共用 SQLite 快照；复用原连接收尾、身份检查与发布保护。 | 旧版 22 项中 4 个真实多进程并发断言失败；当前 **22/22**。含新旧 schema、本地/任务身份、原生查询拒绝、Windows 真实发布占用失败；22/22 reader 关闭、6 次 rollback、8 个红绿 writer 已退出，无审计拒绝或残留线程。 | 不保证跨进程旧快照不会后发布；members/revision 的 COUNT→rows 与 Excel rows/meta 跨连接一致性仅静态发现，尚未修复或复现。 |
| `collect_page_images` → 缓存/新图/已有内容目标；`_inspect_image` | 缓存与新取字节共用单页 128MiB 预算及 120 秒观察期限，读取/获取/解码后复验，失败不退额度；缓存和已有目标单次最多读取 `MAX_BYTES + 1`。解码前后观察到宽松截断模式均拒绝，不改全局 flag。 | 原预算 **26/26**；包含原组的扩展 **32/32**，审计违规 0。扩展旧版 31 项中 4 失败；真实 `open` 后追加文件验证有界读取、拒绝保旧且无 part，宽松模式坏图/有效图拒绝及解码后模式变化均覆盖。 | 预算覆盖图片输入与协作检查，不是原生 I/O/解码硬抢占或全局磁盘配额；已有目标比对读取有单图界限，不声明所有文件读取累计字节封顶。 |
| `versions._image` → `_Assets.add` / `read_asset` → 版本 ZIP 留图/历史读取 | 结构与字节/像素限制后实际重新打开并解码首帧，拒绝无法解码的截断图片；宽松截断模式在入口及解码返回后拒绝，不修改全局设置。 | 与下一行共用独立最终 **33/33**，根侧复跑 **21/21**；真实 Pillow、文件与版本 ZIP。旧版扩展 25 项中 4 个入口宽松模式坏图断言失败；最终含 PNG/JPEG/BMP/GIF/WebP/可用 AVIF、实际 load 后模式变化。 | 只验首帧可解码，不是全部帧、全部格式完整性、Pillow 漏洞/许可或原生硬期限验收；全局开关观察间 ABA 未证明。 |
| Web `read_image` → 已登记图片路径 → 字节读取/校验/返回 | 实际读取改为 `MAX_IMAGE_BYTES + 1`，将解压炸弹警告视为错误，verify 后重新 open/load 首帧；入口及 load 后拒绝宽松截断模式，沿用固定错误。 | 上述 **33/33** 与 **21/21** 包含 Web 路径，含 stat/open 后文件增长、恰界/超字节/超像素、bomb 警告、截断图片、正常/宽松/恢复严格模式。 | 是既有 L3 执行边界验收；没有新 UI/路由，无完整 Qt/Web/浏览器交互或真实平台验证，路径 TOCTOU 仍存在。 |

- 精确来源 SHA-256：revision=`0c85d9ed394b2147370bcb560f5bee6f22cd570405c2e0497207c3a444338874`；body_images=`b36d33e6caab63e6fe292e6ed3273eac8e2d696c9059c884aff4db2abe10cb75`；versions=`229f27842111ce8482d4b4111a08f2d9b054cf65358e4e7c923ec9675e649b38`；Web body=`7a937f13000cfec2e73ee071b6a1a3e95b216e45511104150e58fe9cf96a3283`。存储依赖 http_api/session/browser_identity 与本组冻结证据逐份相符；根侧最终静态核验记录 `_smoking/sec17_finish_20261201/root/frozen_verification.json`。
- 证据：`_smoking/sec17_finish_20261201/storage_review/green_current_report.json`、`verification_summary.json`；`image_review/candidate/0a6c47e7921242e3a5d2bec7f650ba5d/report.json`；`decode_review/final_postcheck/report.json`；根侧 `_smoking/sec17_remaining_20261201/root/delivery_final_20261201/report.json`。各组有重叠，不相加为总用例数或全软件覆盖率；同目录红测/中间候选及 REVIEW 保留。
- 隔离与留存：选定完整源码副本、虚构配置/身份/DOM/SQLite/图像及自有输出；真实 Pillow/SQLite/ZIP，无腾讯线上、真实 Cookie/快照/业务数据或用户实例操作。Python audit hook 不是 OS 沙箱。两个自有虚构测试输出目录的清理被自动审批审查拒绝，原因为 `blocked by policy`；删除未执行、未换方式重试，100 个文件共 1,557,684 字节保留，详见 `storage_review/cleanup_summary.json`。其余测试证据按既有本地长期留存授权保留。
- **仍未完成**：最后身份检查到请求/commit/replace/发布的原子性、观察间 ABA、路径 TOCTOU、跨进程发布顺序 CAS/互斥、账号分区、DB 单 writer、全 job 硬期限/磁盘总配额；本节静态发现的 loader/Excel 一致性；未知旧 schema 与断电持久性；真实腾讯登录/接口/CDN/编码兼容、全部动画帧/原生组件安全、完整桌面/WebUI/CLI/计划链、实际构建及发行隐私/许可审查。

## 追加现行状态：腾讯文档 Web 任务结果与最终发布身份（2026-12-01）

用户本次明确「授权并继续」前批指出的通用 JobManager 发布缺口；生产只改 `webui/jobs.py` 与必要的 `webui/services/tcdoc.py`。仅 revisions、members、body 三类任务显式接入，复用业务最初的同一个 `JobIdentityScope.check`；未接入任务不读取账户状态，不按 kind 自动扩大到核心八模块。本节限定取代下方历史记录中“业务返回后完全没有身份检查”的状态，SEC-17 整项仍未完成。

| 接口/实际调用链 | 风险与底层实现 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| `TCDocService._start_admin(identity=True)` / `start_body_fetch` → `bind_publication_guard(scope.check)` | 单次显式绑定原 scope，退出 ContextVar 后仍复用其失效锁存；非 callable、重绑、异常或非 None 返回均拒绝。不新增 http_api/browser_identity/job owner 变更。reports 保持离线。 | 实际服务闭包及 JobManager **26/26**，原版同组 21 failure、0 error；三入口正常、业务返回后 limits/copy/最终结果窗口换号、取消与恢复原票、运行中轮询、服务锁释放均验。 | 业务 owner、账户、网络、配置为虚构替身；不是全应用或真实腾讯兼容验收。 |
| `Job.result` / `_check_result` / `_run` → 结果复制、最终状态与 `_finished` | 结果私有复制前后、业务返回/资源扫描后及最终状态前后检查；观察失败永久锁存，清 result/files，拒绝下载和成功回执。结束后释放 callback，完成历史不因后续换号追溯失效。 | 真实 http_api/browser_identity/隐私代码的独立矩阵 **41/41**，最小原版真实红转绿；含6个发布窗口、吞错恢复、实际输出关闭后、初始 result、隐私拒绝、引用释放和未接入零身份读取。 | 最后检查→Event 发布非原子；观察间 ABA、已提交保存/发布不可撤回。安全检查本身同步执行，可能阻塞。 |
| 最后 guard → deadline/resource/cancel → 最终资源终态 | guard 返回或抛错后，已绑定任务再核期限与取消；资源原因及固定资源错误优先，失败仍释放槽位。未接入任务不增加此分支。 | 独立最终组合 **8/8**，含跨 deadline、已有资源失败、取消及异常/返回值；每例失败后同 manager 的下一任务成功。候选1在41项中5失败、8项中5失败，修复后按相同严格断言全绿。 | cooperative 检查不是线程/原生 I/O 硬抢占，不证明全 job 硬时限或全局磁盘总配额。 |
| `Job.public()` → HTTP 轮询 DTO | 仅 active 且已绑定任务隐藏临时 result；不从轮询读取身份，scope 不进入 DTO。非绑定结果与完成历史口径保留。 | 上述服务组覆盖各入口；独立精简复核 **30/30**，其中10组未绑定任务与原版逐字段相等，另5项复核最后 guard 期间期限/资源/取消。精简组使用假隐私依赖，不能代替前两组真实隐私验证。 | 日志历史、已完成存储及既有历史任务不做追溯撤回。 |

- 精确来源：jobs SHA-256=`cb3bbddf8434a434ebc47d9cd5c628d25e2c4bbd1a1eafa49a7d715fb7b5cda8`；service=`718b4edae05438bcf056f9f876f3016eb7417a9929441ca2689246d145aab647`。证据在 `_smoking/sec17_job_publication_20261201/`：`service_reviewer/root_candidate2/report.json`、`storage_reviewer/green_matrix3/report.json`、`storage_reviewer/finalization_green_candidate2/report.json`、`static_reviewer/candidate2_report.json`；各组边界不同且有重复，不累计作覆盖率。原版/中间红测与环境夹具错误保留。
- 隔离：选定代码副本、虚构 session/config/owner、自有输出与线程；服务/真实身份矩阵的 audit 违规与存活自有线程均为空。Python hook 不是 OS 沙箱，精简复核无 runtime audit hook。不读写或复制真实 Cookie/快照/配置/业务数据，不访问腾讯线上或用户实例。无额外目录清理；测试调用自身 manager.close 收尾，保留冻结源码、脚本和红绿报告，不重试历史被拒清理。
- **仍未完成**：最后身份检查到请求/commit/replace/发布的原子性、ABA与路径 TOCTOU、owner 账号绑定提交、跨进程互斥/账号分区/DB 单 writer、全 job 硬期限与磁盘总配额；真实平台/Cookie-only/localStorage/API/CDN/编码、恶意图片/Pillow、原生浏览器/完整 Qt/WebUI/CLI/计划/全 GUI、实际构建与发行隐私/许可审查；未知旧 schema及断电持久性。

## 追加现行状态：桌面与 Web 历史任务身份及存储边界（2026-12-01）

本批继续 SEC-17，生产范围为 `tcdoc/history.py`、桌面 `pages/tcdoc.py` 的两个历史采集入口、`tcdoc/revision.py` / `members.py`，以及用户本次明确授权的三个 Web L3 用例和 `webui/services/tcdoc.py`。下方历史节中的独立 collect→save、preview 后缓存/DTO 缺口由本节限定结论取代；通用 JobManager 的最终成功发布仍未闭环，SEC-17 不勾选。

| 接口/实际调用链 | 风险与底层实现 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| 桌面修订/成员 work → `history.fetch_revisions/fetch_members` → collect/save → done | 固定文档输入副本，验证可信 HTTP 来源、路径与文档键；同步嵌套复用任务身份，状态回调安全停止锁存。回执只在私有内存属性保留 scope，排队 done 在原成功逻辑前调用 `check_result`；普通上游错误固定化。 | 原 6 项有 5 failure，最终 **6/6**；排队回调/回执/链接兼容 **18/18**，含真实 QCoreApplication 排队信号但使用假页面。独立内存复核另 **16/16**，AST 确认原 done 后缀及 work 参数保留。 | 不构造完整 TcdocPage，不是原生整窗或全 GUI 验收。query/fragment/开放文档类型沿 HTTP 原契约；初版误用浏览器白名单导致 2 个兼容 error，修复后通过。 |
| `revision/members.init_db/save/load/meta/export_excel` → SQLite/JSON/Excel | 只复用已有 scope；逐 SQL/行、commit/rollback/close、临时输出/ZIP 关闭和发布前后复验。已知旧结构迁移前分批备份，固定 DDL 事务化；显式数据库路径传至 Excel。默认目录改用既有只读配置解析，路径先验后建目录，拒绝静态重解析/硬链接/设备名/控制符；行与导出写入量有界，外部文本固定为 Excel 字符串。 | 最终 **75/75**，真实隔离 SQLite、迁移、JSON、openpyxl/ZIP，所有连接关闭、无 tmp/存活线程、审计拒绝 0。保留 56 项原版红测；新增路径组 66 项中 10 failure；解析/默认路径组 73 项中 4 failure/3 error，均修复。 | 校验与原生 I/O 仍有 TOCTOU，已完成 commit/replace 不撤回。仅已知 schema；未知旧库、断电/崩溃持久性、跨进程单 writer、账户分区与总磁盘预算未验。 |
| Web revisions.fetch / maintenance.collect_members → collect/save/DTO | 同一身份贯穿取消、清单/文档键、既有 `_archive_guard(expected)`、指定路径保存和 artifact DTO；SessionStopped 穿透普通错误及状态回调捕获，原 full/增量/partial 行为保留。 | 同一完整源码替身 harness 旧版 **27/72** 通过、45 项红；修复后 **72/72**。root 独立副本复跑同 **72/72**，不相加当覆盖率。 | owners/网络/路径 guard 使用虚构替身；真实存储由上一行单独覆盖。无运行期 audit hook，只能声明替身隔离，不能写审计计数为零。 |
| Web body.fetch → preview → cached → 页/图 DTO；service 三个实际 run 闭包 | 共用外层 job_identity_scope；逐页/图转换和业务状态/日志回调复验，安全失效优先于取消映射；初始身份拒绝仍释放服务锁。 | 同一 72 项组覆盖 preview/cache/DTO/日志中换号、显式安全停止、恢复原身份仍锁存、服务实际闭包和锁释放；真实 cached/报告函数与 reports run 在替身依赖下零凭据读取。 | `webui/jobs.py` 在 fn 返回后赋 result、发布 done，此时已退出业务 scope，仍可发布过时成功。该共享文件超本批授权，未改；不声称最终任务成功发布全链闭合。 |

- 精确来源与证据：`_smoking/sec17_resume_20261201/` 中 storage_owner、desktop_red、web_by_agent、root_web_review；报告和冻结源码保留。最终 owner SHA-256：revision `04a70f0b9fae075005b3fba5b9590b49170c9900d3ee8ecdbfc3ee0da963ac2e`，members `22ba0e5e3fca28cc4f4ff91fd0cf90e28e266b9d5f05dab753ee194fe437ebc9`。交叉复核抓到的 3 处列表 append 误替换已恢复，并新增实际 parser/虚构网络 collect 回归；行尾空格清理后重跑 75 项，未用旧哈希冒充最终来源。
- 上批 `f6c62efd` 已本地提交。因当前 tables 依赖与此前证据不同，另以当次八份精确源码复跑 archive→versions **30/30**；此前 36/94/5/20 结果仅属于各自记录的旧依赖组合，不重标为本轮全回归。
- 隔离与清理：仅虚构 auth/config/数据、选定源码副本及自有输出，未读取/复制/修改真实 Cookie、快照、真实配置或业务数据，未接腾讯线上或用户实例。新测试输出清理命令被策略在 CreateProcess 前拒绝，删除 0，不重试绕过；保留故障/通过记录与可复用脚本，不清其他任务。
- **仍未完成**：最终 JobManager 发布窗口、ABA、身份检查到请求/commit/replace 的窗口、路径 TOCTOU、跨进程互斥/账户分区/DB 单 writer、全 job 硬时限/磁盘总配额；真实腾讯及 Cookie-only/localStorage/接口/CDN/编码兼容、恶意图片/Pillow、原生浏览器/完整 Qt/WebUI/CLI/计划任务/全 GUI、实际构建和发行隐私/许可审查。

## 追加现行状态：归档迁移与采集版本发布内部身份（2026-12-01）

本批继续 SEC-17，唯一生产代码范围为 `src/toolbox/tcdoc/archive.py` 的 `init_db` / `_backup_before_images` 与 `src/toolbox/tcdoc/versions.py` 的采集版本创建链；复用既有 JobIdentityScope，历史离线读取保持零身份依赖。未读取、复制、修改或清理真实 Cookie、登录快照、用户实例或真实腾讯文档数据。

| 接口/实际调用链 | 风险与底层实现 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| `archive.init_db` → 旧 pages.db 迁移 → 固定 schema v2 | 路径、连接、旧表检测、WAL、BEGIN IMMEDIATE、每条 DDL、commit、rollback、close 前后检查；迁移失败不继续，commit 后观察到身份失效保留已提交结构。 | 原版 36 项中 30 failure/2 error；候选 **36/36**。真实 SQLite backup/DDL/authorizer 拒绝、锁竞争与共享 scope 均通过。证据：`_smoking/security13_20261201_tcdoc_publication_identity/archive_by_agent/green36_archive_init_report.json`。 | 仅覆盖已知 pages/page_changes 到 page_assets/archive_meta 的追加 schema；未知历史 schema、断电/崩溃持久性、WAL 物理字节回滚未验。 |
| `archive._backup_before_images` → SQLite backup → 临时文件原子发布 | 分批 `pages=64` 与 progress 检查；源/目标连接、裸 fd、临时备份收尾；发布后失效保留完整备份并停止后续迁移。 | 备份中/完成后/replace 前后换号、close/unlink 故障、原生 writer 锁竞争均通过；清理异常不掩盖身份停止。 | 外部身份切换与文件/SQLite 操作仍非跨系统原子事务；不宣称跨进程单 writer。 |
| `versions.capture_body / capture_tables` → `_database` / `_Assets.add` → `_write` | DB setup/逐行迭代/JSON、图片分块读取与 Pillow 校验、每个 ZIP entry、flush/fsync、close、发布前后及最终回执均检查；无 scope 保持纯本地；身份失效不降级为 missing。 | 原版 94 项中 80 failure；候选 **94/94**，调用者 `except` 上下文补测 **5/5**；实际 archive→versions 组合 **30/30**。候选 SHA-256：`a4ad5b08c5ea5020bbfd57220b91143c000a895553d727c03772d58eb19e1e51`。 | 已发布完整版本后才观察到换号时保留文件并拒绝成功回执；仍有检查点间 ABA、TOCTOU、跨进程互斥/账号分区/DB 单 writer、全 job 硬时限与磁盘总配额等缺口。 |

- 证据根：`_smoking/security13_20261201_tcdoc_publication_identity/`；所有测试只使用虚构 auth/config、隔离 SQLite/PNG/ZIP，网络/子进程/目录外读写审计为 0，线程均收尾。报告、冻结源码与红测故障现场保留，未清理其它任务证据。
- **SEC-17 仍未完成**：不经 job 的独立桌面/Web revision/member collect→save、Web preview 返回后的缓存/DTO/业务回执、ABA/TOCTOU/跨进程并发与真实平台兼容、恶意图片/Pillow 可达性、原生浏览器/Qt/WebUI/CLI/计划任务/完整 GUI、实际构建与发行隐私/许可审查仍待继续。

## 追加现行状态：腾讯文档浏览器持续请求、正文图片与存档身份（2026-12-01）

本批新增 browser_identity.py，并修改 collector.py、body_images.py、archive.py；复用既有 JobIdentityScope，不增加账户库、不读取旧 state。下方历史节的“browser/preview/body_images/archive 尚未接入”由本节限定结论取代，SEC-17 整项仍未完成。

| 接口/实际调用链 | 风险与实际执行边界 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| collector.collect / preview / probe → browser_task / browser_step → 新 context | 同步嵌套复用固定任务身份；私有 _collect_one 拒绝无绑定或异 scope context。旧指标、AIO、回调、单篇降级、普通取消保存、存档读回和成功回执前复验；SessionStopped 不降为普通失败，观察失效后永久停止。关闭 capture/context/browser/Playwright 后仍有 scope 最终复验。 | 主 collector75/75；实际 collector+body_images 组合6/6，覆盖正常捕获/内嵌PNG、读取换号、异scope、取消与身份优先；主原版75方法66失败子项、0errors。 | 组合 archive 是可观察替身；不是实际 Chromium、Qt、WebUI、CLI或计划任务整链验收。独立桌面/Web revision/member collect→save 和 Web preview 返回后外层发布仍待贯穿。 |
| BrowserIdentityGuard.install / _route / _transfer / _response / _websocket | 全新 context 禁SW/下载，启用HTTPS校验；context.route 经独立httpx.Client.stream→iter_raw→fulfill，绝不continue_，避免浏览器自动重定向绕过route。HTTPS/443、精确docs主机及受控CDN、只读method/path、固定Cookie/CSRF/Referer、TLS、禁环境代理/跳转；CDN不发送账户Cookie/Authorization/自定义签名头。拒绝新Set-Cookie、非identity编码、3xx/206/407，docs401/403固定身份停止；普通有界4xx/5xx可交浏览器。声明/实际长度一致，合法HEAD无体除外。 | 独立transport49/49；截断、超发、混合大小写Set-Cookie在旧候选同组红测3失败；主三组最终Browser113/Context113/Page103/Capture76和HTTPX Client208/stream208均兜底前关闭，0回调错误/审计拒绝。 | 单响应24MiB、累计256MiB raw body、4096请求、900秒检查点观察预算；不是严格RSS/浏览器内存封顶、全job硬截止或磁盘配额。严格接口/CDN/压缩/Set-Cookie/WS限制的真实腾讯兼容尚未验。 |
| ImageCapture事件 / collect_page_images → DOM / 捕获响应 / 嵌入图 / 匿名HTTP / 缓存与原子发布 | 事件核对显式绑定scope，不依赖EventGreenlet继承ContextVar；同步消费拒绝异scope capture。身份停止穿透匿名重试、单图失败、监听器安装/释放和缓存返回。fdopen成功才转移裸fd所有权，清理失败不掩盖主安全异常。 | 正文图片33/33；旧候选新增4边界中1failure+2errors留证；本机实际EventGreenlet探针确认无ambient，组合32/32 EventGreenlet结束，监听器0残留、27/27 Client和stream关闭。 | Pillow仅虚构小PNG，不代表恶意图/全格式/可达性或依赖安全审计；没有重构既有图片schema/路径规则，TOCTOU、跨进程、账号分区和上批同名并发发布完成率仍未闭合。 |
| archive.save_preview / export_snapshot → SQLite事务 / Markdown暂存与replace | 采集scope内在init/事务/逐页/删除/commit/派生版本调用及返回前后检查；commit前拒绝回滚，commit后观察失效保留已提交结果。快照写入/fsync/replace前后检查，裸fd及自有temp收尾；普通快照错误固定化。无scope纯本地读存导出零身份读取。 | 归档边界12/12、真实session/tables/http_api/helper/archive有限集成10/10、已知旧schema门禁7/7；实际UPDATE后SQL失败/换号验证正文、历史与assets回滚；旧pages/page_changes补两表、备份、重复保存和数据保留通过。 | 不代表未知旧schema兼容；init_db内部迁移/备份与versions.capture_body内部资产/ZIP发布只有外围检查。已完成commit/replace不撤回；身份观察与I/O间非跨系统原子事务。 |
| collector._dump_debug / probe / _write_diagnostic | 只记录固定定位计数/交互结果，不持久化标题、正文、DOM属性、原请求链接或截图；随机独占文件，静态reparse/链接检查。fdopen失败关闭裸fd，关闭失败不盖过IdentityChanged。 | diagnostic2/2，旧候选同2项均失败；另独立实际函数探针确认fd关闭。 | 只覆盖本批诊断；全应用成功业务字符串、DTO和日志脱敏仍按SEC-11/13各自最新范围继续。 |

- 冻结SHA-256：collector=ebe6089781f0c57cc8efb0d2b161355014f0840af5abec303d647aaa09db5075；helper=1147ce0b47ae7af345128e35c779e160b0c62782e3ed7d3c9452aad6792f2a5a；body_images=1182cf5fb1b404378b00e5e73ee8290f15acba7329e077023daf1b3fe93e8839；archive=9c0ec3ee2dee0ee95fe95f2617675e6a10b875db5df61e210129bd365b12d430。root frozen_verification.json逐字节核对六份生产/冻结副本、AST/内存compile及定向diff通过；各组不相加当全应用覆盖率。
- 证据根：_smoking/security12_20261201_tcdoc_browser_identity/。主 tests_by_agent/final_manifest.json；边界 boundaries_by_agent/HANDOFF.md、candidate9_final33_report.json、integration2_real_body6_report.json；归档 review_by_agent/9c0ec3ee2dee_archive_report.json、1147ce0b47ae_archive_actual_identity_report.json、9c0ec3ee2dee_archive_schema_report.json；终审 root_candidate_review.md。主/正文图组有隔离审计；归档12/7与选定函数探针无audit hook，归档10仅有限运行期审计，不作全文件/加载期审计声明。
- 隔离：只用选定源码副本、虚构配置/凭据/SQLite/图像、MockTransport和假浏览器；未读取/复制/修改真实Cookie、登录快照或旧副本，无腾讯线上请求/写回，不启停用户实例。
- 清理：仅拟清本批13个已释放可再生目录；原生PowerShell脚本在执行前因系统脚本策略UnauthorizedAccess被拒，预检未执行、删除0；未绕过策略或换工具执行删除，随后仅只读确认目标保留。后释放1个schema测试目录未尝试删除。红测、故障.part、冻结源码、harness与报告保留；security8–11历史拒删目录不重试。
- **仍未完成**：上述独立GUI/Web身份贯穿及init/versions内部窗口；ABA、check到请求/commit/replace窗口、路径TOCTOU、跨进程/账号分区/DB单writer；全job时限/磁盘配额；Cookie-only/localStorage/受控接口/CDN等真实兼容；原生浏览器/完整GUI/其它入口、实际构建/发行隐私和完整依赖/许可审查。其它SEC保留各侧最新进展，不把本批局部通过写成全软件完成。

## 追加现行状态：腾讯文档图片池共享身份与下载边界（2026-12-01）

本批唯一生产修改为 src/toolbox/tcdoc/images.py，复用既有 job/HTTP 身份 scope。下方历史节中的“images 内部未继承 scope/尚未保护”由本节限定结论取代；保留历史观察，SEC-17 整项仍未完成。未修改或提交其它 writer 的 http_api.py / tables.py 在途改动。

| 接口/实际调用链 | 风险与实际执行边界 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| download_doc / _download → job_identity_scope → run_with_job_identity → _login_cookies | 建立或复用固定身份，线程池显式继承；返回独立 jar，显式 cookies 须精确匹配快照，不失败降级匿名。私有 _download_doc 在建库/网络/文件副作用前拒绝无 ambient scope、scope 重绑及伪造/异 scope budget。安全停止穿透重试、单图 catch、future 和回调，永久共享失败、取消未开始 future 并等待运行线程收尾。 | 主当前/旧冻结 API 各45/45；独立边界46/47；终审8/8含 context reset、私有入口绕过拒绝及真实当前 RenderBudget 有限接线，各组不相加。 | 身份观察点之间 ABA、check 到请求/replace/commit 窗口仍在；已发请求、已发布文件和已提交数据不可撤回，不是原子身份事务。 |
| _download → httpx.Client.stream → iter_raw | 严格 HTTPS/443、docs.qq.com 或合法 ASCII 子域；拒绝 userinfo/fragment（含空#）/控制符/反斜杠/伪域，仅精确 docs.qq.com 发送账户 Cookie。TLS 验证、禁环境代理/跳转，每次尝试独立 Client、不采纳 Set-Cookie。仅200，401/403身份停止；MIME白名单、identity编码、声明/实际长度和空体检查，逐原始块复验；只有 TransportError 和408/425/429/500/502/503/504最多重试一次，普通错误固定化。 | URL/凭据/状态/MIME/编码/长度、小块时限及重试矩阵；主每组45 Client/41 stream关闭。边界67 Client/67 Transport/63 Stream全部关闭、存活线程0。 | MockTransport不是实际DNS/TLS/CDN或慢网兼容；严格规则可能拒绝旧来源/编码。MIME不是恶意图片解码或Pillow安全证明。 |
| _ImageBudget / download_doc → 缓存/回调/回执 | 单图128MiB/120秒；单次文档累计512MiB/900秒/10000图片。锁内累计及永久失败，缓存、回调、成功回执前后复验。 | 字节/数量/时限、缓存单图边界及真实线程池共享失效。原版43方法52失败断言，候选2新增私有入口45方法4失败断言，最终同45方法通过，均0errors；早期夹具初始化错误不计产品缺陷。 | 仅一次 download_doc 预算，不是整个job或全磁盘配额；同步OS/I/O不可任意抢占。 |
| init_db / register_doc / download_doc → SQLite；_download → staging/replace | closing关闭实际DB连接；下载链登记与commit前后复验，默认纯本地登记零身份读取。images根内拒绝静态symlink/reparse/多硬链接、越根/保留名，净化image_key；mkstemp随机独占暂存，发布前复验身份/路径/暂存文件身份，fstat/fdopen失败关闭裸fd。 | 主每组240/240实际生产调用链SQLite在兜底前关闭；终审commit前换号回滚、发布后换号永久停止。真实NTFS junction于初次检查后、mkstemp前替换被拒，外部sentinel不变。 | 边界严格同目标并发用例失败，整组46/47；Windows os.replace偶发PermissionError(13/WinError5)，三个探针失败/通过/失败。每次2个不同独占temp、最终完整PNG，无碰撞/损坏/泄漏，原断言未放宽。跨进程互斥/账号分区/DB单writer与恶意替换TOCTOU未闭合；fstat彻底失败保留身份未确认的随机0字节part。 |

- 冻结SHA-256：images=514147d2260bb359456d43695aae922695960feb07a957b25e66c07480931df6。证据根 _smoking/security11_20261130_tcdoc_images_identity/；主 tests_by_agent/green_final45_currentapi_report.json 与 green_final45_baselineapi_report.json；边界 boundaries_by_agent/final_report.json / HANDOFF.md；终审 review_by_agent/514147d2260b_complement_results.json / final_review.md；root frozen_verification.json。源码/副本hash、AST/内存compile及定向diff空白检查通过。
- 组合范围：主45方法分别使用当前b3a69368与旧672f2467 API，同一集不算90个独立覆盖；当前渲染接口最小fake适配，不验其预算功能。边界支持API固定76afd3bc，与当前WIP不同；终审当前tables/http_api源码AST有限集成8项，不是完整应用导入，也无独立审计hook。主/边界审计无越界/真实网络/业务子进程事件，终审不作审计零违规声明。
- 隔离：仅选定源码副本、虚构session/config/票据/记录与独立config/download/logs/AppData/temp；无真实Cookie、快照或旧副本读取/复制/修改，无腾讯线上请求/写回或用户实例启停。
- 清理：14个已释放目标预检321文件/806目录/6514061逻辑字节，0 reparse/跟踪/活动自有Python；首次原生删除在CreateProcess前被自动审批 blocked by policy 拒绝，实际启动/删除0，14目标只读确认保留、不重试/换工具。后释放3个并发probe目录未尝试删除；reparse和故障现场、harness及全部红绿报告保留，前批拒删目录不动。
- 仍未完成：browser collector持续请求及preview/body_images/archive；不经job的桌面/Web revision/member collect→save身份贯穿；上述竞态/并发限制、job/磁盘总预算、Cookie-only/localStorage/CDN真实兼容、恶意图片/Pillow可达性、完整GUI/实际构建与发行隐私扫描。其它SEC按最新task限定状态推进，不抹去已有Qt/历史令牌/代理进展。

## 追加现行状态：腾讯文档 job 跨 collector 与并发身份（2026-11-30）

本批只修改 `tcdoc/job.py` 与必要的 `http_api.py` 接线。在前批单个 HTTP client 固定身份之上，补齐 job 检查点间的身份继承与共享安全停止；下方历史节中的“job 跨 collector/并发待处理”由本节限定结论取代。SEC-17 整项仍未完成。

| 接口/实际调用链 | 适用风险及执行边界 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| `collect_all / sync_tables / run_scheduled → _run_scheduled` → `job_identity_scope / JobIdentityScope` | 每轮只捕获一次有效原始票据，空票固定匿名；ContextVar 同步嵌套复用，同进程各独立任务互不污染。Lock 保护首次失败，观察身份变化或安全失败后永久停止；finally reset，显式嵌套换 scope 拒绝。关闭的计划直接跳过，不读取账户状态。 | 主23/23、独立29/29；正常手动/定时、普通可选失败、关闭计划、新任务换号、匿名不升级、load_docs 中换号、吞安全停止后恢复原票、同时两个独立任务、嵌套/异常/context 清理。独立终审 scope/client 43 条断言通过。 | 不提供跨进程互斥、账号分区或数据库单 writer；仍只观察当前票据，不能检测两次观察间恢复原票的 ABA。 |
| `ThreadPoolExecutor.submit → run_with_job_identity → _fetch_history_one / _fetch_table_one → _SessionClient` | 线程池显式携带同一 scope，worker 进入/返回及客户端构造/既有逐请求检查均复验。客户端实际读到的票据必须等于任务快照，禁止排队任务创建新 client 改绑新账户；安全失败共享并穿透各层 catch，主线程取消未开始 future。 | 真实 ThreadPoolExecutor 与 Event/Barrier 控制排队/并发换号、一方观察失效后恢复原票、线程复用、并行独立任务；构造 A/B 窗口在候选1同组唯一失败、最终创建传输前拒绝。未出现新身份 B 请求或变化后的后续保存。 | 已开始的同步 I/O 等待返回，不能硬抢占/撤回。client 请求/字节/900秒预算没有合并为整个 job 总预算。 |
| `_collect_browse / _store_history_results / _store_table_results / _store_tables / _collect_scheduled_archive` → 既有 collector/storage/report/tables/revision/members owner | `_identity_call` 在采集/保存阶段前后复验；浏览人、snapshot、daily、报告、表格 save/export/rev、修订/成员 collect/save 和成功回执检查点均接入。SessionStopped 不再当普通单项失败吞掉；日志失败兜底保留，CLI main 对安全停止返回1且固定文案。 | 换号前后、每个保存/导出/rev 阶段、归档 collect/save、最终日志/成功返回、安全错误 canary、无 scope 私有流水线拒绝；正常链与普通失败兼容用例保留。使用虚构 owner 记录副作用，不访问真实 DB/导出。 | 检查点不是原子事务；检查到 owner 内部写入仍有窗口，已提交数据/完成导出不回滚。tables.save_doc 内部图片登记不等于已保护图片 owner。独立 GUI/WebUI revision/members 的 collect→save 不经 job，仍开放。 |
| job → `_download_images / _capture_table_version` → 既有 images/versions | 仅在调用 owner 前后核对任务身份，阻止已观察失效后的后续图片/版本阶段及成功回执。 | 假 images/versions 在调用或返回时换号、抛安全停止，后续动作被拒绝；未变更正常边界通过。 | images 内部另读票据、6-worker 请求、重试/跳转与文件/DB 副作用尚未继承 scope；浏览器持续请求也未覆盖。不能称内部请求固定或保存原子化。 |

- 最终证据：`_smoking/security10_20261130_tcdoc_job_identity/`。公开入口 `tests_by_agent/green_final23_report.json` 为23/23；原版22方法20个失败断言，候选1新增构造项23方法仅该项失败，均0errors。独立 `boundaries_by_agent/final_report.json` 为29/29，候选1同29方法仅新增构造项失败；更早原版28方法36个失败子项。各组不相加作覆盖率。`review_by_agent/final_review.md` 为限定范围无阻断终审，43断言另计。
- 原 HTTP 回归复制到本批独占目录重跑：`http_regression_primary/final_report.json` 为74/74，`http_regression_independent/final_report.json` 为69/69。独立解析 AST 保持前批冻结 tables 源，未把当前其它任务 tables WIP 纳入本批；不据此验收真实 tables owner。
- 最终 SHA-256：job=`81081f028018b090c2b965f43f843f9de06a3a864e6fc28a5989d094094b0a76`；http_api=`672f246760d3b30acb93090727f3522f2250556108eb59362793c5c126a4ca4f`。`frozen_verification.json` 确认生产与通过副本一致，AST/内存编译和定向 diff 空白检查通过。
- 隔离与资源：主测试34请求、34客户端/34响应流在兜底前全部关闭；独立63传输/3驱动线程全部结束且无存活非主线程。旧两HTTP回归仍全部关闭。选定源码副本、虚构 session/config/owner/数据、独立 config/download/logs/AppData/temp、MockTransport及自有线程池；真实网络/业务子进程/真实数据审计违规为0。无真实Cookie/快照读写、腾讯线上请求/写回或用户实例操作。
- 清理预检仅7个已释放成功可再生目录：13文件、61子目录、291515字节，无reparse/跟踪/独占占用或活动测试Python。首次原生删除在CreateProcess前被自动审批 `blocked by policy` 拒绝，实际删除0；只读确认7目标仍在，不重试/换工具，不触碰security8/9历史拒删目录。harness、原版、红测、中间失败与全部报告保留。
- 仍未完成：images内部、已开browser与不经job的独立collect→save、ABA、owner原子身份提交、跨进程并发及Cookie-only/localStorage真实兼容；SEC-11最终render/lookup/关联展开字节、全日志/成功DTO、整任务/磁盘预算；全入口/全库网络与其它子进程、真实平台、实际构建/发行扫描、完整GUI。

## 追加现行状态：腾讯文档共享 HTTP collector 身份固定（2026-11-30）

本批限定 `tcdoc/http_api.py`、`browse.py`、`members.py`、`revision.py`。前批已切断旧快照授权与回写；本批继续处理单个 HTTP client/collector 的缓存身份和传输边界。SEC-17 仍为部分完成，不把单个 client 的绑定称为整个 job、图片池或浏览器持续请求的身份生命周期。

| 接口/实际调用链 | 适用风险及执行边界 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| 五个 collector → `_client / _SessionClient` → `_get_json / _post_json` | 构造时绑定当前有效原始票据，显式 jar 必须与当前票一致；复制字典、固定 Cookie 头，逐请求/逐响应块/解析后/DTO 返回前复验。匿名固定匿名；观察到关闭、清除、过期或换号后永久停止，不能恢复旧票继续。响应 Set-Cookie 仅在内存丢弃，不回写。 | 主74/74、独立69/69，涵盖构造/请求/响应/小块/迟到转换时换号，匿名不升级，调用方 jar 与响应 jar 污染拒绝，失败 client 不再产生 I/O；客户端与流均收尾。 | 只比较观察点的当前票据；不能撤回已发出请求或检测两次观察间恢复同一票据的 ABA。跨 collector/job、并发任务及 images/browser 未接入。 |
| 共享传输 → 六个只读 method/path | 仅 HTTPS docs.qq.com:443，拒绝伪主机、userinfo、非默认端口、控制字符、反斜杠、fragment；只允许现有六组 GET/POST。TLS 开启、禁环境代理和自动跳转，Referer 去 query/fragment；查询值和 key 编码。限制请求数、URL/POST 字节、时限、单次/累计响应；只收指定 MIME 与 identity 编码，错误不含底层异常/URL/响应正文。 | 六组合法目标、非法协议/域/端口/路径、跳转、响应票据、MIME/编码/长度/截断、字节/请求/时限恰界与超界拒绝；原64KiB聚合拖延逐块时限检查的红测保留，同断言最终通过。 | MockTransport 不等于真实 DNS/TLS/慢网络；拒绝 gzip/其它编码及未知结构，真实平台兼容未验。同步 I/O/解析不能任意抢占，900秒是观察与传输预算，不是全任务硬截止。 |
| `doc_skeleton / _fetch_sheet` → GET `/dop-api/opendoc` → 既有表格纯函数 | 结构转换错误固定化；表格要求显式 text/smartsheet/max_row，不能缺字段假空。JSON 在 loads 前扫描深度/节点，拒绝重复键/非有限数；内层 base64/zlib 有界解码且拒绝截断/尾随。字段/记录/唯一字符串顺序列表、稠密 cells 及二次 membership 工作量分别计费。 | 主边界矩阵；独立从真实 tables 源码 AST 抽取无 I/O 解析/render 函数接线，正常 inline/压缩和显式空表成功，结构/压缩炸弹/空维度/重复order拒绝；超节点/深度时 loads 调用为0。直接结构失败后 client 永久关闭并拒绝后续请求。 | 真实 tables 模块/存储与 resolve_links 未整链运行。options/users/lookup/render_cell/关联展开的最终字符串字节预算未闭环，继续记 SEC-11；不称全内存/CPU沙箱。 |
| `_members` → POST `/api/permission/collaboration/get_count`；`_browse_metrics / browse.collect` → GET `/cgi-bin/online_docs/browser_list` | 指标 result/count、浏览 operaters=list(dict)、分页 next 校验；指标计数拒绝 bool/负数/小数/超范围，缺失可选 views/readers 仍为 None。SessionStopped 穿透单边部分成功；服务端 msg 不进入错误。 | 原非法计数与结构失败未毒化共17失败子项，最终同断言通过；合法指标/浏览翻页/空列表、结构和数值秘密字符串、失败后无新 I/O 均验。 | 其它成功业务字符串不据此称全面脱敏；浏览计数及展示字段的全部语义不等于全平台契约验收。 |
| `members.collect` → POST `/api/collaboratorsearch/list` | result/total/collaborators/cursor 类型与限额；不足 total 且空页/游标提前结束，或100页耗尽仍不完整时停止，不返回可交给 save 的部分名单。 | 合法0人/1人/两页、缺result/字段、非法total/cursor、提前结束和100页耗尽拒绝；无真实保存/旧成员失活副作用。 | 未修改 save/DB；不证明上游 total 永远准确或成员不在分页间变化。 |
| `revision.collect / _fetch_page / _login_user` → GET `/dop-api/get/history`、`/cgi-bin/online_docs/user_info` | history/items/pages 必需结构和页数预算；身份/安全失败穿透历史重试及可选用户名读取，不吞成空附加信息；retcode固定错误。 | 正常/空历史、分页/重试、缺结构/非法pages、用户名阶段换号及异常不含虚构秘密标记；最终返回前再核身份。 | 未验完整修订存储/导出、真实服务权限与账号；既有单项兼容解析不等于全字段契约已重写。 |

- 默认预算：单次原始/内层解码各32MiB，累计各256MiB；4096请求、900秒观察预算、POST 1MiB、URL 128KiB；JSON 64层/500000节点（不计对象键）。单表512字段/10000记录/1000000 cells，累计2000000 cells；order工作量单表30000000、累计120000000。POST编码前先校验精确类型/树和字符下限预算，再核实际编码字节。
- 最终证据：`_smoking/security9_20261130_tcdoc_identity/`。主 `tests_by_agent/final_report.json` 为74/74（原版同组192失败断言、0errors）；独立 `boundaries_by_agent/final_report.json` 为69/69（原版同组193失败子项、0errors）；中间滴流/结构/数值失败报告保留，不累加重叠测试作为全软件覆盖率。`review_by_agent/final_review.md` 与 `final_probe_results.json` 独立复验限定结论；`frozen_verification.json` 读回源码/通过副本一致及AST/内存编译。
- 最终 SHA-256：http_api=`7f71a1a5edc991861db3877a8568ddf231492d8e6b6879bebf70c5fc9d83138e`；browse=`1a0744e9066c5193c37e7fb664a0d199f8a3e11cf477532e4793c11d1b1f3459`；members=`a528b12c89bf06ba9fd02deb9c715742f3c4bedeafbcd377275d077433ef5859`；revision=`ebf06e89ffc775c49a178a4845131d68b8abdd1807ba79be611123082bb17812`。
- 隔离：只选定源码副本、虚构 session/config/auth/记录及独立 config/download/logs/AppData/temp；真实 httpx 只经 MockTransport。主395次请求、218客户端/394响应流在兜底清理前全部关闭；独立315响应流/207传输全部关闭，无越界、真实网络或业务子进程事件。无真实凭据/快照读写、无线上腾讯请求/写回、无用户实例启停。
- 清理：所有者释放的两个成功副本及七个空隔离目录，预检共8文件/71子目录/9顶层目录/158553字节，无reparse/跟踪/占用。首次原生删除在CreateProcess前被自动审批 `blocked by policy` 拒绝，实际删除0，9目标只读确认仍在；未重试/换工具，不触碰前批拒删目录。harness、原版、红测、中间失败及最终报告全部保留。
- 继续未完成：job跨collector/并发身份、images线程池、已开browser持续请求、ABA观察窗口、Cookie-only/localStorage站内兼容；SEC-11最终渲染/关联输出字节、全日志/成功DTO脱敏及全任务/磁盘配额；真实平台、实际构建/发行扫描和完整GUI。

## 追加现行状态：腾讯文档旧快照授权与回写（2026-11-30）

本批限定 `tcdoc/session.py`、`collector.py`、`tables.py`、`job.py`，修复旧快照复活、身份叠加和业务回写链。下方“尚未修复”的快照观察保留为当时记录，由本节限定结论取代；SEC-17 仍有长任务身份失效及真实平台兼容尾项，不记为腾讯文档全链安全完成。

| 接口/调用链 | 适用风险及实际防护 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| `has_login / login_source → cookie_string → auth.get_cookie` | 只认当前有效管理票，不以快照存在授权；认证模块缺失/异常、关闭、清除或过期时无有效身份。Cookie 串按 64KiB UTF-8、256 项、名称 256 字符、单值 16384 字符及控制字符校验。 | 同组原 26 方法红测有 28 个失败断言（含子测），最终 26/26；独立精确配额测试含恰上限接受、+1 拒绝，无效管理票不进入认证采集。 | 不是站内有效性验证；服务端仍可拒绝当前票。管理层本身沿用既有加密实现，本批未调用真实认证。 |
| `apply_to_context / cookie_list / cookie_string_from_state` | 显式 text 不能绕过当前票；域须精确为 qq.com 或其合法子域，拒绝 URL/端口/伪后缀/非法标签，规范小写且注入 secure Cookie。拒绝已有不一致登录 Cookie；读取/注入失败及注入前后票变化均固定拒绝。状态提取只接显式内存数据，不从磁盘默认加载。 | 独立 32/32 覆盖 27 类非法域、7 个合法大小写域、读 Cookie 后/注入后清除及换号、固定无秘密错误、64KiB/256 项及 context 256/257 条边界、中文及非法 Unicode。 | apply 的调用契约是全新上下文，不是任意已有浏览器/profile 的身份清洗器；不承诺消除检查到后续页面请求之间的竞争窗口。 |
| `preview / collect / probe → _new_context`；`tables.collect_docs` | 永不传 storage_state、不探测旧快照；只使用新建内存 context。无票的公开读取为匿名；有票注入失败拒绝，context/browser 均收尾。旧 collect 绑定初始票，建 context 后与每文档开始前复验，save_session 不再回写。 | 主 26 和独立 32 逐入口验证：快照零预载、匿名零旧 Cookie/localStorage、注入/新 context 失败不导航且关闭所有权资源；7 个主公开入口收尾观测一致。 | 假浏览器验证，不是原生浏览器/Qt/站内验收。Cookie 无法保证重建 localStorage，相关浏览器功能可能失败；已打开页面及 HTTP 缓存 jar 的即时失效仍待补齐。 |
| `save_from_context / save_state_snapshot / sync_from_state / read_state / collector.login` | 旧写入/补登记/业务登录入口退役，明确 False（read_state 为 {}），不读写快照、不调用 auth 写入，不伪报快照保存成功。统一管理器既有 auth.set_cookie 保存选定账号保留。 | 退役入口原断言 9/9；实际管理器 `_do_save` AST 成功/失败 2/2：选定 B、内存旧 A 时只保存 B 一次；auth 失败无快照及成功关闭。原版管理器对照 1/2 失败。 | AST 闭包验证不等于整窗。管理器旧快照用途注释未调整；存量快照保持原样，不代表已清除磁盘凭据副本。 |
| 桌面预加载/Web 手动采集 → `ensure_ready / _migrate_legacy_once` | 删除旧登录快照复制及补登记，保留历史 DB 导入、增量重算与迁移标记。 | 主测试验证直接 ensure/migrate/sync 不恢复身份、不改虚构旧快照，正常历史导入保留；独立补测再次确认。 | 当前 run_scheduled/CLI 原已避开 ensure_ready，不把本次迁移链错误归给定时/CLI，也不声称其它腾讯 API 已逐一验收。 |

- 最终证据：`_smoking/security8_20261130_tcdoc_session/`，主 `tests_by_agent/final_report.json`、补充 `boundaries_by_agent/final_limits_report.json`、独立 `review_by_agent/retired_final_report.json` 与 `manager_final_report.json`。各组计数独立，不相加作为全软件覆盖率。主审计只有真实路径/外网/进程三项主动阻断自测，补充无审计违规；全部用选定源码副本、虚构票据/快照、fake 依赖和独立 config/download/logs/AppData/temp，无真实平台请求或用户实例启停。
- 最终 SHA-256：session=`6af9d68d55c94701c41cd29feba5423da4ca3107477119325a3c61cc670da33d`；collector=`9cd431f7f6c05917176627321d7d59e3e6caa91452c7cc786e8c9f6128cfbf4e`；tables=`7159e8ec24bd434efeb8bff0346b373d37a9bfa4f19d007dbefc0687fefbc5d8`；job=`468183ae1a153c4a06c816b2ee3290965b3c9e4f7fb7be1202adc9798dbc607d`。生产与最终测试副本一致，AST/内存编译及差异空白检查通过。
- 清理预检六个成功副本共 29 文件/84 目录/730368 字节，无 reparse、跟踪文件或独占占用。首次原生删除在 CreateProcess 前被自动审批 `blocked by policy` 拒绝，实际删除 0；六目标仍在，未重试或换工具。harness、红绿/中间报告、原版与失败证据保留，不触碰历史拒删目录或他人测试。

## 追加现行状态：录制桥客户端边界（2026-11-30）

本批仅修改已获具体授权的 `src/toolbox/webui_record_bridge.py`。Qt controller、桥服务端及令牌文件创建/失效流程未改；不把客户端传输截止称为录制任务总时限，也不将成功字符串的原样保留称为脱敏完成。

| 接口/调用链 | 适用风险与实际执行边界 | 实际隔离验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| `bridge_info()` → 固定应用根的 `logs/webui_desktop_bridge.json` | 最多读取 4097 字节并拒绝超过 4096 字节的文件；严格 JSON、字段白名单、精确整数端口/PID、16–128 位 URL-safe ASCII 令牌。父目录和文件拒绝符号链接/reparse，文件须普通单硬链接；打开后复验类型、链接数/reparse、设备/inode及大小。任何失败只返回不可用，不改文件。 | 主测试含虚构描述文件的正常/缺失/类型/端口/令牌/PID/未知字段/重复键/大小/编码拒绝。独立探针在 `lstat → open` 间真实新增第二硬链接，原候选 1 失败/0 错误，最终同用例 1/1 通过。 | Windows 符号链接动态测试因权限跳过，不能写成通过；不是操作系统级原子 NOFOLLOW，也不承诺消除同账户恶意目录替换竞争。历史令牌生命周期仍未修复。 |
| `action()` / 直接 `_request()` → `_json_payload` | 只允许 GET `/status` 无 body 或 POST `/action` 精确 dict；连接构造前验证端口、令牌、方法、路径、0–30 秒内正有限预算及请求数据。请求最多 256 KiB UTF-8 JSON、10000 节点（键计入）、32 层；精确 JSON 类型、有限数、4096-bit 整数、字符串键，拒绝循环/子类型/非法 Unicode；构造私有副本后编码。 | 主 38 方法中 37 通过、1 符号链接权限跳过；原版同组 114 个失败子项、0 错误。独立补测 13/13 包含请求恰 262144 字节/10000 节点/32 层接受，+1 字节/节点/层在 helper 与 HTTP 对应边界拒绝；超限未构造连接。 | 不限制调用方预先分配的内存；JSON 深度计根、容器、键和标量。只验证既有桥协议，不扩展为全 Web 路由或真实平台兼容。 |
| `_request()` → 固定 `127.0.0.1` 的 `HTTPConnection` → 有界响应 | 不使用代理、不跳转、不自动重试；从连接开始，发送/响应头/响应体共用一个 monotonic 截止，解码后复核。只接受 200、唯一合法 Content-Length、JSON Content-Type、无 Transfer-Encoding及无压缩；正文最多 2 MiB，拒绝截断、重复键、非有限数及超结构预算。响应最多 50000 节点/32 层；finally 关闭连接/响应，构造和关闭异常不回显。 | 真实自有回环慢头/慢体滴流及正常 GET/POST通过。补测响应恰 2097152 字节/50000 节点接受，+1 拒绝；connect 边界注入 0.15 秒延迟，再由真实回环服务头/体各延迟 0.15 秒，0.40 秒预算在 0.406 秒拒绝、0.75 秒预算在 0.469 秒成功。 | connect 延迟是 fixture，不能称为真实慢 TCP 建连验收；同步编码/解析有资源上限，不能抢占任意 Python/OS 调用。正文预算不等于整个 HTTP 报文或应用任务时限。 |
| `status()` / `action()` → 既有 `DesktopBridge` → 虚构 controller | status 强制 platforms=list、open=bool；action 的 ok 必须 bool，失败结果只返回固定文案。网络、解析和服务失败不转发异常/远端错误原文；POST 提示“操作可能已执行，请先核对状态”，不暗示回滚或自动重试。 | 原 server/direct 42 项原断言回归，加客户端到真实桥服务端到 fake controller 的 12 方法，共 54/54。覆盖六动作、实际虚构 descriptor、正常状态、额外字段、认证失败/非法平台/参数不调用 controller、异常/失败固定化、关闭自有桥及成功字符串兼容。RecordService 与 app 既有接线另做静态核对。 | 未导入整套真实应用或执行真实录制/主播写入；Qt 迟到执行、成功业务字符串完整脱敏、真实平台/GUI仍未验。成功字符串保留的对照用例只证明兼容，不是隐私通过证据。 |

- 证据根：`_smoking/security7_20261130_record_client/`；主红/最终报告为 `tests_by_agent/red_report.json` 与 `final_report.json`，边界报告为 `boundaries_by_agent/boundary_report.json`，硬链接复现/修复报告为 `review_by_agent/candidate_descriptor_report.json` / `final_descriptor_report.json`，整链报告为 `result_final.json`。最终客户端 SHA-256=`94e0444df8a85635e4282637d07d42b48fb45196066cc6c886bb648904d37550`，与通过测试的源码副本一致。
- 全部使用选定源码副本、fake config/platform/controller、独立 config/download/logs/AppData/temp 与虚构数据。主 46、补测 11 个自有 HTTP 服务线程全部退出；整链自建服务正常关闭、无残留非 daemon 线程，测试 Python 已退出。审计拒绝外网、真实数据/非选定源码、业务子进程和越界写入；补测有三项审计自测预期拒绝，其它无违规。没有读取/复制/修改真实 Cookie、桥令牌文件、登录快照或用户实例。
- 预检无跟踪文件、reparse或活动测试 Python后，原生删除五个本批成功运行的可再生副本，共12文件、53目录、84429字节；已复核目标均不存在。保留 harness、红绿报告、原版及中间失败证据；历史拒删目录与他人测试不动。
- 后续 SEC-17 仅完成源码只读定位：桌面预加载及 Web 手动业务的 `ensure_ready` 仍有旧快照复制/补登记链，collector/tables 可预加载未绑定旧 state，注入边界存在 Cookie 域继承及子串域判断缺口。当前定时/CLI 的 `run_scheduled()` 已避开 `ensure_ready`，不将该复活链直接归给它。未执行迁移、未读取真实快照、未修复这些接口。SEC-13、SEC-17及全软件安全继续保持未完成。

## 追加现行状态：WebUI 任务结果资源边界（2026-11-30）

本节仅补齐已获具体授权的 `jobs.py` 结果接收/发布与 `server.py` 对应错误分类；不覆盖业务主动日志、所有成功 DTO 的秘密过滤、磁盘配额或业务总时长，也不将下方历史观察改写为全部完成。

| 接口/调用链 | 适用风险与实际执行边界 | 本次验证 | 未覆盖/限制 |
| --- | --- | --- | --- |
| `Job(...)` / 业务直接赋 `job.result` / worker 返回字典 → `Job.__setattr__` → `_copy_result` | 顶层仅 `None` 或精确 dict；精确 JSON 类型、字符串键、有限数、整数最多 4096 bit。先按最多 20000 节点（键计入）、32 层及原始字节预限额构造私有副本，再按默认 JSON 空格格式核对 UTF-8 总量最多 1 MiB；拒绝循环、非法 Unicode、自定义子类型及不支持类型。赋值失败不替换此前有效值，不调用对象转换钩子。 | 原 26 方法红测为 28 个失败子项、0 错误；同组最终 26/26 通过。覆盖 ASCII/UTF-8/转义后精确字节边界、节点/深度/循环/类型/数值、实际默认上限和引用隔离。 | 不能限制生产者在调用前已分配的内存；并非进程内存沙箱。旧业务结果超限或带 tuple/Path 等会拒绝，未做全业务真实数据兼容验收。worker 非字典返回沿用原忽略语义，直接赋 result 则严格校验。 |
| `JobManager._run` 成功 / `JobCancelled` / 普通异常 → `_check_result` | 三种终态前复验已有回执。拒绝标记不会因业务捕获/包装异常或随后写入合法结果而消失；统一 error、清空结果、无下载链接，固定提示“操作可能已执行，请先核对状态”。有效取消/失败部分回执仍保留，日志不带被拒结果。 | 独立 8 方法在原版复现 15 个失败子项、0 错误，最终 8/8 通过；包含吞拒绝后的三终态、内部变异后三终态、32/33 深度、别名重复计费、类型钩子和旧返回语义。该组只测 jobs，不是 HTTP 证据。 | 业务副作用可能已发生，不声明回滚或建议自动重试；不强杀同步业务。并非所有业务成功/日志字段脱敏。 |
| `app.py:get_job` → `Job.public` → `server.py:Handler._handle` | app 既有任务轮询静态接线仍使用 public。public 再校验并返回独立快照；结果损坏不进入 HTTP 序列化。专用 `JobResultError` 捕获位于参数 ValueError 前，固定 HTTP 500 与核对状态提示，不将内部结果错误误报为 400。原认证与 Origin 规则不变。 | 26 方法中自有回环 HTTP 覆盖正常、未授权与内部损坏固定 500/无 canary；既有 server/jobs 40/40 回归重新通过，含头体绝对截止、连接/任务容量、认证、错误脱敏、取消及产物路径。 | HTTP 使用自建服务与虚构回调，app 整体仅核对实际轮询接线；没有启动真实应用，不等于 312 路由或所有 DTO 验收。结果 1 MiB 不等于完整 HTTP 响应或产物磁盘预算。 |

- 证据目录：`_smoking/security6_20261130_job_results/`。主测试 `verify_results.py green`、独立 `reviewer/review_extra.py current_verified`、旧回归归属副本 `verify_web_regression.py`；采用 `red_results.json`、`green_results.json`、`reviewer/*_verified_extra_results.json`、`result_fixed.json` 及 `verification.json`。辅助补测最初测试上下文错误的报告保留，不计作产品缺陷；最终红测无错误。
- 最终生产 SHA-256：`jobs.py=0414570cede04ca33987605a86e0c5ebc45cbb6afc017e66ce0f14f678dda04b`；`server.py=acedbe70d3dc8b46347449b261b49fae9358be66c5ac015194d9ed14d2e31654`。与已通过副本逐字节一致，AST/内存编译通过；不导入主工作区应用验证。
- 仅使用选定源码副本、独立临时目录/AppData、虚构数据与自有临时回环端口；审计钩子拒绝外部网络、真实数据目录、业务子进程及隔离范围外写入。自建服务/任务正常关闭，收尾无本批活动 Python。未读取/复制/改动真实凭据，不操作用户实例。
- 预检后原生删除本批两个成功运行的可再生副本（12 文件、86146 字节），复核两目录均不存在；保留可复用 harness、红绿报告及原版/中间失败和独立复核证据。历史被拒清理路径不触碰、不换工具重试。SEC-11 与全软件安全仍保持部分完成。

## 第二至五批现行状态（2026-11-30）

本节是后续修复的现行事实，覆盖下方首轮历史基线中对应的“未修复/待授权”。用户已授权本轮Web后端、FFprobe、解压、录制桥和供应链具体范围；局部通过不代表全软件安全完成。

| 编号/执行边界 | 当前实现及隔离证据 | 未闭环范围 |
| --- | --- | --- |
| I-08 auth存储 | f482b386：严格旧值、合作限时锁、版本冲突、同盘临时替换与缓存提交顺序；存储25、前轮17、离屏总开关3通过 | 不承诺非合作进程并发/断电持久性；真实Cookie未参与 |
| I-09 三个非Cookie密钥存储及保存调用方 | 加密失败拒绝、损坏旧值不覆盖、Key失败不再写普通配置；113通过 | 无两文件原子事务、全库秘密识别 |
| I-15/I-16 备份导入/导出 | 导入41、DB18、面板10通过；导出40项中38通过/2权限跳过。白名单读取、字段过滤、排除凭据/profile/快照、原子发布 | 仅指定配置子集；不支持image_sorter/cover_maker/certificate_maker配置；Web备份缺既有后端能力 |
| I-02/I-04 Web server/jobs | 15秒头体同一绝对截止、32连接、输入/framing及固定异常；4活跃/128保留任务产物/300×2000日志限制；40通过 | 全312字面路由、业务主动日志与成功DTO、业务总时长/磁盘字节配额、公网HTTPS强制未完成 |
| I-05 Web启动 | 专用child环境传令牌且入口消费清除、旧argv拒绝、HMAC就绪门禁及自有进程生命周期；13项、独立复核、settings接线6项通过 | 非同OS账户隔离；真实旧URL文件未操作，未验公网/真实桌面部署 |
| I-12/I-13/I-14 共享7-Zip与桌面自动解压 | 快照预检、路径/格式/资源拒绝、逐项计量、暂存新目录发布；四入口口令stdin；有界输出/时间、Windows Job内存及并发限制；主42、补充13通过，桌面实际方法AST接线包含在主测试内 | 已有输出目录、未知/可执行/脚本类型、分卷拒绝；非Windows内存/全格式兼容未验，未跑真实厂商7z；本轮补程序/DLL持柄、受限环境与暂停创建复验，内置缺可信清单拒绝且不降级，详见 [SEC-13续批](SEC-13_2026-12-01.md) |
| I-21 FFprobe | 4MiB stdout、丢弃stderr、30秒绝对预算、终止等待与Windows Job；线程启动失败和NaN/Inf拒绝；原10、真实自有辅助进程12通过 | 辅助进程缩短预算验证；无真实媒体/系统FFprobe，其它子进程未全验 |
| I-06 录制控制桥server/direct/client | server/direct入站256KiB、出站2MiB、8连接/4调用、头体同一10秒截止；客户端补齐描述文件/JSON预算、固定本机目标、传输总截止/有界响应与固定失败；主37通过/1权限跳过、补充13、硬链接1、整链含既有42项共54通过，详见上方现行节 | Qt迟到执行、历史令牌生命周期与固定成功回执已由后续桥接子批限定验收；封面及本轮媒体/归档执行边界见 [SEC-13续批](SEC-13_2026-12-01.md)。不接真实录制，不外推全平台兼容 |
| I-20 四网盘普通下载/本地落盘 | HTTPS/DNS/IP/TLS/逐跳凭据、代理拒绝、响应/重试/总量/时限；网络129、本地链接/元数据/替换保旧9通过 | 未知CDN、HTTP、代理、需CDN账户Cookie的115路径拒绝；无真实平台兼容，其它列表/账户/上传API未覆盖 |
| SEC-15 打包隐私扫描（2026-12-05 现行） | 固定 a6a92461 包1349跟踪文件匹配fresh git archive，无WIP；dist897/436123209B，原扫描81.734秒通过，安装器list/test/extract退出0，901条目中897app逐名/长度/SHA一致。新包AES正常/缺依赖两个新进程各10/10、exit0，真实portable/AES-NI KAT/往返及四入口exact RuntimeError/decode空通过；19应用+10Crypto与19应用模块绑定，769为源指纹数，原包/副本不变。补录Web文件/目录执行撤销、子文件保留、重放拒绝及三阶段可控时钟期限拒绝。详见[12-05现行矩阵](SEC-15_2026-12-03.md) | SEC-15仍OPEN：原build退出码/日志未知，Setup未执行，固定包已非当前main。Certificate v4仍45/46、exit1，完整路径已有记录但缺当次open mode/flags；v5仅准备且改判定不能作原门禁绿。总结cold/新包总结及历史接口整链、裁切/普通main/45页导航/八核心/真实平台native、安装生命周期、字体布局/Edge180秒启动失败、symlink1314/真实120秒/OS硬截止、FULL与scanner/audit范围仍缺。无软件处理逻辑修改；收尾远端复查直连失败/代理不可达/SSH公钥拒绝，沿已确认本地最新授权仅三文档本地提交、不push；旧失败保留。 |
| SEC-15 打包隐私扫描（截至 12-04 历史） | 原名称/链接/预算/单层ZIP与去NUL流尾、8192前缀拒绝/短read头保留；既有251/1507/656分组、原75（73通过/2权限skip）/24/3/公开31已验，原受限MainWindow/45注册静态/合成裁切保留。旧冻结桌面文件改名73/73、取消57/57、12模块；旧MusicTag空页/生命周期、真实AES双KAT、内存56/56、48模块与4Crypto库来源证据保留。本批仅三overlay重建1106源（1103继承）STANDARD：派生AES同70项62通过/8明文失败→70/70；离线65wheel、构建2190文件/57运行包，构建696.752秒exit0；新dist836/432147688B，安装器125231511B，列表/CRC/840解包及836app字节闭包通过；三overlay完整PYZ代码匹配已测源、18requests匹配固定wheel。新总结warm两轮同53/53、整体true/exit0，六worker/GUI回调、三cache链与四阶段身份、34模块指纹通过，network/process/registry/database0；见[12-04现行冻结补验](SEC-15_2026-12-03.md) | 仅具体候选与已列受限工作流，非当前main全量包；旧失败/reader误拒/冷平台阻塞保留。源码总结74契约与78顺序补充（含原74）、源码warm原53红绿证据保持，新冻结warm成功不代表cold；worker前缓存自然已热，无主动预热/重置/豁免，Python audit非OS/native沙箱，write13不能称零副作用。本轮AES70为替身契约，包内只静态绑定，不冒称新包真实KAT/缺依赖动态或旧页面重跑。Certificate固定空白页两轮同46项45/46，唯一imports/open/outside_exact_read_paths拒绝；v3栈定位到Shiboken inspect/linecache/importlib源码读取链，basename为pyimod02_importers.py。完整路径未留存；PyInstaller loader静态证据仅支持较强推断，具体loader与产品根因未确证，拒绝保持。目录本身改名拒绝、symlink1314未调用服务、120秒预算未耗尽及Web未重验边界保持。新包其它页面、常规main/全页/八核心、真实安装升级卸载/账户平台媒体及素材导入导出/完整字体覆盖/FULL/完整发布与六入口整链HTTP/native安全仍未验，SEC-15仍OPEN，FULL拒绝保持；扫描不识别任意秘密或PE/PYZ/模型内层。Setup未执行，无真实Cookie/数据或用户实例操作。本批直连重置、三代理端口不可达、告知后SSH443公钥拒绝，远端未验证，沿用户本地最新授权仅三文档自有段/行本地提交未push；独立文件回读另见专项，不计新业务场景 |
| SEC-14/16 依赖及组件消费者 | 既有trust38、组件消费者29、代理安装器70通过/3权限跳过、离线pip/构建17、依赖进程9、代理执行链28及设置离屏5状态；第五批新增57个固定wheel完整复验与真实隔离离线安装、pip check、30模块导入和7项最小功能通过；26直接依赖/53有效依赖边核对及9705个安装文件内容比对通过，详见供应链审计现行节 | 全应用及其它平台/原生推理/工具链/许可未完成；冷缓存网络预取超时，不能声称自动全量下载时限通过；安装内容核对不覆盖66条排除记录、pip生成/额外文件或宿主；CLIP/browser自动下载与FULL拒绝；proxy API/网络/进程整体仍非本次闭环范围 |
| I-10 腾讯文档快照、job/HTTP、图片及浏览器身份 | 旧快照授权/预载/补登记/业务回写已切断；HTTP主74/独立69、job主23/独立29、图片主当前/旧API各45/独立46/47/终审8；本批browser/preview/probe及body_images/archive接入，主75、传输49、诊断2、正文图33、组合6、归档12/10/7分别通过，详见顶部现行节，各组不相加 | SEC-17仍未完成：独立GUI/Web collect→save及Web最终回执、init/versions内部窗口，ABA/TOCTOU/原子提交/跨进程/账号分区/DB单writer与job总预算、真实兼容/恶意图片/全GUI/构建；上批Windows同目标并发replace偶发拒绝保留。真实Cookie/快照/旧副本禁止修改/删除/迁移/复制测试 |

I-17 SQL、I-18公开网络、I-19音乐网络不因其它领域通过而成为已验收。579份Python源码AST通过只代表语法检查。测试使用_smoking下选定源码副本、虚构数据、独立目录及自有回环端口/进程；通过数不能相加当全软件覆盖率。详细命令、结果与Git记录见唯一当日总结。

## 第四批：代理执行完整性（本次已具体授权）

用户明确授权 core.py 的 resolve_core/start、设置页代理检测及必要 install.py 接线。未知来源旧内核可能不可启动；未授权并未实施代理 API、提供商、网络或通用进程生命周期重构。

| 接口/调用链 | 执行边界及适用风险 | 实际隔离验证 | 限制 |
| --- | --- | --- | --- |
| install.require_verified_core → installed / core.resolve_core | 只读受控根、拒绝链接/多硬链接；固定官方 ZIP 长度/hash、受限 ZIP 派生 exe hash、逐次复验；固定失败且不回退 PATH/捆绑/自定义 | 正常、篡改/缺包/硬链接、校验依赖异常、无目录创建、显式越界路径拒绝；包含在28项 | candidates 仅保留历史候选查询，不再参与解析/执行；非完整主机文件系统或同账户攻击隔离 |
| core.start / 既有 enable 与启动恢复调用链 | 独立执行强制校验，不信任解析器缓存；配置/运行文件/日志准备前及 Popen 前复验；失败关闭自有日志，拒绝创建进程；已运行分支不终止用户进程 | 假 Popen 正常路径、直接调用/解析器覆盖、准备中篡改、启动失败收尾；真实 enable 函数 AST 接线验证失败不启用环境/写启用状态；28项全通过 | 无真实代理执行、启动恢复线程、真实网络/提供商验证；校验到 CreateProcess 仍有外部同账户替换竞争窗口，不承诺操作系统级原子执行 |
| settings._check_proxy_core_detail → installed/cache_ready → 依赖行渲染 | 未验证文件不显示已找到；完整可信 ZIP 仅显示待安装；部分下载不称可续传；校验异常固定状态 | 原22项红测19失败/2错误/1通过，修后原断言22通过，扩展后28通过；完整设置页离屏5状态通过 | 页面构造使用源码副本，on_show 与无关 LLM refresh 打桩，依赖列表限制为真实代理检测/渲染；非全设置页功能/真实桌面验收 |

安装器最新回归70通过、3符号链接因WinError1314权限跳过，与前次统计独立。新验证只使用虚构包、假进程、独立config/download/logs/AppData/temp；无代理或真实用户实例启停。

## 首轮历史基线（保留审计轨迹）

> 以下为首轮当时观察，相关“未修复/未授权”描述由上方现行节取代；未明确闭环的缺口继续保留。

## 范围、方法与结论限制

- 首轮盘点只读 `src` 下 Python 源码，使用 `rg`、源码逐段阅读与标准库 AST；没有导入应用模块或启动应用。随后对备份导入做了局部隔离回归：仅精确复制所需源码到 `_smoking/` 独立程序根，使用全新虚构 SQLite、独立 config/download/logs/TEMP；没有读取真实配置、凭据、下载、日志、浏览器状态或数据库，也未启动用户应用、业务子进程或发起应用/平台网络请求。
- 协作初始基线为 `53e7828a`；主 Agent 已完成本次远端检查并告知本地领先、远端独有为 0。本 Agent 未重复 fetch、暂存或提交；检查期间观察到共享主线前进至 `816d545f`，本文按实际函数名定位，不将并行变化计为自己的实现。
- 语法候选扫描：574 个 `.py` 文件 AST 解析成功、解析失败 0；识别 91 个 `subprocess` 候选、418 个 SQL 调用候选、315 个网络调用候选。`webui/app.py` 检出 312 个使用字面路径的路由注册。计数不是独立接口数或完整调用图，名称别名、动态调用、第三方内部行为和所有参数流尚未逐一证明。
- 对 AST 中的调用关键字检查，未发现字面量 `shell=True`、调用实参 `verify=False` 或 `os.system` / `os.popen` 调用。`optional_runtime.py` 的 `verify=False` 是自有函数默认参数，并非禁用 TLS。这一结果仅排除所检语法形态，不能证明没有命令注入、TLS 缺口或网络越界。
- 首轮静态候选扫描不等于安全验收；后续仅 I-08 的本次加密保存与错误透传范围、I-15 的本次配置/资产导入范围补有对应隔离证据。其它条目保持各自的未验证或缺口状态，不能用认证/备份局部通过替代全软件或全部 Web 路由验收。
- 本安全批次业务源码修改由相应 writer 完成，范围为 `src/auth.py`、`src/toolbox/backup.py`、`src/toolbox/tcdoc/openapi.py:clear_credentials` 的失败透传，以及 `src/gui_qt/pages/backup_panel.py` 的文案与真实统计键接入。本 Agent 仅维护本盘点和独占 DB harness，不把并行实现记为自己的改动；最终提交由主 Agent 汇总。

状态口径：**已有未验证**表示读到实际防护代码、本轮未跑行为验证；**明确缺口**表示可定位的执行路径未符合现行安全基线，不表示已经发生真实泄漏；**受限阻塞**表示后续修改须先满足具体模块、底层或真实数据边界；**已有已验证**仅用于具有对应正常/拒绝/失败证据且版本适用的条目。

## 首轮入口与执行链路

| 编号 / 领域 | 实际入口与调用链 | 静态看到的底层保护 | 状态、缺口与下一步 |
| --- | --- | --- | --- |
| I-01 HTTP 认证 / 授权 | `src/toolbox/webui/server.py:WebUIServer._dispatch` → `_auth` / `_master_token_ok` / `_session_valid` → `webui/app.py` 注册服务 | Token 常量时间比较；短期会话内存保存、过期拒绝、数量上限；业务分发前统一认证；POST 校验 Origin 与 Host；公开健康检查只返回 `ok` | **已有未验证**。后续逐路由确认没有自行旁路，覆盖无 Token、错误 / 过期票据、错误 Origin、正常调用及零写入拒绝证据。不能将单主 Token 等同多用户资源隔离。 |
| I-02 HTTP 输入 / 资源限制 | `server.py:_make_handler.Handler._handle` → JSON 解析 → `_dispatch` | 默认 2 MiB 请求体限制、显式上传上限最大 32 MiB、负长度和非对象 JSON 拒绝；较大上传先认证 | **已有未验证 + 明确缺口**。普通请求在认证前读取 body；`_ThreadingServer` 未见连接读取超时或并发连接上限。需隔离验证慢 body、不完整长度和超时收尾，不能把大小限制当耗时限制。 |
| I-03 静态资源 / 浏览器边界 | `server.py:Handler.do_GET` → 固定 `_STATIC` → `_read_static` / `_headers` | 固定资源清单、resolve 后根目录包含检查、CSP、no-sniff、禁止框架嵌入、no-referrer；访问日志被禁用 | **已有未验证**。复核编码路径、异常读取、响应头和缓存；前端安全不替代业务执行边界。 |
| I-04 后台任务与错误日志 | `webui/services/*` → `jobs.py:JobManager.submit` → `_run` → `Job.public` / `/api/jobs/<id>` | 任务目录独立，`Job.add_file` 检查产物位于 workspace 内；公开产物只用文件名；日志数量有界 | **明确缺口**。`Job.log` 接受原始文本；`_run` 将 `str(exc)[:500]` 放入公开 error/logs，并把原异常和 traceback 写日志；通用兜底没有脱敏。`submit` 每次起新线程，未见全局并发上限；过期清理未区分仍运行任务。需独立的横切错误与任务资源验收。 |
| I-05 WebUI 启动凭据 | `src/toolbox/webui_launcher.py:WebUILauncher._spawn` → `subprocess.Popen` | 参数列表、明确解释器和 cwd、Windows 无窗口、独立微信能力通过子进程 env 传递 | **明确缺口**。第 224 行把主访问 Token 放入 `--webui-token=...` 命令行参数；进程参数暴露边界仍存在。不得读取当前运行进程参数来取证。 |
| I-06 本机录制控制桥 | `webui/app.py:/api/record/control` → `services/record.py:RecordService.control` → `webui_record_bridge` → `live_record_bridge.py:Handler.do_POST` → 桌面 controller | 仅监听 127.0.0.1；随机 Token、常量时间比较、动作白名单；服务做平台 / 房间与动作基本校验 | **已有未验证 + 明确缺口 / 受限阻塞**。桥 handler 没有 body 大小 / 读取超时限制，异常原文返回客户端；后端桥改动须具体列明文件、录制行为和范围，不能借 WebUI L2 授权修改。未操作用户实例。 |
| I-07 微信临时阅读会话桥 | `src/wechat_session.py:webui_environment` → `_BrokerServer` / `_BrokerHandler.do_GET` → `_local_session` | 仅回环；请求必须匹配固定路径、Host、客户端地址、Bearer capability；拒绝 Origin；连接 3 秒超时；能力只进主动创建的子进程环境 | **已有未验证**。返回内容是服务间敏感票据，不是公开 DTO；需 fake 会话验证边界、过期、换号失效和错误脱敏。本轮未读取任何会话。 |
| I-08 Cookie 保存 / 有效读取 | `src/auth.py:get_cookie` / `save_cookies` / `_encrypt_cookie` → 统一存储；`tcdoc/openapi.py:save_credentials` / `clear_credentials` → 统一保存/清除；管理器错误路径 | 现已将加密异常的原文明文回退改为固定安全错误，失败发生在打开存储文件前；时间字典先复制以避免失败污染缓存；OpenAPI 清除入口不再吞掉保存失败 | **本次加密保存及关联错误透传范围已有已验证**。SEC-01 最终交接 17 项全绿，覆盖正常加密、缺依赖/加密失败、整文件与缓存时间保持、旧格式只读兼容、OpenAPI save/clear 和管理器清除失败无后续副作用。仅使用隔离虚构凭据；不扩大为全部登录能力/快照链已验收，I-10 缺口仍在；save_cookies/set_cookie_enabled 的普通 I/O 原子性与并发尚未修复，见根任务表 SEC-09。 |
| I-09 非 Cookie Secret 保存 | `webwiki/credentials.py:save` → `_encrypt`；`livestream_summary/config.py:save_api_key` → `_encrypt`；`webwiki/analytics.py:save_password` → `_encrypt` | 使用各自 Fernet 密钥派生 / 独立盐；有密文前缀 | **明确缺口，建议 P0**。三个 `_encrypt` 均在加密异常时 `return text`，分别涉及 GitHub Token、模型 API Key、站点密码。仅证明存在代码路径，未确认真实文件内容。需按管理层范围单独修复并隔离验收，不迁移 / 重加密真实存储。 |
| I-10 腾讯文档登录快照联动 | `tcdoc/session.py:has_login` → `cookie_string` / `state_path`；`apply_to_context` → 浏览器 context | 当前 `cookie_string()` 调用有效 `auth.get_cookie`；`stored_cookie_string()` 另用于展示 | **明确缺口 / 受限阻塞**。`has_login` 仍可由快照文件存在放行，`apply_to_context` 注入失败后依赖原快照继续。快照与当前账号 / 总开关 / 清除状态关联需逐调用方验证；不能误写为 `cookie_string` 直接绕过有效读取。真实快照禁写、禁删、禁复制测试。 |
| I-11 本地产物下载 | `services/artifacts.py:ArtifactService.file` → `webui_artifacts.py:resolve_file` → FileResponse | kind 清单、resolve 后根目录检查；购物内部隐藏文件拒绝；预览限制图片后缀和 20 MiB | **已有未验证**。补相对 / 绝对 / 编码路径、符号链接 / junction、文件变更竞态与错误脱敏验证；初次路径检查不能单独证明打开时仍为同一文件。 |
| I-12 网盘 Web 自动解压 | `services/netdisk.py` → `webui_netdisk.py:cloud_download` → `_validate_extract_paths` → `sevenzip.list_archive_limited` → `sevenzip.extract` | 输入 / 输出目录包含及 reparse 检查；目录输出、单行、条目、总量有界；拒绝链接、穿越、加密包；单文件 5 GiB、总量 10 GiB、10000 项、500 倍压缩比 | **已有未验证**。确认预检到执行无包替换 / 目录替换，并覆盖取消和实际写入限额；不能把“目录声明总量”当实际解压写入计量证明。 |
| I-13 桌面网盘自动解压 | `gui_qt/pages/quark_download.py:_extract_results` → `sevenzip.extract` | 有取消事件、7-Zip 可用性检测 | **明确缺口**。与 Web 链不同，此处没有调用有界目录预检，直接 `overwrite=True` 解压。共享 extract 也未统一强制预检；需独立桌面范围及恶意包 / 上限 / 失败后数据完整性验收。 |
| I-14 7-Zip 口令 / 子进程 | `sevenzip.py:list_archive` / `extract` / `test_archive` / `compress` → 7z subprocess | 参数列表、`--` 文件名分隔，部分调用有超时 / 取消 / 终止等待；`list_archive_limited` 有输出与时间限制 | **明确缺口**。口令以 `-p{password}` 传 argv（如 extract 第 477 行、compress 第 543 行）；与 Secret 不进命令行规则不符。须使用工具确实支持的安全输入方式，做不到则停用相应能力并明确提示，不能虚构 stdin 支持。 |
| I-15 配置 / 资产备份导入 | 全局设置 / `gui_qt/pages/backup_panel.py` → `backup.py:import_config` / `import_assets` → 预检、暂存、事务及 `_merge_db` | ZIP/目录路径、重解析点/多链接、格式版本、条目/单文件/总量/压缩比及实际流字节限额；配置导入拒绝已列登录存储、带跨进程锁和哈希冲突检测的恢复日志；资产不覆盖已有文件；DB 源只读、trusted_schema 关闭、资源限额和有界分批，只用本地 canonical schema 建表与已知旧列演进，事务内按 dedup_key 跳过重复 | **本次导入范围已有已验证**：主 harness 41 项全绿；独立 DB 专项 18 项全绿，覆盖公开 ZIP/目录入口及直接执行边界，见下方证据。配置失败恢复与单 DB 合并具有对应隔离证据；资产跨文件/跨库不是全局回滚事务，失败/取消保留已完成项目并允许安全重试。WebUI 备份因缺既有 L3/API 受后端授权阻塞，本轮未改 Web。 |
| I-16 备份导出凭据覆盖 | `backup.py:export_config` → `_collect_config_entries` → 全 config 枚举 → zip.write | 有资产 / 缓存 / 临时后缀排除，但当前导出仍未排除全部凭据文件；面板现已提示导出可能包含登录数据 | **明确缺口，未修复**。本次实现为导入防护，不包含导出过滤；代码仍存在将受保护账户存储及其它 Secret 纳入导出的路径。文案提示不替代底层过滤，也不构成 Agent 执行真实导出的授权；不得读取或复制真实凭据来取证。 |
| I-17 SQL 查询 / 删除 | `services/assets.py` → `asset_query` / `webui_assets_db.py:delete_rows` → `increment_db` / `collected_store` | `increment_db._norm_platform` 清洗平台名；`_order_clause` 使用列白名单；查询数据参数绑定；`collected_store` 组合固定 SQL 条件并绑定值；删除确认、1–200 条和现有表校验位于服务 / L3 | **已有未验证**。f-string SQL 不直接等同注入，需逐一确认动态标识符来源；补恶意平台 / 排序键 / 数据值、损坏库、事务失败和零误删验证。未读取实际库。 |
| I-18 平台公开网络抓取 | `wechat_library` / `webui_collect_tools` → `src/platforms/wechat_article.py:fetch_article` / `_read_url` / `download_images` | 精确平台 / 图片 host、限定协议、逐跳重验、关闭自动重定向；timeout、Content-Type、声明长度与实际流大小校验；公开请求去 Authorization / Cookie，网络异常转固定文案 | **已有未验证**。补恶意 URL、跨域跳转、无长度超大流、认证请求重定向及取消；DNS / 代理边界仍需假传输证据。 |
| I-19 音乐 URL 与封面网络输入 | `services/music_download.py` → `webui_music_resolve.py:validate_payload` / `_checked_url` / `_cover_preview` | 精确 host、协议 / 端口 / userinfo / 控制字符限制；封面去签名 query；不随重定向、trust_env=False、有字节和耗时限制，图片解码复验 | **已有未验证**。需逐实体接口确认接入，不以 `_checked_url` 公共函数一项测试替代完整解析 / 导出调用链。 |
| I-20 网盘直链与凭据目标 | `webui_netdisk.py:cloud_download` / 桌面下载 → `quark/download.py:Downloader._link` → `_stream` → provider `download_headers` / `headers_for_download` | 有连接 / 读取 timeout、分块 / 取消、断点续传；夸克 Cookie 刷新只在内存，不回写管理器 | **明确缺口 + 未验证**。初始直链未见统一 host / 地址范围与凭据目标白名单；夸克只对 `video-` / `video.` 前缀去 Cookie，139 直接生成账户 Cookie 头；共享 `_stream` 使用自动重定向。需 fake 传输证明每跳目标、敏感头与 jar 的作用域；不能因 requests 可能清头就声称已经安全，也不直接断言已实际跨域泄漏。 |
| I-21 媒体探测子进程 | 多个媒体 / 核心模块 → `utils.py:get_video_info` → ffprobe `Popen.communicate` | 参数列表、受控查找可执行文件、30 秒 communicate 超时 | **明确缺口 / 受限阻塞**。超时走 generic except 返回错误，未见对应 terminate/kill + wait，输出也以完整 PIPE 收集。共享 utils 影响核心模块，须具体列受影响模块及范围后再改。 |
| I-22 腾讯文档外部写入 | `tcdoc/import_local.py:LocalImportClient` 写方法 → `validate_target`；`import_pending.py` 写编排 → 跨进程 `_write_lock` | 执行层固定正式 doc + 两表白名单；测试签名参数不开放写入；未知写入结果有独立错误类别，避免盲目重试 | **已有未验证 / 外部操作受限**。静态白名单存在不授权执行；后续只以 fake 请求验证白名单、动作、失败回读和未知结果。完整歌曲等其它表始终禁止写入。 |

## 可优先进入后续计划的缺口

| 建议优先级 | 缺口及证据 | 允许的下一步与最小隔离验收 |
| --- | --- | --- |
| P0 | I-09 非 Cookie Secret 加密异常返回明文 | 按对应管理层范围修改；mock 缺依赖 / 加密异常，以全新虚构文件验证拒绝、原文件字节不变、无 Secret 错误和日志；不重新加密真实文件。 |
| P1 | I-05 主 Token 与 I-14 压缩口令进入 argv | 核对实际可用的传输机制；fake Popen 检查参数无 Secret，正常 / 错误 / 取消路径无残留；不从用户进程参数读取验证。 |
| P1 | I-04 通用任务错误 / 日志未脱敏 | 以虚构带路径、Authorization、Cookie、签名 URL 的异常验证公开 DTO、任务日志和服务日志均只含安全文案；保留错误类型与诊断编号。需独立授权相关横切后端。 |
| P1 | I-13 桌面解压没接有界预检 | 只在隔离目录用虚构穿越、链接、超量、重复项及坏包；验证执行前拒绝和原数据不变，覆盖检查到写入竞态。 |
| P1 | I-20 网盘初始直链 / 重定向凭据范围 | 用 fake provider + 传输，无真实网络；检查未知 host / 内网 / userinfo / 非 HTTP、跨域跳转、Cookie jar 域范围和每跳敏感头。先核定平台必须的目标清单，不能直接删除兼容性。 |
| P1 / 按暴露面排序 | I-02 / I-06 HTTP 慢读和资源边界 | 新建隔离回环服务、假 controller、独立端口；慢请求 / 无完成 body / 过量并发后可超时收尾，未鉴权请求零业务副作用；不关闭用户服务。 |
| P1 / 受限 | I-10 腾讯文档快照失效关联 | fake auth 与全新虚构 snapshot：关闭 / 清除 / 换号 / 过期均不能由旧 snapshot 继续授权；不触碰真实凭据或快照，不执行远程写入。 |
| P2 / 核心受限 | I-21 媒体探测超时收尾及输出上限 | fake 子进程验证超时后的终止、等待和有界输出；如需真实辅助进程，只启动本任务隔离进程，并列清受影响核心模块后按具体授权执行。 |
| P1 / 未修复 | I-16 配置导出仍可覆盖凭据 | 单独列明导出过滤范围并取得相应授权后，以全新虚构配置验证不读入/不复制凭据；导入拒绝和面板提示不等于导出已安全。 |

## 本次局部实现与隔离证据

- **认证加密与调用方验证**：`_smoking/security_20261130_auth/verify_auth.py`；SEC-01 经主 Agent 最终交接 17 项全绿。本 Agent 静态核对源码差异与 harness 用例，没有重复运行认证测试。覆盖正常保存、缺依赖/加密异常拒绝、首次失败不建文件、部分加密失败不改整文件、set/clear 失败后时间缓存与文件不变、旧密文与旧明文只读兼容；还从源码 AST 提取实际 OpenAPI save/clear 函数和管理器 `_clear` 方法在虚构环境验证，失败向上传递、管理器不报告成功、不刷新/通知或清缓存。AST 方法级验证不等于整窗/真实登录验收；真实 Cookie 存储未参与。
- **配置/资产导入主验证**：`_smoking/security_20261130_backup/verify_backup.py`；主 Agent 提供并由本 Agent 回读 `result_original.json` / `result_fixed.json`。原 HEAD 的 35 项基线出现 51 个失败子项和 6 个错误；扩展后的当前工作源码 41 项、0 失败、0 错误、0 跳过，新增 6 方法未重新计入原版基线。覆盖正常配置/资产导入、版本/manifest、ZIP 路径与冲突/链接、声明及流式资源限额、凭据目标拒绝、配置暂存/替换/恢复故障及取消、目录模式与资产不覆盖。补充覆盖目标祖先冲突正反顺序、真实 Windows 导入锁占用、解析后的凭据路径拒绝（受控 Path.resolve 模拟，不是实际 NTFS 短名）、完整恢复日志预验、日志字节限额及旧文件增长的哈希读取上限。此为隔离虚构环境结果，不是对真实配置执行恢复。
- **独立 DB 验证**：执行 `python -B _smoking/security_20261130_db/verify_db.py`，最新 18 项、0 失败、0 错误、退出 0；Python 3.12.0 / SQLite 3.42.0。被测 `src/toolbox/backup.py` SHA-256 为 `ee12418a15a9d35f75aec695ca9fa926d87b0c7be4a357ae9b5ba1b3906ad1fa`，结果存于该 harness 目录的 `latest_result.json`。源码仅精确复制六个 Python 文件，审计钩子禁止目录外写入、真实 config/download/logs 访问、网络和子进程。
- **DB 正常/兼容接入证据**：公开 `import_assets` 的 ZIP 与目录两入口；目标不存在按本地结构创建、重复导入新增为 0 且原行不变；旧源缺 `content_key`、旧目标补此已知列后再次导入仍为 0；已有本地 `_meta` 标记保持，外部 `_meta` / `_content_keys` 不导入。正常 fixture 来自本地 `_CREATE_TABLE` / `COLUMNS`，包含虚构中文文本、JSON、整数及 NULL。
- **DB 拒绝/失败证据**：未知表、额外普通 JSON 列、非 canonical JSON 类型、损坏库、空去重键、降低后的行数/单值限额均拒绝；预取消不创建目标库；首批写入后取消，以及后表故障，均保留原 DB 逻辑状态与 SHA-256，后者还验证前表新增行和已执行的 ALTER 同时回滚；新目标写入失败不留下目标库或临时 DB。源库只读、query_only、trusted_schema 及 ATTACH 限额另有直接执行边界验证。没有构造或执行外部恶意脚本，没有真实网络。
- **清理与证据边界**：成功 run 的源码副本、虚构库与临时输出已清理；首轮 harness 自身 fixture 连接未显式关闭引起的清理错误已修复并清理，不计为业务缺陷。只保留可复用脚本和无敏感数据的结果摘要，均在被忽略的 `_smoking/`，不暂存/提交。该 DB harness 是修复后专项验证，不冒称其自身完成了修复前失败复现。
- **桌面面板隔离验证**：主 Agent 最终交接 `_smoking/security_20261130_ui/verify_ui.py` 的 8 项全绿；本 Agent 回读 `latest_result.json` 确认 8 项、0 失败、0 错误、0 跳过。实际 `BackupPanel` 离屏构造，fake engine/common.run_bg，覆盖配置确认/成功/拒绝、资产真实统计/拒绝/取消/进度及标签 heightForWidth 几何。截图环境缺少中文字体，只能确认几何和回调，不能宣称完整视觉或原生 Windows 验收。
- **WebUI 分层结论**：WebUI 备份缺少既有 L3/API，属于后端能力/授权阻塞，**不是桌面专属**；不能借 L2 同步新增后端，本轮没有 WebUI 修改，也不记为跨端同步完成。

## 尚未覆盖和授权边界

- 尚未逐一建立 312 个字面 Web 路由的完整输入到存储 / 平台副作用调用图；桌面所有信号连接、定时任务、CLI、动态路由、所有平台适配器与第三方内部重定向 / Cookie 行为仍需后续分批盘点。不能将本文件记为“全软件每接口已安全验收”。
- 本轮没有做在线漏洞查询、依赖解析或发布产物检查；该方向由 SEC-06 writer 单独核实，不能据当前源码宣称存在某个已知 CVE，亦不能宣称无漏洞。
- 核心八模块含共享代码的直接 / 间接影响仍须具体授权；WebUI 仅限 L2，新增安全规则和盘点不授权修改 L3–L5。真实 Cookie、登录快照和同源旧副本绝不写入、迁移、刷新、删除、复制测试或自动回滚。
- 用户运行中实例保持原状；本轮没有接入真实实例、创建真实数据库快照、执行真实备份导出、调用腾讯文档写入、安装依赖、部署、推送或发布。隔离导入只读入新造虚构数据，不复制真实数据。
- 主 Agent 在唯一日报与任务表中应保留首轮静态范围、I-08/I-15 局部通过证据、桌面面板离屏验证局限、I-16 仍未修复和其它未覆盖项；不能把局部通过、面板提示或规则更新合并表述为全软件底层安全完成。

## 追加现行状态：SEC-13 媒体输入、录制落盘与实际消费者（2026-12-02）

本节覆盖历史对应缺口，详见[SEC-13现行续批](SEC-13_2026-12-01.md#2026-12-02-现行续批媒体输入录制落盘预览及实际消费者)；不改标12-01旧源码证据，SEC-13整组仍未完成。

| 接口链 | 现行底层实现与证据 | 未闭环范围 |
| --- | --- | --- |
| 录制/播放/预览输入 | 内存保留上游签名、PID绑定自有回环relay、逐跳固定公网IP/域名与HLS URI重写、协议/格式/预算/期限；本地输入pin。最终23生命周期+16网络边界+16真实回环/FFmpeg输入绿。 | 上游fake，未知域名/IP/容器与加密HLS拒绝；真实平台/CDN/长录制未验。 |
| TS/FLV/segment与管理器 | 相对FILE_CREATE独占writer、写前32/64GiB与4096段/24h；同句柄一次性TTL300秒续录cap、固定本机PID pipe/EOF/flush；epoch/serial拒迟到开录，timeline/danmaku严格收尾，目录扫描预算。输出31、manager36、真实录制20、nativecleanup3与junction1绿。 | 无全局OS磁盘配额或任意原生阻塞硬抢占，完整应用/打包未验。 |
| 侧车与复制发布 | JSON/JSONL/XML不覆盖、CSV独占历史追加/表头尾校验/公式文本化；身份/EOF/期限配额。只读目录pin兼容同目录/嵌套，FLV暂存持柄复制发布新目标；128GiB/owner24h、复制另30min。29原生/集成+5 fresh-process flush/close故障绿。 | copy非原子可见、失败可留partial，timeline更新非断电完整事务；旧目标不覆盖、不自动删partial。首次close不明保持黏滞。 |
| live_video/ffplay/Qt | 两播放器接受控输入与owner；ffplay仅选中本地FFmpeg同目录校验sibling，managed缺可信材料拒绝。迟到准备不spawn、关闭失败取消退出。91/91包含真FFmpeg7、SDLdummy ffplay3、真实双窗退出1。 | offscreen/dummy不是可见音画或完整桌面/Web验收。 |
| 回放导出、LIVP两消费者、7-Zip | 导出不可变快照/输入pin/独占暂存不覆盖/封面去EXIF，17+实际GUI两次导出往返；LIVP首帧/元数据pin与受限input、输入前max_pixels，23绿/21真实进程；7z版本改i，10绿/23真实Program执行。 | 不外推旧回放导入合并/LIVP发布清理；7z最小本地副本NotSigned，默认内置缺清单与原安装额外DLL仍拒绝，完整DLL/厂商信任未闭环。 |

最终`_smoking/sec13_next_20261201/root/final_source_manifest_20261202.json`绑定16本批Python、18依赖及21份证据，隔离AST/compile34/34、source_drift=[]；分组有交叉不相加。未接真实Cookie/配置/媒体/用户实例，无线上写入；证据长期保留且不入库。指南与唯一12-02日报同步；远端本次未验证，沿用户确认本地最新只本地提交、不推送或发布。

## 追加现行状态：SEC-13 回放归档与 LIVP 生命周期（2026-12-02）

本节取代前节对应的旧回放导入合并 / LIVP发布清理缺口，历史证据不改标；详见[SEC-13后续现行批](SEC-13_2026-12-01.md#2026-12-02-后续现行批回放导入合并与-livp-文件生命周期)。

| 接口链 | 本批底层与实际证据 | 保留边界 |
| --- | --- | --- |
| 新archive_output owner → 合并 / LIVP缓存发布 | 相对FILE_CREATE、独占写前配额、目录pin、不覆盖handle rename、同句柄缓存摘要；临时视频写入SHA封存再只读pin，子收尾失败保留祖先供重试；原生17/17。 | Windows本地固定盘；首次失败sticky，永久路径返回后不持续pin；已发布结果不按路径回滚，外来成员不递归删。 |
| 回放导入 / 清理 / 合并 | 最多8owner、preparing取消与交付共锁、严格bool、未知目录拒绝；合并补最终单JSON16MiB；11/11含真实双线程复制取消。 | 原生阻塞 / 全局磁盘硬额度未解；持续失败可能留产物。 |
| Qt导入与停止 | request generation、单次done、旧 / 无效incoming收尾、pending严格阻止新回放；19/19迟到 / 乱序 / 重复回调、14/14清理、17/17旧导出和实际双导出parse。 | 局部真实Qt离屏，不是完整播放器、用户实例或跨端验收。 |
| LIVP封面 / 视频 | 新owner缓存复核 / 发布 / 视频回退；严格退出后返回、失败关闭图像；18生命周期+7原生故障+23实际工具（21进程）绿。 | 永久缓存播放器消费期路径未持续pin；无真实LIVP、完整媒体筛选或全格式验收。 |

最终`_smoking/sec13_followup_20261202/final_source_manifest.json`核验4本批源+21依赖AST/compile25/25、8最终报告及source_drift=[]；各组不相加覆盖率。新helper读取 / 写入只走受限owner，未仅加UI限制。其余真实平台/CDN/长录制、完整桌面/Web/CLI/计划/打包/构建、其它consumer、任意硬抢占/全局额度、DLL/厂商信任和7z内置信任缺口保留，**SEC-13整组仍未完成**。Web无现有对应L3接口，不新增后端或伪报同步。指南 / 唯一日报同步，真实凭据 / 配置 / 媒体和用户实例未接入；证据长期保留不入库，远端本次未验证，只本地提交不推送发布。

## 追加现行状态：SEC-13 归档输入、LIVP消费与录制修复（2026-12-02）

本节替代历史对应永久LIVP未pin、归档/7-Zip竞争、修复旧路径和主控制入口未验缺口，详见[SEC-13最后现行批](SEC-13_2026-12-01.md#2026-12-02-最后现行批归档输入livp-消费与录制修复)，SEC-13整组仍[ ]。

- archive_input全程native文件/祖先pin、Python stream身份先验、严格收尾/sticky，接read/digest/ZIP。输入9、格式17、实际replay/DOCX/danmaku/LIVP7、收尾6、独立9组、回放11和真实弹幕工具3均绿，分组重叠不相加。
- LIVP新发布/缓存reader owner直交实际播放器，clear source后释放、迟到play拒绝，41/17/23绿；默认Path调用者自行管理，不是完整可见音画验收。
- I-13/I-14 list/test/extract：源/快照pin、逐成员native写前限额/SHA封存、不覆盖复制，32/32；compress仅非分卷ZIP受控stdout，28/28和写数5/5。7z/分卷/空目录拒绝，原真实十项9绿/第05因7z不可用error保留。最终复制可能partial可见，外来成员不递归删，flush失败拒绝；关闭或清理状态不明时持续阻断。
- 桌面repair输入64GiB/输出32GiB/1800秒、FLV严格True、TS受控Job/本地输入/64KiB管道，84/84；最终检查后确定ok，完成通知不撤销结果。Web缺native+Job写前额度能力，实际L3/L2固定拒绝且0产物/0登记/无成功进度，当前不可用。
- 实际build_app→server/service→桥HTTP→Qt→controller与9CLI路由/计划映射42/42；manager/platform/config为fake，不是实际计划、CLI业务/全GUI/真实平台。入口按共享server更新重跑，旧漂移报告不改标。

精确消费者/余项见专项；54源AST/compile/SHA与最终报告/harness冻结，source_drift=[]，非本批在途依赖另列。真实目标/CDN/长录制、完整桌面/浏览器/手机/公网/CLI/计划/打包/构建、原生硬抢占/全局额度、DLL/发布者/内置7z可信清单和其它OS仍缺。6篇指南/唯一日报同步，task ignored不勾整组。未接真实凭据/配置/媒体/用户实例，证据长期保留不入库。前段网络失败后，收尾2026-12-02 15:18:47北京时间直连fetch成功，本地24/远端0；精准本地提交不推送。

## 追加现行状态：SEC-13 Web 原生修复与 ZIP 空目录（2026-12-02）

本节取代此前Web修复保护未齐和空目录一律拒绝的现行状态，历史证据保留，SEC-13整组未完成。详见[专项现行节](SEC-13_2026-12-01.md#2026-12-02-现行补齐web-原生修复与-zip-空目录)。

- 实际链RecordService→Web repair→共享repair→RecordingJobOutputs→真实Job/native writer：共享锁内写前512MiB任务/本次累计、2GiB保留根/条目/30分钟和Job剩余期限；普通路径能力拒绝。strict布尔/sticky close、源后置校验、DTO固定拒绝及finally保护，.99封顶到Job真正done；失败保留partial。
- ZIP恢复无口令非分卷空目录：sealed输入/目录manifest、native顺序writer、BoundedZip完整清单/类型/大小/目录零数据及文件SHA门禁后no-clobber有界复制；原native/AES保持，空目录＋口令、7z/分卷仍拒绝，compress暂无生产页面调用。
- 原Web正向红2/3、补进度/DTO红4/13→终版107/107（含48重复卫生）；桌面80/80/20相关依赖精确绑定；空目录红0/1→45/45；现版解压32/32、原压缩27/27及写数5/5补验。组间重叠不相加；自有worker/媒体/7z均收尾、audit空。30源AST/内存compile及36证据冻结于_smoking/sec13_webrepair_20261202/final_acceptance_manifest.json，SHA-256 f647600915a82638e03397c64565d262116223a0d6378806927e012ee16e5423。
- 非本批WIP依赖单列并保持原样，非clean-checkout全应用验收。无真实凭据/配置/媒体/平台或用户实例，全部证据留_smoking，不清理/重试受拒操作。仍缺高级格式/信任材料、真实平台/完整GUI/Web/CLI/计划/frozen/其它OS；非OS硬配额/硬抢占/原子发布，writer关闭后下载期pathname限制保留。

## SEC-13 续批：空目录 ZIP 的 AES 口令（2026-12-02）

- 本批仅archive_safety.py与sevenzip.py底层、netdisk说明；取代旧“空目录＋口令拒绝”状态，旧历史不改标。compress含空叶目录时支持全成员AES-256/AE-2；复用现有pyzipper0.4.0/pycryptodomex3.24.2，缺依赖/认证失败拒绝，无明文降级。
- 逐接口：zip_directory_input同pin流在reader构造前限中央目录分配，旧BoundedZip加密拒绝不变；writer精确manifest/native受控sink；validator核raw local/central/AES/ZIP64/descriptor、目录零明文但也读EOF验HMAC、文件全SHA和实际预算。size+1与codec EOF拒绝有效HMAC下隐蔽额外明文/尾字节；取消/期限/额度/关闭/发布竞争沿原owner失败拒绝。
- 同一正向RED0/1→GREEN1/1；最终AES/门禁68/68（含6嵌套原门禁断言）、旧目录44/44、解压32/32、原生压缩27/27、写数5/5。重叠不相加。9源AST/内存compile/快照及23份证据摘要冻结_smoking/sec13_zipaes_root_20261202/final_acceptance_manifest.json（43ee6818998a25a117210f72da41d235ed238dba49f5236b68f07bd209cf81e7），当前无非本批依赖WIP/漂移；不外推全应用。
- 中间夹具修正与一次根因未明的正常ZIP64严格收尾拒绝全部留证，后者输出保留且无100%；后续针对与两全68同源通过，不放宽产品。写数脚本仅换行SHA差异由独立补充回执说明，未覆盖原回执。最终全部自有进程事件收尾，无真实数据/凭据/平台/用户实例操作，证据长期留_smoking不清理/入库。
- 7z输出/分卷、原生信任/DLL、硬抢占/OS额度和既有真实环境验收仍open；Web修复writer关闭后的Path登记→下载重open/发送期身份及有界下载租约尚未闭环，本批未改jobs/server/app。ZIP名称可见、输出16GiB/非原子复制/partial；ZIP64小阈值不等于实际大容量验收。SEC-13整组[ ]保留，详见专项新节。
- 本轮直连reset、候选代理不可达、SSH443 publickey失败，远端未验证，沿用户“本地最新”继续；只投影本批6路径正常本地提交，保留他人WIP/暂存，不push/改版/构建/tag/Release，实际哈希交付报告。

## SEC-13 现行补齐：Web修复下载身份与租约（2026-12-02）

本节取代旧“writer关闭后Path登记/下载期pathname”对应现行缺口，历史不改，详见[专项当前下载节](SEC-13_2026-12-01.md#2026-12-02-现行补齐web-修复产物下载身份与有界租约)。

- writer实际成功字节全SHA、native FileId/size快照、flush/snapshot/literal True close才发receipt；失败/取消/终态/超期只strictclose、不新发回执。close中取消拒绝；False/1/异常sticky保留owner、不重试，cleanup原5断言0/5→5/5。
- record_repair私有冻结清单和one-shot ticket；manager4/Job2租约、128登记、等锁前冻结60秒总期限。同native文件/祖先pin核原FileId/长度/全SHA/EOF后同stream发送；prune/evict/close延迟至strictclose才清workspace。普通Job的Path合同不变。
- 原生/真实本机TCP63/63、原三RED逐字3/3；sender fake边界36/36；Web合同107/107、桌面80/80；旧Web106/107仅Path等式过时，预算/拒绝及桌面脚本原样。重叠不累加；66个最终native/TCP worker全回收，精确11个句柄关闭后逐个失效，未知close保留归属。
- 根_smoking/sec13_download_root_20261202/final_acceptance_manifest.json，SHA-256 4a4adcba2a915e4a3a16a5aef5466f19914a2ff4d6accc45a76e7835aed9168d：31源AST/内存compile/副本SHA与23证据冻结，无漂移/非本批WIP依赖。原生总回执6b985edb…、兼容4ab5280c…及全部中间失败详见专项；旧证据保留。
- deadline非OS硬抢占，HTTP末尾失败不能撤回已发字节。7z输出/分卷/独立可信成员/DLL/发布者、硬额度/硬抢占及已列真实平台/CDN/长录制与完整GUI/Web/CLI/计划/frozen/其它OS仍open，SEC-13保持[ ]。无真实Cookie/配置/媒体/用户实例操作，全部证据长期留_smoking。
- 初版5源/2guide已被其它聊天1bdc6930纳入，不重提；本批仅jobs cleanup及三报告共4路径。本聊天远端未验证，沿用户本地最新继续本地提交，保留他人WIP/暂存，无push/构建/改版/tag/Release。

## SEC-13 现行补齐：7-Zip 固定成员与资源生命周期（2026-12-03）

本节取代旧“内置7z独立可信清单缺失”的现行状态；历史证据不改标，SEC-13整组仍[ ]。详见[本批专项](SEC-13_2026-12-01.md#2026-12-03-现行补齐7-zip-固定成员认证与完整资源生命周期)。

- 独立官方26.06 x64 MSI固定API digest/size/URL、全包持柄SHA、只读MSI SQL/System32 CAB内存解码；不执行安装器。固定7z.exe/dll同句柄PE/长度/全SHA/EOF，坏内置不fallback，拒额外DLL/插件/sidecar；PATH/ProgramFiles仍是本地软件信任，非发布者签名/完整DLL闭包。材料27core/4worker按预期收尾。
- 暂停Popen→Job绑定/内存→复验/严格Resume；实际树归零、reader/管道/Job/Popen/Program全收尾才成功。目录仅豁免合法可变metadata，卷/FileId/attrs/type/reparse/path不放宽，文件完整身份保持。首次未知强retain/block，未知Popen创建不伪称已回收。
- 本次新增caller：reader未停不关管道；源manager/stream、sink树及guards整组保留，首错即停。File seal pending与File/Tree单次关闭阻止未知句柄重试。list/test/extract/compress入口早拒两block，原期限覆盖pin/执行/解析/收尾；成功及100回调前后复判，已通知进度无法撤回。
- 最终owner30/30、入口8/8、lifecycle31/31、Resume31/31、identity15/15、advanced31/31与真实pair/cwd通过，层次边界详专项。原兼容Assert AST不变，目录43/44、解压29/32、压缩26/27、AES67/68、写数5/5，passed=False保留；6条只涉及首次未知后的目标不存在/全retained返回False旧合同，独立同触发原生后继6/6，补未封存partial/强归属/未尝试owner不释放/重复零native动作，不冒称原矩阵全绿。
- caller4c4639e3…、runtimefc8b22c0…；总回执66f7bb06…、根_smoking/sec13_7z_material_20261202/final_acceptance_manifest.json SHA-256 7a9989031969863816d2f0b37e5298e58fdfd395ea128d7f110886a93683170c。11源AST/无导入compile/精确副本与60证据冻结，source_drift=[]、非caller依赖与HEAD一致；非全应用验收，套件重叠不累加。
- 两次旧fc8b mixed_empty/zip64原生root清理首错仍未定位，各16次诊断未复现及后续旧绿不构成已修证明；所有旧失败/trace保留。证据留存例外：自建material.pyc删除被自动审批拒绝未执行不重试；先前selfcheck.py误删无精确备份，未伪造恢复，报告/旧runtime备份仍在。
- 初版4路径已被并行c71a1b01纳入，本次仅新增caller/guide与三报告5路径本地提交，不重复收初版。前置12-02 22:03:01直连fetch成功，本地5/远端0；保留并行main/WIP/index，无本聊天push/安装/构建/改版/tag/Release，无真实凭据/配置/媒体/用户实例操作。
- 7z输出/分卷、发布者/完整DLL、原生硬抢占/全局OS额度及既有真实目标/平台/CDN/长录制、完整GUI/Web/手机/公网/CLI/系统计划/frozen/其它OS仍open。非原子/partial、无整个清理硬限6秒及未知创建边界保留。

## SEC-13 现行补齐：严格成功回执与探测门禁（2026-12-03）

详见[本批专项](SEC-13_2026-12-01.md#2026-12-03-现行补齐控制桥严格成功回执与归档探测门禁)。SEC-13仍[ ]，不重标旧Qt/令牌、native或兼容矩阵。

- 控制桥两处start只接受literal True；stop非True先沿原流程保存撤销的开录意图后固定unknown，保存/异常同样失败。False含idle和收尾失败，不由UI flag猜成功、不转述业务字符串、不伪造回滚。既有Web L2/路由/consumer拒绝unknown，未改产品接线。
- File/Tree关闭不明现在同样阻止find/available/version/直接_execute，共用execution/extraction/runtime gate；选择/版本、spawn/resume和最终回调前后复判适用的原预算/取消与状态。锁序execution→runtime、未知owner强保留，不通过重复检测/close洗白。
- 桥56/83→83/83（含8项manager精确AST），实际L2/路由回调16/25→25/25；忠实门禁17/44→44/44，0 harness error。原fake lifecycle31/31、owner30/30、block8/8重跑，自有worker全部reaped无timeout；重叠不累加。native/Qt/transport为fake，HTTP400/浏览器仅静态，不冒称全GUI/真实7z。
- 根 _smoking/sec13_receipt_gates_20261203/source_acceptance.json SHA-256 81bd51621b90615f88f56716615a166c650ff0d9aefdf5103e9e1d1ce24acbee，20源精确副本/Python AST与无导入compile、19证据、source_drift=[]；controller3ddbff7c…、sevenzipf32a2dfc…、runtimefc8b22c0…。并行app.py只读WIP未提交，完整SHA见专项。
- 旧桥test_25要求idle成功，与unknown新合同冲突，旧脚本未改未跑，旧fake的None未伪造True；desktop80属repair原生验收不改标。旧7z passed=False、六条后继、两次未知原生首错及留存例外保留；本批夹具/封存修正与失败证据详专项。
- 前置12-03 11:18:00直连fetch成功，HEAD bb3e16e5、origin/main/基线733dc293，本地8/远端0；保留后续main/WIP/index，仅八路径自有内容本地提交。无push/安装/构建/改版/发布，无真实Cookie/配置/媒体/用户实例操作，证据留_smoking。
- 7z输出/分卷安全owner、发布者/完整DLL、native硬抢占/全局OS额度、未知Popen创建证明及既有真实平台/CDN/长录制、完整GUI/Web/手机/公网/CLI/计划/frozen/其它OS仍缺，非原子/partial与历史失败不变。

## SEC-13 现行补齐：归档单次收尾与返回门禁（2026-12-03）

详见[本批专项](SEC-13_2026-12-01.md#2026-12-03-现行补齐归档-owner-单次收尾与返回门禁)。SEC-13仍[ ]，本批只改 archive_output/sevenzip 与三指南，不改标旧native/兼容/桥证据。

- 四入口及每个返回检查点复核 execution/extraction/archive-output/runtime blocker、原取消/期限，外部 callback 前后再核；archive Event 只读且不反调 runtime。首错强 retain，后续新执行/成功回执被拒。
- Output/Temporary/Published/acquisition 首次 close/dispose 缓存，成功才 True；失败停止兄弟/祖先、整组强保留，重复零 IO，不按整数 handle 去重。局部 archive pin 成功才 pop；共享 cover/file/sidecar 基类未改。关联 parent 失效拒绝 child IO，无关健康 owner 仍正常 close。
- writer 预占防重入；stage finally 不误删 replacement；sealed-reader 与 reuse 的两遍 digest 在外部 callback 后复判 owner/entry/lease/stamp，reader ABA/关闭后不继续 native IO。
- 同脚本 RED/GREEN：门禁7/51→51/51（557断言）、父链2/8→8/8（116断言）；archive 原stage19/47→47/47、生命周期5/32→32/32、亲缘2/7→7/7、reuse1/5→5/5；消费者后继12/12。组间重叠不相加。原46案486断言及stage47断言AST不变，全部纯 fake raw 边界，未验真实 native/7z/Qt/FFmpeg/应用。
- 固定组合两源＋稳定9依赖，component_trust 采用旧稳定副本而非并行在途源，不称 live-main 全量通过。最终 archive1c32e2db…/sevenzip9286adb9…；总回执fadb8de7…、archive manifest2d34d92f…、消费者3e4b5014…；根 _smoking/sec13_runtime_returns_20261203/source_acceptance.json SHA-256 e79dc5bea93ad8bef7d7292571f2e3df3f7dd68344183b6c695ac550cc59d8de，15源AST/无导入compile/精确副本与34证据/3指南冻结，source_drift=[]。独立静态复审未发现本轮阻断，非独立动态测试。
- 无效 lifecycle_red_001 是 raw factory 构造器审计提前拒绝，expanded32重冻有效RED；consumer首轮7/12仅夹具WinError/package缺失，非产品RED，修夹具后最终12/12。全部中间失败与旧 passed=False 保留，历史两项留存例外不隐去。
- 连续批前置12-03 13:08:36直连 fetch 成功，当时HEAD cb6883da、origin/main/基线733dc293，本地16/远端0；保留后续main/WIP/index，仅八路径自有内容本地提交，task不勾选。无push/构建/发布/真实数据/用户实例操作，证据长期留_smoking不清理。
- 7z输出/分卷owner与增长前额度、发布者/完整DLL闭包、硬抢占/OS额度、未知Popen创建证明、ZIP非原子/partial、两次旧native root清理首错及既有真实平台/全GUI/Web/CLI/计划/frozen/其它OS验收仍open，不能据此关闭整组。

## SEC-13 现行补齐：有界随机访问归档 owner（2026-12-03）

详见[本批专项](SEC-13_2026-12-01.md#2026-12-03-现行补齐有界随机访问归档-owner)。仅新增L5 archive_seekable_output.py；前批45fe6d33已提交，两旧产品未改。未接encoder/7z/分卷，SEC-13仍[ ]。

- Budget/owner提供有界open/tell/seek/write/set_size/flush/check/seal/read/blocks/close；exact int/bytes、64KiB块，禁止洞区/扩展。写前增长/累计成本预留，正常只退live/pending；16GiB单文件、64GiB共享EOF、256GiB累计增长/流量、100万操作/1024成员/1800秒均为合作预算，非OS硬额度。
- 原目录/entry/活动token/reader代次复判；同身份writer摘要→strictclose→独立reader同FileId/EOF再次摘要，双摘要完成前拒keep，keep仅留scratch。已知拒绝允许健康一次收尾、不熔断全局；未知native/身份/能力或首close失败强保留＋blocker、后续零IO。
- 真实两RED为摘要未完callback/取消后keep：相同106案104/106→106/106、1089断言；最终128/128、1283断言，0 harness error。writer12/14→14/14、最终14/14；覆盖重叠不相加。首轮三项oracle/触发修正、新增22无旧RED与旧/新fake副本均如实留证。
- 新源c56de680…；独测总回执9322f1a8…、最终report b4225150…、writer manifest4bfa48d1…原等待status不改。根_smoking/sec13_seekable_root_20261203/source_acceptance_v1.json SHA-256 075f01784158d6ab1256911106dcd9fd30dc71388d3db715a7211c86053e3973：13源AST/无导入compile/副本与54证据冻结，source_drift=[]。独立静态复审无新阻断，非独立再执行/native/whole-main验收。
- 另补已提交main71ae325c的11源兼容：原runtime51/51、557断言＋parent8/8、116断言；component_trust74eb955d…，总回执5b5b8baf57b8e43f4f88cc0a9200e9c33444020eedf2e1ce8f0029e5bb588b28。仅59案子矩阵，不改旧稳定组合/历史failed/桥合同。
- 连续批15:40:43北京时间直连fetch成功，HEAD20621bfe、origin/main/基线733dc293，本地56/远端0，exit1非失败。后续main/WIP/index及netdisk指南并行提交保留，仅新owner＋三报告本节4路径本地提交；task仍[ ]。无push/安装/构建/发布、真实数据/用户实例/native/Qt/7z/网络，证据留_smoking不清理，历史留存例外保留。
- 仍缺encoder worker/broker、volume-group owner及精确卷组reader/验证/发布；7z/volume/split继续拒绝。发布者/完整DLL、硬抢占/OS额度/未知Popen创建、ZIP非原子/partial、两次旧native首错与既列真实平台/完整各端/构建/其它OS仍open，不能关闭整组。

## SEC-13 现行补齐：有界编码器帧协议与父端 broker（2026-12-03）

详见[本批专项](SEC-13_2026-12-01.md#2026-12-03-现行补齐有界编码器帧协议与父端-broker)。仅新增archive_encoder_protocol/broker两份L5，未接worker/transport/7z/分卷/发布，SEC-13仍[ ]。

- 48字节固定帧、exact类型/长度/代次/严格seq/stream1；固定数字回执，FAIL无reply。feed64KiB/pending65584，wire256GiB/100万frames/400万feeds/1800秒合作上限；FINISH＋end_input仅协议完成，不是业务成功。
- token先占/重入撤销，独立Event跨线程abort不抢先close，在途IO和合并feed前缀可partial。五data操作最后broker callback后output.check，真实预算/identity成本收费；已知拒绝健康收尾，unknown沿c56/global强保留。
- 三真实RED为FAIL codec ACK、finished提前可见、postcallback公开close后仍ACK。同205为203→205通过；同208为205→206→208通过。最终211/211、3490断言、0harness error/drift=[]，新增三案仅GREEN；writer79/79、688断言重叠不相加。首轮错误oracle与全部旧证据保留。
- 双源fc3c4c1d…/c3cb3a3f…；独测总回执f3cc5ca87b7f2064a1cb4ca9b140dbb9f71e6633d5f9ebdf4275cd5e0faa9d1c，writer manifest401187d0…，静态review756e91a3…（审查者未跑测试）。根source_acceptance_v1.json 15e761796aa60f70bfdc2ed6bc426ffa375cf5912d0c6f347b57e36b30bba8d3冻结9源AST/无导入compile/副本与1684证据，无漂移；package init未执行/无系统audit hook，不外推native/whole-main。
- 16:46:54北京时间直连fetch成功，当时main898978d9、origin/main/基线733dc293、本地63/远端0；后续main/WIP/index保留。仅两新源＋三报告本节5路径本地提交，task仍[ ]。无push/安装/构建/发布/真实数据/用户实例操作，证据_smoking保留；两次报告工具错误在写入前终止。
- 仍缺可信worker/transport/输入/ABI、volume-group/精确卷验证发布、完整DLL/发布者认证、硬抢占/OS额度/未知Popen证明与既列真实平台/完整各端/其它OS验收。旧failed/idle、ZIP非原子partial和旧native首错不改标。

## SEC-13 现行补齐：随机访问 owner 创建前父目录身份绑定（2026-12-03）

详见[本批专项](SEC-13_2026-12-01.md#2026-12-03-现行补齐随机访问-owner-的创建前父目录身份绑定)。仅改archive_seekable_output.py，新增expected_parent_identity可选exact tuple2/uint64+uint128；None旧顺序/费用/身份表示保持，未接卷组/encoder/7z，SEC-13仍[ ]。

- 原post-open checkpoint实际父身份先strict验证actual/cached，再与expected纯比较，0新增native/callback/path reopen；匹配后相对固定父句柄创建。合法mismatch已知拒绝、0 create/健康cleanup；畸形/漂移/native unknown强保留/global。stamp不是pin转移，host须始终持来源live anchor。
- 新v1的sealed-reader close原equality存在bool/int及子类真缺口；同25案18 RED→v2全25/25、464断言，材料逐字节一致。旧c56 keyword TypeError只算能力缺口RED。最终三矩阵146/146、2225断言，0harness error/drift=[]；writer82/82、878断言重叠不相加，FF路径harness失败保留。
- root固定源用原driver验证None：128/128、1283断言与211/211、3490断言，均全绿无漂移。独测receipt616f0410…、静态review e1a71311…（未跑测试）；源1f0b986c…，根acceptance33984c3b…冻结10源/792证据、AST/无导入compile及精确副本。首封存schema假设错误在写入前止，后继按原逐案checks核验，没有改测试/报告。
- 本批18:07:43直连reset、三候选代理端口不可达、已告知后SSH443认证失败，远端本次未验证；77/0仅缓存，依用户“本地是最新”继续本地提交4路径，保留并行main/index/WIP，task仍[ ]。不push/构建/发布/真实数据/用户实例操作，证据_smoking长期保留。
- 后继volume-group/精确卷验证发布、worker/transport/输入/ABI、完整DLL/发布者认证、硬抢占/OS额度/未知Popen与既列真实环境/完整各端/其它OS仍open；7z/volume/split仍拒绝，旧failed/idle/ZIP partial/native首错不改标。

## SEC-13 现行补齐：成员式归档 scratch 卷组（2026-12-03）

详见[本批专项](SEC-13_2026-12-01.md#2026-12-03-现行补齐成员式归档-scratch-卷组)。仅新增L5 archive_volume_output.py；P0/P1-A及sevenzip门禁不改，未接worker/transport/输入/SDK/7z/发布或UI/Web，SEC-13仍[ ]。

- group独占首开末关live anchor、逐child创建前stamp、shared预算及不复用index/cap/entry；所有同代cap仅writing且绑定自己原entry，shadow cursor≠EOF。全child seal后实际重读，非末满/末非空，成员及原始字节连接hash、immutable receipt；reader≤64KiB/每next新token。
- C/O固定分区不借额退款，N仅业务charged attempts；active先占/最后clock后纯复核；abort先撤销，callback close不吞首次正常cleanup。unknown完整强保留，close逆序首错停/anchor最后，重复缓存零IO。cleanup有界quota豁免，不冒称硬抢占/OS全局额度。
- 最终clock公开abort七真RED，同材料0/7、121/128→7/7、128/128；完整独测228/228、3106断言含22自然配额临界案，0harness error/drift/意外audit拒绝。回执59dedf66…，report aa4e0847…；原171案三oracle/28预检一oracle错误分别保留校正，不虚列产品RED。writer40/40、410断言重叠不相加，静态终审04bd4198…未见本批阻断。
- root原P0 exact拒group/cap/receipt及独立owner/组图组合35断言通过（9bb0e5a9…），首sys.path隔离拦截harness error保留。新源257076d7…；acceptance01cbea74…冻结11源/588证据、AST/无导入compile/精确副本。A旧128/211回执只核SHA，本B未重复运行。
- B前置18:51:55直连fetch成功，当时main0abdc2e0、origin/main/基线733dc293，本地83/远端0；与A此前网络失败分开。保留并行main/index/WIP，仅新源＋三报告本节4路径正常本地提交，task仍[ ]。不push/构建/发布/真实数据/用户实例操作，全部_smoking保留。
- 精确卷组逻辑reader/验证发布、输入/worker/transport/ABI、完整DLL/发布者、硬抢占/OS额度/未知Popen及已列真实环境仍open；7z/volume/split继续拒绝，旧failed/idle/ZIP partial/native首错不改标。

## SEC-13 现行补齐：固定借用来源输入 registry（2026-12-03）

详见[本批专项](SEC-13_2026-12-01.md#2026-12-03-现行补齐固定借用来源输入-registry)。仅新增L5 archive_input_registry.py，P0/P1-A/P1-B和sevenzip门禁不改。固定exact来源借用、归档内部名、完整sealed reader扫描、不可变历史manifest、逐目标read/check、每next新token与内存本地close已验；未接wire/worker/transport/SDK/7z/发布或UI/Web，SEC-13仍[ ]。

- exact schema/强引用去重、NFC(casefold)全prefix冲突、10000节点/4MiB序列化名称预算；单16GiB/总64GiB/requested256GiB/N100万上限合取，EOF亦预扣64KiB不退款。constructor零来源调用，不偷seal、不代source生命周期，不冒称同时live或OS硬额度。
- 一处额外每source收费合同差异按独立原材料3/6→6/6闭环，仅删一行，其余字节不变；属过度收费非安全绕过。最终独测279/279、2470断言，含60自然额度临界/4末clock并发撤销，最终0harness error/drift/意外audit拒绝。回执7e307081…；旧None oracle/六read实参错误及root/writer ctypes预载遗漏原run保留。
- writer11/90、root组合55断言均通过，重叠不相加；静态终审220d4b57…无本批阻断。最终源b5313395…，root acceptance4914e7b7…冻结12源/743证据、AST/无导入compile/精确副本。11依赖未变，旧P0/P1动态矩阵不虚称重跑。
- P2前置19:53:37直连fetch成功，当时main b85200a6、origin/main/基线733dc293，本地91/远端0。仅四路径自有内容正常本地提交，保留并行main/index/WIP，task仍[ ]；不push/构建/发布/真实数据/用户实例操作，_smoking留证不清理。
- 输入wire仅设计，可信worker/双向transport/ABI、精确卷逻辑reader/验证发布、完整DLL/发布者/硬抢占/OS额度/未知Popen及既列真实环境仍open，7z/volume/split继续拒绝，旧failed/idle/ZIP partial/native首错不改标。

## SEC-13 现行补齐：有界输入查询协议与父端 broker（2026-12-03）

详见[本批专项](SEC-13_2026-12-01.md#2026-12-03-现行补齐有界输入查询协议与父端-broker)。仅新增两个L5输入codec/broker，12依赖不变；一dispatch一exact request/reply，仅COUNT/ENTRY/READ，无FINISH/业务成功字符串。固定A7IQ/A7IP、原request全关联、exact flat frozen DTO、请求≤64/回复≤65596，先总长后复制。broker只借用exact已open registry，序号/额度/单token/最后clock flags均受控；潜在完整reply在read前预扣，short不退款，本地close零来源生命周期，历史结果按最后getter/read线性化。

最终独测296/296、1686唯一断言（主完整矩阵1683，末clock替换仅加3条同步观测）、零harness/drift/意外audit拒绝；主report9ed2cce6…。原9项helper op参数重名错误在产品调用前发生，后继driver修工具后原矩阵通过，无产品RED或改源码。重叠roundtrip11/末clock15不重复相加。writer7案121断言、root输入→独立P0输出/host seal组合79断言均过；静态cb67081e无本批阻断。14源/776证据封存56c1ae5d4e4edc0b6adf7bed29b187b7fbe87e508b434948b72869393bbeea5b，12依赖未变，旧P0/P1/P2-A未虚称重跑。

21:29:37直连fetch成功，main3bfc6de0、origin/main/基线733dc293，本地103/远端0；仅5路径自有内容正常本地提交，保留并行main/index/WIP，task仍[ ]。隔离虚构raw native/clock，无真实账户/数据/用户实例/业务网络，不push/构建/发布，_smoking长期保留。后继卷组逻辑reader仅设计，worker/transport/ABI/验证发布、DLL/发布者/硬抢占/OS额度和既列真实环境仍open；7z/volume/split继续拒绝，旧failed/idle/ZIP partial/native首错不改标，SEC-13整组未完成。

## SEC-13 现行补齐：精确卷组逻辑读取器（2026-12-03）

详见[本批专项](SEC-13_2026-12-01.md#2026-12-03-现行补齐精确卷组逻辑读取器)。仅新增L5 archive_volume_reader.py，借用exact sealed卷组、真实公开group.read/零长EOF、有界跨卷/正short、同helper锁内iterator推进、末clock撤销、自然N预算及本地close已实施并隔离验收；14依赖不变，不接worker/transport/ABI/7z/验证发布或UI，SEC-13仍[ ]。

独测220/1931＋合成iterator slots32/389构成唯一252案2320断言，零harness/drift/意外audit，逐案线程join均过、最终测试进程0；10/97预检的bisect懒导入audit诊断不重复计数。tester在完整报告落盘后汇总被平台内容检查中断，root逐案只读核验并组装回执62e8f567…；无产品RED/修补。writer9/143与root三卷→独立P0/host seal组合74断言均过、重叠不相加，静态e4e8ef3d…无本批阻断。root首cleanup API误调用原run保留并仅修driver。

最终源5c9a3641…248行，15源/441证据AST/无导入compile/副本封存54c5589948371a8a452c753279fc4bc318341857c30ffc56027524e16b8b111d；旧P0/P1/P2矩阵未重跑。构造M+2、每read4+3K，requested整次预扣不退，receipt仅历史、借用close不碰来源。实施前generator重入冲突经v3私有iterator解决，属设计非产品RED。

本轮初直连超时/代理端口不可达/SSH publickey失败保留，22:41:27直连重试成功main36e228f3、origin/main/基线733dc293、本地111/远端0。仅4路径自有内容正常hooks本地提交，保留并行main/index/WIP和日报他人段，task仍[ ]。不push/构建/发布/真实数据/用户实例操作，全部_smoking留证不清理。可信worker/双向session/SDK ABI/完整验证发布、输入空目录类型与owner快照接线、DLL/发布者/硬抢占/OS额度及既列真实环境仍open；7z/volume/split继续拒绝，旧failed/idle/ZIP partial/native首错不改标。

## SEC-13 现行补齐：真实双 broker 有界会话（2026-12-04）

详见[本批专项](SEC-13_2026-12-01.md#2026-12-04-现行补齐真实双-broker-的有界编码会话组合)。仅新增L5 archive_encoder_runtime.py，实际组合registry/真实输入broker/同步虚构worker/真实P0输出broker；exact session/driver、双magic独立seq、原绝对deadline、requested四预算、nonblocking冲突撤销、FINISH后唯一EOF、owned清理后末clock纯门禁及仅run_id候选已验。borrowed生命周期不代理；TX可能ownerIO后余额失败留下partial。quarantine/dict分配异常/内部坏reply仅静态，15依赖不改，7z/分卷入口仍拒绝，SEC-13仍[ ]。

独立167/167、2274断言，零harness/drift/意外audit，线程全join；165健康案fake handles全清，两合成gate案仅内存保留。原probe懒导入audit/full01两op参数工具错误保留，只修工具不放宽断言，不计重复。v2仅同锁分配异常静态加固，源80f359d0…366行；writer同材料v2复验5/130与root77均绿，重叠不合计。静态d1b8b60b…无本批阻断，16源/574证据封存f8574f7873b3a997979e63c7a8931917641f4e89f28f4fa3d39b05d908c22f8d，旧native/P0/P1/P2不虚称重跑。

12-03 23:34:24直连fetch成功，本地3/远端0；前置随后b74368f1本地4/远端0，12-04完成，仅4路径自有内容正常hooks本地提交，保留并行main/index/WIP，task仍[ ]。无真实凭据/数据/用户实例/业务网络/native业务，_smoking保留不清理，不push/构建/发布。可信helper/真实运输owner、SDK/loader、输入快照/空目录、全量verifier/发布及既列真实环境仍open。

## SEC-17：本地表格与推送历史的受管读取（2026-12-04）

本批完成D3的两个生产读取子项，SEC-17仍OPEN、现有12大包不减。完成日期按北京时间12月4日，证据目录保留创建时的20261203名称。生产principal适配器仍空，reserve_plan仍拒绝；本批不以候选或重复执行次数充当整链完成率。

表格预览、子表清单与Web表格读取接入schema2固定local_table_overview／page／changes。固定tables.db按已知闭合schema只读，不init／mkdir／migrate；SQL存储类型、数量与文本字节在materialize前先验，JSON解码前检查深度、节点与重复键。整表排序继续复用原三个纯函数，同次快照返回sheet／rows／total／image_stats，stamp绑定所选文档的sheets、rows、changes、images及元信息；续页和排序复验原stamp。缺库为空，未知结构、非空sidecar、坏数据、变化、预算和期限失败明确拒绝。上限为所选文档2000表、100000行、20000变更、200000图片登记，另有文本／节点／16MiB编码帧限制。静态文件观察不等于受拒SQLite HANDLE TOCTOU保证。

推送历史新增固定local_push_history：只读全局根内固定JSONL尾部，最多300个物理行、4MiB扫描与64KiB单行，桌面200／Web20。选中窗口内坏UTF8、JSON、重复键、NaN或结构错误拒绝，不再静默跳行。record／history_path／summary原函数字节与GUI类外源码保持；Qt对话框后台读取，路径显示不调用创建型history_path，错误与空历史分开，并拒绝关闭后的迟到回调。

新增四操作的execute在解析配置前要求原native local-worker模式，两个reader也复核；这是拒绝意外父端直接执行的内部门禁，不是Python／OS沙箱。公开facade沿用真实Windows受管任务及60秒单次上限，不回退父端IO。原body／version操作执行门禁没有借此重构。

独立caller测试实际发现排队后可变doc字典污染请求；修为独立doc／sheet快照，过期apply先拒绝。原29项基线5/29→正逆各29/29，独立快照3项1/3→正逆各3/3；Web精确route／service／adapter与JS17项9/17→正逆各17/17。三组是49个不同case，使用真实Qt控件与fake后台、fake DOM及fake cache，没有完整应用／浏览器／HTTP。Root另以实际WebUIServer、专有回环端口和相同精确route/service/adapter验证7项，原3/7→当前7/7，后端数据与配置仍为fake；自有server线程已退出。HTTP首版误把现行403写作401，保留首版失败，V2仅纠正此fixture后用同字节重跑RED／GREEN，没有改生产状态码。

Root独审另发现合法多行changes.summary被过严文本检查拒绝，会阻断整份表格读取。专用摘要检查保留原4096字符与SQL16384byte上限，允许CR／LF／TAB，仍拒其它控制和surrogate；以原tables.row_summary的golden及虚构SQL先复现RED，再验证修复。原writer不变。

表格最终冻结源的原35项harness字节不变，最终正序／逆序各35/35；多行摘要同组先5/9，再正序／逆序各9/9。实际Windows schema2 native最终7/7，覆盖概览、同快照页、多行变更与原库不变、陈旧标识、静态非空journal、原生期限及worker已创建后的取消，7个worker均退出，quarantine为0。首次最终最小副本漏带push_history_reader，保留34/35夹具失败现场；仅在新目录补入该依赖后，以原字节harness验证正逆35/35，没有改断言、旧报告或生产以迁就夹具。该组不是SQLite句柄竞态或完整D3验收。证据为`_smoking/sec17_local_tables_20261203/HANDOFF.md`及`FINAL_VERIFICATION.json`。

推送历史最终unit v2同字节3/36→36/36；只在fake transport补显式local-worker上下文，原36项断言AST保持。parent gate v2同字节4/9→9/9，resolver／file spy实际文件动作0，最终boundary attempts为0。原native harness字节不变，最终实际Windows native16/16，14个worker均退出、自有运行进程0。GUI最终源未变化，沿用原offscreen 7/7与Windows plugin 7/7，不冒称重新运行或完整应用／视觉验收。证据为`_smoking/sec17_push_history_read_20261203/HANDOFF.md`及`FINAL_VERIFICATION.json`；不同执行顺序、旧新版重复结果不相加为新增覆盖。

提交准备时已逐文件回读表格124项与推送335项证据清单，大小与SHA-256均一致，最终生产源配对无漂移；17项规则同样无漂移，未重跑已冻结成功native。表格MANIFEST SHA-256为`a702fd8997ee80891fdeea0c74f4e11ef90a6ab931b241218ae70b8d575f01be`、FINAL_VERIFICATION为`cfa893cc7a379ec2ee6618141fbdee881028f74b533c3cd75beec13e7224cdf5`；推送对应为`9a1d14458d60afc519bebd4a82489fe529ec8e12a744ef3fb97e788c2f746443`及`5c94fd2aa95118ec19c8ed65418ad61518606248132b2ec094da8914eb1cf2c7`。独立回读记录为`_smoking/sec17_prepare_projection_fix_20261204/EVIDENCE_READBACK.json`。

配置读取与其它本地入口仍有独立缺口：父端load_docs／load_cfg的创建型定位、bridge与offline_events的旧读链尚未由本批闭合。用户引用的“工作台部分数据无法显示”已read_thread并核当前源码：838bdaf9将工作台三项指标接到metrics_reader.read_catalog，而生产principal合同为空，正常登录也被拒读，刷新无法恢复。该回归列入后续实际验收，当前表格批不宣称已修复；拟用明确标注来源的旧历史受管只读汇总恢复，保留账户reader的身份校验，不从其异常自动fallback或伪造proof。

沿用本轮2026-12-03 10:36:46北京时间直连fetch成功事实（当时HEAD838bdaf9、origin/main／共同基线733dc293、本地3／远端0），不是新fetch，也不改报远端未验证。按自有路径和共享文件精确增量本地提交，保留其他聊天WIP／index，不push。无真实Cookie、配置、业务库、媒体、腾讯API或用户实例操作，无安装／构建／改版／tag／Release。受拒SQLite句柄专项、历史清理与D4描述符专项不重试、不换工具或委派绕行；本批证据按既有长期保留范围保存。

提交准备期间，并行音乐WIP备份2a84b1dfa8cae50ac9a87727d188d1eec02e587c已包含本任务腾讯浏览器的三处stamp增量；只读核验与冻结hunk相同后留用，不回滚或重复提交。故本次规则17路径、实际变化16路径，主树其余音乐与备份内容保持。

## SEC-17：工作台文档三项主指标回归修复（2026-12-04）

用户截图中的文档浏览量、文档成员数与已查看人数同时为「—」，已确认是838bdaf9于北京时间2026-12-03 10:36:32把工作台接入账户metrics_reader后引入。生产principal可信适配表为空，使正常登录也无法通过身份门禁；当时带虚构身份或读取结果的测试没有覆盖这个实际可用性条件。本批修复本地历史汇总的可用性，不填入虚构proof、不放开账户reader，也不改登录数据。

新增固定local_metrics_summary：selector／options均只接受{}，无路径、账户或SQL输入；沿用schema2真实Windows受管任务，解析配置前复核local worker门禁，无transport不回退父端执行。仅固定全局tcdoc.db按11种已知owner schema读取daily，不读取browsers／snapshots的身份业务行、不init／mkdir／migrate。SQL类型／数量／长度先验、全轮检查与64MiB累计文本、1000000历史行／20000文档／16MiB结果限制均拒绝超额；未知schema、非空sidecar、坏类型或变化明确失败。静态文件前后观察不等于已受拒HANDLE TOCTOU保证。

各文档按ts DESC、id DESC取最新一行，再分别汇总三个指标。NULL代表尚未记录，不补0；只有该指标覆盖全部已知文档时返回合计，否则为None并返回每项已知文档数。缺库／空库是明确0，不初始化来源。dashboard_catalog明确选本地未绑定账户历史，不先调用账户读取再catch回退；doc_count保持已知数，其余统计不被单项拒绝清空。DTO新增doc_metrics来源、覆盖数、最新时间与说明，Qt三卡在成功、未知、失败时均显示对应来源，覆盖不足显示「—」与原因。Web renderHome的同等文案已通过候选验证，主树共享文件正在交窗，本提交先交付桌面与共用后端，不冒称Web接线已落地。

原固定unit27项harness不改，缺reader基线0/27，最终正逆各27/27。原样native15项接线前2/15、实际0worker，接线后15/15，实际21个Windows worker全部退出、running0／quarantine0；包含11种owner模板、缺库零创建、NULL、坏schema／类型、静态journal忙碌、输入注入父端拒绝、父端execute先于配置拒绝、缺transport、整轮deadline及创建worker后的取消。证据_smoking/sec17_legacy_metrics_20261204/HANDOFF.md、MANIFEST.json与FINAL_VERIFICATION.json。

固定caller10项同字节0/10→10/10；Web精确renderHome的Node／fake DOM6项1/6→6/6。真实facade与生产空principal4/4，完整HomePage离屏构造5/5，这两组的执行读取仍为spy，不能据此冒充native整链。另新增实际组合3/3：完整当前catalog._load_snapshot原doc分支→actual legacy facade→actual local_access→Windows native Job→actual SQL→DTO→完整实际HomePage._on_data及三卡；完整库显示15／26／37，NULL库已查看人数为「—」且覆盖1／2，坏schema由native拒绝后四统计None／error、其它指标保留。3个真实worker全部退出，quarantine0，actual principal空与账户／网络trap均保持，16份复制源及虚构配置SHA不变。无关统计和owner配置为fixture，不是完整应用、真实用户库或人工窗口验收。组合报告_smoking/sec17_dashboard_callers_20261204/composed-native-1796356431128981500-fe4c41e0/REPORT.json，SHA-256 be0af9b9d8a7479dbd0085ed4745329a943bb974c1139d87761184c8c07efd73。

工作台卡片点击摘要／完整详情、腾讯文档最近变化与其它D3入口仍分别核对，本批主指标不代表整页或SEC-17已全部完成，现有12大包不减。桌面功能说明同步；Web候选说明与DTO约定随共享接线继续提交。用户运行中的实例未关闭、结束、重启或热替换；源码修复尚不能证明现有窗口已加载新代码。未读取真实配置／业务库／媒体、凭据或平台API。

本轮继续沿用2026-12-03 10:36:46直连fetch成功事实（当时HEAD838bdaf9，origin/main及基线733dc293，本地3／远端0），不是新fetch。表格与推送批已正常本地提交b51d4383b7b6ce559ef6977c125c2b58aa875687；本批按明确路径和共享文件精确hunk本地提交，保留并行日报／index／WIP，不push、安装、构建、改版本、tag或Release。三个受拒专项未重试，_smoking按既有长期留证范围保留。

## SEC-17：工作台文档最近变化恢复明确历史源（2026-12-04）

继三项主指标修复提交e4ab59310ca114b5305d06d4c57bc6cd1ab73e86之后，工作台最近变化的tcdoc分支明确使用local_metrics_recent，不再依赖生产仍为空的账户可信合同。原账户reader和principal均保留；没有从账户读取失败catch后自动回退、认领旧数据或填入虚构proof。新reader只读固定全局tcdoc.db，空selector，options只允许严格整数limit1..1001；请求／结果校验、解析配置前worker门禁、dispatch与后续函数排除均显式接线。无受管transport时拒绝，不在父端直接执行。

复用11种已知daily schema和受管预算，SQL在物化前检查类型／数量／文本，按ts DESC、id DESC逐行验证并哈希所有daily行，仅保留请求窗口。上限1000000行、20000文档、64MiB文本与16MiB结果，整轮最多60秒。NULL保留为未知，signed delta保留负数；窗口外旧行也进入stamp，跨limit稳定，任一历史内容变化均使原详情编号失效。缺库／空库明确空，不创建目录或初始化；未知schema、坏类型、非空sidecar、超限、期限与取消明确拒绝。普通metadata观察不等于受拒的SQLite HANDLE TOCTOU保证。

dashboard_records只替换tcdoc分支，继续WINDOW+1与原HMAC详情重载、分页／排序／1000条窗口。列表来源、标题与详情明确“本地未绑定账户历史”，未知摘要用“—”，真实0保留；详情保留None及来源说明，配置名称优先、否则文档key。表格变更与tracker／music分支没有修改；这些来源和其父端配置／文件读取仍有各自未闭合项。

固定32项先0/32、旧初版正逆各32/32；后续将NULL显示纠正为“—”，旧harness及旧报告原样保留，不能称当前caller与旧32项全字节一致。新增显示契约同字节1/3→3/3；原native接线前2/15且0worker。显式版本native v2仅纠正该显示断言后15/15，实际13个Windows worker全退出、running0／quarantine0，包含实际caller→facade→受管native→SQLite、窗口排序、NULL、旧schema、坏数据／sidecar拒绝、父端注入零worker、deadline与启动后取消。后续列表source_label的局部显示增量单独验收并绑定最终源码，不把旧native报告冒称绑定该最终caller。证据与版本差异详见_smoking/sec17_dashboard_recent_20261204/HANDOFF.md、EVIDENCE_MANIFEST.json及独立review。

本批只覆盖最近变化的文档指标历史来源，未连接真实配置／业务库／Cookie／媒体／平台或用户实例；并非完整应用／真实账户／人工视觉验收。卡片摘要和完整详情仍在独立实现，SEC-17仍OPEN、既有12大包不减；生产principal适配表为空，reserve_plan仍拒绝，三个受拒专项不重试。Web主指标说明随共享app.js接线继续处理，不把候选说成已落主树。桌面／Web工作台最近变化说明同步，报告按原始bytes精确追加，保留并行WIP和index，只本地提交不push。

沿用本轮北京时间2026-12-03 10:36:46直连fetch成功事实（当时HEAD838bdaf9、origin/main及共同基线733dc293、本地3／远端0），不是新fetch。源码和虚构测试证据按既有长期留存范围保留，不启动受拒历史清理；无安装／构建／改版／tag／Release，无用户实例关闭或重启。

## SEC-17：Web工作台主指标显示与HTTP受管组合验证（2026-12-04）

W18完成提交38a639ab并明确交还共享writer后，从最新app.js按已冻结三处renderHome替换精确接入，保留其navigate/pagehide播放释放与全部其它代码。CAS前原SHA为0f2cc03c3b7cc2f4b2f43a85adc480a4c5d520062e7a06213b94350cfa9af473，接入后为2c30f52c5140e1fdbd102e9cbdbb1de2fcbb50c7455fb66a6e5adf6aaf3b21f7；renderHome与已验候选逐字一致。三张文档主指标显示本地未绑定账户历史、已记录此项的文档覆盖数；NULL显示「—」并说明合计暂不可用，error保留来源失败提示，其余卡片原错误显示不变。node --check通过。未重跑已绿固定6项Node，只验证最终片段相同。

新增隔离HTTP组合5/5：实际回环临时端口WebUIServer、生产app登记表达式AST、实际DashboardService／webui_dashboard／dashboard_stats.load_dashboard_data／catalog.load_snapshot完整doc分支／legacy facade／local_access／Windows原生Job／SQLite／_public／JSON。未授权403在owner之前拒绝，正常多文档最新值15／26／37，NULL readers保留unknown与覆盖1／2，坏schema经native拒绝、其它指标保留，缺库返回0而不创建。4个实际Windows worker均已退出、running0／quarantine0，自有HTTP线程退出；生产principal合同保持空，21份复制源及虚构配置SHA不变。

同次HTTP实际JSON再交精确renderHome，固定Node／假DOM四项旧源码0/4、接入源码4/4，harness字节一致。原report的native_workers字段因共享Popen观察器还包含随后2个Node进程；原报告不改，PROCESS_KIND_READBACK.json按先5个HTTP用例共4个worker、后两次Node的执行顺序明确分类，6进程全退出，未重跑已绿native。此组补足HTTP到显示的组合证据；无关统计与配置owner为fixture，非完整build_app、真实用户库、人工浏览器视觉或用户现有窗口验收。证据_smoking/sec17_dashboard_root_20261204/web-native-1796363712629613800-4ab2d78a/REPORT.json，报告SHA为a878fc41109e74714323358c1f3e108feea1660ca8521b79d5249d2c0e376c6f。桌面详情抽屉另行实现；SEC-17仍OPEN、12大包不减。

同步Web工作台及API字段说明。源文件与报告只按自有增量本地提交，保留并行WIP/index，不push。沿用本轮北京时间2026-12-03 10:36:46直连fetch成功事实（当时HEAD838bdaf9、origin/main及基线733dc293、本地3／远端0），不是新fetch。无真实配置／业务库／Cookie／媒体／平台API／用户实例操作，无安装、构建、改版、tag或Release，三个历史受拒专项未重试。

## SEC-17：桌面文档卡片摘要与完整历史受管读取（2026-12-04）

继主指标e4ab5931、最近变化19d7265e与Web显示b0427543之后，原桌面卡片摘要／完整详情由同步父端SQL改为明确legacy-unbound的两个固定本地操作：local_metrics_docs空selector/options，local_metrics_history空selector且options只含严格doc_key。请求／结果、worker上下文先于配置门禁、dispatch与后续function排除均显式接入。_resolve返回的严格有界settings仅留worker内，只有清单／历史的精确DTO跨IPC；无父端直接fallback、账户证明或生产principal改动。

有效配置清单优先，缺配置用原默认清单，显式空配置或规范化后为空才列daily keys；配置优先不打开坏daily。docs_source=config的present只表示选择清单有效，不宣称有历史指标。daily复用11种闭合schema，revisions支持owner原新旧主键及有无capture共4模板，不导入在线revision owner、不读作者业务值。所选文档总数与ts DESC／id DESC最近五条、NULL及有符号delta保留，修订按既有SQLite localtime每日计数。两库前后普通metadata配对不是跨库事务或受拒HANDLE保证。

配置最多20000文档、daily／revision各100万行、修订20000天，共享整轮60秒、64MiB文本／步骤与16MiB结果限制，不承诺同时达到各理论上限。固定路径immutable ro；缺库／空库明确状态、零创建，坏schema／类型／日期、非空sidecar、超限、来源变化与取消失败拒绝。dashboard_stats仅两个wrapper改调固定facade并透传check，原账户及其余统计读取不变。

HomePage两阶段run_bg(owner=self)，每阶段Event+seq，done核mode/key/doc-key/hidden/unloaded/disposed；切doc立即清表和摘要，关抽屉／离页／回收取消并拒迟到，重试和回页保存最后选中key。保留七列、近5、总数、每日修订、三条摘要及完整详情，来源与固定安全错误可见。独审发现现行交互规范要求的忙碌进度条尚未加入，已排为紧接的局部修正，本提交仅保存已验稳定功能，不把此界面遗漏或完整视觉门禁写成完成。

固定reader unit同字节0/32→最终正逆32/32，补充9/9（实际20000文档通过／20001拒绝，其它超额用小cap验证边界）；原native接线前3/16、0worker，候选16/16，18 Windows worker全部退出、running0／quarantine0。候选唯一local_access复制源随后精确CAS落主树，三源与通过测试的副本逐字相同，未重复native。证据_smoking/sec17_dashboard_drawer_20261204/HANDOFF.md、EVIDENCE_MANIFEST.json与PRODUCTION_SAME_BYTES_RECEIPT.json。

页面固定同字节1/27→27/27，选择保持边缘1/3→3/3，offscreen／Windows Qt各验证。实际完整HomePage＋common.run_bg＋完整dashboard_stats＋native Job＋SQLite→表格／三摘要／详情组合同字节2/7（0worker）→7/7，16worker全退出、0quarantine、页面任务租约全释；native启动在后台、表格更新在GUI，首次组合heartbeat85。生产19份源与组合候选逐字一致，保留原candidate=true报告与等价receipt，不冒称新跑生产整应用。无关catalog／theme配置、站点等owner为fixture。Home257项、reader20项证据Root实际回读无漂移；不是真实用户库／账户／完整应用验收。

隔离Windows截图light→dark→light及offscreen布局检查通过，1100宽body=viewport1088、横滚0；Root人工查看浅深两图后仅复制最终两张到Progress/ui/2026-12-04/sec17-dashboard-history-{light,dark}.png。测试卡片主值为fixture占位，截图只证详情来源／三摘要／五行布局。未实测系统跟随、定时主题、重启恢复或所有应用外壳路径，不宣称完整视觉门禁。SEC-17仍OPEN、12大包不减；下一D3本地显示配置尾链仍独立待处理。

本批同步桌面功能说明，并将上一批误写成“桌面最近变化”的一句纠正为实际WebUI最近变化。正常hooks按自有源码／截图与报告section本地提交，保留peer WIP/index，不push。沿用本轮北京时间2026-12-03 10:36:46直连fetch成功事实（当时HEAD838bdaf9、origin/main及基线733dc293、本地3／远端0），不是新fetch。无真实Cookie、配置、业务库、媒体、平台API或用户实例操作，无安装／构建／改版／tag／Release，三个历史受拒专项未重试，证据按既有长期留存范围保留。

## SEC-17：文档卡片与详情的实际忙碌态（2026-12-04）

接续506b41b5的稳定详情读取，HomePage仅新增四个文档卡片摘要和详情的无百分比进度条及集中状态更新（35行新增／4行删除）。清单转历史保持连续忙碌；空清单、失败、调度失败、关闭、隐藏和回收均结束显示。原seq／取消／doc-key门禁先于回调更新，旧任务不能隐藏新任务的进度；只展示当前卡片的进度，不改变reader、native或账户合同。

固定详情harness为0/20→20/20；保留20项后扩展15项实际可见断言，扩展RED20/35→offscreen35/35、Windows35/35，harness原字节不变。使用完整复制HomePage、真实Qt控件与虚构owner／受控调度；isVisible和visibleRegion均核实，四卡摘要在详情关闭时实际可见，详情展开有真实进度，docs→history无HideToParent闪烁。测试自建页面已回收，两个GREEN进程均退出0。

本批Home冻结ba2be36c；证据_smoking/sec17_home_busy_20261204/HANDOFF.md、FINAL_VERIFICATION.json（bd0f65ab）及80项MANIFEST.json（3db226b8）经Root与独审实际回算无漂移。此前505763的native7/7与16worker回收证据仍只绑定原冻结源，本批没有重跑或冒称绑定新Home。Root已人工查看Windows深色摘要与浅色详情图，最终两张另存Progress/ui/2026-12-04/sec17-document-busy-{preview-dark,detail-light}.png，未覆盖旧图。

截图只证明进度局部可读；独立fake窗口未带宿主shell，底部数据明细有旧布局重叠，不宣称完整应用视觉门禁。light→dark→light为内存palette切换，系统跟随、定时主题与重启恢复未验。桌面专属卡片详情保留，WebUI沿用既有请求状态；同步功能说明。SEC-17整体仍OPEN，12大包不因本局部改为完成。

本批仅自有源码、两最终图和精确说明／报告section本地提交，正常hooks、保留peer WIP/index，不push。沿用本轮北京时间2026-12-03 10:36:46直连fetch成功事实（当时HEAD838bdaf9、origin/main及共同基线733dc293、本地3／远端0），不是重新fetch。没有真实Cookie／配置／业务库／媒体／平台API／用户实例操作，无安装、构建、改版、tag或Release，三个历史受拒专项均未重试。

## SEC-17：显示配置受管快照与四调用端（2026-12-04）

新增read_display_config(*,check=None,timeout=60.0)，固定local_display_config、空selector/options、schema2／local-read-v1／legacy-unbound。worker gate先于配置定位，新设置分支仅只读固定config.json，不解析export、不打开业务库、不建目录、不初始化或写回。result精确source_state/config_stamp/docs/page_size/auto/selected_tabs六键；父端重验协议和内容标识，失败不直接读文件降级。_resolve、config_json、_local_path、call、require_local_worker五个旧函数逐字保持，账户主体、采集与写路径均未改。

缺配置才明确missing并按默认文档投影，present显式[]或全部规范化无效保持空；selected_tabs区分None全部／[]明确空，保留顺序和重复。page_size保留原int(value or 200)后20..200限幅，auto保留原bool语义。明确兼容收紧：原文档字段存在且非str/None、重复或非法key、非字符串tabs、过长／控制字符／surrogate与超额均拒绝，不再字符串强转或静默筛掉。config_stamp只散列五项显示投影，不是账户证明、表格expected_stamp或跨操作快照。

资源边界：32MiB配置、16MiB结果、64MiB共同文本／50万节点／48深度，20000文档、每文档2000tabs；解析、投影和回执检查operation。首次stat缺失才missing，观察存在后消失／普通metadata变化拒changed，权限与坏JSON不退默认。单操作默认60秒，多个调用各自60秒不代表caller整轮同一期限；普通metadata观察不代表HANDLE竞态保证。

四个caller只接已有L3 facade：Web TCDocService.overview以一次DTO共用docs/auto；webui_tcdoc_tables._document保持空key先拒、配置失败不伪装未知文档；Qt _refresh_sheet_tabs及_load_sheet_page在既有异步work内读取实际size，再算offset并由同次回执发布_sheet_page_size。已有doc/sheet冻结、迟到门禁、分页错误释放和table expected_stamp保留。Qt _reload_docs、_refresh_auto_state、_show_sync_tabs三个其它同步helper仍明确未闭合，本提交不称整页D3完成。

固定后端unit RED0/34→正34/34、逆34/34；固定native RED5/16但0worker（5项为拒绝边界）→16/16，22实际Windows worker均退出、running0/quarantine0，部分exit1为预期拒绝。补充snapshot14/14，含普通metadata、预算与五旧函数保持；实际20000/20001docs、2000/2001tabs边界，其他大预算的小cap测试分别披露。后端20项manifest aa2d8b4b及四GREEN报告13源引用经Root／独审回算同字节，17规则无漂移。

四caller固定AST+实际Qt控件／真实Python后台线程harness同字节RED1/26→GREEN26/26；表格／账户／显示DTO owner均fixture。另实际BasePage QWidget精确methods＋完整common.run_bg＋actual display facade/local_access/job_runtime Windows Job组合，原harness RED0/12→GREEN11/12，余1项是错误要求切doc仍保留旧列排序；保留原失败，仅纠正为切doc清空排序后定向RED0/1→GREEN1/1，没有重跑已绿11项。最终为12个distinct合同，不伪造单次12/12；两GREEN尝试19workers均退出，接受用例归属17，quarantine0/TASKS0，初始GUI heartbeat56。不是完整TcDocPage构造，table_cache／列／shell为fixture。103项manifest 4c3caae4与8份源Root回算无漂移。

Root还以实际WebUIServer回环端口、精确生产route/service/adapter、actual config/native worker组合：首轮4/6（5workers全退出），两失败为harness误期待HTTP泄露具体错误；保留原report，按现有通用400合同仅定向相关两路径4/4（4workers全退出），包括直接owner保留具体错误、HTTP无路径泄露和无表格owner继续。不是同次6/6，也不是完整build_app；账户metrics和table数据明确fixture，生产principal仍空。HTTP两个report的生产源与副本同字节。证据_smoking/sec17_display_root_20261204、sec17_d3_qt_native_20261204/HANDOFF.md及sec17_drawer_review_20261204/DISPLAY_IMPLEMENTATION_REVIEW.md。

本批显示配置变更不修复随后实际只读诊断确认的SHM残留误拒问题，该故障另以固定fixture复现／修正；不据测试通过宣称用户窗口已恢复。同步桌面／Web功能说明与API说明，保持L2薄接既有L3，未扩张云端写入。SEC-17整体OPEN、12大包不减，三个同步helper、可信账户合同和整轮deadline等仍独立待处理。

正常hooks按五源及精确说明／报告section本地提交，保留peer WIP/index、不push。沿用本轮北京时间2026-12-03 10:36:46直连fetch成功事实（当时HEAD838bdaf9、origin/main与共同基线733dc293、本地3／远端0），不是新fetch。上述测试全为程序副本与虚构配置，未接真实数据；用户之后单独批准的真实只读诊断证据另记，不与隔离验收混用。未操作Cookie／凭据、用户实例、平台API、安装／构建／版本／tag／Release；三个历史受拒专项未重试。

## SEC-17：空 WAL 与残留 SHM 的本地历史读取兼容（2026-12-04）

用户再次截图报告无法查看并询问是否读取本地数据。答案为本地只读：前批已将工作台历史与账户指标隔离，本次失败仍发生在业务表读取之前，与登录或联网无关。用户明确批准仅当前导出定位配置及两库的结构、版本、字段类型统计、文件/附属文件状态和必要SHA-256只读诊断；未批准运行真实reader、读取身份/业务值或操作真实应用。

获准诊断见_smoking/sec17_display_root_20261204/READONLY_DIAGNOSIS_1796371870307926100.json。所选tcdoc.db匹配受支持metrics模板，user_version=2；WAL为0字节，SHM为32768字节。_files原先将任意非空sidecar都拒为busy，故summary/recent/history三链共同被拒。revisions.db的后续focused结构核验匹配legacy_history模板[0]，见REVISION_SCHEMA_DIAGNOSIS_1796372488684094200.json；前报告对它的两个metrics模板false字段不能用来声称revision不兼容。两库和配置的前后metadata/SHA-256均相同，未复制库、读取浏览人身份或Cookie、联网、修改真实文件或操作/重启用户实例。

本批legacy_metrics.py仅改一个条件：只有非空-wal/-journal拒busy；-shm的大小不再单独拒绝。主库及全部sidecar仍逐个进行普通单链接/非reparse本地路径检查并保存metadata，读后全部比对；history的双源一致性、mode=ro&immutable=1、严格schema/字段/预算与原生整轮限时均保留。不打开SHM内容，不删除、清空、checkpoint、迁移或改写真实数据库。这与既有legacy-unbound generation reader的日志文件策略一致，不声称HANDLE隔离。

同字节固定三成功断言actual Windows Job RED0/3（均busy）→候选GREEN3/3。首候选完整组27/28：其余已绿覆盖缺sidecar零创建3项、非空WAL/journal拒绝6项、普通SHM mtime变化拒绝3项、主库/全部sidecar硬链接拒绝12项。最后1项失败为测试观察器把schema owner合法:memory:模板连接也当作文件连接；保留原报告，仅明确豁免:memory:后定向该观察与docs配置对照2/2，原源docs对照1/1。候选29个distinct合同=原27项+focused2项，不伪造同次29/29。

四跑总29个native worker均退出，各running/quarantine=0，其中候选接受用例25个native；另4项direct composed reader hook不作native声称，预期拒绝的exit_code有0/1。配置定位owner是虚构fixture，reader/local_access/runtime与SQL为精确复制源，非完整应用或真实用户库验收。Python open观察未见SHM打开且所有文件SQLite连接为immutable主库URI，不冒称观察了SQLite内部native open。

证据_smoking/sec17_empty_wal_shm_20261204/HANDOFF.md、FINAL_VERIFICATION.json及144项MANIFEST.json（420aea22）：136非SHM实际回算SHA，8SHM只回算metadata、不读内容。Root与独审冻结源/四份报告回读一致，17规则无漂移；独审收据_smoking/sec17_home_failure_audit_20261204/SHM_FINAL_READBACK.json（bfb26ffd）。Root只在核验base af7d017d后替换精确一行，生产SHA ae1bfaa5与候选相同，收据shm-apply-1796374328128163800/RECEIPT.json；没有重复已绿native。

本批修复源码并同步工作台说明，未刷新或重启用户窗口，因此不据隔离通过宣称实际窗口已恢复。未知字段的NULL仍显示为未知；非空日志、文件变化或其它安全失败仍拒绝。table_cache等其它reader及已知索引缺失兼容不是本一行改动范围，SEC-17整体仍OPEN、现有12大包不减，生产principal可信表仍空、reserve_plan仍拒绝。

本批按自有一源及三报告/说明精确section正常hooks本地提交，保留peer WIP/index，不push。前两批实际提交9337c4cdb56a9147be8ed4fab5c842333e0d20e5和b5a53bd7c969ebedbed60f5fbef3b4221d76922a。沿用本轮北京时间2026-12-03 10:36:46直连fetch成功事实（当时HEAD838bdaf9、origin/main及共同基线733dc293、本地3/远端0），不是新fetch。真实数据只在上述明确批准范围诊断，隔离验证与其分开；无Cookie/凭据操作、平台API、安装/构建/改版/tag/Release。三个历史受拒专项均未重试、换工具或委派绕行。

## SEC-17：桌面显示设置缓存、离页取消与重试（2026-12-04）

接续b5a53bd7，TcDocPage的_reload_docs/_refresh_auto_state/_show_sync_tabs改为受管显示DTO的异步加载与内存投影，三处旧同步显示配置读取消除。初始化后台读取成功后才运行页面continuation；未知状态禁用自动维护/范围编辑，显式空清单保留。自动维护和范围保存仍调用原owner，参数和bridge.refresh语法树/次数不变，成功后仅异步重读缓存；保存owner内部同步IO仍未受管，不宣称整页D3闭合。

每页保留一个实际运行请求与一个最新pending；取消旧任务后等原Python线程真实退出再启动pending。common回调可能早于线程退出，只有已进入done且需轮询时才获取额外lease，退出后释放；common跳过disposed初始回调不遗留自定义lease。隐藏/关闭失效缓存、预载与范围请求，迟到结果不得发布、继续刷新或弹窗。范围模态接受前复核revision、doc_key、缓存对象与页面生命周期；调度启动异常也释放request/恢复按钮。失败使用原错误面板和重试按钮，固定文案不承诺不存在的日志详情。

固定32项harness原字节不变：基线RED1/32→最终offscreen32/32与Windows32/32；新增调度失败回归针对c39旧候选RED0/1，最终两平台各1/1。精确common.run_bg/任务登记实现加真实Qt队列Signal/Python线程/模态控件补充，两平台各9/9，含callback先派发而线程未退出、disposed跳过、实际thread.start失败、重试按钮及modal保存。最终6报告各为32+9+1分组，不合并作整应用覆盖，没有本候选逆序声称。自有线程全部退出，TASKS/lease归零。

Root另补Windows首跑actual native组合3/3：虚构配置→actual display_config/local_access/job_runtime→缓存控件与summary/content/active各一次；坏配置native拒绝→原重试按钮恢复；Job已resume且请求delivery前明确barrier离页取消→无迟到发布。4个实际Windows Job worker和16个自有线程均退出、TASKS/quarantine=0，拒绝/取消worker exit1如实保留。精确页面constructor/显示方法与common实现，BasePage和其它业务owners为合成fixture，config_manager为固定虚构路径；非完整TcDocPage/应用、真实用户配置或主题验收。取消barrier不证明JSON解析中取消。

候选d9087ace相对3fea5d1c仅18方法变化，87现有方法原文及其余module AST保持，原两个save调用与bridge refresh AST精确保留；_load_local/_start_local/分页和其它业务方法未改。缓存证据_smoking/sec17_qt_display_cache_20261204/HANDOFF.md、50项EVIDENCE_MANIFEST（9184f987）；独审READBACK在sec17_qt_display_cache_review_20261204（43ebef68），无阻塞，23规则无漂移。native组合证据sec17_qt_display_native_20261204/HANDOFF.md、28项manifest（697b9462）、report（793711ff）。Root逐项实际SHA回算后CAS到相同候选，无重复已绿套件；收据qt-display-apply-1796375379299636400/RECEIPT.json。

组合绑定当时当前runtime db298640，含共享工作区已有IPC完整write loop；本批不代提交该runtime WIP，也不冒称旧runtime证据与其同字节。两平台过程图仅隔离控件加载/重试可见，不是完整主题、系统跟随/定时/重启验收，留在_smoking而未作最终图发布。同步功能指南，将本任务前批三显示helper待处理表述改为已接管，同时保留保存owner/其它入口限制。生产可信账户合同仍空、reserve_plan拒绝，SEC-17整体OPEN、现有12大包不减。

正常hooks按本页与三报告/指南精确自有增量本地提交，保留peer工作文件和index、不push。沿用本轮北京时间2026-12-03 10:36:46直连fetch成功事实（当时HEAD838bdaf9、origin/main及共同基线733dc293、本地3/远端0），不是新fetch。全验证为_smoking副本/虚构配置，无真实Cookie/凭据、业务库、网络或用户实例；不安装/构建/改版/tag/Release，三个历史受拒专项未进入。

## SEC-17：线下活动单快照受管读取、取消与迟到结果保护（2026-12-04）

本批完成D3的线下活动本地清单子项；SEC-17整体仍OPEN、既有12大包不减。新增offline_events_reader及local_offline_events固定schema2操作，仅空selector和规范年份列表；固定文档/活动表，一次受管Windows Job内完成配置、schema、immutable只读事务、原始JSON全量有界检查、原解析与排序。无父端init_db/sheets_of/分页重开期限，也无缺少native时的降级执行。全局根保持固定文档不依赖tcdocs清单的旧语义；NULL/空tab_id按原规则回退。缺表、空表和安全拒绝明确区分。

单次本地任务最多60秒；facade从年份冻结前计时，正数剩余量交native，返回与每个dataclass重建合作检查，用户check异常对象保持。父端有限DTO校验/序列化不是可抢占任意阻塞的OS保证。years仅None或至多64项exact内建有限容器/exact str，年为原date[:4]，允许4码点/16UTF-8字节，取样至多65次next，观察到容器变化拒绝，不声称原子快照。最多2000表、10万目标原始行、2万活动、4096曲目输入段、单JSON2MiB/原始行合计48MiB/累计token40万、结果envelope16MiB并叠加共享预算。先检查所有目标raw行再跳缺字段或筛年份，不能借投影/过滤隐藏坏JSON。原宽松日期、Unicode数字、普通LIVE字符串、歌曲优先级/去重、重复活动及倒序保持，网络搜索/归档/导出/写回不改。

桌面活动清单复用既有进度条和停止/刷新；离页、离开子页签或关闭取消读取，迟到结果不发布，一个真实运行加一个最新等待，旧线程实际退出后再起下一项。queued completion早于线程退出时按需借TASKS lease，disposed跳过原回调不新增自定义lease；失败和调度失败释放控件，可刷新重试。AssetPage仅5个既有方法改变并新增7个局部生命周期方法，163个其它既有方法和其余module AST不变。Web search加载前/中/后及平台搜索前检查取消，原L2转JobCancelled，公开过滤继续完整复用；overview和HTTP注册AST保持，仅接更新后的L3。

证据保留原失败，不合并虚增通过率：reader v1原固定RED0/3→GREEN21/21（22 native全退）；最终v2定向首7/8，唯一测试观察器引用不存在的_MESSAGES字典，产品已正确timeout；只修观察器再单项1/1，8 distinct来自7+1而非单跑8/8。调用端初bootstrap文本复制CRLF重复转译在用例前失败，仅改二进制精确复制后，同一harness旧RED1/11→最终offscreen13/13、Windows15/15。Windows额外2项为actual native→Qt控件、native解析阻塞依赖中取消→L2 JobCancelled；真实Qt/common线程、合成页外壳，非完整AssetPage/应用或主题验收。HTTP actual loopback/exact app GET route/L2/L3/Job/SQLite/public JSON首次3/4（3 native全退）；未授权断言误写401，当前server合同403，只定向该项1/1，产品不改、不重跑3项已绿native。自有worker/线程/HTTP服务均退出，TASKS/quarantine为0。

最终5源码SHA及全部证据见_smoking/sec17_offline_events_20261204/FINAL_HANDOFF.md；403项manifest8168f36b由Root逐项回算后CAS，收据offline-apply-1796377899226588900-b255337f/RECEIPT.json。runtime绑定共享db298640工作字节，不代提交该peer WIP。HTTP完整app快照59fb6931后出现并行file_time两处req.json适配，当前dc555481；harness只执行的活动GET注册AST完全一致，APP_ROUTE_DRIFT_REVIEW另证，未冒称完整app同字节。

另补工作台SHM对当前db298640 runtime的原三成功用例：首3/3、3 native全退出、quarantine0；51项manifest90921c26已由Root回算（49内容哈希、2SHM仅metadata），SHM_CURRENT_READBACK_1796376473013692700.json留存。它不修改已提交ae1bfaa5一行修复，也不据此宣称用户窗口已恢复。

同步桌面/Web资产说明，并按SEC11明确交回的指南writer补已提交70f67463日志限制：最终单条含时间戳/换行16KiB、单文件2MiB，满/忙/保护失败省略新条，不轮换/删除旧日志，非全日志/跨进程目录quota；日志源码不在本批。table_cache非空SHM仍busy，其它bridge targets/remote、保存owner和D3入口尚待处理；principal可信表仍空、reserve_plan仍拒绝，三个历史受拒专项均未重试。没有真实Cookie/配置/业务库/媒体/API或用户实例测试，不关闭/重启/热替换。正常hooks、私index、精确五源码+指南及三报告自有section本地提交，保留全部peer WIP/index，不push/安装/构建/改版/tag/Release。沿用本轮北京时间2026-12-03 10:36:46直连fetch成功事实（当时HEAD838bdaf9、origin/main/共同基线733dc293，本地3/远端0），不是新fetch。

## SEC-17：中间层目标清单受管读取与调用端取消（2026-12-04）

2026-12-04，北京时间。本批只完成目标元数据与四项显示偏好的有界本地读取。SEC-17整体仍OPEN、既有12大包不减；生产可信主体契约仍空、reserve_plan仍拒绝。未接真实配置、业务库、Cookie、平台或用户实例，未关闭、刷新、重启或热替换用户程序。

新增固定schema2操作local_bridge_targets，selector/options均为空；worker读取一次配置和固定tables.db的只读事务，完成原文档正常化、勾选范围、字段映射和六类profile识别。保留配置重复文档/顺序、子表rowid顺序、wildcard再specific的首匹配和同名列抑制；events/merch/lives的空required真值与songs/posts的非空要求、posts至少一链接保持。隐藏/跳过/未选子表的raw列JSON也先检查。父端不使用旧创建型配置/表格helper，缺native拒绝。

最多20000配置文档、全局2000实际子表、20000返回目标、单列JSON2MiB、原始JSON48MiB、累计JSONtoken40万、共享50万节点/64MiB文字/操作预算、结果16MiB。各层预算叠加可更早拒绝。cache_stamp绑定本次配置投影与全部所选文档的子表元数据，包括隐藏表；它不绑定remote行、不接受expected_stamp，也不证明后续比对与清单同事务。table_cache非空SHM仍busy，本批不扩张工作台SHM兼容。

## 已核证据

- reader同harness原RED0/3→候选GREEN24/24，23个native全退出；补充5/5，4native全退出，quarantine0。原RED三项均先触发同一旧get_config_dir陷阱，只证明父端旧配置IO不符合本批合同。独审另用原tables.sheets_of精确AST+fake cursor证旧坏JSON变空columns且fragment仍入清单；不是旧native坏JSON复现。独审700正常profile组合零差异。
- Web同harness原RED0/4→候选6/6，包含actual native进入阻塞依赖后取消。实际HTTP首3/4，唯一失败为观察器期待底层中文；server既有合同ValueError固定400“请求参数无效”，状态/无targets原已通过。仅改观察器、单案1/1，不重跑原三成功案。合计5native、两HTTP线程退出，quarantine0。HTTP使用真实回环server/精确GET注册AST/L2/目标L3/native/虚构SQLite和最终公开JSON；sync_refresh状态owner明确fixture，非完整build_app/浏览器或整轮deadline。
- Qt首轮真实common/Qt线程+fake reader的原源码3/14、首候选ef333的offscreen与Windows各14/14仅绑定早期快照；模拟preferences误用短key，不能作为实际DTO验收。改成生产四个完整配置key后，ef333为0/2→cceb为2/2。晚owner初始2/2观察器被短key异常掩盖，不计回归证据；加强检查_targets/preferences后为ef333 1/2→cceb 2/2。cceb的实际Windows Job/native→Qt2/2：虚构config/tables、真实common线程，正常选择及SQL依赖barrier后hideEvent取消，约0.079秒收尾；两个worker退出0/1，TASKS/quarantine0，合成输入哈希不变。
- Root补查发现cceb在读取失败时保留旧目标/旧行，恢复原err无条件清_targets、阻断信号清combo、_clear_result，并清新增内存preferences。最终Qt0cdc9047相对cceb仅err body变化，经独审完整module AST逆变换绑定。最终同harness原红0/2→最终绿2/2，posts/lives旧行清空、staged先撤销/代数增加/dialog拒绝、实际动作guard不进入最终上传/复制/下载/比对边界，重试重新读targets。第一次最终绿0/2因图片helper边界截在空guard前误报，保留原报告；修正观察器执行真实helper后再用同harness复现红/绿，未放松断言。
- 最终只重验受影响err分支；旧14组与cceb成功/late-owner/native六项保留各自SHA，不声称最终0cdc同字节native全套通过。最终相对生产仅6既有方法变化、2新增，87既有方法及_apply_targets保持。旧loading独立入口、外部已校对payload、已捕获target的独立窗口、hide/watchdog/cancel保留显示等不构成全局撤销保证。

报告保留所有初始失败、夹具修正与snapshot区别，不将重叠组相加作覆盖率。父端有限DTO工作与合作检查不是任意OS调用的可抢占保证。SQL阻塞为明确依赖fixture，不是实际SQLite引擎停顿；普通mtime变化不是HANDLE竞态。

## 独立尾链

桌面_apply_targets后的设置保存、live_accounts与比对，以及构造/合作方状态；Web概览末尾sync_refresh状态；cover_backfill失败吞空；default_pending_count；remote整表/索引和各profile本地来源，均仍有独立IO/生命周期边界。本批不宣称整页或D3整轮完成。三个历史受拒专项未重试、换工具或委派。

本批runtime绑定db298640，不代提交共享运行时。tables.py ae355696→a07d1183仅未调用collect_docs局部import变化，其余module AST同；完整动态证据继续绑定旧snapshot。app完整字节漂移时只对实际GET注册AST作同一性核验，不冒称完整app已验。

## 当前依赖与接入准备

Root最终静态预检ROOT_PREFLIGHT_final_01.json核5候选、18依赖与生产CAS前置。server.py d7e8f496→5201f21c只含未执行的_send_attachment和_MAX_ATTACHMENT_BYTES/_ATTACHMENT_SEND_SECONDS两常量；移除这三处后完整module AST同，腾讯GET注册与JSON链未变。HTTP动态证据继续绑定旧server snapshot，不重贴为新整文件动态验收。common/base及其它实际依赖逐SHA同。

Qt交付manifest 7c58ea77、handoff33512f87，最终failure报告8a316f62、独审8daa3390；逐artifact/report哈希由finish_evidence.py实际读回。523项自有证据已冻结为EVIDENCE_FINAL.json（caaf90b0）；Root逐项回算、最终独立读回READBACK.json（31f24b4e）无阻断后，CAS接入五源码并读回候选SHA相同。收据production-apply-1796385667467180300-e5eba85b/RECEIPT.json；两guide只追加自有段，完整保留SEC12容量更正与peer内容，收据guide-apply-1796385703835781100/RECEIPT.json。没有重跑已绿套件或修改原失败报告。

远端本次未重新验证：沿用本长任务2026-12-03 10:36:46北京时间成功直连fetch的历史事实，当时HEAD838bdaf9、origin/main与共同基线733dc293、本地3/远端0。用户确认本地最新并授权继续本地修改与提交；这不是新fetch或云端最新声明。不push/安装/构建/改版/tag/Release。


本批仅五源码、两guide自有新增段与三报告自有section正常hooks本地提交。实际提交哈希在回复中报告，不为补自身哈希重复提交。保留peer工作区/index/已暂存报告；本批不代提交runtime、tables或server。

### SEC-15 2026-12-04 未闭环去重结论（历史，现行状态见下节）

本次只读复核把 Certificate、LivestreamSummary、AES、构建安装、页面覆盖、改名残项、字体视觉和安全证据边界合并为一份状态：Certificate 两轮 45/46 失败且 loader 根因未证实；总结页仅 warm 通过、cold 仍阻塞；AES 缺依赖仅源码合同通过、冻结包动态未验；STANDARD/Setup 只读闭包通过但未执行安装；候选不是当前 main 全量；普通 main/全页/八核心/账户平台媒体未运行；改名目录拒绝、Web/symlink/预算边界仍在；完整字体和中文布局未验；Python audit/隐私扫描不等于 OS/native/PE/PYZ/模型内层全覆盖。

用户已冻结后续软件处理逻辑，本批没有可安全的产品修复；上述项目仅能通过后续受授权的重建、安装、真实/原生链验证或具体逻辑修改才能关闭，当前均保持 OPEN。此段为证据去重和状态校正，不新增通过项。

### SEC-15 2026-12-05 现行去重与补验结论

以[专项顶部现行矩阵](SEC-15_2026-12-03.md)为本组唯一现行状态。已补齐新固定 a6a92461 包 AES 正常/缺依赖两个新进程、隐私扫描及安装器静态闭包，补录 Web 文件/目录改名与可控时钟拒绝。原构建退出码/日志仍未知，Setup 未执行；Certificate v4 45/46 失败不变，完整路径已有记录，v5 未运行且判定改变不能替代原门禁。Edge 视觉启动失败，无页面或截图。总结 cold/新包总结及历史接口整链、裁切完整流程、main/45页导航/八核心、安装生命周期、真实平台/native、symlink/真实期限/字体/FULL 及 scanner/audit 范围残项已集中列齐；不宣称全软件漏洞穷尽或安全完成。

本轮仅证据补验及三文档状态修正，无软件处理逻辑修改。旧 12-04 段与表中历史行保留；受逻辑冻结和缺少隔离安装环境限制的项目仍 OPEN。原失败、回执和辅助脚本留在 ignored _smoking，不入库、不清他人文件、不 push。
