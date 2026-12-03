# SEC-14 全应用 Pillow / Qt 图片调用矩阵（只读复查）

这是本轮修改前的冻结静态矩阵，原始证据根为 `_smoking/sec14_full_image_matrix_20261202/`。191项全部登记、0未分类/重复只绑定下列86e54147快照；其后资产/视频操作/命名投稿/继续操作及对应Web校验的安全修补另见[当前SEC-14报告](2026-11-30_sec14-review.md)，不能将历史 `changed_sources=[]` 套到当前工作区。下文“本轮只读、未修改、不入库”描述当时盘点动作，本文是后续整理的Markdown交付。

日期：2026-12-02（北京时间）。静态源码快照 HEAD：86e54147834d7f3a93d6c9036cb8709b67d882d0。冻结 main cb921162 已合入本任务分支；本报告按实际工作区内容及逐文件 SHA-256 绑定。

## 范围与结论

本轮完整枚举 src 下 654 个 Python 源文件中的已知 Pillow.open（含 PILImage 别名）、QImage/QPixmap/QImageReader、QIcon 与含 img 的 HTML 字面量。根目录及 src 外 Python 另作精确 API 文本搜索，未命中新增直接入口。仅用标准库 AST/文本/哈希读取源码，未 import 应用、未启动 GUI、未读真实配置/媒体/账户、未请求平台、未启停用户实例。

枚举得到 42 个 Pillow.open 语法点、120 个 Qt QImage/QPixmap/QImageReader 候选、18 个 QIcon 候选、11 个 HTML img 候选；语法点不等于功能入口数。本报告逐条覆盖，不将空对象/画布/裸像素/复制视作外部压缩图解码。

发现的全应用缺口包括：评论导出整响应直接Pillow；音乐内嵌图/网络封面直接Qt/Pillow；普通媒体筛选图及历史缩略缓存；封面制作Qt文件路径；继续操作本地图标；抖音直播封面及表情/礼物缓存的Qt显式和富文本隐式解码。资产页视频详情仍存在直接 subprocess.run 捕获无输出上限分支，与已限额的列表缩略图分支不同。现有局部字节/像素/白名单门禁不能据此声明全应用图片链安全完成。

腾讯文档 image_probe 的五个语法点位于自有 decoder worker，默认全帧预算及进程截止在源码中有据；桌面 tcdoc_image_resources 消费受限RGBA DTO。该架构覆盖其已接入链，不能扩张到其他表中的同步解码点。

所有“未见”仅表示本次静态未发现对应执行边界，不是已证实可利用漏洞。实际版本/CVE、原生补丁、冷缓存耗时、挂起回收、全部平台动态调用链仍由 SEC-14 主报告和专项验证提供证据。本子任务没有修复生产代码，也不宣称这些动态项目通过。

## 阅读规则

- MiB=1024²字节；MP为代码使用的十进制像素数，标注Mi像素时依源码二进制常量。
- “实际格式白名单在open后”仍会执行Pillow格式探测/部分头解析；它限制后续功能，不等于所有不受支持插件从未触及。只有formats参数或隔离策略才能具体说明较早的限制。
- verify不等于逐帧像素load；n_frames限制不等于逐帧验证；thumbnail/scaled只改变结果尺寸，不能自行证明压缩源解码前资源安全。
- timeout/协作取消/HTTP循环时间检查不等于原生codec可强制中断的硬墙钟。
- 核心列用于变更影响提示；未见直接调用不构成变更授权。共享模块与八模块实际链应按保护skill重新核对。

## Pillow：42 个语法点

