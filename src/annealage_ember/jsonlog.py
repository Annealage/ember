"""JSON log records with credential redaction, on stdlib ``logging`` (LOG-02).

A host builds one :class:`JsonHandler` on a file descriptor it dedicates to
logs and adds it to the loggers it has checked. Importing this module installs
nothing and writes nothing. A library only calls ``logging.getLogger``.

Messages, exception messages and extra fields are free text. Credentials are
redacted by :func:`redact`, which the collector runs again as a second pass.
Matching is by shape and by name. Whatever follows ``Bearer`` or a scheme in an
authorisation header, or is quoted as a header's value, is redacted. To keep
ordinary diagnostics intact, a value after a name ending ``token``, a signature
or ``key`` parameter, an unquoted header without a scheme or a lowercase
``bearer`` must also look like a credential (see ``_shaped``). A credential in
an unknown format, or short and word-like, gets through. Prompts and project content are not
detected; code must not log them.

A redaction also writes an error record (``error_code`` ``log_redacted``)
naming the logger, file, line and pattern, never the value, once per call site
and pattern per process.

The collector reads each producer's stream through a :class:`StreamRedactor`,
which frames on newlines, redacts whole events again and rejects, without
repeating, anything that is not one.

Logging does not fail the caller or wait for the reader. Records are redacted
and serialised on the calling thread, at a bounded CPU cost, and written by a
daemon thread from a bounded queue. A full queue or a failed write drops the
record and counts it; ``sequence`` numbers show the gap and
``log_records_dropped`` carries the count so far.
``Handler.handleError`` is never used, because it prints the raw message and
arguments. One record can exceed ``PIPE_BUF``, so each descriptor takes one
handler in one process. A forked child's records are dropped until it builds its
own handler on its own descriptor.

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
import sys
import threading
import time
import uuid
from collections import deque
from types import MappingProxyType

__all__ = [
    "JsonHandler",
    "StreamRedactor",
    "redact",
    "bind",
    "bound",
    "in_context",
    "install_hooks",
]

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

# Matched against a field name after _field() has normalised it.
_SECRET_FIELD = re.compile(
    r"(?:api_?keys?|secret_?access_?key|secret_key|private_?key|token|secret|password|passwd"
    r"|signature)$|^(?:authorization|proxy_authorization|cookies?|set_cookie|sig)$"
)


def _field(name):
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower().replace("-", "_")


_NOT_SECRETS = frozenset(("none", "null", "true", "false", "''", '""'))
_AUTH_SCHEME = re.compile(r"(?:bearer|basic|digest|token|apikey)[ \t]+(?P<v>[^\s\"',;]+)", re.I)
# What prose puts after a scheme name.
_SCHEME_WORDS = frozenset(("auth", "authentication", "credentials", "scheme", "token", "tokens"))
_UNQUOTED_WORD = 256
_HEADER_NAME = re.compile(r"authorization|set-cookie|cookie|x-api-key", re.I)
_WORD = re.compile(r"[^\s\"',;]+")


def _shaped(value):
    """Whether ``value`` looks like a credential rather than a word."""
    value = value.strip(" \t.,;:!?")
    if len(value) >= 16:
        return True
    return len(value) >= 6 and (
        any(c.isdigit() or c in "+/=_~@#$%^*" for c in value)
        or (any(c.islower() for c in value) and any(c.isupper() for c in value[1:]))
    )


_NAMES = (
    r"(?:api[_-]?key|secret[_-]?access[_-]?key|secret[_-]?key|token|secret|password|passwd"
    r"|private[_-]?key)"
)

# (pattern id, expression). The secret is group "v" (or "qv" inside quotes) and
# group "n" is the name that introduced it.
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
            r"""(?P<n>authorization|set-cookie|cookie|x-api-key"""
            r"""|(?<![A-Za-z0-9-])(?:[A-Za-z0-9]{1,32}-){1,6}(?:token|secret))"""
            r"""(?:\\?["'])?[ \t]*[:=][ \t]*"""
            r"""(?:b?(?P<q>\\?["'])(?P<qv>[^\r\n]*?)(?P=q)"""
            r"""|(?=(?P<v>[^ \t\r\n]{1,%d}(?:[ \t]+[^ \t\r\n]{1,%d})?)))"""
            % (_UNQUOTED_WORD, _UNQUOTED_WORD),
            re.I,
        ),
        ("bearer", r"\b(?P<n>(?i:bearer))[ \t]+(?P<v>[A-Za-z0-9._~+/=-]+)", 0),
        (
            "key_prefix",
            r"(?<![A-Za-z0-9])(?P<v>(?:sk_live_|glpat-|sk-|gh[pousr]_|github_pat_|xox[abposr]-|tskey-|hf_)[A-Za-z0-9_-]{16,}"
            r"|A[KS]IA[0-9A-Z]{16}|AIza[A-Za-z0-9_-]{35})",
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
            r"""(?P<n>""" + _NAMES + r"""|signature|credential|(?<=[?&])(?:sig|key))="""
            r"""(?P<v>[^\s"'&;,)}<>]+)""",
            re.I,
        ),
        (
            "quoted_assignment",
            r"""(?P<n>""" + _NAMES + r""")"""
            r"""(?:\\?["'][ \t]*[:=][ \t]*|[ \t]*[:=][ \t]*(?=b?\\?["']))"""
            r"""b?(?P<q>\\?["'])(?P<v>(?:\\[^\r\n]|(?!(?P=q))[^\\\r\n])+)""",
            re.I,
        ),
        (
            "labelled",
            r"""(?P<n>""" + _NAMES + r"""):[ \t]+(?P<v>[^\s"'&;,)}<>{\[]+)""",
            re.I,
        ),
        (
            "argv",
            r"""["']--(?:[a-z0-9]{1,32}-){0,4}(?P<n>api-?key|token|secret|password)["'],[ \t]*"""
            r"""b?(?P<q>["'])(?P<v>(?:(?!(?P=q))[^\r\n])+)""",
            re.I,
        ),
        (
            "pair",
            r"""\([ \t]*b?["'](?P<n>authorization|set-cookie|cookie|x-api-key)["'],[ \t]*"""
            r"""b?(?P<q>["'])(?P<v>(?:(?!(?P=q))[^\r\n])+)""",
            re.I,
        ),
        (
            "cli_argument",
            r"""--(?:[a-z0-9]{1,32}-){0,4}(?P<n>api-?key|token|secret|password)[ \t]+(?P<v>[^\s"'-][^\s"']*)""",
            re.I,
        ),
    )
)


