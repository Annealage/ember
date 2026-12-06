/**
 * The settings window, and the boot-time read that precedes it.
 *
 * Two jobs, and the first happens whether or not anyone opens the window.
 * `load` (on what `initSettings` returns) runs at page load and applies the
 * settings whose effect is "load" to this page: whether tool cards start
 * closed, here, and whatever the product's own load-effect keys mean, through
 * the `onLoad` hook the product passes (Mesh: which axis is up). Those go
 * through store setters rather than being applied to the DOM here, because
 * other modules read them and a value with two writers is the defect
 * `store.js` exists to prevent.
 *
 * The second job is the window itself. Every field shows where its value came
 * from, because a three-layer scheme is otherwise mystifying: "port 9000, from
 * user settings" tells you which file to edit, while a bare "9000" does not.
 * Fields whose effect is "restart" say so instead of pretending to apply, and
 * there is deliberately no live rebind: moving a listening socket while
 * connections are open is complexity with a security-relevant failure mode,
 * and restarting is cheap.
 *
 * The server answers `GET /settings` with what is in effect plus a `pending` map
 * of anything saved that differs, and "in effect" is per key: a restart-effect
 * key reports what the running process resolved at startup, while a load-effect
 * key reports what is on disk, because each page applies those as it loads.
 * Every control here edits the *saved* value, and the note beside it carries
 * what the running server is still using, so pressing Save with no edits can
 * never revert a change made earlier.
 *
 * Nothing here names a setting beyond the one generic load-effect key. The
 * payload says which keys the window shows and under which heading
 * (`sections`, from each key's own declaration on the server), which of them
 * are a closed set of choices (`choices`, `nullable`), and which product it is
 * describing (`product`), so a product's key appears and is editable here
 * because the product declared it, not because this file knows its name.
 *
 * Under Diagnostics, the Agent log section lists the agent backend's own logs
 * for this session (`GET /agent/logs`: omp's process log, the Claude CLI's
 * transcript, a Codex rollout, each backend's stderr) with where each one is,
 * and shows the end of one on request (`GET /agent/logs/<name>`), since that is
 * where the reason for a failure usually is. It is filled in once the window
 * is open, so a slow disk never holds up the settings. A listing refused with
 * an `error` (a hosted page with no agent process to ask) shows that reason.
 */

import { store } from "./store.js";
import { withToken } from "./ws.js";
import { toast } from "./ui.js";
import { appUrl } from "./url.js";
import { providerLoginSection } from "./login.js";

// Which layer a value came from, in words a person can act on. The keys are
// the layer names `settings.py` reports. A value nobody set says nothing:
// repeating "default" on every row would only be noise.
function originText(from) {
  switch (from) {
    case "flag":
      return "Set when the server started, for this run only";
    case "project":
      return "Set for this project";
    case "user":
      return "Set in your user settings";
    case "default":
      return "";
    default:
      return from;
  }
}

// The options a key with a closed set of values is offered as, so the window
// shows a select rather than a free-text box that can only be got wrong. An
// empty value means "not set", offered first for a key where that is legal.
function choicesOf(entry) {
  const choices = entry.choices || [];
  if (!choices.length) return null;
  return entry.nullable ? ["", ...choices] : choices;
}

// A key's name is for config files; the window shows its label, or the name in words.
function labelOf(name, entry) {
  return (entry && entry.label) || name.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase());
}

// What the owner reads when the server cannot apply a settings change: fixed
// words, never the server's or an exception's own text.
const SETTINGS_FAILED = "The settings could not be applied. Check them and try again.";

const KIND_LABELS = { model: "Model", effort: "Reasoning effort" };

// The values of the generic keys with a closed set of choices, in words. A
// product's own choices are shown as it declared them.
const CHOICE_TEXT = {
  effort: { low: "Low", medium: "Medium", high: "High", xhigh: "Extra high", max: "Maximum" },
  permission_mode: { default: "Ask as usual", acceptEdits: "Accept edits", plan: "Plan only" },
  backend: { claude: "Claude", codex: "Codex" },
};
function choiceText(kind, choice) {
  return (CHOICE_TEXT[kind] && CHOICE_TEXT[kind][choice]) || choice;
}

// A saved value in a sentence: nothing for an empty one.
function shown(value) {
  return value === null || value === "" ? "nothing set" : String(value);
}

