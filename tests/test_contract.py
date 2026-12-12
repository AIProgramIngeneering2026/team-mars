"""Контрактные и регрессионные тесты внешней интеграции"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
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
            ):
    """Выполнение Job через локальный HTTP fake-сервис."""

    class FakeHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(status_code)
            if content_type is not None:
                self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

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

            def fake_api(http_client):
                http_client.trust_env = False

                transcript = Transcript(
                    http_client,
                    VIDEO_ID,
                    url,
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

            monkeypatch.setattr(
                "mars.youtube.YouTubeTranscriptApi",
                fake_api,
            )

            jobs = SQLiteJobs(tmp_path / "jobs.sqlite3")

            registry = Registry({
                "brief": BriefSummaryTool(),
            })

            service = JobService(jobs, registry)

            dispatcher = Dispatcher(
                jobs,
                registry,
                YouTubeTranscriptSource(),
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
            assert dispatcher.run_once() is True

            return service.get(
                "test-client",
                created["id"],
            )

        finally:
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