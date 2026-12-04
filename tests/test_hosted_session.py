"""Hosted session control (``http/routes_session.py``, ``AgentHolder.launch`` /
``cancel``) and the lifecycle ``session_event`` records it produces.

The app is a hosted agent app over a fake session, with a verifier standing in
for the hosted library. What matters here: who may launch or cancel, that a
cancel is not undone by a page or a tool call, that a launch reopens it, that
nothing is recorded without a sink, and that local (standalone) apps have
none of these routes.
"""

import asyncio
import json
import re
import time
from types import SimpleNamespace

import pytest
from conftest import create_toy_app, make_test_client

from annealage_ember import sessions, settings
from annealage_ember.session.base import AgentError, UserTurn
from annealage_ember.session.fake import FakeSession

pytestmark = pytest.mark.asyncio

PRINCIPAL = "usr_0b0c2f6e-6c1c-4f6a-9d2a-5d6f0e7a4a11"
OTHER = "usr_5a1d0d52-3a64-4c53-b1d2-2f7d5a0c9e77"
RECORD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")


class _Verifier:
    def __init__(self, ops=("project.read", "project.exec"), sub=PRINCIPAL):
        self.ops = ops
        self.sub = sub

    def verify(self, token, operation, *, viewer=False):
        if token != "delegation":
            raise ValueError("invalid delegation")
        return SimpleNamespace(
            sub=self.sub,
            wsp="wsp_test",
            prj="prj_test",
            ops=self.ops,
            job="job_test",
            view="full",
            rev="a" * 40,
            exp=int(time.time()) + 60,
        )


class _Sink:
    def __init__(self):
        self.records = []

    def __call__(self, record):
        self.records.append(record)

    def events(self):
        return [r for r in self.records if r["kind"] == "session_event"]


def _headers(display="Ada L."):
    return {
        "Authorization": "Bearer delegation",
        "Content-Type": "application/json",
        "X-Annealage-Principal-Display": display,
    }


def _body(res):
    return json.loads(res.body.decode("utf-8"))


class _App:
    def __init__(self, app, sink, sessions):
        self.app = app
        self.client = make_test_client(app)
        self.sink = sink
        self.sessions = sessions

    async def call(self, method, path, headers=None):
        return await getattr(self.client, method)(path, headers=headers or _headers())


def _build(served_dir, tmp_path_factory, *, verifier=None, sink=True, **kwargs):
    built = []
    sink = _Sink() if sink else None

    def build_session(on_event, *, bus):
        session = FakeSession(on_event, session_id="hosted-session")

        async def confirmed_stop():
            await session.interrupt()
            return True

        session.stop_for_revocation = confirmed_stop
        built.append(session)
        return session

    state_dir = tmp_path_factory.mktemp("worker-state")
    sessions.create_session(state_dir, "hosted-session")
    app = create_toy_app(
        served_dir,
        session_id="hosted-session",
        build_session=build_session,
        auth="hosted",
        runtime="job",
        hosted_verifier=verifier or _Verifier(),
        hosted_worker_claims=kwargs.pop(
            "hosted_worker_claims",
            SimpleNamespace(
                sub=PRINCIPAL,
                wsp="wsp_test",
                prj="prj_test",
                job="job_test",
                ops=("project.read", "project.exec"),
                exp=None,
            ),
        ),
        hosted_state_dir=state_dir,
        hosted_tool_ops={"mcp__toy__list_notes": "project.read"},
        settings=settings.resolve(tmp_path_factory.mktemp("service"), flags={"backend": "omp"}),
        state_sink=sink,
        **kwargs,
    )
    return _App(app, sink, built)