/**
 * Fetches `/settings` and returns the payload, or null if it could not be
 * read. A failure is not fatal to the page: the page works without ever
 * knowing what the saved preferences are, so this reports and carries on.
 */
async function fetchSettings() {
  try {
    const res = await fetch(withToken(appUrl("settings")));
    if (!res.ok) return null;
    return await res.json();
  } catch (err) {
    return null;
  }
}

/**
 * Applies the load-effect settings to this page, through the store: the
 * product's first, through its `onLoad(settings)` hook, then the chat pane's
 * own tool-card preference.
 *
 * Called at boot and after every save. Anything else in the payload describes
 * the run rather than the page, and is only shown when the window is opened.
 * Only a value that differs is written, here and (by the same rule) in the
 * product's hook: this read arrives well after the first frame, and
 * announcing a value the page already has can undo something done since,
 * a whole HTTP round trip later.
 */
function applyToPage(payload, onLoad) {
  const settings = payload && payload.settings;
  if (!settings) return;
  onLoad(settings);
  if (settings.tool_cards_collapsed) {
    const collapsed = settings.tool_cards_collapsed.value !== false;
    if (collapsed !== store.getState().toolCardsCollapsed) {
      store.setToolCardsCollapsed(collapsed);
    }
  }
}

function fieldRow(name, entry, pending, product, options = {}) {
  const row = document.createElement("div");
  row.className = "setrow";
  row.dataset.key = name;

  const label = document.createElement("label");
  label.className = "setlabel";
  label.textContent = options.label || labelOf(name, entry);
  label.htmlFor = "set-" + name;
  row.appendChild(label);

  // The control edits the value that is *saved*, which after a write is the
  // pending one rather than the one this run is using. Showing the running
  // value instead would mean that opening the window and pressing Save with no
  // edits silently reverted the last change.
  const editing = options.displayDefault ? "" : pending ? pending.value : entry.value;

  let input;
  const choices = options.models
    ? ["", ...new Set([...options.models, ...(editing ? [String(editing)] : [])])]
    : choicesOf(entry);
  if (choices) {
    input = document.createElement("select");
    for (const choice of choices) {
      const option = document.createElement("option");
      option.value = choice;
      option.textContent = choice === "" ? (options.configured ? "Default (inherit)" : "(not set)") : choiceText(options.choiceKind || name, choice);
      input.appendChild(option);
    }
    if (options.models) {
      const other = document.createElement("option");
      other.value = "__other__";
      other.textContent = "Other model…";
      input.appendChild(other);
    }
    input.value = editing === null ? "" : String(editing);
  } else if (entry.type === "bool") {
    input = document.createElement("input");
    input.type = "checkbox";
    input.checked = editing === true;
  } else {
    input = document.createElement("input");
    input.type = entry.type === "int" ? "number" : "text";
    input.value = editing === null ? "" : String(editing);
  }
  input.id = "set-" + name;
  input.className = "setinput";
  if (options.displayDefault) input.dataset.defaultBaseline = "true";
  if (options.configured) input.dataset.configured = "true";
  input.dataset.key = name;
  input.dataset.valueType = entry.type;
  const lockedReason = entry.reason || "This setting cannot be changed here.";
  if (!entry.editable) {
    input.disabled = true;
    input.title = lockedReason;
  }
  row.appendChild(input);
  if (options.models) {
    const custom = document.createElement("input");
    custom.id = "set-custom-" + name;
    custom.type = "text";
    custom.className = "setinput";
    custom.placeholder = "provider/model";
    custom.hidden = true;
    custom.disabled = !entry.editable;
    if (!entry.editable) custom.title = lockedReason;
    input.addEventListener("change", () => {
      custom.hidden = input.value !== "__other__";
    });
    row.appendChild(custom);
  }

  const note = document.createElement("div");
  note.className = "setnote";
  const origin = originText(options.configured && pending ? pending.from : entry.from, product);
  const parts = options.compact || !origin ? [] : [origin];
  if (entry.in_effect === false) {
    // A value this app does not use at all (the bind of an app a front door
    // serves): saying when it would take effect would be wrong.
    parts.push("not in effect: " + entry.reason);
  }
  if (pending && !options.live) {
    // The field holds the saved value; explain the startup value beside it.
    parts.push(options.configured
      ? "pending restart; startup setting was " + shown(entry.value)
      : "saved; this run is still using " + shown(entry.value));
  }
  note.textContent = parts.join(", ");
  if (note.textContent) row.appendChild(note);

  const help = document.createElement("div");
  help.className = "sethelp";
  help.textContent = options.description ?? entry.description ?? "";
  row.appendChild(help);

  return row;
}