| ID | 源码位置 / 函数 | 来源与触发 | 执行边界门禁 | 核心影响 | 未覆盖 / 未验证 |
| --- | --- | --- | --- | --- | --- |
| P01 | src/archive_safety.py:290 decode_image | LIVP成员、heic ffmpeg输出、回放包封面；导入/提取/回放触发 | 调用方max_bytes/max_pixels；默认边16384；JPEG/PNG/WebP/BMP/HEIF/HEIC/GIF/TIFF；警告转错；n_frames≤128；verify后重开load首帧并清元数据 | 共享：媒体信息提取和回放；media_info_extractor模块被视频操作共享 | 只解码首帧；128帧数上限不证明后续帧均有效；无原生硬截止；可选HEIF注册影响检测插件集 |
| P02 | src/gui_qt/pages/asset.py:86 _load_asset_image | 本地资产图、网络封面；详情/缩略图/复制触发 | 本地/传入bytes≤20MiB；网络上游≤8MiB；JPEG/PNG/WebP/GIF/BMP；40MP；警告转错；load→EXIF校正→RGB | 未见八模块直接链 | 本地stat→open非持续持柄身份固定；同步全尺寸首帧；未验证全部帧、原生硬截止；格式白名单在open后 |
| P03 | src/gui_qt/pages/image_sorter_widgets.py:1665 MediaViewer.display_image | 用户图片路径；媒体筛选预览先Qt失败后Pillow | 本点仅异常兜底，未见独立字节/像素/实际格式拒绝 | 媒体筛选；同套媒体处理含视频操作共享模块，变更前须核实际调用链 | Qt先解码不能靠Pillow兜底补前置限额；字节/像素/路径竞争/原生截止未闭合 |
| P04 | src/gui_qt/pages/music_tag.py:1050 MusicTagPage._show_cover | tags_io读出的音乐内嵌图片bytes；选曲展示 | Qt先loadFromData；Pillow随后只读size显示尺寸 | 未见八模块直接链 | 本入口无单图/总内嵌图字节、像素或实际格式门禁；缩放发生在解码之后 |
| P05 | src/image_sorter/core/media_info_extractor.py:240 MediaInfoExtractor.get_grouping_datetime | 普通图片文件EXIF；扫描/分组日期识别 | 仅格式分支/异常处理，直接Image.open后读取EXIF | 共享模块：视频操作→MediaCompressThread→MediaInfoExtractor | 此普通图片分支未见明确字节/像素/实际格式门禁；LIVP独立门禁不覆盖；未证硬截止 |
| P06 | src/image_sorter/core/media_info_extractor.py:354 MediaInfoExtractor.extract_image_info | 普通图片路径；扫描、压缩前后信息读取 | 直接Image.open读取尺寸/EXIF；LIVP走独立有界分支 | 间接：视频操作复用MediaCompressThread及本类；当前open为图片分支 | 字节/像素/实际格式拒绝、路径持续固定未见；模块共享不能按文件名自行放行 |
| P07 | src/image_sorter/core/thumbnail_generator.py:71 ThumbnailGenerator._generate_image_thumbnail | 本地普通图片；列表缩略图后台任务 | Image.open后thumbnail；大图semaphore串行；LIVP另走有界提取 | 媒体筛选；与受保护视频操作共享媒体处理体系，未证此函数被核心直接调用 | 信号量仅并发门禁；未见明确输入字节/像素/格式拒绝；thumbnail前已接触codec |
| P08 | src/music/tag_search.py:636 _webp_to_jpeg | 下载封面且HTTP声明WebP；音乐搜索/封面搜索触发 | 上游仅HTTP200及最小500B；httpx timeout15；自动重定向；本点直接open→RGB→JPEG | 未见八模块直接链 | 无最大响应字节/像素/帧数/实际格式门禁；MIME不等于格式；环境代理/重定向目标/原生硬截止未闭合 |
| P09 | src/platforms/fan_groups.py:938 normalize_avatar | 粉丝群头像HTTP结果或WebUI头像读取；列表抓取/头像响应 | ≤2MiB；JPEG/PNG/WebP/GIF；边≤4096；4MP；单帧；load后JPEG重编码≤2MiB | 未见八模块直接链 | 同步原生截止未证；HTTP边界见fan_groups_http；历史avatar_path的Qt读取不必经过本函数 |
| P10 | src/platforms/taobao_media.py:97 validate_picture | 淘宝下载/历史商品图文件；桌面与WebUI商品下载/导出前校验 | regular/plain chain检查；调用参数max_bytes/max_pixels（典型20MiB/40MP）；JPEG/PNG/GIF/WebP；警告转错；verify | 未见八模块直接链 | 路径在Image.open重开，未持续固定身份；verify不证明完整像素解码/全部帧；硬截止未证 |
| P11 | src/platforms/wechat_article.py:630 _image_data | 公众号图床返回bytes；文章图片下载/导出 | _read_url每跳精确host/至多4次请求；请求timeout5/20s；流式20MiB；JPEG/PNG/GIF/WebP；20MP；WebP load+JPEG，其余verify | 未见八模块直接链 | 本函数自身未复核输入长度；无全部帧解码与原生硬截止；总批次时限未证；verify路径可保留原压缩输入 |
| P12 | src/shopping.py:1593 export_item_xlsx._img_sheet | local_paths商品图；桌面XLSX导出 | 本点PILImage.open只读尺寸，后续openpyxl.Image(p)再次读取；部分上游下载已validate_picture | 未见八模块直接链 | 导出函数本身无单图/总图预算、路径持续固定；第三方隐式Pillow读取仍须单独验证，不因上游一次验证豁免 |
| P13 | src/toolbox/asset_preview.py:66 _decode_preview_image | 受控本地图片stream或FFmpeg生成JPEG；资产拼贴导出 | 本地32MiB/20MP；formats提前限定JPEG/PNG/BMP/GIF/WebP；警告转错；lstat拒网络设备/重解析/多硬链接；fd身份前后复核 | 未见八模块直接链 | 文件读取期间持续原生固定与竞争最坏时限未证；直接在持柄流同步decode；全帧/codec适用性未证 |
| P14 | src/toolbox/bili_upload.py:785 BiliUploader._upload_cover.normalized | 人工封面或FFmpeg生成封面；B站命名投稿上传封面 | 人工输入recording_directory有界持柄读取20MiB；生成源2MiB；边8192/20MP；load后≤1920×1080/JPEG输出≤2MiB | 直接：命名投稿 | 无实际格式白名单/独立原生硬截止证明；读取与副作用路径须保留核心授权；本次不执行上传 |
| P15 | src/toolbox/certificate_engine.py:1646 _image_dimensions | 证书选图；排版/水印/导出前探测 | _read_image_input≤32MiB，路径链拒链接/重解析，regular单硬链接，fd前后身份；JPEG/PNG/GIF/WebP/BMP；40MP；警告转错 | 未见八模块直接链 | 只读取头/尺寸；解码在后续_load_image；无原生硬截止；格式白名单在open后 |
| P16 | src/toolbox/certificate_engine.py:1662 _load_image | 证书选图；图片页/水印导出 | 复用32MiB/40MP受控bytes及_image_dimensions；load后EXIF/RGB处理；图片页最多6张 | 未见八模块直接链 | 当前为首帧同步解码；页数上限不等于输入全批次预算；无原生硬截止证明 |
| P17 | src/toolbox/comments_common.py:29 _http_img | 评论头像/正文图片URL；B站/抖音/微博评论长图导出 | requests.get(timeout20)后整r.content，仅长度>500才Image.open+EXIF+RGB | 未见八模块直接链 | 明显缺口：最大响应字节、像素、格式、帧数、总批次时限均未见；自动跳转及目标边界需核；main合入后实际实现如此 |
| P18 | src/toolbox/cover_engine.py:129 render_cover_image | 模板bg本地文件；桌面自动封面/WebUI封面生成 | validate_template、bg.is_file；open后40MP；EXIF校正→RGBA | 封面工具；如复用到命名投稿须单独核实际链 | 未见字节预算/实际格式白名单/路径持续固定；无同步原生截止；Qt封面预览有独立裸路径 |
| P19 | src/toolbox/image_embedding.py:219 preprocess_image | 以图搜图选图及资产索引图片路径；CLIP预处理 | 直接Image.open→EXIF→RGB后按模型尺寸resize | 未见八模块直接链 | 模型目标尺寸不限制缩放前输入；本点未见字节/像素/格式/原生时限门禁；Qt对话框缩略图门禁不覆盖L3预处理 |
| P20 | src/toolbox/image_fetch.py:46 _validate_image_bytes | 网络图片下载bytes；通用预览/资产/商品/封面 | fetch_image默认8MiB（参数允许≤64MiB）；公共URL检查，拒跳转/trust_envFalse，流式与循环时间检查；5格式/40MP/警告转错/load | 共享通用预览；未见核心直接链 | 此私有函数无独立长度检查；DNS/连接与原生decode的端到端硬截止未证；只decode首帧 |
| P21 | src/toolbox/image_fetch.py:158 fetch_thumbnail | 同一fetch_image结果；B站表情等列表缩略图 | 上游固定8MiB/40MP/5格式先load；尺寸参数16–1024；二次open→首帧缩图→PNG | 共享通用预览；未见核心直接链 | 两次同步decode；输出小PNG不关闭上游codec/端到端硬时限问题；队列/全批次预算未证 |
| P22 | src/toolbox/recording_cover.py:269 _normalise_image | 直播录制封面HTTP结果；submit_cover后台任务 | ≤8MiB；JPEG/PNG/WebP；单帧；边8192、16Mi像素；警告转错；拒LOAD_TRUNCATED_IMAGES；verify后二次load；输出≤8MiB；HTTP上层15s预算 | 直播录制公共保存链；未见八模块直接调用本解码点 | HTTP协作时限不覆盖同步Pillow卡死；首帧/单帧校验有据，原生硬截止未证 |
| P23 | src/toolbox/recording_cover.py:282 _normalise_image | 直播录制封面HTTP结果；submit_cover后台任务 | ≤8MiB；JPEG/PNG/WebP；单帧；边8192、16Mi像素；警告转错；拒LOAD_TRUNCATED_IMAGES；verify后二次load；输出≤8MiB；HTTP上层15s预算 | 直播录制公共保存链；未见八模块直接调用本解码点 | HTTP协作时限不覆盖同步Pillow卡死；首帧/单帧校验有据，原生硬截止未证 |
| P24 | src/toolbox/shopping_archive_media.py:52 _picture | B站/抖音商品网络图、历史缓存；预览校验/下载保存 | 20MiB/40MP；警告转错；verify；convert=True重开load并JPEG去元数据；网络逐跳CDN检查、流式限额、最多4次请求 | 未见八模块直接链 | 无实际格式白名单；convert=False只verify后把原压缩bytes交Qt；环境代理/批次总时限/原生截止未证 |
| P25 | src/toolbox/shopping_archive_media.py:58 _picture | B站/抖音商品网络图、历史缓存；预览校验/下载保存 | 20MiB/40MP；警告转错；verify；convert=True重开load并JPEG去元数据；网络逐跳CDN检查、流式限额、最多4次请求 | 未见八模块直接链 | 无实际格式白名单；convert=False只verify后把原压缩bytes交Qt；环境代理/批次总时限/原生截止未证 |
| P26 | src/toolbox/sidecar_merge.py:473 validate_cover_bytes | 旁车封面或WebUI继续操作图标上传；预检/导入触发 | ≤20MiB/40MP/边20k；suffix与实际format映射；警告转错；拒truncated；verify后二次load | 间接：WebUI继续操作图标；同模块JSON解码被命名投稿/音频等核心复用 | 图片点修改须核继续操作与共享边界；同步原生截止未证；副作用接口由调用方另验 |
| P27 | src/toolbox/sidecar_merge.py:481 validate_cover_bytes | 旁车封面或WebUI继续操作图标上传；预检/导入触发 | ≤20MiB/40MP/边20k；suffix与实际format映射；警告转错；拒truncated；verify后二次load | 间接：WebUI继续操作图标；同模块JSON解码被命名投稿/音频等核心复用 | 图片点修改须核继续操作与共享边界；同步原生截止未证；副作用接口由调用方另验 |
| P28 | src/toolbox/tcdoc/image_probe.py:131 _decode_raster | 腾讯文档/校对/受控预览/上传格式转换：父进程只传有界bytes给新建decoder worker | 已通过_decode_bytes全帧验证后重开首帧，RGBA缩至≤2048边/4,194,304像素/16MiB；默认32MiB/50MP/边32768/256帧/总200MP，png输入默认20MiB；协议绝对输入≤128MiB；默认10s受控worker/Windows Job与IPC限额 | 腾讯文档/校对共享；本次不访问腾讯文档 | 本次只读确认机制，未重跑全部codec/冷缓存/竞争/回收用例；不可把本进程隔离扩张为全应用均走worker |
| P29 | src/toolbox/tcdoc/image_probe.py:165 _decode_info | 腾讯文档/校对/受控预览/上传格式转换：父进程只传有界bytes给新建decoder worker | verify后重开逐帧load；ICO每表示都load；逐帧边/像素/帧数与总像素限额；默认32MiB/50MP/边32768/256帧/总200MP，png输入默认20MiB；协议绝对输入≤128MiB；默认10s受控worker/Windows Job与IPC限额 | 腾讯文档/校对共享；本次不访问腾讯文档 | 本次只读确认机制，未重跑全部codec/冷缓存/竞争/回收用例；不可把本进程隔离扩张为全应用均走worker |
| P30 | src/toolbox/tcdoc/image_probe.py:167 _decode_info | 腾讯文档/校对/受控预览/上传格式转换：父进程只传有界bytes给新建decoder worker | verify后重开逐帧load；ICO每表示都load；逐帧边/像素/帧数与总像素限额；默认32MiB/50MP/边32768/256帧/总200MP，png输入默认20MiB；协议绝对输入≤128MiB；默认10s受控worker/Windows Job与IPC限额 | 腾讯文档/校对共享；本次不访问腾讯文档 | 本次只读确认机制，未重跑全部codec/冷缓存/竞争/回收用例；不可把本进程隔离扩张为全应用均走worker |
| P31 | src/toolbox/tcdoc/image_probe.py:238 _decode_png | 腾讯文档/校对/受控预览/上传格式转换：父进程只传有界bytes给新建decoder worker | 先_decode_info全帧，动态可用Pillow插件（可含HEIF）；重开首帧，去元数据PNG输出≤20MiB；默认32MiB/50MP/边32768/256帧/总200MP，png输入默认20MiB；协议绝对输入≤128MiB；默认10s受控worker/Windows Job与IPC限额 | 腾讯文档/校对共享；本次不访问腾讯文档 | 本次只读确认机制，未重跑全部codec/冷缓存/竞争/回收用例；不可把本进程隔离扩张为全应用均走worker |
| P32 | src/toolbox/tcdoc/image_probe.py:316 _decode_metadata | 腾讯文档/校对/受控预览/上传格式转换：父进程只传有界bytes给新建decoder worker | 先_decode_info全帧验证，再重开读取受限EXIF/普通属性；JSON≤64KiB；默认32MiB/50MP/边32768/256帧/总200MP，png输入默认20MiB；协议绝对输入≤128MiB；默认10s受控worker/Windows Job与IPC限额 | 腾讯文档/校对共享；本次不访问腾讯文档 | 本次只读确认机制，未重跑全部codec/冷缓存/竞争/回收用例；不可把本进程隔离扩张为全应用均走worker |
| P33 | src/toolbox/ticket_store.py:162 image_bytes | 票务海报HTTP结果；download_assets | bytes≤8MiB；边8192/20MP；单帧；load→JPEG≤8MiB；上层MIME5格式、最多80图/6组，受ticket_http预算 | 未见八模块直接链 | 此decoder无实际format白名单；MIME不限定header插件；原生硬截止未证；票务HTTP全链另核 |
| P34 | src/toolbox/webui_bili_publish.py:305 _image | WebUI命名投稿封面；预检后HTTP上传 | owner.read≤20MiB；snapshot/hash；边8192/20MP、load；仅校验内容，返回None，不生成JPEG | 间接：命名投稿WebUI既有L3 | 实际format/全部帧/原生硬截止未证；本次仅读，不改变受限WebUI L3–L5 |
| P35 | src/toolbox/webui_music_pictures.py:105 _checked_image | WebUI内嵌图查看/上传；music pictures read/resolve | 单图20MiB/40MP；JPEG/PNG/GIF/WebP/BMP/TIFF；警告转错；verify后二次load；缩略图≤360PNG；上传总20MiB/图数64 | 未见八模块直接链 | _capture先tags_io.load_pictures把整个内嵌图list读入；单图/上传门禁未覆盖既有音乐输入全量内存；原生硬截止未证 |
| P36 | src/toolbox/webui_music_pictures.py:113 _checked_image | WebUI内嵌图查看/上传；music pictures read/resolve | 单图20MiB/40MP；JPEG/PNG/GIF/WebP/BMP/TIFF；警告转错；verify后二次load；缩略图≤360PNG；上传总20MiB/图数64 | 未见八模块直接链 | _capture先tags_io.load_pictures把整个内嵌图list读入；单图/上传门禁未覆盖既有音乐输入全量内存；原生硬截止未证 |
| P37 | src/toolbox/webui_music_resolve.py:303 _cover_preview | 音乐解析平台CDN封面；WebUI解析结果预览 | 精确CDNURL；httpx拒跳转/trust_envFalse；流式≤4MiB、循环10s与取消；_checked_image先出≤360PNG，此处只再缩160PNG | 未见八模块直接链 | 此Image.open是生成内部PNG重读；上游仍同步外部Pillow解码，硬原生/完整总墙钟未证 |
| P38 | src/toolbox/webui_shopping_export.py:111 _local_image | WebUI商品导出snapshot的本地图 | root下plain chain/regular/fd前后身份；受remaining总内存16MiB；JPEG/PNG/GIF、20MP、verify | 未见八模块直接链 | verify不证明全部像素/帧；持续原生身份固定与竞争未证；Excel图片后续第三方解码须单验 |
| P39 | src/toolbox/webwiki/localimages.py:179 _bounded_image_bytes | 本地Wiki图片映射；原图HTTP响应/缩略图 | ≤20MiB/40MP；5格式；警告转错/load；regular单硬链接，fd前后身份复核 | 未见八模块直接链 | 文件mtime未纳入最终比较，未持续固定整链；原生硬截止/全部帧未证；原图响应保留原压缩bytes |
| P40 | src/toolbox/webwiki/localimages.py:204 _thumbnail | 通过_bounded_image_bytes的本地Wiki图 | 复用20MiB/40MP/5格式全首帧load门禁；二次open+EXIF缩图，输出WebP或JPEG | 未见八模块直接链 | 同一源图重复解码；原生硬截止/全批次预算未证；不因下游缩图而关闭上游codec暴露 |
| P41 | src/toolbox/xianyu_shopping.py:259 preview_image | 闲鱼网络图或历史已保存图；桌面预览 | 受xianyu.image_url；有界读取≤20MiB；40MP；缩≤480×300，PNG输出 | 未见八模块直接链 | 未见实际format白名单/警告转错/全部帧门禁；本地历史文件普通open；同步原生截止未证 |
| P42 | src/toolbox/xianyu_shopping.py:288 _download_image | 闲鱼网络图；保存商品图片 | 上游网络≤20MiB；40MP；load→JPEG去元数据；原子临时写入 | 未见八模块直接链 | 已有文件直接复用不重验；实际format/警告转错/原生硬截止未证；输出编码后未见本点长度复核 |

