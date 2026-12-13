"""Ограниченная политика повторов временных ошибок."""

import math
import random
from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 3
    backoff: float = 0.1
    jitter: float = 0.1

    def __post_init__(self) -> None:
        if type(self.max_attempts) is not int or self.max_attempts < 1:
            raise ValueError("max_attempts должен быть положительным int")
        if not math.isfinite(self.backoff) or self.backoff < 0:
            raise ValueError("backoff должен быть конечным неотрицательным числом")
        if not math.isfinite(self.jitter) or self.jitter < 0:
            raise ValueError("jitter должен быть конечным неотрицательным числом")

    def delay(
        self, failed_attempt: int, random_source: Callable[[], float] = random.random
    ) -> float:
        """Возвращает экспоненциальную задержку после указанной попытки."""
        if type(failed_attempt) is not int or failed_attempt < 1:
            raise ValueError("Номер завершившейся попытки должен быть положительным int")
        sample = random_source()
        if not math.isfinite(sample) or not 0 <= sample <= 1:
            raise ValueError("Генератор jitter должен возвращать конечное число от 0 до 1")
        jitter = self.jitter * sample
        try:
            delay = math.ldexp(self.backoff, failed_attempt - 1)
        except OverflowError:
            delay = math.inf
        return min(60.0, delay + jitter)
