"""Qt-free comment batch with explicit partial and cancellation state.

The list contract keeps existing filtering and export consumers compatible.
Warnings contain fixed, public adapter messages rather than response bodies.
"""


class FetchResult(list):
    def __init__(self, iterable=(), *, warnings=(), cancelled=False):
        super().__init__(iterable)
        self.warnings = []
        self.cancelled = bool(cancelled)
        for message in warnings:
            self.mark_partial(message)

    @property
    def complete(self):
        return not self.cancelled and not self.warnings

    def mark_partial(self, message):
        if not isinstance(message, str):
            raise TypeError("评论抓取提示必须为文本")
        message = message.strip()
        if message and message not in self.warnings:
            self.warnings.append(message)
