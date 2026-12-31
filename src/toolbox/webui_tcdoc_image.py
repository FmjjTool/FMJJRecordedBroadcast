"""兼容旧网页地址。宣传图只随新增活动提交，不能给已有记录追加。"""

_REASON = '已有活动不允许追加宣传图。新活动可在桌面中间层校对并随行上传宣传图。'


def status():
    return {'allowed': False, 'note': _REASON, 'refresh': {'allowed': False, 'message': _REASON}}


def preview(days=365, query='', limit=200):
    return {**status(), 'items': [], 'total': 0}


def apply(keys, days=365, confirmed=False):
    raise ValueError(_REASON)
