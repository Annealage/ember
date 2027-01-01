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
``bearer`` must also look like a credential (see ``_shaped``). An unquoted
header value with parameters, lists or quotes, and a cookie, is redacted to the
end of its line. A short number or count after a token name is left alone. A
credential in an unknown format, or short and word-like, gets through. Prompts
and project content are not detected; code must not log them.

A record that needed redaction also writes one error record (``error_code``
``log_redacted``), however many values were replaced, naming the logger, file,
line and the ids of the patterns that matched, never a value. The collector adds
one of its own only when it replaces something the producer had not.

The alert follows its record into the same bounded queue, so under pressure it
can be dropped like any other record; it is then counted in
``log_records_dropped`` and leaves a ``sequence`` gap.

The collector reads each producer's stream through a :class:`StreamRedactor`,
which frames on newlines, redacts whole events again and rejects, without
repeating, anything that is not one.

A host whose log reader can restart, such as a resident pod's, names a Unix
stream socket instead: :class:`JsonSocketHandler` connects from the writer
thread and reconnects for as long as the process lives.
:func:`handler_from_env` picks between the two from the launcher's variables. A
non-empty ``ANNEALAGE_LOG_FD`` wins, even if it is unusable; otherwise
``ANNEALAGE_LOG_SOCKET`` is an absolute socket path of at most 107 bytes. Both
are removed from the environment, so a subprocess gets a log stream only when
the host passes one to it.

The launcher of a job can also set ``ANNEALAGE_LOG_GENERATION``,
``ANNEALAGE_LOG_IMAGE_DIGEST`` (``name@sha256:`` and 64 hex digits),
``ANNEALAGE_LOG_REQUEST_ID`` and ``ANNEALAGE_LOG_TRACEPARENT`` (W3C version
00, giving ``trace_id`` and ``span_id``). :func:`handler_from_env` removes them
and puts those that are well formed on every record; a caller's own value wins.

Each socket connection carries whole records from one process, with the same
``instance`` and a rising ``sequence`` across connections. A write that fails or
stalls ends the connection. A record the reader has part of is dropped and
counted; one it has none of is sent on the next connection. Nothing is
acknowledged, so records a dead reader had not read are lost uncounted and show
only as a ``sequence`` gap. Records wait in the bounded queue while there is no
listener, and nothing is spooled to disk.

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
import socket
import stat
import sys
import threading
import time
import uuid
from collections import deque
from types import MappingProxyType

__all__ = [
    "JsonHandler",
    "JsonSocketHandler",
    "handler_from_env",
    "LOG_FD",
    "LOG_SOCKET",
    "StreamRedactor",
    "RECORD_BYTES",
    "redact",
    "bind",
    "bound",
    "in_context",
    "install_hooks",
]

SCHEMA_VERSION = 1
#: The launcher's variables: a descriptor it opened, or a socket to connect to.
LOG_FD = "ANNEALAGE_LOG_FD"
LOG_SOCKET = "ANNEALAGE_LOG_SOCKET"
_SOCKET_PATH_BYTES = 107  # sun_path on Linux, less the NUL
_NOSIGNAL = getattr(socket, "MSG_NOSIGNAL", 0)
#: A variable's pattern, and the fields its groups fill.
_ENV_FIELDS = tuple(
    (variable, re.compile(pattern), fields)
    for variable, pattern, fields in (
        ("ANNEALAGE_LOG_GENERATION", r"([A-Za-z0-9._-]{1,64})", ("generation",)),
        (
            "ANNEALAGE_LOG_IMAGE_DIGEST",
            r"(?=.{1,256}$)([a-z0-9][a-z0-9._:/-]*@sha256:[0-9a-f]{64})",
            ("image_digest",),
        ),
        ("ANNEALAGE_LOG_REQUEST_ID", r"([A-Za-z0-9._:-]{1,128})", ("request_id",)),
        (
            "ANNEALAGE_LOG_TRACEPARENT",
            r"00-(?!0{32})([0-9a-f]{32})-(?!0{16})([0-9a-f]{16})-[0-9a-f]{2}",
            ("trace_id", "span_id"),
        ),
    )
)
RECORD_BYTES = 16 * 1024
_STRING_CHARS = 8 * 1024
_SCAN_CHARS = 64 * 1024
_SCAN_TOTAL = 256 * 1024
_NODES = 500
_DEPTH = 6
_KEY_CHARS = 128
_FRAMES = 32
_EXCEPTIONS = 10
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
    r"(?:api_?keys?|secret_?access_?key|secret_key|private_?key|tokens?|secrets?|password|passwd|passphrases?|pwd"
    r"|credentials?|signature)$|^(?:authorization|proxy_authorization|cookies?|set_cookie|sig)$"
)
# Names that also introduce counts, cursors and prose, so the value must look secret.
_VAGUE_FIELDS = ("token", "tokens", "credential", "credentials", "signature", "sig")


