"""The forms an agent's ``ask`` tool puts to the human: the broker that holds
them (``session/forms.py``), what replay does with them, the ``form_answer``
frame, and the dispatch of it in ``http/ws.py``.

What these pin is the lifecycle a card in the page depends on: every
``FormRequest`` is followed by exactly one ``FormResolved``, an answer to a form
that is already closed is refused and sends nothing to omp, and an answered form
does not come back as a live one when the history is replayed.
"""

import asyncio
import json

import pytest
from conftest import create_toy_app

from annealage_ember import protocol, sessions
from annealage_ember.http import ws as ws_module
from annealage_ember.session.base import (
    FormRequest,
    FormResolved,
    UnknownRequest,
    check_form_data,
)
from annealage_ember.session.events import EventLog, read_records, render_transcript
from annealage_ember.session.fake import FakeSession
from annealage_ember.session.forms import FormBroker

pytestmark = pytest.mark.asyncio

HTML = '<form><input type="radio" name="db" value="pg" checked></form>'


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


class Rig:
    """A broker whose writes to omp are recorded instead of sent."""

    def __init__(self):
        self.events = []
        self.answers = []
        self.cancels = []
        self.fail_with = None
        self.clock = Clock()
        self.broker = FormBroker(
            self.events.append,
            send_answer=self._answer,
            send_cancel=self._cancel,
            clock=self.clock,
        )

    async def _answer(self, request_id, data):
        if self.fail_with is not None:
            raise self.fail_with
        self.answers.append((request_id, data))

    async def _cancel(self, request_id):
        if self.fail_with is not None:
            raise self.fail_with
        self.cancels.append(request_id)

    def kinds(self):
        return [(type(e).__name__, e.request_id, getattr(e, "outcome", None)) for e in self.events]


# -- check_form_data -----------------------------------------------------------


@pytest.mark.parametrize(
    "data",
    [
        {"a": "x", "b": True, "c": 3, "d": 2.5, "e": ["p", "q"], "f": []},
        {},
    ],
)
async def test_form_data_of_every_shape_omp_reads_is_accepted(data):
    assert check_form_data(data) == data


@pytest.mark.parametrize(
    "data",
    [
        [("a", "x")],
        {"": "x"},
        {"a": None},
        {"a": {"nested": 1}},
        {"a": [1, 2]},
        {"a": float("nan")},
        {"a": float("inf")},
        {1: "x"},
    ],
)
async def test_form_data_omp_cannot_take_is_refused(data):
    with pytest.raises(ValueError):
        check_form_data(data)


async def test_a_bool_is_a_bool_and_not_a_number():
    assert check_form_data({"a": True})["a"] is True


# -- the broker ----------------------------------------------------------------


async def test_an_answered_form_is_announced_and_resolved_once():
    rig = Rig()
    rig.broker.open("f1", HTML, 30000)
    assert isinstance(rig.events[0], FormRequest)
    assert (rig.events[0].html, rig.events[0].timeout_ms) == (HTML, 30000)

    await rig.broker.answer("f1", {"db": "pg"}, by="ann")

    assert rig.answers == [("f1", {"db": "pg"})]
    assert rig.kinds() == [("FormRequest", "f1", None), ("FormResolved", "f1", "submitted")]
    assert rig.events[1].by == "ann"
    assert not rig.broker


async def test_a_second_answer_for_one_form_is_refused_and_sends_nothing():
    rig = Rig()
    rig.broker.open("f1", HTML, None)
    await rig.broker.answer("f1", {"db": "pg"})

    with pytest.raises(UnknownRequest):
        await rig.broker.answer("f1", {"db": "my"})
    with pytest.raises(UnknownRequest):
        await rig.broker.cancel("f1")

    assert rig.answers == [("f1", {"db": "pg"})]
    assert rig.cancels == []
    assert len([e for e in rig.events if isinstance(e, FormResolved)]) == 1


async def test_an_answer_for_a_form_never_asked_is_refused():
    rig = Rig()
    with pytest.raises(UnknownRequest):
        await rig.broker.answer("nope", {"a": "b"})
    assert rig.answers == []


