"""The page's side of the review: what ``static/review.js`` fetches and posts.

Registers, whether or not the product keeps a review:

    GET  /review         every comment in the product-neutral shape
                         (``Comment.to_wire``), with the store's capabilities
                         and anchor space name
    POST /review         add one of the human's comments, ``{"anchor": {...},
                         "text": "..."}``, when the store's capabilities say
                         the page adds them this way (``human_adds_via_api``)
    POST /review/<id>    set comment ``id``'s status, ``{"status": "open"}``
                         to reopen it or ``{"status": "resolved"}`` to
                         resolve it, when the capabilities say the page does
                         (``human_sets_status``)
    POST /review/notify  explicitly send saved human comment ids to the coordinator;
                         ``{"comment_ids": [1, 2]}``, idempotent per saved comment;
                         not registered over a store whose page adds no comments
                         (``human_adds_via_api`` off)

All four go through the app's ``identity.BrowserAuth`` (a permitted
``Origin``, then a tailnet login or the browser token) and refuse with the same
opaque response ``/ws`` returns, so none tells an unauthenticated caller which
check it failed. The review is the human's words about their project, so it is
not readable without them either, unlike a product's own file routes (Mesh's
``/callouts``) whose contract predates this one. A human signed in by their
tailnet login is recorded: the comment they add carries their login as
``by``, and a status they set carries it as ``status_by``, for a store that
keeps them (``JsonReviewStore``). In hosted mode the comment and the status
change are also recorded, with the principal id and display snapshot, through
the injected state sink (``hosted_state.py``); the login stays attribution
only.

A product with no review store still has the routes, answering 404: the
route list is the agent layer's own, the same for every product, which is also
what lets the page client name ``/review`` without naming a product route.

A comment/status POST changes nothing but the store: the store notifies its listeners, the
app's ``ReviewWatcher`` publishes ``review_changed``, and every page, the one
that posted included, refetches through ``GET``. The POST's own answer carries
the comment as it now stands so the page that posted it can show it before
that. Setting a status is the human's own act, on any comment, and asks
nobody: the approval a model needs to resolve a human's comment exists
because the review is the human's, which is also why the human needs none.
"""

import asyncio
import functools
import logging

from .. import product
from ..hosted_state import StateRecorder
from ..review.model import HUMAN, OPEN, RESOLVED, ReviewError
from . import read_json_body
from .ws import refusal

logger = logging.getLogger(__name__)


