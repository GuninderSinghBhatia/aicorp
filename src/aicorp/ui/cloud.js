// Cloud mode (docs/cloud.md): what the page says when the server runs with AICORP_MODE=cloud.
// GET /api/health gives {mode, workers, api_key}; desktop servers say mode "desktop".

export const CLOUD_LINE = "Cloud mode: projects keep running on the workers when you close this page.";
export const KEY_LINE = "Cloud runs need an Anthropic API key (ANTHROPIC_API_KEY in .env).";
export const NO_WORKERS_LINE = "No worker is running yet, so new projects wait in the queue (docker compose up -d worker).";

export const isCloud = (health) => !!(health && health.mode === "cloud");

/** The notice lines for this server; [] outside cloud mode. */
export function cloudNotice(health) {
  if (!isCloud(health)) return [];
  const lines = [CLOUD_LINE];
  if (!health.api_key) lines.push(KEY_LINE);
  if (health.workers === 0) lines.push(NO_WORKERS_LINE);
  return lines;
}

/** A fresh idempotency key for one click on Start (the same key twice starts one run). */
export function requestId() {
  const c = globalThis.crypto;
  if (c && typeof c.randomUUID === "function") return c.randomUUID();
  return `r-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
}
