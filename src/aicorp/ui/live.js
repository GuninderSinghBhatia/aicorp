// Live event stream: EventSource on /api/runs/{id}/stream (docs/event-stream.md section 1).
// Delivers every event once, in seq order, and stops after `end`. Reconnects with
// after_seq = the last seq seen when the browser gives up on the connection.

import { EVENT_TYPES, streamUrl } from "./office.js";

/**
 * handlers: {onEvent(event), onEnd(status), onConnection("open"|"retrying"|"closed")}.
 * Returns {close()}.
 */
export function openStream(runId, afterSeq, handlers) {
  let lastSeq = afterSeq;
  let es = null;
  let closed = false;
  let retryMs = 1000;
  let timer = null;

  const onData = (msg) => {
    let ev;
    try {
      ev = JSON.parse(msg.data);
    } catch {
      return;
    }
    if (!ev || typeof ev.seq !== "number" || ev.seq <= lastSeq) return; // replayed on reconnect
    lastSeq = ev.seq;
    handlers.onEvent(ev);
  };

  const connect = () => {
    if (closed) return;
    es = new EventSource(streamUrl(runId, lastSeq));
    es.onopen = () => {
      retryMs = 1000;
      handlers.onConnection && handlers.onConnection("open");
    };
    for (const t of EVENT_TYPES) es.addEventListener(t, onData);
    es.onmessage = onData; // events sent without an `event:` line
    es.addEventListener("end", (msg) => {
      let status = null;
      try {
        status = JSON.parse(msg.data).status;
      } catch {
        /* keep null */
      }
      stop();
      handlers.onEnd && handlers.onEnd(status);
    });
    es.onerror = () => {
      if (closed) return;
      // CONNECTING: the browser retries by itself (with Last-Event-ID). CLOSED: we retry.
      if (es.readyState === EventSource.CLOSED) {
        es.close();
        handlers.onConnection && handlers.onConnection("retrying");
        timer = setTimeout(connect, retryMs);
        retryMs = Math.min(retryMs * 2, 15000);
      } else {
        handlers.onConnection && handlers.onConnection("retrying");
      }
    };
  };

  const stop = () => {
    closed = true;
    clearTimeout(timer);
    if (es) es.close();
    handlers.onConnection && handlers.onConnection("closed");
  };

  connect();
  return { close: stop };
}
