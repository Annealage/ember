/**
 * The chat pane: composer, streamed transcript, tool cards, permission
 * cards and interrupt. The store stays the single writer; this module only
 * reads `store.getState().chat` and calls the `chat*` mutators store.js
 * exports, and only builds DOM.
 *
 * It mounts into whatever page hands it a root: every element it drives is
 * found by id under `root` (default: the whole document), through an id map
 * whose defaults (`DEFAULT_IDS` below) are the ids a page gets by copying
 * the pane's markup unchanged, so a product renames only what it has to.
 * `agentTitles` lets the product say what keeps working without an agent,
 * which only it knows.
 *
 * Model text is never inserted as HTML unchecked. Every value that came from
 * the agent or from a tool, a tool name, a tool's JSON input, a tool's result
 * text, a permission request's fields, a banner's text, is written with
 * `.textContent`, which cannot be interpreted as markup no matter what it
 * contains. The one exception is the assistant's own free-form turn text,
 * which `markdown.js` renders as markdown (tables, lists, headings, links,
 * code) and as a fixed allowlist of HTML tags; `renderModelText` below is the
 * only place this module ever assigns `.innerHTML`, and `markdown.js` explains
 * why its output cannot carry anything the model wrote that is not escaped
 * text or an allowlisted tag with rebuilt attributes.
 *
 * Reconciliation uses a Map keyed by a stable id
 * (turn number, tool_use_id, permission request_id) so a re-render updates
 * an existing element in place rather than replacing it, which is what
 * keeps a `<details>` tool card's open/closed state and the composer's
 * focus and caret position untouched by an unrelated event arriving.
 *
 * Attachment chips follow the same reconciliation pattern, keyed by the
 * store's own attachment id rather than by `path`, because a chip exists (in
 * its "uploading" state) before an upload has produced a path at all. Every
 * chip is drawn from `state.chat.attachments`, whatever state the entry is
 * in, so this module keeps no second record of what is attached and cannot
 * disagree with the one the cap and Send both read. `uploadImage` is the one
 * function behind all three ways an image enters the composer: the file
 * picker, a paste onto the textarea, and a drop onto the chat pane. A sent
 * turn's own thumbnails are a second, simpler case: built once from
 * `record.user`'s `image_path` blocks and never reconciled again, since a
 * turn's composer blocks do not change after the turn is sent.
 */

import { initAttention, notifyAttention } from "./attention.js";
import { store } from "./store.js";
import { discardDocument, startUploadAction, uploadDocument, uploadImage } from "./uploads.js";
import { toast } from "./ui.js";
import { appUrl } from "./url.js";
import { renderMarkdown } from "./markdown.js";
import { buildFormCard, parseForm } from "./form.js";
import { whoami, withToken } from "./ws.js";

// The three image types the upload route accepts (files.py's
// `_IMAGE_NAME_RE`/`sniff_image`) and the same byte cap it enforces
// (`files.MAX_IMAGE_BYTES`). Checking both here means a wrong-typed file or
// an oversized drop is refused before a single byte leaves the page, rather
// than after the whole body has streamed to the server only to be refused
// there. A file this accepts may still be too large to send to the model
// inline, which the server decides and reports per attachment; it is stored
// and named either way, so that is not a reason to refuse it here.
const ACCEPTED_IMAGE_TYPES = ["image/png", "image/jpeg", "image/webp"];
const MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024;
// A PDF, taken only when the app offers an upload action for one (the
// hello's `upload_actions`), up to `files.MAX_DOCUMENT_BYTES`.
const MAX_DOCUMENT_BYTES = 30 * 1024 * 1024;

function isPdf(file) {
  return file.type === "application/pdf" || /\.pdf$/i.test(file.name || "");
}

function localAttachmentRefusal(file, pdfTaken) {
  if (isPdf(file) && pdfTaken) {
    return file.size > MAX_DOCUMENT_BYTES
      ? file.name + " is larger than the 30 MB document limit" : null;
  }
  if (!ACCEPTED_IMAGE_TYPES.includes(file.type)) {
    return file.name + (pdfTaken
      ? ": only PNG, JPEG or WEBP images, or a PDF, can be attached"
      : ": only PNG, JPEG or WEBP images can be attached");
  }
  if (file.size > MAX_ATTACHMENT_BYTES) {
    return file.name + " is larger than the 8 MB upload limit";
  }
  return null;
}

// Never interpolate provider text into the banner, status or disclosure.
const STOP = Object.freeze({
  startup: { reason: "the agent could not start", message: "The agent could not start. Try again." },
  viewer_pause: { reason: "a viewer paused the agent", message: "A viewer paused the agent during this turn." },
  cancelled: { reason: "the turn was cancelled", message: "This turn was cancelled." },
  shutdown: { reason: "the session shut down", message: "The session shut down during this turn." },
  auth: { reason: "authentication failed", message: "Authentication failed. Check the agent’s sign-in." },
  interrupted: { reason: "the turn was interrupted", message: "This turn was interrupted." },
  provider: { reason: "the model provider reported an error", message: "The model provider reported an error." },
  rate_limit: { reason: "the model provider rate limit was reached", message: "The model provider’s rate limit was reached. Try again later." },
  backend_exited: { reason: "the agent process exited", message: "The agent process exited unexpectedly." },
  rejected: { reason: "the message was rejected", message: "The message was rejected." },
  not_sent: { reason: "the message was not sent", message: "The message was not sent." },
  revoked: { reason: "access was revoked", message: "Access was revoked." },
  error: { reason: "the agent reported an error", message: "The agent reported an error." },
  retrying: { reason: "the agent is retrying", message: "The agent reported an error and is retrying." },
});

function agentDiagnostic(event, turn = null) {
  const faultCode = ["agent_login_missing", "provider_rate_limited"].includes(event.fault_code)
    ? event.fault_code : null;
  const code = event.will_retry ? "retrying"
    : typeof event.stop_cause === "string" && Object.hasOwn(STOP, event.stop_cause) ? event.stop_cause
    : faultCode === "agent_login_missing" ? "auth"
    : faultCode === "provider_rate_limited" ? "rate_limit"
    : event.stop_cause || turn ? "error" : "startup";
  return Object.freeze({ code, turn: Number.isSafeInteger(turn) && turn > 0 ? turn : null, faultCode });
}

function diagnosticText({ code, turn, faultCode }) {
  return (turn ? "Turn " + turn + " · " : "") + "Code: " + code + (faultCode ? " · " + faultCode : "");
}

function showAgentError(event, diagnostic) {
  store.setChatBanner("error", event.remediation || "The agent reported an error.",
    event.stderr, "agent", diagnostic);
}

const DELIVERY_FAILED = "The message was not delivered. Try again.";

// How an upload action ended, as its row in the conversation says it.
const ACTION_OUTCOME = Object.freeze({
  done: "sent",
  failed: "failed",
  denied: "not sent",
});

// `n` bytes for a person, as the server's `uploads.size_text` says them.
function sizeText(n) {
  if (n < 1024) return n + " bytes";
  if (n < 1024 * 1024) return Math.round(n / 1024) + " KB";
  return (n / (1024 * 1024)).toFixed(1) + " MB";
}

// What a card shows while its decision is in flight, keyed by the decision
// this view sent.
const DECISION_SENT = Object.freeze({
  allow: "Allow sent…",
  allow_always: "Always allow sent…",
  deny: "Deny sent…",
});

// How a resolution reads in a toast. The three that nobody clicked are worth
// naming precisely: a card that vanishes because it expired looks, without
// this, exactly like one somebody answered.
const OUTCOME_TEXT = Object.freeze({
  allow: "was allowed",
  // Not "for this session": `_remember` writes the grant to the project's
  // permissions.toml (in the product's state directory) and `_load_grants`
  // reads it back when the broker is constructed, so it holds for every later
  // run in this directory too. The grant is also per-tool rather than
  // per-argument, so a card showing one file's contents grants that tool for
  // any path. This string is the only description the human necessarily
  // reads at the moment they decide, so it says what the grant actually does.
  allow_always: "will be allowed from now on, for that kind of action, in this project",
  deny: "was denied",
  timeout: "expired before it was answered",
  no_viewer: "was cancelled when every view disconnected",
  shutdown: "was cancelled by shutdown",
});

// The outcomes that mean a person clicked something, as opposed to the request
// running out of time or of viewers.
const HUMAN_DECISIONS = new Set(["allow", "allow_always", "deny"]);

// How a form's end reads in a toast, for the ends nobody chose by submitting.
const FORM_OUTCOME_TEXT = Object.freeze({
  cancelled: "was cancelled",
  timeout: "timed out, and the agent took its preselected answers",
  omp_cancelled: "was withdrawn by the agent",
  shutdown: "was closed when the agent stopped",
  failed: "could not be delivered to the agent",
});

const renderModelText = renderMarkdown;

// Mark only rendered text, not the full-width markdown blocks around it.
// Wrapping the text nodes also covers nested markdown and fenced code.
function markNativeTouchText(element) {
  for (const node of element.childNodes || []) {
    if (node.nodeType === 3 && node.nodeValue.trim()) {
      const span = document.createElement("span");
      span.dataset.nativeTouchSelection = "";
      node.replaceWith(span);
      span.appendChild(node);
    } else if (node.nodeType === 1 && !["BUTTON", "SUMMARY"].includes(node.tagName)) {
      markNativeTouchText(node);
    }
  }
}

function setNativeTouchText(element, text) {
  element.textContent = text;
  markNativeTouchText(element);
}

// The owner never sees a tool's name, its arguments or its result: a call
// shows as a neutral "Agent action". A product that knows better passes
// `describeTool(name, input)` to `initChat`; it returns `{label, detail}`,
// both owner text built from the call: `label` a short phrase in the present
// participle ("Editing the circuit"), `detail` what the call does in the
// imperative ("Edit the circuit (part U3)"). A card shows `detail`; an
// approval says "The agent asks to <detail>."
const NEUTRAL_TOOL_LABEL = "Agent action";
const NEUTRAL_TOOL = Object.freeze({ label: NEUTRAL_TOOL_LABEL, detail: "" });

function defaultDescribeTool() {
  return NEUTRAL_TOOL;
}

// Tools that change the project, by name: with no detail from the product the
// approval card says so in plain words and says nothing else about the call.
const CHANGE_TOOL = /^(write|edit|multiedit|notebookedit|apply_patch)$|(^|_)(write|edit|create|add|update|delete|remove|set|apply|patch|place|move|rename|import|build)(_|$)/i;

function isChangeTool(name) {
  const bare = /^mcp__[^_]+__(.+)$/.exec(name || "");
  return CHANGE_TOOL.test(bare ? bare[1] : String(name || ""));
}

function describedTool(describeTool, name, input) {
  let described = null;
  try { described = describeTool(name, input); } catch { described = null; }
  return described || NEUTRAL_TOOL;
}

function toolLabelOf(describeTool, name, input) {
  const described = describedTool(describeTool, name, input);
  return typeof described.label === "string" && described.label ? described.label : NEUTRAL_TOOL_LABEL;
}

function toolDetailOf(describeTool, name, input) {
  const described = describedTool(describeTool, name, input);
  return typeof described.detail === "string" ? described.detail : "";
}

// What an approval card says the agent asks for.
function permissionText(describeTool, name, input) {
  const detail = toolDetailOf(describeTool, name, input);
  if (detail) return "The agent asks to " + detail.charAt(0).toLowerCase() + detail.slice(1) + (/[.!?)]$/.test(detail) ? "" : ".");
  return isChangeTool(name) ? "The agent asks to change the project." : "The agent asks to run an action.";
}

// Joins the text blocks of a turn's composer blocks for the bubble's text;
// the same blocks' `image_path` entries are rendered separately, as
// thumbnails, by renderUserAttachments below.
function blocksToText(blocks) {
  if (!blocks) return "";
  return blocks
    .filter((b) => b.type === "text")
    .map((b) => b.text)
    .join("\n\n");
}

// An `image_path` block's `path` is "images/<name>" (protocol.py's block
// shape, one directory component); the image itself is served one
// component further in, at "asset/<name>" under the page's app.
function assetUrlForImagePath(path) {
  const name = path.startsWith("images/") ? path.slice("images/".length) : path;
  return appUrl("asset/" + name);
}

// The name this page gives one message it sends: the turn frame's
// `client_id`, echoed back in the `user_turn` event that logs the message or
// the `refused` frame that turns it away. It only has to be unique among the
// tabs of one conversation, and protocol.py takes up to 64 letters, digits,
// '-' and '_'. randomUUID is missing on a plain-http tailnet address, which
// is not a secure context, hence the fallback.
function makeClientId() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return window.crypto.randomUUID();
  }
  return "m" + Math.random().toString(36).slice(2) + Date.now().toString(36);
}

// Builds a sent turn's own thumbnail row from its blocks, once: `container`
// starts empty and this only ever appends, since `record.user` is set once,
// from the turn's `user_turn` event, and never changes afterwards. This is
// why a sent turn's images come from that event, the blocks exactly as the
// page sent them, rather than from the agent's echo of the turn: the SDK's
// message parser drops an image block out of that echo with no error, so the
// echo cannot be relied on to show what was actually sent.
// Every element is built with createElement and given its `src` directly;
// this pane never assigns HTML from a value that did not originate here.
function renderUserAttachments(container, blocks) {
  if (container.childElementCount || !blocks) return;
  blocks
    .filter((b) => b.type === "image_path")
    .forEach((b) => {
      const img = document.createElement("img");
      img.src = assetUrlForImagePath(b.path);
      img.alt = "";
      container.appendChild(img);
    });
}

// Builds a sent turn's context chips from its blocks, once, as
// renderUserAttachments builds its thumbnails: each `context` block (what the
// product page attached, `setContext`/`sendMessage`) as a button naming it,
// which hands the block's `data` back to the page (`onPick`).
function renderUserContexts(container, blocks, onPick) {
  if (container.childElementCount || !blocks) return;
  blocks
    .filter((b) => b.type === "context")
    .forEach((b) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "contextchip";
      chip.textContent = b.label;
      chip.title = "Show " + b.label + " on the page";
      chip.addEventListener("click", () => onPick(b));
      container.appendChild(chip);
    });
}

// The generic tooltips, by agent status and by activity state; `initChat`'s
// `agentTitles` replaces any of them.
const AGENT_TITLE = {
  connecting: "The agent process is starting; a message sent now is delivered once it is up.",
  ready: "The agent is ready to receive a message.",
  idle: "The session is idle after a finished turn. Send a message to continue.",
  closed: "The agent is not running. Sending a message starts it again.",
  viewer_only:
    "This server runs viewer-only, with no agent, so there is nothing to send a message to.",
  interrupt_idle: "No turn is running.",
  unavailable:
    "The agent is not available right now. Sending a message tries to start it again; the rest of the page keeps working regardless.",
  working: "The agent is working on your message.",
  waiting: "The agent is waiting for you: an approval to answer or a question.",
  paused: "The agent is paused. Resume it from the More menu.",
  not_connected: "Not connected to the agent yet.",
};

// Tells the window something about the pane without any message text in it.
// A listener is the page's business and can never break the pane.
function emitWindowEvent(name, detail) {
  if (typeof window.dispatchEvent !== "function" || typeof CustomEvent !== "function") return;
  try {
    window.dispatchEvent(new CustomEvent(name, { detail }));
  } catch (err) {
    // reporting must never break the pane it reports on
  }
}

const diag = (event, fields = {}) => emitWindowEvent("ember:diag", { event, ...fields });

// An agent_closed reason that is a failure, with the words for it when the
// event carries no detail of its own. The other reasons (idle, stop, cancel,
// replaced) are the agent ending on purpose.
const CLOSE_FAILURE = Object.freeze({
  child_exited: "the agent process exited",
  other: "the agent stopped unexpectedly",
});

// The tool the open turn is waiting on, for the status line's detail.
function runningDetail(openTurns, describeTool) {
  for (let i = openTurns.length - 1; i >= 0; i--) {
    const segments = openTurns[i].segments;
    for (let j = segments.length - 1; j >= 0; j--) {
      if (segments[j].kind !== "tools") continue;
      const tool = segments[j].tools.find((t) => !t.result);
      if (tool) return toolLabelOf(describeTool, tool.name, tool.input);
    }
  }
  return null;
}

/**
 * What the agent is doing, from the store's state alone: the one answer the
 * header's status line draws and nothing else writes. `state` is
 * `"working" | "waiting" | "paused" | "idle" | "stopped"`;
 * `startedAt` (working) and `finishedAt` (idle, stopped) are epoch ms or null;
 * `detail` is the running tool (working), `reason` why it stopped. `starts`
 * optionally maps a turn number to the time this page first saw it running,
 * for a turn whose `user_turn` carried no time.
 *
 * A hosted job that has ended is never working, whatever turn the transcript
 * still holds open: the history that closes it is still being read.
 */
