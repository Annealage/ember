import asyncio
import threading

import pytest

from annealage_ember.session import inbox as storage
from annealage_ember.session.base import UserTurn
from annealage_ember.session.events import EventLog, read_records


def setup_store(tmp_path, session="one"):
    directory = tmp_path / session
    directory.mkdir(exist_ok=True)
    log = EventLog(str(directory / "events.jsonl"))
    return log, storage.Inbox(log, tmp_path / ".loom" / "pending", session)


def turn(name, number=1):
    return UserTurn(turn=number, blocks=[{"type": "text", "text": name}], client_id=name)


@pytest.mark.asyncio
async def test_ack_intent_outcome_order_and_off_loop_fsync(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    main = threading.get_ident()
    operations = []
    sync = storage.os.fsync
    remove = storage._marker_remove

    def fsync(fd):
        operations.append(("fsync", threading.get_ident()))
        return sync(fd)

    def unlink(path):
        operations.append(("unlink", threading.get_ident()))
        return remove(path)

    monkeypatch.setattr(storage.os, "fsync", fsync)
    monkeypatch.setattr(storage, "_marker_remove", unlink)
    seq, created, should_queue = await inbox.accept(turn("first"))
    assert created and should_queue and seq == 1
    assert inbox._marker("first").exists()
    assert operations and all(tid != main for _, tid in operations)
    assert (await inbox.accept(turn("first"))) == (seq, False, True)
    await inbox.sent("first")
    operations.clear()
    await inbox.outcome("first", "input_submitted")
    assert operations[0][0] == "fsync"
    assert [op for op, _ in operations].index("unlink") > 0
    assert not inbox._marker("first").exists()
    assert [r["event"]["kind"] for r in read_records(log._path)] == [
        "user_turn",
        "input_sent",
        "input_submitted",
    ]
    log.close()


@pytest.mark.asyncio
async def test_receipt_reads_synced_input_and_matching_terminal(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("first"))
    await inbox.bind_turn("first", 1)
    await inbox.sent("first")
    await inbox.outcome("first", "input_submitted")
    await inbox.accept(turn("other", 2))
    end = log.append(storage._WireEvent({"kind": "turn_end", "turn": 1, "stop_reason": "end"}))
    receipt = await inbox.receipt("first", terminal_seq=end)
    assert receipt["session_id"] == "one"
    assert [record["event"]["kind"] for record in receipt["records"]] == [
        "user_turn",
        "input_turn",
        "input_sent",
        "input_submitted",
        "turn_end",
    ]
    assert [record["seq"] for record in receipt["records"]] == [1, 2, 3, 4, end]
    with pytest.raises(ValueError, match="terminal event"):
        await inbox.receipt("other", terminal_seq=end)
    with pytest.raises(ValueError, match="exactly one"):
        await inbox.receipt("missing")

    def fail(*args):
        raise OSError("disk failure")

    monkeypatch.setattr(storage, "_sync_log", fail)
    with pytest.raises(OSError, match="disk failure"):
        await inbox.receipt("first")
    log.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pending", "sent", "delivery_uncertain", "submitted"])
async def test_suppressed_input_never_replays_after_restart(tmp_path, state):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("first"))
    if state != "pending":
        await inbox.sent("first")
    if state in ("delivery_uncertain", "submitted"):
        await inbox.outcome("first", "input_" + state)
    seq = await inbox.suppress_replay("first", "decision_1")
    assert await inbox.suppress_replay("first", "decision_1") == seq
    with pytest.raises(ValueError, match="different resolution"):
        await inbox.suppress_replay("first", "decision_2")
    log.close()

    log, inbox = setup_store(tmp_path)
    assert await inbox.recover() == []
    event, current = await inbox.lookup("first")
    assert current == "replay_suppressed"
    assert event["blocks"] == [{"type": "text", "text": "first"}]
    receipt = await inbox.receipt("first")
    assert receipt["records"][-1]["event"] == {
        "kind": "input_replay_suppressed",
        "client_id": "first",
        "decision_ref": "decision_1",
        "prior_state": state,
    }
    with pytest.raises(ValueError):
        await inbox.sent("first")
    log.close()


