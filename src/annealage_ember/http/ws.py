"""The ``/ws`` route: authentication, the greeting, replay, and frame dispatch.

A bug in this file is not a UI bug. ``/ws`` is the one route a browser tab
turns into a live bidirectional channel, and from the milestone that lands an
agent it carries turns into a Claude Code session with shell access in the
human's project. A check that can be bypassed here is a remote-code-execution
bug, so the checks below are independent, each is commented with what it
defends against and why the others do not cover it, and all of them run
**before** the WebSocket handshake: the Host check (app.py's hook), then the
app's ``BrowserAuth`` (``identity.py``: the Origin, then a tailnet login or
the token).

Refusing before the handshake, rather than upgrading and then closing with a
code, is deliberate and load-bearing in two ways. It means no connection
object, no queue and no writer task is ever created for a request that failed
authentication, so a refused caller cannot consume per-connection resources.
And it is the only form of refusal that microdot's in-process test client can
observe at all: that client's fake socket discards every outbound frame whose
opcode is not TEXT or BINARY, so a test asserting a close code through it
asserts on a frame the harness never delivered and cannot fail. An HTTP status
is checkable; a close code, on that path, is not.

Every refusal returns the same status and the same body. A response that
distinguished "no token" from "wrong token", or "bad Origin" from "bad Host",
would answer questions an unauthenticated caller should not be able to ask.
"""

import asyncio
import hashlib
import json
import sys
import time
import uuid
from pathlib import Path

from microdot import Response
from microdot.websocket import WebSocket, WebSocketError, websocket_upgrade

from .. import hosted_authority, observability, protocol, turn_context
from ..hosted_state import attribution
from ..refusal import Busy
from ..session.base import (
    AGENT_CONNECTING,
    AGENT_READY,
    AUTOMATION_SOURCES,
    CommandRefused,
    PauseChanged,
    TurnEnd,
    UnknownRequest,
    UserTurn,
)
from ..viewers import ViewerRegistry
from . import turn_inbox
from .turn_inbox import HOLD

# Inbound frame ceiling, and a line that must stay. Microdot's default,
# ``max_message_length = -1``, means "fall back to Request.max_body_length",
# and app.py sets that to 0 so every request body is streamed rather than
# buffered. An inherited ceiling of zero refuses every frame, so without this
# assignment a viewer's opening ``hello`` is rejected and the socket closes
# with nothing a test client can read off the wire.
#
# 4 MiB rather than something tighter because of one frame kind: the ``result``
# answering a product tool that captures the page's view (Mesh's
# ``capture_view``) carries a screenshot as a base64 data URL, and a
# 1568-pixel-wide render (Mesh's of a shaded part) does not fit
# in the few hundred kilobytes every other frame needs. The consequence of
# getting this wrong is worse than a large buffer: microdot raises
# ``WebSocketError('Message too large')`` on an oversized frame, which this
# route cannot answer, so the connection simply drops and the human's tab
# reconnects with no explanation. Mesh's ``static/js/commands.js`` keeps its own,
# smaller cap and re-encodes a capture until it fits, so a reply that would
# hit this limit is not supposed to be sent at all; this is the backstop.
MAX_WS_MESSAGE = 4 * 1024 * 1024

# How often every connected viewer is pinged.
HOSTED_AUTH_EXPIRED = 4401
_HOSTED_FRAME_OPS = {
    "hello": "project.read",
    "history": "project.read",
    "turn": "project.exec",
    "resend": "project.exec",
    "withdraw": "project.exec",
    "input_status": "project.exec",
    "interrupt": "project.exec",
    "command": "project.exec",
    "result": "project.exec",
    "error": "project.exec",
    "permission": "project.write",
    "form_answer": "project.exec",
    "pause": "project.write",
}
#
# This is what makes the browser's own liveness watchdog meaningful, and the
# two numbers are a pair: static/ws.js closes a socket that has delivered
# nothing for LIVENESS_TIMEOUT_MS, so without a ping this interval, an idle but
# perfectly healthy connection looks dead and gets closed and reopened on a
# loop. The watchdog there must stay at least twice this value, and says so.
#
# A dead-but-open socket is the case that needs it: a phone that slept or a
# tailnet that rekeyed leaves a connection whose readyState is still OPEN for
# minutes, with no close event, so the only way the page learns is by noticing
# that nothing is arriving any more.
PING_INTERVAL = 5.0
_REFUSED_BODY = "forbidden"
_REFUSED_STATUS = 403
_FILES_EVENT_KINDS = frozenset(("build_changed", "board_changed", "review_changed"))


def _files_event_allowed(frame):
    event = frame.get("event")
    return (
        isinstance(event, dict)
        and isinstance(event.get("kind"), str)
        and event["kind"] in _FILES_EVENT_KINDS
    )


def _files_frame_allowed(frame):
    return frame.get("type") == "ping" or (
        frame.get("type") == "event" and _files_event_allowed(frame)
    )


class _GrantSocket:
    """Enforce hosted expiry and, for files views, filter all outbound frames."""

    def __init__(self, ws, auth, human, files_view):
        self._ws = ws
        self._auth = auth
        self._human = human
        self._files_view = files_view

    @property
    def closed(self):
        return self._ws.closed

    @closed.setter
    def closed(self, value):
        self._ws.closed = value

    def __getattr__(self, name):
        return getattr(self._ws, name)

    async def send(self, data, *args):
        if args:
            if args == (self._ws.CLOSE,):
                await self._ws.send(data, *args)
            return
        if self._auth.expired(self._human):
            return
        if not self._files_view:
            await self._ws.send(data)
            return
        try:
            frame = json.loads(data)
        except (TypeError, ValueError):
            return
        if not isinstance(frame, dict):
            return
        kind = frame.get("type")
        if kind == "hello":
            session = frame.get("session")
            if not isinstance(session, dict) or "id" not in session:
                return
            data = json.dumps(
                {
                    "type": "hello",
                    "v": frame.get("v"),
                    "protocol": frame.get("protocol"),
                    "seq": frame.get("seq"),
                    "session": {"id": session["id"]},
                }
            )
        elif kind == "event":
            if not _files_event_allowed(frame):
                return
        elif kind != "ping":
            return
        await self._ws.send(data)


def _durable_identity(human, project_dir):
    """Scope browser drafts to the authenticated principal and actual project."""
    principal = attribution(human)
    login = getattr(human, "login", None)
    principal_key = (
        "principal:" + principal[0]
        if principal
        else "login:" + login
        if isinstance(login, str) and login
        else "local-token"
    )
    workspace = getattr(human, "workspace_id", None)
    project = getattr(human, "project_id", None)
    if isinstance(workspace, str) and workspace and isinstance(project, str) and project:
        identity = ["hosted", workspace, project]
    else:
        identity = ["local", str(Path(project_dir).resolve())]
    encoded = json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return principal_key, hashlib.sha256(encoded).hexdigest()


def refusal():
    """The one response every failed authentication check returns."""
    return Response(_REFUSED_BODY, _REFUSED_STATUS)


def host_is_allowed(req, allowed_hosts):
    """True if this request's ``Host`` header may name this server.

    An absent ``Host`` is allowed. HTTP/1.1 requires the header and every
    browser sends it, so absent means a non-browser client (curl, a test
    harness, a script), which is not the caller this check exists for. The
    caller it exists for is a browser that has been pointed at this server by
    a hostname whose DNS answer an attacker controls and has repointed at this
    address after the page loaded. That page's ``Origin`` is the attacker's
    own site, so the Origin check catches the browser case; this check catches
    the request that carries no Origin at all, and it applies to every route
    rather than only ``/ws``, because a rebound name can read ``/manifest``
    and write through ``/submit`` just as readily as it can open a socket.

    Comparison is against the literal set of spellings that can truthfully
    name this bind, with no parsing of the header. A parser would have to
    decide what to do with userinfo, a trailing dot, and unbalanced IPv6
    brackets, and each of those decisions is a chance to extract an address
    from a header that does not actually name it.
    """
    host = req.headers.get("Host")
    if host is None:
        return True
    return host in allowed_hosts