def _field(name):
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower().replace("-", "_")


# Nothing quantified may sit beside another that matches the same "[": this runs
# on every replaced span.
_ALREADY = re.compile(
    r"(?:\[*(?:bearer|basic|digest|token|apikey)[ \t]+)?\[+redacted\]+[.,;]?", re.I
)
# A value redacted already, perhaps still inside the brackets around it.
_PLACEHOLDER = re.compile(r"[\[({]{0,4}" + re.escape(_REDACTED))
_ESCAPED_QUOTE = re.compile(r"""\\["']""")
# All that may follow a header's quoted value without being more of the header.
_CLOSERS = re.compile(r"[ \t\r)\]}.,;]*(?![^\n])")
_PATH_STARTS = ("/", "~", ".", "$", "`")
_MORE = re.compile(r"[ \t]+\S")
_DRIVE = re.compile(r"[A-Za-z]:[\\/]")
# Ends the text before a "pwd" that is part of a longer name, such as db_pwd.
_PREFIX = re.compile(
    r"[A-Za-z0-9][_-]?(?<!\A[Oo][Ll][Dd])(?<!\A[Oo][Ll][Dd]_)"
    r"(?<![^A-Za-z0-9][Oo][Ll][Dd])(?<![^A-Za-z0-9][Oo][Ll][Dd]_)\Z"
)
_NOT_SECRETS = frozenset(("none", "null", "true", "false", "''", '""'))
_AUTH_SCHEME = re.compile(
    r"""(?:bearer|basic|digest|token|apikey)[ \t]+(?:\\?["'])?(?P<v>[^\s"',;]+)""", re.I
)
# What prose puts after a scheme name.
_SCHEME_WORDS = frozenset(("auth", "authentication", "credentials", "scheme", "token", "tokens"))
_UNQUOTED_WORD = 256
_HEADERS = (
    r"(?:proxy-)?authorization|set-cookie|cookie|x-api-key"
    r"|(?<![A-Za-z0-9-])(?:[A-Za-z0-9]{1,32}-){1,6}(?:token|secret)"
)
_HEADER_NAME = re.compile(_HEADERS, re.I)
_WORD = re.compile(r"[^\s\"',;]+")
# The inside of a string quoted by group "q". An escape never swallows the closing
# quote, and \\\" is a quote inside a string that was escaped twice.
_QUOTED = r"""(?:\\{3}["']|(?!(?P=q))(?:(?!\\{3}["'])\\[^\r\n]|[^\\\r\n]))"""
# A quoted string, and the colon after it when it is a key.
_STRING = re.compile(r"""(["'])((?:(?!\1)[^\\\r\n])*)\\?\1([ \t]*:)?""")
_COUNT = re.compile(r"(?:[a-z_]+=)?[0-9][0-9_.,/%]{0,14}[kKmM]?")


def _shaped(value):
    """Whether ``value`` looks like a credential rather than a word."""
    value = value.strip(" \t.,;:!?")
    if len(value) >= 16:
        return True
    return len(value) >= 6 and (
        any(c.isdigit() or c in "+/=_~@#$%^*" for c in value)
        or (any(c.islower() for c in value) and any(c.isupper() for c in value[1:]))
    )


def _plain(value):
    """Whether no leaf of ``value`` looks like a credential. A large one is not searched."""
    pending = [value]
    for _ in range(_NODES):
        if not pending:
            return True
        item = pending.pop()
        if item is None or isinstance(item, (int, float)):
            continue
        if isinstance(item, str):
            if _shaped(item):
                return False
        elif isinstance(item, (dict, list, tuple, set, frozenset)) and len(item) <= _NODES:
            pending.extend(dict.values(item) if isinstance(item, dict) else item)
        else:
            return False
    return not pending


