"""Tests for ``headless.run_prompt`` through a real ``OmpSession``.

Permission is pinned here because the gate is the session's own host-tool path
asking the broker ``run_prompt`` built: a scripted session would only show the
test's own script calling a tool. The omp client is a fake (``FakeRpcClient``,
the seam ``tests/test_omp_session.py`` uses), so no ``omp`` binary is needed, but
``session/omp.py`` imports ``omp_rpc`` at the top, so this file needs that
package installed (it requires Python 3.11) and CI skips it where it is not.
The rest of ``run_prompt``'s tests, which need neither, are in
``tests/test_headless.py``.
"""

import asyncio
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_agent_sdk import tool
from omp_conversation import conversation_body, write_conversation
from test_headless import make_args, make_toolset

from annealage_ember import headless
from annealage_ember.headless import ToolSet, run_prompt
from annealage_ember.session import omp as omp_module
from annealage_ember.tools import Grading, ok

pytestmark = pytest.mark.asyncio


class FakeRpcClient:
    """The ``omp_rpc.RpcClient`` surface ``OmpSession`` uses. ``prompt`` starts
    ``script(client)`` on a thread of its own and returns, as omp does, so the
    script may call a host tool's ``execute`` (which blocks on the event loop,
    and so must not run on it) and may outlive the run."""

    instances = []
    script = None
    model_info = None
    start_error = None
    stderr_output = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.custom_tools = kwargs.get("custom_tools") or ()
        self.stopped = False
        self.stderr = type(self).stderr_output
        self.cost = 0.0
        self.tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        self._listeners = {}
        self._lock = threading.Lock()
        FakeRpcClient.instances.append(self)

    def start(self):
        if type(self).start_error is not None:
            raise type(self).start_error
        return self

    def stop(self):
        self.stopped = True

    def get_state(self):
        state = SimpleNamespace(session_id="s", session_file=None, context_usage=None)
        if type(self).model_info is not None:
            state.model = type(self).model_info
        return state

    def get_session_stats(self):
        return SimpleNamespace(cost=self.cost, tokens=SimpleNamespace(**self.tokens))

    def get_available_models(self):
        return ()

    def prompt(self, message, *, images=None, streaming_behavior=None):
        self.prompt_message = message
        self.thread = threading.Thread(target=type(self).script, args=(self,), daemon=True)
        self.thread.start()

    def abort(self):
        pass

    def set_custom_tools(self, tools):
        return ()

    def send_ui_confirmation(self, request_id, confirmed):
        pass

    def cancel_ui_request(self, request_id, *, timed_out=False):
        pass

    def __getattr__(self, name):
        if name.startswith("on_"):
            return lambda listener: self._listeners.__setitem__(name[3:], listener)
        raise AttributeError(name)

    # -- what a script does ----------------------------------------------------

    def say(self, text):
        self._listeners["message_update"](
            SimpleNamespace(assistant_message_event={"type": "text_delta", "delta": text})
        )

    def call(self, name, params, call_id):
        """One host-tool call as omp makes it; returns (result or None, error text)."""
        self._listeners["tool_execution_start"](
            SimpleNamespace(tool_call_id=call_id, tool_name=name, args=params)
        )
        tool_def = next(t for t in self.custom_tools if t.name == name)
        try:
            result = tool_def.execute(params, SimpleNamespace(tool_call_id=call_id))
            error = None
        except Exception as exc:
            result, error = {"content": [{"type": "text", "text": str(exc)}]}, str(exc)
        self._listeners["tool_execution_end"](
            SimpleNamespace(
                tool_call_id=call_id, tool_name=name, result=result, is_error=error is not None
            )
        )
        return result, error

    def end(self):
        self.cost = 0.0125
        self.tokens = {"input": 5, "output": 3, "cache_read": 0, "cache_write": 0}
        self._listeners["agent_end"](SimpleNamespace(is_terminal=True))


@pytest.fixture
def omp_client(monkeypatch):
    FakeRpcClient.instances = []
    FakeRpcClient.model_info = None
    FakeRpcClient.start_error = None
    FakeRpcClient.stderr_output = None
    monkeypatch.setattr(omp_module, "RpcClient", FakeRpcClient)
    return FakeRpcClient


