// Browser voice for meetings. FROZEN exports (Phase 0); stream S3 implements.
// Speech to text for the owner (push to talk) and text to speech for agents' meeting lines,
// both with the Web Speech API. No audio reaches the aicorp server: recognised text goes to
// the API as POST /api/runs/{id}/say {"text", "source": "voice"} (the caller does that).
// NOTE: the browser's own recogniser may not be local — Chrome and Edge stream microphone
// audio to the vendor's cloud speech service. Text to speech stays in the browser.
// Every function must degrade gracefully when the browser lacks an API (return false /
// no-op), so the office UI works without voice.
//
// This module makes no network calls. Browser APIs are looked up on globalThis when they
// are used, so tests can install fakes.

const PITCH_MIN = 0.8;
const PITCH_MAX = 1.3;
const RATE_MIN = 0.9;
const RATE_MAX = 1.15;
const DEFAULT_KEY = "Space";
const DEFAULT_LANG = "en-US";

const STT_ERRORS = {
  "not-allowed": "Microphone permission denied. Allow microphone access for this page to talk.",
  "service-not-allowed": "Speech recognition is blocked by the browser. Allow microphone access or type instead.",
  "audio-capture": "No microphone found. Plug one in or type instead.",
  "no-speech": "No speech heard. Hold the talk button and speak.",
  network: "Speech recognition could not reach the browser's speech service. Check the connection or type instead.",
  "language-not-supported": "Speech recognition does not support this language.",
  "bad-grammar": "Speech recognition failed (bad grammar).",
};

function recognitionCtor() {
  try {
    const g = globalThis;
    const C = g.SpeechRecognition || g.webkitSpeechRecognition;
    return typeof C === "function" ? C : null;
  } catch {
    return null;
  }
}

function synthesis() {
  try {
    const s = globalThis.speechSynthesis;
    if (!s || typeof s.speak !== "function") return null;
    if (typeof globalThis.SpeechSynthesisUtterance !== "function") return null;
    return s;
  } catch {
    return null;
  }
}

/** {stt: bool, tts: bool} — what this browser supports. */
export function voiceSupport() {
  return { stt: recognitionCtor() !== null, tts: synthesis() !== null };
}

// FNV-1a 32-bit: stable across sessions and browsers.
function hashName(name) {
  let h = 0x811c9dc5;
  for (let i = 0; i < name.length; i++) {
    h ^= name.charCodeAt(i);
    h = Math.imul(h, 0x01000193) >>> 0;
  }
  return h >>> 0;
}

function round2(x) {
  return Math.round(x * 100) / 100;
}

function clamp(x, lo, hi) {
  return Math.min(hi, Math.max(lo, x));
}

function speakerKey(speaker) {
  return String(speaker == null ? "" : speaker).trim();
}

/** Stable per-speaker voice settings {pitch, rate} from config.voices or a name hash. */
export function voiceFor(config, speaker) {
  const name = speakerKey(speaker);
  const voices = config && typeof config.voices === "object" && config.voices ? config.voices : {};
  const hint = voices[name] || voices[name.toLowerCase()];
  if (hint && typeof hint === "object") {
    const pitch = Number(hint.pitch);
    const rate = Number(hint.rate);
    if (Number.isFinite(pitch) && Number.isFinite(rate)) {
      // Web Speech limits: pitch 0..2, rate 0.1..10.
      return { pitch: clamp(pitch, 0, 2), rate: clamp(rate, 0.1, 10) };
    }
  }
  const h = hashName(name.toLowerCase());
  const pitchSteps = Math.round((PITCH_MAX - PITCH_MIN) / 0.05); // 10
  const rateSteps = Math.round((RATE_MAX - RATE_MIN) / 0.05); // 5
  return {
    pitch: round2(PITCH_MIN + (h % (pitchSteps + 1)) * 0.05),
    rate: round2(RATE_MIN + ((h >>> 8) % (rateSteps + 1)) * 0.05),
  };
}

function safeCall(fn, ...args) {
  if (typeof fn !== "function") return;
  try {
    fn(...args);
  } catch (err) {
    try {
      globalThis.console?.error?.("voice handler failed", err);
    } catch {
      /* ignore */
    }
  }
}

function isTypingTarget(target) {
  // Text fields, and controls Space activates (buttons, links, summaries, role=button):
  // push-to-talk must never take Space away from them (V4 review).
  if (!target) return false;
  if (target.isContentEditable) return true;
  const tag = String(target.tagName || "").toUpperCase();
  if (["INPUT", "TEXTAREA", "SELECT", "BUTTON", "A", "SUMMARY"].includes(tag)) return true;
  const role = typeof target.getAttribute === "function" ? target.getAttribute("role") : null;
  return ["button", "link", "checkbox", "switch", "tab", "menuitem"].includes(String(role || ""));
}

function keyMatches(event, key) {
  if (!event) return false;
  if (event.code === key || event.key === key) return true;
  return key === "Space" && event.key === " ";
}

