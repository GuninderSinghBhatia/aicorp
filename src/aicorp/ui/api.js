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
  startRun: (goal, budgetUsd, template) =>
    call("POST", "/api/runs", template
      ? { goal, budget_usd: budgetUsd > 0 ? budgetUsd : null, template }
      : { goal, budget_usd: budgetUsd > 0 ? budgetUsd : null }),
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
  // Budget pause: add money ({add_usd}) or stop ({stop: true}).
  budget: (id, body) => call("POST", `${run(id)}/budget`, body),
  kill: (id, reason) => call("POST", `${run(id)}/kill`, { reason }),
  voiceConfig: () => call("GET", "/api/voice/config"),
  // Claude account (the owner's Claude Console API key; never echoed back).
  account: () => call("GET", "/api/account"),
  saveKey: (key) => call("POST", "/api/account/key", { key }),
  clearKey: () => call("DELETE", "/api/account/key", {}),
  testAccount: () => call("POST", "/api/account/test", {}),
  claudeSignIn: () => call("POST", "/api/account/claude/sign-in", {}),
  claudeSignOut: () => call("POST", "/api/account/claude/sign-out", {}),
  chatgptStart: () => call("POST", "/api/account/chatgpt/start", {}),
  chatgptSignOut: () => call("POST", "/api/account/chatgpt/sign-out", {}),
  // Claude plan (personal use): the owner's own Claude Code sign-in on this computer.
  claudePlanRefresh: () => call("POST", "/api/account/claude-plan/refresh", {}),
  claudePlanTest: () => call("POST", "/api/account/claude-plan/test", {}),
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
