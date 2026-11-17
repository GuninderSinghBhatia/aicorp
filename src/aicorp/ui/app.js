// The office UI. Run state comes ONLY from reduce() over the event stream (live) or the
// event backlog (replay); see docs/event-stream.md. REST is used for the run list,
// actions and the voice config, never for org, memos, spend or snapshots.

import { initialState, reduce, view } from "./state.js";
import { api, errorText } from "./api.js";
import { openStream } from "./live.js";
import {
  buildOrgTree, clampFrame, costRows, esc, focusMeeting, isEnded, linesToSpeak, nameOf,
  parseRoute, recentBubbles, seatingPlan, statusLabel, usd, words,
} from "./office.js";

const $ = (id) => document.getElementById(id);
const route = parseRoute(location.search);

let snap = initialState(); // raw reducer state; view(snap) is what we draw
let frames = null; // replay: frames[k] = state after the first k events
let replayEvents = [];
let frame = 0;
let playTimer = null;
let stream = null;
let renderQueued = false;
let approvalHiddenSeq = -1; // pending seq the owner chose to "review later"
let shownApprovalSeq = -1;
let busyAction = false;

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

const initials = (name) =>
  String(name || "?").split(/[_\s-]+/).filter(Boolean).slice(0, 2).map((w) => w[0]).join("").toUpperCase() || "?";

// ---------------------------------------------------------------- home

async function loadRuns() {
  const list = $("run-list");
  try {
    const runs = await api.runs();
    if (!runs.length) {
      list.innerHTML = `<li class="empty">No runs yet. Start one above.</li>`;
      return;
    }
    list.innerHTML = runs.map((r) => {
      const ended = isEnded(r.status);
      const id = encodeURIComponent(r.run_id);
      const when = r.created_at ? new Date(r.created_at).toLocaleString() : "";
      return `<li class="run-item" data-status="${esc(r.status)}">
        <div class="run-main">
          <a class="run-goal" href="?run=${id}">${esc(r.goal)}</a>
          <p class="run-meta"><span class="pill" data-status="${esc(r.status)}">${esc(statusLabel(r.status, r.killed))}</span>
          <span>${esc(usd(r.spent_usd))} of ${esc(usd(r.cap_usd))}</span><span>${esc(words(r.template))}</span><span>${esc(when)}</span></p>
        </div>
        <div class="run-actions">
          <a class="btn ghost" href="?run=${id}">${ended ? "Open" : "Enter office"}</a>
          ${ended ? `<a class="btn ghost" href="?replay=${id}">Replay</a>` : ""}
        </div>
      </li>`;
    }).join("");
  } catch (err) {
    list.innerHTML = `<li class="empty">${esc(errorText(err))}</li>`;
  }
}

function initHome() {
  $("home").hidden = false;
  loadRuns();
  setInterval(loadRuns, 5000);
  $("new-run-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const goal = $("goal").value.trim();
    const budget = parseFloat($("budget").value);
    if (!goal) return;
    $("start-btn").disabled = true;
    try {
      const res = await api.startRun(goal, Number.isFinite(budget) ? budget : 0);
      location.search = `?run=${encodeURIComponent(res.run_id)}`;
    } catch (err) {
      toast(errorText(err), "error");
      $("start-btn").disabled = false;
    }
  });
}

// ---------------------------------------------------------------- office rendering

function render() {
  const v = view(snap);
  renderBar(v);
  renderFloor(v);
  renderMeeting(v);
  renderOrg(v);
  renderCosts(v);
  renderMemos(v);
  renderVerdict(v);
  syncApproval(v);
  if (route.mode === "replay") renderReplayBar();
}