## Qt：压缩输入候选逐点登记

以下包含外部原图、受控生成PNG/JPEG与混合分支；即使已由Pillow验证，重新送给Qt仍是另一个codec入口。

| ID | 源码位置 / 函数 | 类型 | 来源与触发 | 执行边界门禁 | 核心影响 | 未覆盖 / 未验证 |
| --- | --- | --- | --- | --- | --- | --- |
| Q001 | src/gui_qt/cookie_manager.py:1807 CookieManagerDialog._show_qr_bytes | 外部或内部压缩图 | 酷狗概念/App、酷我App官方二维码；QQ音乐微信二维码HTTP；网易/B站本地qrcode生成PNG | _show_qr_bytes自身直接QImage.fromData；来源混合，QQ路径requests整响应timeout20；未见统一字节/像素/格式门禁 | 认证管理影响账户调用链，受真实Cookie绝对保护 | 仅静态读代码，未运行登录/认证/二维码请求；内部生成PNG与外部官方图不可合并判定安全 |
| Q003 | src/gui_qt/cover_loader.py:89 _decode | 外部压缩图（有门禁） | 通用CoverLoader网络封面 | bytes≤8MiB，5格式、40MP、边40k；size16–1024；QBuffer+QImageReader按内容判定/scaled read；fetch_image网络边界 | 未见八模块直接链 | 本次未动态验证；同步Qt原生解码硬截止/组件漏洞适用性未证 |
| Q006 | src/gui_qt/page_background.py:28 load_background_image | 外部本地压缩图 | 全应用自选页面背景 | resolve/is_file/后缀白名单；20MiB/24MP/边12k；QImageReader文件路径 | 全局共享，可能间接影响八模块背景展示 | 后缀不等于实际格式；stat后重新按路径读，持续身份/竞争未证；无硬截止 |
| Q010 | src/gui_qt/pages/asset.py:465 _ContentBrowser.loadResource | 外部压缩图（明显缺口） | 资产富文本dataURI；Markdown/HTML正文预览 | base64.b64decode后直接QImage.fromData；异常后super.loadResource | 未见八模块直接链 | 无dataURI最大长度、像素、实际格式；super仍允许Qt原生本地file资源；容器/XML门禁不保护解码 |
| Q011 | src/gui_qt/pages/asset.py:1127 AssetPage._show_local_detail.done | 混合衍生压缩图 | 本地图片详情Pillow缩PNG或本地视频FFmpeg输出 | 图片路径走20MiB/40MP门禁；视频详情work仍subprocess.run(capture_output=True,timeout20)，输出未限额 | 未见八模块直接链 | 同页缩略图的8MiB run_media门禁不覆盖此视频分支；Qt前未核生成帧像素/format |
| Q013 | src/gui_qt/pages/asset.py:1223 AssetPage._load_local_thumb.done | 生成内部PNG | 本地图缩略图 | _asset_thumbnail_bytes先受_load_asset_image保护；本地≤20MiB/网络≤8MiB、40MP；目标≤4096边；PNG输出≤20MiB | 未见八模块直接链 | 此Qt只读受控生成PNG；上游Pillow同步源图解码/文件竞争/硬截止仍未闭合 |
| Q015 | src/gui_qt/pages/asset.py:4440 AssetPage._fill_local_thumb.done | 生成内部PNG | 列表本地图缩略图 | _asset_thumbnail_bytes先受_load_asset_image保护；本地≤20MiB/网络≤8MiB、40MP；目标≤4096边；PNG输出≤20MiB | 未见八模块直接链 | 此Qt只读受控生成PNG；上游Pillow同步源图解码/文件竞争/硬截止仍未闭合 |
| Q017 | src/gui_qt/pages/asset.py:4479 AssetPage._fill_net_thumb.done | 生成内部PNG | 网络图缩略图 | _asset_thumbnail_bytes先受_load_asset_image保护；本地≤20MiB/网络≤8MiB、40MP；目标≤4096边；PNG输出≤20MiB | 未见八模块直接链 | 此Qt只读受控生成PNG；上游Pillow同步源图解码/文件竞争/硬截止仍未闭合 |
| Q019 | src/gui_qt/pages/asset.py:5331 AssetPage._add_detail_cover.done | 生成内部PNG | 详情小封面 | _asset_thumbnail_bytes先受_load_asset_image保护；本地≤20MiB/网络≤8MiB、40MP；目标≤4096边；PNG输出≤20MiB | 未见八模块直接链 | 此Qt只读受控生成PNG；上游Pillow同步源图解码/文件竞争/硬截止仍未闭合 |
| Q021 | src/gui_qt/pages/asset.py:5351 AssetPage._add_detail_cover.menu | 生成PNG或已验证外部原图 | 详情“复制图片”：本地full经_asset_png_bytes；网络full保留fetch_image原bytes | 本地生成PNG≤20MiB/40MP；网络原图≤8MiB/40MP/5格式且Pillow已load | 未见八模块直接链 | 网络原图仍再次进入Qt codec，不能统一列为内部PNG；端到端硬截止未证 |
| Q022 | src/gui_qt/pages/asset.py:5425 AssetPage._load_local_thumb_cell.done | 混合衍生压缩图 | 列表本地图片缩PNG或FFmpeg视频帧 | 图片走_asset_thumbnail_bytes；视频run_media timeout15每次/至多重试2次，stdout≤8MiB | 未见八模块直接链 | FFmpeg生成帧未见Qt前独立像素/format拒绝；受控输出字节不证明native解码时限 |
| Q025 | src/gui_qt/pages/asset_image_search.py:87 _bounded_image | 外部本地压缩图（有门禁） | 以图搜图对话框选图和结果缩略图 | 32MiB/20MP/边40k；6名称5格式；QBuffer；lstat/fd/最终身份/regular单硬链接；按内容判断/scaled read | 未见八模块直接链 | Windows路径链持续pin/原生硬截止未证；该Qt门禁不覆盖image_embedding.preprocess_image |
| Q028 | src/gui_qt/pages/bili_emoji.py:229 BiliEmojiPage._preview.done | 生成内部PNG | B站表情列表fetch_thumbnail及会话cache | image_fetch→≤8MiB/40MP/5格式→限制目标尺寸生成PNG；THUMB_LIMIT裁切任务数量 | 未见八模块直接链 | 缓存/源图原生硬截止、全批次预算未证；Qt点为生成PNG |
| Q029 | src/gui_qt/pages/bili_shop_page.py:304 BiliShopPage._on_select | 外部本地压缩图 | B站小店历史local_dir/image_file；选商品 | 直接QPixmap(path)；保存时可能经shopping_archive_media验证/转码 | 未见八模块直接链 | 历史文件/替换文件本点无重新字节/像素/format拒绝；先前下载验证不能证明当前文件 |
| Q033 | src/gui_qt/pages/bili_shop_page.py:334 BiliShopPage._load_image.done | 已校验外部原图 | B站商品封面/头像网络预览 | bs.preview_image→shopping_archive_media.fetch_image_bytes：20MiB/40MP/verify、逐跳CDN；原bytes交Qt | 未见八模块直接链 | 无实际format白名单或全像素/帧验证；Qt仍独立codec，未有硬截止 |
| Q039 | src/gui_qt/pages/cover_maker.py:447 BackgroundProvider._load_original | 外部本地压缩图（明显缺口） | 封面模板底图；预览/调整 | QImage(path)完成解码后才检查isNull和64MiB缓存阈值 | 封面制作；接核心调用前需另核 | 64MiB只决定是否缓存，不限制解码前字节/像素/format或硬截止 |
| Q040 | src/gui_qt/pages/cover_maker.py:667 BackgroundPickerDialog._decode_thumb | 外部本地压缩图（明显缺口） | 背景选图缩略图 | QImageReader(path)；读取size后scaledSize、setAutoTransform | 封面制作；接核心调用前需另核 | 无明确字节/像素/实际format拒绝；codec不支持缩放时可能全解码；文件竞争/硬截止未证 |
| Q051 | src/gui_qt/pages/douyin_danmaku.py:1128 DouyinDanmakuPage._start_replay | 已校验外部原图 | 回放包cover bytes；开始回放 | parse_replay_file→replay_bundle._cover→decode_image（32Mi像素/≤16MiB）但返回原bytes | 未见八模块直接链 | 不能列内部PNG；Qt另解原图，仅首帧验证；原生硬截止未证 |
| Q053 | src/gui_qt/pages/douyin_danmaku.py:1627 DouyinDanmakuPage._set_cover.done | 外部网络压缩图（明显缺口） | 直播间封面/头像URL；连接后显示 | httpx.get timeout15 follow_redirectsTrue，整r.content；成功200直接loadFromData | 未见八模块直接链 | 无最大字节/像素/实际format/目标逐跳门禁；缩96发生在解码之后 |
| Q055 | src/gui_qt/pages/douyin_danmaku.py:2861 DouyinDanmakuPage.on_show | 外部压缩图缓存 | 切回弹幕页，复用_cover_bytes | 来源同_set_cover；本点直接loadFromData | 未见八模块直接链 | 会话bytes缓存不会补齐初次下载门禁；重复Qt解码仍可触发原生路径 |
| Q056 | src/gui_qt/pages/douyin_emoji_page.py:285 DouyinEmojiPage._apply_thumb | 外部本地压缩图（明显缺口） | 会员表情列表；_Thumbs复用弹幕img_cache_lookup/download | 缓存最多2048映射；HTTP timeout8自动跳转整响应，magic sniff后写原图；此处QPixmap(path) | 未见八模块直接链 | 缓存映射数不限制文件字节/像素；历史缓存亦只检查非空；无实际format/原生硬截止 |
| Q060 | src/gui_qt/pages/douyin_shop_page.py:323 DouyinShopPage._show_image.done | 已校验外部原图 | 抖音商品网络主图 | ds.preview_image→shopping_archive_media：20MiB/40MP/verify及逐跳CDN；原bytes交Qt | 未见八模块直接链 | 无实际format白名单/全像素帧验证；仍为外部压缩图Qt解码 |
| Q061 | src/gui_qt/pages/douyin_shop_page.py:331 DouyinShopPage._set_pixmap_from_file | 外部本地压缩图 | 抖音商品历史存图；选商品 | 只is_file/exists后QPixmap(path)；下载时可能有上游验证 | 未见八模块直接链 | 本点未重验字节/像素/format/身份；旧验证不能覆盖文件变化 |
| Q064 | src/gui_qt/pages/editor.py:2626 EditorPage._copy_frame.done | FFmpeg生成压缩图 | 视频操作“复制当前帧” | edit_engine.frame_bytes→run_media(timeout120)，默认subprocess_guard输出上限；image2pipe PNG/MJPEG | 直接：视频操作 | 本点Qt前未见明确生成帧像素/format校验；native硬截止与FFmpeg完整边界由主审另核 |
| Q065 | src/gui_qt/pages/fan_groups_page.py:449 FanGroupsPage._avatar_icon | 外部本地压缩图 | 历史群头像avatar_path；群列表展示 | 仅path/exists→QPixmap；新头像下载才经normalize_avatar | 未见八模块直接链 | 历史缓存未必归一化；本点无当前身份/字节/像素/format重验 |
| Q066 | src/gui_qt/pages/image_crop.py:186 _read_bounded_image | 外部本地压缩图（有门禁） | 图片裁切导入、读取原图、导出前再读 | 32MiB/20MP/边40k，JPEG/PNG/WebP；regular单硬链接、lstat/fd/最终身份；QBuffer+内容判定/scaled read | 未见八模块直接链 | Windows路径链持续pin、端到端硬截止未证；单图门禁不证明全批次内存/时限 |
| Q081 | src/gui_qt/pages/image_sorter_widgets.py:1662 MediaViewer.display_image | 外部本地压缩图（明显缺口） | 媒体筛选图片预览 | QPixmap(path)先解码；失败才PILImage.open | 媒体筛选；共享媒体处理有视频核心影响，变更前须核调用链 | 缺明确字节/像素/format/路径身份/硬截止；后续缩放与Pillow失败兜底不保护先行Qt解码 |
| Q084 | src/gui_qt/pages/launcher.py:206 LauncherPage._refresh_panel | 外部本地压缩图（明显缺口） | 继续操作自定义图标；面板/设置卡片刷新 | 配置icon路径仅isfile→QPixmap(path)；缩小在解码后 | 直接：继续操作 | 无当前图字节/像素/format/身份门禁；上传校验不覆盖历史或本地后续变化；需具体核心授权才修 |
| Q085 | src/gui_qt/pages/launcher.py:437 LauncherPage._refresh_config_cards | 外部本地压缩图（明显缺口） | 继续操作自定义图标；面板/设置卡片刷新 | 配置icon路径仅isfile→QPixmap(path)；缩小在解码后 | 直接：继续操作 | 无当前图字节/像素/format/身份门禁；上传校验不覆盖历史或本地后续变化；需具体核心授权才修 |
| Q088 | src/gui_qt/pages/music_tag.py:1044 MusicTagPage._show_cover | 外部压缩图（明显缺口） | 选曲后的内嵌图片bytes | tags_io音乐内嵌图直接QPixmap.loadFromData；Pillow取尺寸在之后 | 未见八模块直接链 | 未见此入口单图/总图字节、像素、实际format门禁；缩放在解码后 |
| Q090 | src/gui_qt/pages/music_tag_dialogs.py:567 CombinedSearchDialog._preview_cover.done | 外部网络压缩图（明显缺口） | 音乐候选/封面候选预览 | tag_search.download_cover：timeout15整响应、自动跳转、≥500B；若HTTP MIME WebP则尝试Pillow转JPEG | 未见八模块直接链 | 无最大响应/像素/actual format；非WebP及转换失败仍原bytes交Qt；目标逐跳/硬截止未闭合 |
| Q092 | src/gui_qt/pages/music_tag_dialogs.py:722 CoverSearchDialog._on_select.done | 外部网络压缩图（明显缺口） | 音乐候选/封面候选预览 | tag_search.download_cover：timeout15整响应、自动跳转、≥500B；若HTTP MIME WebP则尝试Pillow转JPEG | 未见八模块直接链 | 无最大响应/像素/actual format；非WebP及转换失败仍原bytes交Qt；目标逐跳/硬截止未闭合 |
| Q094 | src/gui_qt/pages/music_tag_dialogs.py:1283 PicturesDialog._reload | 外部压缩图（明显缺口） | 内嵌图片编辑对话框列表与当前图预览；可能含用户新增图 | pic.data直接QPixmap.loadFromData | 未见八模块直接链 | 未见本点单图/总图字节、像素、实际format门禁；缩图在decode后 |
| Q096 | src/gui_qt/pages/music_tag_dialogs.py:1298 PicturesDialog._show_current | 外部压缩图（明显缺口） | 内嵌图片编辑对话框列表与当前图预览；可能含用户新增图 | pic.data直接QPixmap.loadFromData | 未见八模块直接链 | 未见本点单图/总图字节、像素、实际format门禁；缩图在decode后 |
| Q098 | src/gui_qt/pages/rename.py:705 RenamePage._load_video.done | FFmpeg生成文件压缩图 | 命名投稿选视频取缩略帧 | capture_video_frame→run_media timeout30/捕获输出4MiB；临时路径写JPEG后QPixmap(thumb) | 直接：命名投稿 | 4MiB限制stdout/stderr，不等于输出JPEG文件大小；该文件像素/字节/身份门禁未见；临时文件可替换性未证 |
| Q100 | src/gui_qt/pages/settings.py:965 GlobalSettingsPage._open_webui_qr | 生成内部PNG | 全局设置WebUI手机访问二维码 | qrcode.make(launcher.phone_url)→BytesIO PNG，Qt显式PNG | 全局设置；未见核心图片输入链 | 未发现外部压缩图片输入；二维码字符串/尺寸边界未在本次动态验证 |
| Q104 | src/gui_qt/pages/shopping_page.py:730 ShoppingPage._preview_url | 外部本地压缩图 | 淘宝商品本地图片预览 | local=True直接QPixmap(url)；下载阶段可能validate_picture | 未见八模块直接链 | 当前图字节/像素/format/身份未重验；历史验证不覆盖替换文件 |
| Q106 | src/gui_qt/pages/shopping_page.py:750 ShoppingPage._preview_url.done | 已校验外部原图 | 淘宝商品网络图片预览 | fetch_image：默认8MiB/40MP/5格式/load；拒跳转/公共URL与trust_envFalse；原bytes交Qt | 未见八模块直接链 | Qt再次解原图；不等于RGBA隔离边界；硬截止未证 |
| Q115 | src/gui_qt/pages/xianyu_shop_page.py:402 XianyuShopPage._preview_image.done | 生成内部PNG | 闲鱼商品预览 | xianyu_shopping.preview_image→≤20MiB/40MP源图→≤480×300 PNG | 未见八模块直接链 | 该Qt仅生成PNG；上游源图format/硬截止/历史文件门禁仍见Pillow表 |
| Q118 | src/image_sorter/core/cache_manager.py:152 CacheManager.load_thumbnail | 本地缩略图缓存压缩图 | 媒体筛选列表缩略缓存命中 | cache_file.is_file等后直接QPixmap(cache_file)；新缓存由缩图生成 | 媒体筛选共享体系；当前Qt点未证明核心直接使用 | 历史/替换缓存无显式字节/像素/format拒绝；缓存路径身份/原生截止未证 |

