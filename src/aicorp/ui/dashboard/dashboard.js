// Observability dashboard (V5 S3). Reads only GET /api/metrics and
// GET /api/runs/{id}/metrics; all text goes in through textContent.
"use strict";

(function () {
  const TERMINAL = ["finished", "failed", "halted"];
  const REFRESH_MS = 5000;
  let selected = new URLSearchParams(location.search).get("run");
  let timer = null;

  const $ = (id) => document.getElementById(id);
  const usd = (x) => "$" + Number(x || 0).toFixed(4);
  const pct = (x) => (x === null || x === undefined ? "n/a" : Math.round(x * 100) + "%");

  function el(tag, text, attrs) {
    const node = document.createElement(tag);
    if (text !== undefined && text !== null) node.textContent = String(text);
    for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, v);
    return node;
  }

  function stats(dl, pairs) {
    dl.replaceChildren(...pairs.map(([label, value]) => {
      const div = el("div");
      div.append(el("dt", label), el("dd", value));
      return div;
    }));
  }

  function row(cells, numeric) {
    const tr = el("tr");
    cells.forEach((c, i) => {
      const td = el("td", c);
      if (numeric && numeric.includes(i)) td.className = "num";
      tr.append(td);
    });
    return tr;
  }

  async function getJSON(url) {
    const res = await fetch(url, { headers: { Accept: "application/json" }, credentials: "same-origin" });
    if (!res.ok) throw new Error(url + " answered " + res.status);
    return res.json();
  }

  function renderOverall(m) {
    stats($("overall-stats"), [
      ["Runs", m.runs],
      ["Success rate", pct(m.success_rate)],
      ["Finished / ended", m.succeeded + " / " + m.ended],
      ["Spend", usd(m.totals.usd)],
      ["Tokens in / out", m.totals.tokens_in + " / " + m.totals.tokens_out],
      ["LLM errors", m.totals.llm_errors],
      ["LLM retries", m.totals.llm_retries],
      ["Fallbacks", m.totals.fallbacks],
      ["Hires / retirements", m.counts.hires + " / " + m.counts.retirements],
      ["Tester retries", m.counts.tester_retries],
      ["Alerts", m.counts.alerts],
    ]);
    const body = $("runs-table").tBodies[0];
    body.replaceChildren(...m.recent.map((r) => {
      const tr = el("tr");
      if (r.run_id === selected) tr.setAttribute("aria-current", "true");
      const name = el("td");
      const link = el("a", r.goal || r.run_id, { href: "?run=" + encodeURIComponent(r.run_id) });
      link.addEventListener("click", (ev) => { ev.preventDefault(); select(r.run_id); });
      name.append(link);
      tr.append(name, el("td", r.status), el("td", usd(r.spent_usd), { class: "num" }),
        el("td", usd(r.cap_usd), { class: "num" }),
        el("td", r.tokens_in + " / " + r.tokens_out, { class: "num" }),
        el("td", r.alerts, { class: "num" }));
      return tr;
    }));
    $("runs-empty").hidden = m.recent.length > 0;
  }

  function renderRun(m) {
    const r = m.run, t = m.totals, c = m.counts;
    $("run-section").hidden = false;
    $("run-h").textContent = "Run " + r.run_id;
    $("run-goal").textContent = r.goal;
    const status = r.status + (r.reason ? " (" + r.reason + ")" : "");
    stats($("run-stats"), [
      ["Status", status],
      ["Spend", usd(t.usd) + (r.spent_fraction === null ? "" : " (" + pct(r.spent_fraction) + " of " + usd(r.cap_usd) + ")")],
      ["Tokens in / out", t.tokens_in + " / " + t.tokens_out],
      ["LLM calls", t.llm_calls],
      ["LLM errors / retries", t.llm_errors + " / " + t.llm_retries],
      ["Fallbacks / cached", t.fallbacks + " / " + t.cached_calls],
      ["Hires / retirements", c.hires + " / " + c.retirements],
      ["Tester attempts / retries", c.tester_attempts + " / " + c.tester_retries],
      ["Verdict", m.verdict ? (m.verdict.passed ? "passed" : "failed") : "none yet"],
    ]);
    const alerts = $("run-alerts");
    alerts.replaceChildren(...(m.alerts.length
      ? m.alerts.map((a) => el("li", "[" + a.kind + "] " + a.message, { "data-kind": a.kind }))
      : [el("li", "No alerts.")]));
    $("agents-table").tBodies[0].replaceChildren(...m.agents.map((a) => row(
      [a.name, a.team, a.role, usd(a.usd), a.tokens_in, a.tokens_out, a.llm_calls, a.llm_errors, a.status],
      [3, 4, 5, 6, 7])));
    $("teams-table").tBodies[0].replaceChildren(...m.teams.map((tm) => row(
      [tm.team, tm.agents, usd(tm.usd), tm.tokens_in, tm.tokens_out, tm.llm_calls], [1, 2, 3, 4, 5])));
    return TERMINAL.includes(r.status);
  }

  function select(runId) {
    selected = runId;
    history.replaceState(null, "", "?run=" + encodeURIComponent(runId));
    refresh();
  }

  async function refresh() {
    clearTimeout(timer);
    let done = true;
    try {
      const overall = await getJSON("/api/metrics");
      renderOverall(overall);
      if (!selected && overall.recent.length) selected = overall.recent[0].run_id;
      if (selected) done = renderRun(await getJSON("/api/runs/" + encodeURIComponent(selected) + "/metrics"));
      $("error").hidden = true;
    } catch (err) {
      $("error").textContent = "Could not load metrics: " + err.message;
      $("error").hidden = false;
      done = false;
    }
    // Keep polling while the selected run is still going.
    if (!done) timer = setTimeout(refresh, REFRESH_MS);
  }

  refresh();
})();
