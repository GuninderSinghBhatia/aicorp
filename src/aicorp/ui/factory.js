// Software factory panel (docs/software-factory.md): the task board of a factory run from
// GET /api/runs/{id}/factory: one column per status, a card per task (assignee, attempts,
// blocked reason, review chips, PR link, cost) and a header with the worker pool. Pure
// helpers plus one render function; the data is event-derived, so a finished run renders
// the same way in replay.

export const FACTORY_COLUMNS = [
  ["todo", "To do"],
  ["assigned", "Building"],
  ["testing", "Testing"],
  ["reviewing", "Review"],
  ["merging", "Merging"],
  ["passed", "Done"],
  ["failed", "Failed"],
];

const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
const esc = (s) => String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ESC[c]);
const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : 0);
const money = (v) => `$${num(v).toFixed(2)}`;
const plural = (n, word) => `${n} ${word}${n === 1 ? "" : "s"}`;
const LEVEL = { ceo: "escalated to the CEO", owner: "escalated to you" };

/** {todo: [...], assigned: [...], ...}; an unknown status counts as todo. */
export function columns(tasks) {
  const cols = Object.fromEntries(FACTORY_COLUMNS.map(([k]) => [k, []]));
  for (const t of Array.isArray(tasks) ? tasks : []) (cols[t && t.status] || cols.todo).push(t);
  return cols;
}

/** What a card shows, as plain strings (render escapes them). */
export function cardText(t) {
  const lines = [];
  if (t.blocked) lines.push(String(t.blocked));
  for (const level of Array.isArray(t.escalations) ? t.escalations : []) {
    if (LEVEL[level]) lines.push(LEVEL[level]);
  }
  if (t.merge_requested) lines.push("waiting for your merge approval");
  return {
    title: `${t.id} · ${t.title}`,
    who: t.assignee_name || "",
    attempts: num(t.attempts) ? `${num(t.attempts)}/${num(t.max_attempts) || 3}` : "",
    reviews: (Array.isArray(t.reviews) ? t.reviews : []).map((r) => `${r.approved ? "✔" : "✖"} ${r.specialty}`),
    pr: t.pr_number ? `PR #${t.pr_number}` : "",
    prUrl: t.pr_url && /^https:\/\//.test(t.pr_url) ? t.pr_url : "",
    cost: num(t.cost_usd) ? money(t.cost_usd) : "",
    lines,
  };
}

/** The header line: pool, merged, retries, rejected reviews, escalations, cost. */
export function headerText(data) {
  const pool = (data && data.pool) || {};
  const tot = (data && data.totals) || {};
  const parts = [`Workers ${num(pool.busy)}/${num(pool.max)}`, `${num(tot.passed)} merged`];
  if (num(tot.failed)) parts.push(`${num(tot.failed)} failed`);
  parts.push(plural(num(tot.retries), "retry").replace("retrys", "retries"));
  if (num(tot.reviews_rejected)) parts.push(`${plural(num(tot.reviews_rejected), "review")} rejected`);
  if (num(tot.escalations)) parts.push(plural(num(tot.escalations), "escalation"));
  parts.push(money(tot.cost_usd));
  return parts.join(" · ");
}

/** Render the panel into `el` (a DOM element with innerHTML). */
export function renderFactory(el, data) {
  const tasks = (data && Array.isArray(data.tasks)) ? data.tasks : [];
  if (!tasks.length) {
    el.innerHTML = `<p class="empty">No tasks yet. The factory puts the CEO's task graph on the board once you approve the team.</p>`;
    return;
  }
  const cols = columns(tasks);
  const card = (t) => {
    const c = cardText(t);
    const tip = [t.title, ...(Array.isArray(t.failures) ? t.failures.map((f) => `Failed: ${f}`) : [])].join("\n");
    return `<li><div class="tk-card fx-card" data-task="${esc(t.id)}" title="${esc(tip)}">
      <span class="tk-title">${esc(c.title)}</span>
      ${c.who ? `<span class="tk-who">${esc(c.who)}</span>` : ""}
      ${c.attempts ? `<span class="tk-fail">attempt ${esc(c.attempts)}</span>` : ""}
      ${c.lines.map((l) => `<span class="fx-line">${esc(l)}</span>`).join("")}
      ${c.reviews.length ? `<span class="fx-reviews">${c.reviews.map((r) => `<span class="fx-chip" data-ok="${r.startsWith("✔")}">${esc(r)}</span>`).join("")}</span>` : ""}
      ${c.pr ? (c.prUrl ? `<a class="fx-pr" href="${esc(c.prUrl)}" target="_blank" rel="noopener">${esc(c.pr)}</a>` : `<span class="fx-pr">${esc(c.pr)}</span>`) : ""}
      ${c.cost ? `<span class="fx-cost">${esc(c.cost)}</span>` : ""}
    </div></li>`;
  };
  const col = ([key, title]) => `<section class="tk-col" data-col="${key}" aria-label="${title}: ${cols[key].length}">
      <h3 class="tk-head"><span>${title}</span><span class="num">${cols[key].length}</span></h3>
      ${cols[key].length ? `<ul>${cols[key].map(card).join("")}</ul>` : `<p class="tk-empty">—</p>`}
    </section>`;
  el.innerHTML = `<p class="fx-head">${esc(headerText(data))}</p>
    <div class="tk-board fx-board" data-mode="factory">${FACTORY_COLUMNS.map(col).join("")}</div>
    <p class="hint">Software factory: each task is built on its own branch, tested, reviewed and merged. Ready tasks go to free builders automatically; a stuck task is escalated to the CEO, then to you.</p>`;
}
