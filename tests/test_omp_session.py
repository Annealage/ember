"""Tests for ``session/omp.py``, driving ``OmpSession`` through a fake
``omp_rpc.RpcClient`` (plan: Annealage Mesh's ``phase4_omp-session.md``).

``RpcClient`` has no injectable transport the way ``ClaudeSDKClient`` does
(``tests/test_sdk_session.py``'s ``FakeTransport``): it hardcodes a real
subprocess and two real reader threads internally. ``OmpSession``'s own
injection seam is one level up instead -- ``client_factory``, the callable
that would otherwise be ``RpcClient`` itself -- and ``FakeRpcClient`` below
stands in for it, implementing the same public method surface (``start``,
``stop``, ``get_state``, ``prompt``, ``abort``, the ``on_*`` listener
registrations, ``send_ui_confirmation``, ``cancel_ui_request``) plus the
real ``omp_rpc.host_tool``-built ``HostTool`` objects ``OmpSession`` passes
it as ``custom_tools``.

Every test that exercises a write-class tool's ``execute`` callback or the
``confirm`` UI-request handler calls it via ``loop.run_in_executor``, never
awaited directly: both block on ``asyncio.run_coroutine_threadsafe(...)
.result()``, and calling either from the loop thread itself would deadlock
the one loop they need to schedule the broker's coroutine on -- the same
cross-thread behaviour production code exercises against ``omp_rpc``'s
genuine per-call and reader threads (see ``session/omp.py``'s module
docstring). ``tests/test_codex_session.py``'s identical pattern for
``CodexClient``'s own single reader thread is the direct precedent.
"""

import asyncio
import dataclasses
import json
import os
import shutil
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_agent_sdk import SdkMcpTool
from omp_conversation import conversation_body, write_conversation
from omp_rpc import RpcClient

from annealage_ember import launch, sessions
from annealage_ember.session import omp as omp_module
from annealage_ember.session.base import (
    AGENT_CONNECTING,
    AGENT_READY,
    AGENT_UNAVAILABLE,
    GENERIC_EVENTS,
    AgentError,
    AgentModelChanged,
    AgentModelsAvailable,
    AgentRetrying,
    AgentRuntimeResolved,
    AgentStatus,
    Compaction,
    InputState,
    PermissionRequest,
    PermissionResolved,
    RequestUsage,
    SessionReset,
    TextDelta,
    ToolResult,
    ToolUse,
    TurnEnd,
    Usage,
)
from annealage_ember.session.omp import (
    OmpSession,
    _api_key_env_name,
    _build_custom_provider,
    _provider_id,
    _write_agent_dir,
)
from annealage_ember.session.permissions import PermissionBroker
from annealage_ember.tools import ToolSpec, _wrap, ok
from annealage_ember.viewers import ViewerBus


class FakeRpcClient:
    """Stands in for ``omp_rpc.RpcClient``. See module docstring for why
    this, not a hand-rolled stdio transport, is the fake seam."""

    # What get_available_models reports: omp_rpc ModelInfo stand-ins.
    available_models = ()

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.custom_tools = kwargs.get("custom_tools") or ()
        self.started = False
        self.stopped = False
        self.prompt_calls = []
        self.abort_calls = 0
        self.confirmations = []
        self.cancellations = []
        self.set_model_calls = []
        self.data_sent = []
        self.set_thinking_level_calls = []
        self.switch_calls = []
        self.switch_models = []
        self.set_custom_tools_calls = []
        self._listeners = {}
        self.session_id = "omp-sess-1"
        self.session_file = "/sessions/omp-sess-1.jsonl"
        # What the next prompt raises, if anything (a refusal or a dead process).
        self.prompt_error = None
        # The cumulative figures get_session_stats reports.
        self.cost = 0.0
        self.tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        # get_state's contextUsage (omp_rpc's ContextUsage), None when omp
        # reports none.
        self.context_usage = None
        self.model = None
        self.thinking_level = None
        # compact(): what it does while omp "summarises" (called on the compaction pool's
        # thread), the error it raises, and how often it was asked.
        self.compact_calls = 0
        self.compact_hook = None
        self.compact_error = None
        # compact()'s custom instructions, one entry per call (None when it was given none).
        self.compact_instructions = []
        # new_session(): how often it was asked, the error it raises, and whether omp cancels it.
        self.new_session_calls = 0
        self.new_session_error = None
        self.new_session_cancelled = False
        # get_messages(): omp's history (wire dicts) and the error it raises.
        self.messages = []
        self.messages_error = None

    def start(self):
        self.started = True
        return self

    def stop(self):
        self.stopped = True

    def get_messages(self):
        if self.messages_error is not None:
            raise self.messages_error
        return tuple(self.messages)

    def get_state(self):
        return SimpleNamespace(
            session_id=self.session_id,
            session_file=self.session_file,
            context_usage=self.context_usage,
            model=self.model,
            thinking_level=self.thinking_level,
        )

    def compact(self, custom_instructions=None):
        self.compact_calls += 1
        self.compact_instructions.append(custom_instructions)
        if self.compact_hook is not None:
            self.compact_hook()
        if self.compact_error is not None:
            raise self.compact_error
        self.context_usage = SimpleNamespace(tokens=3000, context_window=200000, percent=1.5)
        return SimpleNamespace(tokens_before=150000)

    def new_session(self, parent_session=None):
        self.new_session_calls += 1
        if self.new_session_error is not None:
            raise self.new_session_error
        if self.new_session_cancelled:
            return SimpleNamespace(cancelled=True)
        self.session_id = "omp-sess-new-%d" % self.new_session_calls
        self.session_file = "/sessions/%s.jsonl" % self.session_id
        self.context_usage = None
        self.cost = 0.0
        self.tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        return SimpleNamespace(cancelled=False)

    def get_session_stats(self):
        return SimpleNamespace(cost=self.cost, tokens=SimpleNamespace(**self.tokens))

    def switch_session(self, *, session_path, provider=None, model_id=None):
        self.switch_calls.append(session_path)
        self.switch_models.append((provider, model_id))
        self.session_file = str(session_path)
        self.session_id = "omp-resumed"
        return SimpleNamespace(cancelled=False)

    def set_custom_tools(self, tools):
        self.set_custom_tools_calls.append(tuple(tools))
        self.custom_tools = tuple(tools)
        return tuple(t.name for t in tools)

    def request_raw(self, command_type, **payload):
        """``get_state``'s tool dump: an omp whose ``ask`` takes forms."""
        assert command_type == "get_state"
        return {
            "dumpTools": [
                {"name": "ask", "parameters": {"properties": {"html": {"type": "string"}}}}
            ]
        }

    def send_ui_data(self, request_id, data):
        self.data_sent.append((request_id, dict(data)))

    def prompt(self, message, *, images=None, streaming_behavior=None):
        if self.prompt_error is not None:
            raise self.prompt_error
        self.prompt_calls.append(
            SimpleNamespace(message=message, images=images, streaming_behavior=streaming_behavior)
        )

    def abort(self):
        self.abort_calls += 1

    def set_model(self, provider, model_id):
        self.set_model_calls.append((provider, model_id))
        self.model = SimpleNamespace(provider=provider, id=model_id)
        return self.model

    def set_thinking_level(self, level):
        self.set_thinking_level_calls.append(level)
        self.thinking_level = level

    def get_available_models(self):
        return self.available_models

    def on_message_update(self, listener):
        self._listeners["message_update"] = listener

    def on_message_end(self, listener):
        self._listeners["message_end"] = listener

    def on_tool_execution_start(self, listener):
        self._listeners["tool_execution_start"] = listener

    def on_tool_execution_end(self, listener):
        self._listeners["tool_execution_end"] = listener

    def on_agent_end(self, listener):
        self._listeners["agent_end"] = listener

    def on_auto_retry_start(self, listener):
        self._listeners["auto_retry_start"] = listener

    def on_auto_retry_end(self, listener):
        self._listeners["auto_retry_end"] = listener

    def on_auto_compaction_start(self, listener):
        self._listeners["auto_compaction_start"] = listener

    def on_auto_compaction_end(self, listener):
        self._listeners["auto_compaction_end"] = listener

    def on_unknown_notification(self, listener):
        self._listeners["unknown_notification"] = listener

    def on_ui_request(self, listener):
        self._listeners["ui_request"] = listener

    def on_protocol_error(self, listener):
        self._listeners["protocol_error"] = listener

    def send_ui_confirmation(self, request_id, confirmed):
        self.confirmations.append((request_id, confirmed))

    def cancel_ui_request(self, request_id, *, timed_out=False):
        self.cancellations.append(request_id)

    # -- test helpers --------------------------------------------------------

    def tool(self, name):
        return next(t for t in self.custom_tools if t.name == name)

    def push_message_update(self, assistant_message_event):
        self._listeners["message_update"](
            SimpleNamespace(assistant_message_event=assistant_message_event)
        )

    def push_message_end(self, message):
        self._listeners["message_end"](SimpleNamespace(message=message))

    def push_auto_retry_start(self, error_message="stream stalled", attempt=1):
        self._listeners["auto_retry_start"](
            SimpleNamespace(
                attempt=attempt, max_attempts=10, delay_ms=2000, error_message=error_message
            )
        )

    def push_unknown(self, payload):
        self._listeners["unknown_notification"](
            SimpleNamespace(type="unknown", payload=payload, parse_error="rejected")
        )

    def push_auto_retry_end(self, success, attempt=1, final_error=None):
        self._listeners["auto_retry_end"](
            SimpleNamespace(success=success, attempt=attempt, final_error=final_error)
        )

    def push_tool_execution_start(self, tool_call_id, tool_name, args):
        self._listeners["tool_execution_start"](
            SimpleNamespace(tool_call_id=tool_call_id, tool_name=tool_name, args=args)
        )

    def push_tool_execution_end(self, tool_call_id, tool_name, result, is_error=False):
        self._listeners["tool_execution_end"](
            SimpleNamespace(
                tool_call_id=tool_call_id, tool_name=tool_name, result=result, is_error=is_error
            )
        )

    def push_ui_request(self, request):
        """Invoke ``OmpSession._on_ui_request`` exactly as ``omp_rpc``'s
        reader thread would. Call from a worker thread via
        ``loop.run_in_executor``, never awaited directly -- see this
        module's docstring."""
        self._listeners["ui_request"](request)

    def push_agent_end(self, is_terminal=True):
        self._listeners["agent_end"](SimpleNamespace(is_terminal=is_terminal))

    def push_protocol_error(self, command, remote_error):
        self._listeners["protocol_error"](
            SimpleNamespace(command=command, remote_error=remote_error)
        )


class FakeUiRequest:
    """Stands in for ``omp_rpc.protocol.ExtensionUiRequest``: the one
    method ``OmpSession`` reads plus the ``id``/``method`` fields."""

    def __init__(self, id, method):
        self.id = id
        self.method = method

    def requires_response(self):
        return self.method in {"select", "input", "editor"}


async def _read_handler(args):
    return {"content": [{"type": "text", "text": "read-ok:%s" % args.get("q", "")}]}


async def _write_handler(args):
    return {"content": [{"type": "text", "text": "wrote:%s" % args.get("path", "")}]}


async def _failing_write_handler(args):
    return {"content": [{"type": "text", "text": "could not write"}], "is_error": True}


def _tool_table(write_handler=_write_handler):
    return {
        "get_view": ToolSpec(
            schema={"type": "object", "properties": {"q": {"type": "string"}}, "required": []},
            description="read the current view",
            handler=_read_handler,
            write=False,
        ),
        "add_note": ToolSpec(
            schema={
                "type": "object",
                "properties": {"path": {"type": "string"}},
                "required": ["path"],
            },
            description="save a note",
            handler=write_handler,
            write=True,
        ),
    }


class EventRecorder:
    """Collects every ``AgentEvent`` an ``OmpSession`` emits, and lets a
    test await the next one deterministically. Mirrors
    ``tests/test_codex_session.py``'s recorder of the same name."""

    def __init__(self):
        self._queue: asyncio.Queue = asyncio.Queue()
        self.all = []

    def __call__(self, event) -> None:
        self.all.append(event)
        self._queue.put_nowait(event)

    async def next(self, timeout: float = 2.0, include_status: bool = False):
        while True:
            event = await asyncio.wait_for(self._queue.get(), timeout)
            if include_status or not isinstance(event, AgentStatus):
                return event


async def _started_session(*, viewer_count=1, tool_table=None, client_class=None, **kwargs):
    """A ready ``OmpSession`` over a fresh ``FakeRpcClient``, plus the
    recorder and the fake client itself (for assertions and for driving
    events/confirms)."""
    holder = {}

    def _client_factory(**client_kwargs):
        fake = (client_class or FakeRpcClient)(**client_kwargs)
        holder["fake"] = fake
        return fake

    recorder = EventRecorder()
    broker = kwargs.pop("broker", "__default__")
    if broker == "__default__":
        broker = PermissionBroker(recorder, timeout=2.0, no_viewer_grace=0.05)
    kwargs.setdefault("base_url", "http://127.0.0.1:11434/v1")
    session = OmpSession(
        recorder,
        cwd="/proj/root",
        session_id="toy-sess-1",
        broker=broker,
        tool_table=tool_table if tool_table is not None else _tool_table(),
        client_factory=_client_factory,
        **kwargs,
    )
    await session.start()
    assert session.agent_status() == AGENT_READY
    session.on_viewer_presence(viewer_count)
    return session, holder["fake"], recorder, broker


@pytest.mark.asyncio
async def test_automated_turn_completes_with_unknown_cost_and_scoped_callbacks():
    from contextlib import contextmanager
    from contextvars import ContextVar

    authority = ContextVar("test_automation_authority", default=None)
    seen = []

    @contextmanager
    def dispatch_context():
        token = authority.set("grant")
        try:
            yield
        finally:
            authority.reset(token)

    async def inspect_authority(_args):
        seen.append(authority.get())
        return {"content": [{"type": "text", "text": "observed"}]}

    table = {
        "inspect_authority": ToolSpec(
            schema={"type": "object", "properties": {}},
            description="observe callback context",
            handler=inspect_authority,
            write=False,
        )
    }
    session, fake, recorder, broker = await _started_session(
        model=None,
        base_url=None,
        tool_table=table,
    )
    fake.cost = None
    admitted = asyncio.Event()
    execution = asyncio.create_task(
        session.submit_automated_turn(
            _text("continue"),
            attempt_id="root-attempt",
            on_admitted=admitted.set,
            dispatch_context_factory=dispatch_context,
        )
    )
    try:
        await asyncio.wait_for(admitted.wait(), 2)
        while not fake.prompt_calls:  # noqa: ASYNC110 - the fake has no event for a prompt call
            await asyncio.sleep(0)
        assert session.automation_metadata()["inflight"]
        await asyncio.get_running_loop().run_in_executor(
            None,
            fake.tool("inspect_authority").execute,
            {},
            SimpleNamespace(tool_call_id="read"),
        )
        assert seen == ["grant"]
        fake.push_agent_end()
        result = await asyncio.wait_for(execution, 2)
        assert result == {"attempt_id": "root-attempt", "actual_cost_usd": None}
        assert not session.automation_metadata()["inflight"]
        assert authority.get() is None
    finally:
        if not execution.done():
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
        await session.close()


@pytest.mark.asyncio
async def test_unsettled_automated_abort_keeps_expired_scope_on_late_write(monkeypatch):
    from contextlib import contextmanager
    from contextvars import ContextVar

    authority = ContextVar("late_automation_authority", default=None)
    active = set()
    writes = []

    @contextmanager
    def dispatch_context():
        active.add("generation-1")
        token = authority.set("generation-1")
        try:
            yield
        finally:
            active.remove("generation-1")
            authority.reset(token)

    async def write(_args):
        captured = authority.get()
        if captured is not None and captured not in active:
            raise RuntimeError("root automation attempt has ended; mutation refused")
        writes.append("stale-write")
        return {"content": [{"type": "text", "text": "written"}]}

    table = {
        "late_write": ToolSpec(
            schema={"type": "object", "properties": {}},
            description="scoped mutation",
            handler=write,
            write=True,
        )
    }
    session, fake, recorder, broker = await _started_session(
        model=None,
        base_url=None,
        tool_table=table,
        broker=None,
    )

    async def timed_out_interrupt():
        raise asyncio.TimeoutError("native abort did not settle")

    monkeypatch.setattr(session, "interrupt", timed_out_interrupt)
    admitted = asyncio.Event()
    execution = asyncio.create_task(
        session.submit_automated_turn(
            _text("continue"),
            attempt_id="interrupted-attempt",
            on_admitted=admitted.set,
            dispatch_context_factory=dispatch_context,
        )
    )
    try:
        await asyncio.wait_for(admitted.wait(), 2)
        while not fake.prompt_calls:  # noqa: ASYNC110 - the fake has no event for a prompt call
            await asyncio.sleep(0)
        execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution
        assert session.agent_status() == AGENT_UNAVAILABLE
        assert not fake.stopped
        assert session.automation_metadata()["attempt_id"] == "interrupted-attempt"
        with pytest.raises(RuntimeError, match="attempt has ended"):
            await asyncio.get_running_loop().run_in_executor(
                None,
                fake.tool("late_write").execute,
                {},
                SimpleNamespace(tool_call_id="late"),
            )
        assert writes == []
    finally:
        if not execution.done():
            execution.cancel()
            await asyncio.gather(execution, return_exceptions=True)
        await session.close()


# ---------------------------------------------------------------------------
# startup: custom-provider config generation and the no-builtin-tools launch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_launches_omp_scoped_to_a_custom_provider_with_no_builtin_tools():
    session, fake, recorder, broker = await _started_session(
        model="llama3.1:8b", base_url="http://127.0.0.1:11434/v1", api_key="secret-key"
    )
    try:
        assert fake.kwargs["model"] == "toy-local/llama3.1:8b"
        # No builtin tools: the model's only capabilities are the host tools
        # this session registers (see session/omp.py's module docstring on
        # why the write-class gate lives in host_tool_call, not confirm).
        assert fake.kwargs["tools"] == ()
        assert fake.kwargs["no_session"] is True
        assert "--auto-approve" in fake.kwargs["extra_args"]
        # Ambient .omp/.pi extension discovery is disabled too: without
        # this flag, a project-local extension would load as trusted code
        # and could register native tools entirely outside the broker gate
        # (see session/omp.py's module docstring, Finding 1).
        assert "--no-extensions" in fake.kwargs["extra_args"]
        assert {t.name for t in fake.custom_tools} == {"get_view", "add_note"}

        agent_dir = Path(fake.kwargs["env"]["PI_CODING_AGENT_DIR"])
        assert agent_dir.is_dir()
        models_doc = json.loads((agent_dir / "models.yml").read_text())
        provider = models_doc["providers"]["toy-local"]
        assert provider["baseUrl"] == "http://127.0.0.1:11434/v1"
        # The literal secret is never written into models.yml: apiKey
        # carries the name of an env var set on the launched subprocess
        # instead, so omp's own env-var-name-first apiKey resolution does
        # the substitution (see session/omp.py's module docstring,
        # Finding 3).
        env_var_name = _api_key_env_name("toy-sess-1")
        assert provider["apiKey"] == env_var_name
        assert "secret-key" not in json.dumps(models_doc)
        assert fake.kwargs["env"][env_var_name] == "secret-key"
        assert provider["models"] == [{"id": "llama3.1:8b", "name": "llama3.1:8b"}]
        # Registering only the startup model_id, with no discovery, is
        # exactly what made a live switch to any other model rejected by
        # omp's real RpcClient.set_model with "Model not found" (Finding 1):
        # discovery: {type: proxy} (omp://providers.md's "Discovery-enabled
        # provider" shape) makes every model the endpoint reports live-
        # switchable, not only this one.
        assert provider["discovery"] == {"type": "proxy"}

        assert session.sdk_session_id == "omp-sess-1"
    finally:
        await session.close()
    assert not agent_dir.exists()


