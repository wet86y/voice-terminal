from __future__ import annotations

import atexit
import logging
import os
import queue
import sys
import threading
import time
from logging.handlers import QueueHandler, QueueListener
from pathlib import Path

from .log_budget import (
    BudgetedRotatingFileHandler,
    enforce_log_budget,
    protect_log_files,
    start_log_budget_watchdog,
)

# _FILE_LIMITS（逐文件轮转上限）：单文件上限之和必须远小于日志目录总预算，
# 因为被存活进程打开的文件在 Windows（操作系统）上无法删除。
_FILE_LIMITS: dict[str, tuple[int, int]] = {
    "voice-server.log": (8 * 1024 * 1024, 3),
    "asr-worker.log": (4 * 1024 * 1024, 2),
    "analysis-worker.log": (4 * 1024 * 1024, 2),
    "speaker-worker.log": (4 * 1024 * 1024, 2),
}
_DEFAULT_FILE_LIMIT = (8 * 1024 * 1024, 3)
_AUDIT_FILE_LIMIT = (16 * 1024 * 1024, 3)

_context_audit_listener: QueueListener | None = None
_context_audit_handler: logging.Handler | None = None
_speaker_audit_listener: QueueListener | None = None  # 声纹控制诊断复用普通日志处理器，异步写入。
_request_audit_listener: QueueListener | None = None  # 请求用量和计时独立于正文诊断开关。
_request_audit_handler: logging.Handler | None = None
_control_handlers: tuple[logging.Handler, ...] = ()  # 普通日志与声纹控制诊断共用原有写出线程。


class _AuditQueueListener(QueueListener):
    """导出屏障：只等待屏障前的日志，不暂停音频线程或持续入队。"""
    def handle(self, record):
        prepare = record.__dict__.pop("_audit_prepare", None)
        if prepare is not None:
            # 正文整理也在既有审计线程执行；直接写处理器，避免重新排到导出屏障后。
            def write(message):
                prepared = logging.makeLogRecord({**record.__dict__, "msg": message, "args": ()})
                super(_AuditQueueListener, self).handle(prepared)
            try:
                prepare(write)
            except Exception:
                logging.getLogger(__name__).warning("logging.context_audit_prepare_failed")
            return
        completed = getattr(record, "_audit_flush_event", None)
        if completed is None:
            return super().handle(record)
        try:
            for handler in self.handlers:
                handler.acquire()
                try:
                    handler.flush()
                finally:
                    handler.release()
        except Exception as exc:
            record._audit_flush_error = exc
        finally:
            completed.set()


def enqueue_context_audit(prepare) -> bool:
    """复用正文审计队列；实时调用方不等待整理、摘要或写盘。"""
    listener = _context_audit_listener
    if listener is None:
        return False
    record = logging.LogRecord("voice_terminal.llm_context_audit", logging.INFO, __file__, 0, "", (), None)
    record._audit_prepare = prepare
    listener.queue.put_nowait(record)
    return True


def flush_audit_logs(timeout: float = 2.0) -> None:
    """桌面导出线程调用：确保已入队的控制诊断及完整文字先落盘。"""
    deadline = time.monotonic() + timeout
    for listener in (_context_audit_listener, _request_audit_listener, _speaker_audit_listener):
        if listener is None:
            continue
        marker = logging.LogRecord(__name__, logging.INFO, __file__, 0, "", (), None)
        marker._audit_flush_event = threading.Event()
        listener.queue.put_nowait(marker)
        if not marker._audit_flush_event.wait(max(0, deadline-time.monotonic())):
            raise TimeoutError("声纹、内容与请求诊断日志刷新超时")
        error = getattr(marker, "_audit_flush_error", None)
        if error is not None:
            raise error


def _stop_context_audit() -> None:
    global _context_audit_listener, _context_audit_handler, _speaker_audit_listener
    global _request_audit_listener, _request_audit_handler, _control_handlers
    # 正文任务可能追加普通诊断；先收拢生产者，最后排空共用控制日志队列。
    if _context_audit_listener is not None:
        _context_audit_listener.stop()
        _context_audit_listener = None
    if _context_audit_handler is not None:
        _context_audit_handler.close()
        _context_audit_handler = None
    if _request_audit_listener is not None:
        _request_audit_listener.stop()
        _request_audit_listener = None
    if _request_audit_handler is not None:
        _request_audit_handler.close()
        _request_audit_handler = None
    if _speaker_audit_listener is not None:
        _speaker_audit_listener.stop()
        _speaker_audit_listener = None
    for handler in _control_handlers:
        handler.close()
    _control_handlers = ()


atexit.register(_stop_context_audit)


