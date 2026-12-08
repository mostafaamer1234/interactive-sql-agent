import { BrowserEngine, LocalEngine } from "./engines.js";

const $ = (s, el = document) => el.querySelector(s);
const store = {
  get(k, d = null) { try { return localStorage.getItem(k) ?? sessionStorage.getItem(k) ?? d; } catch { return d; } },
  set(k, v, persist = true) {
    try { (persist ? localStorage : sessionStorage).setItem(k, v); (persist ? sessionStorage : localStorage).removeItem(k); } catch {}
  },
  del(k) { try { localStorage.removeItem(k); sessionStorage.removeItem(k); } catch {} },
};

function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "html") el.innerHTML = v;
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  return el;
}
const svg = (d) => { const s = h("span", { html: `<svg viewBox="0 0 20 20">${d}</svg>` }); return s.firstChild; };
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

const state = { config: null, engine: null, mode: null, busy: false, activeClarify: null };
const ui = {
  thread: $("#thread"), input: $("#input"), send: $("#sendBtn"), status: $("#status"), statusText: $("#statusText"),
  schema: $("#schema"), prefs: $("#prefs"), dbName: $("#dbName"), engineNote: $("#engineNote"), forget: $("#forgetBtn"),
};

/* ------------------------------------------------------------ formatting */
const isNum = (v) => typeof v === "number";
function fmt(v, col = "") {
  if (v === null || v === undefined) return h("span", { class: "null" }, "null");
  if (isNum(v)) {
    const money = /revenue|amount|price|total|value|spend|sales|cost|margin|aov|fee/i.test(col);
    if (!Number.isInteger(v) || money) return v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    return /(^|_)id$/i.test(col) ? String(v) : v.toLocaleString("en-US");
  }
  return String(v);
}
function highlightSQL(sql) {
  const kws = "SELECT|FROM|WHERE|AND|OR|NOT|IN|IS|NULL|AS|JOIN|LEFT|RIGHT|INNER|OUTER|ON|GROUP|BY|ORDER|HAVING|LIMIT|OFFSET|WITH|CASE|WHEN|THEN|ELSE|END|DISTINCT|COUNT|SUM|AVG|MIN|MAX|ROUND|COALESCE|DESC|ASC|UNION|ALL|EXISTS|BETWEEN|LIKE|DATE|DATETIME|STRFTIME|CAST|OVER|PARTITION|RANK|ROW_NUMBER|DENSE_RANK|NULLIF|IFNULL|USING|CROSS";
  const re = new RegExp(`(--[^\\n]*)|('(?:[^']|'')*')|\\b(\\d+(?:\\.\\d+)?)\\b|\\b(${kws})\\b`, "gi");
  let out = "", last = 0, m;
  while ((m = re.exec(sql))) {
    out += esc(sql.slice(last, m.index));
    const cls = m[1] ? "cm" : m[2] ? "str" : m[3] ? "num" : "kw";
    out += `<span class="${cls}">${esc(m[0])}</span>`;
    last = re.lastIndex;
  }
  return out + esc(sql.slice(last));
}
function csv(columns, rows) {
  const q = (v) => (v == null ? "" : /[",\n]/.test(String(v)) ? `"${String(v).replace(/"/g, '""')}"` : String(v));
  return [columns.map(q).join(","), ...rows.map((r) => r.map(q).join(","))].join("\n");
}
const secs = (ms) => (ms < 1000 ? `${(ms / 1000).toFixed(1)}s` : `${(ms / 1000).toFixed(1)}s`);

/* ------------------------------------------------------------------ rail */
function setStatus(kind, text) { ui.status.className = `status ${kind}`; ui.statusText.textContent = text; }

async function renderRail() {
  let info;
  try { info = await state.engine.info(); } catch (e) { ui.schema.replaceChildren(h("p", { class: "muted" }, "Schema unavailable.")); return; }
  ui.dbName.textContent = info.database;
  ui.schema.replaceChildren(...info.schema.map((t) =>
    h("details", {},
      h("summary", {}, t.name, h("span", { class: "count" }, t.row_count.toLocaleString())),
      h("ul", {}, t.columns.map((c) => h("li", { title: c.comment || "" },
        h("span", { class: "col" }, c.name),
        c.pk && h("span", { class: "tag pk" }, "PK"),
        c.fk && h("span", { class: "tag fk", title: `→ ${c.fk}` }, "FK"),
        h("span", { class: "type" }, c.type)))))));
  renderPrefs(info.preferences || {});
}
function renderPrefs(prefs) {
  const entries = Object.entries(prefs);
  ui.forget.hidden = !entries.length;
  ui.prefs.replaceChildren(...(entries.length
    ? entries.map(([k, v]) => h("li", {}, h("b", {}, k), v))
    : [h("li", { class: "empty" }, "None yet. Tick “remember” when answering a question and Quarry won’t ask again.")]));
}

const NOTES = {
  browser: () => `Runs entirely in this tab on a demo store database (data through ${state.config.data_as_of}). Uses your own API key.`,
  local: () => "Connected to the agent running on your machine: your database, your credentials.",
  cli: () => "Use the same agent from a terminal.",
};

/* ----------------------------------------------------------------- empty */
function emptyState() {
  const wrap = h("section", { class: "empty" },
    h("div", { class: "eyebrow" }, "Ask your database"),
    h("h1", { class: "display" }, "Plain questions in. Checked SQL out."),
    h("p", { class: "lede" }, "Quarry reads the schema before it writes a line, asks you when a question could mean two things, and runs every query before it answers."),
    h("div", { class: "how" },
      h("div", {}, h("b", {}, "01 · Inspect"), "Tables, keys, real values"),
      h("div", {}, h("b", {}, "02 · Clarify"), "One question, only if it matters"),
      h("div", {}, h("b", {}, "03 · Verify"), "Validated and run read-only"),
      h("div", {}, h("b", {}, "04 · Explain"), "Assumptions stated plainly")));
  if (state.mode === "browser" && !state.engine.hasKey()) wrap.append(keyNotice());
  if (state.mode === "local" && state.localError) wrap.append(localNotice());
  wrap.append(h("div", { class: "suggest-label" }, state.mode === "local" ? "Try one" : "Try one on the demo store"),
    h("div", { class: "suggestions" }, state.config.suggestions.map((s, i) =>
      h("button", { type: "button", onclick: () => submit(s) }, h("span", {}, String(i + 1).padStart(2, "0")), s))));
  return wrap;
}
function keyNotice() {
  const input = h("input", { type: "password", placeholder: "Paste your API key (sk-ant-…)", autocomplete: "off", spellcheck: "false" });
  const remember = h("input", { type: "checkbox" });
  return h("div", { class: "notice" },
    h("h3", {}, "Add an API key to run it here"),
    h("p", {}, "The key stays in your browser and goes only to the model API. Prefer not to? Switch to Local or Terminal on the left."),
    h("div", { class: "row" }, input,
      h("button", { class: "primary", type: "button", onclick: () => {
        if (!input.value.trim()) return input.focus();
        saveKey(input.value.trim(), remember.checked);
        render();
      } }, "Use key")),
    h("label", { class: "check" }, remember, "Remember on this device"));
}
function localNotice() {
  return h("div", { class: "notice" },
    h("h3", {}, "Local agent not reachable"),
    h("p", {}, h("span", {}, `Couldn’t reach ${state.localUrl}. Start it in the project folder with `), h("code", {}, "python -m sqlagent.web"), h("span", {}, ", then reconnect.")),
    h("div", { class: "row" }, h("button", { class: "primary", type: "button", onclick: () => setMode("local") }, "Reconnect")));
}

function render() {
  for (const b of document.querySelectorAll("#engineSwitch button")) b.setAttribute("aria-selected", String(b.dataset.engine === state.mode));
  ui.engineNote.textContent = NOTES[state.mode]();
  const composer = $("#composer");
  if (state.mode === "cli") {
    composer.hidden = true;
    const panel = $("#cliTpl").content.cloneNode(true);
    for (const pre of panel.querySelectorAll("pre")) {
      const btn = h("button", { class: "copy", type: "button" }, "Copy");
      btn.onclick = () => { navigator.clipboard.writeText(pre.textContent.replace(/Copy$/, "").trim()); btn.textContent = "Copied"; setTimeout(() => (btn.textContent = "Copy"), 1200); };
      pre.append(btn);
    }
    ui.thread.replaceChildren(panel);
    setStatus("ok", "Terminal mode");
    return;
  }
  composer.hidden = false;
  if (!ui.thread.querySelector(".run")) ui.thread.replaceChildren(emptyState());
  if (state.mode === "browser") setStatus(state.engine.hasKey() ? "ok" : "warn", state.engine.hasKey() ? "Browser engine ready · demo store" : "Browser engine · needs an API key");
  else setStatus(state.localError ? "err" : "ok", state.localError ? "Local agent offline" : `Local agent · ${state.localInfo?.database || ""}`);
}

/* ---------------------------------------------------------------- engines */
function saveKey(key, remember) {
  store.set("quarry.key", key, remember);
  store.set("quarry.keyRemember", remember ? "1" : "0", true);
  if (state.browser) state.browser.setKey(key);
}
async function getBrowser() {
  if (!state.browser) {
    state.browser = new BrowserEngine({ ...state.config, model: store.get("quarry.model", state.config.model), effort: store.get("quarry.effort", state.config.effort) });
    state.browserReady = state.browser.init();
    state.browser.setKey(store.get("quarry.key"));
  }
  await state.browserReady;
  return state.browser;
}
async function setMode(mode) {
  state.mode = mode;
  store.set("quarry.engine", mode);
  if (mode === "cli") return render();
  ui.schema.replaceChildren(h("div", { class: "skeleton" }), h("div", { class: "skeleton" }), h("div", { class: "skeleton" }));
  setStatus("", mode === "local" ? "Connecting to local agent…" : "Loading demo database…");
  if (mode === "local") {
    state.localUrl = store.get("quarry.localUrl", location.protocol.startsWith("http") && /^(localhost|127\.0\.0\.1)$/.test(location.hostname) ? location.origin : "http://127.0.0.1:8765");
    const eng = new LocalEngine(state.localUrl);
    try { state.localInfo = await eng.info(); state.localError = null; state.engine = eng; }
    catch (e) { state.localError = e; state.engine = { info: async () => { throw e; }, hasKey: () => false }; }
  } else {
    try { state.engine = await getBrowser(); }
    catch (e) { setStatus("err", "Couldn’t load the demo database"); return; }
  }
  ui.thread.replaceChildren();
  render();
  renderRail();
}

/* ------------------------------------------------------------------- runs */
const VERBS = {
  describe_tables: ["Read schema", (i) => (i.tables || []).join(", ")],
  profile_column: ["Profiled column", (i) => `${i.table}.${i.column}`],
  search_values: ["Matched a value", (i) => `“${i.term}”`],
  lookup_glossary: ["Checked glossary", (i) => `“${i.term}”`],
  validate_sql: ["Validated query", (i) => i.sql],
  run_query: ["Ran query", (i) => i.sql],
  ask_user: ["Asked you", (i) => i.ambiguity],
  submit_answer: ["Wrote answer", () => ""],
};

function newRun(question) {
  const t0 = performance.now();
  const list = h("ol");
  const label = h("span", {}, "Working");
  const head = h("button", { class: "trace-head", type: "button" },
    svg('<path d="M6 8l4 4 4-4"/>'), label, h("span", { class: "bar" }));
  head.firstChild.classList.add("chev");
  const trace = h("div", { class: "trace" }, head, list);
  head.onclick = () => trace.classList.toggle("collapsed");
  const body = h("div");
  const el = h("article", { class: "run" }, h("h2", { class: "q" }, question), trace, body);
  let live = null, steps = 0;
  const stamp = () => h("span", { class: "t" }, secs(performance.now() - t0));
  return {
    el, body, t0,
    step(name, input) {
      if (live) live.classList.replace("live", "done");
      const [verb, detail] = VERBS[name] || [name, () => ""];
      live = h("li", { class: "live" }, stamp(), h("span", { class: "verb" }, verb), h("span", { class: "detail", title: detail(input) }, detail(input).replace(/\s+/g, " ")));
      live.dataset.tool = name;
      list.append(live); steps++;
      label.textContent = `Working · ${steps} step${steps > 1 ? "s" : ""}`;
    },
    note(text) { list.append(h("li", { class: "note done" }, stamp(), h("span", { class: "detail" }, text))); },
    queryDone(ev) {
      if (live && live.dataset.tool === "run_query") live.querySelector(".detail").prepend(h("em", {}, `${ev.row_count}${ev.truncated ? "+" : ""} rows · ${Math.round(ev.elapsed_ms)} ms · `));
    },
    finish(ok, text) {
      if (live) live.classList.replace("live", ok ? "done" : "err");
      label.textContent = text;
      if (ok) trace.classList.add("collapsed");
    },
  };
}

function clarifyCard(ev, run) {
  const keys = ev.options.map((_, i) => String(i + 1));
  const other = h("input", { type: "text", placeholder: "Or describe what you mean…" });
  const remember = h("input", { type: "checkbox" });
  const card = h("div", { class: "clarify" },
    h("div", { class: "eyebrow" }, `Needs your call · ${ev.ambiguity}`),
    h("h3", {}, ev.question),
    h("p", { class: "why" }, ev.why));
  const done = (choice, shown) => {
    state.activeClarify = null;
    state.engine.answer(ev.id, choice, remember.checked);
    card.classList.add("answered");
    card.replaceChildren(
      h("div", { class: "eyebrow" }, `You decided · ${ev.ambiguity}`),
      h("h3", {}, ev.question),
      h("div", { class: "answered-with" }, h("b", {}, shown), remember.checked ? " · remembered" : ""));
    if (remember.checked) setTimeout(renderRail, 300);
  };
  const opts = ev.options.map((o, i) => h("button", { class: "option", type: "button", onclick: () => done(o.label, o.label) },
    h("span", { class: "k" }, keys[i]), h("span", {}, h("b", {}, o.label), h("small", {}, o.interpretation))));
  other.addEventListener("keydown", (e) => { if (e.key === "Enter" && other.value.trim()) { e.preventDefault(); done(other.value.trim(), other.value.trim()); } });
  card.append(h("div", { class: "options" }, opts),
    h("div", { class: "clarify-foot" }, other, h("label", { class: "check" }, remember, "Remember this")));
  state.activeClarify = { pick: (k) => { const i = keys.indexOf(k); if (i >= 0) opts[i].click(); } };
  run.body.append(card);
  setTimeout(() => opts[0]?.focus({ preventScroll: true }), 50);
  scrollDown();
}

function answerCard(ev, run) {
  const a = ev.answer;
  const cols = a.columns || [], rows = a.rows || [];
  const interp = h("dl", { class: "interp" },
    h("dt", {}, "Read as"), h("dd", {}, a.interpretation),
    (a.assumptions || []).length && [h("dt", {}, "Assumed"), h("dd", {}, h("ul", {}, a.assumptions.map((x) => h("li", {}, x))))],
    (a.clarifications || []).length && [h("dt", {}, "You chose"), h("dd", {}, a.clarifications.map((c) => c.answer).join(" · "))]);

  let resultPane;
  if (a.result_error) resultPane = h("div", { class: "pane" }, h("div", { class: "error-card" }, a.result_error));
  else if (rows.length === 1 && cols.length === 1 && isNum(rows[0][0])) {
    resultPane = h("div", { class: "pane" }, h("div", { class: "big-number" }, fmt(rows[0][0], cols[0]), h("small", {}, cols[0])));
  } else {
    const numeric = cols.map((_, i) => rows.length > 0 && rows.every((r) => r[i] === null || isNum(r[i])));
    resultPane = h("div", { class: "pane" }, h("table", { class: "grid" },
      h("thead", {}, h("tr", {}, h("th", { class: "idx" }, "#"), cols.map((c, i) => h("th", { class: numeric[i] ? "num" : "" }, c)))),
      h("tbody", {}, rows.map((r, n) => h("tr", {}, h("td", { class: "idx" }, n + 1), r.map((v, i) => h("td", { class: numeric[i] ? "num" : "" }, fmt(v, cols[i]))))))));
  }
  const sqlPane = h("div", { class: "pane", hidden: true }, h("pre", { class: "sql", html: highlightSQL(a.sql.trim()) }));
  const tabs = ["Result", "SQL"].map((t, i) => h("button", { type: "button", "aria-selected": String(i === 0), onclick: (e) => {
    for (const b of e.target.parentNode.children) b.setAttribute("aria-selected", String(b === e.target));
    resultPane.hidden = i !== 0; sqlPane.hidden = i !== 1;
  } }, t));
  const u = ev.usage || {};
  const elapsed = performance.now() - run.t0;
  const copyBtn = h("button", { class: "ghost", type: "button", onclick: () => { navigator.clipboard.writeText(a.sql.trim()); copyBtn.lastChild.textContent = "Copied"; setTimeout(() => (copyBtn.lastChild.textContent = "Copy SQL"), 1200); } },
    svg('<rect x="6" y="6" width="10" height="10" rx="1.5"/><path d="M4 13V5a1 1 0 011-1h8"/>'), h("span", {}, "Copy SQL"));
  const dl = h("button", { class: "ghost", type: "button", disabled: !rows.length, onclick: () => {
    const blob = new Blob([csv(cols, rows)], { type: "text/csv" });
    const link = h("a", { href: URL.createObjectURL(blob), download: "quarry-result.csv" }); link.click(); URL.revokeObjectURL(link.href);
  } }, svg('<path d="M10 3v10M6 9l4 4 4-4M4 16h12"/>'), "Download CSV");

  run.body.append(h("section", { class: "answer" },
    h("div", { class: "answer-head" }, h("p", { class: "summary" }, a.summary), interp),
    h("div", { class: "meta" },
      h("span", { class: `conf ${a.confidence}` }, `${a.confidence} confidence`),
      h("span", {}, `${(a.row_count ?? rows.length).toLocaleString()}${a.truncated ? "+" : ""} row${rows.length === 1 ? "" : "s"}`),
      h("span", {}, `${ev.steps} steps · ${secs(elapsed)}`),
      u.output_tokens ? h("span", { title: "output tokens / cached input tokens" }, `${u.output_tokens.toLocaleString()} out · ${(u.cache_read_input_tokens || 0).toLocaleString()} cached`) : null,
      h("div", { class: "tabs" }, tabs)),
    resultPane, sqlPane,
    h("div", { class: "answer-foot" }, copyBtn, dl)));
  run.finish(true, `${ev.steps} steps · ${secs(elapsed)} · show work`);
}

function scrollDown() { ui.thread.scrollTo({ top: ui.thread.scrollHeight, behavior: "smooth" }); }

async function submit(text) {
  const question = (text ?? ui.input.value).trim();
  if (!question || state.busy || state.mode === "cli") return;
  if (state.mode === "browser" && !state.engine.hasKey()) { render(); $(".notice input")?.focus(); return; }
  if (state.mode === "local" && state.localError) return;
  ui.input.value = ""; autosize();
  if (!ui.thread.querySelector(".run")) ui.thread.replaceChildren();
  const run = newRun(question);
  ui.thread.append(run.el);
  scrollDown();
  state.busy = true; ui.send.disabled = true;
  setStatus("warn", "Working…");
  let finished = false;
  const onEvent = (ev) => {
    if (ev.type === "tool") { if (ev.name !== "ask_user") run.step(ev.name, ev.input || {}); }
    else if (ev.type === "note") run.note(ev.text);
    else if (ev.type === "query") run.queryDone(ev);
    else if (ev.type === "clarify") { run.step("ask_user", ev); setStatus("warn", "Waiting for your answer"); clarifyCard(ev, run); }
    else if (ev.type === "final") { finished = true; answerCard(ev, run); }
    else if (ev.type === "error") { finished = true; fail(run, ev.message); }
    scrollDown();
  };
  try {
    await state.engine.ask(question, onEvent);
    if (!finished) fail(run, "The agent stopped without an answer.");
  } catch (e) {
    fail(run, e.message || String(e));
  } finally {
    state.busy = false; ui.send.disabled = false; state.activeClarify = null;
    render(); ui.input.focus();
  }
}
function fail(run, message) {
  let msg = message;
  if (/401|authentication|api key|x-api-key/i.test(message)) msg = `${message} — check the API key in Settings.`;
  else if (/credit balance/i.test(message)) msg = `${message} — add credits to your API account.`;
  run.body.append(h("div", { class: "error-card" }, h("b", {}, "Couldn’t finish. "), msg));
  run.finish(false, "Stopped");
  state.engine.reset?.(); // a half-finished tool exchange can't be continued
}

/* ------------------------------------------------------------------ wiring */
function autosize() { ui.input.style.height = "auto"; ui.input.style.height = Math.min(ui.input.scrollHeight, 180) + "px"; }
ui.input.addEventListener("input", autosize);
ui.input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); submit(); } });
$("#composer").addEventListener("submit", (e) => { e.preventDefault(); submit(); });
document.addEventListener("keydown", (e) => {
  if (state.activeClarify && /^[1-9]$/.test(e.key) && !["INPUT", "TEXTAREA"].includes(document.activeElement.tagName)) state.activeClarify.pick(e.key);
});
for (const b of document.querySelectorAll("#engineSwitch button")) b.onclick = () => { if (!state.busy) { setMode(b.dataset.engine); closeRail(); } };
$("#newBtn").onclick = () => { if (state.busy) return; state.engine?.reset?.(); ui.thread.replaceChildren(); render(); };
ui.forget.onclick = async () => { await state.engine.forget(); renderRail(); };

const app = $("#app");
const closeRail = () => app.classList.remove("rail-open");
$("#menuBtn").onclick = () => app.classList.add("rail-open");
$("#railClose").onclick = closeRail;
app.addEventListener("click", (e) => { if (app.classList.contains("rail-open") && e.target === app) closeRail(); });

const theme = store.get("quarry.theme");
if (theme) document.documentElement.dataset.theme = theme;
$("#themeBtn").onclick = () => {
  const dark = document.documentElement.dataset.theme ? document.documentElement.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  document.documentElement.dataset.theme = dark ? "light" : "dark";
  store.set("quarry.theme", document.documentElement.dataset.theme);
};

const dlg = $("#settings");
$("#settingsBtn").onclick = () => {
  $("#keyInput").value = store.get("quarry.key", "");
  $("#keyRemember").checked = store.get("quarry.keyRemember") === "1";
  $("#localUrl").value = store.get("quarry.localUrl", "http://127.0.0.1:8765");
  $("#modelInput").value = store.get("quarry.model", state.config.model);
  $("#effortInput").value = store.get("quarry.effort", state.config.effort);
  dlg.showModal();
};
dlg.addEventListener("close", () => {
  if (dlg.returnValue !== "save") return;
  const key = $("#keyInput").value.trim();
  if (key) saveKey(key, $("#keyRemember").checked); else { store.del("quarry.key"); state.browser?.setKey(null); }
  store.set("quarry.localUrl", $("#localUrl").value.trim());
  store.set("quarry.model", $("#modelInput").value.trim() || state.config.model);
  store.set("quarry.effort", $("#effortInput").value);
  if (state.browser) { state.browser.config.model = store.get("quarry.model"); state.browser.config.effort = store.get("quarry.effort"); }
  if (state.mode === "local") setMode("local"); else render();
});

/* -------------------------------------------------------------------- boot */
(async function boot() {
  state.config = await (await fetch("assets/config.json")).json();
  let mode = store.get("quarry.engine");
  if (!mode) {
    mode = "browser";
    if (/^(localhost|127\.0\.0\.1)$/.test(location.hostname)) {
      try { const r = await fetch("/api/info"); if (r.ok) mode = "local"; } catch {}
    }
  }
  await setMode(mode);
  ui.input.focus();
})();
