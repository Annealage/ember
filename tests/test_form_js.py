"""The ask form (``static/form.js``) under Node: the agent's HTML read into a model,
what the model refuses to carry, and the answer a drawn form submits.

The drawing runs against a tiny fake document, so what is checked is the data path:
which controls are made, how a click or a typed value becomes ``{name: value}`` as
omp's ask reads it (a radio is a string, a checkbox group a list, a number a number),
that ``required`` and ``min`` hold the submit back, and that nothing the agent wrote
becomes markup.
"""

import json
import pathlib
import shutil
import subprocess

import pytest

from annealage_ember import product

STATIC = pathlib.Path(product.__file__).resolve().parent / "static"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")

HARNESS = r"""
import { pathToFileURL } from "node:url";
const form = await import(pathToFileURL(process.argv[1] + "/form.js").href);
const store = (await import(pathToFileURL(process.argv[1] + "/store.js").href)).store;

class El {
  constructor(tag) {
    this.tag = tag; this.children = []; this.listeners = {}; this.dataset = {};
    this.className = ""; this.textContent = ""; this.value = ""; this.checked = false;
    this.disabled = false; this.hidden = false; this.selected = false; this.options = null;
  }
  appendChild(c) { this.children.push(c); if (this.tag === "select" && c.tag === "option") (this.options ||= []).push(c); return c; }
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  click() { for (const f of this.listeners.click || []) f(); }
  fire(t) { for (const f of this.listeners[t] || []) f(); }
  all(pred, out = []) { for (const c of this.children) { if (pred(c)) out.push(c); if (c.all) c.all(pred, out); } return out; }
}
const doc = { createElement: (t) => new El(t), createTextNode: (t) => Object.assign(new El("#text"), { textContent: t }) };

function draw(html) {
  const model = form.parseForm(html);
  const out = { submitted: [], cancelled: 0 };
  const card = form.buildFormCard(model, {
    doc, uid: "t", onSubmit: (d) => out.submitted.push(JSON.parse(JSON.stringify(d))), onCancel: () => out.cancelled++,
  });
  out.card = card; out.model = model;
  out.inputs = (type) => card.el.all((e) => e.tag === "input" && e.type === type);
  out.byTag = (tag) => card.el.all((e) => e.tag === tag);
  out.text = () => card.el.all((e) => e.tag === "#text" || e.textContent).map((e) => e.textContent).join("|");
  return out;
}

const cases = {
  parse() {
    const m = form.parseForm('<form><fieldset><legend>Which db?</legend><p>Pick <b>one</b>.</p>' +
      '<label><input type="radio" name="db" value="pg" checked> Postgres</label>' +
      '<label><input type="radio" name="db" value="my"> MySQL</label></fieldset>' +
      '<ul><li>one<li>two</ul><input type="hidden" name="h" value="x"></form>');
    return {
      sections: m.sections.map((s) => ({ title: form.spansText(s.title), kinds: s.blocks.map((b) => b.kind) })),
      options: m.fields[0].options.map((o) => [o.value, form.spansText(o.label), o.checked]),
      other: m.fields[0].other, hidden: m.hidden,
      list: m.sections.flatMap((s) => s.blocks).filter((b) => b.kind === "list").map((b) => b.items.map(form.spansText)),
    };
  },
  defaults() {
    const m = form.parseForm('<form><input type="radio" name="r" value="a"><input type="radio" name="r" value="b" checked>' +
      '<input type="checkbox" name="c" value="x" checked><input type="checkbox" name="c" value="y" checked><input type="checkbox" name="c" value="z">' +
      '<select name="s"><option value="1">One<option value="2" selected>Two</select>' +
      '<select name="m" multiple><option>a<option selected>b<option selected>c</select>' +
      '<input name="n" type="number" value="7"><input name="t" value="hi"><textarea name="ta">\nline</textarea>' +
      '<input type="checkbox" name="solo" value="on"></form>');
    return form.defaultAnswers(m);
  },
  sanitiser() {
    const hostile = '<form onsubmit="x()"><script>alert(1)</script><style>b{}</style><iframe src="//evil"></iframe>' +
      '<img src=x onerror="alert(1)"><p onclick="x()" style="x">Hello <a href="javascript:alert(1)">link</a></p>' +
      '<custom-tag>kept text</custom-tag><svg><text>no</text></svg><button name="b">Go</button>' +
      '<input name="q" value="v" onfocus="x()"></form>';
    const d = draw(hostile);
    const tags = new Set(d.card.el.all(() => true).map((e) => e.tag));
    return {
      tags: [...tags].sort(), text: d.text(),
      attrs: d.card.el.all(() => true).filter((e) => e.onclick || e.onfocus || e.href || e.src).length,
      names: d.model.fields.map((f) => f.name),
    };
  },
  entitiesAndBareAngles() {
    const m = form.parseForm('<form><p>a &amp; b &lt;c&gt; &#65; 1 < 2</p><input name="q"></form>');
    return form.spansText(m.sections[0].blocks[0].spans);
  },
  radioAndCheckboxSubmit() {
    const d = draw('<form><fieldset><legend>DB</legend>' +
      '<label><input type="radio" name="db" value="pg" checked> PG</label><label><input type="radio" name="db" value="my"> MY</label></fieldset>' +
      '<label><input type="checkbox" name="o" value="a" checked> A</label><label><input type="checkbox" name="o" value="b"> B</label>' +
      '<label>N <input type="number" name="n" value="3" min="1" max="9"></label><label>Note <input name="note" value="hi"></label>' +
      '<input type="hidden" name="h" value="1"></form>');
    const radios = d.inputs("radio");
    radios[0].checked = false; radios[1].checked = true;
    const boxes = d.inputs("checkbox");
    boxes[1].checked = true;
    const number = d.inputs("number")[0];
    number.value = "5";
    d.inputs("text").find((i) => !i.placeholder).value = "yo";
    d.card.submit.click();
    return d.submitted;
  },
  select() {
    const d = draw('<form><select name="s"><option value="1">One<option value="2" selected>Two</select>' +
      '<select name="m" multiple><option value="a">A<option value="b" selected>B<option value="c">C</select></form>');
    const [single, multi] = d.byTag("select");
    single.options[0].selected = true; single.options[1].selected = false;
    multi.options[2].selected = true;
    d.card.submit.click();
    return d.submitted;
  },
  other() {
    const d = draw('<form><label><input type="radio" name="r" value="a"> A</label><label><input type="radio" name="r" value="b"> B</label></form>');
    d.inputs("radio")[0].checked = true;
    const other = d.inputs("text")[0];
    other.value = "something else";
    d.card.submit.click();
    return d.submitted;
  },
  validation() {
    const d = draw('<form><label>Name <input name="name" required></label><label>Age <input type="number" name="age" min="18" value="3"></label></form>');
    d.card.submit.click();
    const blocked = { submitted: d.submitted.length, errors: d.byTag("div").filter((e) => e.className === "ferror" && !e.hidden).map((e) => e.textContent) };
    d.inputs("text")[0].value = "Ann";
    d.inputs("number")[0].value = "20";
    d.card.submit.click();
    return { blocked, after: d.submitted };
  },
  cancelAndBusy() {
    const d = draw('<form><input name="q"></form>');
    d.card.cancel.click();
    d.card.setBusy(true);
    return { cancelled: d.cancelled, disabled: [d.card.submit.disabled, d.card.cancel.disabled] };
  },
  deck() {
    const d = draw('<form><booldeck yes="Ship" no="Hold"><card name="c1"><p>Ship A?</p></card><card name="c2"><p>Ship B?</p></card><card name="c3"><p>C?</p></card></booldeck></form>');
    const radios = d.inputs("radio");
    radios[0].checked = true; radios[0].fire("change");      // c1 -> Ship (true)
    radios[4].checked = true; radios[4].fire("change");      // c2 -> Hold (false)
    d.card.submit.click();                                    // c3 skipped
    return { submitted: d.submitted, labels: d.text().includes("Ship") && d.text().includes("Hold") };
  },
  noControlsOutsideTheFirstForm() {
    const m = form.parseForm('<p>before</p><form><input name="in"></form><form><input name="out"></form>');
    return m.fields.map((f) => f.name);
  },
  negativeLengthLimits() {
    const m = form.parseForm('<form><input name="a" minlength="-1" maxlength="-1"><input name="b" maxlength="3"></form>');
    return m.fields.map((f) => [f.minLength, f.maxLength]);
  },
  storeFormRequest() {
    store.addChatFormRequest("f1", "<form></form>", 5000, 1234);
    store.addChatFormRequest("f1", "<form>again</form>", null, 1);
    store.markChatPermissionSubmitted("f1", "form");
    const entry = store.getState().chat.pending[0];
    const shown = { n: store.getState().chat.pending.length, kind: entry.kind, html: entry.html, timeout: entry.timeout_ms, submitted: entry.submitted };
    store.removeChatPermissionRequest("f1");
    return { shown, after: store.getState().chat.pending.length };
  },
};
console.log(JSON.stringify(cases[process.argv[2]]()));
"""


