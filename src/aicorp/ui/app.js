// The office UI. Run state comes ONLY from reduce() over the event stream (live) or the
// event backlog (replay); see docs/event-stream.md. View extras (activity feed, sandbox
// count, models) are folded from the same events by feed.js. REST is used for the run
// list, actions and the voice config, never for org, memos, spend or snapshots.

import { initialState, reduce, view } from "./state.js";
import { api, errorText } from "./api.js";
import { openStream } from "./live.js";
import {
  buildOrgTree, clampFrame, esc, focusMeeting, isEnded, linesToSpeak, nameOf,
  parseRoute, recentBubbles, seatingPlan, statusLabel, usd, words,
} from "./office.js";
import { ago, feedLevel, feedText, initialExtras, kanban, reduceExtras } from "./feed.js";
import {
  OWNER, beanBagSvg, buildingSvg, ceoDeskSvg, clockSvg, kitchenSvg, lookFor, plantSvg,
  portraitSvg, rackSvg, roundRugSvg, shelfSvg, teamSwatch, windowSvg, workstationSvg,
} from "./sprites.js";
import { loadPrefs, savePrefs } from "./prefs.js";
import { currentPhase, lightFor, msToNextCheck } from "./iso/ambience.js";
import { chime } from "./sound.js";

const $ = (id) => document.getElementById(id);
let prefs = loadPrefs(); // display-only choices from the Settings panel (this browser)
const route = parseRoute(location.search);

let snap = initialState(); // raw reducer state; view(snap) is what we draw
let extras = initialExtras(); // feed.js fold of the same events
let frames = null; // replay: frames[k] = state after the first k events
let extraFrames = null;
let replayEvents = [];
let frame = 0;
let playTimer = null;
let stream = null;
let renderQueued = false;
let approvalHiddenSeq = -1; // pending seq the owner chose to "review later"
let shownApprovalSeq = -1;
let busyAction = false;
let selectedId = null; // agent highlighted on the floor and in the team list

const ACTIVITY_LABEL = { working: "Working", idle: "Idle", blocked: "Blocked", retired: "Retired", meeting: "In meeting" };

// ---------------------------------------------------------------- utilities

function toast(text, kind = "info") {
  const t = $("toast");
  t.textContent = text;
  t.dataset.kind = kind;
  t.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => (t.hidden = true), 5000);
}

async function act(fn, okText, { force = false } = {}) {
  // force: the kill switch never waits behind another request (V4 review).
  if (route.mode !== "live" || (busyAction && !force)) return false;
  busyAction = true;
  try {
    await fn();
    if (okText) toast(okText);
    return true;
  } catch (err) {
    toast(errorText(err), "error");
    return false;
  } finally {
    busyAction = false;
  }
}

function scheduleRender() {
  if (renderQueued) return;
  renderQueued = true;
  requestAnimationFrame(() => {
    renderQueued = false;
    render();
  });
}

const swatchOf = (a) => (a ? teamSwatch(a.team, a.protected) : OWNER);

// ---------------------------------------------------------------- company panels (runs, library)

async function loadRuns() {
  const list = $("run-list");
  try {
    const runs = await api.runs();
    if (!runs.length) {
      list.innerHTML = `<li class="empty">No projects yet. Type a goal in the bar under the office: the CEO proposes an org and the floor fills up as it hires.</li>`;
      return;
    }
    list.innerHTML = runs.map((r) => {
      const ended = isEnded(r.status);
      const id = encodeURIComponent(r.run_id);
      const when = r.created_at ? new Date(r.created_at).toLocaleString() : "";
      const st = r.killed && !ended ? "halted" : r.status;
      return `<li class="run-item">
        <div class="run-main">
          <a class="run-goal" href="?run=${id}"${r.run_id === route.runId ? ' aria-current="page"' : ""}>${esc(r.goal)}</a>
          <p class="run-meta"><span class="chip" data-status="${esc(st)}">${esc(statusLabel(r.status, r.killed))}</span>
          <span>${esc(words(r.template))}</span><span>${esc(when)}</span></p>
        </div>
        <div class="run-actions">
          <a class="pxbtn" href="?run=${id}">Open</a>
          ${ended ? `<a class="pxbtn" href="?replay=${id}">Replay</a>` : ""}
          <button class="pxbtn" type="button" data-backup="${esc(r.run_id)}" title="Upload this project to GitHub now">Back up</button>
        </div>
      </li>`;
    }).join("");
    for (const btn of list.querySelectorAll("[data-backup]")) {
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        btn.textContent = "Uploading…";
        try {
          const r = await api.backupRun(btn.dataset.backup);
          toast(r.ok ? `Uploaded to ${r.url}` : `Backup failed: ${r.error}`, r.ok ? "info" : "error");
        } catch (err) {
          toast(errorText(err), "error");
        } finally {
          btn.disabled = false;
          btn.textContent = "Back up";
        }
      });
    }
  } catch (err) {
    list.innerHTML = `<li class="empty">${esc(errorText(err))}</li>`;
  }
}

// V6: company library on the home screen (template library + handbook lessons).
async function loadLibrary() {
  const tl = $("template-list");
  const ll = $("lesson-list");
  try {
    const templates = await api.templates();
    const list = Array.isArray(templates) ? templates : [];
    const sel = $("pb-template");
    for (const t of list) {
      const name = String(t.name || "");
      if (!name || [...sel.options].some((o) => o.value === name)) continue;
      sel.add(new Option(`${name}${t.builtin ? "" : " (saved)"}`, name));
    }
    tl.innerHTML = list.length ? list.map((t) => {
      const roles = Array.isArray(t.roles) ? t.roles.map((r) => (typeof r === "string" ? r : r && r.name) || "").filter(Boolean) : [];
      return `<li class="template-item">
        <div><strong>${esc(String(t.name || ""))}</strong>
          <span class="chip chip-line">${esc(t.builtin ? "built-in" : "saved")}</span>
          ${t.domain ? `<span class="chip chip-line">${esc(String(t.domain))}</span>` : ""}</div>
        ${t.description ? `<p>${esc(String(t.description))}</p>` : ""}
        ${roles.length ? `<p class="hint">Seats: ${esc(roles.join(", "))}</p>` : ""}
        <button class="pxbtn" type="button" data-use-template="${esc(String(t.name || ""))}">Use</button>
      </li>`;
    }).join("") : `<li class="empty">No templates yet.</li>`;
    tl.querySelectorAll("[data-use-template]").forEach((b) => b.addEventListener("click", () => {
      $("pb-template").value = b.dataset.useTemplate;
      setPromptMode("new");
      $("pb-opts").open = true;
      $("pb-text").focus();
    }));
  } catch (err) {
    tl.innerHTML = `<li class="empty">Templates are not available (${esc(errorText(err))}).</li>`;
  }
  try {
    const lessons = await api.handbook();
    const list = Array.isArray(lessons) ? lessons.slice(0, 12) : [];
    ll.innerHTML = list.length ? list.map((l) => `<li><p>${esc(String(l.lesson || ""))}</p>
      <p class="hint">${esc(String(l.template || ""))}${l.status ? ` · run ${esc(String(l.status))}` : ""}</p></li>`).join("")
      : `<li class="empty">No lessons yet. The company writes some at the end of each run.</li>`;
  } catch (err) {
    ll.innerHTML = `<li class="empty">The handbook is not available (${esc(errorText(err))}).</li>`;
  }
}

// ---------------------------------------------------------------- Claude account

const SEAT_LABEL = { ceo: "CEO", tester: "Tester (independent)", default: "Everyone else" };
const modelLabel = (id) => id.replace(/^anthropic:claude-/, "Claude ").replace(/-(\d+)-(\d+)$/, " $1.$2")
  .replace(/Claude (\w)/, (_, c) => `Claude ${c.toUpperCase()}`);

function renderAccount(a) {
  const g = a.chatgpt || {};
  const gchip = $("gpt-chip");
  if (a.fake) {
    gchip.dataset.state = "fake";
    gchip.textContent = "Demo mode";
    $("gpt-detail").textContent = "";
  } else if (g.connected) {
    gchip.dataset.state = "connected";
    gchip.textContent = "Connected";
    $("gpt-detail").textContent = g.email ? `as ${g.email}` : "";
  } else {
    gchip.dataset.state = "missing";
    gchip.textContent = "Not connected";
    $("gpt-detail").textContent = g.registered ? "Signed out: continue to sign in again." : "";
  }
  $("gpt-connect").hidden = !!g.connected;
  $("gpt-signout").hidden = !g.connected;

  const p = a.claude_plan || {};
  const pchip = $("plan-chip");
  if (a.fake) {
    pchip.dataset.state = "fake";
    pchip.textContent = "Demo mode";
    $("plan-detail").textContent = "";
  } else if (p.signed_in) {
    pchip.dataset.state = "connected";
    pchip.textContent = "Signed in";
    $("plan-detail").textContent = p.plan ? `Claude Code · ${p.plan} plan` : "Claude Code";
  } else {
    pchip.dataset.state = "missing";
    pchip.textContent = p.installed ? "Not signed in" : "Claude Code not installed";
    $("plan-detail").textContent = "";
  }
  const cmd = esc(p.login_command || "claude auth login");
  $("plan-how").innerHTML = p.signed_in
    ? "Pick a <em>Claude plan</em> model for a seat below to use it. Seats on it take turns, one call at a time."
    : p.installed
      ? `Sign in to Claude Code in a terminal on this computer: <code>${cmd}</code>, then press Check again.`
      : `Install Claude Code from <a href="${esc(p.install_url || "https://code.claude.com/docs/en/setup")}" target="_blank" rel="noopener noreferrer">its setup page</a>, run <code>${cmd}</code> in a terminal, then press Check again.`;
  $("plan-test").disabled = !p.signed_in || !!a.fake;

  account = a;
  const missing = Array.isArray(a.missing) ? a.missing : [];
  $("connect-notice").hidden = !missing.length;
  $("connect-notice").textContent = missing.length
    ? `Connect ${missing.join(" and ")} before starting a project: the seats below use ${missing.length > 1 ? "their" : "its"} models.` : "";
  $("rail-connect-badge").hidden = !missing.length;
  $("rail-connect-badge").textContent = "!";
  $("rail-connect-badge").dataset.tone = "attention";
  syncPromptBar();

  // Claude runs on the owner's plan only: Console API-key models are not offered.
  const models = (Array.isArray(a.models) ? a.models : []).filter((m) => m.provider !== "claude");
  const efforts = Array.isArray(a.effort_levels) ? a.effort_levels : [];
  $("acct-model-rows").innerHTML = Object.keys(SEAT_LABEL).map((role) => {
    const set = (a.role_models || {})[role] || "";
    // A seat still on a Console API model is shown as the same model on the Claude plan.
    const onPlan = set.replace(/^anthropic:/, "claude-plan:");
    const cur = models.some((m) => m.id === onPlan) ? onPlan : set;
    const eff = (a.role_effort || {})[role] || "";
    const price = (m) => (m.provider === "chatgpt" ? "your ChatGPT plan"
      : m.provider === "claude_plan" ? "your Claude plan"
        : `$${m.input_per_mtok} / $${m.output_per_mtok} per M tokens`);
    const opts = models.map((m) => `<option value="${esc(m.id)}"${m.id === cur ? " selected" : ""}>${esc(m.label || modelLabel(m.id))} · ${esc(price(m))}</option>`).join("")
      + (cur && !models.some((m) => m.id === cur) ? `<option value="" selected disabled>${esc(cur)} (set outside this panel)</option>` : "");
    const effOpts = efforts.map((e) => `<option value="${esc(e)}"${e === eff ? " selected" : ""}>${esc(e)}</option>`).join("");
    return `<tr><th scope="row">${esc(SEAT_LABEL[role])}</th>
      <td><select data-role-model="${esc(role)}" aria-label="Model for ${esc(SEAT_LABEL[role])}">${opts}</select></td>
      <td><select data-role-effort="${esc(role)}" aria-label="Thinking effort for ${esc(SEAT_LABEL[role])}">${effOpts}</select></td></tr>`;
  }).join("");
}

async function loadAccount() {
  loadGithub(); // in parallel: the Claude status can take seconds (it asks Claude Code)
  try {
    renderAccount(await api.account());
  } catch (err) {
    $("plan-chip").dataset.state = "missing";
    $("plan-chip").textContent = "Unknown";
    $("plan-detail").textContent = errorText(err);
  }
}

// ---- GitHub backup card

let githubPoll = 0;
let githubWasWaiting = false; // a device sign-in was showing its code at the last render