## Qt：排除外部压缩入口的其余候选

排除只针对当前语法点。fromImage上游如已解码外部图片，源codec风险仍保留在前表。裸像素构造如持有过大数组可有分配风险，不能把“无压缩解码”写成所有资源风险已完成。

| ID | 源码位置 / 函数 | 表达式 | 排除依据 |
| --- | --- | --- | --- |
| Q002 | src/gui_qt/cookie_manager.py:1808 CookieManagerDialog._show_qr_bytes | QPixmap.fromImage(qimg) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q004 | src/gui_qt/cover_loader.py:177 CoverLoader._deliver | QPixmap.fromImage(img) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q005 | src/gui_qt/navigation.py:43 line_icon | QPixmap(size * 2, size * 2) | 已有pixmap复制或按宽高创建画布；无压缩输入 |
| Q007 | src/gui_qt/page_background.py:41 load_background_image | QPixmap.fromImage(image) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q008 | src/gui_qt/page_background.py:49 BackgroundSurface.__init__ | QPixmap() | 空图/清空占位；无输入codec |
| Q009 | src/gui_qt/page_background.py:54 BackgroundSurface.set_background | QPixmap() | 空图/清空占位；无输入codec |
| Q012 | src/gui_qt/pages/asset.py:1135 AssetPage._show_local_detail.done | QPixmap.fromImage(qimg) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q014 | src/gui_qt/pages/asset.py:1225 AssetPage._load_local_thumb.done | QPixmap.fromImage(qimg) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q016 | src/gui_qt/pages/asset.py:4442 AssetPage._fill_local_thumb.done | QPixmap.fromImage(qimg) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q018 | src/gui_qt/pages/asset.py:4481 AssetPage._fill_net_thumb.done | QPixmap.fromImage(qimg) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q020 | src/gui_qt/pages/asset.py:5336 AssetPage._add_detail_cover.done | QPixmap.fromImage(qimg) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q023 | src/gui_qt/pages/asset.py:5428 AssetPage._load_local_thumb_cell.done | QPixmap.fromImage(qimg) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q024 | src/gui_qt/pages/asset.py:5432 AssetPage._load_local_thumb_cell.done | QPixmap(size, size) | 已有pixmap复制或按宽高创建画布；无压缩输入 |
| Q026 | src/gui_qt/pages/asset_image_search.py:396 ImageSearchDialog._scaled_pixmap | QPixmap.fromImage(_bounded_image(path, size)) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q027 | src/gui_qt/pages/bili_emoji.py:228 BiliEmojiPage._preview.done | QPixmap() | 空图/清空占位；无输入codec |
| Q030 | src/gui_qt/pages/bili_shop_page.py:312 BiliShopPage._on_select | QPixmap() | 空图/清空占位；无输入codec |
| Q031 | src/gui_qt/pages/bili_shop_page.py:319 BiliShopPage._load_image | QPixmap() | 空图/清空占位；无输入codec |
| Q032 | src/gui_qt/pages/bili_shop_page.py:333 BiliShopPage._load_image.done | QPixmap() | 空图/清空占位；无输入codec |
| Q034 | src/gui_qt/pages/bili_shop_page.py:397 BiliShopPage._clear | QPixmap() | 空图/清空占位；无输入codec |
| Q035 | src/gui_qt/pages/bili_shop_page.py:399 BiliShopPage._clear | QPixmap() | 空图/清空占位；无输入codec |
| Q036 | src/gui_qt/pages/certificate_maker.py:1781 CertificateMakerPage._scale_preview | QImage(buffer, scaled.width, scaled.height, scaled.width * 3, QImage.Format_RGB888) | 传入已解码的RGB/RGBA像素与stride；无压缩codec |
| Q037 | src/gui_qt/pages/certificate_maker.py:1783 CertificateMakerPage._scale_preview | QPixmap.fromImage(image) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q038 | src/gui_qt/pages/cover_maker.py:239 render_cover | QImage(width, height, QImage.Format.Format_RGB32) | 按尺寸创建画布；无压缩输入 |
| Q041 | src/gui_qt/pages/cover_maker.py:679 BackgroundPickerDialog._decode_thumb | QImage(side, side, QImage.Format.Format_ARGB32) | 按尺寸创建画布；无压缩输入 |
| Q042 | src/gui_qt/pages/cover_maker.py:697 BackgroundPickerDialog._set_icon | QPixmap.fromImage(img) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q043 | src/gui_qt/pages/cover_maker.py:1160 FieldPanel._refresh_color_icon | QPixmap(16, 12) | 已有pixmap复制或按宽高创建画布；无压缩输入 |
| Q044 | src/gui_qt/pages/cover_maker.py:1294 CoverPreview.__init__ | QImage() | 空图/清空占位；无输入codec |
| Q045 | src/gui_qt/pages/cover_maker.py:1534 CoverMakerPage.on_hide | QImage() | 空图/清空占位；无输入codec |
| Q046 | src/gui_qt/pages/douyin_danmaku.py:853 DouyinDanmakuPage._on_video_frame | QImage(data, w, h, w * 3, QImage.Format_RGB888) | 传入已解码的RGB/RGBA像素与stride；无压缩codec |
| Q047 | src/gui_qt/pages/douyin_danmaku.py:856 DouyinDanmakuPage._on_video_frame | QPixmap.fromImage(img) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q048 | src/gui_qt/pages/douyin_danmaku.py:865 DouyinDanmakuPage._on_video_status | QPixmap() | 空图/清空占位；无输入codec |
| Q049 | src/gui_qt/pages/douyin_danmaku.py:868 DouyinDanmakuPage._on_video_status | QPixmap() | 空图/清空占位；无输入codec |
| Q050 | src/gui_qt/pages/douyin_danmaku.py:1127 DouyinDanmakuPage._start_replay | QPixmap() | 空图/清空占位；无输入codec |
| Q052 | src/gui_qt/pages/douyin_danmaku.py:1626 DouyinDanmakuPage._set_cover.done | QPixmap() | 空图/清空占位；无输入codec |
| Q054 | src/gui_qt/pages/douyin_danmaku.py:2860 DouyinDanmakuPage.on_show | QPixmap() | 空图/清空占位；无输入codec |
| Q057 | src/gui_qt/pages/douyin_shop_page.py:305 DouyinShopPage._show_image | QPixmap() | 空图/清空占位；无输入codec |
| Q058 | src/gui_qt/pages/douyin_shop_page.py:308 DouyinShopPage._show_image | QPixmap() | 空图/清空占位；无输入codec |
| Q059 | src/gui_qt/pages/douyin_shop_page.py:322 DouyinShopPage._show_image.done | QPixmap() | 空图/清空占位；无输入codec |
| Q062 | src/gui_qt/pages/douyin_shop_page.py:399 DouyinShopPage._clear | QPixmap() | 空图/清空占位；无输入codec |
| Q063 | src/gui_qt/pages/editor.py:2625 EditorPage._copy_frame.done | QImage() | 空图/清空占位；无输入codec |
| Q067 | src/gui_qt/pages/image_crop.py:620 CropCanvas._scaled_pixmap | QPixmap.fromImage(image.scaled(lay['dw'], lay['dh'], Qt.IgnoreAspectRatio, Qt.SmoothTransformation)) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q068 | src/gui_qt/pages/image_crop.py:1307 ImageCropPage._rebuild_list | QPixmap.fromImage(slot.image) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q069 | src/gui_qt/pages/image_sorter_compare.py:97 ImageCompareView.set_image | QPixmap(pixmap) | 已有pixmap复制或按宽高创建画布；无压缩输入 |
| Q070 | src/gui_qt/pages/image_sorter_compare.py:97 ImageCompareView.set_image | QPixmap() | 空图/清空占位；无输入codec |
| Q071 | src/gui_qt/pages/image_sorter_compare.py:248 ImageCompareWindow.__init__ | QPixmap() | 空图/清空占位；无输入codec |
| Q072 | src/gui_qt/pages/image_sorter_compare.py:249 ImageCompareWindow.__init__ | QPixmap() | 空图/清空占位；无输入codec |
| Q073 | src/gui_qt/pages/image_sorter_compare.py:381 ImageCompareWindow.set_reference | QPixmap(pixmap) | 已有pixmap复制或按宽高创建画布；无压缩输入 |
| Q074 | src/gui_qt/pages/image_sorter_compare.py:395 ImageCompareWindow.set_candidate | QPixmap(pixmap) | 已有pixmap复制或按宽高创建画布；无压缩输入 |
| Q075 | src/gui_qt/pages/image_sorter_compare.py:395 ImageCompareWindow.set_candidate | QPixmap() | 空图/清空占位；无输入codec |
| Q076 | src/gui_qt/pages/image_sorter_compare.py:421 ImageCompareWindow.clear_images | QPixmap() | 空图/清空占位；无输入codec |
| Q077 | src/gui_qt/pages/image_sorter_compare.py:422 ImageCompareWindow.clear_images | QPixmap() | 空图/清空占位；无输入codec |
| Q078 | src/gui_qt/pages/image_sorter_folder_panel.py:534 FolderPanel._build_folder_card_icon | QPixmap(120, 120) | 已有pixmap复制或按宽高创建画布；无压缩输入 |
| Q079 | src/gui_qt/pages/image_sorter_widgets.py:1312 FileListPanel.release_thumbnail | QPixmap() | 空图/清空占位；无输入codec |
| Q080 | src/gui_qt/pages/image_sorter_widgets.py:1319 FileListPanel._to_square_pixmap | QPixmap() | 空图/清空占位；无输入codec |
| Q082 | src/gui_qt/pages/image_sorter_widgets.py:1681 MediaViewer.display_pil_image | QImage(data, rgb.width, rgb.height, rgb.width * 3, QImage.Format.Format_RGB888) | 传入已解码的RGB/RGBA像素与stride；无压缩codec |
| Q083 | src/gui_qt/pages/image_sorter_widgets.py:1688 MediaViewer.display_pil_image | QPixmap.fromImage(qimage.copy()) | 已存在QImage转QPixmap；此处不解压缩图片 |
| Q086 | src/gui_qt/pages/music_tag.py:1038 MusicTagPage._show_cover | QPixmap() | 空图/清空占位；无输入codec |
| Q087 | src/gui_qt/pages/music_tag.py:1043 MusicTagPage._show_cover | QPixmap() | 空图/清空占位；无输入codec |
| Q089 | src/gui_qt/pages/music_tag_dialogs.py:566 CombinedSearchDialog._preview_cover.done | QPixmap() | 空图/清空占位；无输入codec |
| Q091 | src/gui_qt/pages/music_tag_dialogs.py:721 CoverSearchDialog._on_select.done | QPixmap() | 空图/清空占位；无输入codec |
| Q093 | src/gui_qt/pages/music_tag_dialogs.py:1282 PicturesDialog._reload | QPixmap() | 空图/清空占位；无输入codec |
| Q095 | src/gui_qt/pages/music_tag_dialogs.py:1297 PicturesDialog._show_current | QPixmap() | 空图/清空占位；无输入codec |
| Q097 | src/gui_qt/pages/netease.py:403 _merge_check_image | QPixmap(32, 32) | 已有pixmap复制或按宽高创建画布；无压缩输入 |
| Q099 | src/gui_qt/pages/settings.py:964 GlobalSettingsPage._open_webui_qr | QPixmap() | 空图/清空占位；无输入codec |
| Q101 | src/gui_qt/pages/shopping_page.py:515 ShoppingPage._reset_right_panel | QPixmap() | 空图/清空占位；无输入codec |
| Q102 | src/gui_qt/pages/shopping_page.py:721 ShoppingPage._preview_url | QPixmap() | 空图/清空占位；无输入codec |
| Q103 | src/gui_qt/pages/shopping_page.py:726 ShoppingPage._preview_url | QPixmap() | 空图/清空占位；无输入codec |
| Q105 | src/gui_qt/pages/shopping_page.py:749 ShoppingPage._preview_url.done | QPixmap() | 空图/清空占位；无输入codec |
| Q107 | src/gui_qt/pages/shopping_results_view.py:131 ShoppingResultsView.__init__ | QPixmap() | 空图/清空占位；无输入codec |
| Q108 | src/gui_qt/pages/shopping_results_view.py:465 ShoppingResultsView._refresh | QPixmap() | 空图/清空占位；无输入codec |
| Q109 | src/gui_qt/pages/shopping_results_view.py:471 ShoppingResultsView._refresh | QPixmap(pixmap) | 已有pixmap复制或按宽高创建画布；无压缩输入 |
| Q110 | src/gui_qt/pages/shopping_results_view.py:471 ShoppingResultsView._refresh | QPixmap() | 空图/清空占位；无输入codec |
| Q111 | src/gui_qt/pages/shopping_results_view.py:473 ShoppingResultsView._refresh | QPixmap() | 空图/清空占位；无输入codec |
| Q112 | src/gui_qt/pages/xianyu_shop_page.py:38 XianyuShopPage.__init__ | QPixmap() | 空图/清空占位；无输入codec |
| Q113 | src/gui_qt/pages/xianyu_shop_page.py:391 XianyuShopPage._preview_image | QPixmap() | 空图/清空占位；无输入codec |
| Q114 | src/gui_qt/pages/xianyu_shop_page.py:401 XianyuShopPage._preview_image.done | QPixmap() | 空图/清空占位；无输入codec |
| Q116 | src/gui_qt/tcdoc_image_resources.py:14 qimage_from_pixels | QImage(value['data'], value['width'], value['height'], value['stride'], QImage.Format_RGBA8888) | 传入已解码的RGB/RGBA像素与stride；无压缩codec；validate_raster强类型RasterPixels，≤2048边/16MiB，QImage.copy固定生命周期 |
| Q117 | src/gui_qt/tcdoc_image_resources.py:113 RasterTextBrowser.loadResource | QImage() | 空图/清空占位；无输入codec |
| Q119 | src/image_sorter/core/thumbnail_generator.py:152 ThumbnailGenerator._pil_to_qpixmap | QImage(img_bytes, pil_image.width, pil_image.height, pil_image.width * 3, QImage.Format_RGB888) | 传入已解码的RGB/RGBA像素与stride；无压缩codec |
| Q120 | src/image_sorter/core/thumbnail_generator.py:161 ThumbnailGenerator._pil_to_qpixmap | QPixmap.fromImage(qimage.copy()) | 已存在QImage转QPixmap；此处不解压缩图片 |