def run(case):
    out = subprocess.run(
        ["node", "--input-type=module", "-e", HARNESS, str(STATIC), case],
        capture_output=True,
        text=True,
        check=False,
    )
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_the_form_is_read_into_sections_options_hidden_inputs_and_lists():
    model = run("parse")
    assert model["sections"][0] == {"title": "Which db?", "kinds": ["text", "field"]}
    assert model["options"] == [["pg", "Postgres", True], ["my", "MySQL", False]]
    assert model["other"] is True
    assert model["hidden"] == [["h", "x"]]
    assert model["list"] == [["one", "two"]]


def test_preselected_values_are_the_default_answers():
    answers = run("defaults")
    assert answers["r"] == "b"
    assert answers["c"] == ["x", "y"]
    assert answers["s"] == "2"
    assert answers["m"] == ["b", "c"]
    assert answers["n"] == 7 and isinstance(answers["n"], int)
    assert answers["t"] == "hi"
    assert answers["ta"] == "line"
    # A lone unchecked checkbox answers nothing.
    assert "solo" not in answers


def test_script_handlers_frames_and_unknown_tags_never_reach_the_drawn_form():
    result = run("sanitiser")
    assert result["attrs"] == 0
    assert "alert" not in result["text"] and "evil" not in result["text"]
    assert "kept text" in result["text"] and "Hello" in result["text"]
    # Only the whitelisted elements were made.
    assert set(result["tags"]) <= {
        "div",
        "p",
        "span",
        "label",
        "input",
        "button",
        "b",
        "em",
        "strong",
        "code",
        "mark",
        "br",
        "ul",
        "ol",
        "li",
        "pre",
        "table",
        "tr",
        "td",
        "select",
        "option",
        "textarea",
        "#text",
    }
    assert "script" not in result["tags"] and "iframe" not in result["tags"]
    assert "svg" not in result["tags"] and "img" not in result["tags"]
    assert result["names"] == ["q"]


