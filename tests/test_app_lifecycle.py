"""One app's own lifecycle (``app.AgentHolder``), which a front door serving
many apps relies on each app to run by itself.

An app idle past its timeout, with no page open, no turn running and nothing
waiting on the human, closes its session and that session's broker; a page
connecting starts a new session from ``resume_session`` and everything that
needs one (``/mcp`` among them) follows it, since a closed broker denies for
good. ``app.agent_status()`` is what a front door's list shows, and moves as
the conversation does. ``serve`` drives an app through ``agent_start`` and
``agent_stop``, whose ``agent_on_stop`` is the product's own teardown.
"""

import asyncio
import contextlib
import json
import socket
import time
import weakref

import pytest
from conftest import TEST_HOST, create_toy_app, make_test_client
from toy_product import NOTES_FILE

from annealage_ember import app as agent_app
from annealage_ember import sessions
from annealage_ember.session.base import (
    AGENT_READY,
    AGENT_UNAVAILABLE,
    AgentModelChanged,
    AgentStatus,
    TurnEnd,
    UserTurn,
)
from annealage_ember.session.external import ExternalAgentSession
from annealage_ember.session.permissions import PermissionBroker

pytestmark = pytest.mark.asyncio

BROWSER_TOKEN = "lifecycle-browser-token"
AGENT_TOKEN = "lifecycle-agent-token"
IDLE = 0.2


class _Session(ExternalAgentSession):
    """A ready session whose approvals go through a real broker, which its
    ``close`` shuts down for good as every backend's does."""

    def __init__(self, on_event, broker, resumed):
        super().__init__(on_event, broker)
        self.broker = broker
        self.resumed = resumed
        self.emit = on_event
        self.started = 0
        self.closed = 0
        self.models = []

    def agent_status(self):
        return AGENT_READY

    async def set_model(self, model):
        self.models.append(model)
        self.emit(AgentModelChanged(model=model))

    async def start(self):
        self.started += 1

    async def close(self):
        self.closed += 1
        await super().close()


class _SlowClose(_Session):
    """Its close waits for ``gate``, as a backend's does for its child."""

    gate = None

    async def close(self):
        await self.gate.wait()
        await super().close()


class _FailsToStart(_Session):
    """Its start fails while ``failing`` holds, as a backend's does when its
    profile has no model login: unavailable, and announcing it."""

    failing = False

    def __init__(self, on_event, broker, resumed):
        super().__init__(on_event, broker, resumed)
        self.status = AGENT_READY

    def agent_status(self):
        return self.status

    async def start(self):
        await super().start()
        if self.failing:
            self.status = AGENT_UNAVAILABLE
            self.emit(AgentStatus(status=AGENT_UNAVAILABLE))


def _factory(built, *, resumed, cls=_Session):
    def build(on_event, *, bus):
        broker = PermissionBroker(on_event, viewer_url=bus.url, timeout=30)
        bus.broker = broker
        built.append(cls(on_event, broker, resumed))
        return built[-1]

    return build


def _app(served_dir, built, cls=_Session, **kwargs):
    kwargs.setdefault("resume_session", _factory(built, resumed=True, cls=cls))
    kwargs.setdefault("idle_timeout", IDLE)
    return create_toy_app(
        served_dir,
        token=BROWSER_TOKEN,
        agent_token=AGENT_TOKEN,
        session_id=sessions.create_session(served_dir),
        build_session=_factory(built, resumed=False, cls=cls),
        **kwargs,
    )


async def _until(predicate, timeout=5.0):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        assert loop.time() < deadline, "timed out waiting"
        await asyncio.sleep(0.01)


def _logged(app, kind):
    return [wire for _seq, wire in app.agent_event_log.replay(0).events if wire["kind"] == kind]


class _Socket:
    """What the registry writes a connected page's frames to."""

    closed = False

    async def send(self, data, opcode=None):
        pass


def _ws_headers():
    return {
        "Upgrade": "websocket",
        "Connection": "Upgrade",
        "Sec-WebSocket-Version": "13",
        "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",
    }


async def _mcp_call(client, name, arguments):
    res = await client.post(
        "/mcp?t=%s" % AGENT_TOKEN,
        headers={"Content-Type": "application/json"},
        body=json.dumps({"method": "tools/call", "params": {"name": name, "arguments": arguments}}),
    )
    return json.loads(res.body.decode("utf-8"))["result"]


