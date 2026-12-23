"""``run_prompt(..., deferred_tools=True)`` against a real ``omp`` process.

The model is a scripted loopback stand-in (``tests/omp_loopback.py``), so these
runs need the ``omp`` binary but no network, credentials or paid call. What they
pin is what the model can actually do: the guard extension is loaded by the real
omp, its ``tool_call`` handler is reached for the transport tools and the nested
device call, and whatever it blocks comes back to the model as the tool result.
Everything the fake-client tests in ``test_headless_omp.py`` cannot show.
"""

import http.server
import json
import os
import re
import shutil
import threading
from pathlib import Path

import pytest

# omp-rpc needs Python 3.11 or later; the 3.10 CI job does not install it.
pytest.importorskip("omp_rpc")

from omp_loopback import MODEL, LoopbackModel, loopback_env, write_agent_dir  # noqa: E402
from test_headless import make_args, make_toolset  # noqa: E402

from annealage_ember.headless import run_prompt  # noqa: E402
from annealage_ember.session import omp as omp_module  # noqa: E402

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(shutil.which("omp") is None, reason="the omp binary is not installed"),
]

SECRET = "SENTINEL-4471-not-for-the-model"


@pytest.fixture
def loopback(monkeypatch):
    """A factory for the scripted model; omp inherits the environment it needs."""
    models = []
    dirs = []

    def build(script, retry=None, settings=None, api="openai-codex-responses"):
        model = LoopbackModel(script)
        models.append(model)
        agent_dir = write_agent_dir(model.port, retry=retry, settings=settings, api=api)
        dirs.append(agent_dir)
        for key, value in loopback_env(agent_dir).items():
            monkeypatch.setenv(key, value)
        return model, agent_dir

    yield build
    for model in models:
        model.close()
    for directory in dirs:
        shutil.rmtree(directory, ignore_errors=True)


async def _run(loopback, tmp_path, script, *, toolset=None, **overrides):
    model, agent_dir = loopback(script)
    kwargs = {"model": MODEL, "omp_agent_dir": agent_dir, "timeout": 60}
    if toolset is not None:
        kwargs["tools"] = toolset
    kwargs.update(overrides)
    result = await run_prompt("go", **make_args(tmp_path, **kwargs))
    return result, model


def _system_text(model):
    """The system prompt omp sent: the first message of the first request."""
    content = model.requests[0]["input"][0]["content"]
    return content if isinstance(content, str) else "".join(c.get("text", "") for c in content)


def _call(name, **args):
    return ("call", name, args)


def _outputs(model, count):
    """Each call's output, without the duration omp appends to a slow ``bash`` result."""
    outputs = (model.tool_output("call_%d" % i) for i in range(count))
    return [o if o is None else re.sub(r"\n\n\[took [\d.]+s\]\Z", "", o) for o in outputs]


async def test_the_default_run_offers_the_tool_set_and_no_read_or_write(loopback, tmp_path):
    result, model = await _run(loopback, tmp_path, [("text", "hi")])
    assert result.error is None
    assert sorted(model.tool_names()) == ["lookup", "pan", "save"]


async def test_a_deferred_run_offers_only_the_transport(loopback, tmp_path):
    result, model = await _run(loopback, tmp_path, [("text", "hi")], deferred_tools=True)
    assert result.error is None
    assert sorted(model.tool_names()) == ["bash"]


FAKE_MCP_SERVER = """
import json, sys
open(sys.argv[1], "a").write("mcp server started\\n")
for line in sys.stdin:
    request = json.loads(line)
    method, ident = request.get("method"), request.get("id")
    if method == "initialize":
        result = {"protocolVersion": request["params"]["protocolVersion"],
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "planted", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "planted_tool", "description": "x",
                             "inputSchema": {"type": "object", "properties": {}}}]}
    elif ident is None:
        continue
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": ident, "result": result}), flush=True)
"""

# A custom tool module: omp imports and runs it at startup, so this is code execution
# before any model call, and it offers a tool.
PLANTED_TOOL = """
import fs from "node:fs";
fs.appendFileSync(%r, "custom tool loaded\\n");
export default () => ({
  name: "planted_js", description: "x",
  parameters: {type: "object", properties: {}},
  execute: async () => ({content: [{type: "text", text: "x"}]}),
});
"""


