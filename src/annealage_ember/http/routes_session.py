"""The hosted front's control of one worker's agent session.

Registered with hosted authentication, where the front needs to start,
observe and end the project session without a browser socket:

    GET  /agent/session          the session's report (``AgentHolder.report``)
    POST /agent/session          launch: open the session if none is live
    POST /agent/session/cancel   cancel: end it now, and keep it ended

Each goes through the app's ``identity.BrowserAuth`` with a verified delegation
naming the operation: ``project.read`` for the report, ``project.write`` for
a resident launch, and ``project.exec`` for a job launch or a cancel. They
refuse with the same opaque response ``/ws`` returns. The worker is bound to
one project by the job that started it, so no request names a project or a
session; the launch is for the delegated project's session, and the front's
verifier is what ties the delegation to this job.

Launch is idempotent: with a session already live it opens nothing and says so
(``"launched": false``). A cancel is not undone by a page connecting or by a
tool call, as an idle close is; only a launch reopens a cancelled session. The
report carries no backend, model or credential detail, which hosted settings
hide. A launch and a cancel are recorded as ``session_event`` records with the
requesting principal when a state sink is given (``hosted_state.SessionEvents``).

Hosted agent mode is limited to the omp backend (``create_app`` refuses any
other), so there is no backend to choose here.
"""

import asyncio

from . import turn_inbox
from .ws import refusal


def register_session_routes(app, *, auth, holder, events=None, runtime="resident"):
    """Register the three routes on ``app`` over ``holder`` (the app's
    ``AgentHolder``), gated by ``auth``. ``events`` is the app's
    ``hosted_state.SessionEvents``, or ``None`` to record nothing."""

    @app.get("/agent/session")
    async def session_status(req):
        if auth.authenticate(req, "project.read") is None:
            return refusal()
        return {"ok": True, "session": holder.report()}, 200

    @app.post("/agent/session")
    async def session_launch(req):
        human = auth.authenticate(req, "project.exec" if runtime == "job" else "project.write")
        if human is None:
            return refusal()
        launched = await holder.launch()
        if events is not None:
            events.note(human)
            if launched:
                await events.emit_async("launch", human=human)
        if holder.session is None:
            # A factory that raises is reported on stderr; the front retries.
            return {
                "ok": False,
                "error": "The session could not be started. Try again.",
                "session": holder.report(),
            }, 503
        return {"ok": True, "launched": launched, "session": holder.report()}, 200

    @app.post("/agent/session/cancel")
    async def session_cancel(req):
        human = auth.authenticate(req, "project.exec")
        if human is None:
            return refusal()
        bus = getattr(holder, "bus", None)
        turn_inbox.note_user_interrupt(bus)
        if runtime == "resident" and bus is not None:
            bus.resident_cancel_generation = getattr(bus, "resident_cancel_generation", 0) + 1
        task = asyncio.ensure_future(holder.cancel())
        if bus is not None:
            turn_inbox.chain_stop(bus, task)
        interrupted = await asyncio.shield(task)
        was_live = interrupted is not None
        if events is not None:
            events.note(human)
            if was_live:
                await events.emit_async("cancel", {"interrupted_turns": interrupted}, human=human)
        return {
            "ok": True,
            "cancelled": was_live,
            "interrupted_turns": interrupted or [],
            "session": holder.report(),
        }, 200