def register_ws(
    app,
    *,
    auth,
    token,
    allowed_hosts,
    registry,
    event_log,
    session_info,
    holder,
    hosted_frame_ops=None,
    recorder=None,
    browser_runtime_controls=True,
):
    """Register ``/ws`` on ``app``.

    ``auth`` is the app's ``identity.BrowserAuth``, the check every browser
    route makes; the ``Human`` it returns for the upgrade is the connection's
    (``conn.human``), and what the human does over it (a turn, a permission
    decision, the pause switch) is recorded with their login. ``token`` is the
    browser token the ``hello`` frame is checked against when the upgrade was
    authenticated by it. With neither a token nor an identity every ``/ws``
    request is refused. That is the safe reading rather than an inconvenient
    one: a socket nobody can authenticate is a socket that should not open.

    ``holder`` is the app's ``AgentHolder`` (``app.py``), read as each
    connection opens and as each frame arrives rather than once here: its
    ``session`` is the live session, ``None`` in viewer-only mode, and a
    connection or an agent frame (``turn``, ``interrupt``, ``permission``,
    ``set_model``, ``command``) reaching an app its idle timer closed resumes one first,
    and one reaching an app whose session went down (a failed start, a dead
    backend) replaces it (``holder.ensure(retry=True)``), so a reload after
    fixing what stopped the agent starts it again. Its ``bus`` is the
    ``ViewerBus`` holding the human's pause switch, handed on only while a
    session exists, since viewer-only
    mode has no agent tools to pause. The bus is read for the ``hello`` frame
    and written by an inbound ``pause`` frame; this module never calls
    through it, because a ``call`` originates with a tool, never with a
    socket.

    ``recorder`` is the hosted ``StateRecorder`` (``hosted_state.py``): a turn
    the human sends and a permission decision they make are also given to its
    injected sink, with their principal id and display snapshot. ``None``
    records nothing.
    """

    @app.get("/ws")
    async def ws_route(req):
        # Host is enforced for every route by app.py's before_request hook and
        # so has already passed by here. The upgrade is not a plain read, so a
        # tailnet login counts only with an Origin this server serves.
        # A plain GET (the page's refusal probe, static/ws.js) is authenticated
        # as the read it is, so the credential the page holds for reads decides
        # 403 (refused) from 400 (accepted, but no upgrade asked for).
        upgrade = "websocket" in req.headers.get("Upgrade", "").lower()
        human = auth.authenticate(req, "project.read", websocket=upgrade)
        if human is None:
            return refusal()

        ws = await websocket_upgrade(req)
        ws.max_message_length = MAX_WS_MESSAGE
        files_view = (
            auth.auth == "hosted" and getattr(human.hosted_claims, "view", "full") == "files"
        )
        if auth.auth == "hosted":
            ws = _GrantSocket(ws, auth, human, files_view)
        conn = None
        registered_files = []
        connections = observability.websocket_connections()

        def check_expiry():
            if auth.auth == "hosted" and auth.expired(human):
                raise asyncio.TimeoutError

        async def before_expiry(awaitable):
            claims = human.hosted_claims if auth.auth == "hosted" else None
            timeout = (
                max(0, claims.exp - time.time())
                if claims is not None
                else (0 if auth.auth == "hosted" else None)
            )
            return await asyncio.wait_for(awaitable, timeout=timeout)

        connections.inc()
        try:
            # After the upgrade, so the page's plain-HTTP refusal probe
            # (static/ws.js) is never counted. Not an interaction: a page
            # connecting only looks, and starts no agent and keeps none open
            # (an interaction starts it: a turn, an interrupt, a permission
            # decision, a model switch). The agent is the project's, not the
            # page's.
            session = holder.session
            bus = holder.bus if (session is not None or getattr(holder, "closed", False)) else None
            # Greeting and replay both happen before the connection is
            # registered, and that order is load-bearing. Registering starts a
            # writer task that also sends on this socket, and a replayed event
            # carries an older seq than anything live: if a replay frame were
            # written from here while that writer was draining a live
            # broadcast, the client could see an older seq after a newer one,
            # move its resync position backwards, and replay the same events
            # again on its next reconnect. With nothing registered yet, there
            # is no second writer for those frames to race.
            # The agent's status is read from the session itself, not the
            # snapshot session_info took at startup: the page takes the status,
            # and the active failure, from this frame and from live events
            # only (a replayed one may be an earlier process's). A turn error
            # can remain active while the backend itself is still ready.
            agent = session.agent_status() if session is not None else None
            agent = agent or session_info.get("agent", "unavailable")
            greeting = protocol.build_hello(
                event_log.current_seq,
                session_info["id"],
                session_info.get("sdk_session_id"),
                session_info["cwd"],
                agent,
                paused=bus.paused if bus is not None else False,
                model=session_info.get("model"),
                steers=session_info.get("steers", False),
                agent_error=session_info.get("agent_error"),
                usage=session_info.get("usage"),
                upload_actions=session_info.get("upload_actions"),
                models=session_info.get("models"),
                resolved_runtime=session_info.get("resolved_runtime"),
            )
            # Capture this alongside the greeting's sequence, before the
            # send can yield to an append. Catchup delivers later changes.
            greeting["compaction"] = event_log.last_compaction
            greeting["durable_inputs"] = bool(
                bus is not None and getattr(bus, "durable_enabled", False)
            )
            greeting["durable_principal"], greeting["durable_project"] = _durable_identity(
                human, session_info["cwd"]
            )
            feed = getattr(registry, "hosted_feed", None)
            if bus is not None and getattr(bus, "durable_enabled", False):
                bus.durable_inbox.resume_recovery()
            if feed is not None:
                greeting["hosted_feed"] = True

            async def register_files(hello_frame):
                viewer = hello_frame.get("viewer") or {}
                check_expiry()
                registered_files.append(
                    await registry.add(
                        ws,
                        tab_id=viewer.get("tab_id"),
                        human=human,
                        eligible=False,
                        frame_filter=_files_frame_allowed,
                    )
                )

            await before_expiry(ws.send(json.dumps(greeting)))
            check_expiry()
            # The hello's token is checked only when the token opened the
            # socket: a page signed in by its tailnet login may hold none.
            feed_locked = False
            try:
                hello = await before_expiry(
                    _greet(
                        ws,
                        event_log,
                        token if human.login is None else None,
                        session_info["id"],
                        hello_seq=greeting["seq"],
                        hosted_feed=feed,
                        check_expiry=check_expiry,
                        files_view=files_view,
                        register_files=register_files if files_view and feed is None else None,
                    )
                )
                feed_locked = feed is not None and hello is not None
                if hello is None:
                    return Response.already_handled
                viewer = hello.get("viewer") or {}
                check_expiry()
                if files_view and feed is None:
                    conn = registered_files[0]
                elif files_view:
                    conn = await before_expiry(
                        registry.add(
                            ws,
                            tab_id=viewer.get("tab_id"),
                            human=human,
                            eligible=False,
                            frame_filter=_files_frame_allowed,
                        )
                    )
                else:
                    conn = await before_expiry(
                        registry.add(ws, tab_id=viewer.get("tab_id"), human=human)
                    )
            finally:
                if feed_locked:
                    feed.lock.release()
            await _serve_connection(
                ws,
                conn,
                registry,
                event_log,
                None if auth.auth == "hosted" else token,
                holder,
                auth,
                human,
                hosted_frame_ops or {},
                recorder,
                browser_runtime_controls,
                history_session_id=session_info["id"],
            )
        except asyncio.TimeoutError:
            await protocol.close_with_code(ws, HOSTED_AUTH_EXPIRED, "hosted delegation expired")
        except (WebSocketError, ConnectionError, asyncio.IncompleteReadError):
            # The peer closed, vanished (a reset or broken pipe as this
            # sends or reads, or the stream ending mid-frame: a tab killed,
            # a phone off the network), or sent a frame microdot could not
            # read. Not an error worth reporting: a browser tab going away is
            # the ordinary end of every connection, and letting one of these
            # escape would log a traceback and a 500 for it.
            pass
        finally:
            connections.dec()
            if conn is None and registered_files:
                conn = registered_files[0]
            if conn is not None:
                conn.closed = True
                await registry.remove(conn)
        return Response.already_handled


def _token_is_allowed(req, token):
    """Constant-time check of the ``t`` query parameter against the run's token.

    The token travels as a query parameter for exactly one reason: a browser
    cannot set headers on a WebSocket handshake, so a header is not available
    on the only route that needs this. It stays out of our own stderr because
    the access log prints ``req.path``, which microdot splits from the query
    string, and never ``req.query_string``.

    A missing token is compared against the configured one anyway rather than
    returning early, so the refusal path costs the same either way and a
    missing token cannot be told apart from a wrong one.

    A request supplying ``t`` more than once is refused outright rather than
    resolved. ``req.args`` is a MultiDict whose lookup returns the first value,
    so ``?t=<real>&t=wrong`` would otherwise authenticate: that is fine on its
    own, since a caller who already knows the token gains nothing, but it means
    the answer to "which value counts" is a property of one parser. Anything in
    front of this server, a reverse proxy or ``tailscale serve``, may pick the
    other one, and a check whose result depends on which component looked is a
    check waiting to disagree with itself. One value, or no.
    """
    if not token:
        return False
    supplied_values = (
        req.args.getlist("t")
        if hasattr(req.args, "getlist")
        else [req.args["t"]]
        if "t" in req.args
        else []
    )
    if len(supplied_values) > 1:
        return False
    supplied = supplied_values[0] if supplied_values else ""
    return _constant_time_equal(supplied, token)


def _constant_time_equal(a, b):
    import hmac

    return hmac.compare_digest(
        a.encode("utf-8", "surrogatepass"), b.encode("utf-8", "surrogatepass")
    )


def _origin_is_allowed(req, allowed_origins):
    """True if this request's ``Origin`` is one this bind serves.

    An absent ``Origin`` is allowed, and the reason is specific: a browser
    always sends one on a WebSocket handshake, so absent means a non-browser
    client, which still has to present the token. (A tailnet login needs an
    ``Origin`` on the handshake; ``identity.BrowserAuth`` says why.) The threat
    this check exists for is a page the human happens to visit opening a socket
    to this server, and that page cannot suppress its own ``Origin``.

    This is not redundant with the token. **A WebSocket handshake is not
    subject to the same-origin policy**, so a malicious page can open this
    socket cross-origin and read every reply; without this check, the only
    thing between such a page and an agent with shell access would be whether
    the token ever appeared somewhere a page could read.

    Membership is exact. Prefix or substring matching would accept
    ``http://127.0.0.1`` (a truncation) and
    ``http://evil.example/http://127.0.0.1:8765`` (a containment), neither of
    which is a value this server ever issued.
    """
    origin = req.headers.get("Origin")
    if origin is None:
        return True
    return origin in allowed_origins


