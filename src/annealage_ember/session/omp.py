"""The real agent session for the omp (Oh My Pi) backend: an
``omp_rpc.RpcClient`` behind the ``AgentSession`` seam.

**Where ``omp_rpc`` actually comes from.** It is not on PyPI under
``omp-rpc``/``omp_rpc`` (`pip install omp-rpc` and `uv pip install omp-rpc`
both fail with "not found in the package registry"; already checked and
documented in `planning/tickets/phase4_omp-session.md`'s revalidated stamp).
The package's real, MIT-licensed source lives in the upstream ``oh-my-pi``
monorepo at ``sdk/python/omp-rpc`` (github.com/can1357/oh-my-pi), which
``omp://rpc.md`` itself names as "the bundled `omp-rpc` distribution", and
installs cleanly as an ordinary wheel build via
``pip install "omp-rpc @ git+https://github.com/can1357/oh-my-pi.git@<sha>
#subdirectory=sdk/python/omp-rpc"`` (verified against commit
``3d15822d37f008300c4512b7f279aa3894829b45``, the omp v19.8.10 release; ``form`` UI requests start at omp
19.6.0 or later, or a build carrying them such as 19.4.0 of the omp-connected fork, runs
them). This is deliberately *not*
declared as a `pyproject.toml` optional extra the way `codex` is: hatchling
refuses to build metadata for a direct (VCS) reference at all unless
``tool.hatch.metadata.allow-direct-references`` is set, and even with that
opt-in, PyPI's own upload validation rejects a package whose metadata
carries a direct URL dependency -- declaring one here would break this
project's real publish workflow (`.github/workflows/publish.yml`), not
merely be inconvenient. Until `omp-rpc` publishes real PyPI releases (at
which point this becomes a normal `"omp-rpc>=X,<Y"` extra, mirroring
`codex`'s), a `backend = "omp"` deployment installs it with the command
above as a manual, documented prerequisite. This module imports the real
package rather than re-implementing the wire protocol, because a maintained,
MIT-licensed client that already handles v2 chunk reassembly, message
pagination and host-tool/host-URI dispatch exists and is safe to embed; the
protocol doc (`omp://rpc.md`) remains the wire contract of record, not a
fallback this module has to also speak by hand.
The host may attach a send check to a resident input. The check travels with
the input through the queue and runs after prompt preparation and at the RPC
write gate. A refusal ends the input and notifies its originating caller.
Hosted resident inputs carry the model and effort from their verified connection.
The durable send path applies and confirms that profile before a new turn.
Steers use the active turn's profile.


**Concurrency model -- resolved by reading `omp_rpc/client.py` directly, not
assumed.** ``RpcClient`` is not asyncio-native. It is a synchronous,
thread-based client with the same shape ``openai_codex.client.CodexClient``
has (`session/codex.py`'s own module docstring): ``start()`` spawns a real
subprocess and a dedicated ``stdout`` reader thread (plus a separate
``stderr`` thread), and every registered event listener
(``on_message_update``, ``on_tool_execution_start``, ``on_ui_request``, ...)
is invoked *synchronously on that reader thread* as frames arrive. Every
``RpcClient`` method that sends a command and waits for its response
(``start``, ``stop``, ``prompt``, ``abort``, ``get_state``, ...) blocks the
calling thread. This session therefore owns one small ``ThreadPoolExecutor``
(``self._executor``) that every such one-shot blocking call runs on via
``self._run_blocking``, exactly mirroring `session/codex.py`'s
``_run_blocking``/``self._executor`` -- except this file needs no second
"drain" executor the way Codex's does. Codex's notification stream is scoped
per turn (a fresh subscription registered for each ``turn_start``, drained by
a dedicated background thread `session/codex.py` spawns itself); RPC's event
stream is one persistent subscription for the life of the process, delivered
by ``RpcClient``'s own reader thread with no polling required from this file
at all, which is structurally closer to `session/sdk.py`'s single long-lived
pump than to Codex's per-turn drain. Host-tool calls get an even better
guarantee the wire protocol doc does not mention: ``RpcClient`` spawns a
*fresh daemon thread per host-tool call* (`client.py`'s
``_handle_host_tool_call``), so blocking one tool's ``execute`` callback on a
human decision never blocks the shared reader thread or any other concurrent
tool call the way it would if execution ran inline. The one request kept off
``self._executor`` is the model listing after READY, on a pool of its own
(``_emit_available_models``): the suggestions it fetches are worth no wait,
so an omp slow to answer it must not queue a prompt or an abort behind it.

**Idle compaction.** omp compacts an idle conversation itself (``compaction.idleEnabled``,
``idleThresholdTokens``, ``idleTimeoutSeconds``), but its timer lives in the interactive
mode's event controller and is never armed under RPC, so a session driven from here would
never run it whatever ``config.yml`` says. ``OmpSession`` keeps the clock instead and sends
omp's own ``compact`` command. Its idle timer fires after eight minutes; activity and close
cancel it. An eligible context is reported when the timer is armed; an unknown or
below-threshold context is reported as skipped at the deadline.
A host may supply the genuine idle epoch through ``set_idle_since``. When it fires
``_idle_compaction_due`` checks that nothing else is going on and creates ``_compact_task``
in the same step. That task is a barrier to input in the same way ``_profile_task`` is:
``submit_turn`` queues behind it, ``_send_next_queued`` and ``_start_profile_apply`` stand
off, ``submit_automated_turn`` waits for it, and it drains the queue when it ends. The
barrier matters because omp parks a prompt sent mid-compaction and would not acknowledge it
inside the 30 second request timeout. The task re-reads ``get_state`` before compacting, as
the turn's figure may be stale or omp may be running work of its own. ``compact`` runs on its
own pool (``_compact_executor``), so a summary taking minutes cannot hold up ``close``'s
stop, and with a 600 second wait taken per thread through
``LeanRpcClient.extended_timeout``. ``compact`` is in the lean client's send-gate commands, so
a hosted session's revocation check applies at the write as it does for a prompt. A refusal
from omp ("Nothing to compact (session too small)", under about 20k tokens) is logged and
leaves the session ready, and the clock only restarts at the next turn end.

**Cold compaction.** With ``compaction_summary_model`` set, a compaction this session starts
(the idle one above, or the one at readiness below) is summarised by that model when the prompt
cache is cold, and by omp's own choice otherwise. Cold means the last assistant message ended
more than ``compaction_cold_after`` seconds ago (15 minutes by default). The age is wall-clock,
from the ``completedAt`` (else ``timestamp``) millisecond epoch of the last assistant message in
``get_messages``, so it survives a restart; no assistant message, an unreadable timestamp or a
failed read is an unknown age and is treated as cold, so the fallback is the cheaper summary
model, never an unexpected bill on the session's own provider. Only stock RPC is used: ``set_model`` to
the summary model, ``compact``, then ``set_model`` and ``set_thinking_level`` back to what
``get_state`` reported before. omp appends a ``model_change`` entry to the conversation for each
switch, resets its provider session state on each and reapplies the model's default thinking
level, hence the explicit restore. The method omp runs is still its own method order
(``compaction.methodOrder``, which the launch overlay fixes at ``soft``; omp has no RPC to
change it); the switch only decides which model the ``soft`` summary uses. When the summary model's window is smaller
than the history, omp splits the history into windows that each fit that model's input budget
and folds them into one summary; only a single message larger than the budget is clamped, with a
``[... N more characters truncated]`` marker, in the text sent for summary. The conversation is
left untouched, and a ``failed`` compaction is reported, if the session model cannot be read, the
summary model cannot be set or ``compact`` fails; the session model is restored in every case,
and a restore that fails fails the session, as no prompt may run on the wrong model.

**Compaction at readiness.** A session that becomes ready with a context of at least
``idle_compact_tokens`` (a resumed conversation) and a summary model set reads the age at once:
a cold one is compacted before the first prompt, behind the same barrier, so the first prompt does
not pay a cold read of the whole history; a warm one is left to the idle clock. Without a summary
model nothing changes: the idle clock alone arms it. The threshold, mid-turn and overflow
compactions run inside omp and do not pass through any of this; the session only reports their
end (``auto_compaction_end``) as one ``completed``, ``failed`` or ``skipped`` ``Compaction``
event, so a host that acts on a completed compaction sees each exactly once.

**Slash commands.** The page's ``/compact [instructions]`` and ``/clear`` arrive as ``command``
frames and reach ``compact_conversation`` and ``clear_conversation``, never ``prompt``. Both are
refused with ``CommandRefused`` (the page shows its sentence) unless the session is ready and idle:
no turn, queued input, automated attempt, model-profile change or waiting card, and no compaction
or clear already running. A running turn is not interrupted for them. ``/compact`` is
``_run_idle_compaction(manual=...)``: the same barrier, cold-summary-model switch and restore, with
the instructions passed to ``compact`` as omp's custom instructions, no context-size threshold (omp
says "Nothing to compact" for a conversation too small, reported as ``skipped``), and
``Compaction`` events marked ``trigger="manual"``. A failed or refused one releases the barrier, so
the next message is sent. ``/clear`` is omp's ``new_session`` behind that barrier: the process,
model and tools stay, the new conversation file replaces the remembered one, usage restarts
under a new epoch, and ``SessionReset`` tells the page; it is refused for a conversation bound to
a saved identity (``strict_resume``, ``expected_native_session_id``).

Text that does reach ``prompt`` and starts with ``/`` is sent behind a backslash so omp does not run
it as its own command, and a prompt omp answers with ``agentInvoked: false`` (it handled the text
itself and started no agent) ends its turn at once (``TurnEnd``), because no ``agent_end`` will.

**System prompt replacement.** ``instructions_mode='replace'`` (headless ``system_mode``)
writes the instructions and the renamed-tools note to a file and passes omp ``--system-prompt
<path>`` through ``extra_args`` (``omp_rpc`` has no keyword for it) instead of
``append_system_prompt``. The file is in a ``mkdtemp`` directory (0700) as a 0600 file with
exactly the text the model is to read, and the path is not part of it. It is a file because
the text can be hundreds of KiB, past the kernel's limit on one argument, and because argv
is readable by other users. ``_discard_agent_dir`` removes it at close and when start fails.
omp renders a custom prompt into the leading static block and keeps the working directory
and context files in the trailing project block; an appended prompt lands inside that
trailing block, after the working directory, so a prefix cache sees a different directory
ahead of it. Replace changes the prompt text only: tools, approvals and extension loading
are untouched, and omp's own tool guidance is no longer in the prompt.

**Permission design -- two independent, broker-backed gates, not one.** The
ticket's approach sketch flags ``extension_ui_request{method:"confirm"}`` as
the write-class approval surface; reading the actual bundled
``@oh-my-pi/pi-coding-agent`` TypeScript source (this workstation's
installed `omp` build) shows the live per-tool approval gate
(``ExtensionToolWrapper``, wrapped around every registered tool, including
RPC host tools) actually resolves to a two-option ``extension_ui_request
{method:"select", options:["Approve","Deny"]}``, not ``confirm`` -- a detail
the wire-protocol doc does not surface and that could plausibly change
between builds either way. Relying on that exact shape (or reverse-engineering
a tool-name correlation out of free-text approval prompts) would make this
class only as correct as one build's private implementation. Instead:

1. This session launches `omp` with ``--auto-approve``, which neutralises
   `omp`'s own native approval gate entirely (confirmed via `omp --help`:
   "Auto-approve all tool calls (skip approval prompts)"), with
   ``--no-tools`` (``tools=()``), so the model's only capabilities are the
   host tools this session registers from `tool_table()`, and with
   ``--no-extensions`` (confirmed via `omp --help`: "Disable extension
   discovery (explicit -e paths still work)"). This last flag matters on
   its own: `omp` 18.1.22 unconditionally discovers ``.omp``/``.pi``
   extension files from ``cwd`` and loads them as trusted code with no
   trust prompt; without ``--no-extensions``, a project-local extension
   combined with ``--auto-approve`` could register its own native tools
   and execute at session start entirely outside this file's own
   ``host_tool_call`` broker gate -- the "real gate" claim below would be
   false the moment a session's ``cwd`` contained one. With extension
   discovery disabled, nothing but the host tools registered below can
   ever run. The *real* gate is therefore inside this file's own
   ``host_tool_call`` adapter: a write-class tool's ``execute`` callback
   calls ``broker.ask(...)`` itself, exactly the role
   `session/codex.py`'s ``_approval_handler`` and `session/sdk.py`'s
   ``_can_use_tool`` play for their own backends, before ever running the
   real handler. This is unaffected by whichever UI-request shape a given
   `omp` build happens to use for its own native gate, because that gate
   never fires.
   omp also discovers project config from its working directory and every parent,
   and acts on it before the first model call, with ``--no-tools`` and ``--no-extensions``
   both set (reproduced on omp 18.4.5 and 18.11.3 with sentinel files): a ``.mcp.json``
   starts its servers and offers their tools (``mcp__<server>_<tool>``); ``.omp/tools``,
   ``.claude/tools`` and ``.omp/plugins`` modules are imported and their factories run,
   and the tools they return are offered; a project ``.omp/settings`` can opt in to other
   tools' user-level MCP config (``enabledProviders``); a parent's ``AGENTS.md`` and
   skills reach the prompt. Every one of these sits outside the broker gate and the
   permission cards, and under ``deferred_tools`` the guard below blocks the calls but
   not the startup. No setting reaches the plugin path, so omp runs in a directory of its
   own instead, made and checked by ``omp_cwd`` (its module docstring has the rules): a
   private, empty directory outside ``$HOME``, in a base nobody else can rename in, that holds only the ``.omp`` and ``.git``
   anchors, refused if anything else is in it. Host tools do not use omp's working
   directory (they run in this process), so nothing a product registers moves. A
   ``--config`` overlay also forces ``mcp.enableProjectConfig`` off, as a second layer.
   Neither reaches the agent directory and ``$HOME``, which belong to the deployment: a
   hosted profile's directory holds only the auth file and ``models.yml``. A relative
   ``session_dir`` is made absolute in ``__init__``, against the caller's directory,
   because omp starts elsewhere.
   omp refuses to resume a conversation whose recorded working directory is not its own
   (``switch_session`` comes back cancelled), so a kept conversation runs in the same
   directory every time, and one an earlier Ember recorded in the caller's directory has
   its header moved first by ``omp_session_file.relocate_session_file`` (under omp's own
   publish lock, with a backup of every state kept; its module docstring has the guarantees).
   ``_switch_to`` puts the file back if the switch then fails, and a file that cannot be
   moved is a reported reset, or a failure when the resume was strict.
   ``deferred_tools=True`` widens "every built-in disabled" by exactly one
   tool, ``bash``, which omp (19.7.0 and later) uses as the transport for the
   host's tools: it mounts each one as a command (``<tool> --help`` documents it,
   ``<tool> --arg value`` runs it) and lists the commands in a notice instead of
   shipping every schema. On its own ``bash`` also runs any program and reaches
   files and the network, so ``-e`` loads ``omp_xd_guard.js``, an extension whose
   ``tool_call`` handler blocks all of that and passes only one command line that
   runs a device this session registered (``ANNEALAGE_XD_DEVICES``), with no pipe,
   redirect, substitution or variable. ``--no-extensions`` stays, so
   project and user extensions and the ``extensions`` setting are still not
   loaded (checked against a real omp 19.7.0). A device call is dispatched by
   ``bash`` into the same host tool, so the broker gate above still runs. omp
   starts without an ``-e`` extension that fails to load, so ``start`` asks
   ``get_available_commands`` for the command the guard registers last and
   fails the session if it is not there. A guard that loads with no usable
   device list blocks every call. Three further conditions are fixed or refused at
   launch. The settings that mount the tools (``tools.commands`` on,
   ``tools.commandDocs`` at ``catalog``) are forced by a ``--config`` overlay, which
   outranks a user's, a profile's and a project's own, and ``start`` then reads
   ``get_state`` and fails the session unless the only top-level tool is ``bash``
   (``tools.commandDocs`` is forced to ``catalog`` but not attested: the prompt is
   text the caller's instructions can imitate, and a replaced prompt has no device
   text). In ``instructions_mode="replace"`` omp's own account of the commands is
   missing from the prompt, so ``XD_REPLACE_NOTE``, which names no tool and no schema,
   is appended to the replacement; the notice that lists the commands is not part of
   the prompt, so it still arrives. A tool whose omp name is one omp answers itself
   (``resolve``, ``reject``, ``propose``, ``report_issue``) or one the shell cannot
   run as a command is refused, as are two tools that share a name once ``_omp_name``
   has applied; a device omp answers itself would otherwise be reachable through the
   guard. The guard holds the device names it was launched with, so
   ``set_tool_table`` takes no new table on a deferred session, before or after
   start, and the tools arrive with the next session.
2. `extension_ui_request{method:"confirm"}` is still handled, exactly as
   the ticket specifies, as a defensive second layer: `omp` may still
   raise a confirm for something unrelated to tool execution (a login
   flow, a provider-tier notice), and a host must answer every request it
   receives or risk stalling the run. When one arrives, this session
   looks up which tool call is currently in flight (tracked from
   ``tool_execution_start``/``tool_execution_end``, in order on the same
   reader thread that delivers the confirm, so there is no race between
   "note which tool started" and "a confirm arrives for it") and asks the
   broker on that tool's behalf, *before* answering -- but only when
   exactly one tool call is in flight. `omp`'s default parallel-tool-
   execution mode runs sibling tool calls from the same assistant turn
   concurrently (``RpcClient`` spawns a fresh daemon thread per host-tool
   call precisely because more than one may be running at once -- see
   this module's concurrency-model note above), so a ``confirm`` frame
   carries no tool-call id on the wire and cannot be safely attributed to
   "whichever tool call is currently in flight" once two or more are
   pending: the wrong tool's ``execute`` callback could silently receive
   another tool's allow/deny decision. When zero or more than one tool
   call is in flight, this session declines the confirm outright rather
   than guess. ``PermissionBroker.ask()`` already checks its own
   granted-tools set and shuts the door on a no-viewer session before it
   ever creates a request or emits anything a human would see (see
   `permissions.py`'s ``ask()`` docstring) -- this session never
   duplicates that check itself, it just always calls into the one
   function that owns it, for both gates. A confirm this session cannot
   attribute to exactly one in-flight tool is declined outright, never
   approved blind.

**Custom-provider injection -- resolved by reading `omp`'s own settings and
provider docs, not assumed.** ``RpcClient`` has no ``base_url``/``api_key``
constructor knobs of its own; a custom OpenAI-compatible provider is
`omp`-level config (`omp://providers.md`'s "Custom providers in
`models.yml`"), loaded only from ``<agent dir>/models.yml``/``.yaml``
(`omp://models.md`'s "Config file location") -- there is no `--config`
overlay path or per-project file for it. ``PI_CODING_AGENT_DIR`` relocates
that entire agent directory (auth store, cache, and the model config
alongside it), so this session gives every launch its own throwaway temp
directory via that env var, writes a ``models.yml`` there, and tears the
directory down in ``close()``. This keeps the human's own `omp` install
(auth, other providers, saved sessions) completely untouched by a
product-launched local-backend run. The conversation itself is never kept
there: it lives in ``session_dir`` (``--session-dir``), below. The file is
written as ``json.dumps(...)`` rather than through a YAML library: JSON is
valid YAML, `omp`'s config loader accepts a `.yml` path with JSON content
without complaint, and this avoids adding a YAML dependency for a one-off
machine-generated file no human ever hand-edits.

**A profile of its own.** `omp` reads two directories of the user's:
its config root (``~/.omp``: ``agent/APPEND_SYSTEM.md``, ``plugins/``,
``.env`` and the rest) and, inside it by default, its agent directory (auth,
settings, ``models.yml``, sessions). ``agent_dir`` points
``PI_CODING_AGENT_DIR`` at a directory the product names (a service's own
auth, settings and ``models.yml``); it and ``omp_base_url`` are exclusive,
since both would own that variable (a profile names its custom endpoint in
its own ``models.yml``). ``agent_dir`` alone still leaves the user's config
root in effect; ``config_dir`` replaces that too, through ``PI_CONFIG_DIR``,
which `omp` joins to ``$HOME``, so it must lie under ``$HOME`` and is passed
relative to it. A project's own context files (``AGENTS.md`` and the like in
the served directory and above it) are read whatever these say. ``binary``
is an absolute path to the `omp` executable, for a service whose ``PATH``
does not have it; never relative, which would resolve inside the served
directory. A start `omp` refuses because the profile has no working model
login ("No models available") is reported as that, with the command that
logs the profile in: ``login_command`` when the product names one (a
service's own seed script), else `omp`'s own ``auth-broker login`` under the
environment this session launches it with (``_login_command``).
A message `omp` refuses with "No API key found for <provider>" (at once, or later as
an unanswered ``prompt`` error) reaches the page as a short owner-facing sentence with
``AgentError.fault_code="agent_login_missing"`` (``_refusal_view``); omp's own text
names a server path and is written only to the server's stderr.

**Retried errors.** omp retries a failed model request itself (a stalled stream, a 429, a
5xx; ``retry.maxRetries``) and announces it with ``auto_retry_start`` after the failed
message, so the failure is not known to be final when it arrives. ``_hold_error`` keeps
each failed request's ``AgentError`` back: ``auto_retry_start`` drops them, and they are
published at ``TurnEnd`` or the session's close, or by ``auto_retry_end`` with
``success=false`` (with omp's own ``finalError`` if nothing was held). A turn that
recovered therefore carries no error, and a run's ``RunResult.error`` is not set by an
attempt omp had already retried. An aborted message is published at once: omp never
retries it, and the host's timeout interrupt reads it as soon as it arrives.
The retry itself is published as ``AgentRetrying`` (``waiting`` with the attempt and
delay, then ``recovered`` or ``failed``, never the error text), so a host can show the
model as retrying while the error is held; ``headless`` passes it on as a ``retrying``
``on_activity`` record.

**Input delivery.** The inspected RPC API exposes a ``streamingBehavior`` prompt
option but no negotiated steering capability. OMP therefore reports
``steers=False`` and this session queues new user inputs locally until the
current turn reaches its terminal event. Inputs are never sent speculatively
with ``streamingBehavior: "steer"``. A transport loss after send is uncertain
and is not retried; queued inputs are rejected on interrupt or process exit.
Each input retains the send guard captured at submission, including while it
waits behind profile application or compaction. The guard checks the original
hosted grant again before sending and at the RPC write; an interrupt or a
replacement grant still refuses the queued input.
When ``session_dir`` is given, OMP keeps its conversation there; the reported
conversation file is recorded and optionally resumed. Cumulative ``Usage``
snapshots remain whole-conversation observations labelled with their current
epoch. ``TurnEnd`` deltas are only attributed within one epoch; resets and
regressions create an explicit new epoch with unknown cross-boundary figures.

``omp_api_key``, when set, is never written into ``models.yml`` as a
literal string: `omp`'s own ``apiKey`` resolution (`omp://providers.md`)
treats that field as an environment-variable name first and a leading
``!`` as a shell command to run, so a literal secret that happens to
collide with a real env var name would be silently replaced by that
variable's value, and one that happens to start with ``!`` would be
executed. This session instead generates a per-session environment
variable name (``_api_key_env_name``), sets it on the launched
subprocess's own environment (never the human's), and writes that name
into ``apiKey`` -- using `omp`'s primary resolution path deliberately,
not fighting it.

**Forms.** With ``ask_forms=True`` omp runs ``--mode rpc-ui`` with ``--tools ask`` (the
plain ``rpc`` mode refuses ``--tools ask``). Its ``ask`` tool then sends one ``form`` UI
request per call and waits for an ``extension_ui_response`` carrying ``data`` or
``cancelled``. The reader thread only hands the request to the loop
(``FormBroker``, ``session/forms.py``) and returns; the answer arrives through
``answer_form``. omp sends a ``cancel`` frame naming the request when its own timeout
runs out or the turn is aborted, which closes the form. omp needs the form-capable
``ask`` (19.6.0 or later, or a build carrying it); ``start`` reads the tool's schema
from ``get_state`` and, when ``html`` is not in it, drops the broker with a warning.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import hashlib
import json
import math
import os
import re
import shlex
import shutil
import sys
import tempfile
import threading
import time
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, List, Optional, Sequence

from omp_rpc import host_tool
from omp_rpc.client import RpcCommandError, RpcTimeoutError

from .. import hosted_authority, hosted_state, observability, product
from ..refusal import Busy
from ..tools import host_tool_name
from . import logfiles, turn_images
from .base import (
    AGENT_CONNECTING,
    AGENT_READY,
    AGENT_UNAVAILABLE,
    CLOSE_CHILD_EXITED,
    AgentClosed,
    AgentError,
    AgentModelChanged,
    AgentModelsAvailable,
    AgentRetrying,
    AgentRuntimeResolved,
    AgentStatus,
    CommandRefused,
    Compaction,
    InputState,
    RequestUsage,
    SandboxStatus,
    SessionReset,
    TextDelta,
    ThinkingBudget,
    ToolResult,
    ToolUse,
    TurnEnd,
    UnknownRequest,
    Usage,
    context_figures,
    turn_not_sent,
)
from .forms import FormBroker
from .omp_cwd import omp_cwd as _omp_cwd
from .omp_session_file import (
    SessionFileError,
    capture_native_snapshot,
    relocate_session_file,
    rollback,
)
from .rpc_client import LeanRpcClient as RpcClient
from .rpc_client import SendRefused


def _provider_id() -> str:
    """The provider id this session's generated `models.yml` registers its
    custom endpoint under, ``<product>-local`` (Mesh: ``mesh-local``).
    Arbitrary and internal: nothing outside this file ever needs to know it,
    since the `--model` flag this session builds always carries the full
    "provider/modelId" reference."""
    return "%s-local" % product.current().name


# `settings.py`'s `model` key is nullable ("unset falls back to the backend's
# own default"); a local/arbitrary endpoint has no real "default model" the
# way a hosted provider does, so this is a permissive placeholder rather
# than a guess at a real model id. Many single-model local servers
# (llama.cpp serving one loaded model, most `vllm` deployments) ignore the
# `model` field on an OpenAI-compatible request entirely; a multi-model
# server (Ollama) requires a real match, so a human running one of those
# must set `model` explicitly -- this only makes that an explicit setting
# rather than a required-but-undocumented one.
_DEFAULT_MODEL_ID = "default"

# `RpcClient` keeps its 30-second startup and request defaults unless explicitly
# overridden. `run_prompt` exposes an opt-in per-request override for OMP's
# headless batch calls; interactive sessions retain the default.

# How long the model listing after READY is waited for before the field's
# suggestions are given up on. It is asked on a thread of its own, beside the
# session's control calls rather than ahead of them (`_emit_available_models`),
# so this bounds nothing a turn waits on, only a wait nothing else needs.
_MODEL_LIST_TIMEOUT = 10.0

# How often a ready session looks at whether its `omp` child is still there.
_CHILD_POLL_INTERVAL = 1.0

#: Idle compaction: a session whose context holds at least this many tokens, left alone for
#: ``IDLE_COMPACT_AFTER`` seconds after a turn ends, is compacted so the next turn does not
#: pay a cold read of a large prompt once the provider's prompt cache has lapsed. omp has the
#: same feature (``compaction.idle*``) but arms it from its interactive UI's timer only, so an
#: RPC-driven omp never runs it; this session drives omp's ``compact`` command itself.
IDLE_COMPACT_TOKENS = 100_000
IDLE_COMPACT_AFTER = 8 * 60.0
#: A conversation whose last assistant message is older than this has a cold prompt cache.
COMPACT_COLD_AFTER = 15 * 60.0

#: The built-in tool ``deferred_tools`` enables: omp runs the mounted host tools as its commands.
_XD_TRANSPORT_TOOLS = ("bash",)
#: The first upstream omp release whose ``ask`` tool sends ``form`` UI requests.
MIN_FORMS_OMP = "19.6.0"
#: The guard extension ``deferred_tools`` loads (``-e``), shipped beside this module.
XD_GUARD = Path(__file__).with_name("omp_xd_guard.js")
#: The command the guard registers last, once its handlers are in place; the proof it loaded.
XD_GUARD_COMMAND = "annealage-xd-guard"
#: What a ``deferred_tools`` session with a replaced system prompt is told about its tools.
#: omp writes its own account of the commands into the prompt it builds, and a replaced prompt
#: has none, so without this the model would not know how to run the tools. It names no tool and
#: no schema, so it is the same for every run and can sit in a shared prefix.
XD_REPLACE_NOTE = (
    "Your tools are not listed individually; they are commands of the bash tool, and a notice "
    "lists the commands you can run. Run `<tool> --help` for one tool's description and argument "
    "schema; read it before you first call that tool. To call a tool, run `<tool> --arg value` "
    "with one bash call, or pass the arguments as one JSON object with `<tool> --json '{...}'`. "
    "A call with invalid arguments returns the usage: correct it and call again. bash does "
    "nothing else in this session: one tool command per call, with no pipe, redirect, "
    "substitution or variable, and any other program is refused."
)
#: A command word omp mounts a tool under (``tool-commands.ts``). A tool with another name stays
#: top-level, and ``_confirm_xd_launch`` refuses the launch.
_XD_DEVICE_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
#: Device names omp answers itself, before it looks at the tools a host registered
#: (``resolve``, ``reject`` and ``propose`` are special commands of the bash transport,
#: ``report_issue`` is the auto-QA tool, omp 19.7.0). A host tool with one of these names
#: would be shadowed by omp's command and, past the guard, would reach it.
_XD_RESERVED_DEVICES = frozenset(("report_issue", "resolve", "reject", "propose"))
#: What ``deferred_tools`` adds to the ``--config`` overlay: the tools mount as bash
#: commands, and the prompt lists them instead of inlining their schemas.
_XD_SETTINGS = {"tools": {"commands": True, "commandDocs": "catalog"}}
#: What every run forces through a ``--config`` overlay, which outranks the user's, the
#: profile's and the project's settings (a project's ``.omp/settings`` outranks the
#: agent directory's ``config.yml``, so only the overlay holds). It is the second layer:
#: omp runs in a directory of its own (the module docstring), where there is no project
#: config to load. ``tools.intentTracing`` is omp's default-on ``i`` field, a free-text
#: "intent" argument it adds to every tool schema (about 57 characters of schema per
#: tool, in a table the model reads in every request); nothing here reads the answer.
_BASE_SETTINGS = {"mcp": {"enableProjectConfig": False}, "tools": {"intentTracing": False}}

#: Compaction methods, set by this session and not by the user's omp config (the overlay wins).
#: ``soft`` is a text summary by the active model, the same on a local and a provider model.
#: ``remote`` (a provider's own, possibly opaque, compaction), ``handoff``, ``snapcompact`` (image
#: archives) and ``shake`` are left out, and omp's context management replaces summaries.
_COMPACTION_SETTINGS = {
    "methodOrder": ["soft"],
    "experimentalContextManagement": False,
}

# How long the ``compact`` request is waited for: it summarises the whole conversation, which
# outlasts ``RpcClient``'s 30-second default for ordinary requests.
_COMPACT_REQUEST_TIMEOUT = 600.0
_COMPACT_SETTLE_POLL = 5.0


class OmpSession:
    """An ``AgentSession`` driving a real ``omp_rpc.RpcClient``.

    ``on_event`` is called with every ``AgentEvent`` this session produces,
    exactly as ``session/sdk.py`` and ``session/codex.py`` document; this
    class never touches a socket, an ``EventLog`` or a ``ViewerRegistry``
    either.

    ``client_factory`` is this class's injection seam for tests, the same
    role ``CodexSession.client_factory`` plays: a callable taking the same
    keywords ``RpcClient()`` does and returning anything with its public
    method surface. Defaults to ``RpcClient`` itself.

    ``tool_table`` is the product tool server's ``ToolServer.host_tool_table()``
    snapshot (``{name: ToolSpec(schema, description, handler, write)}``: the
    product's tools by their own names, each remote MCP server's as
    ``<remote>__<tool>``), taken once at construction the same way
    ``SdkSession`` is handed ``bus.tools.mcp_servers`` once: every tool this
    session ever exposes to `omp` comes from this snapshot, registered as
    `omp` host tools rather than through a second transport (unlike Codex,
    which needs its own stdio-to-HTTP MCP bridge -- see this file's module
    docstring). A write-grade call asks the broker under that same name.
    ``set_tool_table`` replaces it mid-session (a remote reached late).

    ``agent_dir``, ``config_dir``, ``binary``, ``session_dir``, ``resume`` and
    ``on_session_file`` are this module's docstring's profile (agent and
    config directories), executable,
    conversation directory, conversation file to resume, and the callback
    that records the conversation file `omp` reports. Without
    ``session_dir`` the conversation is not kept (``--no-session``).
    ``strict_resume=True`` refuses missing/cancelled/failed switches or a
    mismatched native conversation instead of falling back to a fresh one.
    Headless durable resume uses it; interactive resume keeps its existing
    best-effort default.
    ``login_command`` is the shell command, shown verbatim, that logs the
    profile in when a start fails for want of a model login; without it the
    session names `omp`'s own.

    ``request_timeout`` optionally overrides ``RpcClient``'s per-request wait;
    ``None`` leaves its 30-second default unchanged.
    ``compaction_threshold_tokens`` overrides omp's automatic compaction trigger
    through ``compaction.thresholdTokens`` and disables per-model thresholds;
    zero leaves omp's settings untouched. This trigger is not a hard context
    limit, and is separate from idle compaction.

    ``builtin_tools`` names omp built-in tools to leave enabled, passed as
    ``--tools``; empty (the default) is ``--no-tools``. Only ``headless.run_prompt``
    sets it, from a short allowlist of network-read tools. Such a tool runs
    inside omp: the ``host_tool_call`` broker gate, grading and permission cards
    never see it, and omp runs with ``--auto-approve``.

    ``deferred_tools=True`` presents the host tools as commands of omp's ``bash`` tool
    instead of top-level tools: the model runs ``<tool> --help`` for a schema and
    ``<tool> --arg value`` to run it, so the prompt carries a short listing rather than
    every schema. It enables omp's built-in ``bash`` (``--tools bash``), the transport,
    and loads the packaged guard extension (``omp_xd_guard.js``, ``-e``) that blocks every
    use of it except one command line that runs one of this session's own devices;
    ``--no-extensions`` still keeps project and user extensions out. The guard is told
    the device names through ``ANNEALAGE_XD_DEVICES``. A ``--config`` overlay forces
    ``tools.commands`` and ``tools.commandDocs=catalog``, ``start`` verifies the first,
    and ``set_tool_table`` refuses a new table (see the module docstring). It cannot be
    combined with ``builtin_tools``: the guard has no top-level tool to allow beyond
    ``bash``.

    ``ask_forms=True`` gives the model omp's ``ask`` tool and draws what it asks as a form
    in the browser. omp is launched ``--mode rpc-ui`` (the plain ``rpc`` mode has no tool
    UI, so it never offers ``ask``) with ``--tools ask`` added to ``builtin_tools``, and
    each ``ask`` call arrives as one ``form`` UI request that ``FormBroker`` turns into a
    ``FormRequest`` event and, once the human answers, into the answer omp reads. It needs
    an omp that sends ``form`` requests (see the module docstring), and it cannot be combined
    with ``deferred_tools`` (the guard allows only the transport). A host tool named ``ask`` is
    registered as ``<server>__ask`` like any other name omp owns, so it does not clash.

    ``idle_compact_tokens`` and ``idle_compact_after`` set the context size and
    idle time thresholds. While compaction runs, input waits behind it.
    A resumed conversation is eligible from readiness.
    ``compaction_summary_model`` names the model that summarises a compaction this session
    starts when the prompt cache is cold (the last assistant message is more than
    ``compaction_cold_after`` seconds old); empty (the default) leaves compaction to omp
    throughout. See the module docstring.
    """

    #: No positive steering capability is negotiated by the observed RPC API.
    #: A message during a turn is held locally until its terminal boundary.
    steers = False

    supports_send_check = True

    def __init__(
        self,
        on_event,
        *,
        cwd,
        session_id,
        broker=None,
        model: Optional[str] = None,
        model_role: Optional[str] = None,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        tool_table: Optional[dict] = None,
        on_sdk_session_id=None,
        client_factory: Optional[Callable[..., Any]] = None,
        instructions: Optional[str] = None,
        instructions_mode: str = "append",
        agent_dir=None,
        config_dir=None,
        binary: Optional[str] = None,
        session_dir=None,
        resume: Optional[str] = None,
        strict_resume: bool = False,
        on_session_file=None,
        turn: int = 0,
        login_command: Optional[str] = None,
        thinking: Optional[str] = None,
        request_timeout: Optional[float] = None,
        compaction_threshold_tokens: int = 0,
        on_request_usage: Optional[Callable[[dict], None]] = None,
        builtin_tools: Sequence[str] = (),
        deferred_tools: bool = False,
        ask_forms: bool = False,
        provider_session_id: Optional[str] = None,
        cache_retention: Optional[str] = None,
        idle_compact_tokens: int = IDLE_COMPACT_TOKENS,
        idle_compact_after: float = IDLE_COMPACT_AFTER,
        compaction_summary_model: str = "",
        compaction_cold_after: float = COMPACT_COLD_AFTER,
    ):
        if (
            isinstance(compaction_threshold_tokens, bool)
            or not isinstance(compaction_threshold_tokens, int)
            or compaction_threshold_tokens < 0
        ):
            raise ValueError("compaction_threshold_tokens must be a non-negative integer")
        self._compaction_threshold_tokens = compaction_threshold_tokens
        if not isinstance(compaction_summary_model, str):
            raise ValueError("compaction_summary_model must be a string")
        self._compaction_summary_model = compaction_summary_model.strip()
        if not compaction_cold_after > 0:
            raise ValueError("compaction_cold_after must be positive")
        self._compaction_cold_after = compaction_cold_after
        # omp's own tools to leave enabled (``--tools``); none by default, which
        # is ``--no-tools``. They run inside omp, outside the broker.
        self._builtin_tools = tuple(builtin_tools)
        # Host tools as bash commands behind the packaged guard (class docstring).
        self._deferred_tools = bool(deferred_tools)
        # The ``ask`` tool, with its forms drawn by the browser (class docstring).
        self._ask_forms = bool(ask_forms)
        self._overlay_dir: Optional[Path] = None
        self._omp_cwd: Optional[str] = None
        self._omp_cwd_ephemeral: Optional[Path] = None
        # Called on the session's loop with one ``hosted_state.usage_event`` per
        # provider request; ``None`` (the default) registers nothing extra.
        self._on_request_usage = on_request_usage
        self._on_event = on_event
        self.cwd = str(cwd)
        self.session_id = session_id
        self.sdk_session_id = None
        self._broker = broker
        # The forms omp's ``ask`` tool puts to the human; None when this session has no ask.
        self._forms: Optional[FormBroker] = (
            FormBroker(
                self._emit,
                send_answer=self._send_form_answer,
                send_cancel=self._send_form_cancel,
            )
            if self._ask_forms
            else None
        )
        if model_role not in (None, "smol", "default", "slow"):
            raise ValueError("model_role must be one of smol, default or slow")
        if model_role is not None and (model is not None or base_url is not None):
            raise ValueError("model_role cannot be combined with model or base_url")
        self._model = model
        self._model_role = model_role
        # exactly today's keywords otherwise.
        self._instructions = instructions or None
        if instructions_mode not in ("append", "replace"):
            raise ValueError("instructions_mode must be 'append' or 'replace'")
        if instructions_mode == "replace" and not self._instructions:
            raise ValueError("instructions_mode='replace' needs instructions to replace with")
        self._instructions_mode = instructions_mode
        self._base_url = base_url
        self._api_key = api_key
        self._tool_table = dict(tool_table or {})
        self._on_sdk_session_id = on_sdk_session_id
        self._client_factory = client_factory or RpcClient
        self._profile_dir = (
            os.path.abspath(os.path.expanduser(str(agent_dir))) if agent_dir else None
        )
        self._config_dir = os.path.expanduser(str(config_dir)) if config_dir else None
        # PI_CONFIG_DIR's value, relative to $HOME; set by _configuration_refusal.
        self._config_rel: Optional[str] = None
        self._binary = os.path.expanduser(binary) if binary else None
        # Absolute now, against the caller's directory: omp starts in another one, so a
        # relative path would be read against that.
        self._session_dir = Path(os.path.abspath(session_dir)) if session_dir is not None else None
        self._resume = resume or None
        self._strict_resume = strict_resume
        #: Hosted restore sets this before start, from its authenticated artifact binding.
        self.expected_native_session_id: Optional[str] = None
        #: Hosted handover enables this to require a final post-exit native snapshot.
        self.checkpoint_capture_native = False
        self.checkpoint_snapshot = None
        self.last_request_timeout = None
        #: ``() -> check``, where ``check() -> reason | None`` is asked at the moment
        #: a prompt would be sent to the provider, in the thread that sends it (hosted
        #: apps set it: the turn's own authority must still hold).
        self.send_guard = None
        #: Optional separate hosted maintenance authority; never used for prompts.
        self.compaction_guard = None
        #: ``() -> None``, called when omp may still be running work this session can no
        #: longer track (a hosted app fences its worker with it).
        self.fence_hook = None
        #: Turns omp itself reported finished (``agent_end``), read in wire order.
        self._agent_end_turns: set = set()
        self._timeout_interrupt_turn = None
        # A failed model request's errors, kept back until omp says whether it
        # retries (``_hold_error``). Loop thread only.
        self._held_errors: List[AgentError] = []
        # An ``AgentRetrying("waiting")`` has been published and not settled.
        self._retry_waiting = False
        self._on_session_file = on_session_file
        self._thinking = thinking
        self._provider_session_id = provider_session_id
        self._cache_retention = cache_retention
        self._request_timeout = request_timeout
        self._login_command = login_command or None
        self.session_file: Optional[str] = None
        # For backend_logs: the client whose stderr omp_rpc keeps (bounded, and
        # still readable once that client has stopped, which is when it
        # matters), the omp process's pid once it is known, when start() began
        # and when it failed, and the logs directory the environment omp was
        # given points at.
        self._stderr_client = None
        self._omp_pid: Optional[int] = None
        self._watch_task: Optional[asyncio.Future] = None
        self._started_at: Optional[float] = None
        self._start_failed_at: Optional[float] = None
        self._omp_logs_dir: Optional[str] = None

        self._status = AGENT_CONNECTING
        self._client = None
        observability.track_session(self)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        # The throwaway PI_CODING_AGENT_DIR an omp_base_url run writes its
        # models.yml into, removed by close(); never where a conversation is.
        self._temp_agent_dir: Optional[Path] = None
        # The private directory holding the replacement system prompt file.
        self._system_prompt_dir: Optional[Path] = None
        # The last turn of a resumed session's history (launch passes
        # bus.turn), so the next one continues its numbering.
        self._turn = int(turn)
        # Read only on omp_rpc's reader thread (``_on_message_update``).
        self._thinking_budget = ThinkingBudget()
        # Retain ownership through the terminal event's asynchronous usage read:
        # a later input must not start until that turn's counters are settled.
        self._running = False
        # A live profile is a barrier between turns, including queued inputs.
        self._profile_pending = None
        self._profile_task = None
        self._profile_status = None
        self._settling_turn: Optional[int] = None
        self._turn_settle_task = None
        self._input_queue = deque()
        self._automation_completion = None
        self._automation_attempt_id = None
        self._automation_context = None
        self._automation_interrupted = False
        self._next_input_turn = self._turn
        self._active_input_id: Optional[str] = None
        # end_turn_after_tool's tool call ids, read on the reader thread once
        # that call's result is delivered (_on_tool_execution_end), and the
        # stop reason the turn it ends reports.
        self._end_turn_calls: set = set()
        self._stop_reason: Optional[str] = None
        # Last assistant message in wire order, captured on the reader thread.
        self._assistant_stop: tuple = (None, None)
        # OMP can represent missing provider usage as an all-zero record.
        self._unknown_usage_turns: set = set()
        self._incomplete_usage_epoch = False
        # The session's cumulative cost and tokens at the last turn end (or
        # at start), which the next turn's figures are the difference from.
        self._usage: Optional[dict] = None
        self._usage_epoch = 0
        self._conversation_id = str(self.session_id or uuid.uuid4().hex)
        self.resolved_runtime = None
        self._runtime_identity = None
        # (turn, provider requests seen in it), written only on the reader
        # thread, in wire order: the n of the deterministic usage event id.
        self._request_count: tuple = (None, 0)
        self._closing = False
        self._viewers_seen = 0
        # tool_call_id -> tool_name for whichever host-tool calls are
        # currently in flight, written and read only from `RpcClient`'s own
        # reader thread (`tool_execution_start`/`_end` and
        # `extension_ui_request` are all delivered on that one thread, in
        # wire order), so no lock is needed: see this module's docstring on
        # the confirm adapter's correlation.
        self._pending_tool_names: dict = {}

        # One small pool for every one-shot blocking `RpcClient` call
        # (start/stop/prompt/abort/get_state); see this module's docstring
        # on why no second "drain" pool is needed the way Codex's is.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="omp-session")
        # The model listing's own pool and the task waiting on it, which
        # close() cancels: an omp slow to list its models must not queue a
        # prompt, an abort or the stop behind that listing on the pool above
        # (see _emit_available_models).
        # Abort is asked on a pool of its own: queued on ``_executor`` it would wait
        # behind a prompt that is itself waiting for omp's response.
        self._abort_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="omp-abort")
        self._models_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="omp-models")
        self._models_task: Optional[asyncio.Future] = None
        if not idle_compact_tokens > 0 or not idle_compact_after > 0:
            raise ValueError("idle compaction thresholds must be positive")
        self._idle_compact_tokens = idle_compact_tokens
        self._idle_compact_after = idle_compact_after
        # The context fill the last turn's usage reported (None: unknown), the idle clock, and
        # the compaction task, which is a barrier to input exactly as ``_profile_task`` is.
        self._context_tokens: Optional[int] = None
        self._idle_compact_handle: Optional[asyncio.TimerHandle] = None
        self._compact_task: Optional[asyncio.Future] = None
        self._external_idle = False
        self._idle_since = None
        self._idle_eligible_reported = False
        self._compact_attempted_since = None
        self._automation_waiters = 0
        # Its own pool: a minutes-long ``compact`` on ``_executor`` would hold up ``close``'s stop.
        self._compact_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="omp-compact")

    # -- AgentSession surface -------------------------------------------------

    def agent_status(self) -> str:
        return self._status

    def metrics_state(self) -> str:
        """The bounded state ``observability`` counts this session in."""
        if self._status == AGENT_READY and getattr(self, "_running", False):
            return "busy"
        return self._status

    def _set_status(self, status: str) -> None:
        """Record a status and announce the change. See ``SdkSession``'s
        identical method for why: announced only on a change, and after the
        field is set, so anything the callback does synchronously sees it."""
        if status == self._status:
            return
        self._status = status
        self._emit(AgentStatus(status=status))

    def sandbox_status(self) -> SandboxStatus:
        """`omp` runs with every built-in tool disabled (``--no-tools``), except
        that ``deferred_tools`` enables ``read`` and ``write`` behind the guard
        extension: the model's only capabilities are the product's own host
        tools, which never expose a shell or an unrestricted filesystem writer.
        There is therefore no sandbox to request in the bwrap/landlock/Seatbelt
        sense ``SdkSession``/``CodexSession`` report -- the "session with no
        shell to contain reports requested false" case ``base.py``'s own
        ``SandboxStatus`` docstring names. The guard is a software check inside
        omp, not an operating-system boundary.
        """
        return SandboxStatus(requested=False, active=False, missing=())

    def backend_logs(self) -> list:
        """omp's own process log, its conversation file and the stderr
        omp_rpc kept (``logfiles.omp_logs``). Without omp's pid (it exited
        before it was ready), the log is guessed only once the start has failed
        and the session is unavailable: the newest log a no longer running omp
        wrote between the start and its failure. Until then, no process log."""
        stderr = getattr(self._stderr_client, "stderr", None)
        failed_at = self._start_failed_at if self._status == AGENT_UNAVAILABLE else None
        return logfiles.omp_logs(
            logs_dir=self._omp_logs_dir,
            pid=self._omp_pid,
            since=self._started_at,
            until=failed_at,
            session_file=self.session_file,
            session_dir=self._session_dir,
            stderr=stderr if isinstance(stderr, str) else None,
        )

    def on_viewer_presence(self, count: int) -> None:
        """Keep the broker's view of viewer count in step with the
        registry's. Identical in intent to ``SdkSession.on_viewer_presence``
        and ``CodexSession.on_viewer_presence``; see either docstring."""
        if self._broker is None:
            return
        while self._viewers_seen < count:
            self._broker.viewer_connected()
            self._viewers_seen += 1
        while self._viewers_seen > count:
            self._broker.viewer_disconnected()
            self._viewers_seen -= 1

    def turn_refusal(self) -> Optional[str]:
        """Report local admission limits before the caller consumes turn notes."""
        if self._profile_status and self._profile_status["status"] == "error":
            return "model profile could not be applied; restart the session"
        if (self._running or self._input_queue) and len(self._input_queue) >= 8:
            return Busy("input queue is full; wait for a queued turn to finish")
        return None

    def automation_metadata(self) -> dict:
        return {
            "inflight": self._automation_attempt_id is not None,
            "attempt_id": self._automation_attempt_id,
            **(self.resolved_runtime or {}),
        }

    async def submit_automated_turn(
        self,
        blocks: list,
        *,
        attempt_id: str,
        on_admitted,
        viewer=None,
        dispatch_context_factory=None,
        model=None,
        effort=None,
    ) -> dict:
        """Submit one scope-bound turn and await its real terminal boundary."""
        if not isinstance(attempt_id, str) or not attempt_id:
            raise ValueError("attempt_id must be a non-empty string")
        if not callable(on_admitted):
            raise ValueError("on_admitted must be callable")
        if (model is None) != (effort is None):
            raise ValueError("model and effort must be supplied together")
        if self._compact_task is not None:
            self._automation_waiters += 1
            try:
                await asyncio.shield(self._compact_task)
            finally:
                self._automation_waiters -= 1
        if (
            self._client is None
            or self._status != AGENT_READY
            or self._closing
            or self._running
            or self._input_queue
            or self._profile_pending is not None
            or self._profile_task is not None
            or self._automation_attempt_id is not None
        ):
            raise RuntimeError("OMP session is not idle for automated work")
        if self._people_pending():
            raise RuntimeError("human permission cards or forms are pending")
        from contextlib import nullcontext
        from contextvars import copy_context

        completion = asyncio.get_running_loop().create_future()
        self._automation_attempt_id = attempt_id
        self._automation_completion = completion
        self._automation_interrupted = False
        admitted = False
        context = dispatch_context_factory() if dispatch_context_factory else nullcontext()
        try:
            with context:
                if model is not None:
                    await self.set_input_model(model, effort)
                self._automation_context = copy_context()
                on_admitted()
                admitted = True
                await self.submit_turn(blocks, viewer=viewer)
                terminal = await asyncio.shield(completion)
                return {"attempt_id": attempt_id, "actual_cost_usd": terminal.cost_usd}
        except BaseException:
            if admitted:
                try:
                    await asyncio.wait_for(self.interrupt(), timeout=5)
                    await asyncio.wait_for(asyncio.shield(completion), timeout=5)
                except BaseException:
                    self._set_status(AGENT_UNAVAILABLE)
            raise
        finally:
            # An unavailable session can still receive callbacks from a live
            # native process. Keep their expired generation attached so host
            # mutation guards reject them instead of treating them as manual.
            if not admitted or (
                completion.done() and not completion.cancelled() and completion.exception() is None
            ):
                self._automation_context = None
                self._automation_completion = None
                self._automation_attempt_id = None

    def durable_input_ready(self):
        return not (
            self._client is None
            or self._status != AGENT_READY
            or self._closing
            or self._profile_pending is not None
            or self._profile_task is not None
            or self._compact_task is not None
            or self._automation_attempt_id is not None
        )

    async def submit_durable_input(self, blocks, turn, before_send, *, on_written=None):
        """Submit one durable input, returning its confirmed RPC outcome."""
        if not self.durable_input_ready():
            return None
        loop = asyncio.get_running_loop()
        expanded = await loop.run_in_executor(
            None, turn_images.expand_turn_blocks, blocks, self.cwd
        )
        message, images = _to_omp_prompt(expanded)
        # A user message beginning with a slash must not invoke an omp command.
        if message.startswith("/"):
            message = "\\" + message
        bound_turn = await before_send()
        if isinstance(bound_turn, tuple):
            turn, prefix = bound_turn
            if prefix:
                prefix_text, _ = _to_omp_prompt(prefix)
                message = prefix_text + "\n\n" + message
        elif bound_turn is not None:
            turn = bound_turn
        started = not self._running
        if started:
            self._turn = turn
            self._next_input_turn = max(self._next_input_turn, turn)
            self._turn_started = time.monotonic()
            self._cancel_idle_compaction()
            self._running = True
        client = self._client

        def send():
            request_id = client._next_request_id()
            if on_written is None:
                invoked = client._submit_prompt(
                    "prompt",
                    request_id,
                    message=message,
                    images=images,
                    streamingBehavior="steer",
                )
            else:
                with client.observe_write(on_written):
                    invoked = client._submit_prompt(
                        "prompt",
                        request_id,
                        message=message,
                        images=images,
                        streamingBehavior="steer",
                    )
            return "submitted" if invoked else "local"

        try:
            state = await self._run_blocking(send)
            if started and state == "local":
                self._running = False
                self._emit(TurnEnd(turn=turn, stop_reason="end_turn", cost_usd=None))
            return state, None
        except (SendRefused, RpcCommandError) as exc:
            if started:
                self._running = False
                self._emit(TurnEnd(turn=turn, stop_reason="rejected", cost_usd=None))
            return "failed", str(exc)
        except Exception as exc:
            if _process_gone(exc):
                end_untracked = self._running and self._active_input_id is None
                self._fail(exc)
                if end_untracked:
                    self._running = False
                    self._emit(
                        TurnEnd(turn=self._turn, stop_reason="backend_exited", cost_usd=None)
                    )
            return "delivery_uncertain", str(exc)

    async def submit_turn(
        self, blocks: list, viewer: Optional[str] = None, *, send_check=None, on_send_refused=None
    ) -> None:
        """Queue human inputs until the current backend turn reaches a boundary."""
        if self._client is None or self._status != AGENT_READY:
            self._emit(
                AgentError(stderr="", remediation=turn_not_sent(self._status), viewer=viewer)
            )
            return
        self.last_request_timeout = None
        self._next_input_turn += 1
        input_id = uuid.uuid4().hex
        turn = self._next_input_turn
        self._emit(InputState(input_id, turn, "received"))
        authority_check = self.send_guard() if self.send_guard is not None else None
        if authority_check is not None and send_check is not None:

            def check():
                return authority_check() or send_check()
        else:
            check = authority_check or send_check
        job = (input_id, turn, blocks, viewer, check, send_check, on_send_refused)
        if (
            self._running
            or self._input_queue
            or self._profile_pending is not None
            or self._profile_task is not None
            or self._compact_task is not None
        ):
            if len(self._input_queue) >= 8:
                self._emit(InputState(input_id, turn, "rejected", "input queue is full"))
                self._emit(TurnEnd(turn=turn, stop_reason="rejected", cost_usd=None))
                return
            self._input_queue.append(job)
            self._emit(InputState(input_id, turn, "queued"))
            return
        await self._send_input(job)

    async def _send_input(self, job) -> None:
        input_id, turn, blocks, viewer, check, send_check, on_send_refused = job
        self._turn = turn
        self._turn_started = time.monotonic()
        self._active_input_id = input_id
        self._cancel_idle_compaction()
        self._running = True
        stage = "pre"
        try:
            loop = asyncio.get_running_loop()
            expanded = await loop.run_in_executor(
                None, turn_images.expand_turn_blocks, blocks, self.cwd
            )
            message, images = _to_omp_prompt(expanded)
            # A user message beginning with a slash must not invoke an omp command.
            if message.startswith("/"):
                message = "\\" + message
            if self._automation_attempt_id is not None and (
                self._automation_interrupted or self._closing
            ):
                raise RuntimeError("OMP automated prompt was stopped before submission; not sent")
            refusal = check() if check is not None else None
            if refusal:
                raise RuntimeError(refusal)

            def send_prompt():
                # In the thread that calls the provider, behind whatever the
                # executor was busy with. With the lean client the check runs
                # under the client's write lock, immediately before the bytes
                # are written (``LeanRpcClient.send_gate``); any other client
                # gets the check just before the call.
                gate = getattr(self._client, "send_gate", None)
                if check is None:
                    return _prompt_invoked(self._client, message, images)
                if gate is None:
                    refusal = check()
                    if refusal:
                        raise RuntimeError(refusal)
                    return _prompt_invoked(self._client, message, images)
                with gate(check):
                    return _prompt_invoked(self._client, message, images)

            stage = "send"
            invoked = await self._run_blocking(send_prompt)
            self._emit(InputState(input_id, turn, "provider_ack"))
            if not invoked:
                # omp took the text as a command of its own and ran no agent: no
                # ``agent_start``, no ``agent_end``, so nothing else would end this turn.
                self._running = False
                self._active_input_id = None
                self._emit(TurnEnd(turn=turn, stop_reason="end_turn", cost_usd=None))
                self._arm_idle_compaction()
                await self._send_next_queued()
        except Exception as exc:
            if isinstance(exc, (TimeoutError, RpcTimeoutError)):
                self.last_request_timeout = "prompt"
            if self._automation_attempt_id is not None:
                self._set_status(AGENT_UNAVAILABLE)
                raise
            if _process_gone(exc):
                self._fail(exc, viewer=viewer)
            elif (
                self.send_guard is not None
                and stage == "send"
                and not isinstance(exc, (SendRefused, RpcCommandError))
            ):
                # Hosted, and the prompt may have been written without omp's answer
                # arriving (a timeout, a failure after the write): its work could
                # be running, so this is not a refusal a successor may follow.
                await self._tear_down_after_uncertain_send(exc, viewer)
            else:
                self._running = False
                self._active_input_id = None
                self._emit(
                    InputState(input_id, turn, "rejected", _refusal_view(str(exc))[0] or str(exc))
                )
                self._refused(str(exc) or type(exc).__name__, turn, ends_turn=True)
                if send_check is not None and on_send_refused is not None:
                    reason = send_check()
                    if reason:
                        try:
                            await on_send_refused(reason)
                        except Exception as failure:
                            sys.stderr.write(
                                "warning: could not report input refusal: %r\n" % (failure,)
                            )

    async def _tear_down_after_uncertain_send(self, exc: BaseException, viewer) -> None:
        """Kill omp's process group and fail closed; fence the worker through
        ``fence_hook`` unless the group is verified gone."""
        verified = False
        kill = getattr(self._client, "kill", None)
        if kill is not None:
            try:
                verified = (await _run_in_new_thread(kill, 3.0)) is True
            except Exception as failure:
                sys.stderr.write("warning: could not kill the agent process: %r\n" % (failure,))
        if not verified and self.fence_hook is not None:
            self.fence_hook()
        self._fail(
            exc,
            viewer=viewer,
            remediation="the message may have reached the agent without being acknowledged, so the "
            "agent was shut down; start the session again",
        )

    async def _send_next_queued(self) -> None:
        if self._running or self._status != AGENT_READY or self._compact_task is not None:
            return
        if self._profile_pending is not None or self._profile_task is not None:
            self._start_profile_apply()
            return
        if not self._input_queue:
            return
        await self._send_input(self._input_queue.popleft())

    def _settle_queued_inputs(self, reason: str) -> None:
        while self._input_queue:
            input_id, turn, _blocks, _viewer, _check, _send_check, on_send_refused = (
                self._input_queue.popleft()
            )
            self._emit(InputState(input_id, turn, "rejected", reason))
            self._emit(TurnEnd(turn=turn, stop_reason="rejected", cost_usd=None))
            if on_send_refused is not None:
                asyncio.ensure_future(on_send_refused(reason))

    def _refused(self, reason: str, turn: int, *, ends_turn: bool) -> None:
        """`omp` refused a message (at once, or later: ``_on_protocol_error``).
        Reported in the chat; the session stays ready. ``ends_turn`` closes
        the turn the message would have started, so the pane does not wait on
        it."""
        shown, remediation, code = _refusal_view(reason)
        if code is not None:
            # The raw text names the server's profile path and advice for a person at
            # that machine; the page gets the short sentence, the operator the log.
            sys.stderr.write("warning: omp refused a message (%s): %s\n" % (code, reason))
        self._emit(
            AgentError(stderr=shown or reason, remediation=remediation, fault_code=code, turn=turn)
        )
        if ends_turn:
            self._running = False
            if self._active_input_id is not None:
                self._emit(InputState(self._active_input_id, turn, "rejected", shown or reason))
            self._active_input_id = None
            self._emit(TurnEnd(turn=turn, stop_reason="rejected", cost_usd=None))
            asyncio.ensure_future(self._send_next_queued())

    def end_turn_after_tool(self) -> None:
        """A tool result asked to end the turn (``tools.ok``'s ``end_turn``).
        Called from the tool's handler, before omp has its result; omp's
        ``tool_execution_end`` for that same tool call (``_on_tool_execution_end``)
        is when the result is in the conversation, and the turn is aborted
        then. Keyed on the call's id, so a sibling tool running in parallel
        cannot trigger it, and forgotten when the turn settles, so a request
        whose end never came cannot end a later turn."""
        tool_call_id = _TOOL_CALL_ID.get()
        if tool_call_id is not None:
            self._end_turn_calls.add(tool_call_id)

    async def set_tool_table(self, tool_table: dict) -> bool:
        """Register ``tool_table`` (``ToolServer.host_tool_table()``'s shape)
        as this session's host tools in place of the old set, through omp's
        ``set_host_tools``, which applies before the next model call. False
        when `omp` is not running to take them. A product that scopes its tools
        (``Product.session_tools``) hands over ``ToolServer.scoped_host_tool_table()``,
        so the table stays inside ``bus.tool_scope``, which refuses a call outside it
        at execute time regardless. A ``deferred_tools`` session never
        takes them: its guard holds the device names it was launched with, so a device
        added later would be refused and one removed would stay allowed. The table is
        left as launched, before or after the session starts, and the tools arrive with
        the next session."""
        if self._deferred_tools:
            return False
        self._tool_table = dict(tool_table)
        if self._client is None:
            return False
        await self._run_blocking(self._client.set_custom_tools, self._build_host_tools())
        return True

    async def decide_permission(
        self, request_id: str, decision: str, message: str = "", by: Optional[str] = None
    ) -> None:
        """Route a human's decision to the broker. Identical to
        ``SdkSession.decide_permission``/``CodexSession.decide_permission``;
        see either docstring for why ``UnknownRequest`` propagates
        deliberately."""
        if self._broker is None:
            return
        try:
            await self._broker.decide(request_id, decision, message, by=by)
        except UnknownRequest:
            raise
        except Exception as exc:
            sys.stderr.write(
                "warning: permission decision %s was not applied: %r\n" % (request_id, exc)
            )

    async def answer_form(
        self, request_id: str, data: Optional[dict], by: Optional[str] = None
    ) -> None:
        """Route a human's answer to the form ``FormRequest`` announced. ``data`` is
        the submitted values by control name, or ``None`` when the human cancelled.
        ``UnknownRequest`` propagates for a form not awaiting an answer, as
        ``decide_permission``'s does, and ``ValueError`` for data omp cannot take."""
        if self._forms is None:
            raise UnknownRequest("this session asks no forms")
        if data is None:
            await self._forms.cancel(request_id, by=by)
        else:
            await self._forms.answer(request_id, data, by=by)

    async def _send_form_answer(self, request_id: str, data: dict) -> None:
        client = self._client
        if client is None:
            raise RuntimeError("omp is not running")
        await self._run_blocking(client.send_ui_data, request_id, data)

    async def _send_form_cancel(self, request_id: str) -> None:
        client = self._client
        if client is None:
            raise RuntimeError("omp is not running")
        await self._run_blocking(client.cancel_ui_request, request_id)

    def _people_pending(self) -> bool:
        """Whether a permission card or a form is waiting on the human."""
        return bool(
            (self._broker is not None and self._broker.pending_requests())
            or (self._forms is not None and self._forms)
        )

    async def interrupt(self):
        return await self._interrupt(restore=getattr(self, "durable_input_mode", False))

    async def stop_for_revocation(
        self, deadline: float = 3.0, settle: float = 5.0, kill_deadline: float = 3.0
    ) -> bool:
        """Stop the turn in flight because its authority ended, and fail closed.

        Bound to the turn that is in flight when it starts (the caller admits no
        successor until this returns). The abort must be acknowledged within
        ``deadline`` seconds AND the turn must then reach its terminal event
        (``agent_end``) within ``settle`` seconds: an acknowledged abort is only
        an RPC reply, not proof that work stopped. Anything else (the abort
        failing, not answering, or the turn not ending) kills omp's whole process
        group and marks the session unavailable. A turn that already ended needs
        nothing. A request omp has already made to a provider is not recalled.

        Returns whether the turn is known stopped: a clean stop, or a kill that
        verified the whole group gone. ``False`` means the process may still be
        alive (the kill failed, was not confirmed, or could not be scheduled
        within ``kill_deadline``); the session is unavailable either way and
        the caller must not let anything else run on this worker."""
        if not self._running and self._active_input_id is None:
            return True
        turn = self._turn
        acknowledged = False
        try:
            acknowledged = bool(await asyncio.wait_for(self._interrupt(), deadline))
        except Exception:
            acknowledged = False
        if acknowledged:
            loop = asyncio.get_running_loop()
            end = loop.time() + settle
            while loop.time() < end:
                if turn in self._agent_end_turns:
                    return True
                await asyncio.sleep(0.05)
        verified = False
        kill = getattr(self._client, "kill", None)
        if kill is not None:
            try:
                verified = (await _run_in_new_thread(kill, kill_deadline)) is True
            except Exception as exc:
                sys.stderr.write("warning: could not kill the agent process: %r\n" % (exc,))
        self._fail(
            RuntimeError("access ended and the agent did not stop in time; it was shut down"),
            remediation="the agent was shut down because the access it was running under ended; "
            "start the session again",
        )
        return verified

    async def interrupt_for_timeout(self) -> bool:
        """Acknowledge abort or fail closed; the host must still await TurnEnd.

        Unlike the UI's best-effort interrupt, a failed RPC never authorizes
        another headless turn. This does not certify tool/result settlement.
        """
        self._timeout_interrupt_turn = self._turn if self._running else None
        return await self._interrupt()

    async def _interrupt(self, restore=False):
        """Deny every pending permission request before sending `omp`'s own
        ``abort``, not after -- the same ordering ``CodexSession.interrupt``
        uses and for the identical reason: a pending write-class approval or
        a pending ``confirm`` both block `omp_rpc`'s single reader thread
        synchronously (see this module's docstring), and that same thread is
        the only one that can ever deliver ``abort``'s own response. Waiting
        on ``abort`` first would hang until the pending decision resolves on
        its own.
        """
        if self._automation_attempt_id is not None:
            self._automation_interrupted = True
        if self._client is None:
            return False
        self._settle_queued_inputs("turn interrupted before provider submission")
        if self._broker is not None:
            # The agent's own requests: a card the human raised from the page
            # (an upload action) is not this turn's to deny.
            for request in self._broker.pending_requests(agent_only=True):
                try:
                    await self._broker.decide(request.request_id, "deny", "turn interrupted")
                except UnknownRequest:
                    # Already decided or timed out between the snapshot
                    # above and this call; nothing left to unblock.
                    pass
        self._aborted_turn = self._turn
        try:
            result = await asyncio.get_running_loop().run_in_executor(
                self._abort_executor,
                self._client.abort_and_restore_queue if restore else self._client.abort,
            )
        except Exception as exc:
            # Best-effort, like the other two backends: the turn is either
            # already finished or the child is gone, and both surface
            # through the event stream's own failure handling.
            if _process_gone(exc):
                if self._active_input_id is not None:
                    self._emit(InputState(self._active_input_id, self._turn, "uncertain", str(exc)))
                self._fail(exc)
                self._settle_queued_inputs("backend exited before queued input was sent")
                return False
            sys.stderr.write("warning: interrupt failed: %r\n" % (exc,))
            return False
        return result if restore else True

    @property
    def model_profile_status(self):
        """Latest live-profile outcome, or None if this interface was not used."""
        return dict(self._profile_status) if self._profile_status is not None else None

    def queue_model_profile(self, model: str, effort: str) -> dict:
        """Install a turn-admission barrier immediately, without yielding.

        The latest request supersedes pending requests. Pass unresolved values
        to fence the session at the boundary if host resolution failed.
        """
        # Validate at the boundary too: even an invalid saved selection must
        # fence subsequent turns, without disrupting an active one.
        if self._closing or self._status == AGENT_UNAVAILABLE:
            if not self._profile_status or self._profile_status["status"] != "error":
                self._profile_status = {"status": "error", "error": "session is unavailable"}
            return self.model_profile_status
        self._profile_pending = (model, effort)
        self._profile_status = {"status": "pending"}
        self._start_profile_apply()
        return self.model_profile_status

    async def apply_model_profile(self, model: str, effort: str) -> dict:
        """Queue a profile and, if idle, wait for its verified application."""
        result = self.queue_model_profile(model, effort)
        if result["status"] == "error":
            return result
        task = self._profile_task
        if task is not None and not self._running:
            await asyncio.shield(task)
        return self.model_profile_status

    def _start_profile_apply(self) -> None:
        if (
            self._profile_pending is None
            or self._profile_task is not None
            or self._running
            or self._closing
            or self._status != AGENT_READY
            or self._compact_task is not None
        ):
            return
        self._profile_task = asyncio.create_task(self._apply_pending_profile())

    async def _apply_pending_profile(self) -> None:
        try:
            while self._profile_pending is not None and not self._closing:
                model, effort = self._profile_pending
                self._profile_pending = None
                try:
                    if (
                        not isinstance(model, str)
                        or not model.strip()
                        or not isinstance(effort, str)
                        or not effort.strip()
                    ):
                        raise ValueError("model and effort must be concrete non-empty strings")
                    if not self._base_url and ("/" not in model or not all(model.split("/", 1))):
                        raise ValueError("model must be a provider/model reference")
                    provider, model_id = (
                        (_provider_id(), model) if self._base_url else model.split("/", 1)
                    )
                    await self._run_blocking(self._client.set_model, provider, model_id)
                    await self._run_blocking(self._client.set_thinking_level, effort)
                    state = await self._run_blocking(self._client.get_state)
                    actual = getattr(state, "model", None)
                    if (
                        getattr(actual, "provider", None),
                        getattr(actual, "id", None),
                        getattr(state, "thinking_level", None),
                    ) != (provider, model_id, effort):
                        raise RuntimeError("OMP did not confirm the requested model and effort")
                    if self._closing or self._status != AGENT_READY:
                        raise RuntimeError("session closed while applying the model profile")
                    self._model, self._model_role, self._thinking = model, None, effort
                    if self.resolved_runtime:
                        self.resolved_runtime = {
                            key: value
                            for key, value in self.resolved_runtime.items()
                            if key not in ("requested_role", "resolved_role", "role_provenance")
                        }
                    self._record_resolved_runtime(
                        AgentRuntimeResolved(
                            backend="omp",
                            provider=provider,
                            model=model_id,
                            effort=effort,
                            provenance="get_state",
                        )
                    )
                    self._emit(AgentModelChanged(model=model))
                except Exception as exc:
                    self._profile_pending = None
                    self._profile_status = {
                        "status": "error",
                        "error": str(exc) or type(exc).__name__,
                    }
                    self._fail(
                        exc, remediation="model settings could not be confirmed; reopen the session"
                    )
                    return
                if self._profile_pending is None:
                    self._profile_status = {"status": "applied"}
        finally:
            self._profile_task = None
            if (
                self._closing
                and self._profile_status
                and self._profile_status["status"] == "pending"
            ):
                self._profile_status = {
                    "status": "error",
                    "error": "session closed before profile applied",
                }
            if not self._closing:
                await self._send_next_queued()

    async def set_input_model(self, model: str, effort: str) -> None:
        """Apply the profile recorded with an input before its prompt is sent."""
        try:
            provider, model_id = (_provider_id(), model) if self._base_url else model.split("/", 1)
            await self._run_blocking(self._client.set_model, provider, model_id)
            await self._run_blocking(self._client.set_thinking_level, effort)
            state = await self._run_blocking(self._client.get_state)
            actual = getattr(state, "model", None)
            if (
                getattr(actual, "provider", None),
                getattr(actual, "id", None),
                getattr(state, "thinking_level", None),
            ) != (provider, model_id, effort):
                raise RuntimeError("OMP did not confirm the requested model and effort")
        except Exception as exc:
            self._fail(exc)
            raise
        self._model, self._model_role, self._thinking = model, None, effort
        if self.resolved_runtime:
            self.resolved_runtime = {
                key: value
                for key, value in self.resolved_runtime.items()
                if key not in ("requested_role", "resolved_role", "role_provenance")
            }
        self._record_resolved_runtime(
            AgentRuntimeResolved(
                backend="omp",
                provider=provider,
                model=model_id,
                effort=effort,
                provenance="get_state",
            )
        )
        self._emit(AgentModelChanged(model=model))

    async def set_model(self, model: str) -> None:
        """Switch `omp`'s live session model via the RPC `set_model` command.

        ``omp://rpc.md`` documents the wire shape as
        ``{type: "set_model", provider, modelId}``; the installed
        ``omp_rpc`` source (``RpcClient.set_model(self, provider: str,
        model_id: str) -> ModelInfo``, confirmed by reading
        ``omp_rpc/client.py`` directly) is the method this calls through
        ``_run_blocking``, exactly like every other one-shot ``RpcClient``
        call in this file.

        With ``omp_base_url`` configured, ``_provider_id()`` is the same
        custom-provider id this session's own ``models.yml`` registers at
        ``start()``, so a live switch stays scoped to the provider `omp`
        already knows this session by, and ``model`` is the bare model id
        within it. Without ``omp_base_url`` (this session is using
        `omp`'s own already-configured providers directly -- see
        ``start()``), there is no such registered provider to assume, so
        ``model`` is split on the first ``"/"`` into a ``"provider/model"``
        pair, the same form `omp`'s own ``--model`` flag documents (e.g.
        ``"titan/qwen3.8-27b"``). Deliberately no local check of whether the
        split looks sensible (non-empty provider, non-empty model id,
        anything else): ``RpcClient.set_model`` does no client-side
        validation itself either (confirmed by reading ``omp_rpc/client.py``
        -- it just sends the request), so `omp`'s own response is the real
        validation here, exactly like every other RPC call this file makes.
        A malformed reference surfaces as whatever error `omp` itself
        returns, caught by ``ws.py``'s generic per-frame exception handler
        like any other ``set_model`` failure -- there is no case this method
        could reject locally that `omp` would not also reject, so guessing
        at that in advance would only risk being wrong about what `omp`
        actually accepts.
        Reapply even an unchanged request: the launch argument is not a cache
        of the live model, particularly after a native conversation resume.
        """
        provider, model_id = self._model_ref(model)
        try:
            await self._run_blocking(self._client.set_model, provider, model_id)
        except Exception as exc:
            # A rejected/uncertain selection must not admit a later turn on
            # the previous provider as though the operator's switch worked.
            self._fail(exc)
            raise
        self._emit(AgentModelChanged(model=model))

    # -- lifecycle --------------------------------------------------------------

    async def start(self) -> None:
        """Write this run's throwaway agent dir (if ``omp_base_url`` is
        set), launch `omp`, register every listener, switch to the
        conversation to resume (if any) and record the one `omp` is in;
        never raise. See ``SdkSession.start``'s docstring for why: the HTTP
        server starts independently and must keep serving the viewer whatever
        the agent does.
        """
        self._loop = asyncio.get_running_loop()
        refusal = self._configuration_refusal()
        if refusal is not None:
            self._fail(ValueError(refusal))
            return
        self._started_at = time.time()
        # What omp is launched with, for the login command a failure names.
        env: dict = {}
        try:
            if self._base_url:
                # An arbitrary/self-hosted OpenAI-compatible endpoint `omp`
                # does not already know about: synthesize this session's own
                # throwaway custom provider (models.yml) pointing at it.
                model_id = self._model or _DEFAULT_MODEL_ID
                self._temp_agent_dir, api_key_env = _write_agent_dir(
                    self._base_url, self._api_key, model_id, self.session_id
                )
                env = {"PI_CODING_AGENT_DIR": str(self._temp_agent_dir)}
                env.update(api_key_env)
                model_arg = "%s/%s" % (_provider_id(), model_id)
            else:
                # No omp_base_url: `omp`'s own provider registry and
                # credentials, from the profile ``agent_dir`` names or, with
                # none, the human's own (no PI_CODING_AGENT_DIR override).
                # A model-role alias is resolved by OMP's own CLI against
                # that profile's model-role settings, not by this client.
                env = {}
                if self._profile_dir is not None:
                    env["PI_CODING_AGENT_DIR"] = self._profile_dir
                model_arg = "@%s" % self._model_role if self._model_role else self._model
                # `RpcClient.start()` merges `env` onto `os.environ`.
            # omp 19 turns auto-QA on by default: a top-level ``report_issue`` tool that pushes
            # reports to a remote endpoint. A managed session offers only the tools it names.
            env["PI_AUTO_QA"] = "0"
            if self._config_rel is not None:
                env["PI_CONFIG_DIR"] = self._config_rel
            if self._cache_retention is not None:
                env["PI_CACHE_RETENTION"] = self._cache_retention
            if self._deferred_tools:
                env["ANNEALAGE_XD_DEVICES"] = json.dumps(
                    sorted(_omp_name(name) for name in self._tool_table)
                )
            # omp's logs directory is decided by what it is launched with.
            self._omp_logs_dir = logfiles.omp_logs_dir(
                self._config_rel, env.get("PI_CODING_AGENT_DIR")
            )
            client_kwargs = {}
            instructions = "\n\n".join(
                p
                for p in (
                    self._instructions,
                    _renamed_tools_note(self._tool_table),
                    XD_REPLACE_NOTE
                    if self._deferred_tools and self._instructions_mode == "replace"
                    else None,
                )
                if p
            )
            system_args = ()
            if instructions and self._instructions_mode == "replace":
                # A file, not argv: the text can run to hundreds of KiB, past one
                # argument's kernel limit, and argv is readable by other users.
                # omp reads a one-line value that names a file as that file.
                self._system_prompt_dir = Path(tempfile.mkdtemp(prefix="annealage-system-"))
                prompt_file = self._system_prompt_dir / "system.md"
                fd = os.open(prompt_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(instructions)
                system_args = ("--system-prompt", str(prompt_file))
            elif instructions:
                client_kwargs["append_system_prompt"] = instructions
            settings = {key: dict(value) for key, value in _BASE_SETTINGS.items()}
            if getattr(self, "durable_input_mode", False):
                settings["steeringMode"] = "all"
                settings["interruptMode"] = "immediate"
            settings["compaction"] = dict(_COMPACTION_SETTINGS)
            if self._compaction_threshold_tokens:
                settings["compaction"].update(
                    thresholdTokens=self._compaction_threshold_tokens,
                    modelThresholdsEnabled=False,
                )
            if self._deferred_tools:
                for key, value in _XD_SETTINGS.items():
                    settings.setdefault(key, {}).update(value)
            self._overlay_dir = Path(tempfile.mkdtemp(prefix="annealage-omp-"))
            # omp's own working directory, private and empty of project config (omp_cwd).
            omp_cwd, ephemeral = _omp_cwd(
                self._session_dir, keep_out_of=(self.cwd, *(p for p in (self._session_dir,) if p))
            )
            self._omp_cwd = str(omp_cwd)
            self._omp_cwd_ephemeral = omp_cwd if ephemeral else None
            overlay = self._overlay_dir / "settings.yml"
            fd = os.open(overlay, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(settings, handle)
            overlay_args = ("--config", str(overlay))
            if self._deferred_tools:
                overlay_args += ("-e", str(XD_GUARD))
            if self._session_dir is not None:
                self._session_dir.mkdir(parents=True, exist_ok=True)
                client_kwargs["session_dir"] = str(self._session_dir)
            else:
                client_kwargs["no_session"] = True
            if self._request_timeout is not None:
                client_kwargs["request_timeout"] = self._request_timeout
            if self._provider_session_id is not None:
                client_kwargs["provider_session_id"] = self._provider_session_id
            self._client = self._client_factory(
                **client_kwargs,
                executable=self._binary or "omp",
                model=model_arg,
                cwd=self._omp_cwd,
                env=env,
                # Every built-in tool disabled unless the caller named some
                # (``builtin_tools``, headless only): the model's only
                # capabilities are then the host tools registered below. Extension discovery
                # disabled too: without it, a project-local .omp/.pi
                # extension in `cwd` would load as trusted code and could
                # register its own native tools, entirely outside this
                # file's own host_tool_call broker gate. See this module's
                # docstring on the permission design this makes possible.
                tools=_XD_TRANSPORT_TOOLS
                if self._deferred_tools
                else (*self._builtin_tools, "ask")
                if self._ask_forms
                else self._builtin_tools,
                custom_tools=self._build_host_tools(),
                extra_args=(
                    "--auto-approve",
                    *(("--mode", "rpc-ui") if self._ask_forms else ()),
                    "--no-extensions",
                    *overlay_args,
                    *system_args,
                    *(("--thinking", self._thinking) if self._thinking else ()),
                ),
            )
            self._stderr_client = self._client
            self._register_listeners()
            await self._run_blocking(self._client.start)
            self._omp_pid = _process_id(self._client)
            if self._deferred_tools:
                await self._run_blocking(self._confirm_xd_launch)
            if self._forms is not None:
                await self._run_blocking(self._confirm_ask_forms)
        except Exception as exc:
            # Before the stop below: omp itself has already gone, and its log
            # was last written before this (backend_logs's window).
            self._start_failed_at = time.time()
            # start() may already have spawned the subprocess and its
            # reader/stderr threads by the time a later step raises;
            # dropping the only reference without stopping it first would
            # leak both for the life of this still-serving process. Same
            # try/except/warn pattern SdkSession/CodexSession use in start().
            if self._client is not None:
                try:
                    await self._run_blocking(self._client.stop)
                except Exception as close_exc:
                    sys.stderr.write(
                        "warning: agent client did not close cleanly: %r\n" % (close_exc,)
                    )
                self._client = None
            self._discard_agent_dir()
            self._fail(exc, remediation=self._no_login_remediation(exc, env))
            return
        resumed = False
        selected_model = None
        if self._resume:
            try:
                if self._model_role is not None or (
                    self._model and not self._base_url and "/" not in self._model
                ):
                    # Resolve aliases and bare model IDs through OMP, before
                    # switch_session restores the saved model. Never send a
                    # CLI alias as an RPC model id.
                    launch_state = await self._run_blocking(self._client.get_state)
                    launch_model = getattr(launch_state, "model", None)
                    provider = _nonempty_string(getattr(launch_model, "provider", None))
                    model_id = _nonempty_string(getattr(launch_model, "id", None))
                    if provider is None or model_id is None:
                        raise RuntimeError("OMP did not resolve the requested model selection")
                    selected_model = (provider, model_id)
                elif self._model is not None:
                    if self._base_url:
                        selected_model = (_provider_id(), self._model)
                    else:
                        provider, _, model_id = self._model.partition("/")
                        selected_model = (provider, model_id)
                resumed = await self._switch_to(self._resume, selected_model)
                if resumed:
                    # Native resume restores model AND thinking from history,
                    # overriding CLI flags. Explicit operator choices win only
                    # after that switch, on the same native conversation.
                    if selected_model is not None:
                        await self._run_blocking(self._client.set_model, *selected_model)
                    if self._thinking is not None:
                        await self._run_blocking(self._client.set_thinking_level, self._thinking)
            except Exception as exc:
                self._fail(exc)
                return
        state = None
        try:
            state = await self._run_blocking(self._client.get_state)
            if self._strict_resume and (
                not state.session_file
                or not await self._run_blocking(os.path.samefile, state.session_file, self._resume)
            ):
                raise RuntimeError("OMP did not retain the requested conversation file")
            if self.expected_native_session_id is not None:
                if not self._strict_resume or not self._resume:
                    raise RuntimeError("a bound native identity requires strict resume")
                snapshot = await self._run_blocking(capture_native_snapshot, state.session_file)
                if (
                    state.session_id != self.expected_native_session_id
                    or snapshot.session_id != self.expected_native_session_id
                ):
                    raise RuntimeError("OMP resumed a different native conversation")
            self._remember_sdk_session(state.session_id)
            model = getattr(state, "model", None)
            actual_provider = _nonempty_string(getattr(model, "provider", None))
            actual_model = _nonempty_string(getattr(model, "id", None))
            if resumed:
                if selected_model is not None and selected_model != (actual_provider, actual_model):
                    raise RuntimeError("OMP did not apply the requested model after resume")
                if (
                    self._thinking is not None
                    and getattr(state, "thinking_level", None) != self._thinking
                ):
                    raise RuntimeError(
                        "OMP did not apply the requested thinking level after resume"
                    )
            role_resolved = self._model_role is not None and (
                actual_provider is not None or actual_model is not None
            )
            runtime = AgentRuntimeResolved(
                backend="omp",
                provider=actual_provider,
                model=actual_model,
                effort=_nonempty_string(getattr(state, "thinking_level", None)),
                provenance="get_state",
                requested_role=self._model_role,
                resolved_role=self._model_role if role_resolved else None,
                role_provenance=("omp_cli_model_role_alias" if role_resolved else None),
            )
            if (
                runtime.provider is not None
                or runtime.model is not None
                or runtime.effort is not None
            ):
                self._record_resolved_runtime(runtime)
            self._remember_session_file(state.session_file)
        except Exception as exc:
            if (
                self._strict_resume
                or self.expected_native_session_id is not None
                or (resumed and (selected_model is not None or self._thinking is not None))
            ):
                self._fail(exc)
                return
            # A session that cannot read this still works; what it costs is
            # the hello frame's session id and a later -c resuming it.
            sys.stderr.write("warning: could not read the omp session state: %r\n" % (exc,))
        self._usage = await self._read_usage()
        # A resumed event-log snapshot may predate a compaction; replace it
        # even when the backend cannot recover figures. A fresh, unused
        # session still emits no startup usage.
        if self._resume or (self._usage is not None and any(self._usage.values())):
            await self._emit_usage(self._usage, state)
        self._set_status(AGENT_READY)
        # A fresh session has no idle turn to report. Hosts provide their own epoch.
        if self._external_idle or self._context_tokens is not None:
            self._arm_idle_compaction()
        if (
            self._compaction_summary_model
            and self._context_tokens is not None
            and self._context_tokens >= self._idle_compact_tokens
        ):
            self._compact_task = asyncio.ensure_future(self._run_idle_compaction(startup=True))
        self._start_profile_apply()
        # After READY, and not waited for: the list only feeds suggestions,
        # so a slow listing holds up neither the start nor what is sent once
        # the session is ready.
        self._models_task = asyncio.ensure_future(self._emit_available_models())
        self._watch_task = asyncio.ensure_future(self._watch_child())

    async def _emit_available_models(self) -> None:
        """Publish ``get_available_models`` as the strings ``set_model``
        takes: ``provider/model``, or the bare model id of this run's own
        provider when ``omp_base_url`` pins one.

        Asked on ``self._models_executor``, beside the calls on
        ``self._executor`` rather than queued ahead of them: ``RpcClient``
        sends each request under its own id and its one reader thread hands
        each response to the request with that id, so a second thread's
        request waits on nothing but its own answer. A listing that fails, or
        has not answered within ``_MODEL_LIST_TIMEOUT``, costs only the
        field's suggestions, so it is dropped without a word; a thread still
        waiting on one is released when close() stops the client
        (``RpcClient.stop`` fails every pending request), and close() does
        not wait for it. A session closed meanwhile publishes nothing."""
        loop = asyncio.get_running_loop()
        try:
            infos = await asyncio.wait_for(
                loop.run_in_executor(self._models_executor, self._client.get_available_models),
                _MODEL_LIST_TIMEOUT,
            )
        except Exception:
            return
        if self._closing:
            return
        if self._base_url:
            models = [info.id for info in infos if info.provider == _provider_id()]
        else:
            models = ["%s/%s" % (info.provider, info.id) for info in infos]
        if models:
            self._emit(AgentModelsAvailable(models=models))

    def _confirm_ask_forms(self) -> None:
        """Stop drawing forms when omp's ``ask`` takes none.

        An omp from before ``form`` requests accepts ``--mode rpc-ui`` and offers an ``ask``
        that takes ``questions``, not ``html``, and sends its own ``ask`` UI request instead
        of ``form``. The version number is no guide (a fork carries forms below 19.6.0), so
        ``get_state`` is asked for the tool's schema. Without ``html`` in it the start fails:
        omp was launched with ``ask`` enabled, and a cancelled ``ask`` aborts the whole turn,
        so running on would give the model a tool that ends its turn whenever it is used.
        """
        state = self._client.request_raw("get_state")
        offered = state.get("dumpTools") if isinstance(state, dict) else None
        if not isinstance(offered, list):
            return
        for tool in offered:
            if not isinstance(tool, dict) or tool.get("name") != "ask":
                continue
            parameters = tool.get("parameters")
            properties = parameters.get("properties") if isinstance(parameters, dict) else None
            if isinstance(properties, dict) and "html" in properties:
                return
        raise RuntimeError(
            "this omp's ask tool does not take forms; omp %s or later is required" % MIN_FORMS_OMP
        )

    def _confirm_xd_launch(self) -> None:
        """Refuse to go on unless omp started the way ``deferred_tools`` needs.

        Two things can leave ``bash`` open or the tools top-level without a word, and
        both are checked here, before any prompt reaches the model.

        omp skips an ``-e`` extension that is missing, does not parse or throws while
        loading, and starts without it, which here would leave ``bash`` open to the
        filesystem and the network. The guard's factory ends by registering
        the ``annealage-xd-guard`` command, so its absence from
        ``get_available_commands`` means the handlers never ran either. The name alone
        proves nothing: a ``.omp/commands/annealage-xd-guard.md`` in the working
        directory is listed under the same name even with ``--no-extensions``, so the
        entry must also say it comes from an extension (``source``), which a command
        file reports as ``file``. Only ``-e`` loads an extension here.

        The ``--config`` overlay outranks every settings file, but a setting is only
        read, never confirmed, by omp. ``get_state`` reports the tools the model is
        offered: with ``tools.commands`` on the only top-level tool is ``bash``, and
        with it off, or with a tool name the shell cannot run as a command, the host
        tools are top-level tools as well. That structured list is the one thing
        checked. ``tools.commandDocs`` is forced to ``catalog`` by the overlay but not
        attested: it only chooses whether omp's own prompt inlines command schemas (a
        cost, not a reach), a replaced prompt carries no command text at all, and the
        prompt is text the caller's own instructions can imitate, so reading it back
        would prove nothing.
        """
        reply = self._client.request_raw("get_available_commands")
        commands = reply.get("commands") if isinstance(reply, dict) else None
        loaded = any(
            isinstance(c, dict)
            and c.get("name") == XD_GUARD_COMMAND
            and c.get("source") == "extension"
            for c in (commands or ())
        )
        if not loaded:
            raise RuntimeError(
                "omp did not load the xd guard extension (%s), so bash "
                "would be unrestricted; refusing to run" % (XD_GUARD,)
            )
        state = self._client.request_raw("get_state")
        offered = state.get("dumpTools") if isinstance(state, dict) else None
        offered_names = (
            {t.get("name") for t in offered if isinstance(t, dict)}
            if isinstance(offered, list)
            else None
        )
        if offered_names != set(_XD_TRANSPORT_TOOLS):
            raise RuntimeError(
                "omp offers %s as top-level tools, not just bash, so the tools are "
                "not mounted as bash commands (tools.commands); refusing to run"
                % (
                    sorted(offered_names, key=str)
                    if offered_names is not None
                    else "an unreadable set",
                )
            )

    def _configuration_refusal(self) -> Optional[str]:
        """Why this session's configuration cannot start, or None."""
        if self._ask_forms:
            if self._deferred_tools:
                return (
                    "ask_forms cannot be combined with deferred_tools: the guard allows "
                    "no top-level tool beyond bash"
                )
        if self._deferred_tools:
            if self._builtin_tools:
                return (
                    "deferred_tools cannot be combined with builtin_tools: the guard "
                    "allows no top-level tool beyond bash"
                )
            seen = {}
            for name in self._tool_table:
                device = _omp_name(name)
                if not _XD_DEVICE_NAME.fullmatch(device):
                    return (
                        "tool %r cannot be a bash command: omp mounts only names that start with a letter "
                        "or underscore and have letters, digits, underscore, dot or hyphen after"
                        % (name,)
                    )
                if device.lower() in _XD_RESERVED_DEVICES:
                    return (
                        "tool %r cannot be a bash command: omp answers %s itself, ahead "
                        "of any tool the host registered" % (name, device)
                    )
                if seen.setdefault(device.lower(), name) != name:
                    return "tools %r and %r are both the command %s once omp names them" % (
                        seen[device.lower()],
                        name,
                        device,
                    )
        if self._api_key and not self._base_url:
            return (
                "omp_api_key is set without omp_base_url; omp_api_key only "
                "applies to an arbitrary omp_base_url endpoint, since a provider "
                "omp already knows about carries its own credentials"
            )
        if self._base_url and self._profile_dir is not None:
            return (
                "omp_base_url and an omp agent directory are both set, and both "
                "would own omp's PI_CODING_AGENT_DIR; name the endpoint in the agent "
                "directory's own models.yml instead"
            )
        if self._binary is not None and not os.path.isabs(self._binary):
            return (
                "the omp binary must be an absolute path, not %r, which would be "
                "looked for relative to the served directory" % self._binary
            )
        if self._config_dir is not None:
            home = os.path.realpath(os.path.expanduser("~"))
            target = os.path.realpath(os.path.join(home, self._config_dir))
            rel = os.path.relpath(target, home)
            if rel == "." or rel == ".." or rel.startswith(".." + os.sep):
                return (
                    "the omp config directory must be inside %s (omp joins "
                    "PI_CONFIG_DIR to $HOME), not %r" % (home, self._config_dir)
                )
            self._config_rel = rel
        return None

    async def _switch_to(self, session_file: str, model: Optional[tuple] = None) -> bool:
        """Resume the conversation in ``session_file``; a conversation that
        cannot be resumed is reported (``SessionReset``) and this one goes on
        as a new conversation. A file that does not exist is nothing to
        resume rather than a failure: `omp` names the file at start but
        writes it with the first message, so a session that never had one
        leaves no file behind. Return whether the native switch succeeded."""
        if not await self._run_blocking(os.path.isfile, session_file):
            if self._strict_resume:
                raise RuntimeError("the requested OMP conversation file does not exist")
            return False
        reason = None
        migration = None
        try:
            # omp resumes a conversation only from the directory it was recorded in.
            migration = await self._run_blocking(relocate_session_file, session_file, self._omp_cwd)
        except (SessionFileError, OSError) as exc:
            reason = "its file cannot be moved to omp's working directory (%s)" % exc
        if reason is None:
            try:
                # An explicit model replaces the saved one; without it omp refuses a
                # conversation whose saved model this profile cannot use.
                kwargs = {"provider": model[0], "model_id": model[1]} if model else {}
                result = await self._run_blocking(
                    self._client.switch_session, session_path=session_file, **kwargs
                )
                if getattr(result, "cancelled", False):
                    reason = "omp cancelled the switch to %s" % session_file
            except Exception as exc:
                reason = "omp could not open %s (%s)" % (session_file, exc)
            if reason is not None and migration is not None:
                # The conversation goes back as it was; the backup stays either way.
                try:
                    await self._run_blocking(rollback, migration)
                except Exception as exc:
                    reason += "; and putting the file back failed (%s), the original is %s" % (
                        exc,
                        migration.backup,
                    )
        if reason is not None:
            if self._strict_resume:
                raise RuntimeError(reason)
            self._start_usage_epoch()
            self._emit(
                SessionReset(
                    reason="asked to resume the previous omp conversation, but %s; "
                    "this is a new conversation" % reason
                )
            )
            return False
        return True

    def _start_usage_epoch(self, conversation_id: Optional[str] = None) -> None:
        self._usage_epoch += 1
        self._conversation_id = str(conversation_id or uuid.uuid4().hex)
        self._usage = None
        self._incomplete_usage_epoch = False
        self._request_count = (None, 0)

    def checkpoint_ready(self, *, terminal=False) -> bool:
        """Whether all local OMP work and callbacks have settled."""
        client = self._client
        pending = (
            self._compact_task,
            self._profile_task,
            self._models_task,
            self._turn_settle_task,
        )
        return bool(
            client is not None
            and (
                self.session_file
                or (
                    terminal
                    and self._resume is None
                    and self._turn == 0
                    and self._next_input_turn == 0
                )
            )
            and not self._closing
            and not self._running
            and not self._input_queue
            and self._profile_pending is None
            and self._automation_attempt_id is None
            and not any(task is not None and not task.done() for task in pending)
            and not self._people_pending()
            and not getattr(client, "_pending_host_tool_calls", {})
            and not getattr(client, "_pending_host_uri_requests", {})
        )

    async def checkpoint_close(self, timeout: float = 5.0, *, terminal=False) -> bool:
        """Close a genuinely idle backend only after a clean, drained exit.

        A timeout or unverified exit is not a checkpoint and leaves the caller
        responsible for fencing the worker. No forced termination counts as a
        successfully flushed conversation.

        Hosted mode trusts the fenced worker executing this method; this is
        not an attestation against malicious code in that worker. Its caller
        must settle the durable feed and bind the snapshot to the server's
        source, cursor and outstanding actions before claiming resumability.
        """
        if not self.checkpoint_ready(terminal=terminal):
            return False
        client = self._client
        stop = getattr(client, "checkpoint_stop", None)
        if stop is None:
            return False
        native_path = None
        native_id = None
        self.checkpoint_snapshot = None
        if self.checkpoint_capture_native:
            try:
                state = await asyncio.wait_for(self._run_blocking(client.get_state), timeout)
                native_path = getattr(state, "session_file", None)
                native_id = getattr(state, "session_id", None)
                if (
                    not native_path
                    or not native_id
                    or getattr(state, "is_streaming", False)
                    or getattr(state, "is_compacting", False)
                    or not self.checkpoint_ready(terminal=terminal)
                ):
                    return False
            except (Exception, asyncio.CancelledError):
                return False
        self._closing = True
        self._cancel_idle_compaction()
        if self._watch_task is not None:
            self._watch_task.cancel()
        try:
            clean = await asyncio.wait_for(asyncio.to_thread(stop, timeout), timeout + 1.0)
        except (Exception, asyncio.CancelledError):
            return False
        if not clean:
            return False
        # Reader threads have finished; process their already-scheduled callbacks.
        await asyncio.sleep(0)
        if (
            getattr(client, "_pending_host_tool_calls", {})
            or getattr(client, "_pending_host_uri_requests", {})
            or self._running
            or self._input_queue
            or self._pending_tool_names
            or self._profile_pending is not None
            or self._automation_attempt_id is not None
            or any(
                task is not None and not task.done()
                for task in (self._compact_task, self._profile_task, self._turn_settle_task)
            )
            or self._people_pending()
        ):
            return False
        snapshot = None
        try:
            if self.checkpoint_capture_native:
                snapshot = await asyncio.wait_for(
                    asyncio.to_thread(capture_native_snapshot, native_path, durable=True), timeout
                )
                if snapshot.session_id != native_id:
                    return False
            elif self.session_file:

                def sync_conversation():
                    with open(self.session_file, "rb") as conversation:
                        os.fsync(conversation.fileno())

                await asyncio.wait_for(asyncio.to_thread(sync_conversation), timeout)
        except (Exception, asyncio.CancelledError):
            return False
        if self._broker is not None:
            self._broker.shutdown()
        if self._forms is not None:
            self._forms.shutdown()
        self._client = None
        observability.untrack_session(self)
        observability.session_stopped()
        self._executor.shutdown(wait=False)
        self._models_executor.shutdown(wait=False)
        self._compact_executor.shutdown(wait=False)
        self._abort_executor.shutdown(wait=False)
        self._discard_agent_dir()
        self._set_status(AGENT_UNAVAILABLE)
        self.checkpoint_snapshot = snapshot
        return True

    async def close(self) -> None:
        self._closing = True
        self._cancel_idle_compaction()
        if self._compact_task is not None:
            self._compact_task.cancel()
        if self._profile_status and self._profile_status["status"] == "pending":
            self._profile_status = {
                "status": "error",
                "error": "session closed before profile applied",
            }
            self._profile_pending = None
        if self._models_task is not None:
            self._models_task.cancel()
        if self._watch_task is not None:
            self._watch_task.cancel()
        if self._broker is not None:
            # Before the client goes, while there is still a socket to carry
            # the denial event and while the RPC it belongs to can still get
            # a result: see SdkSession.close's identical ordering.
            self._broker.shutdown()
        if self._forms is not None:
            self._forms.shutdown()
        if self._client is not None:
            try:
                await self._run_blocking(self._client.stop)
            except Exception as exc:
                sys.stderr.write("warning: agent client did not close cleanly: %r\n" % (exc,))
        self._client = None
        observability.untrack_session(self)
        observability.session_stopped()
        self._executor.shutdown(wait=True)
        # Not waited for: a listing omp never answered holds its thread until
        # the stop above fails it, and nothing needs that answer now.
        self._models_executor.shutdown(wait=False)
        self._compact_executor.shutdown(wait=False)
        self._abort_executor.shutdown(wait=False)
        self._discard_agent_dir()
        self._set_status(AGENT_UNAVAILABLE)

    async def kill(self) -> None:
        """Stop `omp`'s process now, off the session's worker thread.

        ``close`` stops the client on that one worker, behind whatever
        blocking call it is running, which for a ``start`` still waiting on
        omp's ready signal is up to ``RpcClient``'s startup timeout. A caller
        giving up on a session (``headless.run_prompt``'s timeout) calls this
        first: ending the process fails the blocked call, so ``close`` then
        has nothing left to wait for. Safe to call at any point, and before
        ``close``, which still runs as usual."""
        client = self._client
        if client is None:
            return
        try:
            await asyncio.get_running_loop().run_in_executor(None, client.stop)
        except Exception as exc:
            sys.stderr.write("warning: could not stop the omp process: %r\n" % (exc,))

    @property
    def process_id(self) -> Optional[int]:
        """The pid of the `omp` child, once it has started."""
        return self._omp_pid

    async def _watch_child(self) -> None:
        """Notice `omp` dying under a session that still says ready.

        `omp` can exit on its own (it has written ``session_exit`` and gone
        mid-turn); nothing in the RPC client reports that to a session with no
        request in flight, so without this the session stays ready, a turn
        stays running and later input queues behind it forever. On an
        unexpected exit this ends the session the way any backend failure
        does (``_fail``: unavailable, the running turn ended ``backend_exited``,
        queued inputs rejected) after saying why it closed."""
        while not self._closing:
            await asyncio.sleep(_CHILD_POLL_INTERVAL)
            client = self._client
            if self._closing or client is None or self._status == AGENT_UNAVAILABLE:
                return
            code = _exit_code(client)
            if code is None:
                continue
            detail = "omp exited with status %d" % code
            self._emit(AgentClosed(reason=CLOSE_CHILD_EXITED, detail=detail))
            self._fail(
                RuntimeError(detail),
                remediation="omp exited unexpectedly; send a message to start it again",
            )
            return

    def _discard_agent_dir(self) -> None:
        if self._temp_agent_dir is not None:
            shutil.rmtree(self._temp_agent_dir, ignore_errors=True)
            self._temp_agent_dir = None
        if self._system_prompt_dir is not None:
            shutil.rmtree(self._system_prompt_dir, ignore_errors=True)
            self._system_prompt_dir = None
        if self._overlay_dir is not None:
            shutil.rmtree(self._overlay_dir, ignore_errors=True)
            self._overlay_dir = None
        if self._omp_cwd_ephemeral is not None:
            # Only the throwaway directory this session made; a kept one is never removed.
            shutil.rmtree(self._omp_cwd_ephemeral, ignore_errors=True)
            self._omp_cwd_ephemeral = None

    # -- host tools -------------------------------------------------------------

    def _build_host_tools(self) -> tuple:
        """``omp_rpc.HostTool`` instances for every ``tool_table()`` entry,
        for ``RpcClient(custom_tools=...)``, which registers them via
        ``set_host_tools`` itself once ``start()`` succeeds. A tool named like
        one of `omp`'s own is registered under ``_omp_name`` (see there); the
        broker is still asked under the product's name for it.
        """
        return tuple(
            host_tool(
                name=_omp_name(name),
                description=spec.description,
                parameters=spec.schema,
                execute=self._make_execute(name, spec),
            )
            for name, spec in self._tool_table.items()
        )

    def _make_execute(self, name: str, spec):
        """The synchronous ``execute`` callback one host tool runs on its own
        per-call daemon thread (``omp_rpc``'s ``_handle_host_tool_call``
        spawns one per call, never the shared reader thread -- see this
        module's docstring).

        Write-class tools call ``broker.ask`` first and raise on a denial;
        raising, rather than returning an ``is_error`` result, is what makes
        ``omp_rpc`` set ``isError: true`` on the wire (its own
        ``_handle_host_tool_call`` only does that for an exception, not for
        a returned dict that happens to carry its own error marker) -- the
        same "a refusal must not read as a successful call" invariant
        ``tools/__init__.py``'s ``fail()`` documents for the Claude backend.
        ``tool_table()``'s own handler already never raises (it is `_wrap`'s
        job to turn every failure into ``{"content": [...], "is_error":
        True}``), so this is the one place that boundary gets translated
        into the wire's own error signal for this backend.
        """
        write = spec.write
        handler = spec.handler

        def execute(params, context):
            generation_source = getattr(self, "hosted_tool_generation", None)
            generation = generation_source() if generation_source is not None else None
            if generation_source is not None and generation is None:
                raise RuntimeError("hosted worker has no active tool authority")
            tool_call_id = getattr(context, "tool_call_id", None)

            async def run():
                if generation is not None:
                    hosted_authority.BRIDGE_GENERATION.set(generation)
                # Seen by end_turn_after_tool if this tool's handler asks to
                # end the turn: the task running this coroutine carries it.
                _TOOL_CALL_ID.set(tool_call_id)
                if write and self._broker is not None:
                    try:
                        decision = await self._broker.ask(name, dict(params), None)
                    except asyncio.CancelledError:
                        record = getattr(handler, "_annealage_record_refusal", None)
                        if record is not None:
                            record(params, "cancelled")
                        raise
                    except BaseException:
                        record = getattr(handler, "_annealage_record_refusal", None)
                        if record is not None:
                            record(params, "incomplete")
                        raise
                    if not decision.allow:
                        record = getattr(handler, "_annealage_record_refusal", None)
                        if record is not None:
                            record(
                                params,
                                "rejected",
                                {
                                    "isError": True,
                                    "content": [{"type": "text", "text": decision.message}],
                                },
                            )
                        raise RuntimeError(decision.message)
                return await handler(dict(params))

            captured = self._automation_context
            if self._automation_attempt_id is not None and captured is None:
                raise RuntimeError("automated callback has no captured authority scope")
            future = (
                captured.copy().run(asyncio.run_coroutine_threadsafe, run(), self._loop)
                if captured is not None
                else asyncio.run_coroutine_threadsafe(run(), self._loop)
            )
            result = future.result()
            if result.get("is_error"):
                raise RuntimeError(_content_to_text(result.get("content")))
            return {"content": result.get("content") or [], "details": {}}

        return execute

    # -- event wiring -------------------------------------------------------------

    def _register_listeners(self) -> None:
        client = self._client
        client.on_message_update(self._on_message_update)
        client.on_message_end(self._on_message_end)
        client.on_tool_execution_start(self._on_tool_execution_start)
        client.on_tool_execution_end(self._on_tool_execution_end)
        client.on_agent_end(self._on_agent_end)
        client.on_auto_retry_start(self._on_auto_retry_start)
        client.on_auto_retry_end(self._on_auto_retry_end)
        client.on_auto_compaction_start(self._on_auto_compaction_start)
        client.on_auto_compaction_end(self._on_auto_compaction_end)
        client.on_unknown_notification(self._on_unknown_notification)
        client.on_ui_request(self._on_ui_request)
        client.on_protocol_error(self._on_protocol_error)

    def _on_auto_compaction_start(self, event) -> None:
        self._loop.call_soon_threadsafe(self._invalidate_context)

    def _on_auto_compaction_end(self, event) -> None:
        self._loop.call_soon_threadsafe(self._report_auto_compaction, event)

    def _report_auto_compaction(self, event) -> None:
        """Report how an omp-initiated compaction (threshold, overflow, incomplete) ended.

        Idle compaction goes through ``compact`` and omp announces it as a manual compaction, so
        nothing here repeats ``_run_idle_compaction``'s outcome; a pass seen while that task runs is
        left to it. Only a committed summary is ``completed``, and a no-op that changed nothing
        reports nothing. The context figure stays unknown until the next turn reads it again."""
        if self._closing or self._compact_task is not None:
            return
        tokens = self._context_tokens
        if getattr(event, "aborted", False):
            self._emit(Compaction("skipped", "Automatic compaction cancelled", tokens))
        elif getattr(event, "error_message", None):
            self._emit(Compaction("failed", "Automatic compaction failed", tokens))
            sys.stderr.write("warning: automatic compaction failed: %s\n" % (event.error_message,))
        elif getattr(event, "skipped", None):
            self._emit(Compaction("skipped", "Automatic compaction skipped", tokens))
        elif getattr(event, "result", None) is not None:
            if tokens is not None:
                self._invalidate_context()
            self._emit(Compaction("completed", "Automatic compaction completed", None))

    def _on_message_end(self, event) -> None:
        """Runs on omp_rpc's reader thread and emits each assistant request
        through the standard event publisher, with an optional sink."""
        message = event.message
        if not isinstance(message, dict) or message.get("role") != "assistant":
            return
        turn = self._turn
        counted_turn, counted = self._request_count
        request_n = counted + 1 if counted_turn == turn else 1
        self._request_count = (turn, request_n)
        usage = message.get("usage")
        usage = usage if isinstance(usage, dict) else {}
        counts = [
            _token_count(usage.get(key)) for key in ("input", "output", "cacheRead", "cacheWrite")
        ]
        # OMP initialises absent streaming usage to zero. A real request
        # cannot be distinguished from that sentinel when every count is zero.
        unknown_usage = not any(count is not None and count > 0 for count in counts)
        if unknown_usage:
            usage = {}
        cost = usage.get("cost")
        response_id = message.get("responseId")
        self._assistant_stop = (turn, _nonempty_string(message.get("stopReason")))
        report = hosted_state.usage_event(
            session_id=self.session_id,
            turn_index=turn,
            request_n=request_n,
            backend="omp",
            model=_nonempty_string(message.get("model")),
            provider=_nonempty_string(message.get("provider")),
            provider_request_id=response_id
            if isinstance(response_id, str) and response_id
            else None,
            tokens={
                "input": _token_count(usage.get("input")),
                "output": _token_count(usage.get("output")),
                "cache_read": _token_count(usage.get("cacheRead")),
                "cache_write": _token_count(usage.get("cacheWrite")),
                "reasoning": None,
            },
            cost_usd=cost.get("total") if isinstance(cost, dict) else None,
            conversation_id=self._conversation_id,
            usage_epoch=self._usage_epoch,
        )
        actual_model = _nonempty_string(message.get("model"))
        actual_provider = _nonempty_string(message.get("provider"))
        if actual_model is not None or actual_provider is not None:
            self._loop.call_soon_threadsafe(
                self._record_resolved_runtime,
                AgentRuntimeResolved(
                    backend="omp",
                    provider=actual_provider,
                    model=actual_model,
                    effort=None,
                    provenance="assistant_message",
                    requested_role=self._model_role,
                    resolved_role=self._model_role,
                    role_provenance=(
                        "omp_cli_model_role_alias" if self._model_role is not None else None
                    ),
                ),
            )
        self._loop.call_soon_threadsafe(self._emit_request_usage, report, turn, unknown_usage)
        error = _nonempty_string(message.get("errorMessage"))
        if error is None:
            self._loop.call_soon_threadsafe(self._retry_settled, "recovered")
        if error is not None:
            aborted = message.get("stopReason") == "aborted"
            self._loop.call_soon_threadsafe(
                self._emit if aborted else self._hold_error,
                AgentError(
                    stderr=error,
                    turn=turn if self._running else None,
                    **_error_view(error, aborted=aborted),
                    interruption_reason=(
                        "host_timeout_abort"
                        if aborted and self._timeout_interrupt_turn == turn
                        else None
                    ),
                ),
            )

    def _hold_error(self, error: AgentError) -> None:
        """Keep a failed request's error until omp has said whether it retries.

        omp retries a transient failure (a stalled stream, a 429, a 5xx) on its
        own, announcing ``auto_retry_start`` after the failed message, and the
        turn then carries on and can finish well. Such an error is not the
        turn's error, so it is not published until the turn is known to have
        ended with it: at ``TurnEnd`` or the close of the session, or when omp
        reports the retries exhausted (``_on_auto_retry_end``). An announced
        retry drops what is held (``_on_auto_retry_start``): everything held
        belongs to the attempt that failed, since the next attempt starts only
        after the announcement.
        """
        self._held_errors.append(error)

    def _flush_held_errors(self) -> None:
        held, self._held_errors = self._held_errors, []
        for error in held:
            self._emit(error)

    def _on_auto_retry_start(self, event) -> None:
        """Reader thread. omp is retrying the failed request: its error is
        not the turn's."""
        self._loop.call_soon_threadsafe(
            self._retry_announced, event.attempt, event.max_attempts, event.delay_ms
        )

    def _retry_announced(self, attempt, max_attempts, delay_ms) -> None:
        self._held_errors = []
        self._retry_waiting = True
        self._emit(
            AgentRetrying(
                state="waiting", attempt=attempt, max_attempts=max_attempts, delay_ms=delay_ms
            )
        )

    def _on_unknown_notification(self, notification) -> None:
        """Reader thread. omp-rpc turns a frame it cannot parse into an unknown notification
        and nothing more, and omp 18.20.2 sends ``auto_retry_start`` with a fractional
        ``delayMs`` (its retry back-off) where the wire schema, and so omp-rpc's decoder,
        says integer. Without this the announcement is lost: the failed request's error is
        then held until the turn ends and published as the turn's error although omp
        retried and recovered. The frame is read here for its three numbers, the delay
        rounded up to whole milliseconds, and nothing else unknown is acted on."""
        payload = notification.payload
        if payload.get("type") != "auto_retry_start":
            return
        attempt, max_attempts, delay = (
            payload.get("attempt"),
            payload.get("maxAttempts"),
            payload.get("delayMs"),
        )
        if not all(
            isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)
            for v in (attempt, max_attempts, delay)
        ):
            return
        self._loop.call_soon_threadsafe(
            self._retry_announced, int(attempt), int(max_attempts), math.ceil(delay)
        )

    def _on_auto_retry_end(self, event) -> None:
        """Reader thread. A retry saga that did not recover ends the turn with
        its error: the one held, else omp's own final error."""
        self._loop.call_soon_threadsafe(
            self._retries_ended,
            event.success,
            event.final_error,
            self._turn if self._running else None,
        )

    def _retry_settled(self, state: str) -> None:
        """``recovered`` once a request after the retry answered, else ``failed``.
        Published once: the answer itself settles it, which is before the run
        can end, where omp's own ``auto_retry_end`` can arrive after the turn's end."""
        if self._retry_waiting:
            self._retry_waiting = False
            self._emit(AgentRetrying(state=state))

    def _retries_ended(
        self, success: bool, final_error: Optional[str], turn: Optional[int]
    ) -> None:
        if success:
            self._retry_settled("recovered")
            return
        self._retry_settled("failed")
        if not self._held_errors and _nonempty_string(final_error) is not None:
            self._held_errors.append(
                AgentError(
                    stderr=final_error,
                    turn=turn,
                    **_error_view(final_error),
                )
            )
        self._flush_held_errors()

    def _record_resolved_runtime(self, event: AgentRuntimeResolved) -> None:
        previous = self.resolved_runtime or {}
        runtime = {
            "backend": event.backend,
            "provider": event.provider or previous.get("provider"),
            "model": event.model or previous.get("model"),
            "effort": event.effort or previous.get("effort"),
            "provenance": event.provenance,
        }
        for field in ("requested_role", "resolved_role", "role_provenance"):
            value = getattr(event, field, None) or previous.get(field)
            if value is not None:
                runtime[field] = value
        identity = tuple(
            runtime.get(key)
            for key in (
                "backend",
                "provider",
                "model",
                "effort",
                "provenance",
                "requested_role",
                "resolved_role",
                "role_provenance",
            )
        )
        if identity == self._runtime_identity:
            return
        self._runtime_identity = identity
        self.resolved_runtime = runtime
        self._emit(AgentRuntimeResolved(**runtime))

    def _emit_request_usage(self, report: dict, turn: int, unknown_usage: bool) -> None:
        if unknown_usage:
            self._unknown_usage_turns.add(turn)
            self._incomplete_usage_epoch = True
        self._emit(RequestUsage(**report))
        if self._on_request_usage is not None:
            try:
                self._on_request_usage(report)
            except Exception as exc:
                sys.stderr.write("warning: could not report request usage: %r\n" % (exc,))

    def _on_message_update(self, event) -> None:
        """Runs on `omp_rpc`'s reader thread; every emit crosses back onto
        the session's own loop via ``call_soon_threadsafe``, the same
        marshalling ``CodexSession._drain_turn`` uses for its own
        off-loop-thread notifications."""
        assistant_event = event.assistant_message_event or {}
        kind = assistant_event.get("type")
        if kind == "text_delta":
            text = assistant_event.get("delta") or ""
            if text:
                turn = self._turn
                self._loop.call_soon_threadsafe(self._emit, TextDelta(turn=turn, text=text))
        elif kind == "thinking_delta":
            text = assistant_event.get("delta")
            thought = (
                self._thinking_budget.take(self._turn, text) if isinstance(text, str) else None
            )
            if thought is not None:
                self._loop.call_soon_threadsafe(self._emit, thought)
        elif kind == "error":
            error = assistant_event.get("error")
            if error is not None:
                message = _content_to_text(error)
            else:
                message = "the model reported an error"
            aborted = assistant_event.get("reason") == "aborted"
            turn = self._turn
            self._loop.call_soon_threadsafe(
                self._emit if aborted else self._hold_error,
                AgentError(
                    stderr=message,
                    turn=turn if self._running else None,
                    **_error_view(message, aborted=aborted),
                    interruption_reason=(
                        "host_timeout_abort"
                        if self._timeout_interrupt_turn == turn
                        and aborted
                        and isinstance(error, dict)
                        and error.get("stopReason") == "aborted"
                        else None
                    ),
                ),
            )

    def _on_tool_execution_start(self, event) -> None:
        # The product's name for a tool _omp_name renamed, so the page and the
        # broker see the same names on every backend.
        name = _product_name(event.tool_name, self._tool_table)
        self._pending_tool_names[event.tool_call_id] = name
        args = event.args if isinstance(event.args, dict) else {}
        turn = self._turn
        self._loop.call_soon_threadsafe(
            self._emit,
            ToolUse(turn=turn, tool_use_id=event.tool_call_id, name=name, input=args),
        )

    def _on_tool_execution_end(self, event) -> None:
        self._pending_tool_names.pop(event.tool_call_id, None)
        result = event.result
        content = result.get("content") if isinstance(result, dict) else result
        text = _content_to_text(content)
        self._loop.call_soon_threadsafe(
            self._emit,
            ToolResult(tool_use_id=event.tool_call_id, is_error=bool(event.is_error), text=text),
        )
        if event.tool_call_id in self._end_turn_calls:
            # The result that asked to end the turn is in the conversation
            # now (a sibling tool's end, running in parallel, is not this
            # one), so aborting keeps it; omp's RPC has no way for a host
            # tool to end the turn itself, so this is the abort a human's
            # interrupt sends.
            self._end_turn_calls.discard(event.tool_call_id)
            self._loop.call_soon_threadsafe(self._end_turn_now)

    def _end_turn_now(self) -> None:
        self._stop_reason = "ended_by_tool"
        asyncio.ensure_future(self.interrupt())

    def _on_agent_end(self, event) -> None:
        if event.is_terminal is False:
            # Maintenance/async delivery scheduled more work; not the turn's
            # true final settle (omp://rpc.md's Event Stream Schema).
            return
        # Read here, on the reader thread, in wire order: the turn this run
        # ended in, whatever the loop has done by the time the settle runs.
        turn = self._turn
        self._agent_end_turns.add(turn)  # the proof ``stop_for_revocation`` waits for
        assistant_turn, assistant_stop = self._assistant_stop
        self._loop.call_soon_threadsafe(
            self._turn_settled, turn, assistant_stop if assistant_turn == turn else None
        )

    def _turn_settled(self, turn: int, assistant_stop: Optional[str] = None) -> None:
        """Settle only the terminal event's owning turn, before sending another."""
        if turn != self._turn or not self._running or self._settling_turn is not None:
            return
        self._settling_turn = turn
        self._end_turn_calls.clear()
        stop_reason, self._stop_reason = self._stop_reason or assistant_stop or "unknown", None
        self._turn_settle_task = asyncio.ensure_future(self._emit_turn_end(turn, stop_reason))

    async def _emit_turn_end(self, turn: int, stop_reason: str) -> None:
        usage = await self._read_usage()
        tokens, cost = None, None
        source = "cumulative_unknown"
        if usage is not None:
            if self._usage is None:
                source = "epoch_baseline"
            else:
                regressed = any(
                    usage.get(key) is not None
                    and self._usage.get(key) is not None
                    and usage[key] < self._usage[key]
                    for key in ("cost", *_TOKEN_KEYS)
                )
                if regressed:
                    self._usage_epoch += 1
                    self._conversation_id = uuid.uuid4().hex
                    self._incomplete_usage_epoch = turn in self._unknown_usage_turns
                    self._request_count = (None, 0)
                    source = "counter_regression"
                else:
                    source = "cumulative_turn_delta"
                    cost = _usage_delta(usage.get("cost"), self._usage.get("cost"))
                    tokens = {
                        key: _usage_delta(usage.get(key), self._usage.get(key))
                        for key in _TOKEN_KEYS
                    }
            self._usage = usage
        if turn in self._unknown_usage_turns:
            self._unknown_usage_turns.discard(turn)
            tokens, cost = None, None
            source = "request_usage_unknown"
        self._running = False
        self._settling_turn = None
        self._active_input_id = None
        self._timeout_interrupt_turn = None
        self._emit(
            TurnEnd(
                turn=turn,
                stop_reason=stop_reason,
                cost_usd=cost,
                tokens=tokens,
                usage_epoch=self._usage_epoch,
                usage_source=source,
            )
        )
        await self._emit_usage(usage)
        self._arm_idle_compaction()
        await self._send_next_queued()

    async def _read_usage(self) -> Optional[dict]:
        """The session's cumulative cost and token counts so far
        (``get_session_stats``), or None when omp cannot say."""
        try:
            stats = await self._run_blocking(self._client.get_session_stats)
        except Exception as exc:
            sys.stderr.write("warning: could not read the omp session's usage: %r\n" % (exc,))
            return None
        usage = {key: _token_count(getattr(stats.tokens, key, None)) for key in _TOKEN_KEYS}
        raw_cost = getattr(stats, "cost", None)
        usage["cost"] = (
            float(raw_cost)
            if isinstance(raw_cost, (int, float))
            and not isinstance(raw_cost, bool)
            and raw_cost >= 0
            else None
        )
        return usage

    def _invalidate_context(self) -> None:
        self._context_tokens = None
        usage = None if self._incomplete_usage_epoch else self._usage
        self._emit(
            Usage(
                cost_usd=usage["cost"] if usage is not None else None,
                tokens={key: usage[key] for key in _TOKEN_KEYS} if usage is not None else None,
                context=None,
                usage_epoch=self._usage_epoch,
                usage_source=(
                    "cumulative_incomplete"
                    if self._incomplete_usage_epoch
                    else "cumulative_snapshot"
                ),
            )
        )

    async def _emit_usage(self, usage: Optional[dict], state=None) -> None:
        """``Usage`` from ``usage`` (``_read_usage``'s reading, cumulative
        over the conversation file, so a resumed conversation's included)
        and the context window's fill (``get_state``'s ``contextUsage``, from
        ``state`` when the caller has just read it)."""
        context = None
        try:
            if state is None:
                state = await self._run_blocking(self._client.get_state)
            figures = getattr(state, "context_usage", None)
            if figures is not None:
                # The window shown is where this session compacts, not the model's own.
                window = figures.context_window
                if self._compaction_threshold_tokens and isinstance(window, int):
                    window = min(window, self._compaction_threshold_tokens)
                context = context_figures(figures.tokens, window)
            self._context_tokens = context["used_tokens"] if context is not None else None
        except Exception as exc:
            self._context_tokens = None
            sys.stderr.write("warning: could not read the omp context usage: %r\n" % (exc,))
        if self._incomplete_usage_epoch:
            usage = None
        self._emit(
            Usage(
                cost_usd=usage["cost"] if usage is not None else None,
                tokens={key: usage[key] for key in _TOKEN_KEYS} if usage is not None else None,
                context=context,
                usage_epoch=self._usage_epoch,
                usage_source=(
                    "cumulative_incomplete"
                    if self._incomplete_usage_epoch
                    else "cumulative_snapshot"
                ),
            )
        )

    def _on_protocol_error(self, error) -> None:
        """Runs on `omp_rpc`'s reader thread for an error response nothing
        was waiting on. For ``prompt`` that is `omp` refusing a message it
        had already acknowledged (``omp://rpc.md``: async prompt scheduling
        can fail after the immediate success response)."""
        if getattr(error, "command", None) != "prompt":
            return
        reason = getattr(error, "remote_error", None) or str(error)
        turn = self._turn
        self._loop.call_soon_threadsafe(self._prompt_refused_late, reason, turn)

    def _prompt_refused_late(self, reason: str, turn: int) -> None:
        """Reported whatever the turn; the turn is closed only if it is still
        the current one (a later message has otherwise already moved on)."""
        self._refused(
            reason,
            turn,
            ends_turn=self._running and turn == self._turn and self._settling_turn is None,
        )

    def _on_ui_request(self, request) -> None:
        """Runs on `omp_rpc`'s reader thread. See this module's docstring on
        why ``confirm`` is a defensive second layer here, not the primary
        write-class gate, and why blocking this thread while asking the
        broker is correct and intentional (mirrors
        ``CodexSession._approval_handler``'s identical choice for Codex's
        own single reader thread).

        A ``confirm`` frame carries no tool-call id on the wire, so it can
        only be attributed to "the tool currently in flight" when there is
        exactly one -- `omp`'s default parallel-tool-execution mode runs
        sibling tool calls from the same turn concurrently (see this
        module's docstring), so ``self._pending_tool_names`` can genuinely
        hold more than one entry. Zero or more than one pending tool call
        both fail closed (declined) rather than guess which one a confirm
        belongs to.

        A ``form`` request (omp's ``ask`` tool, under ``--mode rpc-ui``) is handed to
        the event loop and answered later by ``answer_form``, so this thread never
        waits on the human. A ``cancel`` frame names a request omp has settled itself,
        which closes its form.
        """
        if request.method == "cancel":
            self._form_cancelled(request.target_id)
            return
        if request.method == "form":
            self._form_requested(request)
            return
        if request.method != "confirm":
            if request.requires_response():
                try:
                    self._client.cancel_ui_request(request.id)
                except Exception as exc:
                    sys.stderr.write(
                        "warning: could not answer a %s UI request: %r\n" % (request.method, exc)
                    )
            return
        pending = self._pending_tool_names
        broker = self._broker
        if broker is None or len(pending) != 1:
            self._send_ui_confirmation(request.id, False)
            return
        tool_name = next(iter(pending.values()))
        try:
            future = asyncio.run_coroutine_threadsafe(broker.ask(tool_name, {}, None), self._loop)
            decision = future.result()
        except Exception as exc:
            sys.stderr.write(
                "warning: could not reach the permission broker for a confirm "
                "request: %r\n" % (exc,)
            )
            self._send_ui_confirmation(request.id, False)
            return
        self._send_ui_confirmation(request.id, decision.allow)

    def _form_requested(self, request) -> None:
        """Reader thread: pass a form to the loop, or cancel it when this session
        asks none or the loop is gone."""
        forms = self._forms
        html = request.html
        timeout = request.timeout
        if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0:
            timeout = None
        try:
            if forms is None or not isinstance(html, str):
                raise RuntimeError("no form can be shown")
            self._loop.call_soon_threadsafe(self._open_form, request.id, html, timeout)
        except Exception:
            try:
                self._client.cancel_ui_request(request.id)
            except Exception as exc:
                sys.stderr.write("warning: could not cancel a form UI request: %r\n" % (exc,))

    def _open_form(self, request_id: str, html: str, timeout: Optional[int]) -> None:
        """Loop thread: announce the form, or cancel it with omp when the broker
        did not take it (the session is closing)."""
        forms = self._forms
        if forms is not None and forms.open(request_id, html, timeout):
            return
        task = asyncio.ensure_future(self._send_form_cancel(request_id))
        task.add_done_callback(_log_form_cancel_failure)

    def _form_cancelled(self, target_id) -> None:
        """Reader thread: omp settled form ``target_id`` itself."""
        forms = self._forms
        if forms is None or not isinstance(target_id, str):
            return
        try:
            self._loop.call_soon_threadsafe(forms.omp_cancelled, target_id)
        except RuntimeError:
            pass

    def _send_ui_confirmation(self, request_id: str, confirmed: bool) -> None:
        try:
            self._client.send_ui_confirmation(request_id, confirmed)
        except Exception as exc:
            sys.stderr.write("warning: could not answer a confirm UI request: %r\n" % (exc,))

    # -- idle compaction ------------------------------------------------------------

    def _cancel_idle_compaction(self) -> None:
        handle, self._idle_compact_handle = self._idle_compact_handle, None
        if handle is not None:
            handle.cancel()

    @property
    def compacting(self) -> bool:
        """Whether idle maintenance is holding the session open."""
        return self._compact_task is not None

    @property
    def idle_busy(self) -> bool:
        """Work admitted or queued in this session, excluding maintenance."""
        return bool(
            self._running
            or self._input_queue
            or self._automation_waiters
            or self._automation_attempt_id is not None
            or self._profile_pending is not None
            or self._profile_task is not None
            or self._people_pending()
        )

    def set_idle_since(self, since: Optional[float]) -> None:
        """Use the host's monotonic idle epoch, or inhibit maintenance while busy.

        Repeated calls with the same epoch do not repeat a compaction attempt.
        The host must invalidate it as soon as work is admitted, not at completion.
        """
        self._external_idle = True
        if since != self._idle_since:
            self._cancel_idle_compaction()
            self._idle_eligible_reported = False
            self._idle_since = since
        self._arm_idle_compaction()

    def _arm_idle_compaction(self) -> None:
        if self._external_idle:
            if self._idle_since is None or self._compact_attempted_since == self._idle_since:
                return
            if self._idle_compact_handle is not None:
                return
            delay = max(0.0, self._idle_since + self._idle_compact_after - time.monotonic())
        else:
            self._cancel_idle_compaction()
            delay = self._idle_compact_after
        if self._closing or self._loop is None or self._status != AGENT_READY:
            return
        self._idle_compact_handle = self._loop.call_later(delay, self._idle_compaction_due)
        if (
            self._context_tokens is not None
            and self._context_tokens >= self._idle_compact_tokens
            and (not self._external_idle or not self._idle_eligible_reported)
        ):
            # This may be called by an EventLog observer. Let the event being
            # observed finish scheduling its broadcast before publishing another.
            self._loop.call_soon(self._report_idle_eligible, self._idle_compact_handle)

    def _report_idle_eligible(self, handle: asyncio.TimerHandle) -> None:
        if (
            self._idle_compact_handle is not handle
            or handle.cancelled()
            or self._closing
            or self._status != AGENT_READY
            or self._context_tokens is None
            or self._context_tokens < self._idle_compact_tokens
            or (self._external_idle and self._idle_eligible_reported)
        ):
            return
        self._idle_eligible_reported = True
        self._emit(Compaction("eligible", "Waiting for idle deadline", self._context_tokens))

    def _idle_compaction_due(self) -> None:
        """The idle clock ran out. Compacts only a session with nothing else going on; the task is
        made here, not later, so a message arriving from now on queues behind it."""
        self._idle_compact_handle = None
        if (
            self._closing
            or self._client is None
            or self._status != AGENT_READY
            or self._running
            or self._input_queue
            or self._profile_pending is not None
            or self._profile_task is not None
            or self._compact_task is not None
            or self._automation_waiters
            or self._automation_attempt_id is not None
            or self._people_pending()
        ):
            return
        if self._external_idle:
            self._compact_attempted_since = self._idle_since
        if self._context_tokens is None:
            self._emit(Compaction("skipped", "Context size unknown", None))
            return
        if self._context_tokens < self._idle_compact_tokens:
            self._emit(Compaction("skipped", "Context below idle threshold", self._context_tokens))
            return
        self._compact_task = asyncio.ensure_future(self._run_idle_compaction())

    async def _run_idle_compaction(
        self, startup: bool = False, manual: Optional[str] = None
    ) -> None:
        """Compact the conversation behind the input barrier (``_compact_task``), restoring the
        session model if a summary model was switched in. ``manual`` is ``None`` for the idle and
        readiness compactions; for ``/compact`` it is the human's instructions (possibly empty),
        which go to omp's ``compact`` and mark every event ``trigger="manual"``. A manual one
        skips the context-size checks (omp says whether there is anything to compact) and says
        "Manual" where an idle one says "Idle"; cold or warm decides the summary model for both."""
        trigger = "manual" if manual is not None else None
        label = "Manual" if manual is not None else "Idle"

        def event(state, reason, context_tokens):
            return Compaction(state, reason, context_tokens, trigger=trigger)

        tokens = self._context_tokens
        switch = None
        running = False
        outcome_reported = False
        try:
            # Recheck: omp may have pruned the context or started work of its own.
            state = await self._run_blocking(self._client.get_state)
            tokens = _token_count(getattr(getattr(state, "context_usage", None), "tokens", None))
            if getattr(state, "is_streaming", False):
                self._emit(event("skipped", "Backend is streaming", tokens))
                return
            if getattr(state, "is_compacting", False):
                self._emit(event("skipped", "Backend is already compacting", tokens))
                return
            if manual is None and tokens is None:
                self._emit(event("skipped", "Context size unknown", None))
                return
            if manual is None and tokens < self._idle_compact_tokens:
                self._emit(event("skipped", "Context below idle threshold", tokens))
                return
            guard = self.compaction_guard or self.send_guard
            check = guard() if guard is not None else None
            if check is not None and check():
                self._emit(event("skipped", "Maintenance guard refused compaction", tokens))
                return
            cold = bool(self._compaction_summary_model) and await self._is_cold()
            if startup and not cold:
                return
            if cold:
                switch = self._model_snapshot(state)
                if switch is None:
                    self._emit(event("failed", "Session model unknown; not compacting", tokens))
                    return
                try:
                    await self._run_blocking(
                        self._client.set_model, *self._model_ref(self._compaction_summary_model)
                    )
                except Exception as exc:
                    self._emit(event("failed", "Summary model unavailable", tokens))
                    sys.stderr.write("warning: compaction summary model not set: %r\n" % (exc,))
                    return
            self._emit(
                event(
                    "running",
                    "%s compaction started (local summary)" % label
                    if cold
                    else "%s compaction started" % label,
                    tokens,
                )
            )
            self._invalidate_context()
            running = True
            try:
                await asyncio.get_running_loop().run_in_executor(
                    self._compact_executor, self._compact_call, check, manual
                )
            except RpcTimeoutError as exc:
                # The response waiter timed out, not necessarily the native request.
                self._emit(event("unknown", "Compaction timed out; outcome unknown", tokens))
                outcome_reported = True
                sys.stderr.write("warning: idle compaction outcome unknown: %r\n" % (exc,))
                await self._wait_for_compaction_settlement()
                return
            if switch is not None:
                restored = await self._restore_session_model(switch)
                switch = None
                if not restored:
                    outcome_reported = True
                    return
            await self._emit_usage(await self._read_usage())
            self._emit(event("completed", "%s compaction completed" % label, self._context_tokens))
            outcome_reported = True
        except asyncio.CancelledError:
            if not outcome_reported:
                self._emit(
                    event(
                        "unknown" if running else "skipped",
                        "Compaction cancelled; outcome unknown"
                        if running
                        else "Compaction cancelled",
                        tokens,
                    )
                )
            raise
        except Exception as exc:
            if not outcome_reported:
                if isinstance(exc, SendRefused):
                    self._emit(event("skipped", "Maintenance guard refused compaction", tokens))
                elif isinstance(exc, RpcCommandError):
                    nothing = manual is not None and "nothing to compact" in str(exc).lower()
                    self._emit(
                        event(
                            "skipped" if nothing else "failed",
                            "Nothing to compact: the conversation is too small"
                            if nothing
                            else "Backend refused compaction",
                            tokens,
                        )
                    )
                else:
                    self._emit(event("failed", "%s compaction failed" % label, tokens))
            if self._closing:
                return
            if _process_gone(exc):
                self._fail(exc)
            else:
                sys.stderr.write("warning: idle compaction did not run: %r\n" % (exc,))
        finally:
            if switch is not None and not self._closing:
                await self._restore_session_model(switch)
            self._compact_task = None
            if not self._closing:
                await self._send_next_queued()

    async def _wait_for_compaction_settlement(self) -> None:
        while not self._closing:
            try:
                # The typed parser defaults a missing isCompacting to False;
                # only an explicit native flag proves the operation settled.
                state = await self._run_blocking(self._client._request, "get_state")
                if state.get("isCompacting") is False:
                    await self._emit_usage(await self._read_usage())
                    return
            except Exception as exc:
                if _process_gone(exc):
                    self._fail(exc)
                    return
                sys.stderr.write("warning: cannot determine compaction state: %r\n" % (exc,))
            await asyncio.sleep(_COMPACT_SETTLE_POLL)

    def _compact_call(self, check, instructions: Optional[str] = None) -> None:
        """``compact`` on the compaction pool's thread: the send gate re-asks ``check`` at the write
        (as for a prompt) and the wait is the compaction's own, not an ordinary request's.
        ``instructions`` (a manual compaction's, when not empty) are omp's custom instructions for
        the summary."""
        client = self._client
        with contextlib.ExitStack() as stack:
            extended = getattr(client, "extended_timeout", None)
            if extended is not None:
                stack.enter_context(extended(_COMPACT_REQUEST_TIMEOUT))
            gate = getattr(client, "send_gate", None)
            if check is not None and gate is not None:
                stack.enter_context(gate(check))
            if instructions:
                client.compact(instructions)
            else:
                client.compact()

    def _model_ref(self, model: str) -> tuple:
        """``(provider, model id)`` for ``set_model``: the bare id on this session's own provider
        when ``omp_base_url`` pins one, else ``model`` split at its first ``/``."""
        if self._base_url:
            return _provider_id(), model
        provider, _, model_id = model.partition("/")
        return provider, model_id

    @staticmethod
    def _model_snapshot(state) -> Optional[tuple]:
        """``(provider, model id, thinking level)`` omp reports as live, or ``None`` if it does not
        name the model: a switch that cannot be undone is not made."""
        model = getattr(state, "model", None)
        provider = _nonempty_string(getattr(model, "provider", None))
        model_id = _nonempty_string(getattr(model, "id", None))
        if provider is None or model_id is None:
            return None
        return provider, model_id, _nonempty_string(getattr(state, "thinking_level", None))

    async def _restore_session_model(self, saved: tuple) -> bool:
        """Put the model and thinking level back after a summary-model switch. A failure fails the
        session: the next prompt would otherwise run on the summary model."""
        provider, model_id, thinking = saved
        try:
            await self._run_blocking(self._client.set_model, provider, model_id)
            if thinking is not None:
                await self._run_blocking(self._client.set_thinking_level, thinking)
        except Exception as exc:
            self._emit(
                Compaction("failed", "Could not restore the session model", self._context_tokens)
            )
            if not self._closing:
                self._fail(exc)
            return False
        return True

    async def _is_cold(self) -> bool:
        """Whether the last assistant message ended more than ``compaction_cold_after`` ago by the
        wall clock. An age that cannot be read is cold: the fallback is the summary model."""
        try:
            messages = await self._run_blocking(self._client.get_messages)
        except Exception as exc:
            sys.stderr.write("warning: could not read the conversation's age: %r\n" % (exc,))
            return True
        age = _assistant_age(messages, time.time())
        return age is None or age > self._compaction_cold_after

    # -- slash commands ---------------------------------------------------------

    def _command_refusal(self) -> Optional[str]:
        """Why ``/compact`` or ``/clear`` cannot run now, as the sentence the human is shown, or
        ``None``. Both change the conversation under the input barrier (``_compact_task``), so
        neither may start while a turn, a queued input, an automated attempt or a model-profile
        change is in progress, or while a card waits on the human."""
        if self._closing or self._client is None or self._status != AGENT_READY:
            return "The agent is not ready."
        if self._compact_task is not None:
            return "The conversation is already being compacted or cleared; try again when it finishes."
        if (
            self._running
            or self._input_queue
            or self._automation_waiters
            or self._automation_attempt_id is not None
        ):
            return "A turn is running. Wait for it to finish, or stop it, then try again."
        if self._profile_pending is not None or self._profile_task is not None:
            return "The agent is applying model settings; try again in a moment."
        if self._people_pending():
            return "The agent is waiting for an answer to a request; answer it first."
        return None

    async def compact_conversation(self, instructions: str = "") -> None:
        """``/compact``: start a compaction now, steered by ``instructions`` when given.

        The same task as the idle one (``_run_idle_compaction(manual=...)``), so input waits behind
        it, a cold conversation is summarised by the summary model and the session model is put
        back after. Returns once it has started; its events carry ``trigger="manual"``. Refused
        with ``CommandRefused`` while ``_command_refusal`` says so."""
        refusal = self._command_refusal()
        if refusal is not None:
            raise CommandRefused(refusal)
        self._cancel_idle_compaction()
        self._compact_task = asyncio.ensure_future(
            self._run_idle_compaction(manual=(instructions or "").strip())
        )

    async def clear_conversation(self) -> None:
        """``/clear``: omp's ``new_session``, announced as ``SessionReset``.

        omp keeps its process, model, thinking level and tools and starts an empty conversation in
        a new file, which becomes the one a later ``-c`` resumes. Behind the same barrier as a
        compaction; returns once the new conversation is running. A conversation bound to a
        required identity (``strict_resume`` or ``expected_native_session_id``) is not cleared."""
        refusal = self._command_refusal()
        if refusal is None and (self._strict_resume or self.expected_native_session_id is not None):
            refusal = "This conversation is bound to a saved identity and cannot be cleared."
        if refusal is not None:
            raise CommandRefused(refusal)
        self._cancel_idle_compaction()
        task = asyncio.ensure_future(self._run_clear())
        self._compact_task = task
        await asyncio.shield(task)

    async def _run_clear(self) -> None:
        try:
            try:
                result = await self._run_blocking(self._client.new_session)
            except Exception as exc:
                if _process_gone(exc):
                    self._fail(exc)
                    raise CommandRefused(
                        "The agent stopped before it could start a new conversation."
                    ) from exc
                raise CommandRefused("The agent could not start a new conversation.") from exc
            if getattr(result, "cancelled", False):
                raise CommandRefused(
                    "The agent declined to start a new conversation; this one is unchanged."
                )
            state = None
            try:
                state = await self._run_blocking(self._client.get_state)
            except Exception as exc:
                sys.stderr.write("warning: could not read the new omp conversation: %r\n" % (exc,))
            epoch = self._usage_epoch
            if state is not None:
                self._remember_sdk_session(state.session_id)
                self._remember_session_file(state.session_file)
            if self._usage_epoch == epoch:
                self._start_usage_epoch()
            self._context_tokens = None
            self._emit(SessionReset(reason="the conversation was cleared"))
            self._usage = await self._read_usage()
            await self._emit_usage(self._usage, state)
        finally:
            self._compact_task = None
            if not self._closing:
                await self._send_next_queued()

    # -- helpers -------------------------------------------------------------

    async def _run_blocking(self, func, *args, **kwargs):
        """Run one blocking ``RpcClient`` call on ``self._executor``. The one
        helper every one-shot call in this file but the model listing
        (``_emit_available_models``) uses, mirroring
        ``CodexSession._run_blocking``."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, functools.partial(func, *args, **kwargs))

    async def capture_native_snapshot(self):
        """Capture the file actually selected by omp, only at a settled boundary.

        The host must atomically bind the returned bytes to its own revision,
        feed cursor and outstanding actions before using them for a resume.
        """

        def settled():
            return self.checkpoint_ready() and not self._pending_tool_names

        if not settled():
            raise RuntimeError("OMP is not at a settled snapshot boundary")
        turn = self._turn
        state = await self._run_blocking(self._client.get_state)
        path = getattr(state, "session_file", None)
        native_id = getattr(state, "session_id", None)
        if (
            not path
            or not native_id
            or getattr(state, "is_streaming", False)
            or getattr(state, "is_compacting", False)
            or not settled()
            or self._turn != turn
        ):
            raise RuntimeError("OMP state cannot be reconciled for a snapshot")
        snapshot = await self._run_blocking(capture_native_snapshot, path)
        if snapshot.session_id != native_id:
            raise RuntimeError("OMP selected a conversation with a different native identity")
        confirm = await self._run_blocking(self._client.get_state)
        if (
            not settled()
            or self._turn != turn
            or getattr(confirm, "session_file", None) != path
            or getattr(confirm, "session_id", None) != native_id
            or getattr(confirm, "is_streaming", False)
            or getattr(confirm, "is_compacting", False)
        ):
            raise RuntimeError("OMP state changed while capturing its snapshot")
        return snapshot

    def _remember_sdk_session(self, session_id: Optional[str]) -> None:
        if session_id and session_id != self.sdk_session_id:
            previous = self.sdk_session_id
            if previous is not None:
                self._start_usage_epoch(session_id)
            else:
                self._conversation_id = str(session_id)
            self.sdk_session_id = session_id
            if self._on_sdk_session_id is not None:
                try:
                    self._on_sdk_session_id(session_id)
                except Exception as exc:
                    sys.stderr.write("warning: could not record the omp session id: %r\n" % (exc,))

    def _remember_session_file(self, session_file: Optional[str]) -> None:
        """Record `omp`'s conversation file, what a later ``-c`` resumes."""
        if session_file and session_file != self.session_file:
            self.session_file = session_file
            if self._on_session_file is not None:
                try:
                    self._on_session_file(session_file)
                except Exception as exc:
                    sys.stderr.write(
                        "warning: could not record the omp conversation file: %r\n" % (exc,)
                    )

    def _no_login_remediation(self, exc: BaseException, env: dict) -> Optional[str]:
        """What to do about a start that failed because the profile ``env``
        launched omp with has no model it can use, or None for any other
        failure. omp says so on stderr ("No models available. Use /login
        ..."), which omp_rpc carries in the exception's message and keeps as
        the client's ``stderr``; matched loosely, on those three words. A run
        on ``omp_base_url`` has no login to fix: its throwaway profile names
        the endpoint itself."""
        if self._base_url:
            return None
        said = "%s\n%s" % (exc, getattr(self._stderr_client, "stderr", None) or "")
        if "no models available" not in said.lower():
            return None
        launched = dict(os.environ)
        launched.update(env)
        home = os.path.expanduser("~")
        # omp's own default when nothing names one (`omp config path`).
        profile = launched.get("PI_CODING_AGENT_DIR") or os.path.join(
            os.path.normpath(home + os.sep + (launched.get("PI_CONFIG_DIR") or ".omp")), "agent"
        )
        command = self._login_command or _login_command(env, self._binary)
        return _no_login_remediation(profile, command)

    def _fail(
        self,
        exc: BaseException,
        viewer: Optional[str] = None,
        remediation: Optional[str] = None,
    ) -> None:
        """Report a failure as an event and mark the session unavailable.
        Never raises. Identical in intent to ``SdkSession._fail``/
        ``CodexSession._fail``; ``remediation``, when given, replaces the
        one ``_remediation_for`` guesses from the exception's class."""
        if self._profile_status and self._profile_status["status"] == "pending":
            self._profile_pending = None
            self._profile_status = {"status": "error", "error": str(exc) or type(exc).__name__}
        if self._forms is not None:
            self._forms.shutdown()
        turn = self._turn if self._running else None
        self._set_status(AGENT_UNAVAILABLE)
        if self._active_input_id is not None:
            self._emit(InputState(self._active_input_id, self._turn, "uncertain", str(exc)))
            self._emit(TurnEnd(turn=self._turn, stop_reason="backend_exited", cost_usd=None))
            self._active_input_id = None
            self._running = False
        self._settle_queued_inputs("backend exited before queued input was sent")
        # Only this exact startup selector error is safe for caller fallback:
        # start has not returned, so no prompt, provider request or host tool ran.
        said = "%s\n%s" % (exc, getattr(self._stderr_client, "stderr", None) or "")
        role_resolution_error = (
            self._start_failed_at is not None
            and self._model_role is not None
            and ('model "@%s" not found' % self._model_role).lower() in said.lower()
        )
        self._emit(
            AgentError(
                stderr="%s: %s" % (type(exc).__name__, exc),
                remediation=remediation or _remediation_for(exc),
                turn=turn,
                viewer=viewer,
                role_resolution_error=True if role_resolution_error else None,
            )
        )

    def _emit(self, event) -> None:
        if self._held_errors and isinstance(event, (TurnEnd, AgentClosed, SessionReset)):
            self._flush_held_errors()
        if isinstance(event, TurnEnd):
            started = getattr(self, "_turn_started", None)
            if event.stop_reason in {"backend_exited", "rejected"}:
                outcome = "failed"
            elif getattr(self, "_aborted_turn", None) == event.turn:
                outcome = "cancelled"
            else:
                outcome = "completed"
            observability.turn_finished(
                outcome, 0.0 if started is None else time.monotonic() - started
            )
        completion = self._automation_completion
        if isinstance(event, TurnEnd) and completion is not None and not completion.done():
            if event.stop_reason in {"backend_exited", "rejected"}:
                completion.set_exception(RuntimeError("automated turn outcome is unknown"))
            else:
                completion.set_result(event)
        try:
            self._on_event(event)
        except Exception as exc:
            sys.stderr.write("warning: could not deliver %s: %r\n" % (type(event).__name__, exc))


#: The token counts a turn's ``TurnEnd`` reports, as ``omp_rpc``'s
#: ``TokenUsage`` names them.
_TOKEN_KEYS = ("input", "output", "cache_read", "cache_write")


def _usage_delta(current, previous):
    if current is None or previous is None or current < previous:
        return None
    return current - previous


def _nonempty_string(value) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


_RETRY_AFTER_MS = re.compile(r"retry-after-ms=(\d+)")


def _error_view(stderr: str, *, aborted: bool = False) -> dict:
    """``AgentError`` fields for a model error: a provider rate limit (429) says so
    and when to retry, so a turn it ended is not read as an ordinary stop."""
    if "429" not in stderr or "rate_limit" not in stderr:
        return {
            "remediation": "the model reported an error during this turn; "
            "the session otherwise remains ready",
            **({"stop_cause": "interrupted"} if aborted else {}),
        }
    found = _RETRY_AFTER_MS.search(stderr)
    wait_ms = int(found.group(1)) if found else None
    wait = ""
    if wait_ms is not None:
        minutes = max(1, round(wait_ms / 60000))
        wait = " Retry after about %s." % (
            "%d h %d min" % divmod(minutes, 60) if minutes >= 60 else "%d min" % minutes
        )
    return {
        "remediation": "the model provider rate-limited this account, so the turn stopped." + wait,
        "fault_code": "provider_rate_limited",
        "retry_after_ms": wait_ms,
    }


def _assistant_age(messages, now: float) -> Optional[float]:
    """Seconds from the last assistant message's end (``completedAt``, else ``timestamp``; omp's
    millisecond epoch) to ``now``, or ``None`` when there is none or it has no usable time. A
    clock running behind the message gives 0, not a negative age."""
    for message in reversed(tuple(messages)):
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        for key in ("completedAt", "timestamp"):
            value = message.get(key)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                return max(0.0, now - value / 1000.0)
        return None
    return None


def _token_count(value) -> Optional[int]:
    """A token count omp reported, or ``None`` for anything else: an unknown
    figure is never turned into 0."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


#: `omp`'s own tool names (its built-in and hidden tools, 18.2, plus
#: ``search``, which it reads as ``grep``). `omp` keys behaviour on some of
#: these by name alone, whoever registered the tool: a successful result from
#: any tool named ``checkpoint`` puts the session in a context checkpoint that
#: re-samples the model until it calls ``rewind`` (Annealage Loom's own
#: ``checkpoint`` tool looped a turn for minutes this way, and the state is
#: restored from the session file on resume). A host tool with one of these
#: names, in any case (`omp` folds case when it reads tool names), is
#: therefore registered under ``_omp_name``.
_OMP_TOOL_NAMES = frozenset(
    (
        "read security_scan bash edit ast_grep ast_edit ask debug eval github glob grep "
        "find lsp checkpoint rewind context_notes new_context task hub todo web_search "
        "write memory_edit retain recall reflect learn manage_skill think yield goal "
        "delete move browser fetch search"
    ).split()
)


def _log_form_cancel_failure(task) -> None:
    if not task.cancelled() and task.exception() is not None:
        sys.stderr.write("warning: could not cancel a form: %r\n" % (task.exception(),))


def _omp_name(name: str) -> str:
    """The name `omp` sees for host tool ``name``: unchanged, unless `omp`
    has a tool of that name, in which case the product's server name is put
    in front (``checkpoint`` becomes ``loom__checkpoint``), the same form a
    remote server's tools take."""
    if name.lower() in _OMP_TOOL_NAMES:
        return host_tool_name(product.current().mcp_server_name, name)
    return name


def _product_name(omp_name: str, tool_table: dict) -> str:
    """The inverse of ``_omp_name`` over ``tool_table``'s tools: the
    product's name for a tool `omp` reports as ``omp_name``."""
    for name in tool_table:
        if _omp_name(name) == omp_name:
            return name
    return omp_name


def _renamed_tools_note(tool_table: dict) -> Optional[str]:
    """A line for the system prompt naming each tool ``_omp_name`` renamed,
    so guidance written against the product's names still finds them."""
    renamed = [(name, _omp_name(name)) for name in tool_table if _omp_name(name) != name]
    if not renamed:
        return None
    return "On this agent backend these tools of %s are named differently: %s." % (
        product.current().title,
        ", ".join("`%s` is `%s`" % pair for pair in renamed),
    )


#: The id of the host tool call whose handler is running in this task
#: (``_make_execute``), for ``OmpSession.end_turn_after_tool``.
_TOOL_CALL_ID: contextvars.ContextVar = contextvars.ContextVar("omp_tool_call_id", default=None)


def _process_gone(exc: BaseException) -> bool:
    """Whether ``exc`` means the `omp` process itself is gone, which is the
    one failure of a sent message that makes the session unavailable; a
    command `omp` answered with an error, or one it did not answer in time,
    leaves a running process that can take the next message. Matched by
    class name, like ``_remediation_for``."""
    return type(exc).__name__ == "RpcProcessExitError" or isinstance(exc, BrokenPipeError)


def _process_id(client) -> Optional[int]:
    """The pid of the `omp` process ``client`` spawned, which names its log
    file. ``omp_rpc`` keeps it only on its private ``_process`` (a ``Popen``),
    so it is read defensively: a client without one (a test's fake, a later
    ``omp_rpc``) leaves the log to be found by time instead."""
    pid = getattr(getattr(client, "_process", None), "pid", None)
    return pid if isinstance(pid, int) else None


def _exit_code(client) -> Optional[int]:
    """The exit status of the `omp` process behind ``client`` if it has ended
    (``Popen.poll`` also reaps it), or ``None`` while it runs or when this
    client keeps no process (a test's fake)."""
    process = getattr(client, "_process", None)
    poll = getattr(process, "poll", None)
    if not callable(poll):
        return None
    try:
        code = poll()
    except Exception:
        return None
    return code if isinstance(code, int) and not isinstance(code, bool) else None


# ---------------------------------------------------------------------------
# Custom-provider config generation (Q4, roadmap.md - DECIDED 2026-09-19).
# ---------------------------------------------------------------------------


def _api_key_env_name(session_id: object) -> str:
    """A collision-resistant environment-variable name for one session's
    ``omp_api_key``, derived from ``session_id`` so two concurrent
    ``OmpSession`` runs never share a name. `omp`'s own ``apiKey``
    resolution (`omp://providers.md`) tries an environment variable by
    this exact name first, before falling back to treating the string as a
    literal -- see this module's docstring on why writing the name here,
    not the secret, is the deliberate fix rather than a workaround.
    """
    digest = hashlib.sha256(str(session_id).encode("utf-8")).hexdigest()[:32]
    return "%s_OMP_API_KEY_%s" % (product.current().name.upper(), digest)


async def _run_in_new_thread(func, timeout: float):
    """``func()`` on a fresh daemon thread, awaited for at most ``timeout``
    seconds (``TimeoutError``): not on a shared pool, whose workers can all be
    busy (or stuck) exactly when a revocation needs this to run."""
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def deliver(setter, value):
        if not future.done():
            setter(value)

    def run():
        try:
            result = func()
        except BaseException as exc:  # noqa: BLE001 - handed to the awaiting side
            loop.call_soon_threadsafe(deliver, future.set_exception, exc)
        else:
            loop.call_soon_threadsafe(deliver, future.set_result, result)

    threading.Thread(target=run, name="omp-kill", daemon=True).start()
    return await asyncio.wait_for(future, timeout)


def _build_custom_provider(base_url: str, api_key_env_name: Optional[str]) -> dict:
    """The ``omp://providers.md`` custom-provider shape for one arbitrary
    OpenAI-compatible endpoint. ``api_key_env_name`` is the name of an
    environment variable set on the launched subprocess (see
    ``_api_key_env_name``/``_write_agent_dir``), never the literal secret:
    `omp` resolves ``apiKey`` as an env-var name first, so this lets that
    resolution path do the substitution rather than writing a secret to
    disk that could also collide with an existing env var name or be
    misread as a leading-``!`` shell command. Absent means a genuinely
    local, unauthenticated endpoint (Ollama, llama.cpp): ``auth: none`` is
    `omp`'s own keyless marker, never an empty-string ``Authorization``
    header.

    ``discovery: {type: "proxy"}`` is `omp://providers.md`'s
    "Discovery-enabled provider" shape: it makes `omp` fetch the endpoint's
    own model list at runtime (registry-assembly step 3, after the
    ``models.yml`` static entries in step 2), so every model
    ``base_url`` actually reports becomes selectable, not only the single
    ``model_id`` this session happened to start with. Without it,
    ``RpcClient.set_model`` -- which only accepts a provider/model pair
    `omp` already knows about -- rejects any live switch to a model other
    than the one ``_write_agent_dir`` registered at startup with "Model not
    found", which is exactly the failure the webui's live model picker
    exists to avoid. The static ``models`` entry ``_write_agent_dir`` still
    writes is kept alongside discovery, not replaced by it: it guarantees
    the startup model is registered even against an endpoint whose
    discovery probe fails or is unsupported (a bare llama.cpp server with
    no ``/v1/models`` route, for instance), while discovery is what makes
    every *other* model the endpoint reports live-switchable too.
    """
    provider = {"baseUrl": base_url, "api": "openai-completions", "discovery": {"type": "proxy"}}
    if api_key_env_name:
        provider["apiKey"] = api_key_env_name
    else:
        provider["auth"] = "none"
    return provider


def _write_agent_dir(
    base_url: str, api_key: Optional[str], model_id: str, session_id: object
) -> tuple:
    """A throwaway ``PI_CODING_AGENT_DIR``-scoped directory holding this
    run's custom-provider ``models.yml``, isolated from the human's real
    `omp` install, plus the ``{env_var_name: secret}`` mapping (empty when
    ``api_key`` is absent) the caller must add to the launched subprocess's
    environment. Caller (``start()``) removes the directory in
    ``close()``/its own failure path; see this module's docstring for why
    JSON content in a ``.yml`` file is intentional, not a mistake.

    ``mkdtemp`` and the ``models.yml`` write are wrapped in their own
    try/except: if the write fails after the directory already exists, the
    directory is removed here before re-raising, so a caller that has not
    yet recorded the path anywhere still cannot leak it.
    """
    agent_dir = Path(tempfile.mkdtemp(prefix="%s-omp-" % product.current().name))
    try:
        api_key_env_name = _api_key_env_name(session_id) if api_key else None
        provider = _build_custom_provider(base_url, api_key_env_name)
        provider["models"] = [{"id": model_id, "name": model_id}]
        models_doc = {"providers": {_provider_id(): provider}}
        (agent_dir / "models.yml").write_text(json.dumps(models_doc, indent=2))
    except Exception:
        shutil.rmtree(agent_dir, ignore_errors=True)
        raise
    extra_env = {api_key_env_name: api_key} if api_key_env_name else {}
    return agent_dir, extra_env


# ---------------------------------------------------------------------------
# Content-block translation: the agent layer's Anthropic-shaped turn blocks (what
# turn_images.expand_turn_blocks produces, the same shape SdkSession sends
# untouched) to the RPC ``prompt`` command's ``message``/``images`` shape.
# ---------------------------------------------------------------------------


def _prompt_invoked(client, message: str, images) -> bool:
    """Send ``message`` as an omp ``prompt`` and say whether omp ran an agent for it.

    omp answers a prompt that is one of its own slash commands with
    ``agentInvoked: false`` and starts no run, so no ``agent_end`` ever follows.
    ``RpcClient.prompt`` drops that answer, so the command is sent through
    ``_submit_prompt``, which returns it, as the durable path does. A client
    without it (a test's fake) can only be asked to prompt, and is taken to
    have run an agent.
    """
    submit = getattr(client, "_submit_prompt", None)
    if submit is None:
        client.prompt(message, images=images)
        return True
    return bool(
        submit(
            "prompt",
            client._next_request_id(),
            message=message,
            images=list(images) if images is not None else None,
            streamingBehavior=None,
        )
    )


def _to_omp_prompt(blocks: list):
    """``blocks`` (already expanded by ``turn_images.expand_turn_blocks``,
    Anthropic-shaped: ``{"type": "text", ...}`` and ``{"type": "image",
    "source": {"type": "base64", ...}}``) as an RPC ``prompt`` message plus
    an ``omp_rpc.ImageContent`` list.

    Unlike Codex's schema (`session/codex.py`'s ``_to_codex_input_items``),
    which has no inline-base64 image variant and needs a ``data:`` URI, the
    RPC wire's ``ImageContent`` (``{"type": "image", "data": ..., "mimeType":
    ...}``) already carries base64 data directly, so an expanded
    attachment's bytes pass through with no re-encoding.
    """
    text_parts = []
    images = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        if block_type == "text":
            text = block.get("text") or ""
            if text:
                text_parts.append(text)
        elif block_type == "image":
            source = block.get("source") or {}
            if source.get("type") == "base64" and source.get("data"):
                images.append(
                    {
                        "type": "image",
                        "data": source["data"],
                        "mimeType": source.get("media_type") or "application/octet-stream",
                    }
                )
    message = "\n\n".join(text_parts) if text_parts else "(this message arrived empty)"
    return message, images


def _content_to_text(content: Any) -> str:
    """Flatten a tool result's (or an assistant error's) content to text for
    the chat pane. Mirrors ``session/sdk.py``'s ``_content_to_text``: a
    string passes through, a list of blocks renders its text blocks and
    names anything else rather than dropping it silently.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        inner = content.get("content")
        if inner is not None:
            return _content_to_text(inner)
        return json.dumps(content, default=str)
    if not isinstance(content, list):
        return str(content)
    parts = []
    for block in content:
        if isinstance(block, dict):
            if block.get("type") == "text":
                parts.append(block.get("text") or "")
            else:
                parts.append("[%s]" % (block.get("type") or "non-text content"))
        else:
            parts.append("[non-text content]")
    return "".join(parts)


# ---------------------------------------------------------------------------
# Remediation text, matched by exception class name for the same reason
# session/sdk.py's _remediation_for and session/codex.py's _remediation_for
# are: a renamed or added omp_rpc error degrades to the generic message
# instead of an unhandled traceback at startup.
# ---------------------------------------------------------------------------


def _remediation_for(exc: BaseException) -> str:
    if isinstance(exc, ValueError):
        # This file's own configuration checks (e.g. a missing
        # omp_base_url) already write an actionable message; passing it
        # through avoids restating it more vaguely.
        return str(exc)
    name = type(exc).__name__
    if name == "FileNotFoundError":
        return (
            "the omp CLI could not be found, on PATH or at the omp binary path "
            "this product was given; install it (see https://omp.sh/) before "
            "using backend=omp"
        )
    if name == "RpcTimeoutError":
        return (
            "omp did not become ready in time; check that omp_base_url is "
            "reachable and that the omp CLI is not stuck waiting on input"
        )
    if name == "RpcProcessExitError":
        return "the omp process exited before it was ready; its stderr says why"
    return "the agent is unavailable; its captured output says why"


def _login_command(env: dict, binary: Optional[str]) -> str:
    """`omp`'s own login, as a shell command, for the profile an `omp`
    launched with ``env`` (over this process's environment) uses:
    ``auth-broker login`` under the same ``PI_CODING_AGENT_DIR`` and
    ``PI_CONFIG_DIR``, with ``binary`` (else ``omp`` on ``PATH``). No provider
    is named, so `omp` asks which one."""
    words = []
    for name in ("PI_CODING_AGENT_DIR", "PI_CONFIG_DIR"):
        value = env.get(name) or os.environ.get(name)
        if value:
            words.append("%s=%s" % (name, shlex.quote(value)))
    words += [shlex.quote(binary or "omp"), "auth-broker", "login"]
    return " ".join(words)


_NO_KEY = re.compile(r"no api key found for ([A-Za-z0-9_.-]{1,64})", re.IGNORECASE)
_RETRY_REMEDIATION = (
    "omp did not accept that message, so the agent never saw it; "
    "the session is still ready, so send it again"
)


def _refusal_view(reason: str):
    """What the page is told about an omp refusal: ``(text, remediation, fault_code)``.
    omp's "No API key found for <provider>. Use /login, set an API key environment
    variable, or create <profile>/agent.db" is not shown: it names a path on the
    server and advice for someone at that machine, and sending again cannot work
    until the login is fixed. ``text`` is None for any other refusal (shown as omp
    said it, retry advice)."""
    found = _NO_KEY.search(reason)
    if found is None:
        return None, _RETRY_REMEDIATION, None
    return (
        "The agent's %s login has expired or is missing." % found.group(1).rstrip(".").lower(),
        "Ask the operator to sign in again, then send your message again.",
        "agent_login_missing",
    )


def _no_login_remediation(profile: str, command: str) -> str:
    """What the page says when `omp` could not start because ``profile`` has
    no model login it can use: why, ``command`` on a line of its own to copy,
    and what to do once it has run. A reload starts the agent again
    (``AgentHolder.ensure``)."""
    return (
        "the agent can't start because its omp profile (%s) has no working model "
        "login; a login there may have expired or been revoked. Log it in again by "
        "running this on the server:\n\n    %s\n\n"
        "It's a browser sign-in: if the browser is on another machine, paste the "
        "final redirect URL back into the terminal when it asks. Then reload this "
        "page to start the agent again." % (profile, command)
    )