// A product declares its tier/role keys; the UI does not know product names.
// Saved configuration and backend-reported runtime are distinct.
function modelSettingsBlock(payload, confirmRow = null) {
  const controls = payload.model_controls;
  const block = document.createElement("section");
  block.className = "setmodels";
  const heading = document.createElement("h3");
  heading.textContent = "Models and providers";
  const intro = document.createElement("p");
  intro.className = "sethelp";
  const live = !!payload.model_apply && payload.model_apply.status !== "restart_required";
  intro.textContent = live
    ? "Saved selections apply between turns. Defaults inherit from the profile or shared tier."
    : "Saved selections apply after a server restart and conversation resume; "
      + "they do not change the running conversation. Defaults inherit from the profile or shared tier.";
  block.append(heading, intro);
  if (payload.model_apply) {
    const application = document.createElement("p");
    application.className = "setnote";
    const result = payload.model_apply;
    application.textContent = result.status === "pending"
      ? "Saved; waiting for current turns to finish before applying."
      : result.status === "error"
        ? SETTINGS_FAILED
        : result.status === "applied"
          ? "Saved model settings applied."
          : result.status === "restart_required"
            ? "Saved model settings require a restart."
            : "Model application status: " + result.status;
    block.appendChild(application);
  }

  const runtime = document.createElement("p");
  runtime.className = "setnote";
  const actual = controls.runtime;
  const conversation = controls.session_id ? "A conversation is running." : "No conversation has started.";
  runtime.textContent = actual
    ? "Running now: " + [
      actual.backend, actual.provider, actual.model,
      actual.effort ? "effort " + actual.effort : null,
    ].filter(Boolean).join(", ") + ". " + conversation
    : "Running now: not reported. " + conversation;
  block.appendChild(runtime);

  const profile = controls.profile;
  const profileEntry = profile && payload.settings[profile.key];
  const profileDetail = document.createElement("p");
  profileDetail.className = "sethelp";
  const tierPoints = {};
  for (const id of Object.keys(controls.groups)) {
    const point = document.createElement("p");
    point.className = "setnote";
    tierPoints[id] = point;
  }
  if (profileEntry) {
    const row = fieldRow(profile.key, {
      ...profileEntry, choices: profile.profiles.map(item => item.id),
    }, payload.pending && payload.pending[profile.key], payload.product || {}, {
      label: "Default profile", configured: true, compact: true, live,
      description: "Switching profiles clears shared overrides; per-agent overrides remain.",
    });
    const select = row.querySelector("#set-" + profile.key);
    for (const option of select.children) {
      const item = profile.profiles.find(candidate => candidate.id === option.value);
      if (item) option.textContent = item.title;
    }
    let previous = select.value;
    select.addEventListener("change", async () => {
      if (select.value === previous) return;
      const overrides = [];
      for (const spec of Object.values(controls.groups)) {
        for (const kind of ["model", "effort"]) {
          const input = block.querySelector("#set-" + spec[kind]);
          if (input && value(spec[kind])) {
            overrides.push({ input, title: spec.title + " " + kind, value: value(spec[kind]) });
          }
        }
      }
      const chosen = select.value;
      if (overrides.length) {
        // The page's own confirmation row (the style library's confirm.js),
        // never a browser dialog. Without one the switch is not made.
        const ask = confirmRow || globalThis.annealageConfirmRow || null;
        select.value = previous;
        const sure = ask ? await ask(select, {
          title: "Switch profile",
          detail: "These shared overrides are cleared when you save. Per-agent overrides stay.",
          fields: overrides.map((item) => [item.title, item.value]),
          action: "Switch",
        }) : false;
        if (!sure) {
          if (!ask) toast("The profile was not changed: this page cannot ask for confirmation.");
          updatePreviews(true);
          return;
        }
        select.value = chosen;
      }
      for (const { input } of overrides) {
        input.value = "";
        const custom = block.querySelector("#set-custom-" + input.dataset.key);
        if (custom) custom.hidden = true;
      }
      previous = select.value;
      updatePreviews(true);
    });
    block.append(row, profileDetail, ...Object.values(tierPoints));
  }
  if (controls.models_error || !(controls.models || []).length) {
    const unavailable = document.createElement("p");
    unavailable.className = "setnote";
    unavailable.textContent = controls.models_error
      ? "Model catalogue unavailable; existing selections are preserved."
      : "No catalogue models available; use Other model to enter an ID.";
    block.appendChild(unavailable);
  }

  const previews = [];
  function pair(spec, title, inherits) {
    const heading = document.createElement("h4");
    heading.textContent = title;
    block.appendChild(heading);
    const fields = document.createElement("div");
    fields.className = "setpair";
    block.appendChild(fields);
    for (const kind of ["model", "effort"]) {
      const name = spec[kind];
      const entry = payload.settings[name];
      if (!entry) continue;
      const saved = payload.pending && payload.pending[name];
      const choices = kind === "effort" && controls.efforts
        ? [...new Set([...controls.efforts, saved ? saved.value : entry.value].filter(Boolean))]
        : null;
      fields.appendChild(fieldRow(name, choices ? { ...entry, choices, nullable: true } : entry,
        saved, payload.product || {}, {
          label: KIND_LABELS[kind], choiceKind: kind === "effort" ? "effort" : undefined,
          models: kind === "model" ? (controls.models || []) : null, inherits, configured: true, compact: true, live,
          displayDefault: !!profileEntry && !inherits && (saved ? saved.from : entry.from) === "default",
          description: "",
        }));
    }
    if (!profileEntry) {
      const preview = document.createElement("p");
      preview.className = "setnote";
      block.appendChild(preview);
      previews.push({ spec, inherits, preview });
    }
  }
  for (const [id, spec] of Object.entries(controls.groups)) {
    pair({ ...spec, group_id: id }, spec.title + " shared default", null);
  }
  const overrides = document.createElement("h3");
  overrides.textContent = "Optional per-agent overrides";
  block.appendChild(overrides);
  for (const spec of controls.agents) {
    pair(spec, spec.title + ": inherits " + controls.groups[spec.inherits].title, spec.inherits);
  }
  function value(name) {
    const input = block.querySelector("#set-" + name);
    if (!input) return "";
    const custom = block.querySelector("#set-custom-" + name);
    return (input.value === "__other__" && custom ? custom.value : input.value).trim();
  }
  function updatePreviews(edited = false) {
    const selectedProfile = profileEntry && profile.profiles.find(item => item.id === value(profile.key));
    if (profileEntry) {
      profileDetail.textContent = selectedProfile
        ? selectedProfile.billing + ". Profile tiers:" : "No profile details available for this selection.";
      for (const [id, point] of Object.entries(tierPoints)) {
        const config = selectedProfile && selectedProfile.tiers[id];
        point.textContent = config
          ? (controls.groups[id].title || id) + ": " + config.model + ", " + config.effort
          : "";
      }
    }
    function tierValue(id, kind) {
      const group = controls.groups[id];
      const name = group[kind];
      const current = value(name);
      return current || (selectedProfile && selectedProfile.tiers[id]
        && selectedProfile.tiers[id][kind]) || group["default_" + kind] || "";
    }
    for (const { spec, inherits, preview } of previews) {
      const configured = ["model", "effort"].map((kind) => {
        const own = inherits ? value(spec[kind]) : "";
        const id = inherits || spec.group_id;
        const effective = own || tierValue(id, kind);
        return KIND_LABELS[kind] + ": " + (effective || "the backend's default")
          + (inherits && !own ? " (inherited from " + controls.groups[inherits].title + ")" : "");
      });
      preview.textContent = (edited ? "Selected configuration (save to persist): " : "Saved configuration: ")
        + configured.join("; ");
    }
  }
  block.addEventListener("input", () => updatePreviews(true));
  block.addEventListener("change", () => updatePreviews(true));
  updatePreviews();
  return block;
}

