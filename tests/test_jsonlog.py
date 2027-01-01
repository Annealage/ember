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


def test_every_redaction_is_reported():
    sink = Sink()
    for _ in range(3):
        sink.logger.info("password=%s sent as Bearer %s", SECRET, SECRET)
    events = sink.events()
    assert SECRET.encode() not in sink.raw
    reports = [e for e in events if e.get("error_code") == "log_redacted"]
    assert [e["attributes"] for e in reports] == [{"pattern": "assignment,bearer"}] * 3
    assert all(e["file"].endswith("test_jsonlog.py") for e in reports)


def test_alerts_that_do_not_fit_the_queue_are_counted():
    sink = Sink(queue_size=5)
    for _ in range(100):
        sink.logger.info("password=%s " + "x" * 4000, SECRET)
    sink.reader.start()
    sink.handler.flush()
    sink.handler.close()
    os.close(sink.write)
    sink.reader.join(5)
    events = [json.loads(line) for line in sink.raw.splitlines()]
    assert events[-1]["error_code"] == "log_dropped"
    # 100 records, their 100 alerts and the drop report: each written or counted.
    assert len(events) + events[-1]["log_records_dropped"] == events[-1]["sequence"] == 201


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


def test_collector_redacts_reassembled_frames_and_reports_each():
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
    assert [e.get("error_code") for e in events] == [None, "log_redacted"] * 2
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


@pytest.mark.parametrize(
    "value",
    [
        f'Authorization: Token token="{SECRET}", nonce="def"',
        f"Cookie: theme; compact; session={SECRET}",
        f"X-Api-Key: ab,{SECRET}",
        f"Authorization: Bearer abc,{SECRET}",
        f'x-api-key: "{SECRET}',
        f'curl --api-key "{SECRET}"',
        f"run --password '{SECRET}'",
        f"password = {SECRET}",
        f"password:{SECRET}",
        f'Authorization: Basic "{SECRET}"',
        f"--secret-key {SECRET}",
        f"--passwd {SECRET}",
        f"--access_token {SECRET}",
        f"['--token', 'a\\'{SECRET}']",
        f"Cookie: 'a\\'{SECRET}'",
        f"{{'credential': '{SECRET}', 'tokens': ['{SECRET}']}}",
        f"[['x-auth-token', '{SECRET}']]",
        f"('proxy-authorization', 'Basic {SECRET}')",
        {"credential": SECRET},
        {"tokens": [SECRET]},
        {"secrets": {"a": SECRET}},
        {"password": {SECRET}},
        [["x-auth-token", SECRET]],
        [["proxy-authorization", SECRET]],
    ],
)
def test_named_quoted_and_listed_credentials_are_redacted(value):
    clean, patterns = jsonlog.redact(value)
    assert SECRET not in json.dumps(clean) and patterns
    assert jsonlog.redact(clean) == (clean, frozenset())


@pytest.mark.parametrize(
    "value",
    [
        "unexpected token: end_of_file",
        "missing secret: DATABASE_URL",
        {"sig": "SIGTERM"},
        {"signature": "(a, b) -> int"},
        ["authorization", "billing"],
        ["cookie", "banner"],
        ["--token", "--verbose"],
        {"stop_tokens": ["stop", "end"]},
    ],
)
def test_names_without_a_secret_value_are_left_alone(value):
    assert jsonlog.redact(value) == (value, frozenset())


def test_escaped_json_keeps_what_follows_the_secret():
    text = '{\\"password\\": \\"hunter2x\\", \\"status\\": 500}'
    assert jsonlog.redact(text)[0] == '{\\"password\\": \\"[redacted]\\", \\"status\\": 500}'


