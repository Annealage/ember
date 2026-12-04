"""The provider-send boundary: a hosted prompt is checked at the send, after the awaits that can outlast its grant."""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("omp_rpc")

from test_omp_session import _started_session  # noqa: E402

from annealage_ember import hosted_authority  # noqa: E402
from annealage_ember.session import omp as omp_module  # noqa: E402
from annealage_ember.session.base import InputState  # noqa: E402

pytestmark = pytest.mark.asyncio


def _bus():
    return SimpleNamespace(
        hosted_turn_live=True,
        hosted_turn_ops=("project.exec",),
        hosted_turn_secret="s",
        hosted_secret_history=["s"],
        hosted_turn_principal="alice",
        hosted_turn_generation=1,
        hosted_stopping=0,
        hosted_cancel_generation=0,
        hosted_fenced=False,
        hosted_worker=("alice", "w", "p", "j", ("project.exec",)),
        hosted_quiescing=False,
        hosted_lock=threading.Lock(),
    )


async def _submit_during_slow_expansion(monkeypatch, bus, *, while_expanding):
    """Submit one turn whose image expansion is held; run ``while_expanding``
    (the grant ending), then let it finish. Returns the fake client."""
    release = threading.Event()
    started = threading.Event()

    def slow_expand(blocks, cwd):
        started.set()
        release.wait(5)
        return blocks

    monkeypatch.setattr(omp_module.turn_images, "expand_turn_blocks", slow_expand)
    session, fake, recorder, _broker = await _started_session()
    session.send_guard = lambda: hosted_authority.checker(bus)
    hosted_authority.GENERATION.set(bus.hosted_turn_generation)
    try:
        task = asyncio.ensure_future(session.submit_turn([{"type": "text", "text": "go"}]))
        await asyncio.get_running_loop().run_in_executor(None, started.wait, 5)
        while_expanding(session)
        release.set()
        await asyncio.wait_for(task, 5)
        await asyncio.sleep(0.05)
        return fake, recorder
    finally:
        release.set()
        await session.close()


async def test_a_prompt_is_sent_while_the_grant_still_holds(monkeypatch):
    fake, _ = await _submit_during_slow_expansion(
        monkeypatch, _bus(), while_expanding=lambda s: None
    )
    assert [c.message for c in fake.prompt_calls] == ["go"]


async def test_a_grant_released_during_image_expansion_is_not_sent(monkeypatch):
    bus = _bus()
    fake, recorder = await _submit_during_slow_expansion(
        monkeypatch,
        bus,
        while_expanding=lambda s: hosted_authority.interrupt(bus, None),
    )
    assert fake.prompt_calls == []
    rejected = [e for e in recorder.all if isinstance(e, InputState) and e.state == "rejected"]
    assert rejected and "access" in rejected[0].detail


async def test_a_delegation_that_expires_during_image_expansion_does_not_stop_the_send(
    monkeypatch,
):
    """``exp`` gates admission only: the turn already admitted is still sent."""
    bus = _bus()
    fake, _ = await _submit_during_slow_expansion(
        monkeypatch, bus, while_expanding=lambda s: time.sleep(0.4)
    )
    assert [c.message for c in fake.prompt_calls] == ["go"]


async def test_a_prompt_queued_behind_a_busy_executor_is_not_sent_after_revocation(monkeypatch):
    bus = _bus()
    session, fake, recorder, _broker = await _started_session()
    session.send_guard = lambda: hosted_authority.checker(bus)
    hosted_authority.GENERATION.set(bus.hosted_turn_generation)
    unblock = threading.Event()
    try:
        session._executor.submit(unblock.wait, 5)  # the executor is saturated
        task = asyncio.ensure_future(session.submit_turn([{"type": "text", "text": "go"}]))
        await asyncio.sleep(0.2)  # past the early check, queued behind the busy call
        assert fake.prompt_calls == []
        hosted_authority.interrupt(bus, None)
        unblock.set()
        await asyncio.wait_for(task, 5)
        await asyncio.sleep(0.05)
        assert fake.prompt_calls == []
    finally:
        unblock.set()
        await session.close()


async def test_a_prompt_is_never_sent_under_a_newer_grant_than_the_one_it_was_admitted_under(
    monkeypatch,
):
    bus = _bus()
    session, fake, _recorder, _broker = await _started_session()
    session.send_guard = lambda: hosted_authority.checker(bus)
    hosted_authority.GENERATION.set(bus.hosted_turn_generation)
    try:
        hosted_authority.interrupt(bus, None)
        # A later turn belongs to the same worker but has a different generation.
        assert hosted_authority.admit_internal(bus, None) is None
        hosted_authority.GENERATION.set(1)
        task = asyncio.ensure_future(session.submit_turn([{"type": "text", "text": "go"}]))
        await asyncio.wait_for(task, 5)
        assert fake.prompt_calls == []
    finally:
        await session.close()


