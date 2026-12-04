"""Resident durable input submission boundaries."""

import asyncio

import pytest

pytest.importorskip("omp_rpc")

from omp_rpc.client import RpcCommandError

from annealage_ember import protocol
from annealage_ember.session import omp


def test_resend_requires_distinct_valid_identifiers():
    good = {
        "v": protocol.PROTOCOL_VERSION,
        "type": "resend",
        "client_id": "old",
        "new_client_id": "new",
    }
    assert protocol.validate_inbound(good)[0]
    assert not protocol.validate_inbound(dict(good, new_client_id="old"))[0]
    assert not protocol.validate_inbound(dict(good, client_id="../old"))[0]


@pytest.mark.parametrize(
    "result,expected",
    [
        (True, "submitted"),
        (False, "local"),
        (RpcCommandError("prompt", "no"), "failed"),
        (TimeoutError("lost"), "delivery_uncertain"),
    ],
)
def test_intent_precedes_rpc_and_outcome_is_classified(monkeypatch, result, expected):
    order = []

    class Client:
        def _next_request_id(self):
            return "request-1"

        def _submit_prompt(self, command, request_id, **kwargs):
            order.append(("rpc", command, request_id, kwargs))
            if isinstance(result, Exception):
                raise result
            return result

    class Session:
        _client = Client()
        _running = True
        cwd = "."

        def durable_input_ready(self):
            return True

        async def _run_blocking(self, fn):
            return fn()

    monkeypatch.setattr(omp.turn_images, "expand_turn_blocks", lambda blocks, cwd: blocks)

    async def run():
        async def sent():
            order.append(("sent",))

        return await omp.OmpSession.submit_durable_input(
            Session(), [{"type": "text", "text": "hello"}], 1, sent
        )

    state, reason = asyncio.run(run())
    assert state == expected
    assert order[0] == ("sent",)
    assert order[1][1:3] == ("prompt", "request-1")
    assert order[1][3]["streamingBehavior"] == "steer"
    assert (reason is None) == (expected in ("submitted", "local"))


def test_failed_intent_does_not_write_rpc(monkeypatch):
    class Session:
        cwd = "."

        def durable_input_ready(self):
            return True

    monkeypatch.setattr(omp.turn_images, "expand_turn_blocks", lambda blocks, cwd: blocks)

    async def run():
        async def sent():
            raise OSError("disk full")

        await omp.OmpSession.submit_durable_input(
            Session(), [{"type": "text", "text": "hello"}], 1, sent
        )

    with pytest.raises(OSError, match="disk full"):
        asyncio.run(run())


def test_locally_handled_idle_input_closes_its_turn(monkeypatch):
    emitted = []

    class Client:
        def _next_request_id(self):
            return "request"

        def _submit_prompt(self, *args, **kwargs):
            return False

    class Session:
        _client = Client()
        _running = False
        _next_input_turn = 0
        cwd = "."

        def durable_input_ready(self):
            return True

        def _cancel_idle_compaction(self):
            pass

        def _emit(self, event):
            emitted.append(event)

        async def _run_blocking(self, fn):
            return fn()

    monkeypatch.setattr(omp.turn_images, "expand_turn_blocks", lambda blocks, cwd: blocks)
    session = Session()

    async def run():
        async def sent():
            pass

        return await omp.OmpSession.submit_durable_input(
            session, [{"type": "text", "text": "hello"}], 4, sent
        )

    assert asyncio.run(run()) == ("local", None)
    assert not session._running
    assert emitted[0].turn == 4 and emitted[0].stop_reason == "end_turn"


def test_dead_omp_marks_session_unavailable_and_delivery_uncertain(monkeypatch):
    emitted, failures = [], []

    class Client:
        def _next_request_id(self):
            return "request"

        def _submit_prompt(self, *args, **kwargs):
            raise BrokenPipeError("omp exited")

    class Session:
        _client = Client()
        _running = True
        _active_input_id = None
        _turn = 3
        cwd = "."

        def durable_input_ready(self):
            return True

        def _fail(self, exc):
            failures.append(exc)

        def _emit(self, event):
            emitted.append(event)

        async def _run_blocking(self, fn):
            return fn()

    monkeypatch.setattr(omp.turn_images, "expand_turn_blocks", lambda blocks, cwd: blocks)
    session = Session()

    async def run():
        async def sent():
            pass

        return await omp.OmpSession.submit_durable_input(
            session, [{"type": "text", "text": "hello"}], 3, sent
        )

    state, _ = asyncio.run(run())
    assert state == "delivery_uncertain"
    assert len(failures) == 1
    assert not session._running
    assert emitted[0].stop_reason == "backend_exited"