async def test_an_idle_app_closes_and_an_interaction_resumes_a_new_session(served_dir):
    built = []
    app = _app(served_dir, built)
    await app.agent_start()
    try:
        # A connected page keeps nothing open: the agent is the project's, so
        # it closes for being idle with the page still there, and the page
        # connecting again does not bring it back.
        conn = await app.agent_registry.add(_Socket())
        await _until(lambda: app.agent_status()["agent"] == agent_app.AGENT_CLOSED)
        first = built[0]
        await _until(lambda: first.closed == 1)
        assert app.agent_session is None
        assert [e["reason"] for e in _logged(app, "agent_closed")] == ["idle"]
        denied = await first.broker.ask("mcp__toy__add_note", {"text": "late"}, None)
        assert not denied.allow and "shutting down" in denied.message

        client = make_test_client(app)
        await client.get("/ws?t=%s" % BROWSER_TOKEN, headers=_ws_headers())
        assert len(built) == 1 and app.agent_session is None

        # An interaction starts the next session, resumed; the page stays, so
        # the broker has someone to ask.
        await app.agent_holder.ensure(retry=True)
        second = app.agent_session
        assert [session.resumed for session in built] == [False, True]
        assert second is built[1] and app.agent_bus.broker is second.broker
        await _until(lambda: second.started == 1)

        # A write through /mcp now asks through the new session's broker, and
        # the new session's answer decides it.
        call = asyncio.ensure_future(_mcp_call(client, "add_note", {"text": "after"}))
        await _until(lambda: _logged(app, "permission_request"))
        request_id = _logged(app, "permission_request")[-1]["request_id"]
        assert app.agent_status()["waiting"] is True
        await second.decide_permission(request_id, "allow")
        assert not (await asyncio.wait_for(call, 5)).get("isError")
        notes = json.loads((served_dir / NOTES_FILE).read_text(encoding="utf-8"))
        assert notes == ["first", "after"]
        await app.agent_registry.remove(conn)
    finally:
        await app.agent_stop()


def _sample(name, **labels):
    from annealage_ember import observability

    return observability.registry().get_sample_value(name, labels) or 0


async def test_the_lifecycle_metrics_follow_an_open_an_idle_close_a_resume_and_a_permission(
    served_dir,
    monkeypatch,
):
    """The same transitions as above, seen from /metrics' owners: opens and closes by
    reason, the apps' open/closed gauge, and the broker's own pending count."""

    # The process-wide gauge uses weak references. Unrelated apps from earlier
    # tests can be collected between scrapes, so give this test its own set.
    from annealage_ember import observability

    monkeypatch.setattr(observability, "_holders", weakref.WeakSet())

    def snapshot():
        return {
            "initial": _sample("annealage_agent_opens_total", reason="initial"),
            "resume": _sample("annealage_agent_opens_total", reason="resume"),
            "idle": _sample("annealage_agent_closes_total", reason="idle"),
            "open": _sample("annealage_agent_apps", state="open"),
            "closed": _sample("annealage_agent_apps", state="closed"),
            "allow": _sample("annealage_permission_decisions_total", outcome="allow"),
        }

    before = snapshot()
    built = []
    app = _app(served_dir, built)
    await app.agent_start()
    try:
        assert _sample("annealage_agent_opens_total", reason="initial") == before["initial"] + 1
        assert snapshot()["open"] == before["open"] + 1
        conn = await app.agent_registry.add(_Socket())
        await _until(lambda: app.agent_status()["agent"] == agent_app.AGENT_CLOSED)
        now = snapshot()
        assert now["idle"] == before["idle"] + 1
        assert (now["open"], now["closed"]) == (before["open"], before["closed"] + 1)

        await app.agent_holder.ensure(retry=True)
        now = snapshot()
        assert now["resume"] == before["resume"] + 1
        assert (now["open"], now["closed"]) == (before["open"] + 1, before["closed"])

        client = make_test_client(app)
        call = asyncio.ensure_future(_mcp_call(client, "add_note", {"text": "after"}))
        await _until(lambda: _logged(app, "permission_request"))
        broker = app.agent_session.broker
        assert broker.pending_count == 1
        request_id = _logged(app, "permission_request")[-1]["request_id"]
        await app.agent_session.decide_permission(request_id, "allow")
        await asyncio.wait_for(call, 5)
        assert broker.pending_count == 0
        assert snapshot()["allow"] == before["allow"] + 1
        await app.agent_registry.remove(conn)
    finally:
        await app.agent_stop()


