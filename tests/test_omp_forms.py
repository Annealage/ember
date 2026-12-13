"""``OmpSession`` and omp's ``ask`` tool: a ``form`` UI request becomes a
``FormRequest``, the human's answer goes back as ``extension_ui_response``
data, and omp's own ``cancel`` frame, its timeout, a missing viewer and a
closing session each end the form once.

The client is the fake ``test_omp_session`` drives. ``push_ui_request`` runs on a
worker thread, as ``omp_rpc``'s reader would, so the tests also show that the
reader thread returns without waiting for the human.
"""

import asyncio
import time
from types import SimpleNamespace

import pytest
from test_omp_session import FakeRpcClient, _started_session

from annealage_ember.session.base import (
    AGENT_UNAVAILABLE,
    FormRequest,
    FormResolved,
    UnknownRequest,
)
from annealage_ember.session.omp import OmpSession

pytestmark = pytest.mark.asyncio

HTML = '<form><fieldset><legend>Which db?</legend><input type="radio" name="db" value="pg"></fieldset></form>'

ASK_WITH_FORMS = {
    "name": "ask",
    "parameters": {"type": "object", "properties": {"html": {"type": "string"}}},
}
ASK_WITH_QUESTIONS = {
    "name": "ask",
    "parameters": {"type": "object", "properties": {"questions": {"type": "array"}}},
}


class FormUiRequest:
    """The ``ExtensionUiRequest`` fields the session reads for a form or a cancel."""

    def __init__(self, id, method="form", html=HTML, timeout=None, target_id=None):
        self.id = id
        self.method = method
        self.html = html
        self.timeout = timeout
        self.target_id = target_id

    def requires_response(self):
        return self.method in {"select", "input", "editor", "ask", "form"}


class FormFake(FakeRpcClient):
    """The fake with ``get_state``'s tool dump a test can swap."""

    dump_tools = [ASK_WITH_FORMS]

    def request_raw(self, command_type, **payload):
        assert command_type == "get_state"
        return {"dumpTools": self.dump_tools}


class OldAskFake(FormFake):
    dump_tools = [ASK_WITH_QUESTIONS]


async def _session(**kwargs):
    kwargs.setdefault("client_class", FormFake)
    kwargs.setdefault("ask_forms", True)
    return await _started_session(**kwargs)


async def _push(fake, request):
    await asyncio.get_running_loop().run_in_executor(None, fake.push_ui_request, request)
    # The loop hop the reader thread scheduled.
    await asyncio.sleep(0.01)


def _forms(recorder):
    return [e for e in recorder.all if isinstance(e, (FormRequest, FormResolved))]


async def test_a_form_request_is_announced_and_its_answer_goes_back_to_omp():
    session, fake, recorder, _ = await _session()
    try:
        await _push(fake, FormUiRequest("f1", timeout=60000))
        (event,) = _forms(recorder)
        assert isinstance(event, FormRequest)
        assert (event.request_id, event.html, event.timeout_ms) == ("f1", HTML, 60000)

        await session.answer_form("f1", {"db": "pg", "n": 3, "opt": ["a"]}, by="ann")

        assert fake.data_sent == [("f1", {"db": "pg", "n": 3, "opt": ["a"]})]
        assert fake.cancellations == []
        resolved = _forms(recorder)[-1]
        assert (resolved.request_id, resolved.outcome, resolved.by) == ("f1", "submitted", "ann")
    finally:
        await session.close()


async def test_the_reader_thread_is_not_held_while_the_human_decides():
    session, fake, recorder, _ = await _session()
    try:
        started = time.monotonic()
        await asyncio.get_running_loop().run_in_executor(
            None, fake.push_ui_request, FormUiRequest("f1")
        )
        assert time.monotonic() - started < 1.0
        # Nothing has been sent to omp: the form is simply waiting.
        assert fake.data_sent == [] and fake.cancellations == []
        # The session is otherwise live: a second request is taken at once.
        await asyncio.get_running_loop().run_in_executor(
            None, fake.push_ui_request, FormUiRequest("f2")
        )
        await asyncio.sleep(0.01)
        assert [e.request_id for e in _forms(recorder)] == ["f1", "f2"]
    finally:
        await session.close()


async def test_cancelling_a_form_sends_the_cancel_and_resolves_it():
    session, fake, recorder, _ = await _session()
    try:
        await _push(fake, FormUiRequest("f1"))
        await session.answer_form("f1", None, by="ann")
        assert fake.cancellations == ["f1"]
        assert fake.data_sent == []
        assert _forms(recorder)[-1].outcome == "cancelled"
    finally:
        await session.close()


async def test_a_second_answer_and_an_answer_to_an_unknown_form_are_refused_and_send_nothing():
    session, fake, recorder, _ = await _session()
    try:
        await _push(fake, FormUiRequest("f1"))
        await session.answer_form("f1", {"db": "pg"})
        with pytest.raises(UnknownRequest):
            await session.answer_form("f1", {"db": "my"})
        with pytest.raises(UnknownRequest):
            await session.answer_form("f1", None)
        with pytest.raises(UnknownRequest):
            await session.answer_form("other", {"db": "my"})
        assert fake.data_sent == [("f1", {"db": "pg"})]
        assert fake.cancellations == []
        assert len([e for e in _forms(recorder) if isinstance(e, FormResolved)]) == 1
    finally:
        await session.close()


