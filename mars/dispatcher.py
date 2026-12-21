import logging
import threading

from .correlation import reset_correlation_id, set_correlation_id
from .errors import ProcessingError
from .job_logging import log_job_event
logger = logging.getLogger(__name__)


class Dispatcher:
    def __init__(self, jobs, registry, source, tool_runner=None):
        self.jobs = jobs
        self.registry = registry
        self.source = source
        self.tool_runner = tool_runner
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._current = None
        self._threads = []

    def run_once(self):
        claimed = self.jobs.claim()
        if claimed is None:
            return False

        job, token = claimed
        correlation_token = set_correlation_id(
            getattr(job, "correlation_id", None)
        )

        with self._lock:
            self._current = (job.id, token)

        try:
            log_job_event(
                logger, "INFO", "job_started", job, "STARTED"
            )

            transcript = self.source.get(job.video_id)

            if not self.jobs.transition(job.id, token, "ANALYZING"):
                log_job_event(
                    logger,
                    "WARNING",
                    "job_transition_rejected",
                    job,
                    "NOT_APPLIED",
                    target_status="ANALYZING",
                )
                return True

            tool = self.registry.get(job.operation)

            if self.tool_runner is None:
                result = tool.run(transcript)
            else:
                result = self.tool_runner.run(tool, transcript)

            completed = self.jobs.transition(
                job.id,
                token,
                "COMPLETED",
                result=result,
                source_starts={
                    segment["startMs"] for segment in transcript
                },
            )

            if completed:
                log_job_event(
                    logger,
                    "INFO",
                    "job_completed",
                    job,
                    "COMPLETED",
                )
            else:
                log_job_event(
                    logger,
                    "WARNING",
                    "job_transition_rejected",
                    job,
                    "NOT_APPLIED",
                    target_status="COMPLETED",
                )

        except ProcessingError as error:
            code = error.code

            if code in ("INVALID_TRANSCRIPT", "UNKNOWN_OPERATION"):
                code = "ANALYSIS_FAILED"

            message = "Не удалось выполнить анализ"

            if code.startswith("TRANSCRIPT_"):
                message = "Не удалось получить субтитры"

            failed = self.jobs.transition(
                job.id,
                token,
                "FAILED",
                error={"code": code, "message": message},
            )

            log_job_event(
                logger,
                "WARNING",
                "job_failed" if failed else "job_transition_rejected",
                job,
                "FAILED" if failed else "NOT_APPLIED",
                error_code=code,
                diagnostic_code=error.code,
                field=error.field,
                target_status=None if failed else "FAILED",
            )

        except Exception:
            failed = self.jobs.transition(
                job.id,
                token,
                "FAILED",
                error={
                    "code": "ANALYSIS_FAILED",
                    "message": "Не удалось выполнить анализ",
                },
            )

            log_job_event(
                logger,
                "ERROR",
                "job_failed" if failed else "job_transition_rejected",
                job,
                "FAILED" if failed else "NOT_APPLIED",
                error_code="ANALYSIS_FAILED",
                target_status=None if failed else "FAILED",
            )

        finally:
            with self._lock:
                self._current = None

            reset_correlation_id(correlation_token)
            self.jobs.maintain()

        return True

    def _work(self):
        while not self._stop.is_set():
            try:
                if not self.run_once():
                    self._stop.wait(0.1)
            except Exception:
                logger.exception("Не удалось получить или завершить Job")
                self._stop.wait(1)

    def _maintain(self):
        while not self._stop.is_set():
            try:
                with self._lock:
                    current = self._current
                self.jobs.maintain(current)
            except Exception:
                logger.exception("Не удалось проверить сроки обработки")
            self._stop.wait(15)

    def start(self):
        self.jobs.maintain()
        self._threads = [
            threading.Thread(target=self._work, daemon=True),
            threading.Thread(target=self._maintain, daemon=True),
        ]
        for thread in self._threads:
            thread.start()

    def stop(self):
        self._stop.set()
        for thread in self._threads:
            thread.join(timeout=2)