def test_entities_are_decoded_and_a_stray_angle_bracket_is_text():
    assert run("entitiesAndBareAngles") == "a & b <c> A 1 < 2"


def test_a_negative_length_limit_is_ignored():
    assert run("negativeLengthLimits") == [[None, None], [None, 3]]


def test_submit_maps_radio_checkbox_number_text_and_hidden_to_named_data():
    (data,) = run("radioAndCheckboxSubmit")
    assert data == {"h": "1", "db": "my", "o": ["a", "b"], "n": 5, "note": "yo"}
    assert isinstance(data["n"], int)


def test_a_single_select_is_a_string_and_a_multiple_select_a_list():
    (data,) = run("select")
    assert data == {"s": "1", "m": ["b", "c"]}


def test_other_text_stands_in_for_the_radio_answer():
    (data,) = run("other")
    assert data == {"r": "something else"}


def test_required_and_min_hold_the_submit_back_until_they_pass():
    result = run("validation")
    assert result["blocked"]["submitted"] == 0
    assert result["blocked"]["errors"] == ["Required", "Must be at least 18"]
    assert result["after"] == [{"name": "Ann", "age": 20}]


def test_cancel_calls_back_and_busy_disables_both_buttons():
    assert run("cancelAndBusy") == {"cancelled": 1, "disabled": [True, True]}


def test_booldeck_cards_answer_true_false_and_a_skipped_card_is_left_out():
    result = run("deck")
    assert result["submitted"] == [{"c1": True, "c2": False}]
    assert result["labels"] is True


def test_only_the_first_form_is_read():
    assert run("noControlsOutsideTheFirstForm") == ["in"]


def test_a_form_request_in_the_store_is_one_pending_entry_that_a_resolution_removes():
    result = run("storeFormRequest")
    assert result["shown"] == {
        "n": 1,
        "kind": "form",
        "html": "<form></form>",
        "timeout": 5000,
        "submitted": "form",
    }
    assert result["after"] == 0
