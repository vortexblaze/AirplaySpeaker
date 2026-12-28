"use strict";
const DEFAULTS = { mode: "auto", manualMs: 390, trimMs: 0 };
const $ = (id) => document.getElementById(id);
let settings = { ...DEFAULTS };

function signed(ms) {
  return (ms > 0 ? "+" : "") + ms + " ms";
}

function show() {
  for (const radio of document.querySelectorAll("input[name=mode]")) radio.checked = radio.value === settings.mode;
  for (const row of document.querySelectorAll(".row")) row.hidden = row.dataset.for !== settings.mode;
  $("trim").value = settings.trimMs;
  $("trimOut").textContent = signed(Number(settings.trimMs));
  if (document.activeElement !== $("manual")) $("manual").value = settings.manualMs;
}

function status(panel) {
  const el = $("status");
  if (settings.mode === "off") {
    el.textContent = "Off: video is shown as normal.";
  } else if (settings.mode === "manual") {
    el.innerHTML = "Picture delayed by <b></b> on every site.";
    el.querySelector("b").textContent = settings.manualMs + " ms";
  } else if (!panel || !panel.reachable) {
    el.textContent = "The HomePod streamer is not running: video is shown as normal.";
  } else if (panel.state === "streaming") {
    el.innerHTML = "Streaming. Picture delayed by <b></b>.";
    el.querySelector("b").textContent = Math.max(0, panel.delayMs + Number(settings.trimMs)) + " ms";
  } else if (panel.state === "idle" || panel.state === "starting") {
    el.textContent = "The HomePod is not the selected output: video is shown as normal.";
  } else {
    el.textContent = "The stream is reconnecting…";
  }
}

function refresh() {
  chrome.runtime.sendMessage({ type: "panel" }, (panel) => {
    if (chrome.runtime.lastError) panel = null;
    status(panel);
  });
}

function save(change) {
  Object.assign(settings, change);
  chrome.storage.local.set(change);
  show();
  refresh();
}

for (const radio of document.querySelectorAll("input[name=mode]")) {
  radio.addEventListener("change", () => save({ mode: radio.value }));
}
$("trim").addEventListener("input", () => save({ trimMs: Number($("trim").value) }));
$("manual").addEventListener("input", () => {
  const ms = Math.round(Number($("manual").value));
  if (Number.isFinite(ms) && ms >= 0 && ms <= 2000) save({ manualMs: ms });
});

chrome.storage.local.get(DEFAULTS, (stored) => {
  settings = { ...DEFAULTS, ...stored };
  show();
  refresh();
  setInterval(refresh, 1500);
});