async def _greet(
    ws,
    event_log,
    token,
    session_id=None,
    hello_seq=None,
    hosted_feed=None,
    files_view=False,
    register_files=None,
    check_expiry=lambda: None,
):
    """Read the client's ``hello`` and answer it, before any writer exists.

    Returns the hello frame, or ``None`` if the connection was closed here, in
    which case the caller must not register it. Nothing else is read: a client
    that sends some other frame first is answered with a refusal and asked
    again, because ``hello`` is what carries the resync position and there is
    nothing useful to do without it.

    ``token`` is what the hello's ``token`` must equal: the browser token, for
    a socket the token opened. ``None`` checks nothing, for a socket a tailnet
    login opened, whose page may hold no token at all.

    A new client opting in with ``history_turns`` receives a bounded page,
    followed by catchup above that page's fixed snapshot. A matching-session
    reconnect with a positive cursor always uses ordinary replay, even when
    it missed more turns than a page. Older clients retain full replay.
    Catchup finishes with an in-memory empty snapshot: that final round has
    no await, and registration starts synchronously before its first await,
    so there is no unregistered gap in which an appended event can be lost.
    Already-scheduled duplicate broadcasts are deduplicated by the client.

    A client that connects and then says nothing is never registered, so it
    receives no events and consumes no writer task. That is the right outcome
    rather than an oversight: it is not a viewer until it identifies itself,
    and replay from its ``last_seq`` covers everything it misses in the gap.
    """
    while True:
        raw = await ws.receive()
        check_expiry()
        frame = await _parse(ws, raw)
        if frame is None:
            continue
        if frame is _CLOSED:
            return None
        if frame["type"] != "hello":
            await ws.send(
                json.dumps(
                    protocol.build_refused("expected a hello frame first, got %s" % frame["type"])
                )
            )
            continue
        # The token is re-checked here even though the query parameter already
        # authenticated the connection. It costs one comparison, and a hello
        # whose token disagrees with the one that opened the socket is a
        # confused or hostile client either way.
        if token is not None and not _constant_time_equal(frame.get("token") or "", token):
            await protocol.close_with_code(
                ws, protocol.CLOSE_VERSION_MISMATCH, "hello token does not match"
            )
            return None
        position = frame.get("last_seq")
        if frame.get("session_id") != session_id:
            position = None
        frame_hello = frame
        if hosted_feed is not None:
            await hosted_feed.lock.acquire()
            try:
                check_expiry()
            except asyncio.TimeoutError:
                hosted_feed.lock.release()
                raise
            position = position if type(position) is int and position >= 0 else 0
            cursor = 0
            frames = []
            try:
                while True:
                    page = await hosted_feed.replay(cursor)
                    check_expiry()
                    for record in page["events"]:
                        payload = record["payload"]
                        if record["kind"] == "ember.interrupted":
                            frames.append(
                                (
                                    payload.get("native_sequence", 0),
                                    {
                                        "type": "hosted_interrupted",
                                        "event_id": record["event_id"],
                                        "turn": payload["turn"],
                                        "reason": payload["reason"],
                                        "durable": True,
                                    },
                                )
                            )
                            continue
                        seq = payload["native_sequence"]
                        if seq > position:
                            frame = protocol.build_event(seq, payload["event"]["event"])
                            frame["durable"] = True
                            frame["provisional"] = payload["provisional"]
                            frames.append((seq, frame))
                    next_cursor = page["cursor"]
                    if next_cursor <= cursor:
                        break
                    cursor = next_cursor
                # Streamed text is not journaled (its record is the agent's session file):
                # what this process streamed comes from its own log, in sequence order.
                central = {seq for seq, _ in frames}
                for seq, wire in event_log.replay(position).events:
                    if wire.get("kind") == "text_delta" and seq not in central:
                        frames.append((seq, protocol.build_event(seq, wire)))
                frames.sort(key=lambda item: item[0])
                for _, frame in frames:
                    check_expiry()
                    await ws.send(json.dumps(frame))
                return frame_hello
            except (asyncio.CancelledError, asyncio.TimeoutError):
                hosted_feed.lock.release()
                raise
            except Exception:
                hosted_feed.lock.release()
                await ws.send(
                    json.dumps(
                        protocol.build_refused(
                            "Hosted feed replay is unavailable; conversation history was not loaded."
                        )
                    )
                )
                return None
        if files_view:
            # The page refetches on the server hello. Catch up only from that
            # snapshot, without reading or exposing the conversation history.
            position = hello_seq
            while True:
                replay = event_log.replay_recent(position)
                if replay.truncated:
                    await protocol.close_with_code(ws, protocol.CLOSE_OVERFLOW, "retry catchup")
                    return None
                position = replay.through
                if not replay.events:
                    if register_files is not None:
                        check_expiry()
                        await register_files(frame)
                    return frame
                for seq, event_wire in replay.events:
                    check_expiry()
                    await ws.send(json.dumps(protocol.build_event(seq, event_wire)))
        recent = frame.get("history_turns")
        reconnect = (
            frame.get("session_id") == session_id
            and type(position) is int
            and 0 < position <= event_log.current_seq
        )
        if recent is not None and not reconnect:
            # Capture the fallback cursor before a worker can run. An
            # unavailable history must not accidentally trigger full replay.
            fallback = event_log.history_pending(compaction_after=hello_seq)
            position = fallback.through
            try:
                page = await event_log.history_async(limit=recent, compaction_after=hello_seq)
                check_expiry()
            except ValueError as exc:
                check_expiry()
                await ws.send(
                    json.dumps(protocol.build_history_page(session_id, fallback, initial=True))
                )
                check_expiry()
                await ws.send(
                    json.dumps(
                        protocol.build_history_error(
                            session_id, None, str(exc), initial=True, through=position
                        )
                    )
                )
            else:
                position = page.through
                await ws.send(
                    json.dumps(protocol.build_history_page(session_id, page, initial=True))
                )
        told = False
        while True:
            replay = await event_log.replay_async(position)
            check_expiry()
            position = replay.through
            if not replay.events and not replay.truncated:
                return frame
            for seq, event_wire in replay.events:
                check_expiry()
                await ws.send(json.dumps(protocol.build_event(seq, event_wire)))
            if replay.truncated and not told:
                check_expiry()
                told = True
                await ws.send(
                    json.dumps(
                        protocol.build_refused(
                            "the history before this point is no longer kept, so it is not shown"
                        )
                    )
                )


#: Returned by _parse when it has already closed the connection.
_CLOSED = object()


async def _parse(ws, raw):
    """Parse and validate one inbound frame.

    Returns the frame, None if it was refused and the connection continues, or
    ``_CLOSED`` if the version mismatch ended it. A protocol-version mismatch
    is the one failure that ends a connection with a coded close rather than an
    HTTP status, because by definition it is discovered after the handshake:
    the version is inside a frame. 4400 is what separates a stale cached page
    from a newer server.
    """
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        await ws.send(json.dumps(protocol.build_refused("frame is not valid JSON")))
        return None
    try:
        ok, result = protocol.validate_inbound(parsed)
    except protocol.ProtocolVersionMismatch as mismatch:
        await protocol.close_with_code(
            ws,
            protocol.CLOSE_VERSION_MISMATCH,
            "protocol version %s, this server speaks %d"
            % (mismatch.args[0] if mismatch.args else "?", protocol.PROTOCOL_VERSION),
        )
        return _CLOSED
    if not ok:
        await ws.send(json.dumps(protocol.build_refused(result)))
        return None
    return result


#: The frames that need a session, which one reaching an idle-closed app
#: resumes first.
_AGENT_FRAMES = frozenset(
    (
        "turn",
        "resend",
        "withdraw",
        "input_status",
        "interrupt",
        "permission",
        "form_answer",
        "set_model",
        "command",
    )
)