function renderGithub(g) {
  const chip = $("gh-chip");
  const on = g.connected && g.enabled;
  chip.dataset.state = on ? "connected" : "missing";
  chip.textContent = on ? "Connected" : g.connected ? "Connected, off for projects" : "Not connected";
  const who = g.login ? `@${g.login}` : g.has_token ? `token ${g.hint}` : "";
  $("gh-detail").textContent = g.has_token
    ? `${who}${g.owner ? ` · repos go to ${g.owner}` : " · choose where repos go"}` : "";
  if (document.activeElement !== $("gh-owner")) $("gh-owner").value = g.owner || "";
  if (document.activeElement !== $("gh-client")) $("gh-client").value = g.client_id || "";
  $("gh-enabled").checked = !!g.enabled;
  $("gh-clear").hidden = !g.has_token;
  $("gh-connect").textContent = g.has_token ? "Reconnect GitHub" : "Connect GitHub";
  $("gh-setup").open = !g.client_id && !g.has_token;
  $("gh-test").disabled = !g.connected;
  $("gh-all").disabled = !on;
  $("gh-warn").hidden = !g.agent_code_on_host || !g.has_token;
  // the device sign-in in progress
  const d = g.signing_in || {};
  const waiting = d.state === "waiting";
  $("gh-device").hidden = !waiting;
  $("gh-connect").disabled = waiting;
  if (waiting) {
    $("gh-code").textContent = d.user_code;
    $("gh-verify").href = d.verification_uri || "https://github.com/login/device";
  } else if (d.state === "failed" && d.error) {
    $("gh-out").className = "hint acct-test-bad";
    $("gh-out").textContent = `Sign-in failed: ${d.error}`;
  }
  const all = g.backup_all || {};
  clearTimeout(githubPoll);
  if (githubWasWaiting && d.state === "connected") toast(`GitHub connected as @${g.login}.`);
  githubWasWaiting = waiting;
  if (waiting) {
    githubPoll = setTimeout(loadGithub, 3000);
  } else if (all.running) {
    $("gh-out").className = "hint";
    $("gh-out").textContent = `Uploading past projects: ${all.done} of ${all.total} done…`;
    githubPoll = setTimeout(loadGithub, 1500);
  } else if (all.total) {
    const parts = [`${all.done - all.failed - all.skipped} uploaded`];
    if (all.skipped) parts.push(`${all.skipped} had no files yet`);
    if (all.failed) parts.push(`${all.failed} failed (see each project's top bar)`);
    $("gh-out").className = all.failed ? "hint acct-test-bad" : "hint acct-test-ok";
    $("gh-out").textContent = `Past projects: ${parts.join(", ")}.`;
  }
}

async function loadGithub() {
  try {
    renderGithub(await api.github());
  } catch (err) {
    $("gh-chip").dataset.state = "missing";
    $("gh-chip").textContent = "Unknown";
    $("gh-detail").textContent = errorText(err);
  }
}

function bindGithub() {
  $("gh-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const fields = { owner: $("gh-owner").value.trim(), enabled: $("gh-enabled").checked,
      client_id: $("gh-client").value.trim() };
    const tok = $("gh-token").value.trim();
    if (tok) fields.token = tok;
    const btn = $("gh-save");
    btn.disabled = true;
    try {
      const g = await api.saveGithub(fields);
      $("gh-token").value = ""; // never keep the token in the page
      renderGithub(g);
      if (g.connected) runGithubTest();
      else if (g.client_id && !g.has_token) toast("Saved. Now press Connect GitHub.");
      else toast("Saved.");
    } catch (err) {
      toast(err && err.status === 422 ? err.message : errorText(err), "error");
    } finally {
      btn.disabled = false;
    }
  });
  $("gh-test").addEventListener("click", runGithubTest);
  $("gh-all").addEventListener("click", async () => {
    try {
      renderGithub({ ...(await api.github()), backup_all: await api.backupAll() });
      loadGithub();
    } catch (err) {
      toast(errorText(err), "error");
    }
  });
  $("gh-clear").addEventListener("click", async () => {
    try {
      const g = await api.clearGithub();
      renderGithub(g);
      $("gh-out").className = "hint";
      $("gh-out").innerHTML = g.revoked
        ? "Disconnected: AI Corp's access was revoked on GitHub and the sign-in is forgotten."
        : 'Disconnected here. To revoke the access on GitHub too, open <a href="https://github.com/settings/applications" target="_blank" rel="noopener noreferrer">github.com/settings/applications</a> (or delete the token).';
    } catch (err) {
      toast(errorText(err), "error");
    }
  });
  $("gh-connect").addEventListener("click", async () => {
    const client = $("gh-client").value.trim();
    try {
      if (client) await api.saveGithub({ client_id: client });
      const g = await api.githubConnect();
      $("gh-out").textContent = "";
      renderGithub(g);
      window.open((g.signing_in && g.signing_in.verification_uri) || "https://github.com/login/device", "_blank", "noopener");
    } catch (err) {
      if (err && err.status === 409) $("gh-setup").open = true;
      toast(err && (err.status === 409 || err.status === 422) ? err.message : errorText(err), "error");
    }
  });
  $("gh-copy").addEventListener("click", () => {
    navigator.clipboard.writeText($("gh-code").textContent).then(
      () => toast("Code copied."), () => toast("Copy failed: select the code instead.", "error"));
  });
}

async function runGithubTest() {
  const out = $("gh-out");
  out.className = "hint";
  out.textContent = "Checking the token with GitHub…";
  try {
    const r = await api.testGithub();
    out.className = r.ok ? "hint acct-test-ok" : "hint acct-test-bad";
    out.textContent = r.ok
      ? `Working: projects will go to private repos under ${r.owner} (${r.owner_kind === "org" ? "organisation" : "your own account"}).`
      : `Failed: ${r.error}`;
  } catch (err) {
    out.className = "hint acct-test-bad";
    out.textContent = errorText(err);
  }
}

function bindAccount() {
  bindGithub();
  $("gpt-connect").addEventListener("click", connectChatGPT);
  $("plan-refresh").addEventListener("click", async () => {
    try {
      renderAccount(await api.claudePlanRefresh());
      $("plan-out").textContent = "";
    } catch (err) {
      toast(errorText(err), "error");
    }
  });
  $("plan-test").addEventListener("click", async () => {
    const out = $("plan-out");
    const btn = $("plan-test");
    btn.disabled = true;
    out.className = "hint";
    out.textContent = "Testing (Claude Code takes a few seconds to start)…";
    try {
      const r = await api.claudePlanTest();
      if (r.ok) {
        out.className = "hint acct-test-ok";
        out.textContent = `Working: ${r.model} answered in ${r.latency_ms} ms on your plan (${r.tokens_in}+${r.tokens_out} tokens, about $${Number(r.api_equivalent_usd).toFixed(4)} at API prices).`;
      } else {
        out.className = "hint acct-test-bad";
        out.textContent = `Failed: ${r.reason}`;
      }
    } catch (err) {
      out.className = "hint acct-test-bad";
      out.textContent = err && err.status === 409 ? err.message : errorText(err);
    } finally {
      btn.disabled = false;
    }
  });
  $("gpt-signout").addEventListener("click", async () => {
    try {
      const a = await api.chatgptSignOut();
      renderAccount(a);
      $("gpt-out").textContent = a.revoked ? "Signed out." : "Signed out here; OpenAI did not confirm the revoke (you can disconnect AI Corporation in ChatGPT settings).";
    } catch (err) {
      toast(errorText(err), "error");
    }
  });
  window.addEventListener("message", (e) => {
    if (e.origin === location.origin && e.data && e.data.aicorp === "chatgpt") loadAccount();
  });
  $("acct-models").addEventListener("submit", async (e) => {
    e.preventDefault();
    const roleModels = {};
    const roleEffort = {};
    document.querySelectorAll("[data-role-model]").forEach((s) => { if (s.value) roleModels[s.dataset.roleModel] = s.value; });
    document.querySelectorAll("[data-role-effort]").forEach((s) => { if (s.value) roleEffort[s.dataset.roleEffort] = s.value; });
    try {
      renderAccount(await api.saveModels(roleModels, roleEffort));
      $("acct-models-out").textContent = "Saved. New runs use these models.";
    } catch (err) {
      $("acct-models-out").textContent = errorText(err);
    }
  });
}

let account = null; // the last /api/account answer (connections, models, what is missing)

/** Open OpenAI's sign-in in a new tab; the callback page tells us (or we poll) when done. */
async function connectChatGPT() {
  const out = $("gpt-out");
  const tab = window.open("about:blank", "_blank");
  try {
    const { url } = await api.chatgptStart();
    if (tab) tab.location = url;
    else location.assign(url);
    out.textContent = "Finish signing in in the new tab (OpenAI's own page). This panel updates when you're done.";
    let tries = 0;
    const poll = setInterval(async () => {
      tries += 1;
      try {
        const a = await api.account();
        if ((a.chatgpt && a.chatgpt.connected) || tries > 90) {
          clearInterval(poll);
          renderAccount(a);
          if (a.chatgpt && a.chatgpt.connected) out.textContent = "ChatGPT connected. Pick ChatGPT models for any seat below.";
        }
      } catch {
        /* keep polling */
      }
    }, 2000);
  } catch (err) {
    if (tab) tab.close();
    out.textContent = errorText(err);
  }
}

// ---------------------------------------------------------------- metrics panel

async function loadMetrics() {
  const el = $("panel-metrics");
  const stat = (label, value) => `<div class="mstat"><span>${esc(label)}</span><strong class="num">${esc(String(value))}</strong></div>`;
  const pct = (x) => (typeof x === "number" ? `${Math.round(x * 100)}%` : "–");
  try {
    const m = await api.metrics();
    let html = `<h3>All projects</h3><div class="mstats">
      ${stat("Projects", m.runs)}${stat("Success rate", pct(m.success_rate))}
      ${stat("Spend", usd(m.totals.usd))}${stat("Tokens in / out", `${m.totals.tokens_in} / ${m.totals.tokens_out}`)}
      ${stat("LLM errors / retries", `${m.totals.llm_errors} / ${m.totals.llm_retries}`)}${stat("Fallbacks", m.totals.fallbacks)}
      ${stat("Hires / retirements", `${m.counts.hires} / ${m.counts.retirements}`)}${stat("Alerts", m.counts.alerts)}</div>`;
    if (route.runId) {
      try {
        const r = await api.runMetrics(route.runId);
        const t = r.totals;
        html += `<h3>This project</h3><div class="mstats">
          ${stat("Spend", usd(t.usd))}${stat("Tokens in / out", `${t.tokens_in} / ${t.tokens_out}`)}
          ${stat("LLM calls", t.llm_calls)}${stat("Errors / retries", `${t.llm_errors} / ${t.llm_retries}`)}
          ${stat("Tester attempts", r.counts.tester_attempts)}${stat("Verdict", r.verdict ? (r.verdict.passed ? "passed" : "failed") : "none yet")}</div>
          <h3>Per agent</h3><div class="table-scroll"><table class="roles"><thead><tr><th scope="col">Agent</th><th scope="col">Spend</th><th scope="col">Calls</th><th scope="col">Tokens</th></tr></thead><tbody>
          ${r.agents.map((a) => `<tr><th scope="row">${esc(a.name)}<span>${esc(words(a.role))}</span></th><td class="num">${esc(usd(a.usd))}</td><td class="num">${esc(String(a.llm_calls))}</td><td class="num">${esc(`${a.tokens_in} / ${a.tokens_out}`)}</td></tr>`).join("")}
          </tbody></table></div>
          <h3>Alerts</h3>${r.alerts.length ? `<ul class="alerts">${r.alerts.map((a) => `<li>[${esc(a.kind)}] ${esc(a.message)}</li>`).join("")}</ul>` : "<p class=\"hint\">No alerts.</p>"}`;
      } catch {
        html += `<p class="hint">No metrics for this project yet.</p>`;
      }
    }
    el.innerHTML = html;
  } catch (err) {
    el.innerHTML = `<p class="hint">${esc(errorText(err))}</p>`;
  }
}

// ---------------------------------------------------------------- the prompt bar

let promptMode = "new"; // "new": start a project; "msg": message the CEO of this run

/** Messaging the CEO needs a run you are watching live whose team is working. */
function canMessageCeo() {
  const v = snap;
  return route.mode === "live" && v.status === "running" && !v.killed
    && Object.values(v.agents).some((a) => a.role === "ceo" && a.status !== "retired");
}

function setPromptMode(mode) {
  promptMode = mode === "msg" && canMessageCeo() ? "msg" : "new";
  $("pb-new").setAttribute("aria-checked", String(promptMode === "new"));
  $("pb-msg").setAttribute("aria-checked", String(promptMode === "msg"));
  $("pb-opts").hidden = promptMode !== "new";
  $("pb-text").placeholder = promptMode === "new"
    ? "Give the CEO a goal, e.g. Build a URL shortener API with tests"
    : "Tell the CEO something; it reads it on its next turn";
  syncPromptBar();
}

function syncPromptBar() {
  const canMsg = canMessageCeo();
  $("pb-msg").disabled = !canMsg;
  $("pb-msg").title = canMsg ? "Send a message to this project's CEO" : "Open a project whose team is working to message its CEO";
  if (promptMode === "msg" && !canMsg) {
    promptMode = "new";
    setPromptMode("new");
    return;
  }
  const missing = account && Array.isArray(account.missing) ? account.missing : [];
  const blocked = promptMode === "new" && missing.length > 0;
  $("pb-send").disabled = blocked;
  $("pb-send").textContent = promptMode === "new" ? "Start" : "Send";
  const note = $("pb-note");
  note.hidden = !blocked;
  note.innerHTML = blocked ? `Connect ${esc(missing.join(" and "))} first: <button class="linkish" type="button" id="pb-connect">open Connect</button>` : "";
  const link = $("pb-connect");
  if (link) link.addEventListener("click", () => selectTab("connect", true));
}

function bindPromptBar() {
  const text = $("pb-text");
  const grow = () => {
    text.style.height = "auto";
    text.style.height = `${Math.min(text.scrollHeight, 160)}px`;
  };
  text.addEventListener("input", grow);
  text.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing) {
      e.preventDefault();
      $("prompt-bar").requestSubmit();
    }
  });
  $("pb-new").addEventListener("click", () => { setPromptMode("new"); text.focus(); });
  $("pb-msg").addEventListener("click", () => { setPromptMode("msg"); text.focus(); });
  $("prompt-bar").addEventListener("submit", async (e) => {
    e.preventDefault();
    const words_ = text.value.trim();
    if (!words_) return text.focus();
    const btn = $("pb-send");
    btn.disabled = true;
    try {
      if (promptMode === "msg") {
        await api.message(route.runId, words_);
        text.value = "";
        grow();
        toast("Sent to the CEO. It reads it on its next turn.");
      } else {
        const folder = await folderForStart(words_);
        if (folder === undefined) {
          btn.disabled = false;
          return; // shown in the options: a bad folder, or an existing folder to confirm
        }
        const res = await api.startRun(words_, $("pb-template").value, folder);
        location.href = `${location.pathname}?run=${encodeURIComponent(res.run_id)}`;
        return;
      }
    } catch (err) {
      toast(errorText(err), "error");
    }
    btn.disabled = false;
    syncPromptBar();
  });
  setPromptMode("new");
  bindFolderChoice();
}

