"""The reconnecting socket handler of ``annealage_ember.jsonlog``."""

import json
import logging
import os
import shutil
import socket
import tempfile
import threading
import time

import pytest

from annealage_ember import jsonlog

pytestmark = pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="needs Unix sockets")

_KWARGS = {"service": "svc", "component": "test"}


@pytest.fixture
def path():
    # pytest's tmp_path can be longer than a socket path may be.
    directory = tempfile.mkdtemp(prefix="jl-")
    yield os.path.join(directory, "log.sock")
    shutil.rmtree(directory)


@pytest.fixture
def make(path):
    made = []

    def _make(**kwargs):
        handler = jsonlog.JsonSocketHandler(
            path, environment="test", **{**_KWARGS, "flush_timeout": 1.0, **kwargs}
        )
        handler.retry_delays = (0.01, 0.05)
        logger = logging.getLogger("test.socket.%d" % len(made))
        logger.propagate = False
        logger.addHandler(handler)
        made.append((logger, handler))
        return logger, handler

    yield _make
    for logger, handler in made:
        logger.removeHandler(handler)
        handler.close()


def _listen(path, backlog=4):
    if os.path.exists(path):
        os.unlink(path)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen(backlog)
    server.settimeout(5)
    return server


def _accept(server):
    connection, _ = server.accept()
    connection.settimeout(5)
    return connection


def _read(connection, count):
    data = b""
    while data.count(b"\n") < count:
        chunk = connection.recv(65536)
        assert chunk, "connection closed early"
        data += chunk
    return [json.loads(line) for line in data.split(b"\n")[:-1]]


def _drain(connection):
    data = b""
    while chunk := connection.recv(65536):
        data += chunk
    return data


def test_records_logged_before_the_listener_exists_are_delivered(path, make):
    logger, handler = make()
    logger.warning("early")
    time.sleep(0.05)
    server = _listen(path)
    with server, _accept(server) as connection:
        logger.warning("late")
        events = _read(connection, 2)
    assert [e["message"] for e in events] == ["early", "late"]
    assert handler.dropped == 0


def test_a_restarted_reader_gets_later_records_once(path, make):
    logger, handler = make()
    with _listen(path) as server:
        logger.warning("one")
        with _accept(server) as connection:
            first = _read(connection, 1)
    server = _listen(path)
    with server:
        logger.warning("two")
        with _accept(server) as connection:
            logger.warning("three")
            second = _read(connection, 2)
    events = first + second
    assert [e["message"] for e in events] == ["one", "two", "three"]
    assert [e["sequence"] for e in events] == [1, 2, 3]
    assert len({e["instance"] for e in events}) == 1
    assert handler.dropped == 0


def test_a_partly_sent_record_is_not_continued_or_repeated(path, make):
    logger, handler = make()
    connect = handler._connect

    def connect_with_small_buffer():
        connected = connect()
        if connected:
            # Linux then takes a record in pieces, so one can be cut short.
            handler._sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        return connected

    handler._connect = connect_with_small_buffer
    handler.write_timeout = 0.3
    for number in range(20):
        logger.warning("%d %s", number, "x " * 5000)
    logger.warning("last")
    with _listen(path) as server, _accept(server) as stalled:
        # Not read until the handler has given up on it and connected again.
        with _accept(server) as connection:
            data = b""
            while b'"message":"last"' not in data.rpartition(b"\n")[0][-2000:]:
                chunk = connection.recv(65536)
                assert chunk, "connection closed early"
                data += chunk
        old = _drain(stalled)
    lines = old.split(b"\n")[:-1] + data.split(b"\n")[:-1]
    sequences = [json.loads(line)["sequence"] for line in lines]
    # The stalled stream ends inside a record, which is counted and not resent.
    assert not old.endswith(b"\n")
    assert handler.dropped == 1
    assert sequences == sorted(set(sequences))
    assert len(sequences) == 20


