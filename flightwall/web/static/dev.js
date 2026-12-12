/* /dev: big preview at ~10 fps for emulator development. */
(() => {
  'use strict';
  const img = document.getElementById('frame');
  let prev = null, frames = 0, t0 = performance.now();
  async function frame() {
    const start = performance.now();
    if (!document.hidden) {
      try {
        const r = await fetch('/api/frame.png?t=' + Date.now(), { cache: 'no-store' });
        const url = URL.createObjectURL(await r.blob());
        img.src = url;
        if (prev) URL.revokeObjectURL(prev);
        prev = url;
        frames++;
      } catch (e) { /* server restarting */ }
    }
    setTimeout(frame, Math.max(0, 100 - (performance.now() - start)));
  }
  async function status() {
    try {
      const s = await (await fetch('/api/status', { cache: 'no-store' })).json();
      document.getElementById('rfps').textContent = s.fps == null ? '-' : Number(s.fps).toFixed(1);
      document.getElementById('mode').textContent = s.mode || '-';
      document.getElementById('age').textContent = s.age_s == null ? '-' : s.age_s;
    } catch (e) { /* ignore */ }
    const now = performance.now();
    document.getElementById('pfps').textContent = (frames * 1000 / (now - t0)).toFixed(1);
    frames = 0; t0 = now;
  }
  frame();
  setInterval(status, 1000);
})();
