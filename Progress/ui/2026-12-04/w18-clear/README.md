# W18：永久清空分类内容与首删前完整 MD5 记账

2026-12-04（北京时间）。本批只接清空分类目录的全部内容，保留所选目录本身；桌面、网页分类和其它文件操作保持原有入口。实现与测试沿用 task.md 中已明确授权的 W18 / 必要 L3–L5 范围，不接入真实目录、配置、Cookie 或用户实例。

## 行为与实现

- 网页先显示全量、不可截断的成员清单，包括隐藏文件、非媒体、空文件及子目录；勾选理解不可恢复后才可激活明确执行按钮。默认取消，回车与 Esc 取消；空格沿用已聚焦控件的原生行为。普通动作不能携带不可逆确认字段。
- L2 service 只透传不可逆确认，由 L3 已保存计划决定是否允许。L3 核对配置版本、目标和全部文件身份、内容、命名空间，Windows 原生 L5 持柄固定整树；源/config/cache 重叠、重解析点、硬链接、ADS、受保护内部成员、未知类型或预算超限整计划拒绝。
- 全部支持媒体 MD5 一批写入同源分类库，并验证整个严格 cache session 的 SQLite 整理、连接及原生句柄收尾后才允许首次删除。默认 cache session 行为不变，仅新清空路径启用 verified_close。LIVP 按原包，GIF 不在当前支持格式内；无媒体不打开或创建分类库。
- 已提交记录不自动回滚。记账/收尾不确定时删除零项，但不声称记录未落盘。每项必须核实 disposition、一次关闭及父命名空间消失；未知停止，不按路径重删。同名新对象及外来新增成员保留。
- 单计划最多一次副作用，不重放、续删或撤销；回执可重新读取。逐项已删除事实、MD5 状态、目标根保留状态分别显示。部分/未知不自动前进，不跨重启恢复计划。

## 验收证据

| 层次 | 实际结果 | 证据与边界 |
| --- | --- | --- |
| L5 Windows 原生 | 39/39 | `_smoking/w18_clear_native_20261204/REPORT.json`；普通虚构文件、junction/硬链接/ADS、原生关闭/删除故障、边界与取消；audit 为空，无源漂移。不是完整应用或真实媒体验收。 |
| cache / L3 独立合同 | cache 26/26、L3 55/55、窄 AST 12/12、最终 UI AST 14/14 | `_smoking/w18_clear_review_20261204/CONTRACT.md`；原红与修正后绿均保留。原 Cache.mark 合同15项另验已提交后 SELECT/BEGIN 失败仍可持久，非原生/真实 SQLite 故障验收。 |
| 原生 HTTP 实际主目录 | 18/18 | `_smoking/w18_clear_domain_20261204/run_4e1c9ea536/report.json` 与 manifest；actual_main_source=true、overlay_applied=[]。WebUIServer → app.py 精确 AST 路由 → JobManager → 实际 service/L3 → Windows tree/cache owner，虚构数据；audit/残留线程为空，作业结束、服务停止、源码不变。每次实际 disposition 前读真实隔离 SQLite 核对全 MD5 已提交。 |
| 浏览器 / 实际主目录静态 | 54/54 | _smoking/w18_clear_ui_20261204/run_3f86bbcf1c/report.json；全静态执行副本与主目录一致、运行前后无漂移，错误/未知请求/未处理异常为空。 实际 Microsoft Edge，全部请求拦截；含原样 Python HTTP 虚构 plan/receipt 回放。浏览器不执行原生删除，没有 Python audit hook；不得写成全浏览器→实际后端 E2E。 |
| 真实 HTTP 取消关键点 | 2/2 | _smoking/w18_clear_native_20261204/run_fdc9089b49/report.json；实际 cancel_requested 贯穿原 owner，记账前 cancelled/not_started、整会话成功后 partial/recorded，均零删除，释放后文件与根身份保持。 两阶段实际 `/api/jobs/{id}/cancel`；与18项中的 Tree.cancel hook 分开，不混称。 |
| 已交付播放 / 保留回归 | 20/20 | _smoking/w18_clear_review_20261204/play_keep_actual_main_regression_receipt.json，audit/线程为空，作业及服务正常收尾。 保留原20项全部断言，仅复制封装改为当前主目录无 overlay。 |

原 HTTP18 candidate run_c185fed371 全绿；其前两轮并发 harness 将 200/429 各固定成唯一合法结果，分别出现1个预期错误，完整保留。最终断言允许既有 admission 429 且不新建 job，或路由等待后新建任务但 L3 拒绝已消耗计划，并核实只有一次删除；没有放宽删除事实。