@pytest.mark.parametrize("bound_session", [None, "20261201T120000Z-12345678"])
async def test_headless_shared_task_never_opens_a_native_feed(
    served_dir, tmp_path_factory, monkeypatch, bound_session
):
    monkeypatch.setenv("ANNEALAGE_PROJECT_TASK_TOKEN", "task-token")
    monkeypatch.setenv("ANNEALAGE_FRONT_URL", "https://front.example")
    if bound_session is None:
        monkeypatch.delenv("ANNEALAGE_PROJECT_SESSION_ID", raising=False)
    else:
        monkeypatch.setenv("ANNEALAGE_PROJECT_SESSION_ID", bound_session)
    state = tmp_path_factory.mktemp("headless-state")
    service = tmp_path_factory.mktemp("headless-service")
    app = create_toy_app(
        served_dir,
        auth="hosted",
        runtime="job",
        hosted_verifier=_Verifier(),
        hosted_state_dir=state,
        settings=settings.resolve(service, flags={"backend": "omp"}),
    )
    assert app.agent_registry.hosted_feed is None


@pytest.mark.parametrize("bound_session", [None, "different-session"])
async def test_hosted_agent_feed_still_requires_its_bound_session(
    served_dir, tmp_path_factory, monkeypatch, bound_session
):
    monkeypatch.setenv("ANNEALAGE_PROJECT_TASK_TOKEN", "task-token")
    monkeypatch.setenv("ANNEALAGE_FRONT_URL", "https://front.example")
    if bound_session is None:
        monkeypatch.delenv("ANNEALAGE_PROJECT_SESSION_ID", raising=False)
    else:
        monkeypatch.setenv("ANNEALAGE_PROJECT_SESSION_ID", bound_session)
    with pytest.raises(ValueError, match="session does not match"):
        _build(served_dir, tmp_path_factory)


@pytest.fixture
def hosted(served_dir, tmp_path_factory):
    return _build(served_dir, tmp_path_factory)


async def test_the_report_names_the_session_without_backend_or_model_detail(hosted):
    res = await hosted.call("get", "/agent/session")
    assert res.status_code == 200
    session = _body(res)["session"]
    assert session["session_id"] == "hosted-session"
    assert session["agent"] == "ready"
    assert session["cancelled"] is False
    assert set(session) == {
        "session_id",
        "agent",
        "cancelled",
        "turn",
        "turn_running",
        "waiting",
        "last_activity",
    }


async def test_each_route_needs_a_valid_delegation_naming_its_operation(
    served_dir, tmp_path_factory
):
    read_only = _build(served_dir, tmp_path_factory, verifier=_Verifier(ops=("project.read",)))
    assert (await read_only.call("get", "/agent/session")).status_code == 200
    assert (await read_only.call("post", "/agent/session")).status_code == 403
    assert (await read_only.call("post", "/agent/session/cancel")).status_code == 403
    assert read_only.sessions[0].closed == 0
    assert read_only.sink.records == []

    anonymous = {"Content-Type": "application/json"}
    for method, path in (("get", "/agent/session"), ("post", "/agent/session")):
        assert (await read_only.call(method, path, headers=anonymous)).status_code == 403


async def test_launching_a_live_session_opens_nothing_and_records_nothing(hosted):
    res = await hosted.call("post", "/agent/session")
    assert res.status_code == 200
    assert _body(res)["launched"] is False
    assert len(hosted.sessions) == 1
    assert hosted.sink.events() == []


async def test_a_cancelled_session_stays_closed_until_launched_again(hosted):
    holder = hosted.app.agent_holder
    res = await hosted.call("post", "/agent/session/cancel")
    body = _body(res)
    assert (res.status_code, body["cancelled"]) == (200, True)
    assert body["session"]["agent"] == "closed" and body["session"]["cancelled"] is True
    assert hosted.sessions[0].closed == 1

    # A page connecting (ensure with retry) does not resurrect it, and a second
    # cancel has nothing to end, so it records nothing.
    assert await holder.ensure(retry=True) is None
    assert len(hosted.sessions) == 1
    assert _body(await hosted.call("post", "/agent/session/cancel"))["cancelled"] is False

    launched = _body(await hosted.call("post", "/agent/session"))
    assert launched["launched"] is True
    assert launched["session"]["agent"] in ("ready", "connecting")
    assert launched["session"]["cancelled"] is False
    assert len(hosted.sessions) == 2 and holder.session is hosted.sessions[1]

    cancel, launch = hosted.sink.events()[0], hosted.sink.events()[1]
    assert (cancel["payload"]["event"], launch["payload"]["event"]) == ("cancel", "launch")


