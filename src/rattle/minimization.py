from collections.abc import Callable
from dataclasses import replace

from rattle._reductions import reductions, request_key
from rattle.crash_grouping import CrashKey, crash_key
from rattle.exceptions import InvalidCrashError, RequestMinimizationError, TargetUnavailableError
from rattle.http_models import SendResult
from rattle.minimization_models import (
    MinimizationResult,
    MinimizationStep,
    MinimizationStop,
    ReductionOperation,
)
from rattle.requests import JSONPath, MutationCase, MutationLocation

Send = Callable[[MutationCase], SendResult]


class RequestMinimizer:
    """Минимизатор запросов без HTTP-клиента"""

    def __init__(self, *, max_checks: int = 100, max_candidates: int = 1000) -> None:
        for name, value in (("max_checks", max_checks), ("max_candidates", max_candidates)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"Недопустимый лимит {name}")
        self._max_checks, self._max_candidates = max_checks, max_candidates

    def minimize(
        self, initial: SendResult, send: Send, *, should_stop: Callable[[], bool] | None = None
    ) -> MinimizationResult:
        """Повторяет исходный запрос, затем жадно сокращает его, пока падение сохраняется"""
        key = crash_key(initial)
        if key is None:
            raise InvalidCrashError("Нужно подтверждённое падение с HTTP-запросом и ответом")
        return _Run(self, initial, key, send, should_stop).run()


class _Run:
    def __init__(
        self,
        config: RequestMinimizer,
        initial: SendResult,
        key: CrashKey,
        send: Send,
        should_stop: Callable[[], bool] | None,
    ) -> None:
        self.config, self.original, self.key, self.send = config, initial, key, send
        self.should_stop = should_stop if should_stop is not None else lambda: False
        self.steps: list[MinimizationStep] = []
        self.best: SendResult | None = None
        self.aborted = False
        self.candidates = 0

    def _finish(self, reason: MinimizationStop) -> MinimizationResult:
        return MinimizationResult(
            self.original,
            self.key.signature,
            self.best,
            tuple(self.steps),
            reason,
        )

    def _check(
        self,
        case: MutationCase,
        operation: ReductionOperation,
        location: MutationLocation | None = None,
        path: JSONPath = (),
    ) -> bool:
        try:
            recorded = self.send(case)
        except TargetUnavailableError as error:
            recorded = error.last_result
            self.aborted = True
        if recorded.case != case:
            raise RequestMinimizationError("send вернул чужой результат")
        accepted = not self.aborted and crash_key(recorded) == self.key
        if operation == "recheck":
            accepted = accepted and recorded.request == self.original.request
        self.steps.append(MinimizationStep(operation, recorded, accepted, location, path))
        if accepted:
            self.best = recorded
        return accepted

    def run(self) -> MinimizationResult:
        if self.should_stop():
            return self._finish("cancelled")
        reproduced = self._check(self.original.case, "recheck")
        if self.aborted:
            return self._finish("target_unavailable")
        if self.should_stop():
            return self._finish("cancelled")
        if not reproduced:
            return self._finish("not_reproduced")
        seen = {request_key(self.original.case.request)}
        while True:
            assert self.best is not None
            base = self.best.case
            for edit in reductions(base.request):
                if self.should_stop():
                    return self._finish("cancelled")
                if self.candidates >= self.config._max_candidates:
                    return self._finish("candidate_limit")
                self.candidates += 1
                key = request_key(edit.request)
                if key in seen:
                    continue
                if len(self.steps) >= self.config._max_checks:
                    return self._finish("check_limit")
                seen.add(key)
                candidate = replace(base, request=edit.request)
                accepted = self._check(candidate, edit.operation, edit.location, edit.path)
                if self.aborted:
                    return self._finish("target_unavailable")
                if self.should_stop():
                    return self._finish("cancelled")
                if accepted:
                    break
            else:
                return self._finish("cancelled" if self.should_stop() else "completed")
