"""The reconnecting socket handler of ``annealage_ember.jsonlog``."""

import json
import logging
import os
import shutil
import socket
import tempfile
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
    assert time.monotonic() - start < 0.8
    assert handler.dropped >= 90
    for sock in filler:
        sock.close()
    if server:
        server.close()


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
            ({jsonlog.LOG_FD: "9" * 40}, type(None)),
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
