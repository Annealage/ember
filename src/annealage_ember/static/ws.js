/**
 * Browser side of the /ws transport: reads the per-run token out of the URL
 * once, connects, exchanges hello and replay, dispatches server events, and
 * drives the topbar connection indicator. Reconnection uses capped
 * exponential backoff and never stops on its own except for the two cases
 * that retrying cannot fix within this page load: a protocol-version
 * mismatch, and a confirmed refusal.
 *
 * This module is the only place the token is held: the TOKEN module variable,
 * and a copy in this tab's sessionStorage, which is what lets a reload keep
 * working (the fragment it arrived in is stripped, so a reloaded page has no
 * other way to get it back). Never localStorage, which every tab of the origin
 * shares and which outlives the tab: sessionStorage is this tab's alone, so a
 * new tab, a bookmark or a URL picked from the browser's history carries no
 * token and needs the printed link, exactly as before, and the copy goes with
 * the tab. What the copy does cost is disk: a browser keeps a tab's
 * sessionStorage in its profile, to restore the tab after a crash, beside the
 * history that already holds any `#t=` link opened in it. That is the residual
 * risk the printed link was accepted with (a profile file the agent's shell
 * can read), now also for a tab opened by the single-use `#n=` link, which
 * held its token in memory alone. The alternative, a page that signs out on
 * every reload, is what sends the human back to the reusable `#t=` link.
 *
 * A page with no token is not refused here: behind `tailscale serve` the
 * server may know the human by their tailnet login, which the browser never
 * sees, so the page connects anyway and the server decides. Every request then
 * goes without `?t=` (`withToken`), and `whoami()` says who the server took
 * the page to be.
 *
 * This module never writes the product's state and knows nothing about what
 * the product shows. What the product needs from the socket it hands in to
 * `initWs` (the product's main module is where the two meet):
 *
 * - `onEvent`, `{kind: fn(event)}`, handles the event kinds the chat pane has
 *   no use for: the product's own (the ones it registered server-side, e.g.
 *   Mesh's `models_changed`) and `review_changed`, which review.js's
 *   `onEvent` handles for a product that uses it. A kind listed there goes to
 *   its handler and nowhere else; the server already refuses a product kind
 *   that collides with a generic one. Only a live event is handed on: the
 *   replay a connection opens with (the session's whole history, for a new
 *   page) is what already happened, which `onLive` covers.
 * - `onLive` runs on every successful handshake, the first and every
 *   reconnect, after the connection is marked live: the product stops its
 *   fallback poll there and refetches whatever an event it missed while the
 *   socket was down would have told it, since a replayed product event is not
 *   handed to its handler (above).
 * - `onFallback` runs when the socket stops being the live channel for a
 *   while (a downtime longer than one backoff interval, a protocol mismatch,
 *   a confirmed refusal): the product starts whatever poll keeps its view
 *   current without the socket. ws.js owns the decision of when; the product
 *   owns the poll's mechanics, so the push and the poll never both run.
 * - `onGated` runs each time `beforeConnect` answers false: there is nothing
 *   to connect to (a hosted project with no running worker), which is a
 *   steady state and not a failed connection. No fallback is armed and no
 *   socket or probe is attempted; the gate is asked again on a slow timer.
 *   The product shows the snapshot it has and stops any poll it started.
 * - `onDiagnostic({event, attempt, ...detail})` receives each transport
 *   transition worth monitoring (`socket_closed`, `probe`, `fallback`,
 *   `refused`, `protocol_mismatch`, `gate_closed`, `gate_error`, `live`), so
 *   a product can report why the page left the socket. A throwing reporter
 *   never affects the transport.
 * - `connTitles` overrides the indicator's tooltips by state, for a product
 *   whose live channel means something more specific than "updates".
 *
 * `onHello` and `onAgentEvent` are the chat pane's two inbound hooks:
 * `onHello` receives the hello frame's `session` object and, as a second
 * argument, its `{compaction, seq}` snapshot once per connection (including
 * reconnects). `onAgentEvent` receives every event neither this module nor a product
 * handler takes, replayed ones included, with `{replayed}` saying which.
 * Paged history adds `{history:true, initial, seq}` and history_page /
 * history_page_end lifecycle events around each batch; history_error reports
 * a retryable read failure. Only the first page advances the transport cursor.
 * chat.js, not this module, decides what an event means. The returned `send`
 * is this module's only outbound capability, so a turn, permission, pause or
 * interrupt frame still goes out over the one socket this closure owns, with
 * no second connection or second reconnect policy.
 *
 * `dispatchCall` is the product's method table, and it is what makes a `call`
 * frame do something: this module owns the correlation (answer the id, exactly
 * once, whatever happened) and knows nothing about what any method means.
 * `onPaused` receives the pause flag from the hello frame and from each live
 * `pause_changed` event, so its caller has one path to reconcile rather than
 * two; a replayed one is not passed on, since the hello already said what the
 * flag is now.
 *
 * Recovery is silent. The page's lifecycle (`visibilitychange` to visible,
 * `pageshow`, `resume`, `online`) checks the socket at once: one that is not
 * open, or that has heard nothing for twice the server's ping interval (a tab
 * the phone froze), is closed and reopened immediately with the backoff reset,
 * and a hosted page with no worker asks the gate again at once. Nothing about
 * this is shown. A failure is entered (`store.setConnectionFailure`) only once
 * the page has been visible for 10 s without being live (hidden time does not
 * count), or at once for a definite one: the sign-in is refused (a probe 403,
 * a front 401) or the protocol has moved on. It clears when the socket is live
 * again or the gate is closed (no worker, which is not a failure). The
 * `ember:failure-action` window event with action `retry` reconnects now. The
 * fallback poll runs underneath regardless, unannounced.
 *
 * Transport diagnostics for the page's own log go out as `ember:diag` window
 * events (`page_hidden`, `page_shown`, `page_frozen`, `page_resumed`,
 * `page_online`, `page_offline`, and `msg_written` for each `turn` frame
 * `send` handles, with the socket's `ready_state` and `buffered` bytes).
 */

