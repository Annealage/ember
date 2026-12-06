"""Accepted input retries keep the original durable payload."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from annealage_ember.http import ws
from annealage_ember.session.base import UserTurn
from annealage_ember.session.events import EventLog
from annealage_ember.session.inbox import Inbox


@pytest.mark.parametrize("mode", ["verified", "bare", "wrong_actor", "wrong_id"])
def test_resident_input_requires_verified_frame_identity(tmp_path, monkeypatch, mode):
    async def run():
        from annealage_ember import protocol

        log = EventLog(str(tmp_path / "events.jsonl"))
        inbox = Inbox(log, tmp_path / "pending", "session")
        body = json.dumps(
            {
                "v": protocol.PROTOCOL_VERSION,
                "type": "turn",
                "client_id": "input",
                "blocks": [{"type": "text", "text": "hello"}],
            }
        )
        done = asyncio.Event()
        frames = []

        class Socket:
            first = True

            async def receive(self):
                if self.first:
                    self.first = False
                    return body
                await done.wait()
                raise EOFError

            async def send(self, data):
                frames.append(json.loads(data))
                done.set()

        class Registry:
            async def broadcast(self, frame):
                pass

        class Holder:
            session = None
            closed = False
            _cancelled = False

            def enter_activity_frame(self):
                pass

            def leave_activity_frame(self):
                pass

        async def verify(raw, human):
            if mode == "bare":
                return raw, None
            return raw, SimpleNamespace(
                actor="usr_public" if mode != "wrong_actor" else "other",
                grant_id="grant",
                client_id="other" if mode == "wrong_id" else "input",
            )

        async def no_interrupts(bus, *, session_lost):
            pass

        monkeypatch.setattr(ws, "_recover_interrupts", no_interrupts)
        monkeypatch.setattr(ws, "_queue_durable", lambda *args: None)
        bus = SimpleNamespace(
            auth="hosted",
            runtime="resident",
            durable_enabled=True,
            durable_inbox=inbox,
            turn=0,
            turn_submission_lock=asyncio.Lock(),
            durable_verify_frame=verify,
        )
        holder = Holder()
        holder.bus = bus
        bus.agent_holder = holder
        human = SimpleNamespace(
            principal_id="usr_public",
            name="Actor",
            login=None,
            hosted_claims=SimpleNamespace(exp=9999999999, view="full"),
        )
        auth = SimpleNamespace(
            auth="hosted", permits=lambda *args: True, expired=lambda *args: False
        )
        conn = SimpleNamespace(human=human, tab_id="tab")
        with pytest.raises(EOFError):
            await asyncio.wait_for(
                ws._serve_connection(Socket(), conn, Registry(), log, None, holder, auth, human), 2
            )
        found = await inbox.lookup("input")
        if mode == "verified":
            assert found[0]["grant_id"] == "grant"
            assert found[0]["principal_id"] == "usr_public"
            assert frames[-1]["state"] == "accepted"
        else:
            assert found is None
            assert frames[-1]["type"] == "refused"
        log.close()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["missing", "missing_grant", "denied", "unavailable", "allowed"])
def test_hosted_durable_authorisation_gates_send(tmp_path, mode):
    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        store = Inbox(log, tmp_path / "pending", "session")
        original = UserTurn(
            turn=1,
            client_id="input",
            principal_id="actor",
            grant_id=None if mode == "missing_grant" else "grant",
            blocks=[{"type": "text", "text": "hello"}],
        )
        await store.accept(original)
        sent, checks, frames = [], [], []

        class Session:
            _running = False

            def agent_status(self):
                return ws.AGENT_READY

            def durable_input_ready(self):
                return True

            async def submit_durable_input(self, blocks, turn, before_send, *, on_written):
                await before_send()
                sent.append(blocks)
                on_written()
                return "submitted", None

        class Holder:
            session = Session()

            async def ensure(self, retry=False):
                return self.session

        class Registry:
            async def broadcast(self, frame):
                frames.append(frame)

        async def authorize(wire):
            checks.append(wire["principal_id"])
            if mode == "unavailable":
                raise OSError("offline")
            return "Access revoked" if mode == "denied" else None

        bus = SimpleNamespace(
            auth="hosted",
            runtime="resident",
            turn=0,
            turn_submission_lock=asyncio.Lock(),
            durable_inbox=store,
            agent_holder=Holder(),
        )
        if mode != "missing":
            bus.durable_authorize = authorize

        def begin(blocks):
            bus.turn += 1
            return blocks

        bus.begin_turn = begin
        bus.mark_turn_submitted = lambda turn: None
        bus.abort_unsubmitted_turn = lambda turn: None
        ws._queue_durable(bus, Registry(), original.to_wire())
        await asyncio.wait_for(bus.turn_inbox._task, 2)
        state = (await store.lookup("input"))[1]
        assert state == ("submitted" if mode == "allowed" else "parked")
        assert bool(sent) == (mode == "allowed")
        assert checks == ([] if mode in ("missing", "missing_grant") else ["actor"])
        if mode != "allowed":
            assert any(frame.get("state") == "parked" for frame in frames)
            assert await store.recover() == []
        log.close()

    asyncio.run(run())


def test_verified_input_grant_is_recorded_in_journal(tmp_path, monkeypatch):
    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        store = Inbox(log, tmp_path / "pending", "session")
        frames = []

        class Registry:
            async def broadcast(self, frame):
                frames.append(frame)

        class Socket:
            async def send(self, data):
                frames.append(json.loads(data))

        human = SimpleNamespace(principal_id="usr_public", name="Actor", login=None)
        conn = SimpleNamespace(human=human, tab_id="tab")
        bus = SimpleNamespace(
            turn=0,
            turn_submission_lock=asyncio.Lock(),
            durable_inbox=store,
            agent_holder=SimpleNamespace(session=None, _cancelled=False),
        )
        monkeypatch.setattr(ws, "_queue_durable", lambda *args: None)
        frame = {"type": "turn", "client_id": "new", "blocks": [{"type": "text", "text": "hello"}]}
        await ws._accept_durable(
            Socket(),
            conn,
            Registry(),
            bus,
            frame,
            input_identity=SimpleNamespace(actor="usr_public", grant_id="grant_1", client_id="new"),
        )
        event, state = await store.lookup("new")
        assert state == "pending"
        assert event["principal_id"] == "usr_public"
        assert event["grant_id"] == "grant_1"
        assert "token" not in event
        log.close()

    asyncio.run(run())


@pytest.mark.parametrize("has_authorizer", [False, True])
def test_hosted_recovery_never_replays_pending(tmp_path, monkeypatch, has_authorizer):
    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        store = Inbox(log, tmp_path / "pending", "session")
        await store.accept(
            UserTurn(
                turn=1,
                client_id="input",
                grant_id="valid",
                blocks=[{"type": "text", "text": "hello"}],
            )
        )
        frames = []

        class Registry:
            async def broadcast(self, frame):
                frames.append(frame)

        async def no_interrupts(bus, *, session_lost):
            pass

        async def authorize(wire):
            raise AssertionError("recovery must not authorise or resend a pending input")

        monkeypatch.setattr(ws, "_recover_interrupts", no_interrupts)
        bus = SimpleNamespace(
            auth="hosted",
            runtime="resident",
            turn_submission_lock=asyncio.Lock(),
            durable_inbox=store,
        )
        if has_authorizer:
            bus.durable_authorize = authorize
        await ws.recover_durable(bus, Registry())
        assert (await store.lookup("input"))[1] == "parked"
        assert not hasattr(bus, "turn_inbox")
        assert any(frame.get("state") == "parked" for frame in frames)
        log.close()

    asyncio.run(run())


def test_retry_queues_original_after_acceptance_barrier(monkeypatch):
    events = []
    original = {
        "kind": "user_turn",
        "turn": 1,
        "client_id": "same",
        "blocks": [{"type": "text", "text": "original"}],
        "delivery": "pending",
    }

    class Store:
        async def accept(self, event):
            events.append("fsync")
            return 7, False, True

        async def lookup(self, client_id):
            return original, "pending"

    class Socket:
        async def send(self, data):
            events.append(json.loads(data))

    class Registry:
        async def broadcast(self, frame):
            events.append(frame)

    def queue(bus, registry, wire):
        events.append(wire)

    monkeypatch.setattr(ws, "_queue_durable", queue)

    async def run():
        bus = SimpleNamespace(
            turn_submission_lock=asyncio.Lock(),
            turn=0,
            agent_holder=SimpleNamespace(session=None, _cancelled=False),
            durable_inbox=Store(),
        )
        conn = SimpleNamespace(human=None, tab_id="tab")
        await ws._accept_durable(
            Socket(),
            conn,
            Registry(),
            bus,
            {"client_id": "same", "blocks": [{"type": "text", "text": "replacement"}]},
        )

    asyncio.run(run())
    assert events[0] == "fsync"
    assert events[1] is original
    assert events[2]["state"] == "accepted"
    assert events[2]["seq"] == 7


def test_second_input_is_accepted_while_first_rpc_waits(monkeypatch):
    async def run():
        started, release, aborted = asyncio.Event(), asyncio.Event(), asyncio.Event()
        records = {}

        class Store:
            async def accept(self, event):
                wire = dict(event.to_wire(), delivery="pending")
                records[event.client_id] = [wire, "pending"]
                return len(records), True, True

            async def lookup(self, client_id):
                return tuple(records[client_id])

            async def bind_turn(self, client_id, turn):
                records[client_id][0]["bound_turn"] = turn
                return 9

            async def bind_unbound(self, client_id):
                records[client_id][0]["unbound"] = True
                return 9

            async def sent(self, client_id):
                records[client_id][1] = "sent"

            async def outcome(self, client_id, kind, reason=None):
                records[client_id][1] = kind.removeprefix("input_")
                return 10

        class Session:
            _running = True

            def agent_status(self):
                return ws.AGENT_READY

            def durable_input_ready(self):
                return True

            async def submit_durable_input(self, blocks, turn, before_send, *, on_written):
                await before_send()
                on_written()
                started.set()
                await release.wait()
                return "submitted", None

            async def interrupt(self):
                aborted.set()
                return SimpleNamespace(steering=(), follow_up=())

        class Holder:
            session = Session()
            _cancelled = False

            async def ensure(self, retry=False):
                return self.session

        class Registry:
            async def touch(self, conn):
                pass

            async def broadcast(self, frame):
                pass

        frames = []

        class Socket:
            async def send(self, data):
                frames.append(json.loads(data))

        bus = SimpleNamespace(
            turn_submission_lock=asyncio.Lock(),
            turn=1,
            durable_enabled=True,
            durable_inbox=Store(),
            agent_holder=Holder(),
        )
        conn = SimpleNamespace(human=None, tab_id="tab")
        first = {"client_id": "first", "blocks": [{"type": "text", "text": "one"}]}
        second = {"client_id": "second", "blocks": [{"type": "text", "text": "two"}]}
        await ws._accept_durable(Socket(), conn, Registry(), bus, first)
        bus.turn = 3
        await asyncio.wait_for(started.wait(), 1)
        assert records["first"][0]["unbound"] is True
        assert "bound_turn" not in records["first"][0]
        await asyncio.wait_for(ws._accept_durable(Socket(), conn, Registry(), bus, second), 1)
        assert frames[-1]["client_id"] == "second"
        assert frames[-1]["state"] == "accepted"
        assert records["first"][1] == "sent"

        async def intent(store, turn):
            return "intent"

        async def complete(*args, **kwargs):
            pass

        monkeypatch.setattr(ws, "_interrupt_intent", intent)
        monkeypatch.setattr(ws, "_complete_interrupt", complete)
        await asyncio.wait_for(
            ws._dispatch(
                Socket(),
                conn,
                Registry(),
                None,
                None,
                {"type": "interrupt"},
                bus.agent_holder.session,
                bus,
            ),
            1,
        )
        assert aborted.is_set() and not release.is_set()
        release.set()
        await asyncio.wait_for(bus.turn_inbox._task, 1)

    asyncio.run(run())


def test_steer_remains_unbound_if_run_ends_during_intent():
    async def run():
        recorded = []

        class Store:
            state = "pending"

            async def lookup(self, client_id):
                return (
                    {"client_id": client_id, "blocks": [{"type": "text", "text": "steer"}]},
                    self.state,
                )

            async def bind_unbound(self, client_id):
                recorded.append("unbound")
                return 1

            async def bind_turn(self, client_id, turn):
                raise AssertionError("a steer must not be assigned a run")

            async def sent(self, client_id):
                self.state = "sent"
                session._running = False
                await asyncio.sleep(0)

            async def outcome(self, client_id, kind, reason=None):
                self.state = kind.removeprefix("input_")
                return 2

        class Session:
            _running = True

            def agent_status(self):
                return ws.AGENT_READY

            def durable_input_ready(self):
                return True

            async def submit_durable_input(self, blocks, turn, before_send, *, on_written):
                actual, _ = await before_send()
                on_written()
                recorded.append(("send", actual))
                return "submitted", None

        class Holder:
            async def ensure(self, retry=False):
                return session

        class Registry:
            async def broadcast(self, frame):
                recorded.append(frame)

        session = Session()
        holder = Holder()
        holder.session = session
        bus = SimpleNamespace(
            turn=4, turn_submission_lock=asyncio.Lock(), durable_inbox=Store(), agent_holder=holder
        )

        def begin(blocks):
            bus.turn += 1
            return blocks

        bus.begin_turn = begin
        bus.mark_turn_submitted = lambda turn: None
        bus.abort_unsubmitted_turn = lambda turn: None
        ws._queue_durable(
            bus,
            Registry(),
            {"client_id": "x", "turn": 4, "blocks": [{"type": "text", "text": "steer"}]},
        )
        await asyncio.wait_for(bus.turn_inbox._task, 1)
        assert "unbound" in recorded
        assert ("send", 5) in recorded
        assert any(
            isinstance(item, dict) and item.get("event", {}).get("kind") == "input_unbound"
            for item in recorded
        )

    asyncio.run(run())


def test_start_closed_accepts_and_recovers_when_backend_cannot_be_created(served_dir):
    from conftest import create_toy_app

    from annealage_ember import sessions
    from annealage_ember import settings as settings_module
    from annealage_ember.session.inbox import Inbox

    config = settings_module.resolve(served_dir, flags={"backend": "omp"})
    sid = sessions.create_session(served_dir)
    attempts = []

    def unavailable(*args, **kwargs):
        attempts.append(True)
        raise RuntimeError("backend unavailable")

    app = create_toy_app(
        served_dir,
        session_id=sid,
        settings=config,
        build_session=unavailable,
        resume_session=unavailable,
        start_closed=True,
    )
    assert app.agent_bus.durable_enabled
    assert not attempts

    async def run():
        frames = []

        class Socket:
            async def send(self, data):
                frames.append(json.loads(data))

        conn = SimpleNamespace(human=None, tab_id="tab")
        frame = {"client_id": "offline", "blocks": [{"type": "text", "text": "keep me"}]}
        await ws._accept_durable(Socket(), conn, app.agent_registry, app.agent_bus, frame)
        assert frames[-1]["state"] == "accepted"
        task = app.agent_bus.turn_inbox._task
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        store = Inbox(app.agent_event_log, app.agent_bus.durable_inbox.pending_dir, sid)
        queued = await store.recover()
        assert [wire["client_id"] for wire in queued] == ["offline"]
        assert queued[0]["blocks"] == frame["blocks"]

    asyncio.run(run())


def test_interrupt_persists_restored_images(tmp_path):
    from annealage_ember.session.events import EventLog
    from annealage_ember.session.inbox import Inbox

    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        store = Inbox(log, tmp_path / "pending", "session")
        image = {"type": "image", "data": "YWJj", "mimeType": "image/png"}

        class Session:
            async def interrupt(self):
                return SimpleNamespace(
                    steering=(SimpleNamespace(text="queued", images=(image,)),),
                    follow_up=(SimpleNamespace(text="later", images=None),),
                    images_dropped=True,
                    truncated=True,
                )

        class Registry:
            async def touch(self, conn):
                pass

            async def broadcast(self, frame):
                pass

        class Socket:
            async def send(self, data):
                raise AssertionError("restored input is emitted as an event")

        bus = SimpleNamespace(durable_enabled=True, durable_inbox=store, turn=3)
        await ws._dispatch(
            Socket(),
            SimpleNamespace(),
            Registry(),
            None,
            None,
            {"type": "interrupt"},
            Session(),
            bus,
        )
        events = [wire for _, wire in log.replay(0).events]
        assert events[-2]["kind"] == "input_interrupt_intent"
        assert events[-1]["kind"] == "input_restored"
        assert events[-1]["turn"] == 3
        assert events[-1]["entries"] == [
            {"queue": "steering", "blocks": [{"type": "text", "text": "queued"}, image]},
            {"queue": "follow_up", "blocks": [{"type": "text", "text": "later"}]},
        ]
        assert events[-1]["images_dropped"] and events[-1]["truncated"]

    asyncio.run(run())


def test_unresolved_interrupt_flags_submitted_inputs_for_resend(tmp_path):
    from annealage_ember.session.base import UserTurn
    from annealage_ember.session.events import EventLog
    from annealage_ember.session.inbox import Inbox

    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        store = Inbox(log, tmp_path / "pending", "session")
        event = UserTurn(
            turn=4, client_id="original", blocks=[{"type": "text", "text": "may have run"}]
        )
        await store.accept(event)
        await store.bind_turn("original", 4)
        await store.sent("original")
        await store.outcome("original", "input_submitted")
        await ws._interrupt_intent(store, 4)
        bus = SimpleNamespace(durable_inbox=store)
        await ws._recover_interrupts(bus)
        assert bus._interrupt_uncertain == {"original"}
        wires = [wire for _, wire in log.replay(0).events]
        assert any(
            wire["kind"] == "input_interrupt_uncertain" and wire["client_id"] == "original"
            for wire in wires
        )
        assert wires[-1]["kind"] == "input_interrupt_complete"

    asyncio.run(run())


def test_unbound_submission_offers_resend_after_session_loss(tmp_path):
    from annealage_ember.session.base import UserTurn
    from annealage_ember.session.events import EventLog
    from annealage_ember.session.inbox import Inbox

    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        store = Inbox(log, tmp_path / "pending", "session")
        await store.accept(
            UserTurn(turn=2, client_id="steer", blocks=[{"type": "text", "text": "keep"}])
        )
        await store.bind_unbound("steer")
        await store.sent("steer")
        await store.outcome("steer", "input_submitted")
        bus = SimpleNamespace(durable_inbox=store)
        await ws._recover_interrupts(bus, session_lost=True)
        assert bus._resend_available == {"steer"}
        events = [wire for _, wire in log.replay(0).events]
        assert events[-1] == {
            "kind": "input_resend_available",
            "client_id": "steer",
            "reason": "session_lost",
        }

    asyncio.run(run())


def test_failed_acceptance_is_uncertain_and_reconciled_after_fsync_recovers(tmp_path, monkeypatch):
    from annealage_ember.session import inbox as inbox_module
    from annealage_ember.session.events import EventLog

    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        store = inbox_module.Inbox(log, tmp_path / "pending", "session")
        sync = inbox_module._sync_owned
        calls = []

        def flaky(fd, parent):
            if not calls:
                calls.append("failed")
                import os

                os.close(fd)
                raise OSError("temporary storage failure")
            return sync(fd, parent)

        monkeypatch.setattr(inbox_module, "_sync_owned", flaky)
        monkeypatch.setattr(inbox_module, "_RECOVERY_INITIAL_DELAY", 0)
        queued, frames = [], []
        monkeypatch.setattr(ws, "_queue_durable", lambda bus, registry, wire: queued.append(wire))

        class Socket:
            async def send(self, data):
                frames.append(json.loads(data))

        bus = SimpleNamespace(
            turn_submission_lock=asyncio.Lock(),
            turn=0,
            agent_holder=SimpleNamespace(session=None, _cancelled=False),
            durable_inbox=store,
        )
        conn = SimpleNamespace(human=None, tab_id="tab")
        await ws._accept_durable(
            Socket(),
            conn,
            SimpleNamespace(),
            bus,
            {"client_id": "id", "blocks": [{"type": "text", "text": "saved"}]},
        )
        assert frames[-1]["state"] == "acceptance_uncertain"
        await asyncio.wait_for(bus._accept_reconcile_task, 1)
        assert [wire["client_id"] for wire in queued] == ["id"]
        assert not log.durable_pending
        await store.close()

    asyncio.run(run())


def test_reconnect_restarts_exhausted_storage_recovery(tmp_path, monkeypatch):
    from annealage_ember.session import inbox as inbox_module
    from annealage_ember.session.base import UserTurn
    from annealage_ember.session.events import EventLog

    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        store = inbox_module.Inbox(log, tmp_path / "pending", "session")
        sync = inbox_module._sync_owned
        broken = [True]

        def flaky(fd, parent):
            if broken[0]:
                import os

                os.close(fd)
                raise OSError("storage unavailable")
            return sync(fd, parent)

        monkeypatch.setattr(inbox_module, "_sync_owned", flaky)
        monkeypatch.setattr(inbox_module, "_RECOVERY_INITIAL_DELAY", 0)
        monkeypatch.setattr(inbox_module, "_RECOVERY_ATTEMPTS", 1)
        import pytest

        with pytest.raises(OSError):
            await store.accept(
                UserTurn(turn=1, client_id="id", blocks=[{"type": "text", "text": "saved"}])
            )
        await asyncio.wait_for(store._recovery_task, 1)
        assert log.durable_pending
        broken[0] = False
        store.resume_recovery()
        await asyncio.wait_for(log.await_publication_recovery(), 1)
        assert not log.durable_pending
        await store.close()

    asyncio.run(run())


def test_failed_turn_binding_rolls_back_before_retry(monkeypatch):
    monkeypatch.setattr(ws.turn_inbox, "POLL_SECONDS", 0)

    async def run():
        turns = []

        class Store:
            state = "pending"
            attempts = 0

            async def lookup(self, client_id):
                return (
                    {"client_id": client_id, "blocks": [{"type": "text", "text": "hello"}]},
                    self.state,
                )

            async def bind_turn(self, client_id, turn):
                self.attempts += 1
                turns.append(("bind", turn))
                if self.attempts == 1:
                    raise OSError("temporary fsync failure")
                return 1

            async def sent(self, client_id):
                self.state = "sent"

            async def outcome(self, client_id, kind, reason=None):
                self.state = kind.removeprefix("input_")
                return 2

        class Session:
            _running = False

            def agent_status(self):
                return ws.AGENT_READY

            def durable_input_ready(self):
                return True

            async def submit_durable_input(self, blocks, turn, before_send, *, on_written):
                actual, _ = await before_send()
                on_written()
                turns.append(("sent", actual))
                return "submitted", None

        session = Session()

        class Holder:
            _stopped = False

            async def ensure(self, retry=False):
                return session

        holder = Holder()
        holder.session = session

        class Registry:
            async def broadcast(self, frame):
                pass

        bus = SimpleNamespace(
            turn=4, turn_submission_lock=asyncio.Lock(), durable_inbox=Store(), agent_holder=holder
        )

        def begin(blocks):
            bus.turn += 1
            return blocks

        def abort(turn):
            turns.append(("rollback", turn))
            assert bus.turn == turn
            bus.turn -= 1

        bus.begin_turn = begin
        bus.abort_unsubmitted_turn = abort
        bus.mark_turn_submitted = lambda turn: None
        ws._queue_durable(
            bus,
            Registry(),
            {"client_id": "x", "turn": 5, "blocks": [{"type": "text", "text": "hello"}]},
        )
        await asyncio.wait_for(bus.turn_inbox._task, 1)
        assert turns == [("bind", 5), ("rollback", 5), ("bind", 5), ("sent", 5)]
        assert bus.turn == 5

    asyncio.run(run())


def test_stop_withdraws_uncertain_acceptance_before_reconciliation(tmp_path, monkeypatch):
    from annealage_ember.session.base import UserTurn
    from annealage_ember.session.events import EventLog
    from annealage_ember.session.inbox import Inbox

    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        store = Inbox(log, tmp_path / "pending", "session")
        await store.accept(
            UserTurn(turn=1, client_id="uncertain", blocks=[{"type": "text", "text": "do not run"}])
        )
        queued = []
        monkeypatch.setattr(ws, "_queue_durable", lambda *args: queued.append(args))

        class Registry:
            async def broadcast(self, frame):
                pass

        bus = SimpleNamespace(
            durable_inbox=store,
            turn_submission_lock=asyncio.Lock(),
            _uncertain_accepts={"uncertain"},
            _durable_stopping=True,
        )
        await ws.withdraw_durable(bus, Registry())
        bus._durable_stopping = False
        await ws._reconcile_failed_accept(bus, Registry())
        assert not queued
        assert (await store.lookup("uncertain"))[1] == "withdrawn"
        assert await Inbox(log, tmp_path / "pending", "session").recover() == []
        await store.close()

    asyncio.run(run())


def test_stop_failure_keeps_uncertain_input_fenced():
    import pytest

    async def run():
        class Store:
            async def lookup(self, client_id):
                return ({"client_id": client_id}, "pending")

            async def outcome(self, client_id, kind, reason):
                raise OSError("storage unavailable")

        bus = SimpleNamespace(
            durable_inbox=Store(),
            turn_submission_lock=asyncio.Lock(),
            _uncertain_accepts={"uncertain"},
            _durable_stopping=True,
        )
        with pytest.raises(OSError, match="storage unavailable"):
            await ws.withdraw_durable(bus, None)
        assert bus._durable_stopping
        assert bus._uncertain_accepts == {"uncertain"}

    asyncio.run(run())


def test_reconciliation_keeps_absent_input_uncertain():
    async def run():
        class Log:
            async def await_publication_recovery(self):
                pass

        class Store:
            log = Log()

            async def lookup(self, client_id):
                return None

        frames = []

        class Registry:
            async def broadcast(self, frame):
                frames.append(frame)

        bus = SimpleNamespace(
            durable_inbox=Store(),
            turn_submission_lock=asyncio.Lock(),
            _uncertain_accepts={"missing"},
        )
        await ws._reconcile_failed_accept(bus, Registry())
        assert frames[0]["client_id"] == "missing"
        assert frames[0]["state"] == "acceptance_uncertain"
        assert not bus._uncertain_accepts

    asyncio.run(run())


def test_durable_queue_waits_for_gates_and_interrupt_barrier(monkeypatch):
    monkeypatch.setattr(ws.turn_inbox, "POLL_SECONDS", 0.001)

    async def run():
        sent, stop_release = asyncio.Event(), asyncio.Event()

        class Store:
            state = "pending"

            async def lookup(self, client_id):
                return ({"client_id": client_id}, self.state)

            async def bind_unbound(self, client_id):
                return 1

            async def sent(self, client_id):
                self.state = "sent"

            async def outcome(self, client_id, kind, reason=None):
                self.state = "submitted"
                return 2

        class Session:
            _running = True
            blocked = True

            def agent_status(self):
                return ws.AGENT_READY

            def durable_input_ready(self):
                return True

            def turn_refusal(self):
                return "model profile could not be applied" if self.blocked else None

            async def submit_durable_input(self, blocks, turn, before_send, *, on_written):
                await before_send()
                on_written()
                sent.set()
                return "submitted", None

        session = Session()

        class Holder:
            async def ensure(self, retry=False):
                return session

        holder = Holder()
        holder.session = session

        class Registry:
            async def broadcast(self, frame):
                pass

        bus = SimpleNamespace(
            turn=1,
            turn_submission_lock=asyncio.Lock(),
            durable_inbox=Store(),
            agent_holder=holder,
            manual_turn_refusal=lambda: "continuation active" if manual[0] else None,
        )
        manual = [True]

        async def stop():
            await stop_release.wait()

        barrier = ws.turn_inbox.chain_stop(bus, stop())
        ws._queue_durable(
            bus,
            Registry(),
            {"client_id": "id", "turn": 1, "blocks": [{"type": "text", "text": "hello"}]},
        )
        await asyncio.sleep(0.01)
        assert not sent.is_set()
        manual[0] = False
        await asyncio.sleep(0.01)
        assert not sent.is_set()
        session.blocked = False
        await asyncio.sleep(0.01)
        assert not sent.is_set()
        stop_release.set()
        await asyncio.wait_for(barrier, 1)
        await asyncio.wait_for(sent.wait(), 1)
        await asyncio.wait_for(bus.turn_inbox._task, 1)

    asyncio.run(run())


def test_input_status_keeps_absence_uncertain_after_storage_recovery():
    async def run():
        ready = asyncio.Event()
        frames = []

        class Log:
            async def await_publication_recovery(self):
                await ready.wait()

        class Store:
            log = Log()

            def resume_recovery(self):
                pass

            async def status(self, client_id):
                return None

        class Socket:
            async def send(self, data):
                frames.append(json.loads(data))

        bus = SimpleNamespace(
            durable_enabled=True, durable_inbox=Store(), turn_submission_lock=asyncio.Lock()
        )
        admission = asyncio.get_running_loop().create_future()
        bus._input_admissions = {"missing": {admission}}
        task = asyncio.create_task(
            ws._dispatch(
                Socket(),
                SimpleNamespace(),
                None,
                None,
                None,
                {"type": "input_status", "client_id": "missing"},
                None,
                bus,
            )
        )
        await asyncio.sleep(0)
        assert frames == []
        ready.set()
        await asyncio.sleep(0)
        assert frames == []
        bus._input_admissions.clear()
        admission.set_result(None)
        await asyncio.wait_for(task, 1)
        assert frames[0]["client_id"] == "missing"
        assert frames[0]["state"] == "acceptance_uncertain"

    asyncio.run(run())


def test_uncertain_interrupt_covers_sent_input_before_delayed_rpc_outcome(tmp_path):
    from annealage_ember.session.base import UserTurn
    from annealage_ember.session.events import EventLog
    from annealage_ember.session.inbox import Inbox

    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        store = Inbox(log, tmp_path / "pending", "session")
        await store.accept(
            UserTurn(turn=1, client_id="steer", blocks=[{"type": "text", "text": "may run"}])
        )
        await store.bind_unbound("steer")
        await store.sent("steer")
        await ws._interrupt_intent(store, 1)
        bus = SimpleNamespace(
            durable_enabled=True, durable_inbox=store, turn_submission_lock=asyncio.Lock()
        )
        await ws._recover_interrupts(bus)
        assert bus._interrupt_uncertain == {"steer"}
        await store.outcome("steer", "input_submitted")
        frames = []

        class Socket:
            async def send(self, data):
                frames.append(json.loads(data))

        await ws._dispatch(
            Socket(),
            SimpleNamespace(),
            None,
            None,
            None,
            {"type": "input_status", "client_id": "steer"},
            None,
            bus,
        )
        assert frames[0]["state"] == "submitted"
        assert frames[0]["unbound"]
        assert frames[0]["interrupt_uncertain"]
        await store.close()

    asyncio.run(run())


def test_status_does_not_claim_absence_before_old_socket_turn_arrives():
    async def run():
        class Log:
            async def await_publication_recovery(self):
                pass

        class Store:
            log = Log()
            entry = None

            def resume_recovery(self):
                pass

            async def status(self, client_id):
                return self.entry

        class Socket:
            def __init__(self):
                self.frames = []

            async def send(self, data):
                self.frames.append(json.loads(data))

        store, sock = Store(), Socket()
        bus = SimpleNamespace(
            durable_enabled=True, durable_inbox=store, turn_submission_lock=asyncio.Lock()
        )
        frame = {"type": "input_status", "client_id": "old-socket-input"}
        await ws._dispatch(sock, SimpleNamespace(), None, None, None, frame, None, bus)
        assert sock.frames[-1]["state"] == "acceptance_uncertain"
        original = {
            "turn": 1,
            "client_id": "old-socket-input",
            "blocks": [{"type": "text", "text": "delayed"}],
        }
        store.entry = (original, "pending", None, False, None, 1)
        await ws._dispatch(sock, SimpleNamespace(), None, None, None, frame, None, bus)
        assert sock.frames[-1]["state"] == "accepted"
        assert sock.frames[-1]["blocks"] == original["blocks"]

    asyncio.run(run())


def test_interrupt_uncertain_sent_input_can_be_explicitly_resent(monkeypatch):
    async def run():
        original = {
            "client_id": "old",
            "turn": 1,
            "blocks": [{"type": "text", "text": "may already have run"}],
        }

        class Store:
            async def lookup(self, client_id):
                return original, "sent"

        seen = []

        async def accept(socket, conn, registry, bus, frame):
            seen.append(frame)

        monkeypatch.setattr(ws, "_accept_durable", accept)

        class Socket:
            async def send(self, data):
                raise AssertionError("an eligible resend must not be refused")

        bus = SimpleNamespace(
            durable_enabled=True,
            durable_inbox=Store(),
            turn_submission_lock=asyncio.Lock(),
            _interrupt_uncertain={"old"},
        )
        await ws._dispatch(
            Socket(),
            SimpleNamespace(),
            None,
            None,
            None,
            {"type": "resend", "client_id": "old", "new_client_id": "new"},
            None,
            bus,
        )
        assert seen == [{"type": "turn", "client_id": "new", "blocks": original["blocks"]}]
        assert (await bus.durable_inbox.lookup("old"))[1] == "sent"

    asyncio.run(run())


def test_same_origin_same_url_different_local_projects_have_distinct_draft_scopes(tmp_path):
    # Both servers can occupy the same localhost origin and URL path at different
    # times. Their underlying served projects, not the URL, determine scope.
    project_a, project_b = tmp_path / "project-a", tmp_path / "project-b"
    project_a.mkdir()
    project_b.mkdir()
    human = SimpleNamespace(login=None, principal_id=None, workspace_id=None, project_id=None)
    principal_a, identity_a = ws._durable_identity(human, project_a)
    principal_b, identity_b = ws._durable_identity(human, project_b)
    assert principal_a == principal_b
    assert identity_a != identity_b
    assert identity_a == ws._durable_identity(human, project_a / ".")[1]
    assert str(project_a) not in identity_a


def test_hosted_project_scope_survives_mount_changes_but_not_project_changes(tmp_path):
    human = SimpleNamespace(
        login=None,
        principal_id="subject",
        workspace_id="workspace",
        project_id="project-a",
        name=None,
    )
    principal, identity = ws._durable_identity(human, tmp_path / "mount-one")
    assert (principal, identity) == ws._durable_identity(human, tmp_path / "mount-two")
    human.project_id = "project-b"
    assert identity != ws._durable_identity(human, tmp_path / "mount-one")[1]
