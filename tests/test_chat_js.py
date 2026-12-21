"""The chat pane (``static/chat.js``) run under Node, against a minimal fake
DOM: just enough elements for ``initChat`` to mount and for the composer, the
banner and the toast to be read back.

What these pin is what the human sees at the edges of a connection: why the
agent is down, for a page opened after it went down (the hello, since a
replayed ``agent_error`` raises no banner); and a message that will not
appear, refused or lost in a dropped connection, going back into the
composer in front of whatever was typed since, with a toast saying so. And the
state a stylesheet reads off the pane element (``data-working``,
``data-turn-started``, ``data-pending``) through a turn, its permission
requests, a reconnect, a steer and a mid-turn connect. Turn accounting and
delivery state stay out of the transcript. Same harness as ``test_review_js.py``.
"""

import json
import os
import shutil
import subprocess

import pytest

from annealage_ember import product

STATIC = __import__("pathlib").Path(product.__file__).resolve().parent / "static"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")

HARNESS = r"""
import { pathToFileURL } from "node:url";

globalThis.window = globalThis;
globalThis.location = { hash: "#t=tok", pathname: "/", search: "", protocol: "http:", host: "x" };
globalThis.history = { replaceState() {} };
globalThis.Node = { ELEMENT_NODE: 1 };
globalThis.CSS = { escape: (s) => s };
globalThis.addEventListener = () => {};
const windowEvents = [];
globalThis.dispatchEvent = (event) => { windowEvents.push([event.type, event.detail]); return true; };
const tabStorage = new Map();
globalThis.sessionStorage = {
  get length() { return tabStorage.size; },
  key(i) { return [...tabStorage.keys()][i] ?? null; },
  getItem(k) { return tabStorage.get(k) ?? null; },
  setItem(k, v) { tabStorage.set(k, String(v)); },
  removeItem(k) { tabStorage.delete(k); },
};

class El {
  constructor(tag) {
    this.tagName = tag; this.children = []; this.dataset = {}; this.style = {};
    this.hidden = false; this.textContent = ""; this.value = ""; this.listeners = {};
    this.classList = { add() {}, remove() {}, toggle() {}, contains: () => false };
  }
  get nodeType() { return 1; }
  set textContent(value) {
    this._text = value;
    const node = { nodeType: 3, nodeValue: String(value) };
    node.replaceWith = (replacement) => { this.childNodes[0] = replacement; };
    this.childNodes = value ? [node] : [];
  }
  get textContent() { return this._text; }
  get childElementCount() { return this.children.length; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  appendChild(child) { this.children.push(child); return child; }
  append(...kids) { this.children.push(...kids); }
  remove() { this.removed = true; }
  before(...nodes) { (this.inserted ||= []).push(...nodes); }
  after(...nodes) { (this.inserted ||= []).push(...nodes); }
  replaceChildren(...kids) { this.children = [...kids]; }
  setAttribute(name, value) { (this.attributes ||= {})[name] = value; }
  getAttribute(name) { return this.attributes?.[name] ?? null; }
  removeAttribute(name) { if (this.attributes) delete this.attributes[name]; }
  focus() {}
  scrollIntoView(options) { this.scrollIntoViewOptions = options; }
  getBoundingClientRect() { return this.rect || { top: 0, bottom: 0 }; }
  blur() {}
  querySelector(sel) {
    const find = (el) => {
      for (const c of el.children) {
        if (c.tagName === sel) return c;
        const hit = find(c);
        if (hit) return hit;
      }
      return null;
    };
    return find(this);
  }
  querySelectorAll() { return this.anchorNodes || []; }
  set innerHTML(v) {
    this._html = v;
    if (v.includes("selection-nested-test")) {
      const element = (tagName, childNodes) => ({ nodeType: 1, tagName, childNodes });
      const text = (value) => ({ nodeType: 3, nodeValue: value });
      const prose = text("selection-nested-test");
      const code = text("code");
      const control = text("button");
      const parent = (tag, child) => {
        const el = element(tag, [child]);
        child.replaceWith = (replacement) => { el.childNodes[0] = replacement; };
        return el;
      };
      this.childNodes = [
        element("P", [parent("STRONG", prose)]),
        element("PRE", [parent("CODE", code)]),
        parent("BUTTON", control),
      ];
    }
  }
  get innerHTML() { return this._html || ""; }
}
const byId = new Map();
const el = (id) => { if (!byId.has(id)) byId.set(id, new El("div")); return byId.get(id); };
globalThis.document = {
  nodeType: 9, title: "t", activeElement: null, hasFocus: () => true,
  createElement: (tag) => new El(tag),
  getElementById: el,
  querySelector: (sel) => (sel.startsWith("#") ? el(sel.slice(1)) : null),
  addEventListener() {},
};

const dir = process.argv[2];
const { initChat, usageSummary, agentActivity, parseSlashCommand } = await import(pathToFileURL(dir + "/chat.js").href);
const { store } = await import(pathToFileURL(dir + "/store.js").href);

const sent = [];
let online = true;
let canSendNow = true;
const describeTool = (name, input) => (name === "mcp__loom__edit_file"
  ? { label: "Editing the circuit", detail: `Edit the circuit (part ${input.ref})` }
  : name === "supervisor_stage_review"
    ? { label: "Starting a stage review", detail: "Reviewing Controller, Ethernet and root." }
    : undefined);
const chat = initChat({ describeTool, canSend: () => canSendNow, send: (frame) => { if (!online) return false; sent.push(frame); return true; } });
const input = el("chatInput");
const sendMessage = (text) => { input.value = text; el("chatSend").listeners.click[0](); };
const out = {};
// Before any hello nothing has said the agent is starting: signed out, refused
// or just not up yet reads "Not connected", with or without a failure banner.
const statusNow = () => ({ text: el("agentStatus").textContent, state: el("agentStatus").dataset.state });
out.statusBeforeHello = statusNow();
store.setConnection("refused");
store.setConnectionFailure({ kind: "signed_out", message: "You're signed out.", action: "sign_in" });
out.statusSignedOut = statusNow();
store.setConnectionFailure(null);
store.setConnection("connecting");

// A page opened while the agent is down: the hello says why.
chat.handleHello({ id: "s", agent: "unavailable",
                   agent_error: { remediation: "log omp in", stderr: "401 no credentials" } });
out.bannerFromHello = store.getState().chat.banner;
out.bannerRendered = el("chatBannerText").textContent;
out.sendDisabledWhileDown = el("chatSend").disabled;

// A viewer-only run: nothing can be sent, and every disabled control says why.
chat.handleHello({ id: "viewer-only", agent: "unavailable" });
out.viewerOnly = ["chatSend", "chatInput", "chatAttachBtn", "chatInterrupt"].map(
  (id) => [el(id).disabled, el(id).title]);
chat.handleHello({ id: "s", agent: "unavailable",
                   agent_error: { remediation: "log omp in", stderr: "401 no credentials" } });
out.afterViewerOnly = [el("chatInput").disabled, el("chatAttachBtn").disabled];

// A replayed agent_error is history; a live one is news.
store.clearChatBanner();
chat.handleEvent({ kind: "agent_error", remediation: "old trouble", stderr: "" }, { replayed: true });
out.bannerFromReplay = store.getState().chat.banner;
chat.handleEvent({ kind: "agent_error", remediation: "new trouble", stderr: "" }, { replayed: false });
out.bannerFromLive = store.getState().chat.banner && store.getState().chat.banner.text;
// Why it was down stays while it starts again, and goes once it is up.
chat.handleEvent({ kind: "agent_status", status: "connecting" }, { replayed: false });
out.errorWhileStarting = store.getState().chat.banner && store.getState().chat.banner.text;
chat.handleEvent({ kind: "agent_status", status: "ready" }, { replayed: false });
out.errorOnceReady = store.getState().chat.banner;
store.clearChatBanner();

// The agent's question (attention) leaves the banner once the human answers;
// an error banner outlives the next message.
chat.handleEvent({ kind: "attention", title: "demo: circuit checkpoint", body: "OK?" }, { replayed: false });
out.attentionBanner = store.getState().chat.banner && store.getState().chat.banner.text;
chat.handleEvent({ kind: "user_turn", turn: 7, blocks: [{ type: "text", text: "yes" }] }, { replayed: false });
out.afterAnswer = store.getState().chat.banner;
chat.handleEvent({ kind: "agent_error", remediation: "still broken", stderr: "" }, { replayed: false });
chat.handleEvent({ kind: "user_turn", turn: 8, blocks: [{ type: "text", text: "and?" }] }, { replayed: false });
out.errorAfterTurn = store.getState().chat.banner && store.getState().chat.banner.text;
store.clearChatBanner();
// A tab that reconnects after the human answered from another one.
chat.handleEvent({ kind: "attention", title: "demo: schematic checkpoint", body: "Pin comments" }, { replayed: false });
chat.handleEvent({ kind: "user_turn", turn: 9, blocks: [{ type: "text", text: "done" }] }, { replayed: true });
out.afterReplayedAnswer = store.getState().chat.banner;

// Ready: a message is sent. It is a "You" row marked sending from the moment
// of sending, and is refused after the human started another.
chat.handleHello({ id: "s", agent: "ready" });
const liveRows = () => [...new Set(el("chatLog").children)]
  .filter((r) => (r.className || "").includes("pendingturn") && !r.removed);
const rowInfo = () => liveRows().map((r) => ({
  cls: r.children[0].className, text: r.children[0].children[0].textContent,
  mark: r.children[0].children[3].textContent, markTitle: r.children[0].children[3].title,
  retry: r.children[0].children[3].children.map((b) => b.textContent),
}));
const pendingStates = () => store.getState().chat.pendingUser.map((p) => p.state);
sendMessage("first");
const firstId = sent[0].client_id;
out.clearedOnSend = input.value;
out.sendingRow = rowInfo();
out.pendingNativeSelection = {
  text: liveRows()[0].children[0].children[0].dataset.nativeTouchSelection === "",
  row: "nativeTouchSelection" in liveRows()[0].children[0].dataset,
};
input.value = "draft";
chat.handleRefused("the agent is connecting, so this message was not sent", firstId);
out.afterRefusal = input.value;
out.refusalToast = el("toast").textContent;
// The row stays, marked "Not sent" with the reason and a Retry; the pane is
// no longer busy for it.
out.refusedRow = rowInfo();
out.refusedStates = pendingStates();
out.refusedBusy = el("chatSend").textContent;
// Retry sends it again under a new client id and the row is sending again.
const framesAtRetry = sent.length;
liveRows()[0].children[0].children[3].children[0].listeners.click[0]();
const retryId = sent[sent.length - 1].client_id;
out.retried = { frames: sent.length - framesAtRetry, type: sent[sent.length - 1].type,
  newId: retryId !== firstId, rows: rowInfo(), states: pendingStates() };
// The server logs it: the confirmed row replaces the pending one, once.
chat.handleEvent({ kind: "user_turn", turn: 77, blocks: [{ type: "text", text: "first" }],
  client_id: retryId, at: 5000 }, { replayed: false });
out.afterLogged = { rows: rowInfo(), states: pendingStates(), startedAt: store.getState().chat.turns.find((t) => t.turn === 77).startedAt };
const loggedRow = el("chatLog").children.find((r) => r.dataset.turn === "77");
out.loggedNativeSelection = {
  text: loggedRow.children[0].children[1].dataset.nativeTouchSelection === "",
  row: "nativeTouchSelection" in loggedRow.children[0].dataset,
};
chat.handleEvent({ kind: "text_delta", turn: 77, text: "selection-nested-test" }, { replayed: false });
const rendered = loggedRow.children[1].children[0].children[0];
out.markdownNativeSelection = {
  prose: rendered.childNodes[0].childNodes[0].childNodes[0].dataset.nativeTouchSelection === "",
  code: rendered.childNodes[1].childNodes[0].childNodes[0].dataset.nativeTouchSelection === "",
  control: rendered.childNodes[2].childNodes[0].nodeType === 3,
  block: "nativeTouchSelection" in rendered.dataset,
};
chat.handleEvent({ kind: "turn_end", turn: 77, stop_reason: "end_turn", cost_usd: 0, at: 9000 }, { replayed: false });
out.endedAt = store.getState().chat.turns.find((t) => t.turn === 77).endedAt;
out.diagForMessage = windowEvents
  .filter(([type, d]) => type === "ember:diag" && (d.client_id === firstId || d.client_id === retryId))
  .map(([, d]) => d.event + ":" + (d.client_id === firstId ? "first" : "retry"));

// A message lost as the connection dropped: the next hello's replay has no
// user_turn for it, so once the first live event arrives it is sent once more
// on the new connection under the same client id.
input.value = "";
sendMessage("lost one");
const lostId = sent[sent.length - 1].client_id;
out.lostRowSending = rowInfo();
const framesBeforeDrop = sent.length;
chat.handleHello({ id: "s", agent: "ready" });
chat.handleEvent({ kind: "text_delta", turn: 1, text: "old" }, { replayed: true });
out.beforeReplayEnds = { composer: input.value, resent: sent.length - framesBeforeDrop };
chat.handleEvent({ kind: "viewer_primary" }, { replayed: false });
out.afterReplayEnds = {
  composer: input.value, toast: el("toast").textContent, states: pendingStates(),
  resent: sent.slice(framesBeforeDrop).map((f) => [f.type, f.client_id === lostId, f.blocks[0].text]),
};
// Resent once only: a second drop with it still unanswered hands it back,
// with the reason, and its row says it was not sent.
chat.handleHello({ id: "s", agent: "ready" });
chat.handleEvent({ kind: "viewer_primary" }, { replayed: false });
out.lostToast = el("toast").textContent;
out.lostComposer = input.value;
out.lostRow = rowInfo();
out.pending = pendingStates();
out.framesAfterSecondDrop = sent.length - framesBeforeDrop;

// A held message released at live goes out after the connection began: its
// hello cannot vouch for it either way, so it is not "lost".
input.value = "";
sendMessage("held one");
chat.adoptSent(sent[sent.length - 1].client_id);
chat.handleHello({ id: "s", agent: "ready" });
chat.handleEvent({ kind: "viewer_primary" }, { replayed: false });
out.heldRestored = input.value;
out.heldPending = store.getState().chat.pendingUser.filter((p) => p.state === "sending").length;

// Usage, before the agent status: from the hello, then from live events only.
const usageChip = el("agentStatus").inserted.find((n) => n.className === "chatusage");
chat.handleHello({ id: "s", agent: "ready", usage: {
  cost_usd: 0.4312,
  tokens: { input: 1200, output: 300, cache_read: 45000, cache_write: 900 },
  context: { used_tokens: 24500, window_tokens: 200000 },
} });
const readouts = () => usageChip.children.map((r) => ({
  usage: r.dataset.usage, val: r.children[0].textContent, unit: r.children[1].textContent,
  hidden: r.hidden, title: r.title }));
out.usageFromHello = { readouts: readouts(), title: usageChip.title, hidden: usageChip.hidden };
out.contextLabel = usageChip.children[0].getAttribute("aria-label");
out.badContext = usageSummary({ context: { window_tokens: 200000 } }).context;
out.zeroContext = usageSummary({ context: { used_tokens: 0, window_tokens: 200000 } }).context.value;
out.usageSummaryText = usageSummary({ cost_usd: 0.4312, tokens: {},
  context: { used_tokens: 24500, window_tokens: 200000 } }).text;
out.usageZeroCost = usageSummary({ cost_usd: 0, tokens: {}, context: null }).cost.value;
chat.handleEvent({ kind: "usage", cost_usd: 0.01, tokens: {}, context: null }, { replayed: true });
out.usageAfterReplay = readouts().map((r) => r.val);
chat.handleEvent({ kind: "usage", cost_usd: null,
                   tokens: { input: 5, output: null, cache_read: null, cache_write: null },
                   context: { used_tokens: 150000, window_tokens: 200000 } }, { replayed: false });
out.usageLive = { readouts: readouts(), title: usageChip.title };
chat.handleHello({ id: "s", agent: "ready", usage: null });
out.usageHiddenWhenUnknown = usageChip.hidden;
chat.handleHello({ id: "s", agent: "ready", usage: { cost_usd: 1, tokens: {}, context: null } });
chat.handleEvent({ kind: "session_reset", reason: "new" }, { replayed: false });
out.usageHiddenAfterReset = usageChip.hidden;

// A document's chip says how its action ended, and offers the action no more.
const docId = store.reserveChatDocument("sheet.pdf");
store.updateChatDocument(docId, { state: "done", upload: "u-1", bytes: 10,
  actions: [{ name: "datum", label: "Submit to Datum", accepts: "application/pdf" }] });
chat.handleEvent({ kind: "upload_action", id: "ua_1", upload: "u-1", label: "Submit to Datum",
  file: "sheet.pdf", bytes: 10, tool: "mcp__datum__submit", outcome: "done", text: "job 1" },
  { replayed: false });
const endedDoc = store.getState().chat.documents.find((d) => d.id === docId);
out.documentAfterAction = { state: endedDoc.state, message: endedDoc.message };
// A Datum upload asks for an explicit source URL and sends it with the action.
const { startUploadAction } = await import(pathToFileURL(dir + "/uploads.js").href);
const sourceUrl = "https://manufacturer.example/sheet.pdf";
let actionRequest = null;
globalThis.prompt = (label) => { out.sourceUrlPrompt = label; return sourceUrl; };
globalThis.fetch = async (url, options) => {
  actionRequest = { url, body: JSON.parse(options.body) };
  return { ok: true, json: async () => ({ ok: true }) };
};
const sourceDocId = store.reserveChatDocument("sheet.pdf");
store.updateChatDocument(sourceDocId, { state: "done", upload: "u-2", name: "sheet.pdf",
  actions: [{ name: "datum", label: "Submit to Datum", source_url_label: "Original URL" }] });
await startUploadAction(sourceDocId, "datum", "Original URL");
out.uploadActionRequest = actionRequest;

// Permission cards across connections.
const pendingOf = () => store.getState().chat.pending.map((p) => [p.request_id, p.submitted || null]);
const allowOn = (index) => el("chatPending").children[index].children[2].children[0].listeners.click[0]();
chat.handleEvent({ kind: "permission_request", request_id: "pr_a_1", tool: "t", input: {} }, { replayed: false });
online = false;
allowOn(0);
out.cardWhileOffline = { pending: pendingOf(), toast: el("toast").textContent };
online = true;
allowOn(0);
out.cardSent = pendingOf();
chat.handleHello({ id: "s", agent: "ready" });
out.cardAfterReconnect = pendingOf();
chat.handleHello({ id: "another", agent: "ready" });
out.cardsAfterNewSession = pendingOf();

// The pane's state attributes, through a turn and its permission requests.
let clock = 1000;
Date.now = () => clock;
const paneData = () => ({ ...el("chat").dataset });
const live = { replayed: false };
const replay = { replayed: true };
out.paneIdle = paneData();
chat.handleEvent({ kind: "user_turn", turn: 1, blocks: [{ type: "text", text: "go" }] }, live);
out.paneStarted = paneData();
clock = 2000;
chat.handleEvent({ kind: "text_delta", turn: 1, text: "working" }, live);
out.paneLater = paneData();
chat.handleEvent({ kind: "permission_request", request_id: "pr_b_1", tool: "t", input: {} }, live);
chat.handleEvent({ kind: "permission_request", request_id: "pr_b_2", tool: "t", input: {} }, live);
out.paneTwoOpen = paneData();
chat.handleEvent({ kind: "permission_resolved", request_id: "pr_b_1", outcome: "allow" }, live);
out.paneOneOpen = paneData();
chat.handleEvent({ kind: "permission_resolved", request_id: "pr_b_2", outcome: "deny" }, live);
// A reconnect mid-turn: the replay repeats the turn, which keeps its start.
clock = 3000;
chat.handleHello({ id: "another", agent: "ready" });
chat.handleEvent({ kind: "user_turn", turn: 1, blocks: [{ type: "text", text: "go" }] }, replay);
out.paneAfterReconnect = paneData();
chat.handleEvent({ kind: "turn_end", turn: 1, stop_reason: "end_turn", cost_usd: 0 }, live);
out.paneEnded = paneData();
// A turn the server ended as interrupted (an interrupt, or the agent gone).
clock = 4000;
chat.handleEvent({ kind: "user_turn", turn: 2, blocks: [{ type: "text", text: "again" }] }, live);
out.paneSecondStarted = paneData();
chat.handleEvent({ kind: "turn_end", turn: 2, stop_reason: "interrupted", cost_usd: 0 }, live);
out.paneInterrupted = paneData();
// A replayable steered boundary: the new turn is logged before the old one ends.
clock = 10000;
chat.handleEvent({ kind: "user_turn", turn: 3, blocks: [{ type: "text", text: "do x" }] }, live);
clock = 70000;
chat.handleEvent({ kind: "user_turn", turn: 4, blocks: [{ type: "text", text: "y too" }] }, live);
chat.handleEvent({ kind: "turn_end", turn: 3, stop_reason: "steered", cost_usd: 0 }, live);
out.paneSteered = paneData();
chat.handleEvent({ kind: "turn_end", turn: 4, stop_reason: "end_turn", cost_usd: 0.0412,
                   tokens: { input: 6120, output: 814 } }, live);
out.paneSteerEnded = paneData();
// A page that connects mid-turn: the replay is the first it hears of it.
clock = 90000;
chat.handleHello({ id: "third", agent: "ready" });
chat.handleEvent({ kind: "user_turn", turn: 1, blocks: [{ type: "text", text: "hi" }] }, replay);
chat.handleEvent({ kind: "text_delta", turn: 1, text: "on it" }, replay);
chat.handleEvent({ kind: "permission_request", request_id: "pr_c_1", tool: "t", input: {} }, replay);
out.paneMidTurnConnect = paneData();
chat.handleEvent({ kind: "permission_resolved", request_id: "pr_c_1", outcome: "allow" }, replay);
chat.handleEvent({ kind: "session_reset", reason: "new" }, live);
out.paneAfterReset = paneData();

// Queue delivery states remain visible on their own turn; a reset-tagged turn
// shows unknown attribution, never a phantom zero-cost "steered" turn.
clock = 100000;
chat.handleHello({ id: "queued", agent: "ready", steers: false });
const deliverySnapshot = () => {
  const turns = store.getState().chat.turns;
  const log = el("chatLog");
  const spans = (node) => {
    if (!node || typeof node !== "object") return [];
    return [node, ...(node.children || []).flatMap(spans)];
  };
  return turns.map((t) => {
    // The harness does not detach old rows on remove(); pick the newest row
    // for this session's turn number.
    const row = [...log.children].reverse().find((r) => r.dataset?.turn === String(t.turn));
    return {
      turn: t.turn, state: t.inputState, complete: t.complete,
      cost: t.costUsd, source: t.usageSource,
      deliveryVisible: spans(row).some((n) => (
        (n.className || "").split(" ").includes("turninputstate-" + t.inputState)
        && !!n.textContent
      )),
      detailVisible: !t.inputDetail || spans(row).some((n) => (
        (n.textContent || "").includes(t.inputDetail)
      )),
    };
  });
};
chat.handleEvent({ kind: "user_turn", turn: 1, blocks: [{ type: "text", text: "first" }] }, live);
chat.handleEvent({ kind: "input_state", input_id: "i1", turn: 1, state: "received" }, live);
chat.handleEvent({ kind: "input_state", input_id: "i1", turn: 1, state: "queued" }, live);
out.queuedDelivery = deliverySnapshot();
chat.handleEvent({ kind: "input_state", input_id: "i1", turn: 1, state: "provider_ack" }, live);
chat.handleEvent({
  kind: "turn_end", turn: 1, stop_reason: "end", cost_usd: null, tokens: null,
  usage_epoch: 1, usage_source: "counter_regression",
}, live);
out.acknowledgedDelivery = deliverySnapshot();
chat.handleEvent({
  kind: "user_turn", turn: 2, blocks: [{ type: "text", text: "uncertain" }],
}, live);
chat.handleEvent({
  kind: "input_state", input_id: "i2", turn: 2, state: "uncertain",
  detail: "pipe closed after send",
}, live);
chat.handleEvent({
  kind: "input_state", input_id: "i3", turn: 3, state: "rejected",
  detail: "backend declined the input",
}, live);
out.finalDelivery = deliverySnapshot();

// The model field: the listed models as its suggestions, emptied on focus so
// all of them are offered, and the current model back if nothing is typed.
chat.handleHello({ id: "m", agent: "ready", model: "opus", models: ["opus", "haiku"] });
const modelInput = el("chatModelInput");
const fire = (type) => { for (const fn of modelInput.listeners[type] || []) fn({ key: "" }); };
const focusModel = () => { document.activeElement = modelInput; fire("focus"); };
const blurModel = () => { document.activeElement = null; fire("blur"); fire("change"); };
out.modelOptions = modelInput.inserted.find((n) => n.id === "chatModelList").children.map((o) => o.value);
focusModel();
out.modelOnFocus = [modelInput.value, modelInput.placeholder];
blurModel();
out.modelOnBlurUntyped = modelInput.value;
sent.length = 0;
focusModel();
modelInput.value = "hai";
// The window losing and regaining focus refocuses the field mid-edit.
fire("blur"); fire("focus");
out.modelAfterRefocus = modelInput.value;
modelInput.value = "haiku";
blurModel();
out.modelSent = sent.filter((f) => f.type === "set_model").map((f) => f.model);

// Live and restored stops use the same safe explanation. A replay updates
// history without replacing the hello's current error.
for (const p of store.getState().chat.pendingUser) store.dropChatUserTurn(p.clientId);
chat.handleHello({ id: "pause", agent: "ready" });
const pausedError = { kind: "agent_error", turn: 4, stop_cause: "viewer_pause",
  stderr: "Bearer private-token", remediation: "private path", fault_code: "private-code" };
const agentNotice = () => {
  const details = el("chatBannerText").inserted.find((n) => n.tagName === "details");
  return [el("chatBannerText").textContent, details.hidden, details.children[1].textContent, statusNow()];
};
chat.handleEvent({ kind: "user_turn", turn: 4, blocks: [] });
chat.handleEvent(pausedError);
chat.handleEvent({ kind: "turn_end", turn: 4, stop_reason: "interrupted" });
out.pausedLive = agentNotice();
chat.handleEvent({ kind: "agent_error", fault_code: "agent_login_missing" });
chat.handleEvent(pausedError);
out.idleFailure = agentNotice()[0];
chat.handleHello({ id: "reload", agent: "unavailable", agent_error: pausedError });
chat.handleEvent({ ...pausedError, stop_cause: "provider" }, { replayed: true });
out.pausedReload = agentNotice();
chat.handleHello({ id: "reload", agent: "ready", agent_error: null });
chat.handleEvent({ kind: "turn_end", turn: 4, stop_reason: "interrupted" }, { replayed: true });
out.replayedStop = [statusNow(), store.getState().chat.banner];

// Recovery requires backend acknowledgement or actual model output, never
// a send, queue entry, terminal failure, or old output replayed on reconnect.
chat.handleHello({ id: "recovery", agent: "ready" });
const failure = { kind: "agent_error", remediation: "Check credentials", stderr: "No API key found" };
const user = (turn) => ({ kind: "user_turn", turn, blocks: [{ type: "text", text: "try again" }] });
chat.handleEvent(user(1));
chat.handleEvent(failure);
chat.handleEvent({ kind: "turn_end", turn: 1, stop_reason: "error", cost_usd: null });
sendMessage("retry");
out.errorAfterSend = store.getState().chat.banner.text;
chat.handleEvent(user(2));
chat.handleEvent({ kind: "input_state", turn: 2, state: "queued" });
out.errorWhileQueued = store.getState().chat.banner.text;
chat.handleEvent({ kind: "text_delta", turn: 1, text: "old output" }, { replayed: true });
out.errorAfterOldActivity = store.getState().chat.banner.text;
chat.handleEvent({ kind: "input_state", turn: 2, state: "provider_ack" });
out.errorAfterAck = store.getState().chat.banner;
out.errorHistory = store.getState().chat.turns.find((t) => t.turn === 1).errors;
const recoveryRow = (n) => [...el("chatLog").children].reverse().find((r) => r.dataset.turn === String(n));
out.errorHistoryVisible = recoveryRow(1).children[1].children[1].children[0].children.map((n) => n.textContent);
const errorDetails = recoveryRow(1).children[1].children[1].children[0];
out.errorNativeSelection = {
  summary: errorDetails.children[0].childNodes[0].nodeType === 3,
  card: "nativeTouchSelection" in errorDetails.dataset,
  body: errorDetails.children.length,
};

out.activityRecovery = [];
for (const event of [
  { kind: "text_delta", turn: 2, text: "Working." },
  { kind: "tool_use", turn: 2, tool_use_id: "recover", name: "read", input: {} },
]) {
  chat.handleEvent(failure);
  chat.handleEvent(event);
  out.activityRecovery.push(store.getState().chat.banner);
}
store.setChatBanner("error", "Export failed");
chat.handleEvent({ kind: "text_delta", turn: 2, text: " Still working." });
out.unrelatedErrorSurvives = store.getState().chat.banner.text;
chat.handleEvent(failure);
chat.handleHello({ id: "recovery", agent: "ready", agent_error: null });
out.errorAfterRecoveredHello = store.getState().chat.banner;

// Rebuild the failed turn from history, without announcing the failure as
// current. New queued input must not steal errors from the executing turn.
chat.handleHello({ id: "replay", agent: "ready", agent_error: null });
chat.handleEvent(user(1), { replayed: true });
chat.handleEvent(failure, { replayed: true });
chat.handleEvent({ kind: "turn_end", turn: 1, stop_reason: "error", cost_usd: null }, { replayed: true });
chat.handleEvent(user(2), { replayed: true });
chat.handleEvent({ kind: "input_state", turn: 2, state: "provider_ack" }, { replayed: true });
chat.handleEvent(user(3), { replayed: true });
chat.handleEvent({ kind: "input_state", turn: 3, state: "queued" }, { replayed: true });
chat.handleEvent(failure, { replayed: true });
out.replayedHistory = store.getState().chat.turns.map((t) => [t.turn, t.errors.length]);
out.bannerAfterHistory = store.getState().chat.banner;
chat.handleEvent({ ...pausedError, turn: 1, stop_cause: "rate_limit",
  fault_code: "provider_rate_limited" });
out.delayedBanner = store.getState().chat.banner;
out.delayedErrors = store.getState().chat.turns.map((t) => [t.turn, t.errors.length]);
out.delayedCard = recoveryRow(1).children[1].children[1].children[1].children.map((n) => n.textContent);
chat.handleEvent({ ...pausedError, turn: 2, stop_cause: "private-token" });
out.unknownAgentError = agentNotice().slice(0, 3);

// Hundreds of calls are one initially closed disclosure inside their turn.
for (let i = 0; i < 120; i++) {
  chat.handleEvent({ kind: "tool_use", turn: 2, tool_use_id: "long-" + i, name: "read", input: { i } });
  chat.handleEvent({ kind: "tool_result", tool_use_id: "long-" + i, is_error: i === 4, text: "result " + i });
}
const segmentContainer = (n) => recoveryRow(n).children[1].children[0];
const group = segmentContainer(2).children[0];
const tools = group.children[1];
out.toolGroup = {
  tag: group.tagName, className: group.className, collapsed: !group.open,
  summary: group.children[0].textContent, count: tools.children.length,
  nextTurnTools: segmentContainer(3).children.length,
};
group.open = true;
group.listeners.toggle[0]();
tools.scrollTop = 92;
const firstCard = tools.children[0];
firstCard.open = true;
firstCard.listeners.toggle[0]();
out.programmaticExpansionScroll = [
  tools.scrollIntoViewOptions ?? null,
  firstCard.children[0].scrollIntoViewOptions ?? null,
];
out.toolNativeSelection = {
  body: firstCard.children.length,
  summary: firstCard.children[0].childNodes[0].nodeType === 3,
  card: "nativeTouchSelection" in firstCard.dataset,
};
const log = el("chatLog");
log.scrollTop = 240; log.clientHeight = 200; log.scrollHeight = 2000;
chat.handleEvent({ kind: "text_delta", turn: 2, text: " More prose." });
out.inspectionPreserved = [group.open, firstCard.open, tools.scrollTop, log.scrollTop];
// A deterministic geometry change above a visible anchor is compensated.
let anchorReads = 0;
log.anchorNodes = [{
  isConnected: true,
  getBoundingClientRect() {
    anchorReads++;
    return { top: anchorReads < 3 ? 20 : 80, bottom: 100 };
  },
}];
log.listeners.scroll[0]();
chat.handleEvent({ kind: "text_delta", turn: 2, text: " Anchored." });
out.anchoredScrollTop = log.scrollTop;
log.anchorNodes = [];
log.scrollTop = 1800;
log.listeners.scroll[0]();
chat.handleEvent({ kind: "text_delta", turn: 2, text: " Following." });

chat.handleEvent(user(11));
chat.handleEvent({ kind: "tool_use", turn: 11, tool_use_id: "stage-review",
  name: "supervisor_stage_review", input: {} });
chat.handleEvent({ kind: "tool_result", tool_use_id: "stage-review", is_error: false, text: "review recorded" });
const stageReviewRow = [...el("chatLog").children].find((row) => row.dataset.turn === "11");
const stageReviewGroup = stageReviewRow.children[1].children[0].children[0];
const stageReviewGroupTail = document.createElement("div");
stageReviewGroup.appendChild(stageReviewGroupTail);
const openByUser = (details) => {
  details.querySelector("summary").listeners.click[0]({ isTrusted: true });
  details.open = true;
  details.listeners.toggle[0]();
};
openByUser(stageReviewGroup);
const stageReviewCard = stageReviewGroup.children[1].children[0];
stageReviewCard.open = true;
stageReviewCard.listeners.toggle[0]();
stageReviewCard.open = false;
stageReviewCard.listeners.toggle[0]();
const stageReviewCardTail = document.createElement("div");
stageReviewCard.appendChild(stageReviewCardTail);
openByUser(stageReviewCard);
out.stageReviewExpansion = {
  group: stageReviewGroup.children[1].scrollIntoViewOptions,
  groupTail: stageReviewGroupTail.scrollIntoViewOptions ?? null,
  card: stageReviewCard.children[1].scrollIntoViewOptions,
  cardTail: stageReviewCardTail.scrollIntoViewOptions ?? null,
  detail: stageReviewCard.children[1].textContent,
};
out.singleToolSummary = stageReviewGroup.children[0].textContent;
out.followingScrollTop = log.scrollTop;

// The owner sees neither a tool's name, its input nor its result: not in the
// run, the card, the status line, the approval card or the toast.
chat.handleEvent(user(13));
chat.handleEvent({ kind: "tool_use", turn: 13, tool_use_id: "own1", name: "mcp__loom__board_build",
  input: { path: "designs/src/main.ato", command: "kicad-cli pcb export" } });
chat.handleEvent({ kind: "tool_result", tool_use_id: "own1", is_error: false,
  text: "rsvg-convert wrote .loom/out.svg" });
chat.handleEvent({ kind: "tool_use", turn: 13, tool_use_id: "own2", name: "mcp__loom__board_build",
  input: { command: "kicad-cli pcb drc" } });
const allText = (node) => [node.textContent, ...(node.children || []).map(allText)].join(" ");
const ownerStatus = el("agentStatus").textContent;
const ownerRun = [...el("chatLog").children].find((row) => row.dataset.turn === "13").children[1].children[0].children[0];
ownerRun.open = true;
ownerRun.listeners.toggle[0]();
for (const card of ownerRun.children[1].children) {
  card.open = true;
  card.listeners.toggle[0]();
}
chat.handleEvent({ kind: "permission_request", request_id: "own-perm", tool: "mcp__loom__add_footprint",
  input: { ref: "U1", file: "notes/import.json" } }, { replayed: false });
chat.handleEvent({ kind: "permission_request", request_id: "own-perm-2", tool: "mcp__loom__board_check",
  input: { command: "kicad-cli pcb drc" } }, { replayed: false });
const permCard = (id) => el("chatPending").children.find((c) => c.dataset.requestId === id);
out.ownerText = {
  run: allText(ownerRun),
  cards: ownerRun.children[1].children.map((c) => c.children.length),
  status: ownerStatus,
  changePermission: allText(permCard("own-perm")),
  otherPermission: allText(permCard("own-perm-2")),
  allowButtons: permCard("own-perm").children[2].children.map((b) => b.textContent),
};
chat.handleEvent({ kind: "permission_resolved", request_id: "own-perm", outcome: "timeout" }, { replayed: false });
out.ownerText.toast = el("toast").textContent;
chat.handleEvent({ kind: "permission_request", request_id: "own-perm-3", tool: "mcp__loom__edit_file",
  input: { ref: "U3" } }, { replayed: false });
out.ownerText.described = allText(permCard("own-perm-3"));
chat.handleEvent({ kind: "permission_resolved", request_id: "own-perm-3", outcome: "deny" }, { replayed: false });
chat.handleEvent(user(14));
chat.handleEvent({ kind: "tool_use", turn: 14, tool_use_id: "own3", name: "mcp__loom__edit_file", input: { ref: "U3" } });
chat.handleEvent({ kind: "tool_use", turn: 14, tool_use_id: "own4", name: "mcp__loom__edit_file", input: { ref: "U4" } });
out.ownerText.describedRun = allText([...el("chatLog").children].find((row) => row.dataset.turn === "14").children[1].children[0].children[0]);
chat.handleEvent({ kind: "permission_resolved", request_id: "own-perm-2", outcome: "deny" }, { replayed: false });

// Two tool runs must stay BETWEEN their surrounding prose, not collected at
// the bottom. Empty text and result events do not split adjacent calls.
chat.handleHello({ id: "inline", agent: "ready", agent_error: null });
chat.handleEvent(user(9));
chat.handleEvent({ kind: "text_delta", turn: 9, text: "Alpha" });
chat.handleEvent({ kind: "text_delta", turn: 9, text: "." });
chat.handleEvent({ kind: "tool_use", turn: 9, tool_use_id: "a1", name: "read", input: { a: 1 } });
chat.handleEvent({ kind: "tool_result", tool_use_id: "a1", is_error: false, text: "early" });
chat.handleEvent({ kind: "text_delta", turn: 9, text: "" });
chat.handleEvent({ kind: "tool_use", turn: 9, tool_use_id: "a2", name: "read", input: { a: 2 } });
chat.handleEvent({ kind: "text_delta", turn: 9, text: "Beta." });
chat.handleEvent({ kind: "tool_use", turn: 9, tool_use_id: "b1", name: "write", input: { b: 1 } });
chat.handleEvent({ kind: "text_delta", turn: 9, text: "Gamma." });
const orderedNodes = [...segmentContainer(9).children];
const runA = orderedNodes[1];
const runB = orderedNodes[3];
runA.open = true;
runA.listeners.toggle[0]();
runB.open = true;
runB.listeners.toggle[0]();
const cardA = runA.children[1].children[0];
cardA.open = true;
cardA.listeners.toggle[0]();
runA.children[1].scrollTop = 42;
chat.handleEvent(user(10));
chat.handleEvent({ kind: "tool_use", turn: 10, tool_use_id: "next", name: "read", input: {} });
chat.handleEvent({ kind: "tool_result", tool_use_id: "a1", is_error: true, text: "late earlier result" });
chat.handleEvent({ kind: "tool_use", turn: 9, tool_use_id: "a1", name: "read", input: {} }, { replayed: true });
chat.handleEvent({ kind: "tool_result", tool_use_id: "a2", is_error: false, text: "second result" });
const nextRun = segmentContainer(10).children[0];
nextRun.open = true;
nextRun.listeners.toggle[0]();
out.inlineOrder = segmentContainer(9).children.map((n) => n.className === "text"
  ? "text:" + n.innerHTML
  : "tools:" + n.children[1].children.map((c) => c.dataset.toolId).join(","));
out.inlineLateResult = {
  sameNodes: segmentContainer(9).children.length === orderedNodes.length
    && orderedNodes.every((n, i) => segmentContainer(9).children[i] === n),
  sameCard: runA.children[1].children[0] === cardA,
  body: cardA.children.length,
  summaryA: runA.children[0].textContent,
  summaryB: runB.children[0].textContent,
  inspector: [runA.open, cardA.open, runA.children[1].scrollTop],
  nextTurn: segmentContainer(10).children[0].children[1].children.map((c) => c.dataset.toolId),
};

// Different tools get a line each; only the same tool in a row is counted.
chat.handleHello({ id: "mixed", agent: "ready", agent_error: null });
chat.handleEvent(user(12));
for (const [id, name] of [["m1", "read"], ["m2", "read"], ["m3", "edit_file"],
    ["m4", "edit_file"], ["m5", "edit_file"], ["m6", "read"]]) {
  chat.handleEvent({ kind: "tool_use", turn: 12, tool_use_id: id, name, input: {} });
  chat.handleEvent({ kind: "tool_result", tool_use_id: id, is_error: id === "m3", text: "x" });
}
out.mixedTools = segmentContainer(12).children.map((n) => n.children[0].textContent);

chat.handleHello({ id: "inline-replay", agent: "ready", agent_error: null });
for (const event of [
  user(9),
  { kind: "text_delta", turn: 9, text: "Alpha." },
  { kind: "tool_use", turn: 9, tool_use_id: "a1", name: "read", input: {} },
  { kind: "text_delta", turn: 9, text: "" },
  { kind: "tool_result", tool_use_id: "a1", is_error: false, text: "early" },
  { kind: "tool_use", turn: 9, tool_use_id: "a2", name: "read", input: {} },
  { kind: "text_delta", turn: 9, text: "Beta." },
  { kind: "tool_use", turn: 9, tool_use_id: "b1", name: "write", input: {} },
  { kind: "text_delta", turn: 9, text: "Gamma." },
  user(10),
  { kind: "tool_use", turn: 10, tool_use_id: "next", name: "read", input: {} },
  { kind: "tool_result", tool_use_id: "a1", is_error: true, text: "late earlier result" },
  { kind: "tool_use", turn: 9, tool_use_id: "a1", name: "read", input: {} },
]) chat.handleEvent(event, { replayed: true });
for (const run of segmentContainer(9).children.filter((n) => n.className === "toolgroup")) {
  run.open = true;
  run.listeners.toggle[0]();
}
const replayCard = segmentContainer(9).children[1].children[1].children[0];
replayCard.open = true;
replayCard.listeners.toggle[0]();
out.inlineReplayOrder = segmentContainer(9).children.map((n) => n.className === "text"
  ? "text:" + n.innerHTML
  : "tools:" + n.children[1].children.map((c) => c.dataset.toolId).join(","));
out.inlineReplayResult = segmentContainer(9).children[1].children[1].children[0].children.length;


// Thinking: its own closed block in event order; textContent only; it is
// not model activity, so it leaves an error banner alone.
chat.handleHello({ id: "thinking", agent: "ready", agent_error: null });
chat.handleEvent(user(30));
chat.handleEvent(failure);
chat.handleEvent({ kind: "thinking_delta", turn: 30, text: "weigh it" });
chat.handleEvent({ kind: "thinking_delta", turn: 30, text: " more", truncated: true });
chat.handleEvent({ kind: "text_delta", turn: 30, text: "answer" }, { replayed: true });
chat.handleEvent({ kind: "thinking_delta", turn: 30, text: "again" });
const thinkingNodes = [...segmentContainer(30).children];
const thinkingInitiallyClosed = !thinkingNodes[0].open;
openByUser(thinkingNodes[0]);
out.thinkingNativeSelection = {
  text: thinkingNodes[0].children[1].childNodes[0].dataset.nativeTouchSelection === "",
  summary: thinkingNodes[0].children[0].childNodes[0].nodeType === 3,
  card: "nativeTouchSelection" in thinkingNodes[0].dataset,
};
out.thinkingBlocks = {
  order: thinkingNodes.map((n) => n.className),
  initiallyClosed: thinkingInitiallyClosed,
  opened: !!thinkingNodes[0].open,
  body: thinkingNodes[0].children[1].textContent,
  bodyReveal: thinkingNodes[0].children[1].scrollIntoViewOptions ?? null,
  noteReveal: thinkingNodes[0].children[2].scrollIntoViewOptions ?? null,
  noteHidden: thinkingNodes[0].children[2].hidden,
  bannerKept: store.getState().chat.banner && store.getState().chat.banner.text,
};
// The status line: one answer from the store, drawn in one place.
const T0 = 1800000000000;
clock = T0;
const hhmm = (ms) => new Date(ms).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
const dated = (ms) => new Date(ms).toLocaleDateString([], { day: "numeric", month: "short" }) + " " + hhmm(ms);
const status = () => ({
  text: el("agentStatus").textContent, state: el("agentStatus").dataset.state, title: el("agentStatus").title,
});
const hi = [{ type: "text", text: "hi" }];
const fresh = { replayed: false };
// A message sent and not yet logged, with no turn open: starting, never the
// idle or "Finished" of the turn before it; once logged it is working.
for (const p of store.getState().chat.pendingUser) store.dropChatUserTurn(p.clientId);
chat.handleHello({ id: "st0", agent: "ready" });
chat.handleEvent({ kind: "user_turn", turn: 1, blocks: hi, at: T0 - 9000 }, { replayed: false });
chat.handleEvent({ kind: "turn_end", turn: 1, stop_reason: "end_turn", cost_usd: 0, at: T0 - 1000 }, { replayed: false });
out.statusAfterPrevious = status();
sendMessage("again");
out.statusSending = status();
chat.handleEvent({ kind: "user_turn", turn: 2, blocks: hi, at: T0, client_id: sent[sent.length - 1].client_id },
  { replayed: false });
out.statusLogged = status();
store.clearChatBanner();
chat.handleHello({ id: "st1", agent: "ready" });
out.statusNoLog = status();
chat.handleEvent({ kind: "user_turn", turn: 1, blocks: hi, at: T0 - 252000 }, fresh);
out.statusWorking = status();
out.statusTurnStarted = el("chat").dataset.turnStarted;
chat.handleEvent({ kind: "tool_use", turn: 1, tool_use_id: "t1", name: "mcp__loom__stage_review", input: {} }, fresh);
out.statusTool = status().text;
chat.handleEvent({ kind: "tool_result", tool_use_id: "t1", is_error: false, text: "ok" }, fresh);
out.statusToolDone = status().text;
clock = T0 + 60000;
chat.handleEvent({ kind: "text_delta", turn: 1, text: "x" }, fresh);
out.statusLater = status().text;
chat.handleEvent({ kind: "permission_request", request_id: "pr_s", tool: "t", input: {} }, fresh);
out.statusWaiting = status();
chat.handleEvent({ kind: "permission_resolved", request_id: "pr_s", outcome: "allow" }, fresh);
store.setPaused(true);
out.statusPaused = status();
store.setPaused(false);
store.setStarting(true);
out.statusStarting = status();
store.setStarting(false);
out.statusBackToWorking = status().state;
chat.handleEvent({ kind: "turn_end", turn: 1, stop_reason: "end_turn", cost_usd: 0, at: T0 + 5000 }, fresh);
out.statusFinished = { ...status(), expected: "Finished " + hhmm(T0 + 5000), paneWorking: "working" in el("chat").dataset };
clock = T0 + 3 * 86400000;
store.setStarting(true);
store.setStarting(false);
out.statusFinishedOtherDay = { text: status().text, expected: "Finished " + dated(T0 + 5000) };

// A job that ended while the transcript still holds a turn open is never working.
clock = T0;
chat.handleHello({ id: "st2", agent: "ready" });
chat.handleEvent({ kind: "user_turn", turn: 1, blocks: hi, at: T0 - 5000 }, fresh);
store.setHostedJob({ state: "succeeded", reason: null, at: T0 + 9000 });
out.statusJobEndedOpenTurn = {
  ...status(), expected: "Finished " + hhmm(T0 + 9000), paneWorking: "working" in el("chat").dataset,
};
store.setHostedJob({ state: "failed", reason: "ran out of credit", at: T0 + 9000 });
out.statusJobFailed = { ...status(), expected: "Stopped " + hhmm(T0 + 9000) + ": ran out of credit" };
store.setHostedJob({ state: "lost", reason: null, at: null });
out.statusJobLost = status().text;
store.setHostedJob({ state: "running", reason: null, at: null });
out.statusJobRunning = status().state;
store.setHostedJob({ state: "none", reason: null, at: null });

// The agent closing: an error stops it, the ordinary reasons do not.
chat.handleHello({ id: "st3", agent: "unavailable" });
chat.handleEvent({ kind: "agent_closed", reason: "child_exited", detail: "exit code 1", at: T0 + 2000 }, fresh);
out.statusClosedError = { ...status(), expected: "Stopped " + hhmm(T0 + 2000) + ": the agent process exited" };
chat.handleEvent({ kind: "agent_closed", reason: "idle", detail: null, at: T0 + 3000 }, fresh);
out.statusClosedNormal = status();
chat.handleHello({ id: "viewer-only", agent: "unavailable" });
out.statusViewerOnly = status();

// No combination of inputs shows an idle or stopped agent with a timer, or a
// working one with no open turn, bar a start (the process starting is shown as working, never as its own state).
const base = store.getState();
const openTurn = { turn: 1, complete: false, segments: [], startedAt: 1000, endedAt: null };
const doneTurn = { turn: 1, complete: true, segments: [], startedAt: 1000, endedAt: 2000 };
const violations = [];
for (const job of ["none", "starting", "running", "succeeded", "failed", "lost"]) {
  for (const turns of [[], [openTurn], [doneTurn]]) {
    for (const starting of [false, true]) {
      for (const paused of [false, true]) {
        for (const agentStatus of ["connecting", "ready", "unavailable", "idle", "closed"]) {
          const a = agentActivity({ ...base, starting, paused, hostedJob: { state: job, reason: null, at: 3000 },
            chat: { ...base.chat, turns, agentStatus, pending: [], banner: null, closed: null } });
          const label = JSON.stringify([job, turns.length && turns[0].complete, starting, paused, agentStatus, a.state]);
          if (a.state !== "working" && a.startedAt !== null) violations.push("timer " + label);
          if (a.state === "working" && !starting && job !== "starting" && agentStatus !== "connecting" && !turns.some((t) => !t.complete)) violations.push("no turn " + label);
          if (["succeeded", "failed", "lost"].includes(job) && !starting && a.state === "working") violations.push("ended " + label);
        }
      }
    }
  }
}
out.activityViolations = violations;
out.connectingBeforeAndAfterHello = [false, true].map((agentKnown) => agentActivity({
  ...base, chat: { ...base.chat, turns: [], agentStatus: "connecting", agentKnown, banner: null, closed: null },
})).map((a) => [a.state, !!a.notConnected]);

// A failure the page cannot recover from is the banner, with its action.
chat.handleHello({ id: "st4", agent: "ready" });
store.clearChatBanner();
out.bannerBefore = el("chatBanner").hidden;
store.setConnectionFailure({ kind: "unreachable", message: "Can't reach the agent. Retrying\u2026", action: "retry" });
const failureButton = el("chatBannerText").inserted[0];
out.failureBanner = {
  hidden: el("chatBanner").hidden, kind: el("chatBanner").dataset.kind, text: el("chatBannerText").textContent,
  action: failureButton.textContent, actionHidden: failureButton.hidden, closeHidden: el("chatBannerClose").hidden,
};
failureButton.listeners.click[0]();
out.failureActions = windowEvents.filter(([type]) => type === "ember:failure-action").map(([, d]) => d.action);
store.setConnectionFailure({ kind: "offline", message: "You're offline. Messages send when you're back.", action: "none" });
out.offlineBanner = { text: el("chatBannerText").textContent, actionHidden: failureButton.hidden };
store.setConnectionFailure(null);
out.failureCleared = {
  hidden: el("chatBanner").hidden, actionHidden: failureButton.hidden, closeHidden: el("chatBannerClose").hidden,
};

for (const [turn, replayed] of [[9001, false], [9002, true]]) {
  chat.handleEvent({
    kind: "user_turn", turn, automation_source: "loom_root_continuation",
    blocks: [{ type: "text", text: "Continue the design." }],
  }, { replayed });
}
const automaticRows = [9001, 9002].map((turn) =>
  el("chatLog").children.find((r) => r.dataset.turn === String(turn)).children[0]);
out.automaticContinuations = automaticRows.map((row) => ({
  kind: row.className, authorHidden: row.children[0].hidden,
  userTextHidden: row.children[1].hidden, open: !!row.children[4].open,
  label: row.children[4].children[0].textContent,
  text: row.children[4].children[1].textContent,
}));
automaticRows[0].children[4].open = true;
chat.handleEvent({ kind: "text_delta", turn: 9001, text: "Working." }, { replayed: false });
out.automaticStaysOpen = automaticRows[0].children[4].open;

// A turn the hosted platform carried on after cutting it off: Annealage's note,
// folded, not the person's message, live and replayed alike; a person's own
// message keeps its "msg user" row.
for (const [turn, replayed] of [[9003, false], [9004, true]]) {
  chat.handleEvent({
    kind: "user_turn", turn, automation_source: "platform_continuation", principal_id: "usr_member",
    blocks: [{ type: "text", text: "[System note from Annealage: your previous turn was cut off]" }],
  }, { replayed });
}
chat.handleEvent({
  kind: "user_turn", turn: 9005, principal_id: "usr_member", display: "Member",
  blocks: [{ type: "text", text: "Carry on." }],
}, { replayed: false });
out.platformContinuations = [9003, 9004, 9005].map((turn) => {
  const row = el("chatLog").children.find((r) => r.dataset.turn === String(turn)).children[0];
  return {
    kind: row.className, authorHidden: row.children[0].hidden, userTextHidden: row.children[1].hidden,
    noteHidden: row.children[4].hidden, open: !!row.children[4].open,
    label: row.children[4].children[0].textContent,
    text: (row.children[4].hidden ? row.children[1] : row.children[4].children[1]).textContent,
  };
});

// Every feed item shows the time of its event in the reader's own zone (the
// test pins TZ to Australia/Perth, UTC+8): the hour alone for today's, the
// date in front for an older one, the full date, seconds and zone on hover,
// and nothing at all for an event that carried no time.
const NOW = Date.UTC(2026, 10, 21, 4, 0, 0); // 12:00 on 21 Nov in Perth
const TODAY = Date.UTC(2026, 10, 21, 2, 5, 9); // 10:05:09 that day
const OLDER = Date.UTC(2026, 10, 19, 2, 5, 9);
clock = NOW;
chat.handleHello({ id: "feedtimes", agent: "ready" });
const lastTime = (host) => {
  const node = [...host.children].filter((c) => c.tagName === "time").at(-1);
  return { hidden: node.hidden, text: node.textContent, dateTime: node.dateTime, title: node.title };
};
const feedTurn = (turn, base) => {
  const at = (n) => (base === null ? undefined : base + n * 1000);
  const ev = (event, meta = { replayed: false }) => chat.handleEvent(event, meta);
  ev({ kind: "user_turn", turn, blocks: [{ type: "text", text: "q" }], at: at(0) });
  ev({ kind: "thinking_delta", turn, text: "hm", at: at(1) });
  ev({ kind: "text_delta", turn, text: "a", at: at(2) });
  ev({ kind: "text_delta", turn, text: "b", at: at(3) });
  ev({ kind: "tool_use", turn, tool_use_id: "ft" + turn, name: "read", input: {}, at: at(4) });
  ev({ kind: "tool_result", tool_use_id: "ft" + turn, is_error: false, text: "ok", at: at(5) });
  ev({ kind: "agent_error", remediation: "boom", stderr: "", at: at(6) }, { replayed: true });
  ev({ kind: "turn_end", turn, stop_reason: "end_turn", cost_usd: 0, at: at(7) });
  const row = el("chatLog").children.find((r) => r.dataset?.turn === String(turn));
  const segments = row.children[1].children[0].children;
  const run = segments[2];
  run.open = true;
  run.listeners.toggle[0]();
  const card = run.children[1].children[0];
  card.open = true;
  card.listeners.toggle[0]();
  return {
    user: lastTime(row.children[0]),
    thinking: lastTime(segments[0].children[0]),
    text: lastTime(segments[1]),
    run: lastTime(run.children[0]),
    card: lastTime(card.children[0]),
    error: lastTime(row.children[1].children[1].children[0].children[0]),
  };
};
out.feedTimes = { today: feedTurn(8100, TODAY), older: feedTurn(8101, OLDER), none: feedTurn(8102, null) };
input.value = "";
sendMessage("feed time probe");
const probe = liveRows().find((r) => r.children[0].children[0].textContent === "feed time probe");
out.feedTimes.pending = lastTime(probe.children[0]);
chat.handleEvent({ kind: "permission_request", request_id: "pr_feed", tool: "t", input: {}, at: TODAY },
  { replayed: false });
out.feedTimes.permission = lastTime(
  el("chatPending").children.find((c) => c.dataset.requestId === "pr_feed"));
chat.handleEvent({ kind: "upload_action", id: "ua_feed", label: "L", file: "f.pdf", bytes: 10,
  tool: "t", outcome: "done", text: "", at: TODAY }, { replayed: false });
out.feedTimes.action = lastTime(el("chatLog").children.find(
  (r) => r.className === "msg action" && r.children[0].textContent.includes("f.pdf")).children[0]);

// Compaction is a durable observation, independent of the transcript page.
const compaction = el("chatLog").children.find((n) => n.className === "chatcompaction");
const compactionNow = () => ({
  hidden: compaction.hidden, tag: compaction.tagName,
  label: compaction.children[0].textContent, detail: compaction.children[1].textContent,
});
const compactionEvent = (state, tokens = 12345) => ({
  kind: "compaction", state, reason: "Idle threshold reached",
  context_tokens: tokens, at: TODAY,
});
chat.handleHello({ id: "compaction-test", agent: "ready" });
out.compactionInitiallyHidden = compaction.hidden;
out.compactionLifecycle = {};
let compactionSeq = 1;
for (const state of ["eligible", "skipped", "running", "completed", "failed", "unknown"]) {
  chat.handleEvent(compactionEvent(state, state === "unknown" ? null : 12345),
    { seq: compactionSeq++, replayed: false });
  out.compactionLifecycle[state] = compactionNow();
}
chat.handleHello({ id: "compaction-test", agent: "ready" },
  { seq: 20, compaction: { seq: 18, event: compactionEvent("completed") } });
out.compactionSnapshot = compactionNow();
chat.handleEvent(compactionEvent("failed"), { seq: 10, replayed: true, history: true });
chat.handleEvent({ kind: "session_reset" }, { seq: 15, replayed: true, history: true });
out.compactionAfterOlderHistory = compactionNow();
chat.handleEvent(compactionEvent("running"), { seq: 21, replayed: false });
chat.handleEvent(compactionEvent("skipped"), { seq: 19, replayed: true, history: true });
out.compactionAfterLive = compactionNow();
chat.handleEvent({ kind: "session_reset" }, { seq: 22, replayed: true, history: true });
out.compactionAfterNewerReset = compactionNow();
chat.handleEvent(compactionEvent("failed"), { seq: 20, replayed: true, history: true });
out.compactionAfterResetOlderHistory = compactionNow();
chat.handleHello({ id: "compaction-test", agent: "ready" }, { seq: 30, compaction: null });
chat.handleEvent(compactionEvent("completed"), { seq: 29, replayed: true, history: true });
out.compactionAfterNullSnapshot = compactionNow();
chat.handleHello({ id: "compaction-test", agent: "ready", compaction_seq: 40,
  compaction: { seq: 35, event: compactionEvent("running") } });
out.compactionHostedSnapshot = compactionNow();
chat.handleEvent(compactionEvent("failed"), { seq: 34, replayed: true, history: true });
out.compactionHostedAfterOlderHistory = compactionNow();
chat.handleHello({ id: "another-compaction-session", agent: "ready" });
out.compactionAfterSessionChange = compaction.hidden;

// Durable delivery is per input, including multiple inputs in one turn.
chat.handleHello({ id: "durable-input", agent: "ready" });
const durableEvent = (event, seq) => chat.handleEvent(event, { replayed: true, seq });
durableEvent({ kind: "user_turn", turn: 1, client_id: "d1", delivery: "pending",
  blocks: [{ type: "text", text: "original" }] }, 1);
durableEvent({ kind: "input_submitted", client_id: "d1" }, 2);
durableEvent({ kind: "text_delta", turn: 1, text: "working" }, 3);
durableEvent({ kind: "user_turn", turn: 1, client_id: "d2", delivery: "pending",
  blocks: [{ type: "text", text: "steer" }] }, 4);
durableEvent({ kind: "input_delivery_uncertain", client_id: "d2" }, 5);
const durableRow = [...el("chatLog").children].reverse().find((r) => r.dataset.turn === "1");
const steerNode = durableRow.children[1].children[0].children[1];
const steerMark = steerNode.children[3];
out.durableSteer = [durableRow.children[0].children[1].textContent, steerNode.children[0].textContent,
  steerMark.textContent, steerMark.children[0].textContent];
let warning = "";
globalThis.confirm = (message) => { warning = message; return false; };
const beforeResend = sent.length;
steerMark.children[0].listeners.click[0]();
out.cancelledResend = sent.length - beforeResend;
globalThis.confirm = (message) => { warning = message; return true; };
steerMark.children[0].listeners.click[0]();
out.durableResend = { warning, frame: sent[sent.length - 1] };
// The resend is accepted by the server; do not leak its optimistic row into
// the unrelated reconnect/reconciliation scenario below.
durableEvent({ kind: "user_turn", turn: 0, client_id: out.durableResend.frame.new_client_id,
  delivery: "pending", blocks: [{ type: "text", text: "steer" }] }, 6);
durableEvent({ kind: "input_local", client_id: "d2" }, 6);
durableEvent({ kind: "input_delivery_uncertain", client_id: "d2" }, 5);
out.durableLatest = store.getState().chat.inputStates.d2.state;
durableEvent({ kind: "turn_end", turn: 1, stop_reason: "interrupted" }, 7);
out.interruptedResend = durableRow.children[0].children[5].children[0].textContent;
durableEvent({ kind: "user_turn", turn: 2, client_id: "d3", delivery: "pending",
  blocks: [{ type: "text", text: "waiting" }] }, 8);
const waitingRow = [...el("chatLog").children].reverse().find((r) => r.dataset.turn === "2");
const waitingMark = waitingRow.children[0].children[5];
out.acceptedLabel = waitingMark.textContent;
waitingMark.children[0].listeners.click[0]();
out.withdrawFrame = sent[sent.length - 1];
durableEvent({ kind: "input_failed", client_id: "d3", reason: "refused" }, 9);
out.failedLabel = waitingMark.textContent;
input.value = "draft";
chat.handleEvent({ kind: "input_restored", turn: 1, blocks: [{ type: "text", text: "queued" }] });
out.restoredQueue = input.value;
store.clearChatAttachments();
let restoredUploads = [];
globalThis.fetch = async (url, options) => {
  restoredUploads.push([options.body.type, Array.from(new Uint8Array(await options.body.arrayBuffer()))]);
  return { ok: true, json: async () => ({ ok: true, path: "images/restored.png",
    url: "/asset/restored.png", bytes: 3, media_type: "image/png" }) };
};
const restored = { kind: "input_restored", turn: 1, blocks: [
  { type: "text", text: "again" }, { type: "image", data: "AQID", mimeType: "image/png" },
] };
chat.handleEvent(restored, { replayed: true, seq: 41 });
chat.handleEvent(restored, { replayed: true, seq: 41 });
const restoredRows = () => {
  const visit = (node) => (node?.children || []).flatMap((child) =>
    child.removed ? [] : [child, ...visit(child)]);
  return visit(el("chatLog")).filter((r) => r.className === "turn restoredturn");
};
out.restoredBeforeCopy = { text: input.value, uploads: restoredUploads.length, rows: restoredRows().length };
out.restoredOrder = store.getState().chat.turns.find((t) => t.turn === 1).segments.map((s) => s.kind);
let restoredWarning = "";
globalThis.confirm = (message) => { restoredWarning = message; return true; };
const restoredButton = restoredRows().at(-1).children[0].children[2];
await restoredButton.listeners.click[0]();
out.restoredReplay = { text: input.value, uploads: restoredUploads, warning: restoredWarning,
  attachments: store.getState().chat.attachments.map((a) => [a.state, a.path]) };
chat.handleHello({ id: "another-restored-tab", agent: "ready" });
input.value = "other tab draft";
chat.handleEvent(restored, { replayed: true, history: true, seq: 41 });
out.restoredOtherTab = { text: input.value, uploads: restoredUploads.length, rows: restoredRows().length };
globalThis.fetch = async () => ({ ok: false, json: async () => ({ ok: false, error: "Upload denied" }) });
await restoredRows().at(-1).children[0].children[2].listeners.click[0]();
out.restoredFailure = { toast: el("toast").textContent,
  state: store.getState().chat.attachments.at(-1).state };
const partial = { kind: "input_restored", turn: 1, blocks: [
  { type: "text", text: "partial" },
  { type: "image", data: "AQID", mimeType: "image/png" },
  { type: "image", data: "BAUG", mimeType: "image/png" },
] };
let attempts = 0;
globalThis.fetch = async () => {
  attempts++;
  if (attempts === 2) return { ok: false, json: async () => ({ ok: false }) };
  return { ok: true, json: async () => ({ ok: true, path: "images/" + attempts + ".png",
    url: "/asset/x", bytes: 3, media_type: "image/png" }) };
};
store.clearChatAttachments();
input.value = "draft";
chat.handleEvent(partial, { replayed: true, seq: 42 });
const partialButton = restoredRows().at(-1).children[0].children[2];
await partialButton.listeners.click[0]();
await partialButton.listeners.click[0]();
out.partialRetry = { text: input.value, attempts,
  states: store.getState().chat.attachments.map((a) => a.state) };
store.queueChatUserTurn("ack-uncertain", [{ type: "text", text: "maybe" }]);
chat.handleEvent({ kind: "input_state", client_id: "ack-uncertain", state: "acceptance_uncertain",
  reason: "Reconnect to reconcile" });
out.uncertainPending = store.getState().chat.pendingUser.find((p) => p.clientId === "ack-uncertain").state;
const beforeStatusQuery = sent.length;
online = false;
online = true;
chat.handleHello({ id: "another-restored-tab", agent: "ready" }, { durableInputs: true, durablePrincipal: "user-a", durableProject: "project-a" });
chat.handleLive({ excludeClientIds: ["ack-uncertain"] });
out.heldStatusQuery = sent.slice(beforeStatusQuery);
chat.handleLive();
out.statusQuery = sent.slice(beforeStatusQuery);
input.value = "draft after uncertainty";
chat.handleEvent({ kind: "input_state", client_id: "ack-uncertain", state: "not_accepted" });
const absentRow = liveRows().find((r) => r.dataset.clientId === "ack-uncertain");
out.absenceBeforeCopy = { text: input.value, state: absentRow.children[0].children[3].textContent };
absentRow.children[0].children[3].children[0].listeners.click[0]();
out.absenceAfterCopy = input.value;
chat.handleEvent({ kind: "input_restored", turn: 1, entries: [
  { queue: "steering", blocks: [{ type: "text", text: "one" }] },
  { queue: "follow_up", blocks: [{ type: "text", text: "two" }] },
], images_dropped: true, truncated: true }, { replayed: true, seq: 91 });
const recovered = restoredRows().slice(-2);
out.multipleRestored = recovered.map((r) => [r.children[0].children[0].textContent, r.children[0].children[1].textContent]);
chat.handleEvent({ kind: "input_restored", turn: 1, entries: [], images_dropped: true },
  { replayed: true, seq: 92 });
const omittedRow = restoredRows().at(-1);
out.omittedOnly = [omittedRow.children[0].children[1].textContent, omittedRow.children[0].children[2].hidden];
store.queueChatUserTurn("ack-only", [{ type: "text", text: "saved" }]);
chat.handleEvent({ kind: "input_state", client_id: "ack-only", state: "accepted", turn: 10,
  blocks: [{ type: "text", text: "saved" }], seq: 50 });
out.ackOnly = { pending: store.getState().chat.pendingUser.some((p) => p.clientId === "ack-only"),
  user: store.getState().chat.turns.find((t) => t.turn === 10).user };
chat.handleHello({ id: "unbound-input", agent: "ready" });
const unboundEvents = [
  { kind: "user_turn", turn: 1, blocks: [{ type: "text", text: "run" }], client_id: "run", delivery: "pending" },
  { kind: "user_turn", turn: 2, blocks: [{ type: "text", text: "steer" }], client_id: "steer", delivery: "pending" },
  { kind: "turn_end", turn: 1, stop_reason: "end_turn", cost_usd: 1 },
  { kind: "input_unbound", client_id: "steer" },
  { kind: "input_submitted", client_id: "steer" },
];
unboundEvents.forEach((event, i) => chat.handleEvent(event, { replayed: true, seq: i + 1 }));
const unboundRow = [...el("chatLog").children].reverse().find((r) => r.className === "turn unboundturn" && !r.removed);
out.unbound = {
  text: unboundRow.children[0].children[0].textContent,
  state: unboundRow.children[0].children[3].textContent,
  associated: store.getState().chat.turns.some((t) => t.clientId === "steer"
    || t.segments.some((s) => s.clientId === "steer")),
};
chat.handleEvent({ kind: "input_resend_available", client_id: "steer", reason: "session_lost" },
  { replayed: true, seq: 6 });
out.unboundResend = {
  label: unboundRow.children[0].children[3].textContent,
  button: unboundRow.children[0].children[3].children[0].textContent,
};
chat.handleEvent({ kind: "input_interrupt_uncertain", client_id: "steer" }, { replayed: true, seq: 7 });
chat.handleEvent({ kind: "input_submitted", client_id: "steer" }, { replayed: true, seq: 8 });
out.lateSubmission = {
  label: unboundRow.children[0].children[3].textContent,
  button: unboundRow.children[0].children[3].children[0].textContent,
};
store.queueChatUserTurn("old-session", [{ type: "text", text: "old" }]);
chat.handleEvent({ kind: "input_state", client_id: "old-session", state: "acceptance_uncertain" });
const beforeOtherSession = sent.length;
chat.handleHello({ id: "different-session", agent: "ready" });
out.otherSessionQueries = sent.slice(beforeOtherSession);
input.value = "current draft";
const oldRow = liveRows().find((r) => r.dataset.clientId === "old-session");
const manualButton = oldRow.children[0].children[3].children[0];
let manualWarning = "";
globalThis.confirm = (message) => { manualWarning = message; return false; };
manualButton.listeners.click[0]();
out.manualCancelled = input.value;
globalThis.confirm = (message) => { manualWarning = message; return true; };
manualButton.listeners.click[0]();
out.manualRecovery = { text: input.value, warning: manualWarning };
chat.handleHello({ id: "durable-query", agent: "ready" }, { durableInputs: true, durablePrincipal: "user-a", durableProject: "project-a" });
sendMessage("unacknowledged");
const lostAckId = sent.at(-1).client_id;
const beforeLostAckReconnect = sent.length;
out.lostAckId = lostAckId;
// Simulate a reload: the in-memory pending row disappears, not tab storage.
store.dropChatUserTurn(lostAckId);
chat.handleHello({ id: "durable-query", agent: "ready" }, { durableInputs: true, durablePrincipal: "user-a", durableProject: "project-a" });
chat.handleLive();
out.lostAckQuery = sent.slice(beforeLostAckReconnect);
input.value = "untouched";
chat.handleEvent({ kind: "input_state", client_id: lostAckId, state: "acceptance_uncertain" });
out.lostAckBeforeCopy = input.value;
out.lostAckState = store.getState().chat.pendingUser.find((p) => p.clientId === lostAckId).state;
store.setConnection("live");
const sameSessionUncertain = liveRows().find((r) => r.dataset.clientId === lostAckId);
out.sameSessionUncertain = {
  text: input.value,
  buttons: sameSessionUncertain.children[0].children[3].children.map((b) => b.textContent),
};
const crossAttachment = store.reserveChatAttachment("upload");
store.completeChatAttachment(crossAttachment, { path: "images/kept.png", url: "/asset/kept.png", bytes: 3, mediaType: "image/png" });
sendMessage("cross-session pending");
const crossId = sent.at(-1).client_id;
const beforeCrossSession = sent.length;
chat.handleHello({ id: "other-durable", agent: "ready" }, { durableInputs: true, durablePrincipal: "user-a", durableProject: "project-a" });
const crossEntry = store.getState().chat.pendingUser.find((p) => p.clientId === crossId);
const crossRow = liveRows().find((r) => r.dataset.clientId === crossId);
out.crossSessionPending = {
  state: crossEntry?.state, text: crossRow.children[0].children[0].textContent,
  button: crossRow.children[0].children[3].children[0].textContent,
  frames: sent.slice(beforeCrossSession),
};
chat.handleHello({ id: "other-durable", agent: "ready" }, { durableInputs: true, durablePrincipal: "user-b", durableProject: "project-a" });
out.otherPrincipalVisible = store.getState().chat.pendingUser.some((p) => p.clientId === crossId);
location.pathname = "/other/";
chat.handleHello({ id: "other-durable", agent: "ready" }, { durableInputs: true, durablePrincipal: "user-a", durableProject: "project-b" });
out.otherProjectVisible = store.getState().chat.pendingUser.some((p) => p.clientId === crossId);
location.pathname = "/";
const beforeReload = sent.length;
chat.handleHello({ id: "new-session", agent: "ready" }, { durableInputs: true, durablePrincipal: "user-a", durableProject: "project-a" });
const restoredDraft = store.getState().chat.pendingUser.find((p) => p.clientId === crossId);
out.reloadedDraft = { state: restoredDraft?.state, blocks: restoredDraft?.blocks, frames: sent.slice(beforeReload) };
store.dropChatUserTurn(crossId);
const beforeNonDurable = sent.length;
chat.handleHello({ id: "new-session", agent: "ready" }, { durableInputs: false, durablePrincipal: "user-a", durableProject: "project-a" });
const nonDurableRow = liveRows().find((r) => r.dataset.clientId === crossId);
out.nonDurableRecovery = { text: nonDurableRow.children[0].children[0].textContent,
  button: nonDurableRow.children[0].children[3].children[0].textContent, frames: sent.slice(beforeNonDurable) };
store.dropChatUserTurn(crossId);
const beforeViewer = sent.length;
chat.handleHello({ id: "viewer-only", agent: "ready" }, { durableInputs: false, durablePrincipal: "user-a", durableProject: "project-a" });
const viewerRecoveryRow = liveRows().find((r) => r.dataset.clientId === crossId);
out.viewerRecovery = { buttonDisabled: !!viewerRecoveryRow.children[0].children[3].children[0].disabled,
  frames: sent.slice(beforeViewer) };
chat.handleHello({ id: "new-session", agent: "ready" }, { durableInputs: true, durablePrincipal: "user-a", durableProject: "project-a" });
const savedSetItem = sessionStorage.setItem;
sessionStorage.setItem = () => { throw new Error("quota"); };
input.value = "keep on quota";
const beforeQuota = sent.length;
el("chatSend").listeners.click[0]();
out.quotaFailure = { text: input.value, frames: sent.slice(beforeQuota), toast: el("toast").textContent };
sessionStorage.setItem = savedSetItem;
chat.handleHello({ id: "handshake", agent: "ready" }, { durableInputs: false, durablePrincipal: "user-a", durableProject: "project-a" });
canSendNow = false;
input.value = "handshake draft";
const beforeHandshake = sent.length;
const beforeHandshakeStorage = JSON.stringify([...tabStorage]);
el("chatSend").listeners.click[0]();
el("chatSend").listeners.click[0](); // a double click cannot queue a second send
out.handshakeGap = { text: input.value, frames: sent.slice(beforeHandshake),
  unchangedStorage: beforeHandshakeStorage === JSON.stringify([...tabStorage]), toast: el("toast").textContent };
chat.handleHello({ id: "handshake", agent: "ready" }, { durableInputs: true, durablePrincipal: "user-a", durableProject: "project-a" });
canSendNow = true;
chat.handleLive();
out.handshakeAfterHello = { type: sent.at(-1).type, text: input.value,
  saved: [...tabStorage.values()].some((value) => value.includes("handshake draft")) };
chat.handleEvent({ kind: "user_turn", turn: 1, client_id: sent.at(-1).client_id,
  blocks: [{ type: "text", text: "handshake draft" }], delivery: "pending" });
canSendNow = false;
input.value = "original draft";
el("chatSend").listeners.click[0]();
input.value = "edited programmatically";
const beforeEditedLive = sent.length;
canSendNow = true;
chat.handleLive();
out.editedDeferred = { text: input.value, frames: sent.slice(beforeEditedLive), toast: el("toast").textContent };
canSendNow = false;
input.value = "cancelled draft";
el("chatSend").listeners.click[0]();
const cancelDeferred = el("chatSend").inserted.find((node) => node.textContent === "Cancel pending send");
cancelDeferred.listeners.click[0]();
const beforeCancelledLive = sent.length;
canSendNow = true;
chat.handleLive();
out.cancelledDeferred = { text: input.value, frames: sent.slice(beforeCancelledLive), hidden: cancelDeferred.hidden };
out.deferredScopeChanges = [];
for (const [name, nextSession, nextPrincipal, nextProject] of [
  ["session", "other-session", "user-a", "project-a"],
  ["principal", "scope-session", "user-b", "project-a"],
  ["project", "scope-session", "user-a", "project-b"],
  ["first", "scope-session", "user-a", "project-a"],
]) {
  chat.handleHello({ id: "scope-session", agent: "ready" }, name === "first" ? {}
    : { durableInputs: true, durablePrincipal: "user-a", durableProject: "project-a" });
  canSendNow = false;
  input.value = name + " draft";
  el("chatSend").listeners.click[0]();
  const beforeScopeLive = sent.length;
  chat.handleHello({ id: nextSession, agent: "ready" },
    { durableInputs: true, durablePrincipal: nextPrincipal, durableProject: nextProject });
  canSendNow = true;
  chat.handleLive();
  out.deferredScopeChanges.push({ name, text: input.value,
    turns: sent.slice(beforeScopeLive).filter((frame) => frame.type === "turn"), toast: el("toast").textContent });
}

// Built-in slash commands: handled by the pane or sent as a `command` frame, never
// as a turn; any other slash text is an ordinary message.
chat.handleHello({ id: "cmd-session", agent: "ready", usage: {
  cost_usd: 0.25, tokens: {}, context: { used_tokens: 24000, window_tokens: 200000 } } });
store.setChatModel("titan/qwen");
store.clearChatBanner();
store.clearChatAttachments();
canSendNow = true;
input.value = "";
const slash = (text) => {
  sent.length = 0;
  store.clearChatBanner();
  const pendingBefore = store.getState().chat.pendingUser.length;
  input.value = text;
  el("chatSend").listeners.click[0]();
  const banner = store.getState().chat.banner;
  return { frames: [...sent], composer: input.value, banner: banner && banner.text,
    newPending: store.getState().chat.pendingUser.length - pendingBefore };
};
out.slashHelp = slash("/help");
out.slashStatus = slash("  /status ");
out.slashCompact = slash("/compact keep the pinout notes");
out.slashCompactBare = slash("/compact");
out.slashClear = slash("/CLEAR");
out.slashParsed = ["/compact x", "/compact", "/clear", "/status", "/help", "/foo", "/compactify",
  "compact", " /compact  a\nb ", "/", "//clear", "/ compact"].map((t) => [t, parseSlashCommand(t)]);
store.clearChatBanner();
out.slashUnknown = slash("/foo bar");
out.slashPath = slash("/etc/passwd is odd");
const attachmentId = store.reserveChatAttachment("upload");
store.completeChatAttachment(attachmentId, { path: "uploads/a.png", url: "u", bytes: 1, mediaType: "image/png" });
out.slashWithAttachment = slash("/compact");
store.clearChatAttachments();
// A server refusal names the command: shown as a notice, the text back in the empty composer.
slash("/compact keep this");
chat.handleRefused("A turn is running. Wait for it to finish, or stop it, then try again.", null, "compact");
out.slashRefused = { banner: store.getState().chat.banner.text, composer: input.value };
input.value = "typed since";
slash("/clear");
input.value = "typed since";
chat.handleRefused("/clear is not supported by this backend", null, "clear");
out.slashRefusedKeepsTyped = input.value;
// A manual compaction's progress is a notice for the live event only.
store.clearChatBanner();
const compactionBanner = (event, replayed = false) => {
  store.clearChatBanner();
  chat.handleEvent({ kind: "compaction", context_tokens: 100, at: 1, ...event }, { replayed });
  const banner = store.getState().chat.banner;
  return banner && [banner.kind, banner.text];
};
out.manualCompaction = {
  running: compactionBanner({ state: "running", reason: "Manual compaction started", trigger: "manual" }),
  completed: compactionBanner({ state: "completed", reason: "Manual compaction completed", trigger: "manual" }),
  failed: compactionBanner({ state: "failed", reason: "Backend refused compaction", trigger: "manual" }),
  skipped: compactionBanner({ state: "skipped", reason: "Nothing to compact: the conversation is too small", trigger: "manual" }),
  replayed: compactionBanner({ state: "completed", reason: "Manual compaction completed", trigger: "manual" }, true),
  idle: compactionBanner({ state: "completed", reason: "Idle compaction completed" }),
};
canSendNow = false;
out.slashWhileConnecting = slash("/compact");
canSendNow = true;
online = false;
out.slashOffline = slash("/clear");
online = true;
store.clearChatBanner();

sent.length = 0;
const modelLessRoot = {
  nodeType: 9,
  querySelector(selector) {
    return selector === "#chatModelInput" ? null : document.querySelector(selector);
  },
};
initChat({
  send: (frame) => { sent.push(frame); return true; },
  root: modelLessRoot,
  modelControl: false,
});
out.restrictedModelControl = {
  mountedWithoutInput: true,
  sent: sent.filter((f) => f.type === "set_model").map((f) => f.model),
};
console.log(JSON.stringify(out));
process.exit(0);
"""