// ---------------------------------------------------------------- where a project works

/** The folder choice of the prompt bar (docs/local-workspace.md). confirmedFor is the
 *  "mode|path|init" an existing folder's summary was shown and confirmed for. */
const folderUi = { checked: null, confirmedFor: "", seq: 0, prefsLoaded: false };

function folderKey() {
  return `${$("pb-where").value}|${$("pb-path").value.trim()}|${$("pb-init").checked}`;
}

function folderInfo(text, tone = "") {
  const el = $("pb-folder-info");
  el.textContent = text;
  el.dataset.tone = tone;
}

function syncFolderChoice() {
  const mode = $("pb-where").value;
  $("pb-folder").hidden = mode === "default";
  $("pb-path-label").textContent = mode === "existing" ? "Your project folder" : "Parent folder (a new folder is made inside)";
  if (mode === "default") $("pb-init-row").hidden = true;
  if (folderKey() !== folderUi.confirmedFor) $("pb-send").textContent = promptMode === "new" ? "Start" : "Send";
}

/** Check the chosen folder on the server and show what will happen. Returns the check, or
 *  null when the folder cannot be used (the reason is shown). */
async function checkFolder() {
  const mode = $("pb-where").value;
  const path = $("pb-path").value.trim();
  if (mode === "default") return null;
  if (!path) {
    folderInfo(mode === "existing" ? "Pick the folder of your code." : "Pick where the new project folder goes.");
    return null;
  }
  const seq = ++folderUi.seq;
  try {
    const res = await api.checkFolder({ mode, path, init_git: $("pb-init").checked, goal: $("pb-text").value.trim() });
    if (seq !== folderUi.seq) return null; // a newer check is under way
    folderUi.checked = res;
    if (res.mode === "new") {
      folderInfo($("pb-dry").checked
        ? `Dry run: the team works in a staging folder. When you apply, the work goes to:\n${res.root}`
        : `The team will work in:\n${res.root}`);
      $("pb-init-row").hidden = true;
    } else {
      const s = res.summary || {};
      const git = s.git || {};
      const stack = (s.stack || []).join(", ") || "not detected";
      const gitLine = git.repo
        ? `git: on ${git.branch || "a detached commit"}, ${git.uncommitted || 0} uncommitted change${git.uncommitted === 1 ? "" : "s"} (not copied)`
        : "Not a git repo yet.";
      folderInfo(`${res.source}\n${s.files}${s.files_capped ? "+" : ""} files · ${stack}\n${gitLine}\nThe team works on a copy of your last commit. Its work comes back as a branch aicorp/… in this repo${$("pb-dry").checked ? " when you apply it" : ""}; your files and current branch are not touched.`);
      $("pb-init-row").hidden = !(res.needs_init || res.empty_repo);
    }
    return res;
  } catch (err) {
    if (seq === folderUi.seq) {
      folderUi.checked = null;
      folderInfo(errorText(err), "error");
    }
    return null;
  }
}

/** What startRun sends as `folder`: null (AI Corp's own folder), the choice, or undefined
 *  when the run must not start yet (bad folder, consent missing, or an existing folder's
 *  summary to confirm with a second click). */
async function folderForStart() {
  const mode = $("pb-where").value;
  if (mode === "default") return null;
  const res = await checkFolder();
  $("pb-opts").open = true;
  if (!res) return undefined;
  const choice = {
    mode, path: $("pb-path").value.trim(), init_git: $("pb-init").checked,
    dry_run: $("pb-dry").checked, delete_policy: $("pb-askdel").checked ? "approval" : "allow",
  };
  if (mode === "existing") {
    if ((res.needs_init || res.empty_repo) && !choice.init_git) {
      folderInfo(`${$("pb-folder-info").textContent}\nTick the box to allow git init and a snapshot commit.`, "error");
      return undefined;
    }
    if (folderUi.confirmedFor !== folderKey()) {
      folderUi.confirmedFor = folderKey();
      $("pb-send").textContent = "Confirm & start";
      return undefined;
    }
  }
  return choice;
}

function bindFolderChoice() {
  const where = $("pb-where");
  const path = $("pb-path");
  let timer = 0;
  const later = () => {
    clearTimeout(timer);
    timer = setTimeout(checkFolder, 400);
  };
  where.addEventListener("change", async () => {
    if (where.value !== "default" && (!folderUi.prefsLoaded || (where.value === "new" && !path.value.trim()))) {
      try {
        const prefs = await api.folderPrefs();
        if (where.value === "new" && prefs.default_parent && !path.value.trim()) path.value = prefs.default_parent;
        if (!folderUi.prefsLoaded) { // the owner's defaults, once; their ticks win after that
          $("pb-dry").checked = !!prefs.dry_run_first;
          $("pb-askdel").checked = prefs.delete_policy !== "allow";
          folderUi.prefsLoaded = true;
        }
      } catch { /* no defaults: the owner chooses */ }
    }
    folderInfo("");
    syncFolderChoice();
    checkFolder();
  });
  path.addEventListener("input", () => { syncFolderChoice(); later(); });
  $("pb-init").addEventListener("change", () => { syncFolderChoice(); checkFolder(); });
  $("pb-dry").addEventListener("change", () => checkFolder());
  $("pb-pick").addEventListener("click", async () => {
    const btn = $("pb-pick");
    btn.disabled = true;
    try {
      const res = await api.pickFolder(path.value.trim());
      if (res.path) {
        path.value = res.path;
        syncFolderChoice();
        checkFolder();
      }
    } catch (err) {
      folderInfo(errorText(err), "error");
    }
    btn.disabled = false;
  });
  syncFolderChoice();
}

// ---------------------------------------------------------------- office rendering

/** Re-rendered desks and cards replace their DOM; keep keyboard focus on the same thing. */
function focusKey() {
  const el = document.activeElement;
  if (!el || el === document.body) return null;
  if (el.dataset && el.dataset.id && el.closest("#floor, #team-list")) return `${el.classList.contains("member") ? ".member" : ".desk"}[data-id="${CSS.escape(el.dataset.id)}"]`;
  if (el.id && el.closest("#floor, #wall")) return `#${CSS.escape(el.id)}`;
  return null;
}

function render() {
  const fk = focusKey();
  renderAll();
  if (fk) {
    const el = document.querySelector(fk);
    if (el && el !== document.activeElement) el.focus({ preventScroll: true });
  }
}

function renderAll() {
  const v = view(snap);
  const meeting = focusMeeting(v);
  const inMeeting = new Set(meeting && meeting.open ? meeting.participant_names : []);
  renderBar(v);
  syncPromptBar();
  renderStage(v, meeting, inMeeting);
  renderTeam(v, inMeeting);
  renderFeed(v);
  renderTasks(v);
  renderAgentCard(v);
  chimeFor(v);
  renderMeeting(v);
  renderOrg(v);
  renderMemos(v);
  renderVerdict(v);
  renderSandbox(v);
  renderRepo(v);
  renderFiles(v);
  renderRail(v);
  flyMail(v);
  syncApproval(v);
  if (route.mode === "replay") renderReplayBar();
}

function ownerPending(v) {
  return route.mode === "live" && v.pending && !isEnded(v.status) ? v.pending : null;
}

function renderBar(v) {
  $("bar-run").hidden = false;
  $("bar-tools").hidden = false;
  const lobby = route.mode === "lobby";
  for (const id of ["bar-status", "tb-sandbox"]) $(id).hidden = lobby;
  if (lobby) {
    $("bar-goal").textContent = "No project open: give the CEO a goal below, or open one from Runs";
    $("bar-goal").title = "";
    $("tb-items").hidden = true;
    $("tb-replay").hidden = true;
    $("kill").hidden = true;
    $("bar-backup").hidden = true;
    return;
  }
  $("bar-goal").textContent = v.goal || "Connecting to the run…";
  $("bar-goal").title = v.goal;
  const st = $("bar-status");
  st.textContent = statusLabel(v.status, v.killed);
  st.dataset.status = v.killed && !isEnded(v.status) ? "halted" : v.status;

  // GitHub backup: a link to the project's repo, or why the last upload failed
  const bk = $("bar-backup");
  const b = v.backup;
  bk.hidden = !b;
  if (b) {
    bk.dataset.ok = String(!!b.ok);
    bk.textContent = b.ok ? "On GitHub ↗" : "GitHub backup failed";
    bk.title = b.ok ? `Open ${b.repo} on GitHub` : b.error;
    if (b.url) bk.href = b.url;
    else bk.removeAttribute("href");
  }

  const n = extras.sandboxes;
  $("tb-sandbox").dataset.on = String(n > 0);
  $("tb-sandbox-text").textContent = `Sandbox · ${n} running`;


  const pend = ownerPending(v);
  $("tb-items").hidden = !pend;
  $("tb-items-n").textContent = pend ? "1" : "0";
  $("tb-items").title = pend ? (pend.kind === "org_approval" ? "Approve the CEO's org" : "Your turn in the meeting") : "";

  const rep = $("tb-replay");
  const id = encodeURIComponent(route.runId);
  if (route.mode === "live") {
    rep.hidden = !isEnded(v.status);
    rep.href = `?replay=${id}`;
    rep.textContent = "Replay";
  } else {
    rep.hidden = false;
    rep.href = `?run=${id}`;
    rep.textContent = "Live view";
  }

  const kill = $("kill");
  if (route.mode === "live") {
    kill.hidden = false;
    const done = isEnded(v.status);
    kill.disabled = done || v.killed;
    $("kill-text").textContent = v.killed ? "Killed" : done ? "Run ended" : "Kill run";
    if (kill.disabled) $("kill-confirm").hidden = true;
  }

  const banner = $("banner");
  const p = v.pending;
  if (route.mode === "live" && p && p.kind === "org_approval" && approvalHiddenSeq === p.seq && !isEnded(v.status)) {
    banner.hidden = false;
    banner.dataset.kind = "owner";
    banner.innerHTML = `The CEO's org proposal is waiting for you. <button class="linkish" id="banner-review" type="button">Review it</button>`;
    $("banner-review").onclick = reopenApproval;
  } else if (v.status === "failed" || v.status === "halted") {
    banner.hidden = false;
    banner.dataset.kind = "alert";
    banner.innerHTML = `Run ${esc(v.status)}${v.failure_reason ? `: ${esc(v.failure_reason)}` : ""}.`;
  } else if (v.hiring_frozen && !isEnded(v.status)) {
    banner.hidden = false;
    banner.dataset.kind = "warn";
    banner.textContent = "Hiring is frozen: spend is close to the cap, so no new agents join.";
  } else {
    banner.hidden = true;
  }
}

function reopenApproval() {
  approvalHiddenSeq = -1;
  shownApprovalSeq = -1;
  scheduleRender();
}

/** What a desk shows: the derived activity, or "meeting" while its agent sits in the lounge. */
function deskState(a, inMeeting) {
  if (a.activity !== "retired" && inMeeting.has(a.name)) return "meeting";
  return a.activity;
}

function bubbleHtml(bubble, v) {
  if (!bubble) return "";
  return `<span class="bubble" data-kind="${esc(bubble.kind)}"><span class="bubble-to">to ${esc(nameOf(v, bubble.to_id))}</span>${esc(bubble.subject)}</span>`;
}

function deskHtml(a, v, bubbles, inMeeting, { ceo = false, cubicle = false, lamp = null } = {}) {
  const state = deskState(a, inMeeting);
  const look = lookFor(a.id);
  const opts = { seed: a.id, shirt: swatchOf(a).shirt, delay: look.delay, lamp };
  const art = ceo ? ceoDeskSvg(state, opts) : workstationSvg(state, opts);
  const label = `${a.name}, ${words(a.role)}, ${ACTIVITY_LABEL[state]}${a.unread ? `, ${a.unread} unread` : ""}`;
  return `<button type="button" class="desk${cubicle ? " cubicle" : ""}${ceo ? " ceo" : ""}" data-id="${esc(a.id)}" data-activity="${esc(state)}"
      data-selected="${selectedId === a.id}" style="--d:-${look.delay}s" aria-label="${esc(label)}" aria-pressed="${selectedId === a.id}">
    ${bubbleHtml(bubbles[a.id], v)}
    ${cubicle ? `<span class="partition" aria-hidden="true"><span class="nameplate">${esc(a.name)}</span></span>` : ""}
    ${art}
    ${cubicle ? "" : `<span class="nameplate" aria-hidden="true">${esc(a.name)}</span>`}
    <span class="desk-state" aria-hidden="true">${esc(ACTIVITY_LABEL[state])}${a.unread ? ` · ${a.unread}` : ""}</span>
    <span class="tag" aria-hidden="true">${esc(a.name)} · ${esc(words(a.role))}</span>
  </button>`;
}

function ownerDeskHtml(v, bubbles, inMeeting, meeting) {
  const pend = ownerPending(v);
  const what = !pend ? "Watching" : pend.kind === "org_approval" ? "Approve the org" : "Your turn";
  const away = meeting && meeting.open;
  const art = workstationSvg(away ? "meeting" : "working", { seed: "owner", shirt: OWNER.shirt, owner: true, waiting: Boolean(pend), delay: 0.7 });
  return `<button type="button" class="desk owner" id="owner-desk" data-waiting="${pend ? "yes" : "no"}" aria-label="Your seat: ${esc(what)}">
    ${bubbleHtml(bubbles.owner, v)}
    ${art}
    <span class="nameplate" aria-hidden="true">You</span>
    <span class="desk-state" aria-hidden="true">${esc(away && !pend ? "In meeting" : what)}</span>
    <span class="tag" aria-hidden="true">You · owner</span>
  </button>`;
}