async def test_omp_run_end_to_end_with_a_read_view_and_ungranted_write_tool(omp_client, tmp_path):
    saved = []
    refusals = []

    def script(client):
        client.say("checking")
        refusals.append(client.call("lookup", {"q": "x"}, "c1"))
        refusals.append(client.call("pan", {}, "c2"))
        refusals.append(client.call("save", {"v": "nope"}, "c3"))
        client.say(" done")
        client.end()

    omp_client.script = script
    result = await run_prompt(
        "do it",
        **make_args(tmp_path, tools=make_toolset(saved=saved), model="prov/model", system="ctx"),
    )

    # Read and view run unasked; the write-grade tool is refused with a reason the
    # model reads, and its handler never ran.
    assert refusals[0][1] is None and refusals[1][1] is None
    assert "unattended run" in refusals[2][1] and "save" in refusals[2][1]
    assert saved == []
    assert result.calls == (("lookup", True), ("pan", True), ("save", False))
    # What was said after the last tool result: the narration before is dropped.
    assert (result.text, result.stop_reason, result.error) == (" done", "unknown", None)
    assert result.cost_usd == pytest.approx(0.0125)
    assert result.tokens == {"input": 5, "output": 3, "cache_read": 0, "cache_write": 0}

    (client,) = omp_client.instances
    assert client.kwargs["model"] == "prov/model"
    assert client.kwargs["tools"] == ()
    args = client.kwargs["extra_args"]
    assert "--auto-approve" in args and "--no-extensions" in args and "-e" not in args
    assert "ctx" in client.kwargs["append_system_prompt"]
    # omp does not run in the caller's directory, so project config there is never read.
    assert Path(client.kwargs["cwd"]) != tmp_path
    assert client.stopped
    # The conversation file went under the run's own state, which is gone.
    assert not Path(client.kwargs["session_dir"]).exists()
    assert tmp_path not in Path(client.kwargs["session_dir"]).parents


async def test_thinking_is_passed_to_omp(omp_client, tmp_path):
    omp_client.script = lambda client: client.end()
    result = await run_prompt("do it", **make_args(tmp_path, thinking="high"))
    assert result.error is None
    (client,) = omp_client.instances
    args = client.kwargs["extra_args"]
    assert args[args.index("--thinking") + 1] == "high"


async def test_an_explicit_omp_session_dir_is_where_omp_keeps_the_conversation(
    omp_client, tmp_path
):
    usage = tmp_path / "usage"
    usage.mkdir()
    omp_client.script = lambda client: client.end()
    result = await run_prompt("do it", **make_args(tmp_path, omp_session_dir=str(usage)))
    assert result.error is None
    (client,) = omp_client.instances
    assert Path(client.kwargs["session_dir"]) == usage


@pytest.mark.parametrize("model_role", ("smol", "default", "slow"))
async def test_model_role_uses_omp_alias_and_reports_backend_model(
    omp_client, tmp_path, model_role
):
    omp_client.model_info = SimpleNamespace(provider="configured", id="actual-model")
    omp_client.script = lambda client: client.end()
    runtime = []

    result = await run_prompt(
        "do it",
        **make_args(tmp_path, model=None, model_role=model_role, on_runtime=runtime.append),
    )

    assert result.error is None
    (client,) = omp_client.instances
    assert client.kwargs["model"] == "@%s" % model_role
    (event,) = runtime
    assert (event.provider, event.model) == ("configured", "actual-model")
    assert (event.requested_role, event.resolved_role) == (model_role, model_role)
    assert event.provenance == "get_state"
    assert event.role_provenance == "omp_cli_model_role_alias"


@pytest.mark.parametrize(
    ("start_error", "stderr", "expected"),
    [
        (RuntimeError('Model "@smol" not found'), None, True),
        (RuntimeError("No models available"), "No models available", False),
        (RuntimeError('Model "@slow" not found'), None, False),
    ],
)
async def test_only_preflight_failure_for_the_requested_role_is_fallback_safe(
    omp_client, tmp_path, start_error, stderr, expected
):
    omp_client.start_error = start_error
    omp_client.stderr_output = stderr

    result = await run_prompt("do it", **make_args(tmp_path, model=None, model_role="smol"))

    assert result.role_resolution_error is expected
    assert result.calls == ()
    assert result.error


async def test_provider_affinity_and_cache_retention_reach_omp(omp_client, tmp_path, monkeypatch):
    monkeypatch.setenv("PI_CACHE_RETENTION", "short")
    events = []

    def script(client):
        _request(
            client,
            {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0},
            response_id="response-1",
        )
        client.end()

    omp_client.script = script
    result = await run_prompt(
        "do it",
        **make_args(
            tmp_path,
            provider_session_id="opaque-affinity-id",
            cache_retention="long",
            usage_sink=events.append,
        ),
    )

    assert result.error is None
    (client,) = omp_client.instances
    assert client.kwargs["provider_session_id"] == "opaque-affinity-id"
    assert client.kwargs["env"]["PI_CACHE_RETENTION"] == "long"
    assert events and events[0]["session_id"].startswith("headless-")
    assert events[0]["session_id"] != "opaque-affinity-id"
    assert os.environ["PI_CACHE_RETENTION"] == "short"


