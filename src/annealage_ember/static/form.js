// The forms an agent's ask tool puts to the human: the agent's HTML is read into a
// model of text, fields and cards, and the model is drawn with createElement. The
// HTML is data. Nothing of it reaches innerHTML or the DOM as markup, so a script,
// an event handler or an unknown tag in it is dropped, never run. The parser is
// this file's own (no DOMParser), so it reads the same in a browser and under Node.
//
// The answer is {control name: value} as omp's ask reads it: a string for a radio,
// a select or text, a list of strings for a checkbox group or a multiple select, a
// number for number and range inputs, and true or false for a <booldeck> card (a
// skipped card is left out). A control's preselected value is its default answer.

const VOID = new Set(["br", "hr", "img", "input", "meta", "link", "col", "wbr", "source"]);
const RAW_DROPPED = new Set(["script", "style", "iframe", "noscript", "template", "title", "head"]);
const SKIPPED = new Set([
  "button", "head", "iframe", "link", "meta", "noscript", "script", "style", "template", "title",
  "svg", "object", "embed", "video", "audio", "canvas", "math",
]);
const BLOCK = new Set([
  "address", "article", "aside", "blockquote", "dd", "details", "div", "dl", "dt", "figure",
  "figcaption", "footer", "header", "li", "main", "nav", "p", "section", "tr", "td", "th",
  "thead", "tbody", "tfoot", "caption",
]);
const HEADING = new Set(["h1", "h2", "h3", "h4", "h5", "h6", "summary"]);
const STYLE_OF = {
  b: "strong", strong: "strong", i: "em", em: "em", code: "code", kbd: "code", samp: "code",
  tt: "code", mark: "mark",
};
const IGNORED_INPUTS = new Set(["button", "file", "image", "reset", "submit"]);
const TEXT_TYPES = new Set([
  "text", "number", "range", "date", "email", "url", "tel", "time", "search", "datetime-local",
  "month", "week", "password",
]);
const CONTROLS = new Set(["input", "select", "textarea"]);
// An end tag for these closes an open one of the same group first.
const CLOSES = {
  li: ["li"], p: ["p"], option: ["option"], dt: ["dt", "dd"], dd: ["dt", "dd"],
  td: ["td", "th"], th: ["td", "th"], tr: ["tr", "td", "th"],
};
const ENTITIES = {
  amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: "\u00a0", copy: "\u00a9",
  hellip: "\u2026", ndash: "\u2013", mdash: "\u2014", rarr: "\u2192", larr: "\u2190",
};

function decode(text) {
  return text.replace(/&(#x[0-9a-f]+|#\d+|[a-z]+);/gi, (whole, body) => {
    if (body[0] === "#") {
      const code = body[1].toLowerCase() === "x" ? parseInt(body.slice(2), 16) : parseInt(body.slice(1), 10);
      return code > 0 && code <= 0x10ffff && !(code >= 0xd800 && code <= 0xdfff)
        ? String.fromCodePoint(code) : "";
    }
    return Object.prototype.hasOwnProperty.call(ENTITIES, body.toLowerCase())
      ? ENTITIES[body.toLowerCase()] : whole;
  });
}