def test_long_list_items_and_cookie_words_are_scanned_in_bounded_time():
    started = time.monotonic()
    jsonlog.redact(["--" + "aA" * 100_000] * 400)
    jsonlog.redact("cookie: ab " * 20_000)
    jsonlog.redact("cookie: 'ab " * 20_000)
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("char", ["\U0001f600", "\u8a9e"])
def test_oversized_non_ascii_record_keeps_the_exception(char):
    sink = Sink()
    try:
        try:
            try:
                raise KeyError(char * 600)
            except KeyError as error:
                raise OSError(char * 600) from error
        except OSError as error:
            raise ValueError("root " + char * 9000) from error
    except ValueError:
        sink.logger.exception(char * 9000)
    (event,) = sink.events()
    assert event["error"][0]["type"] == "ValueError"
    assert event["error"][0]["stack"] and event["error"][0]["message"].startswith("root")


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_forked_child_that_closes_its_handler_releases_the_pipe():
    sink = Sink()
    hold_read, hold_write = os.pipe()
    pid = os.fork()
    if pid == 0:
        sink.handler.close()
        os.close(sink.write)
        os.close(sink.read)
        os.close(hold_write)
        os.read(hold_read, 1)
        os._exit(0)
    os.close(hold_read)
    try:
        sink.reader.start()
        sink.handler.close()
        os.close(sink.write)
        sink.reader.join(5)
        assert not sink.reader.is_alive()
    finally:
        os.close(hold_write)
        os.waitpid(pid, 0)
        os.close(sink.read)


@pytest.mark.parametrize(
    "value",
    [
        f"--password Zq8Kx1\\${SECRET}",
        f"--token abC123\\{SECRET}",
        f'{{\\"password\\": \\"a\\\\\\"{SECRET}\\"}}',
        f"{{'tokens': ['T7sR2qP9mL1xK8qZ', '{SECRET}']}}",
        f"{{'password': ('{SECRET}',)}}",
        f"{{'password': {{'{SECRET}'}}}}",
        f"{{'secrets': {{'a': '{SECRET}'}}}}",
        f'--password "Tr0ub4dor {SECRET}"',
        f"--password 'my pass {SECRET}'",
        f'cookie: "x"; session={SECRET}',
        f"credential: {SECRET}",
        f"credentials: {SECRET}",
        f"tokens={SECRET}",
        f"Authorization: Key {SECRET}",
        f"Authorization: Negotiate {SECRET}",
        f"cookie: [redacted] set-cookie: theme; compact; session={SECRET}",
    ],
)
def test_the_whole_of_a_credential_is_redacted(value):
    clean, patterns = jsonlog.redact(value)
    assert SECRET not in clean and patterns
    assert jsonlog.redact(clean) == (clean, frozenset())


@pytest.mark.parametrize(
    "value",
    [
        {"tokens": {"input": 5, "output": None}},
        {"tokens": {"input": 5, "cache": {"read": 1}}},
        {"tokens": {"model": "opus", "input": 5}},
        "max_token = 100000",
        "tokens: input=1200 output=300",
        "tokens: 45000/200000",
        "max_tokens=200_000",
        "tokens: 1234.56",
        '{"tokens": {"input": 5, "cache_read": 12345678}}',
    ],
)
def test_token_usage_is_left_alone(value):
    assert jsonlog.redact(value) == (value, frozenset())


def test_large_structures_are_not_walked_to_decide_on_redaction():
    values = [
        {"tokens": ["word"] * 5_000_000},
        {"tokens": list(range(5_000_000))},
        ["a", b"x" * 50_000_000] * 200,
    ]
    started = time.monotonic()
    for value in values:
        jsonlog.redact(value)
    for text in ("token:[" * 20_000, "token: ['" * 20_000, "--token '\\\\\\" * 20_000):
        jsonlog.redact(text)
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("text", ["token=12345678901234567890", "--token 12345678901234567890"])
def test_long_numeric_token_is_redacted(text):
    assert "1234567890" not in jsonlog.redact(text)[0]