@pytest.mark.asyncio
async def test_suppression_sync_failure_keeps_marker_until_recovery(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("first"))
    sync = storage._sync_log
    calls = 0

    def fail(*args):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise OSError("disk failure")
        return sync(*args)

    monkeypatch.setattr(storage, "_sync_log", fail)
    with pytest.raises(OSError, match="disk failure"):
        await inbox.suppress_replay("first", "decision_1")
    assert inbox._marker("first").exists()
    with pytest.raises(OSError, match="disk failure"):
        await inbox.recover()
    monkeypatch.setattr(storage, "_sync_log", sync)
    assert await inbox.recover() == []
    assert not inbox._marker("first").exists()
    log.close()


@pytest.mark.asyncio
async def test_suppression_survives_unlink_failure(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("first"))
    remove = storage._marker_remove

    def fail(path):
        raise OSError("unlink failed")

    monkeypatch.setattr(storage, "_marker_remove", fail)
    with pytest.raises(OSError, match="unlink failed"):
        await inbox.suppress_replay("first", "decision_1")
    assert inbox._marker("first").exists()
    log.close()
    monkeypatch.setattr(storage, "_marker_remove", remove)
    log, inbox = setup_store(tmp_path)
    assert await inbox.recover() == []
    assert not inbox._marker("first").exists()
    assert (await inbox.lookup("first"))[1] == "replay_suppressed"
    log.close()


@pytest.mark.asyncio
async def test_recovery_crash_windows_and_queue_order(tmp_path):
    log, inbox = setup_store(tmp_path)
    await storage._worker(storage._marker_create, inbox._marker("orphan"), "one", "orphan")
    await inbox.accept(turn("one", 1))
    await inbox.accept(turn("two", 2))
    await inbox.accept(turn("sent", 3))
    await inbox.sent("sent")
    await inbox.accept(turn("done", 4))
    await inbox.sent("done")
    # Crash after outcome append/fsync but before marker removal.
    log.append(storage._WireEvent({"kind": "input_submitted", "client_id": "done"}))
    await inbox._sync()
    log.close()

    log, inbox = setup_store(tmp_path)
    queued = await inbox.recover()
    assert [item["client_id"] for item in queued] == ["one", "two"]
    assert await inbox.lookup("sent") == (
        next(r["event"] for r in read_records(log._path) if r["event"].get("client_id") == "sent"),
        "delivery_uncertain",
    )
    assert not inbox._marker("sent").exists()
    assert not inbox._marker("done").exists()
    assert not inbox._marker("orphan").exists()
    assert [item["client_id"] for item in await inbox.recover()] == ["one", "two"]
    with pytest.raises(ValueError):
        await inbox.sent("sent")
    log.close()


@pytest.mark.asyncio
async def test_fsync_failure_does_not_remove_outcome_marker(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("x"))
    await inbox.sent("x")
    original = storage._sync_log

    def fail(*args):
        raise OSError("disk failure")

    monkeypatch.setattr(storage, "_sync_log", fail)
    with pytest.raises(OSError):
        await inbox.outcome("x", "input_submitted")
    assert inbox._marker("x").exists()
    with pytest.raises(OSError):
        await inbox.recover()
    assert inbox._marker("x").exists()
    monkeypatch.setattr(storage, "_sync_log", original)
    assert await inbox.recover() == []
    assert not inbox._marker("x").exists()
    log.close()


@pytest.mark.asyncio
async def test_session_scoping_and_unsafe_ids(tmp_path):
    a, first = setup_store(tmp_path, "one")
    b, second = setup_store(tmp_path, "two")
    await first.accept(turn("same"))
    await second.accept(turn("same"))
    await first.sent("same")
    assert await first.recover() == []
    assert [x["client_id"] for x in await second.recover()] == ["same"]
    assert second._marker("same").exists()
    for name in ("../x", ".", "a/b", "", "a" * 65):
        with pytest.raises(ValueError):
            await first.accept(turn(name))
    a.close()
    b.close()


@pytest.mark.asyncio
async def test_torn_tail_is_truncated_before_new_append(tmp_path):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("one"))
    path = log._path
    log.close()
    with open(path, "ab") as file:
        file.write(b'{"seq":2,"event":')
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("two", 2))
    assert [r["event"]["client_id"] for r in read_records(path)] == ["one", "two"]
    assert [r["seq"] for r in read_records(path)] == [1, 2]
    log.close()


