"""Builds the microdot application for any product and owns its asyncio
startup and shutdown.

``create_app`` wires the agent layer's routes (``/ws``, the chat, settings,
agent log and ``/mcp`` routes, and ``/agent/static/`` for its own front end) and whatever
routes the product registers onto a fresh ``Microdot`` instance, together with
the pieces every product shares: the Host check, the event log, the viewer
registry and bus, the product's tool server, the session, and the security
headers every response carries. A fresh instance per call means independent
served directories never share route state, which matters for tests.
``serve`` binds the socket, hands control back
to the caller once it is actually listening, then serves until interrupted and
closes the listener before returning.

Everything that belongs to one app's run rather than to its socket lives on
the app itself, in its ``AgentHolder`` (``app.agent_holder``): the live
session, which an idle app closes and a returning page resumes as a new one,
the lifecycle ``serve`` drives (``app.agent_start``/``app.agent_stop``), and
the status summary a front door shows (``app.agent_status``). That is what
lets several apps share one server under URL prefixes
(``frontdoor.FrontDoor``), each started and stopped on its own.

A product's own application module (Mesh's ``app.py``, for one) calls both,
adding its routes and the background tasks that watch its files.
"""

import asyncio
import base64
import dataclasses
import hashlib
import inspect
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Union

from microdot import Microdot, Request

from . import (
    files,
    hosted_authority,
    net,
    observability,
    product,
    protocol,
    remote_actions,
    sessions,
    turn_context,
    uploads,
)
from . import settings as settings_module
from .agent_lock import AgentAlreadyOpen, AgentLock, AgentRecoveryError
from .app_config import validate_config
from .hosted_state import HostedFeed, SessionEvents, StateRecorder, UsageRecorder
from .http import turn_inbox
from .http.routes_chat import register_chat_routes, register_upload_action_route
from .http.routes_login import LoginNonces, register_login_routes, register_whoami_route
from .http.routes_logs import register_log_routes
from .http.routes_mcp import register_mcp_routes
from .http.routes_provider_login import register_provider_login_routes
from .http.routes_review import register_review_routes
from .http.routes_session import register_session_routes
from .http.routes_settings import register_settings_routes
from .http.static import register_agent_static_routes
from .http.ws import (
    host_is_allowed,
    ping_forever,
    recover_durable,
    refusal,
    register_ws,
    submit_internal_turn,
    withdraw_durable,
)
from .identity import (
    HOSTED_OPERATIONS,
    BrowserAuth,
    HostedResidentVerifier,
    HostedVerifier,
    check_bind,
)
from .review.watcher import ReviewWatcher
from .session import secret_paths
from .session.base import (
    AGENT_READY,
    AGENT_UNAVAILABLE,
    AUTOMATION_SOURCES,
    CLOSE_CANCEL,
    CLOSE_IDLE,
    CLOSE_REPLACED,
    CLOSE_STOP,
    FORM_SHUTDOWN,
    AgentClosed,
    AgentError,
    AgentModelChanged,
    AgentModelsAvailable,
    AgentRuntimeResolved,
    AgentStatus,
    FormResolved,
    InputState,
    PermissionResolved,
    SessionReset,
    TextDelta,
    ToolUse,
    TurnEnd,
    Usage,
    UserTurn,
)
from .session.events import EventLog
from .session.permissions import OUTCOME_SHUTDOWN
from .viewers import ViewerBus, ViewerRegistry

# Upper bound on how long shutdown waits for in-flight requests to drain
# once the listening socket has stopped accepting new connections. Past
# this, the process exits with those requests abandoned rather than blocking
# until they finish: an interrupt during a large in-progress model transfer
# must return control in a couple of seconds, not stall until that transfer
# completes.
SHUTDOWN_DRAIN_TIMEOUT = 2.0

#: What ``app.agent_status()`` reports as ``agent`` for an app whose session
#: is closed: by its idle timer (the next page to connect resumes it) or by
#: ``agent_stop``. The other three values are the session's own.
AGENT_CLOSED = "closed"

#: The longest an app with an idle timeout waits between two looks at whether
#: it has been idle long enough; a shorter timeout is looked at that often.
IDLE_SWEEP_INTERVAL = 5.0

#: A ``url_prefix``: empty, or one or more path segments each introduced by a
#: ``/``, with no trailing ``/``, and nothing microdot would read as a
#: placeholder (``<``) or a URL would read as a query or fragment. No ``.``
#: either: microdot joins a route's static segments into its regex unescaped,
#: so a prefix ``/p/a.b`` would also match ``/p/axb`` and take another app's
#: requests.
_URL_PREFIX_RE = re.compile(r"(?:/[A-Za-z0-9_~-]+)*")

# microdot's request body limits are class attributes on ``Request`` and
# therefore process-global: raising them (done in configure_request_limits,
# called from create_app) affects every route this process ever serves, not
# only /upload and a product's own body-reading routes, and every other
# microdot app or test sharing this interpreter. 8 MiB comfortably covers
# the largest body a product page sends today, Mesh's full-page pin review
# on its /submit (microdot's 16 KiB default caps a submission at roughly 68
# pins of the {id, part, label, point, normal, faceIndex, comment} shape its
# viewer sends): a 400-pin submission measures about 84 KB, so 8 MiB is far more
# headroom than the real payload needs (the value is set below). The actual exposure of that
# headroom is per in-flight request, not aggregate: microdot imposes no cap
# on concurrent connections and no read timeout, so N slow or stalled
# clients each declaring a large Content-Length can together hold open N
# times this many bytes' worth of allowance for as long as they keep their
# sockets open. That aggregate exposure is unbounded; capping it needs a
# connection limit or a read timeout, and this module has neither.
#
# configure_request_limits sets max_body_length to 0, microdot's documented
# "always access the body as a stream" value: no route is ever handed a
# buffered req.body. Every route that reads a body (/submit, /upload)
# checks Content-Length itself first, refusing a missing or zero value,
# then reads exactly that many bytes off req.stream in bounded chunks. A
# route that read the stream without that check would, on a real
# connection with no declared length, read forever: req.stream is then the
# raw client reader, and nothing ever makes such a read return.
#
# The price of 0 is that microdot's buffered accessors, req.body, req.json
# and req.form, see an empty body on every request that has one: b"", a
# JSON parse error, an empty form. A product route reading one would get
# nothing and carry on. So on every app this module builds, a request with a
# body is a StreamedRequest, whose three raise instead, naming
# http.read_json_body (install_response_handlers).
#
# The cap is the larger of the two /upload enforces on itself, an image's
# (files.MAX_IMAGE_BYTES) and a document's for an upload action
# (files.MAX_DOCUMENT_BYTES, 30 MiB), since microdot answers anything over it
# before a route can look.
MAX_REQUEST_BODY = max(files.MAX_IMAGE_BYTES, files.MAX_DOCUMENT_BYTES)


def configure_request_limits():
    """Raise microdot's process-global request body limits to MAX_REQUEST_BODY.

    Called from create_app rather than run at import time, so the global
    mutation happens as a deliberate step tied to building an app, not as a
    side effect of merely importing this module.
    """
    Request.max_content_length = MAX_REQUEST_BODY
    Request.max_body_length = 0


#: What a route reading a buffered body is told.
_UNBUFFERED = (
    "this request's body is not buffered (the agent layer sets "
    "Request.max_body_length to 0), so req.%s would be empty: read it off "
    "req.stream with annealage_ember.http.read_json_body"
)


class StreamedRequest(Request):
    """A request whose body only ``req.stream`` holds: ``body``, ``json`` and
    ``form`` raise ``RuntimeError`` rather than answer as if it were empty.
    ``install_response_handlers`` makes every request with a body one."""

    @property
    def body(self):
        raise RuntimeError(_UNBUFFERED % "body")

    @property
    def json(self):
        raise RuntimeError(_UNBUFFERED % "json")

    @property
    def form(self):
        raise RuntimeError(_UNBUFFERED % "form")


def inline_script_hashes(html_path):
    """Base64 sha256 hashes of every inline ``<script>`` body in ``html_path``.

    Computed from the packaged file at startup rather than written down as a
    constant, so editing the import map cannot leave a policy that blocks the
    page it is meant to allow. A file that cannot be read yields nothing, which
    produces a policy that refuses the inline script: failing closed is right
    here, and the product's CLI has already refused to start if its page is
    missing.
    """
    try:
        html = html_path.read_text(encoding="utf-8")
    except OSError:
        return ()
    hashes = []
    for match in re.finditer(r"<script\b[^>]*>(.*?)</script>", html, re.DOTALL):
        body = match.group(1)
        if not body.strip():
            continue
        digest = hashlib.sha256(body.encode("utf-8")).digest()
        hashes.append("'sha256-%s'" % base64.b64encode(digest).decode("ascii"))
    return tuple(hashes)


def content_security_policy(html_path, *, frame_ancestors="'none'"):
    """The one policy every response carries.

    ``default-src 'none'`` is the point of it: every kind of fetch this page can
    make has to be named, so a source introduced later fails visibly rather than
    working quietly. The rest is the smallest set that lets the page work, and
    each entry has a reason at its use site in ``create_app``.

    ``frame_ancestors`` is who may embed the page: nobody, unless a page built
    to be framed (``embed.render_agent_page``) names its host.
    """
    return policy(inline_script_hashes(html_path), frame_ancestors=frame_ancestors)


def policy(script_hashes=(), *, frame_ancestors="'none'"):
    """The policy for a page whose inline scripts hash to ``script_hashes``."""
    script_src = " ".join(("'self'",) + tuple(script_hashes))
    return "; ".join(
        (
            "default-src 'none'",
            "script-src %s" % script_src,
            "style-src 'self'",
            "img-src 'self' data:",
            "connect-src 'self' ws: wss:",
            "font-src 'self'",
            "base-uri 'none'",
            "form-action 'none'",
            "frame-ancestors %s" % frame_ancestors,
        )
    )


