"""Управляемый синхронный анализатор для проверок исполнителя."""

import threading
import time
from collections.abc import Iterable

from lab_checker.analysis import AnalysisContext, make_report
from lab_checker.errors import AnalysisFailure, TransientAnalysisError
from lab_checker.models import AnalysisReport, Finding, Submission


class ControlledAnalyzer:
    """Может ожидать событие, падать для выбранных сдач и выполнять задержку."""

    def __init__(
        self,
        *,
        release: threading.Event | None = None,
        fail_for: Iterable[str] = (),
        transient_for: Iterable[str] = (),
        transient_failures: int = 1,
        delay: float = 0.0,
        notify_at: int | None = None,
        started: threading.Event | None = None,
        analyzer_id: str = "controlled",
    ) -> None:
        self.release = release
        self.fail_for = frozenset(fail_for)
        self.transient_for = frozenset(transient_for)
        self.transient_failures = transient_failures
        self.delay = delay
        self.notify_at = notify_at
        self.started = started
        self.analyzer_id = analyzer_id
        self.analyzer_version = "1.0"
        self._lock = threading.Lock()
        self._active = 0
        self._max_active = 0
        self._calls: list[str] = []
        self._transient_calls: dict[str, int] = {}

    @property
    def active(self) -> int:
        with self._lock:
            return self._active

    @property
    def max_active(self) -> int:
        with self._lock:
            return self._max_active

    @property
    def calls(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._calls)

    def analyze(self, submission: Submission, context: AnalysisContext) -> AnalysisReport:
        with self._lock:
            self._active += 1
            self._calls.append(submission.submission_id)
            transient_calls = self._transient_calls.get(submission.submission_id, 0)
            self._transient_calls[submission.submission_id] = transient_calls + 1
            should_fail_transiently = (
                submission.submission_id in self.transient_for
                and transient_calls < self.transient_failures
            )
            self._max_active = max(self._max_active, self._active)
            if (
                self.started is not None
                and self.notify_at is not None
                and self._active >= self.notify_at
            ):
                self.started.set()
        try:
            if self.delay:
                time.sleep(self.delay)
            if self.release is not None and not self.release.wait(timeout=10):
                raise AnalysisFailure("Управляемый анализатор не был освобождён")
            if should_fail_transiently:
                raise TransientAnalysisError("Запрошен временный отказ тестового адаптера")
            if submission.submission_id in self.fail_for:
                raise AnalysisFailure("Запрошенный отказ тестового адаптера")
            finding = Finding(
                "rubric_feedback",
                None,
                (),
                f"Контролируемый анализ {submission.submission_id} завершён",
            )
            return make_report(
                submission, context, self.analyzer_id, self.analyzer_version, (finding,)
            )
        finally:
            with self._lock:
                self._active -= 1
