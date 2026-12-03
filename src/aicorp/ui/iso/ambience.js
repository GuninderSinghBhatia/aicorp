// Time of day for the living office: which light the building is in, from the owner's
// local clock (or a fixed choice in Settings). Pure: no DOM.

export const PHASES = ["dawn", "day", "dusk", "night"];

/** The phase for a local hour (0-23, fractions fine). */
export function phaseAt(hour) {
  const h = ((hour % 24) + 24) % 24;
  if (h >= 6 && h < 8) return "dawn";
  if (h >= 8 && h < 18) return "day";
  if (h >= 18 && h < 20.5) return "dusk";
  return "night";
}

/** The phase to draw: `mode` is "auto" (follow the clock) or a phase name. */
export function currentPhase(mode, date = new Date()) {
  if (PHASES.includes(mode)) return mode;
  return phaseAt(date.getHours() + date.getMinutes() / 60);
}

/** How each phase lights the office.
 *  wash: a colour laid over the whole scene (null in daylight); glass/glassHi: the window
 *  panes; lamps: whether lamps and screens glow; lawn/lawnDot: the grass outside. */
export const LIGHT = {
  dawn: { wash: "rgba(255, 170, 120, 0.10)", glass: "#f6c39a", glassHi: "#fde3c8", lamps: false, lawn: "#a3c07e", lawnDot: "#93b06f" },
  day: { wash: null, glass: "#9fd3ea", glassHi: "#d7f0fa", lamps: false, lawn: "#9cc27c", lawnDot: "#8db56d" },
  dusk: { wash: "rgba(214, 96, 70, 0.16)", glass: "#f29a6b", glassHi: "#ffc48f", lamps: true, lawn: "#7f9e68", lawnDot: "#71905b" },
  night: { wash: "rgba(24, 28, 74, 0.38)", glass: "#2c3566", glassHi: "#4a5796", lamps: true, lawn: "#3d5a48", lawnDot: "#35503f" },
};

export function lightFor(phase) {
  return LIGHT[phase] || LIGHT.day;
}

/** Milliseconds until the auto phase may next change (checked once a minute at most). */
export function msToNextCheck(date = new Date()) {
  return (60 - date.getSeconds()) * 1000;
}
