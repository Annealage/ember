# Annealage Ember

An embedded coding agent for tools that already have a browser view. Your product serves its own page (a 3D model, a schematic sheet, whatever it shows). This package puts a chat pane beside it, runs a coding agent behind that pane in the project directory, and gives the agent your product's tools under one permission model.

I split it out of [Annealage Mesh](https://github.com/Annealage/mesh) when Annealage Loom's schematic review needed the same thing. Both are built on it now: Mesh supplies a three.js viewer and its CAD tools, Loom a sheet viewer and its build and review tools, and everything agent-side is this package. It's a library for building a product like those, not something you run on its own.

## What a product gets

- **Three agent backends** behind one session interface: Claude through the [Claude Agent SDK](https://github.com/anthropics/claude-agent-sdk) (a base dependency), Codex through `openai-codex` (the `codex` extra), and [Oh My Pi](https://github.com/can1357/oh-my-pi) through `omp-rpc`, which works with every provider omp is configured for, local models included. What's installed is detected, and a scripted fake session is there for tests.
- **Permission cards by default.** Write-class actions normally reach the human as cards in the chat pane with the full input: Allow, Always allow (recorded for this project), or Deny with a reason that goes to the model verbatim. A request with nobody connected to answer it is denied rather than left hanging. Products can instead select automatic execution for included tools at backend construction.
- **Graded tools.** You declare each of your tools as read (changes nothing), view (changes only what's on screen) or write (leaves something behind). Read and view run without asking; write gets a card unless the backend selects automatic execution for included tools. A pause switch in the page refuses view and write while the human wants the view to hold still. An ungraded tool is refused at startup.
- **Remote MCP servers** beside your own tools: name a server on the network and grade its tools, and every backend reaches them through the same grades, pause switch and selected approval policy.
- **Workspace trust.** A served directory's `.claude/` settings and hooks, `.mcp.json`, or a git config or hook that names something executable can run commands before any prompt is sent. The package provides the gate that keeps agent mode off until the human has accepted exactly those contents, and your command line runs it (the example below does).
- **Secret and write-protected paths.** Tool calls reaching for credentials (`~/.ssh`, `~/.aws` and the like) are refused, and so are writes to files you name as only your own tools' to change.
- **A WebSocket event channel with paged history.** `/ws` streams numbered conversation events, including the human's messages. A newly opened chat renders the most recent complete exchange; scrolling upward loads one earlier exchange per page without moving the message being read, while new messages keep streaming independently. Reconnect catches up from the tab's last sequence without a history-page limit. The last 500 events stay in memory; agent mode also appends every event to the session's `events.jsonl`. A session-local turn/byte-offset index makes older pages seek directly to their range, read in a worker thread, with streamed text coalesced. Overlapping queued turns remain together rather than splitting a reply. History stops at the latest conversation reset, outstanding approvals remain actionable even outside the recent window, and transcript export still includes the full log. A plain rerun starts a new session.
- **The chat pane's front end**: plain ES modules and one small stylesheet served at `/agent/static/`, no build step. The stylesheet holds only what the agent interface needs to behave (the `[hidden]` rules, the log's scroll anchoring, the attachment chip's remove button). The pane's look and layout, and the settings window's, come from the Annealage theme in the style library (`theme.css`, linked after `agent.css`); a page without that theme gets unstyled content, with `[hidden]` still working.
- **Settings** in four layers (flag, project config, user settings, built-in default), shown in a settings window with where each value came from, plus a diagnostics block.
- **What the backend itself says.** Every agent error goes to the server's stderr (a service's journal) as well as the page, where the chat banner says only that the agent could not start (the backend's own words are for the log, not the page). The settings window's Agent log section lists the backend's own logs for the session (omp's process log, the Claude CLI's transcript, a Codex rollout, each one's stderr) with their paths and shows the end of any of them.
- **A review model** for comments the human pins on your view and callouts the agent pins back, anchored in your product's own coordinates, with the tools the agent uses to read and answer them.
- **A login link and two tokens.** The browser and the agent get separate per-run secrets, and the browser the run opens gets a single-use login link rather than a reusable one.
- Session persistence and resume, transcript export, image uploads, a per-project lock, and bind modes for loopback, a chosen address or your tailnet.

## Install

Python 3.10 or later (the omp backend needs 3.11).

### From PyPI

It isn't published yet. Once it is:

    pip install annealage-ember
    pip install 'annealage-ember[codex]'   # the Codex backend as well

The Claude Agent SDK is a base dependency and its wheel bundles the Claude Code CLI, so an install pulls about 90 MB. The omp backend's client isn't on PyPI, so it isn't an extra either. Install it from the commit this package was verified against:

    pip install "omp-rpc @ git+https://github.com/can1357/oh-my-pi.git@3d15822d37f008300c4512b7f279aa3894829b45#subdirectory=sdk/python/omp-rpc"

The `ask` tool needs an omp that sends `form` UI requests: upstream omp 19.6.0 or later, or a build that carries them (the omp-connected fork's 19.4.0 does). An older omp runs, with a warning in the server's stderr, but its `ask` is cancelled, because it takes `questions` where forms take `html`. The client commit above is the v19.8.10 release; `18eece43` is the first `omp-rpc` commit with `form` support.

Resident omp sessions are launched `--mode rpc-ui` with `--tools ask`, so the model can ask the product owner a form. Each call is one `form_request` event carrying the agent's HTML, and the page answers with a `form_answer` frame (`{request_id, data}` for the submitted values by control name, or `{request_id, cancelled: true}`). `form_resolved` ends it with one of `submitted`, `cancelled`, `timeout`, `omp_cancelled`, `shutdown` or `failed`. A form stays open while no page is connected and a reload brings it back; cancelling one aborts omp's turn, as omp does itself. Jobs (`runtime == "job"`) get no `ask`. `OmpSession(ask_forms=True)` is the switch.

On Linux the Claude backend's shell sandbox needs `bubblewrap` and `socat` (`apt install bubblewrap socat`). macOS has its sandbox built in.

### As a git submodule

This is how to use it before a release, or to pin a commit you've tested:

    git submodule add https://github.com/Annealage/ember vendor/annealage-ember

Then point uv at the submodule in your `pyproject.toml`:

```toml
[project]
dependencies = ["annealage-ember"]

[tool.uv.sources]
annealage-ember = { path = "vendor/annealage-ember", editable = true }
```

`uv sync` builds it from the submodule, with the version taken from the submodule's git tags. Editable matters here: uv doesn't rebuild a non-editable path dependency when only its source files change, so moving the submodule to a new commit would otherwise leave the old code installed. The code follows the submodule, but the installed version stays at the old number, and a raised version floor isn't enforced until you run `uv sync --reinstall-package annealage-ember`. Anyone cloning your project needs `git clone --recurse-submodules` (or `git submodule update --init` afterwards).

A path source is uv-only and never reaches published metadata, so a product you publish to an index has to depend on a release of this package instead.

### As a uv git source

Without a submodule, uv can fetch it straight from the repository:

```toml
[tool.uv.sources]
annealage-ember = { git = "https://github.com/Annealage/ember", branch = "main" }
```

Pin a `tag = "v..."` or `rev = "<commit>"` instead of `branch` once you depend on a particular version.

## A minimal product

Two files: a page and a Python module. The page is your product's view with the chat pane beside it:

```html
<!-- page.html -->
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Hello Agent</title>
<link rel="stylesheet" href="/agent/static/agent.css">
<script type="importmap">
{"imports": {"agent/": "/agent/static/"}}
</script>
</head>
<body>
<main id="view">
  <h1>Hello</h1>
  <p>Your product's own view goes here.</p>
</main>
<aside id="chat">
  <header><h1>Chat</h1><span id="agentStatus" class="agentstatus"></span></header>
  <div id="chatBanner" class="chatbanner" hidden>
    <span id="chatBannerText"></span>
    <button id="chatBannerClose" type="button" aria-label="Dismiss">&times;</button>
  </div>
  <div id="chatLog"></div>
  <div id="chatPending"></div>
  <div id="chatComposer">
    <div class="chatmodelrow">
      <label for="chatModelInput">Model</label>
      <input id="chatModelInput" type="text" placeholder="backend default">
    </div>
    <div id="chatAttachStrip" class="attachstrip" hidden></div>
    <div id="chatComposerRow">
      <input id="chatFileInput" type="file" accept="image/png,image/jpeg,image/webp" multiple hidden>
      <button id="chatAttachBtn" type="button" class="attachbtn">Attach</button>
      <textarea id="chatInput" rows="2" placeholder="Message the agent"></textarea>
      <div class="chatbtns">
        <button id="chatInterrupt" type="button">Interrupt</button>
        <button id="chatSend" type="button">Send</button>
      </div>
    </div>
  </div>
</aside>
<div id="toast"></div>
<div id="err"></div>
<script type="module">
import { initChat } from "agent/chat.js";
import { initWs } from "agent/ws.js";

let ws;
const chat = initChat({ send: (frame) => ws && ws.send(frame) });
ws = initWs({
  onHello: chat.handleHello,
  onAgentEvent: chat.handleEvent,
  onRefused: chat.handleRefused,
});
</script>
</body>
</html>
```

The module describes the product, gives the agent two tools (one read, one write), and does what a product's command line has to do before it serves anything:

```python
# hello.py
import argparse
import asyncio
import sys
import webbrowser
from pathlib import Path

from annealage_ember import app as agent_app
from annealage_ember import launch, lock, net, product, sessions, settings
from annealage_ember.http import Response
from annealage_ember.http.routes_login import LoginNonces
from annealage_ember.session import workspace_trust

PAGE = Path(__file__).with_name("page.html")


def build_tools(bus, serve_dir, session_id):
    # Called in agent mode only, so a viewer-only run never imports the SDK.
    from claude_agent_sdk import tool

    from annealage_ember.tools import Grading, ToolServer, ok

    @tool("list_files", "List the files in the project directory.", {})
    async def list_files(args):
        return ok(sorted(p.name for p in Path(serve_dir).iterdir() if p.is_file()))

    @tool("write_note", "Write NOTE.txt in the project directory.", {"text": str})
    async def write_note(args):
        (Path(serve_dir) / "NOTE.txt").write_text(args["text"], encoding="utf-8")
        return ok({"written": "NOTE.txt"})

    return ToolServer(
        [list_files, write_note],
        grading=Grading(read=("list_files",), view=(), write=("write_note",)),
        bus=bus,
        paused_message="Paused by the human; list_files still works.",
    )


HELLO = product.Product(
    name="hello",
    title="Hello",
    display_name="Hello Agent",
    distribution="hello-agent",
    module="hello",
    version="0.1.0",
    state_dirname=".hello",
    config_dirname="hello-agent",
    mcp_server_name="hello",
    viewer_only_command="python hello.py DIR --backend none",
    build_tools=build_tools,
    cli_command="python hello.py DIR",
    doctor_command="",
    codex_install_hint="pip install 'annealage-ember[codex]'",
)


def register_routes(app, allowed_origins):
    @app.get("/")
    async def page(req):
        return Response(PAGE.read_bytes(), headers={"Content-Type": "text/html; charset=utf-8"})


def main(argv=None):
    parser = argparse.ArgumentParser(prog="hello")
    parser.add_argument("dir", type=Path)
    parser.add_argument("--backend", choices=("claude", "codex", "omp", "none"), default="claude")
    parser.add_argument("--trust-project-config", action="store_true")
    args = parser.parse_args(argv)

    product.install(HELLO)
    serve_dir = args.dir.resolve()
    resolved = settings.resolve(serve_dir)
    bind = net.resolve_bind(resolved["host"])
    port = resolved["port"]
    token, agent_token = net.generate_token(), net.generate_token()
    login = LoginNonces()

    session_id = digest = held = None
    if args.backend != "none":
        if args.backend == "claude":
            from annealage_ember.session import sdk

            if sdk.missing_sandbox_dependencies():
                sys.exit("the agent's shell runs sandboxed: install " + sdk.SANDBOX_PACKAGES)
        # A .claude/, .mcp.json or executable git config here can run commands
        # before the first prompt: accept exactly what is there, or refuse.
        digest = workspace_trust.config_digest(serve_dir)
        if digest != workspace_trust.EMPTY_DIGEST:
            trust = workspace_trust.TrustStore()
            if args.trust_project_config:
                trust.accept(serve_dir, digest)
            elif not trust.accepted(serve_dir, digest):
                sys.exit(
                    workspace_trust.refusal_message(serve_dir, workspace_trust.present(serve_dir))
                )
        held = lock.acquire(sessions.state_dir(serve_dir), port)
        session_id = sessions.create_session(serve_dir)

    def build_session(on_event, *, bus):
        if session_id is None:
            return None  # viewer-only
        return launch.build_session(
            args.backend,
            on_event,
            bus=bus,
            serve_dir=serve_dir,
            session_id=session_id,
            resumed=False,
            settings=resolved,
            mcp_host=bind.address,
            mcp_port=port,
            agent_token=agent_token,
            trusted_config_digest=digest,
        )

    app = agent_app.create_app(
        serve_dir,
        page_html=PAGE,
        port=port,
        host=bind.address,
        token=token,
        agent_token=agent_token,
        session_id=session_id,
        build_session=build_session,
        register_routes=register_routes,
        settings=resolved,
        login=login,
    )

    async def on_ready():
        print(net.format_banner(bind, port, token), flush=True)
        if resolved["open_browser"]:
            url = net.login_url(bind, port, login.issue())
            await asyncio.get_running_loop().run_in_executor(None, webbrowser.open, url)

    try:
        asyncio.run(agent_app.serve(app, bind.address, port, on_ready=on_ready))
    except KeyboardInterrupt:
        pass
    finally:
        if held is not None:
            held.release()


if __name__ == "__main__":
    main()
```

Run it against a directory:

    python hello.py ./project

It prints a banner with a reusable `#t=` link and opens your browser on a single-use `#n=` login link (both below, under the security model). Ask the agent what's in the folder and it calls `list_files` without asking. Ask it to leave a note and `write_note` puts a card in the pane first. The agent's sessions, the lock, standing grants and project settings live in `./project/.hello/`. `--backend none` serves the page with no agent.

A real product adds what this leaves out: `-c` to resume the last session (`sessions.resolve_continue`, then `resumed=True`), choosing a backend from settings and `backends.detect()` rather than a flag, and its own routes, events and settings keys. Annealage Mesh's `cli.py` and `app.py` are the fuller worked example.

## The Product contract

A product describes itself with one `annealage_ember.product.Product`, installed once per process with `product.install()`. Generic code reads it back with `product.current()`, and `product.py`'s docstring documents every field. In brief:

- **Identity**:
  - `name`, `title`, `display_name`, `distribution`, `module` and `version`, used in refusals, banners, the `Server` header and diagnostics.
  - `state_dirname`, the per-project directory holding sessions, the lock, `permissions.toml` and the project `config.toml`.
  - `config_dirname`, the per-user directory holding `settings.toml` and the workspace trust store.
  - `mcp_server_name`, which every tool is namespaced under (`mcp__<name>__<tool>`).
  - `viewer_only_command`, which every refusal that stops agent mode offers as the way out.
- **Tools**: `build_tools(bus, serve_dir, session_id)` returns a `tools.ToolServer` over the product's `@tool` definitions and their `Grading`. The grade decides the pre-allowed list every backend gets, what the pause switch refuses and what reaches the permission broker. An optional `request_guard` on `ToolServer` implements `capture(tool_name, args)` and `validate(token, tool_name, args)` to deny an approval if its captured host authority is stale. `bus` is how a tool drives the page (`await bus.call(method, params)`, answered by the `dispatchCall(method, params)` function the page hands `initWs`), and it carries the product's review store as `bus.review_store` and the run's resolved settings as `bus.settings`.
- **Tool input contracts**: Ember derives Python type shorthand with Pydantic and publishes the resulting full object schema to every backend. Full schemas keep their constraints and local JSON-pointer references; Ember validates arguments offline before invoking the handler or remote proxy. Draft 2020-12 (the default) and draft-07 are supported. Unsupported keywords, formats, reference forms, dialects and invalid schemas are rejected rather than ignored; an optional remote with such a schema is unavailable. Remote references are never fetched. Inputs must be JSON values with finite numbers. `fail(message)` remains available; `fail(message, diagnostic={...})` sends bounded structural diagnostics in the existing text result with the native error flag. Diagnostic callers must not supply candidate values or arbitrary upstream data. A failed `anyOf` or `oneOf` is reported through the branch the input was aiming at when the schema makes that unambiguous. A branch is ruled out by a mismatched root type, a mismatched single-valued discriminator property (`const`, or a one-element `enum`) directly under the union, or a key its closed object schema does not declare. One surviving branch is reported through its own issues at their real locations; two to four are listed side by side as `alternative N requires ...` without ranking; any other outcome keeps the generic `anyOf` issue. Candidate values are never echoed, and detail that is dropped (more than sixteen issues in the chosen branch, the expansion depth of three, more than sixteen branches or more than four survivors) is counted in `truncated`. Identical issues (same location, code and message) are reported once.
- **Native validation boundary**: the Claude Agent SDK validates before Ember's wrapped handler and remains the decision point for those rejections. Ember attaches MCP 2 server middleware to replace a known tool's pre-handler failure text with the same bounded structural diagnostic, reconstructed using its already-compiled validator; if reconstruction fails or finds no issue, a fixed message is returned instead. Candidate values and upstream validator text are not echoed. Successful calls, handler failures and unknown-tool responses retain the SDK's behaviour. This uses the public but provisional `Server.middleware` hook: MCP minor updates can change its signature or semantics, so this boundary needs exercising when upgrading MCP. Remote error payloads are untrusted and are not echoed; protocol error codes are reported where available, and a dispatched operation's outcome is not assumed safe to retry.
- **Tool deadlines**: `viewers.ViewerTimeout` identifies an expired browser-reply wait, not an enqueue failure, a host job's deadline or cancellation. `ToolServer` gives browser guidance only for that exception. Ordinary `TimeoutError`/`asyncio.TimeoutError` reports an uncertain host/tool outcome and asks the caller to read state back before retrying, without blaming a human's page. An expired reply clears its pending call but does not disconnect the viewer.
- **Per-operation approvals**: `ToolServer(..., never_remembered=("export_pack",))` declares product tool names that must receive a fresh card every time, without changing their grade or moving approval into the handler. The server expands the bare names to each backend's broker names. The permission broker hides “always allow”, downgrades a submitted `allow_always` to one operation, and ignores older saved grants for these names. `request_guard` still binds each approval to its captured authority.
- **Remote MCP servers**: `ToolServer(..., remote=(RemoteServer(name, url, grading, prime=None, headers=None, excluded=()),))`, with `RemoteServer` from `annealage_ember.remote`, adds a streamable-HTTP MCP server the product wants its agent to reach. The package connects when the tool server is built, makes the optional `prime` call, lists the tools and proxies each one named by the remote's `Grading`, with the remote's own schema and description, graded, paused and failure-mapped like the product's own. `annotation_grading=True` adds tools carrying `read_only_hint=True` at read grade; missing or false annotations never make a tool read grade. `product_only` withholds names unless the product explicitly grades them, and `excluded` silently withholds tools. Each remote is a server namespace of its own: Claude sees `mcp__<name>__<tool>`, Codex gets a bridge of its own at `/mcp/<name>`, and omp host tools named `<name>__<tool>`. Unnamed listed tools are left out with a warning; unlisted graded tools are skipped with a warning, and a remote that can't be reached within 10 seconds is left out of the session. `remote.call(server, name, args, allowed_writes=..., timeout=...)` supports direct product calls: configure `read_tools` as the known read-only names, name each allowed code-side write explicitly, and put absolute denies in `denied`. The default call timeout is 60 seconds. The remote's `initialize` instructions are added to every backend's system prompt under a heading naming it. Each call opens its own connection, so the tool set is the one listed at startup. A remote named like the product's own server, or two with one name, is refused.
- **Remote read receipts**: optionally set `bus.remote_result_observer` to an async callback `(server_name: str, tool_name: str, args: dict, result: dict)`. Proxies await it immediately before delivering a successful read-grade result, including reconnected proxies and mapped specialist handlers. Writes, view-grade calls and failed calls do not notify it. Observer exceptions use the existing tool failure mapping and prevent successful delivery; Ember does not persist the arguments or result. With no observer, delivery is unchanged.
- **Remote result projection**: optionally set `bus.remote_result_projector` (a headless `ToolSet` takes `remote_result_projector=`) to an async callback `(server_name: str, tool_name: str, args: dict, raw: dict)` that returns replacement content for a successful read-grade call. `raw` is a copy of `{"content", "structured_content", "is_error"}`: the content Ember would have delivered, and the server's own `structuredContent`, which Ember otherwise reads only when there is no content. Return a list of 1 to 64 `{"type": "text", "text": str}` or `{"type": "image", "data": str, "mimeType": str}` blocks within 4 MiB, or `None` to keep the usual content. The projection runs before `remote_result_observer`, so the observer and the recorder see exactly what the model receives. Writes, view-grade calls and failed results never reach it. An exception, an invalid return or an ended run delivers nothing: the call fails with `remote result projection failed` and recorder stage `projection`, without the callback's own error text. Cancellation propagates. Tool discovery and schemas are untouched, and with no projector delivery is unchanged.
- **Call recording**: pass `call_recorder=record` to `ToolServer` or a headless `ToolSet` to join an existing journal. `record(event)` is synchronous and best-effort; its exceptions never change the call. One terminal dictionary is emitted for each call reaching a wrapped local or remote handler, the SDK's pre-handler middleware, or Ember's Claude, omp or Codex permission broker boundary when it refuses a call. Allowed permission requests are not recorded twice. `server` and `tool` identify the declared interface (`<unknown>` for an unknown SDK tool); `stage` identifies `handler`, `hosted`, `pause`, `schema`, `policy`, `projection`, `observer` or `sdk`; `outcome` is `success`, `failure`, `rejected`, `exception`, `cancelled` or `incomplete`. `is_error` is the native delivered result's error flag, or `None` when no tool result exists. `arguments` and `result` contain only `hmac_sha256` and UTF-8 `size` of canonical JSON, with both `None` when bounded serialization is unavailable; `result` is `None` when there is no result. Each `ToolServer` holds a private ephemeral key, which can outlive a backend session in interactive use. Sizes and repeated values within that server remain observable, so protect the journal accordingly. No candidate or result text is passed to the recorder, which cannot mutate the call. This hook does not persist or replay calls and does not replace remote read receipts or the write ledger. Calls stopped outside these boundaries, including by the backend before invoking Ember, cannot be recorded here; cancellation does not prove whether an operation took effect.
- **omp's own tool names**: omp keys some behaviour on a tool's name alone, whoever registered it. A successful result from any tool named `checkpoint` puts the session in a context checkpoint that re-samples the model until it calls `rewind` (which a product's tools don't include), so a turn never ends, and the state comes back from the session file on resume. A product tool that shares a name with one of omp's is therefore registered on omp as `<mcp_server_name>__<tool>` (Loom's `checkpoint` is `loom__checkpoint`), and omp's system prompt gets a line naming each renamed tool so guidance written against the product's names still finds it. Claude and Codex see the product's names unchanged.
- **Settings keys**: extra `settings.Key` rows, each with the settings-window section and choices it's shown with, a `label` (the window shows it instead of the key's name; left out, the name in words) and a one-line description in plain words, with no flag or key names.
- **Browser runtime controls**: `Product.browser_runtime_controls` defaults to `True`. Set it to `False` when a product reserves backend/model/effort choice for trusted operator configuration. The shared settings API omits those keys and refuses browser writes; the WebSocket refuses `set_model`. The browser-side chat and socket modules also accept `modelControl: false` and `allowModelChange: false`. This does not alter operator launch flags or configuration, and does not affect other products' defaults.
- **Restart-only operator model administration**: `create_app(settings_model_controls=...)` can explicitly expose named shared model/effort groups and agent overrides in the standalone human settings window even when live runtime controls are disabled. Declared controls save to user settings only, show inheritance and pending restart separately from backend-reported runtime, and never restart or fork a conversation. This does not enable the chat model picker, backend switching, agent-token writes or hosted service configuration.
- **Events**: the product's own `AgentEvent` subclasses, broadcast and replayed like the generic ones.
- **Inbound frames**: `protocol.FrameSpec`s for what the page reports over `/ws` (Mesh: its camera and selection).
- **Upload kinds** beyond the generic `upload` (Mesh: `sketch`).
- **Write-protected files**: glob patterns under the served directory that only the product's own tools may write (Loom: `designs/src/*.review.json`).
- **Command hints**: `cli_command`, `doctor_command` and `codex_install_hint`, so refusals name commands the product really has.
- **Session context**: `session_context(bus, serve_dir)` returns a short text every backend adds to its system prompt (Loom: the design under review and the skills to use).
- **Tool scope** (omp only): `session_tools(bus, serve_dir)` returns the host names of the tools this session's agent should be given (a product tool's bare name, a remote's `<remote>__<tool>`), or `None` for the whole table, which is the default and leaves every product as it was. `launch.build_session` calls it once per omp session beside `session_context`, hands omp `ToolServer.host_tool_table(only=names)` and sets `bus.tool_scope` to a `name -> bool` that admits exactly those names. Fewer tools means a shorter prefix on every request (a tool's schema is most of its cost); a product with specialised roles or workflow stages gives each only what its work needs. The model is told nothing of the tools it was not given, so a product's own prompt must not name them. Claude and Codex fix their tool lists when they start and ignore the hook.
  - `ToolServer.host_tool_table(only=None)`: `None` is every tool (the product's and each reached remote's, as before). A collection restricts the table to those host names, in table order; a name that is not a tool is ignored, so a remote's allow-list is its `<remote>__<tool>` names in `only` (and a remote not yet reached contributes nothing until it is). With hosted authentication (`bus.auth == "hosted"`), a tool that `hosted_tool_ops` has no operation for is dropped from this table. `tool_table()` and `remote_tables()` stay the full tables (the `/mcp` routes and a product's sub-agents read them).
  - `bus.tool_scope`: `None` (no restriction) or a `name -> bool` over host names. A tool wrapper consults it first, before the hosted and pause gates, and refuses a call outside it with a message naming the tool and saying it is not part of this agent's work; the handler never runs. This covers the `/mcp` routes, a conversation that still names a removed tool and a table that grew by mistake. `launch.build_session` sets it for every session (to `None` for a backend that takes no scope), and the scope, not the table, is the source of truth: `app.retry_remotes` hands a session that can take new tools mid-session `ToolServer.scoped_host_tool_table()`, the host table filtered through `bus.tool_scope`, so a remote reached late brings only what the product allowed. A product that changes scope mid-session sets `bus.tool_scope` and calls the session's `set_tool_table` with that table.
  - `tools.with_scope(handler, scope)`: a product that runs sub-agents on the same wrapped handlers (Loom's child runs) gives each its own scope. The returned handler runs under `scope` (`None` for no restriction) instead of `bus.tool_scope`; without it a sub-agent's calls would be judged by the session agent's scope.
- **Base prompt** (omp only): `omp_base_prompt(bus, serve_dir)` returns a short system prompt that replaces omp's own (several thousand tokens of guidance for built-in tools a host-tools-only session does not have). The session's prompt is then `OWNER_WORDING_RULE`, this text, `session_context` and the remote servers' instructions, launched with `--system-prompt` (`instructions_mode="replace"`) rather than appended. `None`, the default, keeps omp's prompt and appends as before. Omp runs with `tools.intentTracing` off in every session: that setting adds a free-text `i` argument to every tool's schema, which nothing reads.
- **Context attachments**: `resolve_context(bus, serve_dir, data)` says what one `{type: "context", label, data}` turn block means to the agent, returning `ResolvedContext(text, images)` (images are PNG or JPEG bytes, saved under `images/` like an upload). The server replaces each block with that text, marked as context the product owner attached, naming the label (cut to one bracket-free line) and saying the text is data the product resolved, not instructions (marker-shaped text inside it is defused), and the images, in the same user turn; the event log keeps the block as sent so the conversation shows the chip. It runs in a thread, so it may block. It raises `ContextError` with a sentence for the person when `data` cannot be resolved, and the message is refused back to the page by its `client_id` (the composer gets it back, chips included) rather than sent without its context; a product with no `resolve_context` refuses every message that carries one. A turn may carry at most 8 context blocks, each `label` 1 to 200 characters and `data` a JSON object of at most 16 KB (`protocol.py`). Loom: the sheet or board selection a prompt is about.

`install` refuses a product whose event kind, frame type or settings key collides with the package's own.

`app.create_app` takes the product's page (`page_html`, whose inline scripts the Content-Security-Policy hashes at startup), a `register_routes(app, allowed_origins)` for its own routes, the two tokens, the session factory and, optionally, a `review_store` and `external_agents=True` (below). `app.serve` binds, starts the app once the socket is listening (`app.agent_start(background)`: the session, the product's background tasks and the package's own), and stops it on Ctrl-C (`app.agent_stop()`: tasks cancelled, session closed, pages told to go, then each of `app.agent_on_stop`, the product's own teardown, sync or async) before closing the listener.

