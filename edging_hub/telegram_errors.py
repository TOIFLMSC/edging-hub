class TelegramError(RuntimeError):
    def __init__(self, detail, status=503, retry_after=None):
        super().__init__(detail)
        self.status = status
        self.retry_after = retry_after