function diagnosticsBlock(facts, product) {
  const lines = [];
  const cli = facts.claude_cli || {};
  lines.push([product.title + " version", product.version]);
  lines.push(["Python", (facts.python || {}).version]);
  lines.push(["claude CLI", cli.source === "missing"
    ? "not found: agent mode cannot run"
    : (cli.version || "version not reported") + " (" +
      (cli.source === "bundled" ? "bundled with the SDK" : "found on PATH") + ")"]);
  lines.push(["git", facts.git ? facts.git.version || facts.git.path : "not installed"]);
  const sandbox = facts.sandbox || {};
  if (!(sandbox.dependencies || []).length) {
    lines.push(["Sandbox", "provided by this platform"]);
  } else if ((sandbox.missing || []).length) {
    lines.push(["Sandbox", "missing " + sandbox.missing.join(", ")]);
  } else {
    lines.push(["Sandbox", sandbox.dependencies.join(", ") + " present"]);
  }
  lines.push(["Project", facts.project_root]);
  lines.push(["Session", facts.session_id || "none (viewer only)"]);
  lines.push(["Bound to", facts.bind ? facts.bind + ":" + facts.port : "unknown"]);
  const reachable = facts.reachable || [];
  if (reachable.length) {
    lines.push(["Addresses", reachable
      .map((entry) => entry.address + " (" + entry.interface + ")").join(", ")]);
  }
  const files = facts.settings_files || {};
  lines.push(["User settings", files.user + (files.user_present ? "" : " (not written yet)")]);
  lines.push(["Project config",
    files.project + (files.project_present ? "" : " (not written yet)")]);

  const wrap = document.createElement("div");
  wrap.className = "diagblock";
  for (const [name, value] of lines) {
    const row = document.createElement("div");
    row.className = "diagrow";
    const key = document.createElement("span");
    key.className = "diagkey";
    key.textContent = name;
    const val = document.createElement("span");
    val.className = "diagval";
    val.textContent = value === undefined || value === null ? "unknown" : String(value);
    row.appendChild(key);
    row.appendChild(val);
    wrap.appendChild(row);
  }
  return wrap;
}