def create_app(
    serve_dir,
    *,
    page_html,
    port,
    token=None,
    agent_token=None,
    host=net.DEFAULT_HOST,
    extra_origins=(),
    extra_hosts=(),
    write_protected=None,
    session_id=None,
    build_session=None,
    register_routes=None,
    settings=None,
    login=None,
    review_store=None,
    external_agents=False,
    url_prefix="",
    resume_session=None,
    idle_timeout=None,
    provider_login=None,
    identity=None,
    start_closed=False,
    upload_actions=(),
    auth="local",
    runtime="resident",
    hosted_verifier: Optional[Union[HostedVerifier, HostedResidentVerifier]] = None,
    hosted_ws_verifier: Optional[Union[HostedVerifier, HostedResidentVerifier]] = None,
    hosted_viewer_route=None,
    hosted_worker_claims=None,
    hosted_state_dir=None,
    hosted_upload_dir=None,
    hosted_tool_ops=None,
    hosted_frame_ops=None,
    state_sink=None,
    usage_sink=None,
    activity_sink=None,
    builtin_tools=None,
    auto_approve_included_tools=False,
    settings_model_controls=None,
    metrics=True,
    metrics_token=None,
):
    """Build a Microdot app serving ``serve_dir``, routes registered, not started.

    ``page_html`` is the path of the product's page, whose inline scripts the
    Content-Security-Policy hashes. ``register_routes(app, allowed_origins)``
    registers the product's own routes, and is called before the agent
    layer's. The product's tool server comes from the installed product's
    ``build_tools`` (``product.py``), called here once in agent mode; an
    agent-mode app for a product with no tool builder is refused here, at
    startup, rather than failing on the first tool call.

    ``login`` is the run's ``LoginNonces`` (``http/routes_login.py``), from
    which the CLI issues the nonce in the URL it opens a browser on; ``None``
    gives the app a fresh one of its own.

    ``host`` is an address already resolved (``net.resolve_bind`` does the
    resolving, in the product's CLI), and together with ``port``,
    ``extra_origins`` and ``extra_hosts`` it decides the exact ``Origin`` and
    ``Host`` values this app accepts. Computing those here, from the bind, is
    what lets a remote viewer work at all: an allowlist hardcoded to
    localhost would refuse every tailnet client. ``extra_origins`` and
    ``extra_hosts`` add the name a proxy or ``tailscale serve`` fronts the
    server under (``https://box.tailnet.ts.net`` and ``box.tailnet.ts.net``).

    ``write_protected`` is this app's write-protected patterns (glob patterns
    relative to ``serve_dir``, as ``Product.write_protected`` documents),
    checked here and handed to the session through ``bus.write_protected``;
    ``None`` takes the product's.

    ``token`` is the browser token: with an allowed tailnet login
    (``identity``, below), the only credential ``/ws``, the chat routes,
    ``/settings`` and every product route that asks for one accept. ``None``
    means no token was configured, and with no identity either ``/ws`` then
    refuses every request. ``agent_token`` is the separate per-run agent
    token, the only credential ``/mcp`` accepts (no identity header opens
    it); ``None`` means ``/mcp`` refuses every request. The two are kept
    apart because the agent token is handed to a
    process beside the agent's own shell (the Codex stdio bridge) and the
    browser token authorises permission decisions, so a run whose two tokens
    are equal is refused here rather than built. ``net.load_token`` keeps a
    browser token in a file for a service whose link must survive restarts.

    ``identity`` is an ``identity.TailscaleIdentity``, the tailnet logins
    allowed to act as the human when the server sits behind ``tailscale
    serve``, beside the token (``None``: the token alone). An app with one
    must be bound to loopback, and is refused otherwise.

    ``auth="hosted"`` accepts only operation-scoped delegation tokens verified
    by ``hosted_verifier``. Hosted resident apps must also supply
    ``hosted_ws_verifier`` for the distinct WebSocket token audience; jobs
    use the request verifier for both unless an alternative is provided.
    Resident verifiers receive a per-request ``viewer`` flag from
    ``hosted_viewer_route(app, request)``. Without a resolver the flag is false.
    ``runtime`` selects a resident process or a job; local authentication is
    supported only with the resident runtime.

    ``settings_model_controls`` declares grouped model/effort defaults and
    optional per-agent overrides for the settings window. These authenticated
    administrator settings are never enabled in hosted mode and cannot expose
    backend switching. By default they take effect on restart. A product may
    opt into live application with async ``on_save(changes)`` and ``status()``
    callbacks. The first is called only after a control-key save succeeds;
    its JSON result is returned in ``model_apply`` on PUT. The second supplies
    that field on GET, including later pending, applied, error, or
    restart_required outcomes. Persistence remains successful if application
    fails. The host must resolve precedence, synchronize across all projects,
    preserve queued child snapshots, and fence sessions if resolution fails.
    For OMP, ``queue_model_profile(model, effort)`` installs an immediate
    admission barrier without awaiting, coalesces pending requests, applies
    at the terminal turn boundary, and verifies both fields against OMP.
    ``model_profile_status`` reports the outcome; passing unresolved values
    fences the session at that boundary. ``apply_model_profile`` is the async
    convenience that additionally waits for an idle session's application.
    The host must supply concrete provider/model and effort strings and arrange
    fresh selections on session creation and resume.
    Products whose session factory resolves live policy on every reopen must
    set ``restore_model_on_resume`` to False in these controls; otherwise the
    holder restores the browser's previous model over the factory selection.

    ``session_id`` is the id the CLI resolved for this run (fresh or resumed,
    per plan section 3.4), or None for viewer-only; it is reported in the
    ``hello`` frame's ``session`` object and names the conversation the tool
    server writes out.

    ``review_store`` is the product's ``review.ReviewStore``, or ``None`` for a
    product that keeps no review. With one, ``GET``/``POST /review`` serve it
    to the page, the product's tool builder finds it on ``bus.review_store``
    (the same instance, so a change made by a tool reaches the watcher at
    once), and ``app.agent_review_watcher`` is the ``ReviewWatcher`` that
    ``serve`` runs beside the server to publish ``review_changed``.

    ``external_agents`` serves ``/mcp`` in viewer-only mode too, for an agent
    in another process (attached through the stdio bridge with
    ``agent_token``): the product's tools are built anyway, and the session
    the app runs with is an ``ExternalAgentSession`` (``session/external.py``)
    owning the ``PermissionBroker`` that puts that agent's write-grade calls
    in front of the human as permission cards. In agent mode ``/mcp`` is
    served beside the embedded agent whatever this says. A viewer-only run
    that sets it imports the agent SDK, which the product's tools are
    declared with.

    ``settings`` is the ``settings.Resolved`` this run started with, which
    the CLI builds because only it knows which flags were given. Passing
    ``None`` resolves the file and default layers here instead, so a caller
    with no flags to declare, which is every test, needs to know nothing about
    settings at all.

    ``builtin_tools`` is passed to ``SdkSession`` unchanged: ``None`` preserves
    the SDK defaults; ``[]`` disables every native CLI tool while retaining
    registered MCP tools. Callers use ``[]`` when the project must expose only
    its curated tool server, including after a session reopen.

    ``auto_approve_included_tools`` is a backend-selected execution policy:
    declared product/remote tools and upload actions run without approval cards.
    It defaults off, preserves classification and authentication, never grants
    native tools or persists human approval, and survives session reopen.

    ``url_prefix`` is the path this app is mounted under in a front door
    (``"/p/demo"``: no trailing slash; ``""``, the default, is an app served
    at the root). It goes into every address this app gives out itself:
    ``bus.url`` (the no-viewer message and the broker's ``viewer_url``) and,
    through ``bus.url_prefix``, the Codex bridge's ``--path`` for ``/mcp``
    and each ``/mcp/<remote>``. A local or job upload URL uses the request's
    ``url_prefix``. Hosted resident uploads return a relative asset URL so
    the browser keeps the front door's external project prefix.
    A mounted app refuses to save ``host`` and ``port`` from its settings
    window, since the front door owns the bind (``http/routes_settings.py``).
    ``hosted_state_dir`` and ``hosted_upload_dir`` are writable job cache
    paths outside the published source snapshot. Hosted auth requires trusted
    service ``settings``. In job runtime session state and uploads go to those
    paths; resident runtime keeps its state in the project directory.

    ``state_sink(record: dict) -> None`` (job runtime only) receives the
    durable record of each human-authored act (a comment, a status change, a
    user turn, a permission decision), shaped and described in
    ``hosted_state.py``. It must be thread-safe and idempotent by
    ``record_id``; a failure is logged and never fails the request. ``None``
    (the default) records nothing. In hosted agent mode the session's own
    lifecycle (launch, cancel, end, error) goes to the same sink as
    ``session_event`` records.

    ``activity_sink(event: dict) -> None`` (job runtime only) observes turn
    start/end, model text/thinking and tool start/result events. It receives
    ``kind`` and ``turn``, plus ``tool_use_id`` for tool events, never content
    or arguments. Text/thinking is sampled at most once per second; transitions
    are not sampled. The synchronous callback must not block. Exceptions are
    logged. Silence does not prove that a turn or tool is idle.

    ``usage_sink(event: dict) -> None`` (job runtime only, omp) receives one
    event per provider request, with that request's token counts
    (``hosted_state.usage_event``); best-effort telemetry, since the
    inference proxy is the authoritative meter. Same thread-safety,
    idempotence (by ``event_id``) and failure policy as ``state_sink``.

    In hosted agent mode the app also serves the session control routes
    (``http/routes_session.py``): ``GET /agent/session`` (status),
    ``POST /agent/session`` (launch) and ``POST /agent/session/cancel``.

    ``resume_session`` is a factory shaped like ``build_session``
    (``(on_event, *, bus) -> session``) for the session an idle-closed app
    reopens with (a product's passes ``resumed=True`` to
    ``launch.build_session``, so the backend resumes the conversation).
    ``idle_timeout`` is how many seconds (more than zero) an app that has one
    waits without work or a pending permission request before closing its
    session and broker. Page presence does not keep it open; the next
    interaction (a turn or a call through ``/mcp``) builds and starts
    a new one from ``resume_session`` (``AgentHolder``), switched to the model
    the human last chose if that is not the run's. Without both, the app never
    closes for being idle.

    ``start_closed`` builds the app closed: it serves its page, but builds no
    session (and so starts no backend process) until something needs one, as
    an idle-closed app does: a page connecting, a turn, a call through
    ``/mcp``. That first session is built from ``build_session``, the very
    session a start would have started, on the model the run's settings
    name; every later one, after an idle close, from ``resume_session``.
    ``app.agent_status()`` reports ``AGENT_CLOSED`` until then. It is for a
    front door serving many workspaces, most of them unopened at any one
    time. A viewer-only app has no session to put off, and ignores it.

    ``upload_actions`` are ``uploads.UploadAction``s: what the human can do
    with a document they upload from the chat pane (submit a datasheet to a
    remote MCP server, say), each call using the selected approval policy and
    its result queued for the agent (``uploads.py``). Each names a
    remote the product's tool server declares, which is checked here. An app
    with no agent (viewer-only, and not ``external_agents``) offers none.

    Building an app blocks: the product's tool server connects to its remote
    MCP servers (up to ``remote.DISCOVERY_TIMEOUT`` each) and the event log is
    read back from disk. Nothing here needs a running event loop, so a
    process that builds apps while it serves others (a front door adding a
    workspace) calls this through ``asyncio.to_thread`` rather than on the
    loop every other app is served from.
    """
    validate_config(auth, runtime)
    if auth == "hosted" and runtime == "resident" and hosted_ws_verifier is None:
        raise ValueError("hosted resident runtime requires a websocket-token verifier")
    if agent_token is not None and agent_token == token:
        raise ValueError(
            "the agent token must differ from the browser token: it is handed to "
            "processes beside the agent's shell, and the browser token approves "
            "permission requests"
        )
    if state_sink is not None and runtime != "job":
        raise ValueError("state_sink requires job runtime")
    if usage_sink is not None and runtime != "job":
        raise ValueError("usage_sink requires job runtime")
    if activity_sink is not None and (runtime != "job" or not callable(activity_sink)):
        raise ValueError("activity_sink must be callable and requires job runtime")
    if auth == "hosted" and settings is None:
        raise ValueError("hosted auth requires trusted service settings")
    if runtime == "job":
        if hosted_state_dir is None:
            raise ValueError("job runtime requires an external hosted_state_dir")
        serve_root = Path(serve_dir).resolve()
        state_project_dir = Path(hosted_state_dir).resolve()
        if (
            state_project_dir == serve_root
            or state_project_dir.is_relative_to(serve_root)
            or serve_root.is_relative_to(state_project_dir)
        ):
            raise ValueError("hosted_state_dir must be separate from the source snapshot")
        upload_dir = (
            Path(hosted_upload_dir).resolve()
            if hosted_upload_dir is not None
            else state_project_dir / "uploads"
        )
        if (
            upload_dir == serve_root
            or upload_dir.is_relative_to(serve_root)
            or serve_root.is_relative_to(upload_dir)
        ):
            raise ValueError("hosted_upload_dir must be separate from the source snapshot")
    else:
        state_project_dir = serve_dir
        upload_dir = Path(hosted_upload_dir) if hosted_upload_dir is not None else None
    check_url_prefix(url_prefix)
    if idle_timeout is not None and not idle_timeout > 0:
        # Zero would make the idle sweep spin the event loop every other app
        # of a front door is served from.
        raise ValueError("idle_timeout must be a positive number of seconds: %r" % (idle_timeout,))
    configure_request_limits()
    if write_protected is None:
        write_protected = product.current().write_protected
    else:
        # Checked before tuple(): a bare string would otherwise become one
        # pattern per character, each of which passes the check.
        secret_paths.check_write_protected(write_protected)
        write_protected = tuple(write_protected)
    csp_value = content_security_policy(page_html)
    bind = net.bind_from_address(host)
    check_bind(identity, bind)
    allowed_origins = net.allowed_origins(bind, port, extra_origins)
    allowed_hosts = net.allowed_hosts(bind, port, extra_hosts)
    browser_auth = BrowserAuth(
        token,
        identity,
        allowed_origins=allowed_origins,
        auth=auth,
        hosted_verifier=hosted_verifier,
        hosted_ws_verifier=hosted_ws_verifier,
        hosted_viewer_route=hosted_viewer_route,
        require_hosted_view=auth == "hosted" and runtime == "resident",
    )
    agent_mode = session_id is not None or external_agents
    if auth == "hosted" and agent_mode:
        if external_agents:
            raise ValueError("hosted agent mode cannot expose tools to an external agent")
        if settings["backend"] != "omp":
            raise ValueError("hosted agent mode requires the omp backend")
    if auth == "hosted":
        for label, declaration in (
            ("hosted_tool_ops", hosted_tool_ops),
            ("hosted_frame_ops", hosted_frame_ops),
        ):
            if declaration is None:
                declaration = {}
            if not isinstance(declaration, dict) or any(
                not isinstance(key, str)
                or not isinstance(operation, str)
                or operation not in HOSTED_OPERATIONS
                for key, operation in declaration.items()
            ):
                raise ValueError("%s must map names to canonical project operations" % label)
        if agent_mode and not hosted_tool_ops:
            raise ValueError("hosted agent mode requires the declared hosted_tool_ops map")
    upload_actions = uploads.check_upload_actions(upload_actions) if agent_mode else ()
    documents = (
        uploads.Documents(upload_dir or uploads.documents_dir(serve_dir))
        if upload_actions
        else None
    )
    installed = product.current()
    server_header = installed.server_header
    if (session_id is not None or external_agents) and installed.build_tools is None:
        raise RuntimeError(
            "%s has no tool builder (Product.build_tools), so an app serving its "
            "tools to an agent cannot be built for it" % installed.distribution
        )

    app = Microdot()
    app.agent_url_prefix = url_prefix
    app.agent_auth = browser_auth
    install_host_check(app, allowed_hosts)
    app.agent_state_dir = state_project_dir
    app.agent_upload_dir = upload_dir
    if settings is None:
        settings = settings_module.resolve(state_project_dir)
    app.agent_settings = settings

    if register_routes is not None:
        register_routes(app, allowed_origins)
    app.agent_documents = documents
    register_chat_routes(
        app,
        serve_dir,
        auth=browser_auth,
        upload_actions=upload_actions,
        documents=documents,
        asset_dir=state_project_dir if runtime == "job" else None,
        state_dir=state_project_dir,
        relative_asset_urls=auth == "hosted" and runtime == "resident",
    )
    register_agent_static_routes(app)
    app.agent_login = login if login is not None else LoginNonces()
    register_login_routes(
        app,
        token=None if auth == "hosted" else token,
        nonces=app.agent_login,
        allowed_origins=allowed_origins,
    )
    register_whoami_route(app, auth=browser_auth)
    register_settings_routes(
        app,
        serve_dir,
        auth=browser_auth,
        settings=settings,
        session_id=session_id,
        bind=bind.address,
        port=port,
        state_dir=state_project_dir,
        mounted=bool(url_prefix),
        browser_runtime_controls=installed.browser_runtime_controls,
        model_controls=settings_model_controls,
        provider_login=provider_login is not None,
    )
    recorder = StateRecorder(state_sink)
    register_review_routes(app, store=review_store, auth=browser_auth, recorder=recorder)

    # The registry reports presence before the holder exists to take it (the
    # holder is built from the registry); the name is bound by the time a
    # connection can arrive.
    def _presence(count):
        holder.on_presence(count)

    # Given a path in agent mode, so the conversation survives the process. The
    # 500-event ring alone covers a browser reconnecting; it is this file that
    # lets `-c` resume a session and `-r` report what a session cost, both of
    # which read it back off disk. Viewer-only mode has no session and no
    # conversation, so it gets a ring and nothing on disk.
    event_log = EventLog(
        str(sessions.events_path(state_project_dir, session_id)) if session_id is not None else None
    )
    feed_token = os.environ.get("ANNEALAGE_PROJECT_TASK_TOKEN") if runtime == "job" else None
    feed = None
    # Headless shared tasks carry a session-scoped credential but have no
    # conversation of their own; only an actual agent session owns the feed.
    if feed_token and session_id is not None:
        bound_session = os.environ.get("ANNEALAGE_PROJECT_SESSION_ID")
        if session_id != bound_session:
            raise ValueError("hosted feed session does not match the server-bound session")
        feed = HostedFeed(os.environ.get("ANNEALAGE_FRONT_URL"), feed_token, bound_session)
        feed.recover(event_log, os.environ.get("ANNEALAGE_PROJECT_BRANCH"))
    # A resumed session's history already holds turns 1..N. The next turn is
    # N+1 on every backend (launch.build_session passes bus.turn on), so the
    # page never merges a new turn into an old one of the same number. A turn
    # an earlier process never finished (killed mid-turn) is closed here, so
    # the page does not show a finished history as a running turn, and so is
    # a permission request it asked and nobody answered, first, as the broker
    # would have at shutdown: its card would come back with the history, and
    # no one is waiting on the answer any more.
    for request_id in event_log.unresolved_requests:
        event_log.append(PermissionResolved(request_id=request_id, outcome=OUTCOME_SHUTDOWN))
    for request_id in event_log.unresolved_forms:
        event_log.append(FormResolved(request_id=request_id, outcome=FORM_SHUTDOWN))
    # An input the human sent that an earlier process took but never gave its
    # agent (received or queued, never acknowledged) did not run: it is ended
    # as ``redelivered`` and handed to the holder to send again once the agent
    # is up. Everything else unfinished was running, so it is ended as
    # interrupted and never replayed. Jobs replay nothing: a turn there
    # runs under a delegation that expires with its session.
    durable_resident = (
        runtime == "resident"
        and session_id is not None
        and settings.get("backend") == "omp"
        and not external_agents
    )
    pending_only_turns = set()
    if durable_resident:
        from .session.events import read_records
        from .session.inbox import Inbox

        inputs = Inbox._index(read_records(event_log._path))
        pending_only_turns = {entry[5] for entry in inputs.values() if entry[2] == "pending"} - {
            entry[5] for entry in inputs.values() if entry[2] != "pending"
        }
    undelivered = (
        {}
        if runtime == "job"
        else {
            turn: wire
            for turn, wire in event_log.undelivered_turns
            if wire.get("delivery") != "pending"
        }
    )
    redeliveries = []
    for turn in () if runtime == "job" else event_log.unfinished_turns:
        if turn in pending_only_turns:
            continue
        if turn in undelivered:
            event_log.append(TurnEnd(turn=turn, stop_reason="redelivered", cost_usd=None))
            redeliveries.append((turn, undelivered[turn]))
        else:
            event_log.append(TurnEnd(turn=turn, stop_reason="interrupted", cost_usd=None))
    registry = ViewerRegistry(event_log=event_log, on_presence=_presence)
    if durable_resident:
        registry.enable_ordered_events()
    registry.hosted_feed = feed
    # The tool layer's view of the browser, and the holder of the human's pause
    # switch. Built here rather than by the session factory because both halves
    # of it are properties of this app: the registry it calls through, and the
    # URL a tool has to name when it reports that no viewer is attached. It
    # imports no SDK, so a viewer-only run pays nothing for it, and ``ws.py``
    # needs it whether or not a session exists in order to answer a browser's
    # pause control.
    # The tokenless address: ViewerBus's docstring says why the browser token
    # must not appear in anything a tool or the broker says to the model.
    bus = ViewerBus(
        registry,
        url=net.server_url(bind, port, url_prefix),
        url_prefix=url_prefix,
        publish=_event_publisher(registry, event_log),
        turn=event_log.last_turn,
    )
    bus.durable_enabled = durable_resident
    if durable_resident:
        bound = [
            entry
            for entry in inputs.values()
            if entry[6] is not None and entry[5] is not None and entry[2] != "pending"
        ]
        if bound:
            last_input = max(bound, key=lambda entry: entry[6])
            bus.last_loom_model_policy = last_input[1].get("loom_model_policy")
            bus.last_loom_principal_id = last_input[1].get("principal_id")
    if durable_resident:
        bus.durable_inbox = Inbox(
            event_log, sessions.state_dir(state_project_dir) / "pending", session_id
        )
    bus.remote_action_context = lambda: {
        "project_id": str(Path(serve_dir).resolve()),
        "source_manifest": remote_actions.UNKNOWN,
        "authority_epoch": remote_actions.UNKNOWN,
    }
    bus.remote_action_store = (
        remote_actions.RemoteActionStore(
            sessions.state_dir(state_project_dir) / "remote-actions.json",
            project_id=Path(serve_dir).resolve(),
            session=session_id,
        )
        if session_id is not None
        else None
    )
    bus.agent_state_project_dir = state_project_dir
    bus.write_protected = write_protected
    # The product's tool server, built once, here, whether or not this backend
    # is Claude: both the in-process driver's own ``.mcp_servers`` (Claude,
    # read out of ``bus.tools`` by ``build_session``'s own closure - see
    # the comment on that channel below) and the Codex tool-exposure bridge's
    # ``/mcp`` route (mounted below, whether or not anything ever calls it)
    # need the exact *same* already-``_wrap``-gated handler set
    # (``tools.py``'s own design constraint: one place builds it, no
    # transport re-derives it independently). Built only when
    # ``session_id is not None`` (agent mode) so a viewer-only run still
    # imports no SDK at all: the product's ``build_tools`` imports the SDK
    # when called, never before. This must stay gated on the id, not on
    # ``build_session is not None``: the CLI's real ``build_session`` closure
    # is always a real callable (its mode check happens inside the closure
    # body when called, returning ``None`` for viewer-only), so gating on the
    # callable's mere presence would import `claude_agent_sdk` and build an
    # unused tool server on every viewer-only run - a real regression a prior
    # version of this comment introduced and then reverted (see git log). A
    # caller that supplies its own ``build_session`` factory returning a real
    # session without a real ``session_id`` (a test fixture's scripted
    # ``FakeSession``, say) must pass a ``session_id`` too - that is the
    # actual contract this function relies on, not something to work around
    # here.
    tools = None
    # The product's review store reaches its tool builder the same way the
    # tool server and the broker cross between this function and the
    # session factory (see below): on the bus, set before ``build_tools``
    # reads it, ``None`` when the product keeps no review. One store instance
    # for the tools, the routes and the watcher is what makes a tool's write
    # notify the watcher directly rather than wait for its next sample.
    bus.review_store = review_store
    bus.settings = settings
    # Where a message's resolved context writes its images (turn_context.py).
    bus.serve_dir = str(serve_dir)
    bus.builtin_tools = builtin_tools
    bus.auto_approve_included_tools = auto_approve_included_tools
    bus.upload_actions = upload_actions
    bus.auth = auth
    bus.runtime = runtime
    bus.hosted_tool_ops = dict(hosted_tool_ops or {})
    # Which tools the session's agent may call (host names), or None for all of them:
    # set per omp session by launch.build_session from Product.session_tools, read by
    # tools._wrap's execute and ToolServer.scoped_host_tool_table.
    bus.tool_scope = None
    bus.hosted_turn_ops = ()
    bus.hosted_turn_live = False
    bus.hosted_turn_secret = None
    bus.hosted_secret_history = []
    bus.hosted_turn_principal = None
    bus.hosted_turn_generation = 0
    bus.hosted_lock = threading.Lock()
    bus.hosted_worker = None
    bus.hosted_quiescing = False
    bus.hosted_frames = 0
    bus.hosted_cancel_generation = 0
    bus.hosted_stopping = 0
    bus.hosted_fenced = False
    if hosted_worker_claims is not None:
        if runtime != "job":
            raise ValueError("worker authority requires job runtime")
        hosted_authority.install(bus, hosted_worker_claims)
    # Hosted telemetry and lifecycle sinks (hosted_state.py). The omp session
    # reads ``request_usage`` through launch.py; the publisher and the
    # WebSocket handler read ``session_events`` off the bus.
    usage_recorder = UsageRecorder(usage_sink)
    bus.request_usage = usage_recorder.report
    session_events = (
        SessionEvents(recorder, session_id) if recorder.enabled and agent_mode else None
    )
    bus.session_events = session_events
    if agent_mode:
        tools = installed.build_tools(bus, serve_dir, session_id)
        uploads.check_upload_actions(upload_actions, tools)
    # ``bus`` is the one object both this function and the CLI's
    # ``build_session`` closure already share, so it doubles as the wiring
    # seam between them in both directions without widening
    # ``build_session``'s own ``(on_event, *, bus)`` signature - the shape
    # every existing ``build_session`` fixture across the test suite already
    # assumes. ``tools`` flows this function -> the closure (read for
    # Claude's ``.mcp_servers`` and pre-allowed list, omp's tool table,
    # never rebuilt); ``broker`` flows the other way, set by that closure at
    # the exact point it already constructs ``PermissionBroker``, read below
    # once ``build_session`` has returned, so the same broker instance gates
    # the session's own approval flow, a write-class call arriving through
    # ``/mcp``, and the one approval a review tool asks for itself (resolving
    # a human's comment, ``review/tools.py``), which reads it at call time.
    bus.tools = tools
    bus.broker = None
    session_info = {
        "id": session_id if session_id is not None else "viewer-only",
        "sdk_session_id": None,
        "cwd": str(serve_dir),
        "agent": "unavailable",
        # The effective starting model this run's agent session was (or
        # will be) constructed with (settings.py's "model" key, Phase 2's
        # per-project default). Kept live afterwards: `_event_publisher`,
        # given this same dict, updates this key in place whenever an
        # `AgentModelChanged` event is published, so a later `hello` reads
        # whatever the session is actually running rather than only this
        # startup snapshot (see protocol.build_hello's docstring on why the
        # field itself is documented as a snapshot -- the corrected value
        # written back here is what makes it stay one that is current).
        "model": settings.get("model"),
        "steers": False,
        # What the human can do with an uploaded document (uploads.py).
        "upload_actions": [action.to_wire() for action in upload_actions],
        # The conversation's usage so far (``Usage.snapshot``), for the
        # hello: the last the log recorded until the backend reports afresh,
        # then kept live by ``_event_publisher``.
        "resolved_runtime": None,
        "usage": event_log.last_usage,
    }
    app.agent_runtime_info = session_info
    app.agent_registry = registry
    app.agent_event_log = event_log
    app.agent_bus = bus
    app.agent_tools = tools
    app.agent_review_store = review_store
    # Its own publisher rather than the session's: the watcher runs whether
    # or not a session exists (a viewer-only run has a review too), and it
    # has no reason to see the session's hello-frame bookkeeping.
    app.agent_review_watcher = (
        ReviewWatcher(review_store, _event_publisher(registry, event_log))
        if review_store is not None
        else None
    )

    # ``build_session`` is called with the callback a session must use to
    # publish an event, plus the bus its tools drive the browser through, and
    # returns the session or None for viewer-only. It is a factory rather than a
    # constructed object so that both of those, which need the registry and the
    # log built above, exist before the session that will use them, without
    # either module importing the other. ``resume_session`` goes through the
    # same path when an idle-closed app reopens (``AgentHolder``).
    def _make_session(factory):
        # A broker belongs to one session: the factory sets the new one, and
        # a factory that sets none leaves /mcp failing closed rather than
        # gating with the shut-down broker of the session before.
        bus.broker = None
        # What the conversation has used so far (the log's last usage, kept
        # live since): a resumed Claude conversation's results carry running
        # totals that include it, so launch.build_session hands it on for the
        # session to take each turn's own figures from. Read here, not once,
        # so a session an idle-closed app reopens gets it as it now stands.
        bus.usage = session_info["usage"]
        session = None
        if factory is not None:
            session = factory(_event_publisher(registry, event_log, session_info, bus), bus=bus)
        if session is None and external_agents:
            # Imported here, like the backends' own sessions: a product that
            # never asks for this pays nothing for it.
            from .session.external import ExternalAgentSession
            from .session.permissions import PermissionBroker

            publish = _event_publisher(registry, event_log, session_info, bus)
            # The broker a real session's factory would have built
            # (launch.py), over the same grants file, and set on the bus for
            # the same reason: /mcp below and a review tool that asks the
            # human read it there.
            bus.broker = PermissionBroker(
                publish,
                permissions_path=sessions.state_dir(state_project_dir) / "permissions.toml",
                timeout=float(settings["approval_timeout"]),
                hold_until_answered=auth == "hosted",
                never_remembered=tools.never_remembered,
                request_guard=tools.request_guard,
                automatic_tools=(
                    tools.included_permission_names if auto_approve_included_tools else None
                ),
            )
            session = ExternalAgentSession(publish, bus.broker)
        if session is not None:
            bus.durable_enabled = durable_resident and callable(
                getattr(session, "submit_durable_input", None)
            )
            if bus.durable_enabled:
                session.durable_input_mode = True
                if getattr(session, "_resume", None):
                    session._strict_resume = True
        if runtime == "job" and session is not None:
            session.send_guard = lambda: hosted_authority.checker(bus)
            if bus.hosted_worker is not None:
                session.compaction_guard = lambda: hosted_authority.maintenance_checker(bus)
            session.hosted_tool_generation = lambda: (
                bus.hosted_turn_generation
                if bus.hosted_turn_live and not bus.hosted_fenced
                else None
            )
            session.fence_hook = lambda: setattr(bus, "hosted_fenced", True)
        return session

    agent_lock = None
    if tools is not None and session_id is not None:
        agent_lock = AgentLock(sessions.state_dir(state_project_dir))
    holder = AgentHolder(
        app,
        bus=bus,
        registry=registry,
        event_log=event_log,
        session_info=session_info,
        tools=tools,
        review_watcher=app.agent_review_watcher,
        make_session=_make_session,
        build_session=build_session,
        resume_session=resume_session,
        idle_timeout=idle_timeout,
        activity_sink=activity_sink,
        agent_lock=agent_lock,
        restore_model_on_resume=(
            settings_model_controls.get("restore_model_on_resume", True)
            if settings_model_controls and auth != "hosted"
            else True
        ),
    )
    if feed is not None:

        def _feed_failure():
            hosted_authority.revoke(bus, holder.session)
            raise SystemExit("hosted durable feed failed; terminating the task")

        feed.on_failure = _feed_failure
        # The agent's own session file, synced to the control plane at each tool call and turn end.
        feed.native_path = lambda: getattr(holder.session, "session_file", None)
    holder.redeliveries = redeliveries
    app.agent_holder = holder
    # How a turn accepted while the agent starts is kept for it (ws.py).
    bus.agent_holder = holder
    holder.session_events = session_events
    if runtime == "job" and hosted_worker_claims is not None:

        async def _submit_internal_turn(frame, human, *, automation_source=None):
            return await submit_internal_turn(
                frame,
                human,
                holder=holder,
                registry=registry,
                event_log=event_log,
                records=recorder,
                automation_source=automation_source,
            )

        app.agent_submit_internal_turn = _submit_internal_turn
    app.agent_start = holder.start
    app.agent_stop = holder.stop
    app.agent_on_stop = holder.on_stop
    if provider_login is not None and auth != "hosted":
        register_provider_login_routes(app, login=provider_login, auth=browser_auth)
        holder.on_stop.append(provider_login.close)
    app.agent_status = holder.status
    app.agent_status_listeners = holder.status_listeners
    # A factory returning None is the ordinary viewer-only case, not a
    # failure: it leaves an app that serves the product's page with no agent
    # attached rather than one that could not be built.
    if tools is not None and (start_closed or (agent_lock is not None and not holder.claim())):
        # Built closed, or another live process has the project's agent: no
        # session until an interaction asks for one (which tries the lock again).
        holder.close_at_start(build_session)
        session = None
    else:
        session = _make_session(build_session)
        holder.install(session)
        if session is None:
            holder._release_lock()
    app.agent_review_notifications = None
    # Only a review whose page adds the product owner's comments has any to
    # deliver: a product whose comments arrive some other way, or never (Loom
    # sends its page's prompts as chat messages), keeps no outbox.
    if (
        review_store is not None
        and session_id is not None
        and review_store.capabilities.human_adds_via_api
    ):
        from .review.notifications import ReviewNotifications

        scope = str(Path(getattr(review_store, "path", serve_dir)).resolve())
        scope_key = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:16]
        app.agent_review_notifications = ReviewNotifications(
            app,
            store=review_store,
            auth=browser_auth,
            recorder=recorder,
            scope=scope,
            path=sessions.state_dir(state_project_dir)
            / ("review-notifications-%s.json" % scope_key),
        )
    # A tool result's end_turn (tools.ok) reaches whichever session is live
    # then; a session that cannot stop a turn has nothing to call.
    bus.end_turn_handler = holder.end_turn
    if session is not None or holder.closed:
        # /mcp is mounted only when this app has a session, for the same
        # reason /ws answers a turn only then: a viewer-only app has no
        # tools and no broker to gate them, so there is nothing for this
        # route to serve. tools is never None here (built above whenever
        # session_id is not None, which every real caller - the CLI's
        # build_session, and every test fixture that wants a real session -
        # must set for exactly this reason). The broker is the live
        # session's, read per call: bus.broker, set by the session factory
        # while constructing PermissionBroker, and None only if a factory
        # never sets it, in which case register_mcp_routes fails closed on
        # every write-class call rather than gating with no broker at all.
        # An app built closed serves it too, for the session to come.

        async def _current_broker():
            await holder.ensure()
            holder.note_activity()
            return bus.broker

        register_mcp_routes(
            app,
            tools=tools,
            current_broker=_current_broker,
            agent_token=agent_token,
            allowed_origins=allowed_origins,
            auth=browser_auth,
            runtime=runtime,
            hosted_bus=bus,
            hosted_tool_ops=hosted_tool_ops or {},
        )

    # Listed from whatever session is live; a viewer-only run still answers,
    # with nothing to list.
    register_log_routes(app, current_session=lambda: holder.session, auth=browser_auth)
    if auth == "hosted" and agent_mode:
        register_session_routes(
            app, auth=browser_auth, holder=holder, events=session_events, runtime=runtime
        )

    if upload_actions:
        publish_action = _event_publisher(registry, event_log)
        # Held until each ends, so a running action is not collected mid-way.
        running_actions = set()

        async def _begin_upload_action(action, upload, human, source_url):
            await holder.ensure()
            holder.note_activity()
            broker = bus.broker
            if broker is None:
                return "no agent session is running here to put this in front of you", 409
            if auto_approve_included_tools and bus.paused:
                return "the view is paused; resume it before sending a document", 409
            try:
                args = uploads.call_args(action, upload, human, source_url=source_url)
            except ValueError as exc:
                return str(exc), 400
            except Exception as exc:
                sys.stderr.write("error: upload action %s: %r\n" % (action.name, exc))
                return "%s is broken in %s: %s" % (action.label, installed.name, exc), 500
            task = asyncio.ensure_future(
                uploads.run(
                    action,
                    upload,
                    human,
                    args,
                    broker=broker,
                    server=tools.remote_servers[action.tool[0]],
                    publish=publish_action,
                    queue_note=bus.queue_note,
                    documents=documents,
                    remote_action_context=bus.remote_action_context,
                    action_store=bus.remote_action_store,
                    dispatch_allowed=(lambda: not bus.paused)
                    if auto_approve_included_tools
                    else None,
                )
            )
            running_actions.add(task)
            task.add_done_callback(running_actions.discard)
            return None

        register_upload_action_route(
            app,
            auth=browser_auth,
            actions=upload_actions,
            documents=documents,
            begin=_begin_upload_action,
        )

    register_ws(
        app,
        auth=browser_auth,
        token=None if auth == "hosted" else token,
        allowed_hosts=allowed_hosts,
        registry=registry,
        event_log=event_log,
        session_info=session_info,
        holder=holder,
        hosted_frame_ops=hosted_frame_ops,
        recorder=recorder,
        browser_runtime_controls=installed.browser_runtime_controls,
    )

    install_response_handlers(app, csp_value, server_header)
    if metrics:
        observability.mount(app, auth=browser_auth, metrics_token=metrics_token)
    return app


