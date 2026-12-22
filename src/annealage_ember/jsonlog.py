"""JSON log records with credential redaction, on stdlib ``logging`` (LOG-02).

A host builds one :class:`JsonHandler` on a file descriptor it dedicates to
logs and adds it to the loggers it has checked. Importing this module installs
nothing and writes nothing. A library only calls ``logging.getLogger``.

Messages, exception messages and extra fields are free text. Credentials are
redacted by :func:`redact`, which the collector runs again as a second pass.
Matching is by shape and by field name, so a credential in an unknown format
with no telling name gets through. Prompts and project content are not
detected; code must not log them.

A redaction also writes an error record (``error_code`` ``log_redacted``)
naming the logger, file, line and pattern, never the value, once per call site
and pattern per process.

Logging never blocks or fails the caller. Records are redacted and serialised on
the calling thread and written by a daemon thread from a bounded queue. A full
queue or a failed write drops the record and counts it; ``sequence`` numbers
show the gap and ``log_records_dropped`` carries the count so far.
``Handler.handleError`` is never used, because it prints the raw message and
arguments. One record can exceed ``PIPE_BUF``, so no other writer may share the
descriptor.

Objects other than plain data, paths and exceptions are written as
``<unsupported>`` without calling their ``repr`` or ``str``. Exceptions are
described by their ``args``, and stacks by file, line and function, with no
source lines or locals.
"""

import asyncio
import builtins
import contextlib
import contextvars
import json
import logging
import os
import pathlib
import re
import select
import sys
import threading
import time
import uuid
from collections import deque
from types import MappingProxyType

__all__ = ["JsonHandler", "redact", "bind", "bound", "in_context", "install_hooks"]

SCHEMA_VERSION = 1
RECORD_BYTES = 16 * 1024
_STRING_CHARS = 8 * 1024
_SCAN_CHARS = 64 * 1024
_SCAN_TOTAL = 256 * 1024
_NODES = 500
_DEPTH = 6
_KEY_CHARS = 128
_FRAMES = 32
_EXCEPTIONS = 10
_REPORTED_SITES = 4096
# Absent on 3.10.
_GROUP = getattr(builtins, "BaseExceptionGroup", ())

_UNSUPPORTED = "<unsupported>"
_REDACTED = "[redacted]"

# Fields of the event format that a caller may set, through bind() or extra=.
CORRELATION = frozenset(
    (
        "release hosted_revision image_digest generation request_id trace_id span_id "
        "job_id workspace_id project_id session_id turn run_id parent_run_id "
        "attempt_id duration_ms error_code"
    ).split()
)
_STANDARD = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}
# Set by this module's hooks: describe the exception without its message.
_NO_MESSAGE = "_jsonlog_no_message"

_SECRET_FIELD = re.compile(
    r"(?:api_?key|token|secret|password|passwd)$|^(?:authorization|proxy_authorization|cookie|set_cookie|private_key)$"
)
_NOT_SECRETS = frozenset(("none", "null", "true", "false", "''", '""'))