function wallHtml(v) {
  const k = kanban(v);
  const col = (key, title) => `<div class="kb-col" data-col="${key}">
      <p class="kb-head">${title}<span class="num">${k[key].length}</span></p>
      <ul>${k[key].slice(-3).map((c) => `<li title="${esc(c.title)}">${esc(c.title)}</li>`).join("")}</ul>
    </div>`;
  const memos = v.memos.slice(-3).reverse();
  return `
    <div class="kanban" role="group" aria-label="Task board: ${k.todo.length} to do, ${k.doing.length} doing, ${k.review.length} in review, ${k.done.length} done">
      ${col("todo", "To do")}${col("doing", "Doing")}${col("review", "Review")}${col("done", "Done")}
    </div>
    <span class="wall-item">${plantSvg()}</span>
    <span class="wall-item hang">${clockSvg()}</span>
    <button type="button" class="cork" id="cork" aria-label="Memo board: ${v.memos.length} memos. Open memos.">
      <span class="cork-head">Memos<span class="num">${v.memos.length}</span></span>
      ${memos.length ? memos.map((m) => `<span class="note" data-kind="${esc(m.kind)}">${esc(m.subject)}</span>`).join("") : `<span class="note empty-note">Nothing pinned yet</span>`}
    </button>
    <span class="wall-item">${shelfSvg()}</span>
    <span class="wall-item hang">${windowSvg()}</span>
    <span class="wall-item">${plantSvg()}</span>`;
}

function loungeHtml(v, meeting) {
  const open = meeting && meeting.open;
  const people = [];
  if (open) {
    const byName = new Map(Object.values(v.agents).map((a) => [a.name, a]));
    for (const n of meeting.participant_names) {
      const a = byName.get(n);
      people.push({ seed: a ? a.id : n, shirt: swatchOf(a).shirt, name: n });
    }
    people.push({ seed: "owner", shirt: OWNER.shirt, name: "You" });
  }
  const seats = Math.max(6, Math.min(10, people.length));
  const colors = ["#d7303a", "#2c7d99", "#e2b13c", "#5d8a2e", "#8e44ad", "#e67e22", "#3d6ee6", "#2f8f7f", "#b2533f", "#6a4bab"];
  let bags = "";
  for (let i = 0; i < seats; i++) {
    const ang = (-90 + (360 / seats) * i) * (Math.PI / 180);
    const x = Math.round(64 + 50 * Math.cos(ang) - 8);
    const y = Math.round(44 + 27 * Math.sin(ang) - 12);
    const p = people[i];
    bags += `<span class="seat" style="--x:${x};--y:${y}"${p ? ` title="${esc(p.name)}"` : ""}>${beanBagSvg(colors[i % colors.length], p || null)}</span>`;
  }
  const last = open && meeting.transcript.length ? meeting.transcript[meeting.transcript.length - 1] : null;
  const round = meeting && meeting.transcript.length ? meeting.transcript[meeting.transcript.length - 1].round : 0;
  const status = !meeting
    ? "Empty. The CEO calls meetings after planning, at the first working build and before delivery."
    : open
      ? `In session: ${meeting.agenda || words(meeting.trigger)}, round ${round || 1} of ${meeting.max_rounds || "?"}`
      : `Last meeting closed${meeting.decision ? `: ${meeting.decision}` : ""}`;
  return `<div class="zone lounge" data-open="${Boolean(open)}">
      <h3 class="sign">Meeting room</h3>
      <div class="lounge-floor">
        <span class="rug-round-wrap">${roundRugSvg(96, 48, "#8fbf8a", "#5e9a62")}</span>
        ${bags}
        ${last ? `<span class="bubble lounge-bubble"><span class="bubble-to">${esc(last.speaker === "owner" ? "You" : last.speaker)}</span>${esc(last.text)}</span>` : ""}
      </div>
      <p class="zone-note">${esc(status)}</p>
      <button type="button" class="pxbtn small" id="lounge-open">${ownerPending(v) && v.pending.kind === "meeting" ? "Take your turn" : "Open transcript"}</button>
    </div>`;
}

// ---------------------------------------------------------------- the living office

let scene = null; // iso/scene.js OfficeScene: the living office is the only floor view
let sceneJump = true; // next scene update snaps (reload, replay scrub)
let replaySpeed = 1;

/** The canvas shows when the scene is running; the flat floor is only a crash fallback. */
function applyFloorMode() {
  const iso = !!scene;
  $("stage").dataset.view = iso ? "iso" : "flat";
  $("iso").hidden = !iso;
  $("iso-ctl").hidden = !iso;
}

async function mountScene() {
  if (!$("iso") || scene) return; // a stale cached page without the canvas keeps the flat floor
  try {
    const { OfficeScene } = await import("./iso/scene.js");
    $("iso").hidden = false; // the scene measures it
    const reduced = !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
    scene = new OfficeScene($("iso"), {
      reducedMotion: reduced,
      onSelectAgent: (id) => selectAgent(id, { scroll: false }),
      onHover: showHover,
      onHotspot: (kind) => {
        if (kind === "memo_board") selectTab("memos", true);
        else if (kind === "meeting") selectTab("meeting", true);
        else if (kind === "owner") openActionItem();
        else if (kind === "kanban") selectTab("tasks", true);
      },
      onError: sceneFailed,
    });
    window.aicorpScene = scene; // for debugging from the browser console
    applyPrefsToScene();
    sceneJump = true;
  } catch (err) {
    sceneFailed(err);
    return;
  }
  applyFloorMode();
  scheduleRender();
}

/** The living office could not start or crashed: fall back to the flat floor for this page
 *  load only, so the page is never blank. A reload tries the living office again. */
function sceneFailed(err) {
  console.error("living office failed; showing the flat floor", err);
  if (scene) scene.destroy();
  scene = null;
  applyFloorMode();
  scheduleRender();
}

function renderScene(v) {
  const live = route.mode === "live";
  // live: the backlog arrives in a burst on load; walk only once the stream is quiet
  const jump = sceneJump || (live && !Number.isFinite(spokenAfter));
  scene.update(v, { jump, speed: live ? 1 : replaySpeed, sandboxes: extras.sandboxes });
  sceneJump = false;
  scene.setSelected(selectedId);
  scene.setFiles(extras.files ? extras.files.current : {});
  const where = { desk: "at the desk", meeting: "in the meeting", break: "in the break room", gone: "left" };
  const rows = Object.values(v.agents).map((a) => {
    const p = scene.places[a.id];
    return `<li>${esc(a.name)}, ${esc(words(a.role))}: ${esc(ACTIVITY_LABEL[a.activity] || a.activity)}${p ? ` (${where[p.where]})` : ""}</li>`;
  });
  $("floor-a11y").innerHTML = rows.join("") || "<li>Nobody is hired yet.</li>";
  $("iso").setAttribute("aria-label", `Office floor: ${Object.values(v.agents).filter((a) => a.status !== "retired").length} people`);
}

function renderStage(v, meeting, inMeeting) {
  if (scene) {
    renderScene(v);
    return;
  }
  $("wall").innerHTML = wallHtml(v);
  const { teams, annex } = seatingPlan(v.agents);
  const bubbles = recentBubbles(v);
  const lead = teams.find((t) => t.team === "leadership");
  const leadAgents = lead ? lead.agents : [];
  const ceo = leadAgents.find((a) => a.role === "ceo") || null;
  let html = "";

  // Leadership office: the CEO's big desk, any other leaders, and the owner's own seat.
  html += `<div class="zone rugged lead" style="--rug:${teamSwatch("leadership").rug};--rug-edge:${teamSwatch("leadership").rugEdge}">
    <h3 class="sign">CEO office</h3>
    <div class="desks">
      ${ceo ? deskHtml(ceo, v, bubbles, inMeeting, { ceo: true }) : `<p class="zone-note">The CEO joins as soon as the run starts.</p>`}
      ${leadAgents.filter((a) => a !== ceo).map((a) => deskHtml(a, v, bubbles, inMeeting)).join("")}
      <span class="owner-rug">${ownerDeskHtml(v, bubbles, inMeeting, meeting)}</span>
    </div>
  </div>`;

  html += loungeHtml(v, meeting);

  for (const t of teams) {
    if (t.team === "leadership") continue;
    const sw = teamSwatch(t.team);
    html += `<div class="zone rugged team-zone" style="--rug:${sw.rug};--rug-edge:${sw.rugEdge}">
      <h3 class="sign">${esc(words(t.team))}<span class="count">${t.agents.length}</span></h3>
      <div class="desks">${t.agents.map((a) => deskHtml(a, v, bubbles, inMeeting, { cubicle: true })).join("")}</div>
    </div>`;
  }

  const lamp = v.verdict ? (v.verdict.passed ? "pass" : "fail") : extras.testing ? "run" : null;
  html += `<div class="zone annex">
    <h3 class="sign" title="Reports to you, not the CEO">Independent<span class="sign-note">reports to you, not the CEO</span></h3>
    <div class="desks">${annex.length
      ? annex.map((a) => deskHtml(a, v, bubbles, inMeeting, { cubicle: true, lamp: a.role === "tester" ? lamp : null })).join("")
      : `<p class="zone-note">The tester and HR sit here once hired.</p>`}</div>
  </div>`;

  const n = extras.sandboxes;
  html += `<div class="zone server" data-on="${n > 0}">
    <h3 class="sign">Sandbox</h3>
    <div class="server-row"><span class="rack-wrap">${rackSvg(n)}</span><span class="rack-wrap">${rackSvg(Math.max(0, n - 4))}</span></div>
    <p class="zone-note"><span class="num">${n}</span> running</p>
  </div>`;

  html += `<div class="zone kitchen-zone" aria-hidden="true">
    <h3 class="sign">Break room</h3>
    <span class="kitchen-wrap">${kitchenSvg()}</span><span class="plant-wrap">${plantSvg()}</span>
  </div>`;

  $("floor").innerHTML = html;
}

function renderTeam(v, inMeeting) {
  const agents = Object.values(v.agents);
  TAB_TITLE.team = `Team · ${agents.length}`; // the drawer title (the rail badge shows the count too)
  if (openTab === "team") $("drawer-title").textContent = TAB_TITLE.team;
  const pend = ownerPending(v);
  const lastSent = {};
  for (const m of v.memos) lastSent[m.from_id] = m;
  $("team-list").innerHTML = agents.length
    ? agents.map((a, i) => {
      const state = deskState(a, inMeeting);
      const sel = selectedId === a.id;
      const m = lastSent[a.id];
      const line = state === "retired" ? "Retired"
        : pend && state !== "meeting" ? "Waiting for you"
          : state === "meeting" ? "In the meeting room"
            : m ? `To ${nameOf(v, m.to_id)}: ${m.subject}` : "No memos sent yet";
      const seen = extras.seen[a.id];
      const details = sel ? `<dl class="member-more">
          <div><dt>Team</dt><dd>${esc(words(a.team))}</dd></div>
          <div><dt>Reports to</dt><dd>${esc(a.reports_to || nameOf(v, a.parent_id))}</dd></div>
          <div><dt>Unread</dt><dd class="num">${a.unread}</dd></div>
        </dl>` : "";
      return `<li><button type="button" class="member" data-id="${esc(a.id)}" data-activity="${esc(state)}" aria-pressed="${sel}">
        <span class="member-face">${portraitSvg(a.id, swatchOf(a).shirt)}</span>
        <span class="member-main">
          <span class="member-top"><span class="member-name">${esc(a.name)}</span>${i < 9 ? `<kbd>${i + 1}</kbd>` : ""}</span>
          <span class="member-role">${esc(words(a.role))}${extras.models[a.id] ? ` · ${esc(extras.models[a.id])}` : ""}${a.protected ? " · independent" : ""}</span>
          <span class="member-chips"><span class="chip" data-activity="${esc(state)}">${esc(ACTIVITY_LABEL[state])}</span>${seen ? `<span class="ago num">${esc(ago(seen, extras.lastTs))}</span>` : ""}${a.unread ? `<span class="chip chip-line">${a.unread} unread</span>` : ""}</span>
          <span class="member-line">${esc(line)}</span>
          ${details}
        </span>
      </button></li>`;
    }).join("")
    : `<li class="empty">Nobody is hired yet. The CEO joins first, then proposes the team for you to approve.</li>`;
}

function renderFeed() {
  const items = extras.feed.slice(-40).reverse();
  const name = (id) => nameOf(snap, id);
  $("feed").innerHTML = items.length
    ? items.map((it) => `<li data-level="${feedLevel(it)}"><span class="mark" aria-hidden="true"></span><span class="feed-text">${esc(feedText(it, name))}</span><span class="feed-ago">${esc(ago(it.ts, extras.lastTs))}</span></li>`).join("")
    : `<li class="feed-empty">Waiting for the first event…</li>`;
}