async def test_replace_mode_hands_omp_a_private_file_with_exactly_the_system_text(
    omp_client, tmp_path
):
    # Bigger than one argv string may be (MAX_ARG_STRLEN is 128 KiB on Linux).
    text = "stable review rules\n" + "x" * 200_000
    seen = {}

    def script(client):
        extra = client.kwargs["extra_args"]
        path = Path(extra[extra.index("--system-prompt") + 1])
        seen["path"] = path
        seen["text"] = path.read_text(encoding="utf-8")
        seen["file_mode"] = path.stat().st_mode & 0o777
        seen["dir_mode"] = path.parent.stat().st_mode & 0o777
        seen["argv"] = extra
        client.end()

    omp_client.script = script
    await run_prompt("do it", **make_args(tmp_path, system=text, system_mode="replace"))

    (client,) = omp_client.instances
    assert "append_system_prompt" not in client.kwargs
    # The file is the text itself: the model reads nothing else, and no path in it.
    assert seen["text"] == text
    assert str(seen["path"]) not in seen["text"]
    assert (seen["file_mode"], seen["dir_mode"]) == (0o600, 0o700)
    assert text not in seen["argv"]
    # Owned by the session: gone once the run has closed it.
    assert not seen["path"].parent.exists()
    # Nothing else about the run widened: no extensions, no built-in tools, same approval flag.
    assert "--no-extensions" in seen["argv"] and "--auto-approve" in seen["argv"]
    assert client.kwargs["tools"] == ()


async def test_default_cache_retention_leaves_child_override_unset(
    omp_client, tmp_path, monkeypatch
):
    monkeypatch.setenv("PI_CACHE_RETENTION", "short")
    omp_client.script = lambda client: client.end()
    await run_prompt("do it", **make_args(tmp_path))

    (client,) = omp_client.instances
    assert "PI_CACHE_RETENTION" not in client.kwargs["env"]


async def test_a_granted_write_tool_runs_and_nothing_is_remembered(omp_client, tmp_path):
    saved = []
    outcome = []

    def script(client):
        outcome.append(client.call("save", {"v": "kept"}, "c1"))
        client.end()

    omp_client.script = script
    first = await run_prompt(
        "do it", **make_args(tmp_path, tools=make_toolset(grant=("save",), saved=saved))
    )
    assert saved == ["kept"] and outcome[0][1] is None
    assert first.calls == (("save", True),)

    # The next run, with no grant, is refused: the grant was for the first run.
    outcome.clear()
    second = await run_prompt("do it", **make_args(tmp_path, tools=make_toolset(saved=saved)))
    assert saved == ["kept"]
    assert second.calls == (("save", False),)

    # Nothing was written anywhere a grant could be remembered.
    assert not list(tmp_path.rglob("permissions.toml"))


async def test_omp_overrides_reach_the_session(omp_client, tmp_path):
    omp_client.script = lambda client: client.end()
    binary = tmp_path / "omp-bin"
    await run_prompt(
        "go",
        **make_args(tmp_path, omp_binary=str(binary), omp_agent_dir=str(tmp_path / "agent")),
    )

    (client,) = omp_client.instances
    assert client.kwargs["executable"] == str(binary)
    assert client.kwargs["env"]["PI_CODING_AGENT_DIR"] == str(tmp_path / "agent")


@pytest.mark.parametrize("threshold", [0, 350000])
async def test_headless_compaction_threshold_reaches_omp_overlay(omp_client, tmp_path, threshold):
    overlays = []

    def script(client):
        args = client.kwargs["extra_args"]
        overlays.append(json.loads(Path(args[args.index("--config") + 1]).read_text()))
        client.end()

    omp_client.script = script
    result = await run_prompt(
        "go", **make_args(tmp_path, omp_compaction_threshold_tokens=threshold)
    )
    assert result.error is None
    expected = {"methodOrder": ["soft"], "experimentalContextManagement": False}
    if threshold:
        expected.update(thresholdTokens=threshold, modelThresholdsEnabled=False)
    assert overlays[0]["compaction"] == expected


@pytest.mark.parametrize("threshold", [-1, True, 1.5, "350000", None])
async def test_headless_rejects_invalid_compaction_threshold(tmp_path, threshold):
    with pytest.raises(ValueError, match="omp_compaction_threshold_tokens"):
        await run_prompt("go", **make_args(tmp_path, omp_compaction_threshold_tokens=threshold))


