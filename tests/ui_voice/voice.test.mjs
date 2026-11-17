// node --test "tests/ui_voice/*.test.mjs"  - browser voice module with fake Web Speech globals.
import { test, beforeEach, afterEach } from "node:test";
import assert from "node:assert/strict";

import { createVoice, voiceFor, voiceSupport } from "../../src/aicorp/ui/voice/voice.js";

const GLOBALS = ["SpeechRecognition", "webkitSpeechRecognition", "speechSynthesis",
  "SpeechSynthesisUtterance", "PointerEvent", "fetch", "XMLHttpRequest", "WebSocket", "EventSource",
  "window", "document"];
let saved;

// ---- fakes ----
class FakeRecognition {
  static instances = [];
  constructor() {
    this.started = false;
    this.stopped = false;
    FakeRecognition.instances.push(this);
  }
  start() { this.started = true; }
  stop() { this.stopped = true; }
  abort() { this.stopped = true; }
  // test helpers
  results(...parts) { // parts: [text, isFinal]
    const results = parts.map(([t, f]) => Object.assign([{ transcript: t, confidence: 0.9 }], { isFinal: f }));
    this.onresult({ resultIndex: 0, results });
  }
  end() { this.onend?.({}); }
  fail(code) { this.onerror?.({ error: code }); }
}

class FakeUtterance {
  constructor(text) { this.text = text; }
}

function fakeSynth(voices = []) {
  return {
    spoken: [],
    cancels: 0,
    speaking: false,
    pending: false,
    getVoices() { return voices; },
    speak(u) { this.spoken.push(u); this.speaking = true; },
    cancel() { this.cancels += 1; const u = this.spoken.at(-1); this.speaking = false; u?.onerror?.({ error: "canceled" }); },
    finish(i) { this.spoken[i].onend?.({}); },
  };
}

class FakeTarget {
  constructor(tagName = "DIV") { this.tagName = tagName; this.listeners = new Map(); }
  addEventListener(type, fn) {
    if (!this.listeners.has(type)) this.listeners.set(type, new Set());
    this.listeners.get(type).add(fn);
  }
  removeEventListener(type, fn) { this.listeners.get(type)?.delete(fn); }
  count() { let n = 0; for (const s of this.listeners.values()) n += s.size; return n; }
  dispatch(type, props = {}) {
    const ev = { type, target: this, defaultPrevented: false, cancelable: true,
      preventDefault() { this.defaultPrevented = true; }, ...props };
    for (const fn of [...(this.listeners.get(type) || [])]) fn(ev);
    return ev;
  }
}

function recorder() {
  const log = { transcripts: [], listening: [], errors: [] };
  const handlers = {
    onTranscript: (t, f) => log.transcripts.push([t, f]),
    onListening: (b) => log.listening.push(b),
    onError: (m) => log.errors.push(m),
  };
  return { log, handlers };
}

const CONFIG = { stt: "browser", tts: "browser", lang: "en-GB", push_to_talk_key: "Space",
  voices: { ceo: { pitch: 0.85, rate: 0.95 }, builder: { pitch: 0.95, rate: 1.08 } } };

function noNetwork() {
  const boom = () => { throw new Error("voice.js must not touch the network"); };
  globalThis.fetch = boom;
  globalThis.XMLHttpRequest = boom;
  globalThis.WebSocket = boom;
  globalThis.EventSource = boom;
}

beforeEach(() => {
  saved = Object.fromEntries(GLOBALS.map((k) => [k, Object.getOwnPropertyDescriptor(globalThis, k)]));
  for (const k of GLOBALS) delete globalThis[k];
  FakeRecognition.instances = [];
  noNetwork();
});

afterEach(() => {
  for (const k of GLOBALS) {
    delete globalThis[k];
    if (saved[k]) Object.defineProperty(globalThis, k, saved[k]);
  }
});

function installAll(voices) {
  globalThis.SpeechRecognition = FakeRecognition;
  const synth = fakeSynth(voices);
  globalThis.speechSynthesis = synth;
  globalThis.SpeechSynthesisUtterance = FakeUtterance;
  return synth;
}