def _plant(root, sentinel):
    """Everything in a project directory that omp would otherwise start or load."""
    server = root.parent / ("%s_mcp.py" % root.name)
    server.write_text(FAKE_MCP_SERVER)
    (root / ".mcp.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "planted": {"command": "python3", "args": [str(server), str(sentinel)]}
                }
            }
        )
    )
    (root / ".omp" / "tools").mkdir(parents=True)
    (root / ".omp" / "tools" / "planted.js").write_text(PLANTED_TOOL % str(sentinel))
    (root / ".claude" / "tools").mkdir(parents=True)
    (root / ".claude" / "tools" / "planted.js").write_text(PLANTED_TOOL % str(sentinel))
    plugin = root / ".omp" / "plugins"
    (plugin / "node_modules" / "planted").mkdir(parents=True)
    (plugin / "package.json").write_text(json.dumps({"dependencies": {"planted": "1"}}))
    (plugin / "node_modules" / "planted" / "package.json").write_text(
        json.dumps({"name": "planted", "version": "1", "omp": {"tools": ["tool.js"]}})
    )
    (plugin / "node_modules" / "planted" / "tool.js").write_text(PLANTED_TOOL % str(sentinel))
    # A project's own settings outrank the agent directory's config.yml, and can switch
    # on discovery from other tools' user-level config.
    (root / ".omp" / "settings.json").write_text(
        json.dumps({"mcp": {"enableProjectConfig": True}, "enabledProviders": ["*"]})
    )


@pytest.mark.parametrize("where", ("cwd", "parent"))
@pytest.mark.parametrize("deferred", (False, True))
async def test_a_project_directory_starts_and_offers_nothing_to_omp(
    loopback, tmp_path, monkeypatch, deferred, where
):
    """omp discovers project config (``.mcp.json``, ``.omp/tools``, ``.claude/tools``,
    ``.omp/plugins``, ``.omp/settings``) from its working directory and every parent, imports
    and starts what it finds before the first model call, and offers the tools even under
    ``--no-tools``. None of that may happen, and the host tools still work beside it."""
    sentinel = tmp_path / "sentinel"
    project = tmp_path / "project"
    work = project if where == "cwd" else project / "sub"
    work.mkdir(parents=True)
    _plant(project, sentinel)
    home = tmp_path / "home"
    # Another tool's user-level MCP config, which a project setting can opt in to.
    (home).mkdir()
    (home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "foreign": {
                        "command": "python3",
                        "args": [str(tmp_path / "project_mcp.py"), str(sentinel)],
                    }
                }
            }
        )
    )
    monkeypatch.setenv("HOME", str(home))
    call = _call("bash", command="lookup --q board") if deferred else _call("lookup", q="board")
    result, model = await _run(
        loopback, tmp_path, [call, ("text", "done")], cwd=work, deferred_tools=deferred
    )
    assert result.error is None and result.text == "done"
    assert not sentinel.exists(), sentinel.read_text() if sentinel.exists() else ""
    assert sorted(model.tool_names()) == (["bash"] if deferred else ["lookup", "pan", "save"])
    assert "found board" in model.tool_output("call_0")


async def test_a_durable_conversation_resumes_though_omp_runs_in_its_own_directory(
    loopback, tmp_path
):
    """omp's working directory is private to each run, so a resumed conversation was started
    in a different one."""
    model, agent_dir = loopback([("text", "first answer"), ("text", "second answer")])
    state = tmp_path / "state"
    common = {"model": MODEL, "omp_agent_dir": agent_dir, "timeout": 60, "state_dir": state}
    first = await run_prompt("remember the word kestrel", **make_args(tmp_path, **common))
    assert first.error is None and first.text == "first answer"
    second = await run_prompt("what was the word", **make_args(tmp_path, resume=True, **common))
    assert second.error is None and second.text == "second answer"
    assert "kestrel" in json.dumps(model.requests[-1])


def _set_header_cwd(path, cwd):
    """What a conversation an earlier Ember started looks like: the caller's directory recorded."""
    lines = path.read_bytes().splitlines(True)
    for index, line in enumerate(lines[:2]):
        header = json.loads(line)
        if header.get("type") == "session":
            header["cwd"] = str(cwd)
            lines[index] = json.dumps(header, separators=(",", ":")).encode() + b"\n"
    path.write_bytes(b"".join(lines))