@pytest.mark.asyncio
async def test_failed_accept_and_send_barriers_do_not_authorize_delivery(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    sync = storage._sync_log

    def fail(*args):
        raise OSError("fsync failed")

    monkeypatch.setattr(storage, "_sync_log", fail)
    with pytest.raises(OSError):
        await inbox.accept(turn("accept"))
    assert inbox._marker("accept").exists()
    monkeypatch.setattr(storage, "_sync_log", sync)
    # A retry must establish durability before returning a duplicate ack.
    assert await inbox.accept(turn("accept")) == (1, False, True)
    monkeypatch.setattr(storage, "_sync_log", fail)
    with pytest.raises(OSError):
        await inbox.sent("accept")
    assert inbox._marker("accept").exists()
    monkeypatch.setattr(storage, "_sync_log", sync)
    # Even though the caller never sent the RPC, a durable intent is
    # deliberately treated conservatively after a failure/restart.
    assert await inbox.recover() == []
    assert (await inbox.lookup("accept"))[1] == "delivery_uncertain"
    log.close()


@pytest.mark.asyncio
async def test_unreadable_log_never_discards_marker(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("pending"))

    def fail(path, size):
        raise PermissionError("unreadable")

    monkeypatch.setattr(storage, "_read_log", fail)
    with pytest.raises(PermissionError):
        await inbox.recover()
    assert inbox._marker("pending").exists()
    log.close()


@pytest.mark.asyncio
async def test_retry_orphan_marker_and_pre_send_refusal(tmp_path):
    log, inbox = setup_store(tmp_path)
    await storage._worker(storage._marker_create, inbox._marker("x"), "one", "x")
    assert await inbox.accept(turn("x")) == (1, True, True)
    await inbox.outcome("x", "input_failed", "context refused")
    assert not inbox._marker("x").exists()
    assert (await inbox.lookup("x"))[1] == "failed"
    assert await inbox.accept(turn("x")) == (1, False, False)
    assert await inbox.recover() == []
    log.close()


def test_failed_usage_append_cannot_be_deduplicated_as_success(tmp_path, monkeypatch):
    log = EventLog(str(tmp_path / "events.jsonl"))
    real_write = storage.os.write

    def fail(fd, data):
        if fd == log._fd:
            raise OSError("write failed")
        return real_write(fd, data)

    monkeypatch.setattr(storage.os, "write", fail)
    event = storage._WireEvent({"kind": "request_usage", "event_id": "usage"})
    with pytest.raises(OSError):
        log.append(event)
    with pytest.raises(OSError):
        log.append(event)
    assert log.current_seq == 0
    log.close()


@pytest.mark.asyncio
async def test_reset_does_not_discard_acknowledged_inputs(tmp_path):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("queued"))
    await inbox.accept(turn("sent", 2))
    await inbox.sent("sent")
    log.append(storage._WireEvent({"kind": "session_reset"}))
    log.close()
    log, inbox = setup_store(tmp_path)
    queued = await inbox.recover()
    assert [item["client_id"] for item in queued] == ["queued"]
    assert inbox._marker("queued").exists()
    assert (await inbox.lookup("sent"))[1] == "delivery_uncertain"
    assert not inbox._marker("sent").exists()
    assert await inbox.accept(turn("queued")) == (1, False, True)
    log.close()


@pytest.mark.asyncio
async def test_reader_uses_complete_snapshot_during_concurrent_append(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("queued"))
    entered, release = threading.Event(), threading.Event()
    original = storage._read_log

    def paused_read(path, size):
        entered.set()
        assert release.wait(5)
        return original(path, size)

    monkeypatch.setattr(storage, "_read_log", paused_read)
    lookup = asyncio.create_task(inbox._records())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        log.append(storage._WireEvent({"kind": "unrelated"}))
        # Simulate a later append currently partway through os.write. The
        # captured boundary must not include this incomplete record.
        storage.os.write(log._fd, b'{"seq":3,"event":')
    finally:
        release.set()
    assert [record["event"]["kind"] for record in await lookup] == ["user_turn"]
    log.close()