async def _serve_connection(
    ws,
    conn,
    registry,
    event_log,
    token,
    holder,
    auth=None,
    human=None,
    frame_ops=None,
    records=None,
    browser_runtime_controls=True,
    history_session_id=None,
):
    """Read and dispatch frames until the peer goes away.

    Every frame this sends is either a ``refused``, which carries no seq, or a
    terminal coded close. Neither has an ordering relationship with the events
    the connection's writer task is draining onto the same socket, so writing
    them from here cannot reorder anything the client tracks. Frames cannot
    interleave mid-frame either: microdot's ``awrite`` is a single
    ``StreamWriter.write`` of the whole frame followed by a ``drain``, and
    ``write`` buffers synchronously.

    The session each frame goes to is the holder's at that moment, so a
    session resumed while this connection was open is the one it reaches.
    """
    dispatches = set()

    def remaining():
        if auth is None or auth.auth != "hosted":
            return None
        claims = human.hosted_claims if human is not None else None
        return max(0, claims.exp - time.time()) if claims is not None else 0

    while True:
        try:
            raw = await asyncio.wait_for(ws.receive(), timeout=remaining())
        except asyncio.TimeoutError:
            await protocol.close_with_code(ws, HOSTED_AUTH_EXPIRED, "hosted delegation expired")
            return
        frame = await _parse(ws, raw)
        if frame is None:
            continue
        if frame is _CLOSED:
            return
        kind = frame["type"]
        if (
            auth is not None
            and auth.auth == "hosted"
            and getattr(human.hosted_claims, "view", "full") == "files"
        ):
            continue
        hosted = auth is not None and auth.auth == "hosted"
        if hosted:
            operation = _HOSTED_FRAME_OPS.get(kind)
            if operation is None and protocol.is_product_frame(kind):
                operation = (frame_ops or {}).get(kind)
            if operation is None or not auth.permits(human, operation):
                if auth.expired(human):
                    await protocol.close_with_code(
                        ws, HOSTED_AUTH_EXPIRED, "hosted delegation expired"
                    )
                    return
                await ws.send(
                    json.dumps(protocol.build_refused("operation not granted for this frame"))
                )
                continue
        if kind == "set_model" and not browser_runtime_controls:
            await ws.send(
                json.dumps(
                    protocol.build_refused(
                        "model selection is configured by the operator, not in the browser"
                    )
                )
            )
            continue
        bus = getattr(holder, "bus", None)
        job = getattr(bus, "runtime", "resident") == "job"
        admission = None
        admission_id = (
            frame.get("client_id")
            if kind == "turn"
            else frame.get("new_client_id")
            if kind == "resend"
            else None
        )
        if bus is not None and getattr(bus, "durable_enabled", False) and admission_id is not None:
            admissions = getattr(bus, "_input_admissions", None)
            if admissions is None:
                admissions = bus._input_admissions = {}
            admission = asyncio.get_running_loop().create_future()
            admissions.setdefault(admission_id, set()).add(admission)
        if not job and bus is not None and kind == "interrupt":
            bus.resident_cancel_generation = getattr(bus, "resident_cancel_generation", 0) + 1
        if job and bus is not None and kind == "interrupt":
            turn_inbox.note_user_interrupt(bus)
            stop = hosted_authority.interrupt(bus, holder.session)
            barrier = turn_inbox.chain_stop(bus, stop, turn_inbox.stop_for(bus, _INTERRUPTED))
            barrier.add_done_callback(_report_dispatch_failure)
            continue
        tracked = job and bus is not None
        if tracked and not hosted_authority.enter_frame(bus):
            await ws.send(json.dumps(protocol.build_refused("worker checkpoint is in progress")))
            continue
        scope_bus = bus
        if tracked and kind == "turn":
            hosted_authority.FENCE.set((scope_bus, scope_bus.hosted_cancel_generation))
        local_activity = not job and kind in _AGENT_FRAMES
        generation = getattr(bus, "resident_cancel_generation", 0)

        def turn_is_current(
            check_expiry=True, bus=bus, generation=generation, hosted=hosted, job=job
        ):
            return (not check_expiry or not hosted or not auth.expired(human)) and (
                job or bus is None or getattr(bus, "resident_cancel_generation", 0) == generation
            )

        if local_activity:
            holder.enter_activity_frame()

        async def execute(
            frame=frame,
            kind=kind,
            turn_is_current=turn_is_current,
            bus=bus,
        ):
            durable = bus is not None and getattr(bus, "durable_enabled", False)
            if kind == "turn" and bus is not None and not durable:
                try:
                    await turn_inbox.wait_for_stop(bus)
                except Exception:
                    await _refuse(ws, frame.get("client_id"), "the previous stop did not complete")
                    return
            if kind in _AGENT_FRAMES and not (
                durable and kind in ("turn", "resend", "withdraw", "input_status")
            ):
                await holder.ensure(retry=True)
                durable = bus is not None and getattr(bus, "durable_enabled", False)
            if durable:
                await recover_durable(bus, registry)
            if kind == "turn" and not durable and not turn_is_current():
                await _refuse(ws, frame.get("client_id"), _INTERRUPTED)
                return
            session = holder.session
            current_bus = (
                holder.bus
                if (session is not None or getattr(holder, "closed", False) or durable)
                else None
            )
            await _dispatch(
                ws,
                conn,
                registry,
                event_log,
                token,
                frame,
                session,
                current_bus,
                records,
                browser_runtime_controls,
                history_session_id=history_session_id,
                turn_guard=turn_is_current if kind == "turn" else None,
            )

        async def bounded_dispatch(execute=execute):
            try:
                await asyncio.wait_for(execute(), timeout=remaining())
                return True
            except asyncio.TimeoutError:
                await protocol.close_with_code(ws, HOSTED_AUTH_EXPIRED, "hosted delegation expired")
                return False

        try:
            if (
                (kind == "turn" and (tracked or hosted))
                or (
                    kind in ("turn", "resend", "withdraw", "input_status")
                    and getattr(bus, "durable_enabled", False)
                )
                or (kind == "interrupt" and not job)
            ):

                async def background_turn(
                    tracked=tracked,
                    local_activity=local_activity,
                    bus=scope_bus,
                    execute=execute,
                    admission=admission,
                    admission_id=admission_id,
                ):
                    try:
                        await execute()
                    finally:
                        if local_activity:
                            holder.leave_activity_frame()
                        if tracked:
                            hosted_authority.leave_frame(bus)
                        if admission is not None:
                            pending = bus._input_admissions.get(admission_id, set())
                            pending.discard(admission)
                            if not pending:
                                bus._input_admissions.pop(admission_id, None)
                            if not admission.done():
                                admission.set_result(None)

                task = asyncio.ensure_future(background_turn())
                if kind == "interrupt" and bus is not None:
                    barrier = turn_inbox.chain_stop(bus, task)
                    barrier.add_done_callback(_report_dispatch_failure)
                tracked = False
                local_activity = False
                dispatches.add(task)
                task.add_done_callback(dispatches.discard)
                task.add_done_callback(_report_dispatch_failure)
            elif not await bounded_dispatch():
                return
        finally:
            if local_activity:
                holder.leave_activity_frame()
            if tracked:
                hosted_authority.leave_frame(scope_bus)


def _report_dispatch_failure(task):
    if not task.cancelled() and task.exception() is not None:
        sys.stderr.write("warning: a turn frame failed: %r\n" % (task.exception(),))


async def _dispatch(
    ws,
    conn,
    registry,
    event_log,
    token,
    frame,
    session=None,
    bus=None,
    records=None,
    browser_runtime_controls=True,
    history_session_id=None,
    turn_guard=None,
):
    """Route one validated inbound frame."""
    kind = frame["type"]
    if kind == "set_model" and not browser_runtime_controls:
        await ws.send(
            json.dumps(
                protocol.build_refused(
                    "model selection is configured by the operator, not in the browser"
                )
            )
        )
        return
    if kind == "history":
        if getattr(registry, "hosted_feed", None) is not None:
            await ws.send(
                json.dumps(
                    protocol.build_history_error(
                        history_session_id,
                        frame["before"],
                        "Hosted history is replayed from the durable feed.",
                    )
                )
            )
            return
        requested = frame["before"]
        if frame["session_id"] != history_session_id:
            await ws.send(
                json.dumps(
                    protocol.build_history_error(
                        frame["session_id"], requested, "history session does not match"
                    )
                )
            )
            return
        initial = requested is None
        fallback = event_log.history_pending() if initial else None
        try:
            page = await event_log.history_async(requested, frame.get("limit", 20))
        except ValueError as exc:
            if initial:
                await ws.send(
                    json.dumps(
                        protocol.build_history_page(history_session_id, fallback, initial=True)
                    )
                )
            await ws.send(
                json.dumps(
                    protocol.build_history_error(
                        history_session_id,
                        requested,
                        str(exc),
                        initial=initial,
                        through=fallback.through if initial else None,
                    )
                )
            )
        else:
            await ws.send(
                json.dumps(
                    protocol.build_history_page(
                        history_session_id, page, initial=initial, requested_before=requested
                    )
                )
            )
        return
    if kind == "hello":
        # The opening hello is answered by _greet, before this connection was
        # registered. A second one is not a resync request: replaying from here
        # would write older seqs onto a socket whose writer task is draining
        # newer ones. It is treated as interaction, which re-elects this viewer
        # as the primary, and refused with that said plainly.
        await registry.touch(conn)
        await ws.send(
            json.dumps(
                protocol.build_refused(
                    "hello was already answered; reconnect to resync from a last_seq"
                )
            )
        )
        return
    if kind in ("result", "error"):
        registry.resolve_call(conn, frame)
        return
    if protocol.is_product_frame(kind):
        # The product's page reporting its own state (Mesh's ``state``: camera,
        # visibility, selection, mode). The agent layer does nothing with its
        # content; receiving one is interaction with this tab, which re-elects
        # it as the primary viewer.
        await registry.touch(conn)
        return
    if kind == "pause":
        if bus is None:
            # Viewer-only: there are no agent tools to pause, so a control that
            # appeared to work would be worse than one that says so.
            await ws.send(
                json.dumps(
                    protocol.build_refused(
                        "this server is running viewer-only, so there are no agent tools to pause"
                    )
                )
            )
            return
        await registry.touch(conn)
        if not bus.set_paused(frame["paused"]):
            # Already in that state, which two tabs racing the same control
            # produce routinely. Nothing changed, so nothing is announced: an
            # event per redundant click would make every other tab re-render for
            # no reason.
            return
        await bus.notify_pause(bus.paused, conn.human)
        # Announced to every viewer, not answered to this one, because the
        # switch is one property of the server and each tab has a control
        # showing it. Through the log, so the seq stays part of the one
        # monotonic stream a reconnecting client replays from, and scheduled
        # behind any broadcast a session has already scheduled, so it reaches
        # each page in seq order (see ViewerRegistry._broadcast_primary).
        event = PauseChanged(paused=bus.paused, by=_login(conn))
        seq = event_log.append(event)
        await asyncio.ensure_future(registry.broadcast(protocol.build_event(seq, event.to_wire())))
        return
    durable = (
        getattr(bus, "durable_inbox", None) if getattr(bus, "durable_enabled", False) else None
    )
    if durable is not None and kind == "input_status":
        durable.resume_recovery()
        try:
            while True:
                admissions = tuple(
                    getattr(bus, "_input_admissions", {}).get(frame["client_id"], ())
                )
                if not admissions:
                    break
                await asyncio.gather(*(asyncio.shield(item) for item in admissions))
            await durable.log.await_publication_recovery()
            async with bus.turn_submission_lock:
                status = await durable.status(frame["client_id"])
                if status is None:
                    response = protocol.build_input_state(
                        frame["client_id"],
                        "acceptance_uncertain",
                        reason="The input is not in the log; an earlier connection may still deliver it.",
                    )
                else:
                    original, state, turn, bound, reason, seq = status
                    response = protocol.build_input_state(
                        frame["client_id"],
                        "accepted" if state in ("pending", "sent") else state,
                        seq,
                        reason,
                    )
                    response.update(
                        turn=turn if bound and turn is not None else original["turn"],
                        blocks=original["blocks"],
                        unbound=bound and turn is None,
                    )
                    if frame["client_id"] in getattr(bus, "_interrupt_uncertain", set()):
                        response["interrupt_uncertain"] = True
                    if frame["client_id"] in getattr(bus, "_resend_available", set()):
                        response["resend_available"] = True
                await ws.send(json.dumps(response))
        except OSError:
            await ws.send(
                json.dumps(
                    protocol.build_input_state(
                        frame["client_id"],
                        "acceptance_uncertain",
                        reason="Storage is unavailable; acceptance cannot yet be confirmed.",
                    )
                )
            )
        return
    if durable is not None and kind in ("resend", "withdraw"):
        async with bus.turn_submission_lock:
            found = await durable.lookup(frame["client_id"])
            if found is None:
                await _refuse(
                    ws,
                    frame.get("new_client_id", frame["client_id"]),
                    "input not found in this session",
                )
                return
            original, state = found
            if kind == "withdraw":
                if state != "pending":
                    await _refuse(ws, frame["client_id"], "only a pending input can be withdrawn")
                    return
                seq = await durable.outcome(frame["client_id"], "input_withdrawn")
                event = {"kind": "input_withdrawn", "client_id": frame["client_id"]}
                await registry.broadcast(protocol.build_event(seq, event))
                await ws.send(
                    json.dumps(protocol.build_input_state(frame["client_id"], "withdrawn", seq))
                )
                return
            if state not in ("delivery_uncertain", "submitted", "withdrawn") and not (
                state == "sent"
                and frame["client_id"] in getattr(bus, "_interrupt_uncertain", set())
            ):
                await _refuse(ws, frame["new_client_id"], "this input cannot be resent")
                return
            if (
                state == "submitted"
                and frame["client_id"] not in getattr(bus, "_interrupt_uncertain", set())
                and frame["client_id"] not in getattr(bus, "_resend_available", set())
                and not await durable.submission_interrupted(frame["client_id"])
            ):
                await _refuse(ws, frame["new_client_id"], "the submitted input was not interrupted")
                return
        frame = {"type": "turn", "blocks": original["blocks"], "client_id": frame["new_client_id"]}
        kind = "turn"
    if durable is not None and kind == "turn":
        await _accept_durable(ws, conn, registry, bus, frame)
        return
    if kind in _AGENT_FRAMES:
        if session is None:
            # Viewer-only: the frames are still defined and validated so one
            # browser build works against both modes, and answering with a
            # reason is what stops a chat pane waiting forever on a turn
            # nothing will ever process.
            await ws.send(
                json.dumps(
                    protocol.build_refused(
                        "this server is running viewer-only, so %s frames are not served" % kind,
                        frame.get("client_id"),
                    )
                )
            )
            return
        await registry.touch(conn)
        # Handed to the session and not awaited for a result: a turn produces
        # events, which arrive over this same socket through the registry, and
        # blocking this connection's read loop on the whole turn would stop it
        # reading the interrupt frame that ends it.
        if kind == "turn":
            await _submit_turn(
                ws,
                conn,
                registry,
                event_log,
                frame,
                session,
                bus,
                records,
                turn_guard=turn_guard,
            )
            return
        try:
            if kind == "interrupt":
                if durable is None:
                    turn_inbox.note_user_interrupt(bus)
                    await turn_inbox.stop_for(bus, _INTERRUPTED)
                    await session.interrupt()
                else:
                    async with _input_boundary(bus):
                        turn = bus.turn
                        ident = await _interrupt_intent(durable, turn)
                        turn_inbox.note_user_interrupt(bus)
                        restored = await session.interrupt()
                        if not restored:
                            await _recover_interrupts(bus)
                        else:
                            entries = []
                            for queue, messages in (
                                ("steering", restored.steering),
                                ("follow_up", restored.follow_up),
                            ):
                                for item in messages:
                                    blocks = []
                                    if item.text:
                                        blocks.append({"type": "text", "text": item.text})
                                    blocks.extend(item.images or ())
                                    entries.append({"queue": queue, "blocks": blocks})
                            await _complete_interrupt(
                                durable,
                                ident,
                                turn,
                                entries,
                                images_dropped=bool(getattr(restored, "images_dropped", False)),
                                truncated=bool(getattr(restored, "truncated", False)),
                            )
            elif kind == "set_model":
                await session.set_model(frame["model"])
            elif kind == "command":
                await _run_command(ws, frame, session, bus)
            elif kind == "form_answer":
                answer_form = getattr(session, "answer_form", None)
                if answer_form is None:
                    await ws.send(
                        json.dumps(
                            protocol.build_refused("this agent does not ask forms to answer")
                        )
                    )
                    return
                try:
                    await answer_form(
                        frame["request_id"],
                        None if frame.get("cancelled") else frame["data"],
                        by=_login(conn),
                    )
                except ValueError as exc:
                    await ws.send(
                        json.dumps(protocol.build_refused("the form answer was refused: %s" % exc))
                    )
            else:
                request_id = frame["request_id"]
                tool = _pending_tool(bus, request_id) if records is not None else None
                await session.decide_permission(
                    request_id,
                    frame["decision"],
                    frame.get("message", ""),
                    by=_login(conn),
                )
                if records is not None:
                    await records.permission_decision(
                        conn.human,
                        request_id,
                        frame["decision"],
                        frame.get("message", ""),
                        tool=tool,
                    )
        except UnknownRequest:
            # Ordinary, not a failure: two tabs held one card and this is the
            # one that lost, or the request expired before the click landed.
            # Answered with what actually happened rather than with the generic
            # message below, because "already decided" tells the human their
            # click changed nothing, which is the whole point of replying.
            await ws.send(
                json.dumps(
                    protocol.build_refused(
                        "that %s was already %s, by another view or by expiring; this %s "
                        "was not applied"
                        % (
                            ("form", "answered", "answer")
                            if kind == "form_answer"
                            else ("permission request", "decided", "decision")
                        )
                    )
                )
            )
        except Exception as exc:
            if kind == "interrupt" and durable is not None:
                task = getattr(bus, "_interrupt_reconcile_task", None)
                if task is None or task.done():
                    bus._interrupt_reconcile_task = asyncio.create_task(_reconcile_interrupt(bus))
            # A session that fails must not take the socket with it: the viewer
            # half of this page keeps working whatever the agent does.
            sys.stderr.write("warning: session could not handle a %s frame: %r\n" % (kind, exc))
            await ws.send(
                json.dumps(
                    protocol.build_refused(
                        "the agent could not handle that %s frame; see the server output" % kind
                    )
                )
            )
        return
    await ws.send(json.dumps(protocol.build_refused("unhandled frame type: %s" % kind)))