@pytest.mark.parametrize("listening", [False, True])
def test_an_unreachable_reader_delays_neither_logging_nor_close(path, make, listening):
    server = _listen(path, backlog=0) if listening else None
    filler = []
    if server:
        # Nothing accepts, and the backlog is full.
        while True:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.setblocking(False)
            filler.append(sock)
            try:
                sock.connect(path)
            except BlockingIOError:
                break
    logger, handler = make(queue_size=10)
    start = time.monotonic()
    for _ in range(100):
        logger.warning("nobody hears this")
    handler.close()
    # A full backlog may be waited for, up to flush_timeout.
    assert time.monotonic() - start < (1.5 if listening else 0.8)
    assert handler.dropped >= 90
    for sock in filler:
        sock.close()
    if server:
        server.close()


def test_close_tries_again_for_a_reader_that_has_come_back(path, make):
    logger, handler = make()
    handler.retry_delays = (30.0, 30.0)
    logger.warning("during the outage")
    time.sleep(0.1)  # the writer is now waiting out its backoff
    with _listen(path) as server:
        handler.close()
        with _accept(server) as connection:
            assert _read(connection, 1)[0]["message"] == "during the outage"


def test_a_flush_during_an_outage_does_not_stop_close_retrying(path, make):
    logger, handler = make()
    handler.retry_delays = (30.0, 30.0)
    logger.warning("during the outage")
    handler.flush()
    with _listen(path) as server:
        handler.close()
        with _accept(server) as connection:
            assert _read(connection, 1)[0]["message"] == "during the outage"


def test_close_waits_for_a_reader_that_is_slow_to_accept(path, make):
    with _listen(path, backlog=0) as server:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as filler:
            filler.connect(path)
            logger, handler = make(flush_timeout=5.0)
            logger.warning("queued")
            received = []

            def accept_later():
                time.sleep(0.2)
                _accept(server).close()  # the filler's
                with _accept(server) as connection:
                    received.extend(_read(connection, 1))

            reader = threading.Thread(target=accept_later)
            reader.start()
            handler.close()
            reader.join(5)
    assert [e["message"] for e in received] == ["queued"]


def test_no_descriptor_is_left_open_when_the_writer_cannot_start(monkeypatch):
    if not os.path.isdir("/proc/self/fd"):
        pytest.skip("needs /proc")

    def refuse(thread):
        raise RuntimeError("can't start new thread")

    read, write = os.pipe()
    try:
        before = set(os.listdir("/proc/self/fd"))
        monkeypatch.setattr(threading.Thread, "start", refuse)
        assert jsonlog.handler_from_env({jsonlog.LOG_FD: str(write)}, **_KWARGS) is None
        # An earlier handler's thread may still be closing its own.
        assert set(os.listdir("/proc/self/fd")) <= before
    finally:
        os.close(read)
        os.close(write)


def test_a_forked_child_that_closes_releases_its_copy_of_the_connection(path, make):
    if not hasattr(os, "fork"):
        pytest.skip("needs fork")
    logger, handler = make()
    with _listen(path) as server:
        logger.warning("parent")
        connection = _accept(server)
    with connection:
        _read(connection, 1)
        release, hold = os.pipe()
        child = os.fork()
        if child == 0:
            handler.close()
            os.read(release, 1)
            os._exit(0)
        try:
            handler.close()
            assert _drain(connection) == b""  # end of stream with the child still alive
        finally:
            os.write(hold, b"x")
            os.waitpid(child, 0)
            os.close(release)
            os.close(hold)