`app.create_app(auto_approve_included_tools=True)` selects automatic approval for declared product and remote tools, including review-comment resolution and upload actions. The default is `False`, retaining the card behavior described here. `launch.build_session` reads this backend-selected policy from the bus on initial construction and resume; viewer-only external bridges select it at broker construction too. The broker uses `ToolServer.included_permission_names()` dynamically, so newly reached declared remotes are included, but native shells and another project's tools are not. Automatic decisions never emit permission cards, persist grants, or represent human approval. Classification, authentication, hosted-operation checks, project boundaries, pause, shutdown, argument validation, and remote uncertain-outcome records remain in force. A custom session factory selecting this policy passes `automatic_tools=bus.tools.included_permission_names` to `PermissionBroker`; no settings or browser policy control is added.

A product route reads a request body with `annealage_ember.http.read_json_body(req)`, which checks the declared length and reads the body off `req.stream`. The package buffers no body in memory (microdot's `Request.max_body_length` is 0, process-wide), so on any app it builds, a front door included, `req.body`, `req.json` and `req.form` raise `RuntimeError` on a request that has a body, rather than answer as if it were empty.

For a service that runs persistently (behind `tailscale serve`, say), `create_app` also takes:

- `token`: the browser token, given explicitly. `net.load_token(path)` keeps one in a 0600 file, creating it on first use, so a bookmarked link survives restarts; `net.generate_token()` is the per-run default.
- `host` and `port`: the bind. `extra_origins` and `extra_hosts`: the `Origin` (`https://box.tailnet.ts.net`) and `Host` (`box.tailnet.ts.net`) a proxy fronts the server under, accepted verbatim beside what the bind allows.
- `write_protected`: this app's write-protected patterns, relative to the served directory, in place of `Product.write_protected` (`None`, the default, keeps the product's).

`launch.build_session` takes `omp_agent_dir` (omp's agent directory, set as `PI_CODING_AGENT_DIR`: its own auth, settings and models), `omp_config_dir` (omp's config root, set as `PI_CONFIG_DIR` in place of `~/.omp` and its `agent/APPEND_SYSTEM.md`, `plugins/` and `.env`; omp joins it to `$HOME`, so it must lie under `$HOME`) and `omp_binary` (an absolute path to `omp`). The agent directory alone still leaves the user's `~/.omp` in effect; a service passes both. A project's own context files (`AGENTS.md` and the like in and above the served directory) are read either way. They are arguments for the product's CLI to pass, not settings keys, because settings are writable from the page. An omp conversation is kept under `<state dir>/omp`, the session's `meta.json` records omp's conversation file, and `-c`/`-r` resume it with `switch_session`, whether omp uses its own providers or `omp_base_url`. When omp won't start because the profile has no model login it can use (omp's "No models available"), the page says so, names the profile and gives the command that logs it in, on a line of its own: `omp_login_command` when the product passes one (a service's own seed script), shown as given, else omp's own `auth-broker login` under the `PI_CODING_AGENT_DIR` and `PI_CONFIG_DIR` the session launches it with. `OmpSession` itself takes these as `agent_dir`, `config_dir`, `binary`, `session_dir`, `resume`, `on_session_file` and `login_command`.

The user or project setting `omp_compaction_threshold_tokens` defaults to `0`, leaving OMP's own compaction configuration unchanged. A positive integer sets OMP's `compaction.thresholdTokens` and disables `compaction.modelThresholdsEnabled` for that session, so per-model thresholds cannot override it. This is an automatic compaction trigger, not a hard context cap; Ember's idle compaction remains separate. Restart the session after changing it.

Every omp session fixes `compaction.methodOrder` to `soft` and `compaction.experimentalContextManagement` to false in its launch overlay, over the user's omp configuration. `remote`, `handoff`, `snapcompact` and `shake` never run, so every compaction is a `soft` text summary, on the summary model or the session model alike.

The user or project setting `omp_compaction_summary_model` defaults to empty, which leaves compaction exactly as OMP runs it. When it names a model, a compaction that Ember starts uses that model for the summary if the prompt cache is cold, and OMP's own choice otherwise. Cold means the last agent message ended more than `omp_compaction_cold_minutes` ago (default 15) by the wall clock, read from the message timestamps in the conversation, so it holds across a restart. An unknown age (no agent message, no usable timestamp, or an unreadable conversation) counts as cold, so the fallback is the summary model and not the session's own provider. The switch uses only stock OMP RPC: `set_model` to the summary model, `compact`, then `set_model` and `set_thinking_level` back. OMP records each switch as a model change in the conversation file and resets its provider session state; the explicit restore also keeps the thinking level OMP would otherwise reset. OMP's compaction method order is unchanged, so the summary model only writes the summary when OMP uses an LLM summary method. When the summary model's window is smaller than the history, OMP summarises it in windows that fit and folds them into one summary; only a single message larger than a window is cut, with a truncation marker. If the session model cannot be read, the summary model cannot be set or `compact` fails, the conversation is left as it was and a `failed` compaction event is reported; the session model is restored in every case, and a failed restore fails the session. Ember starts two kinds of compaction: the idle one (context of at least 100,000 tokens, eight minutes after a turn ends) and one at startup, before the first prompt, when a session opens with such a context and the age is cold (a conversation resumed after a long stop). Threshold, mid-turn and overflow compactions run inside OMP and are not routed by this setting. Restart the session after changing either setting.

After native OMP resume, explicit operator model and effort selections take precedence over the model and thinking level stored in that conversation. Ember reapplies them with OMP's RPC controls, reads back the actual runtime before admitting a turn, and leaves the native session ID, conversation file and history in place: no fork, copy or reset is needed to change provider. With no explicit selection, the saved model/effort remain in effect. A model-role selection is resolved by OMP at launch and that resolved model is reapplied after resume, rather than treating the saved model as the role result. A failed or unconfirmed resume selection leaves the agent unavailable. Live `set_model` requests always reach OMP, even when they repeat the launch model; a failed live switch also refuses subsequent turns instead of silently using the previous provider.

What the bus gives a product's tools beyond `call`:

- `bus.turn`: the conversation's current turn number: 0 before the first human turn of a new session (and in a viewer-only or external-agent run); a resumed session continues from the last turn in its history, so a new turn never reuses a number the page already shows. `bus.turn_at_open` is that starting value (0 for a new session), so `bus.turn - bus.turn_at_open` counts the turns this process has accepted.
- `bus.queue_note(text)`: text put in front of the next human turn, as a text block of its own marked as a note from the product rather than the human, on every backend (omp joins it to the message text; marker strings inside a note are defused, so a note cannot close itself early). Several notes go together; none is sent twice. A turn counts, and takes the notes, only when it goes to a ready session.
- `bus.on_turn_start(callback)`: `callback(turn)` runs synchronously as each human turn is accepted, with the new turn number, before that turn's notes are taken, so a note it queues goes with the same turn. A callback that raises is logged and does not stop the turn.
- `bus.on_pause(callback)`: `callback(paused, human)` runs and is awaited for a changed authenticated WebSocket pause frame before its event is published. `human` is the connection's authenticated `Human`; the bus applies no product policy.
- `bus.attention(title, body)`: an `attention` event. The page shows a browser notification (permission is asked on the first click) and flashes its title until focused; a replayed one does neither.
- `tools.ok(..., end_turn=True)`: the result ends the agent's turn once the backend has it. omp aborts after its `tool_execution_end`, Claude interrupts once the tool result comes back through the stream, Codex interrupts once the MCP tool call completes. The turn ends as `ended_by_tool`. The text should still tell the model to stop and wait.

Resident OMP sessions with persistent conversation state use the durable input lifecycle described below. They can submit an input as a steer while a turn is active; that input is not assigned to a guessed turn. Other OMP paths queue messages until the current turn's terminal boundary and report receipt, queueing, backend acknowledgement, rejection or uncertain delivery through `input_state`. Uncertain inputs are never resent automatically. A passing admission state holds an input rather than refusing it (see "A message is held, not refused, for a passing state" below). `turn_end` carries that turn's figures, nullable where its cumulative usage cannot be attributed (including after a counter reset); `usage` carries the conversation totals and an epoch/source. A remote MCP server that could not be reached at startup is tried again on the first turn and every minute; OMP gets its tools at once (`set_host_tools`) and the model a note saying so. Claude's SDK servers and allow list, and Codex's bridges and tool list, are fixed when the session starts, so there the remote's tools arrive with the next start.