async def test_data_omp_cannot_take_is_refused_and_the_form_stays_open():
    rig = Rig()
    rig.broker.open("f1", HTML, None)
    with pytest.raises(ValueError):
        await rig.broker.answer("f1", {"n": float("nan")})
    assert rig.answers == []
    assert [type(e) for e in rig.events] == [FormRequest]

    await rig.broker.answer("f1", {"n": 1})
    assert rig.answers == [("f1", {"n": 1})]


async def test_cancelling_a_form_tells_omp_and_resolves_it():
    rig = Rig()
    rig.broker.open("f1", HTML, None)
    await rig.broker.cancel("f1", by="ann")
    assert rig.cancels == ["f1"]
    assert rig.kinds()[-1] == ("FormResolved", "f1", "cancelled")


async def test_a_write_that_fails_still_closes_the_form_once_and_says_it_failed():
    rig = Rig()
    rig.broker.open("f1", HTML, None)
    rig.fail_with = RuntimeError("omp is gone")
    with pytest.raises(RuntimeError):
        await rig.broker.answer("f1", {"db": "pg"})
    assert rig.kinds()[-1] == ("FormResolved", "f1", "failed")
    assert rig.events[-1].by is None
    assert not rig.broker
    with pytest.raises(UnknownRequest):
        await rig.broker.answer("f1", {"db": "pg"})


async def test_an_omp_cancel_before_the_timeout_is_an_omp_cancel():
    rig = Rig()
    rig.broker.open("f1", HTML, 60000)
    rig.clock.now += 5
    rig.broker.omp_cancelled("f1")
    assert rig.kinds()[-1] == ("FormResolved", "f1", "omp_cancelled")


async def test_an_omp_cancel_at_the_timeout_is_a_timeout():
    rig = Rig()
    rig.broker.open("f1", HTML, 60000)
    rig.clock.now += 60.0
    rig.broker.omp_cancelled("f1")
    assert rig.kinds()[-1] == ("FormResolved", "f1", "timeout")


async def test_an_omp_cancel_of_a_form_with_no_timeout_is_never_a_timeout():
    rig = Rig()
    rig.broker.open("f1", HTML, None)
    rig.clock.now += 100000
    rig.broker.omp_cancelled("f1")
    assert rig.kinds()[-1] == ("FormResolved", "f1", "omp_cancelled")


async def test_a_late_answer_after_omp_cancelled_the_form_is_refused_and_not_sent():
    rig = Rig()
    rig.broker.open("f1", HTML, None)
    rig.broker.omp_cancelled("f1")
    with pytest.raises(UnknownRequest):
        await rig.broker.answer("f1", {"db": "pg"})
    assert rig.answers == []
    assert rig.cancels == []


async def test_an_omp_cancel_after_the_answer_is_ignored():
    rig = Rig()
    rig.broker.open("f1", HTML, None)
    await rig.broker.answer("f1", {"db": "pg"})
    rig.broker.omp_cancelled("f1")
    rig.broker.omp_cancelled("never-seen")
    assert len([e for e in rig.events if isinstance(e, FormResolved)]) == 1


async def test_a_form_asked_again_under_the_same_id_is_announced_once():
    rig = Rig()
    rig.broker.open("f1", HTML, None)
    rig.broker.open("f1", HTML, None)
    assert [type(e) for e in rig.events] == [FormRequest]


async def test_a_form_waits_with_no_viewer_connected_and_a_cancel_is_never_sent_for_it():
    """A cancelled ask aborts omp's turn, so a form nobody is looking at stays open
    for the human to come back to."""
    rig = Rig()
    rig.broker.open("f1", HTML, None)
    await asyncio.sleep(0.05)
    assert rig.cancels == []
    assert len(rig.broker.pending()) == 1


async def test_open_says_whether_the_form_was_taken():
    rig = Rig()
    assert rig.broker.open("f1", HTML, None) is True
    assert rig.broker.open("f1", HTML, None) is True
    rig.broker.shutdown()
    assert rig.broker.open("f2", HTML, None) is False


async def test_a_form_whose_announcement_fails_is_not_held(capsys):
    def refuse(event):
        raise RuntimeError("no socket")

    broker = FormBroker(refuse, send_answer=lambda *a: None, send_cancel=lambda *a: None)
    assert broker.open("f1", HTML, None) is False
    assert not broker
    assert "failed to emit form_request" in capsys.readouterr().err


