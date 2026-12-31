class TelegramError(RuntimeError):
    def __init__(self, detail, status=503, retry_after=None):
        super().__init__(detail)
        self.status = status
        self.retry_after = (retry_after or 1) if status == 429 else retry_after


class SourceUnavailable(TelegramError):
    """The peer is unavailable, independently of the account or the requested attachment."""

    def __init__(self, status=403):
        super().__init__("Источник Telegram недоступен.", status)
