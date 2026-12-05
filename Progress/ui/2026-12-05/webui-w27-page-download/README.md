# W27：实体批次当前页音频下载

2026-12-05，北京时间。QQ / 网易云实体批次当前页增加「下载本页歌曲」和完整歌名 / 歌手确认清单，一次复用原下载入口；仅 title → name 薄映射。范围为当前已读取的一页，每页默认50首、原接口上限100首，不自动翻页或循环整个批次。原平台身份、音质、换源、封面、任务进度、取消和失败回执保持。

截图来自实际主树40个静态源的独立副本，真实 Edge、独立测试 profile、虚构 API / job / 下载 spy。1280 / 390宽度及浅 / 深色各包含完整确认清单和底部操作区，共8图。root人工核看宽屏浅色与窄屏深色确认图，导出与原截图逐 SHA-256 相同。它们证明隔离页面行为，不证明真实平台或实际音频已下载。

实际主树页面验收18/18；原关键词搜索勾选下载及单曲唯一结果下载另计2/2，原版同两例也通过。独立静态 / fake-DOM 34/34、原执行体及范围11/11、精确副本 L2 / DTO / SongInfo 和虚构 consumer 契约9/9，组间不相加成覆盖率。全部浏览器轮次无页面异常、未知请求、未处理异常或残留自建 Edge。生产与实际40静态副本绑定无漂移。

未运行真实平台、真实下载、完整 Python 应用及 HTTP 鉴权后端、Qt / frozen / 手机 / 公网；未接触真实 Cookie、配置、数据库、媒体或用户运行实例。

本地验收原始证据位于 ignored _smoking/webui_next_l2_20261205/：

| 证据 | SHA-256 |
| --- | --- |
| w27_qa/run_actual_main_eaec6f06/report.json，18/18 | 85b62bae1913f83d5e5e9386d4b845ed8fa187009962e1249da0fd4ff42d3a4d |
| w27_qa/run_legacy_actual_71ca856e/report.json，2/2 | 611e6a623e2262fbdb15aadbd1b2d25ce876aac5cb1d656171b77fd73bee2cee |
| w27_review/report.json，34/34 | a7f960677847753b74a8a1aa70998297d207cfd980d0b536b93bcf1a21ae2b54 |
| w27_qa/final_binding.json | bdb9553075744d1be6d488bb765bbe40e015156ed5f11d4a7519105ebdcebf29 |

完整残项见 [12组剩余矩阵](../../../webui/2026-12-05_remaining-contracts.md)。W27仍属部分完成：完整歌曲匹配结果直接批量入口、跨页整批推进和明确unsupported的平台契约尚缺。