async def test_shutdown_resolves_every_open_form_without_writing_to_omp():
    rig = Rig()
    rig.broker.open("f1", HTML, None)
    rig.broker.open("f2", HTML, None)
    rig.broker.shutdown()
    assert [k for k in rig.kinds() if k[0] == "FormResolved"] == [
        ("FormResolved", "f1", "shutdown"),
        ("FormResolved", "f2", "shutdown"),
    ]
    assert rig.answers == [] and rig.cancels == []
    rig.broker.shutdown()
    assert len(rig.events) == 4
    rig.broker.open("f3", HTML, None)
    assert len(rig.events) == 4


# -- replay ----------------------------------------------------------------------


def _log(tmp_path, events):
    log = EventLog(str(tmp_path / "events.jsonl"))
    for event in events:
        log.append(event)
    log.close()
    return EventLog(str(tmp_path / "events.jsonl"))


async def test_a_form_nobody_answered_is_the_only_one_reported_unresolved(tmp_path):
    from annealage_ember.session.base import PermissionRequest

    log = _log(
        tmp_path,
        [
            FormRequest(request_id="f1", html=HTML),
            FormResolved(request_id="f1", outcome="submitted"),
            FormRequest(request_id="f2", html=HTML),
            PermissionRequest(request_id="pr_1", tool="t", input={}),
        ],
    )
    try:
        assert log.unresolved_forms == ("f2",)
        assert log.unresolved_requests == ("pr_1",)
    finally:
        log.close()


async def test_the_history_lists_an_open_form_as_pending_and_not_an_answered_one(tmp_path):
    log = _log(
        tmp_path,
        [
            FormRequest(request_id="f1", html=HTML),
            FormResolved(request_id="f1", outcome="submitted"),
            FormRequest(request_id="f2", html=HTML),
        ],
    )
    try:
        page = log.history_pending()
        assert page.pending_request_ids == ("f2",)
        assert [event["kind"] for _seq, event in page.events] == ["form_request"]
    finally:
        log.close()


async def test_a_session_reset_forgets_the_forms_before_it(tmp_path):
    from annealage_ember.session.base import SessionReset

    log = _log(
        tmp_path,
        [FormRequest(request_id="f1", html=HTML), SessionReset(reason="new")],
    )
    try:
        assert log.unresolved_forms == ()
    finally:
        log.close()


async def test_the_transcript_names_a_form_and_how_it_ended(tmp_path):
    log = _log(
        tmp_path,
        [
            FormRequest(request_id="f1", html=HTML),
            FormResolved(request_id="f1", outcome="submitted"),
        ],
    )
    log.close()
    text = render_transcript(read_records(str(tmp_path / "events.jsonl")), include="full")
    assert "Form requested" in text
    assert "Form resolved: submitted" in text


async def test_a_form_the_last_process_never_resolved_is_closed_on_resume(served_dir):
    sid = sessions.create_session(served_dir)
    log = EventLog(str(sessions.events_path(served_dir, sid)))
    log.append(FormRequest(request_id="f1", html=HTML))
    log.append(FormResolved(request_id="f1", outcome="submitted"))
    log.append(FormRequest(request_id="f2", html=HTML))
    log.close()

    app = create_toy_app(
        served_dir,
        token="tok",
        session_id=sid,
        build_session=lambda on_event, *, bus: FakeSession(on_event, session_id=sid),
    )
    try:
        resolved = [
            (w["request_id"], w["outcome"])
            for _s, w in app.agent_event_log.replay(0).events
            if w["kind"] == "form_resolved"
        ]
        assert resolved == [("f1", "submitted"), ("f2", "shutdown")]
    finally:
        app.agent_event_log.close()


# -- the frame -------------------------------------------------------------------


def _frame(**fields):
    return dict(
        {"v": protocol.PROTOCOL_VERSION, "type": "form_answer", "request_id": "f1"}, **fields
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"data": {"a": "x", "b": ["p"], "c": 2, "d": True}},
        {"data": {}},
        {"cancelled": True},
    ],
)
async def test_a_well_formed_form_answer_frame_is_accepted(fields):
    assert protocol.validate_inbound(_frame(**fields)) == (True, _frame(**fields))


