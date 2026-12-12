"""omp-initiated (threshold, overflow, incomplete) compaction: its end is reported as one Compaction event."""

import asyncio
from types import SimpleNamespace

import pytest

pytest.importorskip("omp_rpc")

from test_omp_session import (  # noqa: E402
    _big_context,
    _finish_turn,
    _started_session,
    _until,
)

from annealage_ember.session.base import Compaction, Usage  # noqa: E402

pytestmark = pytest.mark.asyncio


def _end(**fields):
    base = {
        "action": "context-full",
        "aborted": False,
        "will_retry": False,
        "result": None,
        "error_message": None,
        "skipped": None,
    }
    base.update(fields)
    return SimpleNamespace(**base)


def _result():
    return SimpleNamespace(summary="s", first_kept_entry_id="e1", tokens_before=150000)


def _compactions(recorder):
    """Outcomes only; the idle clock's ``eligible`` notice is not about the end of a compaction."""
    return [e for e in recorder.all if isinstance(e, Compaction) and e.state != "eligible"]


async def _settle():
    await asyncio.sleep(0.1)


async def _ready_with_context(**kwargs):
    session, fake, recorder, _ = await _started_session(**kwargs)
    _big_context(fake)
    await _finish_turn(session, fake, recorder)
    await _until(lambda: any(isinstance(e, Usage) and e.context is not None for e in recorder.all))
    return session, fake, recorder


async def test_a_threshold_compaction_that_commits_is_reported_completed_once():
    session, fake, recorder = await _ready_with_context()
    try:
        fake._listeners["auto_compaction_start"](
            SimpleNamespace(reason="threshold", action="context-full")
        )
        fake._listeners["auto_compaction_end"](_end(result=_result()))
        await _until(lambda: _compactions(recorder))
        await _settle()
        events = _compactions(recorder)
        assert [(e.state, e.reason, e.context_tokens) for e in events] == [
            ("completed", "Automatic compaction completed", None)
        ]
        assert isinstance(recorder.all[-1], (Usage, Compaction))
        usages = [e for e in recorder.all if isinstance(e, Usage)]
        assert usages[-1].context is None

        _big_context(fake, tokens=3000)
        await _finish_turn(session, fake, recorder, "continue")
        await _until(
            lambda: (
                isinstance(recorder.all[-1], Usage)
                and recorder.all[-1].context == {"used_tokens": 3000, "window_tokens": 200000}
            )
        )
        assert len(_compactions(recorder)) == 1
    finally:
        await session.close()


async def test_a_compaction_that_retries_the_turn_is_still_completed_once():
    session, fake, recorder = await _ready_with_context()
    try:
        fake._listeners["auto_compaction_start"](
            SimpleNamespace(reason="overflow", action="context-full")
        )
        fake._listeners["auto_compaction_end"](_end(result=_result(), will_retry=True))
        await _until(lambda: _compactions(recorder))
        await _settle()
        assert [e.state for e in _compactions(recorder)] == ["completed"]
    finally:
        await session.close()


async def test_a_failed_automatic_compaction_is_reported_failed():
    session, fake, recorder = await _ready_with_context()
    try:
        fake._listeners["auto_compaction_start"](
            SimpleNamespace(reason="threshold", action="context-full")
        )
        fake._listeners["auto_compaction_end"](_end(error_message="summariser unreachable"))
        await _until(lambda: _compactions(recorder))
        await _settle()
        events = _compactions(recorder)
        assert [(e.state, e.reason) for e in events] == [("failed", "Automatic compaction failed")]
        assert "summariser unreachable" not in events[0].reason
    finally:
        await session.close()


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"aborted": True}, "Automatic compaction cancelled"),
        ({"skipped": True}, "Automatic compaction skipped"),
    ],
)
async def test_an_aborted_or_skipped_automatic_compaction_is_never_completed(fields, reason):
    session, fake, recorder = await _ready_with_context()
    try:
        fake._listeners["auto_compaction_start"](
            SimpleNamespace(reason="threshold", action="context-full")
        )
        fake._listeners["auto_compaction_end"](_end(**fields))
        await _until(lambda: _compactions(recorder))
        await _settle()
        assert [(e.state, e.reason) for e in _compactions(recorder)] == [("skipped", reason)]
    finally:
        await session.close()


async def test_an_automatic_compaction_that_changed_nothing_reports_nothing():
    session, fake, recorder = await _ready_with_context()
    try:
        fake._listeners["auto_compaction_end"](_end())
        await _settle()
        assert _compactions(recorder) == []
    finally:
        await session.close()


async def test_idle_compaction_still_reports_exactly_one_completed():
    session, fake, recorder, _ = await _started_session(
        idle_compact_tokens=100000, idle_compact_after=0.05
    )
    try:
        # A repeat of the outcome from omp while the idle task runs must not add a second one.
        fake.compact_hook = lambda: fake._listeners["auto_compaction_end"](_end(result=_result()))
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: fake.compact_calls == 1)
        await _until(lambda: any(e.state == "completed" for e in _compactions(recorder)))
        await _settle()
        assert [e.state for e in _compactions(recorder)] == ["running", "completed"]
        assert _compactions(recorder)[-1].reason == "Idle compaction completed"
    finally:
        await session.close()