def check_url_prefix(url_prefix):
    """Refuse a ``url_prefix`` that is not ``""`` or ``/segment[/segment...]``
    with no trailing slash: microdot mounts by concatenation, so ``/p/x/``
    would put every route at ``/p/x//...``, a ``<`` would be read as a
    placeholder handing every route an argument it does not take, and a
    ``.`` would match any character (``_URL_PREFIX_RE``)."""
    if not isinstance(url_prefix, str) or not _URL_PREFIX_RE.fullmatch(url_prefix):
        raise ValueError(
            "url_prefix must be empty or like /p/demo (path segments of letters, digits, "
            "'_', '~' and '-', no trailing slash): %r" % (url_prefix,)
        )


def install_host_check(app, allowed_hosts):
    """Refuse, on every route of ``app``, a request whose ``Host`` is not in
    ``allowed_hosts``."""

    @app.before_request
    async def _check_host(req):
        # Every route, not only /ws: a rebound DNS name can read /manifest
        # and write through /submit as readily as it can open a socket. A
        # before_request handler that returns a value short-circuits the
        # route entirely, so a refused request never reaches a handler.
        if not host_is_allowed(req, allowed_hosts):
            return refusal()
        # Explicit: microdot treats any returned value as a short-circuit, so
        # "carry on to the route" is expressed by returning nothing at all.
        return None