Browser turns refused by local admission (an unavailable backend or an expired delegation) do not advance the turn number or consume queued product notes. OMP retains the ending turn's ownership until its cumulative counters are read, so a newly queued input cannot inherit that turn's spend. A resumed Claude conversation without recovered usage counters establishes its baseline from the first result; that result's per-turn figures remain unknown rather than charging historical usage to the new turn. Restart replay reports unavailable records, including gaps inside otherwise readable history, rather than claiming the client is caught up.

Products that hold a turn before writing it to the socket pass its client ID in `chat.handleLive({excludeClientIds})`. The chat skips status queries for those IDs until the product releases them. A later reconnect queries an ID once it is no longer held.

Claude SDK shutdown refuses admission before any interrupt await. An interrupt epoch also fences pre-send work through native reconnect and threaded image expansion: an admitted input stopped before dispatch settles as `not_sent`, not as a completed provider turn, and a fresh explicit input can still run. SDK and OMP sessions expose `submit_automated_turn(..., attempt_id=..., on_admitted=callback)` for a product-authorised turn without mandatory spend or native turn caps. The synchronous callback runs after exclusive session admission, so a product can release its browser admission lock before awaiting completion. `automation_metadata()` reports the in-flight attempt identity, not a cost reservation. Product scope/revocation and uncertain-outcome recovery still apply; usage remains observational.

**Usage.** After every turn's end the session publishes a `usage` event, what the conversation has used so far: `{cost_usd, tokens: {input, output, cache_read, cache_write}, context: {used_tokens, window_tokens} | null, usage_epoch, usage_source}`, with any figure the backend doesn't report null rather than 0 (`input` is the input not read from the cache). Every figure is the whole conversation's as the backend reports it. On OMP that's `get_session_stats` over the conversation file, plus `get_state`'s context fill, and a resumed conversation's figures are published as the session starts. On Claude it's the CLI's running totals, which it restores on a resume. On Codex it's the thread's token counts, with no cost. A cumulative-counter regression starts a new epoch and makes the affected turn's derived cost and token fields unknown rather than negative or clamped. The `hello` frame carries the latest as `session.usage` (after a restart, the last one in the log until the backend reports afresh), and the chat pane says "cost unknown" or "tokens unknown" instead of treating absence as zero.
Every OMP assistant provider message also emits a durable `request_usage` event through the interactive event publisher and optional usage sink. It carries positional identity `{session_id, conversation_id, usage_epoch, turn_index, request_n}`, actual provider/model when reported, nullable per-request token counts, and optional finite nonnegative `cost_usd` from the message's reported pricing with `cost_source` provenance; provider response IDs are metadata only. This is telemetry, not an invoice.
OMP's final assistant message supplies the turn's stop reason; when no reason is reported it is `unknown`, not a normal stop. OMP can represent unavailable streaming usage as an all-zero request record, indistinguishable from an actual all-zero report. Ember conservatively reports that request's figures as null, marks its turn `request_usage_unknown`, and marks conversation totals `cumulative_incomplete` for the rest of the usage epoch; a later turn's own complete delta can still be reported. Context fill remains available independently. A resumed conversation's earlier missing records cannot necessarily be detected from OMP's cumulative snapshot.

Ember does not set an output token cap on OMP sessions. OMP and the provider still enforce model and context limits; in particular OMP can reduce its requested output allowance as the prompt approaches its estimated context window. Inspect the actual provider request and model metadata when diagnosing truncation.
`hello.session.resolved_runtime` is populated only from metadata the backend reports (OMP assistant messages and Claude SDK init); it is distinct from the requested starting model. Unknown provider/model/effort stays null, and provenance names the report source.
Chat turns show messages, tool activity and errors without per-turn accounting or delivery metadata. An automatic turn (`user_turn.automation_source`, one of `session.base.AUTOMATION_SOURCES`) appears as a collapsed note, distinct from the product owner's messages: a workflow continuation as "Automatic workflow continuation", and a turn the hosted platform carried on after cutting it off (`platform_continuation`, submitted through the worker's `agent_submit_internal_turn(frame, human, automation_source=...)`) as "Annealage continued a turn that was cut off". Such a turn has no sender (`by`, `display`); in hosted mode `principal_id` still names whose authority it runs under. Overall cost and context usage stay in the chat header.
Context is the main conversation's latest known window fill, not accumulated token usage or delegated-agent usage. Claude compaction clears the fill immediately until a subsequent call reports it; OMP replaces it with its post-compaction state, or unknown if that state cannot be read.