#: Where each ``command`` frame's name goes on a session: an optional member
#: (``AgentSession``'s docstring), so a backend without it refuses the command.
_COMMAND_METHODS = {"compact": "compact_conversation", "clear": "clear_conversation"}


async def _run_command(ws, frame, session, bus):
    """Run one built-in slash command (``/compact``, ``/clear``) on the session.

    Never a turn: it is not counted by ``ViewerBus.begin_turn``, not logged as
    a ``user_turn`` and not put in the durable inbox, so no backend sees it as
    model input. Whatever it does is announced by the events the session
    emits (``Compaction``, ``SessionReset``); the only reply made here is a
    ``refused`` frame, with the command's name, when it cannot run. A hosted
    job's conversation is the central feed's to keep, so a command that would
    change it from the page is refused there.
    """
    name = frame["name"]

    async def refuse(reason):
        await ws.send(json.dumps(protocol.build_refused(reason, command=name)))

    if getattr(bus, "runtime", "resident") == "job":
        await refuse("/%s is not available in a hosted conversation" % name)
        return
    method = getattr(session, _COMMAND_METHODS[name], None)
    if method is None:
        await refuse("/%s is not supported by this backend" % name)
        return
    arguments = (frame.get("args", ""),) if name == "compact" else ()
    try:
        # Under the lock a turn's admission holds, so a message arriving as the
        # command starts is queued behind it by the session, not raced against it.
        if bus is not None:
            async with bus.turn_submission_lock:
                await method(*arguments)
        else:
            await method(*arguments)
    except CommandRefused as exc:
        await refuse(str(exc))


async def submit_internal_turn(
    frame, human, *, holder, registry, event_log, records=None, automation_source=None
):
    """Submit a server-authenticated task under the installed worker grant.

    This entry point is not exposed on the WebSocket. The caller must obtain
    the task and principal from the authenticated hosted control plane.
    ``automation_source`` (one of ``AUTOMATION_SOURCES``) marks a task the
    platform started rather than a person's message, such as a turn carried
    on after the platform cut it off: its ``user_turn`` carries the source and
    no sender, and it still runs under ``human``'s authority.
    """
    from types import SimpleNamespace

    from ..identity import Human

    bus = holder.bus
    worker = getattr(bus, "hosted_worker", None)
    if (
        getattr(bus, "runtime", "resident") != "job"
        or worker is None
        or not isinstance(human, Human)
        or human.hosted_claims is not None
        or (human.principal_id, human.workspace_id, human.project_id) != worker[:3]
    ):
        raise ValueError("task principal does not match the installed worker grant")
    if getattr(registry, "hosted_feed", None) is None:
        raise ValueError("internal task turns require a hosted durable feed")
    try:
        ok, validated = protocol.validate_inbound(frame)
    except protocol.ProtocolVersionMismatch as exc:
        raise ValueError("protocol version mismatch") from exc
    if not ok:
        raise ValueError(validated)
    if validated["type"] != "turn":
        raise ValueError("internal task must be a turn frame")
    if automation_source is not None and automation_source not in AUTOMATION_SOURCES:
        raise ValueError("unsupported automatic turn source")

    class Refusal:
        async def send(self, raw):
            raise ValueError(json.loads(raw)["reason"])

    if not hosted_authority.enter_frame(bus):
        raise ValueError("worker checkpoint is in progress")
    fence = hosted_authority.FENCE.set((bus, bus.hosted_cancel_generation))
    generation = hosted_authority.GENERATION.set(None)
    try:
        await holder.ensure(retry=True)
        start = holder._start_task
        if start is not None:
            await asyncio.shield(start)
        session = holder.session
        if session is None:
            raise ValueError("the agent could not be started")
        conn = SimpleNamespace(human=human, tab_id=None)
        await _submit_turn(
            Refusal(),
            conn,
            registry,
            event_log,
            validated,
            session,
            bus,
            records,
            internal=True,
            automation_source=automation_source,
        )
    finally:
        hosted_authority.FENCE.reset(fence)
        hosted_authority.GENERATION.reset(generation)
        hosted_authority.leave_frame(bus)


async def _interrupt_intent(store, turn):
    from ..session.inbox import _WireEvent

    async with store._lock:
        inputs = await store._get_index()
        affected = [
            client_id
            for client_id, entry in inputs.items()
            if entry[2] in ("sent", "submitted") and (entry[5] == turn or entry[5] is None)
        ]
        ident = uuid.uuid4().hex
        event = {
            "kind": "input_interrupt_intent",
            "interrupt_id": ident,
            "turn": turn,
            "client_ids": affected,
        }
        store.log.append(_WireEvent(event), durable=True)
        await store._sync()
        return ident