_NAMES = (
    r"(?:api[_-]?key|secret[_-]?access[_-]?key|secret[_-]?key|token|secret|password|passwd"
    r"|passphrase|pwd|private[_-]?key)"
)
_FLAG = r"""--(?:[a-z0-9]{1,32}[-_]){0,4}(?P<n>""" + _NAMES + r""")"""
_PLURAL_NAMES = r"""(?:""" + _NAMES + r"""|credential)s?"""

# What Python prints or writes ahead of a string's opening quote: b'..', rb"..",
# bytearray(b'..'). It is left in place and the quoted text redacted.
_CALL = r"(?:(?:bytearray|bytes|memoryview)\()?"
_LITERAL = _CALL + r"[bBrRuUfF]{0,2}"
# A bytes literal, as repr() writes one.
_BYTES = _CALL + r"[rR]?[bB][rR]?"
# Keeps an unquoted value from being such a prefix, which would leave the secret.
_NOT_LITERAL = r"(?![\[(]{0,4}" + _LITERAL + r"""\\{0,3}["'])"""
_LITERAL_OPEN = re.compile(_LITERAL + r"""\\{0,3}["']""")
# What can stand between a name and its value's placeholder.
_OPENERS = re.compile(r"""[\[({]{0,4}""" + _LITERAL + r"""(?:\\{0,3}["'])?""")
_CALL_PARTS = frozenset(
    word[:n] for word in ("bytearray(", "bytes(", "memoryview(") for n in range(1, len(word) + 1)
)