async def test_lifecycle_gauge_uses_one_snapshot_when_a_holder_is_collected(monkeypatch):
    from annealage_ember import observability

    class Holder:
        session = object()
        closed = False

    held = [Holder()]
    holders = weakref.WeakSet(held)
    monkeypatch.setattr(observability, "_holders", holders)
    original_tracked = observability._tracked

    def tracked(group):
        snapshot = original_tracked(group)
        if group is holders:
            # Drop the last external reference as the first snapshot is taken.
            held.clear()
        return snapshot

    monkeypatch.setattr(observability, "_tracked", tracked)
    family = next(
        family
        for family in observability._LifecycleCollector().collect()
        if family.name == "annealage_agent_apps"
    )
    assert {sample.labels["state"]: sample.value for sample in family.samples} == {
        "open": 1,
        "closed": 0,
    }


async def test_activity_frame_fences_idle_close_and_starts_a_fresh_epoch(served_dir):
    built = []
    app = _app(served_dir, built, idle_timeout=900)
    holder = app.agent_holder
    try:
        holder._last_active = time.monotonic() - 901
        holder.enter_activity_frame()
        await holder._close_idle()
        assert not holder.closed
        holder.leave_activity_frame()
        assert 899 < holder._idle_remaining() <= 900
    finally:
        await app.agent_stop()


async def test_idle_deadline_and_compaction_hold_share_the_same_epoch(served_dir):
    built = []
    app = _app(served_dir, built, idle_timeout=900)
    holder = app.agent_holder
    session = built[0]
    epochs = []
    session.set_idle_since = epochs.append
    session.compacting = False
    try:
        holder._last_active = time.monotonic() - 899
        assert 0 < holder._idle_remaining() <= 1
        await holder._close_idle()
        assert not holder.closed
        holder._last_active = time.monotonic() - 901
        session.compacting = True
        assert holder._idle_remaining() is None
        epoch = holder._last_active
        await holder._close_idle()
        assert not holder.closed
        assert epochs[-1] == epoch
        session.compacting = False
        await holder._close_idle()
        assert holder.closed
    finally:
        await app.agent_stop()


async def test_an_app_with_nothing_to_resume_from_never_closes_for_idle(served_dir):
    built = []
    app = _app(served_dir, built, resume_session=None, idle_timeout=0.05)
    await app.agent_start()
    try:
        await asyncio.sleep(0.3)
        assert app.agent_status()["agent"] == AGENT_READY and built[0].closed == 0
    finally:
        await app.agent_stop()


async def test_a_resumed_session_comes_back_on_the_model_the_human_switched_to(served_dir):
    """Every factory builds from the run's settings, so the switch the human
    made before the app closed is made again on the resumed session, and the
    page is told so by the same event a switch from the page publishes."""
    built = []
    app = _app(served_dir, built)
    await app.agent_start()
    try:
        await built[0].set_model("claude-haiku-5")
        await _until(lambda: app.agent_status()["agent"] == agent_app.AGENT_CLOSED)
        before_resume = len(_logged(app, "agent_model_changed"))
        await app.agent_holder.ensure(retry=True)
        await _until(lambda: len(built) == 2 and built[1].models == ["claude-haiku-5"])
        published = _logged(app, "agent_model_changed")[before_resume:]
        assert [event["model"] for event in published] == ["claude-haiku-5"]
    finally:
        await app.agent_stop()


async def test_policy_managed_reopen_does_not_restore_old_browser_model(served_dir):
    built = []
    policy = {"model": "provider/A", "effort": "low"}

    def resume(on_event, *, bus):
        session = _factory(built, resumed=True)(on_event, bus=bus)
        session.policy = dict(policy)
        return session

    app = _app(
        served_dir,
        built,
        resume_session=resume,
        settings_model_controls={
            "groups": {},
            "agents": [],
            "restore_model_on_resume": False,
        },
    )
    await app.agent_start()
    try:
        await built[0].set_model("provider/B")
        await _until(lambda: app.agent_status()["agent"] == agent_app.AGENT_CLOSED)
        policy.update(model="provider/C", effort="high")
        await app.agent_holder.ensure(retry=True)
        await _until(lambda: len(built) == 2 and built[1].started == 1)
        assert built[1].policy == {"model": "provider/C", "effort": "high"}
        assert built[1].models == []
        assert app.agent_runtime_info["model"] is None
    finally:
        await app.agent_stop()