def _is_secret(pattern, name, value, quoted):
    """Whether what a pattern found is worth redacting.

    ``name`` is what introduced the value, as written.
    """
    if not value or value.startswith(_REDACTED) or value.lower() in _NOT_SECRETS:
        return False
    if pattern == "bearer":
        # The scheme as a header spells it; lowercase is usually prose.
        # realm="..." and error="..." are a challenge, not a credential.
        return (
            value.strip(".").lower() not in _SCHEME_WORDS
            and not value.startswith(("realm=", "error="))
            and (name != "bearer" or _shaped(value))
        )
    name = name.lower()
    if pattern == "header":
        scheme = name.endswith("authorization") and _AUTH_SCHEME.match(value)
        if scheme and scheme["v"].strip(".").lower() not in _SCHEME_WORDS:
            return True
        if quoted:
            return True
        if name.endswith("cookie") and "=" in value:
            return True
        words = value.split(None, 1)
        return bool(words) and _shaped(words[0])
    if pattern in ("labelled", "cli_argument") or (
        name.endswith(("token", "sig", "signature", "credential")) or name == "key"
    ):
        return _shaped(value)
    return True


def _header_end(name, text, start):
    """Where the secret of an unquoted header that starts at ``start`` ends."""
    if name.endswith("authorization"):
        scheme = _AUTH_SCHEME.match(text, start)
        # Digest has several parameters; the others are one word.
        if scheme and not scheme[0].lower().startswith("digest"):
            return scheme.end()
    elif not name.endswith("cookie"):
        word = _WORD.match(text, start)
        return word.end() if word else start
    newline = text.find("\n", start)
    return len(text) if newline < 0 else newline


def _names_next(item, sequence):
    if item.startswith("--"):
        return "=" not in item and bool(_SECRET_FIELD.search(_field(item[2:])))
    return len(sequence) == 2 and bool(_HEADER_NAME.fullmatch(item))