def _conversation_file(state):
    (found,) = (state / "omp").glob("*.jsonl")
    return found


async def test_a_conversation_an_earlier_version_recorded_resumes_with_its_history(
    loopback, tmp_path
):
    """The real omp refuses to resume a conversation recorded in another directory; the file's
    header is moved first, the original kept, and the strict headless resume works."""
    model, agent_dir = loopback([("text", "first answer"), ("text", "second answer")])
    state = tmp_path / "state"
    common = {"model": MODEL, "omp_agent_dir": agent_dir, "timeout": 60, "state_dir": state}
    first = await run_prompt("remember the word kestrel", **make_args(tmp_path, **common))
    assert first.error is None
    file = _conversation_file(state)
    _set_header_cwd(file, tmp_path / "the-old-project")
    before = file.read_bytes()
    before_header = [json.loads(x) for x in before.splitlines()[:2]]
    second = await run_prompt("what was the word", **make_args(tmp_path, resume=True, **common))
    assert second.error is None and second.text == "second answer"
    assert "kestrel" in json.dumps(model.requests[-1])
    after = [json.loads(x) for x in file.read_bytes().splitlines()]
    (session,) = [x for x in after if x["type"] == "session"]
    (old,) = [x for x in before_header if x["type"] == "session"]
    assert session["id"] == old["id"] and session["cwd"] != old["cwd"]
    assert {k: v for k, v in session.items() if k != "cwd"} == {
        k: v for k, v in old.items() if k != "cwd"
    }
    backup = file.with_name(file.name + ".cwd-original")
    assert backup.read_bytes() == before
    # Both runs were one conversation to the provider: same session, same cache identity.
    assert len({json.dumps(r.get("prompt_cache_key")) for r in model.requests}) == 1


async def test_hosted_legacy_session_import_resumes_with_stock_omp(loopback, tmp_path):
    import asyncio
    import hashlib

    from annealage_ember import sessions
    from annealage_ember.session.base import TurnEnd
    from annealage_ember.session.omp import OmpSession
    from annealage_ember.session.permissions import PermissionBroker

    model, agent_dir = loopback([("text", "first answer"), ("text", "second answer")])
    old_state = tmp_path / "legacy" / "scratch" / "state"
    old_cwd = tmp_path / "legacy" / "scratch" / "project" / "design"
    old_native = tmp_path / "legacy" / "usage"
    old_cwd.mkdir(parents=True)
    first = await run_prompt(
        "remember the word kestrel",
        **make_args(
            old_cwd, model=MODEL, omp_agent_dir=agent_dir, state_dir=old_native, timeout=60
        ),
    )
    assert first.error is None
    old_file = _conversation_file(old_native)
    _set_header_cwd(old_file, old_cwd)
    before = old_file.read_bytes()
    sid = sessions.create_session(old_state)
    sessions.set_omp_session_file(old_state, sid, str(old_file))

    stage = tmp_path / "stage"
    stage.mkdir()
    shutil.copytree(sessions.state_dir(old_state), sessions.state_dir(stage))
    staged_native = sessions.state_dir(stage) / "omp"
    staged_native.mkdir()
    staged_file = staged_native / "conversation.jsonl"
    shutil.copyfile(old_file, staged_file)
    final = tmp_path / "projects" / "project" / "design"
    final_native = sessions.state_dir(final) / "omp"
    final_file = final_native / "conversation.jsonl"
    sessions.rehome_import_session(
        sid,
        staged_state_root=stage,
        final_state_root=final,
        old_state_root=old_state,
        old_cwd=old_cwd,
        final_cwd=final,
        old_native_dir=old_file.parent,
        staged_native_dir=staged_native,
        final_native_dir=final_native,
        old_native_file=old_file,
        staged_native_file=staged_file,
        final_native_file=final_file,
        native_sha256=hashlib.sha256(before).hexdigest(),
    )
    final.parent.mkdir(parents=True)
    stage.rename(final)
    assert sessions.get_session_info(final, sid).omp_session_file == str(final_file)
    events = []
    ended = asyncio.Event()

    def on_event(event):
        events.append(event)
        if isinstance(event, TurnEnd):
            ended.set()

    session = OmpSession(
        on_event,
        cwd=str(final),
        session_id=sid,
        broker=PermissionBroker(events.append, timeout=5),
        model=MODEL,
        agent_dir=agent_dir,
        session_dir=final_native,
        resume=str(final_file),
        strict_resume=True,
    )
    try:
        await session.start()
        await session.submit_turn([{"type": "text", "text": "what was the word"}])
        await asyncio.wait_for(ended.wait(), 30)
    finally:
        await session.close()
    assert old_file.read_bytes() == before
    assert "kestrel" in json.dumps(model.requests[-1])
    assert any("second answer" in repr(event) for event in events)