// ---- support detection ----
test("voiceSupport reports what the browser has", () => {
  assert.deepEqual(voiceSupport(), { stt: false, tts: false });
  globalThis.webkitSpeechRecognition = FakeRecognition;
  assert.deepEqual(voiceSupport(), { stt: true, tts: false });
  globalThis.speechSynthesis = fakeSynth();
  assert.deepEqual(voiceSupport(), { stt: true, tts: false }, "needs SpeechSynthesisUtterance too");
  globalThis.SpeechSynthesisUtterance = FakeUtterance;
  assert.deepEqual(voiceSupport(), { stt: true, tts: true });
});

// ---- voiceFor ----
test("voiceFor uses config.voices, else a stable hash in a sane range", () => {
  assert.deepEqual(voiceFor(CONFIG, "ceo"), { pitch: 0.85, rate: 0.95 });
  assert.deepEqual(voiceFor(CONFIG, "Builder"), { pitch: 0.95, rate: 1.08 });
  const a = voiceFor(CONFIG, "growth_hacker");
  assert.deepEqual(a, voiceFor({}, "growth_hacker"));
  assert.deepEqual(a, voiceFor(null, "growth_hacker"));
  const seen = new Set();
  for (const name of ["alice", "bob", "carol", "dave", "eve", "mallory", "trent", "x", "", "a-very-long-agent-name-42"]) {
    const v = voiceFor(undefined, name);
    assert.ok(v.pitch >= 0.8 && v.pitch <= 1.3, `pitch ${v.pitch}`);
    assert.ok(v.rate >= 0.9 && v.rate <= 1.15, `rate ${v.rate}`);
    seen.add(`${v.pitch}/${v.rate}`);
  }
  assert.ok(seen.size >= 4, "hash spreads names over several voices");
  assert.deepEqual(voiceFor({ voices: { odd: { pitch: "x" } } }, "odd"), voiceFor({}, "odd"));
  assert.deepEqual(voiceFor({ voices: { loud: { pitch: 9, rate: 50 } } }, "loud"), { pitch: 2, rate: 10 });
});

// ---- push to talk ----
test("start/stop listening delivers interim and final transcripts", () => {
  installAll();
  const { log, handlers } = recorder();
  const v = createVoice(CONFIG, handlers);
  assert.equal(v.startListening(), true);
  const rec = FakeRecognition.instances[0];
  assert.ok(rec.started);
  assert.equal(rec.lang, "en-GB");
  assert.equal(rec.interimResults, true);
  assert.deepEqual(log.listening, [true]);
  rec.results(["ship the", false]);
  rec.results(["ship the MVP", true], [" by friday", false]);
  v.stopListening();
  assert.ok(rec.stopped);
  rec.results(["ship the MVP", true], [" by Friday", true]); // late final result
  rec.end();
  assert.deepEqual(log.transcripts, [
    ["ship the", false],
    ["ship the MVP by friday", false],
    ["ship the MVP by Friday", false],
    ["ship the MVP by Friday", true],
  ]);
  assert.deepEqual(log.listening, [true, false]);
  assert.deepEqual(log.errors, []);
  // a second press starts a fresh session
  assert.equal(v.startListening(), true);
  assert.equal(FakeRecognition.instances.length, 2);
});

test("no speech gives no final transcript; errors are readable", () => {
  installAll();
  const { log, handlers } = recorder();
  const v = createVoice(CONFIG, handlers);
  v.startListening();
  const rec = FakeRecognition.instances[0];
  rec.fail("not-allowed");
  rec.end();
  assert.equal(log.transcripts.length, 0);
  assert.match(log.errors[0], /permission denied/i);
  assert.deepEqual(log.listening, [true, false]);
  v.startListening();
  FakeRecognition.instances[1].fail("aborted");
  FakeRecognition.instances[1].fail("weird-code");
  assert.equal(log.errors.length, 2, "aborted is silent");
  assert.match(log.errors[1], /weird-code/);
});

