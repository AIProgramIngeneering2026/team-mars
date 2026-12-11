"""Проверки Dispatcher без HTTP и SQLite (Практика 3)."""

import logging
from types import SimpleNamespace
from unittest.mock import Mock

from mars.dispatcher import Dispatcher
from mars.errors import ProcessingError
from mars.tools import BriefSummaryTool, Registry


def build_dispatcher(operation="brief", transcript=None, tools=None, tool_runner=None):
    """Заменяем хранилище и источник простыми объектами для проверки ядра."""
    jobs = Mock()
    jobs.claim.return_value = (
        SimpleNamespace(id="job-1", video_id="abcdefghijk", operation=operation),
        "lease-token",
    )
    jobs.transition.return_value = True

    source = Mock()
    source.get.return_value = (
        [{"startMs": 0, "text": "Тестовый текст."}]
        if transcript is None
        else transcript
    )
    registry = Registry(
        {"brief": BriefSummaryTool()} if tools is None else tools
    )
    return Dispatcher(jobs, registry, source, tool_runner=tool_runner), jobs, source


def transition_statuses(jobs):
    return [call.args[2] for call in jobs.transition.call_args_list]


def test_successful_tool_completes_job():
    dispatcher, jobs, _ = build_dispatcher()

    assert dispatcher.run_once() is True
    assert transition_statuses(jobs) == ["ANALYZING", "COMPLETED"]

    completed = jobs.transition.call_args_list[-1]
    assert completed.kwargs["result"]["points"]
    assert completed.kwargs["source_starts"] == {0}


def test_invalid_tool_input_logs_field_but_does_not_expose_it(caplog):
    dispatcher, jobs, _ = build_dispatcher(
        transcript=[{"startMs": 0, "text": "   "}]
    )

    with caplog.at_level(logging.WARNING, logger="mars.dispatcher"):
        assert dispatcher.run_once() is True

    assert transition_statuses(jobs) == ["ANALYZING", "FAILED"]
    assert "INVALID_TRANSCRIPT" in caplog.text
    assert "field=transcript[0].text" in caplog.text

    public_error = jobs.transition.call_args_list[-1].kwargs["error"]
    assert public_error == {
        "code": "ANALYSIS_FAILED",
        "message": "Не удалось выполнить анализ",
    }
    assert "field" not in public_error


def test_unknown_operation_fails_with_explicit_diagnostic(caplog):
    dispatcher, jobs, _ = build_dispatcher(operation="unknown")

    with caplog.at_level(logging.WARNING, logger="mars.dispatcher"):
        assert dispatcher.run_once() is True

    assert transition_statuses(jobs) == ["ANALYZING", "FAILED"]
    assert "UNKNOWN_OPERATION" in caplog.text
    assert "field=operation" in caplog.text
    assert jobs.transition.call_args_list[-1].kwargs["error"]["code"] == "ANALYSIS_FAILED"


def test_unexpected_tool_exception_fails_safely(caplog):
    class BrokenTool:
        def run(self, transcript):
            raise RuntimeError("internal-secret")

    dispatcher, jobs, _ = build_dispatcher(tools={"brief": BrokenTool()})

    with caplog.at_level(logging.ERROR, logger="mars.dispatcher"):
        assert dispatcher.run_once() is True

    assert transition_statuses(jobs) == ["ANALYZING", "FAILED"]
    public_error = jobs.transition.call_args_list[-1].kwargs["error"]
    assert public_error["code"] == "ANALYSIS_FAILED"
    assert "internal-secret" not in str(public_error)


def test_no_job_returns_false():
    dispatcher, jobs, source = build_dispatcher()
    jobs.claim.return_value = None

    assert dispatcher.run_once() is False
    jobs.transition.assert_not_called()
    source.get.assert_not_called()


def test_cancelled_job_is_not_sent_to_tool():
    class SpyTool:
        def __init__(self):
            self.run = Mock()

    tool = SpyTool()
    dispatcher, jobs, _ = build_dispatcher(tools={"brief": tool})
    jobs.transition.return_value = False  # переход в ANALYZING отклонён

    assert dispatcher.run_once() is True
    assert transition_statuses(jobs) == ["ANALYZING"]
    tool.run.assert_not_called()


def test_run_once_with_source_transcript_passes_same_data_to_tool():
    transcript = [
        {"startMs": 1250, "text": "Первый входной тезис."},
        {"startMs": 2500, "text": "Второй входной тезис."},
    ]
    tool = Mock()
    tool.run.return_value = {"points": ["Результат Tool."]}
    dispatcher, jobs, source = build_dispatcher(
        transcript=transcript,
        tools={"brief": tool},
    )

    assert dispatcher.run_once() is True

    source.get.assert_called_once_with("abcdefghijk")
    tool.run.assert_called_once_with(transcript)
    assert tool.run.call_args.args[0] is transcript
    jobs.maintain.assert_called_once_with()


def test_run_once_with_source_processing_error_fails_job_without_result_or_tool_call():
    tool = Mock()
    dispatcher, jobs, source = build_dispatcher(tools={"brief": tool})
    source.get.side_effect = ProcessingError(
        "TRANSCRIPT_UNAVAILABLE",
        "Субтитры недоступны",
        field="video_id",
    )

    assert dispatcher.run_once() is True

    assert transition_statuses(jobs) == ["FAILED"]
    tool.run.assert_not_called()
    failure = jobs.transition.call_args_list[-1]
    assert failure.kwargs["error"] == {
        "code": "TRANSCRIPT_UNAVAILABLE",
        "message": "Не удалось получить субтитры",
    }
    assert all("result" not in call.kwargs for call in jobs.transition.call_args_list)
    jobs.maintain.assert_called_once_with()


def test_run_once_with_rejected_completion_does_not_fail_job():
    tool = Mock()
    tool.run.return_value = {"points": ["Поздний результат."]}
    dispatcher, jobs, _ = build_dispatcher(tools={"brief": tool})
    jobs.transition.side_effect = [True, False]

    assert dispatcher.run_once() is True

    assert transition_statuses(jobs) == ["ANALYZING", "COMPLETED"]
    completed = jobs.transition.call_args_list[-1]
    assert completed.kwargs["result"] == {"points": ["Поздний результат."]}
    jobs.maintain.assert_called_once_with()


def test_run_once_with_tool_runner_uses_runner_instead_of_tool():
    transcript = [{"startMs": 0, "text": "Входной тезис."}]
    tool = Mock()
    tool_runner = Mock()
    tool_runner.run.return_value = {"points": ["Результат runner."]}
    dispatcher, jobs, _ = build_dispatcher(
        transcript=transcript,
        tools={"brief": tool},
        tool_runner=tool_runner,
    )

    assert dispatcher.run_once() is True

    tool_runner.run.assert_called_once_with(tool, transcript)
    tool.run.assert_not_called()
    completed = jobs.transition.call_args_list[-1]
    assert completed.kwargs["result"] == {"points": ["Результат runner."]}
