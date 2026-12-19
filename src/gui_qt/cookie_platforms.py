"""Cookie 管理平台清单（轻量常量模块）。

列表是统一管理入口与侧栏状态的单一事实来源；独立于对话框模块，
避免启动时只为读取常量而加载整个账号管理界面。
"""

# (key, 中文名, 支持扫码, 支持浏览器登录)
# 扫码：网易云/B站 原生接口，QQ音乐 走微信扫码换 musickey，
# 酷狗概念版 走概念版登录接口（会话存 config/kugou_lite_session.json，非 Cookie）；
# 酷狗/酷我/5sing/小红书/快手/淘宝 无公开扫码 API，登录页内扫码由「浏览器」入口承载
COOKIE_PLATFORMS = [
    ("bilibili", "B站", True, True),
    ("acfun", "AcFun", False, True),
    ("douyin", "抖音", False, True),
    ("weibo", "微博", False, True),
    ("netease", "网易云（会员下载）", True, False),
    ("netease_playlist", "网易云（歌单创建）", True, False),
    ("qq", "QQ音乐", True, True),
    ("kugou", "酷狗", False, True),
    ("kugou_lite", "酷狗概念版", True, False),
    ("kuwo", "酷我", False, True),
    ("5sing", "5sing", False, True),
    ("xiaohongshu", "小红书", False, True),
    ("kuaishou", "快手", False, True),
    ("taobao", "淘宝", False, True),
    ("xianyu", "闲鱼", False, True),
    ("tcdoc", "腾讯文档", False, True),
    ("qqgroup", "QQ群", False, True),
    ("quark", "夸克网盘", False, True),
    ("baidu", "百度网盘", False, True),
    ("yun139", "移动云盘", False, True),
    ("115", "115网盘", False, True),
]