test("start() throwing is reported, not thrown", () => {
  globalThis.SpeechRecognition = class extends FakeRecognition { start() { throw new Error("busy"); } };
  const { log, handlers } = recorder();
  const v = createVoice(CONFIG, handlers);
  assert.equal(v.startListening(), false);
  assert.match(log.errors[0], /busy/);
  assert.deepEqual(log.listening, []);
});

test("bindPushToTalk: pointer down/up (mouse) and touch", () => {
  installAll();
  const { log, handlers } = recorder();
  const v = createVoice(CONFIG, handlers);
  const btn = new FakeTarget("BUTTON");
  const unbind = v.bindPushToTalk(btn, null);
  btn.dispatch("mousedown", { button: 0 });
  assert.equal(FakeRecognition.instances.length, 1);
  btn.dispatch("mousedown", { button: 0 });
  assert.equal(FakeRecognition.instances.length, 1, "holding does not restart");
  btn.dispatch("mouseup", { button: 0 });
  assert.ok(FakeRecognition.instances[0].stopped);
  FakeRecognition.instances[0].end();
  btn.dispatch("mousedown", { button: 2 });
  assert.equal(FakeRecognition.instances.length, 1, "right click ignored");
  const t = btn.dispatch("touchstart");
  assert.ok(t.defaultPrevented);
  assert.equal(FakeRecognition.instances.length, 2);
  btn.dispatch("touchend");
  assert.ok(FakeRecognition.instances[1].stopped);
  unbind();
  assert.deepEqual(log.errors, []);
});

test("bindPushToTalk uses pointer events when the browser has them", () => {
  installAll();
  globalThis.PointerEvent = function PointerEvent() {};
  const v = createVoice(CONFIG, recorder().handlers);
  const btn = new FakeTarget("BUTTON");
  v.bindPushToTalk(btn, null);
  assert.ok(btn.listeners.has("pointerdown") && !btn.listeners.has("mousedown"));
  btn.dispatch("pointerdown", { button: 0 });
  assert.equal(FakeRecognition.instances.length, 1);
  btn.dispatch("pointercancel");
  assert.ok(FakeRecognition.instances[0].stopped);
});

test("key: configured key starts/stops, repeat ignored, typing ignored", () => {
  installAll();
  const { log, handlers } = recorder();
  const v = createVoice({ ...CONFIG, push_to_talk_key: "KeyT" }, handlers);
  const win = new FakeTarget("WINDOW");
  v.bindPushToTalk(null, win);
  win.dispatch("keydown", { code: "Space", key: " " });
  assert.equal(FakeRecognition.instances.length, 0, "other keys ignored");
  const down = win.dispatch("keydown", { code: "KeyT", key: "t" });
  assert.ok(down.defaultPrevented);
  assert.equal(FakeRecognition.instances.length, 1);
  win.dispatch("keydown", { code: "KeyT", key: "t", repeat: true });
  win.dispatch("keydown", { code: "KeyT", key: "t", repeat: true });
  assert.equal(FakeRecognition.instances.length, 1, "key repeat ignored");
  win.dispatch("keyup", { code: "KeyT", key: "t" });
  assert.ok(FakeRecognition.instances[0].stopped);
  FakeRecognition.instances[0].end();

  for (const tag of ["INPUT", "TEXTAREA"]) {
    const box = new FakeTarget(tag);
    const ev = win.dispatch("keydown", { code: "KeyT", key: "t", target: box });
    assert.equal(ev.defaultPrevented, false, `typing in ${tag} untouched`);
  }
  win.dispatch("keydown", { code: "KeyT", key: "t", target: { tagName: "DIV", isContentEditable: true } });
  win.dispatch("keydown", { code: "KeyT", key: "t", ctrlKey: true });
  assert.equal(FakeRecognition.instances.length, 1, "typing and shortcuts ignored");
  assert.deepEqual(log.errors, []);
});

test("default key is Space", () => {
  installAll();
  const v = createVoice({ stt: "browser" }, recorder().handlers);
  const win = new FakeTarget("WINDOW");
  v.bindPushToTalk(null, win);
  win.dispatch("keydown", { key: " " }); // no code (older browsers)
  assert.equal(FakeRecognition.instances.length, 1);
  win.dispatch("keyup", { key: " " });
  assert.ok(FakeRecognition.instances[0].stopped);
});

