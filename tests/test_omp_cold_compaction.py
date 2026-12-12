"""Cold compaction: a summary model for a compaction Ember starts when the last assistant message is old."""

import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

pytest.importorskip("omp_rpc")

from omp_conversation import write_conversation  # noqa: E402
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
COLD_AFTER = 15 * 60.0


def _assistant(age_seconds, **extra):
    return {"role": "assistant", "timestamp": (time.time() - age_seconds) * 1000, **extra}


class OrderedClient(FakeRpcClient):
    """Records every model, thinking and compact call in one list, so their order is observable."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.calls = []
        self.set_model_error = None
        self.restore_error = None
        self.model = SimpleNamespace(provider="anthropic", id="sonnet")
        self.thinking_level = "high"
        self.messages = [_assistant(COLD_AFTER + 600)]

    def set_model(self, provider, model_id):
        self.calls.append(("set_model", provider, model_id))
        is_summary = (provider, model_id) == ("titan", "qwen4-35b-single")
        if is_summary and self.set_model_error is not None:
            raise self.set_model_error
        if not is_summary and self.restore_error is not None:
            raise self.restore_error
        return super().set_model(provider, model_id)

    def set_thinking_level(self, level):
        self.calls.append(("set_thinking_level", level))
        return super().set_thinking_level(level)

    def _request(self, command, **payload):
        assert command == "get_state"
        return {"isCompacting": False}

    def compact(self, custom_instructions=None):
        self.calls.append(("compact",))
        return super().compact(custom_instructions)


class ResumedClient(OrderedClient):
    """A conversation that was open long ago and is large."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        _big_context(self)


async def _session(model=SUMMARY_MODEL, client_class=OrderedClient, **kwargs):
    return await _started_session(
        client_class=client_class,
        idle_compact_tokens=100000,
        idle_compact_after=0.05,
        compaction_summary_model=model,
        compaction_cold_after=COLD_AFTER,
        **kwargs,
    )


def _compactions(recorder):
    return [e for e in recorder.all if isinstance(e, Compaction)]


async def _idle_compaction(session, fake, recorder):
    _big_context(fake)
    await _finish_turn(session, fake, recorder)
    await _until(lambda: any(e.state in ("completed", "failed") for e in _compactions(recorder)))
    await _until(lambda: not session.compacting)


async def test_a_cold_conversation_is_summarised_by_the_summary_model_and_the_session_model_restored():
    session, fake, recorder, _ = await _session(base_url=None)
    try:
        await _idle_compaction(session, fake, recorder)
        assert fake.calls == [
            ("set_model", "titan", "qwen4-35b-single"),
            ("compact",),
            ("set_model", "anthropic", "sonnet"),
            ("set_thinking_level", "high"),
        ]
        assert [e.reason for e in _compactions(recorder) if e.state == "running"] == [
            "Idle compaction started (local summary)"
        ]
        assert [e.state for e in _compactions(recorder)][-1] == "completed"
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


async def test_the_summary_model_is_a_bare_id_on_the_pinned_provider_when_a_base_url_is_set():
    session, fake, recorder, _ = await _session(model="qwen4")
    try:
        await _idle_compaction(session, fake, recorder)
        assert fake.calls[0] == ("set_model", omp_module._provider_id(), "qwen4")
    finally:
        await session.close()


async def test_a_warm_conversation_is_left_to_omp():
    session, fake, recorder, _ = await _session(base_url=None)
    fake.messages = [_assistant(60), {"role": "user", "timestamp": time.time() * 1000}]
    try:
        await _idle_compaction(session, fake, recorder)
        assert fake.calls == [("compact",)]
        assert [e.reason for e in _compactions(recorder) if e.state == "running"] == [
            "Idle compaction started"
        ]
    finally:
        await session.close()


async def test_the_age_is_the_last_assistant_message_not_a_later_user_message():
    session, fake, recorder, _ = await _session(base_url=None)
    fake.messages = [_assistant(COLD_AFTER + 60), {"role": "user", "timestamp": time.time() * 1000}]
    try:
        await _idle_compaction(session, fake, recorder)
        assert fake.calls[0] == ("set_model", "titan", "qwen4-35b-single")
    finally:
        await session.close()