@pytest.mark.parametrize(
    "fields, reason",
    [
        ({}, "exactly one"),
        ({"data": {}, "cancelled": True}, "exactly one"),
        ({"cancelled": False}, "cancelled must be true"),
        ({"cancelled": 1}, "cancelled must be true"),
        ({"data": ["a"]}, "data"),
        ({"data": {"a": None}}, "data"),
        ({"data": {"a": {"b": 1}}}, "data"),
        ({"data": {"a": [1]}}, "data"),
        ({"data": {}, "extra": 1}, "extra"),
    ],
)
async def test_a_malformed_form_answer_frame_is_refused_with_a_reason(fields, reason):
    ok, why = protocol.validate_inbound(_frame(**fields))
    assert not ok
    assert reason in why


async def test_a_form_answer_frame_without_a_request_id_is_refused():
    frame = _frame(cancelled=True)
    del frame["request_id"]
    ok, _ = protocol.validate_inbound(frame)
    assert not ok
    ok, _ = protocol.validate_inbound(_frame(cancelled=True, request_id=""))
    assert not ok


# -- ws dispatch -------------------------------------------------------------------


class RecordingSocket:
    def __init__(self):
        self.sent = []

    async def send(self, payload):
        self.sent.append(json.loads(payload))


class StubRegistry:
    async def touch(self, conn):
        pass


class _Conn:
    tab_id = "tab-1"
    human = None


async def _dispatch(session, frame):
    sock = RecordingSocket()
    await ws_module._dispatch(sock, _Conn(), StubRegistry(), None, "tok", frame, session)
    return sock.sent


async def test_a_form_answer_frame_reaches_the_session_and_closes_the_form():
    events = []
    session = FakeSession(events.append)
    session.open_form("f1", HTML)

    sent = await _dispatch(session, _frame(data={"db": "pg", "n": 3}))

    assert sent == []
    assert session.form_answers == [("f1", {"db": "pg", "n": 3}, None)]
    assert [(type(e).__name__, getattr(e, "outcome", None)) for e in events] == [
        ("FormRequest", None),
        ("FormResolved", "submitted"),
    ]


async def test_a_cancelled_form_answer_frame_cancels_the_form():
    session = FakeSession(lambda event: None)
    session.open_form("f1", HTML)
    sent = await _dispatch(session, _frame(cancelled=True))
    assert sent == []
    assert session.form_answers == [("f1", None, None)]


async def test_a_second_answer_is_told_the_form_was_already_answered():
    session = FakeSession(lambda event: None)
    session.open_form("f1", HTML)
    await _dispatch(session, _frame(data={"db": "pg"}))
    sent = await _dispatch(session, _frame(data={"db": "my"}))

    assert sent[0]["type"] == "refused"
    assert "form was already answered" in sent[0]["reason"]
    assert "not applied" in sent[0]["reason"]
    assert session.form_answers == [("f1", {"db": "pg"}, None)]


async def test_an_answer_after_omp_cancelled_the_form_is_refused():
    session = FakeSession(lambda event: None)
    session.open_form("f1", HTML)
    session.omp_cancel_form("f1")
    sent = await _dispatch(session, _frame(data={"db": "pg"}))
    assert "already answered" in sent[0]["reason"]
    assert session.form_answers == []


async def test_a_session_that_asks_no_forms_refuses_the_frame_and_stays_up():
    class _NoForms:
        pass

    sent = await _dispatch(_NoForms(), _frame(cancelled=True))
    assert sent[0]["type"] == "refused"
    assert "does not ask forms" in sent[0]["reason"]


async def test_data_the_session_refuses_is_a_refusal_and_not_a_server_fault():
    class _Picky(FakeSession):
        async def answer_form(self, request_id, data, by=None):
            raise ValueError("form field 'x' is wrong")

    sent = await _dispatch(_Picky(lambda event: None), _frame(data={"x": "1"}))
    assert sent[0]["type"] == "refused"
    assert "the form answer was refused" in sent[0]["reason"]
    assert "could not handle" not in sent[0]["reason"]


async def test_viewer_only_mode_answers_a_form_frame():
    sent = await _dispatch(None, _frame(cancelled=True))
    assert "viewer-only" in sent[0]["reason"]


async def test_a_form_answer_is_a_hosted_exec_operation():
    assert ws_module._HOSTED_FRAME_OPS["form_answer"] == "project.exec"
    assert "form_answer" in ws_module._AGENT_FRAMES