@pytest.mark.asyncio
async def test_terminal_retry_settles_failed_fsync_and_reuses_event(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("x"))
    await inbox.sent("x")
    original = storage._sync_log

    def fail(*args):
        raise OSError("fsync failed")

    monkeypatch.setattr(storage, "_sync_log", fail)
    with pytest.raises(OSError):
        await inbox.outcome("x", "input_submitted")
    assert inbox._marker("x").exists()
    monkeypatch.setattr(storage, "_sync_log", original)
    seq = await inbox.outcome("x", "input_submitted")
    assert seq == 3
    assert not inbox._marker("x").exists()
    assert await inbox.settle("x") == (seq, {"kind": "input_submitted", "client_id": "x"})
    assert len(list(read_records(log._path))) == 3
    log.close()


@pytest.mark.asyncio
async def test_cancelled_outcome_barrier_can_be_settled(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("x"))
    await inbox.sent("x")
    original = storage._sync_log
    entered, release = threading.Event(), threading.Event()

    def paused_sync(*args):
        entered.set()
        assert release.wait(5)
        original(*args)

    monkeypatch.setattr(storage, "_sync_log", paused_sync)
    task = asyncio.create_task(inbox.outcome("x", "input_submitted"))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert inbox._marker("x").exists()
    monkeypatch.setattr(storage, "_sync_log", original)
    assert await inbox.settle("x") == (3, {"kind": "input_submitted", "client_id": "x"})
    assert not inbox._marker("x").exists()
    log.close()


@pytest.mark.asyncio
async def test_resend_submission_requires_interruption_of_its_own_turn(tmp_path):
    log, inbox = setup_store(tmp_path)
    other_log, other = setup_store(tmp_path, "two")
    await inbox.accept(turn("x", 1))
    assert not await inbox.submission_interrupted("x")
    await inbox.sent("x")
    await inbox.outcome("x", "input_submitted")
    log.append(storage._WireEvent({"kind": "turn_end", "turn": 2, "stop_reason": "interrupted"}))
    assert not await inbox.submission_interrupted("x")
    log.append(storage._WireEvent({"kind": "turn_end", "turn": 1, "stop_reason": "interrupted"}))
    assert await inbox.submission_interrupted("x")
    assert not await other.submission_interrupted("x")
    await inbox.accept(turn("normal", 3))
    await inbox.sent("normal")
    await inbox.outcome("normal", "input_submitted")
    log.append(storage._WireEvent({"kind": "turn_end", "turn": 3, "stop_reason": "end_turn"}))
    log.append(storage._WireEvent({"kind": "turn_end", "turn": 3, "stop_reason": "interrupted"}))
    assert not await inbox.submission_interrupted("normal")
    await inbox.accept(turn("reset", 4))
    await inbox.sent("reset")
    await inbox.outcome("reset", "input_submitted")
    log.append(storage._WireEvent({"kind": "session_reset"}))
    log.append(storage._WireEvent({"kind": "turn_end", "turn": 4, "stop_reason": "interrupted"}))
    assert not await inbox.submission_interrupted("reset")
    log.close()
    other_log.close()


@pytest.mark.asyncio
async def test_restored_content_is_durable_and_replayed_without_correlation(tmp_path):
    log, inbox = setup_store(tmp_path)
    blocks = [
        {"type": "text", "text": "restore this"},
        {"type": "image_path", "path": "uploads/diagram.png"},
    ]
    seq = await inbox.record_restored(blocks)
    log.close()
    log, _ = setup_store(tmp_path)
    restored = [
        (n, event) for n, event in log.replay(None).events if event.get("kind") == "input_restored"
    ]
    assert restored == [(seq, {"kind": "input_restored", "blocks": blocks})]
    log.close()


@pytest.mark.asyncio
async def test_pending_input_binds_actual_turn_before_intent_and_replay(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("queued", 1))
    log.append(storage._WireEvent({"kind": "session_reset"}))
    sync = storage._sync_log

    def fail(*args):
        raise OSError("fsync failed")

    monkeypatch.setattr(storage, "_sync_log", fail)
    with pytest.raises(OSError):
        await inbox.bind_turn("queued", 8)
    monkeypatch.setattr(storage, "_sync_log", sync)
    assert await inbox.bind_turn("queued", 8) == 3
    await inbox.sent("queued")
    await inbox.outcome("queued", "input_submitted")
    log.append(storage._WireEvent({"kind": "turn_end", "turn": 1, "stop_reason": "end_turn"}))
    log.append(storage._WireEvent({"kind": "turn_end", "turn": 8, "stop_reason": "interrupted"}))
    assert await inbox.submission_interrupted("queued")
    with pytest.raises(ValueError):
        await inbox.bind_turn("queued", 9)
    log.close()
    log, inbox = setup_store(tmp_path)
    assert await inbox.submission_interrupted("queued")
    assert any(
        event == {"kind": "input_turn", "client_id": "queued", "turn": 8}
        for _, event in log.replay(None).events
    )
    log.close()


