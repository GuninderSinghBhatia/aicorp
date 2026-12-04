// Listening in (docs/agent-voice-and-meetings.md). The office's event stream carries no
// agent chatter: meeting lines and memo `say` lines arrive without their words. Opening a
// room (a meeting, or the team chat) streams that room alone from
// /api/runs/{id}/rooms/{room}/stream; closing it closes the connection. Meetings run the
// same whether anyone listens or not, and past rooms replay from their transcript.

export const TEAM_ROOM = "team";

const enc = encodeURIComponent;
export const roomsUrl = (runId) => `/api/runs/${enc(runId)}/rooms`;
export const transcriptUrl = (runId, roomId) => `${roomsUrl(runId)}/${enc(roomId)}/transcript`;
export const roomStreamUrl = (runId, roomId, afterSeq) =>
  `${roomsUrl(runId)}/${enc(roomId)}/stream?after_seq=${Math.max(0, Number(afterSeq) || 0)}`;

/** Which room to show when the meeting panel opens: the meeting whose seat waits for the
 *  owner, else a meeting in session, else the newest meeting, else the team chat. */
export function defaultRoom(rooms, pending) {
  const list = Array.isArray(rooms) ? rooms : [];
  const seat = pending && pending.kind === "meeting" && pending.payload ? pending.payload.meeting_id : null;
  if (seat && list.some((r) => r.id === seat)) return seat;
  const live = list.find((r) => r.kind === "meeting" && r.live);
  if (live) return live.id;
  const newest = list.find((r) => r.kind === "meeting");
  return newest ? newest.id : TEAM_ROOM;
}

/** A line should be read aloud only if the owner turned voice on, the server allows it,
 *  and the line arrived live (not from the backlog). */
export function shouldSpeak(line, { voicePref, playback, live }) {
  return Boolean(voicePref && playback !== "off" && live && line && line.text && line.speaker !== "owner");
}

/** Display name for a speaker: "Maya (planner)", "You" for the owner. */
export function speakerLabel(line) {
  if (!line || line.speaker === "owner") return "You";
  const p = line.persona_name || line.speaker;
  return p && p !== line.speaker ? `${p} (${line.speaker})` : String(line.speaker || "");
}

/**
 * One open room at a time. listen(runId, roomId, {live}) loads the transcript, then (live
 * runs only) streams new lines. handlers: {onChange(state), onLine(line), onClosed()}.
 * state = {runId, roomId, lines, loading, closed, error}.
 */
export function createRoomListener(handlers, deps = {}) {
  const fetchJson = deps.fetchJson || (async (url) => {
    const res = await fetch(url, { headers: { Accept: "application/json" } });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  });
  const Source = deps.EventSource || globalThis.EventSource;
  let es = null;
  let token = 0;
  let state = { runId: null, roomId: null, lines: [], loading: false, closed: false, error: null };

  const emit = () => handlers.onChange && handlers.onChange(state);
  const closeSource = () => {
    if (es) es.close();
    es = null;
  };

  async function listen(runId, roomId, { live = true } = {}) {
    if (state.runId === runId && state.roomId === roomId) return;
    stop();
    const mine = ++token;
    state = { runId, roomId, lines: [], loading: true, closed: false, error: null };
    emit();
    let lines = [];
    try {
      lines = await fetchJson(transcriptUrl(runId, roomId));
    } catch (err) {
      if (mine !== token) return;
      state = { ...state, loading: false, error: String(err && err.message || err) };
      emit();
      return;
    }
    if (mine !== token) return;
    state = { ...state, lines: Array.isArray(lines) ? lines : [], loading: false };
    emit();
    if (!live || !Source) return;
    const after = state.lines.length ? state.lines[state.lines.length - 1].seq : 0;
    es = new Source(roomStreamUrl(runId, roomId, after));
    es.addEventListener("line", (msg) => {
      if (mine !== token) return;
      let line;
      try {
        line = JSON.parse(msg.data);
      } catch {
        return;
      }
      if (!line || state.lines.some((l) => l.seq === line.seq)) return;
      state = { ...state, lines: [...state.lines, line] };
      handlers.onLine && handlers.onLine(line);
      emit();
    });
    const finish = () => {
      if (mine !== token) return;
      closeSource();
      state = { ...state, closed: true };
      handlers.onClosed && handlers.onClosed();
      emit();
    };
    es.addEventListener("closed", finish);
    es.addEventListener("end", finish);
  }

  function stop() {
    token += 1;
    closeSource();
    if (state.roomId !== null) {
      state = { runId: null, roomId: null, lines: [], loading: false, closed: false, error: null };
      emit();
    }
  }

  return { listen, stop, get state() { return state; } };
}
