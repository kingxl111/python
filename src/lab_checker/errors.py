"""Доменные ошибки. Коды ответов внешних интерфейсов здесь не определяются."""

from typing import Literal

ErrorCode = Literal["invalid_json", "schema_error", "unsupported_version", "conflict"]


class SubmissionError(Exception):
    def __init__(self, code: ErrorCode, field: str, message: str) -> None:
        super().__init__(message)
        self.code: ErrorCode = code
        self.field = field
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"code": self.code, "field": self.field, "message": self.message}


class AnalysisFailure(Exception):
    """Постоянная ошибка анализа либо нарушение контракта отчёта."""

    def __init__(self, message: str, *, error_code: str = "analysis_error") -> None:
        super().__init__(message)
        self.error_code = error_code


class TransientAnalysisError(AnalysisFailure):
    """Временная ошибка, для которой разрешён ограниченный повтор."""

    def __init__(self, message: str, *, error_code: str = "transient_error") -> None:
        super().__init__(message, error_code=error_code)


class ConfigurationError(Exception):
    """Конфигурация приложения некорректна; обнаруживается до обработки данных."""


class QueueOverflow(Exception):
    """Очередь заполнена; задание не принято, сдача остаётся сохранённой."""


class ServiceUnavailable(Exception):
    """Исполнитель или зависимость временно не готовы принимать запросы."""


class ObjectNotFound(Exception):
    """Запрошенный объект отсутствует."""


class AccessDenied(Exception):
    """Пользователь не имеет доступа к существующему объекту."""
