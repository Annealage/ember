"""Durable events precede later ordinary broadcasts."""

import asyncio

from annealage_ember.session.events import EventLog
from annealage_ember.session.inbox import _WireEvent
from annealage_ember.viewers import ViewerRegistry


def test_later_event_waits_for_prior_durable_fsync(tmp_path):
    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        registry = ViewerRegistry(event_log=log)
        registry.enable_ordered_events()
        frames = []

        async def capture(frame):
            frames.append(frame)

        registry._broadcast_frame = capture
        first = log.append(_WireEvent({"kind": "input_submitted", "client_id": "x"}), durable=True)
        second = log.append(_WireEvent({"kind": "ordinary"}))
        await asyncio.sleep(0)
        assert frames == []
        log.durable_result(first, True)
        await registry._ordered_task
        assert [frame["seq"] for frame in frames] == [first, second]

    asyncio.run(run())


def test_failed_barrier_closes_viewers_and_waits_for_recovery(tmp_path):
    async def run():
        log = EventLog(str(tmp_path / "events.jsonl"))
        registry = ViewerRegistry(event_log=log)
        registry.enable_ordered_events()
        frames, closed = [], asyncio.Event()

        async def capture(frame):
            frames.append(frame)

        async def close_all(**kwargs):
            closed.set()

        registry._broadcast_frame = capture
        registry.close_all = close_all
        first = log.append(_WireEvent({"kind": "input_sent", "client_id": "x"}), durable=True)
        second = log.append(_WireEvent({"kind": "ordinary"}))
        log.durable_result(first, False)
        await asyncio.wait_for(closed.wait(), 1)
        assert not frames
        assert log.current_seq < first
        log.durable_result(first, True)
        await asyncio.wait_for(registry._ordered_task, 1)
        assert [frame["seq"] for frame in frames] == [second]

    asyncio.run(run())
