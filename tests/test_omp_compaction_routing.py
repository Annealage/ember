"""Idle compaction routing: a cache-aware text summary route, chosen only when a summary model is set."""

import asyncio
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("omp_rpc")

from test_omp_session import (  # noqa: E402
    FakeRpcClient,
    _big_context,
    _finish_turn,
    _started_session,
    _text,
    _until,
)

from annealage_ember.session import omp as omp_module  # noqa: E402
from annealage_ember.session.base import AGENT_READY, Compaction  # noqa: E402

pytestmark = pytest.mark.asyncio

SUMMARY_MODEL = "titan/qwen4-35b-single"


class RoutedClient(FakeRpcClient):
    """A fake omp that answers the cache status and routed ``compact`` requests a routing-capable
    omp would. The installed 18.22.2 answers neither, which is ``status_error`` below."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.cache_state = "cold"
        self.routes = ["handoff", "local"]
        self.status_error = None
        self.status_hook = None
        self.requests = []

    def _request(self, command, **payload):
        self.requests.append((command, payload))
        if command == "get_prompt_cache_status":
            if self.status_hook is not None:
                self.status_hook()
            if self.status_error is not None:
                raise self.status_error
            return {"state": self.cache_state, "compactRoutes": self.routes}
        if command == "compact":
            self.compact_calls += 1
            if self.compact_hook is not None:
                self.compact_hook()
            if self.compact_error is not None:
                raise self.compact_error
            self.context_usage = SimpleNamespace(tokens=3000, context_window=200000, percent=1.5)
            return {}
        if command == "get_state":
            return {"isCompacting": False}
        raise AssertionError("unexpected request %s" % command)

    def routed(self):
        return [payload for command, payload in self.requests if command == "compact"]


async def _routed_session(model=SUMMARY_MODEL):
    return await _started_session(
        client_class=RoutedClient,
        idle_compact_tokens=100000,
        idle_compact_after=0.05,
        compaction_summary_model=model,
    )


def _compactions(recorder):
    return [e for e in recorder.all if isinstance(e, Compaction)]


async def test_a_warm_cache_selects_a_handoff_on_the_session_provider():
    session, fake, recorder, _ = await _routed_session()
    fake.cache_state = "warm"
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: fake.compact_calls == 1)
        await _until(lambda: not session.compacting)
        assert fake.routed() == [{"route": "handoff", "model": None}]
        running = [e for e in _compactions(recorder) if e.state == "running"]
        assert [e.reason for e in running] == ["Idle compaction started (handoff)"]
        assert [e.state for e in _compactions(recorder)][-1] == "completed"
    finally:
        await session.close()


@pytest.mark.parametrize("state", ["cold", "unknown", "stale", None, 7])
async def test_cold_and_unknown_cache_select_the_local_summary_model(state):
    session, fake, recorder, _ = await _routed_session()
    fake.cache_state = state
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: fake.compact_calls == 1)
        await _until(lambda: not session.compacting)
        assert fake.routed() == [{"route": "local", "model": SUMMARY_MODEL}]
        running = [e for e in _compactions(recorder) if e.state == "running"]
        assert [e.reason for e in running] == ["Idle compaction started (local summary)"]
    finally:
        await session.close()


async def test_without_a_summary_model_omp_chooses_and_no_status_is_read():
    session, fake, recorder, _ = await _routed_session(model="")
    fake.cache_state = "warm"
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: fake.compact_calls == 1)
        await _until(lambda: not session.compacting)
        assert fake.requests == []  # plain compact(), no status read, no route
        assert [(e.state, e.reason) for e in _compactions(recorder)] == [
            ("eligible", "Waiting for idle deadline"),
            ("running", "Idle compaction started"),
            ("completed", "Idle compaction completed"),
        ]
    finally:
        await session.close()


async def test_an_omp_that_cannot_report_its_cache_does_not_compact():
    session, fake, recorder, _ = await _routed_session()
    fake.status_error = omp_module.RpcCommandError(
        command="get_prompt_cache_status", error="Unknown command", code=None
    )
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: any(e.state == "failed" for e in _compactions(recorder)))
        await _until(lambda: not session.compacting)
        assert fake.compact_calls == 0
        assert fake.routed() == []
        events = [e.to_wire() for e in _compactions(recorder)]
        assert [e["state"] for e in events] == ["eligible", "failed"]
        assert events[-1]["reason"] == "No text compaction route is available"
        assert events[-1]["context_tokens"] == 150000
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


@pytest.mark.parametrize(
    ("state", "routes"),
    [("warm", ["local"]), ("cold", ["handoff"]), ("unknown", []), ("cold", None)],
)
async def test_a_route_omp_does_not_list_is_never_requested(state, routes):
    session, fake, recorder, _ = await _routed_session()
    fake.cache_state = state
    fake.routes = routes
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: any(e.state == "failed" for e in _compactions(recorder)))
        await _until(lambda: not session.compacting)
        assert fake.compact_calls == 0
        assert fake.routed() == []
    finally:
        await session.close()


async def test_a_prompt_during_route_selection_waits_for_the_decision():
    session, fake, recorder, _ = await _routed_session()
    fake.routes = []
    asked = threading.Event()
    release = threading.Event()

    def status_hook():
        asked.set()
        release.wait(5)

    fake.status_hook = status_hook
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(asked.is_set)
        before = len(fake.prompt_calls)
        await session.submit_turn(_text("back again"))
        await asyncio.sleep(0.1)
        assert len(fake.prompt_calls) == before  # held behind the compaction barrier
        release.set()
        await _until(lambda: len(fake.prompt_calls) == before + 1)
        assert fake.prompt_calls[-1].message == "back again"
        assert fake.compact_calls == 0
        assert [e.state for e in _compactions(recorder)][-1] == "failed"
    finally:
        release.set()
        await session.close()


async def test_closing_during_route_selection_starts_no_compaction():
    session, fake, recorder, _ = await _routed_session()
    asked = threading.Event()
    release = threading.Event()

    def status_hook():
        asked.set()
        release.wait(5)

    fake.status_hook = status_hook
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(asked.is_set)
        closing = asyncio.ensure_future(session.close())
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.wait_for(closing, 5)
        assert fake.routed() == [] and fake.compact_calls == 0
        assert not [e for e in _compactions(recorder) if e.state in ("running", "completed")]
    finally:
        release.set()


async def test_a_routed_compaction_that_times_out_is_reported_unknown():
    session, fake, recorder, _ = await _routed_session()
    fake.compact_error = omp_module.RpcTimeoutError("timed out")
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: any(e.state == "unknown" for e in _compactions(recorder)))
        await _until(lambda: not session.compacting)
        assert fake.compact_calls == 1  # not retried on another route
        assert [e.state for e in _compactions(recorder)] == ["eligible", "running", "unknown"]
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


async def test_a_summary_model_must_be_a_string():
    with pytest.raises(ValueError, match="compaction_summary_model"):
        await _started_session(compaction_summary_model=None)