def test_environment_selects_and_removes_the_stream(path):
    read, write = os.pipe()
    handlers = []
    try:
        for environ, kind in (
            ({jsonlog.LOG_SOCKET: path}, jsonlog.JsonSocketHandler),
            ({jsonlog.LOG_FD: "", jsonlog.LOG_SOCKET: path}, jsonlog.JsonSocketHandler),
            ({jsonlog.LOG_FD: str(write), jsonlog.LOG_SOCKET: path}, jsonlog.JsonHandler),
            # A descriptor that cannot be used does not fall back to the socket.
            ({jsonlog.LOG_FD: "2", jsonlog.LOG_SOCKET: path}, type(None)),
            ({jsonlog.LOG_FD: "nine", jsonlog.LOG_SOCKET: path}, type(None)),
            ({jsonlog.LOG_FD: "9" * 5000}, type(None)),
            ({jsonlog.LOG_SOCKET: "log.sock"}, type(None)),
            ({jsonlog.LOG_SOCKET: "/" + "a" * 107}, type(None)),
            ({}, type(None)),
        ):
            environ["ANNEALAGE_LOG_ENVIRONMENT"] = "dev"
            handler = jsonlog.handler_from_env(environ, **_KWARGS)
            handlers.append(handler)
            assert type(handler) is kind, environ
            assert list(environ) == ["ANNEALAGE_LOG_ENVIRONMENT"]
        assert os.get_inheritable(write) is False
        assert handlers[0].socket_path == path
    finally:
        for handler in filter(None, handlers):
            handler.close()
        os.close(read)
        os.close(write)


_DIGEST = "registry.example.com:5000/annealage/loom@sha256:" + "0123456789abcdef" * 4
_TRACE, _SPAN = "4bf92f3577b34da6a3ce929d0e0e4736", "00f067aa0ba902b7"


def _job_records(environ, **kwargs):
    """Every record a handler made from ``environ`` writes, its own included."""
    read, write = os.pipe()
    environ[jsonlog.LOG_FD] = str(write)
    handler = jsonlog.handler_from_env(environ, **_KWARGS, **kwargs)
    logger = logging.getLogger("test.socket.job")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        logger.warning("run")
        handler.dropped += 1
    finally:
        logger.removeHandler(handler)
        handler.close()
        os.close(write)
    time.sleep(0.05)
    with os.fdopen(read, "rb") as stream:
        return [json.loads(line) for line in stream]


def test_job_variables_are_fixed_fields_on_every_record():
    environ = {
        "ANNEALAGE_LOG_GENERATION": "7",
        "ANNEALAGE_LOG_IMAGE_DIGEST": _DIGEST,
        "ANNEALAGE_LOG_REQUEST_ID": "req-1",
        "ANNEALAGE_LOG_TRACEPARENT": f"00-{_TRACE}-{_SPAN}-01",
    }
    events = _job_records(environ)
    assert [e.get("error_code") for e in events] == [None, "log_dropped"]
    for event in events:
        assert event["generation"] == "7"
        assert event["image_digest"] == _DIGEST
        assert event["request_id"] == "req-1"
        assert (event["trace_id"], event["span_id"]) == (_TRACE, _SPAN)
    assert environ == {}


@pytest.mark.parametrize(
    "variable, value",
    [
        ("GENERATION", "a b"),
        ("GENERATION", "1" * 65),
        ("IMAGE_DIGEST", "loom:latest"),
        ("IMAGE_DIGEST", "loom@sha256:" + "a" * 63),
        ("IMAGE_DIGEST", "a" * 200 + "@sha256:" + "a" * 64),
        ("REQUEST_ID", "req\n1"),
        ("TRACEPARENT", f"01-{_TRACE}-{_SPAN}-01"),
        ("TRACEPARENT", f"00-{'0' * 32}-{_SPAN}-01"),
        ("TRACEPARENT", f"00-{_TRACE}-{'0' * 16}-01"),
        ("TRACEPARENT", ""),
    ],
)
def test_a_malformed_job_variable_is_left_out(variable, value):
    environ = {"ANNEALAGE_LOG_" + variable: value}
    event = _job_records(environ)[0]
    assert event["message"] == "run"
    assert not {"generation", "image_digest", "request_id", "trace_id", "span_id"} & event.keys()
    assert environ == {}


def test_a_callers_trace_field_is_not_paired_with_the_launchers():
    environ = {"ANNEALAGE_LOG_TRACEPARENT": f"00-{_TRACE}-{_SPAN}-01"}
    event = _job_records(environ, trace_id="a" * 32, release="r" * 1000)[-1]
    assert event["trace_id"] == "a" * 32 and "span_id" not in event
    assert event["release"] == "r" * 256