@pytest.mark.parametrize("resume", [True, False])
async def test_an_interaction_after_the_agent_went_down_starts_it_again(served_dir, resume):
    """A start that failed (a model login gone, say) is tried again by the
    next interaction, once what stopped it is fixed, rather than only by
    restarting the process: resumed where the app resumes, else built as a
    restart would build it. A page connecting, or a call through /mcp
    (``ensure`` without retry), leaves it down, and an interaction with a
    live agent keeps it."""
    built = []
    _FailsToStart.failing = True
    kwargs = {} if resume else {"resume_session": None}
    app = _app(served_dir, built, cls=_FailsToStart, idle_timeout=None, **kwargs)
    await app.agent_start()
    try:
        (first,) = built
        assert first.started == 1 and app.agent_status()["agent"] == AGENT_UNAVAILABLE
        assert await app.agent_holder.ensure() is first

        _FailsToStart.failing = False
        client = make_test_client(app)
        await client.get("/ws?t=%s" % BROWSER_TOKEN, headers=_ws_headers())
        assert len(built) == 1 and app.agent_session is first

        await app.agent_holder.ensure(retry=True)
        assert len(built) == 2 and first.closed == 1
        second = built[1]
        assert second.resumed is resume and app.agent_session is second
        await _until(lambda: second.started == 1)
        assert app.agent_status()["agent"] == AGENT_READY
        await app.agent_holder.ensure(retry=True)
        assert len(built) == 2 and app.agent_session is second
    finally:
        _FailsToStart.failing = False
        await app.agent_stop()


async def test_a_turn_the_agent_that_went_down_left_running_ends_when_it_is_replaced(
    served_dir,
):
    """A backend that dies mid-turn never ends that turn. Replaced by the next
    interaction, the turn is ended as interrupted (in the log, so the pages
    stop showing it running) and no longer counts: the replacement is not
    shown as running a turn, and left alone it closes for being idle."""
    built = []
    app = _app(served_dir, built, cls=_FailsToStart, idle_timeout=IDLE * 5)
    await app.agent_start()
    try:
        first = built[0]
        first.emit(UserTurn(turn=1, blocks=[{"type": "text", "text": "add a note"}]))
        assert app.agent_status()["turn_running"] is True
        first.status = AGENT_UNAVAILABLE
        first.emit(AgentStatus(status=AGENT_UNAVAILABLE))

        await app.agent_holder.ensure(retry=True)
        second = built[1]
        await _until(lambda: second.started == 1)
        status = app.agent_status()
        assert status["agent"] == AGENT_READY and status["turn_running"] is False
        ended = [(e["turn"], e["stop_reason"]) for e in _logged(app, "turn_end")]
        assert ended == [(1, "interrupted")]
        assert [e["reason"] for e in _logged(app, "agent_closed")][:1] == ["replaced"]
        await _until(lambda: app.agent_status()["agent"] == agent_app.AGENT_CLOSED)
        await _until(lambda: second.closed == 1)
    finally:
        await app.agent_stop()


async def test_shutdown_interrupts_and_records_an_unfinished_turn(served_dir):
    class ActiveSession(_Session):
        async def interrupt(self):
            self.interrupted = True

    built = []
    app = _app(served_dir, built, cls=ActiveSession, idle_timeout=None)
    await app.agent_start()
    session = built[0]
    session.emit(UserTurn(turn=1, blocks=[{"type": "text", "text": "work"}]))
    await app.agent_stop()

    assert session.interrupted and session.closed == 1
    assert [(e["turn"], e["stop_reason"]) for e in _logged(app, "turn_end")] == [(1, "interrupted")]
    from annealage_ember.session.events import read_records

    records = read_records(app.agent_event_log._path)
    assert [
        (r["event"]["turn"], r["event"]["stop_reason"])
        for r in records
        if r["event"]["kind"] == "turn_end"
    ] == [(1, "interrupted")]


