/* Two interchangeable engines behind one interface:
 *   ask(question, onEvent) -> Promise<void>   events: tool | note | query | clarify | final | error
 *   answer(id, choice, remember)
 *   info() -> { schema, preferences, model, today, database }
 *   reset(), forget()
 * BrowserEngine runs the agent in this tab (SQLite in a worker, the model called with the
 * visitor's own API key). LocalEngine streams from `python -m sqlagent.web`.
 */

const SDK_URL = "https://cdn.jsdelivr.net/npm/@anthropic-ai/sdk@1.15.0/+esm";

/* ------------------------------------------------------------------ shared */
export function asTable(res, maxRows = 20, maxWidth = 28) {
  const cell = (v) => {
    let s = v === null ? "NULL" : typeof v === "number" && !Number.isInteger(v)
      ? v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) : String(v);
    return s.length <= maxWidth ? s : s.slice(0, maxWidth - 1) + "…";
  };
  const rows = res.rows.slice(0, maxRows).map((r) => r.map(cell));
  const w = res.columns.map((c, i) => Math.max(c.length, ...rows.map((r) => r[i].length)));
  const line = (vals) => vals.map((v, i) => v.padEnd(w[i])).join(" | ");
  const out = [line(res.columns), w.map((n) => "-".repeat(n)).join("-+-"), ...rows.map(line)];
  if (res.rows.length > maxRows || res.truncated)
    out.push(`... (${Math.min(maxRows, res.rows.length)} of ${res.rows.length}${res.truncated ? "+" : ""} rows shown)`);
  return out.join("\n");
}

const FORBIDDEN = new Set(("INSERT UPDATE DELETE REPLACE UPSERT MERGE DROP CREATE ALTER TRUNCATE ATTACH DETACH " +
  "PRAGMA VACUUM REINDEX ANALYZE GRANT REVOKE BEGIN COMMIT ROLLBACK SAVEPOINT RELEASE LOAD_EXTENSION").split(" "));