## Qt 图标：18 个候选

四个路径型QIcon点读取发行资源，仍是Qt压缩图片入口，来源为程序图标或应用资产；其余QIcon包装现有pixmap/line_icon或空对象。外部自定义图标通过launcher的QPixmap点登记。

| ID | 源码位置 / 函数 | 表达式 | 输入 / 门禁 / 排除依据 |
| --- | --- | --- | --- |
| I01 | src/gui_qt/app_icon.py:13 configure_app_icon | QIcon(str(root / 'icon.ico')) | 发行资源压缩图：程序根icon.ico；主窗/托盘/应用启动。未见这里独立字节/像素/实际格式门禁；需供应链完整性与Qt原生版本审查。全局共享展示可间接影响八模块。 |
| I02 | src/gui_qt/main_window.py:49 _brand_icon_pixmap | QIcon(root_icon) | 发行资源压缩图：程序根icon.ico；主窗/托盘/应用启动。未见这里独立字节/像素/实际格式门禁；需供应链完整性与Qt原生版本审查。全局共享展示可间接影响八模块。 |
| I03 | src/gui_qt/main_window.py:349 MainWindow._build_tray | QIcon(root_icon) | 发行资源压缩图：程序根icon.ico；主窗/托盘/应用启动。未见这里独立字节/像素/实际格式门禁；需供应链完整性与Qt原生版本审查。全局共享展示可间接影响八模块。 |
| I04 | src/gui_qt/navigation.py:565 line_icon | QIcon(pixmap) | 包装已存在QPixmap/内建line_icon结果；当前点不读取压缩文件。其上游如外部图已在Qt主表登记。 |
| I05 | src/gui_qt/pages/bili_emoji.py:193 BiliEmojiPage._preview | QIcon() | 空图标；无压缩输入 |
| I06 | src/gui_qt/pages/bili_emoji.py:230 BiliEmojiPage._preview.done | QIcon(pm.scaled(THUMB_SIZE, THUMB_SIZE, Qt.KeepAspectRatio, Qt.SmoothTransformation)) | 包装已存在QPixmap/内建line_icon结果；当前点不读取压缩文件。其上游如外部图已在Qt主表登记。 |
| I07 | src/gui_qt/pages/cover_maker.py:697 BackgroundPickerDialog._set_icon | QIcon(QPixmap.fromImage(img)) | 包装已存在QPixmap/内建line_icon结果；当前点不读取压缩文件。其上游如外部图已在Qt主表登记。 |
| I08 | src/gui_qt/pages/cover_maker.py:1168 FieldPanel._refresh_color_icon | QIcon(pm) | 包装已存在QPixmap/内建line_icon结果；当前点不读取压缩文件。其上游如外部图已在Qt主表登记。 |
| I09 | src/gui_qt/pages/douyin_emoji_page.py:287 DouyinEmojiPage._apply_thumb | QIcon(pix) | 包装已存在QPixmap/内建line_icon结果；当前点不读取压缩文件。其上游如外部图已在Qt主表登记。 |
| I10 | src/gui_qt/pages/fan_groups_page.py:451 FanGroupsPage._avatar_icon | QIcon(pm.scaled(_AVATAR_SIZE, _AVATAR_SIZE, Qt.KeepAspectRatio, Qt.SmoothTransformation)) | 包装已存在QPixmap/内建line_icon结果；当前点不读取压缩文件。其上游如外部图已在Qt主表登记。 |
| I11 | src/gui_qt/pages/fan_groups_page.py:453 FanGroupsPage._avatar_icon | QIcon() | 空图标；无压缩输入 |
| I12 | src/gui_qt/pages/image_crop.py:1309 ImageCropPage._rebuild_list | QIcon(icon_pm) | 包装已存在QPixmap/内建line_icon结果；当前点不读取压缩文件。其上游如外部图已在Qt主表登记。 |
| I13 | src/gui_qt/pages/image_sorter_folder_panel.py:588 FolderPanel._build_folder_card_icon | QIcon(pixmap) | 包装已存在QPixmap/内建line_icon结果；当前点不读取压缩文件。其上游如外部图已在Qt主表登记。 |
| I14 | src/gui_qt/pages/launcher.py:70 _CardButton._apply_icon_size | QIcon(self._pix.scaled(side, side, Qt.KeepAspectRatio, Qt.SmoothTransformation)) | 包装已存在QPixmap/内建line_icon结果；当前点不读取压缩文件。其上游如外部图已在Qt主表登记。 |
| I15 | src/gui_qt/pages/music_tag.py:314 MusicTagPage._icon | QIcon(path) | 发行资源压缩图：gui_qt/assets/music_tag/<name>.png；菜单/工具栏。isfile后按路径读取，未见独立解码限额；来源为应用资产。 |
| I16 | src/gui_qt/pages/music_tag.py:314 MusicTagPage._icon | QIcon() | 空图标；无压缩输入 |
| I17 | src/gui_qt/pages/quark_download.py:141 QuarkDownloadPage.__init__ | QIcon(line_icon('folder', theme.color('link'), 16)) | 包装已存在QPixmap/内建line_icon结果；当前点不读取压缩文件。其上游如外部图已在Qt主表登记。 |
| I18 | src/gui_qt/pages/quark_download.py:309 QuarkDownloadPage.on_theme_changed | QIcon(line_icon('folder', theme.color('link'), 16)) | 包装已存在QPixmap/内建line_icon结果；当前点不读取压缩文件。其上游如外部图已在Qt主表登记。 |

