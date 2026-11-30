"""Последовательная минимизация через явно переданную функцию отправки."""

from collections.abc import Callable
from dataclasses import replace
from urllib.parse import urlsplit

from rattle._reductions import (
    ReductionLimits,
    reductions,
    request_key,
    snapshot_case,
    snapshot_result,
)
from rattle.exceptions import (
    InvalidCrashError,
    MinimizationLimitError,
    RequestMinimizationError,
    TargetUnavailableError,
)
from rattle.http_models import SendResult, SerializedRequest
from rattle.minimization_models import (
    CrashSignature,
    MinimizationResult,
    MinimizationStep,
    MinimizationStop,
    ReductionOperation,
    crash_signature,
)
from rattle.requests import JSONPath, MutationCase, MutationLocation

Send = Callable[[MutationCase], SendResult]


def _same_case(left: MutationCase, right: MutationCase) -> bool:
    return (
        (left.kind, left.location, left.path) == (right.kind, right.location, right.path)
        and left.request.warnings == right.request.warnings
        and request_key(left.request) == request_key(right.request)
    )


def _target(request: SerializedRequest) -> tuple[str, str, str | None, int, str]:
    """Метод, origin и encoded path без декодирования; query можно сокращать."""
    url = urlsplit(request.url)
    port = url.port if url.port is not None else 443 if url.scheme == "https" else 80
    return request.method, url.scheme.lower(), url.hostname, port, url.path


class RequestMinimizer:
    """Переиспользуемая конфигурация, без собственного клиента или сохранённой сессии.

    send обычно равен sender.send внутри активного with HTTPSender. Вызывающий код
    владеет клиентом, адресом цели, таймаутами и безопасным probe. Повторы изменяющих
    состояние запросов должны быть допустимы для тестового API.
    """

    def __init__(
        self,
        *,
        max_checks: int = 100,
        max_candidates: int = 1000,
        max_nodes: int = 100_000,
        max_depth: int = 64,
        max_data_bytes: int = 1_048_576,
    ) -> None:
        for name, value in (("max_checks", max_checks), ("max_candidates", max_candidates)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"Недопустимый лимит {name}")
        self._max_checks, self._max_candidates = max_checks, max_candidates
        self._limits = ReductionLimits(max_nodes, max_depth, max_data_bytes)

    def minimize(
        self, initial: SendResult, send: Send, *, should_stop: Callable[[], bool] | None = None
    ) -> MinimizationResult:
        """Перепроверяет точный исходный HTTP-запрос, затем жадно сокращает данные.

        max_checks включает перепроверку и все результаты send, в том числе ошибки
        сериализации. Отдельные GET probe в это число не входят; ими управляет HTTPSender.
        max_candidates ограничивает локальную работу, включая дубликаты и сокращения,
        не помещающиеся в бюджет данных. Повторно одинаковые RequestData не проверяются.
        should_stop проверяется между HTTP-проверками; отмена сохраняет уже найденный best.
        """
        signature = crash_signature(initial)
        if signature is None:
            raise InvalidCrashError("Нужен crash с HTTP-снимком и подтверждённым видом падения")
        return _Run(
            self, snapshot_result(initial, self._limits), signature, send, should_stop
        ).run()


class _Run:
    def __init__(
        self,
        config: RequestMinimizer,
        initial: SendResult,
        signature: CrashSignature,
        send: Send,
        should_stop: Callable[[], bool] | None,
    ) -> None:
        self.config, self.original, self.signature, self.send = config, initial, signature, send
        self.should_stop = should_stop if should_stop is not None else lambda: False
        self.steps: list[MinimizationStep] = []
        self.best: SendResult | None = None
        self.aborted = False
        self.candidates = 0

    def _finish(self, reason: MinimizationStop) -> MinimizationResult:
        return MinimizationResult(
            self.original,
            self.signature,
            None if self.best is None else snapshot_result(self.best, self.config._limits),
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
        limits = self.config._limits
        argument = snapshot_case(case, limits)
        try:
            result = self.send(argument)
        except TargetUnavailableError as error:
            result = error.last_result
            self.aborted = True
        # Чужой результат или мутирующий callback не должны портить связь с запросом.
        if not _same_case(snapshot_case(argument, limits), case) or not _same_case(
            snapshot_case(result.case, limits), case
        ):
            raise RequestMinimizationError("send изменил данные или вернул результат другого case")
        recorded = snapshot_result(result, limits)
        accepted = not self.aborted and crash_signature(recorded) == self.signature
        if accepted:
            assert recorded.request is not None and self.original.request is not None
            accepted = _target(recorded.request) == _target(self.original.request)
        if operation == "recheck":
            # SendResult.case хранится отправителем по ссылке и мог быть изменён после send.
            # Не выдаём повтор другого HTTP-запроса за воспроизведение исходного снимка.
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
                try:
                    candidate = snapshot_case(
                        replace(base, request=edit.request), self.config._limits
                    )
                except MinimizationLimitError:
                    # Например, false на один байт длиннее true при строгом бюджете данных.
                    continue
                seen.add(key)
                accepted = self._check(candidate, edit.operation, edit.location, edit.path)
                if self.aborted:
                    return self._finish("target_unavailable")
                if self.should_stop():
                    return self._finish("cancelled")
                if accepted:
                    break  # С новой базой заново пробуем и структурные сокращения.
            else:
                return self._finish("cancelled" if self.should_stop() else "completed")
