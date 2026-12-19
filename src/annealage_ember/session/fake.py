"""FakeSession: a scripted stand-in for AgentSession, with no SDK involved.

This is the first of the plan's two fake layers (section 3.11). It exists
so ``viewers.py`` and ``http/ws.py`` have something to broadcast in every
test, in this milestone and in M5's, without paying for
``claude-agent-sdk``'s 93 MB extra or a real conversation. The second
layer, a fake ``Transport`` under the real SDK client, is what actually
catches an SDK protocol break; this class never claims to.

``FakeSession`` records what is submitted to it and emits events only
when a test tells it to, via ``emit``. It does not attempt to simulate an
agent replying to a turn on its own: a test that wants a canned reply
asserts on ``submitted_turns`` and then calls ``emit`` itself, which
keeps the scripting in the test rather than hidden inside a second,
undocumented turn-behaviour language living in this file.
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional, Set, Tuple

from .base import (
    AGENT_READY,
    FORM_CANCELLED,
    FORM_OMP_CANCELLED,
    FORM_SUBMITTED,
    AgentEvent,
    CommandRefused,
    FormRequest,
    FormResolved,
    SandboxStatus,
    UnknownRequest,
    check_form_data,
)


class FakeSession:
    """Implements the ``AgentSession`` Protocol from ``session/base.py``.

    ``on_event`` is called synchronously for every event ``emit`` is
    given; it carries no async contract of its own; a caller that needs
    the callback to run async work schedules that itself (e.g. by making
    ``on_event`` call ``loop.call_soon`` or an ``asyncio.Queue.put_nowait``,
    neither of which this class needs to know about).
    """

    def __init__(
        self,
        on_event: Callable[[AgentEvent], None],
        *,
        session_id: str = "fake-session",
        sdk_session_id: Optional[str] = None,
        cwd: str = ".",
    ):
        self.session_id = session_id
        self.sdk_session_id = sdk_session_id
        self.cwd = cwd
        self._on_event = on_event
        self._status = AGENT_READY

        # Recorded for tests to assert against; this class is a recorder
        # first and a scripting surface second.
        self.submitted_turns: List[Tuple[list, Optional[str]]] = []
        self.permission_decisions: List[Tuple[str, str, str]] = []
        # Who made each decision above, in the same order: the login
        # ``decide_permission`` was given as ``by``, or None.
        self.permission_deciders: List[Optional[str]] = []
        self.decided_requests: Set[str] = set()
        self.interrupted = 0
        self.set_model_calls: List[str] = []
        # The instructions of each ``/compact`` and the count of ``/clear`` it was given; a test
        # sets ``command_refusal`` to the sentence both are to refuse with.
        self.compact_calls: List[str] = []
        self.clear_calls = 0
        self.command_refusal: Optional[str] = None
        self.started = 0
        self.closed = 0
        self.viewer_counts: List[int] = []
        # What backend_logs() lists; a test sets it to BackendLog entries.
        self.logs: list = []
        # The forms ``open_form`` announced and no answer has closed yet, and what
        # ``answer_form`` was given for each one: ``(request_id, data or None, by)``.
        self.open_forms: Dict[str, FormRequest] = {}
        self.form_answers: List[Tuple[str, Optional[dict], Optional[str]]] = []

    def agent_status(self) -> str:
        return self._status

    def set_status(self, status: str) -> None:
        """Test hook: force ``agent_status()`` to a given value, for the
        connecting/unavailable states M4 has no real agent to produce."""
        self._status = status

    def emit(self, event: AgentEvent) -> None:
        """Push one scripted event through this session's sink, as if the
        agent this class stands in for had produced it on its own."""
        self._on_event(event)

    async def submit_turn(self, blocks: list, viewer: Optional[str] = None) -> None:
        self.submitted_turns.append((blocks, viewer))

    async def decide_permission(
        self, request_id: str, decision: str, message: str = "", by: Optional[str] = None
    ) -> None:
        """Record one decision, and raise ``UnknownRequest`` for a second one
        naming the same request.

        The repeat is modelled rather than exposed as a flag because it is the
        real broker's behaviour and the case worth testing: two views hold one
        card, both are clicked, and the second click decides nothing. A test
        that had to opt into that by setting a flag could pass while the
        ordinary path silently never raised at all.
        """
        if request_id in self.decided_requests:
            raise UnknownRequest("permission request %r was already decided" % (request_id,))
        self.decided_requests.add(request_id)
        self.permission_decisions.append((request_id, decision, message))
        self.permission_deciders.append(by)

    def open_form(self, request_id: str, html: str, timeout_ms: Optional[int] = None) -> None:
        """Test hook: the agent asks a form, announced as omp's ask would be."""
        event = FormRequest(request_id=request_id, html=html, timeout_ms=timeout_ms)
        self.open_forms[request_id] = event
        self.emit(event)

    def omp_cancel_form(self, request_id: str, outcome: str = FORM_OMP_CANCELLED) -> None:
        """Test hook: omp settled the form itself (a cancel frame, or its timeout)."""
        if self.open_forms.pop(request_id, None) is not None:
            self.emit(FormResolved(request_id=request_id, outcome=outcome))

    async def answer_form(
        self, request_id: str, data: Optional[dict], by: Optional[str] = None
    ) -> None:
        """Record one answer (``data`` is ``None`` for a cancel), and raise
        ``UnknownRequest`` for a form no longer awaiting one, as omp's session does."""
        if request_id not in self.open_forms:
            raise UnknownRequest("form %r was already answered or does not exist" % (request_id,))
        if data is not None:
            check_form_data(data)
        del self.open_forms[request_id]
        self.form_answers.append((request_id, data, by))
        outcome = FORM_CANCELLED if data is None else FORM_SUBMITTED
        self.emit(FormResolved(request_id=request_id, outcome=outcome, by=by))

    async def interrupt(self) -> None:
        self.interrupted += 1

    async def set_model(self, model: str) -> None:
        self.set_model_calls.append(model)

    async def compact_conversation(self, instructions: str = "") -> None:
        if self.command_refusal is not None:
            raise CommandRefused(self.command_refusal)
        self.compact_calls.append(instructions)

    async def clear_conversation(self) -> None:
        if self.command_refusal is not None:
            raise CommandRefused(self.command_refusal)
        self.clear_calls += 1

    # -- lifecycle -----------------------------------------------------------
    # Recorded rather than merely accepted, so a test can assert that whatever
    # wired this session up actually drove it, and present at all because
    # ``app.serve`` calls start and close on any session it is given.

    async def start(self) -> None:
        self.started += 1

    async def close(self) -> None:
        self.closed += 1

    def on_viewer_presence(self, count: int) -> None:
        self.viewer_counts.append(count)

    def sandbox_status(self) -> SandboxStatus:
        """No shell, so nothing to contain and nothing requested. Reported as a
        real answer rather than omitted, so the banner has one shape to render
        for every session instead of a present case and an absent one."""
        return SandboxStatus(requested=False, active=False, missing=())

    def backend_logs(self) -> list:
        """Whatever a test put in ``logs``: a fake has no backend of its own."""
        return list(self.logs)