# (pattern id, expression). The secret is group "v" (or "qv" inside quotes).
_PATTERNS = tuple(
    (name, re.compile(expression, flags))
    for name, expression, flags in (
        (
            "private_key",
            r"(?P<v>-----BEGIN [A-Z ]{0,40}PRIVATE KEY-----.*?(?:-----END [A-Z ]{0,40}PRIVATE KEY-----|\Z))",
            re.S,
        ),
        (
            "header",
            r"""(?:authorization|set-cookie|cookie|x-api-key)(?:\\?["'])?[ \t]*[:=][ \t]*"""
            r"""(?:b?(?P<q>\\?["'])(?P<qv>[^\r\n]*?)(?P=q)|(?P<v>[^\r\n]+))""",
            re.I,
        ),
        ("bearer", r"\bbearer[ \t]+(?P<v>[A-Za-z0-9._~+/=-]{12,})", re.I),
        (
            "key_prefix",
            r"(?<![A-Za-z0-9])(?P<v>(?:sk-|gh[pousr]_|github_pat_|xox[abposr]-|tskey-|hf_)[A-Za-z0-9_-]{16,}"
            r"|AKIA[0-9A-Z]{16})",
            0,
        ),
        (
            "jwt",
            r"(?<![A-Za-z0-9_-])(?P<v>eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*)",
            0,
        ),
        ("url_password", r"""://[^/\s:@"']{0,256}:(?P<v>[^/\s@"']{1,512})(?=@)""", 0),
        (
            "assignment",
            r"""(?:api[_-]?key|token|secret|password|passwd|signature|credential|[?&]sig)="""
            r"""(?P<v>[^\s"'&;,)}<>]+)""",
            re.I,
        ),
        (
            "quoted_assignment",
            r"""(?:api[_-]?key|token|secret|password|passwd|private[_-]key)"""
            r"""(?:\\?["'][ \t]*[:=][ \t]*|[ \t]*[:=][ \t]*(?=\\?["']))\\?["'](?P<v>[^"'\\\r\n]+)""",
            re.I,
        ),
        (
            "cli_argument",
            r"""--(?:[a-z0-9]{1,32}-){0,4}(?:api-?key|token|secret|password)[ \t]+(?P<v>[^\s"'-][^\s"']*)""",
            re.I,
        ),
    )
)


class _Cleaner:
    """One bounded redaction pass: shared size budget and the patterns hit."""

    def __init__(self):
        self.patterns = set()
        self.truncated = False
        self._nodes = _NODES
        self._chars = _SCAN_TOTAL

    def text(self, value, limit=_STRING_CHARS):
        allowed = min(_SCAN_CHARS, self._chars)
        if len(value) > allowed:
            # Cut at whitespace so that no credential is left half there,
            # too short for its pattern to match.
            self.truncated = True
            cut = max(value.rfind(" ", 0, allowed), value.rfind("\n", 0, allowed))
            value = value[:cut] if cut > 0 else "<oversized>"
        self._chars -= min(len(value), self._chars)
        for name, pattern in _PATTERNS:
            value = pattern.sub(lambda match, name=name: self._replace(name, match), value)
        if len(value) > limit:
            self.truncated = True
            value = value[:limit]
        return value

    def _replace(self, name, match):
        group = "v" if match["v"] is not None else "qv"
        secret = match[group]
        if (
            not secret
            or secret.startswith(_REDACTED)
            or secret.lower() in _NOT_SECRETS
            or (name == "bearer" and secret.isalpha())
            or (name == "assignment" and secret.isdigit() and len(secret) < 8)
        ):
            return match[0]
        self.patterns.add(name)
        start, end = match.span(group)
        base = match.start()
        return match[0][: start - base] + _REDACTED + match[0][end - base :]

    def value(self, value, depth=0):
        """``value`` as redacted JSON data. Calls no method of an unknown type."""
        self._nodes -= 1
        if self._nodes < 0 or depth > _DEPTH:
            self.truncated = True
            return "<truncated>"
        if value is None or isinstance(value, bool):
            return value
        if isinstance(value, str):
            return self.text(str.__str__(value))
        if isinstance(value, int):
            number = int.__int__(value)
            return number if -(2**63) <= number < 2**64 else _UNSUPPORTED
        if isinstance(value, float):
            number = float.__float__(value)
            return number if number - number == 0 else float.__repr__(number)
        if isinstance(value, dict):
            out = {}
            for key, item in dict.items(value):
                if self._nodes <= 0:
                    self.truncated = True
                    break
                key = self.key(key)
                if (
                    _SECRET_FIELD.search(key.lower().replace("-", "_"))
                    and isinstance(item, (str, bytes, dict, list, tuple))
                    and item
                    and item != _REDACTED
                ):
                    self.patterns.add("field")
                    out[key] = _REDACTED
                else:
                    out[key] = self.value(item, depth + 1)
            return out
        if isinstance(value, (list, tuple, set, frozenset)):
            out = []
            for item in value:
                if self._nodes <= 0:
                    self.truncated = True
                    break
                out.append(self.value(item, depth + 1))
            return out
        if type(value) in (pathlib.PosixPath, pathlib.WindowsPath, pathlib.PurePosixPath):
            return self.text(str(value))
        if isinstance(value, BaseException):
            return self.exception_message(value)
        return _UNSUPPORTED

    def key(self, key):
        if not isinstance(key, str):
            return _UNSUPPORTED
        return self.text(str.__str__(key), _KEY_CHARS)

    def exception_message(self, exception):
        args = BaseException.args.__get__(exception)
        return self.text(", ".join(str(self.value(arg, 1)) for arg in args[:8]))