@pytest.mark.asyncio
async def test_publication_and_replay_fenced_during_concurrent_append(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    observed = []
    log.publication_observers.append(lambda seq, wire, gate: observed.append((seq, wire, gate)))
    original = storage._sync_log
    entered, release = threading.Event(), threading.Event()

    def paused_sync(*args):
        entered.set()
        assert release.wait(5)
        original(*args)

    monkeypatch.setattr(storage, "_sync_log", paused_sync)
    accepted = asyncio.create_task(inbox.accept(turn("x")))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        log.append(storage._WireEvent({"kind": "unrelated"}))
        assert [item[0] for item in observed] == [1, 2]
        assert not observed[0][2].done()
        assert observed[1][2] is None
        assert log.current_seq == 0
        assert log.replay(None).events == []
        assert log.replay(None).through == 0
        history = asyncio.create_task(log.history_async())
        await asyncio.sleep(0)
        assert not history.done()
    finally:
        release.set()
    await accepted
    assert await observed[0][2] is True
    assert [seq for seq, _ in log.replay(None).events] == [1, 2]
    await history
    log.close()


@pytest.mark.asyncio
async def test_failed_publication_gate_recovers_only_after_later_fsync(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    observed = []
    log.publication_observers.append(lambda seq, wire, gate: observed.append((seq, gate)))
    original = storage._sync_log

    def fail(*args):
        raise OSError("fsync failed")

    monkeypatch.setattr(storage, "_sync_log", fail)
    with pytest.raises(OSError):
        await inbox.accept(turn("x"))
    assert await observed[0][1] is False
    assert log.durable_pending and log.current_seq == 0
    recovery = asyncio.create_task(log.await_publication_recovery())
    await asyncio.sleep(0)
    assert not recovery.done()
    monkeypatch.setattr(storage, "_sync_log", original)
    assert await inbox.accept(turn("x")) == (1, False, True)
    await recovery
    assert not log.durable_pending and log.current_seq == 1
    log.close()


@pytest.mark.asyncio
async def test_failed_accept_barrier_recovers_without_browser_retry(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    original = storage._sync_log
    unavailable = [True]
    attempts = []
    monkeypatch.setattr(storage, "_RECOVERY_INITIAL_DELAY", 0.01)
    monkeypatch.setattr(storage, "_RECOVERY_MAX_DELAY", 0.02)

    def flaky(*args):
        attempts.append(1)
        if unavailable[0]:
            raise OSError("storage unavailable")
        original(*args)

    monkeypatch.setattr(storage, "_sync_log", flaky)
    with pytest.raises(OSError):
        await inbox.accept(turn("x"))
    browser = asyncio.create_task(log.await_publication_recovery())
    await asyncio.sleep(0.03)
    assert not browser.done()
    assert len(attempts) >= 2
    unavailable[0] = False
    await asyncio.wait_for(browser, 1)
    assert log.replay(None).events[0][1]["client_id"] == "x"
    assert [event["client_id"] for event in await inbox.recover()] == ["x"]
    log.close()


@pytest.mark.asyncio
async def test_recovery_attempts_stop_and_resume_on_reconnection(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    original = storage._sync_log
    unavailable = [True]
    monkeypatch.setattr(storage, "_RECOVERY_INITIAL_DELAY", 0.001)
    monkeypatch.setattr(storage, "_RECOVERY_MAX_DELAY", 0.001)
    monkeypatch.setattr(storage, "_RECOVERY_ATTEMPTS", 2)

    def flaky(*args):
        if unavailable[0]:
            raise OSError("storage unavailable")
        original(*args)

    monkeypatch.setattr(storage, "_sync_log", flaky)
    with pytest.raises(OSError):
        await inbox.accept(turn("x"))
    await inbox._recovery_task
    assert log.durable_pending
    assert inbox._recovery_task.done()
    unavailable[0] = False
    inbox.resume_recovery()
    await asyncio.wait_for(log.await_publication_recovery(), 1)
    await inbox.close()
    log.close()


@pytest.mark.asyncio
async def test_close_joins_recovery_and_fsync_owns_its_fd(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    original = storage._sync_log
    entered, release = threading.Event(), threading.Event()
    descriptors = []

    def paused(fd, parent):
        descriptors.append(fd)
        entered.set()
        assert release.wait(5)
        original(fd, parent)

    monkeypatch.setattr(storage, "_sync_log", paused)
    task = asyncio.create_task(inbox.accept(turn("x")))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        assert descriptors[0] != log._fd
        log.close()
    finally:
        release.set()
    with pytest.raises(OSError, match="closed during"):
        await task
    await inbox.close()
    assert inbox._recovery_task is None


@pytest.mark.asyncio
async def test_unbound_steer_does_not_infer_interruption_from_original_turn(tmp_path):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("steer", 1))
    seq = await inbox.bind_unbound("steer")
    assert await inbox.bind_unbound("steer") == seq
    await inbox.sent("steer")
    await inbox.outcome("steer", "input_submitted")
    log.append(storage._WireEvent({"kind": "turn_end", "turn": 1, "stop_reason": "interrupted"}))
    assert not await inbox.submission_interrupted("steer")
    assert any(
        event == {"kind": "input_unbound", "client_id": "steer"}
        for _, event in log.replay(None).events
    )
    await inbox.close()
    log.close()


@pytest.mark.asyncio
async def test_input_status_reports_durable_state_binding_and_reason(tmp_path):
    log, inbox = setup_store(tmp_path)
    assert await inbox.status("unknown") is None
    await inbox.accept(turn("x", 1))
    user, state, bound, present, reason, seq = await inbox.status("x")
    assert user["client_id"] == "x"
    assert (state, bound, present, reason, seq) == ("pending", 1, False, None, 1)
    assert await inbox.bind_unbound("x") == 2
    assert (await inbox.status("x"))[1:] == ("pending", None, True, None, 1)
    assert await inbox.sent("x") == 3
    assert (await inbox.status("x"))[1:] == ("sent", None, True, None, 3)
    assert await inbox.outcome("x", "input_failed", "refused") == 4
    assert (await inbox.status("x"))[1:] == ("failed", None, True, "refused", 4)
    await inbox.close()
    log.close()


@pytest.mark.asyncio
async def test_park_retains_marker_and_state_without_recovery_replay(tmp_path):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("parked"))
    await inbox.accept(turn("pending"))
    seq = await inbox.park("parked", "authorization unavailable")
    assert await inbox.park("parked", "authorization unavailable") == seq
    assert (await inbox.status("parked"))[1:] == (
        "parked",
        1,
        False,
        "authorization unavailable",
        seq,
    )
    with pytest.raises(ValueError, match="different reason"):
        await inbox.park("parked", "different")
    with pytest.raises(ValueError, match="not pending"):
        await inbox.sent("parked")
    assert [item["client_id"] for item in await inbox.recover()] == ["pending"]
    assert inbox._marker("parked").exists()
    await inbox.close()
    log.close()

    log, inbox = setup_store(tmp_path)
    assert [item["client_id"] for item in await inbox.recover()] == ["pending"]
    assert inbox._marker("parked").exists()
    assert (await inbox.status("parked"))[1:] == (
        "parked",
        1,
        False,
        "authorization unavailable",
        seq,
    )
    await inbox.close()
    log.close()


@pytest.mark.asyncio
async def test_park_retries_failed_durability_barrier(tmp_path, monkeypatch):
    log, inbox = setup_store(tmp_path)
    await inbox.accept(turn("pending"))
    sync = storage._sync_log

    def fail(*args):
        raise OSError("disk failure")

    monkeypatch.setattr(storage, "_sync_log", fail)
    with pytest.raises(OSError, match="disk failure"):
        await inbox.park("pending", "authorization unavailable")
    assert inbox._marker("pending").exists()
    with pytest.raises(OSError, match="disk failure"):
        await inbox.recover()
    monkeypatch.setattr(storage, "_sync_log", sync)
    seq = await inbox.park("pending", "authorization unavailable")
    assert (await inbox.status("pending"))[1:] == (
        "parked",
        1,
        False,
        "authorization unavailable",
        seq,
    )
    await inbox.close()
    log.close()
