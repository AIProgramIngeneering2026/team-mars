"""Интеграционные проверки связи HTTP-запросов, Job и журнала."""

import http.client
import json
import logging
import threading
import time
import uuid
from pathlib import Path

from mars.dispatcher import Dispatcher
from mars.http_api import make_server
from mars.service import JobService
from mars.storage import SQLiteJobs
from mars.tools import BriefSummaryTool, Registry
from mars.transcripts import FixtureTranscriptSource


FIXTURE = Path(__file__).parent / "fixtures" / "transcripts.json"


def parse_events(caplog):
    events = []
    for record in caplog.records:
        if record.name not in ("mars.dispatcher", "mars.http_api"):
            continue
        try:
            events.append(json.loads(record.getMessage()))
        except (TypeError, ValueError):
            continue
    return events


def request(port, method, path, token, payload=None, idempotency_key="key-1"):
    headers = {
        "Authorization": "Bearer " + token,
        "Content-Type": "application/json",
        "Idempotency-Key": idempotency_key,
    }
    raw = json.dumps(payload).encode("utf-8") if payload is not None else None
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        connection.request(method, path, raw, headers)
        response = connection.getresponse()
        return (
            response.status,
            dict(response.getheaders()),
            json.loads(response.read()),
        )
    finally:
        connection.close()


def build_stack(tmp_path, source, token="test-token"):
    jobs = SQLiteJobs(tmp_path / "jobs.sqlite3")
    registry = Registry({"brief": BriefSummaryTool()})
    service = JobService(jobs, registry)
    dispatcher = Dispatcher(jobs, registry, source)
    server = make_server(("127.0.0.1", 0), service, token)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, dispatcher


def stop_stack(server, thread, dispatcher):
    dispatcher.stop()
    server.shutdown()
    server.server_close()
    thread.join(2)


def wait_for_status(port, location, token, expected, timeout=3):
    deadline = time.monotonic() + timeout
    responses = []
    while time.monotonic() < deadline:
        status, headers, body = request(
            port, "GET", location, token, idempotency_key="get"
        )
        responses.append((headers["X-Correlation-ID"], body))
        if body["status"] in expected:
            return responses
        threading.Event().wait(0.01)
    raise AssertionError(f"Job не достигла ожидаемого статуса: {responses}")


def test_post_and_get_have_distinct_correlation_ids_and_share_job_id(
    tmp_path, caplog
):
    token = "test-token"
    source = FixtureTranscriptSource(FIXTURE)
    server, thread, dispatcher = build_stack(tmp_path, source, token)

    try:
        with caplog.at_level(logging.INFO):
            status, headers, created = request(
                server.server_port,
                "POST",
                "/jobs",
                token,
                {
                    "url": "https://youtu.be/abcdefghijk",
                    "operation": "brief",
                },
            )
            assert status == 202
            post_correlation_id = headers["X-Correlation-ID"]
            job_id = created["id"]
            uuid.UUID(post_correlation_id)

            dispatcher.start()
            get_responses = wait_for_status(
                server.server_port,
                "/jobs/" + job_id,
                token,
                {"COMPLETED", "FAILED"},
            )
    finally:
        stop_stack(server, thread, dispatcher)

    get_correlation_ids = [item[0] for item in get_responses]
    assert get_responses[-1][1]["status"] == "COMPLETED"
    assert get_correlation_ids
    for correlation_id in get_correlation_ids:
        uuid.UUID(correlation_id)
        assert correlation_id != post_correlation_id
    assert len(set(get_correlation_ids)) == len(get_correlation_ids)

    events = parse_events(caplog)

    job_events = [
        event for event in events
        if event.get("job_id") == job_id and "outcome" in event
    ]
    assert [event["event"] for event in job_events] == [
        "job_started",
        "job_completed",
    ]
    for event in job_events:
        assert event["job_id"] == job_id
        assert event["correlation_id"] == post_correlation_id

    http_events = [
        event for event in events
        if event.get("event") == "http_request_completed"
        and event.get("job_id") == job_id
    ]
    post_events = [
        event for event in http_events
        if event["method"] == "POST" and event["route"] == "/jobs"
    ]
    get_events = [
        event for event in http_events
        if event["method"] == "GET" and event["route"] == "/jobs/{id}"
    ]

    assert len(post_events) == 1
    assert post_events[0]["correlation_id"] == post_correlation_id
    assert post_events[0]["status"] == 202
    assert [event["correlation_id"] for event in get_events] == get_correlation_ids
    assert all(event["correlation_id"] != post_correlation_id for event in get_events)
    assert all(event["job_id"] == job_id for event in get_events)
    assert all(event["status"] == 200 for event in get_events)


def test_secret_and_user_content_never_reach_log(tmp_path, caplog):
    secret = "ARTIFICIAL_SECRET_P7_2_DO_NOT_LOG_9f3c"
    source_secret = "ARTIFICIAL_SOURCE_SECRET_7c1a"

    class SecretSource:
        def get(self, video_id):
            if video_id == "abcdefghijk":
                return [{"startMs": 0, "text": secret}]
            raise RuntimeError(source_secret)

    server, thread, dispatcher = build_stack(
        tmp_path, SecretSource(), token=secret
    )

    try:
        with caplog.at_level(logging.INFO):
            status, _, first = request(
                server.server_port,
                "POST",
                "/jobs",
                secret,
                {
                    "url": "https://youtu.be/abcdefghijk",
                    "operation": "brief",
                },
                idempotency_key="secret-1",
            )
            assert status == 202

            dispatcher.start()
            wait_for_status(
                server.server_port,
                "/jobs/" + first["id"],
                secret,
                {"COMPLETED", "FAILED"},
            )

            status, _, second = request(
                server.server_port,
                "POST",
                "/jobs",
                secret,
                {
                    "url": "https://youtu.be/lmnopqrstuv",
                    "operation": "brief",
                },
                idempotency_key="secret-2",
            )
            assert status == 202

            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                _, _, current = request(
                    server.server_port,
                    "GET",
                    "/jobs/" + second["id"],
                    secret,
                    idempotency_key="secret-get",
                )
                if current["status"] in ("COMPLETED", "FAILED"):
                    break
                threading.Event().wait(0.01)
            assert current["status"] == "FAILED"
            assert current["error"]["code"] == "ANALYSIS_FAILED"

            # Ошибочные запросы с секретом в неподдерживаемом поле/ключе.
            bad_status, _, _ = request(
                server.server_port,
                "POST",
                "/jobs",
                secret,
                {
                    "url": "https://youtu.be/abcdefghijk",
                    "operation": secret,
                },
                idempotency_key=secret,
            )
            assert bad_status == 422
    finally:
        stop_stack(server, thread, dispatcher)

    assert secret not in caplog.text
    assert source_secret not in caplog.text

    events = parse_events(caplog)
    assert any(event.get("event") == "job_failed" for event in events)
    assert any(event.get("status") == 500 or event.get("event") == "job_failed" for event in events)
