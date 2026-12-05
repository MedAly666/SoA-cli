"""
Professional logging for SurGen.

Replaces ad-hoc ``print()`` calls with structured, levelled, contextual logs.

Features
--------
* Human-readable console output with timestamps, levels and node context.
* Full-detail file log (``logs/surgen-<thread-id>.log``).
* Optional JSONL log for machine parsing (``SURGEN_LOG_JSON=true``).
* Run context (run id, thread id, current node) attached to every record.
* Automatic redaction of API keys/tokens from log output.
* Optional prompt/response capture for debugging LLM behaviour
  (``SURGEN_LOG_PROMPTS=true`` -> ``logs/prompts/``).
* ``capture_output()`` routes third-party stdout/stderr (progress bars,
  hub warnings) into the log instead of interleaving it with the records.

Environment variables
---------------------
``SURGEN_LOG_LEVEL``     console level (DEBUG/INFO/WARNING/ERROR), default ``INFO``
``SURGEN_LOG_DIR``       log directory, default ``logs``
``SURGEN_LOG_FILE``      explicit log file path (overrides the default name)
``SURGEN_LOG_JSON``      also write a ``.jsonl`` log, default ``false``
``SURGEN_LOG_PROMPTS``   capture LLM prompts/responses to disk, default ``false``
``SURGEN_LOG_CONSOLE``   enable console output, default ``true``
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Optional, TypeVar

LOGGER_NAME = "surgen"

# ---------------------------------------------------------------- context ---

_run_id: contextvars.ContextVar[str] = contextvars.ContextVar("surgen_run_id", default="-")
_thread_id: contextvars.ContextVar[str] = contextvars.ContextVar("surgen_thread_id", default="-")
_node: contextvars.ContextVar[str] = contextvars.ContextVar("surgen_node", default="-")
_stage: contextvars.ContextVar[str] = contextvars.ContextVar("surgen_stage", default="-")

# Public handles for code that needs to bind context explicitly.
RUN_CTX = _run_id
THREAD_CTX = _thread_id
NODE_CTX = _node
STAGE_CTX = _stage

_LEVEL_COLORS = {
    "DEBUG": "\033[2;37m",
    "INFO": "\033[0;36m",
    "WARNING": "\033[0;33m",
    "ERROR": "\033[0;31m",
    "CRITICAL": "\033[1;41m",
}
_RESET = "\033[0m"

_SECRET_PATTERNS = [
    re.compile(r"\b(sk-or-v1|sk-ant|gsk_|blz_|AIza|hf_|nvapi-)[A-Za-z0-9_\-]{8,}"),
    re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[A-Za-z0-9_\-\.]+"),
    re.compile(r"(?i)(x-api-key\s*[:=]\s*)[A-Za-z0-9_\-\.]+"),
    re.compile(r"(?i)(api[_-]?key\s*[:=]\s*)[A-Za-z0-9_\-\.]{8,}"),
]


def redact(text: str) -> str:
    """Mask secrets that may leak into logs."""
    if not text:
        return text
    masked = text
    for pattern in _SECRET_PATTERNS:
        masked = pattern.sub(lambda m: _mask_match(m), masked)
    return masked


def _mask_match(match: "re.Match[str]") -> str:
    prefix = match.group(0)
    # Keep the recognisable scheme (e.g. "sk-or-v1") but hide the secret.
    scheme = re.match(r"^[A-Za-z_\-]+", prefix)
    if scheme and len(prefix) > len(scheme.group(0)) + 4:
        return f"{scheme.group(0)}***{prefix[-4:]}"
    if len(prefix) > 12:
        return f"{prefix[:4]}***{prefix[-4:]}"
    return "***"


# -------------------------------------------------------------- formatter ---

class _ContextFilter(logging.Filter):
    """Inject run/thread/node context into every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.run_id = _run_id.get()
        record.thread_id = _thread_id.get()
        record.node = _node.get()
        record.stage = _stage.get()
        # Format %-style args now, redact, and freeze the message so the
        # formatter cannot re-expand the original arguments.
        record.msg = redact(record.getMessage())
        record.args = ()
        return True


