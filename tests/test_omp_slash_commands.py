"""``/compact`` and ``/clear`` on ``OmpSession``, and slash text that does reach ``prompt``.

The commands are the session's own methods, called from an inbound ``command``
frame: they never reach ``client.prompt``, they wait behind or refuse a running
turn, and they use the idle compaction's barrier, cold-summary-model switch and
model restore. Text that is sent to the model as an ordinary turn and happens to
start with ``/`` is sent behind a backslash, and one omp still answers without
running an agent (``agentInvoked: false``) ends its turn at once: omp then emits no
``agent_end``, which is what left a Mesh chat turn open for twelve minutes.
"""

import asyncio
import threading
from types import SimpleNamespace

import pytest

pytest.importorskip("omp_rpc")

from test_omp_cold_compaction import (  # noqa: E402
    COLD_AFTER,
    SUMMARY_MODEL,
    OrderedClient,
    _assistant,
    _compactions,
)
from test_omp_session import (  # noqa: E402
    _big_context,
    _finish_turn,
    _next_of,
    _started_session,
    _text,
    _until,
)

from annealage_ember.session import omp as omp_module  # noqa: E402
from annealage_ember.session.base import (  # noqa: E402
    AGENT_READY,
    CommandRefused,
    SessionReset,
    TurnEnd,
    Usage,
)

pytestmark = pytest.mark.asyncio


def _of(recorder, kind):
    return [event for event in recorder.all if isinstance(event, kind)]


def _states(recorder):
    return [(e.state, e.reason, e.trigger) for e in _compactions(recorder)]


# -- /compact ------------------------------------------------------------------


async def test_compact_passes_the_instructions_to_omp_and_never_prompts():
    session, fake, recorder, _ = await _started_session()
    try:
        _big_context(fake)
        await session.compact_conversation("  keep the pinout notes  ")
        await _until(lambda: not session.compacting)
        assert fake.compact_instructions == ["keep the pinout notes"]
        assert fake.prompt_calls == []
        assert _states(recorder) == [
            ("running", "Manual compaction started", "manual"),
            ("completed", "Manual compaction completed", "manual"),
        ]
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


async def test_compact_without_instructions_asks_omp_for_a_plain_compaction():
    session, fake, recorder, _ = await _started_session()
    try:
        await session.compact_conversation()
        await _until(lambda: not session.compacting)
        assert fake.compact_instructions == [None]
    finally:
        await session.close()


async def test_compact_does_not_wait_for_the_context_threshold():
    session, fake, recorder, _ = await _started_session(idle_compact_tokens=100000)
    try:
        fake.context_usage = SimpleNamespace(tokens=500, context_window=200000, percent=0.2)
        await session.compact_conversation()
        await _until(lambda: not session.compacting)
        assert fake.compact_calls == 1
    finally:
        await session.close()


async def test_a_manual_compaction_carries_the_manual_trigger_on_the_wire():
    session, fake, recorder, _ = await _started_session()
    try:
        await session.compact_conversation()
        await _until(lambda: not session.compacting)
        assert {e.to_wire().get("trigger") for e in _compactions(recorder)} == {"manual"}
    finally:
        await session.close()


async def test_compact_is_refused_while_a_turn_runs_and_the_turn_is_left_alone():
    session, fake, recorder, _ = await _started_session()
    try:
        await session.submit_turn(_text("work"))
        with pytest.raises(CommandRefused, match="A turn is running"):
            await session.compact_conversation("x")
        assert fake.compact_calls == 0 and fake.abort_calls == 0
        fake.push_agent_end()
        await _next_of(recorder, TurnEnd)
        await session.compact_conversation()
        await _until(lambda: not session.compacting)
        assert fake.compact_calls == 1
    finally:
        await session.close()