def redact(value):
    """``(clean, pattern_ids)`` for a string or a structure of plain data."""
    cleaner = _Cleaner()
    clean = cleaner.value(value)
    return clean, frozenset(cleaner.patterns)


_context = contextvars.ContextVar("jsonlog_context", default=MappingProxyType({}))


@contextlib.contextmanager
def bind(**fields):
    """Add correlation fields to every record logged inside the block.

    A new asyncio task inherits the block it was created in, so bind inside a
    long-lived task, once per turn or job.
    """
    token = _context.set({**_context.get(), **fields})
    try:
        yield
    finally:
        _context.reset(token)


def bound():
    """The fields bound here, to hand to another process."""
    return dict(_context.get())


def in_context(function):
    """``function``, run with the caller's bound fields on a thread or executor."""
    context = contextvars.copy_context()

    def run(*args, **kwargs):
        return context.copy().run(function, *args, **kwargs)

    return run


def _label(value):
    """Logger names, file paths and function names: redacted and restricted."""
    clean, _ = redact(value if isinstance(value, str) else "")
    return re.sub(r"[^A-Za-z0-9_./<>\[\] -]", "?", clean)[-256:]


def _timestamp(seconds):
    return (
        f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(seconds))}.{int(seconds % 1 * 1000):03d}Z"
    )


def _exceptions(cleaner, first, with_message):
    """The exception, its causes, contexts and group members, as plain data."""
    pending, seen, out = deque([first]), set(), []
    while pending:
        exception = pending.popleft()
        if exception is None or id(exception) in seen:
            continue
        if len(out) == _EXCEPTIONS:
            cleaner.truncated = True
            break
        seen.add(id(exception))
        kind = type(exception)
        entry = {"type": _label(kind.__qualname__), "module": _label(kind.__module__)}
        if with_message:
            entry["message"] = cleaner.exception_message(exception)
        frames = deque(maxlen=_FRAMES)
        traceback = exception.__traceback__
        while traceback is not None:
            code = traceback.tb_frame.f_code
            frames.append(
                {
                    "file": _label(code.co_filename),
                    "line": traceback.tb_lineno,
                    "function": _label(code.co_name),
                }
            )
            traceback = traceback.tb_next
        entry["stack"] = list(frames)
        out.append(entry)
        cause = exception.__cause__
        pending.append(cause)
        if cause is None and not exception.__suppress_context__:
            pending.append(exception.__context__)
        if isinstance(exception, _GROUP):
            pending.extend(exception.exceptions)
    return out


def _serialise(event):
    """One JSON line of at most ``RECORD_BYTES``."""
    for drop in (None, "attributes", "stack", "error", "message"):
        if drop == "message":
            event["message"] = event["message"][:1024]
            event["truncated"] = True
        elif drop is not None:
            if drop not in event:
                continue
            del event[drop]
            event["truncated"] = True
        line = (json.dumps(event, separators=(",", ":")) + "\n").encode()
        if len(line) <= RECORD_BYTES:
            break
    return line


