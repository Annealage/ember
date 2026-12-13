"""``OmpSession(ask_forms=True)`` against a real ``omp`` process.

The model is the scripted loopback stand-in (``tests/omp_loopback.py``): it calls
``ask`` with one HTML form, and the next request carries whatever omp made of the
answer, so these runs show the whole path, omp's ``form`` request, the
``FormRequest`` event, the answer written back and what the model reads, with no
network, credentials or paid call.

They need an omp whose ``ask`` sends ``form`` requests: upstream 19.6.0 or later,
or a build that carries them (the omp-connected fork's 19.4.0). The ``omp`` on
``PATH`` is often older, so the binary is named by ``ANNEALAGE_OMP_FORMS_BINARY``
and the module is skipped without it.
"""

import asyncio
import os
import shutil

import pytest

# omp-rpc needs Python 3.11 or later; the 3.10 CI job does not install it.
pytest.importorskip("omp_rpc")

from omp_loopback import MODEL, LoopbackModel, loopback_env, write_agent_dir  # noqa: E402

from annealage_ember.session.base import (  # noqa: E402
    AGENT_READY,
    AgentError,
    FormRequest,
    FormResolved,
    ToolResult,
    TurnEnd,
)
from annealage_ember.session.omp import OmpSession  # noqa: E402

BINARY = os.environ.get("ANNEALAGE_OMP_FORMS_BINARY")

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(not BINARY, reason="ANNEALAGE_OMP_FORMS_BINARY names no omp with forms"),
]

HTML = (
    "<form><fieldset><legend>Which database?</legend>"
    '<label><input type="radio" name="db" value="pg" checked> Postgres</label>'
    '<label><input type="radio" name="db" value="my"> MySQL</label></fieldset>'
    '<label>Notes <input type="text" name="notes" value="hi"></label>'
    '<label><input type="checkbox" name="opt" value="a" checked> A</label>'
    '<label><input type="checkbox" name="opt" value="b"> B</label>'
    '<label>Size <input type="number" name="n" min="1" max="9" value="3"></label></form>'
)


@pytest.fixture
def rig(monkeypatch, tmp_path):
    built = []

    async def start(script, viewers=1):
        model = LoopbackModel(script)
        agent_dir = write_agent_dir(model.port)
        for key, value in loopback_env(agent_dir).items():
            monkeypatch.setenv(key, value)
        events = []
        session = OmpSession(
            events.append,
            cwd=str(tmp_path),
            session_id="live-forms",
            broker=None,
            model=MODEL,
            agent_dir=agent_dir,
            binary=BINARY,
            session_dir=tmp_path / "omp",
            ask_forms=True,
        )
        built.append((session, model, agent_dir))
        await session.start()
        assert session.agent_status() == AGENT_READY, events
        session.on_viewer_presence(viewers)
        return session, model, events

    yield start
    for _session, model, agent_dir in built:
        model.close()
        shutil.rmtree(agent_dir, ignore_errors=True)


async def _until(events, kind, *, timeout=30.0, tolerate_abort=False):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    seen = 0
    while loop.time() < deadline:
        while seen < len(events):
            event = events[seen]
            seen += 1
            if isinstance(event, AgentError) and not (
                tolerate_abort and "Interrupted by user" in event.stderr
            ):
                raise AssertionError("agent error: %r" % (event,))
            if isinstance(event, kind):
                return event
        await asyncio.sleep(0.05)
    raise AssertionError("timed out waiting for %s: %r" % (kind.__name__, events))


async def test_the_model_asks_a_form_the_human_answers_and_the_model_reads_the_answer(rig):
    session, model, events = await rig([("call", "ask", {"html": HTML}), ("text", "done")])
    try:
        await session.submit_turn([{"type": "text", "text": "ask me"}])
        request = await _until(events, FormRequest)
        assert request.html == HTML

        await session.answer_form(
            request.request_id, {"db": "my", "notes": "yo", "opt": ["a", "b"], "n": 5}, by="ann"
        )
        resolved = await _until(events, FormResolved)
        assert (resolved.request_id, resolved.outcome, resolved.by) == (
            request.request_id,
            "submitted",
            "ann",
        )
        await _until(events, TurnEnd)

        assert model.tool_names(0).count("ask") == 1
        output = model.tool_output("call_0")
        for part in ('"db": "my"', '"notes": "yo"', '"n": 5', '"a"', '"b"'):
            assert part in output
        assert [e.is_error for e in events if isinstance(e, ToolResult)] == [False]
    finally:
        await session.close()


async def test_cancelling_the_form_aborts_the_turn_as_omp_does_for_a_cancelled_ask(rig):
    session, model, events = await rig([("call", "ask", {"html": HTML}), ("text", "done")])
    try:
        await session.submit_turn([{"type": "text", "text": "ask me"}])
        request = await _until(events, FormRequest)
        await session.answer_form(request.request_id, None)
        resolved = await _until(events, FormResolved)
        assert resolved.outcome == "cancelled"
        await _until(events, TurnEnd, tolerate_abort=True)
        # The aborted turn never reaches the model again.
        assert len(model.requests) == 1
    finally:
        await session.close()


async def test_a_form_asked_with_no_viewer_connected_waits_and_can_be_answered_later(rig):
    session, model, events = await rig(
        [("call", "ask", {"html": HTML}), ("text", "done")], viewers=0
    )
    try:
        await session.submit_turn([{"type": "text", "text": "ask me"}])
        request = await _until(events, FormRequest)
        await asyncio.sleep(0.5)
        assert not [e for e in events if isinstance(e, FormResolved)]
        await session.answer_form(request.request_id, {"db": "pg"})
        await _until(events, TurnEnd)
        assert '"db": "pg"' in model.tool_output("call_0")
    finally:
        await session.close()


async def test_interrupting_a_turn_that_waits_on_a_form_closes_the_form(rig):
    session, model, events = await rig([("call", "ask", {"html": HTML}), ("text", "done")])
    try:
        await session.submit_turn([{"type": "text", "text": "ask me"}])
        request = await _until(events, FormRequest)
        await session.interrupt()
        resolved = await _until(events, FormResolved)
        assert resolved.request_id == request.request_id
        assert resolved.outcome == "omp_cancelled"
    finally:
        await session.close()