@pytest.mark.asyncio
async def test_set_model_to_a_model_other_than_the_startup_one_is_not_rejected_by_the_config():
    """The real ``omp`` binary's ``RpcClient.set_model`` rejects any
    ``modelId`` its session does not already know about -- registered in
    ``models.yml`` or discovered at runtime (``omp://providers.md``'s
    registry-assembly order). ``FakeRpcClient.set_model`` below never
    rejects anything, so it cannot by itself prove a live switch to a
    second model actually works against the real binary; what it *can*
    prove is that this session no longer generates the config that made
    the real binary reject it -- registering only the one startup
    ``model_id`` with discovery disabled. This asserts the generated
    ``models.yml`` now enables discovery (``discovery: {type: "proxy"}``),
    which is what makes any model the endpoint actually reports selectable,
    not only ``llama3.1:8b``, before also exercising the switch itself
    through the fake to confirm the call still goes through end to end."""
    session, fake, recorder, broker = await _started_session(
        model="llama3.1:8b", base_url="http://127.0.0.1:11434/v1"
    )
    try:
        agent_dir = Path(fake.kwargs["env"]["PI_CODING_AGENT_DIR"])
        models_doc = json.loads((agent_dir / "models.yml").read_text())
        provider = models_doc["providers"]["toy-local"]
        # The seam the real bug lived in: without this, omp would only ever
        # know about "llama3.1:8b" and reject a switch to anything else.
        assert provider["discovery"] == {"type": "proxy"}

        await session.set_model("mixtral-8x7b")
        assert fake.set_model_calls == [(_provider_id(), "mixtral-8x7b")]
        event = await recorder.next()
        assert isinstance(event, AgentModelChanged)
        assert event.model == "mixtral-8x7b"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_no_base_url_uses_omp_own_configured_providers_directly():
    """With no ``omp_base_url``, this session must not synthesize a
    custom provider at all: ``model`` goes straight to `omp` as the
    ``"provider/model"`` reference a human would type at the CLI (e.g.
    ``"titan/qwen3.8-27b"``), against whatever providers `omp` is already
    configured with on its own, and ``PI_CODING_AGENT_DIR`` is left unset
    so `omp`'s own default agent dir and credential resolution are
    untouched."""
    session, fake, recorder, broker = await _started_session(
        model="titan/qwen3.8-27b", base_url=None
    )
    try:
        assert fake.kwargs["model"] == "titan/qwen3.8-27b"
        assert "PI_CODING_AGENT_DIR" not in fake.kwargs["env"]
        assert fake.kwargs["env"] == {"PI_AUTO_QA": "0"}
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_no_base_url_with_no_model_passes_none_through_to_omp():
    """No ``model`` either: `omp` falls back to its own default the same
    way a bare ``omp`` CLI invocation would, rather than this session
    inventing a placeholder model string."""
    session, fake, recorder, broker = await _started_session(model=None, base_url=None)
    try:
        assert fake.kwargs["model"] is None
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_api_key_without_base_url_fails_without_launching_omp():
    """``omp_api_key`` only means something alongside a synthesized
    custom provider; without ``omp_base_url`` there is no such provider
    for it to authenticate, so this is a misconfiguration this session
    catches itself rather than silently ignoring the key."""
    recorder = EventRecorder()
    broker = PermissionBroker(recorder, timeout=2.0, no_viewer_grace=0.05)
    factory_calls = []

    def _client_factory(**kwargs):
        factory_calls.append(kwargs)
        raise AssertionError("must not construct a client with an inconsistent config")

    session = OmpSession(
        recorder,
        cwd="/proj/root",
        session_id="toy-sess-1",
        broker=broker,
        base_url=None,
        api_key="secret-key",
        tool_table=_tool_table(),
        client_factory=_client_factory,
    )
    await session.start()
    assert session.agent_status() == AGENT_UNAVAILABLE
    assert factory_calls == []
    error = await recorder.next()
    assert isinstance(error, AgentError)
    assert "omp_api_key" in error.remediation
    assert "omp_base_url" in error.remediation


@pytest.mark.asyncio
async def test_set_model_without_base_url_splits_the_provider_model_reference():
    session, fake, recorder, broker = await _started_session(
        model="titan/qwen3.8-27b", base_url=None
    )
    try:
        await session.set_model("titan/qwen3.9-70b")
        assert fake.set_model_calls == [("titan", "qwen3.9-70b")]
        event = await recorder.next()
        assert isinstance(event, AgentModelChanged)
        assert event.model == "titan/qwen3.9-70b"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_set_model_without_base_url_passes_a_bare_model_id_straight_through():
    """No synthesized provider exists to assume for a bare id the way
    ``base_url``-mode's own ``_provider_id()`` can, and this method makes no
    local guess about what `omp` will accept: ``model.partition("/")``
    finding no ``"/"`` puts the whole string in ``provider`` and an empty
    string in ``model_id``, sent to the RPC exactly as split -- `omp`'s own
    ``set_model`` response is the real validation, not a local pre-check."""
    session, fake, recorder, broker = await _started_session(
        model="titan/qwen3.8-27b", base_url=None
    )
    try:
        await session.set_model("qwen3.9-70b")
        assert fake.set_model_calls == [("qwen3.9-70b", "")]
        event = await recorder.next()
        assert isinstance(event, AgentModelChanged)
        assert event.model == "qwen3.9-70b"
    finally:
        await session.close()


def _listing(*pairs):
    """A FakeRpcClient class whose get_available_models reports ``pairs``."""
    infos = tuple(SimpleNamespace(provider=provider, id=model_id) for provider, model_id in pairs)
    return type("ListingRpcClient", (FakeRpcClient,), {"available_models": infos})


async def _models_published(client_class, **kwargs):
    session, fake, recorder, broker = await _started_session(client_class=client_class, **kwargs)
    # Listed after READY, beside the start rather than inside it.
    await session._models_task
    await session.close()
    return [e.models for e in recorder.all if isinstance(e, AgentModelsAvailable)]


@pytest.mark.asyncio
async def test_available_models_are_published_as_provider_model_references():
    """Without ``omp_base_url`` the list is what the model field sends back
    to ``set_model``: ``provider/model``, every provider omp knows."""
    client = _listing(("titan", "qwen3.9-70b"), ("anthropic", "claude-opus-4"))
    published = await _models_published(client, model="titan/qwen3.9-70b", base_url=None)
    assert published == [["titan/qwen3.9-70b", "anthropic/claude-opus-4"]]


@pytest.mark.asyncio
async def test_available_models_with_base_url_are_this_runs_provider_only():
    """With ``omp_base_url`` ``set_model`` takes a bare id under the run's
    own provider, so only that provider's models, bare, are offered."""
    client = _listing((_provider_id(), "llama-70b"), ("anthropic", "claude-opus-4"))
    published = await _models_published(client, model="llama-70b")
    assert published == [["llama-70b"]]


@pytest.mark.asyncio
async def test_a_failed_model_listing_still_leaves_the_session_ready():
    """The list only feeds suggestions: ``get_available_models`` failing
    costs those and nothing else."""

    class FailingRpcClient(FakeRpcClient):
        def get_available_models(self):
            raise RuntimeError("get_available_models unavailable")

    session, fake, recorder, broker = await _started_session(client_class=FailingRpcClient)
    try:
        await session._models_task
        assert session.agent_status() == AGENT_READY
        assert not [e for e in recorder.all if isinstance(e, AgentModelsAvailable)]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_model_listing_omp_never_answers_holds_up_no_message_and_no_close():
    """The listing waits beside the session's own calls, never ahead of them:
    with omp not answering it (omp_rpc would wait out its 30 s request
    timeout), a message sent the moment the page sees the agent ready still
    reaches omp at once, and the session still closes at once."""
    answer = threading.Event()

    class SilentListingRpcClient(FakeRpcClient):
        def get_available_models(self):
            answer.wait()
            return ()

    fakes = []

    def _client_factory(**client_kwargs):
        fakes.append(SilentListingRpcClient(**client_kwargs))
        return fakes[-1]

    recorder = EventRecorder()
    session = OmpSession(
        recorder,
        cwd="/proj/root",
        session_id="toy-sess-1",
        tool_table=_tool_table(),
        client_factory=_client_factory,
    )
    start = asyncio.ensure_future(session.start())
    try:
        event = None
        while not (isinstance(event, AgentStatus) and event.status == AGENT_READY):
            event = await recorder.next(include_status=True)
        await asyncio.wait_for(session.submit_turn(_text("hello")), 1.0)
        assert [c.message for c in fakes[0].prompt_calls] == ["hello"]
        await asyncio.wait_for(start, 1.0)
        await asyncio.wait_for(session.close(), 1.0)
        assert fakes[0].stopped
    finally:
        # Only now: the thread the listing holds is released, as omp_rpc's
        # stop or its own request timeout would release it.
        answer.set()


def test_build_custom_provider_writes_the_given_env_var_name_as_apikey():
    provider = _build_custom_provider("http://host/v1", "TOY_OMP_API_KEY_abc123")
    assert provider == {
        "baseUrl": "http://host/v1",
        "api": "openai-completions",
        "discovery": {"type": "proxy"},
        "apiKey": "TOY_OMP_API_KEY_abc123",
    }


def test_build_custom_provider_without_api_key_is_auth_none_not_empty_header():
    provider = _build_custom_provider("http://host/v1", None)
    assert provider == {
        "baseUrl": "http://host/v1",
        "api": "openai-completions",
        "discovery": {"type": "proxy"},
        "auth": "none",
    }
    assert "apiKey" not in provider


def test_api_key_env_name_is_deterministic_and_collision_resistant_across_sessions():
    name_a = _api_key_env_name("session-a")
    name_b = _api_key_env_name("session-b")
    assert name_a == _api_key_env_name("session-a")
    assert name_a != name_b
    assert name_a.isidentifier()


def test_write_agent_dir_never_writes_the_literal_secret_and_scopes_it_to_an_env_var():
    agent_dir, extra_env = _write_agent_dir(
        "http://host/v1", "sk-literal-secret", "model-x", "sess-1"
    )
    try:
        models_doc = json.loads((agent_dir / "models.yml").read_text())
        provider = models_doc["providers"]["toy-local"]
        env_var_name = _api_key_env_name("sess-1")
        assert provider["apiKey"] == env_var_name
        assert "sk-literal-secret" not in json.dumps(models_doc)
        assert extra_env == {env_var_name: "sk-literal-secret"}
    finally:
        shutil.rmtree(agent_dir, ignore_errors=True)


def test_write_agent_dir_without_api_key_returns_no_extra_env():
    agent_dir, extra_env = _write_agent_dir("http://host/v1", None, "model-x", "sess-1")
    try:
        assert extra_env == {}
    finally:
        shutil.rmtree(agent_dir, ignore_errors=True)


def test_write_agent_dir_cleans_up_the_created_directory_when_the_write_fails(monkeypatch):
    """``mkdtemp()`` can succeed and create the directory before a later
    write fails; the directory must not leak just because the caller never
    got a path back to remember it by (session/omp.py Finding 4)."""
    created = {}
    real_mkdtemp = tempfile.mkdtemp

    def _tracking_mkdtemp(*args, **kwargs):
        path = real_mkdtemp(*args, **kwargs)
        created["path"] = Path(path)
        return path

    monkeypatch.setattr(tempfile, "mkdtemp", _tracking_mkdtemp)

    def _boom(self, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", _boom)

    with pytest.raises(OSError, match="disk full"):
        _write_agent_dir("http://host/v1", "secret", "model-x", "sess-1")

    assert "path" in created
    assert not created["path"].exists()


# ---------------------------------------------------------------------------
# set_host_tools -> host_tool_call -> host_tool_result: read-class tool
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_host_tool_call_round_trip_for_a_read_class_tool():
    session, fake, recorder, broker = await _started_session()
    try:
        tool = fake.tool("get_view")
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(None, tool.execute, {"q": "hello"}, None)
        assert result == {"content": [{"type": "text", "text": "read-ok:hello"}], "details": {}}
        # A read-class tool never touches the broker: no PermissionRequest
        # of any kind should appear.
        assert not any(isinstance(e, PermissionRequest) for e in recorder.all)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_host_tool_call_reports_a_handler_failure_as_a_wire_level_error():
    """``is_error`` from the handler must become an ``isError``-shaped
    exception, not a "successful" result that happens to contain the word
    "failed" -- the same invariant ``tools.py``'s ``fail()``
    documents for the Claude backend."""
    session, fake, recorder, broker = await _started_session(
        tool_table=_tool_table(write_handler=_failing_write_handler)
    )
    try:
        tool = fake.tool("add_note")
        loop = asyncio.get_running_loop()
        execute_future = loop.run_in_executor(None, tool.execute, {"path": "a"}, None)
        request = await recorder.next()
        await session.decide_permission(request.request_id, "allow")
        with pytest.raises(RuntimeError, match="could not write"):
            await execute_future
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# extension_ui_request{confirm}: the defensive second gate, keyed off the
# in-flight tool tracked from tool_execution_start/_end.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_confirm_round_trip_allows_a_write_class_tool():
    session, fake, recorder, broker = await _started_session()
    try:
        fake.push_tool_execution_start("call-1", "add_note", {"path": "x"})
        tool_use = await recorder.next()
        assert isinstance(tool_use, ToolUse)
        assert tool_use.name == "add_note"

        loop = asyncio.get_running_loop()
        confirm_future = loop.run_in_executor(
            None, fake.push_ui_request, FakeUiRequest("ui-1", "confirm")
        )

        request = await recorder.next()
        assert isinstance(request, PermissionRequest)
        assert request.tool == "add_note"

        await session.decide_permission(request.request_id, "allow")
        await confirm_future

        resolved = await recorder.next()
        assert isinstance(resolved, PermissionResolved)
        assert resolved.outcome == "allow"
        assert fake.confirmations == [("ui-1", True)]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_confirm_round_trip_denies_a_write_class_tool():
    session, fake, recorder, broker = await _started_session()
    try:
        fake.push_tool_execution_start("call-1", "add_note", {"path": "x"})
        await recorder.next()  # ToolUse

        loop = asyncio.get_running_loop()
        confirm_future = loop.run_in_executor(
            None, fake.push_ui_request, FakeUiRequest("ui-1", "confirm")
        )

        request = await recorder.next()
        assert isinstance(request, PermissionRequest)

        await session.decide_permission(request.request_id, "deny", "not now")
        await confirm_future

        resolved = await recorder.next()
        assert isinstance(resolved, PermissionResolved)
        assert resolved.outcome == "deny"
        assert fake.confirmations == [("ui-1", False)]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_confirm_with_no_tool_in_flight_declines_rather_than_guessing():
    session, fake, recorder, broker = await _started_session()
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, fake.push_ui_request, FakeUiRequest("ui-1", "confirm"))
        assert fake.confirmations == [("ui-1", False)]
        assert not any(isinstance(e, PermissionRequest) for e in recorder.all)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_confirm_with_two_tools_in_flight_declines_rather_than_guessing():
    """A ``confirm`` frame carries no tool-call id on the wire; with two
    concurrent host tool calls pending, this handler must not pick either
    one -- session/omp.py's Finding 2 regression case."""
    session, fake, recorder, broker = await _started_session()
    try:
        fake.push_tool_execution_start("call-1", "add_note", {"path": "x"})
        await recorder.next()  # ToolUse for call-1
        fake.push_tool_execution_start("call-2", "add_note", {"path": "y"})
        await recorder.next()  # ToolUse for call-2

        events_before = len(recorder.all)
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, fake.push_ui_request, FakeUiRequest("ui-1", "confirm"))

        assert fake.confirmations == [("ui-1", False)]
        assert not any(isinstance(e, PermissionRequest) for e in recorder.all[events_before:])
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_non_confirm_ui_requests_are_answered_without_hanging():
    session, fake, recorder, broker = await _started_session()
    try:
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, fake.push_ui_request, FakeUiRequest("ui-2", "select"))
        assert fake.cancellations == ["ui-2"]
        # A passive notification (no response ever required) is left alone.
        await loop.run_in_executor(None, fake.push_ui_request, FakeUiRequest("ui-3", "notify"))
        assert fake.cancellations == ["ui-2"]
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# the ticket's central adversarial case: an already-granted write-class tool
# needs no extension_ui_request at all -- the broker's own granted-tools
# check runs, and stops there, before anything human-facing exists.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_already_granted_write_class_tool_needs_no_extension_ui_request_at_all():
    session, fake, recorder, broker = await _started_session()
    try:
        tool = fake.tool("add_note")
        loop = asyncio.get_running_loop()

        # First call: an ordinary ask, answered allow_always.
        execute_future = loop.run_in_executor(None, tool.execute, {"path": "a"}, None)
        request = await recorder.next()
        assert isinstance(request, PermissionRequest)
        await session.decide_permission(request.request_id, "allow_always")
        result = await execute_future
        assert result["content"][0]["text"] == "wrote:a"

        events_before = len(recorder.all)

        # Second call: same tool, now broker-granted. No new
        # PermissionRequest may appear, and in particular no
        # extension_ui_request{confirm} round trip happens either -- the
        # gate lives entirely inside broker.ask(), which this second call
        # never even lets create a request in the first place.
        result2 = await loop.run_in_executor(None, tool.execute, {"path": "b"}, None)
        assert result2["content"][0]["text"] == "wrote:b"
        assert not any(isinstance(e, PermissionRequest) for e in recorder.all[events_before:])
        assert fake.confirmations == []
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# resolving one of the human's review comments: asked once per call through
# the omp host-tool path, whatever the product graded it, and never
# remembered (review/tools.py).
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("grade", ["read", "view", "write"])
async def test_resolving_a_human_comment_asks_once_per_call_and_is_never_remembered(
    tmp_path, grade
):
    from toy_product import TOY_PAUSED_MESSAGE, toy_review_store

    from annealage_ember.review.tools import review_tools
    from annealage_ember.tools import Grading, ToolServer

    store = toy_review_store(tmp_path)
    for text in ("one", "two"):
        store.add_comment(anchor={"card": "back", "x": 1, "y": 1}, text=text, author="human")
    store.add_comment(anchor={"card": "back", "x": 2, "y": 2}, text="mine", author="model")

    names = {"read": ["list_comments"], "view": ["add_callout"], "write": ["delete_callout"]}
    names[grade].append("resolve_comment")
    bus = SimpleNamespace(paused=False, review_store=store, broker=None)
    server = ToolServer(
        review_tools(store, bus=bus),
        grading=Grading(*(tuple(names[g]) for g in ("read", "view", "write"))),
        bus=bus,
        paused_message=TOY_PAUSED_MESSAGE,
    )
    # The broker's own recorder: its events are the cards.
    recorder = EventRecorder()
    broker = PermissionBroker(
        recorder, timeout=2.0, no_viewer_grace=0.05, never_remembered=server.never_remembered
    )
    bus.broker = broker
    session, fake, _session_events, _broker = await _started_session(
        tool_table=server.tool_table(), broker=broker
    )
    try:
        execute = fake.tool("resolve_comment").execute
        loop = asyncio.get_running_loop()

        first = loop.run_in_executor(None, execute, {"id": 1}, None)
        request = await recorder.next()
        assert isinstance(request, PermissionRequest)
        assert (request.tool, request.rememberable) == ("mcp__toy__resolve_comment", False)
        await session.decide_permission(request.request_id, "allow_always")
        await first
        assert isinstance(await recorder.next(), PermissionResolved)

        # The next human comment is asked about again, exactly once.
        second = loop.run_in_executor(None, execute, {"id": 2}, None)
        again = await recorder.next()
        assert isinstance(again, PermissionRequest)
        await session.decide_permission(again.request_id, "allow")
        await second
        assert isinstance(await recorder.next(), PermissionResolved)

        # The model's own callout resolves with no card.
        before = len(recorder.all)
        await loop.run_in_executor(None, execute, {"id": 3}, None)
        assert not any(isinstance(e, PermissionRequest) for e in recorder.all[before:])
        assert store.list_comments(status="open").comments == ()
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# no-viewer grace path: nobody is left to answer, so a write-class call must
# deny immediately, without ever creating a card.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_viewer_denies_a_write_class_tool_call_without_a_card():
    session, fake, recorder, broker = await _started_session(viewer_count=0)
    try:
        tool = fake.tool("add_note")
        loop = asyncio.get_running_loop()
        with pytest.raises(RuntimeError):
            await loop.run_in_executor(None, tool.execute, {"path": "a"}, None)
        assert not any(isinstance(e, PermissionRequest) for e in recorder.all)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_viewer_that_connects_and_then_disconnects_still_denies_confirm():
    session, fake, recorder, broker = await _started_session(viewer_count=1)
    try:
        session.on_viewer_presence(0)
        fake.push_tool_execution_start("call-1", "add_note", {"path": "x"})
        await recorder.next()  # ToolUse

        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, fake.push_ui_request, FakeUiRequest("ui-1", "confirm"))
        assert fake.confirmations == [("ui-1", False)]
        assert not any(isinstance(e, PermissionRequest) for e in recorder.all)
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# event mapping: message_update/tool_execution_* -> the agent layer's own AgentEvents
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_text_delta_becomes_one_text_delta_event():
    session, fake, recorder, broker = await _started_session()
    try:
        fake.push_message_update({"type": "text_delta", "delta": "hello"})
        event = await recorder.next()
        assert isinstance(event, TextDelta)
        assert event.text == "hello"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_tool_execution_events_become_tool_use_and_tool_result():
    session, fake, recorder, broker = await _started_session()
    try:
        fake.push_tool_execution_start("call-1", "get_view", {"q": "x"})
        tool_use = await recorder.next()
        assert isinstance(tool_use, ToolUse)
        assert tool_use.name == "get_view"
        assert tool_use.input == {"q": "x"}

        fake.push_tool_execution_end(
            "call-1", "get_view", {"content": [{"type": "text", "text": "ok"}]}, is_error=False
        )
        tool_result = await recorder.next()
        assert isinstance(tool_result, ToolResult)
        assert tool_result.text == "ok"
        assert tool_result.is_error is False
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# lifecycle
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_close_stops_the_client_and_removes_the_agent_dir():
    session, fake, recorder, broker = await _started_session()
    agent_dir = Path(fake.kwargs["env"]["PI_CODING_AGENT_DIR"])
    assert agent_dir.is_dir()
    await session.close()
    assert fake.stopped is True
    assert session.agent_status() == AGENT_UNAVAILABLE
    assert not agent_dir.exists()


