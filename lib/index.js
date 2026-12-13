import z from "@deepseek-ai/schemastery";
import { defineTool } from "@deepseek-ai/dsh-tools";
import { spawn, spawnSync } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { createPlaywrightTool } from "./playwright-browser.js";
import { createPlaywrightSessions } from "./playwright-session.js";

const here = path.dirname(fileURLToPath(import.meta.url));
const PY_DIR = path.join(here, "..", "py");

export const name = "dsh-python-tools";
export const inject = ["tools"];

export const Config = z.object({
  pythonPath: z.string().default("python").description("Python executable (name on PATH or absolute path)."),
  playwrightChannel: z.string().default("auto").description("Browser channel for Playwright: auto, chromium, msedge, or chrome."),
  httpTimeoutSec: z.number().default(30).description("Default HTTP request timeout, seconds."),
  httpMaxBodyBytes: z.number().default(1048576).description("Max response body bytes returned to the model (the rest is truncated)."),
  testTimeoutSec: z.number().default(600).description("Default test command timeout, seconds."),
  ciGitHubTokenEnv: z.string().default("GITHUB_TOKEN").description("Environment variable holding the GitHub read-only API token."),
  ciGitLabTokenEnv: z.string().default("GITLAB_TOKEN").description("Environment variable holding the GitLab read-only API token."),
  ciGitLabBaseUrl: z.string().default("https://gitlab.com/api/v4").description("GitLab API root."),
  ffprobePath: z.string().default("ffprobe").description("ffprobe executable for local video metadata."),
  ytDlpPath: z.string().default("yt-dlp").description("yt-dlp executable for public YouTube metadata."),
  allowProcessKill: z.boolean().default(true).description("Allow the process_kill tool."),
  gitPath: z.string().default("git").description("Git executable (name on PATH or absolute path)."),
  allowGitWrite: z.boolean().default(true).description("Allow git_commit and git_branch create/switch. Read-only git tools stay available."),
  allowDbWrites: z.boolean().default(false).description("Allow db_query with read_only=false (INSERT/UPDATE/DELETE/DDL). Off by default."),
});

function resolveConfig(c = {}) {
  const num = (v, d) => (typeof v === "number" && Number.isFinite(v) && v > 0 ? v : d);
  return {
    pythonPath: typeof c.pythonPath === "string" && c.pythonPath.trim() ? c.pythonPath.trim() : "python",
    playwrightChannel: typeof c.playwrightChannel === "string" && c.playwrightChannel.trim() ? c.playwrightChannel.trim() : "auto",
    httpTimeoutSec: num(c.httpTimeoutSec, 30),
    httpMaxBodyBytes: num(c.httpMaxBodyBytes, 1048576),
    testTimeoutSec: num(c.testTimeoutSec, 600),
    ciGitHubTokenEnv: typeof c.ciGitHubTokenEnv === "string" && c.ciGitHubTokenEnv.trim() ? c.ciGitHubTokenEnv.trim() : "GITHUB_TOKEN",
    ciGitLabTokenEnv: typeof c.ciGitLabTokenEnv === "string" && c.ciGitLabTokenEnv.trim() ? c.ciGitLabTokenEnv.trim() : "GITLAB_TOKEN",
    ciGitLabBaseUrl: typeof c.ciGitLabBaseUrl === "string" && c.ciGitLabBaseUrl.trim() ? c.ciGitLabBaseUrl.trim() : "https://gitlab.com/api/v4",
    ffprobePath: typeof c.ffprobePath === "string" && c.ffprobePath.trim() ? c.ffprobePath.trim() : "ffprobe",
    ytDlpPath: typeof c.ytDlpPath === "string" && c.ytDlpPath.trim() ? c.ytDlpPath.trim() : "yt-dlp",
    allowProcessKill: c.allowProcessKill !== false,
    gitPath: typeof c.gitPath === "string" && c.gitPath.trim() ? c.gitPath.trim() : "git",
    allowGitWrite: c.allowGitWrite !== false,
    allowDbWrites: c.allowDbWrites === true,
  };
}

function killTree(pid) {
  try {
    if (process.platform === "win32") spawnSync("taskkill", ["/pid", String(pid), "/T", "/F"], { windowsHide: true });
    else process.kill(pid, "SIGKILL");
  } catch {}
}

