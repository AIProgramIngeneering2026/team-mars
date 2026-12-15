"""Адаптер публичных субтитров YouTube. Детали библиотеки остаются здесь."""
import json
import logging
import math
import socket
import threading
import time
from xml.etree.ElementTree import ParseError
from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException

import requests
from youtube_transcript_api import (
    AgeRestricted,
    CouldNotRetrieveTranscript,
    NoTranscriptFound,
    TranscriptsDisabled,
    VideoUnavailable,
    VideoUnplayable,
    YouTubeDataUnparsable,
    YouTubeTranscriptApi,
)

from .errors import ProcessingError
from .tools import validate_transcript

logger = logging.getLogger(__name__)
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
REQUEST_SECONDS = 10
# Срок одной попытки, число попыток и единый бюджет всей операции.
ATTEMPT_SECONDS = 10
OPERATION_SECONDS = 20
MAX_ATTEMPTS = 2


def _is_read_timeout(error):
    """requests превращает таймаут чтения тела в ConnectionError."""
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if isinstance(error, (TimeoutError, socket.timeout)):
            return True
        if type(error).__name__ == "ReadTimeoutError":
            return True
        error = error.__cause__ or error.__context__
    return False


def _response_socket(response):
    """Возвращает сокет ответа, если библиотека его предоставляет."""
    connection = getattr(getattr(response, "raw", None), "_connection", None)
    sock = getattr(connection, "sock", None)
    if sock is not None:
        return sock
    try:
        return response.raw._fp.fp.raw._sock
    except AttributeError:
        return None


class _DeadlineWatchdog:
    """Прерывает блокирующее чтение, когда истекает срок попытки."""

    def __init__(self, response, deadline):
        self._fired = threading.Event()
        self._timer = threading.Timer(
            max(0, deadline - time.monotonic()),
            self._expire,
            (response,),
        )
        self._timer.daemon = True
        self._timer.start()

    @property
    def fired(self):
        return self._fired.is_set()

    def _expire(self, response):
        self._fired.set()
        sock = _response_socket(response)
        if sock is None:
            return
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def cancel(self):
        self._timer.cancel()


class BoundedSession(requests.Session):
    expect_transcript = False

    def __init__(self, deadline=None, request_seconds=REQUEST_SECONDS):
        super().__init__()
        self._deadline = deadline
        self._request_seconds = request_seconds

    def _remaining(self):
        if self._deadline is None:
            return self._request_seconds
        return self._deadline - time.monotonic()

    def _expired(self, started):
        if self._deadline is not None:
            return time.monotonic() >= self._deadline
        return time.monotonic() - started >= self._request_seconds

    def request(self, method, url, **kwargs):
        remaining = self._remaining()
        if remaining <= 0:
            raise requests.Timeout("Истёк срок получения субтитров")
        timeout = min(remaining, self._request_seconds)
        kwargs["timeout"] = (timeout, timeout)
        kwargs["stream"] = True
        started = time.monotonic()
        with super().request(method, url, **kwargs) as response:
            watchdog = None
            if self._deadline is not None:
                watchdog = _DeadlineWatchdog(response, self._deadline)
            chunks = []
            size = 0
            try:
                for chunk in response.iter_content(chunk_size=65536):
                    size += len(chunk)
                    if size > MAX_RESPONSE_BYTES:
                        raise ProcessingError("TRANSCRIPT_TOO_LARGE", "Ответ источника превышает предел")
                    if self._expired(started):
                        raise requests.Timeout("Истёк срок чтения ответа")
                    chunks.append(chunk)
                if watchdog is not None and watchdog.fired:
                    raise requests.Timeout("Истёк срок чтения ответа")
            except requests.Timeout:
                raise
            except ProcessingError:
                raise
            except Exception as error:
                if ((watchdog is not None and watchdog.fired)
                        or self._expired(started)
                        or _is_read_timeout(error)):
                    raise requests.Timeout("Истёк срок чтения ответа") from error
                raise
            finally:
                if watchdog is not None:
                    watchdog.cancel()
            # Библиотека читает Response.text/json. Сохраняем уже ограниченное тело.
            response._content = b"".join(chunks)
            response._content_consumed = True

            if self.expect_transcript:
            # HTTP-ошибки обрабатывает библиотека YouTube.
                if response.status_code >= 400:
                    return response

            # Проверяем статус успешного ответа.

                if response.status_code != 200:
                    raise ProcessingError(
                        "TRANSCRIPT_INVALID_RESPONSE",
                        "Недопустимый HTTP-статус источника субтитров",
                    )

                # Проверяем обязательный заголовок Content-Type.
                content_type = (
                    response.headers.get("Content-Type", "")
                    .split(";", 1)[0]
                    .strip()
                    .lower()
                )

                if content_type not in (
                    "application/xml",
                    "text/xml",
                ):
                    raise ProcessingError(
                        "TRANSCRIPT_INVALID_RESPONSE",
                        "Некорректный Content-Type источника субтитров",
                    )

                # Проверяем содержимое XML.
                try:
                    root = fromstring(response.text)
                except (ParseError, DefusedXmlException) as error:
                    raise ProcessingError(
                        "TRANSCRIPT_INVALID_RESPONSE",
                        "Некорректный XML источника субтитров",
                    ) from error

                if root.tag != "transcript":
                    raise ProcessingError(
                        "TRANSCRIPT_INVALID_RESPONSE",
                        "Некорректный корневой элемент субтитров",
                    )

            return response


