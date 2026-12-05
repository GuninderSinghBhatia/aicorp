// What the office offers differently inside the desktop app (AI Corp.exe).
// The server says which it is in /api/health ("desktop": true).

/**
 * Extra buttons for one run in the Runs list, a subset of ["resume", "open-folder"].
 * Resume shows whenever the run was interrupted (the app or server closed mid-run);
 * open-folder only in the desktop app, which can open Explorer on this computer.
 */
export function runActions(summary, desktop) {
  const acts = [];
  if (summary && summary.interrupted) acts.push("resume");
  if (desktop) acts.push("open-folder");
  return acts;
}

/**
 * How to open a sign-in page. A browser blocks a pop-up opened after an await, so it
 * opens a blank tab first and points it at the URL later. The desktop window hands
 * new windows to the system browser, so it must open the real URL, never a blank page.
 */
export function signInOpenOrder(desktop) {
  return desktop ? "url-first" : "blank-first";
}