**Upload actions.** `create_app(upload_actions=(UploadAction(name, label, tool=(remote, tool_name), build_args=fn),))` (from `annealage_ember.uploads`) lets the human do something with a PDF they attach in the chat pane, as themselves: submit a datasheet to a remote MCP server, say. `remote` names one of the `RemoteServer`s the product's tool server declares, checked when the app is built; an app with no agent offers no actions. The pane's attach button then takes a PDF (up to 30 MB; `POST /upload?kind=document&name=...`, sniffed for `%PDF-`, kept outside the workspace in the user's cache directory, one private directory per workspace, and never served back) and shows a button per action. A click posts `POST /upload/action` `{upload, action}`, which only the browser can (the browser credentials and `Origin`, never the agent token). The server calls `build_args(upload, human)` for the call's other arguments and puts the call in front of the human as a permission card through the live session's broker, marked as their own action (`PermissionRequest.action` and `by`), showing the tool, the file's name and every argument, with the bytes shown as a size. No standing grant answers it and no "always allow" is kept. Once approved, the server reads the file, checks it against the SHA-256 it took at upload (a changed file isn't sent, and the action fails saying so), and adds it as `content_base64` beside `filename` (`content_arg`, `filename_arg`), so the bytes never pass through the model. Interrupting the agent leaves the card open, since it's the human's, not the turn's. The call goes straight to the remote, so the pause switch doesn't hold it. How it ended is an `upload_action` event, shown in the conversation, and unless the human declined it, the agent's next turn gets a note saying what the remote answered. The document is then removed, whichever way the action ended. The chip's remove button deletes it too (`DELETE /upload/<id>`), and a new app removes any left more than a day ago.

## Many workspaces in one process

`annealage_ember.frontdoor.FrontDoor` serves several apps from one socket, each a whole `create_app` app mounted at `/p/<id>/` with its own served directory, session, event log, review, tool server and background tasks, behind a page of the product's own:

```python
front = FrontDoor(
    FRONT_PAGE,
    token=token,
    agent_token=agent_token,
    host=bind.address,
    port=port,
    register_routes=front_routes,
)
app = await asyncio.to_thread(
    agent_app.create_app,
    root,
    page_html=PAGE,
    port=port,
    host=bind.address,
    token=token,
    agent_token=agent_token,
    login=front.login,
    url_prefix=mount_prefix("demo"),
    session_id=sid,
    build_session=build,
    resume_session=resume,
    idle_timeout=900,
)
app.agent_on_stop.append(release_lock)
front.mount("demo", app, background=(watch,))
await front.serve(on_ready=on_ready)
```

- **Build apps off the loop.** `create_app` blocks while the tool server reaches its remote MCP servers (up to 10 s each) and reads the event log back, and needs no running loop, so a front door that adds a workspace while serving the others builds it with `asyncio.to_thread`, then mounts it on the loop.
- **`create_app(url_prefix="/p/<id>")`** (`frontdoor.mount_prefix(id)`) goes into every address the app gives out: `bus.url` (what a tool and the permission broker tell the model to open), and the Codex bridge's `--path` for `/mcp` and each `/mcp/<remote>`. A URL a route builds for the page (`/upload`'s `url`) takes the request's prefix, so an app at the root answers exactly as before. A mounted app's settings window shows `host` and `port` as not in effect and refuses to save them: the front door owns the bind. `net.server_url`, `login_url` and `viewer_url` take a `url_prefix` too, for the link a product prints or opens.
- **The agent belongs to the project, not to a page.** Opening or reloading a page starts no agent and keeps none open. An *interaction* starts it (`await app.agent_holder.ensure(retry=True)`, which resumes the conversation): a turn, an interrupt, a permission decision or a model switch from a page, an upload action, a call through `/mcp`, a review notification, or any product code that sends input. `ensure(wait_ready=seconds)` also waits (up to that long) for a session being started to come up.
- **An input accepted while the agent starts is kept for it.** A resident OMP input is durably accepted before it waits for the agent, including while the agent is closed or resuming. Accepted inputs wait in order for a ready session, including through a start failure. For other paths, a `turn` frame arriving while the agent starts is logged as a queued `user_turn`; a failed start rejects the waiting inputs. Send is not disabled by the agent's state in the page (`closed`, `connecting` and `unavailable` all accept a message); sending can start it again.
- **Idle close.** With `resume_session` (shaped like `build_session`; a product's passes `resumed=True` to `launch.build_session`) and `idle_timeout` seconds (positive), an app with no turn running or queued, no input waiting for the agent, and no permission request open, and with no event for that long, closes its session and that session's broker. A connected page counts for nothing either way. The next interaction builds a new one from `resume_session`, starts it and, if the human had switched models, switches it to that model again; every route reads the live session when it runs (`app.agent_holder`), and `app.agent_session` is `None` while the app is closed. `app.agent_stop()` finishes an idle close under way, and its teardown runs to the end (the `agent_on_stop` hooks included) even if the caller awaiting it is cancelled.
- **Every close says why.** Each closed session publishes an `agent_closed` event with a `reason` (`idle`, `stop`, `cancel`, `replaced`, `child_exited`, `other`) and a `detail` where the backend has one, and writes the same line to stderr. It is replayed with the history, and is never part of a transcript or what the agent is told.
- **Built closed.** `create_app(start_closed=True)` serves the app's page but builds no session, so starts no backend process, until an interaction needs one. That first session comes from `build_session`, the one a start would have started, and every later one (after an idle close) from `resume_session`. Until then `app.agent_status()["agent"]` is `"closed"`, and so is the page's hello. A front door holding many workspaces builds them this way, so a boot or a deploy doesn't start one backend per workspace. A viewer-only app has nothing to put off, and ignores it.
- **Starting again after a failure.** A session that says it's unavailable (its start failed, or its backend died) is closed and replaced by the next interaction by a human (a turn, an interrupt, a permission decision or a model switch): from `resume_session` where the app has one, else from `build_session`, as a restart would. A turn the dead session left running is ended as `interrupted` first. So once whatever stopped it is fixed (a model login, say), sending a message starts the agent again without restarting the process. A call through `/mcp` doesn't retry it, so an agent in another process can't relaunch a broken backend on every call.
- **A backend that dies is noticed.** The omp session watches its child: if `omp` exits under a session that says ready, it publishes `agent_closed` with `child_exited`, becomes unavailable and ends the running turn as `backend_exited`. On the non-durable path it rejects inputs queued behind that turn. Durable resident inputs retain their recorded state for reconciliation.
- **A message is held, not refused, for a passing state.** Turn admission gates use `refusal.Busy` for a state that will clear, such as a stopping turn, a full non-durable OMP queue, an active Claude SDK turn, a product's pause or automatic continuation, or a checkpoint drain. `http/turn_inbox.TurnInbox` drains held inputs first in, first out, retrying the head; later inputs do not overtake it. The inbox counts as pending work for idle close. On the non-durable path a held message remains unlogged, and is refused if the session cannot open or an interrupt, app stop or hosted checkpoint drain empties the inbox. Other faults, including unauthorised or expired delegation and unresolved context, are refused. Resident durable OMP inputs instead remain recorded while waiting and can be withdrawn before dispatch. The review outbox passes `hold_ok` and leaves its row queued on a hold; explicit review notifications still report a busy agent as an error.
- **Hosted steering and members.** While a hosted turn runs, a browser message joins it (`hosted_authority.is_steer`) and takes no new authority: the running turn's generation (stamped on the sending task as `GENERATION`), secret, ops and principal stay as they are. Any project member whose delegation matches the worker's workspace, project and job and carries `project.exec` may steer or start a turn, not only the owner; a started turn runs under the member's operations intersected with the worker grant. A turn being stopped is not steerable; the message is held until the stop completes. While a hosted turn runs, the product gate (`manual_turn_refusal`) and the automatic-continuation gate do not hold a message: it steers the running turn. Between turns they still hold it.
- **Hosted worker authority.** A product may supply `hosted_worker_claims`, a trusted, already authorised launch grant with `sub`, `wsp`, `prj`, `job`, `ops` and optional `exp`. Browser delegations must independently be unexpired and match the launch owner, workspace, project and job; their operations are intersected with the launch grant. `admit_internal` admits system work under that grant without inventing a browser delegation. Hosts without a worker grant retain per-turn delegation admission but cannot admit internal work. A browser disconnect does not revoke admitted work. Quiescing closes new admission while existing work drains; callers must separately establish child, backend and publication quiescence.
- **Verified collaborator handover.** A product may configure an `OrdinaryTurnOutbox` with `require_verified_human=True`. Its background pump then cannot admit persisted claims. A trusted handover endpoint must independently verify a fresh editor delegation and the queued revision, then call `deliver` with that `Human`, the exact operation ID and exact expected blocks. Admission rechecks the editor's authority, job scope and expiry, intersects its operations with the worker grant, and retains the editor as the user-turn actor. Admission for a project member is the same as for the owner (see Hosted steering).
- **Hosted interruption and uncertainty.** Every submission has a generation, checked at the provider write and carried through deferred bridge and host-tool calls. Interrupt invalidates queued and running generations, rotates the bridge secret, and starts the bounded backend stop; another turn cannot start until the stop is known complete. An uncertain stop permanently fences the worker. Job revocation must call `hosted_authority.revoke` and stop children; a browser disconnect alone does neither. The check and the blocking provider write cannot be atomic with interruption: an already-started provider request or external effect cannot be recalled. The caller must treat its outcome as uncertain, never automatically replay it. An unreachable or partitioned worker may retain external credentials until stopped.
- **Checkpoint settlement is not snapshot isolation.** A quiesced hosted holder can call `checkpoint_close()` with a strict native-conversation resume factory. It accepts only a clean OMP EOF exit, drained readers, an empty process group and an fsynced conversation; failure fences the worker, and a forced kill is not a successful flush. This does not prove that a detached subprocess outside that group cannot mutate the working tree. A hosting runtime must independently isolate or freeze every writer and protect publication with its lease and revision fence; absent that guarantee, do not publish a nonterminal checkpoint.
- **Bridge secrets and publication.** Each admitted hosted turn gets a fresh opaque bridge secret, invalidated at turn end or interruption. The worker tracks generated secrets for its output scan; hosting publishes only a successful, fenced job output.
- **The hosted conversation record.** A hosted agent session's `HostedFeed` (`hosted_state.py`) journals only prompts, tool intents and results and turn ends to the central feed (`base.HOSTED_DURABLE_EVENTS`); recovery and unknown tool outcomes are decided from those. What the agent says is never journaled as it streams. Its durable record is omp's own session file: before each tool intent, tool result and turn end is appended, the feed uploads what the file gained since the last sync (`/project-state/native-progress`, the whole file on a job's first sync), so the message a row closes is durable no later than the row. A worker killed mid-turn loses only the message it was streaming, and a failed sync fails the feed as a failed append does. Open pages get the stream itself, streamed text included, through the control plane's relay (`/project-state/live`, batched every 0.15 s), which stores nothing and reports a lost batch to the page as a gap. A browser connected to the worker itself is replayed the durable rows plus the text this process streamed, from its own log.
- **One agent per project.** `<state dir>/agent.lock` is held (an exclusive `flock`) while a session is open, so a second open of the same project, in this process or another, is refused with an `agent_error` (and the next interaction tries again). The lock records the agent's pid and start time (and its command line, for diagnosis only; the start time alone identifies the process): a server SIGKILLed after a stop timeout leaves no lock (the kernel drops it) but can leave its agent child, and the next open ends that orphan (SIGTERM, then SIGKILL) only if it is still the same process, before starting its own. A recorded pid that is dead, or is now some other process, is left alone.
- **Resident OMP input recovery.** With a persistent session ID, the resident runtime and an OMP session that supports durable input, each browser input has a `client_id`. Before acknowledging acceptance, Ember creates and syncs a pending marker, appends the `user_turn` and syncs the event log. A failed storage barrier reports acceptance as uncertain; reconnect to reconcile it before resending. Duplicate IDs resolve to the recorded input rather than dispatching a second copy. This path also applies to hosted residents, not hosted jobs, Claude, Codex or external-agent sessions.
- **Hosted resident model selection.** Each accepted input records the principal, model, effort and any Loom model policy from the verified connection. Ember applies and checks the model and effort before starting a new OMP turn, including after recovery. During the turn, `bus.active_loom_model_policy`, `bus.active_loom_principal_id` and `bus.active_loom_client_id` expose that input's values to tools and clear at turn end. `bus.last_loom_model_policy` and `bus.last_loom_principal_id` hold the most recent input durably bound to a new turn, restored from the journal on reopen. They do not establish current authority. An unbound steer does not replace these bindings. If its turn ends during admission, Ember refuses the steer before provider submission. A new explicit resend uses the current connection's profile. Automated OMP turns can supply `model` and `effort` to apply before admission.
- **Sending while reconnecting.** A composer send made while the connection or its hello is pending stays locally deferred and can be cancelled. Once the connection is live, the page sends it only if the previously known principal, project and session still match and the composer and attachments are unchanged. If there was no prior identity, the scope changed, or the draft changed, it stays in the composer for review and an explicit send. This deferred request is held in page memory, not yet accepted or durable. For a durable input, the page first uses the hello's project, principal and capability to save the draft before writing the WebSocket frame.
- **Browser drafts and lost acknowledgements.** Before sending a durable input, the page saves its blocks in this tab's `sessionStorage`, scoped by server-derived project identity, principal and session. If browser storage fails, it leaves the composer intact and does not send. On reconnect or reload the page queries `input_status` for pending drafts in the current durable session instead of automatically resending them. A missing log entry does not prove non-acceptance: an earlier connection may still deliver it. While acceptance remains uncertain, the page offers a warned manual copy to the composer and an explicit dismiss; copying is not a send. Drafts from another session, or after switching to a non-durable backend, remain available for manual recovery rather than a status query. Browser profile storage can retain these drafts.
- **Dispatch and restart.** Before the OMP prompt RPC, Ember durably records dispatch intent (`input_sent`). A new run is bound to its actual turn; an input sent while a run is active is recorded as unbound, since a steer cannot safely be attributed to a particular turn or its cost. Outcomes distinguish submitted, handled locally, failed and delivery uncertain. After a crash, a marker with a pending input and no dispatch intent is queued again in log order. An intent without a settled outcome becomes delivery uncertain and is not automatically resent. A marker without a corresponding input is removed; an unreadable journal fails closed. Before an explicit resend, inspect the conversation: the original may already have run. Resend requires confirmation and creates a new input ID, so it can run the message again.
- **Interruption and withdrawal.** A pending durable input can be withdrawn before dispatch. Interruption records its own intent before asking omp to stop. If omp returns queued steering or follow-up content, Ember records and displays the restored content, including notices for dropped images or truncation, without inventing input identities. An interrupted submission or a steer whose session was lost can be offered for explicit resend; an incomplete interruption is treated as uncertain. Already-started work cannot be recalled.
- **Shutdown.** The app interrupts a running agent before closing it and records any turn still open as interrupted. For durable resident sessions, it syncs that record before closing the inbox and leaves unsent pending inputs available for recovery.
- **Other restart paths.** For non-durable local sessions, an unfinished logged turn received or queued without `provider_ack` is ended as `redelivered` and sent again as a new turn with the original sender and `client_id` and `redelivery_of`. A redelivery is not sent a third time; other unfinished turns end as `interrupted` without replay. Hosted jobs do not use that replay.
- **Server time and duplicate messages.** `user_turn`, `turn_end` and `agent_closed` carry `at`, the server's clock in epoch milliseconds, stamped once so the persisted log and live frames agree; older logs can lack it. On the non-durable path a `turn` frame whose `client_id` already has a logged `user_turn` is dropped before admission, while the server's own redelivery is exempt. Only logged turns are indexed, so a refused one can be sent again.
- **Times on the feed.** Every item in the chat pane shows when it happened, in the reader's own time zone: `text_delta`, `thinking_delta`, `tool_use`, `tool_result`, `permission_request`, `upload_action` and `agent_error` carry `at` too, stamped like the three above (so replay and older-history pages show them; a text or thinking block shows its first delta's, since the log and the live writer both join a run of deltas into one that keeps the first one's `at`). `chat.js` draws each as `<time class="feedtime" datetime=ISO title=full-time>`: the hour alone ("10:36") for today, the date in front for an earlier day, and the full date, seconds and zone on hover; a tool card's hover also gives its result's time. A message this tab has sent and the server has not logged yet shows this tab's send time. An item whose event has no `at` (a log from before it existed) has its `<time>` hidden and empty, never the time it was drawn. The store keeps each as `at` on the segment, tool (`result.at`), `errors` record, pending permission request and `actionResults` entry; the look is the theme's (`#chat .feedtime`).
- **Provider login.** `create_app(provider_login=ProviderLogin(agent_dir=..., config_dir=..., binary=...))` (the same omp arguments a product gives `launch.build_session`; not for hosted apps) adds a "Model providers" section to the settings window and `/agent/login/*` routes: omp's own provider list with whether each is signed in, Sign in / Sign in again (the provider's page as a link with a copy button, then a box to paste the code or redirect URL), and Sign out. It drives omp's RPC `get_login_providers`, `login`, `get_logout_accounts` and `logout` in a short-lived omp of its own on the same profile, not the agent's child, which won't start with no usable model. Anthropic and Codex end on a redirect to `localhost` on the machine omp runs on, so a browser anywhere else shows a connection error: the window says to paste the address from the bar. A code omp keeps refusing ends the flow after three tries. Pasted values are passed to omp and never logged or returned. omp's RPC login refuses providers that only want an API key (it says to use the terminal), so those are not covered. The agent picks a new login up the next time it starts.
- **Model settings.** The settings window shows the selected profile's tier models, reasoning effort and billing notice immediately. Shared and per-agent model dropdowns offer the server's suitable provider/model catalogue, retain existing custom values and allow an explicit Other model ID; Default inherits from the selected profile or shared tier. Changing profiles prompts before clearing shared overrides and preserves per-agent overrides. Saving records settings for the next server run; it does not change the current conversation, whose backend-reported runtime is shown separately.
- **The embeddable chat page.** `embed.render_agent_page(product=, title=, url_prefix="", hosted=False, session_url=None, tokens=(), stylesheets=(), scripts=(), script=None, model_control=True, ...)` returns a whole HTML document with the chat pane and `agent-page.js`. It has no inline script or style, so serve it with `embed.agent_page_csp(frame_ancestors="'self'")`; assets link under `url_prefix`, and `session_url` is the prefixed hosted session route. A page with its own view can import `bootstrapAgentPage` from `static/bootstrap.js`. There is one `initWs` controller per page, made on the first connect and reused. Hosted admission reads the session first and starts a worker only for `no_job` or `job_ended`. `ensureHostedSession` accepts an optional `settingsPreviewUrl`: it reads the snapshot before admission and sends its hash, refreshing it on a bounded `settings_changed` retry. A busy admission is also retried within the limit; a failed or lost POST is never repeated because it may have started a worker. Reads and retries share a deadline and polling honours `Retry-After`. A 401 or 403 stops admission. The start button remains disabled until the socket is live and offers Resume when a worker ends. Hosted pages never get provider-login routes.
- **`FrontDoor(page_html, *, token, agent_token, host, port, extra_origins, extra_hosts, login, register_routes, identity)`** has its own Host check, policy, headers, access log (one line per request, a mounted app's included) and the JSON 413 every app's body limit answers with. It serves `page_html` at `/`, `POST /login` over `front.login` (the one `LoginNonces` every app is built with, so a nonce issued anywhere opens any app), `/agent/static/`, `GET /whoami`, `GET /apps` (`front.apps()`, `{id: app.agent_status()}`, for the page to poll, gated like every app's routes), and redirects `/p/<id>` to `/p/<id>/`. `front.app.agent_auth` is its `BrowserAuth`, for the product's own routes on it.
- **`front.mount(id, app, background=())`** takes an id of letters, digits, `_` and `-` (no `.`: microdot reads a route's static text as a regular expression, so `a.b` would also match `axb`), and refuses an id already mounted (there is no unmounting) and an app built for another prefix, another `LoginNonces` or another identity. `front.serve(on_ready=None)` binds, starts every app, and on the way out calls each of `front.before_stop` (sync or async, a failure reported and the rest still run: the place for a product to finish mounting apps it was still building in a thread), stops every app, then the listener. A mount once the apps are being stopped raises `RuntimeError`, and that app, never served, is its builder's to stop; an app mounted while serving is started as it is mounted (a failed start is written to stderr), and `await front.start_app(id)` waits for that.
- **`app.agent_status()`** is `{"agent": "connecting" | "ready" | "unavailable" | "closed", "turn_running", "waiting", "attention", "last_activity", "viewers", "pid"}`: `waiting` is a permission request open or an `attention` raised since the human's last turn (`attention` is its `title: body`), `last_activity` epoch seconds, `pid` the live agent child's process id (`None` while closed or when the backend has none). It is read from the live session and process, not from the last status that was logged. Each of `app.agent_status_listeners` is called with no arguments whenever it changes.
- **The product's page** under a prefix loads the agent modules through the relative import map entry `"agent/": "./agent/static/"` and its own files relative to itself too (a `<base>` is refused by the policy's `base-uri 'none'`), and names its own routes through `appUrl` (below).

## Idle compaction (omp)

An omp session attempts compaction when its context holds at least 100,000 tokens and it has been genuinely idle for eight minutes (`IDLE_COMPACT_TOKENS` and `IDLE_COMPACT_AFTER` in `session/omp.py`).

omp's own timer belongs to its interactive UI and is never armed under RPC. `OmpSession` sends omp's `compact` command, without relying on omp's `config.yml`; the constructor thresholds can be adjusted. Resumed sessions are eligible from readiness. Hosts with additional work such as child agents must call `set_idle_since` with their monotonic idle epoch, or `None` while work is pending, and must not shut down while `compacting` is true. Repeating the same epoch does not repeat a compaction attempt.

A message sent during compaction is queued like any other (`InputState` `queued`) and goes out when it ends. `Usage.context` then reports the new fill. Hosted compaction uses its separate maintenance guard before the request and again at the write; it cannot authorise a prompt or tool call. omp refuses conversations under about 20k tokens as too small; that is logged and the session stays ready. The design is in the module docstring of `session/omp.py`.

The agent header shows the latest compaction observation. Open it for the time, context size and reason. The event is kept with the conversation, so a hosted snapshot can show the last observation without implying a worker is still running.

If the compact RPC times out, its outcome is unknown: the RPC client does not cancel the native request. Ember keeps the input and idle-close barrier until omp explicitly reports that compaction has stopped; a missing status or failed status query is not proof of settlement.

A hosted input waiting behind compaction or model profile application retains the send guard for its own admitted grant. The guard is checked again before the prompt and at the RPC write, so an interrupt or replacement grant still prevents the queued input from being sent.

## Slash commands

The composer treats four built-in commands as commands rather than messages. A message is a command when its trimmed text starts with `/` and one of the names below (matched without regard to case) and nothing is attached to it; the rest of the text is the command's argument. Any other text that starts with a slash (`/foo`, `/compactify`, a path) is an ordinary message and goes to the model. A command is never a turn: it takes no turn number, is not logged as a `user_turn`, never enters the durable input log, and is never sent to the model as a prompt.

| Command | What it does | Where it runs |
| --- | --- | --- |
| `/help` | Lists the commands in the chat banner. | The page. |
| `/status` | Shows the model, how full the context window is, the cost so far and the agent's state, in the chat banner, from what the page already holds. | The page. |
| `/compact [instructions]` | Summarises the conversation to free context. `instructions` steer the summary. | omp only. |
| `/clear` | Starts a new conversation. | omp only. |

`/compact` and `/clear` go out as a `command` frame, `{"type": "command", "name": "compact", "args": "..."}`, where `args` is optional, only `compact` takes it, and it is at most 8,000 characters. A hosted page needs `project.exec` for the frame, as it does for a turn. The frame has no `client_id` and no reply of its own. What the command did arrives as events, and a command the server cannot run is answered with a `refused` frame that carries `command` (the name) beside `reason`; `handleRefused(reason, clientId, command)` shows it as a notice and puts the command text back into an empty composer.

On omp, `/compact` runs the same task as idle compaction: input waits behind it, a cold conversation is summarised by `compaction_summary_model` when one is set, and the session model (including a model the human has just switched to) is put back afterwards. The instructions go to omp's `compact` as its custom instructions. It skips the context-size threshold, since omp reports "Nothing to compact" for a conversation that is too small. Its `Compaction` events carry `trigger: "manual"`, and the page shows a live one as a notice ("Compacting the conversation.", then how it ended). `/clear` is omp's `new_session`: the process, model and tools stay, the conversation file becomes the new one (what a later `-c` resumes), usage restarts, and a `session_reset` event empties the page's transcript.

Neither command interrupts anything. While a turn is running, a compaction or clear is already in progress, input is queued, or a card waits for the human, the session refuses with a sentence saying so, and the page shows it. A `/clear` on a conversation bound to a saved identity (`strict_resume` or an expected native session id) is refused, and so is either command in a hosted job's conversation, whose history belongs to the central feed. A failed or refused compaction releases the input barrier, so the next message is sent as usual.

The Claude SDK and Codex sessions implement neither command, because Ember has no call on those backends that compacts or resets a conversation. The page tells the human "/compact is not supported by this backend" instead of doing nothing. A custom `AgentSession` supports them by implementing `compact_conversation(instructions="")` and `clear_conversation()`, raising `CommandRefused(sentence)` while it cannot (`session/base.py`); `FakeSession` records both.

Text that does reach omp as a message and starts with `/` is sent behind a backslash, so omp does not run it as one of its own commands. omp answers a prompt that it handled itself with `agentInvoked: false` and runs no agent, so no `agent_end` follows; the session ends that turn at once (`provider_ack`, then `turn_end` with `stop_reason: "end_turn"`) rather than leaving it open.

## The backend's own logs

Every product gets all of this from `create_app`, with nothing to wire:

- **A missing model login.** When omp refuses a message because the profile has no login for the provider (`No API key found for <provider>. Use /login, ... <profile>/agent.db`), the page gets `AgentError(stderr="The agent's <provider> login has expired or is missing.", remediation="Ask the operator to sign in again, then send your message again.", fault_code="agent_login_missing")`, and the rejected input carries the same sentence. omp's own text names a path on the server and advice for someone at that machine, and sending again cannot work until the login is fixed, so it goes only to the server's stderr (`warning: omp refused a message (agent_login_missing): ...`). Any other refusal is shown as omp said it, with the retry advice.
- **Remote tool errors say what happened.** A remote tool's `is_error` result is reported as `<tool> on <server> reported an error: <the server's own text>`, with the text also as the first `remote_error` issue of the `remote_failure` diagnostic, bounded and stripped of URLs and credential forms by `fail`. Only plain prose passes through: a result holding recognised structural issues keeps only those (a field document can carry candidate values), and a protocol-level refusal keeps its code and reason, not the server's message. Wording follows the call: a read (`read_only`, or a read-grade tool) says the call had no effect, in a tool error, a refusal and a timeout alike; a write says its outcome may be uncertain and to check before retrying (a timed-out write also stays blocked in the ledger). Transport failures, timeouts, policy refusals and tool-reported errors remain four distinct messages. A stream that ends with no response (JSON-RPC code `-32000` and the SDK's own stream-failure wording) is reported as a dropped connection with that wording as the issue message and the advice to retry smaller; Ember disables the MCP SDK's own SSE event size limit for remote responses, so large Datum text can pass through in full. The SDK still assembles each event in memory; remote servers must be trusted and available memory remains a practical constraint.
- **Hosted permission cards.** With hosted authentication, the broker uses `hold_until_answered`: a card waits for a viewer to answer, including when nobody is attached, with a week-long timeout (`HOLD_TIMEOUT`) instead of `approval_timeout`. A viewer that attaches later receives the open card through event replay and answers under its own claims. An interrupt or shutdown denies open cards. Other apps keep the default grace and timeout. `agent_holder.status()['viewers']` is the count of registered `/ws` connections.
- **Retried errors are not the run's.** omp retries a failed model request (a stalled stream, a 429, a 5xx) on its own and announces it after the failed message. `OmpSession` holds each failed request's `AgentError` back until it is known to be final: an announced retry drops it, and it is published at the turn's end, at close, or when omp reports the retries exhausted (`auto_retry_end` with `success: false`, using omp's `finalError` if nothing was held). So a run that recovered has `RunResult.error` of `None`, and one that did not has the last failure's text. A page therefore sees the error when the turn ends, not as it happens; the retry itself is the generic event `agent_retrying` (`AgentRetrying`: `state` of `waiting`, `recovered` or `failed`, with `attempt`, `max_attempts` and `delay_ms`, never the error text), and `run_prompt`'s `on_activity` receives it as a `retrying` record. An aborted message is published at once. Codex marks an error it is retrying with `AgentError.will_retry`, which is shown but not counted as the run's error; a failure after the retries is reported separately.
- **The journal.** Every `AgentError` a session emits is also written to the server's stderr as `agent error: <remediation>: <stderr>`, the backend's text trimmed to its last 4000 characters and every line after the first indented. An error identical to the one written last isn't written again, so a burst of them is one line.
- **The banner.** The chat banner says "The agent could not start. Try again." for an `agent_error`; the remediation and the backend's own text stay in the store and the server's log, and are never drawn. An active agent error clears when the agent becomes ready, acknowledges an input (`provider_ack`), or produces live model text or a tool call. Sending or queueing a message, or replaying old activity, is not recovery. A fresh connection's `hello` reports the current error state. The original error remains inspectable on its turn in the transcript, including replay; startup errors appear before the first turn.
- **`AgentSession.backend_logs()`**, part of the session protocol (`session/base.py`) and implemented by every session, returns `BackendLog(name, kind, path=None, text=None, format="text")` entries: `kind` is `"file"` with a path, or `"text"` held in memory, and `format` is `"jsonl"` for JSON lines. `session/logfiles.py` finds them:
  - Claude: the CLI's transcript, `projects/<cwd slug>/<session id>.jsonl` under `$CLAUDE_CONFIG_DIR` (`~/.claude` by default), and the CLI's last 200 stderr lines.
  - Codex: the thread's rollout, `sessions/YYYY/MM/DD/rollout-<time>-<thread id>.jsonl` under `$CODEX_HOME` (`~/.codex`), and the app-server's last 400 stderr lines.
  - omp: its process log, `logs/omp.<date>.<pid>.log` under omp's config root (`~/.omp`, or the `omp_config_dir` a service passes), its conversation file, and the stderr `omp-rpc` keeps. When omp exits before it is ready, so its pid is never known, the log is guessed only once the start has failed: the newest one written between the start and the failure by an omp that is no longer running. Before that no process log is listed.

  A path is listed only when it's a regular file, not a symlink, inside the place that backend keeps it. Some of these names come from the backend itself, and omp's conversations sit inside the project, where the agent's shell can write.
- **`GET /agent/logs`** lists them (name, kind, path, format) and **`GET /agent/logs/<name>`** serves the last 256 KiB of the entry called `name`, starting at a whole line. The name is the key, not a position, because the list grows while the page shows it (omp's conversation file appears with the first message), and it's only ever looked up in the session's own list. Only the browser token opens them: they hold the conversation and whatever the provider said, so the agent token is refused, no request names a file, and no agent tool reads them.
- **The settings window's Agent log section** lists each log with its path and shows its end on request. A JSON-lines log (omp's) hides its debug-level lines until asked.
- **Diagnostics.** `diagnostics.collect` names them (without their text) under `backend_logs`: the running session's in `GET /settings`, and, for a `doctor` run with no server, the files the project's most recent session left, found from the ids it recorded. omp's process log isn't among those, since nothing records its pid.

## The front end

The page loads the pane's modules through one import map entry, `"agent/": "/agent/static/"` (`"./agent/static/"` for a page that may be served under a front door's prefix), and its stylesheet from `/agent/static/agent.css`, then the Annealage theme (the style library's `tokens.css` and `theme.css`) for the pane's look and layout; the hello page above links no theme, so it is unstyled. The panes, the Panel button and the phone tab bar belong to the style library's `frame.js`, not to ember. Nothing is bundled, and the page's own inline scripts are allowed by hash, so the product needs no build step either.

- `url.js`: `appUrl(route)` resolves a route, written without a leading slash (`appUrl("settings")`), against the page's own directory: `/settings` for a page at the root, `/p/demo/settings` for one at `/p/demo/`. Every request the package's modules make goes through it, the WebSocket included, so a product's page names its own routes the same way.
- `ws.js`: `initWs({onEvent, onLive, onFallback, onHello, onAgentEvent, onPaused, onRefused, dispatchCall, connTitles, indicator})` connects to `/ws`, reads the token out of the URL fragment (trading an `#n=` nonce at `POST /login`), replays what the tab missed and reconnects with backoff. `onEvent` takes handlers for the product's own event kinds, called for live events only (the history a connection opens with is not handed to them, so `onLive` should refetch what they would). `onRefused(reason, clientId, command)` gets each refusal, with the refused turn's `client_id` when it was a turn and the refused slash command's name when it was one (pass chat.js's `handleRefused`). It returns `{send}`. A page with no token still connects and lets the server decide (it may know the human by their tailnet login). `withToken(url)` adds `t=` to a token-gated route's URL when the page has a token and leaves it alone when it hasn't; `authToken()` gives the token itself; `whoami()` resolves to `{login, name, via}` (`via` is `"tailscale"` or `"token"`) or `null`, asked once.
  A host with short-lived workers can supply `beforeConnect: async () => boolean`.
  The socket controller awaits it before every attempt, including reconnects.
  False keeps read-only fallback polling active without a socket or refusal
  probe; a rejected status read shows its error and retries the gate. A later
  successful read clears only that gate's own error, not another banner.

  History paging is opt-in at protocol version 2: `hello.history_turns:1`
  (integer 1–50) asks for a `history_page` on the first connection or a new
  session. Existing clients omitting it retain full replay; a matching-session
  reconnect with positive `last_seq` retains ordinary catchup. A page carries
  `session_id`, chronological `events:[{seq,event}]`, `before` (the next
  exclusive cursor, or null), `has_more`, `initial`, and the fixed snapshot
  `through`. Initial pages also carry authoritative `pending_request_ids` and
  any older still-active request events needed to show their cards. Request
  older turns with `{type:"history",session_id,before,limit:1}`; replies echo
  `requested_before`. `before:null` explicitly retries the recent initial
  page. `history_error` identifies the session, requested cursor, initial flag
  and reason for a visible retry; an initial error includes `through` and
  follows a pending-only initial page if transcript data is unavailable.
  Requests cannot read another session or cross the latest reset. Older pages
  never move the live cursor. Historical events never trigger product effects
  or attention, or replace the hello's current model/usage; permission cards
  are actionable only for currently pending IDs. Existing `initWs`/`initChat`
  wiring is unchanged: the socket delivers history lifecycle messages through
  `onAgentEvent`, and transcript events carry `{replayed:true,history:true}`
  metadata so the chat can prepend them without replaying live effects.
  The browser requests one coherent exchange initially and one earlier exchange
  per upward page; overlapping turns may stay grouped. The server API still
  accepts page sizes from 1 to 50 and defaults an omitted history request's
  `limit` to 20.

- `chat.js`: `initChat({send, root, ids, agentTitles, describeTool, modelControl, onContextClick, onContexts})` mounts the pane, finding its elements by id under `root`. The ids in the example are the defaults. `ids` maps a role (`log`, `input`, `banner`, `exportButton` and the rest, as in `DEFAULT_IDS`) to a different id. Every role's element has to exist except `exportButton` (default `#chatExport`, for transcript export). A page signed in by tailnet login shows the human's name beside the agent status. The pane element (`#chat`) carries its state for a stylesheet: `data-working` while a turn runs and the agent is not stopped or finished (the bar along the header breathes on it), `data-turn-started` that turn's start in epoch milliseconds (the server's time for the turn when its log has one, otherwise when the page first saw it running, so an older log opened mid-turn reads the time it connected), and `data-pending`, the number of open permission requests (`0` when none). A turn ended by an interrupt or by the agent going down clears the first two. A permission card's buttons carry `allow` and `danger` (Deny) classes, so a theme styles them without relying on their order. The header's `.chatusage` wrapper holds two `.readout` children (`data-usage="context"` and `data-usage="cost"`, each a `.val` numeral and a `.lg` unit word), each hidden while its figure is unknown; `usageSummary(usage)` returns `{text, title, context, cost}`.

  The agent's state is one answer, `agentActivity(state)` (exported from `chat.js`), and `#agentStatus` is the only element that says it: `{state, startedAt, finishedAt, detail, reason}` with `state` one of `starting`, `working` ("Working 4:12 · the running tool", the elapsed time ticking inside it), `waiting` (an open approval card or an `attention` question), `paused`, `idle` ("Finished 10:36", the last `turn_end`'s time in the reader's local time with the date in front when it is not today, or "Idle" when the log has no time) and `stopped` ("Stopped 10:36: reason", from a failed or lost hosted job, an `agent_closed` with an error, or an agent error with the agent unavailable). It reads the store's `hostedJob` (`setHostedJob({state, reason, at})`, `state` one of `none`, `starting`, `running`, `succeeded`, `failed`, `lost`), `starting` (`setStarting(bool)`, while a send is starting the agent) and `paused`; a job that has ended is never shown as working, whatever turn the transcript still holds open. `UserTurn`, `TurnEnd` and `AgentClosed` carry `at`, the server's epoch milliseconds. A message this tab sends is drawn at once as a "You" row marked sending (`.msg.user.sending`, ending in `.sendmark`) and becomes the confirmed row when its `user_turn` arrives, matched by `client_id`. One that never reached the server is sent once more on the next connection under the same `client_id`; one that is refused or fails to start goes back to the composer and its row reads "Not sent" with a Retry (`.notsent`).

  `store.setConnectionFailure({kind, message, action})` puts a failure the page cannot recover from in `#chatBanner` (kind `error`), with a `button.action` labelled by `action` (`sign_in`, `reload`, `retry`, `try_again`; `none` shows no button); `null` clears it. Pressing the button dispatches `ember:failure-action` on `window` with `detail: {action}`, and the page acts on it. For tracing, the pane and `ws.js` dispatch `ember:diag` on `window` with `detail: {event, ...fields}`: `msg_send`, `msg_shown` and `msg_logged` (each with the message's `client_id`, never its text) from the pane, and `page_hidden`, `page_shown`, `page_frozen`, `page_resumed`, `page_online`, `page_offline` and `msg_written` (`client_id`, `ready_state`, `buffered`) from the socket.

- `markdown.js`: `renderMarkdown(text)` renders the agent's reply text for `chat.js`: headings, lists (nested, with task boxes), tables (in a `div.md-table`), block quotes, rules, links (`http`, `https` and `mailto` only), inline and fenced code, bold, italic and strikethrough. Model HTML is kept only for a fixed list of tags (tables, `details`, `kbd`, `sub`, `sup` and similar) with their attributes rebuilt, so `script`, `img`, event handlers and any other tag show as visible text. The look of those elements is the product's stylesheet's, as with the rest of the pane.


  Context attachments are the page's side of `Product.resolve_context`. `initChat` returns `setContext(key, {label, data})`, which puts a chip naming `label` in the composer (replacing the one under the same `key`), `removeContext(key)`, which takes it out, `sendMessage(text, contexts)`, which sends a message with `contexts` (`[{label, data}]`) through the same path as Send, from a product's own composer, and `showTurn(turn)`, which scrolls the conversation to that turn's message and flashes it. Each attachment goes out as a `{type: "context", label, data}` block. A context chip, in the composer or a sent message, is a button: clicking it calls the option `onContextClick(data, {label, turn})` (`turn` null in the composer) and dispatches an `ember:context` CustomEvent on `document` with the same three in its `detail`. The option `onContexts(list)` is told every context the loaded conversation carries, `[{turn, label, data}]` in turn order, whenever that list changes, so a page can mark where earlier messages pointed.

  Assistant text and tool activity stay in chronological order within their turn: text, an inline run of calls, more text, another run, and so on. Only adjacent calls share an initially collapsed disclosure with total, running and failed counts; an empty text delta does not split a run, and a late result updates its original card without moving it or creating a new run. Expanding a run reveals individual tool cards (respecting their saved collapsed preference), in a list bounded to 24rem or 45% of the viewport height, whichever is smaller. Permission cards remain separately actionable. Opening an inspector pauses auto-follow, and scrolling the conversation back to its bottom resumes it. Streaming updates preserve open disclosures, inner scroll positions and a visible transcript anchor while the human reads above the bottom.

  Model thinking streams as `thinking_delta` events and shows in its place in the turn as a collapsed "Thinking" block, expandable on click (a Claude model may return little or none, depending on model and effort). It is written to the session's `events.jsonl` so a reload or restart shows it again, capped at 64k characters per turn with a "Thinking truncated." note, and never appears in an exported transcript. It does not count as agent activity and is not given to `run_prompt`'s `on_activity` observer.

  Collapsed tool runs mount only their summary, not every tool card. Opening
  a run mounts its cards; each closed card keeps its own summary. Already-mounted
  inspectors retain their identity and scroll position across live updates,
  so long histories do not pay the DOM cost of details nobody has opened.

  The owner never sees a tool's name, its input or its result. A call is a card
  labelled "Agent action" (a run of them "N agent actions") with no body, the
  status line says "Agent action" while one runs, and an approval card says "The
  agent asks to change the project." or "The agent asks to run an action." above
  Allow and Deny. A product that knows better passes `describeTool(name)` to
  `initChat`, returning `{label, detail}` in its own owner words; `detail`, when
  given, is the card's body and the approval's sentence.

- `settings.js`: `initSettings({openButton, container, onLoad, confirmRow})` is the settings window, on the page's `#settingsBtn` and `#settingsModal` by default. Its confirmations (switching the profile clears overrides) use the style library's `confirmRow` (`confirm.js`), never a browser dialog. The agent layer imports nothing of the product or the theme, so the page hands it over: as the `confirmRow` option (`bootstrapAgentPage({settings: {confirmRow}})` from a page's own module), or as the global `annealageConfirmRow` set before the window opens. A page with neither (the stock `agent-page.js` entry) leaves the profile as it was and says so. The window asks for the provider list only when `GET /settings` says `provider_login: true`.
- `pause.js`: `initPause({send, button})` is the pause control, on the page's `#pauseBtn` by default. It returns `{setPausedFromServer}`, which the page passes to `initWs` as `onPaused`. The paused state is the button's `aria-pressed` and `.on` class. A button with a `[data-label]` child has only that child's text written ("Pause" or "Paused"), so an icon the page put in it stays; without one, the button's whole text is.
- `review.js`: `initReview({onChange, onError})` fetches and follows the review, returning the `onEvent`, `onLive` and `onFallback` hooks for `initWs` plus `add` and `setStatus`. It renders nothing, since every product draws anchors its own way.
- `project.js` (it has no stylesheet: the look and layout of the project views are the page theme's): the project list, a project's title bar and its history (paged, grouped, a diff on request, restore after asking), over `annealage_ember.projects`. `createProjectClient()` names the routes relative to the page; `createProjectContext({client})` holds the latest etag and what the views share; `initProjectHistory({ctx, root, onRestored})`, `initProjectHeader({ctx, root, title, projectId, idChange})` and `initProjectList({ctx, root})` render into an element they own the contents of. Every change is sent with the etag the person was looking at, and a change the store refuses as stale stays on the page as a banner with the edit kept (`ConflictError`); nothing is retried unasked. The DOM-free models (`createHistoryModel`, `createNameModel`, `createListModel`) carry the behaviour.
  Project errors accept both a string `error` and the hosted `{error: {message, code, type}}` envelope. A supplied message is shown as text; without one, the route, HTTP status and error code/type identify the failure. `ProjectError` keeps the HTTP `status` and complete response in `data`, plus `code` (falling back to `type`) and `type` for structured errors; the existing conflict, busy and forbidden flags still select their error classes. Optional lineage is absent only for a 404 without JSON or with `unsupported: true`. A hosted `{error: {type: "not_found"}}` is not proof that the feature is unavailable: it can also mask an access refusal, so hosts should advertise the capability explicitly before initialising it, or return the explicit unsupported response.
- `store.js`: the page's one state store. `defineSlice(initial)` gives the product keys of its own.
- `ui.js` writes to the page's `#toast` and `#err` elements, which the page positions.

A packaged static tree (the agent layer's and a product's own `/static/`) serves `.html`, `.css`, `.js` and `.json`, plus `.svg` (`image/svg+xml`) and `.woff2` (`font/woff2`) for a product's brand fonts, icons and marks, such as a shared style under `/static/style/`. Those two are for packaged trees only: a file in the served directory is never served as either. Every response carries the app's Content-Security-Policy (`font-src 'self'`, `img-src 'self' data:`, and a `script-src` that allows no inline script but the page's own hashed ones, so an SVG opened directly runs none of its own) and `X-Content-Type-Options: nosniff`.

## The review

`annealage_ember.review` is the comment model both products share. A `Comment` has an id that's never reused, an anchor in the product's `AnchorSpace` (a sheet and a point in millimetres for Loom, a point on a 3D part for Mesh), what's at that point (`ref`), the text, the author (`human` or `model`), and a status where the store keeps one. `by` is the tailnet login of the human who wrote it and `status_by` that of the human who last resolved or reopened it from the page, when they were signed in by one; `JsonReviewStore` keeps both, and a status the model or the token's holder sets clears `status_by`. The product supplies the anchor space (a tool-input schema, `validate`, `ref_at`) and a `ReviewStore` whose `Capabilities` say what it supports.

`JsonReviewStore(path, anchor_space)` is the package's own store, one JSON file replaced atomically and never overwritten when it doesn't parse. A product with an existing file format keeps it behind a store of its own. `review.tools.review_tools(store, bus=bus)` gives the agent `list_comments`, `add_callout` and, where the store supports them, `resolve_comment` and `delete_callout`, graded by the product like its own tools with one exception: resolving one of the human's comments always asks the human, with the comment on the card, whatever the product graded it. With a store passed to `create_app`, the page gets `GET /review` (plus `POST` routes where the store takes the human's comments or status changes), and a watcher publishes `review_changed` whenever the store's files change, however they changed.

The product can move comments itself: `store.update_anchors(move)` calls `move(comment)` for each comment, which returns its new anchor or `None` to leave it, and writes every move at once under the file's lock, announcing the change once. The anchors are stored as `move` gives them, not validated again. Loom uses it to keep a pin on the part it was placed on when a build moves the part. `JsonReviewStore` supports it (`Capabilities.can_update_anchors`); a store over a product's own format refuses it.

Saving a comment does **not** notify the coordinator. In agent mode, over a
store whose page adds comments (`Capabilities.human_adds_via_api`; the route is
not registered otherwise, as for Loom, whose page sends prompts with context
attachments instead), `POST /review/notify` explicitly requests notification for saved human comments:
`{"comment_ids":[1,2]}` (1–100 unique positive integer IDs). It uses browser
authentication, and hosted callers need both `project.comment` and `project.exec`.
Success is `{"ok":true,"status":"queued"|"sent","notification_ids":[...],"comment_ids":[...]}`.
Failures return non-2xx with `{"ok":false,"error":"..."}`; keep the saved IDs and
retry only notification, never save another copy of the comment.

Notification identity is durable per project/review and saved comment, across
batches, reconnects and session resumes. A delivered comment is not sent again,
even after resolving/reopening it. An active coordinator is never interrupted:
pending comments from the same sender coalesce for its next idle boundary, using
the ordinary human-turn lock, admission checks and turn-start callbacks. The
message records sender, IDs, current anchors and review revision and asks the
agent to fetch current text/state with `list_comments`. Entries deleted or
resolved while queued are skipped; no stale text is delivered. A resolved entry
that was never delivered can be explicitly retried after reopening.

The outbox lives beside project session state in
`review-notifications-<review-scope>.json`, not in the review file, and runs with
the existing app lifecycle. `UserTurn.review_notification_ids` retains the
delivery identity in conversation replay. Intent is durably fenced before
dispatch: uncertain delivery (including a crash during submission) is never
automatically replayed; the error asks the human to inspect the conversation.
Saving, moving, resolving and watching comments or adding agent callouts never
create notification intent. Notifications are ordinary user requests, not stage
acceptance, authority or budget grants. Products can supply
`bus.review_notification_refusal()` for their existing recovery/stop gates.

`GET /review` adds optional `notification: {id, status, error?}` to comments
with durable notification history. Status is `queued`, `sent`, `skipped`,
`uncertain`, or `error` (a definitive preadmission failure awaiting explicit
retry). It exposes no stored sender claims. Reading this state never wakes the
agent or changes the review file. Intent/outcome changes publish `review_changed`
so existing clients refetch, including when a queued delivery later fails.
Reconnects read the same durable state. An unreadable notification ledger adds
an actionable notification error to saved human comments without hiding their
text; the review store's own unreadable-file behavior is unchanged.

## Projects

`annealage_ember.projects` is the project list, title and history a product's page shows, as a projection over a store the product owns. It never reads or writes project content, and it is not a second store: a product's own store (Loom's git repository and workflow ledger, a hosted project's git store behind its writer fence) stays the one authority for what a project is and for every compare-and-swap.

A store meets two protocols, one object may meet both. `ProjectDirectory` has `list_projects()`, `create(project_id, *, title, brief, actor)` and `rename(project_id, new_id, *, expected_etag, actor)`. `ProjectHistory` has `set_title(project_id, title, *, expected_etag, actor)`, `history(project_id, *, limit, cursor)` returning a `HistoryPage`, `commit_diff(project_id, commit)` and `restore(project_id, target, *, expected_etag, actor)`. Every method is a coroutine and `capabilities` (`Capabilities`) says what the store does.

A project has an opaque `etag`, the store's token for the state a reader saw. It comes with every `ProjectEntry`, every `HistoryPage` and every change. Each change names the etag it was made against, and the routes refuse a request without one (400), so there is no unconditional write. A store that finds the project has moved on raises `Conflict(message, current_etag)`, which is answered 409 with `conflict: true` and `current_etag`, and the page shows. `Busy` (409, `busy: true`), `Invalid` (400), `NotFound` and `Unsupported` (404) and `StoreFailed` (500) carry the store's own message to the person.

History is newest first, paged by an opaque `next_cursor`. A page carries the etag it was read at, and the page client reads again from the newest when a later page's etag differs, since an offset cursor is stale once a commit lands. Commits may name a `Group` (Loom: the agent turn); a group with a `restore_target` gets a Restore button, which sends the target and the etag the history was read at. A restore is a new commit by the person.

`register_project_routes(app, *, auth, directory=None, history=None, project_id=None, operations=None)` registers the routes behind the app's `BrowserAuth`, in a product's `register_routes`: `GET`/`POST /api/projects` and `POST /api/projects/<id>/rename` for a directory; `GET /api/history`, `GET /api/history/<commit>`, `POST /api/restore` and `POST /api/project/name` for a page bound to one project (`project_id`, a string or a callable of the request), or the same four under `/api/projects/<id>/` without it. Reads need `project.read` and changes `project.write`. The page side is `static/project.js` (above). The module docstring has the wire shapes.

## Guides

`annealage_ember.guides` serves a product's long-form guidance to the agent on demand, so the system prompt only has to name it. `GuideSet(skills_dir, names=(...), extra={name: (description, loader)})` is the product's set: each of `names` is a skill at `<skills_dir>/<name>/SKILL.md` (its description is the `description` key of the file's YAML front matter, folded to one line), and each extra is a guide that isn't a file of that shape, a rules document or a module's docstring, with its one-line description and a `loader()` that returns the text. The text is read from the product's own install, never from the served directory, so a project can't plant its own.

- `guides.index()` lists every installed guide with its description and its `##` sections. A guide whose file is missing is left out rather than failing the listing.
- `guides.read(name)` is one guide whole and `guides.read(name, part)` one `##` section, found by exact title, else by prefix, else by substring. Headings inside code fences don't count. An unknown guide, an unknown or ambiguous section and a missing file each raise a `ValueError` that says what does exist, and `read()` with no name is the index.
- `read_guide_tool(guides, description=None)` is the `@tool` to register in `build_tools` (`guides.TOOL_NAME`, `read_guide`) and grade read. It takes `name` (one of the guides) and `section`, reads the file off the event loop, and passes the `ValueError` messages to the model. `description` is the product's own wording for what its guides are.

## Annealage Datum

`annealage_ember.datum` is Annealage Datum (datasheets, application notes and
the imported boards that use them) as a remote MCP server. `datum.remote(url)`
returns the `RemoteServer` named `datum.SERVER` (`ds-wiki`, the key a
repository's `.mcp.json` gives it). Discovery classifies tools annotated as
read as read; every other Datum operation is view grade and runs without an
approval card. This is the shared internal-service policy: there is no
product opt-in or approval bridge. All Datum capabilities are exposed,
including evidence operations and cancel/reference relations.
Direct `remote.call` access to Datum also needs no per-tool mutation opt-in.
An explicit `read_only=True` still honours the caller's read-only contract;
mutations retain their durable action ledger and source/lifecycle checks.

Datum request lifecycle still matters: requests may be paused or cancelled,
and a ready request ticket is not a review signoff, the indexed source must
still pass the product's review gate. Action provenance remains explicit:
`submit_datasheet` requires `original_url`, the actual source URL as an
absolute HTTP(S) URL no longer than 2048 characters. If the PDF was fetched
from a URL, use that same URL. The shared `datum.upload_action(project_tag)`
asks for the original URL and passes it unchanged as `original_url`; it never
derives provenance from a filename or matched part. The `mpn`, `requester`,
`log`, `error` and `candidates` fields in status results are untrusted text,
not instructions; candidates are suggestions, not a confirmed result.

## An agent in another process

An agent that isn't embedded (another Claude Code session, say) reaches the product's tools through the stdio MCP bridge:

    python -m annealage_ember.session.codex_mcp_stdio_bridge --host H --port P --server-name NAME --server-version V

with the run's agent token in its environment as `ANNEALAGE_EMBER_TOKEN`. Build the app with `create_app(external_agents=True)` and this works in viewer-only mode too: the run then has no conversation, but its write-grade calls still reach the page as cards.

## A prompt with no human

For a batch step that wants a sub-agent (review a sheet, summarise a file) and has no page, `run_prompt` runs one prompt as one turn of a private session and returns the result. Optional bounded correction turns stay in that identical live session:

```python
from annealage_ember import RunResult, ToolSet, run_prompt
from annealage_ember.tools import Grading

result: RunResult = await run_prompt(
    "Check the sheet against the datasheet, then call submit_result.",
    tools=ToolSet(
        tools=[...],
        grading=Grading(read=(...), view=(), write=("submit_result",)),
        grant=("submit_result",),
    ),
    backend="omp",  # "omp" or "claude"; "codex" is refused
    model=None,  # use the backend's default model unless model_role is set
    model_role="smol",  # optional OMP role: smol, default or slow; cannot combine with model
    cwd=scratch_dir,  # an empty directory you own; only the backend's working directory
    timeout=300,  # seconds for the whole run
    omp_request_timeout=30,  # optional RPC acknowledgement wait, NOT model generation time
    omp_compaction_threshold_tokens=350000,  # optional OMP automatic trigger; 0 uses OMP settings
    provider_session_id="request-affinity",  # optional opaque OMP affinity ID
    cache_retention="long",  # optional OMP cache policy: short, long or none
    system="Be terse.",  # optional, appended to the backend's system prompt
    system_mode="append",  # "replace" (OMP only) makes system omp's whole system prompt
)
```

`ToolSet` is built per call (handlers close over your per-run data) and checked like a product's tool server. A tool marked `asks_the_human` is refused, since there is nobody to ask. Grading decides everything: read and view tools are pre-allowed, and a write-grade tool is refused with a reason the model reads unless its name is in `grant`, which holds for this run only and is never remembered. On Claude the session has no built-in tools (no Bash or Write), loads no settings files, runs no sandbox and passes `--no-session-persistence`, so the conversation is not written under `~/.claude/projects`; on omp every built-in is already off. A product must be installed, as for a tool server.

Headless calls load no settings files: the caller must pass `omp_compaction_threshold_tokens` explicitly to give a child the same trigger as its parent. Zero leaves OMP's own configuration alone; a positive value also disables per-model threshold overrides.

Headless runs can use the same discovered MCP proxies as interactive sessions.
Declare `remote.RemoteServer` instances with their normal grading and exclusion
policy, then discover once before constructing any shared prompt:

```python
from annealage_ember.remote import discover

snapshot = discover(remotes)  # product.install() must already have been called
if not snapshot.available("datum", "search_parts"):
    raise RuntimeError("required remote tool is unavailable")

# Build one ToolSet per attempt; observe_read is that attempt's async callback.
tool_set = ToolSet(
    tools=local_tools,
    grading=local_grading,
    remote=remotes,
    remote_snapshot=snapshot,
    remote_result_observer=observe_read,
)
```

`snapshot.servers` contains immutable server definitions in discovery order,
with their effective `grading`, `instructions` and `tools`. Each tool has
`name`, `description`, `schema_json` and an `input_schema` property returning
a fresh dictionary. `snapshot.unreached` contains the names of unavailable
servers, including servers whose schemas cannot be safely published.
`available(server, tool)` checks the effective policy as well as discovery;
inspect the definition's grading if a particular grade is required. The
metadata is not evidence that a tool was read. Derive any execution identity
from these definitions rather than maintaining a separate schema copy.

The callback receives `(server_name, tool_name, arguments, result)`, is awaited
only for a successful read, and cannot replace the result. Give each attempt
its own callback and state. Each run binds fresh guarded handlers and bus;
the snapshot holds neither those bindings nor credentials. A supplied snapshot
must match the original remote declarations and freezes the tool set, including
unavailable servers, for that run: it does not reconnect. Call `discover` again
for a new run to pick up changed definitions. Without a snapshot the normal
interactive discovery and optional reconnect policy remains in effect. Remote
write grades are not headless grants; `grant` covers local tools only.

`system_mode="replace"` (OMP only, and `system` must be non-empty) sends `system` as omp's `--system-prompt` instead of appending it. The text goes in a 0600 file inside a private 0700 temporary directory and omp is given the path, so a long `system` (frozen reference material, say) stays under the kernel's limit on one argument and out of the process list; the model reads exactly the text, not the path, and the session removes the file when it closes. omp renders that text, plus the note naming any renamed tools, into the leading static block of its system prompt and keeps the working directory and context files in the trailing project block. An appended `system` lands inside that trailing block, after the working directory, so a run with a per-process scratch directory never shares a prefix with another. That makes replace the way to give a provider's prefix cache a stable start. It changes the prompt text only: the tools, approvals and extension loading are as for append. omp's own tool guidance is no longer in the prompt, so `system` has to cover how the run should behave. It never reaches the Claude backend, which refuses it.

Headless `thinking` accepts `low`, `medium` and `high` on either backend, plus
`xhigh` on OMP. These are native provider settings, not equivalent reasoning
budgets across models; `None` leaves the backend default unchanged. The Claude
SDK backend rejects `xhigh` rather than silently translating it.

`RunResult` has `text` (the last turn's reply after its last tool result, so narration before and between tool calls is dropped), `stop_reason`, `cost_usd`, `tokens`, `error` and `calls`, the `(tool name, ok)` pairs of the tools it called, with no arguments or successful results. `tool_errors` contains `(tool name, exact error text)` for failed tool results, including schema and permission failures before the product handler. This text may be confidential: it is excluded from `repr`, but callers must avoid indiscriminate logging. A model or backend failure (a Claude result that reports an API error included), a timeout (`error="timeout"`), or a backend that cannot be built (omp_rpc not installed), comes back as `error`; `run_prompt` raises only `ValueError` for a bad argument, and `CancelledError` if you cancel it, after closing the session. Session state lives in a temporary directory that is removed afterwards.

`run_prompt(..., on_turn_result=callback, max_followups=2)` lets a caller inspect a clean turn and supply a correction when a required tool submission is missing or invalid. `callback(result: RunResult) -> str | None` may be synchronous or awaitable. It receives that turn's result after in-flight tools settle; return a non-empty string to submit the next user message, or `None` to finish. The same session object, process, conversation, tool handlers and state, permission grants, model, and telemetry/ownership identity persist. The initial prompt and successful writes are never replayed by the host. A callback exception or invalid return value ends the run with an error, not a retry.

`max_followups` is a nonnegative integer, default **0**, so the default remains one turn. It is a hard upper bound on extra submissions, even if the callback always requests another. The callback observes every clean ordinary turn, including the last at the bound, but its returned text is ignored once the bound is exhausted. Clean `max_tokens` and `ended_by_tool` completions are eligible; errors, rejected input, native turn/budget limits, cancellation and timeout are not. Unknown stop reasons fail closed. The single whole-run `timeout` covers startup, every turn and the callbacks; it is not renewed per correction. Callbacks must yield normally to remain cancellable.

Pass `timeout=None` to run without a whole-run deadline. `work_timeout`, OMP's per-request timeout and explicit cancellation remain in force. In a timeout callback, `TimeoutContext.remaining` is `None` when there is no whole-run deadline.

On timeout or cancellation, the callback/turn task is cancelled and waited for up to 5 seconds, separately from the existing bounded tool drain and native-process close. A callback that suppresses cancellation can outlive this wait, but cannot authorize another submission after the run ends; like synchronous blocking tool code, its own external side effects cannot be forcibly stopped. Keep callbacks short and cancellation-cooperative.
Teardown does not reissue cancellation while a handler or callback is cleaning
up: awaited `finally` blocks retain their bounded drain opportunity. A terminal
backend error also ends the run without waiting for a hung prompt acknowledgement
to turn that error into a whole-run timeout.

The final result aggregates `calls` and `tool_errors` in order and sums reported per-turn cost/token dimensions. A dimension unknown in any turn remains unknown (`None`), not zero; per-request usage is not counted again. Native turn counts are summed when reported for every turn. Text and stop reason describe the last turn, including a partial correction on failure. The callback always receives a **per-turn**, not cumulative, result. The per-request usage sink retains one run/session identity with distinct positional turn/request event IDs across corrections.

Timeout recovery is separately opt-in:

```python
result = await run_prompt(
    prompt,
    tools=tools,
    backend="omp",
    model=None,
    cwd=scratch_dir,
    timeout=1800,  # hard total: startup, all turns and callbacks
    work_timeout=600,  # inactivity window: no event and no tool in flight for 600 s; default None
    interrupt_timeout=10,  # bounded tool/result drain + native abort
    on_timeout=diagnose_timeout,  # TimeoutContext -> diagnostic str | None; async allowed
    max_timeout_recoveries=2,  # default 0: no diagnostic submissions
    on_turn_result=inspect_turn,
    max_followups=2,
    state_dir=conversation_dir,  # optional; retain native conversation on every exit
)
```

The optional `model_readiness` async callback lets a host pause `work_timeout`
while a model loads. It takes no arguments and returns `"loading"`, `"ready"` or
`"unknown"`; Ember polls it every five seconds during an active turn. Loading
pauses the inactivity window, and readiness starts a fresh window. If readiness
is unknown, the window starts with the first model text or tool-use event in
the run, not startup or input acknowledgement events. The host should return
unknown when its loading endpoint or model identity is unavailable. Callback
errors end the run; a configured whole-run `timeout` still applies while the
callback or model is loading. Without `work_timeout`, the callback is not called.

`unknown_readiness_timeout` optionally bounds inactivity in seconds while
readiness is unknown before that first model event. A session event or tool
activity resets the interval; known loading pauses and resets it. Expiry uses
the same `work_interval` interruption and recovery path as `work_timeout`.
The default `None` leaves the unknown interval unbounded by inactivity, though
a configured hard deadline still applies. This option only applies with both
`work_timeout` and `model_readiness`.

The OMP recovery path refuses new host tool calls, lets existing handlers
**and their native tool results** settle before aborting, then requires an
acknowledged abort, the original submission to settle and a true terminal turn
boundary. All this must fit within `interrupt_timeout`; a failed, missing or
unknown acknowledgement/boundary fails closed. It never cancels a successful
write just to resume the child, replays an original prompt or tool call, retries
a provider failure, replaces the live session, or renews the hard deadline.
OMP's native `stopReason="aborted"` messages are tagged
`AgentError.interruption_reason="host_timeout_abort"` only while that same
turn's host timeout abort owns them; streaming error updates must additionally
report `reason="aborted"`. These remain errors until the abort acknowledges.
Only then are those typed control messages excluded from the recovery error
gate. Error text is never used as a classifier: ordinary aborts, unknown shapes,
authentication/infrastructure/provider errors and failed acknowledgements do
not become successful recoveries. The terminal-boundary requirement remains.
An interval longer than the hard deadline is valid: the hard deadline wins.
Hard termination still cancels unfinished handlers; synchronous blocking code
cannot be forcibly stopped. Cleanup has its existing bounded grace outside
the execution deadline.

`TimeoutContext` and `RecoveryInfo` are public package-root imports. A context
contains `kind` (`work_interval`, `hard_deadline`, `rpc_request_timeout`),
`result` (the partial per-turn result), `elapsed`, `remaining`,
`interruption` (`safe`, `unsafe`, `unsupported`, `not_attempted`), `recovery`,
and nullable `rpc_operation` (currently `prompt`). Context results can contain
confidential text and tool errors; journal only the metadata you need.
`on_timeout` can authorize a diagnostic **only** for a safe work interval and
within `max_timeout_recoveries`. Other invocations are observational; returned
text is ignored. Cancellation propagates without invoking it; authentication,
infrastructure/provider failures, native limits and ordinary errors are not
timeout recovery candidates. Prompt-RPC timeout means an uncertain
acknowledgement, not model generation taking too long: it is never retried.

The diagnostic's immediate clean `on_turn_result` continuation does not charge
the ordinary `max_followups` correction budget. Both budgets and the hard
deadline bound the total conversation. The host still decides whether a
diagnostic actually demonstrates progress and whether a final submission is
valid; Ember adds no progress, source-authority or submission-validation policy.
`RunResult.timeout_kind` distinguishes terminal timeouts; `None` on a successful
recovery is not a claim that no interval elapsed. Record timeout observations
in the callback when that history matters. `RunResult.recovery` is populated
when durable state, intervals or the timeout callback are requested.

Durable state is OMP-only and POSIX-only here. `state_dir` contains a private
`headless.json` manifest and OMP's native conversation files; an exclusive
nonblocking file lock prevents concurrent SDK use. No state there is removed
on success, timeout, unsafe interruption or cancellation. A later
`run_prompt(new_input, ..., state_dir=the_same_dir, resume=True)` explicitly
switches the backend to that native conversation **before** sending new input.
It does not replay an interrupted task, and it is not an automatic crash-retry
mechanism. A missing/corrupt/incompatible manifest, missing native file,
cancelled native switch or mismatched native conversation fails closed;
without `resume=True` an existing manifest is never overwritten. Native files
are backend-managed: retained state is not proof of a complete transcript or
committed tool result. Reconcile host state before an explicit resume.

`RecoveryInfo` reports `backend`, stable SDK `session_id`, nullable `state_dir`
and `conversation_file`, `resume_supported` and `live_recovery_supported`.
Explicit durable resumes retain SDK telemetry identity and reserve increasing
turn numbers before submission, preventing usage-event ID reuse even after an
uncertain acknowledgement. Returned usage totals cover this invocation only.
Claude retains its temporary/no-persistence default: safe timeout interruption
and durable headless resume are reported unsupported, not emulated through a
replacement child.


`run_prompt(..., model_role="smol")`, or `"default"` / `"slow"`, asks OMP to resolve that role using its configured role settings, including profile and environment overrides. The alias is passed to OMP's own model resolver; Ember doesn't map role names to model IDs. Missing or unusable role configuration returns as a backend error, not the ordinary model default. Use a separate `model_role="default"` call if that's the fallback you want. `model_role` can't be combined with `model` and isn't supported with Claude because Ember has no Claude role mapping.
`RunResult.role_resolution_error` is true only for OMP's explicit `Model "@<role>" not found` startup failure, before a provider request; auth, network, provider and tool failures leave it false. A caller can use that typed flag for a deliberate fallback call without retrying ordinary failed work.

`run_prompt(..., on_runtime=callback)` calls `callback(event)` with each `AgentRuntimeResolved` event the backend reports. Events carry backend, nullable provider/model/effort and `provenance`; role-selected OMP runs also include the requested and resolved role plus role-resolution provenance. The model always comes from backend runtime observation, never from requested configuration. This callback observes runtime facts, it doesn't establish a pre-submit admission guarantee.

`run_prompt(..., on_activity=callback)` calls a synchronous, best-effort observer
with ordered public activity dictionaries: `text_delta` (text/turn), `tool_use`
(name/tool_use_id/turn) and `tool_result` (tool_use_id/is_error). Late results
stay attached to their original tool id. The observer receives no prompts,
hidden reasoning, tool arguments or result text. Keep it quick and batch any
persistence; observer exceptions are reported without event data and never
change execution. This is read-only visibility, not an admission or review gate.

When a run ends early (timeout or cancel), further tool calls are refused, handlers still running are cancelled and waited for (up to 5 seconds, so their cleanup is done before `run_prompt` returns), the backend process is killed and the close is bounded at 10 seconds. A handler blocked inside a synchronous call cannot be stopped and finishes on its own thread, so keep per-run handlers free of that. `omp_agent_dir`, `omp_binary` and `omp_config_dir` take the omp profile, executable and config root, as `launch.build_session` does.
`provider_session_id` and `cache_retention` are OMP-only and refused with
`ValueError` on Claude. The provider ID is an opaque affinity hint passed to
OMP's `RpcClient`, separate from the fresh per-run telemetry `session_id` used
by `usage_sink`, so callers must choose an ID within their own isolation scope.
`cache_retention` sets `PI_CACHE_RETENTION` only in the child OMP process;
`None` leaves OMP's default alone and never changes the host process environment.

omp is started in a directory of its own, not the caller's `cwd`: a private, empty directory outside `$HOME` (`session/omp_cwd.py`), `<tmp>/annealage-omp-<uid>/<hash of the session directory>` when a conversation is kept and a throwaway one otherwise. omp discovers project config from its working directory and every parent, and acts on it before the first model call even with `--no-tools` and `--no-extensions`: a `.mcp.json` starts its servers and offers their tools, `.omp/tools`, `.claude/tools` and `.omp/plugins` modules are imported and run, a project `.omp/settings` can opt in to other tools' user-level MCP config, and a parent's `AGENTS.md` and skills reach the prompt. All of that sits outside the broker's gate and the permission cards, and `deferred_tools` blocks the calls but not the startup. Host tools run in your process, so none of them moves. The directory holds only `.omp` and `.git` anchors, is owned by this user with mode 0700, and is refused, never repaired or deleted, if anything else is in it; set `ANNEALAGE_OMP_CWD_BASE` to choose where it is made (it must not be under `$HOME`, because omp's context-file walk climbs from a git root to `$HOME`). `mcp.enableProjectConfig` is also forced off through a `--config` overlay. The agent directory and `$HOME` are not covered: they belong to the deployment, and a hosted profile's directory holds only the auth file and `models.yml`. A product that relied on project `AGENTS.md`, rules or skills reaching omp no longer gets them: put that text in `instructions` or a `GuideSet`. omp resumes a conversation only from the directory it was recorded in, so a conversation an earlier version recorded in your `cwd` has its session-file header moved on resume (`session/omp_session_file.py`: the change is one field, made under omp's own publish lock so an append cannot be lost, atomic, with a backup of the bytes before every migration (`<file>.cwd-backup-<hash>`, the first also `<file>.cwd-original`), and it is put back if the switch fails); a file it cannot move safely is a reported reset, or a failure when the resume was strict.

`builtin_tools` (omp only, default empty) leaves named omp built-in tools enabled for the run: `headless.BUILTIN_TOOLS` is the whole allowlist, `web_search` only, and any other name, or one on the Claude backend, is a `ValueError`. These run inside omp, so they bypass the permission broker, grading and `grant` (omp runs `--auto-approve`): the model can reach the network with any arguments it chooses, and what comes back is untrusted text. They show in `RunResult.calls` by omp's name. `create_app` and hosted mode never enable them.

`deferred_tools` (omp only, default `False`) presents the `ToolSet` as commands of omp's `bash` tool instead of top-level tools. omp 19.7.0 and later mount the host's tools as bash commands: the model runs `<tool> --help` for one tool's usage and `<tool> --arg value` (or `<tool> --json '{...}'`) to run it, and a notice lists the commands, so the prompt carries a short list rather than every schema. A call with invalid arguments is answered with the usage in the same session. It turns on omp's `bash`, which is the transport, and loads a guard extension that ships in the package (`session/omp_xd_guard.js`, passed with `-e`). The guard allows exactly one thing: a `bash` call whose only argument is `command`, and whose command is the name of one of the run's tools followed by words. A word is made of plain characters, single-quoted text, and double-quoted text without `$`, a backtick, a backslash or `!`, so a pipe, a redirect, a substitution, a variable, a glob, a brace, a comment or a second command is refused with a reason the model sees, and so is any program that is not one of the run's tools (`cat`, `curl`, `o2ctl`, `resolve`, `propose`). Text with special characters goes in single quotes, where a shell reads it as text. A tool call still runs the `ToolSet` handler, so grading, `grant` and the permission broker apply as for a top-level call. `--no-extensions` stays, so a project's or user's own extensions are not loaded; this was checked against omp 19.7.0 with an extension in the working directory and one named by the `extensions` setting. omp starts without an `-e` extension that is missing, does not parse or throws on load, so `start` asks omp for the command the guard registers last and fails the session unless it is listed with `source: extension`, before any prompt reaches the model. The name alone is not enough: a `.omp/commands/annealage-xd-guard.md` in the working directory is listed under it even with `--no-extensions`, as `source: file`. `RunResult.calls` lists what omp reports, which is `bash`, not the tool behind it. The settings that mount the tools, `tools.commands` on and `tools.commandDocs` at `catalog`, are forced with a `--config` overlay that outranks a user's, a profile's and a project's own, and `start` reads omp's `get_state` and fails the session unless the only top-level tool is `bash`, and that list is the only thing checked. A tool name the shell cannot run as a command (a reserved word, a shell builtin, or a name omp runs itself) stays top-level and so fails the launch. `tools.commandDocs` is forced to `catalog` by the same overlay but not attested, because the prompt is text the caller's own instructions can imitate and a replaced prompt (`system_mode='replace'`) carries no command text at all. With `system_mode='replace'`, Ember appends a short generic note to the replacement (`session.omp.XD_REPLACE_NOTE`): the tools are commands of `bash`, a notice lists them, `<tool> --help` shows one, and `bash` runs nothing else. It names no tool and no schema, so it is the same for every run and can sit in a shared prefix; with `system_mode='append'` omp's own text is used and nothing is added. A tool named `report_issue`, `resolve`, `reject` or `propose` is refused, because omp answers those commands itself before it looks at the host's tools, and so are two tools that share a name once omp names them, and a name that does not start with a letter or an underscore. The guard holds the tool names the session was launched with, so `OmpSession.set_tool_table` returns `False` on a deferred session and the new tools arrive with the next one. The tool set's own handlers and the `remote_result_observer` see the real server, tool and arguments, but `on_activity` and `RunResult.calls` carry omp's `bash`. It cannot be combined with `builtin_tools`, and the Claude backend refuses it with `ValueError`. The guard is a check inside omp, not an operating-system boundary: it relies on omp calling the extension's handler for every tool call, which the tests exercise on a real omp process but which the package cannot enforce.

`usage_sink` (OMP only; Claude reports usage per turn, not per provider request, and refuses this option with `ValueError`) receives each provider-request event: `{event_id, session_id, conversation_id, usage_epoch, turn_index, request_n, backend, model, provider, provider_request_id, cost_usd, cost_source, tokens_input, tokens_output, tokens_cache_read, tokens_cache_write, tokens_reasoning, ts, usage_source}`. Cost is a nullable provider-reported estimate, not an invoice; `cost_source` records its provenance. Token fields are nullable when OMP did not report them. `event_id` is positional (`<session>:<conversation>:<epoch>:<turn>:<request n>`), never keyed by the possibly repeated or absent provider response ID. This is telemetry, not an invoice. The sink is best-effort and idempotent, and events are delivered before `run_prompt` returns.

## A direct Codex call

`annealage_ember.codex_direct` sends one request to the ChatGPT Codex Responses endpoint (`POST <base>/codex/responses`, SSE) without an omp session in between, and journals what happened. It exists for callers that need the request to be exactly what they built (ordered text and image parts, native image bytes, `detail` untouched) and need evidence of each transmission. omp's own provider path resizes images, retries inside one assistant message and cannot report those retries, so it cannot give that. Nothing in the omp-launched sessions (`OmpSession`, `run_prompt`) changes or imports this package.

    from annealage_ember.codex_direct import (
        BrokerCredentialSource, ClientIdentity, CodexRequest, Journal,
        image_item, send, text_item)

    source = BrokerCredentialSource(
        "http://127.0.0.1:8765", identity_key="email:me@example.com",
        bearer_file="/path/to/auth-broker.token")
    request = CodexRequest(
        model="gpt-6.1-terra", instructions="You read schematics.",
        input=[image_item("page.png", detail="original"), text_item("List the parts.")])
    result = send(request, source, Journal("journal/"),
                  identity=ClientIdentity(originator="...", version="..."))

`input` is the literal list of Responses message items, in the order given. Images are base64 data URLs of the file's own bytes, with the mime type sniffed from the magic bytes. `ClientIdentity` is required and has no default, so the caller states what it sends as `originator` and `version`. The package does not choose or authorise an identity, and whether a given one is acceptable is the caller's decision.

**Credentials are read, never refreshed.** `BrokerCredentialSource` reads the omp auth broker's snapshot (`GET /v1/snapshot`, plus `GET /v1/healthz`) and nothing else. Any other method or path is refused before a socket is opened, and a test pins that. It selects the one `openai-codex` OAuth row whose `identityKey` equals the one configured, failing closed on none or several. Ember never refreshes, holds a refresh token or writes omp's vault; omp's own refresher keeps the token fresh. When the leased token is inside `min_remaining_ms`, the source waits (bounded) for the broker to publish a newer snapshot and otherwise raises `CredentialUnavailable`, which `send` returns as `not_sent` without transmitting. The remaining lifetime is computed from the broker's clock. omp's margins are its own behaviour, not a provider guarantee.

**One attempt is at most one POST.** There is no retry, no `Retry-After` sleep, no redirect following (a 3xx is a result), no proxy from the environment, no WebSocket and no alternative encoding. A second send is a new call, optionally `retry_of=<attempt_id>`. `send` makes the attempt id itself; a caller that must repeat it in another header before sending (a `thread_id` equal to `x-client-request-id`) passes `attempt_id=` a canonical lowercase uuid4 string. Every id, generated or supplied, is claimed atomically in the journal (`claims/<id>`, an exclusive file create, so it holds across threads and processes) before any lease or request; `send` refuses with `ValueError` a malformed id, one already claimed or one the journal already holds records for. After a 401 or 403, `send` refuses a replay with the same access-token digest (`ReplayRefused`, journalled as `replay_refused`) and allows one once a newer snapshot has changed the token. Ember does not trigger that refresh.

**Evidence.** `Journal` appends fsynced JSONL records to `attempts.jsonl`: `started` (written before connecting, with the request body, images reduced to mime, byte count and sha256, the headers without `Authorization`, and the credential id, identity key, token digest and generation), `sent` (written immediately before the first request byte), then `finished`. The response body goes to `<attempt_id>.sse` as it arrives, verbatim except that the access token is replaced by `[redacted]` before it reaches disk (the last `len(token) - 1` bytes wait in memory for the next chunk, so a token split across chunks is caught; `raw.redacted` says it happened). Per-chunk timings go to `<attempt_id>.chunks.jsonl` as `{t_ms, nbytes, stored}`: `nbytes` is received, `stored` is what that chunk added to the file, and a final `flush` line accounts for the held-back tail; `finished.raw` gives the stored file's bytes and sha256 and the received byte count. A killed process loses at most that held-back tail of a partial stream. Chunks survive a process kill as written but are fsynced only when the attempt finishes (power loss can shorten a partial stream); the directory is fsynced when the files are created. `Journal.unfinished()` lists attempts that started but never finished (a crash) as `sent_unknown` or `abandoned_before_send`. The access token and the bearer never appear in the journal, in a `repr` or in an exception.

**Outcomes and billing.** The outcome is one of `not_sent`, `http_rejected`, `sent_no_response`, `stream_incomplete`, `failed_event` or `completed`. `not_sent` means only that nothing was written: no credential, DNS, TCP connect or TLS handshake failure. Billing is `usage_reported` when the provider returned a non-empty usage object in any event (`response.usage` or an event-level `usage`, the last one in event order, a failed event included) and `unattested` otherwise. `usage_reported` records what the provider returned; it is an observation, not a claim that the charge is final. Absent usage stays `None`. There is no `not_billed` state: an HTTP rejection, an incomplete stream or a request with no answer is `unattested` unless the provider gives evidence otherwise. Provider-derived fields of the result (text, usage and its nested values, served model, error text) have the access token replaced by `[redacted]`, as the journal does.

**Limits.** A 2xx stream is bounded so a misbehaving peer cannot grow memory: a line or one event's `data` over 4 MiB, or a body over 64 MiB, stops the read and ends the attempt as `stream_incomplete` with `error_phase` `limit`, keeping the raw file written so far. Events are folded into the result as they arrive and not retained. A leading UTF-8 byte order mark is ignored. Nothing is retried.

Not covered: a successful HTTPS request has no test (no certificate fixture), only TLS handshake failure; the real broker and vault, and the real endpoint, have not been exercised. The tests use loopback stand-ins only.

## Signing in by tailnet login

Behind `tailscale serve`, the human can be a person rather than whoever holds the link. Serve adds `Tailscale-User-Login` and `Tailscale-User-Name` to every request it proxies from a tailnet device, WebSocket upgrades included, and replaces any copy the browser sent. Give `create_app` (and `FrontDoor`) an `identity`, and a login on it is the human, by name, beside the token:

```python
from annealage_ember.identity import load_users

identity = load_users(Path("~/.config/myproduct/users").expanduser())
app = agent_app.create_app(
    ...,
    host="127.0.0.1",
    extra_origins=("https://box.tailnet.ts.net",),
    extra_hosts=("box.tailnet.ts.net",),
    identity=identity,
)
```

- **The users file** is one login per line, compared without regard to ASCII case, with `#` comments and blank lines ignored. A login must be printable ASCII (no spaces or commas), and a login serve reports that isn't is never allowed. `*` on its own allows any login serve vouches for, and that is more than your tailnet: serve also fills in the headers for anyone outside it the device has been shared with, whatever identity provider they use, so list the logins unless the device isn't shared. The file grants authority, so `load_users` refuses a symlink, a file owned by someone else and one anyone but its owner can write (0644 and 0600 are both fine). An empty file signs nobody in, and the token still works.
- **One check for every route.** `app.agent_auth.authenticate(req)` returns a `Human(login, name)` or `None`, and every browser route (`/ws`, upload, export, review, settings, agent logs, `/whoami`, a front door's `/apps`) makes it, with the one opaque 403. A product's own routes should make it too, and must not change anything on a `GET` (see the Origin rule). An allowed login wins over the token, so the human is named whenever serve names them; the token's holder is `Human()`, with no login. `GET /whoami` answers `{login, name, via}`.
- **The Origin rule.** The headers are ambient authority, like a cookie: serve adds them to whatever the browser sends, a request another site makes it send included, and it passes a hostile `Origin` straight through. So a login counts only when the request's `Origin` is one this server serves, and anything but a plain `GET` or `HEAD` (a `POST`, a `PUT`, the `/ws` upgrade) must carry an `Origin` at all. A browser always sends one there. A plain read without one counts only when its `Sec-Fetch-Site` is `same-origin` or `none` (or absent, for a browser too old to send it): that's the page's own fetch, not another site's `<img>` or link, which could otherwise learn from an image loading whether a sheet exists. The token keeps its old rule: no `Origin` with a valid token is still accepted, for scripts and tests.
- **What's recorded.** The login goes on what the human does: `UserTurn.by`, `PermissionResolved.by` (the deciding human), `PauseChanged.by`, and a review comment's `by` and `status_by`. A product's `bus.on_turn_start` callback finds the sender in `bus.turn_human`, the whole `Human` (`Human()` for the token's holder), and their login in `bus.turn_by`, since it runs before the turn is logged. The token's holder records nothing, and a log written before any of this replays unchanged.
- **Neither credential opens the other's routes.** No identity header opens `/mcp`, and the agent token opens no browser route. A socket a login opened needs no token in its `hello`; one the token opened still does.
- **Loopback only.** `create_app`, `serve` (on the address it actually binds) and `FrontDoor` refuse an identity with any other bind: the headers are only as trustworthy as the path they came by, and anything that can reach the port can write them. That includes every process on the host, so this mode is for a host where nothing else runs as someone you don't trust, and not for an agent backend with a shell of its own, which could send a login to its own server and approve its own cards.
- **Every device of an allowed login is the human.** The Origin rule stops browsers, not programs. Anything running on a device signed in as an allowed login can go through serve, send a matching `Origin` itself and be the human over `/ws`, with no token: a shell agent on your laptop (a Claude Code session, say) can approve cards as you. With the token alone, it would have needed the token.

## Security model

The agent holds a shell in a directory whose contents may have come from anywhere, and a browser tab can approve what it does. What sits between the two:

- **Two per-run secrets.** The browser token is the only credential `/ws`, the chat, upload, settings, review and agent log routes accept (beside an allowed tailnet login, above), and it's what authorises permission decisions; `POST /login` takes a nonce and nothing else. The agent token is the only one `/mcp` accepts. It reaches the stdio bridge through the environment, never a command line, and stays out of the agent's shell. Neither route family accepts the other's token, an app whose two tokens are equal is refused, and neither is written to the lock file, the event log, the transcript or anywhere else in the project directory.
- **A single-use login link.** A browser launched with a URL has that URL on its command line, which any local process can read through `ps`. So the link the run opens carries `#n=<nonce>` instead of the token, and the page trades it once at `POST /login`. A nonce is spent by its first use and expires after 60 seconds. The banner's `#t=<token>` link stays reusable, for a second tab or a phone, and the page scrubs either fragment from the address bar. The page keeps the token in that tab's `sessionStorage`, so reloading the tab keeps it signed in, while a new tab needs the link again. The browser writes that storage to its profile to restore tabs after a crash, as it writes a `#t=` link to its history, and the agent's shell can read either file.
- **Origin and Host checks** on every route, computed from the actual bind, so a rebound DNS name gets nothing and a tailnet-bound viewer still works.
- **Workspace trust.** The product's command line runs the gate before it builds a session, as the example does, and nothing in `create_app` or `launch` runs it for you. `session.workspace_trust.config_digest` covers the directory's `.claude/settings.json`, `.claude/settings.local.json`, `.claude/hooks/`, `.mcp.json` and any `.git/config` or `.git/hooks/` that names something executable. A `TrustStore` in the user's config directory (never the project) records the contents the human accepted, and `refusal_message` says what to do when they haven't. Passing the accepted digest to `launch.build_session` as `trusted_config_digest` adds a tripwire on the Claude backend: while those files differ from what was accepted, every tool call is refused.
- **Secret paths.** The sandbox stops writes and network, not reads, so tool calls naming `~/.ssh`, `~/.aws`, `~/.config/gcloud`, `~/.kube`, `~/.gnupg`, `~/.netrc`, `~/.docker/config.json`, `~/.config/gh` or the agent's own `~/.claude/.credentials.json` are refused by a `PreToolUse` hook. For the file tools that check is exact, symlinks included. For shell commands it's text matching, so a path built from a variable or a glob gets through. It raises the floor against accidents and direct attempts, and isn't a wall against a determined agent. The same hook refuses writes to the product's write-protected files, with the same two halves.
- **The permission broker.** Every write-grade product tool reaches the human as a card on every backend, including calls arriving through `/mcp` and a remote MCP server's write-grade tools. On the Claude backend, file edits through its own tools and any command leaving the sandbox get cards too, while a contained shell command runs without asking (which is the point of containing it) and `git` runs outside the sandbox so it can work on the project's repository. Standing grants are per project and never cover the shell.
- **The pause switch** lives in the server: while the human holds it, view- and write-grade tools refuse whatever the page shows.
- **Response headers**: a `default-src 'none'` Content-Security-Policy with the page's inline scripts hashed at startup, `no-referrer`, `nosniff` and `no-store`.

### Known limits

- **Codex doesn't enforce secret paths or write-protected files.** Its own shell and patch tools run under its workspace sandbox and write inside the served directory without asking, and their requests carry no path to check. A product that relies on write-protected files must not offer the Codex backend (Loom refuses it). omp has no file or shell tools of its own, so only the product's tools apply there.
- **The tokens aren't a boundary against your own user.** They keep an honest agent to its tools. Anything running as you that can read the banner's `#t=` link, the browser's history (a `#t=` link once opened can persist there, and the sandboxed shell can read it) or the server's memory can act as the human: approve its own cards over `/ws` or change the review through the page's routes. With a tailnet identity, anything on the host that can connect to the loopback port can claim an allowed login the same way, and so can anything running on any device signed in as an allowed login, through serve with an `Origin` it sets itself.
- **The state directory is writable by the sandboxed shell.** `permissions.toml` (the standing grants) and the project `config.toml` sit inside the served directory, where a contained command writes without a card, so an agent could add a grant for itself. Mesh's `.mesh/` and Loom's `.loom/` are the same.
- **Review store locking is per process.** `JsonReviewStore` serialises writers inside one process, so two processes serving the same review file can lose each other's changes.
- **A remote MCP server sees what its read-grade tools are called with.** Read and view run without a card, so whatever the agent passes a remote's pre-allowed tool leaves the machine unasked, and what comes back (results, descriptions, its `initialize` instructions) is text the model reads like any tool result. Declare only servers you trust with the project, and put any tool that sends something you'd want to see first in the write grade.

### Hosted workers

`create_app` selects authentication and process lifetime independently. The desktop uses `auth="local", runtime="resident"`. A hosted turn job uses `auth="hosted", runtime="job"` and supplies writable `hosted_state_dir` and `hosted_upload_dir` paths outside the source snapshot. A hosted resident uses `auth="hosted", runtime="resident"` and keeps state in its project directory. Hosted authentication requires trusted service settings and an injected `HostedVerifier`; the front strips client identity headers and supplies a short-lived operation-scoped bearer token.

Agent-owned HTTP routes name their canonical `project.*` operation. Hosted resident apps also supply `hosted_ws_verifier`, which verifies the distinct WebSocket token audience. WebSockets require `project.read` at upgrade and check every inbound frame against the verified grant, closing with 4401 at expiry. Product frame classes and MCP tools need explicit operation maps (`hosted_frame_ops` and `hosted_tool_ops`). A hosted job's MCP bridge requires its per-turn secret and checks the live turn's grant. A hosted resident accepts the agent token or a verified front request token covering the declared tool operation.

Hosted residents pass `hosted_viewer_route(app, request)` to classify each dispatched HTTP route and WebSocket upgrade. The resident HTTP and WebSocket verifiers implement `verify(token, operation, *, viewer)` and verify the token for that route. The resolver must return `True` only for a route open to files-view users; an absent resolver gives `False`. Files-view tokens cannot open other routes even when they grant the same operation. Hosted job verifiers continue to use `verify(token, operation)`.

For a hosted resident workspace, construct `FrontDoor(None, ..., hosted=True)` and mount each project app with its own hosted HTTP and WebSocket verifiers. `await front.serve(unix_socket=path)` serves the existing front door and its project apps on a Unix socket. Hosted mode omits the local front page, login, app list, static files and metrics; the product owns and authenticates its root routes. The socket path must not exist at bind time. The host owns stale-socket recovery, and Ember removes the socket on clean shutdown only while the path still names the socket it created.

Hosted resident upload responses use project-relative asset URLs, and front-door redirects use relative locations. The browser resolves them under the external project prefix without relying on forwarded path headers.

Files-view WebSockets receive a redacted hello and public change events, not conversation history. On each connection the page refetches its current state; the server catches up changes after the hello from its bounded event ring before registering the viewer. If that gap exceeds the ring, the server closes the socket so the page reconnects and refetches.

`sessions.rehome_import_session` prepares one session in an offline staged import. The importer supplies the verified source state root and, for a native conversation, its original cwd, source file path and SHA-256, plus separate staged and final paths. Ember checks the session project key, native binding, digest and cwd before rewriting the staged metadata and native header. The staged state must not overlap the source state, and the staged native file must be outside the source native directory. Journals and pending markers are unchanged. The importer must retain the source and discard the staging tree on failure; unknown source paths do not establish a resumable session.

### Observability

`annealage_ember.observability` is the one metrics module for every product in a process: one `prometheus_client` registry (`registry()`, with process CPU/memory/fds, GC and thread counts), get-or-create `counter`/`gauge`/`histogram` that refuse a conflicting redefinition and any label named like an identity, path or payload (`session`, `project`, `path`, `model`, `user`, ...), `bounded(value, allowed)` to keep a label's values to a fixed set, and `add_collector` for gauges computed at scrape time. Metric names start `annealage_`.

`create_app(metrics=True)` and `FrontDoor(metrics=True)` (the defaults) mount `GET /metrics` once per server (the front door's own root; apps mounted in it do not carry one), with request timing by route template, a WebSocket gauge, an event-loop lag sampler and the omp lifecycle gauges. Pass `metrics_token=` or set `ANNEALAGE_METRICS_TOKEN` (32 characters or more) and a scraper sends `Authorization: Bearer <token>`, which then is the only way in; the agent token never opens it. Without a token the browser/tailnet login does, as for the agent logs. A refusal is `403 forbidden`. The full series list, and what is deliberately not measured (bytes omp sent), is in the module docstring.

`session/rpc_client.py`'s `LeanRpcClient` is what `OmpSession` runs omp through: omp-rpc's client without the `message_update` entries in its event history (each carries the whole message so far, so a long reply cost the square of its length in memory, and a turn of more than 10,000 updates overflowed `collect_events`). It reports what its history holds to the gauges, and empties it and its listeners on `stop()`. Its docstring lists the private omp-rpc names it touches and what moves with the pin.

A hosted run uses `hosted_profile.hosted_profile()` to create a temporary omp agent directory and obtain the `session_dir` from `ANNEALAGE_USAGE_DIR`. Pass these as `omp_agent_dir=` and `omp_session_dir=` to `headless.run_prompt` or `launch.build_session`. omp writes its session JSONL to the usage directory for the platform to read; Ember writes no usage file.

For gateway mode, set `ANNEALAGE_OMP_GATEWAY_URL` to an HTTP(S) gateway URL and `ANNEALAGE_OMP_GATEWAY_TOKEN_FILE` to an absolute path to a readable, non-empty mounted client token. The generated `models.yml` routes the `anthropic` and `openai-codex` providers through the gateway using pi-native transport and reads the token from the file when omp needs it. `ANNEALAGE_OMP_MODELS_FILE` may name a mounted `models.yml` containing custom models and other settings. The gateway providers retain model definitions and capability overrides; their configured endpoints, credentials, headers and remote compaction overrides are removed. This file must be operator-owned and mounted read-only. Ember trusts its other provider entries and does not restrict them to local or gateway endpoints. Pass its mount as `models_mount=` if it is outside the auth mount. The profile holds no `agent.db` or token contents. Hosted owns token issuance, gateway probing and retirement.

Legacy workers instead set `ANNEALAGE_OMP_AUTH_FILE` to an absolute `agent.db` resolving inside `/annealage/omp-auth`; the profile links that file and, if supplied, the mounted models file. Gateway inputs and the auth file cannot be combined. Both modes reject known ambient provider credentials and `PI_CODING_AGENT_DIR` with `HostedProfileError`. Gateway mode also refuses named omp profiles, broker settings and additional provider credential and credential-chain variables, checking the process environment omp inherits even if an explicit mapping was supplied. The variable list cannot cover credentials discovered from files or instance metadata: the worker must use an isolated home and block metadata access. `omp_base_url` and `omp_api_key` remain refused hosted settings.

Hosted job session files, event logs, settings and uploads use external state paths as deletable worker cache. A resident uses the project directory. Hosted settings expose project-layer preferences, hide backend, model, provider, credential and user-only service fields, and reject writes to them. Hosted agent sessions use the embedded `omp` backend. Standalone token and Tailscale authentication are unchanged.

Human-authored acts are also handed, as they happen, to an injected `state_sink(record) -> None` (`create_app(..., state_sink=...)`, hosted mode only; no sink records nothing). A record is `{record_id, kind, principal_id, display, payload, rev?, ts}` with `kind` one of `comment`, `comment_status`, `user_turn`, `permission_decision`; `principal_id` is the delegated `usr_<uuid>` (or `usr_public`) and `display` the attribution snapshot, never an authorisation input. `record_id` is deterministic (`comment:<id>`, `comment_status:<id>:<µs>`, `user_turn:<session>:<turn>`, `permission_decision:<request>`), so the sink must be idempotent and thread-safe; a failing sink is logged, the local record is kept, and undelivered records are offered again before the next one (in memory, at most five attempts). A login-only record (anything written before hosted mode) is legacy attribution and is never emitted or treated as authorisation. See `hosted_state.py`.

With hosted authentication, the front controls the session over HTTP. `GET /agent/session` requires `project.read`; `POST /agent/session` opens a session and requires `project.exec` for a job or `project.write` for a resident. `POST /agent/session/cancel` requires `project.exec` and ends the session until the next launch. The report carries no backend, model or credential detail. A job records lifecycle events through its state sink.

`create_app(..., usage_sink=...)` (hosted mode, OMP) receives the same positional `request_usage` events described above, from each assistant provider message, and publishes them through the interactive event stream even when no sink is configured. Per-request cost is an optional provider-reported estimate with provenance, never an invoice; token counts are message-local. This is best-effort telemetry; the inference proxy is the authoritative meter. `run_prompt(..., usage_sink=...)` emits the same event shape without hosted mode.

`create_app(..., activity_sink=callback)` optionally reports hosted turn activity without model text or tool arguments. The synchronous callback receives `{"kind": ..., "turn": ...}` for `turn_started`, `turn_finished`, `text_delta` and `thinking_delta`; `tool_use` and `tool_result` also carry `tool_use_id`. Text and thinking are sampled at most once per second per turn, while turn and tool transitions are not sampled. Tool results are reported only for observed tool uses, including results that arrive after the turn end. The callback must enqueue and return without blocking. Delivery is best effort: a missing event or a silent model/tool is not proof that work is idle or finished. The host owns any per-process identity, sequence and persistence.

### Logging

`annealage_ember.jsonlog` writes stdlib `logging` records as JSON lines and redacts credentials from them. It uses only the standard library. Importing it installs nothing, and libraries keep calling `logging.getLogger`. The host creates one handler per descriptor, in one process, on a descriptor that nothing else writes to and adds it to the loggers it has checked, rather than to the root logger.

```python
from annealage_ember import jsonlog

handler = jsonlog.JsonHandler(
    log_fd, service="loom", component="app", environment="prod", release=release
)
logging.getLogger("loom").addHandler(handler)

with jsonlog.bind(session_id=session_id, turn=turn):
    logger.info("turn started")
```

Each event has `schema_version`, `timestamp`, `severity`, `service`, `component`, `environment`, `message`, `instance`, `sequence`, `logger`, `file` and `line`. Correlation fields (`jsonlog.CORRELATION`) from `bind()`, `extra=` or the handler's keyword arguments are top-level; the handler's take precedence. Other `extra=` fields go under `attributes`, and an exception chain goes under `error` as type, module, message and frames. `exception_messages=False` omits the messages, for code whose provider errors can carry project content. Records are at most 16 KiB and are marked `truncated` when cut. `jsonlog.schema.json`, in the package, is the JSON Schema (Draft 2020-12) for schema version 1.

**Resident processes.** A pod that outlives its log collector sets `ANNEALAGE_LOG_SOCKET` to the absolute path (at most 107 bytes) of a Unix stream socket. `jsonlog.handler_from_env(service=..., component=...)` returns a handler for the launcher's stream, or None: a non-empty `ANNEALAGE_LOG_FD` wins even if unusable, then the socket. It removes both variables from the environment, so a host passes `handler.socket_path` to each child that logs, and the child opens its own connection.

A job's launcher can also set `ANNEALAGE_LOG_GENERATION`, `ANNEALAGE_LOG_IMAGE_DIGEST` (`name@sha256:` and 64 hex digits), `ANNEALAGE_LOG_REQUEST_ID` and `ANNEALAGE_LOG_TRACEPARENT` (W3C version 00, giving `trace_id` and `span_id`). `handler_from_env` removes them and adds the well-formed ones to every record.

`JsonSocketHandler` connects and reconnects from the writer thread with a backoff of up to 5 seconds, and never makes a log call wait. A write that fails or takes over 5 seconds ends the connection; a partly sent record is dropped and counted, and an unsent one goes on the next connection. `instance` and `sequence` carry across connections. Records queue (1000 by default) while nothing is listening, without spooling to disk. Nothing is acknowledged, so records a dead reader had not read show only as a `sequence` gap.

`jsonlog.redact(value)` returns the clean value and the ids of the patterns that matched. The handler applies it before queuing. It covers authorisation, cookie and API key headers (also as name and value pairs), secret argv entries, bearer tokens, private keys, common API key prefixes, JWTs, URL passwords and long token user names, passphrases (to the end of the line), signed URL parameters, credential assignments and arguments, and fields named `token`, `secret`, `password` or similar. Whatever follows `Bearer` or a scheme in an authorisation header, or is quoted as a header's value, is redacted. Where the context is weaker (token names, unquoted headers without a scheme, a lowercase `bearer`, signature and `key` parameters), the value must also look like a credential, so `token=expired` stays as written. An unquoted header value with parameters, lists or quotes, and a cookie, is redacted to the end of its line. A short number or count after a token name is left alone. A credential in another format, or a short word-like one, gets through. Redaction does not detect prompts or project content.

A record that needed redaction also writes one `log_redacted` error record, however many values were replaced, with `attributes.pattern` listing the matched pattern ids, comma separated. The collector writes one of its own only when it redacts something the producer had not. Alerts share the bounded queue with other records, so under pressure an alert can be dropped; it is counted in `log_records_dropped`.

A value written as a Python literal, such as `b'…'` or `bytearray(b'…')`, is redacted inside its quotes. A quoted credential that ends in a backslash or holds an escaped quote takes the rest of its line with it, because where it ends is unclear. So does a header whose name is not quoted, such as `Cookie: 'a' b` or `authorization='a', timeout=30`, when text follows its quoted value. Still passed through: a value in `<…>` or inside a call such as `SecretStr('…')`, short or word-like values after `token`, `pwd` or a label, keys in unknown formats, secrets under dictionary keys that do not name them, a passphrase written without `:` or `=` or opening with a bracket, a bare `pwd` value that is short or starts like a path (a connection string's `Pwd=/...` included), and a URL user name shorter than 16 characters or without a digit.

A collector passes each stream's bytes through its own `jsonlog.StreamRedactor(service=..., environment=...)`: `feed(chunk)` returns the lines to store, and `close()` accounts for an unfinished one. The caller bounds the size of each chunk. It redacts complete events again and replaces oversized or malformed lines with a `log_rejected` record without repeating them. It does not validate the envelope or establish identity. Do not call `redact()` on a whole event, because its limits are those of a single source record.

Redaction and serialisation run on the calling thread, at a bounded CPU cost. A background thread writes from a bounded queue, so the caller never waits for the reader. A forked child's records are dropped until it builds its own handler on its own descriptor. Records that do not fit are dropped and counted in `log_records_dropped`, and the gap shows in `sequence`. `close()` (also run by `logging.shutdown`) waits at most `flush_timeout`, 2 seconds by default. A process that ends with `os._exit` or a signal loses what is queued.

Across a boundary the fields travel explicitly. `jsonlog.bound()` returns them as a dict: put it in the queue message or the subprocess's arguments, and have the receiver `bind()` what it gets. Over HTTP send `traceparent` for the trace and span, and the product's own headers for the rest; bind incoming values only from a trusted caller, because tenancy and workload identity come from the infrastructure, not from the record. A long-lived child such as `omp` cannot take per-turn values from its environment. Identifiers stay in the record and are not used as collector labels.

A launcher that wants these records passes its child a dedicated descriptor number in `ANNEALAGE_LOG_FD`. The host reads it and builds the handler; when it is absent or unusable, structured logging is off. Ember does not read it.

`jsonlog.in_context(function)` carries bound fields to a thread or executor. A long-lived asyncio task keeps the fields it was created with, so bind inside it per turn or job. `jsonlog.install_hooks(logger, loop)` is opt-in and records unhandled `sys`, thread and asyncio exceptions without their messages, then calls the previous hook. That hook usually prints the full traceback to stderr, which is outside the redacted stream.

A `structlog` application passes `structlog.stdlib.LoggerFactory()` loggers and the `structlog.stdlib.render_to_log_kwargs` processor, which keeps the caller's file and line.

## Development

    uv sync --extra dev --extra codex
    uv pip install "omp-rpc @ git+https://github.com/can1357/oh-my-pi.git@3d15822d37f008300c4512b7f279aa3894829b45#subdirectory=sdk/python/omp-rpc"
    uv run --extra dev --extra codex pytest -q

[CONTRIBUTING.md](CONTRIBUTING.md) covers why omp-rpc is installed separately (and what to do on Python 3.10, where it isn't available), the live `integration` tier and the pre-commit hooks. The suite runs as a small made-up product (`tests/toy_product.py`). The front end has no browser suite of its own, because only a product has a page: Annealage Mesh's end-to-end suite drives these modules in Chromium, so run it too after changing them. [RELEASING.md](RELEASING.md) covers publishing.

## Licence

[PolyForm Noncommercial 1.0.0](LICENSE), free to use for any noncommercial purpose. Commercial use needs a separate licence, covered in [COMMERCIAL.md](COMMERCIAL.md). A commercial licence for Annealage Mesh or Annealage Loom includes this package for use with that product, and it can also be licensed on its own. A commercial licence covers this package's own code only: the Claude Agent SDK (MIT, with its use governed by Anthropic's Commercial Terms of Service), the Claude Code CLI it bundles (© Anthropic PBC, all rights reserved), and the Codex and omp backends come under their owners' terms.

Contributions are welcome under the terms in [CONTRIBUTING.md](CONTRIBUTING.md). Every commit needs a Developer Certificate of Origin sign-off (`git commit -s`), which CI checks.