async def test_the_send_check_never_sees_a_half_written_grant():
    """The check takes the lock admit/release take, so it cannot interleave
    with them (it does not, and cannot, order the provider call after it)."""
    bus = _bus()
    hosted_authority.GENERATION.set(bus.hosted_turn_generation)
    check = hosted_authority.checker(bus)
    done = threading.Event()
    with bus.hosted_lock:  # a release (or admit) in progress
        thread = threading.Thread(target=lambda: (check(), done.set()))
        thread.start()
        assert not done.wait(0.2)
    thread.join(2)
    assert done.is_set()


# -- a hosted prompt accepted while the omp agent is still starting ---------------


def _delayed_start_app(served_dir, tmp_path_factory, verifier, gate, built):
    from conftest import create_toy_app
    from test_hosted_session import _Sink
    from test_omp_session import FakeRpcClient, _tool_table

    from annealage_ember import sessions, settings
    from annealage_ember.session.omp import OmpSession
    from annealage_ember.session.permissions import PermissionBroker

    def build_session(on_event, *, bus):
        class SlowToStart(FakeRpcClient):
            def get_state(self):
                gate.wait(10)  # the agent coming up, in the executor thread
                return super().get_state()

        def client_factory(**kwargs):
            fake = SlowToStart(**kwargs)
            built.append(fake)
            return fake

        return OmpSession(
            on_event,
            cwd=str(served_dir),
            session_id="hosted-session",
            broker=PermissionBroker(on_event, timeout=2.0, no_viewer_grace=0.05),
            tool_table=_tool_table(),
            client_factory=client_factory,
            base_url="http://127.0.0.1:11434/v1",
        )

    state_dir = tmp_path_factory.mktemp("worker-state")
    sessions.create_session(state_dir, "hosted-session")
    return create_toy_app(
        served_dir,
        session_id="hosted-session",
        build_session=build_session,
        auth="hosted",
        runtime="job",
        hosted_verifier=verifier,
        hosted_worker_claims=SimpleNamespace(
            sub="usr_0b0c2f6e-6c1c-4f6a-9d2a-5d6f0e7a4a11",
            wsp="wsp_test",
            prj="prj_test",
            job="job_test",
            ops=("project.read", "project.exec"),
            exp=None,
        ),
        hosted_state_dir=state_dir,
        hosted_tool_ops={"mcp__toy__list_notes": "project.read"},
        settings=settings.resolve(tmp_path_factory.mktemp("service"), flags={"backend": "omp"}),
        state_sink=_Sink(),
        start_closed=True,
        idle_timeout=None,
    )


async def test_a_hosted_prompt_accepted_while_omp_starts_is_delivered_with_its_own_grant(
    served_dir, tmp_path_factory
):
    from test_hosted_authority_ws import _send, _Verifier

    gate, built = threading.Event(), []
    app = _delayed_start_app(served_dir, tmp_path_factory, _Verifier(), gate, built)
    await app.agent_start()
    try:
        held = await _send(app, "alice", "after the start")
        assert not any(c.prompt_calls for c in built)  # still starting; the prompt is deferred
        gate.set()
        for _ in range(100):
            if built and built[0].prompt_calls:
                break
            await asyncio.sleep(0.05)
        assert [c.message for c in built[0].prompt_calls] == ["after the start"]
        await held.close()
    finally:
        gate.set()
        await app.agent_stop()


async def test_a_hosted_prompt_waiting_for_omp_to_start_is_refused_once_interrupted_only(
    served_dir, tmp_path_factory
):
    from test_hosted_authority_ws import HELLO, _Held, _send, _Verifier

    for how in ("interrupted", "tab_closed", "expired"):
        gate, built = threading.Event(), []
        verifier = _Verifier(expiry=time.time() + 1.5 if how == "expired" else None)
        app = _delayed_start_app(served_dir, tmp_path_factory, verifier, gate, built)
        await app.agent_start()
        try:
            held = await _send(app, "alice", "wait")
            if how == "interrupted":
                interrupter = await _Held(app, "alice").open([HELLO, {"type": "interrupt"}])
            elif how == "tab_closed":
                await held.close()
            else:
                await asyncio.sleep(1.8)
            gate.set()
            await asyncio.sleep(1.0)
            if how == "interrupted":
                assert not built or built[0].prompt_calls == [], how
                await interrupter.close()
            else:
                assert built and [c.message for c in built[0].prompt_calls] == ["wait"], how
            if how != "tab_closed":
                await held.close()
        finally:
            gate.set()
            await app.agent_stop()


