"""Собственные исключения пакета rattle."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rattle.http_models import SendResult


class RattleError(Exception):
    """Базовое исключение сервиса."""


class JobServiceError(RattleError):
    """Базовая ошибка управления фоновыми заданиями."""


class JobNotFoundError(JobServiceError):
    """Задание не существует или уже удалено."""


class JobCapacityError(JobServiceError):
    """Все места заняты; завершённые задания тоже занимают место до удаления."""


class JobManagerClosedError(JobServiceError):
    """Менеджер заданий не запущен или уже закрывается."""


class InvalidOpenAPISpecError(RattleError):
    """Ошибка разбора или проверки OpenAPI-схемы."""


class RequestGenerationError(RattleError):
    """Базовая ошибка построения запроса."""


class UnsupportedSchemaError(RequestGenerationError):
    """Генератор не поддерживает эту схему или настройки параметра."""


class NoExampleError(RequestGenerationError):
    """Не найден подходящий базовый пример в поддерживаемом подмножестве."""


class GenerationLimitError(RequestGenerationError):
    """Превышен заданный лимит работы или размера примера."""


class RequestMinimizationError(RattleError):
    """Некорректные данные или нарушение контракта проверки при минимизации."""


class InvalidCrashError(RequestMinimizationError):
    """Исходный результат не содержит поддерживаемого воспроизводимого падения."""


class MinimizationLimitError(RequestMinimizationError):
    """Исходные данные превышают бюджет безопасного копирования."""


class RequestSendingError(RattleError):
    """Базовая ошибка подготовки и выполнения HTTP-запросов."""


class RequestSerializationError(RequestSendingError):
    """Данные запроса нельзя корректно сериализовать."""


class UnsendableRequestError(RequestSerializationError):
    """Вариант не имеет поддерживаемого HTTP-представления."""


class SenderStateError(RequestSendingError):
    """Отправитель используется вне своего контекстного менеджера или после остановки."""


class TargetUnavailableError(RequestSendingError):
    """Серия прервана; последний результат сохранён, следующий вариант не извлекается."""

    def __init__(self, last_result: "SendResult", consecutive_failures: int) -> None:
        self.last_result = last_result
        self.consecutive_failures = consecutive_failures
        super().__init__(
            f"Проверка остановлена после {consecutive_failures} сетевых сбоев "
            "без подтверждения доступности"
        )