function renderBar(v) {
  $("bar-run").hidden = false;
  $("bar-goal").textContent = v.goal || "Connecting to the run…";
  $("bar-goal").title = v.goal;
  const st = $("bar-status");
  st.textContent = statusLabel(v.status, v.killed);
  st.dataset.status = v.killed && !isEnded(v.status) ? "halted" : v.status;
  $("bar-spend").hidden = false;
  const ratio = v.cap_usd > 0 ? v.spent_usd / v.cap_usd : 0;
  $("bar-spend-text").textContent = `${usd(v.spent_usd)} of ${usd(v.cap_usd)}`;
  const fill = $("bar-spend-fill");
  fill.style.width = `${Math.min(100, ratio * 100).toFixed(1)}%`;
  fill.dataset.level = ratio >= 1 ? "over" : ratio >= 0.8 ? "high" : "ok";
  const kill = $("kill");
  if (route.mode === "live") {
    kill.hidden = false;
    const done = isEnded(v.status);
    kill.disabled = done || v.killed;
    kill.textContent = v.killed ? "Killed" : done ? "Run ended" : "Kill run";
    if (kill.disabled) $("kill-confirm").hidden = true;
  }
  const banner = $("banner");
  const pend = v.pending;
  if (route.mode === "live" && pend && pend.kind === "org_approval" && approvalHiddenSeq === pend.seq) {
    banner.hidden = false;
    banner.innerHTML = `The CEO's org proposal is waiting for you. <button class="linkish" id="banner-review" type="button">Review it</button>`;
    $("banner-review").onclick = () => {
      approvalHiddenSeq = -1;
      shownApprovalSeq = -1;
      scheduleRender();
    };
  } else if (v.status === "failed" || v.status === "halted") {
    banner.hidden = false;
    banner.innerHTML = `Run ${esc(v.status)}${v.failure_reason ? `: ${esc(v.failure_reason)}` : ""}.`;
  } else if (v.hiring_frozen && !isEnded(v.status)) {
    banner.hidden = false;
    banner.textContent = "Hiring is frozen: spend is close to the cap, so no new agents join.";
  } else {
    banner.hidden = true;
  }
}

function deskHtml(a, bubble, v) {
  const unread = a.unread > 0 ? `<span class="unread" title="${a.unread} unread memo${a.unread === 1 ? "" : "s"}">${a.unread}</span>` : "";
  const bub = bubble
    ? `<div class="bubble" data-kind="${esc(bubble.kind)}"><span class="bubble-to">to ${esc(nameOf(v, bubble.to_id))}</span>${esc(bubble.subject)}</div>`
    : "";
  return `<div class="desk" data-activity="${esc(a.activity)}" data-id="${esc(a.id)}">
    ${bub}
    <div class="seat"><span class="avatar">${esc(initials(a.name))}</span><span class="lamp" aria-hidden="true"></span></div>
    <div class="plate">
      <span class="plate-name">${esc(a.name)}${unread}</span>
      <span class="plate-role">${esc(words(a.role))}</span>
      <span class="plate-state">${esc(a.activity)}</span>
    </div>
  </div>`;
}

function ownerDeskHtml(v, bubble) {
  const waiting = v.pending && !isEnded(v.status);
  const what = !waiting ? "" : v.pending.kind === "org_approval" ? "Approve the org" : "Your turn to speak";
  const bub = bubble
    ? `<div class="bubble"><span class="bubble-to">to ${esc(nameOf(v, bubble.to_id))}</span>${esc(bubble.subject)}</div>`
    : "";
  return `<div class="desk owner" data-waiting="${waiting ? "yes" : "no"}">
    ${bub}
    <div class="seat"><span class="avatar">You</span><span class="lamp" aria-hidden="true"></span></div>
    <div class="plate">
      <span class="plate-name">You</span>
      <span class="plate-role">owner</span>
      <span class="plate-state">${esc(what || "watching")}</span>
    </div>
  </div>`;
}