async def test_run_prompt_omp_request_timeout_controls_the_rpc_ack_deadline(tmp_path):
    binary = tmp_path / "fake-omp-rpc"
    binary.write_text(
        "#!" + sys.executable + "\n"
        "import json\n"
        "import sys\n"
        "import time\n"
        "print(json.dumps({'type': 'ready'}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    request = json.loads(line)\n"
        "    command = request['type']\n"
        "    if command == 'prompt':\n"
        "        time.sleep(1.2)\n"
        "    data = {}\n"
        "    if command == 'set_host_tools':\n"
        "        data = {'toolNames': [tool['name'] for tool in request.get('tools', [])]}\n"
        "    elif command == 'get_state':\n"
        "        data = {'sessionId': 'timeout-test'}\n"
        "    elif command == 'get_session_stats':\n"
        "        data = {'sessionId': 'timeout-test', 'userMessages': 0, "
        "'assistantMessages': 0, 'toolCalls': 0, 'toolResults': 0, "
        "'totalMessages': 0, 'premiumRequests': 0.0, 'cost': 0.0, "
        "'tokens': {'input': 0, 'output': 0, 'cacheRead': 0, 'cacheWrite': 0, 'total': 0}}\n"
        "    elif command == 'get_available_models':\n"
        "        data = {'models': []}\n"
        "    print(json.dumps({'type': 'response', 'id': request['id'], "
        "'success': True, 'data': data}), flush=True)\n"
        "    if command == 'prompt':\n"
        "        print(json.dumps({'type': 'agent_end', 'isTerminal': True, "
        "'messages': []}), flush=True)\n",
        encoding="utf-8",
    )
    binary.chmod(0o755)

    rejected = await run_prompt(
        "go",
        **make_args(
            tmp_path,
            timeout=4,
            omp_binary=str(binary),
            omp_request_timeout=0.8,
        ),
    )
    assert rejected.stop_reason == "rejected"
    assert "Timed out waiting for response to prompt" in rejected.error

    accepted = await run_prompt(
        "go",
        **make_args(
            tmp_path,
            timeout=4,
            omp_binary=str(binary),
            omp_request_timeout=180,
        ),
    )
    assert accepted.stop_reason == "unknown"
    assert accepted.error is None

    defaulted = await run_prompt(
        "go",
        **make_args(tmp_path, timeout=4, omp_binary=str(binary)),
    )
    assert defaulted.stop_reason == "unknown"
    assert defaulted.error is None


async def test_a_tool_call_after_a_timeout_is_refused_and_a_running_one_is_cancelled(
    omp_client, tmp_path
):
    ran = []
    cancelled = threading.Event()
    outcome = {}

    @tool("slow", "a slow granted write", {})
    async def slow(args):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        ran.append("slow finished")
        return ok(text="slow")

    @tool("save", "save a value", {"v": str})
    async def save(args):
        ran.append(args["v"])
        return ok(text="saved")

    @tool("peek", "a read tool", {})
    async def peek(args):
        ran.append("peek")
        return ok(text="peeked")

    def script(client):
        # Blocks until the run ends and the handler is cancelled under it.
        outcome["slow"] = client.call("slow", {}, "c1")
        # Calls arriving after the run is over, from a thread still alive: a
        # granted write (the broker is shut down) and a read (no broker at all,
        # only the handler's own refusal).
        outcome["late"] = client.call("save", {"v": "late"}, "c2")
        outcome["late_read"] = client.call("peek", {}, "c3")

    omp_client.script = script
    tools = ToolSet(
        tools=[slow, save, peek],
        grading=Grading(read=("peek",), view=(), write=("slow", "save")),
        grant=("slow", "save"),
    )
    result = await run_prompt("go", **make_args(tmp_path, tools=tools, timeout=0.3))
    (client,) = omp_client.instances
    await asyncio.get_running_loop().run_in_executor(None, client.thread.join, 5)

    assert (result.stop_reason, result.error) == ("timeout", "timeout")
    assert cancelled.is_set()
    assert outcome["slow"][1] is not None
    assert "shutting down" in outcome["late"][1]
    assert "run has ended" in outcome["late_read"][1]
    assert ran == []


async def test_a_timeout_during_omp_start_does_not_wait_for_the_start(monkeypatch, tmp_path):
    release = threading.Event()

    class StuckStart(FakeRpcClient):
        def start(self):
            # omp not answering its ready signal; ending the process fails the call.
            if release.wait(20):
                raise RuntimeError("omp process stopped before ready")
            return self

        def stop(self):
            self.stopped = True
            release.set()

    FakeRpcClient.instances = []
    monkeypatch.setattr(omp_module, "RpcClient", StuckStart)
    began = time.monotonic()
    result = await run_prompt("go", **make_args(tmp_path, timeout=0.3))
    elapsed = time.monotonic() - began

    assert (result.stop_reason, result.error) == ("timeout", "timeout")
    assert elapsed < 5
    (client,) = FakeRpcClient.instances
    assert client.stopped


async def test_handler_cleanup_after_cancellation_finishes_before_run_prompt_returns(
    omp_client, tmp_path
):
    cleaned = []

    @tool("slow", "a slow granted write", {})
    async def slow(args):
        try:
            await asyncio.sleep(3600)
        finally:
            # Awaited cleanup: runs after the cancellation is delivered, and
            # touches the caller's state.
            await asyncio.sleep(0.2)
            cleaned.append("cleaned")

    omp_client.script = lambda client: client.call("slow", {}, "c1")
    tools = ToolSet(
        tools=[slow], grading=Grading(read=(), view=(), write=("slow",)), grant=("slow",)
    )
    result = await run_prompt("go", **make_args(tmp_path, tools=tools, timeout=0.3))

    assert result.error == "timeout"
    # Already done when run_prompt returned, not on a later loop iteration.
    assert cleaned == ["cleaned"]


