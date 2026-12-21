"""Структурированные события выполнения Job."""

import json
import logging
import re
from datetime import datetime, timezone


def safe_field(field):
    """Разрешаем только известные диагностические поля."""

    if not isinstance(field, str):
        return None

    if field in {"operation", "video_id", "transcript", "result"}:
        return field

    if re.fullmatch(
        r"transcript\[\d{1,8}\]\.(text|startMs|endMs)",
        field,
    ):
        return field

    return None


def log_job_event(
    logger,
    level,
    event,
    job,
    outcome,
    *,
    error_code=None,
    diagnostic_code=None,
    field=None,
    target_status=None,
):
    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "event": event,
        "job_id": job.id,
        "operation": job.operation,
        "outcome": outcome,
    }

    correlation_id = getattr(job, "correlation_id", None)

    if correlation_id is not None:
        record["correlation_id"] = correlation_id

    if error_code is not None:
        record["error_code"] = error_code

    if diagnostic_code is not None:
        record["diagnostic_code"] = diagnostic_code

    diagnostic_field = safe_field(field)

    if diagnostic_field is not None:
        record["field"] = diagnostic_field

    if target_status is not None:
        record["target_status"] = target_status

    logger.log(
        getattr(__import__("logging"), level),
        json.dumps(record, ensure_ascii=False),
    )


def log_http_event(
    logger,
    level,
    event,
    correlation_id,
    *,
    method,
    route,
    status,
    job_id=None,
):
    """Пишет безопасное событие HTTP-запроса без заголовков и тела."""

    record = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "level": level,
        "event": event,
        "correlation_id": correlation_id,
        "method": method,
        "route": route,
        "status": status,
    }

    if job_id is not None:
        record["job_id"] = job_id

    logger.log(
        getattr(__import__("logging"), level),
        json.dumps(record, ensure_ascii=False),
    )