async def test_compact_is_refused_while_another_compaction_runs():
    session, fake, recorder, _ = await _started_session()
    release = threading.Event()
    fake.compact_hook = lambda: release.wait(5)
    try:
        await session.compact_conversation()
        await _until(lambda: fake.compact_calls == 1)
        for command in (session.compact_conversation(), session.clear_conversation()):
            with pytest.raises(CommandRefused, match="already being compacted or cleared"):
                await command
        release.set()
        await _until(lambda: not session.compacting)
        assert fake.compact_calls == 1 and fake.new_session_calls == 0
    finally:
        release.set()
        await session.close()


async def test_a_message_sent_during_a_manual_compaction_waits_for_it():
    session, fake, recorder, _ = await _started_session()
    release = threading.Event()
    fake.compact_hook = lambda: release.wait(5)
    try:
        await session.compact_conversation("brief")
        await _until(lambda: fake.compact_calls == 1)
        await session.submit_turn(_text("hello"))
        assert fake.prompt_calls == []
        release.set()
        await _until(lambda: len(fake.prompt_calls) == 1)
        assert fake.prompt_calls[0].message == "hello"
        assert [e.state for e in _compactions(recorder)][-1] == "completed"
    finally:
        release.set()
        await session.close()


@pytest.mark.parametrize(
    "error, state, reason",
    [
        (
            omp_module.RpcCommandError(command="compact", error="summary failed", code=None),
            "failed",
            "Backend refused compaction",
        ),
        (
            omp_module.RpcCommandError(
                command="compact", error="Nothing to compact (session too small)", code=None
            ),
            "skipped",
            "Nothing to compact: the conversation is too small",
        ),
        (RuntimeError("boom"), "failed", "Manual compaction failed"),
    ],
)
async def test_a_failed_compaction_releases_the_input_barrier_and_the_next_turn_goes(
    error, state, reason
):
    session, fake, recorder, _ = await _started_session()
    release = threading.Event()
    fake.compact_hook = lambda: release.wait(5)
    fake.compact_error = error
    try:
        await session.compact_conversation()
        await _until(lambda: fake.compact_calls == 1)
        await session.submit_turn(_text("typed meanwhile"))
        assert fake.prompt_calls == []
        release.set()
        await _until(lambda: len(fake.prompt_calls) == 1)
        assert fake.prompt_calls[0].message == "typed meanwhile"
        assert _states(recorder)[-1] == (state, reason, "manual")
        assert session.agent_status() == AGENT_READY and not session.compacting
        fake.push_agent_end()
        await _next_of(recorder, TurnEnd)
        # And a later turn, after the failure, is sent as usual.
        await session.submit_turn(_text("again"))
        assert [c.message for c in fake.prompt_calls] == ["typed meanwhile", "again"]
    finally:
        release.set()
        await session.close()


class ColdClient(OrderedClient):
    pass


async def test_compact_after_a_model_switch_uses_the_summary_model_and_restores_the_new_model():
    session, fake, recorder, _ = await _started_session(
        client_class=ColdClient,
        base_url=None,
        compaction_summary_model=SUMMARY_MODEL,
        compaction_cold_after=COLD_AFTER,
    )
    try:
        await session.set_model("anthropic/opus")
        fake.calls.clear()
        await session.compact_conversation("brief")
        await _until(lambda: not session.compacting)
        # Cold (the conversation's last message is old): summarised by the summary model,
        # then the model the human had just chosen, not the launch one, is put back.
        assert fake.calls == [
            ("set_model", "titan", "qwen4-35b-single"),
            ("compact",),
            ("set_model", "anthropic", "opus"),
            ("set_thinking_level", "high"),
        ]
        assert fake.compact_instructions == ["brief"]
        assert _states(recorder)[-1] == ("completed", "Manual compaction completed", "manual")
        assert [e.reason for e in _compactions(recorder) if e.state == "running"] == [
            "Manual compaction started (local summary)"
        ]
    finally:
        await session.close()


async def test_a_warm_conversation_is_compacted_by_its_own_model_after_a_switch():
    session, fake, recorder, _ = await _started_session(
        client_class=ColdClient,
        base_url=None,
        compaction_summary_model=SUMMARY_MODEL,
        compaction_cold_after=COLD_AFTER,
    )
    fake.messages = [_assistant(30)]
    try:
        await session.set_model("anthropic/opus")
        fake.calls.clear()
        await session.compact_conversation()
        await _until(lambda: not session.compacting)
        assert fake.calls == [("compact",)]
        assert fake.model.id == "opus"
    finally:
        await session.close()


