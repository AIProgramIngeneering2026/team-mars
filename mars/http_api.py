import hashlib
import hmac
import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from .correlation import (
    new_correlation_id,
    reset_correlation_id,
    set_correlation_id,
)
from .errors import ApiError
from .job_logging import log_http_event

MAX_BODY = 16 * 1024
logger = logging.getLogger(__name__)


def _route(path):
    """Возвращает безопасный шаблон маршрута и job_id, если он есть."""

    parts = path.strip("/").split("/") if path.strip("/") else []
    if path == "/jobs":
        return "/jobs", None
    if len(parts) == 2 and parts[0] == "jobs":
        return "/jobs/{id}", parts[1]
    if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel":
        return "/jobs/{id}/cancel", parts[1]
    return "/unknown", None


def make_server(address, service, token):
    if not token:
        raise ValueError("Укажите MARS_TOKEN")
    client = hashlib.sha256(token.encode("utf-8")).hexdigest()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self._handle()

        def do_POST(self):
            self._handle()

        def _read_json(self):
            if self.headers.get("Transfer-Encoding") is not None:
                raise ApiError(400, "INVALID_JSON", "Передайте тело с Content-Length")
            try:
                lengths = self.headers.get_all("Content-Length", [])
                if len(lengths) != 1:
                    raise ValueError
                length = int(lengths[0])
                if length < 0:
                    raise ValueError
            except ValueError:
                raise ApiError(400, "INVALID_JSON", "Некорректный Content-Length")
            if length > MAX_BODY:
                raise ApiError(413, "REQUEST_TOO_LARGE", "Тело превышает 16 КиБ")
            content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
            if content_type != "application/json":
                raise ApiError(415, "UNSUPPORTED_MEDIA_TYPE", "Ожидался application/json")
            try:
                raw = self.rfile.read(length)
                if len(raw) != length:
                    raise ValueError
                return json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError):
                raise ApiError(400, "INVALID_JSON", "Некорректный JSON")

        def _handle(self):
            self.connection.settimeout(10)
            correlation_id = new_correlation_id()
            self._correlation_id = correlation_id
            context_token = set_correlation_id(correlation_id)
            method = self.command
            route = "/unknown"
            job_id = None
            status = 0
            try:
                path = unquote(urlsplit(self.path).path)
                route, _ = _route(path)
                expected = ("Bearer " + token).encode("utf-8")
                credentials = self.headers.get_all("Authorization", [])
                if len(credentials) != 1 or not hmac.compare_digest(credentials[0].encode("utf-8"), expected):
                    raise ApiError(401, "UNAUTHORIZED", "Требуется действительный токен")
                parts = path.strip("/").split("/")
                if self.command == "POST" and path == "/jobs":
                    payload = self._read_json()
                    keys = self.headers.get_all("Idempotency-Key", [])
                    key = keys[0] if len(keys) == 1 else None
                    status, body = service.create(
                        client,
                        key,
                        payload,
                        correlation_id=correlation_id,
                    )
                    job_id = body.get("id")
                    self._send(status, body, {"Location": "/jobs/" + job_id})
                elif self.command == "GET" and len(parts) == 2 and parts[0] == "jobs":
                    status = 200
                    body = service.get(client, parts[1])
                    job_id = body.get("id")
                    self._send(status, body)
                elif self.command == "POST" and len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel":
                    status = 200
                    body = service.cancel(client, parts[1])
                    job_id = body.get("id")
                    self._send(status, body)
                else:
                    raise ApiError(404, "JOB_NOT_FOUND", "Ресурс не найден")
            except ApiError as error:
                status = error.status
                headers = {"WWW-Authenticate": "Bearer"} if error.status == 401 else {}
                self._send(error.status, error.body(), headers)
            except (TimeoutError, ConnectionError):
                status = 0
                self.close_connection = True
            except Exception:
                status = 500
                self._send(500, {"error": {"code": "INTERNAL_ERROR", "message": "Внутренняя ошибка"}})
            finally:
                level = "ERROR" if status >= 500 else "INFO"
                log_http_event(
                    logger,
                    level,
                    "http_request_completed",
                    correlation_id,
                    method=method,
                    route=route,
                    status=status,
                    job_id=job_id,
                )
                reset_correlation_id(context_token)

        def _send(self, status, body, headers=None):
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Correlation-ID", self._correlation_id)
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(encoded)
            self.close_connection = True

        def log_message(self, message, *args):
            # Не пишем строку запроса: она может содержать пользовательские данные.
            pass

    return ThreadingHTTPServer(address, Handler)