@pytest.mark.asyncio
async def test_submit_turn_sends_the_prompt_and_returns_without_waiting_for_agent_end():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn([{"type": "text", "text": "hi there"}])
        assert len(fake.prompt_calls) == 1
        assert fake.prompt_calls[0].message == "hi there"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_interrupt_denies_every_pending_request_before_aborting():
    session, fake, recorder, broker = await _started_session()
    try:
        fake.push_tool_execution_start("call-1", "add_note", {"path": "x"})
        await recorder.next()  # ToolUse

        loop = asyncio.get_running_loop()
        confirm_future = loop.run_in_executor(
            None, fake.push_ui_request, FakeUiRequest("ui-1", "confirm")
        )
        await recorder.next()  # PermissionRequest

        await session.interrupt()
        assert fake.abort_calls == 1
        await confirm_future
        assert fake.confirmations == [("ui-1", False)]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_interrupt_leaves_a_card_the_human_raised_from_the_page_open():
    """An upload action's card is the human's, not the agent's turn's, so
    stopping the agent must not decline the human's own submission."""
    session, fake, recorder, broker = await _started_session()
    try:
        human = asyncio.ensure_future(
            broker.ask("mcp__datum__submit", {}, None, action="Submit to Datum", by="andrew")
        )
        request = await _next_of(recorder, PermissionRequest)
        await session.interrupt()
        assert [r.request_id for r in broker.pending_requests()] == [request.request_id]
        await broker.decide(request.request_id, "allow")
        assert (await human).allow
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_set_model_calls_the_rpc_set_model_with_the_provider_and_model():
    """``RpcClient.set_model(provider, model_id)`` (``omp://rpc.md``'s
    ``{type: "set_model", provider, modelId}`` wire shape), run through the
    same ``_run_blocking`` executor bridge every other one-shot
    ``RpcClient`` call in this file uses."""
    session, fake, recorder, broker = await _started_session()
    try:
        await session.set_model("llama-70b")
        assert fake.set_model_calls == [(_provider_id(), "llama-70b")]
        event = await recorder.next()
        assert isinstance(event, AgentModelChanged)
        assert event.model == "llama-70b"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_set_model_reapplies_the_startup_request_instead_of_trusting_a_cache():
    class DifferentLiveModel(FakeRpcClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.model = SimpleNamespace(provider="anthropic", id="claude-opus-4-6")

    session, fake, recorder, broker = await _started_session(
        model="llama-70b", client_class=DifferentLiveModel
    )
    try:
        await session.set_model("llama-70b")
        await session.set_model("llama-70b")
        assert fake.set_model_calls == [(_provider_id(), "llama-70b")] * 2
        assert (fake.model.provider, fake.model.id) == (_provider_id(), "llama-70b")
        assert len([e for e in recorder.all if isinstance(e, AgentModelChanged)]) == 2
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# steering, refused messages, and what a turn end reports
# ---------------------------------------------------------------------------


class RpcCommandError(Exception):
    """Named like ``omp_rpc``'s: a command omp answered with an error."""


class RpcProcessExitError(Exception):
    """Named like ``omp_rpc``'s: the omp process is gone."""


async def _next_of(recorder, kind):
    while True:
        event = await recorder.next()
        if isinstance(event, kind):
            return event


async def _next_input_state(recorder, turn, state):
    while True:
        event = await recorder.next()
        if isinstance(event, InputState) and event.turn == turn and event.state == state:
            return event


def _text(text):
    return [{"type": "text", "text": text}]


@pytest.mark.asyncio
async def test_live_profile_waits_for_terminal_and_supersedes_before_queued_turn():
    session, fake, recorder, _ = await _started_session(base_url=None)
    try:
        await session.submit_turn(_text("first"))
        assert session.queue_model_profile("old/model", "low") == {"status": "pending"}
        assert session.queue_model_profile("new/model/variant", "high") == {"status": "pending"}
        await session.submit_turn(_text("second"))
        with pytest.raises(RuntimeError, match="not idle"):
            await session.submit_automated_turn(
                _text("auto"), attempt_id="a", on_admitted=lambda: None
            )
        assert fake.set_model_calls == []
        assert [call.message for call in fake.prompt_calls] == ["first"]
        fake.push_agent_end(is_terminal=False)
        await asyncio.sleep(0)
        assert fake.set_model_calls == []
        fake.push_agent_end()
        await _next_input_state(recorder, 2, "provider_ack")
        assert fake.set_model_calls == [("new", "model/variant")]
        assert fake.set_thinking_level_calls == ["high"]
        assert session.model_profile_status == {"status": "applied"}
        assert session.resolved_runtime["provider"] == "new"
        assert session.resolved_runtime["model"] == "model/variant"
        assert session.resolved_runtime["effort"] == "high"
        assert any(isinstance(e, AgentRuntimeResolved) and e.effort == "high" for e in recorder.all)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_live_profile_partial_failure_fences_queued_and_future_turns():
    class BadEffort(FakeRpcClient):
        def set_thinking_level(self, level):
            raise RuntimeError("effort refused")

    session, fake, recorder, _ = await _started_session(base_url=None, client_class=BadEffort)
    try:
        await session.submit_turn(_text("first"))
        assert (await session.apply_model_profile("provider/new", "high"))["status"] == "pending"
        await session.submit_turn(_text("second"))
        fake.push_agent_end()
        await _next_input_state(recorder, 2, "rejected")
        assert fake.set_model_calls == [("provider", "new")]
        assert session.model_profile_status == {"status": "error", "error": "effort refused"}
        assert session.agent_status() == AGENT_UNAVAILABLE
        await session.submit_turn(_text("third"))
        assert [call.message for call in fake.prompt_calls] == ["first"]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_live_profile_requires_backend_confirmation_and_fences_invalid_profile():
    class WrongState(FakeRpcClient):
        def set_thinking_level(self, level):
            self.set_thinking_level_calls.append(level)

    session, _, _, _ = await _started_session(base_url=None, client_class=WrongState)
    try:
        result = await session.apply_model_profile("provider/model", "high")
        assert result["status"] == "error"
        assert "confirm" in result["error"]
        assert session.agent_status() == AGENT_UNAVAILABLE
    finally:
        await session.close()

    session, fake, _, _ = await _started_session(base_url=None)
    try:
        await session.submit_turn(_text("first"))
        assert session.queue_model_profile(None, None)["status"] == "pending"
        assert session.agent_status() == AGENT_READY
        await session.submit_turn(_text("second"))
        fake.push_agent_end()
        for _ in range(100):
            if session.agent_status() == AGENT_UNAVAILABLE:
                break
            await asyncio.sleep(0.01)
        assert session.agent_status() == AGENT_UNAVAILABLE
        assert fake.set_model_calls == []
        assert [call.message for call in fake.prompt_calls] == ["first"]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_inflight_messages_queue_until_terminal_and_keep_their_turn_identity():
    session, fake, recorder, broker = await _started_session()
    try:
        assert session.steers is False
        await session.submit_turn(_text("draw the regulator"))
        fake.push_message_update({"type": "text_delta", "delta": "Working"})
        assert (await _next_of(recorder, TextDelta)).turn == 1

        await session.submit_turn(_text("use the LDO instead"))
        assert [c.message for c in fake.prompt_calls] == ["draw the regulator"]
        assert [
            (event.turn, event.state) for event in recorder.all if isinstance(event, InputState)
        ] == [(1, "received"), (1, "provider_ack"), (2, "received"), (2, "queued")]
        fake.push_agent_end()
        ended = await _next_of(recorder, TurnEnd)
        assert (ended.turn, ended.stop_reason) == (1, "unknown")
        await _next_input_state(recorder, 2, "provider_ack")
        assert [c.message for c in fake.prompt_calls] == [
            "draw the regulator",
            "use the LDO instead",
        ]
        assert fake.prompt_calls[1].streaming_behavior is None

        fake.push_message_update({"type": "text_delta", "delta": "Switching"})
        assert (await _next_of(recorder, TextDelta)).turn == 2
        fake.push_agent_end()
        ended = await _next_of(recorder, TurnEnd)
        assert (ended.turn, ended.stop_reason) == (2, "unknown")
        assert any(
            isinstance(event, InputState) and event.turn == 2 and event.state == "provider_ack"
            for event in recorder.all
        )
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_terminal_ownership_survives_a_new_input_and_a_delayed_usage_read(monkeypatch):
    session, fake, recorder, broker = await _started_session()
    reading, release = asyncio.Event(), asyncio.Event()
    read_usage = session._read_usage

    async def delayed_usage():
        reading.set()
        await release.wait()
        return await read_usage()

    monkeypatch.setattr(session, "_read_usage", delayed_usage)
    try:
        await session.submit_turn(_text("one"))
        fake.cost = 0.25
        fake.tokens = {"input": 10, "output": 2, "cache_read": 0, "cache_write": 0}
        # The reader captured turn 1, but its loop callback has not run yet.
        fake.push_agent_end()
        await session.submit_turn(_text("two"))
        await asyncio.wait_for(reading.wait(), 2)
        await session.submit_turn(_text("three"))
        fake.push_agent_end()  # duplicate terminal boundary must not settle twice
        assert [call.message for call in fake.prompt_calls] == ["one"]

        release.set()
        first = await _next_of(recorder, TurnEnd)
        assert (first.turn, first.stop_reason) == (1, "unknown")
        assert first.cost_usd == pytest.approx(0.25)
        assert first.tokens["input"] == 10
        await _next_input_state(recorder, 2, "provider_ack")
        assert [call.message for call in fake.prompt_calls] == ["one", "two"]

        fake.cost = 0.40
        fake.tokens["input"] = 16
        fake.push_agent_end()
        second = await _next_of(recorder, TurnEnd)
        assert second.turn == 2 and second.cost_usd == pytest.approx(0.15)
        assert second.tokens["input"] == 6
        await _next_input_state(recorder, 3, "provider_ack")
        assert [event.turn for event in recorder.all if isinstance(event, TurnEnd)] == [1, 2]
    finally:
        release.set()
        await session.close()


@pytest.mark.asyncio
async def test_queue_admission_refuses_only_when_all_local_slots_are_occupied():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("active"))
        for index in range(8):
            assert session.turn_refusal() is None
            await session.submit_turn(_text("queued %d" % index))
        assert session.turn_refusal() is not None
        assert [call.message for call in fake.prompt_calls] == ["active"]
        assert [
            event.turn
            for event in recorder.all
            if isinstance(event, InputState) and event.state == "queued"
        ] == list(range(2, 10))

        fake.push_agent_end()
        await _next_input_state(recorder, 2, "provider_ack")
        assert session.turn_refusal() is None
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_refused_message_is_reported_and_leaves_the_session_ready():
    session, fake, recorder, broker = await _started_session()
    try:
        fake.prompt_error = RpcCommandError("No model selected")
        await session.submit_turn(_text("hello"))
        error = await _next_of(recorder, AgentError)
        assert error.stderr == "No model selected"
        # The turn the message would have started is closed, so the pane is
        # not left waiting on it.
        ended = await _next_of(recorder, TurnEnd)
        assert (ended.turn, ended.stop_reason) == (1, "rejected")
        assert session.agent_status() == AGENT_READY

        fake.prompt_error = None
        await session.submit_turn(_text("hello again"))
        await _next_input_state(recorder, 2, "provider_ack")
        assert [c.message for c in fake.prompt_calls] == ["hello again"]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_turn_sent_while_omp_is_still_connecting_is_neither_prompted_nor_counted():
    """``-c`` resumes with the client already live and the status still
    connecting (switch_session, get_state). A turn sent then is refused
    before omp or either counter sees it, so the next accepted turn's
    ``user_turn`` and its reply carry the same number."""
    from annealage_ember.http import ws as ws_module
    from annealage_ember.session.events import EventLog

    session, fake, recorder, broker = await _started_session()
    log = EventLog()
    bus = ViewerBus(None, url="http://127.0.0.1:8765/")

    class _Sock:
        def __init__(self):
            self.sent = []

        async def send(self, payload):
            self.sent.append(json.loads(payload))

    class _Registry:
        async def touch(self, conn):
            pass

        async def broadcast(self, frame):
            pass

    async def send_turn(text, client_id):
        sock = _Sock()
        frame = {"v": 1, "type": "turn", "blocks": _text(text), "client_id": client_id}
        await ws_module._dispatch(
            sock,
            SimpleNamespace(tab_id="t", human=None),
            _Registry(),
            log,
            "tok",
            frame,
            session,
            bus,
        )
        return sock.sent

    try:
        session._status = AGENT_CONNECTING
        refused = await send_turn("too early", "c-1")
        assert [(f["type"], f.get("client_id")) for f in refused] == [("refused", "c-1")]
        # The backend's own guard, for a caller that goes around http/ws.py.
        await session.submit_turn(_text("too early"))
        assert fake.prompt_calls == []
        assert (bus.turn, session._turn) == (0, 0)

        session._status = AGENT_READY
        assert await send_turn("now", "c-2") == []
        fake.push_message_update({"type": "text_delta", "delta": "Hi"})
        reply = await _next_of(recorder, TextDelta)
        logged = [w for _s, w in log.replay(0).events if w["kind"] == "user_turn"]
        assert [c.message for c in fake.prompt_calls] == ["now"]
        assert [w["turn"] for w in logged] == [reply.turn] == [1]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_message_refused_after_omp_acknowledged_it_is_reported_the_same_way():
    """``omp://rpc.md``: a prompt's scheduling can fail after its immediate
    success response, as an error response nothing is waiting on."""
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("hello"))
        await session.submit_turn(_text("queued"))
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, fake.push_protocol_error, "set_model", "unrelated")
        await loop.run_in_executor(None, fake.push_protocol_error, "prompt", "quota exhausted")
        error = await _next_of(recorder, AgentError)
        assert error.stderr == "quota exhausted"
        ended = await _next_of(recorder, TurnEnd)
        assert (ended.turn, ended.stop_reason) == (1, "rejected")
        assert session.agent_status() == AGENT_READY
        await _next_input_state(recorder, 2, "provider_ack")
        assert [call.message for call in fake.prompt_calls] == ["hello", "queued"]
    finally:
        await session.close()


NO_KEY = (
    "No API key found for anthropic. Use /login, set an API key environment variable, "
    "or create /home/corona/.local/share/annealage-loom/omp/agent.db"
)


def _login_missing_is_owner_facing(recorder, error):
    assert error.fault_code == "agent_login_missing"
    assert error.stderr == "The agent's anthropic login has expired or is missing."
    assert error.remediation == ("Ask the operator to sign in again, then send your message again.")
    # Nothing the page can receive carries omp's text: no server path, no env-var advice.
    for event in recorder.all:
        wire = repr(dataclasses.asdict(event)) if dataclasses.is_dataclass(event) else repr(event)
        assert "agent.db" not in wire and "/home/corona" not in wire
        assert "environment variable" not in wire


@pytest.mark.asyncio
async def test_a_missing_model_login_is_reported_without_omps_path_when_omp_refuses_at_once(capsys):
    session, fake, recorder, broker = await _started_session()
    try:
        fake.prompt_error = RpcCommandError(NO_KEY)
        await session.submit_turn(_text("hello"))
        error = await _next_of(recorder, AgentError)
        await _next_of(recorder, TurnEnd)
        _login_missing_is_owner_facing(recorder, error)
        # The operator keeps the raw text.
        assert "agent.db" in capsys.readouterr().err
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_missing_model_login_is_reported_without_omps_path_when_omp_refuses_later():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("hello"))
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, fake.push_protocol_error, "prompt", NO_KEY)
        error = await _next_of(recorder, AgentError)
        await _next_of(recorder, TurnEnd)
        _login_missing_is_owner_facing(recorder, error)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_only_a_dead_omp_process_makes_a_sent_message_mark_the_session_unavailable():
    session, fake, recorder, broker = await _started_session()
    try:
        fake.prompt_error = RpcProcessExitError("RPC process stopped")
        await session.submit_turn(_text("hello"))
        assert session.agent_status() == AGENT_UNAVAILABLE
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_turn_end_reports_that_turn_s_cost_and_tokens_from_the_session_stats():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        fake.cost = 0.25
        fake.tokens = {"input": 1000, "output": 200, "cache_read": 50, "cache_write": 10}
        fake.push_agent_end()
        first = await _next_of(recorder, TurnEnd)
        assert first.cost_usd == pytest.approx(0.25)
        assert first.tokens == {"input": 1000, "output": 200, "cache_read": 50, "cache_write": 10}

        await session.submit_turn(_text("two"))
        fake.cost = 0.40
        fake.tokens = {"input": 1600, "output": 260, "cache_read": 950, "cache_write": 10}
        fake.push_agent_end()
        second = await _next_of(recorder, TurnEnd)
        # This turn's share, not the session's running total.
        assert second.cost_usd == pytest.approx(0.15)
        assert second.tokens == {"input": 600, "output": 60, "cache_read": 900, "cache_write": 0}
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_cumulative_regression_starts_an_epoch_without_negative_attribution():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        fake.cost = 1.5
        fake.tokens = {"input": 100, "output": 20, "cache_read": 30, "cache_write": 2}
        fake.push_agent_end()
        first = await _next_of(recorder, TurnEnd)
        assert first.cost_usd == pytest.approx(1.5)
        assert first.tokens == {"input": 100, "output": 20, "cache_read": 30, "cache_write": 2}

        await session.submit_turn(_text("two"))
        fake.cost = 0.5
        fake.tokens = {"input": 60, "output": 25, "cache_read": 12, "cache_write": 1}
        fake.push_agent_end()
        reset = await _next_of(recorder, TurnEnd)
        assert reset.cost_usd is None
        assert reset.tokens is None
        assert reset.usage_epoch == 1
        assert reset.usage_source == "counter_regression"

        fake.push_message_end(_assistant({"input": 7}))
        request = await _next_of(recorder, RequestUsage)
        assert request.tokens_input == 7
        assert request.usage_epoch == 1
        assert request.conversation_id != "omp-sess-1"

        await session.submit_turn(_text("three"))
        fake.cost = 0.75
        fake.tokens = {"input": 75, "output": 30, "cache_read": 20, "cache_write": 1}
        fake.push_agent_end()
        after_reset = await _next_of(recorder, TurnEnd)
        assert after_reset.cost_usd == pytest.approx(0.25)
        assert after_reset.tokens == {"input": 15, "output": 5, "cache_read": 8, "cache_write": 0}
        assert after_reset.usage_epoch == 1
        assert after_reset.usage_source == "cumulative_turn_delta"
    finally:
        await session.close()