class _ConsoleFormatter(logging.Formatter):
    """Compact console format: ``12:03:44.123 INFO  [node] message``."""

    _LEVEL_ABBR = {
        "DEBUG": "DEBUG",
        "INFO": "INFO ",
        "WARNING": "WARN ",
        "ERROR": "ERROR",
        "CRITICAL": "CRIT ",
    }

    def __init__(self, color: bool = True):
        super().__init__()
        self.color = color and sys.stderr.isatty()

    def format(self, record: logging.LogRecord) -> str:
        stamp = time.strftime("%H:%M:%S", time.localtime(record.created))
        millis = int(record.msecs)
        level = self._LEVEL_ABBR.get(record.levelname, record.levelname)
        context = record.node if record.node and record.node != "-" else ""
        prefix = f"{stamp}.{millis:03d} {level}"
        if context:
            prefix += f" [{context}]"
        message = record.getMessage()
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"
        if self.color:
            color = _LEVEL_COLORS.get(record.levelname, "")
            return f"{color}{prefix}{_RESET} {message}"
        return f"{prefix} {message}"


class _FileFormatter(logging.Formatter):
    """Detailed file format with full context."""

    def format(self, record: logging.LogRecord) -> str:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created))
        level = record.levelname
        context = f"[run={record.run_id}] [thread={record.thread_id}]"
        if record.node and record.node != "-":
            context += f" [node={record.node}]"
        if record.stage and record.stage != "-":
            context += f" [stage={record.stage}]"
        message = record.getMessage()
        if record.exc_info:
            message = f"{message}\n{self.formatException(record.exc_info)}"
        return f"{stamp}.{int(record.msecs):03d} {level:<8} {context} {message}"


class _JsonFormatter(logging.Formatter):
    """One JSON object per line."""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created))
            + f".{int(record.msecs):03d}",
            "level": record.levelname,
            "logger": record.name,
            "run_id": getattr(record, "run_id", "-"),
            "thread_id": getattr(record, "thread_id", "-"),
            "node": getattr(record, "node", "-"),
            "stage": getattr(record, "stage", "-"),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


# ----------------------------------------------------------------- setup ---

_configured = False
_log_file_path: Optional[Path] = None
_json_file_path: Optional[Path] = None
_prompt_dir: Optional[Path] = None


def _truthy(value: Optional[str], default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def quiet_third_party_noise() -> None:
    """Reduce noise from Hugging Face Hub / Transformers.

    Progress bars and telemetry pollute the console output, and an
    unreachable hub costs 20+ seconds in retries even when the model is
    already cached. Must run before those libraries are imported.
    """
    os.environ.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")
    os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
    os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "3")
    os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "10")


