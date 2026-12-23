"""``jsonlog``: redaction, record format and failure behaviour. Secrets are synthetic."""

import asyncio
import json
import logging
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

from annealage_ember import jsonlog

SECRET = "Zq9synthetic0secret0value"
PEM = f"-----BEGIN RSA PRIVATE KEY-----\n{SECRET}\n-----END RSA PRIVATE KEY-----"
LEAKS = [
    f"Authorization: Bearer {SECRET}",
    f"{{'Authorization': 'Basic {SECRET}'}}",
    f"Cookie: a=1; session={SECRET}",
    f"sent Bearer {SECRET}",
    f"key sk-ant-{SECRET}",
    f"eyJhbGciOiJ.{SECRET}.sig",
    f"https://user:{SECRET}@example.test/x",
    f"https://s3.test/o?X-Amz-Signature={SECRET}&a=1",
    f"OPENAI_API_KEY={SECRET}",
    f'{{"refresh_token": "{SECRET}"}}',
    f"password = '{SECRET}'",
    f"run --api-key {SECRET} now",
    PEM,
    PEM.rsplit("\n", 1)[0],
    "Bearer abcdefghijklmnopqrstuvwx",
    f"CF-Access-Client-Secret: {SECRET}",
    f"X-Agent-Token: {SECRET}",
    f"aws_secret_access_key={SECRET}",
    f"https://h.test/x?key={SECRET}",
    f"authorization: denied, cookie: session={SECRET}",
    "cookie: a=" + "b" * 9000 + SECRET,
    f"password: {SECRET}",
    f"spawn ['tool', '--api-key', '{SECRET}']",
    f"Headers([('cookie', 'session={SECRET}')])",
    f"{{'api_key': b'{SECRET}'}}",
    f"""{{"password": "it's-{SECRET}"}}""",
    f'''{{"password": "a\\"{SECRET}"}}''',
    f"Authorization: Digest username=u, response={SECRET}",
]


class Sink:
    """A handler on a pipe, and the events read back from it."""

    def __init__(self, **options):
        self.read, self.write = os.pipe()
        self.handler = jsonlog.JsonHandler(
            self.write, service="ember", component="test", environment="test", **options
        )
        self.logger = logging.getLogger(f"jsonlog-test.{self.write}")
        self.logger.addHandler(self.handler)
        self.logger.setLevel(logging.DEBUG)
        self.logger.propagate = False
        self.raw = b""
        self.reader = threading.Thread(target=self._drain, daemon=True)

    def _drain(self):
        while chunk := os.read(self.read, 65536):
            self.raw += chunk

    def events(self):
        self.reader.start()
        self.handler.close()
        self.logger.removeHandler(self.handler)
        os.close(self.write)
        self.reader.join(5)
        os.close(self.read)
        return [json.loads(line) for line in self.raw.splitlines()]


@pytest.mark.parametrize("text", LEAKS)
def test_credential_is_redacted_once(text):
    clean, patterns = jsonlog.redact(text)
    assert SECRET not in clean and patterns
    # The collector's second pass must not report the placeholder.
    assert jsonlog.redact(clean) == (clean, frozenset())


@pytest.mark.parametrize(
    "value",
    [
        "input_tokens=12345 output_tokens: 7 max_tokens=4096",
        "invalid token: expired",
        "the bearer authentication scheme",
        "invalid Bearer token",
        "Authorization: Bearer token missing",
        "task-0123456789abcdefghij",
        "token=None",
        "authorization: denied for user 12",
        "missing Authorization: header",
        "set cookie: ok",
        "token=expired",
        {"next_token": "page2"},
        "https://h.test/x?key=name",
        {"input_tokens": 10, "output_tokens": 20, "total_token": 3},
    ],
)
def test_ordinary_text_is_left_alone(value):
    assert jsonlog.redact(value) == (value, frozenset())


@pytest.mark.skipif(sys.version_info < (3, 11), reason="needs ExceptionGroup")
def test_nothing_secret_reaches_the_sink_by_any_route():
    class Hostile:
        def __repr__(self):
            raise AssertionError("repr called")

        __str__ = __repr__

    sink = Sink()
    try:
        try:
            raise KeyError(f"token={SECRET}")
        except KeyError as error:
            raise ExceptionGroup("group", [ValueError(PEM)]) from error  # noqa: F821
    except ExceptionGroup:  # noqa: F821
        sink.logger.exception(
            "failed %s %s",
            {"api_key": SECRET},
            Hostile(),
            stack_info=True,
            extra={
                "headers": {"Set-Cookie": SECRET},
                f"token={SECRET}": [[[[[[[[SECRET]]]]]]]],
                "o": Hostile(),
            },
        )
    events = sink.events()
    assert SECRET.encode() not in sink.raw
    assert (
        "<unsupported>" in events[0]["message"] and events[0]["attributes"]["o"] == "<unsupported>"
    )
    assert [e["type"] for e in events[0]["error"]] == ["ExceptionGroup", "KeyError", "ValueError"]
    assert set(events[0]["error"][0]["stack"][0]) == {"file", "line", "function"}