import { store } from "./store.js";
import { showError, toast } from "./ui.js";
import { appUrl } from "./url.js";

// protocol.py's PROTOCOL_VERSION. Stamped on every frame `send` writes, so
// no caller carries a version of its own that could fall behind this one.
const PROTOCOL_VERSION = 2;

const BASE_BACKOFF_MS = 500; // also the "one backoff interval" the fallback poll waits out
const MAX_BACKOFF_MS = 15000;
const GATE_RETRY_MS = 5000; // how often a closed gate (no worker) is asked again

// How long a connection attempt is given to prove it is alive, from the
// moment connect() constructs the socket: past this, with no message
// (open's own hello included) having reset the clock, the socket is
// treated as dead whether it never reached OPEN at all or opened and then
// went quiet with no close event of its own (a laptop that slept, a NAT
// mapping dropped silently).
//
// This must stay at least twice the server's PING_INTERVAL (http/ws.py,
// currently 5 seconds), because those pings are the only traffic an
// otherwise idle connection carries and they are what distinguishes idle
// from dead. Set below that and a healthy connection with nothing to say
// gets closed and reopened forever; set far above it and a phone that lost
// its network waits too long before falling back to polling. Three missed
// pings is the compromise.
const LIVENESS_TIMEOUT_MS = 15000;

const REFUSED_MESSAGE =
  "This page's link has gone stale (the server was restarted since it was " +
  "opened). Reopen the URL printed in the terminal to get a working one.";
// The refusal of a page that holds no token, which the server has decided on
// the human's tailnet login alone (or on nothing, off the tailnet).
const SIGN_IN_MESSAGE =
  "Sign in: this page needs your tailnet login to be allowed on this " +
  "server, or the link with its token. Ask whoever runs it to add your " +
  "login, or open the link printed in the terminal.";
const MISMATCH_MESSAGE =
  "This page is running an older build than the server now speaks. " +
  "Reload the page to pick up the current one.";

// The server's ping cadence (http/ws.py PING_INTERVAL). A socket that has
// heard nothing for twice this is dead, whatever its readyState still says.
const PING_INTERVAL_MS = 5000;
const STALE_AFTER_MS = 2 * PING_INTERVAL_MS;
// How long the page must be visible and not live before a failure is shown.
const FAILURE_VISIBLE_MS = 10000;
// Lifecycle events arrive together (visibilitychange, pageshow, online); one
// reconnect serves them all.
const KICK_DEBOUNCE_MS = 1000;

const FAILURES = {
  signed_out: { message: "You're signed out.", action: "sign_in" },
  protocol: { message: "Loom has been updated.", action: "reload" },
  unreachable: { message: "Can't reach the agent. Retrying…", action: "retry" },
  offline: { message: "You're offline. Messages send when you're back.", action: "none" },
};

/**
 * Reads and consumes the per-run token from location.hash: "#t=<token>"
 * directly, or "#n=<nonce>", a single-use login nonce traded once through
 * POST /login for the token. The nonce form is what the server puts in the
 * URL it launches a browser with, because that URL sits on a command line
 * any local process can read; the printed "#t=" link is the reusable one.
 * A fragment is never sent to a server, which is why the token travels
 * here rather than in the path or a query parameter for the initial page
 * load; it is promoted to a query parameter only for the one request that
 * needs it, the /ws handshake, because a browser cannot set headers on
 * that handshake and this is the only channel left that is not the
 * subprotocol field.
 *
 * The fragment is stripped from the visible URL unconditionally, whether
 * or not a token was found in it, and before the nonce is traded: a token
 * left visible in the address bar survives a bookmark and a screen share,
 * both of which are wider exposure than the "never sent to a server"
 * property the fragment was chosen for in the first place. The token found
 * is kept in this tab's sessionStorage (the header comment says why), and a
 * page whose URL carries none, a reload above all, takes that copy instead.
 * A nonce the server refuses (spent or expired) leaves the copy, if the tab
 * has one, or no token, and the page goes on as one opened without a link:
 * the server takes it by its tailnet login, or refuses it.
 */
async function extractToken() {
  const token = await tokenFromFragment();
  if (token) {
    keepToken(token);
    return token;
  }
  return storedToken();
}

async function tokenFromFragment() {
  const hash = location.hash;
  const params = hash.startsWith("#") ? new URLSearchParams(hash.slice(1)) : null;
  if (hash) {
    history.replaceState(null, "", location.pathname + location.search);
  }
  if (!params) return "";
  const token = params.get("t");
  if (token) return token;
  const nonce = params.get("n");
  if (!nonce) return "";
  try {
    const res = await fetch(appUrl("login"), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ nonce }),
    });
    if (!res.ok) return "";
    const data = await res.json();
    return typeof data.token === "string" ? data.token : "";
  } catch (err) {
    return "";
  }
}

// This tab's copy of the token. One key for the origin: one server is one
// origin with one browser token, the front door's apps included.
const TOKEN_KEY = "annealage-ember-token";

