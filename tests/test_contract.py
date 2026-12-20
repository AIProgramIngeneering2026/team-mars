"""Контрактные и регрессионные тесты внешней интеграции"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from types import SimpleNamespace
import time

import pytest
from youtube_transcript_api._transcripts import Transcript

from mars.dispatcher import Dispatcher
from mars.service import JobService
from mars.storage import SQLiteJobs
from mars.tools import BriefSummaryTool, Registry
from mars.youtube import YouTubeTranscriptSource


VIDEO_ID = "abcdefghijk"

VALID_XML = (
    b'<transcript>'
    b'<text start="0" dur="1">Hello world.</text>'
    b'</transcript>'
)

INVALID_XML = (
    b'<error>'
    b'<text start="0" dur="1">Provider error.</text>'
    b'</error>'
)


def run_job(
    tmp_path,
    monkeypatch,
    body,
    status_code=200,
    content_type="application/xml",
    *,
    attempt_seconds=None,
    operation_seconds=None,
    responder=None,
    prepare_api=None,
    stats=None,
):
    """Выполнение Job через локальный HTTP fake-сервис."""

    stats = {} if stats is None else stats
    stats.setdefault("requests", 0)
    stats.setdefault("paths", [])
    stats_lock = Lock()
    stop = Event()

    def default_responder(handler, _stop):
        handler.send_response(status_code)
        if content_type is not None:
            handler.send_header("Content-Type", content_type)
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)

    handle_request = responder or default_responder

    class FakeHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            with stats_lock:
                stats["requests"] += 1
                stats["paths"].append(self.path)
            try:
                handle_request(self, stop)
            except OSError:
                # Клиент мог закрыть соединение после собственного таймаута.
                pass

        def log_message(self, format, *args):
            pass

    with ThreadingHTTPServer(
        ("127.0.0.1", 0), FakeHandler
    ) as server:
        thread = Thread(
            target=server.serve_forever,
            daemon=True,
        )
        thread.start()

        try:
            url = (
                f"http://127.0.0.1:"
                f"{server.server_port}/transcript"
            )

            def default_api(http_client, video_id, endpoint):
                transcript = Transcript(
                    http_client,
                    video_id,
                    endpoint,
                    "English",
                    "en",
                    False,
                    [],
                )

                return SimpleNamespace(
                    list=lambda video_id: SimpleNamespace(
                        find_transcript=lambda languages: transcript
                    )
                )

            api_factory = prepare_api or default_api

            def fake_api(http_client):
                http_client.trust_env = False
                return api_factory(http_client, VIDEO_ID, url)

            monkeypatch.setattr(
                "mars.youtube.YouTubeTranscriptApi",
                fake_api,
            )

            jobs = SQLiteJobs(tmp_path / "jobs.sqlite3")

            registry = Registry({
                "brief": BriefSummaryTool(),
            })

            service = JobService(jobs, registry)

            source_options = {}
            if attempt_seconds is not None:
                source_options["attempt_seconds"] = attempt_seconds
            if operation_seconds is not None:
                source_options["operation_seconds"] = operation_seconds

            dispatcher = Dispatcher(
                jobs,
                registry,
                YouTubeTranscriptSource(**source_options),
            )

            status, created = service.create(
                "test-client",
                "p6-key",
                {
                    "url": f"https://youtu.be/{VIDEO_ID}",
                    "operation": "brief",
                },
            )

            assert status == 202
            run_started = time.monotonic()
            assert dispatcher.run_once() is True
            stats["run_seconds"] = time.monotonic() - run_started

            return service.get(
                "test-client",
                created["id"],
            )

        finally:
            # Освобождаем обработчики, которые ждут или медленно пишут ответ.
            stop.set()
            server.shutdown()
            thread.join(timeout=3)


def test_job_with_valid_xml_completes(
    tmp_path, monkeypatch
):
    """Корректный XML приводит к успешному выполнению Job."""

    job = run_job(tmp_path, monkeypatch, VALID_XML)

    assert job["status"] == "COMPLETED"
    assert job["result"]["points"] == ["Hello world."]


def test_job_with_invalid_xml_root_fails(
    tmp_path, monkeypatch
):
    """Документ ошибки не должен приниматься за субтитры."""

    job = run_job(tmp_path, monkeypatch, INVALID_XML)

    assert job["status"] == "FAILED"
    assert job["error"]["code"] == "TRANSCRIPT_INVALID_RESPONSE"
    assert "result" not in job


@pytest.mark.parametrize(
    "status_code, content_type, expected_error",
    [
        (200, "text/html", "TRANSCRIPT_INVALID_RESPONSE"),
        (200, None, "TRANSCRIPT_INVALID_RESPONSE"),
        (206, "application/xml", "TRANSCRIPT_INVALID_RESPONSE"),
        (503, "application/xml", "TRANSCRIPT_SOURCE_ERROR"),
        (429, "application/xml", "TRANSCRIPT_SOURCE_ERROR"),
    ],
)
def test_job_with_invalid_http_contract_fails(
    tmp_path,
    monkeypatch,
    status_code,
    content_type,
    expected_error,
):
    """Нарушение HTTP-контракта отклоняется даже при корректном XML."""

    job = run_job(
        tmp_path,
        monkeypatch,
        VALID_XML,
        status_code=status_code,
        content_type=content_type,
    )

    assert job["status"] == "FAILED"
    assert job["error"]["code"] == expected_error
    assert "result" not in job


@pytest.mark.parametrize(
    "content_type",
    [
        "application/xml",
        "text/xml",
        "application/xml; charset=utf-8",
    ],
)
def test_job_with_supported_content_type_completes(
    tmp_path,
    monkeypatch,
    content_type,
):
    """Допустимые XML Content-Type не мешают обработке."""

    job = run_job(
        tmp_path,
        monkeypatch,
        VALID_XML,
        content_type=content_type,
    )

    assert job["status"] == "COMPLETED"
    assert job["result"]["points"] == ["Hello world."]


SLOW_BODY = b"x" * (65536 * 8)


def test_job_retries_after_transient_timeout_and_completes(
    tmp_path,
    monkeypatch,
):
    """После таймаута первой попытки успешный повтор завершает Job."""

    stats = {}

    def timeout_then_success(handler, stop):
        if stats["requests"] == 1:
            stop.wait(5)
            return
        handler.send_response(200)
        handler.send_header("Content-Type", "application/xml")
        handler.send_header("Content-Length", str(len(VALID_XML)))
        handler.end_headers()
        handler.wfile.write(VALID_XML)

    job = run_job(
        tmp_path,
        monkeypatch,
        VALID_XML,
        responder=timeout_then_success,
        attempt_seconds=0.25,
        operation_seconds=1.0,
        stats=stats,
    )

    assert job["status"] == "COMPLETED"
    assert job["result"]["points"] == ["Hello world."]
    assert stats["requests"] == 2
    assert stats["run_seconds"] < 1.0


def test_job_times_out_when_server_does_not_respond(
    tmp_path,
    monkeypatch,
):
    """Соединение установлено, но ответ не приходит в срок попытки."""

    stats = {}

    def no_response(_handler, stop):
        stop.wait(5)

    job = run_job(
        tmp_path,
        monkeypatch,
        VALID_XML,
        responder=no_response,
        attempt_seconds=0.3,
        operation_seconds=0.6,
        stats=stats,
    )

    assert job["status"] == "FAILED"
    assert job["error"]["code"] == "TRANSCRIPT_TIMEOUT"
    assert "result" not in job
    assert stats["requests"] == 2
    assert stats["run_seconds"] < 1.5


def test_job_times_out_while_slow_body_is_read(
    tmp_path,
    monkeypatch,
):
    """Чтение тела ограничено абсолютным временем попытки."""

    stats = {}

    def slow_body(handler, stop):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/xml")
        handler.send_header("Content-Length", str(len(SLOW_BODY)))
        handler.end_headers()
        for offset in range(0, len(SLOW_BODY), 65536):
            if stop.wait(0.08):
                return
            handler.wfile.write(SLOW_BODY[offset:offset + 65536])
            handler.wfile.flush()

    job = run_job(
        tmp_path,
        monkeypatch,
        VALID_XML,
        responder=slow_body,
        attempt_seconds=0.35,
        operation_seconds=2.0,
        stats=stats,
    )

    assert job["status"] == "FAILED"
    assert job["error"]["code"] == "TRANSCRIPT_TIMEOUT"
    assert "result" not in job
    assert stats["requests"] == 2
    assert stats["run_seconds"] < 2.0


def test_job_times_out_when_body_stalls_after_headers(
    tmp_path,
    monkeypatch,
):
    """Таймаут чтения тела не превращается в ошибку источника."""

    stats = {}

    def stalled_body(handler, stop):
        handler.send_response(200)
        handler.send_header("Content-Type", "application/xml")
        handler.send_header("Content-Length", str(len(SLOW_BODY)))
        handler.end_headers()
        stop.wait(5)

    job = run_job(
        tmp_path,
        monkeypatch,
        VALID_XML,
        responder=stalled_body,
        attempt_seconds=0.3,
        operation_seconds=1.0,
        stats=stats,
    )

    assert job["status"] == "FAILED"
    assert job["error"]["code"] == "TRANSCRIPT_TIMEOUT"
    assert "result" not in job
    assert stats["requests"] == 2
    assert stats["run_seconds"] < 1.5


def test_job_operation_deadline_covers_multiple_network_actions(
    tmp_path,
    monkeypatch,
):
    """Несколько сетевых действий делят единый бюджет операции."""

    stats = {}

    def respond(handler, stop):
        if handler.path == "/fast":
            handler.send_response(200)
            handler.send_header("Content-Length", "2")
            handler.end_headers()
            handler.wfile.write(b"ok")
            return
        stop.wait(5)

    def prepare_api(http_client, video_id, endpoint):
        fast_url = endpoint.rsplit("/", 1)[0] + "/fast"
        transcript = Transcript(
            http_client,
            video_id,
            endpoint,
            "English",
            "en",
            False,
            [],
        )

        def list_transcripts(video_id):
            # Первое сетевое действие: получение списка субтитров.
            http_client.get(fast_url)
            return SimpleNamespace(
                find_transcript=lambda languages: transcript
            )

        return SimpleNamespace(list=list_transcripts)

    job = run_job(
        tmp_path,
        monkeypatch,
        VALID_XML,
        responder=respond,
        prepare_api=prepare_api,
        attempt_seconds=2.0,
        operation_seconds=0.5,
        stats=stats,
    )

    assert job["status"] == "FAILED"
    assert job["error"]["code"] == "TRANSCRIPT_TIMEOUT"
    assert "result" not in job
    assert stats["paths"] == ["/fast", "/transcript"]
    assert stats["run_seconds"] < 1.2


def test_job_second_attempt_is_bounded_by_operation_deadline(
    tmp_path,
    monkeypatch,
):
    """Повтор ограничен остатком общего бюджета, а не полным сроком попытки."""

    stats = {}

    def no_response(_handler, stop):
        stop.wait(5)

    job = run_job(
        tmp_path,
        monkeypatch,
        VALID_XML,
        responder=no_response,
        attempt_seconds=0.4,
        operation_seconds=0.5,
        stats=stats,
    )

    assert job["status"] == "FAILED"
    assert job["error"]["code"] == "TRANSCRIPT_TIMEOUT"
    assert "result" not in job
    assert stats["requests"] == 2
    assert stats["run_seconds"] < 0.75


def test_job_does_not_retry_after_operation_deadline(
    tmp_path,
    monkeypatch,
):
    """Повтор не начинается, если общий бюджет операции исчерпан."""

    stats = {}

    def no_response(_handler, stop):
        stop.wait(5)

    job = run_job(
        tmp_path,
        monkeypatch,
        VALID_XML,
        responder=no_response,
        attempt_seconds=1.0,
        operation_seconds=0.25,
        stats=stats,
    )

    assert job["status"] == "FAILED"
    assert job["error"]["code"] == "TRANSCRIPT_TIMEOUT"
    assert "result" not in job
    assert stats["requests"] == 1
    assert stats["run_seconds"] < 1.0
# Практика 7.6 — диагностика отказа внешней зависимости


def test_p7_external_failure_diagnostics(tmp_path, monkeypatch, caplog):
    """Воспроизводимый отказ HTTP API и диагностика по журналу."""

    import json
    import logging

    stats = {}

    with caplog.at_level(logging.INFO, logger="mars.dispatcher"):
        job = run_job(
            tmp_path,
            monkeypatch,
            body=b"Service Unavailable",
            status_code=503,
            content_type="text/plain",
            stats=stats,
        )

    events = [
        json.loads(record.getMessage())
        for record in caplog.records
        if record.name == "mars.dispatcher"
    ]

    # Проверяем фактический исход Job.
    assert job["status"] == "FAILED"
    assert job["error"]["code"].startswith("TRANSCRIPT_")

    # Подтверждаем обращение к локальному HTTP fake.
    assert stats["requests"] >= 1

    # Проверяем последовательность событий.
    assert [event["event"] for event in events] == [
        "job_started",
        "job_failed",
    ]

    started, failed = events

    # Оба события относятся к одной Job.
    assert started["job_id"] == job["id"]
    assert failed["job_id"] == job["id"]

    assert started["operation"] == "brief"
    assert failed["operation"] == "brief"

    assert started["outcome"] == "STARTED"
    assert failed["outcome"] == "FAILED"

    # Код ошибки в журнале соответствует состоянию Job.
    assert failed["error_code"] == job["error"]["code"]

    # Безопасный диагностический вывод.
    print("\n--- P7.6: JOB EVENTS ---")

    for event in events:
        print(json.dumps(event, ensure_ascii=False))

    print("\n--- P7.6: RESULT ---")
    print(json.dumps({
        "fake_http_status": 503,
        "requests": stats["requests"],
        "job_id": job["id"],
        "job_status": job["status"],
        "error_code": job["error"]["code"],
    }, ensure_ascii=False))