def test_redaction_is_reported_once_per_call_site():
    sink = Sink()
    for _ in range(3):
        sink.logger.info("Authorization: %s", SECRET)
    reports = [e for e in sink.events() if e.get("error_code") == "log_redacted"]
    assert len(reports) == 1
    assert reports[0]["file"].endswith("test_jsonlog.py") and reports[0]["attributes"] == {
        "pattern": "header"
    }


def test_extra_and_context_cannot_replace_the_envelope():
    sink = Sink(release="r1")
    with jsonlog.bind(session_id="s1", turn=2):
        with ThreadPoolExecutor(1) as pool:
            pool.submit(
                jsonlog.in_context(sink.logger.info),
                "hello",
                extra={
                    "service": "x",
                    "severity": "x",
                    "sequence": 0,
                    "release": "x",
                    "job_id": "j",
                },
            ).result()
    sink.logger.info("after")
    first, second = sink.events()
    assert (first["service"], first["severity"], first["sequence"], first["release"]) == (
        "ember",
        "INFO",
        1,
        "r1",
    )
    assert (first["session_id"], first["turn"], first["job_id"]) == ("s1", 2, "j")
    assert "session_id" not in second


def test_exception_messages_can_be_withheld():
    sink = Sink(exception_messages=False)
    try:
        try:
            raise ValueError("project words")
        except ValueError:
            raise RuntimeError("more project words")  # noqa: B904
    except RuntimeError as error:
        sink.logger.exception("provider failed: %s", error)
    [event] = sink.events()
    assert "project words" not in json.dumps(event)
    assert [e["type"] for e in event["error"]] == ["RuntimeError", "ValueError"]


def test_bad_format_arguments_do_not_print_or_leak(capsys):
    sink = Sink()
    # Handed to the handler directly: pytest's own handler raises on bad arguments.
    sink.handler.handle(
        logging.makeLogRecord({"msg": "count %d", "args": (SECRET,), "levelno": 20})
    )
    [event] = sink.events()
    assert event["error_code"] == "log_format_failed" and SECRET.encode() not in sink.raw
    assert capsys.readouterr().err == ""


def test_oversized_record_is_cut_after_redaction():
    sink = Sink()
    sink.logger.info("x " * 100_000, extra={"big": ["é" * 8000] * 20})
    sink.logger.info("y" * 70_000 + SECRET)
    first, second = sink.events()
    assert first["truncated"] and second["truncated"]
    assert max(len(line) for line in sink.raw.splitlines()) < jsonlog.RECORD_BYTES


def test_hostile_input_is_scanned_in_bounded_time():
    started = time.monotonic()
    for text in (
        "a" * 200_000,
        "://" * 50_000,
        "eyJ" * 50_000,
        "--a-" * 50_000,
        "cookie" * 40_000,
        "token='" * 30_000,
    ):
        jsonlog.redact(text)
    assert time.monotonic() - started < 5


def test_stalled_reader_blocks_neither_caller_nor_close():
    sink = Sink(queue_size=10, flush_timeout=0.2)
    started = time.monotonic()
    for _ in range(200):
        sink.logger.info("x" * 4000)
    sink.handler.flush()
    sink.handler.close()
    assert time.monotonic() - started < 2
    assert sink.handler.dropped > 0


def test_dropped_records_are_reported_and_leave_a_sequence_gap():
    sink = Sink(queue_size=5)
    for _ in range(100):
        sink.logger.info("x" * 4000)
    sink.reader.start()
    sink.handler.flush()
    sink.handler.close()
    os.close(sink.write)
    sink.reader.join(5)
    events = [json.loads(line) for line in sink.raw.splitlines()]
    assert events[-1]["error_code"] == "log_dropped" and events[-1]["log_records_dropped"] > 0
    assert events[-1]["sequence"] > len(events)