class JsonHandler(logging.Handler):
    """Write redacted JSON events to ``fd`` from a background thread.

    ``fd`` stays open and owned by the host. ``fields`` are fixed correlation
    fields, such as ``release``, and override a caller's. With
    ``exception_messages=False`` exceptions are described by type and stack
    only. ``flush_timeout`` bounds how long :meth:`flush` and :meth:`close`
    wait for a slow reader.
    """

    def __init__(
        self,
        fd,
        *,
        service,
        component,
        environment,
        exception_messages=True,
        queue_size=1000,
        flush_timeout=2.0,
        **fields,
    ):
        unknown = fields.keys() - CORRELATION
        if unknown:
            raise ValueError(f"not correlation fields: {', '.join(sorted(unknown))}")
        super().__init__()
        self._fd = fd
        self._source = {"service": service, "component": component, "environment": environment}
        self._fields = fields
        self._exception_messages = exception_messages
        self._queue_size = queue_size
        self._flush_timeout = flush_timeout
        self._closed = False
        self._start()

    def _start(self):
        """Fresh queue and writer; also run in a forked child, which has neither."""
        self._pid = os.getpid()
        self._instance = uuid.uuid4().hex
        self._sequence = 0
        self.dropped = 0
        self._reported_drops = 0
        self._reported_sites = set()
        self._queue = deque()
        self._condition = threading.Condition()
        self._writing = False
        self._stalled = False
        threading.Thread(target=self._write_loop, name="jsonlog", daemon=True).start()

    def handle(self, record):
        if self._pid != os.getpid():
            self._start()
        return super().handle(record)

    def handleError(self, record):
        self.dropped += 1

    def emit(self, record):
        try:
            self._emit(record)
        except Exception:
            # Nothing from the record but where it was logged: the failure may
            # have come from the value that must not be printed.
            try:
                self._put(
                    self._event(
                        record.created,
                        "ERROR",
                        "log record could not be formatted",
                        record,
                        error_code="log_format_failed",
                    )
                )
            except Exception:
                self.dropped += 1

    def _event(self, created, severity, message, record, **more):
        self._sequence += 1
        event = {
            "schema_version": SCHEMA_VERSION,
            "timestamp": _timestamp(created),
            "severity": severity,
            **self._source,
            "message": message,
            "instance": self._instance,
            "sequence": self._sequence,
            "logger": _label(record.name),
            "file": _label(record.pathname),
            "line": record.lineno if isinstance(record.lineno, int) else 0,
            **more,
        }
        if self.dropped:
            event["log_records_dropped"] = self._reported_drops = self.dropped
        return event

    def _emit(self, record):
        cleaner = _Cleaner()
        message = record.msg
        if not isinstance(message, str):
            message = str(cleaner.value(message))
        if record.args:
            args = record.args
            if isinstance(args, dict):
                args = cleaner.value(args)
            else:
                with_message = self._exception_messages
                args = tuple(
                    type(arg).__name__
                    if isinstance(arg, BaseException) and not with_message
                    # %d and friends need the number, not its redacted form.
                    else arg
                    if type(arg) in (int, float)
                    else cleaner.value(arg)
                    for arg in args
                )
            message = message % args
        event = self._event(record.created, record.levelname, cleaner.text(message), record)

        fields = dict(_context.get())
        fields.update(
            (k, v) for k, v in record.__dict__.items() if k not in _STANDARD and k != _NO_MESSAGE
        )
        fields.update(self._fields)
        attributes = {}
        for key, item in fields.items():
            if key in CORRELATION:
                clean = cleaner.value(item)
                if isinstance(clean, (str, int, float)):
                    event[key] = clean[:256] if isinstance(clean, str) else clean
            elif key not in event:
                attributes[key] = item
        if attributes:
            event["attributes"] = cleaner.value(attributes)

        if record.exc_info and record.exc_info[1] is not None:
            with_message = self._exception_messages and not getattr(record, _NO_MESSAGE, False)
            event["error"] = _exceptions(cleaner, record.exc_info[1], with_message)
        if record.stack_info:
            # logging's own format interleaves source lines; keep the frames.
            frames = [
                line for line in record.stack_info.splitlines() if line.startswith('  File "')
            ]
            event["stack"] = cleaner.text("\n".join(frames))
        if cleaner.truncated:
            event["truncated"] = True
        self._put(event)
        self._report(record, cleaner.patterns)

    def _report(self, record, patterns):
        """Say where a credential was logged, once per call site and pattern.

        Built from fixed text and restricted labels and put straight on the
        queue, so it cannot recurse.
        """
        for pattern in sorted(patterns):
            site = (record.pathname, record.lineno, pattern)
            if site in self._reported_sites or len(self._reported_sites) >= _REPORTED_SITES:
                continue
            event = self._event(
                record.created,
                "ERROR",
                "credential redacted from a log record",
                record,
                error_code="log_redacted",
                attributes={"pattern": pattern},
            )
            if self._put(event):
                self._reported_sites.add(site)

    def _put(self, event, force=False):
        line = _serialise(event)
        with self._condition:
            if self._closed or (len(self._queue) >= self._queue_size and not force):
                self.dropped += 1
                return False
            self._queue.append(line)
            self._condition.notify_all()
        return True

    def _write_loop(self):
        condition, queue = self._condition, self._queue
        broken = False
        while True:
            with condition:
                condition.wait_for(lambda: queue or self._closed)
                if not queue:
                    return
                line = queue.popleft()
                self._writing = True
            view = memoryview(b"\n" + line if broken else line)
            try:
                while view:
                    try:
                        view = view[os.write(self._fd, view) :]
                    except BlockingIOError:
                        select.select((), (self._fd,), ())
                broken = False
            except OSError:
                # A part line may be out; start the next one on a new line.
                broken = True
                self.dropped += 1
            with condition:
                self._writing = False
                condition.notify_all()

    def flush(self):
        """Wait for the queue to reach ``fd``, at most ``flush_timeout``."""
        if self._pid != os.getpid() or self._stalled:
            return
        with self._condition:
            drained = self._condition.wait_for(
                lambda: not self._queue and not self._writing, self._flush_timeout
            )
        # One wait per stall: logging.shutdown() calls flush() and then close().
        self._stalled = not drained

    def close(self):
        if self._pid == os.getpid() and not self._closed:
            if self.dropped > self._reported_drops:
                record = logging.makeLogRecord({"name": __name__, "pathname": __file__})
                self._put(
                    self._event(
                        time.time(),
                        "ERROR",
                        "log records were dropped",
                        record,
                        error_code="log_dropped",
                    ),
                    force=True,
                )
            self.flush()
            with self._condition:
                self._closed = True
                self._condition.notify_all()
        super().close()