async def test_cancel_ends_a_running_turn_as_interrupted_and_ends_the_tool_grant(hosted):
    app = hosted.app
    app.agent_event_log.append(UserTurn(turn=1, blocks=[{"type": "text", "text": "go"}]))
    app.agent_bus.hosted_turn_live = True
    app.agent_bus.hosted_turn_ops = ("project.read",)
    app.agent_bus.hosted_turn_secret = "turn-secret"

    body = _body(await hosted.call("post", "/agent/session/cancel"))

    assert body["interrupted_turns"] == [1]
    assert body["session"]["turn_running"] is False
    ended = [
        wire for _s, wire in app.agent_event_log.replay(0).events if wire["kind"] == "turn_end"
    ]
    assert [(w["turn"], w["stop_reason"]) for w in ended] == [(1, "interrupted")]
    assert app.agent_bus.hosted_turn_live is False
    assert app.agent_bus.hosted_turn_secret is None
    assert hosted.sink.events()[0]["payload"]["interrupted_turns"] == [1]


async def test_launch_and_cancel_are_recorded_for_the_requesting_principal(hosted):
    await hosted.call("post", "/agent/session/cancel")
    await hosted.call("post", "/agent/session")
    cancel, launch = hosted.sink.events()
    assert cancel["kind"] == "session_event"
    assert cancel["principal_id"] == PRINCIPAL and cancel["display"] == "Ada L."
    assert cancel["payload"] == {
        "session_id": "hosted-session",
        "event": "cancel",
        "interrupted_turns": [],
    }
    assert launch["payload"] == {"session_id": "hosted-session", "event": "launch"}
    assert RECORD_ID.fullmatch(cancel["record_id"])
    assert cancel["record_id"].startswith("session_event:hosted-session:cancel:")
    assert cancel["record_id"] != launch["record_id"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", cancel["ts"])


async def test_a_backend_failure_and_a_shutdown_are_attributed_to_the_principal_driving_it(hosted):
    await hosted.call("post", "/agent/session")  # names the principal; opens nothing
    hosted.sessions[0].emit(AgentError(stderr="boom secret", remediation="omp stopped; use Retry"))
    await asyncio.sleep(0.05)
    (error,) = hosted.sink.events()
    assert error["payload"] == {
        "session_id": "hosted-session",
        "event": "error",
        "message": "omp stopped; use Retry",
    }
    assert "secret" not in json.dumps(error)
    assert error["principal_id"] == PRINCIPAL

    await hosted.app.agent_stop()
    end = hosted.sink.events()[-1]
    assert end["payload"] == {
        "session_id": "hosted-session",
        "event": "end",
        "reason": "shutdown",
    }


async def test_a_session_event_nobody_caused_without_a_known_principal_is_not_invented(
    hosted, capsys
):
    hosted.sessions[0].emit(AgentError(stderr="", remediation="omp stopped"))
    await asyncio.sleep(0.05)
    assert hosted.sink.events() == []
    assert "no valid principal" in capsys.readouterr().err


async def test_the_control_routes_work_and_record_nothing_without_a_sink(
    served_dir, tmp_path_factory
):
    app = _build(served_dir, tmp_path_factory, sink=False)
    assert (await app.call("post", "/agent/session/cancel")).status_code == 200
    assert (await app.call("post", "/agent/session")).status_code == 200
    assert len(app.sessions) == 2


async def test_a_standalone_app_has_no_session_control_routes(served_dir):
    sessions.create_session(served_dir, "s")
    client = make_test_client(
        create_toy_app(
            served_dir,
            token="tok",
            session_id="s",
            build_session=lambda on_event, *, bus: FakeSession(on_event),
        )
    )
    for method, path in (
        ("get", "/agent/session?t=tok"),
        ("post", "/agent/session?t=tok"),
        ("post", "/agent/session/cancel?t=tok"),
    ):
        assert (await getattr(client, method)(path)).status_code == 404


@pytest.mark.parametrize(
    ("auth", "runtime"),
    [("local", "resident"), ("hosted", "resident"), ("hosted", "job")],
)
async def test_auth_and_runtime_are_independent(served_dir, tmp_path_factory, auth, runtime):
    service = tmp_path_factory.mktemp("mode-service")
    state = tmp_path_factory.mktemp("mode-state")
    verifier = _Verifier()
    app = create_toy_app(
        served_dir,
        auth=auth,
        runtime=runtime,
        token="local-token",
        hosted_verifier=verifier if auth == "hosted" else None,
        hosted_ws_verifier=verifier if auth == "hosted" else None,
        hosted_state_dir=state if runtime == "job" else None,
        settings=settings.resolve(service),
    )
    assert app.agent_bus.auth == auth
    assert app.agent_bus.runtime == runtime
    assert app.agent_state_dir == (state if runtime == "job" else served_dir)
    client = make_test_client(app)
    local = await client.get("/whoami?t=local-token")
    delegated = await client.get("/whoami", headers=_headers())
    if auth == "hosted":
        assert local.status_code == 403
        assert delegated.status_code == 200
    else:
        assert local.status_code == 200
        assert delegated.status_code == 403


@pytest.mark.parametrize(
    ("auth", "runtime"),
    [("local", "job"), ("other", "resident"), ("local", "other")],
)
async def test_invalid_auth_runtime_combinations_are_refused(served_dir, auth, runtime):
    with pytest.raises(ValueError):
        create_toy_app(served_dir, auth=auth, runtime=runtime)


async def test_hosted_resident_requires_separate_websocket_verifier(served_dir):
    with pytest.raises(ValueError, match="websocket-token verifier"):
        create_toy_app(served_dir, auth="hosted", hosted_verifier=_Verifier())


@pytest.mark.parametrize("sink", ["state_sink", "usage_sink", "activity_sink"])
async def test_hosted_resident_refuses_job_sinks(served_dir, tmp_path, sink):
    verifier = _Verifier()
    with pytest.raises(ValueError, match="requires job runtime"):
        create_toy_app(
            served_dir,
            auth="hosted",
            runtime="resident",
            hosted_verifier=verifier,
            hosted_ws_verifier=verifier,
            settings=settings.resolve(tmp_path),
            **{sink: lambda event: None},
        )


async def test_hosted_resident_session_control_uses_browser_grants(served_dir, tmp_path_factory):
    sessions.create_session(served_dir, "resident-session")
    verifier = _Verifier(ops=("project.read",))
    app = create_toy_app(
        served_dir,
        auth="hosted",
        runtime="resident",
        hosted_verifier=verifier,
        hosted_ws_verifier=verifier,
        hosted_tool_ops={"mcp__toy__list_notes": "project.read"},
        settings=settings.resolve(
            tmp_path_factory.mktemp("resident-service"), flags={"backend": "omp"}
        ),
        session_id="resident-session",
        build_session=lambda on_event, *, bus: FakeSession(on_event),
    )
    client = make_test_client(app)
    assert (await client.get("/agent/session", headers=_headers())).status_code == 200
    assert (await client.post("/agent/session", headers=_headers())).status_code == 403
    assert (await client.get("/agent/session")).status_code == 403
    verifier.ops = ("project.exec",)
    assert (await client.post("/agent/session", headers=_headers())).status_code == 403
    verifier.ops = ("project.write",)
    assert (await client.post("/agent/session", headers=_headers())).status_code == 200
    assert app.agent_state_dir == served_dir


async def test_a_usage_sink_outside_job_runtime_is_refused(served_dir):
    with pytest.raises(ValueError, match="usage_sink.*requires job runtime"):
        create_toy_app(served_dir, token="tok", usage_sink=lambda event: None)


@pytest.mark.parametrize("clean", [True, False])
async def test_checkpoint_close_keeps_worker_quiesced_and_fences_uncertain_stop(hosted, clean):
    from annealage_ember import hosted_authority

    app = hosted.app
    holder = app.agent_holder
    session = holder.session
    holder._resume_session = lambda on_event, *, bus: FakeSession(on_event)

    async def checkpoint_close(_timeout, *, terminal=False):
        return clean

    session.checkpoint_close = checkpoint_close
    hosted_authority.quiesce(app.agent_bus)
    assert await holder.checkpoint_close() is clean
    assert app.agent_bus.hosted_quiescing
    if clean:
        assert holder.session is None
        assert hosted_authority.resume(app.agent_bus)
    else:
        assert app.agent_bus.hosted_fenced
        assert not hosted_authority.resume(app.agent_bus)


async def test_terminal_close_does_not_require_a_resume_factory(hosted):
    from annealage_ember import hosted_authority

    holder = hosted.app.agent_holder
    holder._resume_session = None

    async def checkpoint_close(_timeout, *, terminal=False):
        return True

    holder.session.checkpoint_close = checkpoint_close
    hosted_authority.quiesce(hosted.app.agent_bus)
    assert await holder.checkpoint_close(terminal=True)
    assert holder.session is None


async def test_standalone_publication_still_broadcasts_and_replays_locally(tmp_path):
    from annealage_ember import protocol
    from annealage_ember.app import _event_publisher
    from annealage_ember.session.base import TextDelta
    from annealage_ember.session.events import EventLog

    class Registry:
        def __init__(self):
            self.frames = []

        async def broadcast(self, frame):
            self.frames.append(frame)

    path = tmp_path / "events.jsonl"
    log = EventLog(str(path))
    registry = Registry()
    event = TextDelta(turn=1, text="standalone answer")
    _event_publisher(registry, log)(event)
    await asyncio.sleep(0)

    expected = event.to_wire()
    assert registry.frames == [protocol.build_event(1, expected)]
    assert EventLog(str(path)).replay(0).events == [(1, expected)]


async def test_worker_loss_during_unacknowledged_output_never_confirms_it(monkeypatch):
    from annealage_ember.hosted_state import HostedFeed
    from annealage_ember.session.base import ToolUse
    from annealage_ember.session.events import EventLog

    class Registry:
        def __init__(self):
            self.frames = []

        async def broadcast(self, frame):
            self.frames.append(frame)

    entered = asyncio.Event()

    async def blocked_append(_sequence, _envelope):
        entered.set()
        await asyncio.Event().wait()

    feed = HostedFeed("http://unreachable.invalid", "task-token", "session")
    monkeypatch.setattr(feed, "append", blocked_append)
    monkeypatch.setattr(feed, "_post", lambda _path, _payload: {"accepted": 1})
    registry = Registry()
    feed.publish(registry, EventLog(), ToolUse(turn=1, tool_use_id="call-1", name="read", input={}))
    await asyncio.wait_for(entered.wait(), 1)
    for frame in registry.frames:
        if frame.get("type") == "event":
            assert frame.get("provisional") is True
            assert not frame.get("durable")

    # Terminating the worker before the remote acknowledgement cannot turn its
    # local event into a confirmed conversation record.
    feed._tail.cancel()
    with pytest.raises(asyncio.CancelledError):
        await feed._tail
    assert not any(frame.get("durable") for frame in registry.frames)


async def test_lost_acknowledgements_retry_the_same_feed_identity(monkeypatch):
    from annealage_ember.hosted_state import HostedFeed
    from annealage_ember.session.base import TextDelta
    from annealage_ember.session.events import hosted_feed_event

    feed = HostedFeed("http://unreachable.invalid", "task-token", "session")
    event = TextDelta(turn=1, text="answer")
    envelope = hosted_feed_event(event)
    attempts = []

    def lose_acknowledgement(path, payload):
        attempts.append((path, json.loads(json.dumps(payload))))
        raise TimeoutError("the response was lost")

    monkeypatch.setattr(feed, "_post", lose_acknowledgement)
    with pytest.raises(TimeoutError):
        await feed.append(17, envelope)

    assert attempts == [("/project-state/feed", {"native_sequence": 17, "envelope": envelope})] * 3


@pytest.mark.parametrize("stale_cache", [False, True])
async def test_unavailable_central_replay_never_falls_back_to_local_cache(
    tmp_path, monkeypatch, stale_cache
):
    from annealage_ember import protocol
    from annealage_ember.hosted_state import HostedFeed
    from annealage_ember.http.ws import _greet
    from annealage_ember.session.base import TextDelta
    from annealage_ember.session.events import EventLog

    class Socket:
        def __init__(self):
            self.frames = []

        async def receive(self):
            return json.dumps(
                {
                    "v": protocol.PROTOCOL_VERSION,
                    "type": "hello",
                    "last_seq": 0,
                    "session_id": "session",
                    "viewer": {"tab_id": "tab-1"},
                }
            )

        async def send(self, data):
            self.frames.append(json.loads(data))

    async def unavailable(_after):
        raise ConnectionError("central service unavailable")

    log = EventLog(str(tmp_path / "events.jsonl"))
    if stale_cache:
        log.append(TextDelta(turn=1, text="unconfirmed cached text"))
    feed = HostedFeed("http://unreachable.invalid", "task-token", "session")
    monkeypatch.setattr(feed, "replay", unavailable)
    socket = Socket()

    assert await _greet(socket, log, None, session_id="session", hosted_feed=feed) is None
    assert [frame["type"] for frame in socket.frames] == ["refused"]
    assert "unconfirmed cached text" not in json.dumps(socket.frames)


@pytest.mark.parametrize("stale_cache", [False, True])
async def test_rehydrate_hosted_recovers_confirmed_counters_idempotently(tmp_path, stale_cache):
    from annealage_ember.session.base import TextDelta
    from annealage_ember.session.events import EventLog

    log = EventLog(str(tmp_path / "events.jsonl"))
    if stale_cache:
        log.append(UserTurn(turn=9, blocks=[], client_id="local-only"))
    confirmed = UserTurn(turn=2, blocks=[], client_id="confirmed").to_wire()
    records = [(2, confirmed), (4, TextDelta(turn=2, text="answer").to_wire())]

    for _ in range(2):
        log.rehydrate_hosted(records)
        assert log.current_seq == 4
        assert log.last_turn == 2
        assert log.has_user_turn("confirmed")
        assert not log.has_user_turn("local-only")

    assert log.append(TextDelta(turn=2, text="next")) == 5


@pytest.mark.parametrize("on_disk", [False, True])
async def test_rehydrate_hosted_rejects_conflicting_cached_records(tmp_path, on_disk):
    from annealage_ember.session.base import TextDelta
    from annealage_ember.session.events import EventLog

    path = str(tmp_path / "events.jsonl") if on_disk else None
    log = EventLog(path)
    log.append(TextDelta(turn=1, text="local"))
    if on_disk:
        log = EventLog(path)  # Reopen with an empty ring; conflict is on disk.
    before = (log.current_seq, log.last_turn)
    with pytest.raises(ValueError, match="conflicts"):
        log.rehydrate_hosted([(1, TextDelta(turn=1, text="different").to_wire())])
    assert (log.current_seq, log.last_turn) == before


@pytest.mark.parametrize("bad_seq", [0, -1, True, 2])
async def test_rehydrate_hosted_rejects_bad_sequences_before_mutating_state(bad_seq):
    from annealage_ember.session.base import TextDelta
    from annealage_ember.session.events import EventLog

    log = EventLog()
    wire = TextDelta(turn=1, text="answer").to_wire()
    with pytest.raises(ValueError):
        log.rehydrate_hosted([(2, wire), (bad_seq, wire)])
    assert log.current_seq == 0
    assert log.last_turn == 0


async def test_rehydrate_hosted_preserves_higher_local_sequence_without_trusting_local_turn():
    from annealage_ember.session.base import TextDelta
    from annealage_ember.session.events import EventLog

    log = EventLog()
    for index in range(5):
        log.append(TextDelta(turn=9, text=str(index)))
    confirmed = UserTurn(turn=2, blocks=[], client_id="confirmed").to_wire()
    log.rehydrate_hosted([(6, confirmed)])
    log.append(UserTurn(turn=9, blocks=[], client_id="unconfirmed"))
    log.rehydrate_hosted([(6, confirmed)])
    assert log.current_seq == 7
    assert log.last_turn == 2
    assert log.has_user_turn("confirmed")
    assert not log.has_user_turn("unconfirmed")


async def test_rehydrate_hosted_rejects_invalid_event_without_mutation():
    from annealage_ember.session.events import EventLog

    log = EventLog()
    confirmed = UserTurn(turn=1, blocks=[], client_id="confirmed").to_wire()
    with pytest.raises(ValueError):
        log.rehydrate_hosted([(1, confirmed), (2, {"kind": "permission_request"})])
    assert log.current_seq == 0
    assert not log.has_user_turn("confirmed")


async def test_held_feed_uses_task_bound_transport_without_worker_scope(monkeypatch):
    from io import BytesIO

    from annealage_ember.hosted_state import HostedFeed
    from annealage_ember.session.base import TextDelta
    from annealage_ember.session.events import hosted_feed_event

    requests = []

    def respond(request, timeout):
        requests.append(
            (request.full_url, request.get_header("Authorization"), json.loads(request.data))
        )
        return BytesIO(b'{"event_id":"held-event","sequence":4}')

    monkeypatch.setattr("urllib.request.urlopen", respond)
    feed = HostedFeed("http://127.0.0.1:18083", "held-task-token", "held-session")
    envelope = hosted_feed_event(TextDelta(turn=1, text="held output"))
    assert await feed.append(7, envelope) == {"event_id": "held-event", "sequence": 4}
    assert requests == [
        (
            "http://127.0.0.1:18083/project-state/feed",
            "Bearer held-task-token",
            {"native_sequence": 7, "envelope": envelope},
        )
    ]


@pytest.mark.parametrize("wrong", ["branch", "session"])
async def test_held_feed_rejects_cross_scope_replay(monkeypatch, wrong):
    from annealage_ember.hosted_state import HostedFeed
    from annealage_ember.session.base import TextDelta
    from annealage_ember.session.events import EventLog, hosted_feed_event

    feed = HostedFeed("http://front", "held-task-token", "held-session")
    record = {
        "kind": "ember.event",
        "branch": "migration-recovery",
        "payload": {
            "session_id": "held-session",
            "native_sequence": 3,
            "event": hosted_feed_event(TextDelta(turn=1, text="held output")),
        },
    }
    pages = [
        {"events": [record], "cursor": 1},
        {"events": [], "cursor": 1},
    ]
    monkeypatch.setattr(feed, "_post", lambda _path, _body: pages.pop(0))
    feed.recover(EventLog(), "migration-recovery")
    record["branch" if wrong == "branch" else "payload"] = (
        "main" if wrong == "branch" else {**record["payload"], "session_id": "other"}
    )
    monkeypatch.setattr(feed, "_post", lambda _path, _body: {"events": [record], "cursor": 2})
    with pytest.raises(ValueError, match="binding mismatch"):
        await feed.replay()


async def test_held_feed_recovery_rejects_ordinary_branch(monkeypatch):
    from annealage_ember.hosted_state import HostedFeed
    from annealage_ember.session.events import EventLog

    feed = HostedFeed("http://front", "held-task-token", "held-session")
    monkeypatch.setattr(
        feed,
        "_post",
        lambda _path, _body: {
            "events": [
                {
                    "branch": "main",
                    "kind": "ember.interrupted",
                    "payload": {"session_id": "held-session"},
                }
            ],
            "cursor": 1,
        },
    )
    with pytest.raises(ValueError, match="binding mismatch"):
        feed.recover(EventLog(), "migration-recovery")


async def test_held_feed_replays_durable_interruption_independently_of_native_cursor(monkeypatch):
    from annealage_ember import protocol
    from annealage_ember.hosted_state import HostedFeed
    from annealage_ember.http.ws import _greet
    from annealage_ember.session.events import EventLog

    class Socket:
        def __init__(self):
            self.frames = []

        async def receive(self):
            return json.dumps(
                {
                    "v": protocol.PROTOCOL_VERSION,
                    "type": "hello",
                    "last_seq": 9,
                    "session_id": "held-session",
                    "viewer": {"tab_id": "tab"},
                }
            )

        async def send(self, data):
            self.frames.append(json.loads(data))

    feed = HostedFeed("http://front", "held-task-token", "held-session")
    pages = [
        {
            "events": [
                {
                    "kind": "ember.interrupted",
                    "event_id": "held-interruption",
                    "branch": "migration-recovery",
                    "payload": {
                        "session_id": "held-session",
                        "native_sequence": 9,
                        "turn": 1,
                        "reason": "worker lost",
                    },
                }
            ],
            "cursor": 11,
        },
        {"events": [], "cursor": 11},
    ]
    monkeypatch.setattr(feed, "_post", lambda _path, _body: pages.pop(0))
    feed._branch = "migration-recovery"
    socket = Socket()
    result = await _greet(socket, EventLog(), None, session_id="held-session", hosted_feed=feed)
    assert result is not None
    feed.lock.release()
    assert socket.frames == [
        {
            "type": "hosted_interrupted",
            "event_id": "held-interruption",
            "turn": 1,
            "reason": "worker lost",
            "durable": True,
        }
    ]


async def test_a_paced_feed_append_waits_out_429_and_a_long_one_fails(monkeypatch):
    """A fast stream outruns the front's per-job rate; that is pacing, not a dead feed."""
    import email.message
    import urllib.error

    from annealage_ember import hosted_state
    from annealage_ember.hosted_state import HostedFeed
    from annealage_ember.session.base import TextDelta
    from annealage_ember.session.events import hosted_feed_event

    sleeps = []

    async def no_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(hosted_state.asyncio, "sleep", no_sleep)
    headers = email.message.Message()
    headers["Retry-After"] = "1"
    feed = HostedFeed("http://front.invalid", "task-token", "session")
    envelope = hosted_feed_event(TextDelta(turn=1, text="fast"))
    calls = []

    def paced(path, payload):
        calls.append(path)
        if len(calls) <= 3:
            raise urllib.error.HTTPError(path, 429, "Too Many Requests", headers, None)
        return {"event_id": "e1", "sequence": 9}

    monkeypatch.setattr(feed, "_post", paced)
    assert (await feed.append(1, envelope))["sequence"] == 9
    assert len(calls) == 4 and sleeps == [1.0, 1.0, 1.0]

    def always_limited(path, payload):
        raise urllib.error.HTTPError(path, 429, "Too Many Requests", headers, None)

    monkeypatch.setattr(feed, "_post", always_limited)
    with pytest.raises(urllib.error.HTTPError):
        await feed.append(2, envelope)
    assert sum(sleeps) >= hosted_state.RATE_LIMIT_WAIT