async def _complete_interrupt(
    store, ident, turn, entries, *, images_dropped=False, truncated=False
):
    from ..session.inbox import _WireEvent

    event = {
        "kind": "input_restored"
        if entries or images_dropped or truncated
        else "input_interrupt_complete",
        "interrupt_id": ident,
        "turn": turn,
    }
    if event["kind"] == "input_restored":
        event.update(entries=entries, images_dropped=images_dropped, truncated=truncated)
    async with store._lock:
        store.log.append(_WireEvent(event), durable=True)
        await store._sync()


async def _recover_interrupts(bus, *, session_lost=False):
    from ..session.events import read_records
    from ..session.inbox import _WireEvent

    store = bus.durable_inbox
    async with store._lock:
        records = await asyncio.to_thread(lambda: list(read_records(store.log._path)))
        pending = {}
        uncertain = set()
        resendable = set()
        for record in records:
            event = record["event"]
            kind = event.get("kind")
            ident = event.get("interrupt_id")
            if kind == "input_interrupt_intent":
                pending[ident] = event
            elif kind in ("input_restored", "input_interrupt_complete"):
                pending.pop(ident, None)
            elif kind == "input_interrupt_uncertain":
                uncertain.add(event.get("client_id"))
            elif kind == "input_resend_available":
                resendable.add(event.get("client_id"))
        for ident, intent in pending.items():
            for client_id in intent.get("client_ids", ()):
                if client_id not in uncertain:
                    store.log.append(
                        _WireEvent(
                            {
                                "kind": "input_interrupt_uncertain",
                                "client_id": client_id,
                                "interrupt_id": ident,
                                "turn": intent.get("turn"),
                            }
                        ),
                        durable=True,
                    )
                    uncertain.add(client_id)
            store.log.append(
                _WireEvent(
                    {
                        "kind": "input_interrupt_complete",
                        "interrupt_id": ident,
                        "turn": intent.get("turn"),
                    }
                ),
                durable=True,
            )
            await store._sync()
        if session_lost:
            inputs = await store._get_index()
            for client_id, entry in inputs.items():
                if entry[2] == "submitted" and entry[5] is None and client_id not in resendable:
                    store.log.append(
                        _WireEvent(
                            {
                                "kind": "input_resend_available",
                                "client_id": client_id,
                                "reason": "session_lost",
                            }
                        ),
                        durable=True,
                    )
                    resendable.add(client_id)
            if store.log.durable_pending:
                await store._sync()
        bus._interrupt_uncertain = uncertain
        bus._resend_available = resendable


async def _reconcile_interrupt(bus):
    await bus.durable_inbox.log.await_publication_recovery()
    await _recover_interrupts(bus)


async def _reconcile_failed_accept(bus, registry):
    await bus.durable_inbox.log.await_publication_recovery()
    async with bus.turn_submission_lock:
        if getattr(bus, "_durable_stopping", False):
            return
        while bus._uncertain_accepts:
            client_id = next(iter(bus._uncertain_accepts))
            found = await bus.durable_inbox.lookup(client_id)
            if found is not None and found[1] == "pending":
                _queue_durable(bus, registry, found[0])
            elif found is None:
                await registry.broadcast(
                    protocol.build_input_state(
                        client_id,
                        "acceptance_uncertain",
                        reason="The input is not in the log; an earlier connection may still deliver it.",
                    )
                )
            bus._uncertain_accepts.discard(client_id)


async def _accept_durable(ws, conn, registry, bus, frame):
    client_id = frame.get("client_id")
    if client_id is None:
        await _refuse(ws, None, "durable inputs require a client_id")
        return
    async with bus.turn_submission_lock:
        if getattr(bus, "_durable_stopping", False):
            await _refuse(ws, client_id, "the agent is stopping; this input was not accepted")
            return
        session = bus.agent_holder.session
        if session and getattr(session, "_running", False):
            turn = bus.turn
        else:
            turn = bus.turn + 1
        who = attribution(conn.human)
        claims = getattr(conn.human, "hosted_claims", None)
        if claims is not None and (
            not isinstance(getattr(claims, "model", None), str)
            or not claims.model.strip()
            or not isinstance(getattr(claims, "effort", None), str)
            or not claims.effort.strip()
        ):
            await _refuse(ws, client_id, "the hosted model and effort are unavailable")
            return
        event = UserTurn(
            turn=turn,
            blocks=frame["blocks"],
            client_id=client_id,
            viewer=conn.tab_id,
            by=_login(conn),
            principal_id=who[0] if who else None,
            display=who[1] if who else None,
            model=getattr(claims, "model", None),
            effort=getattr(claims, "effort", None),
            loom_model_policy=getattr(claims, "loom_model_policy", None),
        )
        try:
            seq, created, should_queue = await bus.durable_inbox.accept(event)
        except OSError:
            if not hasattr(bus, "_uncertain_accepts"):
                bus._uncertain_accepts = set()
            bus._uncertain_accepts.add(client_id)
            task = getattr(bus, "_accept_reconcile_task", None)
            if task is None or task.done():
                bus._accept_reconcile_task = asyncio.create_task(
                    _reconcile_failed_accept(bus, registry)
                )
            await ws.send(
                json.dumps(
                    protocol.build_input_state(
                        client_id,
                        "acceptance_uncertain",
                        reason="Acceptance could not be confirmed; reconnect to reconcile before resending.",
                    )
                )
            )
            return
        original, _ = await bus.durable_inbox.lookup(client_id)
        if should_queue:
            _queue_durable(bus, registry, original)
        if created:
            wire = event.to_wire()
            wire["delivery"] = "pending"
            await registry.broadcast(protocol.build_event(seq, wire))
        if created and getattr(bus.agent_holder, "_cancelled", False):
            asyncio.create_task(bus.agent_holder.launch())
        acknowledgement = protocol.build_input_state(client_id, "accepted", seq)
        acknowledgement.update(turn=original["turn"], blocks=original["blocks"])
        await ws.send(json.dumps(acknowledgement))


def _input_boundary(bus):
    lock = getattr(bus, "_durable_input_boundary", None)
    if lock is None:
        lock = bus._durable_input_boundary = asyncio.Lock()
    return lock


class _InputHeld(Exception):
    pass


class _InputWithdrawn(Exception):
    pass


class _InputTurnEnded(Exception):
    pass


def _queue_durable(bus, registry, wire):
    client_id = wire["client_id"]
    inbox = turn_inbox.for_bus(bus)
    if inbox.has(client_id):
        return

    async def attempt():
        found = await bus.durable_inbox.lookup(client_id)
        if found is None:
            return None
        if found[1] == "sent":
            seq = await bus.durable_inbox.outcome(client_id, "input_delivery_uncertain")
            event = {"kind": "input_delivery_uncertain", "client_id": client_id}
            await registry.broadcast(protocol.build_event(seq, event))
            await registry.broadcast(
                protocol.build_input_state(client_id, "delivery_uncertain", seq)
            )
            return None
        if found[1] != "pending":
            seq, event = await bus.durable_inbox.settle(client_id)
            await registry.broadcast(protocol.build_event(seq, event))
            await registry.broadcast(
                protocol.build_input_state(client_id, found[1], seq, event.get("reason"))
            )
            return None
        if getattr(bus, "auth", "local") == "hosted" and not all(
            isinstance(wire.get(key), str) and wire[key].strip() for key in ("model", "effort")
        ):
            reason = "the hosted model and effort are unavailable"
            seq = await bus.durable_inbox.outcome(client_id, "input_failed", reason)
            await registry.broadcast(
                protocol.build_event(
                    seq, {"kind": "input_failed", "client_id": client_id, "reason": reason}
                )
            )
            await registry.broadcast(protocol.build_input_state(client_id, "failed", seq, reason))
            return None
        holder = bus.agent_holder
        await holder.ensure(retry=True)
        session = holder.session
        if session is None or session.agent_status() != AGENT_READY:
            return HOLD
        send = getattr(session, "submit_durable_input", None)
        if send is None or not session.durable_input_ready():
            return HOLD
        if turn_refusal(session, bus) is not None:
            return HOLD
        try:
            blocks = wire["blocks"]
            if turn_context.has_context(blocks):
                blocks = await turn_context.agent_blocks(
                    blocks, bus=bus, serve_dir=_serve_dir(session, bus)
                )

            async def before_send():
                ended = getattr(session, "_agent_end_turns", ())
                if getattr(session, "_running", False) and getattr(session, "_turn", None) in ended:
                    await asyncio.sleep(0)
                    settling = getattr(session, "_turn_settle_task", None)
                    if settling is not None:
                        await asyncio.shield(settling)
                async with bus.turn_submission_lock:
                    if getattr(holder, "_stopped", False) or getattr(
                        bus, "_durable_stopping", False
                    ):
                        raise _InputWithdrawn()
                    current = await bus.durable_inbox.lookup(client_id)
                    if current is None or current[1] != "pending":
                        raise _InputWithdrawn()
                    if turn_refusal(session, bus) is not None:
                        raise _InputHeld()
                    started = not getattr(session, "_running", False)
                    if started and wire.get("model") is not None:
                        await session.set_input_model(wire["model"], wire.get("effort"))
                    prefix = []
                    if started:
                        prefix = bus.begin_turn([])
                        bus.active_loom_model_policy = wire.get("loom_model_policy")
                        bus.active_loom_principal_id = wire.get("principal_id")
                        bus.active_loom_client_id = client_id
                    actual_turn = bus.turn
                    try:
                        if started:
                            bound_seq = await bus.durable_inbox.bind_turn(client_id, actual_turn)
                            binding = {
                                "kind": "input_turn",
                                "client_id": client_id,
                                "turn": actual_turn,
                            }
                        else:
                            bound_seq = await bus.durable_inbox.bind_unbound(client_id)
                            binding = {"kind": "input_unbound", "client_id": client_id}
                        await registry.broadcast(protocol.build_event(bound_seq, binding))
                        await bus.durable_inbox.sent(client_id)
                    except BaseException:
                        if started:
                            bus.active_loom_model_policy = None
                            bus.active_loom_principal_id = None
                            bus.active_loom_client_id = None
                            bus.abort_unsubmitted_turn(actual_turn)
                        raise
                    if started:
                        bus.last_loom_model_policy = wire.get("loom_model_policy")
                        bus.last_loom_principal_id = wire.get("principal_id")
                    if not started and not getattr(session, "_running", False):
                        raise _InputTurnEnded()
                    if started:
                        bus.mark_turn_submitted(actual_turn)
                    return actual_turn, prefix

            await turn_inbox.wait_for_stop(bus)
            written = asyncio.Event()
            loop = asyncio.get_running_loop()
            async with _input_boundary(bus):
                task = asyncio.create_task(
                    send(
                        blocks,
                        bus.turn,
                        before_send,
                        on_written=lambda: loop.call_soon_threadsafe(written.set),
                    )
                )
                write_wait = asyncio.create_task(written.wait())
                try:
                    await asyncio.wait((task, write_wait), return_when=asyncio.FIRST_COMPLETED)
                except asyncio.CancelledError:
                    await asyncio.shield(
                        asyncio.wait((task, write_wait), return_when=asyncio.FIRST_COMPLETED)
                    )
                    raise
                finally:
                    write_wait.cancel()
            result = await asyncio.shield(task)
            if result is None:
                return HOLD
            state, reason = result
        except _InputHeld:
            return HOLD
        except _InputWithdrawn:
            return HOLD if getattr(bus, "_durable_stopping", False) else None
        except _InputTurnEnded:
            state, reason = (
                "failed",
                "the active turn ended before this steer was sent; send it again",
            )
        except turn_context.ContextRefused as exc:
            current = await bus.durable_inbox.lookup(client_id)
            if current is None or current[1] != "pending":
                return None
            state, reason = "failed", str(exc)
        seq = await bus.durable_inbox.outcome(client_id, "input_" + state, reason)
        event = {"kind": "input_" + state, "client_id": client_id}
        if reason is not None:
            event["reason"] = reason
        await registry.broadcast(protocol.build_event(seq, event))
        await registry.broadcast(protocol.build_input_state(client_id, state, seq, reason))
        return None

    inbox.add(attempt, client_id, lambda reason: asyncio.sleep(0), retry_errors=True)