def register_review_routes(app, *, store, auth, recorder=None):
    """Register ``GET`` and ``POST /review`` and ``POST /review/<id>`` on
    ``app`` over ``store`` (a ``ReviewStore``, or ``None`` when the product
    keeps no review), each gated by ``auth`` (``identity.BrowserAuth``).
    ``recorder`` is the hosted ``StateRecorder``, given each comment and
    status change a hosted principal makes; ``None`` records nothing."""

    if recorder is None:
        recorder = StateRecorder(None)

    def _no_review():
        return {
            "ok": False,
            "error": "%s keeps no review in this run" % product.current().title,
        }, 404

    @app.get("/review")
    async def get_review(req):
        if auth.authenticate(req, "project.read") is None:
            return refusal()
        if store is None:
            return _no_review()
        loop = asyncio.get_running_loop()
        try:
            listing = await loop.run_in_executor(None, store.list_comments)
        except ReviewError as exc:
            # The file is there and unreadable: a fault the human fixes by
            # hand, reported as such rather than as an empty review, which a
            # page would render as "no comments" over the top of theirs. The
            # cause goes to the log; the page gets a plain sentence.
            logger.warning("review could not be read: %s", exc)
            return {"ok": False, "error": "The review could not be read."}, 409
        delivery = {}
        notifications = getattr(app, "agent_review_notifications", None)
        if notifications is not None:
            try:
                delivery = await loop.run_in_executor(None, notifications.annotations)
            except (ReviewError, OSError) as exc:
                logger.warning("review notification status unavailable: %s", exc)
                # Notification state is secondary. A bad outbox must never hide
                # the saved human review or turn it into an empty collection.
                delivery = {
                    comment.id: {
                        "id": notifications.ledger.identity(comment.id),
                        "status": "error",
                        "error": "Notification status is not available. The saved comment is intact.",
                    }
                    for comment in listing.comments
                    if comment.author == HUMAN and comment.id is not None
                }
        return {
            "ok": True,
            "anchor_space": store.anchor_space.name,
            "capabilities": store.capabilities.to_wire(),
            "comments": [
                {
                    **comment.to_wire(),
                    **({"notification": delivery[comment.id]} if comment.id in delivery else {}),
                }
                for comment in listing.comments
            ],
        }, 200

    async def notify_review_comments(req):
        human = auth.authenticate(req, "project.comment")
        if human is None or not auth.permits(human, "project.exec"):
            return refusal()
        if store is None:
            return _no_review()
        data, error = await read_json_body(req)
        if error is not None:
            return error
        if not isinstance(data, dict) or set(data) != {"comment_ids"}:
            return {
                "ok": False,
                "error": 'body must be {"comment_ids": [saved comment id, ...]}',
            }, 400
        ids = data["comment_ids"]
        if (
            not isinstance(ids, list)
            or not 1 <= len(ids) <= 100
            or any(type(value) is not int or value < 1 for value in ids)
            or len(set(ids)) != len(ids)
        ):
            return {
                "ok": False,
                "error": "comment_ids must contain 1 to 100 unique positive integer ids",
            }, 400
        notifications = getattr(app, "agent_review_notifications", None)
        if notifications is None:
            return {
                "ok": False,
                "error": "No coordinator is attached; start an agent session, then retry notification.",
            }, 409
        try:
            return await notifications.notify(sorted(ids), human), 200
        except (ReviewError, OSError) as exc:
            logger.warning("review notification failed: %s", exc)
            return {
                "ok": False,
                "error": "The comment was saved, but its notification could not be sent.",
            }, 409

    # A review whose page adds no comments (``human_adds_via_api`` off) has
    # none to deliver, so the route does not exist for it.
    if store is None or store.capabilities.human_adds_via_api:
        app.post("/review/notify")(notify_review_comments)

    @app.post("/review")
    async def add_review_comment(req):
        human = auth.authenticate(req, "project.comment")
        if human is None:
            return refusal()
        if store is None:
            return _no_review()
        if not store.capabilities.human_adds_via_api:
            return {
                "ok": False,
                "error": "%s adds the product owner's comments its own way, not through this route"
                % product.current().title,
            }, 405
        data, error = await read_json_body(req)
        if error is not None:
            return error
        if not isinstance(data, dict):
            return {"ok": False, "error": "body must be a JSON object"}, 400
        unknown = sorted(set(data) - {"anchor", "text"})
        if unknown:
            return {"ok": False, "error": "unknown body field: %s" % ", ".join(unknown)}, 400
        anchor = data.get("anchor")
        text = data.get("text")
        if not isinstance(anchor, dict) or not isinstance(text, str):
            return {
                "ok": False,
                "error": 'body must be {"anchor": {...}, "text": "..."}',
            }, 400

        def add():
            written = store.add_comment(anchor=anchor, text=text, author=HUMAN, by=human.login)
            recorder.comment(human, written.comment)
            return written

        loop = asyncio.get_running_loop()
        try:
            written = await loop.run_in_executor(None, add)
        except ReviewError as exc:
            logger.warning("review comment not saved: %s", exc)
            return {"ok": False, "error": "The comment was not saved. Try again."}, 400
        return {"ok": True, "comment": written.comment.to_wire()}, 200

    @app.post("/review/<int:comment_id>")
    async def set_review_status(req, comment_id):
        human = auth.authenticate(req, "project.comment")
        if human is None:
            return refusal()
        if store is None:
            return _no_review()
        if not store.capabilities.human_sets_status:
            return {
                "ok": False,
                "error": "%s's review does not let the page change a comment's status"
                % product.current().title,
            }, 405
        data, error = await read_json_body(req)
        if error is not None:
            return error
        if not isinstance(data, dict) or set(data) != {"status"}:
            return {"ok": False, "error": 'body must be {"status": "open" or "resolved"}'}, 400
        status = data["status"]
        if status == OPEN:
            change = functools.partial(store.reopen_comment, comment_id, by=human.login)
        elif status == RESOLVED:
            change = functools.partial(store.resolve_comment, comment_id, by=human.login)
        else:
            return {"ok": False, "error": 'status must be "open" or "resolved"'}, 400

        def set_status():
            written = change()
            # Once the change has landed; a sink that fails costs the durable
            # copy, never the status the human just set.
            recorder.comment_status(human, written.comment, status)
            return written

        loop = asyncio.get_running_loop()
        try:
            written = await loop.run_in_executor(None, set_status)
        except ReviewError as exc:
            logger.warning("review comment status not changed: %s", exc)
            return {
                "ok": False,
                "error": "The comment's status was not changed. Try again.",
            }, 400
        return {"ok": True, "comment": written.comment.to_wire()}, 200