class _Cleaner:
    """One bounded redaction pass: shared size budget and the patterns hit."""

    def __init__(
        self, nodes=_NODES, depth=_DEPTH, string_chars=_STRING_CHARS, exception_messages=True
    ):
        self._exception_messages = exception_messages
        self.patterns = set()
        self.truncated = False
        self._nodes = nodes
        self._depth = depth
        self._string_chars = string_chars
        self._chars = _SCAN_TOTAL

    def text(self, value, limit=None):
        limit = limit or self._string_chars
        allowed = min(_SCAN_CHARS, self._chars)
        if len(value) > allowed:
            # Cut at whitespace so that no credential is left half there,
            # too short for its pattern to match.
            self.truncated = True
            cut = max(value.rfind(" ", 0, allowed), value.rfind("\n", 0, allowed))
            value = value[:cut] if cut > 0 else "<oversized>"
        self._chars -= min(len(value), self._chars)
        for name, pattern in _PATTERNS:
            value = self._apply(name, pattern, value)
        if len(value) > limit:
            self.truncated = True
            value = value[:limit]
        return value

    def _apply(self, name, pattern, value):
        kept, done = [], 0
        for match in pattern.finditer(value):
            groups = match.groupdict()
            group = "v" if groups["v"] is not None else "qv"
            start, end = match.span(group)
            introduced = groups.get("n") or ""
            if start < done or not _is_secret(name, introduced, match[group], group == "qv"):
                continue
            if name == "header" and group == "v":
                end = _header_end(introduced.lower(), value, start)
            kept += (value[done:start], _REDACTED)
            done = end
            self.patterns.add(name)
        return "".join((*kept, value[done:])) if done else value

    def value(self, value, depth=0):
        """``value`` as redacted JSON data. Calls no method of an unknown type."""
        self._nodes -= 1
        if self._nodes < 0 or depth > self._depth:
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
                field = _field(key)
                if (
                    _SECRET_FIELD.search(field)
                    and isinstance(item, (str, bytes, dict, list, tuple))
                    and item
                    and item != _REDACTED
                    # Token counts share the name.
                    and not (
                        isinstance(item, dict)
                        and all(isinstance(v, (int, float)) for v in dict.values(item))
                    )
                    # next_token and the like are often cursors; x_..._token is a header.
                    and not (
                        field.endswith("token")
                        and not field.startswith(("x_", "cf_"))
                        and isinstance(item, str)
                        and not _shaped(item)
                    )
                ):
                    self.patterns.add("field")
                    out[key] = _REDACTED
                else:
                    out[key] = self.value(item, depth + 1)
            return out
        if isinstance(value, (list, tuple, set, frozenset)):
            out = []
            secret_next = False
            for item in value:
                if self._nodes <= 0:
                    self.truncated = True
                    break
                # An argv flag or a header pair names the value after it.
                if secret_next and isinstance(item, (str, bytes)) and item:
                    self.patterns.add("field")
                    out.append(_REDACTED)
                    secret_next = False
                    continue
                secret_next = isinstance(item, str) and _names_next(item, value)
                out.append(self.value(item, depth + 1))
            return out
        if type(value) in (pathlib.PosixPath, pathlib.WindowsPath, pathlib.PurePosixPath):
            return self.text(str(value))
        if isinstance(value, BaseException):
            if not self._exception_messages:
                return type(value).__name__
            return self.exception_message(value)
        if type(value) is uuid.UUID:
            return str(value)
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
    # Node and depth room for a whole event, so that a second pass keeps it.
    cleaner = _Cleaner(nodes=RECORD_BYTES, depth=16)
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
        # An async generator can be closed from another context than it began in.
        with contextlib.suppress(ValueError):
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


def _label(value, cleaner=None):
    """Names, paths and configured labels: redacted and restricted.

    Pass the record's ``cleaner`` for a redaction here to be reported.
    """
    clean = (cleaner or _Cleaner()).text(str.__str__(value) if isinstance(value, str) else "")
    return re.sub(r"[^A-Za-z0-9_./<>\[\] -]", "?", clean)[-256:]