async def test_shutdown_preserves_pending_durable_input(served_dir):
    from annealage_ember.session.inbox import Inbox

    built = []
    app = _app(served_dir, built, idle_timeout=None)
    store = Inbox(app.agent_event_log, served_dir / "pending", "session")
    app.agent_bus.durable_inbox = store
    await app.agent_start()
    blocks = [{"type": "text", "text": "work"}]
    await store.accept(UserTurn(turn=1, blocks=blocks, client_id="sent"))
    await store.sent("sent")
    await store.accept(UserTurn(turn=2, blocks=blocks, client_id="pending"))
    await app.agent_stop()

    events = _logged(app, "turn_end")
    assert [(e["turn"], e["stop_reason"]) for e in events] == [(1, "interrupted")]
    recovered = Inbox(app.agent_event_log, served_dir / "pending", "session")
    assert [wire["client_id"] for wire in await recovered.recover()] == ["pending"]
    assert (await recovered.lookup("sent"))[1] == "delivery_uncertain"
    await recovered.close()


@pytest.mark.parametrize("idle_timeout", [0, -1.0])
async def test_an_idle_timeout_that_is_not_positive_is_refused(served_dir, idle_timeout):
    with pytest.raises(ValueError, match="idle_timeout"):
        _app(served_dir, [], idle_timeout=idle_timeout)


async def test_a_stop_during_an_idle_close_finishes_that_close(served_dir):
    """The sweep closing the session is cancelled by the stop; the close it
    started (a backend's child going down) still completes, once."""
    built = []
    _SlowClose.gate = asyncio.Event()
    app = _app(served_dir, built, cls=_SlowClose)
    await app.agent_start()
    await _until(lambda: app.agent_status()["agent"] == agent_app.AGENT_CLOSED)
    stopping = asyncio.ensure_future(app.agent_stop())
    await asyncio.sleep(0.05)
    assert not stopping.done() and built[0].closed == 0
    _SlowClose.gate.set()
    await asyncio.wait_for(stopping, 5)
    assert built[0].closed == 1


async def test_a_cancelled_stop_still_closes_and_runs_the_teardown_hooks(served_dir):
    """A caller cancelled while the app stops (a front door interrupted
    twice) does not cut the teardown short: the session still closes, the
    product's hooks (its lock release) still run, and a second stop waits for
    that same teardown."""
    built, released = [], []
    _SlowClose.gate = asyncio.Event()
    app = _app(served_dir, built, cls=_SlowClose, idle_timeout=None)
    app.agent_on_stop.append(lambda: released.append(built[0].closed))
    await app.agent_start()
    stopping = asyncio.ensure_future(app.agent_stop())
    await asyncio.sleep(0.05)
    stopping.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await stopping
    assert released == []
    _SlowClose.gate.set()
    await asyncio.wait_for(app.agent_stop(), 5)
    assert built[0].closed == 1 and released == [1]


async def test_an_app_built_closed_starts_no_session_until_an_interaction_opens_it(served_dir):
    """A front door's many workspaces: nothing is built or started until
    someone interacts (a page merely connecting does not); then the session a
    start would have built (the run's own, not a resume), started once; after
    an idle close, a resumed one."""
    built = []
    app = _app(served_dir, built, start_closed=True)
    assert built == [] and app.agent_status()["agent"] == agent_app.AGENT_CLOSED
    await app.agent_start()
    try:
        await asyncio.sleep(IDLE * 2)
        assert built == [] and app.agent_session is None
        assert app.agent_status()["agent"] == agent_app.AGENT_CLOSED

        client = make_test_client(app)
        await client.get("/ws?t=%s" % BROWSER_TOKEN, headers=_ws_headers())
        assert built == [] and app.agent_session is None

        await app.agent_holder.ensure(retry=True)
        (first,) = built
        assert first.resumed is False and app.agent_session is first
        await _until(lambda: first.started == 1)
        assert app.agent_status()["agent"] == AGENT_READY

        await _until(lambda: app.agent_status()["agent"] == agent_app.AGENT_CLOSED)
        await app.agent_holder.ensure(retry=True)
        assert [session.resumed for session in built] == [False, True]
    finally:
        await app.agent_stop()
    assert [session.closed for session in built] == [1, 1]