// Storage can refuse (a sandboxed frame, a browser set to block it), which
// costs only the reload: the page still has its token until then.
function storedToken() {
  try {
    return sessionStorage.getItem(TOKEN_KEY) || "";
  } catch (err) {
    return "";
  }
}

function keepToken(token) {
  try {
    sessionStorage.setItem(TOKEN_KEY, token);
  } catch (err) {
    // As above: nothing lost but the reload.
  }
}

// Top-level await: every module that imports this one (and so authToken)
// evaluates only once the token is known, whichever form it arrived in.
const TOKEN = await extractToken();

// What a refusal means depends on whether this page had a token to be
// refused: a stale link, or a login this server does not take.
const REFUSED = TOKEN ? REFUSED_MESSAGE : SIGN_IN_MESSAGE;

// Recovery is invisible: connecting, live and polling carry no label.
const CONN_LABEL = {
  connecting: "",
  live: "",
  polling: "",
  idle: "Idle",
  refused: TOKEN ? "Reopen URL" : "Sign in",
  failed: "",
};
// The generic tooltips; a product names what "live" and "polling" mean for
// it through `initWs`'s `connTitles`.
const CONN_TITLE = {
  connecting: "Connecting to the live update channel.",
  live: "Live: updates arrive without a reload.",
  polling: "Live updates are unavailable right now; falling back to polling.",
  idle: "The session is idle after a finished turn. Sending a message continues it.",
  refused: REFUSED,
};

/**
 * The per-run token, for the modules that authenticate a plain HTTP request
 * with it: an upload, the settings window, a transcript export, and any
 * token-gated route of the product's own. Reading it here rather than a
 * second `extractToken()` call is what keeps this module the token's only
 * holder (see the header comment): the fragment is already stripped from
 * `location.hash` by the time any other module's top-level code runs, since
 * this module evaluates first. Empty when the page has none, which is not a
 * refusal: the server may know the human by their tailnet login.
 */
export function authToken() {
  return TOKEN;
}

/**
 * `url` with the token added as `t`, or `url` unchanged when the page has
 * none: a request carries `?t=` only when there is a token to send. Every
 * route that asks for the token is named through this.
 */
export function withToken(url) {
  if (!TOKEN) return url;
  return url + (url.includes("?") ? "&" : "?") + "t=" + encodeURIComponent(TOKEN);
}

let whoamiAnswer = null;

/**
 * Who the server takes this page to be: `{login, name, via}`, `via` being
 * "tailscale" for a tailnet login (with the login and the display name) or
 * "token" for the holder of the link's token (login and name null); or null
 * when it takes the page to be nobody, or could not be asked. Asked once, at
 * `GET whoami`; a failure is not kept, so a later call asks again.
 */
export function whoami() {
  if (!whoamiAnswer) {
    whoamiAnswer = askWhoami().then((who) => {
      if (!who) whoamiAnswer = null;
      return who;
    });
  }
  return whoamiAnswer;
}

async function askWhoami() {
  try {
    const res = await fetch(withToken(appUrl("whoami")), { cache: "no-store" });
    if (!res.ok) return null;
    const data = await res.json();
    if (!data || (data.via !== "tailscale" && data.via !== "token")) return null;
    return {
      login: typeof data.login === "string" ? data.login : null,
      name: typeof data.name === "string" ? data.name : null,
      via: data.via,
    };
  } catch (err) {
    return null;
  }
}

function makeTabId() {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return window.crypto.randomUUID();
  }
  // Every browser this viewer targets has crypto.randomUUID; this only
  // covers an embedded WebView that stripped it. Uniqueness here only
  // needs to hold across the handful of tabs one person opens, not
  // cryptographic strength, since the tab id carries no authority: the
  // token or the tailnet login is what proves who may connect at all.
  return "t" + Math.random().toString(36).slice(2) + Date.now().toString(36);
}

const TAB_ID = makeTabId();

function wsPath() {
  return withToken(appUrl("ws"));
}

function wsUrl() {
  const scheme = location.protocol === "https:" ? "wss:" : "ws:";
  return `${scheme}//${location.host}${wsPath()}`;
}

/**
 * Connects, and keeps connecting, for the life of the page. See this
 * module's header for what each hook is for. `indicator` is the element the
 * connection state is shown on (default: `#connIndicator`); a page without
 * one passes null. `allowModelChange` controls whether `send` permits a
 * `set_model` frame; other frame types are unaffected.
 * `beforeConnect`, when supplied, is awaited before each socket attempt. A
 * false result means there is no worker to reach: `onGated` runs and the gate
 * is asked again later, with no fallback and no probe. A rejection displays
 * the failure and retries the gate on the ordinary backoff, with the fallback.
 */