def install_response_handlers(app, csp_value, server_header, *, front_door=False):
    """The JSON 413, the access log and the headers every response of ``app``
    carries: ``csp_value`` as its Content-Security-Policy, ``no-store``, the
    ``Server`` header and the rest; and, before every route, a request whose
    body microdot did not buffer made a ``StreamedRequest``, so a route that
    reads ``req.json`` fails loudly rather than getting nothing.

    ``front_door`` is for the parent app apps are mounted in
    (``frontdoor.FrontDoor``). A mounted app's own handlers run first on its
    routes and set every header, which the parent's then leave alone (each
    only fills in a header that is missing); the parent's access log skips
    those routes, which the mounted app has logged already, so each request
    is one line. Its 413 handler is the one that answers, even for a mounted
    route: microdot checks the body limit before it looks the route up.
    """

    @app.before_request
    async def _unbuffered_body(req):
        # Every request with a body under max_body_length = 0; still exact if
        # a process raised that limit and microdot buffered a small body.
        if req.content_length > Request.max_body_length:
            req.__class__ = StreamedRequest

    @app.errorhandler(413)
    async def _payload_too_large(req):
        # microdot's own 413 (request body over Request.max_content_length)
        # is a bare text/plain response; every other failure on /submit
        # returns {"ok": false, "error": ...}, so this keeps that contract
        # for the one failure mode the route handler itself never sees.
        return {
            "ok": False,
            "error": "request body exceeds the %d byte limit" % Request.max_content_length,
        }, 413

    async def _access_log(req, res):
        # One line per request to stderr, independent of stdout (used for
        # the startup banner and the /submit summary), so a server reachable
        # from a remote or Tailscale-bound address gives visible evidence
        # that traffic is arriving even when the human never opens a
        # browser tab locally. ``req`` is None when the request line itself
        # could not be parsed, in which case there is nothing to report but
        # the failure.
        if req is None:
            sys.stderr.write('  ? - "?" %s -\n' % res.status_code)
            return res
        if front_door and req.subapp is not None:
            return res
        addr = req.client_addr[0] if req.client_addr else "-"
        sys.stderr.write(
            '  %s - "%s %s HTTP/%s" %s -\n'
            % (addr, req.method, req.path, req.http_version, res.status_code)
        )
        return res

    async def _security_headers(req, res):
        # A policy rather than a default, because this origin holds an agent
        # with a shell and serves files out of a directory whose contents came
        # from somewhere else. `default-src 'none'` means every fetch a page can
        # make has to be named below, so a source added later fails loudly here
        # rather than working quietly.
        #
        # `script-src` carries a hash rather than 'unsafe-inline' because a
        # product's page has its inline scripts (Mesh's has one, the import
        # map) packaged rather than generated: the hashes are computed at
        # startup from the file that will actually be served, so the two
        # cannot drift.
        #
        # `img-src` allows `data:` because a product page may composite onto a
        # canvas snapshot through an Image whose src is a data URL (Mesh's
        # sketch overlay does), and `connect-src` allows the WebSocket scheme
        # because /ws is the transport. Everything else is same-origin.
        # `frame-ancestors` and `base-uri` are not about this page's own
        # fetches: they stop the page being framed by another origin and stop
        # injected markup relocating every relative URL on the page.
        if "Content-Security-Policy" not in res.headers:
            res.headers["Content-Security-Policy"] = csp_value
        if "Referrer-Policy" not in res.headers:
            # The URL carries the per-run token in its fragment, which is never
            # sent anywhere; this covers the path and query as well.
            res.headers["Referrer-Policy"] = "no-referrer"
        return res

    async def _no_store(req, res):
        # Every response here is either live data or a file that may change
        # between requests (a model regenerated on disk, say); nothing served
        # should ever be cached by the browser. This runs as both
        # after_request and after_error_request, since microdot only routes a
        # response through the first of those two lists, never both,
        # depending on whether the route raised.
        if "Cache-Control" not in res.headers:
            res.headers["Cache-Control"] = "no-store"
        if "Server" not in res.headers:
            res.headers["Server"] = server_header
        # Without this, a browser may sniff a mislabelled asset's bytes and
        # render it as HTML or SVG regardless of the Content-Type this
        # process sent, which is exactly the content-type restriction the
        # /asset route relies on to keep uploaded images from executing as
        # script on this origin.
        if "X-Content-Type-Options" not in res.headers:
            res.headers["X-Content-Type-Options"] = "nosniff"
        return res

    app.after_request(_access_log)
    app.after_error_request(_access_log)
    app.after_request(_no_store)
    app.after_error_request(_no_store)
    app.after_request(_security_headers)
    app.after_error_request(_security_headers)


