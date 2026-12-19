"""Slash text that is sent to omp as an ordinary message.

omp runs a prompt that is one of its own slash commands itself, answers it with
``agentInvoked: false`` and starts no agent, so no ``agent_start`` or ``agent_end``
follows. ``OmpSession`` used to leave such a turn open for ever (a Mesh chat turn
that was `/compact`, open for twelve minutes). Text a human sends is now sent
behind a backslash so omp does not take it for a command, and a prompt omp still
answers without running an agent ends its turn at once.
"""

import asyncio
import threading

import pytest

pytest.importorskip("omp_rpc")

from test_omp_session import (  # noqa: E402
    FakeRpcClient,
    _next_of,
    _started_session,
    _text,
    _until,
)

from annealage_ember.session.base import AGENT_READY, InputState, TurnEnd  # noqa: E402

pytestmark = pytest.mark.asyncio


def _of(recorder, kind):
    return [event for event in recorder.all if isinstance(event, kind)]


class AgentlessClient(FakeRpcClient):
    """What ``RpcClient._submit_prompt`` does for a prompt omp handled itself: it answers
    ``agentInvoked: false``, so no agent runs and no ``agent_end`` follows."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.submitted = []
        self.agent_invoked = False
        self._ids = 0

    def _next_request_id(self):
        self._ids += 1
        return "req_%d" % self._ids

    def _submit_prompt(self, command_type, request_id, **payload):
        assert command_type == "prompt"
        self.submitted.append(payload)
        return self.agent_invoked


async def test_slash_text_sent_as_a_turn_is_escaped_so_omp_does_not_run_it():
    session, fake, recorder, _ = await _started_session()
    try:
        for text in ("/foo bar", "/compact", "/compact now"):
            await session.submit_turn(_text(text))
            fake.push_agent_end()
            await _next_of(recorder, TurnEnd)
        assert [c.message for c in fake.prompt_calls] == [
            "\\/foo bar",
            "\\/compact",
            "\\/compact now",
        ]
        await session.submit_turn(_text("not /a command"))
        assert fake.prompt_calls[-1].message == "not /a command"
    finally:
        await session.close()


async def test_a_prompt_omp_answers_without_running_an_agent_ends_its_turn():
    session, fake, recorder, _ = await _started_session(client_class=AgentlessClient)
    try:
        await session.submit_turn(_text("/compact"))
        end = await _next_of(recorder, TurnEnd)
        assert end.turn == 1 and end.stop_reason == "end_turn"
        assert fake.submitted[0]["message"] == "\\/compact"
        states = [e.state for e in _of(recorder, InputState)]
        assert states == ["received", "provider_ack"]
        assert not session._running and session._active_input_id is None
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


async def test_a_turn_behind_a_prompt_that_ran_no_agent_is_still_sent():
    session, fake, recorder, _ = await _started_session(client_class=AgentlessClient)
    release = threading.Event()
    sent = threading.Event()
    original = fake._submit_prompt

    def held(command_type, request_id, **payload):
        if not fake.submitted:
            sent.set()
            release.wait(5)
        return original(command_type, request_id, **payload)

    fake._submit_prompt = held
    try:
        first = asyncio.ensure_future(session.submit_turn(_text("/anything")))
        await _until(sent.is_set)
        await session.submit_turn(_text("second"))
        assert fake.submitted == []
        release.set()
        await first
        assert (await _next_of(recorder, TurnEnd)).turn == 1
        await _until(lambda: len(fake.submitted) == 2)
        assert fake.submitted[1]["message"] == "second"
    finally:
        release.set()
        await session.close()


async def test_a_prompt_that_ran_an_agent_leaves_its_turn_open_until_agent_end():
    session, fake, recorder, _ = await _started_session(client_class=AgentlessClient)
    fake.agent_invoked = True
    try:
        await session.submit_turn(_text("hello"))
        await asyncio.sleep(0.05)
        assert _of(recorder, TurnEnd) == [] and session._running
        fake.push_agent_end()
        assert (await _next_of(recorder, TurnEnd)).turn == 1
    finally:
        await session.close()