async def test_interrupt_is_not_queued_behind_a_prompt_that_is_waiting_for_omp(monkeypatch):
    """Abort has its own worker: the prompt call holds the session's executor
    while it waits for omp's response, and an abort queued there would wait too."""
    session, fake, _recorder, _broker = await _started_session()
    unblock = threading.Event()
    aborted = threading.Event()
    original = fake.prompt

    def slow_prompt(*args, **kwargs):
        unblock.wait(5)
        return original(*args, **kwargs)

    fake.prompt = slow_prompt
    fake.abort = lambda: aborted.set()
    try:
        task = asyncio.ensure_future(session.submit_turn([{"type": "text", "text": "go"}]))
        await asyncio.sleep(0.2)  # the prompt is now holding the executor
        await asyncio.wait_for(session.interrupt(), 2)
        assert aborted.is_set()
        unblock.set()
        await asyncio.wait_for(task, 5)
    finally:
        unblock.set()
        await session.close()


# -- stop_for_revocation: abort errors, acknowledged without a terminal, acknowledged with one --


async def _in_flight_turn(monkeypatch=None):
    session, fake, recorder, _broker = await _started_session()
    await session.submit_turn([{"type": "text", "text": "go"}])
    assert session._running and len(fake.prompt_calls) == 1
    return session, fake


async def test_an_abort_that_errors_kills_omp_and_fails_closed():
    session, fake = await _in_flight_turn()
    killed = []

    def broken_abort():
        raise RuntimeError("abort failed")

    fake.abort, fake.kill = broken_abort, lambda: killed.append(1) or True
    try:
        await session.stop_for_revocation(deadline=1.0, settle=0.3)
        assert killed == [1] and session.agent_status() == "unavailable"
    finally:
        await session.close()


async def test_an_acknowledged_abort_with_no_terminal_event_is_not_a_stopped_turn():
    session, fake = await _in_flight_turn()
    killed = []
    fake.kill = lambda: killed.append(1) or True
    try:
        await session.stop_for_revocation(
            deadline=1.0, settle=0.3
        )  # acked, but agent_end never comes
        assert fake.abort_calls == 1 and killed == [1]
        assert session.agent_status() == "unavailable"
    finally:
        await session.close()


async def test_an_acknowledged_abort_followed_by_the_terminal_event_is_a_clean_stop():
    session, fake = await _in_flight_turn()
    killed = []
    fake.kill = lambda: killed.append(1) or True
    try:
        task = asyncio.ensure_future(session.stop_for_revocation(deadline=1.0, settle=2.0))
        await asyncio.sleep(0.2)
        fake.push_agent_end()
        await asyncio.wait_for(task, 3)
        assert fake.abort_calls == 1 and killed == []
        assert session.agent_status() == "ready"
    finally:
        await session.close()


async def test_a_stop_for_a_turn_that_already_ended_does_nothing():
    session, fake, _r, _b = await _started_session()
    killed = []
    fake.kill = lambda: killed.append(1) or True
    try:
        await session.stop_for_revocation(deadline=0.3, settle=0.3)
        assert fake.abort_calls == 0 and killed == []
    finally:
        await session.close()


async def test_no_successor_is_admitted_until_the_revocation_stop_has_settled():
    """A late stop must never land on a turn that began after it was scheduled."""
    bus = _bus()
    gate = asyncio.Event()
    calls = []

    class Session:
        async def stop_for_revocation(self):
            calls.append("stop")
            await gate.wait()  # the old turn's abort is slow
            return True

    hosted_authority.interrupt(bus, Session())
    await asyncio.sleep(0.05)
    assert hosted_authority.admit_internal(bus, None) is not None  # stopping
    gate.set()
    await asyncio.sleep(0.05)
    assert hosted_authority.admit_internal(bus, None) is None
    assert calls == ["stop"]  # exactly one stop, the old turn's


# -- an unverified kill, a stalled kill, a written-but-unacknowledged prompt --------------------


class _Stopping:
    """The hosted side: what release does with the backend's answer."""

    def __init__(self, answer):
        self.answer = answer

    async def stop_for_revocation(self):
        return self.answer