async def test_data_of_the_wrong_type_is_refused_before_anything_is_sent():
    session, fake, recorder, _ = await _session()
    try:
        await _push(fake, FormUiRequest("f1"))
        for bad in ({"a": None}, {"a": float("nan")}, {"a": [1]}, ["a"]):
            with pytest.raises(ValueError):
                await session.answer_form("f1", bad)
        assert fake.data_sent == []
        await session.answer_form("f1", {"a": "ok"})
        assert fake.data_sent == [("f1", {"a": "ok"})]
    finally:
        await session.close()


async def test_a_cancel_frame_from_omp_dismisses_the_form_and_a_late_answer_is_ignored():
    session, fake, recorder, _ = await _session()
    try:
        await _push(fake, FormUiRequest("f1"))
        await _push(fake, FormUiRequest("c1", method="cancel", target_id="f1"))

        assert _forms(recorder)[-1].outcome == "omp_cancelled"
        with pytest.raises(UnknownRequest):
            await session.answer_form("f1", {"db": "pg"})
        assert fake.data_sent == [] and fake.cancellations == []
    finally:
        await session.close()


async def test_a_cancel_frame_after_the_timeout_names_the_timeout():
    session, fake, recorder, _ = await _session()
    try:
        await _push(fake, FormUiRequest("f1", timeout=100))
        await asyncio.sleep(0.15)
        await _push(fake, FormUiRequest("c1", method="cancel", target_id="f1"))
        assert _forms(recorder)[-1].outcome == "timeout"
    finally:
        await session.close()


async def test_a_cancel_frame_for_a_form_already_answered_is_ignored():
    session, fake, recorder, _ = await _session()
    try:
        await _push(fake, FormUiRequest("f1"))
        await session.answer_form("f1", {"db": "pg"})
        await _push(fake, FormUiRequest("c1", method="cancel", target_id="f1"))
        assert [e.outcome for e in _forms(recorder) if isinstance(e, FormResolved)] == ["submitted"]
    finally:
        await session.close()


async def test_a_form_stays_open_while_no_viewer_is_connected_and_through_viewers_leaving():
    """omp aborts its turn when an ask is cancelled, so a form is not cancelled for want of
    a viewer: it waits for the human to come back, and the session stays busy meanwhile."""
    session, fake, recorder, _ = await _session(viewer_count=0)
    try:
        await _push(fake, FormUiRequest("f1"))
        session.on_viewer_presence(1)
        session.on_viewer_presence(0)
        await asyncio.sleep(0.3)
        assert [type(e) for e in _forms(recorder)] == [FormRequest]
        assert fake.cancellations == []
        assert session.idle_busy
        await session.answer_form("f1", {"db": "pg"})
        assert fake.data_sent == [("f1", {"db": "pg"})]
    finally:
        await session.close()


async def test_a_form_that_arrives_as_the_session_closes_is_cancelled_with_omp():
    session, fake, recorder, _ = await _session()
    session._forms.shutdown()
    try:
        await _push(fake, FormUiRequest("f1"))
        await asyncio.sleep(0.05)
        assert fake.cancellations == ["f1"]
        assert _forms(recorder) == []
    finally:
        await session.close()


async def test_closing_the_session_resolves_the_open_form_without_writing_to_omp():
    session, fake, recorder, _ = await _session()
    await _push(fake, FormUiRequest("f1"))
    await session.close()
    assert _forms(recorder)[-1].outcome == "shutdown"
    assert fake.data_sent == [] and fake.cancellations == []


async def test_an_open_form_keeps_the_session_busy():
    session, fake, recorder, _ = await _session()
    try:
        assert not session.idle_busy
        await _push(fake, FormUiRequest("f1"))
        assert session.idle_busy
        await session.answer_form("f1", {"a": "b"})
        assert not session.idle_busy
    finally:
        await session.close()


async def test_a_session_that_asks_no_forms_cancels_a_form_request():
    session, fake, recorder, _ = await _started_session(client_class=FormFake)
    try:
        await _push(fake, FormUiRequest("f1"))
        assert fake.cancellations == ["f1"]
        assert _forms(recorder) == []
        with pytest.raises(UnknownRequest):
            await session.answer_form("f1", {"a": "b"})
    finally:
        await session.close()


async def test_a_form_without_html_is_cancelled():
    session, fake, recorder, _ = await _session()
    try:
        await _push(fake, FormUiRequest("f1", html=None))
        assert fake.cancellations == ["f1"]
        assert _forms(recorder) == []
    finally:
        await session.close()


# -- launch ---------------------------------------------------------------------


