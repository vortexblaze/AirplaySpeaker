// Asks the HomePod streamer on this PC (its tuning panel, 127.0.0.1 only) how late the
// sound currently is. Pages cannot reach that address themselves, so the content
// script asks here. Nothing is sent anywhere else.
const PANEL_STATE = "http://127.0.0.1:8765/sync";

let cached = { at: 0, value: null };
let pending = null;

async function readPanel() {
  if (Date.now() - cached.at < 900) return cached.value; // tabs and frames share one request
  if (pending) return pending;
  pending = (async () => {
    let value = { reachable: false };
    try {
      const stop = new AbortController();
      const timer = setTimeout(() => stop.abort(), 1200);
      const reply = await fetch(PANEL_STATE, { signal: stop.signal, cache: "no-store" });
      clearTimeout(timer);
      const s = await reply.json();
      value = { reachable: true, state: s.state, delayMs: s.delay_ms, speaker: s.speaker };
    } catch (e) {
      // The streamer is not running: no delay is needed.
    }
    cached = { at: Date.now(), value };
    pending = null;
    return value;
  })();
  return pending;
}

chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (message && message.type === "panel") {
    readPanel().then(reply);
    return true; // the reply comes later
  }
});