let lastMeetingKey = "";
function renderMeeting(v) {
  const m = focusMeeting(v);
  const pend = v.pending;
  const seatOpen = route.mode === "live" && pend && pend.kind === "meeting" && !isEnded(v.status);
  const key = m ? `${m.id}:${m.transcript.length}:${m.open}:${seatOpen}` : `none:${seatOpen}`;
  if (key !== lastMeetingKey) {
    lastMeetingKey = key;
    const body = $("meeting-body");
    if (!m) {
      body.innerHTML = `<p class="empty">No meeting yet. The CEO calls meetings after planning, at the first working build and before delivery; you get a seat in each.</p>`;
    } else {
      const round = m.transcript.length ? m.transcript[m.transcript.length - 1].round : 0;
      const byName = new Map(Object.values(v.agents).map((a) => [a.name, a]));
      const lines = m.transcript.map((l) => {
        const me = l.speaker === "owner";
        const a = byName.get(l.speaker);
        return `<li class="line ${me ? "me" : ""}"><span class="line-face">${portraitSvg(me ? "owner" : a ? a.id : l.speaker, me ? OWNER.shirt : swatchOf(a).shirt)}</span><span class="line-main"><span class="who">${me ? "You" : esc(l.speaker)}</span><p>${esc(l.text)}</p></span></li>`;
      }).join("");
      const decision = m.decision ? `<div class="decision"><h4>Decision</h4><p>${esc(m.decision)}</p></div>` : "";
      body.innerHTML = `<header class="meeting-head">
          <h3>${esc(m.agenda || words(m.trigger))}</h3>
          <p class="meta">${esc(words(m.trigger))}, ${m.open ? `round ${round || 1} of ${m.max_rounds || "?"}` : "closed"}. With ${esc(m.participant_names.join(", "))} and you.</p>
        </header>
        <ol class="transcript">${lines || `<li class="empty">Waiting for the first speaker.</li>`}</ol>${decision}`;
      const list = body.querySelector(".transcript");
      list.scrollTop = list.scrollHeight;
    }
    $("say-form").hidden = !seatOpen;
  }
  if (seatOpen && renderMeeting.lastSeat !== pend.seq) {
    renderMeeting.lastSeat = pend.seq;
    selectTab("meeting");
  }
}

function treeHtml(nodes, v) {
  return `<ul class="tree">${nodes.map((n) => {
    const a = n.agent;
    return `<li><div class="node" data-activity="${esc(a.activity)}" data-protected="${a.protected}">
        <span class="node-face">${portraitSvg(a.id, swatchOf(a).shirt)}</span>
        <span class="node-main">
          <span class="node-name">${esc(a.name)} <span class="chip" data-activity="${esc(a.activity)}">${esc(ACTIVITY_LABEL[a.activity])}</span></span>
          <span class="node-role">${esc(words(a.role))}${a.status === "retired" ? ", retired" : ""}${a.protected ? ", independent" : ""}</span>
        </span>
      </div>${n.children.length ? treeHtml(n.children, v) : ""}</li>`;
  }).join("")}</ul>`;
}

function renderOrg(v) {
  const roots = buildOrgTree(v.agents);
  $("panel-org").innerHTML = roots.length
    ? `<div class="tree-root"><div class="node owner-node"><span class="node-face">${portraitSvg("owner", OWNER.shirt)}</span><span class="node-main"><span class="node-name">You</span><span class="node-role">owner and client</span></span></div>${treeHtml(roots, v)}</div>`
    : `<p class="empty">The org chart appears once the CEO is hired.</p>`;
}
function renderMemos(v) {
  const memos = v.memos.slice(-40).reverse();
  $("panel-memos").innerHTML = memos.length
    ? `<ol class="memos">${memos.map((m) => `<li data-read="${m.read}">
        <p class="memo-route"><strong>${esc(nameOf(v, m.from_id))}</strong> to <strong>${esc(nameOf(v, m.to_id))}</strong><span class="chip">${esc(m.kind)}</span>${m.read ? "" : `<span class="chip chip-line">unread</span>`}</p>
        <p class="memo-subject">${esc(m.subject)}</p></li>`).join("")}</ol>`
    : `<p class="empty">No memos yet. Agents pass tasks, questions and status here.</p>`;
}

function renderVerdict(v) {
  const el = $("verdict");
  const vd = v.verdict;
  const railBtn = $("rail-verdict");
  if (!vd) {
    railBtn.hidden = true;
    if (openTab === "verdict" && (v.event_count || 0) > 0) closeDrawer();
    return;
  }
  railBtn.hidden = false;
  railBtn.dataset.passed = String(Boolean(vd.passed));
  el.dataset.passed = String(Boolean(vd.passed));
  const scores = vd.scores && Object.keys(vd.scores).length
    ? `<ul class="scores">${Object.entries(vd.scores).map(([k, s]) => `<li><span class="score num">${esc(s)}/5</span>${esc(k)}</li>`).join("")}</ul>` : "";
  const checks = vd.checks && Object.keys(vd.checks).length
    ? `<p class="meta">${Object.entries(vd.checks).map(([k, c]) => `${esc(words(k))} ${c === 0 ? "ok" : esc(c)}`).join(", ")}</p>` : "";
  const fails = Array.isArray(vd.failures) && vd.failures.length
    ? `<ul class="fails">${vd.failures.map((f) => `<li>${esc(typeof f === "string" ? f : JSON.stringify(f))}</li>`).join("")}</ul>` : "";
  el.innerHTML = `<h3 class="window-title">${vd.passed ? "Tester verdict: passed" : "Tester verdict: failed"}</h3>
    <div class="window-body">
    <p class="meta">Attempt ${esc(vd.attempt ?? 1)}, ${esc(vd.kind || "code")} check${vd.exit_code !== undefined ? `, exit code ${esc(vd.exit_code)}` : ""}.</p>
    ${checks}${scores}${fails}</div>`;
}

function listHtml(items) {
  return Array.isArray(items) && items.length ? `<ul>${items.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : `<p class="empty">None given.</p>`;
}

function syncApproval(v) {
  const pend = v.pending;
  const want = route.mode === "live" && pend && pend.kind === "org_approval" && !isEnded(v.status) && approvalHiddenSeq !== pend.seq;
  const dlg = $("approval");
  if (!want) {
    dlg.hidden = true;
    shownApprovalSeq = -1;
    return;
  }
  if (shownApprovalSeq === pend.seq) return;
  shownApprovalSeq = pend.seq;
  const p = v.proposal || {};
  const roles = Array.isArray(p.roles) ? p.roles : [];
  $("approval-body").innerHTML = `
    <h3>Seats (${roles.length})</h3>
    <div class="table-scroll"><table class="roles"><thead><tr><th scope="col">Seat</th><th scope="col">Team</th><th scope="col">Tools</th></tr></thead>
      <tbody>${roles.map((r) => `<tr><th scope="row">${esc(r.name)}<span>${esc(words(r.role))}${r.can_hire ? ", can hire" : ""}</span></th>
        <td>${esc(words(r.team))}</td><td class="tools">${esc((r.tools || []).join(", "))}</td></tr>`).join("")}</tbody></table></div>
    <h3>Spec</h3><p class="spec">${esc(p.spec || "No spec given.")}</p>
    <h3>Acceptance criteria</h3>${listHtml(p.acceptance_criteria)}
    ${Array.isArray(p.rubric) && p.rubric.length ? `<h3>Rubric</h3>${listHtml(p.rubric)}` : ""}
    ${p.test_command ? `<h3>Test command</h3><p><code>${esc(p.test_command)}</code></p>` : ""}`;
  $("approval-note").value = "";
  dlg.hidden = false;
  dlg.querySelector(".window-body").scrollTop = 0;
  $("approve-btn").focus({ preventScroll: true });
}

// ---------------------------------------------------------------- tabs, selection, shortcuts

const TABS = ["runs", "connect", "library", "metrics", "settings", "team", "activity", "files", "tasks", "meeting", "org", "memos", "sandbox", "repo", "verdict"];
const COMPANY_TABS = ["runs", "connect", "library", "metrics", "settings"]; // work with or without a project open
const TAB_LOADERS = {
  runs: () => loadRuns(), connect: () => loadAccount(), library: () => loadLibrary(), metrics: () => loadMetrics(),
  settings: () => renderSettings(),
  files: () => loadFiles(true),
};
const TAB_TITLE = {
  runs: "Projects", connect: "Connect", library: "Company library", metrics: "Metrics", settings: "Settings",
  team: "Team", activity: "Activity", files: "Files", tasks: "Task board", meeting: "Meeting", org: "Org chart",
  memos: "Memos", sandbox: "Sandboxes", repo: "Project repo", verdict: "Tester verdict",
};
/** The verdict panel keeps its original id; every other panel is panel-<name>. */
const panelEl = (t) => $(t === "verdict" ? "verdict" : `panel-${t}`);
let openTab = null; // the drawer shows one panel at a time; null = closed, the floor is full width

/** Open the drawer on a panel. With toggle, clicking the open panel's rail button closes it. */
function selectTab(name, focus = false, { toggle = false } = {}) {
  if (!TABS.includes(name)) return;
  if (toggle && openTab === name) return closeDrawer();
  openTab = name;
  $("drawer").hidden = false;
  $("office").dataset.drawer = "open";
  $("drawer-title").textContent = TAB_TITLE[name];
  for (const t of TABS) {
    panelEl(t).hidden = t !== name;
    const btn = $(`rail-${t}`);
    btn.setAttribute("aria-pressed", String(t === name));
  }
  $("drawer").querySelector(".drawer-body").scrollTop = 0;
  if (TAB_LOADERS[name]) TAB_LOADERS[name]();
  rememberTab(name);
  if (focus) $("drawer-close").focus({ preventScroll: true });
}

/** The open panel lives in the URL hash (#team), so a reload or a shared link keeps it. */
function rememberTab(name) {
  try {
    history.replaceState(null, "", name ? `#${name}` : location.pathname + location.search);
  } catch {
    /* a sandboxed frame may refuse; the menu still works */
  }
}