def test_closed_sink_does_not_fail_the_caller(capsys):
    sink = Sink()
    os.close(sink.read)
    sink.logger.info("one")
    sink.handler.close()
    assert sink.handler.dropped >= 1
    assert capsys.readouterr().err == ""


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_forked_child_does_not_write_to_the_shared_descriptor():
    sink = Sink()
    sink.logger.info("parent")
    sink.handler.flush()
    pid = os.fork()
    if pid == 0:
        sink.logger.info("child")
        sink.handler.close()
        os._exit(0)
    os.waitpid(pid, 0)
    assert [e["message"] for e in sink.events()] == ["parent"]


def test_unhandled_hooks_omit_messages_and_restore(monkeypatch):
    seen = []
    monkeypatch.setattr(sys, "excepthook", lambda *args: seen.append(args))
    monkeypatch.setattr(threading, "excepthook", lambda args: seen.append(args))
    before = sys.excepthook
    sink = Sink()
    loop = asyncio.new_event_loop()
    loop.set_exception_handler(lambda loop, context: seen.append(context))
    uninstall = jsonlog.install_hooks(sink.logger, loop)
    error = ModuleNotFoundError("project words", name="numpy.core")
    sys.excepthook(type(error), error, None)

    def fail():
        raise ValueError("project words")

    thread = threading.Thread(target=fail)
    thread.start()
    thread.join()
    loop.call_exception_handler({"message": "m", "exception": OSError("project words")})
    uninstall()
    loop.close()
    events = sink.events()
    assert b"project words" not in sink.raw and len(seen) == 3 and sys.excepthook is before
    assert events[0]["attributes"] == {
        "exception_type": "ModuleNotFoundError",
        "missing_module": "numpy.core",
    }
    assert [e["attributes"]["exception_type"] for e in events] == [
        "ModuleNotFoundError",
        "ValueError",
        "OSError",
    ]
    # The thread's exception was raised here, not in the hook.
    assert events[1]["file"].endswith("test_jsonlog.py") and events[1]["line"] > 0


def _stream():
    return jsonlog.StreamRedactor(service="hosted", environment="test")


def test_collector_passes_a_full_source_event_through_unchanged():
    def deep(n):
        return deep(n - 1) if n else {}["missing"]

    sink = Sink()
    try:
        try:
            deep(40)
        except KeyError as error:
            raise ValueError("outer") from error
    except ValueError:
        sink.logger.exception("x", extra={"nested": {"a": [[[["b"]]]]}})
    [sent] = sink.events()
    [line] = _stream().feed(sink.raw)
    assert json.loads(line) == sent


@pytest.mark.parametrize(
    "value",
    [
        "Bearer abcdefghijkl",
        "sent Bearer abc.",
        "Authorization: bearer abc",
        "Authorization: Basic abcd",
        "{'X-Agent-Token': 'abcdef'}",
        "Proxy-Authorization: 'abcdef'",
        {"x-agent-token": "abcdef"},
    ],
)
def test_short_word_like_credential_in_explicit_context_is_redacted(value):
    clean, patterns = jsonlog.redact(value)
    assert "abc" not in json.dumps(clean) and patterns
    data = json.dumps({"message": "m", "attributes": {"v": value}}).encode()
    [line, report] = _stream().feed(data + b"\n")
    assert b"abc" not in line and json.loads(report)["error_code"] == "log_redacted"


def test_collector_redacts_reassembled_frames_and_reports_once():
    event = {
        "message": f"Bearer {SECRET}",
        "service": "trace",
        "logger": "l",
        "file": "f.py",
        "line": 3,
    }
    data = json.dumps(event).encode() + b"\n"
    stream = _stream()
    out = stream.feed(data[:20]) + stream.feed(data[20:] + b"\n" + data)
    assert SECRET.encode() not in b"".join(out)
    events = [json.loads(line) for line in out]
    assert [e.get("error_code") for e in events] == [None, "log_redacted", None]
    assert (events[1]["producer_service"], events[1]["file"], events[1]["line"]) == (
        "trace",
        "f.py",
        3,
    )


@pytest.mark.parametrize(
    "data",
    [
        f"token={SECRET}\n",
        f'["{SECRET}"]\n',
        f'{{"message": "{SECRET}\n',
        "[" * 15000 + "\n",
        f"{SECRET} " * 2000,
        f'{{"message": "{SECRET}"}}',
    ],
)
def test_collector_never_repeats_a_rejected_or_partial_line(data):
    stream = _stream()
    out = stream.feed(data.encode()) + stream.close()
    assert [json.loads(line)["error_code"] for line in out] == ["log_rejected"]
    assert SECRET.encode() not in out[0]