async def withdraw_durable(bus, registry, reason="stop"):
    async with bus.turn_submission_lock:
        inbox = getattr(bus, "turn_inbox", None)
        ids = set(getattr(bus, "_uncertain_accepts", ()))
        if inbox is not None:
            ids.update(entry.client_id for entry in inbox._entries)
        for client_id in ids:
            found = await bus.durable_inbox.lookup(client_id)
            if found is None:
                continue
            if found[1] == "withdrawn":
                await bus.durable_inbox.settle(client_id)
            elif found[1] == "pending":
                seq = await bus.durable_inbox.outcome(client_id, "input_withdrawn", reason)
                event = {"kind": "input_withdrawn", "client_id": client_id, "reason": reason}
                await registry.broadcast(protocol.build_event(seq, event))
                await registry.broadcast(
                    protocol.build_input_state(client_id, "withdrawn", seq, reason)
                )
            else:
                continue
            getattr(bus, "_uncertain_accepts", set()).discard(client_id)


async def recover_durable(bus, registry):
    if getattr(bus, "_durable_recovered", False):
        return
    async with bus.turn_submission_lock:
        if getattr(bus, "_durable_recovered", False):
            return
        wires = await bus.durable_inbox.recover()
        await _recover_interrupts(bus, session_lost=True)
        bus._durable_recovered = True
    for wire in wires:
        _queue_durable(bus, registry, wire)


async def _submit_turn(
    ws,
    conn,
    registry,
    event_log,
    frame,
    session,
    bus,
    records=None,
    *,
    internal=False,
    automation_source=None,
    turn_guard=None,
):
    # Resolved before the lock: a product's resolver may take seconds (Loom
    # reads the sketch and crops a render), and other tabs' turns queue on
    # the lock. A context that will not resolve refuses the message, with the
    # product's reason, before anything is logged.
    agent_blocks = None
    if _is_duplicate_turn(event_log, frame):
        _note_turn(frame.get("client_id"), "duplicate")
        if internal:
            raise ValueError("this turn was already submitted")
        return None
    if turn_context.has_context(frame["blocks"]):
        try:
            agent_blocks = await turn_context.agent_blocks(
                frame["blocks"], bus=bus, serve_dir=_serve_dir(session, bus)
            )
        except turn_context.ContextRefused as exc:
            await ws.send(json.dumps(protocol.build_refused(str(exc), frame.get("client_id"))))
            _note_turn(frame.get("client_id"), "refused:context")
            return None
    if turn_guard is not None and not turn_guard():
        await _refuse(ws, frame.get("client_id"), _INTERRUPTED)
        return None
    if bus is None:
        return await _submit_turn_locked(
            ws,
            conn,
            registry,
            event_log,
            frame,
            session,
            bus,
            records,
            agent_blocks=agent_blocks,
            internal=internal,
            automation_source=automation_source,
            turn_guard=turn_guard,
        )
    client_id = frame.get("client_id")
    inbox = turn_inbox.for_bus(bus)
    if inbox.has(client_id):
        _note_turn(client_id, "duplicate")
        if internal:
            raise ValueError("this turn is already pending")
        return None

    async def attempt(from_held):
        held_session = session
        if from_held:
            # The session a message was first meant for may have been closed
            # (idle close, replacement) while it waited: ask the holder, which
            # opens a new one.
            holder = getattr(bus, "agent_holder", None)
            if holder is not None:
                await holder.ensure(retry=True)
                held_session = holder.session
                if held_session is None:
                    # Nothing will open one (cancelled, fenced, a factory that
                    # fails): a fault, not a passing state.
                    await _refuse(ws, client_id, "the agent could not be started")
                    return None
        async with bus.turn_submission_lock:
            if turn_guard is not None and not turn_guard(not from_held):
                await _refuse(ws, client_id, _INTERRUPTED)
                return None
            return await _submit_turn_locked(
                ws,
                conn,
                registry,
                event_log,
                frame,
                held_session,
                bus,
                records,
                hold_ok=not internal,
                from_held=from_held,
                agent_blocks=agent_blocks,
                internal=internal,
                automation_source=automation_source,
                turn_guard=turn_guard,
            )

    result = await attempt(False)
    if internal:
        if not result:
            raise ValueError("the turn was not submitted")
        return None
    if result is HOLD:
        _note_turn(client_id, "held")
        inbox.add(
            lambda: attempt(True),
            client_id,
            lambda reason: _refuse(ws, client_id, reason),
        )
    return None


_INTERRUPTED = "stopped before it was sent; send it again"


async def _refuse(ws, client_id, reason):
    _note_turn(client_id, "refused:%s" % reason)
    await ws.send(json.dumps(protocol.build_refused(reason, client_id)))


def _serve_dir(session, bus):
    """Where a resolved context's images are written: the app's served
    directory (``bus.serve_dir``, set by ``create_app``), else the session's
    working directory, which is the same directory."""
    serve_dir = getattr(bus, "serve_dir", None)
    return serve_dir if serve_dir is not None else getattr(session, "cwd", None)


def turn_refusal(session, bus=None, *, starting_ok=False, steering=False):
    """The ordinary human-turn gate, shared with explicit review notifications.
    ``starting_ok`` lets a session that is still starting (connecting) take
    the turn, because the caller keeps it until the session is ready.
    ``steering`` means the message joins the turn already running, which an
    automatic continuation does not forbid: only a message that would start a
    turn waits for the continuation."""
    refusal_reader = getattr(bus, "manual_turn_refusal", None)
    blocked_reason = refusal_reader() if callable(refusal_reader) and not steering else None
    if blocked_reason is not None:
        # A product's gate is a passing state: it says when to wait.
        blocked_reason = Busy(blocked_reason)
    automation_reader = getattr(session, "automation_metadata", None)
    if blocked_reason is None and callable(automation_reader) and not steering:
        automation = automation_reader()
        if isinstance(automation, dict) and automation.get("inflight") is True:
            blocked_reason = Busy(
                "Automatic continuation is active; pause it or wait before sending a message."
            )
    admission_reader = getattr(session, "turn_refusal", None)
    if blocked_reason is None and callable(admission_reader):
        blocked_reason = admission_reader()
    status = session.agent_status()
    if (
        blocked_reason is None
        and status != AGENT_READY
        and not (starting_ok and status == AGENT_CONNECTING)
    ):
        blocked_reason = "the agent is %s, so this message was not sent" % status
    return blocked_reason