def _source(service, component, environment):
    values = {"service": service, "component": component, "environment": environment}
    return {key: _label(value)[:64] for key, value in values.items()}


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
        entry = {
            "type": _label(kind.__qualname__, cleaner),
            "module": _label(kind.__module__, cleaner),
        }
        if with_message:
            entry["message"] = cleaner.exception_message(exception)
        frames = deque(maxlen=_FRAMES)
        traceback = exception.__traceback__
        while traceback is not None:
            code = traceback.tb_frame.f_code
            frames.append(
                {
                    "file": _label(code.co_filename, cleaner),
                    "line": traceback.tb_lineno,
                    "function": _label(code.co_name, cleaner),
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
    for cut in (None, "attributes", "stack", "message", "frames", "error"):
        if cut == "message":
            event["message"] = event["message"][:1024]
        elif cut == "frames":
            if "error" not in event:
                continue
            # Keep what went wrong and where it was raised.
            entries = event["error"] if isinstance(event["error"], list) else []
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if isinstance(entry.get("stack"), list):
                    entry["stack"] = entry["stack"][-4:]
                if isinstance(entry.get("message"), str):
                    entry["message"] = entry["message"][:512]
        elif cut is not None:
            if cut not in event:
                continue
            del event[cut]
        if cut is not None:
            event["truncated"] = True
        line = (json.dumps(event, separators=(",", ":")) + "\n").encode()
        if len(line) <= RECORD_BYTES:
            return line
    # Still too big, from the other fields: keep only bounded ones.
    short = {
        key: _label(event.get(key))[:64]
        for key in ("service", "component", "environment", "instance")
    }
    sequence = event.get("sequence")
    short.update(
        schema_version=SCHEMA_VERSION,
        timestamp=_timestamp(time.time()),
        severity="ERROR",
        message="log record too large",
        error_code="log_oversized",
        sequence=sequence if type(sequence) is int and 0 <= sequence < 2**64 else 0,
        truncated=True,
    )
    return (json.dumps(short, separators=(",", ":")) + "\n").encode()


class StreamRedactor:
    """The collector's pass over one producer's byte stream.

    The caller bounds the size of each chunk it reads.

    :meth:`feed` returns the lines that are safe to store: each complete event,
    redacted again, followed by an error record the first time this stream's
    call site and pattern need it. A line that is over ``RECORD_BYTES`` or is
    not an event is replaced by a fixed ``log_rejected`` record. Nothing of an
    unfinished line is returned. The envelope is not validated, and ``service``,
    ``logger``, ``file`` and ``line`` remain the producer's claims; the caller
    attaches tenancy and workload identity. ``reported`` may be one set shared
    by several streams.
    """

    def __init__(self, *, service, environment, component="collector", reported=None):
        self._source = _source(service, component, environment)
        self._instance = uuid.uuid4().hex
        self._sequence = 0
        self._reported = set() if reported is None else reported
        self._buffer = b""
        self._oversized = False

    def feed(self, chunk):
        *lines, rest = (self._buffer + chunk).split(b"\n")
        out = []
        for line in lines:
            if self._oversized:
                self._oversized = False
            elif line:
                out.extend(self._line(line))
        if self._oversized:
            rest = b""
        elif len(rest) >= RECORD_BYTES:
            # Report it once and skip to the next newline.
            out.append(self._own("log line rejected", "log_rejected"))
            self._oversized, rest = True, b""
        self._buffer = rest
        return out

    def close(self):
        """A stream that ends inside a line lost an event."""
        partial, self._buffer = self._buffer, b""
        return [self._own("log line rejected", "log_rejected")] if partial else []

    def _own(self, message, error_code, **more):
        self._sequence += 1
        return _serialise(
            {
                "schema_version": SCHEMA_VERSION,
                "timestamp": _timestamp(time.time()),
                "severity": "ERROR",
                **self._source,
                "message": message,
                "instance": self._instance,
                "sequence": self._sequence,
                "error_code": error_code,
                **more,
            }
        )

    def _line(self, line):
        try:
            if len(line) >= RECORD_BYTES:
                raise ValueError("oversized")
            event = json.loads(line)
            if not isinstance(event, dict) or not isinstance(event.get("message"), str):
                raise ValueError("not an event")
            # Room for any event a JsonHandler can have written.
            cleaner = _Cleaner(nodes=RECORD_BYTES, depth=16, string_chars=RECORD_BYTES)
            clean = cleaner.value(event)
            if cleaner.truncated:
                clean["truncated"] = True
            out = [_serialise(clean)]
            where = {key: _label(clean.get(key)) for key in ("logger", "file")}
            number = clean.get("line")
            where["line"] = number if type(number) is int else 0
            for pattern in sorted(cleaner.patterns):
                site = (_label(clean.get("service")), where["file"], where["line"], pattern)
                if site in self._reported or len(self._reported) >= _REPORTED_SITES:
                    continue
                self._reported.add(site)
                out.append(
                    self._own(
                        "credential redacted by the collector",
                        "log_redacted",
                        producer_service=_label(clean.get("service")),
                        attributes={"pattern": pattern},
                        **where,
                    )
                )
            return out
        except Exception:
            return [self._own("log line rejected", "log_rejected")]


class JsonHandler(logging.Handler):
    """Write redacted JSON events to ``fd`` from a background thread.

    ``fd`` stays owned by the host; the handler writes to a duplicate, which it
    closes after :meth:`close`. A line already being written can still finish
    later, and what is queued when ``close`` times out is dropped. ``fields`` are fixed correlation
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
        # Our own descriptor: the number the host closes may be reused at once.
        self._fd = os.dup(fd)
        self._source = _source(service, component, environment)
        self._fields = fields
        self._exception_messages = exception_messages
        self._queue_size = queue_size
        self._flush_timeout = flush_timeout
        self._closed = False
        self._start()

    def _start(self):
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
            # A forked child shares the descriptor and has no writer thread.
            self.dropped += 1
            return False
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

    def _event(self, created, severity, message, record, cleaner=None, **more):
        self._sequence += 1
        event = {
            "schema_version": SCHEMA_VERSION,
            "timestamp": _timestamp(created),
            "severity": severity,
            **self._source,
            "message": message,
            "instance": self._instance,
            "sequence": self._sequence,
            "logger": _label(record.name, cleaner),
            "file": _label(record.pathname, cleaner),
            "line": record.lineno if isinstance(record.lineno, int) else 0,
            **more,
        }
        if self.dropped:
            event["log_records_dropped"] = self._reported_drops = self.dropped
        return event

    def _emit(self, record):
        cleaner = _Cleaner(exception_messages=self._exception_messages)
        message = record.msg
        if not isinstance(message, str):
            message = str(cleaner.value(message))
        if record.args:
            args = record.args
            if isinstance(args, dict):
                args = cleaner.value(args)
            else:
                args = tuple(
                    # %d and friends need the number, not its redacted form.
                    arg if type(arg) in (int, float) else cleaner.value(arg)
                    for arg in args
                )
            message = message % args
        event = self._event(
            record.created, record.levelname, cleaner.text(message), record, cleaner
        )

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
        self._report(record, cleaner.patterns, {k: event[k] for k in CORRELATION & event.keys()})

    def _report(self, record, patterns, correlation):
        """Say where a credential was logged, once per call site and pattern.

        It carries the correlation fields of that first record.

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
                **{**correlation, "error_code": "log_redacted"},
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
                    os.close(self._fd)
                    return
                line = queue.popleft()
                self._writing = True
            view = memoryview(b"\n" + line if broken else line)
            try:
                while view:
                    try:
                        view = view[os.write(self._fd, view) :]
                    except BlockingIOError:
                        # A non-blocking descriptor; select() fails above 1023.
                        time.sleep(0.01)
                broken = False
            except OSError:
                # A part line may be out; start the next one on a new line.
                broken = True
                self.dropped += 1
            with condition:
                self._writing = self._stalled = False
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
                self.dropped += len(self._queue)
                self._queue.clear()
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
        if not logger.isEnabledFor(logging.ERROR):
            return
        # Built here so that file and line name the raising frame, not this one.
        path, line, function = "(unknown file)", 0, None
        traceback = exception.__traceback__
        while traceback is not None:
            code = traceback.tb_frame.f_code
            path, line, function = code.co_filename, traceback.tb_lineno, code.co_name
            traceback = traceback.tb_next
        exc_info = (type(exception), exception, exception.__traceback__)
        logger.handle(
            logger.makeRecord(
                logger.name, logging.ERROR, path, line, message, (), exc_info, function, extra
            )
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