def _event_publisher(registry, event_log, session_info=None, bus=None):
    """Return the ``on_event`` callback a session publishes through.

    Appending to the log and broadcasting are one action, not two, and the
    order matters: the seq comes from the log, so it has to be assigned before
    the frame carrying it can be built. A session calls this synchronously from
    its message pump, which is not a place that can await, so the broadcast is
    scheduled as a task rather than awaited here.

    A broadcast that fails must not stop the log from having recorded the
    event: the log is what a reconnecting browser replays from, so an event
    that reached the log but no live socket is recoverable, while the reverse
    is a hole in the history.

    ``session_info``, when given, is the same mutable dict ``register_ws``'s
    ``_greet`` reads fresh on every ``hello`` (``http/ws.py``): an
    ``AgentModelChanged`` here means a live ``set_model`` actually took
    effect, so ``session_info["model"]`` is updated in place before the event
    reaches the log. Without this, a browser tab connecting after the switch
    only recovers the running model while the event that announced it is
    still inside the replay ring buffer; once evicted, a fresh ``hello``
    would otherwise fall back to permanently showing the CLI-configured
    starting model instead of what the session is actually running. The
    latest ``AgentError`` is kept the same way, as
    ``session_info["agent_error"]``, and dropped once the agent is ready,
    acknowledges an input, or produces model activity. A user message being
    sent or queued is not recovery. A delayed error for an older turn stays
    in history without replacing the current snapshot. A new page learns the
    current failure from ``hello``, since replayed history raises no banner.
    The latest ``Usage`` is kept as ``session_info["usage"]`` for the same
    reason: the page takes its usage from the ``hello`` and live events only;
    a ``SessionReset`` clears it, since the new conversation has used nothing
    the backend has reported yet. The latest ``AgentModelsAvailable`` is kept
    as ``session_info["models"]`` likewise, until ``AgentHolder.install``
    drops it with the session that listed it.

    Every ``AgentError`` is also written to this process's stderr
    (``_journal_agent_error``), so a service's journal says why its agent is
    down without anyone opening the page. It is written here, the one place
    every session's events pass through, rather than by each backend.
    """

    # The last AgentError written to stderr, as (remediation, stderr).
    journaled = [None]
    ended_turn = None

    def publish(event):
        nonlocal ended_turn
        if isinstance(event, TurnEnd) and event.stop_reason != "steered":
            ended_turn = event.turn
        if bus is not None and (
            isinstance(event, SessionReset)
            or isinstance(event, TurnEnd)
            and event.stop_reason != "steered"
            and event.turn == bus.turn
        ):
            bus.active_loom_model_policy = None
            bus.active_loom_principal_id = None
            bus.active_loom_client_id = None
        if bus is not None and getattr(bus, "runtime", "resident") == "job":
            # A turn ends without revoking the job's launch authority.
            ended = isinstance(event, SessionReset) or (
                isinstance(event, TurnEnd)
                and event.stop_reason != "steered"
                and event.turn == bus.turn
            )
            if ended:
                bus.hosted_turn_live = False
                bus.hosted_turn_ops = ()
                bus.hosted_turn_secret = None
        if isinstance(event, AgentError):
            classify = getattr(bus, "classify_agent_error", None)
            if classify is not None:
                cause = classify(event)
                if cause is not None and cause != event.stop_cause:
                    event = dataclasses.replace(event, stop_cause=cause)
            _journal_agent_error(event, journaled)
            session_events = getattr(bus, "session_events", None)
            if session_events is not None:
                session_events.emit("error", {"message": (event.remediation or "")[:500]})
        if isinstance(event, AgentClosed):
            sys.stderr.write(
                "agent closed: %s%s\n"
                % (event.reason, " (%s)" % event.detail if event.detail else "")
            )
        if session_info is not None and isinstance(event, AgentModelChanged):
            session_info["model"] = event.model
        # The latest model list the same way as the model: a tab opened after
        # the event left the replay ring still gets the field's suggestions.
        # It belongs to the session that listed it (AgentHolder.install drops
        # it with that session), not to the conversation.
        if session_info is not None and isinstance(event, AgentModelsAvailable):
            session_info["models"] = list(event.models)
        if session_info is not None and isinstance(event, AgentRuntimeResolved):
            runtime = {
                "backend": event.backend,
                "provider": event.provider,
                "model": event.model,
                "effort": event.effort,
                "provenance": event.provenance,
            }
            for field in ("requested_role", "resolved_role", "role_provenance"):
                value = getattr(event, field, None)
                if value is not None:
                    runtime[field] = value
            session_info["resolved_runtime"] = runtime
        if (
            session_info is not None
            and isinstance(event, AgentError)
            and (event.turn is None or bus is None or event.turn >= bus.turn)
            and not (
                event.turn is not None
                and event.turn == ended_turn
                and session_info.get("agent_error")
                and "turn" not in session_info["agent_error"]
            )
        ):
            error = {"remediation": event.remediation, "stderr": event.stderr}
            for field in ("turn", "stop_cause", "fault_code", "will_retry"):
                value = getattr(event, field)
                if value is not None:
                    error[field] = value
            session_info["agent_error"] = error
        recovered = (
            isinstance(event, AgentStatus)
            and event.status == AGENT_READY
            or isinstance(event, InputState)
            and event.state == "provider_ack"
            or isinstance(event, TextDelta)
            and bool(event.text)
            or isinstance(event, ToolUse)
        )
        if session_info is not None and recovered:
            session_info["agent_error"] = None
        if session_info is not None and isinstance(event, Usage):
            session_info["usage"] = event.snapshot()
        if session_info is not None and isinstance(event, SessionReset):
            # A new conversation: the old one's usage is not its. The model
            # list stays: the same session, on the same backend, can switch
            # to the same models whichever conversation it is in.
            session_info["usage"] = None
        if getattr(registry, "hosted_feed", None) is not None:
            registry.hosted_feed.publish(registry, event_log, event)
        else:
            seq = event_log.append(event)
            frame = protocol.build_event(seq, event.to_wire())
            asyncio.ensure_future(registry.broadcast(frame))

    return publish


#: How much of a backend's own text one journal entry carries: its end, which
#: is where the reason usually is. The page's banner shows all of it.
JOURNAL_STDERR_LIMIT = 4000