function tabFromHash() {
  const name = location.hash.replace(/^#/, "");
  return TABS.includes(name) ? name : null;
}

function closeDrawer() {
  const was = openTab;
  openTab = null;
  $("drawer").hidden = true;
  $("office").dataset.drawer = "closed";
  for (const t of TABS) $(`rail-${t}`).setAttribute("aria-pressed", "false");
  rememberTab(null);
  const back = was && !$(`rail-${was}`).hidden ? $(`rail-${was}`) : $("rail-team");
  if (was) back.focus({ preventScroll: true });
}


// ---------------------------------------------------------------- V7: sandboxes and the project repo

const ownerLabel = (v, owner) =>
  !owner || owner === "shared" ? "Shared sandbox"
    : owner === "tester" ? "Tester (independent)"
      : (v.agents[owner] && v.agents[owner].name) || owner;

const short = (sha) => (typeof sha === "string" ? sha.slice(0, 7) : "");
const safeHref = (u) => (typeof u === "string" && /^https:\/\/[^\s"'<>]+$/.test(u) ? u : "");

function limitText(l) {
  if (!l || typeof l !== "object") return "";
  const bits = [];
  if (typeof l.cpus === "number") bits.push(`${l.cpus} CPU`);
  if (typeof l.memory_mb === "number") bits.push(`${l.memory_mb} MB memory`);
  if (typeof l.wall_s === "number") bits.push(`${l.wall_s}s per command`);
  if (typeof l.disk_mb === "number") bits.push(`${l.disk_mb} MB scratch`);
  return bits.join(" · ");
}

function renderSandbox(v) {
  const el = $("panel-sandbox");
  const list = Object.values(extras.sandbox || {});
  if (!list.length) {
    el.innerHTML = `<p class="empty">No sandbox has started in this run.</p>`;
    return;
  }
  const running = list.filter((e) => e.status === "running").length;
  const hits = list.reduce((n, e) => n + e.hits.length, 0);
  const host = list.some((e) => e.status === "running" && e.isolated === false);
  const rows = [...list].sort((a, b) => (a.status === "running" ? 0 : 1) - (b.status === "running" ? 0 : 1)).map((e) => {
    const isoChip = e.isolated === false
      ? `<span class="chip" data-activity="blocked" title="Agent code runs on this machine, not in a container">on this machine</span>`
      : `<span class="chip chip-line">${esc(e.kind || "sandbox")}</span>`;
    const stateChip = e.status === "running"
      ? `<span class="chip" data-activity="working">running</span>`
      : `<span class="chip" data-activity="retired">destroyed${e.reason ? `: ${esc(e.reason)}` : ""}</span>`;
    const lim = limitText(e.limits);
    const hitsHtml = e.hits.length
      ? `<ul class="sb-hits">${e.hits.map((h) => `<li>Hit the <strong>${esc(h.limit)}</strong> limit${h.ts ? ` <span class="ago">${esc(ago(h.ts, extras.lastTs))}</span>` : ""}</li>`).join("")}</ul>` : "";
    return `<li class="sb-card" data-status="${esc(e.status)}">
      <div class="sb-top"><strong>${esc(ownerLabel(v, e.owner))}</strong>${stateChip}${isoChip}</div>
      ${lim ? `<p class="hint">${esc(lim)}</p>` : ""}
            ${hitsHtml}
    </li>`;
  }).join("");
  el.innerHTML = `
    <p class="sb-sum"><strong>${running}</strong> running${hits ? ` · <span class="warn-text">${hits} limit hit${hits === 1 ? "" : "s"}</span>` : ""}</p>
    ${host ? `<p class="banner-line" data-kind="warn">Agent code runs on this computer, in the project folder: it can read your files and reach the network.</p>` : ""}
    <ul class="sb-list">${rows}</ul>
    <p class="hint">Each agent has its own sandbox and the tester always has a separate one. Commands run in the project folder on this computer. A sandbox is destroyed when its agent retires, when the run ends, or on the kill switch.</p>`;
}

function renderRepo(v) {
  const el = $("panel-repo");
  const r = extras.repo;
  if (!r) {
    el.innerHTML = `<p class="empty">No repository yet. The CEO creates one when the project starts.</p>`;
    return;
  }
  const href = safeHref(r.url);
  const verdict = v.verdict;
  const by = (id) => nameOf(v, id);
  const prs = Object.values(r.prs).sort((a, b) => b.number - a.number);
  const gate = (pr) => {
    if (pr.state === "merged") return `<span class="chip" data-activity="working">merged</span>`;
    if (!verdict) return `<span class="chip" data-activity="idle">waiting for the tester</span>`;
    return verdict.passed
      ? `<span class="chip" data-activity="working" title="The CEO can merge only if the tested files match this pull request">tester passed</span>`
      : `<span class="chip" data-activity="blocked">tester failed</span>`;
  };
  const prHtml = prs.length ? `<ul class="rp-list">${prs.map((pr) => `<li class="rp-card">
      <div class="sb-top"><strong>#${esc(pr.number)} ${esc(pr.title || pr.branch)}</strong>${gate(pr)}</div>
      <p class="hint">${esc(pr.branch)}${pr.head ? ` @ ${esc(short(pr.head))}` : ""}${pr.by ? ` · opened by ${esc(by(pr.by))}` : ""}${pr.state === "merged" && pr.mergedBy ? ` · merged by ${esc(by(pr.mergedBy))}` : ""}</p>
    </li>`).join("")}</ul>` : `<p class="empty">No pull requests yet.</p>`;
  const branches = Object.values(r.branches);
  const brHtml = branches.length ? `<ul class="rp-list">${branches.map((b) => `<li class="rp-row"><span>${esc(b.name)}</span>
      <span class="hint">${esc(b.pushes)} push${b.pushes === 1 ? "" : "es"}${b.sha ? ` · ${esc(short(b.sha))}` : ""}${b.by ? ` · ${esc(by(b.by))}` : ""}</span></li>`).join("")}</ul>` : `<p class="empty">No branches yet.</p>`;
  const denied = r.denied.length ? `<h3>Refused</h3><ul class="rp-list">${[...r.denied].reverse().slice(0, 6).map((d) => `<li class="rp-card" data-tone="warn">
      <strong>${esc(d.tool || "repo action")}</strong>${d.by ? ` <span class="hint">${esc(by(d.by))}</span>` : ""}
      <p class="hint">${esc(d.reason)}</p></li>`).join("")}</ul>` : "";
  el.innerHTML = `
    <div class="rp-head">
      <strong class="rp-name">${esc(r.name || "(repo)")}</strong>
      <span class="chip chip-line">${r.private ? "private" : "public"}</span>
      ${r.revoked ? `<span class="chip" data-activity="retired" title="${esc(r.revoked.reason || "")}">access revoked</span>` : `<span class="chip" data-activity="working">access open</span>`}
    </div>
    ${href ? `<p class="hint"><a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(href)}</a></p>` : ""}
    <p class="sb-sum"><strong>${esc(r.commits)}</strong> push${r.commits === 1 ? "" : "es"} this run${r.pushesLastHour ? ` · ${esc(r.pushesLastHour)} in the last hour` : ""}</p>
    <h3>Pull requests</h3>${prHtml}
    <h3>Branches</h3>${brHtml}
    ${denied}
    <p class="hint">Only builders and fixers write. The CEO merges only after the independent tester passes exactly what is in the pull request. The access token never enters a sandbox, and it is dropped when the run ends or on the kill switch.</p>`;
}

/** The Files panel: the run's folder (absolute path, open buttons), the files in it (from the
 *  server, refreshed as the team changes them) and who created, edited or deleted what. */
const filesUi = { data: null, plan: null, diff: null, loadedAt: "", loading: false, error: "" };

/** Changes when any folder event arrives (a commit, a delete to decide, an apply). */
function filesKey() {
  const f = extras.files;
  if (!f) return "0";
  return `${f.log.length}|${(f.waiting || []).length}|${f.applied ? f.applied.sha : ""}|${f.handedBack ? f.handedBack.sha : ""}`;
}

async function loadFiles(force = false) {
  if (!route.runId || filesUi.loading) return;
  const n = filesKey();
  if (!force && n === filesUi.loadedAt) return;
  filesUi.loading = true;
  try {
    filesUi.data = await api.runFiles(route.runId);
    filesUi.runId = route.runId;
    const d = filesUi.data;
    // What an apply would change: dry runs and existing folders (their branch).
    filesUi.plan = d && (d.dry_run || d.mode === "existing") ? await api.planned(route.runId) : null;
    filesUi.error = "";
  } catch (err) {
    filesUi.error = errorText(err);
  }
  filesUi.loadedAt = n; // also after an error: retry on the next change, not on every render
  filesUi.loading = false;
  if (openTab === "files") renderFiles(view(snap));
}

function renderFiles(v) {
  const el = $("panel-files");
  if (openTab !== "files" || !v) return;
  const f = extras.files;
  if (f && filesKey() !== filesUi.loadedAt) loadFiles();
  const d = filesUi.data;
  const by = (row) => (row.by && row.by !== "system" ? nameOf(v, row.by) : row.who || "System");
  const mode = d ? d.mode : "";
  const modeChip = { new: "new folder on your PC", existing: "copy of your folder", default: "AI Corp's own folder" }[mode] || "";
  const back = (f && f.handedBack) || (d && d.handed_back ? { branch: d.branch, sha: d.handed_back } : null);
  const dry = !!(d && d.dry_run);
  const chips = d ? [
    dry ? `<span class="chip chip-line" title="Nothing is written to your folder until you apply">dry run</span>` : "",
    d.delete_policy === "approval" ? `<span class="chip chip-line" title="The team asks before it deletes a file">deletes: ask first</span>` : "",
  ].join("") : "";
  const head = d ? `
    <div class="rp-head"><strong>${dry && mode === "new" ? "Staging folder" : "Project folder"}</strong>${modeChip ? `<span class="chip chip-line">${esc(modeChip)}</span>` : ""}${chips}</div>
    <p class="fl-root" title="Everything the team writes is inside this folder">${esc(d.root)}</p>
    ${mode === "existing" ? `<p class="hint">Your folder: <span class="fl-path">${esc(d.source)}</span>. The team's work comes back there as the branch <strong>${esc(d.branch)}</strong>${back ? ` (last handed back at ${esc(short(back.sha))})` : dry ? " when you apply it" : " when the run ends"}. Your files and current branch are never touched.</p>` : ""}
    ${dry && mode === "new" ? `<p class="hint">Dry run: the team works here first. <strong>Apply</strong> writes the work into <span class="fl-path">${esc(d.target)}</span>${d.applied ? ` (last applied at ${esc(short(d.applied))})` : " (nothing written there yet)"}.</p>` : ""}
    <div class="fl-actions">
      <button class="pxbtn small" type="button" data-fl="files">Open folder</button>
      <button class="pxbtn small" type="button" data-fl="vscode">Open in VS Code</button>
      ${dry && mode === "new" && d.applied ? `<button class="pxbtn small" type="button" data-fl="target">Open applied folder</button>` : ""}
      ${mode === "existing" && !dry ? `<button class="pxbtn small" type="button" data-fl="handback">Hand back now</button>` : ""}
      <button class="pxbtn small" type="button" data-fl="copy">Copy path</button>
    </div>` : `<p class="empty">${filesUi.error ? esc(filesUi.error) : "Loading the folder…"}</p>`;
  const waiting = d && Array.isArray(d.pending_deletes) ? d.pending_deletes : [];
  const deletes = waiting.length ? `<div class="fl-wait" role="region" aria-label="Deletes waiting for you">
      <h3>Deletes waiting for you (${waiting.length})</h3>
      <p class="hint">The team wanted to delete these. They are still in the folder until you approve.</p>
      <ul class="fl-log">${waiting.map((w) => `<li><span class="fl-path">${esc(w.path)}</span>
        <span class="fl-btns"><span class="hint">${esc(w.by || "System")}</span>
        <button class="pxbtn small" type="button" data-del="approve" data-path="${esc(w.path)}">Delete</button>
        <button class="pxbtn small" type="button" data-del="keep" data-path="${esc(w.path)}">Keep</button></span></li>`).join("")}</ul>
      ${waiting.length > 1 ? `<div class="fl-actions"><button class="pxbtn small" type="button" data-del="approve">Delete all</button><button class="pxbtn small" type="button" data-del="keep">Keep all</button></div>` : ""}
    </div>` : "";
  const plan = filesUi.plan;
  const applyLabel = mode === "existing" ? "Apply to my repo (make the branch)" : "Apply to my folder";
  const planned = plan && plan.applies ? `<h3>${dry ? "Planned changes" : "Not handed back yet"} (${plan.total})</h3>
      ${plan.total ? `<ul class="fl-log">${plan.changes.map((c) => `<li>
        <span><span class="fl-act" data-act="${esc(c.action)}">${esc(c.action)}</span> <button class="linkish fl-path" type="button" data-diff="${esc(c.path)}">${esc(c.path)}</button></span></li>`).join("")}</ul>
        ${plan.total > plan.changes.length ? `<p class="hint">Only the first ${plan.changes.length} are listed.</p>` : ""}
        ${filesUi.diff ? `<div class="fl-diff"><div class="rp-head"><strong class="fl-path">${esc(filesUi.diff.path)}</strong><button class="pxbtn small" type="button" data-fl="closediff">Close</button></div><pre>${diffHtml(filesUi.diff.text)}</pre></div>` : ""}
        ${dry ? `<div class="fl-actions"><button class="pxbtn primary small" type="button" data-fl="apply">${applyLabel}</button></div>` : ""}`
      : `<p class="empty">${dry ? "Nothing to apply: your folder is up to date." : "Everything is handed back."}</p>`}` : "";
  const files = d && Array.isArray(d.files) ? d.files : [];
  const tree = files.length ? `<ul class="fl-tree">${files.map((x) => `<li data-hidden="${x.hidden ? "true" : "false"}"${x.hidden ? ' title="Kept out of the team\'s context and never committed"' : ""}>
      <span class="fl-path">${esc(x.path)}</span><span class="hint">${esc(sizeText(x.size))}</span></li>`).join("")}</ul>
      ${d.truncated ? `<p class="hint">Only the first ${files.length} files are listed.</p>` : ""}
      ${d.skipped && d.skipped.length ? `<p class="hint">Not listed: ${esc(d.skipped.slice(0, 6).join(", "))}${d.skipped.length > 6 ? "…" : ""}</p>` : ""}`
    : `<p class="empty">No files yet.</p>`;
  const log = f && f.log.length ? `<ul class="fl-log">${[...f.log].reverse().slice(0, 60).map((r) => `<li>
      <span><span class="fl-act" data-act="${esc(r.action)}">${esc(r.action)}</span> <span class="fl-path">${esc(r.path)}</span></span>
      <span class="hint">${esc(by(r))}${r.ts ? ` · ${esc(ago(r.ts))}` : ""}</span></li>`).join("")}</ul>` : `<p class="empty">Nothing changed yet.</p>`;
  el.innerHTML = `${head}${deletes}${planned}<h3>Changes</h3>${log}<h3>Files (${files.length})</h3>${tree}`;
  el.querySelectorAll("[data-fl]").forEach((b) => b.addEventListener("click", () => fileAction(b)));
  el.querySelectorAll("[data-del]").forEach((b) => b.addEventListener("click", () => deleteAction(b)));
  el.querySelectorAll("[data-diff]").forEach((b) => b.addEventListener("click", () => showDiff(b.dataset.diff)));
}

/** A unified diff, escaped, with added and removed lines marked for colour. */
function diffHtml(text) {
  return String(text || "(no text changes)").split("\n").map((line) => {
    const kind = line.startsWith("+") && !line.startsWith("+++") ? "add"
      : line.startsWith("-") && !line.startsWith("---") ? "del" : line.startsWith("@@") ? "hunk" : "";
    return kind ? `<span data-diff-line="${kind}">${esc(line)}</span>` : esc(line);
  }).join("\n");
}

async function showDiff(path) {
  if (!route.runId || !path) return;
  try {
    const res = await api.fileDiff(route.runId, path);
    filesUi.diff = { path, text: res.diff };
  } catch (err) {
    toast(errorText(err), "error");
  }
  if (openTab === "files") renderFiles(view(snap));
}

async function deleteAction(btn) {
  if (!route.runId) return;
  const approve = btn.dataset.del === "approve";
  const paths = btn.dataset.path ? [btn.dataset.path] : null;
  btn.disabled = true;
  try {
    const res = await api.decideDeletes(route.runId, paths, approve);
    const what = res.paths.length === 1 ? res.paths[0] : `${res.paths.length} files`;
    toast(approve ? `Deleted ${what}.` : `Kept ${what}.`);
  } catch (err) {
    toast(errorText(err), "error");
  }
  await loadFiles(true);
  renderRail(view(snap));
}

function sizeText(n) {
  const b = Number(n) || 0;
  return b < 1024 ? `${b} B` : b < 1048576 ? `${(b / 1024).toFixed(1)} KB` : `${(b / 1048576).toFixed(1)} MB`;
}

async function fileAction(btn) {
  const what = btn.dataset.fl;
  const d = filesUi.data;
  if (!d || !route.runId) return;
  if (what === "copy") {
    try {
      await navigator.clipboard.writeText(d.root);
      toast("Folder path copied.");
    } catch {
      toast("Copy the path from the box above.", "error");
    }
    return;
  }
  if (what === "closediff") {
    filesUi.diff = null;
    renderFiles(view(snap));
    return;
  }
  btn.disabled = true;
  try {
    if (what === "apply") {
      const res = await api.applyWork(route.runId);
      toast(res.skipped ? `Nothing applied: ${res.skipped}.` : res.unchanged ? "Already up to date."
        : res.branch ? `Handed back as branch ${res.branch}.` : `Applied ${res.total} change${res.total === 1 ? "" : "s"} to ${res.target}.`);
      filesUi.diff = null;
      loadFiles(true);
    } else if (what === "target") {
      const res = await api.openFolder(route.runId, "files", true);
      toast(`Opened in ${res.opened}.`);
    } else if (what === "handback") {
      const res = await api.handBack(route.runId);
      toast(res.skipped ? `Nothing handed back: ${res.skipped}.` : res.unchanged ? `Branch ${res.branch} is already up to date.` : `Handed back as branch ${res.branch}.`);
      loadFiles(true);
    } else {
      const res = await api.openFolder(route.runId, what);
      toast(`Opened in ${res.opened}.`);
    }
  } catch (err) {
    toast(errorText(err), "error");
  }
  btn.disabled = false;
}

/** A tiny envelope flies from the sender's desk to the receiver's desk for each new memo
 *  (live runs only; nothing when motion is reduced). Purely cosmetic: the state is the log. */
let memosSeen = null;
function flyMail(v) {
  const memos = Array.isArray(v.memos) ? v.memos : [];
  if (memosSeen === null || route.mode !== "live" || memos.length < memosSeen) {
    memosSeen = memos.length;
    return;
  }
  const fresh = memos.slice(memosSeen);
  memosSeen = memos.length;
  if (!fresh.length || window.matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  const stage = $("stage");
  const sr = stage.getBoundingClientRect();
  const at = (el) => {
    const r = el.getBoundingClientRect();
    return { x: Math.round(r.left - sr.left + r.width / 2 - 9), y: Math.round(r.top - sr.top + r.height * 0.35) };
  };
  for (const m of fresh.slice(-5)) {
    const a = document.querySelector(`.desk[data-id="${CSS.escape(String(m.from_id))}"]`);
    const b = document.querySelector(`.desk[data-id="${CSS.escape(String(m.to_id))}"]`)
      || (m.to_id === "owner" ? $("owner-desk") : null);
    if (!a || !b || a === b) continue;
    const from = at(a);
    const to = at(b);
    const el = document.createElement("span");
    el.className = "mail";
    el.setAttribute("aria-hidden", "true");
    stage.appendChild(el);
    const anim = el.animate(
      [
        { transform: `translate(${from.x}px, ${from.y}px)` },
        { transform: `translate(${(from.x + to.x) / 2}px, ${Math.min(from.y, to.y) - 26}px)`, offset: 0.5 },
        { transform: `translate(${to.x}px, ${to.y}px)` },
      ],
      { duration: 1100, easing: "steps(14, end)" },
    );
    anim.onfinish = () => el.remove();
    anim.oncancel = () => el.remove();
  }
}

/** Small counts and lamps on the rail so nothing needs to stay open to be noticed. */
function renderRail(v) {
  const badge = (key, text, tone = "") => {
    const el = $(`rail-${key}-badge`);
    el.hidden = !text;
    el.textContent = text || "";
    el.dataset.tone = tone;
  };
  const agents = Object.values(v.agents || {});
  badge("team", agents.length ? String(agents.length) : "");
  const pend = ownerPending(v);
  badge("meeting", pend && pend.kind === "meeting" ? "!" : "", "attention");
  badge("memos", v.memos && v.memos.length ? String(v.memos.length) : "");
  const k = kanban(v);
  badge("tasks", k.doing.length + k.review.length ? String(k.doing.length + k.review.length) : "");
  // The Files panel's last load is fresher once a run has ended (its stream stops), else the stream.
  const panelDeletes = filesUi.data && filesUi.runId === route.runId ? filesUi.data.pending_deletes : null;
  const waitingDeletes = Array.isArray(panelDeletes) ? panelDeletes.length
    : extras.files && Array.isArray(extras.files.waiting) ? extras.files.waiting.length : 0;
  badge("files", waitingDeletes ? String(waitingDeletes) : "", "attention"); // deletes waiting for the owner
  const sbs = Object.values(extras.sandbox || {});
  const repo = extras.repo;
  const hasSandbox = sbs.length > 0;
  const hasRepo = Boolean(repo && (repo.name || repo.denied.length || repo.revoked));
  $("rail-sandbox").hidden = !hasSandbox;
  $("rail-repo").hidden = !hasRepo;
  const loaded = (v.event_count || 0) > 0; // before the first events arrive a deep link must stay open
  if (loaded && !hasSandbox && openTab === "sandbox") closeDrawer();
  if (loaded && !hasRepo && openTab === "repo") closeDrawer();
  const running = sbs.filter((e) => e.status === "running").length;
  const hits = sbs.reduce((n, e) => n + e.hits.length, 0);
  badge("sandbox", hits ? "!" : running ? String(running) : "", hits ? "warn" : "");
  const openPrs = repo ? Object.values(repo.prs).filter((p) => p.state === "open").length : 0;
  badge("repo", repo && repo.denied.length && !openPrs ? "!" : openPrs ? String(openPrs) : "", repo && repo.denied.length ? "warn" : "");
  $("rail-meeting").dataset.attention = String(Boolean(pend && pend.kind === "meeting"));
}

function selectAgent(id, { scroll = true } = {}) {
  selectedId = selectedId === id ? null : id;
  render();
  if (selectedId && scroll) {
    const card = document.querySelector(`.member[data-id="${CSS.escape(selectedId)}"]`);
    const desk = document.querySelector(`.desk[data-id="${CSS.escape(selectedId)}"]`);
    if (desk) desk.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "smooth" });
    if (card) card.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
}

function openActionItem() {
  const v = snap;
  if (!v.pending || isEnded(v.status)) return;
  if (v.pending.kind === "org_approval") reopenApproval();
  else {
    selectTab("meeting");
    $("say-text").focus();
  }
}

function bindOfficeControls() {
  for (const t of TABS) {
    $(`rail-${t}`).addEventListener("click", () => selectTab(t, false, { toggle: true }));
  }
  bindPromptBar();
  bindAccount();
  $("drawer-close").addEventListener("click", closeDrawer);
  $("rail").addEventListener("keydown", (e) => {
    const keys = ["ArrowDown", "ArrowUp", "Home", "End"];
    if (!keys.includes(e.key)) return;
    const btns = TABS.map((t) => $(`rail-${t}`)).filter((b) => !b.hidden);
    const i = btns.indexOf(document.activeElement);
    if (i < 0) return;
    e.preventDefault();
    const j = e.key === "Home" ? 0 : e.key === "End" ? btns.length - 1
      : (i + (e.key === "ArrowDown" ? 1 : btns.length - 1)) % btns.length;
    btns[j].focus();
  });
  $("tb-org").addEventListener("click", () => selectTab("org", true));
  $("tb-items").addEventListener("click", openActionItem);

  // Delegated clicks on re-rendered content.
  document.addEventListener("click", (e) => {
    const desk = e.target.closest(".desk[data-id], .member[data-id]");
    if (desk) return selectAgent(desk.dataset.id, { scroll: !e.target.closest(".member") });
    if (e.target.closest("#owner-desk")) return openActionItem();
    if (e.target.closest("#cork")) return selectTab("memos", true);
    if (e.target.closest("#lounge-open")) {
      selectTab("meeting", true);
      if (seatOpenNow()) $("say-text").focus();
    }
  });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      // One layer per press: the kill confirmation first, then a selection, then the panel.
      if (!$("kill-confirm").hidden) {
        $("kill-confirm").hidden = true;
        return;
      }
      if (!$("keys").hidden) {
        closeKeys();
        return;
      }
      if (!selectedId && openTab) {
        closeDrawer();
        return;
      }
      if (selectedId) {
        if (scene && scene.following === selectedId) scene.follow(null);
        selectedId = null;
        scheduleRender();
      }
      return;
    }
    const tag = (e.target && e.target.tagName) || "";
    if (e.ctrlKey || e.metaKey || e.altKey || ["INPUT", "TEXTAREA", "SELECT"].includes(tag)) return;
    if (e.key === "n" || e.key === "N") {
      e.preventDefault();
      setPromptMode("new");
      $("pb-text").focus();
      return;
    }
    if (!$("keys").hidden) return;
    const hotkeys = {
      "?": () => openKeys(),
      ",": () => selectTab("settings", true),
      t: () => route.mode !== "lobby" && selectTab("tasks", true, { toggle: true }),
      f: () => selectedId && toggleFollow(),
      l: () => cycleLight(),
      "+": () => scene && scene.zoomBy(1),
      "=": () => scene && scene.zoomBy(1),
      "-": () => scene && scene.zoomBy(-1),
      0: () => scene && scene.fit(),
    };
    const hk = hotkeys[e.key.length === 1 ? e.key.toLowerCase() : e.key];
    if (hk) {
      e.preventDefault();
      hk();
      return;
    }
    if (/^[1-9]$/.test(e.key)) {
      const a = Object.values(snap.agents)[Number(e.key) - 1];
      if (a) {
        e.preventDefault();
        selectAgent(a.id);
      }
    }
  });
}

// ---------------------------------------------------------------- task board

function renderTasks(v) {
  const k = kanban(v);
  const total = k.todo.length + k.doing.length + k.review.length + k.done.length;
  const col = (key, title, hint) => `<section class="tk-col" data-col="${key}" aria-label="${title}: ${k[key].length}">
      <h3 class="tk-head"><span>${title}</span><span class="num">${k[key].length}</span></h3>
      ${k[key].length ? `<ul>${[...k[key]].reverse().map((c) => {
        const who = v.agents[c.to_id];
        const face = who ? `<span class="tk-face">${portraitSvg(who.id, swatchOf(who).shirt)}</span>` : "";
        return `<li><button type="button" class="tk-card" ${who ? `data-agent="${esc(who.id)}"` : ""} title="${esc(c.title)}">
          <span class="tk-title">${esc(c.title)}</span>
          <span class="tk-who">${face}${esc(who ? who.name : nameOf(v, c.to_id))}</span>
        </button></li>`;
      }).join("")}</ul>` : `<p class="tk-empty">${hint}</p>`}
    </section>`;
  $("panel-tasks").innerHTML = total
    ? `<div class="tk-board">
        ${col("todo", "To do", "Nothing waiting.")}
        ${col("doing", "Doing", "Nobody has picked up a task yet.")}
        ${col("review", "Review", "Nothing handed back yet.")}
        ${col("done", "Done", "Done when the tester passes the work.")}
      </div>
      <p class="hint">Built from task memos: a task is <em>doing</em> once its owner has read it, in <em>review</em> once they report back, and <em>done</em> when the tester passes the work. Click a card to find that person on the floor.</p>`
    : `<p class="empty">No tasks yet. They appear here as the CEO and leads hand out work.</p>`;
}

// ---------------------------------------------------------------- the person card and hover card

const PLACE_TEXT = { desk: "At their desk", meeting: "In the meeting room", break: "In the break room", gone: "Leaving the office" };

function renderAgentCard(v) {
  const card = $("agent-card");
  const a = selectedId && v.agents[selectedId];
  if (!a || !scene) {
    card.hidden = true;
    return;
  }
  const p = scene.places[a.id];
  const sent = [...v.memos].reverse().find((m) => m.from_id === a.id);
  const got = [...v.memos].reverse().find((m) => m.to_id === a.id);
  const following = scene.following === a.id;
  const state = a.status === "retired" ? "retired" : a.activity;
  card.hidden = false;
  card.innerHTML = `
    <div class="ac-top">
      <span class="ac-face">${portraitSvg(a.id, swatchOf(a).shirt)}</span>
      <div class="ac-id">
        <p class="ac-name">${esc(a.name)}</p>
        <p class="ac-role">${esc(words(a.role))} · ${esc(words(a.team))}${a.protected ? " · independent" : ""}</p>
      </div>
      <button class="pxbtn small ac-x" type="button" data-ac="close" aria-label="Deselect ${esc(a.name)}">×</button>
    </div>
    <p class="ac-state"><span class="chip" data-activity="${esc(state)}">${esc(ACTIVITY_LABEL[state] || state)}</span> ${p ? esc(PLACE_TEXT[p.where] || "") : ""}${extras.models[a.id] ? ` · <span class="hint">${esc(extras.models[a.id])}</span>` : ""}</p>
    <dl class="ac-facts">
      ${sent ? `<div><dt>Last sent</dt><dd>To ${esc(nameOf(v, sent.to_id))}: ${esc(sent.subject || sent.kind)}</dd></div>` : ""}
      ${got ? `<div><dt>Last received</dt><dd>From ${esc(nameOf(v, got.from_id))}: ${esc(got.subject || got.kind)}</dd></div>` : ""}
    </dl>
    <div class="row ac-actions">
      <button class="pxbtn small" type="button" data-ac="follow" aria-pressed="${following}">${following ? "Stop following" : "Follow"}</button>
      <button class="pxbtn small" type="button" data-ac="team">Details</button>
      ${a.unread ? `<span class="chip chip-line">${a.unread} unread</span>` : ""}
    </div>`;
}

function toggleFollow() {
  if (!scene || !selectedId) return;
  scene.follow(scene.following === selectedId ? null : selectedId);
  scheduleRender();
}

function bindAgentCard() {
  $("agent-card").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-ac]");
    if (!btn) return;
    const what = btn.dataset.ac;
    if (what === "close") {
      if (scene && scene.following === selectedId) scene.follow(null);
      selectedId = null;
      scheduleRender();
    } else if (what === "follow") {
      toggleFollow();
    } else if (what === "team") {
      selectTab("team", false);
      const card = document.querySelector(`.member[data-id="${CSS.escape(selectedId)}"]`);
      if (card) card.scrollIntoView({ block: "nearest" });
    }
  });
  $("panel-tasks").addEventListener("click", (e) => {
    const c = e.target.closest(".tk-card[data-agent]");
    if (!c) return;
    selectedId = c.dataset.agent;
    if (scene) scene.follow(selectedId);
    scheduleRender();
  });
}

/** The little card that follows the pointer over the floor. */
function showHover(hit, at) {
  const card = $("hover-card");
  if (!hit || !at) {
    card.hidden = true;
    return;
  }
  let html;
  if (hit.agent) {
    const a = hit.agent.agent || {};
    const p = hit.agent.place || {};
    const state = a.status === "retired" ? "retired" : a.activity;
    html = `<strong>${esc(hit.agent.name)}</strong> <span class="hint">${esc(words(hit.agent.role || ""))}</span>
      <span class="hc-line"><span class="chip" data-activity="${esc(state || "idle")}">${esc(ACTIVITY_LABEL[state] || state || "")}</span> ${esc(PLACE_TEXT[p.where] || "")}</span>
      ${selectedId === hit.agent.id ? "" : `<span class="hc-tip">Click to select · double-click to follow</span>`}`;
  } else {
    html = esc(hit.label || "");
  }
  card.innerHTML = html;
  card.hidden = false;
  const pad = 14;
  const w = card.offsetWidth;
  const h = card.offsetHeight;
  const x = Math.min(at.x + pad, window.innerWidth - w - 8);
  const y = at.y + pad + h > window.innerHeight - 8 ? at.y - h - pad : at.y + pad;
  card.style.transform = `translate(${Math.round(x)}px, ${Math.round(y)}px)`;
}

// ---------------------------------------------------------------- settings: light, floor, sound

const LIGHT_ORDER = ["auto", "dawn", "day", "dusk", "night"];
const LIGHT_NAME = { auto: "Clock", dawn: "Dawn", day: "Day", dusk: "Dusk", night: "Night" };
let lightTimer = 0;

function applyPrefsToScene() {
  if (!scene) return;
  scene.setLight(lightFor(currentPhase(prefs.light)));
  scene.setDisplay({ names: prefs.names, bubbles: prefs.bubbles, pet: prefs.pet, idleLife: prefs.idleLife });
  clearTimeout(lightTimer);
  if (prefs.light === "auto") {
    // follow the clock: look again at the next minute
    lightTimer = setTimeout(() => {
      applyPrefsToScene();
      if (openTab === "settings") renderSettings();
    }, msToNextCheck());
  }
}

function setPref(key, value) {
  prefs = { ...prefs, [key]: value };
  savePrefs(prefs);
  applyPrefsToScene();
  renderSettings();
}

function cycleLight() {
  const next = LIGHT_ORDER[(LIGHT_ORDER.indexOf(prefs.light) + 1) % LIGHT_ORDER.length];
  setPref("light", next);
  toast(next === "auto" ? `Light: follows your clock (${currentPhase("auto")} now)` : `Light: ${LIGHT_NAME[next].toLowerCase()}`);
}

function renderSettings() {
  for (const b of $("set-light").querySelectorAll("[data-light]")) {
    b.setAttribute("aria-checked", String(b.dataset.light === prefs.light));
  }
  $("set-light-now").textContent = prefs.light === "auto"
    ? `Following your clock: it is ${currentPhase("auto")} in the office now.`
    : "Fixed. Choose Clock to follow the time of day.";
  $("set-names").checked = prefs.names;
  $("set-bubbles").checked = prefs.bubbles;
  $("set-idle").checked = prefs.idleLife;
  $("set-pet").checked = prefs.pet;
  $("set-sounds").checked = prefs.sounds;
}

function bindSettings() {
  $("set-light").addEventListener("click", (e) => {
    const b = e.target.closest("[data-light]");
    if (b) setPref("light", b.dataset.light);
  });
  const boxes = { "set-names": "names", "set-bubbles": "bubbles", "set-idle": "idleLife", "set-pet": "pet", "set-sounds": "sounds" };
  for (const [id, key] of Object.entries(boxes)) {
    $(id).addEventListener("change", (e) => setPref(key, e.target.checked));
  }
  $("set-sound-test").addEventListener("click", () => chime("attention"));
  $("set-keys").addEventListener("click", openKeys);
  $("keys-close").addEventListener("click", closeKeys);
  $("keys").addEventListener("click", (e) => {
    if (e.target === $("keys")) closeKeys();
  });
}

let keysReturn = null;
function openKeys() {
  keysReturn = document.activeElement;
  $("keys").hidden = false;
  $("keys-close").focus({ preventScroll: true });
}
function closeKeys() {
  $("keys").hidden = true;
  if (keysReturn && keysReturn.focus) keysReturn.focus({ preventScroll: true });
  keysReturn = null;
}

// Chimes: only for live news (never the backlog on load, never a replay).
const heard = { memos: -1, pending: null, status: null };
function chimeFor(v) {
  if (route.mode !== "live" || !Number.isFinite(spokenAfter)) {
    heard.memos = v.memos.length;
    heard.pending = v.pending ? v.pending.seq ?? v.pending.kind : null;
    heard.status = v.status;
    return;
  }
  const pend = ownerPending(v);
  const pendKey = pend ? pend.seq ?? pend.kind : null;
  let tune = null;
  if (isEnded(v.status) && heard.status && !isEnded(heard.status)) tune = v.status === "finished" ? "finished" : "failed";
  else if (pendKey !== null && pendKey !== heard.pending) tune = "attention";
  else if (heard.memos >= 0 && v.memos.length > heard.memos) tune = "memo";
  heard.memos = v.memos.length;
  heard.pending = pendKey;
  heard.status = v.status;
  if (tune && prefs.sounds) chime(tune);
}

// ---------------------------------------------------------------- voice (optional)

let voice = null;
let spokenAfter = Infinity; // speak meeting lines with seq > this (set once the backlog is in)

async function initVoice() {
  try {
    const cfg = await api.voiceConfig();
    const mod = await import("./voice/voice.js");
    const support = mod.voiceSupport();
    const wantStt = cfg.stt === "browser" && support.stt;
    const wantTts = cfg.tts === "browser" && support.tts;
    if (!wantStt && !wantTts) {
      $("voice-hint").textContent = "Voice is off for this browser; type your line instead.";
      return;
    }
    voice = mod.createVoice(cfg, {
      // Only while a meeting seat waits for the owner (no stray recordings, no 409s).
      canListen: () => seatOpenNow(),
      onTranscript(text, isFinal) {
        if (!seatOpenNow()) return;
        $("say-text").value = text;
        if (isFinal && text.trim()) sendSay({ text: text.trim(), source: "voice" });
      },
      onListening(on) {
        const b = $("ptt-btn");
        b.setAttribute("aria-pressed", String(on));
        b.textContent = on ? "Listening…" : "Hold to talk";
      },
      onError(message) {
        toast(`Voice: ${message}`, "error");
      },
    });
    if (wantStt) {
      $("ptt-btn").hidden = false;
      $("voice-hint").textContent = `Hold the button, or hold ${cfg.push_to_talk_key || "Space"} outside the text box, and speak.`;
      voice.bindPushToTalk($("ptt-btn"), document);
    }
    if (wantTts) {
      $("mute-wrap").hidden = false;
      $("mute").addEventListener("change", (e) => safeVoice(() => voice.setMuted(e.target.checked)));
    }
  } catch (err) {
    voice = null;
    console.warn("voice unavailable:", err);
    $("ptt-btn").hidden = true;
    $("mute-wrap").hidden = true;
    $("voice-hint").textContent = "Voice is not available here; type your line instead.";
  }
}

function safeVoice(fn) {
  if (!voice) return;
  try {
    fn();
  } catch (err) {
    console.warn("voice call failed:", err);
  }
}

function speakNew() {
  if (!voice || !Number.isFinite(spokenAfter)) return;
  const lines = linesToSpeak(snap, spokenAfter);
  for (const l of lines) safeVoice(() => voice.speak(l.speaker, l.text));
  if (lines.length) spokenAfter = lines[lines.length - 1].seq;
}

// ---------------------------------------------------------------- live mode

function seatOpenNow() {
  const v = snap;
  return route.mode === "live" && v.pending !== null && v.pending.kind === "meeting" && !isEnded(v.status);
}

async function sendSay(body) {
  const later = $("skip-later").checked;
  const ok = await act(() => api.say(route.runId, { ...body, skip_meetings: later }));
  if (ok) {
    $("say-text").value = "";
    $("say-form").hidden = true;
  }
}

function initLive() {
  // Backlog arrives in a burst; once the stream is quiet for a moment, later meeting lines
  // are new and get spoken.
  let quiet = null;
  const markQuiet = () => {
    clearTimeout(quiet);
    quiet = setTimeout(() => {
      if (!Number.isFinite(spokenAfter)) spokenAfter = snap.last_seq;
    }, 700);
  };
  stream = openStream(route.runId, 0, {
    onEvent(ev) {
      snap = reduce(snap, ev);
      extras = reduceExtras(extras, ev);
      speakNew();
      markQuiet();
      scheduleRender();
    },
    onEnd() {
      if (!Number.isFinite(spokenAfter)) spokenAfter = snap.last_seq;
      scheduleRender();
    },
    onConnection(state) {
      const c = $("bar-conn");
      c.hidden = state === "open" || state === "closed";
      c.textContent = state === "retrying" ? "Reconnecting…" : "";
    },
  });
  markQuiet();

  $("kill").addEventListener("click", () => {
    $("kill-confirm").hidden = false;
    $("kill-no").focus();
  });
  $("kill-no").addEventListener("click", () => {
    $("kill-confirm").hidden = true;
    $("kill").focus();
  });
  $("kill-yes").addEventListener("click", async () => {
    $("kill-confirm").hidden = true;
    await act(() => api.kill(route.runId, "killed from the office UI"), "Kill switch engaged. Agents stop at their next step.", { force: true });
  });

  $("approve-btn").addEventListener("click", () => decide(true));
  $("reject-btn").addEventListener("click", () => decide(false));
  $("approval-later").addEventListener("click", () => {
    approvalHiddenSeq = snap.pending ? snap.pending.seq : -1;
    $("approval").hidden = true;
    scheduleRender();
  });

  $("say-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const text = $("say-text").value.trim();
    if (text) sendSay({ text, source: "text" });
  });
  $("skip-btn").addEventListener("click", () => sendSay({ skip: true }));
  initVoice();
}

async function decide(approved) {
  const note = $("approval-note").value.trim();
  $("approve-btn").disabled = $("reject-btn").disabled = true;
  const ok = await act(() => api.approve(route.runId, approved, note), approved ? "Approved. The CEO is hiring." : "Rejected.");
  $("approve-btn").disabled = $("reject-btn").disabled = false;
  if (ok) {
    approvalHiddenSeq = snap.pending ? snap.pending.seq : -1;
    $("approval").hidden = true;
  }
}

// ---------------------------------------------------------------- replay mode

function renderReplayBar() {
  const n = replayEvents.length;
  const range = $("replay-range");
  range.max = String(n);
  range.value = String(frame);
  const ev = frame > 0 ? replayEvents[frame - 1] : null;
  $("replay-label").textContent = ev
    ? `Event ${frame} of ${n}: ${ev.type} (seq ${ev.seq})`
    : `Start of the run (${n} events)`;
  $("replay-play").textContent = playTimer ? "Pause" : frame >= n ? "Restart" : "Play";
  $("replay-play").setAttribute("aria-label", playTimer ? "Pause" : "Play");
}

function seek(k, { jump = true } = {}) {
  frame = clampFrame(k, replayEvents.length);
  sceneJump = sceneJump || jump; // a scrub snaps; playing walks
  snap = frames[frame];
  extras = extraFrames[frame];
  scheduleRender();
}

function stopPlay() {
  clearInterval(playTimer);
  playTimer = null;
}

function startPlay() {
  if (frame >= replayEvents.length) seek(0);
  const rate = parseInt($("replay-speed").value, 10) || 12;
  replaySpeed = Math.max(1, rate / 12);
  stopPlay();
  playTimer = setInterval(() => {
    if (frame >= replayEvents.length) {
      stopPlay();
      scheduleRender();
      return;
    }
    seek(frame + 1, { jump: false });
  }, 1000 / rate);
  scheduleRender();
}

async function initReplay() {
  $("bar-replay").hidden = false;
  $("replay").hidden = false;
  document.body.classList.add("replaying");
  try {
    const events = await api.events(route.runId);
    replayEvents = events.slice().sort((a, b) => a.seq - b.seq);
  } catch (err) {
    toast(errorText(err), "error");
    replayEvents = [];
  }
  // frames[k] = fold of the first k events; reduce() shares structure, so this is cheap.
  frames = [initialState()];
  extraFrames = [initialExtras()];
  for (const ev of replayEvents) {
    frames.push(reduce(frames[frames.length - 1], ev));
    extraFrames.push(reduceExtras(extraFrames[extraFrames.length - 1], ev));
  }
  seek(replayEvents.length);
  $("replay-range").addEventListener("input", (e) => {
    stopPlay();
    seek(parseInt(e.target.value, 10));
  });
  $("replay-play").addEventListener("click", () => (playTimer ? (stopPlay(), scheduleRender()) : startPlay()));
  $("replay-speed").addEventListener("change", () => playTimer && startPlay());
}

// ---------------------------------------------------------------- boot

function boot() {
  $("brand-mark").innerHTML = buildingSvg("mark").replace('class="px building"', 'class="px building mini-mark"');
  // One page: the office. With no project open (the lobby) only the company panels show.
  $("office").hidden = false;
  if (route.mode === "lobby") {
    for (const t of TABS) if (!COMPANY_TABS.includes(t)) $(`rail-${t}`).hidden = true;
    $("office").dataset.lobby = "true";
  }
  bindOfficeControls();
  bindAgentCard();
  bindSettings();
  renderSettings();
  loadAccount(); // connections decide whether the prompt bar can start a project
  loadLibrary(); // fills the prompt bar's template picker
  const hashTab = tabFromHash();
  if (hashTab) selectTab(hashTab);
  $("iso-in").addEventListener("click", () => scene && scene.zoomBy(1));
  $("iso-out").addEventListener("click", () => scene && scene.zoomBy(-1));
  $("iso-fit").addEventListener("click", () => scene && scene.fit());
  render();
  mountScene();
  if (route.mode === "live") initLive();
  else if (route.mode === "replay") initReplay();
  else $("pb-text").focus({ preventScroll: true });
}

boot();
