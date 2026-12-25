"""Ошибки источников. Тексты не содержат URL и заголовков, чтобы не утекли ключи."""


class SourceError(Exception):
    def __init__(self, source: str, message: str) -> None:
        super().__init__(f"{source}: {message}")
        self.source = source


class RateLimitedError(SourceError):
    """429: источник просит подождать."""

    def __init__(self, source: str, retry_in_s: float) -> None:
        super().__init__(source, f"лимит запросов, повтор не раньше чем через {retry_in_s:.0f} с")
        self.retry_in_s = retry_in_s


class UnavailableError(SourceError):
    """Сеть, тайм-аут или 5xx после всех повторов."""


class HttpStatusError(SourceError):
    """Ответ, который повторять бессмысленно (4xx, перенаправление)."""

    def __init__(self, source: str, status: int) -> None:
        super().__init__(source, f"HTTP {status}")
        self.status = status


class BadResponseError(SourceError):
    """Ответ не разбирается как JSON или содержит NaN/Infinity."""