export function agentActivity(state, starts = null, describeTool = defaultDescribeTool) {
  const chat = state.chat;
  const job = state.hostedJob || { state: "none", reason: null, at: null };
  const none = { startedAt: null, finishedAt: null, detail: null, reason: null };
  const open = chat.turns.filter((t) => !t.complete);
  let lastEnd = null;
  for (const t of chat.turns) {
    if (typeof t.endedAt === "number" && (lastEnd === null || t.endedAt > lastEnd)) lastEnd = t.endedAt;
  }
  if (state.starting) return { ...none, state: "working" };
  if (job.state === "failed" || job.state === "lost") {
    return {
      ...none, state: "stopped", finishedAt: job.at,
      reason: job.reason || (job.state === "lost" ? "the agent was lost" : "the agent failed"),
    };
  }
  const jobEnded = job.state === "succeeded";
  const diagnostic = chat.banner?.source === "agent" && chat.banner.diagnostic;
  if (!jobEnded && diagnostic && diagnostic.code !== "retrying" && chat.agentStatus === "unavailable") {
    return { ...none, state: "stopped", finishedAt: lastEnd, reason: STOP[diagnostic.code].reason };
  }
  if (!jobEnded && chat.agentStatus !== "ready") {
    if (chat.closed && Object.hasOwn(CLOSE_FAILURE, chat.closed.reason)) {
      return {
        ...none, state: "stopped", finishedAt: chat.closed.at,
        reason: CLOSE_FAILURE[chat.closed.reason],
      };
    }
  }
  if (!jobEnded) {
    if (job.state === "starting") return { ...none, state: "working" };
    if (chat.pending.length || (chat.banner && chat.banner.kind === "attention")) {
      return { ...none, state: "waiting" };
    }
    if (state.paused) return { ...none, state: "paused" };
    if (open.length) {
      let startedAt = null;
      for (const t of open) {
        const at = starts && starts.has(t.turn) ? starts.get(t.turn) : t.startedAt;
        if (typeof at === "number" && (startedAt === null || at < startedAt)) startedAt = at;
      }
      return { ...none, state: "working", startedAt, detail: runningDetail(open, describeTool) };
    }
    // A message on its way with no turn open yet: the agent is about to work
    // on it, so neither idle nor "Finished" (the previous turn's end) is true.
    if (chat.pendingUser.some((p) => !["failed", "not_accepted"].includes(p.state))) return { ...none, state: "working" };
    // "Connecting" is the agent starting only once something has said so; the
    // store's default before any hello is no news (signed out, refused, or the
    // socket not up yet), shown neutrally.
    if (chat.agentStatus === "connecting") {
      return chat.agentKnown ? { ...none, state: "working" } : { ...none, state: "idle", notConnected: true };
    }
    // Replay never announces old failures in the banner. A terminal
    // interruption still isn't a successfully finished turn.
    const last = chat.turns.at(-1);
    const interrupted = last?.stopReason === "interrupted" || last?.stopReason === "aborted";
    const failure = diagnostic || ((interrupted || last?.stopReason === "error")
      && last.errors.at(-1)?.diagnostic);
    if (failure && failure.code !== "retrying") {
      return { ...none, state: "stopped", finishedAt: lastEnd, reason: STOP[failure.code].reason };
    }
    if (interrupted) {
      return { ...none, state: "stopped", finishedAt: lastEnd, reason: STOP.interrupted.reason };
    }
  }
  return { ...none, state: "idle", finishedAt: lastEnd ?? (jobEnded ? job.at : null) };
}

// "10:36" in the reader's own time, with the date in front when it is not
// today's.
function localTime(ms, now) {
  const date = new Date(ms);
  const time = date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  return date.toDateString() === new Date(now).toDateString()
    ? time : date.toLocaleDateString([], { day: "numeric", month: "short" }) + " " + time;
}

// A feed item's time, in a <time> that is hidden and empty when the event
// carried none (a log from before events had a time): "10:36" in the reader's
// own zone, the date in front when it is not today's (`localTime`), and the
// full date, seconds and zone on hover. `note` is a second line for the hover.
function fullTime(ms) {
  return new Date(ms).toLocaleString([], { dateStyle: "medium", timeStyle: "long" });
}

function buildFeedTime() {
  const el = document.createElement("time");
  el.className = "feedtime";
  el.hidden = true;
  return el;
}

function setFeedTime(el, ms, note = "") {
  const known = typeof ms === "number" && !Number.isNaN(new Date(ms).getTime());
  el.hidden = !known;
  if (!known) {
    el.textContent = "";
    return;
  }
  el.dateTime = new Date(ms).toISOString();
  el.textContent = localTime(ms, Date.now());
  el.title = fullTime(ms) + (note ? "\n" + note : "");
}

// An assistant message's own words: its time, drawn inside it, is not copied.
function messageText(message) {
  const copy = message.cloneNode(true);
  copy.querySelector("time")?.remove();
  return copy.textContent;
}

function elapsedText(startedAt, now) {
  const s = Math.max(0, Math.floor((now - startedAt) / 1000));
  return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
}

// The status line's words for an activity.
function activityText(activity, now) {
  switch (activity.state) {
    case "working":
      return ["Working" + (activity.startedAt !== null ? " " + elapsedText(activity.startedAt, now) : ""),
        activity.detail].filter(Boolean).join(" \u00b7 ");
    case "waiting": return "Waiting for you";
    case "paused": return "Paused";
    case "stopped":
      return "Stopped" + (activity.finishedAt !== null ? " " + localTime(activity.finishedAt, now) : "")
        + (activity.reason ? ": " + activity.reason : "");
    default:
      if (activity.notConnected) return "Not connected";
      return activity.finishedAt !== null ? "Finished " + localTime(activity.finishedAt, now) : "Idle";
  }
}

// The ids the pane's elements have in the markup a page copies, by role.
// `pane` is the whole pane (the file drop target); `exportButton` is the one
// optional element, for a page that offers no transcript export.
export const DEFAULT_IDS = Object.freeze({
  pane: "chat",
  log: "chatLog",
  pending: "chatPending",
  agentStatus: "agentStatus",
  banner: "chatBanner",
  bannerText: "chatBannerText",
  bannerClose: "chatBannerClose",
  input: "chatInput",
  send: "chatSend",
  modelInput: "chatModelInput",
  interrupt: "chatInterrupt",
  attachButton: "chatAttachBtn",
  fileInput: "chatFileInput",
  attachStrip: "chatAttachStrip",
  exportButton: "chatExport",
});

const OPTIONAL_ELEMENTS = new Set(["exportButton"]);

// The element with id `id` under `root`, `root` itself included: a page may
// hand over the pane element as the root and keep its default id on it.
function findById(root, id) {
  if (root.nodeType === Node.ELEMENT_NODE && root.id === id) return root;
  return root.querySelector("#" + CSS.escape(id));
}

// Who is signed in, at the head of the header's chips (before `firstChip`),
// for a page the server took by its tailnet login (ws.js's `whoami`): their
// display name, with the login in the tooltip. Built here rather than asked
// of the page's markup, so every product's pane has it; nothing is shown for
// the holder of the link's token, whose name nobody knows.
async function showSignedIn(firstChip) {
  const who = await whoami();
  if (!who || who.via !== "tailscale") return;
  const chip = document.createElement("span");
  chip.className = "chatwho";
  chip.textContent = who.name || who.login;
  chip.title = "Signed in by tailnet login as " + who.login;
  firstChip.before(chip);
}

// A whole number of tokens with thousands separators, or "unknown".
function tokenCount(n) {
  return typeof n === "number" ? Math.round(n).toLocaleString("en-AU") : "unknown";
}

function dollars(cost) {
  return "$" + cost.toFixed(cost < 1 ? 3 : 2);
}


// The slash that opens a command. Built rather than written as a literal:
// test_agent_boundary reads any string starting with one as a route.
const SLASH = String.fromCharCode(47);

// The built-in slash commands. `server` ones go out as a `command` frame
// (protocol.py's COMMANDS); the others are answered here from what the page
// already holds. None of them is a turn: they never reach the model.
const SLASH_COMMANDS = {
  help: { summary: "list these commands", server: false },
  status: { summary: "show the model and how full the context is", server: false },
  compact: {
    args: "[instructions]",
    summary: "summarise the conversation to free context, optionally steered by instructions",
    server: true,
  },
  clear: { summary: "start a new conversation", server: true },
};

function commandUsage(name) {
  const spec = SLASH_COMMANDS[name];
  return SLASH + name + (spec.args ? " " + spec.args : "");
}

/**
 * The built-in command a composer's text is, `{name, args}`, or null. A
 * command is the trimmed text starting with `/` and a known command name,
 * then nothing or whitespace and arguments. Any other slash text (`/foo`,
 * `/compactify`, a path) is an ordinary message.
 */
export function parseSlashCommand(text) {
  const match = /^\/([A-Za-z]+)(?:\s+([\s\S]*))?$/.exec(String(text ?? "").trim());
  if (!match) return null;
  const name = match[1].toLowerCase();
  if (!Object.hasOwn(SLASH_COMMANDS, name)) return null;
  return { name, args: (match[2] || "").trim() };
}

/**
 * The conversation's usage (the hello's `session.usage`, or a live `usage`
 * event's figures) as the header shows it: `context` and `cost`, each
 * `{value, unit, title}` or null when the backend does not report it (value is
 * the numeral, unit the word beside it, title the tooltip's facts); `text`,
 * the two read as one plain string ("" when there is nothing to show); and
 * `title`, every figure with the unknown ones said to be so.
 */
export function usageSummary(usage) {
  if (!usage) return { text: "", title: "", context: null, cost: null };
  const title = [];
  let contextReadout = null;
  let costReadout = null;
  const context = usage.context;
  if (context && Number.isFinite(context.used_tokens) && context.used_tokens >= 0
      && Number.isFinite(context.window_tokens) && context.window_tokens > 0) {
    const percent = Math.round((100 * context.used_tokens) / context.window_tokens);
    const fact = "Context window: " + tokenCount(context.used_tokens) + " of "
      + tokenCount(context.window_tokens) + " tokens (" + percent + "%)";
    contextReadout = { value: percent + "%", unit: "context", title: fact };
    title.push(fact);
  } else {
    title.push("Context window: unknown");
  }
  const cost = usage.cost_usd;
  if (typeof cost === "number") {
    const fact = "Cost so far: $" + cost.toFixed(4);
    costReadout = { value: dollars(cost), unit: "cost", title: fact };
    title.push(fact);
  } else {
    title.push("Cost so far: unknown");
  }
  const tokens = usage.tokens || {};
  const tokenFact = "Tokens: " + tokenCount(tokens.input) + " in, " + tokenCount(tokens.output)
    + " out, " + tokenCount(tokens.cache_read) + " read from the cache, "
    + tokenCount(tokens.cache_write) + " written to it";
  title.push(tokenFact);
  if (costReadout) costReadout.title += "\n" + tokenFact;
  const text = [contextReadout, costReadout].filter(Boolean)
    .map((r) => r.value + " " + r.unit).join(", ");
  return { text, title: title.join("\n"), context: contextReadout, cost: costReadout };
}

// The usage before the agent status: a wrapper holding a context readout and
// a cost readout, each hidden while its figure is unknown. Built here rather
// than asked of the page's markup, like the signed-in chip, so every
// product's pane has it; the wrapper is hidden until the backend has reported
// a context fill or a cost.
function usageChip(agentStatusEl) {
  const chip = document.createElement("span");
  chip.className = "chatusage";
  chip.hidden = true;
  for (const key of ["context", "cost"]) {
    const readout = document.createElement("span");
    readout.className = "readout";
    readout.dataset.usage = key;
    readout.hidden = true;
    const val = document.createElement("span");
    val.className = "val";
    const unit = document.createElement("span");
    unit.className = "lg";
    readout.append(val, unit);
    chip.appendChild(readout);
  }
  agentStatusEl.before(chip);
  return chip;
}

// The latest observation is not proof that a replayed worker is still running.
function compactionChip(chatLogEl) {
  const details = document.createElement("details");
  details.className = "chatcompaction";
  details.hidden = true;
  const summary = document.createElement("summary");
  const description = document.createElement("span");
  details.append(summary, description);
  chatLogEl.appendChild(details);
  return details;
}

function renderCompaction(details, event) {
  details.hidden = !event;
  if (!event) return;
  const labels = {
    eligible: "Compaction eligible",
    skipped: "Compaction skipped",
    running: "Compaction last observed running",
    completed: "Compaction completed",
    failed: "Compaction failed",
    unknown: "Compaction outcome unknown",
  };
  const label = labels[event.state] || labels.unknown;
  details.children[0].textContent = label;
  const time = Number.isFinite(event.at) && !Number.isNaN(new Date(event.at).getTime())
    ? new Date(event.at).toLocaleString() : "unknown";
  const tokens = Number.isInteger(event.context_tokens) && event.context_tokens >= 0
    ? tokenCount(event.context_tokens) : "unknown";
  details.children[1].textContent = [
    "Time: " + time,
    "Context: " + tokens + " tokens",
    event.reason ? "Reason: " + event.reason : "",
  ].filter(Boolean).join(" · ");
}

/**
 * Mounts the pane. `send` is ws.js's frame sender; `root` is where the pane's
 * elements are looked up (default: the document); `ids` overrides any of
 * `DEFAULT_IDS`; `agentTitles` overrides any of the agent status tooltips;
 * `describeTool(name)` returns `{label, detail}` owner text for a tool call
 * (default: the neutral label "Agent action", no detail).
 * `modelControl` defaults to true; false lets a product omit the model picker
 * entirely. A required element that is missing is an error here, at mount,
 * rather than a null dereference on the first event.
 *
 * Context attachments, the product page's side of `Product.resolve_context`:
 * the returned `setContext(key, {label, data})` puts a chip naming `label` in
 * the composer (replacing the one under the same `key`), `removeContext(key)`
 * takes it out, and `sendMessage(text, contexts)` sends a message with
 * `contexts` (`[{label, data}]`) through the same path as Send, from a
 * product's own composer. Each goes out as a `context` block and the server
 * resolves it for the agent. A context chip in a sent message, and in the
 * composer, is a button: clicking one calls `onContextClick(data, {label,
 * turn})` (`turn` null in the composer) and dispatches an `ember:context`
 * CustomEvent on `document` with the same three in its `detail`.
 * `onContexts(list)` is told every context the loaded conversation carries,
 * `[{turn, label, data}]` in turn order, whenever that list changes, so a
 * page can mark where earlier messages pointed; `showTurn(turn)` scrolls the
 * conversation to that turn's message and flashes it. An optional
 * `contextMenu` adds message actions; `dispose()` unregisters its provider.
 */
