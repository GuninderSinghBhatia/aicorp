// Thin wrappers over the V4 API (route table: src/aicorp/api/__init__.py).
// Run STATE never comes from here: only the run list, the event backlog for replay,
// actions (start/approve/say/kill) and the voice config.

export const EVENTS_PAGE = 5000;

export class ApiError extends Error {
  constructor(status, detail) {
    super(typeof detail === "string" ? detail : JSON.stringify(detail));
    this.status = status;
    this.detail = detail;
  }
}

async function call(method, path, body) {
  const init = { method, headers: { Accept: "application/json" } };
  if (body !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const res = await fetch(path, init);
  let data = null;
  try {
    data = await res.json();
  } catch {
    data = null;
  }
  if (!res.ok) throw new ApiError(res.status, (data && data.detail) || res.statusText);
  return data;
}

const run = (id) => `/api/runs/${encodeURIComponent(id)}`;

export const api = {
  runs: () => call("GET", "/api/runs"),
  // No budget is sent: the server applies its own default cap.
  // folder: {mode: "new"|"existing", path, init_git} or null for the default hidden folder.
  startRun: (goal, template, folder) =>
    call("POST", "/api/runs", { goal, ...(template ? { template } : {}), ...(folder ? { folder } : {}) }),
  // Where projects work on this PC (docs/local-workspace.md).
  checkFolder: (body) => call("POST", "/api/folders/check", body),
  pickFolder: (start) => call("POST", "/api/folders/pick", { start: start || "" }),
  folderPrefs: () => call("GET", "/api/folders/prefs"),
  // prefs: {default_parent, delete_policy: "approval"|"allow", dry_run_first}
  setFolderPrefs: (prefs) => call("PUT", "/api/folders/prefs", prefs),
  runFiles: (id) => call("GET", `${run(id)}/files`),
  openFolder: (id, app, target = false) => call("POST", `${run(id)}/folder/open`, { app, target }),
  handBack: (id) => call("POST", `${run(id)}/handback`, {}),
  // Deletes wait for the owner; a dry run writes only on apply.
  decideDeletes: (id, paths, approve) => call("POST", `${run(id)}/deletes`, { paths, approve }),
  planned: (id) => call("GET", `${run(id)}/planned`),
  fileDiff: (id, path) => call("GET", `${run(id)}/files/diff?path=${encodeURIComponent(path)}`),
  applyWork: (id) => call("POST", `${run(id)}/apply`, {}),
  // Files attached to a new project: bytes as base64 (every write is JSON).
  uploadAttachment: (name, data_b64) => call("POST", "/api/attachments", { name, data_b64 }),
  removeAttachment: (id) => call("DELETE", `/api/attachments/${encodeURIComponent(id)}`, {}),

  // Work modes: body from workmode.startBody (goal, template, mode, style).
  start: (body) => call("POST", "/api/runs", body),
  // Answer "version ready" (continue / stop) or "tasks done" (add / finish).
  review: (id, action, { note = "", text = "" } = {}) =>
    call("POST", `${run(id)}/review`, { action, note, text }),
  addTasks: (id, text) => call("POST", `${run(id)}/tasks`, { text }),
  tasks: (id) => call("GET", `${run(id)}/tasks`),
  factory: (id) => call("GET", `${run(id)}/factory`),
  // V6: company library (template library + handbook lessons).
  templates: () => call("GET", "/api/templates"),
  handbook: () => call("GET", "/api/handbook"),
  // Every event of the run, paged by after_seq (a long real run has more than one page).
  events: async (id) => {
    const all = [];
    for (let after = 0; ; ) {
      const page = await call("GET", `${run(id)}/events?after_seq=${after}&limit=${EVENTS_PAGE}`);
      all.push(...page);
      if (page.length < EVENTS_PAGE) return all;
      after = page[page.length - 1].seq;
    }
  },
  approve: (id, approved, note) => call("POST", `${run(id)}/approve`, { approved, note }),
  say: (id, body) => call("POST", `${run(id)}/say`, body),
  kill: (id, reason) => call("POST", `${run(id)}/kill`, { reason }),
  // Continue a run the app or server stopped mid-way (RunSummary.interrupted).
  resume: (id) => call("POST", `${run(id)}/resume`, {}),
  // Desktop app only: open the run's project folder in Explorer.
  openFolder: (id) => call("POST", `${run(id)}/open-folder`, {}),
  health: () => call("GET", "/api/health"),
  voiceConfig: () => call("GET", "/api/voice/config"),
  // Listening in and personas (docs/agent-voice-and-meetings.md).
  meetingSettings: () => call("GET", "/api/meetings/settings"),
  rooms: (id) => call("GET", `${run(id)}/rooms`),
  savePersona: (id, agentId, persona) =>
    call("PUT", `${run(id)}/agents/${encodeURIComponent(agentId)}/persona`, persona),
  // Connections: Claude plan, ChatGPT and the model for each seat.
  account: () => call("GET", "/api/account"),
  chatgptStart: () => call("POST", "/api/account/chatgpt/start", {}),
  chatgptSignOut: () => call("POST", "/api/account/chatgpt/sign-out", {}),
  // Claude plan (personal use): the owner's own Claude Code sign-in on this computer.
  claudePlanRefresh: () => call("POST", "/api/account/claude-plan/refresh", {}),
  claudePlanTest: () => call("POST", "/api/account/claude-plan/test", {}),
  // Codex (builders on the ChatGPT plan): the owner's own `codex login` on this computer.
  codexRefresh: () => call("POST", "/api/account/codex/refresh", {}),
  // OpenAI API key (never echoed back; only its last four characters are shown).
  saveOpenaiKey: (key) => call("POST", "/api/account/openai/key", { key }),
  clearOpenaiKey: () => call("DELETE", "/api/account/openai/key", {}),
  // GitHub backup: every project in a private repo of the owner's (token never echoed).
  github: () => call("GET", "/api/account/github"),
  saveGithub: (fields) => call("POST", "/api/account/github", fields),
  clearGithub: () => call("DELETE", "/api/account/github", {}),
  githubConnect: () => call("POST", "/api/account/github/connect", {}),
  testGithub: () => call("POST", "/api/account/github/test", {}),
  backupRun: (id) => call("POST", `${run(id)}/backup`, {}),
  backupAll: () => call("POST", "/api/backup/all", {}),
  // The owner talks to the CEO of a working run (a memo the CEO reads on its next turn).
  message: (id, text) => call("POST", `${run(id)}/message`, { text }),
  metrics: () => call("GET", "/api/metrics"),
  runMetrics: (id) => call("GET", `${run(id)}/metrics`),
  // Traces (docs/observability.md): one run = one trace, folded from its event log.
  trace: (id) => call("GET", `/api/traces/${encodeURIComponent(id)}`),
  agentActivity: (id, agent) =>
    call("GET", `/api/traces/${encodeURIComponent(id)}/agents/${encodeURIComponent(agent)}/activity`),
  saveModels: (roleModels, roleEffort) =>
    call("PUT", "/api/account/models", { role_models: roleModels, role_effort: roleEffort }),
};

/** Text for an error toast. */
export function errorText(err) {
  if (err instanceof ApiError) {
    if (err.status === 409) return `Not now: ${err.message}`;
    if (err.status === 404) return "That run no longer exists.";
    if (err.status === 422) return `The server rejected the input: ${err.message}`;
    return `Server error ${err.status}: ${err.message}`;
  }
  return "Could not reach the server. Check that `aicorp serve` is running.";
}
