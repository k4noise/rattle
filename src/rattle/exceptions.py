from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rattle.http_models import SendResult


class RattleError(Exception):
    """Базовое исключение сервиса"""


class JobServiceError(RattleError):
    """Базовая ошибка управления фоновыми заданиями"""


class JobNotFoundError(JobServiceError):
    """Задание не существует или уже удалено"""


class JobCapacityError(JobServiceError):
    """Нет свободных мест; завершённые задания занимают место, пока их не удалят"""


class JobManagerClosedError(JobServiceError):
    """Менеджер заданий не запущен или уже закрывается"""


class InvalidOpenAPISpecError(RattleError):
    """Ошибка разбора или проверки OpenAPI-схемы"""


class RequestGenerationError(RattleError):
    """Базовая ошибка построения запроса"""


class UnsupportedSchemaError(RequestGenerationError):
    """Схема или параметр не поддерживаются генератором"""


class NoExampleError(RequestGenerationError):
    """Не удалось построить базовый пример"""


class GenerationLimitError(RequestGenerationError):
    """Превышен лимит генерации"""


class RequestMinimizationError(RattleError):
    """Базовая ошибка минимизации"""


class InvalidCrashError(RequestMinimizationError):
    """Результат не является воспроизводимым падением"""


class RequestSendingError(RattleError):
    """Базовая ошибка отправки запросов"""


class RequestSerializationError(RequestSendingError):
    """Запрос не удалось сериализовать"""


class UnsendableRequestError(RequestSerializationError):
    """Запрос нельзя отправить по HTTP"""


class SenderStateError(RequestSendingError):
    """Отправитель используется вне `with` или после закрытия"""


class TargetUnavailableError(RequestSendingError):
    """Цель недоступна; последний результат хранится в `last_result`"""

    def __init__(self, last_result: "SendResult", consecutive_failures: int) -> None:
        self.last_result = last_result
        self.consecutive_failures = consecutive_failures
        super().__init__(
            f"Проверка остановлена после {consecutive_failures} сетевых сбоев "
            "без подтверждения доступности"
        )