async def test_ask_forms_launches_omp_in_rpc_ui_mode_with_the_ask_tool():
    session, fake, _, _ = await _session()
    try:
        assert fake.kwargs["tools"] == ("ask",)
        extra = list(fake.kwargs["extra_args"])
        assert extra[extra.index("--mode") : extra.index("--mode") + 2] == ["--mode", "rpc-ui"]
        # After the client's own `--mode rpc`, so the later flag is the one omp reads.
        assert "--auto-approve" in extra and "--no-extensions" in extra
    finally:
        await session.close()


async def test_ask_joins_the_built_in_tools_already_enabled():
    session, fake, _, _ = await _session(builtin_tools=("web_search",))
    try:
        assert fake.kwargs["tools"] == ("web_search", "ask")
    finally:
        await session.close()


async def test_without_ask_forms_omp_stays_in_plain_rpc_mode_with_no_tools():
    session, fake, _, _ = await _started_session(client_class=FormFake)
    try:
        assert fake.kwargs["tools"] == ()
        assert "--mode" not in fake.kwargs["extra_args"]
    finally:
        await session.close()


async def test_ask_forms_with_deferred_tools_is_refused_at_start():
    recorder_events = []
    session = OmpSession(
        recorder_events.append,
        cwd="/proj",
        session_id="s",
        broker=None,
        base_url="http://127.0.0.1:11434/v1",
        client_factory=FormFake,
        ask_forms=True,
        deferred_tools=True,
    )
    await session.start()
    assert session.agent_status() == AGENT_UNAVAILABLE
    assert any(
        "ask_forms cannot be combined with deferred_tools" in str(e) for e in recorder_events
    )
    await session.close()


async def test_a_host_tool_named_ask_is_registered_under_the_servers_name_beside_omps_ask():
    from test_omp_session import ToolSpec

    async def handler(args):
        return {"content": []}

    table = {
        "ask": ToolSpec(
            schema={"type": "object", "properties": {}},
            description="x",
            handler=handler,
            write=False,
        )
    }
    session, fake, _, _ = await _session(tool_table=table)
    try:
        assert [t.name for t in fake.custom_tools] == ["toy__ask"]
        assert fake.kwargs["tools"] == ("ask",)
    finally:
        await session.close()


async def test_an_omp_whose_ask_takes_no_forms_fails_the_start():
    # The helper asserts the session is ready; a failed start leaves it unavailable.
    with pytest.raises(AssertionError, match="unavailable"):
        await _session(client_class=OldAskFake)


async def test_an_omp_whose_ask_takes_forms_keeps_them(capsys):
    session, fake, _, _ = await _session()
    try:
        assert "does not take forms" not in capsys.readouterr().err
        assert session._forms is not None
    finally:
        await session.close()


async def test_a_state_that_lists_no_tools_leaves_forms_on():
    class NoDump(FormFake):
        def request_raw(self, command_type, **payload):
            return SimpleNamespace()

    session, _, _, _ = await _session(client_class=NoDump)
    try:
        assert session._forms is not None
    finally:
        await session.close()


# -- launch.build_session ---------------------------------------------------------


def _launched(tmp_path, monkeypatch, **bus_fields):
    from test_omp_session import EventRecorder, _tool_table

    from annealage_ember import launch, sessions
    from annealage_ember.session import omp as omp_module

    clients = []

    def factory(**kwargs):
        clients.append(FormFake(**kwargs))
        return clients[-1]

    monkeypatch.setattr(omp_module, "RpcClient", factory)
    sid = sessions.create_session(tmp_path)
    sessions.record_last_session(tmp_path, sid)
    tools = SimpleNamespace(
        host_tool_table=lambda only=None: _tool_table(),
        never_remembered=(),
        remote_instructions=None,
    )
    session = launch.build_session(
        "omp",
        EventRecorder(),
        bus=SimpleNamespace(tools=tools, broker=None, url="http://127.0.0.1:8765/", **bus_fields),
        serve_dir=tmp_path,
        session_id=sid,
        resumed=False,
        settings={
            "model": None,
            "effort": None,
            "omp_base_url": "http://127.0.0.1:11434/v1",
            "omp_api_key": None,
            "omp_compaction_threshold_tokens": 0,
            "omp_compaction_summary_model": None,
            "omp_compaction_cold_minutes": 15,
            "approval_timeout": 300,
        },
        mcp_host="127.0.0.1",
        mcp_port=8765,
        agent_token="agent-token",
    )
    return session, clients


async def test_a_resident_omp_session_gets_the_ask_tool(tmp_path, monkeypatch):
    session, clients = _launched(tmp_path, monkeypatch, runtime="resident")
    try:
        await session.start()
        assert clients[0].kwargs["tools"] == ("ask",)
        assert ("--mode", "rpc-ui") == tuple(clients[0].kwargs["extra_args"][1:3])
    finally:
        await session.close()


async def test_a_job_omp_session_has_no_page_to_ask_on_and_gets_no_ask_tool(tmp_path, monkeypatch):
    session, clients = _launched(tmp_path, monkeypatch, runtime="job")
    try:
        await session.start()
        assert clients[0].kwargs["tools"] == ()
        assert "--mode" not in clients[0].kwargs["extra_args"]
    finally:
        await session.close()