## Qt 富文本：11 个 HTML 候选

QTextBrowser/QTextDocument可隐式读取本地压缩图片，所以这里只列QImage/QPixmap不足以给出全应用范围结论。

| ID | 源码位置 / 函数 | 分类与接入依据 | 未覆盖 / 排除依据 |
| --- | --- | --- | --- |
| H01 | src/gui_qt/pages/douyin_danmaku.py:146 _img_src | 非展示入口 | 文档字符串或抓取/替换HTML的正则常量；当前语法点不触发Qt/Pillow解码 |
| H02 | src/gui_qt/pages/douyin_danmaku.py:2606 DouyinDanmakuPage._emoji_h | 非展示入口 | 文档字符串或抓取/替换HTML的正则常量；当前语法点不触发Qt/Pillow解码 |
| H03 | src/gui_qt/pages/douyin_danmaku.py:2631 DouyinDanmakuPage._chat_html | 外部压缩图隐式入口：emoji/gift URL→img_cache_download→本地路径→QTextBrowser img；B站/抖音等图床均可能复用 | HTTP整响应timeout8/自动跳转，magic sniff写原图；历史缓存仅非空；无字节/像素/实际format/原生硬截止；缓存映射≤2048不限制图大小 |
| H04 | src/gui_qt/pages/douyin_danmaku.py:2651 DouyinDanmakuPage._gift_html | 外部压缩图隐式入口：emoji/gift URL→img_cache_download→本地路径→QTextBrowser img；B站/抖音等图床均可能复用 | HTTP整响应timeout8/自动跳转，magic sniff写原图；历史缓存仅非空；无字节/像素/实际format/原生硬截止；缓存映射≤2048不限制图大小 |
| H05 | src/gui_qt/tcdoc_image_resources.py:66 show_raster_preview | 已登记RGBA资源引用：tcdoc-preview自定义scheme；RasterTextBrowser只显示addResource的已验证像素 | loadResource对任意scheme返回有效空QImage阻断Qt fallback；不重新解外部压缩图。外部bytes只在image_probe worker，动态行为本次未重跑 |
| H06 | src/music/scrapers/fivesing.py:402 FiveSingScraper._space_info | 非展示入口 | 文档字符串或抓取/替换HTML的正则常量；当前语法点不触发Qt/Pillow解码 |
| H07 | src/platforms/fan_groups.py:251 fetch_qqgroup | 非展示入口 | 文档字符串或抓取/替换HTML的正则常量；当前语法点不触发Qt/Pillow解码 |
| H08 | src/shopping.py:1196 _try_getdesc | 非展示入口 | 文档字符串或抓取/替换HTML的正则常量；当前语法点不触发Qt/Pillow解码 |
| H09 | src/toolbox/asset_content.py:81 md_to_html | 外部压缩图隐式入口：Markdown图片可转file URI或保留data/HTTP；HTML正文也保留img；由asset._ContentBrowser显示 | asset loadResource数据URI已在Q表登记；super可加载file资源；DOCX/XML/HTML容器限额不等于图片codec限额 |
| H10 | src/toolbox/tcdoc/preview_content.py:76 html_for_pages | 已登记RGBA资源引用：tcdoc-preview自定义scheme；RasterTextBrowser只显示addResource的已验证像素 | loadResource对任意scheme返回有效空QImage阻断Qt fallback；不重新解外部压缩图。外部bytes只在image_probe worker，动态行为本次未重跑 |
| H11 | src/toolbox/weibo_comments.py:264 _strip_html | 非展示入口 | 文档字符串或抓取/替换HTML的正则常量；当前语法点不触发Qt/Pillow解码 |

