// Thin wrappers over the V4 API (route table: src/aicorp/api/__init__.py).
// Run STATE never comes from here: only the run list, the event backlog for replay,
// actions (start/approve/say/kill) and the voice config.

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
  startRun: (goal, budgetUsd) =>
    call("POST", "/api/runs", { goal, budget_usd: budgetUsd > 0 ? budgetUsd : null }),
  events: (id) => call("GET", `${run(id)}/events?after_seq=0&limit=5000`),
  approve: (id, approved, note) => call("POST", `${run(id)}/approve`, { approved, note }),
  say: (id, body) => call("POST", `${run(id)}/say`, body),
  kill: (id, reason) => call("POST", `${run(id)}/kill`, { reason }),
  voiceConfig: () => call("GET", "/api/voice/config"),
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