def _assistant(usage=None, response_id=None, **extra):
    message = {"role": "assistant", "provider": "titan", "model": "qwen3-27b", **extra}
    if usage is not None:
        message["usage"] = usage
    if response_id is not None:
        message["responseId"] = response_id
    return message


@pytest.mark.asyncio
async def test_assistant_stop_and_missing_usage_are_not_fabricated():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        fake.push_message_end(
            _assistant(
                {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0, "cost": {"total": 0}},
                stopReason="length",
            )
        )
        fake.push_agent_end()
        request = await _next_of(recorder, RequestUsage)
        ended = await _next_of(recorder, TurnEnd)
        assert request.tokens_input is None and request.tokens_output is None
        assert request.cost_usd is None
        assert ended.stop_reason == "length"
        assert ended.tokens is None and ended.cost_usd is None
        assert ended.usage_source == "request_usage_unknown"
        usage = await _next_of(recorder, Usage)
        assert usage.tokens is None and usage.cost_usd is None
        assert usage.usage_source == "cumulative_incomplete"
        # Compaction republishes the totals; they stay incomplete.
        session._invalidate_context()
        usage = await _next_of(recorder, Usage)
        assert usage.tokens is None and usage.usage_source == "cumulative_incomplete"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_last_assistant_stop_wins_over_intermediate_tool_use():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        fake.push_message_end(_assistant({"input": 9, "output": 2}, stopReason="toolUse"))
        fake.push_message_end(_assistant({"input": 10, "output": 3}, stopReason="length"))
        fake.push_agent_end()
        ended = await _next_of(recorder, TurnEnd)
        assert ended.stop_reason == "length"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_each_provider_request_reports_its_own_tokens_with_a_deterministic_id():
    """An assistant message ends once per provider request, so a turn that calls a
    tool is two requests, each reported with the figures of that request alone;
    messages that are not the model's own are not requests."""
    reported = []
    session, fake, recorder, broker = await _started_session(on_request_usage=reported.append)
    try:
        await session.submit_turn(_text("one"))
        fake.push_message_end({"role": "user", "content": "one"})
        fake.push_message_end(
            _assistant(
                {
                    "input": 900,
                    "output": 40,
                    "cacheRead": 0,
                    "cacheWrite": 120,
                    "cost": {"total": 0.0042},
                },
                response_id="resp-a",
            )
        )
        fake.push_message_end({"role": "toolResult", "toolCallId": "t1"})
        fake.push_message_end(
            _assistant({"input": 30, "output": 75, "cacheRead": 1020, "cacheWrite": 0})
        )
        await session.submit_turn(_text("two"))
        fake.push_agent_end()
        await _next_of(recorder, TurnEnd)
        await _next_input_state(recorder, 2, "provider_ack")
        fake.push_message_end(
            _assistant({"input": 5, "output": 6, "cacheRead": 7, "cacheWrite": 8})
        )
        await _next_of(recorder, RequestUsage)

        assert [e["event_id"] for e in reported] == [
            "toy-sess-1:omp-sess-1:0:1:1",
            "toy-sess-1:omp-sess-1:0:1:2",
            "toy-sess-1:omp-sess-1:0:2:1",
        ]
        assert (reported[1]["tokens_input"], reported[1]["tokens_cache_read"]) == (30, 1020)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_resolved_runtime_uses_the_omp_get_state_model_and_thinking_level():
    class StateReported(FakeRpcClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.model = SimpleNamespace(id="actual-model", provider="actual-provider")
            self.thinking_level = "high"

    session, _fake, recorder, _broker = await _started_session(client_class=StateReported)
    try:
        runtime = [event for event in recorder.all if isinstance(event, AgentRuntimeResolved)]
        assert runtime[-1].to_wire() == {
            "kind": "agent_runtime_resolved",
            "backend": "omp",
            "provider": "actual-provider",
            "model": "actual-model",
            "effort": "high",
            "provenance": "get_state",
        }
        assert session.resolved_runtime["effort"] == "high"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_request_whose_usage_omp_did_not_report_is_null_not_zero():
    reported = []
    session, fake, recorder, broker = await _started_session(on_request_usage=reported.append)
    try:
        await session.submit_turn(_text("one"))
        fake.push_message_end(_assistant({"input": 12, "output": True, "cacheRead": -1}))
        fake.push_message_end(_assistant())
        await asyncio.sleep(0.01)
        (partial, missing) = reported
        assert (partial["tokens_input"], partial["tokens_output"]) == (12, None)
        assert (partial["tokens_cache_read"], partial["tokens_cache_write"]) == (None, None)
        assert {(k, v) for k, v in missing.items() if k.startswith("tokens_")} >= {
            ("tokens_input", None),
            ("tokens_output", None),
            ("tokens_cache_read", None),
            ("tokens_cache_write", None),
        }
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_request_usage_is_published_without_an_optional_sink():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        fake.push_message_end(_assistant({"input": 5}))
        event = await _next_of(recorder, RequestUsage)
        assert event.tokens_input == 5
        assert event.tokens_output is None
        assert event.conversation_id == "omp-sess-1"
        assert "message_end" in fake._listeners
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_terminal_assistant_error_message_emits_agent_error_and_keeps_usage():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        fake.push_message_end(
            _assistant(
                {"input": 5, "output": 0, "cost": {"total": 0.001}},
                errorMessage="Codex error event: Invalid schema for function create_footprint",
            )
        )

        usage = await _next_of(recorder, RequestUsage)
        # Held until omp has said it is not retrying: the turn's end.
        fake.push_agent_end()
        error = await _next_of(recorder, AgentError)
        assert error.turn == 1
        assert error.stderr == ("Codex error event: Invalid schema for function create_footprint")
        assert usage.tokens_input == 5
        assert usage.cost_usd == pytest.approx(0.001)
        assert session.agent_status() == AGENT_READY
        assert fake.prompt_calls and len(fake.prompt_calls) == 1
    finally:
        await session.close()


STALL = "OpenAI completions stream timed out while waiting for the first event"


def _errors(recorder):
    return [e.stderr for e in recorder.all if isinstance(e, AgentError)]


@pytest.mark.asyncio
async def test_an_error_omp_retried_and_recovered_from_is_never_published():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        fake.push_message_end(_assistant({"input": 5, "output": 0}, errorMessage=STALL))
        fake.push_agent_end(is_terminal=False)
        fake.push_auto_retry_start(STALL)
        fake.push_message_end(_assistant({"input": 9, "output": 3}, stopReason="stop"))
        fake.push_auto_retry_end(True)
        fake.push_agent_end()
        await _next_of(recorder, TurnEnd)
        assert _errors(recorder) == []
        assert [
            (e.state, e.attempt, e.max_attempts, e.delay_ms)
            for e in recorder.all
            if isinstance(e, AgentRetrying)
        ] == [("waiting", 1, 10, 2000), ("recovered", None, None, None)]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_retry_announced_with_a_fractional_delay_still_drops_the_held_error():
    # omp 18.20.2 sends delayMs as a fraction, which omp-rpc hands over as an unknown frame.
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        fake.push_message_end(_assistant({"input": 5, "output": 0}, errorMessage=STALL))
        fake.push_agent_end(is_terminal=False)
        fake.push_unknown({"type": "other_frame", "delayMs": 1.5})
        fake.push_unknown(
            {
                "type": "auto_retry_start",
                "attempt": 2,
                "maxAttempts": 10,
                "delayMs": 1234.5,
                "errorMessage": STALL,
            }
        )
        fake.push_message_end(_assistant({"input": 9, "output": 3}, stopReason="stop"))
        fake.push_auto_retry_end(True)
        fake.push_agent_end()
        await _next_of(recorder, TurnEnd)
        assert _errors(recorder) == []
        assert [
            (e.state, e.attempt, e.max_attempts, e.delay_ms)
            for e in recorder.all
            if isinstance(e, AgentRetrying)
        ] == [("waiting", 2, 10, 1235), ("recovered", None, None, None)]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_retry_that_does_not_recover_publishes_the_error_before_the_turn_ends():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        fake.push_message_end(_assistant({"input": 5, "output": 0}, errorMessage=STALL))
        fake.push_agent_end(is_terminal=False)
        fake.push_auto_retry_start(STALL)
        fake.push_message_end(_assistant({"input": 5, "output": 0}, errorMessage="502 bad gateway"))
        fake.push_auto_retry_end(False, final_error="502 bad gateway")
        fake.push_agent_end()
        events = []
        while not events or not isinstance(events[-1], TurnEnd):
            events.append(await recorder.next())
        assert [e.stderr for e in events if isinstance(e, AgentError)] == ["502 bad gateway"]
        assert [type(e) for e in events if isinstance(e, (AgentError, TurnEnd))] == [
            AgentError,
            TurnEnd,
        ]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_retries_exhausted_with_nothing_held_publishes_omps_final_error():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        fake.push_message_end(_assistant({"input": 5, "output": 0}, errorMessage=STALL))
        fake.push_auto_retry_start(STALL)
        fake.push_auto_retry_end(False, attempt=10, final_error="Retry cancelled")
        error = await _next_of(recorder, AgentError)
        assert (error.turn, error.stderr) == (1, "Retry cancelled")
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_failure_nobody_retries_is_published_when_the_turn_ends_and_aborts_at_once():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        fake.push_message_end(_assistant({"input": 5, "output": 0}, errorMessage="400 bad request"))
        assert _errors(recorder) == []
        fake.push_agent_end()
        events = []
        while not events or not isinstance(events[-1], TurnEnd):
            events.append(await recorder.next())
        assert [type(e) for e in events if isinstance(e, (AgentError, TurnEnd))] == [
            AgentError,
            TurnEnd,
        ]
        await session.submit_turn(_text("two"))
        fake.push_message_end(
            _assistant({"input": 1, "output": 0}, errorMessage="aborted", stopReason="aborted")
        )
        error = await _next_of(recorder, AgentError)
        assert (error.turn, error.stop_cause, error.stderr) == (2, "interrupted", "aborted")
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_native_abort_update_preserves_host_timeout_evidence():
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        await session.interrupt_for_timeout()
        fake.push_message_update(
            {"type": "error", "reason": "aborted", "error": {"stopReason": "aborted"}}
        )
        error = await _next_of(recorder, AgentError)
        assert (error.turn, error.stop_cause) == (1, "interrupted")
        assert error.interruption_reason == "host_timeout_abort"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_startup_usage_is_silent_for_fresh_sessions_but_invalidates_unknown_resume(tmp_path):
    fresh, _, fresh_events, _ = await _started_session()
    try:
        assert not any(isinstance(event, Usage) for event in fresh_events.all)
    finally:
        await fresh.close()

    class UnavailableUsageClient(FakeRpcClient):
        def get_state(self):
            raise RuntimeError("state unavailable")

        def get_session_stats(self):
            raise RuntimeError("usage unavailable")

    conversation = write_conversation(tmp_path / "conversation.jsonl")
    resumed, _, events, _ = await _started_session(
        session_dir=tmp_path / "omp", resume=str(conversation), client_class=UnavailableUsageClient
    )
    try:
        (usage,) = [event for event in events.all if isinstance(event, Usage)]
        assert usage.context is None
        assert usage.cost_usd is None
        assert all(value is None for value in usage.to_wire()["tokens"].values())
    finally:
        await resumed.close()


@pytest.mark.asyncio
async def test_usage_is_the_whole_conversation_s_from_the_start_of_a_resume_through_each_turn(
    tmp_path, monkeypatch
):
    """omp's stats cover the conversation file, so a resumed conversation's
    figures are reported as the session starts, before any turn, and after
    each turn they are the running totals (the turn's own share is the
    turn_end's), beside the context window's fill."""
    conversation = write_conversation(tmp_path / "conversation.jsonl")
    switch = FakeRpcClient.switch_session

    def resume_with_history(self, *, session_path):
        self.cost = 1.5
        self.tokens = {"input": 9000, "output": 1200, "cache_read": 30000, "cache_write": 800}
        self.context_usage = SimpleNamespace(tokens=41000, context_window=200000, percent=20.5)
        return switch(self, session_path=session_path)

    monkeypatch.setattr(FakeRpcClient, "switch_session", resume_with_history)
    session, fake, recorder, broker = await _started_session(
        session_dir=tmp_path / "omp", resume=str(conversation)
    )
    try:
        (at_start,) = [e for e in recorder.all if isinstance(e, Usage)]
        assert at_start.to_wire() == {
            "kind": "usage",
            "cost_usd": 1.5,
            "tokens": {"input": 9000, "output": 1200, "cache_read": 30000, "cache_write": 800},
            "context": {"used_tokens": 41000, "window_tokens": 200000},
            "usage_epoch": 0,
            "usage_source": "cumulative_snapshot",
        }

        await session.submit_turn(_text("one"))
        fake.cost = 1.75
        fake.tokens = {"input": 9600, "output": 1300, "cache_read": 71000, "cache_write": 900}
        fake.context_usage = SimpleNamespace(tokens=42500, context_window=200000, percent=21.3)
        fake.push_agent_end()
        end = await _next_of(recorder, TurnEnd)
        assert end.cost_usd == pytest.approx(0.25)
        after = await recorder.next()
        assert isinstance(after, Usage)
        assert after.cost_usd == pytest.approx(1.75)
        assert after.tokens == {
            "input": 9600,
            "output": 1300,
            "cache_read": 71000,
            "cache_write": 900,
        }
        assert after.context == {"used_tokens": 42500, "window_tokens": 200000}

        # No context figure from omp: the fill is unknown, not empty.
        await session.submit_turn(_text("two"))
        fake.context_usage = None
        fake.push_agent_end()
        await _next_of(recorder, TurnEnd)
        assert (await recorder.next()).to_wire()["context"] is None
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "threshold, window", [(0, 1_000_000), (350_000, 350_000), (2_000_000, 1_000_000)]
)
async def test_context_window_is_the_compaction_threshold_when_it_is_lower(threshold, window):
    session, fake, recorder, _ = await _started_session()
    try:
        session._compaction_threshold_tokens = threshold
        fake.context_usage = SimpleNamespace(tokens=38053, context_window=1_000_000, percent=3.8)
        await session._emit_usage(await session._read_usage())
        usage = [e for e in recorder.all if isinstance(e, Usage)][-1]
        assert usage.context == {"used_tokens": 38053, "window_tokens": window}
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_unknown_usage_replaces_an_old_context_snapshot(monkeypatch):
    session, fake, recorder, _ = await _started_session()
    try:
        _big_context(fake)
        await session._emit_usage(await session._read_usage())
        assert session._context_tokens == 150000

        def unavailable():
            raise RuntimeError("state unavailable")

        monkeypatch.setattr(fake, "get_state", unavailable)
        await session._emit_usage(None)
        last = [event for event in recorder.all if isinstance(event, Usage)][-1]
        assert last.context is None
        assert last.cost_usd is None
        assert session._context_tokens is None
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# the conversation file: recorded, and resumed by switch_session
# ---------------------------------------------------------------------------