async def test_an_app_built_closed_opens_for_an_agent_calling_mcp(served_dir):
    """/mcp is served before any session exists, and a write through it opens
    one, whose broker asks the human."""
    built = []
    app = _app(served_dir, built, start_closed=True, idle_timeout=None)
    await app.agent_start()
    try:
        # A page open (not through /ws, which would open the session itself)
        # for the broker to ask.
        await app.agent_registry.add(_Socket())
        assert built == []
        client = make_test_client(app)
        call = asyncio.ensure_future(_mcp_call(client, "add_note", {"text": "hello"}))
        await _until(lambda: _logged(app, "permission_request"))
        (session,) = built
        request_id = _logged(app, "permission_request")[-1]["request_id"]
        await session.decide_permission(request_id, "allow")
        assert not (await asyncio.wait_for(call, 5)).get("isError")
        assert session.started == 1
    finally:
        await app.agent_stop()


async def test_an_app_built_closed_and_opened_before_its_start_starts_its_session_once(
    served_dir,
):
    built = []
    app = _app(served_dir, built, start_closed=True)
    await app.agent_holder.ensure()
    await app.agent_start()
    try:
        await _until(lambda: built[0].started >= 1)
        await asyncio.sleep(0.05)
        assert built[0].started == 1
    finally:
        await app.agent_stop()


async def test_the_status_follows_a_turn_a_permission_and_an_idle_close(served_dir):
    built = []
    app = _app(served_dir, built)
    seen = []
    app.agent_status_listeners.append(
        lambda: seen.append(
            tuple(app.agent_status()[key] for key in ("agent", "turn_running", "waiting"))
        )
    )
    assert app.agent_status() == {
        "agent": AGENT_READY,
        "turn_running": False,
        "waiting": False,
        "attention": None,
        "last_activity": app.agent_status()["last_activity"],
        "viewers": 0,
        "lifecycle_error": None,
        "pid": None,
    }
    await app.agent_start()
    try:
        session = built[0]
        session.on_viewer_presence(1)
        session.emit(UserTurn(turn=1, blocks=[{"type": "text", "text": "add a note"}]))
        asking = asyncio.ensure_future(session.broker.ask("mcp__toy__add_note", {}, None))
        await _until(lambda: _logged(app, "permission_request"))
        request_id = _logged(app, "permission_request")[0]["request_id"]
        await session.decide_permission(request_id, "allow")
        assert (await asking).allow
        session.emit(TurnEnd(turn=1, stop_reason="end_turn", cost_usd=0.0))
        # The agent stops to ask the human; that is waiting too, and stays so
        # after the idle timer closes the session, until the human answers.
        app.agent_bus.attention("Checkpoint: circuit", "Is the power tree right?")
        assert app.agent_status()["attention"] == "Checkpoint: circuit: Is the power tree right?"
        await _until(lambda: app.agent_status()["agent"] == agent_app.AGENT_CLOSED)
    finally:
        await app.agent_stop()

    changes = [state for i, state in enumerate(seen) if i == 0 or seen[i - 1] != state]
    assert changes == [
        ("ready", True, False),
        ("ready", True, True),
        ("ready", True, False),
        ("ready", False, False),
        ("ready", False, True),
        ("closed", False, True),
    ]


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def test_serve_stops_the_app_and_runs_its_teardown_hooks(served_dir, capsys):
    port = _free_port()
    built, order = [], []
    app = _app(served_dir, built, host=TEST_HOST, port=port)

    def failing():
        order.append("failing")
        raise RuntimeError("settle failed")

    async def release():
        order.append("release (session closed %d)" % built[0].closed)

    app.agent_on_stop.extend([failing, release])
    ready = asyncio.Event()
    task = asyncio.ensure_future(agent_app.serve(app, TEST_HOST, port, on_ready=ready.set))
    await asyncio.wait_for(ready.wait(), 5)
    assert built[0].started == 1
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)

    # One hook failing does not keep the next from running, and both run
    # after the session is closed.
    assert order == ["failing", "release (session closed 1)"]
    assert "settle failed" in capsys.readouterr().err
    assert app.agent_status()["agent"] == agent_app.AGENT_CLOSED
    await app.agent_stop()
    assert built[0].closed == 1 and order == ["failing", "release (session closed 1)"]