/**
 * Create the voice controller.
 * config: VoiceConfig JSON from GET /api/voice/config.
 * handlers: {onTranscript(text, isFinal), onListening(bool), onError(message),
 *            canListen() -> bool (optional: false refuses to start listening)}.
 * Returns {
 *   startListening(): bool,      // push-to-talk pressed
 *   stopListening(): void,       // released; the final transcript arrives via onTranscript
 *   speak(speaker, text): void,  // queue an agent's line (each speaker keeps one voice)
 *   cancelSpeech(): void,        // stop and clear the queue
 *   setMuted(bool): void,
 *   bindPushToTalk(element, keyTarget): () => void  // wires mouse/touch + key; returns unbind
 * }
 */
export function createVoice(config, handlers) {
  const cfg = config && typeof config === "object" ? config : {};
  const h = handlers && typeof handlers === "object" ? handlers : {};
  const lang = typeof cfg.lang === "string" && cfg.lang ? cfg.lang : DEFAULT_LANG;
  const pttKey = typeof cfg.push_to_talk_key === "string" && cfg.push_to_talk_key
    ? cfg.push_to_talk_key
    : DEFAULT_KEY;
  const sttOff = cfg.stt === "off";
  const ttsOff = cfg.tts === "off";

  const emitError = (msg) => safeCall(h.onError, msg);

  // ---- speech to text (push to talk) ----
  let rec = null; // active recognition session
  let listening = false;
  let finalText = "";
  let interimText = "";

  function finishSession(session) {
    if (session !== rec) return; // a stale session (already finished)
    rec = null;
    const text = (finalText + " " + interimText).replace(/\s+/g, " ").trim();
    finalText = "";
    interimText = "";
    const wasListening = listening;
    listening = false;
    if (text) safeCall(h.onTranscript, text, true);
    if (wasListening) safeCall(h.onListening, false);
  }

  function startListening() {
    // Optional handlers.canListen(): the caller says whether listening makes sense now
    // (the office UI: only while a meeting seat waits for the owner).
    if (typeof h.canListen === "function") {
      let allowed = true;
      try {
        allowed = h.canListen() !== false;
      } catch {
        allowed = false; // a broken guard never opens the microphone
      }
      if (!allowed) return false;
    }
    if (sttOff) {
      emitError("Voice input is turned off.");
      return false;
    }
    const Ctor = recognitionCtor();
    if (!Ctor) {
      emitError("Speech to text is not supported in this browser. Type instead.");
      return false;
    }
    if (rec) return listening; // already pressed (or still finishing)
    let session;
    try {
      session = new Ctor();
      session.lang = lang;
      session.continuous = true;
      session.interimResults = true;
      session.maxAlternatives = 1;
    } catch (err) {
      emitError("Speech recognition could not start: " + ((err && err.message) || err));
      return false;
    }
    finalText = "";
    interimText = "";
    session.onresult = (event) => {
      if (session !== rec) return;
      let fin = "";
      let interim = "";
      const results = (event && event.results) || [];
      for (let i = 0; i < results.length; i++) {
        const r = results[i];
        const alt = r && r[0];
        const t = alt && typeof alt.transcript === "string" ? alt.transcript : "";
        if (r && r.isFinal) fin += t;
        else interim += t;
      }
      finalText = fin;
      interimText = interim;
      const text = (fin + " " + interim).replace(/\s+/g, " ").trim();
      if (text) safeCall(h.onTranscript, text, false);
    };
    session.onerror = (event) => {
      if (session !== rec) return;
      const code = (event && event.error) || "unknown";
      if (code === "aborted") return;
      if (code === "language-not-supported") {
        emitError(`Speech recognition does not support the language "${lang}".`);
      } else {
        emitError(STT_ERRORS[code] || `Speech recognition error: ${code}.`);
      }
    };
    session.onend = () => finishSession(session);
    rec = session;
    try {
      session.start();
    } catch (err) {
      rec = null;
      emitError("Speech recognition could not start: " + ((err && err.message) || err));
      return false;
    }
    listening = true;
    safeCall(h.onListening, true);
    return true;
  }

  function stopListening() {
    const session = rec;
    if (!session || !listening) return;
    // The browser delivers late results, then fires onend -> final transcript.
    try {
      session.stop();
    } catch {
      finishSession(session);
    }
  }

  // ---- text to speech (one utterance at a time) ----
  let muted = false;
  const queue = [];
  let current = null;

  function pickVoice(synth, speaker) {
    let list = [];
    try {
      list = (typeof synth.getVoices === "function" && synth.getVoices()) || [];
    } catch {
      list = [];
    }
    if (!list.length) return null;
    const base = lang.toLowerCase().split("-")[0];
    const exact = list.filter((v) => v && String(v.lang || "").toLowerCase().replace("_", "-") === lang.toLowerCase());
    const sameBase = list.filter((v) => v && String(v.lang || "").toLowerCase().split(/[-_]/)[0] === base);
    const pool = exact.length ? exact : sameBase;
    if (!pool.length) return null;
    return pool[hashName(speakerKey(speaker).toLowerCase()) % pool.length];
  }

  function pump() {
    if (current || !queue.length || muted) return;
    const synth = synthesis();
    if (!synth) {
      queue.length = 0;
      return;
    }
    const { speaker, text } = queue.shift();
    let u;
    try {
      u = new globalThis.SpeechSynthesisUtterance(text);
      const v = voiceFor(cfg, speaker);
      u.lang = lang;
      u.pitch = v.pitch;
      u.rate = v.rate;
      const voice = pickVoice(synth, speaker);
      if (voice) u.voice = voice;
    } catch {
      pump();
      return;
    }
    const done = () => {
      if (current !== u) return;
      current = null;
      pump();
    };
    u.onend = done;
    u.onerror = done;
    current = u;
    try {
      synth.speak(u);
    } catch {
      done();
    }
  }

  function speak(speaker, text) {
    if (ttsOff || muted || !synthesis()) return;
    const t = String(text == null ? "" : text).trim();
    if (!t) return;
    queue.push({ speaker: speakerKey(speaker), text: t });
    pump();
  }

  function cancelSpeech() {
    queue.length = 0;
    const had = current;
    current = null;
    const synth = synthesis();
    if (synth && typeof synth.cancel === "function" && (had || synth.speaking || synth.pending)) {
      try {
        synth.cancel();
      } catch {
        /* ignore */
      }
    }
  }

  function setMuted(value) {
    muted = Boolean(value);
    if (muted) cancelSpeech();
  }

  // ---- push-to-talk wiring ----
  function bindPushToTalk(element, keyTarget) {
    if (sttOff || !recognitionCtor()) return () => {};
    const added = [];
    const on = (target, type, fn, opts) => {
      if (!target || typeof target.addEventListener !== "function") return;
      target.addEventListener(type, fn, opts);
      added.push([target, type, fn, opts]);
    };
    let pointerHeld = false;
    let keyHeld = false;

    const press = (event) => {
      if (event && typeof event.button === "number" && event.button !== 0) return;
      if (event && event.cancelable !== false && typeof event.preventDefault === "function") {
        event.preventDefault(); // no text selection / ghost mouse events after touch
      }
      if (pointerHeld) return;
      pointerHeld = true;
      if (!keyHeld) startListening();
    };
    const release = () => {
      if (!pointerHeld) return;
      pointerHeld = false;
      if (!keyHeld) stopListening();
    };

    if (element) {
      if (typeof globalThis.PointerEvent === "function") {
        on(element, "pointerdown", press);
        on(element, "pointerup", release);
        on(element, "pointercancel", release);
        on(element, "pointerleave", release);
      } else {
        on(element, "mousedown", press);
        on(element, "mouseup", release);
        on(element, "mouseleave", release);
        on(element, "touchstart", press, { passive: false });
        on(element, "touchend", release);
        on(element, "touchcancel", release);
      }
    }

    if (keyTarget) {
      on(keyTarget, "keydown", (event) => {
        if (!keyMatches(event, pttKey)) return;
        if (event.ctrlKey || event.metaKey || event.altKey) return;
        if (isTypingTarget(event.target)) return; // typing a space in a text box
        if (typeof event.preventDefault === "function") event.preventDefault(); // no page scroll
        if (event.repeat || keyHeld) return;
        keyHeld = true;
        if (!pointerHeld) startListening();
      });
      on(keyTarget, "keyup", (event) => {
        if (!keyHeld || !keyMatches(event, pttKey)) return;
        keyHeld = false;
        if (typeof event.preventDefault === "function") event.preventDefault();
        if (!pointerHeld) stopListening();
      });
      const releaseKey = () => {
        // The page lost focus while the key was down: the keyup never comes.
        if (!keyHeld) return;
        keyHeld = false;
        if (!pointerHeld) stopListening();
      };
      on(keyTarget, "blur", releaseKey);
      // `blur` is not delivered to document: also listen on the window and for hidden tabs.
      const win = globalThis.window || null;
      if (win && win !== keyTarget) on(win, "blur", releaseKey);
      const doc = globalThis.document || null;
      if (doc) {
        on(doc, "visibilitychange", () => {
          if (doc.visibilityState === "hidden") releaseKey();
        });
      }
    }

    let bound = true;
    return () => {
      if (!bound) return;
      bound = false;
      for (const [target, type, fn, opts] of added) {
        try {
          target.removeEventListener(type, fn, opts);
        } catch {
          /* ignore */
        }
      }
      added.length = 0;
      if (pointerHeld || keyHeld) {
        pointerHeld = false;
        keyHeld = false;
        stopListening();
      }
    };
  }

  return { startListening, stopListening, speak, cancelSpeech, setMuted, bindPushToTalk };
}