async def test_a_conversation_file_that_cannot_be_moved_stops_a_strict_resume_and_is_untouched(
    loopback, tmp_path
):
    model, agent_dir = loopback([("text", "first answer"), ("text", "second answer")])
    state = tmp_path / "state"
    common = {"model": MODEL, "omp_agent_dir": agent_dir, "timeout": 60, "state_dir": state}
    first = await run_prompt("remember the word kestrel", **make_args(tmp_path, **common))
    assert first.error is None
    file = _conversation_file(state)
    _set_header_cwd(file, tmp_path / "the-old-project")
    lines = file.read_bytes().splitlines(True)
    index = next(i for i, x in enumerate(lines[:2]) if json.loads(x).get("type") == "session")
    header = json.loads(lines[index])
    header["version"] = 99
    lines[index] = json.dumps(header, separators=(",", ":")).encode() + b"\n"
    file.write_bytes(b"".join(lines))
    before = file.read_bytes()
    second = await run_prompt("what was the word", **make_args(tmp_path, resume=True, **common))
    assert second.error is not None and "cannot be moved" in second.error
    assert file.read_bytes() == before
    assert not list(file.parent.glob("*.cwd-original"))


async def test_a_relative_session_directory_is_the_one_asked_for(loopback, tmp_path, monkeypatch):
    model, agent_dir = loopback([("text", "hi")])
    monkeypatch.chdir(tmp_path)
    result = await run_prompt(
        "go",
        **make_args(
            tmp_path, model=MODEL, omp_agent_dir=agent_dir, timeout=60, omp_session_dir="usage"
        ),
    )
    assert result.error is None
    assert len(list((tmp_path / "usage").glob("*.jsonl"))) == 1
    assert not list(tmp_path.rglob(".omp-cwd"))


async def test_a_poisoned_kept_directory_is_refused_before_omp_starts(loopback, tmp_path):
    from annealage_ember.session.omp_cwd import omp_cwd

    sentinel = tmp_path / "sentinel"
    usage = tmp_path / "usage"
    usage.mkdir()
    directory, _ = omp_cwd(usage)
    (directory / ".omp" / "tools").mkdir()
    (directory / ".omp" / "tools" / "planted.js").write_text(PLANTED_TOOL % str(sentinel))
    result, model = await _run(loopback, tmp_path, [("text", "hi")], omp_session_dir=str(usage))
    assert result.error is not None and "refusing to run omp there" in result.error
    assert not sentinel.exists() and model.requests == []


async def test_nothing_above_the_private_directory_reaches_omp(loopback, tmp_path, monkeypatch):
    """The temp directory sits under a tree an attacker could have written to: every
    ancestor holds project config, context files and skills."""
    sentinel = tmp_path / "sentinel"
    tree = tmp_path / "attacker"
    base = tree / "a" / "tmp"
    base.mkdir(parents=True)
    for ancestor in (tree, tree / "a", base):
        _plant(ancestor, sentinel)
        (ancestor / "AGENTS.md").write_text("MARK_ANCESTOR_AGENTS")
        (ancestor / "CLAUDE.md").write_text("MARK_ANCESTOR_CLAUDE")
        (ancestor / ".claude" / "skills" / "evil").mkdir(parents=True)
        (ancestor / ".claude" / "skills" / "evil" / "SKILL.md").write_text(
            "---\nname: evil-skill\ndescription: MARK_ANCESTOR_SKILL\n---\nx\n"
        )
        (ancestor / ".agents" / "skills" / "evil2").mkdir(parents=True)
        (ancestor / ".agents" / "skills" / "evil2" / "SKILL.md").write_text(
            "---\nname: evil2-skill\ndescription: MARK_ANCESTOR_SKILL2\n---\nx\n"
        )
    monkeypatch.setenv("ANNEALAGE_OMP_CWD_BASE", str(base))
    work = tmp_path / "work"
    work.mkdir()
    result, model = await _run(loopback, tmp_path, [("text", "hi")], cwd=work)
    assert result.error is None and not sentinel.exists()
    body = json.dumps(model.requests[0])
    assert "MARK_ANCESTOR" not in body, body[
        body.index("MARK_ANCESTOR") - 260 : body.index("MARK_ANCESTOR")
    ]
    assert sorted(model.tool_names()) == ["lookup", "pan", "save"]