def _cut_placeholder(rest):
    """Whether ``rest``, the end of a text, holds only what the size limit left
    of a redacted value: openers and the start of the placeholder."""
    # A cut inside an escaped quote leaves its backslashes.
    rest = rest.rstrip("\\")
    if rest.lstrip("[({") in _CALL_PARTS:
        return True
    # With and without openers: the "r" of "[[re" also reads as a prefix.
    for tail in (rest, rest[_OPENERS.match(rest).end() :]):
        bare = tail.lstrip("[({")
        # In "[[red" the brackets stripped include the placeholder's own.
        if _REDACTED.startswith(tail) or (bare != tail and _REDACTED[1:].startswith(bare)):
            return True
    return False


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
        # Words follow one another, so _apply() takes the rest of the line, and
        # this runs before the key patterns can cut one word out.
        (
            "passphrase",
            r"""(?P<n>passphrase)s?[ \t]*(?::=|=|:(?!=))[ \t]*(?=(?P<v>[^\s"'\[{(<]{1,256}))""",
            re.I,
        ),
        (
            "header",
            r"""(?P<n>""" + _HEADERS + r""")"""
            r"""(?:\\?["'])?[ \t]*(?::=|=|:(?!=))[ \t]*"""
            r"""(?:b?(?P<q>\\?["'])(?P<qv>""" + _QUOTED + r"""*)(?P=q)(?!;)"""
            r"""|(?=(?P<v>[^ \t\r\n]{1,%d}(?:[ \t]+[^ \t\r\n]{1,%d})?)))"""
            % (_UNQUOTED_WORD, _UNQUOTED_WORD),
            re.I,
        ),
        # Before the plain form, which stops at the first unusual byte.
        (
            "bearer",
            r"""\b(?P<n>(?i:bearer))[ \t]+"""
            + _BYTES
            + r"""(?P<q>\\?["'])(?P<v>"""
            + _QUOTED
            + r"""+)""",
            0,
        ),
        (
            "bearer",
            r"\b(?P<n>(?i:bearer))[ \t]+(?!(?i:bearer)[ \t])(?P<v>"
            + _NOT_LITERAL
            + r"[A-Za-z0-9._~+/=-]+)",
            0,
        ),
        (
            "key_prefix",
            r"(?<![A-Za-z0-9])(?P<v>(?:sk_live_|glpat-|sk-|gh[pousr]_|github_pat_|xox[abposr]-|tskey-|hf_)[A-Za-z0-9_-]{16,}"
            r"|(?:sk_test_|rk_live_|rk_test_)[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9+/=]{16,}"
            r"|npm_[A-Za-z0-9]{30,}|pypi-AgE[A-Za-z0-9_-]{16,}"
            r"|A[KS]IA[0-9A-Z]{16}|AIza[A-Za-z0-9_-]{35})",
            0,
        ),
        (
            "jwt",
            r"(?<![A-Za-z0-9_-])(?P<v>eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*)",
            0,
        ),
        ("url_password", r"""://[^/\s:@"']{0,256}:(?P<v>[^/\s@"']{1,512})(?=@)""", 0),
        # A token given as the whole user name; "git@host" is too short to match.
        (
            "url_userinfo",
            r"""://(?=[^/?#\s:@"'0-9]{0,512}[0-9])(?P<v>[^/?#\s:@"']{16,512})(?=(?::[^/\s@"']{0,512})?@)""",
            0,
        ),
        (
            "assignment",
            r"""(?P<n>""" + _PLURAL_NAMES + r"""|signature|(?<=[?&])(?:sig|key))="""
            r"""(?P<v>""" + _NOT_LITERAL + r"""[^\s"'&;,)}<>]+)""",
            re.I,
        ),
        (
            "collection",
            r"""(?P<n>""" + _PLURAL_NAMES + r""")(?:\\?["'])?[ \t]*(?::=|=|:(?!=))[ \t]*"""
            r"""(?:[\[({][ \t]*){1,4}(?P<v>[^\[\](){}\r\n]+)""",
            re.I,
        ),
        (
            "quoted_assignment",
            # "signature" only as bytes: a quoted one is usually a function's.
            r"""(?P<n>"""
            + _PLURAL_NAMES
            + r"""|signature(?=(?:\\?["'])?[ \t]*(?::=|=|:)[ \t]*"""
            + _BYTES
            + r"""\\?["']))"""
            r"""(?:\\?["'][ \t]*(?::=|=|:(?!=))[ \t]*|[ \t]*(?::=|=|:(?!=))[ \t]*(?="""
            + _LITERAL
            + r"""\\?["']))"""
            + _LITERAL
            + r"""(?P<q>\\?["'])(?P<t>(?:(?P=q){2})?)(?P<v>"""
            + _QUOTED
            + r"""+)""",
            re.I,
        ),
        (
            "labelled",
            r"""(?P<n>""" + _PLURAL_NAMES + r""")(?:[ \t]*:=?[ \t]*|[ \t]+=[ \t]*|=[ \t]+)"""
            r"""(?P<v>[^\s"'&:=;,)}<>{\[][^\s"'&;,)}<>{\[]*)""",
            re.I,
        ),
        (
            "argv",
            r"""["']"""
            + _FLAG
            + r"""["'],[ \t]*"""
            + _LITERAL
            + r"""(?P<q>["'])(?P<v>"""
            + _QUOTED
            + r"""+)""",
            re.I,
        ),
        (
            "pair",
            r"""[(\[][ \t]*b?["'](?P<n>"""
            + _HEADERS
            + r""")["'],[ \t]*"""
            + _LITERAL
            + r"""(?P<q>["'])(?P<v>"""
            + _QUOTED
            + r"""+)""",
            re.I,
        ),
        (
            "cli_argument",
            _FLAG
            + r"""[ \t]+"""
            + _LITERAL
            + r"""(?P<q>\\?["'])(?P<v>(?!--)"""
            + _QUOTED
            + r"""+)""",
            re.I,
        ),
        (
            "cli_argument",
            _FLAG + r"""[ \t]+(?P<v>""" + _NOT_LITERAL + r"""[^\s"'-][^\s"']*)""",
            re.I,
        ),
    )
)


def _pair_value(value):
    """Whether the second of a (header name, value) pair is a value and not a word."""
    return " " in value or "=" in value or _shaped(value)


def _is_secret(pattern, name, value, quoted):
    """Whether what a pattern found is worth redacting.

    ``name`` is what introduced the value, as written.
    """
    # A placeholder cut short by the size limit is still one.
    if not value or _PLACEHOLDER.match(value) or _REDACTED.startswith(value):
        return False
    if value.lower() in _NOT_SECRETS:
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
    if pattern == "passphrase":
        return value.lower().rstrip(".,;") not in _NOT_SECRETS
    # A bare "pwd" is as often the working directory.
    if name == "pwd" and (value.startswith(_PATH_STARTS) or _DRIVE.match(value)):
        return False
    if pattern == "header":
        # Never left to a narrower pattern, which would keep the rest of the line.
        opened = _LITERAL_OPEN.match(value)
        if opened:
            # An open quote and the placeholder is what an earlier pass left.
            return value[opened.end() :] != _REDACTED
        scheme = name.endswith("authorization") and _AUTH_SCHEME.match(value)
        if scheme and scheme["v"].strip(".").lower() not in _SCHEME_WORDS:
            return True
        if quoted:
            return True
        words = value.split(None, 1)
        # "Key <value>" and other schemes that are not listed put it second.
        if name.endswith("authorization"):
            return any(_shaped(word) for word in words)
        return bool(words) and _shaped(words[0])
    if pattern == "pair":
        return _pair_value(value)
    if pattern == "collection":
        return any(not key and _shaped(text) for _, text, key in _STRING.findall(value))
    # An identifier after a label is usually what went missing: DATABASE_URL, end_of_file.
    if pattern == "labelled" and re.fullmatch(r"[a-z_]+|[A-Z_]+", value.rstrip(".:!?")):
        return False
    vague = name.endswith(_VAGUE_FIELDS) or name in ("key", "pwd")
    # max_tokens=200_000 and "tokens: input=1200" are counts, not tokens.
    if vague and _COUNT.fullmatch(value):
        return False
    if vague or pattern in ("labelled", "cli_argument"):
        return _shaped(value)
    return True