/**
 * `GET path` (one of the `/agent/logs` routes), parsed, or null if it could
 * not be read. A refusal answers with a bare body rather than JSON, which
 * lands here too.
 */
async function fetchAgentLogs(path) {
  try {
    const res = await fetch(withToken(path));
    return await res.json();
  } catch (err) {
    return null;
  }
}

// Whether a line of a JSON-lines log is at debug level. Most of omp's log is,
// and the warnings worth reading are among it, so those lines start hidden.
function isDebugLine(line) {
  if (!line.startsWith("{")) return false;
  try {
    const level = JSON.parse(line).level;
    return level === "debug" || level === "trace";
  } catch (err) {
    return false;
  }
}

function kib(bytes) {
  return Math.max(1, Math.round(bytes / 1024)) + " KiB";
}

// One log's end, as `GET /agent/logs/<name>` sent it, scrolled to its last line.
function logBody(payload) {
  const wrap = document.createElement("div");
  if (!payload || payload.ok !== true) {
    wrap.className = "lognote";
    wrap.textContent = (payload && payload.error) || "The log could not be read.";
    return wrap;
  }
  const lines = payload.text.split("\n");
  const opts = document.createElement("div");
  opts.className = "logopts";
  const note = document.createElement("span");
  note.textContent = payload.truncated
    ? "the last " + kib(new TextEncoder().encode(payload.text).length) + " of " + kib(payload.size)
    : kib(payload.size);
  opts.appendChild(note);
  const pre = document.createElement("pre");
  pre.className = "logtail";

  let showDebug = false;
  const debugCount = payload.format === "jsonl" ? lines.filter(isDebugLine).length : 0;
  function render() {
    const shown = showDebug ? lines : lines.filter((line) => !isDebugLine(line));
    pre.textContent = shown.join("\n").trim() || "(nothing to show)";
    requestAnimationFrame(() => { pre.scrollTop = pre.scrollHeight; });
  }
  if (debugCount) {
    const label = document.createElement("label");
    const box = document.createElement("input");
    box.type = "checkbox";
    box.addEventListener("change", () => {
      showDebug = box.checked;
      render();
    });
    label.append(box, " show " + debugCount + " debug lines");
    opts.appendChild(label);
  } else {
    showDebug = true;
  }
  wrap.append(opts, pre);
  render();
  return wrap;
}

function logRow(entry) {
  const row = document.createElement("div");
  row.className = "logrow";
  const head = document.createElement("div");
  head.className = "loghead";
  const name = document.createElement("span");
  name.className = "logname";
  name.textContent = entry.name;
  const where = document.createElement("span");
  where.className = "logpath";
  where.textContent = entry.path || "kept in memory by this server";
  const button = document.createElement("button");
  button.type = "button";
  button.className = "logbtn";
  button.textContent = "Show";
  head.append(name, where, button);
  row.appendChild(head);

  let body = null;
  button.addEventListener("click", async () => {
    if (body) {
      body.remove();
      body = null;
      button.textContent = "Show";
      return;
    }
    button.disabled = true;
    // By name, not position: the list grows while the window is open (omp's
    // conversation file appears with the first message), so a position could
    // by now be a different log.
    const payload = await fetchAgentLogs(appUrl("agent/logs/" + encodeURIComponent(entry.name)));
    button.disabled = false;
    body = logBody(payload);
    row.appendChild(body);
    button.textContent = "Hide";
  });
  return row;
}