function renderFloor(v) {
  const { teams, annex } = seatingPlan(v.agents);
  const bubbles = recentBubbles(v);
  const owner = ownerDeskHtml(v, bubbles.owner);
  const hasLeadership = teams.some((t) => t.team === "leadership");
  let html = `<div class="wing">`;
  if (!hasLeadership) {
    html += `<div class="room leadership"><h3 class="sign">Leadership</h3><div class="desks">${owner}</div></div>`;
  }
  for (const t of teams) {
    const desks = t.agents.map((a) => deskHtml(a, bubbles[a.id], v)).join("");
    const extra = t.team === "leadership" ? owner : "";
    html += `<div class="room ${t.team === "leadership" ? "leadership" : ""}">
      <h3 class="sign">${esc(words(t.team))}<span class="count">${t.agents.length}</span></h3>
      <div class="desks">${extra}${desks}</div></div>`;
  }
  if (!Object.keys(v.agents).length) {
    html += `<div class="room empty-room"><p>Nobody is hired yet. The CEO joins as soon as the run starts.</p></div>`;
  }
  html += `</div>`;
  if (annex.length) {
    html += `<div class="annex"><h3 class="sign">Independent<span class="sign-note">reports to you, not the CEO</span></h3>
      <div class="desks">${annex.map((a) => deskHtml(a, bubbles[a.id], v)).join("")}</div></div>`;
  }
  $("floor").innerHTML = html;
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
      const lines = m.transcript.map((l) => {
        const me = l.speaker === "owner";
        return `<li class="line ${me ? "me" : ""}"><span class="who">${me ? "You" : esc(l.speaker)}</span><p>${esc(l.text)}</p></li>`;
      }).join("");
      const decision = m.decision
        ? `<div class="decision"><h4>Decision</h4><p>${esc(m.decision)}</p></div>` : "";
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
    const ratio = a.budget_usd > 0 ? Math.min(1, a.spent_usd / a.budget_usd) : 0;
    return `<li><div class="node" data-activity="${esc(a.activity)}" data-protected="${a.protected}">
        <span class="dot" aria-hidden="true"></span>
        <span class="node-name">${esc(a.name)}</span>
        <span class="node-role">${esc(words(a.role))}${a.status === "retired" ? ", retired" : ""}</span>
        <span class="node-money">${esc(usd(a.spent_usd))} / ${esc(usd(a.budget_usd))}</span>
        <span class="mini" aria-hidden="true"><span style="width:${(ratio * 100).toFixed(1)}%"></span></span>
      </div>${n.children.length ? treeHtml(n.children, v) : ""}</li>`;
  }).join("")}</ul>`;
}

function renderOrg(v) {
  const roots = buildOrgTree(v.agents);
  $("panel-org").innerHTML = roots.length
    ? `<div class="tree-root"><div class="node owner-node"><span class="node-name">You</span><span class="node-role">owner</span></div>${treeHtml(roots, v)}</div>`
    : `<p class="empty">The org chart appears once the CEO is hired.</p>`;
}

function renderCosts(v) {
  const { rows, ratio } = costRows(v);
  const pct = (ratio * 100).toFixed(1);
  $("panel-costs").innerHTML = `
    <div class="cost-total">
      <p class="big">${esc(usd(v.spent_usd))}</p>
      <p class="meta">spent of a ${esc(usd(v.cap_usd))} cap (${pct}%)</p>
      <span class="meter wide" aria-hidden="true"><span style="width:${Math.min(100, ratio * 100).toFixed(1)}%" data-level="${ratio >= 1 ? "over" : ratio >= 0.8 ? "high" : "ok"}"></span></span>
      <p class="freeze" data-on="${v.hiring_frozen}">${v.hiring_frozen ? "Hiring frozen" : "Hiring open"}</p>
    </div>
    <table class="costs">
      <thead><tr><th scope="col">Agent</th><th scope="col">Spent</th><th scope="col">Budget</th></tr></thead>
      <tbody>${rows.map((r) => `<tr data-over="${r.over}"><th scope="row">${esc(r.name)}<span>${esc(words(r.team))}</span></th>
        <td>${esc(usd(r.spent_usd))}</td><td>${esc(usd(r.budget_usd))}</td></tr>`).join("") || `<tr><td colspan="3" class="empty">No agents yet.</td></tr>`}</tbody>
    </table>`;
}

function renderMemos(v) {
  const memos = v.memos.slice(-40).reverse();
  $("panel-memos").innerHTML = memos.length
    ? `<ol class="memos">${memos.map((m) => `<li data-read="${m.read}">
        <p class="memo-route"><strong>${esc(nameOf(v, m.from_id))}</strong> to <strong>${esc(nameOf(v, m.to_id))}</strong><span class="kind">${esc(m.kind)}</span>${m.read ? "" : `<span class="unread-tag">unread</span>`}</p>
        <p class="memo-subject">${esc(m.subject)}</p></li>`).join("")}</ol>`
    : `<p class="empty">No memos yet.</p>`;
}

function renderVerdict(v) {
  const el = $("verdict");
  const vd = v.verdict;
  if (!vd) {
    el.hidden = true;
    return;
  }
  el.hidden = false;
  el.dataset.passed = String(Boolean(vd.passed));
  const scores = vd.scores && Object.keys(vd.scores).length
    ? `<ul class="scores">${Object.entries(vd.scores).map(([k, s]) => `<li><span class="score">${esc(s)}/5</span>${esc(k)}</li>`).join("")}</ul>` : "";
  const checks = vd.checks && Object.keys(vd.checks).length
    ? `<p class="meta">${Object.entries(vd.checks).map(([k, c]) => `${esc(words(k))} ${c === 0 ? "ok" : esc(c)}`).join(", ")}</p>` : "";
  const fails = Array.isArray(vd.failures) && vd.failures.length
    ? `<ul class="fails">${vd.failures.map((f) => `<li>${esc(typeof f === "string" ? f : JSON.stringify(f))}</li>`).join("")}</ul>` : "";
  el.innerHTML = `<h3>${vd.passed ? "Tester verdict: passed" : "Tester verdict: failed"}</h3>
    <p class="meta">Attempt ${esc(vd.attempt ?? 1)}, ${esc(vd.kind || "code")} check${vd.exit_code !== undefined ? `, exit code ${esc(vd.exit_code)}` : ""}.</p>
    ${checks}${scores}${fails}`;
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
    <table class="roles"><thead><tr><th scope="col">Seat</th><th scope="col">Team</th><th scope="col">Budget</th><th scope="col">Tools</th></tr></thead>
      <tbody>${roles.map((r) => `<tr><th scope="row">${esc(r.name)}<span>${esc(words(r.role))}${r.can_hire ? ", can hire" : ""}</span></th>
        <td>${esc(words(r.team))}</td><td>${esc(usd(r.budget_usd))}</td><td class="tools">${esc((r.tools || []).join(", "))}</td></tr>`).join("")}</tbody></table>
    <h3>Spec</h3><p class="spec">${esc(p.spec || "No spec given.")}</p>
    <h3>Acceptance criteria</h3>${listHtml(p.acceptance_criteria)}
    ${Array.isArray(p.rubric) && p.rubric.length ? `<h3>Rubric</h3>${listHtml(p.rubric)}` : ""}
    ${p.test_command ? `<h3>Test command</h3><p><code>${esc(p.test_command)}</code></p>` : ""}`;
  $("approval-note").value = "";
  dlg.hidden = false;
  dlg.querySelector(".dialog").scrollTop = 0;
  $("approve-btn").focus({ preventScroll: true });
}