@pytest.mark.parametrize(
    "value",
    [
        "password := hunter2horse",
        'password := "hunter2 horse"',
        "password:=hunter2horse",
        "passphrase: correct horse battery",
        "passphrase=correct horse battery",
        "old passphrase := correct horse battery",
        "cookie := theme=dark; session=S3cretPassw0rd99",
        'passphrase: "correct horse battery"',
        "db_pwd=S3cretPassw0rd99",
        "db_pwd=/S3cretPassw0rd99",
        "DB_PWD: ~S3cretPassw0rd99",
        "connect --db-pwd /S3cretPassw0rd99",
        "passphrase: true horse staple",
        "passphrase: sk-abcdefghijklmnopqrstuv horse staple",
        "pwd: S3cretPassw0rd99",
        "connect --db-pwd S3cretPassw0rd99",
        "key sk_test_" + "4eC39HqLyjWZpT1234567890 rejected",
        "rk_live_" + "4eC39HqLyjWZpT1234567890",
        "rk_test_" + "4eC39HqLyjWZpT1234567890",
        "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLa+Sw/4=",
        "npm_abcdefghij0123456789abcdefghij012345",
        "pypi-AgEIcHlwaS5vcmcCJDU5ZjcxNzU0",
        "cloning https://a1b2c3d4e5f6a7b8c9d0@example.com/org/repo.git",
        "cloning https://a1b2c3d4e5f6a7b8c9d0:@example.com/org/repo.git",
        {"passphrase": "correct horse battery"},
        {"db_pwd": "S3cretPassw0rd99"},
    ],
)
def test_more_credential_forms_are_redacted(value):
    clean, patterns = jsonlog.redact(value)
    text = json.dumps(clean)
    for secret in ("hunter2", "horse", "S3cret", "4eC39", "MfKQ", "ghij0123", "HlwaS5", "a1b2c3"):
        assert secret not in text
    assert patterns and jsonlog.redact(clean) == (clean, frozenset())


@pytest.mark.parametrize(
    "value",
    [
        "git@example.com:org/repo.git",
        "ssh://git@example.com/org/repo.git",
        "https://deployment-service-account@example.com/",
        "pwd: /home/x",
        "PWD=/home/x/project2 OLDPWD=~/src",
        "pwd := ./build/Out1",
        "PWD=C:\\Users\\Me2 pwd=build pwd=.. pwd=$HOME/src",
        "OLD_PWD=/home/x/project2",
        "https://example.com?email=bob1@example.com",
        "rk_test_something_or_other_name whsec_configuration_missing_value",
        "pypi-Agent-something-long-name-here",
        "max_tokens=4096",
        "max_tokens := 4096",
        "missing Authorization: header",
        "passphrase: none",
        "Enter passphrase:",
        "npm_config_registry_url_for_this_project",
        {"pwd": "/home/x"},
    ],
)
def test_ordinary_text_like_a_credential_form_is_kept(value):
    assert jsonlog.redact(value) == (value, frozenset())


def test_redacting_a_passphrase_stops_at_the_end_of_its_line():
    clean, _ = jsonlog.redact("passphrase: none, passphrase: correct horse\nstatus: 500")
    assert clean == "passphrase: none, passphrase: [redacted]\nstatus: 500"


def test_one_alert_covers_message_arguments_fields_and_error():
    sink = Sink()
    try:
        raise ValueError(f"password={SECRET}")
    except ValueError:
        sink.logger.exception(
            "password=%s password=%s",
            SECRET,
            SECRET,
            extra={"token": SECRET, "note": [f"Bearer {SECRET}", f"Bearer {SECRET}"]},
        )
    record, report = sink.events()
    assert SECRET.encode() not in sink.raw
    assert report["attributes"] == {"pattern": "assignment,bearer,field"}
    assert report["sequence"] == 2


def test_the_collector_reports_a_record_once():
    event = {"message": f"password={SECRET} password={SECRET}", "attributes": {"token": SECRET}}
    record, report = _stream().feed(json.dumps(event).encode() + b"\n")
    assert SECRET.encode() not in record + report
    assert json.loads(report)["attributes"] == {"pattern": "assignment,field"}


def test_a_record_that_cannot_be_formatted_still_reports_what_was_redacted():
    sink = Sink()
    sink.handler.handle(
        logging.makeLogRecord(
            {"msg": "n %d", "args": (f"password={SECRET}", f"Bearer {SECRET}"), "levelno": 20}
        )
    )
    events = sink.events()
    assert [e["error_code"] for e in events] == ["log_format_failed", "log_redacted"]