function agentLogSection() {
  const section = document.createElement("section");
  const heading = document.createElement("h3");
  heading.textContent = "Agent log";
  section.appendChild(heading);
  const list = document.createElement("div");
  list.className = "lognote";
  list.textContent = "Looking for the agent's logs…";
  section.appendChild(list);
  fetchAgentLogs(appUrl("agent/logs")).then((payload) => {
    const logs = payload && payload.ok === true ? payload.logs : null;
    if (!logs) {
      // A refusal that says why (a hosted product's page with no agent process to ask) says so.
      list.textContent = (payload && typeof payload.error === "string" && payload.error)
        || "The agent's logs could not be listed.";
    } else if (!logs.length) {
      list.textContent = "This run's agent has no logs of its own.";
    } else {
      list.textContent = "";
      list.className = "loglist";
      logs.forEach((entry) => list.appendChild(logRow(entry)));
    }
  });
  return section;
}

/**
 * Reads every input back and returns only the values that differ from what the
 * payload reported, so a save writes what was actually changed rather than
 * rewriting every key with what it already held.
 */
function collectChanges(root, payload) {
  const changes = {};
  for (const input of root.querySelectorAll(".setinput")) {
    const name = input.dataset.key;
    const entry = payload.settings[name];
    if (!entry || input.disabled) continue;
    const custom = root.querySelector("#set-custom-" + name);
    const selected = input.value === "__other__" && custom ? custom.value : input.value;
    let value;
    if (input.type === "checkbox") {
      value = input.checked;
    } else if (selected === "") {
      value = !entry.nullable && entry.type === "str" ? "" : null;
    } else if (entry.type === "int") {
      const parsed = Number(selected);
      if (!Number.isInteger(parsed)) {
        throw new Error(labelOf(name, entry) + " must be a whole number");
      }
      value = parsed;
    } else {
      value = selected;
    }
    const saved = input.dataset.defaultBaseline === "true"
      ? (!entry.nullable && entry.type === "str" ? "" : null)
      : payload.pending && payload.pending[name] ? payload.pending[name].value : entry.value;
    if (value !== saved) changes[name] = value;
  }
  return changes;
}

async function saveChanges(changes) {
  const res = await fetch(withToken(appUrl("settings")), {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ changes }),
  });
  let payload = null;
  try {
    payload = await res.json();
  } catch (err) {
    payload = null;
  }
  if (!res.ok || !payload || payload.ok !== true) {
    throw new Error(SETTINGS_FAILED);
  }
  return payload;
}

/**
 * Wires the topbar gear to a modal built fresh each time it opens, and
 * returns `{open, close, settings, load}`.
 *
 * Rebuilt per open rather than kept and updated, because it is opened rarely
 * and every field in it is a rendering of a payload that may have changed
 * since last time; a cached panel would be one more thing that can disagree
 * with the server.
 *
 * `openButton` and `container` default to the page's `#settingsBtn` and
 * `#settingsModal`; a page with neither still gets `load`. `onLoad(settings)`
 * is the product's hook for its own load-effect keys, given the payload's
 * `settings` map at boot and after every save. `load()` does the boot-time
 * read; the page calls it once, when it no longer minds the round trip.
 */