/** Run a Python helper: JSON request on stdin, one JSON object on stdout. */
function runPython(cfg, script, request, signal, hardTimeoutMs) {
  return new Promise((resolve) => {
    if (signal?.aborted) return resolve({ ok: false, cancelled: true, error: "cancelled before start" });
    let proc;
    try {
      proc = spawn(cfg.pythonPath, ["-X", "utf8", path.join(PY_DIR, script)], {
        stdio: ["pipe", "pipe", "pipe"],
        windowsHide: true,
        env: { ...process.env, PYTHONIOENCODING: "utf-8", PYTHONUTF8: "1" },
      });
    } catch (e) {
      return resolve({ ok: false, error: "cannot start python: " + (e?.message ?? e) });
    }
    let out = "", err = "", done = false, cancelled = false, timedOut = false;
    const finish = (value) => {
      if (done) return;
      done = true;
      clearTimeout(timer);
      signal?.removeEventListener("abort", onAbort);
      resolve(value);
    };
    const onAbort = () => { cancelled = true; if (proc.pid) killTree(proc.pid); };
    const timer = hardTimeoutMs ? setTimeout(() => { timedOut = true; if (proc.pid) killTree(proc.pid); }, hardTimeoutMs) : undefined;
    signal?.addEventListener("abort", onAbort, { once: true });
    proc.stdout.setEncoding("utf8"); proc.stderr.setEncoding("utf8");
    proc.stdout.on("data", (d) => { out += d; });
    proc.stderr.on("data", (d) => { if (err.length < 8000) err += d; });
    proc.on("error", (e) => finish({ ok: false, error: "cannot start python (" + cfg.pythonPath + "): " + e.message }));
    proc.on("close", (code) => {
      if (cancelled) return finish({ ok: false, cancelled: true, error: "cancelled" });
      if (timedOut) return finish({ ok: false, error: "helper exceeded hard timeout" });
      const line = out.trim().split(/\r?\n/).filter(Boolean).pop();
      if (!line) return finish({ ok: false, error: "python helper produced no output (exit " + code + "): " + err.trim().slice(-1500) });
      try { finish(JSON.parse(line)); }
      catch { finish({ ok: false, error: "python helper returned invalid JSON: " + line.slice(0, 300) + (err ? " | stderr: " + err.trim().slice(-500) : "") }); }
    });
    proc.stdin.on("error", () => {});
    proc.stdin.end(JSON.stringify(request));
  });
}

const text = (fn) => (_args, value) => [{ type: "text", text: fn(value) }];
const clip = (s, n = 60000) => (s.length > n ? s.slice(0, n) + "\n...[clipped " + (s.length - n) + " chars]" : s);
const json = (v) => clip(JSON.stringify(v, null, 2));
const failText = (v) => "ERROR: " + (v.error ?? "unknown error");
const baseOutput = (render) => ({
  schema: { type: "object", additionalProperties: true, properties: { ok: { type: "boolean", required: true, description: "False when the operation failed; see error." } } },
  render: text((v) => (v.ok === false ? failText(v) : render(v))),
});

