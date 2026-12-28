// HomePod Video Sync: shows each <video>'s picture late, so it lines up with sound
// that reaches the speaker late. The sound itself is not touched.
//
// How: every frame the browser presents is copied into a texture on the graphics
// card (scaled to the size shown on screen), kept in a short queue, and drawn on a
// canvas over the video once the delay has passed. No pixels are read back to the
// CPU, which is what keeps playback smooth.
(() => {
  "use strict";
  if (window.__homepodVideoSync) return;
  window.__homepodVideoSync = true;

  const DEFAULTS = { mode: "auto", manualMs: 390, trimMs: 0 };
  const MEMORY_BUDGET = 384 * 1024 * 1024; // bytes of queued frames per video, at most
  const MAX_FRAMES = 160;

  let settings = { ...DEFAULTS };
  let panel = null; // the streamer's last answer
  let delayMs = 0; // picture delay in effect, 0 = extension idle
  const delayed = new Map(); // video element -> DelayedVideo

  function wantedDelay() {
    if (settings.mode === "off") return 0;
    if (settings.mode === "manual") return Math.max(0, Number(settings.manualMs) || 0);
    if (!panel || !panel.reachable) return 0;
    if (panel.state === "streaming") return Math.max(0, panel.delayMs + (Number(settings.trimMs) || 0));
    if (panel.state === "idle" || panel.state === "starting") return 0;
    return delayMs; // reconnecting: keep what we had
  }

  class DelayedVideo {
    constructor(video) {
      this.video = video;
      this.canvas = null;
      this.gl = null;
      this.queue = []; // captured frames waiting for their time, oldest first
      this.free = []; // textures ready for reuse
      this.shown = null; // the frame on screen
      this.count = 0; // textures allocated
      this.slotW = 0;
      this.slotH = 0;
      this.picture = null; // where the picture sits inside the canvas, in canvas pixels
      this.frameCallback = 0;
      this.drawCallback = 0;
      this.broken = false;
      this.fps = 30;
      this.refreshMs = 16.7; // the screen's refresh interval, measured as we go
      this.lastDraw = 0;
      this.lastMediaTime = null;
      this.stats = { captured: 0, presented: 0, skipped: 0, lateMs: 0, queue: 0, textures: 0 };
      this.onFrame = this.onFrame.bind(this);
      this.onDraw = this.onDraw.bind(this);
      this.resizeObserver = new ResizeObserver(() => this.layout());
    }

    start() {
      if (this.broken || this.frameCallback) return;
      this.resizeObserver.observe(this.video);
      this.frameCallback = this.video.requestVideoFrameCallback(this.onFrame);
    }

    stop() {
      if (this.frameCallback) this.video.cancelVideoFrameCallback(this.frameCallback);
      if (this.drawCallback) cancelAnimationFrame(this.drawCallback);
      this.frameCallback = this.drawCallback = 0;
      this.resizeObserver.disconnect();
      if (this.gl) {
        const lose = this.gl.getExtension("WEBGL_lose_context");
        if (lose) lose.loseContext(); // hands the textures back at once
      }
      if (this.canvas) this.canvas.remove();
      this.canvas = this.gl = this.shown = this.picture = null;
      this.queue = [];
      this.free = [];
      this.count = 0;
    }

    fail(reason) {
      // Leave the video alone (in view, just not delayed) rather than cover it with nothing.
      console.info("[HomePod Video Sync] not delaying this video:", reason);
      this.broken = true;
      this.stop();
    }

    ensureGl() {
      if (this.gl) return true;
      const canvas = document.createElement("canvas");
      canvas.style.cssText =
        "position:absolute;pointer-events:none;visibility:hidden;margin:0;padding:0;border:0;background:#000;";
      canvas.setAttribute("aria-hidden", "true");
      const gl = canvas.getContext("webgl2", {
        alpha: false, antialias: false, depth: false, stencil: false, preserveDrawingBuffer: false,
      });
      if (!gl) {
        this.fail("WebGL2 is not available");
        return false;
      }
      // If the graphics card resets, start over; the next check sets it up again.
      canvas.addEventListener("webglcontextlost", () => { if (this.gl === gl) this.stop(); });
      this.canvas = canvas;
      this.gl = gl;
      this.staging = this.newSlot(); // full-size landing spot before scaling down
      this.count = 0;
      this.layout();
      return true;
    }

    newSlot() {
      const gl = this.gl;
      const tex = gl.createTexture();
      gl.bindTexture(gl.TEXTURE_2D, tex);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);
      const fbo = gl.createFramebuffer();
      gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
      gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);
      gl.bindFramebuffer(gl.FRAMEBUFFER, null);
      this.count++;
      return { tex, fbo, w: 0, h: 0, t: 0 };
    }

    dropSlot(slot) {
      this.gl.deleteFramebuffer(slot.fbo);
      this.gl.deleteTexture(slot.tex);
      this.count--;
    }

    recycle(slot) {
      if (slot.w === this.slotW && slot.h === this.slotH) this.free.push(slot);
      else this.dropSlot(slot); // made for an older size
    }

    // Put the canvas exactly over the video and work out how big the stored frames need to be.
    layout() {
      const v = this.video, c = this.canvas;
      if (!c || !v.isConnected || !v.videoWidth) return;
      if (c.previousElementSibling !== v) v.insertAdjacentElement("afterend", c);
      const cssW = v.offsetWidth, cssH = v.offsetHeight;
      if (!cssW || !cssH) return;
      const style = getComputedStyle(v);
      c.style.left = v.offsetLeft + "px";
      c.style.top = v.offsetTop + "px";
      c.style.width = cssW + "px";
      c.style.height = cssH + "px";
      c.style.zIndex = style.zIndex;
      c.style.borderRadius = style.borderRadius;

      // Where the browser puts the picture inside the element (object-fit).
      const aspect = v.videoWidth / v.videoHeight;
      let w = cssW, h = cssH;
      const fit = style.objectFit;
      if (fit !== "fill") {
        const wider = cssW / cssH > aspect;
        if ((fit === "cover") !== wider) { w = cssH * aspect; } else { h = cssW / aspect; }
      }
      // Keep the queue within the memory budget by storing smaller frames if need be.
      const dpr = window.devicePixelRatio || 1;
      // Frame rate in coarse classes, so a wobbling estimate does not keep resizing the queue.
      const rate = this.fps > 70 ? 120 : this.fps > 35 ? 60 : 30;
      const frames = Math.min(MAX_FRAMES, Math.ceil((delayMs / 1000) * rate) + 4);
      const fullW = Math.min(v.videoWidth, w * dpr), fullH = fullW / aspect;
      const shrink = Math.min(1, Math.sqrt(MEMORY_BUDGET / (fullW * fullH * 4 * frames)));
      this.slotW = Math.max(2, Math.round(fullW * shrink));
      this.slotH = Math.max(2, Math.round(fullH * shrink));
      // The canvas holds one stored-frame pixel per pixel, so presenting is a plain copy.
      const scale = this.slotW / w;
      this.picture = {
        x: Math.round(((cssW - w) / 2) * scale), y: Math.round(((cssH - h) / 2) * scale),
        w: this.slotW, h: this.slotH,
      };
      const bw = Math.max(2, Math.round(cssW * scale)), bh = Math.max(2, Math.round(cssH * scale));
      if (c.width !== bw || c.height !== bh) {
        c.width = bw;
        c.height = bh;
        if (this.shown) this.present(this.shown); // resizing clears the canvas
      }
      for (const slot of this.free.splice(0)) this.recycle(slot);
    }

    onFrame(now, meta) {
      this.frameCallback = 0;
      if (delayMs <= 0 || this.broken) return;
      const v = this.video;
      if (v.mediaKeys) {
        // Protected video (Netflix and the like) copies as plain black, so leave it be.
        this.fail("the video is copy-protected");
        return;
      }
      if (!this.ensureGl()) return;
      if (!this.picture) this.layout();
      if (v.videoWidth && this.picture) {
        if (this.lastMediaTime !== null && meta.mediaTime > this.lastMediaTime) {
          const rate = 1 / (meta.mediaTime - this.lastMediaTime);
          if (rate > 5 && rate < 150) this.fps += (rate - this.fps) * 0.1;
        }
        this.lastMediaTime = meta.mediaTime;
        if (!this.capture(meta.expectedDisplayTime || now)) return;
      }
      this.frameCallback = v.requestVideoFrameCallback(this.onFrame);
      if (!this.drawCallback) this.drawCallback = requestAnimationFrame(this.onDraw);
    }

    capture(displayTime) {
      const gl = this.gl, v = this.video;
      let slot = this.free.pop();
      if (!slot) {
        const limit = Math.min(MAX_FRAMES, Math.floor(MEMORY_BUDGET / (this.slotW * this.slotH * 4)));
        if (this.count < limit) slot = this.newSlot();
        else { slot = this.queue.shift(); this.stats.skipped++; } // full: give up the oldest
      }
      const direct = v.videoWidth === this.slotW && v.videoHeight === this.slotH;
      try {
        gl.bindTexture(gl.TEXTURE_2D, direct ? slot.tex : this.staging.tex);
        gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, gl.RGBA, gl.UNSIGNED_BYTE, v);
      } catch (error) {
        this.fail(error.name === "SecurityError" ? "the site does not allow its video to be copied" : error);
        return false;
      }
      if (!direct) {
        if (slot.w !== this.slotW || slot.h !== this.slotH) {
          gl.bindTexture(gl.TEXTURE_2D, slot.tex);
          gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, this.slotW, this.slotH, 0, gl.RGBA, gl.UNSIGNED_BYTE, null);
        }
        gl.bindFramebuffer(gl.READ_FRAMEBUFFER, this.staging.fbo);
        gl.bindFramebuffer(gl.DRAW_FRAMEBUFFER, slot.fbo);
        gl.blitFramebuffer(0, 0, v.videoWidth, v.videoHeight, 0, 0, this.slotW, this.slotH,
                           gl.COLOR_BUFFER_BIT, gl.LINEAR);
      }
      slot.w = this.slotW;
      slot.h = this.slotH;
      slot.t = displayTime;
      this.queue.push(slot);
      this.stats.captured++;
      return true;
    }

    onDraw(now) {
      this.drawCallback = 0;
      if (!this.gl) return;
      if (this.lastDraw) {
        const gap = now - this.lastDraw;
        if (gap > 3 && gap < 50) this.refreshMs += (gap - this.refreshMs) * 0.1;
      }
      this.lastDraw = now;
      // What is drawn now reaches the screen about one refresh later, so pick the frame due then.
      // A frame is passed over only when the one after it is already clearly overdue, so
      // small timing wobble does not turn into dropped and repeated frames.
      const due = now + this.refreshMs - delayMs;
      let next = null;
      while (this.queue.length && this.queue[0].t <= (next ? due - this.refreshMs * 0.6 : due)) {
        if (next) { this.recycle(next); this.stats.skipped++; }
        next = this.queue.shift();
      }
      if (next) {
        this.present(next);
        if (this.shown) this.recycle(this.shown);
        this.shown = next;
        this.stats.presented++;
        this.stats.lateMs = now - (next.t + delayMs);
        this.canvas.style.visibility = "visible";
      }
      this.stats.queue = this.queue.length;
      this.stats.textures = this.count;
      // Keep going while frames are waiting; rest while the video is paused.
      if (this.queue.length) this.drawCallback = requestAnimationFrame(this.onDraw);
      else this.lastDraw = 0;
    }

    present(slot) {
      const gl = this.gl, p = this.picture, H = this.canvas.height;
      gl.bindFramebuffer(gl.DRAW_FRAMEBUFFER, null);
      gl.clearColor(0, 0, 0, 1);
      gl.clear(gl.COLOR_BUFFER_BIT);
      gl.bindFramebuffer(gl.READ_FRAMEBUFFER, slot.fbo);
      // Video rows are stored top first, the canvas counts from the bottom: flip while copying.
      gl.blitFramebuffer(0, 0, slot.w, slot.h, p.x, H - p.y, p.x + p.w, H - p.y - p.h,
                         gl.COLOR_BUFFER_BIT, gl.LINEAR);
    }
  }

  function apply() {
    const wanted = wantedDelay();
    const changed = wanted !== delayMs;
    delayMs = wanted;
    for (const [video, d] of delayed) {
      if (!video.isConnected || delayMs <= 0) { d.stop(); delayed.delete(video); }
    }
    if (delayMs <= 0) return;
    for (const video of document.getElementsByTagName("video")) {
      let d = delayed.get(video);
      if (!d) {
        if (!("requestVideoFrameCallback" in video)) continue;
        d = new DelayedVideo(video);
        delayed.set(video, d);
      }
      if (d.broken) continue;
      d.start();
      if (changed || !d.picture) d.layout();
      else if (d.canvas) d.layout(); // follow player resizes that the observer does not see
    }
  }

  function tick() {
    const videos = document.getElementsByTagName("video").length;
    if (!videos && !delayed.size) return; // nothing to do on pages without video
    if (settings.mode !== "auto") { apply(); return; }
    try {
      chrome.runtime.sendMessage({ type: "panel" }, (answer) => {
        if (chrome.runtime.lastError) answer = null; // extension reloaded or asleep
        panel = answer || { reachable: false };
        apply();
      });
    } catch (e) {
      panel = { reachable: false }; // the extension was removed while the page stayed open
      apply();
    }
  }

  chrome.storage.local.get(DEFAULTS, (stored) => {
    settings = { ...DEFAULTS, ...stored };
    tick();
  });
  chrome.storage.onChanged.addListener((changes, area) => {
    if (area !== "local") return;
    for (const key of Object.keys(changes)) if (key in DEFAULTS) settings[key] = changes[key].newValue;
    tick();
  });
  setInterval(tick, 2000);
  document.addEventListener("fullscreenchange", () => setTimeout(apply, 100));
  window.addEventListener("resize", () => setTimeout(apply, 100));

  // For the test page and for poking at it from DevTools.
  window.__homepodVideoSyncDebug = () => ({ delayMs, panel, settings, videos: [...delayed.values()].map((d) => ({ ...d.stats, fps: Math.round(d.fps), slot: [d.slotW, d.slotH], canvas: d.canvas ? [d.canvas.width, d.canvas.height] : null, broken: d.broken })) });
})();