function parseAttrs(source) {
  const attrs = Object.create(null);
  const re = /([^\s"'<>/=]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?/g;
  let m;
  while ((m = re.exec(source))) {
    const name = m[1].toLowerCase();
    if (name in attrs) continue;
    const value = m[2] ?? m[3] ?? m[4];
    attrs[name] = value === undefined ? "" : decode(value);
  }
  return attrs;
}

// A tolerant HTML reader: elements {tag, attrs, children} and text strings. End tags
// close what they name, void elements close themselves, and the optional end tags of
// p, li, option, dt, dd, tr, td and th are implied. Comments and doctypes are dropped.
export function parseHtml(html) {
  const root = { tag: "#root", attrs: Object.create(null), children: [] };
  const stack = [root];
  const top = () => stack[stack.length - 1];
  const re = /<!--[\s\S]*?(?:-->|$)|<![^>]*>|<\?[^>]*>|<(\/?)([a-zA-Z][^\s/>]*)((?:"[^"]*"|'[^']*'|[^>"'])*)>|<(?![a-zA-Z/!?])/g;
  let last = 0;
  const text = (end) => {
    if (end > last) top().children.push(decode(html.slice(last, end)));
  };
  let m;
  while ((m = re.exec(html))) {
    if (m[2] === undefined) {
      if (m[0] === "<") continue;
      text(m.index);
      last = m.index + m[0].length;
      continue;
    }
    text(m.index);
    last = m.index + m[0].length;
    const tag = m[2].toLowerCase();
    if (m[1]) {
      const at = stack.map((e) => e.tag).lastIndexOf(tag);
      if (at > 0) stack.length = at;
      continue;
    }
    for (let open = CLOSES[tag]; open && stack.length > 1 && open.includes(top().tag);) stack.pop();
    const el = { tag, attrs: parseAttrs(m[3].replace(/\/\s*$/, "")), children: [] };
    top().children.push(el);
    if (VOID.has(tag) || /\/\s*$/.test(m[3])) continue;
    if (RAW_DROPPED.has(tag) || tag === "textarea") {
      const close = new RegExp("</" + tag + "\\s*>", "i");
      const rest = html.slice(last);
      const found = close.exec(rest);
      const body = found ? rest.slice(0, found.index) : rest;
      if (tag === "textarea") el.children.push(decode(body));
      last += body.length + (found ? found[0].length : 0);
      re.lastIndex = last;
      continue;
    }
    stack.push(el);
  }
  text(html.length);
  return root;
}

const isEl = (node) => typeof node === "object" && node !== null;
const attr = (el, name) => (name in el.attrs ? el.attrs[name] : null);
const has = (el, name) => name in el.attrs;

function descendants(el, pred, out = []) {
  for (const child of el.children) {
    if (!isEl(child)) continue;
    if (pred(child)) out.push(child);
    descendants(child, pred, out);
  }
  return out;
}

function textOf(el) {
  return el.children.map((c) => (isEl(c) ? (SKIPPED.has(c.tag) ? "" : textOf(c)) : c)).join("");
}

function appendSpan(spans, text, style) {
  if (!text) return;
  const last = spans[spans.length - 1];
  if (last && last.style === style) last.text += text;
  else spans.push(style ? { text, style } : { text });
}

function normalize(spans) {
  const out = [];
  for (const span of spans) {
    appendSpan(out, span.text.replace(/[^\S\n]+/g, " ").replace(/ ?\n ?/g, "\n"), span.style);
  }
  if (out.length) out[0].text = out[0].text.replace(/^\s+/, "");
  if (out.length) out[out.length - 1].text = out[out.length - 1].text.replace(/\s+$/, "");
  return out.filter((s) => s.text !== "");
}

export const spansText = (spans) => spans.map((s) => s.text).join("");

function numberAttr(el, name) {
  const raw = attr(el, name);
  if (raw === null || raw.trim() === "") return undefined;
  const value = Number(raw);
  return Number.isFinite(value) ? value : undefined;
}

// A length limit is a count: a negative one would make the browser throw when it is set.
function lengthAttr(el, name) {
  const value = numberAttr(el, name);
  return value !== undefined && value >= 0 ? value : undefined;
}

// The form's model: sections of blocks (text, list, pre, table, field), the fields in
// order, hidden inputs and <booldeck> cards. Only the first <form> is read when there is one.
export function parseForm(html) {
  const doc = parseHtml(String(html));
  const form = descendants(doc, (e) => e.tag === "form")[0] || doc;
  const sections = [];
  const fields = [];
  const hidden = [];
  const cards = [];
  const groups = new Map();
  const labelFor = new Map();
  let section = { title: [], blocks: [], fieldset: false };
  sections.push(section);
  let inline = [];
  let fieldsetDepth = 0;
  let inCard = false;

  const ids = new Set(descendants(form, (e) => CONTROLS.has(e.tag) && has(e, "id")).map((e) => e.attrs.id));
  for (const label of descendants(form, (e) => e.tag === "label")) {
    const target = attr(label, "for");
    if (target && ids.has(target) && !labelFor.has(target)) labelFor.set(target, label);
  }

  function flush(heading) {
    const spans = normalize(inline);
    inline = [];
    if (spans.length) section.blocks.push({ kind: "text", spans, heading });
  }

  function spansOf(el) {
    const spans = [];
    const visit = (node, style) => {
      if (!isEl(node)) return appendSpan(spans, node, style);
      if (SKIPPED.has(node.tag) || CONTROLS.has(node.tag)) return;
      if (node.tag === "br") return appendSpan(spans, "\n");
      if (node.tag === "img") return appendSpan(spans, attr(node, "alt") || "", style);
      if (BLOCK.has(node.tag) || HEADING.has(node.tag)) appendSpan(spans, " ");
      for (const child of node.children) visit(child, STYLE_OF[node.tag] || style);
    };
    for (const child of el.children) visit(child);
    return normalize(spans);
  }

  function detachedLabel(control) {
    const id = attr(control, "id");
    const label = id ? labelFor.get(id) : undefined;
    if (label) return spansOf(label);
    const text = attr(control, "aria-label") ?? attr(control, "title");
    return text ? normalize([{ text }]) : [];
  }

  const nameLabel = (name) => (name ? [{ text: name.replace(/[_-]+/g, " ") }] : []);

  function addField(field) {
    const block = { kind: "field", field };
    fields.push(field);
    section.blocks.push(block);
    return block;
  }

  function control(el, wrapping) {
    flush(false);
    if (inCard) return;
    const label = wrapping && wrapping.length ? wrapping : detachedLabel(el);
    const name = attr(el, "name") || "";
    const required = has(el, "required");
    if (el.tag === "select") {
      const multi = has(el, "multiple");
      const options = descendants(el, (e) => e.tag === "option").map((option) => {
        const text = textOf(option).replace(/\s+/g, " ").trim();
        return {
          value: attr(option, "value") ?? text, label: [{ text }],
          checked: has(option, "selected"), disabled: has(option, "disabled"),
        };
      });
      if (!multi && !options.some((o) => o.checked)) {
        const first = options.find((o) => !o.disabled);
        if (first) first.checked = true;
      }
      addField({ kind: "choice", name, multi, select: true, other: false, label, options, required });
      return;
    }
    if (el.tag === "textarea") {
      addField({
        kind: "text", name, type: "textarea", multiline: true,
        label: label.length ? label : nameLabel(name),
        value: textOf(el).replace(/^\r?\n/, ""), placeholder: attr(el, "placeholder") || "",
        required, minLength: lengthAttr(el, "minlength"), maxLength: lengthAttr(el, "maxlength"),
        rows: Math.min(numberAttr(el, "rows") ?? 4, 20),
      });
      return;
    }
    const type = (attr(el, "type") || "text").toLowerCase();
    const value = attr(el, "value");
    if (type === "hidden") {
      if (name) hidden.push([name, value ?? ""]);
      return;
    }
    if (IGNORED_INPUTS.has(type)) return;
    if (type === "radio" || type === "checkbox") {
      const option = {
        value: value ?? "on", label: label.length ? label : [{ text: value ?? name }],
        checked: has(el, "checked"), disabled: has(el, "disabled"),
      };
      const key = type + "\0" + name;
      const group = groups.get(key);
      if (group) {
        group.options.push(option);
        group.required ||= required;
        return;
      }
      const field = {
        kind: "choice", name, multi: type === "checkbox", select: false, other: false,
        label: [], options: [option], required,
      };
      groups.set(key, field);
      addField(field);
      return;
    }
    addField({
      kind: "text", name, type: TEXT_TYPES.has(type) ? type : "text", multiline: false,
      label: label.length ? label : nameLabel(name), value: value ?? "",
      placeholder: attr(el, "placeholder") || "", required,
      min: numberAttr(el, "min"), max: numberAttr(el, "max"), step: attr(el, "step") || undefined,
      pattern: attr(el, "pattern") ?? undefined,
      minLength: lengthAttr(el, "minlength"), maxLength: lengthAttr(el, "maxlength"), rows: 1,
    });
  }

  function labelElement(el, style) {
    const inside = descendants(el, (e) => CONTROLS.has(e.tag));
    if (!inside.length) {
      const target = attr(el, "for");
      if (target && labelFor.get(target) === el) return;
      for (const child of el.children) walk(child, style);
      return;
    }
    flush(false);
    const spans = spansOf(el);
    for (const c of inside) control(c, spans);
  }

  function walk(node, style) {
    if (!isEl(node)) return appendSpan(inline, node, style);
    const tag = node.tag;
    if (SKIPPED.has(tag)) return;
    switch (tag) {
      case "br": return appendSpan(inline, "\n");
      case "hr": return flush(false);
      case "input": case "select": case "textarea": return control(node, null);
      case "label": return labelElement(node, style);
      case "fieldset": if (inCard) break; return fieldset(node);
      case "booldeck": return inCard ? undefined : deck(node);
      case "card": if (inCard) return; break;
      case "legend":
        flush(false);
        for (const c of node.children) walk(c, style);
        return flush(true);
      case "ul": case "ol": return list(node, tag === "ol");
      case "pre":
        flush(false);
        return section.blocks.push({ kind: "pre", text: textOf(node).replace(/^\n/, "").trimEnd() });
      case "table": return table(node);
      case "img": return appendSpan(inline, attr(node, "alt") || "", style);
    }
    if (HEADING.has(tag)) {
      flush(false);
      for (const c of node.children) walk(c, style);
      return flush(true);
    }
    if (BLOCK.has(tag) || tag === "fieldset") {
      flush(false);
      for (const c of node.children) walk(c, style);
      return flush(false);
    }
    for (const c of node.children) walk(c, STYLE_OF[tag] || style);
  }

  function deck(el) {
    flush(false);
    const yes = (attr(el, "yes") || "").trim() || "Yes";
    const no = (attr(el, "no") || "").trim() || "No";
    const outer = section;
    inCard = true;
    for (const card of descendants(el, (e) => e.tag === "card")) {
      section = { title: [], blocks: [], fieldset: false };
      for (const c of card.children) walk(c, undefined);
      flush(false);
      cards.push({
        name: attr(card, "name") || "", blocks: section.blocks,
        yes: (attr(card, "yes") || "").trim() || yes, no: (attr(card, "no") || "").trim() || no,
      });
    }
    inCard = false;
    section = outer;
  }

  function startSection(title, fieldset) {
    if (!section.blocks.length && !section.title.length) {
      section.title = title;
      section.fieldset = fieldset;
      return;
    }
    section = { title, blocks: [], fieldset };
    sections.push(section);
  }

  function fieldset(el) {
    flush(false);
    const legend = el.children.find((c) => isEl(c) && c.tag === "legend");
    if (fieldsetDepth > 0) {
      if (legend) walk(legend, undefined);
    } else {
      startSection(legend ? spansOf(legend) : [], true);
    }
    fieldsetDepth++;
    for (const c of el.children) if (c !== legend) walk(c, undefined);
    flush(false);
    fieldsetDepth--;
    if (fieldsetDepth === 0) startSection([], false);
  }

  function list(el, ordered) {
    flush(false);
    if (descendants(el, (e) => CONTROLS.has(e.tag)).length) {
      for (const c of el.children) walk(c, undefined);
      return flush(false);
    }
    const items = el.children.filter((c) => isEl(c) && c.tag === "li").map(spansOf).filter((s) => s.length);
    if (items.length) section.blocks.push({ kind: "list", items, ordered });
  }

  function table(el) {
    flush(false);
    if (descendants(el, (e) => CONTROLS.has(e.tag)).length) {
      for (const c of el.children) walk(c, undefined);
      return flush(false);
    }
    const rows = descendants(el, (e) => e.tag === "tr").map((row) =>
      row.children.filter((c) => isEl(c) && (c.tag === "td" || c.tag === "th")).map(spansOf));
    if (rows.some((r) => r.length)) section.blocks.push({ kind: "table", rows });
  }

  for (const c of form.children) walk(c, undefined);
  flush(false);
  for (const field of fields) {
    if (field.kind === "choice" && !field.select && field.options.length > 1) {
      field.other = !field.options.some((o) => /^\s*other\b/i.test(spansText(o.label)));
    }
  }
  return {
    sections: sections.filter((s) => s.blocks.length || s.title.length), fields, hidden, cards,
  };
}

export const isArrayChoice = (field) => field.multi && field.options.length > 1;

export function textValue(field, text) {
  if ((field.type === "number" || field.type === "range") && text.trim() !== "") {
    const number = Number(text);
    if (Number.isFinite(number)) return number;
  }
  return text;
}

export function choiceValue(field, checked, other) {
  const typed = field.other ? (other || "").trim() : "";
  const values = field.options.flatMap((o, i) => (checked.has(i) && !o.disabled ? [o.value] : []));
  if (isArrayChoice(field)) return typed ? [...values, typed] : values;
  return typed || values[0];
}

function compile(pattern) {
  try {
    return new RegExp("^(?:" + pattern + ")$", "v");
  } catch {
    try {
      return new RegExp("^(?:" + pattern + ")$");
    } catch {
      return undefined;
    }
  }
}

// Why `value` is not an acceptable answer for `field`, or null.
export function fieldError(field, value) {
  if (field.kind === "choice") {
    const empty = value === undefined || (Array.isArray(value) && value.length === 0);
    if (!field.required || !empty) return null;
    return isArrayChoice(field) ? "Select at least one" : "Required";
  }
  const text = value === undefined ? "" : String(value);
  if (text.trim() === "") return field.required ? "Required" : null;
  if (field.type === "number" || field.type === "range") {
    const number = Number(text);
    if (!Number.isFinite(number)) return "Enter a number";
    if (field.min !== undefined && number < field.min) return "Must be at least " + field.min;
    if (field.max !== undefined && number > field.max) return "Must be at most " + field.max;
  }
  if (field.minLength !== undefined && text.length < field.minLength) {
    return "Needs at least " + field.minLength + " characters";
  }
  if (field.maxLength !== undefined && text.length > field.maxLength) {
    return "At most " + field.maxLength + " characters";
  }
  if (field.type === "email" && !/^[^\s@]+@[^\s@]+$/.test(text)) return "Enter an email address";
  if (field.type === "url" && !URL.canParse(text)) return "Enter a full URL";
  if (field.pattern && compile(field.pattern)?.test(text) === false) {
    return "Must match " + (field.pattern.length > 40 ? field.pattern.slice(0, 39) + "\u2026" : field.pattern);
  }
  return null;
}

// What the form submits untouched: hidden inputs, preselected options, prefilled text.
export function defaultAnswers(model) {
  const data = Object.create(null);
  for (const [name, value] of model.hidden) data[name] = value;
  for (const field of model.fields) {
    if (!field.name) continue;
    const value = field.kind === "text"
      ? textValue(field, field.value)
      : choiceValue(field, new Set(field.options.flatMap((o, i) => (o.checked ? [i] : []))));
    if (value !== undefined) data[field.name] = value;
  }
  return data;
}

function drawSpans(doc, parent, spans) {
  for (const span of spans) {
    if (span.text.includes("\n") || !span.style) {
      const parts = span.text.split("\n");
      parts.forEach((part, i) => {
        if (i) parent.appendChild(doc.createElement("br"));
        if (part) {
          if (span.style) {
            const el = doc.createElement(span.style === "em" ? "em" : span.style);
            el.textContent = part;
            parent.appendChild(el);
          } else {
            parent.appendChild(doc.createTextNode(part));
          }
        }
      });
    } else {
      const el = doc.createElement(span.style);
      el.textContent = span.text;
      parent.appendChild(el);
    }
  }
}

function el(doc, tag, className, text) {
  const e = doc.createElement(tag);
  if (className) e.className = className;
  if (text !== undefined) e.textContent = text;
  return e;
}

// Draws `model` and wires Submit and Cancel. Returns {el, setBusy, setStatus}. `onSubmit(data)`
// gets the answer once every field passes its rules; `onCancel()` takes no answer.
export function buildFormCard(model, { doc = globalThis.document, onSubmit, onCancel, uid = "f" }) {
  const root = el(doc, "div", "formcard");
  const readers = []; // {field, read(): value, error: element, box: element}
  const cardAnswers = new Map();
  let counter = 0;

  function drawBlock(parent, block, scope) {
    if (block.kind === "text") {
      const node = el(doc, block.heading ? "div" : "p", block.heading ? "fheading" : "ftext");
      drawSpans(doc, node, block.spans);
      parent.appendChild(node);
    } else if (block.kind === "list") {
      const list = el(doc, block.ordered ? "ol" : "ul", "flist");
      for (const item of block.items) {
        const li = doc.createElement("li");
        drawSpans(doc, li, item);
        list.appendChild(li);
      }
      parent.appendChild(list);
    } else if (block.kind === "pre") {
      parent.appendChild(el(doc, "pre", "fpre", block.text));
    } else if (block.kind === "table") {
      const table = el(doc, "table", "ftable");
      for (const row of block.rows) {
        const tr = doc.createElement("tr");
        for (const cell of row) {
          const td = doc.createElement("td");
          drawSpans(doc, td, cell);
          tr.appendChild(td);
        }
        table.appendChild(tr);
      }
      parent.appendChild(table);
    } else if (block.kind === "field") {
      drawField(parent, block.field);
    }
  }

  function row(parent, field, control, labelSpans, className) {
    const label = el(doc, "label", className || "foption");
    label.appendChild(control);
    const text = el(doc, "span", "flabel");
    drawSpans(doc, text, labelSpans);
    label.appendChild(text);
    parent.appendChild(label);
  }

  function drawField(parent, field) {
    const box = el(doc, "div", "ffield");
    const error = el(doc, "div", "ferror");
    error.hidden = true;
    const group = "g" + uid + counter++;
    let read;
    if (field.kind === "text") {
      const input = field.multiline ? doc.createElement("textarea") : doc.createElement("input");
      if (!field.multiline) input.type = field.type;
      input.className = "fcontrol";
      input.value = field.value;
      if (field.placeholder) input.placeholder = field.placeholder;
      if (field.multiline) input.rows = field.rows;
      if (field.min !== undefined) input.min = String(field.min);
      if (field.max !== undefined) input.max = String(field.max);
      if (field.step) input.step = field.step;
      if (field.maxLength !== undefined) input.maxLength = field.maxLength;
      const caption = el(doc, "label", "fquestion");
      drawSpans(doc, caption, field.label);
      if (field.required) caption.appendChild(el(doc, "span", "frequired", " *"));
      box.appendChild(caption);
      box.appendChild(input);
      read = () => textValue(field, input.value);
    } else if (field.select) {
      const select = el(doc, "select", "fcontrol");
      select.multiple = field.multi;
      field.options.forEach((option, i) => {
        const o = doc.createElement("option");
        o.value = String(i);
        o.textContent = spansText(option.label);
        o.selected = option.checked;
        o.disabled = option.disabled;
        select.appendChild(o);
      });
      if (field.label.length) {
        const caption = el(doc, "label", "fquestion");
        drawSpans(doc, caption, field.label);
        box.appendChild(caption);
      }
      box.appendChild(select);
      read = () => {
        const checked = new Set();
        field.options.forEach((_, i) => {
          if (select.options[i].selected) checked.add(i);
        });
        return choiceValue(field, checked);
      };
    } else {
      const list = el(doc, "div", "foptions");
      const inputs = field.options.map((option, i) => {
        const input = doc.createElement("input");
        input.type = field.multi ? "checkbox" : "radio";
        input.name = group;
        input.checked = option.checked;
        input.disabled = option.disabled;
        row(list, field, input, option.label);
        return input;
      });
      let otherText = null;
      if (field.other) {
        otherText = el(doc, "input", "fcontrol fother");
        otherText.type = "text";
        otherText.placeholder = "Other";
        row(list, field, otherText, [{ text: "Other" }], "foption fotherrow");
      }
      box.appendChild(list);
      read = () => {
        const checked = new Set();
        inputs.forEach((input, i) => {
          if (input.checked) checked.add(i);
        });
        return choiceValue(field, checked, otherText ? otherText.value : "");
      };
    }
    box.appendChild(error);
    parent.appendChild(box);
    if (field.name) readers.push({ field, read, error, box });
  }

  function drawCards(parent) {
    model.cards.forEach((card, index) => {
      const box = el(doc, "div", "fcard");
      for (const block of card.blocks) drawBlock(box, block);
      if (!card.name) return parent.appendChild(box);
      const group = "c" + uid + index;
      const options = el(doc, "div", "foptions");
      for (const [label, value] of [[card.yes, true], [card.no, false], ["Skip", undefined]]) {
        const input = doc.createElement("input");
        input.type = "radio";
        input.name = group;
        input.checked = value === undefined;
        input.addEventListener("change", () => cardAnswers.set(card.name, value));
        row(options, null, input, [{ text: label }]);
      }
      box.appendChild(options);
      parent.appendChild(box);
    });
  }

  for (const section of model.sections) {
    const node = el(doc, "div", section.fieldset ? "fsection fieldset" : "fsection");
    if (section.title.length) {
      const legend = el(doc, "div", "flegend");
      drawSpans(doc, legend, section.title);
      node.appendChild(legend);
    }
    for (const block of section.blocks) drawBlock(node, block);
    root.appendChild(node);
  }
  if (model.cards.length) drawCards(root);

  const actions = el(doc, "div", "factions");
  const submit = el(doc, "button", "fsubmit allow", "Submit");
  submit.type = "button";
  const cancel = el(doc, "button", "fcancel danger", "Cancel");
  cancel.type = "button";
  const status = el(doc, "div", "fstatus");
  actions.appendChild(submit);
  actions.appendChild(cancel);
  root.appendChild(actions);
  root.appendChild(status);

  function collect() {
    const data = Object.create(null);
    for (const [name, value] of model.hidden) data[name] = value;
    let invalid = 0;
    for (const { field, read, error, box } of readers) {
      const value = read();
      const message = fieldError(field, value);
      error.hidden = !message;
      error.textContent = message || "";
      box.dataset.invalid = message ? "true" : "false";
      if (message) invalid++;
      else if (value !== undefined) data[field.name] = value;
    }
    for (const [name, value] of cardAnswers) if (value !== undefined) data[name] = value;
    return { data, invalid };
  }

  submit.addEventListener("click", () => {
    const { data, invalid } = collect();
    status.textContent = invalid ? "Fix the marked fields." : "";
    if (!invalid) onSubmit(data);
  });
  cancel.addEventListener("click", () => onCancel());

  return {
    el: root,
    submit,
    cancel,
    setBusy(busy) {
      submit.disabled = busy;
      cancel.disabled = busy;
      root.dataset.busy = busy ? "true" : "false";
    },
    setStatus(text) {
      status.textContent = text;
    },
  };
}