export function initWs({
  onEvent = {},
  onLive = () => {},
  onFallback = () => {},
  onGated = () => {},
  onDiagnostic = () => {},
  onHello = () => {},
  onAgentEvent = () => {},
  onPaused = () => {},
  onRefused = () => {},
  dispatchCall = null,
  connTitles = {},
  indicator = document.getElementById("connIndicator"),
  allowModelChange = true,
  beforeConnect = null,
} = {}) {
  let ws = null;
  let opened = false; // true once this attempt's WebSocket has reached readyState OPEN
  let helloReady = false;
  let lastSeq = 0;
  // The session lastSeq is a position in: the hello's `session.id` when the
  // events counted in it arrived. A seq means nothing in another session's
  // log, so the server answers a hello whose session differs from the start.
  let seqSession = null;
  let liveAfter = 0;
  let attempt = 0;
  let stopped = false; // permanently done trying: protocol mismatch or a confirmed 403
  let fallbackFired = false; // whether this downtime episode has already switched to polling
  let fallbackTimer = null;
  let reconnectTimer = null;
  let gateError = null;
  let livenessTimer = null;
  let historyBefore = null;
  let initialHistoryExpected = false;
  let historyFloor = 0;
  const delivered = new Map();
  let hostedFeed = false;
  const interruptionIds = new Set();
  let gateClosed = false; // whether the last gate answer was false, so gate_closed is reported once per episode
  let connectEpoch = 0; // bumped by reconnectNow: a gate answer or probe already in flight from before it is ignored
  let lastRx = Date.now(); // when this socket last delivered anything
  let lastKick = -Infinity;
  let hiddenFlag = false;
  // The failure model: visible time spent not live, the failure shown (null
  // for none), and the timer that will show one.
  let downActive = false;
  let downMs = 0;
  let downSince = null; // when the page last became visible during this episode; null while hidden
  let failureTimer = null;
  let failureKind = null;

  function diag(event, detail = {}) {
    try {
      onDiagnostic({ event, attempt, ...detail });
    } catch (err) {
      // a reporter must never break the transport it reports on
    }
  }

  function emit(event, detail = {}) {
    try {
      if (typeof window.dispatchEvent === "function" && typeof CustomEvent === "function") {
        window.dispatchEvent(new CustomEvent("ember:diag", { detail: { event, ...detail } }));
      }
    } catch (err) {
      // a reporter must never break the transport it reports on
    }
  }

  const pageVisible = () => document.visibilityState !== "hidden";

  function clearFailure() {
    if (failureKind === null) return;
    failureKind = null;
    store.setConnectionFailure(null);
  }

  function failNow(kind) {
    if (failureKind === kind) return;
    failureKind = kind;
    clearTimeout(failureTimer);
    failureTimer = null;
    if (kind === "unreachable" || kind === "offline") store.setConnection("failed");
    store.setConnectionFailure({ kind, ...FAILURES[kind] });
  }

  function visibleElapsed() {
    return downMs + (downSince === null ? 0 : Date.now() - downSince);
  }

  function armFailureTimer() {
    clearTimeout(failureTimer);
    failureTimer = null;
    if (!downActive || failureKind !== null || downSince === null) return;
    failureTimer = setTimeout(onDownTimeout, Math.max(0, FAILURE_VISIBLE_MS - visibleElapsed()));
  }

  function onDownTimeout() {
    failureTimer = null;
    if (!downActive || stopped || failureKind !== null) return;
    if (visibleElapsed() < FAILURE_VISIBLE_MS) {
      armFailureTimer();
      return;
    }
    const offline = typeof navigator !== "undefined" && navigator.onLine === false;
    failNow(offline ? "offline" : "unreachable");
  }

  // The page has stopped being live: from here visible time counts.
  function startDown() {
    if (downActive || stopped) return;
    downActive = true;
    downMs = 0;
    downSince = pageVisible() ? Date.now() : null;
    armFailureTimer();
  }

  // No more failure timing, whatever is shown stays (a terminal failure).
  function settleDown() {
    downActive = false;
    downMs = 0;
    downSince = null;
    clearTimeout(failureTimer);
    failureTimer = null;
  }

  // Live again, or nothing to connect to: not a failure any more.
  function endDown() {
    settleDown();
    clearFailure();
  }

  // Same episode, but the ten seconds start over (the network came back, or
  // the failure shown was a different one).
  function restartDown() {
    clearFailure();
    if (!downActive) return;
    downMs = 0;
    downSince = pageVisible() ? Date.now() : null;
    armFailureTimer();
  }

  // A Map rather than the object itself, so an event kind can never resolve
  // to something the object inherited ("constructor", "toString").
  const productHandlers = new Map(Object.entries(onEvent));
  const titles = { ...CONN_TITLE, ...connTitles };

  function applyConnIndicator(state) {
    if (!indicator) return;
    const label = Object.hasOwn(CONN_LABEL, state.connection)
      ? CONN_LABEL[state.connection] : state.connection;
    indicator.textContent = label;
    indicator.title = titles[state.connection] || "";
    indicator.dataset.state = state.connection;
  }
  applyConnIndicator(store.getState());
  store.subscribe("connection", applyConnIndicator);

  function backoffDelay(n) {
    const raw = Math.min(MAX_BACKOFF_MS, BASE_BACKOFF_MS * Math.pow(2, n));
    // +/-25% jitter, so a server restart does not get every tab's next
    // retry landing on it in the same instant.
    return raw * (0.75 + Math.random() * 0.5);
  }

  // Returns whether the frame was actually written to the socket, rather
  // than nothing: a caller with no correlation id to match a reply against
  // (chat.js's set_model, tracked locally via pendingSetModel) needs to
  // know when this no-ops, because a false return means no frame went out
  // at all, so neither a confirming event nor a `refused` frame is ever
  // coming for it, and the caller must reconcile its own optimistic state
  // immediately instead of waiting on an answer that will never arrive.
  function send(frame) {
    if (frame.type !== "hello" && frame.type !== "turn" && !helloReady) return false;
    if (frame.type === "set_model" && !allowModelChange) return false;
    if (frame.type === "history") {
      if (frame.session_id !== seqSession
          || (frame.before !== null && !Number.isInteger(frame.before))) return false;
      if (!ws || ws.readyState !== WebSocket.OPEN) return false;
      historyBefore = frame.before;
      if (frame.before === null) initialHistoryExpected = true;
    }
    let written = false;
    if (ws && ws.readyState === WebSocket.OPEN && (helloReady || frame.type === "hello")) {
      ws.send(JSON.stringify({ ...frame, v: PROTOCOL_VERSION }));
      written = true;
    }
    if (frame.type === "turn") {
      emit("msg_written", {
        client_id: typeof frame.client_id === "string" ? frame.client_id : null,
        ready_state: ws ? ws.readyState : 3,
        buffered: (ws && ws.bufferedAmount) || 0,
        ok: written,
      });
    }
    return written;
  }

  function clearLiveness() {
    clearTimeout(livenessTimer);
    livenessTimer = null;
  }

  function resetLiveness() {
    clearTimeout(livenessTimer);
    livenessTimer = setTimeout(handleLivenessExpiry, LIVENESS_TIMEOUT_MS);
  }

  function handleLivenessExpiry() {
    livenessTimer = null;
    if (stopped || !ws) return;
    // Nothing reset the deadline: this attempt's socket never delivered a
    // single message since connect(), whether because it never reached
    // OPEN, opened but never got a hello back, or went quiet sometime
    // after that with no close event of its own. ws.close() is the one
    // action that produces a decision in every one of those cases: fired
    // while still CONNECTING it closes without ever having opened, which
    // handleClose routes to probeRefusal; fired on an OPEN socket it
    // routes to scheduleRetry instead.
    try {
      ws.close();
    } catch (err) {
      // already closing or closed; handleClose was already called or is imminent
    }
  }

  function connect() {
    if (stopped) return;
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    if (!gateClosed) startDown();
    if (beforeConnect) {
      const epoch = connectEpoch;
      Promise.resolve().then(beforeConnect).then((allowed) => {
        if (stopped || epoch !== connectEpoch) return;
        const banner = document.getElementById("err");
        if (gateError && banner?.textContent === gateError) {
          banner.textContent = "";
          banner.style.display = "none";
        }
        gateError = null;
        if (allowed) {
          gateClosed = false;
          openSocket();
        } else {
          scheduleGateRetry();
        }
      }, (error) => {
        if (stopped || epoch !== connectEpoch) return;
        gateError = `Live connection unavailable: ${error?.message || String(error)}`;
        if (error?.status === 401 || error?.status === 403) {
          // The front says this page's login is not (or no longer) good:
          // the banner names the fix, and the retry goes on beneath it.
          failNow("signed_out");
        } else {
          if (failureKind === "signed_out") restartDown();
          showError(gateError);
        }
        diag("gate_error", { message: String(error?.message || error).slice(0, 200) });
        scheduleRetry();
      });
      return;
    }
    openSocket();
  }

  // Drops the current socket without its close event meaning anything: every
  // handler below checks it is still the live socket.
  function dropSocket() {
    const old = ws;
    ws = null;
    opened = false;
    helloReady = false;
    clearLiveness();
    if (old) {
      try {
        old.close();
      } catch (err) {
        // already closing or closed
      }
    }
  }

  function openSocket() {
    dropSocket();
    startDown();
    let sock;
    try {
      sock = new WebSocket(wsUrl());
    } catch (err) {
      // Malformed URL or a browser that refuses to construct a WebSocket
      // (e.g. mixed content); nothing to learn from this beyond "try again
      // later", the same as any other pre-handshake failure.
      probeRefusal();
      return;
    }
    ws = sock;
    lastRx = Date.now();
    resetLiveness();
    sock.addEventListener("open", (event) => { if (ws === sock) handleOpen(event); });
    sock.addEventListener("message", (event) => { if (ws === sock) handleMessage(event); });
    sock.addEventListener("close", (event) => { if (ws === sock) handleClose(event); });
    // No separate handling in "error": the WebSocket spec fires close right
    // after error for every failure mode, and close is where readyState and
    // the close code are both available, so all decisions are made there.
    sock.addEventListener("error", () => {});
  }

  function handleOpen() {
    opened = true;
    const hello = {
      v: PROTOCOL_VERSION,
      type: "hello",
      last_seq: lastSeq,
      history_turns: 1,
      viewer: { tab_id: TAB_ID, w: window.innerWidth, h: window.innerHeight },
    };
    // Checked by the server when the token opened the socket; a page signed
    // in by its tailnet login has none to send.
    if (TOKEN) hello.token = TOKEN;
    if (seqSession !== null) hello.session_id = seqSession;
    send(hello);
  }

  function handleMessage(event) {
    // Any inbound frame, parseable or not, proves the transport is still
    // alive; this is the one reset shared by the "never got a hello"
    // and "went idle after hello" halves of the liveness deadline.
    resetLiveness();
    lastRx = Date.now();
    let frame;
    try {
      frame = JSON.parse(event.data);
    } catch (err) {
      return; // not a frame this client understands; nothing was sent that depends on a reply
    }
    if (frame.v !== PROTOCOL_VERSION) {
      // The server is expected to close with 4400 rather than send a frame
      // with the wrong v to a client that announced the right one; this is
      // a defensive second check in case a future server build ever sends
      // one frame before closing.
      handleProtocolMismatch();
      return;
    }
    if (frame.type === "hello") {
      handleHello(frame);
    } else if (frame.type === "event") {
      handleEvent(frame);
    } else if (frame.type === "input_state") {
      onAgentEvent({ kind: "input_state", ...frame }, { replayed: false });
    } else if (frame.type === "input_restored") {
      onAgentEvent({ kind: "input_restored", ...frame }, { replayed: false, seq: frame.seq });
    } else if (frame.type === "hosted_interrupted") {
      if (hostedFeed && frame.durable === true && typeof frame.event_id === "string"
          && frame.event_id && !interruptionIds.has(frame.event_id)) {
        interruptionIds.add(frame.event_id);
        onAgentEvent(
          { kind: "turn_interrupted", turn: frame.turn, reason: frame.reason },
          { hostedFeed: true, durable: true, provisional: false, replayed: !!frame.replayed },
        );
      }
    } else if (frame.type === "history_page") {
      handleHistoryPage(frame);
    } else if (frame.type === "history_error") {
      if (frame.session_id === seqSession && frame.requested_before === historyBefore
          && (!frame.initial || frame.through >= historyFloor)) {
        historyBefore = null;
        if (frame.initial && Number.isInteger(frame.through)) {
          lastSeq = Math.max(lastSeq, frame.through);
        }
        onAgentEvent({ kind: "history_error", ...frame }, { replayed: true, history: true });
      }
    } else if (frame.type === "call") {
      handleCall(frame);
    } else if (frame.type === "refused") {
      // Always sent in answer to something this page sent, and always
      // carrying a reason. Dropping it would leave the human watching for an
      // effect that is never coming, with the server's explanation of why
      // discarded one layer below the UI. A refused turn names itself with
      // the turn frame's own `client_id`, which chat.js uses to stop holding
      // that message; any other refusal carries no correlation id, so
      // onRefused cannot know which outstanding request it answers, and
      // chat.js uses it only to reset optimistic UI that has no other way to
      // learn a change was rejected.
      toast(frame.reason || "the server refused that request", false);
      onRefused(frame.reason || "", frame.client_id || null);
    }
    // "ping": nothing to do beyond the liveness reset above, which every
    // inbound frame already did. An unrecognised type from a same-version
    // server is simply a frame this build of the page has no use for, not an
    // error.
  }

  /**
   * Run one server-initiated `call` and answer it, exactly once.
   *
   * Every path builds a reply, and that is the point: the server holds a
   * pending future per call id with a model waiting on it, so a call this page
   * cannot serve has to say so rather than be left to time out. `dispatchCall`
   * is optional for the same reason, rather than assumed present.
   *
   * Not awaited by the caller: `handleMessage` must return to the socket's
   * message loop immediately, or a capture that takes 200 ms would stall every
   * event queued behind it, including the `turn_end` ending the very turn this
   * call belongs to. Nothing in here may therefore reject, since there is no
   * caller left to catch it.
   */
  async function handleCall(frame) {
    let reply;
    try {
      if (!dispatchCall) throw new Error("this viewer does not serve calls");
      const result = await dispatchCall(frame.method, frame.params);
      // `result` is a required key on this frame, and `undefined` would drop
      // out of JSON.stringify entirely and be refused by the server's
      // whitelist validation, so a method that returns nothing sends {}.
      reply = { v: PROTOCOL_VERSION, type: "result", id: frame.id,
                result: result === undefined ? {} : result };
    } catch (err) {
      reply = { v: PROTOCOL_VERSION, type: "error", id: frame.id,
                error: { code: (err && err.code) || "viewer_failed",
                         message: String((err && err.message) || err) } };
    }
    try {
      send(reply);
    } catch (err) {
      // The socket went between the guard inside `send` and the write itself.
      // Nothing to do and nothing lost: the server fails every call pending on
      // a closed connection the moment it notices, without waiting out the
      // timeout.
    }
  }

  function handleHello(frame) {
    if (frame.protocol !== PROTOCOL_VERSION) {
      handleProtocolMismatch();
      return;
    }
    // lastSeq is not moved forward here: it advances only as events arrive,
    // so a connection that drops partway through the replay below resumes
    // from the last event it actually received rather than skipping the
    // rest. It goes back to the start when the server answers from the
    // start: a different session than the one it counted (the server ignored
    // the position), or a log that has not reached it (a different run of
    // the log), so the replay that follows is not taken for duplicates.
    const session = frame.session && frame.session.id ? frame.session.id : null;
    if (session !== seqSession || frame.seq < lastSeq) {
      lastSeq = 0;
      delivered.clear();
      interruptionIds.clear();
      historyFloor = 0;
    }
    initialHistoryExpected = lastSeq === 0;
    historyBefore = null;
    seqSession = session;
    hostedFeed = frame.hosted_feed === true;
    // Everything up to here is replay of what already happened; only a later
    // seq is live (chat.js raises no notification for a replayed attention).
    liveAfter = frame.seq;
    const recovered = attempt > 0 || fallbackFired;
    attempt = 0;
    fallbackFired = false;
    clearTimeout(fallbackTimer);
    fallbackTimer = null;
    endDown();
    // The chat must apply the authenticated project, principal and input
    // capability before any user frame can leave this socket.
    onHello(frame.session, { compaction: frame.compaction, seq: frame.seq, hostedFeed,
      durableInputs: frame.durable_inputs === true, durablePrincipal: frame.durable_principal,
      durableProject: frame.durable_project, resendAsNew: frame.resend_as_new === true });
    helloReady = true;
    store.setConnection("live");
    if (recovered) diag("live", { recovered: true });
    onLive();
    // The pause flag comes with the greeting for the same reason: this tab may
    // have connected long after it was set, and `pause_changed` only reaches a
    // client that was attached when it happened.
    onPaused(!!(frame.session && frame.session.paused));
    // Identity and capabilities were applied before the socket became live.
  }

  function handleHistoryPage(frame) {
    if (frame.session_id !== seqSession || !Array.isArray(frame.events)) return;
    if (frame.initial) {
      if (!initialHistoryExpected || frame.through < historyFloor) return;
      initialHistoryExpected = false;
    } else {
      if (historyBefore === null || frame.requested_before !== historyBefore) return;
      historyBefore = null;
    }
    // A retry of an unreadable initial page can overlap output already shown
    // live. Rebuild that transcript from real sequenced events, not by appending
    // yesterday's deltas after today's. Normal scrollback never rebuilds it.
    const replace = !!frame.initial && delivered.size > 0;
    let entries = frame.events;
    if (replace) {
      const merged = new Map(delivered);
      for (const entry of entries) merged.set(entry.seq, entry.event);
      entries = [...merged].sort((a, b) => a[0] - b[0])
        .map(([seq, event]) => ({ seq, event }));
    }
    const meta = {
      replayed: true, history: true, initial: !!frame.initial, replace, through: frame.through,
    };
    store.batch(() => {
      onAgentEvent({ kind: "history_page", page: frame }, meta);
      for (const entry of entries) {
        if (!Number.isInteger(entry.seq) || (!replace && delivered.has(entry.seq))) continue;
        delivered.set(entry.seq, entry.event);
        const kind = entry.event?.kind;
        if (kind !== "pause_changed" && !productHandlers.has(kind)) {
          onAgentEvent(entry.event, { ...meta, seq: entry.seq });
        }
      }
      onAgentEvent({ kind: "history_page_end", page: frame }, meta);
    });
    // Prepending older pages never rewinds the live transport's cursor.
    if (frame.initial && Number.isInteger(frame.through)) {
      lastSeq = Math.max(lastSeq, frame.through);
    }
  }

  function handleEvent(frame) {
    // Each event once, in order: the server can send an event twice around
    // the moment a connection is registered (its replay, then a broadcast
    // scheduled before the replay finished), and never sends seqs out of
    // order otherwise.
    if (frame.seq <= lastSeq) return;
    lastSeq = frame.seq;
    if (delivered.has(frame.seq)) return;
    delivered.set(frame.seq, frame.event);
    const event = frame.event;
    const kind = event && event.kind;
    if (kind === "session_reset") {
      delivered.clear();
      historyFloor = frame.seq;
      historyBefore = null;
      initialHistoryExpected = false;
    }
    // History rather than news: the hello already carried the current pause
    // flag, and onLive already refetched what a product event would, so
    // replaying either would only put back a state that has since changed
    // (a pause set before a restart, which the new process does not hold),
    // or refetch once per event in the history.
    const replayed = frame.seq <= liveAfter;
    if (kind === "pause_changed") {
      if (!replayed) onPaused(!!event.paused);
    } else if (productHandlers.has(kind)) {
      if (!replayed) productHandlers.get(kind)(event);
    } else {
      onAgentEvent(event, {
        replayed, seq: frame.seq, hostedFeed,
        durable: frame.durable === true, provisional: frame.provisional === true,
      });
    }
  }

  function handleProtocolMismatch() {
    stopped = true;
    settleDown();
    clearLiveness();
    clearTimeout(fallbackTimer);
    clearTimeout(reconnectTimer);
    if (ws) {
      try {
        ws.close();
      } catch (err) {
        // already closing or closed; nothing left to do
      }
    }
    showError(MISMATCH_MESSAGE);
    diag("protocol_mismatch");
    store.setConnection("polling");
    failNow("protocol");
    onFallback();
  }

  function handleClose(event) {
    const wasOpened = opened;
    opened = false;
    helloReady = false;
    ws = null;
    clearLiveness();
    if (stopped) return;
    diag("socket_closed", { opened: wasOpened, code: event.code });
    if (wasOpened && event.code === 4400) {
      handleProtocolMismatch();
      return;
    }
    if (wasOpened) {
      // A drop after a successful handshake: the Origin and Host checks and
      // the token or login already passed once for this page, so there is
      // nothing to diagnose, only a network blip, a laptop sleep or a server
      // restart to wait out.
      //
      // The state has to stop saying "live" here, before scheduleRetry arms
      // the fallback timer, because that timer's own guard skips the switch
      // to polling when it finds the connection live. Leaving it live across
      // a drop makes that guard read a state this close never cleared, and
      // the fallback never fires at all: the page then shows a live socket
      // and runs neither the push nor the poll, which is the exact outcome
      // the fallback exists to prevent.
      startDown();
      store.setConnection("connecting");
      scheduleRetry();
      return;
    }
    // Never reached "open". Per the WebSocket platform contract this looks
    // identical whether the cause was a refused token or login, a rejected
    // Origin or Host, or the server simply being unreachable: every browser
    // reports a pre-handshake failure as the same reasonless abnormal
    // closure, with no status code and no body exposed to script.
    // probeRefusal tells a refusal apart from a transient outage by asking
    // the same question over plain HTTP instead, where the status code is
    // visible.
    probeRefusal();
  }

  async function probeRefusal() {
    if (stopped) return;
    const epoch = connectEpoch;
    try {
      const res = await fetch(wsPath(), { cache: "no-store" });
      if (stopped || epoch !== connectEpoch) return;
      diag("probe", { status: res.status });
      if (res.status === 403) {
        // Confirmed: this exact request, over a channel that does expose
        // its status, was refused before any upgrade was attempted. Per
        // the auth design, 403 on /ws is emitted by the Origin, Host, token
        // and login checks, which is the only way a request already reaching
        // this same origin fails here; further retries with the same
        // credentials would repeat forever, so the socket path is
        // abandoned for this page load and the fallback poll takes over
        // for good.
        //
        // Only 403 is terminal, and every other status falls through to a
        // retry on purpose. A healthy server answers this same probe with
        // 400, because the probe is a plain GET carrying no upgrade headers
        // and the route reaches the handshake and rejects it there: that
        // status means the page was accepted and the socket failure was
        // transient, which is exactly the case worth retrying. (A plain GET
        // needs no Origin for a tailnet login, which is what lets the probe,
        // which a browser sends without one, tell the two apart for a page
        // with no token too.)
        diag("refused");
        stopped = true;
        settleDown();
        clearTimeout(fallbackTimer);
        fallbackTimer = null;
        store.setConnection("refused");
        showError(REFUSED);
        failNow("signed_out");
        onFallback();
        return;
      }
      // The front's own sign-in refusal: not terminal, since signing in
      // again lets the retry through, but named now rather than after 10 s.
      if (res.status === 401) failNow("signed_out");
    } catch (err) {
      if (stopped || epoch !== connectEpoch) return;
      diag("probe", { status: 0, message: String(err?.message || err).slice(0, 200) });
      // The probe failed too (offline, DNS, TLS): no more information than
      // the WebSocket attempt already gave. Falls through to the ordinary
      // retry path below.
    }
    scheduleRetry();
  }

  // No worker to reach: not a failure, so no fallback. The poll a previous
  // downtime started is the product's to stop (`onGated`).
  function scheduleGateRetry() {
    if (stopped) return;
    endDown();
    clearTimeout(reconnectTimer);
    clearTimeout(fallbackTimer);
    fallbackTimer = null;
    fallbackFired = false;
    attempt = 0;
    if (!gateClosed) {
      gateClosed = true;
      diag("gate_closed");
    }
    onGated();
    reconnectTimer = setTimeout(connect, GATE_RETRY_MS * (0.75 + Math.random() * 0.5));
  }

  function scheduleRetry() {
    if (stopped) return;
    clearTimeout(reconnectTimer);
    if (!fallbackFired && fallbackTimer === null) {
      // Only armed once per downtime episode: repeated failures before it
      // fires must not stack a second timer that fires again later and
      // re-runs the switch-to-polling step redundantly.
      fallbackTimer = setTimeout(() => {
        fallbackTimer = null;
        if (stopped || fallbackFired || store.getState().connection === "live") return;
        fallbackFired = true;
        diag("fallback");
        store.setConnection("polling");
        onFallback();
      }, BASE_BACKOFF_MS);
    }
    reconnectTimer = setTimeout(connect, backoffDelay(attempt));
    attempt++;
  }

  // Reconnect now, whatever state the transport is in: the socket (if any)
  // is dropped, the backoff forgotten, and the gate asked again at once.
  function reconnectNow(source, force = false) {
    if (stopped) return;
    const now = Date.now();
    if (!force && now - lastKick < KICK_DEBOUNCE_MS) return;
    lastKick = now;
    connectEpoch++;
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    dropSocket();
    attempt = 0;
    connect();
  }

  // The page is back (visible, shown, resumed, online): a socket that is
  // open and has been heard from recently is left alone, anything else is
  // replaced now rather than after its own timers notice.
  function wake(source) {
    if (stopped) return;
    const healthy = ws && opened && ws.readyState === WebSocket.OPEN
      && Date.now() - lastRx <= STALE_AFTER_MS;
    if (healthy) return;
    reconnectNow(source);
  }

  function markHidden(source) {
    if (downActive && downSince !== null) {
      downMs += Date.now() - downSince;
      downSince = null;
      clearTimeout(failureTimer);
      failureTimer = null;
    }
    if (!hiddenFlag) {
      hiddenFlag = true;
      emit("page_hidden", { source });
    }
  }

  function markShown(source) {
    if (!pageVisible()) return;
    if (downActive && downSince === null) {
      downSince = Date.now();
      armFailureTimer();
    }
    if (hiddenFlag) {
      hiddenFlag = false;
      emit("page_shown", { source });
    }
  }

  function listenToPage() {
    const doc = typeof document !== "undefined" ? document : null;
    if (doc && typeof doc.addEventListener === "function") {
      doc.addEventListener("visibilitychange", () => {
        if (pageVisible()) {
          markShown("visibilitychange");
          wake("visibilitychange");
        } else {
          markHidden("visibilitychange");
        }
      });
      doc.addEventListener("freeze", () => {
        emit("page_frozen");
        markHidden("freeze");
      });
      doc.addEventListener("resume", () => {
        emit("page_resumed");
        markShown("resume");
        wake("resume");
      });
    }
    if (typeof window.addEventListener !== "function") return;
    window.addEventListener("pagehide", () => markHidden("pagehide"));
    window.addEventListener("pageshow", () => {
      markShown("pageshow");
      wake("pageshow");
    });
    window.addEventListener("offline", () => emit("page_offline"));
    window.addEventListener("online", () => {
      emit("page_online");
      // The ten seconds of an offline failure were spent with no network,
      // which says nothing about the server: start them over.
      if (failureKind === "offline") {
        restartDown();
        if (store.getState().connection === "failed") store.setConnection("connecting");
      }
      wake("online");
    });
    window.addEventListener("ember:failure-action", (event) => {
      if (event.detail && event.detail.action === "retry") reconnectNow("retry", true);
    });
  }

  listenToPage();
  connect();

  // Readiness is scoped to this socket's server hello, not merely OPEN.
  return { send, isReady: () => helloReady && !!ws && ws.readyState === WebSocket.OPEN };
}
