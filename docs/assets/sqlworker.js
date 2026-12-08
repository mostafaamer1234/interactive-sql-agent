/* SQLite in a worker, so a runaway query can be stopped by terminating it. */
importScripts("https://cdn.jsdelivr.net/npm/sql.js@1.17.0/dist/sql-wasm.js");

let db = null;
const ready = initSqlJs({ locateFile: (f) => `https://cdn.jsdelivr.net/npm/sql.js@1.17.0/dist/${f}` });

self.onmessage = async ({ data }) => {
  const { id, op } = data;
  try {
    const SQL = await ready;
    if (op === "open") {
      db = new SQL.Database(new Uint8Array(data.bytes));
      db.exec("PRAGMA query_only = 1");
      return self.postMessage({ id, ok: true });
    }
    if (op === "exec") {
      const t0 = performance.now();
      const stmt = db.prepare(data.sql);
      try {
        if (data.params) stmt.bind(data.params);
        const columns = stmt.getColumnNames();
        const rows = [];
        const limit = data.limit ?? 500;
        let truncated = false;
        while (stmt.step()) {
          if (rows.length >= limit) { truncated = true; break; }
          rows.push(stmt.get());
        }
        self.postMessage({ id, ok: true, result: { columns, rows, truncated, elapsed_ms: performance.now() - t0 } });
      } finally {
        stmt.free();
      }
      return;
    }
    throw new Error(`unknown op ${op}`);
  } catch (e) {
    self.postMessage({ id, ok: false, error: String(e.message || e) });
  }
};