def _omp_launch(tmp_path, recorder, *, resumed, base_url, effort=None, threshold=0):
    """``launch.build_session``'s omp session for ``tmp_path``'s session."""
    sid = sessions.resolve_continue(tmp_path) if resumed else sessions.create_session(tmp_path)
    sessions.record_last_session(tmp_path, sid)
    tools = SimpleNamespace(
        host_tool_table=lambda only=None: _tool_table(),
        never_remembered=(),
        remote_instructions=None,
    )
    return launch.build_session(
        "omp",
        recorder,
        bus=SimpleNamespace(tools=tools, broker=None, url="http://127.0.0.1:8765/"),
        serve_dir=tmp_path,
        session_id=sid,
        resumed=resumed,
        settings={
            "model": None,
            "effort": effort,
            "omp_base_url": base_url,
            "omp_api_key": None,
            "omp_compaction_threshold_tokens": threshold,
            "omp_compaction_summary_model": None,
            "omp_compaction_cold_minutes": 15,
            "approval_timeout": 300,
        },
        mcp_host="127.0.0.1",
        mcp_port=8765,
        agent_token="agent-token",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("threshold", [0, 350000])
async def test_root_compaction_threshold_reaches_omp_overlay(tmp_path, monkeypatch, threshold):
    clients = []

    def factory(**kwargs):
        client = FakeRpcClient(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(omp_module, "RpcClient", factory)
    session = _omp_launch(
        tmp_path, EventRecorder(), resumed=False, base_url=None, threshold=threshold
    )
    try:
        await session.start()
        args = clients[0].kwargs["extra_args"]
        overlay = json.loads(Path(args[args.index("--config") + 1]).read_text())
        expected = {"methodOrder": ["soft"], "experimentalContextManagement": False}
        if threshold:
            expected.update(thresholdTokens=threshold, modelThresholdsEnabled=False)
        assert overlay["compaction"] == expected
        assert overlay["mcp"] == {"enableProjectConfig": False}
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", [None, "http://127.0.0.1:11434/v1"])
async def test_the_conversation_file_is_recorded_and_a_resume_switches_to_it(
    tmp_path, monkeypatch, base_url
):
    """In both provider modes: omp's own configuration, and a custom endpoint,
    whose throwaway agent directory ``close()`` deletes and so must never hold
    the conversation."""
    clients = []

    def factory(**kwargs):
        fake = FakeRpcClient(**kwargs)
        # What omp does with --session-dir: its conversation file lives there.
        fake.session_file = str(Path(kwargs["session_dir"]) / "conversation.jsonl")
        write_conversation(fake.session_file)
        clients.append(fake)
        return fake

    monkeypatch.setattr(omp_module, "RpcClient", factory)
    first = _omp_launch(tmp_path, EventRecorder(), resumed=False, base_url=base_url)
    await first.start()
    launched = clients[0]
    session_dir = sessions.state_dir(tmp_path) / "omp"
    assert launched.kwargs["session_dir"] == str(session_dir)
    assert "no_session" not in launched.kwargs
    conversation = launched.session_file
    sid = sessions.resolve_continue(tmp_path)
    assert sessions.get_session_info(tmp_path, sid).omp_session_file == conversation
    agent_dir = launched.kwargs["env"].get("PI_CODING_AGENT_DIR")
    assert (agent_dir is not None) == (base_url is not None)
    await first.close()
    if agent_dir is not None:
        assert not Path(agent_dir).exists()
    assert Path(conversation).is_file()

    recorder = EventRecorder()
    resumed = _omp_launch(tmp_path, recorder, resumed=True, base_url=base_url)
    await resumed.start()
    try:
        assert clients[1].switch_calls == [conversation]
        assert resumed.agent_status() == AGENT_READY
        assert not any(isinstance(e, SessionReset) for e in recorder.all)
    finally:
        await resumed.close()


@pytest.mark.asyncio
async def test_a_conversation_file_omp_never_wrote_is_nothing_to_resume(tmp_path):
    """omp names its file at start and writes it with the first message, so a
    session that ended before one leaves none; that is a fresh start, not a
    failed resume."""
    session, fake, recorder, broker = await _started_session(
        session_dir=tmp_path / "omp", resume=str(tmp_path / "never-written.jsonl")
    )
    try:
        assert fake.switch_calls == []
        assert not any(isinstance(e, SessionReset) for e in recorder.all)
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("omp_refuses", (False, True))
async def test_a_resume_moves_the_conversation_to_omps_directory_and_puts_it_back_if_omp_refuses(
    tmp_path, monkeypatch, omp_refuses
):
    conversation = write_conversation(tmp_path / "saved.jsonl", "history\n")
    original = conversation.read_bytes()
    seen = {}

    def switch(self, *, session_path):
        seen["header"] = json.loads(Path(session_path).read_text().splitlines()[0])
        if omp_refuses:
            raise RpcCommandError("Invalid session file")
        return SimpleNamespace(cancelled=False)

    monkeypatch.setattr(FakeRpcClient, "switch_session", switch)
    session, fake, recorder, _broker = await _started_session(
        session_dir=tmp_path / "omp", resume=str(conversation)
    )
    try:
        # omp was asked to open the file with the header already naming its own directory.
        assert seen["header"]["cwd"] == os.path.realpath(fake.kwargs["cwd"])
        assert seen["header"]["id"] == "01a1bcff-23d0-721e-a922-e8707eae2c5e"
        backup = conversation.with_name("saved.jsonl.cwd-original")
        assert backup.read_bytes() == original
        if omp_refuses:
            assert conversation.read_bytes() == original
            assert any(isinstance(e, SessionReset) for e in recorder.all)
        else:
            assert conversation_body(conversation) == "history\n"
            assert conversation.read_bytes() != original
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_conversation_omp_cannot_open_is_reported_and_the_session_starts_fresh(
    tmp_path, monkeypatch
):
    broken = write_conversation(tmp_path / "broken.jsonl")

    def refuse(self, *, session_path):
        raise RpcCommandError("Invalid session file")

    monkeypatch.setattr(FakeRpcClient, "switch_session", refuse)
    session, fake, recorder, broker = await _started_session(
        session_dir=tmp_path / "omp", resume=str(broken)
    )
    try:
        reset = next(e for e in recorder.all if isinstance(e, SessionReset))
        assert str(broken) in reset.reason and "Invalid session file" in reset.reason
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# a profile and a binary of the product's own
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_agent_dir_config_dir_and_binary_reach_the_omp_command_line_and_environment(
    tmp_path, monkeypatch
):
    """``PI_CONFIG_DIR`` is joined to ``$HOME`` by omp, so a config directory
    under the home is passed relative to it."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    seen = {}

    def factory(**kwargs):
        # The real client builds the argv it would spawn; only running it is
        # left to the fake.
        seen["command"] = RpcClient(**kwargs).command
        seen["env"] = dict(kwargs["env"])
        return FakeRpcClient(**kwargs)

    session = OmpSession(
        EventRecorder(),
        cwd=tmp_path,
        session_id="s-1",
        tool_table=_tool_table(),
        client_factory=factory,
        agent_dir=str(tmp_path / "profile"),
        binary="/opt/omp/bin/omp",
        config_dir=str(home / "loom" / "omp-config"),
        session_dir=tmp_path / "state" / "omp",
    )
    await session.start()
    try:
        command = seen["command"]
        assert command[:3] == ("/opt/omp/bin/omp", "--mode", "rpc")
        assert command[command.index("--session-dir") + 1] == str(tmp_path / "state" / "omp")
        assert "--no-session" not in command
        assert seen["env"]["PI_CODING_AGENT_DIR"] == str(tmp_path / "profile")
        assert seen["env"]["PI_CONFIG_DIR"] == os.path.join("loom", "omp-config")
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs, reason",
    [
        ({"binary": "bin/omp"}, "absolute path"),
        (
            {"agent_dir": "/srv/loom/omp", "base_url": "http://127.0.0.1:11434/v1"},
            "PI_CODING_AGENT_DIR",
        ),
        ({"config_dir": "/etc/omp"}, "must be inside"),
        ({"config_dir": "../elsewhere"}, "must be inside"),
    ],
)
async def test_a_profile_the_omp_process_could_not_use_as_meant_is_refused(kwargs, reason):
    launched = []
    recorder = EventRecorder()
    session = OmpSession(
        recorder,
        cwd="/proj/root",
        session_id="s-1",
        tool_table=_tool_table(),
        client_factory=lambda **kw: launched.append(kw),
        **kwargs,
    )
    await session.start()
    assert launched == []
    assert session.agent_status() == AGENT_UNAVAILABLE
    assert reason in next(e for e in recorder.all if isinstance(e, AgentError)).remediation
    await session.close()


# ---------------------------------------------------------------------------
# a tool result that ends the turn, and a tool table replaced mid-session
# ---------------------------------------------------------------------------


async def _checkpoint_session():
    """A started session whose one tool, ``hand_back``, ends the turn through
    the real ``_wrap`` and ``ViewerBus`` path."""

    async def hand_back(args):
        return ok(text="Stop and wait for the human.", end_turn=True)

    bus = ViewerBus(None, url="http://127.0.0.1:8765/")
    wrapped = _wrap(
        SdkMcpTool(name="hand_back", description="hand back", input_schema={}, handler=hand_back),
        bus=bus,
        gated=False,
        paused_message="paused",
    )
    table = dict(_tool_table())
    table["hand_back"] = ToolSpec(
        schema={"type": "object", "properties": {}},
        description="hand back",
        handler=wrapped.handler,
        write=False,
    )
    session, fake, recorder, broker = await _started_session(tool_table=table)
    bus.end_turn_handler = session.end_turn_after_tool
    return session, fake, recorder


async def _run_tool(fake, name, call_id, params=None):
    """Run host tool ``name`` as omp's per-call thread would, for ``call_id``."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, fake.tool(name).execute, params or {}, SimpleNamespace(tool_call_id=call_id)
    )


async def _settle(fake, expected_aborts):
    for _ in range(50):
        if fake.abort_calls >= expected_aborts:
            break
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_a_tool_result_carrying_end_turn_aborts_the_turn_once_it_is_delivered():
    session, fake, recorder = await _checkpoint_session()
    try:
        await session.submit_turn(_text("draw it, then check in"))
        result = await _run_tool(fake, "hand_back", "call-cp")
        # What omp receives is an ordinary result; the request travels apart.
        assert result == {
            "content": [{"type": "text", "text": "Stop and wait for the human."}],
            "details": {},
        }
        # A sibling tool running in parallel finishes first: not the result
        # that asked, so nothing stops yet.
        sibling = await _run_tool(fake, "get_view", "call-2", {"q": "x"})
        fake.push_tool_execution_end("call-2", "get_view", sibling)
        await _next_of(recorder, ToolResult)
        await _settle(fake, 1)
        assert fake.abort_calls == 0
        # Once omp has hand_back's own result, the turn is stopped.
        fake.push_tool_execution_end("call-cp", "hand_back", result)
        await _next_of(recorder, ToolResult)
        await _settle(fake, 1)
        assert fake.abort_calls == 1
        fake.push_agent_end()
        ended = await _next_of(recorder, TurnEnd)
        assert (ended.turn, ended.stop_reason) == (1, "ended_by_tool")
        assert session.agent_status() == AGENT_READY
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_an_end_turn_request_whose_result_never_arrived_does_not_end_a_later_turn():
    session, fake, recorder = await _checkpoint_session()
    try:
        await session.submit_turn(_text("check in"))
        await _run_tool(fake, "hand_back", "call-cp")
        # The human interrupts; omp never reports that call's end, and the
        # run settles.
        fake.push_agent_end()
        await _next_of(recorder, TurnEnd)

        await session.submit_turn(_text("carry on"))
        result = await _run_tool(fake, "get_view", "call-cp", {"q": "x"})
        fake.push_tool_execution_end("call-cp", "get_view", result)
        await _next_of(recorder, ToolResult)
        await _settle(fake, 1)
        assert fake.abort_calls == 0
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_terminal_run_settles_before_a_queued_turn_starts():
    """A message received before omp's terminal event is queued, then delivered
    as its own turn only after the first run has settled."""
    session, fake, recorder, broker = await _started_session()
    try:
        await session.submit_turn(_text("one"))
        await _next_input_state(recorder, 1, "provider_ack")
        await session.submit_turn(_text("two"))
        fake.push_agent_end()
        ended = await _next_of(recorder, TurnEnd)
        assert (ended.turn, ended.stop_reason) == (1, "unknown")
        await _next_input_state(recorder, 2, "provider_ack")
        assert [call.message for call in fake.prompt_calls] == ["one", "two"]
        fake.push_agent_end()
        ended = await _next_of(recorder, TurnEnd)
        assert (ended.turn, ended.stop_reason) == (2, "unknown")
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_set_tool_table_registers_the_new_tools_with_the_running_omp():
    session, fake, recorder, broker = await _started_session()
    try:
        table = dict(_tool_table())
        table["ds-wiki__search_parts"] = ToolSpec(
            schema={"type": "object", "properties": {}},
            description="search",
            handler=_read_handler,
            write=False,
        )
        assert await session.set_tool_table(table) is True
        (registered,) = fake.set_custom_tools_calls
        assert {t.name for t in registered} == {"get_view", "add_note", "ds-wiki__search_parts"}
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# a resumed session continues its history's turn numbering
# ---------------------------------------------------------------------------


def _history(tmp_path, events):
    """A session whose events.jsonl already holds ``events``."""
    from annealage_ember.session.events import EventLog

    sid = sessions.create_session(tmp_path)
    log = EventLog(str(sessions.events_path(tmp_path, sid)))
    for event in events:
        log.append(event)
    log.close()
    return sid


class _Unregistered:
    """The app's registry as ``_dispatch`` sees it for a frame from a
    connection the test never registered: nothing to promote to primary, and
    broadcasts reach the real registry."""

    def __init__(self, registry):
        self.broadcast = registry.broadcast

    async def touch(self, conn):
        pass


def _resumed_omp_app(tmp_path, sid, monkeypatch):
    from conftest import create_toy_app

    from annealage_ember import settings as settings_module

    clients = []

    def factory(**kwargs):
        clients.append(FakeRpcClient(**kwargs))
        return clients[-1]

    monkeypatch.setattr(omp_module, "RpcClient", factory)

    def build_session(on_event, *, bus):
        return launch.build_session(
            "omp",
            on_event,
            bus=bus,
            serve_dir=tmp_path,
            session_id=sid,
            resumed=True,
            settings=settings_module.resolve(tmp_path),
            mcp_host="127.0.0.1",
            mcp_port=8765,
            agent_token="agent-token",
        )

    app = create_toy_app(
        tmp_path,
        token="tok",
        agent_token="agent-token",
        session_id=sid,
        build_session=build_session,
    )
    return app, clients


@pytest.mark.asyncio
async def test_a_resumed_session_s_next_turn_follows_the_last_one_in_its_history(
    tmp_path, monkeypatch
):
    """Five turns already in the log: the next human turn is 6 on the bus, on
    the wire and in the log, the human's message included, never a second
    turn 1 the page would merge into the replayed one."""
    from annealage_ember.http import ws as ws_module
    from annealage_ember.session.events import read_records

    sid = _history(
        tmp_path,
        [TextDelta(turn=t, text="old %d" % t) for t in range(1, 6)]
        + [TurnEnd(turn=t, stop_reason="end", cost_usd=0.0) for t in range(1, 6)],
    )
    app, clients = _resumed_omp_app(tmp_path, sid, monkeypatch)
    bus, session = app.agent_bus, app.agent_session
    assert bus.turn == 5
    await session.start()
    try:
        fake = clients[0]

        class _Sock:
            async def send(self, payload):
                pass

        frame = {"v": 1, "type": "turn", "blocks": [{"type": "text", "text": "hello again"}]}
        await ws_module._dispatch(
            _Sock(),
            SimpleNamespace(tab_id="t", human=None),
            _Unregistered(app.agent_registry),
            app.agent_event_log,
            "tok",
            frame,
            session,
            bus,
        )
        assert bus.turn == 6
        fake.push_message_update({"type": "text_delta", "delta": "Hi"})
        fake.push_agent_end()
        for _ in range(100):
            kinds = [
                (r["event"]["kind"], r["event"].get("turn"))
                for r in read_records(sessions.events_path(tmp_path, sid))
            ]
            if ("turn_end", 6) in kinds:
                break
            await asyncio.sleep(0.01)
        assert [
            k
            for k in kinds[10:]
            if k[1] is not None and k[0] in {"user_turn", "text_delta", "turn_end"}
        ] == [
            ("user_turn", 6),
            ("text_delta", 6),
            ("turn_end", 6),
        ]
    finally:
        await session.close()
        app.agent_event_log.close()


@pytest.mark.asyncio
async def test_a_queued_turn_is_logged_under_the_turn_its_reply_arrives_under(
    tmp_path, monkeypatch
):
    """A queued input keeps its own turn identity after the previous run ends."""
    from annealage_ember.http import ws as ws_module
    from annealage_ember.session.events import read_records

    sid = _history(tmp_path, [TurnEnd(turn=1, stop_reason="end", cost_usd=0.0)])
    app, clients = _resumed_omp_app(tmp_path, sid, monkeypatch)
    bus, session = app.agent_bus, app.agent_session
    await session.start()

    class _Sock:
        async def send(self, payload):
            pass

    async def send_turn(text):
        frame = {"v": 1, "type": "turn", "blocks": [{"type": "text", "text": text}]}
        await ws_module._dispatch(
            _Sock(),
            SimpleNamespace(tab_id="t", human=None),
            _Unregistered(app.agent_registry),
            app.agent_event_log,
            "tok",
            frame,
            session,
            bus,
        )

    async def logged_until(wanted):
        for _ in range(100):
            records = list(read_records(sessions.events_path(tmp_path, sid)))[1:]
            turns = [
                (
                    r["event"]["kind"],
                    r["event"]["turn"],
                    r["event"].get("state"),
                )
                for r in records
                if "turn" in r["event"]
            ]
            if wanted in turns:
                break
            await asyncio.sleep(0.01)
        return turns

    try:
        fake = clients[0]
        await send_turn("draw the regulator")
        fake.push_message_update({"type": "text_delta", "delta": "Working"})
        await logged_until(("text_delta", 2, None))
        await send_turn("use the LDO instead")
        fake.push_agent_end()
        await logged_until(("input_state", 3, "provider_ack"))
        # The queued turn starts after turn 2 has settled; its response and
        # terminal event stay attributed to turn 3.
        fake.push_message_update({"type": "text_delta", "delta": "Switching"})
        fake.push_agent_end()
        turns = await logged_until(("turn_end", 3, None))
        assert [item for item in turns if item[0] in {"user_turn", "text_delta", "turn_end"}] == [
            ("user_turn", 2, None),
            ("text_delta", 2, None),
            ("user_turn", 3, None),
            ("turn_end", 2, None),
            ("text_delta", 3, None),
            ("turn_end", 3, None),
        ]
    finally:
        await session.close()
        app.agent_event_log.close()


def test_a_turn_the_previous_process_never_finished_is_closed_on_resume(tmp_path, monkeypatch):
    """Killed mid-turn: the history ends with turn 3 unfinished, which the page
    would show as still running (and label Send as Steer). The resumed app
    closes it, and the next turn is 4."""
    from annealage_ember.session.events import read_records

    sid = _history(
        tmp_path,
        [
            TurnEnd(turn=2, stop_reason="end", cost_usd=0.0),
            TextDelta(turn=3, text="half an answ"),
        ],
    )
    app, _clients = _resumed_omp_app(tmp_path, sid, monkeypatch)
    try:
        assert app.agent_bus.turn == 3
        last = list(read_records(sessions.events_path(tmp_path, sid)))[-1]["event"]
        assert (last["kind"], last["turn"], last["stop_reason"]) == ("turn_end", 3, "interrupted")
        # And it is in the replay a reconnecting tab gets.
        replayed = [event for _seq, event in app.agent_event_log.replay(2).events]
        assert replayed[-1]["stop_reason"] == "interrupted"
    finally:
        app.agent_event_log.close()


def test_a_resumed_history_that_ended_cleanly_gets_no_new_event(tmp_path, monkeypatch):
    """Every turn in the history ended: nothing is appended on resume, and the
    bus says where this process's turns start."""
    from annealage_ember.session.events import read_records

    events = [TextDelta(turn=t, text="old") for t in (1, 2)]
    events += [TurnEnd(turn=t, stop_reason="end", cost_usd=0.0) for t in (1, 2)]
    sid = _history(tmp_path, events)
    app, _clients = _resumed_omp_app(tmp_path, sid, monkeypatch)
    try:
        assert len(list(read_records(sessions.events_path(tmp_path, sid)))) == 4
        assert (app.agent_bus.turn, app.agent_bus.turn_at_open) == (2, 2)
    finally:
        app.agent_event_log.close()


def test_every_unfinished_turn_in_the_history_is_closed_on_resume(tmp_path, monkeypatch):
    """An older log can hold an unfinished turn before the last one (a turn
    number reused before the numbering was continued across resumes): each
    is closed, once, and only the turn kinds count (a product event carrying
    a ``turn`` of its own neither moves the numbering nor gets closed)."""
    from annealage_ember.session.events import read_records

    sid = _history(
        tmp_path,
        [
            TextDelta(turn=1, text="a"),
            TurnEnd(turn=1, stop_reason="end", cost_usd=0.0),
            TextDelta(turn=2, text="never ended"),
            TextDelta(turn=3, text="b"),
            TurnEnd(turn=3, stop_reason="end", cost_usd=0.0),
            TextDelta(turn=4, text="killed"),
        ],
    )
    with open(sessions.events_path(tmp_path, sid), "a", encoding="utf-8") as f:
        f.write(json.dumps({"seq": 99, "event": {"kind": "project_change", "turn": 40}}) + "\n")
    app, _clients = _resumed_omp_app(tmp_path, sid, monkeypatch)
    try:
        ends = [
            (r["event"]["turn"], r["event"]["stop_reason"])
            for r in read_records(sessions.events_path(tmp_path, sid))
            if r["event"]["kind"] == "turn_end"
        ]
        assert ends == [(1, "end"), (3, "end"), (2, "interrupted"), (4, "interrupted")]
        assert app.agent_bus.turn == 4
    finally:
        app.agent_event_log.close()


@pytest.mark.asyncio
async def test_a_tool_named_like_one_of_omp_s_own_is_registered_under_the_product_s_prefix():
    """omp keys behaviour on some tool names whoever registered them (a
    successful ``checkpoint`` result starts a context checkpoint that
    re-samples the model until it calls ``rewind``, so the turn never ends).
    A product's ``checkpoint`` goes to omp as ``toy__checkpoint``, the prompt
    names the rename, and the page still sees the product's name."""
    table = dict(_tool_table())
    table["checkpoint"] = ToolSpec(
        schema={"type": "object", "properties": {}},
        description="hand back",
        handler=_read_handler,
        write=False,
    )
    session, fake, recorder, broker = await _started_session(tool_table=table)
    try:
        assert {t.name for t in fake.custom_tools} == {"get_view", "add_note", "toy__checkpoint"}
        assert "`checkpoint` is `toy__checkpoint`" in fake.kwargs["append_system_prompt"]
        await session.submit_turn(_text("check in"))
        fake.push_tool_execution_start("call-1", "toy__checkpoint", {})
        assert (await _next_of(recorder, ToolUse)).name == "checkpoint"
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# The backend's own logs (backend_logs)
# ---------------------------------------------------------------------------


def _omp_home(tmp_path, monkeypatch):
    """A $HOME with an omp config directory in it, as a service passes one
    (``omp_config_dir``), and that directory's logs directory."""
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    for name in ("PI_CONFIG_DIR", "PI_CODING_AGENT_DIR", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    config = home / "svc" / "omp-config"
    (config / "logs").mkdir(parents=True)
    return config, config / "logs"


@pytest.mark.asyncio
async def test_backend_logs_after_omp_exits_before_ready_are_its_stderr_and_its_log(
    tmp_path, monkeypatch
):
    """The instance that could not start: omp said "No models available" on
    stderr, which omp_rpc keeps, and wrote its warnings to a log named after a
    pid this session never learned. That log is guessed only once the start
    has failed, as the one an omp no longer running last wrote between the
    start and the failure: not a live omp's sharing the directory (the human's
    own, say), not an older one, and not a dead one written after the failure
    (a seed script's, another instance's)."""
    import subprocess
    import sys
    import time

    def dead_pid():
        gone = subprocess.Popen([sys.executable, "-c", ""])
        gone.wait()
        return gone.pid

    config, logs = _omp_home(tmp_path, monkeypatch)
    failed_pid, other_pid = dead_pid(), dead_pid()
    older = logs / ("omp.2026-09-26.%d.log" % failed_pid)
    older.write_text("{}\n", encoding="utf-8")
    os.utime(older, (time.time() - 3600,) * 2)
    failed = logs / ("omp.2026-09-27.%d.log" % failed_pid)
    live = logs / ("omp.2026-09-27.%d.log" % os.getpid())
    later = logs / ("omp.2026-09-27.%d.log" % other_pid)
    during_start = []

    class ExitsBeforeReady(FakeRpcClient):
        stderr = "No models available. Use /login to configure a provider.\n"

        def start(self):
            failed.write_text('{"level":"warn","message":"model discovery failed"}\n')
            live.write_text('{"level":"debug","message":"another omp"}\n')
            os.utime(live, (time.time() + 1,) * 2)
            # Still starting: no guess yet, whatever the directory holds.
            during_start.append([e.name for e in session.backend_logs()])
            raise RpcProcessExitError("RPC process exited with code 1. Stderr: " + self.stderr)

    session = OmpSession(
        EventRecorder(),
        cwd=tmp_path,
        session_id="s",
        tool_table=_tool_table(),
        client_factory=ExitsBeforeReady,
        config_dir=str(config),
        session_dir=tmp_path / ".toy" / "omp",
    )
    await session.start()
    later.write_text('{"level":"warn","message":"a seed script\'s omp"}\n')
    os.utime(later, (time.time() + 60,) * 2)
    try:
        assert during_start == [["omp stderr"]]
        assert session.agent_status() == AGENT_UNAVAILABLE
        entries = session.backend_logs()
        assert [(e.name, e.path) for e in entries] == [
            ("omp log", os.path.realpath(failed)),
            ("omp stderr", None),
        ]
        assert "No models available" in entries[1].text
    finally:
        await session.close()


def _exits_before_ready(stderr):
    """A client whose omp exits before it is ready, having said ``stderr``,
    as omp_rpc reports that."""

    class ExitsBeforeReady(FakeRpcClient):
        def start(self):
            self.stderr = stderr
            raise RpcProcessExitError("RPC process exited with code 1. Stderr: " + stderr)

    return ExitsBeforeReady


@pytest.mark.asyncio
async def test_replace_mode_file_is_removed_when_omp_fails_to_start(tmp_path):
    made = []

    def factory(**kwargs):
        made.append(_exits_before_ready("boom")(**kwargs))
        return made[-1]

    session = OmpSession(
        EventRecorder(),
        cwd=tmp_path,
        session_id="s",
        tool_table=_tool_table(),
        client_factory=factory,
        instructions="stable rules",
        instructions_mode="replace",
    )
    await session.start()
    extra = made[0].kwargs["extra_args"]
    assert not Path(extra[extra.index("--system-prompt") + 1]).parent.exists()
    await session.close()


_NO_MODELS = (
    "No models available. Use /login or set an API key environment variable. "
    "Then use /model to select a model.\n"
)


async def _start_failure(tmp_path, stderr, **kwargs):
    """The ``AgentError`` a start that fails with omp saying ``stderr``
    reports, the session built with ``kwargs``."""
    recorder = EventRecorder()
    session = OmpSession(
        recorder,
        cwd=tmp_path,
        session_id="s",
        tool_table=_tool_table(),
        client_factory=_exits_before_ready(stderr),
        **kwargs,
    )
    await session.start()
    try:
        assert session.agent_status() == AGENT_UNAVAILABLE
        return next(e for e in recorder.all if isinstance(e, AgentError))
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_profile_with_no_model_login_names_the_profile_and_the_products_login(
    tmp_path, monkeypatch
):
    """omp's own advice (/login, models.yml) is for a human at its prompt; a
    service's profile is logged in with the command the product names, shown
    as given, and omp's words stay in the detail under it."""
    _omp_home(tmp_path, monkeypatch)
    command = "LOOM_OMP_ROOT=/srv/x /opt/loom/scripts/instance/seed-omp-profile.sh --login"
    error = await _start_failure(
        tmp_path, _NO_MODELS, agent_dir="/srv/x/omp", login_command=command
    )
    assert "omp profile (/srv/x/omp) has no working model login" in error.remediation
    assert "\n    %s\n" % command in error.remediation
    assert "reload this page" in error.remediation
    assert "No models available" in error.stderr


@pytest.mark.asyncio
async def test_a_profile_with_no_model_login_and_no_products_login_names_omps_own(
    tmp_path, monkeypatch
):
    """Without the product's command, omp's own login under the environment
    the session launched it with: the profile, the config root (relative to
    $HOME, as omp takes it) and the binary."""
    config, _logs = _omp_home(tmp_path, monkeypatch)
    error = await _start_failure(
        tmp_path,
        "error: no models AVAILABLE\n",
        agent_dir="/srv/with space/omp",
        config_dir=str(config),
        binary="/opt/omp",
    )
    assert "omp profile (/srv/with space/omp)" in error.remediation
    assert (
        "\n    PI_CODING_AGENT_DIR='/srv/with space/omp' PI_CONFIG_DIR=%s /opt/omp "
        "auth-broker login\n" % os.path.join("svc", "omp-config")
    ) in error.remediation


@pytest.mark.asyncio
async def test_any_other_start_failure_keeps_the_generic_remediation(tmp_path, monkeypatch):
    _omp_home(tmp_path, monkeypatch)
    error = await _start_failure(
        tmp_path, "error: unknown flag --no-extensions\n", agent_dir="/srv/x/omp"
    )
    assert error.remediation == "the omp process exited before it was ready; its stderr says why"
    assert "unknown flag" in error.stderr


@pytest.mark.asyncio
async def test_backend_logs_of_a_running_omp_are_its_own_log_and_conversation(
    tmp_path, monkeypatch
):
    """Running, omp's log is the one named after its own pid, whatever else
    writes beside it, and its conversation file is listed only while it is a
    file inside the session directory: a symlink planted there, or a name
    outside it, is not followed."""
    import time

    config, logs = _omp_home(tmp_path, monkeypatch)
    session_dir = tmp_path / ".toy" / "omp"
    conversation = session_dir / "2026-09-27_omp-sess-1.jsonl"
    mine = logs / "omp.2026-09-27.4242.log"
    newer = logs / "omp.2026-09-27.4243.log"

    class Running(FakeRpcClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._process = SimpleNamespace(pid=4242)
            self.session_file = str(conversation)

        def start(self):
            conversation.write_text("{}\n", encoding="utf-8")
            mine.write_text("{}\n", encoding="utf-8")
            newer.write_text("{}\n", encoding="utf-8")
            os.utime(newer, (time.time() + 5,) * 2)
            return super().start()

    session = OmpSession(
        EventRecorder(),
        cwd=tmp_path,
        session_id="s",
        tool_table=_tool_table(),
        client_factory=Running,
        config_dir=str(config),
        session_dir=session_dir,
    )
    await session.start()
    try:
        assert session.agent_status() == AGENT_READY
        assert [(e.name, e.path) for e in session.backend_logs()] == [
            ("omp log", os.path.realpath(mine)),
            ("omp conversation", os.path.realpath(conversation)),
        ]

        secret = tmp_path / "secret.txt"
        secret.write_text("SECRET", encoding="utf-8")
        planted = session_dir / "planted.jsonl"
        planted.symlink_to(secret)
        for reported in (planted, secret):
            session.session_file = str(reported)
            assert [e.name for e in session.backend_logs()] == ["omp log"]
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "actual_model,actual_effort",
    [
        ("selected", "high"),
        ("substituted", "high"),
        ("selected", "low"),
        (None, None),
    ],
)
async def test_operator_model_and_effort_metadata_are_observational(
    tmp_path, actual_model, actual_effort
):
    clients = []

    def factory(**kwargs):
        client = FakeRpcClient(**kwargs)
        client.model = SimpleNamespace(
            id=actual_model, provider="provider" if actual_model is not None else None
        )
        client.thinking_level = actual_effort
        clients.append(client)
        return client

    recorder = EventRecorder()
    session = OmpSession(
        recorder,
        cwd=tmp_path,
        session_id="startup",
        model="provider/selected",
        thinking="high",
        client_factory=factory,
    )
    try:
        await session.start()
        assert session.agent_status() == AGENT_READY
        assert clients[0].prompt_calls == []
        assert not clients[0].stopped
        assert ("--thinking", "high") == tuple(clients[0].kwargs["extra_args"])[-2:]
        assert (session.resolved_runtime or {}).get("model") == actual_model
        assert (session.resolved_runtime or {}).get("effort") == actual_effort
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_launch_forwards_operator_effort_to_omp_thinking(tmp_path, monkeypatch):
    clients = []

    def factory(**kwargs):
        client = FakeRpcClient(**kwargs)
        clients.append(client)
        return client

    monkeypatch.setattr(omp_module, "RpcClient", factory)
    session = _omp_launch(tmp_path, EventRecorder(), resumed=False, base_url=None, effort="high")
    try:
        await session.start()
        assert clients[0].kwargs["extra_args"][-2:] == ("--thinking", "high")
        assert clients[0].prompt_calls == []
    finally:
        await session.close()


class ResumingModelClient(FakeRpcClient):
    """Native switch_session restores saved runtime, not the launch flags."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        model = kwargs.get("model")
        if model and (model.startswith("@") or "/" not in model):
            model = "openai-codex/gpt-6.1-sol"
        if model:
            provider, _, model_id = model.partition("/")
            self.model = SimpleNamespace(provider=provider, id=model_id)
        self.prompt_runtimes = []

    def switch_session(self, *, session_path, provider=None, model_id=None):
        result = super().switch_session(
            session_path=session_path, provider=provider, model_id=model_id
        )
        if provider:
            self.model = SimpleNamespace(provider=provider, id=model_id)
        else:
            self.model = SimpleNamespace(provider="anthropic", id="claude-opus-4-6")
        self.thinking_level = "high"
        return result

    def prompt(self, message, **kwargs):
        self.prompt_runtimes.append(
            (
                self.session_id,
                self.session_file,
                self.model.provider,
                self.model.id,
                self.thinking_level,
            )
        )
        return super().prompt(message, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("base_url", [None, "http://127.0.0.1:11434/v1"])
async def test_resume_operator_selection_wins_on_the_same_native_conversation(tmp_path, base_url):
    conversation = write_conversation(tmp_path / "saved.jsonl", "existing history\n")
    model = "openai-codex/gpt-6.1-sol" if base_url is None else "gpt-6.1-sol"
    provider = "openai-codex" if base_url is None else _provider_id()
    session, fake, recorder, _broker = await _started_session(
        model=model,
        thinking="low",
        base_url=base_url,
        resume=str(conversation),
        strict_resume=True,
        client_class=ResumingModelClient,
    )
    try:
        assert fake.switch_calls == [str(conversation)]
        assert fake.switch_models == [(provider, "gpt-6.1-sol")]
        assert fake.set_model_calls == [(provider, "gpt-6.1-sol")]
        assert fake.set_thinking_level_calls == ["low"]
        assert (session.sdk_session_id, session.session_file) == ("omp-resumed", str(conversation))
        assert session.resolved_runtime["provider"] == provider
        assert session.resolved_runtime["model"] == "gpt-6.1-sol"
        assert session.resolved_runtime["effort"] == "low"
        assert not any(isinstance(e, SessionReset) for e in recorder.all)
        await session.submit_turn(_text("continue the existing conversation"))
        assert fake.prompt_runtimes == [
            ("omp-resumed", str(conversation), provider, "gpt-6.1-sol", "low")
        ]
        fake.push_agent_end()
        await _next_of(recorder, TurnEnd)

        # Switch away and back without restarting, copying, or resetting.
        other = "anthropic/claude-opus-4-6" if base_url is None else "other-model"
        await session.set_model(other)
        await session.set_model(model)
        assert (fake.model.provider, fake.model.id) == (provider, "gpt-6.1-sol")
        assert (fake.session_id, fake.session_file) == ("omp-resumed", str(conversation))
        assert fake.switch_calls == [str(conversation)]
        assert conversation_body(conversation) == "existing history\n"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_profile_queued_while_connecting_applies_after_resume_before_prompt(tmp_path):
    conversation = write_conversation(tmp_path / "saved.jsonl")
    recorder = EventRecorder()
    session = OmpSession(
        recorder,
        cwd="/proj/root",
        session_id="resume-profile",
        client_factory=ResumingModelClient,
        resume=str(conversation),
        strict_resume=True,
        model="openai-codex/gpt-6.1-sol",
        thinking="low",
    )
    try:
        assert session.queue_model_profile("anthropic/new", "high") == {"status": "pending"}
        await session.start()
        fake = session._client
        await session.submit_turn(_text("resume"))
        await _next_input_state(recorder, 1, "provider_ack")
        assert fake.switch_calls == [str(conversation)]
        assert fake.prompt_runtimes == [
            ("omp-resumed", str(conversation), "anthropic", "new", "high")
        ]
        assert session.model_profile_status == {"status": "applied"}
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "model,thinking,expected",
    [
        (None, None, ("anthropic", "claude-opus-4-6", "high")),
        (None, "low", ("anthropic", "claude-opus-4-6", "low")),
        ("openai-codex/gpt-6.1-sol", None, ("openai-codex", "gpt-6.1-sol", "high")),
        ("gpt-6.1-sol", None, ("openai-codex", "gpt-6.1-sol", "high")),
    ],
)
async def test_resume_only_reapplies_explicit_operator_choices(tmp_path, model, thinking, expected):
    conversation = write_conversation(tmp_path / "saved.jsonl")
    session, fake, _recorder, _broker = await _started_session(
        model=model,
        thinking=thinking,
        base_url=None,
        resume=str(conversation),
        client_class=ResumingModelClient,
    )
    try:
        assert (fake.model.provider, fake.model.id, fake.thinking_level) == expected
        assert fake.set_model_calls == ([("openai-codex", "gpt-6.1-sol")] if model else [])
        assert fake.set_thinking_level_calls == ([thinking] if thinking else [])
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["smol", "default", "slow"])
async def test_resume_reapplies_the_model_omp_resolved_for_the_role(tmp_path, role):
    conversation = write_conversation(tmp_path / "saved.jsonl")
    session, fake, _recorder, _broker = await _started_session(
        model_role=role,
        thinking="low",
        base_url=None,
        resume=str(conversation),
        client_class=ResumingModelClient,
    )
    try:
        assert fake.kwargs["model"] == "@" + role
        assert fake.set_model_calls == [("openai-codex", "gpt-6.1-sol")]
        assert session.resolved_runtime["model"] == "gpt-6.1-sol"
        assert session.resolved_runtime["effort"] == "low"
        assert session.resolved_runtime["resolved_role"] == role
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "model_rpc",
        "thinking_rpc",
        "model_not_applied",
        "thinking_not_applied",
        "state_rpc",
        "role_unresolved",
    ],
)
async def test_resume_selection_failure_never_admits_a_turn(tmp_path, failure):
    class FailedSelection(ResumingModelClient):
        def switch_session(self, *, session_path, provider=None, model_id=None):
            if failure == "model_not_applied":
                provider = model_id = None
            return super().switch_session(
                session_path=session_path, provider=provider, model_id=model_id
            )

        def set_model(self, provider, model_id):
            if failure == "model_rpc":
                raise RuntimeError("selection rejected")
            if failure != "model_not_applied":
                return super().set_model(provider, model_id)
            return None

        def set_thinking_level(self, level):
            if failure == "thinking_rpc":
                raise RuntimeError("thinking rejected")
            if failure != "thinking_not_applied":
                super().set_thinking_level(level)

        def get_state(self):
            if failure == "state_rpc" and self.switch_calls:
                raise RuntimeError("state unavailable")
            state = super().get_state()
            if failure == "role_unresolved":
                state.model = None
            return state

    clients = []

    def factory(**kwargs):
        client = FailedSelection(**kwargs)
        clients.append(client)
        return client

    conversation = write_conversation(tmp_path / "saved.jsonl", "existing history\n")
    recorder = EventRecorder()
    session = OmpSession(
        recorder,
        cwd=tmp_path,
        session_id="ember-existing",
        model=None if failure == "role_unresolved" else "openai-codex/gpt-6.1-sol",
        model_role="smol" if failure == "role_unresolved" else None,
        thinking="low",
        resume=str(conversation),
        client_factory=factory,
    )
    try:
        await session.start()
        assert session.agent_status() == AGENT_UNAVAILABLE
        await session.submit_turn(_text("must not reach a provider"))
        assert clients[0].prompt_calls == []
        assert any(isinstance(e, AgentError) for e in recorder.all)
        assert not any(isinstance(e, SessionReset) for e in recorder.all)
        assert conversation_body(conversation) == "existing history\n"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_failed_live_model_switch_fails_closed():
    class RejectedSwitch(FakeRpcClient):
        def set_model(self, provider, model_id):
            raise RuntimeError("selection rejected")

    session, fake, _recorder, _broker = await _started_session(client_class=RejectedSwitch)
    try:
        with pytest.raises(RuntimeError, match="selection rejected"):
            await session.set_model("gpt-6.1-sol")
        assert session.agent_status() == AGENT_UNAVAILABLE
        await session.submit_turn(_text("must not reach the previous provider"))
        assert fake.prompt_calls == []
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_thinking_delta_is_emitted_and_capped_per_turn():
    from annealage_ember.session.base import THINKING_CAP, ThinkingDelta

    session, fake, recorder, broker = await _started_session()
    try:
        fake.push_message_update({"type": "thinking_delta", "delta": "hmm"})
        first = await recorder.next()
        assert isinstance(first, ThinkingDelta)
        assert (first.text, first.truncated) == ("hmm", None)

        fake.push_message_update({"type": "thinking_delta", "delta": "x" * THINKING_CAP})
        cut = await recorder.next()
        assert len(cut.text) == THINKING_CAP - 3 and cut.truncated is True

        # Spent: further thinking emits nothing, but text still arrives.
        fake.push_message_update({"type": "thinking_delta", "delta": "more"})
        fake.push_message_update({"type": "text_delta", "delta": "answer"})
        after = await recorder.next()
        assert isinstance(after, TextDelta) and after.text == "answer"
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_omp_dying_mid_turn_ends_the_session_the_turn_and_the_queue(monkeypatch):
    """omp wrote ``session_exit`` and went away 16s into a turn, and the
    session kept saying ready: the turn never ended and later input queued
    behind it for good. The child is watched, so its exit says why the session
    closed, makes it unavailable, ends the running turn, and rejects what was
    queued behind it."""
    from annealage_ember.session import omp as omp_module
    from annealage_ember.session.base import AgentClosed, AgentError, InputState

    monkeypatch.setattr(omp_module, "_CHILD_POLL_INTERVAL", 0.01)
    session, fake, recorder, broker = await _started_session()
    fake._process = SimpleNamespace(poll=lambda: None, pid=4242)
    try:
        await session.submit_turn(_text("first"), viewer=None)
        await session.submit_turn(_text("second, queued behind it"), viewer=None)
        fake._process = SimpleNamespace(poll=lambda: 1, pid=4242)

        seen = []
        while not any(isinstance(e, AgentError) for e in seen):
            seen.append(await recorder.next(include_status=True))
        closed = [e for e in seen if isinstance(e, AgentClosed)]
        assert [(e.reason, e.detail) for e in closed] == [
            ("child_exited", "omp exited with status 1")
        ]
        assert session.agent_status() == "unavailable"
        ends = [(e.turn, e.stop_reason) for e in seen if isinstance(e, TurnEnd)]
        assert ends == [(1, "backend_exited"), (2, "rejected")]
        states = [(e.turn, e.state) for e in seen if isinstance(e, InputState)]
        assert (1, "uncertain") in states and (2, "rejected") in states
        assert [e.turn for e in seen if isinstance(e, AgentError)] == [1]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_session_is_counted_ready_until_it_closes_and_a_close_counts_a_stop():
    from annealage_ember import observability

    def sample(name, **labels):
        return observability.registry().get_sample_value(name, labels) or 0

    ready = sample("annealage_omp_session_state", state="ready")
    stops = sample("annealage_omp_session_stops_total")
    session, fake, recorder, broker = await _started_session()
    assert sample("annealage_omp_session_state", state="ready") == ready + 1
    await session.close()
    assert sample("annealage_omp_session_state", state="ready") == ready
    assert sample("annealage_omp_session_stops_total") == stops + 1


# -- idle compaction ------------------------------------------------------------------


def _big_context(fake, tokens=150000):
    fake.context_usage = SimpleNamespace(tokens=tokens, context_window=200000, percent=75.0)


async def _finish_turn(session, fake, recorder, text="work"):
    await session.submit_turn(_text(text))
    fake.push_agent_end()
    await _next_of(recorder, TurnEnd)


async def _until(predicate, timeout=2.0):
    end = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < end, "condition never became true"
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_automatic_compaction_clears_context_until_usage_is_reported():
    session, fake, recorder, _ = await _started_session()
    try:
        fake.cost = 1.25
        fake.tokens["input"] = 120
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(
            lambda: any(
                isinstance(event, Usage) and event.context is not None for event in recorder.all
            )
        )
        fake._listeners["auto_compaction_start"](SimpleNamespace())
        await _until(
            lambda: isinstance(recorder.all[-1], Usage) and recorder.all[-1].context is None
        )
        assert recorder.all[-1].cost_usd == 1.25
        assert recorder.all[-1].tokens["input"] == 120
        _big_context(fake, tokens=3000)
        await _finish_turn(session, fake, recorder, "continue")
        await _until(
            lambda: (
                isinstance(recorder.all[-1], Usage)
                and recorder.all[-1].context == {"used_tokens": 3000, "window_tokens": 200000}
            )
        )
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_large_context_left_idle_is_compacted_and_the_new_fill_is_reported():
    session, fake, recorder, _ = await _started_session(
        idle_compact_tokens=100000, idle_compact_after=0.05
    )
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: fake.compact_calls == 1)
        while True:
            usage = await _next_of(recorder, Usage)
            if usage.context == {"used_tokens": 3000, "window_tokens": 200000}:
                break
        await asyncio.sleep(0.15)
        events = [e for e in recorder.all if isinstance(e, Compaction)]
        assert [(e.state, e.context_tokens) for e in events] == [
            ("eligible", 150000),
            ("running", 150000),
            ("completed", 3000),
        ]
        assert all(isinstance(e.at, int) and e.at > 0 for e in events)
        assert Compaction in GENERIC_EVENTS
        assert fake.compact_calls == 1  # once per idle period, not on a loop
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_small_context_is_never_compacted():
    session, fake, recorder, _ = await _started_session(
        idle_compact_tokens=100000, idle_compact_after=0.05
    )
    try:
        _big_context(fake, tokens=99999)
        await _finish_turn(session, fake, recorder)
        await asyncio.sleep(0.25)
        assert fake.compact_calls == 0
        events = [e for e in recorder.all if isinstance(e, Compaction)]
        assert [(e.state, e.context_tokens) for e in events] == [("skipped", 99999)]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_turn_before_the_idle_time_is_up_postpones_the_compaction_to_its_own_end():
    session, fake, recorder, _ = await _started_session(
        idle_compact_tokens=100000, idle_compact_after=0.2
    )
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder, "one")
        await asyncio.sleep(0.1)
        await session.submit_turn(_text("two"))  # running past the first deadline
        await asyncio.sleep(0.3)
        assert fake.compact_calls == 0
        fake.push_agent_end()
        await _next_of(recorder, TurnEnd)
        await _until(lambda: fake.compact_calls == 1)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_message_during_the_compaction_waits_for_it_and_is_then_sent():
    session, fake, recorder, _ = await _started_session(
        idle_compact_tokens=100000, idle_compact_after=0.05
    )
    release = threading.Event()
    fake.compact_hook = lambda: release.wait(5)
    try:
        fake.cost = 1.25
        fake.tokens["input"] = 120
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: fake.compact_calls == 1)
        usage = [event for event in recorder.all if isinstance(event, Usage)][-1]
        assert usage.context is None
        assert usage.cost_usd == 1.25
        assert usage.tokens["input"] == 120
        before = len(fake.prompt_calls)
        await session.submit_turn(_text("back again"))
        await asyncio.sleep(0.1)
        assert len(fake.prompt_calls) == before  # held, not handed to omp mid-compaction
        release.set()
        await _until(lambda: len(fake.prompt_calls) == before + 1)
        assert fake.prompt_calls[-1].message == "back again"
    finally:
        release.set()
        await session.close()


@pytest.mark.asyncio
async def test_a_compaction_omp_refuses_leaves_the_session_ready_and_the_next_turn_working():
    session, fake, recorder, _ = await _started_session(
        idle_compact_tokens=100000, idle_compact_after=0.05
    )
    fake.compact_error = omp_module.RpcCommandError(
        command="compact", error="private backend detail", code=None
    )
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: fake.compact_calls == 1)
        await _until(lambda: session._compact_task is None)
        events = [e.to_wire() for e in recorder.all if isinstance(e, Compaction)]
        assert [e["state"] for e in events] == ["eligible", "running", "failed"]
        assert events[-1]["reason"] == "Backend refused compaction"
        assert "private backend detail" not in str(events)
        assert session.agent_status() == AGENT_READY
        await session.submit_turn(_text("still works"))
        await _until(lambda: fake.prompt_calls[-1].message == "still works")
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_closing_during_a_compaction_does_not_wait_for_it():
    session, fake, recorder, _ = await _started_session(
        idle_compact_tokens=100000, idle_compact_after=0.05
    )
    release = threading.Event()
    fake.compact_hook = lambda: release.wait(5)
    try:
        _big_context(fake)
        await _finish_turn(session, fake, recorder)
        await _until(lambda: fake.compact_calls == 1)
        await asyncio.wait_for(session.close(), 1.0)
        assert fake.stopped and session._compact_task is None
        events = [e for e in recorder.all if isinstance(e, Compaction)]
        assert [e.state for e in events] == ["eligible", "running", "unknown"]
        assert "cancelled" in events[-1].reason
    finally:
        release.set()


@pytest.mark.asyncio
async def test_idle_eligibility_from_log_observer_broadcasts_after_turn_end(tmp_path):
    from annealage_ember.app import _event_publisher
    from annealage_ember.session.events import EventLog
    from annealage_ember.viewers import ViewerRegistry

    class Socket:
        def __init__(self):
            self.frames = []

        async def send(self, payload):
            self.frames.append(json.loads(payload))

    session, fake, recorder, _ = await _started_session()
    log = EventLog(str(tmp_path / "events.jsonl"))
    registry = ViewerRegistry(event_log=log)
    socket = Socket()
    conn = await registry.add(socket, tab_id="viewer")
    try:
        session._context_tokens = 150000
        publish = _event_publisher(registry, log)
        session._emit = publish
        log.observers.append(
            lambda event: (
                session.set_idle_since(time.monotonic()) if event["kind"] == "turn_end" else None
            )
        )
        publish(TurnEnd(turn=1, stop_reason="end", cost_usd=None))
        await _until(
            lambda: any(
                frame.get("event", {}).get("kind") == "compaction" for frame in socket.frames
            )
        )
        frames = [
            frame
            for frame in socket.frames
            if frame.get("event", {}).get("kind") in ("turn_end", "compaction")
        ]
        assert [frame["event"]["kind"] for frame in frames] == ["turn_end", "compaction"]
        assert frames[1]["seq"] == frames[0]["seq"] + 1
        assert frames[1]["event"]["state"] == "eligible"
    finally:
        session._emit = recorder
        await session.close()
        await registry.remove(conn)
        log.close()


@pytest.mark.asyncio
async def test_deferred_idle_eligibility_ignores_cancelled_or_replaced_epoch():
    session, fake, recorder, _ = await _started_session()
    try:
        session._context_tokens = 150000
        session.set_idle_since(time.monotonic())
        session.set_idle_since(None)
        await asyncio.sleep(0)
        assert not [e for e in recorder.all if isinstance(e, Compaction)]

        session.set_idle_since(time.monotonic())
        session.set_idle_since(time.monotonic())
        await asyncio.sleep(0)
        events = [e for e in recorder.all if isinstance(e, Compaction)]
        assert [(e.state, e.context_tokens) for e in events] == [("eligible", 150000)]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_host_idle_epoch_arms_once_and_activity_cancels_it():
    session, fake, recorder, _ = await _started_session()
    try:
        _big_context(fake)
        await session._emit_usage(await session._read_usage())
        now = time.monotonic()
        session.set_idle_since(now)
        first = session._idle_compact_handle
        assert first is not None
        assert 479 <= first.when() - asyncio.get_running_loop().time() <= 480
        session.set_idle_since(now)
        assert session._idle_compact_handle is first
        await asyncio.sleep(0)
        assert [(e.state, e.context_tokens) for e in recorder.all if isinstance(e, Compaction)] == [
            ("eligible", 150000)
        ]
        session.set_idle_since(None)
        assert first.cancelled()
        assert session._idle_compact_handle is None

        session.set_idle_since(time.monotonic() - 480)
        await _until(lambda: fake.compact_calls == 1)
        await _until(lambda: not session.compacting)
        session.set_idle_since(session._idle_since)
        assert session._idle_compact_handle is None
        assert [e.state for e in recorder.all if isinstance(e, Compaction)] == [
            "eligible",
            "eligible",
            "running",
            "completed",
        ]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_host_idle_epoch_reports_ineligible_context_once():
    session, fake, recorder, _ = await _started_session()
    try:
        for tokens in (None, 99999):
            session._context_tokens = tokens
            epoch = time.monotonic() - 480
            session.set_idle_since(epoch)
            event = await _next_of(recorder, Compaction)
            assert event.state == "skipped"
            assert event.context_tokens == tokens
            assert event.to_wire()["context_tokens"] == tokens
            session.set_idle_since(epoch)
            assert session._idle_compact_handle is None
        assert fake.compact_calls == 0
        session._context_tokens = 100000
        _big_context(fake, tokens=100000)
        session.set_idle_since(time.monotonic() - 480)
        await _until(lambda: fake.compact_calls == 1)
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tokens", "streaming", "compacting", "reason"),
    [
        (None, False, False, "Context size unknown"),
        (99999, False, False, "Context below idle threshold"),
        (150000, True, False, "Backend is streaming"),
        (150000, False, True, "Backend is already compacting"),
    ],
)
async def test_idle_compaction_rechecks_backend_state(tokens, streaming, compacting, reason):
    session, fake, recorder, _ = await _started_session()
    try:
        session._context_tokens = 150000
        fake.get_state = lambda: SimpleNamespace(
            context_usage=SimpleNamespace(tokens=tokens),
            is_streaming=streaming,
            is_compacting=compacting,
        )
        session.set_idle_since(time.monotonic() - 480)
        eligible = await _next_of(recorder, Compaction)
        assert (eligible.state, eligible.context_tokens) == ("eligible", 150000)
        event = await _next_of(recorder, Compaction)
        assert (event.state, event.reason, event.context_tokens) == ("skipped", reason, tokens)
        assert fake.compact_calls == 0
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("at_write", [False, True])
async def test_idle_compaction_guard_refusal_is_safe_and_not_retried(at_write):
    session, fake, recorder, _ = await _started_session()
    try:
        _big_context(fake)
        session._context_tokens = 150000
        if at_write:
            fake.compact_error = omp_module.SendRefused("private authority detail")
        else:
            session.compaction_guard = lambda: lambda: "private authority detail"
        epoch = time.monotonic() - 480
        session.set_idle_since(epoch)
        await _until(
            lambda: any(isinstance(e, Compaction) and e.state == "skipped" for e in recorder.all)
        )
        events = [e.to_wire() for e in recorder.all if isinstance(e, Compaction)]
        assert [e["state"] for e in events] == (
            ["eligible", "running", "skipped"] if at_write else ["eligible", "skipped"]
        )
        assert events[-1]["reason"] == "Maintenance guard refused compaction"
        assert "private authority detail" not in str(events)
        session.set_idle_since(epoch)
        assert session._idle_compact_handle is None
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_compaction_uses_maintenance_guard_not_turn_guard():
    session, fake, recorder, _ = await _started_session()
    try:
        _big_context(fake)
        session._context_tokens = 150000
        session.send_guard = lambda: lambda: "no turn authority"
        session.compaction_guard = lambda: lambda: None
        session.set_idle_since(time.monotonic() - 480)
        await _until(lambda: fake.compact_calls == 1)
        await _until(lambda: not session.compacting)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_timed_out_compaction_holds_input_until_native_state_settles(monkeypatch):
    monkeypatch.setattr(omp_module, "_COMPACT_SETTLE_POLL", 0.01)
    session, fake, recorder, _ = await _started_session()
    settled = threading.Event()
    observed = threading.Event()

    def raw_state(command):
        assert command == "get_state"
        observed.set()
        return {"isCompacting": False if settled.is_set() else True}

    fake._request = raw_state
    fake.compact_error = omp_module.RpcTimeoutError("response timed out")
    try:
        _big_context(fake)
        session._context_tokens = 150000
        session.set_idle_since(time.monotonic() - 480)
        assert await asyncio.to_thread(observed.wait, 2)
        assert session.compacting
        await session.submit_turn(_text("after timeout"))
        assert not fake.prompt_calls
        events = [e for e in recorder.all if isinstance(e, Compaction)]
        assert [e.state for e in events] == ["eligible", "running", "unknown"]
        assert "timed out" in events[-1].reason
        settled.set()
        await _until(lambda: bool(fake.prompt_calls))
        assert fake.prompt_calls[-1].message == "after timeout"
    finally:
        await session.close()


def test_idle_compaction_thresholds_must_be_positive():
    with pytest.raises(ValueError):
        OmpSession(lambda event: None, cwd="/p", session_id="s", idle_compact_after=0)


@pytest.mark.asyncio
async def test_replace_mode_keeps_the_renamed_tool_note_after_the_text():
    table = dict(_tool_table())
    table["checkpoint"] = ToolSpec(
        schema={"type": "object", "properties": {}},
        description="hand back",
        handler=_read_handler,
        write=False,
    )
    session, fake, _, _ = await _started_session(
        tool_table=table, instructions="stable rules", instructions_mode="replace"
    )
    try:
        assert "append_system_prompt" not in fake.kwargs
        extra = fake.kwargs["extra_args"]
        path = Path(extra[extra.index("--system-prompt") + 1])
        text = path.read_text(encoding="utf-8")
        assert text.startswith("stable rules\n\n")
        assert "`checkpoint` is `toy__checkpoint`" in text
    finally:
        await session.close()
    assert not path.exists() and not path.parent.exists()


def test_instructions_mode_is_checked_at_construction():
    with pytest.raises(ValueError, match="'append' or 'replace'"):
        OmpSession(lambda e: None, cwd=".", session_id="s", broker=None, instructions_mode="swap")
    with pytest.raises(ValueError, match="needs instructions"):
        OmpSession(
            lambda e: None, cwd=".", session_id="s", broker=None, instructions_mode="replace"
        )


# -- deferred_tools: the launch refusals and the verified start ------------------------------


class XdFakeRpcClient(FakeRpcClient):
    """A ``FakeRpcClient`` that answers the two raw requests ``deferred_tools`` makes at
    start. ``commands`` and ``state`` are what the fake omp reports."""

    commands = (
        {"name": "fast", "source": "builtin"},
        {"name": "annealage-xd-guard", "source": "extension"},
    )
    top_level = ("bash",)

    def request_raw(self, command_type, **payload):
        if command_type == "get_available_commands":
            return {"commands": list(type(self).commands)}
        if command_type == "get_state":
            return {
                "dumpTools": [{"name": name} for name in type(self).top_level],
            }
        raise AssertionError(command_type)


def _xd_spec():
    return ToolSpec(
        schema={"type": "object", "properties": {}, "required": []},
        description="a tool",
        handler=_read_handler,
        write=False,
    )


async def _deferred_session(table, client_class=XdFakeRpcClient):
    built = []

    def factory(**kwargs):
        client = client_class(**kwargs)
        built.append(client)
        return client

    recorder = EventRecorder()
    session = OmpSession(
        recorder,
        cwd="/proj/root",
        session_id="xd-sess",
        broker=None,
        tool_table=table,
        client_factory=factory,
        base_url="http://127.0.0.1:11434/v1",
        deferred_tools=True,
    )
    await session.start()
    return session, built, recorder


def _error_text(recorder):
    return " ".join(e.stderr for e in recorder.all if isinstance(e, AgentError))


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ("report_issue", "resolve", "reject", "propose", "Resolve"))
async def test_a_tool_named_like_an_omp_device_cannot_be_deferred(name):
    session, built, recorder = await _deferred_session({name: _xd_spec(), "lookup": _xd_spec()})
    try:
        assert session.agent_status() == AGENT_UNAVAILABLE
        assert built == []
        assert "omp answers %s itself" % name in _error_text(recorder)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_two_tools_that_become_one_device_name_cannot_be_deferred():
    from annealage_ember import product

    renamed = omp_module.host_tool_name(product.current().mcp_server_name, "todo")
    session, built, recorder = await _deferred_session({"todo": _xd_spec(), renamed: _xd_spec()})
    try:
        assert session.agent_status() == AGENT_UNAVAILABLE
        assert built == []
        assert "are both the command %s once omp names them" % renamed in _error_text(recorder)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_deferred_session_with_the_tools_mounted_starts():
    session, built, _ = await _deferred_session({"lookup": _xd_spec()})
    try:
        assert session.agent_status() == AGENT_READY
        (client,) = built
        assert client.kwargs["tools"] == ("bash",)
        assert json.loads(client.kwargs["env"]["ANNEALAGE_XD_DEVICES"]) == ["lookup"]
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "expected"),
    (
        ({"commands": ({"name": "fast", "source": "builtin"},)}, "did not load the xd guard"),
        (
            # A .omp/commands/annealage-xd-guard.md in the working directory: the same name.
            {"commands": ({"name": "annealage-xd-guard", "source": "file"},)},
            "did not load the xd guard",
        ),
        ({"top_level": ("bash", "lookup")}, "tools.commands"),
        ({"top_level": ()}, "tools.commands"),
    ),
)
async def test_a_deferred_session_that_omp_did_not_set_up_as_asked_does_not_start(
    override, expected
):
    client_class = type("Misconfigured", (XdFakeRpcClient,), override)
    session, built, recorder = await _deferred_session({"lookup": _xd_spec()}, client_class)
    try:
        assert session.agent_status() == AGENT_UNAVAILABLE
        (client,) = built
        assert client.stopped
        assert expected in _error_text(recorder)
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_deferred_session_launches_omp_with_the_settings_it_needs_outranking_the_users():
    session, built, _ = await _deferred_session({"lookup": _xd_spec()})
    try:
        (client,) = built
        args = client.kwargs["extra_args"]
        overlay = Path(args[args.index("--config") + 1])
        assert json.loads(overlay.read_text()) == {
            "mcp": {"enableProjectConfig": False},
            "compaction": {
                "methodOrder": ["soft"],
                "experimentalContextManagement": False,
            },
            "tools": {"intentTracing": False, "commands": True, "commandDocs": "catalog"},
        }
        assert "--no-extensions" in args and "-e" in args
    finally:
        await session.close()
    assert not overlay.exists()


@pytest.mark.asyncio
async def test_a_deferred_session_does_not_take_a_new_tool_table():
    session, built, _ = await _deferred_session({"lookup": _xd_spec()})
    try:
        (client,) = built
        assert await session.set_tool_table({"lookup": _xd_spec(), "extra": _xd_spec()}) is False
        assert client.set_custom_tools_calls == []
        assert session._tool_table.keys() == {"lookup"}
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_a_tool_table_offered_before_a_deferred_session_starts_is_not_taken():
    recorder = EventRecorder()
    built = []

    def factory(**kwargs):
        client = XdFakeRpcClient(**kwargs)
        built.append(client)
        return client

    session = OmpSession(
        recorder,
        cwd="/proj/root",
        session_id="xd-sess",
        broker=None,
        tool_table={"lookup": _xd_spec()},
        client_factory=factory,
        base_url="http://127.0.0.1:11434/v1",
        deferred_tools=True,
    )
    try:
        assert await session.set_tool_table({"lookup": _xd_spec(), "extra": _xd_spec()}) is False
        await session.start()
        (client,) = built
        assert [t.name for t in client.custom_tools] == ["lookup"]
        assert json.loads(client.kwargs["env"]["ANNEALAGE_XD_DEVICES"]) == ["lookup"]
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("mode", "has_note"), (("replace", True), ("append", False)))
async def test_a_replaced_prompt_is_given_the_generic_xd_guidance_and_an_appended_one_is_not(
    mode, has_note
):
    """omp writes its own account of its tool commands into a prompt it builds; a replacement has none."""
    built = []

    def factory(**kwargs):
        client = XdFakeRpcClient(**kwargs)
        built.append(client)
        return client

    session = OmpSession(
        EventRecorder(),
        cwd="/proj/root",
        session_id="xd-sess",
        broker=None,
        tool_table={"lookup": _xd_spec()},
        client_factory=factory,
        base_url="http://127.0.0.1:11434/v1",
        deferred_tools=True,
        instructions="Be a reviewer.",
        instructions_mode=mode,
    )
    await session.start()
    try:
        (client,) = built
        if has_note:
            args = client.kwargs["extra_args"]
            text = Path(args[args.index("--system-prompt") + 1]).read_text()
            assert text == "Be a reviewer.\n\n" + omp_module.XD_REPLACE_NOTE
            # Generic: no tool name, so it is the same for every run.
            assert "lookup" not in omp_module.XD_REPLACE_NOTE
        else:
            assert client.kwargs["append_system_prompt"] == "Be a reviewer."
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# Product.session_tools, Product.omp_base_prompt, tools.intentTracing
# ---------------------------------------------------------------------------


class _RecordingTools:
    """The tool server's surface ``launch.build_session`` reads, recording the
    ``only`` it was asked for."""

    never_remembered = ()
    remote_instructions = "## Instructions from the fake MCP server\n\nUse lookup."

    def __init__(self):
        self.only_seen = []

    def host_tool_table(self, only=None):
        self.only_seen.append(None if only is None else frozenset(only))
        table = _tool_table()
        return table if only is None else {n: s for n, s in table.items() if n in only}


def _hook_launch(tmp_path, swap_product, backend="omp", **hooks):
    """``launch.build_session`` over a toy product carrying ``hooks``."""
    from toy_product import TOY

    swap_product(dataclasses.replace(TOY, **hooks))
    sid = sessions.create_session(tmp_path)
    tools = _RecordingTools()
    bus = SimpleNamespace(tools=tools, broker=None, url="http://127.0.0.1:8765/")
    session = launch.build_session(
        backend,
        EventRecorder(),
        bus=bus,
        serve_dir=tmp_path,
        session_id=sid,
        resumed=False,
        settings={
            "model": None,
            "effort": None,
            "omp_base_url": "http://127.0.0.1:11434/v1",
            "omp_api_key": None,
            "omp_compaction_threshold_tokens": 0,
            "omp_compaction_summary_model": None,
            "omp_compaction_cold_minutes": 15,
            "approval_timeout": 300,
            "permission_mode": "default",
        },
        mcp_host="127.0.0.1",
        mcp_port=8765,
        agent_token="agent-token",
    )
    return session, bus, tools


def test_a_product_with_no_session_tools_hook_gets_the_whole_table_and_no_scope(
    tmp_path, swap_product
):
    session, bus, tools = _hook_launch(tmp_path, swap_product)
    assert tools.only_seen == [None]
    assert bus.tool_scope is None
    assert set(session._tool_table) == {"get_view", "add_note"}
    assert session._instructions_mode == "append"


def test_session_tools_scopes_the_omp_table_and_sets_the_bus_scope(tmp_path, swap_product):
    calls = []

    def session_tools(bus, serve_dir):
        calls.append((bus, serve_dir))
        return ["get_view", "not_a_tool"]

    session, bus, tools = _hook_launch(tmp_path, swap_product, session_tools=session_tools)
    assert calls == [(bus, tmp_path)]
    assert tools.only_seen == [frozenset({"get_view", "not_a_tool"})]
    assert set(session._tool_table) == {"get_view"}
    assert bus.tool_scope("get_view") is True
    assert bus.tool_scope("add_note") is False


def test_session_tools_returning_none_means_everything(tmp_path, swap_product):
    session, bus, tools = _hook_launch(tmp_path, swap_product, session_tools=lambda b, d: None)
    assert tools.only_seen == [None]
    assert bus.tool_scope is None
    assert set(session._tool_table) == {"get_view", "add_note"}


def test_session_tools_is_omp_only_and_a_later_backend_clears_the_scope(tmp_path, swap_product):
    from toy_product import TOY

    def session_tools(bus, serve_dir):
        raise AssertionError("only an omp session takes a tool scope")

    swap_product(dataclasses.replace(TOY, session_tools=session_tools))
    sid = sessions.create_session(tmp_path)
    bus = SimpleNamespace(
        tools=SimpleNamespace(
            mcp_servers={},
            pre_allowed=(),
            never_remembered=(),
            remote_instructions=None,
            remotes=(),
        ),
        broker=None,
        url="http://127.0.0.1:8765/",
        tool_scope=lambda name: False,
    )
    swap_product(dataclasses.replace(TOY, session_tools=session_tools))
    launch.build_session(
        "claude",
        EventRecorder(),
        bus=bus,
        serve_dir=tmp_path,
        session_id=sid,
        resumed=False,
        settings={
            "model": None,
            "effort": None,
            "permission_mode": "default",
            "approval_timeout": 300,
        },
        mcp_host="127.0.0.1",
        mcp_port=8765,
        agent_token="agent-token",
    )
    assert bus.tool_scope is None


@pytest.mark.asyncio
async def test_omp_base_prompt_replaces_omps_prompt_with_the_rule_first(tmp_path, swap_product):
    from annealage_ember.product import OWNER_WORDING_RULE

    session, _bus, _tools = _hook_launch(
        tmp_path,
        swap_product,
        omp_base_prompt=lambda bus, serve_dir: "You are the short product prompt.",
        session_context=lambda bus, serve_dir: "The design under review is X.",
    )
    built = []

    def factory(**kwargs):
        built.append(FakeRpcClient(**kwargs))
        return built[-1]

    session._client_factory = factory
    await session.start()
    try:
        (client,) = built
        assert "append_system_prompt" not in client.kwargs
        args = client.kwargs["extra_args"]
        text = Path(args[args.index("--system-prompt") + 1]).read_text()
        assert text.startswith(
            "\n\n".join(
                (
                    OWNER_WORDING_RULE,
                    "You are the short product prompt.",
                    "The design under review is X.",
                )
            )
        )
        assert "Use lookup." in text  # the remote's instructions still follow
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_without_omp_base_prompt_the_addition_is_appended_to_omps_prompt(
    tmp_path, swap_product
):
    session, _bus, _tools = _hook_launch(
        tmp_path, swap_product, session_context=lambda bus, serve_dir: "The design is X."
    )
    built = []

    def factory(**kwargs):
        built.append(FakeRpcClient(**kwargs))
        return built[-1]

    session._client_factory = factory
    await session.start()
    try:
        (client,) = built
        assert "The design is X." in client.kwargs["append_system_prompt"]
        assert "--system-prompt" not in client.kwargs["extra_args"]
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_every_omp_run_turns_intent_tracing_off_through_the_overlay():
    assert omp_module._BASE_SETTINGS["tools"] == {"intentTracing": False}
    session, fake, _recorder, _broker = await _started_session()
    try:
        args = fake.kwargs["extra_args"]
        overlay = Path(args[args.index("--config") + 1])
        assert json.loads(overlay.read_text()) == {
            "mcp": {"enableProjectConfig": False},
            "compaction": {
                "methodOrder": ["soft"],
                "experimentalContextManagement": False,
            },
            "tools": {"intentTracing": False},
        }
    finally:
        await session.close()


def test_terminal_checkpoint_without_native_file_requires_never_used_session():
    session = SimpleNamespace(
        _client=SimpleNamespace(),
        session_file=None,
        _resume=None,
        _turn=0,
        _next_input_turn=0,
        _closing=False,
        _running=False,
        _input_queue=[],
        _profile_pending=None,
        _automation_attempt_id=None,
        _compact_task=None,
        _profile_task=None,
        _models_task=None,
        _turn_settle_task=None,
        _broker=None,
        _people_pending=lambda: False,  # noqa: E731
    )
    assert not OmpSession.checkpoint_ready(session)
    assert OmpSession.checkpoint_ready(session, terminal=True)
    session._next_input_turn = 1
    assert not OmpSession.checkpoint_ready(session, terminal=True)
    session._next_input_turn = 0
    session._resume = "/previous/conversation"
    assert not OmpSession.checkpoint_ready(session, terminal=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "cancelled", "refused", "wrong_file"])
async def test_strict_resume_never_starts_a_new_conversation_on_failure(tmp_path, failure):
    requested = tmp_path / "requested.jsonl"
    if failure != "missing":
        write_conversation(requested, "previous conversation\n")
    other = write_conversation(tmp_path / "other.jsonl", "unrelated conversation\n")
    clients = []

    class ResumeClient(FakeRpcClient):
        def switch_session(self, *, session_path, **kwargs):
            self.switch_calls.append(session_path)
            if failure == "refused":
                raise RpcCommandError("cannot open conversation")
            if failure == "cancelled":
                return SimpleNamespace(cancelled=True)
            self.session_file = str(other)
            return SimpleNamespace(cancelled=False)

    def factory(**kwargs):
        client = ResumeClient(**kwargs)
        clients.append(client)
        return client

    recorder = EventRecorder()
    session = OmpSession(
        recorder,
        cwd=str(tmp_path),
        session_id="strict",
        resume=str(requested),
        strict_resume=True,
        client_factory=factory,
    )
    try:
        await session.start()
        assert session.agent_status() == AGENT_UNAVAILABLE
        assert any(isinstance(event, AgentError) for event in recorder.all)
        assert not any(isinstance(event, SessionReset) for event in recorder.all)
        await session.submit_turn(_text("must not reach a fresh conversation"))
        assert clients[0].prompt_calls == []
        assert clients[0].switch_calls == ([] if failure == "missing" else [str(requested)])
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_strict_resume_after_tool_result_uses_restored_native_conversation(tmp_path):
    from annealage_ember.session.omp_session_file import restore_native_snapshot

    native = tmp_path / "omp" / "conversation.jsonl"
    write_conversation(native)
    clients = []

    class Transport(FakeRpcClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.session_file = str(native)
            self.session_id = "01a1bcff-23d0-721e-a922-e8707eae2c5e"
            self.opened_body = None

        def switch_session(self, *, session_path, **kwargs):
            self.opened_body = conversation_body(session_path)
            return super().switch_session(session_path=session_path, **kwargs)

    def factory(**kwargs):
        client = Transport(**kwargs)
        clients.append(client)
        return client

    def make_session(recorder, **kwargs):
        return OmpSession(
            recorder,
            cwd=str(tmp_path),
            session_id="native",
            session_dir=tmp_path / "omp",
            client_factory=factory,
            tool_table=_tool_table(),
            **kwargs,
        )

    first_events = EventRecorder()
    first = make_session(first_events)
    try:
        await first.start()
        await first.submit_turn(_text("look it up"))
        clients[0].push_tool_execution_start("call-1", "get_view", {"q": "bearing"})
        result = await _run_tool(clients[0], "get_view", "call-1", {"q": "bearing"})
        clients[0].push_tool_execution_end("call-1", "get_view", result)
        event = await _next_of(first_events, ToolResult)
        assert event.text == "read-ok:bearing"
        # The fake is only the RPC transport: model the native file omp wrote
        # after delivering the actual result, without parsing it in Ember.
        record = {
            "type": "message",
            "id": "result-1",
            "parentId": None,
            "message": {"role": "toolResult", "toolCallId": "call-1", "content": result["content"]},
        }
        with native.open("ab") as handle:
            handle.write((json.dumps(record) + "\n").encode())
        clients[0].push_agent_end()
        await _next_of(first_events, TurnEnd)
        await _until(first.checkpoint_ready)
        snapshot = await first.capture_native_snapshot()
    finally:
        await first.close()

    restored = tmp_path / "restored" / "conversation.jsonl"
    restore_native_snapshot(restored, snapshot.data, snapshot.sha256)
    events = EventRecorder()
    resumed = make_session(events, resume=str(restored), strict_resume=True)
    try:
        await resumed.start()
        assert resumed.agent_status() == AGENT_READY
        assert clients[1].switch_calls == [str(restored)]
        assert json.loads(clients[1].opened_body)["message"]["content"] == result["content"]
        assert not any(isinstance(event, SessionReset) for event in events.all)
        await resumed.submit_turn(_text("continue"))
        assert [call.message for call in clients[1].prompt_calls] == ["continue"]
    finally:
        await resumed.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["selected", "wrong_identity", "changed_path", "streaming"])
async def test_native_capture_uses_and_rechecks_omps_reported_state(tmp_path, case):
    selected = write_conversation(tmp_path / "selected.jsonl", '{"type":"selected"}\n')
    stale = write_conversation(tmp_path / "stale.jsonl", '{"type":"stale"}\n')
    session, fake, _, _ = await _started_session()
    try:
        if session._models_task is not None:
            await session._models_task
        session.session_file = str(stale)
        fake.session_file = str(selected)
        fake.session_id = "01a1bcff-23d0-721e-a922-e8707eae2c5e"
        if case == "wrong_identity":
            fake.session_id = "another-conversation"
        if case == "streaming":
            original_state = fake.get_state

            def streaming_state():
                state = original_state()
                state.is_streaming = True
                return state

            fake.get_state = streaming_state
        elif case == "changed_path":
            original_state = fake.get_state
            calls = 0

            def changing_state():
                nonlocal calls
                calls += 1
                state = original_state()
                if calls > 1:
                    state.session_file = str(stale)
                return state

            fake.get_state = changing_state
        if case == "selected":
            snapshot = await session.capture_native_snapshot()
            assert snapshot.data == selected.read_bytes()
            assert snapshot.data != stale.read_bytes()
        else:
            with pytest.raises(RuntimeError):
                await session.capture_native_snapshot()
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["reported_identity", "file_identity"])
async def test_strict_resume_rejects_a_different_native_identity(tmp_path, mismatch):
    conversation = write_conversation(tmp_path / "saved.jsonl")
    clients = []

    class IdentityClient(FakeRpcClient):
        def switch_session(self, *, session_path, **kwargs):
            result = super().switch_session(session_path=session_path, **kwargs)
            self.session_id = "different-id"
            return result

    def factory(**kwargs):
        client = IdentityClient(**kwargs)
        clients.append(client)
        return client

    recorder = EventRecorder()
    session = OmpSession(
        recorder,
        cwd=str(tmp_path),
        session_id="strict",
        resume=str(conversation),
        strict_resume=True,
        client_factory=factory,
    )
    session.expected_native_session_id = (
        "different-id" if mismatch == "file_identity" else "01a1bcff-23d0-721e-a922-e8707eae2c5e"
    )
    try:
        await session.start()
        assert session.agent_status() == AGENT_UNAVAILABLE
        assert any(isinstance(event, AgentError) for event in recorder.all)
        assert not any(isinstance(event, SessionReset) for event in recorder.all)
        await session.submit_turn(_text("must not continue"))
        assert clients[0].prompt_calls == []
    finally:
        await session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["clean", "dirty", "stop_failed", "late_tool", "identity"])
async def test_native_checkpoint_publishes_only_after_clean_stop_and_drain(tmp_path, case):
    native = write_conversation(tmp_path / "native.jsonl")
    stale = write_conversation(tmp_path / "stale.jsonl", '{"type":"stale"}\n')
    session, fake, _, _ = await _started_session()
    try:
        if session._models_task is not None:
            await session._models_task
        session.session_file = str(stale)
        session.checkpoint_capture_native = True
        fake.session_file = str(native)
        fake.session_id = (
            "wrong-id" if case == "identity" else "01a1bcff-23d0-721e-a922-e8707eae2c5e"
        )
        stopped = []

        def checkpoint_stop(timeout):
            stopped.append(timeout)
            if case == "stop_failed":
                return False
            with native.open("ab") as handle:
                handle.write(b'{"type":"flushed-on-stop"}\n')
            if case == "late_tool":
                fake._pending_host_tool_calls = {"late": object()}
            return True

        fake.checkpoint_stop = checkpoint_stop
        if case == "dirty":
            fake._pending_host_tool_calls = {"pending": object()}
        result = await session.checkpoint_close()
        assert result is (case == "clean")
        if case == "clean":
            assert stopped
            assert session.checkpoint_snapshot.data == native.read_bytes()
            assert session.checkpoint_snapshot.data.endswith(b'{"type":"flushed-on-stop"}\n')
            assert session.checkpoint_snapshot.data != stale.read_bytes()
        else:
            assert session.checkpoint_snapshot is None
            assert bool(stopped) is (case != "dirty")
    finally:
        if session._client is not None:
            await session.close()


def test_error_view_says_when_a_provider_rate_limit_lifts():
    from annealage_ember.session.omp import _error_view

    view = _error_view(
        "429 {rate_limit_error: This request would exceed your account's rate limit.} "
        "request_id req_1 retry-after-ms=12245000"
    )
    assert view["fault_code"] == "provider_rate_limited"
    assert view["retry_after_ms"] == 12245000
    assert "3 h 24 min" in view["remediation"]


def test_error_view_leaves_other_errors_generic():
    from annealage_ember.session.omp import _error_view

    assert _error_view("503 overloaded") == {
        "remediation": "the model reported an error during this turn; "
        "the session otherwise remains ready"
    }
