// Soft chimes for the office, synthesised with WebAudio (no sound files). Off by default;
// the owner turns them on in Settings. Browsers only allow audio after a click or key
// press on the page, so the first chime may be silent until then.

const TUNES = {
  memo: [[880, 0, 0.12]], // one light ping
  attention: [[660, 0, 0.14], [880, 0.16, 0.18]], // rising pair: the company needs you
  finished: [[523, 0, 0.16], [659, 0.15, 0.16], [784, 0.3, 0.3]], // a little major arpeggio
  failed: [[440, 0, 0.18], [349, 0.2, 0.3]], // falling pair
};

let ctx = null;
let last = 0;

function audio() {
  if (ctx) return ctx;
  const AC = globalThis.AudioContext || globalThis.webkitAudioContext;
  if (!AC) return null;
  ctx = new AC();
  return ctx;
}

/** Play a chime by name. Rate-limited so a burst of events makes one sound, not twenty. */
export function chime(name) {
  const tune = TUNES[name];
  const a = tune && audio();
  if (!a) return;
  const now = a.currentTime;
  if (name === "memo" && now - last < 1.2) return;
  last = now;
  if (a.state === "suspended") a.resume().catch(() => {});
  for (const [freq, at, dur] of tune) {
    const osc = a.createOscillator();
    const gain = a.createGain();
    osc.type = "sine";
    osc.frequency.value = freq;
    gain.gain.setValueAtTime(0.0001, now + at);
    gain.gain.exponentialRampToValueAtTime(0.08, now + at + 0.015);
    gain.gain.exponentialRampToValueAtTime(0.0001, now + at + dur);
    osc.connect(gain).connect(a.destination);
    osc.start(now + at);
    osc.stop(now + at + dur + 0.05);
  }
}