@pytest.fixture(scope="module")
def observed(tmp_path_factory):
    harness = tmp_path_factory.mktemp("chat-js") / "harness.mjs"
    harness.write_text(HARNESS, encoding="utf-8")
    proc = subprocess.run(
        ["node", str(harness), str(STATIC)],
        capture_output=True,
        text=True,
        timeout=60,
        # A fixed zone, so the local time the pane draws is known: UTC+8, no DST.
        env={**os.environ, "TZ": "Australia/Perth"},
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def test_slash_help_and_status_are_answered_in_the_page_and_never_sent(observed):
    help_ = observed["slashHelp"]
    assert help_["frames"] == [] and help_["composer"] == "" and help_["newPending"] == 0
    for usage in ("/help", "/status", "/compact [instructions]", "/clear"):
        assert usage in help_["banner"]
    status = observed["slashStatus"]
    assert status["frames"] == [] and status["composer"] == "" and status["newPending"] == 0
    assert status["banner"].startswith("Model: titan/qwen. Context window: ")
    assert "(12%)" in status["banner"]
    assert "Cost so far: $0.2500" in status["banner"] and status["banner"].endswith("Agent: ready.")


def test_slash_compact_and_clear_go_out_as_command_frames_not_turns(observed):
    compact = observed["slashCompact"]
    assert compact["frames"] == [
        {"type": "command", "name": "compact", "args": "keep the pinout notes"}
    ]
    assert compact["composer"] == "" and compact["newPending"] == 0 and compact["banner"] is None
    assert observed["slashCompactBare"]["frames"] == [{"type": "command", "name": "compact"}]
    # The name is matched without regard to case, and the text around it trimmed.
    assert observed["slashClear"]["frames"] == [{"type": "command", "name": "clear"}]
    assert observed["slashClear"]["newPending"] == 0


def test_only_a_known_command_name_with_nothing_attached_is_a_command(observed):
    parsed = dict(observed["slashParsed"])
    assert parsed["/compact x"] == {"name": "compact", "args": "x"}
    assert parsed["/compact"] == {"name": "compact", "args": ""}
    assert parsed[" /compact  a\nb "] == {"name": "compact", "args": "a\nb"}
    assert parsed["/clear"] == {"name": "clear", "args": ""}
    for text in ("/foo", "/compactify", "compact", "/", "//clear", "/ compact"):
        assert parsed[text] is None
    for key, text in (("slashUnknown", "/foo bar"), ("slashPath", "/etc/passwd is odd")):
        sent = observed[key]
        assert [f["type"] for f in sent["frames"]] == ["turn"]
        assert sent["frames"][0]["blocks"] == [{"type": "text", "text": text}]
        assert sent["newPending"] == 1
    attached = observed["slashWithAttachment"]
    assert [f["type"] for f in attached["frames"]] == ["turn"]
    assert attached["frames"][0]["blocks"] == [
        {"type": "image_path", "path": "uploads/a.png"},
        {"type": "text", "text": "/compact"},
    ]


def test_a_refused_command_is_a_notice_and_gives_the_text_back_to_an_empty_composer(observed):
    assert observed["slashRefused"] == {
        "banner": "A turn is running. Wait for it to finish, or stop it, then try again.",
        "composer": "/compact keep this",
    }
    assert observed["slashRefusedKeepsTyped"] == "typed since"


def test_only_a_live_manual_compaction_raises_a_notice(observed):
    assert observed["manualCompaction"] == {
        "running": ["info", "Compacting the conversation."],
        "completed": ["info", "The conversation was compacted."],
        "failed": ["error", "Backend refused compaction."],
        "skipped": ["info", "Nothing to compact: the conversation is too small."],
        "replayed": None,
        "idle": None,
    }


def test_a_command_that_cannot_be_sent_stays_in_the_composer(observed):
    for key, text in (("slashWhileConnecting", "/compact"), ("slashOffline", "/clear")):
        result = observed[key]
        assert result["frames"] == [] and result["composer"] == text


def test_durable_delivery_replays_each_input_and_resend_requires_confirmation(observed):
    assert observed["durableSteer"] == ["original", "steer", "Delivery uncertain", "Resend"]
    assert observed["cancelledResend"] == 0
    resend = observed["durableResend"]
    assert "may already have run" in resend["warning"]
    assert resend["frame"]["type"] == "resend"
    assert resend["frame"]["client_id"] == "d2"
    assert resend["frame"]["new_client_id"] != "d2"
    assert observed["durableLatest"] == "local"
    assert observed["interruptedResend"] == "Resend"
    assert observed["acceptedLabel"] == "Accepted"
    assert observed["withdrawFrame"] == {"type": "withdraw", "client_id": "d3"}
    assert observed["failedLabel"] == "Failed: The message was not delivered. Try again."
    assert observed["restoredQueue"] == "draft"
    assert observed["restoredBeforeCopy"] == {"text": "draft", "uploads": 0, "rows": 2}
    assert observed["restoredOrder"] == ["text", "user", "restored", "restored"]
    assert observed["restoredReplay"]["text"] == "again\n\ndraft"
    assert observed["restoredReplay"]["uploads"] == [["image/png", [1, 2, 3]]]
    assert observed["restoredReplay"]["attachments"] == [["done", "images/restored.png"]]
    assert "may already have run" in observed["restoredReplay"]["warning"]
    assert observed["restoredOtherTab"] == {"text": "other tab draft", "uploads": 1, "rows": 1}
    assert "could not be copied" in observed["restoredFailure"]["toast"]
    assert observed["restoredFailure"]["state"] == "error"
    assert observed["partialRetry"] == {
        "text": "partial\n\ndraft",
        "attempts": 3,
        "states": ["done", "done"],
    }
    assert observed["uncertainPending"] == "acceptance_uncertain"
    assert observed["heldStatusQuery"] == []
    assert observed["statusQuery"] == [{"type": "input_status", "client_id": "ack-uncertain"}]
    assert observed["otherSessionQueries"] == []
    assert observed["manualCancelled"] == "current draft"
    assert observed["manualRecovery"]["text"] == "old\n\ncurrent draft"
    assert "may already have run" in observed["manualRecovery"]["warning"]
    assert observed["lostAckQuery"] == [
        {"type": "input_status", "client_id": observed["lostAckId"]}
    ]
    assert observed["lostAckBeforeCopy"] == "untouched"
    assert observed["lostAckState"] == "acceptance_uncertain"
    assert observed["sameSessionUncertain"] == {
        "text": "untouched",
        "buttons": ["Copy to composer", "Dismiss"],
    }
    assert observed["crossSessionPending"] == {
        "state": "acceptance_uncertain",
        "text": "cross-session pending",
        "button": "Copy to composer",
        "frames": [],
    }
    assert observed["otherPrincipalVisible"] is False
    assert observed["otherProjectVisible"] is False
    assert observed["reloadedDraft"] == {
        "state": "acceptance_uncertain",
        "blocks": [
            {"type": "image_path", "path": "images/kept.png"},
            {"type": "text", "text": "cross-session pending"},
        ],
        "frames": [],
    }
    assert observed["nonDurableRecovery"] == {
        "text": "cross-session pending",
        "button": "Copy to composer",
        "frames": [],
    }
    assert observed["viewerRecovery"] == {"buttonDisabled": False, "frames": []}
    assert observed["quotaFailure"]["text"] == "keep on quota"
    assert observed["quotaFailure"]["frames"] == []
    assert "browser storage" in observed["quotaFailure"]["toast"]
    assert observed["handshakeGap"]["text"] == "handshake draft"
    assert observed["handshakeGap"]["frames"] == []
    assert observed["handshakeGap"]["unchangedStorage"] is True
    assert "will be sent when the connection is ready" in observed["handshakeGap"]["toast"]
    assert observed["handshakeAfterHello"] == {"type": "turn", "text": "", "saved": True}
    assert observed["editedDeferred"]["text"] == "edited programmatically"
    assert observed["editedDeferred"]["frames"] == []
    assert "draft changed" in observed["editedDeferred"]["toast"]
    assert observed["cancelledDeferred"] == {
        "text": "cancelled draft",
        "frames": [],
        "hidden": True,
    }
    for item in observed["deferredScopeChanges"]:
        assert item["text"] == item["name"] + " draft"
        assert item["turns"] == []
        assert "review the draft and send again" in item["toast"]
    assert observed["absenceBeforeCopy"] == {
        "text": "draft after uncertainty",
        "state": "Not accepted ",
    }
    assert observed["absenceAfterCopy"] == "maybe\n\ndraft after uncertainty"
    assert [item[0] for item in observed["multipleRestored"]] == ["one", "two"]
    assert "steering" in observed["multipleRestored"][0][1]
    assert "follow-up" in observed["multipleRestored"][1][1]
    assert all(
        "images were omitted" in item[1] and "truncated" in item[1]
        for item in observed["multipleRestored"]
    )
    assert "images were omitted" in observed["omittedOnly"][0]
    assert observed["omittedOnly"][1] is True
    assert observed["ackOnly"] == {
        "pending": False,
        "user": [{"type": "text", "text": "saved"}],
    }
    assert observed["unbound"] == {
        "text": "steer",
        "state": "Submitted",
        "associated": False,
    }
    assert observed["unboundResend"] == {"label": "Submitted; session lost", "button": "Resend"}
    assert observed["lateSubmission"] == {
        "label": "Submitted; interruption uncertain",
        "button": "Resend",
    }


FEED_KINDS = ("user", "thinking", "text", "run", "card", "error")


def test_every_feed_item_shows_its_time_in_the_readers_zone_with_the_full_time_on_hover(observed):
    today = observed["feedTimes"]["today"]
    # The server's epoch-millisecond `at`, 02:05:09 UTC on 21 Nov 2026, drawn as
    # Perth's 10:05; a segment's time is its first delta's, not the later one's.
    for kind in FEED_KINDS:
        item = today[kind]
        assert item["hidden"] is False, kind
        assert "10:05" in item["text"], kind
        assert item["dateTime"].startswith("2026-11-21T02:05:"), kind
        assert "10:05:" in item["title"] and "2026" in item["title"], kind
        assert "AWST" in item["title"] or "+8" in item["title"], kind
    assert today["user"]["dateTime"] == "2026-11-21T02:05:09.000Z"
    assert today["thinking"]["dateTime"] == "2026-11-21T02:05:10.000Z"
    assert today["text"]["dateTime"] == "2026-11-21T02:05:11.000Z"
    assert today["run"]["dateTime"] == today["card"]["dateTime"] == "2026-11-21T02:05:13.000Z"
    assert today["error"]["dateTime"] == "2026-11-21T02:05:15.000Z"
    # The call's card says when its result came back.
    assert "Result" in today["card"]["title"] and "10:05:14" in today["card"]["title"]
    assert "Result" not in today["run"]["title"]


def test_a_feed_time_is_the_hour_alone_for_today_and_carries_the_date_when_older(observed):
    today, older = observed["feedTimes"]["today"], observed["feedTimes"]["older"]
    for kind in FEED_KINDS:
        assert older[kind]["text"].endswith(today[kind]["text"]), kind
        assert len(older[kind]["text"]) > len(today[kind]["text"]), kind
        assert "19" in older[kind]["text"], kind
        assert older[kind]["dateTime"].startswith("2026-11-19T02:05:"), kind


def test_an_item_whose_event_carried_no_time_shows_none(observed):
    for kind in FEED_KINDS:
        assert observed["feedTimes"]["none"][kind]["hidden"] is True, kind
        assert observed["feedTimes"]["none"][kind]["text"] == "", kind


def test_a_message_not_yet_logged_shows_when_this_tab_sent_it(observed):
    pending = observed["feedTimes"]["pending"]
    assert pending["hidden"] is False
    assert pending["dateTime"] == "2026-11-21T04:00:00.000Z"
    assert "12:00" in pending["text"]


def test_an_approval_card_and_an_upload_action_show_their_time(observed):
    for kind in ("permission", "action"):
        item = observed["feedTimes"][kind]
        assert item["hidden"] is False, kind
        assert item["dateTime"] == "2026-11-21T02:05:09.000Z", kind
        assert "10:05" in item["text"], kind


def test_automatic_continuation_is_a_closed_non_user_disclosure(observed):
    expected = {
        "kind": "msg assistant",
        "authorHidden": True,
        "userTextHidden": True,
        "open": False,
        "label": "Automatic workflow continuation",
        "text": "Continue the design.",
    }
    assert observed["automaticContinuations"] == [expected, expected]
    assert observed["automaticStaysOpen"] is True


def test_a_platform_continuation_is_annealage_s_folded_note_not_the_person_s_message(observed):
    note = {
        "kind": "msg assistant",
        "authorHidden": True,
        "userTextHidden": True,
        "noteHidden": False,
        "open": False,
        "label": "Annealage continued a turn that was cut off",
        "text": "[System note from Annealage: your previous turn was cut off]",
    }
    live, replayed, person = observed["platformContinuations"]
    assert live == note and replayed == note
    assert (person["kind"], person["userTextHidden"], person["noteHidden"], person["text"]) == (
        "msg user",
        False,
        True,
        "Carry on.",
    )


def test_native_touch_selection_marks_message_text_not_rows_or_controls(observed):
    assert observed["pendingNativeSelection"] == {"text": True, "row": False}
    assert observed["loggedNativeSelection"] == {"text": True, "row": False}
    assert observed["markdownNativeSelection"] == {
        "prose": True,
        "code": True,
        "control": True,
        "block": False,
    }


def test_native_touch_selection_marks_disclosure_text_not_controls(observed):
    assert observed["thinkingNativeSelection"] == {"text": True, "summary": True, "card": False}
    assert observed["errorNativeSelection"] == {"summary": True, "card": False, "body": 2}
    assert observed["toolNativeSelection"] == {"body": 1, "summary": True, "card": False}


def test_a_page_opened_while_the_agent_is_down_shows_why(observed):
    banner = observed["bannerFromHello"]
    assert (banner["kind"], banner["text"]) == ("error", "log omp in")
    assert "401 no credentials" in json.dumps(banner)
    # The owner reads fixed words, never the backend's remediation or stderr.
    assert observed["bannerRendered"] == "The agent could not start. Try again."
    # Sending is what starts a closed or failed agent again.
    assert observed["sendDisabledWhileDown"] is False
    # Viewer-only: Send, the box, Attach and Interrupt are off, each with a reason.
    assert all(disabled and title for disabled, title in observed["viewerOnly"])
    assert observed["afterViewerOnly"] == [False, False]


def test_only_a_live_agent_error_raises_the_banner(observed):
    assert observed["bannerFromReplay"] is None
    assert observed["bannerFromLive"] == "new trouble"
    assert observed["errorWhileStarting"] == "new trouble"
    assert observed["errorOnceReady"] is None


def test_the_agents_question_leaves_the_banner_when_the_human_answers(observed):
    assert observed["attentionBanner"] == "demo: circuit checkpoint: OK?"
    assert observed["afterAnswer"] is None
    assert observed["errorAfterTurn"] == "still broken"
    assert observed["afterReplayedAnswer"] is None


def test_a_refused_message_goes_back_in_front_of_what_was_typed_since(observed):
    assert observed["clearedOnSend"] == ""
    assert observed["afterRefusal"] == "first\n\ndraft"
    assert observed["refusalToast"] == (
        "the agent is connecting, so this message was not sent; it is back in the box"
    )


def test_a_message_is_a_row_marked_sending_from_the_moment_of_sending(observed):
    sending = {
        "cls": "msg user sending",
        "text": "first",
        "mark": "Sending",
        "markTitle": "",
        "retry": [],
    }
    assert observed["sendingRow"] == [sending]
    # Refused: the row stays as "Not sent" with the reason and a Retry, and the
    # message is also back in the composer.
    assert observed["refusedRow"] == [
        {
            "cls": "msg user notsent",
            "text": "first",
            "mark": "Not sent ",
            "markTitle": "the agent is connecting, so this message was not sent",
            "retry": ["Retry", "Dismiss"],
        }
    ]
    assert observed["refusedStates"] == ["failed"]


def test_retry_sends_the_message_again_and_the_server_s_user_turn_replaces_its_row(observed):
    retried = observed["retried"]
    assert (retried["frames"], retried["type"], retried["newId"]) == (1, "turn", True)
    assert retried["rows"] == [
        {
            "cls": "msg user sending",
            "text": "first",
            "mark": "Sending",
            "markTitle": "",
            "retry": [],
        }
    ]
    assert retried["states"] == ["sending"]
    # Logged: the confirmed row takes its place, no duplicate pending row, and
    # the turn carries the server's own times.
    assert observed["afterLogged"] == {"rows": [], "states": [], "startedAt": 5000}
    assert observed["endedAt"] == 9000


def test_the_hops_of_a_message_are_reported_by_client_id_and_never_its_text(observed):
    assert observed["diagForMessage"] == [
        "msg_send:first",
        "msg_shown:first",
        "msg_send:retry",
        "msg_shown:retry",
        "msg_logged:retry",
    ]


def test_a_message_lost_in_a_drop_is_sent_once_more_on_the_new_connection(observed):
    assert observed["lostRowSending"][0]["text"] == "lost one"
    assert observed["beforeReplayEnds"] == {"composer": "", "resent": 0}
    after = observed["afterReplayEnds"]
    # The same client id, so the server can drop a duplicate; nothing restored.
    assert after["resent"] == [["turn", True, "lost one"]]
    assert after["composer"] == "" and after["states"] == ["sending"]
    assert "never arrived" not in after["toast"]


def test_a_message_still_unanswered_after_its_resend_goes_back_with_a_not_sent_row(observed):
    assert observed["lostComposer"] == "lost one"
    assert "never arrived; it is back in the box" in observed["lostToast"]
    assert observed["framesAfterSecondDrop"] == 1, "resent once, not on every connection"
    assert observed["pending"] == ["failed"]
    assert observed["lostRow"] == [
        {
            "cls": "msg user notsent",
            "text": "lost one",
            "mark": "Not sent ",
            "markTitle": "The connection dropped before it arrived",
            "retry": ["Retry", "Dismiss"],
        }
    ]


def test_the_status_line_says_what_the_agent_is_doing_and_nothing_else_writes_it(observed):
    assert observed["statusNoLog"]["text"] == "Idle"
    assert observed["statusNoLog"]["state"] == "idle"
    # An open turn: the elapsed time runs from the server's time for it, and
    # the running tool is the detail.
    assert (observed["statusWorking"]["text"], observed["statusWorking"]["state"]) == (
        "Working 4:12",
        "working",
    )
    assert observed["statusTurnStarted"] == str(1800000000000 - 252000)
    assert observed["statusTool"] == "Working 4:12 \u00b7 Agent action"
    assert observed["statusToolDone"] == "Working 4:12"
    assert observed["statusLater"] == "Working 5:12"
    assert (observed["statusWaiting"]["text"], observed["statusWaiting"]["state"]) == (
        "Waiting for you",
        "waiting",
    )
    assert (observed["statusPaused"]["text"], observed["statusPaused"]["state"]) == (
        "Paused",
        "paused",
    )
    assert (observed["statusStarting"]["text"], observed["statusStarting"]["state"]) == (
        "Working",
        "working",
    )
    assert observed["statusBackToWorking"] == "working"


def test_a_finished_turn_shows_its_end_as_a_local_time_with_the_date_when_not_today(observed):
    finished = observed["statusFinished"]
    assert finished["text"] == finished["expected"] and finished["state"] == "idle"
    assert finished["paneWorking"] is False
    other = observed["statusFinishedOtherDay"]
    assert other["text"] == other["expected"]
    assert other["text"] != finished["text"]


def test_a_message_not_yet_logged_is_working_never_idle_or_the_previous_turns_finish(observed):
    assert observed["statusAfterPrevious"]["text"].startswith("Finished ")
    assert (observed["statusSending"]["text"], observed["statusSending"]["state"]) == (
        "Working",
        "working",
    )
    # Logged: its turn is open, so it is working.
    assert observed["statusLogged"]["state"] == "working"


def test_the_agent_is_not_starting_before_anything_has_said_so(observed):
    for case in ("statusBeforeHello", "statusSignedOut"):
        assert observed[case] == {"text": "Not connected", "state": "idle"}, case
    # Only a hello or an agent_status that says "connecting" is the agent starting.
    assert observed["connectingBeforeAndAfterHello"] == [["idle", True], ["working", False]]


def test_a_job_that_ended_never_reads_as_working_whatever_the_transcript_holds(observed):
    ended = observed["statusJobEndedOpenTurn"]
    assert ended["text"] == ended["expected"] and ended["state"] == "idle"
    assert ended["paneWorking"] is False
    failed = observed["statusJobFailed"]
    assert failed["text"] == failed["expected"] and failed["state"] == "stopped"
    assert observed["statusJobLost"] == "Stopped: the agent was lost"
    assert observed["statusJobRunning"] == "working"
    assert observed["activityViolations"] == []


def test_an_agent_that_closed_with_an_error_is_stopped_and_an_ordinary_close_is_not(observed):
    closed = observed["statusClosedError"]
    assert closed["text"] == closed["expected"] and closed["state"] == "stopped"
    assert (observed["statusClosedNormal"]["text"], observed["statusClosedNormal"]["state"]) == (
        "Idle",
        "idle",
    )
    assert observed["statusViewerOnly"]["text"] == "Idle"
    assert observed["statusViewerOnly"]["title"].startswith("This server runs viewer-only")


def test_a_failure_shows_in_the_banner_with_its_action_and_clears_with_the_failure(observed):
    assert observed["bannerBefore"] is True
    assert observed["failureBanner"] == {
        "hidden": False,
        "kind": "error",
        "text": "Can't reach the agent. Retrying\u2026",
        "action": "Retry now",
        "actionHidden": False,
        "closeHidden": True,
    }
    # The pane only tells the window; the page acts on it.
    assert observed["failureActions"] == ["retry"]
    assert observed["offlineBanner"] == {
        "text": "You're offline. Messages send when you're back.",
        "actionHidden": True,
    }
    assert observed["failureCleared"] == {
        "hidden": True,
        "actionHidden": True,
        "closeHidden": False,
    }


def test_the_header_shows_the_conversation_s_usage_from_the_hello_and_live_events(observed):
    tokens_fact = "Tokens: 1,200 in, 300 out, 45,000 read from the cache, 900 written to it"
    assert observed["usageFromHello"] == {
        "readouts": [
            {
                "usage": "context",
                "val": "12%",
                "unit": "context",
                "hidden": False,
                "title": "Context window: 24,500 of 200,000 tokens (12%)",
            },
            {
                "usage": "cost",
                "val": "$0.431",
                "unit": "cost",
                "hidden": False,
                "title": "Cost so far: $0.4312\n" + tokens_fact,
            },
        ],
        "title": "Context window: 24,500 of 200,000 tokens (12%)\n"
        "Cost so far: $0.4312\n" + tokens_fact,
        "hidden": False,
    }
    # A replayed usage event is older than the hello; each is the whole
    # conversation's, so the live one replaces what was shown.
    assert observed["usageAfterReplay"] == ["12%", "$0.431"]
    live = observed["usageLive"]
    assert [(r["usage"], r["val"], r["hidden"]) for r in live["readouts"]] == [
        ("context", "75%", False),
        ("cost", "$0.431", True),
    ]
    assert live["title"] == (
        "Context window: 150,000 of 200,000 tokens (75%)\n"
        "Cost so far: unknown\n"
        "Tokens: 5 in, unknown out, unknown read from the cache, unknown written to it"
    )
    assert observed["usageSummaryText"] == "12% context, $0.431 cost"
    assert observed["usageZeroCost"] == "$0.000", "a zero cost is a figure, not unknown"
    assert observed["contextLabel"] == "Context window: 24,500 of 200,000 tokens (12%)"
    assert observed["badContext"] is None
    assert observed["zeroContext"] == "0%"
    assert observed["usageHiddenWhenUnknown"] is True
    assert observed["usageHiddenAfterReset"] is True, (
        "a new conversation's usage is not the old one's"
    )


def test_a_document_s_chip_says_how_its_action_ended(observed):
    assert observed["documentAfterAction"] == {
        "state": "ended",
        "message": "Submit to Datum: sent",
    }


def test_a_datum_upload_prompts_for_and_sends_the_source_url(observed):
    assert observed["sourceUrlPrompt"] == "Original URL"
    assert observed["uploadActionRequest"] == {
        "url": "/upload/action?t=tok",
        "body": {
            "upload": "u-2",
            "action": "datum",
            "source_url": "https://manufacturer.example/sheet.pdf",
        },
    }


def test_a_card_whose_decision_could_not_be_sent_stays_answerable(observed):
    assert observed["cardWhileOffline"]["pending"] == [["pr_a_1", None]]
    assert "Not sent" in observed["cardWhileOffline"]["toast"]
    assert observed["cardSent"] == [["pr_a_1", "allow"]]


def test_a_new_connection_reconciles_the_cards_shown(observed):
    # The same conversation: the card may be answered again (the replay
    # retires it if the decision did land).
    assert observed["cardAfterReconnect"] == [["pr_a_1", None]]
    # Another conversation: its cards are not this one's.
    assert observed["cardsAfterNewSession"] == []


def test_the_pane_root_says_whether_a_turn_runs_since_when_and_what_waits(observed):
    idle = {"pending": "0"}
    running = {"working": "", "turnStarted": "1000", "pending": "0"}
    assert observed["paneIdle"] == idle
    # The start is when the live user_turn arrived, and stays put.
    assert observed["paneStarted"] == running
    assert observed["paneLater"] == running
    assert observed["paneTwoOpen"] == {**running, "pending": "2"}
    assert observed["paneOneOpen"] == {**running, "pending": "1"}
    assert observed["paneAfterReconnect"] == running
    assert observed["paneEnded"] == idle
    assert observed["paneSecondStarted"] == {**running, "turnStarted": "4000"}
    assert observed["paneInterrupted"] == idle
    # A steer carries on the work the steered turn started.
    assert observed["paneSteered"] == {**running, "turnStarted": "10000"}
    assert observed["paneSteerEnded"] == idle
    # Connected mid-turn: the start is when this page first saw the turn.
    assert observed["paneMidTurnConnect"] == {
        "working": "",
        "turnStarted": "90000",
        "pending": "1",
    }
    assert observed["paneAfterReset"] == idle


def test_delivery_tracking_does_not_add_metadata_to_the_transcript(observed):
    queued = observed["queuedDelivery"]
    assert [(turn["turn"], turn["state"], turn["complete"]) for turn in queued] == [
        (1, "queued", False)
    ]
    acknowledged = observed["acknowledgedDelivery"]
    assert [(turn["turn"], turn["state"], turn["complete"]) for turn in acknowledged] == [
        (1, "provider_ack", True)
    ]
    final = observed["finalDelivery"]
    assert [(turn["turn"], turn["state"]) for turn in final] == [
        (1, "provider_ack"),
        (2, "uncertain"),
        (3, "rejected"),
    ]
    assert all(not turn["deliveryVisible"] for turn in final)
    assert all(turn["cost"] is None for turn in final)
    assert final[0]["source"] == "counter_regression"


def test_the_model_field_offers_the_listed_models_from_an_empty_field(observed):
    assert observed["modelOptions"] == ["opus", "haiku"]
    # Emptied on focus, so the datalist offers every model; the current one
    # stays visible as the placeholder and comes back if nothing is typed.
    assert observed["modelOnFocus"] == ["", "opus"]
    assert observed["modelOnBlurUntyped"] == "opus"


def test_a_half_typed_model_survives_a_refocus_and_is_sent(observed):
    assert observed["modelAfterRefocus"] == "hai"
    assert observed["modelSent"] == ["haiku"]


def test_products_can_omit_the_live_model_picker(observed):
    assert observed["restrictedModelControl"] == {
        "mountedWithoutInput": True,
        "sent": [],
    }


def test_pause_has_the_same_safe_explanation_live_and_after_reload(observed):
    assert (
        observed["pausedLive"]
        == observed["pausedReload"]
        == [
            "A viewer paused the agent during this turn.",
            False,
            "Turn 4 · Code: viewer_pause",
            {"text": "Stopped: a viewer paused the agent", "state": "stopped"},
        ]
    )
    assert observed["replayedStop"] == [
        {"text": "Stopped: the model provider reported an error", "state": "stopped"},
        None,
    ]


def test_delayed_error_uses_its_own_turn_and_only_known_codes_are_disclosed(observed):
    assert observed["idleFailure"] == "Authentication failed. Check the agent’s sign-in."
    assert observed["delayedBanner"] is None
    assert observed["delayedErrors"] == [[1, 2], [2, 1], [3, 0]]
    assert observed["delayedCard"] == [
        "The model provider’s rate limit was reached. Try again later.",
        "Turn 1 · Code: rate_limit · provider_rate_limited",
    ]
    assert observed["unknownAgentError"] == [
        "The agent reported an error.",
        False,
        "Turn 2 · Code: error",
    ]


def test_recovery_needs_live_backend_activity_and_preserves_error_history(observed):
    assert observed["errorAfterSend"] == "Check credentials"
    assert observed["errorWhileQueued"] == "Check credentials"
    assert observed["errorAfterOldActivity"] == "Check credentials"
    assert observed["errorAfterAck"] is None
    assert observed["activityRecovery"] == [None, None]
    assert observed["errorAfterRecoveredHello"] is None
    assert observed["unrelatedErrorSurvives"] == "Export failed"
    assert observed["errorHistory"] == [
        {
            "remediation": "Check credentials",
            "stderr": "No API key found",
            "at": None,
            "diagnostic": {"code": "error", "turn": 1, "faultCode": None},
        }
    ]
    assert observed["errorHistoryVisible"] == [
        "The agent reported an error.",
        "Turn 1 · Code: error",
    ]
    assert observed["replayedHistory"] == [[1, 1], [2, 1], [3, 0]]
    assert observed["bannerAfterHistory"] is None


def test_long_tool_stream_is_grouped_in_its_turn_and_keeps_inspection_state(observed):
    assert observed["toolGroup"] == {
        "tag": "details",
        "className": "toolgroup",
        "collapsed": True,
        "summary": "120 agent actions, 1 failed",
        "count": 0,
        "nextTurnTools": 0,
    }
    assert observed["inspectionPreserved"] == [True, True, 92, 240]
    assert observed["programmaticExpansionScroll"] == [None, None]
    assert observed["anchoredScrollTop"] == 300
    assert observed["followingScrollTop"] == 2000


def test_single_tool_run_shows_its_safe_label_and_reveals_open_content(observed):
    assert observed["singleToolSummary"] == "Starting a stage review"
    assert observed["stageReviewExpansion"] == {
        "group": {"block": "nearest"},
        "groupTail": None,
        "card": {"block": "nearest"},
        "cardTail": None,
        "detail": "Reviewing Controller, Ethernet and root.",
    }


def test_the_owner_sees_neither_a_tools_name_nor_its_input_nor_its_result(observed):
    owner = observed["ownerText"]
    everything = " ".join(
        str(owner[key]) for key in ("run", "status", "changePermission", "otherPermission", "toast")
    ).lower()
    for leaked in (
        "loom",
        "build",
        "board_",
        "add_footprint",
        "kicad",
        "rsvg",
        ".loom",
        "designs/src",
        "notes/import",
        "main.ato",
        "drc",
        "u1",
        "wrote",
        "mcp__",
    ):
        assert leaked not in everything, leaked
    # The two calls are one run of neutral cards that carry no input or result body.
    assert owner["cards"] == [1, 1]
    assert "2 agent actions, 1 running" in owner["run"]
    assert owner["status"].endswith("Agent action")
    assert "The agent asks to change the project." in owner["changePermission"]
    assert "The agent asks to run an action." in owner["otherPermission"]
    assert owner["allowButtons"] == ["Allow", "Always allow (this project)", "", "Deny"]
    assert owner["toast"].startswith("Agent action:")


def test_a_product_describes_a_call_from_its_input_in_owner_words(observed):
    owner = observed["ownerText"]
    assert "The agent asks to edit the circuit (part U3)" in owner["described"]
    assert "Editing the circuit (2)" in owner["describedRun"]


def test_interleaved_prose_stays_around_its_own_inline_tool_run(observed):
    assert observed["inlineOrder"] == [
        "text:Alpha.",
        "tools:a1,a2",
        "text:Beta.",
        "tools:b1",
        "text:Gamma.",
    ]
    assert observed["inlineLateResult"] == {
        "sameNodes": True,
        "sameCard": True,
        "body": 1,
        "summaryA": "2 agent actions, 1 failed",
        "summaryB": "Agent action, 1 running",
        "inspector": [True, True, 42],
        "nextTurn": ["next"],
    }
    assert observed["inlineReplayOrder"] == observed["inlineOrder"]
    assert observed["inlineReplayResult"] == 1


def test_different_tools_get_their_own_line_and_only_repeats_are_counted(observed):
    assert observed["mixedTools"] == [
        "2 agent actions",
        "3 agent actions, 1 failed",
        "Agent action",
    ]


def test_thinking_is_a_closed_block_in_event_order_and_never_raises_activity(observed):
    thinking = observed["thinkingBlocks"]
    assert thinking["order"] == ["thinking", "text", "thinking"]
    assert thinking["initiallyClosed"] is True
    assert thinking["opened"] is True
    assert thinking["body"] == "weigh it more"
    assert thinking["bodyReveal"] == {"block": "nearest"}
    assert thinking["noteReveal"] is None
    assert thinking["noteHidden"] is False
    assert thinking["bannerKept"] == "Check credentials"


def test_a_held_message_released_at_live_is_not_restored_as_lost(observed):
    assert observed["heldRestored"] == ""
    assert observed["heldPending"] == 1


def test_compaction_lifecycle_is_an_accessible_observation_with_details(observed):
    assert observed["compactionInitiallyHidden"] is True
    labels = {
        "eligible": "Compaction eligible",
        "skipped": "Compaction skipped",
        "running": "Compaction last observed running",
        "completed": "Compaction completed",
        "failed": "Compaction failed",
        "unknown": "Compaction outcome unknown",
    }
    for state, label in labels.items():
        item = observed["compactionLifecycle"][state]
        assert item["hidden"] is False
        assert item["tag"] == "details"
        assert item["label"] == label
        assert "Time:" in item["detail"] and "unknown" not in item["detail"].split(" · ")[0]
        assert "Reason: Idle threshold reached" in item["detail"]
        assert (
            "Context: unknown tokens" if state == "unknown" else "Context: 12,345 tokens"
        ) in item["detail"]


def test_compaction_snapshot_replay_and_reset_are_ordered_by_sequence(observed):
    assert observed["compactionSnapshot"]["label"] == "Compaction completed"
    assert observed["compactionAfterOlderHistory"] == observed["compactionSnapshot"]
    assert observed["compactionAfterLive"]["label"] == "Compaction last observed running"
    assert observed["compactionAfterNewerReset"]["hidden"] is True
    assert observed["compactionAfterResetOlderHistory"]["hidden"] is True
    assert observed["compactionAfterNullSnapshot"]["hidden"] is True
    assert observed["compactionHostedSnapshot"]["label"] == "Compaction last observed running"
    assert observed["compactionHostedAfterOlderHistory"] == observed["compactionHostedSnapshot"]
    assert observed["compactionAfterSessionChange"] is True