def configure_logging(log_path: Path) -> None:
    """Configure console plus rotating UTF-8 file logs for a local process."""

    _stop_context_audit()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    level_name = os.environ.get("VOICE_LOG_LEVEL", "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s [pid=%(process)d]: %(message)s",
    )
    max_bytes, backup_count = _FILE_LIMITS.get(log_path.name.casefold(), _DEFAULT_FILE_LIMIT)
    file_handler = BudgetedRotatingFileHandler(
        log_path,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    control_queue: queue.SimpleQueue = queue.SimpleQueue()
    logging.basicConfig(
        # Keep third-party model/websocket internals at INFO while allowing
        # our own modules to emit full DEBUG diagnostics when requested.
        level=logging.INFO,
        handlers=[QueueHandler(control_queue)],
        force=True,
    )
    logging.getLogger("voice_terminal").setLevel(level)
    logging.getLogger("apps").setLevel(level)
    global _speaker_audit_listener, _control_handlers
    speaker_logger = logging.getLogger("voice_terminal.speaker.audit")
    speaker_logger.handlers.clear()
    speaker_logger.propagate = False
    speaker_logger.setLevel(logging.INFO)
    speaker_logger.addHandler(QueueHandler(control_queue))
    _control_handlers = (file_handler, console_handler)
    _speaker_audit_listener = _AuditQueueListener(control_queue, *_control_handlers, respect_handler_level=True)
    _speaker_audit_listener.start()
    logging.getLogger(__name__).info("logging configured: path=%s level=%s", log_path, level_name)

    # Exact LLM request bodies contain conversation text and are intentionally
    # isolated from the ordinary console/server log.  Queue-backed writing
    # keeps disk rotation off the realtime event loop.  Operators can disable
    # this local diagnostic with VOICE_LLM_CONTEXT_AUDIT=0.
    global _context_audit_listener, _context_audit_handler
    audit_logger = logging.getLogger("voice_terminal.llm_context_audit")
    audit_logger.handlers.clear()
    audit_logger.propagate = False
    audit_logger.disabled = False
    audit_enabled = os.environ.get("VOICE_LLM_CONTEXT_AUDIT", "1").strip().casefold() not in {
        "0", "false", "no", "off",
    }
    if audit_enabled:
        audit_path = log_path.with_name(f"{log_path.stem}-llm-context.jsonl")
        audit_handler = BudgetedRotatingFileHandler(
            audit_path,
            maxBytes=_AUDIT_FILE_LIMIT[0],
            backupCount=_AUDIT_FILE_LIMIT[1],
            encoding="utf-8",
        )
        audit_handler.setFormatter(logging.Formatter("%(message)s"))
        audit_queue: queue.SimpleQueue = queue.SimpleQueue()
        audit_logger.addHandler(QueueHandler(audit_queue))
        audit_logger.setLevel(logging.INFO)
        _context_audit_handler = audit_handler
        _context_audit_listener = _AuditQueueListener(audit_queue, audit_handler, respect_handler_level=True)
        _context_audit_listener.start()
        logging.getLogger(__name__).info(
            "LLM context audit enabled: path=%s contains_conversation_content=true",
            audit_path,
        )
    else:
        audit_logger.disabled = True
        logging.getLogger(__name__).info("LLM context audit disabled by VOICE_LLM_CONTEXT_AUDIT")

    # 请求计量只含标识、官方令牌数与时钟，不受正文诊断开关影响，磁盘写入仍走后台队列。
    global _request_audit_listener, _request_audit_handler
    request_logger = logging.getLogger("voice_terminal.request_audit")
    request_logger.handlers.clear()
    request_logger.propagate = False
    request_logger.disabled = False
    request_logger.setLevel(logging.INFO)
    request_handler = BudgetedRotatingFileHandler(
        log_path.with_name(f"{log_path.stem}-request-audit.jsonl"),
        maxBytes=4 * 1024 * 1024, backupCount=3, encoding="utf-8")
    request_handler.setFormatter(logging.Formatter("%(message)s"))
    request_queue: queue.SimpleQueue = queue.SimpleQueue()
    request_logger.addHandler(QueueHandler(request_queue))
    _request_audit_handler = request_handler
    _request_audit_listener = _AuditQueueListener(request_queue, request_handler, respect_handler_level=True)
    _request_audit_listener.start()

    # 日志目录总量预算：本进程打开的日志永不删除，其余按既有预算逐步剔除。
    protected = [file_handler.baseFilename]
    if _context_audit_handler is not None:
        protected.append(_context_audit_handler.baseFilename)
    protected.append(request_handler.baseFilename)
    protect_log_files(*protected)
    enforce_log_budget(log_path.parent, protect=protected)
    start_log_budget_watchdog(log_path.parent, protect=protected)