# -- /clear --------------------------------------------------------------------


async def test_clear_starts_a_new_omp_conversation_and_says_so():
    files = []
    session, fake, recorder, _ = await _started_session(on_session_file=files.append)
    try:
        fake.cost = 2.0
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: _of(recorder, Usage))
        epoch = [e.usage_epoch for e in _of(recorder, Usage)][-1]
        before = len(recorder.all)
        await session.clear_conversation()
        assert fake.new_session_calls == 1
        assert fake.prompt_calls[0].message == "work" and len(fake.prompt_calls) == 1
        new = recorder.all[before:]
        resets = [e for e in new if isinstance(e, SessionReset)]
        assert len(resets) == 1
        usage = [e for e in new if isinstance(e, Usage)][-1]
        assert recorder.all.index(resets[0]) < recorder.all.index(usage)
        assert usage.usage_epoch > epoch
        assert usage.context is None and usage.cost_usd == 0.0
        assert session.sdk_session_id == "omp-sess-new-1"
        assert session.session_file == "/sessions/omp-sess-new-1.jsonl"
        assert files[-1] == "/sessions/omp-sess-new-1.jsonl"
        assert not session.compacting and session.agent_status() == AGENT_READY
        # The next message is an ordinary turn on the new conversation.
        await session.submit_turn(_text("fresh start"))
        assert [c.message for c in fake.prompt_calls] == ["work", "fresh start"]
    finally:
        await session.close()


async def test_clear_is_refused_while_a_turn_runs_and_changes_nothing():
    session, fake, recorder, _ = await _started_session()
    try:
        await session.submit_turn(_text("work"))
        with pytest.raises(CommandRefused, match="A turn is running"):
            await session.clear_conversation()
        assert fake.new_session_calls == 0 and _of(recorder, SessionReset) == []
    finally:
        await session.close()


@pytest.mark.parametrize(
    "setup, message",
    [
        (lambda fake: setattr(fake, "new_session_cancelled", True), "declined"),
        (
            lambda fake: setattr(
                fake,
                "new_session_error",
                omp_module.RpcCommandError(command="new_session", error="busy", code=None),
            ),
            "could not start",
        ),
    ],
)
async def test_a_clear_omp_will_not_do_is_refused_and_the_session_carries_on(setup, message):
    session, fake, recorder, _ = await _started_session()
    setup(fake)
    try:
        with pytest.raises(CommandRefused, match=message):
            await session.clear_conversation()
        assert _of(recorder, SessionReset) == []
        assert not session.compacting and session.agent_status() == AGENT_READY
        await session.submit_turn(_text("still here"))
        assert [c.message for c in fake.prompt_calls] == ["still here"]
    finally:
        await session.close()


async def test_a_conversation_bound_to_a_saved_identity_is_not_cleared():
    session, fake, recorder, _ = await _started_session()
    try:
        session._strict_resume = True
        with pytest.raises(CommandRefused, match="saved identity"):
            await session.clear_conversation()
        assert fake.new_session_calls == 0
    finally:
        await session.close()


async def test_a_message_sent_while_clearing_goes_to_the_new_conversation():
    session, fake, recorder, _ = await _started_session()
    gate = threading.Event()
    original = fake.new_session

    def slow(parent_session=None):
        gate.wait(5)
        return original(parent_session)

    fake.new_session = slow
    try:
        task = asyncio.ensure_future(session.clear_conversation())
        await _until(lambda: session.compacting)
        await session.submit_turn(_text("after"))
        assert fake.prompt_calls == []
        gate.set()
        await task
        await _until(lambda: len(fake.prompt_calls) == 1)
        assert fake.new_session_calls == 1 and fake.prompt_calls[0].message == "after"
    finally:
        gate.set()
        await session.close()
