"""Write-ahead pending inputs for one persistent conversation.

The event log is authoritative; marker files only discover work after a crash.
All methods are called on the event loop. Disk barriers run in worker threads,
while EventLog mutation and its observers remain on the event loop.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from pathlib import Path

_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_OUTCOMES = {
    "input_submitted",
    "input_local",
    "input_failed",
    "input_delivery_uncertain",
    "input_withdrawn",
}
_REPLAY_SUPPRESSED = "input_replay_suppressed"

_RECOVERY_INITIAL_DELAY = 0.25
_RECOVERY_MAX_DELAY = 5.0
_RECOVERY_ATTEMPTS = 8


def _validate_id(client_id):
    if not isinstance(client_id, str) or not _ID.fullmatch(client_id):
        raise ValueError("invalid client_id")


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _ensure_dir(path):
    if not path.exists():
        _ensure_dir(path.parent)
        try:
            path.mkdir()
        except FileExistsError:
            pass
        _sync_dir(path.parent)
    _sync_dir(path)


def _marker_create(path, session_id, client_id):
    _ensure_dir(path.parent)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # An earlier interrupted acceptance may have left this marker. Never
        # treat it as a new one until the log has been reconciled.
        raise ValueError("input marker already exists; recover first") from None
    try:
        data = json.dumps({"session_id": session_id, "client_id": client_id}).encode()
        view = memoryview(data)
        while view:
            n = os.write(fd, view)
            if n <= 0:
                raise OSError("short marker write")
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)
    _sync_dir(path.parent)


def _marker_remove(path):
    try:
        path.unlink()
    except FileNotFoundError:
        # An earlier unlink may have succeeded but its directory fsync failed.
        if not path.parent.exists():
            return
    _sync_dir(path.parent)


def _sync_log(fd, parent):
    os.fsync(fd)
    # EventLog may have just created the file. The file's directory entry is
    # part of the acknowledgement's durability, not just the file's data.
    _sync_dir(parent)


def _sync_owned(fd, parent):
    try:
        _sync_log(fd, parent)
    finally:
        os.close(fd)


def _read_log(path, size):
    """Read a committed byte prefix or fail closed; never infer absence on error."""
    records = []
    remaining = size
    with open(path, "rb") as f:
        while remaining:
            line = f.readline(remaining)
            if not line:
                raise OSError("event log shortened during read")
            remaining -= len(line)
            if not line.endswith(b"\n"):
                raise ValueError("incomplete event log record")
            record = json.loads(line)
            if (
                not isinstance(record, dict)
                or type(record.get("seq")) is not int
                or not isinstance(record.get("event"), dict)
            ):
                raise ValueError("invalid event log record")
            records.append(record)
    return records


class _WireEvent:
    def __init__(self, wire):
        self.wire = wire

    def to_wire(self):
        return self.wire


async def _worker(fn, *args):
    # Do not release the inbox lock on cancellation while a disk operation is
    # still in flight: a second operation could otherwise overtake its fsync.
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        try:
            await task
        finally:
            raise


class Inbox:
    """A single session's pending inputs, backed by its existing EventLog."""

    def __init__(self, log, pending_dir, session_id):
        if log._fd is None or log._path is None:
            raise ValueError("durable inbox requires a persistent EventLog")
        if not isinstance(session_id, str) or not session_id:
            raise ValueError("session_id is required")
        self.log = log
        self.pending_dir = Path(pending_dir)
        self.session_id = session_id
        self._prefix = hashlib.sha256(session_id.encode()).hexdigest() + "-"
        self._lock = asyncio.Lock()
        self._inputs = None
        self._updates = []
        log.publication_observers.append(self._observe_append)
        self._recovery_task = None
        self._closed = False
        log.close_observers.append(self._on_log_close)

    def _marker(self, client_id):
        _validate_id(client_id)
        return self.pending_dir / (self._prefix + client_id)

    async def _sync(self):
        through = self.log._seq
        try:
            fd = os.dup(self.log._fd)
            await _worker(_sync_owned, fd, self.log._path.parent)
            if self._closed:
                raise OSError("event log closed during durability barrier")
        except BaseException:
            self.log.durable_result(through, False)
            self._start_barrier_recovery()
            raise
        self.log.durable_result(through, True)
        if self._recovery_task is not None and self._recovery_task is not asyncio.current_task():
            self._recovery_task.cancel()
            self._recovery_task = None

    def _start_barrier_recovery(self):
        if self._closed or not self.log.durable_pending:
            return
        if self._recovery_task is None or self._recovery_task.done():
            self._recovery_task = asyncio.create_task(self._recover_barrier())

    def resume_recovery(self):
        """Restart bounded storage recovery after a new connection."""
        self._start_barrier_recovery()

    def _on_log_close(self):
        self._closed = True
        if self._recovery_task is not None:
            self._recovery_task.cancel()

    async def close(self):
        """Stop and join background recovery before closing the event log."""
        self._on_log_close()
        task = self._recovery_task
        if task is not None and task is not asyncio.current_task():
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._recovery_task = None

    async def _recover_barrier(self):
        """Retry storage barriers, never backend sends, after transient failure."""
        delay = _RECOVERY_INITIAL_DELAY
        for _ in range(_RECOVERY_ATTEMPTS):
            if not self.log.durable_pending or self.log._fd is None or self._closed:
                return
            await asyncio.sleep(delay)
            async with self._lock:
                if not self.log.durable_pending or self.log._fd is None:
                    return
                try:
                    await self._sync()
                except OSError:
                    delay = min(delay * 2, _RECOVERY_MAX_DELAY)

    async def _records(self):
        # Only the event loop mutates the log. Capture its last complete write
        # boundary before yielding; concurrent appends cannot expose a torn
        # record to the worker or change this prefix.
        if self.log._append_failed:
            raise OSError("event log append failed; reopen to repair its tail")
        return await _worker(_read_log, self.log._path, self.log._file_size)

    @staticmethod
    def _apply(inputs, seq, event):
        kind = event.get("kind")
        client_id = event.get("client_id")
        if not isinstance(client_id, str):
            return
        if kind == "user_turn":
            inputs[client_id] = [seq, event, "pending", seq, event, event.get("turn"), None]
        elif client_id in inputs and kind == "input_turn":
            inputs[client_id][5:7] = [event.get("turn"), seq]
        elif client_id in inputs and kind == "input_unbound":
            inputs[client_id][5:7] = [None, seq]
        elif client_id in inputs and kind == "input_sent":
            inputs[client_id][2] = "sent"
            inputs[client_id][3:5] = [seq, event]
        elif client_id in inputs and (
            kind in _OUTCOMES or kind in (_REPLAY_SUPPRESSED, "input_parked")
        ):
            inputs[client_id][2] = kind.removeprefix("input_")
            inputs[client_id][3:5] = [seq, event]

    @classmethod
    def _index(cls, records):
        inputs = {}
        for record in records:
            cls._apply(inputs, record["seq"], record["event"])
        return inputs

    def _observe_append(self, seq, event, gate):
        if self._inputs is None:
            self._updates.append((seq, event))
        else:
            self._apply(self._inputs, seq, event)

    async def _get_index(self):
        if self.log._append_failed:
            raise OSError("event log append failed; reopen to repair its tail")
        if self._inputs is None:
            through = self.log._seq
            records = await self._records()
            inputs = self._index(records)
            for seq, event in self._updates:
                if seq > through:
                    self._apply(inputs, seq, event)
            self._updates.clear()
            self._inputs = inputs
        return self._inputs

    async def accept(self, event):
        wire = event.to_wire()
        client_id = wire.get("client_id")
        marker = self._marker(client_id)
        if wire.get("kind") != "user_turn":
            raise ValueError("expected user_turn")
        async with self._lock:
            inputs = await self._get_index()
            if client_id in inputs:
                # A prior fsync may have failed; do not acknowledge until a
                # subsequent barrier has actually succeeded.
                await self._sync()
                entry = inputs[client_id]
                return entry[0], False, entry[2] == "pending" and marker.is_file()
            # A marker with no record is an interrupted pre-append attempt.
            # Reconcile only after reading the complete authoritative log.
            await _worker(_marker_remove, marker)
            await _worker(_marker_create, marker, self.session_id, client_id)
            wire = dict(wire, delivery="pending")
            seq = self.log.append(event, wire_override=wire, durable=True)
            await self._sync()
            return seq, True, True

    async def park(self, client_id, reason):
        """Durably stop a pending input from automatic recovery, retaining its marker."""
        marker = self._marker(client_id)
        async with self._lock:
            entry = (await self._get_index()).get(client_id)
            if entry and entry[2] == "parked":
                if entry[4].get("reason") != reason:
                    raise ValueError("input is parked for a different reason")
                await self._sync()
                return entry[3]
            if not entry or entry[2] != "pending" or not marker.is_file():
                raise ValueError("input is not pending")
            seq = self.log.append(
                _WireEvent({"kind": "input_parked", "client_id": client_id, "reason": reason}),
                durable=True,
            )
            await self._sync()
            return seq

    async def bind_turn(self, client_id, turn):
        """Durably associate a still-pending input with its actual run."""
        marker = self._marker(client_id)
        if type(turn) is not int or turn < 0:
            raise ValueError("invalid turn")
        async with self._lock:
            entry = (await self._get_index()).get(client_id)
            if not entry or entry[2] != "pending" or not marker.is_file():
                raise ValueError("input is not pending")
            if entry[6] is not None and entry[5] == turn:
                await self._sync()
                return entry[6]
            event = {"kind": "input_turn", "client_id": client_id, "turn": turn}
            seq = self.log.append(_WireEvent(event), durable=True)
            await self._sync()
            return seq

    async def bind_unbound(self, client_id):
        """Record a submitted steer without assigning it to a guessed run."""
        marker = self._marker(client_id)
        async with self._lock:
            entry = (await self._get_index()).get(client_id)
            if not entry or entry[2] != "pending" or not marker.is_file():
                raise ValueError("input is not pending")
            if entry[6] is not None and entry[5] is None:
                await self._sync()
                return entry[6]
            event = {"kind": "input_unbound", "client_id": client_id}
            seq = self.log.append(_WireEvent(event), durable=True)
            await self._sync()
            return seq

    async def sent(self, client_id):
        marker = self._marker(client_id)
        async with self._lock:
            entry = (await self._get_index()).get(client_id)
            if not entry or entry[2] != "pending" or not marker.is_file():
                raise ValueError("input is not pending")
            seq = self.log.append(
                _WireEvent({"kind": "input_sent", "client_id": client_id}), durable=True
            )
            await self._sync()
            return seq

    async def _outcome_locked(self, client_id, kind, reason):
        event = {"kind": kind, "client_id": client_id}
        if reason is not None:
            event["reason"] = reason
        seq = self.log.append(_WireEvent(event), durable=True)
        await self._sync()
        await _worker(_marker_remove, self._marker(client_id))
        return seq

    async def outcome(self, client_id, kind, reason=None):
        self._marker(client_id)
        if kind not in _OUTCOMES:
            raise ValueError("invalid input outcome")
        async with self._lock:
            entry = (await self._get_index()).get(client_id)
            if entry and entry[2] == kind.removeprefix("input_"):
                await self._sync()
                await _worker(_marker_remove, self._marker(client_id))
                return entry[3]
            expected = {"pending", "parked"} if kind == "input_withdrawn" else {"sent"}
            if kind == "input_failed":
                expected.add("pending")
            if not entry or entry[2] not in expected:
                raise ValueError("invalid input state for outcome")
            return await self._outcome_locked(client_id, kind, reason)

    async def suppress_replay(self, client_id, decision_ref):
        """Suppress replay after the caller has fenced the previous runtime."""
        marker = self._marker(client_id)
        _validate_id(decision_ref)
        async with self._lock:
            await self._sync()
            records = await self._records()
            if (
                sum(
                    record["event"].get("kind") == "user_turn"
                    and record["event"].get("client_id") == client_id
                    for record in records
                )
                != 1
            ):
                raise ValueError("input does not have exactly one user turn")
            entry = self._index(records).get(client_id)
            if not entry:
                raise ValueError("input not found")
            if entry[2] == "replay_suppressed":
                if entry[4].get("decision_ref") != decision_ref:
                    raise ValueError("input has a different resolution")
                await self._sync()
                await _worker(_marker_remove, marker)
                return entry[3]
            if entry[2] not in ("pending", "sent", "delivery_uncertain", "submitted"):
                raise ValueError("input cannot be resolved as uncertain")
            event = {
                "kind": _REPLAY_SUPPRESSED,
                "client_id": client_id,
                "decision_ref": decision_ref,
                "prior_state": entry[2],
            }
            seq = self.log.append(_WireEvent(event), durable=True)
            await self._sync()
            await _worker(_marker_remove, marker)
            return seq

    async def settle(self, client_id):
        """Retry the durability barrier and marker removal for a terminal input."""
        marker = self._marker(client_id)
        async with self._lock:
            entry = (await self._get_index()).get(client_id)
            if not entry or (
                "input_" + entry[2] not in _OUTCOMES and "input_" + entry[2] != _REPLAY_SUPPRESSED
            ):
                raise ValueError("input has no terminal outcome")
            await self._sync()
            await _worker(_marker_remove, marker)
            return entry[3], entry[4]

    async def record_restored(self, blocks):
        """Persist content returned by the backend without inventing an input ID."""
        async with self._lock:
            seq = self.log.append(
                _WireEvent({"kind": "input_restored", "blocks": blocks}), durable=True
            )
            await self._sync()
            return seq

    async def lookup(self, client_id):
        self._marker(client_id)
        async with self._lock:
            entry = (await self._get_index()).get(client_id)
            return (entry[1], entry[2]) if entry else None

    async def receipt(self, client_id, *, terminal_seq=None):
        """Return synced journal records for one input and optional turn end."""
        self._marker(client_id)
        if terminal_seq is not None and (type(terminal_seq) is not int or terminal_seq < 1):
            raise ValueError("invalid terminal sequence")
        async with self._lock:
            through = self.log._seq
            await self._sync()
            records = [record for record in await self._records() if record["seq"] <= through]
            previous = 0
            selected = []
            terminal = None
            for record in records:
                seq = record["seq"]
                if seq <= previous:
                    raise ValueError("event log sequence is not strictly increasing")
                previous = seq
                event = record["event"]
                if event.get("client_id") == client_id and (
                    event.get("kind") == "user_turn"
                    or str(event.get("kind", "")).startswith("input_")
                ):
                    selected.append(record)
                if seq == terminal_seq:
                    terminal = record
            roots = [record for record in selected if record["event"].get("kind") == "user_turn"]
            if len(roots) != 1 or selected[0] is not roots[0]:
                raise ValueError("input does not have exactly one user turn")
            if terminal_seq is not None:
                bindings = [
                    record for record in selected if record["event"].get("kind") == "input_turn"
                ]
                if (
                    not bindings
                    or terminal is None
                    or terminal["event"].get("kind") != "turn_end"
                    or type(bindings[-1]["event"].get("turn")) is not int
                    or terminal["event"].get("turn") != bindings[-1]["event"]["turn"]
                    or terminal_seq <= bindings[-1]["seq"]
                ):
                    raise ValueError("terminal event does not match the input turn")
                selected.append(terminal)
                selected.sort(key=lambda record: record["seq"])
            return {"session_id": self.session_id, "records": selected}

    async def status(self, client_id):
        """Return durable input, state, turn binding, reason and state seq."""
        self._marker(client_id)
        while True:
            await self.log.await_publication_recovery()
            async with self._lock:
                if self.log.durable_pending:
                    continue
                entry = (await self._get_index()).get(client_id)
                if not entry:
                    return None
                return (
                    entry[1],
                    entry[2],
                    entry[5],
                    entry[6] is not None,
                    entry[4].get("reason"),
                    entry[3],
                )

    async def submission_interrupted(self, client_id):
        """Whether this submitted input's turn ended on session loss."""
        self._marker(client_id)
        async with self._lock:
            records = await self._records()
            entry = self._index(records).get(client_id)
            if not entry or entry[2] != "submitted":
                return False
            turn = entry[5]
            if type(turn) is not int:
                return False
            for record in records:
                if record["seq"] <= (entry[6] or entry[0]):
                    continue
                event = record["event"]
                if event.get("kind") == "session_reset":
                    return False
                if event.get("kind") == "turn_end" and event.get("turn") == turn:
                    return event.get("stop_reason") == "interrupted"
            return False

    async def recover(self):
        """Reconcile markers and return unsent user turns in log order."""
        async with self._lock:
            await self._records()  # Reconciliation must fail closed on an unreadable journal.
            inputs = await self._get_index()
            await _worker(_ensure_dir, self.pending_dir)
            markers = await _worker(lambda: list(self.pending_dir.iterdir()))
            queued = []
            for marker in markers:
                if not marker.name.startswith(self._prefix):
                    continue
                client_id = marker.name[len(self._prefix) :]
                if not _ID.fullmatch(client_id):
                    continue
                entry = inputs.get(client_id)
                if not entry:
                    await _worker(_marker_remove, marker)
                elif entry[2] == "parked":
                    await self._sync()
                    continue
                elif entry[2] not in ("pending", "sent"):
                    # A previous outcome's fsync may have failed in this
                    # process. Re-establish the barrier before unlinking.
                    await self._sync()
                    await _worker(_marker_remove, marker)
                elif entry[2] == "sent":
                    await self._outcome_locked(client_id, "input_delivery_uncertain", None)
                else:
                    queued.append(entry)
            queued.sort(key=lambda entry: entry[0])
            return [entry[1] for entry in queued]