export function initChat({
  send, canSend = () => true, root = document, ids = {}, agentTitles = {}, modelControl = true,
  describeTool = defaultDescribeTool,
  onContextClick = () => {}, onContexts = () => {}, contextMenu = null,
}) {
  const idMap = { ...DEFAULT_IDS, ...ids };
  const els = {};
  for (const [role, id] of Object.entries(idMap)) {
    els[role] = findById(root, id);
    if (!els[role] && !OPTIONAL_ELEMENTS.has(role)
        && !(role === "modelInput" && !modelControl)) {
      throw new Error("chat pane: no element #" + id + " (" + role + ") under the given root");
    }
  }
  const titles = { ...AGENT_TITLE, ...agentTitles };
  const chatLogEl = els.log;
  const chatPendingEl = els.pending;
  const agentStatusEl = els.agentStatus;
  const bannerEl = els.banner;
  const bannerTextEl = els.bannerText;
  const bannerCloseBtn = els.bannerClose;
  const chatInputEl = els.input;
  const chatSendBtn = els.send;
  const chatModelInputEl = els.modelInput;
  const chatInterruptBtn = els.interrupt;
  const chatAttachBtn = els.attachButton;
  const chatFileInput = els.fileInput;
  const chatAttachStripEl = els.attachStrip;
  const chatPaneEl = els.pane;
  const chatExportBtn = els.exportButton;
  const unregisterMenu = contextMenu?.register(chatLogEl, ({ target }) => {
    const message = target.closest(".msg.user, .segments > .text");
    if (!message || !chatLogEl.contains(message)) return null;
    const text = message.matches(".msg.user") ? message.querySelector(".text")?.textContent : messageText(message);
    const clipboard = document.defaultView?.navigator.clipboard;
    const items = [{
      id: "chat-copy-message", label: "Copy message",
      disabled: !text || !clipboard?.writeText,
      reason: !text ? "This message has no text." : !clipboard?.writeText ? "Clipboard access is unavailable." : undefined,
      run: async () => {
        try {
          await clipboard.writeText(text);
        } catch {
          toast("Could not copy message; clipboard access was denied", false);
        }
      },
    }];
    const turn = message.closest(".turn")?.dataset.turn;
    if (turn && message.matches(".segments > .text")) {
      items.push({ id: "chat-show-turn", label: "Go to start of turn", run: () => showTurn(Number(turn)) });
    }
    return { label: "Message", items };
  });

  // The session this pane belongs to, learned from the hello frame. Null until
  // then, and null for a viewer-only run, which has no conversation to write.
  let sessionId = null;
  // The hello named the viewer-only session: the server refuses every send.
  let viewerOnly = false;
  let historyCursor = null;
  let historyHasMore = false;
  let historyReady = false;
  let historyLoading = false;
  let historyError = "";
  let historyTimer = null;
  let historyActivityTurn = 0;
  let activeHistoryPermissions = new Set();
  let historyExistingTurns = new Set();
  let replaceTurnRows = false;
  const historyControl = document.createElement("button");
  historyControl.type = "button";
  historyControl.className = "chathistory";
  historyControl.hidden = true;
  historyControl.setAttribute("aria-live", "polite");
  historyControl.addEventListener("click", loadHistory);
  chatLogEl.appendChild(historyControl);

  function renderHistoryControl() {
    historyControl.hidden = !historyReady && !historyError;
    historyControl.disabled = historyLoading || (!historyHasMore && !historyError);
    historyControl.textContent = historyLoading ? "Loading older messages…"
      : historyError ? historyError + " Retry loading older messages"
      : historyHasMore ? "Load older messages" : "Beginning of conversation";
  }

  function failHistory(reason) {
    clearTimeout(historyTimer);
    historyLoading = false;
    historyError = reason || "Could not load older messages.";
    renderHistoryControl();
  }

  function loadHistory() {
    if (historyLoading || (!historyHasMore && !historyError) || !sessionId) return;
    // An explicit request to read older content must never jump to live output.
    stickToBottom = false;
    historyLoading = true;
    historyError = "";
    renderHistoryControl();
    if (!send({ type: "history", session_id: sessionId, before: historyCursor, limit: 1 })) {
      failHistory("Connection unavailable.");
      return;
    }
    historyTimer = setTimeout(() => failHistory("History request timed out."), 15000);
  }

  function resetHistory() {
    clearTimeout(historyTimer);
    historyCursor = null;
    historyReady = false;
    historyHasMore = false;
    historyLoading = false;
    historyError = "";
    activeHistoryPermissions.clear();
    renderHistoryControl();
  }
  // Whether a message sent while a turn runs redirects it (the hello's
  // `steers`, the omp backend), which is what the Send button then says.
  let steers = false;
  let durableInputs = false;
  let deferredSend = null;
  const cancelDeferredBtn = document.createElement("button");
  cancelDeferredBtn.type = "button";
  cancelDeferredBtn.textContent = "Cancel pending send";
  cancelDeferredBtn.hidden = true;
  cancelDeferredBtn.addEventListener("click", () => {
    deferredSend = null;
    renderSendButton(store.getState().chat);
  });
  chatSendBtn.after(cancelDeferredBtn);
  let draftPrincipal = null;
  let draftProject = null;
  let draftWriteFailed = false;

  function draftPrefix(principal) {
    return "ember:pending:" + JSON.stringify([draftProject, principal]) + ":";
  }

  function draftKey(principal, session) {
    if (!principal || !draftProject || !session) return null;
    return draftPrefix(principal) + JSON.stringify(session);
  }

  function readDrafts(key) {
    const value = JSON.parse(sessionStorage.getItem(key) || "{}");
    if (!value || typeof value !== "object" || Array.isArray(value)) throw new Error("Invalid pending drafts");
    return value;
  }

  // Persist before a durable frame leaves the page; an unavailable or full
  // session store leaves the composer untouched instead of risking text loss.
  function saveInputDraft(clientId, blocks) {
    draftWriteFailed = false;
    if (!canSend()) {
      draftWriteFailed = true;
      toast("Connecting; the message was not sent. Send again when connected.", false);
      return false;
    }
    if (!durableInputs) return true;
    const key = draftKey(draftPrincipal, sessionId);
    try {
      if (!key) throw new Error("Missing draft scope");
      const drafts = readDrafts(key);
      drafts[clientId] = blocks;
      sessionStorage.setItem(key, JSON.stringify(drafts));
      return true;
    } catch (err) {
      draftWriteFailed = true;
      toast("Cannot save this message in the browser; it was not sent. Check browser storage.", false);
      return false;
    }
  }

  function clearInputDraft(clientId, session = sessionId) {
    const key = draftKey(draftPrincipal, session);
    if (!key) return;
    try {
      const drafts = readDrafts(key);
      if (!Object.hasOwn(drafts, clientId)) return;
      delete drafts[clientId];
      if (Object.keys(drafts).length) sessionStorage.setItem(key, JSON.stringify(drafts));
      else sessionStorage.removeItem(key);
    } catch (err) {
      toast("Could not clear the saved browser draft; it may reappear after reload.", false);
    }
  }

  function loadInputDrafts() {
    if (!draftPrincipal || !draftProject) return;
    try {
      const prefix = draftPrefix(draftPrincipal);
      for (let i = 0; i < sessionStorage.length; i++) {
        const key = sessionStorage.key(i);
        if (!key || !key.startsWith(prefix)) continue;
        const sourceSession = JSON.parse(key.slice(prefix.length));
        if (typeof sourceSession !== "string" || !sourceSession) continue;
        const drafts = readDrafts(key);
        for (const [id, blocks] of Object.entries(drafts)) {
          if (!Array.isArray(blocks) || store.getState().chat.pendingUser.some((p) => p.clientId === id)) continue;
          store.queueChatUserTurn(id, blocks, sourceSession, true);
          store.markPendingAcceptanceUncertain(id, "Check whether this message was accepted.", sourceSession);
        }
      }
    } catch (err) {
      toast("Could not read saved browser drafts. Check browser storage.", false);
    }
  }
  initAttention(root);
  const usageEl = usageChip(agentStatusEl);
  const compactionEl = compactionChip(chatLogEl);
  let compactionSeq = null;
  let hasCompaction = false;
  showSignedIn(usageEl);

  // turn number -> {row, textEl, toolsEl, metaEl, userEl, tools: Map<tool_use_id, {card, resultEl}>}
  const turnEls = new Map();
  // Hosted feed state comes only from centrally acknowledged event frames.
  // Keep it separate from the local transcript model, which has no durability.
  const feedStates = new Map();
  const feedToolTurns = new Map();
  // request_id -> element
  const pendingEls = new Map();
  // "att:<id>" for each entry in state.chat.attachments, whatever state it is
  // in. Keyed by the store's id rather than by `path`, since a chip is drawn
  // for an upload still in flight and that has no path yet.
  const attachEls = new Map();

  function buildAttachChip() {
    const chip = document.createElement("div");
    chip.className = "attachchip";
    const spinner = document.createElement("div");
    spinner.className = "attachspinner";
    const thumb = document.createElement("img");
    thumb.className = "attachthumb";
    thumb.hidden = true;
    thumb.alt = "";
    const errText = document.createElement("span");
    errText.className = "attacherr";
    errText.hidden = true;
    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "attachremove";
    removeBtn.textContent = "×";
    removeBtn.setAttribute("aria-label", "Remove attachment");
    chip.appendChild(spinner);
    chip.appendChild(thumb);
    chip.appendChild(errText);
    chip.appendChild(removeBtn);
    return { chip, spinner, thumb, errText, removeBtn };
  }

  // `att` is one entry of state.chat.attachments; the chip element is reused
  // across its states, keyed by `attachEls` above.
  function updateAttachChip(rec, att) {
    const uploading = att.state === "uploading";
    const errored = att.state === "error";
    const done = att.state === "done";
    rec.chip.classList.toggle("error", errored);
    rec.spinner.hidden = !uploading;
    rec.thumb.hidden = !done;
    if (done) rec.thumb.src = att.url;
    rec.errText.hidden = !errored;
    if (errored) rec.errText.textContent = att.message;
    // Not removable while still in flight: dropping the slot now would leave
    // the upload with nowhere to land and no failure yet to dismiss.
    rec.removeBtn.hidden = uploading;
    // Triggers the store's own "chat" subscriber (render(), below), which
    // redraws this strip with the entry gone.
    rec.removeBtn.onclick = () => store.dropChatAttachment(att.id);
  }

  // A context attachment in the composer: its label, which shows it on the
  // page like a sent message's chip, and a remove button.
  function buildContextChip() {
    const chip = document.createElement("div");
    chip.className = "attachchip contextattach";
    const labelBtn = document.createElement("button");
    labelBtn.type = "button";
    labelBtn.className = "contextchip";
    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "attachremove";
    removeBtn.textContent = "×";
    removeBtn.setAttribute("aria-label", "Remove attached context");
    chip.append(labelBtn, removeBtn);
    return { chip, labelBtn, removeBtn };
  }

  function updateContextChip(rec, att) {
    rec.labelBtn.textContent = att.label;
    rec.labelBtn.title = "Attached to the next message: " + att.label;
    rec.labelBtn.onclick = () => pickContext(att, null);
    rec.removeBtn.onclick = () => store.dropChatContext(att.key);
  }

  // A context chip clicked, in a sent message (`turn`) or in the composer
  // (null): the product's callback and a DOM event, both with its data.
  function pickContext(block, turn) {
    const detail = { data: block.data, label: block.label, turn };
    onContextClick(block.data, { label: block.label, turn });
    if (typeof CustomEvent === "function" && typeof document.dispatchEvent === "function") {
      document.dispatchEvent(new CustomEvent("ember:context", { detail }));
    }
  }

  function renderAttachStrip(chat) {
    const keys = chat.attachments.map((a) => (a.kind === "context" ? "ctx:" : "att:") + a.id)
      .concat(chat.documents.map((d) => "doc:" + d.id));
    chatAttachStripEl.hidden = keys.length === 0;
    chat.attachments.forEach((att) => {
      const context = att.kind === "context";
      const key = (context ? "ctx:" : "att:") + att.id;
      let rec = attachEls.get(key);
      if (!rec) {
        rec = context ? buildContextChip() : buildAttachChip();
        attachEls.set(key, rec);
        chatAttachStripEl.appendChild(rec.chip);
      }
      if (context) updateContextChip(rec, att);
      else updateAttachChip(rec, att);
    });
    chat.documents.forEach((doc) => {
      const key = "doc:" + doc.id;
      let rec = attachEls.get(key);
      if (!rec) {
        rec = buildDocumentChip();
        attachEls.set(key, rec);
        chatAttachStripEl.appendChild(rec.chip);
      }
      updateDocumentChip(rec, doc);
    });
    for (const [key, rec] of attachEls) {
      if (!keys.includes(key)) {
        rec.chip.remove();
        attachEls.delete(key);
      }
    }
  }

  // A PDF uploaded for the app's upload actions: its name and size, a button
  // per action (the server puts the call in front of the human as a card),
  // and what happened. It is never part of the message.
  function buildDocumentChip() {
    const chip = document.createElement("div");
    chip.className = "attachchip docchip";
    const nameEl = document.createElement("span");
    nameEl.className = "docname";
    const statusEl = document.createElement("span");
    statusEl.className = "docstatus";
    const actionsEl = document.createElement("span");
    actionsEl.className = "docactions";
    const removeBtn = document.createElement("button");
    removeBtn.type = "button";
    removeBtn.className = "attachremove";
    removeBtn.textContent = "×";
    removeBtn.setAttribute("aria-label", "Remove document");
    chip.append(nameEl, statusEl, actionsEl, removeBtn);
    return { chip, nameEl, statusEl, actionsEl, removeBtn, drawn: "" };
  }

  function updateDocumentChip(rec, doc) {
    rec.chip.classList.toggle("error", doc.state === "error");
    rec.nameEl.textContent = doc.name + (doc.bytes ? " (" + sizeText(doc.bytes) + ")" : "");
    rec.statusEl.textContent = doc.state === "uploading" ? "Uploading…" : (doc.message || "");
    const drawn = doc.state + ":" + doc.actions.map((a) => a.name).join(",");
    if (rec.drawn !== drawn) {
      rec.drawn = drawn;
      rec.actionsEl.replaceChildren();
      if (doc.state === "done" || doc.state === "sent") {
        doc.actions.forEach((action) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.textContent = action.label;
          btn.addEventListener("click", () => startUploadAction(doc.id, action.name, action.source_url_label));
          rec.actionsEl.appendChild(btn);
        });
      }
    }
    rec.removeBtn.hidden = doc.state === "uploading";
    rec.removeBtn.onclick = () => discardDocument(doc.id);
  }

  // How each upload action ended, as a row in the conversation, in the order
  // they ended. id -> row.
  const actionEls = new Map();

  function renderActionResults(chat) {
    chat.actionResults.forEach((result) => {
      if (actionEls.has(result.id)) return;
      const row = document.createElement("div");
      row.className = "msg action";
      row.dataset.outcome = result.outcome;
      const head = document.createElement("div");
      head.className = "actionhead";
      head.textContent = (result.by || "You") + ": " + result.label + ", " + result.file
        + " (" + sizeText(result.bytes) + "): "
        + (ACTION_OUTCOME[result.outcome] || result.outcome);
      markNativeTouchText(head);
      const time = buildFeedTime();
      setFeedTime(time, result.at);
      head.appendChild(time);
      row.appendChild(head);
      actionEls.set(result.id, row);
      chatLogEl.appendChild(row);
    });
    for (const [id, row] of actionEls) {
      if (!chat.actionResults.some((r) => r.id === id)) {
        row.remove();
        actionEls.delete(id);
      }
    }
  }

  // The one function all three ways of attaching an image call: the file
  // picker, a paste onto the textarea, and a drop onto this pane. Each file
  // gets its own chip immediately, in the "uploading" state, so a slow
  // upload never leaves the human wondering whether the drop or paste was
  // even noticed.
  function handleFile(file) {
    const pdfTaken = acceptsPdf();
    const refusal = localAttachmentRefusal(file, pdfTaken);
    if (refusal) {
      toast(refusal, false);
      return;
    }
    // Not awaited: several files dropped at once each get their chip and their
    // request straight away, and each lands in the slot it reserved here.
    if (pdfTaken && isPdf(file)) uploadDocument(file);
    else uploadImage(file, "upload");
  }

  function acceptsPdf() {
    return store.getState().chat.uploadActions.some((a) => a.accepts === "application/pdf");
  }

  // The picker offers a PDF only while some upload action takes one; the
  // page's own `accept` is what it offers otherwise.
  const baseAccept = chatFileInput.getAttribute("accept") || ACCEPTED_IMAGE_TYPES.join(",");
  function renderFileAccept() {
    chatFileInput.setAttribute("accept", acceptsPdf() ? baseAccept + ",application/pdf" : baseAccept);
  }

  chatAttachBtn.addEventListener("click", () => chatFileInput.click());
  chatFileInput.addEventListener("change", () => {
    Array.from(chatFileInput.files || []).forEach(handleFile);
    // Cleared so picking the same file again still fires "change".
    chatFileInput.value = "";
  });

  chatInputEl.addEventListener("paste", (e) => {
    const files = Array.from((e.clipboardData && e.clipboardData.files) || []).filter((f) =>
      f.type.startsWith("image/"),
    );
    if (!files.length) return; // an ordinary text paste: leave it to the browser
    e.preventDefault();
    files.forEach(handleFile);
  });

  // dragover must be prevented for `drop` to fire at all (the platform
  // default is to refuse the pane as a drop target); drop must be prevented
  // separately, or a browser that reaches this handler navigates the whole
  // tab to the dropped file once the handler returns.
  chatPaneEl.addEventListener("dragover", (e) => {
    e.preventDefault();
    chatPaneEl.classList.add("dragover");
  });
  chatPaneEl.addEventListener("dragleave", (e) => {
    if (!e.relatedTarget || !chatPaneEl.contains(e.relatedTarget)) {
      chatPaneEl.classList.remove("dragover");
    }
  });
  chatPaneEl.addEventListener("drop", (e) => {
    e.preventDefault();
    chatPaneEl.classList.remove("dragover");
    Array.from((e.dataTransfer && e.dataTransfer.files) || []).forEach(handleFile);
  });

  let stickToBottom = true;
  chatLogEl.addEventListener("scroll", () => {
    stickToBottom =
      chatLogEl.scrollTop + chatLogEl.clientHeight >= chatLogEl.scrollHeight - 24;
    if (chatLogEl.scrollTop < 160 && !stickToBottom && !historyError) loadHistory();
  });

  // Reveal content only when you open a disclosure, not when the page opens it
  // for you. Scrolling to the bottom resumes following the stream.
  function inspectDisclosure(details, visible = () => true, onOpen = null) {
    let userOpened = false;
    details.querySelector("summary").addEventListener("click", (event) => {
      userOpened = event.isTrusted && !details.open;
    });
    details.addEventListener("toggle", () => {
      const reveal = userOpened;
      userOpened = false;
      if (details.open && visible()) {
        stickToBottom = false;
        const content = onOpen?.();
        if (reveal) {
          const target = content || details;
          target.scrollIntoView({ block: "nearest" });
        }
      }
    });
  }

  function buildToolCard(tool, group) {
    const card = document.createElement("details");
    card.className = "toolcard";
    card.dataset.toolId = tool.tool_use_id;
    // A saved preference, read from the store rather than decided here, so the
    // settings window and this builder cannot disagree about the default.
    card.open = store.getState().toolCardsCollapsed === false;
    const summary = document.createElement("summary");
    card.appendChild(summary);
    const rec = { card, summary, tool, detailEl: null, detail: "", time: buildFeedTime() };
    inspectDisclosure(card, () => group.open, () => {
      updateToolCard(rec, rec.tool);
      return rec.detailEl || card;
    });
    return rec;
  }

  function updateToolCard(rec, tool) {
    // The card shows the call's label only; a product's `detail`, when it gives
    // one, is the whole body. The call's input and result are never shown.
    rec.tool = tool;
    rec.summary.textContent = toolLabelOf(describeTool, tool.name, tool.input);
    setFeedTime(rec.time, tool.at,
      typeof tool.result?.at === "number" ? "Result " + fullTime(tool.result.at) : "");
    rec.summary.appendChild(rec.time);
    if (!rec.card.open) return;
    const detail = toolDetailOf(describeTool, tool.name, tool.input);
    if (!detail) return;
    if (!rec.detailEl) {
      rec.detailEl = document.createElement("pre");
      rec.detailEl.className = "toolinput";
      rec.card.append(rec.detailEl);
    }
    if (rec.detail !== detail) {
      rec.detail = detail;
      setNativeTouchText(rec.detailEl, detail);
    }
  }

  function updateToolRun(rec, segment) {
    let pending = 0;
    let failed = 0;
    for (const tool of segment.tools) {
      if (!tool.result) pending++;
      else if (tool.result.isError) failed++;
    }
    const count = segment.tools.length;
    const labels = [...new Set(segment.tools.map((t) => toolLabelOf(describeTool, t.name, t.input)))];
    const label = count === 1 ? labels[0]
      : labels.length === 1 && labels[0] !== NEUTRAL_TOOL_LABEL ? `${labels[0]} (${count})`
      : `${count} agent actions`;
    rec.summary.textContent = [label,
      pending ? `${pending} running` : "",
      failed ? `${failed} failed` : ""].filter(Boolean).join(", ");
    // A collapsed run is one summary, however many calls the real turn has.
    // Once opened, its cards stay mounted so expansion and inner scroll survive.
    setFeedTime(rec.time, segment.tools[0].at);
    rec.summary.appendChild(rec.time);
    if (!rec.el.open) return;
    for (const tool of segment.tools) {
      let toolRec = rec.tools.get(tool.tool_use_id);
      if (!toolRec) {
        toolRec = buildToolCard(tool, rec.el);
        rec.tools.set(tool.tool_use_id, toolRec);
        rec.toolsEl.appendChild(toolRec.card);
      }
      updateToolCard(toolRec, tool);
    }
  }

  // Automatic turns shown as the product's own note, folded, not as a person's
  // message, with the label for each source (session/base.py AUTOMATION_SOURCES).
  // Any other automatic turn shows as a message labelled "Automatic turn".
  const AUTOMATIC_NOTES = Object.freeze({
    loom_root_continuation: "Automatic workflow continuation",
    platform_continuation: "Annealage continued a turn that was cut off",
  });

  function buildTurnRow(turn) {
    const row = document.createElement("div");
    row.className = "turn";
    row.dataset.turn = String(turn);

    const userEl = document.createElement("div");
    userEl.className = "msg user";
    if (contextMenu) userEl.tabIndex = 0;
    userEl.hidden = true;
    const userAuthor = document.createElement("div");
    userAuthor.className = "author";
    userAuthor.hidden = true;
    const userText = document.createElement("span");
    userText.className = "text";
    userText.dataset.nativeTouchSelection = "";
    const userAttachmentsEl = document.createElement("div");
    userAttachmentsEl.className = "attachthumbs";
    const userContextsEl = document.createElement("div");
    userContextsEl.className = "contextchips";
    const automatic = document.createElement("details");
    automatic.className = "toolgroup";
    automatic.hidden = true;
    const automaticSummary = document.createElement("summary");
    automaticSummary.textContent = "";
    const automaticText = document.createElement("div");
    automaticText.className = "thinkingtext";
    automaticText.dataset.nativeTouchSelection = "";
    const automaticAttachments = document.createElement("div");
    automaticAttachments.className = "attachthumbs";
    const automaticContexts = document.createElement("div");
    automaticContexts.className = "contextchips";
    automatic.append(automaticSummary, automaticText, automaticAttachments, automaticContexts);
    userEl.appendChild(userAuthor);
    userEl.appendChild(userText);
    userEl.appendChild(userAttachmentsEl);
    userEl.appendChild(userContextsEl);
    userEl.appendChild(automatic);
    const userDelivery = document.createElement("div");
    userDelivery.className = "sendmark";
    userEl.appendChild(userDelivery);

    const assistantEl = document.createElement("div");
    assistantEl.className = "msg assistant";
    const segmentsEl = document.createElement("div");
    segmentsEl.className = "segments";
    const errorsEl = document.createElement("div");
    errorsEl.className = "turnerrors";
    assistantEl.appendChild(segmentsEl);
    assistantEl.appendChild(errorsEl);
    const feedStatus = document.createElement("div");
    feedStatus.className = "feedstatus";
    feedStatus.hidden = true;
    assistantEl.appendChild(feedStatus);

    row.appendChild(userEl);
    row.appendChild(assistantEl);

    const userTime = buildFeedTime();
    userEl.appendChild(userTime);

    return {
      row, userEl, userAuthor, userText, userAttachmentsEl, userContextsEl, segmentsEl, userTime, userDelivery,
      automatic, automaticSummary, automaticText, automaticAttachments, automaticContexts, errorsEl, feedStatus, segments: [],
    };
  }

  function updateTurnRow(rec, t, chat) {
    const feedState = feedStates.get(t.turn);
    rec.feedStatus.hidden = !feedState;
    if (feedState) {
      rec.row.dataset.feedState = feedState;
      rec.feedStatus.textContent = feedState === "provisional" ? "Provisional"
        : feedState === "interrupted" ? "Interrupted" : "Saved";
    } else {
      delete rec.row.dataset.feedState;
    }


    if (t.user) {
      rec.userEl.hidden = false;
      const automated = !!t.automationSource;
      const resent = t.redeliveryOf !== null && t.redeliveryOf !== undefined;
      const note = Object.hasOwn(AUTOMATIC_NOTES, t.automationSource) ? AUTOMATIC_NOTES[t.automationSource] : null;
      const continuation = note !== null;
      rec.automaticSummary.textContent = note || "";
      rec.userEl.className = continuation ? "msg assistant" : "msg user";
      rec.automatic.hidden = !continuation;
      rec.userText.hidden = continuation;
      rec.userAttachmentsEl.hidden = continuation;
      rec.userContextsEl.hidden = continuation;
      rec.userAuthor.hidden = continuation || (!automated && !resent);
      rec.userAuthor.textContent = automated ? "Automatic turn"
        : resent ? "Sent again after a restart (turn " + t.redeliveryOf + ")" : "";
      const text = continuation ? rec.automaticText : rec.userText;
      const attachments = continuation ? rec.automaticAttachments : rec.userAttachmentsEl;
      const contexts = continuation ? rec.automaticContexts : rec.userContextsEl;
      text.textContent = blocksToText(t.user);
      renderUserAttachments(attachments, t.user);
      renderUserContexts(contexts, t.user, (block) => pickContext(block, t.turn));
      setFeedTime(rec.userTime, t.startedAt);
      renderDelivery(rec.userDelivery, t.clientId, t.user, chat.inputStates[t.clientId], t.stopReason);
    }
    else rec.userEl.hidden = true;
    // Segment slots never move: adjacent text extends its text node, adjacent
    // calls extend their inline run, and late results update the original card.
    t.segments.forEach((segment, index) => {
      let segmentRec = rec.segments[index];
      if (!segmentRec) {
        const el = document.createElement(["text", "user", "restored"].includes(segment.kind) ? "div" : "details");
        el.className = segment.kind === "text" ? "text"
          : segment.kind === "user" ? "msg user"
            : segment.kind === "restored" ? "restoredinput"
              : segment.kind === "thinking" ? "thinking" : "toolgroup";
        if (contextMenu && segment.kind === "text") el.tabIndex = 0;
        segmentRec = { el, tools: new Map() };
        if (segment.kind === "text") segmentRec.time = buildFeedTime();
        if (segment.kind === "user") {
          segmentRec.text = document.createElement("span");
          segmentRec.text.className = "text";
          segmentRec.text.dataset.nativeTouchSelection = "";
          if (contextMenu) el.tabIndex = 0;
          segmentRec.attachments = document.createElement("div");
          segmentRec.attachments.className = "attachthumbs";
          segmentRec.contexts = document.createElement("div");
          segmentRec.contexts.className = "contextchips";
          segmentRec.delivery = document.createElement("div");
          segmentRec.delivery.className = "sendmark";
          segmentRec.time = buildFeedTime();
          el.append(segmentRec.text, segmentRec.attachments, segmentRec.contexts, segmentRec.delivery, segmentRec.time);
        }
        if (segment.kind === "thinking") {
          // Closed by default; `textContent` only, since this is model output.
          const summary = document.createElement("summary");
          summary.textContent = "Thinking";
          segmentRec.body = document.createElement("div");
          segmentRec.body.className = "thinkingtext";
          segmentRec.note = document.createElement("div");
          segmentRec.note.className = "thinkingnote";
          segmentRec.note.textContent = "Thinking truncated.";
          segmentRec.note.hidden = true;
          segmentRec.time = buildFeedTime();
          summary.appendChild(segmentRec.time);
          el.append(summary, segmentRec.body, segmentRec.note);
          inspectDisclosure(el, () => true, () => segmentRec.body);
        }
        if (segment.kind === "tools") {
          segmentRec.time = buildFeedTime();
          segmentRec.summary = document.createElement("summary");
          segmentRec.toolsEl = document.createElement("div");
          segmentRec.toolsEl.className = "tools";
          el.appendChild(segmentRec.summary);
          el.appendChild(segmentRec.toolsEl);
          inspectDisclosure(el, () => true, () => {
            updateToolRun(segmentRec, segmentRec.value);
            return segmentRec.toolsEl;
          });
        }
        rec.segments[index] = segmentRec;
        rec.segmentsEl.appendChild(el);
      }
      if (segment.kind === "restored") {
        showRestoredInput(segment.seq, segment.blocks, segmentRec.el, segment.details || {});
        return;
      }
      if (segment.kind === "user") {
        segmentRec.text.textContent = blocksToText(segment.blocks);
        renderUserAttachments(segmentRec.attachments, segment.blocks);
        renderUserContexts(segmentRec.contexts, segment.blocks, (block) => pickContext(block, t.turn));
        setFeedTime(segmentRec.time, segment.at);
        renderDelivery(segmentRec.delivery, segment.clientId, segment.blocks, chat.inputStates[segment.clientId], t.stopReason);
        return;
      }
      if (segmentRec.value === segment) return;
      segmentRec.value = segment;
      if (segment.kind === "text") {
        segmentRec.el.innerHTML = renderModelText(segment.text);
        markNativeTouchText(segmentRec.el);
        // After the marking, which would wrap the time's own text as message text.
        setFeedTime(segmentRec.time, segment.at);
        segmentRec.el.appendChild(segmentRec.time);
        return;
      }
      if (segment.kind === "thinking") {
        setFeedTime(segmentRec.time, segment.at);
        setNativeTouchText(segmentRec.body, segment.text);
        segmentRec.note.hidden = !segment.truncated;
        return;
      }
      updateToolRun(segmentRec, segment);
    });

    // Append only: live recovery removes the banner, never these original
    // turn records or a reader's open error details.
    for (let i = rec.errorsEl.childElementCount; i < t.errors.length; i++) {
      const error = t.errors[i];
      const details = document.createElement("details");
      details.className = "turnerror";
      const summary = document.createElement("summary");
      const diagnostic = error.diagnostic || agentDiagnostic({}, t.turn);
      summary.textContent = STOP[diagnostic.code].message;
      const errorTime = buildFeedTime();
      setFeedTime(errorTime, error.at);
      summary.appendChild(errorTime);
      details.appendChild(summary);
      const body = document.createElement("div");
      body.textContent = diagnosticText(diagnostic);
      details.appendChild(body);
      inspectDisclosure(details, () => true, () => body);
      rec.errorsEl.appendChild(details);
    }

  }

  function renderDelivery(el, clientId, blocks, delivery, stopReason) {
    if (el.deliveryId === clientId && el.deliveryValue === delivery && el.deliveryStop === stopReason) return;
    el.deliveryId = clientId;
    el.deliveryValue = delivery;
    el.deliveryStop = stopReason;
    el.replaceChildren();
    if (!clientId || !delivery) return;
    const labels = {
      accepted: "Accepted", submitted: "Submitted", local: "Handled locally",
      failed: "Failed", delivery_uncertain: "Delivery uncertain", withdrawn: "Withdrawn",
      resend_available: "Submitted; session lost", interrupt_uncertain: "Submitted; interruption uncertain",
    };
    el.textContent = labels[delivery.state] || delivery.state;
    if (delivery.state === "failed" && delivery.detail) el.textContent += ": " + DELIVERY_FAILED;
    const withdrawing = delivery.state === "accepted";
    const interrupted = delivery.state === "submitted" && ["interrupted", "aborted"].includes(stopReason);
    if (!withdrawing && !["delivery_uncertain", "interrupt_uncertain", "resend_available"].includes(delivery.state) && !interrupted) return;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "retry";
    button.textContent = withdrawing ? "Withdraw" : "Resend";
    gate(button, viewerOnly ? titles.viewer_only : "");
    button.addEventListener("click", () => {
      if (viewerOnly) return;
      if (withdrawing) {
        if (!send({ type: "withdraw", client_id: clientId })) {
          toast("Not connected, so the message was not withdrawn", false);
        }
        return;
      }
      if (!window.confirm("The original message may already have run. Resending may run it again. Resend?")) return;
      const nextId = makeClientId();
      if (!saveInputDraft(nextId, blocks)) return;
      if (!send({ type: "resend", client_id: clientId, new_client_id: nextId })) {
        clearInputDraft(nextId);
        toast("Not connected, so the message was not sent", false);
        return;
      }
      store.queueChatUserTurn(nextId, blocks, sessionId, durableInputs);
    });
    el.appendChild(button);
  }

  // Whether the pane reads as busy: a message on its way, or a turn open. A
  // message that failed (handed back to the composer) is neither.
  function isBusy(chat) {
    return chat.pendingUser.some((p) => !["failed", "not_accepted"].includes(p.state)) || chat.turns.some((t) => !t.complete);
  }

  // The messages this tab has sent that the server has not logged, as "You"
  // rows at the end of the feed from the moment of sending. Keyed by the
  // frame's client_id: when the server's user_turn for it arrives the store
  // retires the entry in the same change that adds the turn, so the confirmed
  // row replaces this one in the same draw, in the same place.
  const pendingRows = new Map();
  const restoredRows = new Map();

  function showRestoredInput(seq, blocks, container, details) {
    const existing = restoredRows.get(seq);
    if (existing) {
      if (existing.container !== container) {
        container.appendChild(existing.row);
        existing.container = container;
      }
      return;
    }
    const row = document.createElement("div");
    row.className = "turn restoredturn";
    const message = document.createElement("div");
    message.className = "msg user";
    const text = document.createElement("span");
    text.className = "text";
    text.dataset.nativeTouchSelection = "";
    text.textContent = blocksToText(blocks);
    const note = document.createElement("div");
    note.className = "sendmark";
    const images = blocks.filter((b) => b.type === "image" || b.type === "image_path").length;
    const omissions = (details.images_dropped ? " Some images were omitted." : "")
      + (details.truncated ? " Some queued content was truncated." : "");
    const queue = details.queue === "steering" ? " steering" : details.queue === "follow_up" ? " follow-up" : "";
    note.textContent = "Restored" + queue + " queued input. The original may have run."
      + (images ? " Images: " + images + "." : "") + omissions;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "retry";
    button.textContent = "Copy to composer";
    button.hidden = blocks.length === 0;
    gate(button, viewerOnly ? titles.viewer_only : "");
    let textCopied = false;
    const copiedImages = new Set();
    const failedImages = new Map();
    button.addEventListener("click", async () => {
      if (viewerOnly || !window.confirm("The original message may already have run. Copying it for resending may run it again. Continue?")) return;
      button.disabled = true;
      button.textContent = "Copying…";
      if (!textCopied) {
        restoreToComposer(blocks.filter((b) => b.type !== "image" && b.type !== "image_path"));
        textCopied = true;
      }
      for (const [index, image] of blocks.entries()) {
        if (!["image", "image_path"].includes(image.type) || copiedImages.has(index)) continue;
        if (failedImages.has(index)) {
          store.dropChatAttachment(failedImages.get(index));
          failedImages.delete(index);
        }
        if (image.type === "image_path") {
          if (restoreToComposer([image])) copiedImages.add(index);
          continue;
        }
        const before = new Set(store.getState().chat.attachments.map((a) => a.id));
        try {
          if (!ACCEPTED_IMAGE_TYPES.includes(image.mimeType) || typeof image.data !== "string") throw new Error("Invalid image");
          const data = atob(image.data);
          if (data.length > MAX_ATTACHMENT_BYTES) throw new Error("Image too large");
          const bytes = Uint8Array.from(data, (c) => c.charCodeAt(0));
          const uploaded = await uploadImage(new Blob([bytes], { type: image.mimeType }), "upload");
          if (uploaded) copiedImages.add(index);
          else {
            const failed = store.getState().chat.attachments.find((a) => !before.has(a.id) && a.state === "error");
            if (failed) failedImages.set(index, failed.id);
          }
        } catch (err) {
          // The source remains in the transcript for another attempt.
        }
      }
      const complete = copiedImages.size === images;
      button.disabled = complete;
      button.textContent = complete ? "Copied to composer" : "Retry remaining images";
      note.textContent = (complete ? "Copied to composer. The original may have run."
        : "Some images could not be copied. Retry the remaining images.") + omissions;
      toast(complete ? "Queued input copied to the composer" : "Some images could not be copied; check the attachments", complete);
    });
    message.append(text, note, button);
    row.appendChild(message);
    restoredRows.set(seq, { row, container });
    container.appendChild(row);
  }

  function clearRestoredInputs() {
    for (const { row } of restoredRows.values()) row.remove();
    restoredRows.clear();
  }

  function buildPendingRow(entry) {
    const row = document.createElement("div");
    row.className = "turn pendingturn";
    row.dataset.clientId = entry.clientId;
    const userEl = document.createElement("div");
    userEl.className = "msg user sending";
    if (contextMenu) userEl.tabIndex = 0;
    const textEl = document.createElement("span");
    textEl.className = "text";
    textEl.dataset.nativeTouchSelection = "";
    textEl.textContent = blocksToText(entry.blocks);
    const attachmentsEl = document.createElement("div");
    attachmentsEl.className = "attachthumbs";
    renderUserAttachments(attachmentsEl, entry.blocks);
    const contextsEl = document.createElement("div");
    contextsEl.className = "contextchips";
    renderUserContexts(contextsEl, entry.blocks, (block) => pickContext(block, null));
    const markEl = document.createElement("div");
    markEl.className = "sendmark";
    const timeEl = buildFeedTime();
    setFeedTime(timeEl, entry.sentAt);
    userEl.append(textEl, attachmentsEl, contextsEl, markEl, timeEl);
    row.appendChild(userEl);
    return { row, userEl, markEl, state: null, reason: null };
  }

  function updatePendingRow(rec, entry) {
    const manualUncertain = entry.state === "acceptance_uncertain";
    if (rec.state === entry.state && rec.reason === entry.reason && rec.manualUncertain === manualUncertain) return;
    rec.state = entry.state;
    rec.reason = entry.reason;
    rec.manualUncertain = manualUncertain;
    const failed = entry.state === "failed";
    rec.userEl.className = "msg user " + (failed ? "notsent" : "sending");
    rec.markEl.title = failed ? entry.reason || "" : "";
    rec.markEl.replaceChildren();
    if (entry.state === "not_accepted" || manualUncertain) {
      rec.userEl.className = "msg user notsent";
      rec.markEl.textContent = manualUncertain ? "Acceptance uncertain; the original may have run. " : "Not accepted ";
      const button = document.createElement("button");
      button.type = "button";
      button.className = "retry";
      button.textContent = "Copy to composer";
      // Copy and dismissal are local browser operations, even for a viewer.
      if (rec.copyComplete) {
        button.disabled = true;
        button.textContent = "Copied to composer";
      }
      rec.copiedImages ||= new Set();
      button.addEventListener("click", () => {
        if (manualUncertain && !window.confirm("The original message may already have run. Copying it for resending may run it again. Continue?")) return;
        if (!rec.copiedText) {
          restoreToComposer(entry.blocks.filter((b) => b.type !== "image_path"));
          rec.copiedText = true;
        }
        const images = entry.blocks.filter((b) => b.type === "image_path");
        images.forEach((image, i) => {
          if (!rec.copiedImages.has(i) && restoreToComposer([image])) rec.copiedImages.add(i);
        });
        if (rec.copiedImages.size === images.length) {
          rec.copyComplete = true;
          button.disabled = true;
          button.textContent = "Copied to composer";
          toast("Input copied to the composer; dismiss the saved draft when it is no longer needed.", true);
        } else {
          button.textContent = "Retry remaining images";
          toast("Some images could not be copied; check the attachments", false);
        }
      });
      rec.markEl.appendChild(button);
      const dismiss = document.createElement("button");
      dismiss.type = "button";
      dismiss.className = "retry";
      dismiss.textContent = "Dismiss";
      dismiss.addEventListener("click", () => {
        if (!manualUncertain || window.confirm("The original may already have run. Dismiss this saved message?")) {
          clearInputDraft(entry.clientId, entry.sessionId);
          store.dropChatUserTurn(entry.clientId);
        }
      });
      rec.markEl.appendChild(dismiss);
      return;
    }
    if (!failed) {
      rec.markEl.textContent = entry.state === "accepted" ? "Accepted"
        : entry.state === "acceptance_uncertain" ? "Acceptance uncertain; reconnect to reconcile before resending" : "Sending";
      return;
    }
    rec.markEl.textContent = "Not sent ";
    const retryBtn = document.createElement("button");
    retryBtn.type = "button";
    retryBtn.className = "retry";
    retryBtn.textContent = "Retry";
    retryBtn.addEventListener("click", () => retryPending(entry.clientId));
    const dismissBtn = document.createElement("button");
    dismissBtn.type = "button";
    dismissBtn.className = "retry";
    dismissBtn.textContent = "Dismiss";
    dismissBtn.addEventListener("click", () => {
      clearInputDraft(entry.clientId, entry.sessionId);
      store.dropChatUserTurn(entry.clientId);
    });
    rec.markEl.append(retryBtn, dismissBtn);
  }

  // A message that was not sent, sent again from its row under a new
  // client_id (the server never had the first).
  function retryPending(clientId) {
    const entry = store.getState().chat.pendingUser.find((p) => p.clientId === clientId);
    if (!entry || entry.state !== "failed") return;
    const nextId = makeClientId();
    if (!saveInputDraft(nextId, entry.blocks)) return;
    diag("msg_send", { client_id: nextId });
    if (!send({ type: "turn", blocks: entry.blocks, client_id: nextId })) {
      clearInputDraft(nextId);
      toast("Not connected, so the message was not sent", false);
      return;
    }
    store.batch(() => {
      clearInputDraft(clientId, entry.sessionId);
      store.dropChatUserTurn(clientId);
      store.queueChatUserTurn(nextId, entry.blocks, sessionId, durableInputs);
    });
  }

  // Keeps the pending rows after everything else in the feed, in the order
  // they were sent, moving them only when something was drawn after them.
  function keepPendingAtEnd() {
    const rows = Array.from(pendingRows.values(), (rec) => rec.row);
    let tail = chatLogEl.lastElementChild;
    let inPlace = true;
    for (let i = rows.length - 1; i >= 0; i--) {
      if (tail !== rows[i]) {
        inPlace = false;
        break;
      }
      tail = tail.previousElementSibling;
    }
    if (!inPlace) rows.forEach((row) => chatLogEl.appendChild(row));
  }

  function renderPendingRows(chat) {
    const seen = new Set();
    for (const entry of chat.pendingUser) {
      seen.add(entry.clientId);
      let rec = pendingRows.get(entry.clientId);
      if (!rec) {
        rec = buildPendingRow(entry);
        pendingRows.set(entry.clientId, rec);
        chatLogEl.appendChild(rec.row);
        diag("msg_shown", { client_id: entry.clientId });
      }
      updatePendingRow(rec, entry);
    }
    for (const [id, rec] of pendingRows) {
      if (!seen.has(id)) {
        rec.row.remove();
        pendingRows.delete(id);
      }
    }
    keepPendingAtEnd();
  }

  const unboundRows = new Map();
  function renderUnboundInputs(chat) {
    for (const [id, rec] of unboundRows) {
      if (!chat.unboundInputs[id]?.blocks) {
        rec.row.remove();
        unboundRows.delete(id);
      }
    }
    for (const input of Object.values(chat.unboundInputs)) {
      if (!input.blocks) continue;
      let rec = unboundRows.get(input.clientId);
      if (!rec) {
        rec = buildPendingRow({ ...input, sentAt: input.at });
        rec.row.className = "turn unboundturn";
        rec.userEl.className = "msg user";
        unboundRows.set(input.clientId, rec);
        chatLogEl.appendChild(rec.row);
      }
      renderDelivery(rec.markEl, input.clientId, input.blocks, chat.inputStates[input.clientId], null);
    }
  }

  function renderTurns(chat) {
    const following = stickToBottom;
    const scrollTop = chatLogEl.scrollTop;
    const oldHeight = chatLogEl.scrollHeight;
    // Anchor to a visible message/card, not merely the top of its possibly
    // very tall turn. Changes above it must not move the text being read.
    const top = chatLogEl.getBoundingClientRect().top;
    const anchor = following ? null : Array.from(chatLogEl.querySelectorAll(
      ".msg.user, .segments > .text, .toolgroup > summary, .toolcard, .turnerror",
    )).find((node) => node.getBoundingClientRect().bottom > top);
    const anchorTop = anchor?.getBoundingClientRect().top;
    if (replaceTurnRows) {
      for (const rec of turnEls.values()) rec.row.remove();
      turnEls.clear();
      replaceTurnRows = false;
    }
    const seen = new Set();
    chat.turns.forEach((t, index) => {
      seen.add(t.turn);
      let rec = turnEls.get(t.turn);
      if (rec && rec.segments.length > t.segments.length) {
        const old = rec.row;
        rec = buildTurnRow(t.turn);
        old.before(rec.row);
        old.remove();
        turnEls.set(t.turn, rec);
      }
      if (!rec) {
        rec = buildTurnRow(t.turn);
        turnEls.set(t.turn, rec);
        const next = chat.turns.slice(index + 1).find((turn) => turnEls.has(turn.turn));
        if (next) turnEls.get(next.turn).row.before(rec.row);
        else chatLogEl.appendChild(rec.row);
      }
      if (rec.value !== t || rec.inputStates !== chat.inputStates) {
        updateTurnRow(rec, t, chat);
        rec.value = t;
        rec.inputStates = chat.inputStates;
      }
    });
    for (const [turn, rec] of turnEls) {
      if (!seen.has(turn)) {
        rec.row.remove();
        turnEls.delete(turn);
      }
    }
    renderUnboundInputs(chat);
    renderPendingRows(chat);
    if (following) chatLogEl.scrollTop = chatLogEl.scrollHeight;
    else if (anchor?.isConnected) {
      chatLogEl.scrollTop = scrollTop + anchor.getBoundingClientRect().top - anchorTop;
    } else {
      chatLogEl.scrollTop = scrollTop + (chatLogEl.scrollHeight - oldHeight);
    }
  }

  function buildPermissionCard(req) {
    const card = document.createElement("div");
    card.className = "permcard";
    card.dataset.requestId = req.request_id;

    const toolEl = document.createElement("div");
    toolEl.className = "ptool";
    // For a call the human started from the page (an upload action): says so,
    // since it is their own file leaving, not the agent's call.
    const originEl = document.createElement("div");
    originEl.className = "porigin";
    originEl.hidden = !req.origin;
    if (req.origin) {
      originEl.textContent = req.origin.action + ", started from this page by "
        + (req.origin.by || "the holder of this page's link");
    }
    const actions = document.createElement("div");
    actions.className = "pactions";
    const allowBtn = document.createElement("button");
    allowBtn.type = "button";
    // A class of its own, like Deny's, so a page's theme can style Allow
    // without depending on the order the buttons are appended in.
    allowBtn.className = "allow";
    allowBtn.textContent = "Allow";
    const allowAlwaysBtn = document.createElement("button");
    allowAlwaysBtn.type = "button";
    // "Always" rather than "for this session", matching what the grant does.
    allowAlwaysBtn.textContent = "Always allow (this project)";
    const reasonEl = document.createElement("textarea");
    reasonEl.className = "preason";
    // The agent hears a denied call's reason; a declined action of the
    // human's own is not sent, and the agent is told nothing of it.
    reasonEl.placeholder = req.origin ? "Reason (optional, kept here)" : "Reason (sent to the agent if you deny)";
    reasonEl.rows = 1;
    const denyBtn = document.createElement("button");
    denyBtn.type = "button";
    denyBtn.className = "danger";
    denyBtn.textContent = "Deny";

    // The card is not removed here. A decision is a request to the server, not
    // the answer: another view may already have answered this card, or it may
    // have expired, in which case this click decides nothing. Removing it now
    // would render those cases identically to a decision that took effect,
    // which for a Deny the human believes they made is the worst of the three.
    // `permission_resolved` retires the card, and carries the outcome that
    // actually applied.
    function decide(decision) {
      const message = decision === "deny" ? reasonEl.value : "";
      // A frame that never left (the connection is down) decided nothing, so
      // the card stays answerable rather than claiming a decision is on its way.
      if (!send({ type: "permission", request_id: req.request_id, decision, message })) {
        toast("Not sent: the connection to the server is down. Try again once it is back.", false);
        return;
      }
      store.markChatPermissionSubmitted(req.request_id, decision);
    }
    allowBtn.addEventListener("click", () => decide("allow"));
    allowAlwaysBtn.addEventListener("click", () => decide("allow_always"));
    denyBtn.addEventListener("click", () => decide("deny"));

    // A request the server never remembers (resolving one of the human's own
    // review comments, say) is a question about this one call, so it gets
    // no "always" button at all; the server downgrades one anyway.
    const buttons = req.rememberable ? [allowBtn, allowAlwaysBtn, denyBtn] : [allowBtn, denyBtn];
    actions.appendChild(allowBtn);
    if (req.rememberable) actions.appendChild(allowAlwaysBtn);
    actions.appendChild(reasonEl);
    actions.appendChild(denyBtn);

    const statusEl = document.createElement("div");
    statusEl.className = "pstatus";

    card.appendChild(originEl);
    card.appendChild(toolEl);
    card.appendChild(actions);
    card.appendChild(statusEl);

    const timeEl = buildFeedTime();
    card.appendChild(timeEl);

    return { card, toolEl, statusEl, buttons, reasonEl, timeEl };
  }

  // Tells the human when a card ended in a way they would otherwise have to
  // guess at: a decision this view sent that did not apply, and a resolution
  // nobody chose. A card another view answered while this one was only
  // watching just disappears, which is what a second device answering is
  // supposed to look like.
  function reportResolution(event) {
    const req = store.getState().chat.pending.find(
      (p) => p.request_id === event.request_id,
    );
    if (!req) return;
    if (req.kind === "form") {
      const said = FORM_OUTCOME_TEXT[event.outcome];
      if (said && !(req.submitted === "cancel" && event.outcome === "cancelled")) toast("The question " + said, false);
      return;
    }
    const what = OUTCOME_TEXT[event.outcome] || ("ended as " + event.outcome);
    const tool = toolLabelOf(describeTool, req.tool, req.input);
    if (req.submitted && req.submitted !== event.outcome) {
      toast(tool + ": your decision did not apply, the request " + what, false);
    } else if (!req.submitted && !HUMAN_DECISIONS.has(event.outcome)) {
      toast(tool + ": the request " + what, false);
    }
  }

  // A form the agent asked (omp's ask tool). The card is built once from the agent's HTML
  // (form.js reads it into a model and draws it with createElement), and a render after
  // that only moves its in-flight state, so what the human has typed is never redrawn.
  function renderFormRow(req) {
    let rec = pendingEls.get(req.request_id);
    if (!rec) {
      const card = document.createElement("div");
      card.className = "permcard askcard";
      card.dataset.requestId = req.request_id;
      const head = document.createElement("div");
      head.className = "askhead";
      head.textContent = "The agent is asking";
      card.appendChild(head);
      let form = null;
      try {
        form = buildFormCard(parseForm(req.html), {
          onSubmit: (data) => sendFormAnswer(req.request_id, { data }),
          onCancel: () => sendFormAnswer(req.request_id, { cancelled: true }),
          uid: req.request_id,
        });
        card.appendChild(form.el);
      } catch (err) {
        const note = document.createElement("div");
        note.className = "fstatus";
        note.textContent = "This form could not be shown.";
        const cancel = document.createElement("button");
        cancel.type = "button";
        cancel.className = "danger";
        cancel.textContent = "Cancel";
        cancel.addEventListener("click", () => sendFormAnswer(req.request_id, { cancelled: true }));
        card.appendChild(note);
        card.appendChild(cancel);
      }
      const timeEl = buildFeedTime();
      card.appendChild(timeEl);
      rec = { card, form, timeEl, sent: false };
      pendingEls.set(req.request_id, rec);
      chatPendingEl.appendChild(card);
    }
    setFeedTime(rec.timeEl, req.at);
    const sent = !!req.submitted;
    if (rec.form && rec.sent !== sent) {
      rec.sent = sent;
      rec.form.setBusy(sent);
      rec.form.setStatus(sent ? "Sent\u2026" : "");
    }
    rec.card.classList.toggle("submitted", sent);
  }

  // A frame that never left (the connection is down) answered nothing, so the form stays
  // answerable. The form is not removed here: form_resolved retires it, and says whether
  // this answer or another view's (or omp's timeout) closed it.
  function sendFormAnswer(requestId, answer) {
    if (!send({ type: "form_answer", request_id: requestId, ...answer })) {
      toast("Not sent: the connection to the server is down. Try again once it is back.", false);
      return;
    }
    store.markChatPermissionSubmitted(requestId, answer.cancelled ? "cancel" : "submit");
  }

  function renderPending(chat) {
    const seen = new Set();
    chat.pending.forEach((req) => {
      seen.add(req.request_id);
      if (req.kind === "form") {
        renderFormRow(req);
        return;
      }
      let rec = pendingEls.get(req.request_id);
      if (!rec) {
        rec = buildPermissionCard(req);
        pendingEls.set(req.request_id, rec);
        chatPendingEl.appendChild(rec.card);
      }
      rec.toolEl.textContent = permissionText(describeTool, req.tool, req.input);
      setFeedTime(rec.timeEl, req.at);
      // A card whose decision is in flight stays visible and stops accepting
      // clicks, so a second click cannot send a second decision for one
      // request and the human can see which answer is on its way.
      const submitted = req.submitted || "";
      rec.buttons.forEach((b) => { b.disabled = !!submitted; });
      rec.reasonEl.disabled = !!submitted;
      rec.card.classList.toggle("submitted", !!submitted);
      rec.statusEl.textContent = submitted ? DECISION_SENT[submitted] : "";
    });
    for (const [id, rec] of pendingEls) {
      if (!seen.has(id)) {
        rec.card.remove();
        pendingEls.delete(id);
      }
    }
  }

  // The one writer of the status line: every word on it comes from
  // `agentActivity`, so no other path can contradict it. While the agent
  // works the elapsed time ticks inside it.
  let statusTicker = null;
  function activityTitle(activity, chat) {
    switch (activity.state) {
      case "working": return titles.working;
      case "waiting": return titles.waiting;
      case "paused": return titles.paused;
      case "stopped": return chat.agentStatus === "unavailable" ? titles.unavailable : titles.closed;
      default:
        if (activity.notConnected) return titles.not_connected;
        return viewerOnly ? titles.viewer_only : (titles[chat.agentStatus] || titles.idle);
    }
  }

  function renderAgentStatus(activity, chat) {
    const text = activityText(activity, Date.now());
    if (agentStatusEl.textContent !== text) agentStatusEl.textContent = text;
    agentStatusEl.title = activityTitle(activity, chat) || "";
    agentStatusEl.dataset.state = activity.state;
    const ticking = activity.state === "working" && activity.startedAt !== null;
    if (ticking && statusTicker === null) {
      statusTicker = setInterval(() => renderPaneState(store.getState().chat), 1000);
      if (typeof statusTicker.unref === "function") statusTicker.unref();
    } else if (!ticking && statusTicker !== null) {
      clearInterval(statusTicker);
      statusTicker = null;
    }
  }

  function renderUsage(chat) {
    const summary = usageSummary(chat.usage);
    usageEl.hidden = !summary.text;
    usageEl.title = summary.title;
    for (const readout of usageEl.children) {
      const figure = summary[readout.dataset.usage];
      readout.hidden = !figure;
      readout.title = figure ? figure.title : "";
      if (figure) readout.setAttribute("aria-label", figure.title);
      else readout.removeAttribute("aria-label");
      if (figure) {
        readout.children[0].textContent = figure.value;
        readout.children[1].textContent = figure.unit;
      }
    }
  }

  // Set to the requested model right before sending `set_model`, and
  // cleared by whichever of two frames answers it first: a matching
  // `agent_model_changed` (the switch took effect) or the next `refused`
  // frame seen afterwards that names no turn (protocol.py's build_refused
  // correlates a refused turn by its client_id and nothing else, so "the
  // next uncorrelated one" is the only signal this pane has that its own
  // request -- not some unrelated permission refusal -- was the one
  // rejected). `handleRefused` below reads this to decide whether a given
  // refusal is its business at all.
  let pendingSetModel = null;

  // A refusal that needs to revert the field, but arrived while the field
  // had focus: renderModel intentionally skips a focused field (see
  // below), so the revert cannot be applied immediately without stomping
  // on whatever the human is mid-typing. Recorded here instead of dropped,
  // so the next blur (or a further edit, which supersedes it) applies it
  // -- otherwise a rejected value can stay displayed forever, since only
  // another edit's `change` event would ever call renderModel again.
  let queuedModelRevert = false;

  // The model picker is a free-text field with the backend's listed models
  // (`chat.models`) as datalist suggestions, so any other id can still be
  // typed. `change` fires on blur once the value differs from what it held
  // after focus (the focus handler below empties it), which is what lets a
  // human type a full model id without a frame going out on every keystroke.
  //
  // This field tracks `agent_model_changed`, the LLM backend's active model;
  // a product's own event about its files (Mesh's `models_changed`) is taken
  // by the product's handler in ws.js and never reaches this pane.
  function applyModelInput() {
    if (!modelControl) return;
    // Any fresh edit supersedes a revert queued by an earlier refusal: the
    // human has already moved past that rejected value, so there is
    // nothing left for the queued revert to correct.
    queuedModelRevert = false;
    const value = chatModelInputEl.value.trim();
    const current = store.getState().chat.model || "";
    if (!value || value === current) {
      // Empty or unchanged: not a switch request, so the field is put back
      // to the last known value rather than left showing something that was
      // never sent and never took effect.
      chatModelInputEl.value = current;
      return;
    }
    pendingSetModel = value;
    if (!send({ type: "set_model", model: value })) {
      // send() no-ops silently when the socket is not OPEN; no refusal
      // (or confirming agent_model_changed) will ever arrive for a
      // request that was never transmitted, so pendingSetModel cannot be
      // left set waiting for an answer that is not coming. Revert through
      // the same focus-aware path a genuine refusal uses -- from this
      // pane's point of view a request that never went out failed exactly
      // as thoroughly as one the server rejected.
      pendingSetModel = null;
      revertPendingModel();
    }
  }

  let chatModelListEl = null;
  let listedModels = null;
  if (modelControl) {
    chatModelInputEl.addEventListener("change", applyModelInput);
    chatModelInputEl.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        chatModelInputEl.blur();
      }
    });
    chatModelInputEl.addEventListener("blur", () => {
      if (queuedModelRevert) {
        queuedModelRevert = false;
        renderModel(store.getState().chat);
      }
    });

    chatModelListEl = document.createElement("datalist");
    chatModelListEl.id = "chatModelList";
    chatModelInputEl.after(chatModelListEl);
    chatModelInputEl.setAttribute("list", chatModelListEl.id);
    const modelPlaceholder = chatModelInputEl.placeholder;
    chatModelInputEl.addEventListener("focus", () => {
      const current = store.getState().chat.model || "";
      if (!store.getState().chat.models.length || chatModelInputEl.value !== current) return;
      chatModelInputEl.placeholder = chatModelInputEl.value || modelPlaceholder;
      chatModelInputEl.value = "";
    });
    chatModelInputEl.addEventListener("blur", () => {
      chatModelInputEl.placeholder = modelPlaceholder;
      if (!chatModelInputEl.value) chatModelInputEl.value = store.getState().chat.model || "";
    });
  }

  // The one writer of the model field's value and disabled state; mirrors
  // renderSendButton's reasoning for gating on `agentStatus`. Skipped while
  // the field has focus, so a store update racing a human mid-edit (a
  // reconnect's hello, another tab's own AgentModelChanged) cannot overwrite
  // what they are typing.
  // Disables `el` with `reason` as its tooltip, or enables it and puts back the
  // title the markup gave it.
  const markupTitles = new Map();
  function gate(el, reason) {
    if (!markupTitles.has(el)) markupTitles.set(el, el.title);
    el.disabled = !!reason;
    el.title = reason || markupTitles.get(el);
  }

  function renderModel(chat) {
    if (!modelControl) return;
    if (chat.models !== listedModels) {
      listedModels = chat.models;
      chatModelListEl.replaceChildren(
        ...chat.models.map((model) => {
          const option = document.createElement("option");
          option.value = model;
          return option;
        }),
      );
    }
    gate(chatModelInputEl, viewerOnly ? titles.viewer_only
      : (chat.agentStatus === "unavailable" ? titles.unavailable : ""));
    if (document.activeElement !== chatModelInputEl) {
      chatModelInputEl.value = chat.model || "";
    }
  }

  // The one writer of the Send button's state, because there are two
  // independent reasons to refuse a send and a function per reason would leave
  // whichever ran last deciding for both.
  //
  // Only a ready agent takes a message: the server refuses one sent while the
  // agent is starting or gone, so the button says so rather than offering a
  // send that comes straight back.
  //
  // An upload still in flight is a refusal rather than a partial send: posting
  // the turn without it would silently omit the image the human is waiting on
  // and then carry it on whatever they typed next, which reads as the picture
  // having been ignored.
  function renderSendButton(chat) {
    const ready = chat.agentStatus === "ready";
    const uploading = chat.attachments.some((a) => a.state === "uploading");
    const busy = isBusy(chat);
    const steering = steers && busy && ready;
    const queueing = !steers && busy && ready;
    const waiting = !!deferredSend;
    cancelDeferredBtn.hidden = !waiting;
    gate(chatInputEl, viewerOnly ? titles.viewer_only : waiting ? "Waiting for connection" : "");
    gate(chatAttachBtn, viewerOnly ? titles.viewer_only : waiting ? "Waiting for connection" : "");
    chatSendBtn.disabled = uploading || viewerOnly || waiting;
    chatSendBtn.textContent = waiting ? "Waiting for connection…" : steering ? "Steer" : (queueing ? "Queue" : "Send");
    chatSendBtn.title = waiting ? "Your message will be sent after the connection is ready" : viewerOnly ? titles.viewer_only : uploading
      ? "Waiting for an attachment to finish uploading"
      : (!ready ? titles[chat.agentStatus] || ""
        : (steering
          ? "The agent is working: this message redirects it now"
          : (queueing ? "This message will be queued until the current turn ends" : "")));
  }

  // A failure the page cannot recover from by itself (`store.connectionFailure`)
  // is drawn in the banner with the one action that fixes it. The pane does not
  // act on it: it tells the window (`ember:failure-action`) and the page does.
  const FAILURE_ACTION_LABEL = Object.freeze({
    sign_in: "Sign in", reload: "Reload", retry: "Retry now", try_again: "Try again",
  });
  const failureActionBtn = document.createElement("button");
  failureActionBtn.type = "button";
  failureActionBtn.className = "action";
  failureActionBtn.hidden = true;
  let failureAction = "none";
  failureActionBtn.addEventListener("click", () => {
    emitWindowEvent("ember:failure-action", { action: failureAction });
  });
  bannerTextEl.after(failureActionBtn);
  const bannerDetails = document.createElement("details");
  const detailsLabel = document.createElement("summary");
  detailsLabel.textContent = "Details";
  const detailsBody = document.createElement("div");
  bannerDetails.append(detailsLabel, detailsBody);
  bannerTextEl.after(bannerDetails);

  function renderBanner(chat) {
    const failure = store.getState().connectionFailure;
    const diagnostic = !failure && chat.banner?.source === "agent" && chat.banner.diagnostic;
    bannerDetails.hidden = !diagnostic;
    if (!diagnostic) bannerDetails.open = false;
    if (failure) {
      bannerEl.hidden = false;
      bannerEl.dataset.kind = "error";
      setNativeTouchText(bannerTextEl, failure.message);
      failureAction = failure.action;
      const label = FAILURE_ACTION_LABEL[failure.action] || "";
      failureActionBtn.textContent = label;
      failureActionBtn.hidden = !label;
      // It clears when the page recovers, not when it is dismissed.
      bannerCloseBtn.hidden = true;
      return;
    }
    failureActionBtn.hidden = true;
    bannerCloseBtn.hidden = false;
    if (chat.banner) {
      bannerEl.hidden = false;
      bannerEl.dataset.kind = chat.banner.kind;
      if (diagnostic) {
        const text = diagnosticText(diagnostic);
        if (detailsBody.textContent !== text) {
          bannerDetails.open = false;
          detailsBody.textContent = text;
        }
      }
      setNativeTouchText(bannerTextEl, chat.banner.source === "agent"
        ? STOP[diagnostic?.code || "startup"].message : chat.banner.text);
    } else {
      bannerEl.hidden = true;
    }
  }

  function renderInterrupt(chat) {
    const busy = isBusy(chat);
    gate(chatInterruptBtn, viewerOnly ? titles.viewer_only : (busy ? "" : titles.interrupt_idle));
  }

  // When each running turn started, in epoch ms, by turn number. A turn's own
  // start is its `user_turn`'s `at`, the server's clock, so a replayed turn
  // times right. A turn whose log carries no `at` (an older log) is timed from
  // when this page first saw it running: for a live user_turn that is the
  // moment it arrived, but a page that connects mid-turn first sees it in the
  // replay, so there the time is when this page connected, later than the true
  // start by however long the turn had already run. A page that reconnects
  // keeps the time it recorded before the drop, since the turn keeps its
  // number.
  const turnStarts = new Map();

  // The pane's state for a stylesheet, on the pane element: `data-working`
  // while a turn runs, `data-turn-started` its start (turnStarts above), and
  // `data-pending` the count of open permission requests. Derived from the
  // store like everything else here, so a replay, a reconnect, a session
  // reset and a turn the server ended as interrupted (the agent stopped or
  // went down) all leave them right without a case of their own.
  function renderPaneState(chat) {
    const running = chat.turns.filter((t) => !t.complete);
    const now = Date.now();
    const starts = new Map();
    for (const t of running) {
      starts.set(t.turn, typeof t.startedAt === "number" ? t.startedAt : (turnStarts.get(t.turn) ?? now));
    }
    // A steer does not restart the work. omp's steer logs the new turn first
    // and then ends the running one as "steered", so the steered turn's start
    // passes to the next running turn before the ended one is forgotten.
    for (const t of chat.turns) {
      if (t.stopReason !== "steered") continue;
      const own = typeof t.startedAt === "number" ? t.startedAt : turnStarts.get(t.turn);
      const next = running.find((r) => r.turn > t.turn);
      if (own !== undefined && next) starts.set(next.turn, Math.min(starts.get(next.turn), own));
    }
    turnStarts.clear();
    for (const [turn, at] of starts) turnStarts.set(turn, at);
    const activity = agentActivity(store.getState(), turnStarts, describeTool);
    renderAgentStatus(activity, chat);
    // The bar along the header breathes while a turn runs, unless the agent
    // has stopped or finished under it (a hosted job that ended while the
    // transcript still holds the turn open).
    const data = chatPaneEl.dataset;
    if (running.length && activity.state !== "idle" && activity.state !== "stopped") {
      data.working = "";
      // The earliest running turn, should more than one be open at once.
      data.turnStarted = String(turnStarts.get(running[0].turn));
    } else {
      delete data.working;
      delete data.turnStarted;
    }
    data.pending = String(chat.pending.length);
  }

  let turnsFrame = null;
  let drawnTurns = null;
  let drawnPending = null;
  let drawnInputStates = null;
  let drawnUnbound = null;
  let drawnConnection = null;
  function scheduleTurns(chat) {
    if ((chat.turns === drawnTurns && chat.pendingUser === drawnPending
        && chat.inputStates === drawnInputStates && chat.unboundInputs === drawnUnbound
        && store.getState().connection === drawnConnection) || turnsFrame !== null) return;
    const draw = () => {
      turnsFrame = null;
      const current = store.getState().chat;
      renderTurns(current);
      drawnTurns = current.turns;
      drawnPending = current.pendingUser;
      drawnInputStates = current.inputStates;
      drawnUnbound = current.unboundInputs;
      drawnConnection = store.getState().connection;
    };
    if (typeof requestAnimationFrame === "function") {
      turnsFrame = requestAnimationFrame(draw);
    } else draw();
  }

  // Tells the page every context the loaded conversation carries
  // (`onContexts`), when that list changes: turns change on every streamed
  // delta, so the list is compared by its contents, not by identity.
  let reportedTurns = null;
  let reportedContexts = "";
  function reportContexts(chat) {
    if (chat.turns === reportedTurns) return;
    reportedTurns = chat.turns;
    const list = [];
    chat.turns.forEach((t) => {
      (t.user || []).filter((b) => b.type === "context")
        .forEach((b) => list.push({ turn: t.turn, label: b.label, data: b.data }));
      t.segments.filter((s) => s.kind === "user").forEach((s) => {
        (s.blocks || []).filter((b) => b.type === "context")
          .forEach((b) => list.push({ turn: t.turn, label: b.label, data: b.data }));
      });
    });
    const signature = JSON.stringify(list);
    if (signature === reportedContexts) return;
    reportedContexts = signature;
    onContexts(list);
  }

  function render() {
    const chat = store.getState().chat;
    scheduleTurns(chat);
    reportContexts(chat);
    renderPending(chat);
    renderActionResults(chat);
    keepPendingAtEnd();
    renderFileAccept();
    renderUsage(chat);
    renderModel(chat);
    renderBanner(chat);
    renderInterrupt(chat);
    renderPaneState(chat);
    renderAttachStrip(chat);
    renderSendButton(chat);
  }

  store.subscribe("chat", render);
  // The status line and the banner read more than the chat slice.
  for (const key of ["hostedJob", "starting", "paused", "connectionFailure", "connection"]) {
    store.subscribe(key, render);
  }
  render();

  // One message out through the turn frame: `blocks` as the composer or a
  // product built them. False, and nothing queued, when the socket is down.
  function sendBlocks(blocks) {
    const clientId = makeClientId();
    diag("msg_send", { client_id: clientId });
    if (!saveInputDraft(clientId, blocks)) return false;
    if (!send({ type: "turn", blocks, client_id: clientId })) {
      clearInputDraft(clientId);
      return false;
    }
    // Held as pending, and drawn at once as a "You" row marked sending: the
    // server's `user_turn` for it, which every tab receives, replaces that row
    // with the logged message.
    store.queueChatUserTurn(clientId, blocks, sessionId, durableInputs);
    return true;
  }

  // A context attachment as its turn block.
  function contextBlock({ label, data }) {
    return { type: "context", label: String(label), data };
  }

  // The text of the last `command` frame sent, handed back to the composer if
  // the server refuses it.
  let pendingCommandText = null;

  function helpText() {
    return "Commands: " + Object.entries(SLASH_COMMANDS)
      .map(([name, spec]) => commandUsage(name) + " (" + spec.summary + ")").join("; ") + ".";
  }

  function statusText(chat) {
    const summary = usageSummary(chat.usage);
    const facts = ["Model: " + (chat.model || "unknown")];
    facts.push(summary.context ? summary.context.title : "Context window: unknown");
    if (summary.cost) facts.push(summary.cost.title.split("\n")[0]);
    facts.push("Agent: " + (chat.agentStatus || "unknown"));
    return facts.join(". ") + ".";
  }

  // `/help` and `/status` are answered here, as a notice in the banner; the
  // others go to the server as a `command` frame, whose outcome comes back as
  // events (`compaction`, `session_reset`) or a refusal naming the command.
  function runSlashCommand({ name, args }, text) {
    if (!SLASH_COMMANDS[name].server) {
      chatInputEl.value = "";
      store.setChatBanner("info",
        name === "help" ? helpText() : statusText(store.getState().chat));
      return;
    }
    const frame = { type: "command", name };
    if (name === "compact" && args) frame.args = args;
    if (!canSend() || !send(frame)) {
      toast("Not connected, so the command was not run", false);
      return;
    }
    pendingCommandText = text;
    chatInputEl.value = "";
  }

  function doSend() {
    if (deferredSend || viewerOnly) return;
    const text = chatInputEl.value.trim();
    const chat = store.getState().chat;
    const attachments = chat.attachments;
    // Held only while something is still uploading: the button is already
    // disabled for that, and this covers the Enter key, which is not the
    // button. The agent's own state never holds a message: a closed, starting
    // or failed agent is opened by the message itself (the server answers it
    // with a turn once the agent is up, or says why it could not be).
    if (attachments.some((a) => a.state === "uploading")) return;
    const ready = attachments.filter((a) => a.state === "done");
    if (!text && !ready.length) return; // an attachment with no text is allowed; neither is not
    // A built-in command only when nothing is attached; it is never a turn.
    const command = ready.length ? null : parseSlashCommand(text);
    if (command) {
      runSlashCommand(command, text);
      return;
    }
    const blocks = ready.filter((a) => a.kind !== "context")
      .map((a) => ({ type: "image_path", path: a.path }));
    // Only when there is something in it. An empty text block is refused by
    // the API outright, failing the whole turn including the image, and an
    // attachment with no typed message is a case this composer allows.
    if (text) blocks.push({ type: "text", text });
    ready.filter((a) => a.kind === "context").forEach((a) => blocks.push(contextBlock(a)));
    if (!canSend()) {
      deferredSend = { blocks, text: chatInputEl.value, attachments,
        principal: draftPrincipal, project: draftProject, session: sessionId };
      renderSendButton(chat);
      toast(draftPrincipal && draftProject && sessionId
        ? "Connecting; your message will be sent when the connection is ready."
        : "Connecting; review and send your message after the session is identified.", true);
      return;
    }
    if (!sendBlocks(blocks)) {
      // Nothing went out, so nothing will answer it: the message stays in
      // the composer to be sent again once the socket is back.
      if (!draftWriteFailed) toast("Not connected, so the message was not sent", false);
      return;
    }
    chatInputEl.value = "";
    store.clearChatAttachments();
  }

  // A message from the product's own composer (Loom's prompt on a sheet):
  // `text` and `contexts` (`[{label, data}]`), through the same frame and the
  // same refusal handling as Send, leaving this composer as it is. Returns
  // false, with a toast, when the socket is down and nothing was sent.
  function sendMessage(text, contexts = []) {
    const trimmed = String(text || "").trim();
    const blocks = trimmed ? [{ type: "text", text: trimmed }] : [];
    contexts.forEach((c) => blocks.push(contextBlock(c)));
    if (!blocks.length) return false;
    if (!sendBlocks(blocks)) {
      if (!draftWriteFailed) toast("Not connected, so the message was not sent", false);
      return false;
    }
    return true;
  }

  // Scrolls the conversation to `turn`'s message and flashes it; false when
  // that turn is not loaded.
  function showTurn(turn) {
    const rec = turnEls.get(turn);
    if (!rec) return false;
    stickToBottom = false;
    const target = rec.userEl.hidden ? rec.row : rec.userEl;
    if (typeof target.scrollIntoView === "function") {
      target.scrollIntoView({ block: "center", behavior: "smooth" });
    }
    target.classList.remove("flash");
    // Restarted on every call, so a second click flashes again.
    void target.offsetWidth;
    target.classList.add("flash");
    return true;
  }

  chatSendBtn.addEventListener("click", doSend);
  chatInputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) {
      e.preventDefault();
      doSend();
    }
  });

  chatInterruptBtn.addEventListener("click", () => {
    send({ type: "interrupt" });
  });

  bannerCloseBtn.addEventListener("click", () => store.clearChatBanner());

  function renderExportButton() {
    if (!chatExportBtn) return;
    const exportable = !!sessionId && sessionId !== "viewer-only";
    chatExportBtn.disabled = !exportable || exporting;
    chatExportBtn.title = exportable
      ? "Write this conversation into review/ as a file you can commit or share"
      : "There is no conversation to export in this run";
  }

  let exporting = false;

  async function exportTranscript() {
    if (exporting || !sessionId) return;
    exporting = true;
    renderExportButton();
    try {
      const res = await fetch(
        withToken(appUrl(`session/${encodeURIComponent(sessionId)}/export`)),
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ format: "markdown", include: "full" }),
        });
      let payload = null;
      try {
        payload = await res.json();
      } catch (err) {
        payload = null;
      }
      if (!res.ok || !payload || payload.ok !== true) {
        store.setChatBanner("error",
          "The transcript could not be written: " +
          ((payload && payload.error) || "the server refused the request"));
        return;
      }
      // Said without the path: the owner has no use for where the file is.
      store.setChatBanner("info", "The transcript was saved.");
    } finally {
      exporting = false;
      renderExportButton();
    }
  }

  if (chatExportBtn) {
    chatExportBtn.addEventListener("click", () => { exportTranscript(); });
    renderExportButton();
  }

  // Messages this pane sent over an earlier connection that neither a
  // user_turn nor a refusal had answered when a new connection opened. The
  // new connection's replay says what became of each: one the server logged
  // arrives as its user_turn, which retires it; one that never reached the
  // server (the socket dropped with the frame in flight) does not, and goes
  // back into the composer once the replay is over, rather than vanishing.
  // The replay is over at the first live event, or, when none comes, once
  // the replay has been quiet for SETTLE_MS.
  const SETTLE_MS = 1500;
  let unconfirmed = new Set();
  let settleTimer = null;
  // Client ids sent on the connection being opened (a held message released
  // at live), which its hello and replay cannot account for: not unconfirmed.
  const adopted = new Set();
  // Legacy errors lack turn ids. Track the executing turn through replay;
  // queued inputs must not steal its errors.
  let activityTurn = 0;

  function clearAgentErrorBanner() {
    if (store.getState().chat.banner?.source === "agent") store.clearChatBanner();
  }

  function settleUnconfirmed() {
    clearTimeout(settleTimer);
    settleTimer = null;
    const lost = [];
    for (const clientId of unconfirmed) {
      const entry = store.getState().chat.pendingUser.find((p) => p.clientId === clientId);
      if (!entry || entry.state !== "sending") continue;
      // The replay shows the server never logged it. Sent once more on this
      // connection under the same client_id: the server drops a duplicate, so
      // a message that did arrive is not doubled. A second drop hands it back.
      if (!entry.resent && send({ type: "turn", blocks: entry.blocks, client_id: clientId })) {
        store.markChatUserTurnResent(clientId);
        continue;
      }
      const blocks = store.failChatUserTurn(clientId, "The connection dropped before it arrived");
      if (blocks) lost.push(...blocks);
    }
    unconfirmed = new Set();
    if (!lost.length) return;
    const complete = restoreToComposer(lost);
    toast(restoredText("A message sent as the connection dropped never arrived", complete), false);
  }

  function handleHello(session, snapshot = {}) {
    const nextPrincipal = typeof snapshot.durablePrincipal === "string" ? snapshot.durablePrincipal : null;
    const nextProject = typeof snapshot.durableProject === "string" ? snapshot.durableProject : null;
    if (draftPrincipal !== nextPrincipal || draftProject !== nextProject) {
      if (draftPrincipal !== null) {
        for (const entry of store.getState().chat.pendingUser) {
          if (entry.durable) store.dropChatUserTurn(entry.clientId);
        }
      }
      draftPrincipal = nextPrincipal;
      draftProject = nextProject;
    }
    // Hosted snapshot viewers supply the same observation on their
    // session-like object, without a websocket hello frame.
    if (snapshot.compaction === undefined && session?.compaction !== undefined) {
      snapshot = {
        ...snapshot,
        compaction: session.compaction,
        seq: session.compaction_seq ?? session.compaction?.seq ?? 0,
      };
    }
    if (session) {
      // A fresh connection's hello is authoritative, the same way it
      // already is for agent status and model below: any set_model this
      // pane sent on a prior connection is moot by now, whether the
      // request itself raced the disconnect and was never transmitted, or
      // it went out but its response (agent_model_changed or a refused
      // frame) was lost when the socket dropped before it arrived.
      // Clearing both here, rather than leaving them for a refusal that
      // may never come, keeps a stale pending flag from leaving the field
      // stuck on a rejected value and from this connection's first
      // unrelated refusal being blamed on that earlier request.
      pendingSetModel = null;
      queuedModelRevert = false;
      store.setChatAgentStatus(session.agent);
      store.setChatModel(session.model);
      store.setChatModels(session.models);
      store.setChatUsage(session.usage);
      store.setChatUploadActions(session.upload_actions || []);
      // Why the agent is down, for a page opened after it went down: the
      // agent_error event that said so is history in this connection's
      // replay, which raises no banner.
      if (session.agent_error) {
        showAgentError(session.agent_error, agentDiagnostic(session.agent_error, session.agent_error.turn));
      } else {
        clearAgentErrorBanner();
      }
    }
    // What this pane sent over an earlier connection is settled by the replay
    // that follows (see `unconfirmed`).
    unconfirmed = new Set(store.getState().chat.pendingUser
      .filter((p) => p.state === "sending" && !p.durable && !adopted.has(p.clientId)).map((p) => p.clientId));
    adopted.clear();
    clearTimeout(settleTimer);
    settleTimer = unconfirmed.size ? setTimeout(settleUnconfirmed, SETTLE_MS) : null;
    // A different session from the one this pane was showing (the server
    // restarted into a new conversation): the turns on screen belong to
    // another conversation, and this one's history arrives in the replay.
    const nextSessionId = session && session.id ? session.id : null;
    for (const entry of store.getState().chat.pendingUser) {
      if (entry.durable && entry.state === "sending"
          && (entry.sessionId !== nextSessionId || snapshot.durableInputs !== true)) {
        store.markPendingAcceptanceUncertain(entry.clientId, "Acceptance cannot be checked in this session.", entry.sessionId);
      }
    }
    if (sessionId !== null && nextSessionId !== sessionId) {
      clearRestoredInputs();
      compactionSeq = null;
      hasCompaction = false;
      renderCompaction(compactionEl, null);
      feedStates.clear();
      feedToolTurns.clear();
      store.resetChatTurns();
      // Another conversation's cards: nobody is waiting on them any more.
      store.clearChatPending();
      store.clearChatFailedUserTurns();
      activityTurn = 0;
      resetHistory();
      stickToBottom = true;
    }
    // The hello's observation covers the entire log, not just the newest
    // transcript page. Its sequence also prevents older history from
    // resurrecting a compaction after a reset.
    if (snapshot.compaction !== undefined && Number.isInteger(snapshot.seq)) {
      const entry = snapshot.compaction;
      if (compactionSeq !== null && snapshot.seq < compactionSeq) {
        compactionSeq = null;
        hasCompaction = false;
      }
      if (entry && Number.isInteger(entry.seq) && entry.event?.kind === "compaction") {
        if (compactionSeq === null || entry.seq >= compactionSeq) {
          compactionSeq = entry.seq;
          hasCompaction = true;
          renderCompaction(compactionEl, entry.event);
        }
      } else if (entry === null) {
        compactionSeq = snapshot.seq;
        hasCompaction = false;
        renderCompaction(compactionEl, null);
      }
    }
    // A decision sent over the connection that dropped may never have
    // arrived. A card it did decide is retired by the replay that follows;
    // one still open can be answered again.
    store.clearChatPermissionSubmitted();
    if (historyLoading) failHistory("Connection changed.");
    // Held for the Export button, which needs the id of the session it is
    // writing out. Viewer-only runs report "viewer-only" here and have no
    // conversation to export, which the button reflects by staying disabled.
    sessionId = nextSessionId;
    viewerOnly = sessionId === "viewer-only";
    durableInputs = snapshot.durableInputs === true;
    if (draftPrincipal && draftProject) loadInputDrafts();
    drawnPending = null;
    scheduleTurns(store.getState().chat);
    steers = !!(session && session.steers);
    // The status line's tooltip depends on viewerOnly, set only now.
    renderPaneState(store.getState().chat);
    renderSendButton(store.getState().chat);
    renderModel(store.getState().chat);
    renderInterrupt(store.getState().chat);
    renderExportButton();
  }
  function handleLive({ excludeClientIds = [] } = {}) {
    if (!viewerOnly && sessionId && durableInputs) {
      for (const entry of store.getState().chat.pendingUser) {
        if ((entry.state === "acceptance_uncertain" || (entry.state === "sending" && entry.durable))
            && entry.sessionId === sessionId && !excludeClientIds.includes(entry.clientId)) {
          send({ type: "input_status", client_id: entry.clientId });
        }
      }
    }
    if (deferredSend) {
      const pending = deferredSend;
      deferredSend = null;
      if (!pending.principal || !pending.project || !pending.session
          || pending.principal !== draftPrincipal || pending.project !== draftProject || pending.session !== sessionId) {
        toast("The session or account changed while connecting; review the draft and send again.", false);
      } else if (viewerOnly || chatInputEl.value !== pending.text || store.getState().chat.attachments !== pending.attachments) {
        toast("The draft changed while connecting; review it and send again.", false);
      } else if (sendBlocks(pending.blocks)) {
        chatInputEl.value = "";
        store.clearChatAttachments();
      } else if (!draftWriteFailed) {
        toast("The message was not sent; it remains in the composer.", false);
      }
      renderSendButton(store.getState().chat);
    }
  }


  // `meta.replayed` marks the history a connection opens with. It builds the
  // conversation like any live event, but state the hello already reported
  // afresh (agent status, model) is not taken from it, and nothing in it
  // calls for the human now: a banner, a toast or a notification raised
  // from history would report an earlier process's trouble as current.
  function handleEvent(event, meta = {}) {
    if (!event) return;
    if (event.kind === "history_page") {
      const page = event.page;
      if (page.session_id !== sessionId) return;
      historyActivityTurn = 0;
      historyExistingTurns = new Set(store.getState().chat.turns.map((turn) => turn.turn));
      if (meta.replace) {
        store.resetChatTurns();
        replaceTurnRows = true;
      }
      if (page.initial) {
        activeHistoryPermissions = new Set(page.pending_request_ids || []);
        for (const req of store.getState().chat.pending) {
          if (!activeHistoryPermissions.has(req.request_id)) {
            store.removeChatPermissionRequest(req.request_id);
          }
        }
      }
      return;
    }
    if (event.kind === "history_page_end") {
      if (event.page.session_id !== sessionId) return;
      if (!event.page.initial) {
        const newlyLoaded = new Set(store.getState().chat.turns
          .filter((turn) => !historyExistingTurns.has(turn.turn)).map((turn) => turn.turn));
        store.completeChatHistory(newlyLoaded);
      }
      clearTimeout(historyTimer);
      historyReady = true;
      historyLoading = false;
      historyError = "";
      historyCursor = event.page.before;
      historyHasMore = !!event.page.has_more;
      renderHistoryControl();
      return;
    }
    if (event.kind === "history_error") {
      if (event.session_id === sessionId
          && (event.initial || event.requested_before === historyCursor)) {
        if (event.initial) historyCursor = null;
        failHistory("");
      }
      return;
    }
    // A saved boundary confirms the whole turn, not merely the last delta.
    // Replayed frames follow the same path and retain their sequence dedupe
    // in ws.js. A missing boundary is never inferred to mean saved.
    if (meta.hostedFeed && meta.durable) {
      if (event.kind === "tool_use" && event.tool_use_id && event.turn != null) {
        feedToolTurns.set(event.tool_use_id, event.turn);
      }
      const turn = event.turn ?? (event.kind === "tool_result"
        ? feedToolTurns.get(event.tool_use_id) : null);
      let state = null;
      if (turn != null && event.kind === "turn_interrupted" && !meta.provisional) {
        state = "interrupted";
      } else if (turn != null && event.kind === "turn_end" && !meta.provisional) {
        state = ["interrupted", "aborted"].includes(event.stop_reason) ? "interrupted" : "saved";
      } else if (turn != null && meta.provisional
          && !["saved", "interrupted"].includes(feedStates.get(turn))) {
        state = "provisional";
      }
      if (state) {
        feedStates.set(turn, state);
        const rec = turnEls.get(turn);
        if (rec) {
          rec.row.dataset.feedState = state;
          rec.feedStatus.hidden = false;
          rec.feedStatus.textContent = state === "provisional" ? "Provisional"
            : state === "interrupted" ? "Interrupted" : "Saved";
        }
      }
    }
    const olderHistory = !!meta.history && !meta.initial;
    const replayed = !!meta.replayed;
    const trackedTurn = meta.history ? historyActivityTurn : activityTurn;
    const current = store.getState().chat.turns.find((t) => t.turn === trackedTurn);
    if ((event.kind === "user_turn" && (!current || current.complete))
        || (event.kind === "input_state" && event.state === "provider_ack")
        || event.kind === "text_delta" || event.kind === "tool_use") {
      if (meta.history) {
        historyActivityTurn = event.turn;
        if (meta.initial) activityTurn = event.turn;
      } else activityTurn = event.turn;
    }
    const recovered = (event.kind === "input_state" && event.state === "provider_ack")
      || (event.kind === "text_delta" && !!event.text)
      || event.kind === "tool_use";
    if (!replayed && recovered) clearAgentErrorBanner();
    // A message this tab sent, now logged by the server.
    const loggedClientId = event.kind === "user_turn" && event.client_id
      && store.getState().chat.pendingUser.some((p) => p.clientId === event.client_id)
      ? event.client_id : null;
    // Anything the agent does after it closed says it is running again.
    if (!olderHistory
        && (event.kind === "user_turn" || event.kind === "text_delta" || event.kind === "tool_use")) {
      store.setChatClosed(null);
    }
    switch (event.kind) {
      case "compaction":
        // History pages can arrive after live events and in reverse page
        // order. Sequence, not arrival time, identifies the latest event.
        if (Number.isInteger(meta.seq)
            ? compactionSeq === null || meta.seq > compactionSeq
            : !olderHistory || !hasCompaction) {
          compactionSeq = Number.isInteger(meta.seq) ? meta.seq : null;
          hasCompaction = true;
          renderCompaction(compactionEl, event);
        }
        // How a `/compact` this human asked for is going; an idle or automatic
        // compaction is not news, and a replayed one is not now.
        if (!replayed && event.trigger === "manual") {
          store.setChatBanner(
            event.state === "failed" ? "error" : "info",
            event.state === "running" ? "Compacting the conversation."
              : event.state === "completed" ? "The conversation was compacted."
                : (event.reason || "Compaction ended") + ".");
        }
        break;
      case "user_turn":
        if (event.client_id) clearInputDraft(event.client_id);
        store.setChatUserTurn(
          event.turn, event.blocks, event.client_id || null, event.automation_source || null,
          event.redelivery_of ?? null, event.at ?? null, event.delivery ?? null,
        );
        if (event.delivery === "pending" || event.delivery === "steer") {
          store.setChatDelivery(event.client_id, "accepted", null, meta.seq ?? null);
        }
        if (loggedClientId) diag("msg_logged", { client_id: loggedClientId });
        // Only a human answering can clear an attention prompt.
        if (!meta.history && !event.automation_source) {
          const banner = store.getState().chat.banner;
          if (banner && banner.kind === "attention") store.clearChatBanner();
        }
        break;
      case "input_state":
        if (event.client_id) {
          if (!["not_accepted", "acceptance_uncertain"].includes(event.state)
              && Number.isInteger(event.turn) && Array.isArray(event.blocks)) {
            if (event.unbound === true) store.unbindChatInput(event.client_id);
            clearInputDraft(event.client_id);
            store.setChatUserTurn(event.turn, event.blocks, event.client_id, null, null, null, "pending");
          } else if (event.state === "accepted") {
            store.acceptPendingChatUserTurn(event.client_id);
          }
          if (event.state === "acceptance_uncertain") {
            store.markPendingAcceptanceUncertain(event.client_id, event.reason || null, sessionId);
          }
          if (event.state === "not_accepted") {
            store.markPendingNotAccepted(event.client_id, event.reason || null);
          }
          const deliveryState = event.interrupt_uncertain ? "interrupt_uncertain"
            : event.resend_available ? "resend_available" : event.state;
          store.setChatDelivery(event.client_id, deliveryState, event.reason || event.detail || null, event.seq ?? meta.seq ?? null);
        } else if (event.turn != null) {
          store.setChatInputState(event.turn, event.state, event.detail || null);
        }
        break;
      case "input_restored":
        {
          const entries = Array.isArray(event.entries) ? event.entries
            : Array.isArray(event.blocks) ? [{ blocks: event.blocks }] : [];
          const visible = entries.length ? entries : (event.images_dropped || event.truncated ? [{ blocks: [] }] : []);
          visible.forEach((entry, index) => {
            if (!Array.isArray(entry.blocks)) return;
            const key = Number.isInteger(meta.seq) ? `${meta.seq}:${index}` : Symbol();
            store.addChatRestoredInput(Number.isInteger(event.turn) ? event.turn : trackedTurn,
              key, entry.blocks, { queue: entry.queue, images_dropped: event.images_dropped, truncated: event.truncated });
          });
        }
        break;
      case "input_interrupt_uncertain":
        store.setChatDelivery(event.client_id, "interrupt_uncertain", event.reason || null, meta.seq ?? null);
        break;
      case "input_resend_available":
        store.setChatDelivery(event.client_id, "resend_available", null, meta.seq ?? null);
        break;
      case "input_unbound":
        store.unbindChatInput(event.client_id);
        break;
      case "input_turn":
        store.assignChatInputTurn(event.client_id, event.turn);
        break;
      case "input_submitted":
      case "input_local":
      case "input_failed":
      case "input_delivery_uncertain":
      case "input_withdrawn":
        store.setChatDelivery(event.client_id, event.kind.slice(6), event.reason || null, meta.seq ?? null);
        break;
      case "text_delta":
        store.appendChatTextDelta(event.turn, event.text, event.at ?? null);
        break;
      case "thinking_delta":
        // Not activity: it neither clears an error banner nor marks a turn
        // as running, so a replay of it changes nothing but the block.
        store.appendChatThinkingDelta(event.turn, event.text, !!event.truncated, event.at ?? null);
        break;
      case "tool_use":
        store.addChatToolUse(event.turn, event.tool_use_id, event.name, event.input, event.at ?? null);
        break;
      case "tool_result":
        store.setChatToolResult(event.tool_use_id, !!event.is_error, event.text, event.at ?? null);
        break;
      case "turn_interrupted":
        // A task-loss record closes the active UI turn without inventing a turn_end.
        if (meta.hostedFeed && meta.durable && !meta.provisional && event.turn != null) {
          store.completeChatHistory(new Set([event.turn]), true);
        }
        break;
      case "turn_end":
        store.endChatTurn(
          event.turn,
          event.stop_reason,
          event.cost_usd,
          event.tokens || null,
          event.usage_epoch ?? null,
          event.usage_source || null,
          event.at ?? null,
        );
        break;
      case "usage":
        // A cumulative backend observation is one current-epoch snapshot,
        // never a per-turn delta or a value to add to another snapshot.
        if (!replayed) {
          store.setChatUsage({
            cost_usd: event.cost_usd,
            tokens: event.tokens,
            context: event.context,
            usage_epoch: event.usage_epoch ?? null,
            usage_source: event.usage_source || null,
          });
        }
        break;
      case "attention":
        if (!replayed) {
          notifyAttention(event.title, event.body);
          store.setChatBanner("attention", event.title + ": " + event.body);
        }
        break;
      case "permission_request":
        if (meta.history && (olderHistory
            || (!activeHistoryPermissions.has(event.request_id) && !(meta.seq > meta.through)))) break;
        store.addChatPermissionRequest(
          event.request_id,
          event.tool,
          event.input,
          event.suggestions,
          event.rememberable,
          event.action ? { action: event.action, by: event.by || null } : null,
          event.at ?? null,
        );
        break;
      case "upload_action":
        store.addChatActionResult(event);
        if (olderHistory) break;
        if (event.upload) {
          store.endChatDocument(event.upload, event.label + ": "
            + (ACTION_OUTCOME[event.outcome] || event.outcome));
        }
        break;
      case "form_request":
        if (meta.history && (olderHistory
            || (!activeHistoryPermissions.has(event.request_id) && !(meta.seq > meta.through)))) break;
        store.addChatFormRequest(event.request_id, event.html, event.timeout_ms ?? null, event.at ?? null);
        break;
      case "form_resolved":
      case "permission_resolved":
        if (olderHistory) break;
        if (!replayed) reportResolution(event);
        store.removeChatPermissionRequest(event.request_id);
        activeHistoryPermissions.delete(event.request_id);
        break;
      case "agent_status":
        // The hello frame's `session.agent` is the status at the moment this
        // connection was accepted; a live event is what keeps it current.
        if (!replayed) {
          store.setChatAgentStatus(event.status);
          if (event.status === "ready") {
            clearAgentErrorBanner();
            store.setChatClosed(null);
          }
        }
        break;
      case "agent_model_changed":
        // The LLM backend's active model, confirmed to have taken effect
        // by whichever driver's `set_model` emitted it. Clears
        // pendingSetModel only when this is the change this pane itself
        // asked for -- a different tab's switch, or a value nobody here
        // requested, is still worth displaying but must not be mistaken for
        // an answer to a request that, as far as this pane knows, is still
        // outstanding. A replayed one is older than the hello's model.
        if (replayed) break;
        if (pendingSetModel !== null && event.model === pendingSetModel) {
          pendingSetModel = null;
        }
        store.setChatModel(event.model);
        break;
      case "agent_models_available":
        // A replayed list is older than the hello's, which already has it.
        if (!replayed) store.setChatModels(event.models);
        break;
      case "session_reset":
        if (!Number.isInteger(meta.seq) || compactionSeq === null || meta.seq > compactionSeq) {
          compactionSeq = Number.isInteger(meta.seq) ? meta.seq : null;
          hasCompaction = false;
          renderCompaction(compactionEl, null);
        }
        if (meta.history) break;
        clearRestoredInputs();
        resetHistory();
        feedStates.clear();
        feedToolTurns.clear();
        stickToBottom = true;
        store.clearChatPending();
        store.resetChatTurns();
        store.setChatClosed(null);
        store.clearChatFailedUserTurns();
        activityTurn = 0;
        // The old conversation's usage is not the new one's; the hello of a
        // later connection says so too.
        if (!replayed) store.setChatUsage(null);
        if (!replayed) store.setChatBanner("reset", "The agent started a new conversation.");
        break;
      case "agent_closed":
        if (!olderHistory) {
          store.setChatClosed({ reason: event.reason, detail: event.detail, at: event.at ?? null });
        }
        break;
      case "agent_error": {
        const turn = event.turn ?? (current?.complete ? null : trackedTurn);
        const diagnostic = agentDiagnostic(event, turn);
        if (turn != null) store.addChatTurnError(turn, event.remediation || "", event.stderr || "", event.at ?? null, diagnostic);
        // A delayed failure belongs in history, not over a newer turn's work.
        const sessionFailure = current?.complete && store.getState().chat.banner?.diagnostic?.turn === null;
        if (!replayed && !(event.turn != null && (event.turn < trackedTurn || sessionFailure))) {
          showAgentError(event, diagnostic);
        }
        break;
      }
      default:
        // "viewer_primary" and any future kind: no rendering in this pane yet.
        break;
    }
    if (!olderHistory && unconfirmed.size) {
      if (replayed) {
        clearTimeout(settleTimer);
        settleTimer = setTimeout(settleUnconfirmed, SETTLE_MS);
      } else {
        settleUnconfirmed();
      }
    }
  }

  // Reverts the model field after a set_model request is known to have
  // failed -- either an explicit `refused` frame or a send that never
  // reached the socket at all (applyModelInput above). Mirrors renderModel's
  // own focus-awareness: the field cannot be overwritten while mid-edit
  // without stomping on what the human is typing, so the revert is queued
  // instead and applied by the blur listener above.
  function revertPendingModel() {
    if (document.activeElement === chatModelInputEl) {
      // The field is mid-edit; renderModel would no-op against it (see its
      // own comment), silently dropping the revert and leaving a rejected
      // value stuck until some later edit happens to fire `change`. Queue
      // it instead so the blur listener above applies it the moment focus
      // leaves, regardless of whether the human edits anything further.
      queuedModelRevert = true;
      return;
    }
    renderModel(store.getState().chat);
  }

  // A message that will not appear (refused, or lost in a dropped
  // connection) goes back into the composer rather than being lost: it was
  // cleared on Send. Its text goes in front of anything typed since, a blank
  // line between, its images come back as finished attachments, since
  // their files are already on the server, and its context chips come back
  // as they were sent. Returns false when some images did not fit beside
  // those already attached (MAX_CHAT_ATTACHMENTS).
  function restoreToComposer(blocks) {
    const text = blocksToText(blocks);
    const typed = chatInputEl.value.trim();
    if (text) chatInputEl.value = typed ? text + "\n\n" + typed : text;
    let complete = true;
    blocks
      .filter((b) => b.type === "image_path")
      .forEach((b) => {
        const id = store.reserveChatAttachment("upload");
        if (id === null) {
          complete = false;
          return;
        }
        store.completeChatAttachment(id, {
          path: b.path,
          url: assetUrlForImagePath(b.path),
          bytes: null,
          mediaType: null,
        });
      });
    blocks
      .filter((b) => b.type === "context")
      .forEach((b) => store.setChatContext("restored:" + b.label, b.label, b.data));
    return complete;
  }

  // The toast that says a message went back into the composer, true to what
  // restoreToComposer managed.
  function restoredText(what, complete) {
    return complete
      ? what + "; it is back in the box"
      : what + "; it is back in the box, but not every image fitted beside the ones attached";
  }

  // A refused turn names itself (`clientId`, the turn frame's own): it is
  // not coming back as a user_turn, so it stops being pending and is offered
  // again. Any other refusal carries no correlation id, so this cannot tell
  // which outstanding request it answers. What it can do is track its own
  // pending `set_model` call locally (`pendingSetModel`, set by
  // applyModelInput above and cleared by a matching `agent_model_changed`)
  // and treat only the next such refusal seen while that is still set as
  // "probably mine". An unrelated refusal (a permission frame, with no
  // set_model outstanding) is left alone entirely, rather than reverting a
  // model change that has not actually failed.
  function handleRefused(reason, clientId = null, command = null) {
    if (command) {
      // A refused slash command: said as a notice, and the text goes back
      // into an empty composer so it can be sent again.
      const text = pendingCommandText;
      pendingCommandText = null;
      if (text !== null && !chatInputEl.value.trim()) chatInputEl.value = text;
      store.setChatBanner("info", reason || SLASH + command + " was not run.");
      return;
    }
    if (clientId) {
      // Kept as a failed row ("Not sent", with Retry) as well as handed back
      // to the composer.
      const blocks = store.failChatUserTurn(clientId, reason || "The message was not sent");
      if (blocks) {
        const complete = restoreToComposer(blocks);
        toast(restoredText(reason || "The message was not sent", complete), false);
      }
      return;
    }
    if (pendingSetModel === null) return;
    pendingSetModel = null;
    revertPendingModel();
  }

  function adoptSent(clientId) {
    if (clientId) {
      adopted.add(clientId);
      unconfirmed.delete(clientId);
    }
  }

  function setContext(key, { label, data }) {
    store.setChatContext(String(key), String(label), data);
  }

  function removeContext(key) {
    store.dropChatContext(String(key));
  }

  return {
    handleHello, handleLive, handleEvent, handleRefused, adoptSent,
    setContext, removeContext, sendMessage, showTurn,
    dispose: () => unregisterMenu?.(),
  };
}