## 第三方隐式读取、平台与动态边界

- 桌面shopping.export_item_xlsx先PILImage.open读取尺寸，随后openpyxl.drawing.image.Image(p)可能再次读取压缩图。WebUI购物导出也把已快照图交给Excel生成链；本次只登记源入口，未审完安装版openpyxl内部实现和全部回调。
- Pillow ImageFont/Qt字体、FFmpeg视频音频解析、HEIF扩展、SVG/浏览器图像codec、Qt插件与操作系统原生库属于原生供应链专项；本矩阵未用图片open点替代这些审查。固定本仓库未发现QMovie/QSvgRenderer/QSvgWidget的显式Python调用，不等于Qt发行包没有这些插件。
- image_sorter.media_info_extractor在模块导入时可register_heif_opener，这会改变同一进程Pillow插件集合。仅后置actual-format白名单不证明HEIF等探测代码永不可达。
- 平台覆盖按已定位的来源登记：B站（表情/商品/封面/评论/投稿）、抖音（商品/表情/礼物/直播封面/回放/评论）、微博（评论及资产图）、淘宝、闲鱼、微信公众号、粉丝群、票务、音乐多平台、QQ/酷狗/酷我/网易/B站登录二维码、本地Wiki/腾讯文档/证书/封面/资产/媒体筛选。未执行任何真实平台请求。
- WebUI发送给浏览器的原图、缩略图和第三方播放/浏览器内解码另受浏览器版本影响；服务端有界HTTP响应不证明客户端codec安全。本轮未自动访问WebUI，也未改其L3–L5。
- AST是明确语法调用枚举，并非完整Python数据流/动态绑定证明；getattr动态调用、第三方内部decode、插件原生代码或由运行时HTML拼接的未识别形式仍可能存在。因此“所有枚举项已登记”与“全软件安全已完成”必须分开。