export function initSettings({
  openButton = document.getElementById("settingsBtn"),
  container = document.getElementById("settingsModal"),
  onLoad = () => {},
  confirmRow = null,
} = {}) {
  let current = null;

  async function load() {
    current = await fetchSettings();
    applyToPage(current, onLoad);
    return current;
  }

  if (!openButton || !container) {
    return { open: () => {}, close: () => {}, settings: () => current, load };
  }

  let onKeydown = null;

  function close() {
    container.hidden = true;
    container.textContent = "";
    if (onKeydown) {
      document.removeEventListener("keydown", onKeydown);
      onKeydown = null;
    }
  }

  async function open() {
    const payload = await fetchSettings();
    if (!payload || !payload.settings) {
      toast("Could not read the settings from the server.");
      return;
    }
    current = payload;
    container.textContent = "";

    const panel = document.createElement("div");
    panel.className = "setpanel";
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-label", "Settings");

    const header = document.createElement("header");
    const title = document.createElement("h2");
    title.textContent = "Settings";
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.className = "setclose";
    closeBtn.setAttribute("aria-label", "Close settings");
    closeBtn.textContent = "×";
    closeBtn.addEventListener("click", close);
    header.appendChild(title);
    header.appendChild(closeBtn);
    panel.appendChild(header);

    if (payload.saved_error) {
      const warn = document.createElement("div");
      warn.className = "setwarn";
      warn.textContent = "A settings file could not be read.";
      panel.appendChild(warn);
    }

    const body = document.createElement("div");
    body.className = "setbody";
    const product = payload.product || {};
    const modelKeys = new Set();
    if (payload.model_controls) {
      const controls = payload.model_controls;
      for (const spec of [...Object.values(controls.groups), ...controls.agents]) {
        modelKeys.add(spec.model);
        modelKeys.add(spec.effort);
      }
      if (controls.profile) modelKeys.add(controls.profile.key);
      body.appendChild(modelSettingsBlock(payload, confirmRow));
    }
    for (const section of payload.sections || []) {
      const names = section.keys.filter((name) => !modelKeys.has(name) && payload.settings[name]);
      if (!names.length) continue;
      const block = document.createElement("section");
      const heading = document.createElement("h3");
      heading.textContent = section.title;
      block.appendChild(heading);
      // One line for a section whose keys all wait for a restart, instead of
      // the same words on every row.
      if (names.every((name) => payload.settings[name].effect === "restart")) {
        const when = document.createElement("p");
        when.className = "sethelp";
        when.textContent = "Changes here take effect the next time the server starts.";
        block.appendChild(when);
      }
      for (const name of names) {
        block.appendChild(
          fieldRow(name, payload.settings[name], payload.pending && payload.pending[name], product));
      }
      body.appendChild(block);
    }

    const diagSection = document.createElement("section");
    const diagHeading = document.createElement("h3");
    diagHeading.textContent = "Diagnostics";
    diagSection.appendChild(diagHeading);
    diagSection.appendChild(diagnosticsBlock(payload.diagnostics || {}, product));
    body.appendChild(diagSection);
    if (payload.provider_login === true) {
      providerLoginSection().then((section) => {
        if (section) body.insertBefore(section, diagSection);
      });
    }
    body.appendChild(agentLogSection());
    panel.appendChild(body);

    const footer = document.createElement("footer");
    const status = document.createElement("span");
    status.className = "setstatus";
    const save = document.createElement("button");
    save.type = "button";
    save.className = "primary";
    save.textContent = "Save";
    save.addEventListener("click", async () => {
      let changes;
      try {
        changes = collectChanges(panel, payload);
      } catch (err) {
        status.textContent = err.message;
        return;
      }
      if (!Object.keys(changes).length) {
        status.textContent = "Nothing changed.";
        return;
      }
      save.disabled = true;
      status.textContent = "Saving…";
      try {
        const saved = await saveChanges(changes);
        current = saved;
        applyToPage(saved, onLoad);
        close();
        const names = Object.keys(changes);
        const result = saved.model_apply;
        const restart = names.filter((name) =>
          saved.settings[name] && saved.settings[name].effect === "restart"
          && !(result && result.status !== "restart_required" && modelKeys.has(name)));
        if (result && result.status === "error") {
          toast(SETTINGS_FAILED);
        } else if (result && result.status === "pending") {
          toast("Saved. Model settings will apply after current turns finish.");
        } else {
          toast(restart.length
            ? "Saved. " + restart.map((name) => labelOf(name, saved.settings[name])).join(", ")
              + " will change the next time the server starts."
            : "Saved.");
        }
      } catch (err) {
        status.textContent = SETTINGS_FAILED;
        save.disabled = false;
      }
    });
    footer.appendChild(status);
    footer.appendChild(save);
    panel.appendChild(footer);

    container.appendChild(panel);
    container.hidden = false;

    onKeydown = (event) => {
      if (event.key === "Escape") close();
    };
    document.addEventListener("keydown", onKeydown);
  }

  openButton.addEventListener("click", () => { open(); });
  container.addEventListener("click", (event) => {
    // Only the backdrop closes; a click inside the panel must not.
    if (event.target === container) close();
  });

  return { open, close, settings: () => current, load };
}