// ---------------------------------------------------------------- tabs

function selectTab(name) {
  for (const t of ["meeting", "org", "costs", "memos"]) {
    $(`tab-${t}`).setAttribute("aria-selected", String(t === name));
    $(`panel-${t}`).hidden = t !== name;
  }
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
  $("kill-no").addEventListener("click", () => ($("kill-confirm").hidden = true));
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

function seek(k) {
  frame = clampFrame(k, replayEvents.length);
  snap = frames[frame];
  scheduleRender();
}

function stopPlay() {
  clearInterval(playTimer);
  playTimer = null;
}

function startPlay() {
  if (frame >= replayEvents.length) seek(0);
  const rate = parseInt($("replay-speed").value, 10) || 12;
  stopPlay();
  playTimer = setInterval(() => {
    if (frame >= replayEvents.length) {
      stopPlay();
      scheduleRender();
      return;
    }
    seek(frame + 1);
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
  for (const ev of replayEvents) frames.push(reduce(frames[frames.length - 1], ev));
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
  for (const t of ["meeting", "org", "costs", "memos"]) $(`tab-${t}`).addEventListener("click", () => selectTab(t));
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      $("kill-confirm").hidden = true;
    }
  });
  if (route.mode === "home") {
    initHome();
    return;
  }
  $("office").hidden = false;
  render();
  if (route.mode === "live") initLive();
  else initReplay();
}

boot();