def normalize_transcript(records):
    if not isinstance(records, list) or not records:
        raise ProcessingError("TRANSCRIPT_INVALID_RESPONSE", "Пустые или некорректные субтитры")
    normalized = []
    for record in records:
        if not isinstance(record, dict):
            raise ProcessingError("TRANSCRIPT_INVALID_RESPONSE", "Некорректная реплика")
        start = record.get("start")
        text = record.get("text")
        if (type(start) not in (int, float) or start < 0
                or (type(start) is float and not math.isfinite(start * 1000))
                or not isinstance(text, str) or not text.strip()):
            raise ProcessingError("TRANSCRIPT_INVALID_RESPONSE", "Некорректный таймкод или текст")
        normalized.append({"startMs": round(start * 1000), "text": text.strip()})
    normalized.sort(key=lambda segment: segment["startMs"])
    try:
        validate_transcript(normalized)
    except ProcessingError as error:
        raise ProcessingError("TRANSCRIPT_INVALID_RESPONSE", "Некорректные субтитры") from error
    if len(json.dumps(normalized, ensure_ascii=False).encode("utf-8")) > MAX_RESPONSE_BYTES:
        raise ProcessingError("TRANSCRIPT_TOO_LARGE", "Субтитры превышают предел")
    return normalized


class YouTubeTranscriptSource:
    """Адаптер источника с бюджетом на попытку и на всю операцию."""

    def __init__(
        self,
        attempt_seconds=ATTEMPT_SECONDS,
        operation_seconds=OPERATION_SECONDS,
    ):
        for name, value in (
            ("attempt_seconds", attempt_seconds),
            ("operation_seconds", operation_seconds),
        ):
            if (not isinstance(value, (int, float))
                    or not math.isfinite(value) or value <= 0):
                raise ValueError(f"{name} должен быть положительным числом")
        self.attempt_seconds = float(attempt_seconds)
        self.operation_seconds = float(operation_seconds)

    @staticmethod
    def _check_deadline(deadline):
        if time.monotonic() >= deadline:
            raise requests.Timeout("Истёк срок получения субтитров")

    def get(self, video_id):
        deadline = time.monotonic() + self.operation_seconds
        for attempt in range(MAX_ATTEMPTS):
            if time.monotonic() >= deadline:
                raise ProcessingError("TRANSCRIPT_TIMEOUT", "Источник не ответил вовремя")
            try:
                return self._fetch(video_id, deadline)
            except ProcessingError as error:
                if error.code != "TRANSCRIPT_TIMEOUT" or attempt + 1 >= MAX_ATTEMPTS:
                    raise
                # Не начинаем повтор, если общий бюджет операции уже исчерпан.
                if time.monotonic() >= deadline:
                    raise
        raise ProcessingError("TRANSCRIPT_TIMEOUT", "Источник не ответил вовремя")

    def _fetch(self, video_id, operation_deadline=None):
        started = time.monotonic()
        if operation_deadline is None:
            operation_deadline = started + self.operation_seconds
        attempt_deadline = min(
            operation_deadline,
            started + self.attempt_seconds,
        )
        try:
            with BoundedSession(deadline=attempt_deadline) as session:
                api = YouTubeTranscriptApi(http_client=session)
                transcripts = api.list(video_id)
                self._check_deadline(attempt_deadline)
                try:
                    selected = transcripts.find_transcript(["ru", "en"])
                except NoTranscriptFound:
                    selected = next(iter(transcripts), None)
                    if selected is None:
                        raise ProcessingError("TRANSCRIPT_UNAVAILABLE", "Субтитры недоступны")
                self._check_deadline(attempt_deadline)
                session.expect_transcript = True
                result = normalize_transcript(selected.fetch().to_raw_data())
                self._check_deadline(attempt_deadline)
                return result

        except ProcessingError:
            raise
        except (TranscriptsDisabled, NoTranscriptFound, VideoUnavailable, VideoUnplayable, AgeRestricted) as error:
            raise ProcessingError("TRANSCRIPT_UNAVAILABLE", "Ролик или субтитры недоступны") from error
        except requests.Timeout as error:
            raise ProcessingError("TRANSCRIPT_TIMEOUT", "Источник не ответил вовремя") from error
        except (YouTubeDataUnparsable, ParseError, KeyError, TypeError, ValueError) as error:
            logger.warning("Некорректный ответ источника для %s: %s", video_id, type(error).__name__)
            raise ProcessingError("TRANSCRIPT_INVALID_RESPONSE", "Некорректный ответ источника") from error
        except (CouldNotRetrieveTranscript, requests.RequestException) as error:
            logger.warning("Ошибка источника для %s: %s", video_id, type(error).__name__)
            raise ProcessingError("TRANSCRIPT_SOURCE_ERROR", "Источник субтитров недоступен") from error