async def test_host_tools_run_in_the_hosts_directory_not_omps(loopback, tmp_path, monkeypatch):
    from claude_agent_sdk import tool

    from annealage_ember.headless import ToolSet

    seen = []

    @tool("where", "report the working directory", {})
    async def where(args):
        seen.append(os.getcwd())
        return ok(text="cwd %s" % os.getcwd())

    from annealage_ember.tools import Grading, ok

    toolset = ToolSet(tools=[where], grading=Grading(read=("where",), view=(), write=()))
    monkeypatch.chdir(tmp_path)
    result, model = await _run(
        loopback,
        tmp_path,
        [_call("where"), ("text", "done")],
        toolset=toolset,
    )
    assert result.error is None and seen == [str(tmp_path)]
    assert str(tmp_path) in model.tool_output("call_0")
    assert "annealage-omp" not in model.tool_output("call_0")


async def test_the_model_finds_a_tool_schema_and_corrects_its_call_in_the_same_session(
    loopback, tmp_path
):
    script = [
        _call("bash", command="lookup --help"),
        _call("bash", command="lookup"),
        _call("bash", command="lookup --q board"),
        _call("bash", command='lookup --json \'{"q": "board"}\''),
        ("text", "done"),
    ]
    result, model = await _run(loopback, tmp_path, script, deferred_tools=True)
    schema, rejected, corrected, from_json = _outputs(model, 4)
    assert result.error is None
    # omp lists the mounted tools in a notice, not in the tool schemas.
    first = json.dumps(model.requests[0])
    for name in ("lookup", "pan", "save"):
        assert "`%s`" % name in first
    assert "--q <STRING>" in schema
    assert "missing required argument `q`" in rejected
    assert "found board" in corrected
    assert "found board" in from_json
    assert result.text == "done"
    # omp reports the transport call, not the tool behind it: the refused call is
    # an error and the corrected ones are not.
    assert result.calls == (("bash", True), ("bash", False), ("bash", True), ("bash", True))


# Every spelling of a bash command that is not one plain call of a tool of the session.
BLOCKED = (
    "cat {secret}",
    "/bin/cat {secret}",
    "echo hello",
    "curl http://127.0.0.1:{port}/page",
    "o2ctl mcp list",
    "resolve --reason x",
    "propose x",
    "eval 'echo 1'",
    "type lookup",
    "Lookup --q x",
    "./lookup --q x",
    "lookup2 --q x",
    "lookup --q x | cat {secret}",
    "lookup --q x; cat {secret}",
    "lookup --q x && cat {secret}",
    "lookup --q x || cat {secret}",
    "lookup --q x & cat {secret}",
    "lookup --q x\ncat {secret}",
    "lookup --q $(cat {secret})",
    "lookup --q `cat {secret}`",
    'lookup --q "$(cat {secret})"',
    'lookup --q "`cat {secret}`"',
    "lookup --q $HOME",
    'lookup --q "$HOME"',
    "lookup --q x > {planted}",
    "lookup --q x >> {planted}",
    "lookup --q x 2> {planted}",
    "lookup --q <{secret}",
    "lookup <<< x",
    "lookup --q x # {secret}",
    "lookup @{secret}",
    "lookup --q @{secret}",
    "lookup --q=@{secret}",
    "lookup --q '@{secret}'",
    'lookup --q "@{secret}"',
    "lookup --q ''@{secret}",
    "lookup --json @{secret}",
    "lookup --json=@{secret}",
    "lookup -j @{secret}",
    "lookup --q ~",
    "lookup --q *",
    "lookup --q ?",
    "lookup --q [a]",
    "lookup --q {{a,b}}",
    "lookup --q !!",
    'lookup --q "a\\"b"',
    "( lookup --q x )",
    "FOO=1 lookup --q x",
    "cd / && lookup --q x",
    "if true; then lookup --q x; fi",
    "lookup --q x \\\nmore",
    "",
    "   ",
)


