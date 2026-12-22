"""``jsonlog``: redaction, record format and failure behaviour. Secrets are synthetic."""

import asyncio
import json
import logging
import os
import sys
import threading
import time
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
        "task-0123456789abcdefghij",
        "token=None",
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
def test_forked_child_writes_its_own_records():
    sink = Sink()
    sink.logger.info("parent")
    sink.handler.flush()
    pid = os.fork()
    if pid == 0:
        sink.logger.info("child")
        sink.handler.close()
        os._exit(0)
    os.waitpid(pid, 0)
    events = sink.events()
    assert [e["message"] for e in events] == ["parent", "child"]
    assert events[0]["instance"] != events[1]["instance"]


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