function registerTools(ctx, cfg) {
  const reg = (def) => ctx.tools.register(defineTool(def));

  reg({
    name: "http_request",
    description: "Make an HTTP/HTTPS request (GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS) and return status, headers and body. Supports query params, JSON or raw bodies, custom headers, bearer token, redirects control, and saving the response to a file (save_to) for downloads. 4xx/5xx responses are returned normally (ok=false only for network-level failures).",
    parameters: {
      url: { type: "string", required: true, description: "Absolute http(s) URL." },
      method: { type: "string", enum: ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"], description: "HTTP method. Default GET." },
      headers: { type: "object", additionalProperties: true, description: "Request headers as {name: value}." },
      query: { type: "object", additionalProperties: true, description: "Query parameters appended to the URL as {name: value}." },
      json_body: { type: "object", additionalProperties: true, description: "JSON body (sets Content-Type: application/json). Use this OR body." },
      body: { type: "string", description: "Raw string body. Use this OR json_body." },
      bearer_token: { type: "string", description: "Adds Authorization: Bearer <token>." },
      timeout_sec: { type: "number", description: "Request timeout in seconds (default from plugin config)." },
      follow_redirects: { type: "boolean", description: "Follow redirects. Default true." },
      verify_ssl: { type: "boolean", description: "Verify TLS certificates. Default true." },
      save_to: { type: "string", description: "Absolute file path; if set the body is streamed to this file instead of being returned." },
    },
    output: baseOutput((v) => {
      const lines = [v.method + " " + v.url + " -> " + v.status + " " + (v.reason ?? "") + " (" + v.elapsedMs + " ms)"];
      lines.push("headers: " + JSON.stringify(v.headers));
      if (v.savedTo) lines.push("saved " + v.bytes + " bytes to " + v.savedTo);
      else if (v.binary) lines.push("[binary body, " + v.bytes + " bytes; use save_to to download]");
      else if (v.body !== undefined) lines.push((v.truncated ? "[body truncated to " + v.bytes + " bytes]\n" : "") + v.body);
      return clip(lines.join("\n"));
    }),
    isConcurrencySafe: () => true,
    execute: async (args, exec) => {
      const timeout = typeof args.timeout_sec === "number" && args.timeout_sec > 0 ? args.timeout_sec : cfg.httpTimeoutSec;
      return runPython(cfg, "http_client.py", { ...args, timeout, maxBytes: cfg.httpMaxBodyBytes }, exec.signal, (timeout + 15) * 1000);
    },
  });

  reg({
    name: "archive_create",
    description: "Create a zip / tar / tar.gz / tar.bz2 / tar.xz archive from files and directories (directories are added recursively).",
    parameters: {
      sources: { type: "array", items: { type: "string" }, required: true, description: "Files or directories to add." },
      output: { type: "string", required: true, description: "Archive path to create." },
      format: { type: "string", enum: ["zip", "tar", "tar.gz", "tar.bz2", "tar.xz"], description: "Archive format; inferred from the output extension when omitted." },
      overwrite: { type: "boolean", description: "Overwrite the output if it exists. Default false." },
    },
    output: baseOutput((v) => json(v)),
    execute: (args, exec) => runPython(cfg, "archive_tool.py", { action: "create", ...args }, exec.signal, 30 * 60 * 1000),
  });

  reg({
    name: "archive_extract",
    description: "Extract a zip or tar archive (any compression) into a directory. Paths escaping the destination (zip-slip) are rejected.",
    parameters: {
      archive: { type: "string", required: true, description: "Archive file path." },
      destination: { type: "string", required: true, description: "Directory to extract into (created if missing)." },
      overwrite: { type: "boolean", description: "Allow overwriting existing files. Default false." },
    },
    output: baseOutput((v) => json(v)),
    execute: (args, exec) => runPython(cfg, "archive_tool.py", { action: "extract", ...args }, exec.signal, 30 * 60 * 1000),
  });

  reg({
    name: "archive_list",
    description: "List the contents of a zip or tar archive without extracting it.",
    parameters: {
      archive: { type: "string", required: true, description: "Archive file path." },
      limit: { type: "integer", description: "Max entries to return (default 500)." },
    },
    output: baseOutput((v) => json(v)),
    isConcurrencySafe: () => true,
    execute: (args, exec) => runPython(cfg, "archive_tool.py", { action: "list", ...args }, exec.signal, 5 * 60 * 1000),
  });

  reg({
    name: "system_resources",
    description: "Snapshot of system resources: CPU (usage, cores, frequency), memory/swap, disks, network totals, uptime, OS info.",
    parameters: {},
    output: baseOutput((v) => json(v)),
    isConcurrencySafe: () => true,
    execute: (_args, exec) => runPython(cfg, "sysmon.py", { action: "resources" }, exec.signal, 60 * 1000),
  });

  reg({
    name: "process_list",
    description: "List running processes with CPU%, memory and command line. Filter by name/cmdline substring and sort by cpu, memory or pid.",
    parameters: {
      pattern: { type: "string", description: "Case-insensitive substring matched against name and command line." },
      sort_by: { type: "string", enum: ["cpu", "memory", "pid", "name"], description: "Sort key. Default cpu." },
      limit: { type: "integer", description: "Max rows (default 30)." },
    },
    output: baseOutput((v) => json(v)),
    isConcurrencySafe: () => true,
    execute: (args, exec) => runPython(cfg, "sysmon.py", { action: "processes", ...args }, exec.signal, 60 * 1000),
  });

  reg({
    name: "process_info",
    description: "Detailed information about one process: status, user, start time, cpu/memory, threads, open files count, connections, parent and children.",
    parameters: { pid: { type: "integer", required: true, description: "Process ID." } },
    output: baseOutput((v) => json(v)),
    isConcurrencySafe: () => true,
    execute: (args, exec) => runPython(cfg, "sysmon.py", { action: "info", ...args }, exec.signal, 60 * 1000),
  });

  reg({
    name: "port_list",
    description: "List listening TCP/UDP ports and the process that owns each (useful to find what occupies a dev-server port).",
    parameters: { port: { type: "integer", description: "Only this port." } },
    output: baseOutput((v) => json(v)),
    isConcurrencySafe: () => true,
    execute: (args, exec) => runPython(cfg, "sysmon.py", { action: "ports", ...args }, exec.signal, 60 * 1000),
  });

  reg({
    name: "process_kill",
    description: "Terminate a process (graceful terminate, or force kill) optionally with its child tree. Refuses to kill this harness or its ancestors and PIDs 0/4.",
    parameters: {
      pid: { type: "integer", required: true, description: "Process ID." },
      force: { type: "boolean", description: "Force kill instead of graceful terminate. Default false." },
      tree: { type: "boolean", description: "Also terminate child processes. Default false." },
    },
    output: baseOutput((v) => json(v)),
    execute: async (args, exec) => {
      if (!cfg.allowProcessKill) return { ok: false, error: "process_kill is disabled by plugin config (allowProcessKill=false)." };
      return runPython(cfg, "sysmon.py", { action: "kill", ...args, protectedPids: [process.pid, process.ppid] }, exec.signal, 60 * 1000);
    },
  });

  reg({
    name: "test_run",
    description: "Run a test command in a directory with a timeout and return exit code, duration, a best-effort summary line (jest/vitest/pytest/cargo/go) and the output (head+tail clipped). When command is omitted it is auto-detected: npm test (package.json), python -m pytest, cargo test, go test ./....",
    parameters: {
      command: { type: "string", description: "Shell command to run. Omit to auto-detect from the project files." },
      workdir: { type: "string", description: "Directory to run in. ALWAYS pass it: when omitted the command runs in the DSH host's own directory (the profile folder), not in your project." },
      timeout_sec: { type: "number", description: "Timeout in seconds (default from plugin config)." },
      max_output_chars: { type: "integer", description: "Max output chars returned (default 20000)." },
    },
    output: baseOutput((v) => {
      const head = "$ " + v.command + "   [cwd " + v.workdir + "]\nexit=" + v.exitCode + (v.timedOut ? " (TIMED OUT)" : "") + " passed=" + v.passed + " in " + v.durationMs + " ms" + (v.summary ? "\nsummary: " + v.summary : "");
      return clip(head + "\n--- output" + (v.outputClipped ? " (clipped)" : "") + " ---\n" + v.output);
    }),
    execute: async (args, exec) => {
      const timeout = typeof args.timeout_sec === "number" && args.timeout_sec > 0 ? args.timeout_sec : cfg.testTimeoutSec;
      return runPython(cfg, "test_runner.py", { ...args, timeout, cwd: process.cwd() }, exec.signal, (timeout + 30) * 1000);
    },
  });
}


function registerMoreTools(ctx, cfg) {
  const reg = (def) => ctx.tools.register(defineTool(def));
  const py = (script, req, exec, ms) => runPython(cfg, script, req, exec.signal, ms);
  const plain = baseOutput((v) => json(v));

  // ---------------------------------------------------------------- git
  const REPO = { type: "string", required: true, description: "Absolute path of the repository (or any folder inside it)." };
  const PATHS = { type: "array", items: { type: "string" }, description: "Limit to these paths (relative to the repo)." };
  const git = (action, req, exec) => py("git_tool.py", { action, git: cfg.gitPath, ...req }, exec, 5 * 60 * 1000);

  reg({
    name: "git_status",
    description: "Git working-tree status as structured data: branch, upstream, ahead/behind, staged, unstaged, untracked and conflicted files.",
    parameters: { repo: REPO, untracked_all: { type: "boolean", description: "List every untracked file instead of collapsing untracked folders." } },
    output: plain,
    isConcurrencySafe: () => true,
    execute: (a, exec) => git("status", a, exec),
  });

  reg({
    name: "git_diff",
    description: "Git diff with per-file line counts and the patch text (clipped). Defaults to unstaged changes; use staged=true for the index, or ref for a commit/range such as HEAD~1 or main..feature.",
    parameters: {
      repo: REPO,
      staged: { type: "boolean", description: "Diff the index against HEAD." },
      ref: { type: "string", description: "Commit or range, e.g. HEAD~1, abc123, main..feature." },
      paths: PATHS,
      context_lines: { type: "integer", description: "Context lines around changes (default 3)." },
      stat_only: { type: "boolean", description: "Return only per-file counts, no patch." },
      max_chars: { type: "integer", description: "Max patch characters (default 40000)." },
    },
    output: baseOutput((v) => {
      const head = v.fileCount + " file(s), +" + v.added + " -" + v.deleted + "\n" + v.files.map((f) => "  " + f.path + (f.binary ? " (binary)" : " +" + f.added + " -" + f.deleted)).join("\n");
      return clip(v.patch === undefined ? head : head + "\n\n" + (v.patchClipped ? "[patch clipped]\n" : "") + v.patch);
    }),
    isConcurrencySafe: () => true,
    execute: (a, exec) => git("diff", a, exec),
  });

  reg({
    name: "git_log",
    description: "Git commit history: hash, author, date, parents and subject. Filter by ref, path, author, date and message text.",
    parameters: {
      repo: REPO,
      max_count: { type: "integer", description: "Number of commits (default 20, max 200)." },
      ref: { type: "string", description: "Branch, tag or commit to start from (default HEAD)." },
      paths: PATHS,
      author: { type: "string", description: "Only commits whose author matches this pattern." },
      since: { type: "string", description: "Only commits after this date, e.g. 2026-01-01 or 2.weeks." },
      grep: { type: "string", description: "Only commits whose message matches (case-insensitive)." },
    },
    output: plain,
    isConcurrencySafe: () => true,
    execute: (a, exec) => git("log", a, exec),
  });

  reg({
    name: "git_branch",
    description: "List branches, or create / switch a local branch. Never deletes or force-moves branches.",
    parameters: {
      repo: REPO,
      operation: { type: "string", enum: ["list", "create", "switch"], description: "Default list." },
      name: { type: "string", description: "Branch name for create or switch." },
      start_point: { type: "string", description: "For create: commit or branch to start from (default HEAD)." },
      switch: { type: "boolean", description: "For create: also switch to the new branch." },
      include_remote: { type: "boolean", description: "For list: include remote-tracking branches." },
    },
    output: plain,
    execute: async (a, exec) => {
      if ((a.operation === "create" || a.operation === "switch") && !cfg.allowGitWrite) return { ok: false, error: "git writes are disabled by plugin config (allowGitWrite=false)." };
      return git("branch", a, exec);
    },
  });

  reg({
    name: "git_commit",
    description: "Create a local commit. Pass paths to stage and commit exactly those files, or all=true to commit all tracked changes; with neither, commits what is already staged. Does not push, amend or bypass anything.",
    parameters: {
      repo: REPO,
      message: { type: "string", required: true, description: "Commit message." },
      paths: { type: "array", items: { type: "string" }, description: "Files to stage and commit (new files are included)." },
      all: { type: "boolean", description: "Commit all modified/deleted tracked files (git commit -a). Not combinable with paths." },
    },
    output: plain,
    execute: async (a, exec) => {
      if (!cfg.allowGitWrite) return { ok: false, error: "git writes are disabled by plugin config (allowGitWrite=false)." };
      return git("commit", a, exec);
    },
  });

  // ---------------------------------------------------------------- database
  const DBDESC = "Absolute path of a SQLite file, or a postgresql:// or mysql:// URL. PostgreSQL needs psycopg and MySQL needs pymysql installed for the configured Python.";
  reg({
    name: "db_query",
    description: "Run one SQL statement against SQLite, PostgreSQL or MySQL and return rows. Read-only by default (the connection itself is read-only). Use ? placeholders for SQLite and %s for PostgreSQL/MySQL with params; do not paste values into the SQL.",
    parameters: {
      database: { type: "string", required: true, description: DBDESC },
      sql: { type: "string", required: true, description: "A single SQL statement." },
      params: { type: "array", items: { type: "json" }, description: "Positional parameters." },
      read_only: { type: "boolean", description: "Default true. false allows writes, but only when the plugin config has allowDbWrites=true." },
      max_rows: { type: "integer", description: "Max rows returned (default 200, max 5000)." },
      timeout_sec: { type: "number", description: "Query timeout in seconds (default 30)." },
    },
    output: baseOutput((v) => {
      if (v.columns) return clip(v.engine + ": " + v.rowCount + " row(s)" + (v.truncated ? " (more rows exist, raise max_rows)" : "") + "\n" + JSON.stringify({ columns: v.columns, rows: v.rows }));
      return v.engine + ": " + v.rowsAffected + " row(s) affected";
    }),
    execute: async (a, exec) => {
      if (a.read_only === false && !cfg.allowDbWrites) return { ok: false, error: "database writes are disabled by plugin config (allowDbWrites=false). Ask the user to enable it." };
      const timeout = typeof a.timeout_sec === "number" && a.timeout_sec > 0 ? a.timeout_sec : 30;
      return py("db_tool.py", { action: "query", ...a, timeout }, exec, (timeout + 20) * 1000);
    },
  });

  reg({
    name: "db_schema",
    description: "Describe database tables: columns with types, nullability and defaults, plus indexes and foreign keys for SQLite. Optionally filter by table.",
    parameters: {
      database: { type: "string", required: true, description: DBDESC },
      table: { type: "string", description: "Only this table." },
      schema: { type: "string", description: "PostgreSQL schema (default public)." },
      include_counts: { type: "boolean", description: "SQLite only: include row counts." },
      timeout_sec: { type: "number", description: "Timeout in seconds (default 30)." },
    },
    output: plain,
    isConcurrencySafe: () => true,
    execute: (a, exec) => {
      const timeout = typeof a.timeout_sec === "number" && a.timeout_sec > 0 ? a.timeout_sec : 30;
      return py("db_tool.py", { action: "schema", ...a, timeout }, exec, (timeout + 20) * 1000);
    },
  });

  // ---------------------------------------------------------------- .env files
  const ENVPATH = { type: "string", required: true, description: "Absolute path of the .env file." };
  reg({
    name: "env_read",
    description: "Read a .env file. Values are masked as *** by default and only their presence and length are shown; pass reveal=true only when the actual values are needed.",
    parameters: {
      path: ENVPATH,
      keys: { type: "array", items: { type: "string" }, description: "Only these variable names." },
      reveal: { type: "boolean", description: "Return real values (default false)." },
    },
    output: plain,
    isConcurrencySafe: () => true,
    execute: (a, exec) => py("env_tool.py", { action: "read", ...a }, exec, 30 * 1000),
  });

  reg({
    name: "env_write",
    description: "Set or remove variables in a .env file while preserving comments, order and line endings. Values are quoted only when needed. Results list key names only, never values.",
    parameters: {
      path: ENVPATH,
      set: { type: "object", additionalProperties: true, description: "Variables to set as {NAME: value}; existing ones are updated in place, new ones appended." },
      unset: { type: "array", items: { type: "string" }, description: "Variable names to remove." },
      create: { type: "boolean", description: "Create the file if it does not exist." },
    },
    output: plain,
    execute: (a, exec) => py("env_tool.py", { action: "write", ...a }, exec, 30 * 1000),
  });

  reg({
    name: "env_validate",
    description: "Check that required variables are present and non-empty in a .env file. Optionally take the required names from an example file (.env.example) and optionally accept values from the process environment.",
    parameters: {
      path: ENVPATH,
      required: { type: "array", items: { type: "string" }, description: "Variable names that must be set." },
      example: { type: "string", description: "Absolute path of an example file whose keys are all required." },
      include_process_env: { type: "boolean", description: "Also accept values present in the host process environment." },
    },
    output: plain,
    isConcurrencySafe: () => true,
    execute: (a, exec) => py("env_tool.py", { action: "validate", ...a }, exec, 30 * 1000),
  });

  // ---------------------------------------------------------------- code navigation
  reg({
    name: "code_symbols",
    description: "Outline of a source file: classes, functions, methods (with line numbers and signatures). Python uses the real parser; JavaScript/TypeScript use a heuristic scan that can miss unusual syntax.",
    parameters: {
      path: { type: "string", required: true, description: "Absolute path of a .py, .pyi, .js, .jsx, .mjs, .cjs, .ts, .tsx, .mts or .cts file." },
      include_variables: { type: "boolean", description: "Also list top-level variables." },
    },
    output: plain,
    isConcurrencySafe: () => true,
    execute: (a, exec) => py("code_tool.py", { action: "symbols", ...a }, exec, 60 * 1000),
  });

  reg({
    name: "code_references",
    description: "Find where an identifier is defined and used across a project. It is a whole-word text search that classifies likely definitions; it does not resolve scopes or imports, so same-named symbols are mixed together. Skips node_modules, .git, build output and virtualenvs.",
    parameters: {
      symbol: { type: "string", required: true, description: "Identifier to look for." },
      root: { type: "string", required: true, description: "Absolute path of the project folder (or a single file)." },
      extensions: { type: "array", items: { type: "string" }, description: "File extensions to scan, e.g. [\".py\"]. Default: Python, JavaScript and TypeScript." },
      max_results: { type: "integer", description: "Max matches returned (default 200, max 2000)." },
      ignore_case: { type: "boolean", description: "Case-insensitive match." },
    },
    output: plain,
    isConcurrencySafe: () => true,
    execute: (a, exec) => py("code_tool.py", { action: "references", ...a }, exec, 60 * 1000),
  });

  // ---------------------------------------------------------------- images
  const IN = { type: "string", required: true, description: "Absolute path of the source image." };
  const OUT = { type: "string", required: true, description: "Absolute path of the result; the extension (.jpg .png .webp .gif .bmp .tif .ico) selects the format." };
  const COMMON = {
    quality: { type: "integer", description: "1-100, applies to JPEG and WebP." },
    overwrite: { type: "boolean", description: "Allow replacing an existing output file (default false)." },
  };
  reg({
    name: "image_info",
    description: "Image metadata: format, size, color mode, transparency, DPI, animation frames, file size and basic EXIF tags.",
    parameters: { path: { type: "string", required: true, description: "Absolute path of the image." } },
    output: plain,
    isConcurrencySafe: () => true,
    execute: (a, exec) => py("image_tool.py", { action: "info", ...a }, exec, 120 * 1000),
  });
  reg({
    name: "image_resize",
    description: "Resize an image to a new file, keeping the original. Give width and/or height (aspect ratio is kept unless fit=exact) or scale. EXIF rotation is applied. Animated images: only the first frame is kept.",
    parameters: {
      input: IN, output: OUT,
      width: { type: "integer", description: "Target width in pixels." },
      height: { type: "integer", description: "Target height in pixels." },
      scale: { type: "number", description: "Scale factor, e.g. 0.5. Not combinable with width/height." },
      fit: { type: "string", enum: ["contain", "exact"], description: "With both width and height: contain fits inside the box keeping ratio (default); exact stretches." },
      ...COMMON,
    },
    output: plain,
    execute: (a, exec) => py("image_tool.py", { action: "resize", ...a }, exec, 120 * 1000),
  });
  reg({
    name: "image_convert",
    description: "Convert an image to another format (chosen by the output extension). Transparency is flattened onto white when converting to JPEG.",
    parameters: { input: IN, output: OUT, ...COMMON },
    output: plain,
    execute: (a, exec) => py("image_tool.py", { action: "convert", ...a }, exec, 120 * 1000),
  });
  reg({
    name: "image_crop",
    description: "Crop a rectangle out of an image into a new file. Coordinates are in pixels from the top-left corner of the EXIF-rotated image.",
    parameters: {
      input: IN, output: OUT,
      left: { type: "integer", required: true, description: "Left edge, pixels." },
      top: { type: "integer", required: true, description: "Top edge, pixels." },
      width: { type: "integer", required: true, description: "Crop width, pixels." },
      height: { type: "integer", required: true, description: "Crop height, pixels." },
      ...COMMON,
    },
    output: plain,
    execute: (a, exec) => py("image_tool.py", { action: "crop", ...a }, exec, 120 * 1000),
  });

  reg({
    name: "test_coverage",
    description: "Run a coverage command with timeout and return parsed coverage summary when a JSON/XML report is available plus command output. Does not install a coverage tool.",
    parameters: {
      command: { type: "string", description: "Coverage command to run, e.g. pytest --cov --cov-report=json or npm run coverage." },
      workdir: { type: "string", required: true, description: "Absolute project directory to run in." },
      coverage_file: { type: "string", description: "Optional absolute or project-relative JSON/XML report path to parse." },
      timeout_sec: { type: "number", description: "Timeout in seconds (default 600)." },
      max_output_chars: { type: "integer", description: "Max output chars returned (default 20000)." },
    },
    output: plain,
    execute: (a, exec) => {
      const timeout = typeof a.timeout_sec === "number" && a.timeout_sec > 0 ? a.timeout_sec : cfg.testTimeoutSec;
      return py("test_coverage.py", { action: "run", ...a, timeout_sec: timeout }, exec, (timeout + 30) * 1000);
    },
  });

  reg({
    name: "dependency_audit",
    description: "Run dependency vulnerability auditing without modifying the project. Auto-detects npm, pip or cargo; or accept an explicit command. No fixes are applied.",
    parameters: {
      workdir: { type: "string", required: true, description: "Absolute project directory to audit." },
      ecosystem: { type: "string", enum: ["auto", "npm", "pip", "cargo"], description: "Ecosystem (default auto). pip requires pip-audit; cargo requires cargo-audit." },
      timeout_sec: { type: "number", description: "Timeout in seconds (default 300)." },
      max_output_chars: { type: "integer", description: "Max output chars returned (default 20000)." },
    },
    output: plain,
    execute: (a, exec) => {
      const timeout = typeof a.timeout_sec === "number" && a.timeout_sec > 0 ? a.timeout_sec : 300;
      return py("dependency_audit.py", { action: "audit", ...a, timeout_sec: timeout }, exec, (timeout + 30) * 1000);
    },
  });

  reg({
    name: "ci_status",
    description: "Read CI pipeline status from GitHub Actions or GitLab. Uses optional token parameter or GITHUB_TOKEN/GITLAB_TOKEN environment variable. Read-only: does not dispatch or modify workflows.",
    parameters: {
      provider: { type: "string", required: true, enum: ["github", "gitlab"], description: "CI provider." },
      repo: { type: "string", description: "GitHub owner/repo (provider=github)." },
      project: { type: "string", description: "GitLab project path or numeric id (provider=gitlab)." },
      branch: { type: "string", description: "Filter by branch/ref." },
      page: { type: "integer", description: "Page number, default 1." },
      per_page: { type: "integer", description: "Results per page, maximum 100." },
      timeout_sec: { type: "number", description: "HTTP timeout in seconds (default 30)." },
    },
    output: plain,
    isConcurrencySafe: () => true,
    execute: (a, exec) => {
      const ciArgs = { ...a, token_env: a.provider === "github" ? cfg.ciGitHubTokenEnv : cfg.ciGitLabTokenEnv, base_url: cfg.ciGitLabBaseUrl };
      return py("ci_status.py", { action: "status", ...ciArgs }, exec, ((typeof a.timeout_sec === "number" && a.timeout_sec > 0 ? a.timeout_sec : 30) + 10) * 1000);
    },
  });

  reg({
    name: "video_info",
    description: "Read local video metadata using ffprobe, or fetch metadata for a public YouTube URL using yt-dlp (no download). ffprobe/yt-dlp are optional external dependencies.",
    parameters: {
      path: { type: "string", description: "Absolute path to a local video file (use path or url)." },
      url: { type: "string", description: "Public YouTube URL (metadata only; use instead of path)." },
      ffprobe_path: { type: "string", description: "Optional absolute ffprobe executable path." },
      yt_dlp_path: { type: "string", description: "Optional absolute yt-dlp executable path." },
      timeout_sec: { type: "number", description: "Metadata probe timeout in seconds (default 30)." },
    },
    output: plain,
    isConcurrencySafe: () => true,
    execute: (a, exec) => {
      const args = { ...a, ffprobe_path: a.ffprobe_path || cfg.ffprobePath, yt_dlp_path: a.yt_dlp_path || cfg.ytDlpPath };
      return py("video_info.py", { action: "info", ...args }, exec, ((typeof a.timeout_sec === "number" && a.timeout_sec > 0 ? a.timeout_sec : 30) + 10) * 1000);
    },
  });
}

export function apply(ctx, config = {}) {
  const cfg = resolveConfig(config);
  registerTools(ctx, cfg);
  registerMoreTools(ctx, cfg);
  // Keep the existing tools available on compositions without the local process services.
  ctx.inject(["tools", "subprocess", "workingDirectory", "sandboxPolicy"], (scope) => {
    const sessions = createPlaywrightSessions();
    scope.effect(() => () => sessions.dispose(), "Playwright browser sessions");
    scope.on("session/disposed", (session) => { sessions.stop(session.id); });
    scope.on("session/event", (session, event) => {
      if (event.type === "sandbox/mode" && event.data.mode !== "danger-full-access") sessions.stop(session.id);
    });
    scope.tools.register(defineTool(createPlaywrightTool(scope, cfg, sessions)));
  });
}

export { resolveConfig };
