import json
import logging
import re

from shared.logging.context import get_log_context
from shared.timezone import isoformat_utc8, now_utc8


class JsonLogFormatter(logging.Formatter):
    def __init__(self, service: str, env: str) -> None:
        super().__init__()
        self.service = service
        self.env = env
        self._sensitive_kv_pattern = re.compile(r"(?i)\b(token|password|secret|api_key|key)\b\s*[:=]\s*([^\s,;]+)")
        self._dsn_pattern = re.compile(r"(?i)(postgresql(?:\+\w+)?://)([^@\s]+)@")

    def _sanitize(self, message: str) -> str:
        masked = self._sensitive_kv_pattern.sub(r"\1=***", message)
        masked = self._dsn_pattern.sub(r"\1***@", masked)
        return masked

    def format(self, record: logging.LogRecord) -> str:
        ctx = get_log_context()
        payload = {
            "timestamp": isoformat_utc8(now_utc8()),
            "level": record.levelname,
            "service": self.service,
            "env": self.env,
            "request_id": ctx["request_id"],
            "task_id": ctx["task_id"],
            "worker_id": ctx["worker_id"],
            "event": getattr(record, "event", record.name),
            "message": self._sanitize(record.getMessage()),
        }
        return json.dumps(payload, ensure_ascii=False)