export function guard(sql) {
  const res = { ok: true, errors: [], warnings: [] };
  if (!sql || !sql.trim()) return { ok: false, errors: ["Empty query."], warnings: [] };
  const bare = sql.replace(/('([^']|'')*')|(--[^\n]*)|(\/\*[\s\S]*?\*\/)/g, " ").trim().replace(/;\s*$/, "").trim();
  if (bare.includes(";")) res.errors.push("Only a single statement is allowed.");
  const first = (bare.match(/^\s*(\w+)/) || [])[1];
  if (!first || !["SELECT", "WITH"].includes(first.toUpperCase())) res.errors.push("Query must start with SELECT or WITH.");
  const bad = [...new Set((bare.match(/[A-Za-z_]+/g) || []).map((w) => w.toUpperCase()))].filter((w) => FORBIDDEN.has(w)).sort();
  if (bad.length) res.errors.push(`Forbidden keyword(s): ${bad.join(", ")}.`);
  const up = bare.toUpperCase();
  if (/SELECT\s+\*/.test(up)) res.warnings.push("SELECT * returns every column; list the columns the user needs.");
  if (/\bNOT\s+IN\s*\(\s*SELECT/.test(up)) res.warnings.push("NOT IN (subquery) returns no rows if the subquery yields NULL; prefer NOT EXISTS.");
  res.ok = res.errors.length === 0;
  return res;
}

const norm = (s) => s.trim().replace(/;\s*$/, "").split(/\s+/).join(" ").toLowerCase();
const uid = () => Math.random().toString(36).slice(2) + Date.now().toString(36);

/* ------------------------------------------------------------- SQL worker */
class SqlWorker {
  constructor(bytes) { this.bytes = bytes; this.seq = 0; this.waiting = new Map(); this.timeoutMs = 8000; }
  async start() {
    this.worker = new Worker(new URL("./sqlworker.js", import.meta.url));
    this.worker.onmessage = ({ data }) => {
      const w = this.waiting.get(data.id);
      if (!w) return;
      this.waiting.delete(data.id);
      clearTimeout(w.timer);
      data.ok ? w.resolve(data.result) : w.reject(new Error(data.error));
    };
    await this.call({ op: "open", bytes: this.bytes.slice(0) }, 60000);
  }
  call(msg, timeout = this.timeoutMs) {
    const id = ++this.seq;
    return new Promise((resolve, reject) => {
      const timer = setTimeout(async () => {
        this.waiting.delete(id);
        this.worker.terminate();
        reject(new Error(`Query exceeded the ${timeout / 1000}s time limit. Add filters or aggregate earlier.`));
        await this.start();
      }, timeout);
      this.waiting.set(id, { resolve, reject, timer });
      this.worker.postMessage({ id, ...msg });
    });
  }
  exec(sql, params, limit = 500) { return this.call({ op: "exec", sql, params, limit }); }
}

/* --------------------------------------------------------- browser engine */
export class BrowserEngine {
  constructor(config) {
    this.kind = "browser";
    this.config = config;
    this.messages = [];
    this.pending = new Map();
    this.schemaCache = null;
    this.client = null;
  }

  static storage() {
    try { return { prefs: JSON.parse(localStorage.getItem("quarry.prefs") || "{}") }; } catch { return { prefs: {} }; }
  }

  async init() {
    const bytes = await (await fetch(new URL("./demo.db", import.meta.url))).arrayBuffer();
    this.sql = new SqlWorker(bytes);
    await this.sql.start();
    await this.schema();
  }

  setKey(key) { this.key = key; this.client = null; }
  hasKey() { return !!this.key; }

  async ensureClient() {
    if (this.client) return this.client;
    if (!this.key) throw new Error("Add your API key in Settings to run questions in the browser.");
    const { default: Anthropic } = await import(SDK_URL);
    this.client = new Anthropic({ apiKey: this.key, dangerouslyAllowBrowser: true });
    return this.client;
  }

  get prefs() { return BrowserEngine.storage().prefs; }
  savePref(k, v) {
    const p = this.prefs; p[k.trim().toLowerCase()] = v;
    try { localStorage.setItem("quarry.prefs", JSON.stringify(p)); } catch {}
  }
  forget() { try { localStorage.removeItem("quarry.prefs"); } catch {} }
  reset() { this.messages = []; }

  /* ---- introspection (trusted SQL, not the model's) */
  async schema() {
    if (this.schemaCache) return this.schemaCache;
    const tables = (await this.sql.exec("SELECT name, sql FROM sqlite_master WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name")).rows;
    const out = [];
    for (const [name, ddl] of tables) {
      const cols = (await this.sql.exec(`PRAGMA table_info("${name}")`)).rows;
      const fks = (await this.sql.exec(`PRAGMA foreign_key_list("${name}")`)).rows;
      const count = (await this.sql.exec(`SELECT COUNT(*) FROM "${name}"`)).rows[0][0];
      const comments = {};
      for (const line of (ddl || "").split("\n")) if (line.includes("--")) comments[line.trim().split(/\s+/)[0]] = line.split("--")[1].trim();
      const fkMap = Object.fromEntries(fks.map((f) => [f[3], `${f[2]}.${f[4]}`]));
      out.push({
        name, row_count: count,
        constraints: (ddl || "").split("\n").filter((l) => l.includes("CHECK")).map((l) => l.trim().replace(/,$/, "")),
        columns: cols.map((c) => ({ name: c[1], type: c[2] || "ANY", nullable: !c[3], pk: !!c[5], fk: fkMap[c[1]] || null, comment: comments[c[1]] || null })),
      });
    }
    return (this.schemaCache = out);
  }

  overview() {
    return this.schemaCache.map((t) => {
      const fk = t.columns.filter((c) => c.fk).map((c) => `${c.name}→${c.fk}`).join("; ");
      return `- ${t.name} (${t.row_count.toLocaleString()} rows): ${t.columns.map((c) => c.name + (c.pk ? "*" : "")).join(", ")}${fk ? `  [FK ${fk}]` : ""}`;
    }).join("\n");
  }

  async info() {
    return { engine: "browser", model: this.config.model, database: "demo.db", schema: await this.schema(),
             preferences: this.prefs, today: this.config.data_as_of };
  }

  /* ---- tools */
  async describe(tables) {
    const parts = [];
    for (const t of tables) {
      const info = this.schemaCache.find((x) => x.name === t);
      if (!info) {
        const close = this.schemaCache.map((x) => x.name).filter((n) => n.toLowerCase().includes(t.toLowerCase().replace(/s$/, "")));
        parts.push(`Table '${t}' does not exist.` + (close.length ? ` Did you mean: ${close.join(", ")}?` : ""));
        continue;
      }
      const cols = info.columns.map((c) => `  ${c.name}: ${[c.type, c.pk && "PK", !c.nullable && "NOT NULL"].filter(Boolean).join(" ")}${c.comment ? `  -- ${c.comment}` : ""}`).join("\n");
      const fk = info.columns.filter((c) => c.fk).map((c) => `  ${c.name} → ${c.fk}`).join("\n") || "  (none)";
      const sample = await this.sql.exec(`SELECT * FROM "${t}" LIMIT 3`);
      parts.push(`## ${t} (${info.row_count.toLocaleString()} rows)\nColumns:\n${cols}\nForeign keys:\n${fk}` +
        (info.constraints.length ? `\nConstraints:\n  ${info.constraints.join("\n  ")}` : "") + `\nSample rows:\n${asTable(sample)}`);
    }
    return parts.join("\n\n");
  }

  async profile(table, column) {
    const info = this.schemaCache.find((x) => x.name === table);
    if (!info || !info.columns.some((c) => c.name === column)) throw new Error(`Unknown column ${table}.${column}.`);
    const q = `"${table}"."${column}"`;
    const [total, nulls, distinct, lo, hi] = (await this.sql.exec(`SELECT COUNT(*), SUM(${q} IS NULL), COUNT(DISTINCT ${q}), MIN(${q}), MAX(${q}) FROM "${table}"`)).rows[0];
    const top = (await this.sql.exec(`SELECT ${q}, COUNT(*) c FROM "${table}" GROUP BY 1 ORDER BY c DESC LIMIT 12`)).rows;
    const r = (v) => (typeof v === "string" ? `'${v}'` : String(v));
    return `${table}.${column}: ${total} rows, ${nulls || 0} NULL, ${distinct} distinct, min=${r(lo)}, max=${r(hi)}\n` +
      `Most frequent values: ${top.map(([v, c]) => `${r(v)} (${c})`).join(", ")}`;
  }

  async searchValues(term) {
    const hits = [];
    for (const t of this.schemaCache) for (const c of t.columns) {
      if (!/CHAR|TEXT/i.test(c.type)) continue;
      const rows = (await this.sql.exec(`SELECT DISTINCT "${c.name}" FROM "${t.name}" WHERE "${c.name}" LIKE ? COLLATE NOCASE LIMIT 5`, [`%${term}%`])).rows;
      if (rows.length) hits.push(`${t.name}.${c.name}: ${rows.map((r) => `'${r[0]}'`).join(", ")}`);
    }
    return hits.length ? hits.join("\n") : `No text column contains '${term}'.`;
  }

  glossary(term) {
    const t = term.trim().toLowerCase();
    const g = this.config.glossary;
    for (const [name, e] of Object.entries(g))
      if (t === name || (e.aliases || []).map((a) => a.toLowerCase()).includes(t)) return JSON.stringify({ term: name, ...e }, null, 1);
    const near = Object.entries(g).filter(([n, e]) => n.includes(t) || (e.aliases || []).some((a) => a.includes(t))).map(([n]) => n);
    return `'${term}' is not defined in the glossary.` + (near.length ? ` Related terms: ${near.join(", ")}.` : " Treat it as potentially ambiguous.");
  }

  async validate(sql) {
    const g = guard(sql);
    if (!g.ok) return { valid: false, errors: g.errors, warnings: g.warnings };
    try {
      const plan = await this.sql.exec(`EXPLAIN QUERY PLAN ${sql.trim().replace(/;\s*$/, "")}`);
      const steps = plan.rows.map((r) => r[r.length - 1]);
      const scans = steps.filter((s) => s.startsWith("SCAN ") && !s.includes("USING"));
      return { valid: true, errors: [], warnings: [...g.warnings, ...(scans.length ? [`Full table scan(s): ${scans.join("; ")}`] : [])], plan: steps };
    } catch (e) { return { valid: false, errors: [e.message], warnings: g.warnings }; }
  }

  async run(sql, limit) {
    const g = guard(sql);
    if (!g.ok) throw new Error(g.errors.join(" "));
    return this.sql.exec(sql.trim().replace(/;\s*$/, ""), null, limit);
  }

  async execTool(name, args, ctx, emit) {
    try {
      switch (name) {
        case "describe_tables": return [await this.describe(args.tables), false];
        case "profile_column": return [await this.profile(args.table, args.column), false];
        case "search_values": return [await this.searchValues(args.term), false];
        case "lookup_glossary": return [this.glossary(args.term), false];
        case "validate_sql": return [JSON.stringify(await this.validate(args.sql), null, 1), false];
        case "run_query": {
          const res = await this.run(args.sql, 50);
          ctx.verified.add(norm(args.sql));
          emit({ type: "query", sql: args.sql, columns: res.columns, rows: res.rows.slice(0, 10),
                 row_count: res.rows.length, truncated: res.truncated, elapsed_ms: res.elapsed_ms });
          return [`${asTable(res, 50)}\n(${res.elapsed_ms.toFixed(1)} ms)${res.rows.length ? "" : "\nNOTE: zero rows. Check filters/values (profile_column, search_values)."}`, false];
        }
        case "ask_user": {
          const id = uid();
          const answer = await new Promise((resolve) => {
            this.pending.set(id, resolve);
            emit({ type: "clarify", id, question: args.question, ambiguity: args.ambiguity, why: args.why_it_matters, options: args.options });
          });
          const chosen = args.options.find((o) => o.label.toLowerCase() === String(answer.choice).trim().toLowerCase());
          const resolution = chosen ? chosen.interpretation : answer.choice;
          ctx.clarifications.push({ ambiguity: args.ambiguity, question: args.question, answer: resolution });
          if (answer.remember) this.savePref(args.ambiguity, resolution);
          return [`User answered: ${resolution}${answer.remember ? " (saved as a standing preference)" : ""}. Re-check the request for any remaining ambiguity before writing SQL.`, false];
        }
        case "submit_answer": {
          if (!ctx.verified.has(norm(args.sql))) return ["Rejected: run this exact SQL with run_query first and check the result is sensible, then submit.", true];
          ctx.final = { ...args, clarifications: ctx.clarifications };
          return ["Submitted.", false];
        }
        default: return [`Unknown tool '${name}'.`, true];
      }
    } catch (e) {
      return [`SQL error: ${e.message}`, true];
    }
  }

  answer(id, choice, remember) {
    const r = this.pending.get(id);
    if (r) { this.pending.delete(id); r({ choice, remember }); }
  }

  appendUser(blocks) {
    const last = this.messages[this.messages.length - 1];
    if (last && last.role === "user") last.content.push(...blocks);
    else this.messages.push({ role: "user", content: [...blocks] });
  }

  async ask(question, emit) {
    const client = await this.ensureClient();
    const prefs = Object.entries(this.prefs).map(([k, v]) => `- ${k}: ${v}`).join("\n") || "(none yet)";
    const today = new Date(this.config.data_as_of + "T12:00:00");
    const weekday = today.toLocaleDateString("en-US", { weekday: "long" });
    this.appendUser([{ type: "text", text:
      `Today is ${this.config.data_as_of} (${weekday}).\nSaved preferences from earlier clarifications (apply them, do not re-ask):\n${prefs}\n\nRequest: ${question}` }]);
    const system = [
      { type: "text", text: this.config.system_prompt },
      { type: "text", text: `Database: SQLite (read-only).\nTables:\n${this.overview()}\n\nGlossary terms available: ${Object.keys(this.config.glossary).sort().join(", ")}` },
    ];
    const tools = this.config.tools.map((t) => ({ ...t, strict: true }));
    const ctx = { verified: new Set(), clarifications: [], final: null };
    const usage = { input_tokens: 0, output_tokens: 0, cache_read_input_tokens: 0 };

    for (let step = 1; step <= this.config.max_steps; step++) {
      const response = await client.beta.messages.create({
        model: this.config.model, max_tokens: 16000, system, tools, messages: this.messages,
        thinking: { type: "adaptive" }, output_config: { effort: this.config.effort },
        cache_control: { type: "ephemeral" }, betas: ["server-side-fallback-2026-07-01"], fallbacks: "default",
      });
      for (const k in usage) usage[k] += response.usage?.[k] || 0;
      this.messages.push({ role: "assistant", content: response.content });
      if (response.stop_reason === "refusal") return emit({ type: "error", message: "The model declined this request.", steps: step });
      if (response.stop_reason === "max_tokens") return emit({ type: "error", message: "Response hit max_tokens.", steps: step });
      for (const b of response.content) if (b.type === "text" && b.text.trim()) emit({ type: "note", text: b.text });
      const calls = response.content.filter((b) => b.type === "tool_use");
      if (!calls.length) { this.appendUser([{ type: "text", text: "Continue: either ask_user about a material ambiguity or finish with submit_answer." }]); continue; }
      const results = [];
      for (const call of calls) {
        emit({ type: "tool", name: call.name, input: call.input });
        const [content, isError] = await this.execTool(call.name, call.input, ctx, emit);
        results.push({ type: "tool_result", tool_use_id: call.id, content, ...(isError ? { is_error: true } : {}) });
      }
      this.appendUser(results);
      if (ctx.final) {
        const answer = { ...ctx.final };
        try {
          const res = await this.run(answer.sql, 500);
          Object.assign(answer, { columns: res.columns, rows: res.rows, row_count: res.rows.length, truncated: res.truncated, elapsed_ms: res.elapsed_ms });
        } catch (e) { answer.result_error = e.message; }
        return emit({ type: "final", answer, steps: step, usage });
      }
    }
    emit({ type: "error", message: `No answer within ${this.config.max_steps} steps.`, steps: this.config.max_steps });
  }
}

/* ----------------------------------------------------------- local engine */
export class LocalEngine {
  constructor(base) { this.kind = "local"; this.base = base.replace(/\/$/, ""); this.session = uid(); }
  async init() { this._info = await this.info(); }
  async info() {
    const r = await fetch(`${this.base}/api/info`);
    if (!r.ok) throw new Error(`Local agent answered ${r.status}`);
    return r.json();
  }
  hasKey() { return true; }
  async post(path, body) {
    return fetch(`${this.base}${path}`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  }
  answer(id, choice, remember) { this.post("/api/answer", { id, choice, remember }); }
  reset() { this.post("/api/reset", { session: this.session }); }
  forget() { return this.post("/api/forget", {}); }
  async ask(question, emit) {
    const r = await this.post("/api/ask", { question, session: this.session });
    if (!r.ok) throw new Error(`Local agent answered ${r.status}`);
    const reader = r.body.getReader();
    const dec = new TextDecoder();
    let buf = "";
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buf += dec.decode(value, { stream: true });
      let i;
      while ((i = buf.indexOf("\n")) >= 0) {
        const line = buf.slice(0, i).trim();
        buf = buf.slice(i + 1);
        if (line) emit(JSON.parse(line));
      }
    }
  }
}