## 本轮交付与自检

报告、inventory.json、classification.json及source_manifest.json都只在本任务_smoking目录。source_manifest绑定所有654个src Python源文件SHA-256，inventory中每个入口也含其源SHA-256。classification为逐候选的可机读分类，ID与表格一致。全应用完整静态矩阵已交付；所有实际防护/运行验收缺口保留。

自检结果：{"head_at_validation": "86e54147834d7f3a93d6c9036cb8709b67d882d0", "source_files": 654, "pillow": 42, "qt_candidates": 120, "qt_compressed_rows": 40, "qt_excluded_rows": 80, "qicon": 18, "html_candidates": 11, "classified": 191, "unclassified": 0, "duplicate_ids": 0, "changed_sources": [], "dynamic_tests_run": false, "production_mutations": false, "real_data_access": false, "checked_at": "2026-12-02T17:51:00.577938+08:00"}

具体核心授权面与保护区外最小修复建议见 next_scope.md；仅建议，不扩大本轮只读授权。

## 2026-12-03 跟进：冻结矩阵之后的局部接入

本节按当前本地提交和工作区源码补记后续状态，未重新枚举全应用。上文的 654 个源文件、191 个候选、0 未分类/重复及 `changed_sources=[]` 仅绑定 `86e54147834d7f3a93d6c9036cb8709b67d882d0`；旧表的 ID、源码行号、风险描述和自检 JSON 保留冻结含义，不能据此宣称当前工作区已经完成全量扫描或全应用安全验收。本次按用户“本地最新，离线继续”推进，远端本次未验证。

| 后续提交 / 接口 | 实际接入范围 | 仍保留的边界 |
| --- | --- | --- |
| `b3ee4118`：商品本地图与头像预览 | B站小店、抖音小店、淘宝购物、粉丝群的本地图片/头像改用 `gui_qt.safe_image.image_qpixmap`，由既有受控 decoder worker 处理外部压缩图，失败显示占位。 | B站远程封面回退保留；淘宝等远程路径未由该提交修改，不能将本地分支的接入扩张到整个页面。 |
| `7088f2c5`：音乐标签页封面预览 | `MusicTagPage._show_cover` 移除 `QPixmap.loadFromData` 与 Pillow `Image.open`，使用同一 safe helper；失败固定占位，界面尺寸标注为“预览”。 | 只处理封面展示，不改变媒体内嵌图读取、外部封面导入或标签保存契约。 |
| `4e2d40ea`：音乐标签对话框预览 | `CombinedSearchDialog` 与 `CoverSearchDialog` 的网络封面预览接入 safe helper；`PicturesDialog._reload` 不再逐张解码，`_show_current` 只为当前行获取最长边 512 的 worker 预览，并清除上一行图标。 | 避免列表持有全部解码结果；本地新增图片读取与共享 `load_pictures` 的数量/字节契约不由该提交解决。 |
| 本轮 `PicturesDialog._add` → `music.picture_import.import_picture_files` | 新 L3 服务统一执行本地图片批量读取和 worker 全帧校验：已有图片计入 64 张/64 MiB 草稿预算，新图单张 20 MiB，整批累计解码像素 160 MP；原图 bytes 保留，仅整批成功后返回新增草稿。UI 后台调用并提供进度/取消，失败或取消不局部追加。 | 本节只登记当前实现范围；逐接口测试证据与实际通过项以[当前 SEC-14 报告](2026-11-30_sec14-review.md)为准，不以文档静态登记替代验收。服务不写标签或原媒体。 |

仍未完成的读取与闭包如下：

- `MusicTagPage._cover_set` 仍通过无界 `fh.read()` 读取外部封面，不能用 `_show_cover` 受控预览替代导入阶段的数量、字节和读取边界。
- 共享 `music/tags_io.py:load_pictures` 的图片数量和累计压缩字节读取契约未改；它同时被 WebUI 使用，本轮新增本地导入服务不等于已经调整该共享读取链。
- 远程购物分支及其它尚未接入 worker 的显式解码、富文本图片、资源图标和第三方隐式读取链仍须按入口逐项核对与验收。
- 同步本地 I/O、预览等待与自有 worker 收尾不构成端到端硬墙钟证明；完整 GUI、真实平台、全应用、原生组件、实际发行和许可闭包均未因本节关闭。

本节仅静态核对本地提交、调用位置和报告引用，没有启动应用、读取真实媒体/配置/Cookie、请求真实平台或启停用户实例；没有新增动态测试，也没有把旧矩阵自检作为当前源码的重新验证。