def test_an_authorisation_value_already_redacted_is_counted_once():
    sink = Sink()
    sink.logger.info("Authorization: %s", f"Bearer {SECRET}")
    record, *reports = sink.events()
    assert record["message"] == "Authorization: [redacted]"
    assert [r["attributes"]["pattern"] for r in reports] == ["bearer"]


@pytest.mark.parametrize(
    "value",
    [
        {"pwd": "S3cretPassw0rd99"},
        {"userpwd": "S3cretPassw0rd99"},
        ["tool", "--pwd", "S3cretPassw0rd99"],
        "GOLD_PWD=/S3cretPassw0rd99",
        "https://S3cretPassw0rd99abc:x-oauth-basic@example.com/o/r.git",
    ],
)
def test_credential_beside_a_working_directory_form_is_redacted(value):
    clean, patterns = jsonlog.redact(value)
    assert "S3cret" not in json.dumps(clean) and patterns
    assert jsonlog.redact(clean) == (clean, frozenset())


@pytest.mark.parametrize(
    "value",
    [
        {"pwd": "/home/x/project2", "OLD_PWD": "~/src2", "oldpwd": "C:\\Users\\Me2"},
        ["tool", "--pwd", "/home/x/project2"],
        "OLD_PWD=/home/x/project2 env.OLDPWD=/home/x/project2",
        "password=[redac",
    ],
)
def test_working_directory_or_cut_placeholder_is_kept(value):
    assert jsonlog.redact(value) == (value, frozenset())


@pytest.mark.parametrize(
    "value",
    [
        {"argv": ["tool", "--password", SECRET]},
        {"note": f'password=["{SECRET}"]'},
        *({"note": leak} for leak in LEAKS),
    ],
)
def test_the_collector_does_not_report_what_the_handler_already_redacted(value):
    sink = Sink()
    sink.logger.info("run", extra=value)
    sink.events()
    stream = _stream()
    out = [json.loads(line) for line in stream.feed(sink.raw)]
    assert SECRET.encode() not in sink.raw
    assert len(out) == len(sink.raw.splitlines())


def test_a_long_run_of_brackets_is_redacted_in_linear_time():
    started = time.perf_counter()
    clean, patterns = jsonlog.redact("password=" + "[" * 32_000 + "x")
    # Quadratic matching took seconds here.
    assert time.perf_counter() - started < 1 and clean != "" and patterns <= {"assignment"}


def test_a_redacted_label_of_an_unformattable_record_is_reported():
    sink = Sink()
    sink.handler.handle(
        logging.makeLogRecord(
            {"name": f"token={SECRET}", "msg": "n %d", "args": ("zz",), "levelno": 20}
        )
    )
    failed, report = sink.events()
    assert SECRET.encode() not in sink.raw
    assert (failed["error_code"], report["error_code"]) == ("log_format_failed", "log_redacted")


@pytest.mark.parametrize(
    ("form", "kept"),
    [
        (repr(SECRET.encode()).join(["api_key=", ""]), "api_key=b'[redacted]'"),
        (f'password=b"{SECRET}", x=1', 'password=b"[redacted]", x=1'),
        (f"client_secret={bytearray(SECRET.encode())!r}", "client_secret=bytearray(b'[redacted]')"),
        (f"db_pwd=rb'{SECRET}'", "db_pwd=rb'[redacted]'"),
        (f"--api-key=b'{SECRET}'", "--api-key=b'[redacted]'"),
        (f"signature=b'{SECRET}'", "signature=b'[redacted]'"),
        (f"Bearer b'{SECRET}'", "Bearer b'[redacted]'"),
        (f"secret={b'ab' + bytes([39, 34]) + SECRET.encode()!r}", "secret=b'[redacted]"),
        (f"api_key=b'two words {SECRET}'", "api_key=b'[redacted]'"),
        (f"api_key=\\'{SECRET}\\'", "api_key=\\'[redacted]\\'"),
        (f"['--password', bytearray(b'{SECRET}')]", "['--password', bytearray(b'[redacted]')]"),
    ],
)
def test_a_credential_printed_as_a_literal_is_redacted_inside_its_quotes(form, kept):
    clean, patterns = jsonlog.redact(form)
    assert clean == kept and patterns
    assert jsonlog.redact(clean) == (clean, frozenset())
    sink = Sink()
    sink.logger.info("%s", form)
    record, report = sink.events()
    assert SECRET.encode() not in sink.raw and report["error_code"] == "log_redacted"
    assert len(_stream().feed(sink.raw)) == 2


