"""Контекст correlation ID для обработки HTTP-запросов и фоновых Job."""

import contextvars
import uuid

_correlation_id = contextvars.ContextVar("correlation_id", default=None)


def new_correlation_id():
    """Создаёт уникальный correlation ID для одного HTTP-запроса."""

    return str(uuid.uuid4())


def get_correlation_id():
    return _correlation_id.get()


def set_correlation_id(value):
    return _correlation_id.set(value)


def reset_correlation_id(token):
    _correlation_id.reset(token)