async def test_a_handler_that_will_not_stop_is_abandoned_after_the_drain(
    omp_client, monkeypatch, tmp_path
):
    monkeypatch.setattr(headless, "_DRAIN_TIMEOUT", 0.2)

    release = asyncio.Event()

    @tool("stubborn", "ignores cancellation until released", {})
    async def stubborn(args):
        while not release.is_set():
            try:
                await asyncio.wait_for(release.wait(), 3600)
            except asyncio.CancelledError:
                pass

    omp_client.script = lambda client: client.call("stubborn", {}, "c1")
    tools = ToolSet(
        tools=[stubborn],
        grading=Grading(read=(), view=(), write=("stubborn",)),
        grant=("stubborn",),
    )
    began = time.monotonic()
    result = await run_prompt("go", **make_args(tmp_path, tools=tools, timeout=0.3))

    release.set()
    assert result.error == "timeout"
    assert time.monotonic() - began < 3


# --- usage_sink: per-request usage events ---------------------------------------------


def _request(client, usage, response_id=None):
    message = {"role": "assistant", "provider": "titan", "model": "qwen3-27b", "usage": usage}
    if response_id is not None:
        message["responseId"] = response_id
    client._listeners["message_end"](SimpleNamespace(message=message))


async def test_every_provider_request_of_a_run_reaches_the_usage_sink_before_it_returns(
    omp_client, tmp_path
):
    events = []

    def script(client):
        _request(client, {"input": 900, "output": 40, "cacheRead": 0, "cacheWrite": 120}, "resp-a")
        client.call("lookup", {"q": "x"}, "c1")
        _request(client, {"input": 30, "output": 75, "cacheRead": 1020, "cacheWrite": 0})
        client.end()

    omp_client.script = script
    result = await run_prompt("go", **make_args(tmp_path, usage_sink=events.append))

    # Delivered already: nothing is awaited between the return and this check.
    assert result.error is None
    assert [
        (
            event["tokens_input"],
            event["tokens_output"],
            event["tokens_cache_read"],
            event["tokens_cache_write"],
        )
        for event in events
    ] == [(900, 40, 0, 120), (30, 75, 1020, 0)]
    assert events[0]["provider_request_id"] == "resp-a"
    assert events[1]["provider_request_id"] is None


async def test_terminal_assistant_error_message_reaches_headless_result(omp_client, tmp_path):
    usage = []

    def script(client):
        client._listeners["message_end"](
            SimpleNamespace(
                message={
                    "role": "assistant",
                    "errorMessage": "Codex error event: Invalid schema for function create_footprint",
                    "usage": {
                        "input": 5,
                        "output": 0,
                        "cost": {"total": 0.001},
                    },
                }
            )
        )
        client.end()

    omp_client.script = script
    result = await run_prompt("go", **make_args(tmp_path, usage_sink=usage.append))

    assert result.error == "Codex error event: Invalid schema for function create_footprint"
    assert result.stop_reason == "unknown"
    assert [(event["tokens_input"], event["cost_usd"]) for event in usage] == [(5, 0.001)]


_STALL = "OpenAI completions stream timed out while waiting for the first event"


def _failed_request(client, error):
    client._listeners["message_update"](
        SimpleNamespace(
            assistant_message_event={
                "type": "error",
                "reason": "error",
                "error": {"errorMessage": error},
            }
        )
    )
    client._listeners["message_end"](
        SimpleNamespace(message={"role": "assistant", "stopReason": "error", "errorMessage": error})
    )
    client._listeners["agent_end"](SimpleNamespace(is_terminal=False))
    client._listeners["auto_retry_start"](
        SimpleNamespace(attempt=1, max_attempts=10, delay_ms=1, error_message=error)
    )


async def test_an_error_omp_retried_and_recovered_from_is_not_the_run_s_error(omp_client, tmp_path):
    def script(client):
        _failed_request(client, _STALL)
        client.say("done")
        client._listeners["message_end"](
            SimpleNamespace(message={"role": "assistant", "stopReason": "stop"})
        )
        client._listeners["auto_retry_end"](
            SimpleNamespace(success=True, attempt=1, final_error=None)
        )
        client.end()

    omp_client.script = script
    activity = []
    result = await run_prompt("go", **make_args(tmp_path, on_activity=activity.append))

    assert [r for r in activity if r["kind"] == "retrying"] == [
        {"kind": "retrying", "state": "waiting", "attempt": 1, "max_attempts": 10, "delay_ms": 1},
        {"kind": "retrying", "state": "recovered"},
    ]
    assert result.error is None
    assert result.text == "done"
    assert result.stop_reason == "stop"