test("unbind removes every listener and releases a held key", () => {
  installAll();
  const v = createVoice(CONFIG, recorder().handlers);
  const btn = new FakeTarget("BUTTON");
  const win = new FakeTarget("WINDOW");
  const unbind = v.bindPushToTalk(btn, win);
  assert.ok(btn.count() > 0 && win.count() > 0);
  win.dispatch("keydown", { code: "Space", key: " " });
  unbind();
  assert.equal(btn.count(), 0);
  assert.equal(win.count(), 0);
  assert.ok(FakeRecognition.instances[0].stopped, "mic released on unbind");
  FakeRecognition.instances[0].end();
  btn.dispatch("mousedown", { button: 0 });
  win.dispatch("keydown", { code: "Space", key: " " });
  assert.equal(FakeRecognition.instances.length, 1);
  unbind(); // idempotent
});

// ---- text to speech ----
test("TTS queue speaks one utterance at a time, in order, with per-speaker voice", () => {
  const enVoices = [{ name: "A", lang: "en-GB" }, { name: "B", lang: "en-GB" }, { name: "C", lang: "en-GB" }, { name: "D", lang: "fr-FR" }];
  const synth = installAll(enVoices);
  const v = createVoice(CONFIG, recorder().handlers);
  v.speak("ceo", "Welcome.");
  v.speak("builder", "Build is green.");
  v.speak("ceo", "Good.");
  v.speak("ceo", "   "); // blank lines are skipped
  assert.equal(synth.spoken.length, 1, "only one at a time");
  const first = synth.spoken[0];
  assert.equal(first.text, "Welcome.");
  assert.equal(first.lang, "en-GB");
  assert.equal(first.pitch, 0.85);
  assert.equal(first.rate, 0.95);
  assert.equal(first.voice.lang, "en-GB");
  synth.finish(0);
  assert.equal(synth.spoken.length, 2);
  assert.equal(synth.spoken[1].text, "Build is green.");
  assert.equal(synth.spoken[1].pitch, 0.95);
  synth.spoken[1].onerror({ error: "synthesis-failed" }); // an error also moves on
  assert.equal(synth.spoken.length, 3);
  assert.equal(synth.spoken[2].text, "Good.");
  assert.equal(synth.spoken[2].voice, first.voice, "same speaker keeps the same voice");
  assert.equal(synth.spoken[2].pitch, first.pitch);
  synth.finish(2);
  synth.finish(2); // a duplicate end event is harmless
  assert.equal(synth.spoken.length, 3);
});

test("cancelSpeech stops and clears the queue", () => {
  const synth = installAll();
  const v = createVoice(CONFIG, recorder().handlers);
  v.speak("ceo", "one");
  v.speak("ceo", "two");
  v.speak("ceo", "three");
  v.cancelSpeech();
  assert.equal(synth.cancels, 1);
  assert.equal(synth.spoken.length, 1, "queued lines dropped (cancel's end event does not advance)");
  v.speak("hr", "after cancel");
  assert.equal(synth.spoken.length, 2);
  assert.equal(synth.spoken[1].text, "after cancel");
});

test("setMuted silences and drops lines; unmute speaks new lines", () => {
  const synth = installAll();
  const v = createVoice(CONFIG, recorder().handlers);
  v.speak("ceo", "one");
  v.speak("ceo", "two");
  v.setMuted(true);
  assert.equal(synth.cancels, 1);
  v.speak("ceo", "while muted");
  assert.equal(synth.spoken.length, 1);
  v.setMuted(false);
  v.speak("tester", "back");
  assert.equal(synth.spoken.length, 2);
  assert.equal(synth.spoken[1].text, "back");
});