def test_oversized_fields_still_give_a_record_within_the_cap():
    sink = Sink()
    sink.logger.info("x", extra=dict.fromkeys(jsonlog.CORRELATION, "é" * 256))
    [event] = sink.events()
    assert event["error_code"] == "log_oversized" and len(sink.raw) <= jsonlog.RECORD_BYTES


def test_credential_in_configuration_or_logger_name_is_not_written():
    read, write = os.pipe()
    handler = jsonlog.JsonHandler(write, service=f"token={SECRET}", component="c", environment="e")
    handler.handle(logging.makeLogRecord({"name": f"a.sk-{SECRET}", "msg": "hello", "levelno": 20}))
    handler.close()
    os.close(write)
    raw = os.read(read, 65536)
    os.close(read)
    events = [json.loads(line) for line in raw.splitlines()]
    assert SECRET.encode() not in raw
    assert [e.get("error_code") for e in events] == [None, "log_redacted"]


@pytest.mark.parametrize(
    "value",
    [
        ["tool", "--token", SECRET],
        [["cookie", f"session={SECRET}"], ["x-api-key", SECRET]],
        {"X-Amz-Signature": SECRET},
        {"cookies": {"session": SECRET}},
        {"api_keys": [SECRET]},
        {"privateKey": SECRET},
        {"secret_key": SECRET},
    ],
)
def test_credential_named_by_its_structure_is_redacted(value):
    clean, patterns = jsonlog.redact(value)
    assert SECRET not in json.dumps(clean) and patterns


@pytest.mark.parametrize(
    "value",
    [
        "--password is required",
        'WWW-Authenticate: Bearer realm="datum", error="invalid_token"',
        "Bearer credentials missing",
        {"token": {"input": 5, "output": 7}},
    ],
)
def test_diagnostic_naming_a_credential_is_left_alone(value):
    assert jsonlog.redact(value) == (value, frozenset())


def test_rest_of_an_authorization_line_is_kept():
    clean, _ = jsonlog.redact(f"Authorization: Bearer {SECRET} rejected: status 401")
    assert clean == "Authorization: [redacted] rejected: status 401"


def test_redaction_report_names_the_job():
    sink = Sink()
    with jsonlog.bind(job_id=uuid.UUID(int=7)):
        sink.logger.info("password=%s", SECRET)
    report = sink.events()[-1]
    assert report["error_code"] == "log_redacted"
    assert report["job_id"] == str(uuid.UUID(int=7))


def test_withheld_exception_messages_stay_out_of_every_field():
    sink = Sink(exception_messages=False)
    error = ValueError("PROJECT WORDS")
    sink.logger.error(error)
    sink.logger.error("x %s", [error])
    sink.logger.error("x", extra={"err": error})
    sink.events()
    assert b"PROJECT WORDS" not in sink.raw


def test_oversized_record_keeps_the_exception():
    sink = Sink()
    try:
        raise ValueError("root cause " + "\u00e9" * 8000)
    except ValueError:
        sink.logger.exception("\u00e9" * 8000)
    (event,) = sink.events()
    assert event["truncated"]
    assert event["error"][0]["type"] == "ValueError"
    assert event["error"][0]["message"].startswith("root cause")


def test_a_stall_does_not_disable_later_flushes():
    sink = Sink(flush_timeout=0.1)
    for _ in range(40):
        sink.logger.info("x" * 4000)
    sink.handler.flush()
    sink.reader.start()
    deadline = time.monotonic() + 5
    while sink.handler._queue and time.monotonic() < deadline:
        time.sleep(0.01)
    sink.handler.flush()
    assert not sink.handler._stalled


def test_writer_does_not_follow_a_reused_descriptor_number(tmp_path):
    sink = Sink(flush_timeout=0.1)
    for _ in range(40):
        sink.logger.info("x" * 4000)
    sink.handler.close()
    os.close(sink.write)
    other = os.open(tmp_path / "other", os.O_WRONLY | os.O_CREAT)
    if other != sink.write:
        os.dup2(other, sink.write)
        os.close(other)
    try:
        sink.reader.start()
        # The reader ends once the writer has finished and closed its own copy.
        sink.reader.join(5)
        assert not sink.reader.is_alive()
        assert (tmp_path / "other").read_bytes() == b""
    finally:
        os.close(sink.write)
        os.close(sink.read)
