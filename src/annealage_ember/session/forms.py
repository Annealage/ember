"""The forms an agent's ``ask`` tool puts to the human, awaiting their answer.

omp's ``ask`` tool, under ``--mode rpc-ui``, sends one ``form`` UI request per
call: a ``<form>`` the human fills in whole. ``FormBroker`` is to those what
``PermissionBroker`` is to approval cards: it announces each form with a
``FormRequest``, takes the answer from whichever view sends it first, and
announces exactly one ``FormResolved`` when the form stops waiting, so the pair
is what retires a card in every other view and keeps replay from bringing an
answered form back.

It differs from the permission broker in two ways. omp, not the broker, runs the
form's timeout (it submits the form's preselected values and sends a ``cancel``
frame naming the request), and the answer goes back over omp's RPC through the
two callables the session hands in. And a form waits for a viewer where a
permission request is denied: a cancelled ``ask`` aborts omp's whole turn (its
own rule, the same as pressing Escape in omp's terminal), so a form nobody is
looking at stays open for the human to come back to. Replay shows it to the next
view that connects, and the session counts it as busy so an idle close leaves it.

Nothing here blocks omp's reader thread: the session passes a form in with
``open`` on the event loop, and the human's answer arrives later by ``answer``
or ``cancel``. Every method but those two is called on the event loop's thread
and does not await, so a lookup and the removal that claims the form happen with
no gap another answer could slip into. Two views answering one form can
therefore only be strictly before or after each other, and the later one is
refused with ``UnknownRequest``.
"""

from __future__ import annotations

import sys
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .base import (
    FORM_CANCELLED,
    FORM_FAILED,
    FORM_OMP_CANCELLED,
    FORM_SHUTDOWN,
    FORM_SUBMITTED,
    FORM_TIMEOUT,
    AgentEvent,
    FormRequest,
    FormResolved,
    UnknownRequest,
    check_form_data,
)

#: How far short of its timeout a form omp cancelled may be and still count as
#: timed out: the broker's clock starts when the request arrives, a little
#: after omp's does.
TIMEOUT_TOLERANCE_MS = 500


class _Open:
    __slots__ = ("event", "opened")

    def __init__(self, event: FormRequest, opened: float):
        self.event = event
        self.opened = opened


class FormBroker:
    """The open forms of one agent session. See the module docstring.

    ``send_answer(request_id, data)`` and ``send_cancel(request_id)`` are
    coroutine functions that write the matching ``extension_ui_response`` to
    omp and raise when it could not be written.
    """

    def __init__(
        self,
        on_event: Callable[[AgentEvent], None],
        *,
        send_answer: Callable[[str, Dict[str, Any]], Awaitable[None]],
        send_cancel: Callable[[str], Awaitable[None]],
        clock: Callable[[], float] = time.monotonic,
    ):
        self._on_event = on_event
        self._send_answer = send_answer
        self._send_cancel = send_cancel
        self._clock = clock
        self._open: Dict[str, _Open] = {}
        self._shutdown = False

    # -- a form arriving ------------------------------------------------------

    def open(self, request_id: str, html: str, timeout_ms: Optional[int]) -> bool:
        """Announce a form omp is waiting on. Must run on the event loop. False
        when the form was not taken (the broker is shut down or the announcement
        failed), so the caller cancels it with omp. A form already held under the
        id is left as it is."""
        if request_id in self._open:
            return True
        if self._shutdown:
            return False
        event = FormRequest(request_id=request_id, html=html, timeout_ms=timeout_ms)
        self._open[request_id] = _Open(event, self._clock())
        try:
            self._on_event(event)
        except Exception as exc:
            # A form no view was told of cannot be answered.
            sys.stderr.write("error: failed to emit form_request %r: %r\n" % (request_id, exc))
            del self._open[request_id]
            return False
        return True

    def omp_cancelled(self, request_id: str) -> None:
        """omp has settled the form itself (its timeout, or the turn was
        aborted) and says so with a ``cancel`` frame. Nothing is sent back. A
        frame for a form already answered, or one never seen, is ignored."""
        entry = self._open.pop(request_id, None)
        if entry is None:
            return
        timeout = entry.event.timeout_ms
        elapsed_ms = (self._clock() - entry.opened) * 1000
        timed_out = timeout is not None and elapsed_ms >= timeout - TIMEOUT_TOLERANCE_MS
        self._resolved(request_id, FORM_TIMEOUT if timed_out else FORM_OMP_CANCELLED)

    # -- the human's answer ---------------------------------------------------

    async def answer(self, request_id: str, data: Any, by: Optional[str] = None) -> None:
        """Submit ``data`` for the form. ``ValueError`` for data omp cannot
        take (the form stays open), ``UnknownRequest`` for a form that is not
        awaiting an answer."""
        checked = check_form_data(data)
        await self._finish(
            request_id, FORM_SUBMITTED, by, lambda: self._send_answer(request_id, checked)
        )

    async def cancel(self, request_id: str, by: Optional[str] = None) -> None:
        """The human cancelled the form."""
        await self._finish(request_id, FORM_CANCELLED, by, lambda: self._send_cancel(request_id))

    async def _finish(self, request_id, outcome, by, send) -> None:
        if self._open.pop(request_id, None) is None:
            raise UnknownRequest("form %r was already answered or does not exist" % (request_id,))
        # Whatever happens to the write, the form is closed and says so once.
        ended, who = FORM_FAILED, None
        try:
            await send()
            ended, who = outcome, by
        finally:
            self._resolved(request_id, ended, who)

    # -- shutdown and inspection ----------------------------------------------

    def shutdown(self) -> None:
        """Close every open form and refuse new ones. The omp process is going,
        so nothing is sent to it. Idempotent."""
        self._shutdown = True
        for request_id in list(self._open):
            del self._open[request_id]
            self._resolved(request_id, FORM_SHUTDOWN)

    def pending(self) -> List[FormRequest]:
        """Every form still awaiting an answer."""
        return [entry.event for entry in self._open.values()]

    def __bool__(self) -> bool:
        return bool(self._open)

    # -- internals -------------------------------------------------------------

    def _resolved(self, request_id: str, outcome: str, by: Optional[str] = None) -> None:
        try:
            self._on_event(FormResolved(request_id=request_id, outcome=outcome, by=by))
        except Exception as exc:
            sys.stderr.write(
                "warning: failed to emit form_resolved %r (%s): %r\n" % (request_id, outcome, exc)
            )