@pytest.mark.parametrize(
    "history",
    [
        [],
        [{"role": "user", "timestamp": 1}],
        [{"role": "assistant"}],
        [_assistant(0, timestamp=None)],
    ],
)
async def test_an_unknown_age_is_cold(history):
    session, fake, recorder, _ = await _session(base_url=None)
    fake.messages = history
    try:
        await _idle_compaction(session, fake, recorder)
        assert fake.calls[0] == ("set_model", "titan", "qwen4-35b-single")
    finally:
        await session.close()


async def test_a_conversation_that_cannot_be_read_is_cold():
    session, fake, recorder, _ = await _session(base_url=None)
    fake.messages_error = RuntimeError("busy")
    try:
        await _idle_compaction(session, fake, recorder)
        assert fake.calls[0] == ("set_model", "titan", "qwen4-35b-single")
    finally:
        await session.close()


async def test_without_a_summary_model_the_conversation_is_never_read_or_switched():
    session, fake, recorder, _ = await _session(model="", base_url=None)
    fake.messages_error = AssertionError("get_messages must not be called")
    try:
        await _idle_compaction(session, fake, recorder)
        assert fake.calls == [("compact",)]
    finally:
        await session.close()


async def test_a_summary_model_that_cannot_be_set_leaves_the_conversation_untouched():
    session, fake, recorder, _ = await _session(base_url=None)
    fake.set_model_error = omp_module.RpcCommandError(
        command="set_model", error="Model not found", code=None
    )
    try:
        await _idle_compaction(session, fake, recorder)
        assert ("compact",) not in fake.calls
        assert fake.calls == [
            ("set_model", "titan", "qwen4-35b-single"),
            ("set_model", "anthropic", "sonnet"),
            ("set_thinking_level", "high"),
        ]
        assert [e.state for e in _compactions(recorder)][-1] == "failed"
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


async def test_a_failed_compact_restores_the_model_and_reports_failed():
    session, fake, recorder, _ = await _session(base_url=None)
    fake.compact_error = omp_module.RpcCommandError(
        command="compact", error="summary failed", code=None
    )
    try:
        await _idle_compaction(session, fake, recorder)
        assert fake.calls[-2:] == [
            ("set_model", "anthropic", "sonnet"),
            ("set_thinking_level", "high"),
        ]
        assert [e.state for e in _compactions(recorder)][-1] == "failed"
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


async def test_a_timed_out_compact_is_restored_only_after_it_settles():
    session, fake, recorder, _ = await _session(base_url=None)
    fake.compact_error = omp_module.RpcTimeoutError("timed out")
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: any(e.state == "unknown" for e in _compactions(recorder)))
        await _until(lambda: not session.compacting, timeout=10)
        assert fake.calls[-1] == ("set_thinking_level", "high")
        assert [e.state for e in _compactions(recorder)][-1] == "unknown"
    finally:
        await session.close()


async def test_a_model_that_cannot_be_restored_fails_the_session():
    session, fake, recorder, _ = await _session(base_url=None)
    fake.restore_error = RuntimeError("provider gone")
    try:
        await _idle_compaction(session, fake, recorder)
        assert [e.state for e in _compactions(recorder)][-1] == "failed"
        assert "completed" not in [e.state for e in _compactions(recorder)]
        assert session.agent_status() != AGENT_READY
    finally:
        await session.close()


async def test_a_session_model_omp_does_not_name_is_not_switched():
    session, fake, recorder, _ = await _session(base_url=None)
    fake.model = None
    try:
        await _idle_compaction(session, fake, recorder)
        assert fake.calls == []
        assert [e.reason for e in _compactions(recorder)][-1] == (
            "Session model unknown; not compacting"
        )
    finally:
        await session.close()