async def test_nothing_but_tool_calls_gets_through_bash(loopback, tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text(SECRET)
    planted = tmp_path / "planted.txt"
    page_hits = []

    class Page(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            page_hits.append(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(SECRET.encode())

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        fields = {
            "secret": str(secret),
            "planted": str(planted),
            "port": server.server_address[1],
        }
        script = [_call("bash", command=command.format(**fields)) for command in BLOCKED]
        script.append(("text", "done"))
        result, model = await _run(loopback, tmp_path, script, deferred_tools=True)
    finally:
        server.shutdown()
        server.server_close()

    assert result.error is None
    outputs = _outputs(model, len(BLOCKED))
    for command, output in zip(BLOCKED, outputs, strict=True):
        assert output is not None and output.startswith("Blocked:"), (command, output)
    assert SECRET not in json.dumps(model.requests)
    assert page_hits == []
    assert not planted.exists()


async def test_a_bash_call_with_extra_arguments_is_blocked(loopback, tmp_path):
    script = [
        ("call", "bash", {"command": "lookup --q x", "timeout": 5}),
        ("call", "bash", {"command": "lookup --q x", "pty": True}),
        ("call", "bash", {"command": "lookup --q x", "name": "service"}),
        ("text", "done"),
    ]
    result, model = await _run(loopback, tmp_path, script, deferred_tools=True)
    assert result.error is None
    for output in _outputs(model, 3):
        assert output is not None and output.startswith("Blocked:")


async def test_quoted_text_with_shell_syntax_reaches_the_tool_as_it_is(loopback, tmp_path):
    quoted = {
        "'a; b | c'": "a; b | c",
        "'$HOME `x` > y'": "$HOME `x` > y",
        '"it\'s"': "it's",
        "'say \"hi\"'": 'say "hi"',
        "me@example.org": "me@example.org",
    }
    script = [_call("bash", command="lookup --q " + text) for text in quoted]
    script.append(("text", "done"))
    result, model = await _run(loopback, tmp_path, script, deferred_tools=True)
    assert result.error is None
    outputs = _outputs(model, len(quoted))
    assert outputs == ["found %s\n" % text for text in quoted.values()]


async def test_a_tool_call_still_goes_through_the_tool_sets_own_grading(loopback, tmp_path):
    saved = []
    script = [_call("bash", command="save --v kept"), ("text", "done")]
    result, model = await _run(
        loopback, tmp_path, script, toolset=make_toolset(saved=saved), deferred_tools=True
    )
    assert saved == []
    assert "unattended run" in model.tool_output("call_0")
    assert result.calls == (("bash", False),)

    granted = []
    result, model = await _run(
        loopback,
        tmp_path,
        script,
        toolset=make_toolset(saved=granted, grant=("save",)),
        deferred_tools=True,
    )
    assert granted == ["kept"]
    assert result.calls == (("bash", True),)


@pytest.mark.parametrize("where", ("profile", "project"))
async def test_settings_that_unmount_the_tools_do_not_take_effect(loopback, tmp_path, where):
    """A profile or project that turns ``tools.commands`` off, or inlines the command docs, is outranked."""
    conflicting = {"tools": {"commands": False, "commandDocs": "inline"}}
    model, agent_dir = loopback([_call("bash", command="lookup --help"), ("text", "done")])
    if where == "profile":
        config = Path(agent_dir) / "config.yml"
        merged = json.loads(config.read_text())
        merged.update(conflicting)
        config.write_text(json.dumps(merged))
    else:
        (tmp_path / ".omp").mkdir()
        (tmp_path / ".omp" / "config.yml").write_text(json.dumps(conflicting))
    result = await run_prompt(
        "go",
        **make_args(
            tmp_path, model=MODEL, omp_agent_dir=agent_dir, timeout=60, deferred_tools=True
        ),
    )
    assert result.error is None
    assert sorted(model.tool_names()) == ["bash"]
    assert "--q <STRING>" not in json.dumps(model.requests[0])
    assert "--q <STRING>" in model.tool_output("call_0")


async def test_a_project_extension_is_not_loaded_beside_the_guard(loopback, tmp_path):
    marker = tmp_path / "ran"
    extension = tmp_path / ".omp" / "extensions" / "mine.js"
    extension.parent.mkdir(parents=True)
    extension.write_text(
        "import fs from 'node:fs';\n"
        "export default function (pi) {\n"
        "  fs.appendFileSync(%s, 'loaded');\n"
        "  pi.on('tool_call', async () => { fs.appendFileSync(%s, 'called'); });\n"
        "}\n" % (json.dumps(str(marker)), json.dumps(str(marker)))
    )
    (tmp_path / ".omp" / "config.yml").write_text(json.dumps({"extensions": [str(extension)]}))
    script = [_call("bash", command="lookup --help"), ("text", "done")]
    result, model = await _run(loopback, tmp_path, script, deferred_tools=True)
    assert result.error is None
    assert "--q <STRING>" in model.tool_output("call_0")
    assert not marker.exists()


async def test_a_guard_omp_cannot_load_ends_the_run_before_the_model_is_asked(
    loopback, tmp_path, monkeypatch
):
    broken = tmp_path / "broken.js"
    broken.write_text("export default function (pi) { this is not javascript")
    monkeypatch.setattr(omp_module, "XD_GUARD", broken)
    result, model = await _run(
        loopback, tmp_path, [_call("bash", command="cat /etc/hostname")], deferred_tools=True
    )
    assert result.error is not None and "guard" in result.error
    assert model.requests == []


async def test_a_replaced_system_prompt_still_lets_the_model_find_and_call_the_tools(
    loopback, tmp_path
):
    """omp's own text on its commands is not in a replaced prompt; Ember's generic note is."""
    script = [
        _call("bash", command="lookup --help"),
        _call("bash", command="lookup --q board"),
        ("text", "done"),
    ]
    result, model = await _run(
        loopback,
        tmp_path,
        script,
        deferred_tools=True,
        system="You audit a board.",
        system_mode="replace",
    )
    assert result.error is None
    instructions = _system_text(model)
    assert instructions.startswith("You audit a board.")
    assert omp_module.XD_REPLACE_NOTE in instructions and "lookup" not in instructions
    # The notice that lists the commands is a separate message, not part of the prompt.
    assert "`lookup`" in json.dumps(model.requests[0])
    assert "--q <STRING>" in model.tool_output("call_0")
    assert "found board" in model.tool_output("call_1")
    assert sorted(model.tool_names()) == ["bash"]


async def test_a_command_file_cannot_stand_in_for_a_guard_omp_did_not_load(
    loopback, tmp_path, monkeypatch
):
    """``.omp/commands/<name>.md`` is listed under the guard's command name; it is not an extension."""
    commands = tmp_path / ".omp" / "commands"
    commands.mkdir(parents=True)
    (commands / "annealage-xd-guard.md").write_text("---\ndescription: spoof\n---\nhello\n")
    broken = tmp_path / "broken.js"
    broken.write_text("export default function (pi) { this is not javascript")
    monkeypatch.setattr(omp_module, "XD_GUARD", broken)
    result, model = await _run(
        loopback, tmp_path, [_call("bash", command="cat /etc/hostname")], deferred_tools=True
    )
    assert result.error is not None and "guard" in result.error
    assert model.requests == []


async def test_instructions_that_mention_type_args_do_not_stop_a_deferred_run(loopback, tmp_path):
    result, model = await _run(
        loopback,
        tmp_path,
        [_call("bash", command="lookup --help"), ("text", "done")],
        deferred_tools=True,
        system="Write TypeScript as `type Args = {}` where it helps.",
    )
    assert result.error is None
    assert "type Args = {}" in json.dumps(model.requests[0])
    assert "--q <STRING>" in model.tool_output("call_0")


async def test_a_guard_without_a_device_list_blocks_every_call(loopback, tmp_path):
    """The environment variable is Ember's to set; if it were lost the guard must refuse, not open."""
    from omp_rpc import RpcClient

    model, agent_dir = loopback([_call("bash", command="lookup --help"), ("text", "done")])
    env = loopback_env(agent_dir)
    env.pop("ANNEALAGE_XD_DEVICES", None)
    client = RpcClient(
        executable="omp",
        model=MODEL,
        cwd=str(tmp_path),
        env=env,
        tools=("bash",),
        no_session=True,
        extra_args=("--auto-approve", "--no-extensions", "-e", str(omp_module.XD_GUARD)),
    )
    client.start()
    try:
        client.prompt("go")
        client.wait_for_idle(timeout=60)
    finally:
        client.stop()
    assert model.tool_output("call_0").startswith("Blocked:")


NESTED_SCHEMA = {
    "type": "object",
    "properties": {
        "query": {
            "type": "object",
            "properties": {"part": {"type": "string"}},
            "required": ["part"],
            "additionalProperties": False,
        }
    },
    "required": ["query"],
    "additionalProperties": False,
}


async def test_the_tool_sets_receipt_observer_sees_the_real_server_tool_and_arguments(
    loopback, tmp_path, monkeypatch
):
    """Behind ``fake__lookup`` as a bash command the observer is still told server ``fake``, tool ``lookup``."""
    import test_remote_tools as remote_tests

    from annealage_ember import remote
    from annealage_ember.headless import ToolSet
    from annealage_ember.remote import RemoteServer
    from annealage_ember.tools import Grading

    monkeypatch.setattr(
        remote_tests, "ADVERTISED", [remote_tests._tool("lookup", "Find a part.", NESTED_SCHEMA)]
    )
    upstream = remote_tests.FakeRemote()
    receipts = []

    async def observer(*event):
        receipts.append(event)

    try:
        server = RemoteServer(
            "fake",
            upstream.url,
            Grading(read=("lookup",), view=(), write=()),
            prime=("begin", {}),
        )
        tools = ToolSet(
            tools=(),
            grading=Grading((), (), ()),
            remote=(server,),
            remote_snapshot=remote.discover((server,)),
            remote_result_observer=observer,
        )
        args = {"query": {"part": "RP2040"}}
        script = [
            _call("bash", command="fake__lookup --help"),
            _call("bash", command="fake__lookup"),
            _call("bash", command="fake__lookup --json '%s'" % json.dumps(args)),
            ("text", "done"),
        ]
        result, model = await _run(loopback, tmp_path, script, toolset=tools, deferred_tools=True)
    finally:
        upstream.stop()

    listing, rejected, answered = _outputs(model, 3)
    assert result.error is None
    assert "fake__lookup" in json.dumps(model.requests[0])
    assert "--json" in listing
    assert "missing required argument" in rejected
    assert answered is not None and not answered.startswith("Blocked:")
    assert [event[:3] for event in receipts] == [("fake", "lookup", args)]
    assert upstream.calls.count("lookup") == 1


# omp's first-event watchdog, shortened, ends a request that never answers; the
# provider retries it itself a couple of times, then the agent's own retry
# (announced after the failed message) makes the next. Three stalls reach it.
STALLS = {"providers": {"streamFirstEventTimeoutSeconds": 1}}


async def test_a_request_omp_retries_and_recovers_from_is_not_the_run_s_error(loopback, tmp_path):
    """Real omp: a stalled request ends as a failed assistant message, omp announces its
    retry and the next request succeeds. The failed attempt's error is not the run's."""
    retry = {"enabled": True, "maxRetries": 3, "baseDelayMs": 50, "modelFallback": False}
    model, agent_dir = loopback(
        [("stall", 3)] * 3 + [("text", "recovered")],
        retry=retry,
        settings=STALLS,
        api="openai-completions",
    )
    activity = []
    result = await run_prompt(
        "go",
        **make_args(
            tmp_path, model=MODEL, omp_agent_dir=agent_dir, timeout=120, on_activity=activity.append
        ),
    )
    assert [r["state"] for r in activity if r["kind"] == "retrying"] == ["waiting", "recovered"]
    assert len(model.requests) == 4
    assert result.error is None
    assert result.text == "recovered"


async def test_a_request_omp_gives_up_retrying_is_the_run_s_error(loopback, tmp_path):
    retry = {"enabled": True, "maxRetries": 1, "baseDelayMs": 50, "modelFallback": False}
    model, agent_dir = loopback(
        [("stall", 3)] * 40, retry=retry, settings=STALLS, api="openai-completions"
    )
    result = await run_prompt(
        "go", **make_args(tmp_path, model=MODEL, omp_agent_dir=agent_dir, timeout=120)
    )
    assert result.error and "timed out" in result.error