async def test_a_kill_that_is_not_verified_fences_the_worker_so_no_successor_runs():
    from annealage_ember.session.base import AgentError  # noqa: F401

    for how in ("false", "raises", "stalls", "missing"):
        bus = _bus()
        session, fake = await _in_flight_turn()
        stall = threading.Event()
        try:
            if how == "false":
                fake.kill = lambda: False
            elif how == "raises":
                fake.kill = lambda: (_ for _ in ()).throw(OSError("EPERM"))
            elif how == "stalls":
                fake.kill = lambda stall=stall: stall.wait(10)
            # "missing": the client has no kill at all
            stopped = await session.stop_for_revocation(deadline=1.0, settle=0.2, kill_deadline=0.3)
            assert stopped is False, how
            assert session.agent_status() == "unavailable", how

            hosted_authority.interrupt(bus, _Stopping(stopped))
            await asyncio.sleep(0.1)
            assert bus.hosted_fenced is True, how
            assert hosted_authority.admit_internal(bus, None) is not None, how
        finally:
            stall.set()
            await session.close()


async def test_a_verified_kill_lets_the_worker_go_on_after_the_stop():
    bus = _bus()
    bus.hosted_fenced = False
    session, fake = await _in_flight_turn()
    fake.kill = lambda: True
    try:
        stopped = await session.stop_for_revocation(deadline=1.0, settle=0.2)
        assert stopped is True

        hosted_authority.interrupt(bus, _Stopping(stopped))
        await asyncio.sleep(0.1)
        assert bus.hosted_fenced is False
    finally:
        await session.close()


async def _hosted_send_failing_with(exc, monkeypatch=None):
    session, fake, recorder, _broker = await _started_session()
    bus = _bus()
    bus.hosted_fenced = False
    session.send_guard = lambda: hosted_authority.checker(bus)
    session.fence_hook = lambda: setattr(bus, "hosted_fenced", True)
    hosted_authority.GENERATION.set(bus.hosted_turn_generation)
    killed = []
    fake.kill = lambda: killed.append(1) or False  # and it cannot be verified
    fake.prompt = lambda *a, **k: (_ for _ in ()).throw(exc)
    await session.submit_turn([{"type": "text", "text": "go"}])
    return session, bus, killed, recorder


async def test_a_prompt_that_timed_out_after_the_write_tears_the_agent_down_and_fences():
    from omp_rpc.client import RpcTimeoutError

    session, bus, killed, recorder = await _hosted_send_failing_with(RpcTimeoutError("no reply"))
    try:
        assert killed == [1] and session.agent_status() == "unavailable"
        assert bus.hosted_fenced is True  # the kill could not be verified
        states = [e.state for e in recorder.all if isinstance(e, InputState)]
        assert "rejected" not in states and "uncertain" in states
    finally:
        await session.close()


async def test_a_prompt_omp_answered_with_an_error_is_a_plain_refusal():
    from omp_rpc.client import RpcCommandError

    session, bus, killed, recorder = await _hosted_send_failing_with(
        RpcCommandError(command="prompt", error="nope", code=None)
    )
    try:
        assert killed == [] and bus.hosted_fenced is False
        assert session.agent_status() == "ready"
        assert any(isinstance(e, InputState) and e.state == "rejected" for e in recorder.all)
    finally:
        await session.close()


async def test_a_manual_interrupt_with_a_failed_abort_ends_in_a_verified_kill_or_a_fence():
    for verified in (True, False):
        bus = _bus()
        session, fake = await _in_flight_turn()

        def broken_abort():
            raise RuntimeError("abort failed")

        fake.abort = broken_abort
        fake.kill = lambda verified=verified: verified
        try:
            hosted_authority.interrupt(bus, session)
            assert not bus.hosted_turn_live and bus.hosted_stopping == 1
            for _ in range(100):
                if bus.hosted_stopping == 0:
                    break
                await asyncio.sleep(0.05)
            assert bus.hosted_stopping == 0
            assert session.agent_status() == "unavailable"
            assert bus.hosted_fenced is (not verified), verified
        finally:
            await session.close()


async def test_a_manual_interrupt_that_stalls_past_the_deadline_is_still_torn_down():
    bus = _bus()
    session, fake = await _in_flight_turn()
    stuck = threading.Event()
    fake.abort = lambda: stuck.wait(10)  # the abort never answers
    fake.kill = lambda: True
    session_stop = session.stop_for_revocation

    async def quick(**_):
        return await session_stop(deadline=0.3, settle=0.3)

    session.stop_for_revocation = quick
    try:
        hosted_authority.interrupt(bus, session)
        for _ in range(100):
            if bus.hosted_stopping == 0:
                break
            await asyncio.sleep(0.05)
        assert session.agent_status() == "unavailable" and bus.hosted_fenced is False
    finally:
        stuck.set()
        await session.close()