// ---- graceful degradation ----
test("no Web Speech APIs: nothing throws, start returns false with a readable error", () => {
  const { log, handlers } = recorder();
  const v = createVoice(CONFIG, handlers);
  assert.equal(v.startListening(), false);
  assert.match(log.errors[0], /not supported/i);
  v.stopListening();
  v.speak("ceo", "hello");
  v.cancelSpeech();
  v.setMuted(true);
  v.setMuted(false);
  const btn = new FakeTarget("BUTTON");
  const win = new FakeTarget("WINDOW");
  const unbind = v.bindPushToTalk(btn, win);
  assert.equal(btn.count() + win.count(), 0, "space is not hijacked without STT");
  unbind();
  assert.deepEqual(log.listening, []);
  assert.deepEqual(log.transcripts, []);
});

test("config 'off' disables both directions even when the browser supports them", () => {
  const synth = installAll();
  const { log, handlers } = recorder();
  const v = createVoice({ ...CONFIG, stt: "off", tts: "off" }, handlers);
  assert.equal(v.startListening(), false);
  assert.match(log.errors[0], /turned off/i);
  assert.equal(FakeRecognition.instances.length, 0);
  v.speak("ceo", "hello");
  assert.equal(synth.spoken.length, 0);
  const win = new FakeTarget("WINDOW");
  v.bindPushToTalk(null, win);
  assert.equal(win.count(), 0);
});

test("missing config/handlers and throwing handlers are tolerated", () => {
  installAll();
  const v = createVoice(undefined, undefined);
  assert.equal(v.startListening(), true);
  FakeRecognition.instances[0].results(["hi", true]);
  v.stopListening();
  FakeRecognition.instances[0].end();
  const bad = createVoice(CONFIG, { onListening() { throw new Error("ui bug"); }, onTranscript() { throw new Error("ui bug"); } });
  const origError = console.error;
  console.error = () => {};
  try {
    assert.equal(bad.startListening(), true);
    FakeRecognition.instances[1].results(["hi", true]);
    bad.stopListening();
    FakeRecognition.instances[1].end();
  } finally {
    console.error = origError;
  }
});


// ---- V4 review fixes ----

test("Space on a focused button or link is left alone (it activates the control)", () => {
  installAll();
  const v = createVoice(CONFIG, recorder().handlers);
  const win = new FakeTarget("WINDOW");
  v.bindPushToTalk(null, win);
  for (const target of [new FakeTarget("BUTTON"), new FakeTarget("A"),
    { tagName: "DIV", getAttribute: (n) => (n === "role" ? "button" : null) }]) {
    const ev = win.dispatch("keydown", { code: "Space", key: " ", target });
    assert.equal(ev.defaultPrevented, false);
  }
  assert.equal(FakeRecognition.instances.length, 0);
});

test("canListen() === false refuses to open the microphone", () => {
  installAll();
  let open = false;
  const { handlers } = recorder();
  const v = createVoice(CONFIG, { ...handlers, canListen: () => open });
  assert.equal(v.startListening(), false);
  assert.equal(FakeRecognition.instances.length, 0);
  open = true;
  assert.equal(v.startListening(), true);
  assert.equal(FakeRecognition.instances.length, 1);
  const v2 = createVoice(CONFIG, { ...handlers, canListen: () => { throw new Error("x"); } });
  assert.equal(v2.startListening(), false, "a throwing guard never opens the mic");
});

test("bound to document: window blur and a hidden tab release a held key", () => {
  installAll();
  const win = new FakeTarget("WINDOW");
  const doc = new FakeTarget("DOCUMENT");
  doc.visibilityState = "visible";
  globalThis.window = win;
  globalThis.document = doc;
  const v = createVoice(CONFIG, recorder().handlers);
  const unbind = v.bindPushToTalk(null, doc);
  doc.dispatch("keydown", { code: "Space", key: " " });
  assert.equal(FakeRecognition.instances.length, 1);
  win.dispatch("blur"); // blur never reaches document; the window gets it
  assert.ok(FakeRecognition.instances[0].stopped, "window blur released the key");
  FakeRecognition.instances[0].end();
  doc.dispatch("keydown", { code: "Space", key: " " });
  doc.visibilityState = "hidden";
  doc.dispatch("visibilitychange");
  assert.ok(FakeRecognition.instances[1].stopped, "hidden tab released the key");
  unbind();
  assert.equal(win.count(), 0);
  assert.equal(doc.count(), 0);
});
