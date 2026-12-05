// The owner's display preferences for the office (Settings panel), kept in this browser's
// localStorage. Nothing here reaches the server or changes a run.

export const PREF_DEFAULTS = Object.freeze({
  light: "auto", // "auto" follows the local clock; or "dawn" | "day" | "dusk" | "night"
  names: true, // name tags under people
  bubbles: true, // speech bubbles
  pet: true, // the office cat
  sounds: false, // soft chimes: a decision for you, a budget block, the run ending
  voice: false, // read an open meeting room aloud (never without opening a room)
  idleLife: true, // break-room people sip coffee and chat
  workMode: "project", // prompt bar: "project" (build a project) or "tasks" (complete tasks)
  workStyle: "one_shot", // projects: "one_shot" or "versions"
});

const KEY = "aicorp.prefs.v1";
const LIGHTS = new Set(["auto", "dawn", "day", "dusk", "night"]);
const CHOICES = { workMode: new Set(["project", "tasks"]), workStyle: new Set(["one_shot", "versions"]) };

/** Keep only known keys with values of the right type; anything else gets its default. */
export function cleanPrefs(raw) {
  const out = { ...PREF_DEFAULTS };
  if (!raw || typeof raw !== "object") return out;
  for (const [k, def] of Object.entries(PREF_DEFAULTS)) {
    const v = raw[k];
    if (k === "light") {
      if (LIGHTS.has(v)) out.light = v;
    } else if (CHOICES[k]) {
      if (CHOICES[k].has(v)) out[k] = v;
    } else if (typeof v === typeof def) {
      out[k] = v;
    }
  }
  return out;
}

export function loadPrefs(storage = globalThis.localStorage) {
  try {
    return cleanPrefs(JSON.parse(storage.getItem(KEY) || "null"));
  } catch {
    return { ...PREF_DEFAULTS };
  }
}

export function savePrefs(prefs, storage = globalThis.localStorage) {
  try {
    storage.setItem(KEY, JSON.stringify(cleanPrefs(prefs)));
  } catch {
    /* private mode or a full store: the choice lasts for this page only */
  }
}