def setup_logging(
    run_id: Optional[str] = None,
    thread_id: Optional[str] = None,
    level: Optional[str] = None,
    log_dir: Optional[str] = None,
    log_file: Optional[str] = None,
    json_log: Optional[bool] = None,
    capture_prompts: Optional[bool] = None,
    console: Optional[bool] = None,
) -> Path:
    """Configure SurGen logging. Safe to call more than once.

    Returns the path of the log file.
    """
    global _configured, _log_file_path, _json_file_path, _prompt_dir

    quiet_third_party_noise()

    if run_id:
        _run_id.set(run_id)
    if thread_id:
        _thread_id.set(thread_id)

    level_name = (level or os.getenv("SURGEN_LOG_LEVEL") or "INFO").strip().upper()
    console_enabled = (
        console if console is not None else _truthy(os.getenv("SURGEN_LOG_CONSOLE"), True)
    )
    json_enabled = (
        json_log if json_log is not None else _truthy(os.getenv("SURGEN_LOG_JSON"), False)
    )
    capture = (
        capture_prompts
        if capture_prompts is not None
        else _truthy(os.getenv("SURGEN_LOG_PROMPTS"), False)
    )

    root = logging.getLogger(LOGGER_NAME)
    root.setLevel(logging.DEBUG)
    root.propagate = False
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()

    context_filter = _ContextFilter()

    if console_enabled:
        console_handler = logging.StreamHandler(stream=sys.stderr)
        console_handler.setLevel(getattr(logging, level_name, logging.INFO))
        console_handler.setFormatter(_ConsoleFormatter())
        console_handler.addFilter(context_filter)
        root.addHandler(console_handler)

    directory = Path(log_dir or os.getenv("SURGEN_LOG_DIR") or "logs")
    directory.mkdir(parents=True, exist_ok=True)

    if log_file:
        file_path = Path(log_file)
    else:
        safe_thread = re.sub(r"[^A-Za-z0-9_.-]", "_", _thread_id.get() or "run")
        file_path = directory / f"surgen-{safe_thread}.log"
    file_path.parent.mkdir(parents=True, exist_ok=True)

    file_handler = logging.FileHandler(file_path, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(_FileFormatter())
    file_handler.addFilter(context_filter)
    root.addHandler(file_handler)
    _log_file_path = file_path

    if json_enabled:
        json_path = file_path.with_suffix(".jsonl")
        json_handler = logging.FileHandler(json_path, encoding="utf-8")
        json_handler.setLevel(logging.DEBUG)
        json_handler.setFormatter(_JsonFormatter())
        json_handler.addFilter(context_filter)
        root.addHandler(json_handler)
        _json_file_path = json_path

    _prompt_dir = directory / "prompts" if capture else None
    if _prompt_dir:
        _prompt_dir.mkdir(parents=True, exist_ok=True)

    _configured = True
    return file_path


def get_logger(name: Optional[str] = None) -> logging.Logger:
    """Return a SurGen logger."""
    if not name or name == LOGGER_NAME:
        return logging.getLogger(LOGGER_NAME)
    if name.startswith(LOGGER_NAME + "."):
        return logging.getLogger(name)
    return logging.getLogger(f"{LOGGER_NAME}.{name}")


def log_file_path() -> Optional[Path]:
    return _log_file_path


def json_log_path() -> Optional[Path]:
    return _json_file_path


def prompt_dir() -> Optional[Path]:
    return _prompt_dir


# --------------------------------------------------------------- context ---

@contextmanager
def node_context(node: str, stage: Optional[str] = None) -> Iterator[logging.Logger]:
    """Bind a node/stage to every log record emitted inside the block."""
    log = get_logger()
    node_token = _node.set(node)
    stage_token = _stage.set(stage or node)
    started = time.time()
    log.info("node started")
    try:
        yield log
    except Exception:
        log.exception("node failed after %.2fs", time.time() - started)
        raise
    finally:
        elapsed = time.time() - started
        log.info("node finished in %.2fs", elapsed)
        _node.reset(node_token)
        _stage.reset(stage_token)


def set_run(run_id: Optional[str] = None, thread_id: Optional[str] = None) -> str:
    """Set the run context; returns the effective run id."""
    if run_id:
        _run_id.set(run_id)
    elif _run_id.get() in (None, "-"):
        _run_id.set(uuid.uuid4().hex[:12])
    if thread_id:
        _thread_id.set(thread_id)
    return _run_id.get()


def current_run_id() -> str:
    return _run_id.get()


def current_thread_id() -> str:
    return _thread_id.get()


# ------------------------------------------------------------ thread pool ---

T = TypeVar("T")


def copy_log_context() -> contextvars.Context:
    """Snapshot the current logging context.

    ``contextvars`` do **not** propagate into ``ThreadPoolExecutor``
    workers, so records emitted from a worker would lose the node/run
    context. Snapshot it here and re-apply it inside the worker.
    """
    return contextvars.copy_context()


def with_log_context(fn: Callable[..., T], *args: Any, **kwargs: Any) -> Callable[..., T]:
    """Wrap ``fn`` so it runs with the caller's logging context.

    Use as the ``submit`` target of a thread pool::

        executor.submit(with_log_context(work, item), item)

    The context is snapshotted **eagerly**, when this function is called in
    the parent thread. Snapshotting inside the worker would capture the
    worker's (empty) context instead.
    """
    ctx = copy_log_context()

    def runner(*inner_args: Any, **inner_kwargs: Any) -> T:
        # ``Context`` objects cannot be entered by two threads at once, and the
        # same runner may be submitted for several items in parallel. Copy the
        # eager snapshot per invocation so each worker gets an independent,
        # still-parent-derived context.
        return ctx.copy().run(fn, *inner_args, **inner_kwargs)

    return runner


# ------------------------------------------------------------- utilities ---

class _StreamProxy:
    """File-like object that forwards writes to a logger.

    Third-party libraries (``tqdm`` progress bars, ``transformers`` hub
    warnings, PyTorch CUDA notices) print directly to ``stdout``/``stderr``.
    Left alone they interleave with the structured records and make the log
    unreadable. This proxy turns each line into a proper log record instead.
    """

    def __init__(
        self,
        logger: logging.Logger,
        level: int,
        event: str,
        original: Any,
    ) -> None:
        self._logger = logger
        self._level = level
        self._event = event
        self._original = original
        self._buffer = ""
        self.encoding = getattr(original, "encoding", "utf-8")
        self.errors = getattr(original, "errors", "replace")

    # -- file protocol ---------------------------------------------------
    def write(self, data: str) -> int:
        if not data:
            return 0
        self._buffer += data
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._emit(line)
        return len(data)

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        if self._buffer:
            self._emit(self._buffer)
            self._buffer = ""

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        raise OSError("captured stream has no file descriptor")

    def writable(self) -> bool:
        return True

    def readable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    def close(self) -> None:  # pragma: no cover - never closed by the proxy
        self.flush()

    # -- internals -------------------------------------------------------
    def _emit(self, line: str) -> None:
        text = line.strip()
        if not text:
            return
        try:
            self._logger.log(self._level, kv(self._event, output=text))
        except Exception:  # pragma: no cover - never break the caller
            pass

    def __getattr__(self, name: str) -> Any:
        return getattr(self._original, name)


@contextmanager
def capture_output(
    logger: Optional[logging.Logger] = None,
    *,
    event: str = "third_party.output",
    stdout_level: int = logging.DEBUG,
    stderr_level: int = logging.WARNING,
) -> Iterator[logging.Logger]:
    """Route third-party stdout/stderr output into the logging system.

    Wrap noisy third-party calls (model downloads, progress bars) so their
    output becomes structured, contextual records instead of stray text::

        with capture_output(log, event="embedding.model_load"):
            model = SentenceTransformer(MODEL)

    Args:
        logger: Logger to emit into; defaults to the SurGen root logger.
        event: Event name used for the captured lines.
        stdout_level: Level for captured stdout.
        stderr_level: Level for captured stderr.

    Yields:
        The logger the output is routed to.
    """
    target = logger or get_logger("third_party")
    old_stdout, old_stderr = sys.stdout, sys.stderr
    sys.stdout = _StreamProxy(target, stdout_level, event, old_stdout)
    sys.stderr = _StreamProxy(target, stderr_level, event, old_stderr)
    try:
        yield target
    finally:
        for proxy in (sys.stdout, sys.stderr):
            try:
                proxy.flush()
            except Exception:  # pragma: no cover
                pass
        sys.stdout, sys.stderr = old_stdout, old_stderr


def kv(event: str, **fields: Any) -> str:
    """Render a structured event as ``event key=value key=value``."""
    parts = [event]
    for key, value in fields.items():
        if value is None:
            continue
        if isinstance(value, float):
            parts.append(f"{key}={value:.3f}")
        elif isinstance(value, bool):
            parts.append(f"{key}={'true' if value else 'false'}")
        else:
            parts.append(f"{key}={value}")
    return " ".join(parts)


def safe_base(base_url: str) -> str:
    """Return a loggable base URL (host/path only, no credentials/query)."""
    try:
        from urllib.parse import urlparse

        parsed = urlparse(base_url)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}{parsed.path}".rstrip("/")
    except Exception:
        pass
    return base_url.split("?", 1)[0]


def capture_prompt(kind: str, label: str, content: str) -> Optional[Path]:
    """Write a prompt/response to ``logs/prompts`` when capture is enabled."""
    if not _prompt_dir:
        return None
    safe_label = re.sub(r"[^A-Za-z0-9_.-]+", "_", label)[:120]
    stamp = time.strftime("%H%M%S")
    path = _prompt_dir / f"{stamp}_{kind}_{safe_label}.txt"
    try:
        path.write_text(content, encoding="utf-8")
        return path
    except Exception:
        return None


def log_exception(logger: logging.Logger, message: str, exc: BaseException) -> None:
    """Log an exception with its type and a short traceback."""
    logger.error("%s: %s: %s", message, type(exc).__name__, exc, exc_info=exc)