async def test_retries_omp_gave_up_on_are_the_run_s_error(omp_client, tmp_path):
    def script(client):
        _failed_request(client, _STALL)
        _failed_request(client, "502 bad gateway")
        client._listeners["auto_retry_end"](
            SimpleNamespace(success=False, attempt=2, final_error="502 bad gateway")
        )
        client.end()

    omp_client.script = script
    result = await run_prompt("go", **make_args(tmp_path))

    assert result.error == "502 bad gateway"


async def test_concurrent_runs_never_share_an_event_id(omp_client, tmp_path):
    events = []
    lock = threading.Lock()

    def sink(event):
        with lock:
            events.append(event)

    def script(client):
        _request(client, {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0})
        client.end()

    omp_client.script = script
    results = await asyncio.gather(
        *(run_prompt("go", **make_args(tmp_path, usage_sink=sink)) for _ in range(4))
    )

    assert [r.error for r in results] == [None] * 4
    ids = [e["event_id"] for e in events]
    assert len(ids) == 4 and len(set(ids)) == 4
    assert len({e["session_id"] for e in events}) == 4


async def test_a_usage_sink_that_raises_is_logged_and_never_fails_the_run(
    omp_client, tmp_path, capsys
):
    def sink(event):
        raise RuntimeError("meter down")

    def script(client):
        _request(client, {"input": 1, "output": 1, "cacheRead": 0, "cacheWrite": 0})
        client.say("fine")
        client.end()

    omp_client.script = script
    result = await run_prompt("go", **make_args(tmp_path, usage_sink=sink))

    assert (result.error, result.text, result.stop_reason) == (None, "fine", "unknown")
    assert "usage sink failed" in capsys.readouterr().err


async def test_builtin_tools_are_off_by_default_and_pass_only_the_named_ones_to_omp(
    omp_client, tmp_path
):
    omp_client.script = lambda client: client.end()

    await run_prompt("go", **make_args(tmp_path))
    await run_prompt("go", **make_args(tmp_path, builtin_tools=("web_search",)))

    plain, enabled = omp_client.instances
    assert plain.kwargs["tools"] == ()
    assert enabled.kwargs["tools"] == ("web_search",)


async def test_a_builtin_tool_call_is_reported_by_omp_s_name(omp_client, tmp_path):
    def script(client):
        client.say("looking")
        client._listeners["tool_execution_start"](
            SimpleNamespace(tool_call_id="b1", tool_name="web_search", args={"query": "x"})
        )
        client._listeners["tool_execution_end"](
            SimpleNamespace(
                tool_call_id="b1",
                tool_name="web_search",
                result={"content": [{"type": "text", "text": "hit"}]},
                is_error=False,
            )
        )
        client.say("found")
        client.end()

    omp_client.script = script
    result = await run_prompt("go", **make_args(tmp_path, builtin_tools=("web_search",)))

    assert result.calls == (("web_search", True),)
    assert result.text == "found"