async def _submit_turn_locked(
    ws,
    conn,
    registry,
    event_log,
    frame,
    session,
    bus,
    records=None,
    *,
    hold_ok=False,
    from_held=False,
    on_admitted=None,
    agent_blocks=None,
    internal=False,
    automation_source=None,
    turn_guard=None,
):
    """Hand one ``turn`` frame to the session, logging what the human sent.

    Counted, and the product's queued notes put in front of it, here in front
    of every backend (``ViewerBus.begin_turn``), and only for a ready session.
    A turn to a connecting or unavailable session (omp while ``-c`` resumes,
    Codex while its thread starts) is refused here and never reaches the
    session: every backend numbers the turns it is given, so a turn it saw
    that ``bus.turn`` did not count would leave every later ``user_turn`` one
    behind the reply it belongs to, and a message the page was told was not
    sent must not then be answered. A running turn leaves the session ready,
    so a steer counts.

    At that same moment, and before the session sees the turn, the human's
    own blocks go into the event log as a ``user_turn`` numbered ``bus.turn``
    (the number the backend gives the reply), so the history holds them
    ahead of everything the turn produces and every tab, a reload and a
    restart show the human's side of the conversation. A turn that is not
    taken is refused back to this tab with its ``client_id``, so the page
    puts the message back rather than showing it against a later turn. A
    logged turn the session then fails on is ended as ``rejected``, or the
    page would show it running until a restart closed it.

    Published the way a session publishes (``app._event_publisher``): the
    broadcast is scheduled behind any a streaming session has already
    scheduled, so the page receives events in seq order even when a steer
    lands mid-stream.

    A frame whose ``client_id`` already has a ``user_turn`` in this session's
    log (``EventLog.has_user_turn``) is a resend of a message the server did
    get, so it is dropped first of all, before the admission checks (hosted
    admission would refuse it as "another turn running") and without an error
    frame: the replay already carries the turn. Only a turn that was logged is
    indexed, so a refused one can be sent again.

    ``agent_blocks``, when given, is what the agent receives in place of the
    frame's blocks: the same message with its ``context`` blocks resolved
    (``turn_context.agent_blocks``). The log keeps the frame's own blocks.

    ``automation_source`` (internal turns only) makes it an automatic turn:
    the ``user_turn`` carries the source and no sender (``by``, ``display``),
    and no person's message is recorded, though ``principal_id`` still names
    whose authority it runs under.
    """
    blocks = frame["blocks"]
    sent_blocks = blocks if agent_blocks is None else agent_blocks
    client_id = frame.get("client_id")
    if _is_duplicate_turn(event_log, frame):
        _note_turn(client_id, "duplicate")
        return None
    holder = getattr(bus, "agent_holder", None)
    if internal and holder is not None and holder.has_deferred():
        await _refuse(ws, client_id, "another turn is waiting for the agent")
        return None
    hosted_principal = None
    hosted_generation = None
    defer = (
        not internal
        and holder is not None
        and bus is not None
        and (session.agent_status() == AGENT_CONNECTING or holder.has_deferred())
    )
    steering = bool(
        hold_ok
        and bus is not None
        and getattr(bus, "runtime", "resident") == "job"
        and hosted_authority.is_steer(bus)
    )
    gate = {"starting_ok": True} if defer else {}
    if steering:
        gate["steering"] = True
    blocked_reason = turn_refusal(session, bus, **gate)
    if hold_ok and bus is not None:
        # A message is never refused for arriving at a bad moment: while the
        # agent is busy with work that cannot take it (an automatic
        # continuation, a full input queue, a turn still stopping) or earlier
        # messages are waiting, it is held and sent in order.
        if isinstance(blocked_reason, Busy) or (not from_held and turn_inbox.pending(bus)):
            return HOLD
    if blocked_reason is not None:
        _note_turn(client_id, "refused:%s" % blocked_reason)
        await ws.send(json.dumps(protocol.build_refused(str(blocked_reason), client_id)))
        return None
    if bus is not None and getattr(bus, "runtime", "resident") == "job":
        if hosted_authority.fenced_out():
            # This frame waited for the lock while an interrupt cancelled it.
            _note_turn(client_id, "refused:fenced")
            return None
        # Before anything is logged or handed on: whose authority the turn runs
        # under is decided here, and a refusal changes nothing.
        steering = hosted_authority.is_steer(bus)
        refusal = (
            hosted_authority.admit_internal(bus, holder)
            if internal
            else hosted_authority.admit(bus, holder, conn.human.hosted_claims)
        )
        if refusal is not None:
            if hold_ok and isinstance(refusal, Busy):
                return HOLD
            _note_turn(client_id, "refused:%s" % refusal)
            await ws.send(json.dumps(protocol.build_refused(refusal, client_id)))
            return None
        hosted_principal = bus.hosted_turn_principal
        hosted_generation = bus.hosted_turn_generation
    try:
        if on_admitted is not None:
            on_admitted()
    except BaseException:
        if hosted_generation is not None and not steering:
            hosted_authority.abandon_admission(bus, hosted_generation)
        raise
    if hosted_generation is not None:
        events = getattr(bus, "session_events", None)
        if events is not None:
            # Only attribute a session to a turn that passed its durable fence.
            events.note(conn.human)
    _note_turn(client_id, "admitted")
    turn = None
    if bus is not None:
        blocks_to_send = bus.begin_turn(
            sent_blocks, by=conn.human, automation_source=automation_source
        )
        turn = bus.turn
        who = attribution(conn.human)
        automatic = automation_source is not None
        _publish(
            event_log,
            registry,
            UserTurn(
                turn=turn,
                blocks=blocks,
                client_id=client_id,
                viewer=conn.tab_id,
                by=None if automatic else _login(conn),
                principal_id=who[0] if who else None,
                display=who[1] if who and not automatic else None,
                automation_source=automation_source,
                review_notification_ids=frame.get("review_notification_ids"),
            ),
        )
        feed = getattr(registry, "hosted_feed", None)
        if feed is not None:
            await feed._tail
            if feed._failure is not None:
                if hosted_generation is not None and not steering:
                    hosted_authority.abandon_admission(bus, hosted_generation)
                await ws.send(
                    json.dumps(
                        protocol.build_refused(
                            "Hosted feed unavailable; the turn was not sent.", client_id
                        )
                    )
                )
                return None
        _note_turn_logged(client_id, turn)
        bus.mark_turn_submitted(turn)
        if records is not None and not automatic:
            # Before the session sees the turn, so the durable copy of what
            # the human asked exists whatever the agent then does.
            await records.user_turn(
                conn.human, getattr(session, "session_id", None), turn, blocks, client_id
            )
    else:
        blocks_to_send = sent_blocks
    send_options = {}
    if (
        turn_guard is not None
        and getattr(bus, "auth", "local") == "hosted"
        and getattr(bus, "runtime", "resident") == "resident"
        and getattr(session, "supports_send_check", False)
    ):

        def send_check():
            return None if turn_guard(False) else _INTERRUPTED

        async def on_send_refused(reason):
            await _refuse(ws, client_id, reason)

        send_options = {"send_check": send_check, "on_send_refused": on_send_refused}
    try:
        if defer:
            # The agent is still starting (a closed one an interaction just
            # opened, or a resumed conversation coming up): the input is kept
            # and delivered once it is ready, never refused for being early.
            holder.defer_turn(
                session,
                blocks_to_send,
                conn.tab_id,
                turn,
                principal=hosted_principal,
                generation=hosted_generation,
                **send_options,
            )
        else:
            await session.submit_turn(blocks_to_send, viewer=conn.tab_id, **send_options)
    except Exception as exc:
        # A session that fails must not take the socket with it: the viewer
        # half of this page keeps working whatever the agent does.
        sys.stderr.write("warning: session could not handle a turn frame: %r\n" % (exc,))
        if turn is not None:
            _publish(event_log, registry, TurnEnd(turn=turn, stop_reason="rejected", cost_usd=0.0))
        await ws.send(
            json.dumps(
                protocol.build_refused(
                    "the agent could not handle that turn frame; see the server output", client_id
                )
            )
        )
    else:
        return True


def _login(conn):
    """The tailnet login of the human on ``conn``, what an event they caused
    records as ``by``; ``None`` for the browser token's holder, whose identity
    is unknown."""
    return conn.human.login if conn.human is not None else None


def _pending_tool(bus, request_id):
    """The tool the open permission request ``request_id`` asks about, for the
    durable record of the decision; ``None`` when it cannot be told."""
    broker = getattr(bus, "broker", None)
    try:
        for request in broker.pending_requests() if broker is not None else ():
            if request.request_id == request_id:
                return request.tool
    except Exception:
        pass
    return None


def _note_turn(client_id, outcome):
    """One INFO line when a ``turn`` frame has been decided: ``outcome`` is
    ``admitted``, ``refused:<reason>`` or ``duplicate``. With ``_note_turn_logged``
    it lets a message that "didn't show" be placed hop by hop. Only the page's
    own ``client_id`` and the outcome, never the message, whose text must not
    reach a log."""
    sys.stderr.write(
        "info: turn received client_id=%s outcome=%s\n"
        % (client_id if client_id is not None else "-", " ".join(str(outcome).split()))
    )


def _note_turn_logged(client_id, turn):
    """One INFO line when the frame's ``user_turn`` has been appended."""
    sys.stderr.write(
        "info: turn logged client_id=%s turn=%s\n"
        % (client_id if client_id is not None else "-", turn)
    )


def _is_duplicate_turn(event_log, frame):
    """Whether ``frame`` is a ``turn`` this session's log already holds: a
    ``client_id`` with a ``user_turn`` and no ``redelivery_of``. A page that
    resends a message the replay showed the server never got sends the same
    ``client_id``; when the first did arrive, the replay already carries the
    turn, so the resend changes nothing and is answered with nothing. A
    redelivery (``AgentHolder._redeliver``) is the server's own turn, which
    reuses its original's ``client_id`` by design and never comes through
    here, but a frame that says it is one is exempt all the same."""
    client_id = frame.get("client_id")
    return (
        client_id is not None
        and frame.get("redelivery_of") is None
        and event_log.has_user_turn(client_id)
    )


def _publish(event_log, registry, event):
    """Append ``event`` to the log and schedule its broadcast to every viewer."""
    feed = getattr(registry, "hosted_feed", None)
    if feed is not None:
        feed.publish(registry, event_log, event)
    else:
        seq = event_log.append(event)
        asyncio.ensure_future(registry.broadcast(protocol.build_event(seq, event.to_wire())))


def build_registry(**kwargs):
    """A ``ViewerRegistry`` for one app, kept here so app.py does not need to
    know the registry's constructor keywords."""
    return ViewerRegistry(**kwargs)


def ping_frame():
    """A liveness frame, addressed with the wall-clock time the plan's frame
    catalogue shows."""
    return protocol.build_ping(int(time.time()))


async def ping_forever(registry, interval=PING_INTERVAL):
    """Broadcast a ping to every connected viewer, forever.

    One task for the whole process rather than one per connection: a ping
    carries no per-connection state, and the registry's backpressure policy
    already drops queued pings first, so a saturated connection sheds these
    before it sheds anything that matters.

    Without this the browser's liveness watchdog has nothing to distinguish an
    idle connection from a dead one, and closes both.
    """
    while True:
        await asyncio.sleep(interval)
        await registry.broadcast(ping_frame())


__all__ = [
    "MAX_WS_MESSAGE",
    "PING_INTERVAL",
    "WebSocket",
    "build_registry",
    "host_is_allowed",
    "ping_forever",
    "ping_frame",
    "refusal",
    "register_ws",
]