@pytest.mark.parametrize(
    "form",
    [
        "invalid bearer 'Bearer {}'",
        'bad Bearer "Bearer {}"',
        "Bearer b'Bearer {}'",
        "Bearer Bearer {}",
        "Bearer b'!{}'",
        "Bearer b'\\x00{}'",
        "X-Api-Key: bytearray(b'two words {}') status=500",
        "Set-Cookie: bytearray(b'a b {}')",
        "Authorization: bytearray(b'two words {}')",
        "{{'signature': b'{}'}}",
        "signature : b'{}'",
        "password=[b'{}']",
        "password=(b'{}',)",
        "--password b'-{}'",
        "password=b'''{}'''",
        "password=bytes(b'{}')",
    ],
)
def test_a_wrapped_credential_is_redacted_and_reported_once(form):
    sink = Sink()
    sink.logger.info("run", extra={"note": form.format(SECRET)})
    record, report = sink.events()
    assert SECRET.encode() not in sink.raw and report["error_code"] == "log_redacted"
    assert len(_stream().feed(sink.raw)) == 2


@pytest.mark.parametrize(
    "form",
    ["password=b", "password=byte", "password=bytearray(", "password=[b", "Bearer bytearray("],
)
def test_the_collector_ignores_a_literal_prefix_left_by_the_size_limit(form):
    data = json.dumps({"message": form}).encode() + b"\n"
    assert len(_stream().feed(data)) == 1


@pytest.mark.parametrize("form", ["password=memory", "password=bytes", "password=ff"])
def test_a_password_spelt_like_a_literal_prefix_is_still_redacted(form):
    assert jsonlog.redact(form)[0] == "password=[redacted]"


@pytest.mark.parametrize(
    "form",
    [
        "Cookie: u'{0}' {0}",
        "Cookie: bytearray(b'x') {0}",
        "X-Api-Key: u'{0}' {0}",
        "X-Agent-Token: rb'x' {0}",
        "Authorization: f'x' {0}",
        "X-Api-Key: bytearray(b'ab\\\\'\\\"{0}')",
        "password=b'ab\\\\'\\\"{0}'",
        "password=bytearray(b'ab\\\\'\\\"{0}')",
        "Cookie: b'ab\\\\'\\\"{0}'",
    ],
)
def test_a_header_literal_and_an_escaped_quote_do_not_leave_a_secret(form):
    text = json.dumps({"m": form.format(SECRET)})[7:-2]
    for value in (form.format(SECRET), text):
        clean, patterns = jsonlog.redact(value)
        assert SECRET not in clean and patterns


def test_a_value_ending_in_a_backslash_does_not_hide_the_next_one():
    clean, _ = jsonlog.redact(f"password='a\\\\', token='{SECRET}'")
    assert SECRET not in clean


@pytest.mark.parametrize(
    "form",
    [
        "password=[b'{}']",
        "password=['{}', b'{}']",
        "password=bytearray(b'{}')",
        "Bearer bytearray(b'{}')",
        "X-Api-Key: b'{}'",
        "Cookie: memoryview(b'{}')",
        '{{"password": "{}"}}',
    ],
)
def test_a_record_cut_at_any_point_is_reported_once(form):
    form = form.replace("{}", SECRET)
    # Every cut through the name and the placeholder that replaces the secret.
    for cut in range(48):
        sink = Sink()
        sink.logger.info(" " * (8192 - cut) + form)
        sink.events()
        out = _stream().feed(sink.raw)
        assert SECRET.encode() not in sink.raw, cut
        assert len(out) == len(sink.raw.splitlines()), cut