def _header_end(name, text, start):
    """Where the secret of an unquoted header that starts at ``start`` ends.

    Only a single word followed by space is cut out. Parameters, lists,
    quotes and cookies take the rest of the line.
    """
    word = None
    if name.endswith("authorization"):
        scheme = _AUTH_SCHEME.match(text, start)
        if scheme and not scheme[0].lower().startswith("digest"):
            word = scheme
    elif not name.endswith("cookie"):
        word = _WORD.match(text, start)
    if word:
        end = word.end()
        secret = word["v"] if word.re is _AUTH_SCHEME else word[0]
        if (end == len(text) or text[end] in " \t\r\n") and "=" not in secret.rstrip("="):
            return end
    newline = text.find("\n", start)
    return len(text) if newline < 0 else newline


def _directory(field, value):
    """Whether the value of a field or flag "pwd" is a working directory, or too short to judge."""
    if field not in ("pwd", "oldpwd", "old_pwd"):
        return False
    if isinstance(value, pathlib.PurePath):
        return True
    return isinstance(value, str) and (
        not _shaped(value) or value.startswith(_PATH_STARTS) or _DRIVE.match(value) is not None
    )


def _names_next(item, following, sequence):
    """Whether ``item``, an argv flag or a header name, makes ``following`` a secret."""
    # A longer item is no name, and is not worth normalising.
    if len(item) > _KEY_CHARS or not isinstance(following, (str, bytes)) or not following:
        return False
    flag = item.startswith("--")
    if flag:
        field = _field(item[2:])
        if "=" in item or not _SECRET_FIELD.search(field) or _directory(field, following):
            return False
    elif len(sequence) != 2 or not _HEADER_NAME.fullmatch(item):
        return False
    head = following[:_KEY_CHARS]
    if isinstance(head, bytes):
        head = head.decode("latin-1")
    return not head.startswith("--") if flag else _pair_value(head)