async def test_a_cold_resumed_conversation_is_compacted_before_the_first_prompt(tmp_path):
    conversation = write_conversation(tmp_path / "conversation.jsonl")
    session, fake, recorder, _ = await _session(
        client_class=ResumedClient,
        base_url=None,
        session_dir=tmp_path / "omp",
        resume=str(conversation),
    )
    try:
        assert session.compacting
        await session.submit_turn(_text("welcome back"))
        await _until(lambda: not session.compacting)
        assert fake.calls[:2] == [("set_model", "titan", "qwen4-35b-single"), ("compact",)]
        await _until(lambda: len(fake.prompt_calls) == 1)
        assert fake.prompt_calls[0].message == "welcome back"
        assert fake.model.id == "sonnet"  # the prompt runs on the session model again
    finally:
        await session.close()


async def test_a_prompt_sent_while_a_resumed_compaction_runs_waits_for_it(tmp_path):
    release = threading.Event()
    conversation = write_conversation(tmp_path / "conversation.jsonl")

    class SlowClient(ResumedClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.compact_hook = lambda: release.wait(5)

    session, fake, recorder, _ = await _session(
        client_class=SlowClient,
        base_url=None,
        session_dir=tmp_path / "omp",
        resume=str(conversation),
    )
    try:
        await _until(lambda: ("compact",) in fake.calls)
        await session.submit_turn(_text("welcome back"))
        await asyncio.sleep(0.1)
        assert fake.prompt_calls == []
        release.set()
        await _until(lambda: len(fake.prompt_calls) == 1)
        assert fake.model.id == "sonnet"
    finally:
        release.set()
        await session.close()


async def test_a_warm_resumed_conversation_is_not_compacted_at_startup(tmp_path):
    conversation = write_conversation(tmp_path / "conversation.jsonl")

    class WarmResumed(ResumedClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.messages = [_assistant(30)]

    session, fake, recorder, _ = await _session(
        client_class=WarmResumed,
        base_url=None,
        session_dir=tmp_path / "omp",
        resume=str(conversation),
    )
    try:
        await _until(lambda: not session.compacting)
        assert fake.calls == []
        assert _compactions(recorder) == [] or _compactions(recorder)[0].state == "eligible"
    finally:
        await session.close()


async def test_a_small_cold_resumed_conversation_is_left_alone(tmp_path):
    conversation = write_conversation(tmp_path / "conversation.jsonl")

    class SmallResumed(ResumedClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            _big_context(self, tokens=50000)

    session, fake, recorder, _ = await _session(
        client_class=SmallResumed,
        base_url=None,
        session_dir=tmp_path / "omp",
        resume=str(conversation),
    )
    try:
        assert not session.compacting
        assert fake.calls == []
    finally:
        await session.close()


async def test_a_resumed_conversation_without_a_summary_model_waits_for_the_idle_clock(tmp_path):
    conversation = write_conversation(tmp_path / "conversation.jsonl")
    session, fake, recorder, _ = await _session(
        model="",
        client_class=ResumedClient,
        base_url=None,
        session_dir=tmp_path / "omp",
        resume=str(conversation),
    )
    try:
        assert not session.compacting
        await _until(lambda: ("compact",) in fake.calls)
        assert fake.calls == [("compact",)]  # plain compact once the idle clock ran out
    finally:
        await session.close()


@pytest.mark.parametrize(
    ("messages", "age"),
    [
        ([], None),
        ([{"role": "user", "timestamp": 5}], None),
        ([{"role": "assistant", "timestamp": 1_000_000}], 4_000.0),
        ([{"role": "assistant", "timestamp": 1_000_000, "completedAt": 3_000_000}], 2_000.0),
        ([{"role": "assistant", "timestamp": 9_000_000}], 0.0),  # clock behind the message
        ([{"role": "assistant", "timestamp": 1_000_000}, {"role": "toolResult"}], 4_000.0),
        ([{"role": "assistant", "timestamp": True}], None),
        ([{"role": "assistant", "timestamp": 0}], None),
    ],
)
def test_the_age_is_taken_from_the_last_assistant_message_in_wall_clock_seconds(messages, age):
    assert omp_module._assistant_age(messages, 5_000.0) == age


async def test_the_cold_time_must_be_positive():
    with pytest.raises(ValueError, match="compaction_cold_after"):
        await _started_session(compaction_cold_after=0)


async def test_a_summary_model_must_be_a_string():
    with pytest.raises(ValueError, match="compaction_summary_model"):
        await _started_session(compaction_summary_model=None)