@pytest.mark.parametrize("piece", ['\\\\\\"x', '{\\\\\\"k\\\\\\":1}'])
def test_an_unclosed_run_of_escaped_quotes_is_scanned_in_linear_time(piece):
    started = time.perf_counter()
    jsonlog.redact('Cookie: \\"' + piece * 40)
    # Two ways to match each escaped quote took seconds at half this length.
    assert time.perf_counter() - started < 1


def test_a_value_ending_in_a_backslash_does_not_hide_a_following_parameter():
    clean, _ = jsonlog.redact(f"Cookie: 'a\\\\'&token='{SECRET}'")
    assert SECRET not in clean


@pytest.mark.parametrize(
    "form",
    [
        '<a password="x\\\\"><b token="{}">',
        '<a token="x\\\\"><b password="{}">',
        "password='a\\\\'/token='{}'",
        "password='a\\\\'=token='{}'",
        "Cookie: 'a\\\\'.token='{}'",
        "['--password', 'a\\\\'+'{}']",
        "Bearer b'a\\\\'-{}",
    ],
)
def test_an_ambiguous_closing_quote_redacts_the_rest_of_its_line(form):
    clean, patterns = jsonlog.redact(form.format(SECRET) + "\nstatus: 500")
    assert SECRET not in clean and patterns and clean.endswith("\nstatus: 500")
    assert jsonlog.redact(clean) == (clean, frozenset())


@pytest.mark.parametrize("name", ["Cookie", "Set-Cookie", "X-Api-Key", "Authorization", "password"])
@pytest.mark.parametrize("quote", ["'", '"', '\\"'])
def test_a_line_cut_at_an_ambiguous_quote_is_reported_once(name, quote):
    form = f"{name}: {quote}a\\\\{quote}/b=1 {SECRET}"
    # Also with the size limit cutting through the name and the placeholder.
    for cut in (0, *range(len(name), len(name) + 20)):
        sink = Sink()
        sink.logger.info("%s", " " * (8192 - cut if cut else 0) + form)
        sink.events()
        assert SECRET.encode() not in sink.raw, cut
        assert len(_stream().feed(sink.raw)) == len(sink.raw.splitlines()), cut


@pytest.mark.parametrize(
    "form",
    [
        '<a password="x\\\\"><b token="{}">',
        '<a password="C:\\"><b token="{}">',
        'password=b"x\\"><b token="{}">',
        "password=b'x\\', token='{}'",
    ],
)
@pytest.mark.parametrize("encode", [str, lambda text: json.dumps({"m": text})])
def test_backslashes_before_a_quote_do_not_expose_a_later_credential(form, encode):
    clean, patterns = jsonlog.redact(encode(form.format(SECRET)))
    assert SECRET not in clean and patterns


def test_an_unclosed_triple_quote_does_not_expose_a_later_credential():
    clean, _ = jsonlog.redact(f'password: """secret: "{SECRET}">')
    assert SECRET not in clean
    assert jsonlog.redact(clean) == (clean, frozenset())


@pytest.mark.parametrize(
    "form",
    [
        "Cookie: b'first' {}",
        'Set-Cookie: "first" {}',
        "X-Api-Key: b'first' {}",
        "Authorization: 'first', {}",
        "Cookie: '' {}",
    ],
)
def test_text_after_a_quoted_header_value_goes_with_it(form):
    sink = Sink()
    sink.logger.info("%s", form.format(SECRET) + "\nstatus: 500")
    record, report = sink.events()
    assert SECRET.encode() not in sink.raw and record["message"].endswith("\nstatus: 500")
    assert len(_stream().feed(sink.raw)) == 2


def test_a_quoted_header_entry_keeps_the_entries_after_it():
    clean, _ = jsonlog.redact(f"{{'Cookie': '{SECRET}', 'status': 500}}")
    assert clean == "{'Cookie': '[redacted]', 'status': 500}"