def _journal_agent_error(event, journaled):
    """Write ``event`` to stderr as ``agent error: <remediation>: <stderr>``,
    the backend's own text trimmed and every line after the first (of the
    remediation, whose command may sit on a line of its own, and of the
    backend's text) indented under it, unless it repeats the error written
    last (``journaled[0]``).

    A burst of identical errors is one fact: each turn sent to an agent that
    never started, or a backend reporting the same failure again, would
    otherwise bury the one line worth reading. A different error in between
    lets the same one be written again, since it then says something new.
    """
    key = (event.remediation, event.stderr)
    if journaled[0] == key:
        return
    journaled[0] = key
    detail = (event.stderr or "").strip()
    if len(detail) > JOURNAL_STDERR_LIMIT:
        detail = "..." + detail[-JOURNAL_STDERR_LIMIT:]
    text = event.remediation or "the agent reported an error"
    if detail:
        text += ": " + detail
    first, *rest = text.splitlines()
    line = "agent error: " + "\n".join(
        [first] + [("  " + more) if more.strip() else "" for more in rest]
    )
    try:
        sys.stderr.write(line + "\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


#: How often ``serve`` tries a remote MCP server that could not be reached
#: again, after the one immediate retry the session's first turn triggers.
REMOTE_RETRY_INTERVAL = 60.0


async def retry_remotes(tools, bus, session, interval=REMOTE_RETRY_INTERVAL):
    """Try the tool server's unreached remotes again until none is left: once
    as soon as the session's first turn arrives (``bus.first_turn``), and
    every ``interval`` seconds. A remote reached is handed to the session
    through its ``set_tool_table``, and, when the session took it, the model
    is told through a note on its next turn (with what the remote says about
    its own tools, which the system prompt could not carry). Only omp can take
    new tools mid-session: a Claude session's SDK servers and allow list, and
    Codex's bridge entries and tool list, are fixed when it starts, so there
    the remote's tools arrive with the next session start (a restart, which
    ``-c`` resumes). An app passes its ``AgentHolder`` as ``session``, which
    hands the table to whichever session is live when a remote is reached."""
    # Imported here: the tool module loads the agent SDK, which a viewer-only
    # run never does, and this runs only for an agent session with remotes.
    from .tools import instructions_of

    first_turn_seen = False
    # Reached, but not yet handed to the session: a failed set_tool_table is
    # tried again next tick rather than lost, since reconnect has already
    # moved these out of tools.unreached.
    pending = ()
    while tools.unreached or pending:
        if first_turn_seen:
            await asyncio.sleep(interval)
        else:
            try:
                await asyncio.wait_for(bus.first_turn.wait(), interval)
                first_turn_seen = True
            except asyncio.TimeoutError:
                pass
        if tools.unreached:
            try:
                pending += await tools.reconnect()
            except Exception as exc:
                sys.stderr.write("warning: retrying the remote MCP servers failed: %r\n" % (exc,))
        if not pending:
            continue
        names = ", ".join(r.name for r in pending)
        set_tool_table = getattr(session, "set_tool_table", None)
        try:
            # Under the session's tool scope (bus.tool_scope; every tool when the
            # product set none), so a remote reached late brings only the tools the
            # product allowed this session, and the table cannot drift from the scope.
            taken = set_tool_table is not None and await set_tool_table(
                tools.scoped_host_tool_table()
            )
        except Exception as exc:
            sys.stderr.write(
                "warning: could not give the agent %s's tools yet, trying again: %r\n"
                % (names, exc)
            )
            continue
        reached, pending = pending, ()
        if not taken:
            if getattr(session, "closed", False):
                # Nothing to tell: the next session is built with these tools.
                continue
            sys.stderr.write(
                "warning: %s can be reached now, but this agent backend cannot take new tools "
                "mid-session; they arrive when the session is next started\n" % names
            )
            continue
        note = (
            "The %s MCP server, which could not be reached when this session started, "
            "has been reached: its tools are available to you now." % names
        )
        instructions = instructions_of(reached)
        bus.queue_note(note + ("\n\n" + instructions if instructions else ""))


class AgentHolder:
    """One app's live agent session, and the lifecycle and status built
    around it (``app.agent_holder``; ``create_app`` builds it).

    **Why a holder.** A session and its ``PermissionBroker`` run once:
    ``close()`` shuts the broker down for good, after which every ``ask``
    denies. So an app idle past its ``idle_timeout`` closes its session and,
    when a page next connects (``/ws``), a turn arrives or an agent in another
    process calls ``/mcp``, builds a new one from ``resume_session`` instead
    of restarting the old one (``ensure``). An app built closed
    (``start_closed``) opens its first session the same way, from
    ``build_session``. A session that went down (its start failed, or its
    backend died) is replaced the same way when a page connects or sends an
    agent frame (``ensure(retry=True)``), so a reload after fixing what
    stopped it (a model login, say) starts the agent again without
    restarting the process. Nothing that needs the session
    keeps it: ``/ws``, ``/mcp`` and ``/mcp/<remote>``, ``/agent/logs``, the
    registry's presence listener, the bus's ``end_turn_handler`` and
    ``retry_remotes`` all read this object when they run. ``session`` is the
    live session (``None`` while closed, or for a viewer-only app), and
    ``app.agent_session`` is kept equal to it; ``bus.broker`` is always the
    live session's broker, set by the factory that built it.

    **Lifecycle** (``app.agent_start``/``app.agent_stop``): ``start``
    starts the session once the socket listens and the app's tasks
    (the product's ``background``, the pings, the review watcher, the remote
    retry, the idle sweep); ``stop`` cancels those, closes the session, tells
    every viewer to go away and then runs ``on_stop`` (``app.agent_on_stop``),
    the product's own teardown, sync or async, each one's failure reported
    and the rest still run.

    **Status** (``app.agent_status``): a plain dict for a front door's list of
    apps, with ``status_listeners`` (``app.agent_status_listeners``) called
    with no arguments whenever it changes. It is kept from the events the
    app's event log records (``EventLog.observers``), whichever publisher
    sent them: ``user_turn`` starts a turn and ``turn_end`` ends it, a
    ``permission_request`` waits until its ``permission_resolved``, and an
    ``attention`` waits until the human's next turn.
    """

    def __init__(
        self,
        app,
        *,
        bus,
        registry,
        event_log,
        session_info,
        tools,
        review_watcher,
        make_session,
        build_session=None,
        resume_session=None,
        idle_timeout=None,
        activity_sink=None,
        agent_lock=None,
        restore_model_on_resume=True,
    ):
        self._app = app
        self.bus = bus
        self._registry = registry
        self._session_info = session_info
        # What ends the turns a replaced session left running (_replace_down),
        # so the pages stop showing them as running too.
        self._publish = _event_publisher(registry, event_log, session_info, bus)
        self._tools = tools
        self._review_watcher = review_watcher
        self._make_session = make_session
        self._resume_session = resume_session
        # What ``ensure(retry=True)`` replaces a session that went down with:
        # a resume where the app has one, else what a restart would build.
        self._retry_with = resume_session or build_session
        # What ``ensure`` builds the next session from (``close_at_start``).
        self._reopen_with = resume_session
        self._idle_timeout = (
            float(idle_timeout) if idle_timeout is not None and resume_session is not None else None
        )
        self.session = None
        self._opened = False
        observability.track_holder(self)
        #: Closed by the idle sweep; the next ``ensure`` resumes it.
        self.closed = False
        # The live session announced it is unavailable (its start failed, or
        # its backend is gone); ``ensure(retry=True)`` replaces it.
        self._down = False
        # Hosted: ``cancel`` ended the session on purpose, so nothing but
        # ``launch`` reopens it (``ensure`` leaves it closed).
        self._cancelled = False
        #: The hosted ``hosted_state.SessionEvents``, or ``None``.
        self.session_events = None
        self._started = False
        self._stopped = False
        self._tasks = []
        self._start_task = None
        # The idle close in flight or last done, shielded from cancellation
        # so a stop arriving meanwhile waits for it rather than abandoning it.
        self._closing = None
        # The one teardown, shielded likewise: a cancelled agent_stop leaves
        # it running, and a second call waits for the same one.
        self._stop_task = None
        # The model every session this app builds starts on (the run's
        # settings); session_info["model"] follows live switches.
        self._startup_model = session_info.get("model")
        self._restore_model_on_resume = restore_model_on_resume
        # Held across every change of session (idle close, resume, stop), so
        # a page arriving while one closes waits for it and then resumes.
        self._lock = asyncio.Lock()
        self.on_stop = []
        self.status_listeners = []
        self._viewers = 0
        self._turns = set()
        self._requests = set()
        self._activity_sink = activity_sink
        self._activity_last = None
        self._activity_tools = {}
        self._attention = None
        self._last_activity = time.time()
        # Inputs accepted while the agent was still starting, in order.
        self._deferred = []
        self._drain_task = None
        self._agent_lock = agent_lock
        self.lifecycle_error = None
        #: Inputs an earlier run accepted but never delivered, found in the
        #: event log at build time: ``[(old turn, UserTurn fields)]``. The app
        #: re-sends them once started (``redeliver``).
        self.redeliveries = []
        self._last_active = time.monotonic()
        self._idle_busy_seen = False
        self._activity_frames = 0
        event_log.observers.append(self._observe)

    # -- the session -----------------------------------------------------------

    def install(self, session):
        """Make ``session`` (or ``None``) the live session."""
        if session is not None:
            observability.agent_opened("resume" if self._opened else "initial")
            self._opened = True
        self.session = session
        self._down = False
        self._app.agent_session = session
        # The session gone (if any) takes the models it listed with it, so the
        # hello of the reload that replaced it does not offer them: the new
        # session publishes its own once started, and until then there are
        # none (the hello's empty list), as at startup.
        self._session_info["models"] = None
        if session is None:
            self._session_info["agent"] = AGENT_CLOSED if self.closed else AGENT_UNAVAILABLE
            return
        # The hello frame publishes whatever the session currently knows, so a
        # tab that connects later sees a ready agent rather than the
        # connecting state session_info was built with.
        self._session_info["agent"] = session.agent_status()
        self._session_info["steers"] = bool(getattr(session, "steers", False))

    def close_at_start(self, factory):
        """Leave the app closed from the start (``create_app``'s
        ``start_closed``): no session until ``ensure`` builds one, from
        ``factory`` (the app's ``build_session``) the first time and from
        ``resume_session`` after that."""
        self.closed = True
        self._reopen_with = factory
        self.install(None)

    async def ensure(self, retry=False, wait_ready=None):
        """The live session, after opening one if the app is closed (by the
        idle sweep, or built closed): a new session from ``resume_session``
        (``close_at_start`` says which factory builds the first), started in
        the background (the page learns when it is ready from its
        ``agent_status`` events, as it does at startup). A factory that
        raises leaves the app closed, reported, for the next caller to try
        again.

        This is what an interaction calls, and only an interaction: a turn, an
        interrupt, a permission decision or a model switch from a page, an
        upload action, a call through ``/mcp``, a review notification, or any
        product code that sends input. A page merely connecting does not.

        With ``retry`` (an interaction by a human), a session that announced
        it is unavailable (its start failed, or its backend process died) is
        closed and replaced the same way, from ``resume_session`` or, for an
        app without one, ``build_session``. Only a human's action retries: a
        call through ``/mcp`` does not, so an agent in another process polling
        a broken backend does not relaunch it on every call.

        ``wait_ready`` is a number of seconds to wait for a session being
        started to finish starting, for a caller that wants a ready one. It
        is a bound on the wait, not a refusal: past it the session is simply
        still starting."""
        if self._stopped:
            return self.session
        if (self.closed and not self._cancelled) or (retry and self._down):
            async with self._lock:
                if self._stopped:
                    pass
                elif self.closed:
                    await self._resume()
                elif retry and self._down and self._retry_with is not None:
                    await self._replace_down()
        start = self._start_task
        if wait_ready and start is not None and not start.done():
            await asyncio.wait({start}, timeout=wait_ready)
        return self.session

    def _fenced(self):
        """Whether this hosted worker may not open a successor: it was fenced
        because an old agent process may still be alive, or a stop of the old
        one is still running (it can mark the old session unavailable before it
        knows whether the process is gone; ``hosted_authority``)."""
        return getattr(self.bus, "hosted_fenced", False) or bool(
            getattr(self.bus, "hosted_stopping", 0)
        )

    async def _replace_down(self):
        """Close the session that went down, as an idle close would, end the
        turns it left running (as interrupted, as ``create_app`` ends a killed
        process's: no one will end them now, and a turn left running would
        keep the app from ever closing for being idle), and open its
        replacement from ``_retry_with``; a factory that raises leaves the app
        closed, for the next ``ensure`` to try again."""
        if self._fenced():
            return
        session, start = self.session, self._start_task
        self._start_task = None
        self.closed = True
        self._reopen_with = self._retry_with
        self.install(None)
        self._closed(CLOSE_REPLACED, "the agent was unavailable and is being opened again")
        await _end_session(start, session)
        self._release_lock()
        _end_unfinished_turns(self._publish, self._turns)
        self._turns.clear()
        await self._resume()

    async def _resume(self):
        # Only browser-controlled sessions replay a human's old model.
        # Policy-managed factories select the current model themselves.
        wanted = self._session_info.get("model") if self._restore_model_on_resume else None
        if getattr(self.bus, "hosted_quiescing", False):
            return
        if self._fenced():
            # Every path that opens a successor (ensure, launch, a replaced
            # down session) ends here: none may while the old process could live.
            sys.stderr.write("error: the agent worker is fenced; not opening a new session\n")
            return
        if not await self._claim_async():
            return
        # Authority can change while the blocking orphan recovery runs.
        if self._stopped or getattr(self.bus, "hosted_quiescing", False) or self._fenced():
            self._release_lock()
            return
        try:
            session = self._make_session(self._reopen_with)
        except Exception as exc:
            sys.stderr.write("error: could not open the agent session: %r\n" % (exc,))
            self._release_lock()
            return
        self._reopen_with = self._resume_session
        self.closed = False
        self.install(session)
        if session is not None:
            # What the new session runs until the switch is made again: the
            # hello says so, and the switch's own event puts it back.
            self._session_info["model"] = (
                self._startup_model if self._restore_model_on_resume else None
            )
            if self._viewers:
                # A turn frame resuming on a connection already open: the new
                # session's broker has to know a page is there to answer it.
                session.on_viewer_presence(self._viewers)
            self._start_task = asyncio.ensure_future(
                _start_session(
                    session,
                    model=wanted if wanted != self._startup_model else None,
                    after=self._session_started,
                )
            )
        else:
            self._release_lock()
        self._note_change()

    async def checkpoint_close(self, timeout=5.0, *, terminal=False):
        """Close an idle hosted backend, leaving admission closed.

        Stop children and other writers first. A nonterminal close requires a
        strict resume factory; a terminal close does not. Refused preconditions
        leave the worker unchanged; an uncertain attempted close fences it.
        """
        if getattr(self.bus, "hosted_quiescing", False):
            await turn_inbox.stop_for(self.bus, "the agent is being checkpointed; send this again")
        async with self._lock:
            bus = self.bus
            if (
                getattr(bus, "runtime", "resident") != "job"
                or not bus.hosted_quiescing
                or self._fenced()
                or bus.hosted_turn_live
                or bus.hosted_frames
                or self.turn_in_flight()
                or (not terminal and self._resume_session is None)
                or (self._start_task is not None and not self._start_task.done())
                or (self._closing is not None and not self._closing.done())
            ):
                return False
            session = self.session
            if session is None:
                # Only a never-opened worker proves there is no backend to stop.
                return bool(terminal and not self._opened)
            close = getattr(session, "checkpoint_close", None)
            if close is None:
                bus.hosted_fenced = True
                return False
            ready = getattr(session, "checkpoint_ready", None)
            if ready is not None and not ready(terminal=terminal):
                return False
            self.closed = True
            self._reopen_with = self._resume_session
            try:
                clean = await asyncio.wait_for(close(timeout, terminal=terminal), timeout * 2 + 2)
            except (Exception, asyncio.CancelledError):
                clean = False
            if not clean:
                bus.hosted_fenced = True
                return False
            self.install(None)
            self._release_lock()
            self._note_change()
            return True

    async def _close_idle(self):
        async with self._lock:
            remaining = self._idle_remaining()
            if remaining is None or remaining > 0:
                return
            session, start = self.session, self._start_task
            self._start_task = None
            # Closed before the session is: a page arriving meanwhile waits on
            # the lock and then resumes, rather than getting the one closing.
            self.closed = True
            self.install(None)
            self._closed(CLOSE_IDLE, "no activity for %d seconds" % self._idle_timeout)
            _end_unfinished_turns(self._publish, self._turns)
            self._turns.clear()
            # Shielded: a stop cancelling this sweep waits for the close
            # rather than abandoning it halfway (a backend's child left behind).
            self._closing = asyncio.ensure_future(_end_session(start, session))
            await asyncio.shield(self._closing)
            self._release_lock()
            if self.session_events is not None:
                await self.session_events.emit_async("end", {"reason": "idle"})
        self._note_change()

    # -- who owns the agent -----------------------------------------------------

    def _closed(self, reason, detail=None):
        """Say why a session was closed (``agent_closed``), for every close."""
        observability.agent_closed(reason)
        self._publish(AgentClosed(reason=reason, detail=detail))

    def _claim(self):
        """Take the project's agent lock, ending an orphaned agent a killed
        predecessor left. ``False`` (reported to the page and the journal) when
        another live process holds it: two agents must never share one
        conversation."""
        if self._agent_lock is None:
            return True
        try:
            self._agent_lock.acquire()
        except (AgentAlreadyOpen, AgentRecoveryError) as exc:
            return self._claim_result(exc)
        return self._claim_result()

    async def _claim_async(self):
        """Acquire off the event loop while the holder's lifecycle lock is held."""
        if self._agent_lock is None:
            return True
        task = asyncio.create_task(asyncio.to_thread(self._agent_lock.acquire))
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # A thread cannot be cancelled. Keep the lifecycle lock until it
            # finishes, even if another cancellation arrives while waiting.
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:
                    break
            try:
                task.result()
            except Exception:
                pass
            else:
                self._agent_lock.release()
            raise
        except (AgentAlreadyOpen, AgentRecoveryError) as exc:
            return self._claim_result(exc)
        return self._claim_result()

    def _claim_result(self, exc=None):
        if exc is not None:
            self.lifecycle_error = str(exc)
            sys.stderr.write("error: could not open the agent session: %s\n" % (exc,))
            self._publish(
                AgentError(
                    stderr=str(exc),
                    remediation=(
                        "the agent is already running in another process for this project; stop that one first"
                        if isinstance(exc, AgentAlreadyOpen)
                        else "the previous agent could not be stopped; resolve the error and retry"
                    ),
                )
            )
            self._note_change(active=False)
            return False
        self.lifecycle_error = None
        if self._agent_lock.reaped is not None:
            sys.stderr.write(
                "warning: ended an orphaned agent process (pid %d) left by a previous run\n"
                % self._agent_lock.reaped
            )
        return True

    def claim(self):
        """``_claim`` for ``create_app``'s first session, built before the app
        runs."""
        return self._claim()

    def _release_lock(self):
        if self._agent_lock is not None:
            self._agent_lock.release()

    def _session_started(self, session):
        """A session's start has returned: note its process, so a successor can
        end it if this server is killed first."""
        if self._agent_lock is not None and session is self.session:
            self._agent_lock.record_agent(getattr(session, "process_id", None))

    # -- inputs accepted while the agent starts -----------------------------------

    def has_deferred(self):
        """Whether inputs are waiting for the agent to start; a new one waits
        behind them, so they are delivered in the order they were sent."""
        return bool(self._deferred)

    def turn_in_flight(self):
        """Whether any turn is running, queued, or waiting for the agent to start."""
        return bool(self._turns or self._deferred)

    def defer_turn(
        self,
        session,
        blocks,
        viewer,
        turn,
        principal=None,
        generation=None,
        send_check=None,
        on_send_refused=None,
    ):
        """Keep an input accepted while ``session`` is still starting, and
        deliver it once it is ready. It is never refused for being early: a
        resumed conversation can take a long time to come up. A start that
        fails ends it as rejected, with the reason."""
        self._deferred.append(
            (session, blocks, viewer, turn, principal, generation, send_check, on_send_refused)
        )
        self._publish(
            InputState(
                input_id="starting-%d" % turn,
                turn=turn,
                state="queued",
                detail="waiting for the agent to start",
            )
        )
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = asyncio.ensure_future(self._drain_deferred())

    async def _drain_deferred(self):
        while self._deferred:
            session, blocks, viewer, turn, principal, generation, send_check, on_send_refused = (
                self._deferred[0]
            )
            start = self._start_task if session is self.session else None
            if start is not None and not start.done():
                await asyncio.wait({start})
            # Still the session the input was accepted for? (A close in between
            # replaced it; the next one starts with this input unsent.)
            self._deferred.pop(0)
            reason = send_check() if send_check is not None else None
            if reason:
                self._publish(
                    InputState(
                        input_id="starting-%d" % turn,
                        turn=turn,
                        state="rejected",
                        detail=reason,
                    )
                )
                self._publish(TurnEnd(turn=turn, stop_reason="rejected", cost_usd=None))
                if on_send_refused is not None:
                    try:
                        await on_send_refused(reason)
                    except Exception as exc:
                        sys.stderr.write("warning: could not report input refusal: %r\n" % (exc,))
                continue
            if session is not self.session or session.agent_status() != AGENT_READY:
                self._publish(
                    InputState(
                        input_id="starting-%d" % turn,
                        turn=turn,
                        state="rejected",
                        detail="the agent did not start, so this message was not sent",
                    )
                )
                self._publish(TurnEnd(turn=turn, stop_reason="rejected", cost_usd=None))
                continue
            if getattr(self.bus, "runtime", "resident") == "job" and (
                not hosted_authority.holds(self.bus, principal)
                or generation != self.bus.hosted_turn_generation
            ):
                # Accepted under authority that has since ended or been taken
                # over: delivering it now would run it under no verified grant.
                self._publish(
                    InputState(
                        input_id="starting-%d" % turn,
                        turn=turn,
                        state="rejected",
                        detail="your access ended before the agent started, so this message was not sent",
                    )
                )
                self._publish(TurnEnd(turn=turn, stop_reason="rejected", cost_usd=None))
                continue
            hosted_authority.GENERATION.set(generation)
            try:
                if send_check is not None:
                    await session.submit_turn(
                        blocks,
                        viewer=viewer,
                        send_check=send_check,
                        on_send_refused=on_send_refused,
                    )
                else:
                    await session.submit_turn(blocks, viewer=viewer)
            except Exception as exc:
                sys.stderr.write("warning: could not deliver a waiting input: %r\n" % (exc,))
                self._publish(TurnEnd(turn=turn, stop_reason="rejected", cost_usd=None))

    # -- inputs an earlier run never delivered -------------------------------------

    async def _redeliver(self):
        """Send again each input an earlier process accepted but never gave its
        agent (``create_app`` ended the original as ``redelivered``): the same
        blocks, with the original's sender and ``client_id``, as a new turn
        that says which it replaces (``UserTurn.redelivery_of``), so it is
        never taken for a second thing the human said and never sent a third
        time. Opens the agent as any interaction would; an agent that does not
        come up ends each as rejected, with the reason."""
        for original, fields in list(self.redeliveries):
            self.redeliveries.remove((original, fields))
            session = await self.ensure(retry=True)
            if session is None or self._stopped:
                return
            bus = self.bus
            async with bus.turn_submission_lock:
                if session is not self.session:
                    return
                source = fields.get("automation_source")
                blocks = fields.get("blocks") or []
                # Resolved again: the log keeps a context block as sent, and
                # nobody is left to refuse it to, so one that no longer
                # resolves goes as a note saying so (turn_context.py).
                agent_blocks = await turn_context.agent_blocks(
                    blocks, bus=bus, serve_dir=getattr(bus, "serve_dir", None), refusal_notes=True
                )
                sent = bus.begin_turn(
                    agent_blocks,
                    by=fields.get("by"),
                    automation_source=source if source in AUTOMATION_SOURCES else None,
                )
                turn = bus.turn
                self._publish(
                    UserTurn(
                        turn=turn,
                        blocks=blocks,
                        client_id=fields.get("client_id"),
                        by=fields.get("by"),
                        principal_id=fields.get("principal_id"),
                        display=fields.get("display"),
                        automation_source=source,
                        review_notification_ids=fields.get("review_notification_ids"),
                        redelivery_of=original,
                    )
                )
                bus.mark_turn_submitted(turn)
                if session.agent_status() == AGENT_READY:
                    try:
                        await session.submit_turn(sent, viewer=None)
                    except Exception as exc:
                        sys.stderr.write(
                            "warning: could not re-send turn %d: %r\n" % (original, exc)
                        )
                        self._publish(TurnEnd(turn=turn, stop_reason="rejected", cost_usd=None))
                else:
                    self.defer_turn(session, sent, None, turn)

    # -- hosted session control (routes_session.py) ------------------------------

    async def launch(self):
        """Open the agent session if there is none live; ``True`` when one was
        opened (the app was idle-closed, cancelled, or its session had gone
        down), ``False`` when a session was already running or the app has
        stopped. Lifts a ``cancel``: only this reopens a cancelled session. A
        factory that raises leaves the app closed (``session`` stays ``None``),
        reported on stderr like any other failed open."""
        if self._stopped:
            return False
        async with self._lock:
            if self._fenced():
                return False  # nothing is opened, and a cancel stays in force
            self._cancelled = False
            if self._stopped:
                return False
            if self.closed:
                await self._resume()
                return self.session is not None
            if self._down and self._retry_with is not None:
                await self._replace_down()
                return self.session is not None
            return False

    async def cancel(self):
        """End the session now and keep it ended: a turn still running is ended
        as interrupted, the backend is closed (its broker denies every open
        permission request), and neither a page connecting nor a tool call
        reopens it; only ``launch`` does. Job authority is invalidated before
        waiting for the holder lock. Returns the turns it interrupted (possibly
        none), or ``None`` when there was no live session to end."""
        if getattr(self.bus, "durable_enabled", False):
            self.bus._durable_stopping = True
            await withdraw_durable(self.bus, self._registry)
        fenced_session = self.session
        stop = None
        if getattr(self.bus, "runtime", "resident") == "job":
            stop = hosted_authority.interrupt(self.bus, fenced_session)
        async with self._lock:
            self._cancelled = True
            session = self.session
            if getattr(self.bus, "runtime", "resident") == "job" and session is not fenced_session:
                stop = hosted_authority.interrupt(self.bus, session)
            if self._stopped or self.closed or session is None:
                if getattr(self.bus, "durable_enabled", False):
                    self.bus._durable_stopping = False
                return None
            start = self._start_task
            self._start_task = None
            # Closed before the session is, as for an idle close, so a request
            # arriving meanwhile waits on the lock and finds it cancelled.
            self.closed = True
            self._reopen_with = self._retry_with
            self.install(None)
            self._closed(CLOSE_CANCEL, "ended by a cancel request")
            if stop is not None:
                try:
                    await asyncio.shield(stop)
                except Exception:
                    # The stop callback permanently fences on uncertainty.
                    pass
            if getattr(self.bus, "durable_enabled", False):
                await session.stop_for_revocation()
            await _end_session(start, session)
            self._release_lock()
            interrupted = sorted(self._turns)
            _end_unfinished_turns(self._publish, self._turns)
            self._turns.clear()
            # In-flight authority was invalidated before backend shutdown.
        if getattr(self.bus, "durable_enabled", False):
            self.bus._durable_stopping = False
        self._note_change()
        return interrupted

    def report(self):
        """The session as the hosted front sees it: ``{"session_id", "agent",
        "cancelled", "turn", "turn_running", "waiting", "last_activity"}``. No
        backend, model or credential detail: hosted settings hide those."""
        status = self.status()
        return {
            "session_id": self._session_info["id"],
            "agent": status["agent"],
            "cancelled": self._cancelled,
            "turn": self.bus.turn,
            "turn_running": status["turn_running"],
            "waiting": status["waiting"],
            "last_activity": status["last_activity"],
        }

    # -- what reads the session at call time -------------------------------------

    def on_presence(self, count):
        """The registry's presence listener: ``count`` pages are connected.
        Reported to the broker and the status, but neither opens the agent nor
        keeps it open."""
        self._viewers = count
        try:
            if self.session is not None:
                self.session.on_viewer_presence(count)
        finally:
            self._note_change(active=False)

    def end_turn(self):
        """``bus.end_turn_handler``: a tool result asked to end the turn."""
        handler = getattr(self.session, "end_turn_after_tool", None)
        if handler is not None:
            handler()

    async def set_tool_table(self, table):
        """What ``retry_remotes`` hands a reached remote's tools to: the live
        session's ``set_tool_table``, or False (not taken) for a session that
        cannot take tools mid-session or while the app is closed, since the
        next session is built with every remote reached by then."""
        set_table = getattr(self.session, "set_tool_table", None)
        if set_table is None:
            return False
        return await set_table(table)

    def note_activity(self):
        """Something used this app without changing its status (a call through
        ``/mcp``): it is not idle."""
        self._note_change()

    def enter_activity_frame(self):
        """Hold idle shutdown while an accepted interaction is being admitted."""
        self._activity_frames += 1
        self._note_change()

    def leave_activity_frame(self):
        self._activity_frames -= 1
        self._note_change()

    # -- lifecycle ---------------------------------------------------------------

    async def start(self, background=()):
        """Start the session and this app's tasks; once only, and only once
        the socket the app is served on is listening.

        Listening first matters: a Codex backend's start() launches
        session/codex.py's stdio-to-HTTP MCP proxy (codex_mcp_stdio_bridge.py)
        as a subprocess of the app-server it also launches, and that proxy's
        first tools/list call reaches this app's own /mcp route while Codex's
        own session startup is still in progress. Starting the session before
        the socket accepts connections would point that first call at a port
        nothing is listening on yet, which Codex treats as the MCP server
        having failed, leaving every product tool unavailable for the rest of
        the session. A failure inside start() is reported as an event and
        never raised, so this cannot stop the page from being served either
        way.

        ``background`` is the product's own long-running coroutine functions,
        each called and started as a task once the session has started, and
        cancelled by ``stop``.
        """
        if self._started:
            raise RuntimeError("this app has already been started")
        self._started = True
        if getattr(self.bus, "durable_enabled", False):
            await recover_durable(self.bus, self._registry)
        # A session opened already (an app built closed, reached by a request
        # before this ran) was started when it was opened.
        if self.session is not None and self._start_task is None:
            await self.session.start()
            self._session_started(self.session)
        # Started here rather than in create_app, because create_app is called
        # by tests that have no running loop to own a background task and no
        # interest in one; a task per constructed app would leak a task per
        # test.
        tasks = [asyncio.ensure_future(run()) for run in background]
        tasks.append(asyncio.ensure_future(ping_forever(self._registry)))
        if self.redeliveries:
            tasks.append(asyncio.ensure_future(self._redeliver()))
        if self._review_watcher is not None:
            tasks.append(asyncio.ensure_future(self._review_watcher.run()))
        notifications = getattr(self._app, "agent_review_notifications", None)
        if notifications is not None:
            tasks.append(asyncio.ensure_future(notifications.run()))
        if (
            (self.session is not None or self.closed)
            and self._tools is not None
            and self._tools.unreached
        ):
            tasks.append(asyncio.ensure_future(retry_remotes(self._tools, self.bus, self)))
        if self._idle_timeout is not None:
            tasks.append(asyncio.ensure_future(self._sweep_idle()))
        self._tasks = tasks

    async def stop(self):
        """Cancel the app's tasks, close its session, close every viewer's
        socket, then run ``on_stop``. Idempotent: the teardown runs once, as
        a task of its own that cancelling a caller does not cancel, so a
        second call waits for the same one; and the ``on_stop`` hooks run
        however the rest of it ends, so a product's lock is released even
        then."""
        if self._stop_task is None:
            self._stop_task = asyncio.ensure_future(self._stop())
        await asyncio.shield(self._stop_task)

    async def _stop(self):
        self._stopped = True
        if getattr(self.bus, "runtime", "resident") == "job":
            hosted_authority.revoke(self.bus, None)
        for task in self._tasks:
            task.cancel()
        self._tasks = []
        await turn_inbox.stop_for(self.bus, "the server is shutting down")
        try:
            async with self._lock:
                # Before the viewers are told to go away, so a permission
                # request still open is denied and its event reaches the
                # browser on the socket that is about to close, rather than
                # vanishing with it. An idle close under way (the sweep just
                # cancelled) is finished, not abandoned.
                if self.closed:
                    if self._closing is not None:
                        await asyncio.shield(self._closing)
                else:
                    start, self._start_task = self._start_task, None
                    if self.session is not None:
                        self._closed(CLOSE_STOP, "the server is shutting down")
                    if self.session is not None and self._turns:
                        try:
                            await asyncio.wait_for(self.session.interrupt(), timeout=5)
                        except Exception as exc:
                            sys.stderr.write(
                                "warning: could not interrupt the agent: %r\n" % (exc,)
                            )
                    await _end_session(start, self.session)
                    self._release_lock()
                    if self.session_events is not None and self.session is not None:
                        await self.session_events.emit_async("end", {"reason": "shutdown"})
                inbox = getattr(self.bus, "durable_inbox", None)
                pending = set()
                if inbox is not None:
                    async with inbox._lock:
                        inputs = await inbox._get_index()
                        pending = {
                            entry[5] for entry in inputs.values() if entry[2] == "pending"
                        } - {entry[5] for entry in inputs.values() if entry[2] != "pending"}
                _end_unfinished_turns(self._publish, self._turns - pending)
                if inbox is not None:
                    async with inbox._lock:
                        await inbox._sync()
                self._turns.clear()
            feed = getattr(self._registry, "hosted_feed", None)
            if feed is not None:
                await feed.settled()
            # Viewers are told before the listener closes, so a browser
            # reconnects or falls back at once instead of waiting out its
            # liveness timeout, and so the bounded drain of the server is not
            # spent waiting on WebSocket handlers that would never return on
            # their own.
            await self._registry.close_all()
            if getattr(self.bus, "durable_inbox", None) is not None:
                for name in ("_accept_reconcile_task", "_interrupt_reconcile_task"):
                    task = getattr(self.bus, name, None)
                    if task is not None:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                await self._registry.close_ordered_events()
                await self.bus.durable_inbox.close()
        finally:
            self._note_change()
            await self._run_on_stop()

    async def _run_on_stop(self):
        """Every ``on_stop`` hook, each one's failure reported and the rest
        still run, a cancellation meanwhile included (re-raised after)."""
        cancelled = None
        for hook in list(self.on_stop):
            try:
                result = hook()
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError as exc:
                cancelled = exc
            except Exception as exc:
                sys.stderr.write("warning: a stop hook failed: %r\n" % (exc,))
        if cancelled is not None:
            raise cancelled

    async def _sweep_idle(self):
        interval = min(self._idle_timeout, IDLE_SWEEP_INTERVAL)
        while True:
            remaining = self._idle_remaining()
            if remaining is not None and remaining <= 0:
                await self._close_idle()
                remaining = None
            await asyncio.sleep(interval if remaining is None else min(interval, remaining))

    def _idle_remaining(self):
        """Seconds until the idle sweep closes this app, or ``None`` while
        something keeps it open: a turn running or queued, a permission
        request, an input waiting for the agent to start, or there being no
        open session to close. A page counts for nothing: the agent is the
        project's, and outlives and is opened without any page."""
        if self._idle_timeout is None or self.closed or self._stopped or self.session is None:
            return None
        busy = bool(
            self._turns
            or self._requests
            or self._deferred
            or turn_inbox.pending(self.bus)
            or self._activity_frames
            or getattr(self.session, "idle_busy", False)
            or (
                callable(getattr(self._app, "agent_idle_busy", None))
                and self._app.agent_idle_busy()
            )
            or (self._start_task is not None and not self._start_task.done())
        )
        if busy:
            self._idle_busy_seen = True
        elif self._idle_busy_seen:
            self._last_active = time.monotonic()
            self._idle_busy_seen = False
        set_idle_since = getattr(self.session, "set_idle_since", None)
        if set_idle_since is not None:
            set_idle_since(None if busy else self._last_active)
        if busy or getattr(self.session, "compacting", False):
            return None
        return self._idle_timeout - (time.monotonic() - self._last_active)

    # -- status ------------------------------------------------------------------

    def status(self):
        """``{"agent", "turn_running", "waiting", "attention",
        "last_activity", "viewers"}``: the agent's status (connecting, ready,
        unavailable, or ``AGENT_CLOSED``), whether a turn is running, whether
        the agent waits on the human (a permission request open, or an
        ``attention`` raised since their last turn, whose ``title: body`` is
        ``attention``), when anything last changed (epoch seconds), and how
        many pages are connected."""
        if self._stopped or self.closed:
            agent = AGENT_CLOSED
        elif self.session is None:
            agent = AGENT_UNAVAILABLE
        else:
            agent = self.session.agent_status()
        return {
            "agent": agent,
            "turn_running": bool(self._turns),
            "waiting": bool(self._requests) or self._attention is not None,
            "attention": self._attention,
            "last_activity": self._last_activity,
            "viewers": self._viewers,
            "lifecycle_error": self.lifecycle_error,
            # Read from the live process, never from the last logged status.
            "pid": None if agent == AGENT_CLOSED else getattr(self.session, "process_id", None),
        }

    def _observe(self, wire):
        kind = wire.get("kind")
        turn = wire.get("turn")
        if self._activity_sink is not None:
            if (
                kind in ("text_delta", "thinking_delta")
                and turn in self._turns
                and wire.get("text")
            ):
                now = time.monotonic()
                if self._activity_last is None or now - self._activity_last >= 1:
                    self._activity_last = now
                    self._report_activity(kind, turn)
            elif kind == "tool_use" and turn in self._turns:
                tool_id = wire.get("tool_use_id")
                if isinstance(tool_id, str) and tool_id:
                    self._activity_tools[tool_id] = turn
                    self._report_activity(kind, turn, tool_id)
            elif kind == "tool_result":
                tool_id = wire.get("tool_use_id")
                turn = self._activity_tools.pop(tool_id, None)
                if turn is not None:
                    self._report_activity(kind, turn, tool_id)
        if kind == "user_turn":
            self._turns.add(wire.get("turn"))
            self._activity_last = None
            if self._activity_sink is not None:
                self._report_activity("turn_started", wire.get("turn"))
            self._attention = None
        elif kind == "turn_end":
            turn = wire.get("turn")
            if turn in self._turns and self._activity_sink is not None:
                self._report_activity("turn_finished", turn)
            self._turns.discard(turn)
        elif kind in ("permission_request", "form_request"):
            self._requests.add(wire.get("request_id"))
        elif kind in ("permission_resolved", "form_resolved"):
            self._requests.discard(wire.get("request_id"))
        elif kind == "attention":
            self._attention = "%s: %s" % (wire.get("title", ""), wire.get("body", ""))
        elif kind == "agent_status":
            self._down = self.session is not None and wire.get("status") == AGENT_UNAVAILABLE
        else:
            return
        self._note_change()

    def _report_activity(self, kind, turn, tool_id=None):
        event = {"kind": kind, "turn": turn}
        if tool_id is not None:
            event["tool_use_id"] = tool_id
        try:
            self._activity_sink(event)
        except Exception:
            sys.stderr.write("warning: hosted activity sink failed\n")

    def _note_change(self, active=True):
        """Tell the status listeners. ``active`` says the change is the agent
        or its human at work, which restarts the idle clock; a page coming or
        going is not."""
        self._last_activity = time.time()
        if active:
            self._last_active = time.monotonic()
            if self._idle_timeout is not None:
                self._idle_remaining()
        for listen in list(self.status_listeners):
            try:
                listen()
            except Exception as exc:
                sys.stderr.write("warning: an app status listener failed: %r\n" % (exc,))


async def _start_session(session, model=None, after=None):
    """Start a resumed ``session`` and, when ``model`` is given, switch it
    back to that model: the one the human chose before the app closed, which
    its factory knew nothing of. The switch publishes ``agent_model_changed``
    like one made from the page. ``after(session)`` is called once the start
    has returned, whatever it came to (the holder notes the agent's process)."""
    try:
        await session.start()
    except Exception as exc:
        sys.stderr.write("warning: the agent session did not start: %r\n" % (exc,))
        return
    finally:
        if after is not None:
            after(session)
    if model is None:
        return
    if session.agent_status() != AGENT_READY:
        sys.stderr.write(
            "warning: the resumed agent session is not ready, so it stays on its "
            "starting model rather than %s\n" % model
        )
        return
    try:
        await session.set_model(model)
    except Exception as exc:
        sys.stderr.write(
            "warning: could not switch the resumed agent session back to %s: %r\n" % (model, exc)
        )


async def _end_session(start, session):
    """Cancel ``start`` (a session's start task, or None) if still running,
    then close ``session`` (or nothing, for None)."""
    if start is not None and not start.done():
        start.cancel()
        try:
            await start
        except asyncio.CancelledError:
            pass
    if session is None:
        return
    try:
        await session.close()
    except Exception as exc:
        sys.stderr.write("warning: the agent session did not close cleanly: %r\n" % (exc,))


def _end_unfinished_turns(publish, turns):
    """End each of ``turns`` as interrupted through ``publish``: turns whose
    backend is gone (a killed process, a session that went down) and will
    never end them, so a page does not show them as running."""
    for turn in sorted(turns):
        publish(TurnEnd(turn=turn, stop_reason="interrupted", cost_usd=None))


async def serve(app, host, port, on_ready=None, background=()):
    """Serve ``app`` on ``host``:``port`` until interrupted.

    Binds with ``start_serving=False`` and then explicitly awaits
    ``Server.start_serving()`` before calling ``on_ready``: binding alone
    only creates the socket, the kernel does not call ``listen()`` on it
    until serving actually starts, so a caller connecting between bind and
    that call would see a refused connection. ``on_ready`` therefore
    describes a socket that is already accepting connections, not one that
    merely will be. ``on_ready`` may be a plain function or a coroutine
    function; if calling it returns an awaitable, that awaitable is awaited
    before this function proceeds, which lets a caller offload blocking
    work (such as opening a browser) onto the event loop's executor instead
    of running it inline on the loop that is meant to already be serving.

    Between the two, the app is started (``app.agent_start``, with
    ``background``: the product's own long-running coroutine functions, Mesh's
    models watcher's ``run`` for one), and on the way out it is stopped
    (``app.agent_stop``) before the listener closes. Functions rather than
    coroutines, so nothing is created that a failed bind would leave never
    awaited. The review watcher (``app.agent_review_watcher``) is started
    the same way without being listed, since ``create_app`` built it.

    ``start_serving()`` alone is enough to keep the server accepting
    connections; nothing further needs to run for that to continue, so this
    then simply blocks until the caller cancels the task (``KeyboardInterrupt``
    in the CLI). ``asyncio.Server.serve_forever()`` is deliberately not used
    for that block: its own ``CancelledError`` handler runs an *unbounded*
    ``close()`` plus ``wait_closed()`` internally before re-raising, which
    would defeat ``SHUTDOWN_DRAIN_TIMEOUT`` below by blocking on any
    still-open connection before this function's own bounded wait ever gets
    a chance to run. Shutdown, on ``KeyboardInterrupt`` or task cancellation,
    stops accepting new connections and waits up to
    ``SHUTDOWN_DRAIN_TIMEOUT`` for in-flight requests to finish; past that
    bound it returns anyway, since microdot has no way to cut an in-flight
    request off short of dropping the connection.

    An app built with an identity (``create_app(identity=...)``) is refused
    here too (``ValueError``) when ``host`` is not loopback: this is the
    address actually bound, and ``create_app``'s ``host`` only decided its
    allowlists.
    """
    auth = getattr(app, "agent_auth", None)
    check_bind(getattr(auth, "identity", None), net.bind_from_address(host))
    server = await app.start_server(host=host, port=port, start_serving=False)
    await server.start_serving()
    try:
        await app.agent_start(background)
        if on_ready is not None:
            result = on_ready()
            if inspect.isawaitable(result):
                await result
        await asyncio.Event().wait()
    finally:
        observability.stop_loop_monitor()
        await app.agent_stop()
        await close_server(server)


async def close_server(server):
    """Stop ``server`` accepting connections and wait up to
    ``SHUTDOWN_DRAIN_TIMEOUT`` for the requests in flight."""
    server.close()
    try:
        await asyncio.wait_for(server.wait_closed(), timeout=SHUTDOWN_DRAIN_TIMEOUT)
    except asyncio.TimeoutError:
        pass