def install_hooks(logger, loop=None):
    """Log unhandled exceptions to ``logger`` and return an undo function.

    Covers ``sys``, ``threading`` and, given ``loop``, asyncio. The record names
    the exception type and stack but never its message, which is often built
    from user data. The hook that was there before still runs.
    """

    def log(exception, message):
        if exception is None or isinstance(exception, (KeyboardInterrupt, SystemExit)):
            return
        extra = {_NO_MESSAGE: True, "exception_type": type(exception).__qualname__}
        if isinstance(exception, ImportError):
            name = exception.name
            # A module name comes from code, but __import__ takes any string.
            if (
                type(name) is str
                and len(name) <= 128
                and all(p.isidentifier() for p in name.split("."))
            ):
                extra["missing_module"] = name
        logger.error(
            message, exc_info=(type(exception), exception, exception.__traceback__), extra=extra
        )

    previous_sys, previous_thread = sys.excepthook, threading.excepthook

    def sys_hook(kind, exception, traceback):
        log(exception, "unhandled exception")
        previous_sys(kind, exception, traceback)

    def thread_hook(args):
        log(args.exc_value, "unhandled exception in a thread")
        previous_thread(args)

    sys.excepthook, threading.excepthook = sys_hook, thread_hook
    if loop is not None:
        previous_loop = loop.get_exception_handler()

        def loop_hook(running: asyncio.AbstractEventLoop, context):
            log(context.get("exception"), "unhandled exception in asyncio")
            if previous_loop is None:
                running.default_exception_handler(context)
            else:
                previous_loop(running, context)

        loop.set_exception_handler(loop_hook)

    def uninstall():
        sys.excepthook, threading.excepthook = previous_sys, previous_thread
        if loop is not None:
            loop.set_exception_handler(previous_loop)

    return uninstall