class DurableRpcClient(FakeRpcClient):
    """Native persistence/switch seam, not an SDK-level replacement session."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.messages = []
        self.switches = []
        self.aborts = 0
        self.session_file = str(
            Path(kwargs["session_dir"]) / ("native-%s.jsonl" % len(self.instances))
        )
        provider, _, model_id = (kwargs.get("model") or "prov/model").partition("/")
        self.model = SimpleNamespace(provider=provider, id=model_id)
        self.thinking_level = None
        self.model_selections = []
        self.thinking_selections = []
        self.prompt_runtimes = []

    def get_state(self):
        state = super().get_state()
        state.session_file = self.session_file
        state.model = self.model
        state.thinking_level = self.thinking_level
        return state

    def switch_session(self, *, session_path, **_model):
        self.switches.append(session_path)
        self.session_file = str(session_path)
        self.model = SimpleNamespace(provider="prov", id="model")
        self.thinking_level = "high"
        return SimpleNamespace(cancelled=False)

    def set_model(self, provider, model_id):
        self.model_selections.append((provider, model_id))
        self.model = SimpleNamespace(provider=provider, id=model_id)
        return self.model

    def set_thinking_level(self, level):
        self.thinking_selections.append(level)
        self.thinking_level = level

    def prompt(self, message, **kwargs):
        self.prompt_runtimes.append((self.model.provider, self.model.id, self.thinking_level))
        if not Path(self.session_file).exists():
            write_conversation(self.session_file)
        with open(self.session_file, "a", encoding="utf-8") as output:
            output.write(message + "\n")
        self.messages.append(message)
        return super().prompt(message, **kwargs)

    def abort(self):
        self.aborts += 1
        self.abort_message()

    def abort_message(
        self,
        *,
        stop_reason="aborted",
        reason="aborted",
        error="Interrupted by user",
        terminal=True,
    ):
        message = {
            "role": "assistant",
            "stopReason": stop_reason,
            "errorMessage": error,
            "provider": "anthropic",
            "model": "claude-sonnet-5-5",
        }
        self._listeners["message_update"](
            SimpleNamespace(
                assistant_message_event={
                    "type": "error",
                    "reason": reason,
                    "error": message,
                }
            )
        )
        self._listeners["message_end"](SimpleNamespace(message=message))
        if terminal:
            self.end()


async def test_native_timeout_recovery_uses_one_client_and_conversation(
    omp_client, monkeypatch, tmp_path
):
    monkeypatch.setattr(omp_module, "RpcClient", DurableRpcClient)
    contexts = []

    def script(client):
        if len(client.messages) == 1:
            client.secret = "original conversation"
            client.say("still working")
        else:
            assert client.secret == "original conversation"
            client.say("clear_path" if len(client.messages) == 2 else "finished")
            client._listeners["message_end"](
                SimpleNamespace(
                    message={
                        "role": "assistant",
                        "stopReason": "stop",
                        "usage": {"input": 5, "output": 3},
                    }
                )
            )
            client.end()

    omp_client.script = script
    result = await run_prompt(
        "original",
        **make_args(
            tmp_path,
            state_dir=tmp_path / "conversation",
            work_timeout=0.5,
            interrupt_timeout=5,
            max_timeout_recoveries=1,
            on_timeout=lambda context: contexts.append(context) or "diagnose",
            on_turn_result=lambda turn: "continue" if turn.text == "clear_path" else None,
        ),
    )
    (client,) = omp_client.instances
    assert client.messages == ["original", "diagnose", "continue"]
    assert client.aborts == 1 and client.switches == []
    assert contexts[0].interruption == "safe" and result.text == "finished"
    assert result.error is None and Path(result.recovery.conversation_file).is_file()


async def test_native_explicit_resume_switches_before_new_input_and_keeps_usage_identity(
    omp_client, monkeypatch, tmp_path
):
    monkeypatch.setattr(omp_module, "RpcClient", DurableRpcClient)
    reports = []

    def script(client):
        client._listeners["message_end"](
            SimpleNamespace(
                message={
                    "role": "assistant",
                    "model": client.model.id,
                    "provider": client.model.provider,
                    "responseId": "possibly-repeated-id",
                    "usage": {"input": 5, "output": 3, "cost": {"total": 0.01}},
                }
            )
        )
        client.end()

    omp_client.script = script
    state_dir = tmp_path / "conversation"
    first = await run_prompt(
        "original",
        **make_args(
            tmp_path,
            state_dir=state_dir,
            usage_sink=reports.append,
        ),
    )
    second = await run_prompt(
        "explicit new turn",
        **make_args(
            tmp_path,
            state_dir=state_dir,
            resume=True,
            usage_sink=reports.append,
            model="openai-codex/gpt-6.1-sol",
            thinking="low",
        ),
    )
    original, resumed = omp_client.instances
    assert resumed.switches == [first.recovery.conversation_file]
    assert resumed.messages == ["explicit new turn"] and original.messages == ["original"]
    assert resumed.model_selections == [("openai-codex", "gpt-6.1-sol")]
    assert resumed.thinking_selections == ["low"]
    assert resumed.prompt_runtimes == [("openai-codex", "gpt-6.1-sol", "low")]
    assert first.recovery.session_id == second.recovery.session_id
    assert second.error is None
    assert [report["turn_index"] for report in reports] == [1, 2]
    assert len({report["session_id"] for report in reports}) == 1
    assert len({report["event_id"] for report in reports}) == 2


@pytest.mark.parametrize("failure", ("cancelled", "mismatched", "rpc_error"))
async def test_native_resume_failure_never_submits_into_fresh_conversation(
    omp_client, monkeypatch, tmp_path, failure
):
    monkeypatch.setattr(omp_module, "RpcClient", DurableRpcClient)
    omp_client.script = lambda client: client.end()
    state_dir = tmp_path / "conversation"
    first = await run_prompt("original", **make_args(tmp_path, state_dir=state_dir))

    def refuse(self, *, session_path, **_model):
        if failure == "rpc_error":
            raise RuntimeError("native switch failed")
        return SimpleNamespace(cancelled=failure == "cancelled")

    monkeypatch.setattr(DurableRpcClient, "switch_session", refuse)
    second = await run_prompt(
        "must not run",
        **make_args(
            tmp_path,
            state_dir=state_dir,
            resume=True,
        ),
    )
    assert second.error is not None
    assert omp_client.instances[-1].messages == []
    assert conversation_body(first.recovery.conversation_file) == "original\n"
    assert second.recovery.session_id == first.recovery.session_id


async def test_native_prompt_rpc_timeout_is_not_provider_work_timeout(
    omp_client, monkeypatch, tmp_path
):
    from omp_rpc.client import RpcTimeoutError

    def prompt(self, message, **kwargs):
        raise RpcTimeoutError("prompt acknowledgement expired")

    monkeypatch.setattr(FakeRpcClient, "prompt", prompt)
    contexts = []
    result = await run_prompt(
        "original",
        **make_args(
            tmp_path,
            on_timeout=lambda context: contexts.append(context) or "never retry",
            work_timeout=1,
            max_timeout_recoveries=2,
        ),
    )
    assert result.timeout_kind == "rpc_request_timeout"
    assert contexts[0].kind == "rpc_request_timeout" and contexts[0].rpc_operation == "prompt"
    assert result.error is not None and len(omp_client.instances) == 1


@pytest.mark.parametrize("ordering", ("native_terminal_first", "ack_first"))
async def test_owned_native_abort_errors_are_expected_only_after_acknowledgement(
    omp_client, monkeypatch, tmp_path, ordering
):
    monkeypatch.setattr(omp_module, "RpcClient", DurableRpcClient)
    contexts = []
    native_interrupt = omp_module.OmpSession.interrupt_for_timeout

    def abort(client):
        client.aborts += 1
        if ordering == "native_terminal_first":
            client.abort_message()

    async def interrupt(session):
        acknowledged = await native_interrupt(session)
        if ordering == "ack_first":
            session._client.abort_message()
        return acknowledged

    def script(client):
        if len(client.messages) > 1:
            client.say("original context retained")
            client.end()

    monkeypatch.setattr(DurableRpcClient, "abort", abort)
    monkeypatch.setattr(omp_module.OmpSession, "interrupt_for_timeout", interrupt)
    omp_client.script = script
    result = await run_prompt(
        "original",
        **make_args(
            tmp_path,
            state_dir=tmp_path / "conversation",
            work_timeout=0.5,
            interrupt_timeout=5,
            max_timeout_recoveries=1,
            on_timeout=lambda context: contexts.append(context) or "diagnose",
        ),
    )
    (client,) = omp_client.instances
    assert result.error is None and result.text == "original context retained"
    assert client.messages == ["original", "diagnose"] and client.aborts == 1
    assert contexts[0].interruption == "safe"


@pytest.mark.parametrize("failure", ("abort_rpc", "no_boundary", "provider_error", "unknown_shape"))
async def test_owned_abort_never_hides_failed_ack_missing_boundary_or_provider_error(
    omp_client, monkeypatch, tmp_path, failure
):
    from omp_rpc.client import RpcTimeoutError

    monkeypatch.setattr(omp_module, "RpcClient", DurableRpcClient)
    contexts = []
    omp_client.script = lambda client: None
    # The work deadline includes startup, so a short wall-clock timeout can
    # expire before the original prompt reaches the fake on a busy CI runner.
    # Inject the expiry only after submission has completed: this test is about
    # abort outcomes, not startup timeout behavior.
    submitted = asyncio.Event()
    native_submit = omp_module.OmpSession.submit_turn
    work_timeout = 41.0

    async def submit(session, *args, **kwargs):
        await native_submit(session, *args, **kwargs)
        submitted.set()

    async def expire_after_submission(
        settled, run, window, model_readiness=None, unknown_readiness_timeout=None
    ):
        assert window == work_timeout
        await submitted.wait()

    monkeypatch.setattr(omp_module.OmpSession, "submit_turn", submit)
    monkeypatch.setattr(headless, "_wait_while_active", expire_after_submission)

    def abort(client):
        client.aborts += 1
        client.abort_message(
            stop_reason="error"
            if failure == "provider_error"
            else (None if failure == "unknown_shape" else "aborted"),
            reason="error" if failure == "provider_error" else "aborted",
            error="Authentication failed" if failure == "provider_error" else "Interrupted by user",
            terminal=failure != "no_boundary",
        )
        if failure == "abort_rpc":
            raise RpcTimeoutError("abort acknowledgement expired")

    monkeypatch.setattr(DurableRpcClient, "abort", abort)
    result = await run_prompt(
        "original",
        **make_args(
            tmp_path,
            state_dir=tmp_path / "conversation",
            work_timeout=work_timeout,
            interrupt_timeout=1,
            max_timeout_recoveries=1,
            on_timeout=lambda context: contexts.append(context) or "must not submit",
        ),
    )
    (client,) = omp_client.instances
    assert result.error is not None and client.messages == ["original"]
    assert client.aborts == 1
    assert Path(result.recovery.conversation_file).is_file()
    if failure in ("provider_error", "unknown_shape"):
        assert contexts == [] and result.timeout_kind is None
    else:
        assert contexts[0].interruption == "unsafe" and result.timeout_kind == "work_interval"


async def test_native_abort_without_timeout_ownership_remains_an_error(
    omp_client, monkeypatch, tmp_path
):
    monkeypatch.setattr(omp_module, "RpcClient", DurableRpcClient)
    omp_client.script = lambda client: client.abort_message()
    contexts = []
    result = await run_prompt(
        "original",
        **make_args(
            tmp_path,
            on_timeout=lambda context: contexts.append(context) or "never retry",
            max_timeout_recoveries=1,
        ),
    )
    assert "Interrupted by user" in result.error
    assert result.timeout_kind is None and contexts == []
    assert len(omp_client.instances[0].messages) == 1