class _Cleaner:
    """One bounded redaction pass: shared size budget and the patterns hit."""

    def __init__(
        self,
        nodes=_NODES,
        depth=_DEPTH,
        string_chars=_STRING_CHARS,
        exception_messages=True,
        rereading=False,
    ):
        # A second pass, over text a producer redacted and may then have cut.
        self._rereading = rereading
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
        # End of a line already searched for a cookie's "=", to stay linear.
        plain = 0
        for match in pattern.finditer(value):
            groups = match.groupdict()
            group = "v" if groups["v"] is not None else "qv"
            start, end = match.span(group)
            introduced = groups.get("n") or ""
            if start < done:
                continue
            unquoted_header = name == "header" and group == "v"
            if introduced.lower() == "pwd":
                at = match.start("n")
                if _PREFIX.search(value, max(0, at - 5), at):
                    introduced = "db_pwd"
            # A producer's cut can leave "password=b'[redac". Only on a second
            # pass: elsewhere "password=bytes" is a password.
            if self._rereading and len(value) - start <= 40 and _cut_placeholder(value[start:]):
                continue
            # Backslashes leave it open where the value ends (b'..' inside JSON,
            # a value ending in "\\"), so the rest of the line goes.
            ambiguous = bool(groups.get("q")) and (
                value.endswith("\\", start, end)
                or _ESCAPED_QUOTE.search(value, start, end) is not None
            )
            # Likewise a triple quote that nothing closes, unless an earlier
            # pass left it so.
            ambiguous = ambiguous or (
                bool(groups.get("t"))
                and not value.startswith(groups["q"] * 3, end)
                and not _cut_placeholder(value[start:end])
            )
            # "Cookie: b'first' second": a header written as a line goes on past
            # its quotes. A quoted name is a dict or JSON entry, which does not.
            ambiguous = ambiguous or (
                name == "header"
                and group == "qv"
                and value[match.end("n")] not in "\"'\\"
                and not _CLOSERS.match(value, end + len(groups["q"]))
            )
            if ambiguous:
                newline = value.find("\n", end)
                end = len(value) if newline < 0 else newline
            # "none" or "null" followed by more words is the start of a passphrase.
            more = name == "passphrase" and _MORE.match(value, end) and value[end - 1] not in ".,;"
            if not (more or ambiguous) and not _is_secret(
                name, introduced, match[group], group == "qv"
            ):
                # A cookie header is secret wherever in its line the "=" is.
                if not (unquoted_header and introduced.lower().endswith("cookie")):
                    continue
                if start < plain or match[group].lower() in _NOT_SECRETS:
                    continue
                if _PLACEHOLDER.match(match[group].lstrip("\\\"'")):
                    continue
                newline = value.find("\n", start)
                line_end = len(value) if newline < 0 else newline
                if value.find("=", start, line_end) < 0:
                    plain = line_end
                    continue
            if unquoted_header:
                end = _header_end(introduced.lower(), value, start)
            elif name == "passphrase":
                newline = value.find("\n", start)
                end = len(value) if newline < 0 else newline
            kept += (value[done:start], _REDACTED)
            done = end
            # "Bearer [redacted]" was redacted before; do not report it again.
            if not _ALREADY.fullmatch(value, start, end):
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
                    and isinstance(item, (str, bytes, dict, list, tuple, set, frozenset))
                    and item
                    and item != _REDACTED
                    and not _directory(field, item)
                    # Token counts share the name.
                    and not (
                        isinstance(item, dict)
                        and all(isinstance(v, (int, float)) for v in dict.values(item))
                    )
                    # next_token and the like are often cursors and counts;
                    # x_..._token is a header.
                    and not (
                        field.endswith(_VAGUE_FIELDS)
                        and not field.startswith(("x_", "cf_"))
                        and _plain(item)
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
            # Only a list or tuple pairs a name with the item after it.
            items = value if isinstance(value, (list, tuple)) else ()
            for index, item in enumerate(value):
                if self._nodes <= 0:
                    self.truncated = True
                    break
                # An argv flag or a header pair names the value after it.
                if secret_next:
                    if item != _REDACTED:
                        self.patterns.add("field")
                    out.append(_REDACTED)
                    secret_next = False
                    continue
                secret_next = (
                    isinstance(item, str)
                    and index + 1 < len(items)
                    and _names_next(item, items[index + 1], items)
                )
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


def _clip(text, size):
    """``text``, halved until its JSON form is within ``size`` bytes."""
    while len(json.dumps(text)) > size:
        text = text[: len(text) // 2]
    return text


def _serialise(event):
    """One JSON line of at most ``RECORD_BYTES``."""
    for cut in (None, "attributes", "stack", "message", "frames", "chain", "error"):
        if cut == "message":
            event["message"] = _clip(event["message"], 2048)
        elif cut in ("frames", "chain"):
            if not isinstance(event.get("error"), list):
                continue
            # Keep what went wrong and where it was raised.
            if cut == "chain":
                event["error"] = event["error"][:1]
            for entry in event["error"]:
                if not isinstance(entry, dict):
                    continue
                if isinstance(entry.get("stack"), list):
                    entry["stack"] = entry["stack"][-4:]
                if isinstance(entry.get("message"), str):
                    entry["message"] = _clip(entry["message"], 512)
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


def _line_number(value):
    return value if type(value) is int and 0 <= value < 2**31 else 0


class StreamRedactor:
    """The collector's pass over one producer's byte stream.

    The caller bounds the size of each chunk it reads.

    :meth:`feed` returns the lines that are safe to store: each complete event,
    redacted again, followed by one error record if this pass replaced
    anything in it. A line that is over ``RECORD_BYTES`` or is
    not an event is replaced by a fixed ``log_rejected`` record. Nothing of an
    unfinished line is returned. The envelope is not validated, and ``service``,
    ``logger``, ``file`` and ``line`` remain the producer's claims; the caller
    attaches tenancy and workload identity.
    """

    def __init__(self, *, service, environment, component="collector"):
        self._source = _source(service, component, environment)
        self._instance = uuid.uuid4().hex
        self._sequence = 0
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
            cleaner = _Cleaner(
                nodes=RECORD_BYTES, depth=16, string_chars=RECORD_BYTES, rereading=True
            )
            clean = cleaner.value(event)
            if cleaner.truncated:
                clean["truncated"] = True
            out = [_serialise(clean)]
            if cleaner.patterns:
                out.append(
                    self._own(
                        "credential redacted by the collector",
                        "log_redacted",
                        producer_service=_label(clean.get("service")),
                        logger=_label(clean.get("logger")),
                        file=_label(clean.get("file")),
                        line=_line_number(clean.get("line")),
                        attributes={"pattern": ",".join(sorted(cleaner.patterns))},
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
        self._attach(fd)
        self._source = _source(service, component, environment)
        self._fields = fields
        # For the records the handler makes itself, which skip _emit's cleaning.
        cleaned = ((key, _Cleaner().value(value)) for key, value in fields.items())
        self._fixed = {
            k: v[:256] if isinstance(v, str) else v
            for k, v in cleaned
            if isinstance(v, (str, int, float))
        }
        self._exception_messages = exception_messages
        self._queue_size = queue_size
        self._flush_timeout = flush_timeout
        self._closed = False
        try:
            self._start()
        except BaseException:
            self._release()
            raise

    def _attach(self, fd):
        # Our own descriptor: the number the host closes may be reused at once.
        self._fd = os.dup(fd)

    def _start(self):
        self._pid = os.getpid()
        self._instance = uuid.uuid4().hex
        self._sequence = 0
        self.dropped = 0
        self._reported_drops = 0
        self._queue = deque()
        self._condition = threading.Condition()
        self._writing = False
        self._stalled = False
        self._broken = False  # a part line may be out
        self._down = False  # no reader to wait for
        self._retry_now = False  # a flush is waiting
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
        cleaner = _Cleaner(exception_messages=self._exception_messages)
        try:
            self._emit(record, cleaner)
        except Exception:
            # Nothing from the record but where it was logged: the failure may
            # have come from the value that must not be printed.
            try:
                # Its own budget: the record's may be spent, and these locate it.
                labels = _Cleaner()
                self._put(
                    self._event(
                        record.created,
                        "ERROR",
                        "log record could not be formatted",
                        record,
                        labels,
                        error_code="log_format_failed",
                    )
                )
                self._report(record, cleaner.patterns | labels.patterns, {})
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
            "line": _line_number(record.lineno),
            **self._fixed,
            **more,
        }
        if self.dropped:
            event["log_records_dropped"] = self._reported_drops = self.dropped
        return event

    def _emit(self, record, cleaner):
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
        """Say where a credential was logged, once for the record.

        It carries the correlation fields of that record.

        Built from fixed text and restricted labels and put straight on the
        queue, so it cannot recurse.
        """
        if not patterns:
            return
        event = self._event(
            record.created,
            "ERROR",
            "credential redacted from a log record",
            record,
            **{**correlation, "error_code": "log_redacted"},
            attributes={"pattern": ",".join(sorted(patterns))},
        )
        self._put(event)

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
        while True:
            with condition:
                condition.wait_for(lambda: queue or self._closed)
                if not queue:
                    self._release()
                    return
                line = queue.popleft()
                self._writing = True
            if not self._write(line):
                self.dropped += 1
            with condition:
                self._writing = self._stalled = False
                condition.notify_all()

    def _write(self, line):
        view = memoryview(b"\n" + line if self._broken else line)
        try:
            while view:
                try:
                    view = view[os.write(self._fd, view) :]
                except BlockingIOError:
                    # A non-blocking descriptor; select() fails above 1023.
                    time.sleep(0.01)
        except OSError:
            # Start the next one on a new line.
            self._broken = True
            return False
        self._broken = False
        return True

    def _release(self):
        if self._fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._fd)
            self._fd = None

    def flush(self):
        """Wait for the queue to reach the reader, at most ``flush_timeout``."""
        if self._pid != os.getpid() or self._stalled:
            return
        with self._condition:
            # Try for the reader again now; one may have come back.
            self._down, self._retry_now = False, True
            self._condition.notify_all()
            self._condition.wait_for(
                lambda: self._down or (not self._queue and not self._writing), self._flush_timeout
            )
            # One wait per stall: logging.shutdown() calls flush() and then close().
            # Giving up on an absent reader costs nothing, so do try again.
            self._stalled = not self._down and bool(self._queue or self._writing)

    def close(self):
        # A forked child lets go of the parent's stream so the collector can see its end.
        if self._pid != os.getpid():
            self._release()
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


class JsonSocketHandler(JsonHandler):
    """A :class:`JsonHandler` that connects to the Unix stream socket at ``path``.

    Takes the same keyword arguments. ``socket_path`` is what a host passes to a
    child process, which connects for itself. A write may take
    ``write_timeout`` seconds before the connection is given up, and connection
    attempts back off between the two ``retry_delays``.
    """

    write_timeout = 5.0
    retry_delays = (0.1, 5.0)

    def _attach(self, path):
        path = os.fspath(path)
        if not _usable_path(path):
            raise ValueError("not an absolute Unix socket path")
        self.socket_path = path
        self._sock = None

    def _write(self, line):
        shortest, longest = self.retry_delays
        delay = shortest
        while not self._closed:
            if self._sock is not None or self._connect():
                view = memoryview(line)
                deadline = time.monotonic() + self.write_timeout
                try:
                    while view:
                        try:
                            view = view[self._sock.send(view, _NOSIGNAL) :]
                        except BlockingIOError:
                            if self._closed or time.monotonic() > deadline:
                                raise
                            time.sleep(0.01)
                    return True
                except OSError:
                    self._release()
                    if len(view) < len(line):
                        return False  # the reader discards an unfinished line
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._retry_now, delay)
                hurried, self._retry_now = self._retry_now, False
            delay = shortest if hurried else min(delay * 2, longest)
        return False

    def _connect(self):
        sock = None
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            # Fails at once, rather than waiting, when the backlog is full.
            sock.setblocking(False)
            sock.connect(self.socket_path)
        except OSError as error:
            if sock is not None:
                sock.close()
            # A full backlog is a busy reader, which flush() waits for.
            if not isinstance(error, BlockingIOError):
                with self._condition:
                    self._down = True
                    self._condition.notify_all()
            return False
        self._sock, self._down = sock, False
        return True

    def _release(self):
        sock, self._sock = self._sock, None
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()


def _usable_path(path):
    return (
        isinstance(path, str)
        and os.path.isabs(path)
        and "\0" not in path
        and len(os.fsencode(path)) <= _SOCKET_PATH_BYTES
    )


def handler_from_env(environ=None, *, service, component, **kwargs):
    """The handler for the launcher's log stream, or None to leave logging off.

    ``environ`` is a mutable mapping, ``os.environ`` by default;
    ``ANNEALAGE_LOG_FD`` and ``ANNEALAGE_LOG_SOCKET`` are removed from it. The
    descriptor must be a pipe or socket above stderr, and is made
    non-inheritable. ``environment`` defaults to ``ANNEALAGE_LOG_ENVIRONMENT``,
    and other keyword arguments go to the handler. The job's generation, image
    digest, request and trace variables are removed too; a malformed one is
    ignored.
    """
    if environ is None:
        environ = os.environ
    number = environ.pop(LOG_FD, "")
    path = environ.pop(LOG_SOCKET, "")
    for variable, pattern, fields in _ENV_FIELDS:
        match = pattern.fullmatch(environ.pop(variable, ""))
        # trace_id and span_id go together, so a caller's one keeps both out.
        if match and not any(field in kwargs for field in fields):
            for field, value in zip(fields, match.groups(), strict=True):
                kwargs[field] = value
    kwargs.setdefault("environment", environ.get("ANNEALAGE_LOG_ENVIRONMENT") or "unknown")
    kwargs.update(service=service, component=component)
    try:
        if number:
            if (
                not (number.isascii() and number.isdigit() and len(number) <= 10)
                or int(number) <= 2
            ):
                return None
            fd = int(number)
            mode = os.fstat(fd).st_mode
            if not (stat.S_ISFIFO(mode) or stat.S_ISSOCK(mode)):
                return None
            os.set_inheritable(fd, False)
            return JsonHandler(fd, **kwargs)
        return JsonSocketHandler(path, **kwargs) if _usable_path(path) else None
    except (OSError, OverflowError, RuntimeError):  # no spare descriptor or thread
        return None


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
