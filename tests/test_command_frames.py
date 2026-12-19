"""How ``http/ws.py`` handles an inbound ``command`` frame (``/compact``, ``/clear``).

A command is not a turn: it reaches the session's own command methods and
nothing else, so no backend sees it as model input, no turn number is taken, no
``user_turn`` is logged and the durable input log is never touched. The only
reply the server makes is a ``refused`` frame naming the command. Same direct
``_dispatch`` approach as ``test_set_model_frames.py``.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from annealage_ember import protocol
from annealage_ember.http import ws as ws_module
from annealage_ember.session.fake import FakeSession

pytestmark = pytest.mark.asyncio


class RecordingSocket:
    def __init__(self):
        self.sent = []

    async def send(self, payload):
        self.sent.append(json.loads(payload))


class StubRegistry:
    def __init__(self):
        self.touched = 0

    async def touch(self, conn):
        self.touched += 1


class _Conn:
    tab_id = "tab-1"


def _frame(name, **extra):
    return {"v": protocol.PROTOCOL_VERSION, "type": "command", "name": name, **extra}


def _bus(**attrs):
    values = {"runtime": "resident", "turn_submission_lock": asyncio.Lock()}
    values.update(attrs)
    return SimpleNamespace(**values)


async def _dispatch(session, frame, bus=None):
    sock = RecordingSocket()
    registry = StubRegistry()
    await ws_module._dispatch(sock, _Conn(), registry, None, "tok", frame, session, bus)
    return sock.sent, registry


async def test_compact_reaches_the_session_with_its_instructions_and_is_not_a_turn():
    session = FakeSession(lambda event: None)
    sent, registry = await _dispatch(session, _frame("compact", args="keep the pinout"))
    assert sent == []
    assert session.compact_calls == ["keep the pinout"]
    assert session.submitted_turns == [] and session.clear_calls == 0
    assert registry.touched == 1


async def test_compact_without_instructions_passes_an_empty_string():
    session = FakeSession(lambda event: None)
    await _dispatch(session, _frame("compact"))
    assert session.compact_calls == [""]


async def test_clear_reaches_the_session_and_is_not_a_turn():
    session = FakeSession(lambda event: None)
    sent, _ = await _dispatch(session, _frame("clear"))
    assert sent == []
    assert session.clear_calls == 1
    assert session.submitted_turns == [] and session.compact_calls == []


async def test_a_command_the_session_cannot_run_now_is_refused_with_its_sentence_and_name():
    session = FakeSession(lambda event: None)
    session.command_refusal = (
        "A turn is running. Wait for it to finish, or stop it, then try again."
    )
    for name in ("compact", "clear"):
        sent, _ = await _dispatch(session, _frame(name))
        assert sent == [
            {
                "v": protocol.PROTOCOL_VERSION,
                "type": "refused",
                "reason": session.command_refusal,
                "command": name,
            }
        ]
    assert session.compact_calls == [] and session.clear_calls == 0


async def test_a_backend_without_the_command_says_so_and_never_no_ops():
    class NoCommands:
        agent_status = FakeSession.agent_status

        def __init__(self):
            self.submitted = []

        async def submit_turn(self, blocks, viewer=None):
            self.submitted.append(blocks)

    session = NoCommands()
    session._status = "ready"
    for name in ("compact", "clear"):
        sent, _ = await _dispatch(session, _frame(name))
        assert sent[0]["type"] == "refused"
        assert sent[0]["reason"] == "/%s is not supported by this backend" % name
        assert sent[0]["command"] == name
    assert session.submitted == []


async def test_viewer_only_mode_answers_a_command_rather_than_dropping_it():
    sent, _ = await _dispatch(None, _frame("clear"))
    assert sent[0]["type"] == "refused"
    assert "viewer-only" in sent[0]["reason"]


async def test_a_hosted_job_conversation_is_not_changed_from_the_page():
    session = FakeSession(lambda event: None)
    for name in ("compact", "clear"):
        sent, _ = await _dispatch(session, _frame(name), bus=_bus(runtime="job"))
        assert sent[0]["reason"] == "/%s is not available in a hosted conversation" % name
        assert sent[0]["command"] == name
    assert session.compact_calls == [] and session.clear_calls == 0


async def test_a_command_never_touches_the_durable_input_log():
    class Untouchable:
        def __getattr__(self, name):
            raise AssertionError("the durable inbox was used: %s" % name)

    session = FakeSession(lambda event: None)
    bus = _bus(durable_enabled=True, durable_inbox=Untouchable())
    sent, _ = await _dispatch(session, _frame("compact", args="x"), bus=bus)
    assert sent == []
    assert session.compact_calls == ["x"]
    assert session.submitted_turns == []


async def test_a_command_waits_for_a_turn_being_admitted():
    session = FakeSession(lambda event: None)
    bus = _bus()
    async with bus.turn_submission_lock:
        task = asyncio.ensure_future(_dispatch(session, _frame("clear"), bus=bus))
        await asyncio.sleep(0.01)
        assert session.clear_calls == 0
    await task
    assert session.clear_calls == 1


async def test_a_session_that_breaks_on_a_command_gets_the_generic_answer(capsys):
    class Broken(FakeSession):
        async def clear_conversation(self):
            raise RuntimeError("exploded")

    sent, _ = await _dispatch(Broken(lambda event: None), _frame("clear"))
    assert sent[0]["type"] == "refused"
    assert "could not handle that command frame" in sent[0]["reason"]
    assert "exploded" in capsys.readouterr().err


async def test_a_command_is_an_agent_frame_granted_like_a_turn():
    assert "command" in ws_module._AGENT_FRAMES
    assert ws_module._HOSTED_FRAME_OPS["command"] == ws_module._HOSTED_FRAME_OPS["turn"]


async def test_a_command_reaching_an_idle_closed_app_resumes_the_agent_first():
    class Holder:
        bus = None

        def __init__(self):
            self.session = None
            self.ensure_calls = 0
            self.activity = 0

        async def ensure(self, retry=False):
            self.ensure_calls += 1
            self.session = FakeSession(lambda event: None)

        def enter_activity_frame(self):
            self.activity += 1

        def leave_activity_frame(self):
            self.activity -= 1

    class Incoming(RecordingSocket):
        def __init__(self, frame):
            super().__init__()
            self.frames = [json.dumps(frame)]

        async def receive(self):
            if self.frames:
                return self.frames.pop()
            raise ConnectionError("end test connection")

    holder = Holder()
    with pytest.raises(ConnectionError, match="end test connection"):
        await ws_module._serve_connection(
            Incoming(_frame("compact", args="y")), _Conn(), StubRegistry(), None, "tok", holder
        )
    assert holder.ensure_calls == 1
    assert holder.session.compact_calls == ["y"]
