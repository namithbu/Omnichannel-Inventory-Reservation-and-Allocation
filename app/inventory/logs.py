"""Structured logging: one JSON object per line, with the replica, the worker process and the request id.

    {"ts": "...", "level": "INFO", "replica": "app1", "pid": 7, "logger": "inventory.checkout",
     "event": "order.transition", "order_id": "...", "from": "PAID", "to": "CONFIRMED",
     "actor": "app1:7/checkout", "request_id": "3f9c...", "msg": "order PAID -> CONFIRMED"}

How to follow things:
  - one HTTP request: `request_id` (nginx's $request_id, forwarded as X-Request-Id and echoed back);
  - one checkout across replicas and the recovery worker: `order_id` (every order event carries it).

Transition events are only written once their transaction has COMMITTED: `tx_event()` buffers inside
`db.run_tx`, which flushes on commit and discards on rollback. A rolled-back step (deadlock retry, or a step
superseded by another replica) therefore never appears in the logs as if it had happened.

Never logged: card tokens, idempotency owner tokens, credentials.
"""
from __future__ import annotations

import contextvars
import json
import logging
import sys
from datetime import datetime, timezone

request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("request_id", default=None)
_tx_buffer: contextvars.ContextVar[list | None] = contextvars.ContextVar("tx_events", default=None)


class JsonFormatter(logging.Formatter):
    def __init__(self, replica_id: str) -> None:
        super().__init__()
        self.replica_id = replica_id

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname, "replica": self.replica_id, "pid": record.process, "logger": record.name,
        }
        fields = getattr(record, "fields", None) or {}
        entry.update(fields)
        rid = request_id_var.get()
        if rid and "request_id" not in entry:
            entry["request_id"] = rid
        entry["msg"] = record.getMessage()
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


class TextFormatter(logging.Formatter):
    """Human-readable variant for local runs (LOG_FORMAT=text)."""

    def __init__(self, replica_id: str) -> None:
        super().__init__(f"%(asctime)s %(levelname)s [{replica_id}:%(process)d] %(name)s: %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        line = super().format(record)
        fields = getattr(record, "fields", None)
        return f"{line} {json.dumps(fields, default=str)}" if fields else line


def configure_logging(level: str, replica_id: str, fmt: str = "json") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter(replica_id) if fmt == "json" else TextFormatter(replica_id))
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level)
    # uvicorn installs its own handlers before our factory runs; route its messages through ours instead.
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers[:] = []
        lg.propagate = True
    # httpx logs every request at INFO; the payment client logs the outcomes that matter itself.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def event(logger: logging.Logger, name: str, msg: str, level: int = logging.INFO, **fields) -> None:
    """Log a structured event now."""
    logger.log(level, msg, extra={"fields": {"event": name, **fields}})


def tx_event(logger: logging.Logger, name: str, msg: str, level: int = logging.INFO, **fields) -> None:
    """Log a structured event when the surrounding transaction commits (immediately if there is none)."""
    buffer = _tx_buffer.get()
    if buffer is None:
        event(logger, name, msg, level, **fields)
    else:
        buffer.append((logger, name, msg, level, fields))


def begin_tx_events() -> contextvars.Token:
    return _tx_buffer.set([])


def end_tx_events(token: contextvars.Token, committed: bool) -> None:
    buffer = _tx_buffer.get() or []
    _tx_buffer.reset(token)
    if committed:
        for logger, name, msg, level, fields in buffer:
            event(logger, name, msg, level, **fields)