原 UI 合同三项错配（24hex entry_id、not_started 的预检 unique_hashes、uncertain 媒体标记 null）已修正后真实 Edge 重验。原生持柄期间从测试线程重读文件触发 PermissionError 的测试观察错误、DTO 回放刷新目标错误及早期测试封装错误均保留；不当作生产绿验或清除原失败。

## 范围与限制

代码为 `media_tree_delete.py`、`image_sorter_plans.py`、`safe_cache.py`、Web service `image_sorter.py` 和 `image_sorter_workflow.js`；两媒体筛选说明同步。未改 app/server/config_manager/convert_cache_store/Qt，不更改真实凭据或运行实例。

当前 Windows 本地 NTFS 固定盘；最多1,000成员、20层、单文件8GiB、每读取阶段32GiB / 120秒合作式预算、4096句柄、2MiB内部manifest、完整名称64KiB、公开DTO512KiB / 18000节点。读取阶段的预算分别计算，不能相加误写成全操作硬截止；原生磁盘调用不能即时强杀。失败可能保留记录、句柄或文件；不会自动回滚、重试未知关闭或清理外来内容。

本批不是完整 build_app、Qt、frozen、真实平台/媒体或公网验收。最终源码和依赖 SHA 见各 manifest；合法 peer WIP 不归本组修改，旧快照验收不冒充后续字节。

## 未完成项

总体仍16组完成、12组未完（4组后端缺口、8组部分完成），W18 不整组勾选。W18 仍有6组活动能力差距：元信息复制/TXT/JSON、单图缩放平移、分类目录排序和持久顺序、源目录树、自动播放与独立 sidecar 实况、占位符英中文搜索/复制。目录归档、保根清空均不等于桌面永久删除整个分类目录；后者仍缺独立合同。详 `_smoking/w18_clear_native_20261204/W18_REMAINING.md` 的现行源码链接与读取字节绑定。

本地提交按明确路径进行，保留全部 peer WIP/index/日报，未 push。

## 最终源码与证据 SHA-256

| 文件 | SHA-256 |
| --- | --- |
| src/toolbox/image_sorter_plans.py | 27555c2680b3fece61e84f83d89b58172fb9e1fcd1e67aef23b5685e9bfe0765 |
| src/toolbox/webui/services/image_sorter.py | 4e1c27dc3722070d0e9c804bd96d0517842466542d7fe0a5c0949fa06fbf36cd |
| src/image_sorter/core/safe_cache.py | a8fe99bdd7ff699fe06d9a6f493fa7eb5ac96563763c454bc90da5c628f35c10 |
| src/skills/software-feature-guide/references/media-sorter.md | 5c553b9b4108ae8ee1e188c7138d27e4d3d6771600adc84244b38bf2e08ce367 |
| src/skills/software-feature-guide/references/webui/media-sorter.md | 67c7e67c567b5fbcaabf6d4f147d22d193546b2acd5dab3891433fc46e4539e8 |
| src/toolbox/media_tree_delete.py | 9dff7e8e1c99abd322c14b195c58fc9a7b1b443d906405dd1c3c7f9a435c9f31 |
| src/toolbox/webui/static/image_sorter_workflow.js | 157f81da52e5a40fe1c048617b02279c978acf9fbeb27488e602e50dad9fdf8e |
| _smoking/w18_clear_native_20261204/REPORT.json | d9f8b4c831dcb1e4ae53bdd16725c6749afccbf0e53bf4974d08cfe00431390f |
| _smoking/w18_clear_domain_20261204/run_4e1c9ea536/report.json | f5bec8ea8377f512876f4454f8ccc389c77a72701e25f5ca2b1e3c6ec6102bbf |
| _smoking/w18_clear_native_20261204/run_fdc9089b49/report.json | d46fac379c69605d05e4fe32fe5d9dbb3430455d22d349e1f7b32acbc8ab967f |
| _smoking/w18_clear_ui_20261204/run_3f86bbcf1c/report.json | 1979b51b67a12be1d82d70bc40c56d5867067b364145589c7fe1c6beb7a2fdaf |
| _smoking/w18_clear_review_20261204/play_keep_actual_main_regression_receipt.json | 49e10666ed9d2784406130f674b106e8beb5b4c48441e85e414667ba051acd99 |

## 布局核对

最终图为实际 Edge 的虚构 DTO 场景，包含1440和390两种宽度、浅深两主题；完整清单和不可逆确认可读，无横向溢出。Root已亲看四张同内容布局，最终run图与已查看run逐字节比较见本批acceptance。

![clear_1440_light.png](clear_1440_light.png)

![clear_1440_dark.png](clear_1440_dark.png)

![clear_390_light.png](clear_390_light.png)

![clear_390_dark.png](clear_390_dark.png)

